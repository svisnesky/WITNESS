"""Detection logic — the brain of the tool, fully unit-testable without OBS/Windows.

PopupDetector watches the center-screen personal confirmation popup that
appears ONLY when you get a down, e.g. "RUNNER DOWN  +15 XP". Because it's
your own reward popup, no name matching is needed. Edge-triggered: fires once
each time the popup appears, then re-arms after it disappears.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

from rapidfuzz import fuzz


@dataclass
class KillEvent:
    timestamp: float          # monotonic-ish seconds (caller supplies the clock)
    raw_line: str             # the OCR line that triggered it
    killer: str               # parsed killer text (best-effort)
    victim: str               # parsed victim text (best-effort)
    is_self_kill: bool        # True if you were the killer (vs assist)


def _normalize(s: str) -> str:
    """Lowercase and collapse whitespace/punctuation for stable matching + dedup."""
    s = s.lower().strip()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    return s


# EasyOCR reads the W in DOWN as IN on 67 of 69 real reads ('RUNNER DOIN').
# Score with that exact token mapped back so the misread doesn't spend 9 of the
# 15 points of fuzzy margin: one more slipped glyph anywhere and a real down
# dropped under the 85 threshold. Whole token only: 'DOINED', 'JOIN', 'COIN' are
# untouched, so the exfil row 'RUNNERS DOWNED' read as 'DOINED' gains nothing.
# This is the ONLY fold that affects firing. A wider letter-fold table
# (l/1/| -> i and friends) was measured and rejected: it made 'RUNNER KILL/WILL/
# SHELL +XP' fire as an elim and nearly doubled false fires on negatives.
# Scoring copy only; emitted raw/segment text keeps what OCR actually read.
OCR_TOKEN_FIXES = {"doin": "down"}


def fold_ocr_tokens(blob_norm: str) -> str:
    """Map whole OCR tokens through OCR_TOKEN_FIXES ('runner doin' -> 'runner
    down'). Expects _normalize()d text; for SCORING only, never for display."""
    return " ".join(OCR_TOKEN_FIXES.get(t, t) for t in blob_norm.split())


def phrase_matches(phrase_norm: str, blob_norm: str, threshold: int = 80) -> bool:
    """Guarded fuzzy match: does the (normalized) phrase appear in the blob?

    Requires the blob to be long enough to plausibly CONTAIN the phrase, so a
    short OCR scrap like 'fi' can't fuzzily match a long word like 'finisher'
    (partial matching otherwise rewards a bare prefix at full confidence)."""
    if not phrase_norm or not blob_norm:
        return False
    if phrase_norm in blob_norm:
        return True
    if len(blob_norm) < max(5, 0.6 * len(phrase_norm)):
        return False
    return fuzz.partial_ratio(phrase_norm, blob_norm) >= threshold


# --- Classification helpers (used ONLY by main.classify_event) ---------------
# These never decide whether a popup fires: PopupDetector scores with the plain
# normalized text plus the exact DOIN fold above. Folding glyphs into firing was
# measured and rejected (see OCR_TOKEN_FIXES); for TAGGING an event that has
# already fired, folding the usual EasyOCR swaps is safe and measurably better.
# 'w' -> 'i' absorbs the systematic DOWN -> DOIN slip; 0/q->o, 1/l/|/!->i,
# 5/$->s, 4->a are the usual digit/letter swaps (A55IST, EL1M, PRECISI0N).
_SKEL = str.maketrans({"0": "o", "q": "o", "1": "i", "l": "i", "|": "i", "!": "i",
                       "5": "s", "$": "s", "4": "a", "w": "i"})


def _skel_token(tok: str) -> str:
    low = tok.lower()
    if not re.search(r"[a-z]", low):     # pure numbers ('15', '+1578') stay numbers
        return re.sub(r"[^a-z0-9]", "", low)
    return re.sub(r"[^a-z0-9]", "", low.replace("vv", "w").translate(_SKEL))


def _tokens(text: str) -> list:
    """[(norm, skel)] per OCR token. norm is exactly what _normalize gives, so
    segments print as before; skel is used only for scoring. A bracket glued to
    a word ('DOIN[ASSIST]') starts a new token."""
    out = []
    for tok in re.sub(r"(?<=\w)([\[(])", r" \1", str(text)).split():
        norm = re.sub(r"[^a-z0-9]", "", tok.lower())
        sk = _skel_token(tok)
        if norm or sk:
            out.append((norm, sk))
    return out


def skel_phrase(phrase: str) -> str:
    return " ".join(_skel_token(t) for t in _normalize(phrase).split())


def phrase_windows(toks, phrase_sk: str, threshold: float) -> list:
    """(score, i, j) for every run of n-1..n+1 tokens matching the phrase with
    spaces removed, so a merged 'RUNNERDOIN' or a split 'RUN NER DOIN' still
    scores as one popup (the plain n-token window misses both)."""
    n = max(1, len(phrase_sk.split()))
    target = phrase_sk.replace(" ", "")
    sks = [s for _, s in toks]
    out = []
    for i in range(len(sks)):
        for span in (n - 1, n, n + 1):
            if span >= 1 and i + span <= len(sks):
                score = fuzz.ratio(target, "".join(sks[i:i + span]))
                if score >= threshold:
                    out.append((score, i, i + span))
    return out


# Inside a chain a popup has to be gone this many times longer than usual before
# the same kind can count again. A new KIND never waits for this, so it only
# costs a repeat that lands right on the heels of the last one, and it is what
# keeps a long popup with a bad patch of reads from counting twice.
CHAIN_ABSENCE = 2


def _phrase_families(phrases: list) -> dict:
    """phrase -> the kind it counts as. Phrases one bad read apart ('ENEMY DOWN'
    / 'ENEMY DOWNED' in a taught game) share a kind, so a popup whose read
    wobbles between them is still one popup. Marathon's four stay separate."""
    fam = {}
    for ph in phrases:
        fam[ph] = next((fam[o] for o in fam
                        if fuzz.partial_ratio(ph, o) >= 80), ph)
    return fam


class PopupDetector:
    """Edge-triggered detection of the transient personal down/kill popup
    (e.g. 'RUNNER DOWN  +15 XP').

    A whole OCR'd frame is passed in per call. The popup lingers for a couple of
    seconds and re-OCRs every frame, so we fire only on the RISING EDGE — the
    first frame it appears — then re-arm once it's been absent for a few frames
    (debounce against OCR flicker).

    Popups also CHAIN: in a fast fight a new one lands before the last one
    fades, so the screen never goes blank. Counting only the total on screen
    lost those (down fades as an elim lands: still one popup, nothing fires).
    With `chain` on, each kind of popup keeps its own credit, so a kind that
    wasn't there a moment ago counts, and a kind that left and came back
    counts again. The same guards apply: a new popup must hold
    count_confirm_frames, a departed one must be gone absence_frames, and a
    same-kind return inside the cooldown is the same popup re-read.
    """

    def __init__(
        self,
        trigger_phrases: Optional[Iterable[str]] = None,
        phrase_match_threshold: int = 80,
        absence_frames: int = 2,
        require_xp_reward: bool = False,
        confirm_frames: int = 1,
        require_reward: bool = True,
        cooldown_seconds: float = 0.0,
        count_confirm_frames: int = 2,
        chain: bool = True,
    ):
        self.phrases = [_normalize(p) for p in (trigger_phrases or ["runner down"]) if p.strip()]
        self.threshold = phrase_match_threshold
        self.absence_frames = max(1, absence_frames)
        self.confirm_frames = max(1, confirm_frames)
        self.require_reward = require_reward
        # Minimum seconds between fires. With confirm_frames=1 a single popup
        # whose OCR flickers (clean, garbled, clean) could otherwise re-fire the
        # same kill; the cooldown collapses those into one.
        self.cooldown = max(0.0, cooldown_seconds)
        # A double kill shows TWO popups stacked in the same frame. Counting
        # beyond the first requires the higher count to persist this many
        # consecutive frames, so one popup ghost-reading as two can't double-fire.
        self.count_confirm_frames = max(1, count_confirm_frames)
        self._streak = 0        # consecutive matched frames
        self._fired = False     # already counted this appearance
        self._fired_count = 0   # popups already fired for this appearance
        self._count_streak = 0  # consecutive frames showing more than fired
        self._absent_count = absence_frames
        self._last_fire = -1e9
        self.chain = bool(chain)
        self._family = _phrase_families(self.phrases)
        self._last_fire_kind = {}   # kind -> when it last fired
        self._reset_chain()

    def _reset_chain(self) -> None:
        self._credit = {}       # kind -> popups on screen already accounted for
        self._over = {}         # kind -> consecutive frames above its credit
        self._short = {}        # kind -> consecutive frames below its credit
        self._rearmed = set()   # kinds whose credit was lowered this appearance
        self._wild = 0          # fired from a read too garbled to name a kind

    def _reward_present(self, raw: str) -> bool:
        """Real kill popups show a reward: '+15 XP', '+50', '+10 XP'. Loading /
        menu text does not. Checked on the RAW text (before '+' is stripped)."""
        t = raw.lower()
        return ("xp" in t) or (re.search(r"\+\s*\d", t) is not None)

    def _matches(self, lines: Iterable[str]) -> Optional[str]:
        blob = fold_ocr_tokens(_normalize(" ".join(lines)))   # DOIN scores as DOWN
        if not blob:
            return None
        for ph in self.phrases:
            if phrase_matches(ph, blob, self.threshold):
                return ph
        return None

    def _count_matches(self, lines: Iterable[str]) -> tuple[int, list[str], list[str]]:
        """(count, segments, kinds): how many SEPARATE trigger popups this frame shows,
        and each popup's own text span (so a stacked 'DOWN [ASSIST]' + 'DOWN'
        classify independently). Token-window fuzzy count, non-overlapping,
        best-score-first. Conservative: counting >1 needs clean token reads —
        presence (>=1) always falls back to the looser whole-blob match."""
        blob = _normalize(" ".join(lines))
        toks = blob.split()
        if not toks:
            return 0, [], []
        ftoks = [OCR_TOKEN_FIXES.get(t, t) for t in toks]   # score folded, slice original
        cands = []
        for ph in self.phrases:
            n = max(1, len(ph.split()))
            for i in range(0, len(toks) - n + 1):
                score = fuzz.ratio(ph, " ".join(ftoks[i:i + n]))
                if score >= max(self.threshold, 80):
                    cands.append((score, i, i + n, self._family[ph]))
        cands.sort(key=lambda c: -c[0])
        taken = []
        for score, s, e, kind in cands:
            if all(e <= ts or s >= te for _, ts, te, _k in taken):
                taken.append((score, s, e, kind))
        taken.sort(key=lambda c: c[1])
        segs = []
        for idx, (_, s, _e, _k) in enumerate(taken):
            end = taken[idx + 1][1] if idx + 1 < len(taken) else len(toks)
            segs.append(" ".join(toks[s:end]))
        return len(taken), segs, [k for *_, k in taken]

    def process_frame_all(self, lines: Iterable[str], now: float) -> list:
        """All kill events this frame — MULTIPLE when several popups are
        stacked (a real double kill shows two popups at once)."""
        lines = list(lines)
        raw = " ".join(lines).strip()
        present = self._matches(lines) is not None
        if present and self.require_reward and not self._reward_present(raw):
            present = False  # phrase present but no reward on screen -> not a kill

        if not present:
            self._absent_count += 1
            if self._absent_count >= self.absence_frames:
                self._streak = 0
                self._fired = False
                self._fired_count = 0
                self._count_streak = 0
                self._reset_chain()
            elif self.chain:
                self._expire_credits({}, "")
            return []

        count, segs, kinds = self._count_matches(lines)
        count = max(count, 1)
        if not segs:
            segs = [raw]

        self._streak += 1
        self._absent_count = 0
        events = []
        # first fire of this appearance (real popups linger; single-frame OCR
        # noise is rejected by confirm_frames)
        if (self._streak >= self.confirm_frames and not self._fired
                and now - self._last_fire >= self.cooldown):
            self._fired = True
            self._fired_count = 1
            self._last_fire = now
            events.append(KillEvent(
                timestamp=now,
                raw_line=raw if count == 1 else segs[0],
                killer="", victim="", is_self_kill=True))
            if kinds:
                self._credit[kinds[0]] = 1
                self._last_fire_kind[kinds[0]] = now
            else:
                self._wild = 1
        if self.chain:
            if self._fired:
                blob = fold_ocr_tokens(_normalize(raw))
                events += self._chain_events(segs, kinds, blob, now)
            return events
        # extra stacked popups (multi-kill): a count above what already fired
        # must persist count_confirm_frames before the extras count.
        if self._fired and count > self._fired_count:
            self._count_streak += 1
            if self._count_streak >= self.count_confirm_frames:
                for seg in segs[self._fired_count:count]:
                    events.append(KillEvent(
                        timestamp=now, raw_line=seg,
                        killer="", victim="", is_self_kill=True))
                self._fired_count = count
                self._count_streak = 0
        else:
            self._count_streak = 0
        return events

    def _chain_events(self, segs, kinds, blob: str, now: float) -> list:
        """Popups beyond the first of this appearance, tracked per kind."""
        by_kind = {}
        for seg, kind in zip(segs, kinds):
            by_kind.setdefault(kind, []).append(seg)
        # The first fire came off a garbled read. Whatever kind it turns out to
        # be, that popup is already counted.
        if self._wild and by_kind:
            kind = next((k for k in kinds if not self._credit.get(k)), None)
            if kind is not None:
                self._credit[kind] = 1
                self._last_fire_kind[kind] = self._last_fire
            self._wild = 0
        events = []
        for kind, ksegs in by_kind.items():
            have = self._credit.get(kind, 0)
            if len(ksegs) <= have:
                self._over[kind] = 0
                continue
            if ((not have or kind in self._rearmed) and
                    now - self._last_fire_kind.get(kind, -1e9) < self.cooldown):
                # Back this soon after firing: the popup we already counted,
                # read again after a few bad frames.
                self._credit[kind] = len(ksegs)
                self._over[kind] = 0
                continue
            self._over[kind] = self._over.get(kind, 0) + 1
            if self._over[kind] >= self.count_confirm_frames:
                events += [KillEvent(timestamp=now, raw_line=seg, killer="",
                                     victim="", is_self_kill=True)
                           for seg in ksegs[have:]]
                self._credit[kind] = len(ksegs)
                self._last_fire_kind[kind] = now
                self._over[kind] = 0
        for kind in list(self._over):
            if kind not in by_kind:
                self._over[kind] = 0
        # A frame with no clean read at all says nothing about which popups
        # left, so it never expires anything.
        if by_kind:
            self._expire_credits({k: len(v) for k, v in by_kind.items()}, blob)
        return events

    def _unread_text(self, blob: str) -> bool:
        """Is there text here beyond the popups we read and their rewards? A
        garbled popup looks exactly like this, and it has not gone anywhere."""
        toks = blob.split()
        used = set()
        for ph in self.phrases:
            n = max(1, len(ph.split()))
            for i in range(len(toks) - n + 1):
                if fuzz.ratio(ph, " ".join(toks[i:i + n])) >= max(self.threshold, 80):
                    used.update(range(i, i + n))
        left = "".join(re.sub(r"[^a-z]", "", t) for i, t in enumerate(toks)
                       if i not in used and t not in ("xp", "assist"))
        return len(left) >= 5

    def _expire_credits(self, on_screen: dict, blob: str) -> None:
        """Lower a kind's credit once its popup has been gone absence_frames."""
        for kind, have in list(self._credit.items()):
            seen = on_screen.get(kind, 0)
            if not seen and blob and any(
                    phrase_matches(ph, blob, self.threshold)
                    for ph in self.phrases if self._family[ph] == kind):
                seen = 1        # still there, just too fused to count cleanly
            if seen >= have:
                self._short[kind] = 0
                continue
            if blob and self._unread_text(blob):
                continue        # some popup is up there that we can't read
            self._short[kind] = self._short.get(kind, 0) + 1
            if self._short[kind] >= self.absence_frames * CHAIN_ABSENCE:
                self._credit[kind] = seen
                self._short[kind] = 0
                self._rearmed.add(kind)

    def process_frame(self, lines: Iterable[str], now: float) -> Optional[KillEvent]:
        """Single-event view of process_frame_all (kept for callers that only
        care whether a popup appeared, e.g. the overlay detector)."""
        events = self.process_frame_all(lines, now)
        return events[0] if events else None
