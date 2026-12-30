"""Consolidation keeps what it has not finished, rewrites notes instead of piling them
up, and a lost wake-up grant is reported instead of passing as healthy."""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from vigil import cli, prompts, schedule
from vigil.config import Config, ensure_layout
from vigil.daemon import Daemon
from vigil.mcp import ToolError
from vigil.mind import DREAM_PLACE, NO_WAKE_TOOL, WAKE_HOLD
from vigil.surfaces import Scene

ROOM = "slack:T1:C1"


@pytest.fixture
def daemon(tmp_path):
    ensure_layout(tmp_path)
    config = Config(tmp_path, {"agent": {"name": "Assistant", "timezone": "UTC"}, "owner": {"name": "Owner"},
                               "mind": {"dream_at": "off"}})
    result = Daemon(config)

    result.mind.decider = SimpleNamespace(available=False, backends=[])  # built-in scoring: long entries are kept
    yield result
    result.store.close()


def journal(daemon, count, place=ROOM):
    scene = Scene(session="s1", surface="slack", place=place, place_label=place, audience="group", heard="")
    for n in range(count):
        scene.heard = f"entry {n:03d}: " + "a detail worth keeping " * 12
        daemon.memory.journal_add(scene, "Noted.", "", "end_turn")


def pending(daemon):
    return daemon.store.one("SELECT count(*) AS n FROM journal WHERE consolidated=0")["n"]


def runtime(daemon, stops=(), act=None):
    """Stand in for the main model: record each consolidation turn it is given."""
    turns, answers = [], list(stops)

    async def run(scene, prompt, _runtime):
        head, _, body = prompt.partition("\n[")
        turns.append((head, json.loads("[" + body)))
        answer = answers.pop(0) if answers else "end_turn"
        if isinstance(answer, Exception):
            raise answer
        if act:
            act(scene, turns[-1][1])
        return "done", answer

    daemon.mind.home.run = run
    return turns


def meta(daemon, key):
    return daemon.store.meta_get(key)


# ---- consolidation -----------------------------------------------------------------

def test_entries_past_one_batch_all_reach_the_model(daemon):
    journal(daemon, 101)
    turns = runtime(daemon)
    result = asyncio.run(daemon.mind.dream())
    assert [len(items) for _, items in turns] == [40, 40, 21]
    assert result == {"entries": 101, "kept": 101} and pending(daemon) == 0
    assert meta(daemon, "last_dream") == datetime.date.today().isoformat()


def test_what_does_not_fit_one_run_waits_for_the_next_however_old_it_gets(daemon):
    journal(daemon, 230)
    turns = runtime(daemon)
    assert asyncio.run(daemon.mind.dream())["pending"] == 30
    assert pending(daemon) == 30
    daemon.store.run("UPDATE journal SET ts=ts-? WHERE consolidated=0", (10 * 86400,))
    assert asyncio.run(daemon.mind.dream()) == {"entries": 30, "kept": 30}
    assert sum(len(items) for _, items in turns) == 230 and pending(daemon) == 0


@pytest.mark.parametrize("stop,kind", [(RuntimeError("secret http://host/token"), "RuntimeError"), ("cancelled", "cancelled")])
def test_an_unfinished_turn_keeps_its_entries_and_claims_no_consolidation(daemon, stop, kind):
    journal(daemon, 50)
    runtime(daemon, stops=["end_turn", stop])
    result = asyncio.run(daemon.mind.dream())
    assert result["pending"] == 10 and pending(daemon) == 10 and kind in result["error"]
    assert meta(daemon, "last_dream") is None and meta(daemon, "last_dream_check")
    assert kind in meta(daemon, "last_dream_error") and "token" not in meta(daemon, "last_dream_error")

    turns = runtime(daemon)
    assert asyncio.run(daemon.mind.dream()) == {"entries": 10, "kept": 10}
    assert len(turns[0][1]) == 10 and meta(daemon, "last_dream") and meta(daemon, "last_dream_error") is None


def test_a_run_with_nothing_to_do_records_the_check_only(daemon):
    turns = runtime(daemon)
    assert asyncio.run(daemon.mind.dream()) == {"entries": 0, "kept": 0}
    assert turns == [] and meta(daemon, "last_dream") is None and meta(daemon, "last_dream_check")


# ---- notes -------------------------------------------------------------------------

def room(daemon, place=ROOM):
    scene = Scene(session="s-" + place, surface="slack", place=place, place_label=place, audience="group")
    daemon.memory.settle(scene)
    return scene


