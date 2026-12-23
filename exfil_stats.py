"""Capture the EXFILTRATED summary screen at match end and log its stats.

The detection crop only sees the panel's label column, so when the summary
screen shows up we take one full-screen grab, OCR the whole stat panel, and
parse the numbers. That gives a per-match record (elims, downs, damage, run
time) in stats/match_stats.csv — and a self-audit: if the game says 3 downs
and we only clipped 2, the console says so.
"""

from __future__ import annotations

import csv
import os
import re
import time

from rapidfuzz import fuzz

# The stat panel region as fractions of the full frame (generous margins).
PANEL_FRAC = {"x": 0.34, "y": 0.46, "w": 0.32, "h": 0.44}

# Trios layout: three panels side by side, local player ALWAYS center.
# Calibrated from a real 16:9 trios exfil screenshot.
SQUAD_PANELS = {
    "left":   {"x": 0.030, "y": 0.46, "w": 0.310, "h": 0.44},
    "center": {"x": 0.340, "y": 0.46, "w": 0.320, "h": 0.44},
    "right":  {"x": 0.660, "y": 0.46, "w": 0.310, "h": 0.44},
}
# Name plates ("SupremePlays#5291") sit above the character models.
NAME_STRIP = {
    "left":   {"x": 0.030, "y": 0.085, "w": 0.310, "h": 0.085},
    "center": {"x": 0.340, "y": 0.085, "w": 0.320, "h": 0.085},
    "right":  {"x": 0.660, "y": 0.085, "w": 0.310, "h": 0.085},
}

# CSV column -> label as it appears on the exfil screen.
LABELS = {
    "combatant_elims": "Combatant Eliminations",
    "runner_elims": "Runner Eliminations",
    "runners_downed": "Runners Downed",
    "runner_damage": "Runner Damage",
    "crew_revives": "Crew Revives",
    "inventory_value": "Inventory Value",
}

# Labels the small detection crop CAN see — used to recognize the screen.
_DETECT_WORDS = ("runner damage", "crew revives", "inventory value", "exfiltrated")


def looks_like_exfil(lines) -> bool:
    """True if the OCR'd detection-crop text looks like the end-of-match summary
    (shown whether you EXTRACTED or DIED — use outcome() to tell them apart)."""
    blob = " ".join(lines).lower()
    if len(blob) < 8:
        return False
    return any(fuzz.partial_ratio(w, blob) >= 85 for w in _DETECT_WORDS)


# The panel HEADER is the only reliable outcome signal: green "EXFILTRATED" if
# you extracted, red "ELIMINATED" if you died. It sits just above the stat rows.
HEADER_FRAC = {"x": 0.32, "y": 0.37, "w": 0.36, "h": 0.12}

# The header's exact vertical position varies with resolution / aspect / UI
# scale, and a miss means the recap can't tell survival from death. So sweep a
# few vertical bands and report which one hit (the log then tells us the right
# crop for this rig).
#
# CRITICAL: every band stays inside YOUR panel's column (x 0.30-0.70). In trios
# each squad member has their own header, so a band wide enough to reach the
# left/right panels could read a TEAMMATE's ELIMINATED and report that you died
# on a match you actually exfiled. Only the vertical extent is uncertain.
#
# Whole-line matching keeps the taller bands safe: the panel's 'Combatant
# Eliminations' / 'Runner Eliminations' rows score ~64 against 'eliminated' as
# full strings, far below the 82 threshold.
_OUT_X, _OUT_W = SQUAD_PANELS["center"]["x"], SQUAD_PANELS["center"]["w"]
OUTCOME_BANDS = (
    ("header", HEADER_FRAC),                                        # y .37-.49
    ("above", {"x": _OUT_X, "y": 0.26, "w": _OUT_W, "h": 0.16}),    # y .26-.42
    ("sweep", {"x": _OUT_X, "y": 0.22, "w": _OUT_W, "h": 0.32}),    # y .22-.54
    ("panel", PANEL_FRAC),                                          # y .46-.90
)


def outcome_from_frame(frame, engine) -> tuple:
    """(outcome, band_name) — scan the outcome bands in order on one frame."""
    for name, frac in OUTCOME_BANDS:
        try:
            res = outcome(engine.read_lines(_crop(frame, frac), max_dim=0))
        except Exception:
            continue
        if res:
            return res, name
    return "", ""


