"""Run one asynchronous daemon behind a Windows Service Control Manager host."""

from __future__ import annotations

import asyncio
import threading
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from typing import Protocol


class ServiceReporter(Protocol):
    """The small status surface needed from an SCM adapter."""

    @abstractmethod
    def report_state(self, state: str) -> None: ...

    @abstractmethod
    def report_failure(self, reason: str, code: int) -> None: ...


class _DaemonExit(RuntimeError):
    def __init__(self, code: int):
        self.code = code
        super().__init__(f"tunerd exited with code {code}")


class ServiceLifecycle:
    """Own the daemon's event loop and translate readiness/stop into SCM states.

    The daemon callable sets ``ready`` only after IPC is accepting clients,
    waits for ``stop``, and returns its process exit code after cleanup.
    ``request_stop`` is safe to call from the SCM control thread.
    """

    def __init__(
        self,
        daemon: Callable[[asyncio.Event, asyncio.Event], Awaitable[int]],
        reporter: ServiceReporter,
    ) -> None:
        self.daemon = daemon
        self.reporter = reporter
        self.failure_reason = ""
        self._stop_requested = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_stop: asyncio.Event | None = None

    def request_stop(self) -> None:
        self._stop_requested.set()
        if self._loop is not None and self._async_stop is not None:
            try:
                self._loop.call_soon_threadsafe(self._async_stop.set)
            except RuntimeError:
                pass  # The loop has already closed.

    async def _run_daemon(self) -> int:
        ready = asyncio.Event()
        stop = asyncio.Event()
        self._async_stop = stop
        if self._stop_requested.is_set():
            stop.set()
        daemon_task = asyncio.create_task(self.daemon(ready, stop))
        ready_task = asyncio.create_task(ready.wait())
        stop_task = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait(
                (daemon_task, ready_task, stop_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if daemon_task in done:
                code = await daemon_task
                if code:
                    raise _DaemonExit(code)
                if not ready.is_set() and not stop.is_set():
                    raise RuntimeError("tunerd exited before IPC was ready")
                stop.set()
            elif ready_task in done and not stop.is_set():
                self.reporter.report_state("running")
                done, _ = await asyncio.wait(
                    (daemon_task, stop_task), return_when=asyncio.FIRST_COMPLETED
                )
                if daemon_task in done and not stop.is_set():
                    code = await daemon_task
                    if code:
                        raise _DaemonExit(code)
                    stop.set()

            if stop.is_set():
                self.reporter.report_state("stop-pending")
                code = await daemon_task
                if code:
                    raise _DaemonExit(code)
            return 0
        finally:
            for task in (ready_task, stop_task):
                task.cancel()
            await asyncio.gather(ready_task, stop_task, return_exceptions=True)

    def run(self) -> int:
        loop = asyncio.new_event_loop()
        self._loop = loop
        self.reporter.report_state("start-pending")
        code = 0
        try:
            asyncio.set_event_loop(loop)
            code = loop.run_until_complete(self._run_daemon())
        except Exception as exc:
            code = exc.code if isinstance(exc, _DaemonExit) else 1
            self.failure_reason = str(exc)
            self.reporter.report_failure(self.failure_reason, code)
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            asyncio.set_event_loop(None)
            self._async_stop = None
            self._loop = None
            self.reporter.report_state("stopped")
        return code
