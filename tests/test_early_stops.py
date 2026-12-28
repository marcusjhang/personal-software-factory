"""A run that stops before its build says why and can go on; and small faults in the words of a stop."""

import json
import subprocess

import pytest
import yaml

from psf.cli import main
from psf.durability import Fenced
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import GateError, Workflow
from test_agent_failure import repo, run  # noqa: F401
from test_psf import make_factory

BAD = ["triage", "spec"]
CHANGE = """import os; open(os.path.join(task["workspace"], "new.txt"), "w").write("x"); print(json.dumps({"ok": True, "output": {"artifact_digest": "sha256:x"}})); sys.exit()"""


@pytest.fixture
def git_repo(repo):  # noqa: F811
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@t"], ["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(["git", *args], check=True, capture_output=True)
    return repo


def go_on(item, git_repo, capsys):
    assert main(["unblock", item["id"]]) == 0
    capsys.readouterr()
    code = main(["resume", item["id"], "--command", f"python3 {git_repo / 'agent.py'}"])
    out, err = capsys.readouterr()
    main(["status", item["id"], "--json"])
    return code, out + err, json.loads(capsys.readouterr().out)[0]


def test_a_triage_that_crashes_is_not_a_rejection(repo, capsys):  # noqa: F811
    code, item, text, _ = run(repo, capsys, "triage")
    assert (code, item["state"]) == (3, "BLOCKED")
    assert "BLOCKED: the triage agent failed: " in text and "the disk is full" in item["blocked_reason"]


def test_a_rejected_goal_says_so(repo, capsys):  # noqa: F811
    answer = {"ok": True, "output": {"decision": "reject"}, "summary": "not a goal \x1b[2J for this repo"}
    code, item, text, _ = run(repo, capsys, "triage", how=f"print({json.dumps(answer)!r}); sys.exit()")
    assert (code, item["state"]) == (3, "REJECTED")
    assert "REJECTED: the triage agent rejected the goal: not a goal" in text and "\x1b" not in text


@pytest.mark.parametrize("bad", BAD)
def test_an_early_stop_goes_on_after_unblock(git_repo, capsys, bad):
    code, item, _, _ = run(git_repo, capsys, bad, times=1, args=["--commit"])
    assert (code, item["state"]) == (3, "BLOCKED")
    code, text, item = go_on(item, git_repo, capsys)
    assert (code, item["state"]) == (0, "DONE"), text
    assert "approved spec kept" not in text
    calls = (git_repo / "seen").read_text().split()
    assert calls == (["triage", "triage", "spec"] if bad == "triage" else ["triage", "spec", "spec"]) + ["implement", "verify", "verify", "review"]
    # --commit of the run still holds, although the resume did not repeat it
    assert "HandoffCommitted" in [e.type for e in EventLog(".psf/factory.db").for_work(item["id"])]


@pytest.mark.parametrize("bad", BAD)
def test_a_resume_does_not_skip_the_approval_the_run_asked_for(git_repo, capsys, bad):
    _, item, _, _ = run(git_repo, capsys, bad, times=1, args=["--no-approve"])
    code, _, item = go_on(item, git_repo, capsys)
    assert (code, item["state"]) == (3, "SPEC_REVIEW") and not item["approval_digest"]


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("file, flag, ends", [("yolo", "hitl", "SPEC_REVIEW"), ("hitl", "yolo", "DONE")])
def test_the_mode_of_the_run_decides_who_approves_not_the_file(git_repo, capsys, bad, file, flag, ends):
    assert main(["mode", file]) == 0
    _, item, _, _ = run(git_repo, capsys, bad, times=1, args=["--no-approve", "--mode", flag])
    _, _, item = go_on(item, git_repo, capsys)
    assert item["state"] == ends


@pytest.mark.parametrize("bad", BAD)
def test_the_approval_gate_of_the_run_holds_when_the_file_drops_it_later(git_repo, capsys, bad):
    _, item, _, _ = run(git_repo, capsys, bad, times=1, args=["--no-approve"])
    factory = git_repo / "factory/factory.yml"
    raw = yaml.safe_load(factory.read_text())
    raw.setdefault("gates", {})["spec_approval"] = False
    factory.write_text(yaml.safe_dump(raw))
    code, _, item = go_on(item, git_repo, capsys)
    assert (code, item["state"]) == (3, "SPEC_REVIEW") and not item["approval_digest"]


