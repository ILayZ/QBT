"""Record SHA-256 and the exact executable fingerprint from a QBT manifest."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--name", help="published name or path inside the platform image")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    name = args.name or binary.name
    if not name or "\n" in name or "\r" in name or "\\" in name:
        parser.error("checksum names may not contain line breaks or backslashes")
    fixture = Path(__file__).resolve().parents[1] / "data/sample_btc_1h.csv"
    with tempfile.TemporaryDirectory() as work:
        manifest = Path(work) / "manifest.json"
        subprocess.run(
            [str(binary), "run", "--input", str(fixture), "--strategy", "DCA",
             "--manifest-only", "--save-manifest", str(manifest)],
            cwd=work, stdout=subprocess.DEVNULL, check=True,
        )
        xxh3 = json.loads(manifest.read_text(encoding="utf-8"))["executable_xxh3_128"]
    if re.fullmatch(r"[a-f0-9]{32}", xxh3) is None:
        raise ValueError("QBT returned an invalid executable fingerprint")
    with binary.open("rb") as source:
        sha256 = hashlib.file_digest(source, "sha256").hexdigest()
    print(f"{sha256}  {name}")
    print(f"# xxh3-128 {xxh3}  {name}")


if __name__ == "__main__":
    main()
