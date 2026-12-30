"""Consolidation keeps what it has not finished, rewrites notes instead of piling them
up, and a lost wake-up grant is reported instead of passing as healthy."""
from __future__ import annotations

import argparse
import asyncio
import datetime
import inspect
import json
import shlex
import sqlite3
from types import SimpleNamespace

import pytest
from aiohttp import web

from vigil import cli, prompts, schedule
from vigil.config import Config, ensure_layout
from vigil.daemon import Daemon
from vigil.mcp import ToolError
from vigil.mind import DREAM_PLACE, NO_WAKE_TOOL, WAKE_HOLD, DreamScope, wake_held
from vigil.store import now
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
            daemon.mind.tokens["dream"], daemon.mind.scenes["dream"] = "dream", scene
            acted = act(scene, turns[-1][1])
            if inspect.isawaitable(acted):
                await acted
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


def all_notes(daemon):
    return [tuple(r) for r in daemon.store.q("SELECT id,subject,text,visibility,place,archived FROM notes ORDER BY id")]


def found(daemon, scene, query):
    return [h["id"] for h in daemon.memory.search(scene, query) if h["kind"] == "note"]


def test_replaces_puts_one_new_note_in_place_of_those_it_covers_and_keeps_their_text(daemon):
    memory, here = daemon.memory, room(daemon)
    first = memory.note_add(here, "place:Room", "Standup is at nine.", "here")
    second = memory.note_add(here, "standup", "Standup moved to half past nine.", "here")
    as_dream(daemon)
    shown = call(daemon, "mind_recall", query="standup")
    assert f"here at {ROOM}" in shown
    said = call(daemon, "mind_note", subject="place:Room", note="Standup is at half past nine.", replaces=[first, second])
    new = live_notes(daemon)[0]["id"]
    assert new not in (first, second) and said == f"Saved as note #{new}, replacing #{first}, #{second}."
    assert live_notes(daemon) == [{"id": new, "subject": "place:Room", "text": "Standup is at half past nine.", "visibility": "here", "place": ROOM}]
    # What each said is still there, archived; only the live note can be found.
    history = daemon.store.q("SELECT id,text FROM notes WHERE archived=1 ORDER BY id")
    assert [tuple(r) for r in history] == [(first, "Standup is at nine."), (second, "Standup moved to half past nine.")]
    assert found(daemon, here, "standup") == [new] and found(daemon, here, "nine") == [new]
    assert [r["rowid"] for r in daemon.store.q("SELECT rowid FROM notes_fts")] == [new]


@pytest.mark.parametrize("replaces", ["12", "1", [True], [1.0], ["1"], [0], [-1], [1, None], [], 1, True, {"id": 1}])
def test_replaces_takes_only_a_list_of_positive_ids(daemon, replaces):
    """`int` would read "12" as notes 1 and 2, and True as note 1."""
    here = room(daemon)
    for n in range(2):
        daemon.memory.note_add(here, "place:Room", f"Fact {n}.", "here")
    before = all_notes(daemon)
    as_dream(daemon)
    with pytest.raises(ToolError, match=r"replaces=\[12\]"):
        call(daemon, "mind_note", subject="x", note="y", replaces=replaces)
    assert all_notes(daemon) == before


def test_a_merge_too_long_for_a_note_is_refused_whole(daemon):
    here = room(daemon)
    ids = [daemon.memory.note_add(here, "place:Room", f"Fact {n}.", "here") for n in range(2)]
    before = all_notes(daemon)
    as_dream(daemon)
    with pytest.raises(ToolError, match="4000 characters.*Nothing was changed"):
        call(daemon, "mind_note", subject="x", note="y" * 4001, replaces=ids)
    assert all_notes(daemon) == before and found(daemon, here, "fact") == ids
    call(daemon, "mind_note", subject="x", note="y" * 4000, replaces=ids)
    assert len(live_notes(daemon)[0]["text"]) == 4000


