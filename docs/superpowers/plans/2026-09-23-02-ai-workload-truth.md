# AI Workload Truth Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn local model-server discovery into a selected, provenance-carrying workload that truthfully reports process, model file, mount, GPU correlation, memory evidence, and Binner source across UI and CLI.

**Architecture:** A client-owned `WorkloadIdentity` composes endpoint discovery with read-only procfs and mount observations; it never writes hardware or claims daemon authority. One shared `EvidenceDatum` type preserves availability/source/time/reason across client and protocol boundaries. The daemon adds bounded per-GPU evidence through additive protocol fields, and one `WorkloadSelection` object feeds the Workload page, headroom view, Binner, and CLI serializers.

**Tech Stack:** Python dataclasses, stdlib procfs/mount parsing and HTTP, JSON-RPC, PySide6, pytest/pytest-qt

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- Discovery remains unprivileged and read-only.
- Missing, stale, blocked, partial, inferred, and verified are distinct states; none becomes numeric zero.
- A scan must not wake a runtime-suspended GPU.
- Daemon status additions are bounded and additive within protocol 1.x.
- Selecting a workload does not apply a tuning profile.

## Review Focus

- A remote/configured endpoint cannot be assigned a local PID merely because its port matches.
- An unreadable `/proc/$PID/fd` tree yields unavailable correlation with a reason, not “no process.”
- A model path on an unmounted or unreadable filesystem remains distinct from a missing file.
- Multiple GPUs require explicit per-GPU evidence; the first GPU must never be silently chosen.
- Selecting one scan row must propagate the exact endpoint/adapter to Binner and CLI output without an implicit default.

---

### Task 1: Add typed observation and workload identity models

**Files:**
- Create: `shared/evidence.py`
- Create: `client/workload_identity.py`
- Create: `tests/test_workload_identity.py`

**Interfaces:**
- Consumes: `client.models.DiscoveredServer`, `client.discovery.ListeningEndpoint`, daemon status dictionaries.
- Produces: shared `EvidenceDatum`, plus `ProcessIdentity`, `ModelFileEvidence`, `GpuCorrelation`, `WorkloadIdentity`, and `WorkloadSelection` dataclasses with `to_dict()` methods.

- [ ] **Step 1: Write failing serialization and honesty tests**

```python
def test_evidence_keeps_unavailable_distinct_from_zero():
    missing = EvidenceDatum.unavailable(source="procfs", reason="permission denied", at=10.0)
    blocked = EvidenceDatum.blocked(source="filesystem", reason="mount not available", at=10.5)
    measured = EvidenceDatum.available(0, source="daemon", at=11.0)
    assert missing.to_dict()["value"] is None
    assert missing.to_dict()["availability"] == "unavailable"
    assert blocked.to_dict()["availability"] == "blocked"
    assert blocked.to_dict()["reason"] == "mount not available"
    assert measured.to_dict()["value"] == 0
    assert measured.to_dict()["availability"] == "available"


def test_workload_identity_requires_reason_for_non_verified_gpu():
    with pytest.raises(ValueError, match="reason"):
        GpuCorrelation(gpu=None, confidence="unavailable", reason="")
```

- [ ] **Step 2: Run the tests and observe the missing module failure**

Run: `.venv/bin/python -m pytest -q tests/test_workload_identity.py`

Expected: FAIL because `client.workload_identity` does not exist.

- [ ] **Step 3: Implement the immutable domain objects**

```python
@dataclass(frozen=True)
class EvidenceDatum:
    value: object | None
    availability: Literal["available", "partial", "unavailable", "blocked", "stale"]
    source: str
    observed_at: float
    reason: str | None = None

    @classmethod
    def available(cls, value: object, *, source: str, at: float) -> "EvidenceDatum":
        return cls(value=value, availability="available", source=source, observed_at=at)

    @classmethod
    def unavailable(cls, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=None, availability="unavailable", source=source, observed_at=at, reason=reason)

    @classmethod
    def blocked(cls, *, source: str, reason: str, at: float) -> "EvidenceDatum":
        return cls(value=None, availability="blocked", source=source, observed_at=at, reason=reason)

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class GpuCorrelation:
    gpu: str | None
    confidence: Literal["verified", "inferred", "unavailable"]
    reason: str

    def __post_init__(self) -> None:
        if self.confidence != "verified" and not self.reason.strip():
            raise ValueError("non-verified GPU correlation requires a reason")
```

Define `ProcessIdentity(pid, command, executable)`, `ModelFileEvidence(path, state, mountpoint, reason)`, `WorkloadIdentity(endpoint, adapter, server_kind, model_ids, context, slots, process, gpu, model_file, observed_at)`, and `WorkloadSelection(identity, throughput_spec)` in the same file. All collections serialize as JSON lists and all absent facts carry reasons.

- [ ] **Step 4: Run focused tests and commit**

