"""The verification ledger: an append-only record of what the device was told and
what it read back.

Verification is an EVENT, not a poll: a record is appended when something happens
(an apply, a wake from D3cold, a user verify), never on a timer, because polling
to stay fresh would wake the card to prove the card may sleep. So this module
reads no device and runs nothing on a clock.

A record has five fields, no more: ``attribute``, ``requested``, ``readback``
(None when the device could not be read, never a fabricated zero), ``verdict``
and ``timestamp``. There is no ``value_written`` (firmware clamping shows up in
``readback``) and no ``unverified`` verdict (unverified is the absence of a
record). A record carries exactly ONE verdict, the event's; freshness is the
``age_s`` number ``summarise`` puts beside it, never a verdict that overwrites
it, so a failed readback stays visible however old it is.

The clock is CLOCK_BOOTTIME, not CLOCK_MONOTONIC, because monotonic stops while
the host is suspended to RAM and sleep cycles are what this product is about; it
is injectable, so a test advances it instead of sleeping.

Storage is append-only JSONL: one header line, then one per event. A read
tolerates a truncated final line (a crash mid-append) by dropping and counting
it, and the next append starts a new line rather than concatenating onto it.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import time
import typing
import uuid

#: The schema this module reads and writes; another version is refused, not
#: guessed at. The header is the only line that declares a kind.
SCHEMA_VERSION = 1
RECORD_KIND_HEADER = "header"

#: The verdict enum, exactly three values.
VERDICT_VERIFIED = "verified"
VERDICT_FAILED = "failed"
VERDICT_STALE = "stale"
VERDICTS: tuple[str, ...] = (VERDICT_VERIFIED, VERDICT_FAILED, VERDICT_STALE)

#: The five record fields, in the order they are written. There is no sixth.
RECORD_FIELDS: tuple[str, ...] = ("attribute", "requested", "readback", "verdict", "timestamp")

#: Two numbers within this relative tolerance are the same reading, so a float
#: print round trip is not reported as a firmware divergence.
FLOAT_MATCH_TOLERANCE = 1e-9

#: The injectable clock: a reading, or a callable returning one.
Clock = typing.Union[float, typing.Callable[[], float]]


class LedgerError(Exception):
    """Base class for every ledger refusal. The message is the reason."""


class LedgerFormatError(LedgerError):
    """A ledger line is structurally wrong: no header where one is due, the wrong
    field set, a bad type, or a schema version this build does not read."""


# -- The header and the five-field record --


@dataclasses.dataclass(frozen=True)
class LedgerHeader:
    """The one header a session starts with. Identity is session scoped, so it is
    stated once here rather than repeated on every row, and it is an opaque dict:
    no ledger logic reads it, it stores what it was handed."""

    session_id: str
    created: str
    schema_version: int = SCHEMA_VERSION
    gpu: dict[str, typing.Any] = dataclasses.field(default_factory=dict)
    driver: dict[str, typing.Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, typing.Any]:
        """This header as a plain, JSON-serialisable dict."""
        return {
            "record": RECORD_KIND_HEADER,
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "created": self.created,
            "gpu": dict(self.gpu),
            "driver": dict(self.driver),
        }


@dataclasses.dataclass(frozen=True)
class VerificationRecord:
    """One verification event: what was requested and what came back. The five
    fields are the entire record."""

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
                f"verdict {self.verdict!r} is not one of {list(VERDICTS)}; there is no"
                " 'unverified', because unverified is the absence of a record"
            )
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, (int, float)):
            raise LedgerFormatError(f"timestamp {self.timestamp!r} must be a clock reading")

    def to_dict(self) -> dict[str, typing.Any]:
        """This record as a dict with exactly the five fields, in order."""
        payload = {name: getattr(self, name) for name in RECORD_FIELDS}
        payload["timestamp"] = float(self.timestamp)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, typing.Any]) -> "VerificationRecord":
        """Read a record back, refusing anything that is not exactly five fields.

        A sixth field is a schema change and a missing one is a truncated or
        hand-edited line. Ignoring either would let two writer versions share a
        file and disagree without anyone noticing.
        """
        if not isinstance(data, dict):
            raise LedgerFormatError(f"a record line must be a JSON object, got {type(data).__name__}")
        missing = [name for name in RECORD_FIELDS if name not in data]
        extra = [name for name in data if name not in RECORD_FIELDS]
        if missing or extra:
            raise LedgerFormatError(
                f"a record must carry exactly {list(RECORD_FIELDS)}; missing {missing}, unexpected {extra}"
            )
        return cls(**{name: data[name] for name in RECORD_FIELDS})


# -- What reading and summarising give you --


@dataclasses.dataclass(frozen=True)
class LedgerRead:
    """The result of reading a ledger file. ``header`` is None only when there was
    none to read (no file, an empty one, a single truncated line); one that is
    present but wrong raises instead. ``truncated_final_line`` marks the benign
    crash-mid-append case, and dropped lines without it mean interior corruption."""

    header: LedgerHeader | None
    records: tuple[VerificationRecord, ...]
    dropped_lines: int = 0
    truncated_final_line: bool = False
    reason: str | None = None


@dataclasses.dataclass(frozen=True)
class VerificationRow:
    """One attribute's line in a report. ``verdict`` is the last event's and the
    only verdict there is: what the device said, or None when the attribute was
    asked about but never recorded, which is an absence and not a state.
    ``age_s`` is how old that reading is against the clock now, derived here,
    never stored on a record and never allowed to overwrite the verdict."""

    attribute: str
    verdict: str | None
    requested: typing.Any
    readback: typing.Any
    age_s: float | None
    note: str | None = None

    def to_dict(self) -> dict[str, typing.Any]:
        """This row as a plain, JSON-serialisable dict."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SessionReport:
    """A session summarised into the pass/fail structure a table renders.

    ``outcome`` answers one narrow question: did the most recent verification of
    every recorded attribute read back what was requested? "pass" when every one
    did, "fail" when any did not, None when nothing was recorded, because an empty
    session is not a pass. An attribute never measured decides nothing. The counts
    count recorded verdicts; freshness is ``age_s`` on the row."""

    session_id: str | None
    schema_version: int | None
    gpu: dict[str, typing.Any] | None
    driver: dict[str, typing.Any] | None
    outcome: str | None
    outcome_reason: str
    rows: tuple[VerificationRow, ...]
    verified: int
    failed: int
    stale: int
    dropped_lines: int
    truncated_final_line: bool

    def to_dict(self) -> dict[str, typing.Any]:
        """This report as a plain dict: the one shape a CLI table, an export and
        any future GUI all render."""
        return dataclasses.asdict(self)


