"""Render a self-contained, script-free Agent Lab comparison and shadow gate."""

from __future__ import annotations

import argparse
import re
from collections import defaultdict
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from html import escape
from math import isqrt
from pathlib import Path

from . import lab_bootstrap
from .lab import COMPARISON_KIND, MAX_ARTIFACT_BYTES, MAX_EVENTS_PER_POLICY, SCHEMA_VERSION, read_input
from .lab_gate import (
    BOOTSTRAP_SCHEMA_VERSION,
    EVIDENCE_SCHEMA_VERSION,
    GATE_KIND,
    LEGACY_GATE_KIND,
    MAX_HOLDOUTS,
    SUPPORTED_GATE_VERSIONS,
    classify_with_sensitivity,
    select_challenger,
    uncovered_ranges,
    validate_gate_plan,
)
from .paper import MAX_BARS, load_json

POLICIES = ("dca", "rule", "agent")
LABELS = {"dca": "Plain DCA", "rule": "Deferral rule", "agent": "Recorded agent"}
METRICS = (
    ("final_equity", "Final equity", False),
    ("max_drawdown", "Max drawdown", True),
    ("mean_exposure", "Mean exposure", True),
    ("fees", "Fees paid", False),
    ("twr", "Time-weighted return", True),
)
DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,40})(?:\.[0-9]{1,128})?\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
STYLE = """
:root { color-scheme: dark; font-family: system-ui, sans-serif; background: #101927; color: #ecf2f7; }
* { box-sizing: border-box; }
body { margin: 0; }
main { max-width: 90rem; margin: auto; padding: clamp(1rem, 3vw, 3rem); }
header { border-bottom: 1px solid #485b71; padding-bottom: 1rem; }
h1 { margin: .25rem 0 .45rem; line-height: 1.15; font-size: clamp(1.7rem, 5vw, 3rem); }
h2 { margin: 0 0 .75rem; }
.kicker { color: #8ae5ba; font-size: .82rem; font-weight: 650; letter-spacing: .12em; }
p, li, dd { line-height: 1.5; }
.note { color: #bfccda; }
section { margin: 2rem 0; }
.grid { display: grid; gap: .75rem; grid-template-columns: repeat(auto-fit, minmax(min(100%, 22rem), 1fr)); }
article, .scroll { border: 1px solid #435974; border-radius: .55rem; background: #182637; }
article { padding: 1rem; }
dl { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: .5rem; margin: 0; }
dt { color: #c1cede; }
dd { margin: 0; font-variant-numeric: tabular-nums; min-width: 0; overflow-wrap: anywhere; }
.scroll { overflow: auto; }
.scroll:focus-visible { outline: 3px solid #8ae5ba; outline-offset: 3px; }
table { width: 100%; border-collapse: collapse; min-width: 50rem; table-layout: fixed; }
th, td { padding: .7rem; text-align: left; vertical-align: top; border-bottom: 1px solid #435974; }
th { color: #8ae5ba; } .timeline th:first-child { width: 11rem; }
tr:last-child td, tbody tr:last-child th { border-bottom: 0; }
.events { list-style: none; padding: 0; margin: 0; }
.events li { margin-bottom: .35rem; padding-left: .55rem; border-left: 3px solid #93a6c5; }
.events .defer { border-color: #fbbf67; } .events .forced { border-color: #f79b92; }
.events .fill { border-color: #76ddaa; } .events .proposal { border-color: #a7b5ff; }
code, time, td, li { overflow-wrap: anywhere; } code { color: #d3e2f6; }
.good { color: #96e5bf; } .bad { color: #ffaba3; }
"""
CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def _object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object")
    return value


def _text(value: object, field: str, limit: int = 160) -> str:
    if (
        not isinstance(value, str) or not 1 <= len(value) <= limit
        or any(
            code < 32 or 127 <= code <= 159 or 0xD800 <= code <= 0xDFFF
            or code in (0x061C, 0x200E, 0x200F) or 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069
            for code in map(ord, value)
        )
    ):
        raise ValueError(f"{field} must be a valid bounded text field")
    return value


