"""GET-only reconciliation report for exact Tarladaki/Gönle Buffer X jobs.

The Buffer API uses HTTP POST for GraphQL transport; this module sends only a
static GraphQL `query` operation. Neon access is enforced read-only at the
transaction level. Nothing in this module mutates Buffer or the queue.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests

BUFFER_API_URL = "https://api.buffer.com"
ALLOWED_ROUTES = ("gonle", "tarladaki")
UNRESOLVED_STATUSES = ("submitting", "uncertain")
BUFFER_POST_STATUSES = ("scheduled", "sending", "sent", "error")
MAX_POST_PAGES_PER_ROUTE = 10
POSTS_QUERY = """query BufferXReadOnlyReconcile(
  $organizationId: OrganizationId!, $channelId: ChannelId!, $after: String
) {
  posts(first: 100, after: $after, input: {
    organizationId: $organizationId,
    filter: {status: [scheduled, sending, sent, error], channelIds: [$channelId]}
  }) {
    edges { node {
      id status channelId createdAt dueAt sentAt externalLink
      assets { id mimeType source type }
    } }
    pageInfo { hasNextPage endCursor }
  }
}"""
JOB_SELECT = """SELECT id, channel_key, source_id, status, buffer_post_id,
  created_at, updated_at, due_at, buffer_due_at
  FROM buffer_x_jobs
  WHERE channel_key IN ('gonle', 'tarladaki')
    AND status IN ('submitting', 'uncertain')
  ORDER BY updated_at, id"""
CHANNEL_SELECT = """SELECT channel_key, organization_id, buffer_channel_id
  FROM buffer_x_channels
  WHERE channel_key IN ('gonle', 'tarladaki')
    AND lower(service) IN ('twitter', 'x')"""
DRIVE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
TIME_WINDOW = timedelta(minutes=30)


class ReconcileError(RuntimeError):
    def __init__(self, code: str, *, phase: str):
        super().__init__(code)
        self.code = code
        self.phase = phase


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def load_unresolved_jobs_and_channels(
    database_url: str,
    *,
    connect: Callable[..., Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read only two X routes and unresolved statuses in a read-only txn."""
    if not database_url or not database_url.strip():
        raise ReconcileError("database_url_missing", phase="database_config")
    if connect is None:
        try:
            import psycopg
        except ImportError as exc:
            raise ReconcileError("postgres_driver_missing", phase="database_connect") from exc
        connect = psycopg.connect

    try:
        with connect(database_url, connect_timeout=10, sslmode="require") as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            channel_rows = conn.execute(CHANNEL_SELECT).fetchall()
            job_rows = conn.execute(JOB_SELECT).fetchall()
            conn.rollback()
    except ReconcileError:
        raise
    except Exception as exc:
        # Do not include DSN, SQL, driver messages, or bind data in reports.
        raise ReconcileError(type(exc).__name__, phase="database_read") from exc

    channels = [dict(zip(("channel_key", "organization_id", "channel_id"), row))
                for row in channel_rows]
    jobs = [dict(zip(("id", "channel_key", "source_id", "status", "buffer_post_id",
                      "created_at", "updated_at", "due_at", "buffer_due_at"), row))
            for row in job_rows]
    if any(row["channel_key"] not in ALLOWED_ROUTES for row in channels + jobs):
        raise ReconcileError("unexpected_route_returned", phase="database_validate")
    if any(row["status"] not in UNRESOLVED_STATUSES for row in jobs):
        raise ReconcileError("unexpected_status_returned", phase="database_validate")
    return jobs, channels


