"""
Step 0: one writer at a time on the Play By Play tab, by the clock.

WHY: two writers change each league's Play By Play tab -- this watcher and
bball-bots' morning job -- from two repositories, so no GitHub concurrency
group keeps them apart, and Sheets has no conditional write. sheets.py
sends a failed PUT again from the same body: if Google applied the first
one and answered 503, and the morning job added a row in between, the
replay erases that row. The fix is ownership by UTC time of day, checked
in code immediately before every write (write_window.py):

    10:30-14:45 morning job  |  15:00-10:00 watcher  |  10:00-10:30, 14:45-15:00 nobody

    pip install pytest && python -m pytest tests/ -q
"""

from datetime import datetime, time, timedelta, timezone

import pytest

import leagues
import sheets
import write_window
import wnba_playbyplay_live as live
from test_rewrite_safety import EARLIER, STALE_CAPTURE, TODAYS_ROWS, pbp, poll_world

GRADING = "https://api.github.com/repos/FirstIQ/bball-bots/actions/workflows/live-grading.yml/dispatches"


def at(hh, mm, ss=0, day=17):
    return datetime(2026, 9, day, hh, mm, ss, tzinfo=timezone.utc)


def clock(monkeypatch, when):
    """The watcher's clock, for its window checks only. (The harness keeps
    the rest of the poll at 19:12 Eastern, 23:12 UTC.)"""
    monkeypatch.setattr(live, "utc_now", lambda: when)


# --- the windows themselves -------------------------------------------------


@pytest.mark.parametrize("league", leagues.ALL, ids=lambda lg: lg.key)
def test_the_watcher_and_the_morning_job_never_own_the_same_minute(league):
    """THE invariant. The morning job's window is bball-bots' number,
    duplicated here; if either side moves, this must still hold."""
    midnight = at(0, 0)
    for minute in range(24 * 60):
        now = midnight + timedelta(minutes=minute)
        assert not (league.pbp_write_window.contains(now) and league.morning_job_pbp_window.contains(now)), \
            f"{league.key}: both writers own {now:%H:%M} UTC"


@pytest.mark.parametrize("league", leagues.ALL, ids=lambda lg: lg.key)
def test_the_windows_are_the_ones_the_owner_approved(league):
    assert league.pbp_write_window == write_window.Window(time(15, 0), time(10, 0))
    assert league.morning_job_pbp_window == write_window.Window(time(10, 30), time(14, 45))


@pytest.mark.parametrize("league", leagues.ALL, ids=lambda lg: lg.key)
def test_nobody_writes_in_the_two_margins(league):
    for start, end in ((at(10, 0), at(10, 30)), (at(14, 45), at(15, 0))):
        now = start
        while now < end:
            assert not league.pbp_write_window.contains(now), now
            assert not league.morning_job_pbp_window.contains(now), now
            now += timedelta(minutes=1)


def test_a_window_that_runs_past_midnight():
    w = write_window.Window(time(15, 0), time(10, 0))
    assert w.contains(at(15, 0)) and w.contains(at(23, 59)) and w.contains(at(0, 0)) and w.contains(at(9, 59))
    assert not w.contains(at(10, 0)) and not w.contains(at(12, 0)) and not w.contains(at(14, 59, 59))
    assert w.seconds_left(at(9, 0)) == 3600
    assert w.seconds_left(at(23, 0)) == 11 * 3600


def test_the_clock_is_read_in_utc_whatever_zone_it_comes_in():
    w = leagues.WNBA.pbp_write_window
    eastern_6am = datetime(2026, 9, 17, 6, 0, tzinfo=live.LOCAL_TZ)  # 10:00 UTC
    assert not w.contains(eastern_6am)
    with pytest.raises(ValueError):
        w.contains(datetime(2026, 9, 17, 12, 0))  # naive: refused, never guessed


def test_the_write_budget_covers_every_retry_sheets_can_make():
    """5 attempts of up to 60s plus 5+10+20+40s of backoff (+1s jitter
    each) for the PUT; one 60s POST more when the grid is grown first."""
    assert sheets.worst_case_seconds(retried=True) == 5 * 60 + (5 + 10 + 20 + 40) + 4
    assert sheets.worst_case_seconds(retried=False) == 60
    assert live.PBP_REWRITE_BUDGET_SECONDS == 379
    assert live.PBP_GROW_AND_REWRITE_BUDGET_SECONDS == 439
    # A write started at the last allowed moment, and all its retries, end
    # before the margin does: the morning job never starts on top of it.
    assert live.PBP_GROW_AND_REWRITE_BUDGET_SECONDS < 30 * 60


