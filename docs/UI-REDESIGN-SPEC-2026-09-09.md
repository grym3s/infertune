# InferTune UI redesign: design spec

> Historical design input, preserved for provenance. The approved RadeonTune
> 1.0 design is [`docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`](superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md).
> The implemented navigation is five pages: Dashboard, Tuning, Fan, Workload,
> and Daemon. Current UI acceptance steps and scale captures are in
> [`docs/acceptance/ui/README.md`](acceptance/ui/README.md).

Vale (UI/UX). 2026-09-09. Written against the real tree at `b0cbbc6`
(`feat/pm-safe-vram-and-model-discovery`), not from the brief alone.

Scope: design tokens and primitives, Dashboard and Fan layouts, the save
acknowledgement, and the nine-to-five page collapse. This is a spec for `ray`
or `halo` to build. No production code here.

---

## 0. Two corrections to the brief before anything is built

**0.1 The palette is not the same. The brief's core premise is wrong.**

The brief says the target palette "is the same palette RadeonTune already uses,
so this is a re-layout and not a rebrand". Measured in the tree:

| Token | App today (`client/ui/styles.qss`) | Brief / target |
|---|---|---|
| Accent | `#ff6a00` (15 occurrences) | `#ff5c1a` |
| Base | `#0f1115` | `#0b0d10` |

`#ff5c1a` does not appear anywhere in the codebase. So "the palette stays"
and "match the target" are in conflict, and somebody has to choose.

**My recommendation: keep `#ff6a00` and `#0f1115`.** The owner asked for
density and big readouts, not for a different orange. The two accents are four
units apart in hue and nobody will see the difference next to a re-layout. This
also honours the hard constraint as the owner stated it. If the owner actually
wants the target's exact hex, that is a one-line token change later and should
be a separate decision, not smuggled in with a layout change.

**Everything below uses the app's existing values.**

**0.2 Read-back already exists. The gap is time, not read-back.**

The brief implies acknowledgement is mostly missing. What is actually in the
tree:

- `client/ui/widgets/oc_sliders.py:79,124,131`: a live `read-back: {value} {unit}`
  label per tunable, updated from daemon state.
- `client/ui/widgets/fan_curve_editor.py:111`: `applied(GpuState)` carries the
  read-back state.
- `client/ui/widgets/profile_manager.py:6`: documented as only ever displaying
  a daemon-confirmed read-back.
- `client/ui/widgets/binner_page.py:312`: `Saved profile {name!r}.` This is the
  one real offender, a bare "Saved" with no read-back.

So the architecture is already right and mostly implemented. **The missing
element is `at 15:04`**, the moment of verification, and therefore the ability
to show staleness at all. `GpuState` (`shared/protocol.py:559`) has no
timestamp field; `ApplyResult` at `:744` does have `timestamp: str | None`.

**This is the critical path.** No amount of layout work delivers requirement 3
without a verification time attached to each read-back value. See section 4.1.

---

## 1. Why the owner prefers the other panel

Comparing `/tmp/design-target.png` against `/tmp/app-now2.png`, the difference
is not styling. It is **what the screen is spending itself on**.

The Fan page spends roughly 75% of its area on a fan-curve chart with ten
labelled Y gridlines, eleven X gridlines, and axis titles, all chrome for a
curve with five control points. The actual state of the card appears nowhere.
The status bar says `connected`; the page says `Curve valid`. Neither is a
number.

The target panel spends its area on **values**: six cards, each a large number
with a small unit and a small label, and a tight key-value list under it. One
screen answers "what is the card doing".

Three decisions make the target read the way it does:

1. **Size encodes importance.** Number large, unit small beside it, label small
   above. The eye lands on values, never on chrome.
2. **Rows are label-left / value-right with a hairline gap**, roughly 23 px
   apart. Scannable as a column of values.
