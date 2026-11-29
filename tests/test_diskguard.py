import os
import sys
import subprocess
import threading
import time
from pathlib import Path

import pytest

from agentpipe import diskguard, proc
from agentpipe.config import Target


def target(tmp_path: Path, **kw) -> Target:
    t = Target("t", tmp_path, "o/r", "main", ["c"], ".", "true", "", [], tmp_path / "work")
    t.work_dir.mkdir(parents=True, exist_ok=True)
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def guard(t, *, free=100.0, cache=0.0, busy=True):
    logs, exits = [], []
    g = diskguard.Guard(lambda: t, lambda: cache, lambda: busy, logs.append, exit_fn=exits.append)
    g.read = lambda: diskguard.Reading(free if (t.disk_hold_gb or t.disk_abort_gb) else None,
                                       "/mnt/c", cache if (t.cache_abort_gb or t.cache_max_gb) else None)
    return g, logs, exits


@pytest.fixture(autouse=True)
def no_real_kill(monkeypatch):
    killed = []
    monkeypatch.setattr(diskguard, "kill_all_below", lambda root, spare=frozenset(): killed.append(root) or 3)
    yield killed
    proc.FROZEN.clear()


def test_holds_under_the_hold_line_and_lifts_only_past_its_margin(tmp_path):
    t = target(tmp_path, disk_hold_gb=20)
    g, logs, exits = guard(t, free=19)
    g.check()
    assert g.hold and "starting nothing new" in logs[-1]
    g.read = lambda: diskguard.Reading(21, "/mnt/c", None)  # over the line, inside the margin
    g.check()
    assert g.hold
    g.read = lambda: diskguard.Reading(22.5, "/mnt/c", None)
    g.check()
    assert g.hold is None and "lifted" in logs[-1] and not exits


def test_cache_over_its_cap_holds_only_while_jobs_hold_it(tmp_path):
    t = target(tmp_path, cache_max_gb=15)
    g, _, _ = guard(t, cache=20, busy=True)
    g.check()
    assert g.hold and "held by running jobs" in g.hold
    g.busy = lambda: False  # cap_cache can delete it all now
    g.check()
    assert g.hold is None


def test_abort_under_the_abort_line_kills_clears_build_dirs_and_exits(tmp_path, no_real_kill):
    t = target(tmp_path, disk_hold_gb=20, disk_abort_gb=12)
    for d in ("target/impl-0/debug", "tmp/impl-0"):
        (t.work_dir / d).mkdir(parents=True)
    (t.work_dir / "state.json").write_text("{}")
    g, logs, exits = guard(t, free=11)
    g.check()
    assert exits == [diskguard.ABORT_EXIT] and no_real_kill == [os.getpid()]
    assert proc.FROZEN.is_set()
    assert not list((t.work_dir / "target").iterdir()) and not list((t.work_dir / "tmp").iterdir())
    assert (t.work_dir / "state.json").exists()  # work resumes from it
    assert "under disk_abort_gb 12" in (t.work_dir / diskguard.ABORT_FILE).read_text()
    assert any("DISK ABORT" in l for l in logs)


def test_cache_over_its_abort_line_aborts(tmp_path):
    t = target(tmp_path, cache_max_gb=15, cache_abort_gb=30)
    g, _, exits = guard(t, cache=31)
    g.check()
    assert exits == [diskguard.ABORT_EXIT]


def test_over_an_abort_line_with_nothing_running_only_holds(tmp_path):
    t = target(tmp_path, disk_abort_gb=12)
    g, _, exits = guard(t, free=5, busy=False)
    g.check()
    assert not exits and g.hold and "disk_abort_gb" in g.hold


def test_frozen_commands_block_until_the_process_exits():
    proc.FROZEN.set()
    done = threading.Event()
    th = threading.Thread(target=lambda: (proc.run([sys.executable, "-c", "pass"]), done.set()), daemon=True)
    th.start()
    assert not done.wait(0.5)
    r = proc.run([sys.executable, "-c", "print(1)"], unfrozen=True)  # the guard's own commands run
    assert r.out.strip() == "1"


def test_descendants_spares_a_successor_and_its_tree(monkeypatch):
    if os.name == "nt":
        pytest.skip("reads /proc")
    me = os.getpid()
    a = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    b = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        found = diskguard.descendants(me)
        assert a.pid in found and b.pid in found
        assert b.pid not in diskguard.descendants(me, {b.pid}) and a.pid in diskguard.descendants(me, {b.pid})
    finally:
        a.kill(), b.kill()


def test_vhdx_slack_counts_room_left_in_the_disk_file(tmp_path, monkeypatch):
    class Vhdx:  # a real 40 GB file would take 40 GB on NTFS
        def stat(self):
            return type("S", (), {"st_size": 40 * diskguard.GB})()
    f = Vhdx()
    usage = type("U", (), {"total": 1000 * diskguard.GB, "free": 920 * diskguard.GB, "used": 30 * diskguard.GB})()
    monkeypatch.setattr(diskguard.shutil, "disk_usage", lambda p: usage)
    assert diskguard.vhdx_slack_gb(f) == pytest.approx(10)  # 40 GB file, 30 GB used in it