def _index(value: object, field: str, upper: int = MAX_BARS - 1) -> int:
    if type(value) is not int or not 0 <= value <= upper:
        raise ValueError(f"{field} must be a supported bar index")
    return value


def _decimal(value: object, field: str) -> Decimal:
    if not isinstance(value, str) or not DECIMAL.fullmatch(value):
        raise ValueError(f"{field} must be a finite fixed-point string")
    return Decimal(value)


def _display_decimal(value: object, field: str, *, percent: bool = False) -> str:
    d = _decimal(value, field)
    if percent:
        # Decimal's scaleb uses the ambient context; move the point without
        # relying on its precision or ambient rounding.
        sign, digits, exponent = d.as_tuple()
        whole, _, fraction = format(Decimal((sign, digits, exponent + 2)), "f").partition(".")
        return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}%"
    return format(d, "f")


def _timestamp(value: object) -> tuple[str, datetime]:
    raw = _text(value, "timestamp", 40)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("invalid ISO bar timestamp") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("bar timestamp must have an explicit offset")
    return raw, dt


def _digest(value: object, field: str) -> str:
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be a SHA-256 digest")
    return value


def _check_version(document: dict, field: str, *supported: int) -> int:
    version = document.get("schema_version")
    if type(version) is not int or version not in supported:
        raise ValueError(f"unsupported {field} schema version")
    return version


def _event_style(kind: str, event: dict) -> tuple[str, str]:
    normalized = kind.lower()
    if "forc" in normalized or "deadline" in normalized or event.get("reason") == "deadline":
        return "forced", "Deadline"
    if "fill" in normalized or "execut" in normalized:
        return "fill", "Fill"
    if kind == "proposal" and event.get("outcome") == "idle":
        return "proposal", "Idle proposal"
    if "defer" in normalized or event.get("outcome") == "defer":
        return "defer", "Deferral"
    if "propos" in normalized or "decision" in normalized:
        return "proposal", "Decision"
    return "other", "Event"


def _event_html(kind: str, event: dict) -> str:
    color, tag = _event_style(kind, event)
    details = []
    for key, value in event.items():
        if key in {"bar", "event", "timestamp"} or value is None:
            continue
        if isinstance(value, (str, bool)) or type(value) is int:
            label = escape(_text(key, "event field name", 48).replace("_", " "))
            text = escape(_text(str(value), "event detail", 160))
            if len(details) < 10:
                details.append(f"{label}: <code>{text}</code>")
    audit = " · ".join(details)
    suffix = f"<br><small>{audit}</small>" if audit else ""
    return f'<li class="{color}"><small>{tag}</small> · <strong>{escape(kind)}</strong>{suffix}</li>'


