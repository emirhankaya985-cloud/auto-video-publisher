"""Owner-authorized complete catalog rounds; confirmed receipts only."""
import copy
import re

ROUTES = {"tarladaki", "penguen", "gonle", "daily_laugh", "film"}


UNORDERED = ROUTES - {"film"}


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
        if not rows or not all(valid_visual(row.get("visual_fingerprint")) for row in rows):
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
    if route in UNORDERED:
        return strong_receipt(row, route, platform) and row["source_id"] == str(item["id"])
    # A persisted real upload/migration receipt remains valid even if the
    # low-view cleanup removed its remote post or history has rolled off.
    if row.get("publication_run_id") or row.get("proof") == "verified-afk-log":
        return True
    receipt = live.get(pid)
    if not receipt or row.get("reconciliation_proof") == "unique_platform_history_caption":
        return False
    try:
        remote_caption = receipt.get("description") or receipt.get("caption") or ""
        return (remote_day(receipt) == row["day"]
                and caption_key(remote_caption) == row.get("caption_hash"))
    except (ValueError, TypeError, RuntimeError, KeyError):
        return False


def reserve_replay(state, route, page, videos, platforms, counts, due, histories,
                   day, run_id, caption_key, remote_day, caption_loader=None):
    if route not in ROUTES or not run_id or not videos:
        return None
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
        # Each destination must have completed the entire original catalog.
        # A damaged/unknown source is not a completed video.
        if not all(_confirmed(rows[str(item["id"])], route, p, item, live,
                              caption_key, remote_day) for item in videos):
            continue
        cycle_key = f"{route}:{p}"
        cycle = cycles.get(cycle_key)
        if cycle is None:
            cycle = {"number": 2, "members": ids, "seen": []}
        else:
            cycle = copy.deepcopy(cycle)
            if (type(cycle.get("number")) is not int or cycle["number"] < 2
                    or not isinstance(cycle.get("members"), list)
                    or not isinstance(cycle.get("seen"), list)):
                continue
        number = cycle["number"]
        prior_members = set(cycle["members"])
        seen = set(cycle["seen"]) & set(ids)
        # New items published normally join the current round, not a separate
        # catch-up round. Only confirmed replay rows advance existing members.
        seen.update(i for i in ids if i not in prior_members
                    or rows[i].get("archive_replay_cycle") == number)
        if seen == set(ids):
            number += 1
            seen.clear()
        cycles[cycle_key] = {"number": number, "members": ids,
                             "seen": [i for i in ids if i in seen]}
        item = next(item for item in videos if str(item["id"]) not in seen)
        row = rows[str(item["id"])]
        if row["day"] >= day:
            continue
        if route in UNORDERED and not replay_identity_safe(
                state, route, p, str(item["id"]), row["source_sha256"], day, number):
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
        if item["route"] in UNORDERED:
            if (not strong_receipt(prior, item["route"], p)
                    or prior["source_id"] != str(item["id"])
                    or row.get("source_id") != str(item["id"])
                    or row.get("source_sha256") != prior["source_sha256"]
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
