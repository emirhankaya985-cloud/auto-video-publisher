"""Read-only fail-closed evidence for one missed normal Tarladaki noon slot."""
import json
import os
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlencode

from meta_bounded_retry import GitHub, PATH, REPO, WORKFLOW, complete_list, timestamp

MARKER = "docs/tarladaki-normal-noon-recovery-2026-12-12.md"
SUBJECT = "ops: check missed normal Tarladaki noon slot 2026-12-12"
LOOKBACK = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
OPENS = datetime(2026, 12, 12, 9, 53, tzinfo=timezone.utc)
EXPIRES = datetime(2026, 12, 12, 10, 20, tzinfo=timezone.utc)


def authorized(event, ref, subject, added, *, now, attempt, enabled, route_enabled):
    return (event == "push" and ref == "refs/heads/main" and subject == SUBJECT
            and MARKER in added and str(attempt) == "1" and enabled is True
            and route_enabled is True and OPENS <= now < EXPIRES)


def no_competing_attempt(api, this_run, now):
    if type(this_run) is not int or this_run <= 0 or not OPENS <= now < EXPIRES:
        return False
    query = urlencode({"branch": "main", "created": ">=" + LOOKBACK.isoformat(), "per_page": 100})
    rows = complete_list(api.get(f"/actions/workflows/{WORKFLOW}/runs?{query}"), "workflow_runs")
    own = [r for r in rows if r.get("id") == this_run]
    if len(own) != 1 or own[0].get("event") != "push" or own[0].get("run_attempt") != 1:
        return False
    for row in rows:
        rid = row.get("id")
        if (type(rid) is not int or rid <= 0 or row.get("path") != PATH
                or row.get("head_branch") != "main"
                or row.get("head_repository", {}).get("full_name") != REPO
                or not LOOKBACK <= timestamp(row.get("created_at")) <= now):
            return False
        if rid == this_run:
            continue
        # Even a queued competing route, a completed rotation with uncertain
        # history, or a failed same-route attempt makes this check audit-only.
        if row.get("status") != "completed" or row.get("event") != "schedule":
            return False
        jobs = complete_list(api.get(f"/actions/runs/{rid}/jobs?per_page=100"), "jobs")
        if not jobs or any(not isinstance(job.get("name"), str) for job in jobs):
            return False
        names = {job["name"] for job in jobs}
        expected_targets = ("meta (film)", "meta (daily_laugh)", "meta (gonle)", "meta (penguen)")
        if "meta (tarladaki)" in names or not names.intersection(expected_targets):
            return False
    return True


def can_publish_from_environment(now):
    # Missing credentials, partial evidence, timeout, or any API exception
    # produces a read-only audit and no retry. This module never calls POST.
    try:
        return no_competing_attempt(GitHub(os.environ["GH_TOKEN"]),
                                    int(os.environ["GITHUB_RUN_ID"]), now)
    except Exception:
        return False


def valid_fresh_plan(plans, state, run_id):
    if not isinstance(plans, list) or len(plans) > 1 or not isinstance(state, dict):
        return False
    entries = state.get("entries")
    if not isinstance(entries, dict):
        return False
    if not plans:
        return True
    plan = plans[0]
    if (not isinstance(plan, dict) or plan.get("route") != "tarladaki"
            or not str(plan.get("id") or "") or plan.get("resume_container_id")):
        return False
    platforms = plan.get("platforms")
    if (not isinstance(platforms, list) or not platforms or len(platforms) > 2
            or any(platform not in ("facebook", "instagram") for platform in platforms)
            or len(set(platforms)) != len(platforms)):
        return False
    for platform in platforms:
        row = entries.get(f"tarladaki:{platform}:{plan['id']}")
        if (not isinstance(row, dict) or row.get("status") != "intent"
                or str(row.get("run_id")) != str(run_id)
                or row.get("prepublish_retry_count", 0) != 0
                or any(row.get(flag) for flag in (
                    "container_resume", "expired_container_recovery",
                    "recovery_started_at_utc", "recovery_deadline_utc"))):
            return False
    return True


if __name__ == "__main__":
    try:
        now = datetime.now(timezone.utc)
        ok = (os.getenv("EXACT_NOON_FALLBACK") == "true"
              and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
              and os.getenv("PUBLISH_ACCOUNT_SCOPE") == "tarladaki"
              and valid_fresh_plan(
                  json.loads(Path("link-runtime/plan.json").read_text(encoding="utf-8")),
                  json.loads(Path("link-runtime/state.json").read_text(encoding="utf-8")),
                  os.getenv("GITHUB_RUN_ID"))
              and can_publish_from_environment(now)
              and datetime.now(timezone.utc) < EXPIRES)
    except (ValueError, OSError, TypeError):
        ok = False
    if not ok:
        raise SystemExit("Noon fallback held: no provider upload performed.")
    print("Noon fallback scope and freshness confirmed; this check performed no upload.")
