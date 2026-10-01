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
  On the measured R9700 the fan table itself cannot hold a pwm of 0 (the
  kernel refuses the write with EINVAL) and its floor is 30 %, so **true 0 RPM
  is firmware-owned**: the daemon's fan controller commits the configured
  curve at/above `FAN_ENGAGE_C` (35 °C) and releases the table back to the
  firmware at or below (`FAN_ENGAGE_C` − `FAN_HYSTERESIS_C`), which is where
  the fan reaches 0 RPM. A curve containing a 0 is refused with a message
  naming that constraint, never silently floored.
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
- A released, cool card is quieter still: 9 s is longer than the autosuspend
  window but a read landing on a card that is *already* awake re-arms it
  every time, so on the measured R9700 a subscriber kept the card in D0 for
  the five seconds of every nine and the fan (which only stops in D3cold)
  never stopped. While the fan table is released **and** the last reading is
  at or below the engage-hysteresis point, the daemon reads sensors at most
  once every 30 s (`QUIET_SENSOR_INTERVAL_S`), keeps notifying at the
  subscribed rate with `stale_s` plus its own `read_deferred_reason`, and
  polls only the PM files in between so a card that has gone to sleep is
  reported asleep at once. While that is in force the firmware owns the fan
  and the firmware's own curve is what protects the card, which is what makes
  the longer window acceptable; a workload starting in that window gets the
  configured curve within half a minute. The decision is the watchdog's
  (`Watchdog.telemetry_quiet()`, in-memory, no hardware read) and it is never
  quiet while the curve is committed, while the emergency lock is held, or on
  a reading that does not exist.
- `daemon_status` never probes hardware: the GPU id list comes from the
  driver's cached discovery (`BaseDriver.known_gpu_ids()`), never from a
  `list_gpus()` walk. The GUI polls this every 3 s, and a walk re-probes every
  awake card — a burst of PM-referencing reads shorter than the 5 s
  autosuspend window, i.e. the app holding the card awake (and its fan on) for
  as long as it is open. That was measured on the R9700 on 2026-09-15.
- Mutations on a sleeping GPU: return `GpuAsleep` unless the request carries
  `wake: true`, and a request that carries it **resumes the card for real**
  before touching anything. `wake: true` used to only skip that refusal, so
  the next hwmon/`pp_*` access failed with EBUSY on the D3cold card and the
  error's own advice ("wake it before mutating state, or pass wake=true")
  pointed at something that did not work.
- The resume uses the one interface userspace has and the daemon may write:
  `power/control=on`, which disables runtime PM for the device and makes the
  runtime-PM core resume it (`pm_runtime_forbid()` -> `__pm_runtime_resume()`).
  The daemon then waits for the PM-safe `power/runtime_status` to read
  `active`, waits `WAKE_SETTLE_S` (350 ms, the measured window after a D3cold
  exit), runs the mutation, and releases the hold by writing back the value it
  found, so the card is left on the runtime PM it had (normally `auto`) and
  autosuspends again. The forbidden `/dev/dri/*` open stays forbidden: a DRM
  client is not a wake mechanism the daemon may use.
- `power/control` has two holders with different lifetimes, reference-counted
  per GPU (`LinuxSysfsDriver._pm_holds`): the eviction guard's long hold (S7)
  and a `wake: true` mutation's momentary one. A release that still has a
  holder writes nothing, and a first hold that finds the file already `on`
  writes nothing and never releases somebody else's hold. A wake that fails
  releases only its own hold and writes nothing else.
- A hold outlives the process that took it, and `power/control` does not say
  who wrote it, so the daemon records the holds it **authors** (with the value
  it wrote `on` over) in `state.json` before the write, and at startup it
  reads the file and adopts the hold when that record proves it was its own;
  the ordinary guard poll then releases it as soon as VRAM allows. An `on` no
  record of ours covers - an operator's pin, or the sibling daemon's (S8) - is
  reported and left completely alone, never written to. Every clean exit gives
  back the holds the daemon is still holding, except a card still inside the
  eviction band, whose hold stays with its record for the next start to adopt
  and release (S7). `shared.safety.evaluate_pm_hold_startup` is the decision;
  `LinuxSysfsDriver.read_pm_control` / `adopt_pm_hold` / `set_pm_hold` are the
  I/O, and `DaemonState.record_pm_hold` is the record.
- A resume the daemon cannot perform is reported as itself: `GpuAsleep`
  naming the state it read (`power/runtime_status`, `power_state`), what the
  resume attempt was, what the card reads now, and the one remedy left to the
  operator (a process that opens the card, `/dev/dri/renderD*`).
