"""Tests for `client.report`: Markdown + self-contained HTML artifacts.

Every sweep used here is a synthetic dict built in this file, so the tests do
not depend on `client.binner` or any other module.
"""

from __future__ import annotations

import json
import os
import re
import html

from client.campaign import (
    CAMPAIGN_SCHEMA_VERSION,
    CampaignRecord,
    CampaignSample,
    CampaignSpec,
    RestoreOutcome,
)
from client.report import (
    NOT_MEASURED,
    campaign_report_data,
    choose_score_key,
    load_sweep,
    render_html,
    render_markdown,
    write_report,
)

#: A pipe that actually separates Markdown table cells (an escaped pipe `\|`
#: does not).
_CELL_SPLIT = re.compile(r"(?<!\\)\|")

_SCRIPT_CMD = "python bench.py <script>alert(1)</script> | grep tok"


def _step(index: int, offset: int, **overrides) -> dict:
    base = {
        "index": index,
        "voltage_offset_mv": offset,
        "mean_power_w": 200.0 + index,
        "max_junction_c": 70.0 + index,
        "mean_gfx_clock_mhz": 2100.0,
        "mean_busy_pct": 90.0,
        "stable": True,
        "efficiency": 900.0 + index,
        "watchdog_event": None,
        "driver_error": None,
        "samples": 25,
    }
    base.update(overrides)
    return base


def _tokens_sweep(**overrides) -> dict:
    base = {
        "gpu": "0000:c7:00.0",
        "floor_mv": -75,
        "step_mv": 25,
        "seconds": 5.0,
        "workload_cmd": None,
        "throughput_source": "llama.cpp at http://127.0.0.1:1246 via slots",
        "steps": [
            _step(0, 0, tokens_per_s=38.6, tokens_per_joule=0.1882),
            _step(1, -25, tokens_per_s=39.0, tokens_per_joule=0.1930),
            _step(2, -50, tokens_per_s=39.5, tokens_per_joule=0.2010),
            _step(3, -75, tokens_per_s=35.0, tokens_per_joule=0.1700, stable=False),
        ],
    }
    base.update(overrides)
    return base


def _proxy_sweep(**overrides) -> dict:
    base = {
        "gpu": "0000:c7:00.0",
        "floor_mv": -50,
        "step_mv": 25,
        "seconds": 5.0,
        "workload_cmd": None,
        "throughput_source": None,
        "steps": [_step(0, 0), _step(1, -25, efficiency=950.0), _step(2, -50, efficiency=980.0)],
    }
    base.update(overrides)
    return base


def _campaign_record(*, model: str = "model-a", reapply_history=None) -> CampaignRecord:
    """Canonical evidence fixture with facts that reports must preserve."""
    analysis = {
        "reason": "shallowest stable measured gain",
        "accepted_samples": 1,
        "rejected_samples": {-40: "thermal limit"},
    }
    if reapply_history is not None:
        analysis["reapply_history"] = reapply_history
    return CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION,
        id="campaign-report-1",
        spec=CampaignSpec("AI soak", 1.0, 60.0, 1.0, 3, True, 90.0),
        workload={"model_ids": [model], "adapter": "llama.cpp"},
        hardware={"gpu": "gpu-0"},
        driver={"name": "mock"},
        profile_inputs={"voltage_offset_mv": 0},
        randomized_order=[0, -20],
        seed=7,
        samples=(CampaignSample(
            index=0, voltage_offset_mv=-20, repeat_index=0, stable=True,
            complete=True, mean_power_w=200.0, max_junction_c=70.0,
            mean_gfx_clock_mhz=2100.0, mean_busy_pct=90.0,
            tokens_per_s=40.0, tokens_per_joule=0.2,
        ),),
        errors=(),
        outcome="completed",
        restore=RestoreOutcome(True, True, "Stock", None),
        started_at="2026-09-23T00:00:00+00:00",
        finished_at="2026-09-23T00:01:00+00:00",
        analysis=analysis,
        proposed_profile={
            "voltage_offset_mv": -20,
            "provenance": {"source": "campaign-campaign-report-1.json"},
        },
        adoption={"confirmed": True, "profile": "AI soak -20"},
    )


def _cells(line: str) -> list[str]:
    """Split one Markdown table row into its cells, honouring `\\|` escapes."""
    stripped = line.strip()
    assert stripped.startswith("|") and stripped.endswith("|"), line
    return [cell.strip() for cell in _CELL_SPLIT.split(stripped[1:-1])]


