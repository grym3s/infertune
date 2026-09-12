"""The verification ledger: an append-only record of what the device was told
and what it read back.

The project's one irreducible claim is that a setting is never reported as
taking effect unless it was read back from the device. This module is the
record of those readings, and the rule it encodes is that verification is an
EVENT, not a poll. A record is appended when something happens (an apply, a
wake from D3cold, an explicit user verify); it is never refreshed on a timer.

Why that rule is not decorative, because the opposite is the design's fatal
flaw: proving a setting took effect requires reading the device, reading the
device wakes it from runtime suspend, and leaving the card able to sleep is
the whole point of the product. A ledger that polled to stay fresh would keep
the card awake in order to prove the card is allowed to sleep. So this module
never reads a device attribute and never runs anything on a timer. It stores
values handed to it, in the order they happened, and derives the rest.

A verification record has five fields, no more:

- ``attribute``  the device attribute the event touched, as a string.
- ``requested``  the value that was written.
- ``readback``   the value read back from the device, or None when the read
                 was not possible. Unknown is None plus a reason; it is never
                 a fabricated zero.
- ``verdict``    one of ``verified``, ``failed`` or ``stale``.
- ``timestamp``  the monotonic clock reading at which the device was read.

There is deliberately no ``value_written`` field. It can only diverge from
``requested`` when our own code transforms the value, which is a bug, not a
state worth persisting. Firmware clamping is visible in ``readback``, which is
the whole point of the field. There is no GPU or driver identity per row
either: both are session-scoped, so they live in one header record per session.

There is no ``unverified`` verdict, because unverified is the absence of a
record, not a state. Age is a property of the reading, not a field on the
record: it is derived from ``timestamp`` against the clock at the moment you
ask, so nothing about a record goes out of date and nothing has to be
rewritten. Because the age comes from the monotonic clock (the one clock that
does not step under the ledger's feet, and does not move when the card
suspend-resumes), the clock is injectable and a test advances it instead of
sleeping.

``timestamp`` is therefore a monotonic reading, not a wall-clock one. The
header anchors the session in real time with an ISO-8601 ``created`` plus the
monotonic reading it was taken at (``created_monotonic``), so a reader can map
any record onto wall-clock time as ``created + (timestamp - created_monotonic)``.

Storage is append-only JSONL: one header record first, then one JSON object
per line per verification event. Reading back tolerates a truncated final line
(a crash in the middle of an append) by dropping it and reporting the count
rather than raising.

The measurement method's blind spots belong on the REPORT, not in every
record: they are a property of how a number was measured, and they change when
the measurement changes. See ``MeasurementMethod`` and ``VRAM_BLIND_SPOT_NOTE``.

This module is pure storage plus derivation. It imports no timing construct
that can fire on its own, no concurrency module, and nothing from the daemon
or the client, so no code path in it can read a device attribute on a timer.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import time
import typing
import uuid

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

#: The ledger schema this module reads and writes. A file that declares any
#: other version is refused rather than guessed at.
SCHEMA_VERSION = 1

#: The two kinds of line a ledger file may hold. ``header`` appears exactly
#: once per session and only as the first record; ``event`` is a verification.
RECORD_KIND_HEADER = "header"
RECORD_KIND_EVENT = "event"

#: The verdict enum, exactly three values. There is no ``unverified``: it would
#: be the absence of a record, and inventing a state for it would let a caller
#: report a setting as "not checked" when the honest answer is that nothing was
#: ever read.
VERDICT_VERIFIED = "verified"
VERDICT_FAILED = "failed"
VERDICT_STALE = "stale"
VERDICTS: tuple[str, ...] = (VERDICT_VERIFIED, VERDICT_FAILED, VERDICT_STALE)

#: The five record fields, in the order they are written. There is no sixth.
RECORD_FIELDS: tuple[str, ...] = (
    "attribute",
    "requested",
    "readback",
    "verdict",
    "timestamp",
)

#: A reading is current only at the instant it was taken. Once the clock moves
#: past the record's timestamp, the verdict shown is ``stale`` with the age of
#: the last verification, because the device may have been changed by anything
#: in between. Callers that want a grace window pass ``stale_after_s``.
DEFAULT_STALE_AFTER_S = 0.0

#: Two floats within this relative tolerance are the same reading, so a value
#: that survives a float print round trip is not reported as a firmware
#: divergence. Anything larger than representation noise is a real difference
#: and classifies as failed.
FLOAT_MATCH_TOLERANCE = 1e-9

#: The injectable clock: either a monotonic reading, or a callable that returns
#: one. Tests pass a callable (the watchdog's own pattern) so advancing time is
#: an assignment rather than a sleep, and nothing depends on the real clock.
Clock = typing.Union[float, typing.Callable[[], float]]

#: The table columns a CLI or GUI renderer should show for a session report.
#: Declared here so the renderers and the report never disagree about them.
REPORT_COLUMNS: tuple[str, ...] = (
    "attribute",
    "verdict",
    "requested",
    "readback",
    "age_s",
    "note",
)

#: The VRAM measurement's blind spot, stated once per report. The eviction
#: guard's source is DRM fdinfo, which cannot see clients that allocate through
#: the KFD (ROCm) interface: those expose no ``drm-`` fields at all, so a live
#: ROCm workload is missing from the total. This is a property of the method
#: and it changes when the method changes, so it belongs on the report and not
#: on every record.
VRAM_BLIND_SPOT_NOTE = (
    "The VRAM source reads DRM fdinfo only. It cannot see clients that"
    " allocate through the KFD (ROCm) interface, because those expose no"
    " drm- fields. A live ROCm workload is therefore missing from the total,"
    " so treat the VRAM figure as a floor rather than a total."
)

#: The measurement source the blind-spot note describes.
VRAM_SOURCE = "DRM fdinfo, read per open DRM file descriptor"

#: The individual disclosures behind VRAM_BLIND_SPOT_NOTE, so a renderer can
#: list them without parsing the prose.
VRAM_BLIND_SPOTS: tuple[str, ...] = (
    "ROCm/KFD clients expose no drm- fields, so their VRAM use is invisible"
    " to the fdinfo source",
)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class LedgerError(Exception):
    """Base class for every ledger refusal. The message is the reason."""


class LedgerFormatError(LedgerError):
    """A ledger line is structurally wrong: not a header where one is due, a
    record with the wrong field set, or a value of the wrong type."""


class SchemaVersionError(LedgerError):
    """The ledger declares a schema version this module cannot read."""


# ---------------------------------------------------------------------------
# Session identity (header-scoped, never per row)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class GpuIdentity:
    """Which GPU a session ran against.

    Every field is optional because a real reading can be genuinely
    unavailable; when it is, ``reason`` says why, and no field is invented.
    This lives in the session header, not on each verification record.
    """

    pci_id: str | None = None
    name: str | None = None
    vram_total_bytes: int | None = None
    reason: str | None = None

    @classmethod
    def unknown(cls, reason: str) -> "GpuIdentity":
        """An identity that could not be read, with the reason it could not."""
        return cls(reason=reason)

    def is_known(self) -> bool:
        """True when at least one identity field was actually read."""
        return any(
            value is not None
            for value in (self.pci_id, self.name, self.vram_total_bytes)
        )

    def display(self) -> str | None:
        """A short human string, or None when nothing was read."""
        parts = [str(part) for part in (self.pci_id, self.name) if part]
        if parts:
            return " ".join(parts)
        return None

    def to_dict(self) -> dict[str, typing.Any]:
        """This identity as a plain, JSON-serialisable dict."""
        return {
            "pci_id": self.pci_id,
            "name": self.name,
            "vram_total_bytes": self.vram_total_bytes,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, typing.Any] | None) -> "GpuIdentity":
        """Read an identity back, tolerating a missing or partial dict."""
        if not isinstance(data, dict):
            return cls.unknown("the session header carried no GPU identity")
        return cls(
            pci_id=_optional_str(data.get("pci_id")),
            name=_optional_str(data.get("name")),
            vram_total_bytes=_optional_int(data.get("vram_total_bytes")),
            reason=_optional_str(data.get("reason")),
        )


@dataclasses.dataclass(frozen=True)
class DriverIdentity:
    """Which driver a session ran against. Same honesty rules as GpuIdentity."""

    name: str | None = None
    version: str | None = None
    reason: str | None = None

    @classmethod
    def unknown(cls, reason: str) -> "DriverIdentity":
        """An identity that could not be read, with the reason it could not."""
        return cls(reason=reason)

    def is_known(self) -> bool:
        """True when at least one identity field was actually read."""
        return any(value is not None for value in (self.name, self.version))

    def display(self) -> str | None:
        """A short human string, or None when nothing was read."""
        parts = [str(part) for part in (self.name, self.version) if part]
        if parts:
            return " ".join(parts)
        return None

    def to_dict(self) -> dict[str, typing.Any]:
        """This identity as a plain, JSON-serialisable dict."""
        return {"name": self.name, "version": self.version, "reason": self.reason}

    @classmethod
    def from_dict(cls, data: dict[str, typing.Any] | None) -> "DriverIdentity":
        """Read an identity back, tolerating a missing or partial dict."""
        if not isinstance(data, dict):
            return cls.unknown("the session header carried no driver identity")
        return cls(
            name=_optional_str(data.get("name")),
            version=_optional_str(data.get("version")),
            reason=_optional_str(data.get("reason")),
        )


@dataclasses.dataclass(frozen=True)
class LedgerHeader:
    """The one header record a session starts with.

    Session id, both identities, the schema version and the creation time are
    session-scoped facts, so they are stated here once instead of being
    repeated (and eventually contradicted) on every verification row.
    """

    session_id: str
    created: str
    schema_version: int = SCHEMA_VERSION
    created_monotonic: float | None = None
    gpu: GpuIdentity = dataclasses.field(default_factory=GpuIdentity)
    driver: DriverIdentity = dataclasses.field(default_factory=DriverIdentity)

    def to_dict(self) -> dict[str, typing.Any]:
        """This header as a plain, JSON-serialisable dict."""
        return {
            "record": RECORD_KIND_HEADER,
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "created": self.created,
            "created_monotonic": self.created_monotonic,
            "gpu": self.gpu.to_dict(),
            "driver": self.driver.to_dict(),
        }


# ---------------------------------------------------------------------------
# The five-field verification record
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class VerificationRecord:
    """One verification event: what was requested and what came back.

    The five fields are the entire record. ``readback`` is None when the device
    could not be read, and the verdict for such an event is ``stale`` (the
    previous reading is no longer trustworthy) rather than a fabricated value.
    """

    attribute: str
    requested: typing.Any
    readback: typing.Any
    verdict: str
    timestamp: float

    def __post_init__(self) -> None:
        if not isinstance(self.attribute, str) or not self.attribute.strip():
            raise LedgerFormatError("a record's attribute must be a non-empty string")
        if self.verdict not in VERDICTS:
            raise LedgerFormatError(
                f"verdict {self.verdict!r} is not one of {list(VERDICTS)};"
                " there is no 'unverified', because unverified is the absence"
                " of a record and not a state"
            )
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, (int, float)):
            raise LedgerFormatError(
                f"timestamp {self.timestamp!r} must be a monotonic clock reading"
            )

    def to_dict(self) -> dict[str, typing.Any]:
        """This record as a plain dict with exactly the five fields, in order."""
        return {
            "attribute": self.attribute,
            "requested": self.requested,
            "readback": self.readback,
            "verdict": self.verdict,
            "timestamp": float(self.timestamp),
        }

    def to_json(self) -> str:
        """This record as one JSONL line body (no trailing newline)."""
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, typing.Any]) -> "VerificationRecord":
        """Read a record back, refusing anything that is not exactly five fields.

        A sixth field is a schema change, and a missing field is a truncated or
        hand-edited line. Both are refusals, because silently ignoring either
        would let two different writer versions share one file and disagree
        without anyone noticing.
        """
        if not isinstance(data, dict):
            raise LedgerFormatError(f"a record line must be a JSON object, got {type(data).__name__}")
        missing = [name for name in RECORD_FIELDS if name not in data]
        extra = [name for name in data if name not in RECORD_FIELDS]
        if missing or extra:
            raise LedgerFormatError(
                f"a record must carry exactly {list(RECORD_FIELDS)};"
                f" missing {missing}, unexpected {extra}"
            )
        return cls(
            attribute=data["attribute"],
            requested=data["requested"],
            readback=data["readback"],
            verdict=data["verdict"],
            timestamp=data["timestamp"],
        )


# ---------------------------------------------------------------------------
# What reading back gives you
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class LedgerRead:
    """The result of reading a ledger file.

    ``header`` is None only when there was no readable header: an absent file,
    an empty one, or a file whose only line was truncated mid-append. A header
    that is present but structurally wrong raises instead, because that is a
    format fault and not a missing session.

    ``dropped_lines`` counts every line that could not be parsed.
    ``truncated_final_line`` is True when the final line was one of them, which
    is the benign crash-mid-append case; when it is False and the count is
    above zero, the file has corruption inside it rather than at its tail.
    """

    header: LedgerHeader | None
    records: tuple[VerificationRecord, ...]
    dropped_lines: int = 0
    truncated_final_line: bool = False
    reason: str | None = None

    def is_empty(self) -> bool:
        """True when there is no header, and therefore no session to report."""
        return self.header is None


# ---------------------------------------------------------------------------
# The report a renderer consumes
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MeasurementMethod:
    """How a number in this report was measured, and what that method cannot see.

    Held on the report, not on a record: a blind spot is a property of the
    measurement, so it applies to every reading the method produced and it
    stops applying the day the method changes.
    """

    source: str
    blind_spots: tuple[str, ...]
    note: str

    def to_dict(self) -> dict[str, typing.Any]:
        """This method description as a plain, JSON-serialisable dict."""
        return {
            "source": self.source,
            "blind_spots": list(self.blind_spots),
            "note": self.note,
        }


@dataclasses.dataclass(frozen=True)
class VerificationRow:
    """One attribute's line in a session report.

    ``verdict`` is the verdict in force right now: the last event's verdict
    while the reading is current, and ``stale`` once the clock has moved past
    it. ``last_verdict`` is what the event itself concluded, so a renderer can
    show both "verified at the time" and "no longer current, N seconds old".
    ``age_s`` is derived here and never stored on a record. When a value is
    unknown, ``note`` says why and the value is None.
    """

    attribute: str
    verdict: str
    last_verdict: str | None
    requested: typing.Any
    readback: typing.Any
    age_s: float | None
    note: str | None = None

    def to_dict(self) -> dict[str, typing.Any]:
        """This row as a plain, JSON-serialisable dict, for a CLI table renderer."""
        return {
            "attribute": self.attribute,
            "verdict": self.verdict,
            "last_verdict": self.last_verdict,
            "requested": self.requested,
            "readback": self.readback,
            "age_s": self.age_s,
            "note": self.note,
        }


@dataclasses.dataclass(frozen=True)
class SessionReport:
    """A whole session summarised into the pass/fail structure a table renders.

    ``outcome`` answers a narrow question: did the most recent verification of
    every attribute in this session read back what was requested? It is "pass"
    when every one did, "fail" when any did not (a failed readback, or an event
    that could not read the device at all), and None when there are no records,
    because an empty session is not a pass and must not be reported as one.

    ``verdict`` on each row answers the other question: is that reading current
    right now? ``outcome`` is deliberately computed from the recorded event
    verdicts rather than from freshness, so a session that verified everything
    and then sat idle still reports pass while every row honestly shows stale.
    """

    session_id: str | None
    schema_version: int | None
    gpu: str | None
    driver: str | None
    identity_note: str | None
    outcome: str | None
    outcome_reason: str
    rows: tuple[VerificationRow, ...]
    verified: int
    failed: int
    stale: int
    dropped_lines: int
    truncated_final_line: bool
    measurement: MeasurementMethod

    @staticmethod
    def columns() -> tuple[str, ...]:
        """The table columns a renderer should show, in order."""
        return REPORT_COLUMNS

    def to_dict(self) -> dict[str, typing.Any]:
        """This report as a plain, JSON-serialisable dict.

        This is the shape ``infertune record export`` and any future GUI render,
        so a table built from a live session and a table built from an exported
        file are the same table.
        """
        return {
            "session_id": self.session_id,
            "schema_version": self.schema_version,
            "gpu": self.gpu,
            "driver": self.driver,
            "identity_note": self.identity_note,
            "outcome": self.outcome,
            "outcome_reason": self.outcome_reason,
            "verified": self.verified,
            "failed": self.failed,
            "stale": self.stale,
            "dropped_lines": self.dropped_lines,
            "truncated_final_line": self.truncated_final_line,
            "columns": list(REPORT_COLUMNS),
            "rows": [row.to_dict() for row in self.rows],
            "measurement": self.measurement.to_dict(),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _optional_str(value: typing.Any) -> str | None:
    """The value as a string, or None when it is missing or not a string."""
    if isinstance(value, str):
        return value
    return None


def _optional_int(value: typing.Any) -> int | None:
    """The value as an int, or None when it is missing or not an int."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _clock(now: Clock | None) -> float:
    """The monotonic clock reading to use: the injected one, or the real one.

    Injectable so a test advances a fake clock instead of sleeping, and so no
    test depends on what this machine happens to be doing. Accepts either a
    reading or a zero-argument callable that returns one.
    """
    if now is None:
        return time.monotonic()
    if callable(now):
        return float(now())
    return float(now)


