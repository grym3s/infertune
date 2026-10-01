# InferTune successor app — RadeonTune / tunerD

Open-source AMD Radeon GPU tuning for Linux and Windows: a small privileged
daemon (`tunerd`) that talks to the hardware, and a desktop client
(`RadeonTune`) that never touches sysfs/ADLX directly. See
`docs/ARCHITECTURE.md`, `docs/PROTOCOL.md`, and `docs/SAFETY.md` for the
full design; this file is the practical "how do I run/install/use it" guide.

InferTune is the owner's AI workload tuning product goal. The installed
R9700-specific predecessor is in `../r9700-tunerd/`; this repository develops
its broader successor. The two hardware daemons have distinct code and state
until the controlled installation handover below.

## What it is

- **`tunerd`** — the only process that writes hardware. Reads GPU telemetry
  and applies power cap / voltage offset / clock offset / fan mode & curve
  changes through a Linux sysfs driver or Windows ADLX, validating every
  request against driver-reported limits and `shared/safety.py`'s hard
  limits, applying atomically, and reading back what actually landed. A
  watchdog forces a safe state on thermal emergencies or driver resets.
- **`RadeonTune`** — the PySide6 GUI. Live telemetry gauges and strip
  charts, OC sliders, a draggable fan-curve editor, a profile manager
  (save/apply/import/export, auto-switch rules), an undervolt binner, and a
  daemon status page — all driven by JSON-RPC over a UNIX socket (Linux) or
  named pipe (Windows); see `docs/PROTOCOL.md` for the wire contract.
- **`radeontune-cli`** — the same protocol from the terminal, for scripting.
- A **mock mode** (`--mock`) runs a dynamic, physically-plausible GPU
  emulator (thermal model, load-dependent clocks, fan RPM from PWM) so you
  can try the whole app, or develop against it, without a GPU.

## Screenshots

(committed copies in `docs/screenshots/`, regenerated into `build/screenshots/` by the offscreen acceptance test
against the mock driver — `tests/test_full_app.py`)

| Dashboard | Tuning | Fan |
|---|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Tuning](docs/screenshots/tuning.png) | ![Fan](docs/screenshots/fan.png) |

| Profiles | Binner | Daemon |
|---|---|---|
| ![Profiles](docs/screenshots/profiles.png) | ![Binner](docs/screenshots/binner.png) | ![Daemon](docs/screenshots/daemon.png) |

## Install

Three install paths, from lightest to heaviest. All three ship the same
desktop entry (`packaging/io.github.radeontune.RadeonTune.desktop`) and
the same icon (`packaging/radeontune.svg`, installed as
`io.github.radeontune.RadeonTune.svg`) — only the `Exec=` command differs.

### 1. Run from source (no install)

```sh
git clone https://github.com/radeontune/radeontune
cd radeontune
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .[dev]     # dev extras: pytest, pyinstaller, ...

# try it immediately with the mock driver, no install needed:
.venv/bin/python run.py --mock
```

### 2. User install (no sudo, no root)

```sh
git clone https://github.com/radeontune/radeontune
cd radeontune
./packaging/install-user.sh
```

This installs into `$XDG_DATA_HOME/radeontune` (default
`~/.local/share/radeontune`), creates a private venv there, and drops a
desktop entry into `~/.local/share/applications` plus the icon into
`~/.local/share/icons/hicolor/scalable/apps` — no sudo, no system group,
no system service. Running it again is safe (idempotent); remove
everything it installed with:

```sh
./packaging/install-user.sh --uninstall
```

It also installs `packaging/tunerd-user.service` to
`~/.config/systemd/user/tunerd.service` (a user-session daemon at
`$XDG_RUNTIME_DIR/tunerd.sock`, mock driver only — see that file's
comments for why real-hardware tuning still needs the privileged system
service below) but deliberately does **not** enable or start it. The optional
`radeontune-controller.service` is likewise installed disabled. It connects
to the privileged system `tunerd`, so enable it only after a system install;
it does not control the mock user daemon. Opt in to the mock daemon when
you're ready:

```sh
systemctl --user enable --now tunerd
```

### 3. System install (real hardware, no password per launch)

```sh
# Use a validated release tree produced by the release build.
sudo PYTHON_BIN=/root-owned/path/to/python3.12 ./packaging/install-linux.sh --release-stage build/release/VERSION --version VERSION
# log out/in once so your new 'tunerd' group membership takes effect
```

The release stage must contain `build-manifest.json` and its checked
artifacts. The installer validates it, prepares a versioned release under
`/opt/radeontune/releases/VERSION`, and atomically switches
`/opt/radeontune/current`, checks health, and restores the previous release
if activation fails. The release installer requires a trusted CPython 3.12
interpreter matching the locked Linux wheels, owned by root throughout its
path. It checks that path before service or GPU access. The user-owned uv
Python is unsuitable for a privileged install. Set `PYTHON_BIN` in the command
above to the actual root-owned interpreter path. A source-tree development
install requires the explicit `--source-dev` flag and is not release
acceptance.