def _data_rows(markdown: str) -> list[list[str]]:
    """The rows of the steps data table (the one whose first header is Step)."""
    lines = markdown.splitlines()
    header_index = next(i for i, line in enumerate(lines) if line.startswith("| Step |"))
    rows: list[list[str]] = []
    for line in lines[header_index + 2 :]:
        if not line.startswith("|"):
            break
        rows.append(_cells(line))
    return rows


# ---------------------------------------------------------------------------
# load_sweep / choose_score_key
# ---------------------------------------------------------------------------


def test_load_sweep_reads_json_dict(tmp_path):
    path = tmp_path / "sweep.json"
    path.write_text(json.dumps({"gpu": "abc", "steps": []}), encoding="utf-8")
    assert load_sweep(str(path)) == {"gpu": "abc", "steps": []}


def test_load_sweep_non_dict_becomes_empty(tmp_path):
    path = tmp_path / "sweep.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert load_sweep(str(path)) == {}


def test_choose_score_key_prefers_tokens_per_joule():
    steps = [{"tokens_per_joule": 0.2, "efficiency": 900.0}]
    assert choose_score_key(steps) == "tokens_per_joule"


def test_choose_score_key_falls_back_to_efficiency():
    steps = [{"tokens_per_joule": None, "efficiency": 900.0}]
    assert choose_score_key(steps) == "efficiency"


def test_choose_score_key_ignores_non_numeric_values():
    assert choose_score_key([{"tokens_per_joule": "n/a", "efficiency": 5.0}]) == "efficiency"
    assert choose_score_key([{"tokens_per_joule": None, "efficiency": None}]) is None
    assert choose_score_key([]) is None
    assert choose_score_key([1, "x", None]) is None


# ---------------------------------------------------------------------------
# Score honesty
# ---------------------------------------------------------------------------


def test_markdown_reports_tokens_per_joule_and_not_proxy():
    sweep = _tokens_sweep()
    markdown = render_markdown(sweep)
    low = markdown.lower()
    assert choose_score_key(sweep["steps"]) == "tokens_per_joule"
    assert "tokens per joule" in low
    assert "tok/j" in low
    assert "proxy" not in low


def test_markdown_proxy_is_labelled_as_a_proxy():
    sweep = _proxy_sweep()
    markdown = render_markdown(sweep)
    low = markdown.lower()
    assert choose_score_key(sweep["steps"]) == "efficiency"
    assert "proxy" in low
    assert "not a throughput measurement" in low


def test_html_documents_the_same_score_choice():
    tokens_html = render_html(_tokens_sweep())
    assert "tokens per joule" in tokens_html.lower()
    assert "proxy" not in tokens_html.lower()

    proxy_html = render_html(_proxy_sweep())
    assert "proxy" in proxy_html.lower()


# ---------------------------------------------------------------------------
# Canonical campaign records
# ---------------------------------------------------------------------------


def test_campaign_report_data_adapts_samples_without_mutating_the_record():
    campaign = _campaign_record()

    data = campaign_report_data(campaign)

    assert data["gpu"] == "gpu-0"
    assert data["steps"][0]["voltage_offset_mv"] == -20
    assert data["_campaign"]["id"] == "campaign-report-1"
    assert data["_campaign"]["accepted_samples"] == 1
    assert data["_campaign"]["rejected_samples"] == {"-40": "thermal limit"}
    assert campaign.samples[0].voltage_offset_mv == -20


def test_markdown_and_html_name_the_same_campaign_facts():
    campaign = _campaign_record()

    markdown = render_markdown(campaign)
    html_out = render_html(campaign)

    for fact in (
        campaign.id,
        "model-a",
        "shallowest stable measured gain",
        "campaign-campaign-report-1.json",
        "thermal limit",
        "AI soak -20",
    ):
        assert fact in markdown
        assert html.escape(fact) in html_out


def test_campaign_html_escapes_malicious_model_strings():
    campaign = _campaign_record(model='model <script>alert("bad")</script>')

    html_out = render_html(campaign)

    assert 'model &lt;script&gt;alert(&quot;bad&quot;)&lt;/script&gt;' in html_out
    assert '<script>alert("bad")</script>' not in html_out


def test_campaign_report_marks_reapplied_volatile_setting():
    campaign = _campaign_record(reapply_history=[{
        "setting": "voltage_offset_mv", "value": -20,
        "at": 1758600000.0, "reason": "wake from D3cold",
    }])

    markdown = render_markdown(campaign)
    html_out = render_html(campaign)

    assert "Re-applied voltage_offset_mv (wake from D3cold)" in markdown
    assert "does not survive D3cold" in markdown
    assert "Re-applied voltage_offset_mv (wake from D3cold)" in html_out
    assert "does not survive D3cold" in html_out