def _comparison(document: object) -> tuple[dict, str, dict, list[str], list[str]]:
    doc = _object(document, "comparison")
    version = _check_version(doc, "comparison", 1, SCHEMA_VERSION)
    if doc.get("kind") != COMPARISON_KIND:
        raise ValueError("expected an Agent Lab comparison artifact")
    dataset = _object(doc.get("dataset"), "dataset")
    spec = _object(doc.get("spec"), "spec")
    symbol = _text(spec.get("symbol"), "symbol", 80)
    dataset_sha = _digest(dataset.get("sha256"), "comparison dataset hash")
    bar_count = _index(dataset.get("bars"), "dataset bar count", MAX_BARS)
    if not bar_count:
        raise ValueError("comparison dataset is empty")
    participants = _object(doc.get("participants"), "participants")
    if set(participants) != set(POLICIES):
        raise ValueError("comparison must include exactly the DCA, rule and agent participants")

    cards = []
    by_bar: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    times: dict[int, tuple[str, datetime]] = {}
    for key in POLICIES:
        participant = _object(participants[key], key)
        metrics = _object(participant.get("metrics"), f"{key} metrics")
        metric_rows = []
        for field, name, percent in METRICS:
            formatted = _display_decimal(metrics.get(field), f"{key} {field}", percent=percent)
            metric_rows.append(f"<dt>{name}</dt><dd>{escape(formatted)}</dd>")
        cards.append(f"<article><h3>{LABELS[key]}</h3><dl>{''.join(metric_rows)}</dl></article>")
        events = participant.get("events")
        if not isinstance(events, list) or not 1 <= len(events) <= MAX_EVENTS_PER_POLICY:
            raise ValueError(f"{key} events must be a nonempty bounded list")
        last_bar = -1
        for raw in events:
            event = _object(raw, "event")
            if len(event) > 40:
                raise ValueError("event contains too many fields")
            bar = _index(event.get("bar"), "event bar", bar_count - 1)
            if bar < last_bar or bar > last_bar + 1:
                raise ValueError(f"{key} events are not ordered by bar")
            last_bar = bar
            stamp = _timestamp(event.get("timestamp"))
            previous = times.setdefault(bar, stamp)
            if previous[1] != stamp[1]:
                raise ValueError("participants disagree about the timestamp of a bar")
            kind = _text(event.get("event"), "event kind", 80)
            by_bar[bar][key].append(_event_html(kind, event))
        if last_bar != bar_count - 1:
            raise ValueError(f"{key} events do not cover the dataset")

    if (
        times[0][1] != _timestamp(dataset.get("first"))[1]
        or times[bar_count - 1][1] != _timestamp(dataset.get("last"))[1]
    ):
        raise ValueError("event timestamps disagree with dataset bounds")
    if any(times[n - 1][1] >= times[n][1] for n in range(1, bar_count)):
        raise ValueError("bar timestamps must be strictly increasing")

    timeline = []
    for bar, data in sorted(by_bar.items()):
        ts = escape(times[bar][0])
        cells = [
            f'<td><ul class="events">{"".join(data[key])}</ul></td>' if data.get(key)
            else '<td class="note">No recorded event</td>' for key in POLICIES
        ]
        timeline.append(f'<tr><th scope="row">Bar {bar}<br><time datetime="{ts}">{ts}</time></th>{"".join(cells)}</tr>')
    return {"symbol": symbol, "bars": bar_count, "schema_version": version}, dataset_sha, spec, cards, timeline


def _fingerprint_spec(spec: object) -> dict:
    checked = dict(_object(spec, "comparison spec"))
    for name in ("initial_cash", "contribution", "fee_fraction", "slippage_fraction", "rule_dip_fraction"):
        checked[name] = _decimal(checked.get(name), name)
    return checked


def _bootstrap_cells(value: object, size: int) -> str:
    row = _object(value, "holdout bootstrap")
    reasons = {
        "fewer_than_64_bars": "Fewer than 64 bars",
        "irregular_bar_spacing": "Irregular bar spacing",
        "missing_or_unusable_twr": "Unusable TWR path",
    }
    status = row.get("status")
    if status == "unavailable":
        reason = row.get("reason")
        if (set(row) != {"status", "reason"} or not isinstance(reason, str) or reason not in reasons
                or (reason == "fewer_than_64_bars") != (size < lab_bootstrap.MIN_BARS)):
            raise ValueError("invalid bootstrap availability reason")
        return f'<td colspan="3">Unavailable: {reasons[reason]}</td>'
    block = row.get("block_bars")
    if (status != "available" or set(row) != {"status", "block_bars", "return_advantage", "drawdown_reduction"}
            or size < lab_bootstrap.MIN_BARS or type(block) is not int or block != isqrt(size)):
        raise ValueError("invalid holdout bootstrap block size or status")
    cells = [f"<td>{block}</td>"]
    for field in ("return_advantage", "drawdown_reduction"):
        values = row[field]
        if not isinstance(values, list) or len(values) != 2:
            raise ValueError("bootstrap percentile range must contain two endpoints")
        low, high = [_decimal(v, field) for v in values]
        if low > high or (field == "drawdown_reduction" and not -1 <= low <= high <= 1):
            raise ValueError("invalid bootstrap percentile bounds")
        first, last = [_display_decimal(v, field, percent=True) for v in values]
        cells.append(f"<td>{first} to {last}</td>")
    return "".join(cells)


