# Optimization and Provenance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Convert Binner output into a canonical, reviewable AI campaign with analysis, immutable profile provenance, explicit adoption, regression tracking, volatility evidence, reports, and selectable fan policy.

**Architecture:** `CampaignRecord` becomes the single persisted evidence object. Existing Binner, analysis, profile, regression, volatility, report, and fan-preset helpers feed that object through a thin orchestration service; the UI and CLI read the same record. Saving evidence and adopting/applying a profile remain distinct user actions.

**Tech Stack:** Python dataclasses/JSON, existing JSON-RPC profile APIs, PySide6, pytest/pytest-qt

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Closure ledger (2026-09-25, `feat/pm-safe-vram-and-model-discovery`)

Checkboxes below were closed retroactively with the commits and runs that
actually delivered each task (the plan was executed before this file was
kept as a ledger):

- Task 1: `0104dee` (versioned AI soak campaigns) + `tests/test_campaign.py`.
- Task 2: `237633f`, `4af78ff` (finalise campaigns; evidence profiles).
- Task 3: `b8bbf6e` (explicit review/adopt; regression workflow).
- Task 4: `3a70efa` (CLI campaign show/report/regression) + `f55459c`
  (volatility table surfaced in markdown/HTML reports and `campaign show`,
  frozen-record reapply-history parse fix).
- Task 5: `556e47c`, `54db41d` (named fan policies, receipt-honest selector).

Verification at `f55459c` (2026-09-25): full suite
`python -m pytest -q -p no:cacheprovider --basetemp=/tmp/rt-suite-full` →
**1378 passed, exit 0** (QT_QPA_PLATFORM=offscreen). Task-5 focused set
(fan_presets, fan_curve_editor, optimization, campaign, report, regression)
→ 197 passed. Task 1–3 focused sets → 209 passed.


## Global Constraints

- The chosen setting is the shallowest stable setting that captures the measured gain.
- A measured profile is never activated automatically.
- Campaign abort restores the pre-campaign profile and records whether restoration was confirmed.
- Markdown and HTML reports derive from the same canonical campaign record.
- Fan presets are policy inputs; daemon validation/read-back remains authoritative.

## Review Focus

- An incomplete repeat or thermally invalid sample cannot influence the chosen setting.
- A zero throughput measurement remains measured zero while a missing measurement stays unavailable.
- Aborting during warm-up, measurement, or cooldown records the same pre-campaign restore contract.
- A baseline is created only after explicit adoption and cannot compare a different model/hardware/source.
- Stock/firmware fan policy releases manual ownership instead of encoding a fake zero-PWM curve.

---

### Task 1: Define the canonical campaign schema and AI soak preset

**Files:**
- Create: `client/campaign.py`
- Modify: `client/binner.py`
- Modify: `tests/test_binner.py`
- Create: `tests/test_campaign.py`

**Interfaces:**
- Consumes: `WorkloadSelection`, `BinnerStepResult`, daemon state snapshots.
- Produces: `AI_SOAK_PRESET`, `CampaignSpec`, `CampaignSample`, `RestoreOutcome`, `CampaignRecord`, `load_campaign(path)`, and `save_campaign(record, directory)`.

- [x] **Step 1: Write failing schema and preset tests**

```python
def test_ai_soak_preset_is_repeated_randomised_and_thermally_bounded():
    preset = AI_SOAK_PRESET
    assert preset.repeats >= 3
    assert preset.randomise_order is True
    assert preset.warmup_s > 0
    assert preset.cooldown_s > 0
    assert preset.max_junction_c <= safety.EMERGENCY_TEMP_C


def test_aborted_campaign_records_confirmed_restore(campaign_factory):
    record = campaign_factory(outcome="aborted", restore_confirmed=True)
    assert record.restore.attempted is True
    assert record.restore.confirmed is True
    assert record.outcome == "aborted"
```

- [x] **Step 2: Run and observe the missing module**

Run: `.venv/bin/python -m pytest -q tests/test_campaign.py tests/test_binner.py`

Expected: FAIL because `client.campaign` and the preset do not exist.

- [x] **Step 3: Implement versioned immutable records**

```python
CAMPAIGN_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class CampaignSpec:
    name: str
    warmup_s: float
    duration_s: float
    cooldown_s: float
    repeats: int
    randomise_order: bool
    max_junction_c: float


@dataclass(frozen=True)
class RestoreOutcome:
    attempted: bool
    confirmed: bool
    profile: str | None
    reason: str | None
```

`CampaignRecord` includes schema version, immutable workload identity, hardware/driver identity, profile inputs, randomized order/seed, samples, temperatures, power, clocks, memory/headroom, prefill/decode, errors, outcome, restore, analysis, proposed profile, adoption, and timestamps. Reject unknown future schema versions and write atomically.

- [x] **Step 4: Adapt Binner to emit the canonical record**