def _wall_stamp(wall_now: datetime.datetime | str | None) -> str:
    """The session's wall-clock creation time as an ISO-8601 UTC string."""
    if wall_now is None:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()
    if isinstance(wall_now, datetime.datetime):
        return wall_now.astimezone(datetime.timezone.utc).isoformat()
    return str(wall_now)


def _values_match(requested: typing.Any, readback: typing.Any) -> bool:
    """True when a readback is the same reading as the request.

    Numbers compare numerically, with FLOAT_MATCH_TOLERANCE absorbing only
    print round-trip noise; a bool is compared by identity so True never equals
    1. Everything else compares by equality.
    """
    if isinstance(requested, bool) or isinstance(readback, bool):
        return requested is readback
    if isinstance(requested, (int, float)) and isinstance(readback, (int, float)):
        if requested == readback:
            return True
        span = max(abs(float(requested)), abs(float(readback)), 1.0)
        return abs(float(requested) - float(readback)) <= span * FLOAT_MATCH_TOLERANCE
    return requested == readback


def _append_line(target: pathlib.Path, payload: dict[str, typing.Any]) -> None:
    """Append one JSON object as a line. This is the only write in this module."""
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(line)


def _first_header_line(target: pathlib.Path) -> str | None:
    """The first non-blank line of a ledger file, or None when there is none."""
    if not target.exists():
        return None
    for line in target.read_text(encoding="utf-8").splitlines():
        if line.strip():
            return line
    return None