- A `wake: true` request keeps the S1 range check the sleeping path had: once
  the wake has brought the card up it is probed, so the value is validated
  against the **live** driver ranges rather than the cached ones.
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
- VRAM in use is measured from a **PM-safe** source: on Linux the DRM fdinfo
  blocks under `/proc/<pid>/fdinfo/<fd>` (`daemon/drivers/procfs_vram.py`),
  which open no device and take no runtime-PM reference. That source is the
  guard's poll path, and it never reads `mem_info_vram_used` itself: the
  attribute re-arms the 5 s autosuspend timer, and measured on this machine a
  once-a-second read pinned the card in D0 for a whole 90 s window (0 ms
  asleep, fan 2044 RPM) where the same window with the daemon stopped was
  ~100% asleep. The one read of that attribute on the poll path is the
  conditional coverage confirm below, and it is not at poll rate: it happens
  only when the PM-safe scan came back incomplete **for this device**, at
  most one attempt per `GUARD_CONFIRM_INTERVAL_S` (60 s), and never on a
  suspended card. The pattern that pinned the card was the 1 Hz read; one
  bounded attempt, in the single state where the scan is blind and being
  wrong freezes the machine, is not that.
- Total GTT (`mem_info_gtt_total`) is PM-referencing but static, so it is read
  at most once per device, while awake, and cached from then on. A suspended
  card is never measured at all: an existing hold is kept using the last value
  seen while awake, and no new hold is engaged.
- **The measurement is a lower bound, and the guard treats it as one.** The
  fdinfo aggregate sums per-client `drm-total-vram`; `mem_info_vram_used` is
  the device-wide allocation. The fdinfo one is the smaller, and the
  difference is **two separate gaps** with different causes, magnitudes and
  consequences:
  - A **device-wide baseline** that belongs to no live DRM client: scanout and
    display buffers, kernel allocations, buffers whose owning client has no
    live fd. Order tens of MB and roughly constant. Measured on the R9700 at
    idle, with no KFD client resident: fdinfo 831,488 bytes against
    `mem_info_vram_used` 59,912,192, so a baseline of about 59 MB. Against a
    14.9 GB engage threshold that is noise, and it changes no decision. (The
    1.4% ratio those two numbers make is one sample of a quantity with no
    stable value, not a property of the source: with a 17.7 GiB model loaded
    through ROCm the same ratio is ~0.005%, under a Vulkan workload ~95%. It
    bounds the baseline and says nothing about the gap below.)
  - A **per-client KFD blind spot** that is unbounded and fatal. Verified on
    this machine: a client allocating through ROCm/KFD publishes no `drm-`
    fields at all, so an entire client is invisible and a 17.7 GiB model can
    read as zero. This gap alone is what the design has to answer.
  So:
  - Every gap is **scoped to the device**. An fd whose block carries no
    attribution is resolved through `/sys/class/drm/<node>/device` (a symlink
    read, PM-safe); if it belongs to another card, as a compositor's iGPU fd
    does for the life of a session, it is discarded rather than made into this
    card's gap. Without this, one unrelated process's fd holds this card awake
    forever.
  - An **incomplete measurement is not a number the guard acts on**, in either
    direction, with one exception: a measurement that does not cover the
    device but already meets the engage threshold **engages** the hold.
    Holding cannot be wrong there: for a lower bound the truth is at least
    that large, and the confirm-disagreement case below publishes the larger
    of two disagreeing sources, which is above the truth as well. A release is
    never decided that way: it is only ever decided on a device-wide figure,
    so when the confirm supplied one, the published measurement carries it
    (`device_wide_bytes`) and the release keys on that figure, never on the
    incomplete number itself. Anything else incomplete is a cannot-evaluate:
    it never releases a hold, and it is never read as an idle card either. An
    831 KB scan against a 14.9 GB threshold is reported, not quietly passed
    over.
  - An incomplete measurement **obliges the guard to obtain a complete one**,
    which is the confirm below. That is the terminating path out of every hold
    that the one-sided engage rule is not itself defending: the invariant is
    that no such hold depends on another process's behaviour to end. The
    confirm's answer is a device-wide figure, so it ends the hold in both of
    its outcomes: when it is the larger of the two sources the published
    measurement becomes device-wide and releases normally, and when the
    per-client sum is the larger, that sum is an upper bound on the confirm's
    figure, so the release is decided on the confirm's figure, which the
    published measurement carries as `device_wide_bytes`. The one hold the
    confirm does not end is the one the engage rule took on a published value
    that still meets the engage threshold (the bullet above): releasing there
    would be undone by the very next poll, which sees the same sum, finds no
    hold and engages again, so the guard would drop and re-take the hold around
    every confirm, writing `power/control` both ways once per confirm interval.
    Holding there is the deliberate over-measurement direction and costs a
    sleep cycle, never the freeze.
  - `VramInUseMeasurement` carries `complete`, `gaps` and `device_wide_bytes`
    (stable gap-kind slugs, which is what log de-duplication keys on; and the
    device-wide figure the release may be decided on, present only when a
    device-wide read answered with a smaller number than the published
    value), and `Watchdog.guard_status()` reports the coverage flag per GPU
    alongside the measurement's own words. The invariable half, the blind
    spot itself, is `procfs_vram.BLIND_SPOT_NOTE`, a constant a UI holds
    rather than one the status re-sends every poll.
  - The thresholds stay 0.90 / 0.72. Moving them cannot fix a blind spot: the
    missing amount is not a bounded offset but a whole invisible client (a
    17.7 GiB model can read as zero), while a lower margin would hold the card
    awake more often and buy nothing.
