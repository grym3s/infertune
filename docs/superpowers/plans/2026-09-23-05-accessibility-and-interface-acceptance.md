# Accessibility and Interface Acceptance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make every critical RadeonTune workflow keyboard-operable, assistive-technology legible, non-color-dependent, and visually usable at 100%, 150%, and 200% scale with reproducible evidence.

**Architecture:** A small accessibility helper establishes consistent names/descriptions and testable tab chains; each page owns its semantic labels. Automated Qt tests pin keyboard and geometry behavior, while a deterministic capture harness produces hard-state images and a reviewer manifest without claiming physical-screen or assistive-tool proof.

**Tech Stack:** PySide6/Qt Accessibility APIs, QSS, pytest-qt, deterministic screenshot harness

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

**User interface reference (2026-09-23):** The owner prefers the working R9700 Tuner desktop UI at `/home/grymes/Projects/AI Projects/r9700-tunerd/ui/index.html` over the current RadeonTune presentation. Carry forward its clear fan point table, engagement threshold, live PWM/RPM marker, and explicit firmware-control action. RadeonTune must still label the exact target GPU and distinguish requested settings from daemon-confirmed read-back; never copy the reference UI's default or simulated values as live evidence.

## Global Constraints

- Critical actions work without a mouse.
- Status is conveyed by text/icon shape as well as color.
- Focus is visible and logical.
- Layouts remain usable at 100%, 150%, and 200% scale.
- Offscreen captures are evidence class 4 only; they do not prove a physical display or screen-reader session.

## Review Focus

- A status icon with no accessible description must fail even if adjacent text exists visually.
- Hidden/disabled controls must not trap keyboard focus.
- A 200% scale layout may scroll but must not clip the active control or action receipt.
- Error, stale, partial, unsupported, and disconnected states need distinct text, not just different colors.
- Dialog confirmation and cancellation must have predictable focus and Escape behavior.
- Fan, tuning, workload, and adoption actions must keep a visible `Target: GPU name · PCI ID` label current before activation. A stale draft or receipt may not appear to target a newly selected GPU.
- Fan policy must show the requested curve, the daemon-confirmed curve or firmware ownership, and live PWM/RPM/junction only when measured. The reference UI's readable controls are the visual target; RadeonTune's explicit verification states remain authoritative.

---

### Task 1: Establish the semantic accessibility contract

**Files:**
- Create: `client/ui/accessibility.py`
- Modify: `client/ui/primitives.py`
- Create: `tests/test_accessibility.py`

**Interfaces:**
- Consumes: QWidget controls and status primitives.
- Produces: `name_control(widget, name, description)`, `set_tab_chain(*widgets)`, `assert_semantic_widget(widget)` test helper, and textual status labels for every `VerificationState`.

- [x] **Step 1: Write semantic helper tests**

```python
def test_name_control_sets_name_description_and_tooltip(qtbot):
    button = QPushButton()
    name_control(button, "Refresh workload discovery", "Scans configured and local model servers")
    assert button.accessibleName() == "Refresh workload discovery"
    assert button.accessibleDescription() == "Scans configured and local model servers"
    assert button.toolTip()


@pytest.mark.parametrize("state", list(VerificationState))
def test_status_state_has_non_colour_text(state):
    verification = Verification(state=state, reason="reason", observed_at=None)
    assert verification.label.strip()
```

- [x] **Step 2: Implement helpers without changing widget ownership**

```python
def name_control(widget: QWidget, name: str, description: str) -> QWidget:
    widget.setAccessibleName(name)
    widget.setAccessibleDescription(description)
    if not widget.toolTip():
        widget.setToolTip(description)
    return widget


def set_tab_chain(*widgets: QWidget) -> None:
    visible = [widget for widget in widgets if widget.focusPolicy() != Qt.FocusPolicy.NoFocus]
    for first, second in zip(visible, visible[1:]):
        QWidget.setTabOrder(first, second)
```

