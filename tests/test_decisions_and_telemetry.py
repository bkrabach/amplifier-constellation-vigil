"""Tests for unified `amplifier-lib-decisions` adapter and Context Intelligence telemetry."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from vigil import decisions
from vigil.config import Config, ContextIntelligenceTelemetryConfig
from vigil.daemon import Daemon
from vigil.decisions import Decider, DecisionRequest
from vigil.store import Store
from vigil.surfaces import Scene
from vigil.telemetry import (
    ContextIntelligenceForwarder,
    compute_idempotency_key,
    normalize_events_endpoint,
    redact_text,
    redact_value,
    safe_session_id,
)


async def _start_server(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def _write_config(tmp_path: Path, toml_text: str) -> Config:
    (tmp_path / "vigil.toml").write_text(toml_text, encoding="utf-8")
    return Config.load(tmp_path)


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _modes() -> list[bool]:
    return [False, True] if decisions.HAS_LIB_DECISIONS else [False]


async def _mock_decision_handler(request: web.Request) -> web.Response:
    body = await request.json()
    if request.path == "/v1/systemone":
        answers: dict[str, Any] = {}
        for name, spec in body["questions"].items():
            if spec["type"] == "noul":
                answers[name] = {"type": "noul", "noul": 0.85 if name != "e1" else 0.15}
            elif name == "effort":
                # Omit `confidence` to verify legacy SystemOne compatibility.
                answers[name] = {
                    "type": "choice", "choice": "high",
                    "probabilities": {"low": 0.05, "medium": 0.15, "high": 0.80},
                }
            elif name == "route":
                answers[name] = {
                    "type": "choice", "choice": "game",
                    "probabilities": {"game": 0.90, "call": 0.10}, "confidence": 0.90,
                }
            elif name == "finished":
                answers[name] = {
                    "type": "choice", "choice": "done",
                    "probabilities": {"done": 0.92, "continue": 0.05, "blocked": 0.03}, "confidence": 0.92,
                }
        return web.json_response(
            {
                "model": "jev-2026-04-01",
                "usage": {"input_tokens": 42, "output_tokens": 4, "total_tokens": 46},
                "answers": answers,
            },
            headers={"x-request-id": "req-sys1-001"},
        )
    if request.path == "/v1/decisions":
        return web.json_response(
            {
                "model": "oai-dec-2026",
                "usage": {"input_tokens": 30, "output_tokens": 2, "total_tokens": 32},
                "answers": [{
                    "name": "finished", "type": "choice", "choice": "continue",
                    "probabilities": [
                        {"value": "done", "probability": 0.1},
                        {"value": "continue", "probability": 0.8},
                        {"value": "blocked", "probability": 0.1},
                    ],
                }],
            },
            headers={"x-request-id": "req-oai-002"},
        )
    return web.Response(status=404, text="not found")


# ---- Decision adapter & amplifier-lib-decisions parity tests -------------------------


@pytest.mark.parametrize("use_lib", _modes())
def test_all_four_reflexes_and_parity_both_modes(tmp_path: Path, monkeypatch, use_lib: bool):
    """Exact parity across real amplifier-lib-decisions and fallback on success, legacy, refusal, malformed, timeout."""
    monkeypatch.setattr(decisions, "HAS_LIB_DECISIONS", use_lib)

    async def scenario() -> None:
        secret_val = "dec-" + "secret-" + "99887766"
        mode_state = {"kind": "normal"}

        async def handle(request: web.Request) -> web.Response:
            kind = mode_state["kind"]
            if kind == "normal":
                return await _mock_decision_handler(request)
            if kind == "legacy_and_conflicting":
                # Legacy omitted `type`, numeric-string probs, conflicting confidence, malformed confidence.
                return web.json_response({
                    "model": "jev-legacy",
                    "answers": {
                        "effort": {
                            "choice": "high",
                            "probabilities": {"low": "0.10", "medium": "0.35", "high": "0.55"},
                            "confidence": 0.99,
                        },
                        "recall": {"noul": "0.80"},
                    },
                })
            if kind == "malformed_confidence":
                return web.json_response({
                    "model": "jev-legacy",
                    "answers": {
                        "effort": {
                            "type": "choice", "choice": "high",
                            "probabilities": [
                                {"value": "low", "probability": "0.05"},
                                {"value": "medium", "probability": "0.15"},
                                {"value": "high", "probability": "0.80"},
                            ],
                            "confidence": 1.75,
                        },
                        "recall": {"type": "noul", "noul": 0.25},
                    },
                })
            if kind == "refusal":
                return web.json_response({
                    "model": "jev-refusal",
                    "answers": {
                        "effort": {"type": "refusal"},
                        "recall": {"type": "refusal"},
                    },
                })
            if kind == "malformed":
                return web.json_response({
                    "model": "jev-bad",
                    "answers": {
                        "effort": {"type": "bogus", "choice": "high", "probabilities": {"low": 0.1, "medium": 0.2, "high": 0.7}},
                        "recall": {"type": "noul", "noul": 0.5},
                    },
                })
            if kind == "extra_key":
                return web.json_response({
                    "model": "jev-extra",
                    "answers": {
                        "effort": {"type": "choice", "choice": "high", "probabilities": {"low": 0.1, "medium": 0.2, "high": 0.7}},
                        "recall": {"type": "noul", "noul": 0.5},
                        "unexpected": {"type": "noul", "noul": 0.5},
                    },
                })
            if kind == "timeout":
                await asyncio.sleep(0.6)
                return web.json_response({"answers": {}})
            return web.Response(status=500)

        runner, base_url = await _start_server(handle)
        try:
            home = tmp_path / f"home-{use_lib}"
            home.mkdir()
            config = _write_config(
                home,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "sys1"
provider = "system_one"
endpoint = "{base_url}/v1/systemone"
model = "jev-latest"
checkpoint = "ckpt-2026-a"
secret = "dec-key"
""",
            )
            config.write_secret("dec-key", secret_val)
            store = Store(home / "state.sqlite3")
            hooks: list[tuple[str, dict[str, Any]]] = []
            telemetry_events: list[tuple[str, dict[str, Any]]] = []

            class _SpyTelemetry:
                def emit_decision(self, **kwargs: Any) -> bool:
                    telemetry_events.append(("vigil:decision", kwargs))
                    return True

            decider = Decider(config, store, telemetry=_SpyTelemetry(), on_event=lambda n, p: hooks.append((n, p)))
            try:
                # 1. Normal decide() + all 4 reflexes
                req = DecisionRequest(
                    state={"latest_message": f"private note {secret_val}"},
                    questions=tuple(q.to_contract() for q in decisions.triage_questions()),
                    timeout_seconds=2.0,
                    allow_external_state=True,
                )
                result = await decider.decide("triage", req, session_id="s-1")
                assert result is not None
                assert result.reported_model == "jev-2026-04-01"
                assert result.checkpoint == "ckpt-2026-a"
                assert result.request_id == "req-sys1-001"
                assert result.usage == {"input_tokens": 42, "output_tokens": 4, "total_tokens": 46}
                assert result.answers["effort"].confidence is None  # synthesized confidence stripped
                effort_ans = decisions.Answer.from_contract(result.answers["effort"])
                assert effort_ans.value == "high" and effort_ans.confidence == 0.80 and effort_ans.reported_confidence is None

                routed = await decider.ask("voice_route", {"caller_said": "dig a tunnel"}, [decisions.GAME_TALK], session_id="s-2")
                assert routed is not None and routed["route"].value == "game" and routed["route"].confidence == 0.90

                salience = await decider.ask("salience", {"entries": [{"index": 0}, {"index": 1}]}, decisions.salience_questions(2), session_id="s-dream")
                assert salience is not None and salience["e0"].value == 0.85 and salience["e1"].value == 0.15

                fin = await decider.ask("finished", {"goal": "ship", "final_report": "shipped"}, [decisions.FINISHED], session_id="s-3")
                assert fin is not None and fin["finished"].value == "done" and fin["finished"].confidence == 0.92

                # In-process hooks received redacted lifecycle events; telemetry received ONE clean event per call.
                assert len([p for n, p in hooks if n == "decision:request"]) == 4
                assert len([p for n, p in hooks if n == "decision:response"]) == 4
                assert len(telemetry_events) == 4
                assert all(ev == "vigil:decision" for ev, _ in telemetry_events)
                serialized = json.dumps(hooks)
                assert secret_val not in serialized and "private note" not in serialized and "dig a tunnel" not in serialized

                # 2. Legacy omitted type + numeric strings + conflicting confidence (prefers probabilities[value])
                mode_state["kind"] = "legacy_and_conflicting"
                conflicting = await decider.ask("triage", {"latest_message": "plan"}, decisions.triage_questions())
                assert conflicting is not None
                assert conflicting["effort"].value == "high"
                assert conflicting["effort"].confidence == pytest.approx(0.55)
                assert conflicting["effort"].reported_confidence == pytest.approx(0.99)
                assert conflicting["recall"].value == pytest.approx(0.80)
                assert telemetry_events[-1][1]["answers"]["effort"]["confidence"] == pytest.approx(0.55)
                assert telemetry_events[-1][1]["answers"]["effort"]["reported_confidence"] == pytest.approx(0.99)

                # 3. Malformed / out-of-range provider confidence treated as absent (no invalidation / no cooldown)
                mode_state["kind"] = "malformed_confidence"
                malformed_conf = await decider.ask("triage", {"latest_message": "plan"}, decisions.triage_questions())
                assert malformed_conf is not None
                assert malformed_conf["effort"].value == "high"
                assert malformed_conf["effort"].confidence == pytest.approx(0.80)
                assert malformed_conf["effort"].reported_confidence is None
                assert "sys1" not in decider._cooldown

                # 4. Provider refusal does NOT trigger cooldown
                mode_state["kind"] = "refusal"
                refused = await decider.ask("triage", {"latest_message": "x"}, decisions.triage_questions())
                assert refused is not None
                assert refused["effort"].refused is True and refused["effort"].confidence == 0.0
                assert "sys1" not in decider._cooldown

                # 5. Malformed response type -> invalid + cooldown
                mode_state["kind"] = "malformed"
                assert await decider.ask("triage", {"latest_message": "x"}, decisions.triage_questions()) is None
                assert "sys1" in decider._cooldown

                # 6. Extra unexpected answer key -> invalid envelope + cooldown
                decider._cooldown.clear()
                mode_state["kind"] = "extra_key"
                assert await decider.ask("triage", {"latest_message": "x"}, decisions.triage_questions()) is None
                assert "sys1" in decider._cooldown

                # 7. Timeout -> unavailable + cooldown
                decider._cooldown.clear()
                mode_state["kind"] = "timeout"
                assert await decider.ask("triage", {"latest_message": "x"}, decisions.triage_questions(), timeout=0.1) is None
                assert "sys1" in decider._cooldown
                last_row = store.one("SELECT ok, error FROM decisions ORDER BY id DESC LIMIT 1")
                assert last_row is not None and last_row["ok"] == 0 and last_row["error"] == "timeout"
            finally:
                await decider.close()
                store.close()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("use_lib", _modes())
