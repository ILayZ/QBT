"""Preregister fixed-cadence Agent Lab experiments and capture shadow observations locally."""

import argparse
import io
import os
import re
import sqlite3
import sys
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, localcontext
from pathlib import Path

from .lab import MAX_DECISIONS_PER_POLICY, MAX_INPUT_BYTES, SPEC_FIELDS, contribution_schedule, read_input
from .lab_gate import validate_gate_plan
from .paper import MAX_BARS, InvalidInput, decimal_text, hash_bytes, json_bytes, load_json, parse_decimal

SHA = re.compile(r"[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
IDENTITY = {"feed_id", "model_id", "prompt_sha256"}
CAPTURE_FIELDS = IDENTITY | {"bar_open", "open", "close", "proposal", "cost_usd"}
PLAN_FIELDS = IDENTITY | {"version", "engine_git_sha", "start", "end", "bar_seconds", "gate"}
SCHEMA = """
CREATE TABLE registration (id INTEGER PRIMARY KEY CHECK(id=1), seal BLOB NOT NULL, sha TEXT NOT NULL);
CREATE TABLE capture (slot INTEGER PRIMARY KEY CHECK(slot>=0), payload BLOB NOT NULL, sha TEXT NOT NULL);
"""


class SlotExpired(InvalidInput):
    """The expected record's receipt window passed; this run cannot finish."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clock_utc(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise InvalidInput("clock must return a timezone-aware datetime")
    try:
        return value.astimezone(timezone.utc)
    except OverflowError as error:
        raise InvalidInput("clock is outside the UTC timestamp range") from error


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds" if value.microsecond else "seconds").replace("+00:00", "Z")


def _parse_stamp(value: object, *, precise: bool = False) -> datetime:
    if not isinstance(value, str) or not (
        STAMP.fullmatch(value) or precise and re.fullmatch(r"[0-9T:-]{19}\.[0-9]{6}Z", value)
    ):
        raise InvalidInput("timestamps must use UTC ISO format YYYY-MM-DDTHH:MM:SSZ")
    moment = datetime.fromisoformat(value)
    if _stamp(moment) != value:
        raise InvalidInput("timestamp is not canonical UTC")
    return moment


def _object(raw: object, fields: set[str], what: str) -> dict:
    if not isinstance(raw, dict) or set(raw) != fields:
        raise InvalidInput(f"{what} requires exactly: {', '.join(sorted(fields))}")
    return raw


def _bar_size(plan: dict) -> int:
    delta = _parse_stamp(plan["end"]) - _parse_stamp(plan["start"])
    return delta // timedelta(seconds=plan["bar_seconds"])


def _validate_plan(raw: object) -> dict:
    plan = _object(raw, PLAN_FIELDS, "plan")
    if type(plan["version"]) is not int or plan["version"] != 1:
        raise InvalidInput("unsupported forward plan version")
    for key in ("feed_id", "model_id"):
        if not isinstance(plan[key], str) or not ID.fullmatch(plan[key]):
            raise InvalidInput(f"{key} must name a pinned feed or model")
    for key, pattern in (("engine_git_sha", REVISION), ("prompt_sha256", SHA)):
        if not isinstance(plan[key], str) or not pattern.fullmatch(plan[key]):
            raise InvalidInput(f"invalid {key}")
    start, end = _parse_stamp(plan["start"]), _parse_stamp(plan["end"])
    seconds = plan["bar_seconds"]
    if type(seconds) is not int or not 1 <= seconds <= 86400:
        raise InvalidInput("bar_seconds must be an integer between 1 and 86400")
    step = timedelta(seconds=seconds)
    length, remainder = divmod(end - start, step)
    if not 9 <= length <= MAX_BARS or remainder:
        raise InvalidInput(f"plan must span between 9 and {MAX_BARS} whole, fixed-cadence bars")
    try:
        # The final observation is allowed up to one cadence after its close.
        _ = end + step
    except OverflowError as error:
        raise InvalidInput("final receipt window is outside the UTC timestamp range") from error
    gate_keys = {"version", "lab_spec", "train", "holdouts", "thresholds"}
    if isinstance(plan["gate"], dict) and plan["gate"].get("version") == 2:
        gate_keys.add("evidence")
    gate = _object(plan["gate"], gate_keys, "plan gate template")
    lab = _object(gate["lab_spec"], SPEC_FIELDS - {"agent_actions"}, "plan comparator template")
    validated = validate_gate_plan({**gate, "lab_spec": {**lab, "agent_actions": ["defer"] * length}}, length)
    schedule = contribution_schedule(length, validated.lab_spec, 0)
    if len(schedule) * (lab["max_deferral_bars"] + 1) > MAX_DECISIONS_PER_POLICY:
        raise InvalidInput("plan exceeds the comparison decision limit")
    return plan


@contextmanager
def _connect(path: Path):
    # Opening an unknown or missing path must not silently create a journal.
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        yield conn
    finally:
        conn.close()


def register(path: Path, raw: object, *, clock: Callable[[], datetime] = _now) -> dict:
    plan = _validate_plan(raw)
    start = _parse_stamp(plan["start"])
    now = _clock_utc(clock)
    if now >= start:
        raise InvalidInput("register before the first bar opens")
    seal = {"kind": "qbt.agent_lab.forward_registration", "registered_at": _stamp(now), "plan": plan}
    payload = json_bytes(seal)
    digest = hash_bytes(payload)

    # Commit and close SQLite before publishing the name. A crash before link
    # can leave a private temp directory, never a partial public journal.
    # Hard linking within the same filesystem fails rather than replacing a winner.
    with tempfile.TemporaryDirectory(prefix=".qbt-forward-", dir=path.parent) as directory:
        staged = Path(directory) / "journal.sqlite3"
        os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with _connect(staged) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript("BEGIN IMMEDIATE; " + SCHEMA)
            conn.execute("INSERT INTO registration VALUES (1, ?, ?)", (payload, digest))
            conn.commit()
        if _clock_utc(clock) >= start:
            raise InvalidInput("first bar opened before registration could be published")
        os.link(staged, path)
        if os.name == "posix":
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
    return {**seal, "registration_sha256": digest}


def _get_registration(conn: sqlite3.Connection) -> tuple[dict, str]:
    row = conn.execute("SELECT seal, sha FROM registration WHERE id=1").fetchone()
    if row is None or hash_bytes(row[0]) != row[1]:
        raise InvalidInput("registration digest mismatch")
    seal = _object(load_json(row[0].decode("utf-8")), {"kind", "registered_at", "plan"}, "registration")
    if seal["kind"] != "qbt.agent_lab.forward_registration":
        raise InvalidInput("wrong registration kind")
    plan = _validate_plan(seal["plan"])
    if _parse_stamp(seal["registered_at"], precise=True) >= _parse_stamp(plan["start"]):
        raise InvalidInput("journal was not registered before the first bar")
    return seal, row[1]


def _bounds(plan: dict, slot: int) -> tuple[datetime, datetime, datetime]:
    if not 0 <= slot < _bar_size(plan):
        raise InvalidInput("capture is already complete")
    step = timedelta(seconds=plan["bar_seconds"])
    opening = _parse_stamp(plan["start"]) + step * slot
    return opening, opening + step, opening + 2 * step


def _record_data(plan: dict, slot: int, raw: object, now: datetime, parent: str) -> dict:
    opening, closing, deadline = _bounds(plan, slot)
    if now >= deadline:
        raise SlotExpired(f"slot {slot} deadline passed at {_stamp(deadline)}; experiment cannot complete")
    row = _object(raw, CAPTURE_FIELDS, "capture")
    if _parse_stamp(row["bar_open"]) != opening:
        raise InvalidInput("capture is duplicate, skipped or out of order")
    if now < closing:
        raise InvalidInput("receipt must be at or after bar close")
    if any(row[key] != plan[key] for key in IDENTITY):
        raise InvalidInput("capture feed, model or prompt differs from registration")
    if row["proposal"] not in ("buy", "defer"):
        raise InvalidInput("proposal must be buy or defer")
    observation = {
        "bar_open": _stamp(opening), "bar_close": _stamp(closing), "feed_id": plan["feed_id"],
        "symbol": plan["gate"]["lab_spec"]["symbol"],
        **{key: decimal_text(parse_decimal(row[key], key, positive=True)) for key in ("open", "close")},
    }
    return {
        "slot": slot, "observation": observation, "observation_sha256": hash_bytes(json_bytes(observation)),
        "proposal": row["proposal"], "received_at": _stamp(now), "previous_sha256": parent,
        "cost_usd": decimal_text(parse_decimal(row["cost_usd"], "cost_usd")),
    }


def _verified_rows(conn: sqlite3.Connection, seal: dict, parent: str) -> list[dict]:
    rows = []
    plan = seal["plan"]
    for i, (slot, payload, digest) in enumerate(conn.execute("SELECT * FROM capture ORDER BY slot")):
        if slot != i or hash_bytes(payload) != digest:
            raise InvalidInput("capture sequence or digest mismatch")
        saved = load_json(payload.decode("utf-8"))
        observation = saved["observation"]
        inputs = {
            **{key: plan[key] for key in IDENTITY},
            **{key: observation[key] for key in ("bar_open", "open", "close")},
            **{key: saved[key] for key in ("proposal", "cost_usd")},
        }
        rebuilt = _record_data(plan, slot, inputs, _parse_stamp(saved["received_at"], precise=True), parent)
        if json_bytes(rebuilt) != payload:
            raise InvalidInput("capture evidence does not match the registration or previous record")
        rows.append({**saved, "record_sha256": digest})
        parent = digest
    return rows


def record(path: Path, raw: object, *, clock: Callable[[], datetime] = _now) -> dict:
    with _connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        seal, origin = _get_registration(conn)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='collector_config'").fetchone():
            raise InvalidInput("manual records are disabled for a collector-configured journal")
        latest = conn.execute("SELECT slot, sha FROM capture ORDER BY slot DESC LIMIT 1").fetchone()
        slot, parent = (0, origin) if latest is None else (latest[0] + 1, latest[1])
        payload = _record_data(seal["plan"], slot, raw, _clock_utc(clock), parent)
        encoded = json_bytes(payload)
        digest = hash_bytes(encoded)
        conn.execute("INSERT INTO capture VALUES (?, ?, ?)", (slot, encoded, digest))
        conn.commit()
    return {**payload, "record_sha256": digest}


def status(path: Path, *, clock: Callable[[], datetime] = _now) -> dict:
    with _connect(path) as conn:
        conn.execute("BEGIN")
        seal, origin = _get_registration(conn)
        count = conn.execute("SELECT count(*) FROM capture").fetchone()[0]
        size = _bar_size(seal["plan"])
    now = _clock_utc(clock)
    bounds = None if count == size else _bounds(seal["plan"], count)
    expired_at = bounds[-1] if bounds and now >= bounds[-1] else None
    return {
        "registration_sha256": origin, "captured": count, "expected": size,
        "expired": expired_at is not None, "expired_slot": count if expired_at else None,
        "expired_at": _stamp(expired_at) if expired_at else None,
        "next_bar_open_close_deadline": [_stamp(t) for t in bounds] if bounds and not expired_at else None,
    }


def export(path: Path) -> bytes:
    with _connect(path) as conn:
        conn.execute("BEGIN")
        seal, origin = _get_registration(conn)
        rows = _verified_rows(conn, seal, origin)
    plan = seal["plan"]
    if len(rows) != _bar_size(plan):
        raise InvalidInput("capture is incomplete; no replay can be exported")
    gate = plan["gate"]
    reset = {0, gate["train"][0], *(window[0] for window in gate["holdouts"])}
    actions = ["defer" if i in reset else rows[i - 1]["proposal"] for i in range(len(rows))]
    lab = {**gate["lab_spec"], "agent_actions": actions}
    gate = {**gate, "lab_spec": lab}
    bars_csv = "timestamp,open,close\n" + "".join(
        "{bar_open},{open},{close}\n".format(**row["observation"]) for row in rows
    )
    with localcontext(Context(prec=32)):
        cost = sum((Decimal(row["cost_usd"]) for row in rows), Decimal(0))
    evidence = {
        **seal, "registration_sha256": origin, "journal_head_sha256": rows[-1]["record_sha256"],
        "rows": rows, "reported_total_cost_usd": decimal_text(cost), "application_delay_bars": 1,
        "reset_bars": sorted(reset), "bars_sha256": hash_bytes(bars_csv.encode("ascii")),
        "comparison_spec_sha256": hash_bytes(json_bytes(lab) + b"\n"),
        "gate_spec_sha256": hash_bytes(json_bytes(gate) + b"\n"),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("bars.csv"), bars_csv)
        for name, value in (("comparison-spec.json", lab), ("shadow-spec.json", gate), ("evidence.json", evidence)):
            archive.writestr(zipfile.ZipInfo(name), json_bytes(value) + b"\n")
    return buffer.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("register", "record", "status", "export"):
        sub = commands.add_parser(name)
        sub.add_argument("--journal", type=Path, required=True)
        if name in ("register", "record"):
            sub.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "export":
            sys.stdout.buffer.write(export(args.journal))
            return
        if args.command == "status":
            result = status(args.journal)
        else:
            raw = load_json(read_input(args.input, max_bytes=MAX_INPUT_BYTES).decode("utf-8"))
            result = (register if args.command == "register" else record)(args.journal, raw)
        sys.stdout.buffer.write(json_bytes(result) + b"\n")
    except (OSError, ValueError, ArithmeticError, sqlite3.Error, KeyError, TypeError, RecursionError) as error:
        parser.exit(2, f"Agent Lab forward: {str(error)!r}\n")


if __name__ == "__main__":
    main()
