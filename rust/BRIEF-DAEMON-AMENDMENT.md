# Amendment to BRIEF-DAEMON.md

Implement `get_state` for REAL (not a 1003 error) — the GUI calls it right
after subscribing and the dashboard stays empty without it. Response shape =
protocol GpuState (see ../shared/protocol.py class GpuState):
{"gpu": id, "power_cap_w": <W from power1_cap/1e6 if readable else null>,
 "voltage_offset_mv": null, "clock_offset_mhz": null,
 "fan": {"mode":"auto","pwm_pct":null,"curve":null},
 "profile": null,
 "runtime_pm": {"status": "active|suspended|unknown", "control": null},
 "stock": true, "ts": <epoch seconds>, "verified_at": null}
