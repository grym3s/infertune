---
type: object
cluster: runtime
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: daemon/drivers/base.py
---

# Hardware driver boundary

`BaseDriver` is the daemon-facing GPU contract implemented by Linux sysfs,
Windows ADLX, and the dynamic mock driver.

## Why this shape

Platform I/O and test simulation vary, while `tunerd` needs one policy-facing
surface for discovery, telemetry, mutations, PM holds, and VRAM measurement.

## Shape

- Driver selection chooses mock when requested, otherwise Windows ADLX or
  Linux sysfs; the daemon is the caller that can write through it.
- Linux checks PM state before telemetry; a suspended device returns unknown
  sensor fields rather than reading wake-causing attributes.
- Mock is an in-memory dynamic model, useful for end-to-end behavior but not
  hardware proof; Windows ADLX is a separate adapter, not Linux sysfs.
- This boundary does not include external `r9700-tunerd`; its concurrent
  ownership is rejected before driver selection.

Citations: `daemon/drivers/base.py:1`, `daemon/drivers/__init__.py:19`, `daemon/drivers/linux_sysfs.py:1580`, `daemon/drivers/linux_sysfs.py:1595`, `daemon/drivers/mock_driver.py:1`, `daemon/drivers/win_adlx.py:1`, `daemon/tunerd.py:149`

## Connected to

- **owns:** platform-specific reads/writes behind `BaseDriver`.
- **owned-by:** [daemon control plane](daemon-control-plane.md).
- **joins:** [runtime PM and eviction guard](runtime-pm-and-eviction-guard.md) through awake/hold/measurement methods.
- **looks-like-but-is-not:** fake sysfs and mock drivers are test evidence;
  neither proves a real Linux card, real ADLX, or an installed service.

## If you change this

- **Hits:** discovery, telemetry, limits, mutations, PM safety, and driver
  selection tests.
- **Does not hit:** IPC schema, Qt layout, or external `r9700-tunerd` code.

## Surfaces

| Surface | Role |
|---|---|
| Linux sysfs driver | reads/writes Linux AMDGPU sysfs via daemon |
| Windows ADLX driver | reads/writes Windows adapter API via daemon |
| mock driver | simulated read/write model only |
| fake sysfs tests | synthetic filesystem proof only |

## See

- Source: `daemon/drivers/base.py`
- Source: `daemon/drivers/linux_sysfs.py`
- Source: `daemon/drivers/win_adlx.py`
- Source: `daemon/drivers/mock_driver.py`
- Evidence: `tests/test_linux_driver.py:246` verifies PM-safe reads against fake sysfs, not physical hardware.
