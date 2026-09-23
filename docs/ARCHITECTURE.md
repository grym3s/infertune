# RadeonTune / tunerD architecture (2026-09-05 build)

Two processes, one protocol (`docs/PROTOCOL.md`), one safety contract
(`docs/SAFETY.md`). Python 3.12+, PySide6 ≥ 6.8, pyqtgraph ≥ 0.13, asyncio.
The project venv is `.venv/` (already created; `.venv/bin/python`).

```
radeontune/
├── run.py                      # Single-command launcher (starts tunerd + GUI)
├── daemon/                     # tunerD (privileged service)
│   ├── __init__.py
│   ├── tunerd.py               # entrypoint: argparse (--mock, --socket, --log-level, --state-dir), asyncio event loop, driver selection, watchdog, IPC server
│   ├── ipc_server.py           # UNIX socket (Linux) / named pipe (Windows) JSON-RPC server, subscriptions, notifications
│   ├── watchdog.py             # thermal emergency, driver reset detection, crash-recovery re-apply, and the fan engage/release gate (firmware-owned 0 RPM below FAN_ENGAGE_C)
│   ├── state.py                # applied-state persistence (state.json) + daemon-side profile store
│   └── drivers/
│       ├── __init__.py         # select_driver(mock, platform) -> BaseDriver
│       ├── base.py             # BaseDriver ABC: list_gpus, limits, state, telemetry, set_* (sync, called from a thread executor)
│       ├── linux_sysfs.py      # /sys/bus/pci + hwmon + pp_od_clk_voltage + power1_cap + pwm1 (PM-safe per SAFETY.md S2)
│       ├── procfs_vram.py      # PM-safe VRAM-in-use aggregation from DRM fdinfo (/proc/<pid>/fdinfo/<fd>, SAFETY.md S7)
│       ├── win_adlx.py         # AMD ADLX via ctypes (amdadlx64.dll), loaded lazily; DriverError/Unsupported when absent
│       └── mock_driver.py      # dynamic emulator (SAFETY.md S6)
├── client/                     # RadeonTune (unprivileged)
│   ├── __init__.py
│   ├── app.py                  # QApplication bootstrap, dark theme (styles.qss), --mock/--socket flags, connection banner logic
│   ├── cli.py                  # `radeontune-cli status|telemetry|set|profile|fan|bench` over the same IPC
│   ├── ipc_client.py           # asyncio JSON-RPC client + a Qt bridge (QObject with signals) running the loop in a QThread
│   ├── binner.py               # undervolt sweep: steps offsets, runs a workload (command or mock load), stability gates, records tok/W-style efficiency, emits Profile(source="binner")
│   └── ui/
│       ├── __init__.py
│       ├── main_window.py      # shell: sidebar navigation (Dashboard, Tuning, Fan, Profiles, Binner, Daemon), status bar, banner
│       ├── styles.qss          # dark theme
│       └── widgets/
│           ├── __init__.py
│           ├── telemetry_hud.py    # gauges + pyqtgraph strip charts (temp, clocks, fan rpm, power) fed by the IPC bridge at 1–2 Hz
│           ├── fan_curve_editor.py # pyqtgraph-based canvas: draggable nodes, add/remove, clamping to limits, live current-point marker, apply/revert
│           ├── oc_sliders.py       # voltage/power/clock sliders with safety locks (unlock toggle, confirm on out-of-safe-band), read-back display
│           └── profile_manager.py  # list/apply/save/delete/import/export profiles, auto-switch rules editor
└── shared/
    ├── __init__.py
    ├── protocol.py             # methods, models, errors, framing, endpoint resolution
    ├── safety.py               # hard limits, clamp/validate helpers, curve validation, emergency thresholds
    └── profiles.py             # Profile JSON (de)serialization + validation, builtin profiles, auto-switch evaluation
```

## Runtime flow
1. `run.py` (a) resolves the endpoint, (b) if no daemon answers `hello`, starts
   one: Linux `pkexec`/`sudo -n` if available else `--mock` with a visible
   notice; Windows: elevated launch via `ShellExecuteW runas` else `--mock`;
   (c) starts the GUI. Flags: `--mock`, `--no-daemon`, `--socket PATH`.
2. GUI connects (`hello`, `list_gpus`, `get_limits`, `get_state`,
   `subscribe hz=2`), renders immediately with real values, strip charts fill
   at 1–2 Hz from `telemetry` notifications.
3. Every control → IPC call → read-back `GpuState` updates the widgets
   (`state_changed`). No widget stores a value the daemon did not confirm.
4. Connection loss → banner with **Launch tunerd** / **Use mock mode** buttons;
   charts freeze with a "disconnected" marker; reconnect with backoff. An
   EACCES/PermissionError connect failure (socket exists, this session
   just isn't in the `tunerd` group yet) hides "Launch tunerd" — offers
   "Use mock mode" only, and never escalates via pkexec/sudo, since doing
   so would start a second daemon instead of fixing group membership.

## Threading
- Daemon: asyncio; driver calls run in `loop.run_in_executor` (sysfs/ADLX are
  blocking). One telemetry task per subscribed GPU at the highest requested rate.
- Client: `IpcBridge(QObject)` owns an asyncio loop in a `QThread`; exposes
  Qt signals (`telemetry`, `state`, `connected`, `error`) and slots that
  schedule coroutines (`call(method, params, callback)`). UI thread never blocks.

## Testing
- `pytest` (`.venv/bin/python -m pytest -q tests/`). Daemon and client tests use
  the mock driver over a real socket in `tmp_path`. Linux driver tests use a
  fake sysfs tree (`tests/fake_sysfs.py` builder). GUI tests use
  `QT_QPA_PLATFORM=offscreen` + pytest-qt and drive real widgets against a
  running mock daemon.
- `tests/test_no_stubs.py` fails on `pass`-only bodies, `TODO`, `NotImplementedError`
  in non-abstract methods, and hardcoded telemetry constants in widgets.

## Packaging
- `pyproject.toml` (project `radeontune`, entry points `radeontune`,
  `radeontune-cli`, `tunerd`), `requirements.txt`, `packaging/radeontune.spec`
  (PyInstaller one-dir for GUI + daemon), `packaging/tunerd.service` (systemd,
  `RuntimeDirectory=tunerd`, `RuntimeDirectoryPreserve=yes`),
  `packaging/flatpak/io.github.radeontune.RadeonTune.yml`,
  `packaging/windows/install-service.ps1`. `python run.py` must work from a
  fresh clone with the venv.
