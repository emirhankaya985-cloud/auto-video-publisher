"""No network or production tokens: exercise actual link-runtime safety logic."""
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo


def load_runtime():
    cloud = types.ModuleType("cloud_omnichannel_publisher")
    cloud.GRAPH_API_VERSION = "v24.0"
    cloud.MetaAPIError = type("MetaAPIError", (RuntimeError,), {})
    cloud._sanitize_meta_text = str
    for name in ("create_instagram_cover_video", "upload_facebook_reel", "upload_instagram_reel"):
        setattr(cloud, name, Mock(side_effect=AssertionError("No live upload in tests")))
    scheduled = types.ModuleType("scheduled_multi_publisher")
    for name in ("TARLADAKI_HOURS", "PENGUEN_HOURS", "GONLE_HOURS"):
        setattr(scheduled, name, (9, 12, 15, 18, 21))
    scheduled.FILM_HOURS = (10, 12, 14, 16, 18)
    scheduled.daily_laugh_hours_for_date = lambda day: (9, 12, 15, 18, 21)
    scheduled.platform_content_from_txt = Mock(return_value=(None, None, "FB from TXT", "IG from TXT", True))
    auth = types.ModuleType("meta_auth_loader")
    auth.load_meta_auth = Mock(return_value={"pages": []})
    compat = types.ModuleType("instagram_media_compat")
    compat.prepare_instagram_upload = Mock()
    compat.probe = Mock(return_value={"streams": [{"codec_type": "video"}], "format": {"duration": "12.0"}})
    ordered = types.ModuleType("ordered_channels")
    ordered.parse_order = Mock(return_value=(1, 2, 2, "title"))
    def fake_toonzone_metadata(stem):
        match = re.fullmatch(r"S(\d+)E(\d+)_(.+)_Part_?(\d+)", stem)
        if not match or int(match[4]) not in (1, 2, 3, 4):
            raise ValueError("invalid ToonZone filename")
        return {"season": int(match[1]), "episode": int(match[2]),
                "part": int(match[4]),
                "title": match[3].replace("_", " ") + f" — Part {match[4]}",
                "description": "Unused fallback"}
    ordered.toonzone_metadata = Mock(side_effect=fake_toonzone_metadata)
    safety = types.ModuleType("publication_safety")
    safety.route_paused = Mock(return_value=False)
    stubs = {"requests": types.ModuleType("requests"), "gdown": types.ModuleType("gdown"),
             "cloud_omnichannel_publisher": cloud, "scheduled_multi_publisher": scheduled,
             "meta_auth_loader": auth, "instagram_media_compat": compat,
             "ordered_channels": ordered, "publication_safety": safety}
    spec = importlib.util.spec_from_file_location("tested_public_link_runtime", Path(__file__).with_name("public_link_runtime.py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    # Offline tests deliberately create mock HTTP 400 and HELD errors; avoid
    # printing those fake incidents in the real publishing workflow logs.
    # unittest assertions/errors still go to stderr and remain visible.
    module.print = Mock()
    return module


runtime = load_runtime()
# Mocked safety regressions intentionally generate synthetic errors. Never
# write those to production-run error artifacts or send false phone alarms.
runtime.record_error = Mock()


class LinkRuntimeSafety(unittest.TestCase):
    def setUp(self):
        # Old publisher simulations use placeholder MP4s and deliberately
        # sparse intent rows. Source integrity is exercised with real bytes
        # in test_operational_enhancements.py; do not dilute its prod gate.
        integrity = patch("operational_enhancements.bind_source_integrity", return_value=True)
        integrity.start()
        self.addCleanup(integrity.stop)

    def test_toonzone_archived_id_gap_blocks_only_its_platform(self):
        slot = "S01E04 Part1"
        receipts = {
            (slot, "facebook"): {"reason": None},
            (slot, "instagram"): {
                "reason": "archived_id_not_in_live_history"},
        }
        self.assertEqual(
            runtime.toonzone_archived_id_blockers(
                slot, ["facebook", "instagram"], receipts),
            ["instagram"],
        )

    def test_unordered_ig_quarantine_requires_exact_prepublish_source_proof(self):
        row = {"route": "tarladaki", "platform": "instagram", "file": "192.mp4",
               "caption_hash": "hash", "status": "uncertain",
               "failure": {"stage": "Instagram ikili video aktarımı", "http_status": 400}}
        item = {"name": "192.mp4"}
        self.assertTrue(runtime.quarantine_unordered_ig_source("tarladaki", "instagram", item, row, "hash"))
        for changed in (dict(row, caption_hash="other"), dict(row, file="193.mp4"),
                        dict(row, container_publish_attempted=True),
                        dict(row, failure={"stage": "Instagram yayınlama", "http_status": 400})):
            self.assertFalse(runtime.quarantine_unordered_ig_source("tarladaki", "instagram", item, changed, "hash"))
        self.assertFalse(runtime.quarantine_unordered_ig_source("film", "instagram", item, row, "hash"))

    def test_humor_planner_quarantines_old_ig_source_and_plans_next_unique_clip(self):
        from contextlib import ExitStack
        for route, page in (("tarladaki", "Tarladaki Fasulye"), ("penguen", "Beyinsiz Penguen")):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                old = {"route": route, "platform": "instagram", "file": "192.mp4",
                       "caption_hash": runtime.caption_key("old caption"), "publish_caption": "old caption",
                       "status": "uncertain", "hold_alerted_at": datetime.now(ZoneInfo("Europe/Istanbul")).isoformat(),
                       "failure": {"stage": "Instagram ikili video aktarımı", "http_status": 400, "container_status": "IN_PROGRESS"}}
                state = {"schema": 1, "entries": {f"{route}:instagram:old": dict(old)}, "episode_days": {}}
                source = {"192.mp4": {"id": "old", "name": "192.mp4"},
                          "194.mp4": {"id": "new", "name": "194.mp4"}}
                pages = [{"page_name": n, "instagram_id": "ig"} for n in ("Tarladaki Fasulye", "Beyinsiz Penguen")]
                replacements = {"ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                                "ROUTES": {route: ("humor", page), "penguen" if route == "tarladaki" else "tarladaki": ("humor", "Beyinsiz Penguen" if route == "tarladaki" else "Tarladaki Fasulye")},
                                "FOLDERS": {"humor": "folder"}}
                for key, val in replacements.items(): stack.enter_context(patch.object(runtime, key, val))
                stack.enter_context(patch.dict(os.environ, {"GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
                stack.enter_context(patch.object(runtime, "restore", return_value=state))
                stack.enter_context(patch.object(runtime, "apply_verified_migration"))
                stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": pages}))
                stack.enter_context(patch.object(runtime, "inventory", return_value=source))
                stack.enter_context(patch.object(runtime, "graph_rows", return_value=[]))
                stack.enter_context(patch.object(runtime, "target_count", return_value=5))
                stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
                def captions(_route, item, _files, _tmp):
                    body = "old caption" if item["id"] == "old" else "new unique caption"
                    return {"facebook": body, "instagram": body}, "matching-txt"
                stack.enter_context(patch.object(runtime, "copies", side_effect=captions))
                runtime.plan()
                plans = json.loads((root / "plan.json").read_text())
                self.assertEqual([p["id"] for p in plans], ["new"])
                self.assertEqual(set(plans[0]["platforms"]), {"facebook", "instagram"})
                self.assertEqual(state["entries"][f"{route}:instagram:old"], old)
                self.assertNotIn(f"{route}:facebook:old", state["entries"])

    def test_humor_planner_skips_only_facebook_code6000_video(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            route, page = "tarladaki", "Tarladaki Fasulye"
            old = {"route": route, "platform": "facebook", "file": "192.mp4",
                   "source_id": "old", "caption_hash": runtime.caption_key("old caption"),
                   "publish_caption": "old caption", "status": "held", "video_quarantined": True,
                   "failure": {"stage": "Facebook video_reels binary upload", "http_status": 400,
                               "graph_code": 6000, "recovery_action": "skip_this_video"}}
            state = {"schema": 1, "entries": {f"{route}:facebook:old": dict(old)}, "episode_days": {}}
            sources = {"192.mp4": {"id": "old", "name": "192.mp4"},
                       "194.mp4": {"id": "new", "name": "194.mp4"}}
            replacements = {"ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                            "ROUTES": {route: ("humor", page), "penguen": ("humor", "Beyinsiz Penguen")},
                            "FOLDERS": {"humor": "folder"}}
            for key, value in replacements.items():
                stack.enter_context(patch.object(runtime, key, value))
            stack.enter_context(patch.dict(os.environ, {"PUBLISH_ACCOUNT_SCOPE": route,
                "GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
            stack.enter_context(patch.object(runtime, "restore", return_value=state))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "owned_humor_source", return_value=True))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": [
                {"page_name": "Tarladaki Fasulye", "instagram_id": "ig"},
                {"page_name": "Beyinsiz Penguen", "instagram_id": "other-ig"}]}))
            stack.enter_context(patch.object(runtime, "inventory", return_value=sources))
            stack.enter_context(patch.object(runtime, "graph_rows", return_value=[]))
            stack.enter_context(patch.object(runtime, "target_count", return_value=5))
            stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
            def copies(_route, item, _files, _tmp):
                body = "old caption" if item["id"] == "old" else "new unique caption"
                return {"facebook": body, "instagram": body}, "matching-txt"
            stack.enter_context(patch.object(runtime, "copies", side_effect=copies))

            runtime.plan()

            plans = json.loads((root / "plan.json").read_text())
            self.assertEqual([item["id"] for item in plans], ["new"],
                             (root / "summary.md").read_text())
            self.assertEqual(set(plans[0]["platforms"]), {"facebook", "instagram"})
            held = state["entries"][f"{route}:facebook:old"]
            self.assertEqual(held["status"], "held")
            self.assertTrue(held["video_quarantined"])
            self.assertEqual(held["failure"], old["failure"])

    def test_penguen_silent_preupload_failure_is_skipped_for_next_safe_clip(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            day = datetime.now(ZoneInfo("Europe/Istanbul")).date().isoformat()
            state = {"schema": 1, "entries": {}, "episode_days": {}}
            for platform in ("facebook", "instagram"):
                state["entries"][f"penguen:{platform}:silent"] = {
                    "route": "penguen", "platform": platform, "file": "342.mp4",
                    "status": "ready", "run_id": "123", "day": day,
                    "failure": {"reason": "source_or_cover_preparation_failed",
                                "media_diagnostic": "silent_audio_samples",
                                "safe_to_repost": True},
                }
            original = json.loads(json.dumps(state["entries"]))
            files = {"342.mp4": {"id": "silent", "name": "342.mp4"},
                     "343.mp4": {"id": "clean", "name": "343.mp4"}}
            replacements = {
                "ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                "ROUTES": {"penguen": ("humor", "Beyinsiz Penguen"),
                           "tarladaki": ("humor", "Tarladaki Fasulye")},
                "FOLDERS": {"humor": "folder"},
            }
            for key, value in replacements.items():
                stack.enter_context(patch.object(runtime, key, value))
            stack.enter_context(patch.dict(os.environ, {
                "PUBLISH_ACCOUNT_SCOPE": "penguen", "GITHUB_RUN_ID": "456",
                "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
            stack.enter_context(patch.object(runtime, "restore", return_value=state))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "owned_humor_source", return_value=True))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": [
                {"page_name": "Beyinsiz Penguen", "instagram_id": "ig"},
                {"page_name": "Tarladaki Fasulye", "instagram_id": "other"}]}))
            stack.enter_context(patch.object(runtime, "inventory", return_value=files))
            stack.enter_context(patch.object(runtime, "graph_rows", return_value=[]))
            stack.enter_context(patch.object(runtime, "target_count", return_value=5))
            stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
            stack.enter_context(patch.object(runtime, "copies", side_effect=lambda _r, item, _f, _t:
                ({"facebook": f"caption {item['id']}",
                  "instagram": f"caption {item['id']}"}, "matching-txt")))

            runtime.plan()

            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual([item["id"] for item in planned], ["clean"],
                             (root / "summary.md").read_text())
            self.assertEqual(set(planned[0]["platforms"]), {"facebook", "instagram"})
            for key, row in original.items():
                self.assertEqual(state["entries"][key], row)

    def test_local_visual_hold_with_ambiguous_caption_does_not_starve_fresh_humor(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            state = {"schema": 1, "episode_days": {}, "entries": {}}
            for p in ("facebook", "instagram"):
                state["entries"][f"penguen:{p}:old"] = {
                    "route": "penguen", "platform": p, "file": "404.mp4",
                    "caption_hash": runtime.caption_key("reused"), "status": "held",
                    "failure": {"reason": "visual_duplicate_review", "external_post_attempted": False,
                                "safe_to_repost": False, "conflicting_platforms": ["facebook", "instagram"]}}
            old_entries = json.loads(json.dumps(state["entries"]))
            files = {n: {"id": i, "name": n} for n, i in (("404.mp4", "old"), ("405.mp4", "new"))}
            replacements = {"ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                            "ROUTES": {"penguen": ("humor", "Beyinsiz Penguen"),
                                       "tarladaki": ("humor", "Tarladaki Fasulye")},
                            "FOLDERS": {"humor": "folder"}}
            for k, v in replacements.items(): stack.enter_context(patch.object(runtime, k, v))
            stack.enter_context(patch.dict(os.environ, {"PUBLISH_ACCOUNT_SCOPE": "penguen",
                "GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
            stack.enter_context(patch.object(runtime, "owned_humor_source", return_value=True))
            stack.enter_context(patch.object(runtime, "restore", return_value=state))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": [
                {"page_name": "Beyinsiz Penguen", "instagram_id": "ig"},
                {"page_name": "Tarladaki Fasulye", "instagram_id": "other"}]}))
            stack.enter_context(patch.object(runtime, "inventory", return_value=files))
            history = [{"id": str(i), "description": "reused", "caption": "reused",
                        "created_time": "2026-01-01T12:00:00Z"} for i in (101, 102)]
            stack.enter_context(patch.object(runtime, "graph_rows", side_effect=lambda page, p:
                history if page["page_name"] == "Beyinsiz Penguen" else []))
            stack.enter_context(patch.object(runtime, "target_count", return_value=5))
            stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
            stack.enter_context(patch.object(runtime, "copies", side_effect=lambda r, item, f, t:
                ({"facebook": "reused" if item["id"] == "old" else "fresh",
                  "instagram": "reused" if item["id"] == "old" else "fresh"}, "matching-txt")))
            runtime.plan()
            self.assertEqual([p["id"] for p in json.loads((root / "plan.json").read_text())], ["new"])
            for key, row in old_entries.items():
                self.assertEqual(state["entries"][key], row)

    def test_ambiguous_uncertain_ig_holds_only_ig_and_allows_fresh_facebook(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            state = {"schema": 1, "episode_days": {}, "entries": {}}
            state["entries"]["penguen:instagram:old"] = {
                "route": "penguen", "platform": "instagram", "file": "404.mp4",
                "caption_hash": runtime.caption_key("reused"), "status": "uncertain",
                "container_publish_attempted": True,
                "failure": {"reason": "api_post_uncertain", "safe_to_repost": False}}
            old_entries = json.loads(json.dumps(state["entries"]))
            files = {n: {"id": i, "name": n} for n, i in (("404.mp4", "old"), ("405.mp4", "new"))}
            replacements = {"ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                            "ROUTES": {"penguen": ("humor", "Beyinsiz Penguen"),
                                       "tarladaki": ("humor", "Tarladaki Fasulye")},
                            "FOLDERS": {"humor": "folder"}}
            for k, v in replacements.items(): stack.enter_context(patch.object(runtime, k, v))
            stack.enter_context(patch.dict(os.environ, {"PUBLISH_ACCOUNT_SCOPE": "penguen",
                "GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
            stack.enter_context(patch.object(runtime, "owned_humor_source", return_value=True))
            stack.enter_context(patch.object(runtime, "restore", return_value=state))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": [
                {"page_name": "Beyinsiz Penguen", "instagram_id": "ig"},
                {"page_name": "Tarladaki Fasulye", "instagram_id": "other"}]}))
            stack.enter_context(patch.object(runtime, "inventory", return_value=files))
            history = [{"id": str(i), "description": "reused", "caption": "reused",
                        "created_time": "2026-01-01T12:00:00Z"} for i in (101, 102)]
            stack.enter_context(patch.object(runtime, "graph_rows", side_effect=lambda page, p:
                history if page["page_name"] == "Beyinsiz Penguen" and p == "instagram" else []))
            stack.enter_context(patch.object(runtime, "target_count", return_value=5))
            stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
            stack.enter_context(patch.object(runtime, "copies", side_effect=lambda r, item, f, t:
                ({"facebook": "reused" if item["id"] == "old" else "fresh",
                  "instagram": "reused" if item["id"] == "old" else "fresh"}, "matching-txt")))
            runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual([p["id"] for p in planned], ["new"])
            self.assertEqual(planned[0]["platforms"], ["facebook"])
            self.assertNotIn("penguen:facebook:old", state["entries"])
            self.assertNotIn("penguen:instagram:new", state["entries"])
            for key, row in old_entries.items():
                self.assertEqual(state["entries"][key]["status"], row["status"])
                self.assertNotIn("post_id", state["entries"][key])

    def test_ambiguous_definite_ig_binary_rejection_allows_new_both_platforms(self):
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            state = {"schema": 1, "episode_days": {}, "entries": {}}
            state["entries"]["penguen:instagram:old"] = {
                "route": "penguen", "platform": "instagram", "file": "404.mp4",
                "caption_hash": runtime.caption_key("reused"), "status": "uncertain",
                "container_publish_attempted": False,
                "failure": {"reason": "invalid_media_or_graph_request", "stage": "Instagram ikili video aktarımı", "http_status": 400, "safe_to_repost": False}}
            old_entries = json.loads(json.dumps(state["entries"]))
            files = {n: {"id": i, "name": n} for n, i in (("404.mp4", "old"), ("405.mp4", "new"))}
            replacements = {"ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                            "ROUTES": {"penguen": ("humor", "Beyinsiz Penguen"),
                                       "tarladaki": ("humor", "Tarladaki Fasulye")},
                            "FOLDERS": {"humor": "folder"}}
            for k, v in replacements.items(): stack.enter_context(patch.object(runtime, k, v))
            stack.enter_context(patch.dict(os.environ, {"PUBLISH_ACCOUNT_SCOPE": "penguen",
                "GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}))
            stack.enter_context(patch.object(runtime, "owned_humor_source", return_value=True))
            stack.enter_context(patch.object(runtime, "restore", return_value=state))
            stack.enter_context(patch.object(runtime, "apply_verified_migration"))
            stack.enter_context(patch.object(runtime, "load_meta_auth", return_value={"pages": [
                {"page_name": "Beyinsiz Penguen", "instagram_id": "ig"},
                {"page_name": "Tarladaki Fasulye", "instagram_id": "other"}]}))
            stack.enter_context(patch.object(runtime, "inventory", return_value=files))
            history = [{"id": str(i), "description": "reused", "caption": "reused",
                        "created_time": "2026-01-01T12:00:00Z"} for i in (101, 102)]
            stack.enter_context(patch.object(runtime, "graph_rows", side_effect=lambda page, p:
                history if page["page_name"] == "Beyinsiz Penguen" and p == "instagram" else []))
            stack.enter_context(patch.object(runtime, "target_count", return_value=5))
            stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
            stack.enter_context(patch.object(runtime, "copies", side_effect=lambda r, item, f, t:
                ({"facebook": "reused" if item["id"] == "old" else "fresh",
                  "instagram": "reused" if item["id"] == "old" else "fresh"}, "matching-txt")))
            runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual([p["id"] for p in planned], ["new"])
            self.assertEqual(set(planned[0]["platforms"]), {"facebook", "instagram"})
            self.assertNotIn("penguen:facebook:old", state["entries"])
            for key, row in old_entries.items():
                self.assertEqual(state["entries"][key]["status"], row["status"])
                self.assertNotIn("post_id", state["entries"][key])

    def test_film_second_batch_holds_same_caption_from_different_drive_ids(self):
        # Production evidence: Bickin_Part_1.mp4 and Bickin_Part_1 (1).mp4
        # received separate Facebook IDs despite the same caption hash.
        # This test uses no credentials, network or production POST.
        from contextlib import ExitStack
        today = datetime.now(runtime.TR).date().isoformat()
        source = {
            "Bickin_Part_1 (1).mp4": {"id": "alias-one", "name": "Bickin_Part_1 (1).mp4"},
            "Bickin_Part_1.mp4": {"id": "alias-two", "name": "Bickin_Part_1.mp4"},
        }
        for same_caption in (True, False):
            with self.subTest(same_caption=same_caption), tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                state = {"schema": 1, "entries": {}, "episode_days": {}}
                replacements = {
                    "ROOT": root, "STATE": root / "state.json", "PLAN": root / "plan.json",
                    "FOLDERS": {"film": "folder"},
                    "ROUTES": {"film_second": ("film", "Filmmagrasi")},
                }
                for key, value in replacements.items():
                    stack.enter_context(patch.object(runtime, key, value))
                stack.enter_context(patch.dict(os.environ, {
                    "GITHUB_RUN_ID": "offline-test",
                    "LEGACY_FILM_SECOND_ENABLED": "true",
                    "CATCHUP_BATCH_DATE": today,
                    "GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                }))
                stack.enter_context(patch.object(runtime, "restore", return_value=state))
                stack.enter_context(patch.object(runtime, "apply_verified_migration"))
                stack.enter_context(patch.object(runtime, "quarantine_weak_caption_aliases"))
                stack.enter_context(patch.object(runtime, "load_meta_auth",
                                                 return_value={"pages": [{"page_name": "Filmmagrasi"}]}))
                stack.enter_context(patch.object(runtime, "inventory", return_value=source))
                stack.enter_context(patch.object(runtime, "graph_rows", return_value=[]))
                stack.enter_context(patch.object(runtime, "route_enabled", return_value=True))
                stack.enter_context(patch.object(runtime, "target_count", return_value=5))
                stack.enter_context(patch.object(runtime, "seed_done", return_value=False))
                stack.enter_context(patch.object(runtime, "verified_film_duplicate", return_value=None))
                stack.enter_context(patch.object(runtime, "prepare_caption", side_effect=lambda c, *args: c))
                def captions(_route, item, _files, _tmp):
                    body = "Same verified caption" if same_caption else "Unique " + item["id"]
                    return {"facebook": body, "instagram": body}, "matching-txt"
                stack.enter_context(patch.object(runtime, "copies", side_effect=captions))
                runtime.plan()
                plans = json.loads((root / "plan.json").read_text())
                expected = ["alias-one"] if same_caption else ["alias-one", "alias-two"]
                self.assertEqual([p["id"] for p in plans], expected)
                self.assertEqual(
                    set(state["entries"]),
                    {f"film_second:facebook:{file_id}" for file_id in expected},
                )
                self.assertTrue(all(e["status"] == "intent" for e in state["entries"].values()))
                if same_caption:
                    self.assertIn("identical caption already reserved",
                                  (root / "summary.md").read_text())

    def test_nov2_catchup_prioritizes_film_and_toonzone_without_other_day_reordering(self):
        with patch.dict(os.environ, {"CATCHUP_BATCH_DATE": "2026-11-02"}):
            today = [key for key, _ in runtime.prioritized_route_items("2026-11-02")]
            tomorrow = [key for key, _ in runtime.prioritized_route_items("2026-11-03")]
        self.assertEqual(today[:2], ["film", "toonzone"])
        self.assertNotIn("film_second", today)
        self.assertCountEqual(today, list(runtime.ROUTES))
        self.assertEqual(tomorrow, list(runtime.ROUTES))

    def test_owner_full_day_keeps_normal_targets_without_legacy_film_bonus(self):
        now = datetime(2026, 11, 1, 9, 0, tzinfo=ZoneInfo("Europe/Istanbul"))
        with patch.dict(os.environ, {"COMPLETE_DAY_DATE": "2026-11-01"}):
            expected = {"tarladaki": 5, "penguen": 5, "gonle": 5,
                        "daily_laugh": 5, "film": 5, "film_second": 5, "toonzone": 4}
            self.assertEqual({r: runtime.target_count(r, now) for r in expected}, expected)

    def test_humor_uncertain_ig_does_not_block_independent_facebook_or_clear_intent(self):
        for route in ("tarladaki", "penguen"):
            row = {"status": "uncertain", "failure": {"container_status": "IN_PROGRESS"}}
            original = json.dumps(row, sort_keys=True)
            self.assertTrue(runtime.facebook_can_continue_past_ig_rejection(route, "instagram", row))
            self.assertFalse(runtime.facebook_can_continue_past_ig_rejection(route, "facebook", row))
            self.assertEqual(json.dumps(row, sort_keys=True), original)

    def test_toonzone_rollover_requires_complete_exact_four_part_episode_on_both_platforms(self):
        def parse(stem, _parser):
            m = re.fullmatch(r"S(\d+)E(\d+)_(.+)_Part(\d+)", stem)
            return (int(m[1]), int(m[2]), int(m[4]), m[3]) if m else None
        videos = [{"id": str(p), "name": f"S01E08_Title_Part{p}.mp4"} for p in range(1, 5)]
        state = {"entries": {}}
        for v in videos:
            for platform in ("facebook", "instagram"):
                state["entries"][f"toonzone:{platform}:{v['id']}"] = {
                    "route": "toonzone", "file": v["name"], "status": "done", "post_id": v["id"] + "00"}
        with patch.object(runtime, "parse_order", side_effect=parse):
            self.assertTrue(runtime.toonzone_episode_confirmed(state, videos, [1, 8]))
            self.assertFalse(runtime.toonzone_episode_confirmed(state, videos[:-1], [1, 8]))
            row = state["entries"]["toonzone:instagram:4"]
            row["status"] = "uncertain"
            self.assertFalse(runtime.toonzone_episode_confirmed(state, videos, [1, 8]))
            row["status"] = "done"
            row["post_id"] = ""
            self.assertFalse(runtime.toonzone_episode_confirmed(state, videos, [1, 8]))
            row["post_id"] = "400"
            state["entries"]["old_alias"] = {"route": "toonzone", "file": videos[0]["name"], "status": "intent"}
            self.assertFalse(runtime.toonzone_episode_confirmed(state, videos, [1, 8]))

    def test_unresolved_publish_hold_alerts_once_each_istanbul_day(self):
        tr = ZoneInfo("Europe/Istanbul")
        utc = ZoneInfo("UTC")
        now = datetime(2026, 10, 26, 9, 7, tzinfo=tr)
        self.assertTrue(runtime.previous_intent_alert_due({}, now))
        self.assertTrue(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "2026-10-25T22:30:00+03:00"}, now))
        self.assertFalse(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "2026-10-26T00:10:00+03:00"}, now))
        self.assertFalse(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "2026-10-25T22:10:00+00:00"}, now))
        self.assertTrue(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "invalid-timestamp"}, now))
        self.assertTrue(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "2026-10-25T22:30:00"}, now))
        self.assertFalse(runtime.previous_intent_alert_due(
            {"hold_alerted_at": "2026-10-27T09:10:00+03:00"}, now))

    def test_exact_video_instagram_mention_does_not_modify_facebook_caption(self):
        from instagram_tagging import _parse_rules
        rules = _parse_rules({"schema": 1, "rules": [
            {"route": "film", "stem": "ronaldo_goal_01",
             "usernames": ["cristiano"], "hashtags": ["CR7"]}
        ]})
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.txt"
            source.write_text("Ronaldo goal analysis", encoding="utf-8")
            with patch.object(runtime, "download", return_value=source), \
                    patch.dict(runtime.enhance_instagram_caption.__globals__, {"load_rules": lambda: rules}):
                captions, origin = runtime.copies(
                    "film", {"name": "ronaldo_goal_01.mp4"},
                    {"ronaldo_goal_01.txt": {"id": "test"}}, Path(tmp),
                )
            self.assertEqual(origin, "matching-txt")
            self.assertEqual(captions["facebook"], "FB from TXT")
            self.assertIn("@cristiano", captions["instagram"])
            self.assertIn("#CR7", captions["instagram"])
            self.assertNotIn("@cristiano", captions["facebook"])

    def test_matching_txt_scraped_comment_ui_is_removed_without_inventing_copy(self):
        # Observed in scheduled 41302732095: Gönle Düşen 144.mp4
        # TXT carried copied \"View all 245 comments\" UI boilerplate.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "144.txt"
            source.write_text("Video description\nView all 245 comments\nOther text", encoding="utf-8")
            with patch.object(runtime, "download", return_value=source):
                runtime.copies("gonle", {"name": "144.mp4"},
                               {"144.txt": {"id": "test"}}, Path(tmp))
                self.assertEqual(runtime.platform_content_from_txt.call_args.args[0],
                                 "Video description\n\nOther text")
            source.write_text("View all 245 comments", encoding="utf-8")
            with patch.object(runtime, "download", return_value=source):
                with self.assertRaisesRegex(RuntimeError, "arayüz metni"):
                    runtime.copies("gonle", {"name": "144.mp4"},
                                   {"144.txt": {"id": "test"}}, Path(tmp))
            source.write_text("Video description\nOther text", encoding="utf-8")
            with patch.object(runtime, "download", return_value=source):
                captions, origin = runtime.copies("gonle", {"name": "144.mp4"},
                                                   {"144.txt": {"id": "test"}}, Path(tmp))
            self.assertEqual(origin, "matching-txt")
            self.assertEqual(captions["facebook"], "FB from TXT")

    def legacy_container_fixture(self):
        route, source = "toonzone", "1rdn35OLH8Sh4IAxSMTkErVxHLb2MX9Ic"
        proof = list(runtime._LEGACY_IG_CONTAINERS[(route, source)])
        caption = "exact prior intent text"
        proof[3] = runtime.caption_key(caption)
        item = {"route": route, "id": source, "name": proof[0], "page": "ToonZone",
                "platforms": ["instagram"], "captions": {"instagram": caption}}
        entry = {"route": route, "platform": "instagram", "file": proof[0],
                 "run_id": proof[1], "status": "ready", "caption_hash": proof[3],
                 "publish_caption": caption,
                 "failure": {"stage": "Instagram ikili video aktarımı", "http_status": 400}}
        page = {"page_id": proof[4], "instagram_id": proof[5], "page_token": "test"}
        return item, entry, page, tuple(proof)

    def test_legacy_container_requires_exact_source_text_run_and_account(self):
        item, entry, page, proof = self.legacy_container_fixture()
        with patch.dict(runtime._LEGACY_IG_CONTAINERS, {(item["route"], item["id"]): proof}):
            import copy
            for field, value in (("run_id", "other"), ("file", "other.mp4"),
                                 ("publish_caption", "changed"), ("caption_hash", "wrong"),
                                 ("container_publish_attempted", True)):
                e = copy.deepcopy(entry); e[field] = value
                self.assertIsNone(runtime.bind_legacy_ig_container("toonzone", "instagram", item, e, page))
                self.assertEqual(e["status"], "uncertain")
                self.assertEqual(e["failure"]["container_status"], "UNVERIFIED")
            self.assertIsNone(runtime.bind_legacy_ig_container("toonzone", "instagram", item,
                              copy.deepcopy(entry), dict(page, instagram_id="wrong")))
            self.assertEqual(runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page), proof[2])

    def test_planner_archives_exact_existing_container_without_reupload_plan(self):
        route, source = "film", "1Zn8kYmexuUe3z1EKLtCrKFCwj4qVnIa2"
        proof=list(runtime._LEGACY_IG_CONTAINERS[(route, source)])
        caption="test original caption"; proof[3]=runtime.caption_key(caption)
        entry={"route": route, "platform": "instagram", "file": proof[0], "run_id": proof[1],
               "status": "uncertain", "prepublish_retry_count": 2, "caption_hash": proof[3],
               "publish_caption": caption, "failure": {"stage": "Instagram ikili video aktarımı", "http_status": 400}}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY":str(root/"summary"), "GITHUB_RUN_ID":"500"}), \
                 patch.dict(runtime._LEGACY_IG_CONTAINERS, {(route,source):tuple(proof)}), \
                 patch.object(runtime,"ROOT",root), patch.object(runtime,"STATE",root/"state.json"), \
                 patch.object(runtime,"PLAN",root/"plan.json"), \
                 patch.object(runtime,"FOLDERS",{"film":"folder"}), \
                 patch.object(runtime,"ROUTES",{"film":("film","Film Mağarası")}), \
                 patch.object(runtime,"restore",return_value={"schema":1,"episode_days":{},"entries":{f"film:instagram:{source}":entry}}), \
                 patch.object(runtime,"apply_verified_migration"), \
                 patch.object(runtime,"load_meta_auth",return_value={"pages":[{"page_name":"Film Mağarası","page_id":proof[4],"instagram_id":proof[5]}]}), \
                 patch.object(runtime,"inventory",return_value={proof[0]:{"name":proof[0],"id":source}}), \
                 patch.object(runtime,"graph_rows",return_value=[]), \
                 patch.object(runtime,"target_count",return_value=1), \
                 patch.object(runtime,"seed_done",side_effect=lambda r,p,n:p=="facebook"), \
                 patch.object(runtime,"copies",return_value=({"facebook":"FB", "instagram":caption},"matching-txt")):
                runtime.plan()
            plans=json.loads((root/"plan.json").read_text())
            ledger=json.loads((root/"state.json").read_text())
            self.assertEqual(len(plans),1)
            self.assertEqual(plans[0]["platforms"],["instagram"])
            self.assertEqual(plans[0]["resume_container_id"],proof[2])
            saved=ledger["entries"][f"film:instagram:{source}"]
            self.assertEqual(saved["container_resume"]["origin_run_id"],proof[1])
            self.assertEqual(saved["run_id"],"500")
            self.assertNotIn("resume_no_publish_confirmed",saved)

    def test_archived_resume_intent_cannot_rearm_ambiguous_publish(self):
        item, entry, page, proof = self.legacy_container_fixture()
        with patch.dict(runtime._LEGACY_IG_CONTAINERS, {(item["route"], item["id"]): proof}):
            runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page)
            entry.update(run_id="new", status="intent")
            self.assertIsNone(runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page))
            entry["resume_no_publish_confirmed"] = True
            self.assertEqual(runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page), proof[2])

    def test_existing_container_publish_records_write_marker_and_never_downloads(self):
        item, entry, page, proof = self.legacy_container_fixture()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_RUN_ID": "new"}), \
             patch.dict(runtime._LEGACY_IG_CONTAINERS, {(item["route"], item["id"]): proof}), \
             patch.object(runtime, "STATE", Path(tmp)/"state.json"), \
             patch.object(runtime, "download") as download:
            runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page)
            entry.update(status="intent", run_id="new")
            item["resume_container_id"] = proof[2]
            key = f"toonzone:instagram:{item['id']}"
            state = {"entries": {key: entry}}
            def resume(p, cid, before):
                before()
                saved = json.loads(runtime.STATE.read_text())["entries"][key]
                self.assertTrue(saved["container_publish_attempted"])
                self.assertEqual(saved["status"], "uncertain")
                return "confirmed-media"
            with patch("cloud_omnichannel_publisher.resume_instagram_container", side_effect=resume):
                self.assertTrue(runtime.publish_existing_ig_intent(item, page, state))
            download.assert_not_called()
            self.assertEqual(state["entries"][key]["post_id"], "confirmed-media")

    def test_existing_container_not_finished_persists_proven_no_publish(self):
        item, entry, page, proof = self.legacy_container_fixture()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"GITHUB_RUN_ID": "new"}), \
             patch.dict(runtime._LEGACY_IG_CONTAINERS, {(item["route"], item["id"]): proof}), \
             patch.object(runtime, "STATE", Path(tmp)/"state.json"), \
             patch.object(runtime, "record_error"), \
             patch("cloud_omnichannel_publisher.resume_instagram_container", return_value=None):
            runtime.bind_legacy_ig_container("toonzone", "instagram", item, entry, page)
            entry.update(status="intent", run_id="new")
            item["resume_container_id"] = proof[2]
            state = {"entries": {f"toonzone:instagram:{item['id']}": entry}}
            self.assertFalse(runtime.publish_existing_ig_intent(item, page, state))
            self.assertTrue(entry["resume_no_publish_confirmed"])
            self.assertNotIn("container_publish_attempted", entry)

    def test_drive_download_retries_transient_url_error_and_removes_partial(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "video.mp4"
            tries = []

            def fake_drive(**kwargs):
                tries.append(kwargs["use_cookies"])
                if len(tries) == 1:
                    dest.write_bytes(b"incomplete")
                    raise RuntimeError("FileURLRetrievalError https://secret.private/link")
                self.assertFalse(dest.exists())
                dest.write_bytes(b"good mp4 data")
                return str(dest)

            with patch.object(runtime.gdown, "download", create=True, side_effect=fake_drive), \
                    patch.object(runtime.time, "sleep") as sleeping:
                self.assertEqual(runtime.download("id", dest), dest)
            self.assertEqual(dest.read_bytes(), b"good mp4 data")
            self.assertEqual(tries, [True, False])
            sleeping.assert_called_once_with(2)

    def test_drive_download_does_not_accept_partial_or_empty_files(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "video.mp4"
            def always_partial(**kwargs):
                dest.write_bytes(b"partial")
                raise ValueError("sensitive Drive URL not for logs")
            with patch.object(runtime.gdown, "download", create=True, side_effect=always_partial), \
                    patch.object(runtime.time, "sleep") as sleeping:
                with self.assertRaisesRegex(RuntimeError, "3 denemede") as caught:
                    runtime.download("id", dest)
            self.assertFalse(dest.exists())
            self.assertNotIn("sensitive Drive URL", str(caught.exception))
            self.assertEqual(sleeping.call_count, 2)

    def test_drive_download_retries_missing_output_even_if_provider_returns_path(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "video.mp4"
            with patch.object(runtime.gdown, "download", create=True, return_value=str(dest)) as fetch, \
                    patch.object(runtime.time, "sleep"):
                with self.assertRaises(RuntimeError):
                    runtime.download("id", dest)
            self.assertEqual(fetch.call_count, 3)

    def test_drive_fallback_after_gdown_url_retrieval_failures_is_validated(self):
        with tempfile.TemporaryDirectory() as root:
            dest = Path(root) / "source.mp4"
            data = b"\x00\x00\x00\x18ftypisom1234"
            reply = Mock(
                status_code=200,
                url="https://drive.usercontent.google.com/download?id=approved",
                headers={"Content-Type": "application/octet-stream",
                         "Content-Length": str(len(data))},
            )
            reply.iter_content = Mock(return_value=[data[:6], data[6:]])
            with (
                patch.object(runtime.gdown, "download", create=True,
                             side_effect=type("FileURLRetrievalError", (RuntimeError,), {})("provider-private-url")) as gdown_call,
                patch.object(runtime.requests, "get", create=True, return_value=reply) as direct,
                patch.object(runtime.time, "sleep"),
            ):
                self.assertEqual(runtime.download("1BPDfOdUNl5c0yuaMAYkwLO2_Qu5lfKEc", dest), dest)
            self.assertEqual(dest.read_bytes(), data)
            self.assertEqual(gdown_call.call_count, 3)
            self.assertEqual(direct.call_count, 1)
            self.assertEqual(direct.call_args.kwargs["params"]["confirm"], "t")
            self.assertFalse((Path(root) / "source.mp4.partial").exists())

    def test_drive_fallback_never_treats_html_or_truncated_bytes_as_video(self):
        bad = [
            ("text/html", b"<html>Google Drive confirmation</html>", None),
            ("application/octet-stream", b"\x00\x00\x00\x18ftypisom1234", 100),
        ]
        for mime, content, declared in bad:
            with self.subTest(mime=mime, declared=declared), tempfile.TemporaryDirectory() as root:
                dest = Path(root) / "source.mp4"
                reply = Mock(
                    status_code=200,
                    url="https://drive.usercontent.google.com/download?id=approved",
                    headers={"Content-Type": mime,
                             "Content-Length": str(declared if declared else len(content))},
                )
                reply.iter_content = Mock(return_value=[content])
                with (
                    patch.object(runtime.gdown, "download", create=True,
                                 side_effect=type("FileURLRetrievalError", (RuntimeError,), {})("private-url")),
                    patch.object(runtime.requests, "get", create=True, return_value=reply),
                    patch.object(runtime.time, "sleep"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "direct_public_get_blocked"):
                        runtime.download("1BPDfOdUNl5c0yuaMAYkwLO2_Qu5lfKEc", dest)
                self.assertFalse(dest.exists())
                self.assertFalse((Path(root) / "source.mp4.partial").exists())

    def test_drive_fallback_rejects_untrusted_redirect_or_invalid_file_id(self):
        with tempfile.TemporaryDirectory() as root:
            dest = Path(root) / "source.mp4"
            reply = Mock(
                status_code=200,
                url="https://example.org/video.mp4",
                headers={"Content-Type": "video/mp4", "Content-Length": "16"},
            )
            reply.iter_content = Mock(return_value=[b"\x00\x00\x00\x18ftypisom1234"])
            with patch.object(runtime.requests, "get", create=True, return_value=reply) as get:
                self.assertIsNone(runtime.direct_public_drive(
                    "1BPDfOdUNl5c0yuaMAYkwLO2_Qu5lfKEc", dest))
                self.assertIsNone(runtime.direct_public_drive("not-an-id", dest))
            self.assertEqual(get.call_count, 1)
            self.assertFalse(dest.exists())

    def test_caption_dedupe_ignores_store_suffix_and_spacing(self):
        self.assertEqual(runtime.caption_key("A  video\nEtsy: https://www.etsy.com/shop/x"), runtime.caption_key("A video"))
        self.assertNotEqual(runtime.caption_key("Part 2"), runtime.caption_key("Part 3"))

    def test_toonzone_stale_drive_txt_cannot_override_correct_title_and_part(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = root / "caption.txt"
            text.write_text("Wrong episode title\\nSezon 1 Bölüm 9 Part 4/4", encoding="utf-8")
            item = {"name": "S01E04_Death_Punchies_Part1.mp4"}
            with patch.object(runtime, "download", return_value=text):
                result, origin = runtime.copies(
                    "toonzone", item,
                    {"S01E04_Death_Punchies_Part1.txt": {"id": "txt"}}, root)
            self.assertEqual(origin, "corrected-toonzone-txt")
            self.assertIn("Death Punchies", result["facebook"].splitlines()[0])
            self.assertIn("Sezon 1 • Bölüm 4 • Part 1/4", result["facebook"])
            self.assertNotIn("Wrong episode title", result["instagram"])
            self.assertNotIn("Bölüm 9", result["facebook"])
            self.assertNotIn("IG from TXT", result["instagram"])

    def test_toonzone_matching_drive_txt_remains_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "S01E05_Free_Cake_Part2.mp4"
            canonical = runtime.toonzone_txt_text(Path(name).stem)
            text = root / "caption.txt"
            text.write_text(canonical, encoding="utf-8")
            with patch.object(runtime, "download", return_value=text):
                captions, origin = runtime.copies(
                    "toonzone", {"name": name}, {Path(name).stem + ".txt": {"id": "txt"}}, root)
            self.assertEqual(origin, "validated-toonzone-txt")
            self.assertEqual(captions["facebook"], canonical)
            self.assertIn("Sezon 1 • Bölüm 5 • Part 2/4", captions["instagram"])

    def test_toonzone_txt_is_episode_and_part_specific_without_promo_or_comment_prompt(self):
        first = runtime.toonzone_txt_text("S01E10_Don_Part1")
        second_part = runtime.toonzone_txt_text("S01E10_Don_Part2")
        next_episode = runtime.toonzone_txt_text("S01E11_Rigbys_Body_Part1")
        self.assertIn("Sezon 1 • Bölüm 10 • Part 1/4", first)
        self.assertIn("Sezon 1 • Bölüm 10 • Part 2/4", second_part)
        self.assertIn("Sezon 1 • Bölüm 11 • Part 1/4", next_episode)
        self.assertNotEqual(first, second_part)
        self.assertNotEqual(first, next_episode)
        for copy in (first, second_part, next_episode):
            self.assertNotIn("etsy", copy.casefold())
            self.assertNotIn("yorum", copy.casefold())

    def test_toonzone_invalid_filename_fails_closed_even_with_txt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text = root / "caption.txt"
            text.write_text("Wrong title", encoding="utf-8")
            with patch.object(runtime, "download", return_value=text):
                with self.assertRaises(ValueError):
                    runtime.copies("toonzone", {"name": "episode.mp4"},
                                   {"episode.txt": {"id": "txt"}}, root)

    def test_missing_txt_blocks_ordinary_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for route in ("gonle", "film", "tarladaki", "penguen", "film_second"):
                with self.subTest(route=route), self.assertRaisesRegex(RuntimeError, "TXT bulunamadı"):
                    runtime.copies(route, {"name": "1.mp4"}, {}, Path(tmp))

    def test_daily_laugh_generates_exact_txt_only_when_missing(self):
        catalog = {"101.mp4": {"id": "a"}, "102.mp4": {"id": "b"},
                   "102.txt": {"id": "existing"}, "1.mp4": {"id": "c"},
                   "notes.txt": {"id": "ignored"}, "invalid.mp4": {"id": "bad"}}
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            generated, invalid = runtime.generate_daily_laugh_txts(catalog, dest)
            self.assertEqual((generated, invalid), (2, 1))
            self.assertEqual(sorted(path.name for path in dest.glob("*.txt")), ["1.txt", "101.txt"])
            self.assertIn("#DailyLaughLab", (dest / "101.txt").read_text(encoding="utf-8"))
            self.assertNotIn("102.txt", [x.name for x in dest.iterdir()])

    def test_daily_laugh_missing_txt_is_materialized_before_caption_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(runtime, "ROOT", root):
                result, origin = runtime.copies("daily_laugh", {"name": "101.mp4"}, {}, root)
            self.assertEqual(origin, "generated-daily-laugh-txt")
            self.assertTrue((root / "daily_laugh_txt" / "101.txt").is_file())
            self.assertIn("Video 101", result["facebook"])
            self.assertIn("Video 101", result["instagram"])

    def test_daily_laugh_existing_txt_is_not_replaced_by_generated_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "caption.txt"
            source.write_text("Original approved description", encoding="utf-8")
            with patch.object(runtime, "ROOT", root), patch.object(runtime, "download", return_value=source):
                _captions, origin = runtime.copies("daily_laugh", {"name": "101.mp4"}, {"101.txt": {"id": "source"}}, root)
            self.assertEqual(origin, "matching-txt")
            self.assertFalse((root / "daily_laugh_txt" / "101.txt").exists())

    def test_daily_laugh_rejects_unsafe_filename_for_auto_caption(self):
        with self.assertRaises(ValueError):
            runtime.daily_laugh_txt_text("../secrets")

    def test_unreadable_txt_blocks_ordinary_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(runtime, "download", side_effect=Exception("Drive limit")):
                with self.assertRaisesRegex(RuntimeError, "TXT indirilemedi"):
                    runtime.copies("gonle", {"name": "2.mp4"}, {"2.txt": {"id": "txt"}}, Path(tmp))

    def test_empty_txt_blocks_ordinary_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "empty.txt"
            dest.write_text("   ", encoding="utf-8")
            with patch.object(runtime, "download", return_value=dest):
                with self.assertRaisesRegex(RuntimeError, "TXT boş"):
                    runtime.copies("film", {"name": "2.mp4"}, {"2.txt": {"id": "txt"}}, Path(tmp))

    def test_exact_txt_coverage_catches_missing_or_mismatched_names(self):
        catalog = {
            "1.mp4": {"id": "video-1"}, "1.txt": {"id": "text-1"},
            "2.mp4": {"id": "video-2"}, "2.TXT": {"id": "wrong-case"},
            "3.mp4": {"id": "video-3"}, "other.txt": {"id": "extra"},
        }
        actual = runtime.exact_txt_coverage(catalog)
        self.assertEqual(actual["mp4"], 3)
        self.assertEqual(actual["matched"], 1)
        self.assertEqual(actual["missing"], 2)
        self.assertEqual(actual["missing_examples"], ["2", "3"])

    def test_all_exact_txt_pairs_are_ready(self):
        pairs = {"a.mp4": {}, "a.txt": {}, "b.mp4": {}, "b.txt": {}}
        self.assertEqual(runtime.exact_txt_coverage(pairs)["missing"], 0)

    def test_toonzone_txts_generated_for_each_video_and_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = {
                "S01E01_The_Power_Part1.mp4": {"id": "a"},
                "S01E01_The_Power_Part2.mp4": {"id": "b"},
                "readme.txt": {"id": "text"},
                "bad-file.mp4": {"id": "bad"},
            }
            with patch.object(runtime, "ROOT", root):
                generated, invalid = runtime.generate_toonzone_txts(catalog, root / "toonzone_txt")
                self.assertEqual((generated, invalid), (2, 1))
                self.assertEqual(len(list((root / "toonzone_txt").glob("*.txt"))), 2)
                first = (root / "toonzone_txt" / "S01E01_The_Power_Part1.txt").read_text()
                captions, origin = runtime.copies("toonzone", {"name": "S01E01_The_Power_Part2.mp4"}, {}, root)
                self.assertEqual(origin, "generated-toonzone-txt")
                self.assertIn("Part 2/4", captions["instagram"])
                self.assertIn("#S01E01 #Part2", captions["instagram"])
                self.assertIn("sihirli bir klavyeye", captions["facebook"])
                self.assertIn("sihirli bir klavyeye", first)
                self.assertNotEqual(first, captions["instagram"])

    def test_toonzone_generated_txt_is_deterministic_and_no_txt_is_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(runtime, "ROOT", Path(tmp)):
                captions, origin = runtime.copies("toonzone", {"name": "S01E01_The_Power_Part3.mp4"}, {}, Path(tmp))
            self.assertEqual(origin, "generated-toonzone-txt")
            self.assertIn("Part 3/4", captions["facebook"])
            self.assertIn("#RegularShow", captions["facebook"])
            self.assertEqual(captions["facebook"], captions["instagram"])

    def test_unsourced_future_episode_is_not_given_fake_plot(self):
        with self.assertRaisesRegex(ValueError, "ozeti onayli degil"):
            runtime.toonzone_txt_text("S03E01_Stick_Hockey_Part1")

    def test_schedule_remains_five_film_slots_after_catchup_date(self):
        with patch.dict(os.environ, {"COMPLETE_DAY_DATE": "2026-10-23"}):
            self.assertEqual(runtime.target_count("film", datetime(2026, 10, 24, 9, tzinfo=runtime.TR)), 0)
            self.assertEqual(runtime.target_count("film", datetime(2026, 10, 24, 18, tzinfo=runtime.TR)), 5)
            self.assertEqual(runtime.target_count("toonzone", datetime(2026, 10, 24, 7, tzinfo=runtime.TR)), 0)
            self.assertEqual(runtime.target_count("toonzone", datetime(2026, 10, 24, 12, 20, tzinfo=runtime.TR)), 3)

    def test_zero_due_target_is_reported_as_not_due_not_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = {"schema": 1, "entries": {}, "episode_days": {}}
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                                         "GITHUB_RUN_ID": "123"}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "FOLDERS", {"toonzone": "folder", "covers": "covers"}), \
                    patch.object(runtime, "ROUTES", {"toonzone": ("toonzone", "ToonZone")}), \
                    patch.object(runtime, "restore", return_value=state), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "ToonZone"}]}), \
                    patch.object(runtime, "inventory", return_value={}), \
                    patch.object(runtime, "graph_rows", return_value=[]), \
                    patch.object(runtime, "target_count", return_value=0), \
                    patch.object(runtime, "copies") as captions:
                runtime.plan()
            report = (root / "report.md").read_text(encoding="utf-8")
            self.assertIn("NOT DUE", report)
            self.assertNotIn("Daily target already complete.", report)
            captions.assert_not_called()
            self.assertEqual(json.loads((root / "plan.json").read_text()), [])

    def test_toonzone_cover_audit_requires_exact_part_png(self):
        videos = {
            "s03_e01_part1.mp4": {"id": "a"},
            "s03_e01_part2.mp4": {"id": "b"},
            "notes.txt": {"id": "c"},
        }
        covers = {"s03_e01_part1.png": {"id": "cover-1"},
                  "s03_e02_part2.png": {"id": "other-episode"}}
        self.assertEqual(runtime.toonzone_cover_coverage(videos, covers), (1, 1))

    def test_toonzone_cover_audit_ignores_non_mp4_sources(self):
        self.assertEqual(runtime.toonzone_cover_coverage(
            {"s03_e01_part1.txt": {}, "image.jpg": {}}, {}), (0, 0))

    def test_instagram_history_counts_videos_not_photos(self):
        response = Mock(status_code=200)
        response.json.return_value = {"data": [
            {"id": "photo", "media_type": "IMAGE", "caption": "photo", "timestamp": "2026-10-24T10:00:00Z"},
            {"id": "carousel", "media_type": "CAROUSEL_ALBUM", "caption": "album", "timestamp": "2026-10-24T10:00:00Z"},
            {"id": "123", "media_type": "VIDEO", "caption": "reel", "timestamp": "2026-10-24T10:00:00Z"},
        ]}
        with patch.object(runtime.requests, "get", create=True, return_value=response) as fetch:
            result = runtime.graph_rows({"instagram_id": "123", "page_token": "test-token"}, "instagram")
        self.assertEqual([row["id"] for row in result], ["123"])
        self.assertIn("media_type", fetch.call_args.kwargs["params"]["fields"])

    def test_graph_history_throttle_recovers_before_publication_planning(self):
        limited, ok = Mock(status_code=400), Mock(status_code=200)
        limited.json.return_value = {"error": {"code": 4}}
        ok.json.return_value = {"data": [{"id": "123", "media_type": "VIDEO", "timestamp": "2026-10-24T10:00:00Z"}]}
        with patch.object(runtime.requests, "get", create=True, side_effect=[limited, ok]) as get, \
                patch.dict(runtime.read_with_retry.__kwdefaults__, {"sleep": Mock()}):
            rows = runtime.graph_rows({"instagram_id": "123", "page_token": "test-token"}, "instagram")
        self.assertEqual([row["id"] for row in rows], ["123"])
        self.assertEqual(get.call_count, 2)

    def test_malformed_graph_history_never_counts_as_empty_success_or_leaks_body(self):
        for payload in (None, [], "secret-body", {"error": "secret-error"},
                        {"data": [], "error": {"code": "secret-code"}}):
            with self.subTest(payload=payload):
                response = Mock(status_code=200)
                response.json.return_value = payload
                with patch.object(runtime.requests, "get", create=True, return_value=response):
                    with self.assertRaises(RuntimeError) as raised:
                        runtime.graph_rows({"instagram_id": "123", "page_token": "test-token"}, "instagram")
                self.assertNotIn("secret", str(raised.exception))

    def test_instagram_history_without_media_type_fails_closed(self):
        response = Mock(status_code=200)
        response.json.return_value = {"data": [
            {"id": "unclassified", "caption": "cannot determine video"}
        ]}
        with patch.object(runtime.requests, "get", create=True, return_value=response):
            with self.assertRaisesRegex(RuntimeError, "medya türü"):
                runtime.graph_rows({"instagram_id": "123", "page_token": "test-token"}, "instagram")

    def test_daily_laugh_confirmed_post_uses_new_york_calendar_day(self):
        # 00:30 UTC on Oct 24 is Oct 24 in Istanbul, Oct 23 in New York.
        row = {"created_time": "2026-10-24T00:30:00Z"}
        self.assertEqual(runtime.timestamp(row).date().isoformat(), "2026-10-24")
        self.assertEqual(runtime.publication_day("daily_laugh", row), "2026-10-23")
        self.assertEqual(runtime.publication_day("film", row), "2026-10-24")

    def test_daily_laugh_publication_day_after_new_york_midnight(self):
        row = {"timestamp": "2026-10-24T06:00:00Z"}
        self.assertEqual(runtime.publication_day("daily_laugh", row), "2026-10-24")

    def test_catchup_preserves_daily_laugh_five_target(self):
        with patch.dict(os.environ, {"COMPLETE_DAY_DATE": "2026-10-23"}):
            self.assertEqual(runtime.target_count("daily_laugh", datetime(2026, 10, 23, 9, tzinfo=runtime.TR)), 5)
            self.assertEqual(runtime.target_count("film_second", datetime(2026, 10, 23, 9, tzinfo=runtime.TR)), 6)

    def test_adaptive_daily_laugh_schedule_cannot_exceed_five_video_target(self):
        long_hours = tuple(range(8))
        with patch.dict(os.environ, {"ADAPTIVE_SCHEDULE_ENABLED": "false"}), \
             patch.object(runtime, "daily_laugh_hours_for_date", return_value=long_hours):
            self.assertEqual(runtime.target_count("daily_laugh", datetime(2026, 10, 23, 23, 59, tzinfo=runtime.TR)), 5)

    def test_daily_reused_txt_has_distinct_video_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = Path(tmp) / "caption.txt"
            text.write_text("Shared short caption", encoding="utf-8")
            with patch.object(runtime, "download", return_value=text):
                first, _ = runtime.copies("daily_laugh", {"name": "100.mp4"}, {"100.txt": {"id": "txt"}}, Path(tmp))
                second, _ = runtime.copies("daily_laugh", {"name": "101.mp4"}, {"101.txt": {"id": "txt"}}, Path(tmp))
            self.assertNotEqual(runtime.caption_key(first["facebook"]), runtime.caption_key(second["facebook"]))

    def test_newer_intent_beats_older_result_on_crash(self):
        old = {"id": 10, "name": "link-state-result", "workflow_run": {"id": 100}}
        new = {"id": 11, "name": "link-state-intent", "workflow_run": {"id": 101}}
        memory = io.BytesIO()
        with zipfile.ZipFile(memory, "w") as archive:
            archive.writestr("state.json", json.dumps({"schema": 1, "entries": {"pending": {"status": "intent"}}}))
        def fake_get(path):
            if "name=link-state-result" in path:
                return Mock(json=lambda: {"artifacts": [old]})
            if "name=link-state-intent" in path:
                return Mock(json=lambda: {"artifacts": [new]})
            self.assertEqual(path, "actions/artifacts/11/zip")
            return Mock(content=memory.getvalue())
        with patch.object(runtime, "github_get", side_effect=fake_get):
            self.assertEqual(runtime.restore()["entries"]["pending"]["status"], "intent")

    def test_missing_or_malformed_state_is_not_reset(self):
        with patch.object(runtime, "github_get", side_effect=RuntimeError("denied")):
            with self.assertRaises(RuntimeError):
                runtime.restore()

    def test_malformed_successful_artifact_response_does_not_reset_state(self):
        with patch.object(runtime, "github_get", return_value=Mock(json=lambda: {})):
            with self.assertRaisesRegex(RuntimeError, "durum listesi"):
                runtime.restore()

    def test_daily_duplicate_names_are_excluded_without_losing_other_files(self):
        rows = [types.SimpleNamespace(id="a", path="1.mp4"),
                types.SimpleNamespace(id="b", path="1.mp4"),
                types.SimpleNamespace(id="c", path="2.mp4")]
        with patch.object(runtime.gdown, "download_folder", create=True, return_value=rows):
            result = runtime.inventory(runtime.FOLDERS["daily_laugh"])
        self.assertEqual(set(result), {"2.mp4"})

    def test_film_and_toonzone_facebook_advance_without_reposting_held_ig(self):
        for route, stem1, stem2 in (
            ("film", "Yoksul_1986_Part_16", "Yoksul_1986_Part_17"),
            ("toonzone", "S01E03_Caffeinated_Concert_Tickets_Part3",
             "S01E03_Caffeinated_Concert_Tickets_Part4"),
        ):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                file1, file2 = stem1 + ".mp4", stem2 + ".mp4"
                items = {
                    file1: {"name": file1, "id": "old"},
                    file2: {"name": file2, "id": "next"},
                }
                entry = {
                    "route": route, "platform": "instagram",
                    "file": file1, "status": "uncertain",
                    "caption_hash": runtime.caption_key("IG caption"),
                    "prepublish_retry_count": 1,
                    "run_id": "40224351466",
                    "failure": {
                        "stage": "Instagram ikili video aktarımı",
                        "http_status": 400, "graph_code": 100,
                    },
                    "hold_alerted_at": datetime.now(ZoneInfo("Europe/Istanbul")).isoformat(),
                }
                state = {
                    "schema": 1, "episode_days": {}, "entries": {
                        f"{route}:facebook:old": {
                            "route": route, "platform": "facebook",
                            "file": file1, "status": "done", "post_id": "fb-original",
                            "day": "2026-10-25",
                        },
                        f"{route}:instagram:old": entry,
                    },
                }
                page_name = "Film Mağarası" if route == "film" else "ToonZone"
                folders = {route: "videos", "covers": "covers"}
                def catalog(folder):
                    if folder == "videos":
                        return items
                    if route == "toonzone":
                        return {Path(item["name"]).stem + ".png": {"id": "cover-" + item["id"]}
                                for item in items.values()}
                    return {}
                with patch.dict(os.environ, {
                        "GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                        "GITHUB_RUN_ID": "77777",
                        "TOONZONE_AUTO_COVER_ENABLED": "true",
                    }), patch.object(runtime, "ROOT", root), patch.object(
                        runtime, "STATE", root / "state.json"
                    ), patch.object(runtime, "PLAN", root / "plan.json"), patch.object(
                        runtime, "FOLDERS", folders
                    ), patch.object(runtime, "ROUTES", {route: (route, page_name)}), patch.object(
                        runtime, "restore", return_value=state
                    ), patch.object(runtime, "apply_verified_migration"), patch.object(
                        runtime, "load_meta_auth", return_value={
                            "pages": [{"page_name": page_name, "instagram_id": "ig123"}]
                        }
                    ), patch.object(runtime, "inventory", side_effect=catalog), patch.object(
                        runtime, "graph_rows", return_value=[]
                    ), patch.object(runtime, "target_count", return_value=1), patch.object(
                        runtime, "seed_done", return_value=False
                    ), patch.object(runtime, "copies", return_value=(
                        {"facebook": "FB caption", "instagram": "IG caption"}, "matching-txt"
                    )), patch.object(runtime, "generate_toonzone_txts", return_value=(0, 0)), patch.object(
                        runtime, "toonzone_cover_coverage", return_value=(2, 0) if route == "toonzone" else (0, 0)):
                    runtime.plan()
                planned = json.loads((root / "plan.json").read_text())
                self.assertEqual(len(planned), 2)
                self.assertEqual([(p["name"], p["platforms"]) for p in planned],
                                 [(file1, ["instagram"]), (file2, ["facebook"])])
                saved = json.loads((root / "state.json").read_text())
                self.assertEqual(saved["entries"][f"{route}:instagram:old"]["status"], "intent")
                self.assertEqual(saved["entries"][f"{route}:instagram:old"]["prepublish_retry_count"], 2)
                self.assertEqual(saved["entries"][f"{route}:facebook:old"]["post_id"], "fb-original")
                self.assertNotIn(f"{route}:instagram:next", saved["entries"])

    def test_old_ig_publish_stage_uncertainty_still_blocks_everything(self):
        old = {
            "status": "uncertain", "prepublish_retry_count": 1,
            "failure": {"stage": "Instagram media_publish",
                        "http_status": 400, "graph_code": 100},
        }
        self.assertFalse(runtime.facebook_can_continue_past_ig_rejection(
            "film", "instagram", old))
        old["failure"]["stage"] = "Instagram ikili video aktarımı"
        self.assertTrue(runtime.facebook_can_continue_past_ig_rejection(
            "film", "instagram", old))
        old["prepublish_retry_count"] = 2
        self.assertTrue(runtime.facebook_can_continue_past_ig_rejection(
            "toonzone", "instagram", old))
        self.assertFalse(runtime.facebook_can_continue_past_ig_rejection(
            "gonle", "instagram", old))
        self.assertFalse(runtime.facebook_can_continue_past_ig_rejection(
            "film", "facebook", old))

    def test_empty_ordered_recovery_tick_is_noop_not_missing_publication(self):
        runtime.record_error.reset_mock()
        for route, page_name in (("film", "Film Mağarası"), ("toonzone", "ToonZone")):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                state = {"schema": 1, "episode_days": {}, "entries": {}}
                with patch.dict(os.environ, {
                    "GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                    "GITHUB_RUN_ID": "500", "VIDEO_RECOVERY_ONLY": "true",
                }), patch.object(runtime, "ROOT", root), \
                     patch.object(runtime, "STATE", root / "state.json"), \
                     patch.object(runtime, "PLAN", root / "plan.json"), \
                     patch.object(runtime, "FOLDERS", {route: "folder", "covers": "covers"}), \
                     patch.object(runtime, "ROUTES", {route: (route, page_name)}), \
                     patch.object(runtime, "restore", return_value=state), \
                     patch.object(runtime, "apply_verified_migration"), \
                     patch.object(runtime, "load_meta_auth", return_value={"pages": [
                         {"page_name": page_name, "instagram_id": "123"}]}), \
                     patch.object(runtime, "inventory", return_value={}), \
                     patch.object(runtime, "graph_rows", return_value=[]), \
                     patch.object(runtime, "target_count", return_value=0):
                    runtime.plan()
                report = (root / "report.md").read_text(encoding="utf-8")
                self.assertIn("RECOVERY: no eligible ordered video", report)
                self.assertNotIn("No eligible unpublished item below the daily target.", report)
                self.assertEqual(json.loads((root / "plan.json").read_text()), [])
                self.assertEqual(runtime.record_error.call_count, 0)

    def test_uncertain_toonzone_part_blocks_later_parts(self):
        runtime.record_error.reset_mock()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {"a.mp4": {"name": "a.mp4", "id": "a"}, "b.mp4": {"name": "b.mp4", "id": "b"}}
            initial = {"schema": 1, "episode_days": {}, "entries": {
                "toonzone:facebook:a": {"route": "toonzone", "platform": "facebook", "status": "uncertain", "caption_hash": "old"}}}
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(root / "summary.md"), "GITHUB_RUN_ID": "123"}), patch.object(runtime, "ROOT", root), patch.object(runtime, "STATE", root / "state.json"), patch.object(runtime, "PLAN", root / "plan.json"), patch.object(runtime, "FOLDERS", {"toonzone": "folder", "covers": "coverfolder"}), patch.object(runtime, "ROUTES", {"toonzone": ("toonzone", "ToonZone")}), patch.object(runtime, "restore", return_value=initial), patch.object(runtime, "load_meta_auth", return_value={"pages": [{"page_name": "ToonZone"}]}), patch.object(runtime, "inventory", side_effect=lambda folder: source if folder == "folder" else {}), patch.object(runtime, "graph_rows", return_value=[]), patch.object(runtime, "seed_done", return_value=False), patch.object(runtime, "copies", return_value=({"facebook": "caption", "instagram": "caption"}, "matching-txt")) as caption_mock:
                # Exercise uncertain-intent protection independently of CI clock time.
                with patch.object(runtime, "target_count", return_value=4):
                    runtime.plan()
                self.assertEqual(json.loads((root / "plan.json").read_text()), [])
                self.assertEqual(caption_mock.call_count, 1)
                self.assertEqual([c.args[:2] for c in runtime.record_error.call_args_list], [
                    ("previous_intent_hold", "unreconciled_previous_intent"),
                    ("planning_queue", "no_eligible_content"),
                ])
                state = json.loads((root / "state.json").read_text())
                self.assertTrue(state["entries"]["toonzone:facebook:a"].get("hold_alerted_at"))
                # The same unresolved old intent must remain blocked, but
                # half-hourly runs must not send duplicate phone alerts.
                runtime.record_error.reset_mock()
                with patch.object(runtime, "target_count", return_value=4):
                    runtime.plan()
                runtime.record_error.assert_called_once_with(
                    "planning_queue", "no_eligible_content", route="toonzone", safe_to_retry=True)
                self.assertEqual(json.loads((root / "plan.json").read_text()), [])

    def test_old_film_binary_http400_is_safely_reconciled_before_one_alternate_retry(self):
        # Film Part 16 historically failed during rupload before media_publish.
        # It must not remain permanently blocked as an "unknown publish".
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "Yoksul_1986_Part_16.mp4"
            caption = "FILM-IG-original-caption"
            old = {"schema": 1, "episode_days": {}, "entries": {
                "film:instagram:vid": {
                    "route": "film", "platform": "instagram", "file": name,
                    "status": "uncertain", "caption_hash": runtime.caption_key(caption),
                    "prepublish_retry_count": 0, "run_id": "40107188749",
                    "failure": {"stage": "Instagram ikili video aktarımı",
                                "http_status": 400, "graph_code": None,
                                "reason": "invalid_media_or_graph_request"}
                }
            }}
            inventory = {name: {"name": name, "id": "vid"}}
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                                         "GITHUB_RUN_ID": "500"}), \
                 patch.object(runtime, "ROOT", root), \
                 patch.object(runtime, "STATE", root / "state.json"), \
                 patch.object(runtime, "PLAN", root / "plan.json"), \
                 patch.object(runtime, "FOLDERS", {"film": "folder"}), \
                 patch.object(runtime, "ROUTES", {"film": ("film", "Film Mağarası")}), \
                 patch.object(runtime, "restore", return_value=old), \
                 patch.object(runtime, "apply_verified_migration"), \
                 patch.object(runtime, "load_meta_auth", return_value={"pages": [
                     {"page_name": "Film Mağarası", "instagram_id": "123"}]}), \
                 patch.object(runtime, "inventory", return_value=inventory), \
                 patch.object(runtime, "graph_rows", return_value=[]), \
                 patch.object(runtime, "target_count", return_value=1), \
                 patch.object(runtime, "seed_done", return_value=False), \
                 patch.object(runtime, "copies", return_value=(
                     {"facebook": "FB-caption", "instagram": caption}, "matching-txt")):
                runtime.plan()
            plans = json.loads((root / "plan.json").read_text())
            ledger = json.loads((root / "state.json").read_text())
            self.assertEqual(len(plans), 1)
            self.assertIn("instagram", plans[0]["platforms"])
            self.assertEqual(ledger["entries"]["film:instagram:vid"]["status"], "intent")
            self.assertEqual(ledger["entries"]["film:instagram:vid"]["prepublish_retry_count"], 1)
            self.assertIn("RECOVERY: Yoksul_1986_Part_16.mp4",
                          (root / "report.md").read_text())

    def test_old_media_publish_timeout_remains_held_and_notified_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "Yoksul_1986_Part_16.mp4"
            caption = "FILM-IG-original-caption"
            old = {"schema": 1, "episode_days": {}, "entries": {
                "film:instagram:vid": {
                    "route": "film", "platform": "instagram", "file": name,
                    "status": "uncertain", "caption_hash": runtime.caption_key(caption),
                    "prepublish_retry_count": 0,
                    "failure": {"stage": "Instagram media_publish", "http_status": 400,
                                "graph_code": 100}
                }
            }}
            inventory = {name: {"name": name, "id": "vid"}}
            runtime.record_error.reset_mock()
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(root / "summary.md"),
                                         "GITHUB_RUN_ID": "500"}), \
                 patch.object(runtime, "ROOT", root), \
                 patch.object(runtime, "STATE", root / "state.json"), \
                 patch.object(runtime, "PLAN", root / "plan.json"), \
                 patch.object(runtime, "FOLDERS", {"film": "folder"}), \
                 patch.object(runtime, "ROUTES", {"film": ("film", "Film Mağarası")}), \
                 patch.object(runtime, "restore", return_value=old), \
                 patch.object(runtime, "apply_verified_migration"), \
                 patch.object(runtime, "load_meta_auth", return_value={"pages": [
                     {"page_name": "Film Mağarası", "instagram_id": "123"}]}), \
                 patch.object(runtime, "inventory", return_value=inventory), \
                 patch.object(runtime, "graph_rows", return_value=[]), \
                 patch.object(runtime, "target_count", return_value=1), \
                 patch.object(runtime, "seed_done", return_value=False), \
                 patch.object(runtime, "copies", return_value=(
                     {"facebook": "FB-caption", "instagram": caption}, "matching-txt")):
                runtime.plan()
                runtime.plan()
            self.assertEqual(json.loads((root / "plan.json").read_text()), [])
            self.assertEqual(old["entries"]["film:instagram:vid"]["status"], "uncertain")
            self.assertEqual([c.args[:2] for c in runtime.record_error.call_args_list], [
                ("previous_intent_hold", "unreconciled_previous_intent"),
                ("planning_queue", "no_eligible_content"),
                ("planning_queue", "no_eligible_content"),
            ])

    def test_invalid_mp4_codec_metadata_blocks_upload_before_meta(self):
        with patch.object(runtime, "probe", return_value={"streams": [], "format": {"duration": "10"}}):
            with self.assertRaisesRegex(RuntimeError, "ön doğrulaması"):
                runtime.verify_source_video(Path("fake.mp4"))

    def test_real_moov_absence_gets_bounded_diagnostic_no_provider_post(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "source.mp4"
            # Legal MP4 headers but no moov index, just like verified 195.mp4.
            media.write_bytes(b"\\x00\\x00\\x00\\x18ftypisom\\x00\\x00\\x02\\x00isomavc1"
                              b"\\x00\\x00\\x00\\x0cmdatTEST")
            with patch.object(runtime, "probe",
                              side_effect=subprocess.CalledProcessError(
                                  1, ["ffprobe", "private-media-url"])) as ffprobe:
                with self.assertRaises(runtime.MP4MissingMoov) as err:
                    runtime.verify_source_video(media)
            self.assertEqual(err.exception.diagnostic_code, "missing_moov_atom")
            self.assertNotIn("private-media-url", str(err.exception))
            ffprobe.assert_called_once_with(media)

    def test_ffprobe_timeout_blocks_meta_without_leaking_video_path(self):
        with patch.object(runtime, "probe", side_effect=TimeoutError("private-file-location")):
            with self.assertRaises(RuntimeError) as raised:
                runtime.verify_source_video(Path("private.mp4"))
            self.assertNotIn("private-file-location", str(raised.exception))

    def test_unreadable_download_is_replaced_and_probed_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.mp4"
            path.write_bytes(b"1234ftyptruncated")

            def alternate(_file_id, target):
                self.assertFalse(target.exists())
                target.write_bytes(b"1234ftypreplacement")
                return target

            for second_probe_valid in (True, False):
                with self.subTest(second_probe_valid=second_probe_valid):
                    path.write_bytes(b"1234ftyptruncated")
                    valid_media = {"streams": [{"codec_type": "video"}], "format": {"duration": "12"}}
                    failed_probe = RuntimeError("private-file-location")
                    with patch.object(runtime, "download", return_value=path), \
                         patch.object(runtime, "direct_public_drive", side_effect=alternate) as fallback, \
                         patch.object(runtime, "probe", side_effect=[failed_probe, valid_media if second_probe_valid else failed_probe]) as probe:
                        if second_probe_valid:
                            self.assertEqual(runtime.download_verified_publication_video("vid", path), path)
                            self.assertEqual(path.read_bytes(), b"1234ftypreplacement")
                        else:
                            with self.assertRaisesRegex(RuntimeError, "doğrulaması çalıştırılamadı"):
                                runtime.download_verified_publication_video("vid", path)
                            self.assertFalse(path.exists())
                        fallback.assert_called_once_with("vid", path)
                        self.assertEqual(probe.call_count, 2)

    def test_local_ig_prepare_failure_keeps_fb_publishable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path, plan_path = root / "state.json", root / "plan.json"
            item = {"page": "Daily Laugh Lab", "route": "daily_laugh", "id": "vid",
                    "name": "101.mp4", "platforms": ["facebook", "instagram"],
                    "captions": {"facebook": "fb text", "instagram": "ig text"}}
            runtime.save(state_path, {"entries": {
                "daily_laugh:facebook:vid": {"status": "intent"},
                "daily_laugh:instagram:vid": {"status": "intent"}}})
            runtime.save(plan_path, [item])
            def download(_id, path):
                path.write_bytes(b"1234ftypOK")
                return path
            with patch.object(runtime, "STATE", state_path), patch.object(runtime, "PLAN", plan_path), \
                    patch.object(runtime, "download", side_effect=download), \
                    patch.object(runtime, "load_meta_auth", return_value={"pages": [
                        {"page_name": "Daily Laugh Lab", "page_token": "test"}]}), \
                    patch.object(runtime, "prepare_instagram_upload", side_effect=RuntimeError("ffmpeg failed")), \
                    patch.object(runtime, "upload_facebook_reel", return_value="fb123") as facebook, \
                    patch.object(runtime, "upload_instagram_reel") as instagram:
                with self.assertRaises(SystemExit):
                    runtime.publish()
            entries = json.loads(state_path.read_text())["entries"]
            self.assertEqual(entries["daily_laugh:facebook:vid"]["status"], "done")
            self.assertEqual(entries["daily_laugh:facebook:vid"]["post_id"], "fb123")
            self.assertEqual(entries["daily_laugh:instagram:vid"]["status"], "ready")
            self.assertEqual(entries["daily_laugh:instagram:vid"]["failure"]["reason"], "media_preparation_failed")
            facebook.assert_called_once()
            instagram.assert_not_called()

    def test_quality_rejection_persists_exact_safe_diagnostic_without_post(self):
        runtime.record_error.reset_mock()
        self.addCleanup(runtime.record_error.reset_mock)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path, plan_path = root / "state.json", root / "plan.json"
            item = {"page": "Beyinsiz Penguen", "route": "penguen", "id": "vid",
                    "name": "342.mp4", "platforms": ["facebook", "instagram"],
                    "captions": {"facebook": "fb text", "instagram": "ig text"}}
            runtime.save(state_path, {"entries": {
                "penguen:facebook:vid": {"route": "penguen", "platform": "facebook",
                                           "status": "intent", "file": "342.mp4"},
                "penguen:instagram:vid": {"route": "penguen", "platform": "instagram",
                                             "status": "intent", "file": "342.mp4"},
            }})
            runtime.save(plan_path, [item])
            def download(_id, path):
                path.write_bytes(b"source")
                return path
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "123",
                                          "MEDIA_QUALITY_ENABLED": "true",
                                          "ADVANCED_DEDUPE_ENABLED": "false"}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", state_path), \
                    patch.object(runtime, "PLAN", plan_path), \
                    patch.object(runtime, "download_verified_publication_video",
                                 side_effect=download), \
                    patch.object(runtime, "load_meta_auth", return_value={"pages": [
                        {"page_name": "Beyinsiz Penguen", "page_token": "test"}]}), \
                    patch("media_quality.inspect_video",
                          side_effect=RuntimeError("silent_audio_samples")), \
                    patch.object(runtime, "upload_facebook_reel") as facebook, \
                    patch.object(runtime, "upload_instagram_reel") as instagram:
                with self.assertRaises(SystemExit):
                    runtime.publish()
            entries = json.loads(state_path.read_text())["entries"]
            self.assertEqual(entries["penguen:facebook:vid"]["status"], "ready")
            self.assertEqual(entries["penguen:instagram:vid"]["status"], "ready")
            for platform in ("facebook", "instagram"):
                self.assertEqual(
                    entries[f"penguen:{platform}:vid"]["failure"]["media_diagnostic"],
                    "silent_audio_samples")
            error_events = [call.kwargs for call in runtime.record_error.call_args_list]
            self.assertEqual(len(error_events), 2)
            self.assertTrue(all(event["media_diagnostic"] == "silent_audio_samples"
                                for event in error_events))
            facebook.assert_not_called()
            instagram.assert_not_called()

    def test_unordered_ig_binary_400_quarantines_only_video(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path, plan_path = root / "state.json", root / "plan.json"
            runtime.save(state_path, {"entries": {
                "penguen:instagram:vid": {"status": "intent", "prepublish_retry_count": 0}
            }})
            runtime.save(plan_path, [{"page": "Beyinsiz Penguen", "route": "penguen",
                "id": "vid", "name": "22.mp4", "platforms": ["instagram"],
                "captions": {"instagram": "IG text"}}])
            def download(_id, path):
                path.write_bytes(b"1234ftypOK")
                return path
            err = runtime.MetaAPIError("HTTP 400")
            err.http_status, err.code, err.subcode = 400, 100, 2207009
            err.stage = "Instagram ikili video aktarımı"
            with patch.object(runtime, "STATE", state_path), patch.object(runtime, "PLAN", plan_path), \
                    patch.object(runtime, "download", side_effect=download), \
                    patch.object(runtime, "load_meta_auth", return_value={"pages": [
                        {"page_name": "Beyinsiz Penguen", "page_token": "test"}]}), \
                    patch.object(runtime, "prepare_instagram_upload", side_effect=lambda path, *a, **kw: path) as prepare, \
                    patch.object(runtime, "upload_instagram_reel", side_effect=err) as ig:
                with self.assertRaises(SystemExit):
                    runtime.publish()
                first = json.loads(state_path.read_text())["entries"]["penguen:instagram:vid"]
                self.assertEqual(first["status"], "held")
                self.assertTrue(first["video_quarantined"])
                self.assertEqual(first["failure"]["recovery_action"], "skip_this_video")
                self.assertFalse(prepare.call_args.kwargs["film_compact"])
                self.assertTrue(prepare.call_args.kwargs["short_reel"])
                self.assertFalse(prepare.call_args.kwargs["prefer_remux"])
                self.assertTrue(prepare.call_args.kwargs["force_transcode"])
                ig.assert_called_once()

    def test_known_unordered_400_quarantines_video_without_account_hold(self):
        for route in ("penguen", "gonle"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                state_path, plan_path = root / "state.json", root / "plan.json"
                key = f"{route}:instagram:vid"
                runtime.save(state_path, {"entries": {
                    key: {"status": "intent", "prepublish_retry_count": 1}
                }})
                runtime.save(plan_path, [{
                    "page": "Beyinsiz Penguen", "route": route,
                    "id": "vid", "name": "clip.mp4",
                    "platforms": ["instagram"], "captions": {"instagram": "unique"}
                }])
                def download(_id, target):
                    target.write_bytes(b"0000ftypmedia")
                    return target
                error = runtime.MetaAPIError("HTTP 400")
                error.stage = "Instagram ikili video aktarımı"
                error.http_status, error.code, error.subcode = 400, 100, 2207009
                with patch.object(runtime, "STATE", state_path), \
                     patch.object(runtime, "PLAN", plan_path), \
                     patch.object(runtime, "download", side_effect=download), \
                     patch.object(runtime, "load_meta_auth", return_value={"pages": [
                         {"page_name": "Beyinsiz Penguen", "page_token": "test"}
                     ]}), \
                     patch.object(runtime, "prepare_instagram_upload",
                                  side_effect=lambda video, *a, **kw: video) as prepare, \
                     patch.object(runtime, "upload_instagram_reel", side_effect=error) as upload:
                    with self.assertRaises(SystemExit):
                        runtime.publish()
                    flags = prepare.call_args.kwargs
                    self.assertTrue(flags["force_transcode"])
                    self.assertFalse(flags["recovery_v3"])
                    if route == "gonle":
                        self.assertFalse(flags["film_compact"])
                    else:
                        self.assertTrue(flags["film_compact"])
                    upload.assert_called_once()
                record = json.loads(state_path.read_text())["entries"][key]
                self.assertEqual(record["status"], "held")
                self.assertTrue(record["video_quarantined"])
                self.assertEqual(record["failure"]["recovery_action"], "skip_this_video")

    def test_final_profile_is_normalized_and_success_is_persisted(self):
        for route in ("penguen", "gonle"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                state_path, plan_path = root / "state.json", root / "plan.json"
                key = f"{route}:instagram:vid"
                runtime.save(state_path, {"entries": {
                    key: {"status": "intent", "prepublish_retry_count": 2}
                }})
                runtime.save(plan_path, [{
                    "page": "Beyinsiz Penguen", "route": route,
                    "id": "vid", "name": "clip.mp4",
                    "platforms": ["instagram"], "captions": {"instagram": "unique"}
                }])
                def download(_id, target):
                    target.write_bytes(b"0000ftypmedia")
                    return target
                with patch.object(runtime, "STATE", state_path), \
                     patch.object(runtime, "PLAN", plan_path), \
                     patch.object(runtime, "download", side_effect=download), \
                     patch.object(runtime, "load_meta_auth", return_value={"pages": [
                         {"page_name": "Beyinsiz Penguen", "page_token": "test"}
                     ]}), \
                     patch.object(runtime, "prepare_instagram_upload",
                                  side_effect=lambda video, *a, **kw: video) as prepare, \
                     patch.object(runtime, "upload_instagram_reel",
                                  return_value="ig-live-post-verified") as upload:
                    runtime.publish()
                    self.assertTrue(prepare.call_args.kwargs["recovery_v3"])
                    self.assertTrue(prepare.call_args.kwargs["force_transcode"])
                    self.assertFalse(prepare.call_args.kwargs["film_compact"])
                    upload.assert_called_once()
                record = json.loads(state_path.read_text())["entries"][key]
                self.assertEqual(record["status"], "done")
                self.assertEqual(record["post_id"], "ig-live-post-verified")

    def test_third_failed_binary_400_holds_instead_of_infinite_posts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state_path, plan_path = root / "state.json", root / "plan.json"
            key = "penguen:instagram:vid"
            runtime.save(state_path, {"entries": {
                key: {"status": "intent", "prepublish_retry_count": 2}
            }})
            runtime.save(plan_path, [{
                "page": "Beyinsiz Penguen", "route": "penguen", "id": "vid",
                "name": "clip.mp4", "platforms": ["instagram"],
                "captions": {"instagram": "unique"}
            }])
            def download(_id, target):
                target.write_bytes(b"0000ftypmedia")
                return target
            error = runtime.MetaAPIError("HTTP 400")
            error.stage = "Instagram ikili video aktarımı"
            error.http_status, error.code, error.subcode = 400, 100, 2207009
            with patch.object(runtime, "STATE", state_path), \
                 patch.object(runtime, "PLAN", plan_path), \
                 patch.object(runtime, "download", side_effect=download), \
                 patch.object(runtime, "load_meta_auth", return_value={"pages": [
                     {"page_name": "Beyinsiz Penguen", "page_token": "test"}
                 ]}), \
                 patch.object(runtime, "prepare_instagram_upload",
                              side_effect=lambda video, *a, **kw: video), \
                 patch.object(runtime, "upload_instagram_reel", side_effect=error) as upload:
                with self.assertRaises(SystemExit):
                    runtime.publish()
                upload.assert_called_once()
            record = json.loads(state_path.read_text())["entries"][key]
            self.assertEqual(record["status"], "uncertain")
            self.assertEqual(record["prepublish_retry_count"], 2)
            self.assertFalse(record["failure"]["safe_to_repost"])

    def test_film_recovery_upload_uses_bounded_720p_profile(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path, plan_path = root / "state.json", root / "plan.json"
            runtime.save(state_path, {"entries": {
                "film:instagram:vid": {
                    "status": "intent", "prepublish_retry_count": 1
                }
            }})
            runtime.save(plan_path, [{
                "page": "Film Mağarası", "route": "film", "id": "vid",
                "name": "Yoksul_1986_Part_16.mp4",
                "platforms": ["instagram"], "captions": {"instagram": "Film part 16"}
            }])
            def download(_id, path):
                path.write_bytes(b"1234ftypOK")
                return path
            with patch.object(runtime, "STATE", state_path), \
                 patch.object(runtime, "PLAN", plan_path), \
                 patch.object(runtime, "download", side_effect=download), \
                 patch.object(runtime, "load_meta_auth", return_value={"pages": [
                     {"page_name": "Film Mağarası", "page_token": "test"}]}), \
                 patch.object(runtime, "prepare_instagram_upload",
                              side_effect=lambda path, *a, **kw: path) as prepare, \
                 patch.object(runtime, "upload_instagram_reel", return_value="ig-confirmed") as ig:
                runtime.publish()
            self.assertTrue(prepare.call_args.kwargs["force_transcode"])
            self.assertFalse(prepare.call_args.kwargs["film_compact"])
            self.assertFalse(prepare.call_args.kwargs["toonzone_compact"])
            self.assertTrue(prepare.call_args.kwargs["recovery_v3"])
            self.assertEqual(json.loads(state_path.read_text())["entries"][
                "film:instagram:vid"]["status"], "done")
            ig.assert_called_once()

    def test_meta_http_400_is_held_uncertain_with_diagnostic(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path, plan_path = root / "state.json", root / "plan.json"
            runtime.save(state_path, {"entries": {"toonzone:instagram:vid": {"status": "intent"}}})
            runtime.save(plan_path, [{"page": "ToonZone", "route": "toonzone",
                "id": "vid", "name": "S01E01_The_Power_Part2.mp4",
                "cover_id": "original-png",
                "platforms": ["instagram"], "captions": {"instagram": "IG text"}}])
            def download(_id, path):
                path.write_bytes(b"1234ftypOK")
                return path
            err = runtime.MetaAPIError("HTTP 400 invalid media")
            err.http_status, err.code, err.subcode = 400, 100, 2207009
            err.stage = "Instagram binary upload"
            cover_check = types.ModuleType("toonzone_cover_acceptance")
            cover_check.png_identity = Mock(return_value={"sha256": "sample"})
            cover_check.verify_prepared_instagram_first_frame = Mock(
                return_value={"first_frame_matches_cover": True})
            with patch.dict(sys.modules, {"toonzone_cover_acceptance": cover_check}), \
                    patch.object(runtime, "STATE", state_path), patch.object(runtime, "PLAN", plan_path), \
                    patch.object(runtime, "download", side_effect=download), \
                    patch.object(runtime, "create_instagram_cover_video",
                                 side_effect=lambda video, cover, output, **kwargs: video), \
                    patch.object(runtime, "load_meta_auth", return_value={"pages": [
                        {"page_name": "ToonZone", "page_token": "test"}]}), \
                    patch.object(runtime, "prepare_instagram_upload", side_effect=lambda path, *a, **kw: path), \
                    patch.object(runtime, "upload_instagram_reel", side_effect=err) as ig:
                with self.assertRaises(SystemExit):
                    runtime.publish()
            entry = json.loads(state_path.read_text())["entries"]["toonzone:instagram:vid"]
            self.assertEqual(entry["status"], "uncertain")
            self.assertEqual(entry["failure"]["reason"], "invalid_media_or_graph_request")
            self.assertEqual(entry["failure"]["graph_subcode"], 2207009)
            self.assertFalse(entry["failure"]["safe_to_repost"])
            ig.assert_called_once()

    def test_unique_remote_caption_index_rejects_duplicate_and_blank_captions(self):
        rows = [
            {"id": "1", "description": "Same video"},
            {"id": "2", "description": "Same video"},
            {"id": "3", "caption": "Unique video"},
            {"id": "4", "description": ""},
        ]
        index, ambiguous = runtime.index_history_captions(rows)
        self.assertIn(runtime.caption_key("Same video"), ambiguous)
        self.assertNotIn(runtime.caption_key("Same video"), index)
        self.assertEqual(index[runtime.caption_key("Unique video")]["id"], "3")
        self.assertNotIn(runtime.caption_key(""), index)

    def test_reconciled_platform_date_uses_ny_and_istanbul_separately(self):
        post = {"id": "123", "timestamp": "2026-10-24T00:30:00+03:00"}
        self.assertEqual(runtime.history_publication_match("daily_laugh", post),
                         ("123", "2026-10-23"))
        self.assertEqual(runtime.history_publication_match("gonle", post),
                         ("123", "2026-10-24"))

    def test_missing_invalid_or_naive_meta_timestamp_remains_uncertain(self):
        for timestamp in (None, "invalid", "2026-10-24T00:30:00"):
            row = {"id": "123", "timestamp": timestamp}
            with self.subTest(timestamp=timestamp):
                with self.assertRaises(RuntimeError):
                    runtime.history_publication_match("film", row)
        with self.assertRaisesRegex(RuntimeError, "kimliği"):
            runtime.history_publication_match("film", {"id": "", "timestamp": "2026-10-24T00:30:00Z"})

    def test_plan_unique_caption_without_source_proof_preserves_original_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = {"schema": 1, "episode_days": {}, "entries": {
                "daily_laugh:facebook:video-old": {
                    "route": "daily_laugh", "platform": "facebook", "status": "uncertain",
                    "caption_hash": runtime.caption_key("A specific clip"),
                    "file": "video-old.mp4", "day": "2026-10-24",
                    "run_id": "111"
                }
            }}
            remote_post = {"id": "123456", "description": "A specific clip",
                           "created_time": "2026-10-24T00:30:00+03:00"}
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "222",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"daily_laugh": ("daily_laugh", "Daily Laugh Lab")}), \
                    patch.object(runtime, "FOLDERS", {"daily_laugh": "folder"}), \
                    patch.object(runtime, "restore", return_value=original), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Daily Laugh Lab", "page_token": "test"}]}), \
                    patch.object(runtime, "inventory", return_value={}), \
                    patch.object(runtime, "graph_rows", return_value=[remote_post]), \
                    patch.object(runtime, "target_count", return_value=0):
                runtime.plan()
            reconciled = json.loads((root / "state.json").read_text())["entries"]["daily_laugh:facebook:video-old"]
            self.assertEqual(reconciled["day"], "2026-10-24")
            self.assertEqual(reconciled["status"], "uncertain")
            self.assertEqual(reconciled["run_id"], "111")
            self.assertNotIn("post_id", reconciled)
            self.assertNotIn("reconciled_in_run_id", reconciled)
            self.assertNotIn("reconciliation_proof", reconciled)
            self.assertEqual(json.loads((root / "plan.json").read_text()), [])

    def test_plan_multiple_caption_matches_never_marks_uncertain_as_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = {"schema": 1, "episode_days": {}, "entries": {
                "film_second:facebook:clip": {
                    "route": "film_second", "platform": "facebook", "status": "uncertain",
                    "caption_hash": runtime.caption_key("Repeated title"),
                    "day": "2026-10-23", "run_id": "333"
                }
            }}
            remote_rows = [
                {"id": "111", "description": "Repeated title",
                 "created_time": "2026-10-24T01:00:00+03:00"},
                {"id": "222", "description": "Repeated title",
                 "created_time": "2026-10-24T02:00:00+03:00"},
            ]
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "444",
                                         "LEGACY_FILM_SECOND_ENABLED": "true",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"film_second": ("film", "Filmmagrasi")}), \
                    patch.object(runtime, "FOLDERS", {"film": "folder"}), \
                    patch.object(runtime, "restore", return_value=original), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Filmmagrasi", "page_token": "test"}]}), \
                    patch.object(runtime, "inventory", return_value={}), \
                    patch.object(runtime, "graph_rows", return_value=remote_rows), \
                    patch.object(runtime, "target_count", return_value=0):
                runtime.plan()
            entry = json.loads((root / "state.json").read_text())["entries"]["film_second:facebook:clip"]
            self.assertEqual(entry["status"], "uncertain")
            self.assertNotIn("post_id", entry)
            self.assertIn("multiple remote posts", (root / "report.md").read_text())

    def test_source_failure_records_ready_without_calling_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path, plan_path = Path(tmp) / "state.json", Path(tmp) / "plan.json"
            item = {"page": "ToonZone", "route": "toonzone", "id": "v", "name": "ep.mp4", "platforms": ["facebook"], "captions": {"facebook": "copy"}}
            runtime.save(state_path, {"entries": {"toonzone:facebook:v": {"status": "intent"}}})
            runtime.save(plan_path, [item])
            with patch.object(runtime, "STATE", state_path), patch.object(runtime, "PLAN", plan_path), patch.object(runtime, "load_meta_auth", return_value={"pages": [{"page_name": "ToonZone"}]}), patch.object(runtime, "download", side_effect=RuntimeError("download failed")):
                with self.assertRaises(SystemExit):
                    runtime.publish()
            self.assertEqual(json.loads(state_path.read_text())["entries"]["toonzone:facebook:v"]["status"], "ready")

    def test_enabled_quality_gate_blocks_both_platforms_before_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            item = {'page': 'Daily Laugh Lab', 'route': 'daily_laugh', 'id': 'v',
                    'name': '1.mp4', 'platforms': ['facebook', 'instagram'],
                    'captions': {'facebook': 'copy', 'instagram': 'copy'}}
            runtime.save(root / 'state.json', {'entries': {
                f'daily_laugh:{p}:v': {'status': 'intent'} for p in item['platforms']}})
            runtime.save(root / 'plan.json', [item])
            def download(source, path):
                path.write_bytes(b'1234ftypOK')
                return path
            with patch.dict(os.environ, {'MEDIA_QUALITY_ENABLED': 'true'}), \
                    patch.object(runtime, 'ROOT', root), \
                    patch.object(runtime, 'STATE', root / 'state.json'), \
                    patch.object(runtime, 'PLAN', root / 'plan.json'), \
                    patch.object(runtime, 'download', side_effect=download), \
                    patch.object(runtime, 'load_meta_auth', return_value={'pages': [{'page_name': 'Daily Laugh Lab'}]}), \
                    patch('media_quality.inspect_video', side_effect=RuntimeError('black_screen_samples')), \
                    patch.object(runtime, 'upload_facebook_reel') as fb, \
                    patch.object(runtime, 'upload_instagram_reel') as ig:
                with self.assertRaises(SystemExit):
                    runtime.publish()
            fb.assert_not_called()
            ig.assert_not_called()
            entries = json.loads((root / 'state.json').read_text())['entries']
            self.assertTrue(all(r['status'] == 'ready' for r in entries.values()))
            quality = json.loads((root / 'quality/v.json').read_text())
            self.assertEqual(quality['status'], 'held')
            self.assertEqual(quality['check_code'], 'black_screen_samples')

    def test_quality_failure_report_redacts_unrecognized_exception_details(self):
        from media_quality import safe_failure_code
        self.assertEqual(safe_failure_code(RuntimeError('silent_audio_samples')),
                         'silent_audio_samples')
        self.assertEqual(safe_failure_code(RuntimeError('private path /secret/video.mp4')),
                         'quality_check_failed')
        self.assertEqual(safe_failure_code(ValueError('private provider detail')),
                         'quality_check_failed')


    def test_daily_laugh_caption_collision_skips_old_and_plans_new_without_duplicate(self):
        """Old remote captions cannot lock out new unique clips or fabricate post IDs."""
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = {
                    "101.mp4": {"id": "id-101", "name": "101.mp4"},
                    "102.mp4": {"id": "id-102", "name": "102.mp4"},
                }
                remote = [{
                    "id": "111", "description": "Daily Laugh Lab · Video 101\n\nApproved comedy text",
                    "created_time": "2026-10-20T10:00:00Z",
                }]
                if duplicate:
                    remote.append({
                        "id": "222", "description": "Daily Laugh Lab · Video 101\n\nApproved comedy text",
                        "created_time": "2026-10-20T12:00:00Z",
                    })
                def captions(route, item, files, temp):
                    body = f"Daily Laugh Lab · Video {Path(item['name']).stem}\n\nApproved comedy text"
                    return {"facebook": body, "instagram": body}, "matching-txt"
                with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                             "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                        patch.object(runtime, "ROOT", root), \
                        patch.object(runtime, "STATE", root / "state.json"), \
                        patch.object(runtime, "PLAN", root / "plan.json"), \
                        patch.object(runtime, "ROUTES", {"daily_laugh": ("daily_laugh", "Daily Laugh Lab")}), \
                        patch.object(runtime, "FOLDERS", {"daily_laugh": "folder"}), \
                        patch.object(runtime, "restore", return_value={"schema": 1, "entries": {}, "episode_days": {}}), \
                        patch.object(runtime, "apply_verified_migration"), \
                        patch.object(runtime, "load_meta_auth",
                                     return_value={"pages": [{"page_name": "Daily Laugh Lab", "page_token": "test"}]}), \
                        patch.object(runtime, "inventory", return_value=source), \
                        patch.object(runtime, "graph_rows", return_value=remote), \
                        patch.object(runtime, "target_count", return_value=5), \
                        patch.object(runtime, "copies", side_effect=captions):
                    runtime.plan()
                planned = json.loads((root / "plan.json").read_text())
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]["name"], "102.mp4")
                self.assertEqual(planned[0]["platforms"], ["facebook"])
                state = json.loads((root / "state.json").read_text())["entries"]
                self.assertNotIn("daily_laugh:facebook:id-101", state)
                self.assertEqual(state["daily_laugh:facebook:id-102"]["status"], "intent")
                self.assertNotIn("post_id", state["daily_laugh:facebook:id-102"])
                summary = (root / "report.md").read_text()
                self.assertIn("SKIP Daily Laugh Lab 101.mp4 facebook", summary)
                self.assertIn("NEXT: 102.mp4", summary)

    def test_gonle_caption_collision_skips_old_and_plans_new_without_duplicate(self):
        """Old remote captions cannot lock out new unique clips or fabricate post IDs."""
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = {
                    "101.mp4": {"id": "id-101", "name": "101.mp4"},
                    "102.mp4": {"id": "id-102", "name": "102.mp4"},
                }
                remote = [{
                    "id": "111", "description": "Gönle Düşen · Video 101\n\nApproved comedy text",
                    "created_time": "2026-10-20T10:00:00Z",
                }]
                if duplicate:
                    remote.append({
                        "id": "222", "description": "Gönle Düşen · Video 101\n\nApproved comedy text",
                        "created_time": "2026-10-20T12:00:00Z",
                    })
                def captions(route, item, files, temp):
                    body = f"Gönle Düşen · Video {Path(item['name']).stem}\n\nApproved comedy text"
                    return {"facebook": body, "instagram": body}, "matching-txt"
                with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                             "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                        patch.object(runtime, "ROOT", root), \
                        patch.object(runtime, "STATE", root / "state.json"), \
                        patch.object(runtime, "PLAN", root / "plan.json"), \
                        patch.object(runtime, "ROUTES", {"gonle": ("gonle", "Gönle Düşen")}), \
                        patch.object(runtime, "FOLDERS", {"gonle": "folder"}), \
                        patch.object(runtime, "restore", return_value={"schema": 1, "entries": {}, "episode_days": {}}), \
                        patch.object(runtime, "apply_verified_migration"), \
                        patch.object(runtime, "load_meta_auth",
                                     return_value={"pages": [{"page_name": "Gönle Düşen", "page_token": "test"}]}), \
                        patch.object(runtime, "inventory", return_value=source), \
                        patch.object(runtime, "graph_rows", return_value=remote), \
                        patch.object(runtime, "target_count", return_value=5), \
                        patch.object(runtime, "copies", side_effect=captions):
                    runtime.plan()
                planned = json.loads((root / "plan.json").read_text())
                self.assertEqual(len(planned), 1)
                self.assertEqual(planned[0]["name"], "102.mp4")
                self.assertEqual(planned[0]["platforms"], ["facebook"])
                state = json.loads((root / "state.json").read_text())["entries"]
                self.assertNotIn("gonle:facebook:id-101", state)
                self.assertEqual(state["gonle:facebook:id-102"]["status"], "intent")
                self.assertNotIn("post_id", state["gonle:facebook:id-102"])
                summary = (root / "report.md").read_text()
                planned_caption = planned[0]["captions"]["facebook"]
                self.assertEqual(state["gonle:facebook:id-102"]["publish_caption"], planned_caption)
                self.assertEqual(state["gonle:facebook:id-102"]["caption_hash"], runtime.caption_key(planned_caption))
                self.assertIn("SKIP Gönle Düşen 101.mp4 facebook", summary)
                self.assertIn("NEXT: 102.mp4", summary)

    def test_film_uncertain_caption_cannot_be_accepted_as_source_proof(self):
        source = Path("public_link_runtime.py").read_text(encoding="utf-8")
        self.assertIn("HELD: Film caption candidate requires exact source evidence.", source)
        self.assertIn("HELD: unresolved Film source identity requires byte evidence.", source)

    def test_ordered_film_caption_collision_preserves_sequence(self):
        """Old remote captions cannot lock out new unique clips or fabricate post IDs."""
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = {
                    "101.mp4": {"id": "id-101", "name": "101.mp4"},
                    "102.mp4": {"id": "id-102", "name": "102.mp4"},
                }
                remote = [{
                    "id": "111", "description": "Filmmagrasi · Video 101\n\nApproved comedy text",
                    "created_time": "2026-10-20T10:00:00Z",
                }]
                if duplicate:
                    remote.append({
                        "id": "222", "description": "Filmmagrasi · Video 101\n\nApproved comedy text",
                        "created_time": "2026-10-20T12:00:00Z",
                    })
                def captions(route, item, files, temp):
                    body = f"Filmmagrasi · Video {Path(item['name']).stem}\n\nApproved comedy text"
                    return {"facebook": body, "instagram": body}, "matching-txt"
                with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                             "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                        patch.object(runtime, "ROOT", root), \
                        patch.object(runtime, "STATE", root / "state.json"), \
                        patch.object(runtime, "PLAN", root / "plan.json"), \
                        patch.object(runtime, "ROUTES", {"film_second": ("film", "Filmmagrasi")}), \
                        patch.object(runtime, "FOLDERS", {"film": "folder"}), \
                        patch.object(runtime, "restore", return_value={"schema": 1, "entries": {}, "episode_days": {}}), \
                        patch.object(runtime, "apply_verified_migration"), \
                        patch.object(runtime, "load_meta_auth",
                                     return_value={"pages": [{"page_name": "Filmmagrasi", "page_token": "test"}]}), \
                        patch.object(runtime, "inventory", return_value=source), \
                        patch.object(runtime, "graph_rows", return_value=remote), \
                        patch.object(runtime, "target_count", return_value=5), \
                        patch.object(runtime, "copies", side_effect=captions):
                    runtime.plan()
                planned = json.loads((root / "plan.json").read_text())
                self.assertEqual(planned, [])
                state = json.loads((root / "state.json").read_text())["entries"]
                self.assertEqual(state, {})
                self.assertIn("HELD:", (root / "report.md").read_text())

    def test_daily_laugh_instagram_collision_does_not_trigger_facebook_duplicate(self):
        """If IG has a matching unverified caption, skip the *whole* clip."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {
                "101.mp4": {"id": "id-101", "name": "101.mp4"},
                "102.mp4": {"id": "id-102", "name": "102.mp4"},
            }
            def captions(route, item, files, temp):
                body = f"Daily Laugh Lab · Video {Path(item['name']).stem}\n\nApproved comedy text"
                return {"facebook": body, "instagram": body}, "matching-txt"
            def history(page, platform):
                if platform == "instagram":
                    return [{"id": "111", "caption": "Daily Laugh Lab · Video 101\n\nApproved comedy text",
                             "timestamp": "2026-10-20T10:00:00Z"}]
                return []
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"daily_laugh": ("daily_laugh", "Daily Laugh Lab")}), \
                    patch.object(runtime, "FOLDERS", {"daily_laugh": "folder"}), \
                    patch.object(runtime, "restore", return_value={"schema": 1, "entries": {}, "episode_days": {}}), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Daily Laugh Lab", "page_token": "test", "instagram_id": "ig"}]}), \
                    patch.object(runtime, "inventory", return_value=source), \
                    patch.object(runtime, "graph_rows", side_effect=history), \
                    patch.object(runtime, "target_count", return_value=5), \
                    patch.object(runtime, "copies", side_effect=captions):
                runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual(len(planned), 1)
            self.assertEqual(planned[0]["name"], "102.mp4")
            self.assertEqual(set(planned[0]["platforms"]), {"facebook", "instagram"})
            state = json.loads((root / "state.json").read_text())["entries"]
            self.assertFalse(any(key.endswith(":id-101") for key in state))
            self.assertIn("SKIP Daily Laugh Lab 101.mp4 instagram", (root / "report.md").read_text())

    def test_gonle_instagram_collision_quarantines_both_platforms(self):
        """If IG has a matching unverified caption, skip the *whole* clip."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {
                "101.mp4": {"id": "id-101", "name": "101.mp4"},
                "102.mp4": {"id": "id-102", "name": "102.mp4"},
            }
            def captions(route, item, files, temp):
                body = f"Gönle Düşen · Video {Path(item['name']).stem}\n\nApproved comedy text"
                return {"facebook": body, "instagram": body}, "matching-txt"
            def history(page, platform):
                if platform == "instagram":
                    return [{"id": "111", "caption": "Gönle Düşen · Video 101\n\nApproved comedy text",
                             "timestamp": "2026-10-20T10:00:00Z"}]
                return []
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"gonle": ("gonle", "Gönle Düşen")}), \
                    patch.object(runtime, "FOLDERS", {"gonle": "folder"}), \
                    patch.object(runtime, "restore", return_value={"schema": 1, "entries": {}, "episode_days": {}}), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Gönle Düşen", "page_token": "test", "instagram_id": "ig"}]}), \
                    patch.object(runtime, "inventory", return_value=source), \
                    patch.object(runtime, "graph_rows", side_effect=history), \
                    patch.object(runtime, "target_count", return_value=5), \
                    patch.object(runtime, "copies", side_effect=captions):
                runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual(len(planned), 1)
            self.assertEqual(planned[0]["name"], "102.mp4")
            self.assertEqual(set(planned[0]["platforms"]), {"facebook", "instagram"})
            state = json.loads((root / "state.json").read_text())["entries"]
            self.assertFalse(any(key.endswith(":id-101") for key in state))
            self.assertIn("SKIP Gönle Düşen 101.mp4 instagram", (root / "report.md").read_text())

    def test_daily_laugh_existing_uncertain_intent_stays_held_on_duplicate_caption(self):
        """Do not evade an actual uncertain Meta POST by skipping its source."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "Daily Laugh Lab · Video 101\n\nApproved comedy text"
            original = {"schema": 1, "episode_days": {}, "entries": {
                "daily_laugh:facebook:id-101": {
                    "route": "daily_laugh", "platform": "facebook", "status": "uncertain",
                    "caption_hash": runtime.caption_key(body), "run_id": "111",
                    "file": "101.mp4", "day": "2026-10-20",
                }
            }}
            source = {
                "101.mp4": {"id": "id-101", "name": "101.mp4"},
                "102.mp4": {"id": "id-102", "name": "102.mp4"},
            }
            remote = [
                {"id": "111", "description": body, "created_time": "2026-10-20T10:00:00Z"},
                {"id": "222", "description": body, "created_time": "2026-10-20T12:00:00Z"},
            ]
            def captions(route, item, files, temp):
                caption = f"Daily Laugh Lab · Video {Path(item['name']).stem}\n\nApproved comedy text"
                return {"facebook": caption, "instagram": caption}, "matching-txt"
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"daily_laugh": ("daily_laugh", "Daily Laugh Lab")}), \
                    patch.object(runtime, "FOLDERS", {"daily_laugh": "folder"}), \
                    patch.object(runtime, "restore", return_value=original), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Daily Laugh Lab", "page_token": "test"}]}), \
                    patch.object(runtime, "inventory", return_value=source), \
                    patch.object(runtime, "graph_rows", return_value=remote), \
                    patch.object(runtime, "target_count", return_value=5), \
                    patch.object(runtime, "copies", side_effect=captions):
                runtime.plan()
            self.assertEqual(json.loads((root / "plan.json").read_text()), [])
            state = json.loads((root / "state.json").read_text())["entries"]
            self.assertEqual(state["daily_laugh:facebook:id-101"]["status"], "uncertain")
            self.assertNotIn("post_id", state["daily_laugh:facebook:id-101"])
            self.assertNotIn("daily_laugh:facebook:id-102", state)
            self.assertIn("HELD: multiple Meta posts share the same caption", (root / "report.md").read_text())

    def test_gonle_uncertain_source_stays_held_while_next_unique_is_planned(self):
        """Preserve the uncertain source; only a different unique source can advance."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "Gönle Düşen · Video 101\n\nApproved comedy text"
            original = {"schema": 1, "episode_days": {}, "entries": {
                "gonle:facebook:id-101": {
                    "route": "gonle", "platform": "facebook", "status": "uncertain",
                    "caption_hash": runtime.caption_key(body), "run_id": "111",
                    "file": "101.mp4", "day": "2026-10-20",
                }
            }}
            source = {
                "101.mp4": {"id": "id-101", "name": "101.mp4"},
                "102.mp4": {"id": "id-102", "name": "102.mp4"},
            }
            remote = [
                {"id": "111", "description": body, "created_time": "2026-10-20T10:00:00Z"},
                {"id": "222", "description": body, "created_time": "2026-10-20T12:00:00Z"},
            ]
            def captions(route, item, files, temp):
                caption = f"Gönle Düşen · Video {Path(item['name']).stem}\n\nApproved comedy text"
                return {"facebook": caption, "instagram": caption}, "matching-txt"
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "456",
                                         "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"gonle": ("gonle", "Gönle Düşen")}), \
                    patch.object(runtime, "FOLDERS", {"gonle": "folder"}), \
                    patch.object(runtime, "restore", return_value=original), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth",
                                 return_value={"pages": [{"page_name": "Gönle Düşen", "page_token": "test"}]}), \
                    patch.object(runtime, "inventory", return_value=source), \
                    patch.object(runtime, "graph_rows", return_value=remote), \
                    patch.object(runtime, "target_count", return_value=5), \
                    patch.object(runtime, "copies", side_effect=captions):
                runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual(len(planned), 1)
            self.assertEqual(planned[0]["name"], "102.mp4")
            state = json.loads((root / "state.json").read_text())["entries"]
            self.assertEqual(state["gonle:facebook:id-101"]["status"], "uncertain")
            self.assertNotIn("post_id", state["gonle:facebook:id-101"])
            self.assertEqual(state["gonle:facebook:id-102"]["status"], "intent")
            self.assertIn("SKIP Gönle Düşen 101.mp4", (root / "report.md").read_text())

    def test_saved_tagged_caption_stays_exact_on_ready_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = "Frozen caption #Approved"
            initial = {"schema": 1, "episode_days": {}, "entries": {
                "gonle:facebook:v1": {
                    "route": "gonle", "platform": "facebook", "status": "ready",
                    "caption_hash": runtime.caption_key(body), "publish_caption": body,
                    "file": "1.mp4", "day": "2026-10-20", "prepublish_retry_count": 1,
                }
            }}
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "456", "GITHUB_STEP_SUMMARY": str(root / "summary.md")}), \
                    patch.object(runtime, "ROOT", root), \
                    patch.object(runtime, "STATE", root / "state.json"), \
                    patch.object(runtime, "PLAN", root / "plan.json"), \
                    patch.object(runtime, "ROUTES", {"gonle": ("gonle", "Gönle Düşen")}), \
                    patch.object(runtime, "FOLDERS", {"gonle": "folder"}), \
                    patch.object(runtime, "restore", return_value=initial), \
                    patch.object(runtime, "apply_verified_migration"), \
                    patch.object(runtime, "load_meta_auth", return_value={"pages": [{"page_name": "Gönle Düşen", "page_token": "test"}]}), \
                    patch.object(runtime, "inventory", return_value={"1.mp4": {"id": "v1", "name": "1.mp4"}}), \
                    patch.object(runtime, "graph_rows", return_value=[]), \
                    patch.object(runtime, "target_count", return_value=5), \
                    patch.object(runtime, "copies", return_value=({"facebook": "changed TXT", "instagram": "changed TXT"}, "matching-txt")), \
                    patch.object(runtime, "prepare_caption", side_effect=AssertionError("Do not redecorate existing intent")):
                runtime.plan()
            planned = json.loads((root / "plan.json").read_text())
            self.assertEqual(planned[0]["captions"]["facebook"], body)
            entry = json.loads((root / "state.json").read_text())["entries"]["gonle:facebook:v1"]
            self.assertEqual(entry["caption_hash"], runtime.caption_key(body))
            self.assertEqual(entry["prepublish_retry_count"], 1)