def test_fail_open_blank_model_and_recursion_error_both_modes(tmp_path: Path, monkeypatch, use_lib: bool):
    """Blank model ValueError and deeply nested JSON RecursionError never crash turns; log, cool down, fall back."""
    monkeypatch.setattr(decisions, "HAS_LIB_DECISIONS", use_lib)

    async def scenario() -> None:
        deep_json_response = '{"a":' * 10000 + "1" + "}" * 10000

        async def handle(request: web.Request) -> web.Response:
            if request.path == "/deep":
                return web.Response(text=deep_json_response, content_type="application/json")
            return web.json_response({
                "model": "ok-model",
                "answers": {"route": {"type": "choice", "choice": "call", "probabilities": {"game": 0.1, "call": 0.9}, "confidence": 0.9}},
            })

        runner, base_url = await _start_server(handle)
        try:
            # 1. Blank model falls through to healthy backup without raising ValueError.
            cfg = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "blank-model"
provider = "system_one"
endpoint = "{base_url}/ok"
model = "   "
auth = "none"
[[decisions.backends]]
name = "healthy"
provider = "system_one"
endpoint = "{base_url}/ok"
model = "jev-ok"
auth = "none"
""",
            )
            store = Store(tmp_path / "state.sqlite3")
            decider = Decider(cfg, store)
            try:
                ans = await decider.ask("voice_route", {"caller_said": "hi"}, [decisions.GAME_TALK])
                assert ans is not None and ans["route"].value == "call"
                assert "blank-model" in decider._cooldown
                rows = store.q("SELECT backend, ok, error FROM decisions ORDER BY id")
                assert rows[0]["backend"] == "blank-model" and rows[0]["ok"] == 0 and rows[0]["error"] == "backend_error:ValueError"
                assert rows[1]["backend"] == "healthy" and rows[1]["ok"] == 1
            finally:
                await decider.close()
                store.close()

            # 2. Deeply nested request state (json.dumps RecursionError) -> fail-open None + cooldown.
            deep_state: dict[str, Any] = {}
            cur = deep_state
            for _ in range(1500):
                nxt: dict[str, Any] = {}
                cur["n"] = nxt
                cur = nxt
            cfg_deep = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "deep-resp"
provider = "system_one"
endpoint = "{base_url}/deep"
model = "jev-ok"
auth = "none"
""",
            )
            store2 = Store(tmp_path / "state2.sqlite3")
            decider2 = Decider(cfg_deep, store2)
            try:
                assert await decider2.ask("voice_route", deep_state, [decisions.GAME_TALK]) is None
                assert "deep-resp" in decider2._cooldown
                # 3. Deeply nested response JSON (json.loads RecursionError) -> fail-open None + cooldown.
                decider2._cooldown.clear()
                assert await decider2.ask("voice_route", {"caller_said": "normal"}, [decisions.GAME_TALK]) is None
                assert "deep-resp" in decider2._cooldown
                last_row = store2.one("SELECT ok, error FROM decisions ORDER BY id DESC LIMIT 1")
                assert last_row is not None and last_row["ok"] == 0 and last_row["error"] == "response_shape"
            finally:
                await decider2.close()
                store2.close()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


