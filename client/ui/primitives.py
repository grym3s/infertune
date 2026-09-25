"""Shared UI primitives for the dense panel (spec sec 3).

Five widgets, and every page is assembled from them so the visual language is
inherited rather than re-specified per page:

  * `Card`          -- a titled panel that owns its own empty state;
  * `HeroValue`     -- one big number with a small unit beside it;
  * `KeyRow`        -- label left, value right, a fixed dense row height;
  * `StatusChip`    -- a dot plus a word;
  * `VerifiedValue` -- the sec 4 composite: a read-back and its proof.

`VerifiedValue` is the one that matters. The product's credibility rule is
that a value the daemon has not confirmed is never rendered as current, and
that a read-back always carries the time it was observed. This module is
where that rule lives, so every page inherits it instead of re-implementing
it (and getting it slightly wrong).

Three properties hold for everything here, and a reviewer can check them by
reading this file:

  * no timers. These widgets redraw when they are handed new data. Nothing
    here schedules anything, so nothing here can poll.
  * no device access, ever. No sensor path, no daemon call, no file read.
    They render what they are handed, which is why a stale value can be
    shown as stale instead of being silently refreshed.
  * never colour alone. Every state also carries a word: `verified`,
    `stale`, `failed`, `asleep`, `applying`, `unverified`, `disconnected`.
    Green and red at this saturation are borderline for colour-blind users.
"""

from __future__ import annotations

import datetime
import enum

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import tokens

# ---------------------------------------------------------------------------
# Verification: the sec 4 states, and only these
# ---------------------------------------------------------------------------


class VerificationState(enum.Enum):
    """The only states a tunable value may be in (spec sec 4.1-4.3).

    There is deliberately no state meaning "we think this is applied". A
    value the daemon has not confirmed is never rendered as current.
    """

    FRESH = "fresh"
    STALE = "stale"
    PENDING = "pending"
    FAILED = "failed"
    ASLEEP = "asleep"
    UNVERIFIED = "unverified"
    DISCONNECTED = "disconnected"


#: Tone per state, as a `StatusChip`/`VerifiedValue` stylesheet hook. The
#: stylesheet matches these names in a `[state="..."]` rule.
STATE_TONE: dict[VerificationState, str] = {
    VerificationState.FRESH: "ok",
    VerificationState.STALE: "stale",
    VerificationState.PENDING: "pending",
    VerificationState.FAILED: "err",
    VerificationState.ASLEEP: "asleep",
    VerificationState.UNVERIFIED: "stale",
    VerificationState.DISCONNECTED: "down",
}

#: The word every state carries. Never rely on colour alone (spec sec 2).
STATE_WORD: dict[VerificationState, str] = {
    VerificationState.FRESH: "verified",
    VerificationState.STALE: "stale",
    VerificationState.PENDING: "applying",
    VerificationState.FAILED: "failed",
    VerificationState.ASLEEP: "asleep",
    VerificationState.UNVERIFIED: "unverified",
    VerificationState.DISCONNECTED: "disconnected",
}


