"""Durable state: the event inbox, people, notes, journal, held thoughts, tasks and
the decision log. One SQLite file per agent, written only by the daemon.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from collections.abc import Iterable

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

-- Event inbox. Every trigger (a prompt, a due timer, a finished task) is a row first,
-- so a restarted daemon can see what was in flight.
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, session TEXT, place TEXT,
  status TEXT NOT NULL, dedup TEXT UNIQUE, data TEXT, started REAL, finished REAL, result TEXT);
CREATE INDEX IF NOT EXISTS events_status ON events(status, ts);

CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, created REAL, updated REAL, runtime TEXT, surface TEXT, place TEXT,
  place_label TEXT, thread TEXT, audience TEXT, turns INTEGER DEFAULT 0, effort TEXT);

CREATE TABLE IF NOT EXISTS people(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, is_owner INTEGER DEFAULT 0, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS identities(
  surface TEXT NOT NULL, handle TEXT NOT NULL, person TEXT NOT NULL, display TEXT,
  verified INTEGER DEFAULT 0, evidence TEXT, is_agent INTEGER DEFAULT 0, created REAL,
  PRIMARY KEY(surface, handle));
CREATE INDEX IF NOT EXISTS identities_person ON identities(person);

-- Notes: what the agent chose to keep. visibility: here | anywhere | owner.
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, subject TEXT NOT NULL, text TEXT NOT NULL,
  visibility TEXT NOT NULL, place TEXT, audience TEXT, person TEXT, source_session TEXT,
  archived INTEGER DEFAULT 0);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(subject, text);

-- Journal: one row per turn in any place. This is the searchable transcript layer.
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, session TEXT, surface TEXT, place TEXT,
  place_label TEXT, thread TEXT, audience TEXT, actor TEXT, actor_name TEXT, people TEXT,
  mode TEXT, heard TEXT, said TEXT, did TEXT, stop TEXT, salience REAL, consolidated INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS journal_place ON journal(place, ts);
CREATE INDEX IF NOT EXISTS journal_actor ON journal(actor, ts);
CREATE VIRTUAL TABLE IF NOT EXISTS journal_fts USING fts5(heard, said);

-- Held thoughts and follow-ups: things to bring up with someone, somewhere, later.
CREATE TABLE IF NOT EXISTS thoughts(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,
  person TEXT, place TEXT, place_label TEXT, audience TEXT, scope TEXT NOT NULL DEFAULT 'here',
  due REAL NOT NULL, state TEXT NOT NULL, origin_session TEXT, delivered REAL,
  delivered_session TEXT, every_seconds INTEGER, data TEXT);
CREATE INDEX IF NOT EXISTS thoughts_state ON thoughts(state, due);

-- Background work delegated to a runtime outside any conversation turn.
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, goal TEXT NOT NULL, runtime TEXT, state TEXT NOT NULL,
  origin_session TEXT, place TEXT, place_label TEXT, person TEXT, audience TEXT, session TEXT,
  result TEXT, started REAL, finished REAL, continuations INTEGER DEFAULT 0, error TEXT);

CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, purpose TEXT, backend TEXT, ms INTEGER,
  ok INTEGER, answers TEXT, error TEXT);

-- Private proactive state. Credentials and source descriptors never enter these rows.
CREATE TABLE IF NOT EXISTS monitors(
  id TEXT PRIMARY KEY, config_hash TEXT NOT NULL, next_run REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'idle', last_checked REAL, last_fingerprint TEXT,
  last_compared_json TEXT, cursor TEXT, last_error TEXT);
CREATE TABLE IF NOT EXISTS commitments(
  id INTEGER PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL,
  title TEXT NOT NULL, counterparty TEXT NOT NULL DEFAULT '', source_ref TEXT NOT NULL DEFAULT '',
  due_at REAL, next_check_at REAL, status TEXT NOT NULL DEFAULT 'open',
  blocking_decision TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
  audience_scope TEXT NOT NULL DEFAULT 'owner');
CREATE INDEX IF NOT EXISTS commitments_due ON commitments(status, due_at);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY, created REAL NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
  body TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL,
  available_at REAL NOT NULL, dedup TEXT UNIQUE, digest_id INTEGER, acked_at REAL,
  resolved_at REAL, resolution_json TEXT, interrupt_day TEXT, counts_interrupt INTEGER DEFAULT 0,
  untrusted INTEGER NOT NULL DEFAULT 0, exception INTEGER NOT NULL DEFAULT 0,
  is_digest INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS outbox_state ON outbox(state, available_at);

-- Explicit snapshots, never a grant to read the owner's underlying memory.
CREATE TABLE IF NOT EXISTS handoffs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL CHECK(direction IN ('personal_to_team','team_to_personal')),
  source_space TEXT NOT NULL, target_space TEXT NOT NULL, title TEXT NOT NULL,
  summary TEXT NOT NULL, context_json TEXT NOT NULL, redactions_json TEXT NOT NULL,
  artifact_urls_json TEXT NOT NULL, open_questions_json TEXT NOT NULL,
  state TEXT NOT NULL, sha256 TEXT NOT NULL, outbox_id INTEGER,
  untrusted INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
  decided_at REAL, consumed_at REAL);
CREATE INDEX IF NOT EXISTS handoffs_target ON handoffs(target_space, direction, state, id);
CREATE UNIQUE INDEX IF NOT EXISTS handoffs_outbox ON handoffs(outbox_id);
"""


