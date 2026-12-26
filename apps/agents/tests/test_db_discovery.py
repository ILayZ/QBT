"""The database lane cannot pass missing configuration or skipped tests."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from scripts import run_agent_db_tests as dbtests


class DbTestDiscoveryContract(unittest.TestCase):
    def test_missing_dsn_fails_before_preflight_or_discovery(self):
        for dsn in ("", " "):
            with self.subTest(dsn=dsn), patch.dict(os.environ, {"QBT_AGENTS_TEST_DSN": dsn}):
                with patch.object(dbtests, "_preflight") as preflight, redirect_stderr(io.StringIO()):
                    with patch.object(unittest.defaultTestLoader, "discover") as discover:
                        self.assertEqual(dbtests.main(), 2)
                preflight.assert_not_called()
                discover.assert_not_called()

    def test_unusable_dsn_is_not_discovered_or_logged(self):
        dsn = "postgresql://test:fake-secret@127.0.0.1:9999/db"
        output = io.StringIO()
        with patch.dict(os.environ, {
            "QBT_AGENTS_TEST_DSN": dsn, "QBT_AGENTS_LOCAL_TEST_DSN": "",
        }), redirect_stderr(output):
            with patch.object(dbtests, "_preflight", return_value=False) as preflight:
                with patch.object(unittest.defaultTestLoader, "discover") as discover:
                    self.assertEqual(dbtests.main(), 2)
        preflight.assert_called_once_with(dsn)
        discover.assert_not_called()
        self.assertNotIn("fake-secret", output.getvalue())

    def test_discovered_new_module_passes_or_fails_on_skip(self):
        source = """import unittest
class AdditionalDbTests(unittest.TestCase):
    def test_required(self):
        self.assertEqual(1, 1)
"""
        skipped = source.replace("self.assertEqual(1, 1)", "self.skipTest('unexpected')")
        failed = source.replace("self.assertEqual(1, 1)", "self.assertEqual(1, 2)")
        for suffix, code, expect in (("passing", source, 0), ("skipping", skipped, 1), ("failing", failed, 1)):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                # A brand-new test module needs no script or workflow edit.
                (root / f"test_additional_db_{suffix}.py").write_text(code)
                output = io.StringIO()
                suite = unittest.TestLoader().discover(str(root))
                self.assertEqual(dbtests.run_suite(suite, output), expect)
                self.assertIn("test_required", output.getvalue())

    def test_main_discovers_new_module_without_explicit_list(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "test_new_agent_db_module.py").write_text(
                "import unittest\nclass NewTest(unittest.TestCase):\n"
                "    def test_integration(self): self.skipTest('unexpected DB skip')\n"
            )
            output = io.StringIO()
            with patch.dict(os.environ, {
                "QBT_AGENTS_TEST_DSN": "fixture", "QBT_AGENTS_LOCAL_TEST_DSN": "",
            }), redirect_stderr(output):
                with patch.object(dbtests, "_preflight", return_value=True), patch.object(dbtests, "TESTS", root):
                    with patch.object(unittest, "defaultTestLoader", unittest.TestLoader()):
                        self.assertEqual(dbtests.main(), 1)
            self.assertIn("test_integration", output.getvalue())
            self.assertIn("must not skip", output.getvalue())

    def test_conflicting_local_alias_fails_before_network_or_import(self):
        env = {"QBT_AGENTS_TEST_DSN": "primary-fake-secret", "QBT_AGENTS_LOCAL_TEST_DSN": "other-fake-secret"}
        output = io.StringIO()
        with patch.dict(os.environ, env), redirect_stderr(output):
            with patch.object(dbtests, "_preflight") as preflight:
                with patch.object(unittest.defaultTestLoader, "discover") as discover:
                    self.assertEqual(dbtests.main(), 2)
        preflight.assert_not_called()
        discover.assert_not_called()
        self.assertNotIn("fake-secret", output.getvalue())

    def test_missing_local_alias_is_scoped_to_discovery_and_suite(self):
        for existing in (None, ""):
            with self.subTest(existing=existing), patch.dict(os.environ, {"QBT_AGENTS_TEST_DSN": "fixture"}):
                if existing is None:
                    os.environ.pop("QBT_AGENTS_LOCAL_TEST_DSN", None)
                else:
                    os.environ["QBT_AGENTS_LOCAL_TEST_DSN"] = existing
                def discover(*args):
                    self.assertEqual(os.environ["QBT_AGENTS_LOCAL_TEST_DSN"], "fixture")
                    return unittest.TestSuite()
                def run(suite, stream):
                    self.assertEqual(os.environ["QBT_AGENTS_LOCAL_TEST_DSN"], "fixture")
                    return 0
                with patch.object(dbtests, "_preflight", return_value=True):
                    with patch.object(unittest.defaultTestLoader, "discover", side_effect=discover):
                        with patch.object(dbtests, "run_suite", side_effect=run):
                            self.assertEqual(dbtests.main(), 0)
                self.assertEqual(os.environ.get("QBT_AGENTS_LOCAL_TEST_DSN"), existing)

    def test_empty_suite_fails_closed(self):
        self.assertEqual(dbtests.run_suite(unittest.TestSuite(), io.StringIO()), 2)


if __name__ == "__main__":
    unittest.main()
