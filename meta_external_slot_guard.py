"""Fail-closed input, competing attempts and one fresh plan for independent Meta."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
import json
import os
import sys
import re

from meta_bounded_retry import GitHub, PATH, REPO, WORKFLOW, complete_list, timestamp

ROUTES = {
    "tarladaki": ("Europe/Istanbul", 7),
    "penguen": ("Europe/Istanbul", 37),
    "gonle": ("Europe/Istanbul", 37),
    "daily_laugh": ("America/New_York", 7),
}
NORMAL_HOURS = (9, 12, 15, 18, 21)


def admitted(env, now):
    if not (env.get("EXTERNAL_SLOT_REQUEST") == "true"
            and env.get("EXTERNAL_SLOT_ENABLED") == "true"
            and env.get("EXTERNAL_MASTER_ENABLED") == "true"
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and env.get("AUTO_BACKFILL_ENABLED") == "false"):
        return None
    route = env.get("PUBLISH_ACCOUNT_SCOPE")
    value = env.get("EXTERNAL_SLOT_EPOCH", "")
    if route not in ROUTES or not re.fullmatch(r"[0-9]{10}", value):
        return None
    target = datetime.fromtimestamp(int(value), tz=timezone.utc)
    zone, minute = ROUTES[route]
    local = target.astimezone(ZoneInfo(zone))
    if local.hour not in NORMAL_HOURS or local.minute != minute or local.second:
        return None
    if not target + timedelta(minutes=18) <= now < target + timedelta(minutes=53):
        return None
    return route, target


def uncontested(api, run_id, route, target, now):
    since = target - timedelta(minutes=3)
    q = urlencode({"branch": "main", "created": ">=" + since.isoformat(), "per_page": 100})
    rows = complete_list(api.get(f"/actions/workflows/{WORKFLOW}/runs?{q}"), "workflow_runs")
    own = [r for r in rows if r.get("id") == run_id]
    if len(own) != 1 or own[0].get("event") != "workflow_dispatch" or own[0].get("run_attempt") != 1:
        return False
    for row in rows:
        rid = row.get("id")
        if (type(rid) is not int or rid <= 0 or row.get("path") != PATH
                or row.get("head_branch") != "main"
                or row.get("head_repository", {}).get("full_name") != REPO
                or not since <= timestamp(row.get("created_at")) <= now):
            return False
        if rid == run_id:
            continue
        status = row.get("status")
        if status not in {"completed", "in_progress", "queued", "waiting", "requested", "pending"}:
            return False
        jobs = complete_list(api.get(f"/actions/runs/{rid}/jobs?filter=all&per_page=100"), "jobs")
        names = [j.get("name") for j in jobs]
        if not names or any(not isinstance(n, str) for n in names):
            return False
        matched = [re.fullmatch(r"meta \(([a-z_]+)\)", n) for n in names if n.startswith("meta ")]
        known_routes = set(ROUTES) | {"film", "film_second", "toonzone"}
        if not matched or any(m is None or m.group(1) not in known_routes for m in matched):
            return False
        scopes = {m.group(1) for m in matched}
        if route in scopes:
            return False
        if status != "completed":
            # Only a first-attempt external dispatch with a server-generated
            # exact single-route title and a matching job may be isolated.
            # Unknown, old-version or multi-account active runs still hold.
            title = re.fullmatch(r"AVP external_slot:([a-z_]+):([0-9]{10})", row.get("display_title") or "")
            if (row.get("event") != "workflow_dispatch" or row.get("run_attempt") != 1
                    or not title or title.group(1) not in ROUTES
                    or scopes != {title.group(1)}
                    or row.get("head_sha") != own[0].get("head_sha")
                    or not re.fullmatch(r"[0-9a-f]{40}", row.get("head_sha") or "")
                    or title.group(1) == route
                    or {route, title.group(1)} == {"tarladaki", "penguen"}):
                return False
    return True


def fresh(plan, state, route, run_id):
    from normal_noon_fallback import valid_fresh_plan
    # Reuse the exact one-fresh-source contract with a checked route mapping.
    if not isinstance(plan, list) or any(not isinstance(v, dict) or v.get("route") != route for v in plan):
        return False
    if not isinstance(state, dict) or not isinstance(state.get("entries"), dict):
        return False
    entries = {}
    prefix = route + ":"
    for k, v in state["entries"].items():
        if isinstance(k, str) and k.startswith(prefix):
            entries["tarladaki:" + k[len(prefix):]] = v
    return valid_fresh_plan([{**v, "route": "tarladaki"} for v in plan], {"entries": entries}, run_id)


def main():
    stage = sys.argv[1] if len(sys.argv) == 2 else ""
    now = datetime.now(timezone.utc)
    try:
        match = admitted(os.environ, now)
        run_id = int(os.environ["GITHUB_RUN_ID"])
        ok = match is not None and uncontested(GitHub(os.environ["GH_TOKEN"]), run_id, *match, now)
        if ok and stage == "verify":
            plan = json.loads(Path("link-runtime/plan.json").read_text(encoding="utf-8"))
            state = json.loads(Path("link-runtime/state.json").read_text(encoding="utf-8"))
            ok = fresh(plan, state, match[0], run_id)
        ok = ok and admitted(os.environ, datetime.now(timezone.utc)) is not None
    except Exception:
        ok = False
    if stage == "gate":
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
            out.write("mode=publish\npublish_allowed=true\n" if ok else "mode=audit\npublish_allowed=false\n")
        return 0
    if stage != "verify" or not ok:
        print("External slot held; no provider upload.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
