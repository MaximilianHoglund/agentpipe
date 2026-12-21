"""Non-ASCII log lines on Windows: the dispatcher's output must not fail on cp1252 streams."""
import io
import subprocess
import sys

from agentpipe import cli, service


def test_utf8_streams_lets_a_cp1252_stdout_take_japanese(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))
    cli.utf8_streams()
    print("start implement vocaloid-music-quiz/3.1: 千本桜/Senbonzakura")
    stream.flush()
    assert "千本桜".encode("utf-8") in raw.getvalue()


def test_utf8_streams_leaves_streams_it_cannot_reconfigure(monkeypatch):
    plain = io.StringIO()  # no reconfigure()
    monkeypatch.setattr(sys, "stdout", plain)
    cli.utf8_streams()
    print("千本桜")
    assert plain.getvalue() == "千本桜\n"


def test_hidden_dispatcher_gets_utf8_io_encoding(monkeypatch, tmp_path):
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen.update(kw)
            self.pid = 4242

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert service.start("vocaloid", tmp_path, tmp_path / "pipeline.toml") == 4242
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8:backslashreplace"
    assert "PATH" in seen["env"] or "Path" in seen["env"]  # the rest of the environment is kept