class MalformedQuarantineProofTests(unittest.TestCase):
    def test_missing_or_malformed_failure_never_grants_quarantine(self):
        for failure in (None, "invalid", [], 400):
            self.assertFalse(runtime.quarantine_unordered_ig_source(
                "tarladaki", "instagram", {"name": "192.mp4"},
                {"failure": failure}, "hash"))


class OrderedRetrySequenceTests(unittest.TestCase):
    def test_successor_stays_blocked_until_retried_part_has_both_real_receipts(self):
        plans = [
            {"route": "film", "id": "part16", "name": "Part16.mp4",
             "platforms": ["facebook", "instagram"]},
            {"route": "film", "id": "part17", "name": "Part17.mp4",
             "platforms": ["facebook", "instagram"]},
        ]
        state = {"entries": {
            "film:facebook:part16": {"status": "done", "post_id": "fb-real", "file": "Part16.mp4"},
            "film:instagram:part16": {"status": "ready", "prepublish_retry_count": 8,
                                       "recovery_retry_not_before": "2999-01-01T00:00:00+00:00",
                                       "file": "Part16.mp4"},
        }}
        self.assertFalse(runtime.ordered_predecessors_confirmed(plans, 1, plans[1], state))
        state["entries"]["film:instagram:part16"].update(
            status="done", post_id="ig-real")
        self.assertTrue(runtime.ordered_predecessors_confirmed(plans, 1, plans[1], state))


if __name__ == "__main__":
    unittest.main()

