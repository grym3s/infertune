# RadeonTune user guide

This is the end-user walkthrough. For the wire protocol and internals see
`docs/ARCHITECTURE.md`, `docs/PROTOCOL.md`, and `docs/SAFETY.md`; for
install steps see `README.md`.

## Starting the app

The simplest way to start everything is:

```sh
python run.py
```

This looks for a running `tunerd`; if none answers, it tries to start one
with real hardware access (`pkexec`/`sudo -n` on Linux, an elevated launch
on Windows), and if neither is available it starts an unprivileged
`tunerd --mock` instead and prints a notice saying so. Either way, the GUI
then opens.

To skip real hardware entirely and just try the app:

```sh
python run.py --mock
```

If you've installed `tunerd` as a system service (`packaging/install-linux.sh`
or `packaging/windows/install-service.ps1`), it's already running in the
background; use `--no-daemon` so `run.py` doesn't try to start a second one:

```sh
python run.py --no-daemon
```

## If the GUI shows "Not connected to tunerd"

A banner appears at the top with two buttons:

- **Launch tunerd** — tries to start the daemon the same way `run.py`
  does (privileged if possible, `--mock` otherwise).
- **Use mock mode** — reconnects using the dev/mock endpoint.

The connection banner disappears automatically once a daemon answers, and
reappears with a "disconnected" marker on the telemetry charts if the
connection drops later (it reconnects automatically with backoff).

## Pages

- **Dashboard** — live gauges and strip charts for junction/edge/memory
  temperature, power draw, GPU/memory clocks, fan RPM, and busy %, fed by
  `telemetry` notifications at 1–2 Hz once you're connected.
- **Tuning** — power cap / voltage offset / clock offset sliders. Sliders
  are bounded by the driver's own reported `Limits` (`get_limits`), not a
  fixed range; an "unlock" toggle plus a confirmation step gate anything
  near the edge of the safe band. Every apply is read back from the
  daemon before the slider settles on its new value.
- **Fan** — a draggable curve editor (pyqtgraph canvas): add/remove points,
  drag to reshape, see the live current operating point plotted on the
  curve. Curves are validated before you can apply one (≥2 points,
  strictly increasing temperature, non-decreasing PWM, ≥80% PWM at ≥90°C —
  see `docs/SAFETY.md` S1). You can also switch to a flat manual PWM % or
  back to firmware auto.
- **Profiles** — list, apply, save, delete, import, and export named
  tuning profiles (builtin: Stock, Efficiency, Balanced, Performance, plus
  anything you save or a binner run produces), and edit auto-switch rules
  that apply a profile automatically when a named process is running.
- **Binner** — runs an automated undervolt sweep: steps the voltage offset,
  runs a workload (a command you supply, or the mock driver's simulated
  load), checks stability at each step, and records the most efficient
  stable point as a new `Profile(source="binner")` you can save and apply.
- **Daemon** — live `daemon_status` (uptime, connection count, driver,
  watchdog armed/last-event), a tail of `daemon_log` notifications, and
  Shutdown/Restart controls for the daemon itself.

## Watchdog alerts

If the daemon's watchdog detects a thermal emergency or a driver
reset/device-loss event, a non-modal alert bar appears (it never pops a
blocking dialog) describing the event; dismiss it with the button on the
bar. During a thermal emergency the daemon has already forced fan mode to
auto, voltage offset to 0, and power cap to the driver default, and holds
the GPU locked against further mutation until it's recovered (junction
temp below 80°C for 30 seconds) — see `docs/SAFETY.md` S1/S4.

## Command line (`radeontune-cli`)

Everything the GUI can do is also available as a script-friendly CLI; see
the "CLI reference" section of `README.md` for the full command list. A
couple of common examples:

```sh
radeontune-cli --mock status
radeontune-cli --mock telemetry --follow --hz 2
radeontune-cli set power-cap 180
radeontune-cli profile apply Efficiency
radeontune-cli fan curve-set "30:20,60:40,90:85"
radeontune-cli workload discover
radeontune-cli workload inspect http://127.0.0.1:1248
radeontune-cli workload headroom --gpu GPU-0
```

Add `--mock` to any command to talk to the dev/mock endpoint instead of a
real daemon; add `--json` for machine-readable output.

The mutating commands wake a sleeping card by default: if the GPU is
runtime-suspended, the daemon resumes it (a momentary `power/control=on`
hold), applies the change, and releases it, and the CLI prints that it did
(`<gpu> was runtime-suspended: tunerd resumed it ...`). Pass `--no-wake` to
get the refusal instead, which is what you want when you are checking what
the daemon would do to an idle card without touching its power state.

`workload` commands are read-only. `discover` scans configured and local
loopback model servers and reports correlation evidence; `inspect ENDPOINT`
returns one discovered endpoint; and `headroom --gpu GPU` evaluates the
daemon's eviction-guard evidence for that GPU. When more than one GPU has
headroom evidence, the command refuses to pick one: pass `--gpu` explicitly.
Human output retains each value's availability, source, observation time, and
reason; `--json` emits the canonical evidence serializer output.

## Troubleshooting

- **"cannot connect to tunerd" / exit code 2 from the CLI** — no daemon is
  answering at the resolved endpoint. Either start one
  (`python -m daemon.tunerd` or `python -m daemon.tunerd --mock`), pass
  `--mock` to try the dev endpoint, or use `run.py` which does this for
  you.
- **Sliders/fan curve are all disabled or show no range** — the GUI
  hasn't received `Limits` for the selected GPU yet; wait for the
  connection banner to clear, or check the Daemon page for driver errors.
- **`GpuAsleep` error applying a change** — the GPU is runtime-suspended
  (Linux). The GUI will offer to "wake and apply"; from the CLI, this
  currently requires reading the state first (runtime-PM safety per
  `docs/SAFETY.md` S2 — mutations that need the card awake are rejected
  unless explicitly requested with wake).
- **Windows service won't start** — check `sc.exe query tunerd` and the
  Application event log; re-run
  `packaging\windows\install-service.ps1` from an elevated prompt if the
  venv or service registration is stale.
- **Linux service won't start / permission denied on the socket** — check
  `systemctl status tunerd` and `journalctl -u tunerd`; make sure your
  user is in the `tunerd` group (`groups $USER`) and that you've logged
  out/in since `install-linux.sh` added you to it.

## Uninstall

A system install (from a validated release stage using
`sudo ./packaging/install-linux.sh --release-stage DIR --version VERSION`) is
removed with the matching uninstaller, which needs root:

```sh
sudo ./packaging/uninstall-linux.sh
```

Preview exactly what it would remove without changing anything:

```sh
sudo ./packaging/uninstall-linux.sh --dry-run
```

Keep the daemon's state directory (`/var/lib/tunerd`, for example your saved
profiles and last-applied state) while removing everything else:

```sh
sudo ./packaging/uninstall-linux.sh --keep-data
```

Warning: the uninstaller **stops and disables `tunerd.service`** and removes
its systemd unit, the application tree in `/opt/radeontune`, the runtime
directory, the desktop entry and icon, and the `tunerd` group. It also
removes your user from the `tunerd` group. Add `--keep-data` to preserve
`/var/lib/tunerd`; without it, that directory is deleted too.

To remove a per-user install instead, use:

```sh
./packaging/install-user.sh --uninstall
```
