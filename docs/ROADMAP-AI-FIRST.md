# RadeonTune roadmap: AI-workload first

Written 2026-09-11. Grounded in the current code (`main` @ 36af958 for the
app, and the vault's `local-model-serving` / `r9700-undervolt-characterisation`
notes for what the hardware is actually doing).

## 1. The honest assessment

RadeonTune today is a well-built **gaming overclocking utility that has been
pointed at an AI workload**. The engineering is solid, the safety model is
genuinely better than most vendor tools, and the protocol/daemon split is
right. But almost nothing in it knows that its stated subject is inference.

What exists, concretely:

| Area | Today |
|---|---|
| Controls | power cap, voltage offset, clock offset, fan mode + curve |
| GUI | Dashboard, Tuning, Fan, Profiles, Binner, Daemon pages |
| Profiles | builtin Stock/Efficiency/Balanced/Performance, user save/import/export, process-name auto-switch |
| Binner | offsets 0 → floor in steps, runs a shell command, measures power/temp/clock/busy |
| Telemetry | temp, clocks, fan RPM, power; 1-2 Hz strip charts |
| Daemon | sysfs (Linux), ADLX (Windows), mock; watchdog, crash-recovery re-apply |

### What the target workload actually is on this machine

From the vault, not from imagination:

- One **llama.cpp `b10784` router on the R9700** (`:1248`, Vulkan/RADV, no
  ROCm) serving one model at a time: `qwen3.6-35b-a3b-q4xl` (Ray) or
  `qwen3.8-27b-uncensored-q5km` (Heretic). The Strix Halo iGPU runs a separate
  Flash-Next server plus a vision helper.
- Measured decode: ~23.5 tok/s on a dense 27B Q6, ~37-38 tok/s on the
  production Heretic shape, 178 tok/s median on Ray's MoE shape.
- **-50 mV / 210 W is the adopted setting, and the entire measured gain is at
  -50 mV.** Deeper offsets are flat because the card is **power-bound**, not
  voltage-bound.
- The **voltage offset does not survive D3cold**. The power cap survives
  suspend but resets to its 300 W default on a cold boot. This is the reason
  a watcher daemon exists at all.
- Two slots can consume **29.2 GiB of 32 GB** with ~2.7 GiB free.
- A **VRAM eviction hazard** once froze the machine outright: GTT had been
  halved to 15.5 GB, smaller than a resident 17.7 GB model.
- The router depends on an **exFAT external drive** for three model files.
- **GPU monitors defeat runtime PM**, which silently invalidates any
  measurement taken with one open.

### The gaps, ranked by how much they cost an AI user

1. **The Binner's efficiency score is a proxy, and it is the wrong proxy.**
   `(mean_gfx_MHz x mean_busy%) / mean_power_W` is not throughput. The app
   cannot read one real number from the workload it is supposedly tuning,
   while a llama.cpp server sits on the same machine publishing exact token
   counters. This is the single biggest credibility gap: an AI tuning tool
   that cannot tell you tokens per joule.
2. **Nothing models power-bound vs voltage-bound.** The characterisation
   proved this is the whole story at this cap, and the app neither detects it
   nor uses it. The builtin profiles are generic gaming offsets, not products
   of the machine's own evidence.
3. **No sustained-load model.** AI inference is a 20-minute to multi-hour
   steady soak; the Binner runs ~5 s per step with no cool-down discipline,
   no repeats, and no randomisation. The vault already flags its own matrix as
   thermally confounded for exactly this reason: "randomised repeats with
   cool-down, longer soak" is listed as outstanding.
4. **No inference-server awareness.** It cannot say which model is resident,
   how much VRAM it holds, whether its files are still mounted, or whether a
   load is in flight.
5. **The safety-critical fix lives in the other repo.** The VRAM eviction
   guard, the fix for an outright machine freeze, is in `r9700-tunerd` and
   absent here.
6. **Volatility is invisible.** The UI has no concept that its own settings
   evaporate on a D3cold cycle, and no re-apply history to prove it is holding.
7. **Auto-switch keys off process names.** The useful trigger for AI is "an
   inference server is resident and under load", not "a process called X
   exists".
8. **Single-GPU blind.** Two GPUs are in the machine; a layer-split across
   both was measured at 9.75 tok/s and abandoned. The app cannot help you make
   or avoid that mistake.

For gamers the picture is much better already (sliders, fan curve, profiles,
auto-switch). The real additions there are per-game detection and an
automatic revert when a tuning proves unstable.

## 2. Product thesis

> RadeonTune should be the only tool that treats an AMD GPU as an inference
> appliance and a gaming card at once: measure real throughput per joule from
> the workload that is actually running, and hold the card in the state that
> maximises it, without ever defeating runtime PM.

Everything below serves that sentence. Anything that does not is not on the
roadmap.

## 3. Prioritised features

### Tier 1: AI-workload core (the differentiator)