def test_campaign_report_labels_uncharacterised_reapplied_setting():
    campaign = _campaign_record(reapply_history=[{
        "setting": "some_new_knob", "value": 1,
        "at": 1758600000.0, "reason": "wake from D3cold",
    }])

    markdown = render_markdown(campaign)

    assert "Not characterised on this hardware: some_new_knob" in markdown


def test_campaign_report_distinguishes_absent_from_empty_reapply_history():
    absent = render_markdown(_campaign_record())
    empty = render_markdown(_campaign_record(reapply_history=[]))

    assert "unavailable" in absent
    assert "no re-applies" in empty


def test_best_offset_is_the_highest_stable_score():
    markdown = render_markdown(_tokens_sweep())
    assert "-50 mV" in markdown
    assert "0.201" in markdown


def test_best_offset_absent_when_no_stable_scored_step():
    sweep = _proxy_sweep(steps=[_step(0, 0, efficiency=None, stable=False)])
    markdown = render_markdown(sweep)
    assert "no best offset" in markdown.lower()


# ---------------------------------------------------------------------------
# None handling
# ---------------------------------------------------------------------------


def test_none_fields_render_as_not_measured_in_both_formats():
    sweep = _tokens_sweep(
        steps=[
            _step(
                0,
                0,
                mean_power_w=None,
                max_junction_c=None,
                mean_gfx_clock_mhz=None,
                mean_busy_pct=None,
                tokens_per_s=None,
                tokens_per_joule=None,
                efficiency=None,
                stable=None,
            )
        ],
        floor_mv=None,
        seconds=None,
    )
    markdown = render_markdown(sweep)
    html_out = render_html(sweep)
    assert NOT_MEASURED in markdown
    assert NOT_MEASURED in html_out
    rows = _data_rows(markdown)
    assert len(rows) == 1
    cells = dict(zip([name for name, _k in _row_columns()], rows[0]))
    assert cells["Mean W"] == NOT_MEASURED
    assert cells["Max Tj"] == NOT_MEASURED
    assert cells["tok/J"] == NOT_MEASURED
    assert cells["Efficiency"] == NOT_MEASURED
    assert cells["Stable"] == NOT_MEASURED
    assert "0" not in [cells["Mean W"], cells["Max Tj"], cells["tok/J"]]


def _row_columns() -> tuple[tuple[str, str], ...]:
    from client.report import _TABLE_COLUMNS

    return _TABLE_COLUMNS


# ---------------------------------------------------------------------------
# Security: escaping
# ---------------------------------------------------------------------------


def test_workload_command_markup_is_escaped_in_html():
    sweep = _tokens_sweep(workload_cmd=_SCRIPT_CMD, gpu='0000:c7:00.0<script>bad</script>')
    html_out = render_html(sweep)
    assert "&lt;script&gt;" in html_out
    assert "<script>" not in html_out
    assert "alert(1)" in html_out
    assert "&lt;script&gt;bad&lt;/script&gt;" in html_out


def test_workload_command_pipe_and_newline_survive_markdown():
    sweep = _tokens_sweep(workload_cmd=_SCRIPT_CMD + "\n## Injected\nmore text")
    markdown = render_markdown(sweep)

    assert "\\|" in markdown

    workload_line = next(
        line for line in markdown.splitlines() if line.startswith("| Workload command")
    )
    assert len(_cells(workload_line)) == 2

    rows = _data_rows(markdown)
    assert rows
    assert all(len(row) == 10 for row in rows)
    header = next(
        _cells(line) for line in markdown.splitlines() if line.startswith("| Step |")
    )
    assert len(header) == 10

    # The embedded newline must not be able to start a new Markdown block.
    assert not any(line.strip().startswith("## Injected") for line in markdown.splitlines())
    assert any("Injected" in line for line in markdown.splitlines())


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


def test_empty_steps_list_is_tolerated():
    sweep = _tokens_sweep(steps=[])
    markdown = render_markdown(sweep)
    html_out = render_html(sweep)
    assert markdown.strip()
    assert html_out.strip()
    assert choose_score_key([]) is None
    assert "no best offset" in markdown.lower()
    assert _data_rows(markdown) == []


def test_non_dict_steps_are_tolerated():
    sweep = _tokens_sweep(
        steps=[_step(0, 0, tokens_per_s=38.6, tokens_per_joule=0.2), "garbage", None, 42]
    )
    markdown = render_markdown(sweep)
    html_out = render_html(sweep)
    assert markdown.strip()
    assert html_out.strip()
    assert choose_score_key(sweep["steps"]) == "tokens_per_joule"
    rows = _data_rows(markdown)
    assert len(rows) == 4
    assert all(len(row) == 10 for row in rows)