def now() -> float:
    return time.time()


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if "tools_seen" not in {row["name"] for row in self.q("PRAGMA table_info(sessions)")}:
            self.run("ALTER TABLE sessions ADD COLUMN tools_seen REAL")
        if not self.meta_get("tools_seen_backfilled"):
            # Sessions from before this was recorded are unknown, not broken.
            self.run("UPDATE sessions SET tools_seen=COALESCE(tools_seen, updated, created) WHERE turns>=1")
            self.meta_set("tools_seen_backfilled", "1")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def transaction(self):
        """One non-awaiting write boundary; nested operations join their caller."""
        owns_transaction = not self.db.in_transaction
        if owns_transaction:
            self.run("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if owns_transaction:
                self.run("ROLLBACK")
            raise
        else:
            if owns_transaction:
                self.run("COMMIT")

    # ---- helpers -------------------------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.db.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.db.execute(sql, tuple(args)).fetchone()

    def run(self, sql: str, args: Iterable[Any] = ()) -> int:
        cursor = self.db.execute(sql, tuple(args))
        return cursor.lastrowid if cursor.lastrowid is not None else 0

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self.run("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ---- inbox ---------------------------------------------------------------------
    def event_begin(self, kind: str, session: str | None, place: str | None, data: dict, dedup: str | None = None) -> int | None:
        """Record a trigger as running. Returns None when the same source event was
        already recorded (the dedup key is the source's own identifier)."""
        try:
            return self.run(
                "INSERT INTO events(ts,kind,session,place,status,dedup,data,started) VALUES(?,?,?,?,?,?,?,?)",
                (now(), kind, session, place, "running", dedup, json.dumps(data), now()),
            )
        except sqlite3.IntegrityError:
            return None

    def event_finish(self, event_id: int | None, status: str, result: dict | None = None) -> None:
        if event_id is None:
            return
        self.run(
            "UPDATE events SET status=?, finished=?, result=? WHERE id=?",
            (status, now(), json.dumps(result or {}), event_id),
        )

    def recover_events(self) -> int:
        """Called at start: anything still 'running' was cut off by a restart. Mark it;
        never replay a prompt whose effects are unknown."""
        cursor = self.db.execute("UPDATE events SET status='interrupted', finished=? WHERE status='running'", (now(),))
        return cursor.rowcount

    def prune(self, keep_days: int = 30) -> None:
        cutoff = now() - keep_days * 86400
        self.run("DELETE FROM events WHERE ts<? AND status!='running'", (cutoff,))
        self.run("DELETE FROM decisions WHERE ts<?", (cutoff,))
        # Retain unresolved decisions and undelivered items. Keep the highest id
        # as a watermark: INTEGER PRIMARY KEY must never reuse a delivery cursor.
        # Today's budget receipts cannot be pruned even with keep_days=0.
        outbox_cutoff = min(cutoff, now() - 2 * 86400)
        self.run("DELETE FROM outbox WHERE created<? AND id<(SELECT max(id) FROM outbox) "
                 "AND (state='resolved' OR (state='acked' AND kind!='decision') "
                 "OR (state='digested' AND acked_at IS NOT NULL AND kind!='decision')) "
                 "AND (digest_id IS NULL OR digest_id NOT IN (SELECT id FROM outbox WHERE is_digest=1)) "
                 "AND id NOT IN (SELECT digest_id FROM outbox WHERE digest_id IS NOT NULL "
                 "AND state NOT IN ('acked','resolved') "
                 "AND NOT (state='digested' AND acked_at IS NOT NULL AND kind!='decision'))", (outbox_cutoff,))

    # ---- sessions ------------------------------------------------------------------
    def session_touch(self, sid: str, **fields: Any) -> None:
        row = self.one("SELECT id FROM sessions WHERE id=?", (sid,))
        if not row:
            self.run("INSERT INTO sessions(id,created,updated) VALUES(?,?,?)", (sid, now(), now()))
        if fields:
            assignments = ", ".join(f"{key}=?" for key in fields)
            self.run(f"UPDATE sessions SET {assignments}, updated=? WHERE id=?", (*fields.values(), now(), sid))

    def session(self, sid: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM sessions WHERE id=?", (sid,))

    # ---- decisions -----------------------------------------------------------------
    def log_decision(self, purpose: str, backend: str, ms: int, ok: bool, answers: Any, error: str | None) -> None:
        self.run(
            "INSERT INTO decisions(ts,purpose,backend,ms,ok,answers,error) VALUES(?,?,?,?,?,?,?)",
            (now(), purpose, backend, ms, int(ok), json.dumps(answers) if answers is not None else None, error),
        )
