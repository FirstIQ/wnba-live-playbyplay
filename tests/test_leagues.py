"""
League settings: which sheet, which ESPN feed, which teams.

WHY: one watcher now writes two production sheets. The setting that picks
between them is one environment variable, and the failure to fear is a
typo that quietly writes one league's plays into the other league's
sheet. So an unknown value has to stop the run, and the WNBA's values
have to be exactly what the script had hardcoded before.

    pip install pytest && python -m pytest tests/ -q
"""

import dataclasses
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import leagues
from conftest import WNBA_TEST_SHEET


class TestResolve:
    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_unset_or_empty_is_the_wnba(self, monkeypatch, value):
        """What every run did before the setting existed."""
        monkeypatch.delenv(leagues.ENV_VAR, raising=False)
        if value is not None:
            monkeypatch.setenv(leagues.ENV_VAR, value)
        assert leagues.resolve() is leagues.WNBA

    @pytest.mark.parametrize("value", ["nba", " NBA "])
    def test_the_env_var_picks_the_nba(self, monkeypatch, value):
        monkeypatch.setenv(leagues.ENV_VAR, value)
        assert leagues.resolve() is leagues.NBA

    @pytest.mark.parametrize("value", ["nbaa", "wnba,nba", "all", "nfl"])
    def test_a_typo_stops_the_run_instead_of_falling_back(self, monkeypatch, value):
        monkeypatch.setenv(leagues.ENV_VAR, value)
        with pytest.raises(ValueError, match="Unknown FIRSTIQ_LEAGUE"):
            leagues.resolve()

    def test_an_explicit_name_beats_the_env_var(self, monkeypatch):
        monkeypatch.setenv(leagues.ENV_VAR, "nba")
        assert leagues.resolve("wnba") is leagues.WNBA

    def test_the_cycle_runs_the_wnba_first_then_the_nba(self):
        assert [league.key for league in leagues.ALL] == ["wnba", "nba"]


class TestWnbaIsUnchanged:
    """Literal copies of what wnba_playbyplay_live.py hardcoded."""

    def test_sheet_and_feeds(self):
        wnba = leagues.WNBA
        assert wnba.spreadsheet_id == WNBA_TEST_SHEET  # from WNBA_SPREADSHEET_ID (conftest.py)
        assert wnba.scoreboard_url("20260917") == \
            "https://site.api.espn.com/apis/site/v2/sports/basketball/wnba/scoreboard?dates=20260917"
        assert wnba.summary_url("401") == \
            "https://site.api.espn.com/apis/site/v2/sports/basketball/wnba/summary?event=401"
        assert wnba.athlete_url("a2") == \
            "https://sports.core.api.espn.com/v2/sports/basketball/leagues/wnba/athletes/a2?lang=en&region=us"

    def test_teams(self):
        assert dict(leagues.WNBA.team_abbr) == {
            "Las Vegas Aces": "LVA", "New York Liberty": "NYL", "Connecticut Sun": "CON",
            "Indiana Fever": "IN", "Chicago Sky": "CHI", "Atlanta Dream": "ATL",
            "Washington Mystics": "WAS", "Minnesota Lynx": "MIN", "Phoenix Mercury": "PHX",
            "Los Angeles Sparks": "LA", "Seattle Storm": "SEA", "Dallas Wings": "DAL",
            "Golden State Valkyries": "GSV", "Toronto Tempo": "TOR", "Portland Fire": "POR",
        }
        assert leagues.WNBA.real_teams == set(leagues.WNBA.team_abbr)

    def test_post_tip_window(self):
        assert leagues.WNBA.post_tip_window == (60, 420)


class TestNba:
    def test_feeds(self):
        nba = leagues.NBA
        assert nba.scoreboard_url("20261116") == \
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261116"
        assert nba.summary_url("501") == \
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=501"
        assert nba.athlete_url("3975") == \
            "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/athletes/3975?lang=en&region=us"

    def test_all_thirty_teams_under_espns_own_names_and_codes(self):
        nba = leagues.NBA
        assert len(nba.real_teams) == 30
        assert "LA Clippers" in nba.real_teams and "Los Angeles Clippers" not in nba.real_teams
        # ESPN's codes, not the ones you would guess. bball-bots builds its
        # Game Key from the same table, so a "nicer" code breaks its dedup.
        assert {nba.team_abbr[t] for t in (
            "Golden State Warriors", "New Orleans Pelicans", "New York Knicks",
            "San Antonio Spurs", "Utah Jazz", "Washington Wizards")} == {"GS", "NO", "NY", "SA", "UTAH", "WSH"}

    def test_the_nba_sheet_id_is_not_in_the_repo(self):
        """It comes from NBA_SPREADSHEET_ID; the tests run without it
        (conftest.py), and test_nba.py covers what a bad one does."""
        assert leagues.NBA.spreadsheet_id == ""
        assert leagues.sheet_problem(leagues.NBA) == "no sheet ID is configured"


@pytest.mark.parametrize("league", leagues.ALL, ids=lambda league: league.key)
class TestEveryLeague:
    def test_every_real_team_has_a_code(self, league):
        assert set(league.team_abbr) == set(league.real_teams)

    def test_the_post_tip_window_is_three_to_nine_minutes_into_the_first_quarter(self, league):
        quarter = {"wnba": 600, "nba": 720}[league.key]
        assert league.post_tip_window == (quarter - 540, quarter - 180)

    def test_settings_cannot_be_changed_mid_run(self, league):
        with pytest.raises(dataclasses.FrozenInstanceError):
            league.spreadsheet_id = "another-sheet"
        with pytest.raises(TypeError):
            league.team_abbr["Some Team"] = "XXX"
        with pytest.raises(AttributeError):
            league.real_teams.add("Some Team")


def test_no_team_plays_in_both_leagues():
    """The team filter is the last guard against one league's game landing
    in the other league's sheet."""
    assert not (leagues.WNBA.real_teams & leagues.NBA.real_teams)


class TestNoSheetIdIsWrittenHere:
    """This repo is public, and the tracker sheets hold the paid picks. Both
    IDs come from the environment (deep audit 2, H8)."""

    def test_no_league_has_a_sheet_id_literal(self):
        source = (Path(leagues.__file__)).read_text()
        assert not re.search(r'spreadsheet_id\s*=\s*["\'][A-Za-z0-9_-]{25,}["\']', source)

    def test_the_wnba_reads_its_id_from_the_environment(self):
        assert _wnba_id({"WNBA_SPREADSHEET_ID": "wnba-env-sheet-0123456789abcdefABCDEF"}) == \
            "wnba-env-sheet-0123456789abcdefABCDEF"

    def test_without_it_the_wnba_has_no_id_and_is_refused(self):
        assert _wnba_id({}) == ""
        empty = dataclasses.replace(leagues.WNBA, spreadsheet_id="")
        assert leagues.sheet_problem(empty) == "no sheet ID is configured"


def _wnba_id(extra_env):
    """leagues.WNBA's ID in a fresh process, so the module is read again
    with this environment and the one under test is left alone."""
    env = {k: v for k, v in os.environ.items() if k != "WNBA_SPREADSHEET_ID"}
    env.update(extra_env)
    out = subprocess.run([sys.executable, "-c", "import leagues; print(leagues.WNBA.spreadsheet_id)"],
                         cwd=Path(leagues.__file__).parent, env=env, capture_output=True, text=True, check=True)
    return out.stdout.rstrip("\n")
