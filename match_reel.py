"""Per-match highlight reel — built automatically when the EXFILTRATED screen
appears, from the clips saved during that match.

Broadcast package:
  - Stat title card (kills, elims, damage, run time) fades in first.
  - PLAY OF THE GAME: the clip with the most kills leads the reel, with its
    own card (Overwatch-style). Ties go to the flashier tag.
  - Optional music bed: drop mp3/wav/m4a files in the music/ folder and one
    is mixed under the gameplay audio.
  - Optional announcer: a second "_announced" version with an offline-TTS
    voiceover of the stat line (video stream copied, audio-only re-encode).

Output is an iPad-friendly mp4 (h264+aac+faststart) in <session>/reels/.
"""

from __future__ import annotations

import os
import subprocess

from matchcard import (_font, _text_w, _gradient_text, BG, LINE, TEXT, MUTED,
                       ACCENT, ACCENT_LIGHT)


def _render_flags():
    """No console window AND below-normal priority so background ffmpeg work
    yields CPU to the game instead of competing with it (in-match frame drops)."""
    import subprocess
    import sys
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32":
        flags |= 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
    return flags


_ENCODER_CACHE = {}

# What ffmpeg prints when there is NO NVIDIA encoder on this PC at all: no
# NVIDIA driver, or a CUDA card without NVENC (GT 1030, MX-series, 930M; see
# _NVENC_NOT_SUPPORTED). Only these may switch a session to CPU. A PC with the
# NVIDIA driver installed but no NVIDIA card (CUDA_ERROR_NO_DEVICE) is
# deliberately NOT one of them: see _NVENC_GPU_PRESENT. Every other NVENC
# failure — a driver hiccup, all encoder sessions held by OBS, a timeout while
# the game loads the GPU — is TRANSIENT, and caching it would silently move
# Stan's reels onto libx264 for the rest of the night: the exact CPU contention
# that NVENC was turned on to remove (his in-match frame drops).
#
# The driver libraries failed to load: "Cannot load nvcuda.dll",
# "Cannot load nvEncodeAPI64.dll" (libcuda.so / libnvidia-encode.so elsewhere).
# Only a "Cannot load" that names one of THESE counts: a reel's stderr is the
# full ffmpeg log, which can also carry fontconfig's "Cannot load default config
# file" from the chyron's drawtext.
_NVENC_LIBS = ("nvcuda", "nvencodeapi", "libcuda", "libnvidia-encode")
# No usable device. ("No NVENC capable devices" / "Cannot init CUDA" are the
# older builds' wording.)
_NVENC_NO_DEVICE = ("no capable devices", "no nvenc capable devices",
                    "cannot init cuda")
# ...but ffmpeg ALSO prints "No capable devices found" when a GPU that exists
# fails to open: nvenc_check_device gives up on any cuCtxCreate or
# OpenEncodeSessionEx error, and the device loop then reports no capable devices.
# Those are precisely the transient cases: OBS holding the encoder sessions
# ("OpenEncodeSessionEx failed: out of memory (10)", or "incompatible client
# key (21)" on older drivers) and the game filling VRAM ("cuCtxCreate(...)
# failed -> CUDA_ERROR_OUT_OF_MEMORY"). Getting as far as a CUDA call or an
# encode session proves there IS an NVIDIA GPU, so any of these vetoes the
# missing-hardware verdict.
# That includes CUDA_ERROR_NO_DEVICE: on a PC with the driver but no NVIDIA card
# it is permanent, but a driver reset (TDR) after a game crash can report it for
# a moment on Stan's card too, and the cost of guessing wrong is lopsided.
_NVENC_GPU_PRESENT = ("openencodesessionex", "cuda_error_", "out of memory",
                      "incompatible client key")
# ...except when the encode session was refused because this GPU has no encoder.
# A CUDA card without NVENC (GT 1030, MX150/MX250, 930M) passes ffmpeg's
# compute-capability check, gets a CUDA context, and only then does the DRIVER
# answer OpenEncodeSessionEx with NV_ENC_ERR_UNSUPPORTED_DEVICE ("unsupported
# device (2)") or NV_ENC_ERR_NO_ENCODE_DEVICE ("no encode device (1)"). Those are
# capability answers, not a session limit or full VRAM, so that line is exempt
# from the veto above. ffmpeg's own "does not support NVENC" line is
# AV_LOG_VERBOSE, so the probe's -loglevel error never shows it. The number is
# part of the match: it is NVENC's status code, which pins the line to nvenc.c's
# error table. Any OTHER veto line in the same log still wins (a second GPU that
# has NVENC but whose sessions OBS holds is transient).
_NVENC_NOT_SUPPORTED = ("unsupported device (2)", "no encode device (1)")


def _nvenc_hardware_missing(r) -> bool:
    """True if a failed ffmpeg run says the NVIDIA hardware/driver isn't there.
    When in doubt, False: a wrong False costs one more failed attempt on a PC
    without NVIDIA, a wrong True costs Stan a night of CPU renders."""
    err = (getattr(r, "stderr", "") or "").lower()
    missing = False
    for line in err.splitlines():
        if any(s in line for s in _NVENC_NOT_SUPPORTED):
            missing = True
            continue
        if any(s in line for s in _NVENC_GPU_PRESENT):
            return False
        if "cannot load" in line and any(lib in line for lib in _NVENC_LIBS):
            missing = True
        elif any(s in line for s in _NVENC_NO_DEVICE):
            missing = True
    return missing


def _nvenc_probe_says_missing(ffmpeg: str) -> bool:
    """Encode ONE tiny frame with h264_nvenc. True only when that fails with a
    missing-hardware message. A probe that times out, can't launch, or fails for
    any other reason proves nothing, so it answers False (keep NVENC) and the
    encode ladder in build_match_reel copes as it always has."""
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error",
             "-f", "lavfi", "-i", "color=black:s=256x144:d=0.1",
             "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True, text=True, timeout=20,
            creationflags=_render_flags())
    except Exception:
        return False
    return r.returncode != 0 and _nvenc_hardware_missing(r)