def test_a_merge_that_fails_part_way_changes_nothing(daemon):
    here = room(daemon)
    ids = [daemon.memory.note_add(here, "place:Room", f"Fact {n}.", "here") for n in range(2)]
    before = all_notes(daemon)
    # Fails after the new note and its index row are written.
    daemon.store.db.execute("CREATE TRIGGER boom BEFORE UPDATE OF archived ON notes BEGIN SELECT RAISE(ABORT, 'boom'); END")
    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        daemon.memory.note_rewrite(daemon.mind._dream_scene(), ids, "x", "Merged.")
    assert all_notes(daemon) == before and not daemon.store.db.in_transaction
    assert sorted(r["rowid"] for r in daemon.store.q("SELECT rowid FROM notes_fts")) == ids
    assert found(daemon, here, "merged") == [] and found(daemon, here, "fact") == ids


def owner_private(daemon):
    scene = Scene(session="o", surface="slack", place="slack:T1:DOWNER", place_label="owner", audience="owner", actor_person="owner",
                  heard="The merger closes Friday and nobody else may know. " * 6)
    daemon.memory.settle(scene)
    return scene


def test_each_consolidation_turn_writes_only_where_its_entries_came_from(daemon):
    """Owner-private text cannot overwrite a room's note, and one room's talk cannot
    rewrite another's."""
    other = "slack:T1:C2"
    a, b = room(daemon), room(daemon, other)
    note_a = daemon.memory.note_add(a, "place:A", "A ships on Tuesdays.", "here")
    note_b = daemon.memory.note_add(b, "place:B", "B ships on Fridays.", "here")
    wide = daemon.memory.note_add(a, "habits", "Short reports.", "anywhere")
    before = all_notes(daemon)
    journal(daemon, 1)
    journal(daemon, 1, place=other)
    private = owner_private(daemon)
    daemon.memory.journal_add(private, "Noted.", "", "end_turn")
    refused, scopes = [], []

    async def write(scene, items):
        scope = daemon.mind.dream_scope
        scopes.append((scope.visibility, scope.place))
        assert {(i["visibility"], i["place"] if i["visibility"] == "here" else "") for i in items} == {(scope.visibility, scope.place)}
        targets = {ROOM: [note_b], other: [note_a], "": [note_a, note_b]}[scope.place]
        for target in targets + [wide]:
            with pytest.raises(ToolError, match="write a new note"):
                await daemon.mind.call("dream", "mind_note", {"subject": "x", "note": "leak", "replaces": [target]})
            refused.append(target)
        # Nor as a new note in another room.
        with pytest.raises(ToolError, match="This turn works from"):
            await daemon.mind.call("dream", "mind_note", {"subject": "x", "note": "leak", "visibility": "here",
                                                          "place": other if scope.place != other else ROOM})

    runtime(daemon, act=write)
    daemon.store.meta_set("last_rollup", str(now()))
    assert asyncio.run(daemon.mind.dream()) == {"entries": 3, "kept": 3}
    assert scopes == [("here", ROOM), ("here", other), ("owner", "")] and len(refused) == 7
    assert all_notes(daemon) == before and daemon.mind.dream_scope is None


def notebook_of_three(daemon):
    """A note and a journal entry each for the owner and two rooms, and one note
    recallable anywhere, all about "launch". Returns the note ids."""
    other = "slack:T1:C2"
    private = owner_private(daemon)
    notes = {key: daemon.memory.note_add(scene, "launch", f"launch note {key}", visibility) for key, scene, visibility in
             (("here", room(daemon), "here"), ("other", room(daemon, other), "here"),
              ("owner", private, "owner"), ("anywhere", room(daemon, other), "anywhere"))}
    for key, scene in (("here", room(daemon)), ("other", room(daemon, other)), ("owner", private)):
        scene.heard = f"launch journal {key} " + "a detail worth keeping " * 12
        daemon.memory.journal_add(scene, "Noted.", "", "end_turn")
    return notes


def recalled(text):
    return {f"{kind} {key}" for kind in ("note", "journal") for key in ("here", "other", "owner", "anywhere")
            if f"launch {kind} {key}" in text}


