"""An agent that crashed gave no verdict, so its step never counts as done."""

import json
import subprocess
import sys

import pytest

from psf.cli import main

AGENT = """
import json, pathlib, sys
task = json.load(sys.stdin)
role = task["role"]
seen = pathlib.Path(%(seen)r)
calls = seen.read_text().split() if seen.exists() else []
seen.write_text(" ".join(calls + [role]))
with open(%(seen)r + ".tasks", "a") as f:
    f.write(json.dumps(task) + "\\n")
if role == %(bad)r and calls.count(role) < %(times)d:
    %(how)s
out = {"verify": {"passed": True, "findings": []}, "review": {"decision": "approve"}, "triage": {"decision": "spec"},
       "implement": {"artifact_digest": "sha256:x"}}.get(role, {"title": "t"})
print(json.dumps({"ok": True, "output": out}))
"""
CRASH = "sys.exit('noise ' * 900 + 'the disk is full')"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == 0
    return tmp_path


def run(repo, capsys, bad, *, times=99, how=CRASH, args=()):
    (repo / "agent.py").write_text(AGENT % {"seen": str(repo / "seen"), "bad": bad, "times": times, "how": how})
    capsys.readouterr()
    code = main(["run", "x", "--no-ask", "--finish", "--runner", "subprocess", "--command", f"{sys.executable} {repo / 'agent.py'}", *args])
    out, err = capsys.readouterr()
    main(["status", "--json"])
    item = json.loads(capsys.readouterr().out)[-1]
    return code, item, out + err, (repo / "seen").read_text().split()


@pytest.mark.parametrize("bad", ["spec", "implement", "verify", "review"])
def test_a_crashed_agent_never_ends_done(repo, capsys, bad):
    code, item, text, _ = run(repo, capsys, bad)
    assert (code, item["state"]) == (3, "BLOCKED")
    assert f"the {bad} agent failed" in text and "the disk is full" in text


def test_a_crashed_build_is_an_attempt_and_is_not_verified(repo, capsys):
    code, item, _, calls = run(repo, capsys, "implement")
    assert calls == ["triage", "spec", "implement", "implement"] and item["attempts"] == item["max_attempts"] == 2


def test_a_build_that_crashes_once_is_tried_again(repo, capsys):
    code, item, text, calls = run(repo, capsys, "implement", times=1)
    assert (code, item["state"]) == (0, "DONE") and "BLOCKED" not in text
    assert calls == ["triage", "spec", "implement", "implement", "verify", "verify", "review"]          # two verifiers by default
    again = [json.loads(line) for line in (repo / "seen.tasks").read_text().splitlines()][3]
    assert "the disk is full" in again["feedback"][-1]


@pytest.mark.parametrize("bad", ["spec", "implement", "verify", "review"])
def test_an_answer_marked_as_failed_is_not_a_pass(repo, capsys, bad):
    answer = {"ok": False, "summary": "gave up", "output": {"passed": True, "decision": "approve", "title": "t", "artifact_digest": "sha256:x"}}
    code, item, text, _ = run(repo, capsys, bad, how=f"print({json.dumps(answer)!r}); sys.exit()")
    assert (code, item["state"]) == (3, "BLOCKED") and "gave up" in text


def test_a_blocked_review_continues_with_the_same_build(repo, capsys):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    code, item, _, _ = run(repo, capsys, "review", times=1, args=["--git"])
    assert (code, item["state"]) == (3, "BLOCKED")
    assert main(["unblock", item["id"]]) == 0
    assert main(["resume", item["id"], "--runner", "subprocess", "--command", f"{sys.executable} {repo / 'agent.py'}"]) == 0
    assert "DONE" in capsys.readouterr().out
    assert (repo / "seen").read_text().split() == ["triage", "spec", "implement", "verify", "verify", "review", "review"]


def test_a_review_that_crashes_on_resume_says_so(repo, capsys):
    _, item, _, _ = run(repo, capsys, "review")
    main(["unblock", item["id"]])
    capsys.readouterr()
    assert main(["resume", item["id"], "--runner", "subprocess", "--command", f"{sys.executable} {repo / 'agent.py'}"]) == 3
    assert "the review agent failed" in capsys.readouterr().err


