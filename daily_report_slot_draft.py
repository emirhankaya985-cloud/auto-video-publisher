"""Offline admission model; not wired to any production workflow or service."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

ISTANBUL = ZoneInfo("Europe/Istanbul")
PRIMARY = "59 20 * * *"
BACKUP = "47 21 * * *"


def admission_slot(schedule, now, *, attempt=1):
    if (
        schedule not in {PRIMARY, BACKUP}
        or attempt != 1
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        return None
    local = now.astimezone(ISTANBUL)
    if local.time() >= time(23, 59) and schedule == PRIMARY:
        return local.date()
    begin = time(0, 47) if schedule == BACKUP else time(0)
    if begin <= local.time() < time(1, 15):
        return local.date() - timedelta(days=1)
    return None


def complete_uncontested_index(payload, *, self_id, workflow_id, slot, now):
    """Return false on incomplete, invalid, or competing created-window evidence.

    Fetch the first page with workflow+branch+event+created filters and a page
    size of 100. The response must include the current backup at exactly once.
    The REST response lacks cron identity: any other row blocks the backup.
    """
    if not isinstance(payload, dict):
        return False
    rows = payload.get("workflow_runs")
    total = payload.get("total_count")
    if (
        not isinstance(rows, list)
        or type(total) is not int
        or total != len(rows)
        or not 1 <= len(rows) <= 100
    ):
        return False
    if type(self_id) is not int or self_id <= 0 or type(workflow_id) is not int or workflow_id <= 0:
        return False
    low = datetime.combine(slot, time(23, 30), tzinfo=ISTANBUL)
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return False
        run_id = row.get("id")
        if (
            type(run_id) is not int
            or run_id <= 0
            or run_id in seen
            or row.get("event") != "schedule"
            or row.get("head_branch") != "main"
            or row.get("workflow_id") != workflow_id
        ):
            return False
        seen.add(run_id)
        try:
            stamp = datetime.fromisoformat(row["created_at"])
            if stamp.tzinfo is None or stamp.utcoffset() is None or not low <= stamp <= now:
                return False
        except (KeyError, ValueError, TypeError):
            return False
    return seen == {self_id}


def decide(schedule, now, *, attempt, index, self_id, workflow_id, claim):
    """Call the supplied immutable DB slot claim only after policy checks.

    The caller must not supply a retry/reclaim claim or any local fallback.
    The shared claim key covers both cron types and the Istanbul slot date.
    """
    slot = admission_slot(schedule, now, attempt=attempt)
    if slot is None:
        return "outside_or_repeated"
    if schedule == BACKUP and not complete_uncontested_index(
        index, self_id=self_id, workflow_id=workflow_id, slot=slot, now=now
    ):
        return "observed_or_unverified"
    try:
        result = claim(f"meta-daily-report-slot-v1|{slot.isoformat()}")
    except Exception:
        return "claim_unverified"
    return {True: "admit", False: "already_claimed"}[result] if type(result) is bool else "claim_unverified"
