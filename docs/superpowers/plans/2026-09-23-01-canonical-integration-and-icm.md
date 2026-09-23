# Canonical Integration and ICM Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Preserve and integrate every accepted RadeonTune branch change into the canonical repository, retire redundant worktrees, and leave the ICM map truthful.

**Architecture:** Candidate commits are reviewed and cherry-picked in dependency order; the dirty PM fix is first preserved as its own commit and later reconciled against the canonical PM/watchdog implementation. The generated map is rebuilt only after source integration, then cold-walked from root routing to source evidence.

**Tech Stack:** Git, Python 3.12+, pytest, Markdown ICM catalog

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- Canonical repository: `/home/grymes/Projects/AI Projects/radeontune`.
- RadeonTune remains uninstalled.
- Never stop or alter the external `r9700-tunerd` during this slice.
- Preserve `docs/UI-REDESIGN-SPEC-2026-09-09.md`; do not delete or overwrite it.
- `tunerd` remains the only RadeonTune hardware writer.
- Every cherry-pick receives focused tests before the next candidate lands.

## Review Focus

- A dirty worktree must be preserved before any rebase, cleanup, or removal.
- An ancestor already contained by another candidate branch must not be cherry-picked twice.
- PM ownership changes must preserve exactly-once hold release and device-wide eviction safety.
- A documentation conflict must keep the stricter current safety statement rather than whichever side applies cleanly.
- Map cards must cite the final canonical line locations, not pre-integration worktrees.

---

### Task 1: Preserve the dirty PM fix as a reviewable commit

**Files:**
- Modify: `/home/grymes/Projects/radeontune-pmfix/daemon/drivers/procfs_vram.py`
- Modify: `/home/grymes/Projects/radeontune-pmfix/tests/fake_sysfs.py`
- Modify: `/home/grymes/Projects/radeontune-pmfix/docs/ARCHITECTURE.md`
- Modify: `/home/grymes/Projects/radeontune-pmfix/docs/PROTOCOL.md`
- Modify: `/home/grymes/Projects/radeontune-pmfix/docs/SAFETY.md`

**Interfaces:**
- Consumes: current dirty diff on branch `feat/pmfix-v2` at `b0cbbc6`.
- Produces: one commit named `fix: preserve PM-safe per-device VRAM accounting` and a recorded commit SHA for later cherry-pick.

- [ ] **Step 1: Verify the exact dirty boundary**

Run:

```bash
git -C /home/grymes/Projects/radeontune-pmfix status --short
git -C /home/grymes/Projects/radeontune-pmfix diff --check
git -C /home/grymes/Projects/radeontune-pmfix diff --stat
```

Expected: exactly the five files above, no whitespace errors, and 61 changed lines at the time this plan was written. If the boundary changed, review the new diff before staging it.

- [ ] **Step 2: Run the focused PM tests before preserving the patch**

Run:

```bash
cd /home/grymes/Projects/radeontune-pmfix
QT_QPA_PLATFORM=offscreen '/home/grymes/Projects/AI Projects/radeontune/.venv/bin/python' -m pytest -q tests/test_evict_guard.py tests/test_pm_idle_safety.py tests/test_linux_driver.py
```

Expected: PASS from the pmfix worktree when invoked with `--rootdir=/home/grymes/Projects/radeontune-pmfix` or an equivalent local environment; record the exact count.

- [ ] **Step 3: Commit only the preserved patch**

```bash
git -C /home/grymes/Projects/radeontune-pmfix add daemon/drivers/procfs_vram.py tests/fake_sysfs.py docs/ARCHITECTURE.md docs/PROTOCOL.md docs/SAFETY.md
git -C /home/grymes/Projects/radeontune-pmfix commit -m "fix: preserve PM-safe per-device VRAM accounting"
```

- [ ] **Step 4: Prove the worktree is clean and save the SHA in the execution notes**

Run:

```bash
git -C /home/grymes/Projects/radeontune-pmfix status --short
git -C /home/grymes/Projects/radeontune-pmfix rev-parse HEAD
```

Expected: empty status and one full SHA.

### Task 2: Integrate PM/watchdog candidates in dependency order

