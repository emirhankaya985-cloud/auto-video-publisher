"""Fail-closed scheduler for evidence-backed Meta preparation retries."""
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

REPO = "emirhankaya985-cloud/auto-video-publisher"
PATH = ".github/workflows/public_link_schedule.yml"
WORKFLOW = PATH.rsplit("/", 1)[-1]
BASE = "https://api.github.com/repos/" + REPO
LIMIT = 4_000_000
ROUTES = {"gonle": "Europe/Istanbul", "daily_laugh": "America/New_York"}
READY_REASONS = {"media_preparation_failed", "source_or_cover_preparation_failed"}


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    out = datetime.fromisoformat(value)
    if out.utcoffset() is None:
        raise ValueError("naive timestamp")
    return out


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token):
        if not token:
            raise ValueError("missing credential")
        self.opener = build_opener(NoRedirect())
        self.headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _read(self, request):
        with self.opener.open(request, timeout=20) as response:
            body = response.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ValueError("oversize response")
            return body

    def get(self, path):
        return json.loads(self._read(Request(BASE + path, headers=self.headers)))

    def receipt(self, artifact_id):
        if type(artifact_id) is not int or artifact_id <= 0:
            raise ValueError("invalid artifact ID")
        request = Request(BASE + f"/actions/artifacts/{artifact_id}/zip", headers=self.headers)
        try:
            data = self._read(request)
        except HTTPError as exc:
            target = exc.headers.get("Location", "")
            parsed = urlsplit(target)
            hostname = parsed.hostname or ""
            if (exc.code != 302 or parsed.scheme != "https" or parsed.username or parsed.password
                    or parsed.port is not None or not hostname.endswith(".blob.core.windows.net")):
                raise ValueError("untrusted artifact redirect") from None
            data = self._read(Request(target))  # Never forward the GitHub token.
        with ZipFile(io.BytesIO(data)) as archive:
            if archive.namelist() != ["incidents.json"]:
                raise ValueError("invalid artifact layout")
            info = archive.getinfo("incidents.json")
            if info.file_size > LIMIT:
                raise ValueError("oversize receipt")
            return json.loads(archive.read(info))

    def dispatch(self, route):
        if route not in ROUTES:
            raise ValueError("unapproved route")
        endpoint = BASE + f"/actions/workflows/{WORKFLOW}/dispatches"
        data = json.dumps({"ref": "main", "inputs": {
            "mode": "publish", "account_scope": "retry_" + route
        }}).encode()
        # No retry or re-issue on timeout/unknown result.
        with self.opener.open(Request(endpoint, method="POST", data=data,
                                      headers={**self.headers, "Content-Type": "application/json"}),
                              timeout=20) as response:
            if response.status not in {200, 204}:
                raise ValueError("unexpected dispatch status")


def complete_list(payload, key):
    if not isinstance(payload, dict):
        raise ValueError("invalid GitHub response")
    rows = payload.get(key)
    if (not isinstance(rows, list) or type(payload.get("total_count")) is not int
            or payload["total_count"] != len(rows) or len(rows) > 100
            or any(not isinstance(row, dict) for row in rows)):
        raise ValueError("partial evidence")
    return rows


def eligible_receipt(receipt, *, run_id, route, now):
    if (not isinstance(receipt, dict) or receipt.get("schema") != 2
            or str(receipt.get("run_id")) != str(run_id) or receipt.get("state_available") is not True):
        return False
    recorded = timestamp(receipt.get("created_at_utc"))
    tz = ZoneInfo(ROUTES[route])
    if (not timedelta() <= now - recorded <= timedelta(minutes=70)
            or recorded.astimezone(tz).date() != now.astimezone(tz).date()):
        return False
    zero = ("confirmed_new_posts", "unverified_done_entries", "uncertain_pending_reconciliation",
            "held_for_review")
    if any(type(receipt.get(key)) is not int or receipt[key] != 0 for key in zero):
        return False
    prior = receipt.get("previous_ambiguous_by_route")
    if not isinstance(prior, dict) or not all(type(n) is int and n >= 0 for n in prior.values()):
        return False
    if prior.get(route, 0) or prior.get("unknown", 0):
        return False
    blockers = receipt.get("planning_blocker_counts")
    if not isinstance(blockers, dict) or not blockers or any(type(n) is not int or n != 0 for n in blockers.values()):
        return False
    outcomes = receipt.get("step_outcomes")
    if (not isinstance(outcomes, dict) or any(outcomes.get(s) != "success"
           for s in ("preflight", "verify", "plan")) or outcomes.get("publish") != "failure"):
        return False
    rows = receipt.get("incidents")
    count = receipt.get("safe_pre_upload_retries")
    return (isinstance(rows, list) and type(count) is int and 0 < count == len(rows)
            and all(isinstance(row, dict) and row.get("route") == route
                    and row.get("status") == "ready"
                    and row.get("platform") in {"facebook", "instagram"}
                    and row.get("reason") in READY_REASONS
                    and row.get("action") == "safe_to_reprepare_next_tick"
                    for row in rows))


