"""A run that stops before its build says why and can go on; and small faults in the words of a stop."""

import json
import subprocess

import pytest
import yaml

from psf.cli import main
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import Workflow
from test_agent_failure import repo, run  # noqa: F401
from test_psf import make_factory

BAD = ["triage", "spec"]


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
    wf.log.append("RunOptions", {"git": False, "commit": False, "approve": True}, work_id=new.id)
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
    assert runner.builds == 1 and result.work.state == "BLOCKED" and "max_minutes" in result.work.why_blocked()
