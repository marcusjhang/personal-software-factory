"""One process group per agent or check. When psf stops waiting for it, for whatever reason, all of it stops.

A guard process holds the read end of a pipe from psf. When psf is gone the pipe closes, also after `kill -9`, and the guard
stops the agent. So an agent never works on alone in a worktree that the next attempt or `psf resume` uses.

This file is also the guard: `python procs.py <owner> <pid>`. It imports only the standard library.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

GRACE = 3.0         # seconds an agent gets to end by itself


def _table() -> dict[int, tuple[int, int, str, str]] | None:
    """pid -> (parent, group, status, start time); None when `ps` does not work here."""
    try:
        p = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [line.split(None, 4) for line in p.stdout.splitlines()]
    return {int(r[0]): (int(r[1]), int(r[2]), r[3], r[4]) for r in rows if len(r) == 5} or None


def _family(root: int, table: dict) -> dict[int, str]:
    """pid -> start time of `root`, its descendants (also those with a group of their own) and its group. No zombies."""
    found = {pid for pid, row in table.items() if pid == root or row[1] == root}
    more = found
    while more:
        more = {pid for pid, row in table.items() if row[0] in more} - found
        found |= more
    return {pid: table[pid][3] for pid in found if not table[pid][2].startswith("Z")}


def _signal(pids, sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def stop_tree(root: int) -> None:
    """End `root` and all it started: first politely, and after GRACE seconds, or when psf is told to hurry, by force."""
    table = _table()
    if table is None:
        try:
            whole = os.getpgid(root) == root
            (os.killpg if whole else os.kill)(root, signal.SIGKILL)
        except OSError:
            pass
        return
    family = _family(root, table)
    try:
        _signal(family, signal.SIGTERM)
        end = time.monotonic() + GRACE
        while time.monotonic() < end:
            now = _table() or {}
            family.update(_family(root, now))        # what it started since
            if not any(pid in now and now[pid][3] == start and not now[pid][2].startswith("Z") for pid, start in family.items()):
                return
            time.sleep(0.05)
    finally:
        now = _table() or {}
        family.update(_family(root, now))
        _signal([pid for pid, start in family.items() if pid in now and now[pid][3] == start], signal.SIGKILL)


def run(cmd: list[str], *, input: str | None = None, timeout: float | None = None, cwd: str | None = None,
        env: dict | None = None, owner: str = "") -> subprocess.CompletedProcess:
    """`subprocess.run` with captured text, but a timeout or a stop ends everything that `cmd` started.
    With an `owner` (the lease owner name of this psf) it gets a group and a guard of its own."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env,
                            start_new_session=bool(owner))
    guard, over = None, False
    try:
        if owner:
            try:
                guard = subprocess.Popen([sys.executable, "-I", "-S", os.path.abspath(__file__), owner, str(proc.pid)], stdin=subprocess.PIPE,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                pass        # psf itself still stops the agent, unless it is killed
        out, err = proc.communicate(input, timeout=timeout)
        over = True
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except BaseException:
        stop_tree(proc.pid)
        over = True
        raise
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        if guard:
            try:
                guard.communicate(b"done" if over else b"", timeout=GRACE * 3)      # not over: a second Ctrl-C cut the stop short
            except (OSError, subprocess.SubprocessError):
                pass
        if proc.returncode is None:
            try:
                proc.wait(timeout=GRACE)
            except subprocess.SubprocessError:
                pass


def wait_for_guards(owner: str, timeout: float = GRACE * 4) -> bool:
    """Whether every agent of a psf that is gone has ended. Its guards end when they have stopped them."""
    end = time.monotonic() + timeout
    while True:
        try:
            p = subprocess.run(["ps", "-axwwo", "args="], capture_output=True, text=True, errors="replace", timeout=10)
        except (OSError, subprocess.SubprocessError):
            return True         # nothing to go by
        if not any(f"{os.path.basename(__file__)} {owner} " in line for line in p.stdout.splitlines()):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.1)


if __name__ == "__main__":
    if sys.stdin.buffer.read() != b"done":
        stop_tree(int(sys.argv[2]))
