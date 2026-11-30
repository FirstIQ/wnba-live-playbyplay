"""
A captured game is checked again while it can still change.

WHY: once both teams had a scoring row on Play By Play, the game was
skipped for good, and its Live First Basket row was appended once and never
revisited. So a score ESPN entered late (BKN @ CLE, 2026-10-24: free throws
at 11:16 entered after a three at 10:51) never reached either tab; a failed
athlete lookup on the capturing poll lost the first-basket row for good
(and grading went out without it); a first score with no participant
recorded the NEXT scorer; and an athlete with "position": null had no
player at all.

The rules these tests pin:
- a game is skipped without a fetch only when its plays show both teams
  scored, its first-basket row exists, and the scoreboard no longer shows
  it in period one (state "in", period 1);
- a re-fetch that finds the same rows (compared as text, the first 11
  columns) writes nothing; one that finds different rows replaces them;
- a different first basket updates that ONE row in place (A{i}:K{i},
  USER_ENTERED), keeping Event ID, Date, Matchup and Captured At;
- grading is dispatched only once the plays are captured AND the
  first-basket row exists, and at most once per game;
- a feed whose first counted score does not start from 0-0 is rejected.

    pip install pytest && python -m pytest tests/ -q
"""

from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

import harness
import wnba_playbyplay_live as live
from harness import World, event, play, summary, team

ATL = team("20", "Atlanta Dream", "ATL")   # home
CON = team("18", "Connecticut Sun", "CONN")  # away
EID = "401"
MATCHUP = "CON @ ATL"
GRADING = "https://api.github.com/repos/FirstIQ/bball-bots/actions/workflows/live-grading.yml/dispatches"
LATER = datetime(2026, 9, 17, 19, 17, 5, tzinfo=ZoneInfo("America/New_York"))

ATHLETES = {
    "c1": {"fullName": "Con Shooter", "position": {"abbreviation": "G"}},
    "a1": {"fullName": "Atl Free Thrower", "position": {"abbreviation": "F"}},
    "a2": {"fullName": "Atl Driver", "position": {"abbreviation": "C"}},
}


def summary_url():
    return live.LEAGUE.summary_url(EID)


def jump_ball():
    return play(1, "12:00", ATL, "a2", "Jump ball won by Atlanta", kind="Jumpball")


def con_three(away=3, home=0, seq=2):
    return play(seq, "10:51", CON, "c1", "Con Shooter makes 25-foot three", made=True, points=3,
                away=away, home=home)


def atl_basket(away=3, home=2, seq=3):
    return play(seq, "10:20", ATL, "a2", "Atl Driver makes driving layup", made=True,
                away=away, home=home, kind="Driving Layup Shot")


def atl_free_throw(seq=4):
    """Happened at 11:16, before the three; entered after it."""
    return play(seq, "11:16", ATL, "a1", "Atl Free Thrower makes free throw 1 of 2", made=True, points=1,
                home=1, kind="Free Throw - 1 of 2")


def as_first_entered():
    return summary(CON, ATL, [jump_ball(), con_three(), atl_basket()])


def as_corrected():
    """The late free throw added, every running score corrected from 0-0."""
    return summary(CON, ATL, [jump_ball(), con_three(away=3, home=1), atl_basket(away=3, home=3),
                              atl_free_throw()])


def world_for(feed, period=1, state="in", athletes=None, tabs=None):
    if tabs is None:
        tabs = {"Play By Play": [live.PBP_HEADER], "Live First Basket": [live.FB_HEADER]}
    return World(tabs, [event(EID, CON, ATL, state, period=period, clock="10:00")], {EID: feed},
                 dict(ATHLETES if athletes is None else athletes))


def scoreboard(world, period, state="in"):
    world.events = [event(EID, CON, ATL, state, period=period, clock="10:00")]


def as_sheet_text(world):
    """What the next poll reads back: Sheets returns every cell as text."""
    for ws in world.spreadsheet.tabs.values():
        ws.values = [["" if c is None else str(c) for c in r] for r in ws.values]


def rows_for(world, tab, event_id=EID):
    return [[str(c) for c in r[:11]] for r in world.tab(tab)[1:] if r and r[0] == event_id]


def writes(world, tab):
    ws = world.spreadsheet.tabs.get(tab)
    return list(ws.writes) if ws else []


def grading_dispatches(world):
    return world.dispatched.count(GRADING)


@pytest.fixture
def dispatch_token(monkeypatch):
    monkeypatch.setenv("MAIN_PIPELINE_DISPATCH_TOKEN", "test-token")


