"""Cross-platform OS primitives for Vigil (POSIX and native Windows).

Standard-library only so `vigil acp` (shim.py) and `config.py` stay lightweight.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"


def runtime_binary_name(win32: bool | None = None) -> str:
    use_win = IS_WINDOWS if win32 is None else win32
    return "agent-runtime.exe" if use_win else "agent-runtime"


def default_home(slug: str = "default", win32: bool | None = None) -> Path:
    use_win = IS_WINDOWS if win32 is None else win32
    if use_win:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "vigil" / slug
    return Path.home() / ".local" / "share" / "vigil" / slug


def chmod_private(path: Path, mode: int = 0o600) -> None:
    """Apply POSIX private permissions where supported; no-op on Windows."""
    if not IS_WINDOWS:
        os.chmod(path, mode)


def private_file_readable(path: Path) -> bool:
    """Return True if path is a regular non-symlink file with private owner permissions.

    On POSIX, group/other permission bits must be zero (mode & 0o077 == 0).
    On Windows, POSIX permission bits are not used by NTFS; user-profile ACLs
    protect `%LOCALAPPDATA%` / `%USERPROFILE%`, so regular non-symlink files pass.
    """
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if not IS_WINDOWS and (info.st_mode & 0o077):
        return False
    return True


def write_private_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically write private bytes to `path` with owner-only POSIX mode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    scratch = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if IS_WINDOWS:
        scratch.write_bytes(data)
    else:
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.chmod(scratch, mode)
    os.replace(scratch, path)


def write_private_text(path: Path, text: str, mode: int = 0o600) -> None:
    write_private_bytes(path, text.encode("utf-8"), mode=mode)


class FileLock:
    """Non-blocking exclusive advisory file lock across POSIX and Windows."""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Any = None

    def __enter__(self) -> FileLock:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if IS_WINDOWS:
            import msvcrt

            handle = open(self.path, "a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                raise BlockingIOError("lock held") from None
            self._handle = handle
        else:
            import fcntl

            handle = self.path.open("a", encoding="utf-8")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                raise
            self._handle = handle
        return self

    def __exit__(self, *_exc: Any) -> None:
        handle = self._handle
        self._handle = None
        if handle is None:
            return
        try:
            if IS_WINDOWS:
                import msvcrt

                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            handle.close()


def endpoint_path(home: Path) -> Path:
    """Loopback TCP IPC endpoint descriptor used on Windows (replaces vigil.sock)."""
    return home / "run" / "vigil.endpoint.json"


def write_endpoint(home: Path, host: str, port: int, token: str, pid: int | None = None) -> Path:
    target = endpoint_path(home)
    payload = {
        "host": host,
        "port": int(port),
        "token": token,
        "pid": os.getpid() if pid is None else int(pid),
    }
    write_private_text(target, json.dumps(payload) + "\n", mode=0o600)
    return target


def read_endpoint(home: Path) -> dict[str, Any] | None:
    target = endpoint_path(home)
    if not private_file_readable(target):
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("host") or not isinstance(data.get("port"), int) or not data.get("token"):
        return None
    return data
