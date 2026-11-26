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


def test_each_game_has_its_own_rules():
    c = _Calls()
    cfg = _cfg(games={
        "marathon": {"target": "steam://rungameid/123", "discord": True,
                     "obs_record": True, "launch": True},
        "phantom_blade_zero": {"target": "steam://rungameid/456",
                               "discord": False, "obs_record": False, "launch": True}})
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("phantom_blade_zero")
    assert [s["step"] for s in res["steps"]] == ["game"]
    assert c.log == [("open", "steam://rungameid/456")]
    assert res["summary"] == "PHANTOM BLADE ZERO: launching."
    c.log.clear()
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert [s["step"] for s in res["steps"]] == ["discord", "obs_record", "game"]


def test_a_game_block_without_switches_follows_the_global_ones():
    c = _Calls()
    cfg = _cfg(discord=False, games={"marathon": {"target": "steam://rungameid/123"}})
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert [s["step"] for s in res["steps"]] == ["obs_record", "game"]


def test_a_game_can_turn_a_step_on_that_is_off_globally():
    c = _Calls()
    cfg = _cfg(obs_record=False, games={"marathon": {"target": "steam://rungameid/123",
                                                     "obs_record": True}})
    res = ss.Launcher(lambda: cfg, c.open, c.run, c.obs).run("marathon")
    assert "obs_record" in [s["step"] for s in res["steps"]]


def test_launch_only_game_never_touches_obs_or_its_checks():
    class NoOBS:
        def __getattr__(self, name):
            raise AssertionError(f"OBS touched: {name}")
    c = _Calls()
    cfg = _cfg(games={"pbz": {"target": "steam://rungameid/456",
                              "discord": False, "obs_record": False}})
    res = ss.Launcher(lambda: cfg, c.open, c.run,
                      lambda _c: ss.record_with_checks(NoOBS(), _c)).run("pbz")
    assert res["ok"] and [s["step"] for s in res["steps"]] == ["game"]


def test_game_rules_shapes():
    opts = ss.options(_cfg(games={"a": "steam://rungameid/1", "b": {"launch": False},
                                  "c": None}))
    assert ss.game_rules(opts, "a") == {"target": "steam://rungameid/1", "discord": True,
                                        "obs_record": True, "launch": True}
    assert ss.game_rules(opts, "b")["launch"] is False
    assert ss.game_rules(opts, "c")["target"] == ""
    assert ss.game_rules(opts, "missing") is None
    assert ss.game_rules(opts, "../x") is None


def test_shipped_config_has_marathon_full_and_phantom_blade_zero_launch_only():
    import yaml
    with open(os.path.join(BASE, "config.yaml"), encoding="utf-8") as f:
        games = yaml.safe_load(f)["session_start_options"]["games"]
    assert games["marathon"] == {"target": "steam://rungameid/3065800", "discord": True, "obs_record": True,
                                 "launch": True}
    assert games["phantom_blade_zero"] == {"target": "steam://rungameid/4115450", "discord": False,
                                           "obs_record": False, "launch": True}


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
        assert code == 200 and body["ok"] is True and body["started"] is True
        assert [st["step"] for st in body["steps"]] == ["discord", "obs_record", "game"]
        assert body["summary"] == "MARATHON: recording."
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
        assert code == 200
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
    assert lis.handle_launch(TOKEN, "marathon")[0] == 200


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


# ---- recording only, with checks first ------------------------------------

def test_nothing_can_start_a_stream():
    for name in ("session_start.py", "obs_client.py", "main.py"):
        with open(os.path.join(BASE, name), encoding="utf-8") as f:
            src = f.read().lower()
        for bad in ("start_stream", "startstream", "toggle_stream",
                    "togglestream", "--startstreaming"):
            assert bad not in src, (name, bad)


def _png(noisy):
    import io
    import numpy as np
    from PIL import Image
    rng = np.random.default_rng(1)
    arr = (rng.integers(0, 255, (90, 160, 3)) if noisy
           else np.zeros((90, 160, 3))).astype("uint8")
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, "PNG")
    return buf.getvalue()


