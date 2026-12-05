"""Opt-in, guarded Neon reconciliation for exact Buffer sent posts.

This module never calls Buffer. Its only write path requires an explicit
workflow_dispatch boolean and a same-run report from the read-only reconciler.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from buffer_x_reconcile_readonly import ALLOWED_ROUTES

EVENT_INSERT = "INSERT INTO buffer_x_events(job_id,event_type,detail_code) VALUES (%s,%s,%s)"
LOCK_JOBS = """SELECT id, channel_key, source_id, status, buffer_post_id, post_url
  FROM buffer_x_jobs WHERE id = ANY(%s) ORDER BY id FOR UPDATE"""
LOCK_DUPLICATE_POSTS = """SELECT id, buffer_post_id FROM buffer_x_jobs
  WHERE buffer_post_id = ANY(%s) AND id <> ALL(%s) FOR UPDATE"""
UPDATE_SENT_JOB = """UPDATE buffer_x_jobs SET status='sent', buffer_post_id=%s, post_url=%s,
  last_error_code=NULL, retry_after=NULL, updated_at=now()
  WHERE id=%s AND channel_key=%s AND source_id=%s
    AND status IN ('submitting','uncertain')
    AND (buffer_post_id IS NULL OR buffer_post_id=%s)"""
UPDATE_FAILED_JOB = """UPDATE buffer_x_jobs SET status='failed', buffer_post_id=%s, post_url=NULL,
  last_error_code='buffer_post_failed', retry_after=NULL, updated_at=now()
  WHERE id=%s AND channel_key=%s AND source_id=%s
    AND status IN ('submitting','uncertain')
    AND (buffer_post_id IS NULL OR buffer_post_id=%s)"""


class ApplyError(RuntimeError):
    """Safe machine-readable apply failure without database details."""


def _valid_x_permalink(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return (parsed.scheme == "https"
            and parsed.hostname in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
            and not parsed.username and not parsed.password and bool(parsed.path))


def build_apply_plan(report: dict[str, Any]) -> dict[str, Any]:
    """Allow only unique, complete, exact Drive-id matches to sent posts."""
    if report.get("status") != "read_only_reconciliation_candidates":
        raise ApplyError("invalid_reconciliation_report")
    if report.get("queue_state_changed") is not False or report.get("buffer_mutation_performed") is not False:
        raise ApplyError("report_not_read_only")

    channel_ids = report.get("channel_ids_by_route") or {}
    history_complete = report.get("history_complete_by_route") or {}
    jobs = report.get("jobs")
    if not isinstance(jobs, list):
        raise ApplyError("invalid_reconciliation_jobs")

    eligible: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for job in jobs:
        reason = None
        route = job.get("route")
        candidates = job.get("candidates") or []
        if route not in ALLOWED_ROUTES:
            reason = "route_not_allowed"
        elif not history_complete.get(route, False) or not job.get("buffer_history_complete"):
            reason = "buffer_history_incomplete"
        elif job.get("queue_status") not in {"submitting", "uncertain"}:
            reason = "queue_state_not_unresolved"
        elif job.get("match_method") != "exact_asset_source_file_id":
            reason = "source_file_id_not_exact"
        elif job.get("reconciliation") != "exact_match" or len(candidates) != 1:
            reason = "exact_match_not_unique"
        else:
            candidate = candidates[0]
            if not job.get("source_file_id") or candidate.get("source_file_id_exact") is not True:
                reason = "source_file_id_not_exact"
            elif candidate.get("channel_id") != channel_ids.get(route):
                reason = "channel_mismatch"
            elif job.get("buffer_post_id_recorded") not in (None, "", candidate.get("post_id")):
                reason = "recorded_post_id_conflicts"
            elif candidate.get("buffer_status") == "sent":
                if not candidate.get("post_id") or not _valid_x_permalink(candidate.get("link")):
                    reason = "post_id_or_link_missing"
            elif candidate.get("buffer_status") == "error":
                if not candidate.get("post_id"):
                    reason = "buffer_error_post_id_missing"
            else:
                reason = "buffer_post_not_terminal"

        if reason:
            held.append({"job_id": job.get("job_id"), "route": route, "reason": reason})
        else:
            candidate = candidates[0]
            eligible.append({
                "job_id": int(job["job_id"]),
                "route": route,
                "source_file_id": str(job["source_file_id"]),
                "queue_status": str(job["queue_status"]),
                "post_id": str(candidate["post_id"]),
                "post_url": str(candidate["link"]) if candidate.get("buffer_status") == "sent" else None,
                "target_status": "sent" if candidate.get("buffer_status") == "sent" else "failed",
            })

    # A source or Buffer post may resolve at most one queue row in this batch.
    def duplicated(values: list[str]) -> set[str]:
        seen: set[str] = set()
        repeated: set[str] = set()
        for value in values:
            if value in seen:
                repeated.add(value)
            seen.add(value)
        return repeated

    duplicate_post_ids = duplicated([item["post_id"] for item in eligible])
    duplicate_jobs = duplicated([str(item["job_id"]) for item in eligible])
    duplicate_source_keys = duplicated([f"{item['route']}:{item['source_file_id']}" for item in eligible])
    duplicate_post_ids |= {
        item["post_id"] for item in eligible if str(item["job_id"]) in duplicate_jobs
        or f"{item['route']}:{item['source_file_id']}" in duplicate_source_keys
    }
    if duplicate_post_ids:
        for item in eligible:
            if item["post_id"] in duplicate_post_ids:
                held.append({"job_id": item["job_id"], "route": item["route"],
                             "reason": "duplicate_match_in_batch"})
        eligible = [item for item in eligible if item["post_id"] not in duplicate_post_ids]

    return {"eligible": eligible, "held": held}


def apply_exact_sent_matches(
    database_url: str,
    plan: dict[str, Any],
    *,
    apply: bool = False,
    connect: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Atomically reconcile eligible rows; default is a no-write dry run."""
    eligible = plan.get("eligible")
    if not isinstance(eligible, list):
        raise ApplyError("invalid_apply_plan")
    if not apply:
        return {"status": "dry_run", "updated": 0,
                "eligible_job_ids": [item["job_id"] for item in eligible],
                "held": plan.get("held", []), "queue_state_changed": False}
    if not database_url or not database_url.strip():
        raise ApplyError("database_url_missing")
    if not eligible:
        return {"status": "no_eligible_matches", "updated": 0,
                "held": plan.get("held", []), "queue_state_changed": False}
    if connect is None:
        try:
            import psycopg
        except ImportError as exc:
            raise ApplyError("postgres_driver_missing") from exc
        connect = psycopg.connect

    ids = [int(item["job_id"]) for item in eligible]
    post_ids = [str(item["post_id"]) for item in eligible]
    if len(set(ids)) != len(ids) or len(set(post_ids)) != len(post_ids):
        raise ApplyError("duplicate_ids_in_apply_plan")

    try:
        with connect(database_url, connect_timeout=10, sslmode="require") as conn:
            # Lock and validate every row before the first mutation. A stale row
            # aborts the whole batch, so no partial reconciliation is possible.
            conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            locked = conn.execute(LOCK_JOBS, (ids,)).fetchall()
            if len(locked) != len(eligible):
                raise ApplyError("stale_or_missing_queue_row")
            current_by_id = {int(row[0]): row for row in locked}
            for item in eligible:
                row = current_by_id.get(item["job_id"])
                if not row:
                    raise ApplyError("stale_or_missing_queue_row")
                _, route, source_id, status, recorded_post_id, recorded_link = row
                if route != item["route"] or route not in ALLOWED_ROUTES:
                    raise ApplyError("channel_mismatch")
                if str(source_id) != item["source_file_id"]:
                    raise ApplyError("source_file_id_changed")
                if item["target_status"] == "failed" and recorded_link not in (None, ""):
                    raise ApplyError("failed_post_url_already_present")
                if (item["target_status"] == "sent"
                        and recorded_link not in (None, "", item["post_url"])):
                    raise ApplyError("recorded_post_url_conflicts")
                if (status == item["target_status"] and recorded_post_id == item["post_id"]
                        and (item["target_status"] == "failed" or recorded_link == item["post_url"])):
                    continue  # Idempotent no-op if another safe run already applied it.
                if status not in {"submitting", "uncertain"}:
                    raise ApplyError("stale_queue_state")
                if recorded_post_id not in (None, "", item["post_id"]):
                    raise ApplyError("recorded_post_id_conflicts")

            to_update = [item for item in eligible
                         if not (current_by_id[item["job_id"]][3] == item["target_status"]
                                 and current_by_id[item["job_id"]][4] == item["post_id"]
                                 and (item["target_status"] == "failed"
                                      or current_by_id[item["job_id"]][5] == item["post_url"]))]
            if to_update:
                duplicates = conn.execute(LOCK_DUPLICATE_POSTS,
                                          ([item["post_id"] for item in to_update],
                                           [item["job_id"] for item in to_update])).fetchall()
                if duplicates:
                    raise ApplyError("buffer_post_id_already_assigned")

            for item in to_update:
                is_sent = item["target_status"] == "sent"
                statement = UPDATE_SENT_JOB if is_sent else UPDATE_FAILED_JOB
                params = ((item["post_id"], item["post_url"], item["job_id"], item["route"],
                           item["source_file_id"], item["post_id"]) if is_sent else
                          (item["post_id"], item["job_id"], item["route"],
                           item["source_file_id"], item["post_id"]))
                cursor = conn.execute(statement, params)
                if getattr(cursor, "rowcount", None) != 1:
                    raise ApplyError("guarded_update_did_not_match")
                event_type = "reconciled_sent" if is_sent else "reconciled_failed"
                detail = "buffer_exact_drive_id_match" if is_sent else "buffer_exact_drive_id_match_error"
                conn.execute(EVENT_INSERT, (item["job_id"], event_type, detail))
            conn.commit()
    except ApplyError:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        # Never include DB error text/DSN in workflow output.
        raise ApplyError(type(exc).__name__) from exc

    return {"status": "applied" if to_update else "already_applied",
            "updated": len(to_update), "updated_job_ids": [item["job_id"] for item in to_update],
            "failed_job_ids": [item["job_id"] for item in to_update if item["target_status"] == "failed"],
            "held": plan.get("held", []), "queue_state_changed": bool(to_update)}


def main() -> int:
    # The code-level gate is independent of the Actions `if:` condition.
    if os.environ.get("BUFFER_RECONCILE_APPLY", "false").strip().lower() != "true":
        raise ApplyError("explicit_apply_flag_required")
    if os.environ.get("GITHUB_REPOSITORY") != "emirhankaya985-cloud/auto-video-publisher":
        raise ApplyError("unexpected_repository")
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ApplyError("unexpected_ref")
    report_path = Path(os.environ.get("BUFFER_RECONCILE_REPORT", "buffer-x-readonly/report.json"))
    report = json.loads(report_path.read_text(encoding="utf-8"))
    plan = build_apply_plan(report)
    result = apply_exact_sent_matches(os.environ.get("DASHBOARD_DATABASE_URL", ""), plan, apply=True)
    Path("buffer-x-readonly/apply-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ApplyError as exc:
        result = {"status": "held", "error_code": str(exc), "queue_state_changed": False}
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(1)
