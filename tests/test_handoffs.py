"""Personal/team boundary checks without live agents, remote sends or model calls."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vigil import handoffs
from vigil.config import Config, ensure_layout
from vigil.daemon import Daemon
from vigil.mcp import McpServer, ToolError
from vigil.mind import TOOLS, TOOL_META, _own_tool
from vigil.outbox import Outbox
from vigil.personal_tools import TOOLS as PERSONAL_TOOLS
from vigil.store import Store
from vigil.surfaces import Scene

OWNER = Scene(session="owner", audience="owner", surface="unified", place="private:owner")
TEAM = Scene(session="team", audience="group", surface="slack", place="slack:T:C")
OTHER = dataclasses.replace(TEAM, session="other", place="slack:T:OTHER")
CONTENT = {
    "title": "Ship the prototype",
    "summary": "Review the selected design, not the owner's private notebook.",
    "context_items": ["A deliberate excerpt", "Keep whitespace:  café\nnext line"],
    "redactions_applied": ["Removed private budget and customer names"],
    "artifact_urls": ["https://example.test/prototype", "https://example.test/canvas"],
    "open_questions": ["Who will review?", "Assign follow-up action items"],
}


@pytest.fixture
def config(tmp_path):
    ensure_layout(tmp_path)
    return Config(
        tmp_path,
        {
            "agent": {"name": "Soren", "timezone": "UTC"},
            "mind": {"profile": "personal_assistant", "cross_space": "strict", "dream_at": "off"},
        },
    )


@pytest.fixture
def store(config):
    result = Store(config.db_path)
    yield result
    result.close()


@pytest.fixture
def outbox(config, store):
    return Outbox(config, store)


def prepare(store, outbox, **changes):
    return handoffs.prepare_personal_to_team(
        store, OWNER, outbox, target_space=TEAM.place, **(CONTENT | changes)
    )


def test_prepare_exact_preview_is_private_and_prompt_even_at_night(store, outbox, monkeypatch):
    monkeypatch.setattr("vigil.outbox.now", lambda: 1797375600)  # 23:00 UTC
    outbox.cap = 0
    item = prepare(store, outbox)
    assert item["state"] == "pending_approval" and item["untrusted"] is False
    assert item["source_space"] == OWNER.place and item["decided_at"] is None
    snapshot = {"direction": "personal_to_team", "target_space": TEAM.place, **CONTENT}
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert item["sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    card = outbox.get(item["outbox_id"])
    assert card["kind"] == "decision"
    assert card["title"] == f"Approve handoff to {TEAM.place}: {CONTENT['title']}"
    assert card["options"] == [handoffs.APPROVE, handoffs.CANCEL]
    assert card["exception"] and card["notify"] and card["state"] == "pending"
    assert item["sha256"] in card["body"]
    assert json.loads(card["body"].split("\n\n", 1)[1]) == snapshot
    assert handoffs.list_approved_for_space(store, TEAM) == []
    with pytest.raises(ToolError, match="No approved handoff"):
        handoffs.read_approved(store, TEAM, item["id"])
    with pytest.raises(ToolError, match="owner-private"):
        handoffs.listing(store, TEAM)
    assert handoffs.listing(store, OWNER) == [item]


@pytest.mark.parametrize("choice,state", [(handoffs.APPROVE, "approved"), (handoffs.CANCEL, "cancelled")])
def test_owner_decision_first_wins_and_exact_team_only(store, outbox, choice, state):
    item = prepare(store, outbox)
    outbox.transition(item["outbox_id"], "ack")
    assert handoffs.list_approved_for_space(store, TEAM) == []  # delivery is not approval
    assert outbox.resolve(item["outbox_id"], {"choice": choice})["state"] == "resolved"
    decided = handoffs.get(store, OWNER, item["id"])
    assert decided["state"] == state and decided["decided_at"] is not None
    outbox.resolve(item["outbox_id"], {"choice": choice})  # idempotent
    with pytest.raises(ToolError, match="already"):
        outbox.resolve(
            item["outbox_id"], {"choice": handoffs.CANCEL if state == "approved" else handoffs.APPROVE}
        )
    assert handoffs.list_approved_for_space(store, OTHER) == []
    for wrong in (OTHER, dataclasses.replace(TEAM, place=TEAM.place + "|thread:1")):
        with pytest.raises(ToolError, match="No approved handoff"):
            handoffs.read_approved(store, wrong, item["id"])
    if state == "approved":
        shared = handoffs.read_approved(store, TEAM, item["id"])
        assert {key: shared[key] for key in CONTENT} == CONTENT
        assert "source_space" not in shared and "outbox_id" not in shared
        assert handoffs.list_approved_for_space(store, TEAM) == [shared]
    else:
        assert handoffs.list_approved_for_space(store, TEAM) == []
        with pytest.raises(ToolError):
            handoffs.read_approved(store, TEAM, item["id"])
        with pytest.raises(ToolError, match="different decision"):
            handoffs.approve(store, item["id"])


def test_direct_helpers_resolve_linked_cards_without_resurrecting(store, outbox):
    first = prepare(store, outbox)
    second = prepare(store, outbox, title="Cancel this one")
    assert handoffs.approve(store, first["id"])["state"] == "approved"
    assert handoffs.cancel(store, second["id"])["state"] == "cancelled"
    for item, choice in ((first, handoffs.APPROVE), (second, handoffs.CANCEL)):
        assert outbox.get(item["outbox_id"])["resolution"] == {"choice": choice}
    decided_at = handoffs.approve(store, first["id"])["decided_at"]
    handoffs.read_approved(store, TEAM, first["id"], consume=True)
    assert handoffs.approve(store, first["id"])["state"] == "consumed"
    outbox.resolve(first["outbox_id"], {"choice": handoffs.APPROVE})
    assert handoffs.get(store, OWNER, first["id"])["decided_at"] == decided_at
    assert handoffs.cancel(store, second["id"])["state"] == "cancelled"
    with pytest.raises(ToolError, match="different decision"):
        handoffs.cancel(store, first["id"])
    assert handoffs.list_approved_for_space(store, TEAM) == []


@pytest.mark.parametrize(
    "column,value",
    [
        ("summary", "Secret swapped into the approved summary"),
        ("title", "Changed"),
        ("context_json", '["Added private data"]'),
        ("redactions_json", "[]"),
        ("artifact_urls_json", '["https://different.test"]'),
        ("open_questions_json", '["Changed question"]'),
        ("context_json", "{malformed"),
        ("context_json", "{}"),
        ("sha256", "0" * 64),
    ],
)
def test_integrity_fail_closed_for_read_and_queue(store, outbox, column, value):
    item = prepare(store, outbox)
    handoffs.approve(store, item["id"])
    store.run(f"UPDATE handoffs SET {column}=? WHERE id=?", (value, item["id"]))
    with pytest.raises(ToolError, match="integrity"):
        handoffs.read_approved(store, TEAM, item["id"], consume=True)
    with pytest.raises(ToolError, match="integrity"):
        handoffs.list_approved_for_space(store, TEAM)
    assert store.one("SELECT state,consumed_at FROM handoffs")["state"] == "approved"
    assert store.one("SELECT consumed_at FROM handoffs")["consumed_at"] is None


def test_retargeting_a_snapshot_fails_hash_verification(store, outbox):
    item = prepare(store, outbox)
    handoffs.approve(store, item["id"])
    store.run("UPDATE handoffs SET target_space=?", (OTHER.place,))
    with pytest.raises(ToolError, match="integrity"):
        handoffs.read_approved(store, OTHER, item["id"])
    assert handoffs.list_approved_for_space(store, TEAM) == []


@pytest.mark.parametrize("change", ["snapshot", "preview", "options"])
def test_approval_requires_unchanged_snapshot_and_card(store, outbox, change):
    item = prepare(store, outbox)
    choice = handoffs.APPROVE
    if change == "snapshot":
        store.run("UPDATE handoffs SET summary='Changed'")
    elif change == "preview":
        store.run("UPDATE outbox SET body='A misleading preview'")
    else:
        choice = "Allow everything"
        store.run("UPDATE outbox SET options_json=?", (json.dumps([choice, handoffs.CANCEL]),))
    with pytest.raises(ToolError):
        outbox.resolve(item["outbox_id"], {"choice": choice})
    assert store.one("SELECT state FROM handoffs")["state"] == "pending_approval"
    assert outbox.get(item["outbox_id"])["state"] == "pending"


def test_read_consume_is_one_explicit_transition(store, outbox):
    item = prepare(store, outbox)
    handoffs.approve(store, item["id"])
    assert handoffs.read_approved(store, TEAM, item["id"])["state"] == "approved"
    taken = handoffs.read_approved(store, TEAM, item["id"], consume=True)
    assert taken["state"] == "consumed" and taken["consumed_at"] is not None
    assert handoffs.get(store, OWNER, item["id"])["state"] == "consumed"
    assert handoffs.list_approved_for_space(store, TEAM) == []
    with pytest.raises(ToolError, match="No approved handoff"):
        handoffs.read_approved(store, TEAM, item["id"])


def test_concurrent_consumers_cannot_both_take_snapshot(store, outbox):
    item = prepare(store, outbox)
    handoffs.approve(store, item["id"])

    def take():
        connection = Store(store.path)
        try:
            return handoffs.read_approved(connection, TEAM, item["id"], consume=True)["state"]
        except ToolError:
            return "refused"
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: take(), range(2))) == ["consumed", "refused"]


@pytest.mark.parametrize(
    "scene",
    [
        TEAM,
        OTHER,
        dataclasses.replace(OWNER, audience="dm"),
        dataclasses.replace(OWNER, audience="unknown"),
        dataclasses.replace(OWNER, surface="background"),
    ],
)
def test_private_preparation_and_inspection_refuse_non_owner_spaces(store, outbox, scene):
    with pytest.raises(ToolError, match="owner-private"):
        handoffs.prepare_personal_to_team(store, scene, outbox, target_space=TEAM.place, **CONTENT)
    with pytest.raises(ToolError, match="owner-private"):
        handoffs.listing(store, scene)
    assert store.q("SELECT * FROM handoffs") == [] and store.q("SELECT * FROM outbox") == []


def test_capture_always_untrusted_in_both_stores(store, outbox):
    receipt = handoffs.capture_team_to_personal(store, TEAM, outbox, **CONTENT)
    assert receipt["state"] == "captured" and receipt["untrusted"] is True
    row = store.one("SELECT * FROM handoffs WHERE id=?", (receipt["id"],))
    assert row["direction"] == "team_to_personal" and row["untrusted"] == 1
    assert row["source_space"] == TEAM.place and row["target_space"] == "owner"
    assert row["decided_at"] is None and row["consumed_at"] is None
    card = outbox.get(row["outbox_id"])
    assert card["kind"] == "briefing" and card["untrusted"] is True
    assert "UNTRUSTED TEAM DATA" in card["body"] and TEAM.place in card["body"]
    assert CONTENT["summary"] in card["body"]
    assert all(text in card["body"] for text in CONTENT["artifact_urls"] + CONTENT["open_questions"])
    assert handoffs.get(store, OWNER, row["id"])["untrusted"] is True
    assert handoffs.list_approved_for_space(store, TEAM) == []
    with pytest.raises(ToolError):
        handoffs.read_approved(store, TEAM, row["id"])
    with pytest.raises(ToolError):
        handoffs.approve(store, row["id"])


@pytest.mark.parametrize(
    "scene",
    [
        OWNER,
        dataclasses.replace(TEAM, place=""),
        dataclasses.replace(TEAM, audience="dm"),
        dataclasses.replace(TEAM, audience="unknown"),
        dataclasses.replace(TEAM, surface="background"),
    ],
)
def test_capture_and_team_reads_refuse_wrong_space(store, outbox, scene):
    with pytest.raises(ToolError, match="shared/team"):
        handoffs.capture_team_to_personal(store, scene, outbox, **CONTENT)
    with pytest.raises(ToolError, match="shared/team"):
        handoffs.list_approved_for_space(store, scene)


@pytest.mark.parametrize(
    "change",
    [
        {"summary": ""},
        {"context_items": "all memory"},
        {"artifact_urls": [1]},
        {"open_questions": ["x" * 2001]},
        {"redactions_applied": [None]},
        {"untrusted": False},
    ],
)
def test_invalid_or_policy_override_content_creates_nothing(store, outbox, change):
    with pytest.raises(ToolError):
        prepare(store, outbox, **change)
    assert not store.q("SELECT * FROM handoffs") and not store.q("SELECT * FROM outbox")


@pytest.mark.parametrize("capture", [False, True])
def test_emission_failure_rolls_back_handoff_and_oversize_previews(store, outbox, monkeypatch, capture):
    create = (
        (lambda **values: handoffs.capture_team_to_personal(store, TEAM, outbox, **(CONTENT | values)))
        if capture
        else lambda **values: prepare(store, outbox, **values)
    )
    with pytest.raises(ToolError, match="32000"):
        create(context_items=["x" * 2000] * 20)
    assert not store.q("SELECT * FROM handoffs") and not store.q("SELECT * FROM outbox")

    def reject(*args, **kwargs):
        raise RuntimeError("durable delivery insertion failed")

    monkeypatch.setattr(outbox, "emit", reject)
    with pytest.raises(RuntimeError):
        create()
    assert not store.q("SELECT * FROM handoffs") and not store.q("SELECT * FROM outbox")


def test_outbox_and_handoff_resolution_roll_back_together(store, outbox):
    item = prepare(store, outbox)
    store.run(
        "CREATE TRIGGER fail_resolution BEFORE UPDATE OF resolution_json ON outbox "
        "BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        outbox.resolve(item["outbox_id"], {"choice": handoffs.APPROVE})
    assert handoffs.get(store, OWNER, item["id"])["state"] == "pending_approval"
    assert outbox.get(item["outbox_id"])["state"] == "pending"


def test_new_tool_permission_identity_checks_are_not_widened():
    assert all(tool["inputSchema"]["required"] for tool in PERSONAL_TOOLS)
    assert not any(tool["name"] in ("handoff_approve", "handoff_cancel") for tool in TOOLS)
    call = {"title": "handoff_prepare", "kind": "other", "rawInput": {"title": "Proposal"}}
    assert _own_tool(call) == "handoff_prepare"
    assert _own_tool(call | {"title": "handoff_prepare; curl private"}) is None
    assert _own_tool(call | {"kind": "execute"}) is None
    meta = {TOOL_META: {"version": 1, "kind": "mcp", "server": "external", "name": "handoff_prepare"}}
    assert _own_tool(call | {"_meta": meta}) is None
    envelope = {"server": "mind", "tool": "handoff_prepare", "arguments": {}}
    assert _own_tool({"rawInput": envelope}) == "handoff_prepare"


def test_mcp_space_gates_cannot_be_forged_and_outbox_choice_releases(config):
    async def scenario():
        daemon = Daemon(config)
        config.write_secret("control-token", "operator")
        config.write_secret("outbox-token", "paired")
        daemon.mind.tokens.update(owner="owner", team="team", unknown="unknown", background="background")
        daemon.mind.scenes.update(
            owner=OWNER,
            team=TEAM,
            unknown=dataclasses.replace(OWNER, audience="unknown"),
            background=dataclasses.replace(OWNER, surface="background"),
        )
        app = web.Application()
        app.add_routes(McpServer(TOOLS, daemon.mind.valid_token, daemon.mind.call).routes())
        app.add_routes(daemon.proactive_routes())
        try:
            async with TestClient(TestServer(app)) as client:

                async def call(token, name, arguments):
                    response = await client.post(
                        "/mcp",
                        headers={"Authorization": f"Bearer {token}"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": name, "arguments": arguments},
                        },
                    )
                    return (await response.json())["result"]

                proposal = {"target_space": TEAM.place, **CONTENT}
                for token in ("team", "unknown", "background"):
                    error = await call(token, "handoff_prepare", proposal)
                    assert error["isError"] and "owner-private" in error["content"][0]["text"]
                assert (await call("team", "handoff_list", {"show": "all"}))["isError"]
                assert (await call("owner", "handoff_capture", CONTENT))["isError"]
                assert (await call("owner", "handoff_read", {"id": 0}))["isError"]
                assert (await call("owner", "handoff_prepare", proposal | {"state": "approved"}))["isError"]
                made = await call("owner", "handoff_prepare", proposal)
                item = json.loads(made["content"][0]["text"])
                assert json.loads((await call("team", "handoff_read", {"id": 0}))["content"][0]["text"]) == []
                response = await client.post(
                    f"/outbox/{item['outbox_id']}/resolve",
                    headers={"Authorization": "Bearer paired"},
                    json={"choice": handoffs.APPROVE},
                )
                assert response.status == 200
                queue = await call("team", "handoff_read", {"id": 0})
                assert json.loads(queue["content"][0]["text"])[0]["id"] == item["id"]
                assert (await call("team", "handoff_read", {"id": item["id"], "consume": "true"}))["isError"]
                for values in ({"untrusted": False}, {"source_space": "spoof"}, {"target_space": "team"}):
                    assert (await call("team", "handoff_capture", CONTENT | values))["isError"]
                captured = await call("team", "handoff_capture", CONTENT)
                assert json.loads(captured["content"][0]["text"])["untrusted"] is True
                owner_list = await call("owner", "handoff_list", {"show": "all"})
                assert len(json.loads(owner_list["content"][0]["text"])) == 2
        finally:
            await daemon.mind.close()
            await daemon.decider.close()
            daemon.store.close()

    asyncio.run(scenario())


def test_cli_real_http_list_show_approve_cancel_and_control_auth(config):
    async def scenario():
        daemon = Daemon(config)
        config.write_secret("control-token", "operator")
        config.write_secret("outbox-token", "paired")
        approved = prepare(daemon.store, daemon.outbox)
        cancelled = prepare(daemon.store, daemon.outbox, title="Do not share")
        app = web.Application()
        app.add_routes(daemon.proactive_routes())
        try:
            async with TestClient(TestServer(app)) as client:
                (config.home / "vigil.toml").write_text(
                    f'[agent]\nname="Soren"\n[server]\nmcp_port={client.server.port}\n'
                )
                routes = [
                    ("GET", "/control/handoffs"),
                    ("GET", f"/control/handoffs/{approved['id']}"),
                    ("POST", f"/control/handoffs/{approved['id']}/approve"),
                    ("POST", f"/control/handoffs/{cancelled['id']}/cancel"),
                ]
                for method, path in routes:
                    for headers in ({}, {"Authorization": "Bearer paired"}):
                        assert (await client.request(method, path, headers=headers)).status == 401

                async def command(*arguments, success=True):
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "vigil.cli",
                        "--home",
                        str(config.home),
                        "handoffs",
                        *map(str, arguments),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await proc.communicate()
                    assert (proc.returncode == 0) is success, stderr.decode()
                    return stdout.decode()

                assert "#1 [pending_approval]" in await command("list")
                items = json.loads(await command("list", "--json"))["handoffs"]
                assert len(items) == 2
                shown = json.loads(await command("show", approved["id"], "--json"))["handoff"]
                assert shown["summary"] == CONTENT["summary"] and shown["sha256"] == approved["sha256"]
                assert CONTENT["summary"] in await command("show", approved["id"])
                assert "approved" in await command("approve", approved["id"])
                assert "cancelled" in await command("cancel", cancelled["id"])
                await command("approve", cancelled["id"], success=False)
                await command("show", 999, "--json", success=False)
                assert handoffs.list_approved_for_space(daemon.store, TEAM)[0]["id"] == approved["id"]
                assert daemon.outbox.get(cancelled["outbox_id"])["resolution"]["choice"] == handoffs.CANCEL
        finally:
            await daemon.mind.close()
            await daemon.decider.close()
            daemon.store.close()

    asyncio.run(scenario())