@pytest.mark.parametrize("use_lib", _modes())
def test_real_reflex_thresholds_in_mind_both_modes(tmp_path: Path, monkeypatch, use_lib: bool):
    """Real Mind reflexes (_triage, _voice_to_game, dream salience, Home finished) respect probability-mass thresholds."""
    monkeypatch.setattr(decisions, "HAS_LIB_DECISIONS", use_lib)

    async def scenario() -> None:
        state_ctrl = {"triage_high_prob": 0.45, "route_game_prob": 0.55, "finished_continue_prob": 0.50}

        async def handle(request: web.Request) -> web.Response:
            body = await request.json()
            qs = body["questions"]
            if "effort" in qs:
                p_high = state_ctrl["triage_high_prob"]
                p_med = round(1.0 - p_high - 0.10, 4)
                return web.json_response({
                    "model": "jev-test",
                    "answers": {
                        "effort": {
                            "type": "choice", "choice": "high",
                            "probabilities": {"low": 0.10, "medium": p_med, "high": p_high},
                            "confidence": 0.99,  # intentionally conflicting!
                        },
                        "recall": {"type": "noul", "noul": 0.70},
                    },
                })
            if "route" in qs:
                p_game = state_ctrl["route_game_prob"]
                return web.json_response({
                    "model": "jev-test",
                    "answers": {
                        "route": {
                            "type": "choice", "choice": "game",
                            "probabilities": {"game": p_game, "call": round(1.0 - p_game, 4)},
                            "confidence": 0.98,  # intentionally conflicting!
                        },
                    },
                })
            if "e0" in qs:
                return web.json_response({
                    "model": "jev-test",
                    "answers": {
                        "e0": {"noul": "0.85"},
                        "e1": {"noul": "0.20"},
                    },
                })
            if "finished" in qs:
                p_cont = state_ctrl["finished_continue_prob"]
                return web.json_response({
                    "model": "jev-test",
                    "answers": {
                        "finished": {
                            "type": "choice", "choice": "continue",
                            "probabilities": {"done": 0.20, "continue": p_cont, "blocked": round(0.80 - p_cont, 4)},
                            "confidence": 0.97,  # intentionally conflicting!
                        },
                    },
                })
            return web.Response(status=404)

        runner, base_url = await _start_server(handle)
        try:
            home = tmp_path / f"mind-{use_lib}"
            home.mkdir()
            config = _write_config(
                home,
                f"""
[agent]
name = "Tron"
[owner]
name = "Ada"
os_user = "ada"
[[decisions.backends]]
name = "sys1"
provider = "system_one"
endpoint = "{base_url}/v1/systemone"
model = "jev-latest"
auth = "none"
[telemetry.context_intelligence]
enabled = true
endpoint = "http://127.0.0.1:1"
source_name = "amplifier-ring"
""",
            )
            daemon = Daemon(config)
            try:
                scene = Scene(session="s-triage", surface="slack", place="slack:T1:C1", audience="owner", mode="direct", heard="Please investigate this subtle distributed race condition in detail.")
                # 1. _triage: prob 0.45 < 0.55 MUST fall back to "medium" despite reported confidence=0.99
                effort, wants_recall = await daemon.mind._triage(scene)
                assert effort == "medium" and wants_recall is True
                state_ctrl["triage_high_prob"] = 0.70
                effort2, _ = await daemon.mind._triage(scene)
                assert effort2 == "high"

                # 2. _voice_to_game: prob 0.55 < 0.65 MUST NOT route despite reported confidence=0.98
                voice_scene = Scene(session="s-voice", surface="companion", place="voice:1", audience="owner", mode="voice", heard="Let us talk about architecture")
                assert await daemon.mind._voice_to_game(None, "s-voice", voice_scene, {}, {}) is None

                # 3. dream (salience): numeric-string noul scores entries and uses agent-prefixed session ID
                daemon.memory.journal_add(
                    Scene(session="s1", surface="slack", place="slack:T1:C1", audience="owner", mode="direct", heard="Remember the release window is Tuesday"),
                    "Noted.", "", "end_turn",
                )
                daemon.memory.journal_add(
                    Scene(session="s2", surface="slack", place="slack:T1:C1", audience="owner", mode="direct", heard="ok cool"),
                    "Sure.", "", "end_turn",
                )

                async def _noop_run(*_args, **_kwargs):
                    return "", "end_turn"

                with monkeypatch.context() as mp:
                    mp.setattr(daemon.mind.home, "run", _noop_run)
                    dream_res = await daemon.mind.dream()
                assert dream_res == {"entries": 2, "kept": 1}
                dream_events = [e for e in daemon.telemetry._queue if e["event"] == "vigil:decision" and e["data"]["reflex"] == "salience"]
                assert len(dream_events) == 1
                assert dream_events[0]["data"]["session_id"] == "amplifier-ring-tron-dream"

                # 4. Home._run (finished): prob 0.50 < 0.60 stops after 1 turn despite confidence=0.97; prob 0.70 continues!
                prompts_sent: list[str] = []

                class _FakeProc:
                    alive = True
                    spec = type("S", (), {"cwd": str(home), "mind_tools": False})()
                    initialize_result: dict[str, Any] = {}

                    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                        if method == "session/new":
                            return {"sessionId": "bg-1"}
                        if method == "session/prompt":
                            prompts_sent.append(params["prompt"][0]["text"])
                            return {"stopReason": "end_turn"}
                        return {}

                async def _fake_runtime(_name: str):
                    return _FakeProc()

                monkeypatch.setattr(daemon.mind.home, "_runtime", _fake_runtime)
                bg_scene = Scene(session="bg", surface="background", place="slack:T1:C1", audience="owner")
                await daemon.mind.home.run(bg_scene, "goal text", "native", check_finished="finish all steps")
                assert len(prompts_sent) == 1

                prompts_sent.clear()
                state_ctrl["finished_continue_prob"] = 0.70
                await daemon.mind.home.run(bg_scene, "goal text", "native", check_finished="finish all steps")
                assert len(prompts_sent) == 3  # 1 initial + 2 continuations max
            finally:
                await daemon.telemetry.close()
                await daemon.decider.close()
                daemon.store.close()
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_openai_decisions_backend_contract_and_hooks(tmp_path: Path):
    async def run() -> None:
        mode = {"kind": "normal"}

        async def handle(request: web.Request) -> web.Response:
            if mode["kind"] == "normal":
                return await _mock_decision_handler(request)
            if mode["kind"] == "no_probs_fallback":
                return web.json_response({
                    "model": "oai-dec-2026",
                    "answers": [{"name": "finished", "type": "choice", "choice": "done", "confidence": 0.77}],
                })
            return web.json_response({
                "model": "oai-dec-2026",
                "answers": [{
                    "name": "finished", "type": "choice", "choice": "continue",
                    "probabilities": [
                        {"value": "done", "probability": "0.20"},
                        {"value": "continue", "probability": "0.55"},
                        {"value": "blocked", "probability": "0.25"},
                    ],
                    "confidence": 0.99,
                }],
            })

        runner, base_url = await _start_server(handle)
        try:
            cfg = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "oai"
provider = "openai_decisions"
endpoint = "{base_url}/v1/decisions"
model = "gpt-6-luna"
auth = "none"
""",
            )
            hooks: list[tuple[str, dict[str, Any]]] = []
            decider = Decider(cfg, on_event=lambda n, p: hooks.append((n, p)))
            try:
                req = DecisionRequest(
                    state={"goal": "x", "final_report": "more left"},
                    questions=(decisions.FINISHED.to_contract(),),
                    timeout_seconds=2.0,
                    allow_external_state=True,
                )
                res = await decider.decide("finished", req)
                assert res is not None
                assert res.reported_model == "oai-dec-2026" and res.request_id == "req-oai-002"
                assert decisions.Answer.from_contract(res.answers["finished"]).confidence == pytest.approx(0.8)
                assert [n for n, _ in hooks] == ["decision:request", "decision:response"]

                # Fallback to reported_confidence when probabilities omitted
                mode["kind"] = "no_probs_fallback"
                ans2 = await decider.ask("finished", {"goal": "x"}, [decisions.FINISHED])
                assert ans2 is not None and ans2["finished"].confidence == pytest.approx(0.77)

                # Prefer probabilities[value] over conflicting reported_confidence
                mode["kind"] = "conflict"
                ans3 = await decider.ask("finished", {"goal": "x"}, [decisions.FINISHED])
                assert ans3 is not None and ans3["finished"].confidence == pytest.approx(0.55)
                assert ans3["finished"].reported_confidence == pytest.approx(0.99)
            finally:
                await decider.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_decision_failover_redaction_and_external_state_gate(tmp_path: Path):
    """Failed backends cool down with redacted reasons, fall through to backup, and honor allow_external_state."""

    async def run() -> None:
        calls: list[str] = []
        leaked_body = "provider-internal-error-with-Bearer-secret999"

        async def handle(request: web.Request) -> web.Response:
            calls.append(request.path)
            if request.path == "/bad":
                return web.Response(status=500, text=leaked_body)
            return web.json_response({
                "model": "backup-model",
                "answers": {"route": {"type": "choice", "choice": "call", "probabilities": {"game": 0.1, "call": 0.9}, "confidence": 0.9}},
            })

        runner, base_url = await _start_server(handle)
        try:
            config = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "primary"
provider = "system_one"
endpoint = "{base_url}/bad"
model = "m-primary"
auth = "none"
[[decisions.backends]]
name = "backup"
provider = "system_one"
endpoint = "{base_url}/ok"
model = "m-backup"
auth = "none"
""",
            )
            store = Store(tmp_path / "state.sqlite3")
            decider = Decider(config, store)
            try:
                denied_req = DecisionRequest(state={"x": 1}, questions=(decisions.GAME_TALK.to_contract(),), allow_external_state=False)
                assert await decider.decide("voice_route", denied_req) is None
                assert calls == []

                answers = await decider.ask("voice_route", {"caller_said": "hello"}, [decisions.GAME_TALK])
                assert answers is not None and answers["route"].value == "call" and calls == ["/bad", "/ok"]

                rows = store.q("SELECT backend, ok, error FROM decisions ORDER BY id")
                assert rows[0]["backend"] == "primary" and rows[0]["ok"] == 0 and rows[0]["error"] == "http_500"
                assert leaked_body not in (rows[0]["error"] or "")
                assert rows[1]["backend"] == "backup" and rows[1]["ok"] == 1

                # Primary stays cooled down on immediate retry.
                answers2 = await decider.ask("voice_route", {"caller_said": "hello again"}, [decisions.GAME_TALK])
                assert answers2 is not None and calls == ["/bad", "/ok", "/ok"]
            finally:
                await decider.close()
                store.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_decision_hook_can_deny_request(tmp_path: Path):
    async def run() -> None:
        hit = False

        async def handle(_request: web.Request) -> web.Response:
            nonlocal hit
            hit = True
            return web.json_response({"answers": {}})

        runner, base_url = await _start_server(handle)
        try:
            config = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[[decisions.backends]]
