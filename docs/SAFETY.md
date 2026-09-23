# Safety contract (hard rules; every builder and reviewer checks these)

Derived from the measured behaviour of an AMD RDNA4 card under Linux runtime
PM (see the r9700-tunerd project). They apply to `shared/safety.py`, both
drivers, the watchdog, and the GUI.

## S1 Hard limits (`shared/safety.py`, immutable constants + `clamp()` helpers)
- Voltage offset: never below **-300 mV** or above **+0 mV** regardless of what
  a driver reports; and always within the driver-reported range.
- Power cap: within the driver-reported `min..max`; never above `max`, never
  below `min`; if the driver reports nothing, the call is `Unsupported`.
- Clock offset: within the driver range; absent range → `Unsupported`.
- Fan: pwm 0–100 %; when junction temp > 60 °C the effective pwm floor is 20 %;
  a curve must have ≥ 2 points, temps strictly increasing within 0..110 °C,
  pwm non-decreasing; the last point at ≥ 90 °C must be ≥ 80 % (validated).
- Thermal emergency: junction ≥ **95 °C** (or edge ≥ 90 °C when junction is
  unavailable) → watchdog forces fan mode `auto` (firmware), voltage offset 0,
  power cap to driver default, emits `watchdog thermal_emergency`, and holds
  (`Locked`) until temp < 80 °C for 30 s → `recovered`.

## S2 Runtime-PM safety (Linux)
- While a GPU's `power/runtime_status` is `suspended`, the driver reads **only**
  `power/runtime_status`, `power_state`, `power/control`,
  `power/runtime_suspended_time`. No hwmon, no `pp_*`, no `gpu_busy_percent`,
  no `mem_info_*`. Telemetry for a sleeping GPU is `awake:false` with nulls.
- Never open `/dev/dri/*` from the daemon, the client, or tests.
- Sensor reads re-arm the card's autosuspend: the telemetry poller reads
  sensors at the subscribed rate only while `awake`; when the card is asleep
  it polls only the PM files (every 2 s) and resumes sensor reads on wake.
  With subscribers and the card awake but idle (`gpu_busy_percent` < 5 %),
  the daemon backs off to one real sensor read every 9 s (longer than the
  5 s autosuspend re-arm window) while still emitting `telemetry`
  notifications at the subscribed rate by repeating the last sample with
  `awake`/`stale_s` set (docs/PROTOCOL.md). With no subscriber at all, the
  poll loop reads only the four PM files above — never hwmon/pp_*/
  gpu_busy_percent/mem_info_* — until something subscribes.
- Mutations on a sleeping GPU: validate against cached limits; if the write
  requires the card awake, return `GpuAsleep` unless the request carries
  `wake: true`.
- Identify GPUs by vendor/device/subsystem (+ PCI address as an id string
  discovered at runtime); never by `card0`/`card1` numbers.

## S3 Atomicity and read-back
- Every mutation: validate → snapshot current values → write → read back →
  on any exception restore the snapshot → return the read-back `GpuState`.
- The daemon logs every mutation with before/after values.

## S4 Watchdog
- Detects driver reset / device disappearance (sysfs path vanishes, reads
  raise, or ADLX reports device lost), thermal emergency (S1), and daemon
  crash recovery on start (re-apply the last applied `GpuState` from
  `state.json` only if the GPU identity matches).
