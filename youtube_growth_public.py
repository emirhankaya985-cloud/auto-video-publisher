"""Optional bounded public-metadata research. Not publication evidence.

Only explicitly configured channels, official YouTube Data API v3 GET list
requests and no media, OAuth, writes, retries, pagination, or private metrics.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import re
from statistics import median
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_CHANNELS = 4
MAX_GETS = 12
MAX_VIDEOS = 50
MAX_BYTES = 512 * 1024
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}\Z")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,128}\Z")
DURATION = re.compile(r"P(?:(\d{1,4})D)?(?:T(?:(\d{1,4})H)?(?:(\d{1,4})M)?(?:(\d{1,4})S)?)?\Z")
ENDPOINTS = frozenset({"channels", "playlistItems", "videos"})
METHOD = "preliminary_same_channel_duration_bucket_lifetime_views_per_day"
LIMITATIONS = (
    "Duration is not verified Shorts/long-form classification.",
    "Lifetime views/day is an age-normalized proxy, not fixed-window views.",
    "Public metadata cannot establish CTR, retention, originality or permissions.",
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_json(endpoint, params, api_key):
    if endpoint not in ENDPOINTS:
        raise ValueError("endpoint_not_allowed")
    url = "https://www.googleapis.com/youtube/v3/" + endpoint + "?" + urlencode(params)
    request = Request(url, headers={"Accept": "application/json", "X-Goog-Api-Key": api_key},
                      method="GET")
    with build_opener(_NoRedirect()).open(request, timeout=12) as response:
        if response.status != 200:
            raise ValueError("unexpected_status")
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("response_too_large")
    return json.loads(raw)


def _valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _channel_ids(value):
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")] if value.strip() else []
    if not isinstance(value, (list, tuple)) or len(value) > MAX_CHANNELS:
        return None
    if any(not _valid(CHANNEL_ID, v) for v in value) or len(set(value)) != len(value):
        return None
    return list(value)


def _items(data):
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("unexpected_response")
    if len(data["items"]) > MAX_VIDEOS:
        raise ValueError("oversized_items")
    if any(not isinstance(item, dict) for item in data["items"]):
        raise ValueError("unexpected_item")
    return data["items"]


def _bucket(raw):
    if not isinstance(raw, str) or not (match := DURATION.fullmatch(raw)):
        return None
    d, h, m, s = (int(v or 0) for v in match.groups())
    seconds = d * 86400 + h * 3600 + m * 60 + s
    if seconds <= 0:
        return None
    if seconds <= 60:
        return "1-60s"
    if seconds <= 180:
        return "61-180s"
    if seconds <= 600:
        return "181-600s"
    return "over-600s"


def _sample(item, channel_id, eligible, now):
    ident = item.get("id")
    if not _valid(VIDEO_ID, ident) or ident not in eligible:
        return None
    sn, st, cd, stats = (item.get(part) for part in ("snippet", "status", "contentDetails", "statistics"))
    if not all(isinstance(part, dict) for part in (sn, st, cd, stats)):
        return None
    if (sn.get("channelId") != channel_id or sn.get("liveBroadcastContent") != "none"
            or st.get("privacyStatus") != "public"):
        return None
    bucket = _bucket(cd.get("duration"))
    if not bucket:
        return None
    raw_views = stats.get("viewCount")
    if not isinstance(raw_views, str) or not re.fullmatch(r"[0-9]{1,20}", raw_views):
        return None
    try:
        published = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
        if published.tzinfo is None:
            return None
        age_days = (now - published).total_seconds() / 86400
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    if not 2 <= age_days <= 90:
        return None
    return ident, bucket, age_days, int(raw_views) / age_days


def _candidates(channel_id, samples):
    groups = defaultdict(list)
    for sample in samples:
        groups[sample[1]].append(sample)
    result = []
    for bucket, group in groups.items():
        for ident, _, age_days, rate in group:
            peers = [peer[3] for peer in group if peer[0] != ident]
            if len(peers) < 5:
                continue
            baseline = median(peers)
            if baseline <= 0 or rate / baseline < 2:
                continue
            result.append({
                "channel_id": channel_id,
                "video_id": ident,
                "url": "https://www.youtube.com/watch?v=" + ident,
                "duration_bucket": bucket,
                "age_days": round(age_days, 2),
                "peer_count": len(peers),
                "views_per_day_ratio_to_peer_median": round(rate / baseline, 2),
                "evidence_status": "preliminary_not_publication_evidence",
            })
    return result


def public_research(*, api_key=None, channel_ids=None, now=None, fetch_json=None):
    """Run once with explicit config. Test injectable fetch_json(endpoint, params, api_key).

    No credentials are read from the environment; callers may supply separately
    authorized public-data API access. API errors are sanitized into reason codes.
    """
    report = {
        "status": "unavailable", "requests_attempted": 0,
        "channel_count": 0, "candidate_count": 0, "candidates": [],
        "reason_codes": [], "method": METHOD, "limitations": list(LIMITATIONS),
    }
    channels = _channel_ids(channel_ids) if channel_ids is not None else []
    if channels is None:
        report["status"] = "invalid_configuration"
        report["reason_codes"] = ["invalid_channel_ids"]
        return report
    if not channels or not isinstance(api_key, str) or not api_key.strip():
        report["reason_codes"] = ["explicit_key_and_channel_ids_required"]
        return report
    if len(api_key) > 256 or not re.fullmatch(r"[A-Za-z0-9_-]+", api_key):
        report["status"] = "invalid_configuration"
        report["reason_codes"] = ["invalid_key_format"]
        return report

    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        report["status"] = "invalid_configuration"
        report["reason_codes"] = ["timezone_aware_now_required"]
        return report
    fetch = fetch_json or _fetch_json
    report["status"] = "completed"

    def get(endpoint, params):
        if report["requests_attempted"] >= MAX_GETS:
            raise ValueError("request_budget_exhausted")
        report["requests_attempted"] += 1
        return _items(fetch(endpoint, params, api_key))

    all_candidates = []
    for channel_id in channels:
        try:
            matches = get("channels", {"id": channel_id, "part": "contentDetails",
                "fields": "items(id,contentDetails/relatedPlaylists/uploads)"})
            if len(matches) != 1 or matches[0].get("id") != channel_id:
                raise ValueError("channel_identity_unverified")
            playlist = matches[0]["contentDetails"]["relatedPlaylists"]["uploads"]
            if not _valid(PLAYLIST_ID, playlist):
                raise ValueError("uploads_unverified")
            rows = get("playlistItems", {"part": "contentDetails", "playlistId": playlist,
                "maxResults": MAX_VIDEOS, "fields": "items(contentDetails/videoId)"})
            ids = sorted({row["contentDetails"]["videoId"] for row in rows
                          if isinstance(row.get("contentDetails"), dict)
                          and _valid(VIDEO_ID, row["contentDetails"].get("videoId"))})
            if ids:
                videos = get("videos", {"part": "snippet,status,contentDetails,statistics",
                    "id": ",".join(ids),
                    "fields": "items(id,snippet(channelId,publishedAt,liveBroadcastContent),"
                              "status/privacyStatus,contentDetails/duration,statistics/viewCount)"})
                by_id = {}
                duplicates = set()
                for video in videos:
                    sample = _sample(video, channel_id, ids, now)
                    if sample:
                        if sample[0] in by_id:
                            duplicates.add(sample[0])
                        by_id[sample[0]] = sample
                all_candidates.extend(_candidates(channel_id, [v for ident, v in by_id.items()
                                                               if ident not in duplicates]))
            report["channel_count"] += 1
        except Exception:
            # Provider errors may include headers, user-controlled text, or URLs.
            # Never return/log that text or retry after a quota/network error.
            report["status"] = "partial" if report["channel_count"] else "unavailable"
            report["reason_codes"].append("public_api_or_identity_unavailable")
            break

    report["candidates"] = sorted(all_candidates,
        key=lambda c: (-c["views_per_day_ratio_to_peer_median"], c["video_id"]))[:10]
    report["candidate_count"] = len(report["candidates"])
    return report


def main():
    """Write sanitized daily research report; absence of config is not an error."""
    import os
    from pathlib import Path

    raw = os.getenv("YOUTUBE_GROWTH_COMPETITOR_CHANNELS", "")
    try:
        channels = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        channels = None
    if not isinstance(channels, list):
        channels = {}  # report invalid configuration; do not attempt API
    report = public_research(
        api_key=os.getenv("YOUTUBE_GROWTH_PUBLIC_API_KEY"), channel_ids=channels,
    )
    path = Path("link-runtime/youtube-growth-public-research.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("YouTube public research:", report["status"], "GET attempts:", report["requests_attempted"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
