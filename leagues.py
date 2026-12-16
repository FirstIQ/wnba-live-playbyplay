"""
LIVE PLAY BY PLAY -- league settings.

One watcher, two leagues. Everything that differs between the WNBA and the
NBA lives here: which sheet, which ESPN feed, which teams are real, how
ESPN abbreviates them, and where the post-tip window sits.

Which league a process works on is decided once, by the FIRSTIQ_LEAGUE
environment variable -- the same name and the same rules as the main
pipeline (bball-bots' firstiq/leagues/__init__.py):

    FIRSTIQ_LEAGUE=nba python wnba_playbyplay_live.py

  - Unset or empty means "wnba", which is what every run did before this
    file existed.
  - Anything unrecognised STOPS the run. It never falls back: a typo that
    quietly writes one league's plays into the other league's sheet is the
    worst failure this repo can have, and both sheets are production tabs
    the app reads.

The values are copied from bball-bots (firstiq/leagues/wnba.py, nba.py)
rather than imported. This repo is public, that one is private, and the
watcher stays self-contained on purpose -- see wnba_playbyplay_live.py's
module docstring. If a team is added or renamed there, change it here too.
"""

import os
import re
from dataclasses import dataclass, field
from datetime import time
from types import MappingProxyType
from typing import Mapping

from write_window import Window

ENV_VAR = "FIRSTIQ_LEAGUE"
DEFAULT_LEAGUE = "wnba"


@dataclass(frozen=True)
class League:
    key: str    # what FIRSTIQ_LEAGUE says
    name: str   # what the logs say
    # Kept out of repr(): this repo's Actions logs are public, and a league
    # that ends up in an error message must not bring its sheet ID along.
    spreadsheet_id: str = field(repr=False)
    # ESPN spells the league in two places: the site API path
    # (basketball/<x>) and the core API's leagues/<x>. They happen to
    # match for both leagues, but they are different hosts, so they are
    # kept apart.
    sport_path: str
    league_slug: str
    # Keeps All-Star and exhibition games out. Matched against ESPN's
    # displayName by set containment, so a near-miss silently drops every
    # game that team plays.
    real_teams: frozenset
    team_abbr: Mapping[str, str]
    # (low, high) seconds left in Q1 inside which the post-tip intraday
    # dispatch fires: three to nine minutes of elapsed game time, wide
    # enough for a 5-minute poll to land inside it. It is read off the
    # scoreboard clock, which counts DOWN from the quarter length -- so
    # the numbers depend on how long a quarter is.
    post_tip_window: tuple
    # When each writer may change this league's 'Play By Play' tab (UTC).
    # See write_window.py. The watcher checks its own window before every
    # write to the tab. The morning job's window is bball-bots' number,
    # duplicated here only so tests/test_write_window.py can prove the two
    # never overlap: change it when bball-bots changes it.
    pbp_write_window: Window
    morning_job_pbp_window: Window

    def scoreboard_url(self, yyyymmdd):
        return f"https://site.api.espn.com/apis/site/v2/sports/{self.sport_path}/scoreboard?dates={yyyymmdd}"

    def summary_url(self, event_id):
        return f"https://site.api.espn.com/apis/site/v2/sports/{self.sport_path}/summary?event={event_id}"

    def athlete_url(self, athlete_id):
        return (f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/{self.league_slug}"
                f"/athletes/{athlete_id}?lang=en&region=us")


# Plan "Play By Play row writes", Step 0 (owner decision, November 30,
# 2026). The watcher owns 15:00 to 10:00 UTC: in the 402 games archived
# from August 24 to November 30, 2026 the earliest tip was 16:30 UTC and the
# latest 04:00 UTC, and the gate keeps a game for 360 minutes after its tip,
# which ends at 10:00. The morning job owns 10:30 to 14:45. Nobody writes
# from 10:00 to 10:30 or from 14:45 to 15:00. Not verified: WNBA tips from
# May to mid-August; an 11am Eastern tip is 15:00 UTC, the window's first
# minute. A started game seen outside the window is logged as an error --
# the signal to move these edges (in both repositories).
WATCHER_PBP_WINDOW = Window(start=time(15, 0), end=time(10, 0))
MORNING_JOB_PBP_WINDOW = Window(start=time(10, 30), end=time(14, 45))


def _league(team_abbr, **settings):
    return League(real_teams=frozenset(team_abbr), team_abbr=MappingProxyType(dict(team_abbr)), **settings)


WNBA = _league(
    key="wnba",
    name="WNBA",
    # From the environment (the WNBA_SPREADSHEET_ID secret in
    # live-playbyplay.yml), never written here: this repo is public and the
    # sheet holds the paid picks (deep audit 2, H8). With no ID a WNBA poll
    # stops before it fetches or opens anything (sheet_problem()), and a
    # cycle that polls only the NBA still ends red (wnba_playbyplay_cycle.py).
    # Taken exactly as given, never trimmed, like the NBA's below.
    spreadsheet_id=os.environ.get("WNBA_SPREADSHEET_ID", ""),
    sport_path="basketball/wnba",
    league_slug="wnba",
    # 10-minute quarters: 60-420 seconds left is 3-9 minutes in.
    post_tip_window=(60, 420),
    pbp_write_window=WATCHER_PBP_WINDOW,
    morning_job_pbp_window=MORNING_JOB_PBP_WINDOW,
    team_abbr={
        "Las Vegas Aces": "LVA", "New York Liberty": "NYL", "Connecticut Sun": "CON",
        "Indiana Fever": "IN", "Chicago Sky": "CHI", "Atlanta Dream": "ATL",
        "Washington Mystics": "WAS", "Minnesota Lynx": "MIN", "Phoenix Mercury": "PHX",
        "Los Angeles Sparks": "LA", "Seattle Storm": "SEA", "Dallas Wings": "DAL",
        "Golden State Valkyries": "GSV", "Toronto Tempo": "TOR", "Portland Fire": "POR",
    },
)

