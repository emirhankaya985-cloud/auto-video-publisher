import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import youtube_growth as growth
import youtube_main_bridge as bridge

ROUTE, SRC, CAPTION = "gonle", "test-source", "Owner-created fixture"
MEDIA = b"synthetic test bytes, not live media"


def evidence():
    rows = [
        {"video_id": f"mockvid{i:04d}", "channel_id": "fixture-channel",
         "format": "shorts", "niche": "science", "observed_hours": 168,
         "source": "owner_export_or_public_verified", "views": count}
        for i, count in enumerate([100, 100, 110, 120, 500])
    ]
    return {f"{ROUTE}:{SRC}": {
        "owner_reviewed": True, "caption_sha256": growth.digest(CAPTION),
        "media_sha256": hashlib.sha256(MEDIA).hexdigest(), "thumbnail_sha256": "a" * 64,
        "rights": {"video": "owner_created", "audio": "owner_created",
                   "thumbnail": "owner_created", "evidence_ref": "fixture only"},
        "originality_reviewed": True, "format": "shorts", "niche": "science",
        "idea": "Original explanation", "audience": "Curious students",
        "differentiator": "Original demonstration", "research_samples": rows,
        "title": "An original experiment", "thumbnail_concept": "Original illustration",
        "title_thumbnail_truthful": True, "thumbnail_matches_content": True,
        "opening_hook": "Show the question and result", "opening_reviewed": True,
        "early_payoff": True, "promise_delivered": True,
    }}


