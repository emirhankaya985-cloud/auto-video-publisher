import os
import unittest
from datetime import timedelta
from unittest.mock import patch
from publisher_one_shot_gate import (
    determine_mode, tarladaki_ig_authorized, TARLADAKI_IG_SUBJECT,
    TARLADAKI_IG_MARKER, TARLADAKI_IG_EARLIEST, TARLADAKI_IG_EXPIRY,
)

class TarladakiOneShotTests(unittest.TestCase):
    def test_exact_window_first_attempt_and_marker(self):
        args = ("push", "refs/heads/main", TARLADAKI_IG_SUBJECT, (TARLADAKI_IG_MARKER,))
        self.assertTrue(tarladaki_ig_authorized(*args, now=TARLADAKI_IG_EARLIEST, attempt="1"))
        for when in (TARLADAKI_IG_EARLIEST - timedelta(seconds=1), TARLADAKI_IG_EXPIRY):
            self.assertFalse(tarladaki_ig_authorized(*args, now=when, attempt="1"))
        self.assertFalse(tarladaki_ig_authorized(*args, now=TARLADAKI_IG_EARLIEST, attempt="2"))
        for variant in (("pull_request", *args[1:]), (args[0], "refs/heads/branch", *args[2:]),
                        (*args[:2], "other", args[3]), (*args[:3], ())):
            self.assertFalse(tarladaki_ig_authorized(*variant, now=TARLADAKI_IG_EARLIEST, attempt="1"))
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "1"}):
            self.assertEqual(determine_mode(*args, now=TARLADAKI_IG_EARLIEST), "publish")
            self.assertEqual(determine_mode(*args, now=TARLADAKI_IG_EXPIRY), "audit")