The system install creates the `tunerd` system
group, installs and enables `tunerd.service` (see `packaging/tunerd.service`
— `RuntimeDirectory=tunerd`, `ProtectSystem=strict`,
`ReadWritePaths=/sys`), and adds the desktop launcher + icon. Needs root
because it creates a system group and a system systemd unit; use path 2
above if you only want the mock driver or a user-session daemon.

If an older sibling daemon (`r9700-tunerd.service`) is **running**, the
installer refuses to continue unless you pass `--handover-legacy`, which
retires it as a transaction that keeps the discrete GPU's runtime-PM hold:
it suppresses the legacy unit's `release-hold` stop hook in a temporary
runtime drop-in, stops it, verifies `power/control` is still `on`, starts
`tunerd` and waits for its eviction-guard readiness, and only then disables
the legacy unit and removes the drop-in. Any failure (including an
interrupted run) restores the hold, brings the legacy daemon back, and exits
non-zero (docs/SAFETY.md S8).

A Flatpak manifest is also provided at
`packaging/flatpak/io.github.radeontune.RadeonTune.yml` for a sandboxed GUI
install (it talks to an already-running host `tunerd`; it cannot itself
`pkexec` a daemon out of the sandbox).

### Windows

```powershell
git clone https://github.com/radeontune/radeontune
cd radeontune
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python run.py --mock
```

The Windows beta service installer takes a manifest-verified release ZIP or
directory produced from a clean commit. Build the package, then run the
installer from an elevated PowerShell 7 prompt:

```powershell
python tools/build_windows_release.py --out build/windows-release
pwsh -File packaging\windows\install-service.ps1 -PackagePath build\windows-release\RadeonTune-1.0.0-win_amd64.zip
```

Use the actual ZIP path printed by the builder. Windows service, pipe, and
AMD hardware acceptance remain beta gates; a Linux simulation is not their
replacement.

### From a PyInstaller build

```sh
.venv/bin/pyinstaller packaging/radeontune.spec
./dist/radeontune/radeontune --mock
./dist/tunerd/tunerd --mock          # the daemon, standalone
```

`dist/radeontune/radeontune` and `dist/tunerd/tunerd` are sibling one-dir
PyInstaller bundles built from the same source tree. The frozen
`radeontune` binary has no `daemon` package bundled into it (only
`client.*`/`shared.*` — see `packaging/radeontune.spec`), so it cannot
run a daemon with `python -m daemon.tunerd` the way the source/venv
launchers do. Instead, `packaging/entrypoints/radeontune_main.py` probes
the resolved endpoint on startup and, if nothing answers, execs the
sibling `dist/tunerd/tunerd` binary next to it (same directory layout as
above) before starting the GUI — so `./dist/radeontune/radeontune --mock`
is self-sufficient as long as `dist/tunerd/` sits next to `dist/
radeontune/`, exactly as `pyinstaller packaging/radeontune.spec` lays
them out. If you move or ship only `dist/radeontune/`, start
`dist/tunerd/tunerd` yourself first.

## `run.py` usage

