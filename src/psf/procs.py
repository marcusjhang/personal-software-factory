"""One process group per agent or check. When psf stops waiting for it, for whatever reason, all of it stops.

A guard process watches what the agent starts and holds the read end of a pipe from psf. When psf wants the agent to stop, or is
gone (the pipe closes also after `kill -9`), the guard stops all of it. So an agent never works on alone in a worktree that the next
attempt or `psf resume` uses. A job that leaves its parent and its group between two looks is found by a mark in its environment. Limit:
macOS hides the environment of its own programs (`/bin/sleep`, `/bin/sh`), so such a job of one of those is missed.

This file is also the guard: `python procs.py <owner> <pid> <mark>`. It imports only the standard library.
"""

from __future__ import annotations

import os
import re
import select
import signal
import subprocess
import sys
import time
import uuid
from typing import Callable

GRACE = 3.0         # seconds an agent gets to end by itself
LOOK = 0.5         # seconds between two looks at what the agent has started


def _table() -> dict[int, tuple[int, int, str, str]] | None:
    """pid -> (parent, group, status, start time); None when `ps` does not work here."""
    try:
        p = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [line.split(None, 4) for line in p.stdout.splitlines()]
    return {int(r[0]): (int(r[1]), int(r[2]), r[3], r[4]) for r in rows if len(r) == 5} or None


MARK = "PSF_AGENT_MARK"


def _marked(mark: str) -> set[int]:
    """Who has the mark in its environment, which every program gets from the one that started it."""
    want = f"{MARK}={mark}"
    if os.path.isdir("/proc/self"):
        found = set()
        for name in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{name}/environ", "rb") as f:
                    if want.encode() in f.read().split(b"\0"):
                        found.add(int(name))
            except OSError:
                pass
        return found
    try:
        p = subprocess.run(["ps", "-axEwwo", "pid=,command="], capture_output=True, text=True, errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return set()
    found = set()
    for line in p.stdout.splitlines():
        if f" {want}" in line and line.split(None, 1)[0].isdigit():
            # An app that the agent opened with `open` has the mark too, but it is the user's: launchd gave it a name of its own.
            # So has what that app starts. A psf in the terminal of an app has such a name itself, and so have its agents.
            app = re.findall(r" XPC_SERVICE_NAME=(application\.\S*)", line)
            if not app or app[-1] == os.environ.get("XPC_SERVICE_NAME"):
                found.add(int(line.split(None, 1)[0]))
    return found


class Family:
    """A process and all it started, as far as it was seen: also what has left its parent, or has a group of its own."""

    def __init__(self, root: int, mark: str = ""):
        self.root, self.mark, self.new = root, mark, True
        self.pids: dict[int, str] = {}      # pid -> start time, so that a reused pid is never taken for it
        self.groups = {root}
        self.works = True       # `ps` does

    def look(self, deep: bool = False) -> list[int]:
        """Who is alive now. `deep` also searches by the mark, which costs more."""
        marked = _marked(self.mark) if deep and self.mark else set()
        table = _table()
        self.works = table is not None
        if table is None:
            return []
        if self.new and self.root in table:
            self.pids[self.root] = table[self.root][3]
        self.new = False        # later its number may be another program
        found = {pid for pid, start in self.pids.items() if pid in table and table[pid][3] == start}
        more = found | {pid for pid, row in table.items() if row[1] in self.groups} | (marked & set(table)) - {os.getpid()}
        while more:
            found |= more
            groups = {table[pid][1] for pid in found} - {os.getpgrp()}      # not the group that this process shares with it
            more = {pid for pid, row in table.items() if row[0] in found or row[1] in groups} - found - {os.getpid()}
        self.pids = {pid: table[pid][3] for pid in found}
        self.groups = {table[pid][1] for pid in found} - {os.getpgrp()}      # an empty group is forgotten: its number may be used again
        return [pid for pid in found if not table[pid][2].startswith("Z")]

    def stop(self, hurry=lambda: False) -> None:
        """First politely; after GRACE seconds, or at once in a hurry or when it is interrupted, by force."""
        try:
            told: set[int] = set()
            end = time.monotonic() + GRACE
            while (alive := self.look(True)) and time.monotonic() < end and not hurry():
                _signal(set(alive) - told, signal.SIGTERM)
                told |= set(alive)
                time.sleep(0.05)
        finally:
            end = time.monotonic() + GRACE
            while (alive := self.look(True)) and time.monotonic() < end:        # again: one may have started another just before
                _signal(alive, signal.SIGKILL)
                time.sleep(0.02)
            if not self.works:
                try:
                    whole = os.getpgid(self.root) == self.root
                    (os.killpg if whole else os.kill)(self.root, signal.SIGKILL)
                except OSError:
                    pass


def _signal(pids, sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _stop(proc: subprocess.Popen, guard: subprocess.Popen | None, mark: str) -> None:
    """Stop `proc` with all it started. The guard has seen most of it. A Ctrl-C while it works means: hurry."""
    again = None
    if guard:
        end = time.monotonic() + GRACE * 4
        guard.stdin.close()
        while guard.poll() is None and time.monotonic() < end:
            try:
                time.sleep(0.02)
            except KeyboardInterrupt as e:
                again = e
                guard.terminate()
    if guard is None or guard.returncode != 0:
        Family(proc.pid, mark).stop()
    if again:
        raise again


def run(cmd: list[str], *, input: str | None = None, timeout: float | None = None, cwd: str | None = None,
        env: dict | None = None, owner: str = "", keep: Callable[[str], bool] = lambda out: False) -> subprocess.CompletedProcess:
    """`subprocess.run` with captured text, but a timeout or a stop ends everything that `cmd` started.
    With an `owner` (the lease owner name of this psf) it gets a group and a guard of its own, and all it started ends with it, unless it succeeded and
    `keep` says so of its output: then a server that it left running stays."""
    mark = uuid.uuid4().hex if owner else ""
    if owner:
        env = {**(os.environ if env is None else env), MARK: mark}
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL if input is None else subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env,
                            start_new_session=bool(owner))
    guard, over = None, False
    try:
        if owner:
            try:
                guard = subprocess.Popen([sys.executable, "-I", "-S", os.path.abspath(__file__), owner, str(proc.pid), mark], stdin=subprocess.PIPE,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                pass        # psf itself still stops the agent, unless it is killed
        out, err = proc.communicate(input, timeout=timeout)
        over = proc.returncode == 0 and (not owner or keep(out))     # else it may have left others at work
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    finally:
        try:
            if not over:
                _stop(proc, guard, mark)
            elif guard:
                try:
                    guard.communicate(b"done", timeout=GRACE)
                except (OSError, subprocess.SubprocessError):
                    guard.kill()
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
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


def guard(root: int, mark: str) -> None:
    hurry = []
    signal.signal(signal.SIGTERM, lambda *_: hurry.append(1))
    family = Family(root, mark)
    while True:
        family.look()
        if select.select([0], [], [], LOOK)[0]:
            break
    if os.read(0, 9) != b"done":
        family.stop(lambda: bool(hurry))


if __name__ == "__main__":
    guard(int(sys.argv[2]), sys.argv[3])
