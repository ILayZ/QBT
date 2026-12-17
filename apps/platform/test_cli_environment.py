"""Regression tests for the platform CLI environment boundary."""

import ast
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from cli_environment import cli_environment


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

    def test_all_platform_cli_subprocess_calls_supply_an_explicit_environment(self):
        for file in ("api.py", "datasets.py", "worker.py"):
            with self.subTest(file=file):
                module = ast.parse(Path(__file__).with_name(file).read_text(encoding="utf-8"))
                calls = [
                    node for node in ast.walk(module)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                    and node.func.attr in {"run", "Popen", "check_call", "check_output"}
                ]
                self.assertTrue(calls)
                for call in calls:
                    self.assertTrue(
                        any(kw.arg in ("env", None) for kw in call.keywords), f"{file}:{call.lineno}",
                    )
                self.assertTrue(any(
                    isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "cli_environment" for node in ast.walk(module)
                ))
