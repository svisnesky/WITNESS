"""Career totals: every match is logged to match_stats.csv AND squad_stats.csv,
and the page used to add the two together, doubling everything."""

import re

import exfil_stats
import webserver

ME = {"name": "MRTEST#1", "is_you": True, "runner_elims": 2, "runners_downed": 3,
      "runner_damage": 500, "inventory_value": 9000}
PAL = {"name": "PAL#2", "is_you": False, "runner_elims": 1, "inventory_value": 100}


def _tiles(base):
    html = webserver._stats_page(str(base), {"gamertag": "MRTEST"})
    return dict((lbl, int(n.replace(",", ""))) for n, lbl in re.findall(
        r'<div class="tn">([\d,]+)</div><div class="tl">([^<]+)</div>', html))


def test_a_match_in_both_files_counts_once(tmp_path):
    exfil_stats.log_match_stats(str(tmp_path), "s1", ME, 3)
    exfil_stats.log_squad_stats(str(tmp_path), "s1", [ME, PAL])
    t = _tiles(tmp_path)
    assert (t["Matches"], t["Runner elims"], t["Downs"]) == (1, 2, 3)
    assert t["Loot extracted"] == 9000


def test_a_match_only_in_match_stats_still_counts(tmp_path):
    exfil_stats.log_match_stats(str(tmp_path), "old", ME, 3)
    exfil_stats.log_match_stats(str(tmp_path), "s1", ME, 3)
    exfil_stats.log_squad_stats(str(tmp_path), "s1", [ME, PAL])
    assert _tiles(tmp_path)["Matches"] == 2


def _row(t, **kw):
    return {"date": "2026-10-01", "time": t, "session": "s", **kw}


def test_two_matches_in_one_session_pair_one_to_one():
    squad = [_row("20:00:01", runner_elims="1"), _row("20:20:01", runner_elims="2")]
    match = [_row("20:00:00", runner_elims="1"), _row("20:20:00", runner_elims="2"),
             _row("20:40:00", runner_elims="4")]
    rows = webserver._your_matches(squad, match)
    assert sorted(r["runner_elims"] for r in rows) == ["1", "2", "4"]


def test_a_blank_squad_value_is_filled_from_the_match_row():
    rows = webserver._your_matches([_row("20:00:01", runner_damage="")],
                                   [_row("20:00:00", runner_damage="700")])
    assert [r["runner_damage"] for r in rows] == ["700"]


def test_unreadable_times_are_kept_not_merged():
    rows = webserver._your_matches([_row("bad")], [_row("bad"), {"session": "s"}])
    assert len(rows) == 3
