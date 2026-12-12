import json
import os
import re
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from googleapiclient.errors import HttpError

from cloud_omnichannel_publisher import (
    get_drive_client,
    GRAPH_API_VERSION,
    get_meta_page_info,
    get_youtube_client,
    SCOPES_YOUTUBE_CHANNEL_READ,
)
from analytics_archive import make_record, upsert_records, export_csv
from analytics_drive_store import get_or_create_archive_folder, download_history, save_history_and_csv
from analytics_github_history import restore_history
from publication_github_progress import restore_publication_state, ledger_progress
from meta_report_tables import ntfy_table, publication_telegram
from ntfy_notifications import MAX_NTFY_MESSAGE_BYTES, send_ntfy
from telegram_notifications import STATISTICS_KEYBOARD, send_telegram, telegram_configured
from ntfy_phone_report import compact_phone_report
from token_status_tracker import account_summary, build_inventory
from notification_dedup import mark_result, should_send
from engagement_health_report import (
    collect_report as collect_engagement_health_report,
    format_digest as format_engagement_health_digest,
    format_report as format_engagement_health_report,
    persist_artifact as persist_engagement_health_artifact,
)
from publisher_recovery import read_with_retry
from performance_history import counter, follower_changes
from views_comparison import ViewReport, build_comparison, load_history, telegram_tables, validate_collection, number


TZ = ZoneInfo("Europe/Istanbul")
META_TARGETS = (
    ("🌱 Tarladaki Fasulye", "Tarladaki Fasulye", "Facebook"),
    ("🌱 Tarladaki Fasulye", "Tarladaki Fasulye", "Instagram"),
    ("🐧 Beyinsiz Penguen", "Beyinsiz Penguen", "Facebook"),
    ("🐧 Beyinsiz Penguen", "Beyinsiz Penguen", "Instagram"),
    ("❤️ Gönle Düşen", "Gönle Düşen", "Facebook"),
    ("❤️ Gönle Düşen", "Gönle Düşen", "Instagram"),
    ("😂 Daily Laugh Lab", "Daily Laugh Lab", "Facebook"),
    ("😂 Daily Laugh Lab", "Daily Laugh Lab", "Instagram"),
    ("🎬 Film Mağarası", "Film Mağarası", "Facebook 1"),
    ("🎬 Film Mağarası", "Film Mağarası", "Instagram"),
    ("📺 ToonZone", "ToonZone", "Facebook"),
    ("📺 ToonZone", "ToonZone", "Instagram"),
)

YOUTUBE_TARGETS = (
    ("🌱 Tarladaki Fasulye", "TOKEN_CHANNEL1_JSON", "token_channel1.json", "UCrUF3mT4oF26JNBLcyKPcGQ", "YouTube"),
    ("🐧 Beyinsiz Penguen", "TOKEN_CHANNEL2_JSON", "token_channel2.json", "UCUG-NSyXpEt9PLt5RS4iumw", "YouTube"),
    ("❤️ Gönle Düşen", "TOKEN_GONLE_DUSEN_JSON", "token_gonle_dusen.json", "UCvSvo5WghuXqsjwLRmIz22g", "YouTube"),
    ("😂 Daily Laugh Lab", "TOKEN_DAILY_LAUGH_LAB_JSON", "token_daily_laugh_lab.json", "UCF4KwI3alXzlExviMFmmJAA", "YouTube"),
)

ACCOUNT_TARGETS = {
    "🌱 Tarladaki Fasulye": (5, "tarladaki", "DRIVE_FOLDER_ID", ("yt1", "fb", "ig")),
    "🐧 Beyinsiz Penguen": (5, "penguen", "DRIVE_FOLDER_ID", ("yt2", "fb", "ig")),
    "❤️ Gönle Düşen": (5, "gonle", "GONLE_DUSEN_DRIVE_FOLDER_ID", ("fb", "ig")),
    "😂 Daily Laugh Lab": (5, "daily_laugh", "DAILY_LAUGH_DRIVE_FOLDER_ID", ("fb", "ig", "yt_daily")),
    "🎬 Film Mağarası": (5, "film", "FILM_DRIVE_FOLDER_ID", ("fb_film_1", "ig")),
    "📺 ToonZone": (4, "toonzone", "TOONZONE_DRIVE_FOLDER_ID", ("fb", "ig")),
}

PLATFORM_SLOT_PROPERTY = {
    "yt1": "done_yt1_slot", "yt2": "done_yt2_slot", "yt_daily": "done_yt_daily_slot",
    "fb": "done_fb_slot", "fb_film_1": "done_fb_film_1_slot",
    "fb_film_2": "done_fb_film_2_slot", "ig": "done_ig_slot",
}
PLATFORM_FAILURE_SLOT_PROPERTY = {
    "yt1": "failure_slot_yt1", "yt2": "failure_slot_yt2",
    "yt_daily": "failure_slot_yt_daily", "fb": "failure_slot_fb",
    "fb_film_1": "failure_slot_fb_film_1", "fb_film_2": "failure_slot_fb_film_2",
    "ig": "failure_slot_ig",
}

def tr_number(value):
    """Render counts with Turkish thousands separators; never use K/M."""
    return f"{int(value):,}".replace(",", ".")


def safe_error(exc):
    if isinstance(exc, HttpError):
        status = getattr(getattr(exc, "resp", None), "status", "?")
        if status == 403:
            return "HTTP 403: istatistik okuma erişimi/yetkisi reddedildi"
        return f"HTTP {status}: API isteği reddedildi"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        return f"HTTP {status}: API isteği reddedildi"
    if isinstance(exc, requests.RequestException):
        return type(exc).__name__
    message = str(exc)
    if type(exc) is RuntimeError and message == "read_http_401_code_190":
        return "Threads HTTP 401 / kod 190: erişim tokenı reddedildi (süresi dolmuş veya iptal edilmiş olabilir); yeniden yetkilendirme kontrolü gerekli"
    message = re.sub(r"https?://[^\s\"'<>]+", "[URL gizlendi]", message, flags=re.IGNORECASE)
    for env_name in ("META_ACCESS_TOKEN", "THREADS_ACCESS_TOKEN", "NTFY_TOPIC_URL"):
        secret = os.getenv(env_name, "")
        if secret:
            message = message.replace(secret, "[gizli]")
    return f"{type(exc).__name__}: {message[:100]}"


def graph_get(path, token, **params):
    response = read_with_retry(requests.get,
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{path}",
        params={**params, "access_token": token},
        timeout=30, allow_redirects=False, graph_read=True, sleep=time.sleep,
    )
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise RuntimeError("Meta API yanıtı geçersiz")
    if not response.ok or payload.get("error"):
        error = payload.get("error") or {}
        code = error.get("code") if isinstance(error, dict) else None
        suffix = f" code={code}" if isinstance(code, int) else ""
        raise RuntimeError(f"Meta API HTTP {response.status_code}{suffix}")
    return payload


