"""Meta-only publishing from the owner's shared links, without Drive OAuth.

The workflow persists its complete intent before uploading any media. An
uncertain publication is held for reconciliation, never blindly retried.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import time
import tempfile
import zipfile
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import gdown
import requests

from cloud_omnichannel_publisher import (
    GRAPH_API_VERSION, MetaAPIError, create_instagram_cover_video,
    upload_facebook_reel, upload_instagram_reel, _sanitize_meta_text,
)
from instagram_media_compat import prepare_instagram_upload, probe
from toonzone_cover_fallback import generate_part_cover
from content_hashtags import prepare_caption
from account_fixed_txt import selected_txt, verify_text
from instagram_tagging import enhance_instagram_caption
from publisher_error_journal import record_error
from expired_ig_container_recovery import (
    authorize_exact_expired_recovery, authorize_film_part17_expired_recovery,
    terminal_recovery_reserved,
)
from instagram_container_reconcile import refresh_pre_publish_container_status
from meta_auth_loader import load_meta_auth
from ordered_channels import parse_order, toonzone_metadata
from publication_safety import route_paused
from publisher_recovery import (
    read_with_retry, classify_meta_failure, known_pre_publish_media_rejection,
    known_facebook_binary_media_rejection, ordered_recovery_profile_index,
    ordered_recovery_window,
)
from scheduled_multi_publisher import (
    platform_content_from_txt, TARLADAKI_HOURS, PENGUEN_HOURS,
    GONLE_HOURS, FILM_HOURS, daily_laugh_hours_for_date,
)

TR = ZoneInfo("Europe/Istanbul")
ROOT = Path("link-runtime")
STATE = ROOT / "state.json"
PLAN = ROOT / "plan.json"
FOLDERS = {
    "humor": "11zbrunHoiTZyJ8JDsj99ascO66mmCj-M",
    "gonle": "1OA-qvfBEcCKBCTSMj4dCz8rg2p6t0aKt",
    "daily_laugh": "137--TeBht1yikZpMfV9VSEADbKuXZtLT",
    "film": "1NvEuGQ83BmCMrzdK6ziI1nC_0zzshqJW",
    "toonzone": "14ee4AnUdf03dYUAdtfpHa-E9Zxyh4UZF",
    "covers": "1YlGz6rKfW_S2eMW82zOs09flCGtwYWMO",
}
ROUTES = {
    "tarladaki": ("humor", "Tarladaki Fasulye"),
    "penguen": ("humor", "Beyinsiz Penguen"),
    "gonle": ("gonle", "Gönle Düşen"),
    "daily_laugh": ("daily_laugh", "Daily Laugh Lab"),
    "film": ("film", "Film Mağarası"),
    "toonzone": ("toonzone", "ToonZone"),
}



ACTIVE_ACCOUNT_SCOPES = frozenset({
    "tarladaki", "penguen", "gonle", "daily_laugh", "film", "toonzone"
})
ACCOUNT_SCOPES = ACTIVE_ACCOUNT_SCOPES


def account_scope():
    """Explicit account identity for isolated jobs; unknown values fail closed."""
    scope = os.getenv("PUBLISH_ACCOUNT_SCOPE", "").strip()
    if scope and scope not in ACCOUNT_SCOPES:
        raise RuntimeError("Unrecognized isolated publisher account")
    return scope


def owned_humor_source(route, file_id, file_name=None):
    """Stable disjoint ownership of shared humor Drive sources across workers."""
    if route not in {"tarladaki", "penguen"}:
        raise ValueError("Only humor routes have shared source ownership")
    if isinstance(file_name, str) and file_name.startswith("igsrc_"):
        # Ingestion filenames carry an explicit target route because the two
        # legacy humor accounts share one publisher folder.
        return file_name.startswith(f"igsrc_{route}_")
    bucket = int(hashlib.sha256(str(file_id).encode()).hexdigest(), 16) % 2
    return bucket == (0 if route == "tarladaki" else 1)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path == STATE and isinstance(value, dict) and isinstance(value.get("entries"), dict):
        # Rebuild on every state write, including after a successful Meta POST.
        # Persist in the SAME link-state-result/intent artifact so subsequent
        # GitHub runners resume from verified IDs, not an in-memory counter.
        # Unordered Daily Laugh is deliberately excluded from serial cursor.
        from serial_publication_cursor import derive_serial_cursor
        from archive_replay import capture_quarantine
        capture_quarantine(value, os.getenv("GITHUB_RUN_ID"), include_unresolved=False)
        value["serial_cursor"] = derive_serial_cursor(value)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def preflight_verified_pages():
    """Read the preflight identity allowlist; never infer permission from absence."""
    if os.getenv("META_PREFLIGHT_PARTIAL_OK", "false").lower() != "true":
        return None
    path = Path(os.getenv("META_PREFLIGHT_REPORT_PATH",
                          "link-runtime/meta-preflight.json"))
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        names = payload["verified_pages"]
        if (payload.get("schema") != 1
                or payload.get("status") not in {"identity_verified", "partial_identity_verified"}
                or not isinstance(names, list) or not names
                or any(not isinstance(n, str) or n not in ROUTES_PAGE_NAMES for n in names)
                or len(set(names)) != len(names)):
            raise ValueError("invalid account allowlist")
        return set(names)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Meta preflight evidence is unavailable or invalid") from None


ROUTES_PAGE_NAMES = frozenset(page for _, page in ROUTES.values())


def caption_key(value):
    value = re.sub(r"https://www\.etsy\.com/\S+", "", value or "")
    value = re.sub(r"\bEtsy:\s*", "", value, flags=re.I)
    return hashlib.sha256(" ".join(value.split()).encode()).hexdigest()


def toonzone_archived_id_blockers(slot, platforms, receipts):
    """Return only destinations whose archived serial post is unverified."""
    return [
        platform for platform in platforms
        if isinstance(receipts.get((slot, platform)), dict)
        and receipts[(slot, platform)].get("reason") == "archived_id_not_in_live_history"
    ]


# Proven in production job logs and the 30 Oct GET-only diagnostic. Binding
# includes the exact old intent, source and text hash; no heuristic association.
_LEGACY_IG_CONTAINERS = {
    ("film", "1Zn8kYmexuUe3z1EKLtCrKFCwj4qVnIa2"): (
        "Avanak_Apti_Part_10 (1).mp4", "41036563337", "17904577569599675",
        "d7bfd2238b0de47372e0536e61c79545049346aa56a7a75b0d5e707a342d1417",
        "1239298989276639", "17841477990224124"),
    ("toonzone", "1rdn35OLH8Sh4IAxSMTkErVxHLb2MX9Ic"): (
        "S01E07_Grilled_Cheese_Deluxe_Part3.mp4", "41049898379", "17910279864580142",
        "15e8f8d4715275c7ecaa8797b261a8ab4346853414f60aa6a54bf1385ff9e46e",
        "1298191963387372", "17841477404255851"),
}


def bind_legacy_ig_container(route, platform, item, entry, page, *, allow_reserved=False):
    if terminal_recovery_reserved(route, platform, item, entry):
        return None
    proof = _LEGACY_IG_CONTAINERS.get((route, item["id"]))
    if platform != "instagram" or not proof or entry.get("status") == "done":
        return None
    name, origin, container, cap_hash, page_id, ig_id = proof
    binding = {"container_id": container, "origin_run_id": origin,
               "caption_hash": cap_hash, "source_id": item["id"]}
    prior = entry.get("failure", {})
    valid = (item["name"] == name and entry.get("file") == name
             and entry.get("route") == route and entry.get("platform") == platform
             and entry.get("caption_hash") == cap_hash
             and caption_key(entry.get("publish_caption")) == cap_hash
             and str(page.get("page_id")) == page_id
             and str(page.get("instagram_id")) == ig_id
             and not entry.get("container_publish_attempted")
             and ((entry.get("run_id") == origin
                   and prior.get("stage") == "Instagram ikili video aktarımı"
                   and prior.get("http_status") == 400)
                  or (entry.get("container_resume") == binding
                      and (entry.get("resume_no_publish_confirmed") is True
                           or (allow_reserved and entry.get("status") == "intent"
                               and entry.get("run_id") == os.getenv("GITHUB_RUN_ID"))))))
    # Known containers can never fall back to another binary upload, even if
    # the source/text proof becomes unavailable or a publish became ambiguous.
    entry["status"] = "uncertain"
    entry["failure"] = dict(prior, container_id=container, container_status="UNVERIFIED")
    if not valid:
        return None
    entry["container_resume"] = binding
    entry["failure"] = dict(prior, container_id=container, container_status="UNVERIFIED")
    entry["status"] = "ready"
    return container


def publish_existing_ig_intent(item, page, state):
    from cloud_omnichannel_publisher import resume_instagram_container
    if item["platforms"] != ["instagram"]:
        raise RuntimeError("Existing container recovery requires Instagram-only intent")
    key = f"{item['route']}:instagram:{item['id']}"
    entry = state["entries"][key]
    container = item["resume_container_id"]
    if entry.get("container_resume", {}).get("container_id") != container:
        raise RuntimeError("Existing container intent mismatch")
    # Re-check the complete immutable binding after the persisted plan.
    check = dict(entry)
    if bind_legacy_ig_container(item["route"], "instagram", item, check, page, allow_reserved=True) != container:
        raise RuntimeError("Existing container proof changed")
    entry["status"] = "uncertain"
    save(STATE, state)
    def reserve_publish():
        entry["container_publish_attempted"] = True
        entry.pop("resume_no_publish_confirmed", None)
        save(STATE, state)
    post = resume_instagram_container(page, container, reserve_publish)
    if not post:
        entry["resume_no_publish_confirmed"] = True
        record_error("previous_intent_hold", "unreconciled_previous_intent",
                     route=item["route"], platform="instagram", video=item["name"], status="uncertain")
        save(STATE, state)
        return False
    entry.update(status="done", post_id=str(post),
                 published_at_utc=datetime.now(timezone.utc).isoformat(),
                 publication_run_id=os.getenv("GITHUB_RUN_ID", ""))
    entry.pop("failure", None)
    save(STATE, state)
    print(json.dumps({"page": item["page"], "file": item["name"], "platform": "instagram",
                      "post_id": str(post), "reused_container": container}, ensure_ascii=False), flush=True)
    return True


def github_get(path):
    repo = os.environ["GITHUB_REPOSITORY"]
    response = read_with_retry(
        requests.get, f"https://api.github.com/repos/{repo}/{path}",
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}"}, timeout=30,
    )
    if response.status_code != 200:
        raise RuntimeError(f"GitHub durum kaydı okunamadı: HTTP {response.status_code}")
    return response


def restore():
    """Newest run's result wins; otherwise its pre-upload intent is authoritative."""
    def artifact_list(name):
        payload = github_get(f"actions/artifacts?per_page=100&name={name}").json()
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            raise RuntimeError("GitHub durum listesi geçersiz; otomatik sıfırlama yapılmadı")
        return payload["artifacts"]
    scope = account_scope()
    # A worker reads ONLY its own last result/intent. The legacy global
    # archive is consulted once during migration, never after scoped evidence
    # exists. A sibling's newer job cannot erase this account's pending intent.
    suffix = "-" + scope if scope else ""
    artifacts = artifact_list("link-state-result" + suffix)
    intents = artifact_list("link-state-intent" + suffix)
    if scope and not (artifacts or intents):
        artifacts = artifact_list("link-state-result")
        intents = artifact_list("link-state-intent")
    rows = [x for x in artifacts + intents if not x.get("expired")]
    if not rows:
        if artifacts or intents:
            raise RuntimeError("Önceki durum kaydının süresi dolmuş; otomatik sıfırlama yapılmadı")
        return {"schema": 1, "entries": {}, "episode_days": {}}
    rows.sort(key=lambda x: (int(x["workflow_run"]["id"]), x["name"] == "link-state-result"), reverse=True)
    response = github_get(f"actions/artifacts/{rows[0]['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = [name for name in archive.namelist() if name.endswith("state.json")]
        if len(names) != 1:
            raise RuntimeError("Önceki durum arşivi geçersiz; otomatik sıfırlama yapılmadı")
        state = json.loads(archive.read(names[0]))
    if state.get("schema") != 1 or not isinstance(state.get("entries"), dict):
        raise RuntimeError("Önceki yayın durumu geçersiz")
    return state


def inventory(folder):
    # Drive folder metadata is a read-only operation; retry transient failures.
    files = None
    for attempt in range(3):
        try:
            files = gdown.download_folder(id=folder, skip_download=True, quiet=True,
                                         use_cookies=False, timeout=40)
            if files is not None:
                break
        except Exception:
            if attempt == 2:
                raise
        if attempt < 2:
            time.sleep(2 ** attempt)
    if files is None:
        raise RuntimeError("Paylaşılan Drive klasör listesi 3 denemede alınamadı")
    result, ambiguous = {}, set()
    for item in files:
        if len(Path(item.path).parts) != 1:
            continue
        name = Path(item.path).name
        # Exclude recursive child folders: they must use their own approved source.
        if name in result and result[name]["id"] != item.id:
            if folder != FOLDERS["daily_laugh"]:
                raise RuntimeError("Aynı adlı birden çok Drive dosyası bulundu")
            ambiguous.add(name)
        result[name] = {"id": item.id, "name": name}
    for name in ambiguous:
        result.pop(name, None)
    if not result:
        raise RuntimeError("Paylaşılan klasör boş veya erişilemiyor")
    return result


def direct_public_drive(file_id, path, *, get=None):
    """Read-only alternate path for gdown FileURLRetrievalError; fail closed.

    Downloads only files identified by the existing, verified Drive inventory.
    Never follows a non-Google final URL, accepts an HTML confirmation page,
    writes credentials, or touches a Meta upload/publish endpoint.
    """
    from urllib.parse import urlsplit

    if (not isinstance(file_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", file_id)
            or path.suffix.lower() not in {".mp4", ".png", ".txt"}):
        return None
    get = get or requests.get
    partial = path.with_name(path.name + ".partial")
    response = None
    try:
        response = get(
            "https://drive.usercontent.google.com/download",
            params={"id": file_id, "export": "download", "confirm": "t"},
            timeout=(10, 60), allow_redirects=True, stream=True,
            headers={"Accept": "application/octet-stream"},
        )
        final = urlsplit(str(getattr(response, "url", "")))
        host = (final.hostname or "").lower()
        if (final.scheme != "https" or
                host not in {"drive.usercontent.google.com", "drive.google.com"}
                and not host.endswith(".googleusercontent.com")):
            raise ValueError("Untrusted Drive redirect")
        if response.status_code != 200:
            raise ValueError("Drive response not downloadable")
        content_type = str(response.headers.get("Content-Type", "")).lower()
        if any(t in content_type for t in ("text/html", "application/json", "text/xml", "application/xml")):
            raise ValueError("Drive confirmation or error page")
        length = response.headers.get("Content-Length")
        expected = int(length) if length is not None else None
        if expected is not None and (expected <= 0 or expected > 600_000_000):
            raise ValueError("Unsafe Drive download length")
        size = 0
        head = b""
        with partial.open("wb") as out:
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                size += len(chunk)
                if size > 600_000_000:
                    raise ValueError("Drive download size exceeded")
                if len(head) < 128:
                    head = (head + chunk)[:128]
                out.write(chunk)
        if not size or (expected is not None and size != expected):
            raise ValueError("Empty or incomplete Drive download")
        if head.lstrip().lower().startswith((b"<!doctype html", b"<html", b"<?xml")):
            raise ValueError("Drive returned an HTML page")
        if path.suffix.lower() == ".mp4" and head[4:8] != b"ftyp":
            raise ValueError("Downloaded file is not MP4")
        if path.suffix.lower() == ".png" and not head.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Downloaded file is not PNG")
        partial.replace(path)
        return path
    except Exception:
        # No untrusted provider URLs, exception bodies or file IDs in logs.
        return None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        if partial.exists():
            partial.unlink()


def download(file_id, path):
    """Retry transient read-only Drive transfers before touching Meta.

    Never return partial files; exhaust retries rather than reusing corrupted
    content. The publication intent ledger still controls all Meta retries.
    """
    failures = []
    for attempt in range(3):
        try:
            # A stale Drive confirmation cookie can poison every retry in the
            # same runner. Keep the first established path, then use a clean
            # public-link session instead of repeating the identical request.
            result = gdown.download(id=file_id, output=str(path), quiet=True,
                                    use_cookies=(attempt == 0), timeout=40)
            if result and path.is_file() and path.stat().st_size > 0:
                return path
            failures.append("empty_or_missing")
        except Exception as exc:
            # The Drive provider can raise FileURLRetrievalError on a transient
            # shared-link fetch. Do not log untrusted exception URLs/tokens.
            failures.append(type(exc).__name__)
        if path.exists():
            path.unlink()
        if attempt < 2:
            time.sleep((2, 8)[attempt])
    if "FileURLRetrievalError" in failures:
        # One separate, uncookied public GET; this is a source read only.
        # A quota response, redirect, HTML page or partial file is rejected.
        recovered = direct_public_drive(file_id, path)
        if recovered is not None:
            return recovered
        failures.append("direct_public_get_blocked")
    raise RuntimeError(
        "Paylaşılan Drive dosyası 3 denemede indirilemedi "
        f"({','.join(failures)})"
    ) from None


def graph_rows(page, platform):
    object_id = page["page_id"] if platform == "facebook" else page.get("instagram_id")
    if not object_id:
        return []
    fields = "id,description,created_time" if platform == "facebook" else "id,caption,timestamp,permalink,media_type"
    edge = "videos" if platform == "facebook" else "media"
    params = {"fields": fields, "limit": 100}
    rows, seen, media_ids = [], set(), set()
    for _ in range(40):
        try:
            response = read_with_retry(
                requests.get, f"https://graph.facebook.com/{GRAPH_API_VERSION}/{object_id}/{edge}",
                headers={"Authorization": f"Bearer {page['page_token']}"},
                params=dict(params), timeout=30, graph_read=True,
            )
        except OSError:
            raise RuntimeError("Meta geçmiş bağlantısı tamamlanamadı; bu hesap bekletildi") from None
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError("Meta geçmiş yanıtı geçersiz") from None
        if not isinstance(payload, dict):
            raise RuntimeError("Meta geçmiş yanıtı geçersiz; yayın durduruldu")
        if response.status_code != 200 or "error" in payload or not isinstance(payload.get("data"), list):
            error = payload.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            safe_code = code if type(code) is int else "unknown"
            raise RuntimeError(f"Meta geçmişi okunamadı: HTTP {response.status_code}, kod {safe_code}")
        for media in payload["data"]:
            if not isinstance(media, dict):
                raise RuntimeError("Meta geçmişinde geçersiz medya kaydı")
            if platform == "instagram":
                media_type = media.get("media_type")
                if not isinstance(media_type, str):
                    raise RuntimeError("Instagram medya türü alınamadı; güvenli sayım mümkün değil")
                # Only video/reel media count toward the video publication target.
                # Instagram photos must never satisfy a missing Reels slot.
                if media_type != "VIDEO":
                    continue
            media_id = str(media.get("id") or "")
            if not media_id.isdecimal():
                raise RuntimeError("Meta geçmişinde doğrulanabilir gönderi kimliği yok")
            # A moving paginated history can repeat the same video across pages.
            # Count the platform ID once, or a route can falsely reach its quota.
            if media_id in media_ids:
                continue
            timestamp(media)
            media_ids.add(media_id)
            rows.append(media)
        paging = payload.get("paging") or {}
        if not isinstance(paging, dict):
            raise RuntimeError("Meta geçmiş sayfalaması geçersiz; yayın durduruldu")
        if not paging.get("next"):
            return rows
        cursors = paging.get("cursors") or {}
        after = cursors.get("after") if isinstance(cursors, dict) else None
        if not isinstance(after, str) or not after or after in seen:
            raise RuntimeError("Meta geçmişi eksik; yayın durduruldu")
        seen.add(after)
        params["after"] = after
    raise RuntimeError("Meta geçmiş sınırı aşıldı; yayın durduruldu")


def index_history_captions(rows):
    """Return only unique, nonempty caption matches; ambiguous posts are blocked.

    A description hash is a weak proxy for video identity. Never choose an
    arbitrary post when multiple videos share the same description.
    """
    unique, ambiguous = {}, set()
    for row in rows:
        caption = row.get("description") or row.get("caption")
        if not isinstance(caption, str) or not caption.strip():
            continue
        key = caption_key(caption)
        if key in unique:
            del unique[key]
            ambiguous.add(key)
        elif key not in ambiguous:
            unique[key] = row
    return unique, ambiguous


def history_publication_match(route, row):
    """Require a real numeric platform post ID and valid publication timestamp."""
    if not isinstance(row, dict) or not str(row.get("id") or "").isdecimal():
        raise RuntimeError("Meta geçmişinde doğrulanabilir gönderi kimliği yok")
    day = publication_day(route, row)  # timezone-aware or fail closed
    return str(row["id"]), day


def timestamp(row):
    value = row.get("created_time") or row.get("timestamp")
    if not value:
        raise RuntimeError("Meta geçmişinde yayın zamanı eksik")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError("Meta geçmişinde yayın zamanı geçersiz") from None
    if parsed.tzinfo is None:
        raise RuntimeError("Meta geçmişinde yayın zaman dilimi eksik")
    return parsed.astimezone(TR)


def exact_txt_coverage(files):
    """Audit exact case-sensitive MP4/TXT stem pairs (the publish-time rule)."""
    videos = {name[:-4] for name in files if name.lower().endswith(".mp4")}
    txts = {name[:-4] for name in files if name.endswith(".txt")}
    missing = sorted(videos - txts)
    return {"mp4": len(videos), "matched": len(videos) - len(missing),
            "missing": len(missing), "missing_examples": missing[:12]}


def toonzone_txt_text(stem):
    """Publish a short sourced Turkish episode plot, season/part and hashtags."""
    from toonzone_episode_summaries import episode_summary

    metadata = toonzone_metadata(stem)
    season = metadata["season"]
    episode = metadata["episode"]
    part = metadata["part"]
    short_plot = episode_summary(season, episode)
    display_title = metadata["title"].split(" — Part ", 1)[0]
    if display_title.endswith(" Tr"):
        display_title = display_title[:-3].strip()
    episode_tag = f"S{season:02d}E{episode:02d}"
    return (
        f"🎬 Regular Show | {display_title}\n"
        f"📺 Sezon {season} • Bölüm {episode} • Part {part}/4\n\n"
        f"📖 {short_plot}\n\n"
        f"#RegularShow #ToonZone #Mordecai #Rigby "
        f"#ÇizgiFilm #CartoonNetwork #{episode_tag} #Part{part}"
    )


def generate_toonzone_txts(files, output_dir):
    """Create one stable UTF-8 TXT for each validated ToonZone MP4 part."""
    output_dir.mkdir(parents=True, exist_ok=True)
    generated, invalid = 0, 0
    for name in sorted(files):
        if not name.lower().endswith(".mp4"):
            continue
        stem = Path(name).stem
        try:
            content = toonzone_txt_text(stem)
        except ValueError:
            invalid += 1
            continue
        (output_dir / (stem + ".txt")).write_text(content + "\n", encoding="utf-8")
        generated += 1
    return generated, invalid


def daily_laugh_txt_text(stem):
    """A unique English caption without guessing what happens in a video."""
    if not re.fullmatch(r"[1-9][0-9]{0,5}", stem):
        raise ValueError("Daily Laugh video filename is not a positive numeric ID")
    return (
        "😂 Take a quick laugh break!\\n\\n"
        "What made you smile today? Tag a friend who needs a laugh! 😄\\n\\n"
        "#DailyLaughLab #FunnyVideos #Comedy #DailyLaughs #Reels"
    ).replace("\\n", "\n")


def generate_daily_laugh_txts(files, output_dir):
    """Create exact-stem TXT only for missing Daily Laugh source captions."""
    output_dir.mkdir(parents=True, exist_ok=True)
    generated, invalid = 0, 0
    for name in sorted(files):
        if not name.lower().endswith(".mp4"):
            continue
        stem = Path(name).stem
        if stem + ".txt" in files:
            continue
        try:
            content = daily_laugh_txt_text(stem)
        except ValueError:
            invalid += 1
            continue
        (output_dir / (stem + ".txt")).write_text(content + "\n", encoding="utf-8")
        generated += 1
    return generated, invalid


def clean_caption_ui(raw):
    """Remove only a recognized standalone UI line; never invent video copy."""
    pattern = r"(?im)^[ \t]*view[ \t]+all[ \t]+[\d,]+[ \t]+comments?[ \t]*$"
    cleaned = re.sub(pattern, "", raw).strip()
    if cleaned != raw.strip() and not re.search(r"[^\W\d_]", cleaned, re.UNICODE):
        raise RuntimeError("TXT yalnızca sosyal medya arayüz metni içeriyor")
    return cleaned


def copies(route, item, files, temp, use_txt=True):
    stem = Path(item["name"]).stem
    # Source clips carry a post-specific caption TXT. A publisher account's
    # fixed caption must never replace attribution or the source owner's copy.
    fixed = selected_txt(route, files) if use_txt and not item.get("instagram_source_sha256") else None
    text = fixed if fixed else (files.get(stem + ".txt") if use_txt else None)
    raw = None
    origin = "account-fixed-txt" if fixed else "matching-txt"
    if text:
        try:
            raw = download(text["id"], temp / "caption.txt").read_text(encoding="utf-8-sig").strip()
            if fixed:
                raw = verify_text(raw, fixed["sha256"])
        except Exception as exc:
            if route != "toonzone":
                raise RuntimeError(f"Eşleşen TXT indirilemedi: {route}/{item['name']} ({type(exc).__name__})") from None
            # A future optional ToonZone TXT must not stop validated metadata copy.
    elif route == "daily_laugh":
        # The source archive has clips without matching TXT. Materialize a
        # deterministic caption before planning a publication; never invent
        # dialogue or specific events in the video.
        generated = ROOT / "daily_laugh_txt" / (stem + ".txt")
        content = daily_laugh_txt_text(stem)
        generated.parent.mkdir(parents=True, exist_ok=True)
        generated.write_text(content + "\n", encoding="utf-8")
        raw = content
        origin = "generated-daily-laugh-txt"
    elif route != "toonzone":
        raise RuntimeError(f"Eşleşen TXT bulunamadı: {route}/{item['name']}")
    if text and not raw and route != "toonzone":
        raise RuntimeError(f"Eşleşen TXT boş: {route}/{item['name']}")
    if route == "toonzone":
        # Enforce a canonical Turkish title AND the exact episode/part marker.
        # Historical Drive TXT or a stale generated TXT must never silently
        # replace the source-derived copy with a wrong episode title.
        # This is strictly a future-publish safety check; old IDs/intents
        # retain their archived captions and are never edited or re-posted.
        canonical = toonzone_txt_text(stem)
        fb = ig = canonical
        if text:
            origin = ("validated-toonzone-txt" if raw == canonical
                      else "corrected-toonzone-txt")
        else:
            origin = "generated-toonzone-txt"
    elif raw:
        # Preserve actual source copy and remove only a recognized standalone
        # comment-count UI line. UI-only sources remain blocked before intent.
        raw = clean_caption_ui(raw)
        _, _, fb, ig, _ = platform_content_from_txt(raw, stem, route.removesuffix("_second"))
    else:
        # Other routes must never upload with generic filename-only captions.
        raise RuntimeError(f"Eşleşen TXT gerekli: {route}/{item['name']}")
    if route == "daily_laugh" and not fixed:
        # Reused TXT bodies are paired to specific videos to avoid ambiguous reconciliation.
        reference = f"Daily Laugh Lab · Video {stem}\n\n"
        fb, ig = reference + fb, reference + ig
    # IG-only tagging, applied before caption hash/remote reconciliation.
    # FB caption remains unchanged; non-approved videos are bit-for-bit unchanged.
    if not fixed:
        ig, _tags = enhance_instagram_caption(ig, route, stem)
    if not fb.strip() or not ig.strip() or len(ig) > 2200 or "<html" in fb.lower():
        raise RuntimeError("Platform açıklaması geçersiz")
    return {"facebook": fb, "instagram": ig}, origin


def seed_done(route, platform, name):
    """Only publications already verified in the AFK/985 production logs."""
    if route == "toonzone":
        order = parse_order(Path(name).stem, "cartoon")
        return bool(order and (order[:2] < (1, 2) or order[:3] == (1, 2, 1)))
    if route in {"film", "film_second"}:
        match = re.fullmatch(r"Yoksul_1986_Part_(\d+)\.mp4", name, re.I)
        return bool(match and int(match[1]) <= (6 if route == "film" else 5))
    return False


def verified_film_duplicate(item, route, platform, files, entries, history, fingerprints):
    """Prove a Drive export copy belongs to an already confirmed film post.

    A same-part filename or caption alone never proves identity. Require the
    old file ID in the current catalog, a confirmed ledger result, that exact
    remote post/caption/date, and equal full source bytes. No Meta write here.
    """
    if route not in {"film", "film_second"}:
        return None
    def canonical(name):
        return re.sub(r" \([0-9]+\)$", "", Path(name).stem).casefold()
    name = canonical(item["name"])
    matches = []
    for key, prior in entries.items():
        if (prior.get("route") != route or prior.get("platform") != platform
                or prior.get("status") != "done" or not prior.get("post_id")
                or canonical(prior.get("file", "")) != name):
            continue
        prior_file = files.get(prior["file"])
        if (not prior_file or prior_file.get("id") == item["id"]
                or key != f"{route}:{platform}:{prior_file['id']}"):
            continue
        remote = [r for r in history if str(r.get("id")) == str(prior["post_id"])]
        if len(remote) != 1:
            continue
        row = remote[0]
        remote_caption = row.get("description") or row.get("caption")
        if not isinstance(remote_caption, str):
            continue
        post_id, day = history_publication_match(route, row)
        if (day != prior.get("day") or not prior.get("caption_hash")
                or caption_key(remote_caption) != prior["caption_hash"]):
            continue
        matches.append((prior_file, prior))
    # Multiple old confirmed sources for one part require explicit review.
    if len(matches) != 1:
        return None
    prior_file, prior = matches[0]
    with tempfile.TemporaryDirectory(prefix="film-duplicate-") as tmp:
        for source in (item, prior_file):
            if source["id"] not in fingerprints:
                path = download(source["id"], Path(tmp) / (source["id"] + ".mp4"))
                verify_source_video(path)
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(block)
                fingerprints[source["id"]] = digest.hexdigest()
    if fingerprints[item["id"]] != fingerprints[prior_file["id"]]:
        raise RuntimeError("Aynı film/part dosyalarının içerikleri farklı; sıra bekletildi")
    return dict(prior, file=item["name"], duplicate_of_file_id=prior_file["id"],
                source_sha256=fingerprints[item["id"]],
                reconciliation_proof="identical_source_bytes_and_exact_remote_post",
                duplicate_verified_in_run_id=os.getenv("GITHUB_RUN_ID", ""))


def proven_film_ig_source_alias(item, entry, route, platform,
                                files, entries, history, fingerprints):
    """A source collision can be skipped only with exact bytes AND a real post.

    Never turn the stale/uncertain intent into a second done result; a distinct
    Drive ID with the same video bytes is not a new published Instagram post.
    """
    if not (
        route == "film" and platform == "instagram"
        and entry.get("route") == route and entry.get("platform") == platform
        and entry.get("status") == "uncertain"
        and entry.get("file") == item["name"]
        and entry.get("reconciliation_conflict") == "post_id_belongs_to_other_source"
        and entry.get("source_collision_post_id")
        and entry.get("resume_no_publish_confirmed") is True
        and not entry.get("container_publish_attempted")
    ):
        return False
    proof = verified_film_duplicate(
        item, route, platform, files, entries, history, fingerprints)
    return bool(
        proof and proof.get("reconciliation_proof") ==
        "identical_source_bytes_and_exact_remote_post"
        and str(proof.get("post_id")) == str(entry["source_collision_post_id"])
        and proof.get("duplicate_of_file_id") != item["id"]
    )


def confirmed_existing_film_post_amid_caption_reuse(entry, route, platform, history):
    """The exact already-done ID outranks a non-unique description.

    This protects a real post during planning, NOT an unverified new source.
    Previous weak caption-only reconciliations never gain this privilege.
    """
    if not (
        route == "film" and platform in {"facebook", "instagram"}
        and entry.get("status") == "done" and entry.get("post_id")
        and entry.get("day") and entry.get("caption_hash")
        and entry.get("reconciliation_proof") != "unique_platform_history_caption"
    ):
        return False
    matches = [row for row in history
               if str(row.get("id") or "") == str(entry["post_id"])]
    if len(matches) != 1:
        return False
    row = matches[0]
    caption = row.get("description") or row.get("caption")
    if not isinstance(caption, str):
        return False
    try:
        actual_id, actual_day = history_publication_match(route, row)
    except RuntimeError:
        return False
    return (str(actual_id) == str(entry["post_id"]) and
            actual_day == entry["day"] and
            caption_key(caption) == entry["caption_hash"])


def film_canonical_part(name):
    return re.sub(r" \([0-9]+\)$", "", Path(name).stem).casefold()


def film_part8_local_only_export_hold(route, files, entries):
    """Allow the separate original Part 8 source to be examined, never the held copy.

    The exported "(1)" video was held by the visual gate before any Meta POST.
    Preserve its original ledger evidence. This does NOT prove the original is
    correct: caption, identity, serial order, and visual checks still apply.
    """
    if route not in {"film", "film_second"}:
        return False
    original = files.get("Bickin_Part_8.mp4")
    exported = files.get("Bickin_Part_8 (1).mp4")
    if not isinstance(original, dict) or not isinstance(exported, dict):
        return False
    if (not original.get("id") or not exported.get("id")
            or original["id"] == exported["id"]):
        return False
    row = entries.get(f"{route}:facebook:{exported['id']}", {})
    failure = row.get("failure") if isinstance(row, dict) else None
    return (
        row.get("route") == route
        and row.get("platform") == "facebook"
        and row.get("file") == exported["name"] == "Bickin_Part_8 (1).mp4"
        and row.get("status") == "held"
        and not row.get("post_id")
        and isinstance(failure, dict)
        and failure.get("reason") == "visual_duplicate_review"
        and failure.get("external_post_attempted") is False
        and failure.get("safe_to_repost") is False
        and isinstance(failure.get("conflicting_platforms"), list)
        and "facebook" in failure["conflicting_platforms"]
    )


def route_enabled(route):
    return not route_paused("film" if route == "film_second" else route)


def route_clock(route, now):
    source_account = _instagram_source_publish_account(route)
    if source_account:
        return now.astimezone(ZoneInfo(source_account["publish_timezone"]))
    return now.astimezone(ZoneInfo("America/New_York")) if route == "daily_laugh" else now


def previous_intent_alert_due(entry, now):
    """One warning per unresolved entry per Istanbul calendar day.

    An invalid or missing saved timestamp triggers one warning, but never
    changes the publishing intent or authorizes a Meta POST.
    """
    previous = entry.get("hold_alerted_at")
    if not isinstance(previous, str) or not previous.strip():
        return True
    try:
        seen = datetime.fromisoformat(previous)
    except ValueError:
        return True
    if seen.tzinfo is None:
        return True
    return seen.astimezone(TR).date() < now.astimezone(TR).date()


# Only these audited files are authorized for ONE additional recovery using
# a materially different low-bandwidth media profile. No other route/video can
# opt in, and previous media_publish uncertainty never qualifies.
_AUDITED_IG_V3_FILES = {
    "film": "Yoksul_1986_Part_16.mp4",
    "toonzone": "S01E03_Caffeinated_Concert_Tickets_Part3.mp4",
}


def audited_ig_v3_eligible(route, platform, name, entry):
    if route not in _AUDITED_IG_V3_FILES or platform != "instagram":
        return False
    if name != _AUDITED_IG_V3_FILES[route]:
        return False
    if not isinstance(entry, dict):
        return False
    if (entry.get("status") != "uncertain" or
            entry.get("prepublish_retry_count") != 1 or
            str(entry.get("run_id", "")) != "40224351466"):
        return False
    failure = entry.get("failure")
    if not isinstance(failure, dict):
        return False
    return (failure.get("stage") == "Instagram ikili video aktarımı"
            and failure.get("http_status") == 400
            and failure.get("graph_code") in (None, 100))


def audited_ig_v4_eligible(route, platform, name, entry):
    """Only two exact prior failed IG binaries after verified 180s upload-only."""
    if route not in _AUDITED_IG_V3_FILES or platform != "instagram":
        return False
    if name != _AUDITED_IG_V3_FILES[route] or not isinstance(entry, dict):
        return False
    if (entry.get("status") != "uncertain" or
            entry.get("prepublish_retry_count") != 2 or
            str(entry.get("run_id", "")) != "40281812561"):
        return False
    fail = entry.get("failure")
    return (isinstance(fail, dict)
            and fail.get("stage") == "Instagram ikili video aktarımı"
            and fail.get("http_status") == 400
            and fail.get("graph_code") in (None, 100))


def audited_avanak_part10_recovery_eligible(route, platform, item, entry):
    """One 720p recovery for the audited 30 Oct rejected 1080p upload.

    The planner must also reconcile remote history and the saved caption.
    This exact binary-stage rejection never reached media_publish.
    """
    if (route != "film" or platform != "instagram"
            or item.get("id") != "1Zn8kYmexuUe3z1EKLtCrKFCwj4qVnIa2"
            or item.get("name") != "Avanak_Apti_Part_10 (1).mp4"
            or not isinstance(entry, dict)):
        return False
    failure = entry.get("failure")
    return (entry.get("status") == "uncertain"
            and type(entry.get("prepublish_retry_count")) is int
            and entry["prepublish_retry_count"] == 1
            and str(entry.get("run_id", "")) == "41029613650"
            and isinstance(failure, dict)
            and failure.get("stage") == "Instagram ikili video aktarımı"
            and type(failure.get("http_status")) is int
            and failure["http_status"] == 400
            and failure.get("graph_code") is None
            and failure.get("graph_subcode") is None)


def quarantine_unordered_ig_source(route, platform, item, entry, cap_hash):
    """Skip a proven pre-publish source, never retry it or erase its intent."""
    failure = entry.get("failure")
    if not isinstance(failure, dict):
        return False
    return (route in {"tarladaki", "penguen", "gonle", "daily_laugh"} and platform == "instagram"
            and entry.get("route") == route and entry.get("platform") == platform
            and entry.get("file") == item["name"]
            and entry.get("caption_hash") == cap_hash
            and (entry.get("status") == "uncertain"
                 or (entry.get("status") == "held" and entry.get("video_quarantined") is True))
            and not entry.get("container_publish_attempted")
            and failure.get("stage") == "Instagram ikili video aktarımı"
            and failure.get("http_status") == 400)


def quarantine_unordered_facebook_source(route, platform, item, entry, cap_hash):
    """Skip only the exact unordered clip after Meta confirms video upload code 6000."""
    failure = entry.get("failure")
    if not isinstance(failure, dict):
        return False
    marker = SimpleNamespace(
        stage=failure.get("stage"), http_status=failure.get("http_status"),
        code=failure.get("graph_code"), subcode=failure.get("graph_subcode"),
    )
    return (
        platform == "facebook"
        and entry.get("status") == "held"
        and entry.get("video_quarantined") is True
        and entry.get("route") == route
        and entry.get("platform") == platform
        and entry.get("file") == item.get("name")
        and entry.get("caption_hash") == cap_hash
        and not entry.get("container_publish_attempted")
        and known_facebook_binary_media_rejection(marker, route)
    )


def facebook_can_continue_past_ig_rejection(route, platform, entry):
    """Hold IG independently while preserving its source and dedupe ledger.

    This does not clear the uncertain intent, grant an Instagram retry, or skip
    Film/ToonZone parts on Instagram. Facebook has a separate dedupe ledger.
    """
    if platform != "instagram":
        return False
    if route in {"tarladaki", "penguen"}:
        # Humor routes are unordered and Facebook has an independent intent.
        # Keep the exact uncertain IG source and all later IG uploads held;
        # allow only independently deduped Facebook work to continue.
        return entry.get("status") in {"intent", "uncertain"}
    if route not in {"film", "toonzone"}:
        return False
    if entry.get("status") != "uncertain" or entry.get("prepublish_retry_count") not in (1, 2, 3):
        return False
    prior = entry.get("failure")
    if not isinstance(prior, dict):
        return False
    marker = SimpleNamespace(stage=prior.get("stage"),
                             http_status=prior.get("http_status"),
                             code=prior.get("graph_code"),
                             subcode=prior.get("graph_subcode"),
                             container_status=prior.get("container_status"))
    return known_pre_publish_media_rejection(marker, route, previous_retries=0)


def publication_day(route, row):
    """Use the account scheduling timezone for confirmed Meta history entries."""
    return route_clock(route, timestamp(row)).date().isoformat()


def ledger_daily_count(state, route, platform, day):
    """One confirmed platform post is one quota unit, even with ledger aliases."""
    return len({str(e["post_id"]) for e in state["entries"].values()
                if e.get("route") == route and e.get("platform") == platform
                and e.get("status") == "done" and e.get("day") == day
                and str(e.get("post_id") or "").strip()})


def target_count(route, now):
    if (os.getenv("IG_AUDITED_RESCUE_ONLY") == "true"
            and route in _AUDITED_IG_V3_FILES):
        return 1
    source_account = _instagram_source_publish_account(route)
    if source_account:
        clock = now.astimezone(ZoneInfo(source_account["publish_timezone"]))
        current = clock.strftime("%H:%M")
        return sum(value <= current for value in source_account["publish_times"])
    clock = route_clock(route, now)
    hours = {"tarladaki": TARLADAKI_HOURS, "penguen": PENGUEN_HOURS,
             "gonle": GONLE_HOURS, "film": FILM_HOURS, "film_second": FILM_HOURS}
    if route == "daily_laugh":
        slots = [(h, 0) for h in daily_laugh_hours_for_date(clock.date())]
    elif route == "toonzone":
        slots = [(12, m) for m in (0, 10, 20, 30)]
    else:
        slots = [(h, 30 if route == "penguen" else 15 if route == "gonle" else 0) for h in hours[route]]
    if os.getenv("ADAPTIVE_SCHEDULE_ENABLED", "false").lower() == "true":
        from adaptive_schedule import slots_for_route
        try:
            document = json.loads((ROOT / "adaptive-schedule.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            document = {}
        slots = slots_for_route(document, route, now, slots)
    if os.getenv("COMPLETE_DAY_DATE") == now.date().isoformat():
        # The second Film page still lacked the already-confirmed Part 6 at cutover.
        due = len(slots) + (1 if route == "film_second" and now.date().isoformat() == "2026-10-23" else 0)
    else:
        due = sum((h, m) <= (clock.hour, clock.minute) for h, m in slots)
    # Adaptive or one-shot schedules cannot exceed the owner's five-video
    # Daily Laugh daily target.
    if route == "tarladaki" and os.getenv("TARLADAKI_IG_ONCE") == "true":
        return max(1, due)
    return min(5, due) if route == "daily_laugh" else due


def apply_verified_migration(state):
    payload = json.loads(Path(__file__).with_name("migration_verified_publications.json").read_text())
    if payload.get("schema") != 1 or not isinstance(payload.get("records"), list):
        raise RuntimeError("Doğrulanmış aktarım geçmişi geçersiz")
    # The first audit incorrectly treated generic Daily captions as file IDs.
    # Remove only those derived inferences; preserve all actual upload intents/results.
    state["entries"] = {k: e for k, e in state["entries"].items()
                        if not (e["route"] == "daily_laugh" and not e.get("run_id")
                                and e.get("proof") != "verified-afk-log")}
    for row in payload["records"]:
        key = f"{row['route']}:{row['platform']}:{row['file_id']}"
        if key in state["entries"] and state["entries"][key].get("run_id"):
            continue
        recorded = datetime.fromisoformat(row["recorded_at"].replace("Z", "+00:00"))
        state["entries"][key] = {
            "route": row["route"], "platform": row["platform"], "status": "done",
            "caption_hash": "verified-file-id:" + row["file_id"],
            "post_id": row["post_id"], "file": row["file_name"],
            "day": route_clock(row["route"], recorded.astimezone(TR)).date().isoformat(),
            "proof": "verified-afk-log", "source_run_id": row["source_run_id"],
        }


def toonzone_cover_coverage(videos, covers):
    """Count exact part-specific PNG matches; never reuse another part's artwork."""
    stems = [Path(name).stem for name in videos if name.lower().endswith(".mp4")]
    matched = sum(stem + ".png" in covers for stem in stems)
    return matched, len(stems) - matched


def toonzone_episode_confirmed(state, videos, episode):
    """A rollover requires all four source parts done on FB and IG with IDs."""
    for row in state["entries"].values():
        if row.get("route") != "toonzone":
            continue
        order = parse_order(Path(row.get("file", "")).stem, "cartoon")
        if (order and list(order[:2]) == list(episode)
                and row.get("status") != "done"):
            return False
    parts = {}
    for video in videos:
        order = parse_order(Path(video["name"]).stem, "cartoon")
        if order and list(order[:2]) == list(episode):
            if order[2] in parts:
                return False
            parts[order[2]] = video
    if set(parts) != {1, 2, 3, 4}:
        return False
    for video in parts.values():
        for platform in ("facebook", "instagram"):
            row = state["entries"].get(f"toonzone:{platform}:{video['id']}", {})
            if (row.get("status") != "done" or row.get("file") != video["name"]
                    or not str(row.get("post_id") or "").strip()):
                return False
    return True


def conflicting_done_post_source(entries, key, route, platform, post_id):
    """A caption match is not a Drive source-ID match.

    A different verified row already owning the remote post forbids treating an
    uncertain source as published. Exact content duplicates use their separate
    verified fingerprint path, not this weak caption-only reconciliation.
    """
    if not str(post_id or "").strip():
        return False
    return any(
        other_key != key and isinstance(row, dict)
        and row.get("route") == route and row.get("platform") == platform
        and row.get("status") == "done"
        and str(row.get("post_id") or "") == str(post_id)
        for other_key, row in entries.items()
    )


def quarantine_weak_caption_aliases(state):
    """Repair only weak caption-based duplicates, retaining forensic evidence."""
    entries = state["entries"]
    for key, entry in entries.items():
        if (entry.get("status") == "done"
                and entry.get("reconciliation_proof") == "unique_platform_history_caption"
                and conflicting_done_post_source(
                    entries, key, entry["route"], entry["platform"], entry.get("post_id"))):
            old_post = entry.pop("post_id")
            entry["status"] = "uncertain"
            entry["source_collision_post_id"] = old_post
            entry["reconciliation_conflict"] = "post_id_belongs_to_other_source"


# Exact Drive sources independently read in full after local-only failures.
# A corrected upload with a new Drive ID is eligible as a separate source.
# A valid MP4 can also lack a decodable frame on its advertised timeline;
# never weaken visual dedupe or fingerprint its attached cover to accept it.
_CONFIRMED_UNREADABLE_SHARED_SOURCES = {
    ("tarladaki", "1hArLxDecYFwPs9lWQasXaNHK4f0dQ20W", "195.mp4"): {
        "run_id": "41790686639",
    },
    # 7 Nov owner Drive read of the exact 18,612,272-byte source:
    # both ffprobe and ffmpeg fail "moov atom not found". Existing Meta
    # ledger has Facebook/IG local-only ready failures for this same source
    # in run 42378874507. Never resubmit it on a later calendar day.
    # A repaired clip must be a new Drive object, preserving source identity.
    ("daily_laugh", "1TBHD0d-rtgt8ECx_6oYHeRBW8Ae2ysyH", "195.mp4"): {
        "run_id": "42378874507",
    },
    # 10 Nov run 42888833591 fetched exact bytes SHA, but FFmpeg could not
    # decode the frame required for safe visual fingerprinting BEFORE any POST.
    # Facebook and IG both retained local-only "ready" failures. Do not keep
    # retrying this same unmodified Drive object across future days; a
    # separately uploaded corrected video receives a distinct Drive ID.
    ("daily_laugh", "1i0pA26ewaAOlqxTbIxva_nsxZ_K_OrUW", "40.mp4"): {
        "run_id": "42888833591",
        "sha256": "579051bc54e3466977fec7656b1eb15b03bd1e2c339c9dfa3acd889086e2f45c",
    },
    ("penguen", "1lBoXFmmxvlfL6lUhxk4Qc_eZ6WHANb2I", "250.mp4"): {
        "run_id": "42175366213",
        "sha256": "513d67961759f96a7e64196bf2adbe4d8ce01f0acb3b0257a5acce71a27ea1b0",
    },
    # 23 Nov live run 45171317800 confirmed this exact Penguen MP4 has no
    # audio samples. Keep the unchanged Drive object quarantined across days;
    # a replacement upload has a different Drive ID and goes through all gates.
    ("penguen", "14jz507WmoB-gAsSILcA6WT2LRJgHH1l0", "342.mp4"): {
        "run_id": "45171317800",
        "sha256": "c012a06a7207bb73895fbeba8493f8493534be07024227a13fe30499f62ea555",
    },
    # Natural run 45240919761 confirmed this unchanged Penguen source is
    # silent. Preserve this exact source across days; replacements with a new
    # Drive ID or content hash still pass through the quality checks.
    ("penguen", "1_zCLAJJGTVrZ5h8HReMY3Vj-1q1rylga", "414.mp4"): {
        "run_id": "45240919761",
        "sha256": "7526fb6ea06e3c4466dbbd7ed7bba8393beaab7a52de404a5cb00edf9919a931",
    },
    # 24 Nov natural run 45449684883 could not decode an exact visual
    # fingerprint frame for this Tarladaki source before POST. Hold only this
    # unchanged Drive ID/hash across days; this does not claim the full video
    # is corrupt, and a new upload identity still passes normal quality gates.
    ("tarladaki", "1Zl7Uf_TgRSU71iGS4xeWH67KYXTxFiuQ", "560.mp4"): {
        "run_id": "45449684883",
        "sha256": "1b14cb6c20f9be569d1742589e9472fab04bc899aaf28fb1f43061034d751582",
    },
    ("tarladaki", "1T3nTIgRJwmgeQOkCwZrvezl61tic3aI2", "278.mp4"): {
        "run_id": "42222196393",
        "sha256": "dba86d78a9590d17c129d80b49c62d8f0441cd1839c1b2a8c105c05ea0f983dd",
    },
}


def quarantined_unordered_local_failure(route, item, state, platforms, day):
    """Skip an already proven pre-upload-broken clip, never an uncertain POST.

    Limit this to unordered feeds. Normally the hold lasts one
    publication day; an independently verified local source failure can stay held.
    Every active platform must have an exact prior source, file and local-only
    failure record. Do not alter those records or release any old intents.
    """
    if route not in {"tarladaki", "penguen", "gonle", "daily_laugh"} or not platforms:
        return False
    confirmed = _CONFIRMED_UNREADABLE_SHARED_SOURCES.get(
        (route, item["id"], item["name"]), {})
    for platform in platforms:
        if platform not in {"facebook", "instagram"}:
            return False
        entry = state.get("entries", {}).get(
            f"{route}:{platform}:{item['id']}", {})
        failure = entry.get("failure") or {}
        if not (
            entry.get("route") == route and entry.get("platform") == platform
            and entry.get("file") == item["name"]
            and (entry.get("day") == day or (
                str(entry.get("run_id")) == confirmed.get("run_id")
                and (not confirmed.get("sha256")
                     or entry.get("source_sha256") == confirmed["sha256"])
            ))
            and entry.get("status") == "ready"
            and isinstance(failure, dict)
            and failure.get("reason") == "source_or_cover_preparation_failed"
            and failure.get("safe_to_repost") is True
            and str(entry.get("run_id") or "") != str(os.getenv("GITHUB_RUN_ID", ""))
            and str(entry.get("run_id") or "").isdecimal()
        ):
            return False
    return True


def can_advance_past_local_visual_hold(route, entry):
    """Only an exact non-posted visual duplicate may be bypassed on unordered feeds."""
    if route not in {"tarladaki", "penguen", "gonle", "daily_laugh"}:
        return False
    if not isinstance(entry, dict) or entry.get("status") != "held":
        return False
    proof = entry.get("failure")
    return (isinstance(proof, dict) and proof.get("reason") == "visual_duplicate_review"
            and proof.get("external_post_attempted") is False
            and proof.get("safe_to_repost") is False
            and isinstance(proof.get("conflicting_platforms"), list)
            and bool(proof["conflicting_platforms"])
            and all(p in {"facebook", "instagram"} for p in proof["conflicting_platforms"]))


def prioritized_route_items(day):
    """Move rights-approved serial routes first only during today's owner catch-up."""
    items = list(ROUTES.items())
    if os.getenv("CATCHUP_BATCH_DATE") == day:
        series_first = {"film": 0, "film_second": 1, "toonzone": 2}
        items.sort(key=lambda pair: series_first.get(pair[0], 3))
    return items


def _instagram_source_publish_account(route, *, config=None):
    """Resolve the optional source pool only after both feature switches are on."""
    if os.getenv("IG_SOURCE_PUBLISHING_ENABLED", "false").lower() != "true":
        return None
    try:
        from instagram_source_config import active_publish_account, load_config
        config = config or load_config()
        return active_publish_account(route, config=config)
    except (OSError, ValueError, TypeError, KeyError):
        # Invalid opt-in configuration must never fall through to an alternate
        # source path. The route remains on its existing schedule and inventory.
        raise RuntimeError("Instagram source publishing configuration is invalid") from None


def plan(audit=False):
    # Validate isolation before any network request. A scoped worker needs
    # only its own source catalog; shared-humor history checks below remain
    # mandatory even though the other account uses the same Drive folder.
    scope = account_scope()
    scoped_routes = {route: config for route, config in ROUTES.items()
                     if not scope or route == scope}
    required_sources = {source for source, _page in scoped_routes.values()}
    if "toonzone" in required_sources:
        required_sources.add("covers")
    now = datetime.now(TR)
    day = now.date().isoformat()
    state = restore()
    from archive_replay import UNORDERED, OWNER_HOLD_IDS, capture_quarantine, read_only_identity_report
    capture_quarantine(state, os.getenv("GITHUB_RUN_ID"))
    if not audit and os.getenv("ADAPTIVE_SCHEDULE_ENABLED", "false").lower() == "true":
        # Persist the first policy (including an empty fallback) for the day.
        # A late/re-run report must never move today's remaining publication slots.
        from adaptive_schedule import freeze_schedule
        freeze_schedule(state, day, ROOT / "adaptive-schedule.json")
    apply_verified_migration(state)
    quarantine_weak_caption_aliases(state)
    pages = {p["page_name"]: p for p in load_meta_auth()["pages"]}
    verified_pages = preflight_verified_pages()
    source_publish_accounts = {}
    if os.getenv("IG_SOURCE_PUBLISHING_ENABLED", "false").lower() == "true":
        from instagram_source_config import active_publish_account, load_config
        source_config = load_config()
        source_publish_accounts = {
            route: account for route in scoped_routes
            if (account := active_publish_account(route, config=source_config))
        }
    report = [f"# Public link publisher — {day}", "", "YouTube: disabled. Drive OAuth: not used.", ""]
    catalogs = {}
    unavailable_catalogs = set()
    for key, value in FOLDERS.items():
        if key not in required_sources:
            continue
        try:
            catalogs[key] = inventory(value)
        except Exception as exc:
            catalogs[key] = {}
            unavailable_catalogs.add(key)
            report.append(f"HELD source {key}: {type(exc).__name__}")
            record_error("drive_inventory", "drive_unavailable", route=key,
                         error=exc, safe_to_retry=True)
    for route, account in source_publish_accounts.items():
        catalog_key = "instagram_source_" + route
        try:
            catalogs[catalog_key] = inventory(account["collection_folder_id"])
        except Exception as exc:
            catalogs[catalog_key] = {}
            unavailable_catalogs.add(catalog_key)
            report.append(f"HELD Instagram source pool {route}: {type(exc).__name__}")
            record_error("drive_inventory", "drive_unavailable", route=route,
                         error=exc, safe_to_retry=True)
    for key, files in catalogs.items():
        report.append(f"{key}: MP4={sum(n.lower().endswith('.mp4') for n in files)}, TXT={sum(n.lower().endswith('.txt') for n in files)}, total={len(files)}")
    generated_caption_dirs = {}
    if catalogs.get("daily_laugh"):
        generated_caption_dirs["daily_laugh"] = ROOT / "daily_laugh_txt"
        generated, invalid = generate_daily_laugh_txts(catalogs["daily_laugh"], generated_caption_dirs["daily_laugh"])
        report.append(f"Daily Laugh TXT generated for missing video names: created={generated}; invalid_filenames={invalid}")
        if invalid:
            report.append("WARNING: invalid Daily Laugh MP4 filenames will not be published without a readable caption.")
    if catalogs.get("toonzone"):
        generated_caption_dirs["toonzone"] = ROOT / "toonzone_txt"
        generated, invalid = generate_toonzone_txts(catalogs["toonzone"], generated_caption_dirs["toonzone"])
        report.append(f"ToonZone autogenerated TXT: created={generated}; invalid_filenames={invalid}")
        matched, missing = toonzone_cover_coverage(catalogs["toonzone"], catalogs["covers"])
        report.append(f"ToonZone exact part covers: matched={matched}; missing={missing}")
        # Preserve the exact source->original PNG gaps for owner repair.
        # Names are derived from filenames, never guessed by episode or re-used
        # from another part. Do not expose Drive IDs or construct new covers.
        missing_pngs = sorted(Path(name).stem + ".png"
                              for name in catalogs["toonzone"]
                              if name.lower().endswith(".mp4")
                              and Path(name).stem + ".png" not in catalogs["covers"])
        save(ROOT / "toonzone-cover-gaps.json", {
            "schema": 1, "source_video_count": matched + missing,
            "matched_original_png_count": matched,
            "missing_original_png_count": missing,
            "missing_original_png_names": missing_pngs,
            "original_cover_required": True,
            "generated_cover_fallback_allowed": False,
        })
        if missing:
            # Exact owner-approved cover files are mandatory for ToonZone.
            # The former synthetic first-frame fallback could make a different
            # visual than the intended cover even when the job was green.
            report.append(
                "WARNING: ToonZone videos without exact PNG artwork will be held; "
                "per-part cover fallback is disabled."
            )
    plans = []
    planned_counts = {}
    # Reserve the exact final caption per route/platform within this batch.
    # Different Drive IDs with identical text are not two safe posts.
    planned_caption_hashes = set()
    # A signed, exact-date workflow gate sets this flag for the PRIMARY Film
    # route only. It cannot affect normal slots, other routes or later dates.
    film_ten_once = (os.getenv("FILM_TEN_PARTS_ONCE") == "true"
                     and day == "2026-11-10" and scope == "film")
    film_gap_once = (os.getenv("FILM_GAP_PART6TO10_ONCE") == "true"
                     and day == "2026-11-10" and scope == "film")
    batch_limit = (5 if film_gap_once else 10 if film_ten_once
                   else 8 if os.getenv("CATCHUP_BATCH_DATE") == day else 1)
    from operational_enhancements import bounded_catchup_limit
    history_cache = {}
    duplicate_fingerprints = {}
    rescue_only = os.getenv("IG_AUDITED_RESCUE_ONLY") == "true"
    video_recovery_only = os.getenv("VIDEO_RECOVERY_ONLY") == "true" and not audit
    tarladaki_ig_once = os.getenv("TARLADAKI_IG_ONCE") == "true"
    if tarladaki_ig_once and (scope != "tarladaki" or batch_limit != 1 or audit):
        raise RuntimeError("One-shot Instagram plan received an invalid scope")
    for route, (source, page_name) in prioritized_route_items(day):
        if (route == "film_second"
                and os.getenv("LEGACY_FILM_SECOND_ENABLED", "false").lower() != "true"):
            report.extend(["", f"## {page_name}", "HELD: Film Second is inactive; legacy history is retained."])
            continue
        source_account = source_publish_accounts.get(route)
        route_catalog_key = "instagram_source_" + route if source_account else source
        if scope and route != scope:
            continue
        if video_recovery_only and route not in {"film", "toonzone"}:
            continue
        if rescue_only and route not in _AUDITED_IG_V3_FILES:
            continue
        report.extend(["", f"## {page_name}"])
        if verified_pages is not None and page_name not in verified_pages:
            report.append("HELD: this account failed identity preflight; other accounts continue.")
            record_error("meta_account", "account_preflight_held", route=route)
            continue
        if not route_enabled(route):
            report.append("HELD: existing route/rights switch is disabled.")
            continue
        page = pages.get(page_name)
        if not page:
            report.append("HELD: Meta page not available.")
            record_error("meta_account", "meta_account_missing", route=route)
            continue
        ig_enabled = not (route == "gonle" and route_paused("gonle_ig")) and not (route == "daily_laugh" and route_paused("daily_laugh_instagram"))
        platforms = ["facebook"] + (["instagram"] if page.get("instagram_id") and route != "film_second" and ig_enabled else [])
        if tarladaki_ig_once:
            platforms = [p for p in platforms if p == "instagram"]
            if not platforms:
                raise RuntimeError("One-shot Instagram identity is not linked")
        if video_recovery_only:
            platforms = ["instagram"] if "instagram" in platforms else []
            if not platforms:
                report.append("RECOVERY HELD: linked Instagram identity unavailable.")
                continue
        if source_account:
            platforms = [platform for platform in platforms
                         if platform in source_account["target_platforms"]]
        if rescue_only:
            if "instagram" not in platforms:
                report.append("HELD: audited IG rescue requires linked Instagram identity.")
                continue
            platforms = ["instagram"]
        clock = route_clock(route, now)
        try:
            histories = {}
            for p in platforms:
                cache_key = (page_name, p)
                if cache_key not in history_cache:
                    history_cache[cache_key] = graph_rows(page, p)
                histories[p] = history_cache[cache_key]
                # Keep validation inside this account's failure boundary even
                # when a different history adapter is injected by a caller.
                for row in histories[p]:
                    timestamp(row)
        except (RuntimeError, ValueError, TypeError, KeyError) as exc:
            report.append("HELD: account history unavailable; other routes continue.")
            record_error("meta_history", "meta_history_unavailable",
                         route=route, error=exc)
            continue
        season1_receipts_by_part = {}
        season2_approved = False
        if route == "toonzone":
            from toonzone_season1_gate import season1_receipts, season2_release_allowed
            season1_check = season1_receipts(
                [v for name, v in catalogs[source].items() if name.lower().endswith(".mp4")],
                catalogs["covers"], state,
                {p: histories.get(p, []) for p in ("facebook", "instagram")})
            save(ROOT / "toonzone-season1-live-receipts.json", season1_check)
            season1_receipts_by_part = {
                (row["slot"], row["platform"]): row
                for row in season1_check["rows"]}
            season2_approved = season2_release_allowed(
                season1_check,
                owner_release=os.getenv("TOONZONE_SEASON2_RELEASE_ENABLED", "false").lower() == "true")
            report.append(
                "ToonZone S01E04–12: "
                f'{season1_check["verified_platform_receipts"]}/72 archived IDs seen in live Meta history; '
                f'Season 2 release={"approved" if season2_approved else "held"}.')
            if not season1_check["all_verified"]:
                first_unverified = next(
                    (r for r in season1_check["rows"] if r["status"] != "verified_in_history"), None)
                if first_unverified:
                    report.append(
                        f'PRIORITY Season 1: {first_unverified["slot"]} '
                        f'{first_unverified["platform"]} reason={first_unverified["reason"]}; '
                        'do not infer deletion or blindly re-upload.')
        caption_indexes = {p: index_history_captions(rows) for p, rows in histories.items()}
        remote = {p: index[0] for p, index in caption_indexes.items()}
        ambiguous_captions = {p: index[1] for p, index in caption_indexes.items()}
        for platform, rows in histories.items():
            count = sum(route_clock(route, timestamp(row)).date() == clock.date() for row in rows)
            report.append(f"{platform}: published_today={count}, history_records={len(rows)}")
            if route in UNORDERED:
                report.append("READ ONLY IDENTITY: " + json.dumps(
                    {"route": route, "platform": platform,
                     **read_only_identity_report(state, route, platform, rows)}, sort_keys=True))
        # Match uncertain intents by the exact platform caption before deciding.
        for key, entry in state["entries"].items():
            if entry["route"] != route or entry["platform"] not in platforms:
                continue
            if route in UNORDERED and key.split(":", 2)[-1] in OWNER_HOLD_IDS:
                continue  # Exact owner-held records remain untouched.
            caption_hash = entry.get("caption_hash")
            # Fixed TXT repeats on every clip: caption is not a source identity.
            # Remote caption matching must NEVER convert its uncertain intent to done.
            if entry.get("archive_replay") or entry.get("caption_source") == "account-fixed-txt":
                continue
            if entry["status"] != "done" and caption_hash in ambiguous_captions[entry["platform"]]:
                report.append("HELD: previous uncertain intent matches multiple remote posts.")
                continue
            match = remote[entry["platform"]].get(caption_hash)
            if entry["status"] != "done" and match:
                # A Film caption match is not proof of which Drive source was
                # posted. Keep old intents unresolved until exact source proof.
                if route in {"film", "film_second"}:
                    report.append("HELD: Film caption candidate requires exact source evidence.")
                    continue
                if route in UNORDERED:
                    report.append("HELD: caption candidate requires exact source evidence; no receipt inferred.")
                    continue
                try:
                    confirmed_id, confirmed_day = history_publication_match(route, match)
                except RuntimeError:
                    report.append("HELD: previous intent matched a post with invalid ID or timestamp.")
                    continue
                if conflicting_done_post_source(
                        state["entries"], key, route, entry["platform"], confirmed_id):
                    report.append("HELD: caption matches an existing post from a different source ID.")
                    continue
                entry.update(
                    status="done", post_id=confirmed_id, day=confirmed_day,
                    reconciled_in_run_id=os.getenv("GITHUB_RUN_ID", ""),
                    reconciliation_proof="unique_platform_history_caption",
                )
                if entry.get("instagram_source_sha256"):
                    try:
                        _record_instagram_source_publication(
                            entry, entry["platform"], "published", post_id=confirmed_id,
                            published_at=entry.get("published_at_utc"),
                        )
                    except Exception:
                        report.append("WARNING: a reconciled Instagram source post could not be mirrored to Neon.")
        counts = {p: max(
            sum(route_clock(route, timestamp(row)).date() == clock.date() for row in histories[p]),
            ledger_daily_count(state, route, p, clock.date().isoformat())
        ) for p in platforms}
        if rescue_only:
            # An exact orphaned prepublish attempt is independent of the daily
            # account quota. Exact caption reconciliation still runs above.
            counts = {p: 0 for p in platforms}
        due = target_count(route, now)
        if video_recovery_only:
            # Recovery checks only the exact, previously rejected ordered
            # source. It does not open a normal publication slot or advance
            # the series queue.
            counts = {p: 0 for p in platforms}
            due = 1
        if film_gap_once and route == "film":
            # The first release already published five parts on both platforms.
            # Raise the OWNER-ONLY temporary planning ceiling by five; never
            # change normal per-account targets or any provider rate limits.
            due = max(counts.values(), default=0) + 5
            report.append("OWNER ONCE: only En Buyuk Saban Parts 6-10, no new posts outside gap.")
        if film_ten_once and route == "film":
            # Ten *new, distinct* Part 1-10 sources, not ten quota slots
            # consumed by other Film posts earlier today. Per-source ledger
            # and provider dedupe still apply, so nothing is blindly reposted.
            due = max(counts.values(), default=0) + 10
            report.append("OWNER ONE-SHOT: up to ten En Buyuk Saban parts (1-10) on primary Film Meta routes.")
        if os.getenv("CATCHUP_BATCH_DATE") != day and not ((film_ten_once or film_gap_once) and route == "film"):
            batch_limit = bounded_catchup_limit(
                route, due, counts, clock,
                enabled=not tarladaki_ig_once and os.getenv("AUTO_BACKFILL_ENABLED", "false").lower() == "true")
        if due == 0:
            report.append("NOT DUE: publication hours have not started for this route's local day.")
            continue
        if all(counts[p] >= due for p in platforms):
            report.append("Daily target already complete.")
            continue
        files = catalogs[route_catalog_key]
        videos = [v for n, v in files.items() if n.lower().endswith(".mp4")]
        # Humor pages share one Drive folder. Their runners may execute at
        # the same time, so ownership must be stable without a race or shared
        # in-memory ledger; existing historical posts are still reconciled.
        if scope and route in {"tarladaki", "penguen"}:
            videos = [v for v in videos if owned_humor_source(route, v["id"], v.get("name"))]
        source_assets_by_id = {}
        held_source_plan_count = 0
        if source_account:
            try:
                from instagram_source_store import connect, create_daily_plan, migrate
                with connect() as source_conn:
                    migrate(source_conn)
                    source_plan = create_daily_plan(
                        source_conn, route=route, local_day=clock.date().isoformat(),
                        daily_new=source_account["daily_new"],
                        daily_archive=source_account["daily_archive"],
                        max_per_source=source_account.get("max_per_source_per_day", 2),
                        content_keywords=source_account.get("content_keywords", []),
                    )
                for pool in ("new", "archive"):
                    for asset in source_plan["selected"][pool]:
                        if asset.get("plan_status") in {"published", "intent", "uncertain"}:
                            held_source_plan_count += 1
                            continue
                        source_assets_by_id[asset["drive_video_id"]] = {
                            "sha256": asset["sha256"], "pool": pool,
                            "source_username": asset["source_username"],
                        }
                report.append(
                    "Instagram source 3+3 plan: "
                    f'new={len(source_plan["selected"]["new"])}/{source_account["daily_new"]}, '
                    f'archive={len(source_plan["selected"]["archive"])}/{source_account["daily_archive"]}, '
                    f'deficit_new={source_plan["deficit"]["new"]}, '
                    f'deficit_archive={source_plan["deficit"]["archive"]}; '
                    f'intake_mp4={sum(name.lower().endswith(".mp4") for name in catalogs[route_catalog_key])}'
                    f', held_plan_items={held_source_plan_count}'
                )
                ordered_ids = [asset["drive_video_id"]
                               for pool in ("new", "archive")
                               for asset in source_plan["selected"][pool]
                               if asset["drive_video_id"] in source_assets_by_id]
                by_id = {video["id"]: video for video in videos}
                videos = [dict(by_id[file_id], instagram_source_sha256=source_assets_by_id[file_id]["sha256"],
                               instagram_source_pool=source_assets_by_id[file_id]["pool"],
                               instagram_source_username=source_assets_by_id[file_id]["source_username"])
                          for file_id in ordered_ids if file_id in by_id]
                missing_ids = [file_id for file_id in ordered_ids if file_id not in by_id]
                if missing_ids:
                    report.append(f"HELD: {len(missing_ids)} planned source assets are missing from the isolated Drive folder.")
            except Exception as exc:
                report.append("HELD: Instagram source daily plan unavailable; no source video will be published.")
                record_error("instagram_source_plan", "source_daily_plan_unavailable",
                             route=route, error=exc, safe_to_retry=True)
                continue
        if rescue_only:
            videos = [v for v in videos if v["name"] == _AUDITED_IG_V3_FILES[route]]
        other_humor_hashes = set()
        if route in {"tarladaki", "penguen"}:
            # Match the existing normal publisher's explicit TP activation gate.
            # Shared files are consumed globally across both humor accounts.
            other_name = ROUTES["penguen" if route == "tarladaki" else "tarladaki"][1]
            other_page = pages.get(other_name)
            if not other_page:
                report.append("HELD: other shared-humor account history unavailable.")
                continue
            try:
                for p in ("facebook", "instagram"):
                    if p == "instagram" and not other_page.get("instagram_id"):
                        continue
                    ck = (other_name, p)
                    if ck not in history_cache:
                        history_cache[ck] = graph_rows(other_page, p)
                    other_humor_hashes.update(caption_key(r.get("description") or r.get("caption")) for r in history_cache[ck])
            except RuntimeError as exc:
                report.append("HELD: " + str(exc))
                record_error("shared_account_history", "meta_history_unavailable",
                             route=route, error=exc)
                continue
            videos = [v for v in videos if not any(
                k.endswith(":" + v["id"]) and e["route"] in {"tarladaki", "penguen"} and e["route"] != route
                for k, e in state["entries"].items())]
        replay_videos = None
        if source == "film":
            videos = [v for v in videos if parse_order(Path(v["name"]).stem, "film")]
            if film_part8_local_only_export_hold(route, files, state["entries"]):
                # The export has an exact local-only hold, not a failed Meta
                # upload. Try the separate original Part 8 source instead;
                # never clear, recategorize or retry the held export.
                videos = [v for v in videos if v["name"] != "Bickin_Part_8 (1).mp4"]
                report.append(
                    "QUARANTINE: Bickin Part 8 export held before Meta POST; "
                    "original source stays subject to all publish safety gates."
                )
            videos.sort(key=lambda v: (not v["name"].lower().startswith("yoksul_1986_"), parse_order(Path(v["name"]).stem, "film")))
            # The ordinary first-pass series handoff does not erase the historical catalog.
            replay_videos = list(videos)
            # Explicit owner handoff after Bıçkın 8 proved visually duplicated
            # Part 3. Reconcile historical ledger and remote history as usual,
            # but plan ONLY the complete fresh series. No old intent is reset.
            if os.getenv("FILM_HANDOFF_TO_EN_BUYUK_SABAN", "false").lower() == "true":
                from film_series_transition import switch_film_source
                videos = switch_film_source(route, videos, files)
                if film_gap_once and route == "film":
                    # Part 1-5 have already posted; never plan duplicates.
                    allowed = {f"En_Buyuk_Saban_Part_{i}.mp4" for i in range(6, 11)}
                    videos = [video for video in videos if video["name"] in allowed]
                    if len(videos) != 5:
                        raise RuntimeError("film_gap_source_selection_incomplete")
                if film_ten_once and route == "film":
                    # Exclude Part 11+ even if the daily accounting target is
                    # higher because of already-published unrelated videos.
                    allowed = {f"En_Buyuk_Saban_Part_{i}.mp4" for i in range(1, 11)}
                    videos = [video for video in videos if video["name"] in allowed]
                    if len(videos) != 10:
                        raise RuntimeError("film_ten_source_selection_incomplete")
                report.append(
                    "FILM HANDOFF: complete En_Buyuk_Saban Part 1-32 selected; "
                    "historical Bickin/Yoksul receipts preserved and checked.")
        elif source == "toonzone":
            videos = [v for v in videos if parse_order(Path(v["name"]).stem, "cartoon")]
            videos.sort(key=lambda v: parse_order(Path(v["name"]).stem, "cartoon"))
        else:
            videos.sort(key=lambda v: v["name"])
        if video_recovery_only:
            eligible_sources = {
                (entry.get("file"), entry.get("source_id"))
                for entry in state["entries"].values()
                if isinstance(entry, dict)
                and entry.get("route") == route
                and entry.get("platform") == "instagram"
                and ordered_recovery_window(entry)
            }
            videos = [video for video in videos
                      if (video.get("name"), str(video.get("id") or "")) in eligible_sources]
            if not videos:
                report.append("RECOVERY: no eligible ordered video inside its two-hour window.")
                # This quarter-hour probe is not a normal publication slot.
                # With no exact rejected source to recover, do not fabricate a
                # missing daily publication or send a queue-blocked alert.
                continue
        selected = None
        route_selected = 0
        blocked_platforms = set()
        planned_film_parts = set()
        for item in videos:
            if route in UNORDERED and str(item["id"]) in OWNER_HOLD_IDS:
                report.append("OWNER HOLD: source permanently quarantined; no automatic release.")
                continue
            if source == "toonzone":
                order = parse_order(Path(item["name"]).stem, "cartoon")
                if order and order[0] >= 2 and not season2_approved:
                    report.append(
                        "HELD: ToonZone Season 2 cannot start before all 36 Season 1 "
                        "E04–E12 parts have 72 current verified Facebook/Instagram "
                        "IDs and a separate owner release.")
                    break
                if order and order[0] == 1 and 4 <= order[1] <= 12:
                    slot = f"S01E{order[1]:02d} Part{order[2]}"
                    held_platforms = toonzone_archived_id_blockers(
                        slot, platforms, season1_receipts_by_part)
                    if held_platforms:
                        blocked_platforms.update(held_platforms)
                        report.append(
                            "HELD: " + slot + " archived post ID is not visible in "
                            "current Meta history for " + ",".join(held_platforms)
                            + "; keep those destinations blocked. Other platforms "
                            "may continue only from their own verified history."
                        )
                        if all(platform in blocked_platforms for platform in platforms):
                            break
            available = [p for p in platforms if p not in blocked_platforms]
            route_target = due if (route == "film" and (film_ten_once or film_gap_once)) else target_count(route, now)
            if not available or all(counts[p] + planned_counts.get((route, p), 0) >= route_target for p in available):
                break
            if all(seed_done(route, p, item["name"]) or state["entries"].get(f"{route}:{p}:{item['id']}", {}).get("status") == "done" for p in available):
                continue
            if quarantined_unordered_local_failure(
                    route, item, state, available, clock.date().isoformat()):
                # Verified earlier local ffprobe failure: no Meta POST occurred.
                # A different clean clip may fill the daily slot instead.
                report.append("QUARANTINE: exact source failed local MP4 preparation in a prior run; no blind media retry.")
                continue
            if source == "toonzone":
                ep = list(parse_order(Path(item["name"]).stem, "cartoon")[:2])
                today_episode = state["episode_days"].get(day)
                if today_episode and today_episode != ep:
                    if (ep < today_episode or
                            not toonzone_episode_confirmed(state, videos, today_episode)):
                        report.append("HELD: previous ToonZone episode lacks four confirmed parts on both platforms.")
                        break
                    report.append("ROLLOVER: completed ToonZone episode; continue in order within the remaining daily quota.")
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    captions, origin = copies(route, item, files, Path(tmp))
            except (RuntimeError, UnicodeError, ValueError) as exc:
                report.append("HELD TXT/caption: " + str(exc))
                record_error("txt_caption", "txt_unavailable", route=route,
                             video=item["name"], error=exc, safe_to_retry=True)
                if source in {"film", "toonzone"}:
                    break
                continue
            # Freeze exact text across retries/reconciliation when a new tag
            # policy was used. Old intents retain their original text/hash.
            for p in platforms:
                prior = state["entries"].get(f"{route}:{p}:{item['id']}", {})
                if isinstance(prior.get("publish_caption"), str):
                    captions[p] = prior["publish_caption"]
            if other_humor_hashes and any(caption_key(c) in other_humor_hashes for c in captions.values()):
                continue
            pending = []
            held = False
            skip_unproven_candidate = False
            collision_proofs = {}
            for p in platforms:
                if p in blocked_platforms:
                    continue
                key = f"{route}:{p}:{item['id']}"
                existing = state["entries"].get(key, {})
                from film_owner_deferred import film17_disposition, preserve_deferred
                disposition = film17_disposition(route, p, item, existing)
                if disposition == "defer":
                    if not audit:
                        preserve_deferred(existing)
                    report.append("OWNER DEFERRED: En_Buyuk_Saban Part 17 Instagram; "
                                  "original uncertain receipt retained; no retry; next eligible part may proceed.")
                    continue
                if disposition == "hold":
                    report.append("HELD: owner-deferred Film Part 17 source identity is unverified; no upload.")
                    held = True
                    continue
                if existing.get("archive_replay") and existing.get("status") != "done":
                    # A previous replay has reused text; do not infer its receipt or retry it.
                    skip_unproven_candidate = True
                    continue
                if tarladaki_ig_once and existing:
                    continue  # Never retry an old source or ambiguous container in the one-shot.
                cap_hash = caption_key(captions[p])
                if (existing.get("route") == route
                        and existing.get("platform") == p
                        and existing.get("file") == item["name"]
                        and can_advance_past_local_visual_hold(route, existing)):
                    # A source rejected locally before any Meta POST stays
                    # quarantined even if its caption also matches old posts.
                    # Check this before caption ambiguity can stop the queue.
                    skip_unproven_candidate = True
                    report.append("QUARANTINE: proven local-only visual duplicate; look for next unique clip.")
                    continue
                if (route == "film" and p == "instagram" and existing
                        and existing.get("status") == "uncertain"
                        and existing.get("reconciliation_conflict") == "post_id_belongs_to_other_source"):
                    try:
                        identical_alias = proven_film_ig_source_alias(
                            item, existing, route, p, files, state["entries"],
                            histories[p], duplicate_fingerprints)
                    except RuntimeError as exc:
                        report.append("HELD film source identity: " + str(exc))
                        held = True
                        continue
                    if identical_alias:
                        # Retain old container/intent and the original real
                        # post owner. Never count, reassign or re-upload alias.
                        report.append(
                            "SOURCE ALIAS VERIFIED: identical film bytes belong "
                            "to an existing real Instagram post; old intent held.")
                        continue
                if not existing and source == "film":
                    try:
                        duplicate = verified_film_duplicate(
                            item, route, p, files, state["entries"], histories[p],
                            duplicate_fingerprints,
                        )
                    except RuntimeError as exc:
                        report.append("HELD film duplicate verification: " + str(exc))
                        record_error("source_video", "source_or_cover_preparation_failed",
                                     route=route, platform=p, video=item["name"], error=exc,
                                     safe_to_retry=True)
                        held = True
                        continue
                    if duplicate:
                        state["entries"][key] = duplicate
                        report.append(f"DUPLICATE VERIFIED: {item['name']} {p}; existing post_id={duplicate['post_id']}; no new upload.")
                        continue
                # Only NEW unordered sources can use this exception. Every
                # matching Meta ID must be bound to independently verified
                # source bytes and visual evidence; the upload checks the new
                # actual bytes against that evidence before any provider POST.
                if (not existing and route in {"tarladaki", "penguen", "gonle", "daily_laugh"}
                        and origin != "account-fixed-txt"
                        and os.getenv("ADVANCED_DEDUPE_ENABLED", "false").lower() == "true"
                        and (cap_hash in ambiguous_captions[p] or cap_hash in remote[p])):
                    from archive_replay import caption_collision_proof
                    proof = caption_collision_proof(state, route, p, str(item["id"]),
                                                    histories[p], cap_hash, caption_key)
                    if proof:
                        collision_proofs[p] = proof
                if (origin != "account-fixed-txt" and cap_hash in ambiguous_captions[p]
                        and p not in collision_proofs):
                    if (source == "film" and
                            confirmed_existing_film_post_amid_caption_reuse(
                                existing, route, p, histories[p])):
                        # Part 13 has two real post IDs using one caption.
                        # They must not halt the ordered sequence or become
                        # candidates for another upload.
                        report.append(
                            "EXISTING VERIFIED: exact Film post ID, remote "
                            "timestamp and caption match; no new upload.")
                        continue
                    if quarantine_unordered_ig_source(route, p, item, existing, cap_hash):
                        # Exact pre-publish rejection: preserve the ambiguous
                        # source on both platforms, but inspect a new candidate.
                        skip_unproven_candidate = True
                        report.append("QUARANTINE: rejected IG source has ambiguous caption; preserve intent.")
                        continue
                    if (source == "humor" and
                            facebook_can_continue_past_ig_rejection(route, p, existing)):
                        # An ambiguous old IG caption must not globally block
                        # independently deduped Facebook work. Keep IG stopped
                        # and never publish this ambiguous source on either side.
                        blocked_platforms.add("instagram")
                        skip_unproven_candidate = True
                        report.append("HELD Instagram ambiguous source; Facebook may continue independently.")
                        continue
                    if (source == "gonle" or
                            (source in {"humor", "daily_laugh"}
                             and existing.get("status") not in {"intent", "uncertain", "held"})):
                        # Several real posts use this caption, but none proves
                        # which Drive file was sent. Even a partial existing
                        # ledger must not stop unrelated unordered candidates.
                        # Preserve its evidence; never invent or replace an ID.
                        report.append(f"SKIP {page_name} {item['name']} {p}: repeated remote caption; source unverified; preserve prior intent.")
                        skip_unproven_candidate = True
                    else:
                        report.append("HELD: multiple Meta posts share the same caption; manual reconciliation required.")
                        held = True
                    continue
                match = (None if origin == "account-fixed-txt" or p in collision_proofs
                         else remote[p].get(cap_hash))
                if (match and existing.get("status") in {"uncertain", "intent"}
                        and conflicting_done_post_source(
                            state["entries"], key, route, p, str(match.get("id") or ""))):
                    report.append("HELD: remote post ID already belongs to another source; no caption-only reconciliation.")
                    if source in {"film", "toonzone"}:
                        held = True
                    else:
                        skip_unproven_candidate = True
                    continue
                if existing.get("status") == "done" or seed_done(route, p, item["name"]) or match:
                    if match:
                        try:
                            confirmed_id, confirmed_day = history_publication_match(route, match)
                        except RuntimeError:
                            report.append("HELD: remote caption match lacks valid post ID or timestamp.")
                            held = True
                            continue
                        if existing and existing.get("status") in {"intent", "uncertain"}:
                            if route in {"film", "film_second"}:
                                report.append("HELD: unresolved Film source identity requires byte evidence.")
                                held = True
                                continue
                            if route in UNORDERED:
                                report.append("HELD: unresolved source identity requires byte evidence; no receipt inferred.")
                                skip_unproven_candidate = True
                                continue
                            state["entries"][key].update(
                                status="done", post_id=confirmed_id, day=confirmed_day,
                                reconciled_in_run_id=os.getenv("GITHUB_RUN_ID", ""),
                                reconciliation_proof="unique_platform_history_caption",
                            )
                            if item.get("instagram_source_sha256"):
                                try:
                                    _record_instagram_source_publication(
                                        item, p, "published", post_id=confirmed_id,
                                        published_at=(match.get("created_time") or match.get("timestamp")),
                                    )
                                except Exception:
                                    report.append("WARNING: a reconciled Instagram source post could not be mirrored to Neon.")
                        elif not existing:
                            # Same caption is NOT proof that this video was posted.
                            # Unordered routes may reuse texts. Quarantine this
                            # candidate across both platforms and try another;
                            # ordered Film/ToonZone must retain their position.
                            if source in {"humor", "gonle", "daily_laugh"}:
                                report.append(f"SKIP {page_name} {item['name']} {p}: remote caption already exists; source unverified.")
                                skip_unproven_candidate = True
                            else:
                                report.append("HELD: remote caption matches but source identity is unverified.")
                                held = True
                    continue
                if not audit:
                    # Owner 15 Dec: EXPIRED containers are terminal; do not
                    # reserve any new upload from the historic recovery paths.
                    bind_legacy_ig_container(route, p, item, existing, page)
                    if p == "instagram" and existing.get("status") == "uncertain":
                        live_container_status = refresh_pre_publish_container_status(
                            route, existing, page, history_reconciled=True,
                        )
                        if live_container_status:
                            report.append(
                                f"READ ONLY: refreshed prior Instagram container status: "
                                f"{live_container_status}."
                            )
                if (p == "instagram" and route in UNORDERED | {"film"}
                        and (existing.get("failure") or {}).get("container_status") == "EXPIRED"
                        and existing.get("status") != "done"):
                    report.append("HELD: EXPIRED container; preserve original intent, never retry.")
                    if route in UNORDERED:
                        skip_unproven_candidate = True
                    else:
                        held = True
                    continue
                # Historical compact IG uploads that failed *before*
                # media_publish were incorrectly treated as uncertain forever.
                # Reclassify only exact, persisted pre-publish HTTP400 evidence,
                # after successfully reading the remote account's history.
                # One alternate encoder is permitted, never an ambiguous POST.
                prior_failure = existing.get("failure") if isinstance(existing, dict) else None
                if (not audit and p == "instagram" and existing.get("status") == "uncertain"
                        and existing.get("caption_hash") == cap_hash
                        and isinstance(prior_failure, dict)
                        and not audited_ig_v3_eligible(route, p, item["name"], existing)
                        and not audited_ig_v4_eligible(route, p, item["name"], existing)
                        and not audited_avanak_part10_recovery_eligible(route, p, item, existing)):
                    prior = SimpleNamespace(
                        stage=prior_failure.get("stage"),
                        http_status=prior_failure.get("http_status"),
                        code=prior_failure.get("graph_code"),
                        subcode=prior_failure.get("graph_subcode"),
                        container_status=prior_failure.get("container_status"),
                    )
                    previous_attempts = existing.get("prepublish_retry_count", 0)
                    if known_pre_publish_media_rejection(prior, route, previous_attempts):
                        existing.update(status="ready", prepublish_retry_count=previous_attempts + 1)
                        report.append(
                            f"RECOVERY: {item['name']} instagram previously rejected "
                            "before media_publish; next profile queued after history reconciliation."
                        )
                if (not audit and existing.get("caption_hash") == cap_hash
                        and audited_ig_v3_eligible(
                            route, p, item["name"], existing)):
                    # Remote history was read successfully and no unique or
                    # ambiguous caption match was found above. Old 400 belongs
                    # to the binary upload stage BEFORE media_publish. Preserve
                    # all Facebook results and allow one new 720p/96k encode.
                    existing.update(status="ready", prepublish_retry_count=2,
                                    recovery_profile_override=1)
                    report.append(
                        f"RECOVERY V3: {item['name']} instagram audited "
                        "pre-media_publish HTTP 400; one low-bitrate attempt."
                    )
                if (not audit and existing.get("caption_hash") == cap_hash
                        and audited_ig_v4_eligible(route, p, item["name"], existing)):
                    existing.update(status="ready", prepublish_retry_count=3,
                                    recovery_profile_override=0)
                    report.append(
                        f"RECOVERY V4: {item['name']} instagram 180s compact "
                        "profile validated FINISHED in no-publish test."
                    )
                if (not audit and existing.get("caption_hash") == cap_hash
                        and audited_avanak_part10_recovery_eligible(route, p, item, existing)):
                    existing.update(status="ready", prepublish_retry_count=2,
                                    recovery_profile_override=1)
                    report.append(
                        "RECOVERY: audited Avanak Apti Part 10 binary rejection; "
                        "one bounded 720p/96k attempt after remote reconciliation."
                    )
                # One owner-authorized Film Part 8 recheck. The old hold was
                # local-only (no Meta POST) and remains preserved in the
                # previous scoped artifacts. A fresh remote-history read and
                # exact source SHA are mandatory; visual comparison runs again
                # on source bytes BEFORE any provider upload.
                if (not audit and route == "film"
                        and os.getenv("FILM_PART8_STRICT_RECHECK_ENABLED") == "true"):
                    from film_part8_recovery import eligible_original_held
                    if eligible_original_held(item, existing):
                        existing["status"] = "ready"
                        existing["film_part8_recheck_candidate"] = True
                        report.append(
                            "RECOVERY: original Bickin Part 8 had local-only "
                            "visual hold; require extended exact-source comparison "
                            "before any Meta upload.")
                if existing and existing.get("status") != "ready":
                    report.append(f"HELD: {item['name']} {p} has an uncertain previous intent.")
                    # A green GitHub run is NOT proof these queues are healthy.
                    # Once per Istanbul day while still blocked, emit an
                    # actionable alert without retrying the Meta POST.
                    if (not audit and not can_advance_past_local_visual_hold(route, existing)
                            and previous_intent_alert_due(existing, now)):
                        record_error("previous_intent_hold", "unreconciled_previous_intent",
                                     route=route, platform=p, video=item["name"],
                                     status="uncertain")
                        existing["hold_alerted_at"] = now.isoformat()
                    if quarantine_unordered_facebook_source(route, p, item, existing, cap_hash):
                        # The Facebook binary upload was definitively rejected
                        # before the finish/publish request. Keep its exact
                        # ledger row, but let this unordered feed choose a new clip.
                        skip_unproven_candidate = True
                        report.append("QUARANTINE: exact Facebook video upload rejected; inspect next unordered source.")
                    elif quarantine_unordered_ig_source(route, p, item, existing, cap_hash):
                        # Unordered humor may use another unique clip while the
                        # exact binary-rejected source stays quarantined on
                        # both platforms. No retry, resume or intent deletion.
                        skip_unproven_candidate = True
                        report.append("QUARANTINE: exact unresolved humor source; look for another unique clip.")
                    elif can_advance_past_local_visual_hold(route, existing):
                        # Humor accounts also have no serial predecessor. A
                        # fingerprint-confirmed local-only duplicate must not
                        # block their next independent item indefinitely.
                        # Preserve the original held row and every real post.
                        skip_unproven_candidate = True
                        report.append("QUARANTINE: proven local-only visual duplicate; look for next unique clip.")
                    elif (source in {"gonle", "daily_laugh"}
                            and existing.get("status") == "held"
                            and (existing.get("failure") or {}).get("external_post_attempted") is False):
                        # These feeds have no episode order. An old unresolved
                        # source is protected on both platforms, while another
                        # independently deduped clip may fill the daily slot.
                        skip_unproven_candidate = True
                        report.append("QUARANTINE: unresolved unordered source preserved; inspect next candidate.")
                    elif facebook_can_continue_past_ig_rejection(route, p, existing):
                        # After a proven failed binary upload with its one safe
                        # IG retry consumed, keep IG in its original blocked
                        # position. Later Facebook-only parts may proceed.
                        blocked_platforms.add("instagram")
                        report.append(
                            "HELD Instagram sequence; Facebook may continue "
                            "independently without changing the IG intent."
                        )
                    else:
                        held = True
                    continue
                target = due if (film_ten_once or film_gap_once) and route == "film" else target_count(route, now)
                today_count = sum(route_clock(route, timestamp(row)).date() == clock.date() for row in histories[p])
                confirmed_in_ledger = ledger_daily_count(state, route, p, clock.date().isoformat())
                today_count = 0 if (rescue_only or video_recovery_only) else max(today_count, confirmed_in_ledger)
                # A tick catches up one item per account; no all-night busy polling.
                if today_count + planned_counts.get((route, p), 0) >= target:
                    continue
                if (route == "film" and
                        (p, film_canonical_part(item["name"])) in planned_film_parts):
                    # Only one unproven same-part source may enter this batch;
                    # two differently named Drive copies are not two safe slots.
                    report.append("HELD: film part already planned for this platform in this run.")
                    continue
                pending.append(p)
            if held:
                break
            if skip_unproven_candidate:
                # A matched/ambiguous remote caption means no trustworthy
                # Drive-file identity: never upload this candidate to either
                # platform. An unrelated clean candidate may still be planned.
                continue
            if not pending:
                continue
            if quarantined_unordered_local_failure(
                    route, item, state, pending, clock.date().isoformat()):
                # Quotas or an existing publication can leave only a subset
                # of route platforms pending. Preserve the exact local-only
                # failure after every history/uncertain-intent guard above;
                # do not reserve the same broken preparation again.
                report.append("QUARANTINE: exact pending platforms failed local preparation in a prior run; inspect another unordered source.")
                continue
            # Dedupe with the original TXT first; decorate only genuinely new
            # intents, before their exact publication hashes are persisted.
            for p in pending:
                if origin != "account-fixed-txt" and not state["entries"].get(f"{route}:{p}:{item['id']}"):
                    captions[p] = prepare_caption(captions[p], route, Path(item["name"]).stem, p)
            if any((route, p, caption_key(captions[p])) in planned_caption_hashes
                   for p in pending):
                # Remote history is a snapshot taken before this batch. A
                # second Drive alias must not bypass the caption check.
                # Hold the whole clip rather than guessing its source identity.
                report.append("HELD: identical caption already reserved by another "
                              "Drive source in this run; no second Meta upload.")
                continue
            selected = dict(item, route=route, page=page_name, platforms=pending, captions=captions, caption_source=origin)
            if any(p in collision_proofs for p in pending):
                selected["caption_collision_proofs"] = {p: collision_proofs[p] for p in pending
                                                        if p in collision_proofs}
            if (route == "film" and item["name"] == "Bickin_Part_8.mp4"
                    and pending and all(
                        state["entries"].get(f"{route}:{p}:{item['id']}", {})
                        .get("film_part8_recheck_candidate") is True
                        for p in pending)):
                selected["film_part8_strict_recheck"] = True
            ig_entry = state["entries"].get(f"{route}:instagram:{item['id']}", {})
            if "instagram" in pending and ig_entry.get("container_resume"):
                if pending != ["instagram"]:
                    report.append("HELD: existing container requires isolated Instagram recovery.")
                    continue
                selected["resume_container_id"] = ig_entry["container_resume"]["container_id"]
            if "instagram" in pending and not tarladaki_ig_once:
                _, selected_tags = enhance_instagram_caption(captions["instagram"], route, Path(item["name"]).stem)
                if selected_tags:
                    selected["instagram_user_tags"] = selected_tags
            if source == "toonzone":
                cover = catalogs["covers"].get(Path(item["name"]).stem + ".png")
                if cover and str(cover.get("id") or "").strip():
                    selected["cover_id"] = cover["id"]
                else:
                    required_png = Path(item["name"]).stem + ".png"
                    # Previously a green workflow silently skipped every video
                    # in this ordered series. Record the actionable first gap.
                    report.append(
                        "HELD: exact ToonZone cover missing; "
                        + "source=" + json.dumps(item["name"], ensure_ascii=False)
                        + "; required_png=" + json.dumps(required_png, ensure_ascii=False)
                        + "; fallback disabled."
                    )
                    record_error("toonzone_cover", "cover_missing",
                                 route=route, video=item["name"])
                    break
                state["episode_days"][day] = ep
            if item.get("instagram_source_sha256"):
                source_cover = files.get(Path(item["name"]).stem + ".jpg")
                if source_cover and str(source_cover.get("id") or "").strip():
                    selected["cover_id"] = source_cover["id"]
                else:
                    report.append("HELD: Instagram source video has no matching prepared cover image.")
                    record_error("instagram_source_cover", "cover_missing",
                                 route=route, video=item["name"])
                    continue
            report.append(f"NEXT: {item['name']}; caption_source={origin}; platforms={','.join(pending)}")
            if source == "toonzone":
                report.append("Caption preview: " + captions[pending[0]][:450].replace("\n", " "))
            if not audit:
                for p in pending:
                    key = f"{route}:{p}:{item['id']}"
                    old_resume = state["entries"].get(key, {}).get("container_resume")
                    old_attempts = state["entries"].get(key, {}).get("prepublish_retry_count", 0)
                    old_started = state["entries"].get(key, {}).get("recovery_started_at_utc")
                    old_deadline = state["entries"].get(key, {}).get("recovery_deadline_utc")
                    old_expired = state["entries"].get(key, {}).get("expired_container_recovery")
                    old_source_sha256 = state["entries"].get(key, {}).get("source_sha256")
                    state["entries"][key] = {
                        "route": route, "platform": p, "status": "intent",
                        "caption_hash": caption_key(captions[p]), "file": item["name"],
                        "source_id": str(item["id"]),
                        "publish_caption": captions[p], "caption_source": origin,
                        "day": clock.date().isoformat(), "run_id": os.environ["GITHUB_RUN_ID"],
                        "prepublish_retry_count": old_attempts,
                    }
                    if p in collision_proofs:
                        state["entries"][key]["caption_collision_proof"] = collision_proofs[p]
                    if isinstance(old_started, str):
                        state["entries"][key]["recovery_started_at_utc"] = old_started
                    if isinstance(old_deadline, str):
                        state["entries"][key]["recovery_deadline_utc"] = old_deadline
                    if item.get("instagram_source_sha256"):
                        state["entries"][key].update({
                            "instagram_source_sha256": item["instagram_source_sha256"],
                            "instagram_source_pool": item["instagram_source_pool"],
                            "instagram_source_username": item["instagram_source_username"],
                            "instagram_source_required_platforms": item["instagram_source_required_platforms"],
                            "instagram_source_local_day": item["instagram_source_local_day"],
                        })
                    if isinstance(old_source_sha256, str) and len(old_source_sha256) == 64:
                        state["entries"][key]["source_sha256"] = old_source_sha256
                    if p == "instagram" and old_resume:
                        state["entries"][key]["container_resume"] = old_resume
                    if p == "instagram" and old_expired:
                        state["entries"][key]["expired_container_recovery"] = old_expired
                plans.append(selected)
                for p in pending:
                    planned_caption_hashes.add((route, p, caption_key(captions[p])))
                    planned_counts[(route, p)] = planned_counts.get((route, p), 0) + 1
                    if route == "film":
                        planned_film_parts.add((p, film_canonical_part(item["name"])))
                if (route in _AUDITED_IG_V3_FILES and
                        item["name"] == _AUDITED_IG_V3_FILES[route] and
                        "instagram" in pending and
                        state["entries"][f"{route}:instagram:{item['id']}"]
                        .get("prepublish_retry_count") == 2):
                    # One IG-only recovery and one separate FB part can be
                    # scheduled on the same tick. Never skip the next IG part.
                    blocked_platforms.add("instagram")
            route_selected += 1
            if route_selected >= batch_limit:
                fb_due = (not audit and route in _AUDITED_IG_V3_FILES
                          and "instagram" in blocked_platforms
                          and "facebook" in platforms
                          and "facebook" not in blocked_platforms
                          and planned_counts.get((route, "facebook"), 0) < batch_limit
                          and counts.get("facebook", 0) < target_count(route, now))
                if not fb_due:
                    break
        if (selected is None and not audit and not source_account and not rescue_only
                and not video_recovery_only and not tarladaki_ig_once
                and not film_ten_once and not film_gap_once
                and os.getenv("GITHUB_RUN_ATTEMPT") == "1"):
            from archive_replay import reserve_replay
            def original_replay_caption(video, platform):
                with tempfile.TemporaryDirectory() as tmp:
                    text, _origin = copies(route, video, files, Path(tmp))
                return text[platform]

            replay = reserve_replay(
                state, route, page_name, replay_videos if replay_videos is not None else videos,
                platforms, counts, due, histories, clock.date().isoformat(),
                os.environ["GITHUB_RUN_ID"], caption_key,
                lambda row: route_clock(route, timestamp(row)).date().isoformat(),
                original_replay_caption)
            if replay:
                plans.append(replay)
                selected = replay
                report.append("ARCHIVE REPLAY: " + replay["name"] + "; platforms=" + ",".join(replay["platforms"]))
        if selected is None:
            report.append("No eligible unpublished item below the daily target.")
            # An empty/blocked queue below a due target is an operational
            # deficit, not a successful no-op. Journal every due tick;
            # delivery is deduplicated separately after notification ACK.
            # Ordinary NOT DUE and already-complete ticks never reach here.
            alert_days = state.setdefault("queue_alert_days", {})
            local_day = clock.date().isoformat()
            # Old publication holds can persist for days and their original
            # notification may already be deduplicated. They must not hide
            # today's missing publications; keep the held records untouched.
            if not audit:
                record_error("planning_queue", "no_eligible_content", route=route,
                             safe_to_retry=True)
                alert_days[route] = local_day
    save(STATE, state)
    save(PLAN, plans)
    from content_stock import build_stock, stock_markdown
    stocks = build_stock(catalogs, state, scoped_routes,
                         {r: (4 if r == 'toonzone' else 5)
                          for r in ROUTES}, unavailable=unavailable_catalogs,
                         generated_caption_dirs=generated_caption_dirs)
    save(ROOT / 'content-stock.json', {'measured_at': now.isoformat(), 'accounts': stocks})
    report.extend(['', stock_markdown(stocks)])
    summary = "\n".join(report) + "\n"
    (ROOT / "report.md").write_text(summary, encoding="utf-8")
    print(summary, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        out.write(summary)


class MP4MissingMoov(RuntimeError):
    """Source MP4 has no sample index. No Meta upload can repair its bytes."""
    diagnostic_code = "missing_moov_atom"


def verify_source_video(path):
    """Reject truncated or nonvideo MP4s before either Facebook or IG POST."""
    try:
        info = probe(path)
        streams = info.get("streams", [])
        fmt = info.get("format", {})
        duration = float(fmt.get("duration", 0))
        if not any(stream.get("codec_type") == "video" for stream in streams):
            raise ValueError("no-video-stream")
        if not (0 < duration < 10800):
            raise ValueError("invalid-video-duration")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeError("MP4 medya ön doğrulaması başarısız: " + type(exc).__name__) from None
    except Exception as exc:
        # An actual ffprobe decode failure may be the MP4's missing moov
        # index (confirmed for Daily Laugh 195.mp4). Distinguish it from
        # transient tool errors WITHOUT reading or logging ffprobe stderr.
        if type(exc).__name__ == "CalledProcessError":
            try:
                from instagram_media_compat import mp4_atom_structure
                atoms = mp4_atom_structure(path)
                if atoms["moov_offset"] is None:
                    raise MP4MissingMoov("missing_moov_atom") from None
            except MP4MissingMoov:
                raise
            except (OSError, ValueError, KeyError, TypeError):
                pass
        raise RuntimeError("MP4 medya doğrulaması çalıştırılamadı: " + type(exc).__name__) from None
    return True


def _source_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_verified_publication_video(file_id, path):
    """Validate the downloaded MP4, with one alternate read if it is unreadable."""
    video = download(file_id, path)
    for attempt in range(2):
        try:
            with video.open("rb") as source:
                if source.read(8)[4:8] != b"ftyp":
                    raise RuntimeError("Source is not MP4")
            verify_source_video(video)
            return video
        except RuntimeError:
            video.unlink(missing_ok=True)
            if attempt:
                raise
            print("İndirilen MP4 doğrulanamadı; bir kez alternatif Drive indirmesi deneniyor.", flush=True)
            video = direct_public_drive(file_id, path)
            if video is None:
                raise


def pending_publication_platforms(item, state):
    """Validate a persisted plan against its ledger before any download or POST."""
    platforms = item.get("platforms")
    if not isinstance(platforms, list) or len(platforms) != len(set(platforms)):
        raise RuntimeError("Publication plan platform list invalid")
    pending = []
    for platform in platforms:
        if platform not in {"facebook", "instagram"}:
            raise RuntimeError("Publication plan platform invalid")
        key = f"{item['route']}:{platform}:{item['id']}"
        entry = state.get("entries", {}).get(key)
        if not isinstance(entry, dict):
            raise RuntimeError("Publication intent missing")
        if entry.get("status") == "done":
            if not str(entry.get("post_id") or "").strip():
                raise RuntimeError("Completed publication has no confirmed ID")
            continue
        if entry.get("status") != "intent":
            raise RuntimeError("Publication requires a fresh reconciled intent")
        caption = item.get("captions", {}).get(platform)
        if not isinstance(caption, str) or not caption.strip():
            raise RuntimeError("Publication caption missing")
        # Older imported intents may lack optional identity fields. New
        # planner entries always persist them; never bypass a present binding.
        if entry.get("caption_hash") and entry["caption_hash"] != caption_key(caption):
            raise RuntimeError("Publication caption differs from persisted intent")
        if entry.get("publish_caption") is not None and entry["publish_caption"] != caption:
            raise RuntimeError("Publication text differs from persisted intent")
        if entry.get("file") and entry["file"] != item.get("name"):
            raise RuntimeError("Publication source differs from persisted intent")
        if entry.get("run_id") and entry["run_id"] != os.getenv("GITHUB_RUN_ID"):
            raise RuntimeError("Publication intent belongs to another run")
        pending.append(platform)
    return pending


def _record_instagram_source_publication(item, platform, status, *, post_id=None,
                                         published_at=None, error_code=None):
    if not item.get("instagram_source_sha256"):
        return
    from instagram_source_store import connect, record_platform_result
    with connect() as conn:
        record_platform_result(
            conn, route=item["route"], platform=platform,
            sha256=item["instagram_source_sha256"], status=status,
            post_id=post_id, published_at=published_at, error_code=error_code,
            local_day=item.get("instagram_source_local_day"),
            required_platforms=item.get("instagram_source_required_platforms"),
        )


def ordered_predecessors_confirmed(plans, index, item, state):
    """Do not POST a later serial part until earlier planned parts have IDs."""
    if item.get("route") not in {"film", "film_second", "toonzone"}:
        return True
    for prior in plans[:index]:
        if prior.get("route") != item["route"]:
            continue
        if not prior.get("platforms") or not prior.get("id") or not prior.get("name"):
            return False
        for platform in prior["platforms"]:
            if platform not in {"facebook", "instagram"}:
                return False
            row = state.get("entries", {}).get(
                f"{prior['route']}:{platform}:{prior['id']}")
            if (not isinstance(row, dict) or row.get("status") != "done"
                    or not str(row.get("post_id") or "").strip()
                    or row.get("file") != prior["name"]):
                return False
    return True


def hold_unattempted_ordered_successor(item, state):
    """Release only this run's intact, never-POSTed intents to safe planning."""
    for platform in item.get("platforms", []):
        if platform not in {"facebook", "instagram"}:
            continue
        row = state.get("entries", {}).get(
            f"{item.get('route')}:{platform}:{item.get('id')}")
        caption = item.get("captions", {}).get(platform)
        if (isinstance(row, dict) and isinstance(caption, str)
                and row.get("status") == "intent"
                and row.get("run_id") == os.getenv("GITHUB_RUN_ID")
                and row.get("file") == item.get("name")
                and row.get("caption_hash") == caption_key(caption)):
            row.update(status="ready", failure={
                "reason": "ordered_predecessor_unconfirmed",
                "safe_to_repost": True, "external_post_attempted": False})


def publish():
    scope = account_scope()
    state = json.loads(STATE.read_text())
    from archive_replay import UNORDERED, OWNER_HOLD_IDS, quarantined, replay_visual_safe, live_replay_safe
    plans = json.loads(PLAN.read_text())
    if os.getenv("TARLADAKI_IG_ONCE") == "true":
        from publisher_one_shot_gate import tarladaki_ig_window
        if not tarladaki_ig_window() or os.getenv("GITHUB_RUN_ATTEMPT") != "1":
            raise RuntimeError("One-shot Instagram authorization expired")
        if (scope != "tarladaki" or not isinstance(plans, list) or len(plans) != 1
                or not isinstance(plans[0], dict) or plans[0].get("route") != "tarladaki"
                or plans[0].get("platforms") != ["instagram"] or plans[0].get("resume_container_id")):
            raise RuntimeError("One-shot requires exactly one fresh Tarladaki Instagram plan")
    if scope and (not isinstance(plans, list) or any(
            not isinstance(item, dict) or item.get("route") != scope
            for item in plans)):
        # Never trust a stale or foreign plan, even if an artifact is valid.
        raise RuntimeError("Isolated worker received an out-of-scope publication plan")
    pages = {p["page_name"]: p for p in load_meta_auth()["pages"]}
    verified_pages = preflight_verified_pages()
    failures = []
    for index, original_item in enumerate(plans):
        item = dict(original_item)
        if verified_pages is not None and item.get("page") not in verified_pages:
            failures.append(str(item.get("route", "unknown")) + ": account preflight held")
            record_error("publication_preflight", "account_preflight_held",
                         route=item.get("route"), video=item.get("name"))
            continue
        if not ordered_predecessors_confirmed(plans, index, item, state):
            # An earlier serial part failed or is unconfirmed. Never begin
            # this part's download or Meta POST, and preserve prior evidence.
            hold_unattempted_ordered_successor(item, state)
            save(STATE, state)
            failures.append(str(item.get("route", "unknown"))
                            + ": later ordered part held; predecessor unconfirmed")
            continue
        try:
            item["platforms"] = pending_publication_platforms(item, state)
        except (RuntimeError, KeyError, TypeError) as exc:
            failures.append(str(item.get("route", "unknown")) + ": publication intent validation failed")
            record_error("publication_preflight", "intent_validation_failed",
                         route=item.get("route"), video=item.get("name"), error=exc)
            continue
        if not item["platforms"]:
            continue
        if ((item["route"] in UNORDERED and str(item["id"]) in OWNER_HOLD_IDS)
                or (item.get("archive_replay") and quarantined(state, item["id"]))):
            failures.append(item["page"] + ": permanent owner quarantine")
            record_error("publication_preflight", "permanent_source_quarantine",
                         route=item["route"], video=item["name"], safe_to_retry=False)
            save(STATE, state)
            continue
        page = pages.get(item["page"])
        if page is None:
            failures.append(str(item.get("route", "unknown")) + ": account identity unavailable")
            record_error("publication_preflight", "meta_account_missing",
                         route=item.get("route"), video=item.get("name"))
            continue
        if item.get("resume_container_id"):
            try:
                if not publish_existing_ig_intent(item, page, state):
                    failures.append(item["page"] + " instagram: existing container not FINISHED")
            except Exception as exc:
                failures.append(item["page"] + " instagram: existing container reconciliation " + type(exc).__name__)
                record_error("instagram_publish", "existing_container_reconciliation_failed",
                             route=item["route"], platform="instagram", video=item["name"], error=exc)
                save(STATE, state)
            continue
        if item["route"] == "toonzone" and (
                item.get("generate_toonzone_cover") or not item.get("cover_id")):
            # Also reject a stale or forged archived plan. Do not treat the
            # synthetic fallback's presence as permission to upload.
            failures.append("ToonZone: exact original Drive cover required")
            for platform in item["platforms"]:
                entry = state["entries"].get(f"toonzone:{platform}:{item['id']}")
                if isinstance(entry, dict) and entry.get("status") == "intent":
                    entry["status"] = "ready"
                    entry["failure"] = {"reason": "exact_owner_cover_required",
                                        "safe_to_repost": True}
            save(STATE, state)
            continue
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            source_fingerprint = None
            quality_diagnostic = None
            try:
                video = download_verified_publication_video(item["id"], temp / "source.mp4")
                expected_source_sha = item.get("instagram_source_sha256")
                if expected_source_sha and _source_sha256(video) != expected_source_sha:
                    raise RuntimeError("Instagram source Drive bytes do not match the Neon hash")
                from operational_enhancements import bind_source_integrity
                if not bind_source_integrity(item, state, video):
                    failures.append(item["page"] + ": source changed; held before Meta upload")
                    record_error("source_video", "source_content_changed",
                                 route=item["route"], video=item["name"], safe_to_retry=False)
                    save(STATE, state)
                    continue
                # Persist the immutable source digest before any external POST.
                save(STATE, state)
                if os.getenv('MEDIA_QUALITY_ENABLED', 'false').lower() == 'true':
                    from media_quality import inspect_video, safe_failure_code
                    try:
                        quality = inspect_video(video)
                    except Exception as exc:
                        quality_diagnostic = safe_failure_code(exc)
                        save(ROOT / 'quality' / (item['id'] + '.json'),
                             {'status': 'held', 'reason': 'quality_check_failed',
                              'check_code': quality_diagnostic,
                              'source_id': item['id']})
                        raise RuntimeError('Local media quality gate held source') from None
                    save(ROOT / 'quality' / (item['id'] + '.json'), quality)
                if item.get("approved_md5"):
                    checksum = hashlib.md5(video.read_bytes()).hexdigest()
                    if checksum != item["approved_md5"]:
                        raise RuntimeError("Human-approved content checksum mismatch")
                from archive_replay import is_reserved_replay
                replay = is_reserved_replay(item, state, os.getenv("GITHUB_RUN_ID", ""))
                if item.get("archive_replay") and not replay:
                    raise RuntimeError("Archive replay reservation invalid")
                checked_replay = replay  # normal Film publication remains unchanged
                collision_required = any(
                    state["entries"][f"{item['route']}:{p}:{item['id']}"].get("caption_collision_proof") is not None
                    or p in item.get("caption_collision_proofs", {}) for p in item["platforms"])
                if (checked_replay or collision_required
                        or (not replay and os.getenv("ADVANCED_DEDUPE_ENABLED", "false").lower() == "true")):
                    from media_similarity import visual_fingerprint, visual_fingerprint_stream_recovery
                    source_fingerprint = (visual_fingerprint_stream_recovery(video)
                                          if item["route"] in {"tarladaki", "penguen", "gonle", "daily_laugh"}
                                          else visual_fingerprint(video))
                digest = _source_sha256(video)
                if ((item["route"] in UNORDERED and str(item["id"]) in OWNER_HOLD_IDS)
                        or (checked_replay and not all(replay_visual_safe(
                            state, item["route"], p, str(item["id"]), digest, source_fingerprint)
                            for p in item["platforms"]))):
                    for p in item["platforms"]:
                        state["entries"][f"{item['route']}:{p}:{item['id']}"].update(
                            status="held", failure={"reason": "cycle_or_quarantine_identity_held",
                                                    "external_post_attempted": False,
                                                    "safe_to_repost": False})
                    record_error("source_video", "cycle_or_quarantine_identity_held",
                                 route=item["route"], video=item["name"], safe_to_retry=False)
                    save(STATE, state)
                    continue
                if checked_replay:
                    # Use fresh GET evidence; no extra POSTs or retry attempts.
                    # A stale plan or an externally posted, unknown latest
                    # video is not sufficient evidence for another round.
                    route = item["route"]
                    actual_day = route_clock(route, datetime.now(TR)).date().isoformat()
                    allowed = all(
                        state["entries"][f"{route}:{p}:{item['id']}"].get("day") == actual_day
                        and live_replay_safe(state, route, p, str(item["id"]), digest,
                                             source_fingerprint, graph_rows(page, p), actual_day,
                                             lambda row: publication_day(route, row), timestamp)
                        for p in item["platforms"])
                    if not allowed:
                        for p in item["platforms"]:
                            state["entries"][f"{route}:{p}:{item['id']}"].update(
                                status="held", failure={"reason": "live_replay_evidence_unverified",
                                                        "external_post_attempted": False,
                                                        "safe_to_repost": False})
                        record_error("source_video", "live_replay_evidence_unverified",
                                     route=route, video=item["name"], safe_to_retry=False)
                        save(STATE, state)
                        continue
                if collision_required:
                    from archive_replay import distinct_caption_source, proof_still_bound
                    if any(
                            (p in item.get("caption_collision_proofs", {}) or
                             state["entries"][f"{item['route']}:{p}:{item['id']}"].get("caption_collision_proof") is not None)
                            and not (
                                item.get("caption_collision_proofs", {}).get(p) ==
                                state["entries"][f"{item['route']}:{p}:{item['id']}"].get("caption_collision_proof")
                                and proof_still_bound(state, item["route"], p,
                                                      item["caption_collision_proofs"][p])
                                and distinct_caption_source(item["caption_collision_proofs"][p],
                                                            str(item["id"]), _source_sha256(video),
                                                            source_fingerprint))
                            for p in item["platforms"]):
                        for p in item["platforms"]:
                            state["entries"][f"{item['route']}:{p}:{item['id']}"].update(
                                status="held", failure={"reason": "caption_collision_identity_unverified",
                                                        "external_post_attempted": False,
                                                        "safe_to_repost": False})
                        record_error("source_video", "caption_collision_identity_unverified",
                                     route=item["route"], video=item["name"], safe_to_retry=False)
                        save(STATE, state)
                        continue
                from subtitle_pipeline import prepare_subtitles
                video, subtitle_receipt = prepare_subtitles(
                    video, item["route"], ROOT / "subtitles" / item["route"] / item["id"])
                save(ROOT / "subtitles" / item["route"] / item["id"] / "receipt.json", subtitle_receipt)
                if item.get("cover_id"):
                    cover = download(item["cover_id"], temp / "cover.png")
                    if item["route"] == "toonzone":
                        # Validate actual original PNG bytes, not just Drive
                        # filename/ID, before sending any bytes to Meta.
                        from toonzone_cover_acceptance import png_identity
                        png_identity(cover)
                    video = create_instagram_cover_video(
                        video, cover, temp / "covered.mp4",
                        preserve_full_cover=(item["route"] == "toonzone"),
                    )
                elif item.get("generate_toonzone_cover"):
                    raise RuntimeError("toonzone_synthetic_cover_forbidden")
            except Exception as exc:
                failures.append(item["page"] + ": " + type(exc).__name__ + ": " + _sanitize_meta_text(str(exc))[:400])
                for platform in item["platforms"]:
                    key = f"{item['route']}:{platform}:{item['id']}"
                    state["entries"][key].update(
                        status="ready",
                        failure={"reason": "source_or_cover_preparation_failed",
                                 "error_type": type(exc).__name__,
                                 "media_diagnostic": (
                                     "missing_moov_atom"
                                     if isinstance(exc, MP4MissingMoov)
                                     else quality_diagnostic or "N/A"),
                                 "safe_to_repost": True},
                    )
                for platform in item["platforms"]:
                    record_error("source_video", "source_or_cover_preparation_failed",
                                 route=item["route"], platform=platform,
                                 video=item["name"], error=exc, safe_to_retry=True,
                                 media_diagnostic=(
                                     "missing_moov_atom"
                                     if isinstance(exc, MP4MissingMoov)
                                     else quality_diagnostic or ""))
                save(STATE, state)
                continue
            if item.get("film_part8_strict_recheck") and source_fingerprint is None:
                # No dedupe evidence is not permission to upload Bickin 8.
                failures.append("Film Part 8: extended duplicate check unavailable")
                for p in item["platforms"]:
                    state["entries"][f"{item['route']}:{p}:{item['id']}"].update(
                        status="held", failure={"reason": "extended_visual_check_unavailable",
                                                "external_post_attempted": False,
                                                "safe_to_repost": False})
                save(STATE, state)
                continue
            if source_fingerprint is not None:
                from media_similarity import hold_visual_duplicate
                if item.get("film_part8_strict_recheck"):
                    from film_part8_recovery import audit_part8_before_publish
                    try:
                        _checked_fp, proof = audit_part8_before_publish(
                            item, state, temp / "source.mp4",
                            download_verified_publication_video, temp)
                    except (OSError, RuntimeError, ValueError) as exc:
                        film_hold_reason = (
                            "film_part8_source_visually_duplicate"
                            if str(exc) == "film_part8_source_visually_duplicates_part3"
                            else "film_part8_strict_recheck_held"
                        )
                        # The original three-frame hold is still authoritative
                        # unless the stronger source-vs-source proof passes.
                        if not hold_visual_duplicate(item, state, source_fingerprint):
                            for p in item["platforms"]:
                                state["entries"][f"{item['route']}:{p}:{item['id']}"].update(
                                    status="held",
                                    failure={"reason": film_hold_reason,
                                             "external_post_attempted": False,
                                             "safe_to_repost": False})
                        record_error("source_video", film_hold_reason,
                                     route=item["route"], video=item["name"],
                                     error=exc, safe_to_retry=False)
                        save(STATE, state)
                        continue
                    for p in item["platforms"]:
                        row = state["entries"][f"{item['route']}:{p}:{item['id']}"]
                        row["visual_fingerprint"] = source_fingerprint
                        row["part8_strict_dedupe_proof"] = proof
                    save(STATE, state)
                elif hold_visual_duplicate(item, state, source_fingerprint):
                    # A potentially duplicated source is held for human review,
                    # never retried automatically. Preserve every prior post.
                    # The local-only duplicate hold is expected safety, not a provider failure.
                    # Journal it, but do not turn unrelated successful posts into a red run.
                    record_error("source_video", "visual_duplicate_review",
                                 route=item["route"], video=item["name"],
                                 safe_to_retry=False)
                    save(STATE, state)
                    continue
                # Persist the fingerprint alongside each existing archived
                # intent before any external upload attempt.
                save(STATE, state)
            # Instagram transcoding is local preparation, not a Meta API
            # upload. If it fails, mark only Instagram ready to try the next
            # safe scheduled run. Facebook can still publish independently.
            prepared_ig = None
            if "instagram" in item["platforms"]:
                try:
                    upload_entry = state["entries"][f"{item['route']}:instagram:{item['id']}"]
                    retry_count = upload_entry.get("prepublish_retry_count", 0)
                    ordered_route = item["route"] in {"film", "toonzone"}
                    ordered_profile = (
                        ordered_recovery_profile_index(retry_count) if ordered_route else None
                    )
                    if ordered_route:
                        override = upload_entry.get("recovery_profile_override")
                        if type(override) is int and 0 <= override < 5:
                            ordered_profile = override
                    alternate_compact_profile = (
                        ordered_route and ordered_profile == 1
                    )
                    # Bounded, different FFmpeg encodings for short Reels.
                    # We never change Facebook state or replay media_publish.
                    short_recovery_v3 = (
                        retry_count == 2 and
                        item["route"] in {"tarladaki", "penguen", "daily_laugh", "gonle"}
                    )
                    gonle_alt_vertical = (
                        item["route"] == "gonle" and retry_count == 1
                    )
                    prepared_ig = prepare_instagram_upload(
                        video, temp / "instagram.mp4",
                        # 29 Oct: 167.mp4 rejected after a 15 MB 1080p first
                        # pass. Keep full duration; start short routes at 720p.
                        short_reel=(retry_count == 0 and item["route"] in {
                            "tarladaki", "penguen", "daily_laugh"}),
                        # 24-25 Oct: repeated Meta HTTP 400 ProcessingFailedError
                        # despite a valid faststart stream-copy remux. Re-encode
                        # short humour/Daily Reels to 30fps H.264 + AAC instead.
                        prefer_remux=item["route"] not in {"tarladaki", "penguen", "daily_laugh"},
                        film_compact=(
                            (ordered_route and ordered_profile == 0
                             and item["route"] in {"film", "film_second"})
                            or (not ordered_route and not short_recovery_v3
                                and not gonle_alt_vertical
                                and (item["route"] in {"film", "film_second", "gonle"}
                                     or retry_count > 0))
                        ),
                        toonzone_compact=(
                            item["route"] == "toonzone" and ordered_profile == 0
                        ),
                        # Rotate through validated profiles, then repeat
                        # the cycle only after a terminal pre-publish rejection.
                        recovery_v4=(ordered_route and ordered_profile == 2 and not (
                            retry_count == 2
                            and item["route"] in _AUDITED_IG_V3_FILES
                            and item["name"] == _AUDITED_IG_V3_FILES[item["route"]]
                        )),
                        # Apparent MP4/codec compliance did not prevent the
                        # repeated short-Reels rupload ProcessingFailedError.
                        # Always encode first-pass humour/Daily reels into a
                        # controlled H.264/AAC bitstream, even if ffprobe says
                        # the original is compliant. Other routes keep their
                        # established profiles and one-shot retry gates.
                        force_transcode=(
                            alternate_compact_profile or gonle_alt_vertical
                            or (ordered_route and ordered_profile != 0)
                            or short_recovery_v3
                            or item["route"] in {"tarladaki", "penguen", "daily_laugh"}
                        ),
                        recovery_v3=(
                            short_recovery_v3
                            # Film/ToonZone's alternate encoder previously fell
                            # through to 1080p/4M (95 MB for a 7 MB source).
                            # Use the existing bounded 720p/1.8M/96k profile.
                            or alternate_compact_profile
                            or (retry_count == 2 and
                                item["route"] in _AUDITED_IG_V3_FILES and
                                item["name"] == _AUDITED_IG_V3_FILES[item["route"]])
                        ),
                        recovery_v5=(ordered_route and ordered_profile == 4),
                    )
                    if item["route"] == "toonzone":
                        # Historical five live IG thumbnails disagree with
                        # their original Drive PNGs. Block NEW IG uploads unless
                        # the final transcoded MP4 actually begins with this
                        # exact part's cover; never touch archived done posts.
                        from toonzone_cover_acceptance import verify_prepared_instagram_first_frame
                        verify_prepared_instagram_first_frame(cover, prepared_ig)
                except Exception as exc:
                    key = f"{item['route']}:instagram:{item['id']}"
                    state["entries"][key].update(
                        status="ready", failure={"reason": "media_preparation_failed",
                                                 "error_type": type(exc).__name__,
                                                 "safe_to_repost": True},
                    )
                    failures.append(item["page"] + " instagram: local media preparation "
                                    + type(exc).__name__ + " (no Meta upload attempted)")
                    record_error("instagram_preparation", "media_preparation_failed",
                                 route=item["route"], platform="instagram",
                                 video=item["name"], error=exc, safe_to_retry=True)
                    save(STATE, state)
            for platform in item["platforms"]:
                if platform == "instagram" and prepared_ig is None:
                    continue
                key = f"{item['route']}:{platform}:{item['id']}"
                if item.get("instagram_source_sha256"):
                    try:
                        _record_instagram_source_publication(item, platform, "intent")
                    except Exception as exc:
                        entry = state["entries"][key]
                        entry.update(status="ready", failure={
                            "reason": "source_publication_intent_not_persisted",
                            "error_type": type(exc).__name__, "safe_to_repost": True,
                        })
                        failures.append(item["page"] + " " + platform + ": source intent not persisted")
                        record_error("instagram_source_publication", "source_publication_intent_not_persisted",
                                     route=item["route"], platform=platform,
                                     video=item["name"], safe_to_retry=True)
                        save(STATE, state)
                        continue
                try:
                    # Persist the point of no blind retry BEFORE the external
                    # write. A crash/replayed publish step must reconcile first.
                    state["entries"][key]["status"] = "uncertain"
                    save(STATE, state)
                    if platform == "facebook":
                        post = upload_facebook_reel(page, str(video), item["captions"][platform])
                    else:
                        tag_options = ({"user_tags": item["instagram_user_tags"]}
                                       if item.get("instagram_user_tags") else {})
                        if item["route"] == "toonzone":
                            # Select the locally proven first frame explicitly.
                            # Only the next new Reel receives this option.
                            tag_options["thumb_offset"] = 0
                        post = upload_instagram_reel(
                            page, str(prepared_ig), item["captions"][platform],
                            append_store_link=False, **tag_options,
                        )
                    if not post:
                        raise RuntimeError("Publication has no post ID")
                    state["entries"][key].update(
                        status="done", post_id=str(post),
                        published_at_utc=datetime.now(timezone.utc).isoformat(),
                        publication_run_id=os.getenv("GITHUB_RUN_ID", ""),
                    )
                    state["entries"][key].pop("failure", None)
                    if item.get("instagram_source_sha256"):
                        try:
                            _record_instagram_source_publication(
                                item, platform, "published", post_id=str(post),
                                published_at=state["entries"][key]["published_at_utc"],
                            )
                        except Exception as exc:
                            # The confirmed post ID remains authoritative in
                            # link-state-result even if Neon is temporarily down.
                            failures.append(item["page"] + " " + platform + ": Neon receipt mirror failed")
                            record_error("instagram_source_publication", "source_publication_receipt_failed",
                                         route=item["route"], platform=platform,
                                         video=item["name"], error=exc, safe_to_retry=True)
                    print(json.dumps({"page": item["page"], "file": item["name"], "platform": platform, "post_id": str(post)}, ensure_ascii=False), flush=True)
                except Exception as exc:
                    # Never blindly repeat a Meta POST, including HTTP 400.
                    # A rejected API request and a timed-out *accepted* upload
                    # are indistinguishable without remote reconciliation.
                    diagnostic = classify_meta_failure(exc)
                    entry = state["entries"][key]
                    previous = entry.get("prepublish_retry_count", 0)
                    if (platform == "instagram" and isinstance(exc, MetaAPIError)
                            and known_pre_publish_media_rejection(exc, item["route"], previous)):
                        # Only a terminal, proven pre-publish rejection reaches
                        # here. Ordered series keep the exact part at queue
                        # head for a bounded two-hour rapid recovery window.
                        if item["route"] in {"film", "toonzone"}:
                            next_retry_count = previous + 1
                            started = entry.get("recovery_started_at_utc")
                            try:
                                start_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
                                if start_dt.tzinfo is None:
                                    raise ValueError("timezone required")
                            except (AttributeError, TypeError, ValueError):
                                start_dt = datetime.now(timezone.utc)
                                started = start_dt.isoformat()
                            entry["recovery_started_at_utc"] = started
                            entry["recovery_deadline_utc"] = (
                                start_dt.astimezone(timezone.utc) + timedelta(hours=2)
                            ).isoformat()
                            failure = dict(
                                diagnostic,
                                recovery_next_profile=next_retry_count,
                                recovery_action="retry_same_ordered_video",
                            )
                            failure["recovery_profile_index"] = ordered_recovery_profile_index(next_retry_count)
                            entry.pop("recovery_profile_override", None)
                            entry.update(status="ready", prepublish_retry_count=next_retry_count,
                                         failure=failure)
                        else:
                            # Unordered feeds skip only this rejected source;
                            # the next unique clip remains eligible.
                            entry.update(status="held", video_quarantined=True,
                                         failure=dict(diagnostic,
                                                      recovery_action="skip_this_video"))
                    elif (platform == "facebook" and isinstance(exc, MetaAPIError)
                          and known_facebook_binary_media_rejection(exc, item["route"])):
                        # Code 6000 on the raw binary upload response is a
                        # confirmed pre-finish rejection. Never quarantine a
                        # start/finish, auth, permission, rate, or ambiguous error.
                        entry.update(status="held", video_quarantined=True,
                                     failure=dict(diagnostic,
                                                  recovery_action="skip_this_video"))
                    else:
                        entry.update(status="uncertain", failure=diagnostic)
                    safe = str(exc) if isinstance(exc, MetaAPIError) else type(exc).__name__
                    failures.append(item["page"] + " " + platform + ": " + safe)
                    record_error(f"{platform}_publish", diagnostic["reason"],
                                 route=item["route"], platform=platform,
                                 video=item["name"], error=exc,
                                 status=entry["status"],
                                 safe_to_retry=entry["status"] == "ready")
                    if item.get("instagram_source_sha256"):
                        source_status = "error" if entry["status"] == "ready" else "uncertain"
                        try:
                            _record_instagram_source_publication(
                                item, platform, source_status,
                                error_code=str(diagnostic.get("reason") or "publish_failed"),
                            )
                        except Exception as ledger_exc:
                            failures.append(item["page"] + " " + platform + ": Neon failure receipt could not be saved")
                            record_error("instagram_source_publication", "source_publication_failure_receipt_failed",
                                         route=item["route"], platform=platform,
                                         video=item["name"], error=ledger_exc, safe_to_retry=True)
                finally:
                    save(STATE, state)
    if failures:
        print("HELD failures: " + "; ".join(failures), flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("audit", "plan", "publish"))
    action = parser.parse_args().action
    if action == "publish":
        publish()
    else:
        plan(audit=action == "audit")

