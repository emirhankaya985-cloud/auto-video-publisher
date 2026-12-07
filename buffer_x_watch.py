"""Hourly read-only Buffer X audit. Never retries or creates a post."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from buffer_x_reconcile_readonly import (
    ALLOWED_ROUTES, CHANNEL_SELECT, ReconcileError, fetch_channel_posts,
)


def audit(channels, posts_by_route, now=None):
    now = now or datetime.now(timezone.utc)
    result = {"checked_at": now.isoformat(), "routes": {}, "attention": []}
    for channel in channels:
        route = channel["channel_key"]
        posts = posts_by_route[route]
        recent = []
        upcoming = []
        errors = []
        for post in posts:
            due = post.get("due_at")
            try:
                due_at = datetime.fromisoformat(due.replace("Z", "+00:00")) if due else None
                if due_at and due_at.tzinfo is None:
                    due_at = due_at.replace(tzinfo=timezone.utc)
            except ValueError:
                due_at = None
            if post["status"] == "error" and due_at and now - timedelta(hours=48) <= due_at <= now:
                errors.append({"post_id": post["id"], "due_at": due})
            if due_at and now - timedelta(hours=48) <= due_at <= now and post["status"] == "sent":
                recent.append(post["id"])
            if due_at and now <= due_at <= now + timedelta(hours=24) and post["status"] == "scheduled":
                upcoming.append(post["id"])
        result["routes"][route] = {"errors": errors, "sent_last_48h": len(recent),
                                   "scheduled_next_24h": len(upcoming)}
        if errors:
            result["attention"].append({"route": route, "reason": "buffer_posts_errored"})
        if not upcoming:
            result["attention"].append({"route": route, "reason": "queue_empty_next_24h"})
    return result


def run():
    api_key = os.getenv("BUFFER_API_KEY", "")
    database_url = os.getenv("DASHBOARD_DATABASE_URL", "")
    if not api_key or not database_url:
        raise ReconcileError("credentials_missing", phase="configuration")
    import psycopg
    with psycopg.connect(database_url, connect_timeout=10, sslmode="require") as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        rows = conn.execute(CHANNEL_SELECT).fetchall()
        conn.rollback()
    channels = [dict(zip(("channel_key", "organization_id", "channel_id"), row)) for row in rows]
    if not channels or any(c["channel_key"] not in ALLOWED_ROUTES for c in channels):
        raise ReconcileError("channel_mapping_missing", phase="configuration")
    posts_by_route = {}
    for channel in channels:
        posts, truncated = fetch_channel_posts(api_key, channel["organization_id"], channel["channel_id"])
        if truncated:
            raise ReconcileError("post_history_truncated", phase="buffer_read")
        posts_by_route[channel["channel_key"]] = posts
    return audit(channels, posts_by_route)


if __name__ == "__main__":
    try:
        report = run()
    except Exception as exc:
        report = {"status": "unverified", "error_code": exc.code if isinstance(exc, ReconcileError) else type(exc).__name__}
    Path("buffer-x-watch").mkdir(exist_ok=True)
    Path("buffer-x-watch/report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    if report.get("status") == "unverified" or report.get("attention"):
        raise SystemExit(1)
