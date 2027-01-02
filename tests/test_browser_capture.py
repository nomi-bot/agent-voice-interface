"""Fixture and fingerprint checks without launching a browser."""
from pathlib import Path
import tempfile
import unittest
import wave

from browser_capture import envelope, match, read_speech


class CaptureTests(unittest.TestCase):
    def test_missing_and_silent_source_fail_before_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "english.wav"
            with self.assertRaises(FileNotFoundError):
                read_speech(source)
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", ""))
                wav.writeframes(bytes(32000))
            with self.assertRaisesRegex(ValueError, "silent"):
                read_speech(source)

    def test_contour_rejects_unrelated_nonzero_pcm(self):
        pulse = b"\x00\x10" * 320
        quiet = bytes(len(pulse))
        contour = envelope(quiet * 50 + pulse * 10 + quiet * 20 + pulse * 20 + quiet * 25)
        self.assertLess(match(contour, envelope(pulse * len(contour)))[0], .85)
        score, lag = match(contour, [0] * 4 + [x / 2 for x in contour])
        self.assertAlmostEqual(score, 1)
        self.assertEqual(lag, 4)