| # | Feature | Why | Effort |
|---|---|---|---|
| 1.1 | **Workload sources**: pluggable adapters that report real throughput from llama.cpp `/metrics`, a vLLM endpoint, or an arbitrary command whose output is regex-parsed | Makes every number the app reports real | M |
| 1.2 | **Real tok/s and tok/J** per Binner step, prefill/decode split, persisted and used to pick the best step | The headline number an AI user wants | S |
| 1.3 | **Sustained soak mode**: long steps, enforced cool-down, randomised order, N repeats, thermal-history de-confounding | The vault's own outstanding item; turns stability claims into evidence | M |
| 1.4 | **Power-bound detection** after a sweep: "you are cap-bound, deeper offsets buy nothing, here is the shallowest offset that captures the gain" | Encodes the machine's hardest-won finding into the tool | S |
| 1.5 | **Model-resident panel**: which model, VRAM footprint, context/slots, whether its backing files are mounted | Names the router reality the user lives in | M |

### Tier 2: safety and correctness for AI

| # | Feature | Why | Effort |
|---|---|---|---|
| 2.1 | **VRAM/GTT eviction guard**, ported into this daemon | It is the fix for a hard machine freeze | M |
| 2.2 | **Headroom indicator**: live "will this model fit, how close to the freeze margin" | Prevents the freeze instead of reacting | S |
| 2.3 | **Volatility model**: show which settings are volatile to D3cold / cold boot, and the re-apply history | Explains otherwise-mysterious resets | S |
| 2.4 | **Hold-awake policy** with visible state, for load and loader windows | Stops a mid-load suspend killing a model load | S |

### Tier 3: evidence-driven profiles

| # | Feature | Why | Effort |
|---|---|---|---|
| 3.1 | **Profiles generated from measurements**, carrying their provenance, replacing hand-written constants | The builtins should be products of this machine's data | M |
| 3.2 | **Auto-switch by workload class** (inference-active / gaming-active / idle) | The trigger that actually matters | M |
| 3.3 | **Regression watch**: warn when tok/s at the adopted setting drifts from a recorded baseline | Catches a degraded mount, thermal pad, or driver regression | S |

### Tier 4: gamer parity

| # | Feature | Why | Effort |
|---|---|---|---|
| 4.1 | Per-game profiles with real app detection | The ask this app was originally built around | M |
| 4.2 | **Automatic revert on instability**, tied to driver-reset detection | Makes aggressive tuning safe to try | M |
| 4.3 | Fan curve presets per workload class, preserving 0-RPM idle | Sustained-load cooling without losing idle silence | S |

### Tier 5: platform and polish

| # | Feature | Why |
|---|---|---|
| 5.1 | Windows parity for workload adapters | ADLX driver exists; the workload half does not |
| 5.2 | Exportable efficiency report (a shareable artifact) | Evidence travels; also the best marketing the project has |
| 5.3 | Tray / mini HUD | Everyday use | 
| 5.4 | System-install uninstall script | Gap found in `ACCEPTANCE-RADEONTUNE.md`; only the user install has one |

## 4. Non-goals

- RGB, skins, vendor-store integrations.
- Frame capture or in-game overlays. Out of scope for a tuning daemon; a
  different product.
- Any write path that bypasses `tunerd`. The privilege split is the reason
  this codebase is trustworthy.
- ROCm-specific paths. This machine is Vulkan/RADV by decision.

## 5. Slice 1 (starting now)

**Deliverable:** a workload-source abstraction plus a real llama.cpp metrics
adapter, plumbed into the Binner, so a sweep records actual tokens/second and
tokens/joule per step and picks the best step on that basis.

Target files:
- `client/workload.py` (new): `WorkloadSource` base, `NullWorkload`,
  `CommandWorkload`, `LlamaCppMetricsWorkload`.
- `client/binner.py`: accept a workload source, record `tokens_per_s`,
  `tokens_per_joule`, `workload_note` per step; prefer tok/J when choosing the
  best step; persist it.
- `tests/test_workload.py` (new) and `tests/test_binner.py`: fake Prometheus
  endpoint, delta maths, unreachable-server behaviour, and the no-fabrication
  rule (a missing source reports `None`, never zero).

Behavioural check: with a fake `/metrics` counter advancing at a known rate,
a step reports that rate within tolerance, and tok/J equals tok/s divided by
mean watts; with the endpoint down, the step records `None` and says why.

Exit criterion: full suite green, no new dependency, no protocol change, and
the existing command-workload behaviour unchanged.

### Slice 1 outcome (2026-09-11)

Shipped. `client/workload.py` probes both endpoints and the Binner records
`tokens_per_s`, `prompt_tokens_per_s` and `tokens_per_joule` per step,
scoring and plotting on tok/J when it is available and labelling the proxy
when it is not.

One design change came out of checking the live servers rather than assuming:

- **`/metrics` is off on both llama.cpp servers on this machine.** They were
  not started with `--metrics`, so the R9700 router answers `400` and the
  Strix server answers `501` ("Start it with `--metrics`").
- **`/slots` works without any flags** and carries `n_prompt_tokens` and
  `next_token[].n_decoded`, which are the counters needed for both rates.

So the adapter probes `/metrics` first and falls back to `/slots`, recording
which one it used. Verified live: the Strix server on `1246` was detected via
`/slots` and reported a moving prompt rate; the R9700 router on `1248`
reported no usable endpoint and said exactly why, rather than reporting zero.

Follow-up worth doing (Tier 1.5): add `--metrics` to the llama.cpp units for
exact server-wide counters, since `/slots` counters are per-task and reset on
a task boundary.
