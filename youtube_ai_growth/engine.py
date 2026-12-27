#!/usr/bin/env python3
"""Independent YouTube content research and QC gate. Python stdlib only."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAX_JSON_BYTES = 256 * 1024
MAX_REFERENCES = 50
MAX_BEATS = 30
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
OPAQUE_ASSET_ID = re.compile(r"[A-Za-z0-9_-]{10,128}\Z")
CANDIDATE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any, max_len: int = 2000) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= max_len
            and not any((ord(ch) < 32 and ch not in "\n\r\t")
                        or 0xD800 <= ord(ch) <= 0xDFFF for ch in value))


def _integer(value: Any) -> bool:
    return type(value) is int and 0 < value <= 10**12


def _age(value: Any) -> bool:
    return type(value) in (int, float) and 1 <= value <= 3650


def _timestamp(value: Any) -> bool:
    if not _text(value, 40):
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.tzinfo is not None and dt <= datetime.now(timezone.utc) + timedelta(minutes=5)
    except (ValueError, OverflowError):
        return False


def _valid_pattern(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _asset(value: Any) -> bool:
    return (_valid_pattern(OPAQUE_ASSET_ID, value)
            and "placeholder" not in value.lower()
            and not value.lower().startswith(("replace", "example", "demo")))


def _valid_reference(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    ident = item.get("video_id")
    return (_valid_pattern(VIDEO_ID, ident)
            and item.get("source_url") == "https://www.youtube.com/watch?v=" + ident
            and _timestamp(item.get("observed_at"))
            and _integer(item.get("views"))
            and _integer(item.get("channel_subscribers"))
            and _age(item.get("age_days")))


def _research_rows(videos):
    if not isinstance(videos, list) or not 1 <= len(videos) <= MAX_REFERENCES:
        return []
    if not all(_valid_reference(row) for row in videos):
        return []
    ids = [row["video_id"] for row in videos]
    if len(set(ids)) != len(ids):
        return []
    return videos


def rank_outliers(videos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank valid supplied observations by velocity and audience-relative reach.

    This proxy is neither a comparison of fixed observation windows nor proof
    of exceptional performance against matched video formats.
    """
    ranked = []
    for item in _research_rows(videos):
        views = item["views"]
        velocity = views / item["age_days"]
        reach_ratio = views / item["channel_subscribers"]
        ranked.append({
            "video_id": item["video_id"],
            "source_url": item["source_url"],
            "observed_at": item["observed_at"],
            "views": views,
            "views_per_day": round(velocity, 2),
            "views_per_subscriber": round(reach_ratio, 4),
            "outlier_score": round(min(100.0, 50.0 * math.log1p(velocity) / 10.0
                                       + 50.0 * math.log1p(reach_ratio) / 5.0), 2),
        })
    return sorted(ranked, key=lambda row: row["outlier_score"], reverse=True)


def _topic_evidence(idea, outliers):
    evidence = idea.get("topic_evidence")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_REFERENCES:
        return []
    by_id = {row["video_id"]: row["views"] for row in outliers}
    seen = set()
    valid = []
    for row in evidence:
        if not isinstance(row, dict):
            return []
        ident = row.get("video_id")
        if (not _valid_pattern(VIDEO_ID, ident) or ident in seen
                or not _integer(row.get("views")) or by_id.get(ident) != row["views"]):
            return []
        seen.add(ident)
        valid.append(row)
    return valid


def _idea_score(idea: dict[str, Any], outliers: list[dict[str, Any]]) -> tuple[float, dict[str, Any]]:
    valid = _topic_evidence(idea, outliers)
    coverage = min(1.0, len(valid) / 5.0)
    if valid:
        median_views = statistics.median(x["views"] for x in valid)
        max_views = max(x["views"] for x in valid)
        traction = min(1.0, math.log1p(median_views) / math.log1p(max(1000.0, max_views)))
    else:
        median_views, traction = 0.0, 0.0
    outlier_coverage = min(1.0, len(outliers) / 5.0)
    score = 25.0 * (0.5 * coverage + 0.3 * traction + 0.2 * outlier_coverage)
    return round(score, 2), {
        "evidence_items": len(valid),
        "median_reference_views": round(median_views, 2),
        "outlier_observations": len(outliers),
        "evidence_coverage": round(coverage, 3),
    }


