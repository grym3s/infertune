# Linux Release Acceptance and Reinstall Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prove RadeonTune 1.0 from a clean checkout through automated, packaging, accessibility, installed-runtime, and physical R9700 evidence, then perform a fresh final installation and verify it is the only RadeonTune installation surface.

**Architecture:** An acceptance runner creates one uniquely named, exclusively leased run root, writes append-only receipts for each evidence class, and refuses to advance when prerequisites are absent. Packaging lifecycle is first exercised in an isolated root. Physical GPU work begins only inside an explicit maintenance wrapper after identifying and safely draining the external owner; the wrapper restores that owner on every failure, cancellation, and ordinary matrix completion. Final install/uninstall/reinstall uses the exact verified artifact.

**Tech Stack:** Python acceptance runner, pytest, PyInstaller artifacts, systemd, Linux sysfs/procfs, RadeonTune CLI/IPC

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- RadeonTune stays uninstalled until automated, package, and pre-install acceptance pass.
- `r9700-tunerd` is external; it is never deleted, reconfigured, or mistaken for RadeonTune.
- Physical mutations occur only after explicit maintenance-window approval and are restored after each case.
- Before maintenance, prepare a root-owned, non-writable clean source clone, Python 3.12 environment, and byte-verified artifact copy under `/var/lib/radeontune-acceptance/${RUN_ID}/`. The maintenance wrapper refuses the mutable T9 checkout and any user-writable interpreter or runner path.
- Every result records command, time, version/commit, exit status, evidence class, and artifact hash.
- A failed requirement blocks release; skipped evidence is not a pass.

## Review Focus

- A clean-checkout test must not import source or dependencies from the developer checkout.
- Isolated packaging tests must exercise service ordering and rollback, not only file copying.
- The external GPU owner must be proven stopped before RadeonTune opens a driver.
- TERM, KILL, crash, and aborted-campaign exits need independent fan/profile restoration evidence.
- Final health must prove the intended version, desktop launch, socket permissions, and absence of older RadeonTune paths/services.

---

### Task 1: Build the append-only acceptance ledger

**Files:**
- Create: `tools/live_acceptance.py`
- Create: `tools/physical_linux_matrix.py`
- Create: `tools/final_host_lifecycle.py`
- Create: `shared/acceptance.py`
- Create: `tests/test_acceptance_ledger.py`
- Create: `tests/test_live_acceptance.py`
- Modify: `docs/ACCEPTANCE-RADEONTUNE.md`

**Interfaces:**
- Consumes: command results, runtime snapshots, artifacts, operator decisions.
- Produces: `AcceptanceLedger`, `EvidenceReceipt`, hash-linked JSONL records, Markdown summary, CLI commands `begin`, `current`, `end`, `preflight`, `maintenance`, `record-command`, `record-observation`, `verify-gates`, plus bounded physical-matrix and final-host-lifecycle child runners. `begin` creates `build/acceptance/${RUN_ID}`, acquires an exclusive run lease, and records the exact path; every other command requires `--run-root PATH`. `current` prints the one leased path and fails when none or more than one lease is active.

- [x] **Step 1: Write append-only and gate tests**

```python
def test_receipts_are_hash_linked_and_tamper_evident(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    ledger.append(receipt("unit", passed=True))
    ledger.append(receipt("package", passed=True))
    assert ledger.verify_chain()
    tamper_line(tmp_path / "acceptance.jsonl", line=1)
    assert ledger.verify_chain() is False


def test_verify_gates_rejects_skipped_physical_evidence(tmp_path):
    ledger = complete_automated_ledger(tmp_path)
    ledger.append(receipt("physical-linux", passed=None, reason="not run"))
    result = ledger.verify(RELEASE_GATES)
    assert result.passed is False
    assert "physical-linux" in result.missing


def test_only_one_acceptance_run_can_hold_the_lease(tmp_path):
    first = AcceptanceRun.begin(tmp_path, run_id="run-a")
    with pytest.raises(AcceptanceRunActive):
        AcceptanceRun.begin(tmp_path, run_id="run-b")
    first.end()


def test_maintenance_restores_external_owner_when_child_fails(wrapper, owner):
    result = wrapper.run(owner, child=lambda: 7)
    assert result.exit_code == 7
    assert owner.events == ["stop", "prove-stopped", "start", "health"]


def test_physical_runner_refuses_mutation_without_exclusive_owner(matrix):
    matrix.preflight.competing_owner = "r9700-tunerd"
    with pytest.raises(UnsafeOwnership):
        matrix.run_mutation_cases()
```