`run.py` is the single-command launcher (docs/ARCHITECTURE.md "Runtime
flow"): it probes the IPC endpoint with `hello`; if nothing answers, it
starts `tunerd` — privileged via `pkexec`/`sudo -n` on Linux (or an
elevated `ShellExecuteW` on Windows) when one of those is available, else
falls back to an unprivileged `tunerd --mock` and prints a clear notice —
then starts the GUI. The daemon it spawned is a child process and is
terminated when the GUI exits, unless `--keep-daemon` is given.

```
python run.py [--mock] [--no-daemon] [--socket PATH] [--gpu ID] [--keep-daemon]
```

| Flag | Meaning |
|---|---|
| `--mock` | Use the dev/`--mock` endpoint and mock driver end to end. |
| `--no-daemon` | Never spawn a daemon; just start the GUI (useful if you're already running `tunerd` yourself, e.g. as a service). |
| `--socket PATH` | Override the IPC endpoint (passed to both the daemon and the GUI). |
| `--gpu ID` | Initial GPU selection in the GUI. |
| `--keep-daemon` | Don't terminate a daemon `run.py` spawned when the GUI exits. |

If a `--socket` endpoint is already answering `hello` (e.g. you started
`infertuned` yourself, see below), `run.py` connects the GUI to it and
spawns nothing. If nothing answers yet and you did not pass `--mock`,
`run.py` now prefers a built Rust `infertuned` binary over the legacy
Python `tunerd` (see "Live GUI session against the Rust daemon
(`infertuned`)" below) — Python `tunerd` is only used as a fallback when
no `infertuned` binary can be found.

## Live GUI session against the Rust daemon (`infertuned`)

The ship path itself (Rust `infertuned` as the hardware writer, protocol
v1.0) was decided and landed separately — see `AGENTS.md` and
`docs/RUST-ARCHITECTURE.md`. This section is GUI/launcher follow-on wiring
on top of that: it does not re-decide or re-implement the ship path, and
it does not touch fan-engage policy, which stays owned by `r9700-tunerd`
unchanged. It serves `hello`,
`list_gpus`, `get_telemetry`, `get_state`, `get_limits`, `subscribe`,
`unsubscribe` and `daemon_status` for real from sysfs/hwmon. Every other
mutation (voltage offset, clock offset, fan mode/curve, profiles, ...)
still answers the canonical `1003 Unsupported` — `infertuned` does not fake
a write it cannot perform. The one exception is `set_power_cap`, which is
available **only** when the daemon's environment has `INFERUNTD_CAP_WRITER`
set to a command (a transitional shell-out; see below).

1. Build the daemon:

   ```sh
   cd rust && cargo build --release
   ```

2. **exFAT repo caveat**: if this repository lives on an exFAT filesystem
   (no POSIX exec bit), stage the transitional cap-writer script to a real
   POSIX filesystem and mark it executable there, even though it is already
   tracked `+x` in git:

   ```sh
   cp rust/packaging/r9700-cap-writer.sh /tmp/cap-writer.sh && chmod +x /tmp/cap-writer.sh
   ```

   `infertuned` runs the writer via `sh -c "$INFERUNTD_CAP_WRITER"`, so an
   exec bit that didn't survive the exFAT copy shows up as "write command
   exited 126" (not-executable), not a silent no-op.

3. Start `infertuned` against a real R9700, pointed at a socket path you
   control (not the privileged default, which is root-owned):

   ```sh
   # Read-only (get_limits/get_state/get_telemetry real; every mutation but
   # set_power_cap stays 1003; set_power_cap also stays 1003 with no writer):
   ./rust/target/release/infertuned --socket /tmp/rt-live.sock

   # With the transitional power-cap write path enabled (shells out to the
   # sudoers-granted r9700-tunerd CLI; see docs/SAFETY.md "Ship-path
   # decision" before using this on a box where r9700-tunerd.service is the
   # live hardware owner):
   INFERUNTD_CAP_WRITER=/tmp/cap-writer.sh ./rust/target/release/infertuned --socket /tmp/rt-live.sock
   ```

4. Launch the GUI against that socket. Neither of these spawns Python
   `daemon.tunerd`:

   ```sh
   # Directly:
   python -m client.app --socket /tmp/rt-live.sock

   # Or via run.py, explicitly not spawning any daemon:
   python run.py --no-daemon --socket /tmp/rt-live.sock
   ```

   The OC/fan tuning page's sliders now populate from real `get_limits`
   ranges (power cap min/max/default in W, voltage offset min/max in mV,
   clock offset min/max in MHz when the card exposes an OD offset) instead
   of staying disabled on a `1003` error.

**Fan engage policy stays on `r9700-tunerd`.** The R9700 fan is firmware-owned
(true 0 RPM) below an engage threshold and only joins the configured curve
once the junction temperature climbs into the high-30s °C — today that
threshold is a `r9700-tunerd` config value (`set-fan-engage`; verify the
box's current setting there, it is not necessarily this repo's own
`shared.safety.FAN_ENGAGE_C` default of 35 °C — the Strix-AI box runs
`FAN_ENGAGE_C=38` as of 2026-10-01, so the GUI's static 35 °C label and the
live policy are different numbers and must not be conflated). Against
`infertuned`:

- `get_limits`, `get_state`, and `get_telemetry` all answer for the fan
  (`fan_pwm_pct` range, `fan.mode`/`pwm_pct`/`curve`, and `fan_rpm`/
  `fan_pwm_pct` respectively) — none of them block the Fan page or leave it
  stuck "loading" against `infertuned`. `get_state.fan` and the telemetry
  `fan_control` field are not yet wired to live hwmon/OD state (they answer
  fixed/absent values), so the page's live mode/curve read-back is less
  rich than against the Python daemon, but it is never an error and never a
  fabricated non-zero number. The static "below N °C the firmware owns the
  fan" note on the Fan page is a client-side label, not a value read from
  either daemon — it reflects this repo's own default, not whatever
  `r9700-tunerd` is actually configured with on the box.
- `set_fan_mode` and `set_fan_curve` stay `1003 Unsupported` on
  `infertuned` unconditionally, including with `INFERUNTD_CAP_WRITER` set
  — that env var is a power-cap-only path (see step 3). `infertuned` never
  grows a second fan writer; a fan engage/curve change must go through
  `r9700-tunerd`'s own CLI until the plan-8 handover gives `infertuned` a
  sanctioned fan write path of its own.

**Boundary (do not cross):** until the plan-8 handover is accepted,
`r9700-tunerd.service` remains the *only* live hardware owner on the
R9700 — never run a `CAP_WRITER`-enabled `infertuned` beside an active
`r9700-tunerd` write path outside the supervised handover procedure
(`docs/HANDOFF-2026-09-30-evening.md` "Procedure for the live test"). This
is not a claim that the plan-8 handover itself is done.

## CLI reference

`radeontune-cli` (installed as a console script, or `python -m client.cli`)
talks to the same daemon:

```
radeontune-cli [--mock] [--socket PATH] [--gpu ID] [--json] <command>

status                                    daemon status (uptime, driver, watchdog)
gpus                                      list GPUs known to the daemon
telemetry [--follow] [--hz HZ]            one sample, or a live stream
set power-cap WATTS
set voltage-offset MV
set clock-offset MHZ
set fan-mode {auto,manual,curve} [--pwm PCT]
fan curve-set TEMP:PWM,TEMP:PWM,...
fan curve-show
profile list
profile apply NAME
profile save NAME [--description TEXT]
profile delete NAME
profile export NAME PATH
profile import PATH
daemon status
daemon shutdown
```

The mutating commands (`set …`, `fan curve-set`, `profile apply`) carry
`--no-wake`: by default the daemon resumes a runtime-suspended card itself to
apply the change and the CLI says it did, and `--no-wake` asks for the refusal
instead (exit 1 with `GpuAsleep`, docs/PROTOCOL.md 1005). Either way the daemon
does the waking, never the client.

Exit codes: `0` success, `1` the daemon rejected the request (or bad
input), `2` could not connect (a launch hint is printed to stderr).

## Safety model (summary)

Full contract in `docs/SAFETY.md`. In short:

- **Hard limits are enforced by the daemon, not the GUI**: voltage offset
  is clamped to -300..0 mV regardless of what a driver reports; power cap
  and clock offset are clamped to the driver's own reported range; fan
  curves must be valid (≥2 points, strictly increasing temps, non-decreasing
  pwm, ≥80% pwm at ≥90°C) and get a 20% pwm floor above 60°C junction.
- **Thermal emergency** (junction ≥95°C): the watchdog forces fan to auto,
  voltage offset to 0, power cap to the driver default, and locks the GPU
  against further mutation until it's been below 80°C for 30 seconds.
- **Every mutation is atomic and read back**: validate → snapshot →
  write → read back → restore the snapshot on any failure. The GUI never
  displays a value the daemon hasn't confirmed.
- **Runtime PM safety** (Linux): while a GPU is runtime-suspended, the
  driver reads only PM status files — never hwmon/pp_*/gpu_busy_percent —
  so tuning never blocks the card from autosuspending. A change that needs
  the card up (`wake: true`, which the CLI and the GUI's "Wake and apply"
  send) makes the daemon resume it itself with a momentary `power/control=on`
  hold, apply, and release the hold, so the card autosuspends again.
- **Privilege separation**: only `tunerd` touches hardware, even in
  `--mock` mode the client never does; the production socket is
  `0660 root:tunerd`.

## Mock mode

`--mock` runs `daemon/drivers/mock_driver.py`, a dynamic emulator (not a
canned set of numbers): a thermal model that heats from applied power and
cools from fan PWM/ambient, load that follows a simulated workload
schedule, clocks that respond to load and offsets, and fan RPM derived
from PWM. It reports `supports` = all capabilities, so every GUI page and
the CLI work end to end without a real GPU — this is what the automated
tests and `run.py --mock` use.

## Contributing

- Read `docs/BUILDER-RULES.md`, `docs/ARCHITECTURE.md`, `docs/PROTOCOL.md`,
  and `docs/SAFETY.md` first — `shared/protocol.py` is the single source of
  truth for the wire contract; if it's missing something you need, extend
  it there and document the change in `docs/PROTOCOL.md` in the same
  change, never invent a parallel shape.
- No stubs: no bare `pass` bodies, no `TODO`/`FIXME`, no
  `NotImplementedError` outside `daemon/drivers/base.py`'s abstract
  methods, no hardcoded telemetry numbers in the UI —
  `tests/test_no_stubs.py` enforces this.
- Run the full suite before sending a change:
  ```sh
  QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/
  ```
- Hardware safety: never `sudo`, never open `/dev/dri/*`, never write to
  `/sys` from anywhere but `daemon/drivers/linux_sysfs.py`, and only under
  the constraints in `docs/SAFETY.md`.

## License

MIT — see `LICENSE`.
