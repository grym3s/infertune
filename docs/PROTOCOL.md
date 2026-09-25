# tunerD ⇄ RadeonTune protocol

Transport: **JSON-RPC 2.0**, one JSON object per line (`\n`-delimited, UTF-8),
bidirectional on one connection.

| Platform | Endpoint | Dev / `--mock` endpoint |
|---|---|---|
| Linux | UNIX socket `/run/tunerd/tunerd.sock` (0660, owner root, group `tunerd`) | `$XDG_RUNTIME_DIR/tunerd.sock` (0600, owner = user) |
| Windows | Named pipe `\\.\pipe\tunerd` | `\\.\pipe\tunerd-<username>` |

`shared/protocol.py` is the single source of truth: it defines every method
name, the dataclasses below (`to_dict()` / `from_dict()`), the error codes,
`encode(msg) -> bytes` / `decode(line) -> dict`, and `resolve_endpoint(mock: bool)`.
The client and the daemon import it; neither may hand-write a message shape.

## Requests (client → daemon)

| Method | Params | Result |
|---|---|---|
| `hello` | `{client: str, version: str, protocol?: str, capabilities?: object}` | `HelloResult` |
| `list_gpus` | `{}` | `[GpuInfo]` |
| `get_limits` | `{gpu: str}` | `Limits` |
| `get_state` | `{gpu: str}` | `GpuState` |
| `get_telemetry` | `{gpu: str}` | `TelemetrySample` |
| `subscribe` | `{gpu: str, hz: float}` (0.5–2.0) | `{subscribed: true}` then `telemetry` notifications (adaptive cadence: sensor reads slow to at most 1 per 9 s below 5 % busy, and to at most 1 per 30 s while the OD fan table is released and the card is cool, docs/SAFETY.md S2/S4; `stale_s` marks a repeated sample, `read_deferred_reason` carries the daemon's own words for why it is holding one, and `fan_control` says who is driving the fan) |
| `unsubscribe` | `{gpu: str}` | `{subscribed: false}` |
| `set_power_cap` | `{gpu, watts: float, wake?: bool}` | `GpuState` |
| `set_voltage_offset` | `{gpu, mv: int, wake?: bool}` | `GpuState` |
| `set_clock_offset` | `{gpu, mhz: int, wake?: bool}` | `GpuState` |
| `set_fan_mode` | `{gpu, mode: "auto"\|"manual"\|"curve", pwm_pct?: int, wake?: bool}` | `GpuState` |
| `set_fan_curve` | `{gpu, points: [[temp_c, pwm_pct], ...], wake?: bool}` | `GpuState` |
| `apply_profile` | `{gpu, profile: Profile, wake?: bool}` | `GpuState` |
| `reset_defaults` | `{gpu, wake?: bool}` | `GpuState` |
| `list_profiles` | `{}` | `[Profile]` (daemon-side store) |
| `save_profile` | `{profile: Profile}` | `Profile` |
| `delete_profile` | `{name: str}` | `{deleted: true}` |
| `set_auto_switch` | `{rules: [AutoSwitchRule]}` | `{rules: [...]}` |
| `daemon_status` | `{}` | `DaemonStatus` |
| `shutdown` | `{}` | `{ok: true}` (only from the same UID / pipe owner) |
| `mock_load` | `{gpu, pct: float\|null}` | `{ok: true}` |

`mock_load` is a test seam exposed only when the daemon is running the mock
driver (`--mock`): it pins (`pct` a number) or releases (`pct: null`) the
mock driver's simulated load percent, letting `client/binner.py` run a
deterministic workload phase without real hardware or a shell command. Any
non-mock driver raises `Unsupported` (1003).

Every mutating call is validated against `Limits` **and** `shared/safety.py`
before it touches hardware, is applied atomically (all-or-nothing, previous
values restored on any failure), and read back from the driver; the returned
`GpuState` is the read-back, never the requested value.

### `wake` (optional on every mutating call, default `false`)

Whether the daemon may resume a **runtime-suspended** GPU to apply the change.
A suspended card serves no hwmon/OD attribute: an access to one fails with
EBUSY, so `wake: false` on a sleeping card is refused with `1005 GpuAsleep`
rather than attempted. `wake: true` means the daemon resumes the card **itself**
before it writes anything: it takes a momentary hold on `power/control=on`
(disabling runtime PM is what makes the runtime-PM core resume the device),
waits for the PM-safe `power/runtime_status` to read `active`, waits
`WAKE_SETTLE_S` (350 ms), applies and reads back, then releases the hold by
writing back the value it found, so the card returns to `auto` and its normal
autosuspend. The response is the read-back `GpuState` with
`runtime_pm.status == "active"`.

The daemon never opens `/dev/dri/*` (docs/SAFETY.md S2), so a card it cannot
resume this way is reported as `1005` naming the state it read, the resume
attempt and its outcome, and the one remedy left to a human: a process that
opens the card (`/dev/dri/renderD*`), after which the same call succeeds with
or without `wake`. Nothing is written when the resume fails.

`wake: true` also keeps the range check: once the card is up it is probed, so
the requested value is validated against the live driver ranges rather than
the cached ones (docs/SAFETY.md S1/S2).

## Notifications (daemon → client, no `id`)

| Method | Params |
|---|---|
| `telemetry` | `TelemetrySample` |
| `state_changed` | `GpuState` (after any mutation, including watchdog actions) |
| `watchdog` | `{gpu, event: "thermal_emergency"\|"driver_reset"\|"recovered"\|"woke", detail: str}`; the `woke` event (the card returned from runtime suspend) also carries `reapplied: bool` (did the daemon re-apply the last known state) |
| `daemon_log` | `{level, message}` |

## Data models (core fields present; unknown = `null`)

```
DaemonInfo     {name:"tunerd", version, platform:"linux"|"windows", mock:bool, pid:int,
                socket:str, driver:str}
HelloResult    {DaemonInfo fields, protocol:"1.0", capabilities:{name:version}}
GpuInfo        {id:str, name:str, vendor_id:str, device_id:str, subsystem:str|null,
                bus:str|null, driver:str, vram_mb:int|null, supports:{power_cap,
                voltage_offset, clock_offset, fan_control, runtime_pm}: bool,
                capabilities?:{operation:{supported:bool, reason:str|null}}}
Limits         {gpu, power_cap_w:{min,max,default}, voltage_offset_mv:{min,max},
                clock_offset_mhz:{min,max}|null, fan_pwm_pct:{min,max}, temp_c:{max_safe,
                emergency}, source?:"live"|"cached"|"unknown" (optional, default "live")}
GpuState       {gpu, power_cap_w|null, voltage_offset_mv|null, clock_offset_mhz|null,
                fan:{mode, pwm_pct|null, curve:[[t,p],...]|null}, profile:str|null,
                runtime_pm:{status:"active"|"suspended"|"unknown", control:str|null},
                stock:bool, ts:float, verified_at:str|null (optional, default null)}
TelemetrySample{gpu, ts:float, awake:bool, temp_c:{junction,edge,memory}|nulls,
                power_w, fan_rpm, fan_pwm_pct, clock_mhz:{gfx,mem}, busy_pct,
                vram_used_mb, voltage_mv, stale_s?:float (optional, default 0.0),
                read_deferred_reason?:str|null (optional, default null),
                fan_control?:"curve"|"firmware"|null (optional, default null)}
Profile        {name, description, power_cap_w|null, voltage_offset_mv|null,
                clock_offset_mhz|null, fan:{mode, pwm_pct|null, curve|null}|null,
                created:str, source:"user"|"builtin"|"binner"}
AutoSwitchRule {process:str, profile:str, enabled:bool}
DaemonStatus   {uptime_s, connections:int, driver, gpus:[id], watchdog:{armed,
                last_event|null}, applied:{gpu:GpuState},
                driver_capability?:{supported:bool, reason:str|null}}
```

`hello` defaults an omitted protocol to the daemon's current major version
for older clients. Clients must reject an incompatible major version before
using other methods. Capability versions are additive; a missing name means
unsupported. On Windows, `GpuInfo.capabilities` gives operation-specific ADLX
support and reasons. An empty GPU list can still carry an ADLX binding reason
through `daemon_status.driver_capability`. Missing optional fields on older
daemons mean unknown, not supported.

`daemon_status.eviction_guard` is additive, read-only guard evidence. Its
per-GPU entry separates the last measurement provenance (`vram_reason` and
coverage) from the latest guard outcome (`reason`); `ready` is true only
after the synchronous initial evaluation. Clients must treat missing fields
or `ready: false` as unverified, never as a safe idle result.

### `GpuState.verified_at`: when the tunables were read back

`verified_at` is when the daemon last read the tunables in that same
`GpuState` (`power_cap_w`, `voltage_offset_mv`, `clock_offset_mhz`, the fan
state) back **from the device**. Format: ISO 8601 local time, seconds
resolution, produced by `shared.protocol.verification_stamp()`. It is written
by the driver that did the read, never by a view: a view that minted its own
"now" would report when it rendered rather than when the device was read.
`null` means the daemon has not read those values back, and a client must
render them as unverified rather than as current. The field exists so a client
can tell a fresh read-back from a stale one, which is otherwise undeliverable
(UI redesign spec sec 4.1).

What a client may rely on:

* Only a device read mints a stamp. `linux_sysfs` stamps after reading
  hwmon/`pp_od_clk_voltage`; `mock_driver` reads its own model, so it stamps
  the wall clock at that instant.
* On a **runtime-suspended** card `get_state()` reads nothing, so it reports
  the handle's previous stamp (`last_verified_at`) rather than minting a fresh
  one, and `null` until the first awake read. A suspended card therefore
  renders as asleep-with-its-age, stale, or "no read-back yet", never as
  freshly verified.
* The stamp covers the whole payload: it is the moment the payload was last
  read whole. Where a tunable node is absent, or the OD block does not report a
  field, that value falls back to the in-memory cache and the payload carries
  the last complete read's stamp instead of a newly minted one (which may be
  `null`).
