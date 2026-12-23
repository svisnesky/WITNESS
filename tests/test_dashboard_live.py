"""What the dashboard shows: the breakdown bars, the match timeline, the settings
panel, and the hover labels and "?" panel on every page."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
import webserver  # noqa: E402

PAGES = {"live": webserver.PAGE, "clips": webserver.CLIPS_PAGE,
         "stats": webserver.STATS_PAGE, "archive": webserver.ARCHIVE_PAGE}


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(webserver.time, "monotonic", lambda: t[0])
    return t


@pytest.fixture
def st(clock):
    s = webserver.LiveState()
    s.set_running(True)
    return s


def test_elims_bar_counts_like_the_exfil_screen(st):
    st.record(1, "down", "RUNNER DOWN +15 XP")
    st.record(1, "kill", "RUNNER ELIM +10 XP")
    st.record(1, "finisher", "FINISHER +50")          # the same runner
    st.record(2, "down", "RUNNER DOWN +15 XP")
    st.record(2, "finisher", "FINISHER +50")          # its elim line was missed
    d = st.snapshot()
    assert (d["downs"], d["elims"]) == (2, 2)


def test_a_headshot_marks_the_down_it_belongs_to(st, clock):
    st.record(1, "down", "RUNNER DOWN +15 XP")
    clock[0] += 0.4
    st.record_precision("PRECISION DOWN +25")
    d = st.snapshot()
    assert d["tags"]["precision"] == 1
    assert len(d["events"]) == 1 and d["events"][0]["hs"] is True
    assert [m.get("hs") for m in d["timeline"]] == [True]


def test_a_headshot_whose_down_was_missed_still_shows(st, clock):
    st.record(1, "down", "RUNNER DOWN +15 XP")
    clock[0] += 60
    st.record_precision("PRECISION DOWN +25")
    d = st.snapshot()
    assert d["tags"]["precision"] == 1
    assert not d["events"][-1].get("hs")               # not pinned on an old down
    assert d["events"][0]["tag"] == "precision"


def test_timeline_keeps_time_and_match(st, clock):
    clock[0] += 30
    st.record(1, "down", "RUNNER DOWN +15 XP")
    st.match_break()
    clock[0] += 300
    st.record(2, "down", "RUNNER DOWN +15 XP")
    tl = st.snapshot()["timeline"]
    assert [m["m"] for m in tl] == [1, 2]
    assert tl[1]["t"] - tl[0]["t"] == 300
    assert [m["n"] for m in tl] == [1, 2]


def test_streak_notices_do_not_push_kills_off_the_timeline(st):
    for i in range(40):
        st.record(i + 1, "down", "RUNNER DOWN +15 XP")
        st.notice(f"streak {i}", "streak")
    assert len(st.snapshot()["timeline"]) == 40


def test_a_new_session_starts_clean(st):
    st.record(1, "down", "RUNNER DOWN +15 XP")
    st.match_break()
    st.reset()
    d = st.snapshot()
    assert d["timeline"] == [] and d["match"] == 1 and d["elims"] == 0


def test_one_skull_per_headshot(monkeypatch):
    shown = []
    monkeypatch.setattr(main, "show_overlay", lambda cfg: shown.append(1))
    s = {"clutch": False}
    main._headshot_skull({}, s, 100.0)      # the popup path
    main._headshot_skull({}, s, 100.3)      # the overlay watcher, a frame later
    assert len(shown) == 1
    main._headshot_skull({}, s, 104.0)      # the next headshot
    assert len(shown) == 2
    s["clutch"] = True
    main._headshot_skull({}, s, 110.0)
    assert len(shown) == 2


# --- settings ---------------------------------------------------------------

def test_every_setting_has_a_label_a_group_and_a_line_of_help():
    keys = set(webserver.SETTINGS)
    grouped = [k for _g, ks in webserver.SETTINGS_GROUPS for k in ks]
    assert len(grouped) == len(set(grouped))
    assert keys == set(grouped) == {k for k, _l in webserver.SETTINGS_META}
    assert keys == set(webserver.SETTINGS_HELP)


def test_fading_rules_name_real_settings():
    block = re.search(r"var NEEDS = \{(.*?)\};", webserver.PAGE, re.S).group(1)
    pairs = re.findall(r"(\w+):'(\w+)'", block)
    assert pairs
    for child, parent in pairs:
        assert child in webserver.SETTINGS and parent in webserver.SETTINGS


def test_text_settings_are_cleaned(st):
    saved = {}
    st.bind_config({"gamertag": "OLD"}, saved.update)
    st.apply_settings({"gamertag": "  New\nTag\x00#1  "})
    assert st.get_settings()["gamertag"] == "NewTag#1"
    st.apply_settings({"gamertag": "x" * 500})
    assert len(st.get_settings()["gamertag"]) == 40
    st.apply_settings({"gamertag": ["not", "text"]})
    assert st.get_settings()["gamertag"] == "x" * 40


# --- every page ---------------------------------------------------------------

@pytest.mark.parametrize("name", PAGES)
def test_every_page_has_help_and_hover_labels(name):
    page = PAGES[name]
    assert "%%KIT%%" not in page and "%%HELP" not in page
    assert page.count('id="helpmodal"') == 1
    assert 'onclick="openHelp()"' in page
    assert "document.addEventListener('pointerover'" in page
    # opened by a press, never by the page itself
    assert not re.search(r"(?<!window\.)(?<!\")openHelp\(\)", page)


@pytest.mark.parametrize("name", PAGES)
def test_every_button_says_what_it_does(name):
    for tag in re.findall(r"<button\b[^>]*>", PAGES[name]):
        if any(k in tag for k in ('class="close"', "modebtn", 'class="more"',
                                  "id=\"runbtn\"", ".close()")):
            continue
        assert "data-tip=" in tag, tag


def test_dir_size_counts_nested_files(tmp_path):
    (tmp_path / "a.mp4").write_bytes(b"x" * 10)
    (tmp_path / "reels").mkdir()
    (tmp_path / "reels" / "b.mp4").write_bytes(b"x" * 5)
    assert webserver._dir_size(str(tmp_path)) == 15
    assert webserver._dir_size(str(tmp_path / "gone")) == 0
