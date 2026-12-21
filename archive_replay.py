"""Owner-authorized complete catalog rounds; confirmed receipts only."""
import copy
import re

ROUTES = {"tarladaki", "penguen", "gonle", "daily_laugh", "film"}


UNORDERED = ROUTES - {"film"}


# Permanent baseline from 49484288566's incident report and state artifact.
# The 24 platform rows represent these exact source IDs. No automatic removal.
OWNER_HOLD_IDS = frozenset({
    "1Zn8kYmexuUe3z1EKLtCrKFCwj4qVnIa2",
    "1GwnMxUQHRTQw_Q5s0VGHjiUARYa91FHx",
    "1gHlBKdHEo9_RcN1Hi1oGWxhOpRPBXetZ",
    "1sbIQSCuZmssaUq3qJyeRYOCe4SYOjmPw",
    "16LnxBnKA-Zk4utrGU5yudGhAAMfOnQIO",
    "1fuH0A0jy6sfxeZPwEUl9Kwg7r8cXW_RF",
    "1vLtm3vSZb215jcedyBiKPqAV3eax4weg",
    "19PKFzVKw9hQeIKmSyiQW39wjmuTuzh7U",
    "1lNTPnURctbb6OFJqmL-u57pzXHsM0UUG",
    "1UYTEnk4NuB4qaIhD8PckvJs0VC0fYwQG",
    "1z05O06g4GCrV5GbSTA9hNmM9595f3dbk",
    "1diow8JXhvGOXpNjEtQLBUOYEQSYLmjO5",
    "1kCctNiyactmgQYVe8CiEl2Yi4ID54AS-",
    "1QES8SKz2jTSvZF7QtnTzRUGiKEAsMcdK",
    "1xPX5gVpmX5UCO3unim5L-iYE2PYIdkql",
    "19DUc7Ioc0boAze3AicIatk_mZSJcG2xH",  # tarladaki 770.mp4 (orphaned pre-publish intent from run 49576121037)
})


def capture_quarantine(state, run_id=None, *, include_unresolved=True):
    """Preserve old ambiguous attempts and explicit no-repost holds across platforms."""
    holds = state.setdefault("permanent_source_quarantine", {})
    if not isinstance(holds, dict):
        raise ValueError("Invalid persistent quarantine")
    for key, row in state["entries"].items():
        if not isinstance(row, dict) or not isinstance(key, str):
            continue
        route, platform, sep_id = (key.split(":", 2) + ["", ""])[:3]
        if route not in ROUTES | {"film_second"} or platform not in {"facebook", "instagram"} or not sep_id:
            continue
        failure = row.get("failure")
        failure = failure if isinstance(failure, dict) else {}
        ambiguous = (include_unresolved and row.get("status") in {"intent", "uncertain"}
                     and (not run_id or str(row.get("run_id") or "") != str(run_id)))
        held = (row.get("status") == "held" and failure.get("safe_to_repost") is False)
        if not (ambiguous or held or sep_id in OWNER_HOLD_IDS):
            continue
        # Append-only evidence; a later done row cannot erase this hold.
        hold = holds.setdefault(key, {"source_id": sep_id, "route": route, "platform": platform,
                                      "origin_run_id": str(row.get("run_id") or ""),
                                      "reason": "unresolved" if ambiguous else "owner_review_required"})
        digest = row.get("source_sha256")
        if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest):
            hold.setdefault("source_sha256", digest)
        if valid_visual(row.get("visual_fingerprint")):
            hold.setdefault("visual_fingerprint", copy.deepcopy(row["visual_fingerprint"]))
    return holds


def quarantined(state, source_id, digest=None, fingerprint=None):
    from media_similarity import similar
    if str(source_id) in OWNER_HOLD_IDS:
        return True
    holds = state.get("permanent_source_quarantine", {})
    if not isinstance(holds, dict):
        return True
    return any(not isinstance(row, dict) or str(row.get("source_id")) == str(source_id)
               or (digest is not None and row.get("source_sha256") == digest)
               or (fingerprint is not None and similar(fingerprint, row.get("visual_fingerprint")))
               for row in holds.values())