@pytest.mark.parametrize("mode, gate, approve, who", [
    ("yolo", True, False, "policy:auto:yolo"), ("hitl", False, False, "policy:auto"), ("hitl", True, True, "owner"), ("hitl", True, False, "")])
def test_who_approves_the_spec(tmp_path, mode, gate, approve, who):
    factory = make_factory(tmp_path)
    factory.mode = mode
    factory.gates["spec_approval"] = gate
    work = Foreman(factory, Workflow(EventLog(tmp_path / "l.db"))).run("g", approve=approve).work
    assert (work.approval_actor or "") == who and (work.state == "SPEC_REVIEW") == (not who)


def test_git_of_the_run_still_holds_without_commit(git_repo, capsys):
    _, item, _, _ = run(git_repo, capsys, "spec", times=1, args=["--git"])
    assert go_on(item, git_repo, capsys)[0] == 0
    assert (git_repo / ".psf" / "worktrees" / item["id"]).is_dir()


def early(tmp_path, monkeypatch, runner=None):
    """An item in SPEC whose worker holds the lease, and a foreman that wants to go on with it."""
    from psf.durability import Durability

    d = Durability(tmp_path / "d.db")
    f = Foreman(make_factory(tmp_path), Workflow(EventLog(tmp_path / "l.db")), durability=d, runner=runner)
    work = f.wf.transition(f.wf.create("g"), "TRIAGE")
    f.wf.log.append("RunOptions", {"git": False, "commit": False, "approver": "owner"}, work_id=work.id)
    return f, d, work


@pytest.mark.parametrize("alive", [True, False])
def test_an_early_resume_takes_over_only_from_a_dead_worker(tmp_path, monkeypatch, alive):
    f, d, work = early(tmp_path, monkeypatch)
    assert d.claim(work.id, "someone", ttl=999)
    monkeypatch.setattr("psf.foreman.owner_alive", lambda owner: alive)
    if alive:
        with pytest.raises(GateError, match="already leased"):
            f.resume(work.id)
    else:
        assert f.resume(work.id).work.state in ("DONE", "HANDOFF")


@pytest.mark.parametrize("role, state", [("triage", "TRIAGE"), ("spec", "SPEC")])
def test_a_worker_that_lost_its_lease_writes_nothing_after_its_agent(tmp_path, monkeypatch, role, state):
    from psf.agents import MockRunner

    class Slow(MockRunner):
        def run(self, task):
            if task.role == role:
                monkeypatch.setattr("psf.durability.owner_alive", lambda owner: False)
                d.expire(work.id, *f._lease)
                assert d.claim(work.id, "newer", ttl=999)
            return super().run(task)

    f, d, work = early(tmp_path, monkeypatch, Slow())
    with pytest.raises(Fenced):
        f.resume(work.id)
    assert f.wf.fold(work.id).state == state


def test_a_refused_handoff_commit_names_the_cause_before_the_path(git_repo, capsys):
    hook = git_repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\necho the hook says no >&2\nexit 1\n")
    hook.chmod(0o755)
    _, item, _, _ = run(git_repo, capsys, "implement", times=1, how=CHANGE, args=["--commit"])
    why = item["blocked_reason"]
    assert item["state"] == "BLOCKED" and 0 < why.index("the hook says no") < why.index("worktree kept at")


def test_an_early_stop_from_an_older_psf_is_not_guessed(git_repo, capsys, monkeypatch):
    append = EventLog.append
    with monkeypatch.context() as m:
        m.setattr(EventLog, "append", lambda self, type_, *a, **k: None if type_ == "RunOptions" else append(self, type_, *a, **k))
        _, item, _, _ = run(git_repo, capsys, "spec", times=1, args=["--commit"])
    code, text, item = go_on(item, git_repo, capsys)
    assert (code, item["state"]) == (2, "SPEC") and "start a new run" in text


def test_audit_lists_a_run_killed_before_its_build(tmp_path):
    from psf.audit import audit_orphans

    wf = Foreman(make_factory(tmp_path), Workflow(EventLog(tmp_path / "l.db"))).wf
    old = wf.transition(wf.create("old"), "TRIAGE")
    new = wf.transition(wf.create("new"), "TRIAGE")
    wf.log.append("RunOptions", {"git": False, "commit": False, "approver": "owner"}, work_id=new.id)
    detail = audit_orphans(wf.log, wf, tmp_path / "none.db").detail
    assert new.id in detail and old.id not in detail


