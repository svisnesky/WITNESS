"""The clutch and kill-feed checks grab only their corner of the screen, via
the capture the live loop already has open, and never a wrong picture."""

import sys
import threading
import types

import numpy as np
import pytest

import capture
import clutch
import encounters
import exfil_stats
import main

W, H = 1280, 720
FRAME = np.random.default_rng(7).integers(0, 255, (H, W, 4), dtype=np.uint8)
FRAC = {"x": 0.375, "y": 0.71, "w": 0.19, "h": 0.12}


class _Sct:
    """mss stand-in: a second monitor to the right, so offsets matter."""
    monitors = [{"left": 0, "top": 0, "width": 9, "height": 9},
                {"left": 100, "top": 50, "width": W, "height": H}]
    grabs = []

    def grab(self, b):
        self.grabs.append(b["width"] * b["height"])
        x, y = b["left"] - 100, b["top"] - 50
        return FRAME[y:y + b["height"], x:x + b["width"]]

    def close(self):
        pass


@pytest.fixture
def screen(monkeypatch):
    _Sct.grabs = []
    monkeypatch.setitem(sys.modules, "mss", types.SimpleNamespace(mss=_Sct))
    monkeypatch.setattr(exfil_stats, "_grab_full", lambda cfg: FRAME[:, :, :3])
    yield {"capture_source": "screen", "monitor_index": 1, "detect_region_frac": FRAC}
    capture.set_active(None)


@pytest.mark.parametrize("region", [clutch.SQUAD_REGION, encounters.FEED_REGION])
def test_same_pixels_as_the_full_grab_without_grabbing_the_monitor(screen, region):
    full = exfil_stats.grab_region(screen, region)      # nothing open: full path
    cm, _cap = main._open_capture(screen)
    try:
        part = exfil_stats.grab_region(screen, region)
    finally:
        main._close_capture(cm)
    assert np.array_equal(full, part)
    assert _Sct.grabs and max(_Sct.grabs) < W * H / 4


def test_other_threads_and_closed_captures_use_the_full_path(screen):
    cm, _cap = main._open_capture(screen)
    seen = []
    t = threading.Thread(target=lambda: seen.append(capture.grab_active(FRAC)))
    t.start()
    t.join()
    assert seen == [None]                               # mss is thread-bound
    assert capture.grab_active(FRAC) is not None
    main._close_capture(cm)
    assert capture.grab_active(FRAC) is None


def test_a_failed_region_grab_falls_back(screen):
    class Broken:
        def grab_frac(self, frac):
            raise RuntimeError("device lost")
    capture.set_active(Broken())
    want = exfil_stats._crop(FRAME[:, :, :3], FRAC)
    assert np.array_equal(exfil_stats.grab_region(screen, FRAC), want)