def _gate_html(document: object, comparison_sha: str, comparison_spec: dict, bar_count: int) -> str:
    doc = _object(document, "gate")
    version = _check_version(doc, "gate", *SUPPORTED_GATE_VERSIONS)
    expected_kind = GATE_KIND if version >= 2 else LEGACY_GATE_KIND
    if doc.get("kind") != expected_kind or doc.get("automatic_promotion") is not False:
        raise ValueError("expected a shadow-only Agent Lab gate artifact")
    sha = _digest(doc.get("dataset_sha256"), "gate dataset hash")
    if comparison_sha != sha:
        raise ValueError("gate dataset hash does not match the comparison")
    gate_spec = _object(doc.get("spec"), "gate spec")
    if _fingerprint_spec(gate_spec.get("lab_spec")) != _fingerprint_spec(comparison_spec):
        raise ValueError("gate lab spec does not match the comparison")
    selected = doc.get("selected")
    if not isinstance(selected, str) or selected not in ("rule", "agent"):
        raise ValueError("invalid selected challenger")
    verdict = doc.get("verdict")
    if verdict not in ("review", "reject"):
        raise ValueError("unsupported shadow-gate verdict")
    holdouts = doc.get("holdouts")
    if not isinstance(holdouts, list) or not 2 <= len(holdouts) <= MAX_HOLDOUTS:
        raise ValueError("expected two or more bounded holdout result rows")
    rendered = []
    bootstrap_rows = []
    bootstrap = plan = None
    if version in (BOOTSTRAP_SCHEMA_VERSION, EVIDENCE_SCHEMA_VERSION):
        bootstrap = lab_bootstrap.validate_config(doc.get("bootstrap"))
        plan = validate_gate_plan(gate_spec, bar_count)
        if (version == EVIDENCE_SCHEMA_VERSION) != (plan.evidence is not None):
            raise ValueError("gate report schema does not match the gate plan")
        if plan.evidence is not None and bootstrap["seed"] != plan.evidence.seed:
            raise ValueError("bootstrap seed disagrees with gate plan")
    elif gate_spec.get("version") == 2:
        raise ValueError("gate report schema does not match the gate plan")
    passes = []
    train = _object(doc.get("train"), "training result")
    train_window = train.get("window")
    if not isinstance(train_window, list) or len(train_window) != 2:
        raise ValueError("training requires an explicit [start,end) bar window")
    train_start, previous_end = [_index(x, "training window", bar_count) for x in train_window]
    if train_start >= previous_end:
        raise ValueError("training window is empty or reversed")
    windows = [(train_start, previous_end)]
    training = _object(train.get("scores"), "training scores")
    if plan is not None:
        _digest(train.get("dataset_sha256"), "training dataset hash")
        if tuple(train_window) != plan.train:
            raise ValueError("training result window disagrees with gate plan")
    training_rows = []
    for policy in POLICIES:
        scores = _object(training.get(policy), f"{policy} training scores")
        cells = "".join(
            f'<td>{_display_decimal(scores.get(key), f"{policy} training {key}", percent=percent)}</td>'
            for key, _, percent in METRICS
        )
        training_rows.append(f'<tr><th scope="row">{LABELS[policy]}</th>{cells}</tr>')
    if plan is not None:
        with localcontext(Context(prec=200, rounding=ROUND_HALF_EVEN)):
            if select_challenger(training) != selected:
                raise ValueError("selected challenger disagrees with training scores")
    headers = "".join(f'<th scope="col">{name}</th>' for _, name, _ in METRICS)
    thresholds = _object(gate_spec.get("thresholds"), "gate thresholds")
    advantage_limit = _display_decimal(thresholds.get("min_return_advantage"), "min_return_advantage", percent=True)
    drawdown_limit = _display_decimal(
        thresholds.get("min_drawdown_reduction"), "min_drawdown_reduction", percent=True,
    )
    shortfall_limit = _display_decimal(thresholds.get("max_return_shortfall"), "max_return_shortfall", percent=True)
    minimum_bars = _index(thresholds.get("min_bars"), "minimum window size", bar_count)
    for h in holdouts:
        h = _object(h, "holdout")
        interval = h.get("window")
        if not isinstance(interval, list) or len(interval) != 2:
            raise ValueError("holdout requires an explicit [start,end) bar window")
        start, end = [_index(x, "holdout window", bar_count) for x in interval]
        if start >= end or start < previous_end:
            raise ValueError("holdout window is empty, reversed, or overlaps training/another holdout")
        previous_end = end
        if bootstrap is not None:
            cells = _bootstrap_cells(h.get("bootstrap"), end - start)
            bootstrap_rows.append(f'<tr><th scope="row">[{start}, {end})</th>{cells}</tr>')
        windows.append((start, end))
        passed = h.get("passed")
        if type(passed) is not bool:
            raise ValueError("holdout passed must be boolean")
        passes.append(passed)
        advantage = _display_decimal(h.get("return_advantage"), "return advantage", percent=True)
        reduction = _display_decimal(h.get("drawdown_reduction"), "drawdown reduction", percent=True)
        baseline = _object(h.get("baseline"), "holdout baseline")
        challenger = _object(h.get("challenger"), "holdout challenger")
        base_twr = _display_decimal(baseline.get("twr"), "baseline TWR", percent=True)
        contender_twr = _display_decimal(challenger.get("twr"), "challenger TWR", percent=True)
        reason = _text(h.get("reason"), "holdout reason", 160)
        if plan is not None:
            _digest(h.get("dataset_sha256"), "holdout dataset hash")
            with localcontext(Context(prec=200, rounding=ROUND_HALF_EVEN)):
                gain = _decimal(challenger.get("twr"), "challenger TWR") - _decimal(baseline.get("twr"), "baseline TWR")
                baseline_dd = _decimal(baseline.get("max_drawdown"), "baseline drawdown")
                reduction_score = baseline_dd - _decimal(challenger.get("max_drawdown"), "challenger drawdown")
                if (gain != _decimal(h.get("return_advantage"), "return advantage")
                        or reduction_score != _decimal(h.get("drawdown_reduction"), "drawdown reduction")):
                    raise ValueError("holdout deltas disagree with its policy scores")
                if (passed, reason) != classify_with_sensitivity(gain, reduction_score, plan, h.get("bootstrap")):
                    raise ValueError("holdout decision disagrees with its deltas and gate thresholds")
        result = '<strong class="good">Passed</strong>' if passed else '<strong class="bad">Failed</strong>'
        rendered.append(
            f'<tr><th scope="row">[{start}, {end})</th><td>{base_twr}</td><td>{contender_twr}</td>'
            f'<td>{advantage}</td><td>{reduction}</td>'
            f'<td>{result}</td><td>{escape(reason)}</td></tr>'
        )
    if plan is not None and windows[1:] != plan.holdouts:
        raise ValueError("holdout result windows disagree with gate plan")
    if (verdict == "review") != all(passes):
        raise ValueError("gate verdict disagrees with its holdouts")
    gaps = uncovered_ranges(windows, bar_count)
    if version >= 2:
        recorded = doc.get("uncovered_ranges")
        if (
            not isinstance(recorded, list) or recorded != gaps
            or any(type(index) is not int for interval in recorded for index in interval)
        ):
            raise ValueError("gate uncovered ranges disagree with its windows")
    omitted = ", ".join(f"[{start}, {end})" for start, end in gaps) if gaps else "None"
    calendar = (
        "Contribution dates stay aligned to the full-sample calendar; only contributions "
        "that can complete within a window are included."
        if version >= 2 else "Legacy gate: the contribution calendar restarted at each window."
    )
    sensitivity = ""
    if bootstrap is not None:
        interpretation = 'They do not change the verdict or correct for candidate selection or the two pass criteria. '
        if plan is not None and plan.evidence is not None:
            interpretation = (
                f'This plan requires at least {plan.evidence.min_holdouts} holdouts and '
                f'{plan.evidence.min_total_holdout_bars} holdout bars in total. Both estimates and lower '
                'percentiles must satisfy the same pass criterion in each holdout. An unavailable range '
                'fails the check. This rule does not correct for candidate selection or multiple comparisons. '
            )
        sensitivity = (
            '<h3>Paired holdout sensitivity</h3>'
            f'<p class="note">5th to 95th resampling percentiles, {lab_bootstrap.RESAMPLES} draws, '
            f'seed {bootstrap["seed"]}. Endpoints are percentage points. Both realized TWR paths are '
            'resampled together in blocks. These are descriptive ranges, not confidence intervals. '
            f'{interpretation}'
            'Use offline gate verification to confirm the numerical results against the original bars.</p>'
            '<div class="scroll" tabindex="0" role="region" aria-label="Holdout sensitivity"><table>'
            '<thead><tr><th scope="col">Bars</th><th scope="col">Block bars</th>'
            '<th scope="col">TWR advantage range</th><th scope="col">Drawdown reduction range</th></tr></thead>'
            f'<tbody>{"".join(bootstrap_rows)}</tbody></table></div>'
        )
    label = "Eligible for human review" if verdict == "review" else "Rejected on holdout"
    return (
        '<section aria-labelledby="gate"><h2 id="gate">Shadow gate</h2>'
        f'<p><strong>{label}</strong> · Selected on training: {LABELS[selected]}</p>'
        '<p class="note">Each training or holdout window is resimulated from an independently funded account '
        f'with no carried positions. {calendar} Results are not slices of the full-sample timeline.</p>'
        '<p class="note">Training ranks the two challengers by TWR, then lower drawdown, then the rule on '
        'an exact tie. DCA-relative pass criteria apply only on held-out data.</p>'
        f'<p><strong>Bars not evaluated by the gate:</strong> {omitted}.</p>'
        f'<h3>Training scores [{train_start}, {windows[0][1]})</h3>'
        '<div class="scroll" tabindex="0" role="region" aria-label="Training scores"><table>'
        f'<thead><tr><th scope="col">Policy</th>{headers}</tr></thead><tbody>{"".join(training_rows)}</tbody>'
        '</table></div>'
        '<h3>Holdout criteria</h3>'
        f'<p>Minimum window: {minimum_bars} bars. Pass if TWR advantage is at least {advantage_limit}, '
        f'or if drawdown reduction is at least {drawdown_limit} and TWR shortfall is no more than '
        f'{shortfall_limit}. These thresholds and deltas are in percentage points.</p>'
        '<p class="note">Positive deltas favor the challenger. '
        'This artifact does not authenticate precommitment and never promotes a policy.</p>'
        '<div class="scroll" tabindex="0" role="region" aria-label="Holdout results"><table>'
        '<thead><tr><th scope="col">Bars</th><th scope="col">DCA TWR</th>'
        '<th scope="col">Challenger TWR</th><th scope="col">TWR advantage</th>'
        '<th scope="col">Drawdown reduction</th><th scope="col">Result</th><th scope="col">Reason</th>'
        f'</tr></thead><tbody>{"".join(rendered)}</tbody></table></div>{sensitivity}</section>'
    )


