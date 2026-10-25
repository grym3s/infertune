# HANDOFF 2026-10-25 — LACT 0.10.1 deep REA pass (needs a Ghidra host)

From: halo (master host). For: the agent on the host that has Ghidra.
Task type: reverse. Style: ASD-STE100-based Simplified English. Coding
standard: ponytail (smallest solution, root-cause, one runnable check).

## Goal

Run REA deep native analysis (Pass 4) on the LACT 0.10.1 binary with the
Ghidra provider. Answer the open questions below with Evidence. Append a
"Pass 4" section to `docs/research/LACT-0.10.1-PACKAGE-REVERSE-ENGINEERING-2026-10-25.md`,
commit, and push to this repo (`grym3s/infertune`, main).

## Target identity — verify before analysis

- Package: `lact-0.10.1-0.amd64.debian-13.deb`
  - SHA-256: `44f25c6e95ad6d0fb869b36ae10c593bb22b7d021cd3f1f282cc677ed883248d`
  - 3,784,048 bytes. Copy from master host:
    `/home/brian/.hermes/profiles/halo/cache/documents/doc_bec0cab31b6c_lact-0.10.1-0.amd64.debian-13.deb`
- Inner binary: `usr/bin/lact` (extract with `dpkg-deb -x`; REA rejects the
  `.deb` container itself).
  - SHA-256: `3b819579781952c0507dfb016fc285de2c27d4f24be9b08cc3b826c5d6e9036a`
  - 11,646,720 bytes. ELF64 ET_DYN x86-64, stripped, BuildID `23db8d65850898f1e5162f90297ee958393c75dd`.
  - Built with rustc 1.97.0 (2026-07-07, LLVM 22.1.6). Not cargo-auditable.
  - Mitigations: PIE, NX, Full RELRO, no stack-canary indicator.
- If either SHA-256 differs, stop and report. Do not analyze a different build.

## Hard constraints

- Static analysis only. Never install or execute `lact`/`lact daemon`.
  `lactd` is disabled on master by owner decision (2026-06-01).
- Do not modify the binary. Keep REA Evidence IDs for every claim.
- Distinguish observations, inferences, and unknowns in every answer.

## REA setup on your host

1. `npm install --global rea-agents` (6.7.0 verified; `rea doctor` must run).
2. Skill: `hermes -p <profile> skills install morluto/rea/reverse-engineer-anything --yes`
3. MCP: `hermes -p <profile> mcp add rea --command <abs-path>/rea --connect-timeout 60 --args mcp`
   — `--args` must be the LAST option or flags leak into the child.
4. Ghidra: extract Ghidra 12.1.x, install JDK 21, set `GHIDRA_INSTALL_DIR`.
   `rea doctor` must show the ghidra provider available.
5. Optional: `inspect-binary-layout` needs `REA_PWNTOOLS_PYTHON` → Python 3.12
   venv with pwntools 4.15.0 + pyelftools 0.33 + Unicorn 2.1.2.

## What Passes 1–3 already established (do not repeat)

- Transport: Unix socket `$XDG_RUNTIME_DIR/lactd.sock` (fallback
  `/run/user/<uid>/`), NDJSON framing — `read_until(b'\n')` proven at
  `0x43b93f`; server-side candidates `0x5395a0`/`0x5396a0`.
- Protocol: serde_json 1.0.150 only (no bincode/postcard/cbor). 24 Request
  variants incl. `DetachGpu`, `ReattachGpu`, `ConfirmPendingConfig`
  (`RestConfig` typo present). Responses are serde adjacently tagged.
  Daemon pushes `SignalMessage`. TCP opt-in, no default port (7357 string
  present).
- `amdgpu-sysfs-0.21.0`. fdinfo wheel-client accounting. OTLP metrics with
  `collector_address` config key.
- One binary serves GUI+CLI+daemon: `lactd.service` runs `ExecStart=lact daemon`.
- REA Evidence IDs (Pass 3): rust-binary
  `ev_c900b5eb210b2fac964413749d9c667f60bd320c09debf95080f2af0aa009aba`,
  binary-layout `ev_4a7878f394a4066cbee31711c1f1af8af1840c35ce0ed8ffcda5563410e4bbc9`,
  sections `ev_601782f16c030bfe419324c1d159c43f60c7f4b574beec1086eb4f25d0ccbebb`,
  symbols `ev_b38a7f4a5d49b900cf50fc9eee5670f30138bc53fc9a331290a5788b3fa12d8c`.

## Open questions for the Ghidra pass (answer with Evidence IDs)

1. Write-side framing: confirm the client/daemon write path is
   `serde_json::to_writer` + `\n` (symmetric with the proven read side).
2. Confirm/revert countdown: exact state machine for `ConfirmPendingConfig`
   — timeout value, storage of the pending state, revert trigger, and what
   happens if the daemon dies before confirmation.
3. `DetachGpu`/`ReattachGpu`: driver unbind/rebind sequence and safety checks.
4. PMFW fan control: which sysfs nodes, in what order, with what validation.
5. Conflict detection: how LACT detects another writer on the same card.
6. Post-resume reapply: what triggers it and what it re-writes.

## Method

1. `open_binary` on the extracted `usr/bin/lact` with the Ghidra provider.
   Expect a long cold import; the default startup deadline is 330 s
   (`update_analysis_settings`, `ghidra.startup_timeout_ms` raises it).
2. `binary_overview`, then `analyze_function` on the Pass-2 addresses above
   and on functions reached from the Request enum dispatch.
3. `trace_application_feature` per open question, seeded from the socket
   handler and the sysfs write helpers.
4. `close_binary` when done.

## Deliverable

- Pass 4 section appended to the research doc, one subsection per open
  question: answer, Evidence ID, evidence class (observation/inference),
  remaining unknowns.
- Commit message: `docs: LACT RE pass 4 — REA/Ghidra deep analysis`.
- Push to `grym3s/infertune` main. Also append a short note to the shared
  brain: `Wiki/Topics/lact-gpu-control-daemon-reverse-engineering.md`.
- DONE = all six questions answered or explicitly marked unanswerable with
  the reason. Report BLOCKED with the exact error otherwise.