# -- Helpers --


def _clock(now: Clock | None) -> float:
    """The injected clock reading, or CLOCK_BOOTTIME: BOOTTIME rather than
    MONOTONIC because MONOTONIC stops while the host is suspended to RAM, which
    would make a reading taken before an overnight suspend look seconds old."""
    if now is None:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return float(now() if callable(now) else now)


def _wall_stamp(wall_now: datetime.datetime | str | None) -> str:
    """The session's creation time as an ISO-8601 UTC string."""
    if wall_now is None:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()
    if isinstance(wall_now, datetime.datetime):
        return wall_now.astimezone(datetime.timezone.utc).isoformat()
    return str(wall_now)


def _values_match(requested: typing.Any, readback: typing.Any) -> bool:
    """True when a readback is the same reading as the request: numbers compare
    numerically within representation noise, a bool compares by identity so True
    never equals 1, everything else compares by equality."""
    if isinstance(requested, bool) or isinstance(readback, bool):
        return requested is readback
    if isinstance(requested, (int, float)) and isinstance(readback, (int, float)):
        if requested == readback:
            return True
        span = max(abs(float(requested)), abs(float(readback)), 1.0)
        return abs(float(requested) - float(readback)) <= span * FLOAT_MATCH_TOLERANCE
    return requested == readback


