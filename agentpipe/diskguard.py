"""A hard bound on how much disk one dispatcher run can take (Max, 2026-11-29).

`cap_cache` deletes only idle slots' build dirs, once per sync, and a stop request lets running
jobs finish. Neither stops a run whose busy slots keep building: on 2026-11-26 the laptop's C:
fell ~2 GB/min while a drain stop waited on 5 jobs, and hit 0 (the vhdx reached 99 GB). So a
thread here checks every `CHECK_SECONDS`, whatever the tick loop is doing:

- **hold**: headroom under `disk_hold_gb`, or the build cache over `cache_max_gb` while busy
  slots hold it, starts nothing new until it recovers (the tick reads `Guard.hold`);
- **abort**: headroom under `disk_abort_gb`, or the cache over `cache_abort_gb`, freezes the job
  threads, kills every process the dispatcher started, deletes the slot build dirs and exits.
  Like a crash, work resumes from state.json on the next start; nothing the killed jobs would
  have reported (a gate "failure" from a killed build) reaches GitHub.

Headroom is the least free space over the work dir and `disk_paths`. With `vhdx` set (WSL), the
room left inside the virtual disk file counts too: deleting in WSL frees space there, never on
C:, and WSL reuses it before the file grows again.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from agentpipe import proc

GB = 2**30
CHECK_SECONDS = 30
HOLD_MARGIN_GB = 2.0  # a hold lifts only this far above its line, so it doesn't flap
ABORT_FILE = "disk-abort"  # in the work dir: why the last run was aborted, for `status`
ABORT_EXIT = 75


@dataclass
class Reading:
    headroom_gb: float | None  # None: no disk line is set
    where: str
    cache_gb: float | None  # None: not measured (no cache line is set)


def free_gb(path: Path) -> float | None:
    try:
        return shutil.disk_usage(path).free / GB
    except OSError:
        return None


def vhdx_slack_gb(vhdx: Path, inside: Path = Path("/")) -> float:
    """Room left inside a WSL disk file: its size on the host less what ext4 uses."""
    try:
        used = shutil.disk_usage(inside).used  # not total - free, which counts reserved blocks
        return max(0.0, (vhdx.stat().st_size - used) / GB)
    except OSError:
        return 0.0


def headroom(work_dir: Path, paths: list[str], vhdx: str) -> tuple[float, str] | None:
    """The least free space (GB) over the work dir and `paths`, and which one it is."""
    readings = []
    for p in [str(work_dir), *paths]:
        gb = free_gb(Path(os.path.expanduser(p)))
        if gb is None:
            continue
        if vhdx and p != str(work_dir):
            gb += vhdx_slack_gb(Path(vhdx))
        readings.append((gb, p))
    return min(readings) if readings else None


def descendants(root: int, spare: set[int] = frozenset()) -> list[int]:
    """Every process below `root`, leaving out `spare` and what is below it."""
    if os.name == "nt":
        r = proc.run(["powershell", "-NoProfile", "-Command",
                      "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId)\" }"],
                     check=False, timeout=60, unfrozen=True)
        pairs = [l.split() for l in r.out.splitlines() if len(l.split()) == 2]
        edges = [(int(a), int(b)) for a, b in pairs if a.isdigit() and b.isdigit()]
    else:
        edges = []
        for d in Path("/proc").glob("[0-9]*"):
            try:
                edges.append((int(d.name), int((d / "stat").read_text().rsplit(")", 1)[1].split()[1])))
            except (OSError, ValueError, IndexError):
                continue
    children: dict[int, list[int]] = {}
    for pid, ppid in edges:
        if pid != ppid:
            children.setdefault(ppid, []).append(pid)
    out, todo = [], [root]
    while todo:
        for c in children.get(todo.pop(), []):
            if c in spare:
                continue
            out.append(c)
            todo.append(c)
    return out


def kill_all_below(root: int, spare: set[int] = frozenset()) -> int:
    """Kill every process below `root` but `spare`'s trees; returns how many there were."""
    pids = descendants(root, spare)
    if os.name == "nt":
        for pid in pids:
            proc.run(["taskkill", "/T", "/F", "/PID", str(pid)], check=False, timeout=60, unfrozen=True)
    else:
        import signal
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    return len(pids)