NBA = _league(
    key="nba",
    name="NBA",
    # Not written here, like the WNBA's: this repo is public. It comes from
    # the environment (the NBA_SPREADSHEET_ID secret in
    # live-playbyplay.yml); without it, an NBA run stops before it fetches
    # or opens anything -- see sheet_problem().
    # Taken exactly as given, never trimmed: GitHub masks a secret in the
    # logs by its exact value, so a tidied copy would print unmasked.
    spreadsheet_id=os.environ.get("NBA_SPREADSHEET_ID", ""),
    sport_path="basketball/nba",
    league_slug="nba",
    # 12-minute quarters: 180-540 seconds left is 3-9 minutes in. The
    # WNBA's numbers here would fire 5-11 minutes in, after most openings
    # are already decided.
    post_tip_window=(180, 540),
    pbp_write_window=WATCHER_PBP_WINDOW,
    morning_job_pbp_window=MORNING_JOB_PBP_WINDOW,
    # ESPN's own displayNames ("LA Clippers", not "Los Angeles Clippers")
    # and ESPN's own codes, several of which are not the ones you would
    # guess (GS, NO, NY, SA, UTAH, WSH). bball-bots builds its Game Key
    # from the same table, so a "nicer" code here would break its dedup
    # against rows this watcher wrote.
    team_abbr={
        "Atlanta Hawks": "ATL", "Boston Celtics": "BOS", "Brooklyn Nets": "BKN",
        "Charlotte Hornets": "CHA", "Chicago Bulls": "CHI", "Cleveland Cavaliers": "CLE",
        "Dallas Mavericks": "DAL", "Denver Nuggets": "DEN", "Detroit Pistons": "DET",
        "Golden State Warriors": "GS", "Houston Rockets": "HOU", "Indiana Pacers": "IND",
        "LA Clippers": "LAC", "Los Angeles Lakers": "LAL", "Memphis Grizzlies": "MEM",
        "Miami Heat": "MIA", "Milwaukee Bucks": "MIL", "Minnesota Timberwolves": "MIN",
        "New Orleans Pelicans": "NO", "New York Knicks": "NY",
        "Oklahoma City Thunder": "OKC", "Orlando Magic": "ORL",
        "Philadelphia 76ers": "PHI", "Phoenix Suns": "PHX",
        "Portland Trail Blazers": "POR", "Sacramento Kings": "SAC",
        "San Antonio Spurs": "SA", "Toronto Raptors": "TOR", "Utah Jazz": "UTAH",
        "Washington Wizards": "WSH",
    },
)

# The order one poll cycle works through them in.
ALL = (WNBA, NBA)
_BY_KEY = {league.key: league for league in ALL}

# What a Google Sheets ID looks like. A pasted browser URL, or an ID with a
# stray space or newline, is not one.
_SHEET_ID = re.compile(r"[A-Za-z0-9_-]{25,}")


def sheet_problem(league):
    """Why this league's sheet must not be opened, or None if it may be.

    Checked by the watcher before it fetches or opens anything. It never
    echoes the ID. The third check is the one that matters most: FIRSTIQ_LEAGUE
    refuses a typo, but a sheet ID that arrives from the environment could
    still be ANOTHER league's sheet, and then one league's plays are written
    into the other's tabs with nothing to notice.

    That check runs one way only: a league is refused when a league EARLIER
    in ALL already has the same sheet. So a wrong NBA ID stops the NBA and
    never the WNBA, which comes first."""
    if not league.spreadsheet_id:
        return "no sheet ID is configured"
    if not _SHEET_ID.fullmatch(league.spreadsheet_id):
        return ("its sheet ID is not a sheet ID -- it must be the ID alone, not the sheet's URL, "
                "with no spaces or line breaks")
    for earlier in ALL:
        if earlier.key == league.key:
            break
        if earlier.spreadsheet_id == league.spreadsheet_id:
            return "its sheet ID is another league's sheet"
    return None


def resolve(name=None):
    """The league this process works on. `name` overrides the env var."""
    requested = (name if name is not None else os.environ.get(ENV_VAR, "")).strip().lower()
    if not requested:
        requested = DEFAULT_LEAGUE
    if requested not in _BY_KEY:
        raise ValueError(
            f"Unknown {ENV_VAR}={requested!r}. Valid leagues: {sorted(_BY_KEY)}. "
            f"Refusing to fall back to {DEFAULT_LEAGUE!r} -- a typo here would write "
            f"one league's plays into the other league's spreadsheet."
        )
    return _BY_KEY[requested]
