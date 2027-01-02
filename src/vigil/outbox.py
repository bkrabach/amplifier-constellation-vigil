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
# Sentinel `available_at` timestamp (2100-01-01T00:00:00Z) used while `briefing_times = []`
# pauses scheduled digests. Re-enabling any briefing time immediately realigns deferred items.
BRIEFING_PAUSED_AT = 4102444800.0
# Bounds for `mind_outbox_list` tool output so ACP `tool_call_update` frames stay
# well below the 65,536-byte connector/runtime limit even after JSON-in-JSON escaping.
MIND_LIST_MAX_BYTES = 24_000
MIND_LIST_MAX_WIRE_BYTES = 36_000
MIND_LIST_ITEM_BODY_BYTES = 6_000
MIND_LIST_DIGEST_ENTRY_BODY_BYTES = 1_000
# Continuation cursors for truncated digests are encoded as nonnegative integers above
# `_DIGEST_CURSOR_BASE` (strictly below 2**53 - 1 for exact JSON/JS integer round-tripping)
# so `mind_outbox_list(after=...)` keeps its fixed integer-only schema.
_DIGEST_CURSOR_BASE = 1_000_000_000_000_000
_DIGEST_CURSOR_STRIDE = 100_000
_DIGEST_CURSOR_MAX_ID = (2**53 - 1 - _DIGEST_CURSOR_BASE) // _DIGEST_CURSOR_STRIDE


def _clip_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", True
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _json_sizes(value: object) -> tuple[int, int]:
    """Return (raw_utf8_bytes, wire_escaped_utf8_bytes) for a JSON tool payload."""
    raw = json.dumps(value, ensure_ascii=False)
    raw_bytes = len(raw.encode("utf-8"))
    wire_bytes = len(json.dumps(raw, ensure_ascii=False).encode("utf-8"))
    return raw_bytes, wire_bytes


def _encode_digest_cursor(digest_id: int, offset: int) -> int:
    if (
        digest_id < 1
        or digest_id > _DIGEST_CURSOR_MAX_ID
        or offset < 1
        or offset >= _DIGEST_CURSOR_STRIDE
    ):
        raise ValueError("Digest continuation cursor out of range.")
    return _DIGEST_CURSOR_BASE + digest_id * _DIGEST_CURSOR_STRIDE + offset


def _decode_listing_cursor(after: int) -> tuple[int, int | None, int]:
    """Decode an `after` cursor into `(row_after, resume_digest_id, resume_offset)`."""
    bounded = max(0, min(2**63 - 1, after))
    if bounded >= _DIGEST_CURSOR_BASE:
        encoded = bounded - _DIGEST_CURSOR_BASE
        digest_id, offset = divmod(encoded, _DIGEST_CURSOR_STRIDE)
        if 1 <= digest_id <= _DIGEST_CURSOR_MAX_ID and offset >= 1:
            return digest_id, digest_id, offset
        if digest_id >= 1:
            return digest_id, None, 0
        return bounded, None, 0
    return bounded, None, 0


def _fits_page(
    items: list[dict],
    *,
    max_bytes: int,
    max_wire_bytes: int,
    next_after_sample: int | None = None,
) -> bool:
    if not items:
        return True
    if next_after_sample is not None:
        probe = [
            *items[:-1],
            {**items[-1], "has_more": True, "next_after": next_after_sample},
        ]
    else:
        probe = items
    raw_b, wire_b = _json_sizes(probe)
    return raw_b <= max_bytes and wire_b <= max_wire_bytes


def _digest_entries(item: dict) -> list[dict]:
    raw_entries = item.get("digest_items")
    if not isinstance(raw_entries, list):
        try:
            raw_entries = json.loads(item.get("body") or "[]")
        except ValueError:
            raw_entries = []
    return [entry for entry in raw_entries if isinstance(entry, dict)]


