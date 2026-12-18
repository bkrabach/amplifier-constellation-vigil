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
        "[Requested return rr-123] Due at 2026-12-18T18:00:00Z — "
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


def test_turn_tracks_agent_own_requested_return_schedule_call() -> None:
    turn = Turn()
    turn.tool({
        "title": "requested_return_schedule",
        "rawInput": {
            "tool": "requested_return_schedule",
            "arguments": {"requestId": "req-1", "afterSeconds": 120, "purpose": "Check build"},
        },
    })
    assert turn.own_follow_up is True
    assert turn.own_follow_up_after == 120.0


def test_probe_and_arm_wake_uses_amplifier_requested_return_schema(tmp_path: Path) -> None:
    m = _make_mind(tmp_path)
    server = {"name": "amplifier-canvas", "url": "http://127.0.0.1:49999/api/external-canvas/mcp"}
    m.servers["sess-1"] = [server]
    scene = surfaces.Scene(session="sess-1", surface="direct", place="direct", audience="owner")
    # Schedule a thought due in 4 seconds (should clamp to Amplifier's minDelaySeconds=10)
    m.memory.thought_add(scene, "followup", "Check status", mind.now() + 4.0, "here", None, None)

    recorded: list[tuple[str, dict[str, Any]]] = []

    async def fake_list_tools(_http: Any, _srv: dict[str, Any], timeout: float = 3.0) -> list[str]:
        return ["canvas_show", "requested_return_schedule", "requested_return_list"]

    async def fake_call_tool(_http: Any, _srv: dict[str, Any], name: str, args: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        recorded.append((name, args))
        return {"isError": False, "structuredContent": {"id": "rr-1", "status": "pending"}}

    async def run() -> bool:
        with patch.object(mind, "list_tools", AsyncMock(side_effect=fake_list_tools)), \
             patch.object(mind, "call_tool", AsyncMock(side_effect=fake_call_tool)):
            await m._probe_wake("sess-1", scene)
            return await m._arm_wake("sess-1", scene, None)

    armed = asyncio.run(run())
    assert armed is True
    assert len(recorded) == 1
    tool_name, args = recorded[0]
    assert tool_name == "requested_return_schedule"
    assert args["requestId"].startswith("vigil-wake-")
    assert args["afterSeconds"] >= 10
    assert "[vigil:wake:" in args["purpose"]
    assert "after_seconds" not in args
    assert "goal" not in args
