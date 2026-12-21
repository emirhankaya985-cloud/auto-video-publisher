import unittest
from archive_replay import (reserve_replay, is_reserved_replay, caption_collision_proof,
                            distinct_caption_source, proof_still_bound, capture_quarantine,
                            quarantined, replay_visual_safe, read_only_identity_report, OWNER_HOLD_IDS,
                            live_replay_safe)


class ArchiveReplayTests(unittest.TestCase):
    def make(self, route="tarladaki", count=3):
        self.route = route
        self.videos = [{"id": str(i), "name": f"{i}.mp4"} for i in range(count)]
        self.state = {"entries": {}}
        for i, item in enumerate(self.videos):
            for j, p in enumerate(("facebook", "instagram")):
                self.state["entries"][f"{route}:{p}:{item['id']}"] = dict(
                    route=route, platform=p, status="done", file=item["name"],
                    post_id=str(100+i*2+j), day="2026-01-01",
                    publication_run_id="99", publish_caption="caption", caption_hash="caption",
                    source_id=item["id"], source_sha256=f"{i+1:064x}",
                    published_at_utc=f"2026-01-01T{i//60:02d}:{i%60:02d}:00+00:00")
        self.history = {"facebook": [], "instagram": []}

    def reserve(self, day="2026-02-01", counts=None):
        return reserve_replay(self.state, self.route, "Page", self.videos,
                              list(self.history), counts or {}, 1, self.history,
                              day, "123", lambda x: x, lambda x: x["day"])

    def confirm(self, item, n):
        for p in item["platforms"]:
            row = self.state["entries"][f"{self.route}:{p}:{item['id']}"]
            row.update(status="done", post_id=str(n*10 + (p == "instagram")),
                       publication_run_id="123",
                       published_at_utc=f"{row['day']}T{n//60%24:02d}:{n%60:02d}:00+00:00")

    def test_100_100_100(self):
        from datetime import date, timedelta
        self.make(count=100)
        for i in range(300):
            day = (date(2026, 2, 1) + timedelta(days=i)).isoformat()
            item = self.reserve(day)
            self.assertEqual(item["id"], str(i % 100))
            self.assertTrue(is_reserved_replay(item, self.state, "123"))
            for p in item["platforms"]:
                row = self.state["entries"][f"tarladaki:{p}:{item['id']}"]
                self.assertEqual(row["archive_replay_cycle"], 2 + i // 100)
                self.assertEqual(row["source_sha256"], f"{i % 100 + 1:064x}")
            self.confirm(item, i+1000)
        self.assertEqual(len(self.state["archive_replay_receipts"]), 600)

    def test_entire_initial_catalog_required(self):
        self.make()
        self.state["entries"].pop("tarladaki:facebook:2")
        self.assertEqual(self.reserve()["platforms"], ["instagram"])

    def test_film_in_catalog_order(self):
        self.make("film")
        self.assertEqual(self.reserve()["id"], "0")

    def test_pending_and_same_day_protected(self):
        self.make()
        item = self.reserve()
        self.assertFalse(is_reserved_replay(item, self.state, "different"))
        self.assertIsNone(self.reserve())
        self.confirm(item, 1000)
        self.assertEqual(self.reserve()["id"], "1")

    def test_quota_and_frozen_routes(self):
        self.make()
        self.assertIsNone(self.reserve(counts={"facebook": 1, "instagram": 1}))
        self.make("toonzone")
        self.assertIsNone(self.reserve())

    def test_new_video_joins_current_round(self):
        self.make(count=2)
        self.confirm(self.reserve(), 1000)
        self.videos.append({"id":"2", "name":"2.mp4"})
        for p in self.history:
            self.state["entries"][f"tarladaki:{p}:2"] = dict(
                route="tarladaki", platform=p, status="done", file="2.mp4",
                post_id="300" if p=="facebook" else "301", day="2026-02-01",
                publication_run_id="124", publish_caption="caption", caption_hash="caption",
                source_id="2", source_sha256=f"{3:064x}")
        self.confirm(self.reserve("2026-02-02"), 1001)
        self.assertEqual(self.reserve("2026-02-03")["id"], "0")

    def test_replay_same_day_and_modified_bytes_blocked(self):
        self.make(count=2)
        item = self.reserve()
        self.confirm(item, 1000)
        second = self.reserve()
        self.confirm(second, 1001)
        self.assertIsNone(self.reserve())
        next_item = self.reserve("2026-02-02")
        self.assertTrue(is_reserved_replay(next_item, self.state, "123"))
        self.state["entries"]["tarladaki:facebook:0"]["source_sha256"] = "f" * 64
        self.assertFalse(is_reserved_replay(next_item, self.state, "123"))

    def test_duplicate_content_under_different_id_is_not_a_new_cycle_member(self):
        self.make(count=2)
        for p in self.history:
            self.state["entries"][f"tarladaki:{p}:1"]["source_sha256"] = f"{1:064x}"
        self.assertIsNone(self.reserve())

    def test_ambiguous_and_quarantined_source_never_rearmed(self):
        for status in ("uncertain", "intent", "held"):
            self.make(count=2)
            for p in self.history:
                self.state["entries"][f"tarladaki:{p}:0"]["status"] = status
            import copy
            before = copy.deepcopy(self.state["entries"])
            self.assertIsNone(self.reserve())
            self.assertEqual(self.state["entries"], before)

    def test_no_caption_only_replay(self):
        self.make(count=2)
        for row in self.state["entries"].values():
            row["reconciliation_proof"] = "unique_platform_history_caption"
        self.assertIsNone(self.reserve())

    def test_caption_collision_requires_every_real_receipt_and_distinct_content(self):
        self.make(count=2)
        a = {"version": 1, "duration_ms": 12000, "frames": ["aaaaaaaaaaaaaaaa"] * 3}
        b = {"version": 1, "duration_ms": 12000, "frames": ["5555555555555555"] * 3}
        for row in self.state["entries"].values():
            row["visual_fingerprint"] = a
        history = [{"id": "100", "description": "caption"}, {"id": "102", "caption": "caption"}]
        args = (self.state, "tarladaki", "facebook", "new", history, "caption", lambda x: x)
        proof = caption_collision_proof(*args)
        self.assertEqual(len(proof), 2)
        self.assertTrue(proof_still_bound(self.state, "tarladaki", "facebook", proof))
        self.assertTrue(distinct_caption_source(proof, "new", "f" * 64, b))
        self.assertFalse(distinct_caption_source(proof, "new", f"{1:064x}", b))
        self.assertFalse(distinct_caption_source(proof, "new", "f" * 64, a))
        self.assertFalse(distinct_caption_source(proof, "0", "f" * 64, b))
        history.append({"id": "999", "caption": "caption"})
        self.assertIsNone(caption_collision_proof(*args))
        history.pop()
        self.state["entries"]["tarladaki:facebook:0"]["status"] = "uncertain"
        self.assertFalse(proof_still_bound(self.state, "tarladaki", "facebook", proof))
        self.assertIsNone(caption_collision_proof(*args))
        self.assertIsNone(caption_collision_proof(
            self.state, "film", "facebook", "new", history, "caption", lambda x: x))

    def test_singleton_never_repeats_without_an_intervening_source(self):
        self.make(count=1)
        for day in ("2026-01-01", "2026-01-02", "2026-02-01", "2027-01-01"):
            self.assertIsNone(self.reserve(day))

    def test_persistent_hold_survives_resolution_and_other_platform(self):
        self.make(count=2)
        row = self.state["entries"]["tarladaki:instagram:0"]
        row.update(status="uncertain", run_id="old")
        capture_quarantine(self.state, "123")
        row.update(status="done")
        self.assertTrue(quarantined(self.state, "0"))
        self.assertTrue(quarantined(self.state, "alias", f"{1:064x}"))
        self.assertIsNone(self.reserve())
        self.assertEqual(len(OWNER_HOLD_IDS), 16)
        self.assertTrue(quarantined(self.state, next(iter(OWNER_HOLD_IDS))))

    def test_current_intent_not_permanently_held(self):
        self.make(count=2)
        item = self.reserve()
        capture_quarantine(self.state, "123")
        self.assertFalse(quarantined(self.state, item["id"]))

    def test_latest_fingerprint_and_missing_evidence(self):
        self.make(count=2)
        latest = self.state["entries"]["tarladaki:facebook:1"]
        a = {"version": 1, "duration_ms": 12000, "frames": ["aaaaaaaaaaaaaaaa"] * 3}
        b = {"version": 1, "duration_ms": 12000, "frames": ["5555555555555555"] * 3}
        self.assertFalse(replay_visual_safe(self.state, "tarladaki", "facebook", "0", f"{1:064x}", b))
        latest["visual_fingerprint"] = a
        self.assertTrue(replay_visual_safe(self.state, "tarladaki", "facebook", "0", f"{1:064x}", b))
        self.assertFalse(replay_visual_safe(self.state, "tarladaki", "facebook", "0", f"{1:064x}", a))
        self.assertFalse(replay_visual_safe(self.state, "tarladaki", "facebook", "1", f"{2:064x}", b))

    def test_legacy_audit_never_promotes_or_releases(self):
        import copy
        self.make(count=3)
        self.state["entries"]["tarladaki:facebook:1"].pop("source_sha256")
        self.state["entries"]["tarladaki:facebook:2"].update(status="held", failure={"safe_to_repost": False})
        capture_quarantine(self.state, "123")
        before = copy.deepcopy(self.state)
        result = read_only_identity_report(self.state, "tarladaki", "facebook",
                                           [{"id": "100"}, {"id": "102"}, {"id": "104"}])
        self.assertEqual(result, {"strong_live": 1, "strong_archived_only": 0, "weak": 1, "quarantined": 1})
        self.assertEqual(self.state, before)
        self.assertIsNone(self.reserve())

    def test_fresh_history_unknown_or_same_content_is_blocked(self):
        self.make(count=2)
        a = {"version": 1, "duration_ms": 12000, "frames": ["aaaaaaaaaaaaaaaa"] * 3}
        b = {"version": 1, "duration_ms": 12000, "frames": ["5555555555555555"] * 3}
        self.state["entries"]["tarladaki:facebook:1"]["visual_fingerprint"] = a
        history = [{"id": "102", "day": "2026-01-01", "time": 1}]
        def allowed():
            return live_replay_safe(self.state, "tarladaki", "facebook", "0", f"{1:064x}", b,
                                    history, "2026-02-01", lambda r: r["day"], lambda r: r["time"])
        self.assertTrue(allowed())
        history.append({"id": "999", "day": "2026-02-01", "time": 2})
        self.assertFalse(allowed())
        history[-1]["id"] = "100"
        self.assertFalse(allowed())

    def test_quarantine_survives_scoped_merge(self):
        from merge_account_states import merge_account_states
        self.make(count=2)
        self.state["schema"] = 1
        self.state["entries"]["tarladaki:instagram:0"].update(status="uncertain", run_id="old")
        capture_quarantine(self.state, "123")
        incoming = {"schema": 1, "entries": {}}
        merged = merge_account_states(self.state, {"tarladaki": incoming})
        self.assertTrue(quarantined(merged, "0"))
        self.assertTrue(quarantined(merged, "alias", f"{1:064x}"))


    def test_permanent_quarantine_excluded_not_counted_or_rearmed(self):
        from copy import deepcopy
        self.make(count=4)
        for p in self.history:
            self.state["entries"][f"tarladaki:{p}:0"].update(
                status="held", failure={"safe_to_repost": False})
        capture_quarantine(self.state, "123")
        held = {p: deepcopy(self.state["entries"][f"tarladaki:{p}:0"])
                for p in self.history}
        for index, expected in enumerate(("1", "2", "3", "1", "2", "3")):
            day = f"2026-02-{index+1:02d}"
            item = self.reserve(day)
            self.assertEqual(item["id"], expected)
            self.assertTrue(is_reserved_replay(item, self.state, "123"))
            for p in self.history:
                cycle = self.state["archive_replay_cycles"][f"tarladaki:{p}"]
                self.assertEqual(cycle["members"], ["1", "2", "3"])
                self.assertEqual(cycle["number"], 2+index//3)
                self.assertEqual(self.state["entries"][f"tarladaki:{p}:0"], held[p])
            self.confirm(item, 1000+index)

    def test_nonquarantined_missing_proof_still_blocks_replay(self):
        self.make(count=4)
        for p in self.history:
            self.state["entries"][f"tarladaki:{p}:0"].update(
                status="held", failure={"safe_to_repost": False})
            self.state["entries"][f"tarladaki:{p}:1"].pop("source_sha256")
        self.assertIsNone(self.reserve())

    def test_permanent_quarantine_exclusion_cannot_create_singleton_replay(self):
        self.make(count=3)
        for p in self.history:
            for i in ("0", "1"):
                self.state["entries"][f"tarladaki:{p}:{i}"].update(
                    status="held", failure={"safe_to_repost": False})
        self.assertIsNone(self.reserve())

if __name__ == "__main__":
    unittest.main()
