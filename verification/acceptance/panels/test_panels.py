import os
import unittest
from unittest.mock import patch

import runner


class Panels(unittest.TestCase):
    def test_refuse_mutation_drift(self):
        for text in ("", "old old"):
            with self.assertRaises(ValueError):
                runner.variants(text, [("first", "old", "new")])

    def test_out_of_domain(self):
        for panel, row in [
            ("budget", [[0, 1, 1, 1], 1]),
            ("holdout", [[1, 2, 0, 1, 1], "return_advantage"]),
            ("schedule", [[2, 1, 0, 0], []]),
            ("seed", [None, 1]),
        ]:
            with self.subTest(panel=panel), self.assertRaises(ValueError):
                runner.validate(panel, [row] * 8)

    def test_no_private_ci(self):
        with (
            patch.dict(os.environ, GITHUB_ACTIONS="true"),
            patch("sys.argv", ["runner", "score", "missing", "pin", "base", "head", "1", "1"]),
            patch.object(runner, "run") as call,
            self.assertRaises(ValueError),
        ):
            runner.main()
        call.assert_not_called()

    def test_unavailable_process(self):
        _, error, _ = runner.execute(".", ["-c", "raise SystemExit(2)"])
        self.assertEqual(error, "probe_error")