- **The coverage confirm is conditional, not scheduled, and not
  configurable.** The device-wide `mem_info_vram_used` is read when, and only
  when, the PM-safe scan came back incomplete **for this device**, at most one
  attempt per `Watchdog.GUARD_CONFIRM_INTERVAL_S` (60 s), and only on a card
  already confirmed awake. It never wakes a sleeping card. There is no
  tradeoff to configure, because the read costs no sleep in the states that
  need it: while a hold is in force `power/control` is already `on`, so there
  is no armed autosuspend timer to re-arm, and with no DRM client of the
  device open the scan is complete and the confirm never runs (the measured
  100%-asleep case is untouched). The one state where it does cost a sleep
  cycle is an unattributable client on an awake, unheld card, which is exactly
  the state where being wrong freezes the machine. A confirmed measurement
  says in its own reason which source its number came from, and reports a
  disagreement between the two rather than hiding it behind a `max()`; the
  interval bounds **attempts**, not answers, so a confirm that fails or
  returns nothing changes no measurement, is not published as a confirmation,
  and still consumes the interval: an attempt that took no PM reference may
  not license another attempt on the next poll, or a driver whose
  `mem_info_vram_used` exists but errors would be read at 1 Hz, which is the
  read this whole section exists to prevent. When the two sources disagree
  with the per-client sum larger, the larger is what the guard acts on but the
  published measurement does **not** claim to be device-wide: it stays
  incomplete and keeps the scan's gap kinds, and it carries the confirm's own
  smaller figure as `device_wide_bytes`. That figure, not the sum, is what the
  release is decided on: releasing is sound there because the sum can only be
  above the device-wide truth, while withholding the release would hold the
  card awake, without limit, on a figure the guard has just measured to be
  idle, for as long as the over-counting lasts. The single release rule in the
  bullet above is unchanged: a hold is only ever dropped on a device-wide
  figure, and it is not dropped where the published value itself still meets
  the engage threshold (see the terminating-path bullet above).
- A missing measurement is `None`, never a fabricated 0, and a cannot-evaluate
  result never drops an existing hold.
- The guard only ever writes `power/control`; it never touches fan, voltage or
  power cap, so it can never block or suppress the S1 thermal emergency
  response. It shares that one file with the momentary wake hold of S2, which
  is why both holds are reference-counted (neither release can drop the
  other's).
- A guard hold does not disappear with the daemon that took it:
  `power/control=on` is device state, and until this the daemon only ever
  released a hold it was still holding, so one restart or crash left the card
  pinned awake by nobody - and a pinned card can never reach the firmware's
  0 RPM idle. Startup adoption and the shutdown release (S2) are what keep a
  hold owned across daemon lives. The one hold deliberately left behind is a
  card still at or above the release threshold when the daemon stops: dropping
  it there would let the card runtime-suspend with more VRAM resident than GTT
  can absorb, which is the freeze this section exists to prevent. It stays,
  its record stays with it, and the next daemon start adopts and releases it
  as soon as the measurement allows - immediately, when the guard is disabled
  by configuration and this daemon is therefore never holding a card awake.
- `EVICT_GUARD` (default 1, enabled) and `EVICT_GUARD_MARGIN` (default 0.90)
  are read from the daemon's KEY=VALUE config file
  (`daemon/config.py`, default `/etc/tunerd/tunerd.conf`); an invalid value
  falls back to its documented default and is logged, never silently applied.
- Startup readiness: `Watchdog.start()` performs one *synchronous* initial
  evaluation per GPU before it returns, so a hold a running daemon needs is
  already engaged when the daemon first answers on its socket. The outcome is
  published as `ready` / `ready_reason` (plus per-GPU
  `evaluated`/`holding`/`reason`) in `guard_status()`, which is the
  `eviction_guard` block of `daemon_status`, and as exactly one explicit
  `eviction guard ready:` line per GPU in the daemon log. `ready` is false
  until that evaluation has completed for every GPU without a driver failure;
  a failed look is reported as not-ready with its reason and retried on the
  next poll tick. `daemon/readiness.py` (`python -m daemon.readiness
  --socket <endpoint>`) is the probe over that contract: exit 0 ready, 1
  answered but not ready, 2 unreachable. It fails closed on an older daemon
  that reports no `eviction_guard` block at all.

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
`detect_sibling_daemon()`. The state file is corroborative only: a live
process or an active/activating unit decides exit 4, while a fresh file alone
never blocks startup:

- `state-file-fresh`: the sibling's state file (default
  `/run/r9700-tunerd/state`) exists, is non-empty, and was written within
  900 s.
