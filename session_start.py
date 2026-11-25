"""Session start: tap an NFC tag with your phone, and this PC gets ready to play.

Off by default (session_start: false). When it's on, WITNESS runs a small HTTP
listener of its own, separate from the dashboard, on session_start_options:
host/port. A phone Shortcut (an NFC automation running "Get contents of URL")
POSTs to /launch with the shared token and a game name, and WITNESS:

  1. opens Discord,
  2. starts OBS recording (launching OBS first if it isn't open), and
  3. launches the game: a steam:// link or an .exe path from the games: map.

Each of the three steps has its own switch. Unknown game names are refused, so
a request can only launch what config.yaml already lists.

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
}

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


def game_target(opts: dict, game: str) -> str:
    """The launch target configured for a game, or '' (unknown or blank)."""
    if not _GAME_NAME.match(game or ""):
        return ""
    t = (opts.get("games") or {}).get(game)
    return str(t).strip() if t else ""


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


def _default_obs_record(cfg) -> str:
    """Make sure OBS is open, connect, start recording. Returns '' on success
    or the reason it didn't. Uses the same launch + connect code as START."""
    import main as app
    from obs_client import OBSClient
    obs_cfg = cfg.get("obs", {}) or {}
    try:
        status = app._ensure_obs_running(cfg)
    except RuntimeError as e:
        return str(e)
    if status == "not_found":
        return app.OBS_NOT_FOUND
    obs = OBSClient(
        host=obs_cfg.get("host", "localhost"),
        port=obs_cfg.get("port", 4455),
        password=app._obs_password(obs_cfg),
        counter_source="",
        auto_start_replay_buffer=obs_cfg.get("auto_start_replay_buffer", True),
    )
    try:
        app._connect_obs(obs, status, raw_password=obs_cfg.get("password", ""))
        if not obs.start_record():
            return "OBS refused to start recording (check Settings > Output > Recording)"
        return ""
    except RuntimeError as e:
        return str(e)
    finally:
        obs.close()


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
            try:
                why = fn() or ""
            except Exception as e:
                why = f"{type(e).__name__}: {e}"
            steps.append({"step": name, "ok": not why, "detail": why})
            print(f"  [session start] {name}: {'ok' if not why else why}")

        if opts.get("discord"):
            def discord():
                cmd = _discord_command(opts)
                if cmd:
                    self.run_fn(cmd)
                else:
                    self.open_fn("discord://")
            step("discord", discord)
        if opts.get("obs_record"):
            step("obs_record", lambda: self.obs_record_fn(cfg))
        if opts.get("launch_game"):
            def launch():
                target = game_target(opts, game)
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
        if self.notify:
            try:
                bad = [s["step"] for s in steps if not s["ok"]]
                self.notify(f"Session start: {game}" +
                            (f" ({', '.join(bad)} failed)" if bad else ""))
            except Exception:
                pass
        return {"ok": ok, "game": game, "steps": steps}


class Listener:
    """The HTTP side. POST /launch  (header X-Witness-Token, game in the query
    string ?game=marathon or a JSON body {"game": "marathon"}).

    202 started | 200 repeat tap ignored | 401 bad token | 404 unknown game |
    429 too many bad tokens. GET /health answers 200 with no details, so a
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
    def handle_launch(self, token: str, game: str):
        """-> (status, body dict)."""
        now = self.clock()
        cfg = self.cfg_fn() or {}
        opts = options(cfg)
        with self._lock:
            if now < self._locked_until:
                return 429, {"ok": False, "error": "too many bad tokens, wait a minute"}
            if not enabled(cfg):
                return 503, {"ok": False, "error": "session start is off in WITNESS"}
            if not token_ok(token, opts.get("token")):
                self._bad = [t for t in self._bad if now - t < BAD_TOKEN_WINDOW]
                self._bad.append(now)
                if len(self._bad) >= BAD_TOKEN_LIMIT:
                    self._locked_until = now + BAD_TOKEN_WINDOW
                    self._bad = []
                    print("  [session start] too many bad tokens - refusing "
                          "requests for a minute")
                return 401, {"ok": False, "error": "bad token"}
            game = (game or "").strip().lower()
            if not _GAME_NAME.match(game) or game not in (opts.get("games") or {}):
                return 404, {"ok": False, "error": "unknown game"}
            last = self._last.get(game)
            if self._busy or (last is not None and now - last < REPEAT_SECONDS):
                return 200, {"ok": True, "game": game, "repeat": True}
            self._last[game] = now
            self._busy = True

        def work():
            try:
                self.last_result = self.launcher.run(game)
            finally:
                with self._lock:
                    self._busy = False

        if self.background:
            threading.Thread(target=work, daemon=True).start()
        else:
            work()
        return 202, {"ok": True, "game": game, "started": True}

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

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/health":
                    self._json(200, {"ok": True})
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
                token = self.headers.get(TOKEN_HEADER) or ""
                auth = self.headers.get("Authorization") or ""
                if not token and auth.lower().startswith("bearer "):
                    token = auth[7:].strip()
                code, body = owner.handle_launch(token, game)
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
