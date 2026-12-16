"""Manual QBT timing experiment. The CLI is dry-run only."""
import argparse
import base64
import binascii
import hashlib
import json
import os
import re
from pathlib import Path

from apps.agents import lab_collector as lab
from apps.agents import model_gateway as gateway
from scripts import qbt_timing_replay as replay

FREEZE = "f0eb1a3185d9f331d5a7e979450192e41e73eb68f4e37d47b8d6051ea610a061"
CANDLES = "f3ab191f31c2dfd2f9fc6a44dac33b8196032d3f462148ea260156f04689625d"
REQUESTS_SHA256 = "55540a079d26bb32d1437cb95beb5a874bca0f39896c53053730e1dbabcc0d2e"
PROVENANCE = "Operator-supplied, hash-bound Kraken extract; origin and freeze time not independently attested."
CALLS = 111
BUDGET = 108_691_200
PROMPT = (
    "This is an offline BTC/USD entry-timing simulation. A deterministic rule already detected a dip "
    "of at least 0.5% on the final closed candle. Use only these six closed hourly bars, in order. "
    "Choose buy to enter at the very next open, or defer to enter one hour later. Both paths close "
    "at the third open after the signal. The position size and trading costs are identical. "
    "Choose the later entry only if the closed bars give you a reason to expect a cheaper entry. "
    "Return only the JSON action. Do not recalculate eligibility or skip the trade."
)


def model_config():
    return lab._model_config({
        "provider": "openrouter",
        "model": lab.OPENROUTER_MODEL,
        "input_token_cap": 4096,
        "output_token_cap": 128,
        "input_nano_usd_per_token": 200,
        "output_nano_usd_per_token": 1250,
        "max_calls": CALLS,
        "max_reserved_nano_usd": BUDGET,
    })


def approved_csv(data):
    if len(data) > 40_000 or hashlib.sha256(data).hexdigest() != CANDLES:
        raise ValueError("CSV does not match the approved holdout hash")
    return data


def request_digest(jobs):
    return hashlib.sha256(b"".join(hashlib.sha256(body).digest() for _, body in jobs)).hexdigest()


def prepare(path):
    approved_csv(path.read_bytes())
    frozen = replay.packet(path, replay.load_bars(path))
    cfg = model_config()
    if frozen["freeze_sha256"] != FREEZE or len(frozen["observations"]) != CALLS:
        raise ValueError("unexpected frozen cohort")
    if len(frozen["observations"]) * cfg.reservation != BUDGET:
        raise ValueError("unexpected local reservation total")
    jobs = [
        (obs["id"], lab._request_body(cfg, PROMPT, {"closed_bars": obs["closed_bars"]}))
        for obs in frozen["observations"]
    ]
    requests_sha = request_digest(jobs)
    if requests_sha != REQUESTS_SHA256:
        raise ValueError("unexpected request bodies in frozen plan")
    plan = {
        "freeze_sha256": FREEZE,
        "holdout_sha256": CANDLES,
        "model": cfg.model,
        "calls": CALLS,
        "requests_sha256": requests_sha,
        "holdout_provenance": PROVENANCE,
        "local_reservation_nano_usd": BUDGET,
        "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
    }
    return cfg, jobs, plan


def read_event(event_file, path):
    event = json.loads(event_file.read_text())
    inputs = event.get("inputs", {})
    encoded = inputs.get("holdout_base64")
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 55_000:
        raise ValueError("missing or oversized holdout input")
    try:
        data = approved_csv(base64.b64decode(encoded, validate=True))
    except binascii.Error:
        raise ValueError("holdout_base64 is not valid base64") from None
    with path.open("xb") as f:
        f.write(data)


def collect(cfg, jobs, plan, path, csv_path, key, *, transport=gateway._https_post):
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,2048}", key, re.ASCII):
        raise ValueError("invalid experiment environment key")
    if len(jobs) != CALLS or len(jobs) * cfg.reservation != BUDGET:
        raise ValueError("unapproved request count or local reservation total")
    if request_digest(jobs) != REQUESTS_SHA256 or plan.get("requests_sha256") != REQUESTS_SHA256:
        raise ValueError("unexpected request bodies before collection")
    actions = {}
    with path.open("x", encoding="utf-8") as journal:
        def record(**fields):
            journal.write(json.dumps(fields, sort_keys=True) + "\n")
            journal.flush()
            os.fsync(journal.fileno())

        record(event="plan", **plan)
        for slot, (signal, request) in enumerate(jobs):
            record(event="reserved", slot=slot, signal=signal, reserved_nano_usd=cfg.reservation,
                   request_sha256=hashlib.sha256(request).hexdigest())
            action, used_in, used_out, error = lab._exchange(cfg, key, request, cfg.timeout_seconds, transport)
            record(event="response", slot=slot, signal=signal, action=action, input_tokens=used_in,
                   output_tokens=used_out, error=error)
            if error or action not in ("buy", "defer"):
                raise ValueError("provider response failed validation; stopped without retry")
            actions[signal] = "buy" if action == "buy" else "wait"
        score = replay.replay(csv_path, {"freeze_sha256": FREEZE, "decisions": actions})
        record(event="summary", holdout_provenance=PROVENANCE, **score)
    return score


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", type=Path)
    source.add_argument("--event", type=Path)
    args = parser.parse_args()
    try:
        csv_path = args.csv
        if args.event is not None:
            csv_path = Path("qbt-timing-dispatch-candles.csv")
            read_event(args.event, csv_path)
        _, _, plan = prepare(csv_path)
        print(json.dumps(plan, sort_keys=True), flush=True)
    except (OSError, ValueError, KeyError):
        parser.exit(1, "Invalid experiment inputs, or output already exists. This workflow is dry-run only.\n")


if __name__ == "__main__":
    main()
