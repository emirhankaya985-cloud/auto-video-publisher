import unittest
from datetime import timedelta

from meta_bounded_retry import PATH, REPO
from normal_noon_fallback import (EXPIRES, LOOKBACK, MARKER, OPENS, SUBJECT,
                                 authorized, no_competing_attempt, valid_fresh_plan)


def row(run_id, *, event="schedule", status="completed", repo=REPO):
    return {"id": run_id, "event": event, "status": status, "run_attempt": 1,
            "path": PATH, "head_branch": "main", "head_repository": {"full_name": repo},
            "created_at": (LOOKBACK + timedelta(minutes=7 if run_id != 1 else 54)).isoformat()}


class Fake:
    def __init__(self, rows, jobs, partial=False):
        self.rows, self.jobs, self.partial = rows, jobs, partial

    def get(self, path):
        if "/workflows/" in path:
            return {"total_count": len(self.rows) + self.partial, "workflow_runs": self.rows}
        return {"total_count": len(self.jobs), "jobs": [{"name": n} for n in self.jobs]}


class ExactNoonTests(unittest.TestCase):
    def test_marker_requires_added_file_active_flags_exact_date_and_attempt_one(self):
        base = dict(event="push", ref="refs/heads/main", subject=SUBJECT, added=[MARKER],
                    now=OPENS, attempt=1, enabled=True, route_enabled=True)
        self.assertTrue(authorized(**base))
        for delta in ({"event": "workflow_dispatch"}, {"ref": "refs/heads/other"},
                      {"subject": SUBJECT + " x"}, {"added": []}, {"attempt": 2},
                      {"enabled": False}, {"route_enabled": False}, {"now": EXPIRES},
                      {"now": OPENS - timedelta(seconds=1)}):
            with self.subTest(delta=delta):
                self.assertFalse(authorized(**(base | delta)))

    def test_only_complete_nonoverlapping_history_allows_normal_slot(self):
        now = OPENS + timedelta(minutes=3)
        own = row(1, event="push", status="in_progress")
        self.assertTrue(no_competing_attempt(Fake([own], []), 1, now))
        self.assertTrue(no_competing_attempt(Fake([own, row(2)], ["meta (film)"]), 1, now))
        for api in (Fake([own, row(2)], ["meta (tarladaki)"]),
                    Fake([own, row(2, status="queued")], ["meta (film)"]),
                    Fake([own, row(2, event="workflow_dispatch")], ["meta (film)"]),
                    Fake([own, row(2, repo="foreign/repo")], ["meta (film)"]),
                    Fake([own, row(2)], []), Fake([own, row(2)], ["unrecognized"]),
                    Fake([row(2)], ["meta (film)"])):
            self.assertFalse(no_competing_attempt(api, 1, now))
        with self.assertRaises(ValueError):
            no_competing_attempt(Fake([own], [], partial=True), 1, now)
        self.assertFalse(no_competing_attempt(Fake([own], []), 1, EXPIRES))

    def test_never_resumes_or_reclaims_an_old_provider_attempt(self):
        plan = {"route": "tarladaki", "id": "source", "platforms": ["instagram"]}
        entry = {"status": "intent", "run_id": "1", "prepublish_retry_count": 0}
        state = {"entries": {"tarladaki:instagram:source": entry}}
        self.assertTrue(valid_fresh_plan([plan], state, 1))
        self.assertFalse(valid_fresh_plan([plan, plan], state, 1))
        self.assertFalse(valid_fresh_plan([plan | {"resume_container_id": "123"}], state, 1))
        self.assertFalse(valid_fresh_plan([plan], state, 2))
        entry["prepublish_retry_count"] = 1
        self.assertFalse(valid_fresh_plan([plan], state, 1))
