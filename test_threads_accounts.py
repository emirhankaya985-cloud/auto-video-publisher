"""Offline multi-account Threads checks; no API requests are made."""
import os
import unittest
from unittest.mock import patch
from threads_accounts import (
    THREADS_ROUTE_PREFIXES,
    safe_threads_runtime_error_code,
    threads_account_config,
    threads_result_key,
    threads_route_enabled,
)


class ThreadsAccountsTests(unittest.TestCase):
    def test_routes_are_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(len(THREADS_ROUTE_PREFIXES), 6)
            for route in THREADS_ROUTE_PREFIXES:
                self.assertFalse(threads_route_enabled(route))

    def test_readonly_needs_identity_not_media_host(self):
        with patch.dict(os.environ, {
            "FILM_THREADS_ACCESS_TOKEN": "film-token",
            "FILM_THREADS_USERNAME": "@film_magrasi",
            "FILM_THREADS_USER_ID": "12345",
        }, clear=True):
            account = threads_account_config("film", require_enabled=False, require_media=False)
            self.assertEqual((account.username, account.expected_user_id), ("film_magrasi", "12345"))
            with self.assertRaisesRegex(RuntimeError, "FILM_THREADS_VIDEO_URL_TEMPLATE"):
                threads_account_config("film", require_enabled=False)

    def test_each_route_has_separate_credentials(self):
        for route, prefix in THREADS_ROUTE_PREFIXES.items():
            with self.subTest(route=route), patch.dict(os.environ, {
                f"ENABLE_{prefix}_THREADS": "true",
                f"{prefix}_THREADS_ACCESS_TOKEN": f"token-{route}",
                f"{prefix}_THREADS_USERNAME": route,
                f"{prefix}_THREADS_VIDEO_URL_TEMPLATE": "https://cdn.example/{file_id}",
            }, clear=True):
                self.assertTrue(threads_route_enabled(route))
                self.assertEqual(threads_account_config(route).token, f"token-{route}")

    def test_penguen_legacy_token_is_not_shared(self):
        with patch.dict(os.environ, {
            "THREADS_ACCESS_TOKEN": "penguen-only", "PENGUEN_THREADS_USERNAME": "penguen",
        }, clear=True):
            self.assertEqual(threads_account_config("penguen", require_enabled=False, require_media=False).token, "penguen-only")
            with self.assertRaisesRegex(RuntimeError, "GONLE_THREADS_ACCESS_TOKEN"):
                threads_account_config("gonle", require_enabled=False, require_media=False)

    def test_invalid_token_and_route_fail_closed(self):
        with self.assertRaises(ValueError):
            threads_account_config("invalid", require_enabled=False)
        with patch.dict(os.environ, {
            "TOONZONE_THREADS_ACCESS_TOKEN": "bad token",
            "TOONZONE_THREADS_USERNAME": "toonzone",
        }, clear=True):
            with self.assertRaisesRegex(RuntimeError, "biçimi"):
                threads_account_config("toonzone", require_enabled=False, require_media=False)

    def test_safe_runtime_error_codes_classify_only_allowlisted_messages(self):
        cases = {
            RuntimeError("Threads yapılandırması eksik: PENGUEN_THREADS_ACCESS_TOKEN, PENGUEN_THREADS_USERNAME"):
                "threads_config_missing_access_token_and_username",
            RuntimeError("Threads token biçimi hatalı."): "threads_token_format_invalid",
            RuntimeError("Threads token beklenen Beyinsiz Penguen hesabıyla eşleşmedi."):
                "threads_identity_mismatch",
            RuntimeError("Threads bağlantı denetimi için token ve Penguen kullanıcı adı gerekli."):
                "threads_credentials_missing",
        }
        for exc, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(safe_threads_runtime_error_code(exc), expected)
                self.assertNotIn(str(exc), safe_threads_runtime_error_code(exc))

        private = RuntimeError("PRIVATE_TOKEN_VALUE must never be logged")
        self.assertIsNone(safe_threads_runtime_error_code(private))
        self.assertIsNone(safe_threads_runtime_error_code(ValueError("anything")))

    def test_readonly_audit_reports_sanitized_runtime_classification(self):
        from check_threads_connection import safe_provider_failure
        result = safe_provider_failure(RuntimeError("Threads token biçimi hatalı."))
        self.assertEqual(result["reason"], "threads_token_format_invalid")
        self.assertNotIn("biçimi", str(result))

    def test_result_keys_are_unique(self):
        self.assertEqual(len({threads_result_key(route) for route in THREADS_ROUTE_PREFIXES}), 6)
        self.assertEqual(threads_result_key("penguen"), "threads")

    @patch("check_threads_connection.validate_threads_identity", return_value={"id": "123", "username": "film_magrasi"})
    def test_readonly_check_ensures_expected_id(self, validate):
        from check_threads_connection import main
        env = {"THREADS_CHECK_ROUTE": "film", "FILM_THREADS_ACCESS_TOKEN": "film-token",
               "FILM_THREADS_USERNAME": "film_magrasi", "FILM_THREADS_USER_ID": "123"}
        with patch.dict(os.environ, env, clear=True):
            main()
        validate.assert_called_once_with(token="film-token", expected_username="film_magrasi")
        with patch.dict(os.environ, {**env, "FILM_THREADS_USER_ID": "different"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "ID"):
                main()


    @patch("check_threads_connection.validate_threads_identity")
    def test_partial_authorization_writes_sanitized_six_account_artifact(self, validate):
        import json
        import tempfile
        from pathlib import Path
        from requests import HTTPError
        from unittest.mock import Mock
        from check_threads_connection import main
        env = {"THREADS_CHECK_ROUTE": "all"}
        for route, prefix in THREADS_ROUTE_PREFIXES.items():
            env[f"{prefix}_THREADS_ACCESS_TOKEN"] = f"SECRET_TOKEN_{route}"
            env[f"{prefix}_THREADS_USERNAME"] = route
            env[f"{prefix}_THREADS_USER_ID"] = f"identity-{route}"
        def checker(*, token, expected_username):
            if expected_username == "penguen":
                response = Mock(status_code=401)
                response.json.return_value = {
                    "error": {"code": 190, "message": "PRIVATE_TOKEN_BODY"}}
                raise HTTPError("PRIVATE_TOKEN_BODY", response=response)
            return {"id": f"identity-{expected_username}", "username": expected_username}
        validate.side_effect = checker
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, env, clear=True), \
             patch("check_threads_connection.Path",
                   side_effect=lambda *args: Path(folder, *args)):
            with self.assertRaisesRegex(RuntimeError, "penguen"):
                main()
            report = json.loads((Path(folder)/"threads-connection-readonly.json").read_text())
        self.assertEqual(report["status"], "partial_authorization")
        self.assertEqual(report["routes_checked"], 6)
        self.assertEqual(report["verified_routes"], 5)
        penguen = next(x for x in report["accounts"] if x["route"] == "penguen")
        self.assertEqual(penguen["http_status"], 401)
        self.assertEqual(penguen["graph_code"], 190)
        self.assertEqual(penguen["status"], "threads_token_reauthorization_required")
        self.assertEqual(report["provider_posts"], 0)
        self.assertNotIn("SECRET_TOKEN", json.dumps(report))
        self.assertNotIn("PRIVATE", json.dumps(report))
        self.assertTrue(all(x["identity_verified"] for x in report["accounts"]
                            if x["route"] != "penguen"))

    @patch("check_threads_connection.validate_threads_identity")
    def test_all_six_routes_in_single_run_without_publishing(self, validate):
        from check_threads_connection import main
        env = {"THREADS_CHECK_ROUTE": "all"}
        for route, prefix in THREADS_ROUTE_PREFIXES.items():
            env[f"{prefix}_THREADS_ACCESS_TOKEN"] = f"token-{route}"
            env[f"{prefix}_THREADS_USERNAME"] = route
            env[f"{prefix}_THREADS_USER_ID"] = f"id-{route}"
        validate.side_effect = lambda *, token, expected_username: {
            "id": f"id-{expected_username}", "username": expected_username,
        }
        with patch.dict(os.environ, env, clear=True):
            main()
        self.assertEqual(validate.call_count, 6)
        self.assertEqual(
            [call.kwargs["expected_username"] for call in validate.call_args_list],
            list(THREADS_ROUTE_PREFIXES),
        )

    def test_penguen_401_code190_is_reauthorization_not_media_or_wrong_route(self):
        from check_threads_connection import safe_provider_failure
        from requests import HTTPError
        from unittest.mock import Mock
        response = Mock(status_code=401)
        response.json.return_value = {
            "error": {"code": 190, "message": "TOKEN_AND_SECRET_PRIVATE",
                      "error_subcode": 463}}
        error = HTTPError("SECRET_TOKEN_PRIVATE", response=response)
        result = safe_provider_failure(error)
        self.assertEqual(result["http_status"], 401)
        self.assertEqual(result["graph_code"], 190)
        self.assertEqual(result["reason"], "threads_token_expired_or_invalid")
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(result["graph_subcode"], 463)
        response = Mock(status_code=503)
        response.json.return_value = {"error": {"code": 190}}
        self.assertEqual(safe_provider_failure(HTTPError(response=response))["reason"],
                         "connection_or_identity_unverified")

    def test_graph_subcode_is_bounded_and_provider_body_never_logged(self):
        from check_threads_connection import safe_provider_failure
        from requests import HTTPError
        from unittest.mock import Mock
        for value in (True, -1, 0, 100000, "463", None):
            response = Mock(status_code=401)
            response.json.return_value = {"error": {"code": 190, "error_subcode": value,
                                                    "message": "SECRET_PROVIDER_MESSAGE"}}
            proof = safe_provider_failure(HTTPError("SECRET_TOKEN", response=response))
            self.assertNotIn("graph_subcode", proof)
            self.assertEqual(proof["graph_code"], 190)
            self.assertNotIn("SECRET", str(proof))

    def test_official_graph_subcodes_are_sanitized_not_assumed_expired(self):
        from check_threads_connection import safe_provider_failure
        from requests import HTTPError
        from unittest.mock import Mock
        cases = {
            458: "threads_app_authorization_missing",
            459: "threads_user_checkpoint_required",
            460: "threads_password_changed_reauthorization_required",
            463: "threads_token_expired_or_invalid",
            467: "threads_token_invalid_or_revoked",
            None: "threads_token_reauthorization_required",
        }
        for subcode, reason in cases.items():
            with self.subTest(subcode=subcode):
                response = Mock(status_code=401)
                response.json.return_value = {"error": {
                    "code": 190, "error_subcode": subcode,
                    "message": "PRIVATE_SECRET_TOKEN"}}
                status = safe_provider_failure(HTTPError("PRIVATE_SECRET_TOKEN", response=response))
                self.assertEqual(status["reason"], reason)
                self.assertEqual(status["http_status"], 401)
                self.assertNotIn("PRIVATE_SECRET_TOKEN", str(status))
        response = Mock(status_code=403)
        response.json.return_value = {"error": {"code": 10, "message": "PRIVATE_SECRET"}}
        self.assertEqual(safe_provider_failure(HTTPError(response=response))["reason"],
                         "threads_scope_or_permission_denied")

    @patch("check_threads_connection.validate_threads_identity")
    def test_one_route_failure_always_archives_redacted_receipt(self, check):
        from check_threads_connection import main
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from requests import HTTPError
        from unittest.mock import Mock
        import json
        response = Mock(status_code=401)
        response.json.return_value = {"error": {
            "code": 190, "error_subcode": 467,
            "message": "PRIVATE_TOKEN_BODY"}}
        check.side_effect = HTTPError("PRIVATE_TOKEN_BODY", response=response)
        with TemporaryDirectory() as folder, patch.dict(os.environ, {
            "THREADS_CHECK_ROUTE": "penguen",
            "PENGUEN_THREADS_ACCESS_TOKEN": "PRIVATE_TOKEN_VALUE",
            "PENGUEN_THREADS_USERNAME": "beyinsiz.penguen",
        }, clear=True), patch("check_threads_connection.Path",
                              side_effect=lambda *args: Path(folder, *args)):
            with self.assertRaisesRegex(RuntimeError, "penguen"):
                main()
            data = json.loads((Path(folder) / "threads-connection-readonly.json").read_text())
        self.assertEqual(data["routes_checked"], 1)
        self.assertEqual(data["verified_routes"], 0)
        self.assertEqual(data["accounts"][0]["status"], "threads_token_invalid_or_revoked")
        self.assertNotIn("PRIVATE_TOKEN", str(data))
        check.assert_called_once()

    @patch("check_threads_connection.validate_threads_identity")
    def test_all_route_audit_reports_failed_identity_and_checks_others(self, validate):
        from check_threads_connection import main
        env = {"THREADS_CHECK_ROUTE": "all"}
        for route, prefix in THREADS_ROUTE_PREFIXES.items():
            env[f"{prefix}_THREADS_ACCESS_TOKEN"] = f"token-{route}"
            env[f"{prefix}_THREADS_USERNAME"] = route
            env[f"{prefix}_THREADS_USER_ID"] = f"id-{route}"
        def identity(*, token, expected_username):
            user_id = "wrong-account" if expected_username == "gonle" else f"id-{expected_username}"
            return {"id": user_id, "username": expected_username}
        validate.side_effect = identity
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "gonle"):
                main()
        self.assertEqual(validate.call_count, 6)


if __name__ == "__main__":
    unittest.main()
