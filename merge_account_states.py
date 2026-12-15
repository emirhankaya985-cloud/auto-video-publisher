"""Reconcile independent account artifacts into the legacy read-only report.

Publishing jobs never consume this combined report once scoped artifacts exist.
A sibling failure cannot overwrite another account's authoritative state.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

SCOPES = ("tarladaki", "penguen", "gonle", "daily_laugh",
          "film", "toonzone")


def _check(state):
    if not isinstance(state, dict) or state.get("schema") != 1:
        raise ValueError("Invalid state schema")
    if not isinstance(state.get("entries"), dict):
        raise ValueError("Invalid publication entries")
    if not isinstance(state.get("episode_days", {}), dict):
        raise ValueError("Invalid episode cursor")
    return state


def merge_account_states(base, account_states):
    """Merge ONLY the chosen route's entries, never foreign/stale snapshots."""
    merged = copy.deepcopy(_check(base))
    if not isinstance(account_states, dict):
        raise ValueError("Invalid scoped result set")
    for scope, incoming in account_states.items():
        if scope not in SCOPES:
            raise ValueError("Unrecognized account scope")
        incoming = _check(incoming)
        for key, row in incoming["entries"].items():
            if not isinstance(row, dict) or not isinstance(row.get("route"), str):
                raise ValueError("Invalid publication entry")
            if row["route"] == scope:
                if not key.startswith(scope + ":"):
                    raise ValueError("Entry key does not match account")
                merged["entries"][key] = copy.deepcopy(row)
        for name in ("archive_replay_receipts", "archive_replay_cycles"):
            values = incoming.get(name, {})
            if not isinstance(values, dict):
                raise ValueError("Invalid archive replay state")
            for key, value in values.items():
                if isinstance(key, str) and key.startswith(scope + ":"):
                    merged.setdefault(name, {})[key] = copy.deepcopy(value)
        holds = incoming.get("permanent_source_quarantine", {})
        if not isinstance(holds, dict):
            raise ValueError("Invalid permanent quarantine")
        if holds:
            target = merged.setdefault("permanent_source_quarantine", {})
            if not isinstance(target, dict):
                raise ValueError("Invalid prior quarantine")
            for key, hold in holds.items():
                if not isinstance(key, str) or not isinstance(hold, dict):
                    raise ValueError("Invalid quarantine record")
                if key.startswith(scope + ":"):
                    # Append-only. New scoped snapshots cannot erase prior holds.
                    existing = target.setdefault(key, copy.deepcopy(hold))
                    for field, value in hold.items():
                        existing.setdefault(field, copy.deepcopy(value))
        alerts = incoming.get("queue_alert_days", {})
        if alerts:
            if not isinstance(alerts, dict):
                raise ValueError("Invalid scoped alert days")
            if scope in alerts:
                merged.setdefault("queue_alert_days", {})[scope] = alerts[scope]
        if scope == "toonzone":
            merged.setdefault("episode_days", {}).update(
                copy.deepcopy(incoming.get("episode_days", {})))
    return merged


def read_scoped_results(root):
    """Result beats intent within each job, including partial publish failures."""
    results = {}
    for scope in SCOPES:
        for kind in ("result", "intent"):
            candidate = root / ("link-state-" + kind + "-" + scope)
            if not candidate.is_dir():
                continue
            matches = list(candidate.rglob("state.json"))
            if len(matches) != 1:
                raise ValueError("Ambiguous scoped publication state")
            results[scope] = json.loads(matches[0].read_text(encoding="utf-8"))
            break
    return results


def write_empty_merge_report(path):
    """Record missing receipts without overwriting the last combined state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema": 1, "merged_accounts": [],
                    "missing_accounts": list(SCOPES),
                    "publication_verified": False}, indent=2),
        encoding="utf-8")


def main():
    # Only the aggregator can write the combined legacy receipt. Never use a
    # scoped environment value here or accidentally read a sibling's archive.
    if os.getenv("PUBLISH_ACCOUNT_SCOPE"):
        raise RuntimeError("Account-scoped job cannot aggregate other accounts")
    scoped = read_scoped_results(Path("link-runtime/account-artifacts"))
    if not scoped:
        # A failed account job can stop before its scoped state is archived.
        # Keep the last combined receipt and report missing evidence instead.
        write_empty_merge_report(Path("link-runtime/merge-account-report.json"))
        print("No account receipts were available; prior combined state preserved.")
        return False
    from public_link_runtime import restore, save, STATE

    prior = restore()
    combined = merge_account_states(prior, scoped)
    save(STATE, combined)
    Path("link-runtime/merge-account-report.json").write_text(
        json.dumps({"schema": 1, "merged_accounts": sorted(scoped),
                    "missing_accounts": sorted(set(SCOPES) - set(scoped)),
                    "publication_verified": False}, indent=2),
        encoding="utf-8")
    print("Merged read-only account receipts:", ", ".join(sorted(scoped)))
    return True


if __name__ == "__main__":
    has_combined_state = main()
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            print(f"has_combined_state={str(has_combined_state).lower()}", file=stream)
