# Task: reconcile infertune-rs (yesterday's tree) into radeontune/rust/ (the pushed tree)

Two Rust trees exist. Merge them into ONE.

- OLD (read-only source — do NOT modify it): /home/grymes/Projects/AI Projects/Infertune/infertune-rs
  Currently green: cargo build --release ok, 18 tests ok, verify.sh 11/11 against live hardware.
  Contents: infertune-core/src/{tx.rs,optimize.rs,watchdog.rs,gpu_metrics.rs}, infertune-daemon/ (daemon with INFERUNTD_SUDO_CMD cap backend), infertune-tui/, packaging/{infertuned.service,r9700-cap-writer.sh}, verify.sh, GROUND-TRUTH.md.
- NEW (canonical, work here): /run/media/grymes/T9/AI Folders/AI Project Folders/Infertune/radeontune/rust
  Workspace crates/: infertune-core (device/caps/telemetry types), infertune-amdgpu (read-only sysfs discovery), infertune-cli (devices/capabilities/telemetry), infertuned (protocol v1.0 JSONL unix-socket daemon — GUI-verified against it; tools/verify_daemon.py passes 13/13).

## Work items
1. infertune-core (NEW): add modules tx.rs, optimize.rs, watchdog.rs, gpu_metrics.rs ported from OLD (keep their unit tests). Resolve any name clashes by keeping NEW's existing types as-is; ported modules stay self-contained.
2. infertuned (NEW): add an OPTIONAL power-cap write path WITHOUT changing any existing handler behaviour:
   - If env INFERUNTD_CAP_WRITER is set (a command; value in microwatts arrives on stdin — same contract as OLD SudoTeeCap), set_power_cap runs the ported tx transaction (snapshot -> validate against power1_cap_min/max -> write via command -> readback -> on mismatch/failure restore snapshot and return error) and answers with a result object {gpu, applied_power_w, previous_power_w, readback_power_w, rolled_back: bool}.
   - Env unset -> 1003 Unsupported exactly as today. Never write /sys directly.
   - After a successful apply, get_state's verified_at becomes an ISO-8601 local string; otherwise stays null.
   - The write path may apply ONLY to the R9700 (0000:c7:00.0 / power1_cap-capable cards as derived by existing supports logic); iGPU stays 1003 regardless.
3. Port the TUI as new crate crates/infertune-tui. Check OLD's Cargo.toml deps first and mirror exactly; adapt to NEW core types.
4. Copy packaging files -> rust/packaging/ (fix ExecStart paths to %PREFIX placeholders and note it), verify.sh -> rust/tools/verify_phase1.sh (adjust CLI arg handling only), GROUND-TRUTH.md -> rust/GROUND-TRUTH.md.
5. Everything must build and test in the NEW workspace.

## Constraints
- No direct /sys writes anywhere, ever. The only mutation route is the injected writer command.
- No systemctl, no touching r9700-tunerd.service or its CLI.
- Do not commit. No network beyond cargo crates you actually mirror from OLD.
- Existing verify_daemon.py 13/13 (writer unset) MUST keep passing.

## Acceptance — run all, print trimmed evidence
1. cd rust && cargo build --release && cargo test -> exit 0.
2. bash tools/verify_phase1.sh ./target/release/infertune-cli -> all PASS (adapt greps to the NEW CLI output format if needed; hardware expectations unchanged).
3. Writer-off regression: start ./target/release/infertuned --socket /tmp/rt-rust2.sock, run python3 tools/verify_daemon.py /tmp/rt-rust2.sock -> 13/13 PASS. Kill it.
4. Writer-on proof with FAKES only (no real hardware): in /tmp make fake hwmon dir (power1_cap=300000000, power1_cap_min=210000000, power1_cap_max=330000000) + fake writer script that rewrites the file and can be told to corrupt readback. Drive set_power_cap over the daemon socket with env overrides for the fake dir: assert applied+readback ok; then corrupt-readback case asserts rolled_back:true and an error; then out-of-range 400 asserts refusal without invoking the writer.
5. cargo clippy --release (if available) no new errors.

Report: files changed, evidence 1-5, list anything from OLD you intentionally did NOT port and why.
