#!/usr/bin/env python3
"""Independent YouTube content research and QC gate. Python stdlib only."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _number(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def rank_outliers(videos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank observations by normalized velocity and audience-relative reach."""
    ranked = []
    for item in videos:
        views = max(0.0, _number(item.get("views")))
        subscribers = max(1.0, _number(item.get("channel_subscribers"), 1.0))
        age_days = max(1.0, _number(item.get("age_days"), 1.0))
        velocity = views / age_days
        reach_ratio = views / subscribers
        ranked.append({
            "video_id": str(item.get("video_id", "")),
            "title": str(item.get("title", "")),
            "source_url": str(item.get("source_url", "")),
            "views": int(views),
            "views_per_day": round(velocity, 2),
            "views_per_subscriber": round(reach_ratio, 4),
            "outlier_score": round(min(100.0, 50.0 * math.log1p(velocity) / 10.0
                                       + 50.0 * math.log1p(reach_ratio) / 5.0), 2),
        })
    return sorted(ranked, key=lambda row: row["outlier_score"], reverse=True)


def _idea_score(idea: dict[str, Any], outliers: list[dict[str, Any]]) -> tuple[float, dict[str, Any]]:
    evidence = idea.get("topic_evidence") or []
    valid = [x for x in evidence if isinstance(x, dict) and _number(x.get("views")) > 0]
    coverage = min(1.0, len(valid) / 5.0)
    if valid:
        median_views = statistics.median(_number(x.get("views")) for x in valid)
        max_views = max(_number(x.get("views")) for x in valid)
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


def evaluate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Return a transparent score and a fail-closed approval decision."""
    research = candidate.get("research") or {}
    outliers = rank_outliers(research.get("competitor_videos") or [])
    idea_score, idea_detail = _idea_score(candidate.get("idea") or {}, outliers)

    packaging = candidate.get("packaging") or {}
    title_ok = bool(str(packaging.get("title", "")).strip())
    thumbnail_ok = bool(str(packaging.get("thumbnail_concept", "")).strip())
    hook = str(packaging.get("opening_30_seconds", "")).strip()
    alignment = packaging.get("title_thumbnail_hook_aligned") is True
    packaging_score = 20.0 * (
        0.25 * title_ok + 0.25 * thumbnail_ok + 0.25 * bool(hook) + 0.25 * alignment
    )

    originality = candidate.get("originality") or {}
    originality_evidence = bool(str(originality.get("evidence", "")).strip())
    not_derivative = originality.get("not_derivative") is True
    originality_score = 20.0 * (0.5 * originality_evidence + 0.5 * not_derivative)

    retention = candidate.get("retention") or {}
    hook_has_payoff = retention.get("hook_has_clear_payoff") is True
    narrative_beats = retention.get("planned_narrative_beats") or []
    beat_score = min(1.0, len([b for b in narrative_beats if str(b).strip()]) / 4.0)
    first_30s_score = 10.0 * (0.6 * bool(hook) + 0.4 * hook_has_payoff)
    retention_score = 10.0 * (0.5 * hook_has_payoff + 0.5 * beat_score)

    rights = candidate.get("rights") or {}
    rights_evidence = bool(str(rights.get("evidence", "")).strip())
    assets_cleared = rights.get("all_assets_cleared") is True
    rights_score = 15.0 * (0.5 * rights_evidence + 0.5 * assets_cleared)

    score = round(idea_score + packaging_score + originality_score
                  + first_30s_score + retention_score + rights_score, 2)
    blockers = []
    if not originality_evidence or not not_derivative:
        blockers.append("originality_evidence_missing_or_not_confirmed")
    if not rights_evidence or not assets_cleared:
        blockers.append("rights_evidence_missing_or_assets_not_cleared")
    if not (title_ok and thumbnail_ok and hook and alignment):
        blockers.append("title_thumbnail_hook_alignment_not_verified")
    if not hook_has_payoff:
        blockers.append("opening_30s_has_no_verified_payoff")
    if len([b for b in narrative_beats if str(b).strip()]) < 3:
        blockers.append("retention_plan_needs_at_least_3_beats")
    if len(outliers) < 3:
        blockers.append("insufficient_outlier_research_minimum_3")

    approved = score >= 80.0 and not blockers
    return {
        "schema_version": "1.0",
        "candidate_id": str(candidate.get("candidate_id", "unassigned")),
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
        "blockers": blockers,
        "post_publication_metrics": {
            "ctr": None,
            "average_view_duration_seconds": None,
            "audience_retention": None,
            "first_30s_dropoff": None,
            "note": "Populate only from verified YouTube Analytics exports/API data after publication."
        },
        "publisher_handoff": ({
            "candidate_id": str(candidate.get("candidate_id", "unassigned")),
            "approval_status": "APPROVED",
            "quality_score": score,
            "title": packaging.get("title"),
            "description": packaging.get("description", ""),
            "tags": packaging.get("tags", []),
            "thumbnail_asset": packaging.get("thumbnail_asset"),
            "video_asset": candidate.get("video_asset"),
            "manual_review_required": True,
            "auto_publish": False,
        } if approved else None),
        "integration": {
            "publisher_modified": False,
            "publisher_called": False,
            "youtube_upload_enabled": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="YouTube AI Growth independent research/QC gate")
    sub = parser.add_subparsers(dest="command", required=True)
    analyze = sub.add_parser("analyze", help="score one candidate JSON")
    analyze.add_argument("input", type=Path)
    analyze.add_argument("--out", type=Path, default=Path("youtube-ai-growth-report.json"))
    args = parser.parse_args()
    candidate = json.loads(args.input.read_text(encoding="utf-8"))
    report = evaluate(candidate)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"candidate_id": report["candidate_id"], "status": report["status"],
                      "score": report["score"], "blockers": report["blockers"],
                      "report": str(args.out)}, ensure_ascii=False))
    return 0 if report["status"] == "APPROVED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
