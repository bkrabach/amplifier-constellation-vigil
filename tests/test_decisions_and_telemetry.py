"""Tests for unified `amplifier-lib-decisions` adapter and Context Intelligence telemetry."""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import socket
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from vigil import decisions
from vigil.config import Config, ContextIntelligenceTelemetryConfig
from vigil.daemon import Daemon
from vigil.decisions import Decider, DecisionRequest
from vigil.store import Store
from vigil.telemetry import (
    ContextIntelligenceForwarder,
    compute_idempotency_key,
    normalize_events_endpoint,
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


async def _mock_decision_handler(request: web.Request) -> web.Response:
    body = await request.json()
    if request.path == "/v1/systemone":
        answers: dict[str, Any] = {}
        for name, spec in body["questions"].items():
            if spec["type"] == "noul":
                answers[name] = {"type": "noul", "noul": 0.85 if name != "e1" else 0.15}
            elif name == "effort":
                # Omit `confidence` to verify compat shim with SystemOne servers.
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


# ---- Decision adapter & amplifier-lib-decisions contract tests -----------------------


def test_all_four_reflexes_system_one_contract_and_fallback(tmp_path: Path):
    """All 4 Vigil reflexes work on both native amplifier-lib-decisions and built-in fallback."""

    async def scenario(use_lib: bool) -> None:
        secret_val = "dec-" + "secret-" + "99887766"
        runner, base_url = await _start_server(_mock_decision_handler)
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
            decider = Decider(config, store, on_event=lambda n, p: hooks.append((n, p)), use_lib_decisions=use_lib)
            try:
                assert decider.using_lib_decisions is (use_lib and decisions.HAS_LIB_DECISIONS)
                triage = await decider.ask(
                    "triage", {"latest_message": f"private note {secret_val}"}, decisions.triage_questions(), session_id="s-1"
                )
                assert triage is not None
                assert triage["effort"].value == "high" and triage["effort"].confidence == 0.80
                assert triage["recall"].value == 0.85 and triage["recall"].confidence == 0.85
                assert decider.last_result is not None
                assert decider.last_result.reported_model == "jev-2026-04-01"
                assert decider.last_result.checkpoint == "ckpt-2026-a"
                assert decider.last_result.request_id == "req-sys1-001"
                assert decider.last_result.usage == {"input_tokens": 42, "output_tokens": 4, "total_tokens": 46}

                routed = await decider.ask("voice_route", {"caller_said": "dig a tunnel"}, [decisions.GAME_TALK], session_id="s-2")
                assert routed is not None and routed["route"].value == "game" and routed["route"].confidence == 0.90

                salience = await decider.ask("salience", {"entries": [{"index": 0}, {"index": 1}, {"index": 2}]}, decisions.salience_questions(3), session_id="dream")
                assert salience is not None and salience["e0"].value == 0.85 and salience["e1"].value == 0.15

                fin = await decider.ask("finished", {"goal": "ship", "final_report": "shipped"}, [decisions.FINISHED], session_id="s-3")
                assert fin is not None and fin["finished"].value == "done" and fin["finished"].confidence == 0.92

                req_events = [p for n, p in hooks if n == "decision:request"]
                res_events = [p for n, p in hooks if n == "decision:response"]
                assert len(req_events) == 4 and len(res_events) == 4
                serialized = json.dumps(hooks)
                assert secret_val not in serialized and "private note" not in serialized and "dig a tunnel" not in serialized
                assert req_events[0]["checkpoint"] == "ckpt-2026-a"
                assert res_events[0]["model"] == "jev-2026-04-01"
                assert res_events[0]["request_id"] == "req-sys1-001"
                assert res_events[0]["statuses"] == {"effort": "answered", "recall": "answered"}
            finally:
                await decider.close()
                store.close()
        finally:
            await runner.cleanup()

    asyncio.run(scenario(use_lib=False))
    if decisions.HAS_LIB_DECISIONS:
        asyncio.run(scenario(use_lib=True))


def test_openai_decisions_backend_contract_and_hooks(tmp_path: Path):
    async def run() -> None:
        runner, base_url = await _start_server(_mock_decision_handler)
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
                ans = await decider.ask("finished", {"goal": "x", "final_report": "more left"}, [decisions.FINISHED])
                assert ans is not None and ans["finished"].value == "continue" and ans["finished"].confidence == 0.8
                assert decider.last_result is not None
                assert decider.last_result.reported_model == "oai-dec-2026"
                assert decider.last_result.request_id == "req-oai-002"
                assert [n for n, _ in hooks] == ["decision:request", "decision:response"]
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
            decider = Decider(config, on_event=lambda name, _p: "deny" if name == "decision:request" else "continue")
            try:
                assert await decider.ask("voice_route", {"caller_said": "hi"}, [decisions.GAME_TALK]) is None
                assert hit is False
                assert decider.last_result is not None
                assert decider.last_result.answers["route"].reason == "host_denied"
            finally:
                await decider.close()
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


def test_telemetry_secret_redaction_and_safe_session_id():
    synth_bearer = "tok_" + "demo_" + "0123456789abcdef"
    synth_gh = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0"
    payload = {
        "authorization": f"Bearer {synth_bearer}",
        "api_key": "raw-api-key-val",
        "access_token": "raw-access-val",
        "usage": {"input_tokens": 120, "output_tokens": 15, "total_tokens": 135},
        "note": f"Header Authorization: Bearer {synth_bearer} and url https://alice:pass123@example.com/path and {synth_gh}",
        "nested": [{"client_secret": "shh", "status": "ok"}],
    }
    redacted = redact_value(payload, extra_secrets=(synth_bearer,))
    assert redacted["authorization"] == "[REDACTED]" and redacted["api_key"] == "[REDACTED]"
    assert redacted["access_token"] == "[REDACTED]"
    assert redacted["usage"] == {"input_tokens": 120, "output_tokens": 15, "total_tokens": 135}
    assert synth_bearer not in redacted["note"] and synth_gh not in redacted["note"] and "pass123" not in redacted["note"]
    assert "https://[REDACTED]@example.com/path" in redacted["note"]
    assert redacted["nested"][0] == {"client_secret": "[REDACTED]", "status": "ok"}

    assert safe_session_id("../bad/path\x00id") == "..-bad-path-id"
    assert safe_session_id("..", fallback="vigil-fallback") == "vigil-fallback"
    assert len(safe_session_id("x" * 400).encode("utf-8")) <= 180
    assert normalize_events_endpoint("http://127.0.0.1:8000") == "http://127.0.0.1:8000/events"
    assert normalize_events_endpoint("http://127.0.0.1:8000/events/") == "http://127.0.0.1:8000/events"
    assert normalize_events_endpoint("https://user:pw@example.com") is None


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
    """Down and 500 endpoints fail open, never raise, and rate-limit warnings."""

    async def run() -> None:
        dead_fwd = ContextIntelligenceForwarder(
            ContextIntelligenceTelemetryConfig(enabled=True, endpoint=f"http://127.0.0.1:{_unused_local_port()}", source_name="vigil-test", timeout_seconds=0.3)
        )
        try:
            with caplog.at_level(logging.WARNING, logger="vigil.telemetry"):
                dead_fwd.emit("vigil:turn_completed", {"status": "done"})
                dead_fwd.emit("vigil:turn_completed", {"status": "done"})
                assert await dead_fwd.flush() == 0 and dead_fwd.failed_count == 2
                dead_fwd.emit("vigil:turn_completed", {"status": "done"})
                assert await dead_fwd.flush() == 0 and dead_fwd.failed_count == 3
            assert len([r for r in caplog.records if "delivery error" in r.message]) == 1
        finally:
            await dead_fwd.close()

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
                assert await fwd500.flush() == 0 and fwd500.failed_count == 2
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
    """End-to-end Vigil turn with triage decision and delegate handoff emits canonical CI events."""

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
                assert await daemon.telemetry.flush(flush_all=True) >= 4
                names = [ev["event"] for ev in ci_events]
                assert "decision:request" in names
                assert "decision:response" in names
                assert "vigil:decision" in names
                assert "vigil:turn_completed" in names
                assert "vigil:handoff" in names
                turn_ev = next(ev for ev in ci_events if ev["event"] == "vigil:turn_completed")
                assert turn_ev["data"]["effort"] == "high"
                assert turn_ev["data"]["status"] == "done"
                assert "content" not in turn_ev["data"]
                dec_ev = next(ev for ev in ci_events if ev["event"] == "vigil:decision")
                assert dec_ev["data"]["reflex"] == "triage"
                assert dec_ev["data"]["answers"]["effort"]["value"] == "high"
            finally:
                await daemon.telemetry.close()
                await daemon.decider.close()
                daemon.store.close()
        finally:
            await runner.cleanup()

    asyncio.run(run())