def graph_pages(path, token, **params):
    """Read all cursor pages; invalid 200 results must not count as zero views."""
    from urllib.parse import urlsplit

    response = read_with_retry(requests.get,
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{path}",
        params={**params, "access_token": token}, timeout=30,
        allow_redirects=False, graph_read=True, sleep=time.sleep,
    )
    seen_urls = set()
    for _ in range(100):
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise RuntimeError("Meta API sayfalama yanıtı geçersiz")
        if not response.ok or payload.get("error"):
            error = payload.get("error") or {}
            code = error.get("code") if isinstance(error, dict) else None
            suffix = f" code={code}" if isinstance(code, int) else ""
            raise RuntimeError(f"Meta API HTTP {response.status_code}{suffix}")
        data = payload.get("data")
        paging = payload.get("paging", {})
        if not isinstance(data, list) or not isinstance(paging, dict):
            raise RuntimeError("Meta API sayfalama verisi geçersiz")
        if any(not isinstance(row, dict) for row in data):
            raise RuntimeError("Meta API video kaydı geçersiz")
        yield from data
        next_url = paging.get("next")
        if not next_url:
            return
        if not isinstance(next_url, str):
            raise RuntimeError("Meta API sayfalama bağlantısı geçersiz")
        parts = urlsplit(next_url)
        if (parts.scheme != "https" or parts.hostname != "graph.facebook.com"
                or parts.username or parts.password or next_url in seen_urls):
            raise RuntimeError("Meta API sayfalama bağlantısı reddedildi")
        seen_urls.add(next_url)
        response = read_with_retry(requests.get, next_url, timeout=30,
                                   allow_redirects=False, graph_read=True, sleep=time.sleep)
    raise RuntimeError("Meta API sayfalama sınırı aşıldı")


def youtube_total(env_name, fallback, expected_channel_id=None):
    youtube = get_youtube_client(env_name, fallback, scopes=SCOPES_YOUTUBE_CHANNEL_READ)
    items = youtube.channels().list(part="snippet,statistics", mine=True).execute().get("items", [])
    if not items:
        raise RuntimeError("YouTube kanalı bulunamadı")
    item = items[0]
    if expected_channel_id and item.get("id") != expected_channel_id:
        raise RuntimeError("YouTube OAuth kanalı beklenen kanal ID'siyle eşleşmiyor")
    stats = item.get("statistics", {})
    return {
        "name": item.get("snippet", {}).get("title", "YouTube"),
        "views": int(stats.get("viewCount", 0)),
        "videos": int(stats.get("videoCount", 0)),
        "followers": int(stats.get("subscriberCount", 0)),
    }


def youtube_ids_from_drive(drive, folder_id, result_key):
    files = drive.files().list(
        q=f"'{folder_id}' in parents and trashed=false",
        fields="files(appProperties)", pageSize=1000,
    ).execute().get("files", [])
    ids = []
    for item in files:
        value = (item.get("appProperties") or {}).get(result_key, "")
        if "/shorts/" in value:
            ids.append(value.split("/shorts/", 1)[1].split("?", 1)[0])
    return sorted(set(ids))


def publication_counts(drive, folder_id, result_keys, day):
    """Count only confirmed result URLs. Date filtering is unavailable in appProperties."""
    if not drive or not folder_id:
        return None
    files = drive.files().list(
        q=f"'{folder_id}' in parents and trashed=false",
        fields="files(appProperties)", pageSize=1000,
    ).execute().get("files", [])
    total = 0
    for item in files:
        props = item.get("appProperties") or {}
        total += sum(1 for key in result_keys if props.get(key, "").startswith("http"))
    return total


def youtube_video_snapshot(env_name, fallback, expected_channel_id=None, *, on_subscribers=None):
    """Collect current per-video lifetime views for every item in the uploads playlist."""
    youtube = get_youtube_client(env_name, fallback, scopes=SCOPES_YOUTUBE_CHANNEL_READ)
    channels = youtube.channels().list(
        part="snippet,statistics,contentDetails", mine=True,
    ).execute().get("items", [])
    if len(channels) != 1:
        raise RuntimeError("YouTube OAuth hesabı için tek kanal doğrulanamadı")
    channel = channels[0]
    if expected_channel_id and channel.get("id") != expected_channel_id:
        raise RuntimeError("YouTube OAuth kanalı beklenen hesapla eşleşmiyor")
    if on_subscribers is not None:
        stats = channel.get("statistics") or {}
        if stats.get("hiddenSubscriberCount") is not True:
            on_subscribers(stats.get("subscriberCount"))
    upload_playlist = (
        channel.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    )
    if not upload_playlist:
        raise RuntimeError("YouTube yüklenen videolar listesi alınamadı")

    videos = {}
    page_token = None
    while True:
        page = youtube.playlistItems().list(
            part="contentDetails,snippet", playlistId=upload_playlist,
            maxResults=50, pageToken=page_token,
        ).execute()
        ids = [
            item.get("contentDetails", {}).get("videoId")
            for item in page.get("items", [])
        ]
        if any(not isinstance(video_id, str) or not video_id for video_id in ids):
            raise RuntimeError("YouTube uploads listesi eksik video kimlikleri içeriyor")
        if any(video_id in videos for video_id in ids) or len(set(ids)) != len(ids):
            raise RuntimeError("YouTube uploads listesinde yinelenen video kimlikleri var")
        published = {
            item.get("contentDetails", {}).get("videoId"):
                item.get("snippet", {}).get("publishedAt", "")
            for item in page.get("items", [])
        }
        for start in range(0, len(ids), 50):
            chunk = [video_id for video_id in ids[start:start + 50] if video_id]
            if not chunk:
                continue
            details = youtube.videos().list(
                part="statistics,snippet", id=",".join(chunk),
            ).execute().get("items", [])
            # A deleted, private, unsupported or inaccessible item can be
            # absent from videos.list even when playlistItems listed it.
            # Silently ignoring it would produce a false account total.
            response_ids = [item.get("id") for item in details]
            if len(details) != len(chunk) or set(response_ids) != set(chunk):
                raise RuntimeError("YouTube video istatistikleri eksik; toplam hesaplanmadı")
            for item in details:
                video_id = item["id"]
                views = (item.get("statistics") or {}).get("viewCount")
                if views is None:
                    raise RuntimeError("YouTube video görüntülenme alanı eksik")
                try:
                    views = int(views)
                except (ValueError, TypeError):
                    raise RuntimeError("YouTube video görüntülenme alanı geçersiz") from None
                if views < 0:
                    raise RuntimeError("YouTube video görüntülenme sayacı geçersiz")
                videos[video_id] = {
                    "views": views,
                    "published_at": (item.get("snippet") or {}).get("publishedAt") or published.get(video_id, ""),
                }
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    return videos, channel.get("snippet", {}).get("title", "YouTube")


def facebook_video_snapshot(page):
    """Collect video lifetime counters across every Page videos cursor page."""
    videos = {}
    for item in graph_pages(
        f"{page['page_id']}/videos", page["page_token"],
        fields="id,views,created_time", limit=100,
    ):
        video_id = item.get("id")
        if not isinstance(video_id, str) or not video_id or video_id in videos:
            raise RuntimeError("Facebook video kimliği eksik veya yinelenmiş")
        views = counter(item.get("views"))
        if views is None:
            raise RuntimeError("Facebook video views sayacı geçersiz")
        videos[video_id] = {
            "views": views,
            "published_at": item.get("created_time", ""),
        }
    # Graph's /videos `views` field can return near-zero values for a large
    # library of Reels even when the Page has a meaningful audience. Treat an
    # implausibly empty collection as unavailable, never as a real collapse.
    if len(videos) >= 50:
        nonzero = sum(item["views"] > 0 for item in videos.values())
        if nonzero <= max(2, len(videos) // 20) and sum(
            item["views"] for item in videos.values()
        ) < len(videos) // 10:
            raise RuntimeError("Facebook video views metriği tutarsız: çoğu video sıfır")
    return videos


