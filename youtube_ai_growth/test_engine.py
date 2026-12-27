import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from engine import evaluate, rank_outliers, MAX_JSON_BYTES

ENGINE = Path(__file__).with_name("engine.py")


def ref(i, views=100_000, age=5, subscribers=10_000):
    ident = f"{i:011d}"
    return {"video_id": ident, "source_url": f"https://www.youtube.com/watch?v={ident}",
            "observed_at": datetime.now(timezone.utc).isoformat(), "views": views,
            "channel_subscribers": subscribers, "age_days": age}


def strong_candidate():
    refs = [ref(i, views=100_000+i*1000, age=5+i) for i in range(1, 6)]
    return {
        "candidate_id": "test-approved",
        "video_asset": "local-video-ref-01",
        "research": {"competitor_videos": refs},
        "idea": {"topic": "Original topic", "topic_evidence": [
            {"video_id": row["video_id"], "views": row["views"]} for row in refs]},
        "packaging": {"title": "A specific original title", "thumbnail_concept": "Original visual concept",
                      "opening_30_seconds": "Problem, stakes, and promised payoff",
                      "title_thumbnail_hook_aligned": True, "description": "Description", "tags": ["topic"],
                      "thumbnail_asset": "local-thumbnail-ref-01"},
        "originality": {"evidence": "Source comparison and original script review complete",
                        "not_derivative": True},
        "retention": {"hook_has_clear_payoff": True,
                      "planned_narrative_beats": ["setup", "turn", "reveal", "conclusion"]},
        "rights": {"evidence": "Asset license and ownership register reviewed", "all_assets_cleared": True},
    }


