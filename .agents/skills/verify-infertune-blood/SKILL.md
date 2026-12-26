---
name: verify-infertune-blood
description: Project-local safety and verification skill for the Blood rewrite of RadeonTune / InferTune (/home/brian/Projects/infertune/blood). Use on every InferTune Blood build, edit, review, or verification task.
---

# Verify InferTune (Blood `v0.0.23` Lane)

Repo: `/home/brian/Projects/infertune` (branch `blood-rewrite`, workspace `/home/brian/Projects/infertune/blood`).

## 1. Hard Safety Rules (NEVER Violate)

1. **`lactd.service` is active on this host:** NEVER write to real `/sys/*`, NEVER run `sudo`, NEVER touch `lactd.service` or `r9700-tunerd.service`, and NEVER open `/dev/dri/*`.
2. **Read-only live sysfs only:** Live host runs must only read `/sys/bus/pci/devices`, `/sys/class/drm/card*/device`, `hwmon*`, and `/proc/<pid>/fdinfo/*`.
3. **Mutations are fake-sysfs or `--mock` only:** Test `set_power_cap`, `set_voltage_offset`, `set_clock_offset`, `set_fan_mode`, `set_fan_curve`, and rollback ONLY against `--mock` or synthetic `/tmp` sysfs trees (`--sysfs-root /tmp/...`).
4. **Missing telemetry is `null` (`Option.None`), never `0`.**
5. **Card ordering is dynamic across reboots:** Never hardcode `card0` vs `card1` for R9700 vs 8060S. Match by PCI BDF (`0000:c7:00.0` / device `0x7551` = R9700 dGPU; `0000:c9:00.0` / device `0x1586` = 8060S iGPU) and filter PCI vendor `0x1002` + class `0x03*` (exclude bridges `0x060400` and audio `0x040300`).
6. **Capability discipline:**
   - `infertune_core` MUST keep `caps: []` (zero direct host IO).
   - `infertune_amdgpu` MUST keep `caps: [.Fs, .Clock]`.
   - `infertuned` binds ONLY to `--socket <path>` (mode `0600` in dev/test; never touch `/run/tunerd/tunerd.sock`).

## 2. Authoritative Specs Inside This Repo

Always verify field names, error codes, and bounds directly against code/docs:
- Wire protocol v1.0: `docs/PROTOCOL.md`, `shared/protocol.py`, `rust/tools/verify_daemon.py`
- Safety bounds & PM rules: `docs/SAFETY.md`, `shared/safety.py`
- Rust reference core & daemon: `rust/crates/infertune-core/src/`, `rust/crates/infertune-amdgpu/src/`, `rust/crates/infertuned/src/`
- Hardware ground truth: `rust/GROUND-TRUTH.md` (remember `card0`/`card1` may swap across boots)

## 3. Verification Ladder (Run Every Gate for Your Component)

### Gate A — Blood Compiler, Unit, Property, and Model Checks
```sh
cd /home/brian/Projects/infertune/blood
blood test --all-reaching
blood check
blood lint
```

### Gate B — Native Builds
```sh
cd /home/brian/Projects/infertune/blood
blood build infertuned.main -o target/infertuned-blood
blood build infertune_cli.main -o target/infertune-cli-blood
blood build infertune_tui.main -o target/infertune-tui-blood
```

### Gate C — Read-Only Live Hardware Parity + Zero `/dev/dri` Proof
```sh
cd /home/brian/Projects/infertune
blood/target/infertune-cli-blood devices
blood/tools/verify_phase1_blood.sh blood/target/infertune-cli-blood
strace -f -e trace=openat blood/target/infertune-cli-blood devices 2>&1 \
  | grep -E '/dev/dri|O_WRONLY|O_RDWR' && exit 1 || echo "PASS: read-only, no /dev/dri"
```

### Gate D — Protocol v1.0 & Fake-Sysfs Mutation/Rollback Proof
```sh
cd /home/brian/Projects/infertune
blood/target/infertuned-blood --socket /tmp/rt-blood-ro.sock &
PID=$!
sleep 0.5
python3 rust/tools/verify_daemon.py /tmp/rt-blood-ro.sock
kill -TERM "$PID" && wait "$PID"
test ! -e /tmp/rt-blood-ro.sock
python3 blood/tools/verify_fake_sysfs_tx.py blood/target/infertuned-blood
```

### Gate E — Stability Verification Gate (Required Before Declaring Daemon Stable)
```sh
cd /home/brian/Projects/infertune
python3 blood/tools/verify_soak.py blood/target/infertuned-blood
```
Must confirm across 5 repeated post-warmup waves with concurrent clients + mid-request disconnects + oversized/bad frames:
- `VmRSS` drift <= 5% post-warmup
- `/proc/<pid>/fd` returns to baseline (zero FD leaks)
- `/proc/<pid>/task` thread count flat
- Zero crashes, zero traps, zero error lines in daemon stderr, clean socket unlink on `SIGTERM`.
