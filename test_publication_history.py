import json
import tempfile
import unittest
from pathlib import Path
from publication_history import collect, historical_rows


class PublicationHistoryTests(unittest.TestCase):
    def test_current_run_and_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({"entries": {
                "old": {"run_id": "5", "status": "done"},
                "new": {"run_id": "6", "route": "film", "platform": "instagram",
                        "file": "=unsafe.mp4", "post_id": "100", "status": "done"},
                "held": {"run_id": "6", "status": "uncertain"}}}))
            (root / "operations-report.json").write_text(json.dumps({"verification": [
                {"key": "new", "status": "verified"}]}))
            rows = collect(root, "publisher", "6", "1", "film")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0][1][8], "verified")
            self.assertEqual(rows[1][1][8], "not_verified")
            self.assertEqual(rows, collect(root, "publisher", "6", "1", "film"))
            self.assertNotEqual(rows[0][0], collect(root, "publisher", "6", "2", "film")[0][0])

    def test_archive_is_not_live_verification(self):
        state = {"entries": {"one": {"route": "film", "platform": "instagram",
                 "status": "done", "post_id": "123", "run_id": "7"}}}
        rows = historical_rows(state, {})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1][8], "archived_only")
        self.assertEqual(rows, historical_rows(state, {}))

    def test_threads_current_reservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "alert-history.json").write_text(json.dumps({"records": {
                "x": {"intent_run_id": "6", "status": "attempted", "failure": "timeout"},
                "y": {"intent_run_id": "5", "status": "verified"}}}))
            rows = collect(root, "threads", "6", "1", "threads")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1][9], "timeout")


if __name__ == "__main__":
    unittest.main()
