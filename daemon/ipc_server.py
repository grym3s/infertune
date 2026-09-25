"""JSON-RPC 2.0 server for tunerd: UNIX socket on Linux (SO_PEERCRED auth,
S5 chmod), secured named pipe on Windows. Dispatches every method in
docs/PROTOCOL.md, tracks per-connection subscriptions, and runs one
telemetry broadcast task per subscribed GPU at the maximum currently
requested rate (0.5..2.0 Hz, capped by `--hz-max`).

Adaptive idle back-off (docs/SAFETY.md S2/S4): while `gpu_busy_percent` is
below `IDLE_BUSY_THRESHOLD_PCT`, the per-GPU telemetry task keeps notifying
subscribers at their requested rate but only actually re-reads sensors at
most once every `IDLE_SENSOR_INTERVAL_S` (9 s, longer than amdgpu's 5 s
autosuspend re-arm window); the notifications in between repeat the last
sample with `awake`/`stale_s` set so nobody sees a frozen HUD. While the fan
table is released and the card is cool the floor is instead
`QUIET_SENSOR_INTERVAL_S` (30 s), because in that state the reads are not
measuring anything the owner can act on: they are the only thing keeping the
card out of the state where its fan stops. Each held sample carries the
daemon's own words for why it is holding (`read_deferred_reason`). This class
also exposes `has_subscribers()`/`latest_sample()` so `Watchdog` can
piggy-back its own thermal check on these samples instead of reading
sensors itself.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import socket
import struct
import sys
import time
from typing import Any, Awaitable, Callable

from shared.profiles import BUILTIN_PROFILE_NAMES, builtin_profiles
from shared.version import __version__
from shared.protocol import (
    AutoSwitchRule,
    ClockSample,
    HelloResult,
    DaemonStatus,
    ERROR_DRIVER_ERROR,
    ERROR_INVALID_PARAMS,
    ERROR_INCOMPATIBLE_PROTOCOL,
    ERROR_LOCKED,
    ERROR_METHOD_NOT_FOUND,
    ERROR_UNAUTHORIZED,
    ERROR_UNSUPPORTED,
    FAN_CONTROLS,
    FramingError,
    JsonRpcError,
    METHOD_APPLY_PROFILE,
    METHOD_DAEMON_STATUS,
    METHOD_DELETE_PROFILE,
    METHOD_GET_LIMITS,
    METHOD_GET_STATE,
    METHOD_GET_TELEMETRY,
    METHOD_HELLO,
    METHOD_LIST_GPUS,
    METHOD_LIST_PROFILES,
    METHOD_MOCK_LOAD,
    METHOD_RESET_DEFAULTS,
    METHOD_SAVE_PROFILE,
    METHOD_SET_AUTO_SWITCH,
    METHOD_SET_CLOCK_OFFSET,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
    METHOD_SET_POWER_CAP,
    METHOD_SET_VOLTAGE_OFFSET,
    METHOD_SHUTDOWN,
    METHOD_SUBSCRIBE,
    METHOD_UNSUBSCRIBE,
    NOTIFY_STATE_CHANGED,
    NOTIFY_TELEMETRY,
    Profile,
    PROTOCOL_VERSION,
    REQUEST_METHODS,
    TempSample,
    TelemetrySample,
    decode,
    encode,
    make_error,
    make_notification,
    make_result,
    protocol_major,
)

from .drivers.base import BaseDriver
from .state import DaemonState
from .watchdog import Watchdog

log = logging.getLogger("tunerd.ipc")

#: Reported in DaemonInfo.version / DaemonStatus (kept in sync with pyproject.toml).
DAEMON_VERSION = __version__

MIN_TELEMETRY_HZ = 0.5
MAX_TELEMETRY_HZ = 2.0

#: Busy-percent threshold below which a subscribed GPU is considered idle
#: for cadence purposes (docs body item 2). At/above this, sensors are
#: read at the full subscribed rate; below it, reads back off.
IDLE_BUSY_THRESHOLD_PCT = 5.0

#: Minimum spacing between real sensor reads while idle, in seconds.
#: Deliberately longer than amdgpu's ~5 s autosuspend re-arm window so an
#: idle subscriber does not itself keep the card perpetually awake
#: (docs/SAFETY.md S2/S4).
IDLE_SENSOR_INTERVAL_S = 9.0

#: Minimum spacing between real sensor reads while the OD fan table is
#: released and the card is cool, in seconds. In that state the fan is the
#: firmware's and the card reaches 0 RPM only by sleeping, so the read is
#: what has to give way: measured on the R9700, a subscriber on the idle
#: floor still left the card in D0 for the five seconds of every nine after
#: each read (`power/autosuspend_delay_ms = 5000`), and the fan never
#: stopped. Thirty seconds is still 6x the autosuspend window (on the
#: measured hardware 100 s of every 120 s the card is free to sleep), and
#: short enough that a workload starting while the table is released gets
#: the configured curve, and the thermal check, within half a minute. While
#: the firmware holds the fan it is also the thing protecting the card, which
#: is what makes the longer window safe (docs/SAFETY.md S2).
QUIET_SENSOR_INTERVAL_S = 30.0


class Connection:
    """One connected client: its transport plus per-connection subscription
    state (`gpu -> requested hz`)."""

    def __init__(self, conn_id: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.id = conn_id
        self.reader = reader
        self.writer = writer
        self.uid: int | None = None
        self.subscriptions: dict[str, float] = {}
        self._write_lock = asyncio.Lock()

    async def send(self, msg: dict[str, Any]) -> None:
        try:
            data = encode(msg)
        except FramingError:
            log.warning("dropping outbound message that exceeds the framing cap")
            return
        async with self._write_lock:
            if self.writer.is_closing():
                return
            try:
                self.writer.write(data)
                await self.writer.drain()
            except (ConnectionResetError, BrokenPipeError, OSError):
                pass


class IpcServer:
    """Owns the listening socket/pipe, every live `Connection`, and the
    JSON-RPC method dispatch table."""

    def __init__(
        self,
        driver: BaseDriver,
        state: DaemonState,
        socket_path: str,
        *,
        mock: bool,
        platform: str,
        hz_max: float = MAX_TELEMETRY_HZ,
        on_shutdown: Callable[[], Awaitable[None]] | None = None,
        watchdog: Watchdog | None = None,
        idle_sensor_interval_s: float = IDLE_SENSOR_INTERVAL_S,
        quiet_sensor_interval_s: float = QUIET_SENSOR_INTERVAL_S,
    ):
        self.driver = driver
        self.state = state
        self.watchdog = watchdog
        self.socket_path = socket_path
        self.mock = mock
        self.platform = platform
        self.hz_max = max(MIN_TELEMETRY_HZ, min(MAX_TELEMETRY_HZ, hz_max))
        self._on_shutdown = on_shutdown
        #: The two sensor-read floors of the subscribed telemetry loop, in
        #: seconds: the idle one, and the longer one for a released, cool card
        #: (see the constants above). Injectable so tests do not have to wait
        #: out real seconds, exactly like `Watchdog.poll_interval_s`.
        self._idle_sensor_interval_s = float(idle_sensor_interval_s)
        self._quiet_sensor_interval_s = float(quiet_sensor_interval_s)

        self._server: Any = None
        self._connections: dict[int, Connection] = {}
        self._next_conn_id = 0
        self._telemetry_tasks: dict[str, asyncio.Task] = {}
        self._mutation_locks: dict[str, asyncio.Lock] = {}
        self._inflight_mutations: set[asyncio.Task] = set()
        self._stopping_mutations = False
        #: Last sample actually read from hardware per gpu (subscribed
        #: cadence loop only; docs body item 1/2), used both to repeat a
        #: sample with `stale_s` set while backed off, and to let the
        #: watchdog piggy-back its thermal check on subscriber telemetry
        #: instead of polling sensors itself.
        self._latest_samples: dict[str, tuple[Any, float]] = {}
        self._start_ts = time.monotonic()
        self._own_uid = os.getuid() if hasattr(os, "getuid") else None

        self._dispatch: dict[str, Callable[[Connection, dict], Awaitable[Any]]] = {
            METHOD_HELLO: self._h_hello,
            METHOD_LIST_GPUS: self._h_list_gpus,
            METHOD_GET_LIMITS: self._h_get_limits,
            METHOD_GET_STATE: self._h_get_state,
            METHOD_GET_TELEMETRY: self._h_get_telemetry,
            METHOD_SUBSCRIBE: self._h_subscribe,
            METHOD_UNSUBSCRIBE: self._h_unsubscribe,
            METHOD_SET_POWER_CAP: self._h_set_power_cap,
            METHOD_SET_VOLTAGE_OFFSET: self._h_set_voltage_offset,
            METHOD_SET_CLOCK_OFFSET: self._h_set_clock_offset,
            METHOD_SET_FAN_MODE: self._h_set_fan_mode,
            METHOD_SET_FAN_CURVE: self._h_set_fan_curve,
            METHOD_APPLY_PROFILE: self._h_apply_profile,
            METHOD_RESET_DEFAULTS: self._h_reset_defaults,
            METHOD_LIST_PROFILES: self._h_list_profiles,
            METHOD_SAVE_PROFILE: self._h_save_profile,
            METHOD_DELETE_PROFILE: self._h_delete_profile,
            METHOD_SET_AUTO_SWITCH: self._h_set_auto_switch,
            METHOD_DAEMON_STATUS: self._h_daemon_status,
            METHOD_SHUTDOWN: self._h_shutdown,
            METHOD_MOCK_LOAD: self._h_mock_load,
        }

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._stopping_mutations = False
        if self.platform == "windows":
            await self._start_windows()
        else:
            await self._start_unix()

    async def _start_unix(self) -> None:
        directory = os.path.dirname(self.socket_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        if os.path.exists(self.socket_path):
            os.remove(self.socket_path)
        self._server = await asyncio.start_unix_server(self._client_connected, path=self.socket_path)
        # docs/SAFETY.md S5: 0660 for the production root:tunerd socket,
        # 0600 for the per-user --mock/dev socket. The systemd unit sets the
        # daemon's egid to tunerd so the group comes from the process, but the
        # desktop app's pkexec spawn runs with egid=root — set the group
        # explicitly (root only) so tunerd-group clients can connect either
        # way (observed 2026-09-14: app-spawned daemon left the socket
        # root:root and the GUI showed a spurious "session lacks the tunerd
        # group" banner).
        os.chmod(self.socket_path, 0o600 if self.mock else 0o660)
        if not self.mock and os.geteuid() == 0:
            try:
                import grp

                os.chown(self.socket_path, 0, grp.getgrnam("tunerd").gr_gid)
                os.chmod(self.socket_path, 0o660)
            except (KeyError, OSError) as exc:
                log.warning("could not set socket group to 'tunerd': %s", exc)

    async def _start_windows(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("windows IPC transport requested on a non-Windows platform")
        from .windows_pipe import WindowsPipeServer

        self._server = WindowsPipeServer(self.socket_path, self._client_connected, mock=self.mock)
        await self._server.start()

    async def stop(self) -> None:
        # Reject new and queued writes, then drain every mutation admitted
        # before this point. Tasks register before waiting for a GPU lock.
        self._stopping_mutations = True
        if self._inflight_mutations:
            await asyncio.gather(*list(self._inflight_mutations), return_exceptions=True)
        for task in list(self._telemetry_tasks.values()):
            task.cancel()
        for task in list(self._telemetry_tasks.values()):
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._telemetry_tasks.clear()
        for conn in list(self._connections.values()):
            conn.writer.close()
        self._connections.clear()
        if self._server is not None:
            if self.platform == "windows":
                await self._server.stop()
            else:
                self._server.close()
                try:
                    await self._server.wait_closed()
                except Exception:
                    pass
            self._server = None
        if self.platform != "windows" and os.path.exists(self.socket_path):
            try:
                os.remove(self.socket_path)
            except OSError:
                pass

    # -- connection handling -------------------------------------------

    async def _client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn_id = self._next_conn_id
        self._next_conn_id += 1
        conn = Connection(conn_id, reader, writer)
        if self.platform != "windows":
            conn.uid = self._peer_uid(writer)
        self._connections[conn_id] = conn
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                await self._handle_line(conn, line)
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            for gpu in list(conn.subscriptions):
                self._unsubscribe_conn(conn, gpu)
            self._connections.pop(conn_id, None)
            if not writer.is_closing():
                writer.close()

    @staticmethod
    def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
        sock: socket.socket | None = writer.get_extra_info("socket")
        if sock is None or not hasattr(socket, "SO_PEERCRED"):
            return None
        try:
            creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", creds)
            return uid
        except OSError:
            return None

    async def _handle_line(self, conn: Connection, line: bytes) -> None:
        try:
            msg = decode(line)
        except FramingError as exc:
            await conn.send(make_error(None, JsonRpcError(ERROR_INVALID_PARAMS, f"framing error: {exc}")))
            return

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            await conn.send(make_error(req_id, JsonRpcError(ERROR_INVALID_PARAMS, "'params' must be an object")))
            return

        handler = self._dispatch.get(method) if isinstance(method, str) else None
        if handler is None:
            await conn.send(make_error(req_id, JsonRpcError(ERROR_METHOD_NOT_FOUND, f"unknown method {method!r}")))
            return

        try:
            result = await handler(conn, params)
        except JsonRpcError as exc:
            await conn.send(make_error(req_id, exc))
            return
        except Exception as exc:  # noqa: BLE001 - convert to a wire error, never crash the connection
            log.exception("unhandled error dispatching %s", method)
            await conn.send(make_error(req_id, JsonRpcError(ERROR_DRIVER_ERROR, str(exc))))
            return
        await conn.send(make_result(req_id, result))

    # -- shared helpers ------------------------------------------------

    async def _call_driver(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    @staticmethod
    def _require_gpu(params: dict) -> str:
        gpu = params.get("gpu")
        if not isinstance(gpu, str) or not gpu:
            raise JsonRpcError(ERROR_INVALID_PARAMS, "missing or invalid 'gpu' param")
        return gpu

    def _check_not_locked(self, gpu: str) -> None:
        if self.watchdog is not None and self.watchdog.is_locked(gpu):
            raise JsonRpcError(ERROR_LOCKED, f"gpu {gpu} is held by the watchdog in an emergency state")

    async def _after_mutation(self, state) -> None:
        self.state.record_applied(state)
        await self.notify_all(NOTIFY_STATE_CHANGED, state.to_dict())

    def _gpu_mutation_lock(self, gpu: str) -> asyncio.Lock:
        return self._mutation_locks.setdefault(gpu, asyncio.Lock())

    async def _run_gpu_mutation(self, gpu: str, operation: Callable[[], Awaitable[Any]]) -> Any:
        """Keep a hardware write and its recorded read-back behind one GPU barrier.

        The work is detached from the client handler once admitted. Client
        cancellation cannot release the barrier while a threadpool driver
        call is still writing hardware.
        """
        if self._stopping_mutations:
            raise JsonRpcError(ERROR_LOCKED, "daemon is stopping; mutation refused")
        lock = self._gpu_mutation_lock(gpu)

        async def complete() -> Any:
            async with lock:
                if self._stopping_mutations:
                    raise JsonRpcError(ERROR_LOCKED, "daemon is stopping; queued mutation refused")
                self._check_not_locked(gpu)
                state = await operation()
                await self._after_mutation(state)
                return state

        # Track the task before its first await, including time spent queued
        # for another mutation. A client timeout/cancel cannot drop it.
        task = asyncio.create_task(complete(), name=f"tunerd-mutation-{gpu}")
        self._inflight_mutations.add(task)

        def finished(done: asyncio.Task) -> None:
            self._inflight_mutations.discard(done)
            if not done.cancelled():
                done.exception()  # consume a failure if the client disconnected

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def notify_all(self, method: str, params: dict) -> None:
        """Broadcast a notification to every connected client. Used for
        state_changed/watchdog/daemon_log, which are not per-subscription."""
        msg = make_notification(method, params)
        for conn in list(self._connections.values()):
            await conn.send(msg)

    # -- telemetry subscriptions -----------------------------------------

    def _unsubscribe_conn(self, conn: Connection, gpu: str) -> None:
        conn.subscriptions.pop(gpu, None)
        if not any(gpu in c.subscriptions for c in self._connections.values()):
            task = self._telemetry_tasks.pop(gpu, None)
            if task is not None:
                task.cancel()

    def _ensure_telemetry_task(self, gpu: str) -> None:
        if gpu in self._telemetry_tasks:
            return
        self._telemetry_tasks[gpu] = asyncio.create_task(self._telemetry_loop(gpu), name=f"tunerd-telemetry-{gpu}")

    def _quiet_gate(self, gpu: str) -> tuple[bool, str | None]:
        """The watchdog's fan-gate answer for `gpu`: whether the daemon should
        stop reading its sensors, and the reason in the daemon's own words.

        Duck-typed like every other watchdog call the server makes, and
        answered from the watchdog's in-memory gate state, so asking costs no
        hardware read. With no watchdog (or one that does not implement it)
        the answer is "read normally": the loop then behaves exactly as it did
        before the quiet floor existed.
        """
        watchdog = self.watchdog
        if watchdog is None:
            return False, None
        getter = getattr(watchdog, "telemetry_quiet", None)
        if getter is None:
            return False, None
        try:
            quiet, reason = getter(gpu)
        except Exception:  # noqa: BLE001 - a gate that cannot answer is not a reason to stop reading
            log.debug("fan gate did not answer for %s", gpu, exc_info=True)
            return False, None
        return bool(quiet), reason if quiet else None

    def _fan_control(self, gpu: str) -> str | None:
        """The watchdog's fan-gate answer for `gpu`: who is driving the fan
        right now, or `None` when this run has not asserted a side.

        Duck-typed like every other watchdog call the server makes, and
        answered from the watchdog's in-memory gate state, so asking costs no
        hardware read. With no watchdog (or one that does not implement it)
        the answer is `None`: the client then shows the fan's owner as
        unknown rather than naming a side the daemon never asserted.
        """
        watchdog = self.watchdog
        if watchdog is None:
            return None
        getter = getattr(watchdog, "fan_control", None)
        if getter is None:
            return None
        try:
            control = getter(gpu)
        except Exception:  # noqa: BLE001 - a gate that cannot answer is not a reason to drop the sample
            log.debug("fan gate did not answer for %s", gpu, exc_info=True)
            return None
        return control if control in FAN_CONTROLS else None

    async def _pm_safe_awake(self, gpu: str, fallback: bool) -> bool:
        """Whether `gpu` is active right now, from the PM-safe `is_awake()`
        check only, or `fallback` when even that cannot be answered.

        Used while the loop is holding its sensor reads: the card's PM state
        is the one thing that stays readable at any rate and at no cost to the
        card (docs/SAFETY.md S2), so a card that has just been allowed to
        sleep is reported asleep immediately instead of holding a stale
        "awake" for the length of the quiet interval.
        """
        try:
            return bool(await self._call_driver(self.driver.is_awake, gpu))
        except Exception:  # noqa: BLE001 - an unreadable state keeps the last known one
            return fallback

    def _deferred_reason(
        self, *, quiet: bool, quiet_reason: str | None, awake: bool
    ) -> str:
        """The daemon's own words for a sample it is holding rather than
        re-reading. Carried to the client as `read_deferred_reason` so a view
        can say why a number is old (docs/SAFETY.md S2, docs/PROTOCOL.md)."""
        if quiet:
            if not awake:
                return (
                    "the card is runtime-suspended, so nothing is driving the fan; the "
                    "daemon is not waking it to read one (the fan table is with the firmware)"
                )
            return (
                f"the daemon is not reading the sensors so the card can sleep: {quiet_reason}"
            )
        return (
            f"the card is idle: the daemon reads its sensors at most once every "
            f"{self._idle_sensor_interval_s:g} s so the reads do not re-arm its autosuspend"
        )

    def _held_sample(
        self,
        last: TelemetrySample,
        *,
        quiet: bool,
        quiet_reason: str | None,
        awake: bool,
        stale_s: float,
    ) -> TelemetrySample:
        """The sample to publish while the loop is holding its sensor read.

        Two shapes, and the difference matters to a viewer:
          - the card is still active: the last real reading, re-stamped, with
            `stale_s` saying how old it is (unchanged behaviour);
          - the card has since gone to sleep (`quiet` only, where the loop
            polls the PM files): a suspended card cannot be read, so this is
            reported the way the driver reports a sleeping card, nulls and all
            (`read_telemetry`), rather than handing a view last-awake numbers
            as if they were current measurements (docs/SAFETY.md S2). The
            fan reading from while the card was awake is exactly the number
            that must not be shown as the fan's current speed.
        """
        reason = self._deferred_reason(quiet=quiet, quiet_reason=quiet_reason, awake=awake)
        if quiet and not awake:
            return TelemetrySample(
                gpu=last.gpu,
                ts=time.time(),
                awake=False,
                temp_c=TempSample(junction=None, edge=None, memory=None),
                power_w=None,
                fan_rpm=None,
                fan_pwm_pct=None,
                clock_mhz=ClockSample(gfx=None, mem=None),
                busy_pct=None,
                vram_used_mb=None,
                voltage_mv=None,
                stale_s=stale_s,
                read_deferred_reason=reason,
            )
        return dataclasses.replace(
            last,
            ts=time.time(),
            awake=awake,
            stale_s=stale_s,
            read_deferred_reason=reason,
        )

    async def _telemetry_loop(self, gpu: str) -> None:
        last_sample = None
        last_read_monotonic: float | None = None
        try:
            while True:
                subscribers = [c for c in self._connections.values() if gpu in c.subscriptions]
                if not subscribers:
                    return
                hz = max(c.subscriptions[gpu] for c in subscribers)
                hz = max(MIN_TELEMETRY_HZ, min(MAX_TELEMETRY_HZ, hz, self.hz_max))

                quiet, quiet_reason = self._quiet_gate(gpu)
                now = time.monotonic()
                # Adaptive cadence (docs/SAFETY.md S2/S4, docs body item 2):
                # a real sensor read happens every tick while busy, but at
                # most once per IDLE_SENSOR_INTERVAL_S while idle/unknown, and
                # at most once per QUIET_SENSOR_INTERVAL_S while the fan table
                # is released and the card is cool, since the read itself
                # re-arms amdgpu's autosuspend and would then be the only
                # thing keeping the card (and so its fan) awake.
                should_read = last_sample is None
                if not should_read:
                    assert last_sample is not None
                    busy = last_sample.busy_pct
                    if busy is not None and busy >= IDLE_BUSY_THRESHOLD_PCT:
                        should_read = True
                    else:
                        floor_s = (
                            self._quiet_sensor_interval_s if quiet else self._idle_sensor_interval_s
                        )
                        if last_read_monotonic is None or (now - last_read_monotonic) >= floor_s:
                            should_read = True

                sample = None
                if should_read:
                    try:
                        fresh = await self._call_driver(self.driver.read_telemetry, gpu)
                        sample = dataclasses.replace(fresh, stale_s=0.0, read_deferred_reason=None)
                        last_sample = sample
                        last_read_monotonic = now
                        self._latest_samples[gpu] = (sample, now)
                    except JsonRpcError as exc:
                        log.warning("telemetry read failed for %s: %s", gpu, exc)
                elif last_sample is not None:
                    stale_s = now - last_read_monotonic if last_read_monotonic is not None else 0.0
                    awake = last_sample.awake
                    if quiet:
                        awake = await self._pm_safe_awake(gpu, last_sample.awake)
                    sample = self._held_sample(
                        last_sample,
                        quiet=quiet,
                        quiet_reason=quiet_reason,
                        awake=awake,
                        stale_s=stale_s,
                    )

                if sample is not None:
                    #: Who is driving this card's fan right now, attached to
                    #: every sample (fresh or held) from the watchdog's own
                    #: gate state. A view keys "the fan is stopped" on this
                    #: together with a sleeping card, and "unknown" on its
                    #: absence, so it must ride every sample rather than only
                    #: the ones that happen to carry a deferred reason.
                    sample = dataclasses.replace(sample, fan_control=self._fan_control(gpu))
                    notif = make_notification(NOTIFY_TELEMETRY, sample.to_dict())
                    for conn in subscribers:
                        await conn.send(notif)
                await asyncio.sleep(1.0 / hz)
        except asyncio.CancelledError:
            raise
        finally:
            self._telemetry_tasks.pop(gpu, None)
            self._latest_samples.pop(gpu, None)

    def has_subscribers(self, gpu: str) -> bool:
        """True if at least one connection currently subscribes to `gpu`'s
        telemetry (used by `Watchdog` to decide whether it may piggy-back
        its thermal check on this loop's samples instead of reading
        sensors itself, docs/SAFETY.md S2/S4)."""
        return gpu in self._telemetry_tasks

    def latest_sample(self, gpu: str):
        """Most recent real (non-repeated) `TelemetrySample` this loop
        actually read for `gpu`, or `None` if nobody subscribes / nothing
        has been read yet."""
        entry = self._latest_samples.get(gpu)
        return entry[0] if entry is not None else None


    # -- method handlers ---------------------------------------------------

    async def _h_hello(self, conn: Connection, params: dict) -> dict:
        client = params.get("client")
        version = params.get("version")
        if not isinstance(client, str) or not isinstance(version, str):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "hello requires {client: str, version: str}")
        client_protocol = params.get("protocol", PROTOCOL_VERSION)
        try:
            major = protocol_major(client_protocol)
        except ValueError as exc:
            raise JsonRpcError(ERROR_INVALID_PARAMS, str(exc)) from exc
        if major != protocol_major(PROTOCOL_VERSION):
            raise JsonRpcError(
                ERROR_INCOMPATIBLE_PROTOCOL,
                f"client protocol {client_protocol} is incompatible with daemon protocol {PROTOCOL_VERSION}",
                {"client_protocol": client_protocol, "daemon_protocol": PROTOCOL_VERSION},
            )
        info = HelloResult(
            name="tunerd",
            version=DAEMON_VERSION,
            platform=self.platform,
            mock=self.mock,
            pid=os.getpid(),
            socket=self.socket_path,
            driver=self.driver.name,
            capabilities={"runtime_evidence": 1, "eviction_guard": 1} if self.watchdog is not None else {"runtime_evidence": 1},
        )
        return info.to_dict()

    async def _h_list_gpus(self, conn: Connection, params: dict) -> list[dict]:
        gpus = await self._call_driver(self.driver.list_gpus)
        get_capabilities = getattr(self.driver, "get_capabilities", None)
        result = []
        for gpu in gpus:
            item = gpu.to_dict()
            if get_capabilities is not None:
                item["capabilities"] = await self._call_driver(get_capabilities, gpu.id)
            result.append(item)
        return result

    async def _h_get_limits(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        limits = await self._call_driver(self.driver.get_limits, gpu)
        return limits.to_dict()

    async def _h_get_state(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        async with self._gpu_mutation_lock(gpu):
            state = await self._call_driver(self.driver.get_state, gpu)
        return state.to_dict()

    async def _h_get_telemetry(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        sample = await self._call_driver(self.driver.read_telemetry, gpu)
        # Same field as the subscribed notifications carry: a one-shot read
        # must not answer a different question than the stream does.
        return dataclasses.replace(sample, fan_control=self._fan_control(gpu)).to_dict()

    async def _h_subscribe(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        hz = params.get("hz", 1.0)
        if not isinstance(hz, (int, float)) or isinstance(hz, bool):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'hz' must be a number")
        # Validate the GPU exists before subscribing.
        await self._call_driver(self.driver.get_limits, gpu)
        conn.subscriptions[gpu] = max(MIN_TELEMETRY_HZ, min(MAX_TELEMETRY_HZ, float(hz)))
        self._ensure_telemetry_task(gpu)
        return {"subscribed": True}

    async def _h_unsubscribe(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        self._unsubscribe_conn(conn, gpu)
        return {"subscribed": False}

    async def _h_set_power_cap(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        watts = params.get("watts")
        if not isinstance(watts, (int, float)) or isinstance(watts, bool):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'watts' must be a number")
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(gpu, lambda: self._call_driver(self.driver.set_power_cap, gpu, float(watts), wake=wake))
        return state.to_dict()

    async def _h_set_voltage_offset(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        mv = params.get("mv")
        if not isinstance(mv, (int, float)) or isinstance(mv, bool):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'mv' must be a number")
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(gpu, lambda: self._call_driver(self.driver.set_voltage_offset, gpu, int(mv), wake=wake))
        return state.to_dict()

    async def _h_set_clock_offset(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        mhz = params.get("mhz")
        if not isinstance(mhz, (int, float)) or isinstance(mhz, bool):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'mhz' must be a number")
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(gpu, lambda: self._call_driver(self.driver.set_clock_offset, gpu, int(mhz), wake=wake))
        return state.to_dict()

    async def _h_set_fan_mode(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        mode = params.get("mode")
        if mode not in ("auto", "manual", "curve"):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'mode' must be one of auto|manual|curve")
        pwm_pct = params.get("pwm_pct")
        if pwm_pct is not None and (not isinstance(pwm_pct, (int, float)) or isinstance(pwm_pct, bool)):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'pwm_pct' must be a number")
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(
            gpu, lambda: self._call_driver(
                self.driver.set_fan_mode, gpu, mode, int(pwm_pct) if pwm_pct is not None else None, wake=wake
            )
        )
        return state.to_dict()

    async def _h_set_fan_curve(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        points = params.get("points")
        if not isinstance(points, list):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'points' must be a list of [temp_c, pwm_pct] pairs")
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(gpu, lambda: self._call_driver(self.driver.set_fan_curve, gpu, points, wake=wake))
        return state.to_dict()

    async def _apply_profile_fields(self, gpu: str, profile: Profile, wake: bool):
        """Apply every non-null field of `profile` to `gpu`, all-or-nothing
        (docs/SAFETY.md S3): snapshot first, best-effort restore on any
        failure, then return the final read-back GpuState (with `profile`
        set to the applied profile's name)."""
        snapshot = await self._call_driver(self.driver.get_state, gpu)

        async def _apply(target_state) -> None:
            if profile.power_cap_w is not None:
                await self._call_driver(self.driver.set_power_cap, gpu, target_state.power_cap_w, wake=wake)
            if profile.voltage_offset_mv is not None:
                await self._call_driver(self.driver.set_voltage_offset, gpu, target_state.voltage_offset_mv, wake=wake)
            if profile.clock_offset_mhz is not None and target_state.clock_offset_mhz is not None:
                await self._call_driver(self.driver.set_clock_offset, gpu, target_state.clock_offset_mhz, wake=wake)
            if profile.fan is not None:
                fan = target_state.fan
                if fan.mode == "curve" and fan.curve:
                    await self._call_driver(self.driver.set_fan_curve, gpu, fan.curve, wake=wake)
                elif fan.mode == "manual" and fan.pwm_pct is not None:
                    await self._call_driver(self.driver.set_fan_mode, gpu, "manual", fan.pwm_pct, wake=wake)
                else:
                    await self._call_driver(self.driver.set_fan_mode, gpu, "auto", wake=wake)

        # A tiny shim so _apply() can read either the profile's requested
        # values or the snapshot's, without duplicating the branching logic.
        class _Target:
            power_cap_w = profile.power_cap_w
            voltage_offset_mv = profile.voltage_offset_mv
            clock_offset_mhz = profile.clock_offset_mhz
            fan = profile.fan

        try:
            await _apply(_Target)
        except Exception:
            try:

                class _Snapshot:
                    power_cap_w = snapshot.power_cap_w
                    voltage_offset_mv = snapshot.voltage_offset_mv
                    clock_offset_mhz = snapshot.clock_offset_mhz
                    fan = snapshot.fan

                # Re-run against the full snapshot so every field is restored,
                # regardless of which profile fields were actually null.
                await self._call_driver(self.driver.set_power_cap, gpu, snapshot.power_cap_w, wake=wake)
                await self._call_driver(self.driver.set_voltage_offset, gpu, snapshot.voltage_offset_mv, wake=wake)
                if snapshot.clock_offset_mhz is not None:
                    await self._call_driver(self.driver.set_clock_offset, gpu, snapshot.clock_offset_mhz, wake=wake)
                if snapshot.fan.mode == "curve" and snapshot.fan.curve:
                    await self._call_driver(self.driver.set_fan_curve, gpu, snapshot.fan.curve, wake=wake)
                elif snapshot.fan.mode == "manual" and snapshot.fan.pwm_pct is not None:
                    await self._call_driver(self.driver.set_fan_mode, gpu, "manual", snapshot.fan.pwm_pct, wake=wake)
                else:
                    await self._call_driver(self.driver.set_fan_mode, gpu, "auto", wake=wake)
            except Exception:
                log.exception("profile-apply restore failed for %s", gpu)
            raise

        final = await self._call_driver(self.driver.get_state, gpu)
        import dataclasses

        return dataclasses.replace(final, profile=profile.name)

    async def _h_apply_profile(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        profile_dict = params.get("profile")
        if not isinstance(profile_dict, dict):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'profile' must be an object")
        try:
            profile = Profile.from_dict(profile_dict)
        except (KeyError, ValueError, TypeError) as exc:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"invalid profile: {exc}") from exc
        from shared.profiles import validate_profile

        validate_profile(profile)
        wake = bool(params.get("wake", False))
        final_state = await self._run_gpu_mutation(gpu, lambda: self._apply_profile_fields(gpu, profile, wake))
        return final_state.to_dict()

    async def _h_reset_defaults(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        wake = bool(params.get("wake", False))
        state = await self._run_gpu_mutation(gpu, lambda: self._call_driver(self.driver.reset_defaults, gpu, wake=wake))
        return state.to_dict()

    async def _h_list_profiles(self, conn: Connection, params: dict) -> list[dict]:
        profiles = builtin_profiles() + self.state.profiles.load_all()
        return [p.to_dict() for p in profiles]

    async def _h_save_profile(self, conn: Connection, params: dict) -> dict:
        profile_dict = params.get("profile")
        if not isinstance(profile_dict, dict):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'profile' must be an object")
        try:
            profile = Profile.from_dict(profile_dict)
        except (KeyError, ValueError, TypeError) as exc:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"invalid profile: {exc}") from exc
        if profile.name in BUILTIN_PROFILE_NAMES:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"cannot save over the builtin profile {profile.name!r}")
        saved = self.state.profiles.save(profile)
        return saved.to_dict()

    async def _h_delete_profile(self, conn: Connection, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'name' must be a non-empty string")
        if name in BUILTIN_PROFILE_NAMES:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"cannot delete the builtin profile {name!r}")
        deleted = self.state.profiles.delete(name)
        return {"deleted": deleted}

    async def _h_set_auto_switch(self, conn: Connection, params: dict) -> dict:
        rules_raw = params.get("rules")
        if not isinstance(rules_raw, list):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'rules' must be a list")
        try:
            rules = [AutoSwitchRule.from_dict(r) for r in rules_raw]
        except (KeyError, ValueError, TypeError) as exc:
            raise JsonRpcError(ERROR_INVALID_PARAMS, f"invalid auto-switch rule: {exc}") from exc
        saved = self.state.set_auto_switch(rules)
        return {"rules": [r.to_dict() for r in saved]}

    async def _gpu_ids_without_probing(self) -> list[str]:
        """The daemon's GPU ids, asking the driver for its cached discovery
        first and only falling back to a real discovery walk.

        Why (docs/SAFETY.md S2, card t_f9afb696): the GUI polls
        `daemon_status` every 3 s for as long as it is open, and a discovery
        walk re-probes every card — on an awake card that is a burst of
        runtime-PM-referencing sysfs/hwmon reads, which re-arms the card's 5 s
        autosuspend every 3 s and so holds it in D0, and its fan on, for as
        long as the app stays open. The id list changes only when a GPU
        appears or disappears, so answering from the driver's own cache is
        both cheaper and honest.
        """
        getter = getattr(self.driver, "known_gpu_ids", None)
        if getter is not None:
            try:
                cached = getter()
            except Exception:  # noqa: BLE001 - a driver that cannot answer is asked the other way
                log.debug("driver could not report cached GPU ids", exc_info=True)
                cached = None
            if cached:
                return list(cached)
        if self.watchdog is not None:
            return list(self.watchdog.runtime_evidence_snapshot())
        return list(self.state.all_applied())

    async def _h_daemon_status(self, conn: Connection, params: dict) -> dict:
        gpu_ids = await self._gpu_ids_without_probing()
        watchdog_state = self.watchdog.status() if self.watchdog is not None else None
        if watchdog_state is None:
            from shared.protocol import WatchdogState

            watchdog_state = WatchdogState(armed=False, last_event=None)
        runtime_snapshots = self.watchdog.runtime_evidence_snapshot() if self.watchdog is not None else {}
        runtime_evidence = {}
        from shared.protocol import RuntimeEvidence
        for gpu in gpu_ids:
            snapshot = runtime_snapshots.get(gpu)
            if snapshot is None:
                snapshot = {
                    "memory": {"value": None, "availability": "unavailable", "source": "daemon cache", "observed_at": time.monotonic(), "reason": "no watchdog runtime evidence is available"},
                    "guard_ready": False, "guard_coverage": "unavailable", "held_awake_reason": None,
                }
            applied = self.state.last_applied(gpu)
            runtime_evidence[gpu] = RuntimeEvidence.from_dict(snapshot | {
                "reapply_history": self.state.recent_reapply_history(gpu),
                "confirmed_at": applied.ts if applied is not None else None,
            })
        status = DaemonStatus(
            uptime_s=time.monotonic() - self._start_ts,
            connections=len(self._connections),
            driver=self.driver.name,
            gpus=gpu_ids,
            watchdog=watchdog_state,
            applied=self.state.all_applied(),
            runtime_evidence=runtime_evidence,
        )
        result = status.to_dict()
        binding_capability = getattr(self.driver, "binding_capability", None)
        if binding_capability is not None:
            binding = await self._call_driver(binding_capability)
            result["driver_capability"] = {"supported": binding.supported, "reason": binding.reason}
        # Purely additive: the eviction guard's read-only state rides
        # alongside the existing keys. "enabled": False with no GPUs is the
        # honest answer when this server has no watchdog (the guard is not
        # running), never a fabricated measurement.
        if self.watchdog is not None:
            result["eviction_guard"] = self.watchdog.guard_status()
        else:
            from shared import safety

            result["eviction_guard"] = {
                "enabled": False,
                "margin": float(safety.EVICT_GUARD_MARGIN_DEFAULT),
                "gpus": {},
            }
        return result

    async def _h_shutdown(self, conn: Connection, params: dict) -> dict:
        if self.platform != "windows":
            # docs/SAFETY.md S5: only the socket owner's UID may shut the daemon down.
            if self._own_uid is None or conn.uid is None or conn.uid != self._own_uid:
                raise JsonRpcError(ERROR_UNAUTHORIZED, "shutdown must come from the socket owner's UID")
        # Windows named-pipe access control is enforced by the pipe's DACL
        # at connect time, not per-request, so any connected pipe client is
        # by construction the pipe owner (docs/PROTOCOL.md).
        if self._on_shutdown is not None:
            asyncio.create_task(self._on_shutdown())
        return {"ok": True}

    async def _h_mock_load(self, conn: Connection, params: dict) -> dict:
        gpu = self._require_gpu(params)
        pct = params.get("pct")
        if pct is not None and (not isinstance(pct, (int, float)) or isinstance(pct, bool)):
            raise JsonRpcError(ERROR_INVALID_PARAMS, "'pct' must be a number or null")
        setter = getattr(self.driver, "set_test_load_override", None)
        if setter is None:
            raise JsonRpcError(
                ERROR_UNSUPPORTED, f"mock_load is not supported by driver {self.driver.name!r}"
            )
        await self._call_driver(setter, gpu, float(pct) if pct is not None else None)
        return {"ok": True}