def has_nvenc(ffmpeg: str) -> bool:
    """True if NVIDIA's hardware H.264 encoder is usable with this ffmpeg.

    Two steps. `-encoders` only says the encoder was COMPILED IN — the gyan.dev
    build the docs link lists h264_nvenc on every PC, NVIDIA or not, so on AMD,
    Intel and GPU-less machines every reel used to fail twice on NVENC and print
    three alarming lines before rendering on CPU. So when it is listed, a
    one-frame probe asks the driver; only a clear missing-hardware answer turns
    it off (see _nvenc_hardware_missing). Cached per ffmpeg path."""
    if ffmpeg in _ENCODER_CACHE:
        return _ENCODER_CACHE[ffmpeg]
    ok = False
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=20,
                           creationflags=_render_flags())
        ok = "h264_nvenc" in (r.stdout or "")
    except Exception:
        ok = False
    if ok and _nvenc_probe_says_missing(ffmpeg):
        print("  [reel] no NVIDIA encoder on this PC - reels render on CPU")
        ok = False
    _ENCODER_CACHE[ffmpeg] = ok
    return ok


def video_encoder_args(cfg, ffmpeg: str) -> list:
    """ffmpeg -c:v arguments for reel/Shorts renders.

    Defaults to NVIDIA's hardware encoder when available. Reasoning specific to
    Stan's rig: Marathon is CPU-heavy, and his FIRST round of frame drops was
    fixed by dropping render ffmpeg to below-normal priority — direct evidence
    that CPU contention was what hurt his frames. libx264 at 4K pegs every core
    (and spins the fans up). NVENC is fixed-function silicon separate from the
    shader cores the game uses, so it moves the work off the contended resource.

    Costs a few hundred MB of VRAM for the encoder session, which is why this is
    switchable — VRAM is the tight resource on a 16 GB card running the game,
    OBS and Discord. render_encoder: auto | nvenc | cpu."""
    want = str((cfg or {}).get("render_encoder", "auto")).lower()
    if want == "cpu":
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]
    if want in ("nvenc", "auto") and has_nvenc(ffmpeg):
        # cq 21 ~ visually matches crf 21; p4 is the balanced preset.
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr",
                "-cq", "21", "-b:v", "0"]
    if want == "nvenc":
        print("  [reel] render_encoder: nvenc requested but no NVIDIA encoder is "
              "usable with this ffmpeg — falling back to CPU")
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]


def nvenc_legacy_args() -> list:
    """NVENC with pre-SDK-10 argument names.

    The p1..p7 presets and `-rc vbr -cq` only exist on newer ffmpeg/nvenc builds.
    An older build lists h264_nvenc in -encoders (so has_nvenc() says yes) and
    then fails at encode time with "Preset p4 not found" or an invalid -rc value.
    That is exactly what happened on Stan's 2026-08-08 session: every reel fell
    back to CPU, so the whole point of hardware encoding was silently lost."""
    return ["-c:v", "h264_nvenc", "-preset", "hq", "-cq", "21"]


def cpu_encoder_args() -> list:
    """The software fallback, for retrying a render that NVENC refused."""
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]


def _why_encode_failed(r) -> str:
    """The useful line out of ffmpeg's stderr. Without this the log said only
    'hardware encode failed', which is a dead end — it takes another whole
    session to learn anything."""
    err = (getattr(r, "stderr", "") or "").strip().splitlines()
    for line in reversed(err):
        low = line.lower()
        if any(k in low for k in ("nvenc", "preset", "cuda", "driver", "invalid",
                                  "not found", "no capable", "error")):
            return line.strip()
    return err[-1].strip() if err else "(ffmpeg said nothing)"


def _hex_to_ff(c) -> str:
    """(r,g,b) or '#rrggbb' -> ffmpeg's 0xRRGGBB colour literal."""
    r, g, b = _rgb(c)
    return f"0x{r:02x}{g:02x}{b:02x}"


def _rgb(c):
    """Accept an (r,g,b) tuple or a '#rrggbb' string -> (r,g,b) tuple."""
    if isinstance(c, str) and c.startswith("#") and len(c) == 7:
        return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))
    return tuple(c)


def _lighten(c, f=0.45):
    return tuple(int(c[i] + (255 - c[i]) * f) for i in range(3))

CARD_SECONDS = 2.8

# Fit ANY frame shape into 1920x1080 without distorting it. A plain
# scale=1920:1080 squashed ultrawide (21:9, 32:9) clips sideways in every match,
# session and Play of the Night reel; this scales to fit and pads the rest
# black. A 16:9 source (Stan's 4K, 1440p, 1080p) scales to exactly 1920x1080 and
# the pad adds nothing, so every segment still ends at 1920x1080 — which xfade
# and concat both require.
# No force_divisible_by: that option needs ffmpeg 4.3+, and imageio-ffmpeg 0.4.x
# ships 4.2.2, where it would fail EVERY reel. pad already snaps an odd scaled
# size to the chroma grid (tested: 3456x2234 -> 1671x1080 -> padded 1920x1080).
_FIT_1080 = ("scale=1920:1080:force_original_aspect_ratio=decrease,"
             "pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=black")
MUSIC_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")

# flashier tags win Play of the Game ties
TAG_PRIORITY = ("finisher", "precision", "down", "kill", "assist", "manual")


def _run(cmd) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          creationflags=_render_flags())


