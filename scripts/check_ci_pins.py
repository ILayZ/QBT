#!/usr/bin/env python3
"""Check that CI and release inputs are pinned and that deployment locks are complete.

Run from anywhere: ``python scripts/check_ci_pins.py``. Standard library only.

Checks:
- every remote ``uses:`` in .github/workflows and .github/actions is a full
  40-character commit SHA followed by a ``# vX.Y.Z`` comment (see BRANCH_PINS
  for actions that publish no release tags: those are pinned to a commit in
  the named branch's history with a ``# <branch> YYYY-MM-DD`` comment, so a
  stale pin is visible);
- workflow service/container images and Dockerfile base and syntax images are
  pinned by digest, and the CI PostgreSQL service matches compose.yaml;
- the TLC jar is verified in CI with the same SHA-256 as the offline runner;
- each supported deployment's requirements.txt is fully covered by a hashed
  pip-compile lock whose versions satisfy the source specifiers, CI installs
  that lock with ``pip install --require-hashes`` and separately audits it with
  pip-audit, and Dependabot watches its source ranges.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Actions without release tags. Their SHA is refreshed manually from the named
# branch; only commits in that branch's history are kept by the upstream.
BRANCH_PINS = {"dtolnay/rust-toolchain": "master"}

# (requirements.txt, hashed lock) for each supported deployment.
LOCKS = [
    ("apps/platform/requirements.txt", "apps/platform/requirements.lock"),
    ("apps/platform/requirements-dev.in", "apps/platform/requirements-dev.lock"),
    ("apps/mcp/requirements.txt", "apps/mcp/requirements.lock"),
]

DOCKERFILES = ["Dockerfile", "apps/agents/deploy/Dockerfile"]

USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?:\s+#\s*(?P<comment>.*?))?\s*$")
SHA_REF = re.compile(r"^(?P<action>[\w.-]+/[\w.-]+)(?:/[\w./-]+)?@(?P<sha>[0-9a-f]{40})$")
VERSION_COMMENT = re.compile(r"^v\d+\.\d+\.\d+$")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")

errors: list[str] = []


def fail(where: str, message: str) -> None:
    errors.append(f"{where}: {message}")


def rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def workflow_files() -> list[Path]:
    files: list[Path] = []
    for base in (ROOT / ".github/workflows", ROOT / ".github/actions"):
        if base.is_dir():
            files += sorted(p for p in base.rglob("*") if p.suffix in {".yml", ".yaml"})
    return files


def check_actions() -> None:
    files = workflow_files()
    if not files:
        fail(".github/workflows", "no workflow files found")
    for path in files:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            match = USES.match(line)
            if not match:
                continue
            where = f"{rel(path)}:{number}"
            ref, comment = match["ref"].strip("'\""), (match["comment"] or "").strip()
            if ref.startswith("./") or ref.startswith("docker://"):
                if ref.startswith("docker://") and not DIGEST.search(ref):
                    fail(where, f"{ref} is not pinned by digest")
                continue
            pinned = SHA_REF.match(ref)
            if not pinned:
                fail(where, f"{ref} is not pinned to a full commit SHA")
                continue
            expected = BRANCH_PINS.get(pinned["action"])
            if expected is not None:
                if not re.fullmatch(rf"{re.escape(expected)} \d{{4}}-\d{{2}}-\d{{2}}", comment):
                    fail(where, f"{ref} must carry the comment '# {expected} YYYY-MM-DD'")
            elif not VERSION_COMMENT.match(comment):
                fail(where, f"{ref} needs a trailing '# vX.Y.Z' version comment")


def image_refs(text: str) -> list[tuple[int, str]]:
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r"^\s*(?:-\s+)?image:\s*(\S+)\s*(?:#.*)?$", line)
        if match:
            found.append((number, match[1].strip("'\"")))
    return found


def check_images() -> None:
    for path in workflow_files():
        for number, image in image_refs(path.read_text()):
            if "${{" in image:
                continue  # job outputs (the release image name), not a pulled input
            if not DIGEST.search(image):
                fail(f"{rel(path)}:{number}", f"image {image} is not pinned by digest")

    compose_pg = [img for _, img in image_refs((ROOT / "compose.yaml").read_text())
                  if img.startswith("postgres:")]
    ci_pg = [img for _, img in image_refs((ROOT / ".github/workflows/ci.yml").read_text())
             if img.startswith("postgres:")]
    if len(compose_pg) != 1 or not ci_pg or any(img != compose_pg[0] for img in ci_pg):
        fail(".github/workflows/ci.yml", f"PostgreSQL service {ci_pg} must equal compose.yaml {compose_pg}")

    for name in DOCKERFILES:
        path = ROOT / name
        stages: set[str] = set()
        for number, line in enumerate(path.read_text().splitlines(), 1):
            where = f"{name}:{number}"
            syntax = re.match(r"^#\s*syntax\s*=\s*(\S+)", line)
            if syntax and not DIGEST.search(syntax[1]):
                fail(where, f"syntax image {syntax[1]} is not pinned by digest")
            match = re.match(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", line, re.I)
            if not match:
                continue
            if match[1] not in stages and not DIGEST.search(match[1]):
                fail(where, f"base image {match[1]} is not pinned by digest")
            if match[2]:
                stages.add(match[2])


def check_tlc() -> None:
    workflow = (ROOT / ".github/workflows/paper-order-verification.yml").read_text()
    runner = (ROOT / "verification/paper-order/check.sh").read_text()
    ci = re.search(r"TLC_SHA256:\s*([0-9a-f]{64})\b", workflow)
    url = re.search(r"TLC_URL:\s*(\S+)", workflow)
    local = re.search(r"^tlc_sha256='([0-9a-f]{64})'$", runner, re.M)
    if not ci or not url or not local:
        fail("paper-order-verification.yml", "TLC_URL, TLC_SHA256 or the runner digest is missing")
        return
    if ci[1] != local[1]:
        fail("paper-order-verification.yml", "TLC_SHA256 differs from verification/paper-order/check.sh")
    if not re.search(r"/releases/download/v\d+\.\d+\.\d+/tla2tools\.jar$", url[1]):
        fail("paper-order-verification.yml", f"TLC_URL {url[1]} is not a pinned release asset")
    if "sha256sum --strict --check" not in workflow:
        fail("paper-order-verification.yml", "the downloaded TLC jar is not verified before use")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


VERSION = re.compile(
    r"^(?P<release>\d+(?:\.\d+)*)(?:(?P<phase>a|b|rc)(?P<pre>\d+))?"
    r"(?:\.post(?P<post>\d+))?(?:\.dev(?P<dev>\d+))?$"
)
SPECIFIER = re.compile(r"^(?P<op>~=|==|!=|<=|>=|<|>)\s*(?P<version>[0-9][0-9a-z.]*(?:\.\*)?)$")


def release(text: str) -> tuple[int, ...]:
    parts = [int(part) for part in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def version_key(text: str) -> tuple | None:
    """Sort key for the PEP 440 subset used in this repository; None if unsupported."""
    match = VERSION.match(text)
    if not match:
        return None
    if match["phase"]:
        pre = ("a", "b", "rc").index(match["phase"]), int(match["pre"])
    elif match["dev"] and not match["post"]:
        pre = -1, 0  # X.devN sorts before X.aN
    else:
        pre = 3, 0
    post = int(match["post"]) if match["post"] else -1
    dev = int(match["dev"]) if match["dev"] else float("inf")
    return release(match["release"]), pre, post, dev


def satisfies(version: str, op: str, bound: str) -> bool | None:
    """Whether ``version`` satisfies ``op bound``; None if either is unsupported."""
    key = version_key(version)
    if key is None:
        return None
    if bound.endswith(".*"):
        if op not in {"==", "!="} or version_key(bound[:-2]) is None:
            return None
        prefix = tuple(int(part) for part in bound[:-2].split("."))
        full = tuple(int(part) for part in VERSION.match(version)["release"].split("."))
        full += (0,) * max(0, len(prefix) - len(full))
        return (full[: len(prefix)] == prefix) == (op == "==")
    other = version_key(bound)
    if other is None:
        return None
    if op == "~=":
        head = bound.split(".")[:-1]
        if not head:
            return None
        return key >= other and satisfies(version, "==", ".".join(head) + ".*")
    return {
        "==": key == other, "!=": key != other, "<=": key <= other,
        ">=": key >= other, "<": key < other, ">": key > other,
    }[op]


def requirements(path: Path) -> dict[str, list[str]]:
    """Map each requirement name to its specifiers, e.g. ['>=2.3.0', '<3']."""
    found: dict[str, list[str]] = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(;.*)?$", line)
        if not match:
            fail(f"{rel(path)}:{number}", f"cannot parse requirement {line!r}")
            continue
        if match[3]:
            # Lock checks assume one target environment; evaluate markers before relying on them.
            fail(f"{rel(path)}:{number}", "environment markers are not supported by check_ci_pins.py")
        specs = [spec.strip() for spec in match[2].split(",") if spec.strip()]
        found.setdefault(normalize(match[1]), []).extend(specs)
    return found


def install_lines(workflows: str, lock: str) -> tuple[bool, bool]:
    """Whether a non-comment workflow line installs ``lock`` with hashes, and whether one audits it."""
    target = rf"-r\s+{re.escape(lock)}(?:\s|$)"
    installs = audits = False
    for line in workflows.splitlines():
        line = line.strip()
        if line.startswith("#") or not re.search(target, line):
            continue
        if re.search(r"\bpip-audit\b", line):
            audits = audits or "--require-hashes" in line
        elif re.search(r"(?:^|\s|/)(?:pip3?|-m pip) install\b", line) and "--require-hashes" in line:
            installs = True
    return installs, audits


def check_locks() -> None:
    workflows = "\n".join(p.read_text() for p in workflow_files())
    dependabot = (ROOT / ".github/dependabot.yml").read_text()
    for source, lock in LOCKS:
        lock_path = ROOT / lock
        if not lock_path.is_file():
            fail(lock, "lock file is missing")
            continue
        text = lock_path.read_text()
        if "pip-compile" not in text or "--generate-hashes" not in text:
            fail(lock, "is not a pip-compile --generate-hashes lock")
        pinned: dict[str, bool] = {}
        versions: dict[str, str] = {}
        current = None
        for line in text.splitlines():
            match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", line)
            if match:
                current = normalize(match[1])
                pinned[current] = False
                versions[current] = match[2]
            elif current and "--hash=sha256:" in line:
                pinned[current] = True
            elif not line.startswith(" "):
                current = None
        for name, hashed in pinned.items():
            if not hashed:
                fail(lock, f"{name} has no hash")
        wanted = requirements(ROOT / source)
        missing = set(wanted) - set(pinned)
        if missing:
            fail(lock, f"does not pin {sorted(missing)} from {source}; regenerate it")
        for name, specs in sorted(wanted.items()):
            if name not in versions:
                continue
            for spec in specs:
                parsed = SPECIFIER.match(spec)
                ok = parsed and satisfies(versions[name], parsed["op"], parsed["version"])
                if ok is None or not parsed:
                    fail(lock, f"cannot compare {name}=={versions[name]} with {spec!r} from {source}")
                elif not ok:
                    fail(lock, f"{name}=={versions[name]} does not satisfy {spec} from {source}; regenerate it")
        installs, audits = install_lines(workflows, lock)
        if not installs:
            fail(lock, "no workflow installs it with pip install --require-hashes")
        if not audits:
            fail(lock, "is not audited with pip-audit --require-hashes in CI")
        directory = "/" + str(Path(lock).parent)
        if not re.search(rf"package-ecosystem: pip\s+directory: {re.escape(directory)}\s", dependabot):
            fail(".github/dependabot.yml", f"pip updates for {directory} are not configured")
    if "package-ecosystem: github-actions" not in dependabot:
        fail(".github/dependabot.yml", "github-actions updates are not configured")


def main() -> int:
    check_actions()
    check_images()
    check_tlc()
    check_locks()
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    if errors:
        return 1
    print("CI pins, image digests, TLC digest and dependency locks are consistent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
