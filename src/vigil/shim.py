"""`vigil acp`: the thin stdio bridge an Agent Instance launches as its backend.

Every experience starts a short-lived ACP process (Slack and Conversations do it per
turn). The agent itself must not live in that process, so this bridge only joins its
stdin/stdout to the always-on daemon's socket (Unix socket on POSIX, authenticated
loopback TCP on Windows). It imports nothing heavy.

If the daemon cannot be reached, the bridge waits a few seconds for it, as during a
restart, and then runs the main runtime directly. The agent then still answers,
without its mind, instead of going dark.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .oscompat import IS_WINDOWS, read_endpoint


def _log(home: str, text: str) -> None:
    try:
        os.makedirs(os.path.join(home, "logs"), mode=0o700, exist_ok=True)
        with open(os.path.join(home, "logs", "shim.log"), "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} pid={os.getpid()} {text}\n")
    except OSError:
        pass


def _fallback(home: str, reason: str) -> None:
    from .config import Config

    _log(home, f"daemon unavailable ({reason}); running the main runtime directly")
    config = Config.load(home)
    spec = config.runtime(config.main_runtime)
    env = config.runtime_env(spec)
    if IS_WINDOWS:
        cwd = spec.cwd if os.path.isdir(spec.cwd) else None
        rc = subprocess.call(spec.command, env=env, cwd=cwd)
        os._exit(rc)
    try:
        os.chdir(spec.cwd)
    except OSError:
        pass
    os.execvpe(spec.command[0], spec.command, env)


#: How long a new attachment waits for a daemon that is not answering. A restart of the
#: daemon takes a few seconds (3.6 on a live agent, with nothing to drain). A turn that
#: arrived in that gap was answered by the engine alone: no memory, no mind tools, no
#: journal entry, and a different tool list, which cost that conversation a compaction.
#: Waiting is only ever paid while the daemon is down.
ATTACH_WAIT = 12.0


def _attach_wait(wait: float | None) -> float:
    if wait is not None:
        return wait
    try:
        return float(os.environ.get("VIGIL_ATTACH_WAIT", ATTACH_WAIT))
    except ValueError:
        return ATTACH_WAIT


def _connect(path: str, wait: float | None = None) -> tuple[socket.socket, float]:
    """Connect to the POSIX Unix socket and return (sock, waited_seconds)."""
    limit = _attach_wait(wait)
    began, delay = time.monotonic(), 0.05
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(path)
            return sock, time.monotonic() - began
        except OSError as error:
            sock.close()
            if time.monotonic() - began + delay > limit:
                raise error
        time.sleep(delay)
        delay = min(0.4, delay * 2)


def _connect_tcp(home: str, wait: float | None = None) -> tuple[socket.socket, str, float]:
    """Connect to the daemon's authenticated loopback TCP endpoint (Windows)."""
    limit = _attach_wait(wait)
    home_path = Path(home)
    began, delay = time.monotonic(), 0.05
    last_error: OSError = OSError("daemon endpoint not found")
    while True:
        ep = read_endpoint(home_path)
        if ep is not None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.connect((str(ep["host"]), int(ep["port"])))
                return sock, str(ep["token"]), time.monotonic() - began
            except OSError as error:
                sock.close()
                last_error = error
        if time.monotonic() - began + delay > limit:
            raise last_error
        time.sleep(delay)
        delay = min(0.4, delay * 2)


def _enable_binary_stdio() -> None:
    if IS_WINDOWS:
        import msvcrt

        for fd in (0, 1):
            try:
                msvcrt.setmode(fd, os.O_BINARY)
            except OSError:
                pass


def main(home: str) -> None:
    _enable_binary_stdio()
    home = os.path.abspath(os.path.expanduser(home))
    token: str | None = None
    try:
        if IS_WINDOWS:
            sock, token, waited = _connect_tcp(home)
        else:
            sock, waited = _connect(os.path.join(home, "run", "vigil.sock"))
    except OSError as error:
        _fallback(home, str(error))
        return
    if waited >= 1.0:
        _log(home, f"waited {waited:.1f}s for the daemon, then attached")
    hello: dict[str, object] = {"vigil": "attach", "pid": os.getpid(), "cwd": os.getcwd()}
    if token is not None:
        hello["token"] = token
    sock.sendall((json.dumps(hello) + "\n").encode())

    def upstream() -> None:
        try:
            while True:
                data = os.read(0, 65536)
                if not data:
                    break
                sock.sendall(data)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=upstream, daemon=True).start()
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            view = memoryview(data)
            while view:
                written = os.write(1, view)
                view = view[written:]
    except OSError:
        pass
    sys.stdout.flush()
    os._exit(0)
