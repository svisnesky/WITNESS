"""Session start: tap an NFC tag with your phone, and this PC gets ready to play.

Off by default (session_start: false). When it's on, WITNESS runs a small HTTP
listener of its own, separate from the dashboard, on session_start_options:
host/port. A phone Shortcut (an NFC automation running "Get contents of URL")
POSTs to /launch with the shared token and a game name, and WITNESS:

  1. opens Discord,
  2. starts OBS recording (launching OBS first if it isn't open), and
  3. launches the game: a steam:// link or an .exe path from the games: map.

Each of the three steps has its own switch, and each game can override them
(a game you only want launched skips Discord and recording). Unknown game
names are refused, so a request can only launch what config.yaml already
lists.

What it never does: read or write game memory, send input to the game, or
press anything in it. It opens programs the same way a desktop shortcut does.

The listener binds to this PC's Tailscale address by default (host:
"tailscale"), so only devices on your tailnet can reach it, and falls back to
127.0.0.1 when no Tailscale address is found. It refuses to start without a
token of at least 16 characters.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, List, Optional
from urllib import parse as _uparse

# Code defaults. config.yaml may not have these keys at all (updates never
# overwrite it), and a missing key must keep today's behaviour: off.
DEFAULTS = {
    "host": "tailscale",
    "port": 8765,
    "token": "",
    "discord": True,
    "discord_path": "",
    "obs_record": True,
    "launch_game": True,
    "games": {},
    # Before StartRecord: audio sources muted or silent, OBS's picture black.
    # The on/off switch is the top-level session_start_checks (dashboard).
    "check_seconds": 2.0,          # how long to watch the audio meters
    "record_if_checks_fail": True,  # warn and record anyway (false = don't record)
    "reply_wait_seconds": 25,       # how long the phone's request waits for results
}

# A peak below this (about -60 dB, after OBS's volume fader) reads as silent.
SIGNAL_FLOOR = 0.001

MIN_TOKEN = 16
TOKEN_HEADER = "X-Witness-Token"
# Tailscale hands out addresses from the CGNAT block.
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_GAME_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
# One tag tapped twice (or read twice by the phone) within this many seconds
# launches once.
REPEAT_SECONDS = 15.0
# Too many wrong tokens in a minute and the listener stops checking for a
# minute: a 16+ character token can't be guessed, but nobody should get to try.
BAD_TOKEN_LIMIT = 10
BAD_TOKEN_WINDOW = 60.0
MAX_BODY = 4096


def enabled(cfg) -> bool:
    return bool((cfg or {}).get("session_start", False))


def checks_enabled(cfg) -> bool:
    """The audio/video check before recording. On unless switched off."""
    return bool((cfg or {}).get("session_start_checks", True))


def options(cfg) -> dict:
    """session_start_options from config, over the code defaults."""
    raw = (cfg or {}).get("session_start_options") or {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    if not isinstance(out.get("games"), dict):
        out["games"] = {}
    return out


def suggest_token() -> str:
    return secrets.token_urlsafe(24)


def token_ok(given, expected) -> bool:
    """Constant-time compare; an empty or short configured token never matches."""
    expected = str(expected or "")
    if len(expected) < MIN_TOKEN:
        return False
    return hmac.compare_digest(str(given or "").encode("utf-8"),
                               expected.encode("utf-8"))


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _tailscale_cli_ips() -> List[str]:
    """`tailscale ip -4`, when the Tailscale CLI is installed."""
    cands = ["tailscale"]
    if sys.platform == "win32":
        cands.insert(0, r"C:\Program Files\Tailscale\tailscale.exe")
    for exe in cands:
        try:
            r = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True,
                               timeout=5,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:       # not installed, timed out, anything: no address
            continue
        if r.returncode == 0:
            return [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    return []


def _host_ips() -> List[str]:
    try:
        return socket.gethostbyname_ex(socket.gethostname())[2]
    except Exception:
        return []


def _mac_by_ip() -> Dict[str, str]:
    """{IPv4: network card address} via psutil when it's installed."""
    try:
        import psutil
        out = {}
        for addrs in psutil.net_if_addrs().values():
            macs = [a.address for a in addrs
                    if getattr(a.family, "name", "") in ("AF_LINK", "AF_PACKET")]
            for a in addrs:
                if a.family == socket.AF_INET and macs:
                    out[a.address] = macs[0].replace("-", ":").lower()
        return out
    except Exception:
        return {}


