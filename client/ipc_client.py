"""asyncio JSON-RPC client for tunerd, plus a Qt bridge that runs it on a
background thread.

`AsyncIpcClient` is pure asyncio: it owns one connection at a time, tracks
in-flight requests by id, dispatches notifications to a callback, and can
run an automatic reconnect loop with exponential backoff. It is usable
standalone (as tests/test_ipc_client.py does, driving it directly against a
live `tunerd --mock`) or wrapped by `IpcBridge`.

`IpcBridge(QObject)` owns an `AsyncIpcClient` and an asyncio event loop
running inside a `QThread` (docs/ARCHITECTURE.md "Threading": the UI thread
never blocks). It re-exposes the daemon's notifications as Qt signals and
lets GUI code issue requests via `call()`/`subscribe()`/`unsubscribe()`
without ever touching asyncio directly.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from typing import Any, Awaitable, Callable

from PySide6.QtCore import QObject, QThread, Signal, Slot

from shared.protocol import (
    DaemonInfo,
    ERROR_INCOMPATIBLE_PROTOCOL,
    GpuState,
    HelloResult,
    JsonRpcError,
    METHOD_HELLO,
    METHOD_SUBSCRIBE,
    METHOD_UNSUBSCRIBE,
    NOTIFY_DAEMON_LOG,
    NOTIFY_STATE_CHANGED,
    NOTIFY_TELEMETRY,
    NOTIFY_WATCHDOG,
    PROTOCOL_VERSION,
    TelemetrySample,
    decode,
    encode,
    is_error,
    is_notification,
    make_request,
    protocol_major,
)
from shared.version import __version__

log = logging.getLogger("client.ipc")

#: Reported to the daemon's `hello` handler from the shared release identity.
CLIENT_VERSION = __version__
CLIENT_NAME = "radeontune"

#: Default per-request response timeout, in seconds.
DEFAULT_REQUEST_TIMEOUT_S = 10.0

#: Reconnect backoff bounds (docs/ARCHITECTURE.md "Connection loss ...
#: reconnect with backoff").
BACKOFF_MIN_S = 0.5
BACKOFF_MAX_S = 8.0

NotificationHandler = Callable[[str, dict], None]
ConnectedHandler = Callable[[DaemonInfo], Any]
DisconnectedHandler = Callable[[str], Any]


class ConnectionClosed(ConnectionError):
    """Raised out of a pending `request()` when the connection drops before
    a response arrives."""


async def _maybe_await(value: Any) -> None:
    """Await `value` if it is awaitable (lets callbacks be sync or async)."""
    if value is not None and asyncio.iscoroutine(value):
        await value


class AsyncIpcClient:
    """One JSON-RPC connection to tunerd at a time, with request/response
    matching by id, notification dispatch, and an optional reconnect loop.

    Not thread-safe: every method must run on the event loop that owns it
    (see `IpcBridge` for the thread-crossing wrapper).
    """

    def __init__(
        self,
        endpoint: str,
        *,
        client_name: str = CLIENT_NAME,
        version: str = CLIENT_VERSION,
        on_notification: NotificationHandler | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        backoff_min: float = BACKOFF_MIN_S,
        backoff_max: float = BACKOFF_MAX_S,
    ):
        self.endpoint = endpoint
        self.client_name = client_name
        self.version = version
        self.protocol_version = PROTOCOL_VERSION
        self.on_notification = on_notification
        self.request_timeout = request_timeout
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max

        self.connected = False
        self.last_daemon_info: HelloResult | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._stop_requested = False

    # -- connection lifecycle ------------------------------------------

    async def _open_connection(self) -> tuple[Any, Any]:
        if sys.platform == "win32":
            from client.windows_pipe import open_windows_pipe

            return await open_windows_pipe(self.endpoint, timeout=self.request_timeout)
        return await asyncio.open_unix_connection(path=self.endpoint)

    async def connect(self, timeout: float | None = None) -> HelloResult:
        """Open a connection and perform the `hello` handshake. Raises on
        any failure to connect or on a `hello` error/timeout."""
        reader, writer = await asyncio.wait_for(self._open_connection(), timeout=timeout or self.request_timeout)
        self._reader = reader
        self._writer = writer
        self._pending.clear()
        self._next_id = 1
        self._read_task = asyncio.create_task(self._read_loop(), name="ipc-client-read")
        try:
            result = await self.request(
                METHOD_HELLO,
                {
                    "client": self.client_name,
                    "version": self.version,
                    "protocol": self.protocol_version,
                    "capabilities": {},
                },
                timeout=timeout,
            )
            info = HelloResult.from_dict(result)
            if info.protocol_major != protocol_major(self.protocol_version):
                raise JsonRpcError(
                    ERROR_INCOMPATIBLE_PROTOCOL,
                    f"client protocol {self.protocol_version} is incompatible with daemon protocol {info.protocol}",
                    {"client_protocol": self.protocol_version, "daemon_protocol": info.protocol},
                )
        except BaseException:
            await self.close()
            raise
        self.last_daemon_info = info
        self.connected = True
        return info

    def supports(self, name: str, min_version: int = 1) -> bool:
        """Whether the connected daemon negotiated an optional capability."""
        return bool(
            self.connected
            and self.last_daemon_info is not None
            and self.last_daemon_info.supports(name, min_version)
        )

    async def _read_loop(self) -> None:
        try:
            while True:
                assert self._reader is not None
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    msg = decode(line)
                except Exception:
                    log.warning("dropping malformed line from daemon", exc_info=True)
                    continue
                if is_notification(msg):
                    method = msg.get("method")
                    params = msg.get("params") or {}
                    if isinstance(method, str) and self.on_notification is not None:
                        try:
                            self.on_notification(method, params)
                        except Exception:
                            log.exception("notification handler raised for %s", method)
                else:
                    req_id = msg.get("id")
                    fut = self._pending.pop(req_id, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            raise
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            self.connected = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionClosed("connection to tunerd closed"))
            self._pending.clear()

    async def close(self) -> None:
        """Tear down the current connection (idempotent)."""
        task = self._read_task
        self._read_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=self.request_timeout)
            except (asyncio.CancelledError, Exception):
                pass
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=self.request_timeout)
            except Exception:
                pass
        self.connected = False
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionClosed("connection to tunerd closed"))
        self._pending.clear()

    # -- requests --------------------------------------------------------

    async def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> Any:
        if self._writer is None:
            raise ConnectionClosed("not connected to tunerd")
        req_id = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        msg = make_request(method, params, req_id)
        try:
            data = encode(msg)
        except Exception as exc:
            self._pending.pop(req_id, None)
            raise ValueError(f"cannot encode request {method!r}: {exc}") from exc
        try:
            async with self._write_lock:
                if self._writer is None:
                    raise ConnectionClosed("not connected to tunerd")
                self._writer.write(data)
                await asyncio.wait_for(self._writer.drain(), timeout=timeout or self.request_timeout)
            resp = await asyncio.wait_for(fut, timeout=timeout or self.request_timeout)
        finally:
            self._pending.pop(req_id, None)
        if is_error(resp):
            raise JsonRpcError.from_dict(resp["error"])
        return resp["result"]

    # -- reconnect loop ----------------------------------------------------

    def stop(self) -> None:
        """Request that `run_forever()` exit after the current attempt."""
        self._stop_requested = True

    async def run_forever(
        self,
        on_connected: ConnectedHandler | None = None,
        on_disconnected: DisconnectedHandler | None = None,
    ) -> None:
        """Connect, stay connected, and reconnect with exponential backoff
        (0.5..8 s) on any disconnect, until `stop()` is called."""
        self._stop_requested = False
        backoff = self.backoff_min
        while not self._stop_requested:
            try:
                info = await self.connect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if on_disconnected is not None:
                    await _maybe_await(on_disconnected(str(exc)))
                if self._stop_requested:
                    break
                await asyncio.sleep(backoff)
                backoff = min(self.backoff_max, backoff * 2)
                continue

            backoff = self.backoff_min
            if on_connected is not None:
                await _maybe_await(on_connected(info))

            reason = "disconnected"
            try:
                assert self._read_task is not None
                await self._read_task
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = str(exc)
            await self.close()
            if on_disconnected is not None:
                await _maybe_await(on_disconnected(reason))
            if self._stop_requested:
                break
            await asyncio.sleep(backoff)
            backoff = min(self.backoff_max, backoff * 2)

    async def stop_and_close(self) -> None:
        """Stop the reconnect loop (if running) and close any live
        connection; used for a clean shutdown."""
        self.stop()
        if self._read_task is not None:
            self._read_task.cancel()
        await self.close()


# ---------------------------------------------------------------------------
# Qt bridge
# ---------------------------------------------------------------------------


class _LoopThread(QThread):
    """A QThread whose run() owns a fresh asyncio event loop for its
    lifetime (docs/ARCHITECTURE.md: "IpcBridge(QObject) owns an asyncio
    loop in a QThread")."""

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()

    def run(self) -> None:  # noqa: D102 - QThread override
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout)

    def request_stop(self) -> None:
        loop = self.loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)


