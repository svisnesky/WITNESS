"""Capture of the kill-feed region.

Two sources, chosen in config (`capture_source`):

  "obs_virtualcam"  (recommended, lower anti-cheat risk):
      Read frames from OBS's Virtual Camera. OBS does the game capture (which is
      universally tolerated); our tool only reads a webcam device. Requires
      "Start Virtual Camera" in OBS.

  "screen":
      Screenshot the monitor directly with mss. Simpler, no Virtual Camera
      needed, but our own process performs the screen grab.

Both return the cropped region as a BGR numpy array using the same
`detect_region` pixel rectangle, so calibration is shared.
"""

from __future__ import annotations

import threading

import numpy as np

# capture_source when config has no key: what live detection has always used.
# calibrate.py and diagnose.py read this too, so a config without the key is
# calibrated, diagnosed and watched on the same picture.
DEFAULT_SOURCE = "obs_virtualcam"


def _resolve(region, region_frac, W, H) -> dict:
    """Return a pixel {x,y,w,h}. If region_frac (fractions 0-1) is given, it wins
    and is computed against the frame WxH (resolution-independent)."""
    if region_frac:
        return {"x": int(region_frac["x"] * W), "y": int(region_frac["y"] * H),
                "w": int(region_frac["w"] * W), "h": int(region_frac["h"] * H)}
    return {"x": int(region["x"]), "y": int(region["y"]),
            "w": int(region["w"]), "h": int(region["h"])}


def _crop(frame: np.ndarray, region: dict) -> np.ndarray:
    x, y = int(region["x"]), int(region["y"])
    w, h = int(region["w"]), int(region["h"])
    return frame[y:y + h, x:x + w]


class RegionCapture:
    """Screen-capture source (mss)."""

    def __init__(self, region: dict, monitor_index: int = 1, region_frac=None):
        self.region = region
        self.region_frac = region_frac
        self.monitor_index = monitor_index
        self._sct = None
        self._bbox = None
        self._base = None

    def __enter__(self):
        import mss

        self._sct = mss.mss()
        mons = self._sct.monitors
        base = mons[self.monitor_index] if self.monitor_index < len(mons) else mons[0]
        self._base = base
        self._bbox = self._bbox_for(
            _resolve(self.region, self.region_frac, base["width"], base["height"]))
        return self

    def _bbox_for(self, r: dict) -> dict:
        return {"left": self._base["left"] + r["x"],
                "top": self._base["top"] + r["y"],
                "width": r["w"], "height": r["h"]}

    def __exit__(self, *exc):
        if self._sct:
            self._sct.close()

    def grab(self) -> np.ndarray:
        """Return the region as a BGR numpy array (H, W, 3)."""
        raw = self._sct.grab(self._bbox)
        img = np.asarray(raw)          # BGRA
        return img[:, :, :3]           # drop alpha -> BGR

    def grab_frac(self, frac: dict) -> np.ndarray:
        """Another part of the same monitor, through the capture already open."""
        r = _resolve(None, frac, self._base["width"], self._base["height"])
        return np.asarray(self._sct.grab(self._bbox_for(r)))[:, :, :3]


class VirtualCamCapture:
    """OBS Virtual Camera source (cv2.VideoCapture). Lower anti-cheat exposure:
    OBS captures the game; we only read OBS's webcam-style output device."""

    def __init__(self, region: dict, cam_index: int = 0, region_frac=None):
        self.region = region
        self.region_frac = region_frac
        self.cam_index = cam_index
        self._cap = None

    def __enter__(self):
        import cv2

        # On Windows, DSHOW is the reliable backend for OBS Virtual Camera.
        backend = getattr(cv2, "CAP_DSHOW", 0)
        self._cap = cv2.VideoCapture(self.cam_index, backend)
        if not self._cap.isOpened():
            raise RuntimeError(
                f"Could not open OBS Virtual Camera (index {self.cam_index}). "
                "Is 'Start Virtual Camera' running in OBS? Try a different "
                "obs_virtualcam_index in config.yaml."
            )
        self._cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920)
        self._cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        return self

    def __exit__(self, *exc):
        if self._cap:
            self._cap.release()

    def _read(self) -> np.ndarray:
        ok, frame = self._cap.read()      # BGR already
        if not ok or frame is None:
            raise RuntimeError("Failed to read a frame from OBS Virtual Camera.")
        return frame

    def grab(self) -> np.ndarray:
        frame = self._read()
        h, w = frame.shape[:2]
        return _crop(frame, _resolve(self.region, self.region_frac, w, h))

    def grab_frac(self, frac: dict) -> np.ndarray:
        """Another part of the picture, from the device already open."""
        frame = self._read()
        h, w = frame.shape[:2]
        return _crop(frame, _resolve(None, frac, w, h))


def make_capture(cfg: dict):
    """Factory: build the capture source named in config."""
    src = cfg.get("capture_source", DEFAULT_SOURCE)
    region = cfg.get("detect_region") or cfg.get("feed_region")  # feed_region = legacy
    frac = cfg.get("detect_region_frac")  # fractions of the frame; wins if present
    if src == "screen":
        return RegionCapture(region, monitor_index=cfg.get("monitor_index", 1), region_frac=frac)
    if src == "obs_virtualcam":
        return VirtualCamCapture(region, cam_index=cfg.get("obs_virtualcam_index", 0), region_frac=frac)
    raise ValueError(f"Unknown capture_source: {src!r} (use 'obs_virtualcam' or 'screen')")


# --- the live loop's open capture, shared ------------------------------------
# The clutch check (every 3 s) and the kill-feed read (after each down) want a
# corner of the screen. They used to copy the whole monitor (33 MB at 4K)
# through a second capture opened for the purpose, on the detection thread,
# right when a fight is on. mss is thread-bound, so this is per thread: any
# other thread sees no active capture and takes the full-frame path.
_active = threading.local()


def set_active(cap) -> None:
    """Register (or with None, clear) this thread's open capture."""
    _active.cap = cap


def grab_active(frac: dict):
    """Just `frac` of the frame via this thread's open capture, or None."""
    cap = getattr(_active, "cap", None)
    if cap is None or not hasattr(cap, "grab_frac"):
        return None
    try:
        return cap.grab_frac(frac)
    except Exception:
        return None


# --- full-frame grabs for calibrate.py ---------------------------------------

def grab_full_screenshot(monitor_index: int = 1) -> np.ndarray:
    """One-off full-monitor grab. Returns BGR array."""
    import mss

    with mss.mss() as sct:
        mons = sct.monitors
        base = mons[monitor_index] if monitor_index < len(mons) else mons[0]
        raw = sct.grab(base)
        return np.asarray(raw)[:, :, :3]


def grab_full_virtualcam(cam_index: int = 0) -> np.ndarray:
    """One-off full-frame grab from the OBS Virtual Camera. Returns BGR array."""
    import cv2

    backend = getattr(cv2, "CAP_DSHOW", 0)
    cap = cv2.VideoCapture(cam_index, backend)
    if not cap.isOpened():
        raise RuntimeError(
            f"Could not open OBS Virtual Camera (index {cam_index}). "
            "Start the Virtual Camera in OBS first."
        )
    try:
        # Read a few frames to let the device warm up.
        frame = None
        for _ in range(5):
            ok, frame = cap.read()
        if frame is None:
            raise RuntimeError("Failed to read from OBS Virtual Camera.")
        return frame
    finally:
        cap.release()