def _build_card(out_png: str, title: str, kills, kills_label: str,
                sub_lines: list[str], wordmark_path: str = "",
                theme: dict | None = None) -> bool:
    """1920x1080 stat card in the match-card style. theme (from the game
    profile) overrides the Marathon palette + brand text."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("  [reel] Pillow not installed — no stat cards. "
              "Run: .venv\\Scripts\\python -m pip install pillow")
        return False
    try:
        th = theme or {}
        bg, accent = _rgb(th.get("bg", BG)), _rgb(th.get("accent", ACCENT))
        text, muted = _rgb(th.get("text", TEXT)), _rgb(th.get("muted", MUTED))
        line_c = _rgb(th.get("line", LINE))
        # gradient top colour: a themed accent gets a lightened variant; the
        # default WITNESS accent uses the exact dashboard accent-light.
        accent_light = _lighten(accent) if th.get("accent") else ACCENT_LIGHT
        brand = str(th.get("display_name") or "WITNESS").upper()

        W, H = 1920, 1080
        img = Image.new("RGB", (W, H), bg)
        d = ImageDraw.Draw(img)
        pad = 110

        d.rectangle([0, 0, W, 10], fill=accent)
        d.rectangle([0, H - 10, W, H], fill=accent)

        y = pad
        # a themed game gets its name as the brand; the wordmark image is
        # Marathon's and only used when the brand IS Marathon
        if brand == "WITNESS" and wordmark_path and os.path.exists(wordmark_path):
            try:
                wm = Image.open(wordmark_path).convert("RGBA")
                scale = 64 / wm.height
                wm = wm.resize((int(wm.width * scale), 64), Image.LANCZOS)
                img.paste(wm, (pad, y), wm)
            except Exception:
                d.text((pad, y), brand, font=_font("black", 56), fill=accent)
        else:
            d.text((pad, y), brand, font=_font("black", 56), fill=accent)

        d.text((pad, y + 110), title, font=_font("black", 110), fill=text)

        kf = _font("black", 380)
        ks = str(kills)
        _gradient_text(img, (pad - 10, 360), ks, kf, accent_light, accent)
        d.text((pad + _text_w(d, ks, kf) + 40, 640), kills_label,
               font=_font("bold", 64), fill=text)

        ly = 880
        for line in sub_lines[:2]:
            d.text((pad, ly), line, font=_font("mono", 40), fill=muted)
            ly += 58

        d.line([pad, 840, W - pad, 840], fill=line_c, width=2)
        img.save(out_png)
        return True
    except Exception as e:
        print(f"  [reel] card failed: {e}")
        return False


def _save_time(path: str):
    """Seconds-of-day parsed from the clip filename's HH-MM-SS suffix
    (e.g. '003_kill_21-36-32.mkv'), or None."""
    import re
    m = re.search(r"(\d{2})-(\d{2})-(\d{2})\.\w+$", os.path.basename(path))
    if not m:
        return None
    h, mi, s = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s


def clip_epoch(path: str) -> float:
    """Absolute time a clip was saved, for ordering reels chronologically.

    Prefers the sidecar's saved_epoch (exact), then the file's mtime, then the
    HH-MM-SS in the filename. Filename order is NOT usable: clips are named
    <killcount>_<tag>_<time>, and since assists no longer bump the kill counter
    several clips share a prefix — so a plain sort put '013_assist_22-02' before
    '013_down_21-48' ("assist" < "down"). That is the jarring cut back to an
    earlier moment mid-reel."""
    epoch, _kills = _load_sidecar(path)
    if epoch > 0:
        return float(epoch)
    try:
        return float(os.path.getmtime(path))
    except OSError:
        pass
    secs = _save_time(path)
    return float(secs) if secs is not None else 0.0


def sort_chronologically(clips):
    """Order clips oldest-first. Accepts paths or reel dicts with a 'path'."""
    def key(c):
        return clip_epoch(c["path"] if isinstance(c, dict) else c)
    return sorted(clips, key=key)


def sidecar_victim(clip_path: str) -> str:
    """The gamertag this clip's kill belonged to, or '' if none was read.
    Kept separate from _load_sidecar so its 2-tuple contract stays intact."""
    import json
    try:
        with open(clip_path + ".json", encoding="utf-8") as f:
            return str(json.load(f).get("victim") or "").strip()
    except Exception:
        return ""


def write_kill_sidecar(clip_path: str, saved_epoch: float, kills: list,
                       victim: str = "") -> None:
    """Record WHEN the kills inside a clip happened: <clip>.json with the save
    moment and each kill's wall-clock epoch (+ whether it was a manual +1).
    Reels use this to cut straight to the action instead of playing the whole
    30s buffer. Best-effort — a reel without a sidecar just isn't trimmed."""
    import json
    try:
        with open(clip_path + ".json", "w", encoding="utf-8") as f:
            json.dump({"saved_epoch": float(saved_epoch),
                       "victim": str(victim or ""),
                       "kills": [{"epoch": float(k.get("epoch", 0)),
                                  "manual": bool(k.get("manual", False))}
                                 for k in (kills or []) if k.get("epoch")]}, f)
    except OSError:
        pass


def _load_sidecar(clip_path: str):
    import json
    try:
        with open(clip_path + ".json", encoding="utf-8") as f:
            d = json.load(f)
        return float(d.get("saved_epoch", 0)), list(d.get("kills", []))
    except Exception:
        return 0.0, []


def _trim_start(dur, offsets_from_end, preroll: float,
                min_len: float = 6.0) -> float:
    """In-point (seconds) that starts a clip ~preroll before its EARLIEST kill.
    0.0 = don't trim. offsets_from_end: seconds between each kill and the end
    of the clip (save moment)."""
    if not dur or not offsets_from_end:
        return 0.0
    sane = [o for o in offsets_from_end if 0 <= o <= dur + 30]
    if not sane:
        return 0.0
    start = dur - max(sane) - preroll
    start = min(start, dur - min_len)   # never leave less than min_len
    if start < 1.0:                     # not worth a cut
        return 0.0
    return round(start, 2)


def preroll_for(clip: dict, preroll: float, manual_preroll: float,
                context_preroll: float, is_manual: bool = False) -> float:
    """How much lead-in this clip keeps before its first kill.

    A single ordinary kill gets the LONGEST lead-in, because with one kill the
    interesting part is the approach — the situation unfolding. A multikill needs
    less setup: the action is the content, and a long ramp just delays it.

    From Joe's review of a real reel: "for a kill montage it's a bit chaotic,
    like someone telling you something with no context... I personally like to
    watch the situation unfold if they're just normal kills. A short kill clip is
    cool but for tactical play I think a bit of a longer clip with more gameplay
    works better." The footage was always there — OBS saves ~30s and we were
    throwing away 17 of them on single kills."""
    if is_manual:
        return manual_preroll          # the press lands well after the kill
    return context_preroll if int(clip.get("kills", 1) or 1) <= 1 else preroll


def clip_trim_start(clip: dict, dur, ffmpeg, preroll: float = 8.0,
                    manual_preroll: float = 18.0,
                    context_preroll: float = 16.0) -> float:
    """Trim in-point for a reel clip from its sidecar (plus the sidecars of any
    clips merged into it by drop_overlapping). Manual +1 kills get a longer
    preroll — the button press lands well after the actual kill — and a lone
    ordinary kill gets a longer one too, so the setup is visible."""
    saved, kills = _load_sidecar(clip.get("path", ""))
    if not saved:
        return 0.0
    for fp in clip.get("_folded_paths", []) or []:
        _s, more = _load_sidecar(fp)
        kills += more
    if not kills:
        return 0.0
    offsets = [saved - k.get("epoch", 0) for k in kills]
    pre = preroll_for(clip, preroll, manual_preroll, context_preroll,
                      is_manual=any(k.get("manual") for k in kills))
    return _trim_start(dur, offsets, pre)