3. **Cards group by concept** (POWER, THERMALS, CLOCKS, RUNTIME PM), so the
   whole card can be one honest unit, including when it has nothing to say.

And the single most important thing in that capture, which I would keep
deliberately: **the target was captured disconnected**, and it is still legible.
Every value shows a dash placeholder, the header says `discovering...`, and a
red dot says `API: Failed to fetch`. It does not collapse, it does not lie, and
it does not hide. That is the behaviour this product needs, because a sleeping
card is the normal case, not the error case.

---

## 2. Design tokens

Qt has no CSS custom properties. Tokens are a Python module of constants that
generates the QSS, so there is one source of truth and no raw hex in widgets.

```
client/ui/tokens.py     # the constants + a build_stylesheet() -> str
client/ui/styles.qss    # becomes a template consuming those names
```

### Colour (unchanged from today, see section 0.1)

| Token | Value | Use |
|---|---|---|
| `BG_BASE` | `#0f1115` | window |
| `BG_PANEL` | `#171a21` | cards |
| `BG_SUNKEN` | `#12161b` | inputs, chart plot area |
| `BG_RAIL` | `#12141a` | nav rail |
| `BORDER` | `#22262f` | card and input borders |
| `TEXT` | `#e6e8ec` | values, headings |
| `TEXT_DIM` | `#b7bcc7` | labels, units |
| `TEXT_FAINT` | `#8a96a3` | placeholders, section captions |
| `ACCENT` | `#ff6a00` | selection, primary action, slider fill |

**State colours are new, and the only additions.** Required by section 4;
currently the app has no vocabulary for verified vs stale.

| Token | Value | Meaning |
|---|---|---|
| `OK` | `#4ade80` | read back and fresh |
| `STALE` | `#b7bcc7` + dashed underline | last verified some time ago |
| `ERR` | `#f87171` | apply failed |
| `ASLEEP` | `#8a96a3` | card suspended, value is last known |

Note `ERR` is red, distinct from `ACCENT` orange. Today `oc_sliders.py:82`
uses `#ff6a00` for its error label, which is the same colour as the primary
button. An error must never share a colour with a call to action.

Never rely on colour alone. Every state also carries a word (`verified`,
`stale`, `failed`, `asleep`). Green/red at this saturation on `#0f1115` is
borderline for colour-blind users and mandatory-fails if it is the only signal.

### Type

Existing `numeric` property already marks monospace values, so keep it.

| Token | Size / weight | Use |
|---|---|---|
| `NUM_HERO` | 34 px / 700 mono | the one primary value on a card |
| `NUM_ROW` | 13 px / 500 mono | values in key-value rows |
| `UNIT` | 13 px / 400 | unit beside a hero number, `TEXT_DIM` |
| `LABEL` | 11 px / 600, `+0.08em` tracking, uppercase | card titles, `TEXT_FAINT` |
| `ROW_LABEL` | 12 px / 400 | row labels, `TEXT_DIM` |
| `META` | 11 px / 400 | timestamps, staleness |

`NUM_HERO` at 34 px is up from today's 24 px (`telemetry_hud.py:362`). That
single change does most of the work the owner asked for.

Body text never below 11 px, and 11 px only for metadata.

### Space: dense scale

`4 / 8 / 12 / 16 / 24`. Card padding `12`. Row gap `6`. Card gap `8`.
Section gap `16`. Today's pages use Qt defaults, which is where the air comes
from.

Targets: interactive controls keep a 32 px minimum hit height even where the
visual row is shorter. Density applies to readouts, never to click targets.

---

## 3. Shared primitives

Five widgets. Every page is assembled from these, so the language is inherited
rather than re-specified per page.

**`Card(title, *, dense=False)`**: `BG_PANEL`, 1 px `BORDER`, radius 8,
padding 12. `LABEL` title. Owns its own empty state: when it has no data it
shows dash placeholders, never collapses or hides. This is the behaviour
copied from the disconnected target capture.

