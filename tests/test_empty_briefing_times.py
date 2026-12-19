"""Tests for pausing daily briefings with `briefing_times = []`."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

from vigil import schedule
from vigil.config import Config
from vigil.daemon import Daemon
from vigil.outbox import BRIEFING_PAUSED_AT, Outbox


def _make_daemon(
    tmp_path: Path,
    briefing_times: list[str] | None = None,
    *,
    timezone: str = "UTC",
    quiet_start: str = "20:00",
    quiet_end: str = "08:00",
) -> Daemon:
    home = tmp_path / "vigil"
    home.mkdir(parents=True, exist_ok=True)
    times = '["08:00", "16:00"]' if briefing_times is None else str(briefing_times).replace("'", '"')
    (home / "vigil.toml").write_text(
        f'schema = 1\n\n[agent]\nname = "Helper"\ntimezone = "{timezone}"\n\n'
        '[owner]\nname = "Owner"\nos_user = "owner"\n\n'
        f'[attention_budget]\nquiet_hours_start = "{quiet_start}"\nquiet_hours_end = "{quiet_end}"\n'
        f'max_interrupts_per_day = 3\nbriefing_times = {times}\n',
        encoding="utf-8",
    )
    return Daemon(Config.load(home))


def test_empty_briefing_times_allowed_in_config_and_schedule_summary(tmp_path: Path) -> None:
    d = _make_daemon(tmp_path, briefing_times=[])
    outbox = Outbox(d.config, d.store)
    stamp = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC).timestamp()

    assert outbox.next_digest(stamp) is None
    summary = outbox.schedule_summary(stamp=stamp)
    assert summary["briefing_times"] == []
    assert summary["next_briefing_at"] is None

    # Deferred briefing items stay paused and do not trigger proactive wakes while paused
    outbox.emit("briefing", "Morning recap", "Details", stamp=stamp)
    assert outbox.next_wake_wait(stamp=stamp) is None
    assert outbox.ready_unwoken(stamp=stamp + 86400) == []

    # Interrupts raised during quiet hours while briefings are off release at quiet_end (not 2100)
    # and if left unacknowledged into the next quiet window, re-offer at the following quiet_end.
    quiet_stamp = dt.datetime(2026, 12, 18, 22, 0, tzinfo=dt.UTC).timestamp()
    outbox.emit("interrupt", "Prod alert", "Check service", stamp=quiet_stamp)
    expected_wake = dt.datetime(2026, 12, 19, 8, 0, tzinfo=dt.UTC).timestamp()
    assert outbox.next_wake_wait(stamp=quiet_stamp) == expected_wake - quiet_stamp
    ready = outbox.ready_unwoken(stamp=expected_wake)
    assert len(ready) == 1

    # Unacknowledged interrupt digest carried into next quiet window re-offers next morning (not 2100)
    next_quiet = dt.datetime(2026, 12, 19, 21, 0, tzinfo=dt.UTC).timestamp()
    next_morning = dt.datetime(2026, 12, 20, 8, 0, tzinfo=dt.UTC).timestamp()
    outbox.flush(next_quiet)
    assert outbox.next_wake_wait(stamp=next_quiet) == next_morning - next_quiet
    assert len(outbox.ready_unwoken(stamp=next_morning)) == 1

    # Brief summary renders "briefings off" instead of trailing whitespace
    summary_line = schedule.brief_line(d.config, d.store, stamp=stamp)
    assert summary_line is not None
    assert "briefings off" in summary_line


def test_mind_schedule_update_pauses_and_resumes_briefings_and_realigns_outbox(tmp_path: Path) -> None:
    d = _make_daemon(tmp_path)
    outbox = Outbox(d.config, d.store)
    stamp = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC).timestamp()

    # Stage a deferred briefing while 08:00/16:00 briefings are active
    item_id = outbox.emit("briefing", "Digest item", "Body", stamp=stamp)
    row_before = d.store.one("SELECT available_at FROM outbox WHERE id=?", (item_id,))
    assert row_before["available_at"] < BRIEFING_PAUSED_AT

    # Pause briefings for time off: briefing_times = []
    updated = schedule.apply_update(
        d.config,
        d.store,
        {"reason": "Going on vacation", "briefing_times": []},
        stamp=stamp,
    )
    assert updated["attention"]["briefing_times"] == []
    assert updated["attention"]["next_briefing_at"] is None
    row_paused = d.store.one("SELECT available_at FROM outbox WHERE id=?", (item_id,))
    assert row_paused["available_at"] == BRIEFING_PAUSED_AT
    assert Outbox(d.config, d.store).next_wake_wait(stamp=stamp) is None

    # Resume briefings after vacation: deferred item realigns to exact next slot (2026-12-19 09:00 UTC)
    resumed = schedule.apply_update(
        d.config,
        d.store,
        {"reason": "Back from vacation", "briefing_times": ["09:00"]},
        stamp=stamp,
    )
    assert resumed["attention"]["briefing_times"] == ["09:00"]
    assert resumed["attention"]["next_briefing_at"] is not None
    row_resumed = d.store.one("SELECT available_at FROM outbox WHERE id=?", (item_id,))
    expected_slot = dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC).timestamp()
    assert row_resumed["available_at"] == expected_slot


def test_direct_vigil_toml_pause_resume_self_heals_and_dst_quiet_end(tmp_path: Path) -> None:
    # 1. Direct vigil.toml pause & resume self-heals deferred rows on flush()
    d = _make_daemon(tmp_path, briefing_times=["08:00", "16:00"])
    stamp = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC).timestamp()
    item_id = Outbox(d.config, d.store).emit("briefing", "Toml digest", "Body", stamp=stamp)
    d.store.close()

    # Edit vigil.toml directly to pause briefings -> flush pushes item to BRIEFING_PAUSED_AT
    d2 = _make_daemon(tmp_path, briefing_times=[])
    Outbox(d2.config, d2.store).flush(stamp + 18000)  # past 16:00; must NOT digest while paused
    row_paused = d2.store.one("SELECT state, available_at FROM outbox WHERE id=?", (item_id,))
    assert row_paused["state"] == "deferred"
    assert row_paused["available_at"] == BRIEFING_PAUSED_AT
    d2.store.close()

    # Edit vigil.toml directly to resume briefings -> flush realigns item off BRIEFING_PAUSED_AT
    d3 = _make_daemon(tmp_path, briefing_times=["09:00"])
    Outbox(d3.config, d3.store).flush(stamp)
    row_resumed = d3.store.one("SELECT state, available_at FROM outbox WHERE id=?", (item_id,))
    assert row_resumed["state"] == "deferred"
    assert row_resumed["available_at"] == dt.datetime(2026, 12, 19, 9, 0, tzinfo=dt.UTC).timestamp()
    d3.store.close()

    # 2. DST spring-forward gap in America/Los_Angeles (2026-03-08 02:30 does not exist -> 03:00 PDT)
    dst_dir = tmp_path / "dst"
    d_dst = _make_daemon(
        dst_dir,
        briefing_times=[],
        timezone="America/Los_Angeles",
        quiet_start="22:00",
        quiet_end="02:30",
    )
    la = ZoneInfo("America/Los_Angeles")
    before_gap = dt.datetime(2026, 3, 8, 1, 0, tzinfo=la).timestamp()
    expected_after_gap = dt.datetime(2026, 3, 8, 3, 0, tzinfo=la).timestamp()
    assert Outbox(d_dst.config, d_dst.store).quiet_end(before_gap) == expected_after_gap
    d_dst.store.close()

    # 3. DST fall-back fold in America/Los_Angeles (2026-11-01, quiet 22:00-01:55 -> first 01:55 PDT)
    fall_dir = tmp_path / "dst_fall"
    d_fall = _make_daemon(
        fall_dir,
        briefing_times=[],
        timezone="America/Los_Angeles",
        quiet_start="22:00",
        quiet_end="01:55",
    )
    start_fold = dt.datetime(2026, 11, 1, 1, 0, tzinfo=la, fold=0).timestamp()
    expected_first_end = dt.datetime(2026, 11, 1, 1, 55, tzinfo=la, fold=0).timestamp()
    assert Outbox(d_fall.config, d_fall.store).quiet_end(start_fold) == expected_first_end
    d_fall.store.close()
