"""M1b: `psf resume`. A run that dies mid-delivery can be resumed from the state it
reached, keeping the approved spec; the lease is re-taken at a higher epoch only
from a dead owner, and a stale worker is fenced off."""
import os
import subprocess
from pathlib import Path

import pytest

from psf.agents import MockRunner
from psf.audit import audit_orphans
from psf.durability import Durability, Fenced
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import GateError, Workflow

from test_handoff_commit import WritingRunner, _git, _repo
from test_handoff_commit import _factory as _make_factory


DEAD = "psf-999999"  # a pid that is not running


def _factory(tmp_path):
    from psf.schema import load as load_factory
    root = tmp_path / "factory"
    return load_factory(root) if root.exists() else _make_factory(tmp_path)


class Crash(Exception):
    pass


class CrashingRunner(WritingRunner):
    """Dies (like a killed worker) the first time it reaches ``role``."""

    def __init__(self, role):
        self.role, self.fired = role, False

    def run(self, task):
        if task.role == self.role and not self.fired:
            self.fired = True
            raise Crash(f"killed during {self.role}")
        return super().run(task)


def _setup(tmp_path):
    log = EventLog(tmp_path / "ledger.db")
    dur = Durability(tmp_path / "durability.db")
    return log, Workflow(log), dur


def _crash(tmp_path, role, *, use_git, repo=None):
    """Run until the worker dies in ``role``; leave a lease held by a dead pid."""
    log, wf, dur = _setup(tmp_path)
    f = Foreman(_factory(tmp_path), wf, runner=CrashingRunner(role), durability=dur)
    with pytest.raises(Crash):
        f.run("add a feature", work_id="W-1", repo=repo, use_git=use_git, finish=False)
    assert dur.claim("W-1", DEAD, ttl=3600) is not None  # the dead worker still "holds" it
    return log, wf, dur


@pytest.mark.parametrize("use_git", [False, True])
@pytest.mark.parametrize("role,state", [("implement", "BUILD"), ("verify", "VERIFY"), ("review", "REVIEW")])
def test_crash_matrix_resumes_to_done(tmp_path, role, state, use_git):
    repo = _repo(tmp_path) if use_git else None
    log, wf, dur = _crash(tmp_path, role, use_git=use_git, repo=repo)
    before = wf.fold("W-1")
    assert before.state == state
    held_epoch = dur.lease("W-1")["epoch"]

    res = Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume(
        "W-1", repo=repo, use_git=use_git)
    w = res.work
    assert w.state == "DONE"
    assert w.spec_digest == before.spec_digest == w.approval_digest  # approved spec kept
    events = log.for_work("W-1")
    types = [e.type for e in events]
    assert types.count("SpecProduced") == 1 and types.count("ApprovalRecorded") == 1
    assert types.count("HandoffProduced") == 1  # no duplicate effects
    assert "LeaseTakenOver" in types and "WorkResumed" in types
    taken = next(e for e in events if e.type == "WorkResumed")
    assert taken.payload["epoch"] > held_epoch  # fenced: higher epoch
    assert log.verify_chain()[0]
    assert dur.lease("W-1") is None  # released after the resumed run


def test_verify_resume_with_worktree_does_not_rebuild(tmp_path):
    repo = _repo(tmp_path)
    log, wf, dur = _crash(tmp_path, "verify", use_git=True, repo=repo)
    builds_before = sum(e.type == "BuildCompleted" for e in log.for_work("W-1"))
    Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume(
        "W-1", repo=repo, use_git=True)
    assert sum(e.type == "BuildCompleted" for e in log.for_work("W-1")) == builds_before
    assert (repo / ".psf" / "worktrees" / "W-1" / "feature.txt").exists()


def test_review_resume_without_workspace_rebuilds(tmp_path):
    log, wf, dur = _crash(tmp_path, "review", use_git=False)
    Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    reasons = [e.payload.get("reason") for e in log.for_work("W-1") if e.type == "StateChanged"]
    assert "resume: workspace lost; rebuild" in reasons


def test_live_owner_is_never_taken_over(tmp_path):
    log, wf, dur = _crash(tmp_path, "implement", use_git=False)
    dur.expire("W-1", DEAD, dur.lease("W-1")["epoch"])
    assert dur.claim("W-1", f"psf-{os.getpid()}", ttl=3600)  # a live worker holds it
    with pytest.raises(GateError, match="already leased"):
        Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert wf.fold("W-1").state == "BUILD"


def test_stale_worker_is_fenced(tmp_path):
    log, wf, dur = _setup(tmp_path)
    a = Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur)
    wf.create("g", "W-2")
    a._acquire("W-2")
    # A's lease lapses; B takes over at a higher epoch.
    dur.expire("W-2", *a._lease)
    b = Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur)
    b._acquire("W-2")
    assert b._lease[1] > a._lease[1]
    with pytest.raises(Fenced):
        a._hold("W-2")
    b._hold("W-2")  # the live holder keeps writing