def _require_header(target: pathlib.Path) -> LedgerHeader:
    """The header of an existing session, or a refusal explaining why not."""
    if not target.exists():
        raise LedgerError(
            f"no ledger file at {target}: append the session header before a"
            " verification event, one header record per session"
        )
    first_line = _first_header_line(target)
    if first_line is None:
        raise LedgerError(
            f"the ledger file at {target} is empty: append the session header"
            " before a verification event"
        )
    try:
        data = json.loads(first_line)
    except json.JSONDecodeError as exc:
        raise LedgerError(
            f"the first line of {target} is not readable as JSON ({exc.msg}), so"
            " it cannot be the session header; the ledger may need a fresh session"
        ) from exc
    return _header_from_dict(data)


def _header_from_dict(data: typing.Any) -> LedgerHeader:
    """Validate a parsed header line into a LedgerHeader, or refuse it."""
    if not isinstance(data, dict):
        raise LedgerFormatError(
            f"the first ledger line must be a header object, got {type(data).__name__}"
        )
    if data.get("record") != RECORD_KIND_HEADER:
        raise LedgerFormatError(
            f"the first ledger line must be a {RECORD_KIND_HEADER!r} record, got"
            f" record={data.get('record')!r}; one header record comes first"
        )
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise LedgerFormatError(
            f"the session header must declare an integer schema_version, got {version!r}"
        )
    if version != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"the ledger declares schema version {version}, and this build reads"
            f" version {SCHEMA_VERSION}; refusing to guess at its meaning"
        )
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise LedgerFormatError(
            f"the session header must carry a non-empty session_id, got {session_id!r}"
        )
    created = data.get("created")
    if not isinstance(created, str) or not created.strip():
        raise LedgerFormatError(
            f"the session header must carry a created timestamp, got {created!r}"
        )
    created_monotonic = data.get("created_monotonic")
    if isinstance(created_monotonic, bool) or not isinstance(created_monotonic, (int, float)):
        created_monotonic = None
    return LedgerHeader(
        session_id=session_id,
        created=created,
        schema_version=version,
        created_monotonic=None if created_monotonic is None else float(created_monotonic),
        gpu=GpuIdentity.from_dict(data.get("gpu")),
        driver=DriverIdentity.from_dict(data.get("driver")),
    )


