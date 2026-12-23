"""One runner is one kill, however the fight around them goes.

Stan, 2026-12: "it says i have 13 kills. i have 7 or 8". The count remembered
only the last down, so finishing two or three runners after dropping them all
counted the finishes as new kills."""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402

RAW = {"D": "RUNNER DOWN +15 XP", "P": "PRECISION DOWN +25",
       "E": "RUNNER ELIM +10 XP", "F": "FINISHER +50",
       "A": "RUNNER ELIM [ASSIST] +10 XP", "M": "MANUAL +1 KILL"}


class _Obs:
    def set_counter(self, n):
        pass

    def save_replay(self):
        return False


@pytest.fixture
def play(tmp_path, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    cfg = {"team_wipe": False, "announcer_medals": False, "show_overlays": False,
           "play_sound": False, "session_log": str(tmp_path / "k.csv")}
    s = {"count": 0, "session_tags": [], "match_tags": [], "obs": _Obs(),
         "web": None, "medal_sounds": {}, "cfg": {"overlay_multikill": False}}
    start = clock[0]

    def go(script):
        for tok in script.split():
            clock[0] = start + float(tok[1:])
            main._check_coalesce(s)
            main._handle_kill(cfg, types.SimpleNamespace(
                raw_line=RAW[tok[0]], is_self_kill=True, victim=""), s)
        return s
    return go


@pytest.mark.parametrize("script, runners", [
    ("D0 E5", 1),
    ("D0 E30", 1),                              # left to bleed out
    ("D0 E12 F12.3", 1),                        # melee finish after the clip saved
    ("D0 D4 E16 E26", 2),
    ("D0 D4 E16 F16.3 E26 F26.3", 2),
    ("D0 P0.2 D5 P5.2 D11 E22 E31 E40", 3),     # a full squad
    ("D0 A3 A9 A15 A21 D24 A27 E30 E33", 2),    # teammates' popups all through it
    ("M0 E6", 1),                               # +1 for a missed down, then the elim
    ("E0", 1),                                  # finishing a teammate's down
    ("D0 E5 E20", 2),                           # yours, then a teammate's
    ("F0", 1),
    ("D0 E100", 2),                             # revived long ago: someone else
])
def test_one_runner_is_one_kill(play, script, runners):
    assert play(script)["count"] == runners


def test_reel_kills_add_up_to_the_headline(play, monkeypatch):
    saved = []
    monkeypatch.setattr(main, "rename_clip_async", lambda *a, **k: None)
    monkeypatch.setattr(main, "_clip_ready_callback",
                        lambda s, tag, count, kills=1, **k: saved.append(kills))
    s = play("D0")
    s["obs"].save_replay = lambda: True
    s["organize"], s["session_id"] = True, "x"
    play("D3 E20 E31 D50")
    main._flush_coalesce(s)
    assert s["count"] == 3
    assert len(saved) >= 3 and sum(saved) == 3