- [x] **Step 2: Implement typed receipts**

```python
@dataclass(frozen=True)
class EvidenceReceipt:
    id: str
    gate: str
    evidence_class: int
    started_at: str
    finished_at: str
    command: tuple[str, ...]
    exit_code: int | None
    passed: bool | None
    observations: Mapping[str, object]
    artifacts: Mapping[str, str]
    previous_hash: str | None
```

Hash the canonical JSON of each record including `previous_hash`. Never edit prior lines; corrective reruns append superseding receipts linked by ID.

- [x] **Step 3: Encode every Linux 1.0 gate**

`RELEASE_GATES` names canonical integration/ICM, clean full suite, end-to-end AI features, telemetry honesty, package lifecycle, artifacts/provenance, accessibility scales, physical R9700 matrix, uninstall, final install/health, and old-surface absence. Start a run once with `RUN_ROOT="$(.venv/bin/python tools/live_acceptance.py begin --out-root build/acceptance)"`; later tasks recover it with `RUN_ROOT="$(.venv/bin/python tools/live_acceptance.py current --out-root build/acceptance)"` and pass `--run-root "$RUN_ROOT"` to every subcommand.

`maintenance` validates that the recorded stop/start/health commands still identify the same external owner, stops it, proves exclusive ownership, runs exactly one child command, and restores/health-checks the external owner in `finally`. Only the final host lifecycle may pass `--retain-external-stopped-on-success`, and only after the `Ship to production?` approval; failure and cancellation still restore the owner. `physical_linux_matrix.py` refuses mutation unless its parent wrapper supplies a signed exclusive-window receipt. `final_host_lifecycle.py` verifies the release artifact hash before each install/uninstall action and writes a receipt after each host state transition.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_acceptance_ledger.py tests/test_live_acceptance.py
git add tools/live_acceptance.py tools/physical_linux_matrix.py tools/final_host_lifecycle.py shared/acceptance.py tests/test_acceptance_ledger.py tests/test_live_acceptance.py docs/ACCEPTANCE-RADEONTUNE.md
git commit -m "test: track release acceptance with tamper-evident receipts"
```

### Task 2: Prove a clean-checkout automated release candidate

**Files:**
- Generate: `build/release/${VERSION}/`
- Generate: `build/acceptance/${RUN_ID}/acceptance.jsonl`
- Generate: `build/acceptance/${RUN_ID}/clean-checkout/`

**Interfaces:**
- Consumes: committed canonical HEAD and plan 6 release builder.
- Produces: clean-source archive hash, isolated venv, full-suite result, UI capture manifest, PyInstaller self-test, release artifacts/provenance receipt.

- [x] **Step 1: Refuse an unclean canonical tree**

Run:

```bash
git status --porcelain=v1 --untracked-files=all
git fsck --no-dangling
```

Expected: empty status and successful integrity check. The UI design draft must already be reconciled and committed by plan 5.

- [x] **Step 2: Build from `git archive`, not the working directory**

```bash
PY312=/home/grymes/.local/share/uv/python/cpython-3.12-linux-x86_64-gnu/bin/python3.12
"$PY312" tools/build_release.py --commit HEAD --out build/release --work-root "$RUN_ROOT/clean-checkout"
"$PY312" tools/verify_release.py build/release/1.0.0
```

Expected: clean archive, hash-locked environment, passing full suite, passing mock frozen self-tests, checksums, SBOM, changelog, and manifest.

- [x] **Step 3: Re-run the scale capture matrix from the clean environment**

```bash
BUILD_DIR="$(find "$RUN_ROOT/clean-checkout" -mindepth 1 -maxdepth 1 -type d -name 'build-*' -print -quit)"
test -n "$BUILD_DIR"
for scale in 1.0 1.5 2.0; do QT_QPA_PLATFORM=offscreen "$BUILD_DIR/venv/bin/python" -m tests.ui_acceptance --scale "$scale" --out "$RUN_ROOT/ui/$scale"; done
```

Expected: all PNG/JSON pairs verify and the human visual-review checklist has no unresolved failures.

- [x] **Step 4: Record receipts and verify pre-install gates**

```bash
"$PY312" tools/live_acceptance.py record-command --run-root "$RUN_ROOT" --gate clean-checkout --evidence-class 5 --artifact-root build/release/1.0.0 -- "$BUILD_DIR/venv/bin/python" -m pytest -q
"$PY312" tools/live_acceptance.py verify-gates --run-root "$RUN_ROOT" --through pre-install
```

Expected: PASS through pre-install; RadeonTune is still absent from the machine.

### Task 3: Exercise the complete package lifecycle in an isolated root

**Files:**
- Generate: `build/acceptance/${RUN_ID}/package-root/`
- Generate: `build/acceptance/${RUN_ID}/package-lifecycle.json`

**Interfaces:**
- Consumes: verified 1.0.0 artifact and a deliberately health-failing candidate built from the same fixture.
- Produces: fresh install, upgrade, failed-upgrade rollback, keep-data uninstall, destructive uninstall, and reinstall receipts without touching host `/opt` or host systemd.

- [x] **Step 1: Create a private service-manager sandbox**

Use the verified `tests.package_sandbox` harness from plan 6. Assert its path guard still rejects every resolved write/remove target outside the selected run root.

- [x] **Step 2: Run the lifecycle matrix**

```bash
.venv/bin/python -m tests.package_sandbox --artifact build/release/1.0.0 --matrix fresh,upgrade,failed-upgrade,keep-data-uninstall,uninstall,reinstall --root "$RUN_ROOT/package-root" --out "$RUN_ROOT/package-lifecycle.json"
```

Expected: every case passes; failed upgrade returns to the prior version and healthy IPC; keep-data retains only documented state; destructive uninstall leaves no owned surface.

- [x] **Step 3: Verify package output and record evidence**

```bash
.venv/bin/python tools/live_acceptance.py record-observation --run-root "$RUN_ROOT" --gate package-lifecycle --evidence-class 6 --json "$RUN_ROOT/package-lifecycle.json"
.venv/bin/python tools/live_acceptance.py verify-gates --run-root "$RUN_ROOT" --through package
```

Expected: PASS. This is installed-environment simulation evidence, not the physical host install.

### Task 4: Open the controlled R9700 maintenance window

**Files:**
- Generate: `build/acceptance/${RUN_ID}/preflight-physical.json`
- Generate: `build/acceptance/${RUN_ID}/external-owner-restore.json`

**Interfaces:**
- Consumes: live process/service/driver ownership inventory and explicit user approval.
- Produces: identified external owner/unit, stopped-state proof, RadeonTune-exclusive window, and a tested external-owner restoration command.

- [ ] **Step 1: Capture read-only ownership and installation preflight**

```bash
/usr/bin/python3 tools/live_acceptance.py preflight --run-root "$RUN_ROOT" --out "$RUN_ROOT/preflight-physical.json"
pgrep -af '^/usr/local/sbin/r9700-tunerd watch$' || true
systemctl status tunerd.service --no-pager || true
test ! -e /opt/radeontune
```

Expected: external owner is identified, RadeonTune unit/tree remain absent, GPU/driver/device IDs are recorded, and no RadeonTune driver handle exists.
After root-private clean staging, rerun this read-only preflight from
`$STAGE/source/tools/live_acceptance.py` with the same output path. The latest
receipt must carry the candidate commit before maintenance approval is used.

- [ ] **Step 2: Resolve the external owner to a reversible service action**

The preflight resolves each external PID through systemd/cgroup metadata and writes `external_owner.unit`, `stop_command`, `start_command`, and `health_command`. If the process is not managed by a known reversible service, stop and request the owner's manual runbook; do not send a signal directly.

- [ ] **Step 3: Present the maintenance summary and ask for approval**

Show the exact owner, stop/start/health actions, estimated window, selected R9700 inference model, GPU mutations, root-private staging, and rollback. The approval JSON must bind the current preflight SHA-256, exact child-command SHA-256, root-private runner/interpreter bytes, artifact manifest, workload specification, and an expiry within one hour. Ask the user to approve this specific maintenance window before executing the stop command. Keep the physical and later ship approvals separate.

- [ ] **Step 4: Stop and prove exclusive ownership after approval**

Do not execute a naked stop command. The approved action is passed to the `maintenance` wrapper used in Task 5. Immediately before stopping the external owner and again after proving it stopped, the wrapper requires the replacement service, processes, and GPU handles to be absent. It rejects a changed owner PID and retains the tested start/health action for cleanup. A competing writer blocks the window.

### Task 5: Run the physical Linux safety and inference matrix

**Files:**
- Generate: `build/acceptance/${RUN_ID}/physical-linux/`
- Generate: `build/acceptance/${RUN_ID}/physical-linux.json`

**Interfaces:**
- Consumes: source-run tunerd/client from the clean release candidate, R9700 hardware, selected live inference workload.
- Produces: ownership, telemetry correlation, mutation/read-back, exit restoration, runtime PM, eviction/headroom, inference, campaign abort/restore, and uninstall-ready receipts. The entire matrix runs as the child of `tools/live_acceptance.py maintenance`; its `finally` path starts and health-checks the recorded external owner after success, failure, signal, or cancellation.

- [ ] **Step 1: Start the candidate from its clean release tree without installing it**

Run the matrix through the cleanup wrapper:

```bash
sudo /usr/bin/python3 "$STAGE/source/tools/live_acceptance.py" maintenance --run-root "$RUN_ROOT" --owner-receipt "$RUN_ROOT/preflight-physical.json" --approval-file "$RUN_ROOT/physical-approval.json" -- "$STAGE/source/.venv/bin/python" "$STAGE/source/tools/physical_linux_matrix.py" --run-root "$RUN_ROOT" --artifact "$STAGE/release/1.0.0" --workload-spec "$STAGE/workload-spec.json"
```

`STAGE` is the root-owned acceptance directory prepared and byte-verified before the window. The child uses a temporary production-equivalent socket/state root and the packaged executables. It confirms hello version/commit, driver `amdgpu` (the Linux sysfs driver name on the wire), exact R9700 PCI identity, capabilities, and exclusive ownership before mutation. The wrapper restores and health-checks the external owner when the child exits, regardless of result.

- [ ] **Step 2: Prove bounded mutation and read-back**

Snapshot Stock state and hardware limits. The runner chooses one power-cap value inside reported bounds and different from current, applies it, reads back through daemon and sysfs, then restores Stock and confirms. Repeat for one supported clock/voltage field; unsupported fields record unsupported and do not fail unrelated cases.

- [ ] **Step 3: Prove fan fallback across clean, TERM, KILL, and crash exits**

For each exit type, apply the validated AI sustained fan policy, confirm fan ownership/read-back, trigger the exit in an isolated daemon instance, and observe firmware/Stock recovery with timestamped RPM/mode/curve evidence. Reboot or manual recovery is a failure, not fallback proof.

- [ ] **Step 4: Prove runtime PM and eviction/headroom behavior**

With no workload, observe eligible idle/suspend without polling that wakes the GPU. Trigger a safe wake mutation, confirm temporary hold and release. Then use bounded allocation/workload pressure to prove guard engage/release and headroom truth without exceeding configured safety limits.

- [ ] **Step 5: Prove sustained inference and campaign restoration**

Select a discovered local endpoint/model, verify process/GPU/mount correlation, run the AI soak preset long enough to reach steady state, and record prefill/decode, tokens/J, thermals, power, clocks, headroom, analysis, proposal, report, and regression baseline. Run a second campaign and abort it mid-measurement; confirm the pre-campaign profile is restored.

- [ ] **Step 6: Record and verify the physical gate**

```bash
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" record-observation --run-root "$RUN_ROOT" --gate physical-linux --evidence-class 7 --json "$RUN_ROOT/physical-linux.json"
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" verify-gates --run-root "$RUN_ROOT" --through physical-linux
```

Expected: PASS with artifact hashes for every matrix row.

### Task 6: Perform final install, uninstall proof, and final reinstall

**Files:**
- Install: `/opt/radeontune/releases/1.0.0`
- Link: `/opt/radeontune/current`
- Install: `/etc/systemd/system/tunerd.service`
- Install: desktop entry and icon
- Generate: `build/acceptance/${RUN_ID}/final-install.json`

**Interfaces:**
- Consumes: the exact verified 1.0.0 artifact and completed acceptance ledger.
- Produces: host fresh-install receipt, live uninstall receipt, final reinstall/post-health receipt, and no-old-surface proof.

- [ ] **Step 1: Present release summary and ask `Ship to production?`**

Summarize the actual diff, full-suite count, clean artifact hashes, package matrix, accessibility review, physical matrix, known Windows beta limits, and rollback. Do not install until the user explicitly approves this release.

Capture a fresh read-only owner receipt in `$RUN_ROOT/preflight-ship.json` after
the physical wrapper has restored the earlier service. Preserve
`preflight-physical.json` unchanged so the completed physical gate remains
verifiable. Bind the separate ship approval to this new receipt, the exact
final-host command, and the staged artifact bytes.

```bash
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" preflight \
  --run-root "$RUN_ROOT" --out "$RUN_ROOT/preflight-ship.json"
