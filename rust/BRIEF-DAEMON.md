# Task: infertuned — read-only Rust daemon speaking the existing protocol v1.0

You are extending the existing workspace at /run/media/grymes/T9/AI Folders/AI Project Folders/Infertune/radeontune/rust (crates/infertune-core, infertune-amdgpu, infertune-cli — already green, commit 3f61bb5). Work ONLY inside rust/. Do not touch any file outside rust/. Do not commit.

## Goal
New crate `rust/crates/infertuned` producing binary `infertuned`:
`infertuned --socket <path> [--interval-secs N]` — a Unix-socket JSON-RPC server that the EXISTING PySide6 GUI (client/app.py --socket <path>) and `radeontune-cli --socket <path>` can connect to, served entirely by the Rust core (no Python). Read-only: telemetry + enumeration. All mutation methods answer the canonical Unsupported error.

## Protocol facts (from ../shared/protocol.py + shared/jsonline_transport.py — read them; they are the spec)
- Transport: Unix socket, newline-delimited JSON, one object per line.
- Requests: {"jsonrpc":"2.0","id":...,"method":...,"params":{...}}; responses {"jsonrpc":"2.0","id":...,"result":...} or {"...","error":{"code":...,"message":...}}. Notifications: no id.
- Implement for real: `hello`, `list_gpus`, `get_telemetry`, `subscribe`, `unsubscribe`, `daemon_status`.
- hello: read HelloResult fields in shared/protocol.py (protocol:"1.0", version, name, capabilities dict etc. — mirror what the Python daemon's hello returns; grep daemon/ipc_server.py for the hello handler and match its result shape field-for-field).
- list_gpus: return {"gpus":[...]} using protocol GpuInfo shape EXACTLY: id (PCI addr like "0000:c7:00.0"), name, vendor_id "0x1002", device_id hex string, subsystem "VVVV:DDDD" string or null, bus (same as id), driver "amdgpu", vram_mb int (from mem_info_vram_total/1024), supports {power_cap,voltage_offset,clock_offset,fan_control,runtime_pm — derive: card1 od present → voltage_offset true? Use exactly: power_cap=pp/POWER_PATH readable range exists, voltage_offset = device exposes OD voltage table (grep linux_sysfs.py _build_live_limits for how Python decides; when unsure derive from files present and document), fan_control = fan curve or fan auto file present, runtime_pm = device power/runtime_status file present AND is_runtime_device}, capabilities {} (empty dict acceptable).
  Ground truth on this box: c7:00.0 R9700 power_cap=True voltage_offset=True clock_offset=False fan_control=True runtime_pm=False, vram_mb 32624; c9:00.0 8060S all-False supports, vram_mb 98304, name "AMD GPU 0x1586".
- get_telemetry params {"gpu": "<id>"}: match the Python get_telemetry result shape (grep daemon/ipc_server.py handler + protocol Telemetry dataclass — read the exact field names!). Read-only sysfs via infertune-amdgpu. GPU asleep → error 1005 GpuAsleep per protocol (check how Python decides asleep).
- subscribe/unsubscribe: track subscribed client ids; daemon pushes NOTIFY_TELEMETRY notifications ("method":"telemetry","params":{...}) every --interval-secs (default 1) to all subscribers, with the same params shape the Python daemon sends (grep for how it builds telemetry notifications). Unknown/bad gpu → 1001.
- daemon_status: mirror Python handler shape (grep it).
- ALL other REQUEST_METHODS (set_power_cap, set_voltage_offset, set_clock_offset, set_fan_mode, set_fan_curve, apply_profile, reset_defaults, list_profiles, save_profile, delete_profile, set_auto_switch, shutdown, mock_load, get_limits, get_state, plus anything else): respond error {"code":1003,"message":"Unsupported: read-only Rust core (Phase 1)"}. Unknown method → -32601.
- Multiple concurrent clients; clean up on disconnect; socket chmod 0600; remove stale socket file on startup only if nothing is listening there.
- Stdlib-only is NO LONGER required for networking if you want, but prefer std (UnixListener + threads is fine; no async runtime needed). NO new heavy deps; if you need a JSON crate, `serde_json` alone is acceptable (network is available) — but zero-dep hand-rolled JSON is acceptable too. Do not add clap.

## Constraints
- NEVER write to /sys, never open /dev/dri/*. Reads only (same hard rule as the CLI crate — reuse infertune-amdgpu).
- Do not disturb /run/tunerd/tunerd.sock — bind ONLY to the path given by --socket.
- Rust 1.98, workspace edition matching existing crates. Add to rust/Cargo.toml members.
- Keep core/amdgpu/cli crates compiling; extend core with plain structs for protocol responses if needed (serde optional).

## Acceptance (run all; print trimmed evidence)
1. cargo build --release && cargo test → exit 0 (existing 7 tests + new ones; unit-test JSON framing parse + one handler-shape test with fake inputs).
2. Start: ./target/release/infertuned --socket /tmp/rt-rust.sock &
   Then `radeontune-cli --socket /tmp/rt-rust.sock status` (or `gpus` — pick 2 read commands from client/cli.py) → exit 0 with plausible output.
3. Python smoke: python3 one-liner using sys.path repo root:
   `python3 -c "import sys; sys.path.insert(0,'.'); from client.ipc_client import ...` — simplest: run the repo's existing protocol decode over a raw socket: connect, send hello, assert result.protocol=='1.0'; send list_gpus, assert two gpus with ids 0000:c7:00.0 and 0000:c9:00.0; send get_telemetry for c7:00.0, assert fields match shared/protocol.py Telemetry required keys; subscribe, read 2 telemetry notifications within 5s.
4. set_power_cap via raw socket → error code 1003. Unknown method → -32601.
5. Kill the daemon; socket file removed or harmless.

Report: files added, acceptance outputs, and any protocol field you had to guess (list them explicitly — do not silently invent).
