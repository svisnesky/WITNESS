"""The Mac mini wake relay (macmini_relay/witness_relay.py), with the network
mocked: the magic packet goes to a fake socket, the PC is a fake, and the ARP
table is canned text."""

import json
import os
import sys
import urllib.request
from types import SimpleNamespace

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(BASE, "macmini_relay"))

import witness_relay as wr  # noqa: E402

TOKEN = "relay-token-0123456789abcdef"
MAC = "a4:bb:6d:01:02:0f"


def _cfg(**kw):
    c = dict(wr.DEFAULTS, enabled=True, token=TOKEN, pc_host="gaming-pc",
             wake_timeout=30, poll_every=3)
    c.update(kw)
    return c


class FakePC:
    def __init__(self, up_after=0, lan=None, launch=(200, {"ok": True,
                 "summary": "MARATHON: recording."})):
        self.polls = 0
        self.up_after = up_after          # health checks before it answers
        self.lan = [{"ip": "192.168.1.20", "mac": ""}] if lan is None else lan
        self.launch_reply = launch
        self.launched = []

    def up(self):
        self.polls += 1
        return self.polls > self.up_after

    def whoami(self):
        return self.lan

    def launch(self, game, timeout):
        self.launched.append(game)
        return self.launch_reply


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _relay(pc, cfg=None, state=None, arp=lambda ip: MAC):
    sent, clock = [], Clock()
    store = {} if state is None else state
    r = wr.Relay(cfg_fn=lambda: cfg or _cfg(), pc=pc,
                 send_packet=lambda mac, bc, port: sent.append((mac, bc, port)),
                 arp=arp, state_load=lambda: dict(store),
                 state_save=lambda st: (store.clear(), store.update(st)),
                 sleep=clock.sleep, clock=clock, background=False)
    return r, sent, store


# --- the packet ---------------------------------------------------------------

def test_magic_packet_bytes():
    pkt = wr.magic_packet("A4-BB-6D-01-02-0F")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:] == bytes([0xA4, 0xBB, 0x6D, 0x01, 0x02, 0x0F]) * 16


def test_mac_forms_normalize_and_junk_is_refused():
    assert wr.normalize_mac("a4:bb:6d:1:2:f") == MAC
    assert wr.normalize_mac("A4-BB-6D-01-02-0F") == MAC
    for bad in ("", "nope", "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00", "a4:bb:6d:01:02"):
        assert wr.normalize_mac(bad) == ""


def test_packet_is_broadcast_to_the_configured_address():
    class Sock:
        opts, sent, closed = [], [], False

        def setsockopt(self, *a):
            self.opts.append(a)

        def sendto(self, data, addr):
            self.sent.append((data, addr))

        def close(self):
            Sock.closed = True

    s = Sock()
    n = wr.send_magic_packet(MAC, "192.168.1.255", 9, sock_factory=lambda: s)
    assert n == 102
    assert (wr.socket.SOL_SOCKET, wr.socket.SO_BROADCAST, 1) in s.opts
    assert len(s.sent) == 3 and all(a == ("192.168.1.255", 9) for _, a in s.sent)
    assert s.sent[0][0] == wr.magic_packet(MAC) and Sock.closed


# --- learning the PC's card address ----------------------------------------------

def test_learns_the_address_from_arp_when_the_pc_is_on():
    r, _, store = _relay(FakePC())
    assert r.mac() == ""
    assert r.learn() == MAC
    assert store["pc_mac"] == MAC and store["pc_lan_ip"] == "192.168.1.20"
    assert r.mac() == MAC


def test_falls_back_to_the_pcs_own_answer_when_arp_has_nothing():
    pc = FakePC(lan=[{"ip": "192.168.1.20", "mac": "A4-BB-6D-01-02-0F"}])
    r, _, store = _relay(pc, arp=lambda ip: "")
    assert r.learn() == MAC


def test_config_address_wins_over_the_learned_one():
    r, _, _ = _relay(FakePC(), cfg=_cfg(pc_mac="10:20:30:40:50:60"),
                     state={"pc_mac": MAC})
    assert r.mac() == "10:20:30:40:50:60"