def parse_stamp(stamp: str | None) -> datetime.datetime | None:
    """Parse a verification stamp into a LOCAL, naive datetime, or None.

    The convention every stamp on screen shares, and the one this function
    exists to enforce: a stamp is rendered in local time. The daemon's own
    stamps are ISO 8601 local time, written by whoever read the value back
    from the device (see `shared.protocol.verification_stamp`), so a naive
    stamp is taken as local. A stamp that carries an offset is the same idea
    in a different shape (a saved profile's `created` is UTC-aware), so it is
    converted to local rather than rendered verbatim: rendering it verbatim
    beside a device read-back made one sentence name a moment in local time
    and the next name the same moment in UTC.

    An unparseable stamp returns None, and the caller then shows the stamp
    verbatim while claiming no freshness (never inventing an age for it).
    """
    if not stamp or not isinstance(stamp, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        # astimezone() with no argument converts to this machine's local
        # zone; the naive projection is the same clock reading the daemon's
        # own stamps carry.
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def stamp_hhmm(stamp: str | None) -> str | None:
    """The `HH:MM` part of a verification stamp, in LOCAL time, or None.

    Local for every stamp, whatever offset it was written with, so two
    timestamps on one page are always on the same clock (see `parse_stamp`).
    """
    parsed = parse_stamp(stamp)
    return parsed.strftime("%H:%M") if parsed is not None else None


def human_age(age_s: float) -> str:
    """An age in words: "just now", "14 min ago", "2 h ago".

    Words rather than a bare timestamp, because "14 min ago" answers the
    question and a second clock reading makes the reader do arithmetic
    (spec sec 4.3).
    """
    if age_s < 45.0:
        return "just now"
    if age_s < 90.0:
        return "1 min ago"
    minutes = int(round(age_s / 60.0))
    if age_s < 3600.0:
        return f"{minutes} min ago"
    hours = int(round(age_s / 3600.0))
    if hours < 24:
        return f"{hours} h ago"
    return f"{int(round(age_s / 86400.0))} d ago"


def human_span(seconds: float) -> str:
    """A gap in words, with no direction: "40 s", "14 min", "1 h".

    `human_age` answers "how long ago", which is the wrong words for a stamp
    that sits in the future: the sentence needs to say how big the
    discrepancy is, not call it an age (see `Verification.from_stamp`).
    """
    if seconds < 90.0:
        return f"{int(round(seconds))} s"
    if seconds < 3600.0:
        return f"{int(round(seconds / 60.0))} min"
    if seconds < 86400.0:
        return f"{int(round(seconds / 3600.0))} h"
    return f"{int(round(seconds / 86400.0))} d"


class Verification:
    """One value's proof, as a display record.

    `state` is the sec 4 state, `text` is the line to render under the value
    (always carrying a word), and `detail` carries the raw reason on a
    failure, unwrapped, because the raw reason is what makes a bug report
    possible. `age_s` is the age in seconds when it is known.

    This is the one named seam the spec asks for (sec 4.5): a single object
    that a future verification-ledger would construct instead, replacing one
    factory and no call sites.
    """

    __slots__ = ("state", "text", "detail", "age_s", "stamp")

    def __init__(
        self,
        state: VerificationState,
        text: str,
        *,
        detail: str = "",
        age_s: float | None = None,
        stamp: str | None = None,
    ):
        self.state = state
        self.text = text
        self.detail = detail
        self.age_s = age_s
        self.stamp = stamp

    @property
    def tone(self) -> str:
        return STATE_TONE[self.state]

    @property
    def word(self) -> str:
        return STATE_WORD[self.state]

    @property
    def is_verified(self) -> bool:
        """True only for a fresh read-back. Nothing else counts as current."""
        return self.state is VerificationState.FRESH

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Verification({self.state.value!r}, {self.text!r})"

    # -- the factories, one per state ---------------------------------------

    @classmethod
    def disconnected(cls) -> "Verification":
        """No daemon, so nothing can have been read back."""
        return cls(
            VerificationState.DISCONNECTED,
            "disconnected: no daemon to read this back",
        )

    @classmethod
    def pending(cls, requested: str = "") -> "Verification":
        """A request went out and nothing has come back yet."""
        suffix = f" ({requested})" if requested else ""
        return cls(VerificationState.PENDING, f"applying...{suffix}")

    @classmethod
    def failed(cls, reason: str) -> "Verification":
        """Apply failed, with the raw reason, never "something went wrong"."""
        text = reason.strip() or "failed with no reason reported"
        return cls(VerificationState.FAILED, f"failed: {text}", detail=text)

    @classmethod
    def unverified(cls) -> "Verification":
        """A value with no verification stamp at all (spec sec 4.1): shown as
        unverified rather than as current, which is the honest degradation."""
        return cls(VerificationState.UNVERIFIED, "unverified: no read-back time")

    @classmethod
    def asleep(cls, stamp: str | None, *, age_s: float | None = None) -> "Verification":
        """The card is suspended. A non-alarming state: the product working."""
        when = stamp_hhmm(stamp) or stamp
        if when and age_s is not None:
            return cls(
                VerificationState.ASLEEP,
                f"card asleep - last verified {human_age(age_s)}",
                age_s=age_s,
                stamp=stamp,
            )
        if when:
            return cls(
                VerificationState.ASLEEP,
                f"card asleep - last verified {when}",
                stamp=stamp,
            )
        return cls(VerificationState.ASLEEP, "card asleep - no read-back yet")

    @classmethod
    def asleep_stopped(cls, text: str) -> "Verification":
        """The card is asleep and the thing it would have measured is not
        running: a state the page can state rather than a reading it lacks.

        Same non-alarming ASLEEP tone as `asleep()` - nothing failed here, the
        product is working - but the words come from the caller, because only
        the caller knows what is stopped (a fan whose table is with the
        firmware, for instance), and "card asleep - last verified ..." would
        describe a reading that was never taken.
        """
        return cls(VerificationState.ASLEEP, text)

    @classmethod
    def from_stamp(
        cls,
        stamp: str | None,
        *,
        now: datetime.datetime | None = None,
        asleep: bool = False,
        stale_after_s: float = tokens.STALE_AFTER_S,
    ) -> "Verification":
        """The one resolution path from a stamp to a display state.

        `stale_after_s` is never applied to an asleep card: asleep is its own
        state, not a degraded one (spec sec 9.3).

        Two stamps resolve to UNVERIFIED rather than FRESH, because neither
        carries evidence that the value is current and freshness is the one
        state that may not be awarded on a guess:

          * a stamp that will not parse at all: the raw string is named and
            no age is invented, but claiming "verified" for it would assert
            a freshness nothing in the payload supports;
          * a stamp further ahead of this process's clock than
            `tokens.FUTURE_STAMP_TOLERANCE_S`: the moment it names cannot be
            compared with ours, so the value cannot be shown current. The
            future age is named rather than clamped to zero, because a clamp
            renders the least-evidenced case in the most favourable state.
        """
        if not stamp:
            if asleep:
                return cls.asleep(None)
            return cls.unverified()

        parsed = parse_stamp(stamp)
        if parsed is None:
            # Unparseable: the raw stamp, verbatim, and no age. Unverified,
            # not fresh: there is no evidence here of when this was read.
            if asleep:
                return cls.asleep(stamp)
            return cls(
                VerificationState.UNVERIFIED,
                f"unverified: {stamp!r} is not a read-back time",
                stamp=stamp,
            )

        reference = now or datetime.datetime.now()
        age_s = (reference - parsed).total_seconds()

        if age_s < -tokens.FUTURE_STAMP_TOLERANCE_S:
            # Ahead of our clock: an NTP step back, a DST fall-back, or a
            # daemon whose clock runs fast. The read-back may be genuine, but
            # its moment cannot be compared with ours, so it is shown as an
            # anomaly that names the gap instead of as a green value.
            if asleep:
                return cls.asleep(stamp)
            return cls(
                VerificationState.UNVERIFIED,
                f"unverified: read-back time is {human_span(-age_s)} in the future",
                age_s=age_s,
                stamp=stamp,
            )

        age_s = max(0.0, age_s)

        if asleep:
            return cls.asleep(stamp, age_s=age_s)
        if age_s > stale_after_s:
            return cls(
                VerificationState.STALE,
                f"last verified {human_age(age_s)}",
                age_s=age_s,
                stamp=stamp,
            )
        return cls(
            VerificationState.FRESH,
            f"verified {parsed.strftime('%H:%M')}",
            age_s=age_s,
            stamp=stamp,
        )


# ---------------------------------------------------------------------------
# The primitives
# ---------------------------------------------------------------------------


def repolish(widget: QWidget) -> None:
    """Re-apply the stylesheet after a dynamic property changed, so a
    `[state="..."]` rule takes effect at runtime."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


class Card(QFrame):
    """A titled panel: `BG_PANEL`, one pixel `BORDER`, radius 8, token padding.

    The card owns its own empty state. When it has no data it renders dash
    placeholders and stays exactly where it is: it never collapses and never
    hides. That behaviour is copied from the disconnected reference capture,
    where a sleeping card is the normal case rather than the error case, so a
    card that vanished when it had nothing to say would take the layout's
    meaning with it.
    """

    def __init__(self, title: str, *, dense: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Card")
        self.setProperty("dense", "true" if dense else "false")
        pad = tokens.CARD_PAD_DENSE if dense else tokens.CARD_PAD
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(tokens.ROW_GAP if dense else tokens.SPACE_2)

        self.title_label = QLabel(title.upper())
        self.title_label.setObjectName("CardTitle")
        layout.addWidget(self.title_label)

        #: Where a page puts the card's content.
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(tokens.ROW_GAP)
        layout.addLayout(self.body)

        self.note_label = QLabel("")
        self.note_label.setObjectName("CardNote")
        self.note_label.setWordWrap(True)
        self.note_label.setVisible(False)
        layout.addWidget(self.note_label)

    def set_note(self, text: str) -> None:
        """A one-line explanation under the card's content. Empty hides it."""
        self.note_label.setText(text)
        self.note_label.setVisible(bool(text))


class HeroValue(QWidget):
    """A card's single primary readout: a big number, a small unit beside it,
    and the word for what the number measures under it.

    Size encodes importance (spec sec 1): number large, unit small beside it.
    An absent value renders the dash placeholder rather than a 0, and an
    optional slim bar carries the gauge look only where a bounded range
    exists.

    `label` is the semantic caption. It is not decoration: three unlabeled
    numbers on one row say what each value is and nothing about what it
    measures, and a bare temperature is ambiguous on a card that reports
    junction, edge and memory sensors. A hero whose number needs a word to be
    readable passes it here rather than leaving the reader to infer it from
    position (spec sec 6).
    """

    def __init__(
        self,
        unit: str = "",
        *,
        label: str = "",
        minimum: float = 0.0,
        maximum: float = 0.0,
        with_bar: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.unit = unit
        self._min = minimum
        self._max = maximum

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(tokens.SPACE_1)
        self.value_label = QLabel(tokens.UNKNOWN_TEXT)
        self.value_label.setObjectName("HeroNumber")
        self.value_label.setProperty("numeric", "true")
        self.unit_label = QLabel(unit)
        self.unit_label.setObjectName("HeroUnit")
        row.addWidget(self.value_label)
        row.addWidget(self.unit_label, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch(1)
        layout.addLayout(row)

        self.caption = QLabel(label)
        self.caption.setObjectName("HeroLabel")
        self.caption.setVisible(bool(label))
        layout.addWidget(self.caption)

        self.bar: QProgressBar | None = None
        if with_bar:
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setTextVisible(False)
            bar.setFixedHeight(5)
            bar.setValue(0)
            self.bar = bar
            layout.addWidget(bar)

        #: The proof is the last line of every hero, so the three heroes on a
        #: page read in the same order (number, what it measures, the gauge if
        #: it has one, then when it was read back).
        self.verification_label = QLabel("")
        self.verification_label.setObjectName("VerificationLine")
        self.verification_label.setWordWrap(True)
        layout.addWidget(self.verification_label)

    def caption_text(self) -> str:
        """The caption naming what this number measures ("" when unlabelled)."""
        return self.caption.text()

    def text(self) -> str:
        """Exactly what the number is showing right now, unit excluded."""
        return self.value_label.text()

    def set_value(self, value: float | None, *, decimals: int = 1) -> None:
        """Render `value`, or the dash placeholder when it is None."""
        self.unit_label.setVisible(True)
        if value is None:
            self.value_label.setText(tokens.UNKNOWN_TEXT)
            if self.bar is not None:
                self.bar.setValue(0)
            return
        self.value_label.setText(f"{value:.{decimals}f}")
        if self.bar is not None:
            span = self._max - self._min
            frac = 0.0 if span <= 0 else (value - self._min) / span
            frac = max(0.0, min(1.0, frac))
            self.bar.setValue(int(round(frac * 1000)))

    def set_state_text(self, text: str) -> None:
        """Render a *stated state* in place of the number, e.g. `stopped`.

        Some things this page knows are not measurements: on this card the fan
        is stopped whenever the card is asleep and the fan table is with the
        firmware, and that is a fact about the power state rather than a
        reading of 0 rpm. Showing it as the dash placeholder would make it
        indistinguishable from "nothing was read", which is the defect this
        exists to fix, and showing a numeral would claim a measurement that
        did not happen.

        The unit goes with the number: a state word is not measured in rpm, so
        the unit is hidden until the next `set_value` (which always restores
        it, so a tile cannot get stuck unit-less).
        """
        self.value_label.setText(text)
        self.unit_label.setVisible(False)
        if self.bar is not None:
            self.bar.setValue(0)

    def set_verification(self, verification: Verification) -> None:
        """Render the sec 4 treatment for this value."""
        self.verification_label.setText(verification.text)
        self.setProperty("state", verification.state.value)
        repolish(self)


class KeyRow(QWidget):
    """Label left, value right, stretch between, a fixed dense row height.

    The workhorse: scannable as a column of values, which is what makes the
    panel read at a glance rather than as prose.
    """

    def __init__(
        self,
        label: str,
        unit: str = "",
        *,
        title: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.unit = unit
        self.setFixedHeight(tokens.KEY_ROW_PX)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_2)

        self.label = QLabel(label)
        self.label.setObjectName("RowLabel")
        self.value_label = QLabel(tokens.UNKNOWN_TEXT)
        self.value_label.setObjectName("RowValue")
        self.value_label.setProperty("numeric", "true")
        if title:
            self.setToolTip(title)
        layout.addWidget(self.label)
        layout.addStretch(1)
        layout.addWidget(self.value_label)

    def text(self) -> str:
        return self.value_label.text()

    def set_text(self, text: str) -> None:
        """Render a value that is already formatted (a mode name, a unit the
        caller owns). `None` still becomes the dash placeholder, so an absent
        value never renders as an empty string."""
        self.value_label.setText(tokens.UNKNOWN_TEXT if text is None else str(text))

    def set_value(self, value: float | None, *, decimals: int = 0) -> None:
        if value is None:
            self.value_label.setText(tokens.UNKNOWN_TEXT)
            return
        suffix = f" {self.unit}" if self.unit else ""
        self.value_label.setText(f"{value:.{decimals}f}{suffix}")


class StatusChip(QWidget):
    """A dot plus a word, as in the reference panel's `watcher` chips.

    The dot carries the tone colour and the label carries the word, so the
    chip is still readable without colour vision.
    """

    _DOT_PX = 8

    def __init__(self, text: str = "", *, tone: str = "unknown", parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(tokens.SPACE_1)

        self.dot = QLabel()
        self.dot.setObjectName("ChipDot")
        self.dot.setFixedSize(self._DOT_PX, self._DOT_PX)

        self.label = QLabel(text)
        self.label.setObjectName("ChipLabel")

        layout.addWidget(self.dot)
        layout.addWidget(self.label)
        self.set_text(text)
        self.set_tone(tone)

    def set_text(self, text: str) -> None:
        self.label.setText(text)
        if text:
            self.setAccessibleName(text)
            self.setAccessibleDescription(f"Status: {text}")
            self.dot.setAccessibleName("Status indicator")
            self.dot.setAccessibleDescription(f"Status: {text}")
        else:
            self.setAccessibleName("")
            self.setAccessibleDescription("")
            self.dot.setAccessibleName("")
            self.dot.setAccessibleDescription("")

    def text(self) -> str:
        return self.label.text()

    def set_tone(self, tone: str) -> None:
        """Set the chip's stylesheet tone; the label keeps its own word."""
        for widget in (self, self.dot, self.label):
            widget.setProperty("tone", tone)
            repolish(widget)


class VerifiedValue(QWidget):
    """A read-back value and its proof, in one line pair (spec sec 3/4).

    This is a contract rather than a visual style: the value shown is the one
    the daemon read back, and the line under it says when, or says plainly
    that the daemon has not confirmed it. The acknowledgement form is

        Saved. Read back: power cap = 210 W at 15:04.

    and on failure the raw reason, unwrapped. Neither is a toast and neither
    lives in the status bar: an acknowledgement that auto-dismisses cannot be
    re-read, and a person who looks away for four seconds has lost the
    receipt, so the line is inline in the card that owns the control and
    persists until the next apply on that control.
    """

    def __init__(
        self,
        label: str,
        unit: str = "",
        *,
        decimals: int = 0,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.unit = unit
        self.decimals = decimals

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.row = KeyRow(label, unit)
        self.verification_label = QLabel("")
        self.verification_label.setObjectName("VerificationLine")
        self.verification_label.setWordWrap(True)
        layout.addWidget(self.row)
        layout.addWidget(self.verification_label)

    def text(self) -> str:
        return self.row.text()

    def verification_text(self) -> str:
        return self.verification_label.text()

    def set_value(self, value: float | None) -> None:
        self.row.set_value(value, decimals=self.decimals)

    def set_verification(self, verification: Verification) -> None:
        self.verification_label.setText(verification.text)
        self.setProperty("state", verification.state.value)
        repolish(self)

    def acknowledge(self, field: str, verification: Verification) -> str:
        """Render the acknowledgement line for a successful apply.

        The value is the one this widget's own row is showing right now, read
        here rather than taken from the caller: the receipt and the value above
        it cannot disagree, because there is one source for both. (The row's
        text comes from `set_value`, and callers pass that from the daemon's
        read-back, never from the requested value: if the request was 220 W
        and the device reports 210 W, the row says 210 W and so does this
        line, which is the whole point.)
        """
        return acknowledgement_line(field, self.row.text(), verification.stamp, verification)


def acknowledgement_line(field: str, value_text: str, stamp: str | None, verification: Verification) -> str:
    """Compose the spec's acknowledgement sentence (sec 4.3).

        Saved. Read back: power cap = 210 W at 15:04.

    `value_text` must be a value the device read back: this sentence says
    "Read back:", so a caller with nothing but its own request, or a value a
    store operation echoed back, is claiming a provenance it does not have
    and must word its own sentence instead. The widget-level callers bind
    that value to the row they render (`_ControlRow.acknowledge`,
    `VerifiedValue.acknowledge`), so the number cannot be supplied from
    outside.

    When there is no stamp the sentence omits the time rather than inventing
    one, and says the value is unverified, so the line can never claim a
    read-back that did not happen.
    """
    when = stamp_hhmm(stamp)
    if verification.state is VerificationState.FAILED:
        return f"Apply failed: {verification.detail or 'no reason reported'}"
    if when is None:
        return f"Saved. Read back: {field} = {value_text} (read-back time not reported)"
    return f"Saved. Read back: {field} = {value_text} at {when}"
