"""Offline RX-01 importer. See README-rx-import.md for the private bundle contract."""

import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path


class InvalidBundle(ValueError):
    """Only fixed diagnostic strings may cross the CLI boundary."""


def require(condition, reason="invalid record"):
    if not condition:
        raise InvalidBundle(reason)


def stamp(raw):
    require(isinstance(raw, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", raw))
    return datetime.fromisoformat(raw[:-1]).isoformat(timespec="microseconds") + "Z"


def amount(raw):
    require(isinstance(raw, str) and re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,24})?", raw))
    return format(Decimal(raw).normalize(), "f")


def currency(raw):
    require(isinstance(raw, str) and re.fullmatch("[A-Z0-9]{1,20}", raw))
    return raw


def leg(raw):
    if raw is None:
        return None
    result = {"currency": currency(raw["currency"]), "amount": amount(raw["amount"]),
              "account": raw["account"]["type"]}
    require(result["account"] in {"revolut_x", "revolut", "external_crypto"})
    if "fee" in raw or "fee_currency" in raw:
        result.update(fee=amount(raw["fee"]), fee_currency=currency(raw["fee_currency"]))
    return result


def event(row):
    require(isinstance(row["id"], str) and row["id"])
    require(row["type"] in {"receive", "send", "buy", "sell", "stake", "un_stake", "reward"})
    require(row["status"] in {"completed", "cancelled", "reverted", "failed", "pending"})
    created = stamp(row["created_date"])
    settled = stamp(row["processed_date"]) if row.get("processed_date") else None
    require(settled is None or settled >= created)
    require(settled or row["status"] != "completed", "missing settlement")
    return dict(id=row["id"], created=created, settled=settled, status=row["status"], type=row["type"],
                source=leg(row.get("source")), destination=leg(row.get("destination")),
                order_id=row.get("order_id"), transfer_id=row.get("transfer_id"))


def collect(bundle, start, end):
    """Verify coverage independently of the connector's summary and pagination order."""
    accounts = bundle["accounts"]
    require(accounts and len(accounts) == len(set(accounts)))
    require(all(type(a) is int and (a == 0 or 65 <= a <= 127) for a in accounts))
    through = dict.fromkeys(accounts)
    unique = {}
    for window in sorted(bundle["windows"], key=lambda w: (w["account"], stamp(w["start"]), stamp(w["end"]))):
        account = window["account"]
        left, right = stamp(window["start"]), stamp(window["end"])
        require(type(account) is int and account in through and start <= left <= right <= end)
        require(left <= (through[account] or start), "window gap")
        through[account] = max(right, through[account] or start)
        pages = {p["cursor"]: p for p in window["pages"]}
        require(len(pages) == len(window["pages"]), "duplicate cursor")
        cursor, seen = "", set()
        while True:
            require(cursor in pages, "missing or cyclic page")
            page = pages.pop(cursor)
            require(isinstance(page["data"], list))
            for raw in page["data"]:
                row = event(raw)
                require(left <= row["created"] <= right, "out of window")
                key = (account, row["id"])
                require(unique.setdefault(key, row) == row, "conflicting duplicate")
                seen.add(key)
            cursor = page["metadata"]["next_cursor"]
            require(isinstance(cursor, str))
            if not cursor:
                break
        require(not pages, "unreachable page")
        require(type(window["expected_count"]) is int and len(seen) == window["expected_count"], "count mismatch")
    require(all(t == end for t in through.values()), "incomplete period")
    return [dict(row, account=account) for (account, _), row in sorted(unique.items())]


def classify(row):
    src, dst = row["source"], row["destination"]
    a, b = src and src["account"], dst and dst["account"]
    x, kind = "revolut_x", row["type"]
    if kind in {"buy", "receive"} and a == "revolut" and b == x:
        require(src["currency"] == "EUR", "unknown fiat funding")
        return "deposit", src
    if kind == "receive" and a == "external_crypto" and b == x:
        require(src["currency"] == dst["currency"], "crypto currency mismatch")
        return "deposit", src
    if kind == "send" and a == x and b in {"revolut", "external_crypto"}:
        return "withdrawal", src
    if kind in {"send", "receive"} and a == b == x:
        require(row["transfer_id"] and src["currency"] == dst["currency"], "unlinked transfer")
        require(src["amount"] == dst["amount"], "transfer mismatch")
        return "internal", None
    if kind in {"buy", "sell"} and a == b == x:
        return "trade", None
    if kind == "reward" and a is None and b == x:
        return kind, None
    if kind in {"stake", "un_stake"} and x in (a, b) and {a, b} <= {x, None}:
        return kind, None
    raise InvalidBundle("unknown funding classification")


def flow(at, kind, value):
    require(Decimal(value["amount"]) > 0, "zero funding")
    return dict(available_at=at, kind=kind, currency=value["currency"], amount=value["amount"])


def reconcile(flows, statements):
    totals = defaultdict(Decimal)
    for entry in flows:
        key = (entry["available_at"][:7], entry["kind"], entry["currency"])
        totals[key] += Decimal(entry["amount"])
    expected = {}
    for item in statements:
        key = (item["month"], item["kind"], currency(item["currency"]))
        require(re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", key[0]))
        require(key[1] in {"deposit", "opening", "withdrawal"} and key not in expected)
        expected[key] = Decimal(amount(item["amount"]))
    result = []
    for key in sorted(totals.keys() | expected.keys()):
        residual = None if key not in expected else format(totals[key] - expected[key], "f")
        result.append(dict(month=key[0], kind=key[1], currency=key[2],
                           observed=format(totals[key], "f"), residual=residual))
    return result


def normalize(bundle):
    with localcontext() as ctx:
        ctx.prec = 64
        require(bundle["schema"] == "rx-import-v1")
        start, end = stamp(bundle["start"]), stamp(bundle["cutoff"])
        require(start <= end)
        rows = collect(bundle, start, end)
        flows = [flow(start, "opening", dict(currency=currency(c), amount=amount(n)))
                 for c, n in bundle["opening"].items()]
        transfers = defaultdict(list)
        for row in rows:
            if row["status"] != "completed" or row["settled"] > end:
                row["classification"] = "excluded"
                continue
            category, value = classify(row)
            row["classification"] = category
            if value:
                flows.append(flow(row["settled"], category, value))
            if category == "internal":
                transfers[row["transfer_id"]].append(row)
        for pair in transfers.values():
            require(len(pair) == 2 and {r["type"] for r in pair} == {"send", "receive"}, "missing transfer leg")
            require(pair[0]["account"] != pair[1]["account"] and pair[0]["source"] == pair[1]["source"]
                    and pair[0]["destination"] == pair[1]["destination"], "transfer mismatch")
        order = {"opening": 0, "deposit": 1, "withdrawal": 2}
        flows.sort(key=lambda f: (f["available_at"], order[f["kind"]], f["currency"], Decimal(f["amount"])))
        rows.sort(key=lambda r: (r["settled"] or r["created"], r["account"], r["id"]))
        return flows, rows, reconcile(flows, bundle.get("statements", []))


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate JSON key")
    return fields


def main(args):
    try:
        require(len(args) == 2, "expected private bundle and new output directory")
        source, out = (Path(arg).resolve() for arg in args)
        root = Path(__file__).resolve().parents[2]
        require(not source.is_relative_to(root) and not out.is_relative_to(root), "use paths outside checkout")
        results = normalize(json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=unique_fields))
        out.mkdir(mode=0o700)
        mismatch = any(item["residual"] is not None and Decimal(item["residual"]) for item in results[2])
        for name, items in zip(("reconciliation", "ledger", "funding"), reversed(results), strict=True):
            if mismatch and name == "funding":
                print("Statement mismatch. Review private reconciliation.", file=sys.stderr)
                return 3
            with (out / (name + ".jsonl")).open("x", encoding="utf-8") as file:
                for item in items:
                    file.write(json.dumps(item, sort_keys=True) + "\n")
        return 0
    except InvalidBundle as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError, RecursionError):
        print("Invalid private input or inaccessible output.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
