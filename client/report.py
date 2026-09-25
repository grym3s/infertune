"""Exportable efficiency reports for Binner sweeps.

`client.binner.BinnerRunner` persists one JSON file per sweep. This module
turns such a file into two shareable artifacts:

  - a Markdown report (`render_markdown`)
  - a single self-contained HTML file with an inline SVG chart
    (`render_html`)

Only the standard library is used, and every string taken from the sweep is
escaped before it is embedded. A value that is absent or null is rendered as
the literal text "not measured"; it is never shown as zero.

Two score columns exist:

  - `tokens_per_joule`: a real throughput measurement, present only when a
    throughput source was configured for the sweep.
  - `efficiency`: a synthetic proxy, (mean gfx MHz * mean busy percent) /
    mean power, which exists even when no throughput source was configured.

`choose_score_key` prefers the real measurement and falls back to the proxy.
`render_markdown` and `render_html` state plainly which one they used and
never present the proxy as if it were a throughput measurement.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
from typing import Any, Mapping, Sequence

from client.campaign import CampaignRecord, load_campaign
from client.volatility import VOLATILITY, describe, parse_reapply_events, volatile_settings

#: Literal text used everywhere a value was not measured.
NOT_MEASURED = "not measured"

#: The real throughput score column.
SCORE_TOKENS = "tokens_per_joule"

#: The synthetic proxy score column.
SCORE_EFFICIENCY = "efficiency"

#: Score columns in preference order (real measurement first).
_SCORE_KEYS = (SCORE_TOKENS, SCORE_EFFICIENCY)

#: Data table columns: (display name, step key). "index" and "stable" are
#: handled specially in `_cell_value`.
_TABLE_COLUMNS = (
    ("Step", "index"),
    ("mV", "voltage_offset_mv"),
    ("Mean W", "mean_power_w"),
    ("Max Tj", "max_junction_c"),
    ("Mean gfx MHz", "mean_gfx_clock_mhz"),
    ("Mean busy %", "mean_busy_pct"),
    ("tok/s", "tokens_per_s"),
    ("tok/J", "tokens_per_joule"),
    ("Efficiency", "efficiency"),
    ("Stable", "stable"),
)

#: Control characters that must never reach a Markdown block.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

#: Splits a Markdown table row on unescaped pipe separators.
_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> dict:
    """Return `value` when it is a dict, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def _json_value(value: Any) -> Any:
    """Turn frozen campaign evidence into JSON-shaped report data."""
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple) or isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _evidence_text(value: Any) -> str:
    """Render structured campaign evidence without inventing a measurement."""
    if value is None:
        return NOT_MEASURED
    if isinstance(value, (Mapping, tuple, list)):
        return json.dumps(_json_value(value), sort_keys=True, ensure_ascii=False)
    return str(value)


def campaign_report_data(record: CampaignRecord) -> dict:
    """Adapt immutable campaign evidence to the report's existing data shape.

    The returned dictionary is a rendering adapter only; it never changes the
    canonical record.  Legacy sweep dictionaries deliberately remain accepted
    by the public render functions below.
    """
    if not isinstance(record, CampaignRecord):
        raise TypeError("record must be a CampaignRecord")

    workload = _json_value(record.workload)
    hardware = _json_value(record.hardware)
    analysis = _json_value(record.analysis)
    proposal = _json_value(record.proposed_profile)
    adoption = _json_value(record.adoption)
    models = workload.get("model_ids") if isinstance(workload, dict) else None
    if isinstance(models, (tuple, list)):
        model = ", ".join(str(item) for item in models)
    else:
        model = models if models is not None else (workload.get("model") if isinstance(workload, dict) else None)
    reapply_history = analysis.get("reapply_history") if isinstance(analysis, dict) else None
    volatility = analysis.get("volatility") if isinstance(analysis, dict) else None
    provenance = proposal.get("provenance") if isinstance(proposal, dict) else None

    return {
        "gpu": hardware.get("gpu") or hardware.get("id"),
        "floor_mv": None,
        "step_mv": None,
        "seconds": record.spec.duration_s,
        "workload_cmd": workload.get("command") if isinstance(workload, dict) else None,
        "throughput_source": workload.get("adapter") if isinstance(workload, dict) else None,
        "steps": [_json_value(sample.to_dict()) for sample in record.samples],
        "_campaign": {
            "id": record.id,
            "outcome": record.outcome,
            "workload/model": model,
            "analysis_reason": analysis.get("reason") if isinstance(analysis, dict) else None,
            "proposal": proposal,
            "provenance": provenance,
            "restore": record.restore.to_dict(),
            "adoption": adoption,
            "accepted_samples": analysis.get("accepted_samples") if isinstance(analysis, dict) else None,
            "rejected_samples": analysis.get("rejected_samples") if isinstance(analysis, dict) else None,
            "volatility": volatility,
            "reapply_history": reapply_history,
        },
    }