@pytest.mark.parametrize("make,hint", [
    (lambda f: f.run("g", work_id="W-1", finish=False), "psf handoff"),
    (lambda f: f.run("g", work_id="W-1", finish=True), "start a new run"),
])
def test_not_resumable_states_refuse(tmp_path, make, hint):
    log, wf, dur = _setup(tmp_path)
    make(Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur))
    with pytest.raises(GateError, match=hint):
        Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")


def test_blocked_needs_unblock_first(tmp_path):
    log, wf, dur = _crash(tmp_path, "implement", use_git=False)
    w = wf.transition(wf.fold("W-1"), "BLOCKED", reason="test")
    with pytest.raises(GateError, match="psf unblock"):
        Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert w.state == "BLOCKED"


def test_changed_spec_without_approval_refuses(tmp_path):
    log, wf, dur = _crash(tmp_path, "implement", use_git=False)
    log.append("SpecProduced", {"spec": {"title": "edited"}, "digest": "sha256:other"},
               actor="spec", work_id="W-1")
    with pytest.raises(GateError, match="no approval bound"):
        Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert "WorkResumed" not in [e.type for e in log.for_work("W-1")]


def test_audit_flags_orphans_until_resumed(tmp_path):
    log, wf, dur = _crash(tmp_path, "verify", use_git=False)
    dur.expire("W-1", DEAD, dur.lease("W-1")["epoch"])
    c = audit_orphans(log, wf, tmp_path / "durability.db")
    assert c.status == "warn" and "W-1:VERIFY" in c.detail
    Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert audit_orphans(log, wf, tmp_path / "durability.db").status == "ok"


def test_cli_resume_after_killed_run(tmp_path, monkeypatch, capsys):
    from psf.cli import main
    from psf.schema import load as load_factory
    repo = _repo(tmp_path)
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json,sys,pathlib\nt=json.load(sys.stdin)\n"
        "if t['role']=='implement' and t.get('workspace'): pathlib.Path(t['workspace'],'feature.txt').write_text('x')\n"
        "o={'triage':{'decision':'accept'},'spec':{'title':t['goal']},'implement':{'artifact_digest':'sha256:x'},"
        "'verify':{'passed':True,'findings':[]},'review':{'decision':'approve'}}[t['role']]\n"
        "print(json.dumps({'ok':True,'summary':'','output':o}))\n")
    monkeypatch.chdir(repo)
    assert main(["init", "--feedback", "off", "--mode", "yolo"]) == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "psf init")
    # A worker killed mid-verify, leaving its lease behind.
    log = EventLog(repo / ".psf" / "factory.db")
    dur = Durability(repo / ".psf" / "durability.db")
    f = Foreman(load_factory(repo / "factory"), Workflow(log), runner=CrashingRunner("verify"), durability=dur)
    with pytest.raises(Crash):
        f.run("add feature", work_id="W-cli", repo=repo, use_git=True, finish=False)
    dur.claim("W-cli", DEAD, ttl=3600)
    assert main(["audit", "--fast"]) == 0
    assert "W-cli:VERIFY" in capsys.readouterr().out
    cmd = ["--runner", "subprocess", "--command", f"python3 {agent}"]
    assert main(["resume", "W-cli", *cmd, "--commit"]) == 0
    out = capsys.readouterr().out
    assert "DONE" in out and "approved spec kept" in out
    assert "feature.txt" in _git(repo, "show", "--name-only", "--format=", "psf/W-cli")
    assert main(["resume", "W-cli", *cmd]) == 2  # DONE is not resumable
    assert "not resumable" in capsys.readouterr().err


class RecordingRunner(WritingRunner):
    def __init__(self):
        self.seen = {}

    def run(self, task):
        self.seen.setdefault(task.role, task.workspace)
        return super().run(task)


def test_review_gets_the_same_worktree_as_implement_and_verify(tmp_path):
    repo = _repo(tmp_path)
    log, wf, dur = _setup(tmp_path)
    r = RecordingRunner()
    Foreman(_factory(tmp_path), wf, runner=r, durability=dur).run(
        "g", work_id="W-3", repo=repo, use_git=True, finish=False)
    wt = repo.resolve() / ".psf" / "worktrees" / "W-3"
    assert r.seen["implement"] == r.seen["verify"] == r.seen["review"] == wt


# -- review round 1 regressions ----------------------------------------------

def test_slow_step_keeps_lease_and_live_owner_is_not_claimed(tmp_path):
    t = [0.0]
    d = Durability(tmp_path / "d.db", clock=lambda: t[0])
    me = f"psf-{os.getpid()}"
    e = d.claim("W", me, ttl=10)
    t[0] = 100.0  # one step outlived the TTL; the owner is still running
    assert d.claim("W", "psf-other", ttl=10) is None  # live owner: not taken
    assert d.renew("W", me, e, ttl=10) is True  # and the live owner is not fenced
    t[0] = 200.0
    d.expire("W", me, e)
    d.conn.execute("UPDATE leases SET owner=? WHERE work_id='W'", (DEAD,))
    d.conn.commit()
    assert d.claim("W", me, ttl=10) == e + 1  # a dead owner's expired lease is re-claimed
    assert d.renew("W", DEAD, e, ttl=10) is False  # and the dead owner is fenced


