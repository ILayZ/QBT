"""Conservative, PostgreSQL-backed rule-draft spend reservations."""

import os
import re
from dataclasses import dataclass
from datetime import timedelta, timezone
from uuid import uuid4

from shared import connect

MAX_DAILY_NANO_USD = 1_000_000_000_000
MAX_RATE_NANO_USD = 10_000_000
MAX_TOKENS = 65_536
ENVELOPE_TOKEN_ALLOWANCE = 256

SETTINGS = {
    "daily": ("QBT_LLM_DRAFT_DAILY_BUDGET_NANO_USD", MAX_DAILY_NANO_USD),
    "input_limit": ("QBT_LLM_DRAFT_INPUT_TOKEN_LIMIT", MAX_TOKENS),
    "output_limit": ("QBT_LLM_DRAFT_OUTPUT_TOKEN_LIMIT", MAX_TOKENS),
    "input_rate": ("QBT_LLM_DRAFT_INPUT_NANO_USD_PER_TOKEN", MAX_RATE_NANO_USD),
    "output_rate": ("QBT_LLM_DRAFT_OUTPUT_NANO_USD_PER_TOKEN", MAX_RATE_NANO_USD),
}


@dataclass(frozen=True)
class DraftBudget:
    daily: int
    input_limit: int
    output_limit: int
    input_rate: int
    output_rate: int

    @property
    def reservation(self):
        return self.input_limit * self.input_rate + self.output_limit * self.output_rate

    def fits(self, system, prompt):
        # Conservative UTF-8 byte budget plus room for provider message framing.
        try:
            size = len(system.encode("utf-8")) + len(prompt.encode("utf-8"))
        except UnicodeError:
            return False
        return size + ENVELOPE_TOKEN_ALLOWANCE <= self.input_limit

    def usage(self, receipt):
        if not isinstance(receipt, dict):
            return "usage_unknown", None, None, None
        def counter(name):
            value = receipt.get(name)
            return value if type(value) is int and 0 <= value <= 1_000_000_000 else None

        inputs, outputs = counter("prompt_tokens"), counter("completion_tokens")
        cost = (inputs * self.input_rate + outputs * self.output_rate
                if inputs is not None and outputs is not None else None)
        if ((inputs is not None and inputs > self.input_limit)
                or (outputs is not None and outputs > self.output_limit)):
            return "overage", cost, inputs, outputs
        if cost is None:
            return "usage_unknown", None, None, None
        return "observed", cost, inputs, outputs


def configured_budget():
    values = {field: os.environ.get(name) for field, (name, _) in SETTINGS.items()}
    if all(value is None for value in values.values()):
        return None
    if any(value is None or not re.fullmatch(r"[1-9][0-9]{0,12}", value)
           or int(value) > SETTINGS[field][1] for field, value in values.items()):
        raise ValueError("Invalid rule draft budget configuration")
    budget = DraftBudget(**{field: int(value) for field, value in values.items()})
    if budget.reservation > budget.daily or budget.input_limit <= ENVELOPE_TOKEN_ALLOWANCE:
        raise ValueError("Invalid rule draft budget configuration")
    return budget


class DraftRejected(Exception):
    def __init__(self, reason):
        self.reason = reason


def reserve(project_id, budget):
    with connect(timeout=3) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        db.execute("SET LOCAL lock_timeout = '2s'")
        db.execute("SET LOCAL statement_timeout = '3s'")
        # A separate transaction per request, committed before external I/O.
        # Hash collisions only serialize unrelated projects; accounting is keyed
        # on the full UUID. READ COMMITTED lets the waiter see the prior insert.
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 273))", (str(project_id),))
        now = db.execute("SELECT clock_timestamp() AS ts").fetchone()["ts"]
        utc_day = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = now - timedelta(minutes=1)
        usage = db.execute("""
            SELECT count(*) FILTER (WHERE reserved_at > %(cutoff)s) AS recent,
                   coalesce(sum(reserved_nano_usd) FILTER (WHERE reserved_at >= %(day)s), 0) AS reserved,
                   min(daily_limit_nano_usd) FILTER (WHERE reserved_at >= %(day)s) AS admitted_limit,
                   coalesce(bool_or(state = 'overage') FILTER (WHERE reserved_at >= %(day)s), false) AS blocked
            FROM qbt_rule_draft_calls
            WHERE project_id = %(project)s AND reserved_at >= least(%(cutoff)s, %(day)s)
        """, {"project": project_id, "day": utc_day, "cutoff": cutoff}).fetchone()
        if usage["blocked"]:
            raise DraftRejected("overage")
        if usage["recent"] >= 10:
            raise DraftRejected("rate")
        limit = min(budget.daily, usage["admitted_limit"] or budget.daily)
        if usage["reserved"] + budget.reservation > limit:
            raise DraftRejected("budget")
        call_id = uuid4()
        db.execute("""
            INSERT INTO qbt_rule_draft_calls
              (id, project_id, reserved_at, reserved_nano_usd, daily_limit_nano_usd)
            VALUES (%s, %s, %s, %s, %s)
        """, (call_id, project_id, now, budget.reservation, limit))
    return call_id


def finish(project_id, call_id, state, estimated_cost=None, input_tokens=None, output_tokens=None):
    with connect(timeout=3) as db:
        db.execute("SET LOCAL lock_timeout = '2s'")
        db.execute("SET LOCAL statement_timeout = '3s'")
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 273))", (str(project_id),))
        if db.execute("""
            UPDATE qbt_rule_draft_calls SET state = %s, estimated_nano_usd = %s,
                input_tokens = %s, output_tokens = %s, finished_at = clock_timestamp()
            WHERE project_id = %s AND id = %s AND state = 'reserved'
        """, (state, estimated_cost, input_tokens, output_tokens, project_id, call_id)).rowcount != 1:
            raise RuntimeError("Rule draft reservation is not pending")