def _digest_body_summary(total_entries: int, start_offset: int, shown_count: int) -> str:
    base = f"Attention digest ({total_entries} item{'s' if total_entries != 1 else ''})"
    if shown_count <= 0 or (start_offset == 0 and shown_count == total_entries):
        return base
    shown_start = start_offset + 1
    shown_end = start_offset + shown_count
    return f"{base}; showing {shown_start}-{shown_end} of {total_entries}"


def _prepare_digest_entry(entry: dict, body_bytes: int) -> dict:
    ce = dict(entry)
    if isinstance(ce.get("body"), str):
        clipped, was_clipped = _clip_utf8(ce["body"], body_bytes)
        if was_clipped:
            ce["body"] = clipped
            ce["preview_truncated"] = True
    return ce


def _shrink_options(item: dict, orig_options: list, fits) -> tuple[dict, bool]:
    max_opt_bytes = max((len(o.encode("utf-8")) for o in orig_options if isinstance(o, str)), default=0)
    opt_limit = max_opt_bytes // 2
    while True:
        clipped_opts = [_clip_utf8(o, opt_limit)[0] if isinstance(o, str) else o for o in orig_options]
        candidate = {**item, "options": clipped_opts, "options_truncated": True}
        if fits(candidate):
            return candidate, True
        if opt_limit == 0:
            break
        opt_limit //= 2
    for count in range(len(orig_options) - 1, -1, -1):
        candidate = {
            **item,
            "options": [_clip_utf8(o, 64)[0] if isinstance(o, str) else o for o in orig_options[:count]],
            "options_truncated": True,
            "options_total": len(orig_options),
        }
        if fits(candidate):
            return candidate, True
    return {**item, "options": [], "options_truncated": True, "options_total": len(orig_options)}, False


def _shrink_title(item: dict, fits) -> tuple[dict, bool]:
    title = item.get("title")
    if isinstance(title, str) and title:
        title_limit = len(title.encode("utf-8")) // 2
        while True:
            candidate = {**item, "title": _clip_utf8(title, title_limit)[0]}
            if fits(candidate):
                return candidate, True
            if title_limit == 0:
                break
            title_limit //= 2
        return {**item, "title": ""}, False
    return item, False


def _fit_single_digest_entry(entry: dict, *, digest_entry_body_bytes: int, fits) -> dict:
    """Shrink an oversized first digest entry so pagination always makes forward progress."""
    shrink = digest_entry_body_bytes // 2
    while True:
        ce = _prepare_digest_entry(entry, shrink)
        if fits(ce):
            return ce
        if shrink == 0:
            break
        shrink //= 2

    orig_options = ce.get("options")
    if isinstance(orig_options, list) and orig_options:
        ce, matched = _shrink_options(ce, orig_options, fits)
        if matched:
            return ce

    ce, matched = _shrink_title(ce, fits)
    if matched:
        return ce

    core_keys = (
        "id",
        "kind",
        "title",
        "body",
        "options",
        "untrusted",
        "preview_truncated",
        "options_truncated",
        "options_total",
    )
    return {k: ce[k] for k in core_keys if k in ce}


def _fit_single_standalone_item(
    decoded: dict,
    *,
    max_body_bytes: int,
    fits,
) -> tuple[dict, bool]:
    """Shrink an oversized first standalone item so it satisfies both page byte budgets."""
    compact = _compact_item(decoded, body_bytes=max_body_bytes)
    if fits(compact):
        return compact, True

    orig_options = decoded.get("options")
    has_options = isinstance(orig_options, list) and bool(orig_options)
    if has_options and _json_sizes(orig_options)[1] > _json_sizes(compact.get("body", ""))[1]:
        candidate, matched = _shrink_options(compact, orig_options, fits)
        if matched:
            return candidate, True

    body = decoded.get("body")
    shrink = min(max_body_bytes, len(body.encode("utf-8")) if isinstance(body, str) else 0) // 2
    while True:
        compact = _compact_item(decoded, body_bytes=shrink)
        if fits(compact):
            return compact, True
        if shrink == 0:
            break
        shrink //= 2

    if has_options:
        compact, matched = _shrink_options(compact, orig_options, fits)
        if matched:
            return compact, True

    compact, matched = _shrink_title(compact, fits)
    if matched:
        return compact, True

    for key_set in (
        (
            "id",
            "kind",
            "state",
            "title",
            "body",
            "options",
            "available_at",
            "untrusted",
            "notify",
            "is_digest",
            "audience_scope",
            "body_truncated",
            "body_length",
            "options_truncated",
            "options_total",
        ),
        ("id", "kind", "state", "body", "options", "body_truncated", "options_truncated", "options_total"),
    ):
        compact = {k: compact[k] for k in key_set if k in compact}
        if fits(compact):
            return compact, True

    return compact, False