def spy_on_update(ws):
    """Records each update()'s (range, value_input_option) on a fake tab."""
    calls = []
    real = ws.update

    def update(*, range_name, values, value_input_option=None):
        calls.append((range_name, value_input_option))
        return real(range_name=range_name, values=values, value_input_option=value_input_option)

    ws.update = update
    return calls


# 1 ---------------------------------------------------------------------


def test_a_late_entry_corrected_in_period_one_reaches_both_tabs(monkeypatch):
    world = world_for(as_first_entered()).run(monkeypatch)
    first = rows_for(world, "Live First Basket")
    assert [r[3:5] for r in first] == [["Con Shooter", "c1"]]
    as_sheet_text(world)

    # Poll 2, five minutes later, still in period 1: ESPN has added the
    # 11:16 free throw and corrected the running scores.
    monkeypatch.setattr(harness, "NOW", LATER)
    world.summaries = {EID: as_corrected()}
    fb_ws = world.spreadsheet.tabs["Live First Basket"]
    fb_writes_before = list(fb_ws.writes)
    fb_updates = spy_on_update(fb_ws)
    world.run(monkeypatch)

    fresh = world_for(as_corrected()).run(monkeypatch)
    fresh_fb = rows_for(fresh, "Live First Basket")

    fb = rows_for(world, "Live First Basket")
    assert len(fb) == 1, fb
    row = fb[0]
    assert row[3:5] == ["Atl Free Thrower", "a1"]
    assert row[5] == "Atlanta Dream" and row[8] == "1" and row[9] == "11:16"
    # Player..Clock as a fresh capture of the corrected feed gives them...
    assert row[3:10] == fresh_fb[0][3:10]
    # ...Event ID, Date, Matchup and Captured At as poll 1 wrote them.
    assert row[:3] == first[0][:3] and row[10] == first[0][10]
    # One update of that row's Player..Clock cells only, typed as a person
    # would: the cells it keeps are not sent, so they are not re-typed.
    assert fb_ws.writes[len(fb_writes_before):] == ["update:D2:J2"]
    assert fb_updates == [("D2:J2", "USER_ENTERED")]

    assert rows_for(world, "Play By Play") == rows_for(fresh, "Play By Play")


# 2 ---------------------------------------------------------------------


def test_an_unchanged_feed_in_period_one_is_fetched_again_and_writes_nothing(monkeypatch):
    world = world_for(as_first_entered()).run(monkeypatch)
    as_sheet_text(world)
    pbp_before = writes(world, "Play By Play")
    fb_before = writes(world, "Live First Basket")
    world.fetched.clear()

    world.run(monkeypatch)

    assert summary_url() in world.fetched
    assert writes(world, "Play By Play") == pbp_before
    assert writes(world, "Live First Basket") == fb_before


# 3 (control) -----------------------------------------------------------


@pytest.mark.parametrize("period,state", [(2, "in"), (4, "post")])
def test_control_a_finished_capture_past_period_one_is_not_fetched(monkeypatch, period, state):
    world = world_for(as_first_entered()).run(monkeypatch)
    as_sheet_text(world)
    before = world.writes()
    scoreboard(world, period, state)
    world.fetched.clear()

    world.run(monkeypatch)

    assert summary_url() not in world.fetched
    assert world.writes() == before


# 4 ---------------------------------------------------------------------


def test_a_lost_first_basket_row_is_written_later_and_only_then_graded(monkeypatch, dispatch_token):
    no_shooter = {k: v for k, v in ATHLETES.items() if k != "c1"}
    world = world_for(as_first_entered(), athletes=no_shooter).run(monkeypatch)

    assert len(rows_for(world, "Play By Play")) == 3
    assert rows_for(world, "Live First Basket") == []
    assert grading_dispatches(world) == 0
    as_sheet_text(world)

    # Poll 2: the game is in period 3 now, and the lookup works.
    scoreboard(world, 3)
    world.athletes = dict(ATHLETES)
    world.fetched.clear()
    world.run(monkeypatch)

    assert summary_url() in world.fetched
    fb = rows_for(world, "Live First Basket")
    assert [r[3:6] for r in fb] == [["Con Shooter", "c1", "Connecticut Sun"]]
    assert grading_dispatches(world) == 1
    as_sheet_text(world)

    # Poll 3: done.
    world.fetched.clear()
    world.run(monkeypatch)
    assert summary_url() not in world.fetched
    assert grading_dispatches(world) == 1
    assert len(rows_for(world, "Live First Basket")) == 1


# 5 ---------------------------------------------------------------------