```

Prepare a **draft**, then have the operator review it and explicitly set
`approved: true`, `operator`, and `ship_to_production: true`. The draft alone
cannot start a maintenance window:

```bash
RUN_ROOT="$RUN_ROOT" STAGE="$STAGE" /usr/bin/python3 - <<'PY'
import datetime as dt
import hashlib
import json
import os
from pathlib import Path

run = Path(os.environ["RUN_ROOT"]).resolve(strict=True)
stage = Path(os.environ["STAGE"]).resolve(strict=True)
python_bin = Path("/opt/infertune-python/cpython-3.12-linux-x86_64-gnu/bin/python3.12")
child = ["/usr/bin/python3", str(stage / "source/tools/final_host_lifecycle.py"),
         "--run-root", str(run), "--artifact", str(stage / "release/1.0.0"),
         "--python-bin", str(python_bin)]
inputs = [stage / "source/tools/live_acceptance.py", Path("/usr/bin/python3"),
          stage / "source/tools/final_host_lifecycle.py",
          stage / "release/1.0.0/build-manifest.json", python_bin]
hashes = {str(path.resolve(strict=True)): hashlib.sha256(path.resolve(strict=True).read_bytes()).hexdigest()
          for path in inputs}
receipt = run / "preflight-ship.json"
draft = {
    "approved": False, "operator": "", "ship_to_production": False,
    "owner_receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
    "child_command_sha256": hashlib.sha256(json.dumps(child, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest(),
    "input_sha256": hashes,
    "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=45)).isoformat(),
}
path = run / "ship-approval.json"
path.write_text(json.dumps(draft, indent=2, sort_keys=True) + "\n")
print(path)
PY
```

- [ ] **Step 2: Fresh-install the verified artifact**

Run the artifact's installer, not a source-tree script, inside a second approved `maintenance` wrapper:

```bash
sudo /usr/bin/python3 "$STAGE/source/tools/live_acceptance.py" maintenance --run-root "$RUN_ROOT" --owner-receipt "$RUN_ROOT/preflight-ship.json" --approval-file "$RUN_ROOT/ship-approval.json" --retain-external-stopped-on-success -- /usr/bin/python3 "$STAGE/source/tools/final_host_lifecycle.py" --run-root "$RUN_ROOT" --artifact "$STAGE/release/1.0.0" --python-bin /opt/infertune-python/cpython-3.12-linux-x86_64-gnu/bin/python3.12
```

The wrapper restores the external owner automatically on any failed/cancelled install. The child verifies service active, socket owner/mode, hello version 1.0.0, driver/GPU identity, controller/tray launch, desktop entry launch, and one read-only telemetry sample.

- [ ] **Step 3: Prove live uninstall**

Run the shipped uninstaller once with keep-data and once after reinstall without keep-data. Confirm service/unit/socket/runtime/app/current/releases/desktop/icon paths are absent and a second uninstall is idempotent.

- [ ] **Step 4: Perform the final reinstall**

Install the same verified artifact again. Confirm service/controller health, hello/capabilities, desktop launch, intended config/state migration, and no old `/opt/radeontune` flat tree, user launcher, legacy unit, duplicate socket, or older RadeonTune process remains.

- [ ] **Step 5: Prove final single-owner policy**

The requested final state is the completed RadeonTune app installed and active.
The approved `--handover-legacy` transaction must leave the earlier service
installed but stopped **and disabled** after successor health succeeds; leaving
both units enabled could start competing GPU writers on reboot. Record the
earlier unit's original enablement and tested start/health commands so the
handover can be reversed after stopping RadeonTune. Prove RadeonTune is the
sole GPU owner now and the only enabled GPU writer across reboot. Any later
switch back to the earlier owner is a separate operator action that must stop
and disable RadeonTune before restoring the earlier unit's enablement.

- [ ] **Step 6: Close the ledger and run the completion audit**

```bash
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" verify-gates --run-root "$RUN_ROOT" --all --write-summary "$RUN_ROOT/final-summary.md"
"$STAGE/source/.venv/bin/python" "$STAGE/source/tools/live_acceptance.py" end --run-root "$RUN_ROOT"
```

Expected: every Linux 1.0 gate passes, final installed version is exactly 1.0.0, one GPU owner is active, and the ledger contains no unresolved skipped/failed receipt. Only then may the project goal be marked complete.

## Ledger status — 2026-09-28 (agent: halo/Hermes)

Tasks 1–3 (automated gates) closed with evidence; Tasks 4–6 (physical
maintenance window, install/uninstall/reinstall) remain open pending the
owner's explicit maintenance/ship approval — deliberately NOT ticked.

- Task 1: `tools/live_acceptance.py`, `tools/physical_linux_matrix.py`,
  `tools/final_host_lifecycle.py`, `shared/acceptance.py` present;
  `tests/test_acceptance_ledger.py` + `tests/test_live_acceptance.py` pass
  inside the full suite.
- Task 2/3: acceptance run `build/acceptance/20260925T234429Z-3b901f27`
  re-verified fresh this closure —
  `live_acceptance.py verify-gates --through package` → **Overall PASS**
  (canonical-integration, icm-cold-walk, clean-checkout, ai-end-to-end,
  telemetry-honesty, package-lifecycle, artifacts-provenance,
  accessibility-scales). Chain verified; lease path-bound (T9 checkout).
- Gate to Task 4 blockers (verified 2026-09-28): `/var/lib/radeontune-acceptance`
  absent, `tunerd.service` inactive, `/opt/radeontune` absent,
  `r9700-tunerd.service` active (external owner), and passwordless `sudo -n`
  is not available to this agent — the maintenance wrapper requires root.
  Full canonical suite green at `a273aab` (1796 passed, 1 skipped, exit 0).
