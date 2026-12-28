"""Six small stops that gave no reason, or the wrong one."""

import subprocess
import sys
import traceback

import pytest

from psf.cli import main
from psf.events import EventLog
from test_adapter_answers import APPROVE, answer
from test_agent_failure import repo, run  # noqa: F401
from test_early_stops import git_repo, go_on  # noqa: F401
from test_github_remote import two  # noqa: F401


def factory_text(repo, old, new):  # noqa: F811
    f = repo / "factory" / "factory.yml"
    assert old in f.read_text()
    f.write_text(f.read_text().replace(old, new, 1))


# -- the supervisor on resume --------------------------------------------------

@pytest.mark.parametrize("where", ["flag", "factory"])
def test_a_resume_can_go_on_without_the_supervisor(git_repo, capsys, where):  # noqa: F811
    wrong = '{"ok": true, "output": {"passed": false, "findings": ["wrong"]}}'
    how = f"sys.exit('stop')\nif role == 'verify' and 'verify' not in calls: print({wrong!r}); sys.exit()"
    if where == "factory":
        factory_text(git_repo, "limits:", "classifier:\n  provider: mock\n  supervisor:\n    enabled: true\nlimits:")
    _, item, _, _ = run(git_repo, capsys, "spec", times=1, how=how, args=["--supervise"] if where == "flag" else [])
    assert item["state"] == "BLOCKED" and main(["unblock", item["id"]]) == 0
    assert main(["resume", item["id"], "--no-supervise", "--command", f"python3 {git_repo / 'agent.py'}"]) == 0
    assert "SupervisorAssessed" not in [e.type for e in EventLog(".psf/factory.db").for_work(item["id"])]


# -- a review that is too long -------------------------------------------------

def test_a_review_that_is_too_long_says_so(capsys, tmp_path):
    long = APPROVE.replace('"ok"', '"' + "n" * 25_000 + '"')
    got = answer(capsys, tmp_path, "review", long)
    assert got["ok"] is False and "no clear decision" in got["summary"]
    assert f"{len(long)} characters" in got["summary"] and "last 20000" in got["summary"]


def test_the_reason_reaches_the_person(repo, capsys, monkeypatch, tmp_path):  # noqa: F811
    fake = tmp_path / "hbin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"""#!{sys.executable}
import json, sys
p = sys.argv[2]
out = "SUMMARY: x" if "SUMMARY:" in p else '{{"decision": "approve", "notes": "' + "n" * 25000 + '"}}' if '"approve"' in p else '{{"passed": true}}' if '"passed"' in p else '{{"decision": "spec"}}' if '"decision":"spec"' in p else '{{"title": "t"}}'
print(json.dumps({{"result": out}}))
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    assert main(["run", "x", "--no-ask", "--harness", "claude"]) == 3
    assert "last 20000" in capsys.readouterr().err


def test_a_short_unclear_review_is_described_as_before(capsys, tmp_path):
    assert answer(capsys, tmp_path, "review", "Looks fine.")["summary"] == "no clear decision in the review: Looks fine."


# -- --git without a commit ----------------------------------------------------

@pytest.mark.parametrize("flag", ["--git", "--commit"])
@pytest.mark.parametrize("kind", ["no commit", "no repo"])
def test_git_without_a_commit_is_refused_before_any_agent_runs(repo, capsys, flag, kind):  # noqa: F811
    if kind == "no commit":
        subprocess.run(["git", "init", "-q"], check=True)
    (repo / "agent.py").write_text("raise SystemExit('an agent ran')")
    capsys.readouterr()
    assert main(["run", "x", "--no-ask", flag, "--runner", "subprocess", "--command", f"{sys.executable} agent.py"]) == 2
    err = capsys.readouterr().err
    assert flag in err and "commit" in err and "an agent ran" not in err
    assert not EventLog(".psf/factory.db").work_ids()


def test_a_worktree_that_git_refuses_is_a_message(git_repo, capsys):  # noqa: F811
    (git_repo / ".git" / "refs" / "heads" / "psf").write_text("0" * 40)       # a file where git needs a folder
    try:
        code, _, text, _ = run(git_repo, capsys, "none", args=["--git"])
    except subprocess.CalledProcessError:
        pytest.fail(traceback.format_exc())
    assert code == 2 and "run stopped: git failed: " in text and "psf resume" in text


# -- a key nobody reads --------------------------------------------------------

@pytest.mark.parametrize("old, new, says", [
    ("gates:", "gates:\n  verify_commands: pytest -q", "gates has unknown keys: 'verify_commands' (did you mean 'verify_command'?)"),
    ("limits:", "limits:\n  max_minute: 3", "limits has unknown keys: 'max_minute' (did you mean 'max_minutes'?)"),
    ("limits:", "limits:\n  zzz: 3\n  1: 2", "limits has unknown keys: '1', 'zzz'")])
def test_a_misspelt_gate_or_limit_is_an_error(repo, capsys, old, new, says):  # noqa: F811
    factory_text(repo, old, new)
    assert main(["validate"]) == 1
    assert says in capsys.readouterr().err


def test_every_key_psf_reads_is_known(repo, capsys):  # noqa: F811
    factory_text(repo, "gates:", "gates:\n  verify_command: 'true'\n  code_review: {max_highs: 2}")
    factory_text(repo, "limits:", "limits:\n  max_minutes: 3\n  max_usd: 2")
    assert main(["validate"]) == 0


# -- --github that fails -------------------------------------------------------

def test_a_refused_push_says_why(two, git_repo, capsys):  # noqa: F811
    hook = git_repo / ".git/hooks/pre-push"
    hook.write_text("#!/bin/sh\necho the hook says no >&2\nexit 1\n")
    hook.chmod(0o755)
    code, item, text, pushed, calls = two(capsys)
    assert (code, item["state"]) == (0, "DONE") and not any(pushed.values()) and not calls
    assert "no draft PR" in text and "git push failed" in text and "the hook says no" in text
    assert f"psf/{item['id']}" in text and "UNKNOWN" not in text


def test_a_failed_gh_says_why(two, tmp_path, capsys):  # noqa: F811
    (tmp_path / "ghbin" / "gh").write_text("#!/bin/sh\necho 'not logged in \033[2J' >&2\nexit 1\n")
    _, _, text, _, _ = two(capsys)
    assert "gh pr create failed: not logged in" in text and "\033" not in text


# -- bytes that are not text ---------------------------------------------------

def test_odd_bytes_in_a_command_and_a_reason(repo, capsys):  # noqa: F811
    script = "import json,sys; r=json.load(sys.stdin)['role']; print(json.dumps({'ok': True, 'output': {'decision': 'spec' if r=='triage' else 'approve', 'title': 't', 'passed': True, 'artifact_digest': 'x'}}))"
    (repo / "a.py").write_text(script)
    assert main(["run", "x", "--no-ask", "--no-approve", "--runner", "subprocess", "--command", f"{sys.executable} a.py caf\udce9"]) == 3
    work_id = EventLog(".psf/factory.db").work_ids()[0]
    assert main(["cancel", work_id, "--reason", "caf\udce9"]) == 0
    log = EventLog(".psf/factory.db")
    assert log.for_work(work_id)[-1].payload["reason"] == "caf\ufffd" and log.verify_chain()[0]