Keep `BinnerRunner.finished` compatible while adding `campaign_finished = Signal(object)`. Capture the pre-campaign profile/state before the baseline step. All exit paths call one restore function and set `RestoreOutcome`; only a confirmed daemon read-back sets `confirmed=True`.

- [x] **Step 5: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_campaign.py tests/test_binner.py tests/test_workload.py
git add client/campaign.py client/binner.py tests/test_campaign.py tests/test_binner.py
git commit -m "feat: record versioned AI soak campaigns"
```

### Task 2: Integrate analysis and immutable evidence profiles

**Files:**
- Modify: `client/campaign.py`
- Modify: `client/analysis.py`
- Modify: `client/binner.py`
- Modify: `shared/profiles.py`
- Modify: `tests/test_campaign.py`
- Modify: `tests/test_analysis.py`
- Modify: `tests/test_profiles_evidence.py`

**Interfaces:**
- Consumes: `analyse_sweep(steps, cap_w=...)`, `profile_from_sweep_steps(...)`.
- Produces: `finalise_campaign(record) -> CampaignRecord` whose `analysis` and `proposed_profile.provenance` are complete and immutable.

- [x] **Step 1: Write thermal/incomplete rejection and shallowest-choice tests**

```python
def test_finalise_rejects_incomplete_and_thermal_samples(campaign_factory):
    record = campaign_factory(samples=[
        sample(offset=-20, stable=True, complete=True, max_junction_c=70, tokens_per_joule=5.0),
        sample(offset=-30, stable=True, complete=False, max_junction_c=70, tokens_per_joule=8.0),
        sample(offset=-40, stable=True, complete=True, max_junction_c=101, tokens_per_joule=9.0),
    ])
    result = finalise_campaign(record)
    assert result.proposed_profile.voltage_offset_mv == -20
    assert result.rejected_samples == {-30: "incomplete", -40: "thermal limit"}


def test_equal_gain_chooses_shallower_offset(campaign_factory):
    result = finalise_campaign(campaign_factory(equal_best_offsets=(-20, -30)))
    assert result.proposed_profile.voltage_offset_mv == -20
```

- [x] **Step 2: Implement one finalization path**

Aggregate valid repeats by offset, call `analyse_sweep`, and call `profile_from_sweep_steps` with the selected workload/model/source and campaign filename. Do not retain Binner's current shallow profile builder as a competing path; route it through `finalise_campaign`.

- [x] **Step 3: Prove old profile payloads still parse**

Add a test that `Profile.from_dict()` accepts a profile without provenance and that a new campaign profile round-trips with provenance unchanged.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_campaign.py tests/test_analysis.py tests/test_profiles_evidence.py tests/test_binner.py
git add client/campaign.py client/analysis.py client/binner.py shared/profiles.py tests/test_campaign.py tests/test_analysis.py tests/test_profiles_evidence.py
git commit -m "feat: derive evidence profiles from campaign analysis"
```

### Task 3: Add explicit review, save, adopt, and regression workflow

**Files:**
- Create: `client/optimization.py`
- Modify: `client/regression.py`
- Modify: `client/ui/widgets/binner_page.py`
- Modify: `client/ui/widgets/workload_flow.py`
- Create: `tests/test_optimization.py`
- Modify: `tests/test_regression.py`
- Modify: `tests/test_binner.py`

**Interfaces:**
- Consumes: campaign record, `METHOD_SAVE_PROFILE`, `METHOD_APPLY_PROFILE`, `extract_baseline`, `save_baseline`, `compare`.
- Produces: `OptimizationController.review(record)`, `.save_proposal()`, `.adopt_proposal()`, `.assess_regression(current)` and verdict labels `healthy`, `warning`, `regressed`, `not-comparable`.

- [x] **Step 1: Write user-intent and verdict tests**

```python
def test_campaign_completion_never_applies_profile(controller, campaign):
    controller.review(campaign)
    assert controller.rpc.calls == []


def test_adopt_saves_applies_then_creates_baseline(controller, campaign):
    controller.review(campaign)
    receipt = controller.adopt_proposal()
    assert [call.method for call in controller.rpc.calls] == [METHOD_SAVE_PROFILE, METHOD_APPLY_PROFILE]
    assert receipt.readback_confirmed is True
    assert controller.baseline_store.saved_after_receipt is True


@pytest.mark.parametrize("drift, label", [(0.02, "healthy"), (-0.07, "warning"), (-0.15, "regressed")])
def test_regression_labels(drift, label, comparable_baselines):
    assert verdict_label(compare(*comparable_baselines(drift))) == label
```

- [x] **Step 2: Implement the orchestration service**

The controller stores the last review, refuses adoption without a proposed profile, saves then applies through existing daemon RPC, verifies the returned state, records an immutable receipt in the campaign, and only then writes the baseline. A model/source/hardware mismatch returns `not-comparable` with reasons.

- [x] **Step 3: Wire the Workload review panel**

