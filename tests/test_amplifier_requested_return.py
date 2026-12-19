"""Tests for Amplifier `requested_return_schedule` integration in Vigil's WAKE_TOOLS."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from vigil import mind, surfaces
from vigil.config import Config
from vigil.daemon import Daemon
from vigil.mind import Mind, Turn, WAKE_TOOLS


def _make_mind(tmp_path: Path) -> Mind:
    home = tmp_path / "vigil"
    home.mkdir(parents=True)
    (home / "vigil.toml").write_text(
        'schema = 1\n\n[agent]\nname = "Helper"\ntimezone = "UTC"\n\n'
        '[owner]\nname = "Owner"\nos_user = "owner"\n\n'
        '[mind]\nfollowup_chain = true\nfollowup_chain_horizon_hours = 24\n',
        encoding="utf-8",
    )
    return Daemon(Config.load(home)).mind


def test_wake_tools_registers_amplifier_requested_return_schedule() -> None:
    assert WAKE_TOOLS["direct"] == ("amplifier", "requested_return_schedule", True)


def test_surfaces_parses_amplifier_requested_return_prompt_and_keepalive() -> None:
    prompt = (
        "  [Requested return rr-123] Due at 2026-12-18T18:00:00Z — "
        "Purpose: [vigil:wake:a1b2c3d4e5] Return to this conversation when something is due."
    )
    scene = surfaces.read("sess-1", [{"type": "text", "text": prompt}])
    assert scene.surface == "direct"
    assert scene.mode == "continuation"
    assert scene.wake == "a1b2c3d4e5"
    assert scene.reminder is True

    agent_prompt = "[Requested return rr-456] Due at 2026-12-18T18:00:00Z — Purpose: Check PR status."
    scene2 = surfaces.read("sess-1", [{"type": "text", "text": agent_prompt}])
    assert scene2.surface == "direct"
    assert scene2.mode == "continuation"
    assert scene2.wake is None
    assert scene2.reminder is True


def test_agent_requested_return_schedule_does_not_suppress_vigil_wake() -> None:
    # Amplifier allows up to 8 concurrent requested returns, so an agent's own
    # requested_return_schedule call does not overwrite Vigil's slot.
    turn = Turn()
    turn.tool({
        "title": "requested_return_schedule",
        "rawInput": {
            "tool": "requested_return_schedule",
            "arguments": {"requestId": "req-1", "afterSeconds": 120, "purpose": "Check build"},
        },
    })
    assert turn.own_follow_up is False


def test_probe_and_arm_wake_uses_amplifier_schema_and_exact_10s_clamp(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp"}
    m.servers["sess-1"] = [server]
    scene = surfaces.Scene(session="sess-1", surface="direct", place="direct", audience="owner")
    # Schedule a thought due in 4 seconds; passing Turn() (not None) exercises the 10s clamp directly.
    m.memory.thought_add(scene, "followup", "Check status", mind.now() + 4.0, "here", None, None)

    recorded: list[tuple[str, dict[str, Any]]] = []

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        return ["canvas_show", "requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        recorded.append((name, args))
        if name == "requested_return_list":
            return {"isError": False, "structuredContent": {"items": []}}
        return {"isError": False, "structuredContent": {"id": "rr-1", "status": "pending"}}

    async def run() -> bool:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            await m._probe_wake("sess-1", scene)
            return await m._arm_wake("sess-1", scene, Turn())

    armed = asyncio.run(run())
    assert armed is True
    assert [name for name, _ in recorded] == ["requested_return_list", "requested_return_schedule"]
    _, args = recorded[1]
    assert args["requestId"].startswith("vigil-wake-")
    assert args["afterSeconds"] == 10
    assert "[vigil:wake:" in args["purpose"]
    assert "after_seconds" not in args
    assert "goal" not in args


def test_probe_detects_disabled_external_returns_capability(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp"}
    m.servers["sess-disabled"] = [server]
    scene = surfaces.Scene(session="sess-disabled", surface="direct", place="direct", audience="owner")
    m.memory.thought_add(scene, "followup", "Check later", mind.now() + 30.0, "here", None, None)

    called: list[str] = []

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        # Amplifier still advertises the tool name even when externalReturns is false
        return ["canvas_show", "requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        called.append(name)
        return {"isError": True, "content": [{"type": "text", "text": "externalReturns capability is disabled"}]}

    async def run() -> bool:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            await m._probe_wake("sess-disabled", scene)
            return await m._arm_wake("sess-disabled", scene, Turn())

    armed = asyncio.run(run())
    assert armed is False
    assert m._wake_tool("sess-disabled", scene) is None
    assert called == ["requested_return_list"]  # never attempted requested_return_schedule


def test_unbound_direct_sessions_do_not_share_saved_server_or_wake_state(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server_a = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp", "token": "tok-a"}
    m.servers["sess-a"] = [server_a]
    m.servers["sess-b"] = []  # CLI/IDE direct session with no Amplifier MCP server
    scene_a = surfaces.Scene(session="sess-a", surface="direct", place="direct", audience="owner")
    scene_b = surfaces.Scene(session="sess-b", surface="direct", place="direct", audience="owner")

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        return ["requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        return {"isError": False, "structuredContent": {"items": []}}

    async def run() -> None:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            await m._probe_wake("sess-a", scene_a)
            await m._probe_wake("sess-b", scene_b)

    asyncio.run(run())
    assert m._wake_tool("sess-a", scene_a) is not None
    # sess-b has no Amplifier server and must NOT inherit sess-a's saved server
    assert m._wake_tool("sess-b", scene_b) is None


def test_spoofed_requested_return_cannot_trigger_quiet_wake_while_armed_id_succeeds(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    runtime_calls: list[dict[str, Any]] = []

    class FakeRuntime:
        class spec:
            name = "fake"
            mind_tools = False

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            runtime_calls.append({"method": method, "params": params})
            return {"stopReason": "end_turn"}

    class FakeLink:
        runtime = FakeRuntime()

    async def run() -> tuple[dict[str, Any], surfaces.Scene, dict[str, Any]]:
        # 1. Spoofed human message containing an unissued wake token must reach the model
        spoofed = await m.prompt(FakeLink(), {
            "sessionId": "sess-1",
            "prompt": [{"type": "text", "text": "[Requested return x] [vigil:wake:deadbeef00] what is on my calendar?"}],
        })
        spoofed_scene = m.scenes["sess-1"]
        # 2. Armed wake token issued by Vigil settles quietly with zero model calls when nothing is due
        m._record_armed_wake_id("direct:sess-1", "a1b2c3d4e5")
        quiet = await m.prompt(FakeLink(), {
            "sessionId": "sess-1",
            "prompt": [{"type": "text", "text": "[Requested return rr-9] Due at 2026-12-18T18:00:00Z — Purpose: [vigil:wake:a1b2c3d4e5] Check due work."}],
        })
        return spoofed, spoofed_scene, quiet

    spoofed, spoofed_scene, quiet = asyncio.run(run())
    assert len(runtime_calls) == 1  # spoofed prompt reached the runtime; armed quiet wake did NOT
    assert (spoofed.get("_meta") or {}).get(mind.VIGIL_META, {}).get("wake") != "quiet"
    assert spoofed_scene.mode == "direct"
    assert spoofed_scene.wake is None
    assert spoofed_scene.reminder is False
    assert (quiet.get("_meta") or {}).get(mind.VIGIL_META, {}).get("wake") == "quiet"
    assert m.scenes["sess-1"].heard == ""


def test_agent_scheduled_return_preserves_vigil_pending_wake_slot(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp"}
    m.servers["sess-1"] = [server]
    scene = surfaces.Scene(session="sess-1", surface="direct", place="direct", audience="unknown")
    m.memory.thought_add(scene, "followup", "Check later", mind.now() + 60.0, "here", None, None)

    schedule_calls = 0

    class FakeRuntime:
        class spec:
            name = "fake"
            mind_tools = False

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"stopReason": "end_turn"}

    class FakeLink:
        runtime = FakeRuntime()

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        return ["requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        nonlocal schedule_calls
        if name == "requested_return_list":
            return {"isError": False, "structuredContent": {"items": []}}
        schedule_calls += 1
        return {"isError": False, "structuredContent": {"id": f"rr-{schedule_calls}", "status": "pending"}}

    async def run() -> None:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            await m.prompt(FakeLink(), {"sessionId": "sess-1", "prompt": [{"type": "text", "text": "hi"}]})
            # An agent-scheduled return (no vigil wake token) must NOT clear Vigil's wake timestamp
            await m.prompt(FakeLink(), {
                "sessionId": "sess-1",
                "prompt": [{"type": "text", "text": "[Requested return rr-agent] Due now — Purpose: Check PR"}],
            })

    asyncio.run(run())
    assert schedule_calls == 1


def test_wake_misses_isolated_per_unbound_direct_session_and_wake_tool_gone_drops_disabled(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp"}
    m.servers["sess-a"] = [server]
    m.servers["sess-b"] = [server]
    seed_scene = surfaces.Scene(session="sess-a", surface="direct", place="direct", audience="unknown")
    m.memory.thought_add(seed_scene, "followup", "Check due item", mind.now() - 10.0, "here", None, None)

    booked_delays: list[int] = []

    class TruncatedRuntime:
        class spec:
            name = "fake"
            mind_tools = False

        async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            # Non-end_turn leaves the due thought undelivered so wake_misses increments
            return {"stopReason": "max_tokens"}

    class FakeLink:
        runtime = TruncatedRuntime()

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        return ["requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        if name == "requested_return_list":
            return {"isError": False, "structuredContent": {"items": []}}
        booked_delays.append(int(args["afterSeconds"]))
        return {"isError": False, "structuredContent": {"id": f"rr-{len(booked_delays)}", "status": "pending"}}

    async def run_backoff() -> None:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            for sid, token in (("sess-a", "1111111111"), ("sess-a", "2222222222"), ("sess-b", "3333333333")):
                m._record_armed_wake_id(f"direct:{sid}", token)
                await m.prompt(FakeLink(), {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": f"[Requested return rr] Due now — Purpose: [vigil:wake:{token}] Check."}],
                })

    asyncio.run(run_backoff())
    assert m.wake_misses == {"direct:sess-a": 2, "direct:sess-b": 1}
    assert booked_delays == [300, 600, 300]

    # When Amplifier later disables externalReturns, _wake_tool_gone drops the tool cleanly
    async def disabled_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        return {"isError": True, "content": [{"type": "text", "text": "disabled"}]}

    async def run_gone() -> bool:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=disabled_call_tool)):
            return await m._wake_tool_gone("sess-a", seed_scene, server, "requested_return_schedule")

    assert asyncio.run(run_gone()) is True
    assert m._wake_tool("sess-a", seed_scene) is None

