import unittest
from datetime import datetime, timedelta, timezone
from meta_external_slot_guard import admitted, fresh, uncontested, PATH, REPO

SLOT = datetime(2026, 12, 12, 9, 7, tzinfo=timezone.utc)
ENV = dict(EXTERNAL_SLOT_REQUEST="true", EXTERNAL_SLOT_ENABLED="true",
           EXTERNAL_MASTER_ENABLED="true", GITHUB_EVENT_NAME="workflow_dispatch",
           GITHUB_REF="refs/heads/main", GITHUB_RUN_ATTEMPT="1", AUTO_BACKFILL_ENABLED="false",
           PUBLISH_ACCOUNT_SCOPE="tarladaki", EXTERNAL_SLOT_EPOCH=str(int(SLOT.timestamp())))


class ExternalBoundaryTests(unittest.TestCase):
    def test_window_and_normal_slot_are_exact(self):
        self.assertEqual(admitted(ENV, SLOT + timedelta(minutes=20)), ("tarladaki", SLOT))
        for when in (SLOT, SLOT + timedelta(minutes=17), SLOT + timedelta(minutes=53)):
            self.assertIsNone(admitted(ENV, when))
        self.assertIsNone(admitted({**ENV, "EXTERNAL_SLOT_EPOCH": str(int(SLOT.timestamp()) + 60)}, SLOT + timedelta(minutes=22)))

    def test_master_stop_rerun_offroute_and_backfill_fail_closed(self):
        for k,v in [("EXTERNAL_MASTER_ENABLED","false"), ("EXTERNAL_SLOT_ENABLED",""),
                    ("GITHUB_RUN_ATTEMPT","2"), ("GITHUB_REF","refs/heads/elsewhere"),
                    ("PUBLISH_ACCOUNT_SCOPE","film"), ("PUBLISH_ACCOUNT_SCOPE","standard"),
                    ("AUTO_BACKFILL_ENABLED","true"), ("EXTERNAL_SLOT_EPOCH","not-a-slot")]:
            self.assertIsNone(admitted({**ENV,k:v}, SLOT + timedelta(minutes=20)), k)

    def test_single_fresh_exact_route_only(self):
        p = {"route":"gonle", "id":"media", "platforms":["instagram"]}
        s = {"entries":{"gonle:instagram:media":{"status":"intent","run_id":"123"}}}
        self.assertTrue(fresh([p], s, "gonle", 123))
        self.assertFalse(fresh([p,p], s, "gonle", 123))
        self.assertFalse(fresh([p], s, "penguen", 123))
        self.assertFalse(fresh([p], s, "gonle", 124))
        self.assertFalse(fresh([{**p,"resume_container_id":"old"}], s, "gonle", 123))


class ExternalRunIsolationTests(unittest.TestCase):
    def check(self, *, own_route="penguen", other_route="gonle", status="in_progress",
              title=True, jobs=True, overrides=None, job_names=None):
        target = datetime(2026, 12, 15, 12, 37, tzinfo=timezone.utc)
        now = target + timedelta(minutes=22)
        common = dict(path=PATH, head_branch="main",
                      head_repository={"full_name": REPO}, head_sha="a"*40,
                      created_at=(target + timedelta(minutes=20)).isoformat(),
                      event="workflow_dispatch", run_attempt=1)
        own = dict(common, id=1, status="in_progress")
        sibling = dict(common, id=2, status=status)
        if title:
            sibling["display_title"] = f"AVP external_slot:{other_route}:{int(target.timestamp())}"
        sibling.update(overrides or {})
        class API:
            def get(self, path):
                if "/jobs?" in path:
                    names = job_names if job_names is not None else (
                        [f"meta ({other_route})"] if jobs else [])
                    return {"total_count": len(names), "jobs": [{"name": n} for n in names]}
                return {"total_count": 2, "workflow_runs": [own, sibling]}
        return uncontested(API(), 1, own_route, target, now)

    def test_independent_gonle_and_penguen_are_not_mutually_blocked(self):
        self.assertTrue(self.check())
        self.assertTrue(self.check(own_route="gonle", other_route="penguen"))

    def test_same_account_and_shared_source_scope_still_blocked(self):
        self.assertFalse(self.check(other_route="penguen"))
        self.assertFalse(self.check(own_route="tarladaki", other_route="penguen"))

    def test_unknown_active_scope_and_old_version_fail_closed(self):
        self.assertFalse(self.check(title=False))
        self.assertFalse(self.check(jobs=False))
        self.assertFalse(self.check(overrides={"head_sha": "b"*40}))
        self.assertFalse(self.check(overrides={"event": "schedule"}))
        self.assertFalse(self.check(overrides={"run_attempt": 2}))
        self.assertFalse(self.check(job_names=["meta (gonle)", "meta (penguen)"]))
        self.assertFalse(self.check(job_names=["meta (unknown)"]))
        self.assertFalse(self.check(job_names=["meta (daily_laugh)"]))

    def test_completed_other_route_keeps_prior_behavior(self):
        self.assertTrue(self.check(status="completed", title=False))
        self.assertFalse(self.check(status="completed", other_route="penguen"))