def drop_overlapping(clips, ffmpeg) -> list[dict]:
    """Merge consecutive clips whose Replay-Buffer footage overlaps.

    Every clip is a save of the last ~30s, so two saves a few seconds apart
    are mostly the SAME footage — in a reel that plays as duplicates ('the
    clip ends, then the end shows again later'). When the gap between save
    times is smaller than the later clip's length, the later clip contains
    everything the earlier one had: drop the earlier clip and credit its
    kills to the survivor. Clips without a parseable time are kept as-is."""
    clips = list(clips)
    if len(clips) < 2:
        return clips
    out = []
    i = 0
    while i < len(clips):
        cur = clips[i]
        t_cur = _save_time(cur.get("path", ""))
        merged = dict(cur)
        j = i + 1
        while j < len(clips):
            nxt = clips[j]
            t_nxt = _save_time(nxt.get("path", ""))
            if t_cur is None or t_nxt is None:
                break
            gap = t_nxt - t_cur
            dur = probe_duration(nxt["path"], ffmpeg) or 30.0
            if not (0 <= gap < dur - 3):
                break
            # nxt's buffer covers `merged` — fold it in and advance
            print(f"  [reel] overlap: {os.path.basename(merged['path'])} is inside "
                  f"{os.path.basename(nxt['path'])} (gap {gap:.0f}s) — merged")
            folded = dict(nxt)
            folded["kills"] = int(merged.get("kills", 1)) + int(nxt.get("kills", 1))
            tags = [t for t in (merged.get("tag", ""), nxt.get("tag", "")) if t]
            folded["tag"] = "+".join(dict.fromkeys("+".join(tags).split("+")))
            # keep the swallowed clip's path so its kill-timing sidecar still
            # informs the survivor's trim point
            folded["_folded_paths"] = (merged.get("_folded_paths", [])
                                       + [merged["path"]])
            merged = folded
            t_cur = t_nxt
            j += 1
        out.append(merged)
        i = j if j > i + 1 else i + 1
    return out


def chain_overlapping(clips, ffmpeg, lead: float = 0.5,
                      min_new: float = 1.0) -> list[dict]:
    """Keep EVERY clip, but start each one where the clip before it ends.

    drop_overlapping's premise was wrong for reels. Each clip is the LAST ~30s
    before its save, so a later save does not contain the earlier one: it covers
    [save2-30, save2], and everything in [save1-30, save2-30) exists only in the
    earlier clip. Dropping the earlier clip threw that footage away, and with it
    the first kills of every fight. On 2026-08-08 four saves of one fight
    (22:07:07, :27, :40, :51) chained into a single clip covering 22:07:21-:51;
    the kills in the first two saves were nowhere in the reel. Stan: "i know its
    missing a good amount of kills".

    Here the later clip gets ss_min = (its length - gap) - lead: the second at
    which its footage passes the earlier save, minus `lead` so the 0.5s video
    crossfade blends the same moment instead of skipping it. The fight plays
    straight through with no repeat. A later clip that would add under `min_new`
    seconds is dropped and its kills credited to the clip before it (that clip
    already shows nearly all of its footage).

    Clips in one fight share a "_chain" id so Play of the Game can treat the
    fight as one play. Clips without a parseable save time are kept as-is."""
    clips = [dict(c) for c in clips]
    for c in clips:
        c.pop("ss_min", None)              # idempotent: recompute from scratch
        c.pop("_chain", None)
    out = []
    chain = 0
    for c in clips:
        prev = out[-1] if out else None
        t_prev = _save_time(prev.get("path", "")) if prev else None
        t_cur = _save_time(c.get("path", ""))
        if prev is not None and t_prev is not None and t_cur is not None:
            gap = t_cur - t_prev
            dur = probe_duration(c["path"], ffmpeg) or 30.0
            if 0 <= gap < dur - 3:
                start = max(0.0, dur - gap - lead)
                prev.setdefault("_chain", chain)
                c["_chain"] = prev["_chain"]
                if dur - start < min_new:
                    print(f"  [reel] overlap: {os.path.basename(c['path'])} adds "
                          f"<{min_new:.0f}s new footage — credited to "
                          f"{os.path.basename(prev['path'])}")
                    prev["kills"] = int(prev.get("kills", 1)) + int(c.get("kills", 1))
                    tags = [t for t in (prev.get("tag", ""), c.get("tag", "")) if t]
                    prev["tag"] = "+".join(dict.fromkeys("+".join(tags).split("+")))
                    prev["_folded_paths"] = (prev.get("_folded_paths", [])
                                             + [c["path"]])
                    continue
                c["ss_min"] = round(start, 2)
                print(f"  [reel] overlap: {os.path.basename(c['path'])} continues "
                      f"{os.path.basename(prev['path'])} (gap {gap:.0f}s) — "
                      f"starts at {start:.1f}s")
            else:
                chain += 1
        else:
            chain += 1
        out.append(c)
    return out


def _chain_view(clips: list[dict], c: dict) -> dict:
    """A clip as Play of the Game should see it: the whole fight when it is part
    of a chain (kills, downs and tags summed across the chain's clips)."""
    cid = c.get("_chain")
    members = [m for m in clips if cid is not None and m.get("_chain") == cid]
    if len(members) < 2:
        return c
    tags = "+".join(m.get("tag", "") for m in members if m.get("tag"))
    view = dict(c)
    view["tag"] = "+".join(dict.fromkeys(t for t in tags.split("+") if t))
    view["kills"] = sum(int(m.get("kills", 1) or 0) for m in members)
    view["downs"] = sum(int(m["downs"]) if m.get("downs") is not None
                        else sum(1 for t in str(m.get("tag", "")).split("+") if t == "down")
                        for m in members)
    return view


