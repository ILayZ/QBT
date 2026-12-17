"""Offline behavior checks for the shared Compose startup guard."""

import os
import unittest
from unittest.mock import Mock, patch

import shared


class BootstrapPreflightTests(unittest.TestCase):
    def test_only_absent_or_disabled_and_quiescent_bootstrap_is_allowed(self):
        for enabled, active, allowed in ((False, False, True), (True, False, False), (False, True, False)):
            db = Mock()
            db.execute.return_value.fetchone.return_value = {"enabled": enabled, "active": active}
            with self.subTest(enabled=enabled, active=active):
                if allowed:
                    shared.require_disabled_bootstrap_login(db)
                else:
                    with self.assertRaisesRegex(RuntimeError, "requires the bootstrap PostgreSQL role"):
                        shared.require_disabled_bootstrap_login(db)

    def test_unavailable_policy_result_does_not_pass(self):
        db = Mock()
        db.execute.return_value.fetchone.return_value = None
        with self.assertRaises(RuntimeError):
            shared.require_disabled_bootstrap_login(db)

    def test_local_initialization_is_not_changed(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(shared, "initialize") as initialize:
            shared.initialize_runtime("qbt_api")
        initialize.assert_called_once_with()

    def test_shared_preflight_cannot_fall_back_to_auto_migration(self):
        with patch.dict(os.environ, {"QBT_REQUIRE_BOOTSTRAP_NOLOGIN": "1"}, clear=True):
            with patch.object(shared, "initialize") as initialize, self.assertRaisesRegex(RuntimeError, "requires"):
                shared.initialize_runtime("qbt_worker")
        initialize.assert_not_called()
