"""Fixture and fingerprint checks without launching a browser."""
from array import array
import math
from pathlib import Path
import tempfile
import unittest
import wave

from browser_capture import envelope, match, matched_tone, read_speech, similarity, timing_spread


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

    def test_declared_frames_survive_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "english.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", ""))
                wav.writeframes(b"\x00\x10" * 16000)
            self.assertEqual(len(read_speech(source)), 80000)
            source.write_bytes(source.read_bytes()[:-6400])
            with wave.open(str(source)) as wav:
                self.assertEqual(wav.getnframes(), 16000)
            with self.assertRaisesRegex(ValueError, "truncated"):
                read_speech(source)

    def test_waveform_with_gain_rate_error_and_offset(self):
        def signal(gain, rate):
            return array("h", (round(gain * math.sin(i * rate)) for i in range(16000))).tobytes()

        source = signal(4000, .12)
        captured = bytes(2 * (640 + 85)) + signal(1700, .1201)
        self.assertGreater(similarity(source, captured, 2), .70)
        tone = matched_tone(source)
        self.assertGreater(match(envelope(source), envelope(tone))[0], .99)
        self.assertLess(similarity(source, tone, 0), .70)

    def test_stall_and_catchup_preserve_endpoints(self):
        chunks = [bytes(640)] * 100
        normal = [i * .02 for i in range(100)]
        for pause in (.08, .4):
            arrivals = [max(t, .6 + pause) if t >= .6 else t for t in normal]
            self.assertEqual(arrivals[-1], normal[-1])
            self.assertAlmostEqual(timing_spread(arrivals, chunks), pause)
