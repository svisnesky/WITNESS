"""Popups that overlap in one unbroken chain.

In a fast fight the next popup lands before the last one fades, so the screen
never goes blank. The detector used to compare only the TOTAL on screen with
what it had fired, so a down fading as an elim landed (still one popup) fired
nothing. Reads here are the real EasyOCR spellings from Stan's logs."""

import pytest

import main
from detector import PopupDetector

D = "RUNNER DOIN +15 XP"
E = "RUNNER ELIM +10 XP"
F = "FINISHER 5z +50"
P = "PRECISION DOIN 5z +25"
PHRASES = ["RUNNER DOWN", "PRECISION DOWN", "FINISHER", "RUNNER ELIM"]


def _tags(timeline, phrases=PHRASES, **kw):
    """timeline: [(popup text on screen, seconds)] at 5 fps -> fired tags."""
    det = PopupDetector(phrases, 85, 3, False, 1, True, 2.0, **kw)
    t, out = 0.0, []
    for text, sec in timeline:
        for _ in range(round(sec * 5)):
            out += [main.classify_event(e.raw_line) for e in
                    det.process_frame_all([text] if text else [], t)]
            t += 0.2
    return out


def test_elim_replacing_a_down_without_a_gap_counts():
    assert _tags([(D, 2.4), (E, 2), ("", 1)]) == ["down", "kill"]


def test_the_whole_kill_in_one_chain():
    tl = [(f"{D} {P}", 2), (P, .4), (f"{P} {E}", .6), (f"{E} {F}", 1), ("", 1)]
    assert _tags(tl) == ["down", "precision", "kill", "finisher"]


def test_a_second_down_counts_once_the_first_has_left_the_chain():
    tl = [(D, 1), (f"{D} {E}", 1.4), (E, 1.6), (f"{E} {D}", 1), (D, 1.5), ("", 1)]
    assert _tags(tl) == ["down", "kill", "down"]


def test_toggle_off_is_the_old_counting():
    assert _tags([(D, 2.4), (E, 2), ("", 1)], chain=False) == ["down"]


def test_config_key_reaches_the_detector_and_defaults_on():
    assert main.build_detector({})[0].chain is True
    assert main.build_detector({"popup_chain": False})[0].chain is False
    assert "popup_chain" in main.PROFILE_KEYS


# --- and it must not invent kills ---------------------------------------------

def test_one_frame_misread_as_another_popup_is_ignored():
    assert _tags([(D, 1), (E, .2), (D, 1), ("", 1)]) == ["down"]


@pytest.mark.parametrize("bad", ["RUNNE# 0O1N +15 XP", "R#NN3R D## +1S XP"])
def test_down_garbled_beside_a_clean_elim_is_still_one_down(bad):
    """Unread text on screen means the popup is still there, however long the
    bad patch lasts and however long after the cooldown it reads clean again."""
    tl = [(D, .6), (f"{D} {E}", .6), (f"{bad} {E}", 3), (f"{D} {E}", 1), ("", 1)]
    assert _tags(tl) == ["down", "kill"]


def test_down_dropped_by_ocr_for_under_a_second_is_still_one_down():
    tl = [(D, .6), (f"{D} {E}", 2), (E, .8), (f"{D} {E}", 1), ("", 1)]
    assert _tags(tl) == ["down", "kill"]


def test_first_read_too_fused_to_name_does_not_fire_twice():
    # Fires off the whole-blob match, then the same popup reads clean.
    assert _tags([("RUNNERDOWN +15 XP", .4), (D, 2), ("", 1)]) == ["down"]


def test_fused_reads_do_not_expire_the_popup():
    assert _tags([(D, 1), ("RUNNERDOWN +15 XP", 2), (D, 1), ("", 1)]) == ["down"]


def test_taught_phrases_one_read_apart_are_one_popup():
    ph = ["ENEMY DOWN", "ENEMY DOWNED"]
    tl = [("ENEMY DOWN +100", 1), ("ENEMY DOWNED +100", 1), ("", 1)]
    det_tags = _tags(tl, phrases=ph)
    assert len(det_tags) == 1


def test_marathon_phrases_are_four_separate_kinds():
    assert len(set(PopupDetector(PHRASES)._family.values())) == 4