```bash
.venv/bin/python -m pytest -q tests/test_workload_identity.py
git add shared/evidence.py client/workload_identity.py tests/test_workload_identity.py
git commit -m "feat: define truthful AI workload identity"
```

### Task 2: Correlate listeners to local processes and model mounts

**Files:**
- Modify: `client/discovery.py`
- Modify: `client/models.py`
- Modify: `client/workload_identity.py`
- Modify: `tests/test_model_discovery.py`
- Modify: `tests/test_models.py`
- Modify: `tests/test_workload_identity.py`

**Interfaces:**
- Consumes: procfs TCP inode, `/proc/$PID/fd` socket links, `/proc/$PID/cmdline`, `/proc/$PID/exe`, `/proc/self/mountinfo`, discovered model IDs and optional model paths.
- Produces: `ListeningEndpoint(..., inode: int | None)`, `find_listener_process(endpoint, *, proc_root) -> EvidenceDatum`, `inspect_model_path(path, *, mountinfo_path, stat_fn, now) -> ModelFileEvidence`, and `build_workload_identity(server, endpoint, *, proc_root, mountinfo_path, daemon_status, now) -> WorkloadIdentity`.

- [ ] **Step 1: Write procfs correlation tests**

```python
def test_listener_inode_maps_to_exact_process(fake_proc):
    endpoint = ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=991)
    fake_proc.process(42, sockets=[991], cmdline=["vllm", "serve", "model.gguf"])
    observed = find_listener_process(endpoint, proc_root=fake_proc.root, now=5.0)
    assert observed.value.pid == 42
    assert observed.availability == "available"


def test_unreadable_fd_directory_is_unavailable_not_absent(fake_proc):
    endpoint = ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=991)
    fake_proc.unreadable_fd_dir(42)
    observed = find_listener_process(endpoint, proc_root=fake_proc.root, now=5.0)
    assert observed.value is None
    assert observed.availability == "partial"
    assert "unreadable" in observed.reason
```

- [ ] **Step 2: Write mount/file-state tests**

```python
@pytest.mark.parametrize("state, expected", [
    ("present", "present"),
    ("missing", "missing"),
    ("unreadable", "unreadable"),
    ("unmounted", "unmounted"),
])
def test_model_file_states_are_not_collapsed(model_path_fixture, state, expected):
    path, mountinfo, stat_fn = model_path_fixture(state)
    evidence = inspect_model_path(path, mountinfo_path=mountinfo, stat_fn=stat_fn, now=6.0)
    assert evidence.state == expected
```

- [ ] **Step 3: Extend procfs parsing and implement correlation**

Parse the socket inode from field 9 of each TCP-table row and retain it on `ListeningEndpoint`. Walk numeric process directories only, compare `socket:[$INODE]` links, and track unreadable directories. Never inspect processes for a configured non-loopback endpoint. Resolve a model path only from a server-reported path or an explicit configured mapping; model IDs are labels, not filesystem paths.

- [ ] **Step 4: Run focused tests and commit**

```bash
.venv/bin/python -m pytest -q tests/test_model_discovery.py tests/test_models.py tests/test_workload_identity.py
git add client/discovery.py client/models.py client/workload_identity.py tests/test_model_discovery.py tests/test_models.py tests/test_workload_identity.py
git commit -m "feat: correlate AI endpoints with process and mount evidence"
```

### Task 3: Add bounded daemon runtime evidence

**Files:**
- Modify: `shared/protocol.py`
- Modify: `daemon/ipc_server.py`
- Modify: `daemon/watchdog.py`
- Modify: `daemon/state.py`
- Modify: `tests/test_protocol.py`
- Modify: `tests/test_daemon_ipc.py`
- Modify: `tests/test_evict_guard.py`

**Interfaces:**
- Consumes: cached GPU IDs, watchdog guard status, runtime-PM hold reason, `DaemonState.reapply_history()`, last confirmed `GpuState`.
- Produces: additive `DaemonStatus.runtime_evidence: dict[str, RuntimeEvidence]` where each GPU uses `shared.evidence.EvidenceDatum` for memory accounting and carries guard readiness/coverage, hold reason, recent reapply history, and confirmed state timestamp.

- [ ] **Step 1: Write additive-protocol tests**

```python
def test_old_daemon_status_without_runtime_evidence_still_parses():
    status = DaemonStatus.from_dict(legacy_status_dict())
    assert status.runtime_evidence == {}


def test_runtime_evidence_preserves_partial_memory_measurement():
    evidence = RuntimeEvidence.from_dict({
        "memory": {"value": 1048576, "availability": "partial", "reason": "one fdinfo unreadable", "observed_at": 12.0, "source": "procfs"},
        "guard_ready": True,
        "guard_coverage": "partial",
        "held_awake_reason": None,
        "reapply_history": [],
        "confirmed_at": None,
    })
    assert evidence.memory.availability == "partial"
```

- [ ] **Step 2: Implement typed additive fields**

