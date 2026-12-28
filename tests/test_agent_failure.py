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