class FakeOBS:
    """Stands in for OBSClient: the methods record_with_checks uses."""

    def __init__(self, recording=False, picture=True, kinds=("monitor_capture",),
                 inputs=(("Desktop Audio", False), ("Mic/Aux", False)),
                 levels=None, writes=True):
        self.recording, self.picture, self.kinds = recording, picture, list(kinds)
        self.inputs = None if inputs is None else [
            {"name": n, "muted": m} for n, m in inputs]
        self.levels = {"Desktop Audio": 0.2, "Mic/Aux": 0.05} if levels is None else levels
        self.writes = writes
        self.calls = []

    def record_status(self):
        return {"active": self.recording, "bytes": 4096 if self.recording and self.writes else 0}

    def start_record(self):
        self.calls.append("start_record")
        self.recording = True
        return True

    def get_scene_screenshot(self, width=480):
        return _png(self.picture)

    def get_scene_input_kinds(self):
        return self.kinds

    def audio_inputs(self):
        return self.inputs

    def sample_audio_levels(self, names, seconds=2.0):
        self.calls.append(("meters", sorted(names), seconds))
        return None if self.levels == "unreadable" else {n: self.levels.get(n, 0.0) for n in names}


def _statuses(res):
    return [(c["check"], c["status"]) for c in res["checks"]]


def test_all_good_records_and_confirms_the_file():
    obs = FakeOBS()
    res = ss.record_with_checks(obs, _cfg(), sleep=lambda _s: None)
    assert res["error"] == ""
    assert _statuses(res) == [("video", "ok"), ("Desktop Audio", "ok"),
                              ("Mic/Aux", "ok"), ("recording", "ok")]
    assert obs.calls[-1] == "start_record"
    assert obs.calls[0] == ("meters", ["Desktop Audio", "Mic/Aux"], 2.0)


def test_muted_mic_and_black_display_warn_but_still_record():
    obs = FakeOBS(picture=False, inputs=(("Desktop Audio", False), ("Mic/Aux", True)))
    res = ss.record_with_checks(obs, _cfg(), sleep=lambda _s: None)
    assert res["error"] == ""
    assert ("video", "warn") in _statuses(res)
    assert ("Mic/Aux", "warn") in _statuses(res)
    assert "start_record" in obs.calls
    # a muted input isn't listened to
    assert ("meters", ["Desktop Audio"], 2.0) in obs.calls


def test_record_if_checks_fail_false_holds_the_recording():
    obs = FakeOBS(inputs=(("Mic/Aux", True),))
    cfg = _cfg(record_if_checks_fail=False)
    res = ss.record_with_checks(obs, cfg, sleep=lambda _s: None)
    assert res["error"] == "not recording: Mic/Aux is muted"
    assert "start_record" not in obs.calls


def test_quiet_audio_and_game_capture_before_the_game_are_notes_not_warnings():
    obs = FakeOBS(picture=False, kinds=("game_capture",), levels={})
    res = ss.record_with_checks(obs, _cfg(), sleep=lambda _s: None)
    assert _statuses(res) == [("video", "info"), ("Desktop Audio", "info"),
                              ("Mic/Aux", "info"), ("recording", "ok")]


def test_no_audio_sources_is_a_warning():
    res = ss.record_with_checks(FakeOBS(inputs=()), _cfg(), sleep=lambda _s: None)
    assert ("audio", "warn") in _statuses(res)


def test_a_running_recording_is_left_alone_and_not_rechecked():
    obs = FakeOBS(recording=True)
    res = ss.record_with_checks(obs, _cfg(), sleep=lambda _s: None)
    assert _statuses(res) == [("recording", "ok")]
    assert obs.calls == []


def test_recording_that_writes_nothing_is_flagged():
    obs = FakeOBS(writes=False)
    res = ss.record_with_checks(obs, _cfg(), sleep=lambda _s: None)
    assert res["checks"][-1] == {"check": "recording", "status": "warn",
                                 "detail": "recording, but no data written yet"}