def last_receipts(state, route, platform):
    """All possible most recent receipts; ambiguous order fails closed."""
    rows = [row for name in ("entries", "archive_replay_receipts")
            for row in state.get(name, {}).values()
            if isinstance(row, dict) and row.get("route") == route
            and row.get("platform") == platform and row.get("status") == "done"]
    # Missing or invalid publication dates make the latest content unknown.
    from datetime import date
    try:
        if any(not isinstance(row.get("day"), str)
               or date.fromisoformat(row["day"]).isoformat() != row["day"] for row in rows):
            return []
    except (ValueError, TypeError):
        return []
    if not rows:
        return []
    day = max(row["day"] for row in rows)
    latest = [row for row in rows if row["day"] == day]
    # If all timestamps are independently recorded, choose the latest time.
    if all(isinstance(row.get("published_at_utc"), str) for row in latest):
        from datetime import datetime
        try:
            times = [datetime.fromisoformat(row["published_at_utc"].replace("Z", "+00:00"))
                     for row in latest]
            if all(t.tzinfo is not None for t in times):
                newest = max(times)
                latest = [row for row, t in zip(latest, times) if t == newest]
        except (ValueError, TypeError):
            pass
    return latest


def intervening_source(state, route, platform, source_id, digest):
    latest = last_receipts(state, route, platform)
    return bool(latest) and all(strong_receipt(row, route, platform)
                                and not quarantined(state, row["source_id"],
                                                    row["source_sha256"],
                                                    row.get("visual_fingerprint"))
                                and row["source_id"] != source_id
                                and row["source_sha256"] != digest for row in latest)


def replay_visual_safe(state, route, platform, source_id, digest, fingerprint):
    from media_similarity import similar
    latest = last_receipts(state, route, platform)
    return (not quarantined(state, source_id, digest, fingerprint)
            and valid_visual(fingerprint) and bool(latest)
            and all(strong_receipt(row, route, platform)
                    and row["source_id"] != source_id and row["source_sha256"] != digest
                    and valid_visual(row.get("visual_fingerprint"))
                    and not similar(fingerprint, row["visual_fingerprint"]) for row in latest))


def live_replay_safe(state, route, platform, source_id, digest, fingerprint,
                     history, day, remote_day, remote_timestamp):
    """Fresh provider GET: fail if today or the newest real post is unbound."""
    from media_similarity import similar
    if not history or not valid_visual(fingerprint):
        return False
    try:
        times = [remote_timestamp(row) for row in history]
        newest = max(times)
        relevant = [row for row, when in zip(history, times)
                    if when == newest or remote_day(row) == day]
    except (ValueError, KeyError, RuntimeError, TypeError):
        return False
    known = list(receipts(state, route, platform))
    for remote in relevant:
        pid = str(remote.get("id") or "")
        matches = [row for row in known if str(row["post_id"]) == pid]
        if (not pid.isdecimal() or not matches
                or any(row["source_id"] == source_id or row["source_sha256"] == digest
                       or not valid_visual(row.get("visual_fingerprint"))
                       or similar(fingerprint, row["visual_fingerprint"])
                       for row in matches)):
            return False
    return bool(relevant)


def read_only_identity_report(state, route, platform, history):
    """Count current exact provider IDs; never promote weak identity or release holds."""
    live = {str(row.get("id")) for row in history if str(row.get("id") or "").isdecimal()}
    result = {"strong_live": 0, "strong_archived_only": 0, "weak": 0, "quarantined": 0}
    for key, row in state["entries"].items():
        if row.get("route") != route or row.get("platform") != platform:
            continue
        source_id = key.split(":", 2)[-1]
        if quarantined(state, source_id, row.get("source_sha256"), row.get("visual_fingerprint")):
            result["quarantined"] += 1
        elif not strong_receipt(row, route, platform) or row["source_id"] != source_id:
            result["weak"] += 1
        elif str(row["post_id"]) in live:
            result["strong_live"] += 1
        else:
            result["strong_archived_only"] += 1
    return result


