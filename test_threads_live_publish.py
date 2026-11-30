import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import threads_live_publish as live


class ThreadsNativeVideoTest(unittest.TestCase):
    def test_prepare_error_label_is_specific_without_exposing_exception_text(self):
        exc = RuntimeError("Threads yapılandırması eksik: PENGUEN_THREADS_ACCESS_TOKEN")
        self.assertEqual(live.error_label(exc), "threads_config_missing_access_token")
        private = RuntimeError("PRIVATE_TOKEN_VALUE")
        self.assertEqual(live.error_label(private), "RuntimeError")
        self.assertNotIn("PRIVATE_TOKEN_VALUE", live.error_label(private))

    def test_prepare_keeps_every_unconfigured_threads_route_disabled(self):
        history = {"schema": 1, "records": {}}
        with patch.dict(live.os.environ, {}, clear=True), \
             patch.object(live.archive, "restore", return_value=history), \
             patch.object(live, "restore_publication_state", return_value={}), \
             patch.object(live, "load_meta_auth", side_effect=AssertionError("disabled routes must not read Meta")), \
             patch.object(live.archive, "now_utc", return_value=datetime(2026, 11, 4, 16, tzinfo=timezone.utc)), \
             patch.object(live.archive, "save") as save, \
             patch.object(live, "account_config", side_effect=AssertionError("disabled routes must not load credentials")), \
             redirect_stdout(StringIO()):
            live.prepare("77")
        plan = save.call_args_list[-1].args[1]
        self.assertEqual(plan["plans"], [])
        self.assertEqual(set(plan["routes"].values()), {"route_or_rights_disabled"})

    def test_account_prepare_error_fails_after_healthy_reservation_is_published(self):
        plan = {"key": "healthy", "route": "gonle", "url": "https://a.fbcdn.net/v",
                "text": "Instagram: verified-source"}
        history = {"schema": 1, "records": {"healthy": {
            "route": "gonle", "intent_run_id": "77", "status": "reserved",
            "marker": "Instagram: verified-source"}}}
        data = {"run_id": "77", "plans": [plan], "routes": {
            "gonle": "reserved", "penguen": "read_http_401_code_190",
            "film": "no_new_eligible_video", "toonzone": "route_or_rights_disabled"}}
        with patch.dict(live.os.environ, {"THREADS_INTENT_ARCHIVED": "true"}), \
             patch.object(live.archive, "read", side_effect=[data, history]), \
             patch.object(live.archive, "validate", side_effect=lambda value: value), \
             patch.object(live.archive, "save"), patch.object(live, "account_config"), \
             patch.object(live, "publish", return_value={"post_id": "44", "permalink": "safe"}) as publish:
            self.assertEqual(live.execute("77"), 1)
        publish.assert_called_once()
        self.assertEqual(history["records"]["healthy"]["post_id"], "44")

    def test_no_new_source_is_a_valid_threads_noop(self):
        data = {"run_id": "77", "plans": [], "routes": {"film": "no_new_eligible_video"}}
        with patch.dict(live.os.environ, {"THREADS_INTENT_ARCHIVED": "true"}), \
             patch.object(live.archive, "read", side_effect=[data, {}]), \
             patch.object(live.archive, "validate", return_value={"records": {}}):
            self.assertEqual(live.execute("77"), 0)

    def setUp(self):
        self.now = datetime(2026, 11, 4, 16, tzinfo=timezone.utc)
        self.account = SimpleNamespace(username="film_magrasi", token="test")
        self.history = {"schema": 1, "records": {}}

    def video(self, identifier, offset):
        timestamp = self.now - timedelta(minutes=offset)
        return {"id": identifier, "media_type": "VIDEO", "timestamp": timestamp.isoformat(),
                "caption": "🎞️" * 400,
                "media_url": "https://drive.usercontent.google.com/download?id=clip",
                "permalink": f"https://www.instagram.com/reel/clip{identifier}/"}

    def test_first_run_uses_newest_owned_confirmed_video_and_stores_intent(self):
        rows = [self.video("101", 40), self.video("102", 30), self.video("103", 20)]
        state = {"entries": {
            f"film:instagram:drive{n}": {"route": "film", "platform": "instagram",
                                        "status": status, "post_id": n}
            for n, status in (("101", "done"), ("102", "done"), ("103", "intent"))}}
        candidates = live.sources("film", state, rows, self.now)
        with patch.object(live, "ready_media") as check:
            plan = live.choose("film", self.account, "1", candidates, self.history, [], "77", self.now)
        check.assert_called_once()
        intent = self.history["records"][plan["key"]]
        self.assertEqual(intent["instagram_id"], "102")
        self.assertEqual(intent["status"], "reserved")
        self.assertLessEqual(len(plan["text"].encode()), 500)
        self.assertNotIn("media_url", intent)

    def test_attempt_without_owned_receipt_stays_held(self):
        row = self.video("101", 15)
        candidates = [(live.archive.stamp(row["timestamp"]), "101", "drive", row)]
        with patch.object(live, "ready_media"):
            live.choose("film", self.account, "1", candidates, self.history, [], "77", self.now)
        with self.assertRaisesRegex(RuntimeError, "previous_threads_intent_unresolved"):
            live.choose("film", self.account, "1", candidates, self.history, [], "78", self.now)
        remote = {"id": "234", "text": live.caption_for(row), "media_type": "VIDEO",
                  "permalink": "https://www.threads.com/@film_magrasi/post/abc/"}
        self.assertIsNone(live.choose("film", self.account, "1", candidates, self.history, [remote], "79", self.now))
        self.assertEqual(next(iter(self.history["records"].values()))["post_id"], "234")

    def test_recovery_only_for_audited_prepublication_failure(self):
        row = self.video("101", 15)
        candidates = [(live.archive.stamp(row["timestamp"]), "101", "drive", row)]
        with patch.object(live, "ready_media", return_value=row["media_url"]):
            first = live.choose("film", self.account, "1", candidates, self.history, [], live.FIRST_PREPUBLISH_FAILURE, self.now)
            entry = self.history["records"][first["key"]]
            entry.update(status="attempted", failure="container_error")
            second = live.choose("film", self.account, "1", candidates, self.history, [], "78", self.now)
        self.assertEqual(first["key"], second["key"])
        self.assertEqual(self.history["records"][second["key"]]["initial_failed_run_id"], live.FIRST_PREPUBLISH_FAILURE)
        self.history["records"][second["key"]].update(status="attempted", failure="container_error")
        with self.assertRaisesRegex(RuntimeError, "previous_threads_intent_unresolved"):
            live.choose("film", self.account, "1", candidates, self.history, [], "79", self.now)

    def test_native_publish_verifies_returned_post_identity_and_exact_source(self):
        row = self.video("101", 5)
        plan = {"url": row["media_url"], "text": live.caption_for(row)}
        record = {"user_id": "12", "marker": "Instagram: " + row["permalink"]}
        remote = {"id": "44", "text": plan["text"], "media_type": "VIDEO",
                  "permalink": "https://www.threads.com/@film_magrasi/post/abc"}
        with patch.object(live, "profile", return_value="12"), patch.object(live.time, "sleep"), \
             patch.object(live, "graph", side_effect=[{"id": "33"}, {"status": "FINISHED"}, {"id": "44"}, remote]) as api:
            self.assertEqual(live.publish(plan, record, self.account)["post_id"], "44")
        self.assertEqual([c.args[1] for c in api.call_args_list], ["12/threads", "33", "12/threads_publish", "44"])

    def test_media_url_must_be_known_https_cdn(self):
        for value in ("https://cdninstagram.com.evil/a", "https://name@a.fbcdn.net/a", "http://a.fbcdn.net/a"):
            self.assertFalse(live.safe_media_url(value))
