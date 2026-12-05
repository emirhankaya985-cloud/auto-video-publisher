import unittest
import ast
from pathlib import Path
from unittest.mock import patch

from film_bickin_part8_readonly_audit import (
    FILM_FB1_ID,
    FILM_FB2_ID,
    FILM_SOURCES,
    FilmAuditError,
    _DriveGetOnlyClient,
    _drive_get_client,
    audit_bickin_part8,
)
from new_meta_routes import ROUTES


class _Response:
    def __init__(self, row):
        self._row = row

    def execute(self):
        return dict(self._row)


class _Files:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def get(self, *, fileId, fields):
        self.calls.append(("get", fileId, fields))
        return _Response(self.rows[fileId])

    def list(self, **kwargs):
        raise AssertionError("Part 8 audit must not list or mutate the Drive folder")


class _Drive:
    def __init__(self, rows):
        self._files = _Files(rows)

    def files(self):
        return self._files


def _valid_files():
    folder = ROUTES["film"].folder_id
    return {
        file_id: {
            "id": file_id,
            "name": name,
            "parents": [folder],
            "trashed": False,
            "mimeType": "video/mp4",
            "md5Checksum": f"md5-{label}",
            "appProperties": {},
        }
        for label, (file_id, name, _route) in FILM_SOURCES.items()
    }


def _auth():
    return {"pages": [
        {"page_id": FILM_FB1_ID, "page_name": "Film Mağarası", "page_token": "test-only", "instagram_id": "17840000000000000"},
        {"page_id": FILM_FB2_ID, "page_name": "Filmmagrasi", "page_token": "test-only-2"},
    ]}


