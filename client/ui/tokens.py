"""Design tokens for the dense panel (docs/UI-REDESIGN-SPEC-2026-09-09.md sec 2).

One source of truth for every colour, type size and space step the UI uses.
Qt has no CSS custom properties, so the tokens live here as Python constants
and `build_stylesheet()` renders `styles.qss` from them: the stylesheet is a
template that consumes these names, and no widget needs to hardcode a hex
value for the shared look.

The palette is the app's own, unchanged (spec sec 0.1, owner ruling): accent
`#ff6a00`, base `#0f1115`. The only additions are the state colours the
save-acknowledgement needs (spec sec 2): a verified value must not be the
same colour as a call to action, and a failure must not be the same colour
as the primary button.

Importing this module reads nothing and starts nothing. It is constants and
string formatting.
"""

from __future__ import annotations

import os

# -- colour -----------------------------------------------------------------

BG_BASE = "#0f1115"      # window
BG_PANEL = "#171a21"     # cards
BG_SUNKEN = "#12161b"    # inputs, chart plot area
BG_RAIL = "#12141a"      # nav rail
BORDER = "#22262f"       # card and input borders
TEXT = "#e6e8ec"         # values, headings
TEXT_DIM = "#b7bcc7"     # labels, units
TEXT_FAINT = "#8a96a3"   # placeholders, section captions
ACCENT = "#ff6a00"       # selection, primary action, slider fill, curve line

#: State colours (spec sec 2). The only colour additions: the app had no
#: vocabulary for verified versus stale, so a read-back could not be told
#: apart from a request. Every state also carries a word, never colour alone.
OK = "#4ade80"           # read back and fresh
STALE = "#b7bcc7"        # read back, but old (rendered with a dashed underline)
ERR = "#f87171"          # apply failed, or the raw reason for a failure
ASLEEP = "#8a96a3"       # card suspended; the value is the last known one

#: Row/rail surface variants kept as tokens so the stylesheet is generated
#: rather than hand-edited per rule.
RAIL_ITEM = "#1f232c"
SUNKEN_DEEP = "#0a0d11"

# -- type -------------------------------------------------------------------

FONT_STACK = '"Segoe UI", "Noto Sans", sans-serif'
MONO_STACK = '"JetBrains Mono", "Consolas", "DejaVu Sans Mono", monospace'

NUM_HERO_PX = 34         # the one primary value on a card, up from 24
NUM_ROW_PX = 13          # values in key-value rows
UNIT_PX = 13             # unit beside a hero number
LABEL_PX = 11            # card titles, uppercase, +0.08em tracking
ROW_LABEL_PX = 12        # row labels
META_PX = 11             # timestamps, staleness

#: Body text never goes below this; it is metadata-only (spec sec 2).
FLOOR_PX = 11

# -- space (dense scale) ----------------------------------------------------

SPACE_1 = 4
SPACE_2 = 8
SPACE_3 = 12
SPACE_4 = 16
SPACE_5 = 24

CARD_PAD = 12            # card padding
CARD_PAD_DENSE = 8       # the Dashboard's cards hug tighter than the rest
ROW_GAP = 6              # gap between key-value rows
CARD_GAP = 8             # gap between cards
SECTION_GAP = 16         # gap between sections

#: Interactive controls keep a real hit target even where the visual row is
#: shorter: density applies to readouts, never to click targets (spec sec 2).
HIT_MIN_PX = 32

#: Fixed row height for a key-value row (spec sec 3: `KeyRow`).
KEY_ROW_PX = 23

# -- staleness --------------------------------------------------------------

#: Age at which a read-back turns stale. Never applied to an asleep card:
#: asleep is its own state, not a degraded one (spec sec 9.3).
STALE_AFTER_S = 300.0

#: How far ahead of this process's clock a read-back stamp may be and still
#: count as "just now". A stamp further in the future is not a fresh value
#: seen early: it is a moment this process cannot compare with its own, from
#: an NTP step back, a DST fall-back or a daemon whose clock runs fast, and
#: the UI must not award it the most favourable state (see
#: `primitives.Verification.from_stamp`). Small, because the daemon and the
#: view normally share a clock; two minutes absorbs a sub-second rounding
#: difference plus a little drift, and nothing like an hour.
FUTURE_STAMP_TOLERANCE_S = 120.0

#: How many tokens a placeholder uses. Never a fabricated 0 (spec sec 3).
UNKNOWN_TEXT = "--"

STYLES_TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "styles.qss")


def token_map() -> dict[str, str]:
    """Every token, by the name the stylesheet template uses."""
    return {
        "BG_BASE": BG_BASE,
        "BG_PANEL": BG_PANEL,
        "BG_SUNKEN": BG_SUNKEN,
        "BG_RAIL": BG_RAIL,
        "BORDER": BORDER,
        "TEXT": TEXT,
        "TEXT_DIM": TEXT_DIM,
        "TEXT_FAINT": TEXT_FAINT,
        "ACCENT": ACCENT,
        "OK": OK,
        "STALE": STALE,
        "ERR": ERR,
        "ASLEEP": ASLEEP,
        "RAIL_ITEM": RAIL_ITEM,
        "SUNKEN_DEEP": SUNKEN_DEEP,
        "FONT_STACK": FONT_STACK,
        "MONO_STACK": MONO_STACK,
        "SPACE_1": str(SPACE_1),
        "SPACE_2": str(SPACE_2),
        "SPACE_3": str(SPACE_3),
        "SPACE_4": str(SPACE_4),
        "SPACE_5": str(SPACE_5),
        "NUM_HERO_PX": str(NUM_HERO_PX),
        "NUM_ROW_PX": str(NUM_ROW_PX),
        "UNIT_PX": str(UNIT_PX),
        "LABEL_PX": str(LABEL_PX),
        "ROW_LABEL_PX": str(ROW_LABEL_PX),
        "META_PX": str(META_PX),
        "CARD_PAD": str(CARD_PAD),
        "CARD_PAD_DENSE": str(CARD_PAD_DENSE),
        "ROW_GAP": str(ROW_GAP),
        "CARD_GAP": str(CARD_GAP),
        "SECTION_GAP": str(SECTION_GAP),
        "HIT_MIN_PX": str(HIT_MIN_PX),
        "KEY_ROW_PX": str(KEY_ROW_PX),
    }


def render(template: str) -> str:
    """Substitute every ``{{TOKEN}}`` in `template` with its token value.

    An unknown placeholder is left verbatim rather than silently becoming an
    empty string: a typo in the stylesheet has to be visible, not a rule that
    quietly disappears.
    """
    tokens = token_map()
    out = template
    for name, value in tokens.items():
        out = out.replace("{{" + name + "}}", value)
    return out


def load_template(path: str = STYLES_TEMPLATE_PATH) -> str:
    """Read the stylesheet template. Missing file yields "" (never raises),
    matching `client.app.load_stylesheet`'s behaviour for odd installs."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def build_stylesheet(path: str = STYLES_TEMPLATE_PATH) -> str:
    """The rendered stylesheet the application applies."""
    return render(load_template(path))
