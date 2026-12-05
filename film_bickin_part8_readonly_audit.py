"""GET-only reconciliation evidence for two held Bickin Part 8 Drive files.

This module intentionally has no provider write client or queue/claim access.
Caption matches are candidates for review, never automatic publication proofs.
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import requests
from meta_auth_loader import load_meta_auth
from new_meta_routes import verified_pages

FILM_FB1_ID = "1239298989276639"
FILM_FB2_ID = "854990964375370"
FILM_SOURCES = {
    "canonical_part8": ("1eRB2kU1E5KfECZfuFgN7Orzk-sJ8k-AJ", "Bickin_Part_8.mp4", "film"),
    "duplicate_alias": ("1sbIQSCuZmssaUq3qJyeRYOCe4SYOjmPw", "Bickin_Part_8 (1).mp4", "film_second"),
}


class FilmAuditError(RuntimeError):
    """A sanitized fail-closed audit error identified by a stable code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _meta_get(path: str, token: str, **params: Any) -> dict[str, Any]:
    """Call only the fixed Meta Graph GET endpoint; never log request data."""
    try:
        response = requests.get(
            f"https://graph.facebook.com/v22.0/{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=30,
            allow_redirects=False,
        )
        if response.status_code != 200:
            raise FilmAuditError("meta_history_get_failed")
        body = response.json()
    except FilmAuditError:
        raise
    except Exception:
        raise FilmAuditError("meta_history_get_failed") from None
    if not isinstance(body, dict) or body.get("error"):
        raise FilmAuditError("meta_history_get_failed")
    return body


