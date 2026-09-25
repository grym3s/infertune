"""SCM adapter tests use fake pywin32 modules; no service is registered."""

import asyncio
import importlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def host(monkeypatch):
    class Framework:
        def __init__(self, args):
            self.statuses = []

        def ReportServiceStatus(self, state, **kwargs):
            self.statuses.append((state, kwargs))

        def SvcRun(self):
            # This is pywin32's default behavior: it reports Running before
            # calling SvcDoRun, so our host must override it.
            self.ReportServiceStatus(4)
            self.SvcDoRun()
            self.ReportServiceStatus(3)

    commands = []
    service = SimpleNamespace(
        SERVICE_START_PENDING=2,
        SERVICE_RUNNING=4,
        SERVICE_STOP_PENDING=3,
        SERVICE_STOPPED=1,
        ERROR_SERVICE_SPECIFIC_ERROR=1066,
    )
    serviceutil = SimpleNamespace(
        ServiceFramework=Framework,
        HandleCommandLine=lambda cls, **kwargs: commands.append((cls, kwargs)),
    )
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "win32service", service)
        patch.setitem(sys.modules, "win32serviceutil", serviceutil)
        module = importlib.reload(importlib.import_module("daemon.windows_service"))
        yield module, service, Framework, commands
    importlib.reload(module)


def test_host_reports_running_after_ready_and_stop_to_scm(host, monkeypatch):
    module, service, framework, _ = host
    started = threading.Event()

    async def fake_tunerd(ready, stop):
        started.set()
        ready.set()
        await stop.wait()
        return 0

    monkeypatch.setattr(module, "_run_tunerd", fake_tunerd)
    instance = module.TunerDService([])
    assert isinstance(instance, framework)
    thread = threading.Thread(target=instance.SvcRun)
    thread.start()
    assert started.wait(2)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and service.SERVICE_RUNNING not in [s for s, _ in instance.statuses]:
        time.sleep(0.01)
    assert service.SERVICE_RUNNING in [s for s, _ in instance.statuses]
    instance.SvcStop()
    thread.join(2)
    assert not thread.is_alive()
    assert [s for s, _ in instance.statuses] == [
        service.SERVICE_START_PENDING,
        service.SERVICE_RUNNING,
        service.SERVICE_STOP_PENDING,
        service.SERVICE_STOPPED,
    ]


def test_svc_run_does_not_report_running_before_ipc_ready(host, monkeypatch):
    module, service, _, _ = host
    entered = threading.Event()
    release_start = threading.Event()

    async def fake_tunerd(ready, stop):
        entered.set()
        await asyncio.to_thread(release_start.wait)
        ready.set()
        await stop.wait()
        return 0

    monkeypatch.setattr(module, "_run_tunerd", fake_tunerd)
    instance = module.TunerDService([])
    thread = threading.Thread(target=instance.SvcRun)
    thread.start()
    try:
        assert entered.wait(2)
        assert [s for s, _ in instance.statuses] == [service.SERVICE_START_PENDING]
        release_start.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and service.SERVICE_RUNNING not in [s for s, _ in instance.statuses]:
            time.sleep(0.01)
        assert service.SERVICE_RUNNING in [s for s, _ in instance.statuses]
    finally:
        release_start.set()
        instance.SvcStop()
        thread.join(2)


def test_start_failure_reports_scm_exit_code(host, monkeypatch):
    module, service, _, _ = host
    event_log = []
    monkeypatch.setattr(
        module, "servicemanager", SimpleNamespace(LogErrorMsg=event_log.append), raising=False
    )

    async def fake_tunerd(ready, stop):
        raise RuntimeError("pipe bind failed")

    monkeypatch.setattr(module, "_run_tunerd", fake_tunerd)
    instance = module.TunerDService([])
    with pytest.raises(RuntimeError, match="pipe bind failed"):
        instance.SvcDoRun()
    assert [s for s, _ in instance.statuses] == [
        service.SERVICE_START_PENDING,
        service.SERVICE_STOPPED,
    ]
    assert instance.statuses[-1][1] == {
        "win32ExitCode": service.ERROR_SERVICE_SPECIFIC_ERROR,
        "svcExitCode": 1,
    }
    assert event_log == ["tunerd service failed (code 1): pipe bind failed"]