def _letters(s: str) -> str:
    return re.sub(r"[^a-z]", "", s.lower())


def outcome(lines) -> str:
    """'survived' | 'died' | '' from OCR'd header lines. Matches WHOLE lines,
    not substrings — critical, because both screens carry 'Combatant
    Eliminations' / 'Runner Eliminations' rows that would otherwise be mistaken
    for the 'ELIMINATED' header and narrate every exfil as a death."""
    for line in lines:
        if fuzz.ratio("exfiltrated", _letters(line)) >= 82:
            return "survived"
    for line in lines:
        if fuzz.ratio("eliminated", _letters(line)) >= 82:
            return "died"
    return ""


def read_outcome(cfg, engine) -> str:
    """Grab a fresh frame and scan every outcome band. Returns 'survived',
    'died', or '' (unknown -> the recap stays neutral). Used as the late
    fallback when the capture-loop frames didn't yield an outcome."""
    try:
        res, band = outcome_from_frame(_grab_full(cfg), engine)
        if res:
            print(f"  [exfil] outcome '{res}' read from the {band} band (late)")
        return res
    except Exception:
        return ""


def _label_text(line: str) -> str:
    """The alphabetic part of a line (drops the trailing number), for matching
    a stat label against 'Combatant Eliminations 14' etc."""
    return re.sub(r"[^a-z ]", " ", line.lower()).strip()


def _num(text: str):
    """Last integer in a line ('Inventory Value 9,015' -> 9015)."""
    m = re.findall(r"[\d][\d,\.]*", text)
    if not m:
        return None
    try:
        return int(re.sub(r"[^\d]", "", m[-1]))
    except ValueError:
        return None


def parse_exfil_lines(lines) -> dict:
    """Fuzzy-match each stat label to an OCR line and pull its number.
    A label whose number OCR'd onto the following line is handled too."""
    stats = {}
    lines = [l.strip() for l in lines if l.strip()]
    used = set()
    # For each stat, pick the SINGLE best-matching line by full-string ratio
    # (not partial_ratio — "Runner Eliminations" and "Combatant Eliminations"
    # share "Eliminations", so partial matching cross-assigns their numbers).
    for key, label in LABELS.items():
        best_i, best_score = None, 0
        for i, line in enumerate(lines):
            if i in used:
                continue
            score = fuzz.ratio(label.lower(), _label_text(line))
            if score > best_score:
                best_score, best_i = score, i
        if best_i is not None and best_score >= 75:
            val = _num(lines[best_i])
            if (val is None and best_i + 1 < len(lines)
                    and re.fullmatch(r"[\d,\.]+", lines[best_i + 1].strip())):
                val = _num(lines[best_i + 1])
            if val is not None:
                stats[key] = val
                used.add(best_i)
    # Run time reads like "Run Time 22:50"
    for line in lines:
        if fuzz.partial_ratio("run time", line.lower()) >= 82:
            m = re.search(r"(\d{1,2})[:;](\d{2})", line)
            if m:
                stats["run_time"] = f"{m.group(1)}:{m.group(2)}"
            break
    return stats


def _grab_full(cfg):
    if cfg.get("capture_source") == "screen":
        from capture import grab_full_screenshot
        return grab_full_screenshot(cfg.get("monitor_index", 1))
    from capture import grab_full_virtualcam
    return grab_full_virtualcam(cfg.get("obs_virtualcam_index", 0))


def grab_region(cfg, frac):
    """One fraction of the frame. Inside the live loop this grabs only those
    pixels; anywhere else it is a full grab, cropped."""
    from capture import grab_active
    crop = grab_active(frac)
    return crop if crop is not None else _crop(_grab_full(cfg), frac)


def _crop(frame, frac):
    H, W = frame.shape[:2]
    x, y = int(frac["x"] * W), int(frac["y"] * H)
    w, h = int(frac["w"] * W), int(frac["h"] * H)
    return frame[y:y + h, x:x + w]


def _parse_panel(frame, engine) -> dict:
    return parse_exfil_lines(engine.read_lines(_crop(frame, PANEL_FRAC), max_dim=0))