@pytest.mark.parametrize("when, budget, allowed", [
    (at(9, 53, 41), 379, True),    # 379s left: exactly enough
    (at(9, 53, 42), 379, False),   # 378s left: a retry could run past 10:00
    (at(9, 52, 41), 439, True),
    (at(9, 52, 42), 439, False),
    (at(14, 59, 59), 1, False),    # still the margin
    (at(15, 0), 379, True),
])
def test_a_write_starts_only_if_its_retries_finish_inside_the_window(when, budget, allowed):
    ok, why = write_window.may_write(leagues.NBA.pbp_write_window, when, budget)
    assert ok is allowed
    assert (why == "") is allowed


# --- what the watcher does with them ------------------------------------------


@pytest.mark.parametrize("when", [at(10, 0), at(10, 15), at(12, 0), at(14, 45), at(14, 59)],
                         ids=lambda t: f"{t:%H%M}UTC")
def test_outside_its_window_the_watcher_changes_nothing_in_the_tab(monkeypatch, capsys, when):
    """Any run -- a scheduled poll or a workflow_dispatch -- goes through
    main(), and main() checks the clock."""
    before = [live.PBP_HEADER, *EARLIER, *STALE_CAPTURE]
    world = poll_world(before)
    clock(monkeypatch, when)

    world.run(monkeypatch)

    assert pbp(world).writes == []
    assert world.tab("Play By Play") == before
    out = capsys.readouterr().out
    assert out.count("::warning::") == 1, out  # one loud line, not one per check
    assert "::warning::WNBA: NOT rewriting 'Play By Play'" in out
    assert "outside this watcher's window" in out


def test_the_next_poll_inside_the_window_does_the_work(monkeypatch):
    world = poll_world([live.PBP_HEADER, *EARLIER, *STALE_CAPTURE])
    clock(monkeypatch, at(12, 0))
    world.run(monkeypatch)
    clock(monkeypatch, at(15, 5))
    world.run(monkeypatch)

    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]


def test_a_write_is_not_started_when_its_retries_could_run_past_10_utc(monkeypatch, capsys):
    before = [live.PBP_HEADER, *EARLIER]
    world = poll_world(before)
    clock(monkeypatch, at(9, 55))  # 300s left; the rewrite may take 379s

    world.run(monkeypatch)

    assert pbp(world).writes == []
    assert world.tab("Play By Play") == before
    assert "closes in 300s" in capsys.readouterr().out


def test_growing_the_grid_counts_toward_the_budget(monkeypatch):
    """At 09:53:00 the rewrite alone (379s) fits but growing the grid first
    (60s more) does not: neither the grid nor the rows change."""
    before = [live.PBP_HEADER, *EARLIER]
    world = poll_world(before)
    pbp(world).row_count = len(before)  # full: the rewrite must grow it
    clock(monkeypatch, at(9, 53, 0))

    world.run(monkeypatch)

    assert pbp(world).writes == []
    assert pbp(world).row_count == len(before)


def test_the_clock_is_read_again_immediately_before_the_write(monkeypatch):
    """The poll started at 09:40 UTC, with plenty of time. By the write
    call it is 09:58: the write is not started."""
    before = [live.PBP_HEADER, *EARLIER]
    world = poll_world(before)
    times = iter([at(9, 40), at(9, 58), at(9, 58), at(9, 58)])
    monkeypatch.setattr(live, "utc_now", lambda: next(times))

    world.run(monkeypatch)

    assert pbp(world).writes == []


def test_inside_its_window_the_watcher_writes_as_before(monkeypatch):
    world = poll_world([live.PBP_HEADER, *EARLIER])
    clock(monkeypatch, at(9, 50))

    world.run(monkeypatch)

    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]


def test_the_tab_is_not_created_outside_the_window(monkeypatch):
    world = poll_world([live.PBP_HEADER])
    del world.spreadsheet.tabs["Play By Play"]
    clock(monkeypatch, at(12, 0))

    world.run(monkeypatch)

    assert "Play By Play" not in world.spreadsheet.tabs
    assert "Play By Play" not in world.spreadsheet.created


