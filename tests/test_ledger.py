"""Tests for `shared.ledger`, the five-field append-only verification ledger.

Every test here uses synthetic data and an injected clock. Nothing reads a
device, nothing sleeps, and nothing depends on what this machine happens to be
running. The clock tests pass a `_Clock` into the ledger's `now` parameter, so
advancing time is a variable assignment rather than a sleep.

The last group of tests is the constraint the issue calls out: verification is
an event, never a poll. Those tests prove it two ways, by reading the module's
own source for a timing or device-reading construct, and by advancing the clock
hundreds of seconds and asserting that nothing but the reported verdict and age
changes.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import pathlib
import typing

import pytest

from shared.ledger import (
    DEFAULT_STALE_AFTER_S,
    RECORD_FIELDS,
    RECORD_KIND_HEADER,
    REPORT_COLUMNS,
    SCHEMA_VERSION,
    VERDICT_FAILED,
    VERDICT_STALE,
    VERDICT_VERIFIED,
    VERDICTS,
    DriverIdentity,
    GpuIdentity,
    LedgerError,
    LedgerFormatError,
    LedgerHeader,
    MeasurementMethod,
    SchemaVersionError,
    SessionReport,
    VerificationRecord,
    VerificationRow,
    append_header,
    append_verification,
    classify,
    read_records,
    summarise,
)

#: The module under test, read as text and parsed as an AST by the constraint
#: tests so those tests can never be fooled by a passing runtime path.
LEDGER_SOURCE = pathlib.Path(__file__).resolve().parent.parent / "shared" / "ledger.py"

#: A clock that only moves when a test tells it to, so no test ever sleeps.
_CLOCK_START = 1000.0


class _Clock:
    """A monotonic clock a test advances by assignment."""

    def __init__(self, start: float = _CLOCK_START):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _synthetic_identity() -> tuple[GpuIdentity, DriverIdentity]:
    """A GPU and driver identity that exist only in this file."""
    return (
        GpuIdentity(pci_id="0000:c7:00.0", name="synthetic card", vram_total_bytes=32_000_000_000),
        DriverIdentity(name="amdgpu", version="synthetic"),
    )


def _new_session(tmp_path: pathlib.Path, clock: _Clock, **overrides):
    """Start a session with the synthetic identity and return (path, header)."""
    path = tmp_path / "ledger.jsonl"
    gpu, driver = _synthetic_identity()
    header = append_header(
        path,
        gpu=overrides.get("gpu", gpu),
        driver=overrides.get("driver", driver),
        session_id=overrides.get("session_id"),
        now=clock,
    )
    return path, header


def _lines(path: pathlib.Path) -> list[str]:
    """The raw non-blank lines of a ledger file, preserving order."""
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# The schema: five fields, three verdicts
# ---------------------------------------------------------------------------


def test_record_has_exactly_five_fields_in_order():
    assert RECORD_FIELDS == ("attribute", "requested", "readback", "verdict", "timestamp")
    record = VerificationRecord(
        attribute="power_cap_w",
        requested=220.0,
        readback=220.0,
        verdict=VERDICT_VERIFIED,
        timestamp=12.5,
    )
    assert list(record.to_dict()) == list(RECORD_FIELDS)
    assert [field.name for field in dataclasses.fields(VerificationRecord)] == list(RECORD_FIELDS)


def test_verdict_enum_is_exactly_three_values():
    assert VERDICTS == ("verified", "failed", "stale")
    assert set(VERDICTS) == {VERDICT_VERIFIED, VERDICT_FAILED, VERDICT_STALE}


def test_there_is_no_unverified_verdict():
    assert "unverified" not in VERDICTS
    with pytest.raises(LedgerFormatError):
        VerificationRecord(
            attribute="power_cap_w",
            requested=220.0,
            readback=None,
            verdict="unverified",
            timestamp=1.0,
        )


def test_a_sixth_field_is_refused_on_read():
    data = {
        "attribute": "power_cap_w",
        "requested": 220.0,
        "value_written": 220.0,
        "readback": 220.0,
        "verdict": VERDICT_VERIFIED,
        "timestamp": 1.0,
    }
    with pytest.raises(LedgerFormatError) as excinfo:
        VerificationRecord.from_dict(data)
    assert "value_written" in str(excinfo.value)


def test_a_missing_field_is_refused_on_read():
    data = {
        "attribute": "power_cap_w",
        "requested": 220.0,
        "verdict": VERDICT_VERIFIED,
        "timestamp": 1.0,
    }
    with pytest.raises(LedgerFormatError) as excinfo:
        VerificationRecord.from_dict(data)
    assert "readback" in str(excinfo.value)


def test_an_attribute_must_be_a_non_empty_string():
    with pytest.raises(LedgerFormatError):
        VerificationRecord(attribute="", requested=1, readback=1, verdict=VERDICT_VERIFIED, timestamp=1.0)


def test_a_timestamp_must_be_a_number_not_a_bool():
    with pytest.raises(LedgerFormatError):
        VerificationRecord(attribute="a", requested=1, readback=1, verdict=VERDICT_VERIFIED, timestamp=True)


def test_a_non_object_record_line_is_refused():
    with pytest.raises(LedgerFormatError):
        VerificationRecord.from_dict(typing.cast(typing.Any, ["attribute", "requested"]))


# ---------------------------------------------------------------------------
# Each verdict
# ---------------------------------------------------------------------------


def test_classify_verified_when_the_readback_matches():
    assert classify(220.0, 220.0) == VERDICT_VERIFIED
    assert classify(0, 0) == VERDICT_VERIFIED
    assert classify("auto", "auto") == VERDICT_VERIFIED


def test_classify_failed_when_the_readback_differs():
    assert classify(220.0, 180.0) == VERDICT_FAILED
    assert classify("curve", "auto") == VERDICT_FAILED


def test_classify_is_none_when_a_side_is_unknown():
    assert classify(None, 220.0) is None
    assert classify(220.0, None) is None
    assert classify(None, None) is None


def test_classify_never_returns_stale():
    assert classify(1, 1) != VERDICT_STALE
    assert classify(1, 2) != VERDICT_STALE


def test_classify_keeps_true_and_one_apart():
    assert classify(True, 1) == VERDICT_FAILED
    assert classify(1, True) == VERDICT_FAILED
    assert classify(True, True) == VERDICT_VERIFIED


def test_classify_absorbs_float_representation_noise():
    assert classify(0.1 + 0.2, 0.3) == VERDICT_VERIFIED


def test_classify_calls_a_firmware_clamp_failed():
    assert classify(1000.0, 220.0) == VERDICT_FAILED


def test_append_derives_the_verdict_when_it_is_omitted(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    record = append_verification(
        path, attribute="power_cap_w", requested=220.0, readback=180.0, now=clock
    )
    assert record.verdict == VERDICT_FAILED
    assert read_records(path).records[-1].verdict == VERDICT_FAILED


def test_append_refuses_when_it_cannot_classify(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    with pytest.raises(LedgerError) as excinfo:
        append_verification(path, attribute="power_cap_w", requested=220.0, readback=None, now=clock)
    assert "stale" in str(excinfo.value)


def test_stale_is_a_recorded_verdict_for_an_unreadable_device(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(
        path,
        attribute="fan_pwm_pct",
        requested=45,
        readback=None,
        verdict=VERDICT_STALE,
        now=clock,
    )
    record = read_records(path).records[-1]
    assert record.verdict == VERDICT_STALE
    assert record.readback is None


def test_an_unknown_readback_stays_none_and_never_becomes_zero(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(
        path, attribute="voltage_offset_mv", requested=-50, readback=None, verdict=VERDICT_STALE, now=clock
    )
    line = [_lines(path)[-1]]
    parsed = json.loads(line[0])
    assert parsed["readback"] is None
    assert parsed["readback"] != 0
    assert '"readback": null' in line[0]


# ---------------------------------------------------------------------------
# The header: identity once per session, never per row
# ---------------------------------------------------------------------------


def test_the_header_lands_first_and_round_trips(tmp_path):
    clock = _Clock()
    path, header = _new_session(tmp_path, clock, session_id="session-under-test")
    first = json.loads(_lines(path)[0])
    assert first["record"] == RECORD_KIND_HEADER
    assert first["session_id"] == "session-under-test"
    assert first["schema_version"] == SCHEMA_VERSION
    assert first["created"]
    assert first["created_monotonic"] == _CLOCK_START
    read = read_records(path)
    assert read.header == header
    assert read.records == ()


def test_identity_lives_in_the_header_and_not_on_a_row(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    header_line = json.loads(_lines(path)[0])
    event_line = json.loads(_lines(path)[1])
    assert header_line["gpu"]["pci_id"] == "0000:c7:00.0"
    assert header_line["driver"]["name"] == "amdgpu"
    assert "gpu" not in event_line
    assert "driver" not in event_line
    assert set(event_line) == set(RECORD_FIELDS)


def test_a_second_header_is_refused(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    with pytest.raises(LedgerError) as excinfo:
        append_header(path, now=clock)
    assert "one header" in str(excinfo.value)
    assert len(_lines(path)) == 1


def test_an_event_before_a_header_is_refused(tmp_path):
    clock = _Clock()
    path = tmp_path / "ledger.jsonl"
    with pytest.raises(LedgerError):
        append_verification(path, attribute="power_cap_w", requested=1, readback=1, now=clock)


def test_a_missing_file_reads_back_empty_with_a_reason(tmp_path):
    read = read_records(tmp_path / "does-not-exist.jsonl")
    assert read.header is None
    assert read.records == ()
    assert read.reason and "no ledger file" in read.reason


def test_an_empty_file_reads_back_with_a_reason(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text("", encoding="utf-8")
    read = read_records(path)
    assert read.header is None
    assert read.reason and "empty" in read.reason


def test_a_non_header_first_line_is_refused(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(
        json.dumps(
            {
                "attribute": "power_cap_w",
                "requested": 220.0,
                "readback": 220.0,
                "verdict": VERDICT_VERIFIED,
                "timestamp": 1.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(LedgerFormatError) as excinfo:
        read_records(path)
    assert "header" in str(excinfo.value)


def test_a_header_that_is_not_an_object_is_refused(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text("[1, 2, 3]\n", encoding="utf-8")
    with pytest.raises(LedgerFormatError):
        read_records(path)


def test_an_unsupported_schema_version_is_refused(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(
        json.dumps(
            {
                "record": RECORD_KIND_HEADER,
                "schema_version": SCHEMA_VERSION + 1,
                "session_id": "future",
                "created": "2026-01-01T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SchemaVersionError) as excinfo:
        read_records(path)
    assert "schema version" in str(excinfo.value)


def test_a_header_without_a_session_id_is_refused(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(
        json.dumps(
            {
                "record": RECORD_KIND_HEADER,
                "schema_version": SCHEMA_VERSION,
                "created": "2026-01-01T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(LedgerFormatError) as excinfo:
        read_records(path)
    assert "session_id" in str(excinfo.value)


def test_appending_requires_a_readable_header(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text("not json at all\nand a second line\n", encoding="utf-8")
    with pytest.raises(LedgerError):
        append_verification(path, attribute="power_cap_w", requested=1, readback=1)


# ---------------------------------------------------------------------------
# JSONL round trip and truncated tails
# ---------------------------------------------------------------------------


def test_jsonl_round_trip_preserves_every_record(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    written = [
        append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock),
        append_verification(path, attribute="fan_pwm_pct", requested=45, readback=30, now=clock),
        append_verification(
            path, attribute="voltage_offset_mv", requested=-50, readback=None, verdict=VERDICT_STALE, now=clock
        ),
    ]
    read = read_records(path)
    assert read.header is not None
    assert list(read.records) == written
    assert read.dropped_lines == 0
    assert read.truncated_final_line is False


def test_a_truncated_final_line_is_dropped_and_counted(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    intact = path.read_text(encoding="utf-8")
    path.write_text(intact + '{"attribute": "fan_pwm_pct", "requested": 45, "readb', encoding="utf-8")

    read = read_records(path)
    assert read.dropped_lines == 1
    assert read.truncated_final_line is True
    assert len(read.records) == 1
    assert read.records[0].attribute == "power_cap_w"
    assert read.header is not None


def test_a_truncated_tail_leaves_every_earlier_record_intact(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    for requested, readback in ((220.0, 220.0), (200.0, 200.0), (180.0, 180.0)):
        append_verification(path, attribute="power_cap_w", requested=requested, readback=readback, now=clock)
    path.write_text(path.read_text(encoding="utf-8") + "\n{not json\n", encoding="utf-8")
    read = read_records(path)
    assert [record.requested for record in read.records] == [220.0, 200.0, 180.0]
    assert read.dropped_lines == 1


def test_a_file_whose_only_line_is_truncated_reads_back_with_a_reason(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text('{"record": "head', encoding="utf-8")
    read = read_records(path)
    assert read.header is None
    assert read.dropped_lines == 1
    assert read.truncated_final_line is True
    assert read.reason and "no header" in read.reason


def test_corruption_inside_the_file_is_counted_and_not_called_truncation(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    good = _lines(path)[1]
    path.write_text(
        _lines(path)[0] + "\n" + "garbage inside the file\n" + good + "\n",
        encoding="utf-8",
    )
    read = read_records(path)
    assert read.dropped_lines == 1
    assert read.truncated_final_line is False
    assert len(read.records) == 1


def test_a_truncated_first_line_with_a_later_record_is_refused(tmp_path):
    path = tmp_path / "ledger.jsonl"
    path.write_text(
        '{"record": "head\n'
        + json.dumps(
            {
                "attribute": "power_cap_w",
                "requested": 220.0,
                "readback": 220.0,
                "verdict": VERDICT_VERIFIED,
                "timestamp": 1.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(LedgerFormatError):
        read_records(path)


# ---------------------------------------------------------------------------
# Stale, age, and the report
# ---------------------------------------------------------------------------


def test_a_fresh_reading_shows_its_event_verdict(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    report = summarise(path, now=clock)
    row = report.rows[0]
    assert row.verdict == VERDICT_VERIFIED
    assert row.last_verdict == VERDICT_VERIFIED
    assert row.age_s == 0.0


def test_the_clock_moving_past_the_reading_shows_stale_with_age(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    clock.advance(30.0)
    row = summarise(path, now=clock).rows[0]
    assert row.verdict == VERDICT_STALE
    assert row.last_verdict == VERDICT_VERIFIED
    assert row.age_s == pytest.approx(30.0)
    assert row.requested == 220.0
    assert row.readback == 220.0


def test_age_is_derived_and_never_stored_on_a_record(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    event_line = json.loads(_lines(path)[1])
    assert "age" not in event_line
    assert "age_s" not in event_line
    assert set(event_line) == set(RECORD_FIELDS)
    assert summarise(path, now=clock).rows[0].age_s is not None


def test_the_stale_window_is_injectable(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    clock.advance(5.0)
    assert summarise(path, now=clock, stale_after_s=10.0).rows[0].verdict == VERDICT_VERIFIED
    assert summarise(path, now=clock, stale_after_s=1.0).rows[0].verdict == VERDICT_STALE
    assert DEFAULT_STALE_AFTER_S == 0.0
    assert summarise(path, now=clock).rows[0].verdict == VERDICT_STALE


def test_the_outcome_is_pass_when_every_readback_matched(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    append_verification(path, attribute="fan_pwm_pct", requested=45, readback=45, now=clock)
    report = summarise(path, now=clock)
    assert report.outcome == "pass"
    assert report.verified == 2
    assert report.failed == 0


def test_the_outcome_is_fail_on_a_differing_readback(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=1000.0, readback=220.0, now=clock)
    report = summarise(path, now=clock)
    assert report.outcome == "fail"
    assert "power_cap_w" in report.outcome_reason
    assert report.failed == 1


def test_the_outcome_is_fail_when_the_device_could_not_be_read(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(
        path, attribute="fan_pwm_pct", requested=45, readback=None, verdict=VERDICT_STALE, now=clock
    )
    report = summarise(path, now=clock)
    assert report.outcome == "fail"
    assert "could not read" in report.outcome_reason


def test_an_empty_session_has_no_outcome_and_says_why(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    report = summarise(path, now=clock)
    assert report.outcome is None
    assert report.rows == ()
    assert report.outcome_reason and "nothing to pass or fail" in report.outcome_reason
    assert report.session_id is not None


def test_a_session_that_verified_everything_still_reports_pass_when_idle(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    clock.advance(600.0)
    report = summarise(path, now=clock)
    assert report.outcome == "pass"
    assert report.rows[0].verdict == VERDICT_STALE
    assert report.stale == 1


def test_a_requested_attribute_with_no_record_is_stale_with_a_reason(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    report = summarise(path, now=clock, attributes=["power_cap_w"])
    row = report.rows[0]
    assert row.attribute == "power_cap_w"
    assert row.verdict == VERDICT_STALE
    assert row.last_verdict is None
    assert row.age_s is None
    assert row.note and "no verification record" in row.note


def test_a_recorded_attribute_absent_from_the_requested_list_is_still_reported(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="fan_pwm_pct", requested=45, readback=45, now=clock)
    report = summarise(path, now=clock, attributes=["power_cap_w"])
    assert [row.attribute for row in report.rows] == ["power_cap_w", "fan_pwm_pct"]


def test_a_clock_behind_the_record_reports_zero_age_with_a_note(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    row = summarise(path, now=clock.t - 5.0).rows[0]
    assert row.age_s == 0.0
    assert row.note and "earlier than" in row.note


def test_report_columns_are_stable():
    assert SessionReport.columns() == REPORT_COLUMNS
    assert "verdict" in REPORT_COLUMNS
    assert "age_s" in REPORT_COLUMNS


def test_report_to_dict_is_json_serialisable_and_carries_the_table(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    payload = summarise(path, now=clock).to_dict()
    text = json.dumps(payload)
    assert json.loads(text)["outcome"] == "pass"
    assert payload["columns"] == list(REPORT_COLUMNS)
    assert payload["rows"][0]["attribute"] == "power_cap_w"


def test_the_measurement_blind_spot_is_on_the_report(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    report = summarise(path, now=clock)
    assert isinstance(report.measurement, MeasurementMethod)
    assert "ROCm" in report.measurement.note
    assert "KFD" in report.measurement.note
    assert report.measurement.blind_spots
    assert "ROCm" in report.measurement.to_dict()["note"]


def test_no_record_carries_the_measurement_blind_spot(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    for line in _lines(path):
        assert "ROCm" not in line
        assert "KFD" not in line
        assert "blind" not in line
        assert "fdinfo" not in line


def test_a_missing_identity_is_a_reason_and_not_an_invented_value(tmp_path):
    clock = _Clock()
    path = tmp_path / "ledger.jsonl"
    append_header(path, now=clock)
    report = summarise(path, now=clock)
    assert report.gpu is None
    assert report.driver is None
    assert report.identity_note and "not read for this session" in report.identity_note


def test_the_report_carries_dropped_line_counts(tmp_path):
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    path.write_text(path.read_text(encoding="utf-8") + '{"attr', encoding="utf-8")
    report = summarise(path, now=clock)
    assert report.dropped_lines == 1
    assert report.truncated_final_line is True


# ---------------------------------------------------------------------------
# The constraint: verification is an event, never a poll
# ---------------------------------------------------------------------------

#: Imports that could schedule work behind the caller's back. The ledger must
#: not have any of them, so it cannot run a timer even by accident.
FORBIDDEN_MODULES = frozenset(
    {
        "asyncio",
        "threading",
        "sched",
        "subprocess",
        "socket",
        "signal",
        "select",
        "selectors",
        "multiprocessing",
        "concurrent",
        "queue",
        "atexit",
        "weakref",
    }
)

#: Attribute names that fire, sleep, or reschedule. None may appear on `time`.
TIMING_ATTRIBUTES = frozenset(
    {"sleep", "time", "perf_counter", "monotonic_ns", "setitimer", "alarm", "Timer", "tick"}
)

#: Parameter names that would let a caller hand the ledger something that reads
#: a device. The ledger takes values somebody else already read, never a reader.
FORBIDDEN_PARAMETER_NAMES = frozenset(
    {
        "reader",
        "read_fn",
        "read_attribute",
        "read_telemetry",
        "readback_fn",
        "sysfs",
        "sensor",
        "fdinfo",
        "device",
        "driver_read",
    }
)


def _ledger_tree() -> ast.Module:
    """The ledger module parsed as an AST, read from disk on every call."""
    return ast.parse(LEDGER_SOURCE.read_text(encoding="utf-8"), filename=str(LEDGER_SOURCE))


def test_the_ledger_source_imports_no_scheduling_module():
    imported: set[str] = set()
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    offenders = sorted(imported & FORBIDDEN_MODULES)
    assert not offenders, f"shared/ledger.py must not import {offenders}"


def test_the_ledger_source_imports_nothing_from_the_daemon_or_client():
    imported: set[str] = set()
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    offenders = sorted(name for name in imported if name.split(".")[0] in {"daemon", "client"})
    assert not offenders, f"shared/ledger.py must not import {offenders}"


def test_the_ledger_source_has_no_timing_call_that_can_fire_on_its_own():
    offenders: list[str] = []
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "time" and node.attr in TIMING_ATTRIBUTES:
                offenders.append(f"time.{node.attr} at line {node.lineno}")
        if isinstance(node, ast.Name) and node.id in TIMING_ATTRIBUTES - {"time"}:
            offenders.append(f"{node.id} at line {node.lineno}")
    assert not offenders, (
        "shared/ledger.py must not call a timer or a sleep; only time.monotonic is allowed: "
        + ", ".join(offenders)
    )


def test_the_only_time_attribute_the_ledger_uses_is_the_injected_clock_default():
    used: set[str] = set()
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "time":
            used.add(node.attr)
    assert used == {"monotonic"}, f"unexpected time attributes in shared/ledger.py: {sorted(used)}"


def test_the_ledger_source_has_no_device_path_literal():
    offenders: list[str] = []
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for marker in ("/sys/", "/proc/", "/dev/"):
                if marker in node.value:
                    offenders.append(f"line {node.lineno}: {node.value!r}")
    assert not offenders, "shared/ledger.py must not carry a device path: " + ", ".join(offenders)


def test_no_ledger_function_takes_a_device_reader():
    offenders: list[str] = []
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [arg.arg for arg in node.args.args + node.args.kwonlyargs + node.args.posonlyargs]
            for name in names:
                if name in FORBIDDEN_PARAMETER_NAMES:
                    offenders.append(f"{node.name}({name}) at line {node.lineno}")
    assert not offenders, (
        "a ledger function must never be handed something that reads a device: " + ", ".join(offenders)
    )


def test_no_ledger_entry_point_is_named_like_a_poll():
    offenders: list[str] = []
    for node in ast.walk(_ledger_tree()):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lowered = node.name.lower()
            if any(word in lowered for word in ("poll", "refresh", "tick", "timer", "watch", "loop")):
                offenders.append(f"{node.name} at line {node.lineno}")
    assert not offenders, (
        "the ledger has no poll entry point, ever: a record exists because something happened: "
        + ", ".join(offenders)
    )


def test_the_public_signatures_take_a_path_and_already_read_values_only():
    def params(func) -> set[str]:
        return set(inspect.signature(func).parameters)

    assert params(read_records) == {"path"}
    assert params(summarise) == {"path", "attributes", "now", "stale_after_s"}
    assert params(classify) == {"requested", "readback"}
    assert params(append_verification) == {"path", "attribute", "requested", "readback", "verdict", "now"}
    assert params(append_header) == {"path", "gpu", "driver", "session_id", "now", "wall_now"}
    for func in (read_records, summarise, classify, append_verification, append_header):
        assert not (params(func) & FORBIDDEN_PARAMETER_NAMES)


def test_time_passing_appends_nothing_and_reads_nothing(tmp_path):
    """The whole point: the clock moving is not a reason to touch anything.

    Fifty seconds pass, and the only thing that changes is what `summarise`
    reports: the verdict becomes stale and the age grows. The file is
    byte-for-byte identical, no record was added, and no device was read
    (the module has no way to reach one).
    """
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    frozen = path.read_bytes()
    baseline_records = len(read_records(path).records)

    assert summarise(path, now=clock).rows[0].verdict == VERDICT_VERIFIED
    for step in range(1, 51):
        clock.advance(1.0)
        report = summarise(path, now=clock)
        assert report.rows[0].verdict == VERDICT_STALE
        assert report.rows[0].last_verdict == VERDICT_VERIFIED
        assert report.rows[0].age_s == pytest.approx(float(step))
        assert read_records(path).records and len(read_records(path).records) == baseline_records

    assert path.read_bytes() == frozen


def test_a_record_exists_only_because_something_happened(tmp_path):
    """Reading the ledger a thousand times adds nothing to it."""
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    for requested in (220.0, 200.0, 180.0):
        append_verification(path, attribute="power_cap_w", requested=requested, readback=requested, now=clock)
    frozen = path.read_bytes()

    for _ in range(1000):
        read_records(path)
        summarise(path, now=clock)

    assert len(read_records(path).records) == 3
    assert path.read_bytes() == frozen


def test_importing_the_ledger_module_pulls_in_nothing_that_can_poll():
    """Importing the module starts no thread and schedules no callback."""
    import shared.ledger as ledger_module

    assert ledger_module.SCHEMA_VERSION == SCHEMA_VERSION
    assert ledger_module.RECORD_KIND_HEADER == RECORD_KIND_HEADER
    assert VERDICTS == (VERDICT_VERIFIED, VERDICT_FAILED, VERDICT_STALE)
    for name in dir(ledger_module):
        assert not name.lower().startswith(("poll", "tick", "timer", "watch"))


def test_no_verdict_can_be_earned_by_reading_a_device_on_a_timer(tmp_path):
    """A stale verdict is a report about age, not a record the ledger invented."""
    clock = _Clock()
    path, _ = _new_session(tmp_path, clock)
    append_verification(path, attribute="power_cap_w", requested=220.0, readback=220.0, now=clock)
    clock.advance(3600.0)
    report = summarise(path, now=clock)
    assert report.rows[0].verdict == VERDICT_STALE
    assert report.rows[0].last_verdict == VERDICT_VERIFIED
    assert len(read_records(path).records) == 1
    for line in _lines(path):
        assert json.loads(line).get("verdict") != VERDICT_STALE


def test_dataclasses_are_immutable_so_a_record_cannot_be_edited_after_the_fact():
    record = VerificationRecord(
        attribute="power_cap_w", requested=220.0, readback=220.0, verdict=VERDICT_VERIFIED, timestamp=1.0
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(record, "readback", 0)
    assert isinstance(record, VerificationRecord)
    assert isinstance(LedgerHeader(session_id="s", created="c"), LedgerHeader)
    assert isinstance(VerificationRow(attribute="a", verdict=VERDICT_STALE, last_verdict=None, requested=None, readback=None, age_s=None), VerificationRow)