* Additive and optional in both directions: a payload with the key removed
  parses with `verified_at = null`, and a client that predates the field
  ignores the extra key.

Client-side rendering: every stamp is shown in local time. A stamp that carries
an offset (a `Profile.created`, for instance) is converted to local rather than
rendered verbatim, so two timestamps on one page never name the same moment on
two different clocks.

### `TelemetrySample.read_deferred_reason`: why a reading is being held

A `telemetry` notification whose `stale_s > 0` repeats the daemon's last real
reading rather than taking a new one, to hold the subscriber's notification
cadence while it backs its sensor reads off (docs/SAFETY.md S2). That back-off
has more than one reason, and they mean different things to a viewer:

* the card is idle: the daemon reads sensors at most every
  `IDLE_SENSOR_INTERVAL_S` (9 s) so the reads do not re-arm the card's
  autosuspend, and the notification rate keeps the HUD live;
* the OD fan table is released and the card is cool: the fan is the firmware's
  and only a sleeping card stops it, so the daemon reads sensors at most every
  `QUIET_SENSOR_INTERVAL_S` (30 s) and holds the last reading in between. While
  this is in force the daemon polls only the PM files, so a card that has since
  suspended is reported immediately as `awake: false` with nulls — the same
  shape a suspended card always has — rather than as a stale fan RPM.