- [x] **Step 3: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_accessibility.py tests/test_ui_dense_panel.py
git add client/ui/accessibility.py client/ui/primitives.py tests/test_accessibility.py
git commit -m "feat: define RadeonTune accessibility semantics"
```

### Task 2: Name controls and define page-level tab order

**Files:**
- Modify: `client/ui/main_window.py`
- Modify: `client/ui/widgets/models_page.py`
- Modify: `client/ui/widgets/workload_flow.py`
- Modify: `client/ui/widgets/binner_page.py`
- Modify: `client/ui/widgets/headroom_page.py`
- Modify: `client/ui/widgets/fan_curve_editor.py`
- Modify: `client/ui/widgets/oc_sliders.py`
- Modify: `client/ui/widgets/profile_manager.py`
- Modify: `client/ui/widgets/pm_page.py`
- Modify: `client/ui/widgets/telemetry_hud.py`
- Modify: `tests/test_accessibility.py`

**Interfaces:**
- Consumes: Task 1 helpers and the five-page shell.
- Produces: accessible names/descriptions and explicit page-local tab chains.

- [x] **Step 1: Write page inventory tests**

```python
@pytest.mark.parametrize("page_name", ["Dashboard", "Tuning and Profiles", "Fan", "Workload", "Daemon and Runtime PM"])
def test_all_interactive_controls_have_accessible_names(window, page_name):
    page = window.page(page_name)
    unnamed = [w for w in page.findChildren(QWidget) if w.focusPolicy() != Qt.FocusPolicy.NoFocus and not w.accessibleName()]
    assert unnamed == []


def test_workload_tab_order_follows_discover_select_benchmark_adopt_export(window, qtbot):
    page = window.workload_flow
    assert tab_sequence(page) == [
        page.models.refresh_button,
        page.models.table,
        page.binner.start_button,
        page.binner.adopt_button,
        page.binner.export_button,
    ]
```

- [x] **Step 2: Apply semantic names and descriptions**

Name every button, slider, table, combobox, navigation item, status icon, and receipt label. Include the target GPU/profile/mode in descriptions where it changes dynamically. Decorative widgets use `NoFocus` and do not receive misleading names.

- [x] **Step 3: Set tab chains after each page is constructed**

Use the page's actual task order, not visual creation order. Recompute when dynamic controls are enabled/hidden so disabled items do not trap focus.

- [x] **Step 4: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_accessibility.py tests/test_gui_shell.py tests/test_workload_flow.py tests/test_fan_curve_editor.py tests/test_oc_sliders.py tests/test_profile_manager.py
git add client/ui tests/test_accessibility.py
git commit -m "feat: make critical UI controls assistive-technology legible"
```

### Task 3: Add visible focus and full keyboard operation

**Files:**
- Modify: `client/ui/styles.qss`
- Modify: `client/ui/widgets/fan_curve_editor.py`
- Modify: `client/ui/widgets/binner_page.py`
- Modify: `client/ui/widgets/workload_flow.py`
- Modify: `tests/test_accessibility.py`
- Modify: `tests/test_fan_curve_editor.py`

**Interfaces:**
- Consumes: Qt focus events and existing button signals.
- Produces: visible `:focus` styles, arrow-key fan-curve movement, Space/Enter activation, Escape cancellation, and keyboard-reachable receipts.

- [x] **Step 1: Write keyboard behavior tests**

```python
def test_binner_can_start_and_abort_from_keyboard(qtbot, binner):
    binner.start_button.setFocus()
    qtbot.keyClick(binner.start_button, Qt.Key_Space)
    assert binner.runner.started
    qtbot.keyClick(binner, Qt.Key_Escape)
    assert binner.runner.abort_requested


def test_fan_node_moves_by_keyboard_and_announces_value(qtbot, editor):
    editor.focus_node(1)
    before = editor.points[1]
    qtbot.keyClick(editor, Qt.Key_Up)
    assert editor.points[1][1] > before[1]
    assert str(editor.points[1][1]) in editor.accessibleDescription()
```

- [x] **Step 2: Add a visible focus token**

Add a high-contrast two-pixel outline/border for focused buttons, inputs, table rows, navigation items, sliders, and custom curve nodes. The rule must remain visible in both normal and error states.

- [x] **Step 3: Implement keyboard actions and announcements**

Critical custom widgets translate arrow/Home/End/Enter/Escape keys into the same validated methods used by mouse actions. Update accessible descriptions after each value or verification change.

