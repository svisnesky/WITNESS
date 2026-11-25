"""NFC session start: a phone tap opens Discord, starts OBS recording and
launches a game. Off by default, token-locked, Tailscale-only by default, and
it can only launch games config.yaml lists. No Windows, OBS, Discord or Steam
needed: every outside effect is a stub."""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
import yaml

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import obs_client  # noqa: E402
import session_start as ss  # noqa: E402
import webserver  # noqa: E402

TOKEN = "t" * 24


def _cfg(**opts):
    o = {"token": TOKEN, "host": "127.0.0.1", "port": 0,
         "games": {"marathon": "steam://rungameid/123"}}
    o.update(opts)
    return {"session_start": True, "session_start_options": o}


class _Calls:
    def __init__(self):
        self.log = []

    def open(self, target):
        self.log.append(("open", target))

    def run(self, cmd):
        self.log.append(("run", list(cmd)))

    def obs(self, cfg):
        self.log.append(("obs", None))
        return ""


@pytest.fixture(autouse=True)
def _no_listener_left_running():
    yield
    ss.shutdown()


@pytest.fixture(autouse=True)
def _no_real_discord(monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)


# ---- off by default, everywhere ------------------------------------------

def test_off_by_default_in_code_config_and_dashboard():
    assert ss.enabled({}) is False
    with open(os.path.join(BASE, "config.yaml"), encoding="utf-8") as f:
        shipped = yaml.safe_load(f)
    assert shipped["session_start"] is False
    assert shipped["session_start_options"]["token"] == ""
    assert shipped["session_start_options"]["host"] == "tailscale"
    assert webserver.SETTINGS["session_start"] == (False, bool)
    assert "session_start" in dict(webserver.SETTINGS_META)


def test_dashboard_row_has_a_hover_label_and_help_covers_it():
    assert webserver.SETTINGS_TIPS["session_start"]
    assert "data-tip" in webserver.PAGE
    assert "Session start from your phone" in webserver.PAGE


def test_sync_does_nothing_when_off():
    assert ss.sync({"session_start": False}) == "off"
    assert ss._listener is None


def test_sync_refuses_to_listen_without_a_long_token(capsys):
    assert ss.sync(_cfg(token="short")) == "no token"
    assert ss._listener is None
    assert "16+ characters" in capsys.readouterr().out


# ---- where it listens ------------------------------------------------------

def test_default_host_is_tailscale_and_falls_back_to_loopback():
    assert ss.resolve_host("tailscale", ts_lookup=lambda: "100.101.102.103") == "100.101.102.103"
    assert ss.resolve_host("tailscale", ts_lookup=lambda: "") == "127.0.0.1"
    assert ss.resolve_host("", ts_lookup=lambda: "") == "127.0.0.1"
    assert ss.resolve_host("localhost") == "127.0.0.1"
    assert ss.resolve_host("not a host!") == "127.0.0.1"
    assert ss.resolve_host("100.64.0.5") == "100.64.0.5"


def test_tailscale_ip_picks_only_the_cgnat_address():
    assert ss.tailscale_ip(["192.168.1.20", "100.88.1.2", "10.0.0.4"]) == "100.88.1.2"
    assert ss.tailscale_ip(["192.168.1.20", "100.200.0.1"]) == ""   # outside 100.64/10
    assert ss.tailscale_ip([]) == ""


def test_sync_never_binds_every_interface_by_default():
    cfg = _cfg(host="tailscale")
    assert ss.sync(cfg, ts_lookup=lambda: "") == "running"
    assert ss._listener.bound[0] == "127.0.0.1"


# ---- tokens and targets ----------------------------------------------------

def test_token_compare():
    assert ss.token_ok(TOKEN, TOKEN)
    assert not ss.token_ok("x" + TOKEN[1:], TOKEN)
    assert not ss.token_ok("", "")
    assert not ss.token_ok("short", "short")      # a short configured token never matches


def test_only_steam_links_and_real_exes_launch(tmp_path):
    assert ss.target_problem("steam://rungameid/123") == ""
    assert ss.target_problem("") == "no launch target set"
    assert "only steam://" in ss.target_problem("https://example.invalid/x")
    assert ss.target_problem("steam://run/1 & calc") != ""
    assert "not a steam://" in ss.target_problem("C:/Windows/notepad.txt")
    assert "does not exist" in ss.target_problem(str(tmp_path / "nope.exe"))
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    assert ss.target_problem(str(exe)) == ""


# ---- what a launch does ---------------------------------------------------

def test_launch_runs_discord_then_obs_then_game_in_order():
    c = _Calls()
    cfg = _cfg()
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert res["ok"] is True
    assert [s["step"] for s in res["steps"]] == ["discord", "obs_record", "game"]
    assert c.log == [("open", "discord://"), ("obs", None),
                     ("open", "steam://rungameid/123")]


def test_discord_uses_its_own_launcher_when_installed(tmp_path, monkeypatch):
    upd = tmp_path / "Discord" / "Update.exe"
    upd.parent.mkdir()
    upd.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    c = _Calls()
    cfg = _cfg(obs_record=False, launch_game=False)
    ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert c.log == [("run", [str(upd), "--processStart", "Discord.exe"])]


def test_each_step_has_its_own_switch():
    c = _Calls()
    cfg = _cfg(discord=False, obs_record=False)
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert [s["step"] for s in res["steps"]] == ["game"]
    assert c.log == [("open", "steam://rungameid/123")]


