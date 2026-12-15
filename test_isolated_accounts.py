"""Offline invariants for the active isolated Meta account workers."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from merge_account_states import (merge_account_states, read_scoped_results,
                                  write_empty_merge_report, main, SCOPES)
from public_link_runtime import account_scope, owned_humor_source


def state(entries=None):
    return {"schema": 1, "entries": entries or {}, "episode_days": {}}


class IsolatedAccountTests(unittest.TestCase):
    def test_film_second_is_archived_not_an_active_worker_scope(self):
        self.assertNotIn("film_second", SCOPES)
        with patch.dict("os.environ", {"PUBLISH_ACCOUNT_SCOPE": "film_second"}):
            with self.assertRaises(RuntimeError):
                account_scope()

    def test_empty_merge_report_marks_all_scopes_missing_and_unverified(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "link-runtime" / "merge-account-report.json"
            self.assertFalse(path.parent.exists())
            write_empty_merge_report(path)
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(path.with_name("state.json").exists())
        self.assertEqual(report["merged_accounts"], [])
        self.assertEqual(report["missing_accounts"], list(SCOPES))
        self.assertFalse(report["publication_verified"])

    def test_missing_receipts_do_not_create_or_overwrite_combined_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch("merge_account_states.Path", side_effect=lambda path: root / path):
                self.assertIs(main(), False)
                runtime = root / "link-runtime"
                combined = runtime / "state.json"
                self.assertFalse(combined.exists())
                previous_content = json.dumps(state({"film:facebook:1": {
                    "route": "film", "status": "done"}}))
                combined.write_text(previous_content, encoding="utf-8")
                self.assertIs(main(), False)
                self.assertEqual(combined.read_text(encoding="utf-8"), previous_content)

    def test_noon_backup_only_targets_tarladaki_and_keeps_other_channels_quiet(self):
        workflow = (Path(__file__).parent / ".github/workflows/public_link_schedule.yml").read_text()
        self.assertIn("- cron: '48 9 * 1-12 *'", workflow)
        self.assertIn("""github.event.schedule == '48 9 * 1-12 *' && '["tarladaki"]'""", workflow)
        backfill = workflow.split("AUTO_BACKFILL_ENABLED:", 1)[1].split(
            "# Only User token", 1)[0]
        self.assertIn("github.event.schedule != '48 9 * 1-12 *'", backfill)
        self.assertIn("check missed normal Tarladaki noon slot", backfill)
        buffer_job = workflow.split("\n  buffer-x:", 1)[1].split("    needs:", 1)[0]
        self.assertIn("github.event.schedule != '48 9 * 1-12 *'", buffer_job)
        self.assertEqual(workflow.count("env.QUIET_NOON_BACKUP != 'true'"), 2)
        self.assertIn('10#$turkey_time < 1243 || 10#$turkey_time >= 1320', workflow)
        self.assertIn("'mode=audit' 'publish_allowed=false'", workflow)
        self.assertIn('GITHUB_RUN_ATTEMPT:-0', workflow)
        self.assertNotIn("- cron: '43 9 * 1-12 *'", workflow)
        self.assertEqual(workflow.count('48 9 * 1-12 *'), 5)
        self.assertTrue(1243 <= 1248 < 1320)

    def test_invalid_scope_fails_closed(self):
        with patch.dict("os.environ", {"PUBLISH_ACCOUNT_SCOPE": "unknown"}):
            with self.assertRaises(RuntimeError):
                account_scope()

    def test_explicit_scope(self):
        with patch.dict("os.environ", {"PUBLISH_ACCOUNT_SCOPE": "film"}):
            self.assertEqual(account_scope(), "film")

    def test_shared_humor_drive_files_are_disjoint(self):
        for i in range(100):
            f = "drive-id-" + str(i)
            self.assertNotEqual(owned_humor_source("tarladaki", f),
                                owned_humor_source("penguen", f))
            self.assertEqual(owned_humor_source("tarladaki", f),
                             owned_humor_source("tarladaki", f))

    def test_failed_film_cannot_erase_toonzone(self):
        base = state({"toonzone:facebook:x": {
            "route": "toonzone", "platform": "facebook", "status": "done", "post_id": "10"},
            "film:instagram:z": {"route": "film", "platform": "instagram",
                                  "status": "uncertain"}})
        film = state({"toonzone:facebook:x": {
            "route": "toonzone", "platform": "facebook", "status": "uncertain"},
            "film:instagram:z": {"route": "film", "platform": "instagram",
                                 "status": "ready"}})
        merged = merge_account_states(base, {"film": film})
        self.assertEqual(merged["entries"]["toonzone:facebook:x"]["post_id"], "10")
        self.assertEqual(merged["entries"]["film:instagram:z"]["status"], "ready")

    def test_reports_merge_disjoint_route_results(self):
        base = state()
        one = state({"film:facebook:1": {"route": "film", "status": "uncertain"}})
        two = state({"toonzone:instagram:2": {"route": "toonzone",
                                               "status": "done", "post_id": "42"}})
        merged = merge_account_states(base, {"film": one, "toonzone": two})
        self.assertEqual(len(merged["entries"]), 2)
        self.assertEqual(merged["entries"]["toonzone:instagram:2"]["post_id"], "42")

    def test_foreign_or_corrupt_scope_rejected(self):
        with self.assertRaises(ValueError):
            merge_account_states(state(), {"unknown": state()})
        with self.assertRaises(ValueError):
            merge_account_states(state(), {"film": state({"wrong:x": {
                "route": "film", "status": "done"}})})

    def test_result_wins_over_intent_per_account(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for kind, status in (("intent", "intent"), ("result", "done")):
                p = root / ("link-state-" + kind + "-film") / "link-runtime" / "state.json"
                p.parent.mkdir(parents=True)
                p.write_text(json.dumps(state({"film:facebook:1": {
                    "route": "film", "status": status}})), encoding="utf-8")
            selected = read_scoped_results(root)
            self.assertEqual(selected["film"]["entries"]["film:facebook:1"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