def lan_addresses(ips: Optional[List[str]] = None,
                  macs: Optional[Dict[str, str]] = None) -> List[dict]:
    """This PC's home-network IPv4 addresses, [{"ip", "mac"}]. Private
    addresses only: no loopback, no Tailscale. "mac" is "" when it can't be
    read; the relay reads it from its own ARP table instead."""
    ips = _host_ips() if ips is None else ips
    macs = _mac_by_ip() if macs is None else macs
    out, seen = [], set()
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if (a.version != 4 or not a.is_private or a.is_loopback
                or a.is_link_local or a in TAILSCALE_NET or ip in seen):
            continue
        seen.add(ip)
        out.append({"ip": ip, "mac": macs.get(ip, "")})
    return out


def tailscale_ip(candidates: Optional[List[str]] = None) -> str:
    """This PC's Tailscale IPv4 address, or '' when it has none.

    candidates is for tests. Normally the PC's own addresses are checked first
    and the Tailscale CLI second (the adapter's address isn't always listed
    under the hostname on Windows)."""
    lists = [candidates] if candidates is not None else [_host_ips(), None]
    for ips in lists:
        if ips is None:
            ips = _tailscale_cli_ips()
        for ip in ips:
            try:
                a = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if a.version == 4 and a in TAILSCALE_NET:
                return ip
    return ""


def resolve_host(value, ts_lookup: Callable[[], str] = tailscale_ip) -> str:
    """The address to bind. "tailscale" -> this PC's Tailscale address, or
    127.0.0.1 when there is none. "localhost" -> 127.0.0.1. An IP literal is
    used as given (0.0.0.0 only because someone typed it). Anything else is
    refused and falls back to 127.0.0.1."""
    v = str(value or "").strip().lower()
    if v in ("", "tailscale"):
        ip = ts_lookup()
        if ip:
            return ip
        print("  [session start] no Tailscale address on this PC - listening on "
              "127.0.0.1 only (start Tailscale, then restart WITNESS)")
        return "127.0.0.1"
    if v == "localhost":
        return "127.0.0.1"
    if _is_ip(v):
        if v in ("0.0.0.0", "::"):
            print("  [session start] WARNING: host 0.0.0.0 listens on every "
                  "network this PC is on; the token is the only lock")
        return v
    print(f"  [session start] host {value!r} is not 'tailscale', 'localhost' "
          "or an IP address - listening on 127.0.0.1 only")
    return "127.0.0.1"


STEP_KEYS = ("discord", "obs_record", "launch")


def game_rules(opts: dict, game: str) -> Optional[dict]:
    """What a tap for this game does: {"target", "discord", "obs_record",
    "launch"}, or None when the game isn't listed. A games: entry is either
    just the launch target (every step follows the switches above it), or a
    block with its own switches, e.g. launch only:

        phantom_blade_zero:
          target: "steam://rungameid/<app id>"
          discord: false
          obs_record: false     # also skips the audio/video check
    """
    if not _GAME_NAME.match(game or ""):
        return None
    games = opts.get("games") or {}
    if game not in games:
        return None
    raw = games.get(game)
    rules = {"target": "", "discord": bool(opts.get("discord")),
             "obs_record": bool(opts.get("obs_record")),
             "launch": bool(opts.get("launch_game"))}
    if isinstance(raw, dict):
        rules["target"] = str(raw.get("target") or "").strip()
        for key in STEP_KEYS:
            if key in raw:
                rules[key] = bool(raw[key])
    elif raw:
        rules["target"] = str(raw).strip()
    return rules


def game_target(opts: dict, game: str) -> str:
    """The launch target configured for a game, or '' (unknown or blank)."""
    rules = game_rules(opts, game)
    return rules["target"] if rules else ""


def target_problem(target: str) -> str:
    """'' when a games: value is something this feature will open, else why
    not. Only Steam links and existing .exe files: a typo'd value must never
    open some other program or website."""
    t = (target or "").strip()
    if not t:
        return "no launch target set"
    low = t.lower()
    if low.startswith("steam://"):
        if re.fullmatch(r"steam://[A-Za-z0-9/_.\-]+", t):
            return ""
        return "steam link has unexpected characters"
    if "://" in t:
        return "only steam:// links or an .exe path are allowed"
    if not low.endswith(".exe"):
        return "not a steam:// link or an .exe path"
    if not os.path.isfile(t):
        return f"{t} does not exist"
    return ""