class GrowthEngineTests(unittest.TestCase):
    def assert_held(self, candidate, blocker=None):
        report = evaluate(candidate)
        self.assertEqual(report["status"], "HELD")
        self.assertIsNone(report["publisher_handoff"])
        if blocker:
            self.assertIn(blocker, report["blockers"])

    def test_example_stays_held_without_handoff(self):
        source = ENGINE.parent / "examples" / "candidate.json"
        result = evaluate(json.loads(source.read_text(encoding="utf-8")))
        self.assertEqual(result["status"], "HELD")
        self.assertIsNone(result["publisher_handoff"])
        self.assertFalse(result["integration"]["publisher_called"])
        self.assertTrue(0 <= result["score"] <= 100)

    def test_outlier_ranking_is_descending(self):
        rows = rank_outliers([ref(1, views=100, age=10), ref(2, views=100000, age=2)])
        self.assertEqual(rows[0]["video_id"], "00000000002")

    def test_approved_candidate_creates_manual_handoff_only(self):
        report = evaluate(strong_candidate())
        self.assertEqual(report["status"], "APPROVED")
        self.assertGreaterEqual(report["score"], 80)
        self.assertTrue(report["publisher_handoff"]["manual_review_required"])
        self.assertFalse(report["publisher_handoff"]["auto_publish"])
        self.assertFalse(report["integration"]["publisher_called"])
        for metric in ("ctr", "average_view_duration_seconds", "audience_retention", "first_30s_dropoff"):
            self.assertIsNone(report["post_publication_metrics"][metric])

    def test_null_and_wrong_evidence_types_fail_closed(self):
        for field, blocker in (
              ("rights", "rights_evidence_missing_or_assets_not_cleared"),
              ("originality", "originality_evidence_missing_or_not_confirmed")):
            for value in (None, False, {}, [], 1, " ", "\ud800"):
                with self.subTest(field=field, value=repr(value)):
                    candidate = strong_candidate()
                    candidate[field]["evidence"] = value
                    self.assert_held(candidate, blocker)

    def test_explicit_false_rights_originality_and_alignment(self):
        for group, field in (("rights","all_assets_cleared"), ("originality","not_derivative"),
                             ("packaging","title_thumbnail_hook_aligned")):
            candidate = strong_candidate()
            candidate[group][field] = False
            self.assert_held(candidate)

    def test_exact_previous_80_point_bypass_fails(self):
        candidate = {
            "research": {"competitor_videos": [{}]*5},
            "packaging": {"title":None,"thumbnail_concept":None,"opening_30_seconds":None,"title_thumbnail_hook_aligned":True},
            "originality":{"evidence":None,"not_derivative":True},
            "retention":{"hook_has_clear_payoff":True,"planned_narrative_beats":"aaaa"},
            "rights":{"evidence":None,"all_assets_cleared":True},
        }
        self.assert_held(candidate)

    def test_missing_invalid_duplicate_research(self):
        for rows in ([{}]*5, [ref(1)]*5, [ref(1), ref(2)], "not-list", [ref(1)]*51):
            candidate = strong_candidate()
            candidate["research"]["competitor_videos"] = rows
            self.assert_held(candidate, "insufficient_outlier_research_minimum_3")
        for field, value in (("source_url", "https://youtube.com.evil.test/watch?v=00000000001"),
                             ("observed_at", None), ("views", True), ("views", 0),
                             ("channel_subscribers", -3), ("age_days", float("inf"))):
            candidate = strong_candidate()
            candidate["research"]["competitor_videos"][0][field] = value
            self.assert_held(candidate, "insufficient_outlier_research_minimum_3")

    def test_topic_evidence_must_link_to_distinct_rows(self):
        for evidence in ([{"views":99999}]*5, [], [{"video_id": "00000000001","views":1}]*5):
            candidate = strong_candidate()
            candidate["idea"]["topic_evidence"] = evidence
            self.assert_held(candidate,"insufficient_linked_topic_evidence_minimum_3")

    def test_beats_must_be_distinct_text_list(self):
        for beats in ("aaaa", {"a":1,"b":2,"c":3}, [None, [], {}], ["same","Same","same"]):
            candidate = strong_candidate()
            candidate["retention"]["planned_narrative_beats"] = beats
            self.assert_held(candidate, "retention_plan_needs_at_least_3_distinct_beats")

    def test_missing_invalid_assets_and_packaging_are_held(self):
        for asset in (None, "REPLACE_WITH_DRIVE_FILE_ID", "../sensitive/file", "https://example.com", "/absolute"):
            candidate = strong_candidate()
            candidate["video_asset"] = asset
            self.assert_held(candidate,"video_or_thumbnail_asset_missing_or_invalid")
        candidate = strong_candidate()
        candidate["packaging"]["thumbnail_asset"] = candidate["video_asset"]
        self.assert_held(candidate)
        for field in ("title", "thumbnail_concept", "opening_30_seconds"):
            candidate = strong_candidate()
            candidate["packaging"][field] = None
            self.assert_held(candidate)

    def test_invalid_shapes_hold_and_supplied_metrics_not_fabricated(self):
        for candidate in (None, [], "bad", {"research": []}, {"idea": 1}):
            self.assert_held(candidate)
        candidate = strong_candidate()
        candidate["post_publication_metrics"] = {"ctr": 999}
        self.assertIsNone(evaluate(candidate)["post_publication_metrics"]["ctr"])

    def test_cli_invalid_json_bounded_duplicate_and_nonfinite(self):
        invalid_inputs = (b'{}\\n', b'{"foo": 1, "foo": 2}', b'{"x": NaN}', b'{"x": 1e999}',
                          b'[]', b'x'*(MAX_JSON_BYTES+1))
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/"candidate.json"
            output = Path(tmp)/"report.json"
            for payload in invalid_inputs:
                output.unlink(missing_ok=True)
                source.write_bytes(payload)
                run = subprocess.run([sys.executable, str(ENGINE),"analyze",str(source),"--out",str(output)],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 2)
                report = json.loads(output.read_text())
                self.assertEqual(report["status"], "HELD")
                self.assertIsNone(report["publisher_handoff"])

    def test_cli_output_collision_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/"candidate.json"
            payload = json.dumps(strong_candidate())
            source.write_text(payload)
            unrelated = Path(tmp)/"existing"
            unrelated.write_text("preserve me")
            for output in (source, Path(tmp)/"hardlink", Path(tmp)/"symlink", unrelated):
                if output.name == "hardlink":
                    os.link(source, output)
                if output.name == "symlink":
                    output.symlink_to(source)
                run = subprocess.run([sys.executable, str(ENGINE),"analyze",str(source),"--out",str(output)],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(source.read_text(), payload)
                self.assertEqual(unrelated.read_text(), "preserve me")


if __name__ == "__main__":
    unittest.main()
