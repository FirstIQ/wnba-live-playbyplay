"""
LIVE PLAY BY PLAY -- ONE CYCLE, EVERY LEAGUE
----------------------------------------------------------------------------
live-playbyplay.yml's loop calls this instead of calling the watcher
directly, so that one job covers every league in leagues.py:

    python wnba_playbyplay_cycle.py gate   # exit 0 = poll, 78 = skip, else crashed
    python wnba_playbyplay_cycle.py poll   # one poll of each league

The rules it exists to keep:

  - ONE AFTER THE OTHER, never at once. Both leagues poll inside the same
    job and the same `live-pbp` concurrency group, WNBA first, then NBA.
    The two write different sheets but share one service account, and so
    one Google per-minute quota, with each other and with bball-bots.

  - A LEAGUE WITH NO GAME ON IS NOT POLLED. Every poll costs four full-tab
    reads before it looks at a single game. The leagues' seasons barely
    overlap, so without this the idle league would spend that quota every
    five minutes of the other's season. Each league is gated on its own
    slate, with the same gate (and the same fail-open stance) the WNBA
    always had -- so the WNBA polls exactly when it did before.

  - ONE LEAGUE FAILING DOES NOT STOP THE OTHER. Each poll is its own
    process, with FIRSTIQ_LEAGUE set for it: a crash, or a bad setting,
    in one cannot take the other down, and nothing is shared between
    them in memory. A failure is printed as a GitHub error annotation and
    `poll` exits 1, so the workflow can finish the cycle, keep looping,
    and still end the run red.

  - THE GATE PASSES IF EITHER LEAGUE HAS A RELEVANT GAME, and a crash
    while deciding means "poll". "Skip" is its own exit code
    (SKIP_EXIT_CODE), never 1: any other non-zero exit means the gate
    itself crashed, and the workflow ends that run red instead of
    reading it as "skip".

In a dry run (FIRSTIQ_DRY_RUN, see wnba_playbyplay_live.py) `poll` looks
at every league whatever the gate says, so the output always shows both.
"""

import os
import subprocess
import sys

import leagues
import wnba_playbyplay_gate as gate
import wnba_playbyplay_live as live

# `gate` exits 0 for "poll" and this for "skip". It must not be 1: Python
# exits 1 on ANY uncaught error, a broken import at load included, and a
# crash must never read as "skip" (a green run with the watcher off).
# live-playbyplay.yml tests for this number; wnba_playbyplay_gate.py uses
# the same value. Any other non-zero exit means the gate crashed.
SKIP_EXIT_CODE = 78

# Beside this file, wherever the job's working directory is.
WATCHER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wnba_playbyplay_live.py")

# A poll normally takes well under a minute. Each Sheets request now gives
# up after sheets.REQUEST_TIMEOUT_SECONDS and is retried, but this ceiling
# is still what stops anything else that hangs from holding the other
# league (and the whole loop) until the job's time limit, which also skips
# the hand-off.
#
# 20 minutes. One Sheets request can take up to about 6 minutes before it
# gives up (sheets.py: 5 attempts of up to 60s each, plus about 75s of
# backoff), and a poll that writes the tab sends about a dozen retryable
# requests, so a poll in which Sheets keeps failing can exceed any ceiling
# that is not hours long. The ceiling is therefore only a guard against a
# stuck poll, not a bound on a slow one. Stopping a poll is safe: the
# Play By Play write is one batchUpdate, applied whole or not at all, so a
# poll cut off mid-write leaves the tab as it was or fully written.
#
# live-playbyplay.yml's job limit allows for both leagues hitting this in
# the final cycle (265 + 2 x 20 minutes) and still running the hand-off.
POLL_TIMEOUT_SECONDS = 1200


def any_league_relevant():
    relevant = False
    for league in leagues.ALL:
        if gate.should_poll(league):
            print(f"{league.name}: a game is live, starting soon, or recently finished.")
            relevant = True
        else:
            print(f"{league.name}: nothing relevant right now.")
    return relevant


def poll():
    """One poll of each league that has a game on. Returns the exit code:
    0 if every poll that ran succeeded, 1 if any failed."""
    dry_run = live.dry_run_enabled()
    failed = []
    for league in leagues.ALL:
        if not dry_run and not gate.should_poll(league):
            print(f"--- {league.name}: nothing relevant right now -- not polled this cycle.")
            # A league out of season is never polled, so a missing or bad
            # sheet ID would stay hidden until its first game. Say so now
            # and end the run red; the other league is still polled.
            problem = leagues.sheet_problem(league)
            if problem:
                failed.append(league.name)
                print(f"::error::{league.name}: {problem}. Set the {league.key.upper()}_SPREADSHEET_ID "
                      f"secret (README, Required secrets); its next game will not be captured without it.")
            continue
        print(f"--- {league.name} ---", flush=True)
        try:
            code = subprocess.run(
                [sys.executable, WATCHER],
                env={**os.environ, leagues.ENV_VAR: league.key},
                timeout=POLL_TIMEOUT_SECONDS,
            ).returncode
        except subprocess.TimeoutExpired:
            print(f"The {league.name} poll was stopped after {POLL_TIMEOUT_SECONDS}s without finishing. "
                  f"Its 'Play By Play' write is a single batchUpdate, so the tab is as it was or fully "
                  f"written; the next poll picks up anything it missed.")
            code = 1
        except Exception as e:
            print(f"Could not start the {league.name} poll: {type(e).__name__}")
            code = 1
        if code != 0:
            failed.append(league.name)
            print(f"::error::{league.name} poll failed (exit {code}). "
                  f"The other league still runs; the next cycle retries this one.")
    return 1 if failed else 0


def main(argv):
    if argv == ["gate"]:
        try:
            relevant = any_league_relevant()
        except Exception as e:
            print(f"Could not decide ({e}) -- failing open, will poll.")
            relevant = True
        if relevant:
            raise SystemExit(0)
        print("Nothing relevant in any league -- skipping.")
        raise SystemExit(SKIP_EXIT_CODE)
    if argv == ["poll"]:
        raise SystemExit(poll())
    raise SystemExit("usage: python wnba_playbyplay_cycle.py gate|poll")


if __name__ == "__main__":
    # Keep this process's lines in order with each league's own output.
    sys.stdout.reconfigure(line_buffering=True)
    main(sys.argv[1:])