- `unit-active` / `unit-activating`: `systemctl is-active
  r9700-tunerd.service` reports `active` or `activating`.

When live-process or active-unit evidence makes `sibling.detected` true, it is
logged at error level and the daemon exits with **exit code 4** (distinct from
the existing-daemon code 3). A fresh state-file-only observation neither
triggers exit 4 nor necessarily emits a startup log. A stale state file alone
is deliberately **not** detection: a daemon that died hours ago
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

### Handing over from the legacy daemon safely
`packaging/install-linux.sh --handover-legacy` is the supported way to retire
a **running** legacy daemon without dropping the discrete GPU's hold (the
2026-09-12 OOM: the legacy unit's `ExecStopPost` ran `release-hold`, the
replacement daemon never came up, and the card evicted ~18 GB of resident
VRAM into system RAM). Without that flag the installer refuses to continue
while a legacy daemon is active; it never stops one behind the operator's
back.

With the flag, the transaction is ordered and fails closed:

1. a temporary runtime drop-in
   (`/run/systemd/system/r9700-tunerd.service.d/zz-radeontune-handover.conf`)
   sets `ExecStopPost=` for the legacy unit, so stopping it cannot release
   the hold, followed by `systemctl daemon-reload`;
2. exactly one PCI BDF from `LEGACY_STATE_PATH` is accepted: it must be an
   AMD display GPU present in sysfs with readable `power/control=on`. Only
   that exact device is snapshotted and later required by readiness; unrelated
   AMD/non-display devices and operator `on` pins are outside the transfer.
   The legacy unit is then stopped, and the run fails if that exact hold no
   longer reads `on`;
3. `tunerd` is enabled and started only now, then the installer waits for
   *both* an active unit *and* `daemon/readiness.py` reporting the new
   eviction guard ready;
4. only then is the legacy unit disabled and the drop-in removed.

On any failure, including an interrupted run, and before any cleanup: every
snapshotted device is restored to `power/control=on`, the legacy unit is
started and verified active, the drop-in is removed only after that
verification (it is deliberately left in place if the legacy daemon cannot be
brought back), the replacement is stopped so it cannot crash-loop beside the
restored daemon, the legacy unit's enablement is left exactly as it was, and
the script exits non-zero. A successful handover is never reported unless
both the hold continuity and the new guard readiness were proven.

The locations the script touches (`SYSTEMCTL`, `SYSTEMD_UNIT_DIR`,
`RUN_SYSTEMD_DIR`, `STATE_DIR`, `DESKTOP_DIR`, `ICON_DIR`, `SYSFS_ROOT`,
`TUNERD_SOCKET`, `READINESS_CMD`, `READINESS_TIMEOUT_S`, `HANDOVER_TIMEOUT_S`,
`LEGACY_UNIT`, `NEW_UNIT`, `PYTHON_BIN`) are all overridable, which is how
`tests/test_install_handover.py` drives the whole transaction against a fake
systemd and a synthetic sysfs tree: no test or default command ever writes
the host's real `power/control`.

### Ship-path decision (owner, 2026-10-01)
The handover target is the **Rust daemon `infertuned`** (`rust/`, protocol
v1.0). The Python `tunerd` is deprecated for hardware writes: it must not be
used as the handover replacement, receives no new features, and remains in
the tree only as legacy reference. `--handover-legacy` therefore names the
retired *r9700-tunerd* service, not the Python daemon — and until the plan-8
handover is accepted, `r9700-tunerd.service` is the ONLY live writer; never
run `infertuned` writer-on beside it. The transitional cap-writer shell-out
(`rust/packaging/r9700-cap-writer.sh` → r9700-tunerd CLI) is a stopgap:
tracked for replacement by infertuned's own sanctioned writer path
(DRM-free, same validation/snapshot/rollback bounds).
