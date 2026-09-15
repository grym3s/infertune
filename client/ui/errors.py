"""Product words for a daemon failure, with the raw text kept for a details
slot.

Why this exists
---------------
The IPC bridge hands a widget `str(JsonRpcError)`, which is exactly::

    [1005] GPU 0000:c7:00.0 is runtime-suspended; wake it before mutating
    state, or pass wake=true

That string is written for someone driving the CLI. On a window it carries a
code, a PCI address and an instruction ("pass wake=true") the page has no way
to follow, so the user is told to do something they cannot do and nothing about
what to do instead (card t_204d004a, seen in the running app 2026-09-15).

A page therefore renders `describe_failure(message).copy` and hangs
`describe_failure(message).detail` on a tooltip. The rule the copy follows is
the one the rest of this UI follows: say what happened and what to do, never a
code; keep the code in the details, where a reader who wants it can find it.

The copy is deliberately *not* a translation of every daemon message: for every
error that is not the asleep case, the daemon's own sentence is already the
specific, useful one (the project writes them that way), so it is passed
through with only the `[code] ` prefix removed.
"""

from __future__ import annotations

import dataclasses
import re

from shared.protocol import ERROR_GPU_ASLEEP

#: The shape `str(JsonRpcError)` puts in front of a daemon message.
_CODE_PREFIX = re.compile(r"^\s*\[(?P<code>-?\d+)\]\s*")

#: The daemon's advice, in its own words, for a card it could not read or write
#: while suspended. A page must never print it: this UI wakes the card itself.
_WAKE_HINT = "wake=true"

#: What the user is told when the card was asleep and stayed that way. Short,
#: specific, and it says what happens next: nothing was changed, and trying
#: again is the recovery.
ASLEEP_COPY = (
    "the card is asleep and did not wake for this change - "
    "nothing was changed; try again in a moment"
)


@dataclasses.dataclass(frozen=True)
class FailureCopy:
    """One failure, as the surface will word it and as the tooltip keeps it."""

    #: What a page prints: product words, no RPC code.
    copy: str
    #: What the daemon actually said, code included, for a details/tooltip.
    detail: str
    #: The JSON-RPC code, when the daemon sent one.
    code: int | None = None

    @property
    def is_written_for_a_user(self) -> bool:
        """True when `copy` is this module's wording rather than the daemon's
        own sentence passed through."""
        return self.copy != self.detail


def split_code(message: str) -> tuple[int | None, str]:
    """A daemon error string as `(code, message-without-the-code)`.

    A string that carries no code is returned untouched, so a caller never has
    to guess whether the daemon used the `[code] ` shape.
    """
    text = (message or "").strip()
    match = _CODE_PREFIX.match(text)
    if match is None:
        return None, text
    return int(match.group("code")), text[match.end() :].strip()


def describe_failure(message: str) -> FailureCopy:
    """The product copy and the raw detail for one daemon failure message."""
    text = (message or "").strip()
    code, body = split_code(text)
    if code == ERROR_GPU_ASLEEP or _WAKE_HINT in text.lower():
        return FailureCopy(copy=ASLEEP_COPY, detail=text, code=code)
    return FailureCopy(copy=body or "no reason reported", detail=text, code=code)
