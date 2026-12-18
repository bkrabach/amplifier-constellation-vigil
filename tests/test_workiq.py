"""WorkIQ enrollment and recovery checks; no real M365 account access."""
import argparse
import asyncio
from functools import wraps
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from vigil.cli import cmd_init
from vigil.config import Config, ensure_layout
from vigil.daemon import Daemon
from vigil.monitors import Monitors, definitions
from vigil.outbox import Outbox
from vigil.store import Store, now
from vigil.workiq import preset


def run_async(function):
    """Use the repository's asyncio.run convention; no new pytest dependency."""
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def test_workiq_init_generates_private_restrictive_usable_configuration():
    # Vigil intentionally refuses overlong Unix socket paths.
    with tempfile.TemporaryDirectory(prefix="vwi-") as directory:
        home = Path(directory)
        args = argparse.Namespace(home=str(home), name="Assistant", owner_name="Owner", os_user="owner",
            timezone=None, workspace=None, mcp_port=47821, force=False, identity=[],
            profile="personal-assistant", workiq_url="http://127.0.0.1:47910/mcp")
        cmd_init(args)
        config = Config.load(home)
        assert config.timezone == "America/Los_Angeles"
        assert config.mind("cross_space", "wrong") == "strict"
        items = definitions(config)
        assert len(items) == 3 and {item["tool"] for item in items} == {"fetch"}
        assert all(item["result_format"] == "json" and item["compared_path"] == "/results/0/data/value" for item in items)
        assert all(isinstance(item["arguments"].get("entityUrls"), list) and len(item["arguments"]["entityUrls"]) == 1 for item in items)
        assert all(item["untrusted"] and not item["notify_on_first"] and not item["draft"] for item in items)
        source = json.loads(config.secret("workiq-source"))
        assert source["read_only_tools"] == ["fetch", "retrieve"]
        assert not config.secret("workiq-bridge-auth")
        from vigil.oscompat import private_file_readable
        assert private_file_readable(home / "secrets/workiq-source")
        before = (home / "vigil.toml").read_bytes()
        with pytest.raises(SystemExit, match="already exists"):
            cmd_init(args)
        assert (home / "vigil.toml").read_bytes() == before


@pytest.mark.parametrize("url", ["http://remote.example/mcp", "https://user:pass@example.org/mcp",
                                "http://127.0.0.1/mcp?token=x"])
def test_workiq_unsafe_urls_refuse(url):
    with pytest.raises(ValueError):
        preset(url)


