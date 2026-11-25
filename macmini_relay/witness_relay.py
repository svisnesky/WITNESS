"""WITNESS wake relay: runs on the always-on Mac mini, wakes the gaming PC.

The phone's NFC tag can't wake a sleeping or switched-off PC by itself: the
Wake-on-LAN "magic packet" is a broadcast on the home network, and Tailscale
doesn't carry broadcasts. So the tag calls this relay instead. The relay

  1. checks whether the PC's WITNESS listener already answers,
  2. if not, sends the magic packet to the PC's network card on the LAN,
  3. waits for WITNESS on the PC to answer (up to wake_timeout seconds),
  4. and, for POST /launch, passes the tap on to the PC's /launch, so one tap
     wakes the PC, opens Discord, starts recording and launches the game.

The PC's network card address is learned on its own: whenever the PC is up,
the relay asks the PC's WITNESS (GET /whoami, token required) for its home
network address and reads the matching card address from this Mac's ARP
table. It is saved next to this file in relay_state.json. pc_mac in the
config overrides it.

Off by default ("enabled": false in relay.json). Binds to this Mac's
Tailscale address (falls back to 127.0.0.1), and every request needs the
same X-Witness-Token the PC uses. Standard library only, Python 3.9+, so the
Mac's own python3 runs it with nothing to install.

    python3 witness_relay.py            run the relay
    python3 witness_relay.py --learn    learn the PC's address now (PC on)
    python3 witness_relay.py --wake     send the magic packet once and wait
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, List, Optional, Tuple
from urllib import error as _uerror
from urllib import parse as _uparse
from urllib import request as _urequest

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "relay.json")
STATE_PATH = os.path.join(HERE, "relay_state.json")

DEFAULTS = {
    "enabled": False,
    "host": "tailscale",            # this Mac's Tailscale address only
    "port": 8766,
    "token": "",                    # the same token as the PC's session_start_options
    "pc_host": "",                  # the PC's Tailscale name or 100.x address
    "pc_port": 8765,
    "pc_mac": "",                   # leave blank: learned when the PC is on
    "broadcast": "255.255.255.255",  # or your LAN's, e.g. 192.168.1.255
    "wol_port": 9,
    "wake_timeout": 120,            # seconds to wait for the PC to boot
    "poll_every": 3,
    "forward_launch": True,         # POST /launch also starts the session
    "reply_wait_seconds": 50,       # the phone gives up around a minute
    "learn_every_minutes": 15,      # look for the PC to learn its address
}

MIN_TOKEN = 16
TOKEN_HEADER = "X-Witness-Token"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_MAC = re.compile(r"([0-9a-f]{1,2})[:-]([0-9a-f]{1,2})[:-]([0-9a-f]{1,2})[:-]"
                  r"([0-9a-f]{1,2})[:-]([0-9a-f]{1,2})[:-]([0-9a-f]{1,2})", re.I)
_GAME_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
BAD_TOKEN_LIMIT = 10
BAD_TOKEN_WINDOW = 60.0
MAX_BODY = 4096
SCHEME = "http" + "://"     # plain HTTP inside the tailnet (WireGuard-encrypted)


def log(msg: str):
    print(f"[witness relay] {msg}", flush=True)


# --- config -----------------------------------------------------------------

def load_config(path: str = CONFIG_PATH) -> dict:
    out = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except ValueError as e:
        log(f"relay.json isn't valid JSON ({e}); staying off")
        out["enabled"] = False
    return out


def load_state(path: str = STATE_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: str = STATE_PATH):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def token_ok(given, expected) -> bool:
    expected = str(expected or "")
    if len(expected) < MIN_TOKEN:
        return False
    return hmac.compare_digest(str(given or "").encode("utf-8"),
                               expected.encode("utf-8"))


# --- Wake-on-LAN --------------------------------------------------------------

def normalize_mac(value) -> str:
    """'AA-BB-CC-DD-EE-FF' / 'aa:bb:..' / 'a:b:..' -> 'aa:bb:cc:dd:ee:ff', or ''."""
    m = _MAC.fullmatch(str(value or "").strip())
    if not m:
        return ""
    mac = ":".join(p.zfill(2).lower() for p in m.groups())
    if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return ""
    return mac


def magic_packet(mac: str) -> bytes:
    """Six 0xFF bytes, then the card address sixteen times (102 bytes)."""
    mac = normalize_mac(mac)
    if not mac:
        raise ValueError("not a network card address")
    raw = bytes.fromhex(mac.replace(":", ""))
    return b"\xff" * 6 + raw * 16


def send_magic_packet(mac: str, broadcast: str = "255.255.255.255", port: int = 9,
                      repeats: int = 3, sock_factory=None) -> int:
    pkt = magic_packet(mac)
    make = sock_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
    s = make()
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(max(1, repeats)):
            s.sendto(pkt, (broadcast, int(port)))
    finally:
        s.close()
    return len(pkt)


# --- talking to the PC ---------------------------------------------------------

def _pc_base(cfg) -> str:
    return f"{SCHEME}{cfg.get('pc_host')}:{int(cfg.get('pc_port') or 8765)}"


def _http(method: str, url: str, token: str = "", timeout: float = 5.0,
          body: Optional[bytes] = None) -> Tuple[int, dict]:
    """(status, json body). (0, {}) when nothing answered."""
    req = _urequest.Request(url, data=body, method=method)
    if token:
        req.add_header(TOKEN_HEADER, token)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _urequest.urlopen(req, timeout=timeout) as r:
            code, raw = r.status, r.read(65536)
    except _uerror.HTTPError as e:
        code, raw = e.code, e.read(65536)
    except Exception:
        return 0, {}
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    return code, data if isinstance(data, dict) else {}


class PC:
    """The gaming PC's WITNESS listener, seen from the Mac."""

    def __init__(self, cfg_fn: Callable[[], dict], http=_http):
        self.cfg_fn = cfg_fn
        self.http = http

    def up(self) -> bool:
        cfg = self.cfg_fn()
        if not cfg.get("pc_host"):
            return False
        code, _ = self.http("GET", _pc_base(cfg) + "/health", timeout=3)
        return code == 200

    def whoami(self) -> List[dict]:
        cfg = self.cfg_fn()
        code, body = self.http("GET", _pc_base(cfg) + "/whoami",
                               token=str(cfg.get("token") or ""), timeout=5)
        lan = body.get("lan") if code == 200 else None
        return [x for x in (lan or []) if isinstance(x, dict) and x.get("ip")]

    def launch(self, game: str, timeout: float) -> Tuple[int, dict]:
        cfg = self.cfg_fn()
        url = _pc_base(cfg) + "/launch?game=" + _uparse.quote(game)
        return self.http("POST", url, token=str(cfg.get("token") or ""),
                         timeout=timeout, body=b"{}")


