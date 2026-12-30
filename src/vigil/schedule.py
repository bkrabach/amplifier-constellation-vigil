"""Owner-private read and bounded-edit view of Vigil's proactive schedule.

Read-only snapshot never exposes secrets, credentials, source URLs, or raw monitor arguments.
Bounded updates (Layer 2) persist validated schedule overrides in SQLite meta without rewriting
vigil.toml and never allow adding monitors, enabling operator-disabled monitors, editing
source_secret/tool/arguments/untrusted, or raising max_interrupts_per_day / exception policies.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any
from zoneinfo import ZoneInfo

from .config import Config
from .mcp import ToolError
from .outbox import Outbox, clock, next_wall
from .store import Store, now

#: Meta-key prefixes for a place's wake-up health (written by `mind.py`).
WAKE_REFUSED_PREFIX = "wake-refused:"
WAKE_BROKEN_PREFIX = "wake-broken:"
#: The operator's list of held surfaces or place-key prefixes (`vigil wake --hold`).
WAKE_HOLD_KEY = "wake-hold"
OVERRIDES_KEY = "schedule_overrides"
SECTIONS = ("all", "monitors", "attention", "dream", "wakes")
MIN_MONITOR_INTERVAL_MINUTES = 5
MAX_MONITOR_INTERVAL_MINUTES = 1440


def _zone(name: str) -> ZoneInfo | dt.tzinfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return dt.UTC


def _iso_local(stamp: float | None, zone_name: str) -> str | None:
    if stamp is None:
        return None
    return dt.datetime.fromtimestamp(stamp, _zone(zone_name)).isoformat(timespec="seconds")


def load_overrides(store: Store) -> dict[str, Any]:
    raw = store.meta_get(OVERRIDES_KEY)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def save_overrides(store: Store, overrides: dict[str, Any]) -> None:
    cleaned = {k: v for k, v in overrides.items() if v}
    if cleaned:
        store.meta_set(OVERRIDES_KEY, json.dumps(cleaned, sort_keys=True))
    else:
        store.run("DELETE FROM meta WHERE key=?", (OVERRIDES_KEY,))


def effective_dream_at(config: Config, store: Store) -> str:
    override = load_overrides(store).get("dream_at")
    if isinstance(override, str) and override:
        return override
    return str(config.mind("dream_at", "03:30"))


def effective_monitor(item: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Apply bounded owner schedule overrides onto an existing configured monitor.

    Never re-enables a monitor that the operator explicitly disabled in vigil.toml.
    """
    merged = dict(item)
    base_enabled = item.get("enabled", True) is not False
    mon_overrides = (overrides.get("monitors") or {}).get(item.get("id"))
    if not isinstance(mon_overrides, dict):
        return merged
    if not base_enabled:
        merged["enabled"] = False
    elif mon_overrides.get("paused") is True:
        merged["enabled"] = False
    if "interval_minutes" in mon_overrides:
        merged["interval_minutes"] = mon_overrides["interval_minutes"]
        merged.pop("daily_at", None)
    elif "daily_at" in mon_overrides:
        merged["daily_at"] = mon_overrides["daily_at"]
        merged.pop("interval_minutes", None)
    return merged


def _next_monitor_run(item: dict[str, Any], config: Config, stamp: float) -> float:
    if "daily_at" in item:
        return next_wall(stamp, [item["daily_at"]], ZoneInfo(item.get("timezone", config.timezone)))
    return stamp + float(item["interval_minutes"]) * 60


def _realign_deferred_outbox(config: Config, store: Store, stamp: float) -> None:
    """Re-align deferred outbox items to the new digest window and preserve monitor coalescing keys."""
    outbox = Outbox(config, store)
    store.run("BEGIN IMMEDIATE")
    try:
        rows = store.q("SELECT id, kind, is_digest, dedup FROM outbox WHERE state='deferred' ORDER BY id DESC")
        seen_keys: set[str] = set()
        for row in rows:
            ident = row["id"]
            kind = "interrupt" if row["is_digest"] else str(row["kind"] or "briefing")
            dedup = row["dedup"]
            new_avail = outbox.deferred_at(stamp, kind=kind)
            new_window = int(new_avail)
            if isinstance(dedup, str) and dedup.startswith("monitor:") and ":window:" in dedup:
                prefix = dedup.rsplit(":window:", 1)[0]
                target_dedup = f"{prefix}:window:{new_window}"
                if target_dedup in seen_keys:
                    # Keep the newest deferred snapshot (seen first due to ORDER BY id DESC).
                    store.run("DELETE FROM outbox WHERE id=?", (ident,))
                    continue
                conflict = store.one("SELECT id, state FROM outbox WHERE dedup=? AND id!=?", (target_dedup, ident))
                if conflict:
                    if conflict["state"] == "deferred" and conflict["id"] < ident:
                        # Newer snapshot wins; drop the older conflicting deferred snapshot first.
                        store.run("DELETE FROM outbox WHERE id=?", (conflict["id"],))
                    else:
                        store.run("DELETE FROM outbox WHERE id=?", (ident,))
                        continue
                seen_keys.add(target_dedup)
                store.run("UPDATE outbox SET available_at=?,dedup=? WHERE id=?", (new_avail, target_dedup, ident))
            else:
                store.run("UPDATE outbox SET available_at=? WHERE id=?", (new_avail, ident))
        store.run("COMMIT")
    except BaseException:
        store.run("ROLLBACK")
        raise