- Emergency actions never raise; they log and notify.
- Idle safety (docs card W12): the watchdog itself must never be the
  thing that keeps a GPU awake. When a GPU has telemetry subscribers, the
  watchdog's thermal check piggy-backs on the samples that subscription
  loop already reads (`IpcServer.latest_sample()`) instead of reading
  sensors on its own. With no subscriber, it reads sensors at most every
  30 s, and only after confirming via the PM-safe-only `is_awake()` check
  that the card is already active — it never wakes a sleeping card just
  to look at its temperature. Trade-off: a GPU that has no telemetry
  subscriber and does not wake on its own can, in principle, sit in a
  genuine thermal emergency for up to 30 s before the watchdog's next
  rate-limited check notices it (rather than being caught within one
  `poll_interval_s` tick as before). This is accepted deliberately: the
  alternative — the watchdog polling sensors on every tick regardless of
  subscribers — is exactly the bug this card exists to fix (a poll that
  re-arms amdgpu's autosuspend every 1 s and never lets the card sleep,
  per S2). A GUI or CLI actively watching a GPU (i.e. subscribed) still
  gets the full, tight thermal-emergency detection latency via the
  piggybacked subscriber cadence.
- Post-wake re-apply (the measured D3cold protocol): the VDDGFX voltage
  offset does not survive a runtime suspend. The watchdog detects a wake
  from the monotonic `power/runtime_suspended_time` counter (a PM-safe
  read, so this never wakes the card), treating an increase seen while the
  card is active as proof a suspend/wake cycle happened, even when a poll
  missed the `suspended` state itself. On a detected wake it settles for
  350 ms, re-verifies the card is active, re-applies the voltage offset
  (validated against the live OD range, with a bounded retry on the
  transient `EBUSY`/`EAGAIN`/`EIO`/`ETIMEDOUT` errors) and only then
  checks the power cap, rewriting it only if it actually came back wrong
  (the cap survives suspend). One attempt per wake, no re-writes while the
  card stays active. The wake and whether the re-apply succeeded are
  reported as a `woke` watchdog notification with `reapplied: bool`.

## S5 Privilege
- `tunerd` is the only process that writes hardware. RadeonTune (GUI/CLI)
  never touches sysfs/ADLX directly, including in `--mock` mode.
- Linux socket 0660 root:tunerd; dev/mock socket in `$XDG_RUNTIME_DIR` 0600.
- `shutdown` only from the socket owner's UID (SO_PEERCRED) / pipe owner.

## S6 Mock driver
- `mock_driver.py` is a **dynamic** emulator: a thermal model (heat in from
  power, cooling from fan pwm and ambient), busy load that varies with a
  simulated workload schedule, clocks that follow load and offsets, fan RPM
  from pwm; it honours limits, exposes `supports` = all true, and can be
  scripted (`load_profile`) so the binner and GUI behave realistically.
  No constant numbers in telemetry.

## S7 VRAM eviction guard (`shared/safety.py`, the watchdog)
Derived from the freeze incident recorded in the project KB note
[[dgpu-vram-eviction-hazard]]: a BIOS memory setting halved the card's GTT to
about 15.5 GiB, and a 17.7 GiB model resident in VRAM froze the machine when
the idle kernel tried to runtime-suspend it (D3cold) and had to evict more
VRAM than GTT could absorb inside the resume path.

- While VRAM in use is at or above `EVICT_GUARD_MARGIN_DEFAULT` (0.90) of
  total GTT, the watchdog holds the card awake by writing `power/control=on`
  so it cannot runtime-suspend.
- Once usage falls to or below `EVICT_GUARD_RELEASE_FRACTION` (0.80) of the
  engage threshold (0.72 of GTT at the default margin), the hold is dropped
  and normal runtime PM (`power/control=auto`) resumes unchanged. The gap
  between the two thresholds is deliberate hysteresis: it stops the guard
  flapping around a single line.
- Both measurements are PM-safe. VRAM in use is aggregated from the DRM
  fdinfo blocks under `/proc/<pid>/fdinfo/<fd>` (`daemon/drivers/procfs_vram.py`),
  never from `mem_info_vram_used`: reading that attribute takes a runtime-PM
  reference and re-arms the card's 5 s autosuspend timer, which pinned the
  card awake for a whole 90 s window when the guard polled it once a second
  (measured; see the project KB note). Procfs opens no device, so it is safe
  to read at any rate, including while the card is suspended. Total GTT comes
  from the static `mem_info_gtt_total`, read **at most once per device and
  only while the card is awake**, then cached: total GTT cannot change while
  the machine is up, so the poll tick never touches `mem_info_*` again. While
  the card is runtime-suspended nothing is measured with a PM-referencing
  read at all: an existing hold is kept using the last values seen while
  awake, and no new hold is engaged.