def _identity_note(header: LedgerHeader) -> str | None:
    """Why an identity is missing, or None when both were read."""
    missing: list[str] = []
    if not header.gpu.is_known():
        missing.append(f"GPU ({header.gpu.reason or 'no reason recorded'})")
    if not header.driver.is_known():
        missing.append(f"driver ({header.driver.reason or 'no reason recorded'})")
    if not missing:
        return None
    return "identity not read for this session: " + ", ".join(missing)


# ---------------------------------------------------------------------------
# Public API: append a verification event
# ---------------------------------------------------------------------------


def classify(requested: typing.Any, readback: typing.Any) -> str | None:
    """The verdict a readback earns, or None when there is nothing to compare.

    ``verified`` when the device read back what was requested, ``failed`` when
    it read back something else (a firmware clamp, or a write that did not
    land), and None when either side is unknown. None is not a verdict: the
    caller must decide, because the ledger will not invent a fifth state for
    "I could not tell".
    """
    if requested is None or readback is None:
        return None
    if _values_match(requested, readback):
        return VERDICT_VERIFIED
    return VERDICT_FAILED


def append_header(
    path: str | pathlib.Path,
    *,
    gpu: GpuIdentity | None = None,
    driver: DriverIdentity | None = None,
    session_id: str | None = None,
    now: Clock | None = None,
    wall_now: str | datetime.datetime | None = None,
) -> LedgerHeader:
    """Write the session header, which is the first and only header line.

    Refuses to write a second header into a file that already holds a session:
    one header per session, and the ledger is append-only, so a new session
    means a new file. Session id and creation time default to a fresh uuid4 and
    the current UTC time; the monotonic reading comes from the injectable clock.
    """
    target = pathlib.Path(path)
    if _first_header_line(target) is not None:
        raise LedgerError(
            f"the ledger file at {target} already holds a session; one header"
            " record per session, and the ledger is append-only, so start a new file"
        )
    header = LedgerHeader(
        session_id=session_id or uuid.uuid4().hex,
        created=_wall_stamp(wall_now),
        schema_version=SCHEMA_VERSION,
        created_monotonic=_clock(now),
        gpu=gpu if gpu is not None else GpuIdentity.unknown("no GPU identity was supplied"),
        driver=driver if driver is not None else DriverIdentity.unknown("no driver identity was supplied"),
    )
    _append_line(target, header.to_dict())
    return header