def _normalize_clips(clips) -> list[dict]:
    """Accept plain paths or {path, kills, tag, ...} dicts.

    COPIES the dict rather than rebuilding it from three known keys. Rebuilding
    silently discarded anything else the caller had set — which is how the clip
    editor's explicit ss/to trim points vanished on the way in, so a hand-trimmed
    export rendered every clip in full."""
    out = []
    for c in clips:
        if isinstance(c, dict):
            d = dict(c)
            d["kills"] = int(c.get("kills", 1))
            d["tag"] = c.get("tag", "kill")
            out.append(d)
        else:
            out.append({"path": c, "kills": 1, "tag": "kill"})
    return [c for c in out if os.path.exists(c["path"])]


def _tag_rank(tag: str) -> int:
    for i, t in enumerate(TAG_PRIORITY):
        if t in tag:
            return i
    return len(TAG_PRIORITY)


# A SAVE CLIP press competes as if it were a one-kill clip. It is the only signal
# in the whole app that comes from a human deciding "that was good" rather than
# from OCR, so it shouldn't rank below a routine down — but a genuine multikill
# should still beat it.
MANUAL_POTG_WEIGHT = 1


def _tags(tag: str) -> list:
    return [t for t in str(tag or "").split("+") if t]


def _is_manual(tag: str) -> bool:
    """True for a bare SAVE CLIP save — a kept moment with no detected kill.
    Matched EXACTLY, not as a substring, so 'manual_kill' (a +1 KILL press, which
    already counts as a real down) doesn't get its count inflated."""
    return "manual" in _tags(tag)


def human_flagged(tag: str) -> bool:
    """True when YOU marked this moment: SAVE CLIP or +1 KILL. Both are a person
    saying "that was good", which no OCR signal can express — so both win ties
    against a clip the app merely happened to catch."""
    return bool({"manual", "manual_kill"} & set(_tags(tag)))


def potg_score(clip: dict) -> tuple:
    """Ranking key for Play of the Game/Night, best last.

    Distinct downs lead deliberately. Scoring on the composite kill number let a
    single runner downed AND finished (down + elim + finisher popups) outrank
    genuinely downing two different people, because it racked up more scoring
    events off one enemy. What actually looks like a play is how many people you
    took out — Stan: "i downed a guy, then flipped around and downed another.
    That should probably be play of the night".

    A manual save is scored as one kill and wins ties against routine clips.
    NOTE this lives here and NOT in the clip's kills/downs fields: a SAVE CLIP is
    still worth zero in the stats, and must never inflate a kill count."""
    tag = str(clip.get("tag", ""))
    downs = clip.get("downs")
    if downs is None:
        downs = sum(1 for t in tag.split("+") if t == "down")
    kills = int(clip.get("kills", 1) or 0)
    # Only a BARE manual save needs the weight — a +1 press already carries a
    # real down, and boosting it would count the same moment twice.
    if _is_manual(tag):
        downs = max(downs, MANUAL_POTG_WEIGHT)
        kills = max(kills, MANUAL_POTG_WEIGHT)
    # The human-flagged bit sits AFTER kills: it breaks ties in a deliberate
    # pick's favour but can never beat a clip with more actual enemies in it.
    return (downs, kills, 1 if human_flagged(tag) else 0, -_tag_rank(tag))


def pick_potg(clips: list[dict]):
    """The best clip of the set, or None if there's nothing to choose between.

    A fight split across chained clips (chain_overlapping) is scored as one
    play, and the FIRST clip of the winning chain is returned so the fight
    plays from its start."""
    if len(clips) < 2:
        return None
    best = max(enumerate(clips),
               key=lambda ic: potg_score(_chain_view(clips, ic[1])) + (ic[0],))[1]
    cid = best.get("_chain")
    if cid is not None:
        for c in clips:
            if c.get("_chain") == cid:
                return c
    return best


def potg_members(clips: list[dict], potg) -> list[dict]:
    """The clips that make up the Play of the Game: its whole chain, in order."""
    if potg is None:
        return []
    cid = potg.get("_chain")
    if cid is None:
        return [potg]
    return [c for c in clips if c.get("_chain") == cid]


def find_music(music_dir: str) -> str:
    """A random music file from the folder — drop several in music/ and each
    reel gets a different soundtrack."""
    tracks = list_music(music_dir)
    if not tracks:
        return ""
    import random
    return random.choice(tracks)


def list_music(music_dir: str) -> list[str]:
    if not os.path.isdir(music_dir):
        return []
    return [os.path.join(music_dir, f) for f in sorted(os.listdir(music_dir))
            if f.lower().endswith(MUSIC_EXTS)]


def _ffprobe_path(ffmpeg: str) -> str:
    """ffprobe ships next to ffmpeg."""
    d, base = os.path.split(ffmpeg)
    probe = base.replace("ffmpeg", "ffprobe") if "ffmpeg" in base else "ffprobe"
    return os.path.join(d, probe) if d else probe


def probe_duration(path: str, ffmpeg: str):
    """Media duration in seconds, or None."""
    try:
        r = _run([_ffprobe_path(ffmpeg), "-v", "error", "-show_entries",
                  "format=duration", "-of", "csv=p=0", path])
        return float(r.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        pass
    # ffprobe.exe missing — the classic setup has only ffmpeg.exe copied out
    # of the zip, and that raised WinError 2 here and killed the whole reel.
    # ffmpeg itself prints the duration when asked to open the file.
    try:
        import re
        r = _run([ffmpeg, "-hide_banner", "-i", path])
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if m:
            return (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                    + float(m.group(3)))
    except OSError:
        pass
    return None


def _music_inputs_and_chain(tracks: list[str], total: float, vol: float,
                            ffmpeg: str, first_input_index: int):
    """Build the soundtrack: random start points into each track, up to three
    tracks crossfaded across the reel, faded in over the intro card and out at
    the end. Returns (extra_cmd_args, [filter_chains]) producing [mus]."""
    import random

    XF = 2.0          # crossfade seconds between tracks
    k = 1 if total <= 150 else min(3, len(tracks))
    chosen = random.sample(tracks, k)
    seg = total / k + XF + 2  # overlap + tail headroom per segment

    args, chains, labels = [], [], []
    idx = first_input_index
    for j, t in enumerate(chosen):
        dur = probe_duration(t, ffmpeg) or 0
        # Start somewhere interesting, not the intro — but leave room to play
        # a full segment before the track loops back around.
        max_off = max(0.0, dur - seg - 4)
        off = random.uniform(min(10.0, max_off), max_off) if max_off > 0 else 0.0
        args += ["-stream_loop", "-1", "-ss", f"{off:.2f}", "-t", f"{seg:.2f}", "-i", t]
        chains.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                      f"volume={vol}[m{j}]")
        labels.append(f"[m{j}]")
        idx += 1

    cur = labels[0]
    for j in range(1, k):
        nxt = f"[mx{j}]"
        chains.append(f"{cur}{labels[j]}acrossfade=d={XF}{nxt}")
        cur = nxt

    fade_out_at = max(0.0, total - 2.5)
    chains.append(f"{cur}afade=t=in:d=1.5,afade=t=out:st={fade_out_at:.2f}:d=2.5[mus]")
    return args, chains


