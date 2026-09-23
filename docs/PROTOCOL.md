# tunerD ⇄ RadeonTune protocol (frozen for the 2026-09-05 build)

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
| `hello` | `{client: str, version: str}` | `DaemonInfo` |
| `list_gpus` | `{}` | `[GpuInfo]` |
| `get_limits` | `{gpu: str}` | `Limits` |
| `get_state` | `{gpu: str}` | `GpuState` |
| `get_telemetry` | `{gpu: str}` | `TelemetrySample` |
| `subscribe` | `{gpu: str, hz: float}` (0.5–2.0) | `{subscribed: true}` then `telemetry` notifications (adaptive cadence: sensor reads slow to at most 1 per 9 s below 5 % busy, docs/SAFETY.md S2/S4, `stale_s` marks a repeated sample) |
| `unsubscribe` | `{gpu: str}` | `{subscribed: false}` |
| `set_power_cap` | `{gpu, watts: float}` | `GpuState` |
| `set_voltage_offset` | `{gpu, mv: int}` | `GpuState` |
| `set_clock_offset` | `{gpu, mhz: int}` | `GpuState` |
| `set_fan_mode` | `{gpu, mode: "auto"\|"manual"\|"curve", pwm_pct?: int}` | `GpuState` |
| `set_fan_curve` | `{gpu, points: [[temp_c, pwm_pct], ...]}` | `GpuState` |
| `apply_profile` | `{gpu, profile: Profile}` | `GpuState` |
| `reset_defaults` | `{gpu}` | `GpuState` |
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

## Notifications (daemon → client, no `id`)

| Method | Params |
|---|---|
| `telemetry` | `TelemetrySample` |
| `state_changed` | `GpuState` (after any mutation, including watchdog actions) |
| `watchdog` | `{gpu, event: "thermal_emergency"\|"driver_reset"\|"recovered"\|"woke", detail: str}`; the `woke` event (the card returned from runtime suspend) also carries `reapplied: bool` (did the daemon re-apply the last known state) |
| `daemon_log` | `{level, message}` |

## Data models (all fields present; unknown = `null`)

```
DaemonInfo     {name:"tunerd", version, platform:"linux"|"windows", mock:bool, pid:int,
                socket:str, driver:str}
GpuInfo        {id:str, name:str, vendor_id:str, device_id:str, subsystem:str|null,
                bus:str|null, driver:str, vram_mb:int|null, supports:{power_cap,
                voltage_offset, clock_offset, fan_control, runtime_pm}: bool}
Limits         {gpu, power_cap_w:{min,max,default}, voltage_offset_mv:{min,max},
                clock_offset_mhz:{min,max}|null, fan_pwm_pct:{min,max}, temp_c:{max_safe,
                emergency}, source?:"live"|"cached"|"unknown" (optional, default "live")}
GpuState       {gpu, power_cap_w|null, voltage_offset_mv|null, clock_offset_mhz|null,
                fan:{mode, pwm_pct|null, curve:[[t,p],...]|null}, profile:str|null,
                runtime_pm:{status:"active"|"suspended"|"unknown", control:str|null},
                stock:bool, ts:float}
TelemetrySample{gpu, ts:float, awake:bool, temp_c:{junction,edge,memory}|nulls,
                power_w, fan_rpm, fan_pwm_pct, clock_mhz:{gfx,mem}, busy_pct,
                vram_used_mb, voltage_mv, stale_s?:float (optional, default 0.0)}
Profile        {name, description, power_cap_w|null, voltage_offset_mv|null,
                clock_offset_mhz|null, fan:{mode, pwm_pct|null, curve|null}|null,
                created:str, source:"user"|"builtin"|"binner"}
AutoSwitchRule {process:str, profile:str, enabled:bool}
DaemonStatus   {uptime_s, connections:int, driver, gpus:[id], watchdog:{armed,
                last_event|null}, applied:{gpu:GpuState},
                eviction_guard:{enabled:bool, margin:float,
                                gpus:{gpu:{holding:bool, vram_used_bytes|null,
                                           gtt_total_bytes|null, evaluated:bool}}}}
```

`daemon_status.eviction_guard` is the VRAM eviction guard's read-only state
(docs/SAFETY.md S7), purely additive to `DaemonStatus`. `holding` is whether
the guard currently pins that GPU awake via `power/control=on`; `evaluated` is
`false` for a GPU the guard has not looked at yet, so "never ran" is never
reported as a fabricated measurement; `vram_used_bytes`/`gtt_total_bytes` are
the last values the guard saw while the card was awake (null until then, and
null rather than 0 whenever the PM-safe fdinfo measurement cannot be taken).
It reports state only: it never reads hardware and never changes enforcement.

## Errors (JSON-RPC `error.code`)

| Code | Name | When |
|---|---|---|
| -32601 | MethodNotFound | |
| -32602 | InvalidParams | shape/type wrong |
| 1001 | GpuNotFound | |
| 1002 | OutOfRange | value outside `Limits` or `safety.py` hard limits (data: `{field, value, min, max}`) |
| 1003 | Unsupported | driver lacks the capability |
| 1004 | DriverError | sysfs/ADLX failure (data: `{detail}`); state restored |
| 1005 | GpuAsleep | the GPU is runtime-suspended and the operation would wake it; the client must offer "wake and apply" |
| 1006 | Locked | watchdog holds the GPU in emergency state |
| 1007 | Unauthorized | `shutdown` from another user |

A GUI connection failure is not a protocol error: the client shows an
actionable banner (launch daemon / use `--mock`).
