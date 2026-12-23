"""A clip trimmed only at its END has to be cut, not just timed as if it were.

The duration was shortened but ffmpeg still got the whole clip, because the trim
arguments were only added for a start above 0. The clip's sound then played on
under whatever came next."""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import match_reel  # noqa: E402


@pytest.mark.parametrize("transitions", [True, False])
def test_out_only_trim_reaches_ffmpeg(tmp_path, monkeypatch, transitions):
    clips = [tmp_path / "a.mp4", tmp_path / "b.mp4"]
    for c in clips:
        c.write_bytes(b"x")
    cmds = []

    def run(cmd, *a, **k):
        cmds.append(cmd)
        out = tmp_path / "out.mp4"
        out.write_bytes(b"x")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(match_reel, "_run", run)
    monkeypatch.setattr(match_reel, "probe_duration", lambda p, f: 30.0)
    assert match_reel.build_match_reel(
        [{"path": str(clips[0]), "to": 12.0}, {"path": str(clips[1])}],
        str(tmp_path / "out.mp4"), "ffmpeg", "T", 2, [], transitions=transitions,
        chyrons=False, render_encoder="cpu", dedupe=False, potg_enabled=False)
    cmd = next(c for c in cmds if "-filter_complex" in c)
    a, b = cmd.index(str(clips[0])), cmd.index(str(clips[1]))
    assert cmd[a - 5:a] == ["-ss", "0.000", "-t", "12.000", "-i"]
    assert cmd[b - 1] == "-i" and cmd[b - 2] != "12.000"      # untrimmed: whole
