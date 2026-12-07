import unittest

from buffer_x_recover import decision


class RecoveryDecisionTests(unittest.TestCase):
    def setUp(self):
        self.job = {"buffer_post_id": "buffer-1", "source_id": "drive-1"}
        self.post = {"id": "buffer-1", "channel_id": "x-1", "status": "error",
                     "external_link": None, "asset_source_file_ids": ["drive-1"]}

    def test_exact_failed_post_can_use_same_id(self):
        self.assertEqual("eligible", decision(self.job, self.post, "x-1", [self.post]))

    def test_other_sent_post_blocks_retry(self):
        other = {**self.post, "id": "buffer-2", "status": "sent"}
        self.assertEqual("possible_duplicate", decision(self.job, self.post, "x-1", [self.post, other]))

    def test_wrong_source_or_sent_post_blocks_retry(self):
        self.assertEqual("unverified", decision(self.job, {**self.post, "asset_source_file_ids": []}, "x-1", [self.post]))
        self.assertEqual("unverified", decision(self.job, {**self.post, "status": "sent"}, "x-1", [self.post]))
