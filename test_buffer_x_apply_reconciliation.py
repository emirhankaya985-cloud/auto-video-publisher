import unittest
from unittest.mock import patch

from buffer_x_apply_reconciliation import (
    ApplyError, LOCK_DUPLICATE_POSTS, LOCK_JOBS, UPDATE_FAILED_JOB,
    UPDATE_SENT_JOB, apply_exact_sent_matches, build_apply_plan,
)


def record(job_id=1, *, route="gonle", file_id="drive-file-id-000000001",
           queue_status="submitting", post_id="buf-post-1", state="sent",
           link="https://x.com/acct/status/1", channel="channel-g", exact=True,
           reconciliation="exact_match", method="exact_asset_source_file_id",
           complete=True):
    return {
        "job_id": job_id, "route": route, "source_file_id": file_id,
        "queue_status": queue_status, "buffer_post_id_recorded": None,
        "buffer_history_complete": complete, "reconciliation": reconciliation,
        "match_method": method,
        "candidates": [{"post_id": post_id, "buffer_status": state,
                        "channel_id": channel, "link": link,
                        "source_file_id_exact": exact}],
    }


def report(*jobs, channels=None):
    return {"status": "read_only_reconciliation_candidates", "queue_state_changed": False,
            "buffer_mutation_performed": False,
            "channel_ids_by_route": channels or {"gonle": "channel-g", "tarladaki": "channel-t"},
            "history_complete_by_route": {"gonle": True, "tarladaki": True}, "jobs": list(jobs)}


