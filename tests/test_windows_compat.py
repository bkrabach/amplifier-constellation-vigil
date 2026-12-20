"""Cross-platform and native Windows compatibility tests for Vigil."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from vigil import engine
from vigil.config import Config, ensure_layout, socket_path_problem
from vigil.daemon import Daemon
from vigil.installation import windows_task_xml
from vigil.oscompat import (
    IS_WINDOWS,
    FileLock,
    default_home,
    private_file_readable,
    read_endpoint,
    runtime_binary_name,
    write_endpoint,
    write_private_text,
)
from vigil.shim import _connect_tcp


def test_file_lock_blocks_second_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "run" / "daemon.lock"
    with FileLock(lock_path):
        with pytest.raises(BlockingIOError):
            with FileLock(lock_path):
                pass
    # Lock is cleanly released after exiting the context manager.
    with FileLock(lock_path):
        pass


def test_runtime_pins_include_windows_targets_and_zip_extraction(tmp_path: Path) -> None:
    pins = engine.RELEASES["0.15.22"]
    for key in ("windows-x86_64", "windows-aarch64"):
        assert key in pins
        assert len(pins[key]["asset_sha256"]) == 64
        assert len(pins[key]["binary_sha256"]) == 64

    fake_exe = b"MZ-fake-agent-runtime-binary"
    archive = tmp_path / "agent-runtime-0.15.22-windows-x86_64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("agent-runtime.exe", fake_exe)

    extracted = engine._extract_runtime_binary(archive, "windows-x86_64")
    assert extracted == fake_exe
    assert hashlib.sha256(extracted).hexdigest() == hashlib.sha256(fake_exe).hexdigest()


def test_windows_helpers_and_scheduled_task_xml(tmp_path: Path) -> None:
    assert runtime_binary_name(win32=True) == "agent-runtime.exe"
    assert runtime_binary_name(win32=False) == "agent-runtime"
    assert "vigil" in str(default_home("demo", win32=True))

    xml_bytes = windows_task_xml(tmp_path / "vigil-demo", "demo")
    xml_text = xml_bytes.decode("utf-16")
    root = ET.fromstring(xml_text)
    assert root.tag.endswith("Task")
    assert "vigil.exe" in xml_text
    assert "RestartOnFailure" in xml_text
    assert "LogonTrigger" in xml_text


def test_private_file_and_endpoint_roundtrip(tmp_path: Path) -> None:
    secret = tmp_path / "secrets" / "tok"
    write_private_text(secret, "hello-secret\n")
    assert private_file_readable(secret)
    assert secret.read_text(encoding="utf-8") == "hello-secret\n"

    ep = write_endpoint(tmp_path, "127.0.0.1", 49152, "tok-abc", pid=1234)
    assert ep.is_file()
    loaded = read_endpoint(tmp_path)
    assert loaded == {"host": "127.0.0.1", "port": 49152, "token": "tok-abc", "pid": 1234}


def test_authenticated_loopback_tcp_attach_accepts_valid_and_rejects_bad_token(tmp_path: Path) -> None:
    ensure_layout(tmp_path)
    (tmp_path / "vigil.toml").write_text(
        'schema = 1\n[agent]\nname = "WinTest"\ntimezone = "UTC"\nworkspace = "${VIGIL_HOME}/workspace"\n'
        '[server]\nmcp_port = 47899\n[runtime]\nmain = "fake"\n'
        f'[runtimes.fake]\ncommand = [{json.dumps(sys.executable)}, "-c", "import time; time.sleep(5)"]\n',
        encoding="utf-8",
    )
    cfg = Config.load(tmp_path)
    daemon = Daemon(cfg)
    daemon._ipc_token = "expected-secret-token"

    async def exercise() -> None:
        server = await asyncio.start_server(daemon._attach, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        write_endpoint(tmp_path, "127.0.0.1", port, "expected-secret-token")
        try:
            # 1. Bad token is immediately rejected and closed.
            r_bad, w_bad = await asyncio.open_connection("127.0.0.1", port)
            w_bad.write((json.dumps({"vigil": "attach", "pid": 1, "token": "wrong"}) + "\n").encode())
            await w_bad.drain()
            data = await asyncio.wait_for(r_bad.read(1024), timeout=2.0)
            assert data == b""
            w_bad.close()

            # 2. _connect_tcp reads endpoint.json cleanly and returns the matching token.
            sock, token, _waited = await asyncio.to_thread(_connect_tcp, str(tmp_path), 2.0)
            try:
                assert token == "expected-secret-token"
            finally:
                sock.close()
        finally:
            server.close()
            await server.wait_closed()
            daemon.store.close()

    asyncio.run(exercise())


def test_socket_path_problem_allows_long_paths_on_windows(tmp_path: Path) -> None:
    long_home = tmp_path / ("a" * 120)
    if IS_WINDOWS:
        assert socket_path_problem(long_home) is None
    else:
        assert socket_path_problem(long_home) is not None