def _read_only_graphql(
    api_key: str,
    query: str,
    variables: dict[str, Any],
    *,
    post: Callable[..., Any] = requests.post,
) -> dict[str, Any]:
    if not api_key or not api_key.strip():
        raise ReconcileError("buffer_api_key_missing", phase="buffer_config")
    if not query.lstrip().startswith("query ") or re.search(r"\bmutation\b", query, re.I):
        raise ReconcileError("non_read_only_graphql_rejected", phase="buffer_request_guard")
    try:
        response = post(
            BUFFER_API_URL,
            headers={"Authorization": f"Bearer {api_key.strip()}",
                     "Content-Type": "application/json"},
            json={"query": query, "variables": variables},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise ReconcileError(type(exc).__name__, phase="buffer_http") from exc
    if response.status_code != 200:
        raise ReconcileError(f"http_{response.status_code}", phase="buffer_http")
    try:
        body = response.json()
    except (ValueError, AttributeError) as exc:
        raise ReconcileError("invalid_json", phase="buffer_json") from exc
    if not isinstance(body, dict) or body.get("errors") or not isinstance(body.get("data"), dict):
        raise ReconcileError("graphql_rejected", phase="buffer_graphql")
    return body["data"]


def _drive_file_id_from_asset_source(value: Any) -> str | None:
    """Extract only an exact public Drive id; never retain or print the URL."""
    if not isinstance(value, str) or len(value) > 8192:
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    allowed_hosts = {"drive.google.com", "drive.usercontent.google.com"}
    if parsed.scheme != "https" or parsed.username or parsed.password or host not in allowed_hosts:
        return None
    ids = parse_qs(parsed.query).get("id", [])
    if len(ids) != 1 or not DRIVE_ID_PATTERN.fullmatch(ids[0]):
        return None
    return ids[0]


def fetch_channel_posts(
    api_key: str,
    organization_id: str,
    channel_id: str,
    *,
    graphql: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch bounded Buffer posts for one allowed channel; return truncation."""
    if graphql is None:
        graphql = _read_only_graphql
    posts: list[dict[str, Any]] = []
    cursor = None
    for _ in range(MAX_POST_PAGES_PER_ROUTE):
        variables = {"organizationId": organization_id, "channelId": channel_id, "after": cursor}
        data = graphql(api_key, POSTS_QUERY, variables)
        connection = data.get("posts")
        if not isinstance(connection, dict) or not isinstance(connection.get("edges"), list):
            raise ReconcileError("posts_shape_invalid", phase="buffer_validate")
        for edge in connection["edges"]:
            node = (edge or {}).get("node") or {}
            if not isinstance(node, dict) or str(node.get("channelId") or "") != str(channel_id):
                continue
            assets = node.get("assets") or []
            source_ids = []
            for asset in assets:
                found = _drive_file_id_from_asset_source((asset or {}).get("source"))
                if found:
                    source_ids.append(found)
            # Explicit allowlist: only safe provider metadata is retained.
            posts.append({
                "id": str(node.get("id") or ""),
                "status": str(node.get("status") or ""),
                "channel_id": str(node.get("channelId") or ""),
                "created_at": _iso(node.get("createdAt")),
                "due_at": _iso(node.get("dueAt")),
                "sent_at": _iso(node.get("sentAt")),
                "external_link": node.get("externalLink") if isinstance(node.get("externalLink"), str) else None,
                "asset_source_file_ids": sorted(set(source_ids)),
            })
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            return posts, False
        cursor = page.get("endCursor")
        if not cursor:
            raise ReconcileError("pagination_cursor_missing", phase="buffer_validate")
    return posts, True


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        return result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def build_report(
    jobs: list[dict[str, Any]],
    channels: list[dict[str, Any]],
    posts_by_route: dict[str, list[dict[str, Any]]],
    *,
    complete_by_route: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Return exact matches and explicitly ambiguous time-only candidates."""
    complete_by_route = complete_by_route or {key: True for key in ALLOWED_ROUTES}
    channel_by_route = {row["channel_key"]: str(row["channel_id"]) for row in channels}
    result_jobs = []
    for job in jobs:
        route = job["channel_key"]
        route_posts = [post for post in posts_by_route.get(route, [])
                       if post.get("channel_id") == channel_by_route.get(route)]
        file_id = str(job.get("source_id") or "")
        exact = [post for post in route_posts
                 if post.get("id") == str(job.get("buffer_post_id") or "")
                 or file_id in post.get("asset_source_file_ids", [])]
        if exact:
            match_kind = "exact_buffer_post_id" if job.get("buffer_post_id") else "exact_asset_source_file_id"
            candidates = exact[:5]
            status = "exact_match" if len(exact) == 1 else "ambiguous_multiple_exact_matches"
        else:
            job_time = _parse_time(job.get("updated_at") or job.get("created_at"))
            candidates = []
            if job_time:
                for post in route_posts:
                    post_time = _parse_time(post.get("created_at"))
                    if post_time and abs(post_time - job_time) <= TIME_WINDOW:
                        candidates.append(post)
            candidates = candidates[:5]
            match_kind = "time_window_only" if candidates else "none"
            status = "ambiguous_time_candidates" if candidates else "no_exact_match"
        result_jobs.append({
            "job_id": int(job["id"]),
            "route": route,
            "source_file_id": file_id,
            "queue_status": job["status"],
            "buffer_post_id_recorded": str(job.get("buffer_post_id") or "") or None,
            "updated_at": _iso(job.get("updated_at")),
            "reconciliation": status,
            "match_method": match_kind,
            "buffer_history_complete": bool(complete_by_route.get(route, False)),
            "candidates": [{
                "post_id": post["id"], "buffer_status": post["status"],
                "channel_id": post.get("channel_id"),
                "created_at": post.get("created_at"), "due_at": post.get("due_at"),
                "sent_at": post.get("sent_at"), "link": post.get("external_link"),
                "source_file_id_exact": file_id in post.get("asset_source_file_ids", []),
            } for post in candidates],
        })
    return {
        "status": "read_only_reconciliation_candidates",
        "routes": list(ALLOWED_ROUTES),
        "queue_state_changed": False,
        "buffer_mutation_performed": False,
        "posts_requested_statuses": list(BUFFER_POST_STATUSES),
        "channel_ids_by_route": channel_by_route,
        "history_complete_by_route": {route: bool(complete_by_route.get(route, False)) for route in ALLOWED_ROUTES},
        "jobs": result_jobs,
    }


def run(
    *,
    api_key: str | None = None,
    database_url: str | None = None,
    connect: Callable[..., Any] | None = None,
    graphql: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    api_key = api_key if api_key is not None else os.environ.get("BUFFER_API_KEY", "")
    database_url = database_url if database_url is not None else os.environ.get("DASHBOARD_DATABASE_URL", "")
    jobs, channels = load_unresolved_jobs_and_channels(database_url, connect=connect)
    channel_by_route = {row["channel_key"]: row for row in channels}
    posts_by_route: dict[str, list[dict[str, Any]]] = {}
    complete_by_route: dict[str, bool] = {}
    for route in ALLOWED_ROUTES:
        channel = channel_by_route.get(route)
        if not channel or not channel.get("organization_id") or not channel.get("channel_id"):
            posts_by_route[route], complete_by_route[route] = [], False
            continue
        posts_by_route[route], truncated = fetch_channel_posts(
            api_key, str(channel["organization_id"]), str(channel["channel_id"]), graphql=graphql)
        complete_by_route[route] = not truncated
    return build_report(jobs, channels, posts_by_route, complete_by_route=complete_by_route)


if __name__ == "__main__":
    try:
        report = run()
    except ReconcileError as exc:
        report = {"status": "held", "phase": exc.phase, "error_code": exc.code,
                  "queue_state_changed": False, "buffer_mutation_performed": False}
        print(json.dumps(report, ensure_ascii=False))
        raise SystemExit(1)
    Path("buffer-x-readonly").mkdir(exist_ok=True)
    Path("buffer-x-readonly/report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
