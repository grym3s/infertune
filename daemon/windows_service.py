"""Windows SCM entrypoint for tunerd (``python -m daemon.windows_service``)."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from pathlib import Path

from .service_lifecycle import ServiceLifecycle

try:
    import servicemanager
except ImportError:
    servicemanager = None

try:
    import win32service
    import win32serviceutil
except ImportError:  # Keep this module importable for cross-platform tests.
    win32service = None
    win32serviceutil = None


async def _run_tunerd(ready: asyncio.Event, stop: asyncio.Event) -> int:
    from .tunerd import amain, parse_args

    return await amain(parse_args([]), ready_event=ready, stop_event=stop)


class _ScmReporter:
    def __init__(self, service: "TunerDService") -> None:
        self._service = service
        self._failure_code = 0
        self._state = "start-pending"
        self._reported = False
        self._lock = threading.Lock()

    def report_state(self, state: str, *, force: bool = False) -> None:
        statuses = {
            "start-pending": win32service.SERVICE_START_PENDING,
            "running": win32service.SERVICE_RUNNING,
            "stop-pending": win32service.SERVICE_STOP_PENDING,
            "stopped": win32service.SERVICE_STOPPED,
        }
        with self._lock:
            if self._reported and state == self._state and not force:
                return
            self._state = state
            self._reported = True
            if state == "stopped" and self._failure_code:
                self._service.ReportServiceStatus(
                    statuses[state],
                    win32ExitCode=1066,  # ERROR_SERVICE_SPECIFIC_ERROR
                    svcExitCode=self._failure_code,
                )
            else:
                self._service.ReportServiceStatus(statuses[state])

    def report_current(self) -> None:
        self.report_state(self._state, force=True)

    def report_failure(self, reason: str, code: int) -> None:
        self._failure_code = code
        if servicemanager is not None:
            try:
                servicemanager.LogErrorMsg(f"tunerd service failed (code {code}): {reason}")
            except Exception:
                pass  # SCM failure status must still be reported.


_ServiceFramework = win32serviceutil.ServiceFramework if win32serviceutil else object


class TunerDService(_ServiceFramework):
    _svc_name_ = "tunerd"
    _svc_display_name_ = "tunerD (RadeonTune GPU daemon)"
    _svc_description_ = "RadeonTune privileged AMD GPU tuning daemon"
    _exe_name_ = str(Path(sys.executable).with_name("pythonservice.exe"))

    def __init__(self, args):
        if win32serviceutil is None:
            raise RuntimeError("pywin32 is required to host tunerd as a Windows service")
        super().__init__(args)
        self._reporter = _ScmReporter(self)
        self._lifecycle = ServiceLifecycle(_run_tunerd, self._reporter)

    def SvcStop(self) -> None:
        self._reporter.report_state("stop-pending")
        self._lifecycle.request_stop()

    def SvcInterrogate(self) -> None:
        self._reporter.report_current()

    def SvcRun(self) -> None:
        # ServiceFramework.SvcRun reports SERVICE_RUNNING before SvcDoRun;
        # IPC must be bound before that state reaches SCM.
        self.SvcDoRun()

    def SvcDoRun(self) -> None:
        exit_code = self._lifecycle.run()
        if exit_code:
            raise RuntimeError(self._lifecycle.failure_reason)


def _packaged_service_host() -> str:
    """Require an owned venv host so pywin32 cannot copy into base Python."""
    prefix = Path(sys.prefix).resolve()
    if os.path.normcase(str(prefix)) == os.path.normcase(str(Path(sys.base_prefix).resolve())):
        raise RuntimeError("tunerd service registration requires a release virtual environment")

    scripts = prefix / "Scripts"
    if os.path.normcase(str(Path(sys.executable).resolve().parent)) != os.path.normcase(
        str(scripts.resolve())
    ):
        raise RuntimeError("tunerd service registration requires the release venv Python")

    tag = f"{sys.version_info.major}{sys.version_info.minor}"
    for name in (
        "pythonservice.exe",
        f"python{tag}.dll",
        f"pywintypes{tag}.dll",
        f"pythoncom{tag}.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ):
        path = scripts / name
        if not path.is_file():
            raise RuntimeError(f"tunerd service registration requires {path}")
        if os.path.normcase(str(path.resolve().parent)) != os.path.normcase(str(scripts.resolve())):
            raise RuntimeError(f"tunerd service registration requires {path} inside the release venv")
    return str(scripts / "pythonservice.exe")


def main(argv: list[str] | None = None) -> int:
    if win32serviceutil is None:
        raise RuntimeError("pywin32 is required to install or run the tunerd Windows service")
    args = sys.argv[1:] if argv is None else argv
    if any(arg.lower() in {"install", "update"} for arg in args):
        TunerDService._exe_name_ = _packaged_service_host()
    result = win32serviceutil.HandleCommandLine(
        TunerDService,
        serviceClassString="daemon.windows_service.TunerDService",
        argv=[sys.argv[0], *args],
    )
    return 0 if result is None else result


if __name__ == "__main__":
    raise SystemExit(main())
