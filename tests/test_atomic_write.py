"""
Step 1 made the Play By Play write ONE call with no clear(); Step 2 keeps
that and makes the call a batchUpdate of only the games that changed
(tests/test_row_writes.py). What Step 1 pinned still holds and is checked
here against Step 2's write:

- no clear(), one write call;
- no old cell survives under a new row: Sheets skips a cell that is missing
  or null and keeps what it had; only "" clears it. Step 2 inserts fresh
  rows and writes all 11 typed cells of each;
- a write Google REJECTS leaves the old tab; a write it APPLIES and then
  answers with an error leaves the complete new tab, and the next poll
  adds nothing. Both are atomic; only the first is "unchanged".

    pip install pytest && python -m pytest tests/ -q
"""

import pytest

import wnba_playbyplay_live as live
from harness import CommittedThenFailed, FakeWorksheet
from test_rewrite_safety import EARLIER, STALE_CAPTURE, TODAYS_ROWS, pbp, poll_world

H = live.PBP_HEADER


# --- the fake obeys the real cell rules ----------------------------------------


def test_the_fake_keeps_a_cell_the_write_leaves_out_and_clears_one_sent_as_empty():
    ws = FakeWorksheet("t", [["a", "b", "c"], ["d", "e", "f"]])
    ws.update(range_name="A1:C2", values=[["x"], ["y", "", None]], value_input_option="RAW")
    assert ws.values == [["x", "b", "c"], ["y", "", "f"]]


def test_the_fake_reads_back_no_trailing_empty_rows():
    ws = FakeWorksheet("t", [["a"], ["b"]])
    ws.update(range_name="A1:A3", values=[["a"], [""], [""]], value_input_option="RAW")
    assert ws.get_all_values() == [["a"]]


# --- end to end ------------------------------------------------------------------


def test_one_write_call_and_no_clear(monkeypatch):
    world = poll_world([H, *EARLIER, *STALE_CAPTURE]).run(monkeypatch)

    writes = pbp(world).writes
    assert writes == ["batch_update"], writes
    assert "clear" not in writes


def test_a_short_row_keeps_k_empty_and_new_rows_keep_no_old_cell(monkeypatch):
    """The Sheets API hands rows back without their trailing empty cells.
    399's row has no K. Step 2 does not rewrite it at all (it stays exactly
    as it was, K still empty), and 501's new rows are inserted fresh, with
    all 11 cells written: no stale cell under them."""
    no_k = EARLIER[1][:10]
    world = poll_world([H, *STALE_CAPTURE, no_k])
    pbp(world).pad_reads = False

    world.run(monkeypatch)

    tab = world.tab("Play By Play")
    assert tab[1:4] == TODAYS_ROWS
    assert all(len(r) == 11 for r in tab[1:4])
    assert tab[4] == no_k, f"the short row changed: {tab[4]!r}"


def test_the_write_is_never_sent_twice(monkeypatch):
    """Step 1's PUT was replayed by sheets.py after a 503. Step 2's
    batchUpdate is a POST: sent once, whatever the answer. (Replaying a swap
    would delete rows by row numbers its first send already moved.)"""
    world = poll_world([H, *EARLIER, *STALE_CAPTURE])
    pbp(world).replay_after_commit = lambda: None   # only update() honours this: none is sent
    world.run(monkeypatch)

    assert pbp(world).writes == ["batch_update"]
    assert len(pbp(world).batches) == 1


def test_a_write_rejected_before_it_commits_leaves_the_old_tab(monkeypatch):
    before = [H, *EARLIER, *STALE_CAPTURE]
    world = poll_world(before)
    pbp(world).fail_on = "batch_update"

    with pytest.raises(RuntimeError):
        world.run(monkeypatch)

    assert world.tab("Play By Play") == before


def test_a_write_that_commits_then_errors_leaves_the_new_tab_and_the_next_poll_adds_nothing(monkeypatch):
    world = poll_world([H, *EARLIER, *STALE_CAPTURE])
    pbp(world).commit_then_fail_on = "batch_update"

    with pytest.raises(CommittedThenFailed):
        world.run(monkeypatch)

    expected = [H, *EARLIER, *TODAYS_ROWS]
    assert world.tab("Play By Play") == expected

    pbp(world).commit_then_fail_on = None
    pbp(world).ops.clear()
    world.run(monkeypatch)

    assert world.tab("Play By Play") == expected   # no duplicate rows
    assert pbp(world).writes == []                 # the re-fetch reads the same: nothing to write
