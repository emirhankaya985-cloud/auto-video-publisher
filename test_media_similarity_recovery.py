"""Offline regressions for bounded, exact-timestamp fingerprint recovery."""
import subprocess
import unittest
from unittest.mock import Mock
from media_similarity import visual_fingerprint

def output(data, code=0):
    return subprocess.CompletedProcess([], code, stdout=data, stderr=b"")

FRAME = bytes(range(72))

class FingerprintRecoveryTests(unittest.TestCase):
    def test_empty_fast_seek_uses_same_timestamp_and_preserves_hash(self):
        baseline = Mock(side_effect=[output(b"10"), *[output(FRAME)] * 3])
        expected = visual_fingerprint("clip.mp4", runner=baseline)
        runner = Mock(side_effect=[output(b"10"), output(b""), output(FRAME),
                                   output(FRAME), output(FRAME)])
        self.assertEqual(visual_fingerprint("clip.mp4", runner=runner), expected)
        fast, slow = [c.args[0] for c in runner.call_args_list[1:3]]
        self.assertEqual(fast[fast.index("-ss")+1], slow[slow.index("-ss")+1])
        self.assertLess(fast.index("-ss"), fast.index("-i"))
        self.assertGreater(slow.index("-ss"), slow.index("-i"))
        self.assertEqual(runner.call_count, 5)

    def test_decoder_error_retries_once(self):
        runner = Mock(side_effect=[output(b"10"), output(b"", 1), output(FRAME),
                                   output(FRAME), output(FRAME)])
        self.assertEqual(len(visual_fingerprint("clip.mp4", runner=runner)["frames"]), 3)
        self.assertEqual(runner.call_count, 5)

    def test_invalid_retry_is_not_accepted(self):
        runner = Mock(side_effect=[output(b"10"), output(b""), output(b"x"*71)])
        with self.assertRaisesRegex(RuntimeError, "video_fingerprint_invalid_frame"):
            visual_fingerprint("clip.mp4", runner=runner)
        self.assertEqual(runner.call_count, 3)

    def test_timeout_is_not_retried(self):
        runner = Mock(side_effect=[output(b"10"), subprocess.TimeoutExpired("ffmpeg", 45)])
        with self.assertRaisesRegex(RuntimeError, "video_fingerprint_unavailable"):
            visual_fingerprint("clip.mp4", runner=runner)
        self.assertEqual(runner.call_count, 2)