def _read_player_name(frame, engine, pos: str) -> str:
    """The gamertag from a panel's name plate ('SupremePlays#5291')."""
    lines = engine.read_lines(_crop(frame, NAME_STRIP[pos]), max_dim=0)
    for line in lines:
        for tok in line.replace("|", " ").split():
            if "#" in tok and len(tok) > 3:
                return tok.strip()
    # no #tag read: take the longest word-ish token as a best effort
    toks = [t for l in lines for t in l.replace("|", " ").split() if len(t) >= 4]
    return max(toks, key=len) if toks else ""


def parse_squad(frame, engine) -> list[dict]:
    """All player panels on the exfil screen. Solo -> just you (center).
    Returns [{position, name, is_you, **stats}] for panels that parsed."""
    players = []
    for pos, frac in SQUAD_PANELS.items():
        stats = parse_exfil_lines(engine.read_lines(_crop(frame, frac), max_dim=0))
        if len(stats) < 3:      # panel not present (solo/duo) or unreadable
            continue
        players.append({"position": pos,
                        "name": _read_player_name(frame, engine, pos),
                        "is_you": pos == "center", **stats})
    return players


# Hard ceiling (seconds, after the settle) on one exfil capture. A backstop:
# the attempt counting below already bounds every path. It can still end the
# empty-panel wait early on a fast GPU when the header also misses (see the
# note in capture_exfil_stats and tests/test_exfil_capture_loop.py).
EXFIL_DEADLINE_S = 12.0


def capture_exfil_stats(cfg, engine, save_dir: str = "", retries: int = 3,
                        empty_retries: int = 7, settle: float = 0.8):
    """Grab the exfil screen and OCR the stat panels. The panel animates in,
    so retry a few times and keep the first good parse. Returns
    (your_stats, squad, outcome) — squad is every readable panel (trios: all
    three, with gamertags); outcome is 'survived'/'died'/'' read from the
    EXFILTRATED/ELIMINATED header on the SAME frames (several chances beats
    one later grab, when the screen may already have moved on). Saves the
    screen PNG once if save_dir given."""
    saved = False
    best = {}
    squad = []
    outc = ""
    # The trigger fires on the EXFILTRATED/ELIMINATED header, which appears
    # BEFORE the stats panel is populated. On 2026-07-27 two of six matches came
    # back with a completely EMPTY panel — not a partial read — so all three
    # attempts landed before it existed, and those matches lost their
    # ground-truth audit entirely. So: settle briefly first, and if the panel is
    # still empty keep spinning up to empty_retries (the match is over by then,
    # nothing is being missed). A partial read still stops at `retries`.
    if settle > 0:
        time.sleep(settle)
    limit = max(1, retries)
    attempt = 0
    best_frame = None
    squad_tried = False
    # This runs ON the detection thread: while it spins, nothing is detected,
    # no clip is saved and STOP can't land. Every exit below is bounded by
    # `limit`, and this deadline backstops the lot. It is not only a CPU-OCR
    # backstop: a one-off pass at 4K costs ~0.4-0.55 s even on an RTX 5080
    # (2026-07-27 perf log: one capture blocked ~4.2 s of the 5 fps loop).
    # - Panel empty, header read on spin 1: later spins are 1 pass + 0.6 s,
    #   so all 7 empty_retries spins fit (~7-8 s).
    # - Panel empty AND header missed: every spin is 5 passes (4 header bands
    #   + the panel) + 0.6 s, ~2.6-3.4 s, so the deadline ends the wait after
    #   4-5 of the 7 spins on a GPU. Kept at 12 s on purpose: the panel
    #   animates in on the wall clock, and by then this case has waited longer
    #   than the whole 7-spin wait above. ~21 s would keep all 7 spins but
    #   only blocks detection and STOP for longer.
    # CPU OCR (seconds a pass) hits the deadline after a spin or two.
    t0 = time.monotonic()
    while attempt < limit:
        if time.monotonic() - t0 > EXFIL_DEADLINE_S:
            print("  [exfil] gave up waiting for the panel/header")
            break
        frame = _grab_full(cfg)
        if save_dir and not saved:
            try:
                import cv2
                os.makedirs(save_dir, exist_ok=True)
                shot = os.path.join(save_dir, f"exfil_{time.strftime('%H-%M-%S')}.png")
                cv2.imwrite(shot, frame)
                print(f"  [exfil] screen saved -> {shot}")
                saved = True
            except Exception as e:
                print(f"  [exfil] could not save screen: {e}")
        if not outc:
            outc, band = outcome_from_frame(frame, engine)
            if outc:
                print(f"  [exfil] outcome '{outc}' read from the {band} band")
        stats = _parse_panel(frame, engine)
        if len(stats) > len(best):
            best = stats
            best_frame = frame
        # a good read has most of the labels; stop early once we have them
        if len(best) >= 4 and outc:
            pass  # fall through to squad + break below
        elif len(best) >= 4 and attempt + 1 < max(1, retries):
            # stats are done but the outcome header hasn't read yet — one more
            # spin for the header before giving up on it. This spin MUST count
            # as an attempt: when this was a for-range loop, `continue` moved
            # on by itself, but commit 39ef6e3 made it a manual while loop and
            # the `continue` then skipped `attempt += 1`. A panel that read
            # with a header that never did spun forever and hung detection,
            # clip saving and STOP for the rest of the night.
            attempt += 1
            time.sleep(0.4)
            continue
        if len(best) >= 4:
            if cfg.get("squad_stats", True):
                squad_tried = True
                try:
                    squad = parse_squad(frame, engine)
                except Exception as e:
                    print(f"  [exfil] squad parse failed: {e}")
            break
        attempt += 1
        if not best and attempt >= limit and limit < max(retries, empty_retries):
            # Nothing at all yet — the panel hasn't rendered. Keep waiting.
            limit = max(retries, empty_retries)
            print(f"  [exfil] stats panel not up yet — waiting "
                  f"(attempt {attempt}/{limit})")
        if attempt < limit:
            time.sleep(0.6)  # let the panel finish animating in
    # The deadline can stop the loop with a good panel read but before the
    # squad pass ran. Parse the squad from the frame that gave the best read,
    # so a header miss doesn't also cost the trios gamertags.
    if (len(best) >= 4 and not squad_tried and best_frame is not None
            and cfg.get("squad_stats", True)):
        try:
            squad = parse_squad(best_frame, engine)
        except Exception as e:
            print(f"  [exfil] squad parse failed: {e}")
    if not best:
        print("  [exfil] stats panel never read — no ground-truth audit for "
              "this match")
    return best, squad, outc