def test_missing_gpu_key_is_tolerated():
    sweep = _tokens_sweep()
    del sweep["gpu"]
    markdown = render_markdown(sweep)
    html_out = render_html(sweep)
    assert "unknown GPU" in markdown
    assert "unknown GPU" in html_out
    assert markdown.strip() and html_out.strip()


def test_render_never_raises_and_is_never_empty():
    bad_inputs = [
        None,
        {},
        {"steps": None},
        {"steps": "not a list"},
        {"steps": [1, "a", None]},
        {"gpu": 5, "steps": []},
        {"gpu": "x", "floor_mv": "high", "seconds": [], "steps": [{"efficiency": "x"}]},
    ]
    for sweep in bad_inputs:
        assert render_markdown(sweep).strip()
        assert render_html(sweep).strip()


# ---------------------------------------------------------------------------
# Self-containment of the HTML
# ---------------------------------------------------------------------------


def test_html_is_self_contained():
    sweep = _tokens_sweep()
    html_out = render_html(sweep)
    assert "<style>" in html_out
    assert "<svg" in html_out
    assert "<polyline" in html_out
    assert "<script" not in html_out.lower()
    # No external resource reference of any kind: no src= / href= attribute.
    assert "src=" not in html_out
    assert "href=" not in html_out


def test_html_chart_is_a_line_chart_with_labels():
    html_out = render_html(_tokens_sweep())
    assert html_out.count("<polyline") == 1
    assert "voltage offset (mV)" in html_out
    # The most negative offset is on the left, so its pixel x is the smallest.
    coords = re.findall(r'<polyline[^>]*points="([^"]+)"', html_out)
    assert coords
    xs = [float(pair.split(",")[0]) for pair in coords[0].split()]
    assert xs == sorted(xs)


def test_html_chart_without_score_data_still_renders():
    sweep = _tokens_sweep(steps=[_step(0, 0, efficiency=None)])
    html_out = render_html(sweep)
    assert "<svg" in html_out
    assert "No score data to chart." in html_out


# ---------------------------------------------------------------------------
# write_report
# ---------------------------------------------------------------------------


def test_write_report_into_explicit_out_dir(tmp_path):
    sweep_path = tmp_path / "binner-abc-123.json"
    sweep_path.write_text(json.dumps(_tokens_sweep()), encoding="utf-8")
    out_dir = tmp_path / "exports"

    md_path, html_path = write_report(str(sweep_path), out_dir=str(out_dir))

    assert os.path.isabs(md_path) and os.path.isabs(html_path)
    assert os.path.basename(md_path) == "binner-abc-123.md"
    assert os.path.basename(html_path) == "binner-abc-123.html"
    assert os.path.dirname(md_path) == str(out_dir)
    assert os.path.exists(md_path) and os.path.exists(html_path)
    assert os.path.getsize(md_path) > 0
    assert os.path.getsize(html_path) > 0
    with open(md_path, "r", encoding="utf-8") as handle:
        assert handle.read().strip()
    with open(html_path, "r", encoding="utf-8") as handle:
        assert handle.read().strip()


def test_write_report_defaults_next_to_the_sweep(tmp_path):
    sweep_path = tmp_path / "binner-def.json"
    sweep_path.write_text(json.dumps(_proxy_sweep()), encoding="utf-8")

    md_path, html_path = write_report(str(sweep_path))

    assert md_path == str(tmp_path / "binner-def.md")
    assert html_path == str(tmp_path / "binner-def.html")
    assert os.path.exists(md_path) and os.path.exists(html_path)


def test_campaign_report_lists_measured_volatile_settings_even_without_events():
    """The measured VOLATILITY table must reach the report on its own:
    an operator reading a clean campaign still needs to know which
    settings a suspend or cold boot clears."""
    campaign = _campaign_record(reapply_history=[])

    markdown = render_markdown(campaign)
    html_out = render_html(campaign)

    for setting in ("voltage_offset_mv", "power_cap_w", "fan_mode", "fan_curve"):
        assert setting in markdown
        assert setting in html_out
    assert "lost-on-suspend" in markdown
    assert "lost-on-cold-boot" in markdown


def test_report_volatility_table_lists_history_settings_once():
    campaign = _campaign_record(reapply_history=[{
        "setting": "voltage_offset_mv", "value": -20,
        "at": 1000.0, "reason": "wake from D3cold",
    }])

    markdown = render_markdown(campaign)

    # The volatility table lists the setting exactly once (as a
    # "volatile: " bullet), independent of the history line for the event.
    assert markdown.count("- volatile: voltage_offset_mv ") == 1
    assert "wake from D3cold" in markdown