class GrowthTests(unittest.TestCase):
    def test_original_review_passes_without_fabricated_metrics(self):
        verdict = growth.assess(ROUTE, SRC, CAPTION, evidence())
        self.assertEqual(verdict["status"], "passed")
        self.assertEqual(verdict["score"], 80)
        self.assertFalse(verdict["historical_metrics_available"])
        self.assertGreaterEqual(verdict["outlier_ratio"], 2)
        self.assertEqual(verdict["receipt"]["title"], "An original experiment")

    def test_short_metrics_are_not_longform_ctr(self):
        records = evidence()
        records[f"{ROUTE}:{SRC}"]["historical_metrics"] = {
            "source": "owner_youtube_analytics", "format": "shorts",
            "video_count": 5, "impressions_ctr_pct": 10, "retention_30s_pct": 80}
        self.assertEqual(growth.assess(ROUTE, SRC, CAPTION, records)["score"], 80)
        records[f"{ROUTE}:{SRC}"]["historical_metrics"].update(
            stayed_to_watch_pct=60, average_percentage_viewed=110)
        records[f"{ROUTE}:{SRC}"].update(packaging_experiment="Test clearer premise",
                                             retention_experiment="Move payoff earlier")
        self.assertEqual(growth.assess(ROUTE, SRC, CAPTION, records)["score"], 100)

    def test_hard_holds_override_score_and_unknown_data(self):
        for field, value in [
            ("owner_reviewed", False), ("originality_reviewed", False),
            ("rights", {"video": "unknown"}), ("thumbnail_sha256", ""),
            ("title_thumbnail_truthful", False), ("opening_reviewed", False),
            ("research_samples", []),
        ]:
            with self.subTest(field=field):
                records = evidence()
                records[f"{ROUTE}:{SRC}"][field] = value
                result = growth.assess(ROUTE, SRC, CAPTION, records)
                self.assertEqual(result["status"], "held")
                self.assertNotIn("receipt", result)
        self.assertEqual(growth.assess(ROUTE, SRC, "changed", evidence())["status"], "held")
        self.assertEqual(growth.assess(ROUTE, SRC, CAPTION, {})["status"], "held")

    def test_outlier_requires_same_channel_format_window_and_distinct_ids(self):
        rows = evidence()[f"{ROUTE}:{SRC}"]["research_samples"]
        for field, value in [("observed_hours", 24), ("format", "longform"),
                             ("channel_id", "wrong"), ("video_id", rows[1]["video_id"])]:
            fixture = copy.deepcopy(rows)
            fixture[0][field] = value
            self.assertIsNone(growth.outlier_signal(fixture, "shorts", "science"))

    def test_report_never_leaks_source_caption_title_or_review_data(self):
        item = {"route": ROUTE, "id": SRC, "captions": {"facebook": CAPTION}}
        result = growth.review_plan([item, item, {"route": "film", "id": "x"}], evidence())
        self.assertEqual(result["planned"], 1)
        self.assertEqual(result["by_route"][ROUTE], {"passed": 1})
        self.assertFalse(result["upload_attempted"])
        output = json.dumps(result)
        for value in [SRC, CAPTION, "An original experiment", "fixture only"]:
            self.assertNotIn(value, output)

    def test_history_does_not_fake_metrics_or_treat_old_meta_as_youtube(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "history.jsonl"
            p.write_text(json.dumps({"platform": "Facebook", "metric": "view_count", "status": "ok", "value": 100}) + "\n")
            result = growth.research_history(p, today=datetime(2026, 12, 28, tzinfo=timezone.utc))
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["ctr_retention"], "unavailable_in_view_archive")

    def test_history_preliminary_has_no_video_ids_and_cannot_authorize(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "history.jsonl"
            rows = [{"platform": "YouTube", "entity_type": "video", "metric": "view_count",
                     "status": "ok", "source_api": "youtube.data.v3.videos.statistics.viewCount",
                     "account": "❤️ Gönle Düşen", "entity_id": f"private{i}", "value": value,
                     "measured_at": "2026-12-27T00:00:00+00:00",
                     "published_at": "2026-12-20T00:00:00+00:00"}
                    for i, value in enumerate([100,100,110,120,500])]
            p.write_text("\n".join(json.dumps(row) for row in rows))
            result = growth.research_history(p, today=datetime(2026, 12, 28, tzinfo=timezone.utc))
            self.assertEqual(result["status"], "preliminary")
            self.assertEqual(result["accounts"]["gonle"]["samples"], 5)
            self.assertNotIn("private0", json.dumps(result))

    def test_bridge_missing_evidence_holds_before_google_and_preserves_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, plan = Path(tmp)/"state.json", Path(tmp)/"plan.json"
            state.write_text(json.dumps({"entries": {"meta": {"status": "intent"}}}))
            plan.write_text(json.dumps([{"route": ROUTE, "id": SRC, "name": "video.mp4",
                                        "captions": {"facebook": CAPTION}}]))
            with patch.object(bridge, "STATE", state), patch.object(bridge, "PLAN", plan), \
                    patch.dict(os.environ, {"GITHUB_RUN_ID": "123", "TOKEN_GONLE_DUSEN_JSON": "fixture"}, clear=True), \
                    patch.object(growth, "load_evidence", return_value={}), patch.object(bridge, "check_channel") as check:
                bridge.prepare()
                check.assert_not_called()
            saved = json.loads(state.read_text())
            self.assertEqual(saved["youtube_entries"], {})
            self.assertEqual(saved["youtube_growth_holds"], [ROUTE])
            self.assertEqual(saved["entries"], {"meta": {"status": "intent"}})

    def test_publish_rechecks_review_before_any_provider_call(self):
        records = evidence()
        receipt = growth.assess(ROUTE, SRC, CAPTION, records)["receipt"]
        entry = {"status": "intent", "run_id": "123", "attempt": "1", "route": ROUTE,
                 "source_id": SRC, "channel_id": bridge.ROUTES[ROUTE][2],
                 "title": receipt["title"], "caption": CAPTION, "growth_receipt": receipt}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/"state.json"
            state.write_text(json.dumps({"youtube_entries": {f"{ROUTE}:{SRC}": entry}}))
            with patch.object(bridge, "STATE", state), patch.object(growth, "load_evidence", return_value={}), \
                 patch.dict(os.environ, {"GITHUB_RUN_ID": "123", "YOUTUBE_PUBLISHING_ENABLED": "true",
                                         "YOUTUBE_INTENT_ARCHIVED": "true"}, clear=True), \
                 patch.object(bridge, "check_channel") as check, patch.object(bridge, "upload_video") as upload:
                bridge.publish()
                check.assert_not_called()
                upload.assert_not_called()
            saved = json.loads(state.read_text())["youtube_entries"][f"{ROUTE}:{SRC}"]
            self.assertEqual(saved["verification_status"], "youtube_growth_unverified")
            self.assertFalse(saved["external_post_attempted"])

    def test_bridge_pass_receipt_requires_current_review_and_exact_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, plan, video = Path(tmp)/"state.json", Path(tmp)/"plan.json", Path(tmp)/"media.mp4"
            state.write_text("{}")
            plan.write_text(json.dumps([{"route": ROUTE, "id": SRC, "name": "video.mp4",
                                        "captions": {"facebook": CAPTION}}]))
            video.write_bytes(MEDIA)
            expected = bridge.ROUTES[ROUTE][2]
            env = {"GITHUB_RUN_ID": "123", "TOKEN_GONLE_DUSEN_JSON": "{}",
                   "YOUTUBE_PUBLISHING_ENABLED": "true", "YOUTUBE_INTENT_ARCHIVED": "true"}
            with patch.object(bridge, "STATE", state), patch.object(bridge, "PLAN", plan), \
                    patch.dict(os.environ, env, clear=True), \
                    patch.object(growth, "load_evidence", return_value=evidence()), \
                    patch.object(bridge, "check_channel", return_value={"status": "verified", "channel_id": expected}):
                bridge.prepare()
                entry = json.loads(state.read_text())["youtube_entries"][f"{ROUTE}:{SRC}"]
                self.assertEqual(entry["status"], "intent")
                self.assertTrue(growth.entry_authorized(entry))
                self.assertTrue(growth.media_verified(video, entry))
                video.write_bytes(b"changed bytes")
                self.assertFalse(growth.media_verified(video, entry))
                with patch.object(bridge.Credentials, "from_authorized_user_info"), patch.object(bridge, "build"), \
                     patch.object(bridge, "previous_upload", return_value=None), patch.object(bridge, "download", return_value=video), \
                     patch.object(bridge, "verify_source_video"), patch.object(bridge, "upload_video") as upload:
                    bridge.publish()
                    upload.assert_not_called()
                saved = json.loads(state.read_text())["youtube_entries"][f"{ROUTE}:{SRC}"]
                self.assertEqual(saved["verification_status"], "youtube_growth_media_mismatch")
                self.assertFalse(saved["external_post_attempted"])


if __name__ == "__main__":
    unittest.main()