class IpcBridge(QObject):
    """Qt-facing wrapper around `AsyncIpcClient`. Owns a background
    `QThread` running the asyncio reconnect loop and re-emits daemon
    notifications as Qt signals on the thread that constructed this
    object (normally the GUI thread); the GUI thread itself never blocks
    on IPC.
    """

    connected = Signal(object)  # DaemonInfo
    disconnected = Signal(str)
    telemetry = Signal(object)  # TelemetrySample
    state = Signal(object)  # GpuState
    watchdog = Signal(dict)
    log = Signal(dict)
    error = Signal(str)

    # Internal: used to marshal call()/on_result/on_error callbacks back
    # onto this object's own thread (the thread it was constructed on),
    # regardless of which thread actually ran the coroutine.
    _invoke_result = Signal(object, object)
    _invoke_error = Signal(object, str)

    def __init__(
        self,
        endpoint: str,
        *,
        client_name: str = CLIENT_NAME,
        version: str = CLIENT_VERSION,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self.endpoint = endpoint
        self._client_name = client_name
        self._version = version
        self._client: AsyncIpcClient | None = None
        self._subscriptions: dict[str, float] = {}
        self._started = False

        self._invoke_result.connect(self._on_invoke_result)
        self._invoke_error.connect(self._on_invoke_error)

        self._thread = _LoopThread(self)
        self._thread.start()
        self._thread.wait_ready()

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._thread.loop

    def subscribed_hz(self, gpu: str) -> float | None:
        """The telemetry rate this bridge has asked the daemon for on `gpu`,
        or None when it has not subscribed.

        Pure local bookkeeping: reading it never touches the daemon and
        never reads hardware. It exists so a view can state the notification
        cadence it is actually being fed at instead of hardcoding a claim.
        """
        return self._subscriptions.get(gpu)

    # -- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Begin the connect/reconnect loop. Idempotent; call once after
        wiring up signal connections."""
        if self._started:
            return
        self._started = True
        loop = self._thread.loop
        assert loop is not None
        self._client = AsyncIpcClient(
            self.endpoint,
            client_name=self._client_name,
            version=self._version,
            on_notification=self._handle_notification,
        )
        asyncio.run_coroutine_threadsafe(self._run(), loop)

    async def _run(self) -> None:
        assert self._client is not None
        await self._client.run_forever(
            on_connected=self._handle_connected,
            on_disconnected=self._handle_disconnected,
        )

    def _handle_connected(self, info: DaemonInfo) -> None:
        client = self._client
        if client is not None:
            for gpu, hz in list(self._subscriptions.items()):
                asyncio.ensure_future(client.request(METHOD_SUBSCRIBE, {"gpu": gpu, "hz": hz}))
        self.connected.emit(info)

    def _handle_disconnected(self, reason: str) -> None:
        self.disconnected.emit(reason)

    def _handle_notification(self, method: str, params: dict) -> None:
        # Runs on the loop thread; Qt queues these signal emissions to the
        # receiver's thread automatically (AutoConnection across threads).
        if method == NOTIFY_TELEMETRY:
            try:
                self.telemetry.emit(TelemetrySample.from_dict(params))
            except (KeyError, ValueError, TypeError):
                log.exception("malformed telemetry notification")
        elif method == NOTIFY_STATE_CHANGED:
            try:
                self.state.emit(GpuState.from_dict(params))
            except (KeyError, ValueError, TypeError):
                log.exception("malformed state_changed notification")
        elif method == NOTIFY_WATCHDOG:
            self.watchdog.emit(dict(params))
        elif method == NOTIFY_DAEMON_LOG:
            self.log.emit(dict(params))

    def close(self) -> None:
        """Stop the reconnect loop, close the connection, and join the
        background thread. Safe to call more than once."""
        loop = self._thread.loop
        client = self._client
        if client is not None and loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(client.stop_and_close(), loop)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
        self._thread.request_stop()
        self._thread.wait(5000)

    # -- slots -------------------------------------------------------------

    @Slot(str, dict, object, object)
    def call(
        self,
        method: str,
        params: dict | None = None,
        on_result: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        """Schedule a JSON-RPC request on the IO thread. `on_result`/
        `on_error` are invoked on this object's own thread (queued via Qt),
        never on the IO thread, so it is always safe to touch widgets from
        them."""
        loop = self._thread.loop
        client = self._client
        if client is None or loop is None or not loop.is_running():
            if on_error is not None:
                self._invoke_error.emit(on_error, "not connected to tunerd")
            self.error.emit("not connected to tunerd")
            return

        async def _do() -> None:
            try:
                result = await client.request(method, params or {})
            except JsonRpcError as exc:
                message = str(exc)
                if on_error is not None:
                    self._invoke_error.emit(on_error, message)
                self.error.emit(message)
            except Exception as exc:  # noqa: BLE001 - surface every failure via the callback/signal
                message = str(exc)
                if on_error is not None:
                    self._invoke_error.emit(on_error, message)
                self.error.emit(message)
            else:
                if on_result is not None:
                    self._invoke_result.emit(on_result, result)

        asyncio.run_coroutine_threadsafe(_do(), loop)

    def call_sync(
        self,
        method: str,
        params: dict | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Run a JSON-RPC request and block until the IO thread answers.

        Returns the result, or raises on any failure (not connected,
        timeout, or a daemon error). Use this from a synchronous context
        (e.g. a daemon-backed profile applier) where the caller wants the
        answer inline rather than via a queued callback.
        """
        loop = self._thread.loop
        client = self._client
        if client is None or loop is None or not loop.is_running():
            raise ConnectionError("not connected to tunerd")

        future = asyncio.run_coroutine_threadsafe(
            client.request(method, params or {}, timeout=timeout), loop
        )
        return future.result()

    def call_operation(
        self,
        operation: Callable[[AsyncIpcClient], Awaitable[Any]],
        on_result: Callable[[Any], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        """Run an async client operation on the IO loop without blocking Qt.

        Result and error callbacks are queued back to this bridge's Qt
        thread, matching :meth:`call`.
        """
        loop = self._thread.loop
        client = self._client
        if client is None or loop is None or not loop.is_running():
            if on_error is not None:
                self._invoke_error.emit(on_error, "not connected to tunerd")
            self.error.emit("not connected to tunerd")
            return

        async def _do() -> None:
            try:
                result = await operation(client)
            except Exception as exc:  # noqa: BLE001 - surface every failure via the callback/signal
                message = str(exc)
                if on_error is not None:
                    self._invoke_error.emit(on_error, message)
                self.error.emit(message)
            else:
                if on_result is not None:
                    self._invoke_result.emit(on_result, result)

        asyncio.run_coroutine_threadsafe(_do(), loop)

    def _on_invoke_result(self, callback: Callable[[Any], None], result: Any) -> None:
        try:
            callback(result)
        except RuntimeError as exc:
            # The receiving Qt object (a widget) can be destroyed between
            # scheduling a request and its callback arriving — e.g. during
            # app/window teardown while a request is still in flight. That
            # is a benign race, not a bug in the request itself; swallow
            # only the "already deleted" shiboken/PySide error shape.
            if "already deleted" not in str(exc):
                raise
            log.debug("dropping call() result for a destroyed receiver: %s", exc)

    def _on_invoke_error(self, callback: Callable[[str], None], message: str) -> None:
        try:
            callback(message)
        except RuntimeError as exc:
            if "already deleted" not in str(exc):
                raise
            log.debug("dropping call() error for a destroyed receiver: %s", exc)

    @Slot(str, float)
    def subscribe(self, gpu: str, hz: float = 1.0) -> None:
        self._subscriptions[gpu] = hz
        loop = self._thread.loop
        client = self._client
        if client is not None and client.connected and loop is not None:
            asyncio.run_coroutine_threadsafe(client.request(METHOD_SUBSCRIBE, {"gpu": gpu, "hz": hz}), loop)

    @Slot(str)
    def unsubscribe(self, gpu: str) -> None:
        self._subscriptions.pop(gpu, None)
        loop = self._thread.loop
        client = self._client
        if client is not None and client.connected and loop is not None:
            asyncio.run_coroutine_threadsafe(client.request(METHOD_UNSUBSCRIBE, {"gpu": gpu}), loop)