def _report_data(value: Any) -> dict:
    """Use canonical campaign evidence when supplied, otherwise legacy data."""
    return campaign_report_data(value) if isinstance(value, CampaignRecord) else _as_dict(value)


def _campaign_data(sweep: dict) -> dict:
    value = sweep.get("_campaign")
    return value if isinstance(value, dict) else {}


def _volatility_table_lines() -> list[str]:
    """The measured volatility table itself: every setting this hardware is
    known to clear on a suspend or a cold boot, with its behaviour and the
    measured explanation.  This stands alone — it is true whether or not the
    daemon recorded any re-applies — so an operator learns what is volatile
    before anything goes missing.
    """
    return [
        f"{setting} ({describe(setting).behaviour}): {describe(setting).explanation}"
        for setting in volatile_settings()
    ]


def _volatility_lines(reapply_history: Any) -> list[str]:
    """Render the daemon's re-apply history with the measured volatility
    vocabulary.  Absent history is unavailable, never "nothing re-applied".
    Accepts the frozen campaign-record shape (tuple) as well as raw JSON
    (list).
    """
    if not isinstance(reapply_history, (list, tuple)):
        return ["Re-apply history is unavailable for this campaign."]
    events = parse_reapply_events(reapply_history)
    if not events:
        return ["The daemon recorded no re-applies before this campaign."]
    lines = [
        f"Re-applied {event.setting} ({event.reason}) at {event.at}: {describe(event.setting).explanation}"
        for event in events
    ]
    unknown = sorted({event.setting for event in events if event.setting not in VOLATILITY})
    if unknown:
        lines.append(
            "Not characterised on this hardware: " + ", ".join(unknown)
            + " — behaviour across suspend or cold boot is a placeholder, not a measurement."
        )
    return lines


def _steps_list(sweep: dict) -> list:
    """The raw `steps` list, or an empty list when absent/not a list."""
    raw = sweep.get("steps")
    return raw if isinstance(raw, list) else []


def _step_rows(sweep: dict) -> list[tuple[int, dict]]:
    """Yield (position, step) for every entry of `steps`.

    A step entry that is not a dict becomes an empty dict, so the caller can
    still emit a row for it without ever raising.
    """
    rows: list[tuple[int, dict]] = []
    for position, entry in enumerate(_steps_list(sweep)):
        rows.append((position, entry if isinstance(entry, dict) else {}))
    return rows


