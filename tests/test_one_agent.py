"""An agent never works on after its psf stopped waiting for it, so there is one agent per item at any time."""

import os
import shlex
import signal
import subprocess
import sys
import time

import pytest

from psf import procs, verifygate
from psf.adapters import common
from psf.agents import AgentTask, SubprocessRunner
from psf.cli import main
from psf.durability import Durability, owner_alive, owner_name
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import GateError, Workflow
from test_agent_failure import repo  # noqa: F401
from test_early_stops import git_repo  # noqa: F401

# Writes its pid all the time. `own` gives it a process group of its own, as the tools of real agents have.
WRITER = """
import os, sys, time
if "own" in sys.argv: os.setsid()
if "deaf" in sys.argv:
    import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)
end = time.time() + 40
while time.time() < end:
    with open(sys.argv[1], "a") as f: f.write(f"{os.getpid()}\\n")
    time.sleep(0.05)
"""
AGENT = """
import json, os, subprocess, sys
task = json.load(sys.stdin)
if task["role"] == "implement":
    subprocess.run([sys.executable, "writer.py", "beats", *os.environ.get("HOW", "").split()], cwd=%r)
out = {"verify": {"passed": True, "findings": []}, "review": {"decision": "approve"}, "triage": {"decision": "spec"},
       "implement": {"artifact_digest": "sha256:x"}}.get(task["role"], {"title": "t"})
print(json.dumps({"ok": True, "output": out}))
"""


@pytest.fixture
def busy(git_repo):  # noqa: F811
    (git_repo / "writer.py").write_text(WRITER)
    (git_repo / "agent.py").write_text(AGENT % str(git_repo))
    return git_repo


def beats(where):
    f = where / "beats"
    return f.read_text().split() if f.exists() else []


def until(what, seconds=20):
    end = time.time() + seconds
    while not what():
        assert time.time() < end, "it did not happen in time"
        time.sleep(0.05)


def quiet(where):
    """Nobody writes any more."""
    before = len(beats(where))
    time.sleep(0.4)
    return before > 0 and len(beats(where)) == before


def start(busy, *args, how="", before=None):
    work = subprocess.Popen([sys.executable, "-m", "psf.cli", *(args or ("run", "x", "--no-ask", "--git", "--runner", "subprocess", "--command",
                                                                       f"{sys.executable} {busy / 'agent.py'}"))],
                            cwd=busy, env={**os.environ, "HOW": how}, start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=before)
    return work


def item(busy):
    log = EventLog(busy / ".psf/factory.db")
    work_id = next(e.work_id for e in reversed(list(log)) if e.work_id)
    return Workflow(log).fold(work_id)


@pytest.mark.parametrize("how", ["", "own", "own deaf"])
def test_a_timeout_ends_all_that_the_agent_started(tmp_path, monkeypatch, how):
    (tmp_path / "writer.py").write_text(WRITER)
    (tmp_path / "agent.py").write_text(AGENT % str(tmp_path))
    monkeypatch.setenv("HOW", how)
    got = SubprocessRunner([sys.executable, str(tmp_path / "agent.py")], timeout=2).run(AgentTask("implement", "x"))
    assert not got.ok and "timed out after 2s" in got.summary and quiet(tmp_path)


def test_a_timeout_of_a_check_ends_all_that_it_started(tmp_path):
    (tmp_path / "writer.py").write_text(WRITER)
    rc, out = verifygate.run(tmp_path, f"sh -c '{shlex.quote(sys.executable)} writer.py beats own; true'", timeout=2)
    assert rc == 127 and "timed out" in out and quiet(tmp_path)


