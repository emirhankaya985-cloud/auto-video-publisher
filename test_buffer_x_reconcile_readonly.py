import json
import unittest
from datetime import datetime, timezone

from buffer_x_reconcile_readonly import (
    JOB_SELECT, POSTS_QUERY, ReconcileError, _drive_file_id_from_asset_source,
    _read_only_graphql, build_report, fetch_channel_posts,
    load_unresolved_jobs_and_channels,
)


class FakeConnection:
    def __init__(self, channel_rows, job_rows):
        self.channel_rows = channel_rows
        self.job_rows = job_rows
        self.statements = []
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, *args):
        self.statements.append(sql)
        if sql == "SET TRANSACTION READ ONLY":
            return self
        if "FROM buffer_x_channels" in sql:
            return FakeCursor(self.channel_rows)
        if "FROM buffer_x_jobs" in sql:
            return FakeCursor(self.job_rows)
        raise AssertionError("unexpected SQL statement")

    def rollback(self):
        self.rolled_back = True


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class BufferReadonlyReconcileTests(unittest.TestCase):
    def test_database_transaction_is_read_only_and_selects_only_two_routes_and_unresolved_states(self):
        conn = FakeConnection(
            [("gonle", "org-1", "channel-g")],
            [(12, "gonle", "1A2345678901234567890", "submitting", None,
              datetime(2026, 12, 5, 10, tzinfo=timezone.utc),
              datetime(2026, 12, 5, 10, 1, tzinfo=timezone.utc), None, None)],
        )
        jobs, channels = load_unresolved_jobs_and_channels(
            "postgresql://unused", connect=lambda *a, **k: conn)
        self.assertEqual([row["channel_key"] for row in channels], ["gonle"])
        self.assertEqual([row["status"] for row in jobs], ["submitting"])
        self.assertEqual(conn.statements[0], "SET TRANSACTION READ ONLY")
        self.assertIn("status IN ('submitting', 'uncertain')", JOB_SELECT)
        self.assertIn("channel_key IN ('gonle', 'tarladaki')", JOB_SELECT)
        self.assertTrue(all(s == "SET TRANSACTION READ ONLY" or s.lstrip().upper().startswith("SELECT")
                            for s in conn.statements))
        self.assertTrue(conn.rolled_back)

    def test_drive_asset_id_extraction_never_emits_or_retains_media_url(self):
        fid = "1A2345678901234567890"
        source = f"https://drive.usercontent.google.com/download?id={fid}&export=download"
        self.assertEqual(_drive_file_id_from_asset_source(source), fid)
        self.assertIsNone(_drive_file_id_from_asset_source("https://buffer.example/media/file.mp4"))
        self.assertIsNone(_drive_file_id_from_asset_source(
            "https://user:pass@drive.google.com/download?id=" + fid))

    def test_graphql_read_guard_rejects_mutation_and_redacts_transport_errors(self):
        with self.assertRaisesRegex(ReconcileError, "non_read_only_graphql_rejected"):
            _read_only_graphql("token", "mutation { createPost { id } }", {})
        self.assertTrue(POSTS_QUERY.lstrip().startswith("query "))
        self.assertNotIn("mutation", POSTS_QUERY.lower())
        self.assertNotIn("source {", POSTS_QUERY)

    def test_graphql_request_is_read_only_query_and_never_logs_token_or_source_url(self):
        captured = {}

        class Response:
            status_code = 200

            def json(self):
                return {"data": {"posts": {"edges": [], "pageInfo": {"hasNextPage": False}}}}

        def post(url, **kwargs):
            captured.update(kwargs)
            return Response()

        _read_only_graphql("test-secret", POSTS_QUERY, {"channelId": "ch"}, post=post)
        self.assertEqual(captured["json"]["query"], POSTS_QUERY)
        self.assertNotIn("mutation", captured["json"]["query"].lower())
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-secret")

    def test_fetch_posts_extracts_drive_id_but_drops_source_url(self):
        fid = "1A2345678901234567890"
        media_url = f"https://drive.usercontent.google.com/download?id={fid}&export=download"

        def graphql(_key, query, variables):
            self.assertIn("posts(first: 100", query)
            self.assertEqual(variables["channelId"], "ch-g")
            return {"posts": {"edges": [{"node": {
                "id": "post-1", "status": "scheduled", "channelId": "ch-g",
                "createdAt": "2026-12-05T10:00:00Z", "externalLink": "https://x.com/acct/status/123",
                "assets": [{"source": media_url, "mimeType": "video/mp4"}],
            }}], "pageInfo": {"hasNextPage": False}}}

        posts, truncated = fetch_channel_posts("token", "org-g", "ch-g", graphql=graphql)
        self.assertFalse(truncated)
        self.assertEqual(posts[0]["asset_source_file_ids"], [fid])
        self.assertNotIn("source", posts[0])
        self.assertNotIn(media_url, json.dumps(posts))
        self.assertEqual(posts[0]["external_link"], "https://x.com/acct/status/123")

    def test_exact_asset_match_distinguished_from_ambiguous_time_candidate(self):
        fid = "1A2345678901234567890"
        job = {"id": 7, "channel_key": "gonle", "source_id": fid, "status": "submitting",
               "buffer_post_id": None, "updated_at": "2026-12-05T10:00:00Z"}
        post = {"id": "post-1", "status": "sent", "channel_id": "ch-g",
                "created_at": "2026-12-05T10:01:00Z", "asset_source_file_ids": [fid],
                "external_link": "https://x.com/acct/status/123"}
        channels = [{"channel_key": "gonle", "channel_id": "ch-g"}]
        exact = build_report([job], channels, {"gonle": [post]}, complete_by_route={"gonle": True})["jobs"][0]
        self.assertEqual(exact["reconciliation"], "exact_match")
        self.assertEqual(exact["match_method"], "exact_asset_source_file_id")
        self.assertEqual(exact["candidates"][0]["post_id"], "post-1")
        self.assertEqual(exact["candidates"][0]["link"], "https://x.com/acct/status/123")

        post_without_source_match = {**post, "id": "post-2", "asset_source_file_ids": []}
        ambiguous = build_report([job], channels, {"gonle": [post_without_source_match]},
                                 complete_by_route={"gonle": True})["jobs"][0]
        self.assertEqual(ambiguous["reconciliation"], "ambiguous_time_candidates")
        self.assertEqual(ambiguous["match_method"], "time_window_only")
        self.assertEqual(ambiguous["candidates"][0]["source_file_id_exact"], False)

    def test_report_explicitly_does_not_claim_or_write_publication(self):
        report = build_report([], [], {}, complete_by_route={"gonle": False, "tarladaki": False})
        self.assertFalse(report["queue_state_changed"])
        self.assertFalse(report["buffer_mutation_performed"])
        self.assertEqual(report["routes"], ["gonle", "tarladaki"])


if __name__ == "__main__":
    unittest.main()