def _compact_digest(
    compact: dict,
    *,
    digest_entry_body_bytes: int,
    max_item_bytes: int,
    max_item_wire_bytes: int,
    start_offset: int = 0,
    reserve_pagination: bool = True,
) -> tuple[dict, int | None]:
    raw_entries = _digest_entries(compact)
    total_entries = len(raw_entries)
    digest_id = int(compact.get("id") or 0)
    start_offset = max(0, start_offset)
    remaining = raw_entries[start_offset:]
    bounded_entries: list[dict] = []

    def _build(entries: list[dict], *, has_more_entries: bool, include_pagination: bool) -> dict:
        # Avoid duplicating the raw JSON digest blob in `body` alongside `digest_items`.
        out = {
            **compact,
            "body": _digest_body_summary(total_entries, start_offset, len(entries)),
            "digest_items": entries,
        }
        if has_more_entries:
            out["digest_items_truncated"] = True
            out["digest_items_offset"] = start_offset
            out["digest_items_total"] = total_entries
        elif start_offset > 0:
            out["digest_items_offset"] = start_offset
            out["digest_items_total"] = total_entries
        if include_pagination:
            next_idx = start_offset + len(entries)
            if (
                has_more_entries
                and 1 <= digest_id <= _DIGEST_CURSOR_MAX_ID
                and 1 <= next_idx < _DIGEST_CURSOR_STRIDE
            ):
                cursor_sample = _encode_digest_cursor(digest_id, next_idx)
            else:
                cursor_sample = max(digest_id, _DIGEST_CURSOR_BASE)
            out["has_more"] = True
            out["next_after"] = cursor_sample
        return out

    def _entry_fits(entries: list[dict], *, has_more_entries: bool) -> bool:
        probe = _build(
            entries,
            has_more_entries=has_more_entries,
            include_pagination=has_more_entries or reserve_pagination,
        )
        raw_b, wire_b = _json_sizes([probe])
        return raw_b <= max_item_bytes and wire_b <= max_item_wire_bytes

    for idx, entry in enumerate(remaining):
        ce = _prepare_digest_entry(entry, digest_entry_body_bytes)
        has_more_entries = (idx + 1) < len(remaining)
        if _entry_fits([*bounded_entries, ce], has_more_entries=has_more_entries):
            bounded_entries.append(ce)
            continue
        if bounded_entries:
            break
        ce = _fit_single_digest_entry(
            entry,
            digest_entry_body_bytes=digest_entry_body_bytes,
            fits=lambda candidate, more=has_more_entries: _entry_fits([candidate], has_more_entries=more),
        )
        bounded_entries.append(ce)
        if has_more_entries:
            break

    next_offset: int | None = start_offset + len(bounded_entries)
    has_more_entries = next_offset < total_entries
    if not has_more_entries:
        next_offset = None
    result = _build(bounded_entries, has_more_entries=has_more_entries, include_pagination=False)
    return result, next_offset


