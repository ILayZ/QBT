"""Regression tests for the platform CLI environment boundary."""

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cli_environment import cli_environment

PLATFORM_ROOT = Path(__file__).parent
SUBPROCESS_LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
# Operator/verification tools have distinct child requirements. In particular,
# the benchmark launches an API and a worker, not just the QBT executable.
NON_SERVICE_MODULES = {"bench_service.py", "check_paired_restore.py", "check_shared_compose.py",
                       "conftest.py", "parity_test_support.py"}


def subprocess_calls(module):
    """Find direct stdlib subprocess calls, including import aliases.

    This regression check is not a process-creation sandbox: it does not
    resolve indirect callable assignments/getattr or other APIs (os, asyncio).
    Review new launch paths separately. run_cli's os.execv deliberately
    preserves the environment already filtered by the worker.
    """
    module_names = set()
    launcher_names = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            module_names.update(a.asname or a.name for a in node.names if a.name == "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            launcher_names.update(a.asname or a.name for a in node.names if a.name in SUBPROCESS_LAUNCHERS)
    for node in ast.walk(module):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in launcher_names or (
            isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            and func.value.id in module_names and func.attr in SUBPROCESS_LAUNCHERS
        ):
            yield node


class CLIEnvironmentTests(unittest.TestCase):
    def test_child_gets_only_allowed_operating_system_and_thread_settings(self):
        names = {
            "DATABASE_URL": "database-sentinel",
            "AWS_SECRET_ACCESS_KEY": "storage-sentinel",
            "OPENROUTER_API_KEY": "provider-sentinel",
            "QBT_PROGRESS_FILE": "ambient-progress",
            "RAYON_NUM_THREADS": "2",
            "POLARS_MAX_THREADS": "1",
            "RUST_BACKTRACE": "full",
            "SENTINEL_UNRECOGNIZED": "must-not-inherit",
        }
        env = cli_environment(progress_path=Path("attempt.progress"), environ={**os.environ, **names})
        child = subprocess.check_output(
            [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
            env=env, text=True,
        )
        actual = json.loads(child)
        self.assertEqual(actual["QBT_PROGRESS_FILE"], "attempt.progress")
        self.assertEqual(actual["RAYON_NUM_THREADS"], "2")
        self.assertEqual(actual["POLARS_MAX_THREADS"], "1")
        self.assertEqual(actual["RUST_BACKTRACE"], "0")
        for key in ("DATABASE_URL", "AWS_SECRET_ACCESS_KEY", "OPENROUTER_API_KEY", "SENTINEL_UNRECOGNIZED"):
            with self.subTest(key=key):
                self.assertNotIn(key, actual)

    def test_no_ambient_progress_and_windows_keys_are_case_insensitive(self):
        actual = cli_environment(environ={
            "SystemRoot": r"C:\Windows", "Path": r"C:\Windows\System32",
            "Temp": r"C:\Temp", "QBT_PROGRESS_FILE": "ambient-progress",
            "Database_URL": "database-sentinel", "windir": r"C:\Windows",
        }, windows=True)
        self.assertEqual(actual, {
            "SYSTEMROOT": r"C:\Windows", "WINDIR": r"C:\Windows", "PATH": r"C:\Windows\System32",
            "TEMP": r"C:\Temp", "RUST_BACKTRACE": "0",
        })

    def test_direct_platform_service_subprocess_calls_use_cli_environment(self):
        seen = set()
        for file in sorted(PLATFORM_ROOT.rglob("*.py")):
            if file.name.startswith("test_") or file.name in NON_SERVICE_MODULES and file.parent == PLATFORM_ROOT:
                continue
            module = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
            for call in subprocess_calls(module):
                seen.add(file.relative_to(PLATFORM_ROOT).as_posix())
                with self.subTest(file=file.name, line=call.lineno):
                    env = next((kw.value for kw in call.keywords if kw.arg == "env"), None)
                    self.assertIsInstance(env, ast.Call)
                    self.assertIsInstance(env.func, ast.Name)
                    self.assertEqual(env.func.id, "cli_environment")
        self.assertTrue({"api.py", "datasets.py", "worker.py"} <= seen)

    @unittest.skipUnless(sys.platform == "linux", "the worker launcher uses Linux prctl")
    def test_linux_worker_launcher_finds_child_interpreter_on_allowlisted_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "qbt-fixture-python").symlink_to(sys.executable)
            child = root / "qbt"
            child.write_text(
                "#!/usr/bin/env qbt-fixture-python\n"
                "import json, os; print(json.dumps({key: os.getenv(key) for key in "
                "('PATH', 'HOME', 'PYTHONPATH', 'QBT_PROGRESS_FILE')}))\n",
                encoding="utf-8",
            )
            child.chmod(0o700)
            progress = root / "attempt.progress"
            env = cli_environment(progress_path=progress, environ={
                "PATH": tmp, "HOME": "sentinel-home", "PYTHONPATH": "sentinel-imports",
            })
            out = subprocess.check_output(
                [sys.executable, str(PLATFORM_ROOT / "run_cli.py"), str(os.getpid()), str(child)],
                env=env, text=True, timeout=10,
            )
            self.assertEqual(json.loads(out), {
                "PATH": tmp, "HOME": None, "PYTHONPATH": None, "QBT_PROGRESS_FILE": str(progress),
            })
