import unittest

from engine import evaluate, rank_outliers


def strong_candidate():
    return {
        "candidate_id": "test-approved",
        "video_asset": "drive-file-id-placeholder",
        "research": {"competitor_videos": [
            {"video_id": str(i), "title": f"Reference {i}", "views": 100000 + i * 1000,
             "channel_subscribers": 10000, "age_days": 5 + i, "source_url": f"https://example.com/{i}"}
            for i in range(1, 6)
        ]},
        "idea": {"topic_evidence": [{"views": 120000}, {"views": 90000}, {"views": 80000},
                                     {"views": 110000}, {"views": 95000}]},
        "packaging": {"title": "A specific original title", "thumbnail_concept": "Original visual concept",
                      "opening_30_seconds": "Problem, stakes, and promised payoff",
                      "title_thumbnail_hook_aligned": True, "description": "Description", "tags": ["topic"]},
        "originality": {"evidence": "Source comparison and original script review complete",
                        "not_derivative": True},
        "retention": {"hook_has_clear_payoff": True,
                      "planned_narrative_beats": ["setup", "turn", "reveal", "conclusion"]},
        "rights": {"evidence": "Asset license and ownership register reviewed", "all_assets_cleared": True},
    }


class GrowthEngineTests(unittest.TestCase):
    def test_outlier_ranking_is_descending(self):
        rows = rank_outliers([
            {"video_id": "low", "views": 100, "channel_subscribers": 1000, "age_days": 10},
            {"video_id": "high", "views": 100000, "channel_subscribers": 1000, "age_days": 2},
        ])
        self.assertEqual(rows[0]["video_id"], "high")

    def test_approved_candidate_creates_manual_handoff_only(self):
        report = evaluate(strong_candidate())
        self.assertEqual(report["status"], "APPROVED")
        self.assertGreaterEqual(report["score"], 80)
        self.assertTrue(report["publisher_handoff"]["manual_review_required"])
        self.assertFalse(report["publisher_handoff"]["auto_publish"])
        self.assertFalse(report["integration"]["publisher_called"])

    def test_missing_rights_evidence_fails_closed(self):
        candidate = strong_candidate()
        candidate["rights"] = {"evidence": "", "all_assets_cleared": False}
        report = evaluate(candidate)
        self.assertEqual(report["status"], "HELD")
        self.assertIsNone(report["publisher_handoff"])
        self.assertIn("rights_evidence_missing_or_assets_not_cleared", report["blockers"])

    def test_missing_originality_evidence_fails_closed(self):
        candidate = strong_candidate()
        candidate["originality"] = {"evidence": "", "not_derivative": False}
        report = evaluate(candidate)
        self.assertEqual(report["status"], "HELD")
        self.assertIsNone(report["publisher_handoff"])

    def test_unverified_packaging_alignment_blocks(self):
        candidate = strong_candidate()
        candidate["packaging"]["title_thumbnail_hook_aligned"] = False
        report = evaluate(candidate)
        self.assertEqual(report["status"], "HELD")
        self.assertIn("title_thumbnail_hook_alignment_not_verified", report["blockers"])


if __name__ == "__main__":
    unittest.main()