def as_dream(daemon):
    scene = daemon.mind._dream_scene()
    daemon.mind.tokens["dream"], daemon.mind.scenes["dream"] = "dream", scene
    return scene


def call(daemon, name, **args):
    return asyncio.run(daemon.mind.call("dream", name, args))


def live_notes(daemon):
    return [dict(r) for r in daemon.store.q("SELECT id,subject,text,visibility,place FROM notes WHERE archived=0 ORDER BY id")]


def test_replaces_rewrites_one_note_and_retires_the_ones_it_covers(daemon):
    memory, here = daemon.memory, room(daemon)
    first = memory.note_add(here, "place:Room", "Standup is at nine.", "here")
    second = memory.note_add(here, "standup", "Standup moved to half past nine.", "here")
    as_dream(daemon)
    shown = call(daemon, "mind_recall", query="standup")
    assert f"here at {ROOM}" in shown
    call(daemon, "mind_note", subject="place:Room", note="Standup is at half past nine.", replaces=[first, second])
    assert live_notes(daemon) == [{"id": first, "subject": "place:Room", "text": "Standup is at half past nine.", "visibility": "here", "place": ROOM}]
    assert [h["id"] for h in memory.search(here, "standup") if h["kind"] == "note"] == [first]


def test_a_rewrite_cannot_change_who_reads_a_note_and_changes_nothing_when_refused(daemon):
    memory = daemon.memory
    mine = memory.note_add(room(daemon), "place:Room", "Kept here.", "here")
    other = memory.note_add(room(daemon, "slack:T1:C2"), "place:Other", "Kept there.", "here")
    wide = memory.note_add(room(daemon), "habits", "Kept anywhere.", "anywhere")
    before = live_notes(daemon)
    as_dream(daemon)
    for args in ({"replaces": [mine, other]}, {"replaces": [mine, wide]}, {"replaces": [mine], "visibility": "anywhere"}, {"replaces": [9999]}):
        with pytest.raises(ToolError):
            call(daemon, "mind_note", subject="x", note="y", **args)
    assert live_notes(daemon) == before
    # From another room's conversation, a room's note is out of reach.
    with pytest.raises(ValueError):
        memory.note_rewrite(room(daemon, "slack:T1:C2"), [mine], "x", "y")
    assert live_notes(daemon) == before


def test_the_periodic_review_rolls_notes_up_and_keeps_the_details(daemon):
    memory, here = daemon.memory, room(daemon)
    ids = [memory.note_add(here, f"report {n}", text, "here") for n, text in
           enumerate(["Reports start with blockers.", "Release reports start with blockers and name build 42."])]
    memory.note_add(here, "lonely", "Only one anywhere note.", "anywhere")

    def merge(scene, items):
        assert {item["id"] for item in items} == set(ids)  # a note with nothing to merge with is not shown
        memory.note_rewrite(scene, ids, "principle: reporting", "Start reports with blockers. Release reports name build 42.")

    turns = runtime(daemon, act=merge)
    assert asyncio.run(daemon.mind.dream())["reviewed"] == 2
    assert turns[0][0].startswith(prompts.ROLLUP.split("\n")[0]) and meta(daemon, "last_dream")
    assert [n["subject"] for n in live_notes(daemon)] == ["principle: reporting", "lonely"]
    # Not again until it is due.
    memory.note_add(here, "another", "More.", "here")
    assert "reviewed" not in asyncio.run(daemon.mind.dream()) and len(turns) == 1


def test_an_unfinished_review_is_due_again(daemon):
    here = room(daemon)
    for n in range(2):
        daemon.memory.note_add(here, "same", f"fact {n}", "here")
    runtime(daemon, stops=["max_tokens"])
    assert "max_tokens" in asyncio.run(daemon.mind.dream())["error"]
    assert meta(daemon, "last_rollup") is None and meta(daemon, "last_dream") is None


def test_the_nightly_pass_and_its_review_read_no_private_message_notes(daemon):
    dm = Scene(session="d", surface="slack", place="slack:T1:D9", audience="dm")
    for n in range(2):
        daemon.memory.note_add(dm, "private", f"secret {n}", "here")
    assert daemon.memory.notes_to_review(daemon.mind._dream_scene()) == []
    assert daemon.mind._dream_scene().place == DREAM_PLACE


# ---- wake-up health ----------------------------------------------------------------

class Connector:
    def __init__(self, status=200, tools=("wake", "slack_follow_up")):
        self.status, self.tools = status, list(tools)

    async def handle(self, request):
        if self.status != 200:
            return web.Response(status=self.status)
        body = await request.json()
        if "id" not in body:
            return web.Response(status=202)
        result = {"tools": [{"name": n} for n in self.tools]} if body["method"] == "tools/list" else {}
        return web.json_response({"jsonrpc": "2.0", "id": body["id"], "result": result})