`read_deferred_reason` is the daemon's own sentence for the case in force, on
the sample it applies to, so a view can say *why* a number is old instead of
leaving a held number looking current. `null` means the daemon said nothing
(a fresh read, or a client from before the field existed) and a view must
render nothing rather than inventing a reason. Additive and optional: a
payload with the key removed parses with `null`.

### `TelemetrySample.fan_control`: who is driving the fan

The configured fan mode (`FanState.mode` on `GpuState`) is what the user asked
for, not what the card is doing. On a card configured for `"curve"` the daemon
may be holding the fan table with the firmware instead - below the engage
threshold (`FAN_ENGAGE_C`, 35 C), or after a release - and the firmware's own
automatic mode is then what sets the fan speed. `fan_control` is the live half
of that answer, from the daemon's fan controller:

* `"curve"`: the configured curve is committed to the OD fan table and its
  points are driving the fan;
* `"firmware"`: the table is with the firmware (nothing has been committed this
  run, or it was released below the threshold), so the firmware owns the fan;
* `null`: this run's controller has not asserted a side for this GPU (it has
  not decided yet, or watched an apply). A view must render that as unknown:
  the belief before the first decision comes from the state file, where a
  table left committed by a previous run is indistinguishable from a released
  one.

The field rides every sample (fresh and held alike), not only the ones that
carry a `read_deferred_reason`. Additive and optional: a payload with the key
removed, or with a value this client does not know, parses with `null` - an
unknown value is treated as "the daemon said nothing" rather than as a reason
to drop the reading.

It is the field that lets a view tell *a stopped fan* from *a fan nobody
looked at*: this card's fan is stopped whenever the card is runtime-suspended
(`awake: false`) and the table is with the firmware, and the pair of facts
states that, where the nulls alone would only say that nothing was read.

## Errors (JSON-RPC `error.code`)

| Code | Name | When |
|---|---|---|
| -32601 | MethodNotFound | |
| -32602 | InvalidParams | shape/type wrong |
| 1001 | GpuNotFound | |
| 1002 | OutOfRange | value outside `Limits` or `safety.py` hard limits (data: `{field, value, min, max}`) |
| 1003 | Unsupported | driver lacks the capability |
| 1004 | DriverError | sysfs/ADLX failure (data: `{detail}`); state restored |
| 1005 | GpuAsleep | the GPU is runtime-suspended, so its hwmon/OD attributes cannot be read or written (they fail with EBUSY while it is down). `wake: true` resumes it first (see above) and the mutation proceeds; without it, or when the resume itself fails, the message names the state that was read, the resume attempt and its outcome, and the remedy left to a client that opens the card |
| 1006 | Locked | watchdog holds the GPU in emergency state |
| 1007 | Unauthorized | `shutdown` from another user |
| 1008 | IncompatibleProtocol | client and daemon protocol major versions differ |

A GUI connection failure is not a protocol error: the client shows an
actionable banner (launch daemon / use `--mock`).
