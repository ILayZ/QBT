"""Offline regression for QBT #333: get_run must preserve a search snapshot."""
import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

if len(sys.argv) != 2:
    raise SystemExit("usage: probe.py PATH_TO_QBT_MCP")
spec = importlib.util.spec_from_file_location("qbt_mcp", Path(sys.argv.pop()).resolve())
qbt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(qbt)


class SearchSnapshotTest(unittest.TestCase):
    def test_search_snapshot(self):
        search = {"version": 1, "strategy": "DCA", "fixed": {"dca_interval": 12}}
        observed = []

        def handler(request):
            observed.append((request.method, request.url.path))
            return httpx.Response(200, json={
                "id": "search-fixture",
                "state": "succeeded",
                "progress": {"stage": "published"},
                "error": None,
                "error_class": None,
                "artifacts": {},
                "resolved_spec": {"version": 1, "build": {}, "dataset": {}, "search": search},
            })

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        with patch.object(qbt, "QBT_URL", "http://127.0.0.1:8765"), patch.object(
            qbt, "PROJECT", None
        ), patch.object(qbt.httpx, "AsyncClient", return_value=client):
            try:
                result = asyncio.run(qbt.get_run("search-fixture"))
            except KeyError as exc:
                if exc.args != ("manifest",):
                    raise
                self.assertEqual(observed, [("GET", "/v1/runs/search-fixture")])
                self.fail("QBT-333: search snapshot incorrectly requires manifest")
        self.assertEqual(observed, [("GET", "/v1/runs/search-fixture")])
        self.assertEqual(result["resolved_spec"], {"search": search})


if __name__ == "__main__":
    unittest.main(verbosity=2)