def _validate_attention_update(config: Config, store: Store, args: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any] | None:
    attn = dict(existing.get("attention_budget") or {})
    changed = False
    for key in ("quiet_hours_start", "quiet_hours_end"):
        if key in args:
            val = args[key]
            if not isinstance(val, str):
                raise ToolError(f"{key} must be HH:MM.")
            try:
                h, m = clock(val)
            except ValueError as err:
                raise ToolError(f"{key} must be HH:MM (24-hour).") from err
            attn[key] = f"{h:02d}:{m:02d}"
            changed = True
    if "briefing_times" in args:
        times = args["briefing_times"]
        if not isinstance(times, list) or not 0 <= len(times) <= 8:
            raise ToolError("briefing_times must be a list of 0 to 8 HH:MM strings.")
        normalized_times: list[str] = []
        for entry in times:
            if not isinstance(entry, str):
                raise ToolError("Each briefing time must be HH:MM.")
            try:
                h, m = clock(entry)
            except ValueError as err:
                raise ToolError(f"Invalid briefing time '{entry}': use HH:MM (24-hour).") from err
            formatted = f"{h:02d}:{m:02d}"
            if formatted not in normalized_times:
                normalized_times.append(formatted)
        attn["briefing_times"] = sorted(normalized_times)
        changed = True
    if not changed:
        return None
    test_budget = {**(config.get("attention_budget", {}) or {}), **attn}
    try:
        Outbox(config, store, budget_override=test_budget)
    except ValueError as err:
        raise ToolError(str(err)) from err
    return attn