def doctor(daemon, connector, place=ROOM, surface="slack"):
    """Run the health check with one saved connector; return its JSON report."""
    async def scenario():
        app = web.Application()
        app.router.add_post("/mcp", connector.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/mcp"
        if connector.status is not None:
            daemon.mind._saved_wakes()[place] = {"surface": surface, "place": place, "tool": "wake",
                                                 "server": {"name": surface, "type": "http", "url": url, "headers": []}}
        try:
            daemon._authorized = lambda _request: True
            return json.loads((await daemon._doctor(None)).text)
        finally:
            await daemon.mind.http.close()
            daemon.mind._http = None
            await runner.cleanup()

    return asyncio.run(scenario())


def levels(report):
    return [c["level"] for c in report["checks"]]


@pytest.mark.parametrize("connector,said", [
    (Connector(status=401), "HTTP 401"),
    (Connector(status=403), "HTTP 403"),
    (Connector(tools=["slack_follow_up"]), NO_WAKE_TOOL),
])
def test_doctor_reports_a_lost_grant_though_nothing_is_owed_there(daemon, connector, said):
    report = doctor(daemon, connector)
    assert report["healthy"] is False and levels(report)[0] == "fail"
    assert said in report["checks"][0]["check"] and ROOM in report["checks"][0]["fix"]
    assert "http://" not in json.dumps(report)
    assert daemon._wake_broken()[0]["place"] == ROOM
    assert schedule.snapshot(daemon.config, daemon.store, section="wakes")["wakes"]["wake_broken"][0]["place"] == ROOM


def test_a_working_connector_clears_the_record_and_a_hold_hides_it(daemon):
    doctor(daemon, Connector(status=401))
    daemon.store.meta_set(WAKE_HOLD, json.dumps([ROOM]))
    assert daemon._wake_broken() == []
    daemon.store.meta_set(WAKE_HOLD, "[]")
    assert daemon._wake_broken()
    report = doctor(daemon, Connector())
    assert report["healthy"] is True and levels(report) == ["ok", "ok"] and daemon._wake_broken() == []


def test_a_direct_chat_that_turns_vigil_away_warns_without_failing_forever(daemon):
    report = doctor(daemon, Connector(status=401), place="direct:abc", surface="direct")
    assert report["healthy"] is True and levels(report)[0] == "warn" and daemon._wake_broken() == []


@pytest.mark.parametrize("broken,said", [(Connector(status=401), "HTTP 401"), (Connector(tools=["slack_follow_up"]), NO_WAKE_TOOL)])
def test_a_turn_that_finds_the_grant_gone_records_it_until_a_later_turn_finds_it_again(daemon, broken, said):
    """The same record is written at a turn's own probe, not only by `vigil doctor`."""
    scene = Scene(session="s1", surface="slack", place=ROOM, place_label=ROOM, audience="group")

    async def probe(connector):
        app = web.Application()
        app.router.add_post("/mcp", connector.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/mcp"
        daemon.mind.servers = {"s1": [{"name": "slack", "type": "http", "url": url, "headers": []}]}
        daemon.mind.wake_offered.clear()
        getattr(daemon.mind, "wake_probe_failed", {}).clear()
        try:
            await daemon.mind._probe_wake("s1", scene)
        finally:
            await daemon.mind.http.close()
            daemon.mind._http = None
            await runner.cleanup()

    asyncio.run(probe(Connector()))
    assert daemon._wake_broken() == [] and ROOM in daemon.mind._saved_wakes()
    asyncio.run(probe(broken))
    assert said in daemon._wake_broken()[0]["reason"]
    asyncio.run(probe(Connector()))
    assert daemon._wake_broken() == []


def test_the_doctor_command_exits_1_only_when_something_needs_fixing(monkeypatch, capsys):
    report = {"healthy": True, "checks": [{"level": "ok", "check": "wake-ups", "fix": ""}]}
    monkeypatch.setattr(cli, "_control", lambda *_a, **_k: report)
    cli.cmd_doctor(argparse.Namespace(json=False))
    report.update(healthy=False, checks=[{"level": "fail", "check": "wake-up for x", "fix": "send a message"}])
    with pytest.raises(SystemExit) as stopped:
        cli.cmd_doctor(argparse.Namespace(json=False))
    assert stopped.value.code == 1 and "fix: send a message" in capsys.readouterr().out
