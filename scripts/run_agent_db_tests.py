"""Discover all agent tests on a disposable DB, failing even on a skip."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from typing import TextIO

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "apps" / "agents" / "tests"


def _preflight(dsn: str) -> bool:
    # Do not log the DSN or database exception; credentials may be included.
    # This read-only round trip does not replace the real integration tests.
    try:
        import psycopg
    except ImportError:
        return False
    try:
        with psycopg.connect(dsn, connect_timeout=3) as db:
            return db.execute("SELECT 1").fetchone() == (1,)
    except (ValueError, psycopg.Error):
        return False


def run_suite(suite: unittest.TestSuite, stream: TextIO) -> int:
    if suite.countTestCases() == 0:
        print("No agent tests were discovered", file=stream)
        return 2
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    if result.skipped:
        print(f"Database lane must not skip tests: {len(result.skipped)} skipped", file=stream)
        return 1
    return 0 if result.wasSuccessful() else 1


def main() -> int:
    dsn = os.environ.get("QBT_AGENTS_TEST_DSN", "")
    if not dsn.strip():
        print("QBT_AGENTS_TEST_DSN must identify an isolated disposable PostgreSQL database.", file=sys.stderr)
        return 2
    local_name = "QBT_AGENTS_LOCAL_TEST_DSN"
    local = os.environ.get(local_name)
    if local and local != dsn:
        print("The local supervisor test DSN must match QBT_AGENTS_TEST_DSN.", file=sys.stderr)
        return 2
    if not _preflight(dsn):
        print("Disposable PostgreSQL configuration is unusable.", file=sys.stderr)
        return 2
    # Give any supervisor subprocess the same explicit disposable database.
    # Never allow its default Compose secret/hostname fallback in this lane.
    os.environ[local_name] = dsn
    try:
        # Discovery occurs after env validation; modules read DSNs on import.
        suite = unittest.defaultTestLoader.discover(str(TESTS))
        return run_suite(suite, sys.stderr)
    finally:
        if local is None:
            os.environ.pop(local_name, None)
        else:
            os.environ[local_name] = local


if __name__ == "__main__":
    sys.exit(main())