def log_outcome(base_dir: str, session_id: str, outcome: str) -> None:
    """One row per match -> stats/outcomes.csv ('survived'/'died'). Unknowns
    are logged too ('' outcome) so match counts stay honest, but the record
    views only score the known ones."""
    sdir = os.path.join(base_dir, "stats")
    os.makedirs(sdir, exist_ok=True)
    path = os.path.join(sdir, "outcomes.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["wall_time", "session", "outcome"])
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), session_id, outcome])


def record_summary(base_dir: str) -> dict:
    """Career W/L from outcomes.csv: exfils, deaths, survival %, best and
    current deathless (exfil) streaks. Unknown outcomes are excluded from the
    rate but counted as 'unknown'."""
    path = os.path.join(base_dir, "stats", "outcomes.csv")
    out = {"exfils": 0, "deaths": 0, "unknown": 0,
           "survival_pct": None, "best_streak": 0, "current_streak": 0}
    if not os.path.exists(path):
        return out
    streak = best = 0
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            o = (r.get("outcome") or "").strip()
            if o == "survived":
                out["exfils"] += 1
                streak += 1
                best = max(best, streak)
            elif o == "died":
                out["deaths"] += 1
                streak = 0
            else:
                out["unknown"] += 1   # doesn't break a streak; we just don't know
    known = out["exfils"] + out["deaths"]
    if known:
        out["survival_pct"] = round(100.0 * out["exfils"] / known)
    out["best_streak"] = best
    out["current_streak"] = streak
    return out


