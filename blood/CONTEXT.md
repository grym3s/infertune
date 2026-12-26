# blood/ — InferTune Blood `v0.0.23` Workspace

- **Toolchain:** Blood `v0.0.23` (`blood --version`), backed by `/home/brian/.local/bin/clang` (ROCm 10.1 Clang 24).
- **Packages & Capability Boundaries:**
  - `pkgs/infertune_core` (`caps: []`) — pure domain types, safety validators, `gpu_metrics` parser, transactional `tx`, `watchdog` state machine, `optimize` sweep, JSON-RPC v1.0 protocol codecs, and `pkg/verify` model checks.
  - `pkgs/infertune_amdgpu` (`caps: [.Fs, .Clock]`) — PM-safe Linux sysfs discovery/hwmon/OD/telemetry, `/proc/<pid>/fdinfo` VRAM aggregator, `--mock` emulator, and gated fake-sysfs/writer backend. Never opens `/dev/dri/*`.
  - `pkgs/infertuned` (`caps: [.Fs, .Net, .Process, .Env, .Clock, .Scheduler, .Stdio]`) — JSON-RPC 2.0 UNIX-socket daemon (`infertuned-blood`, protocol `v1.0`, wire-compatible with PySide6 `client/` and `rust/tools/verify_daemon.py`).
  - `pkgs/infertune_cli` (`caps: [.Fs, .Net, .Env, .Stdio, .Clock]`) — read-only sysfs CLI (`devices`, `capabilities`, `telemetry`) + UNIX-socket IPC client (`infertune-cli-blood`).
  - `pkgs/infertune_tui` (`caps: [.Fs, .Net, .Env, .Stdio, .Tty, .Clock]`, `ffi: Ffi {}`) — retained-frame TUI over `pkg/tui` (`infertune-tui-blood`).
- **Safety:** `lactd.service` is active on this host. Keep live `/sys` strictly read-only; run all mutations against `--mock` or `/tmp` fake-sysfs only.
- **Commands:**
  ```sh
  cd /home/brian/Projects/infertune/blood
  blood test --all-reaching
  blood check
  blood lint
  blood build infertuned.main -o target/infertuned-blood
  blood build infertune_cli.main -o target/infertune-cli-blood
  blood build infertune_tui.main -o target/infertune-tui-blood
  ```