name = "sys1"
provider = "system_one"
endpoint = "{base_url}/v1/systemone"
model = "jev"
auth = "none"
""",
            )
            store = Store(tmp_path / "state.sqlite3")
            decider = Decider(config, store, on_event=lambda name, _p: "deny" if name == "decision:request" else "continue")
            try:
                assert await decider.ask("voice_route", {"caller_said": "hi"}, [decisions.GAME_TALK]) is None
                assert hit is False
                row = store.one("SELECT ok, error FROM decisions ORDER BY id DESC LIMIT 1")
                assert row is not None and row["ok"] == 0 and row["error"] == "host_denied"
            finally:
                await decider.close()
                store.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


# ---- Context Intelligence telemetry forwarder tests ----------------------------------


def test_telemetry_disabled_by_default_is_noop(tmp_path: Path):
    config = _write_config(tmp_path, '[agent]\nname = "Polaris"\n')
    fwd = ContextIntelligenceForwarder.from_config(config)
    assert fwd.enabled is False and fwd.include_content is False
    assert fwd.emit("vigil:turn_completed", {"status": "done"}) is False
    assert fwd.queued_count == 0 and fwd.enqueued_count == 0
    fwd.start()
    assert fwd._worker_task is None
    assert asyncio.run(fwd.flush()) == 0
    asyncio.run(fwd.close())


def test_telemetry_fail_open_init_http_token_guard_and_private_token_file(tmp_path: Path, caplog):
    """Malformed URLs never crash startup; plain HTTP + bearer to non-loopback is refused; token_file requires private perms."""
    for bad_url in (
        "http://[::1",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:notaport",
        "https://user:pw@example.com",
        "ftp://127.0.0.1:8000",
    ):
        assert normalize_events_endpoint(bad_url) is None
        fwd = ContextIntelligenceForwarder(
            ContextIntelligenceTelemetryConfig(enabled=True, endpoint=bad_url),
            agent_name="Polaris",
        )
        assert fwd.enabled is False

    # Daemon startup with malformed endpoint succeeds with telemetry disabled.
    bad_cfg = _write_config(
        tmp_path,
        """
[agent]
name = "Polaris"
[telemetry.context_intelligence]
enabled = true
endpoint = "http://[::1"
""",
    )
    daemon = Daemon(bad_cfg)
    try:
        assert daemon.telemetry.enabled is False
    finally:
        asyncio.run(daemon.telemetry.close())
        asyncio.run(daemon.decider.close())
        daemon.store.close()

    # Plain HTTP + bearer token to non-loopback host is rejected; HTTPS or loopback is allowed.
    tok = "ci-tok-" + "9988776655"
    with caplog.at_level(logging.WARNING, logger="vigil.telemetry"):
        remote_http = ContextIntelligenceForwarder(
            ContextIntelligenceTelemetryConfig(enabled=True, endpoint="http://ci.example.com:8000"),
            token=tok,
        )
    assert remote_http.enabled is False
    assert any("plain HTTP" in r.message for r in caplog.records)
    assert tok not in " ".join(r.message for r in caplog.records)

    remote_https = ContextIntelligenceForwarder(
        ContextIntelligenceTelemetryConfig(enabled=True, endpoint="https://ci.example.com:8000"),
        token=tok,
    )
    assert remote_https.enabled is True
    loopback_http = ContextIntelligenceForwarder(
        ContextIntelligenceTelemetryConfig(enabled=True, endpoint="http://localhost:8000"),
        token=tok,
    )
    assert loopback_http.enabled is True

    # token_file enforces private_file_readable (POSIX 0600, non-symlink).
    if sys.platform != "win32":
        open_file = tmp_path / "open-token.txt"
        open_file.write_text("leaked-token-123456\n", encoding="utf-8")
        os.chmod(open_file, 0o644)
        cfg_open = _write_config(
            tmp_path,
            f"""