def _beats(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_BEATS:
        return []
    if not all(_text(beat, 500) for beat in value):
        return []
    return list({beat.strip().casefold() for beat in value})


def _tags(value):
    return (isinstance(value, list) and len(value) <= 30
            and all(_text(tag, 100) for tag in value))


def evaluate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Return a transparent score and a fail-closed approval decision."""
    candidate = _mapping(candidate)
    research = _mapping(candidate.get("research"))
    outliers = rank_outliers(research.get("competitor_videos"))
    idea = _mapping(candidate.get("idea"))
    idea_score, idea_detail = _idea_score(idea, outliers)

    packaging = _mapping(candidate.get("packaging"))
    title_ok = _text(packaging.get("title"), 100)
    thumbnail_ok = _text(packaging.get("thumbnail_concept"))
    hook = _text(packaging.get("opening_30_seconds"))
    alignment = packaging.get("title_thumbnail_hook_aligned") is True
    description = packaging.get("description", "")
    tags = packaging.get("tags", [])
    packaging_score = 20.0 * (
        0.25 * title_ok + 0.25 * thumbnail_ok + 0.25 * hook + 0.25 * alignment
    )

    originality = _mapping(candidate.get("originality"))
    originality_evidence = _text(originality.get("evidence"))
    not_derivative = originality.get("not_derivative") is True
    originality_score = 20.0 * (0.5 * originality_evidence + 0.5 * not_derivative)

    retention = _mapping(candidate.get("retention"))
    hook_has_payoff = retention.get("hook_has_clear_payoff") is True
    narrative_beats = _beats(retention.get("planned_narrative_beats"))
    beat_score = min(1.0, len(narrative_beats) / 4.0)
    first_30s_score = 10.0 * (0.6 * hook + 0.4 * hook_has_payoff)
    retention_score = 10.0 * (0.5 * hook_has_payoff + 0.5 * beat_score)

    rights = _mapping(candidate.get("rights"))
    rights_evidence = _text(rights.get("evidence"))
    assets_cleared = rights.get("all_assets_cleared") is True
    rights_score = 15.0 * (0.5 * rights_evidence + 0.5 * assets_cleared)

    score = round(idea_score + packaging_score + originality_score
                  + first_30s_score + retention_score + rights_score, 2)
    blockers = []
    ident = candidate.get("candidate_id")
    if not _valid_pattern(CANDIDATE_ID, ident):
        blockers.append("candidate_id_missing_or_invalid")
    if not originality_evidence or not not_derivative:
        blockers.append("originality_evidence_missing_or_not_confirmed")
    if not rights_evidence or not assets_cleared:
        blockers.append("rights_evidence_missing_or_assets_not_cleared")
    if not (title_ok and thumbnail_ok and hook and alignment):
        blockers.append("title_thumbnail_hook_alignment_not_verified")
    if not (description == "" or _text(description, 5000)) or not _tags(tags):
        blockers.append("description_or_tags_invalid")
    if not hook_has_payoff:
        blockers.append("opening_30s_has_no_verified_payoff")
    if len(narrative_beats) < 3:
        blockers.append("retention_plan_needs_at_least_3_distinct_beats")
    if len(outliers) < 3:
        blockers.append("insufficient_outlier_research_minimum_3")
    if not _text(idea.get("topic")) or idea_detail["evidence_items"] < 3:
        blockers.append("insufficient_linked_topic_evidence_minimum_3")
    if (not _asset(candidate.get("video_asset")) or not _asset(packaging.get("thumbnail_asset"))
            or candidate.get("video_asset") == packaging.get("thumbnail_asset")):
        blockers.append("video_or_thumbnail_asset_missing_or_invalid")

    approved = score >= 80.0 and not blockers
    return {
        "schema_version": "1.0",
        "candidate_id": ident if _valid_pattern(CANDIDATE_ID, ident) else "unassigned",
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "score": score,
        "threshold": 80,
        "status": "APPROVED" if approved else "HELD",
        "scores": {
            "idea_validation_25": idea_score,
            "packaging_20": round(packaging_score, 2),
            "originality_20": round(originality_score, 2),
            "first_30_seconds_10": round(first_30s_score, 2),
            "retention_potential_10": round(retention_score, 2),
            "rights_and_assets_15": round(rights_score, 2),
        },
        "idea_evidence": idea_detail,
        "outlier_research": outliers,
        "research_note": "Supplied metadata proxy; no independent verification or matched-format baseline.",
        "blockers": blockers,
        "post_publication_metrics": {
            "ctr": None,
            "average_view_duration_seconds": None,
            "audience_retention": None,
            "first_30s_dropoff": None,
            "note": "Unknown; this pre-publication engine does not ingest or verify analytics."
        },
        "publisher_handoff": ({
            "candidate_id": ident,
            "approval_status": "APPROVED",
            "quality_score": score,
            "title": packaging["title"],
            "description": description,
            "tags": tags,
            "thumbnail_asset": packaging["thumbnail_asset"],
            "video_asset": candidate["video_asset"],
            "manual_review_required": True,
            "auto_publish": False,
        } if approved else None),
        "integration": {
            "publisher_modified": False,
            "publisher_called": False,
            "youtube_upload_enabled": False,
        },
    }


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("nonfinite_json_number")


def _finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("nonfinite_json_number")
    return parsed


def _load_candidate(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("unsafe_input_path")
    with path.open("rb") as source:
        raw = source.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("input_too_large")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys,
                      parse_constant=_reject_constant, parse_float=_finite_float)
    if not isinstance(data, dict):
        raise ValueError("input_not_object")
    return data


def _safe_output(input_path, output_path):
    if output_path.is_symlink() or input_path.resolve() == output_path.resolve():
        return False
    return not output_path.exists()


def _write_report(path, report):
    # Write atomically; do not truncate another linked file.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".growth-", delete=False) as target:
            tmp = Path(target.name)
            target.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        # Atomic no-overwrite: a raced or existing output path must not be replaced.
        os.link(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube AI Growth independent research/QC gate")
    sub = parser.add_subparsers(dest="command", required=True)
    analyze = sub.add_parser("analyze", help="score one candidate JSON")
    analyze.add_argument("input", type=Path)
    analyze.add_argument("--out", type=Path, default=Path("youtube-ai-growth-report.json"))
    args = parser.parse_args()
    try:
        if not _safe_output(args.input, args.out):
            print("HELD: output/input collision or unsafe output")
            return 2
        try:
            candidate = _load_candidate(args.input)
            report = evaluate(candidate)
        except (OSError, ValueError, UnicodeError, RecursionError, OverflowError):
            report = evaluate({})
            report["blockers"].insert(0, "invalid_or_unreadable_candidate_json")
        _write_report(args.out, report)
    except (OSError, ValueError, RuntimeError):
        print("HELD: unable to write safe report")
        return 2
    print(json.dumps({"candidate_id": report["candidate_id"], "status": report["status"],
                      "score": report["score"], "blockers": report["blockers"]}, ensure_ascii=False))
    return 0 if report["status"] == "APPROVED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
