"""Check that dataset processing does not depend on the HTTP application."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from datasets import DatasetError, inspect_dataset


class DatasetTest(unittest.TestCase):
    def test_import_needs_neither_api_nor_binary(self):
        subprocess.run(
            [sys.executable, "-c",
             "import sys; import datasets; import manage_market_data; "
             "assert 'api' not in sys.modules and 'fastapi' not in sys.modules"],
            cwd=Path(__file__).parent, check=True,
            env={**os.environ, "QBT_BINARY": str(Path(__file__).with_name("missing-qbt"))},
        )

    def test_invalid_dataset_raises_domain_error_with_diagnostic(self):
        rejected = subprocess.CompletedProcess([], 1, "", "Error: Missing timestamp column")
        with patch("datasets.subprocess.run", return_value=rejected), self.assertRaises(DatasetError) as error:
            inspect_dataset(b"invalid", "csv")
        self.assertEqual(error.exception.status, 422)
        self.assertIn("Use these exact lowercase column names", error.exception.detail)

    def test_cli_timeout_raises_domain_error(self):
        with patch("datasets.subprocess.run", side_effect=subprocess.TimeoutExpired("qbt", 30)), \
                self.assertRaises(DatasetError) as error:
            inspect_dataset(b"timestamp", "csv")
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(error.exception.detail, "Dataset validation timed out")


if __name__ == "__main__":
    unittest.main()