Add `RuntimeEvidence` to `shared/protocol.py` and reuse `shared.evidence.EvidenceDatum` rather than defining a second availability type. Give `DaemonStatus.runtime_evidence` a `default_factory=dict`; `from_dict()` uses `d.get("runtime_evidence", {})`. Build the response only from cached/in-memory values so `daemon_status` never probes a sleeping GPU.

- [ ] **Step 3: Verify no status poll wakes hardware**

```bash
.venv/bin/python -m pytest -q tests/test_protocol.py tests/test_daemon_ipc.py tests/test_evict_guard.py tests/test_daemon_startup_asleep.py
git add shared/protocol.py daemon/ipc_server.py daemon/watchdog.py daemon/state.py tests/test_protocol.py tests/test_daemon_ipc.py tests/test_evict_guard.py
git commit -m "feat: publish bounded per-GPU runtime evidence"
```

### Task 4: Wire one selected workload through UI, Binner, and headroom

**Files:**
- Modify: `client/ui/widgets/models_page.py`
- Create: `client/ui/widgets/workload_flow.py`
- Modify: `client/ui/widgets/binner_page.py`
- Modify: `client/ui/widgets/headroom_page.py`
- Modify: `client/ui/main_window.py`
- Create: `tests/test_workload_flow.py`
- Modify: `tests/test_models.py`
- Modify: `tests/test_binner.py`

**Interfaces:**
- Consumes: `ModelsPage.last_result`, `WorkloadSelection`, `BinnerPage` constructor, `HeadroomPage.set_gpu()`.
- Produces: `ModelsPage.workload_selected = Signal(object)`, `WorkloadFlow.select(identity)`, `BinnerPage.set_workload(selection)`, and a visible selected-workload summary.

- [ ] **Step 1: Write the selection-propagation test**

```python
def test_selected_server_drives_binner_source_and_exact_gpu(qtbot, flow, selection):
    identity = selection.identity
    flow.select(selection)
    assert flow.binner.workload_selection.identity.endpoint == identity.endpoint
    assert flow.binner.throughput_spec == selection.throughput_spec
    assert flow.headroom.gpu == identity.gpu.gpu
    assert "inferred" in flow.correlation_label.text().lower()
```

- [ ] **Step 2: Implement a single orchestrating widget**

`WorkloadFlow` owns the discover → select → fit/headroom → Binner sequence. `ModelsPage` emits only identities originating from its current scan. `BinnerPage.set_workload()` replaces free-text defaults with the selected adapter spec while preserving an explicit expert override. No selection invokes `METHOD_APPLY_PROFILE`.

- [ ] **Step 3: Exercise unavailable and stale hard states**

Add tests that render unreadable process evidence, unmounted model storage, unavailable GPU correlation, partial daemon memory, and stale timestamps. Assert the UI displays the reason and never renders `0` for an absent datum.

- [ ] **Step 4: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_workload_flow.py tests/test_models.py tests/test_binner.py tests/test_headroom.py tests/test_full_app.py
git add client/ui/widgets/models_page.py client/ui/widgets/workload_flow.py client/ui/widgets/binner_page.py client/ui/widgets/headroom_page.py client/ui/main_window.py tests/test_workload_flow.py tests/test_models.py tests/test_binner.py
git commit -m "feat: connect discovered AI workloads to the optimization flow"
```

### Task 5: Add CLI parity and complete slice verification

**Files:**
- Modify: `client/cli.py`
- Modify: `tests/test_cli.py`
- Modify: `docs/USER-GUIDE.md`

**Interfaces:**
- Consumes: scanner, identity builder, `assess_from_status`, daemon runtime evidence.
- Produces: `radeontune-cli workload discover`, `workload inspect ENDPOINT`, and `workload headroom --gpu GPU`, each supporting existing `--json` output.

- [ ] **Step 1: Write CLI contract tests**

```python
def test_workload_discover_json_keeps_correlation_reason(cli, discovered_identity):
    result = cli("--json", "workload", "discover")
    payload = json.loads(result.stdout)
    assert payload[0]["gpu"]["confidence"] == "inferred"
    assert payload[0]["gpu"]["reason"]


def test_workload_headroom_requires_explicit_gpu_when_multiple_exist(cli):
    result = cli("workload", "headroom", daemon_status=two_gpu_status())
    assert result.returncode == 2
    assert "choose --gpu" in result.stderr
```

- [ ] **Step 2: Implement parser and handlers**

Add a `workload` parser group with `discover`, `inspect`, and `headroom`. Human output prints value, availability, source, time, and reason; JSON output is the canonical `to_dict()` result.

- [ ] **Step 3: Run focused and full suites**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_workload_identity.py tests/test_model_discovery.py tests/test_models.py tests/test_workload.py tests/test_headroom.py tests/test_workload_flow.py tests/test_cli.py tests/test_daemon_ipc.py tests/test_protocol.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add client/cli.py tests/test_cli.py docs/USER-GUIDE.md
git commit -m "feat: expose truthful AI workload evidence in the CLI"
```