def test_resume_without_workspace_respects_retry_budget(tmp_path):
    log, wf, dur = _crash(tmp_path, "verify", use_git=False)
    w = wf.fold("W-1")
    for _ in range(w.max_attempts - w.attempts):  # earlier attempts used the budget up
        log.append("BuildCompleted", {"artifact_digest": "x", "summary": "", "ok": True},
                   actor="implement", work_id="W-1")
    res = Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert res.work.state == "BLOCKED"
    assert res.work.attempts == res.work.max_attempts
    assert "BuildCompleted" not in [e.type for e in log.for_work("W-1")[-3:]]


def test_active_seconds_skips_dead_time():
    from types import SimpleNamespace as N

    from psf.foreman import active_seconds

    def ev(ts, typ, to=None):
        return N(ts=ts, type=typ, payload={"to": to} if to else {})

    class L:
        def for_work(self, _):
            return [ev("2026-12-05T00:00:00Z", "StateChanged", "READY"),
                    ev("2026-12-05T00:00:10Z", "StateChanged", "BUILD"),
                    ev("2026-12-05T00:01:10Z", "BuildCompleted"),      # 60s working
                    ev("2026-12-05T05:00:00Z", "WorkResumed"),         # dead for hours: not counted
                    ev("2026-12-05T05:00:30Z", "VerifyCompleted")]     # 30s working
    assert active_seconds(L(), "W") == 90


def test_worktree_lookup_prefers_cwd_then_git_root(tmp_path, monkeypatch):
    from psf.cli import _worktree_repo
    repo = _repo(tmp_path)
    sub = repo / "sub"
    (sub / ".psf" / "worktrees" / "W-s").mkdir(parents=True)
    (repo / ".psf" / "worktrees" / "W-r").mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert _worktree_repo("W-s") == sub
    assert _worktree_repo("W-r").resolve() == repo.resolve()
    assert _worktree_repo("W-none") == sub


def test_takeover_not_logged_when_claim_is_lost(tmp_path, monkeypatch):
    log, wf, dur = _crash(tmp_path, "implement", use_git=False)
    monkeypatch.setattr(dur, "claim", lambda *a, **k: None)  # another process wins the race
    with pytest.raises(GateError):
        Foreman(_factory(tmp_path), wf, runner=WritingRunner(), durability=dur).resume("W-1")
    assert "LeaseTakenOver" not in [e.type for e in log.for_work("W-1")]


# -- review round 2 regressions ----------------------------------------------

def test_reused_pid_is_not_a_live_owner(tmp_path):
    from psf.durability import owner_alive, owner_name
    me = owner_name()
    assert "@" in me and owner_alive(me) is True
    reused = f"psf-{os.getpid()}@SomeOtherStartTime"  # same pid, different process
    assert owner_alive(reused) is False
    t = [0.0]
    d = Durability(tmp_path / "d.db", clock=lambda: t[0])
    d.claim("W", reused, ttl=10)
    t[0] = 100.0
    assert d.claim("W", me, ttl=10) == 2  # recoverable, not locked forever


def test_dead_time_before_takeover_is_not_charged():
    from types import SimpleNamespace as N

    from psf.foreman import active_seconds

    def ev(ts, typ, to=None):
        return N(ts=ts, type=typ, payload={"to": to} if to else {})

    class L:
        def for_work(self, _):
            return [ev("2026-12-05T00:00:10Z", "StateChanged", "BUILD"),
                    ev("2026-12-05T00:01:10Z", "BuildCompleted"),
                    ev("2026-12-05T09:00:00Z", "LeaseTakenOver"),
                    ev("2026-12-05T09:00:01Z", "WorkResumed"),
                    ev("2026-12-05T09:00:11Z", "VerifyCompleted")]
    assert active_seconds(L(), "W") == 70


def test_worktree_found_via_git_from_anywhere(tmp_path, monkeypatch):
    from psf.cli import _worktree_repo
    repo = _repo(tmp_path)
    run_dir = repo / "pkg"
    (run_dir / ".psf" / "worktrees").mkdir(parents=True)
    _git(repo, "worktree", "add", "-b", "psf/W-g", str(run_dir / ".psf" / "worktrees" / "W-g"))
    elsewhere = repo / "docs"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert _worktree_repo("W-g").resolve() == run_dir.resolve()


def test_legacy_owner_long_expired_is_recoverable(tmp_path):
    from psf.durability import LEGACY_OWNER_GRACE
    t = [0.0]
    d = Durability(tmp_path / "d.db", clock=lambda: t[0])
    d.claim("W", "psf-1", ttl=10)  # pid 1 is always alive; no start time recorded
    t[0] = 100.0
    assert d.claim("W", "psf-x", ttl=10) is None  # recently expired: still treated as held
    t[0] = 10 + LEGACY_OWNER_GRACE + 1
    assert d.claim("W", "psf-x", ttl=10) == 2
