"""
Step 1: the Play By Play rewrite is ONE values.update (RAW) of A1:K{n},
with no clear(), and every row it sends is exactly 11 cells.

WHY 11 cells: Sheets skips a cell that is missing or null and keeps what it
had; only "" clears it. A short row, or a blank row sent as [], leaves the
old value under it in place -- e.g. another game's K "Y" next to a row that
should have none. n is the larger of the rows the tab had and the rows
written, so blank rows cover the old tail.

WHY the two failure tests: a write Google REJECTS leaves the old tab; a
write it APPLIES and then answers with an error leaves the complete new
tab. Both are atomic; only the first is "unchanged".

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


# --- the body ------------------------------------------------------------------


def test_every_row_sent_is_exactly_11_cells():
    short = EARLIER[0][:9]  # no J, no K
    all_rows, kept, range_name, body = live.pbp_rewrite([short, [*EARLIER[1], "note"]], {"501": TODAYS_ROWS})
    assert range_name == f"A1:K{len(body)}"
    assert all(len(row) == 11 for row in body), [len(r) for r in body]
    assert body[1] == short + ["", ""]
    assert all(cell is not None for row in body for cell in row)


def test_n_is_the_larger_of_the_old_rows_and_the_new_rows():
    current = [*EARLIER, *STALE_CAPTURE]                  # 7 data rows
    _, _, range_name, body = live.pbp_rewrite(current, {"501": TODAYS_ROWS})
    assert range_name == "A1:K8"                         # header + 7: covers the old tail
    assert body[-2:] == [[""] * 11, [""] * 11]

    _, _, range_name, _ = live.pbp_rewrite(EARLIER, {"501": TODAYS_ROWS})
    assert range_name == "A1:K6"                         # header + 5 new: grows


def test_a_rewrite_down_to_the_header_alone():
    """The only game in the tab comes back with no rows: the tab is left
    with its header and nothing under it."""
    ws = FakeWorksheet("Play By Play", [H, *STALE_CAPTURE])
    _, _, range_name, body = live.pbp_rewrite(STALE_CAPTURE, {"501": []})
    assert range_name == "A1:K6"
    ws.update(range_name=range_name, values=body, value_input_option="RAW")
    assert ws.get_all_values() == [H]


# --- end to end ------------------------------------------------------------------


def test_one_write_call_and_no_clear(monkeypatch):
    world = poll_world([H, *EARLIER, *STALE_CAPTURE]).run(monkeypatch)

    writes = pbp(world).writes
    assert writes == ["update:A1:K8"], writes
    assert "clear" not in writes


def test_a_kept_short_row_ends_with_k_empty(monkeypatch):
    """The Sheets API hands rows back without their trailing empty cells.
    399's row has no K; it moves up onto a row whose K was "Y". Sent short,
    that "Y" would stay next to it."""
    no_k = EARLIER[1][:10]
    world = poll_world([H, *STALE_CAPTURE, no_k])
    pbp(world).pad_reads = False

    world.run(monkeypatch)

    tab = world.tab("Play By Play")
    assert tab[1][:10] == no_k
    assert tab[1][10] == "", f"an old K value survived: {tab[1]!r}"
    assert tab[2:] == TODAYS_ROWS


def test_the_same_body_written_twice_gives_the_same_tab(monkeypatch):
    """sheets.py replays a PUT after a 503. With nobody else writing (the
    window), the replay changes nothing."""
    once = poll_world([H, *EARLIER, *STALE_CAPTURE]).run(monkeypatch)
    twice = poll_world([H, *EARLIER, *STALE_CAPTURE])
    pbp(twice).replay_after_commit = lambda: None
    twice.run(monkeypatch)

    assert pbp(twice).writes == ["update:A1:K8", "update:A1:K8"]
    assert twice.tab("Play By Play") == once.tab("Play By Play")


def test_a_write_rejected_before_it_commits_leaves_the_old_tab(monkeypatch):
    before = [H, *EARLIER, *STALE_CAPTURE]
    world = poll_world(before)
    pbp(world).fail_on = "update"

    with pytest.raises(RuntimeError):
        world.run(monkeypatch)

    assert world.tab("Play By Play") == before


def test_a_write_that_commits_then_errors_leaves_the_new_tab_and_the_next_poll_adds_nothing(monkeypatch):
    world = poll_world([H, *EARLIER, *STALE_CAPTURE])
    pbp(world).commit_then_fail_on = "update"

    with pytest.raises(CommittedThenFailed):
        world.run(monkeypatch)

    expected = [H, *EARLIER, *TODAYS_ROWS]
    assert world.tab("Play By Play") == expected

    pbp(world).commit_then_fail_on = None
    pbp(world).ops.clear()
    world.run(monkeypatch)

    assert world.tab("Play By Play") == expected   # no duplicate rows
    assert pbp(world).writes == []                 # the re-fetch reads the same: nothing to write