**Files:**
- Modify: `daemon/drivers/base.py`
- Modify: `daemon/drivers/linux_sysfs.py`
- Create: `daemon/readiness.py`
- Modify: `daemon/watchdog.py`
- Modify: `packaging/install-linux.sh`
- Modify: `tests/test_daemon_startup_asleep.py`
- Create: `tests/test_guard_readiness.py`
- Create: `tests/test_install_handover.py`
- Modify: `tests/test_evict_guard.py`
- Modify: `tests/test_headroom.py`
- Modify: `docs/SAFETY.md`

**Interfaces:**
- Consumes: `wt/t_7e19bb4d` commits `559099d` and `d53fe41`; `feat/evict-guard-pmfix` commits `172fc4f`, `ee6d18b`, `5cc4150`; Task 1 preserved SHA.
- Produces: canonical readiness/legacy-handover behavior plus reconciled device-wide eviction accounting.

- [ ] **Step 1: Write a branch-coverage assertion before integration**

Run:

```bash
test "$(git merge-base --is-ancestor 559099d d53fe41; echo $?)" = 0
git log --oneline --reverse HEAD..wt/t_7e19bb4d
git log --oneline --reverse HEAD..feat/evict-guard-pmfix
```

Expected: `559099d` is an ancestor of `d53fe41`; only `wt/t_7e19bb4d` is integrated, never `wt/t_549fa357` separately.

- [ ] **Step 2: Cherry-pick the readiness series and run its tests**

```bash
git cherry-pick 559099d d53fe41
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_guard_readiness.py tests/test_install_handover.py tests/test_daemon_startup_asleep.py tests/test_headroom.py
```

Expected: PASS. Resolve conflicts by retaining the canonical transaction/read-back rules and the candidate's bounded readiness evidence.

- [ ] **Step 3: Cherry-pick the eviction series and run its tests**

```bash
git cherry-pick 172fc4f ee6d18b 5cc4150
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_evict_guard.py tests/test_watchdog.py tests/test_pm_idle_safety.py
```

Expected: PASS; disagreement releases from the device-wide figure and an engage claim is not overridden by a release from another scope.

- [ ] **Step 4: Reconcile the preserved PM patch**

```bash
git cherry-pick "$(git -C /home/grymes/Projects/radeontune-pmfix rev-parse HEAD)"
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_evict_guard.py tests/test_pm_idle_safety.py tests/test_linux_driver.py tests/test_guard_readiness.py
```

Expected: PASS and the picked commit is exactly the preserved Task 1 commit.

### Task 3: Integrate UI and acceptance candidates without regressing current truth

**Files:**
- Modify: `client/ui/main_window.py`
- Modify: `client/ui/primitives.py`
- Modify: `client/ui/styles.qss`
- Modify: `client/ui/widgets/fan_curve_editor.py`
- Modify: `client/ui/widgets/oc_sliders.py`
- Modify: `client/ui/widgets/profile_manager.py`
- Modify: `tests/test_ui_dense_panel.py`
- Modify: `docs/ACCEPTANCE-RADEONTUNE.md`

**Interfaces:**
- Consumes: UI commit `92ae127`; acceptance commits `10f20c3`, `475dfaf`.
- Produces: rendered hierarchy fixes and an acceptance document that distinguishes awake-D0 0 RPM from runtime suspend.

- [ ] **Step 1: Integrate and verify the UI commit**

```bash
git cherry-pick 92ae127
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_ui_dense_panel.py tests/test_fan_curve_editor.py tests/test_oc_sliders.py tests/test_profile_manager.py
```

Expected: PASS and stylesheet-backed captures.

- [ ] **Step 2: Reconcile the acceptance-only candidate**

```bash
git cherry-pick 10f20c3 475dfaf
rg -n "0 RPM|awake|D0|suspend" docs/ACCEPTANCE-RADEONTUNE.md
```

Expected: the document states that 0 RPM while awake is a distinct criterion and labels which evidence copy is authoritative. If the commits are already ancestors or become empty after conflict resolution, use `git cherry-pick --skip` only after confirming the canonical text already carries both statements.

- [ ] **Step 3: Record the superseded minimal-router decision**

Run:

```bash
git diff --no-index <(git show docs/agents-minimal-code:AGENTS.md) AGENTS.md || true
```

Expected: canonical `AGENTS.md` includes the needed routing/safety boundaries. Do not cherry-pick `c7c44fd`; record it as superseded in the execution notes.

### Task 4: Rebuild and cold-walk the ICM catalog

**Files:**
- Modify: `map/CONTEXT.md`
- Modify: `map/objects/**/*.md`
- Modify: `map/processes/**/*.md`
- Modify: `map/effects/CONTEXT.md`
- Generate: `map/objects/_index.md`

**Interfaces:**
- Consumes: final canonical source locations after Tasks 1–3.
- Produces: deterministic map twins/index and a cold-walk record.

- [ ] **Step 1: Change stale universe and citations**

Update `map/CONTEXT.md` so pmfix is no longer “live awaiting integration,” and update every source citation whose line or behavior moved. Each card continues to describe only source-backed behavior.

- [ ] **Step 2: Rebuild generated map artifacts**

```bash
.venv/bin/python map/_meta/rebuild.py
cmp -s map/AGENTS.md map/CLAUDE.md
git diff --check
```

Expected: generator exits 0, twins are byte-identical, and no whitespace errors exist.

- [ ] **Step 3: Cold-walk forward and backward**

Run:

```bash
for path in AGENTS.md map/CLAUDE.md map/CONTEXT.md map/effects/CONTEXT.md map/objects/_index.md; do test -s "$path"; done
rg -n "pmfix|worktree|watchdog|guard|packaging" map
```

Expected: a new reader can route root → catalog → object → process → source, and source areas route back through effects without dead links.

- [ ] **Step 4: Commit the reconciled map**

```bash
git add map AGENTS.md
git commit -m "docs: reconcile ICM map after canonical integration"
```

### Task 5: Retire integrated worktrees and verify the canonical baseline

**Files:**
- Remove after verification: `.worktrees/t_549fa357`
- Remove after verification: `.worktrees/t_7e19bb4d`
- Remove after verification: `.worktrees/t_d0b11231`
- Remove after verification: `.worktrees/ui-acceptance-honesty`
- Remove after verification: `/home/grymes/Projects/radeontune-pmfix`

**Interfaces:**
- Consumes: merged commits and clean worktree status.
- Produces: one canonical checkout plus preserved branch refs and a passing baseline.

- [ ] **Step 1: Prove each worktree is clean and integrated**

Run:

```bash
while IFS='|' read -r path branch; do
    test -z "$(git -C "$path" status --short)"
    test -z "$(git cherry HEAD "$branch" | sed -n 's/^+.*/unintegrated/p')"
done <<'EOF'
/home/grymes/Projects/AI Projects/radeontune/.worktrees/t_549fa357|wt/t_549fa357
/home/grymes/Projects/AI Projects/radeontune/.worktrees/t_7e19bb4d|wt/t_7e19bb4d
/home/grymes/Projects/AI Projects/radeontune/.worktrees/t_d0b11231|wt/t_d0b11231
/home/grymes/Projects/AI Projects/radeontune/.worktrees/ui-acceptance-honesty|wt/t_9588f73f
/home/grymes/Projects/radeontune-pmfix|feat/pmfix-v2
EOF
```

Expected: exit 0. Cherry-picks preserve patch identity rather than ancestry, so `git cherry` is the integration check. Do not remove any path that is dirty or whose branch still contains an unintegrated patch.

- [ ] **Step 2: Remove only verified registered worktrees**

```bash
git worktree remove '.worktrees/t_549fa357'
git worktree remove '.worktrees/t_7e19bb4d'
git worktree remove '.worktrees/t_d0b11231'
git worktree remove '.worktrees/ui-acceptance-honesty'
git worktree remove '/home/grymes/Projects/radeontune-pmfix'
git worktree prune
```

Expected: each command succeeds without `--force`; branch refs remain.

- [ ] **Step 3: Run the full baseline**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git status --short
git worktree list --porcelain
```

Expected: full suite passes, only the intentionally preserved UI draft may remain untracked, and no RadeonTune project worktree exists outside the canonical managed area.