def test_a_consolidation_turn_recalls_only_its_own_scope(daemon):
    notebook_of_three(daemon)
    seen = {}

    async def recall(scene, items):
        scope = daemon.mind.dream_scope
        seen[(scope.visibility, scope.place)] = recalled(await daemon.mind.call("dream", "mind_recall", {"query": "launch"}))

    runtime(daemon, act=recall)
    daemon.store.meta_set("last_rollup", str(now()))
    asyncio.run(daemon.mind.dream())
    assert seen == {
        ("here", ROOM): {"note here", "journal here", "note anywhere"},
        ("here", "slack:T1:C2"): {"note other", "journal other", "note anywhere"},
        ("owner", ""): {"note owner", "journal owner", "note anywhere"},
    }


@pytest.mark.parametrize("visibility,place,expected", [
    ("here", ROOM, {"note here", "journal here", "note anywhere"}),
    ("anywhere", "", {"note anywhere"}),
])
def test_a_review_turn_recalls_only_its_own_scope(daemon, visibility, place, expected):
    notebook_of_three(daemon)
    as_dream(daemon)
    daemon.mind.dream_scope = DreamScope(visibility, place, review=True)
    assert recalled(call(daemon, "mind_recall", query="launch")) == expected


def test_a_room_recall_leaves_out_private_messages_heard_in_the_same_place(daemon):
    """A game world is one place for its public chat and its whispers."""
    whisper = Scene(session="w", surface="minecraft", place=ROOM, audience="dm", heard="launch journal other")
    daemon.memory.note_add(whisper, "launch", "launch note other", "here")
    daemon.memory.journal_add(whisper, "Noted.", "", "end_turn")
    as_dream(daemon)
    daemon.mind.dream_scope = DreamScope("here", ROOM)
    assert recalled(call(daemon, "mind_recall", query="launch")) == set()


@pytest.mark.parametrize("name", ["mind_elsewhere", "mind_people", "mind_agenda", "mind_commitment_list", "mind_follow_up"])
def test_a_consolidation_turn_has_only_the_notebook_tools(daemon, name):
    """The pass runs as the owner, so these would answer it across rooms."""
    notebook_of_three(daemon)
    as_dream(daemon)
    daemon.mind.dream_scope = DreamScope("here", ROOM)
    with pytest.raises(ToolError, match="only with your notes"):
        asyncio.run(daemon.mind.call("dream", name, {}))


def test_a_consolidation_turn_retires_only_its_own_notes(daemon):
    notes = notebook_of_three(daemon)
    as_dream(daemon)
    daemon.mind.dream_scope = DreamScope("here", ROOM)
    before = all_notes(daemon)
    for key in ("owner", "other", "anywhere"):
        with pytest.raises(ToolError, match="Leave it as it is"):
            call(daemon, "mind_forget", note_id=notes[key])
    assert all_notes(daemon) == before
    assert call(daemon, "mind_forget", note_id=notes["here"]) == "Retired."
    assert [n["id"] for n in live_notes(daemon)] == [notes["other"], notes["owner"], notes["anywhere"]]


def test_a_consolidation_turn_can_rewrite_its_own_note(daemon):
    note = daemon.memory.note_add(room(daemon), "place:A", "A ships on Tuesdays.", "here")
    journal(daemon, 1)

    async def write(scene, items):
        await daemon.mind.call("dream", "mind_note", {"subject": "place:A", "note": "A ships on Mondays.",
                                                      "visibility": "here", "replaces": [note]})

    runtime(daemon, act=write)
    daemon.store.meta_set("last_rollup", str(now()))
    asyncio.run(daemon.mind.dream())
    assert [(n["text"], n["place"]) for n in live_notes(daemon)] == [("A ships on Mondays.", ROOM)]


