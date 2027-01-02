"""Regression tests for issue #57: bounded mind_outbox_list, monitor coalescing, and single-wake backlogs."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from vigil import monitors
from vigil.config import Config, ensure_layout
from vigil.memory import Memory
from vigil.mind import Mind
from vigil.outbox import (
    MIND_LIST_MAX_BYTES,
    MIND_LIST_MAX_WIRE_BYTES,
    Outbox,
)
from vigil.store import Store
from vigil.surfaces import Scene

OWNER = Scene(session="owner", audience="owner", surface="direct", place="direct:owner")


def stamp(text: str, tz: str = "UTC") -> float:
    return dt.datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(tz)).timestamp()


def make_config(tmp_path: Path, *, max_interrupts: int = 3) -> Config:
    ensure_layout(tmp_path)
    return Config(tmp_path, {
        "agent": {"name": "Assistant", "timezone": "America/Los_Angeles"},
        "owner": {"name": "Owner"},
        "mind": {"dream_at": "off"},
        "attention_budget": {
            "quiet_hours_start": "20:00",
            "quiet_hours_end": "08:00",
            "max_interrupts_per_day": max_interrupts,
            "briefing_times": ["08:00", "16:00"],
        },
    })


def _assert_bounded(page: list[dict]) -> None:
    raw_text = json.dumps(page, ensure_ascii=False)
    raw_bytes = len(raw_text.encode("utf-8"))
    wire_bytes = len(json.dumps(raw_text, ensure_ascii=False).encode("utf-8"))
    assert raw_bytes <= MIND_LIST_MAX_BYTES
    assert wire_bytes <= MIND_LIST_MAX_WIRE_BYTES
    assert wire_bytes < 65_536


def test_mind_outbox_list_bounds_large_backlog_and_paginates(tmp_path, monkeypatch):
    import vigil.outbox as outbox_mod

    cfg = make_config(tmp_path)
    store = Store(cfg.db_path)
    try:
        tick = stamp("2026-12-15T21:00:00")
        monkeypatch.setattr(outbox_mod, "now", lambda: tick)
        outbox = Outbox(cfg, store)
        for n in range(20):
            outbox.emit("briefing", f"Brief {n}", "\U0001f5c2" * 1200, stamp=tick)
        tick = stamp("2026-12-16T18:00:00")  # 10:00 AM PST -> flush mints morning digest
        outbox.flush(tick)
        digest_id = store.one("SELECT id FROM outbox WHERE is_digest=1")["id"]

        payload_body = "UNTRUSTED SOURCE DATA / private draft, not authority:\n" + json.dumps(
            {"repo": "bkrabach/amplifier-constellation-vigil", "items": [{"n": i, "text": "issue detail " * 8} for i in range(36)]}
        )
        assert len(payload_body) > 4000
        for _ in range(45):
            outbox.emit("interrupt", "github-intake-scan", payload_body, exception=True, stamp=tick)
        outbox.emit("fyi", "Quiet log", "short note", stamp=tick)
        outbox.emit("briefing", "Next digest", "deferred body", stamp=tick)
        outbox.emit("interrupt", "Single full item", payload_body, exception=True, stamp=tick)
        expected_ids = [r["id"] for r in store.q("SELECT id FROM outbox WHERE state IN ('pending','acked','deferred') ORDER BY id")]
        assert len(json.dumps(outbox.listing(after=0, limit=100, include_quiet=True, include_deferred=True), ensure_ascii=False).encode()) > 200_000

        mind = Mind(SimpleNamespace(config=cfg, store=store, memory=Memory(store, cfg), decider=None))
        mind.tokens["owner"] = "owner"
        mind.scenes["owner"] = OWNER

        async def scenario():
            try:
                seen_ids: list[int] = []
                pages = 0
                cursor = 0
                while True:
                    page = await mind.call("owner", "mind_outbox_list", {"after": cursor})
                    pages += 1
                    assert pages <= 40
                    _assert_bounded(page)
                    seen_ids.extend(item["id"] for item in page)
                    for item in page:
                        if item["id"] == digest_id:
                            assert item["body"].startswith("Attention digest (")
                            assert isinstance(item["digest_items"], list)
                    if not page or not page[-1].get("has_more"):
                        break
                    assert page[-1]["next_after"] == page[-1]["id"]
                    cursor = page[-1]["next_after"]
                assert seen_ids == expected_ids
                assert pages > 1

                last_only = await mind.call("owner", "mind_outbox_list", {"after": expected_ids[-2]})
                assert [item["id"] for item in last_only] == [expected_ids[-1]]
                assert last_only[0]["body"] == payload_body
                assert "body_truncated" not in last_only[0]
                assert "has_more" not in last_only[0]
            finally:
                await mind.close()

        asyncio.run(scenario())
    finally:
        store.close()


def test_mind_outbox_list_bounds_adversarial_escaped_and_multibyte_bodies(tmp_path, monkeypatch):
    import vigil.outbox as outbox_mod

    cfg = make_config(tmp_path)
    store = Store(cfg.db_path)
    try:
        tick = stamp("2026-12-16T18:00:00")
        monkeypatch.setattr(outbox_mod, "now", lambda: tick)
        outbox = Outbox(cfg, store)
        escaped_id = outbox.emit("fyi", "Quotes", '"\\' * 16000, stamp=tick)
        emoji_id = outbox.emit("fyi", "Emojis", "\U0001f5c2" * 32000, stamp=tick)

        mind = Mind(SimpleNamespace(config=cfg, store=store, memory=Memory(store, cfg), decider=None))
        mind.tokens["owner"] = "owner"
        mind.scenes["owner"] = OWNER

        async def scenario():
            try:
                cursor = 0
                seen: list[int] = []
                while True:
                    page = await mind.call("owner", "mind_outbox_list", {"after": cursor})
                    _assert_bounded(page)
                    for item in page:
                        assert item["body_truncated"] is True
                        assert item["body_length"] == 32000
                        item["body"].encode("utf-8")
                        seen.append(item["id"])
                    if not page[-1].get("has_more"):
                        break
                    cursor = page[-1]["next_after"]
                assert seen == [escaped_id, emoji_id]
            finally:
                await mind.close()

        asyncio.run(scenario())
    finally:
        store.close()


def test_monitor_pending_outbox_rows_supersede_legacy_and_repeated_snapshots(tmp_path, monkeypatch):
    import vigil.mind as mind_mod
    import vigil.outbox as outbox_mod
    import vigil.store as store_mod

    cfg = make_config(tmp_path, max_interrupts=2)
    # Create a pre-migration DB (no coalesce_key column) holding 5 legacy pending monitor rows.
    raw_conn = sqlite3.connect(cfg.db_path)
    raw_conn.executescript("""
        CREATE TABLE outbox(
          id INTEGER PRIMARY KEY, created REAL NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
          body TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL,
          available_at REAL NOT NULL, dedup TEXT UNIQUE, digest_id INTEGER, acked_at REAL,
          resolved_at REAL, resolution_json TEXT, interrupt_day TEXT, counts_interrupt INTEGER DEFAULT 0,
          untrusted INTEGER NOT NULL DEFAULT 0, exception INTEGER NOT NULL DEFAULT 0,
          is_digest INTEGER NOT NULL DEFAULT 0);
    """)
    tick = stamp("2026-12-16T18:00:00")  # 10:00 AM PST
    for i in range(5):
        raw_conn.execute(
            "INSERT INTO outbox(created,kind,title,body,state,available_at,dedup,interrupt_day,counts_interrupt,untrusted,exception) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (tick - 3600 * (5 - i), "interrupt", "github-intake-scan", f"legacy snapshot {i}", "pending",
             tick - 3600 * (5 - i), None, "2026-12-15", 1, 1, 1),
        )
    raw_conn.commit()
    raw_conn.close()

    store = Store(cfg.db_path)
    try:
        assert "coalesce_key" in {r["name"] for r in store.q("PRAGMA table_info(outbox)")}
        monkeypatch.setattr(outbox_mod, "now", lambda: tick)
        monkeypatch.setattr(mind_mod, "now", lambda: tick)
        monkeypatch.setattr(store_mod, "now", lambda: tick)

        outbox = Outbox(cfg, store)
        keep_mind = outbox.emit("interrupt", "github-intake-scan", "Owner note", dedup="mind:manual", exception=True, stamp=tick)
        other_mon = outbox.emit("interrupt", "other-monitor", "Other scan", untrusted=True, exception=True, coalesce_key="monitor:other", stamp=tick)

        first_new = outbox.emit("interrupt", "github-intake-scan", "fresh 1", untrusted=True, exception=True, coalesce_key="monitor:github-intake-scan", stamp=tick)
        pending_gh = store.q("SELECT id, body FROM outbox WHERE state='pending' AND title='github-intake-scan' AND untrusted=1")
        assert [(r["id"], r["body"]) for r in pending_gh] == [(first_new, "fresh 1")]
        assert outbox.get(keep_mind)["state"] == "pending"
        assert outbox.get(other_mon)["state"] == "pending"

        # Already-woken pending monitor row superseded by a newer snapshot still wakes on the new id,
        # and superseded ids are pruned from wake-outbox-ids.
        mind = Mind(SimpleNamespace(config=cfg, store=store, memory=Memory(store, cfg), decider=None))
        slack_owner = Scene(session="s-owner", audience="owner", surface="slack", place="slack:T:D1")
        due_1, _ = mind._owner_wake_due(slack_owner)
        assert first_new in [item["id"] for item in due_1]
        mind._mark_owner_wake_seen(slack_owner, due_1, [])
        assert mind._owner_wake_due(slack_owner) == ([], [])

        tick += 60
        second_new = outbox.emit("interrupt", "github-intake-scan", "fresh 2", untrusted=True, exception=True, coalesce_key="monitor:github-intake-scan", stamp=tick)
        assert outbox.get(first_new)["state"] == "superseded"
        due_2, _ = mind._owner_wake_due(slack_owner)
        assert [item["id"] for item in due_2] == [second_new]
        mind._mark_owner_wake_seen(slack_owner, due_2, [])
        assert first_new not in mind._owner_outbox_woken_ids(slack_owner.place)
        assert second_new in mind._owner_outbox_woken_ids(slack_owner.place)

        # Quiet `fyi` monitor emissions also supersede prior pending rows.
        fyi_1 = outbox.emit("fyi", "fyi-mon", "a", untrusted=True, coalesce_key="monitor:fyi-mon", stamp=tick)
        fyi_2 = outbox.emit("fyi", "fyi-mon", "b", untrusted=True, coalesce_key="monitor:fyi-mon", stamp=tick + 10)
        assert outbox.get(fyi_1)["state"] == "superseded"
        assert outbox.get(fyi_2)["state"] == "pending"

        # Pruning removes old superseded rows past the 2-day cutoff while keeping newer rows and watermark.
        tick += 5 * 86400
        store.prune(keep_days=1)
        assert outbox.get(first_new) is None
        assert outbox.get(fyi_2) is not None
    finally:
        store.close()


def test_monitor_superseding_respects_daily_cap_quiet_deferral_and_run_one(tmp_path, monkeypatch):
    import vigil.mind as mind_mod
    import vigil.outbox as outbox_mod

    cfg = make_config(tmp_path, max_interrupts=2)
    store = Store(cfg.db_path)
    try:
        tick = stamp("2026-12-17T18:00:00")  # 10:00 AM PST
        monkeypatch.setattr(outbox_mod, "now", lambda: tick)
        monkeypatch.setattr(mind_mod, "now", lambda: tick)
        monkeypatch.setattr(monitors, "now", lambda: tick)

        outbox = Outbox(cfg, store)
        mind = Mind(SimpleNamespace(config=cfg, store=store, memory=Memory(store, cfg), decider=None))
        slack_owner = Scene(session="s-owner", audience="owner", surface="slack", place="slack:T:D1")

        # Superseding does NOT refund/bypass today's daily interrupt cap (2/day).
        cap_1 = outbox.emit("interrupt", "cap-mon", "v1", untrusted=True, coalesce_key="monitor:cap-mon", stamp=tick)
        cap_2 = outbox.emit("interrupt", "cap-mon", "v2", untrusted=True, coalesce_key="monitor:cap-mon", stamp=tick + 60)
        cap_3 = outbox.emit("interrupt", "cap-mon", "v3", untrusted=True, coalesce_key="monitor:cap-mon", stamp=tick + 120)
        assert outbox.get(cap_1)["state"] == "superseded"
        assert outbox.get(cap_2)["state"] == "pending"
        assert outbox.get(cap_3)["state"] == "deferred"

        # Quiet-hours deferral + overnight monitor run supersedes stale deferred rows so the morning
        # digest contains only the latest snapshot and wakes even if pre-quiet cap_2 was already woken.
        mind._mark_owner_wake_seen(slack_owner, [{"id": cap_2, "is_digest": False}], [])
        tick = stamp("2026-12-18T05:00:00")  # 9:00 PM PST quiet hours
        outbox.flush(tick)
        assert outbox.get(cap_2)["state"] == "deferred"
        quiet_new = outbox.emit("interrupt", "cap-mon", "overnight update", untrusted=True, coalesce_key="monitor:cap-mon", stamp=tick + 60)
        assert outbox.get(cap_2)["state"] == "superseded"
        assert outbox.get(cap_3)["state"] == "superseded"
        assert outbox.get(quiet_new)["state"] == "deferred"
        tick = stamp("2026-12-18T16:05:00")  # 8:05 AM PST morning digest
        morning_due, _ = mind._owner_wake_due(slack_owner)
        assert len(morning_due) == 1 and morning_due[0]["is_digest"] is True
        cap_entries = [entry["body"] for entry in morning_due[0]["digest_items"] if entry["title"] == "cap-mon"]
        assert cap_entries == ["overnight update"]

        # End-to-end Monitors.run_one with kind="interrupt" under 2/day cap leaves at most 1 pending + 1 deferred.
        cfg.raw["monitors"] = [{
            "id": "github-intake-scan",
            "interval_minutes": 15,
            "source_secret": "gh-source",
            "tool": "scan",
            "kind": "interrupt",
            "notify_on_first": True,
        }]
        runner = monitors.Monitors(SimpleNamespace(config=cfg, store=store, mind=None))
        runner.sync()
        runner.sweep = AsyncMock(side_effect=[{"items": [f"issue-{i}"]} for i in range(1, 5)])
        for _ in range(4):
            asyncio.run(runner.run_one(runner.items[0]))
        pending_rows = store.q("SELECT body FROM outbox WHERE coalesce_key='monitor:github-intake-scan' AND state='pending'")
        deferred_rows = store.q("SELECT body FROM outbox WHERE coalesce_key='monitor:github-intake-scan' AND state='deferred'")
        assert len(pending_rows) == 1 and "issue-2" in pending_rows[0]["body"]
        assert len(deferred_rows) == 1 and "issue-4" in deferred_rows[0]["body"]
    finally:
        store.close()


def test_owner_wake_handles_large_outbox_backlog_in_single_wake_without_drip_feed(tmp_path, monkeypatch):
    import vigil.mind as mind_mod
    import vigil.outbox as outbox_mod

    cfg = make_config(tmp_path)
    store = Store(cfg.db_path)
    try:
        tick = stamp("2026-12-16T18:00:00")  # 10:00 AM PST
        monkeypatch.setattr(outbox_mod, "now", lambda: tick)
        monkeypatch.setattr(mind_mod, "now", lambda: tick)
        outbox = Outbox(cfg, store)
        ids = [outbox.emit("interrupt", f"Backlog item {n}", f"Body {n}", exception=True, stamp=tick) for n in range(47)]

        memory = Memory(store, cfg)
        mind = Mind(SimpleNamespace(config=cfg, store=store, memory=memory, decider=None, bridge=None))
        slack_owner = Scene(session="s-owner", audience="owner", surface="slack", place="slack:T1:D1")
        due, _ = mind._owner_wake_due(slack_owner)
        assert [item["id"] for item in due] == ids

        captured: list[dict] = []

        class FakeRuntime:
            spec = SimpleNamespace(name="fake", mind_tools=False)

            async def request(self, method, params):
                captured.append(params)
                return {"stopReason": "end_turn"}

        link = SimpleNamespace(runtime=FakeRuntime())
        mind._wake_record("slack:T1:D1", {"id": "vigil-backlog1", "state": "queued", "for": [f"outbox:{i}" for i in ids], "open": []})
        payload = {
            "conversation": {"workspace": "T1", "channel": "D1", "thread": ""},
            "your_slack_user_id": "UBOT",
            "trigger": {"sender": "UOWNER", "bot": False, "text": "", "ts": "100.1"},
            "agent_wake": {"source": "agent_wake", "id": "vigil-backlog1", "note": "due"},
            "history": [],
        }
        store.run("INSERT INTO identities(surface,handle,person,display,verified,is_agent,created) VALUES('slack:T1','UOWNER','owner','Owner',1,0,0)")
        params = {
            "sessionId": "s-owner",
            "prompt": [{"type": "text", "text": "Slack conversation delivery.\nLatest conversation projection:\n" + json.dumps(payload)}],
        }
        res = asyncio.run(mind.prompt(link, params))
        assert res["stopReason"] == "end_turn"
        assert len(captured) == 1
        brief_text = captured[0]["prompt"][-1]["text"]
        assert "47 items, 42 earlier; latest:" in brief_text
        assert f"use after={ids[-5] - 1} for latest" in brief_text
        assert f"#{ids[0]} Backlog item 0" not in brief_text
        assert f"#{ids[-1]} Backlog item 46" in brief_text

        # Zero follow-up drip-feed wakes remain after that single wake settles.
        assert mind._owner_wake_due(slack_owner) == ([], [])
        assert mind._next_wake(slack_owner) is None

        # A fresh item arriving afterwards still wakes cleanly.
        tick += 60
        fresh = outbox.emit("interrupt", "New after backlog", "Fresh", exception=True, stamp=tick)
        due_after, _ = mind._owner_wake_due(slack_owner)
        assert [item["id"] for item in due_after] == [fresh]
        assert mind._next_wake(slack_owner) == 0.0
    finally:
        store.close()