def test_a_timeout_in_the_adapter_ends_all_that_the_harness_started(tmp_path, monkeypatch):
    (tmp_path / "writer.py").write_text(WRITER)
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin/claude"
    fake.write_text(f"#!/bin/sh\n{shlex.quote(sys.executable)} writer.py beats own\ntrue\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    with pytest.raises(subprocess.TimeoutExpired):
        common.run_task({"role": "implement", "goal": "x", "workspace": str(tmp_path)}, "claude", timeout=2)
    assert quiet(tmp_path)


@pytest.mark.parametrize("how", ["", "own"])
@pytest.mark.parametrize("sig,code", [("INT", 130), ("TERM", 143), ("HUP", 129), ("KILL", -9)])
def test_a_stopped_run_takes_its_agent_along(busy, sig, code, how):
    # A shell starts a background job with SIGINT ignored, so give the child the usual one.
    work = start(busy, how=how, before=lambda: signal.signal(signal.SIGINT, signal.default_int_handler))
    until(lambda: beats(busy))
    work.send_signal(getattr(signal, f"SIG{sig}"))
    out, err = work.communicate(timeout=30)
    assert work.returncode == code
    until(lambda: quiet(busy))
    w = item(busy)
    held = Durability(busy / ".psf/durability.db").lease(w.id)
    assert w.state == "BUILD"
    if sig == "KILL":
        assert held
    else:
        assert not held and f"stopped: {w.id} is BUILD" in err and f"resume {w.id}" in err and "Traceback" not in err


def test_nohup_still_holds(busy):
    work = start(busy, before=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    until(lambda: beats(busy))
    work.send_signal(signal.SIGHUP)
    time.sleep(0.5)
    assert work.poll() is None and not quiet(busy)
    work.terminate()
    work.communicate(timeout=30)
    assert work.returncode == 143


def test_a_resume_right_after_a_kill_never_makes_two_agents(busy):
    work = start(busy, how="own deaf")
    until(lambda: beats(busy))
    work.kill()
    work.communicate()
    again = start(busy, "resume", item(busy).id, "--command", f"{sys.executable} {busy / 'agent.py'}")
    first = beats(busy)[0]
    until(lambda: set(beats(busy)) - {first})
    seen = beats(busy)
    assert first not in seen[next(i for i, b in enumerate(seen) if b != first):]
    again.terminate()
    again.communicate(timeout=30)
    until(lambda: quiet(busy))


def test_psf_stop(busy, capsys):
    work = start(busy)
    until(lambda: beats(busy))
    w = item(busy)
    capsys.readouterr()
    assert main(["stop", w.id]) == 0
    out = capsys.readouterr().out
    assert f"{w.id}  BUILD  stopped" in out and f"psf resume {w.id}" in out
    work.communicate(timeout=5)
    assert work.returncode == 143 and quiet(busy)
    assert main(["stop", w.id]) == 2 and "no psf works on it" in capsys.readouterr().err


def test_psf_stop_never_signals_a_process_it_is_not_sure_of(busy, capsys):
    main(["run", "x", "--no-ask", "--runner", "mock", "--no-approve"])
    w, other = item(busy), subprocess.Popen(["sleep", "30"])
    try:
        d = Durability(busy / ".psf/durability.db")
        for owner, says in ((f"psf-{other.pid}", "cannot tell for sure"), (f"psf-{other.pid}@MonJan1000000", "no psf works on it"),
                            ("someone", "cannot tell for sure")):
            epoch = d.claim(w.id, owner, 60)
            capsys.readouterr()
            assert main(["stop", w.id]) == 2 and says in capsys.readouterr().err and other.poll() is None
            assert d.release(w.id, owner, epoch)
    finally:
        other.kill()


def test_a_resume_waits_for_an_agent_that_is_still_ending(tmp_path, monkeypatch):
    from psf.schema import load
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    wf, d = Workflow(EventLog(tmp_path / "l.db")), Durability(tmp_path / "d.db")
    f = Foreman(load("factory"), wf, durability=d)
    w = wf.create("x", None, max_attempts=2)
    gone = subprocess.Popen(["true"])
    owner = owner_name(gone.pid)
    gone.wait()
    epoch = d.claim(w.id, owner, 60)
    monkeypatch.setattr(procs, "wait_for_guards", lambda owner: False)
    with pytest.raises(GateError, match="still ending"):
        f._acquire(w.id, take_dead=True)
    assert d.lease(w.id)["epoch"] == epoch


def test_a_normal_end_is_as_before(tmp_path):
    p = procs.run([sys.executable, "-c", "import sys; print(sys.stdin.read() + 'é'); sys.exit(3)"], input="in", timeout=20, owner=owner_name())
    assert (p.returncode, p.stdout.strip()) == (3, "iné")
    assert procs.run(["printf", r"a\377b"], timeout=5).stdout == "a\ufffdb"        # bytes that are not text
    assert procs.run(["cat"], timeout=5).stdout == ""       # no input: it does not wait for the terminal
    assert procs.wait_for_guards(owner_name(), timeout=0)
    with pytest.raises(FileNotFoundError):
        procs.run(["no-such-program"], owner=owner_name())


def test_without_ps_the_group_is_still_stopped(tmp_path, monkeypatch):
    (tmp_path / "writer.py").write_text(WRITER)
    monkeypatch.setattr(procs, "_table", lambda: None)
    monkeypatch.setattr(procs.sys, "executable", "/no/such/python")     # the guard is a program of its own
    with pytest.raises(subprocess.TimeoutExpired):
        procs.run(["sh", "-c", f"{W}; true"], cwd=str(tmp_path), timeout=2, owner="psf-1")
    assert quiet(tmp_path)


def test_psf_run_in_a_thread_works(repo):  # noqa: F811
    import threading
    got = []
    t = threading.Thread(target=lambda: got.append(main(["run", "x", "--no-ask", "--runner", "mock"])))
    t.start()
    t.join()
    assert got == [0] and signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_dead_psf_that_nobody_waited_for_is_dead():
    p = subprocess.Popen(["sleep", "30"])
    owner = owner_name(p.pid)
    assert "@" in owner and owner_alive(owner) is True
    p.kill()
    until(lambda: owner_alive(owner) is False)      # p.wait() has not run
    p.wait()


# What an agent's tools can do: (how it is started, from `python -c` in the folder of the test).
SHELL = "import subprocess, sys; subprocess.run(['sh', '-c', sys.argv[1]], start_new_session=True); __import__('time').sleep(40)"
W = f"{shlex.quote(sys.executable)} writer.py beats"
ODD = {"a job of a tool shell that has ended": f"{W} & sleep 1",
       "a job of a tool shell that ends at once": f"{W} &",
       "a tool shell that starts another on the way out": f"trap '{W} deaf; exit' TERM; echo 1 >> beats; while :; do sleep 0.1; done"}


@pytest.mark.parametrize("odd", ODD)
@pytest.mark.parametrize("end", ["timeout", "killed psf"])
def test_what_the_tools_of_an_agent_leave_ends_too(tmp_path, odd, end):
    (tmp_path / "writer.py").write_text(WRITER)
    call = f"from psf import procs; procs.run({[sys.executable, '-c', SHELL, ODD[odd]]!r}, timeout={2.5 if end == 'timeout' else 40}, owner='psf-1@x')"
    psf = subprocess.Popen([sys.executable, "-c", call], cwd=tmp_path, stderr=subprocess.DEVNULL)
    if end == "killed psf":
        time.sleep(2.5)
        psf.kill()
    psf.wait(timeout=30)
    assert procs.wait_for_guards("psf-1@x")
    assert quiet(tmp_path)


def test_an_adapter_that_dies_takes_its_agent_along(tmp_path):
    """Killed for want of memory, say: psf starts the next attempt at once."""
    (tmp_path / "writer.py").write_text(WRITER)
    code = "import subprocess, sys, time, os; subprocess.Popen([sys.executable, 'writer.py', 'beats', 'own']); time.sleep(1); os.kill(os.getpid(), 9)"
    # Its output is not the pipe of psf, as when an agent starts a server.
    p = procs.run([sys.executable, "-c", code.replace("'own'])", "'own'], stdout=-3, stderr=-3)")], cwd=str(tmp_path), timeout=20, owner=owner_name())
    assert p.returncode == -9 and quiet(tmp_path)


def test_a_second_ctrl_c_means_hurry(tmp_path, monkeypatch):
    (tmp_path / "writer.py").write_text(WRITER)
    monkeypatch.setattr(procs, "GRACE", 30)
    old = signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    signal.setitimer(signal.ITIMER_REAL, 1, 0.3)
    begin = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            procs.run([sys.executable, "writer.py", "beats", "deaf"], cwd=str(tmp_path), timeout=20, owner=owner_name())
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert time.monotonic() - begin < 2.9 and quiet(tmp_path)      # the guard alone would have waited 3 seconds more


def test_a_guard_that_cannot_start_is_no_obstacle(tmp_path, monkeypatch):
    (tmp_path / "writer.py").write_text(WRITER)
    monkeypatch.setattr(procs.sys, "executable", "/no/such/python")
    with pytest.raises(subprocess.TimeoutExpired):
        procs.run(["sh", "-c", f"{W}; true"], cwd=str(tmp_path), timeout=2, owner="psf-1")
    assert quiet(tmp_path)


def test_psf_stop_ends_a_suspended_run(busy, capsys):
    work = start(busy)
    until(lambda: beats(busy))
    work.send_signal(signal.SIGSTOP)
    assert main(["stop", item(busy).id]) == 0
    out = capsys.readouterr().out
    assert '--command "<the command of the run>"' in out       # resume cannot know it
    work.communicate(timeout=5)
    assert quiet(busy)


def test_a_stop_in_the_commit_leaves_no_lock_and_no_hook(busy, capsys):
    """git is stopped politely, so it removes its lock and `psf handoff` works at once."""
    (busy / ".gitattributes").write_text("artifact.txt filter=slow\n")
    subprocess.run("git add .gitattributes && git commit -qm slow && git config filter.slow.clean 'touch ../../../adding; sleep 2; cat'", shell=True, check=True, cwd=busy)
    work = start(busy, "run", "x", "--no-ask", "--commit", "--runner", "mock")
    until((busy / "adding").exists)
    # `git diff` runs the filter too, so wait for the lock of `git add`
    until(lambda: list((busy / ".git/worktrees").glob("*/index.lock")))
    work.terminate()
    _, err = work.communicate(timeout=20)
    assert work.returncode == 143 and "handoff" in err and not list((busy / ".git/worktrees").glob("*/index.lock"))
    subprocess.run(["git", "config", "filter.slow.clean", "cat"], check=True, cwd=busy)
    assert main(["handoff", item(busy).id]) == 0


def test_psf_stop_names_the_right_way_on(busy, capsys, monkeypatch):
    """The item was in the commit when it stopped: `psf handoff` finishes it, with the paths that the user gave."""
    monkeypatch.setattr("psf.foreman.commit_handoff", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    assert main(["--ledger", ".psf/l.db", "run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 130
    work_id = EventLog(busy / ".psf/l.db").last().work_id
    psf = subprocess.Popen(["sleep", "30"])
    Durability(busy / ".psf/durability.db").claim(work_id, owner_name(psf.pid), 60)
    capsys.readouterr()
    assert main(["--ledger", ".psf/l.db", "stop", work_id]) == 0
    assert psf.wait() == -signal.SIGTERM and f"to go on: psf --ledger .psf/l.db handoff {work_id}" in capsys.readouterr().out


def test_an_agent_that_says_it_failed_leaves_nobody(tmp_path):
    """The harness died and the adapter reports it with exit code 0."""
    (tmp_path / "writer.py").write_text(WRITER)
    code = ("import json, subprocess, sys, time; subprocess.run(['sh', '-c', sys.argv[1]], start_new_session=True, stdout=-3, stderr=-3); time.sleep(1); "
            "print(json.dumps({'ok': False, 'output': {}, 'summary': 'claude died'}))")
    got = SubprocessRunner([sys.executable, "-c", code, f"cd {shlex.quote(str(tmp_path))}; {W} &"], timeout=20).run(AgentTask("implement", "x"))
    assert got.summary == "claude died" and quiet(tmp_path)


def test_a_check_may_leave_a_server_for_the_next_one(tmp_path):
    (tmp_path / "writer.py").write_text(WRITER)
    rc, _ = verifygate.run(tmp_path, f"sh -c '{W} >/dev/null 2>&1 & sleep 1'", timeout=20)
    assert rc == 0 and not quiet(tmp_path)
    os.kill(int(beats(tmp_path)[0]), signal.SIGKILL)


def test_the_number_of_an_agent_that_ended_may_be_used_again(monkeypatch):
    tables = [{50: (1, 50, "S", "old")}, {}, {50: (1, 50, "S", "new")}]
    monkeypatch.setattr(procs, "_table", lambda: tables.pop(0))
    family = procs.Family(50)
    assert [family.look() for _ in range(3)] == [[50], [], []]


def test_a_stop_in_git_diff_leaves_no_lock(busy):
    from psf.workspace import Workspace
    subprocess.run("echo '*.big filter=slow' > .gitattributes; echo a > a.big; git add .gitattributes a.big; git commit -qm big; "
                   "git config filter.slow.clean 'sleep 2; cat'", shell=True, check=True, cwd=busy)
    ws = Workspace.create("W-lock", repo=busy, use_git=True)
    os.utime(ws.path / "a.big", (1, 1))      # touched and not changed: then `git diff` updates the index
    lock = busy / ".git/worktrees/W-lock/index.lock"

    def stop_when_locked(*_):
        if lock.exists():
            signal.setitimer(signal.ITIMER_REAL, 0)
            raise KeyboardInterrupt
    old = signal.signal(signal.SIGALRM, stop_when_locked)
    signal.setitimer(signal.ITIMER_REAL, 0.05, 0.05)
    try:
        with pytest.raises(KeyboardInterrupt):
            ws.diff()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    assert not lock.exists()


def test_an_agent_that_succeeds_may_leave_a_server(tmp_path):
    (tmp_path / "writer.py").write_text(WRITER)
    code = "import json, subprocess, sys, time; subprocess.run(['sh', '-c', sys.argv[1]], start_new_session=True); time.sleep(1); print(json.dumps({'ok': True, 'output': {}}))"
    got = SubprocessRunner([sys.executable, "-c", code, f"cd {shlex.quote(str(tmp_path))}; {W} >/dev/null 2>&1 &"], timeout=20).run(AgentTask("implement", "x"))
    alive = not quiet(tmp_path)
    os.kill(int(beats(tmp_path)[0]), signal.SIGKILL)
    assert got.ok and alive


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_an_app_that_the_agent_opened_is_not_the_agents(tmp_path):
    """`open http://localhost:3000` starts the browser of the user when it was not running. Nobody may close that."""
    (tmp_path / "writer.py").write_text(WRITER)
    app = tmp_path / "Psf Test.app/Contents"
    (app / "MacOS").mkdir(parents=True)
    (app / "Info.plist").write_text('<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>run</string><key>CFBundleIdentifier</key>'
                                    f"<string>test.psf.p{os.getpid()}</string><key>LSUIElement</key><true/></dict></plist>")
    (app / "MacOS/run").write_text(f"#!/bin/sh\ncd {shlex.quote(str(tmp_path))}\nexec {W}\n")      # python: its environment can be seen
    (app / "MacOS/run").chmod(0o755)
    p = subprocess.run(["open", "-g", "-n", str(app.parent)], capture_output=True, text=True)
    if p.returncode:
        pytest.skip("no apps can be opened here")
    until(lambda: beats(tmp_path))
    os.kill(int(beats(tmp_path)[0]), signal.SIGKILL)
    (tmp_path / "beats").unlink()
    code = "import subprocess, sys, time; subprocess.run(['open', '-g', '-n', sys.argv[1]], check=True); time.sleep(2); sys.exit(1)"
    p = procs.run([sys.executable, "-c", code, str(app.parent)], timeout=20, owner=owner_name())
    alive = not quiet(tmp_path)
    for pid in set(beats(tmp_path)):
        procs._signal([int(pid)], signal.SIGKILL)
    assert p.returncode == 1 and alive, p.stderr


def test_the_mark_in_the_terminal_of_an_app(monkeypatch):
    """In the terminal of VS Code everything has the name of VS Code."""
    lines = "\n".join([" 11 node x PSF_AGENT_MARK=m XPC_SERVICE_NAME=application.code.1.2 A=b", " 12 Browser PSF_AGENT_MARK=m XPC_SERVICE_NAME=application.web.3.4",
                       " 13 node XPC_SERVICE_NAME=0 PSF_AGENT_MARK=m", " 14 node PSF_AGENT_MARK=other"])
    monkeypatch.setattr(procs.os.path, "isdir", lambda _: False)
    monkeypatch.setattr(procs.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, lines, ""))
    monkeypatch.setenv("XPC_SERVICE_NAME", "application.code.1.2")
    assert procs._marked("m") == {11, 13}


def test_no_commit_when_git_fails_in_the_check_for_secrets(busy, monkeypatch):
    from psf.workspace import Workspace
    ws = Workspace.create("W-secret", repo=busy, use_git=True)
    (ws.path / ".env").write_text("KEY=1")
    real = procs.run
    monkeypatch.setattr(procs, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, -9, "", "") if "--name-only" in cmd else real(cmd, **k))
    ok, why = ws.commit("x")
    assert not ok and "check for secrets failed" in why
    assert "KEY" not in subprocess.run(["git", "log", "-p", "psf/W-secret"], cwd=busy, capture_output=True, text=True).stdout
    assert not subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=ws.path, capture_output=True, text=True).stdout
