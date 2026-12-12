import unittest
from datetime import datetime

from daily_report_slot_draft import BACKUP, PRIMARY, admission_slot, decide


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.claims = set()
        self.now = datetime.fromisoformat("2026-12-13T00:50:00+03:00")
        self.row = {
            "id": 9, "workflow_id": 60, "event": "schedule", "head_branch": "main",
            "created_at": "2026-12-12T21:47:00Z",
        }

    def claim(self, key):
        if key in self.claims:
            return False
        self.claims.add(key)
        return True

    def verdict(self, *, mode=BACKUP, index=None, claim=None, attempt=1):
        return decide(mode, self.now, attempt=attempt, index=index, self_id=9,
                      workflow_id=60, claim=self.claim if claim is None else claim)

    def test_shared_slot_claim_blocks_late_original_after_backup(self):
        self.assertEqual(self.verdict(index={"total_count": 1, "workflow_runs": [self.row]}), "admit")
        self.assertEqual(self.verdict(mode=PRIMARY), "already_claimed")

    def test_shared_slot_claim_blocks_backup_after_primary(self):
        self.assertEqual(self.verdict(mode=PRIMARY), "admit")
        self.assertEqual(self.verdict(index={"total_count": 1, "workflow_runs": [self.row]}), "already_claimed")

    def test_index_holds_other_run_in_every_state_and_incomplete_evidence(self):
        other = {**self.row, "id": 8, "created_at": "2026-12-12T20:55:00Z"}
        cases = [None, {"total_count": 0, "workflow_runs": []},
                 {"total_count": 2, "workflow_runs": [self.row]},
                 {"total_count": 2, "workflow_runs": [self.row, self.row]},
                 {"total_count": 1, "workflow_runs": [{**self.row, "created_at": "invalid"}]},
                 {"total_count": 1, "workflow_runs": [{**self.row, "workflow_id": 61}]}]
        for state in ("queued", "in_progress", "completed"):
            cases.append({"total_count": 2, "workflow_runs": [self.row, {**other, "status": state}]})
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertEqual(self.verdict(index=payload), "observed_or_unverified")
        self.assertFalse(self.claims)

    def test_stale_or_replayed_both_routes_held(self):
        for mode in (PRIMARY, BACKUP):
            self.assertEqual(self.verdict(mode=mode, attempt=2), "outside_or_repeated")
            self.assertIsNone(admission_slot(mode, datetime.fromisoformat("2026-12-13T13:42:00+03:00")))
        self.assertIsNone(admission_slot(BACKUP, datetime.fromisoformat("2026-12-13T00:46:59+03:00")))
        self.assertIsNone(admission_slot(BACKUP, datetime.fromisoformat("2026-12-13T01:15:00+03:00")))
        self.assertEqual(str(admission_slot(PRIMARY, datetime.fromisoformat("2026-12-12T23:59:00+03:00"))), "2026-12-12")
        self.assertEqual(str(admission_slot(BACKUP, datetime.fromisoformat("2026-12-13T00:47:00+03:00"))), "2026-12-12")

    def test_claim_failure_held(self):
        idx = {"total_count": 1, "workflow_runs": [self.row]}
        self.assertEqual(self.verdict(index=idx, claim=lambda key: None), "claim_unverified")

        def denied(key):
            raise OSError("DB unavailable")
        self.assertEqual(self.verdict(index=idx, claim=denied), "claim_unverified")


if __name__ == "__main__":
    unittest.main()