@run_async
async def test_preset_only_reads_granted_tools_and_unchanged_sweeps_are_quiet(tmp_path):
    text, descriptor = preset("http://127.0.0.1:47910/mcp")
    import tomllib
    raw = tomllib.loads('[agent]\ntimezone="America/Los_Angeles"\n' + text)
    ensure_layout(tmp_path)
    config = Config(tmp_path, raw)
    calls = []
    answer = {"value": [{"id": "m-1", "subject": "Hello"}]}
    annotations = {"readOnlyHint": True, "destructiveHint": False}

    async def source(request):
        assert request.headers["Authorization"] == "Bearer private-workiq"
        value = await request.json()
        if value["method"] == "notifications/initialized":
            return web.Response(status=202)
        result = {}
        if value["method"] == "tools/list":
            result = {"tools": [
                {"name": "fetch", "annotations": annotations},
                {"name": "ask"}, {"name": "delete_entity", "annotations": {"readOnlyHint": False}}]}
        if value["method"] == "tools/call":
            calls.append(value["params"])
            payload = {"results": [{"statusCode": 200, "data": {"@odata.nextLink": f"tok-{len(calls)}", "value": answer["value"]}}]}
            result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        return web.json_response({"jsonrpc": "2.0", "id": value["id"], "result": result})

    app = web.Application()
    app.router.add_post("/mcp", source)
    async with TestClient(TestServer(app)) as server, aiohttp.ClientSession() as http:
        descriptor["url"] = str(server.make_url("/mcp"))
        config.write_secret("workiq-source", json.dumps(descriptor))
        config.write_secret("workiq-bridge-auth", "private-workiq")
        store = Store(config.db_path)
        try:
            monitors = Monitors(SimpleNamespace(config=config, store=store, mind=SimpleNamespace(http=http)))
            monitors.sync()
            item = monitors.items[0]
            await monitors.run_one(item)
            await monitors.run_one(item)
            assert not store.q("SELECT * FROM outbox")
            answer["value"] = [{"id": "m-2", "subject": "Changed"}]
            await monitors.run_one(item)
            assert len(store.q("SELECT * FROM outbox")) == 1
            # A second change before the same digest window coalesces in place (no duplicate stacking!)
            answer["value"] = [{"id": "m-3", "subject": "Changed again"}]
            await monitors.run_one(item)
            rows = store.q("SELECT * FROM outbox")
            assert len(rows) == 1 and "m-3" in rows[0]["body"]
            row = rows[0]
            assert row["untrusted"] == 1
            assert all(call["name"] == "fetch" for call in calls)
            assert all(set(call["arguments"]) == {"entityUrls"} for call in calls)
            assert "private-workiq" not in json.dumps([dict(row) for row in store.q("SELECT * FROM events")])
            before = dict(store.one("SELECT * FROM monitors WHERE id=?", (item["id"],)))
            annotations.clear()  # Unannotated tools are never called.
            await monitors.run_one(item)
            annotations.update(readOnlyHint=True, destructiveHint=True)
            await monitors.run_one(item)
            after = dict(store.one("SELECT * FROM monitors WHERE id=?", (item["id"],)))
            assert len(calls) == 4 and after["last_fingerprint"] == before["last_fingerprint"]
            assert after["last_compared_json"] == before["last_compared_json"]
            annotations["destructiveHint"] = False
            await monitors.run_one(item)
            assert len(calls) == 5 and len(store.q("SELECT * FROM outbox")) == 1
        finally:
            store.close()


@run_async
async def test_timed_out_monitor_does_not_starve_later_checks(tmp_path, monkeypatch):
    ensure_layout(tmp_path)
    text, _ = preset("http://127.0.0.1:47910/mcp")
    import tomllib
    config = Config(tmp_path, tomllib.loads('[agent]\ntimezone="UTC"\n' + text))
    store = Store(config.db_path)
    try:
        monitors = Monitors(SimpleNamespace(config=config, store=store))
        monitors.sync()
        visited = []

        async def run(item):
            visited.append(item["id"])
            if len(visited) == 1:
                raise TimeoutError()

        monkeypatch.setattr(monitors, "run_one", run)
        await monitors.run_due()
        assert len(visited) == 3 and not monitors.lock.locked() and not monitors.active
    finally:
        store.close()


def test_outbox_prunes_only_delivered_history_and_keeps_cursor_watermark(tmp_path):
    config = Config(tmp_path, {"agent": {"timezone": "UTC"}})
    store = Store(config.db_path)
    try:
        outbox = Outbox(config, store)
        old = now() - 40 * 86400
        acked = outbox.emit("fyi", "Old delivered", "data", stamp=old)
        pending = outbox.emit("fyi", "Not delivered", "data", stamp=old)
        decision = outbox.emit("decision", "Unresolved", "data", options=["A", "B"], stamp=old, exception=True)
        outbox.transition(acked, "ack")
        outbox.transition(decision, "ack")
        high = outbox.emit("fyi", "Watermark", "data", stamp=old)
        outbox.transition(high, "ack")
        store.prune()
        assert outbox.get(acked) is None
        assert outbox.get(pending) and outbox.get(decision) and outbox.get(high)
        assert outbox.emit("fyi", "New", "data") > high
    finally:
        store.close()