class Guard:
    """Runs `check` every CHECK_SECONDS on its own thread; see the module doc."""

    def __init__(self, target: Callable[[], object], measure_cache: Callable[[], float],
                 busy: Callable[[], bool], log: Callable[[str], None],
                 exit_fn: Callable[[int], None] = os._exit,
                 spare: Callable[[], set[int]] = frozenset):
        self._target = target  # read each time: a config reload replaces the target
        self.spare = spare  # dispatchers below this one (a handoff's successor): never killed
        self.measure_cache = measure_cache  # GB in the slots' build and temp dirs
        self.busy = busy  # whether any job runs
        self.log = log
        self.exit_fn = exit_fn
        self.hold: str | None = None
        self.last: Reading | None = None
        self._stop = threading.Event()

    @property
    def t(self):
        return self._target()

    def enabled(self) -> bool:
        t = self.t
        return any(v > 0 for v in (t.disk_hold_gb, t.disk_abort_gb, t.cache_abort_gb))

    def read(self) -> Reading:
        t = self.t
        h = (headroom(t.work_dir, t.disk_paths, t.vhdx)
             if t.disk_hold_gb > 0 or t.disk_abort_gb > 0 else None)
        cache = self.measure_cache() if t.cache_abort_gb > 0 or t.cache_max_gb > 0 else None
        return Reading(h[0] if h else None, h[1] if h else "", cache)

    def check(self) -> None:
        t = self.t
        r = self.last = self.read()
        why = None
        if t.disk_abort_gb > 0 and r.headroom_gb is not None and r.headroom_gb < t.disk_abort_gb:
            why = f"{r.where} has {r.headroom_gb:.1f} GB headroom, under disk_abort_gb {t.disk_abort_gb:g}"
        elif t.cache_abort_gb > 0 and r.cache_gb is not None and r.cache_gb > t.cache_abort_gb:
            why = f"build cache at {r.cache_gb:.1f} GB, over cache_abort_gb {t.cache_abort_gb:g}"
        if why and self.busy():
            return self.abort(why)
        hold = None
        line = t.disk_hold_gb + (HOLD_MARGIN_GB if self.hold else 0)
        if t.disk_hold_gb > 0 and r.headroom_gb is not None and r.headroom_gb < line:
            hold = f"{r.where} has {r.headroom_gb:.1f} GB headroom, under disk_hold_gb {t.disk_hold_gb:g}"
        elif t.cache_max_gb > 0 and r.cache_gb is not None and r.cache_gb > t.cache_max_gb and self.busy():
            hold = (f"build cache at {r.cache_gb:.1f} GB, over cache_max_gb {t.cache_max_gb:g}, "
                    "held by running jobs")
        elif why:  # over an abort line with nothing running: nothing to kill, start nothing
            hold = why
        if hold and not self.hold:
            self.log(f"disk hold: starting nothing new; running jobs go on ({hold})")
        elif self.hold and not hold:
            self.log("disk hold lifted: " + (f"{r.where} has {r.headroom_gb:.1f} GB headroom"
                                             if r.headroom_gb is not None else "cache back under its cap"))
        self.hold = hold

    def abort(self, why: str) -> None:
        """Stop all building now: freeze job threads, kill their processes, delete the build
        dirs, exit. The freeze comes first, so no job thread acts on its killed process's
        result (a killed gate must not post a test failure)."""
        proc.FROZEN.set()
        self.log(f"DISK ABORT: {why}; killing every running job")
        n = kill_all_below(os.getpid(), set(self.spare()))
        freed = 0.0
        for root in ("target", "tmp"):
            d = self.t.work_dir / root
            if d.is_dir():
                for sub in d.iterdir():
                    shutil.rmtree(sub, ignore_errors=True)
                    freed += 1
        h = headroom(self.t.work_dir, self.t.disk_paths, self.t.vhdx)
        self.log(f"DISK ABORT: killed {n} process(es), cleared {freed:.0f} slot build dir(s)"
                 + (f"; {h[1]} now has {h[0]:.1f} GB headroom" if h else "")
                 + "; exiting. Work resumes from state.json on the next start")
        try:
            (self.t.work_dir / ABORT_FILE).write_text(f"{time.strftime('%F %T')} {why}\n", encoding="utf-8")
        except OSError:
            pass
        self.exit_fn(ABORT_EXIT)

    def run_forever(self) -> None:
        while not self._stop.wait(CHECK_SECONDS):
            if not self.enabled():
                self.hold = None
                continue
            try:
                self.check()
            except Exception as e:  # a failed reading must not end the guard
                self.log(f"disk guard check failed: {e!r}")

    def start(self) -> None:
        threading.Thread(target=self.run_forever, name="diskguard", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