[agent]
name = "Polaris"
[telemetry.context_intelligence]
enabled = true
endpoint = "http://127.0.0.1:8000"
token_file = "{open_file}"
""",
        )
        fwd_open = ContextIntelligenceForwarder.from_config(cfg_open)
        assert fwd_open._token is None

        os.chmod(open_file, 0o600)
        fwd_priv = ContextIntelligenceForwarder.from_config(cfg_open)
        assert fwd_priv._token == "leaked-token-123456"


def test_telemetry_secret_redaction_no_false_positives_and_comprehensive_coverage():
    synth_bearer = "tok_" + "demo_" + "0123456789abcdef"
    synth_gh = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0"
    synth_sk = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQr"
    synth_xoxe = "xoxe-" + "1-" + "AbCdEfGhIjKlMnOpQr"
    synth_jwt = "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3OCJ9" + "." + "signatureValue12345"
    synth_pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEfakeBodyLine\n-----END " + "RSA PRIVATE KEY-----"

    # Zero false positives on ordinary words!
    benign = "Topics: skateboarding-competition-2026, ghost-in-the-shell-1995, skype-conference-room-42, ghoul_hunter_12345678."
    assert redact_text(benign) == benign

    payload = {
        "authorization": f"Bearer {synth_bearer}",
        "api_key": "raw-api-key-val",
        "secret_key": "raw-secret-key-val",
        "auth": "raw-auth-val",
        "passphrase": "raw-passphrase-val",
        "accessToken": "raw-camel-access-val",
        "author": "Ada",
        "usage": {"input_tokens": 120, "output_tokens": 15, "total_tokens": 135},
        "note": (
            f"Header Authorization: Bearer {synth_bearer}; "
            f"url https://alice:pass123@example.com/path?token=qtok987&access_token=qacc654; "
            f'password="my secret pass" secret_key=unquotedVal123 {synth_gh} {synth_sk} {synth_xoxe} {synth_jwt}\n'
            f"{synth_pem}"
        ),
        "nested": [{"client_secret": "shh", "status": "ok"}],
    }
    redacted = redact_value(payload, extra_secrets=(synth_bearer,))
    for key in ("authorization", "api_key", "secret_key", "auth", "passphrase", "accessToken"):
        assert redacted[key] == "[REDACTED]"
    assert redacted["author"] == "Ada"
    assert redacted["usage"] == {"input_tokens": 120, "output_tokens": 15, "total_tokens": 135}
    note = redacted["note"]
    for leaked in (synth_bearer, synth_gh, synth_sk, synth_xoxe, synth_jwt, "pass123", "qtok987", "qacc654", "my secret pass", "unquotedVal123", "MIIEfakeBodyLine"):
        assert leaked not in note
    assert "https://[REDACTED]@example.com/path?token=[REDACTED]&access_token=[REDACTED]" in note
    assert redacted["nested"][0] == {"client_secret": "[REDACTED]", "status": "ok"}

    assert safe_session_id("../bad/path\x00id") == "..-bad-path-id"
    assert safe_session_id("..", fallback="vigil-fallback") == "vigil-fallback"
    assert len(safe_session_id("x" * 400).encode("utf-8")) <= 180
    assert normalize_events_endpoint("http://127.0.0.1:8000") == "http://127.0.0.1:8000/events"
    assert normalize_events_endpoint("http://127.0.0.1:8000/events/") == "http://127.0.0.1:8000/events"


def test_telemetry_redact_text_redos_regression_and_quoted_escapes():
    """Adversarial unterminated quoted strings and 128 KB repeated PEM headers stay linear, fast, and redacted."""
    adversarial_quoted = "token='" + r"\a" * 40
    t0 = time.monotonic()
    res_quoted = redact_text(adversarial_quoted)
    elapsed_quoted = time.monotonic() - t0
    assert elapsed_quoted < 0.1
    assert res_quoted == "token='[REDACTED]"

    # Unterminated escape-heavy input even longer than the 4096 cap remains O(n) and redacts cleanly.
    long_adversarial_quoted = "token='" + r"\a" * 5000
    t_long = time.monotonic()
    res_long_quoted = redact_text(long_adversarial_quoted)
    assert (time.monotonic() - t_long) < 0.1
    assert res_long_quoted == "token='[REDACTED]..."

    pem_header = "-----BEGIN " + "RSA PRIVATE KEY-----\n"
    adversarial_pem = pem_header * ((128 * 1024) // len(pem_header) + 1)
    assert len(adversarial_pem) >= 128 * 1024
    t1 = time.monotonic()
    res_pem = redact_text(adversarial_pem)
    elapsed_pem = time.monotonic() - t1
    assert elapsed_pem < 0.1
    assert "[REDACTED]" in res_pem and "PRIVATE KEY" not in res_pem

    # Normal quoted credentials (including escaped quotes) still redact cleanly.
    normal = r"""password="my \"quoted\" secret" token='can\'t-leak' api_key="plain-val" """
    redacted = redact_text(normal)
    assert redacted == """password="[REDACTED]" token='[REDACTED]' api_key="[REDACTED]" """


def test_telemetry_redact_text_truncation_boundary_zero_leak_and_no_false_positives():
    """Secrets crossing the 4096-char cut or upstream clip() leak 0 chars even after earlier redactions shrink the prefix."""
    from vigil.memory import clip
    from vigil.telemetry import _MAX_REDACT_INPUT_CHARS

    secret = "S3cr3tValue-" + "ZXCVBNM-" + "0123456789-" + "hunter2"
    pem_prefix = (
        "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        + ("QUJD" * 16 + "\n") * 48
        + "-----END " + "RSA PRIVATE KEY-----\n"
    )
    jwt_prefix = ("eyJ" + "a" * 700 + ".eyJ" + "b" * 900 + "." + "c" * 340 + " ") * 2

    def build_boundary_text(prefix: str, tail: str, secret_marker: str, cut_inside: int) -> str:
        kept_tail = tail.index(secret_marker) + len(secret_marker) - cut_inside
        pad_len = _MAX_REDACT_INPUT_CHARS - len(prefix) - kept_tail
        assert pad_len >= 0
        return prefix + ("x " * (pad_len // 2)) + (" " * (pad_len % 2)) + tail + " trailing text"

    cases = [
        ("quoted_password_before_close", f'password="{secret}"', secret, 0, ()),
        ("json_client_secret_before_close", f'"client_secret": "{secret}"', secret, 0, ()),
        ("quoted_token_mid_secret", f"token='{secret}'", secret, 10, ()),
        ("quoted_escaped_backslash_cut", f"token='{secret}\\\\'", f"{secret}\\", 0, ()),
        ("url_userinfo_before_at", f"https://deploy:{secret}@host.example/x", secret, 0, ()),
        ("url_userinfo_all_digits", "https://deploy:987654321@host.example/x", "987654321", 5, ()),
        ("extra_secret_mid_straddle", f"note {secret} end", secret, 4, (secret,)),
        ("extra_secret_single_char_straddle", f"note {secret} end", secret, len(secret) - 1, (secret,)),
        ("bearer_short_prefix", f"Bearer {secret}", secret, len(secret) - 4, ()),
        ("basic_short_prefix", f"Basic {secret}", secret, len(secret) - 4, ()),
        ("jwt_prefix", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.sig", "eyJhbGciOiJIUzI1NiJ9", 8, ()),
        ("sk_prefix", "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQr", "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQr", 14, ()),
        ("ghp_prefix", "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0", "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0", 14, ()),
    ]

    for prefix in (pem_prefix, jwt_prefix, ""):
        for _label, tail, marker, cut_inside, extra in cases:
            raw = build_boundary_text(prefix, tail, marker, cut_inside)
            out = redact_text(raw, extra_secrets=extra)
            kept_secret = marker[: len(marker) - cut_inside]
            assert kept_secret not in out
            # For secrets > 4 chars kept, verify not even a 4-char prefix survived in the output.
            if len(kept_secret) >= 4:
                assert kept_secret[:4] not in out
            # Verify single-char extra_secret straddle leaked 0 characters after "note ".
            if extra and cut_inside == len(secret) - 1 and prefix:
                assert out.endswith("note [REDACTED]...")

    # Upstream memory.clip() (500-char cap with ellipsis) also redacts incomplete quoted/URL/token/extra_secrets tails.
    for tail, extra in (
        (f'password="{secret} and more words"', ()),
        (f"https://deploy:{secret}xxxxxxxx@host/x", ()),
        (f"note {secret}xxxxxxxx", (secret,)),
        ("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.sig", ()),
    ):
        marker = secret if secret in tail else "eyJhbGciOiJIUzI1NiJ9"
        pad = 499 - tail.index(marker) - len(marker)
        clipped = clip(("word " * 200)[: pad - 1].rstrip().ljust(pad - 1, "z") + " " + tail, 500)
        redacted_clipped = redact_text(clipped, extra_secrets=extra)
        assert marker not in redacted_clipped
        assert marker[:6] not in redacted_clipped

    # Zero false positives on benign URLs with ports, IPv6 literals, and ordinary English words.
    for benign in (
        "connect to http://127.0.0.1:8000",
        "endpoint https://ci.example.com:8443",
        "ipv6 http://[::1]:8000",
        "This is basic math",
        "traveling to ASIA",
        "standard bearer of good news",
    ):
        assert redact_text(benign) == benign


def test_telemetry_redact_text_clipped_prefixes_prefixed_keys_non_http_urls_and_linear_time():
    """Clipped ASIA/Bearer/Basic, prefixed cred keys, non-HTTP URL userinfo redact cleanly in linear O(n) time."""
    from vigil.memory import clip

    # 1. Clipped ASIA + short Bearer/Basic before unicode or ASCII ellipsis.
    synth_asia_prefix = "AS" + "IA" + "ZP83" + "B7GP" + "VD46MV9"
    synth_short_tok = "qJw" + "hroz"
    synth_tiny_tok = "qJ" + "w"
    synth_basic_tok = "dXNl" + "cjp"

    assert redact_text(f"{synth_asia_prefix}\u2026") == "[REDACTED]\u2026"
    assert redact_text(f"{synth_asia_prefix}...") == "[REDACTED]..."
    assert redact_text(f"Bearer {synth_short_tok}\u2026") == "Bearer [REDACTED]\u2026"
    assert redact_text(f"Bearer {synth_short_tok}...") == "Bearer [REDACTED]"
    assert redact_text(f"Bearer {synth_tiny_tok}...") == "Bearer [REDACTED]..."
    assert redact_text(f"Basic {synth_basic_tok}\u2026") == "Basic [REDACTED]\u2026"
    assert redact_text(f"Basic {synth_tiny_tok}...") == "Basic [REDACTED]..."

    # Upstream clip() ending in clipped ASIA or short Bearer leaks 0 secret chars.
    for tail, marker in (
        (f"aws {synth_asia_prefix}XYZZ", synth_asia_prefix[:8]),
        (f"hdr Bearer {synth_short_tok}99999", synth_short_tok[:4]),
    ):
        pad = 499 - len(tail) + 4
        clipped = clip(("w " * 260)[:pad] + tail, 500)
        out_clipped = redact_text(clipped)
        assert marker not in out_clipped
        assert "[REDACTED]" in out_clipped

    # 2. Prefixed credential names in free text, quoted values, query strings, and dicts.
    v1 = "val_" + "db_" + "987654"
    v2 = "val_" + "gh_" + "abcdef"
    v3 = "val_" + "slk_" + "112233"
    v4 = "val_" + "oai_" + "445566"
    v5 = "val_" + "my_" + "778899"
    v6 = "val_" + "ses_" + "aabbcc"
    v7 = "val_" + "djg_" + "ddeeff"
    v8 = "val_" + "upw_" + "001122"
    v9 = "val_" + "stk_" + "334455"
    v10 = "val_" + "pk_" + "667788"
    v11 = "val_" + "crd_" + "990011"
    v12 = "val_" + "pwd_" + "223344"
    v13 = "val_" + "sak_" + "556677"

    prefixed_line = (
        f"DB_PASSWORD={v1} GITHUB_TOKEN={v2} SLACK_BOT_TOKEN={v3} OPENAI_API_KEY={v4} "
        f"my_secret={v5} session_token={v6} DJANGO_SECRET_KEY='{v7}' "
        f"userPassword={v8} sessionToken={v9} SSH_PRIVATE_KEY=\"{v10}\" "
        f"aws_credentials={v11} db_pwd={v12} AWS_SECRET_ACCESS_KEY={v13} "
        f"https://api.example.com/v1?github_token={v2}&openai_api_key={v4}"
    )
    redacted_prefixed = redact_text(prefixed_line)
    for leaked in (v1, v2, v3, v4, v5, v6, v7, v8, v9, v10, v11, v12, v13):
        assert leaked not in redacted_prefixed
    assert "DB_PASSWORD=[REDACTED]" in redacted_prefixed
    assert "DJANGO_SECRET_KEY='[REDACTED]'" in redacted_prefixed
    assert 'SSH_PRIVATE_KEY="[REDACTED]"' in redacted_prefixed
    assert "userPassword=[REDACTED]" in redacted_prefixed
    assert "sessionToken=[REDACTED]" in redacted_prefixed
    assert "AWS_SECRET_ACCESS_KEY=[REDACTED]" in redacted_prefixed
    assert "?github_token=[REDACTED]&openai_api_key=[REDACTED]" in redacted_prefixed

    redacted_dict = redact_value({"AWS_SECRET_ACCESS_KEY": v13, "db_pwd": v12, "userPassword": v8, "author": "Ada"})
    assert redacted_dict == {"AWS_SECRET_ACCESS_KEY": "[REDACTED]", "db_pwd": "[REDACTED]", "userPassword": "[REDACTED]", "author": "Ada"}

    # Benign assignments with non-secret names remain untouched.
    benign_assignments = (
        'input_tokens=120 output_tokens=15 max_tokens=4096 token_count=42 '
        'author="Ada" auth_mode="none" authenticated=true password_policy=strict'
    )
    assert redact_text(benign_assignments) == benign_assignments

    # 3. Non-HTTP URL userinfo (including empty-username redis://:pw@host and unterminated tails).
    pw = "pw_" + "db_" + "s3cr3t"
    digits_five = "12" + "345"
    digits_short = "98" + "76"
    assert redact_text(f"postgresql://admin:{pw}@db.internal:5432/app") == "postgresql://[REDACTED]@db.internal:5432/app"
    assert redact_text(f"redis://:{pw}@cache.internal:6379/0") == "redis://[REDACTED]@cache.internal:6379/0"
    assert redact_text(f"mongodb+srv://u:{pw}@cluster0.example.net/db") == "mongodb+srv://[REDACTED]@cluster0.example.net/db"
    assert redact_text(f"amqps://u:{pw}@broker.internal/vhost") == "amqps://[REDACTED]@broker.internal/vhost"
    assert redact_text(f"postgresql://admin:{pw}") == "postgresql://[REDACTED]"
    assert redact_text(f"redis://:{pw}") == "redis://[REDACTED]"
    assert redact_text(f"redis://:{digits_five}") == "redis://[REDACTED]"
    assert redact_text(f"postgresql://admin:{digits_short}\u2026") == "postgresql://[REDACTED]"
    assert redact_text(f"redis://:{digits_short}...") == "redis://[REDACTED]"

    # Benign non-HTTP URLs (host:port, IPv6 literals, mailto) are preserved.
    for benign_url in (
        "postgresql://db.internal:5432/app",
        "postgresql://db.internal:5432",
        "redis://cache.internal:6379",
        "redis://[::1]:6379",
        "postgresql://[2001:db8::1]:5432",
        "amqps://broker.internal:5671/vhost",
        "mailto:alice@example.com",
    ):
        assert redact_text(benign_url) == benign_url

    # 4. Strictly linear O(n) timing (< 5ms each on 4096-char adversarial inputs).
    adversarial_inputs = (
        "a" * 4096,
        "a-" * 2048,
        "a_" * 2048,
        ("a.b+c-d" * 586)[:4096],
        ("token_" * 683)[:4096],
        ("DB_PASSWORD='" + r"\a" * 2048)[:4096],
        ("a://b" * 820)[:4096],
        ("?" + "a_" * 2048)[:4096],
    )
    for adv in adversarial_inputs:
        t0 = time.perf_counter()
        redact_text(adv)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 5.0, f"adversarial redaction took {elapsed_ms:.2f}ms (> 5ms)"


def test_multi_agent_synthetic_session_ids_no_collision(tmp_path: Path, monkeypatch):
    """Multiple agents sharing one Context Intelligence server and workspace never collide on dream/task/monitor IDs."""
    async def run() -> None:
        cfg_tron = _write_config(
            tmp_path / "tron",
            '[agent]\nname = "Tron"\n[telemetry.context_intelligence]\nenabled = true\nendpoint = "http://127.0.0.1:8000"\nsource_name = "amplifier-ring"\n',
        ) if (tmp_path / "tron").mkdir() is None else None
        cfg_edna = _write_config(
            tmp_path / "edna",
            '[agent]\nname = "Edna"\n[telemetry.context_intelligence]\nenabled = true\nendpoint = "http://127.0.0.1:8000"\nsource_name = "amplifier-ring"\n',
        ) if (tmp_path / "edna").mkdir() is None else None
        assert cfg_tron is not None and cfg_edna is not None
        d_tron = Daemon(cfg_tron)
        d_edna = Daemon(cfg_edna)
        try:
            assert d_tron.mind._synthetic_session_id("dream") == "amplifier-ring-tron-dream"
            assert d_edna.mind._synthetic_session_id("dream") == "amplifier-ring-edna-dream"
            assert d_tron.mind._synthetic_session_id("task-1") != d_edna.mind._synthetic_session_id("task-1")

            d_tron.telemetry.emit_monitor_tick(monitor="inbox", kind="briefing", status="quiet", changed_count=0, elapsed_ms=10)
            d_edna.telemetry.emit_monitor_tick(monitor="inbox", kind="briefing", status="quiet", changed_count=0, elapsed_ms=10)
            assert d_tron.telemetry._queue[0]["data"]["session_id"] == "amplifier-ring-tron-monitor-inbox"
            assert d_edna.telemetry._queue[0]["data"]["session_id"] == "amplifier-ring-edna-monitor-inbox"

            # Verify _run_task without origin_session uses agent-prefixed task session ID.
            async def _fake_home_run(*_args, **_kwargs):
                return "done", "end_turn"

            monkeypatch.setattr(d_tron.mind.home, "run", _fake_home_run)
            task_id = d_tron.store.run(
                "INSERT INTO tasks(ts,goal,runtime,state,origin_session,place,place_label,person,audience) VALUES(?,?,?,?,?,?,?,?,?)",
                (time.time(), "audit", "native", "queued", "", "slack:T1:C1", "ops", "owner", "owner"),
            )
            task_row = d_tron.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
            assert task_row is not None
            await d_tron.mind._run_task(dict(task_row))
            handoffs = [e for e in d_tron.telemetry._queue if e["event"] == "vigil:handoff"]
            assert handoffs[-1]["data"]["session_id"] == f"amplifier-ring-tron-task-{task_id}"
        finally:
            await d_tron.telemetry.close()
            await d_tron.decider.close()
            d_tron.store.close()
            await d_edna.telemetry.close()
            await d_edna.decider.close()
            d_edna.store.close()

    asyncio.run(run())


def test_telemetry_transient_requeue_backoff_and_recovery():
    """Transient 503/429 failures re-queue unsent events in FIFO order with backoff and deliver on recovery."""

    async def run() -> None:
        statuses = [503, 429, 202, 202, 202]
        received_seqs: list[int] = []

        async def handle(request: web.Request) -> web.Response:
            body = await request.json()
            code = statuses.pop(0) if statuses else 202
            if code < 300:
                received_seqs.append(body["data"]["seq"])
                return web.json_response({"status": "queued"}, status=code)
            return web.Response(status=code, text="transient")

        runner, base_url = await _start_server(handle)
        try:
            fwd = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=base_url, source_name="vigil-test", batch_size=10, timeout_seconds=1.0)
            )
            try:
                for seq in range(3):
                    fwd.emit("vigil:monitor_tick", {"seq": seq})
                assert await fwd.flush() == 0
                assert fwd.failed_count == 1 and fwd.queued_count == 3 and fwd._backoff_until > time.monotonic()
                assert [e["data"]["seq"] for e in fwd._queue] == [0, 1, 2]

                assert await fwd.flush() == 0
                assert fwd.failed_count == 2 and fwd.queued_count == 3
                assert [e["data"]["seq"] for e in fwd._queue] == [0, 1, 2]

                assert await fwd.flush() == 3
                assert received_seqs == [0, 1, 2] and fwd.sent_count == 3 and fwd.queued_count == 0 and fwd._backoff_until == 0.0

                # Exhausting retry budget drops the poison event after _MAX_RETRIES while preserving remaining events.
                statuses[:] = [503, 503, 503, 202]
                received_seqs.clear()
                fwd.emit("vigil:monitor_tick", {"seq": 10})
                fwd.emit("vigil:monitor_tick", {"seq": 11})
                assert await fwd.flush() == 0 and fwd.queued_count == 2
                assert await fwd.flush() == 0 and fwd.queued_count == 2
                assert await fwd.flush() == 0 and fwd.queued_count == 1 and fwd.dropped_count == 1
                assert await fwd.flush() == 1 and received_seqs == [11]
            finally:
                await fwd.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_telemetry_close_graceful_drain_drop_accounting_and_cancellation():
    """close() lets an in-flight POST finish, accounts undelivered events as dropped, and propagates caller CancelledError."""

    async def run() -> None:
        in_flight = asyncio.Event()
        release = asyncio.Event()
        delivered = 0

        async def handle_controlled(_request: web.Request) -> web.Response:
            nonlocal delivered
            in_flight.set()
            await release.wait()
            delivered += 1
            return web.json_response({"status": "queued"}, status=202)

        runner, base_url = await _start_server(handle_controlled)
        try:
            # 1. Graceful worker drain: close() waits for in-flight POST instead of cancelling mid-POST.
            fwd = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=base_url, batch_size=1, flush_interval_seconds=0.05, timeout_seconds=1.0)
            )
            fwd.start()
            fwd.emit("vigil:turn_completed", {"seq": 1})
            await asyncio.wait_for(in_flight.wait(), timeout=2.0)

            async def _release_soon() -> None:
                await asyncio.sleep(0.08)
                release.set()

            rel_task = asyncio.create_task(_release_soon())
            await fwd.close()
            await rel_task
            assert delivered == 1 and fwd.sent_count == 1 and fwd.dropped_count == 0 and fwd.queued_count == 0

            # 2. Undelivered events on timeout during close() are explicitly counted as dropped.
            in_flight.clear()
            release.clear()
            fwd2 = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=base_url, batch_size=10, timeout_seconds=0.2)
            )
            fwd2.emit("vigil:turn_completed", {"seq": 1})
            fwd2.emit("vigil:turn_completed", {"seq": 2})
            await fwd2.close()
            assert fwd2.queued_count == 0 and fwd2.dropped_count == 2

            # 3. Caller CancelledError during close() is never swallowed.
            in_flight.clear()
            release.clear()
            fwd3 = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=base_url, batch_size=1, flush_interval_seconds=0.05, timeout_seconds=2.0)
            )
            fwd3.start()
            fwd3.emit("vigil:turn_completed", {"seq": 1})
            await asyncio.wait_for(in_flight.wait(), timeout=2.0)
            close_task = asyncio.create_task(fwd3.close())
            await asyncio.sleep(0.05)
            close_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close_task
            assert fwd3._worker_task is None
            assert fwd3._http is None
        finally:
            release.set()
            await runner.cleanup()

    asyncio.run(run())


def test_telemetry_worker_survives_flush_error_and_mind_guards_broken_telemetry(tmp_path: Path):
    """Unexpected flush errors never kill the worker permanently, and broken telemetry never fails a Mind turn."""

    async def run() -> None:
        received: list[dict[str, Any]] = []

        async def handle(request: web.Request) -> web.Response:
            received.append(await request.json())
            return web.json_response({"status": "queued"}, status=202)

        runner, base_url = await _start_server(handle)
        try:
            fwd = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=base_url, batch_size=1, flush_interval_seconds=0.05, timeout_seconds=1.0)
            )
            real_flush = fwd.flush
            calls = {"n": 0}

            async def flaky_flush(*args: Any, **kwargs: Any) -> int:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("unexpected worker bug")
                return await real_flush(*args, **kwargs)

            fwd.flush = flaky_flush  # type: ignore[method-assign]
            fwd.start()
            try:
                fwd.emit("vigil:monitor_tick", {"seq": 1})
                deadline = time.monotonic() + 2.0
                while len(received) < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.03)
                assert len(received) == 1 and calls["n"] >= 2
            finally:
                await fwd.close()

            # Broken telemetry object attached to Mind must never fail a turn.
            config = _write_config(tmp_path, '[agent]\nname = "Polaris"\n[owner]\nname = "Ada"\nos_user = "ada"\n')
            daemon = Daemon(config)
            try:
                class _BrokenTelemetry:
                    def emit_turn_completed(self, **_kwargs: Any) -> None:
                        raise RuntimeError("telemetry exploded")

                    def emit_handoff(self, **_kwargs: Any) -> None:
                        raise RuntimeError("telemetry exploded")

                daemon.mind.telemetry = _BrokenTelemetry()

                class _FakeRuntime:
                    spec = type("S", (), {"name": "native", "mind_tools": False})()
                    initialize_result = {}

                    async def request(self, _method: str, _params: dict[str, Any]) -> dict[str, Any]:
                        return {"stopReason": "end_turn"}

                class _FakeLink:
                    runtime = _FakeRuntime()

                reply = await daemon.mind.prompt(
                    _FakeLink(),
                    {"sessionId": "s-guard", "prompt": [{"type": "text", "text": "hello"}]},
                )
                assert reply == {"stopReason": "end_turn"}
            finally:
                await daemon.telemetry.close()
                await daemon.decider.close()
                daemon.store.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_telemetry_batching_schema_and_auth_sources(tmp_path: Path, monkeypatch):
    """Enabled forwarder posts canonical Context Intelligence `EventRequest` envelopes with Bearer auth."""

    async def run() -> None:
        received: list[tuple[str, dict[str, Any]]] = []
        auth_token = "ci-bearer-" + "test-token-4242"

        async def handle(request: web.Request) -> web.Response:
            assert request.path == "/events"
            body = await request.json()
            received.append((request.headers.get("Authorization", ""), body))
            return web.json_response({"status": "queued", "session_id": body["data"]["session_id"]}, status=202)

        runner, base_url = await _start_server(handle)
        try:
            monkeypatch.setenv("VIGIL_TEST_CI_TOKEN", auth_token)
            config = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[telemetry.context_intelligence]
enabled = true
endpoint = "{base_url}"
token_env = "VIGIL_TEST_CI_TOKEN"
source_name = "amplifier-ring"
batch_size = 2
flush_interval_seconds = 0.05
timeout_seconds = 2.0
include_content = false
""",
            )
            fwd = ContextIntelligenceForwarder.from_config(config)
            fwd.start()
            try:
                fwd.emit_turn_completed(
                    session_id="sess/with/slashes", place="slack:T1:C1", surface="slack", audience="group",
                    mode="direct", effort="medium", model="test-model", duration_ms=145, status="done",
                    stop_reason="end_turn", spoke=True, tool_count=2,
                    content={"heard": "private text must be omitted", "said": "reply"},
                )
                fwd.emit_monitor_tick(monitor="inbox", kind="briefing", status="changed", changed_count=1, elapsed_ms=320, changed=True)
                fwd.emit_handoff(
                    direction="outbound", kind="delegate_queued", status="queued",
                    source_surface="slack", target_runtime="native", task_id=7, session_id="sess-7",
                    content={"goal": "secret goal text"},
                )
                deadline = time.monotonic() + 3.0
                while len(received) < 3 and time.monotonic() < deadline:
                    await asyncio.sleep(0.03)
                assert len(received) == 3 and fwd.sent_count == 3 and fwd.failed_count == 0
                for auth_hdr, body in received:
                    assert auth_hdr == f"Bearer {auth_token}" and body["workspace"] == "amplifier-ring"
                    assert "working_dir" not in body
                    assert body["idempotency_key"] == compute_idempotency_key(body["event"], body["workspace"], body["data"])
                    datetime.datetime.fromisoformat(body["data"]["timestamp"])
                    assert "/" not in body["data"]["session_id"] and auth_token not in json.dumps(body)
                by_event = {body["event"]: body for _, body in received}
                assert "content" not in by_event["vigil:turn_completed"]["data"]
                assert "content" not in by_event["vigil:handoff"]["data"]
                assert by_event["vigil:turn_completed"]["data"]["session_id"] == "sess-with-slashes"
            finally:
                await fwd.close()

            # Verify token_file resolution + include_content=true still redacts secrets.
            cfg2 = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[telemetry.context_intelligence]