@run_async
async def test_digested_decision_local_ack_and_resolve_with_http_outbox_retired(tmp_path):
    ensure_layout(tmp_path)
    config = Config(tmp_path, {"agent": {"timezone": "UTC"}, "mind": {"dream_at": "off"}})
    config.write_secret("control-token", "private-control-token")
    daemon = Daemon(config)
    try:
        ident = daemon.outbox.emit("decision", "Pick", "data", options=["A", "B"], exception=True)
        daemon.store.run("UPDATE outbox SET state='digested' WHERE id=?", (ident,))
        receipt = daemon.outbox.transition(ident, "ack")
        assert receipt["state"] == "digested" and receipt["acked_at"]
        resolved = daemon.outbox.transition(ident, "resolve", {"choice": "B"})
        assert resolved["state"] == "resolved" and resolved["resolution"] == {"choice": "B"}
        app = web.Application()
        app.add_routes(daemon.proactive_routes())
        async with TestClient(TestServer(app)) as client:
            headers = {"Authorization": "Bearer private-control-token"}
            assert (await client.post(f"/outbox/{ident}/ack", json={}, headers=headers)).status == 404
            assert (await client.post(f"/outbox/{ident}/resolve", json={"choice": "B"}, headers=headers)).status == 404
    finally:
        daemon.store.close()


def test_pruning_delivered_digests_preserves_originals_until_envelope_removed(tmp_path):
    config = Config(tmp_path, {"agent": {"timezone": "UTC"}})
    store = Store(config.db_path)
    try:
        outbox = Outbox(config, store)
        old = now() - 40 * 86400
        child = outbox.emit("fyi", "Child", "body", stamp=old)
        digest = outbox.emit("briefing", "Envelope", "body", stamp=old)
        decision = outbox.emit("decision", "Still pending", "body", options=["A", "B"],
                               stamp=old, exception=True)
        held_digest = outbox.emit("briefing", "Held envelope", "body", stamp=old)
        store.run("UPDATE outbox SET state='acked',is_digest=1,body='[]' WHERE id IN (?,?)", (digest, held_digest))
        store.run("UPDATE outbox SET state='digested',acked_at=?,digest_id=? WHERE id=?", (old, digest, child))
        store.run("UPDATE outbox SET state='digested',digest_id=? WHERE id=?", (held_digest, decision))
        outbox.emit("fyi", "High watermark", "body")
        store.prune()
        assert outbox.get(digest) is None and outbox.get(child) is not None
        assert outbox.get(decision) and outbox.get(held_digest)
        store.prune()
        assert outbox.get(child) is None
    finally:
        store.close()


@run_async
async def test_bearer_secret_accepts_pre_prefixed_bearer_header(tmp_path):
    text, descriptor = preset("http://127.0.0.1:47910/mcp")
    import tomllib
    raw = tomllib.loads('[agent]\ntimezone="America/Los_Angeles"\n' + text)
    ensure_layout(tmp_path)
    config = Config(tmp_path, raw)
    seen_auth = []

    async def source(request):
        seen_auth.append(request.headers.get("Authorization"))
        value = await request.json()
        if value["method"] == "notifications/initialized":
            return web.Response(status=202)
        if value["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
        elif value["method"] == "tools/list":
            result = {"tools": [{"name": "fetch", "annotations": {"readOnlyHint": True, "destructiveHint": False}}]}
        else:
            payload = {"results": [{"statusCode": 200, "data": {"value": [{"id": "item-1"}]}}]}
            result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
        return web.json_response({"jsonrpc": "2.0", "id": value["id"], "result": result})

    app = web.Application()
    app.router.add_post("/mcp", source)
    store = Store(config.db_path)
    try:
        async with TestServer(app) as server, aiohttp.ClientSession() as http:
            descriptor["url"] = str(server.make_url("/mcp"))
            config.write_secret("workiq-source", json.dumps(descriptor))
            config.write_secret("workiq-bridge-auth", "Bearer already-prefixed-token")
            daemon = SimpleNamespace(config=config, store=store, mind=SimpleNamespace(http=http))
            monitors = Monitors(daemon)
            monitors.sync()
            item = next(m for m in monitors.items if m["id"] == "workiq-inbox")
            await monitors.run_one(item)
            assert seen_auth and all(h == "Bearer already-prefixed-token" for h in seen_auth)
    finally:
        store.close()