def _ends_with_newline(target: pathlib.Path) -> bool:
    """True when the file is absent, empty, or already ends in a newline."""
    try:
        size = target.stat().st_size
    except FileNotFoundError:
        return True
    if size == 0:
        return True
    with open(target, "rb") as handle:
        handle.seek(size - 1)
        return handle.read(1) == b"\n"


def _append_line(target: pathlib.Path, payload: dict[str, typing.Any]) -> None:
    """Append one JSON object as a line. This is the only write in this module.

    A crash between a line's body and its newline leaves a fragment, so this
    starts a new line when the file does not end in one. Without that the next
    record would be concatenated onto the fragment, losing a good record inside an
    unparseable line and misreporting it as the benign truncated tail.

    There is no flush or fsync, so the guarantee is narrow: closing the file
    flushes it, so a record survives this PROCESS dying. It is NOT durable against
    power loss or a kernel panic. The write may still be in the page cache, and
    under ext4 delayed allocation the file can come back with NUL-padded blocks in
    the MIDDLE, which read as interior corruption rather than a truncated tail, so
    the last records may simply not be there.
    """
    prefix = "" if _ends_with_newline(target) else "\n"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(prefix + json.dumps(payload, ensure_ascii=False) + "\n")


def _first_line(target: pathlib.Path) -> str | None:
    """The first non-blank line, reading only that far: an append validates the
    header, and reading the whole file to do it would make a session with
    hundreds of events quadratic."""
    if not target.exists():
        return None
    with open(target, encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                return line
    return None


def _header_from_dict(data: typing.Any) -> LedgerHeader:
    """Validate a parsed header line into a LedgerHeader, or refuse it."""
    if not isinstance(data, dict):
        raise LedgerFormatError(f"the first ledger line must be a header object, got {type(data).__name__}")
    if data.get("record") != RECORD_KIND_HEADER:
        raise LedgerFormatError(
            f"the first ledger line must be a {RECORD_KIND_HEADER!r} record, got"
            f" record={data.get('record')!r}; one header record comes first"
        )
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise LedgerFormatError(f"the session header must declare an integer schema_version, got {version!r}")
    if version != SCHEMA_VERSION:
        raise LedgerFormatError(
            f"the ledger declares schema version {version}, and this build reads version"
            f" {SCHEMA_VERSION}; refusing to guess at its meaning"
        )
    session_id, created = data.get("session_id"), data.get("created")
    for name, value in (("session_id", session_id), ("created", created)):
        if not isinstance(value, str) or not value.strip():
            raise LedgerFormatError(f"the session header must carry a non-empty {name}, got {value!r}")
    def opaque(key: str) -> dict[str, typing.Any]:
        """One identity dict, stored as handed over and never interpreted here."""
        value = data.get(key)
        return dict(value) if isinstance(value, dict) else {}

    return LedgerHeader(str(session_id), str(created), version, opaque("gpu"), opaque("driver"))


def _require_header(target: pathlib.Path) -> LedgerHeader:
    """The header of an existing session, or a refusal explaining why not."""
    if not target.exists():
        raise LedgerError(f"no ledger file at {target}: append the session header before an event")
    first_line = _first_line(target)
    if first_line is None:
        raise LedgerError(f"the ledger file at {target} is empty: append the session header first")
    try:
        data = json.loads(first_line)
    except json.JSONDecodeError as exc:
        raise LedgerError(
            f"the first line of {target} is not readable as JSON ({exc.msg}), so it cannot be the"
            " session header; start a fresh session with append_header, which moves it aside"
        ) from exc
    return _header_from_dict(data)


def rotate(path: str | pathlib.Path) -> pathlib.Path | None:
    """Move an existing ledger file aside and return where it went. The daemon
    writes one fixed path as root, so without this a file whose first line got
    corrupted would be unwritable for ever and recording would stop for good. The
    old file is renamed, never deleted, because a damaged ledger is evidence."""
    target = pathlib.Path(path)
    if not target.exists():
        return None
    index = 0
    while True:
        candidate = target.with_name(f"{target.name}.corrupt.{index}")
        if not candidate.exists():
            target.rename(candidate)
            return candidate
        index += 1


# -- Public API --


def classify(requested: typing.Any, readback: typing.Any) -> str | None:
    """The verdict a readback earns: ``verified`` when the device read back what
    was requested, ``failed`` when it read back something else (a firmware clamp,
    or a write that did not land), None when either side is unknown. None is not a
    verdict: the caller decides, because the ledger will not invent a fourth state
    for "I could not tell"."""
    if requested is None or readback is None:
        return None
    return VERDICT_VERIFIED if _values_match(requested, readback) else VERDICT_FAILED


def append_header(
    path: str | pathlib.Path,
    *,
    gpu: dict[str, typing.Any] | None = None,
    driver: dict[str, typing.Any] | None = None,
    session_id: str | None = None,
    wall_now: str | datetime.datetime | None = None,
    rotate_unreadable: bool = True,
) -> LedgerHeader:
    """Write the session header, which is the first and only header line.

    Refuses to write a second header into a file that already holds a readable
    session: the ledger is append-only, so a new session means a new file. A file
    whose first line is NOT a readable header is not a session at all: by default
    it is moved aside (see ``rotate``) and a fresh session starts, because refusing
    would leave the ledger permanently unwritable. Pass ``rotate_unreadable=False``
    to be told about it instead.
    """
    target = pathlib.Path(path)
    if _first_line(target) is not None:
        try:
            _require_header(target)
        except LedgerError as exc:
            if not rotate_unreadable:
                raise LedgerError(
                    f"the ledger file at {target} does not start with a readable header ({exc});"
                    " rotate it aside before starting a session"
                ) from exc
            rotate(target)
        else:
            raise LedgerError(
                f"the ledger file at {target} already holds a session; one header record per"
                " session, and the ledger is append-only, so start a new file"
            )
    header = LedgerHeader(
        session_id=session_id or uuid.uuid4().hex,
        created=_wall_stamp(wall_now),
        gpu=dict(gpu) if gpu else {},
        driver=dict(driver) if driver else {},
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
    """Append one verification event, the only way a record is created. There is
    no refresh entry point: a record exists because something happened. An omitted
    ``verdict`` is derived from the readback, which needs both sides; a readback
    that could not be taken must be stated as ``VERDICT_STALE`` rather than left
    for the ledger to guess at."""
    target = pathlib.Path(path)
    _require_header(target)
    if verdict is None:
        verdict = classify(requested, readback)
        if verdict is None:
            raise LedgerError(
                f"cannot classify a verdict for {attribute!r} without both a requested and a"
                " readback value; when the device could not be read, append the stale verdict"
                " (VERDICT_STALE) explicitly"
            )
    record = VerificationRecord(attribute, requested, readback, verdict, _clock(now))
    _append_line(target, record.to_dict())
    return record


def read_records(path: str | pathlib.Path) -> LedgerRead:
    """Read a session back, tolerating a crash in the middle of an append.

    A line that will not parse is dropped and counted rather than raised: a process
    can die between writing half a line and the newline that ends it, and a ledger
    that refused to open after that would lose every reading before it. The header
    is different, because without it there is no session identity at all: one that
    is present but wrong raises.
    """
    target = pathlib.Path(path)
    if not target.exists():
        return LedgerRead(header=None, records=(), reason=f"no ledger file at {target}")

    raw_lines = target.read_text(encoding="utf-8").split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    non_blank = [index for index, line in enumerate(raw_lines) if line.strip()]
    if not non_blank:
        reason = f"the ledger file at {target} is empty, so there is no session header"
        return LedgerRead(header=None, records=(), reason=reason)

    first_index, last_index = non_blank[0], non_blank[-1]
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
            elif index == first_index:
                raise LedgerFormatError(
                    f"line {index + 1} of {target} is not readable as JSON and it is the first"
                    " line, so it cannot be the session header"
                )
            continue
        if header is None:
            header = _header_from_dict(data)
        else:
            records.append(VerificationRecord.from_dict(data))

    reason = None if header is not None else (
        f"the ledger file at {target} has no header record; its only line was truncated,"
        " so the session identity is unknown"
    )
    return LedgerRead(
        header=header,
        records=tuple(records),
        dropped_lines=dropped,
        truncated_final_line=truncated_final,
        reason=reason,
    )


def _ordered_attributes(
    latest: dict[str, VerificationRecord],
    attributes: typing.Sequence[str] | None,
) -> list[str]:
    """The attributes to report: requested ones first, then any recorded but not
    asked for, so no reading disappears."""
    ordered = list(dict.fromkeys(attributes or ()))
    return ordered + [name for name in latest if name not in ordered]


def _outcome(rows: list[VerificationRow]) -> tuple[str | None, str]:
    """The session's pass/fail from the recorded events. Pass means every recorded
    attribute's most recent event read back what was requested; fail means one did
    not, whether a differing readback or an event that could not read the device.
    An attribute with no record decides nothing: never measured is an absence, not
    a failure. With nothing recorded the outcome is None and the reason says so,
    never a bare verdict with an empty reason."""
    measured = [row for row in rows if row.verdict is not None]
    if not measured:
        return None, "no verification records in this session, so there is nothing to pass or fail"
    failures = [row.attribute for row in measured if row.verdict == VERDICT_FAILED]
    unread = [row.attribute for row in measured if row.verdict == VERDICT_STALE]
    if not failures and not unread:
        return "pass", (
            f"every one of the {len(measured)} recorded verification events read back the value"
            " that was requested"
        )
    detail = []
    if failures:
        detail.append(f"failed readback for {failures}")
    if unread:
        detail.append(f"could not read the device back for {unread}")
    return "fail", "the last verification did not pass: " + "; ".join(detail)


def _row(attribute: str, record: VerificationRecord | None, clock: float) -> VerificationRow:
    """One report row: the event's verdict, and the age of that reading now."""
    if record is None:
        note = "no verification record for this attribute, so nothing was read back"
        return VerificationRow(attribute, None, None, None, None, note)
    age = clock - record.timestamp
    note = None
    if age < 0.0:
        note = (
            "the clock reads earlier than the record's timestamp, so the age is reported as zero"
            " rather than a negative duration"
        )
        age = 0.0
    return VerificationRow(
        attribute, record.verdict, record.requested, record.readback, age, note
    )


def summarise(
    path: str | pathlib.Path,
    *,
    attributes: typing.Sequence[str] | None = None,
    now: Clock | None = None,
) -> SessionReport:
    """Summarise a session into the pass/fail structure a table renderer reads.

    The clock is injected so age is derived, never slept for, and age is computed
    here and nowhere else: it is a property of the reading against the clock now,
    not a field on the record. Advancing the clock changes exactly one thing, the
    ``age_s`` reported; it never rewrites a verdict, never appends and never reads a
    device, which is the point.
    """
    read = read_records(path)
    clock = _clock(now)
    #: Append-only, so the last line for an attribute is the newest and it wins.
    latest: dict[str, VerificationRecord] = {record.attribute: record for record in read.records}
    rows = [_row(name, latest.get(name), clock) for name in _ordered_attributes(latest, attributes)]
    outcome, outcome_reason = _outcome(rows)
    header = read.header
    return SessionReport(
        session_id=None if header is None else header.session_id,
        schema_version=None if header is None else header.schema_version,
        gpu=None if header is None else dict(header.gpu),
        driver=None if header is None else dict(header.driver),
        outcome=outcome,
        outcome_reason=outcome_reason,
        rows=tuple(rows),
        verified=sum(1 for row in rows if row.verdict == VERDICT_VERIFIED),
        failed=sum(1 for row in rows if row.verdict == VERDICT_FAILED),
        stale=sum(1 for row in rows if row.verdict == VERDICT_STALE),
        dropped_lines=read.dropped_lines,
        truncated_final_line=read.truncated_final_line,
    )