def instagram_video_snapshot(page):
    """Collect lifetime view counters for all accessible professional video media."""
    ig_id = page.get("instagram_id")
    if not ig_id:
        raise RuntimeError("Instagram profesyonel hesabı bağlı değil")
    videos = {}
    for item in graph_pages(
        f"{ig_id}/media", page["page_token"],
        fields="id,media_type,media_product_type,timestamp", limit=100,
    ):
        if item.get("media_type") != "VIDEO":
            continue
        video_id = item.get("id")
        if not isinstance(video_id, str) or not video_id or video_id in videos:
            raise RuntimeError("Instagram video kimliği eksik veya yinelenmiş")
        insight = graph_get(f"{video_id}/insights", page["page_token"], metric="views")
        entries = insight.get("data", [])
        if not entries:
            raise RuntimeError("Instagram video views metriği erişilebilir değil")
        values = entries[0].get("values") or []
        value = entries[0].get("value")
        if value is None and values:
            value = values[0].get("value")
        value = counter(value)
        if value is None:
            raise RuntimeError("Instagram video views sayacı geçersiz")
        videos[video_id] = {"views": value, "published_at": item.get("timestamp", "")}
    return videos


def _local_date(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(TZ).date().isoformat()
    except (TypeError, ValueError):
        return None


def _threads_metric(response, name):
    for entry in response.get("data", []):
        if entry.get("name") != name:
            continue
        total = entry.get("total_value")
        if isinstance(total, dict):
            return counter(total.get("value"))
        values = entry.get("values") or []
        if len(values) == 1:
            return counter(values[0].get("value"))
    return None


THREADS_ENGAGEMENT_METRICS = ("likes", "replies", "reposts", "quotes", "shares")


def threads_video_snapshot(route, *, on_followers):
    from threads_live_publish import ID, THREADS, account_config, error_label, graph, profile, rows

    account = account_config(route)
    user_id = profile(account)
    try:
        insights = graph(THREADS, f"{user_id}/threads_insights", account.token,
                         metric="followers_count")
        on_followers(_threads_metric(insights, "followers_count"))
    except Exception as exc:
        print(f"{route} / Threads followers: {error_label(exc)}")

    videos = {}
    for post in rows(THREADS, f"{user_id}/threads", account.token, "id,media_type,timestamp"):
        if post.get("media_type") != "VIDEO":
            continue
        post_id = str(post.get("id", ""))
        if not ID.fullmatch(post_id) or post_id in videos:
            raise RuntimeError("threads_invalid_video_id")
        insights = graph(THREADS, f"{post_id}/insights", account.token, metric="views")
        views = _threads_metric(insights, "views")
        if views is None:
            raise RuntimeError("threads_video_views_unavailable")
        # Optional engagement failure must never erase independently verified views.
        engagement = {metric: None for metric in THREADS_ENGAGEMENT_METRICS}
        try:
            result = graph(THREADS, f"{post_id}/insights", account.token,
                           metric=",".join(THREADS_ENGAGEMENT_METRICS))
            engagement = {metric: _threads_metric(result, metric)
                          for metric in THREADS_ENGAGEMENT_METRICS}
        except Exception as exc:
            print(f"{route} / Threads engagement: {error_label(exc)}")
            # An unsupported optional metric must not mask the supported
            # ones. Only an explicit invalid-parameter GET gets bounded
            # per-metric fallback; auth/rate/transport failures do not fan out.
            if getattr(exc, "status", None) == 400 and getattr(exc, "code", None) == 100:
                for metric in THREADS_ENGAGEMENT_METRICS:
                    try:
                        result = graph(THREADS, f"{post_id}/insights", account.token, metric=metric)
                        engagement[metric] = _threads_metric(result, metric)
                    except Exception:
                        pass
        videos[post_id] = {"views": views, "published_at": post.get("timestamp"),
                           "engagement": engagement}
    return videos


def _collect_snapshot(now, *, report_day=None):
    snapshot, records, errors = {}, [], []
    measured_at = now.astimezone(TZ).isoformat(timespec="seconds")
    # Keep actual measurement timestamp, but file a delayed scheduled run
    # under the scheduled local reporting day, not the next calendar day.
    period = (report_day or now.astimezone(TZ).date()).isoformat()

    def save_platform(account, platform, data, source_api, error=None):
        snapshot[(account, platform)] = data
        records.append(make_record(
            measured_at=measured_at, timezone="Europe/Istanbul", account=account,
            platform=platform, entity_type="account", entity_id=account,
            metric="snapshot_status", value=len(data) if data is not None else None,
            unit="videos", period=period, source_api=source_api,
            source_metric="video_view_count", status="error" if error else "ok",
        ))
        if data is None:
            errors.append(f"{account} / {platform}: {safe_error(error) if error else 'veri alınamadı'}")
            return
        records.append(make_record(
            measured_at=measured_at, timezone="Europe/Istanbul", account=account,
            platform=platform, entity_type="account", entity_id=account,
            metric="lifetime_views", value=sum(x["views"] for x in data.values()),
            unit="views", period=period, source_api=source_api,
            source_metric="sum(video views)", status="ok",
        ))
        for video_id, item in data.items():
            records.append(make_record(
                measured_at=measured_at, timezone="Europe/Istanbul", account=account,
                platform=platform, entity_type="video", entity_id=video_id,
                published_at=item.get("published_at"), metric="view_count",
                value=item["views"], unit="views", period=period,
                source_api=source_api, source_metric="views", status="ok",
            ))

        if platform == "Threads":
            for metric in THREADS_ENGAGEMENT_METRICS:
                values = [counter(item.get("engagement", {}).get(metric)) for item in data.values()]
                # Empty, successfully enumerated feed is a measured zero. A
                # missing field on any returned post makes the sum unavailable.
                value = sum(values) if all(v is not None for v in values) else None
                records.append(make_record(
                    measured_at=measured_at, timezone="Europe/Istanbul", account=account,
                    platform=platform, entity_type="account", entity_id=account,
                    metric=metric, value=value, unit="count", period=period,
                    source_api="threads.graph.post.insights", source_metric=f"sum(video {metric})",
                    status="ok" if value is not None else "unavailable"))

    def save_followers(account, platform, value, source, metric):
        value = counter(value)
        records.append(make_record(
            measured_at=measured_at, timezone="Europe/Istanbul", account=account,
            platform=platform, entity_type="account", entity_id=account, metric="followers",
            value=value, unit="count", period=period, source_api=source, source_metric=metric,
            status="ok" if value is not None else "unavailable",
        ))

    multiplatform = os.getenv("MULTIPLATFORM_STATS_ENABLED") == "true"
    for account, page_name, platform in META_TARGETS:
        api = "meta.graph.video.views" if platform.startswith("Facebook") else "meta.graph.ig_media_insights.views"
        try:
            page = get_meta_page_info(page_name)
            data = facebook_video_snapshot(page) if platform.startswith("Facebook") else instagram_video_snapshot(page)
            save_platform(account, platform, data, api)
        except Exception as exc:
            save_platform(account, platform, None, api, exc)

    for account, env_name, fallback, expected_id, platform in YOUTUBE_TARGETS:
        if os.getenv("META_ONLY_REPORTING", "").lower() == "true":
            continue
        api = "youtube.data.v3.videos.statistics.viewCount"
        if not os.environ.get(env_name, "").strip() and not Path(fallback).exists():
            save_platform(account, platform, None, api, RuntimeError("YouTube OAuth ayarı bulunamadı"))
            continue
        try:
            if multiplatform:
                data, _channel_title = youtube_video_snapshot(
                    env_name, fallback, expected_id,
                    on_subscribers=lambda value: save_followers(
                        account, platform, value, "youtube.data.v3", "subscriberCount"),
                )
            else:
                data, _channel_title = youtube_video_snapshot(env_name, fallback, expected_id)
            save_platform(account, platform, data, api)
        except Exception as exc:
            save_platform(account, platform, None, api, exc)
    if multiplatform:
        from threads_live_publish import error_label
        for account, (_target, route, _folder, _keys) in ACCOUNT_TARGETS.items():
            api = "threads.graph.post.insights.views"
            try:
                data = threads_video_snapshot(
                    route, on_followers=lambda value: save_followers(
                        account, "Threads", value, "threads.graph", "followers_count"),
                )
                save_platform(account, "Threads", data, api)
            except Exception as exc:
                save_platform(account, "Threads", None, api, RuntimeError(error_label(exc)))
    return snapshot, records, errors


def _read_day_records(path, day):
    result = {}
    if not Path(path).exists():
        return result
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("period") == day:
                result[(record.get("account"), record.get("platform"), record.get("entity_type"),
                        record.get("entity_id"), record.get("metric"))] = record
    return result


def _last_verified_account_metrics(path, *, before_day=None):
    """Read only genuinely successful archived account metrics, never missing-as-zero.

    Stale values are not current totals. Exclude the current report day to avoid
    presenting a potentially incomplete fresh inventory as verified history.
    """
    latest = {}
    source = Path(path)
    if not source.exists():
        return latest
    with source.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(row, dict) or row.get("entity_type") != "account" or row.get("status") != "ok":
                continue
            metric = row.get("metric")
            if metric not in {"lifetime_views", "followers", *THREADS_ENGAGEMENT_METRICS}:
                continue
            period = row.get("period")
            if not isinstance(period, str):
                continue
            try:
                datetime.strptime(period, "%Y-%m-%d")
                measured = datetime.fromisoformat(str(row.get("measured_at", "")).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if measured.tzinfo is None or (before_day and period >= before_day):
                continue
            value = counter(row.get("value"))
            if value is None or value < 0:
                continue
            key = (row.get("account"), row.get("platform"), metric)
            if not all(isinstance(x, str) and x for x in key):
                continue
            if key not in latest or measured > latest[key][1]:
                latest[key] = (value, measured)
    return latest


def _last_verified_text(metrics, account, platform, metric):
    reading = metrics.get((account, platform, metric))
    if reading is None:
        return None
    value, measured = reading
    return f"{tr_number(value)} ({measured.astimezone(TZ):%d.%m.%Y %H:%M} TRT; güncel değil)"


def _platform_totals(snapshot, previous, account, platform, today):
    current = snapshot.get((account, platform))
    total = sum(x["views"] for x in current.values()) if current is not None else None
    previous_status = previous.get((account, platform, "account", account, "snapshot_status"))
    if current is None or not previous_status or previous_status.get("status") != "ok":
        return total, None
    old_videos = {
        entity_id: row for (owner, old_platform, entity_type, entity_id, metric), row in previous.items()
        if owner == account and old_platform == platform and entity_type == "video" and metric == "view_count"
    }
    # An API response that silently omitted previously visible videos cannot
    # support a reliable all-time sum or daily gain. Keep both unavailable.
    if set(old_videos) - set(current):
        return None, None
    # An archive may contain a succeeded account marker but not all of its
    # video records (partial write / legacy corruption). Never use incomplete
    # baselines to compute daily growth.
    expected = previous_status.get("value")
    if expected is None or str(expected) != str(len(old_videos)):
        return total, None
    delta = 0
    for video_id, item in current.items():
        old = old_videos.get(video_id)
        if old:
            if old.get("value") is None or old.get("status", "ok") != "ok":
                return total, None
            try:
                change = int(item["views"]) - int(old["value"])
            except (TypeError, ValueError):
                return total, None
            if change < 0:
                return total, None
            delta += change
        elif _local_date(item.get("published_at")) == today:
            delta += int(item["views"])
        else:
            return total, None
    return total, delta


def _daily_delta_text(total, delta, prior, *, delayed=False):
    if delayed and total is not None:
        return "N/A (gecikmeli ölçüm)"
    if delta is not None:
        return f"+{tr_number(delta)}"
    if total is None or (prior and prior.get("status") != "ok"):
        return "⚠️ Veri alınamadı"
    if not prior:
        return "N/A (ilk ölçüm)"
    return "N/A (karşılaştırılamıyor)"


def publication_progress(drive, account, day):
    target, route, folder_env, keys = ACCOUNT_TARGETS[account]
    # Historical progress must not falsely demand 8 videos on old 5-slot days.
    if route == "daily_laugh" and day < "2026-10-20":
        target = 5
    folder_id = os.environ.get(folder_env, "").strip()
    if route == "film" and not folder_id:
        folder_id = "1NvEuGQ83BmCMrzdK6ziI1nC_0zzshqJW"
    if route == "toonzone" and not folder_id:
        folder_id = "14ee4AnUdf03dYUAdtfpHa-E9Zxyh4UZF"
    if not drive or not folder_id:
        return None
    files, page_token = [], None
    while True:
        response = drive.files().list(
            q=f"'{folder_id}' in parents and trashed=false", pageSize=1000,
            pageToken=page_token, fields="nextPageToken,files(id,mimeType,appProperties)",
        ).execute()
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    completed = posts = failures = 0
    platforms = {key: {"success": 0, "failure": 0, "latest_slot": None, "latest_status": "N/A"}
                 for key in keys}
    for item in files:
        if item.get("mimeType") != "video/mp4":
            continue
        props = item.get("appProperties") or {}
        successes = 0
        for key in keys:
            slot = props.get(PLATFORM_SLOT_PROPERTY[key], "")
            if slot and f"-{route}" in slot:
                if slot.startswith(day):
                    successes += 1
                    platforms[key]["success"] += 1
                if (not platforms[key]["latest_slot"] or slot > platforms[key]["latest_slot"]
                        or (slot == platforms[key]["latest_slot"]
                            and platforms[key]["latest_status"] != "başarılı")):
                    platforms[key].update(latest_slot=slot, latest_status="başarılı")
            failure_slot = props.get(PLATFORM_FAILURE_SLOT_PROPERTY.get(key, ""), "")
            if failure_slot and f"-{route}" in failure_slot:
                if failure_slot.startswith(day):
                    platforms[key]["failure"] += 1
                if (not platforms[key]["latest_slot"] or failure_slot > platforms[key]["latest_slot"]
                        or (failure_slot == platforms[key]["latest_slot"]
                            and platforms[key]["latest_status"] != "başarılı")):
                    platforms[key].update(latest_slot=failure_slot, latest_status="başarısız / belirsiz")
            intent_slot = props.get({
                "yt1": "intent_yt1_slot", "yt2": "intent_yt2_slot", "yt_daily": "intent_yt_daily_slot",
                "fb": "intent_fb_slot", "fb_film_1": "intent_fb_film_1_slot",
                "fb_film_2": "intent_fb_film_2_slot", "ig": "intent_ig_slot",
            }[key], "")
            if intent_slot and f"-{route}" in intent_slot:
                if (not platforms[key]["latest_slot"] or intent_slot > platforms[key]["latest_slot"]
                        or (intent_slot == platforms[key]["latest_slot"]
                            and platforms[key]["latest_status"] != "başarılı")):
                    platforms[key].update(latest_slot=intent_slot, latest_status="sonuç belirsiz")
        posts += successes
        completed += int(successes == len(keys))
        failed = props.get("failed_route_slot", "")
        failures += int(failed.startswith(day) and f"-{route}" in failed)
    return {"target": target, "completed": completed, "posts": posts,
            "expected_posts": target * len(keys), "failures": failures, "platforms": platforms}


def resolve_report_day(now, *, event_name=None):
    """Honor the intended 23:15 TRT day when GitHub schedule starts late.

    GitHub cron runs at 20:15 UTC. If runner starts just after local midnight,
    it must not silently relabel the previous nightly report as the next day.
    Manual dispatch always reports the actual day.
    """
    event = os.getenv("GITHUB_EVENT_NAME", "") if event_name is None else event_name
    local = now.astimezone(TZ)
    if event == "schedule" and 0 <= local.hour < 6:
        return local.date() - timedelta(days=1)
    return local.date()


def build_report(now=None):
    now = now or datetime.now(TZ)
    now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    report_day = resolve_report_day(now)
    delayed = report_day != now.date()
    today = report_day.isoformat()
    yesterday = (report_day - timedelta(days=1)).isoformat()
    errors, drive, archive_folder = [], None, None
    history_read_ok = False
    meta_only = os.getenv("META_ONLY_REPORTING", "").lower() == "true"
    with tempfile.TemporaryDirectory(prefix="daily-analytics-") as temp:
        history_path = Path(temp) / "daily_video_views.jsonl"
        csv_path = Path(temp) / "daily_video_views.csv"
        try:
            if meta_only:
                history_result = restore_history(history_path)
                history_read_ok = True
                if history_result["status"] == "first_snapshot":
                    errors.append("GitHub geçmişinde önceki ölçüm yok; günlük artış ilk gün N/A.")
            else:
                drive = get_drive_client()
                archive_folder = get_or_create_archive_folder(drive)
                download_history(drive, archive_folder, history_path)
                history_read_ok = True
        except Exception as exc:
            errors.append(f"Kalıcı geçmiş: {safe_error(exc)}")
        previous = _read_day_records(history_path, yesterday)
        snapshot, records, collection_errors = (
            _collect_snapshot(now, report_day=report_day) if delayed
            else _collect_snapshot(now)
        )
        errors.extend(collection_errors)
        if os.getenv('ENGAGEMENT_HISTORY_ENABLED', 'false').lower() == 'true':
            from performance_history import collect_engagement
            engagement, engagement_errors = collect_engagement(
                META_TARGETS, get_meta_page_info, graph_get, graph_pages,
                measured_at=now.isoformat(timespec='seconds'), period=today)
            records.extend(engagement)
            # Engagement is independent of view collection. Missing optional
            # fields must not erase valid history or trigger video retries.
            evidence = Path('link-runtime/engagement-collection.json')
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps({
                'period': today, 'records': len(engagement),
                'unavailable_records': sum(r['status'] != 'ok' for r in engagement),
                'errors': engagement_errors,
                'followers': follower_changes(engagement, previous),
            }, ensure_ascii=False, indent=2), encoding='utf-8')
        archive_saved = False
        if meta_only and history_read_ok:
            try:
                upsert_records(history_path, records, preserve_success_on_failure=True)
                artifact_path = Path(os.getenv("META_REPORT_ARTIFACT_PATH",
                                                   "link-runtime/daily_video_views.jsonl"))
                artifact_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(history_path, artifact_path)
                archive_saved = True
            except Exception as exc:
                errors.append(f"GitHub artifact geçmişi hazırlanamadı: {safe_error(exc)}")
        elif drive and archive_folder and history_read_ok:
            try:
                upsert_records(history_path, records, preserve_success_on_failure=True)
                export_csv(history_path, csv_path)
                save_history_and_csv(drive, archive_folder, history_path, csv_path)
                archive_saved = True
            except Exception as exc:
                errors.append(f"Geçmiş Drive'a kaydedilemedi: {safe_error(exc)}")
        elif drive and archive_folder:
            errors.append("Geçmiş okunamadığı için Drive arşivi korunuyor; üzerine yazılmadı.")

        # Only archive-backed, previously measured values may be shown as stale.
        # They are never included in today's aggregate or growth calculations.
        last_verified = (_last_verified_account_metrics(history_path, before_day=today)
                         if history_read_ok else {})
        publication_state = None
        if meta_only:
            try:
                publication_state = restore_publication_state()
            except Exception as exc:
                errors.append(f"GitHub yayın sayacı: {safe_error(exc)}")
        report_accounts = {}
        for account, (target, route, _folder, _keys) in ACCOUNT_TARGETS.items():
            platform_names = {p for owner, _page, p in META_TARGETS if owner == account}
            platform_names.update(platform for owner, platform in snapshot if owner == account)
            platforms = {p: _platform_totals(snapshot, previous, account, p, today) for p in sorted(platform_names)}
            if delayed:
                # A post-midnight API sample can include views earned after
                # midnight. Preserve its lifetime counts, but daily gained
                # views are not a valid period-specific measurement.
                platforms = {p: (total, None) for p, (total, _delta) in platforms.items()}
            try:
                progress = (ledger_progress(publication_state, route, today, target)
                            if meta_only and publication_state is not None
                            else None if meta_only
                            else publication_progress(drive, account, today))
            except Exception as exc:
                errors.append(f"{account} yayın sayacı: {safe_error(exc)}")
                progress = None
            report_accounts[account] = (target, route, platforms, progress)

        if meta_only and publication_state is not None:
            evidence = Path("link-runtime/publication_progress.json")
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(json.dumps({"day": today, "scope": "Meta ledger",
                "accounts": {account: value[3] for account, value in report_accounts.items()}},
                ensure_ascii=False, indent=2), encoding="utf-8")

        rows = [f"🌙 GÜNLÜK SOSYAL MEDYA RAPORU — {report_day:%d.%m.%Y}",
                f"🕒 Ölçüm: {now:%d.%m.%Y %H:%M} TRT",
                ("📊 Kapsam: Meta + Threads video sayaçları; YouTube ölçülmedi."
                 if os.getenv("MULTIPLATFORM_STATS_ENABLED") == "true" else
                 "📊 Kapsam: Meta video sayaçları (Facebook/Instagram); YouTube ölçülmedi.")
                if meta_only else "📊 Kapsam: Erişilebilir platform video ve Threads video gönderisi sayaçları.",
                "⚠️ Genel toplamlar erişilebilen videoların toplamıdır; tüm içerik türleri veya tüm geçmiş garanti edilmez.", ""]
        try:
            from instagram_source_report import daily_source_report, format_daily_source_report
            instagram_sources = daily_source_report(report_day)
            instagram_sources_text = format_daily_source_report(instagram_sources)
        except Exception:
            instagram_sources = {"day": today, "status": "unavailable",
                                 "neon_status": "error", "routes": {},
                                 "manual_actions": ["Instagram kaynak raporu yerel olarak hazırlanamadı"]}
            instagram_sources_text = "📥 Instagram kaynak toplama: rapor hazırlanamadı; ayrıntı Actions günlüğünde."
        if delayed:
            rows.extend([
                f"⏰ Gecikmeli ölçüm: {now:%d.%m.%Y %H:%M} TRT.",
                "⚠️ Gece yarısından sonra toplandı: günlük izlenme farkı N/A; "
                "genel görüntülenme ölçüm anındaki değeridir.",
                "",
            ])
        all_daily, all_lifetime = [], []
        completed_total = target_total = failed_total = posts_total = expected_posts_total = 0
        for account, (target, route, platforms, progress) in report_accounts.items():
            target_total += target
            rows.append(account.upper())
            if progress:
                completed_total += progress["completed"]
                failed_total += progress["failures"]
                posts_total += progress["posts"]
                expected_posts_total += progress["expected_posts"]
                rows.append(f"  Bekleyen/belirsiz video: {progress.get('uncertain', 0)}")
                mark = "✅" if progress["completed"] >= target else "⚠️"
                rows.append(f"🎬 Yayın: {progress['completed']}/{target} {mark}")
                rows.append(f"  Eksik video: {max(target - progress['completed'], 0)}")
            else:
                rows.append("🎬 Yayın: ⚠️ Veri alınamadı")
            known_daily = [delta for _total, delta in platforms.values() if delta is not None]
            known_total = [total for total, _delta in platforms.values() if total is not None]
            daily_complete = bool(platforms) and len(known_daily) == len(platforms)
            total_complete = bool(platforms) and len(known_total) == len(platforms)
            all_daily.extend(known_daily)
            all_lifetime.extend(known_total)
            daily_prefix = "" if daily_complete else "Kısmi: "
            total_prefix = "" if total_complete else "Kısmi: "
            if known_daily:
                rows.append(f"📈 Bugün: {daily_prefix}+{tr_number(sum(known_daily))}")
            elif delayed and known_total:
                rows.append("📈 Bugün: N/A (gecikmeli ölçüm)")
            elif total_complete and platforms:
                rows.append("📈 Bugün: N/A (ilk ölçüm / karşılaştırılamıyor)")
            else:
                rows.append("📈 Bugün: ⚠️ Veri alınamadı")
            rows.append(f"👀 Genel: {total_prefix}{tr_number(sum(known_total))}" if known_total else "👀 Genel: ⚠️ Veri alınamadı")
            for platform, (total, delta) in platforms.items():
                total_text = tr_number(total) if total is not None else "⚠️ Veri alınamadı"
                prior = previous.get((account, platform, "account", account, "snapshot_status"))
                delta_text = _daily_delta_text(total, delta, prior, delayed=delayed)
                publication_status = "Yayın: ⚠️ sayaç alınamadı"
                if progress:
                    route_key = {"Facebook": "fb", "Instagram": "ig", "Facebook 1": "fb_film_1",
                                 "Facebook 2": "fb_film_2", "Threads": "threads"}.get(platform)
                    if platform == "YouTube":
                        route_key = {"tarladaki": "yt1", "penguen": "yt2",
                                     "daily_laugh": "yt_daily", "gonle": "yt_gonle"}.get(route)
                    stats = progress["platforms"].get(route_key)
                    if stats is not None:
                        publication_status = (f"Yayın ✅{stats['success']} / ❌{stats['failure']}"
                                              f" | Eksik: {max(target - stats['success'], 0)} | Belirsiz: {stats.get('uncertain', 0)}"
                                              f" | Son: {stats['latest_status']}")
                rows.append(f"{platform}: {delta_text} | Genel {total_text}")
                rows.append(f"  {publication_status}")
                if total is None:
                    stale_views = _last_verified_text(last_verified, account, platform, "lifetime_views")
                    rows.append("  Son doğrulanan izlenme: " + (stale_views or "bulunamadı"))
                    cause = next((error.partition(": ")[2] for error in collection_errors
                                  if error.startswith(f"{account} / {platform}: ")), None)
                    if cause:
                        rows.append("  Veri alınamama nedeni: " + cause)
                follower_rows = [record for record in records
                                 if record.get("account") == account and record.get("platform") == platform
                                 and record.get("entity_type") == "account" and record.get("metric") == "followers"]
                if follower_rows:
                    current_follower = next((counter(record.get("value")) for record in follower_rows
                                             if record.get("status") == "ok"), None)
                    if current_follower is not None:
                        rows.append("  Takipçi: " + tr_number(current_follower))
                    else:
                        old_followers = _last_verified_text(last_verified, account, platform, "followers")
                        rows.append("  Takipçi: güncel değer alınamadı" +
                                    (f"; son {old_followers}" if old_followers else "; önceki doğrulanmış ölçüm yok"))
                if platform == "Threads":
                    metrics = {record["metric"]: record["value"] for record in records
                               if record.get("account") == account and record.get("platform") == "Threads"
                               and record.get("entity_type") == "account"
                               and record.get("metric") in THREADS_ENGAGEMENT_METRICS
                               and record.get("status") == "ok"}
                    labels = (("likes", "beğeni"), ("replies", "yanıt"),
                              ("reposts", "yeniden paylaşım"), ("quotes", "alıntı"),
                              ("shares", "dış paylaşım"))
                    engagement_values = []
                    for metric, label in labels:
                        reading = counter(metrics.get(metric))
                        if reading is not None:
                            value_text = tr_number(reading)
                        else:
                            stale = _last_verified_text(last_verified, account, platform, metric)
                            value_text = "güncel değil; son " + stale if stale else "ölçüm yok"
                        engagement_values.append(f"{label} {value_text}")
                    rows.append("  Video etkileşimleri: " + " · ".join(engagement_values))
            rows.append("")
        progress_known = all(item[3] is not None for item in report_accounts.values())
        if delayed and all_lifetime:
            daily_total_line = "📈 BUGÜNKÜ TOPLAM: N/A (gecikmeli ölçüm)"
        elif all_daily:
            partial = len(all_daily) < sum(len(x[2]) for x in report_accounts.values())
            daily_total_line = f"📈 BUGÜNKÜ TOPLAM: {'Kısmi: ' if partial else ''}+{tr_number(sum(all_daily))}"
        elif len(all_lifetime) == sum(len(x[2]) for x in report_accounts.values()):
            daily_total_line = "📈 BUGÜNKÜ TOPLAM: N/A (ilk ölçüm / karşılaştırılamıyor)"
        else:
            daily_total_line = "📈 BUGÜNKÜ TOPLAM: ⚠️ Veri alınamadı"
        rows.extend([
            "━━━━━━━━━━━━━━━━━━", "🏆 TÜM HESAPLARIN TOPLAMI",
            f"🎯 Video hedefi: {target_total}" if target_total else "🎯 Video hedefi: ⚠️ Veri alınamadı",
            f"✅ Tamamlanan: {completed_total}" if progress_known else "✅ Tamamlanan: N/A (yayın arşivi erişilemiyor)",
            f"❌ Eksik: {max(target_total - completed_total, 0)}" if progress_known else "❌ Eksik: N/A (yayın arşivi erişilemiyor)",
            daily_total_line,
            f"👀 GENEL TOPLAM: {'Kısmi: ' if len(all_lifetime) < sum(len(x[2]) for x in report_accounts.values()) else ''}{tr_number(sum(all_lifetime))}" if all_lifetime else "👀 GENEL TOPLAM: ⚠️ Veri alınamadı",
            f"🚨 Yayın hatası: {failed_total}" if progress_known else "🚨 Yayın hatası: N/A",
            f"✅ Başarılı platform gönderileri: {posts_total}" if progress_known else "✅ Başarılı platform gönderileri: N/A",
            f"🎯 Platform gönderi hedefi: {expected_posts_total} | Eksik gönderi: {sum(max(p['expected_posts'] - sum(min(p['target'], v['success']) for v in p['platforms'].values()), 0) for _, _, _, p in report_accounts.values() if p)}" if meta_only and progress_known else "📋 Platform hedefi: N/A" if meta_only else "📋 Platform hedefi: Drive.",
            "📋 Tamamlanan video: en düşük platform kotası; aynı kaynak eşleşmesi iddiası değildir. GitHub done + post ID sayılır, belirsizler sayılmaz." if meta_only else "📋 Yayın sayıları: Drive yayın geçmişi.",
            "📊 Günlük fark: önceki gün sonu snapshot'ına göre; platform sayaç tanımları farklıdır.",
            f"🗄️ Geçmiş: {'GitHub artifact için hazırlandı (yükleme doğrulanmalı)' if archive_saved else '⚠️ GitHub artifact hazırlanamadı'}" if meta_only else
            f"🗄️ Geçmiş: {'Drive’a kaydedildi' if archive_saved else '⚠️ Drive arşivi kaydedilemedi'}",
        ])
        token_inventory = build_inventory(
            snapshot=snapshot, errors=collection_errors,
            measured_at=now.isoformat(timespec="seconds"), history_path=history_path,
        )
        token_status_path = Path(os.getenv(
            "TOKEN_STATUS_ARTIFACT_PATH", "link-runtime/token-status-inventory.json"))
        token_status_path.parent.mkdir(parents=True, exist_ok=True)
        token_status_path.write_text(json.dumps(
            token_inventory, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        rows.extend(["", *account_summary(token_inventory)])
        rows.extend(["", instagram_sources_text])
        if errors:
            rows.append("\n⚠️ EKSİK VERİ / İZİN:")
            rows.extend(f"• {error}" for error in errors)
        comparison = build_comparison(
            snapshot, load_history(history_path, required_days={
                yesterday, (report_day - timedelta(days=7)).isoformat()
            }),
            {account: list(value[2]) for account, value in report_accounts.items()},
            report_day, now.isoformat(timespec="seconds"), delayed=delayed,
        )
        if meta_only:
            comparison["publication"] = {account: value[3] for account, value in report_accounts.items()}
        comparison["collection"] = validate_collection(comparison)
        # Preserve the original nightly failure contract for Facebook/Instagram.
        # Optional provider failures stay visible in coverage and do not block
        # serving the fresh archive for otherwise successful runs.
        if meta_only:
            comparison["meta_collection"] = validate_collection({"accounts": [
                {"platforms": [part for part in row["platforms"]
                               if part["platform"].startswith(("Facebook", "Instagram"))]}
                for row in comparison["accounts"]
            ]})
        # Explicitly classify whether the report archive was prepared, even
        # when one independent provider endpoint could not be measured.
        comparison["archive_saved"] = archive_saved
        comparison["collection_errors"] = collection_errors
        comparison["report_errors"] = [
            error for error in dict.fromkeys(errors)
            if not error.startswith("GitHub geçmişinde önceki ölçüm yok;")
        ]
        comparison["followers"] = follower_changes(records, previous)
        comparison["instagram_source_report"] = instagram_sources
        comparison["threads_engagement"] = [
            {key: record.get(key) for key in ("account", "platform", "metric", "value", "status", "source_api", "source_metric")}
            for record in records if record.get("platform") == "Threads"
            and record.get("entity_type") == "account"
            and record.get("metric") in THREADS_ENGAGEMENT_METRICS
        ]
        comparison["token_status"] = token_inventory
        engagement_health = collect_engagement_health_report()
        try:
            engagement_health["artifact_saved"] = bool(persist_engagement_health_artifact(engagement_health))
        except OSError:
            engagement_health["artifact_saved"] = False
            engagement_health["artifact_error"] = "write_failed"
        comparison["engagement_health"] = engagement_health
        rows.extend(["", format_engagement_health_report(engagement_health)])
        return ViewReport("\n".join(rows), comparison)


def notify(message):
    """Send one concise digest only when the report contains real errors."""
    comparison = getattr(message, "comparison", None)
    if not isinstance(comparison, dict):
        return

    raw_errors = comparison.get("report_errors")
    if raw_errors is None:
        raw_errors = comparison.get("collection_errors", [])
    platform_errors, other_errors = {}, []
    for raw in raw_errors:
        error = str(raw).strip()
        if not error:
            continue
        left, sep, detail = error.partition(": ")
        account, slash, platform = left.partition(" / ")
        if sep and slash:
            platform_errors[(account.strip(), platform.strip())] = detail.strip()
        else:
            other_errors.append(error)

    issues = []
    for account in comparison.get("accounts", []):
        account_name = str(account.get("account", "Hesap"))
        for platform in account.get("platforms", []):
            if platform.get("total") is None:
                platform_name = str(platform.get("platform", "Platform"))
                detail = platform_errors.pop((account_name, platform_name), "veri alınamadı")
                issues.append(f"{account_name} — {platform_name}: {detail}")
    for (account_name, platform_name), detail in platform_errors.items():
        issues.append(f"{account_name} — {platform_name}: {detail}")
    issues.extend(other_errors)
    issues = list(dict.fromkeys(issues))
    source_summary = comparison.get("instagram_source_report")
    source_active = isinstance(source_summary, dict) and source_summary.get("status") in {"active", "degraded", "unavailable"}
    if not issues and not source_active:
        return

    if source_active:
        from instagram_source_report import format_daily_source_report
        body = format_daily_source_report(source_summary)
        title = "📥 Günlük Instagram kaynak özeti"
        if issues:
            title = "⚠️ Günlük sosyal medya ve kaynak raporu"
            body += "\n\nHata özeti:\n" + "\n".join(f"• {item}" for item in issues)
    else:
        title = "⚠️ Sosyal medya raporunda hata"
        body = "Hata özeti:\n" + "\n".join(f"• {item}" for item in issues)
    if len(body.encode("utf-8")) > 3500:
        body = body.encode("utf-8")[:3400].decode("utf-8", errors="ignore") + "\n… ayrıntılar GitHub Actions logunda."

    ntfy_error = None
    try:
        send_ntfy(title, body, timeout=20, require_ack=True)
    except Exception as exc:
        ntfy_error = exc

    telegram_error = None
    telegram_enabled = telegram_configured()
    if telegram_enabled:
        try:
            receipt = send_telegram(title, body)
            if receipt.get("server_ack") is not True:
                raise RuntimeError("Telegram report receipt missing")
        except Exception as exc:
            telegram_error = exc

    if ntfy_error and (telegram_error or not telegram_enabled):
        raise ntfy_error
    if ntfy_error:
        print(f"ntfy hata bildirimi gönderilemedi: {type(ntfy_error).__name__}", flush=True)
    if telegram_error:
        print(f"Telegram hata bildirimi gönderilemedi: {type(telegram_error).__name__}", flush=True)

def write_step_summary(report):
    """Display the same report on GitHub Actions without additional API calls.

    The summary never replaces Telegram/ntfy, and a UI write failure does
    not cause a retry of notifications or social-media publications.
    """
    path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return False
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("## Gün Sonu Sosyal Medya İzlenmeleri\n\n")
            handle.write("~~~text\n")
            handle.write(report.replace("~~~", "~ ~ ~"))
            handle.write("\n~~~\n")
        return True
    except OSError:
        print("GitHub Actions rapor özeti yazılamadı.", flush=True)
        return False


def report_delivery_health(comparison):
    """Distinguish a safely archived partial report from a failed report.

    A partial provider outage must never invalidate independently confirmed
    measurements. Never mark a report complete unless every required Meta
    source actually succeeded; never succeed when no Meta measurement or
    durable archive exists.
    """
    required = comparison.get("meta_collection", comparison.get("collection", {}))
    if required.get("status") == "complete":
        return "complete" if comparison.get("archive_saved", False) else "blocked_archive"
    if not comparison.get("archive_saved", False):
        return "blocked_archive"
    known_meta = any(
        isinstance(part.get("total"), int) and part["total"] >= 0
        for account in comparison.get("accounts", [])
        for part in account.get("platforms", [])
        if isinstance(part, dict)
        and str(part.get("platform", "")).startswith(("Facebook", "Instagram"))
    )
    return "partial_persisted" if known_meta else "blocked_no_meta_measurement"


def notify_report_if_usable(report, *, send=None):
    """Never turn notification transport failure into a failed metric report.

    On truly failed collection the workflow's single failure-alert step owns
    notification. This prevents a second, duplicate in-process alert.
    """
    verdict = report_delivery_health(report.comparison)
    if verdict not in {"complete", "partial_persisted"}:
        return "deferred_to_failure_alert"
    event_name = os.getenv("GITHUB_EVENT_NAME", "")
    if event_name == "schedule":
        if os.getenv("GITHUB_RUN_ATTEMPT", "1") != "1":
            return "scheduled_retry_suppressed"
        day = report.comparison.get("day")
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            return "notification_transport_failed"
        key = f"daily-stats-report|{day}"
        delivery = {"phone_delivery_verified": False}
        report.comparison["notification_delivery"] = delivery
        try:
            health_report = report.comparison.get("engagement_health")
            if isinstance(health_report, dict):
                health_digest = format_engagement_health_digest(health_report)
                body = health_digest
            else:
                body = compact_phone_report(str(report), list(ACCOUNT_TARGETS))
        except Exception as exc:
            delivery["format"] = {"status": "failed", "error_type": type(exc).__name__}
            return "notification_transport_failed"
        ntfy_failed = False
        telegram_failed = False
        try:
            ntfy_due = should_send(key)
            if not ntfy_due:
                delivery["ntfy"] = {"status": "duplicate_suppressed"}
            else:
                delivery["ntfy"] = {"status": "pending"}
            source_summary = report.comparison.get("instagram_source_report")
            if (ntfy_due and isinstance(source_summary, dict)
                    and source_summary.get("status") in {"active", "degraded", "unavailable"}):
                from instagram_source_report import format_daily_source_report
                addon = "\n\n" + format_daily_source_report(source_summary)
                if len((body + addon).encode("utf-8")) <= MAX_NTFY_MESSAGE_BYTES:
                    body += addon
                else:
                    pointer = "\n\n📥 Instagram kaynak ayrıntıları: GitHub Actions raporu."
                    if len((body + pointer).encode("utf-8")) <= MAX_NTFY_MESSAGE_BYTES:
                        body += pointer
            if ntfy_due:
                receipt = send_ntfy(f"🌙 Günlük sosyal medya raporu — {day}", body,
                                    timeout=20, require_ack=True)
                delivered = isinstance(receipt, dict) and receipt.get("server_ack") is True
                delivery["ntfy"] = {"status": "server_ack" if delivered else "ack_missing"}
                ntfy_failed = not delivered
                try:
                    if delivered:
                        mark_result(key, True)
                    else:
                        mark_result(key, False, "ntfy_ack_missing")
                except Exception:
                    print("::warning::daily_report_dedupe_persist_failed", flush=True)
        except Exception as exc:
            ntfy_failed = True
            delivery["ntfy"] = {"status": "failed", "error_type": type(exc).__name__}
            try:
                mark_result(key, False, type(exc).__name__)
            except Exception:
                pass
            print("::warning::daily_report_notification_failed error_type="
                  + type(exc).__name__, flush=True)
        # Telegram has its own receipt and dedupe key. An ntfy outage or
        # prior ntfy ACK must not prevent this independent destination.
        telegram_key = f"daily-stats-engagement-health-telegram|{day}"
        try:
            if not telegram_configured():
                delivery["telegram"] = {"status": "not_configured"}
                print("::warning::daily_health_telegram_not_configured", flush=True)
            elif not should_send(telegram_key):
                delivery["telegram"] = {"status": "duplicate_suppressed"}
            else:
                receipt = send_telegram(
                    f"🌙 Günlük etkileşim sağlık raporu — {day}",
                    health_digest if isinstance(health_report, dict) else body)
                delivered = isinstance(receipt, dict) and receipt.get("server_ack") is True
                delivery["telegram"] = {"status": "server_ack" if delivered else "ack_missing"}
                telegram_failed = not delivered
                try:
                    mark_result(telegram_key, delivered,
                                None if delivered else "telegram_ack_missing")
                except Exception:
                    delivery["telegram"]["dedupe_persisted"] = False
                    print("::warning::daily_health_telegram_dedupe_persist_failed", flush=True)
        except Exception as exc:
            telegram_failed = True
            delivery["telegram"] = {"status": "failed", "error_type": type(exc).__name__}
            try:
                mark_result(telegram_key, False, type(exc).__name__)
            except Exception:
                pass
            print("::warning::daily_health_telegram_failed error_type="
                  + type(exc).__name__, flush=True)
        if ntfy_failed or telegram_failed:
            return "notification_transport_failed"
        if all(delivery.get(channel, {}).get("status") in {"duplicate_suppressed", "not_configured"}
               for channel in ("ntfy", "telegram")):
            return "duplicate_suppressed"
        return "notification_checked"
    if event_name and event_name != "workflow_dispatch":
        return "non_scheduled_send_suppressed"
    try:
        (send or notify)(report)
    except Exception as exc:
        # No provider body, token or secret URL in the job logs.
        print("::warning::report_notification_delivery_failed error_type="
              + type(exc).__name__, flush=True)
        return "notification_transport_failed"
    return "notification_checked"


if __name__ == "__main__":
    report = build_report()
    report.comparison["timezone"] = "Europe/Istanbul"
    comparison_path = Path("link-runtime/account_views_comparison.json")
    comparison_path.parent.mkdir(parents=True, exist_ok=True)
    comparison_path.write_text(json.dumps(report.comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ACCOUNT_COMPARISON " + json.dumps(report.comparison, ensure_ascii=False), flush=True)
    print(report)
    write_step_summary(report)
    outcome = report_delivery_health(report.comparison)
    report.comparison["notification_status"] = notify_report_if_usable(report)
    # Retain actual sanitized transport outcomes in the existing evidence
    # artifact; successful metric collection is separate from delivery.
    comparison_path.write_text(json.dumps(report.comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    print("NOTIFICATION_DELIVERY " + json.dumps({
        "status": report.comparison["notification_status"],
        "delivery": report.comparison.get("notification_delivery", {}),
    }), flush=True)
    if outcome == "partial_persisted":
        print("::warning::Rapor kısmi: platform hataları belirtildi, doğrulanmış veri arşivlendi; eksik metrikler sıfır değildir.", flush=True)
    elif outcome != "complete":
        print(f"::error::Günlük rapor güvenilir biçimde tamamlanamadı: {outcome}. Bildirim teslimi başarı kanıtı değildir.", flush=True)
        raise SystemExit(1)
