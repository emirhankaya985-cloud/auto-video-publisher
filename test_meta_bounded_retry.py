import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import meta_bounded_retry as retry

NOW = datetime(2026, 12, 12, 17, 5, tzinfo=timezone.utc)


def fixture(route="gonle"):
    return {
        "schema": 2, "run_id": "55", "state_available": True,
        "created_at_utc": (NOW - timedelta(minutes=4)).isoformat(),
        "confirmed_new_posts": 0, "unverified_done_entries": 0,
        "uncertain_pending_reconciliation": 0, "held_for_review": 0,
        "previous_ambiguous_by_route": {}, "planning_blocker_counts": {"disabled_route": 0},
        "step_outcomes": {"preflight": "success", "verify": "success", "plan": "success",
                          "publish": "failure"},
        "safe_pre_upload_retries": 1,
        "incidents": [{"route": route, "status": "ready", "platform": "facebook",
                       "reason": "media_preparation_failed", "action": "safe_to_reprepare_next_tick"}],
    }


def run_row(**overrides):
    return {"id": 55, "head_branch": "main", "path": retry.PATH,
            "head_repository": {"full_name": retry.REPO},
            "created_at": (NOW - timedelta(minutes=15)).isoformat(),
            "event": "schedule", "status": "completed", "conclusion": "failure", "run_attempt": 1,
            **overrides}


class Fake:
    def __init__(self, route="gonle"):
        self.runs = [run_row()]
        self.artifacts = [{"id": 88, "name": f"link-incident-report-{route}",
                           "expired": False, "workflow_run": {"id": 55}}]
        self.receipts = {88: fixture(route)}
        self.dispatches = []

    def get(self, path):
        if "/artifacts?" in path:
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        return {"total_count": len(self.runs), "workflow_runs": self.runs}

    def receipt(self, artifact_id):
        return self.receipts[artifact_id]

    def dispatch(self, route):
        self.dispatches.append(route)


class RetryTests(unittest.TestCase):
    def test_dry_run_never_dispatches(self):
        api = Fake()
        self.assertEqual(retry.run(api, NOW)["status"], "dry_run")
        self.assertEqual(api.dispatches, [])

    def test_exactly_one_scoped_dispatch_with_matching_preflight_and_recheck(self):
        api = Fake("daily_laugh")
        with patch.object(retry, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            result = retry.run(api, NOW, dispatch_allowed=True)
        self.assertEqual(result["status"], "dispatch_accepted_not_publication")
        self.assertEqual(api.dispatches, ["daily_laugh"])

    def test_active_publisher_or_prior_dispatch_holds(self):
        for row in (run_row(status="queued"), run_row(event="workflow_dispatch"), run_row(run_attempt=2)):
            api = Fake()
            api.runs = [row]
            self.assertEqual(retry.run(api, NOW, dispatch_allowed=True)["status"], "hold")
            self.assertFalse(api.dispatches)

    def test_confirmed_post_held_video_or_ambiguous_post_never_retried(self):
        for key, value in [
            ("confirmed_new_posts", 1), ("held_for_review", 1), ("unverified_done_entries", 1),
            ("uncertain_pending_reconciliation", 1), ("previous_ambiguous_by_route", {"gonle": 1}),
            ("previous_ambiguous_by_route", {"unknown": 1}), ("state_available", False),
            ("created_at_utc", (NOW - timedelta(minutes=80)).isoformat()),
        ]:
            api = Fake()
            api.receipts[88][key] = value
            self.assertEqual(retry.run(api, NOW, dispatch_allowed=True)["status"], "hold", key)

    def test_non_preparation_failure_auth_rate_limits_and_duplicates_held(self):
        for reason in ("rate_limit", "credentials_or_permissions", "visual_duplicate_review",
                       "meta_server_or_network", "invalid_media_or_graph_request"):
            api = Fake()
            api.receipts[88]["incidents"][0]["reason"] = reason
            self.assertEqual(retry.run(api, NOW, dispatch_allowed=True)["status"], "hold", reason)

    def test_wrong_account_and_origin_held(self):
        api = Fake()
        api.receipts[88]["incidents"][0]["route"] = "film"
        self.assertEqual(retry.decide(api, NOW)["status"], "hold")
        api = Fake()
        api.artifacts[0]["workflow_run"]["id"] = 56
        self.assertEqual(retry.decide(api, NOW)["status"], "hold")
        api = Fake("tarladaki")
        self.assertEqual(retry.decide(api, NOW)["status"], "hold")

    def test_partial_github_snapshot_fails_closed(self):
        api = Fake()
        api.get = lambda path: {"total_count": 102, "workflow_runs": api.runs}
        with self.assertRaisesRegex(ValueError, "partial evidence"):
            retry.run(api, NOW, dispatch_allowed=True)
        self.assertEqual(api.dispatches, [])

    def test_second_snapshot_change_blocks_dispatch(self):
        api = Fake()
        original = api.get
        snapshots = 0

        def get(path):
            nonlocal snapshots
            if "/runs?" in path:
                snapshots += 1
                if snapshots == 2:
                    api.runs.append(run_row(id=56, status="queued"))
            return original(path)

        api.get = get
        with patch.object(retry, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            self.assertEqual(retry.run(api, NOW, dispatch_allowed=True)["reason"], "evidence_changed")
        self.assertFalse(api.dispatches)

    def test_manual_and_rerun_paths_never_write(self):
        for event, attempt in (("workflow_dispatch", "1"), ("schedule", "2")):
            environ = {"GITHUB_REPOSITORY": retry.REPO, "GITHUB_REF": "refs/heads/main",
                       "GITHUB_EVENT_NAME": event, "GITHUB_RUN_ATTEMPT": attempt,
                       "LINK_AUTOMATION_ENABLED": "true", "META_SAFE_RETRY_ENABLED": "true"}
            with patch.dict(retry.os.environ, environ, clear=True), patch.object(retry, "GitHub"), patch.object(
                retry, "run", return_value={"status": "hold"}
            ) as check:
                retry.main()
                self.assertFalse(check.call_args.kwargs["dispatch_allowed"])