**`HeroValue(value, unit, *, state)`**: `NUM_HERO` number, `UNIT` unit
baseline-aligned to its right. Optional 5 px progress bar under it (already
exists in `telemetry_hud`). `state` drives the verification treatment from
section 4.

**`KeyRow(label, value, *, state)`**: `ROW_LABEL` left, `NUM_ROW` right,
stretch between. Fixed 23 px row height. The workhorse.

**`StatusChip(text, *, tone)`**: dot + label, as in the target's `watcher` /
`API: Failed to fetch` chips. Tones map to the state colours.

**`VerifiedValue`**: the section 4 composite. Not a visual style, a contract.

All five are pure widgets with no timers and no device access. They render what
they are handed. This is enforceable in review: **a `grep` for `QTimer` in
`client/ui/` that touches a device read is a failed review.**

---

## 4. The save acknowledgement, designed so it cannot lie

This is requirement 3, and it is the part of the spec I would defend hardest.

### 4.1 Prerequisite: values must carry their verification time

**Blocking.** `GpuState` (`shared/protocol.py:559`) has no timestamp. Without
one the UI cannot tell fresh from stale, and every staleness rule below is
undeliverable. `ApplyResult` (`:744`) already has `timestamp: str | None`, so
the pattern exists.

Needed: each read-back value reaches the UI with the time it was observed.
Either a `verified_at` on `GpuState`, or a parallel map of
`field -> verified_at`. **That is a protocol decision, not a UI decision.**
`ray`/`halo` should choose the shape and say which they chose.

Until it exists, the UI must show every value as **unverified**, not as current.
That is the honest degradation, and it is also a visible reason to finish the
protocol change.

### 4.2 Four states, and only four

Every tunable value on every page is in exactly one:

| State | Display | Meaning |
|---|---|---|
| **Verified** | value, `OK` dot, `verified 15:04` | read back from the device |
| **Stale** | value, dashed underline, `last verified 14 min ago` | read back, but old |
| **Pending** | previous value dimmed, `applying...` | request sent, nothing back |
| **Failed** | previous value, `ERR` dot, raw reason | apply failed |

There is no fifth state meaning "we think this is applied". **A value the
daemon has not confirmed is never rendered as current.** That is the product's
credibility rule expressed as a UI invariant.

### 4.3 The acknowledgement line

On success, in the card, next to the control that was changed, not a toast and
not the status bar:

```
● Saved. Read back: power cap = 210 W at 15:04.
```

Composed as: `Saved. Read back: {field} = {value} {unit} at {HH:MM}.` The value
is the daemon's read-back, never the requested value. If the request was 220 W
and the device reports 210 W, this line says **210 W**, and because it says
what the device reports rather than what was asked, the disagreement is visible
instead of hidden. That is the whole point.

On failure, the raw reason, unwrapped:

```
● Apply failed: write to power1_cap returned EACCES (permission denied).
```

Never "Something went wrong". The raw reason is what makes a bug report
possible.

On stale:

```
power cap  210 W  last verified 14 min ago
```

Dashed underline on the value. Age in words, not a bare timestamp: "14 min ago"
answers the question, "14:50" makes the reader do arithmetic.

Asleep is a distinct, non-alarming case:

```
power cap  210 W  card asleep · last verified 6 min ago
```

The card being asleep is the product working. It must never look like an error.

### 4.4 Where the line lives

Inline in the card that owns the control. Persistent until the next apply on
that control. An acknowledgement that auto-dismisses cannot be re-read, and a
person who looks away for four seconds has lost the receipt.

`binner_page.py:312` (`Saved profile {name!r}.`) is the one place that must
change to carry a read-back.

### 4.5 The seam

Per the brief, `shared/ledger.py` is on `feat/verification-ledger` and not on
`main`. Do **not** reimplement it. Render the acknowledgement from the apply
path's own read-back and leave one named seam, a single function that returns
the display record for a field, so wiring the ledger later replaces one
implementation and no call sites. **Never a second acknowledgement channel that
can disagree with the ledger.**

