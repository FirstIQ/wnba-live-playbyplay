"""
LIVE PLAY BY PLAY -- write only the games that changed, in one batchUpdate.

What one poll sends to the 'Play By Play' tab (plan
`.agents/plans/play-by-play-row-writes.md` in FirstIQ.app, Step 2), built
from the tab as re-read immediately before the write:

- a game already in the tab: its rows are deleted and the new rows are
  inserted at the same place. Swaps are ordered bottom-up, so one swap
  never moves the rows of a swap still to come in the same batch;
- a new game: appendCells with fields "userEnteredValue". Sheets puts it
  after the last row that has data in ANY column (not after the grid,
  and not after column A's last value);
- a game whose rows are not one block: not written. Deleting a range would
  take other games' rows with it, so it waits for a manual repair.

All of it is ONE spreadsheets.batchUpdate: Sheets applies it whole or not
at all. It is a POST, which sheets.py never retries.

find_event_rows, build_requests and _cell are ported from bball-bots'
SCRIPTS/wnba_playbyplay_tab.py, the morning job's swap (it has done this
since the 401857190 repair). Ported, not imported: this repo is public and
cannot import the private one. If either side changes, change both.
"""

import json

PBP_WIDTH = 11  # Event ID .. Scoring Play (Y/N): columns A:K


class RowBlockError(Exception):
    """An event's rows cannot be swapped as one block."""


class SplitBlock(RowBlockError):
    """The event's rows are not one contiguous block."""


def find_event_rows(values, event_id):
    """(first_row, last_row), 1-based sheet rows, of the event's block.
    `values` is the whole tab as read, header first. Raises if the event is
    absent or its rows are not one contiguous block -- a delete by range
    would then take other events' rows.

    Ported from bball-bots (find_event_rows)."""
    rows = [i + 1 for i, row in enumerate(values) if i > 0 and row and row[0] == event_id]
    if not rows:
        raise RowBlockError(f"event {event_id} has no rows")
    first, last = rows[0], rows[-1]
    if last - first + 1 != len(rows):
        raise SplitBlock(f"event {event_id} rows are not contiguous ({len(rows)} rows "
                         f"spread over {first}-{last}); refusing to delete by range")
    return first, last


def _cell(value):
    """One typed cell, the same as values.update RAW gives today's new rows:
    numbers stay numbers, strings stay strings (an Event ID is a string). A
    stringValue is never read as a formula, whatever it starts with.

    Ported from bball-bots (_cell)."""
    if isinstance(value, bool):
        return {"userEnteredValue": {"stringValue": str(value)}}
    if isinstance(value, (int, float)):
        return {"userEnteredValue": {"numberValue": value}}
    return {"userEnteredValue": {"stringValue": "" if value is None else str(value)}}


def _typed_rows(rows):
    return [{"values": [_cell(v) for v in row]} for row in rows]


def build_requests(sheet_id, first_row, last_row, new_rows):
    """Delete rows first_row..last_row (1-based, inclusive), insert
    len(new_rows) rows at the same place, and write them.

    Ported from bball-bots (build_requests). The watcher never sends an
    empty capture; if it did, the block is only deleted (Sheets refuses an
    insert of zero rows)."""
    start = first_row - 1  # 0-based
    requests = [
        {"deleteDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS",
                                       "startIndex": start, "endIndex": last_row}}},
    ]
    if new_rows:
        requests += [
            {"insertDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS",
                                           "startIndex": start, "endIndex": start + len(new_rows)},
                                 "inheritFromBefore": False}},
            {"updateCells": {"start": {"sheetId": sheet_id, "rowIndex": start, "columnIndex": 0},
                             "rows": _typed_rows(new_rows),
                             "fields": "userEnteredValue"}},
        ]
    return requests


def append_request(sheet_id, rows):
    return {"appendCells": {"sheetId": sheet_id, "rows": _typed_rows(rows), "fields": "userEnteredValue"}}


