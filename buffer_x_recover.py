"""Guarded retry of an existing failed Buffer post, never a new createPost."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from buffer_x import BufferClient, BufferError
from buffer_x_reconcile_readonly import fetch_channel_posts

RETRY_MUTATION = """mutation BufferXRetryExisting($input: PublishPostNowInput!) {
  publishPostNow(input: $input) {
    __typename
    ... on PostActionSuccess { post { id status channelId externalLink } }
    ... on MutationError { message }
  }
}"""
CREATE_STATE = """CREATE TABLE IF NOT EXISTS buffer_x_retry_guard (
  buffer_post_id TEXT PRIMARY KEY,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TIMESTAMPTZ,
  held BOOLEAN NOT NULL DEFAULT FALSE
)"""


def decision(job, post, channel_id, posts):
    """Return a stable reason; only an exact failed post is eligible."""
    if (post["id"] != job["buffer_post_id"] or post["channel_id"] != channel_id
            or post["status"] != "error" or post.get("external_link")
            or job["source_id"] not in post["asset_source_file_ids"]):
        return "unverified"
    if any(other["id"] != post["id"] and other["status"] in {"sent", "sending", "scheduled"}
           and job["source_id"] in other["asset_source_file_ids"] for other in posts):
        return "possible_duplicate"
    return "eligible"


def run():
    watch = json.loads(Path("buffer-x-watch/report.json").read_text(encoding="utf-8"))
    error_routes = {item["route"] for item in watch.get("attention", [])
                    if item["reason"] == "buffer_posts_errored"}
    if not error_routes:
        return {"status": "checked", "outcomes": []}
    key, dsn = os.getenv("BUFFER_API_KEY", ""), os.getenv("DASHBOARD_DATABASE_URL", "")
    if not key or not dsn:
        return {"status": "unverified", "reason": "credentials_missing"}
    import psycopg
    client = BufferClient(key)
    outcomes = []
    with psycopg.connect(dsn, connect_timeout=10, sslmode="require") as conn:
        conn.execute(CREATE_STATE)
        channel_rows = conn.execute("""SELECT channel_key,organization_id,buffer_channel_id
          FROM buffer_x_channels WHERE channel_key IN ('gonle','tarladaki')
          AND active AND NOT is_disconnected AND NOT is_locked
          AND lower(service) IN ('twitter','x')
          AND last_checked_at>now()-interval '12 hours'""").fetchall()
        jobs = conn.execute("""SELECT id,channel_key,source_id,buffer_post_id FROM buffer_x_jobs
          WHERE channel_key IN ('gonle','tarladaki') AND status IN ('scheduled','failed')
          AND buffer_post_id IS NOT NULL AND rights_approved
          ORDER BY updated_at DESC LIMIT 100""").fetchall()
    for route, org, channel_id in channel_rows:
        if route not in error_routes:
            continue
        posts, truncated = fetch_channel_posts(key, org, channel_id)
        if truncated:
            outcomes.append({"route": route, "result": "history_incomplete"})
            continue
        by_id = {post["id"]: post for post in posts}
        for job_id, job_route, source_id, post_id in jobs:
            if job_route != route or post_id not in by_id:
                continue
            post = by_id[post_id]
            if (post["status"] == "sent" and post.get("external_link")
                    and post["channel_id"] == channel_id
                    and source_id in post["asset_source_file_ids"]):
                with psycopg.connect(dsn, connect_timeout=10, sslmode="require") as conn:
                    conn.execute("""UPDATE buffer_x_jobs SET status='sent',post_url=%s,
                      last_verified_at=now(),updated_at=now() WHERE id=%s AND buffer_post_id=%s
                      AND status IN ('scheduled','failed')""", (post["external_link"], job_id, post_id))
                outcomes.append({"route": route, "post_id": post_id, "result": "verified_sent"})
                continue
            reason = decision({"buffer_post_id": post_id, "source_id": source_id}, post, channel_id, posts)
            if reason != "eligible":
                continue
            # Commit a reservation before the network mutation. A timeout holds this post
            # permanently until a human reconciles it, preventing blind duplicate requests.
            with psycopg.connect(dsn, connect_timeout=10, sslmode="require") as conn:
                row = conn.execute("""INSERT INTO buffer_x_retry_guard(buffer_post_id,attempts,last_attempt_at)
                  VALUES (%s,1,now()) ON CONFLICT(buffer_post_id) DO UPDATE
                  SET attempts=buffer_x_retry_guard.attempts+1,last_attempt_at=now()
                  WHERE NOT buffer_x_retry_guard.held AND buffer_x_retry_guard.attempts<3
                  AND buffer_x_retry_guard.last_attempt_at<now()-interval '30 minutes'
                  RETURNING attempts""", (post_id,)).fetchone()
            if not row:
                outcomes.append({"route": route, "post_id": post_id, "result": "cooldown_or_held"})
                continue
            try:
                payload, _ = client.graphql(RETRY_MUTATION, {"input": {"id": post_id}})
                action = payload.get("publishPostNow") or {}
                if (action.get("__typename") != "PostActionSuccess"
                        or (action.get("post") or {}).get("id") != post_id):
                    result = "rejected"
                else:
                    result = "awaiting_verification"
            except BufferError:
                result = "uncertain_held"
                with psycopg.connect(dsn, connect_timeout=10, sslmode="require") as conn:
                    conn.execute("UPDATE buffer_x_retry_guard SET held=true WHERE buffer_post_id=%s", (post_id,))
            outcomes.append({"route": route, "post_id": post_id, "result": result})
    return {"status": "checked", "checked_at": datetime.now(timezone.utc).isoformat(), "outcomes": outcomes}


if __name__ == "__main__":
    try:
        report = run()
    except Exception as exc:
        report = {"status": "unverified", "reason": type(exc).__name__}
    Path("buffer-x-watch").mkdir(exist_ok=True)
    Path("buffer-x-watch/recovery.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    if report["status"] == "unverified":
        raise SystemExit(1)
