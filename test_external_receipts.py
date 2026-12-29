"""Exercise both receipt gates offline, without reading artifacts or writing issues."""
import json
import os
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import neon_publication_sync as sync


class ExternalReceipts(unittest.TestCase):
    def setUp(self):
        self.run = dict(id=42, name="AVP external_slot:penguen:1798537020",
                        path=".github/workflows/public_link_schedule.yml",
                        head_branch="main", event="workflow_dispatch", status="completed",
                        head_repository={"full_name": sync.REPOSITORY}, head_sha="a"*40)
        source = Path(".github/workflows/publisher_evidence_receipt.yml").read_text()
        self.gate = textwrap.dedent(source.split("python - <<'PY'\n", 1)[1].split("          api_url =", 1)[0])

    def receipt(self, **overrides):
        run = {**self.run, **overrides}
        env = {"RUN_" + k.upper(): run[k] for k in ("name", "event", "path")}
        context = {}
        with patch.dict(os.environ, env, clear=True):
            exec(self.gate, context)
        return context["names"][context["name"]]

    def importer(self, **overrides):
        run = {**self.run, **overrides}
        with patch.object(sync, "_request", return_value=json.dumps(run)):
            return sync.trusted_run("42", "dummy", repository=sync.REPOSITORY)

    def test_known_names(self):
        names = [sync.WORKFLOW_NAME] + [
            f"AVP external_slot:{route}:1798537020"
            for route in ("daily_laugh", "penguen", "gonle", "tarladaki")]
        for name in names:
            self.assertEqual(self.receipt(name=name), "publisher")
            self.assertEqual(self.importer(name=name)["name"], name)

    def test_invalid_dispatch(self):
        for change in (dict(event="push"), dict(path="other.yml"),
                       dict(name="AVP external_slot:film:1798537020"),
                       dict(name="AVP external_slot:penguen:1"),
                       dict(name=self.run["name"] + " extra")):
            with self.assertRaises(SystemExit):
                self.receipt(**change)
            with self.assertRaises(ValueError):
                self.importer(**change)

    def test_untrusted_source(self):
        for change in (dict(head_branch="test"), dict(head_repository={"full_name": "fork"}),
                       dict(status="queued"), dict(id=43), dict(head_sha="")):
            with self.assertRaises(ValueError):
                self.importer(**change)