def strong_receipt(row, route, platform):
    """Caption-only evidence never authorizes a new round or a caption exception."""
    return (isinstance(row, dict) and row.get("status") == "done"
            and row.get("route") == route and row.get("platform") == platform
            and isinstance(row.get("source_id"), str) and bool(row["source_id"])
            and re.fullmatch(r"[0-9a-f]{64}", str(row.get("source_sha256", ""))) is not None
            and str(row.get("post_id") or "").isdecimal()
            and row.get("reconciliation_proof") != "unique_platform_history_caption"
            and (str(row.get("publication_run_id") or "").isdecimal()
                 or row.get("proof") == "verified-afk-log"))


def receipts(state, route, platform):
    for collection in ("entries", "archive_replay_receipts"):
        for row in state.get(collection, {}).values():
            if strong_receipt(row, route, platform):
                yield row


def replay_identity_safe(state, route, platform, source_id, digest, day, number):
    # A different ID with identical bytes is still a duplicate, even in a
    # later round. An exact ID can only repeat on another day/round.
    for key, row in state.get("entries", {}).items():
        if (isinstance(row, dict) and row.get("route") == route
                and row.get("platform") == platform
                and key != f"{route}:{platform}:{source_id}"
                and row.get("status") in {"done", "intent", "uncertain", "held"}
                and row.get("source_sha256") == digest):
            return False
    for row in receipts(state, route, platform):
        same_id = row["source_id"] == source_id
        same_content = row["source_sha256"] == digest
        if same_id and not same_content or same_content and not same_id:
            return False
        if same_id and (row.get("day") == day or row.get("archive_replay_cycle", 1) == number):
            return False
    return True


def valid_visual(fp):
    return (isinstance(fp, dict) and fp.get("version") == 1
            and type(fp.get("duration_ms")) is int and fp["duration_ms"] > 0
            and isinstance(fp.get("frames"), list) and len(fp["frames"]) == 3
            and all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{16}", v)
                    for v in fp["frames"]))


def caption_collision_proof(state, route, platform, source_id, history, cap_hash, caption_key):
    """All matching provider IDs must map to independently verified other bytes."""
    if route not in UNORDERED:
        return None
    matches = [str(row.get("id") or "") for row in history
               if caption_key(row.get("description") or row.get("caption") or "") == cap_hash]
    if not matches or any(not pid.isdecimal() for pid in matches):
        return None
    proof = []
    for pid in sorted(set(matches)):
        rows = [row for row in receipts(state, route, platform) if str(row["post_id"]) == pid]
        identities = {(row["source_id"], row["source_sha256"]) for row in rows}
        if len(identities) != 1 or any(row["source_id"] == source_id for row in rows):
            return None
        if not rows or not all(valid_visual(row.get("visual_fingerprint"))
                               and not quarantined(state, row["source_id"], row["source_sha256"],
                                                   row["visual_fingerprint"]) for row in rows):
            return None
        row = rows[0]
        if any(other["visual_fingerprint"] != row["visual_fingerprint"] for other in rows):
            return None
        proof.append({"post_id": pid, "source_id": row["source_id"],
                      "source_sha256": row["source_sha256"],
                      "visual_fingerprint": row["visual_fingerprint"]})
    return proof


def proof_still_bound(state, route, platform, proof):
    if route not in UNORDERED or not isinstance(proof, list) or not proof:
        return False
    known = list(receipts(state, route, platform))
    return all(isinstance(entry, dict) and any(
        str(row["post_id"]) == entry.get("post_id")
        and row["source_id"] == entry.get("source_id")
        and row["source_sha256"] == entry.get("source_sha256")
        and row.get("visual_fingerprint") == entry.get("visual_fingerprint")
        for row in known) for entry in proof)