def test_arp_lookup_reads_macos_and_linux_output():
    def run(cmd, **kw):
        if cmd[0] == "arp":
            return SimpleNamespace(stdout="? (192.168.1.20) at a4:bb:6d:1:2:f on en0 "
                                          "ifscope [ethernet]\n")
        return SimpleNamespace(stdout="")
    assert wr.arp_lookup("192.168.1.20", run=run) == MAC
    linux = lambda cmd, **kw: SimpleNamespace(
        stdout="192.168.1.20  ether  a4:bb:6d:01:02:0f  C  eth0\n")
    assert wr.arp_lookup("192.168.1.20", run=linux) == MAC
    incomplete = lambda cmd, **kw: SimpleNamespace(
        stdout="? (192.168.1.20) at (incomplete) on en0 ifscope [ethernet]\n")
    assert wr.arp_lookup("192.168.1.20", run=incomplete) == ""
    assert wr.arp_lookup("not-an-ip", run=run) == ""


# --- waking ------------------------------------------------------------------------

def test_pc_already_on_sends_nothing():
    r, sent, _ = _relay(FakePC())
    code, body = r.handle(TOKEN, None)
    assert code == 200 and body["awake"] and not body["woke"] and sent == []
    assert body["summary"] == "PC is already on."


def test_sleeping_pc_gets_the_packet_then_answers():
    pc = FakePC(up_after=4)               # asleep for the first check + 3 polls
    r, sent, _ = _relay(pc, state={"pc_mac": MAC})
    code, body = r.handle(TOKEN, None)
    assert code == 200 and body["woke"] and body["ok"]
    assert sent == [(MAC, "255.255.255.255", 9)]
    assert body["summary"] == "PC woke up."


def test_wake_gives_up_after_the_timeout():
    pc = FakePC(up_after=10 ** 6)
    r, sent, _ = _relay(pc, state={"pc_mac": MAC})
    code, body = r.handle(TOKEN, None)
    assert code == 504 and not body["ok"] and len(sent) == 1
    assert "never answered" in body["summary"]
    assert pc.polls == 1 + 30 // 3          # first check + polls until the deadline


def test_no_address_yet_says_so_and_sends_nothing():
    r, sent, _ = _relay(FakePC(up_after=10 ** 6))
    code, body = r.handle(TOKEN, None)
    assert code == 409 and sent == []
    assert "Turn the PC on once" in body["summary"]


def test_launch_wakes_then_forwards_with_the_token():
    pc = FakePC(up_after=2)
    r, sent, _ = _relay(pc, state={"pc_mac": MAC})
    code, body = r.handle(TOKEN, "Marathon")
    assert code == 200 and body["ok"]
    assert pc.launched == ["marathon"] and len(sent) == 1
    assert body["summary"] == "PC woke up. MARATHON: recording."


def test_launch_passes_the_pcs_refusal_through():
    pc = FakePC(launch=(404, {"ok": False, "summary": "WITNESS: halo isn't in config.yaml games."}))
    r, _, _ = _relay(pc)
    code, body = r.handle(TOKEN, "halo")
    assert code == 200 and not body["ok"]
    assert body["pc"]["status"] == 404
    assert body["summary"] == "WITNESS: halo isn't in config.yaml games."


def test_forward_launch_off_only_wakes():
    pc = FakePC()
    r, _, _ = _relay(pc, cfg=_cfg(forward_launch=False))
    code, body = r.handle(TOKEN, "marathon")
    assert code == 200 and pc.launched == []


# --- refusals ------------------------------------------------------------------------

def test_off_by_default():
    assert wr.DEFAULTS["enabled"] is False
    r, sent, _ = _relay(FakePC(), cfg=_cfg(enabled=False))
    assert r.handle(TOKEN, None)[0] == 503 and sent == []


def test_bad_short_or_missing_token_is_refused_and_locks_out():
    r, sent, _ = _relay(FakePC(), state={"pc_mac": MAC})
    assert r.handle("wrong-wrong-wrong-wrong", None)[0] == 401
    short, _, _ = _relay(FakePC(), cfg=_cfg(token="short"))
    assert short.handle("short", None)[0] == 401
    for _ in range(9):
        r.handle("", None)
    assert r.handle(TOKEN, None)[0] == 429 and sent == []


def test_bad_game_name_is_refused_before_waking():
    r, sent, _ = _relay(FakePC(up_after=10 ** 6), state={"pc_mac": MAC})
    assert r.handle(TOKEN, "../../etc")[0] == 404 and sent == []


