import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from buffer_x_worker import CHANNEL_CONFIG, configured_channels, plan_artifacts


class BufferWorkerTests(unittest.TestCase):
    def test_health_refresh_does_not_accept_cached_connection_after_key_revocation(self):
        from buffer_x import BufferError
        from buffer_x_worker import channel_route_map
        store, client = Mock(), Mock()
        store.active_channels.return_value = [
            {"name": "Tarladaki Fasulye", "id": "x1", "organization_id": "org"}]
        client.discover_x_channels.side_effect = BufferError("api_key_invalid")
        with self.assertRaisesRegex(BufferError, "api_key_invalid"):
            channel_route_map(store, client, {"Tarladaki Fasulye": "x1"}, force_refresh=True)
        client.discover_x_channels.assert_called_once()
        store.sync_discovered_channels.assert_not_called()

    def test_normal_worker_keeps_cache_to_avoid_extra_api_quota(self):
        from buffer_x_worker import channel_route_map
        store, client = Mock(), Mock()
        store.active_channels.return_value = [
            {"name": "Tarladaki Fasulye", "id": "x1", "organization_id": "org"}]
        channels, _ = channel_route_map(store, client, {"Tarladaki Fasulye": "x1"})
        self.assertEqual(channels["tarladaki"]["id"], "x1")
        client.discover_x_channels.assert_not_called()

    def test_health_refresh_rejects_newly_disconnected_configured_channel(self):
        from buffer_x import BufferError
        from buffer_x_worker import channel_route_map
        store, client = Mock(), Mock()
        store.active_channels.return_value = [
            {"name": "Tarladaki Fasulye", "id": "x1", "organization_id": "org"}]
        client.discover_x_channels.return_value = [
            {"id": "x1", "organizationId": "org", "isDisconnected": True}]
        with self.assertRaisesRegex(BufferError, "configured_channel_unavailable"):
            channel_route_map(store, client, {"Tarladaki Fasulye": "x1"}, force_refresh=True)

    def test_health_refresh_accepts_current_matching_provider_channel(self):
        from buffer_x_worker import channel_route_map
        store, client = Mock(), Mock()
        store.active_channels.return_value = []
        fresh = {"id": "x1", "organizationId": "org", "isDisconnected": False, "isLocked": False}
        client.discover_x_channels.return_value = [fresh]
        channels, discovered = channel_route_map(
            store, client, {"Tarladaki Fasulye": "x1"}, force_refresh=True)
        self.assertEqual(channels["tarladaki"]["id"], "x1")
        self.assertEqual(discovered, [fresh])
        store.sync_discovered_channels.assert_called_once()

    def test_health_workflow_requests_fresh_provider_discovery(self):
        workflow = Path(".github/workflows/buffer_x_health.yml").read_text(encoding="utf-8")
        self.assertIn("BUFFER_X_FORCE_CONNECTION_CHECK: 'true'", workflow)

    def test_idle_five_minute_tick_never_calls_buffer_api(self):
        from buffer_x_worker import run
        with patch.dict("os.environ", {"BUFFER_API_KEY": "dummy", "DASHBOARD_DATABASE_URL": "dummy",
                                    "BUFFER_X_DURABLE_ONLY": "true"}, clear=True), \
             patch("buffer_x_worker.NeonBufferStore") as store, \
             patch("buffer_x_worker.BufferClient") as client:
            store.return_value.has_due_work.return_value = False
            self.assertEqual(run()["status"], "idle")
            client.assert_not_called()

    def test_configured_channel_mappings_enforce_free_plan_and_uniqueness(self):
        env = {"BUFFER_X_CHANNEL_ID_TARLADAKI": "x1",
               "BUFFER_X_CHANNEL_ID_FILM": "x2",
               "BUFFER_X_CHANNEL_ID_FILM_SAHNELERI": "x3"}
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(len(configured_channels()), 3)
        with patch.dict("os.environ", {**env, "BUFFER_X_CHANNEL_ID_DAILY_LAUGH": "x4"}, clear=True):
            with self.assertRaisesRegex(Exception, "free_channel_limit_exceeded"):
                configured_channels()
        with patch.dict("os.environ", {"BUFFER_X_CHANNEL_ID_FILM": "same",
                                       "BUFFER_X_CHANNEL_ID_DAILY_LAUGH": "same"}, clear=True):
            with self.assertRaisesRegex(Exception, "duplicate_channel_mapping"):
                configured_channels()

    def test_plan_reader_accepts_only_known_routes(self):
        import json
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "link-state-intent-film"
            folder.mkdir()
            (folder / "plan.json").write_text(json.dumps([
                {"route": "film", "id": "file-1"},
                {"route": "unknown", "id": "file-2"}]), encoding="utf-8")
            rows = plan_artifacts(Path(tmp))
        self.assertEqual([(scope, item["id"]) for scope, item in rows], [("film", "file-1")])

    def test_film_scenes_route_is_separate(self):
        self.assertIn("film_sahneleri", CHANNEL_CONFIG)
        self.assertEqual(CHANNEL_CONFIG["film_sahneleri"][1], "FILM_SAHNELERI")

    def test_frozen_toonzone_is_ignored(self):
        import json
        self.assertNotIn("toonzone", CHANNEL_CONFIG)
        with patch.dict("os.environ", {"BUFFER_X_CHANNEL_ID_TOONZONE": "old-channel"}, clear=True):
            self.assertEqual(configured_channels(), {})
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "link-state-intent-toonzone"
            folder.mkdir()
            (folder / "plan.json").write_text(json.dumps([{"route": "toonzone", "id": "old-file"}]))
            self.assertEqual(plan_artifacts(Path(tmp)), [])


if __name__ == "__main__":
    unittest.main()