Show analysis/reason, proposed profile, rejected samples, restore outcome, provenance, and separate **Save proposal** and **Adopt and apply** actions. Disable adoption on unconfirmed restore or disconnected daemon. Render regression verdict text and reason without color-only meaning.

- [x] **Step 4: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_optimization.py tests/test_regression.py tests/test_binner.py tests/test_workload_flow.py
git add client/optimization.py client/regression.py client/ui/widgets/binner_page.py client/ui/widgets/workload_flow.py tests/test_optimization.py tests/test_regression.py tests/test_binner.py
git commit -m "feat: review and adopt measured profiles explicitly"
```

### Task 4: Make volatility and reports consume the campaign record

**Files:**
- Modify: `client/volatility.py`
- Modify: `client/report.py`
- Modify: `client/optimization.py`
- Modify: `client/cli.py`
- Modify: `tests/test_volatility.py`
- Modify: `tests/test_report.py`
- Modify: `tests/test_cli.py`

**Interfaces:**
- Consumes: `CampaignRecord`, daemon reapply history, adoption/regression receipts.
- Produces: `campaign_report_data(record)`, `render_markdown(record)`, `render_html(record)`, `write_report(campaign_path, out_dir)` and CLI `campaign show|report|regression`.

- [x] **Step 1: Write canonical-report parity tests**

```python
def test_markdown_and_html_name_same_campaign_facts(campaign):
    md = render_markdown(campaign)
    rendered_html = render_html(campaign)
    for fact in (campaign.id, campaign.workload.model_ids[0], campaign.analysis.reason):
        assert fact in md
        assert html.escape(fact) in rendered_html


def test_report_marks_reapplied_volatile_setting(campaign_with_reapply):
    md = render_markdown(campaign_with_reapply)
    assert "voltage_offset_mv" in md
    assert "reapplied" in md.lower()
```

- [x] **Step 2: Refactor report entry points**

Replace sweep-dict-specific paths with `CampaignRecord` input while keeping a legacy loader that migrates old sweep JSON to schema 1. The HTML remains self-contained and escapes all workload/model strings.

- [x] **Step 3: Add CLI commands**

`campaign show PATH` prints provenance/outcome/analysis; `campaign report PATH --out DIR` writes both outputs; `campaign regression PATH` prints label and reasons. `--json` serializes the canonical record or verdict.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_volatility.py tests/test_report.py tests/test_cli.py tests/test_campaign.py
git add client/volatility.py client/report.py client/optimization.py client/cli.py tests/test_volatility.py tests/test_report.py tests/test_cli.py
git commit -m "feat: export canonical campaign evidence and regression"
```

### Task 5: Wire selectable fan policies through daemon validation

**Files:**
- Modify: `shared/fan_presets.py`
- Modify: `client/ui/widgets/fan_curve_editor.py`
- Modify: `client/ui/widgets/workload_flow.py`
- Modify: `client/optimization.py`
- Modify: `tests/test_fan_presets.py`
- Modify: `tests/test_fan_curve_editor.py`
- Modify: `tests/test_optimization.py`

**Interfaces:**
- Consumes: `preset_for`, `to_fan_dict`, existing fan RPC/profile validation.
- Produces: policies `ai-sustained`, `gaming`, `quiet`, and `stock`; `OptimizationController.select_fan_policy(name)` returns a daemon read-back receipt.

- [x] **Step 1: Write policy tests**

```python
def test_stock_policy_releases_firmware_control(controller):
    receipt = controller.select_fan_policy("stock")
    assert controller.rpc.calls[-1].params["mode"] == "auto"
    assert receipt.confirmed_state.fan.mode == "auto"


def test_ai_preset_uses_daemon_rpc_and_reports_readback(controller):
    receipt = controller.select_fan_policy("ai-sustained")
    assert controller.rpc.calls[-1].params["curve"] == to_fan_dict(preset_for("inference"))["curve"]
    assert receipt.readback_confirmed is True
```

- [x] **Step 2: Add names without duplicating curves**

Map user-facing `ai-sustained` to the existing inference preset, add an explicit quiet preset only if its curve passes `validate_preset`, and represent Stock as mode `auto` rather than a `FanPreset` curve.

- [x] **Step 3: Wire UI policy selection and honest receipt**

Show the requested preset separately from daemon-confirmed fan mode/curve. A refused or mismatched read-back leaves the confirmed display unchanged and shows the failure reason.

- [x] **Step 4: Run focused and full suites**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_fan_presets.py tests/test_fan_curve_editor.py tests/test_optimization.py tests/test_campaign.py tests/test_report.py tests/test_regression.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add shared/fan_presets.py client/ui/widgets/fan_curve_editor.py client/ui/widgets/workload_flow.py client/optimization.py tests/test_fan_presets.py tests/test_fan_curve_editor.py tests/test_optimization.py
git commit -m "feat: expose validated fan policies for AI and gaming"
```
