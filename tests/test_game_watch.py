"""Starting and stopping with the game."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import game_watch as gw  # noqa: E402


class PC:
    """The watcher against a fake game, a fake session and a fake clock."""

    def __init__(self, monkeypatch, cfg=None, clicked=True):
        self.cfg = {"auto_start": True, **(cfg or {})}
        self.up = False
        self.now = 0.0
        self.running = self.alive = self.fail = False
        self.log, self.cards = [], []
        self.thread = self
        monkeypatch.setattr(gw, "game_running", lambda exe: self.up)
        monkeypatch.setattr(gw, "set_open_with_windows", lambda on: self.log.append(on))
        monkeypatch.setattr(gw.threading, "Thread", lambda target, **k: type(
            "T", (), {"start": staticmethod(target)}))
        self.w = gw.Watcher(self.cfg, self, self,
                            status=lambda t, k="ok": self.cards.append((t, k)),
                            ask=lambda: self.log.append("asked") or clicked)

    def is_alive(self):
        return self.alive

    def start(self):
        self.log.append("start")
        self.running = self.alive = not self.fail

    def stop(self):
        self.log.append("stop")
        self.running = self.alive = False

    def wait(self, seconds):
        for _ in range(int(seconds / gw.POLL_SECONDS)):
            self.now += gw.POLL_SECONDS
            self.w.poll(self.now)
        return [x for x in self.log if isinstance(x, str)]


def test_starts_with_the_game_and_stops_five_minutes_after(monkeypatch):
    pc = PC(monkeypatch)
    assert pc.wait(60) == []
    pc.up = True
    assert pc.wait(600) == ["start"]
    assert ("WITNESS is on|Watching for kills", "ok") in pc.cards
    pc.up = False
    assert pc.wait(290) == ["start"]
    assert pc.wait(30) == ["start", "stop"]
    pc.up = True
    assert pc.wait(30) == ["start", "stop", "start"]


def test_a_crash_and_restart_keeps_the_session(monkeypatch):
    pc = PC(monkeypatch)
    for up, secs in ((True, 60), (False, 120), (True, 600)):
        pc.up = up
        pc.wait(secs)
    assert pc.wait(5) == ["start"]


def test_stop_pressed_mid_game_stays_stopped(monkeypatch):
    pc = PC(monkeypatch)
    pc.up = True
    pc.wait(60)
    pc.running = pc.alive = False
    assert pc.wait(600) == ["start"]
    pc.up = False
    assert pc.wait(600) == ["start"]


def test_a_session_you_started_is_yours_to_stop(monkeypatch):
    pc = PC(monkeypatch)
    pc.running = pc.alive = True
    pc.up = True
    pc.wait(60)
    pc.up = False
    assert pc.wait(3600) == []


def test_not_knowing_is_not_closed(monkeypatch):
    pc = PC(monkeypatch)
    pc.up = True
    pc.wait(60)
    pc.up = None
    assert pc.wait(3600) == ["start"]


def test_waits_for_the_last_recap(monkeypatch):
    pc = PC(monkeypatch)
    pc.alive, pc.up = True, True
    assert pc.wait(60) == []
    pc.alive = False
    assert pc.wait(10) == ["start"]


def test_a_failed_start_is_said_once(monkeypatch):
    pc = PC(monkeypatch)
    pc.fail = pc.up = True
    assert pc.wait(300) == ["start"]
    assert pc.cards == [("WITNESS is off|It couldn't start. Open it to see why", "warn")]


def test_a_slow_start_that_outlives_the_game_still_gets_stopped(monkeypatch):
    pc = PC(monkeypatch)
    pc.up = True
    pc.start = lambda: (pc.log.append("start"), setattr(pc, "alive", True))
    pc.wait(10)
    pc.up = False
    pc.wait(600)
    pc.running = True
    assert pc.wait(10) == ["start", "stop"]


@pytest.mark.parametrize("clicked,log", [(True, ["asked", "start"]), (False, ["asked"])])
def test_ask_first(monkeypatch, clicked, log):
    pc = PC(monkeypatch, {"auto_start_ask": True}, clicked)
    pc.up = True
    assert pc.wait(120) == log
    pc.up = False
    assert pc.wait(600) == log + (["stop"] if clicked else [])


def test_off_never_starts_and_switching_on_mid_game_does(monkeypatch):
    pc = PC(monkeypatch, {"auto_start": False})
    pc.up = True
    assert pc.wait(120) == []
    pc.cfg["auto_start"] = True
    assert pc.wait(10) == ["start"]


def test_startup_list_follows_the_switch(monkeypatch):
    pc = PC(monkeypatch, {"auto_start": False})
    pc.wait(30)
    pc.cfg["open_with_windows"] = True
    pc.wait(30)
    assert pc.log == [False, True]


def test_which_program():
    assert gw.game_exe({}) == "Marathon.exe"
    assert gw.game_exe({"game_exe": "C:\\Games\\Foo.exe"}) == "Foo.exe"
    assert gw.game_exe({"game": "apex"}) == ""


def test_both_are_off_until_asked():
    import webserver
    for k in ("auto_start", "open_with_windows", "record_matches", "record_expedition"):
        assert webserver.SETTINGS[k][0] is False