class FilmBickinPart8AuditTests(unittest.TestCase):
    def test_reads_only_exact_bickin_file_metadata_and_provider_histories(self):
        calls = []
        histories = {
            f"{FILM_FB1_ID}/videos": [{"id": "fb1-post", "description": "Bickin Part 8", "permalink_url": "https://www.facebook.com/1" + "?access_token=do-not-keep", "from": {"id": FILM_FB1_ID}}],
            f"{FILM_FB2_ID}/videos": [],
            "17840000000000000/media": [{"id": "ig-post", "caption": "Bickin Part 8", "permalink": "https://www.instagram.com/p/1/"}],
        }

        def fake_get(path, token, fields):
            calls.append(("get", path, fields))
            if path == FILM_FB1_ID:
                return {"id": path, "instagram_business_account": {"id": "17840000000000000"}}
            return {"id": path}

        def fake_list(path, token, fields):
            calls.append(("list", path, fields))
            return histories[path]

        drive = _Drive(_valid_files())
        result = audit_bickin_part8(meta_auth=_auth(), drive=drive,
                                    graph_get_fn=fake_get, graph_list_fn=fake_list)
        self.assertEqual(len(drive._files.calls), 2)
        self.assertTrue(all(call[0] == "get" for call in drive._files.calls))
        self.assertTrue(all(call[0] in {"get", "list"} for call in calls))
        self.assertFalse(result["publishing_performed"])
        self.assertFalse(result["provider_writes_performed"])
        self.assertFalse(result["drive_writes_performed"])
        self.assertFalse(result["claim_or_queue_changes_performed"])
        fb_match = next(row for row in result["platform_results"]
                        if row["source"] == "canonical_part8" and row["platform"] == "facebook_1")
        self.assertEqual(fb_match["status"], "caption_candidate_review_required")
        self.assertEqual(fb_match["matches"][0]["post_id"], "fb1-post")
        self.assertEqual(fb_match["matches"][0]["permalink"], "https://www.facebook.com/1")

    def test_duplicate_source_alias_does_not_turn_caption_candidate_into_proof(self):
        def fake_get(path, token, fields):
            if path == FILM_FB1_ID:
                return {"id": path, "instagram_business_account": {"id": "17840000000000000"}}
            return {"id": path}

        def fake_list(path, token, fields):
            if path.endswith("/videos"):
                return [{"id": "same-caption", "description": "Bickin Part 8", "permalink_url": "https://www.facebook.com/2", "from": {"id": path.split("/")[0]}}]
            return [{"id": "same-caption-ig", "caption": "Bickin Part 8", "permalink": "https://www.instagram.com/p/2/"}]

        report = audit_bickin_part8(meta_auth=_auth(), drive=_Drive(_valid_files()),
                                    graph_get_fn=fake_get, graph_list_fn=fake_list)
        statuses = [row["status"] for row in report["platform_results"]]
        self.assertNotIn("published", statuses)
        self.assertTrue(all(status in {"caption_candidate_review_required", "no_caption_match"}
                            for status in statuses))
        alias_platforms = {row["platform"] for row in report["platform_results"]
                           if row["source"] == "duplicate_alias"}
        self.assertEqual(alias_platforms, {"facebook_2"})
        canonical_platforms = {row["platform"] for row in report["platform_results"]
                               if row["source"] == "canonical_part8"}
        self.assertEqual(canonical_platforms, {"facebook_1", "instagram"})

    def test_rejects_wrong_name_parent_or_deleted_file_before_provider_reads(self):
        for mutation in (
            lambda row: row.update(name="wrong.mp4"),
            lambda row: row.update(parents=["wrong-folder"]),
            lambda row: row.update(trashed=True),
        ):
            files = _valid_files()
            mutation(files[next(iter(files))])
            provider_calls = []
            with self.assertRaises(FilmAuditError) as caught:
                audit_bickin_part8(
                    meta_auth=_auth(), drive=_Drive(files),
                    graph_get_fn=lambda *a, **k: provider_calls.append("get") or {},
                    graph_list_fn=lambda *a, **k: provider_calls.append("list") or [],
                )
            self.assertEqual(caught.exception.code, "bickin_part8_file_identity_mismatch")
            self.assertEqual(provider_calls, [])

    def test_rejects_page_identity_mismatch_before_history_reads(self):
        provider_lists = []

        def wrong_identity(path, token, fields):
            if path == FILM_FB1_ID:
                return {"id": path, "instagram_business_account": {"id": "17840000000000000"}}
            return {"id": "wrong-page"}

        with self.assertRaises(FilmAuditError) as caught:
            audit_bickin_part8(
                meta_auth=_auth(), drive=_Drive(_valid_files()), graph_get_fn=wrong_identity,
                graph_list_fn=lambda *a, **k: provider_lists.append("list") or [],
            )
        self.assertEqual(caught.exception.code, "film_facebook_identity_mismatch")
        self.assertEqual(provider_lists, [])

    def test_saved_id_is_not_claimed_verified_if_it_is_absent_from_history(self):
        files = _valid_files()
        canonical_id = FILM_SOURCES["canonical_part8"][0]
        files[canonical_id]["appProperties"] = {"result_ig": "saved-post-id"}

        def fake_get(path, token, fields):
            if path == FILM_FB1_ID:
                return {"id": path, "instagram_business_account": {"id": "17840000000000000"}}
            return {"id": path}

        report = audit_bickin_part8(
            meta_auth=_auth(), drive=_Drive(files), graph_get_fn=fake_get,
            graph_list_fn=lambda path, token, fields: [],
        )
        ig = next(row for row in report["platform_results"]
                  if row["source"] == "canonical_part8" and row["platform"] == "instagram")
        self.assertEqual(ig["status"], "saved_id_not_in_accessible_history")

    def test_duplicate_alias_saved_fb2_id_is_checked_only_on_fb2(self):
        files = _valid_files()
        alias_id = FILM_SOURCES["duplicate_alias"][0]
        files[alias_id]["appProperties"] = {"result_fb_film_2": "saved-fb2-id"}

        def fake_get(path, token, fields):
            if path == FILM_FB1_ID:
                return {"id": path, "instagram_business_account": {"id": "17840000000000000"}}
            return {"id": path}

        def fake_list(path, token, fields):
            if path == f"{FILM_FB2_ID}/videos":
                return [{"id": "saved-fb2-id", "description": "Bickin Part 8",
                         "permalink_url": "https://www.facebook.com/watch/123",
                         "from": {"id": FILM_FB2_ID}}]
            return []

        report = audit_bickin_part8(
            meta_auth=_auth(), drive=_Drive(files), graph_get_fn=fake_get,
            graph_list_fn=fake_list,
        )
        alias_rows = [row for row in report["platform_results"]
                      if row["source"] == "duplicate_alias"]
        self.assertEqual(len(alias_rows), 1)
        self.assertEqual(alias_rows[0]["platform"], "facebook_2")
        self.assertEqual(alias_rows[0]["status"], "saved_id_match")
        self.assertEqual(alias_rows[0]["matches"][0]["post_id"], "saved-fb2-id")

    def test_source_has_no_publish_or_claim_mutation_calls(self):
        source = Path("film_bickin_part8_readonly_audit.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                calls.append(func.id if isinstance(func, ast.Name) else
                             func.attr if isinstance(func, ast.Attribute) else "")
        self.assertFalse({"post", "put", "delete", "patch", "media_publish", "dispatch"}
                         & set(calls))
        imported_modules = {
            alias.name.split(".")[0]
            for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertFalse(imported_modules & {"httpx", "urllib3"})
        imported_from = {node.module for node in ast.walk(tree)
                         if isinstance(node, ast.ImportFrom)}
        self.assertEqual(imported_from, {"__future__", "pathlib", "typing", "urllib.parse",
                                         "google.oauth2.credentials", "connection_audit",
                                         "meta_auth_loader", "new_meta_routes"})
        direct_http_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                             and isinstance(node.func, ast.Attribute)
                             and isinstance(node.func.value, ast.Name)
                             and node.func.value.id == "requests"]
        self.assertEqual([node.func.attr for node in direct_http_calls], ["get"])

    def test_expired_drive_credential_fails_without_refreshing_or_requesting(self):
        class Expired:
            valid = False

        with patch.dict("os.environ", {"DRIVE_TOKEN_JSON": "{}"}), \
             patch("film_bickin_part8_readonly_audit.Credentials.from_authorized_user_info",
                   return_value=Expired()), \
             patch("film_bickin_part8_readonly_audit.requests.get") as http_get:
            with self.assertRaises(FilmAuditError) as caught:
                _drive_get_client()
        self.assertEqual(caught.exception.code, "drive_access_token_expired_or_missing")
        http_get.assert_not_called()

    def test_missing_drive_credential_fails_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(FilmAuditError) as caught:
                _drive_get_client()
        self.assertEqual(caught.exception.code, "drive_credential_missing")

    def test_drive_client_exposes_only_a_metadata_get(self):
        class Response:
            status_code = 200

            @staticmethod
            def json():
                return {"id": "exact-id", "name": "Bickin_Part_8.mp4"}

        with patch("film_bickin_part8_readonly_audit.requests.get",
                   return_value=Response()) as http_get:
            result = _DriveGetOnlyClient("test-only").files().get(
                fileId="exact-id", fields="id,name").execute()
        self.assertEqual(result["id"], "exact-id")
        self.assertEqual(http_get.call_args.args[0],
                         "https://www.googleapis.com/drive/v3/files/exact-id")
        self.assertFalse(http_get.call_args.kwargs["allow_redirects"])


if __name__ == "__main__":
    unittest.main()