def test_a_first_score_with_no_participant_is_not_given_to_the_next_scorer(monkeypatch):
    anonymous_three = con_three()
    anonymous_three["participants"] = []
    world = world_for(summary(CON, ATL, [jump_ball(), anonymous_three, atl_basket()])).run(monkeypatch)

    assert rows_for(world, "Live First Basket") == []
    as_sheet_text(world)

    world.summaries = {EID: as_first_entered()}
    world.run(monkeypatch)

    assert [r[3:6] for r in rows_for(world, "Live First Basket")] == [["Con Shooter", "c1", "Connecticut Sun"]]


# 6 ---------------------------------------------------------------------


def _rejected(monkeypatch, capsys, plays):
    world = world_for(summary(CON, ATL, plays)).run(monkeypatch)
    out = capsys.readouterr().out
    return world, out


@pytest.mark.parametrize("plays", [
    pytest.param([jump_ball(), con_three(away=3, home=2), atl_basket(away=3, home=4)],
                 id="other-team-already-has-points"),
    pytest.param([jump_ball(), play(2, "10:51", CON, "c1", "Con Shooter makes jumper", made=True, away=5),
                  atl_basket(away=5, home=2)],
                 id="scorer-has-more-than-the-play-is-worth"),
    pytest.param([play(1, "12:00", ATL, "a2", "Jump ball won by Atlanta", kind="Jumpball", away=2),
                  play(2, "10:51", CON, "c1", "Con Shooter makes jumper", made=True, away=2),
                  atl_basket(away=2, home=2)],
                 id="points-before-the-first-score"),
])
def test_a_feed_that_does_not_start_from_nil_nil_is_rejected(monkeypatch, capsys, plays):
    world, out = _rejected(monkeypatch, capsys, plays)
    assert "Feed rejected" in out
    assert rows_for(world, "Play By Play") == []
    assert rows_for(world, "Live First Basket") == []


@pytest.mark.parametrize("plays", [
    pytest.param([jump_ball(), con_three(), atl_basket()], id="consistent-running-scores"),
    pytest.param([jump_ball(), con_three(away=0, home=0), atl_basket(away=0, home=0)],
                 id="made-shots-all-showing-nil-nil"),
])
def test_control_a_feed_that_starts_from_nil_nil_is_accepted(monkeypatch, capsys, plays):
    world, out = _rejected(monkeypatch, capsys, plays)
    assert "Feed rejected" not in out
    assert len(rows_for(world, "Play By Play")) == 3
    assert len(rows_for(world, "Live First Basket")) == 1


# 7 ---------------------------------------------------------------------


def test_an_athlete_with_a_null_position_is_still_a_player(monkeypatch):
    response = mock.Mock()
    response.json = lambda: {"fullName": "No Position", "position": None}
    monkeypatch.setattr(live, "_get", lambda url, **kwargs: response)
    live._athlete_cache.clear()
    try:
        assert live.get_player("z1") == {"name": "No Position", "position": ""}
    finally:
        live._athlete_cache.clear()


# 8 ---------------------------------------------------------------------


def test_grading_goes_out_once_across_period_one_rechecks(monkeypatch, dispatch_token):
    world = world_for(as_first_entered())
    fetched_each_poll = []
    for _ in range(3):
        world.fetched.clear()
        world.run(monkeypatch)
        fetched_each_poll.append(summary_url() in world.fetched)
        as_sheet_text(world)

    assert fetched_each_poll == [True, True, True]
    assert grading_dispatches(world) == 1
    assert len(rows_for(world, "Live First Basket")) == 1


# Branches of the fix -----------------------------------------------------


def test_a_dry_run_says_it_would_correct_the_first_basket_and_writes_nothing(monkeypatch, capsys):
    world = world_for(as_first_entered()).run(monkeypatch)
    as_sheet_text(world)
    before = world.writes()
    first = rows_for(world, "Live First Basket")

    monkeypatch.setenv("FIRSTIQ_DRY_RUN", "1")
    world.summaries = {EID: as_corrected()}
    capsys.readouterr()
    world.run(monkeypatch)

    out = capsys.readouterr().out
    assert "DRY RUN: would correct 1 row(s) in 'Live First Basket'" in out
    assert "Atl Free Thrower" in out
    assert world.writes() == before
    assert rows_for(world, "Live First Basket") == first


@pytest.mark.parametrize("second_answer", [
    pytest.param(None, id="fetch-fails"),
    pytest.param(summary(CON, ATL, []), id="no-plays"),
    pytest.param(summary(CON, ATL, [jump_ball(), con_three(away=3, home=2), atl_basket(away=3, home=4)]),
                 id="feed-rejected"),
])
def test_a_failed_or_empty_recheck_keeps_the_saved_rows(monkeypatch, second_answer):
    world = world_for(as_first_entered()).run(monkeypatch)
    as_sheet_text(world)
    before = world.writes()
    saved = {tab: rows_for(world, tab) for tab in ("Play By Play", "Live First Basket")}

    world.summaries = {} if second_answer is None else {EID: second_answer}
    world.fetched.clear()
    world.run(monkeypatch)

    assert summary_url() in world.fetched
    assert world.writes() == before
    assert {tab: rows_for(world, tab) for tab in saved} == saved