def test_never_binds_everywhere():
    assert wr.resolve_host("0.0.0.0", ts_lookup=lambda: "") == "127.0.0.1"
    assert wr.resolve_host("tailscale", ts_lookup=lambda: "") == "127.0.0.1"
    assert wr.resolve_host("tailscale", ts_lookup=lambda: "100.101.102.103") == "100.101.102.103"


def test_tailscale_ip_from_ifconfig():
    def run(cmd, **kw):
        if cmd[0] == "ifconfig":
            return SimpleNamespace(returncode=0, stdout=(
                "en0: inet 192.168.1.10 netmask 0xffffff00\n"
                "utun4: inet 100.88.1.2 --> 100.88.1.2 netmask 0xffffffff\n"))
        raise FileNotFoundError
    assert wr.tailscale_ip(run=run) == "100.88.1.2"


def test_config_file_ignores_unknown_keys_and_bad_json(tmp_path):
    p = tmp_path / "relay.json"
    p.write_text(json.dumps({"enabled": True, "evil": 1, "port": 9000}))
    c = wr.load_config(str(p))
    assert c["enabled"] and c["port"] == 9000 and "evil" not in c
    p.write_text("{not json")
    assert wr.load_config(str(p))["enabled"] is False
    assert wr.load_config(str(tmp_path / "missing.json")) == wr.DEFAULTS


# --- end to end over HTTP, with a fake PC listener -------------------------------------

def test_http_end_to_end_against_a_mock_pc_listener():
    import session_start as ss

    class Launcher:
        def __init__(self):
            self.games = []

        def run(self, game):
            self.games.append(game)
            return {"ok": True, "game": game, "steps": [],
                    "summary": f"{game.upper()}: recording."}

    pc_cfg = {"session_start": True, "session_start_options": {
        "token": TOKEN, "games": {"marathon": "steam://rungameid/1"}}}
    launcher = Launcher()
    pc_listener = ss.Listener(lambda: pc_cfg, launcher, background=False)
    pc_listener.start("127.0.0.1", 0)
    pc_port = pc_listener.bound[1]

    cfg = _cfg(pc_host="127.0.0.1", pc_port=pc_port)
    store = {}
    relay = wr.Relay(cfg_fn=lambda: cfg, send_packet=lambda *a: None,
                     arp=lambda ip: MAC, state_load=lambda: dict(store),
                     state_save=lambda st: store.update(st), background=True)
    relay.start("127.0.0.1", 0)
    try:
        base = f"{wr.SCHEME}127.0.0.1:{relay.bound[1]}"

        def post(path, token=TOKEN):
            req = urllib.request.Request(base + path, data=b"{}", method="POST",
                                         headers={wr.TOKEN_HEADER: token})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        assert post("/launch?game=marathon", token="wrong-wrong-wrong-wrong")[0] == 401
        code, body = post("/launch?game=marathon")
        assert code == 200 and body["ok"], body
        assert body["summary"] == "MARATHON: recording."
        assert launcher.games == ["marathon"]
        # whoami went through with the token; the lookup itself is the PC's
        assert pc_listener.handle_whoami(TOKEN, lookup=lambda: [{"ip": "192.168.1.20", "mac": ""}]) \
            == (200, {"ok": True, "lan": [{"ip": "192.168.1.20", "mac": ""}]})
        assert pc_listener.handle_whoami("nope-nope-nope-nope")[0] == 401
    finally:
        relay.stop()
        pc_listener.stop()


def test_pc_lan_addresses_skip_tailscale_and_loopback():
    import session_start as ss
    out = ss.lan_addresses(ips=["127.0.0.1", "100.90.1.2", "192.168.1.20",
                                "169.254.3.4", "8.8.8.8", "10.0.0.5"],
                           macs={"192.168.1.20": "a4:bb:6d:01:02:0f"})
    assert out == [{"ip": "192.168.1.20", "mac": "a4:bb:6d:01:02:0f"},
                   {"ip": "10.0.0.5", "mac": ""}]


def test_relay_is_stdlib_only():
    import ast
    src = open(os.path.join(BASE, "macmini_relay", "witness_relay.py"), encoding="utf-8").read()
    stdlib = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else None
    if stdlib is None:
        return
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module]
        else:
            continue
        for n in names:
            assert n.split(".")[0] in stdlib | {"__future__"}, n