def build_match_reel(clips, out_path: str, ffmpeg: str,
                     title: str, kills: int, sub_lines: list[str],
                     wordmark_path: str = "", music_path: str = "",
                     music_volume: float = 0.08,
                     music_tracks: list[str] | None = None,
                     transitions: bool = True, chyrons: bool = True,
                     theme: dict | None = None, tight_cuts: bool = True,
                     preroll: float = 8.0, manual_preroll: float = 18.0,
                     context_preroll: float = 16.0,
                     render_encoder: str = "auto",
                     dedupe: bool = True,
                     potg_enabled: bool = True) -> bool:
    """Title card [+ POTG card] + clips [+ music bed] -> one mp4.

    music_volume is 0-1 (0.08 = quiet bed under the game audio).
    music_tracks: pass the whole music library — the soundtrack starts at a
    random point in a random track, fades in/out, and long reels rotate
    through up to three tracks with crossfades. music_path (single file) is
    the legacy fallback.

    potg_enabled=False keeps the clips in the order given: no Play of the Game
    pick, no best-clip-first reorder, no POTG card or chyron label. That is what
    a hand-picked export needs — the person chose the order."""
    # The caller's list, untouched. The fallback re-renders below start again
    # from THIS, not from the reordered list: handing them the POTG-first list
    # let a tie pick a different "best" clip on retry and renumbered the kills.
    clips_in = list(clips)
    clips = _normalize_clips(clips_in)
    # dedupe=False for a hand-picked export: the person chose every clip and
    # its trim. Automatic reels CHAIN overlapping saves (each later clip starts
    # where the one before it ends) rather than dropping any: back-to-back
    # buffer saves would otherwise play the same seconds twice, and dropping
    # the earlier save lost the start of every fight.
    if dedupe:
        clips = chain_overlapping(clips, ffmpeg)
    if not clips:
        print("  [reel] no clips on disk to build a reel from")
        return False
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    for i, c in enumerate(clips):        # kill numbers in match order,
        c["n"] = i + 1                   # assigned before the POTG reorder
    potg = pick_potg(clips) if potg_enabled else None
    if potg is not None:
        # The whole fight leads the reel, not just one slice of it.
        lead = potg_members(clips, potg)
        clips = lead + [c for c in clips if not any(c is m for m in lead)]
        potg_card = _chain_view(lead, potg) if len(lead) > 1 else potg

    stem = os.path.splitext(out_path)[0]
    cards = []  # (png_path, ok)
    title_png = stem + "_card.png"
    potg_png = stem + "_potg.png"
    end_png = stem + "_end.png"
    # Everything from the first card PNG to the last encode attempt is inside
    # try/finally. The cleanup used to sit after the encode, so a raised _run
    # (no ffmpeg: WinError 2) left _card/_potg/_end PNGs in the session and
    # reels folders on every failed recap.
    try:
        if _build_card(title_png, title, kills, "KILLS", sub_lines, wordmark_path,
                       theme=theme):
            cards.append(title_png)
        have_potg_card = False
        if potg is not None:
            tag_txt = potg_card["tag"].replace("+", " + ").replace("_", " ").upper()
            if _build_card(potg_png, "PLAY OF THE GAME", potg_card["kills"],
                           "KILL" + ("S" if potg_card["kills"] != 1 else ""),
                           [tag_txt], wordmark_path, theme=theme):
                have_potg_card = True

        n_cards = len(cards) + (1 if have_potg_card else 0)
        if n_cards:
            print(f"  [reel] {n_cards} title/POTG card(s) built")
        else:
            print("  [reel] NO cards built (Pillow missing?) — reel will be clips only. "
                  "Run: .venv\\Scripts\\python -m pip install pillow")

        # End card ("GG") closes the reel.
        brand = str((theme or {}).get("display_name") or "WITNESS").upper()
        have_end_card = _build_card(end_png, brand, "GG", "",
                                    ["WITNESSED."], wordmark_path,
                                    theme=theme)
        END_SECONDS = 2.4

        # Segment order: title card -> (POTG card -> POTG clip) -> clips -> end card.
        segments = []  # {kind, path, dur, label}
        if cards:
            segments.append({"kind": "card", "path": title_png, "dur": CARD_SECONDS})
        if potg is not None and have_potg_card:
            segments.append({"kind": "card", "path": potg_png, "dur": CARD_SECONDS})
        for c in clips:
            tag_txt = c["tag"].replace("+", " + ").replace("_", " ").upper()
            label = (f"PLAY OF THE GAME - {tag_txt}" if c is potg
                     else f"KILL {c.get('n', '?')} - {tag_txt}")
            dur = probe_duration(c["path"], ffmpeg)
            if "ss" in c or "to" in c:
                # EXPLICIT trim points, from the clip editor — a person chose these,
                # so they override the automatic tight cut entirely. Handled here
                # rather than in the filter graph: `dur` is what every xfade offset
                # below is computed from, so setting it correctly is all that's
                # needed and the fragile parts stay untouched.
                ss = max(0.0, float(c.get("ss") or 0.0))
                if dur:
                    end = float(c["to"]) if c.get("to") else float(dur)
                    end = max(ss + 1.0, min(end, float(dur)))   # never invert or overrun
                    ss = min(ss, end - 1.0)
                    dur = end - ss
                    print(f"  [reel] manual cut: {os.path.basename(c['path'])} "
                          f"{ss:.1f}s -> {end:.1f}s")
                ss = round(ss, 3)
            else:
                # Tight cuts: start ~preroll before the earliest kill instead of
                # playing the whole 30s buffer (kill timing from the clip's sidecar).
                ss = (clip_trim_start(c, dur, ffmpeg, preroll, manual_preroll,
                                      context_preroll)
                      if tight_cuts else 0.0)
                # A chained clip starts no earlier than where the clip before
                # it ended (chain_overlapping), even with tight cuts off.
                if c.get("ss_min") and dur:
                    ss = min(max(ss, float(c["ss_min"])), max(0.0, dur - 1.0))
            if ss and dur and "ss" not in c and "to" not in c:
                print(f"  [reel] tight cut: {os.path.basename(c['path'])} "
                      f"starts at {ss:.0f}s (was {dur:.0f}s long)")
                dur = dur - ss
            segments.append({"kind": "clip", "path": c["path"], "ss": ss,
                             "dur": dur, "label": label,
                             "cut": "ss" in c or "to" in c})
        if have_end_card:
            segments.append({"kind": "card", "path": end_png, "dur": END_SECONDS})

        # Broadcast chyron ("KILL 3 - PRECISION") on each clip, if this ffmpeg
        # build has drawtext.
        import shorts as _shorts
        font = _shorts._find_font()
        use_chyrons = bool(chyrons and font and _shorts._has_drawtext(ffmpeg))

        # Eased alpha, not linear. The old ramp was a piecewise-linear if() chain,
        # which is what Joe meant by "text is a bit choppy" — a straight-line fade
        # reads as mechanical. smoothstep (p*p*(3-2p)) starts and ends gently.
        def _ease(t0: float, t1: float, hold: float, fade: float) -> str:
            pin = f"((t-{t0})/{fade})"
            pout = f"(({t1}-t)/{fade})"
            return (f"'if(lt(t,{t0}),0,"
                    f"if(lt(t,{t0 + fade}),{pin}*{pin}*(3-2*{pin}),"
                    f"if(lt(t,{hold}),1,"
                    f"if(lt(t,{t1}),{pout}*{pout}*(3-2*{pout}),0))))'")

        _A = _ease(0.35, 4.9, 4.2, 0.55)

        def _chyron(label: str) -> str:
            """Lower-third naming WHO you downed.

            Two drawtext filters, no extra inputs — the plate is drawn by the name's
            own box=1, so it shares the animated alpha and fades with the text. A
            drawbox would have had to hard-cut, which is the choppiness we're fixing.

            `label` is a gamertag. It used to be "KILL #3 - PRECISION", which the
            title card three seconds earlier already said; the name is the one thing
            a viewer can't get any other way. No name read -> no chyron at all,
            rather than falling back to bookkeeping."""
            ff = font.replace(":", r"\:")
            name = label.replace("'", "").replace(":", r"\:").replace("%", "")
            accent = _hex_to_ff(ACCENT_LIGHT)
            # Name + its plate. boxborderw pads the plate around the glyphs; the
            # mockup sat the name low, so the top pad is larger than the bottom.
            out = (f",drawtext=fontfile='{ff}':text='{name}':fontsize=62:"
                   f"fontcolor=white:box=1:boxcolor=0x0a0a10@0.78:boxborderw=26:"
                   f"x=76:y=h-150:alpha={_A}")
            # Small accent label above it, tying the reel to the dashboard palette.
            out += (f",drawtext=fontfile='{ff}':text='DOWNED':fontsize=26:"
                    f"fontcolor={accent}:box=1:boxcolor=0x0a0a10@0.78:boxborderw=12:"
                    f"x=78:y=h-192:alpha={_A}")
            return out

        cmd = [ffmpeg, "-y"]
        for seg in segments:
            if seg["kind"] == "card":
                cmd += ["-loop", "1", "-framerate", "60", "-t", str(seg["dur"]), "-i", seg["path"],
                        "-f", "lavfi", "-t", str(seg["dur"]), "-i", "anullsrc=r=48000:cl=stereo"]
            elif seg.get("ss") or seg.get("cut"):
                # "cut" and not just a start: a hand trim that only sets OUT
                # begins at 0, and used to go in whole. Its sound then ran on
                # under the next clip, and with transitions off the trim did
                # nothing at all.
                # -t pins the segment to EXACTLY the duration the xfade offsets
                # below were computed from (full - ss). Without it, input seeking
                # can land a little off that mark and every later transition drifts,
                # which reads as clips cutting early / jumping.
                trim = ["-ss", f"{seg['ss']:.3f}"]
                if seg.get("dur"):
                    trim += ["-t", f"{seg['dur']:.3f}"]
                cmd += trim + ["-i", seg["path"]]
            else:
                cmd += ["-i", seg["path"]]

        # Cards consume two inputs each (image + silence); clips consume one.
        n_seg = len(segments)
        use_xfade = bool(transitions) and all(s["dur"] is not None for s in segments) and n_seg > 1
        in_i = 0
        chains = []
        for si, seg in enumerate(segments):
            if seg["kind"] == "card":
                # In xfade mode the transitions handle the blend; only the very
                # first fade-in stays.
                if use_xfade:
                    fade = ",fade=t=in:d=0.4" if si == 0 else ""
                else:
                    fade = f",fade=t=in:d=0.4,fade=t=out:st={seg['dur'] - 0.4}:d=0.4"
                chains.append(f"[{in_i}:v]{_FIT_1080},setsar=1,fps=60,format=yuv420p{fade}[v{si}];"
                              f"[{in_i + 1}:a]anull[a{si}]")
                in_i += 2
            else:
                # The gamertag from this clip's sidecar. No name read -> NO chyron,
                # rather than falling back to "KILL #3" bookkeeping.
                who = sidecar_victim(seg["path"]) if use_chyrons else ""
                dt = _chyron(who) if who else ""
                chains.append(f"[{in_i}:v]{_FIT_1080},setsar=1,fps=60,format=yuv420p{dt}[v{si}];"
                              f"[{in_i}:a]aformat=sample_rates=48000:channel_layouts=stereo[a{si}]")
                in_i += 1

        if use_xfade:
            XF = 0.5
            prev_v, prev_a, acc = "[v0]", "[a0]", segments[0]["dur"]
            for k in range(1, n_seg):
                nv, na = f"[vx{k}]", f"[ax{k}]"
                chains.append(f"{prev_v}[v{k}]xfade=transition=fade:duration={XF}:"
                              f"offset={acc - XF:.3f}{nv}")
                chains.append(f"{prev_a}[a{k}]acrossfade=d={XF}{na}")
                prev_v, prev_a = nv, na
                acc += segments[k]["dur"] - XF
            total = acc
            chains.append(f"{prev_v}fade=t=out:st={max(0.0, total - 0.7):.3f}:d=0.7[v]")
            chains.append(f"{prev_a}anull[cat]")
        else:
            pairs = "".join(f"[v{i}][a{i}]" for i in range(n_seg))
            chains.append(f"{pairs}concat=n={n_seg}:v=1:a=1[v][cat]")
            durs = [s["dur"] for s in segments]
            total = sum(durs) if all(d is not None for d in durs) else None

        a_out = "[cat]"
        tracks = [t for t in (music_tracks or ([music_path] if music_path else []))
                  if t and os.path.exists(t)]
        if tracks:
            vol = max(0.0, min(1.0, float(music_volume)))
            if total is not None:
                m_args, m_chains = _music_inputs_and_chain(tracks, total, vol, ffmpeg, in_i)
                cmd += m_args
                chains += m_chains
            else:
                cmd += ["-stream_loop", "-1", "-i", tracks[0]]
                chains.append(f"[{in_i}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
                              f"volume={vol},afade=t=in:d=1.5[mus]")
            chains.append("[cat][mus]amix=inputs=2:duration=first:normalize=0[mixed]")
            a_out = "[mixed]"

        enc = video_encoder_args({"render_encoder": render_encoder}, ffmpeg)
        tail_args = ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out_path]
        cmd += ["-filter_complex", ";".join(chains), "-map", "[v]", "-map", a_out]
        r = _run(cmd + enc + tail_args)
        if r.returncode != 0 and enc[1] != "libx264":
            # Hardware encoding can fail for reasons that have nothing to do with the
            # reel: a driver hiccup, or every NVENC session already in use by OBS. A
            # lost reel is much worse than a warm CPU, so retry in software.
            hw_missing = _nvenc_hardware_missing(r)
            if not hw_missing:
                print(f"  [reel] hardware encode failed: {_why_encode_failed(r)}")
            # Try the older NVENC argument names before giving up on the GPU — a
            # pre-SDK-10 build rejects p1..p7 presets but encodes fine with -preset hq.
            r2 = _run(cmd + nvenc_legacy_args() + tail_args)
            if r2.returncode == 0:
                if hw_missing:
                    print(f"  [reel] hardware encode failed: {_why_encode_failed(r)}")
                print("  [reel] ...succeeded with legacy NVENC settings")
                r = r2
            elif hw_missing and _nvenc_hardware_missing(r2):
                # Both rungs say there is no NVIDIA encoder on this PC at all.
                # Remember it, so the re-renders below, the next reel and the Shorts
                # go straight to CPU instead of failing twice each, and say so ONCE
                # — three "failed" lines read like a broken install.
                _ENCODER_CACHE[ffmpeg] = False
                print("  [reel] NVIDIA encoder unavailable - rendering on CPU")
                r = _run(cmd + cpu_encoder_args() + tail_args)
            else:
                # Anything else is treated as transient and NOT cached: the next
                # reel tries the GPU again.
                if hw_missing:
                    print(f"  [reel] hardware encode failed: {_why_encode_failed(r)}")
                print(f"  [reel] legacy NVENC also failed: {_why_encode_failed(r2)}")
                print("  [reel] falling back to CPU")
                r = _run(cmd + cpu_encoder_args() + tail_args)
    finally:
        for png in (title_png, potg_png, end_png):
            try:
                os.remove(png)
            except OSError:
                pass
    if r.returncode == 0 and os.path.exists(out_path):
        return True
    tail = ((r.stderr or "").strip().splitlines() or ["(no output)"])[-1]
    print(f"  [reel] ffmpeg failed: {tail}")
    # Degrade gracefully rather than produce nothing: drop the TEXT first
    # (drawtext is the flakiest thing across ffmpeg builds), then transitions.
    # Stan asked for exactly this: "if it doesnt work can the failsafe be it just
    # doesnt put text?"
    #
    # Everything else is forwarded verbatim. The retries used to pass only
    # transitions/chyrons, so a fallback render silently reverted theme and the
    # cut settings to their defaults too — losing the 16s context preroll on top
    # of the text. A failsafe must drop ONE thing, not quietly change others.
    # dedupe and potg_enabled were the two still missing: a failed hand-picked
    # export retried WITH overlap-merging (dropping clips the user chose) and
    # with the POTG reorder it had just been told not to do.
    keep = dict(theme=theme, tight_cuts=tight_cuts, preroll=preroll,
                manual_preroll=manual_preroll, context_preroll=context_preroll,
                render_encoder=render_encoder, dedupe=dedupe,
                potg_enabled=potg_enabled)
    if use_chyrons:
        print("  [reel] text failed to render — building this reel without it")
        return build_match_reel(clips_in, out_path, ffmpeg, title, kills, sub_lines,
                                wordmark_path, music_path, music_volume,
                                music_tracks, transitions=transitions,
                                chyrons=False, **keep)
    if use_xfade:
        print("  [reel] retrying without transitions...")
        return build_match_reel(clips_in, out_path, ffmpeg, title, kills, sub_lines,
                                wordmark_path, music_path, music_volume,
                                music_tracks, transitions=False, chyrons=False,
                                **keep)
    return False


def add_announcer(reel_path: str, out_path: str, tts_wav: str, ffmpeg: str) -> bool:
    """Mix a TTS voiceover over the reel's opening. Video is stream-copied so
    this is fast; only the audio re-encodes."""
    cmd = [ffmpeg, "-y", "-i", reel_path, "-i", tts_wav,
           "-filter_complex",
           "[1:a]adelay=400|400,volume=1.6[tts];"
           "[0:a][tts]amix=inputs=2:duration=first:normalize=0[a]",
           "-map", "0:v", "-map", "[a]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-movflags", "+faststart", out_path]
    r = _run(cmd)
    if r.returncode == 0 and os.path.exists(out_path):
        return True
    tail = (r.stderr.strip().splitlines() or ["(no output)"])[-1]
    print(f"  [reel] announcer mix failed: {tail}")
    return False
