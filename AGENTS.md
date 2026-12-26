# InferTune successor app — RadeonTune agent router

RadeonTune is an AI-inference-first AMD GPU tuning application with a
privileged hardware daemon and an unprivileged desktop/CLI client.
It is the broader successor to the installed R9700-specific InferTune tuner
in `../r9700-tunerd/`. The two daemons remain distinct hardware owners until
the release handover; a shared product identity does not imply shared code.

## Start here

- Read `map/CLAUDE.md` for repository navigation.
- For the Blood `v0.0.23` rewrite lane, read `blood/CONTEXT.md` and load the `blood`, `blood-systems-linux`, and `verify-infertune-blood` skills.
- Before changing code, open `map/effects/CONTEXT.md` once that slice exists.
- Treat code and tests as authoritative; narrative documents may be stale.
- Never implement from a ghost worktree or an aspirational roadmap item
  without reconciling it into the current design and acceptance contract.

## Boundaries

- The ship hardware writer is the Rust daemon `infertuned` (`rust/`,
  protocol v1.0) — owner decision 2026-10-01. The Python `tunerd` is
  deprecated for hardware writes: legacy reference only, no new features,
  never a handover writer.
- Until the plan-8 handover is accepted, `r9700-tunerd.service` remains the
  ONLY live hardware owner on the R9700; never run `infertuned` writer-on
  beside it.
- Missing telemetry is unavailable, never zero.
- Mock, fake-sysfs, offscreen, installed-runtime, and physical-hardware proof
  are separate evidence classes.
- RadeonTune stays uninstalled until the release acceptance gates pass.

## Current product direction

Linux is the production 1.0 target. Windows remains beta until its service,
IPC, installer lifecycle, and real ADLX behavior are verified on Windows.
