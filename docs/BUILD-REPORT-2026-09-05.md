# Overnight build report — RadeonTune / tunerD, 2026-09-05

Goal (owner, 02:00 WITA, deadline 08:00): an open-source, feature-complete,
production-grade AMD GPU tuning desktop application for Linux and Windows,
dual-layer (unprivileged `RadeonTune` client, privileged `tunerD` service),
real IPC, real-time telemetry, interactive fan-curve editor, packaged and
runnable from a fresh clone with `python run.py`. Zero tolerance for stubs.

## How it was built

Orchestrated by the Claude Code session as lead architect: the specs
(`docs/ARCHITECTURE.md`, `docs/PROTOCOL.md`, `docs/SAFETY.md`,
`docs/BUILDER-RULES.md`) were written first and frozen; every piece of code
was built by Hermes worker agents (Sonnet) on isolated git worktrees from
kanban cards on board `radeontune`, reviewed independently by Forge (Opus),
and merged into `main` by the orchestrator only after approval. The
orchestrator wrote no product code.

| Card | Scope | Result |
|---|---|---|
| W1 | shared protocol / safety / profiles, no-stub scanner, pyproject | approved, 94 tests |
| W2 | tunerd core: asyncio JSON-RPC server, state, watchdog, BaseDriver, mock driver | approved |
| W2b | mock thermal model retuned to realistic time constants | approved |
| W3 | Linux amdgpu sysfs/hwmon driver, PM-safe (never wakes a sleeping GPU) | approved |
| W3b | existence-based capabilities + cached limits for sleeping GPUs (found on the real R9700) | approved |
| W3c | fan control via `gpu_od/fan_ctrl` (RDNA3/4) with pwm1_enable fallback (found on the real R9700) | approved, merged 803f777; real card now reports fan_control=true |
| W4 | Windows ADLX driver via ctypes, fake-binding tests | approved after one change request |
| W5 | client asyncio JSON-RPC + Qt bridge, CLI | approved |
| W6 | GUI shell, dark theme, telemetry HUD (pyqtgraph strip charts), OC sliders | approved |
| W7 | draggable fan-curve editor, profile manager | approved |
| W8 / W8b | integration into MainWindow, watchdog bar, daemon page, full-app offscreen acceptance; stale-label fix | approved |
| W9 | undervolt binner + page | approved |
| W10 | run.py, PyInstaller, flatpak, systemd, Windows service, README, user guide, MIT license | approved |
| R1–R5 | Forge reviews of the groups above | all approved (with the fix cards listed) |

## Verification performed by the orchestrator

- Full suite on final `main` (803f777): 281 passed (pytest, Qt offscreen), including
  `tests/test_full_app.py`, which drives the real GUI against a live mock
  daemon over the socket, applies a slider, a fan curve and a profile with
  read-back, and saves screenshots of all six pages (`docs/screenshots/`).
- Fresh clone → venv from `requirements.txt` → `python run.py --mock
  --selftest`: exit 0 (daemon spawned as child, GUI up, clean shutdown).
  With dev extras: 265/265 in the clone (pre-W8b commit).
- PyInstaller (`packaging/radeontune.spec`): `dist/radeontune` (GUI) and
  `dist/tunerd` built; bundled GUI `--selftest` exit 0.
- Live socket probe of the daemon: hello, list_gpus, limits, 2 Hz telemetry
  with changing values, mutations with read-back, OutOfRange payloads.
- Real hardware, read-only: the Linux driver discovered the sleeping Radeon
  AI PRO R9700 (1002:7551) without waking it, reported capabilities by file
  existence and null/cached limits (after W3b). No writes were made to real
  hardware during the build.

## Known limitations (honest)

- Windows ADLX driver is complete against the ADLX C API and tested with a
  fake binding only; it has not run on Windows.
- Real-hardware mutations (power cap, voltage offset, fan) were not exercised
  on the R9700 tonight; the daemon was run only in `--mock` mode. First real
  use should be with `tunerd` installed via `packaging/install-linux.sh` and
  the watchdog armed.
- Flatpak manifest is valid but was not built (no flatpak-builder here).
- The mock GPU is a physical-ish model, not a specific card.

## Reproduce

```
git clone <repo> && cd radeontune
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python run.py --mock          # GUI + mock daemon
.venv/bin/pip install -e .[dev] && QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/
.venv/bin/pyinstaller packaging/radeontune.spec
```

## 2026-09-26 provenance follow-up

The overnight report above remains historical. The current 1.0.0 candidate
has source-owned versioning, hash-locked Linux and Windows dependency inputs,
and release builder/verifier code. The Linux builder is designed to produce an
installable source tree at `OUT/VERSION`, frozen mock-tested bundles, a
CycloneDX SBOM, SHA256SUMS, a build manifest, and a changelog excerpt from a
clean committed revision. The signed-tag CI workflow uploads verified
candidate artifacts; it does not install or deploy them.

This follow-up records code and local test evidence, not a completed clean
release build or installed-runtime acceptance. The prior 2026-09-05 mock
self-test and real-hardware read-only observations do not prove the current
candidate's packaging or physical-hardware gates.