def plan_write(values, updates, sheet_id, header):
    """The one batchUpdate for this poll.

    values:  the tab as re-read just before the write, header first.
    updates: {event_id: new rows}, in the order the poll found them.

    Returns (requests, swapped, appended, split):
      swapped:  {event_id: (first_row, last_row)} of the blocks replaced;
      appended: [event_id, ...] of new games;
      split:    {event_id: why} of games NOT written (rows not one block).
    """
    swapped, appended, split = {}, [], {}
    for event_id in updates:
        try:
            swapped[event_id] = find_event_rows(values, event_id)
        except SplitBlock as e:
            split[event_id] = str(e)
        except RowBlockError:
            appended.append(event_id)

    requests = []
    if not values:
        # A tab with not even a header: the header goes first, by the same
        # append, so row 1 is never a game's row.
        requests.append(append_request(sheet_id, [header]))
    # Bottom-up: the lowest block first, so its delete and insert never move
    # a block above it that this batch swaps next.
    for event_id, (first, last) in sorted(swapped.items(), key=lambda item: item[1][0], reverse=True):
        requests += build_requests(sheet_id, first, last, updates[event_id])
    for event_id in appended:
        requests.append(append_request(sheet_id, updates[event_id]))
    return requests, swapped, appended, split


def _text(row, width=PBP_WIDTH):
    """A row as the sheet reads it back: its A:K cells as text."""
    cells = ["" if c is None else str(c) for c in list(row)[:width]]
    return cells + [""] * (width - len(cells))


def _blank(row):
    return all(c == "" for c in _text(row))


def rows_by_game(values):
    """{event_id: [row text, ...]} of every non-blank data row, in order.
    Rows with an empty Event ID are kept under ""."""
    games = {}
    for row in values[1:]:
        if not _blank(row):
            games.setdefault(_text(row)[0], []).append(_text(row))
    return games


def check_written(before, after, written):
    """The read-back check, by content. Returns a list of problems; empty
    means the write did exactly what it was sent to do.

    before:  the tab as re-read just before the write;
    after:   the tab as read back after it;
    written: {event_id: rows sent} for the games this write swapped or appended.

    Each written game must be ONE block holding exactly the rows sent, and
    every other game's rows must read the same as before."""
    problems = []
    for event_id, rows in written.items():
        try:
            first, last = find_event_rows(after, event_id)
        except RowBlockError as e:
            problems.append(f"written game {e}")
            continue
        got = [_text(r) for r in after[first - 1:last]]
        if got != [_text(r) for r in rows]:
            problems.append(f"written game {event_id}: rows {first}-{last} read back {len(got)} row(s) "
                            f"that are not the {len(rows)} sent")
    old, new = rows_by_game(before), rows_by_game(after)
    for event_id in sorted(set(old) | set(new)):
        if event_id in written:
            continue
        if old.get(event_id, []) != new.get(event_id, []):
            problems.append(f"game {event_id or '(no Event ID)'}: had {len(old.get(event_id, []))} row(s), "
                            f"reads back {len(new.get(event_id, []))}, or their content changed")
    return problems


def data_row_count(values):
    return sum(1 for row in values[1:] if not _blank(row))


def tab_report(values, tab_name):
    """Dry run: whether every game in the tab is one block, and which rows
    hold data right of column K (appendCells writes below the last row with
    data in ANY column, so such a row moves where new games land).
    Returns lines to print."""
    blocks = {}
    for i, row in enumerate(values[1:], start=2):
        if row and row[0] != "":
            blocks.setdefault(row[0], []).append(i)
    split = [(eid, rows) for eid, rows in blocks.items() if rows[-1] - rows[0] + 1 != len(rows)]
    lines = [f"'{tab_name}' holds {data_row_count(values)} data row(s) for {len(blocks)} game(s); "
             f"every game is one block: "
             + ("yes" if not split else
                f"NO -- {len(split)} game(s) split: "
                + ", ".join(f"{eid} (rows {rows[0]}-{rows[-1]}, {len(rows)} row(s))" for eid, rows in split))]
    outside = [i for i, row in enumerate(values, start=1)
               if any(c not in ("", None) for c in list(row)[PBP_WIDTH:])]
    shown = ", ".join(str(i) for i in outside[:20]) + (", ..." if len(outside) > 20 else "")
    lines.append("data outside columns A:K: " + (f"{len(outside)} row(s): {shown}" if outside else "none"))
    return lines


def describe(requests):
    """Each request as one line of JSON, for the dry run."""
    return [json.dumps(r, ensure_ascii=False) for r in requests]