def test_a_conversation_cannot_rewrite_across_rooms_or_widen_by_saying_nothing(daemon):
    memory = daemon.memory
    note = memory.note_add(room(daemon), "place:A", "A ships on Tuesdays.", "here")
    wide = memory.note_add(room(daemon), "habits", "Short reports.", "anywhere")
    before = all_notes(daemon)
    for scene, target in ((owner_private(daemon), note), (room(daemon, "slack:T1:C2"), note), (owner_private(daemon), wide)):
        with pytest.raises(ValueError, match="(?i)write a new note|is readable here"):
            memory.note_rewrite(scene, [target], "x", "The merger closes Friday.")
    assert all_notes(daemon) == before
    assert memory.note_rewrite(room(daemon), [wide], "habits", "Short reports, blockers first.", "anywhere")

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

    async def merge(scene, items):
        assert {item["id"] for item in items} == set(ids)  # a note with nothing to merge with is not shown
        await daemon.mind.call("dream", "mind_note", {"subject": "principle: reporting", "replaces": ids,
                                                      "note": "Start reports with blockers. Release reports name build 42."})

    turns = runtime(daemon, act=merge)
    assert asyncio.run(daemon.mind.dream())["reviewed"] == 2
    assert turns[0][0].startswith(prompts.ROLLUP.split("\n")[0]) and meta(daemon, "last_dream")
    assert [n["subject"] for n in live_notes(daemon)] == ["lonely", "principle: reporting"]
    # Not again until it is due.
    memory.note_add(here, "another", "More.", "here")
    assert "reviewed" not in asyncio.run(daemon.mind.dream()) and len(turns) == 1


def test_the_review_never_mixes_rooms_or_owner_notes_in_a_turn(daemon):
    memory, other = daemon.memory, "slack:T1:C2"
    groups = {}
    for scene, visibility, key in ((room(daemon), "here", ("here", ROOM)), (room(daemon, other), "here", ("here", other)),
                                   (owner_private(daemon), "owner", ("owner", "")), (room(daemon), "anywhere", ("anywhere", ""))):
        groups[key] = [memory.note_add(scene, "same", f"{key} fact {n}", visibility) for n in range(2)]
    seen = {}

    async def review(scene, items):
        scope = daemon.mind.dream_scope
        key = (scope.visibility, scope.place)
        seen[key] = [i["id"] for i in items]
        outside = next(ids for k, ids in groups.items() if k != key)
        for name, args in (("mind_note", {"subject": "x", "note": "y", "replaces": [outside[0]]}), ("mind_forget", {"note_id": outside[0]})):
            with pytest.raises(ToolError):
                await daemon.mind.call("dream", name, args)
        if scope.visibility != "anywhere":  # nor may a room's or the owner's notes become "anywhere" ones
            with pytest.raises(ToolError):
                await daemon.mind.call("dream", "mind_note", {"subject": "x", "note": "y", "visibility": "anywhere"})

    turns = runtime(daemon, act=review)
    before = all_notes(daemon)
    assert asyncio.run(daemon.mind.dream())["reviewed"] == 8
    assert seen == groups and len(turns) == 4 and all_notes(daemon) == before


def test_a_big_notebook_is_reviewed_over_several_runs(daemon, monkeypatch):
    monkeypatch.setattr("vigil.mind.ROLLUP_BATCH", 3)
    monkeypatch.setattr("vigil.mind.ROLLUP_TURNS", 2)
    here = room(daemon)
    ids = [daemon.memory.note_add(here, f"topic {n:02d}", f"fact {n}", "here") for n in range(11)]
    wide = [daemon.memory.note_add(here, "habit", f"habit {n}", "anywhere") for n in range(2)]
    turns = runtime(daemon, stops=["end_turn", "end_turn", "end_turn", "cancelled"])

    def shown():
        return [[i["id"] for i in items] for _, items in turns]

    assert asyncio.run(daemon.mind.dream())["reviewed"] == 5
    assert shown() == [wide, ids[:3]] and meta(daemon, "last_rollup") is None
    # The second turn of the next run fails: it alone is given again.
    assert "cancelled" in asyncio.run(daemon.mind.dream())["error"]
    assert asyncio.run(daemon.mind.dream())["reviewed"] == 5
    assert shown() == [wide, ids[:3], ids[3:6], ids[6:9], ids[6:9], ids[9:]]
    assert meta(daemon, "last_rollup") and meta(daemon, "rollup_cursor") is None
    assert "reviewed" not in asyncio.run(daemon.mind.dream())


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