def append_verification(
    path: str | pathlib.Path,
    *,
    attribute: str,
    requested: typing.Any,
    readback: typing.Any,
    verdict: str | None = None,
    now: Clock | None = None,
) -> VerificationRecord:
    """Append one verification event. This is the only way a record is created.

    There is no poll entry point and no refresh: a record exists because
    something happened. When ``verdict`` is omitted it is derived from the
    readback, which needs both sides; a readback that could not be taken must
    be stated explicitly as ``VERDICT_STALE`` rather than left for the ledger
    to guess at.
    """
    target = pathlib.Path(path)
    _require_header(target)
    if verdict is None:
        verdict = classify(requested, readback)
        if verdict is None:
            raise LedgerError(
                f"cannot classify a verdict for {attribute!r} without both a"
                " requested and a readback value; when the device could not be"
                " read, append the stale verdict (VERDICT_STALE) explicitly"
            )
    record = VerificationRecord(
        attribute=attribute,
        requested=requested,
        readback=readback,
        verdict=verdict,
        timestamp=_clock(now),
    )
    _append_line(target, record.to_dict())
    return record


# ---------------------------------------------------------------------------
# Public API: read the records back
# ---------------------------------------------------------------------------


def read_records(path: str | pathlib.Path) -> LedgerRead:
    """Read a session back, tolerating a crash in the middle of an append.

    A line that will not parse is dropped and counted rather than raised: a
    process can die between writing half a line and the newline that ends it,
    and a ledger that refused to open after that would lose every reading
    before it. The header is a different matter, because without it there is no
    session identity at all: a header line that is present but wrong raises.
    """
    target = pathlib.Path(path)
    if not target.exists():
        return LedgerRead(
            header=None,
            records=(),
            reason=f"no ledger file at {target}",
        )

    raw_lines = target.read_text(encoding="utf-8").split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    non_blank = [index for index, line in enumerate(raw_lines) if line.strip()]
    if not non_blank:
        return LedgerRead(
            header=None,
            records=(),
            reason=f"the ledger file at {target} is empty, so there is no session header",
        )

    last_index = non_blank[-1]
    first_index = non_blank[0]
    dropped = 0
    truncated_final = False
    header: LedgerHeader | None = None
    records: list[VerificationRecord] = []

    for index, line in enumerate(raw_lines):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            dropped += 1
            if index == last_index:
                truncated_final = True
                continue
            if index == first_index:
                raise LedgerFormatError(
                    f"line {index + 1} of {target} is not readable as JSON and"
                    " it is the first line, so it cannot be the session header"
                )
            continue
        if header is None:
            header = _header_from_dict(data)
            continue
        records.append(VerificationRecord.from_dict(data))

    if header is None:
        return LedgerRead(
            header=None,
            records=(),
            dropped_lines=dropped,
            truncated_final_line=truncated_final,
            reason=(
                f"the ledger file at {target} has no header record; its only"
                " line was truncated, so the session identity is unknown"
            ),
        )

    return LedgerRead(
        header=header,
        records=tuple(records),
        dropped_lines=dropped,
        truncated_final_line=truncated_final,
    )