- [x] **Step 4: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_accessibility.py tests/test_fan_curve_editor.py tests/test_binner.py tests/test_workload_flow.py
git add client/ui/styles.qss client/ui/widgets/fan_curve_editor.py client/ui/widgets/binner_page.py client/ui/widgets/workload_flow.py tests/test_accessibility.py tests/test_fan_curve_editor.py
git commit -m "feat: add visible focus and keyboard-complete workflows"
```

### Task 4: Build deterministic scale and hard-state acceptance captures

**Files:**
- Create: `tests/ui_acceptance.py`
- Create: `tests/test_ui_scale_acceptance.py`
- Create: `docs/acceptance/ui/README.md`
- Modify: `docs/UI-REDESIGN-SPEC-2026-09-09.md`
- Modify: `docs/ACCEPTANCE-RADEONTUNE.md`

**Interfaces:**
- Consumes: mock daemon fixtures and all UI hard states.
- Produces: `python -m tests.ui_acceptance --scale {1.0,1.5,2.0} --out DIR`, PNGs, JSON widget geometry/semantic manifests, and reviewer checklist.

- [x] **Step 1: Write scale geometry tests**

```python
@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
def test_critical_actions_remain_reachable_at_supported_scales(scale, scaled_window):
    window = scaled_window(scale, width=960, height=720)
    for control in window.critical_controls():
        assert control.isVisibleTo(window)
        assert control.visibleRegion().isEmpty() is False
    assert can_reveal(nearest_scroll_area(control), control)
```

- [x] **Step 2: Implement the capture matrix**

Capture connected, disconnected, stale, partial telemetry, unsupported capability, inference active, gaming active, conflict, degraded, failed apply, confirmed apply, campaign review, aborted restore, and regression states at all three scales. Each PNG has a matching JSON manifest containing scale, page, state, control names, geometry, text, and evidence class. Define `tab_sequence`, `nearest_scroll_area`, and `can_reveal` in `tests/ui_acceptance.py` so the tests use the same deterministic traversal rules as the manifest generator.

- [x] **Step 3: Reconcile the preserved UI design draft**

Mark `docs/UI-REDESIGN-SPEC-2026-09-09.md` as historical input, link the approved 1.0 design, remove claims contradicted by the implemented five-page flow, and commit it rather than leaving the user's draft loose or deleting it.

- [x] **Step 4: Run capture verification and full suite**

```bash
for scale in 1.0 1.5 2.0; do QT_QPA_PLATFORM=offscreen .venv/bin/python -m tests.ui_acceptance --scale "$scale" --out "build/ui-acceptance/$scale"; done
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_accessibility.py tests/test_ui_scale_acceptance.py tests/test_ui_dense_panel.py tests/test_full_app.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add tests/ui_acceptance.py tests/test_ui_scale_acceptance.py docs/acceptance/ui/README.md docs/UI-REDESIGN-SPEC-2026-09-09.md docs/ACCEPTANCE-RADEONTUNE.md
git commit -m "test: capture accessible UI hard states at supported scales"
```

Expected: all automated checks pass and the manifest explicitly labels screenshots as offscreen evidence pending human visual and assistive-tool review.

## Ledger closure — 2026-09-28 (agent: halo/Hermes)

All four tasks implemented on `main` at `a273aab` (landed by the release-candidate
session; `ec4a6fc` + `df251c6`/`3630ecd`/`dcd0ac6`). Every create/modify path in
this plan verified present at HEAD. Fresh evidence (this closure, offscreen):
`tests/test_accessibility.py test_ui_scale_acceptance.py test_ui_dense_panel.py
test_gui_shell.py test_workload_flow.py test_fan_curve_editor.py
test_oc_sliders.py test_profile_manager.py` → **122 passed, exit 0** (29.2 s).
Deterministic capture matrix present at `build/ui-acceptance/1.0/` (14 hard-state
PNGs + JSON manifests labelling them offscreen evidence class 4); manifest at
`docs/acceptance/ui/README.md`. Full canonical suite green at `a273aab`.
Human visual/screen-reader review of the offscreen captures remains a separate
evidence class and is explicitly NOT claimed closed here.