def distinct_caption_source(proof, source_id, digest, fingerprint):
    from media_similarity import similar
    return (isinstance(proof, list) and bool(proof) and valid_visual(fingerprint)
            and re.fullmatch(r"[0-9a-f]{64}", str(digest or "")) is not None
            and all(isinstance(row, dict) and row.get("source_id") != source_id
                    and str(row.get("post_id") or "").isdecimal()
                    and re.fullmatch(r"[0-9a-f]{64}", str(row.get("source_sha256", "")))
                    and row["source_sha256"] != digest
                    and valid_visual(row.get("visual_fingerprint"))
                    and not similar(fingerprint, row["visual_fingerprint"])
                    for row in proof))


def _confirmed(row, route, platform, item, live, caption_key, remote_day):
    pid = str(row.get("post_id") or "")
    if (row.get("status") != "done" or row.get("route") != route
            or row.get("platform") != platform or row.get("file") != item["name"]
            or not pid.isdecimal() or not isinstance(row.get("day"), str)):
        return False
    # The stricter proof is only for archive replays, including ordered Film.
    # Normal Film sequence planning and recovery are not changed.
    return strong_receipt(row, route, platform) and row["source_id"] == str(item["id"])


def reserve_replay(state, route, page, videos, platforms, counts, due, histories,
                   day, run_id, caption_key, remote_day, caption_loader=None):
    if route not in ROUTES or not run_id or not videos:
        return None
    if len(videos) < 2:
        return None  # Another verified source must intervene before any repeat.
    capture_quarantine(state, run_id)
    entries = state["entries"]
    ids = [str(item["id"]) for item in videos]
    if len(set(ids)) != len(ids):
        return None
    cycles = state.setdefault("archive_replay_cycles", {})
    candidates = {}
    for p in platforms:
        if counts.get(p, 0) >= due:
            continue
        # A replay is not permission to retry an ambiguous provider write.
        if any(row.get("route") == route and row.get("platform") == p
               and row.get("day") == day and row.get("status") in {"intent", "uncertain"}
               for row in entries.values()):
            continue
        live = {str(r.get("id")): r for r in histories.get(p, [])}
        rows = {str(item["id"]): entries.get(f"{route}:{p}:{item['id']}", {})
                for item in videos}
        # Owner-approved permanent no-repost sources are excluded, not
        # counted as completed and never rearmed. Every other catalog member
        # still needs exact original receipt proof. Unknown non-held sources
        # therefore keep blocking replay, as do singleton eligible catalogs.
        eligible = [
            item for item in videos
            if not quarantined(state, item["id"],
                               rows[str(item["id"])].get("source_sha256"),
                               rows[str(item["id"])].get("visual_fingerprint"))
        ]
        eligible_ids = [str(item["id"]) for item in eligible]
        if len(eligible_ids) < 2 or not all(
                _confirmed(rows[str(item["id"])], route, p, item, live,
                           caption_key, remote_day) for item in eligible):
            continue
        cycle_key = f"{route}:{p}"
        cycle = cycles.get(cycle_key)
        if cycle is None:
            cycle = {"number": 2, "members": eligible_ids, "seen": []}
        else:
            cycle = copy.deepcopy(cycle)
            if (type(cycle.get("number")) is not int or cycle["number"] < 2
                    or not isinstance(cycle.get("members"), list)
                    or not isinstance(cycle.get("seen"), list)):
                continue
        number = cycle["number"]
        prior_members = set(cycle["members"])
        seen = set(cycle["seen"]) & set(eligible_ids)
        # New items published normally join the current round, not a separate
        # catch-up round. Only confirmed replay rows advance existing members.
        seen.update(i for i in eligible_ids if i not in prior_members
                    or rows[i].get("archive_replay_cycle") == number)
        if seen == set(eligible_ids):
            number += 1
            seen.clear()
        cycles[cycle_key] = {"number": number, "members": eligible_ids,
                             "seen": [i for i in eligible_ids if i in seen]}
        item = next(item for item in eligible if str(item["id"]) not in seen)
        row = rows[str(item["id"])]
        if row["day"] >= day or quarantined(state, item["id"], row.get("source_sha256"),
                                            row.get("visual_fingerprint")):
            continue
        if (not intervening_source(state, route, p, str(item["id"]), row["source_sha256"])
                or not replay_identity_safe(state, route, p, str(item["id"]),
                                            row["source_sha256"], day, number)):
            continue
        caption = row.get("publish_caption")
        if not isinstance(caption, str) or not caption.strip():
            receipt = live.get(str(row["post_id"]), {})
            caption = receipt.get("description") or receipt.get("caption")
        if not isinstance(caption, str) or not caption.strip():
            if caption_loader is None:
                continue
            try:
                caption = caption_loader(item, p)
            except (OSError, RuntimeError, ValueError, KeyError):
                continue
        if not isinstance(caption, str) or not caption.strip():
            continue
        candidates[p] = (item, row, caption, number)
    if not candidates:
        return None
    # Maintain catalog order independently for Facebook and Instagram.
    selected_id = min((str(v[0]["id"]) for v in candidates.values()), key=ids.index)
    targets = [p for p in platforms if p in candidates
               and str(candidates[p][0]["id"]) == selected_id]
    item = candidates[targets[0]][0]
    archive = state.setdefault("archive_replay_receipts", {})
    captions = {}
    for p in targets:
        _, row, caption, number = candidates[p]
        key = f"{route}:{p}:{item['id']}"
        receipt_key = key + ":" + str(row["post_id"])
        archive.setdefault(receipt_key, copy.deepcopy(row))
        entry = dict(route=route, platform=p, status="intent", file=item["name"],
                     source_id=str(item["id"]), day=day, run_id=run_id,
                     caption_hash=caption_key(caption), publish_caption=caption,
                     caption_source=row.get("caption_source") or "archive-replay",
                     prepublish_retry_count=0, archive_replay=True,
                     archive_replay_receipt=receipt_key, archive_replay_cycle=number)
        if re.fullmatch(r"[0-9a-f]{64}", str(row.get("source_sha256", ""))):
            entry["source_sha256"] = row["source_sha256"]
        entries[key] = entry
        captions[p] = caption
    return dict(item, route=route, page=page, platforms=targets,
                captions=captions, caption_source="archive-replay", archive_replay=True)


