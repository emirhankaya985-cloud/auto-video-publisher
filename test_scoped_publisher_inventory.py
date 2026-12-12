"""A route worker must not spend its publication window listing other pools."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_public_link_runtime import load_runtime

runtime = load_runtime()


class ScopedInventoryTests(unittest.TestCase):
    def run_plan(self, scope):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
            root = Path(tmp)
            for key, value in {"ROOT": root, "STATE": root / "state.json",
                               "PLAN": root / "plan.json"}.items():
                stack.enter_context(patch.object(runtime, key, value))
            stack.enter_context(patch.dict(os.environ, {
                "PUBLISH_ACCOUNT_SCOPE": scope,
                "GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                "IG_SOURCE_PUBLISHING_ENABLED": "false",
                "ADAPTIVE_SCHEDULE_ENABLED": "false",
            }))
            stack.enter_context(patch.object(runtime, "restore", return_value={
                "schema": 1, "entries": {}, "episode_days": {}}))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": []}))
            stack.enter_context(patch.object(runtime, "preflight_verified_pages", return_value=None))
            stack.enter_context(patch.object(runtime, "route_enabled", return_value=False))
            inventory = stack.enter_context(patch.object(runtime, "inventory", return_value={
                "caption.txt": {"id": "txt", "name": "caption.txt"}}))
            with contextlib.redirect_stdout(io.StringIO()):
                runtime.plan()
            stock = json.loads((root / "content-stock.json").read_text())
            return [call.args[0] for call in inventory.call_args_list], stock["accounts"]

    def test_scoped_worker_lists_only_its_folder_and_does_not_report_sibling_zeroes(self):
        for route in runtime.ROUTES:
            with self.subTest(route=route):
                folders, stocks = self.run_plan(route)
                source = runtime.ROUTES[route][0]
                expected = {runtime.FOLDERS[source]}
                if source == "toonzone":
                    expected.add(runtime.FOLDERS["covers"])
                self.assertEqual(set(folders), expected)
                self.assertEqual(len(folders), len(expected))
                self.assertEqual({row["route"] for row in stocks}, {route})

    def test_unscoped_audit_retains_full_inventory(self):
        folders, stocks = self.run_plan("")
        self.assertEqual(set(folders), set(runtime.FOLDERS.values()))
        self.assertEqual({row["route"] for row in stocks}, set(runtime.ROUTES))

    def test_invalid_scope_fails_before_restore_or_network(self):
        with patch.dict(os.environ, {"PUBLISH_ACCOUNT_SCOPE": "invalid"}), \
             patch.object(runtime, "restore") as restore, \
             patch.object(runtime, "inventory") as inventory:
            with self.assertRaisesRegex(RuntimeError, "Unrecognized isolated"):
                runtime.plan()
        restore.assert_not_called()
        inventory.assert_not_called()