def log_squad_stats(base_dir: str, session_id: str, squad: list[dict],
                    your_runner: str = "") -> str:
    """One row per player per match -> stats/squad_stats.csv. Feeds the
    career/economy/squad views (and the buddy loot-hog leaderboard).
    your_runner: which shell YOU played (detected at deploy) — teammates' rows
    leave it blank."""
    sdir = os.path.join(base_dir, "stats")
    os.makedirs(sdir, exist_ok=True)
    path = os.path.join(sdir, "squad_stats.csv")
    cols = ["date", "time", "session", "player", "is_you",
            *LABELS.keys(), "run_time", "runner"]
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            wr.writeheader()
        for p in squad:
            wr.writerow({
                "date": time.strftime("%Y-%m-%d"),
                "time": time.strftime("%H:%M:%S"),
                "session": session_id,
                "player": p.get("name", ""),
                "is_you": int(bool(p.get("is_you"))),
                **{k: p.get(k, "") for k in LABELS},
                "run_time": p.get("run_time", ""),
                "runner": your_runner if p.get("is_you") else "",
            })
    return path


def log_match_stats(base_dir: str, session_id: str, stats: dict, detected_kills: int) -> str:
    """Append one row to stats/match_stats.csv. Returns the csv path."""
    sdir = os.path.join(base_dir, "stats")
    os.makedirs(sdir, exist_ok=True)
    path = os.path.join(sdir, "match_stats.csv")
    cols = ["date", "time", "session", "detected_kills",
            *LABELS.keys(), "run_time"]
    new = not os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols)
        if new:
            wr.writeheader()
        wr.writerow({
            "date": time.strftime("%Y-%m-%d"),
            "time": time.strftime("%H:%M:%S"),
            "session": session_id,
            "detected_kills": detected_kills,
            **{k: stats.get(k, "") for k in LABELS},
            "run_time": stats.get("run_time", ""),
        })
    return path


def panel_read(stats) -> bool:
    """Did the summary screen's stats panel give us anything? "outcome" is
    read from the header, not the panel, so it alone does not count."""
    return any(k != "outcome" for k in (stats or {}))


def report(stats: dict, tags) -> str:
    """Console summary + like-for-like audit of what we detected this match
    vs what the game's summary screen says. `tags` is the match's ORDERED tag
    list — count_events() needs the order to fold modifiers onto their event.

    main.py adds "outcome" to the dict before calling this, so a panel that
    could not be read arrives as {"outcome": ...}, not {}: that is unread too.
    It used to print as a raw dict ("match stats: {'outcome': 'died'}")."""
    if not panel_read(stats):
        return "  [exfil] summary screen seen but couldn't read the stats panel"
    bits = []
    if "runner_elims" in stats:
        bits.append(f"{stats['runner_elims']} runner elims")
    if "runners_downed" in stats:
        bits.append(f"{stats['runners_downed']} downs")
    if "combatant_elims" in stats:
        bits.append(f"{stats['combatant_elims']} combatants")
    if "runner_damage" in stats:
        bits.append(f"{stats['runner_damage']} dmg")
    if "run_time" in stats:
        bits.append(f"run {stats['run_time']}")
    lines = [f"  [exfil] match stats: {', '.join(bits) or stats}"]

    detected = dict(zip(("downs", "elims"), count_events(tags)))
    audits = list(AUDIT_PAIRS)
    for label, key, _mapped in audits:
        game = stats.get(key)
        if game is None:
            continue
        ours = detected[label]
        if ours < game:
            lines.append(f"  [exfil] AUDIT {label}: game {game}, detected {ours} "
                         f"— missed {game - ours}")
        elif ours > game:
            lines.append(f"  [exfil] AUDIT {label}: detected {ours}, game {game} "
                         f"— {ours - game} false positive(s)?")
        else:
            lines.append(f"  [exfil] AUDIT {label}: {ours} = game's count, clean")
    return "\n".join(lines)


# (label, game stat key, detected tags that map to it). The single source of
# truth for the audit — it USED to file "kill" (a RUNNER ELIM popup) under downs
# and "assist" under elims, so both sides were wrong and the audit's own
# false-positive counts were noise. Verified exact on three ground-truth matches
# in tests/test_audit_mapping.py.
#
# 'precision' appears in NEITHER list on purpose: it is a modifier printed
# alongside a down for the same runner, not a separate event.
AUDIT_PAIRS = (
    ("downs", "runners_downed", ("down", "manual_kill")),
    ("elims", "runner_elims", ("kill", "elim", "finisher")),
)

# Tags that mean "an enemy died by your hand".
_ELIM = ("kill", "elim")