def _is_number(value: Any) -> bool:
    """True for a finite int/float, False for bools, strings and None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _number_text(value: Any) -> str:
    """Render a number, or "not measured" when it is not a usable number."""
    return str(value) if _is_number(value) else NOT_MEASURED


def _plain_or(value: Any, default: str) -> str:
    """The string form of `value`, or `default` when it is None/blank."""
    if value is None:
        return default
    text = str(value)
    return default if text.strip() == "" else text


def _md_text(value: Any) -> str:
    """Make a user-controlled string safe to drop into one Markdown block.

    Newlines become spaces so a value can never start a new block, and pipe
    characters are escaped so they can never break a table row.
    """
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub(" ", text)
    text = text.replace("\n", " ").replace("|", "\\|")
    return text


def _gpu_text(sweep: dict) -> str:
    """The GPU id, or a placeholder when the file does not carry one."""
    return _plain_or(sweep.get("gpu"), "unknown GPU")


def _cell_value(step: dict, key: str, position: int) -> str:
    """One table cell, with the two special columns handled here."""
    if key == "index":
        index = step.get("index")
        return _number_text(index) if _is_number(index) else str(position)
    if key == "stable":
        flag = step.get("stable")
        if flag is True:
            return "yes"
        if flag is False:
            return "no"
        return NOT_MEASURED
    return _number_text(step.get(key))


def _score_sentence(score_key: str | None) -> str:
    """The plain-English statement of which score the report ranks by."""
    if score_key == SCORE_TOKENS:
        return (
            "This report ranks each step by tokens per joule (tok/J), a real "
            "throughput measurement taken from the configured throughput source."
        )
    if score_key == SCORE_EFFICIENCY:
        return (
            "This report ranks each step by the efficiency proxy score "
            "(mean gfx clock MHz times mean busy percent divided by mean power). "
            "That value is a proxy, not a throughput measurement."
        )
    return "This sweep carries no usable score, so no step is ranked."


def _score_axis_label(score_key: str | None) -> str:
    if score_key == SCORE_TOKENS:
        return "tokens per joule"
    if score_key == SCORE_EFFICIENCY:
        return "efficiency proxy"
    return "score"


def _score_unit(score_key: str | None) -> str:
    if score_key == SCORE_TOKENS:
        return "tok/J"
    if score_key == SCORE_EFFICIENCY:
        return "efficiency proxy"
    return ""


def _best_step(sweep: dict, score_key: str | None) -> tuple[Any, float, int] | None:
    """The stable step with the highest usable score, or None."""
    if score_key is None:
        return None
    best: tuple[Any, float, int] | None = None
    for position, step in _step_rows(sweep):
        if step.get("stable") is not True:
            continue
        score = step.get(score_key)
        if not _is_number(score):
            continue
        if best is None or float(score) > best[1]:
            best = (step.get("voltage_offset_mv"), float(score), position)
    return best


def _best_offset_sentence(sweep: dict, score_key: str | None) -> str:
    best = _best_step(sweep, score_key)
    if best is None:
        return (
            "No stable step with a usable score was found, so no best offset "
            "is reported."
        )
    offset, score, _position = best
    return (
        f"The best stable offset is {_number_text(offset)} mV, with a score "
        f"of {_number_text(score)} {_score_unit(score_key)}."
    )


def _step_notes(sweep: dict) -> list[tuple[str, str]]:
    """(label, text) pairs for steps that recorded an error or a watchdog."""
    notes: list[tuple[str, str]] = []
    for position, step in _step_rows(sweep):
        index = step.get("index")
        label = str(index) if _is_number(index) else str(position)
        error = step.get("driver_error")
        watchdog = step.get("watchdog_event")
        if error not in (None, ""):
            notes.append((f"Step {label}", f"driver error: {error}"))
        elif watchdog not in (None, ""):
            notes.append((f"Step {label}", f"watchdog event: {watchdog}"))
    return notes


def _caveat_lines(score_key: str | None) -> list[str]:
    lines = [
        "A single sweep is not a stability proof. It characterises one run under one set of conditions.",
        'A field shown as "not measured" was not measured in this sweep. It is not a zero reading and it is not a pass.',
    ]
    if score_key == SCORE_EFFICIENCY:
        lines.append(
            "The efficiency score is a synthetic proxy, so it is not a throughput measurement."
        )
    return lines


def _empty_svg_placeholder(message: str) -> str:
    return f'<text x="385" y="150" text-anchor="middle" class="empty">{html.escape(message)}</text>'


# ---------------------------------------------------------------------------
# Chart
# ---------------------------------------------------------------------------


def _chart_svg(sweep: dict, score_key: str | None) -> str:
    """Build an inline SVG line chart of score against voltage offset.

    The x axis is the voltage offset in mV with the most negative value on
    the left; the y axis is the chosen score. Pure Python, no JavaScript and
    no external asset is referenced.
    """
    points: list[tuple[float, float]] = []
    if score_key is not None:
        for _position, step in _step_rows(sweep):
            offset = step.get("voltage_offset_mv")
            score = step.get(score_key)
            if _is_number(offset) and _is_number(score):
                points.append((float(offset), float(score)))
    points.sort(key=lambda pair: pair[0])

    width, height = 720.0, 330.0
    left, right, top = 80.0, 30.0, 40.0
    bottom_margin = 70.0
    plot_w = width - left - right
    plot_h = height - top - bottom_margin
    axis_bottom = top + plot_h
    axis_right = left + plot_w

    parts: list[str] = [
        f'<svg viewBox="0 0 {int(width)} {int(height)}" role="img" '
        f'aria-label="{html.escape("score versus voltage offset")}">'
    ]
    parts.append(
        f'<rect x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="#0f172a" stroke="none" />'
    )
    parts.append(
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{axis_bottom}" stroke="#64748b" stroke-width="1" />'
    )
    parts.append(
        f'<line x1="{left}" y1="{axis_bottom}" x2="{axis_right}" y2="{axis_bottom}" stroke="#64748b" stroke-width="1" />'
    )
    parts.append(
        f'<text x="{left}" y="{top - 14}" text-anchor="start" class="axis-title">'
        f'{html.escape(_score_axis_label(score_key))}</text>'
    )
    parts.append(
        f'<text x="{left + plot_w / 2:.1f}" y="{axis_bottom + 46:.1f}" text-anchor="middle" '
        f'class="axis-title">voltage offset (mV)</text>'
    )

    if not points:
        parts.append(_empty_svg_placeholder("No score data to chart."))
        parts.append("</svg>")
        return "".join(parts)

    xs = [pair[0] for pair in points]
    ys = [pair[1] for pair in points]
    x_lo, x_hi = min(xs), max(xs)
    y_lo, y_hi = min(ys), max(ys)
    if x_hi - x_lo <= 0:
        x_hi = x_lo + 1.0
    if y_hi - y_lo <= 0:
        y_hi = y_lo + 1.0

    def sx(value: float) -> float:
        return left + (value - x_lo) / (x_hi - x_lo) * plot_w

    def sy(value: float) -> float:
        return axis_bottom - (value - y_lo) / (y_hi - y_lo) * plot_h

    coords = [(round(sx(x), 2), round(sy(y), 2)) for x, y in points]
    polyline = " ".join(f"{x},{y}" for x, y in coords)
    parts.append(
        f'<polyline fill="none" stroke="#38bdf8" stroke-width="2" points="{polyline}" />'
    )
    for x, y in coords:
        parts.append(f'<circle cx="{x}" cy="{y}" r="4" fill="#38bdf8" />')

    parts.append(
        f'<text x="{left - 8:.1f}" y="{top + 4:.1f}" text-anchor="end" class="tick">'
        f'{html.escape(_number_text(y_hi))}</text>'
    )
    parts.append(
        f'<text x="{left - 8:.1f}" y="{axis_bottom + 4:.1f}" text-anchor="end" class="tick">'
        f'{html.escape(_number_text(y_lo))}</text>'
    )
    parts.append(
        f'<text x="{left:.1f}" y="{axis_bottom + 22:.1f}" text-anchor="start" class="tick">'
        f'{html.escape(_number_text(x_lo))}</text>'
    )
    parts.append(
        f'<text x="{axis_right:.1f}" y="{axis_bottom + 22:.1f}" text-anchor="end" class="tick">'
        f'{html.escape(_number_text(x_hi))}</text>'
    )
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


def load_sweep(path: str) -> dict:
    """Read a Binner sweep JSON file into a dict."""
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def choose_score_key(steps: Sequence[dict]) -> str | None:
    """Pick the score column to rank by.

    Returns "tokens_per_joule" when at least one step carries a finite
    numeric value for it, otherwise "efficiency" when at least one step
    carries that, otherwise None.
    """
    for key in _SCORE_KEYS:
        for step in steps or ():
            if isinstance(step, dict) and _is_number(step.get(key)):
                return key
    return None


def render_markdown(sweep: dict | CampaignRecord) -> str:
    """Render a shareable Markdown report for legacy or campaign evidence."""
    sweep = _report_data(sweep)
    campaign = _campaign_data(sweep)
    score_key = choose_score_key(_steps_list(sweep))
    lines: list[str] = []
    if campaign:
        lines.append(f"# RadeonTune campaign report: {_md_text(_evidence_text(campaign.get('id')))}")
    else:
        lines.append(f"# RadeonTune efficiency report: {_md_text(_gpu_text(sweep))}")
    lines.append("")

    lines.append("## Parameters")
    lines.append("")
    lines.append("| Parameter | Value |")
    lines.append("| --- | --- |")
    lines.append(f"| Floor (mV) | {_number_text(sweep.get('floor_mv'))} |")
    lines.append(f"| Step (mV) | {_number_text(sweep.get('step_mv'))} |")
    lines.append(f"| Seconds per step | {_number_text(sweep.get('seconds'))} |")
    lines.append(
        f"| Workload command | {_md_text(_plain_or(sweep.get('workload_cmd'), 'built-in mock load'))} |"
    )
    lines.append(
        f"| Throughput source | {_md_text(_plain_or(sweep.get('throughput_source'), 'none configured'))} |"
    )
    lines.append("")

    if campaign:
        lines.append("## Campaign evidence")
        lines.append("")
        lines.append("| Fact | Value |")
        lines.append("| --- | --- |")
        for label, value in campaign.items():
            lines.append(f"| {_md_text(label)} | {_md_text(_evidence_text(value))} |")
        lines.append("")

    if campaign:
        lines.append("## Volatility and re-applies")
        lines.append("")
        for line in _volatility_table_lines():
            lines.append(f"- volatile: {_md_text(line)}")
        for line in _volatility_lines(campaign.get("reapply_history")):
            lines.append(f"- {_md_text(line)}")
        lines.append("")

    lines.append("## Score")
    lines.append("")
    lines.append(_score_sentence(score_key))
    lines.append("")

    lines.append("## Steps")
    lines.append("")
    lines.append("| " + " | ".join(name for name, _key in _TABLE_COLUMNS) + " |")
    lines.append("| " + " | ".join("---" for _name, _key in _TABLE_COLUMNS) + " |")
    for position, step in _step_rows(sweep):
        cells = [_cell_value(step, key, position) for _name, key in _TABLE_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    notes = _step_notes(sweep)
    if notes:
        lines.append("## Step notes")
        lines.append("")
        for label, text in notes:
            lines.append(f"- {_md_text(label)}: {_md_text(text)}")
        lines.append("")

    lines.append("## Best offset")
    lines.append("")
    lines.append(_best_offset_sentence(sweep, score_key))
    lines.append("")

    lines.append("## Caveats")
    lines.append("")
    for caveat in _caveat_lines(score_key):
        lines.append(f"- {_md_text(caveat)}")
    lines.append("")
    return "\n".join(lines)


def render_html(sweep: dict | CampaignRecord) -> str:
    """Render one self-contained HTML artifact for a sweep.

    Everything is inline: one `<style>` block, one inline `<svg>` chart and
    the data table. No JavaScript, no external stylesheet, no font URL and
    no CDN reference is emitted. Every sweep-derived value is escaped.
    """
    sweep = _report_data(sweep)
    campaign = _campaign_data(sweep)
    score_key = choose_score_key(_steps_list(sweep))

    def esc(value: Any) -> str:
        return html.escape(str(value), quote=True)

    title = (
        f"RadeonTune campaign report: {_evidence_text(campaign.get('id'))}"
        if campaign else f"RadeonTune efficiency report: {_gpu_text(sweep)}"
    )
    head = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{esc(title)}</title>",
        "<style>",
        _STYLE,
        "</style>",
        "</head>",
    ]

    body: list[str] = ["<body>"]
    body.append(f"<h1>{esc(title)}</h1>")

    body.append("<h2>Parameters</h2>")
    body.append('<table class="params">')
    body.append("<thead><tr><th>Parameter</th><th>Value</th></tr></thead>")
    body.append("<tbody>")
    body.append(f"<tr><td>Floor (mV)</td><td>{esc(_number_text(sweep.get('floor_mv')))}</td></tr>")
    body.append(f"<tr><td>Step (mV)</td><td>{esc(_number_text(sweep.get('step_mv')))}</td></tr>")
    body.append(
        f"<tr><td>Seconds per step</td><td>{esc(_number_text(sweep.get('seconds')))}</td></tr>"
    )
    body.append(
        "<tr><td>Workload command</td><td>"
        f"{esc(_plain_or(sweep.get('workload_cmd'), 'built-in mock load'))}</td></tr>"
    )
    body.append(
        "<tr><td>Throughput source</td><td>"
        f"{esc(_plain_or(sweep.get('throughput_source'), 'none configured'))}</td></tr>"
    )
    body.append("</tbody>")
    body.append("</table>")

    if campaign:
        body.append("<h2>Campaign evidence</h2>")
        body.append('<table class="params">')
        body.append("<thead><tr><th>Fact</th><th>Value</th></tr></thead>")
        body.append("<tbody>")
        for label, value in campaign.items():
            body.append(f"<tr><td>{esc(label)}</td><td>{esc(_evidence_text(value))}</td></tr>")
        body.append("</tbody>")
        body.append("</table>")

        body.append("<h2>Volatility and re-applies</h2>")
        body.append("<ul>")
        for line in _volatility_table_lines():
            body.append(f"<li>volatile: {esc(line)}</li>")
        for line in _volatility_lines(campaign.get("reapply_history")):
            body.append(f"<li>{esc(line)}</li>")
        body.append("</ul>")

    body.append("<h2>Score</h2>")
    body.append(f"<p>{esc(_score_sentence(score_key))}</p>")

    body.append("<h2>Chart</h2>")
    body.append(_chart_svg(sweep, score_key))

    body.append("<h2>Steps</h2>")
    body.append('<table class="steps">')
    body.append(
        "<thead><tr>"
        + "".join(f"<th>{esc(name)}</th>" for name, _key in _TABLE_COLUMNS)
        + "</tr></thead>"
    )
    body.append("<tbody>")
    for position, step in _step_rows(sweep):
        cells = "".join(
            f"<td>{esc(_cell_value(step, key, position))}</td>" for _name, key in _TABLE_COLUMNS
        )
        body.append(f"<tr>{cells}</tr>")
    body.append("</tbody>")
    body.append("</table>")

    notes = _step_notes(sweep)
    if notes:
        body.append("<h2>Step notes</h2>")
        body.append("<ul>")
        for label, text in notes:
            body.append(f"<li>{esc(label)}: {esc(text)}</li>")
        body.append("</ul>")

    body.append("<h2>Best offset</h2>")
    body.append(f"<p>{esc(_best_offset_sentence(sweep, score_key))}</p>")

    body.append("<h2>Caveats</h2>")
    body.append("<ul>")
    for caveat in _caveat_lines(score_key):
        body.append(f"<li>{esc(caveat)}</li>")
    body.append("</ul>")

    body.append("</body>")
    body.append("</html>")
    return "\n".join(head + body)


def write_report(sweep_path: str, out_dir: str | None = None) -> tuple[str, str]:
    """Write both artifacts and return (markdown_path, html_path).

    The artifacts are named after the sweep file stem with .md and .html
    suffixes. When `out_dir` is None they are written next to the sweep;
    otherwise `out_dir` is created if needed. Both returned paths are
    absolute and the files are written as UTF-8.
    """
    sweep = load_sweep(sweep_path)
    if "schema_version" in sweep:
        # Campaign files are durable evidence, not legacy sweep dictionaries.
        # Validate the schema before rendering rather than silently dropping
        # unknown fields or a future-version record.
        sweep = load_campaign(sweep_path)
    directory = out_dir if out_dir is not None else os.path.dirname(os.path.abspath(sweep_path))
    os.makedirs(directory, exist_ok=True)
    stem = os.path.splitext(os.path.basename(sweep_path))[0]
    markdown_path = os.path.abspath(os.path.join(directory, stem + ".md"))
    html_path = os.path.abspath(os.path.join(directory, stem + ".html"))
    with open(markdown_path, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(sweep))
    with open(html_path, "w", encoding="utf-8") as handle:
        handle.write(render_html(sweep))
    return markdown_path, html_path


_STYLE = """
body { font-family: system-ui, -apple-system, "Segoe UI", Arial, sans-serif;
       margin: 0; padding: 2rem; background: #0b1120; color: #e2e8f0; }
h1 { font-size: 1.5rem; margin: 0 0 1rem 0; }
h2 { font-size: 1.1rem; margin: 2rem 0 0.5rem 0; }
p { line-height: 1.5; }
table { border-collapse: collapse; margin: 1rem 0; font-size: 0.9rem; }
table.params { width: auto; min-width: 22rem; }
table.steps { width: 100%; }
th, td { border: 1px solid #334155; padding: 0.35rem 0.6rem; text-align: right; }
th:first-child, td:first-child { text-align: left; }
table.params td:last-child { text-align: left; }
th { background: #1e293b; color: #f1f5f9; }
tbody tr:nth-child(even) { background: #0f172a; }
svg { background: #0f172a; border-radius: 6px; max-width: 100%; height: auto; }
text { fill: #cbd5e1; font-size: 12px; font-family: system-ui, Arial, sans-serif; }
.tick { fill: #94a3b8; }
.axis-title { fill: #e2e8f0; font-size: 13px; }
.empty { fill: #f87171; font-size: 14px; }
"""
