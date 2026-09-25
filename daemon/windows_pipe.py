"""Secured Windows named-pipe server with asyncio stream-compatible clients."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
from concurrent.futures import Future
from typing import Awaitable, Callable

from shared.jsonline_transport import JsonLineStreamReader, JsonLineStreamWriter, WindowsPipeUnavailable

log = logging.getLogger("tunerd.windows_pipe")

PIPE_USER_GROUP = "RadeonTune Users"
LOCAL_PIPE_PREFIX = "\\\\.\\pipe\\"
PIPE_CLIENT_ACCESS = 0x0001 | 0x0002 | 0x0080 | 0x0100 | 0x00020000 | 0x00100000
PIPE_FULL_ACCESS = 0x001F01FF
ERROR_PIPE_CONNECTED = 535
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_OPERATION_ABORTED = 995


def _cancel_synchronous_io(thread_id: int) -> None:
    """Wake a worker blocked in synchronous ReadFile/ConnectNamedPipe."""
    if sys.platform != "win32":
        return
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenThread.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel.OpenThread.restype = ctypes.c_void_p
    kernel.CancelSynchronousIo.argtypes = (ctypes.c_void_p,)
    kernel.CancelSynchronousIo.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = ctypes.c_int
    thread = kernel.OpenThread(0x0001, False, thread_id)  # THREAD_TERMINATE
    if thread:
        try:
            kernel.CancelSynchronousIo(thread)
        finally:
            kernel.CloseHandle(thread)


def _load_api():
    if sys.platform != "win32":
        raise WindowsPipeUnavailable("Windows named pipes require Windows and pywin32")
    try:
        import pywintypes
        import win32api
        import win32con
        import win32file
        import win32pipe
        import win32security
    except ImportError as exc:
        raise WindowsPipeUnavailable(
            "Windows named-pipe APIs are unavailable; repair the RadeonTune pywin32 installation"
        ) from exc
    return pywintypes, win32api, win32con, win32file, win32pipe, win32security


def _security_attributes(api, *, mock: bool):
    pywintypes, win32api, win32con, _, _, win32security = api
    try:
        system_sid = win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None)
        admins_sid = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
        if mock:
            token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                users_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            finally:
                token.Close()
        else:
            local_group = f"{win32api.GetComputerName()}\\{PIPE_USER_GROUP}"
            users_sid, _, sid_type = win32security.LookupAccountName(None, local_group)
            if sid_type != win32security.SidTypeAlias:
                raise WindowsPipeUnavailable(f"{local_group} is not a local Windows group")
        dacl = win32security.ACL()
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, PIPE_FULL_ACCESS, system_sid)
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, PIPE_FULL_ACCESS, admins_sid)
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, PIPE_CLIENT_ACCESS, users_sid)
        descriptor = win32security.SECURITY_DESCRIPTOR()
        descriptor.SetSecurityDescriptorDacl(1, dacl, 0)
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.SECURITY_DESCRIPTOR = descriptor
        attrs.bInheritHandle = 0
        return attrs
    except WindowsPipeUnavailable:
        raise
    except Exception as exc:
        raise WindowsPipeUnavailable(
            f"Cannot secure RadeonTune pipe: create local group '{PIPE_USER_GROUP}' and add the intended user"
        ) from exc


class _PipeHandle:
    def __init__(self, api, handle) -> None:
        self._api = api
        self.handle = handle
        self._lock = threading.Lock()
        self._closed = False
        self._io_threads: set[int] = set()

    def _begin_io(self) -> int:
        thread_id = threading.get_native_id()
        with self._lock:
            self._io_threads.add(thread_id)
        return thread_id

    def _end_io(self, thread_id: int) -> None:
        with self._lock:
            self._io_threads.discard(thread_id)

    def read(self) -> bytes:
        thread_id = self._begin_io()
        try:
            _, data = self._api[3].ReadFile(self.handle, 64 * 1024)
            return data
        except Exception as exc:
            if getattr(exc, "winerror", None) in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_OPERATION_ABORTED):
                return b""
            raise ConnectionResetError("named pipe read failed") from exc
        finally:
            self._end_io(thread_id)

    def write(self, data: bytes) -> None:
        thread_id = self._begin_io()
        try:
            self._api[3].WriteFile(self.handle, data)
        except Exception as exc:
            raise BrokenPipeError("named pipe write failed") from exc
        finally:
            self._end_io(thread_id)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for thread_id in tuple(self._io_threads):
                _cancel_synchronous_io(thread_id)
            cancel = getattr(self._api[3], "CancelIoEx", None)
            if cancel is not None:
                try:
                    cancel(self.handle, None)
                except Exception:
                    pass
            self._api[3].CloseHandle(self.handle)


class WindowsPipeServer:
    """Create a local-only pipe and hand each client to an async IPC handler."""

    def __init__(
        self,
        path: str,
        client_connected: Callable[[JsonLineStreamReader, JsonLineStreamWriter], Awaitable[None]],
        *,
        mock: bool = False,
        _api=None,
    ) -> None:
        self.path = path
        self.client_connected = client_connected
        self.mock = mock
        self._api = _api
        self._security = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listener: _PipeHandle | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._clients: set[_PipeHandle] = set()
        self._futures: set[Future] = set()
        self._lock = threading.Lock()

    def _create_listener(self, *, first: bool) -> _PipeHandle:
        assert self._api is not None
        _, _, _, _, win32pipe, _ = self._api
        access = win32pipe.PIPE_ACCESS_DUPLEX
        if first:
            access |= 0x00080000  # FILE_FLAG_FIRST_PIPE_INSTANCE
        mode = win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT | 0x8
        try:
            handle = win32pipe.CreateNamedPipe(self.path, access, mode, 32, 65536, 65536, 0, self._security)
        except Exception as exc:
            raise WindowsPipeUnavailable(f"Cannot bind secured RadeonTune named pipe {self.path!r}") from exc
        return _PipeHandle(self._api, handle)

    async def start(self) -> None:
        if self._thread is not None:
            return
        if not self.path.startswith(LOCAL_PIPE_PREFIX):
            raise WindowsPipeUnavailable("RadeonTune IPC requires a local Windows named-pipe path")
        self._api = self._api or _load_api()
        self._security = _security_attributes(self._api, mock=self.mock)
        self._loop = asyncio.get_running_loop()
        self._stopping.clear()
        self._listener = self._create_listener(first=True)
        self._thread = threading.Thread(target=self._accept_loop, name="tunerd-pipe-accept", daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        assert self._api is not None and self._loop is not None
        listener = self._listener
        while listener is not None and not self._stopping.is_set():
            thread_id = listener._begin_io()
            try:
                self._api[4].ConnectNamedPipe(listener.handle, None)
            except Exception as exc:
                if getattr(exc, "winerror", None) != ERROR_PIPE_CONNECTED:
                    if not self._stopping.is_set():
                        log.error("named-pipe accept failed: %s", exc)
                    listener.close()
                    break
            finally:
                listener._end_io(thread_id)
            if self._stopping.is_set():
                listener.close()
                break
            try:
                next_listener = self._create_listener(first=False)
            except WindowsPipeUnavailable:
                listener.close()
                log.exception("named-pipe listener could not be renewed")
                break
            self._listener = next_listener
            with self._lock:
                self._clients.add(listener)
            reader = JsonLineStreamReader(listener.read)
            writer = JsonLineStreamWriter(listener.write, listener.close)

            async def serve(r=reader, w=writer, h=listener):
                try:
                    await self.client_connected(r, w)
                finally:
                    w.close()
                    with self._lock:
                        self._clients.discard(h)

            future = asyncio.run_coroutine_threadsafe(serve(), self._loop)
            with self._lock:
                self._futures.add(future)

            def forget(done: Future) -> None:
                with self._lock:
                    self._futures.discard(done)

            future.add_done_callback(forget)
            listener = next_listener
        self._listener = None

    def _wake_listener(self) -> None:
        assert self._api is not None
        _, _, win32con, win32file, win32pipe, _ = self._api
        try:
            win32pipe.WaitNamedPipe(self.path, 100)
            handle = win32file.CreateFile(self.path, PIPE_CLIENT_ACCESS, 0, None, win32con.OPEN_EXISTING, 0, None)
            win32file.CloseHandle(handle)
        except Exception:
            if self._listener is not None:
                self._listener.close()

    async def stop(self) -> None:
        if self._thread is None:
            return
        self._stopping.set()
        await asyncio.to_thread(self._wake_listener)
        with self._lock:
            clients = list(self._clients)
        for handle in clients:
            handle.close()
        await asyncio.to_thread(self._thread.join, 2)
        if self._thread.is_alive():
            raise WindowsPipeUnavailable("named-pipe accept thread did not stop")
        self._thread = None
        with self._lock:
            futures = list(self._futures)
        if futures:
            await asyncio.wait_for(asyncio.gather(*(asyncio.wrap_future(f) for f in futures), return_exceptions=True), 2)

    def close(self) -> None:
        self._stopping.set()

    async def wait_closed(self) -> None:
        await self.stop()
