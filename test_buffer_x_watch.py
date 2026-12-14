import unittest
from datetime import datetime, timezone

from buffer_x_watch import audit


class WatchTests(unittest.TestCase):
    def test_error_and_empty_queue_are_reported_without_source_urls(self):
        now = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
        channels = [{"channel_key": "tarladaki"}]
        posts = {"tarladaki": [{"id": "post-1", "status": "error",
                                "due_at": "2026-12-06T06:00:00Z",
                                "asset_source_file_ids": ["private-file"]}]}
        report = audit(channels, posts, now)
        self.assertEqual([x["reason"] for x in report["attention"]],
                         ["buffer_posts_errored", "queue_empty_next_24h"])
        self.assertNotIn("private-file", str(report))

    def test_scheduled_post_keeps_queue_healthy(self):
        now = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
        channels = [{"channel_key": "gonle"}]
        posts = {"gonle": [{"id": "post-2", "status": "scheduled",
                            "due_at": "2026-12-07T10:00:00Z"}]}
        self.assertEqual([], audit(channels, posts, now)["attention"])