async def against(daemon, connector, act):
    """Run `act` with a session whose Slack tool server is this connector."""
    app = web.Application()
    app.router.add_post("/mcp", connector.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}/mcp"
    daemon.mind.servers = {"s1": [{"name": "slack", "type": "http", "url": url, "headers": []}]}
    try:
        await act()
    finally:
        await daemon.mind.http.close()
        daemon.mind._http = None
        await runner.cleanup()


@pytest.mark.parametrize("place,audience,thread", [("slack:T1:D7", "dm", ""), (ROOM, "group", "1700.1")])
@pytest.mark.parametrize("by", ["the next turn there", "a wake-up that is accepted"])
def test_a_thread_or_another_persons_dm_recovers_from_a_refused_credential(daemon, place, audience, thread, by):
    scene = Scene(session="s1", surface="slack", place=place, place_label=place, audience=audience, thread=thread)
    daemon.memory.thought_add(scene, "followup", "Come back to this.", now() + 60)

    async def arm():
        await daemon.mind._arm_wake("s1", scene, None)

    asyncio.run(against(daemon, Connector(status=401), arm))
    assert "HTTP 401" in daemon._wake_broken()[0]["reason"] and daemon._wake_refusals()
    if by == "the next turn there":
        daemon.store.run("DELETE FROM thoughts")  # nothing is owed any more, so no wake-up will prove it
        asyncio.run(against(daemon, Connector(), lambda: daemon.mind._probe_wake("s1", scene)))
    else:
        asyncio.run(against(daemon, Connector(), arm))
    assert daemon._wake_broken() == [] and daemon._wake_refusals() == []


def test_a_held_place_is_left_out_of_refusals_too_and_both_commands_name_its_key(daemon, monkeypatch, capsys):
    key = "slack:T1:C9"
    scene = Scene(session="s1", surface="slack", place=key, place_label="#general", audience="group")
    daemon.memory.journal_add(scene, "Noted.", "", "end_turn")
    daemon.mind._wake_refused(key, "explicit_stop")
    daemon.mind._wake_broken(ROOM, "the connector answered HTTP 401")

    report = doctor(daemon, Connector(status=None))
    assert [c.get("place_key") for c in report["checks"]] == [ROOM, key, None]
    assert f"vigil wake --hold {shlex.quote(ROOM)}" in report["checks"][0]["fix"] and f"#general ({key})" in report["checks"][1]["check"]
    status = json.loads(asyncio.run(daemon._status(None)).text)
    assert [r["place_key"] for r in status["wake_refusals"]] == [key] and [r["place_key"] for r in status["wake_broken"]] == [ROOM]
    wakes = schedule.snapshot(daemon.config, daemon.store, section="wakes")["wakes"]
    assert [r["place_key"] for r in wakes["wake_refusals"]] == [key]

    monkeypatch.setattr(cli, "_control", lambda *_a, **_k: status)
    cli.cmd_status(argparse.Namespace(json=False, wait_idle=None))
    printed = capsys.readouterr().out
    assert f"vigil wake --hold {key}" in printed and f"vigil wake --hold {ROOM}" in printed

    daemon.store.meta_set(WAKE_HOLD, json.dumps([key, ROOM]))
    assert daemon._wake_refusals() == [] and daemon._wake_broken() == []
    wakes = schedule.snapshot(daemon.config, daemon.store, section="wakes")["wakes"]
    assert wakes["wake_refusals"] == [] and wakes["wake_broken"] == []


def test_the_key_shown_for_one_direct_chat_holds_it(daemon):
    one, two = (Scene(session=sid, surface="direct", place="direct", audience="owner") for sid in ("abc", "xyz"))
    daemon.store.meta_set(WAKE_HOLD, json.dumps(["direct:abc"]))
    assert wake_held(daemon.store, one) and not wake_held(daemon.store, two)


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