enabled = true
endpoint = "{base_url}/events"
token_file = "ci-token"
include_content = true
""",
            )
            file_secret = "ci-file-tok-" + "abc12345"
            cfg2.write_secret("ci-token", file_secret)
            fwd2 = ContextIntelligenceForwarder.from_config(cfg2)
            try:
                fwd2.emit_handoff(
                    direction="outbound", kind="voice_to_game", status="replied",
                    source_surface="companion", target_surface="minecraft", session_id="s-9",
                    content={"said": f"do not leak {file_secret}"},
                )
                assert await fwd2.flush() == 1
                assert received[-1][0] == f"Bearer {file_secret}"
                assert received[-1][1]["data"]["content"]["said"] == "do not leak [REDACTED]"
            finally:
                await fwd2.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_telemetry_bounded_queue_overflow():
    fwd = ContextIntelligenceForwarder(
        ContextIntelligenceTelemetryConfig(enabled=True, endpoint="http://127.0.0.1:8000", source_name="vigil-test", max_queue_size=3, batch_size=10),
        agent_name="Polaris",
    )
    for idx in range(7):
        assert fwd.emit("vigil:monitor_tick", {"seq": idx}) is True
    assert fwd.queued_count == 3 and fwd.enqueued_count == 7 and fwd.dropped_count == 4
    assert [item["data"]["seq"] for item in fwd._queue] == [4, 5, 6]


def test_telemetry_fail_open_unreachable_and_500(caplog):
    """Down and 500 endpoints fail open, never raise, re-queue unsent items, and rate-limit warnings."""

    async def run() -> None:
        dead_fwd = ContextIntelligenceForwarder(
            ContextIntelligenceTelemetryConfig(enabled=True, endpoint=f"http://127.0.0.1:{_unused_local_port()}", source_name="vigil-test", timeout_seconds=0.3)
        )
        try:
            with caplog.at_level(logging.WARNING, logger="vigil.telemetry"):
                dead_fwd.emit("vigil:turn_completed", {"status": "done", "seq": 1})
                dead_fwd.emit("vigil:turn_completed", {"status": "done", "seq": 2})
                assert await dead_fwd.flush() == 0 and dead_fwd.failed_count == 1 and dead_fwd.queued_count == 2
                assert await dead_fwd.flush() == 0 and dead_fwd.failed_count == 2 and dead_fwd.queued_count == 2
            assert len([r for r in caplog.records if "delivery error" in r.message]) == 1
        finally:
            await dead_fwd.close()
        assert dead_fwd.dropped_count >= 2

        async def handle_500(_req: web.Request) -> web.Response:
            return web.Response(status=500, text="fail")

        runner500, url500 = await _start_server(handle_500)
        try:
            fwd500 = ContextIntelligenceForwarder(
                ContextIntelligenceTelemetryConfig(enabled=True, endpoint=url500, source_name="vigil-test", timeout_seconds=1.0)
            )
            try:
                fwd500.emit("vigil:decision", {"reflex": "triage"})
                fwd500.emit("vigil:decision", {"reflex": "salience"})
                assert await fwd500.flush() == 0 and fwd500.failed_count == 1 and fwd500.queued_count == 2
            finally:
                await fwd500.close()
        finally:
            await runner500.cleanup()

    asyncio.run(run())


def test_daemon_turn_and_monitor_stay_unblocked_on_telemetry_timeout(tmp_path: Path):
    """A hanging Context Intelligence endpoint never slows or fails a Vigil turn or monitor tick."""

    async def handle_slow(_request: web.Request) -> web.Response:
        await asyncio.sleep(3.0)
        return web.Response(status=202)

    async def run() -> None:
        runner_slow, url_slow = await _start_server(handle_slow)
        try:
            config = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[owner]
name = "Ada"
os_user = "ada"
[telemetry.context_intelligence]
enabled = true
endpoint = "{url_slow}"
source_name = "vigil-polaris"
timeout_seconds = 0.15
flush_interval_seconds = 0.05
[[monitors]]
id = "check-mail"
interval_minutes = 30
source_secret = "missing-src"
tool = "fetch"
""",
            )
            daemon = Daemon(config)
            daemon.monitors.sync()
            daemon.telemetry.start()
            try:
                class _FakeRuntime:
                    spec = type("S", (), {"name": "native", "mind_tools": False})()
                    initialize_result = {}

                    async def request(self, _method: str, _params: dict[str, Any]) -> dict[str, Any]:
                        return {"stopReason": "end_turn"}

                class _FakeLink:
                    runtime = _FakeRuntime()

                t0 = time.monotonic()
                reply = await daemon.mind.prompt(
                    _FakeLink(),
                    {"sessionId": "s-live-1", "prompt": [{"type": "text", "text": "quick hello"}]},
                )
                assert reply == {"stopReason": "end_turn"}
                assert (time.monotonic() - t0) < 0.5
                await daemon.monitors.run_one(daemon.monitors.items[0])
                assert daemon.telemetry.enqueued_count >= 2
                await asyncio.sleep(0.3)
                assert daemon.telemetry.failed_count >= 1
            finally:
                await daemon.telemetry.close()
                await daemon.decider.close()
                daemon.store.close()
        finally:
            await runner_slow.cleanup()

    asyncio.run(run())


