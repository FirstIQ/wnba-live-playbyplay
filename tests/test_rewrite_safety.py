"""
The Play By Play rewrite must never leave the tab emptier than it found it.

WHY: the rewrite used to clear() the tab, write the header, then write
every row to A2:K{n}. When a write failed after the clear, the tab was
left with its header only, and the next poll read that as the truth and
wrote back only today's games: every earlier day's rows were gone. And
gspread pads every row to the widest row in the tab, so one stray cell in
column L made every kept row 12 wide; the rewrite then cleared the tab and
sent 12-wide rows to an A2:K range, which Sheets refuses with a 400.

These tests check what is ON THE TAB afterwards, not which calls made it,
so they hold for any rewrite that does not clear first.

    pip install pytest && python -m pytest tests/ -q
"""

import pytest

import wnba_playbyplay_live as live
from harness import TODAY, World, event, play, summary, team

ATL = team("20", "Atlanta Dream", "ATL")
CON = team("18", "Connecticut Sun", "CONN")

EARLIER = [
    ["399", "2026-09-16", "MIN @ PHX", "1", "9:41", "581", "Phoenix Mercury", "0", "2", "old make", "Y"],
    ["399", "2026-09-16", "MIN @ PHX", "1", "9:02", "542", "Minnesota Lynx", "2", "2", "old answer", "Y"],
]
EARLIER_TOO = [
    ["398", "2026-09-15", "LV @ DAL", "1", "9:50", "590", "Dallas Wings", "0", "0", "old miss", "N"],
    ["398", "2026-09-15", "LV @ DAL", "1", "9:31", "571", "Dallas Wings", "0", "2", "old layup", "Y"],
    ["398", "2026-09-15", "LV @ DAL", "1", "9:12", "552", "Las Vegas Aces", "2", "2", "old reply", "Y"],
]

# What the live game below writes for itself: cut at the play that put the
# second team on the board.
TODAYS_ROWS = [
    ["501", TODAY, "CON @ ATL", 1, "10:00", 600, "Atlanta Dream", 0, 0, "Jump ball won by Atlanta", "N"],
    ["501", TODAY, "CON @ ATL", 1, "9:20", 560, "Atlanta Dream", 0, 2, "Player Two makes driving layup", "Y"],
    ["501", TODAY, "CON @ ATL", 1, "8:10", 490, "Connecticut Sun", 3, 2, "Con Shooter makes 25-foot three", "Y"],
]

# An earlier poll's capture of 501 that only saw Atlanta score: re-fetched,
# and LONGER than what replaces it.
STALE_CAPTURE = [
    ["501", TODAY, "CON @ ATL", "1", "10:00", "600", "Atlanta Dream", "0", "0", "stale jump ball", "N"],
    ["501", TODAY, "CON @ ATL", "1", "9:50", "590", "Connecticut Sun", "0", "0", "stale miss", "N"],
    ["501", TODAY, "CON @ ATL", "1", "9:20", "560", "Atlanta Dream", "0", "2", "stale layup", "Y"],
    ["501", TODAY, "CON @ ATL", "1", "9:00", "540", "Connecticut Sun", "0", "2", "stale miss two", "N"],
    ["501", TODAY, "CON @ ATL", "1", "8:40", "520", "Connecticut Sun", "0", "2", "stale miss three", "N"],
]


