"""Full-match recordings: when they start and stop, and for which modes."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auto_record as ar  # noqa: E402

DEPLOY = ["MOLECULAR DISASSEMBLY", "TRANSFER TO PERIMETER"]
SUMMARY = ["RUNNER ELIMINATIONS 3", "COMBATANT ELIMINATIONS 14", "INVENTORY VALUE 9,015"]


class FakeOBS:
    def __init__(self, active=False, refuse=False, path=""):
        self.active, self.refuse, self.path = active, refuse, path
        self.calls = []

    def record_status(self):
        return {"active": self.active, "bytes": 1}

    def start_record(self):
        self.calls.append("start")
        self.active = not self.refuse
        return not self.refuse

    def stop_record(self):
        self.calls.append("stop")
        self.active = False
        return self.path


class Rig:
    """The detection loop at 5 fps on a fake clock and a fake screen."""

    def __init__(self, cfg=None, obs=None, room=True):
        self.cfg = {"record_matches": True, **(cfg or {})}
        self.obs = obs or FakeOBS()
        self.cards, self.notices = [], []
        self.rec = ar.Recorder(self.obs, status=lambda t, k="ok": self.cards.append((t, k)),
                               notice=self.notices.append, room=lambda: room, settle=0)
        self.screen = ["MENU"]
        self.auto = ar.AutoRecorder(self.cfg, self.rec, lambda frac: self.screen)
        self.now = 1000.0

    def play(self, seconds, screen=None, crop=()):
        if screen is not None:
            self.screen = screen
        for _ in range(int(seconds * 5)):
            self.now += 0.2
            self.auto.frame(list(crop), self.now)
        self._drain()

    def _drain(self):
        end = time.time() + 5
        while not self.rec._q.empty() and time.time() < end:
            time.sleep(0.001)
        time.sleep(0.01)

    def kill(self, tag="down", text="RUNNER DOWN +15 XP"):
        self.auto.kill(tag, text, self.now)
        self._drain()

    def end(self):
        self.auto.finish()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(ar.time, "sleep", lambda s, _s=time.sleep: _s(min(s, 0.01)))


def test_a_match_is_recorded_from_deploy_to_summary():
    r = Rig()
    r.play(30)
    assert r.obs.calls == []
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start"]            # one deploy screen, one start
    r.play(300, screen=["AMMO 30"])
    r.play(5, crop=SUMMARY)
    assert r.obs.calls == ["start"]            # the summary stays in the video
    r.play(12)
    assert r.obs.calls == ["start", "stop"]
    r.play(60, screen=["MENU"])
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start", "stop", "start"]
    r.end()
    assert r.obs.calls[-1] == "stop"           # session over, video closed


def test_expedition_read_in_the_menus_is_not_recorded():
    r = Rig()
    r.play(15, screen=["EXPEDITION", "RUN 1", "READY"])
    r.play(6, crop=DEPLOY)
    r.play(200, screen=["AMMO 30"])
    r.play(20, crop=SUMMARY)
    assert r.obs.calls == []
    assert ("Not recording|Expedition", "off") in r.cards


def test_expedition_only_readable_after_deploying_stops_the_recording():
    r = Rig()
    r.play(15)
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start"]
    r.play(15, screen=["EXPED1TION", "RUN SERIES 1/3"])
    assert r.obs.calls == ["start", "stop"]


def test_expedition_is_recorded_when_switched_on():
    r = Rig({"record_expedition": True})
    r.play(15, screen=["EXPEDITION"])
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start"]


def test_a_mode_select_screen_decides_nothing():
    r = Rig()
    r.play(15, screen=["EXPEDITION", "TEAM DEATHMATCH", "RANKED"])
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start"]


def test_a_stale_menu_read_decides_nothing():
    r = Rig()
    r.play(15, screen=["EXPEDITION"])
    r.play(40, screen=["ARMORY"])
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start"]


def test_a_runner_kill_overrules_expedition():
    r = Rig()
    r.play(15, screen=["EXPEDITION"])
    r.play(6, crop=DEPLOY)
    r.kill("finisher", "FINISHER +50 XP")      # robots may well give these
    assert r.obs.calls == []
    r.kill()
    assert r.obs.calls == ["start"]


def test_a_squadmates_runner_kill_overrules_it_too_but_is_not_your_kill():
    r = Rig()
    r.play(15, screen=["EXPEDITION"])
    r.play(6, crop=DEPLOY)
    r.kill("assist", "RUNNER ELIM [ASSIST] +5 XP")
    assert r.obs.calls == ["start"]
    assert r.auto.match["kills"] == []


def test_deathmatch_without_a_deploy_screen_starts_on_a_kill_and_ends_on_victory():
    r = Rig()
    r.play(15, screen=["TEAM DEATHMATCH", "SEARCHING"])
    r.kill()
    assert r.obs.calls == ["start"] and r.auto.mode == "deathmatch"
    r.play(150, screen=["12", "9"])
    assert r.obs.calls == ["start"]
    r.play(30, screen=["VICTORY", "25 - 18"])
    assert r.obs.calls == ["start", "stop"]


def test_each_mode_has_its_own_switch():
    r = Rig({"record_deathmatch": False})
    r.play(15, screen=["TEAM DEATHMATCH"])
    r.kill()
    assert r.obs.calls == []
    r = Rig({"record_extraction": False})
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == []


def test_off_means_off():
    r = Rig({"record_matches": False})
    r.auto.read_tile = lambda frac: pytest.fail("read the screen while off")
    r.play(30)
    r.play(6, crop=DEPLOY)
    r.kill()
    r.end()
    assert r.obs.calls == [] and r.cards == []


def test_the_kill_list_drops_the_xp_number():
    r = Rig()
    r.play(6, crop=DEPLOY)
    r.kill("down", "RUNNER DOWN+15 _")
    assert [k for _, k in r.auto.match["kills"]] == ["RUNNER DOWN"]


def test_switching_it_off_mid_match_closes_the_video():
    r = Rig()
    r.play(6, crop=DEPLOY)
    r.cfg["record_matches"] = False
    r.play(1)
    assert r.obs.calls == ["start", "stop"]


def test_your_own_recording_is_never_touched():
    r = Rig(obs=FakeOBS(active=True))
    r.play(6, crop=DEPLOY)
    r.play(20, crop=SUMMARY)
    r.end()
    assert r.obs.calls == []


def test_a_missed_ending_does_not_merge_two_matches():
    r = Rig()
    r.play(6, crop=DEPLOY)
    r.play(200)
    r.play(6, crop=DEPLOY)
    assert r.obs.calls == ["start", "stop", "start"]


def test_one_garbled_frame_does_not_end_the_video():
    r = Rig()
    r.play(6, crop=DEPLOY)
    r.play(0.2, crop=SUMMARY)
    r.play(60)
    assert r.obs.calls == ["start"]


@pytest.mark.parametrize("obs,room", [(FakeOBS(refuse=True), True), (FakeOBS(), False)])
def test_not_recording_is_said_out_loud(obs, room):
    r = Rig(obs=obs, room=room)
    r.play(6, crop=DEPLOY)
    assert any(c[0].startswith("Not recording|") and c[1] == "warn" for c in r.cards) and r.notices
    r.end()
    assert "stop" not in obs.calls


def test_kill_times_are_saved_next_to_the_video(tmp_path):
    video = tmp_path / "2026-12-23 20-10-05.mkv"
    r = Rig(obs=FakeOBS(path=str(video)))
    r.play(6, crop=DEPLOY)
    t0 = r.auto.match["t0"]
    r.auto.match["kills"] += [(t0 + 192, "RUNNER DOWN"), (t0 + 3725, "RUNNER ELIM")]
    r.end()
    text = (tmp_path / "2026-12-23 20-10-05 kills.txt").read_text(encoding="utf-8")
    assert "03:12  RUNNER DOWN" in text and "1:02:05  RUNNER ELIM" in text


@pytest.mark.parametrize("line,modes", [
    ("EXPEDITION", {"expedition"}), ("EXPED1TION", {"expedition"}),
    ("TEAM DEATH MATCH", {"deathmatch"}), ("EXPEDITE THE DELIVERY", set()),
    ("PRANKED", set()), ("RANKED", {"extraction"}), ("", set())])
def test_reading_the_mode(line, modes):
    assert ar.modes_named([line]) == modes


def test_the_wording_can_be_corrected_in_the_config():
    assert ar.modes_named(["ODYSSEY"], {"expedition": ["ODYSSEY"]}) == {"expedition"}


def test_mid_match_the_extra_reading_stops():
    r = Rig()
    reads = []
    r.auto.read_tile = lambda frac: reads.append(r.now) or []
    r.play(6, crop=DEPLOY)
    r.play(100)
    before = len(reads)
    r.play(300)
    assert len(reads) == before


def test_a_slow_pc_reads_the_mode_less_often():
    r = Rig()
    reads = []
    r.auto.read_tile = lambda frac: reads.append(r.now) or []
    r.play(1)
    r.auto._cost = 1.0
    r.auto._tile_at = r.now
    reads.clear()
    r.play(4.4)
    assert reads == []
    r.play(1)
    assert reads