def _meta_list(path: str, token: str, fields: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    after = None
    for _ in range(30):
        params: dict[str, Any] = {"fields": fields, "limit": 100}
        if after:
            params["after"] = after
        body = _meta_get(path, token, **params)
        data = body.get("data")
        if not isinstance(data, list):
            raise FilmAuditError("meta_history_shape_invalid")
        rows.extend(row for row in data if isinstance(row, dict))
        paging = body.get("paging") or {}
        if not paging.get("next"):
            return rows
        after = (paging.get("cursors") or {}).get("after")
        if not after:
            raise FilmAuditError("meta_history_pagination_incomplete")
    raise FilmAuditError("meta_history_page_limit_reached")


def _title_tokens(filename: str) -> set[str]:
    stem = Path(filename).stem
    stem = re.sub(r"\s+\(\d+\)$", "", stem)
    normalized = unicodedata.normalize("NFKC", stem).casefold()
    return set(re.sub(r"[_\W]+", " ", normalized).split())


def _safe_permalink(value: Any, platform: str) -> str | None:
    """Keep only canonical public post links; strip query and fragment values."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    allowed_hosts = {"facebook.com", "www.facebook.com"} if platform.startswith("facebook") else {
        "instagram.com", "www.instagram.com"
    }
    if parsed.scheme != "https" or (parsed.hostname or "").casefold() not in allowed_hosts:
        return None
    return urlunsplit(("https", (parsed.hostname or "").casefold(), parsed.path, "", ""))


def _candidate_posts(rows: list[dict[str, Any]], *, text_field: str,
                     required_author: str | None = None) -> list[dict[str, str | None]]:
    candidates: list[dict[str, str | None]] = []
    for row in rows:
        if required_author is not None:
            author_id = str(((row.get("from") or {}).get("id")) or "")
            if author_id != required_author:
                continue
        text = unicodedata.normalize("NFKC", str(row.get(text_field) or "")).casefold()
        text = " " + re.sub(r"[^\w]+", " ", text) + " "
        tokens = _title_tokens("Bickin_Part_8.mp4")
        if tokens and all(re.search(rf"\b{re.escape(token)}\b", text) for token in tokens):
            post_id = str(row.get("id") or "")
            if post_id:
                candidates.append({
                    "post_id": post_id,
                    "permalink": _safe_permalink(
                        row.get("permalink_url") or row.get("permalink"),
                        "facebook" if text_field == "description" else "instagram"),
                })
    # A provider may return the same item through an overlapping page boundary.
    unique = {item["post_id"]: item for item in candidates}
    return [unique[key] for key in sorted(unique)]


def _platform_result(*, source: str, platform: str,
                     rows: list[dict[str, Any]], text_field: str,
                     required_author: str | None = None) -> dict[str, Any]:
    matches = _candidate_posts(rows, text_field=text_field,
                               required_author=required_author)
    return {
        "source": source,
        "platform": platform,
        "status": "caption_candidate_review_required" if matches else "no_caption_match",
        "matches": matches,
    }


def _source_manifest() -> list[dict[str, str]]:
    return [
        {"source": key, "drive_file_id": value[0], "filename": value[1],
         "route": value[2]}
        for key, value in FILM_SOURCES.items()
    ]


def audit_bickin_part8(*, meta_auth: dict[str, Any] | None = None,
                       graph_get_fn: Callable[..., dict[str, Any]] | None = None,
                       graph_list_fn: Callable[..., list[dict[str, Any]]] | None = None
                       ) -> dict[str, Any]:
    """Read only Meta FB/IG history; source identity comes from this manifest."""
    auth = meta_auth if meta_auth is not None else load_meta_auth()
    get = graph_get_fn or _meta_get
    list_get = graph_list_fn or _meta_list

    pages_by_id = {str(row.get("page_id")): row for row in verified_pages(auth).values()}
    fb1, fb2 = pages_by_id.get(FILM_FB1_ID), pages_by_id.get(FILM_FB2_ID)
    if not fb1 or not fb2 or not fb1.get("page_token") or not fb2.get("page_token"):
        raise FilmAuditError("film_page_identity_or_token_missing")
    for page_id, page in ((FILM_FB1_ID, fb1), (FILM_FB2_ID, fb2)):
        identity = get(page_id, page["page_token"], fields="id")
        if str(identity.get("id") or "") != page_id:
            raise FilmAuditError("film_facebook_identity_mismatch")
    ig_identity = get(
        FILM_FB1_ID, fb1["page_token"],
        fields="id,instagram_business_account{id}",
    )
    instagram_id = str((ig_identity.get("instagram_business_account") or {}).get("id") or "")
    if str(ig_identity.get("id") or "") != FILM_FB1_ID or not instagram_id:
        raise FilmAuditError("film_instagram_identity_missing_or_mismatched")

    try:
        fb1_rows = list_get(f"{FILM_FB1_ID}/videos", fb1["page_token"],
                            "id,description,permalink_url,created_time,from")
        fb2_rows = list_get(f"{FILM_FB2_ID}/videos", fb2["page_token"],
                            "id,description,permalink_url,created_time,from")
        ig_rows = list_get(f"{instagram_id}/media", fb1["page_token"],
                           "id,caption,permalink,timestamp")
    except Exception:
        raise FilmAuditError("provider_history_get_failed") from None

    platform_rows = (
        ("facebook_1", fb1_rows, "description", FILM_FB1_ID),
        ("facebook_2", fb2_rows, "description", FILM_FB2_ID),
        ("instagram", ig_rows, "caption", None),
    )
    results = []
    for source, (_file_id, _expected_name, route) in FILM_SOURCES.items():
        # The historical alias was a Facebook-2-only FilmMagarasi route. Do
        # not attribute canonical Film Mağarası FB1/Instagram items to it.
        expected_platforms = ("facebook_2",) if route == "film_second" else (
            "facebook_1", "instagram")
        for platform, rows, text_field, author in platform_rows:
            if platform not in expected_platforms:
                continue
            results.append(_platform_result(
                source=source, platform=platform,
                rows=rows, text_field=text_field, required_author=author,
            ))

    return {
        "status": "read_only_complete",
        "part": 8,
        "source_identity": "configured_manifest",
        "source_metadata_check": "unavailable_not_queried",
        "saved_post_ids_used": False,
        "source_manifest": _source_manifest(),
        "platform_results": results,
        "publishing_performed": False,
        "provider_writes_performed": False,
        "drive_writes_performed": False,
        "claim_or_queue_changes_performed": False,
    }


def main() -> int:
    output = Path("film-bickin-part8-readonly/result.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        report = audit_bickin_part8()
        status = 0
    except FilmAuditError as exc:
        report = {
            "status": "audit_failed",
            "reason": exc.code,
            "source_identity": "configured_manifest",
            "source_metadata_check": "unavailable_not_queried",
            "saved_post_ids_used": False,
            "source_manifest": _source_manifest(),
            "publishing_performed": False,
            "provider_writes_performed": False,
            "drive_writes_performed": False,
            "claim_or_queue_changes_performed": False,
        }
        status = 1
    except Exception as exc:
        report = {
            "status": "audit_failed",
            "reason": type(exc).__name__,
            "source_identity": "configured_manifest",
            "source_metadata_check": "unavailable_not_queried",
            "saved_post_ids_used": False,
            "source_manifest": _source_manifest(),
            "publishing_performed": False,
            "provider_writes_performed": False,
            "drive_writes_performed": False,
            "claim_or_queue_changes_performed": False,
        }
        status = 1
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