---

## 5. Dashboard layout

Three columns at `>=1100 px`, two below, one below `760 px`. Cards are the
section 3 primitive; the grid reflows, cards never shrink their type.

```
┌──────────────────────────────────────────────────────────────┐
│ ● Radeon AI PRO R9700            [● daemon 0.1.0] [● asleep] │  header, 48px
├──────────────────┬──────────────────┬────────────────────────┤
│ POWER            │ THERMALS         │ CLOCKS & VOLTAGE       │
│                  │                  │                        │
│  186 W           │  61 °C junction  │  2410 MHz              │
│  ▁▁▁▁▁▃▃▃▅▅      │                  │                        │
│  cap      210 W  │  edge      48 °C │  mclk        1218 MHz  │
│  range 0-260 W   │  memory    54 °C │  busy           72 %   │
│                  │  fan         38 %│  VDDGFX       -25 mV   │
├──────────────────┴──────────────────┼────────────────────────┤
│ LIVE TRACE                          │ RUNTIME PM             │
│ (samples only while the card awake) │  status    suspended   │
│                                     │  asleep     69 % ▓▓▓░  │
│  ▁▂▃▅▃▂▁▁▁▁▁▁▁▁▁▁▁▁▁  [gap: asleep] │  power_state      D3   │
│                                     │  control        auto   │
└─────────────────────────────────────┴────────────────────────┘
```

Specific decisions:

- **One hero number per card.** Power draw, junction temp, core clock.
  Everything else is a `KeyRow`. Three hero numbers on screen, not nine.
- **The live trace shows its gaps.** When the card sleeps there are no samples,
  so the trace must render a visible gap labelled `asleep`, never interpolate
  across it. An interpolated line would be the UI inventing data, the same
  offence as displaying an unverified value.
- **Runtime PM gets the asleep percentage as a first-class readout.** The
  measured 69% is the product's headline claim and currently appears in no UI.
  Put it on the Dashboard.
- Header carries daemon version and a sleep-state chip, replacing the bottom
  status bar's `tunerd pid=601420 v0.1.0 (amdgpu)`, which is developer
  vocabulary in the most permanent slot on screen.

## 6. Fan layout

The inversion from `/tmp/app-now2.png`: state first, curve second, chart chrome
last.

```
┌──────────────────────────────────────────────────────────────┐
│ FAN                                                          │
│                                                              │
│   38 %              1240 rpm         61 °C junction          │
│   ● verified 15:04  ● verified 15:04                         │
│                                                              │
│   mode     [ auto ▾ ]        curve   5 points · valid        │
├──────────────────────────────────────────────────────────────┤
│ CURVE                                                        │
│   100 ┤                                    ●                 │
│       │                            ●                         │
│    50 ┤                   ●                                  │
│       │         ●                                            │
│     0 ┤ ●                                                    │
│       └────┬────┬────┬────┬────┬────                         │
│           30   50   65   80   90  °C                         │
│                                                              │
│   [ Apply ]  [ Revert ]   Reset to firmware                  │
│   ● Saved. Read back: fan curve = 5 points at 15:04.         │
└──────────────────────────────────────────────────────────────┘
```

Specific decisions:

- **Current fan state is the first thing on the page.** Today it is absent
  entirely: the page shows a curve and the word `Curve valid`, and never says
  how fast the fan is actually turning.
- **Chart chrome cut hard.** Five Y labels down to two (0/50/100), X labels only
  at the actual control points, axis titles removed, with `%` and `°C` moved
  onto the tick labels. The chart keeps its meaning and loses about half its
  area.
- **Chart sits in `BG_SUNKEN`**, not pure black. The current near-black plot
  area is the highest-contrast region on screen and pulls the eye to chrome.
