# Builder rules (every kanban card on the radeontune board)

**Repo location (moved 2026-09-09):** `~/AI Projects/radeontune` (was `~/src/radeontune`). The path contains a space — quote it in shell commands and in `--workspace "worktree:/home/grymes/AI Projects/radeontune"`. The installed copy the systemd unit runs is still `/opt/radeontune` and is unaffected.

1. Read `docs/ARCHITECTURE.md`, `docs/PROTOCOL.md`, `docs/SAFETY.md` before
   writing code. `shared/protocol.py` is the contract; if it is missing a
   field you need, add it there **and** document it in PROTOCOL.md in the same
   commit; never invent a parallel shape.
2. **No stubs.** No `pass` bodies, no `TODO`, no `NotImplementedError` outside
   the `BaseDriver` ABC, no placeholder screens, no hardcoded telemetry
   numbers. If a platform path cannot run here (ADLX on Windows), implement it
   fully against the documented API and test it with a fake binding; do not
   leave it empty.
3. Python: `.venv/bin/python` (PySide6, pyqtgraph, pytest, pytest-qt,
   pytest-asyncio, pyinstaller are installed). Add nothing else without
   putting it in `requirements.txt` and `pyproject.toml`.
4. Tests are part of the deliverable: `.venv/bin/python -m pytest -q tests/`
   must pass on your branch before you request review. GUI tests run with
   `QT_QPA_PLATFORM=offscreen`.
5. Hardware: never `sudo`, never open `/dev/dri/*`, never write to `/sys`.
   Linux driver code is exercised only through the fake sysfs tree in tests
   and (read-only!) discovery against the real `/sys` when a card exists.
6. Git: you are in your own worktree on your own branch. Commit with clear
   messages, one logical change per commit. Do not merge into `main`; do not
   touch other branches. Rebase onto `main` only if the card says so.
7. When done: run the suite, write the completion summary with the branch,
   final commit sha, test counts, and any deviation from the spec, then call
   `kanban_request_review` with **reviewer = forge**.
8. If the spec is wrong or ambiguous, choose the safest interpretation,
   implement it, and state the choice in the summary; do not stop.