# A match boundary. Whoever keeps a SESSION-wide tag list appends it at each
# exfil (this module never does), so a session count can't carry a pending
# elim from one match into the next: a match that ends on RUNNER ELIM would
# otherwise fold the next match's opening FINISHER onto it and lose an elim. It
# counts as nothing. Per-match tag lists (the audit's match_tags) never contain
# it. No popup is ever tagged 'exfil'.
MATCH_BREAK = "exfil"


def count_events(tags) -> tuple:
    """(downs, elims) from an ORDERED list of event tags — the canonical count,
    shared by the live counter, the exfil audit and reconciliation so they can't
    drift apart.

    Order matters because Marathon prints modifiers just AFTER the event they
    describe, and a modifier is the same enemy:
      RUNNER DOWNED + PRECISION DOWNED  -> one down
      RUNNER ELIM   + FINISHER          -> one elim (a melee finish)
    A FINISHER with no elim in front of it IS its own elim, though — that's you
    finishing a runner who never showed a RUNNER ELIM popup.

    A MATCH_BREAK tag (a session list, at each exfil) counts as nothing and
    ends any pending elim, so a FINISHER can't fold across two matches.

    Measured across both audited sessions (2026-07-27 and 2026-07-29): folding a
    trailing FINISHER matches the game's Runner Elims on 6 of 7 matches, versus
    4 of 7 when every finisher was counted separately. The one miss (07-27 m6)
    is an under-count whose cause is LIKELY, not confirmed (no frames from that
    moment), an own RUNNER ELIM popup that never fired inside a continuous
    popup chain. It is NOT that match's 'RUNNER ELIM [ASSIST F10 Xp' read: a
    bracket-dropped '[ASSIST' is a real assist. _normalize strips both brackets,
    so the bracket can't change the tag, and 07-27 m5 rules out the general
    "dropped bracket = own kill" rule (its 'HAPA RUNNER DOIN [ASSIST 5 XP' would
    become a false down). The narrower "bracket-dropped ELIM = own" rule fits
    only because it was built from that one raw (n=1). Don't ship it on that."""
    downs = elims = 0
    pending_elim = False          # an elim that hasn't had its FINISHER yet
    for t in tags or []:
        if t == MATCH_BREAK:
            pending_elim = False      # new match: nothing folds across it
            continue
        if t in ("down", "manual_kill"):
            downs += 1
        elif t in _ELIM:
            elims += 1
            pending_elim = True
        elif t == "finisher":
            if pending_elim:
                pending_elim = False      # same runner, melee-finished
            else:
                elims += 1                # a finish with no elim popup of its own
    return downs, elims


def accumulate_accuracy(acc: dict, stats: dict, tags) -> None:
    """Roll one match's audit into the session accuracy tally (mutates acc).
    `tags` is the match's ORDERED tag list — count_events needs the order."""
    detected = dict(zip(("downs", "elims"), count_events(tags)))
    for name, key, _mapped in AUDIT_PAIRS:
        game = stats.get(key)
        if game is None:
            continue
        d = acc.setdefault(name, {"game": 0, "detected": 0, "matches": 0})
        d["game"] += game
        d["detected"] += detected[name]
        d["matches"] += 1


def accuracy_summary(acc: dict) -> str:
    """One end-of-session line: how detection did across every audited match."""
    if not acc:
        return ""
    bits = []
    for name in ("downs", "elims"):
        d = acc.get(name)
        if not d or not d["matches"]:
            continue
        # Penalise BOTH directions. min(detected, game)/game used to cap at
        # 100%, so a run that detected 13 downs against the game's 7 printed a
        # reassuring "100%" — the exact failure it existed to catch.
        game, det = d["game"], d["detected"]
        err = abs(det - game)
        pct = 100.0 * max(0.0, 1.0 - err / game) if game else (100.0 if not det else 0.0)
        flag = ""
        if det > game:
            flag = f", {det - game} over"
        elif det < game:
            flag = f", {game - det} missed"
        bits.append(f"{name}: detected {det}/{game} ({pct:.0f}%{flag})")
    if not bits:
        return ""
    n = max(d["matches"] for d in acc.values())
    return f"Detection accuracy across {n} audited match(es) — " + ", ".join(bits)