- A missing measurement is `None`, never a fabricated 0, and a cannot-evaluate
  result never drops an existing hold. An unavailable PM-safe source is
  reported as unknown with its reason (once per distinct reason, so a poll
  every second cannot flood the log); the guard never falls back to a
  PM-referencing read to fill the gap.
- The guard only ever writes `power/control`; it never touches fan, voltage or
  power cap, so it can never block or suppress the S1 thermal emergency
  response.
- `EVICT_GUARD` (default 1, enabled) and `EVICT_GUARD_MARGIN` (default 0.90)
  are read from the daemon's KEY=VALUE config file
  (`daemon/config.py`, default `/etc/tunerd/tunerd.conf`); an invalid value
  falls back to its documented default and is logged, never silently applied.

## S8 Sibling-daemon interlock (`daemon/sibling.py`, `daemon/tunerd.py`)
A machine can have two privileged tuner daemons installed at once: this
project's `tunerd` (unit `tunerd.service`) and the older `r9700-tunerd`
(unit `r9700-tunerd.service`). Both write the **same** AMD Radeon
attributes: `pp_od_clk_voltage` (voltage offset), `power1_cap` (power cap),
`gpu_od/fan_ctrl/fan_curve` (fan curve), and `power/control` (runtime PM).
That makes running both at once worse than duplicated tuning:

- One daemon's restore-to-firmware (fan mode `auto`, a reset to defaults, or
  shutdown) silently undoes the **other** daemon's active fan curve.
- Both contend for ownership of `power/control`: the sibling's VRAM eviction
  guard holds the card awake (`ACTIVE_HELD`) while the other daemon's PM
  handling tries to let it suspend, so each side keeps overwriting the other.
- Neither daemon can tell who the current values really belong to, so the
  read-back state each one reports is no longer trustworthy.

The interlock is a **read-only** startup check. Before any hardware access
(ahead of driver selection and `list_gpus()`), `tunerd` calls
`detect_sibling_daemon()` and refuses to start when either piece of
independent evidence fires:

- `state-file-fresh`: the sibling's state file (default
  `/run/r9700-tunerd/state`) exists, is non-empty, and was written within
  900 s.
- `unit-active` / `unit-activating`: `systemctl is-active
  r9700-tunerd.service` reports `active` or `activating`.

Every piece that fired is logged at error level, and the daemon exits with
**exit code 4** (distinct from the existing-daemon code 3). A stale state
file alone is deliberately **not** detection: a daemon that died hours ago
leaves its file behind, and refusing to start forever because of a stale
file would be its own bug (the reason string explains the staleness). The
default unit probe never raises and never uses `sudo`; a missing `systemctl`,
a timeout, or unrecognised output all read as "not active", so a broken
probe can never block startup. `--mock` is never blocked (it touches no
hardware) but still reports what it detected.

The documented override is the environment variable **`TUNERD_ALLOW_SIBLING`**
(accepts `1` or `true`): it downgrades the refusal to a loud warning and
starts anyway. Use it only when you genuinely intend to run both daemons.
`TUNERD_SIBLING_STATE_PATH` and `TUNERD_SIBLING_UNIT` override the two
evidence locations (mainly for tests and unusual installs).

What an operator should do instead of overriding: stop and disable the
sibling first, for example `sudo systemctl disable --now r9700-tunerd.service`,
confirm it is gone (`systemctl is-active r9700-tunerd.service`), let the
runtime PM it was holding (`power/control`) return to `auto`, and only then
start this daemon. Run one tuner daemon per GPU, never two.
