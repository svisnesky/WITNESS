"""Full-match recordings: one OBS recording per match, for the modes you picked.

Off unless `record_matches` is on. The Replay Buffer clips are separate and keep
saving either way.

A match starts at the deploy screen and ends at the summary screen, both of
which WITNESS already reads. Which MODE it is comes from the words on screen in
the menus and the first minute and a half of the match, read in six tiles at
the detection loop's own OCR size cap (never a bigger image, so the VRAM caps
hold), one tile at a time so popups are still read in between.

When the mode can't be told, it records. An unwanted Expedition video costs
disk space; a missing PvP match can't be got back. For the same reason a RUNNER
down or elim during an "Expedition" starts the recording: there are no enemy
Runners in Expedition, so the mode was misread.

Only a recording WITNESS started is ever stopped by WITNESS.
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time

MODE_LABEL = {"extraction": "Extraction", "deathmatch": "Team Deathmatch",
              "expedition": "Expedition", "": "Full match"}
MODE_SETTING = {"extraction": "record_extraction", "deathmatch": "record_deathmatch",
                "expedition": "record_expedition",
                "": "record_extraction"}     # the deploy screen is extraction's
MODE_DEFAULT = {"record_extraction": True, "record_deathmatch": True,
                "record_expedition": False}

# Words that name a mode. `mode_phrases` in config.yaml replaces a mode's list.
MODE_PHRASES = {
    "expedition": ["EXPEDITION", "RUN SERIES", "FLASH BOOST", "CRITICAL INCIDENT"],
    "deathmatch": ["DEATHMATCH", "TEAM DEATHMATCH"],
    "extraction": ["RANKED", "CORE EXTRACTION"],
}
DEATHMATCH_END = ["VICTORY", "DEFEAT"]

# 3 x 2 tiles with a little overlap, so a word on a seam is whole in one.
TILES = [{"x": x, "y": y, "w": 0.36, "h": 0.54}
         for y in (0.0, 0.46) for x in (0.0, 0.32, 0.64)]

MENU_FRESH = 20.0        # a mode read in the menus counts this long before deploy
MATCH_LOOK = 90.0        # keep looking for the mode this long into a match
MENU_FAST = 180.0        # menus: quick reads this long, then slower
DEPLOY_REARM = 45.0      # deploy screen gone this long = the next one is new
STOP_DELAY = 10.0        # keep the summary screen in the video
MAX_MATCH = 60 * 60.0    # the end was missed: don't fill the disk
RUNNER_TAGS = ("down", "elim", "kill")


def _words(lines) -> list:
    return re.findall(r"[A-Z0-9]+", " ".join(lines).upper())


def has_phrase(words, phrase, threshold=88) -> bool:
    """`phrase` as whole words, allowing an OCR slip and a lost or extra space."""
    from rapidfuzz import fuzz
    want = re.sub(r"[^A-Z0-9]", "", phrase.upper())
    if not want:
        return False
    n = len(phrase.split())
    for size in {max(1, n - 1), n, n + 1}:
        for i in range(len(words) - size + 1):
            got = "".join(words[i:i + size])
            if got == want:
                return True
            # short words sit inside too many others to forgive a slip
            if (len(want) > 6 and abs(len(got) - len(want)) <= 1
                    and fuzz.ratio(got, want) >= threshold):
                return True
    return False


def modes_named(lines, phrases=None) -> set:
    """Every mode the text names. More than one means a mode-select screen."""
    table = dict(MODE_PHRASES)
    if isinstance(phrases, dict):
        table.update({k: v for k, v in phrases.items()
                      if k in table and isinstance(v, list)})
    words = _words(lines)
    return {m for m, ps in table.items()
            if any(has_phrase(words, str(p)) for p in ps)}


def wanted(cfg, mode) -> bool:
    key = MODE_SETTING.get(mode, "record_extraction")
    return bool(cfg.get(key, MODE_DEFAULT[key]))


def _clock(seconds) -> str:
    s = max(0, round(seconds))
    return (f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600
            else f"{s // 60:02d}:{s % 60:02d}")


def kill_sheet(match) -> str:
    """The text file saved next to a full match video."""
    out = [f"{MODE_LABEL[match['mode']]}, {match['when']}", ""]
    if not match["kills"]:
        out.append("No kills read in this match.")
    else:
        out.append("Kills in this video:")
        out += [f"{_clock(t - match['t0'])}  {what}" for t, what in match["kills"]]
    return "\n".join(out) + "\n"


class Recorder:
    """Starts and stops OBS recordings on its own thread, in order, so a slow
    OBS never holds up the detection loop."""

    def __init__(self, obs, status=None, notice=None, room=None, settle=2.0):
        self.obs = obs
        self.status = status or (lambda text, kind="ok": None)
        self.notice = notice or (lambda text: None)
        self.room = room or (lambda: True)    # False = drive too full to start
        self.settle = settle
        self._q = queue.Queue()
        self._ours = False
        self._thread = threading.Thread(target=self._work, name="match-recorder",
                                        daemon=True)
        self._thread.start()

    def start(self, match):
        self._q.put(("start", match))

    def stop(self, match, why=""):
        self._q.put(("stop", match, why))

    def close(self, timeout=12.0):
        """Finish what is queued (the last stop included)."""
        self._q.put(None)
        self._thread.join(timeout)

    def _work(self):
        while True:
            job = self._q.get()
            if job is None:
                return
            try:
                if job[0] == "start":
                    self._start(job[1])
                else:
                    self._stop(job[1], job[2])
            except Exception as e:
                print(f"  [record] error: {type(e).__name__}: {e}")

    def _failed(self, why):
        print(f"  [record] NOT recording the match: {why}")
        self.status(f"Not recording|{why[:1].upper()}{why[1:]}", "warn")
        self.notice(f"Match not recording: {why}")

    def _start(self, match):
        name = MODE_LABEL[match["mode"]]
        st = self.obs.record_status()
        if st and st.get("active"):
            print("  [record] OBS is already recording, left it alone")
            return
        if not self.room():
            return self._failed("the drive is almost full")
        if not self.obs.start_record():
            return self._failed("OBS refused to start")
        match["t0"] = time.monotonic()
        self._ours = True
        time.sleep(self.settle)
        st = self.obs.record_status()
        if st is not None and not st.get("active"):
            self._ours = False
            return self._failed("OBS stopped right away, check its recording path")
        print(f"  [record] recording the full match ({name})")
        self.status(f"Recording|{name}", "rec")

    def _stop(self, match, why):
        if not self._ours:
            return
        path = self.obs.stop_record()
        self._ours = False
        if path is None:
            print("  [record] OBS didn't confirm the stop, check it isn't still recording")
            self.status("Check OBS|The recording didn't stop", "warn")
            return
        print(f"  [record] full match saved{f' ({why})' if why else ''}: {path or '?'}")
        self.status(f"Recording stopped|{why}" if why else
                    f"Match saved|{MODE_LABEL[match['mode']]}", "off" if why else "ok")
        if path and match.get("t0") is not None:
            sheet = os.path.splitext(path)[0] + " kills.txt"
            try:
                with open(sheet, "w", encoding="utf-8") as f:
                    f.write(kill_sheet(match))
                print(f"  [record] kill times: {sheet}")
            except OSError as e:
                print(f"  [record] could not write the kill times: {e}")


class AutoRecorder:
    """Decides when a match starts, which mode it is and when it ends. Fed by
    the detection loop; `read_tile(frac)` returns the text in part of the screen."""

    def __init__(self, cfg, recorder, read_tile):
        self.cfg = cfg
        self.rec = recorder
        self.read_tile = read_tile
        self.phase = "menu"
        self.mode = ""
        self.match = None            # the match being recorded, or None
        self._since = None           # when this phase began
        self._stop_at = None
        self._deploy_seen = -1e9
        self._cand, self._cand_hits, self._cand_at = "", 0, -1e9
        self._tile, self._tile_at, self._got = 0, -1e9, []
        self._cost = 0.0             # seconds the last tile read took
        self._logged = ""
        self._end_frames = 0

    # --- the loop's calls ----------------------------------------------------
    def frame(self, lines, now):
        if self._since is None:
            self._since = now
        if not self.cfg.get("record_matches", False):
            if self.match is not None:
                self._stop("Switched off in Settings")
            return
        if self._stop_at is not None and now >= self._stop_at:
            self._stop()
        if self.match is not None and now - self.match["began"] > MAX_MATCH:
            print("  [record] an hour without a match end, stopping")
            self._stop()

        import runner_detect
        import exfil_stats
        if runner_detect.is_deploy_screen(lines):
            new = now - self._deploy_seen > DEPLOY_REARM
            self._deploy_seen = now
            if new:
                self._deployed(now)
        elif self.phase == "match":
            # two frames running: one garbled read must not cut a video short
            self._end_frames = (self._end_frames + 1
                                if exfil_stats.looks_like_exfil(lines) else 0)
            if self._end_frames >= 2:
                self.match_over(now)
        self._look(now)

    def kill(self, tag, text, now):
        """A kill popup. One that names a Runner is also proof of a PvP match,
        a squadmate's included (which stays out of the list of your kills)."""
        proof = tag in RUNNER_TAGS or (tag == "assist"
                                       and has_phrase(_words([text]), "RUNNER"))
        if not self.cfg.get("record_matches", False) or not (proof or tag == "finisher"):
            return
        if self.mode == "expedition" and proof:
            print("  [mode] a Runner went down, so this isn't Expedition")
            self.mode = ""
        if self.phase != "match":
            # WITNESS opened mid-match, or this mode has no deploy screen
            self.phase, self._since = "match", now
            self.mode = self._from_menu(now)
            if self.mode == "expedition" and proof:
                self.mode = ""
        if self.match is None and wanted(self.cfg, self.mode):
            self._start(now)
        if self.match is not None:
            self._stop_at = None
            if tag != "assist":
                # "RUNNER DOWN+15 _" -> "RUNNER DOWN"
                what = re.split(r"\s*\+", text, maxsplit=1)[0].strip()
                self.match["kills"].append((time.monotonic(), what or tag.upper()))

    def match_over(self, now):
        if self.phase != "match":
            return
        self.phase, self._since, self.mode = "menu", now, ""
        self._cand, self._cand_hits = "", 0
        self._end_frames, self._logged = 0, ""
        if self.match is not None:
            self._stop_at = now + STOP_DELAY

    def finish(self):
        """The session is ending."""
        if self.match is not None:
            self._stop()
        self.rec.close()

    # --- inside --------------------------------------------------------------
    def _start(self, now):
        self.match = {"mode": self.mode, "began": now, "t0": None, "kills": [],
                      "when": time.strftime("%Y-%m-%d %H:%M")}
        self._stop_at = None
        self.rec.start(self.match)

    def _stop(self, why=""):
        self.rec.stop(self.match, why)
        self.match, self._stop_at = None, None

    def _from_menu(self, now) -> str:
        fresh = self._cand_hits >= 2 and now - self._cand_at <= MENU_FRESH
        return self._cand if fresh else ""

    def _deployed(self, now):
        if self.match is not None:           # the last match's end was missed
            self._stop()
        self.mode = self._from_menu(now)
        self.phase, self._since = "match", now
        self._tile, self._got, self._logged = 0, [], ""
        self._cand, self._cand_hits, self._end_frames = "", 0, 0
        print(f"  [mode] deploying: {self.mode or 'mode not read yet'}")
        if wanted(self.cfg, self.mode):
            self._start(now)
        else:
            self._not_recording()

    def _not_recording(self):
        name = MODE_LABEL[self.mode]
        print(f"  [record] {name} is switched off, not recording this one")
        self.rec.status(f"Not recording|{name}", "off")

    def _tile_gap(self, now):
        """Seconds between tile reads, or None for no reading right now."""
        age = now - self._since
        if self.phase == "menu":
            return 0.5 if age < MENU_FAST else 1.5
        if age < MATCH_LOOK:
            return 0.7
        return 1.5 if self.mode == "deathmatch" else None

    def _look(self, now):
        gap = self._tile_gap(now)
        # a slow PC reads tiles less often, so popups still get most of the time
        if gap is None or now - self._tile_at < max(gap, 5 * self._cost):
            return
        self._tile_at = now
        began = time.monotonic()
        self._got += self.read_tile(TILES[self._tile]) or []
        self._cost = time.monotonic() - began
        self._tile += 1
        if self._tile >= len(TILES):
            lines, self._got, self._tile = self._got, [], 0
            self._swept(lines, now)

    def _swept(self, lines, now):
        """One whole-screen read is in."""
        modes = modes_named(lines, self.cfg.get("mode_phrases"))
        self._log(lines, modes)
        if self.phase == "match" and self.mode == "deathmatch":
            words = _words(lines)
            if any(has_phrase(words, p) for p in DEATHMATCH_END):
                self.match_over(now)
                return
        if len(modes) > 1:                   # a menu listing the modes
            self._cand, self._cand_hits = "", 0
            return
        if not modes:
            return
        mode = next(iter(modes))
        self._cand_hits = self._cand_hits + 1 if mode == self._cand else 1
        self._cand, self._cand_at = mode, now
        if (self.phase == "match" and now - self._since < MATCH_LOOK + 10
                and self._cand_hits >= 2 and mode != self.mode):
            self._corrected(mode, now)

    def _corrected(self, mode, now):
        print(f"  [mode] this is {MODE_LABEL[mode]}")
        self.mode = mode
        if self.match is not None:
            self.match["mode"] = mode
            if not wanted(self.cfg, mode):
                self._stop(MODE_LABEL[mode])
        elif wanted(self.cfg, mode):
            self._start(now)

    def _log(self, lines, modes):
        """What the screen said, in the session log: once when a match starts
        and whenever the modes named change. This is how a new mode's real
        wording gets into MODE_PHRASES."""
        key = f"{self.phase}:{','.join(sorted(modes))}"
        if key == self._logged and self.mode != "deathmatch":
            return
        self._logged = key
        print(f"  [mode] {self.phase} screen, names {sorted(modes) or 'no mode'}: "
              + " | ".join(lines)[:500])