def poll_world(pbp_rows):
    """One live WNBA game, 501 CON @ ATL, 6:30 left in Q1, both teams on
    the board. No dispatch token, so nothing is dispatched."""
    tabs = {
        "Play By Play": [list(r) for r in pbp_rows],
        "Live First Basket": [live.FB_HEADER],
        "Post-Tip Dispatch Log": [live.DISPATCH_LOG_HEADER],
        "Live Grading Dispatch Log": [live.DISPATCH_LOG_HEADER],
    }
    events = [event("501", CON, ATL, "in", period=1, clock="6:30")]
    summaries = {"501": summary(CON, ATL, [
        play(1, "10:00", ATL, "a1", "Jump ball won by Atlanta", kind="Jumpball"),
        play(2, "9:20", ATL, "a2", "Player Two makes driving layup", made=True, home=2,
             kind="Driving Layup Shot"),
        play(3, "8:10", CON, "a4", "Con Shooter makes 25-foot three", made=True, points=3, away=3, home=2),
        play(4, "7:40", ATL, "a1", "Player One makes jumper", made=True, away=3, home=4),
    ])}
    athletes = {"a2": {"fullName": "Player Two", "position": {"abbreviation": "G"}}}
    return World(tabs, events, summaries, athletes)


def pbp(world):
    return world.spreadsheet.tabs["Play By Play"]


@pytest.mark.parametrize("failing", ["*", "update", "batch_update"],
                         ids=["every-write-fails", "every-update-fails", "every-batch-fails"])
def test_failed_write_keeps_earlier_days(monkeypatch, failing):
    """'*': every write to the tab fails, whichever call the write uses.
    'update': every update() fails but clear() and resize() still work --
    the case that used to empty the tab. Step 2 sends no update(), so its
    write goes through. 'batch_update': Step 2's one call fails."""
    before = [live.PBP_HEADER, *EARLIER]
    world = poll_world(before)
    pbp(world).fail_on = failing

    if failing == "update":
        world.run(monkeypatch)
        assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]
        return
    with pytest.raises((Exception, SystemExit)):
        world.run(monkeypatch)

    assert world.tab("Play By Play") == before

    # The next poll, with Sheets healthy again, still has the earlier day.
    pbp(world).fail_on = None
    world.run(monkeypatch)
    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]


def test_rewrite_never_clears_the_tab(monkeypatch):
    world = poll_world([live.PBP_HEADER, *EARLIER]).run(monkeypatch)

    assert "clear" not in pbp(world).ops
    assert world.tab("Play By Play")[0] == live.PBP_HEADER
    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]


def test_rewrite_that_shrinks_leaves_no_stale_rows(monkeypatch):
    """Five saved rows for 501 become three: nothing of the old five may be
    left below the new end, and no blank rows either."""
    world = poll_world([live.PBP_HEADER, *EARLIER, *STALE_CAPTURE]).run(monkeypatch)

    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]
    assert len(pbp(world).get_all_values()) == 1 + len(EARLIER) + len(TODAYS_ROWS)


def test_stray_cell_in_column_L_does_not_empty_the_tab(monkeypatch):
    """Somebody typed a note in L. gspread pads every row to 12 cells; the
    write must still send 11-cell rows, succeed, and leave the note."""
    noted = [*EARLIER[0], "note"]
    world = poll_world([live.PBP_HEADER, noted, EARLIER[1]])

    world.run(monkeypatch)

    assert [r[:11] for r in world.tab("Play By Play")] == [live.PBP_HEADER, *EARLIER, *TODAYS_ROWS]
    assert world.tab("Play By Play")[1] == noted
    batches = pbp(world).batches
    assert batches, "the write sent nothing"
    widths = [len(r["values"]) for batch in batches for req in batch for body in req.values()
              for r in body.get("rows", [])]
    assert widths and all(w == len(live.PBP_HEADER) for w in widths), widths


def test_blank_rows_between_games_are_left_alone(monkeypatch):
    """Step 1 rewrote the tab and dropped them. Step 2 writes only the games
    that changed: a blank row between two other games is not touched, and a
    new game goes after the last row with data, not into the gap."""
    world = poll_world([live.PBP_HEADER, *EARLIER_TOO, [""] * 11, *EARLIER]).run(monkeypatch)

    assert world.tab("Play By Play") == [live.PBP_HEADER, *EARLIER_TOO, [""] * 11, *EARLIER, *TODAYS_ROWS]