def test_a_first_score_whose_participant_has_no_athlete_id_is_retried(monkeypatch):
    three = con_three()
    three["participants"] = [{"athlete": {}}]
    world = world_for(summary(CON, ATL, [jump_ball(), three, atl_basket()])).run(monkeypatch)
    assert rows_for(world, "Live First Basket") == []


def test_a_clock_sheets_hands_back_as_a_time_is_not_a_correction(monkeypatch):
    """The row is appended USER_ENTERED, so Sheets may keep "10:51" as a
    time and read it back as "10:51:00". That is the same clock."""
    world = world_for(as_first_entered()).run(monkeypatch)
    as_sheet_text(world)
    fb_ws = world.spreadsheet.tabs["Live First Basket"]
    assert fb_ws.values[1][9] == "10:51"
    fb_ws.values[1][9] = "10:51:00"
    before = list(fb_ws.writes)
    world.fetched.clear()

    world.run(monkeypatch)

    assert summary_url() in world.fetched
    assert fb_ws.writes == before


# Review round 1 ----------------------------------------------------------


def test_a_late_score_with_an_entry_order_running_score_is_captured(monkeypatch, capsys):
    """ESPN numbers the running score in ENTRY order: the 11:16 free throw,
    entered after the 10:20 layup, shows the score as of its entry (3-3).
    In clock order it is the first score with the away side already on 3;
    in entry order the feed starts from 0-0, so it is accepted."""
    feed = summary(CON, ATL, [jump_ball(), con_three(away=3, home=0, seq=10),
                              atl_basket(away=3, home=2, seq=11),
                              dict(atl_free_throw(seq=30), awayScore=3, homeScore=3)])
    world = world_for(feed).run(monkeypatch)

    assert "Feed rejected" not in capsys.readouterr().out
    assert [r[9] for r in rows_for(world, "Play By Play")] == [
        "Jump ball won by Atlanta", "Atl Free Thrower makes free throw 1 of 2", "Con Shooter makes 25-foot three"]
    assert [r[3:6] for r in rows_for(world, "Live First Basket")] == [["Atl Free Thrower", "a1", "Atlanta Dream"]]


def test_a_null_from_espn_never_leaves_another_rows_value_in_a_cell(monkeypatch):
    """Sheets SKIPS a null in values.update and keeps the old cell, and the
    rewrite has no clear() before it. Today's game was saved above an
    earlier game, so its new rows land where other content was."""
    stale = [EID, "2026-09-17", MATCHUP, "1", "11:30", "690", "Atlanta Dream", "9", "9", "stale play", "N"]
    earlier = ["399", "2026-09-16", "MIN @ PHX", "1", "9:41", "581", "Phoenix Mercury", "7", "7", "old make", "Y"]
    tabs = {"Play By Play": [live.PBP_HEADER, stale, list(stale), list(stale), earlier, list(earlier)],
            "Live First Basket": [live.FB_HEADER]}
    nulls = dict(jump_ball(), awayScore=None, homeScore=None, text=None)
    world = world_for(summary(CON, ATL, [nulls, con_three(), atl_basket()]), tabs=tabs).run(monkeypatch)

    values = world.tab("Play By Play")
    assert not any(c is None for r in values for c in r)
    assert rows_for(world, "Play By Play")[0][7:10] == ["", "", ""]
    assert not any("stale play" in r for r in values)
    assert sum(1 for r in values if "old make" in r) == 2

    as_sheet_text(world)
    before = writes(world, "Play By Play")
    world.run(monkeypatch)
    assert writes(world, "Play By Play") == before


def test_a_stray_cell_right_of_k_does_not_count_as_a_written_row(monkeypatch, capsys):
    """Below the new end, the rewrite blanks A:K; a note in column L stays
    and gspread still reads that row back."""
    blank = [""] * 11
    stray = blank + ["note"]
    tabs = {"Play By Play": [live.PBP_HEADER, blank, blank, blank, blank, stray],
            "Live First Basket": [live.FB_HEADER]}
    world_for(as_first_entered(), tabs=tabs).run(monkeypatch)

    out = capsys.readouterr().out
    assert "read back 3" in out
    assert "WARNING" not in out
