"""Generate or verify local synthetic speech for AVI qualification (no gateway)."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import wave


QUERIES = {
    "query.txt": "What is six times seven?",
    "denied-query.txt": "What is three plus four?",
    "failure-query.txt": "What is nine minus five?",
}


def delegate(query):
    return (
        "Use the agent delegation tool now. Send it this exact query, verbatim, "
        f"including the question mark. {query}"
    )


PROMPTS = {
    "command.wav": delegate(QUERIES["query.txt"]),
    "followup.wav": (
        "Use the result lookup tool now. Look up the task you just submitted "
        "using its run ID, and speak the retained answer aloud."
    ),
    "denied-command.wav": delegate(QUERIES["denied-query.txt"]),
    "failure-command.wav": delegate(QUERIES["failure-query.txt"]),
}
EXPECTED = "42"


def choose_engine():
    if platform.system() == "Darwin" and shutil.which("say") and shutil.which("afconvert"):
        return "say"
    if shutil.which("ffmpeg"):
        for name in ("espeak-ng", "espeak"):
            if shutil.which(name):
                return name
        filters = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15, check=True,
        )
        if any(" flite " in line for line in filters.stdout.splitlines()):
            return "flite"
    raise ValueError("Install local macOS say/afconvert, or FFmpeg with eSpeak or its flite filter.")


def mac_voice():
    listing = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=True, timeout=15)
    names = []
    for line in listing.stdout.splitlines():
        match = re.match(r"^(.+?)\s+en[_-][A-Za-z]+\s+#", line)
        if match:
            names.append(match.group(1))
    if not names:
        raise ValueError("An installed English macOS speech voice is required.")
    return "Samantha" if "Samantha" in names else names[0]


def synthesize(engine, voice, prompt, output, work):
    if engine == "say":
        intermediate = output.stem + ".aiff"
        commands = [
            ["say", "-v", voice, "-r", "155", "-o", intermediate, prompt],
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", intermediate, str(output)],
        ]
    else:
        commands = []
        if engine == "flite":
            (work / "speech.txt").write_text(prompt, encoding="utf-8")
            source = ["-f", "lavfi", "-i", "flite=textfile=speech.txt:voice=slt"]
        else:
            commands.append([engine, "-v", "en-us", "-s", "155", "-w", "native.wav", prompt])
            source = ["-i", "native.wav"]
        commands.append([
            "ffmpeg", "-nostdin", "-loglevel", "error", *source,
            "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(output),
        ])
    for command in commands:
        subprocess.run(command, cwd=work, check=True, timeout=60, capture_output=True)


def wave_info(path):
    if path.stat().st_size > 1_000_000:
        raise ValueError(f"Oversized fixture: {path.name}")
    with wave.open(str(path), "rb") as clip:
        frames = clip.getnframes()
        if (
            (clip.getframerate(), clip.getsampwidth(), clip.getnchannels(), clip.getcomptype())
            != (16_000, 2, 1, "NONE") or not 1 <= frames <= 30 * 16_000
        ):
            raise ValueError(f"Unsupported fixture audio format or duration: {path.name}")
        pcm = clip.readframes(frames)
    if len(pcm) != 2 * frames or not any(pcm):
        raise ValueError(f"Truncated or silent fixture: {path.name}")
    return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "frames": frames, "seconds": frames / 16_000}


def inventory(directory, engine):
    if engine not in ("say", "flite", "espeak", "espeak-ng"):
        raise ValueError("Unknown fixture engine")
    for name, query in QUERIES.items():
        if (directory / name).read_bytes() != (query + "\n").encode():
            raise ValueError(f"Query mismatch: {name}")
    return {
        "schema_version": 1,
        "engine": engine,
        "expected_answer": EXPECTED,
        "queries": QUERIES,
        "audio": {name: {"text": text, **wave_info(directory / name)} for name, text in PROMPTS.items()},
    }


def verify(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or inventory(directory, manifest.get("engine")) != manifest:
        raise ValueError("Fixture metadata or audio digest mismatch")
    return manifest


def generate(directory):
    if directory.is_symlink() or directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise ValueError("Use a new or empty output directory, or --verify existing fixtures.")
    engine = choose_engine()
    voice = mac_voice() if engine == "say" else None
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        work = Path(scratch).resolve()
        staged = work / "bundle"
        staged.mkdir(mode=0o700)
        for name, query in QUERIES.items():
            (staged / name).write_text(query + "\n", encoding="utf-8")
        for name, prompt in PROMPTS.items():
            synthesize(engine, voice, prompt, staged / name, work)
        manifest = inventory(staged, engine)
        (staged / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        verify(staged)
        staged.rename(directory)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path, help="New or empty directory for generation")
    parser.add_argument("--verify", action="store_true", help="Check existing bundle without TTS or network")
    args = parser.parse_args()
    try:
        manifest = verify(args.output_dir) if args.verify else generate(args.output_dir)
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr
        parser.exit(1, f"Local speech command failed: {error.cmd[0]}: {detail or error.returncode}\n")
    except (OSError, ValueError, TimeoutError, subprocess.TimeoutExpired, wave.Error, EOFError) as error:
        parser.exit(1, f"Fixture validation failed: {error}\n")
    print(json.dumps({"verified": True, "engine": manifest["engine"], "output_dir": str(args.output_dir)}))


if __name__ == "__main__":
    main()
