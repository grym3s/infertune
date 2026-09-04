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
