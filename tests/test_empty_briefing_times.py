"""Tests for pausing daily briefings with `briefing_times = []`."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from vigil import schedule
from vigil.config import Config
from vigil.daemon import Daemon
from vigil.outbox import BRIEFING_PAUSED_AT, Outbox


def _make_daemon(tmp_path: Path, briefing_times: list[str] | None = None) -> Daemon:
    home = tmp_path / "vigil"
    home.mkdir(parents=True)
    times = '["08:00", "16:00"]' if briefing_times is None else str(briefing_times).replace("'", '"')
    (home / "vigil.toml").write_text(
        'schema = 1\n\n[agent]\nname = "Helper"\ntimezone = "UTC"\n\n'
        '[owner]\nname = "Owner"\nos_user = "owner"\n\n'
        '[attention_budget]\nquiet_hours_start = "20:00"\nquiet_hours_end = "08:00"\n'
        f'max_interrupts_per_day = 3\nbriefing_times = {times}\n',
        encoding="utf-8",
    )
    return Daemon(Config.load(home))


def test_empty_briefing_times_allowed_in_config_and_schedule_summary(tmp_path: Path) -> None:
    d = _make_daemon(tmp_path, briefing_times=[])
    outbox = Outbox(d.config, d.store)
    stamp = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc).timestamp()

    assert outbox.next_digest(stamp) is None
    summary = outbox.schedule_summary(stamp=stamp)
    assert summary["briefing_times"] == []
    assert summary["next_briefing_at"] is None

    # Deferred briefing items stay paused and do not trigger proactive wakes while paused
    outbox.emit("briefing", "Morning recap", "Details", stamp=stamp)
    assert outbox.next_wake_wait(stamp=stamp) is None
    assert outbox.ready_unwoken(stamp=stamp + 86400) == []

    # Brief summary renders "briefings off" instead of trailing whitespace
    summary_line = schedule.brief_line(d.config, d.store, stamp=stamp)
    assert summary_line is not None
    assert "briefings off" in summary_line


def test_mind_schedule_update_pauses_and_resumes_briefings_and_realigns_outbox(tmp_path: Path) -> None:
    d = _make_daemon(tmp_path)
    outbox = Outbox(d.config, d.store)
    stamp = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc).timestamp()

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

    # Quiet hours still compute a finite quiet_end for pending owner commitments/items
    quiet_stamp = dt.datetime(2026, 12, 18, 22, 0, tzinfo=dt.timezone.utc).timestamp()
    outbox_paused = Outbox(d.config, d.store)
    expected_end = dt.datetime(2026, 12, 19, 8, 0, tzinfo=dt.timezone.utc).timestamp()
    assert outbox_paused.quiet_end(quiet_stamp) == expected_end

    # Resume briefings after vacation: deferred item realigns back to the next scheduled briefing
    resumed = schedule.apply_update(
        d.config,
        d.store,
        {"reason": "Back from vacation", "briefing_times": ["09:00"]},
        stamp=stamp,
    )
    assert resumed["attention"]["briefing_times"] == ["09:00"]
    assert resumed["attention"]["next_briefing_at"] is not None
    row_resumed = d.store.one("SELECT available_at FROM outbox WHERE id=?", (item_id,))
    assert row_resumed["available_at"] < BRIEFING_PAUSED_AT
