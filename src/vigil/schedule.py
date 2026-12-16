"""Read-only owner-private view of Vigil's proactive schedule, monitors, and attention budget.

Never exposes secrets, credentials, source URLs, or raw monitor arguments.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config
from .outbox import Outbox
from .store import Store, now

WAKE_REFUSED_PREFIX = "wake_refused:"
SECTIONS = ("all", "monitors", "attention", "dream", "wakes")


def _zone(name: str) -> ZoneInfo | dt.tzinfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return dt.UTC


def _iso_local(stamp: float | None, zone_name: str) -> str | None:
    if stamp is None:
        return None
    return dt.datetime.fromtimestamp(stamp, _zone(zone_name)).isoformat(timespec="seconds")


def _monitor_entries(config: Config, store: Store) -> list[dict[str, Any]]:
    raw = config.get("monitors", []) or []
    if not isinstance(raw, list):
        return []
    rows_by_id = {row["id"]: dict(row) for row in store.q("SELECT * FROM monitors")}
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            continue
        ident = item["id"]
        tz = str(item.get("timezone") or config.timezone)
        row = rows_by_id.get(ident) or {}
        last_event = store.one(
            "SELECT status, finished FROM events WHERE kind='monitor' AND session LIKE ? ORDER BY id DESC LIMIT 1",
            (f"monitor:{ident}:%",),
        )
        interval = item.get("interval_minutes")
        daily = item.get("daily_at")
        cadence = f"every {interval:g} min" if isinstance(interval, (int, float)) else (f"daily at {daily}" if daily else "unknown")
        entry: dict[str, Any] = {
            "id": ident,
            "kind": str(item.get("kind", "briefing")),
            "cadence": cadence,
            "timezone": tz,
            "state": row.get("state") or "scheduled",
            "last_checked": _iso_local(row.get("last_checked"), tz),
            "next_run": _iso_local(row.get("next_run"), tz),
            "last_status": last_event["status"] if last_event else None,
            "last_error": row.get("last_error"),
        }
        if isinstance(interval, (int, float)) and not isinstance(interval, bool):
            entry["interval_minutes"] = interval
        if isinstance(daily, str):
            entry["daily_at"] = daily
        out.append(entry)
    return out


def _wake_entries(config: Config, store: Store) -> dict[str, Any]:
    pending_follow_ups = store.one("SELECT count(*) AS n FROM thoughts WHERE state='pending'")["n"]
    active_tasks = {
        row["state"]: row["n"]
        for row in store.q("SELECT state, count(*) AS n FROM tasks WHERE state IN ('queued','running') GROUP BY state")
    }
    refusals: list[dict[str, Any]] = []
    for row in store.q("SELECT key, value FROM meta WHERE key LIKE ?", (WAKE_REFUSED_PREFIX + "%",)):
        try:
            record = json.loads(row["value"])
        except ValueError:
            continue
        place = row["key"][len(WAKE_REFUSED_PREFIX):]
        label = store.one(
            "SELECT place_label FROM journal WHERE place=? AND place_label!='' ORDER BY id DESC LIMIT 1",
            (place,),
        )
        refusals.append({
            "place": label["place_label"] if label else place,
            "count": record.get("count"),
            "reason": record.get("reason"),
            "last": _iso_local(record.get("last"), config.timezone),
        })
    return {
        "pending_follow_ups": pending_follow_ups,
        "active_tasks": active_tasks,
        "wake_refusals": refusals,
    }


def snapshot(config: Config, store: Store, *, section: str = "all", stamp: float | None = None) -> dict[str, Any]:
    """Return a structured, secret-free view of Vigil's proactive schedule."""
    if section not in SECTIONS:
        raise ValueError(f"section must be one of: {', '.join(SECTIONS)}")
    at = now() if stamp is None else stamp
    result: dict[str, Any] = {
        "timezone": config.timezone,
        "now": _iso_local(at, config.timezone),
    }
    if section in ("all", "monitors"):
        result["monitors"] = _monitor_entries(config, store)
    if section in ("all", "attention"):
        result["attention"] = Outbox(config, store).schedule_summary(stamp=at)
    if section in ("all", "dream"):
        result["dream"] = {
            "dream_at": config.mind("dream_at", "03:30"),
            "last_dream": store.meta_get("last_dream"),
        }
    if section in ("all", "wakes"):
        result["wakes"] = _wake_entries(config, store)
    return result


def brief_line(config: Config, store: Store, *, stamp: float | None = None) -> str | None:
    """Compact 1-line summary for owner-private presence briefs, or None when no proactive schedule is configured."""
    raw_monitors = config.get("monitors", []) or []
    has_budget = bool(config.get("attention_budget"))
    outbox_counts = {
        row["state"]: row["n"]
        for row in store.q("SELECT state, count(*) AS n FROM outbox WHERE state IN ('pending','deferred') GROUP BY state")
    }
    pending = outbox_counts.get("pending", 0)
    deferred = outbox_counts.get("deferred", 0)
    if not raw_monitors and not has_budget and not pending and not deferred:
        return None
    parts: list[str] = []
    if isinstance(raw_monitors, list) and raw_monitors:
        names = [str(m["id"]) for m in raw_monitors if isinstance(m, dict) and m.get("id")]
        shown = ", ".join(names[:5]) + ("…" if len(names) > 5 else "")
        parts.append(f"{len(names)} monitor{'s' if len(names) != 1 else ''} ({shown})")
    try:
        attn = Outbox(config, store).schedule_summary(stamp=stamp)
        parts.append("briefings " + ", ".join(attn["briefing_times"]))
        parts.append(f"quiet {attn['quiet_hours_start']}–{attn['quiet_hours_end']}")
    except Exception:
        pass
    dream_at = config.mind("dream_at", "03:30")
    if dream_at and str(dream_at).lower() != "off":
        parts.append(f"dream {dream_at}")
    parts.append(f"outbox {pending} pending, {deferred} deferred")
    return (
        f"Proactive schedule ({config.timezone}): {'; '.join(parts)}. "
        "Use mind_schedule for full status and mind_outbox_list for staged items; "
        "do not add duplicate mind_follow_up loops for active monitors."
    )