def arp_lookup(ip: str, run=subprocess.run) -> str:
    """The card address this Mac's ARP table has for ip, '' if none. Pings
    once first so the entry exists."""
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return ""
    try:
        run(["ping", "-c", "1", "-t", "1", ip], capture_output=True, timeout=3)
    except Exception:
        pass
    try:
        r = run(["arp", "-n", ip], capture_output=True, text=True, timeout=3)
    except Exception:
        return ""
    for line in (getattr(r, "stdout", "") or "").splitlines():
        if f"({ip})" in line or line.split()[:1] == [ip]:
            m = _MAC.search(line)
            if m:
                return normalize_mac(m.group(0))
    return ""


# --- the relay -------------------------------------------------------------------

class Relay:
    def __init__(self, cfg_fn: Callable[[], dict] = load_config, pc: Optional[PC] = None,
                 send_packet=send_magic_packet, arp=arp_lookup,
                 state_load=load_state, state_save=save_state,
                 sleep=time.sleep, clock=time.monotonic, background: bool = True):
        self.cfg_fn = cfg_fn
        self.pc = pc or PC(cfg_fn)
        self.send_packet = send_packet
        self.arp = arp
        self.state_load, self.state_save = state_load, state_save
        self.sleep, self.clock = sleep, clock
        self.background = background
        self._lock = threading.Lock()
        self._bad: List[float] = []
        self._locked_until = 0.0
        self._busy = False
        self.server: Optional[ThreadingHTTPServer] = None
        self.bound = ("", 0)

    # address of the PC's card
    def mac(self) -> str:
        cfg = self.cfg_fn()
        return normalize_mac(cfg.get("pc_mac")) or normalize_mac(
            self.state_load().get("pc_mac"))

    def learn(self) -> str:
        """Ask the (running) PC for its home-network address and read the card
        address for it. Returns the address learned, '' if it couldn't."""
        if not self.pc.up():
            return ""
        found = ""
        for entry in self.pc.whoami():
            found = self.arp(entry["ip"]) or normalize_mac(entry.get("mac"))
            if found:
                ip = entry["ip"]
                break
        if not found:
            return ""
        st = self.state_load()
        if st.get("pc_mac") != found:
            st.update({"pc_mac": found, "pc_lan_ip": ip,
                       "learned_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            self.state_save(st)
            log(f"learned the PC's network card address ({found}, at {ip})")
        return found

    def wake(self) -> Tuple[bool, dict]:
        """-> (awake, details). Sends the packet only when the PC isn't up."""
        cfg = self.cfg_fn()
        if self.pc.up():
            self.learn_quietly()
            return True, {"woke": False, "detail": "PC already on"}
        mac = self.mac()
        if not mac:
            return False, {"woke": False, "error": "no address yet",
                           "detail": "I don't know the PC's network card address yet. "
                                     "Turn the PC on once with WITNESS running."}
        try:
            self.send_packet(mac, str(cfg.get("broadcast") or "255.255.255.255"),
                             int(cfg.get("wol_port") or 9))
        except OSError as e:
            return False, {"woke": False, "error": "send failed", "detail": f"couldn't send: {e}"}
        log(f"magic packet sent to {mac}")
        deadline = self.clock() + float(cfg.get("wake_timeout") or 120)
        every = max(0.5, float(cfg.get("poll_every") or 3))
        while self.clock() < deadline:
            self.sleep(every)
            if self.pc.up():
                log("PC is up")
                return True, {"woke": True, "detail": "PC woke up"}
        return False, {"woke": True, "error": "no answer",
                       "detail": "sent the wake signal, but WITNESS on the PC never answered"}

    def learn_quietly(self):
        """learn(), never raising. Cheap when the PC is off (one quick
        /health miss), and it only writes when the address changed."""
        try:
            self.learn()
        except Exception:
            pass

    # request handling, separate from HTTP for tests
    def _refuse(self, token: str):
        cfg = self.cfg_fn()
        now = self.clock()
        if now < self._locked_until:
            return 429, {"ok": False, "error": "too many bad tokens",
                         "summary": "Relay: too many bad tokens, try again in a minute."}
        if not cfg.get("enabled"):
            return 503, {"ok": False, "error": "relay is off",
                         "summary": "Relay: switched off in relay.json."}
        if not token_ok(token, cfg.get("token")):
            self._bad = [t for t in self._bad if now - t < BAD_TOKEN_WINDOW]
            self._bad.append(now)
            if len(self._bad) >= BAD_TOKEN_LIMIT:
                self._locked_until = now + BAD_TOKEN_WINDOW
                self._bad = []
            return 401, {"ok": False, "error": "bad token",
                         "summary": "Relay: wrong token in the Shortcut."}
        if not cfg.get("pc_host"):
            return 500, {"ok": False, "error": "pc_host not set",
                         "summary": "Relay: pc_host isn't set in relay.json."}
        return None

    def handle(self, token: str, game: Optional[str]) -> Tuple[int, dict]:
        """game None = /wake only; a name = wake, then the PC's /launch."""
        with self._lock:
            refused = self._refuse(token)
            if refused:
                return refused
            if game is not None:
                game = game.strip().lower()
                if not _GAME_NAME.match(game):
                    return 404, {"ok": False, "error": "unknown game",
                                 "summary": "Relay: no game name in the Shortcut."}
            if self._busy:
                return 200, {"ok": True, "repeat": True,
                             "summary": "Relay: already waking the PC from the last tap."}
            self._busy = True
        cfg = self.cfg_fn()
        result: dict = {}
        done = threading.Event()

        def work():
            try:
                awake, info = self.wake()
                result.update(info, awake=awake)
                if not awake:
                    result["summary"] = "PC: " + info.get("detail", "didn't wake")
                    return
                lead = "PC woke up. " if info.get("woke") else ""
                if game is None or not cfg.get("forward_launch", True):
                    result["summary"] = lead.strip() or "PC is already on."
                    return
                code, body = self.pc.launch(game, timeout=58)
                result["pc"] = {"status": code, **body}
                result["summary"] = lead + (body.get("summary")
                                            or f"PC answered {code or 'nothing'}.")
                if code == 0:
                    result["summary"] = lead + "the PC didn't answer the launch."
            finally:
                with self._lock:
                    self._busy = False
                done.set()

        if self.background:
            threading.Thread(target=work, daemon=True).start()
            done.wait(max(1.0, min(float(cfg.get("reply_wait_seconds") or 50), 58.0)))
        else:
            work()
        if not done.is_set():
            what = f" and start {game}" if game and cfg.get("forward_launch", True) else ""
            return 202, {"ok": True, "started": True,
                         "summary": f"PC is waking up; I'll keep going{what} when it answers."}
        ok = bool(result.get("awake")) and (
            "pc" not in result or result["pc"].get("status") == 200)
        code = 200 if result.get("awake") else 504
        if result.get("error") == "no address yet":
            code = 409
        return code, dict(result, ok=ok)

    # HTTP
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
                elif path in ("/wake", "/launch"):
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
                if path == "/wake":
                    self._json(*owner.handle(self._token(), None))
                elif path == "/launch":
                    game = (_uparse.parse_qs(query).get("game") or [""])[0]
                    if not game and raw:
                        try:
                            body = json.loads(raw)
                            if isinstance(body, dict):
                                game = str(body.get("game") or "")
                        except ValueError:
                            pass
                    self._json(*owner.handle(self._token(), game))
                else:
                    self._json(404, {"ok": False, "error": "not found"})

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server((host, int(port)), Handler)
        self.bound = self.server.server_address[:2]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


# --- binding to Tailscale ---------------------------------------------------------

TAILSCALE_CLIS = ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                  "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale", "tailscale")


def tailscale_ip(run=subprocess.run) -> str:
    """This Mac's 100.x address: the Tailscale CLI, else ifconfig."""
    outputs = []
    for exe in TAILSCALE_CLIS:
        try:
            r = run([exe, "ip", "-4"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                outputs.append(r.stdout or "")
                break
        except Exception:
            continue
    try:
        outputs.append(run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout or "")
    except Exception:
        pass
    for text in outputs:
        for cand in re.findall(r"(?:inet\s+)?(\d+\.\d+\.\d+\.\d+)", text):
            try:
                if ipaddress.ip_address(cand) in TAILSCALE_NET:
                    return cand
            except ValueError:
                pass
    return ""


def resolve_host(value, ts_lookup=tailscale_ip) -> str:
    value = str(value or "").strip()
    if value in ("", "tailscale"):
        return ts_lookup() or "127.0.0.1"
    if value == "0.0.0.0":
        log("host 0.0.0.0 would open the relay to every network; using 127.0.0.1")
        return "127.0.0.1"
    return value


# --- entry point ----------------------------------------------------------------------

def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = load_config()
    relay = Relay(load_config)
    if "--learn" in argv:
        mac = relay.learn()
        print(f"PC network card address: {mac}" if mac else
              "Couldn't learn it: is the PC on, with WITNESS running, and are "
              "pc_host and token set in relay.json?")
        return 0 if mac else 1
    if "--wake" in argv:
        awake, info = relay.wake()
        print(info.get("detail", ""))
        return 0 if awake else 1
    if not cfg.get("enabled"):
        log('off ("enabled": false in relay.json). Nothing to do.')
        # launchd keeps it alive; sleep instead of exiting so it doesn't respawn-loop
        while not load_config().get("enabled"):
            time.sleep(60)
        cfg = load_config()
    if len(str(cfg.get("token") or "")) < MIN_TOKEN:
        log("token missing or shorter than 16 characters; use the same token as "
            "the PC's session_start_options. Not starting.")
        while len(str(load_config().get("token") or "")) < MIN_TOKEN:
            time.sleep(60)
        cfg = load_config()
    host = resolve_host(cfg.get("host"))
    if host == "127.0.0.1" and str(cfg.get("host") or "tailscale") == "tailscale":
        log("no Tailscale address yet; listening on 127.0.0.1 only")
    relay.start(host, int(cfg.get("port") or 8766))
    log(f"listening on {relay.bound[0]}:{relay.bound[1]}, waking {cfg.get('pc_host') or '(pc_host not set)'}")
    if not relay.mac():
        log("PC network card address not known yet; I'll learn it the next time the PC is on")
    every = max(1.0, float(cfg.get("learn_every_minutes") or 15)) * 60
    try:
        while True:
            relay.learn_quietly()
            time.sleep(every)
    except KeyboardInterrupt:
        relay.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