def _discord_command(opts: dict) -> Optional[List[str]]:
    """How to start Discord. discord_path wins; else Discord's own launcher
    (Update.exe --processStart, what its desktop shortcut runs); else None,
    meaning open the discord:// link."""
    path = str(opts.get("discord_path") or "").strip()
    if path:
        if os.path.basename(path).lower() == "update.exe":
            return [path, "--processStart", "Discord.exe"]
        return [path]
    local = os.environ.get("LOCALAPPDATA", "")
    upd = os.path.join(local, "Discord", "Update.exe") if local else ""
    if upd and os.path.isfile(upd):
        return [upd, "--processStart", "Discord.exe"]
    return None


def _default_open(target: str) -> None:
    """Open a link or file the way double-clicking it would. Windows only."""
    starter = getattr(os, "startfile", None)
    if starter is None:
        raise RuntimeError("opening programs is only supported on Windows")
    starter(target)


def _default_run(cmd: List[str]) -> None:
    subprocess.Popen(cmd, cwd=os.path.dirname(cmd[0]) or None,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _check(name, status, detail):
    return {"check": name, "status": status, "detail": detail}


def _video_checks(obs) -> List[dict]:
    """Is OBS's program scene showing a picture? Same test as START's
    black-capture check (blackcheck.py)."""
    import blackcheck
    res = blackcheck.check_obs_capture(obs)
    if not res.get("ok"):
        return [_check("video", "info", f"not checked: {res.get('reason')}")]
    if not res.get("blank"):
        return [_check("video", "ok", "OBS is showing a picture")]
    scene = res.get("scene")
    if scene == "hook_only":
        return [_check("video", "info",
                       "black until the game is running (Game/Window Capture)")]
    if scene == "no_capture":
        return [_check("video", "warn", "no visible capture source in the OBS scene")]
    return [_check("video", "warn", "OBS's picture is black (re-pick the display)")]


def _audio_checks(obs, seconds: float) -> List[dict]:
    """Every audio source that will be in the recording: muted, live, or
    quiet. Quiet is a note, not a warning: a mic you aren't talking into and
    desktop audio before the game starts are both silent and both fine."""
    inputs = obs.audio_inputs()
    if inputs is None:
        return [_check("audio", "info", "not checked: OBS didn't list its audio sources")]
    if not inputs:
        return [_check("audio", "warn", "no audio sources in OBS: the recording will be silent")]
    live = [i["name"] for i in inputs if not i["muted"]]
    levels = obs.sample_audio_levels(live, seconds) if live else {}
    out = []
    for i in inputs:
        n = i["name"]
        if i["muted"]:
            out.append(_check(n, "warn", f"{n} is muted"))
        elif levels is None:
            out.append(_check(n, "ok", f"{n} on (meters not readable)"))
        elif levels.get(n, 0.0) >= SIGNAL_FLOOR:
            out.append(_check(n, "ok", f"{n} has sound"))
        else:
            out.append(_check(n, "info", f"{n} is quiet"))
    return out


def record_with_checks(obs, cfg, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Check audio and video, start a RECORDING (never streaming), and confirm
    OBS is writing a file. Returns {'error': '' or why not recording,
    'checks': [...]}. A recording that is already running is left alone and
    not re-checked, so a second tap can't disturb it."""
    opts = options(cfg)
    st = obs.record_status()
    if st and st.get("active"):
        return {"error": "", "checks": [
            _check("recording", "ok", "already recording, left it alone")]}
    checks: List[dict] = []
    run = checks_enabled(cfg)
    if run:
        try:
            checks += _video_checks(obs)
        except Exception as e:
            checks.append(_check("video", "info", f"not checked: {e}"))
        try:
            checks += _audio_checks(obs, float(opts.get("check_seconds") or 2.0))
        except Exception as e:
            checks.append(_check("audio", "info", f"not checked: {e}"))
    warns = [c["detail"] for c in checks if c["status"] == "warn"]
    if warns and not opts.get("record_if_checks_fail", True):
        return {"error": "not recording: " + "; ".join(warns), "checks": checks}
    if not obs.start_record():
        return {"error": "OBS refused to start recording "
                         "(check Settings > Output > Recording)", "checks": checks}
    if run:
        sleep(2.0)
        st = obs.record_status()
        if st is None:
            checks.append(_check("recording", "info", "started; couldn't confirm"))
        elif not st.get("active"):
            return {"error": "OBS stopped recording right away (check the "
                             "recording path in Settings > Output)", "checks": checks}
        elif st.get("bytes", 0) <= 0:
            checks.append(_check("recording", "warn", "recording, but no data written yet"))
        else:
            checks.append(_check("recording", "ok", "recording and writing to disk"))
    return {"error": "", "checks": checks}


def _default_obs_record(cfg) -> dict:
    """Make sure OBS is open, connect, check, start recording. Uses the same
    launch + connect code as START."""
    import main as app
    from obs_client import OBSClient
    obs_cfg = cfg.get("obs", {}) or {}
    try:
        status = app._ensure_obs_running(cfg)
    except RuntimeError as e:
        return {"error": str(e), "checks": []}
    if status == "not_found":
        return {"error": app.OBS_NOT_FOUND, "checks": []}
    obs = OBSClient(
        host=obs_cfg.get("host", "localhost"),
        port=obs_cfg.get("port", 4455),
        password=app._obs_password(obs_cfg),
        counter_source="",
        auto_start_replay_buffer=obs_cfg.get("auto_start_replay_buffer", True),
    )
    try:
        app._connect_obs(obs, status, raw_password=obs_cfg.get("password", ""))
        return record_with_checks(obs, cfg)
    except RuntimeError as e:
        return {"error": str(e), "checks": []}
    finally:
        obs.close()


def summarize(result: dict) -> str:
    """One line for the phone notification and the dashboard feed."""
    game = str(result.get("game") or "").replace("_", " ").upper() or "SESSION"
    parts, notes = [], []
    for st in result.get("steps", []):
        if st["step"] == "obs_record":
            parts.append("recording" if st["ok"] else f"NOT recording ({st['detail']})")
            for c in st.get("checks", []):
                if c["status"] == "warn":
                    parts.append(f"WARNING {c['detail']}")
                elif c["status"] == "info":
                    notes.append(c["detail"])
        elif not st["ok"]:
            parts.append(f"{st['step']} failed ({st['detail']})")
    if not parts:
        launched = any(st["step"] == "game" for st in result.get("steps", []))
        parts.append("launching" if launched else "started")
    line = f"{game}: " + ". ".join(parts) + "."
    if notes:
        line += " Note: " + "; ".join(notes) + "."
    return line


class Launcher:
    """Runs the three steps for one game. Every outside effect goes through an
    injectable callable, so tests run with no Windows, Discord, Steam or OBS."""

    def __init__(self, cfg_fn: Callable[[], dict],
                 open_fn: Callable[[str], None] = _default_open,
                 run_fn: Callable[[List[str]], None] = _default_run,
                 obs_record_fn: Callable[[dict], str] = _default_obs_record,
                 notify: Optional[Callable[[str], None]] = None):
        self.cfg_fn = cfg_fn
        self.open_fn = open_fn
        self.run_fn = run_fn
        self.obs_record_fn = obs_record_fn
        self.notify = notify

    def run(self, game: str) -> dict:
        cfg = self.cfg_fn() or {}
        opts = options(cfg)
        steps = []

        def step(name, fn):
            checks = None
            try:
                out = fn()
                if isinstance(out, dict):          # obs_record: error + checks
                    why, checks = out.get("error") or "", out.get("checks") or []
                else:
                    why = out or ""
            except Exception as e:
                why = f"{type(e).__name__}: {e}"
            entry = {"step": name, "ok": not why, "detail": why}
            if checks is not None:
                entry["checks"] = checks
                for c in checks:
                    print(f"  [session start]   {c['status']:>4}  {c['detail']}")
            steps.append(entry)
            print(f"  [session start] {name}: {'ok' if not why else why}")

        rules = game_rules(opts, game) or {k: False for k in STEP_KEYS}
        if rules["discord"]:
            def discord():
                cmd = _discord_command(opts)
                if cmd:
                    self.run_fn(cmd)
                else:
                    self.open_fn("discord://")
            step("discord", discord)
        if rules["obs_record"]:
            step("obs_record", lambda: self.obs_record_fn(cfg))
        if rules["launch"]:
            def launch():
                target = rules["target"]
                why = target_problem(target)
                if why:
                    return f"{game}: {why}"
                if target.lower().startswith("steam://"):
                    self.open_fn(target)
                else:
                    self.run_fn([target])
                return ""
            step("game", launch)
        ok = all(s["ok"] for s in steps)
        result = {"ok": ok, "game": game, "steps": steps}
        result["summary"] = summarize(result)
        print(f"  [session start] {result['summary']}")
        if self.notify:
            try:
                bad = [s["step"] for s in steps if not s["ok"]]
                warns = sum(1 for s in steps for c in s.get("checks", [])
                            if c["status"] == "warn")
                tail = (f"{', '.join(bad)} failed" if bad else
                        f"{warns} warning{'s' * (warns != 1)}" if warns else "ok")
                self.notify(f"Session start {game}: {tail}")
            except Exception:
                pass
        return result


class Listener:
    """The HTTP side. POST /launch  (header X-Witness-Token, game in the query
    string ?game=marathon or a JSON body {"game": "marathon"}).

    200 done (with every step's result and a one-line "summary") | 202 still
    running after reply_wait_seconds | 200 + repeat for a repeat tap |
    401 bad token | 404 unknown game | 429 too many bad tokens | 503 off. GET /health answers 200 with no details, so a
    Shortcut can check the PC is reachable."""

    def __init__(self, cfg_fn: Callable[[], dict], launcher: Launcher,
                 clock: Callable[[], float] = time.monotonic,
                 background: bool = True):
        self.cfg_fn = cfg_fn
        self.launcher = launcher
        self.clock = clock
        self.background = background
        self.server: Optional[ThreadingHTTPServer] = None
        self.bound = ("", 0)
        self._lock = threading.Lock()
        self._last: Dict[str, float] = {}
        self._busy = False
        self._bad: List[float] = []
        self._locked_until = 0.0
        self.last_result: Optional[dict] = None

    # --- request logic, separate from HTTP so it is easy to test ---
    def _refuse(self, cfg, opts, token, now):
        """None when the request may go ahead, else (status, body).
        Call with self._lock held."""
        if now < self._locked_until:
            return 429, {"ok": False, "error": "too many bad tokens, wait a minute",
                         "summary": "WITNESS: too many bad tokens, try again in a minute."}
        if not enabled(cfg):
            return 503, {"ok": False, "error": "session start is off in WITNESS",
                         "summary": "WITNESS: session start is switched off."}
        if not token_ok(token, opts.get("token")):
            self._bad = [t for t in self._bad if now - t < BAD_TOKEN_WINDOW]
            self._bad.append(now)
            if len(self._bad) >= BAD_TOKEN_LIMIT:
                self._locked_until = now + BAD_TOKEN_WINDOW
                self._bad = []
                print("  [session start] too many bad tokens - refusing "
                      "requests for a minute")
            return 401, {"ok": False, "error": "bad token",
                         "summary": "WITNESS: wrong token in the Shortcut."}
        return None

    def handle_whoami(self, token: str, lookup: Optional[Callable[[], list]] = None):
        """GET /whoami: this PC's home-network addresses (and network card
        addresses when it can read them), so the Mac mini wake relay can learn
        the address it has to wake without anyone looking it up. Token
        required, same as /launch."""
        cfg = self.cfg_fn() or {}
        with self._lock:
            refused = self._refuse(cfg, options(cfg), token, self.clock())
        if refused:
            return refused
        return 200, {"ok": True, "lan": (lookup or lan_addresses)()}

    def handle_launch(self, token: str, game: str):
        """-> (status, body dict)."""
        now = self.clock()
        cfg = self.cfg_fn() or {}
        opts = options(cfg)
        with self._lock:
            refused = self._refuse(cfg, opts, token, now)
            if refused:
                return refused
            game = (game or "").strip().lower()
            if not _GAME_NAME.match(game) or game not in (opts.get("games") or {}):
                return 404, {"ok": False, "error": "unknown game",
                             "summary": f"WITNESS: {game[:32] or 'no game'} isn't in config.yaml games."}
            last = self._last.get(game)
            if self._busy or (last is not None and now - last < REPEAT_SECONDS):
                return 200, {"ok": True, "game": game, "repeat": True,
                             "summary": f"{game.upper()}: already starting from the last tap."}
            self._last[game] = now
            self._busy = True

        done = threading.Event()

        def work():
            try:
                self.last_result = self.launcher.run(game)
            finally:
                with self._lock:
                    self._busy = False
                done.set()

        if self.background:
            threading.Thread(target=work, daemon=True).start()
            try:
                wait = float(opts.get("reply_wait_seconds") or 0)
            except (TypeError, ValueError):
                wait = DEFAULTS["reply_wait_seconds"]
            done.wait(max(0.0, min(wait, 55.0)))
        else:
            work()
        res = self.last_result if done.is_set() else None
        if res is None:
            # Still going (OBS taking its time to open). The phone gets an
            # answer now; the full result lands in the WITNESS feed and log.
            return 202, {"ok": True, "game": game, "started": True,
                         "summary": f"{game.upper()}: started, still setting up. "
                                    "Results will show in WITNESS."}
        return 200, dict(res, started=True)

    # --- HTTP ---
    def start(self, host: str, port: int):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 15

            def log_message(self, *a):
                pass

            def _json(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _token(self):
                token = self.headers.get(TOKEN_HEADER) or ""
                auth = self.headers.get("Authorization") or ""
                if not token and auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
                return token

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/health":
                    self._json(200, {"ok": True})
                elif path == "/whoami":
                    self._json(*owner.handle_whoami(self._token()))
                elif path == "/launch":
                    self._json(405, {"ok": False, "error": "use POST"})
                else:
                    self._json(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                try:
                    n = min(int(self.headers.get("Content-Length") or 0), MAX_BODY)
                except ValueError:
                    n = 0
                raw = self.rfile.read(n) if n > 0 else b""
                path, _, query = self.path.partition("?")
                if path != "/launch":
                    self._json(404, {"ok": False, "error": "not found"})
                    return
                game = (_uparse.parse_qs(query).get("game") or [""])[0]
                if not game and raw:
                    try:
                        body = json.loads(raw)
                        if isinstance(body, dict):
                            game = str(body.get("game") or "")
                    except ValueError:
                        pass
                code, body = owner.handle_launch(self._token(), game)
                self._json(code, body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = (os.name != "nt")

        self.server = Server((host, int(port)), Handler)
        self.bound = self.server.server_address[:2]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.bound = ("", 0)


# --- one listener per app, started/stopped to match the config ---
_listener: Optional[Listener] = None
_listener_key = None
_sync_lock = threading.Lock()
_notify: Optional[Callable[[str], None]] = None
_cfg: dict = {}


def _live_cfg() -> dict:
    return _cfg


def sync(cfg, notify: Optional[Callable[[str], None]] = None,
         ts_lookup: Callable[[], str] = tailscale_ip) -> str:
    """Start, keep or stop the listener so it matches cfg. Safe to call again
    (each START, and whenever the dashboard flips the switch). Returns a
    one-line status for the log."""
    global _listener, _listener_key, _notify, _cfg
    if notify is not None:
        _notify = notify
    with _sync_lock:
        # Requests read the newest config the app handed over, so a dashboard
        # change (or a reloaded config.yaml at START) applies to the next tap.
        _cfg = cfg if isinstance(cfg, dict) else {}
        if not enabled(cfg):
            if _listener is not None:
                _listener.stop()
                _listener, _listener_key = None, None
                print("  [session start] off - listener stopped")
                return "stopped"
            return "off"
        opts = options(cfg)
        if len(str(opts.get("token") or "")) < MIN_TOKEN:
            if _listener is not None:
                _listener.stop()
                _listener, _listener_key = None, None
            print("  [session start] not started: set session_start_options: "
                  f"token: in config.yaml ({MIN_TOKEN}+ characters), e.g. "
                  f"{suggest_token()}")
            return "no token"
        try:
            raw_port = opts.get("port")
            port = DEFAULTS["port"] if raw_port in (None, "") else int(raw_port)
        except (TypeError, ValueError):
            port = DEFAULTS["port"]
        key = (str(opts.get("host")), port)
        if _listener is not None and _listener_key == key:
            return "running"
        if _listener is not None:
            _listener.stop()
            _listener, _listener_key = None, None
        host = resolve_host(opts.get("host"), ts_lookup=ts_lookup)
        lis = Listener(_live_cfg,
                       Launcher(_live_cfg, notify=lambda m: _notify and _notify(m)))
        try:
            lis.start(host, port)
        except OSError as e:
            print(f"  [session start] could not listen on {host}:{port}: {e}")
            return "bind failed"
        _listener, _listener_key = lis, key
        print(f"  [session start] listening on {host}:{lis.bound[1]} "
              f"(games: {', '.join(sorted(opts['games'])) or 'none set'})")
        return "running"


def shutdown() -> None:
    global _listener, _listener_key
    with _sync_lock:
        if _listener is not None:
            _listener.stop()
        _listener, _listener_key = None, None
