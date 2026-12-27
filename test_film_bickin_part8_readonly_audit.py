import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from film_bickin_part8_readonly_audit import (
    FILM_FB1_ID,
    FILM_FB2_ID,
    FILM_SOURCES,
    FilmAuditError,
    _meta_get,
    _meta_list,
    _safe_permalink,
    audit_bickin_part8,
)


def _auth():
    return {"pages": [
        {"page_id": FILM_FB1_ID, "page_name": "Film Mağarası",
         "page_token": "test-only", "instagram_id": "17840000000000000"},
        {"page_id": FILM_FB2_ID, "page_name": "Filmmagrasi",
         "page_token": "test-only-2"},
    ]}


def _provider(histories, *, wrong_page=None):
    calls = []

    def get(path, token, **params):
        calls.append(("get", path))
        if path == wrong_page:
            return {"id": "wrong-page"}
        if path == FILM_FB1_ID:
            return {"id": path,
                    "instagram_business_account": {"id": "17840000000000000"}}
        return {"id": path}

    def list_get(path, token, fields):
        calls.append(("list", path))
        return histories.get(path, [])

    return get, list_get, calls


class FilmBickinPart8AuditTests(unittest.TestCase):
    def test_manifest_and_meta_results_are_scoped_and_read_only(self):
        histories = {
            f"{FILM_FB1_ID}/videos": [{
                "id": "fb1-post", "description": "Bickin Part 8",
                "permalink_url": "https://www.facebook.com/reel/1?tracking=private",
                "from": {"id": FILM_FB1_ID},
            }],
            f"{FILM_FB2_ID}/videos": [{
                "id": "fb2-post", "description": "Bickin Part 8",
                "permalink_url": "https://www.facebook.com/reel/2",
                "from": {"id": FILM_FB2_ID},
            }],
            "17840000000000000/media": [{
                "id": "ig-post", "caption": "Bickin Part 8",
                "permalink": "https://www.instagram.com/reel/3/",
            }],
        }
        get, list_get, calls = _provider(histories)
        report = audit_bickin_part8(meta_auth=_auth(), graph_get_fn=get,
                                    graph_list_fn=list_get)

        self.assertEqual(report["source_identity"], "configured_manifest")
        self.assertEqual(report["source_metadata_check"], "unavailable_not_queried")
        self.assertEqual(report["source_manifest"], [
            {"source": key, "drive_file_id": value[0], "filename": value[1],
             "route": value[2]}
            for key, value in FILM_SOURCES.items()
        ])
        self.assertEqual({(row["source"], row["platform"])
                          for row in report["platform_results"]}, {
            ("canonical_part8", "facebook_1"),
            ("canonical_part8", "instagram"),
            ("duplicate_alias", "facebook_2"),
        })
        self.assertEqual(len([call for call in calls if call[0] == "list"]), 3)
        self.assertTrue(all(call[0] in {"get", "list"} for call in calls))
        self.assertFalse(report["publishing_performed"])
        self.assertFalse(report["provider_writes_performed"])
        self.assertFalse(report["drive_writes_performed"])
        self.assertFalse(report["claim_or_queue_changes_performed"])
        by_key = {(row["source"], row["platform"]): row
                  for row in report["platform_results"]}
        for row in by_key.values():
            self.assertEqual(row["status"], "caption_candidate_review_required")
            self.assertEqual(len(row["matches"]), 1)
        self.assertEqual(by_key[("canonical_part8", "facebook_1")]
                         ["matches"][0]["permalink"],
                         "https://www.facebook.com/reel/1")

    def test_caption_matches_remain_candidates_and_alias_cannot_match_fb1_or_ig(self):
        histories = {
            f"{FILM_FB1_ID}/videos": [{
                "id": "fb1-post", "description": "Bickin Part 8",
                "from": {"id": FILM_FB1_ID},
            }],
            f"{FILM_FB2_ID}/videos": [{
                "id": "fb2-post", "description": "Bickin Part 8",
                "from": {"id": FILM_FB2_ID},
            }],
            "17840000000000000/media": [],
        }
        get, list_get, _ = _provider(histories)
        report = audit_bickin_part8(meta_auth=_auth(), graph_get_fn=get,
                                    graph_list_fn=list_get)
        alias = [row for row in report["platform_results"]
                 if row["source"] == "duplicate_alias"]
        self.assertEqual([row["platform"] for row in alias], ["facebook_2"])
        self.assertEqual(alias[0]["status"], "caption_candidate_review_required")
        self.assertEqual(alias[0]["matches"][0]["post_id"], "fb2-post")

    def test_wrong_page_identity_stops_before_history_reads(self):
        get, list_get, calls = _provider({}, wrong_page=FILM_FB2_ID)
        with self.assertRaises(FilmAuditError) as caught:
            audit_bickin_part8(meta_auth=_auth(), graph_get_fn=get,
                               graph_list_fn=list_get)
        self.assertEqual(caught.exception.code, "film_facebook_identity_mismatch")
        self.assertFalse(any(call[0] == "list" for call in calls))

    def test_permalink_filter_keeps_only_canonical_platform_urls(self):
        self.assertEqual(_safe_permalink(
            "https://www.instagram.com/p/abc/?token=x", "instagram"),
            "https://www.instagram.com/p/abc/")
        self.assertIsNone(_safe_permalink("https://attacker.example/post", "facebook_1"))
        self.assertIsNone(_safe_permalink("http://www.facebook.com/post", "facebook_1"))

    def test_meta_request_is_get_only_and_never_exposes_error_body(self):
        class Response:
            status_code = 200

            @staticmethod
            def json():
                return {"id": "page"}

        with patch("film_bickin_part8_readonly_audit.requests.get",
                   return_value=Response()) as http_get:
            self.assertEqual(_meta_get("page-id", "test-token", fields="id"),
                             {"id": "page"})
        self.assertEqual(http_get.call_args.args[0],
                         "https://graph.facebook.com/v22.0/page-id")
        self.assertEqual(http_get.call_args.kwargs["headers"],
                         {"Authorization": "Bearer test-token"})
        self.assertFalse(http_get.call_args.kwargs["allow_redirects"])

        class Rejected:
            status_code = 400

            @staticmethod
            def json():
                return {"error": {"message": "private response body"}}

        with patch("film_bickin_part8_readonly_audit.requests.get",
                   return_value=Rejected()):
            with self.assertRaises(FilmAuditError) as caught:
                _meta_get("page-id", "test-token", fields="id")
        self.assertEqual(caught.exception.code, "meta_history_get_failed")
        self.assertNotIn("private response body", str(caught.exception))

    def test_pagination_uses_graph_cursor_not_returned_next_url(self):
        page = 0

        def fake_get(path, token, **params):
            nonlocal page
            page += 1
            self.assertEqual(path, f"{FILM_FB1_ID}/videos")
            self.assertEqual(params["limit"], 100)
            if page == 1:
                self.assertNotIn("after", params)
                return {"data": [{"id": "one"}],
                        "paging": {"next": "https://attacker.example/", "cursors": {"after": "cursor-2"}}}
            self.assertEqual(params["after"], "cursor-2")
            return {"data": [{"id": "two"}]}

        with patch("film_bickin_part8_readonly_audit._meta_get",
                   side_effect=fake_get):
            result = _meta_list(f"{FILM_FB1_ID}/videos", "test-token", "id")
        self.assertEqual([row["id"] for row in result], ["one", "two"])

    def test_implementation_and_workflow_are_get_only_and_main_gated(self):
        source = Path("film_bickin_part8_readonly_audit.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = [node.func.id if isinstance(node.func, ast.Name) else
                 node.func.attr if isinstance(node.func, ast.Attribute) else ""
                 for node in ast.walk(tree) if isinstance(node, ast.Call)]
        self.assertFalse({"post", "put", "delete", "patch", "media_publish", "dispatch"}
                         & set(calls))
        self.assertNotIn("DRIVE_TOKEN_JSON", source)
        self.assertNotIn("google_client", source)
        self.assertNotIn("googleapiclient", source)
        self.assertNotIn("connection_audit", source)
        self.assertFalse(Path(".github/workflows/film_bickin_part8_readonly_audit.yml").exists())
        workflow = Path(".github/workflows-archive/film_bickin_part8_readonly_audit.yml").read_text(
            encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("META_ACCESS_TOKEN:", workflow)
        self.assertNotIn("DRIVE_TOKEN_JSON", workflow)
        self.assertNotIn("media_publish", workflow)


if __name__ == "__main__":
    unittest.main()