def is_reserved_replay(item, state, run_id):
    if not item.get("archive_replay") or item.get("route") not in ROUTES or not run_id:
        return False
    archive = state.get("archive_replay_receipts", {})
    if not item.get("platforms"):
        return False
    for p in item["platforms"]:
        key = f"{item['route']}:{p}:{item['id']}"
        row = state["entries"].get(key, {})
        prior = archive.get(row.get("archive_replay_receipt"), {})
        cycle = state.get("archive_replay_cycles", {}).get(f"{item['route']}:{p}", {})
        if quarantined(state, item["id"], prior.get("source_sha256"), prior.get("visual_fingerprint")):
            return False
        if (not strong_receipt(prior, item["route"], p)
                or prior["source_id"] != str(item["id"])
                or row.get("source_id") != str(item["id"])
                or row.get("source_sha256") != prior["source_sha256"]
                or not intervening_source(state, item["route"], p, str(item["id"]), prior["source_sha256"])
                or not replay_identity_safe(state, item["route"], p, str(item["id"]),
                                            prior["source_sha256"], row.get("day"),
                                            row.get("archive_replay_cycle"))):
            return False
        if (row.get("archive_replay") is not True or row.get("run_id") != run_id
                or row.get("status") != "intent" or prior.get("status") != "done"
                or prior.get("route") != item["route"] or prior.get("platform") != p
                or prior.get("file") != item["name"] or row.get("file") != item["name"]
                or not str(prior.get("post_id") or "").isdecimal()
                or not isinstance(prior.get("day"), str)
                or prior["day"] >= row.get("day", "")
                or row.get("archive_replay_cycle") != cycle.get("number")
                or str(item["id"]) not in cycle.get("members", [])
                or str(item["id"]) in cycle.get("seen", [])
                or row.get("publish_caption") != item["captions"].get(p)):
            return False
    return True