def test_a_game_whose_rows_were_not_written_is_not_graded(monkeypatch):
    """Grading reads the plays off the sheet; when the window stopped the
    write they are not there. The poll that writes them dispatches."""
    monkeypatch.setenv("MAIN_PIPELINE_DISPATCH_TOKEN", "test-token")
    world = poll_world([live.PBP_HEADER, *EARLIER])
    clock(monkeypatch, at(12, 0))
    world.run(monkeypatch)
    assert GRADING not in world.dispatched

    clock(monkeypatch, at(15, 5))
    world.run(monkeypatch)
    assert world.dispatched.count(GRADING) == 1


def test_a_started_game_seen_outside_the_window_is_an_error(monkeypatch, capsys):
    """The signal that the window's edges are wrong for this league."""
    world = poll_world([live.PBP_HEADER, *EARLIER])
    clock(monkeypatch, at(14, 50))

    world.run(monkeypatch)

    out = capsys.readouterr().out
    assert "::error::WNBA: started regular-season game(s) seen at 14:50 UTC" in out
    assert "CON @ ATL (in)" in out


def test_no_error_for_a_started_game_inside_the_window(monkeypatch, capsys):
    world = poll_world([live.PBP_HEADER, *EARLIER])
    clock(monkeypatch, at(23, 0))

    world.run(monkeypatch)

    assert "::error::" not in capsys.readouterr().out


def test_a_dry_run_is_never_blocked_and_says_what_the_window_would_do(monkeypatch, capsys):
    monkeypatch.setenv("FIRSTIQ_DRY_RUN", "1")
    before = [live.PBP_HEADER, *EARLIER]
    world = poll_world(before)
    clock(monkeypatch, at(12, 0))

    world.run(monkeypatch)

    out = capsys.readouterr().out
    assert "DRY RUN: would rewrite 'Play By Play'" in out
    assert "DRY RUN: the clock window (15:00 to 10:00 UTC) would NOT allow this write now" in out
    assert pbp(world).writes == []


# --- the race the window closes (review finding B1, Step 1 variant) ----------

# A row bball-bots' morning job writes. It only writes inside its own window.
MORNING_ROW = ["397", "2026-09-14", "SEA @ LA", "1", "9:55", "595", "Seattle Storm", "0", "2",
               "morning repair", "Y"]


def run_the_race(monkeypatch, when):
    """The watcher's rewrite SHRINKS the tab (a 5-row capture becomes 3), is
    applied, and Google answers 503. Before sheets.py sends the same body
    again, the morning job writes a row at the end of the data -- into the
    tail the rewrite just cleared. If the watcher wrote nothing, the morning
    job writes after the poll instead. Each writer writes only if its own
    window allows it.

    Returns (the tab afterwards, whether the morning job wrote)."""
    world = poll_world([live.PBP_HEADER, *EARLIER, *STALE_CAPTURE])
    morning_wrote = []

    def morning_job():
        if morning_wrote:
            return
        allowed, _ = write_window.may_write(leagues.WNBA.morning_job_pbp_window, when, 0)
        morning_wrote.append(allowed)
        if allowed:
            pbp(world).values.append(list(MORNING_ROW))

    pbp(world).replay_after_commit = morning_job
    clock(monkeypatch, when)
    world.run(monkeypatch)
    morning_job()
    return world.tab("Play By Play"), morning_wrote[0]


@pytest.mark.parametrize("when", [at(12, 0), at(11, 0), at(23, 12)],
                         ids=["morning-window", "manual-run-at-11", "watcher-window"])
def test_a_replayed_full_tab_put_never_erases_the_other_writers_row(monkeypatch, when):
    """With the window only one of them may write at any time: at 12:00 UTC
    the watcher (a workflow_dispatch, say) does not write at all; at 23:12
    UTC the morning job does not. Whatever the morning job wrote survives."""
    tab, morning_wrote = run_the_race(monkeypatch, when)

    if morning_wrote:
        assert MORNING_ROW in tab, "the replay erased the morning job's row"
    else:
        assert tab == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]


def test_control_without_the_window_check_the_test_above_fails(monkeypatch):
    """The same race with the watcher's window check removed: the watcher
    writes at 12:00 UTC, the morning job writes in between, and the replay
    erases its row. So the test above can fail, and does without Step 0."""
    monkeypatch.setattr(live, "pbp_window_check", lambda *args, **kwargs: True)

    tab, morning_wrote = run_the_race(monkeypatch, at(12, 0))

    assert morning_wrote
    assert MORNING_ROW not in tab
