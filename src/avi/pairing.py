"""Local owner launches a trusted tab. The URL carries a one-use challenge only."""
import argparse
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
import webbrowser

from avi.core.durable_auth import AccessDenied, LoopbackCredentials, RunPermission


def create_code(directory: Path) -> str:
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Pairing requires the gateway owner's private state directory")
    code = secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        f.write(hashlib.sha256(code.encode()).digest())
    os.replace(f.name, directory / "pair.digest")
    return code


@dataclass
class Pairing:
    directory: Path
    credentials: LoopbackCredentials
    lifetime: int

    def redeem(self, code: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
            raise AccessDenied()
        path = self.directory / "pair.digest"
        try:
            with path.open("rb") as f:
                age = time.time() - os.fstat(f.fileno()).st_mtime
                if not 0 <= age < 90 or not secrets.compare_digest(
                    f.read(33), hashlib.sha256(code.encode()).digest()
                ):
                    raise AccessDenied()
            path.unlink()
        except OSError:
            raise AccessDenied() from None
        return self.credentials.issue(
            "paired-" + secrets.token_hex(16), set(RunPermission) - {RunPermission.CANCEL},
            lifetime=self.lifetime, trusted_text=True,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("state_dir", type=Path)
    code = create_code(parser.parse_args().state_dir)
    webbrowser.open("http://127.0.0.1:8000/voice#pair=" + code)
