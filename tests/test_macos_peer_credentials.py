"""Disposable ADR-012 observations only. No recovery or authorization decision."""

import ctypes
import multiprocessing
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import unittest


def local_uid(real, effective):
    if real != effective or effective <= 0:
        raise PermissionError("unsafe local credentials")
    return effective


def peer_uid(fd):
    # Darwin uid_t and gid_t are unsigned 32-bit integers.
    getpeereid = ctypes.CDLL(None).getpeereid
    pointer = ctypes.POINTER(ctypes.c_uint32)
    getpeereid.argtypes = (ctypes.c_int, pointer, pointer)
    getpeereid.restype = ctypes.c_int
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    if getpeereid(fd, ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise PermissionError("peer credentials unavailable")
    return uid.value


def check_peer(connection, expected, lookup=peer_uid):
    if lookup(connection.fileno()) != expected:
        raise PermissionError("unexpected peer credentials")


def snapshot(path, uid, mode, original=None):
    info = path.lstat()
    if info.st_uid != uid or info.st_mode != mode:
        raise PermissionError("unexpected owner, type or mode")
    if original is not None and not os.path.samestat(original, info):
        raise PermissionError("replaced entry")
    return info


def client(path):
    uid = local_uid(os.getuid(), os.geteuid())
    snapshot(path.parent, uid, stat.S_IFDIR | 0o700)
    snapshot(path, uid, stat.S_IFSOCK | 0o600)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        check_peer(connection, uid)
        connection.sendall(b"x")


@unittest.skipUnless(sys.platform == "darwin", "requires macOS getpeereid")
class MacPeerTests(unittest.TestCase):
    def setUp(self):
        self.uid = local_uid(os.getuid(), os.geteuid())
        temporary = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        snapshot(self.root, self.uid, stat.S_IFDIR | 0o700)

    def test_native_both_directions(self):
        path = self.root / "peer"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.settimeout(5)
            listener.bind(str(path))
            os.chmod(path, 0o600, follow_symlinks=False)
            snapshot(path, self.uid, stat.S_IFSOCK | 0o600)
            listener.listen(1)
            child = multiprocessing.get_context("spawn").Process(target=client, args=(path,))
            child.start()
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    check_peer(connection, self.uid)
                    self.assertEqual(connection.recv(1), b"x")
                    # Inject expectations and lookup failures on the same live socket.
                    with self.assertRaises(PermissionError):
                        check_peer(connection, self.uid ^ 1)
                    with self.assertRaisesRegex(PermissionError, "unavailable"):
                        check_peer(connection, self.uid, lambda _: peer_uid(-1))
                    with self.assertRaises(PermissionError):
                        check_peer(connection, self.uid, lambda _: None)
            finally:
                child.join(5)
                if child.is_alive():
                    child.kill()
                    child.join()
            self.assertEqual(child.exitcode, 0)

    def test_injected_local_credentials(self):
        for pair in [(0, 0), (1, 2), (0, 1), (1, 0)]:
            with self.subTest(pair=pair), self.assertRaises(PermissionError):
                local_uid(*pair)

    def test_static_entries_only(self):
        path = self.root / "fixture"
        path.touch(mode=0o600)
        mode = stat.S_IFREG | 0o600
        original = snapshot(path, self.uid, mode)
        for entry, expected in [(path, mode), (self.root, stat.S_IFDIR | 0o700)]:
            os.chmod(entry, stat.S_IMODE(expected) & ~0o200, follow_symlinks=False)
            with self.assertRaises(PermissionError):
                snapshot(entry, self.uid, expected)
            os.chmod(entry, stat.S_IMODE(expected), follow_symlinks=False)
            link = self.root / (entry.name + "-link")
            link.symlink_to(entry)
            with self.assertRaises(PermissionError):
                snapshot(link, self.uid, expected)
        path.rename(self.root / "kept")
        path.touch(mode=0o600)
        with self.assertRaisesRegex(PermissionError, "replaced"):
            snapshot(path, self.uid, mode, original)