def test_a_blank_game_target_is_reported_not_guessed():
    c = _Calls()
    cfg = _cfg(games={"marathon": ""})
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert res["ok"] is False
    assert res["steps"][-1] == {"step": "game", "ok": False,
                                "detail": "marathon: no launch target set"}
    assert ("open", "steam://rungameid/123") not in c.log


def test_a_failed_step_does_not_stop_the_next():
    c = _Calls()
    cfg = _cfg()
    res = ss.Launcher(lambda: cfg, c.open, c.run,
                      lambda _cfg: "OBS did not answer").run("marathon")
    assert [s["ok"] for s in res["steps"]] == [True, False, True]
    assert c.log[-1] == ("open", "steam://rungameid/123")


def test_obs_record_starts_recording_and_leaves_a_live_one_alone():
    class Fake:
        def __init__(self, active):
            self.active, self.starts = active, 0

        def get_record_status(self):
            return SimpleNamespace(output_active=self.active)

        def start_record(self):
            self.starts += 1

    for active, starts in ((False, 1), (True, 0)):
        c = obs_client.OBSClient()
        c._client = Fake(active)
        assert c.start_record() is True
        assert c._client.starts == starts
    assert obs_client.DryRunOBS().start_record() is True


# ---- the HTTP listener ----------------------------------------------------

def _listener(cfg, calls):
    lis = ss.Listener(lambda: cfg, ss.Launcher(lambda: cfg, calls.open, calls.run,
                                               calls.obs), background=False)
    lis.start("127.0.0.1", 0)
    return lis


def _post(lis, path="/launch?game=marathon", token=TOKEN, body=None, headers=None):
    url = f"http://127.0.0.1:{lis.bound[1]}{path}"
    h = {"Content-Type": "application/json"}
    if token is not None:
        h[ss.TOKEN_HEADER] = token
    h.update(headers or {})
    data = json.dumps(body).encode() if body is not None else b""
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_listener_end_to_end():
    c = _Calls()
    lis = _listener(_cfg(), c)
    try:
        assert _post(lis, token="wrong-token-wrong-token")[0] == 401
        assert _post(lis, token=None)[0] == 401
        assert c.log == []
        assert _post(lis, path="/launch?game=fortnite")[0] == 404
        assert _post(lis, path="/launch?game=../../x")[0] == 404
        code, body = _post(lis)
        assert (code, body) == (202, {"ok": True, "game": "marathon", "started": True})
        assert len(c.log) == 3
        code, body = _post(lis)                     # the same tag read twice
        assert code == 200 and body["repeat"] is True
        assert len(c.log) == 3
        assert lis.last_result["ok"] is True
    finally:
        lis.stop()


def test_listener_accepts_bearer_and_json_body():
    c = _Calls()
    lis = _listener(_cfg(), c)
    try:
        code, _ = _post(lis, path="/launch", token=None, body={"game": "MARATHON"},
                        headers={"Authorization": "Bearer " + TOKEN})
        assert code == 202
    finally:
        lis.stop()


def test_get_cannot_launch_and_health_says_nothing():
    lis = _listener(_cfg(), _Calls())
    try:
        base = f"http://127.0.0.1:{lis.bound[1]}"
        with urllib.request.urlopen(base + "/health", timeout=5) as r:
            assert json.loads(r.read()) == {"ok": True}
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/launch?game=marathon", timeout=5)
        assert e.value.code == 405
    finally:
        lis.stop()


def test_switched_off_while_running_refuses():
    cfg = _cfg()
    lis = _listener(cfg, _Calls())
    try:
        cfg["session_start"] = False
        assert _post(lis)[0] == 503
    finally:
        lis.stop()


def test_too_many_bad_tokens_locks_for_a_minute():
    now = [1000.0]
    c = _Calls()
    cfg = _cfg()
    lis = ss.Listener(lambda: cfg, ss.Launcher(lambda: cfg, c.open, c.run, c.obs),
                      clock=lambda: now[0], background=False)
    for _ in range(ss.BAD_TOKEN_LIMIT):
        assert lis.handle_launch("nope", "marathon")[0] == 401
    assert lis.handle_launch(TOKEN, "marathon")[0] == 429   # even the right token
    now[0] += ss.BAD_TOKEN_WINDOW + 1
    assert lis.handle_launch(TOKEN, "marathon")[0] == 202


# ---- the dashboard switch -------------------------------------------------

def test_dashboard_toggle_starts_and_stops_the_listener():
    cfg = _cfg()
    cfg["session_start"] = False
    st = webserver.LiveState()
    st.bind_config(cfg, None)
    st.apply_settings({"session_start": True})
    assert ss._listener is not None
    st.apply_settings({"session_start": False})
    assert ss._listener is None


# ---- WITNESS rules --------------------------------------------------------

def test_no_game_memory_or_input_apis():
    with open(os.path.join(BASE, "session_start.py"), encoding="utf-8") as f:
        src = f.read()
    for bad in ("ReadProcessMemory", "WriteProcessMemory", "OpenProcess",
                "SendInput", "keybd_event", "mouse_event", "pyautogui",
                "pynput", "keyboard.", "win32api", "ctypes"):
        assert bad not in src, bad
    assert not re.search(r"https?://", src)