def _validate_monitor_update(mon: Any, monitors_by_id: dict[str, dict[str, Any]], existing: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(mon, dict):
        raise ToolError("monitor must be an object with 'id' and at least one of paused, interval_minutes, or daily_at.")
    mon_extra = set(mon) - {"id", "paused", "interval_minutes", "daily_at"}
    if mon_extra:
        raise ToolError(f"Unsupported monitor field(s): {', '.join(sorted(mon_extra))}. Only paused, interval_minutes, and daily_at may be edited.")
    mon_id = mon.get("id")
    if not isinstance(mon_id, str) or mon_id not in monitors_by_id:
        raise ToolError(f"Unknown monitor '{mon_id}'. Only existing configured monitors can be updated.")
    base_mon = monitors_by_id[mon_id]
    if base_mon.get("enabled", True) is False:
        raise ToolError(f"Monitor '{mon_id}' is disabled in vigil.toml and cannot be enabled or modified by tool.")
    if "interval_minutes" in mon and "daily_at" in mon:
        raise ToolError("Give either interval_minutes or daily_at for a monitor, not both.")
    if not any(k in mon for k in ("paused", "interval_minutes", "daily_at")):
        raise ToolError("Provide at least one of paused, interval_minutes, or daily_at for the monitor.")
    entry = dict((existing.get("monitors") or {}).get(mon_id) or {})
    if "paused" in mon:
        if not isinstance(mon["paused"], bool):
            raise ToolError("monitor.paused must be true or false.")
        entry["paused"] = mon["paused"]
    if "interval_minutes" in mon:
        iv = mon["interval_minutes"]
        if isinstance(iv, bool) or not isinstance(iv, (int, float)):
            raise ToolError(f"monitor.interval_minutes must be between {MIN_MONITOR_INTERVAL_MINUTES} and {MAX_MONITOR_INTERVAL_MINUTES}.")
        try:
            numeric = float(iv)
        except OverflowError as err:
            raise ToolError(f"monitor.interval_minutes must be between {MIN_MONITOR_INTERVAL_MINUTES} and {MAX_MONITOR_INTERVAL_MINUTES}.") from err
        if not math.isfinite(numeric) or not MIN_MONITOR_INTERVAL_MINUTES <= numeric <= MAX_MONITOR_INTERVAL_MINUTES:
            raise ToolError(f"monitor.interval_minutes must be between {MIN_MONITOR_INTERVAL_MINUTES} and {MAX_MONITOR_INTERVAL_MINUTES}.")
        entry["interval_minutes"] = iv
        entry.pop("daily_at", None)
    if "daily_at" in mon:
        daily = mon["daily_at"]
        if not isinstance(daily, str):
            raise ToolError("monitor.daily_at must be HH:MM.")
        try:
            h, m = clock(daily)
        except ValueError as err:
            raise ToolError("monitor.daily_at must be HH:MM (24-hour).") from err
        entry["daily_at"] = f"{h:02d}:{m:02d}"
        entry.pop("interval_minutes", None)
    return mon_id, entry


def _handle_reset(config: Config, store: Store, args: dict[str, Any], overrides: dict[str, Any],
                  monitors_by_id: dict[str, dict[str, Any]], at: float) -> dict[str, Any]:
    conflicting = set(args) - {"reason", "reset", "monitor"}
    if conflicting:
        raise ToolError(f"reset=true cannot be combined with update field(s): {', '.join(sorted(conflicting))}.")
    if "monitor" in args:
        mon_arg = args["monitor"]
        if not isinstance(mon_arg, dict) or set(mon_arg) != {"id"} or not isinstance(mon_arg.get("id"), str):
            raise ToolError("With reset=true, monitor must be {'id': '<monitor-id>'}.")
        mon_id = mon_arg["id"]
        if mon_id not in monitors_by_id:
            raise ToolError(f"Unknown monitor '{mon_id}'. Only existing configured monitors can be reset.")
        if monitors_by_id[mon_id].get("enabled", True) is False:
            raise ToolError(f"Monitor '{mon_id}' is disabled in vigil.toml and cannot be modified by tool.")
        mon_map = dict(overrides.get("monitors") or {})
        had_override = mon_id in mon_map
        mon_map.pop(mon_id, None)
        if mon_map:
            overrides["monitors"] = mon_map
        else:
            overrides.pop("monitors", None)
        save_overrides(store, overrides)
        if had_override and monitors_by_id[mon_id].get("enabled", True) is not False:
            store.run("UPDATE monitors SET state='idle',next_run=? WHERE id=?",
                      (_next_monitor_run(monitors_by_id[mon_id], config, at), mon_id))
    else:
        prior_mon_ids = set((overrides.get("monitors") or {}).keys())
        had_attn = bool(overrides.get("attention_budget"))
        save_overrides(store, {})
        for mon_id in prior_mon_ids:
            base_mon = monitors_by_id.get(mon_id)
            if base_mon and base_mon.get("enabled", True) is not False:
                store.run("UPDATE monitors SET state='idle',next_run=? WHERE id=?",
                          (_next_monitor_run(base_mon, config, at), mon_id))
        if had_attn:
            _realign_deferred_outbox(config, store, at)
    return snapshot(config, store, section="all", stamp=at)


def apply_update(config: Config, store: Store, args: dict[str, Any], *, stamp: float | None = None) -> dict[str, Any]:
    """Validate and persist bounded owner-directed schedule overrides."""
    allowed = {"reason", "briefing_times", "quiet_hours_start", "quiet_hours_end", "dream_at", "monitor", "reset"}
    reason = args.get("reason")
    reason_preview = reason.strip()[:200] if isinstance(reason, str) else ""
    event = store.event_begin("schedule_update", "owner:schedule", "owner:schedule", {
        "reason": reason_preview, "fields": sorted(k for k in args if k != "reason"),
    })
    try:
        extra = set(args) - allowed
        if extra:
            raise ToolError(f"Unsupported schedule field(s): {', '.join(sorted(extra))}. Safety limits and monitor sources cannot be modified by tool.")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 400:
            raise ToolError("Provide a short reason (1–400 characters) for this schedule change.")
        if "reset" in args and not isinstance(args["reset"], bool):
            raise ToolError("reset must be true or false.")

        at = now() if stamp is None else stamp
        overrides = load_overrides(store)
        raw_monitors = [m for m in (config.get("monitors", []) or []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
        monitors_by_id = {m["id"]: m for m in raw_monitors}

        if args.get("reset") is True:
            result = _handle_reset(config, store, args, overrides, monitors_by_id, at)
            store.event_finish(event, "done", {"reset": True})
            return result

        if not any(k in args for k in ("briefing_times", "quiet_hours_start", "quiet_hours_end", "dream_at", "monitor")):
            raise ToolError("Specify at least one schedule field to update (briefing_times, quiet_hours_start, quiet_hours_end, dream_at, monitor, or reset).")

        new_overrides = json.loads(json.dumps(overrides))
        attn = _validate_attention_update(config, store, args, new_overrides)
        if attn is not None:
            new_overrides["attention_budget"] = attn

        if "dream_at" in args:
            val = args["dream_at"]
            if not isinstance(val, str):
                raise ToolError("dream_at must be HH:MM or 'off'.")
            if val.strip().lower() == "off":
                new_overrides["dream_at"] = "off"
            else:
                try:
                    h, m = clock(val)
                except ValueError as err:
                    raise ToolError("dream_at must be HH:MM (24-hour) or 'off'.") from err
                new_overrides["dream_at"] = f"{h:02d}:{m:02d}"

        updated_monitor: dict[str, Any] | None = None
        if "monitor" in args:
            mon_id, entry = _validate_monitor_update(args["monitor"], monitors_by_id, new_overrides)
            mon_map = dict(new_overrides.get("monitors") or {})
            mon_map[mon_id] = entry
            new_overrides["monitors"] = mon_map
            updated_monitor = effective_monitor(monitors_by_id[mon_id], new_overrides)

        save_overrides(store, new_overrides)

        if updated_monitor is not None:
            if updated_monitor.get("enabled", True) is False:
                store.run("UPDATE monitors SET state='paused' WHERE id=?", (updated_monitor["id"],))
            else:
                store.run(
                    "UPDATE monitors SET state='idle',next_run=? WHERE id=?",
                    (_next_monitor_run(updated_monitor, config, at), updated_monitor["id"]),
                )
        if attn is not None:
            _realign_deferred_outbox(config, store, at)

        result = snapshot(config, store, section="all", stamp=at)
        store.event_finish(event, "done", {"overrides_active": result["overrides_active"]})
        return result
    except Exception as err:
        store.event_finish(event, "rejected", {"error": type(err).__name__})
        raise


def _monitor_entries(config: Config, store: Store) -> list[dict[str, Any]]:
    raw = config.get("monitors", []) or []
    if not isinstance(raw, list):
        return []
    overrides = load_overrides(store)
    rows_by_id = {row["id"]: dict(row) for row in store.q("SELECT * FROM monitors")}
    out: list[dict[str, Any]] = []
    for base in raw:
        if not isinstance(base, dict) or not isinstance(base.get("id"), str) or not base["id"]:
            continue
        disabled_by_config = base.get("enabled", True) is False
        item = effective_monitor(base, overrides)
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
        paused = (not disabled_by_config) and (item.get("enabled", True) is False)
        state = "disabled" if disabled_by_config else ("paused" if paused else (row.get("state") or "scheduled"))
        entry: dict[str, Any] = {
            "id": ident,
            "kind": str(item.get("kind", "briefing")),
            "cadence": cadence,
            "timezone": tz,
            "disabled_by_config": disabled_by_config,
            "paused": paused,
            "state": state,
            "last_checked": _iso_local(row.get("last_checked"), tz),
            "next_run": None if (disabled_by_config or paused) else _iso_local(row.get("next_run"), tz),
            "last_status": last_event["status"] if last_event else None,
            "last_error": row.get("last_error"),
        }
        if isinstance(interval, (int, float)) and not isinstance(interval, bool):
            entry["interval_minutes"] = interval
        if isinstance(daily, str):
            entry["daily_at"] = daily
        out.append(entry)
    return out


def wake_held_place(store: Store, surface: str, place: str) -> bool:
    """Whether an operator is holding wake-ups for this surface or place."""
    try:
        entries = json.loads(store.meta_get(WAKE_HOLD_KEY) or "[]")
    except ValueError:
        return False
    return any(isinstance(entry, str) and entry and (entry == surface or place.startswith(entry)) for entry in entries)


def broken_wakes(store: Store) -> list[tuple[str, dict[str, Any]]]:
    """(place name, record) for each place that has lost its wake-ups. A held place is
    left out: the operator has already taken it out of service."""
    found = []
    prefix = WAKE_BROKEN_PREFIX
    for row in store.q("SELECT key, value FROM meta WHERE substr(key,1,?)=?", (len(prefix), prefix)):
        place = row["key"][len(prefix):]
        if wake_held_place(store, place.split(":", 1)[0], place):
            continue
        try:
            record = json.loads(row["value"])
        except ValueError:
            continue
        label = store.one("SELECT place_label FROM journal WHERE place=? AND place_label!='' ORDER BY id DESC LIMIT 1", (place,))
        found.append((label["place_label"] if label else place, record))
    return found


def _wake_entries(config: Config, store: Store) -> dict[str, Any]:
    pending_follow_ups = store.one("SELECT count(*) AS n FROM thoughts WHERE state='pending'")["n"]
    active_tasks = {
        row["state"]: row["n"]
        for row in store.q("SELECT state, count(*) AS n FROM tasks WHERE state IN ('queued','running') GROUP BY state")
    }
    broken: list[dict[str, Any]] = []
    for place, record in broken_wakes(store):
        broken.append({"place": place, "reason": record.get("reason"), "since": _iso_local(record.get("since"), config.timezone)})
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
        "wake_broken": broken,
    }


def snapshot(config: Config, store: Store, *, section: str = "all", stamp: float | None = None) -> dict[str, Any]:
    """Return a structured, secret-free view of Vigil's proactive schedule."""
    if section not in SECTIONS:
        raise ValueError(f"section must be one of: {', '.join(SECTIONS)}")
    at = now() if stamp is None else stamp
    overrides = load_overrides(store)
    result: dict[str, Any] = {
        "timezone": config.timezone,
        "now": _iso_local(at, config.timezone),
        "overrides_active": bool(overrides),
    }
    if section in ("all", "monitors"):
        result["monitors"] = _monitor_entries(config, store)
    if section in ("all", "attention"):
        result["attention"] = Outbox(config, store).schedule_summary(stamp=at)
    if section in ("all", "dream"):
        result["dream"] = {
            "dream_at": effective_dream_at(config, store),
            "last_dream": store.meta_get("last_dream"),
        }
        for key in ("last_dream_check", "last_dream_error"):
            if store.meta_get(key):
                result["dream"][key] = store.meta_get(key)
    if section in ("all", "wakes"):
        result["wakes"] = _wake_entries(config, store)
    return result


def brief_line(config: Config, store: Store, *, stamp: float | None = None) -> str | None:
    """Compact 1-line summary for owner-private presence briefs, or None when no proactive schedule is configured."""
    raw_monitors = config.get("monitors", []) or []
    overrides = load_overrides(store)
    has_budget = bool(config.get("attention_budget")) or bool(overrides.get("attention_budget"))
    outbox_counts = {
        row["state"]: row["n"]
        for row in store.q("SELECT state, count(*) AS n FROM outbox WHERE state IN ('pending','deferred') GROUP BY state")
    }
    pending = outbox_counts.get("pending", 0)
    deferred = outbox_counts.get("deferred", 0)
    if not raw_monitors and not has_budget and not pending and not deferred and not overrides:
        return None
    parts: list[str] = []
    if isinstance(raw_monitors, list) and raw_monitors:
        labels = []
        for m in raw_monitors:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            disabled_by_config = m.get("enabled", True) is False
            eff = effective_monitor(m, overrides)
            if disabled_by_config:
                labels.append(f"{eff['id']} [disabled]")
            elif eff.get("enabled", True) is False:
                labels.append(f"{eff['id']} [paused]")
            else:
                labels.append(str(eff["id"]))
        shown = ", ".join(labels[:5]) + ("…" if len(labels) > 5 else "")
        parts.append(f"{len(labels)} monitor{'s' if len(labels) != 1 else ''} ({shown})")
    try:
        attn = Outbox(config, store).schedule_summary(stamp=stamp)
        parts.append("briefings " + (", ".join(attn["briefing_times"]) if attn["briefing_times"] else "off"))
        parts.append(f"quiet {attn['quiet_hours_start']}–{attn['quiet_hours_end']}")
    except Exception:
        pass
    dream_at = effective_dream_at(config, store)
    if dream_at and str(dream_at).lower() != "off":
        parts.append(f"dream {dream_at}")
    elif str(dream_at).lower() == "off":
        parts.append("dream off")
    parts.append(f"outbox {pending} pending, {deferred} deferred")
    return (
        f"Proactive schedule ({config.timezone}): {'; '.join(parts)}. "
        "Use mind_schedule to inspect, mind_schedule_update to adjust when asked, and mind_outbox_list for staged items; "
        "do not add duplicate mind_follow_up loops for active monitors."
    )
