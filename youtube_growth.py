"""Read-only YouTube growth research and fail-closed pre-publication review.

No provider write, model request, media download, or credential lookup. The
review consumes a bounded owner-supplied evidence document, never infers
copyright clearance, and never invents CTR or retention.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
from statistics import median

ROUTES = frozenset({"tarladaki", "penguen", "daily_laugh", "gonle"})
ACCOUNT_ROUTES = {"🌱 Tarladaki Fasulye": "tarladaki", "🐧 Beyinsiz Penguen": "penguen",
                  "❤️ Gönle Düşen": "gonle", "😂 Daily Laugh Lab": "daily_laugh"}
MIN_SCORE = 80
MAX_EVIDENCE_BYTES = 256 * 1024
EVIDENCE = Path("link-runtime/youtube-growth-evidence.json")
REPORT = Path("link-runtime/youtube-growth-report.json")
RESEARCH = Path("link-runtime/youtube-growth-research.json")
HISTORY_LIMIT = 256 * 1024 * 1024
HEX = re.compile(r"[a-f0-9]{64}\Z")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def valid_text(value, max_len=1000):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= max_len


def valid_hash(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def finite(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def load_evidence(path=EVIDENCE):
    try:
        supplied = os.getenv("YOUTUBE_GROWTH_EVIDENCE_JSON")
        if supplied is not None and supplied.strip():
            raw = supplied.encode("utf-8")
        else:
            path = Path(path)
            if path.stat().st_size > MAX_EVIDENCE_BYTES:
                return {}
            raw = path.read_bytes()
        if len(raw) > MAX_EVIDENCE_BYTES:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema") != 1:
            return {}
        return data["reviews"] if isinstance(data.get("reviews"), dict) else {}
    except (OSError, ValueError, UnicodeError, TypeError):
        return {}


def outlier_signal(samples, fmt, niche):
    """Fixed first-seven-day view counts, same documented format/niche.

    At least five unique public-metadata or owner-export references; never
    rate-normalize mismatched observation windows or equate Shorts with long-form.
    """
    if not isinstance(samples, list) or not 5 <= len(samples) <= 50:
        return None
    seen, views, channels = set(), [], set()
    for row in samples:
        if not isinstance(row, dict):
            return None
        ident = row.get("video_id")
        if (not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", ident)
                or ident in seen or row.get("format") != fmt or row.get("niche") != niche
                or not valid_text(row.get("channel_id"), 100)
                or row.get("source") != "owner_export_or_public_verified"
                or not finite(row.get("observed_hours"), 156, 180)
                or type(row.get("views")) is not int or row["views"] < 0):
            return None
        seen.add(ident)
        channels.add(row["channel_id"])
        views.append(row["views"])
    if len(channels) != 1:
        return None
    baseline = median(views)
    if baseline <= 0:
        return None
    return round(max(views) / baseline, 2)


def historical_metrics(row, fmt):
    if not isinstance(row, dict) or row.get("source") != "owner_youtube_analytics":
        return None
    if row.get("format") != fmt or type(row.get("video_count")) is not int or row["video_count"] < 5:
        return None
    if fmt == "shorts":
        stayed, viewed = row.get("stayed_to_watch_pct"), row.get("average_percentage_viewed")
        if not finite(stayed, 0, 100) or not finite(viewed, 0, 1000):
            return None
        return {"stayed_to_watch_pct": stayed, "average_percentage_viewed": viewed,
                "video_count": row["video_count"]}
    ctr, retention = row.get("impressions_ctr_pct"), row.get("retention_30s_pct")
    if not finite(ctr, 0, 100) or not finite(retention, 0, 100):
        return None
    return {"impressions_ctr_pct": ctr, "retention_30s_pct": retention,
            "video_count": row["video_count"]}


def assess(route, source_id, caption, evidence):
    """Return a receipt only for exactly bound, owner-reviewed original/licensed content."""
    if route not in ROUTES or not isinstance(source_id, str) or not isinstance(caption, str):
        return {"status": "held", "reasons": ["invalid_candidate"], "score": None}
    key = route + ":" + source_id
    record = evidence.get(key) if isinstance(evidence, dict) else None
    if not isinstance(record, dict):
        return {"status": "held", "reasons": ["missing_review_evidence"], "score": None}
    reasons, score = [], 0
    if record.get("owner_reviewed") is not True or record.get("caption_sha256") != digest(caption):
        reasons.append("review_binding_unverified")
    if not valid_hash(record.get("media_sha256")) or not valid_hash(record.get("thumbnail_sha256")):
        reasons.append("asset_hash_missing")
    rights = record.get("rights")
    if not isinstance(rights, dict) or any(
            rights.get(part) not in ("owner_created", "licensed_verified", "public_domain_verified")
            for part in ("video", "audio", "thumbnail")) or not valid_text(rights.get("evidence_ref")):
        reasons.append("rights_unverified")
    if record.get("originality_reviewed") is not True:
        reasons.append("originality_unverified")
    fmt, niche = record.get("format"), record.get("niche")
    if fmt not in ("shorts", "longform") or not valid_text(niche, 100):
        reasons.append("format_or_niche_unverified")
    if all(valid_text(record.get(k)) for k in ("idea", "audience", "differentiator")):
        score += 20
    else:
        reasons.append("idea_unvalidated")
    ratio = outlier_signal(record.get("research_samples"), fmt, niche)
    # Research must show a reproducible candidate, not guarantee performance.
    if ratio is not None and ratio >= 2:
        score += 20
    else:
        reasons.append("outlier_evidence_missing")
    title = record.get("title")
    if (valid_text(title, 100) and valid_text(record.get("thumbnail_concept"))
            and record.get("title_thumbnail_truthful") is True
            and record.get("thumbnail_matches_content") is True):
        score += 20
    else:
        reasons.append("packaging_unverified")
    if (valid_text(record.get("opening_hook")) and record.get("opening_reviewed") is True
            and record.get("early_payoff") is True and record.get("promise_delivered") is True):
        score += 20
    else:
        reasons.append("hook_unverified")
    metrics = historical_metrics(record.get("historical_metrics"), fmt)
    if metrics is not None:
        # Reviewed experiments tied to actual historical data, not predicted metrics.
        score += 10 * int(valid_text(record.get("packaging_experiment")))
        score += 10 * int(valid_text(record.get("retention_experiment")))
    if score < MIN_SCORE:
        reasons.append("below_quality_threshold")
    if reasons:
        return {"status": "held", "score": score, "reasons": sorted(set(reasons)),
                "historical_metrics_available": metrics is not None, "outlier_ratio": ratio}
    bound = {"schema": 1, "route": route, "source_id": source_id, "title": title,
             "caption_sha256": digest(caption), "media_sha256": record["media_sha256"],
             "thumbnail_sha256": record["thumbnail_sha256"], "score": score,
             "review_sha256": digest(json.dumps(record, sort_keys=True, ensure_ascii=False,
                                                separators=(",", ":")))}
    return {"status": "passed", "score": score, "reasons": [],
            "historical_metrics_available": metrics is not None, "outlier_ratio": ratio,
            "receipt": bound}


def receipt_for(item, caption):
    return assess(item.get("route"), item.get("id"), caption, load_evidence()).get("receipt")


def entry_authorized(entry):
    current = assess(entry.get("route"), entry.get("source_id"), entry.get("caption"), load_evidence())
    receipt = current.get("receipt")
    return bool(receipt and receipt == entry.get("growth_receipt")
                and receipt["title"] == entry.get("title"))


def media_verified(path, entry):
    try:
        h = hashlib.sha256()
        with Path(path).open("rb") as file:
            for block in iter(lambda: file.read(1024 * 1024), b""):
                h.update(block)
        return h.hexdigest() == entry["growth_receipt"]["media_sha256"]
    except (OSError, KeyError, TypeError):
        return False


def review_plan(plans, evidence):
    """Publish only aggregate evidence in public workflow artifacts."""
    by_route = defaultdict(Counter)
    reasons = Counter()
    seen = set()
    for item in plans:
        if not isinstance(item, dict) or item.get("route") not in ROUTES or item.get("resume_container_id"):
            continue
        source_id = item.get("id")
        if not isinstance(source_id, str) or (item["route"], source_id) in seen:
            continue
        seen.add((item["route"], source_id))
        caps = item.get("captions")
        caption = (caps.get("facebook") or caps.get("instagram")) if isinstance(caps, dict) else None
        result = assess(item["route"], source_id, caption, evidence)
        by_route[item["route"]][result["status"]] += 1
        reasons.update(result["reasons"])
    return {"schema": 1, "status": "reviewed" if seen else "no_eligible_plan",
            "planned": len(seen), "by_route": {r: dict(c) for r, c in by_route.items()},
            "hold_reasons": dict(reasons), "upload_attempted": False}


def research_history(path, *, today=None):
    """Preliminary outlier discovery from existing owner view archive, no API calls.

    With unknown format this never authorizes a plan. Limit memory and archive
    size; absent or stale observations are unknown, never zero views.
    """
    today = today or datetime.now(timezone.utc)
    path = Path(path)
    out = {"status": "unavailable", "scope": "preliminary_mixed_format_only", "accounts": {},
           "ctr_retention": "unavailable_in_view_archive", "upload_attempted": False}
    try:
        if path.stat().st_size > HISTORY_LIMIT:
            out["reason"] = "bounded_history_limit"
            return out
        latest = {}
        with path.open(encoding="utf-8") as f:
            for line in f:
                row = json.loads(line)
                if (not isinstance(row, dict) or row.get("platform") != "YouTube"
                        or row.get("entity_type") != "video" or row.get("metric") != "view_count"
                        or row.get("status") != "ok" or row.get("source_api") != "youtube.data.v3.videos.statistics.viewCount"
                        or type(row.get("value")) is not int or row["value"] < 0):
                    continue
                try:
                    measured = datetime.fromisoformat(row["measured_at"].replace("Z", "+00:00"))
                    published = datetime.fromisoformat(row["published_at"].replace("Z", "+00:00"))
                    freshness = (today - measured).total_seconds() / 86400
                    age = (measured - published).total_seconds() / 3600
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                if not (0 <= freshness <= 7 and 156 <= age <= 180):
                    continue
                account = ACCOUNT_ROUTES.get(row.get("account")) if isinstance(row.get("account"), str) else None
                ident = row.get("entity_id")
                if not account or not isinstance(ident, str):
                    continue
                key = (account, ident)
                if key not in latest or measured > latest[key][0]:
                    latest[key] = (measured, row["value"])
                if len(latest) > 20000:
                    out["reason"] = "bounded_record_limit"
                    return out
        grouped = defaultdict(list)
        for (account, _), (_, views) in latest.items():
            grouped[account].append(views)
        for account, values in grouped.items():
            if len(values) >= 5 and median(values) > 0:
                out["accounts"][account] = {"samples": len(values),
                    "outlier_ratio_mixed_format": round(max(values) / median(values), 2)}
        if out["accounts"]:
            out["status"] = "preliminary"
        else:
            out["reason"] = "no_current_comparable_view_history"
        return out
    except (OSError, ValueError, UnicodeError):
        out["reason"] = "history_unavailable"
        return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["review", "research"])
    parser.add_argument("--plan", type=Path, default=Path("link-runtime/plan.json"))
    parser.add_argument("--history", type=Path, default=Path("link-runtime/daily_video_views.jsonl"))
    args = parser.parse_args()
    if args.action == "review":
        try:
            if args.plan.stat().st_size > MAX_EVIDENCE_BYTES:
                raise ValueError
            plans = json.loads(args.plan.read_text(encoding="utf-8"))
            if not isinstance(plans, list):
                raise ValueError
            result = review_plan(plans, load_evidence())
        except (OSError, ValueError, UnicodeError):
            result = {"status": "plan_unavailable", "upload_attempted": False}
        target = REPORT
    else:
        result, target = research_history(args.history), RESEARCH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