- **Curve line takes `ACCENT`, not green.** Green now means verified (section
  2). One meaning per colour.
- **Apply row is left-aligned and sized to content.** Today three equal-width
  buttons span the full width and `Reset to firmware`, the most destructive, is
  as prominent as `Apply`. `Reset to firmware` becomes a text button.
- The acknowledgement line sits directly under the buttons that produced it.

## 7. Nine pages into five

Per issue #9. What each collapse means for layout:

| New page | Absorbs | How |
|---|---|---|
| **Dashboard** | Dashboard | Section 5 |
| **Tuning** | Tuning + Profiles | Sliders first; Profiles becomes a save/load bar at the top of the same page. A profile is a named set of these values, so it belongs beside them, not one nav click away. |
| **Fan** | Fan | Section 6 |
| **Workload** | Binner + Headroom + Models | Three cards on one page: `MODELS` (discovered, VRAM), `HEADROOM` (what fits), `BINNER` (measured bins + profile save). They are one question, "what can this card run", asked three ways. |
| **Daemon** | Daemon + Sleep | Sleep is daemon behaviour, not a separate concept. `RUNTIME PM` card + `SERVICE` card on one page. |

Do not restyle Profiles, Binner, Models, Headroom, or Sleep as standalone pages.
They are being deleted as pages.

**Ordering note:** the brief says build Dashboard and Fan first, which is right
because those are what the owner judged. But Tuning is where section 4's
acknowledgement gets its real workout, three tunables each with its own
verification state. Build Dashboard and Fan for acceptance, then Tuning to prove
the acknowledgement pattern before Workload and Daemon inherit it.

---

## 8. Historical review list (superseded by current acceptance procedure)

Per the brief's verification rules, and these are the owner-facing artefact.

Render offscreen through the real `MainWindow` and the app's own stylesheet
loader, select pages through the app's own navigation API, then **open each PNG
with vision and describe what is there**. A file listing is not verification.

Captures required, before and after, per page:

1. Dashboard, daemon connected, card awake
2. Dashboard, **card asleep**, the normal case, must be legible and calm
3. Dashboard, **daemon disconnected**, every value a dash, nothing collapsed
4. Fan, verified state after an apply, acknowledgement line visible
5. Fan, **failed apply**, raw reason visible
6. Fan, **stale value** past the threshold, age shown
7. Narrow window (`760 px`) and wide (`1400 px`), any page

States 2, 3, 5 and 6 are the ones that matter. A pretty connected screenshot
proves nothing. The product's whole claim is about what happens when the card is
asleep.

Also required:

- 945 tests stay green. Never weaken an assertion to pass a restyle.
- `grep -rn "QTimer" client/ui/` shows no timer that reads a device attribute.
  State this explicitly in the PR body.
- Confirm the asleep percentage after the change. If it moves off roughly 69%,
  the UI is polling and the change is wrong regardless of how it looks.

## 9. Open questions for the owner

1. **Palette (0.1):** keep `#ff6a00`, or move to the target's `#ff5c1a`? I
   recommend keeping. Needs a decision before tokens are written.
2. **Verification timestamp (4.1):** `verified_at` on `GpuState`, or a parallel
   map? Blocking for requirement 3. `ray`/`halo` to propose, owner to confirm
   the protocol change.
3. **Stale threshold:** what age turns a value stale? I suggest 5 minutes for an
   awake card, and never for an asleep one, because asleep is its own state and
   not a degraded one.

## 10. What this spec does not cover

- No production code. Build goes to `ray` or `halo`.
- I did not run the app. Layouts are specified from `/tmp/design-target.png`,
  `/tmp/app-now2.png`, and the source. No offscreen render was produced.
- Motion, focus-visible styling, and keyboard traversal are unspecified and need
  a second pass.
- The `feat/ui-dense-panel` branch exists with no commits ahead of `main`. I did
  not investigate what it was for. Whoever builds should check before branching
  over that name.
