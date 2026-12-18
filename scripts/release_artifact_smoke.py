"""Smoke-test release bytes offline and verify digest-bound receipts before publication."""

import argparse
import csv
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

FIXTURE = """timestamp,open,high,low,close,volume
2024-01-01T00:00:00Z,40,40,40,40,100
2024-01-01T01:00:00Z,50,55,50,55,100
2024-01-01T02:00:00Z,55,56,54,56,100
"""
HEX = r"[0-9a-f]{64}"
SCHEMA = "qbt.release-smoke.v1"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_source(source):
    if not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("expected exact source SHA")


def run_cli(binary, work, *args):
    return subprocess.run(
        [str(binary), *args], cwd=work, check=True, capture_output=True, timeout=90, text=True,
    ).stdout


def smoke(binary, source):
    validate_source(source)
    binary = binary.resolve(strict=True)
    identity = sha256(binary)
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        (root / "bars.csv").write_bytes(FIXTURE.encode("ascii"))
        metadata = json.loads(run_cli(binary, work, "inspect-dataset", "--input", "bars.csv", "--timeframe", "1h"))
        if metadata["schema_version"] != 1 or metadata["row_count"] != 3 or metadata["timeframe"] != "1h":
            raise ValueError("fixture dataset inspection did not return the expected shape")
        run_cli(binary, work, "run", "--input", "bars.csv", "--strategy", "DCA", "--dca-interval", "1",
                "--dca-amount", "100", "--capital", "1000", "--ledger", "orders.csv", "--output", "run.html",
                "--save-manifest", "run.json")
        run_cli(binary, work, "replay", "--input", "bars.csv", "--manifest", "run.json", "--ledger", "repeat.csv",
                "--output", "repeat.html")
        with (root / "orders.csv").open(newline="", encoding="utf-8") as stream:
            if not any(row["side"] == "buy" and row["status"] == "filled" for row in csv.DictReader(stream)):
                raise ValueError("fixture replay did not exercise a real fill")
        ledger = sha256(root / "orders.csv")
        if ledger != sha256(root / "repeat.csv"):
            raise ValueError("run and replay ledger SHA-256 differ")
        if any((root / name).stat().st_size == 0 for name in ("run.html", "repeat.html", "run.json")):
            raise ValueError("smoke output was empty")
    if sha256(binary) != identity:
        raise ValueError("executable changed during smoke")
    return {"schema": SCHEMA, "source": source, "kind": "binary", "artifact": binary.name,
            "sha256": identity, "ledger_sha256": ledger, "rows": 3, "result": "pass"}


def validate_receipt(value, source, kind):
    validate_source(source)
    required = {"schema", "source", "kind", "artifact", "sha256", "ledger_sha256", "rows", "result"}
    if kind == "image_archive":
        required |= {"image_id", "embedded_binary_sha256"}
    if (
        not isinstance(value, dict) or set(value) != required or value["schema"] != SCHEMA
        or value["source"] != source or value["kind"] != kind or value["rows"] != 3
        or value["result"] != "pass" or not re.fullmatch(HEX, value["sha256"])
        or not re.fullmatch(HEX, value["ledger_sha256"])
    ):
        raise ValueError("missing, stale, or invalid smoke receipt")
    if kind == "image_archive" and (
        not re.fullmatch("sha256:" + HEX, value["image_id"])
        or not re.fullmatch(HEX, value["embedded_binary_sha256"])
    ):
        raise ValueError("invalid image or embedded executable digest")


def record_image(archive, image_id, binary_receipt, source):
    validate_receipt(binary_receipt, source, "binary")
    if binary_receipt["artifact"] != "qbt" or not re.fullmatch("sha256:" + HEX, image_id):
        raise ValueError("expected the embedded qbt and its loaded image ID")
    return {**binary_receipt, "kind": "image_archive", "artifact": archive.name, "sha256": sha256(archive),
            "image_id": image_id, "embedded_binary_sha256": binary_receipt["sha256"]}


def verify(artifact, receipt, source, kind):
    validate_receipt(receipt, source, kind)
    if receipt["artifact"] != artifact.name or receipt["sha256"] != sha256(artifact):
        raise ValueError("smoke receipt does not match the exact artifact bytes")


def verify_platform_checksum(checksums, receipt, source):
    validate_receipt(receipt, source, "image_archive")
    lines = checksums.read_text(encoding="utf-8").splitlines()
    matching = [line for line in lines if re.fullmatch(HEX + r"  /usr/local/bin/qbt", line)]
    if matching != [receipt["embedded_binary_sha256"] + "  /usr/local/bin/qbt"]:
        raise ValueError("pre-save platform executable checksum differs from the smoke-tested executable")



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = ("smoke", "record-image", "verify-binary", "verify-image", "verify-platform-checksum")
    parser.add_argument("step", choices=modes)
    parser.add_argument("--source", required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--image-id")
    args = parser.parse_args()
    if args.step == "smoke":
        print(json.dumps(smoke(args.artifact, args.source), sort_keys=True))
        return
    if args.receipt is None:
        parser.error("--receipt is required")
    value = json.loads(args.receipt.read_text(encoding="utf-8"))
    if args.step == "record-image":
        if args.image_id is None:
            parser.error("--image-id is required")
        print(json.dumps(record_image(args.artifact, args.image_id, value, args.source), sort_keys=True))
    elif args.step == "verify-platform-checksum":
        verify_platform_checksum(args.artifact, value, args.source)
    else:
        verify(args.artifact, value, args.source, "binary" if args.step == "verify-binary" else "image_archive")


if __name__ == "__main__":
    main()