def resume(repo, item, *args):
    assert main(["unblock", item["id"]]) == 0
    return main(["resume", item["id"], "--runner", "subprocess", "--command", f"{sys.executable} {repo / 'agent.py'}", *args])


HALF = "pathlib.Path(task['workspace'], 'feature.txt').write_text('HALF'); " + CRASH


@pytest.fixture
def git_repo(repo):
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)
    return repo


def test_a_half_build_is_never_accepted_on_resume(git_repo, capsys):
    code, item, _, _ = run(git_repo, capsys, "implement", how=HALF, args=["--commit"])
    assert (code, item["state"]) == (3, "BLOCKED")
    for _ in range(2):
        assert resume(git_repo, item, "--commit") == 3
        assert "the last build failed" in capsys.readouterr().err
    assert "verify" not in (git_repo / "seen").read_text()
    assert not subprocess.run(["git", "log", "--oneline", f"psf/{item['id']}", "--", "feature.txt"], capture_output=True, text=True).stdout


def test_a_run_killed_after_a_failed_build_builds_again(git_repo, capsys, monkeypatch):
    from psf.state import Workflow

    def killed(*a, **k):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(Workflow, "record_verification", killed)
        with pytest.raises(KeyboardInterrupt):
            run(git_repo, capsys, "implement", times=1, how=HALF, args=["--git"])
    capsys.readouterr()
    main(["status", "--json"])
    item = json.loads(capsys.readouterr().out)[-1]
    assert item["state"] == "VERIFY"
    assert main(["resume", item["id"], "--runner", "subprocess", "--command", f"{sys.executable} {git_repo / 'agent.py'}"]) == 0
    assert (git_repo / "seen").read_text().split() == ["triage", "spec", "implement", "implement", "verify", "verify", "review"]


@pytest.mark.parametrize("answer", ["5", "[]", '"x"', "null", '{"ok": true, "output": 5}'])
def test_an_answer_of_the_wrong_shape_is_a_failure(repo, capsys, answer):
    code, item, text, _ = run(repo, capsys, "implement", how=f"print({answer!r}); sys.exit()")
    assert (code, item["state"]) == (3, "BLOCKED") and "unparseable agent output" in text


def test_audit_accepts_an_unblocked_item_and_only_to_where_it_was(git_repo, capsys):
    from psf.audit import audit_ledger
    from psf.events import EventLog
    from psf.state import Workflow

    _, item, _, _ = run(git_repo, capsys, "review", times=1, args=["--git"])
    assert resume(git_repo, item) == 0
    log = EventLog(".psf/factory.db")
    result = {c.name: c.status for c in audit_ledger(log, Workflow(log))}
    assert result["state.illegal_transitions"] == "ok"
    log.append("StateChanged", {"from": "DONE", "to": "BLOCKED", "reason": ""}, actor="x", work_id=item["id"])
    log.append("StateChanged", {"from": "BLOCKED", "to": "REVIEW", "reason": ""}, actor="x", work_id=item["id"])
    result = {c.name: c.status for c in audit_ledger(log, Workflow(log))}
    assert result["state.illegal_transitions"] == "fail"


@pytest.mark.parametrize("output", [{"notes": "broken"}, {"decision": "maybe", "notes": "n"}, {"decision": ["approve"]}, {"decision": "unclear", "blocking": True}])
def test_a_review_of_your_own_command_without_a_decision_is_not_an_approval(repo, capsys, output):
    how = f'print(json.dumps({{"ok": True, "output": {output!r}, "summary": "do not merge " + "x" * 900}})); sys.exit()'
    code, item, text, _ = run(repo, capsys, "review", how=how)
    assert (code, item["state"]) == (3, "BLOCKED")
    assert f"no clear decision in the review (decision: {output.get('decision')})" in text


def test_a_long_review_without_a_decision_says_why_it_stopped(repo, capsys):
    how = 'sys.path.insert(0, "."); from psf.adapters import common; common.run_task = lambda *a, **k: (".", 0, "This is wrong. " * 60, ""); common.handle(task, "claude")'
    code, _, text, _ = run(repo, capsys, "review", how=how)
    assert code == 3 and "no clear decision in the review" in text