def test_checks_switch_off_skips_them():
    cfg = _cfg()
    cfg["session_start_checks"] = False
    obs = FakeOBS(picture=False)
    res = ss.record_with_checks(obs, cfg, sleep=lambda _s: None)
    assert res == {"error": "", "checks": []}
    assert obs.calls == ["start_record"]


def test_summary_line_names_warnings_and_notes():
    res = {"game": "marathon", "steps": [
        {"step": "discord", "ok": True, "detail": ""},
        {"step": "obs_record", "ok": True, "detail": "", "checks": [
            ss._check("video", "ok", "OBS is showing a picture"),
            ss._check("Mic/Aux", "warn", "Mic/Aux is muted"),
            ss._check("Desktop Audio", "info", "Desktop Audio is quiet")]},
        {"step": "game", "ok": True, "detail": ""}]}
    assert ss.summarize(res) == ("MARATHON: recording. WARNING Mic/Aux is muted. "
                                 "Note: Desktop Audio is quiet.")


def test_obs_client_lists_audio_sources_and_skips_silent_ones():
    class Refused(Exception):
        pass
    obs_client._REQUEST_ERROR = Refused

    class Fake:
        def get_special_inputs(self):
            return SimpleNamespace(desktop1="Desktop Audio", desktop2=None,
                                   mic1="Mic/Aux", mic2=None, mic3=None, mic4=None)

        def get_current_program_scene(self):
            return SimpleNamespace(current_program_scene_name="Gameplay")

        def get_scene_item_list(self, scene):
            return SimpleNamespace(scene_items=[
                {"sourceName": "Display", "inputKind": "monitor_capture", "sceneItemEnabled": True},
                {"sourceName": "Game Audio", "inputKind": "wasapi_process_output_capture",
                 "sceneItemEnabled": True},
                {"sourceName": "Hidden Mic", "inputKind": "wasapi_input_capture",
                 "sceneItemEnabled": False}])

        def get_input_mute(self, name):
            if name == "Display":
                raise Refused("no audio")
            return SimpleNamespace(input_muted=(name == "Mic/Aux"))

    try:
        c = obs_client.OBSClient()
        c._client = Fake()
        assert c.audio_inputs() == [{"name": "Desktop Audio", "muted": False},
                                    {"name": "Mic/Aux", "muted": True},
                                    {"name": "Game Audio", "muted": False}]
    finally:
        obs_client._REQUEST_ERROR = None


def test_obs_client_reads_peaks_from_the_volume_meter_event(monkeypatch):
    pytest.importorskip("obsws_python")
    import obsws_python

    class FakeEvents:
        def __init__(self, **kw):
            self.kw = kw
            self.callback = SimpleNamespace(register=self._register)
            self.base_client = SimpleNamespace(ws=SimpleNamespace(close=lambda: None))
            self.worker = SimpleNamespace(join=lambda timeout=None: None)

        def _register(self, fn):
            fn(SimpleNamespace(inputs=[
                {"inputName": "Mic/Aux", "inputLevelsMul": [[0.01, 0.02, 0.03], [0.0, 0.04, 0.0]]},
                {"inputName": "Other", "inputLevelsMul": [[1, 1, 1]]}]))

    monkeypatch.setattr(obsws_python, "EventClient", FakeEvents)
    monkeypatch.setattr(obs_client.time, "sleep", lambda _s: None)
    c = obs_client.OBSClient()
    assert c.sample_audio_levels(["Mic/Aux", "Desktop Audio"], 2.0) == {
        "Mic/Aux": 0.04, "Desktop Audio": 0.0}


def test_listener_launch_only_tag_over_http():
    c = _Calls()
    cfg = _cfg(games={"phantom_blade_zero": {"target": "steam://rungameid/456",
                                             "discord": False, "obs_record": False}})
    lis = _listener(cfg, c)
    try:
        code, body = _post(lis, "/launch?game=phantom_blade_zero")
        assert code == 200 and body["ok"]
        assert body["summary"] == "PHANTOM BLADE ZERO: launching."
        assert c.log == [("open", "steam://rungameid/456")]
        assert _post(lis, "/launch?game=marathon")[0] == 404
    finally:
        lis.stop()
