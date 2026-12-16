"""Owner-only delivery queue. Local receipts are never evidence of a human reading.

No provider send tool lives here. Consumers poll using an explicitly paired token,
deduplicate by id, and ack or resolve only after their own delivery/decision boundary.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from zoneinfo import ZoneInfo

from .config import Config
from .mcp import ToolError
from .store import Store, now

KINDS = ("briefing", "decision", "interrupt", "fyi")


def resolve(store: Store, ident: int, resolution: dict) -> bool:
    """First decision wins; linked snapshot release commits with the owner receipt."""
    from .handoffs import resolve_decision

    if isinstance(ident, bool) or not isinstance(ident, int) or not 1 <= ident <= 2**63 - 1:
        raise ToolError("Invalid outbox id.")
    with store.transaction():
        row = store.one("SELECT * FROM outbox WHERE id=?", (ident,))
        if not row:
            return False
        if row["state"] == "resolved":
            if json.loads(row["resolution_json"]) != resolution:
                raise ToolError("This item already has a different resolution.")
            return True
        choice = resolution.get("choice")
        if row["kind"] == "decision" and choice not in json.loads(row["options_json"]):
            raise ToolError("Choose one of this decision's concrete options.")
        resolve_decision(store, ident, choice)
        store.run("UPDATE outbox SET state='resolved',resolved_at=?,resolution_json=? WHERE id=?",
                  (now(), json.dumps(resolution), ident))
    return True


def clock(value: str) -> tuple[int, int]:
    parsed = dt.datetime.strptime(value, "%H:%M")
    return parsed.hour, parsed.minute


def next_wall(stamp: float, times: list[str], zone: ZoneInfo) -> float:
    """Next real occurrence; a DST gap is skipped, a fold's first occurrence wins."""
    local = dt.datetime.fromtimestamp(stamp, zone)
    candidates = []
    for day in range(4):
        date = local.date() + dt.timedelta(days=day)
        for value in times:
            hour, minute = clock(value)
            wall = dt.datetime.combine(date, dt.time(hour, minute), zone)
            roundtrip = dt.datetime.fromtimestamp(wall.timestamp(), zone)
            if roundtrip.replace(tzinfo=None) != wall.replace(tzinfo=None):
                continue
            if wall.timestamp() > stamp:
                candidates.append(wall.timestamp())
    if not candidates:
        raise ValueError("No future briefing/schedule time.")
    return min(candidates)