def decide(api, now):
    since = now - timedelta(hours=2)
    query = urlencode({"branch": "main", "created": ">=" + since.isoformat(), "per_page": 100})
    runs = complete_list(api.get(f"/actions/workflows/{WORKFLOW}/runs?" + query), "workflow_runs")
    if any(row.get("path") != PATH or row.get("head_branch") != "main"
           or row.get("head_repository", {}).get("full_name") != REPO for row in runs):
        raise ValueError("run origin mismatch")
    if any(row.get("status") != "completed" for row in runs):
        return {"status": "hold", "reason": "publisher_active"}
    if any(row.get("event") == "workflow_dispatch" for row in runs):
        return {"status": "hold", "reason": "recent_dispatch"}
    # Conservatively allow only the most recent production run. An unrelated
    # later run may hide a valid retry, but cannot cause a stale one.
    original = max(runs, key=lambda row: timestamp(row.get("created_at")), default=None)
    if (not original or original.get("event") != "schedule" or original.get("run_attempt") != 1
            or original.get("conclusion") != "failure"
            or not timedelta() <= now - timestamp(original["created_at"]) <= timedelta(minutes=70)):
        return {"status": "hold", "reason": "no_recent_failed_schedule"}
    run_id = original.get("id")
    if type(run_id) is not int or run_id <= 0:
        raise ValueError("invalid run ID")
    artifacts = complete_list(api.get(f"/actions/runs/{run_id}/artifacts?per_page=100"), "artifacts")
    candidates = []
    for route in ROUTES:
        matching = [artifact for artifact in artifacts if artifact.get("name") == f"link-incident-report-{route}"]
        if len(matching) != 1:
            continue
        artifact = matching[0]
        if artifact.get("expired") is not False or artifact.get("workflow_run", {}).get("id") != run_id:
            continue
        if eligible_receipt(api.receipt(artifact.get("id")), run_id=run_id, route=route, now=now):
            candidates.append(route)
    if len(candidates) != 1:
        return {"status": "hold", "reason": "pre_upload_evidence_missing_or_ambiguous", "source_run_id": run_id}
    return {"status": "ready", "route": candidates[0], "source_run_id": run_id}


def run(api, now, *, dispatch_allowed=False):
    decision = decide(api, now)
    if decision["status"] == "ready":
        decision["status"] = "dry_run"
        if dispatch_allowed:
            # Confirm the identical decision immediately before the write.
            snapshot = decide(api, datetime.now(timezone.utc))
            if snapshot != {**decision, "status": "ready"}:
                return {"status": "hold", "reason": "evidence_changed"}
            api.dispatch(decision["route"])
            decision["status"] = "dispatch_accepted_not_publication"
    return decision


def main():
    if os.getenv("GITHUB_REPOSITORY") != REPO or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise ValueError("wrong repository or branch")
    write = (os.getenv("GITHUB_EVENT_NAME") == "schedule" and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
             and os.getenv("LINK_AUTOMATION_ENABLED") == "true"
             and os.getenv("META_SAFE_RETRY_ENABLED") == "true")
    result = run(GitHub(os.getenv("GH_TOKEN")), datetime.now(timezone.utc), dispatch_allowed=write)
    print(json.dumps(result, sort_keys=True))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print("Meta retry check: `" + json.dumps(result, sort_keys=True) + "`", file=summary)


if __name__ == "__main__":
    try:
        main()
    except (URLError, ValueError, TypeError, AttributeError, KeyError, BadZipFile, OSError):
        print("Meta retry held: evidence unavailable or dispatch outcome unknown; never retry blindly.",
              file=sys.stderr)
        sys.exit(1)