class Cursor:
    def __init__(self, rows=(), rowcount=1):
        self.rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows, *, duplicates=()):
        self.rows = {int(row[0]): row for row in rows}
        self.duplicates = list(duplicates)
        self.statements = []
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        if sql == LOCK_JOBS:
            return Cursor([self.rows[job_id] for job_id in params[0] if job_id in self.rows])
        if sql == LOCK_DUPLICATE_POSTS:
            return Cursor(self.duplicates)
        if sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB):
            return Cursor(rowcount=1)
        return Cursor()

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class BufferApplyReconciliationTests(unittest.TestCase):
    def test_plan_accepts_exact_sent_and_marks_exact_buffer_error_failed(self):
        sent = record(1)
        failed = record(2, route="tarladaki", file_id="drive-file-id-000000002",
                        post_id="buf-error-2", state="error", link=None, channel="channel-t")
        ambiguous = record(3, post_id="buf-time", reconciliation="ambiguous_time_candidates",
                           method="time_window_only", exact=False)
        plan = build_apply_plan(report(sent, failed, ambiguous))
        self.assertEqual([(item["job_id"], item["target_status"]) for item in plan["eligible"]],
                         [(1, "sent"), (2, "failed")])
        self.assertEqual(plan["eligible"][1]["post_url"], None)
        self.assertEqual(plan["held"], [{"job_id": 3, "route": "gonle",
                                         "reason": "source_file_id_not_exact"}])

    def test_plan_holds_error_without_post_id_and_sent_without_permalink(self):
        error_no_id = record(1, state="error", post_id="", link=None)
        sent_no_link = record(2, state="sent", post_id="buf-post-2", link=None)
        plan = build_apply_plan(report(error_no_id, sent_no_link))
        self.assertEqual(plan["eligible"], [])
        self.assertEqual({item["reason"] for item in plan["held"]},
                         {"buffer_error_post_id_missing", "post_id_or_link_missing"})

    def test_duplicate_buffer_post_id_in_report_holds_all_conflicting_rows(self):
        plan = build_apply_plan(report(record(1), record(2, file_id="drive-file-id-000000002")))
        self.assertEqual(plan["eligible"], [])
        self.assertEqual([item["reason"] for item in plan["held"]],
                         ["duplicate_match_in_batch", "duplicate_match_in_batch"])

    def test_channel_mismatch_fails_closed(self):
        plan = build_apply_plan(report(record(1, channel="other-channel")))
        self.assertEqual(plan["eligible"], [])
        self.assertEqual(plan["held"][0]["reason"], "channel_mismatch")

    def test_dry_run_never_connects_or_writes(self):
        plan = build_apply_plan(report(record()))
        result = apply_exact_sent_matches("unused", plan, apply=False,
                                          connect=lambda *_a, **_k: self.fail("unexpected connect"))
        self.assertEqual(result["status"], "dry_run")
        self.assertFalse(result["queue_state_changed"])

    def test_cli_requires_explicit_apply_true_before_reading_database(self):
        with patch.dict("os.environ", {"BUFFER_RECONCILE_APPLY": "false"}, clear=True):
            from buffer_x_apply_reconciliation import main
            with self.assertRaisesRegex(ApplyError, "explicit_apply_flag_required"):
                main()

    def test_apply_updates_sent_and_failed_with_events_in_same_transaction(self):
        plan = build_apply_plan(report(
            record(1),
            record(2, route="tarladaki", file_id="drive-file-id-000000002",
                   post_id="buf-error-2", state="error", link=None, channel="channel-t"),
        ))
        conn = FakeConnection([
            (1, "gonle", "drive-file-id-000000001", "submitting", None, None),
            (2, "tarladaki", "drive-file-id-000000002", "uncertain", None, None),
        ])
        result = apply_exact_sent_matches("unused", plan, apply=True,
                                          connect=lambda *_a, **_k: conn)
        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["failed_job_ids"], [2])
        self.assertTrue(conn.committed)
        writes = [sql for sql, _ in conn.statements if sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB)]
        events = [params for sql, params in conn.statements if sql.startswith("INSERT INTO buffer_x_events")]
        self.assertEqual(len(writes), 2)
        self.assertEqual(events, [(1, "reconciled_sent", "buffer_exact_drive_id_match"),
                                   (2, "reconciled_failed", "buffer_exact_drive_id_match_error")])
        self.assertIn("retry_after=NULL", UPDATE_FAILED_JOB)
        self.assertIn("post_url=NULL", UPDATE_FAILED_JOB)
        self.assertTrue(any(sql == LOCK_DUPLICATE_POSTS for sql, _ in conn.statements))

    def test_stale_row_aborts_batch_before_any_update(self):
        plan = build_apply_plan(report(record()))
        conn = FakeConnection([(1, "gonle", "drive-file-id-000000001", "pending", None, None)])
        with self.assertRaisesRegex(ApplyError, "stale_queue_state"):
            apply_exact_sent_matches("unused", plan, apply=True, connect=lambda *_a, **_k: conn)
        self.assertFalse(conn.committed)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(any(sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB) for sql, _ in conn.statements))

    def test_conflicting_existing_sent_permalink_aborts_batch(self):
        plan = build_apply_plan(report(record()))
        conn = FakeConnection([(1, "gonle", "drive-file-id-000000001", "submitting", None,
                                "https://x.com/another/status/99")])
        with self.assertRaisesRegex(ApplyError, "recorded_post_url_conflicts"):
            apply_exact_sent_matches("unused", plan, apply=True, connect=lambda *_a, **_k: conn)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(any(sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB) for sql, _ in conn.statements))

    def test_buffer_error_row_with_any_existing_permalink_aborts_batch(self):
        plan = build_apply_plan(report(record(
            route="tarladaki", file_id="drive-file-id-000000002", post_id="buf-error-2",
            state="error", link=None, channel="channel-t",
        )))
        conn = FakeConnection([(1, "tarladaki", "drive-file-id-000000002", "submitting", None,
                                "https://x.com/stale/status/5")])
        with self.assertRaisesRegex(ApplyError, "failed_post_url_already_present"):
            apply_exact_sent_matches("unused", plan, apply=True, connect=lambda *_a, **_k: conn)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(any(sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB) for sql, _ in conn.statements))

    def test_existing_buffer_post_id_duplicate_aborts_before_update(self):
        plan = build_apply_plan(report(record()))
        conn = FakeConnection([(1, "gonle", "drive-file-id-000000001", "submitting", None, None)],
                              duplicates=[(99, "buf-post-1")])
        with self.assertRaisesRegex(ApplyError, "buffer_post_id_already_assigned"):
            apply_exact_sent_matches("unused", plan, apply=True, connect=lambda *_a, **_k: conn)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(any(sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB) for sql, _ in conn.statements))

    def test_database_channel_mismatch_aborts_before_update(self):
        plan = build_apply_plan(report(record()))
        conn = FakeConnection([(1, "tarladaki", "drive-file-id-000000001", "submitting", None, None)])
        with self.assertRaisesRegex(ApplyError, "channel_mismatch"):
            apply_exact_sent_matches("unused", plan, apply=True, connect=lambda *_a, **_k: conn)
        self.assertTrue(conn.rolled_back)
        self.assertFalse(any(sql in (UPDATE_SENT_JOB, UPDATE_FAILED_JOB) for sql, _ in conn.statements))

    def test_duplicate_ids_in_apply_plan_are_rejected(self):
        plan = {"eligible": [
            {"job_id": 1, "post_id": "same", "target_status": "sent"},
            {"job_id": 2, "post_id": "same", "target_status": "sent"},
        ]}
        with self.assertRaisesRegex(ApplyError, "duplicate_ids_in_apply_plan"):
            apply_exact_sent_matches("unused", plan, apply=True,
                                    connect=lambda *_a, **_k: self.fail("unexpected connect"))


if __name__ == "__main__":
    unittest.main()