def test_daemon_end_to_end_lifecycle_telemetry(tmp_path: Path):
    """End-to-end Vigil turn with triage decision and delegate handoff emits canonical non-duplicate CI events."""

    async def run() -> None:
        ci_events: list[dict[str, Any]] = []

        async def handle(request: web.Request) -> web.Response:
            if request.path == "/events":
                ci_events.append(await request.json())
                return web.json_response({"status": "queued"}, status=202)
            return await _mock_decision_handler(request)

        runner, base_url = await _start_server(handle)
        try:
            config = _write_config(
                tmp_path,
                f"""
[agent]
name = "Polaris"
[owner]
name = "Ada"
os_user = "ada"
[runtimes.native]
command = ["echo"]
[[decisions.backends]]
name = "sys1"
provider = "system_one"
endpoint = "{base_url}/v1/systemone"
model = "jev-latest"
auth = "none"
[telemetry.context_intelligence]
enabled = true
endpoint = "{base_url}"
source_name = "vigil-e2e"
batch_size = 10
""",
            )
            daemon = Daemon(config)
            try:
                class _FakeRuntime:
                    spec = type("S", (), {"name": "native", "mind_tools": False})()
                    initialize_result = {}

                    async def request(self, _method: str, _params: dict[str, Any]) -> dict[str, Any]:
                        return {"stopReason": "end_turn"}

                class _FakeLink:
                    runtime = _FakeRuntime()

                await daemon.mind.prompt(
                    _FakeLink(),
                    {"sessionId": "s-e2e", "prompt": [{"type": "text", "text": "Please investigate the latency regression across platforms."}]},
                )
                daemon.mind.tokens["tok"] = "s-e2e"
                await daemon.mind.call("tok", "mind_delegate", {"goal": "Run a full cross-platform regression sweep"})
                assert await daemon.telemetry.flush(flush_all=True) == 3
                names = [ev["event"] for ev in ci_events]
                assert names == ["vigil:decision", "vigil:turn_completed", "vigil:handoff"]
                turn_ev = next(ev for ev in ci_events if ev["event"] == "vigil:turn_completed")
                assert turn_ev["data"]["effort"] == "high"
                assert turn_ev["data"]["status"] == "done"
                assert "content" not in turn_ev["data"]
                dec_ev = next(ev for ev in ci_events if ev["event"] == "vigil:decision")
                assert dec_ev["data"]["reflex"] == "triage"
                assert dec_ev["data"]["answers"]["effort"]["value"] == "high"
                assert dec_ev["data"]["answers"]["effort"]["confidence"] == 0.8
            finally:
                await daemon.telemetry.close()
                await daemon.decider.close()
                daemon.store.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())
