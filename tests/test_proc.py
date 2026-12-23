import os
import subprocess
import sys
import time

import pytest

from agentpipe import proc


def test_timeout_kills_grandchildren_that_hold_the_output_open(tmp_path):
    # A shell whose grandchild keeps stdout open: subprocess.run's timeout waited for it.
    script = tmp_path / "spawn.py"
    script.write_text("import subprocess, sys\n"
                      "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']).wait()\n")
    start = time.monotonic()
    r = proc.run(f'"{sys.executable}" "{script}"', timeout=2, check=False, shell=True)
    assert r.code == proc.TIMEOUT_CODE
    assert time.monotonic() - start < 20


def test_run_returns_output_and_passes_input():
    r = proc.run([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], input="hi")
    assert r.ok and r.out.strip() == "HI"


def test_a_program_only_the_env_path_has_is_found(tmp_path):
    # Windows' CreateProcess searched the dispatcher's PATH, not env's: cargo, which only the
    # target's env adds, failed with WinError 2.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if sys.platform == "win32":
        (bin_dir / "envonly.bat").write_text("@echo found\n")
    else:
        prog = bin_dir / "envonly"
        prog.write_text("#!/bin/sh\necho found\n")
        prog.chmod(0o755)
    env = {**os.environ, "PATH": str(bin_dir)}
    assert proc.run(["envonly"], env=env).out.strip() == "found"


def test_tail_keeps_stdouts_end_when_stderr_is_long():
    from agentpipe.proc import Result
    r = Result(101, "build ok\ntest foo ... FAILED\ncheck failed: tests", "Compiling x\n" * 2000)
    t = r.tail(600)
    assert t.endswith("check failed: tests") and "test foo ... FAILED" in t and len(t) <= 602


@pytest.mark.skipif(sys.platform != "win32", reason="Windows error dialogs")
def test_commands_inherit_that_windows_error_dialogs_are_off():
    # In its own process, started from error mode 0: the mode is process-wide, and pytest's own
    # may already be set. The command goes through a shell, as a target's gate does.
    child = "import ctypes; print(ctypes.windll.kernel32.GetErrorMode())"
    script = ("import ctypes, sys; from agentpipe import proc; ctypes.windll.kernel32.SetErrorMode(0)\n"
              f"cmd = f'\"{{sys.executable}}\" -c \"{child}\"'\n"
              "print(proc.run(cmd, shell=True).out.strip()); proc.no_error_dialogs()\n"
              "print(proc.run(cmd, shell=True).out.strip())")
    before, after = map(int, proc.run([sys.executable, "-c", script]).out.split())
    assert before & 3 == 0 and after & 3 == 3


def test_the_dispatcher_turns_error_dialogs_off_before_it_runs(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from agentpipe import cli
    order = []
    target = SimpleNamespace(name="demo", work_dir=tmp_path)
    monkeypatch.setattr(cli.config_mod, "load",
                        lambda _: SimpleNamespace(targets={"demo": target}, runs_here=lambda _: True))
    monkeypatch.setattr(cli.proc, "no_error_dialogs", lambda: order.append("dialogs off"))
    monkeypatch.setattr(cli, "Pipeline", lambda *_: SimpleNamespace(
        watch_config=lambda *_: None, run_forever=lambda once: order.append("run")))
    assert cli.main(["run", "demo"]) == 0
    assert order == ["dialogs off", "run"]