class Outbox:
    def __init__(self, config: Config, store: Store):
        self.config, self.store = config, store
        self.zone = ZoneInfo(config.timezone)
        self.budget = config.get("attention_budget", {}) or {}
        self.start = clock(self.budget.get("quiet_hours_start", "20:00"))
        self.end = clock(self.budget.get("quiet_hours_end", "08:00"))
        self.times = self.budget.get("briefing_times", ["08:00", "16:00"])
        if not isinstance(self.times, list) or not self.times:
            raise ValueError("briefing_times must contain at least one HH:MM.")
        for value in self.times:
            clock(value)
        self.cap = self.budget.get("max_interrupts_per_day", 3)
        if isinstance(self.cap, bool) or not isinstance(self.cap, int) or self.cap < 0:
            raise ValueError("max_interrupts_per_day must be a nonnegative integer.")
        for name in ("exception_senders", "exception_keywords"):
            values = self.budget.get(name, [])
            if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
                raise ValueError(f"{name} must be a list of nonempty strings.")
        self.next_digest(now())  # reject an unreachable digest schedule at startup

    def source_exception(self, sender: str, compared: str) -> bool:
        """Owner-opted source policy for *notification only*, never execution authority.

        Not offered as a model tool argument. Sender must come from an operator-chosen
        source field; keywords are literal case-insensitive matches, off by default.
        """
        senders = self.budget.get("exception_senders", []) or []
        keywords = self.budget.get("exception_keywords", []) or []
        return bool(sender and sender.casefold() in {s.casefold() for s in senders if isinstance(s, str)}) or any(
            isinstance(word, str) and word.strip() and word.casefold() in compared.casefold() for word in keywords)

    def quiet(self, stamp: float) -> bool:
        local = dt.datetime.fromtimestamp(stamp, self.zone)
        value = local.hour, local.minute
        return (self.start <= value < self.end) if self.start < self.end else (
            value >= self.start or value < self.end) if self.start != self.end else False

    def next_digest(self, stamp: float) -> float:
        for _ in range(16):
            stamp = next_wall(stamp, self.times, self.zone)
            if not self.quiet(stamp):
                return stamp
        raise ValueError("All briefing_times fall in quiet hours.")

    def emit(self, kind: str, title: str, body: str, *, options: list[str] | None = None,
             dedup: str | None = None, stamp: float | None = None,
             exception: bool = False, untrusted: bool = False,
             coalesce_key: str | None = None) -> int:
        """exception is an operator/source-policy verdict, never a mind-tool argument."""
        stamp = now() if stamp is None else stamp
        options = options or []
        if kind not in KINDS or not isinstance(title, str) or not title.strip() or len(title) > 500:
            raise ToolError("Give a supported kind and a title of 1–500 characters.")
        if not isinstance(body, str) or len(body) > 32000:
            raise ToolError("body must be text, at most 32000 characters.")
        if not isinstance(options, list) or len(options) > 12 or any(not isinstance(o, str) or len(o) > 1000 for o in options):
            raise ToolError("options must contain at most 12 short strings.")
        if kind == "decision" and (len({o.strip() for o in options}) < 2 or any(not o.strip() for o in options)):
            raise ToolError("A decision needs at least two concrete options.")
        if not math.isfinite(stamp):
            raise ToolError("Invalid time.")
        # One non-awaiting transaction also serializes the budget across local callers.
        owns_transaction = not self.store.db.in_transaction
        if owns_transaction:
            self.store.run("BEGIN IMMEDIATE")
        try:
            if dedup:
                old = self.store.one("SELECT id FROM outbox WHERE dedup=?", (dedup,))
                if old:
                    if owns_transaction:
                        self.store.run("COMMIT")
                    return old["id"]
            day = dt.datetime.fromtimestamp(stamp, self.zone).date().isoformat()
            spent = self.store.one("SELECT count(*) AS n FROM outbox WHERE interrupt_day=? AND counts_interrupt=1", (day,))["n"]
            interrupting = kind in ("interrupt", "decision")
            defer = not exception and (self.quiet(stamp) or (interrupting and spent >= self.cap))
            state = "deferred" if kind == "briefing" or (kind != "fyi" and defer) else "pending"
            available = self.next_digest(stamp) if state == "deferred" else stamp
            if state == "deferred" and coalesce_key:
                # Replace the latest deferred snapshot for the same monitor/digest window
                # rather than stacking duplicate raw blobs overnight.
                window_dedup = f"{coalesce_key}:window:{int(available)}"
                existing = self.store.one(
                    "SELECT id, state FROM outbox WHERE dedup=?", (window_dedup,))
                if existing and existing["state"] == "deferred":
                    self.store.run(
                        "UPDATE outbox SET created=?,title=?,body=?,options_json=?,untrusted=?,exception=? WHERE id=?",
                        (stamp, title, body, json.dumps(options), int(untrusted), int(exception), existing["id"]))
                    if owns_transaction:
                        self.store.run("COMMIT")
                    return existing["id"]
                if dedup is None and not existing:
                    dedup = window_dedup
            ident = self.store.run(
                "INSERT INTO outbox(created,kind,title,body,options_json,state,available_at,dedup,interrupt_day,counts_interrupt,untrusted,exception) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (stamp, kind, title, body, json.dumps(options), state, available, dedup, day,
                 int(interrupting and state == "pending"), int(untrusted), int(exception)))
            if owns_transaction:
                self.store.run("COMMIT")
            return ident
        except BaseException:
            if owns_transaction:
                self.store.run("ROLLBACK")
            raise

    def flush(self, stamp: float | None = None) -> None:
        stamp = now() if stamp is None else stamp
        if self.quiet(stamp):
            # Recheck at the delivery boundary, including items staged before laptop sleep.
            self.store.run("UPDATE outbox SET state='deferred',available_at=? WHERE state='pending' AND kind!='fyi' AND exception=0",
                           (self.next_digest(stamp),))
            return
        self.store.run("BEGIN IMMEDIATE")
        try:
            # An old unacknowledged card carried over by sleep also reserves today's
            # budget, rather than appearing on top of all of today's new cards.
            day = dt.datetime.fromtimestamp(stamp, self.zone).date().isoformat()
            spent = self.store.one("SELECT count(*) AS n FROM outbox WHERE interrupt_day=? AND counts_interrupt=1", (day,))["n"]
            for row in self.store.q("SELECT id FROM outbox WHERE state='pending' AND counts_interrupt=1 AND exception=0 "
                                    "AND interrupt_day!=? AND available_at<=? ORDER BY id", (day, stamp)):
                if spent >= self.cap:
                    self.store.run("UPDATE outbox SET state='deferred',available_at=? WHERE id=?", (self.next_digest(stamp), row["id"]))
                else:
                    self.store.run("UPDATE outbox SET interrupt_day=? WHERE id=?", (day, row["id"]))
                    spent += 1
            # A suspended laptop gets one bounded catch-up digest, not a burst of pings.
            candidates = self.store.q("SELECT * FROM outbox WHERE state='deferred' AND available_at<=? ORDER BY id LIMIT 20", (stamp,))
            entries, rows = [], []
            for row in candidates:
                entry = {"id": row["id"], "kind": row["kind"], "title": row["title"],
                         "body": row["body"][:1000], "preview_truncated": len(row["body"]) > 1000,
                         "options": json.loads(row["options_json"]), "untrusted": bool(row["untrusted"])}
                if len(json.dumps([*entries, entry], ensure_ascii=False).encode()) > 60000:
                    break
                entries.append(entry)
                rows.append(row)
            if entries:
                ident = self.store.run(
                    "INSERT INTO outbox(created,kind,title,body,state,available_at,untrusted,is_digest) VALUES(?,?,?,?,?,?,?,1)",
                    (stamp, "briefing", "Your attention digest", json.dumps(entries, ensure_ascii=False),
                     "pending", stamp, int(any(r["untrusted"] for r in rows))))
                for row in rows:
                    self.store.run("UPDATE outbox SET state='digested',digest_id=? WHERE id=?", (ident, row["id"]))
                # A large backlog produces at most one bounded digest per scheduled time.
                self.store.run("UPDATE outbox SET available_at=? WHERE state='deferred' AND available_at<=?",
                               (self.next_digest(stamp), stamp))
            self.store.run("COMMIT")
        except BaseException:
            self.store.run("ROLLBACK")
            raise

    def decode(self, row) -> dict:
        result = dict(row)
        result["options"] = json.loads(result.pop("options_json"))
        result["resolution"] = json.loads(result.pop("resolution_json") or "null")
        result["notify"] = (result["kind"] != "fyi" and result["state"] == "pending"
                            and result["available_at"] <= now() and (bool(result["exception"]) or not self.quiet(now())))
        result["untrusted"], result["exception"] = bool(result["untrusted"]), bool(result["exception"])
        result["is_digest"] = bool(result["is_digest"])
        result["digest_items"] = json.loads(result["body"]) if result["is_digest"] else None
        result["audience_scope"] = "owner"
        return result

    def listing(self, *, after: int = 0, limit: int = 50, include_quiet: bool = False,
                include_deferred: bool = False) -> list[dict]:
        self.flush()
        bounded_after = max(0, min(2**63 - 1, after))
        bounded_limit = max(1, min(100, limit))
        if include_deferred:
            return [self.decode(row) for row in self.store.q(
                "SELECT * FROM outbox WHERE id>? AND state IN ('pending','acked','deferred') "
                "AND (kind!='fyi' OR ?) ORDER BY id LIMIT ?",
                (bounded_after, int(include_quiet), bounded_limit))]
        return [self.decode(row) for row in self.store.q(
            "SELECT * FROM outbox WHERE id>? AND state IN ('pending','acked') AND available_at<=? "
            "AND (kind!='fyi' OR ?) ORDER BY id LIMIT ?",
            (bounded_after, now(), int(include_quiet), bounded_limit))]

    def schedule_summary(self, *, stamp: float | None = None) -> dict:
        at = now() if stamp is None else stamp
        day = dt.datetime.fromtimestamp(at, self.zone).date().isoformat()
        spent = self.store.one(
            "SELECT count(*) AS n FROM outbox WHERE interrupt_day=? AND counts_interrupt=1", (day,)
        )["n"]
        counts = {
            row["state"]: row["n"]
            for row in self.store.q(
                "SELECT state, count(*) AS n FROM outbox WHERE state IN ('pending','deferred','acked') GROUP BY state"
            )
        }
        next_at = self.next_digest(at)
        return {
            "timezone": self.config.timezone,
            "quiet_hours_start": f"{self.start[0]:02d}:{self.start[1]:02d}",
            "quiet_hours_end": f"{self.end[0]:02d}:{self.end[1]:02d}",
            "in_quiet_hours": self.quiet(at),
            "briefing_times": list(self.times),
            "next_briefing_at": dt.datetime.fromtimestamp(next_at, self.zone).isoformat(timespec="seconds"),
            "max_interrupts_per_day": self.cap,
            "interrupts_used_today": spent,
            "outbox_pending": counts.get("pending", 0),
            "outbox_deferred": counts.get("deferred", 0),
            "outbox_acked": counts.get("acked", 0),
        }

    def get(self, ident: int) -> dict | None:
        if ident < 1 or ident > 2**63 - 1:
            raise ToolError("Invalid outbox id.")
        row = self.store.one("SELECT * FROM outbox WHERE id=?", (ident,))
        return self.decode(row) if row else None

    def transition(self, ident: int, action: str, resolution: dict | None = None) -> dict | None:
        self.get(ident)  # validates the SQLite integer range
        row = self.store.one("SELECT * FROM outbox WHERE id=?", (ident,))
        if not row:
            return None
        if action == "resolve":
            resolve(self.store, ident, resolution or {})
        elif action == "ack" and row["state"] == "pending":
            self.store.run("UPDATE outbox SET state='acked',acked_at=? WHERE id=?", (now(), ident))
        elif action == "ack" and row["state"] == "digested":
            # A child receipt must not put it back into the new-items listing
            # beside its digest. Preserve the publication state and record ack.
            self.store.run("UPDATE outbox SET acked_at=COALESCE(acked_at,?) WHERE id=?", (now(), ident))
        return self.decode(self.store.one("SELECT * FROM outbox WHERE id=?", (ident,)))

    def resolve(self, ident: int, resolution: dict) -> dict | None:
        return self.transition(ident, "resolve", resolution)
