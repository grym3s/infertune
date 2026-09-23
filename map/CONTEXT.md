# RadeonTune map — how to walk it

One job: route a cold editor from a requested change to the owning source,
the first-order effects, and the evidence required to verify it.

## Inputs

- Working: the requested change and the current Git branch/worktree state.
- Reference: `AGENTS.md`, `README.md`, source code, tests, and packaging.
- Reference: `docs/PROTOCOL.md` and `docs/SAFETY.md` for rendered contracts.

Do not load the whole map. Start at `CLAUDE.md`, open one object card, then
follow only the links required by that card's Hits list.

## Universes

| Universe | Meaning here |
|---|---|
| `live` | Current code, tests, packaging, or a document reconciled to current source. |
| `leftover` | Retained historical evidence or instructions whose results are no longer current. |
| `ghost` | Aspirational, untracked, broken-worktree, or otherwise not wired into the product. |

Code wins when a narrative document disagrees. A test proves only the layer
it exercises: mock and fake-sysfs proof never become physical-card proof.

## Worktree inventory

- Registered worktrees are temporary editing surfaces, not sources of truth.
- Nine unregistered `.worktrees/t_*` snapshots had broken Git pointers. Their
  file counts and SHA-256 content were verified into the ignored
  `_archive/legacy-worktrees/` shelf on 2026-09-23; the loose originals are
  recoverable from Trash.
- Candidate behavior and commits from `radeontune-pmfix` and the candidate
  worktrees were reconciled into the canonical branch in Tasks 1–3.  Their
  retirement proof is still pending Task 5: it must resolve or record patch
  identity/ancestry with `git cherry` before any removal.  Do not treat a
  retained worktree as a live source while that gate remains open.
- Never implement directly from a ghost worktree.

## Process

1. Classify the target as `live`, `leftover`, or `ghost`.
2. Open its object card and cited source.
3. Follow the card's `Hits` and `Does not hit` boundaries, then use
   `effects/CONTEXT.md` for the first-order edit route.
4. Verify with the evidence class named by the delivery card.

## Human check

Starting from root `AGENTS.md`, confirm the requested source and its immediate
change impacts can be found with no more than two additional reads.