def test_cli_commands_delegate_to_pywin32(host):
    module, _, framework, commands = host
    module.main(["stop"])
    assert len(commands) == 1
    service_class, kwargs = commands[0]
    assert issubclass(service_class, framework)
    assert kwargs["serviceClassString"] == "daemon.windows_service.TunerDService"
    assert kwargs["argv"][-1] == "stop"


def test_cli_returns_pywin32_failure_code(host, monkeypatch):
    module, _, _, _ = host
    monkeypatch.setattr(module.win32serviceutil, "HandleCommandLine", lambda *args, **kwargs: 7)
    assert module.main(["remove"]) == 7


def _staged_service_python(tmp_path, monkeypatch, module):
    venv = tmp_path / "RadeonTune" / "releases" / "1.0.0" / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    python = scripts / "python.exe"
    python.touch()
    monkeypatch.setattr(module.sys, "executable", str(python))
    monkeypatch.setattr(module.sys, "prefix", str(venv))
    monkeypatch.setattr(module.sys, "base_prefix", str(tmp_path / "base-python"))
    return scripts


def test_install_registers_existing_host_and_dlls_inside_release(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    for name in (
        "pythonservice.exe",
        f"python{sys.version_info.major}{sys.version_info.minor}.dll",
        f"pywintypes{sys.version_info.major}{sys.version_info.minor}.dll",
        f"pythoncom{sys.version_info.major}{sys.version_info.minor}.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ):
        (scripts / name).touch()

    assert module.main(["--startup", "auto", "install"]) == 0
    service_class, _ = commands[0]
    assert service_class._exe_name_ == str(scripts / "pythonservice.exe")


def test_missing_packaged_host_fails_before_pywin32_registration(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    _staged_service_python(tmp_path, monkeypatch, module)

    with pytest.raises(RuntimeError, match="pythonservice.exe"):
        module.main(["update", "--startup", "auto"])
    assert commands == []


def test_global_python_cannot_register_service_host(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    (scripts / "pythonservice.exe").touch()
    monkeypatch.setattr(module.sys, "base_prefix", module.sys.prefix)

    with pytest.raises(RuntimeError, match="virtual environment"):
        module.main(["install"])
    assert commands == []


def test_missing_packaged_dll_fails_before_pywin32_registration(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    (scripts / "pythonservice.exe").touch()
    (scripts / f"python{sys.version_info.major}{sys.version_info.minor}.dll").touch()
    (scripts / "vcruntime140.dll").touch()
    (scripts / "vcruntime140_1.dll").touch()

    with pytest.raises(RuntimeError, match="pywintypes"):
        module.main(["install"])
    assert commands == []


def test_missing_owned_python_runtime_fails_before_registration(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    for name in (
        "pythonservice.exe",
        f"pywintypes{sys.version_info.major}{sys.version_info.minor}.dll",
        f"pythoncom{sys.version_info.major}{sys.version_info.minor}.dll",
    ):
        (scripts / name).touch()

    with pytest.raises(RuntimeError, match=rf"python{sys.version_info.major}{sys.version_info.minor}\.dll"):
        module.main(["install"])
    assert commands == []


@pytest.mark.parametrize("missing", ["vcruntime140.dll", "vcruntime140_1.dll"])
def test_missing_owned_vc_runtime_fails_before_registration(
    host, monkeypatch, tmp_path, missing
):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    for name in (
        "pythonservice.exe",
        f"python{sys.version_info.major}{sys.version_info.minor}.dll",
        f"pywintypes{sys.version_info.major}{sys.version_info.minor}.dll",
        f"pythoncom{sys.version_info.major}{sys.version_info.minor}.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
    ):
        if name != missing:
            (scripts / name).touch()

    with pytest.raises(RuntimeError, match=missing.replace(".", r"\.")):
        module.main(["install"])
    assert commands == []


def test_interpreter_outside_release_venv_cannot_register(host, monkeypatch, tmp_path):
    module, _, _, commands = host
    scripts = _staged_service_python(tmp_path, monkeypatch, module)
    (scripts / "pythonservice.exe").touch()
    monkeypatch.setattr(module.sys, "executable", str(tmp_path / "base-python" / "python.exe"))

    with pytest.raises(RuntimeError, match="release venv Python"):
        module.main(["install"])
    assert commands == []