def blocked(tmp_path, findings, reason="retry budget exhausted"):
    wf = Foreman(make_factory(tmp_path), Workflow(EventLog(tmp_path / "l.db"))).wf
    work = wf.create("g")
    wf.log.append("VerifyCompleted", {"passed": False, "findings": findings}, actor="v", work_id=work.id)
    return wf.transition(wf.fold(work.id), "BLOCKED", reason=reason).why_blocked()


def test_the_build_crash_that_ended_it_comes_before_an_older_crash(tmp_path):
    why = blocked(tmp_path, ["a finding", "the verify agent failed: old", "the implement agent failed: API key expired"])
    assert why == "no attempts left; the implement agent failed: API key expired; the verify agent failed: old; a finding"


def test_a_finding_about_a_supervisor_is_kept(tmp_path):
    why = blocked(tmp_path, ["supervisor: restart loop never ends", "supervisor: steer (x) \u2014 address the verification findings"])
    assert why == "no attempts left; supervisor: restart loop never ends"


def test_a_silent_check_shows_its_exit_code(repo, capsys):  # noqa: F811
    factory = repo / "factory/factory.yml"
    raw = yaml.safe_load(factory.read_text())
    raw.setdefault("gates", {})["verify_command"] = "false"
    factory.write_text(yaml.safe_dump(raw))
    _, item, _, _ = run(repo, capsys, "none")
    assert "verify_command failed (false): exit code 1, no output" in item["blocked_reason"]


def test_the_time_limit_also_holds_between_failed_verifications(tmp_path, monkeypatch):
    from psf import foreman as f
    from psf.agents import AgentResult, MockRunner

    clock = [0.0]
    monkeypatch.setattr(f.time, "monotonic", lambda: clock[0])

    class Slow(MockRunner):
        builds = 0

        def run(self, task):
            if task.role == "implement":
                self.builds += 1
                clock[0] += 61
            if task.role == "verify":
                return AgentResult(True, {"passed": False, "findings": ["wrong"]})
            return super().run(task)

    factory = make_factory(tmp_path)
    factory.limits.update(max_minutes=1, max_attempts=5)
    runner = Slow()
    result = Foreman(factory, Workflow(EventLog(tmp_path / "l.db")), runner=runner).run("g")
    assert runner.builds == 1 and result.work.state == "BLOCKED"
    assert "max_minutes" in result.work.why_blocked() and result.work.why_blocked().endswith("; wrong")


@pytest.mark.parametrize("state", ["SPEC", "BUILD"])
def test_a_resume_that_another_one_overtook_does_not_build_again(tmp_path, monkeypatch, state):
    f, _, work = early(tmp_path, monkeypatch)
    if state == "BUILD":
        work = f.wf.approve_spec(f.wf.record_spec(f.wf.transition(work, "SPEC"), {"title": "t"}, actor="spec"), approver="owner")
    other = Foreman(f.factory, f.wf)
    acquire = f._acquire

    def late(work_id, **kwargs):
        assert other.resume(work_id).work.state in ("DONE", "HANDOFF")
        acquire(work_id, **kwargs)
    monkeypatch.setattr(f, "_acquire", late)
    with pytest.raises(GateError, match="went on"):
        f.resume(work.id)
    assert [e.type for e in f.wf.log.for_work(work.id)].count("BuildCompleted") == 1
    assert f._lease is None


def test_out_of_time_after_a_review_shows_what_the_review_asked_for():
    from psf.state import WorkItem

    item = WorkItem(id="W", goal="g", state="BLOCKED", blocked_reason="budget:max_minutes", review={"decision": "revise", "notes": "line 3 is wrong"})
    assert "the review asked for changes: line 3 is wrong" in item.why_blocked()
    item.review = {"decision": "approve", "notes": "fine"}
    assert "review" not in item.why_blocked()


@pytest.mark.parametrize("supervise", [True, False])
def test_a_resume_keeps_the_supervisor_of_the_run(git_repo, capsys, supervise):
    """The spec agent crashes in the run; the first verification after the resume fails, and then a supervisor is asked."""
    wrong = {"ok": True, "output": {"passed": False, "findings": ["wrong"]}}
    how = f"sys.exit('stop')\nif role == 'verify' and 'verify' not in calls: print({json.dumps(wrong)!r}); sys.exit()"
    _, item, _, _ = run(git_repo, capsys, "spec", times=1, how=how, args=["--supervise", "--classifier", "mock"] if supervise else [])
    assert item["state"] == "BLOCKED"
    go_on(item, git_repo, capsys)
    assert ("SupervisorAssessed" in [e.type for e in EventLog(".psf/factory.db").for_work(item["id"])]) is supervise
