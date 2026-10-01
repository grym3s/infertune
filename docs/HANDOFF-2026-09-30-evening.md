# Handoff — 2026-09-30 evening (shutdown point) — halo

## Objective
Unchanged: finish InferTune — Rust core merged with Python product, mutations proven end-to-end, plan-8 gates closed.

## Done today (all verified with printed evidence)
- heretic-context plugin (forced STATE.md checkpoint writes pausing tools at 50%/62.5% ctx) removed from plugins.enabled in ~/.hermes/profiles/heretic/config.yaml. Root cause of the ctx thrash — NOT jev pinning (older handoffs blamed jev; wrong). Plugin files kept for rollback.
- BRIEF-RECONCILE.md executed by heretic and INDEPENDENTLY verified by halo:
  1. cargo build --release ok; cargo test --release 49/49 pass.
  2. tools/verify_phase1.sh ./target/release/infertune-cli -> 11/11 PASS on live hardware.
  3. Writer-off: fresh infertuned + tools/verify_daemon.py -> 13/13 PASS.
  4. Writer-on fakes (own fake sysfs trees): apply 250 -> {applied:250, readback:250, rolled_back:false}; corrupt writer -> rolled_back:true + error; 400W -> refused "outside allowed range 210-330W", writer untouched. Writer-call log proved snapshot 300000000 handed back for rollback.
  5. cargo clippy --release: 0 errors (1 cosmetic warning).
- COMMITTED + PUSHED: main = 9676c65 "feat(rust): reconcile infertune-rs into workspace ..." (was afa8b9d). Includes tx/optimize/watchdog/gpu_metrics in infertune-core, INFERUNTD_CAP_WRITER set_power_cap path in infertuned (writer unset stays 1003), TUI crate, rust/packaging/, verify_phase1.sh, GROUND-TRUTH.md, both day's handoff docs.
- Sanctioned-writer live round-trip (direct CLI path, earlier): set-power-cap 250 -> sysfs 250000000 -> restore 300 -> 300000000, evict_guard=idle.

## OPEN ITEM #1 — full-app live mutation test: ONE-LINE FIX AWAY
Ran infertuned with INFERUNTD_CAP_WRITER=packaging/r9700-cap-writer.sh against live hardware (vLLM stopped, guard idle):
  -> {"error":"write failed: write command exited 126","rolled_back":true} and sysfs stayed 300000000.
126 = not-executable. Transaction engine behaved PERFECTLY (failed writer -> rollback, no cap change). Likely cause: git does not keep exec bit / file copied without +x. Fix:
  chmod +x rust/packaging/r9700-cap-writer.sh && git add --chmod=+x rust/packaging/r9700-cap-writer.sh && commit+push
Then re-run the same test (procedure below).

## Procedure for the live test (order matters)
1. systemctl --user stop vllm-halo-96k.service   (USER unit, no sudo needed)
2. sudo -n r9700-tunerd status -> evict_guard=idle (returns fast once VRAM frees)
3. Start daemon (terminal tool rejects &/nohup — use python Popen(start_new_session=True)):
   env INFERUNTD_CAP_WRITER=<abs path>/rust/packaging/r9700-cap-writer.sh ./rust/target/release/infertuned --socket /tmp/rt-live.sock
4. JSONL call set_power_cap {gpu:"0000:c7:00.0", power_w:250} -> expect applied+readback 250; get_state verified_at becomes ISO-8601.
5. Restore: set 300. Verify sysfs 300000000. Kill daemon.
6. systemctl --user start vllm-halo-96k.service (user's keep-loaded rule; ~5 min cold boot, poll :8012/v1/models).

## OPEN ITEM #2 — Python suite at 9676c65
Suite run was started then killed by shutdown — NO result. Re-run:
  cd radeontune && TMPDIR=/tmp QT_QPA_PLATFORM=offscreen PYTHONPATH=.venv/lib/python3.14/site-packages:. python3 -m pytest -q
Baseline afa8b9d: 1796 passed / 1 skipped. Expect same.

## Then
- Plan-8 release gates (see docs/superpowers/plans/2026-09-23-radeontune-1.0-plan-index.md), update plan ledger.
- Lane rename vllm-halo-96k.service -> honest name (it is heretic's lane on the R9700; config pointer ~/.hermes/profiles/heretic/config.yaml model.base_url http://127.0.0.1:8012/v1, context_length 114688). Rename was a queued task; touches only user unit + heretic config.

## Environment facts (still true + updated)
- vLLM lane = USER unit vllm-halo-96k (systemctl --user; sudo NOT needed, NOT in sudoers). Dying during unload is expected; heretic wedges with "waiting on provider" when it's down — start it, ~15s to 200.
- Running heretic: tmux new-session -d -s NAME -c <dir> 'heretic' (interactive ONLY, never -z); steer via tmux send-keys -l + Enter; watch: capture-pane. Ghostty on this box is --gtk-single-instance=true — second window needs --class=<unique> or it's silently swallowed.
- Idle detection: only "heretic ❯" prompt line means idle; "msg=interrupt" means busy; pane can be static for minutes during compaction/generation (hash-based watchers false-fire).
- Heretic hits agent.max_turns=150 per message; on "Iteration budget reached" just send "Continue exactly where you stopped" — state dump in the pane tells what's pending.
- heretic-context plugin NOT to be re-enabled (see above). jev stays enabled.
- sudo -n whitelist unchanged (r9700-tunerd CLI, install.sh, systemctl for r9700-tunerd.service only). Direct tee/sysfs refused.
- .venv exFAT-broken: PYTHONPATH=.venv/lib/python3.14/site-packages + system python3; TMPDIR=/tmp; never --timeout; -m client.app / -m daemon.tunerd.
- pkill: use [b]racket. Rust toolchain ~/.local/bin (1.98.1). c7 R9700 cap 210-330W default 300; c9 8060S no caps.

## Current live state at shutdown
- vllm-halo-96k STOPPED (I stopped it for the mutation window). FIRST THING TOMORROW: systemctl --user start vllm-halo-96k.service (or leave stopped until heretic needed — user's call).
- power1_cap = 300000000 (restored/default). r9700-tunerd.service active, healthy.
- No infertuned daemons left running. tmux session heretic-rust may or may not survive; heretic's work is committed, nothing lost either way.
- Halo checkpoint: ~/.hermes/profiles/halo/context-state/b0def784327d6914aa95075c.STATE.md
