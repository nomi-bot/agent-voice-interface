"""Hardware-free fixture publication, probe compatibility and corruption checks."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from scripts import generate_spoken_fixtures as fixtures
from docs.roadmap.delivery.evidence import probe_spoken_delegation as probe


def synthetic(engine, voice, text, output, work):
    with wave.open(str(output), "wb") as clip:
        clip.setparams((1, 2, 16_000, 0, "NONE", ""))
        clip.writeframes(b"\x01\x00" * 320)


class SpokenFixturesTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())) / "bundle"

    def test_fixtures_are_accepted_and_tampering_is_detected(self):
        with patch.object(fixtures, "choose_engine", return_value="flite"), patch.object(fixtures, "synthesize", synthetic):
            fixtures.generate(self.directory)
        manifest = fixtures.verify(self.directory)
        self.assertEqual(manifest["expected_answer"], "42")
        for name in manifest["audio"]:
            self.assertEqual(len(probe.speech(self.directory / name)), 640)
        self.assertTrue(all(probe.valid_read_only_query(q) for q in manifest["queries"].values()))
        with self.assertRaises(ValueError):
            fixtures.generate(self.directory)
        audio = self.directory / "command.wav"
        audio.write_bytes(audio.read_bytes()[:-2] + b"\x02\x00")
        with self.assertRaises(ValueError):
            fixtures.verify(self.directory)

    def test_failed_engine_leaves_existing_empty_directory_clean(self):
        self.directory.mkdir()
        with patch.object(fixtures, "choose_engine", return_value="flite"), patch.object(
            fixtures, "synthesize", side_effect=ValueError("failed"),
        ), self.assertRaises(ValueError):
            fixtures.generate(self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_macos_uses_installed_english_voice_and_normalizes_with_afconvert(self):
        def run(argv, **kwargs):
            if argv == ["say", "-v", "?"]:
                return subprocess.CompletedProcess(argv, 0, stdout="Test Voice     en_GB    # Hello\n")
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(fixtures.subprocess, "run", side_effect=run) as calls:
            voice = fixtures.mac_voice()
            self.assertEqual(voice, "Test Voice")
            fixtures.synthesize("say", voice, "Hello", self.directory / "command.wav", self.directory)
        self.assertEqual(calls.call_args_list[1].args[0][:3], ["say", "-v", "Test Voice"])
        self.assertIn("LEI16@16000", calls.call_args_list[2].args[0])
