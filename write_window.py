"""
LIVE PLAY BY PLAY -- who may change the 'Play By Play' tab, by the clock.

Two writers change each league's 'Play By Play' tab: this watcher, and
bball-bots' morning job (SCRIPTS/wnba_playbyplay_tab.py). They are in
different repositories, so no GitHub concurrency group can keep them apart,
and Sheets has no conditional write. The watcher swaps a game's rows by
row NUMBER (pbp_rows.py), from a read taken moments before: if the other
writer moved rows in between, the swap deletes another game's rows. (Step
1's full-tab PUT had a second hazard, a retry replayed over the other
writer's new row; Step 2 sends no PUT to the tab.)

So the tab is owned by time of day (UTC), and each writer checks the clock
in code immediately before it writes:

    10:30 to 14:45   the morning job only (bball-bots)
    15:00 to 10:00   this watcher only (overnight, into the next day)
    10:00 to 10:30   nobody: margin for a write and its retries
    14:45 to 15:00   nobody: the same margin

A write is started only if it AND every retry sheets.py could make of it
would finish before the window closes, so a write never runs into the
margin. Outside its window the watcher changes nothing in the tab and says
so; the next poll inside the window picks the work up. Reads and dry runs
are never blocked.

The windows are set per league in leagues.py. The morning job's numbers
are duplicated there on purpose: this repo is public and cannot import
bball-bots. tests/test_write_window.py fails if the two ever overlap. If
either side's numbers change, change both repositories.
"""

from dataclasses import dataclass
from datetime import time, timezone

_DAY_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class Window:
    """A daily stretch of UTC time. `start` is the first moment inside it;
    `end` is the first moment outside it, so a write must have finished by
    then. A window whose end is earlier than its start runs past midnight."""

    start: time
    end: time

    def __str__(self):
        return f"{self.start:%H:%M} to {self.end:%H:%M} UTC"

    def seconds_left(self, now):
        """Seconds from `now` until the window closes, or None if `now` is
        outside it. `now` must carry a time zone."""
        if now.tzinfo is None:
            raise ValueError("the write window needs an aware datetime, not a naive one")
        now = now.astimezone(timezone.utc)
        t = now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6
        s = self.start.hour * 3600 + self.start.minute * 60
        e = self.end.hour * 3600 + self.end.minute * 60
        if s < e:
            inside = s <= t < e
        else:
            inside = t >= s or t < e
        if not inside:
            return None
        return (e - t) % _DAY_SECONDS

    def contains(self, now):
        return self.seconds_left(now) is not None


def may_write(window, now, budget_seconds):
    """(True, "") if a write that can take up to `budget_seconds`, its
    retries included, may start at `now`; else (False, why)."""
    left = window.seconds_left(now)
    if left is None:
        return False, (f"it is {now.astimezone(timezone.utc):%H:%M:%S} UTC, outside this watcher's "
                       f"window for the tab ({window})")
    if left < budget_seconds:
        return False, (f"it is {now.astimezone(timezone.utc):%H:%M:%S} UTC and this watcher's window "
                       f"({window}) closes in {left:.0f}s, before a write and its retries could "
                       f"finish (up to {budget_seconds:.0f}s)")
    return True, ""
