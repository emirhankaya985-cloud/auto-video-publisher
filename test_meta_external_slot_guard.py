import unittest
from datetime import datetime, timedelta, timezone
from meta_external_slot_guard import admitted, fresh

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