def render_report(comparison: object, gate: object | None = None) -> str:
    """Render validated artifact structure; this is not a simulation or replay verifier."""
    common, sha, spec, cards, timeline = _comparison(comparison)
    gate_content = _gate_html(gate, sha, spec, common["bars"]) if gate is not None else ""
    title = f"Agent Lab · {escape(common['symbol'])}"
    legacy = (
        '<p class="note">Legacy comparison: proposals with no pending contribution were not journaled. '
        'Regenerate the comparison to show them.</p>' if common["schema_version"] == 1 else ""
    )
    prov_fields = (
        ("initial_cash", "Initial cash"), ("contribution", "Contribution per cycle"),
        ("fee_fraction", "Fee"), ("slippage_fraction", "Slippage"), ("rule_dip_fraction", "Dip threshold"),
    )
    fields = [
        f"{label}: <code>{escape(_display_decimal(spec[key], key, percent=key.endswith('_fraction')))}</code>"
        for key, label in prov_fields if key in spec
    ]
    for key, label in (("every_bars", "Contribution interval"), ("max_deferral_bars", "Max deferral")):
        if key in spec:
            n = _index(spec[key], key, MAX_BARS)
            fields.append(f"{label}: <code>{n} bars</code>")
    provenance = f'<p>Dataset SHA-256: <code>{sha}</code></p><p>{" · ".join(fields)}</p>'
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
        f'<title>{title}</title><style>{STYLE}</style></head><body><main>'
        '<header><div class="kicker">QBT / OFFLINE RESEARCH</div>'
        f'<h1>{title}</h1><p>One instrument. Same observations, independent portfolios.</p></header>'
        '<section aria-labelledby="metrics"><h2 id="metrics">Comparison</h2>'
        f'<div class="grid">{"".join(cards)}</div></section>{gate_content}'
        '<section aria-labelledby="timeline"><h2 id="timeline">Side-by-side decision timeline</h2>'
        f'<p class="note">{common["bars"]} bars with recorded events; indices are zero-based. '
        'An idle proposal has no pending contribution. A decision is not a fill. '
        f'A deadline enforces the comparison policy, not a broker order.</p>{legacy}'
        '<div class="scroll" tabindex="0" role="region" aria-label="Decision timeline"><table class="timeline">'
        '<thead><tr><th scope="col">Bar / timestamp</th><th scope="col">Plain DCA</th>'
        '<th scope="col">Deferral rule</th><th scope="col">Recorded agent</th></tr></thead>'
        f'<tbody>{"".join(timeline)}</tbody></table></div></section>'
        '<section aria-labelledby="scope"><h2 id="scope">Provenance and scope</h2>'
        f'{provenance}<p class="note">Initial cash stays uninvested. Returns, drawdown and exposure are '
        'measured on the whole account, so the cash reserve affects the holdout verdict.</p>'
        '<p class="note">Read-only display of local research artifacts after structure validation. '
        'Use comparator replay for execution evidence and gate replay for holdout evidence. '
        'Paper simulation only; no model, broker, promotion, or market-data requests.</p></section>'
        '</main></body></html>\n'
    )


def _read(path: Path) -> object:
    return load_json(read_input(path, max_bytes=MAX_ARTIFACT_BYTES).decode("utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--comparison", required=True, type=Path, help="Agent Lab comparator JSON artifact")
    parser.add_argument("--gate", type=Path, help="optional shadow gate JSON for the same dataset")
    parser.add_argument("--output", type=Path, help="new HTML file (if omitted, print to stdout)")
    args = parser.parse_args()
    try:
        html = render_report(_read(args.comparison), _read(args.gate) if args.gate else None)
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                file.write(html)
        else:
            print(html, end="")
    except (OSError, ValueError, RecursionError) as exc:
        # Invalid artifact details may contain terminal-control or surrogate data
        # if they came from JSON parsing. Escape them before printing diagnostics.
        message = str(exc).encode("ascii", "backslashreplace").decode("ascii")
        parser.exit(2, f"Agent Lab report: {message!r}\n")


if __name__ == "__main__":
    main()