# ---------------------------------------------------------------------------
# Public API: summarise a session
# ---------------------------------------------------------------------------


def _last_by_attribute(
    records: tuple[VerificationRecord, ...],
) -> dict[str, VerificationRecord]:
    """The most recent record for each attribute, in first-seen key order.

    The ledger is append-only, so the last line for an attribute is the newest
    one and it wins. A later record never rewrites an earlier one; this is a
    read-time view, not an edit.
    """
    latest: dict[str, VerificationRecord] = {}
    for record in records:
        latest[record.attribute] = record
    return latest


def _ordered_attributes(
    latest: dict[str, VerificationRecord],
    attributes: typing.Sequence[str] | None,
) -> list[str]:
    """The attributes to report, first-seen order, with any requested ones first.

    An attribute asked for but never recorded is still reported (as stale, with
    a reason), and an attribute recorded but not asked for is appended rather
    than silently dropped, so no reading disappears from a report.
    """
    ordered: list[str] = []
    if attributes is not None:
        for attribute in attributes:
            if attribute not in ordered:
                ordered.append(attribute)
    for attribute in latest:
        if attribute not in ordered:
            ordered.append(attribute)
    return ordered


def summarise(
    path: str | pathlib.Path,
    *,
    attributes: typing.Sequence[str] | None = None,
    now: Clock | None = None,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> SessionReport:
    """Summarise a session into the pass/fail structure a table renderer reads.

    The clock is injected so age is derived, never slept for, and the age is
    computed here and nowhere else: it is a property of the reading against the
    clock now, not a field on the record. Advancing the clock changes only what
    this function reports (stale, with a larger age); it never appends a record
    and never reads a device, which is the whole point.
    """
    read = read_records(path)
    clock = _clock(now)
    latest = _last_by_attribute(read.records)

    rows: list[VerificationRow] = []
    for attribute in _ordered_attributes(latest, attributes):
        record = latest.get(attribute)
        if record is None:
            rows.append(
                VerificationRow(
                    attribute=attribute,
                    verdict=VERDICT_STALE,
                    last_verdict=None,
                    requested=None,
                    readback=None,
                    age_s=None,
                    note="no verification record for this attribute, so nothing was read back",
                )
            )
            continue
        age = clock - record.timestamp
        note: str | None = None
        if age < 0.0:
            note = (
                "the clock reads earlier than the record's timestamp, so the age"
                " is reported as zero rather than a negative duration"
            )
            age = 0.0
        verdict = record.verdict
        if age > stale_after_s:
            verdict = VERDICT_STALE
        rows.append(
            VerificationRow(
                attribute=attribute,
                verdict=verdict,
                last_verdict=record.verdict,
                requested=record.requested,
                readback=record.readback,
                age_s=age,
                note=note,
            )
        )

    counts = {
        VERDICT_VERIFIED: sum(1 for row in rows if row.verdict == VERDICT_VERIFIED),
        VERDICT_FAILED: sum(1 for row in rows if row.verdict == VERDICT_FAILED),
        VERDICT_STALE: sum(1 for row in rows if row.verdict == VERDICT_STALE),
    }
    outcome, outcome_reason = _outcome(rows)

    header = read.header
    measurement = MeasurementMethod(
        source=VRAM_SOURCE,
        blind_spots=VRAM_BLIND_SPOTS,
        note=VRAM_BLIND_SPOT_NOTE,
    )
    return SessionReport(
        session_id=None if header is None else header.session_id,
        schema_version=None if header is None else header.schema_version,
        gpu=None if header is None else header.gpu.display(),
        driver=None if header is None else header.driver.display(),
        identity_note=None if header is None else _identity_note(header),
        outcome=outcome,
        outcome_reason=outcome_reason,
        rows=tuple(rows),
        verified=counts[VERDICT_VERIFIED],
        failed=counts[VERDICT_FAILED],
        stale=counts[VERDICT_STALE],
        dropped_lines=read.dropped_lines,
        truncated_final_line=read.truncated_final_line,
        measurement=measurement,
    )


def _outcome(rows: list[VerificationRow]) -> tuple[str | None, str]:
    """The session's pass/fail from the recorded verification events.

    Pass means every attribute's most recent event read back what was
    requested. Fail means at least one did not, whether that is a differing
    readback or an event that could not read the device at all. No rows is
    None, with the reason stated, because an empty session proved nothing.
    """
    if not rows:
        return None, "no verification records in this session, so there is nothing to pass or fail"
    unverified = [row.attribute for row in rows if row.last_verdict != VERDICT_VERIFIED]
    if not unverified:
        return "pass", (
            f"every one of the {len(rows)} recorded verification events read back"
            " the value that was requested"
        )
    failures = [row.attribute for row in rows if row.last_verdict == VERDICT_FAILED]
    stale_events = [row.attribute for row in rows if row.last_verdict == VERDICT_STALE]
    detail: list[str] = []
    if failures:
        detail.append(f"failed readback for {failures}")
    if stale_events:
        detail.append(f"could not read the device back for {stale_events}")
    return "fail", "the last verification did not pass: " + "; ".join(detail)