def _compact_item(
    item: dict,
    *,
    body_bytes: int = MIND_LIST_ITEM_BODY_BYTES,
    digest_entry_body_bytes: int = MIND_LIST_DIGEST_ENTRY_BODY_BYTES,
    max_item_bytes: int = MIND_LIST_MAX_BYTES,
    max_item_wire_bytes: int = MIND_LIST_MAX_WIRE_BYTES,
) -> dict:
    compact = dict(item)
    if compact.get("is_digest"):
        compacted, _ = _compact_digest(
            compact,
            digest_entry_body_bytes=digest_entry_body_bytes,
            max_item_bytes=max_item_bytes,
            max_item_wire_bytes=max_item_wire_bytes,
        )
        return compacted
    body = compact.get("body")
    if isinstance(body, str):
        clipped, was_clipped = _clip_utf8(body, body_bytes)
        if was_clipped:
            compact["body"] = clipped
            compact["body_truncated"] = True
            compact["body_length"] = len(body)
    return compact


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
    def __init__(self, config: Config, store: Store, *, budget_override: dict | None = None):
        self.config, self.store = config, store
        self.zone = ZoneInfo(config.timezone)
        if budget_override is not None:
            self._apply_budget(dict(budget_override))
            return
        base = dict(config.get("attention_budget", {}) or {})
        merged = dict(base)
        raw_overrides = store.meta_get("schedule_overrides")
        if raw_overrides:
            try:
                parsed = json.loads(raw_overrides)
            except ValueError:
                parsed = {}
            attn_override = parsed.get("attention_budget") if isinstance(parsed, dict) else None
            if isinstance(attn_override, dict):
                for key in ("quiet_hours_start", "quiet_hours_end", "briefing_times"):
                    if key in attn_override:
                        merged[key] = attn_override[key]
        try:
            self._apply_budget(merged)
        except ValueError:
            if merged == base:
                raise
            # A later vigil.toml edit can conflict with a stored override; fall back to base config.
            self._apply_budget(base)

    def _apply_budget(self, budget: dict) -> None:
        self.budget = budget
        self.start = clock(self.budget.get("quiet_hours_start", "20:00"))
        self.end = clock(self.budget.get("quiet_hours_end", "08:00"))
        self.times = self.budget.get("briefing_times", ["08:00", "16:00"])
        if not isinstance(self.times, list):
            raise ValueError("briefing_times must be a list of HH:MM strings.")
        for value in self.times:
            clock(value)
        self.cap = self.budget.get("max_interrupts_per_day", 3)
        if isinstance(self.cap, bool) or not isinstance(self.cap, int) or self.cap < 0:
            raise ValueError("max_interrupts_per_day must be a nonnegative integer.")
        for name in ("exception_senders", "exception_keywords"):
            values = self.budget.get(name, [])
            if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
                raise ValueError(f"{name} must be a list of nonempty strings.")
        if self.times:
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

    def quiet_end(self, stamp: float) -> float:
        """First real UTC timestamp at or after `stamp` that is outside quiet hours.

        Scans forward minute-by-minute in UTC so DST spring-forward gaps and fall-back
        folds (including narrow non-quiet windows) resolve to the exact first non-quiet instant.
        """
        if not self.quiet(stamp):
            return stamp
        t = math.floor(stamp / 60.0) * 60.0 + 60.0
        limit = stamp + 25 * 3600
        while t <= limit and self.quiet(t):
            t += 60.0
        return t if not self.quiet(t) else stamp + 86400.0

    def _next_day_start(self, stamp: float) -> float:
        """Next local midnight (or first non-quiet instant after it) for cap-deferred non-briefing items."""
        local = dt.datetime.fromtimestamp(stamp, self.zone)
        tomorrow = (local + dt.timedelta(days=1)).date()
        midnight = dt.datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, tzinfo=self.zone).timestamp()
        return self.quiet_end(midnight)

    def next_digest(self, stamp: float) -> float | None:
        if not self.times:
            return None
        for _ in range(16):
            stamp = next_wall(stamp, self.times, self.zone)
            if not self.quiet(stamp):
                return stamp
        raise ValueError("All briefing_times fall in quiet hours.")

    def deferred_at(self, stamp: float, *, kind: str = "briefing") -> float:
        target = self.next_digest(stamp)
        if target is not None:
            return target
        if kind == "briefing":
            return BRIEFING_PAUSED_AT
        # Interrupts/decisions deferred by quiet hours or daily cap must not be parked until 2100
        # just because daily briefings are paused: release at quiet-hours end (or next day if over cap).
        return self.quiet_end(stamp) if self.quiet(stamp) else self._next_day_start(stamp)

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
            available = self.deferred_at(stamp, kind=kind) if state == "deferred" else stamp
            if state == "deferred" and coalesce_key:
                # Replace the latest deferred snapshot for the same monitor/digest window
                # rather than stacking duplicate raw blobs overnight.
                window_dedup = f"{coalesce_key}:window:{int(available)}"
                existing = self.store.one(
                    "SELECT id, state FROM outbox WHERE dedup=?", (window_dedup,))
                if existing and existing["state"] == "deferred":
                    self.store.run(
                        "UPDATE outbox SET created=?,title=?,body=?,options_json=?,untrusted=?,exception=?,coalesce_key=? WHERE id=?",
                        (stamp, title, body, json.dumps(options), int(untrusted), int(exception), coalesce_key, existing["id"]))
                    self.store.run(
                        "UPDATE outbox SET state='superseded' WHERE state='deferred' AND coalesce_key=? AND id!=?",
                        (coalesce_key, existing["id"]),
                    )
                    if owns_transaction:
                        self.store.run("COMMIT")
                    return existing["id"]
                # Supersede any earlier deferred snapshot (e.g., from quiet-hours deferral or a
                # missed digest window) so the next digest carries only the latest monitor state.
                self.store.run(
                    "UPDATE outbox SET state='superseded' WHERE state='deferred' AND coalesce_key=?",
                    (coalesce_key,),
                )
                if dedup is None and not existing:
                    dedup = window_dedup
            elif state == "pending" and coalesce_key:
                # Supersede prior unresolved pending snapshots for the same monitor (preserving
                # counts_interrupt/interrupt_day for daily budget accounting) so repeated scans
                # do not accumulate dozens of stale pending rows.
                self.store.run(
                    "UPDATE outbox SET state='superseded' WHERE state='pending' AND is_digest=0 "
                    "AND (coalesce_key=? OR (coalesce_key IS NULL AND dedup IS NULL AND untrusted=1 AND kind=? AND title=?))",
                    (coalesce_key, kind, title),
                )
            ident = self.store.run(
                "INSERT INTO outbox(created,kind,title,body,options_json,state,available_at,dedup,interrupt_day,counts_interrupt,untrusted,exception,coalesce_key) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (stamp, kind, title, body, json.dumps(options), state, available, dedup, day,
                 int(interrupting and state == "pending"), int(untrusted), int(exception), coalesce_key))
            if owns_transaction:
                self.store.run("COMMIT")
            return ident
        except BaseException:
            if owns_transaction:
                self.store.run("ROLLBACK")
            raise

    def flush(self, stamp: float | None = None) -> None:
        stamp = now() if stamp is None else stamp
        # Self-heal deferred briefings if `briefing_times` was edited directly in vigil.toml.
        if not self.times:
            self.store.run(
                "UPDATE outbox SET available_at=? WHERE state='deferred' AND kind='briefing' AND is_digest=0 AND available_at<?",
                (BRIEFING_PAUSED_AT, BRIEFING_PAUSED_AT),
            )
        else:
            next_at = self.next_digest(stamp)
            if next_at is not None:
                self.store.run(
                    "UPDATE outbox SET available_at=? WHERE state='deferred' AND available_at>=?",
                    (next_at, BRIEFING_PAUSED_AT),
                )
        if self.quiet(stamp):
            # Recheck at the delivery boundary, including items staged before laptop sleep.
            # Digest rows (is_digest=1) may carry released interrupts/decisions, so treat them
            # as non-briefing rather than parking them at BRIEFING_PAUSED_AT while paused.
            self.store.run("UPDATE outbox SET state='deferred',available_at=? WHERE state='pending' AND kind='briefing' AND is_digest=0 AND exception=0",
                           (self.deferred_at(stamp, kind="briefing"),))
            self.store.run("UPDATE outbox SET state='deferred',available_at=? WHERE state='pending' AND (kind NOT IN ('fyi','briefing') OR is_digest=1) AND exception=0",
                           (self.deferred_at(stamp, kind="interrupt"),))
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
                    self.store.run("UPDATE outbox SET state='deferred',available_at=? WHERE id=?", (self.deferred_at(stamp, kind="interrupt"), row["id"]))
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
                self.store.run("UPDATE outbox SET available_at=? WHERE state='deferred' AND kind='briefing' AND is_digest=0 AND available_at<=?",
                               (self.deferred_at(stamp, kind="briefing"), stamp))
                self.store.run("UPDATE outbox SET available_at=? WHERE state='deferred' AND (kind!='briefing' OR is_digest=1) AND available_at<=?",
                               (self.deferred_at(stamp, kind="interrupt"), stamp))
            self.store.run("COMMIT")
        except BaseException:
            self.store.run("ROLLBACK")
            raise

    def decode(self, row, *, stamp: float | None = None) -> dict:
        at = now() if stamp is None else stamp
        result = dict(row)
        result["options"] = json.loads(result.pop("options_json"))
        result["resolution"] = json.loads(result.pop("resolution_json") or "null")
        result["notify"] = (result["kind"] != "fyi" and result["state"] == "pending"
                            and result["available_at"] <= at and (bool(result["exception"]) or not self.quiet(at)))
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

    def _bounded_candidate_rows(
        self,
        *,
        after: int,
        limit: int,
        include_quiet: bool,
        include_deferred: bool,
        stamp: float,
    ) -> tuple[list, int, bool]:
        row_after, resume_digest_id, resume_offset = _decode_listing_cursor(after)
        bounded_limit = max(1, min(100, limit))
        if include_deferred:
            where = "state IN ('pending','acked','deferred') AND (kind!='fyi' OR ?)"
            filter_params: tuple = (int(include_quiet),)
        else:
            where = "state IN ('pending','acked') AND available_at<=? AND (kind!='fyi' OR ?)"
            filter_params = (stamp, int(include_quiet))

        tail_rows = self.store.q(
            f"SELECT * FROM outbox WHERE id>? AND {where} ORDER BY id LIMIT ?",
            (row_after, *filter_params, bounded_limit + 1),
        )
        resume_row = (
            self.store.one(
                f"SELECT * FROM outbox WHERE id=? AND is_digest=1 AND {where}",
                (resume_digest_id, *filter_params),
            )
            if resume_digest_id is not None
            else None
        )

        all_rows = list(tail_rows)
        active_resume_offset = 0
        if resume_row is not None and resume_offset < len(_digest_entries(self.decode(resume_row, stamp=stamp))):
            all_rows = [resume_row, *tail_rows]
            active_resume_offset = resume_offset
        return all_rows[:bounded_limit], active_resume_offset, len(all_rows) > bounded_limit

    def listing_bounded(
        self,
        *,
        after: int = 0,
        limit: int = 50,
        include_quiet: bool = False,
        include_deferred: bool = False,
        max_bytes: int = MIND_LIST_MAX_BYTES,
        max_wire_bytes: int = MIND_LIST_MAX_WIRE_BYTES,
        max_body_bytes: int = MIND_LIST_ITEM_BODY_BYTES,
    ) -> list[dict]:
        """Bounded listing for mind_outbox_list that enforces strict JSON and wire-frame budgets."""
        at = now()
        self.flush(at)
        rows, active_resume_offset, has_more = self._bounded_candidate_rows(
            after=after,
            limit=limit,
            include_quiet=include_quiet,
            include_deferred=include_deferred,
            stamp=at,
        )
        items: list[dict] = []
        next_after_override: int | None = None

        for idx, row in enumerate(rows):
            decoded = self.decode(row, stamp=at)
            if decoded.get("is_digest"):
                start_offset = active_resume_offset if (idx == 0 and active_resume_offset > 0) else 0
                compact, next_offset = _compact_digest(
                    dict(decoded),
                    digest_entry_body_bytes=MIND_LIST_DIGEST_ENTRY_BODY_BYTES,
                    max_item_bytes=max_bytes,
                    max_item_wire_bytes=max_wire_bytes,
                    start_offset=start_offset,
                )
                if items:
                    if next_offset is not None or not _fits_page(
                        [*items, compact],
                        max_bytes=max_bytes,
                        max_wire_bytes=max_wire_bytes,
                        next_after_sample=max(int(compact["id"]), _DIGEST_CURSOR_BASE),
                    ):
                        has_more = True
                        break
                    items.append(compact)
                    continue
                next_cursor = (
                    _encode_digest_cursor(int(compact["id"]), next_offset)
                    if next_offset is not None
                    else None
                )
                digest_pagination_sample = (
                    next_cursor
                    if next_cursor is not None
                    else (max(int(compact["id"]), _DIGEST_CURSOR_BASE) if (has_more or idx + 1 < len(rows)) else None)
                )
                if not _fits_page(
                    [compact],
                    max_bytes=max_bytes,
                    max_wire_bytes=max_wire_bytes,
                    next_after_sample=digest_pagination_sample,
                ):
                    break
                items.append(compact)
                if next_cursor is not None:
                    has_more = True
                    next_after_override = next_cursor
                    break
                continue

            compact = _compact_item(decoded, body_bytes=max_body_bytes)
            if not _fits_page(
                [*items, compact],
                max_bytes=max_bytes,
                max_wire_bytes=max_wire_bytes,
                next_after_sample=max(int(compact["id"]), _DIGEST_CURSOR_BASE),
            ):
                if items:
                    has_more = True
                    break
                # Ensure forward progress on the very first item while strictly honoring both byte budgets.
                will_have_more = has_more or (idx + 1 < len(rows))
                compact, fitted = _fit_single_standalone_item(
                    decoded,
                    max_body_bytes=max_body_bytes,
                    fits=lambda candidate, sample=(int(decoded["id"]) if will_have_more else None): _fits_page(
                        [candidate],
                        max_bytes=max_bytes,
                        max_wire_bytes=max_wire_bytes,
                        next_after_sample=sample,
                    ),
                )
                if not fitted:
                    break
                items.append(compact)
                if idx + 1 < len(rows):
                    has_more = True
                    break
                continue
            items.append(compact)

        if has_more and items:
            items[-1]["has_more"] = True
            items[-1]["next_after"] = (
                next_after_override if next_after_override is not None else items[-1]["id"]
            )
        return items

    def leaf_ids(self, ident: int) -> set[int]:
        """Walk nested digests via digest_id to find all original non-digest leaf item IDs."""
        leaves: set[int] = set()
        visited: set[int] = set()
        stack = [int(ident)]
        while stack:
            current = stack.pop()
            if current in visited:
                continue
            visited.add(current)
            children = self.store.q("SELECT id, is_digest FROM outbox WHERE digest_id=?", (current,))
            if not children:
                if current != ident:
                    leaves.add(current)
                continue
            for child in children:
                cid = int(child["id"])
                if child["is_digest"]:
                    stack.append(cid)
                else:
                    leaves.add(cid)
        return leaves

    def _is_woken(self, item: dict, woken_ids: set[int]) -> bool:
        if item["id"] in woken_ids:
            return True
        if item["is_digest"]:
            leaves = self.leaf_ids(item["id"])
            if not leaves:
                leaves = {int(c["id"]) for c in (item.get("digest_items") or []) if isinstance(c, dict) and "id" in c}
            if leaves:
                resolved = {
                    int(r["id"])
                    for r in self.store.q("SELECT id FROM outbox WHERE state IN ('resolved','superseded')")
                }
                if all(cid in woken_ids or cid in resolved for cid in leaves):
                    return True
        return False

    def next_wake_wait(self, *, stamp: float | None = None, woken_ids: set[int] | None = None) -> float | None:
        """Seconds until an un-woken owner outbox item is ready for proactive delivery, or None."""
        at = now() if stamp is None else stamp
        seen = woken_ids or set()
        self.flush(at)
        in_quiet = self.quiet(at)
        soonest: float | None = None
        for row in self.store.q("SELECT * FROM outbox WHERE state='pending' AND kind!='fyi' ORDER BY id"):
            item = self.decode(row, stamp=at)
            if self._is_woken(item, seen):
                continue
            if item["exception"] or not in_quiet:
                wait = max(0.0, float(item["available_at"]) - at)
            else:
                target = self.next_digest(at)
                wait = max(0.0, (target if target is not None else self.quiet_end(at)) - at)
            soonest = wait if soonest is None else min(soonest, wait)
        for row in self.store.q("SELECT * FROM outbox WHERE state='deferred' ORDER BY available_at ASC"):
            item = self.decode(row, stamp=at)
            if self._is_woken(item, seen):
                continue
            avail = float(item["available_at"])
            if avail >= BRIEFING_PAUSED_AT:
                break  # rows are ordered by available_at; remaining deferred rows are paused
            # If a deferred item became stale before quiet hours started (e.g. laptop sleep),
            # do not return 0 during quiet hours; wait until the next eligible digest window.
            if in_quiet and avail <= at:
                target = self.next_digest(at)
                if target is None:
                    continue
                effective_at = target
            else:
                effective_at = avail
            wait = max(0.0, effective_at - at)
            soonest = wait if soonest is None else min(soonest, wait)
            break
        return soonest

    def ready_unwoken(self, *, stamp: float | None = None, woken_ids: set[int] | None = None, limit: int | None = None) -> list[dict]:
        """Pending non-fyi items ready for proactive owner delivery that have not yet woken this place."""
        at = now() if stamp is None else stamp
        seen = woken_ids or set()
        self.flush(at)
        cap = None if limit is None else max(1, limit)
        ready = []
        for row in self.store.q(
            "SELECT * FROM outbox WHERE state='pending' AND kind!='fyi' AND available_at<=? ORDER BY id",
            (at,),
        ):
            item = self.decode(row, stamp=at)
            if item["notify"] and not self._is_woken(item, seen):
                ready.append(item)
                if cap is not None and len(ready) >= cap:
                    break
        return ready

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
            "next_briefing_at": dt.datetime.fromtimestamp(next_at, self.zone).isoformat(timespec="seconds") if next_at is not None else None,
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
            resolution = resolution or {}
            if row["state"] == "resolved" and json.loads(row["resolution_json"]) != resolution:
                raise ToolError("This item already has a different resolution.")
            choice = resolution.get("choice")
            if row["kind"] == "decision" and choice not in json.loads(row["options_json"]):
                raise ToolError("Choose one of this decision's concrete options.")
            if row["state"] != "resolved":
                self.store.run("UPDATE outbox SET state='resolved',resolved_at=?,resolution_json=? WHERE id=?",
                               (now(), json.dumps(resolution), ident))
        elif action == "ack" and row["state"] == "pending":
            self.store.run("UPDATE outbox SET state='acked',acked_at=? WHERE id=?", (now(), ident))
        elif action == "ack" and row["state"] == "digested":
            # A child receipt must not put it back into the new-items listing
            # beside its digest. Preserve the publication state and record ack.
            self.store.run("UPDATE outbox SET acked_at=COALESCE(acked_at,?) WHERE id=?", (now(), ident))
        return self.decode(self.store.one("SELECT * FROM outbox WHERE id=?", (ident,)))
