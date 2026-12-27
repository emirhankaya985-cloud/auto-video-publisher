import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import youtube_growth_public as growth


NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)
CHANNEL = "UC" + "a" * 22
KEY = "fake_test_key"


def vid(n):
    return f"{n:011d}"


def video(n, channel=CHANNEL, age=10, views=100, duration="PT45S", privacy="public", live="none"):
    return {
        "id": vid(n), "snippet": {"channelId": channel,
        "publishedAt": (NOW - timedelta(days=age)).isoformat(), "liveBroadcastContent": live,
        "title": "unwanted title"}, "status": {"privacyStatus": privacy},
        "contentDetails": {"duration": duration}, "statistics": {"viewCount": str(views)},
    }


def fake_fetch(rows, calls):
    def fetch(endpoint, params, api_key):
        calls.append((endpoint, params))
        if endpoint == "channels":
            return {"items": [{"id": params["id"], "contentDetails": {"relatedPlaylists": {"uploads": "UUtest"}}}]}
        if endpoint == "playlistItems":
            return {"items": [{"contentDetails": {"videoId": row["id"]}} for row in rows],
                    "nextPageToken": "ignored"}
        if endpoint == "videos":
            return {"items": rows}
        raise AssertionError(endpoint)
    return fetch


class TestPublicResearch(unittest.TestCase):
    def run_research(self, rows, **kwargs):
        calls = []
        report = growth.public_research(api_key=KEY, channel_ids=[CHANNEL], now=NOW,
                                        fetch_json=fake_fetch(rows, calls), **kwargs)
        return report, calls

    def test_no_config_no_calls(self):
        fetch = unittest.mock.Mock(side_effect=AssertionError("unexpected call"))
        report = growth.public_research(api_key=None, channel_ids=[CHANNEL], fetch_json=fetch)
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["requests_attempted"], 0)
        fetch.assert_not_called()

    def test_invalid_config_no_calls(self):
        fetch = unittest.mock.Mock()
        for ids in ([CHANNEL]*2, ["invalid"], [f"UC{x*22}" for x in "abcde"]):
            result = growth.public_research(api_key=KEY, channel_ids=ids, fetch_json=fetch)
            self.assertEqual(result["status"], "invalid_configuration")
        fetch.assert_not_called()

    def test_age_normalized_peer_median_and_no_raw_content(self):
        rows = [video(i, age=i+9, views=(i+9)*10) for i in range(1, 6)]
        rows += [video(6, age=5, views=200)]
        report, calls = self.run_research(rows)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["requests_attempted"], 3)
        self.assertEqual([c[0] for c in calls], ["channels", "playlistItems", "videos"])
        self.assertEqual(report["candidate_count"], 1)
        candidate = report["candidates"][0]
        self.assertEqual(candidate["video_id"], vid(6))
        self.assertEqual(candidate["views_per_day_ratio_to_peer_median"], 4)
        self.assertEqual(candidate["peer_count"], 5)
        self.assertNotIn("unwanted title", json.dumps(report))
        self.assertNotIn(KEY, json.dumps(report))
        self.assertEqual(candidate["duration_bucket"], "1-60s")
        self.assertEqual(calls[1][1]["maxResults"], 50)

    def test_no_mixing_and_no_unverified_or_private(self):
        rows = [video(i) for i in range(1, 5)]
        rows += [video(5, channel="UC" + "z"*22),
                 video(6, privacy="unlisted"), video(7, live="live"),
                 video(8, duration="PT10M"), video(9, age=1), video(10, age=100),
                 video(11, views=999)]
        report, _ = self.run_research(rows)
        self.assertEqual(report["candidate_count"], 0)

    def test_duplicates_not_counted_as_peers(self):
        rows = [video(i) for i in range(1, 6)] + [video(1), video(7, views=900)]
        report, _ = self.run_research(rows)
        self.assertEqual(report["candidate_count"], 0)

    def test_budget_and_no_pagination(self):
        calls = []
        rows = [video(i) for i in range(1, 51)]
        report = growth.public_research(api_key=KEY, channel_ids=["UC"+x*22 for x in "abcd"],
                                        now=NOW, fetch_json=fake_fetch(rows, calls))
        self.assertEqual(report["requests_attempted"], 12)
        self.assertEqual(len(calls), 12)
        self.assertTrue(all("pageToken" not in p for _, p in calls))
        self.assertTrue(all(len(p.get("id", "").split(",")) <= 50 for _, p in calls))

    def test_error_redacts_secret_and_never_retries(self):
        fetch = unittest.mock.Mock(side_effect=RuntimeError(KEY + " private url"))
        report = growth.public_research(api_key=KEY, channel_ids=[CHANNEL], fetch_json=fetch, now=NOW)
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["requests_attempted"], 1)
        self.assertNotIn(KEY, json.dumps(report))

    def test_cli_no_credentials(self):
        with patch.dict("os.environ", {}, clear=True), patch("pathlib.Path.write_text") as write:
            result = growth.main()
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(write.call_args.args[0])["requests_attempted"], 0)


if __name__ == "__main__":
    unittest.main()
