"""Six small stops that gave no reason, or the wrong one."""

import shlex
import subprocess
import sys
import time
import traceback

import pytest

from psf.cli import main
from psf.events import EventLog
from psf.state import Workflow
from test_adapter_answers import APPROVE, answer
from test_agent_failure import AGENT, repo, run  # noqa: F401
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


# -- found in the first check of 0.4.16 ----------------------------------------

@pytest.mark.parametrize("fault", ["gates:\n  verify_commands: pytest", "gates:\n  [a]: 1\n  - x"])
def test_a_broken_factory_file_does_not_undo_the_feedback_opt_out(repo, capsys, monkeypatch, fault):  # noqa: F811
    assert main(["feedback", "opt-out"]) == 0
    factory_text(repo, "gates:", fault)
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: pytest.fail("it called gh") if cmd[0] == "gh" else real(cmd, *a, **k))
    capsys.readouterr()
    for args in (["export", "--github", "o/r"], ["status"]):
        assert main(["feedback", *args]) == 5
        out, err = capsys.readouterr()
        assert "invalid factory definition" in err and "hint" not in out


def test_without_a_factory_the_feedback_defaults_hold(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["feedback", "status"]) == 0 and "mode=hint" in capsys.readouterr().out
    assert main(["--factory", "elsewhere", "feedback", "status"]) == 5


@pytest.mark.parametrize("flag", ["--git", "--commit"])
def test_the_message_after_a_refused_worktree_leads_to_the_work(git_repo, capsys, flag):  # noqa: F811
    """Without repeating --git or --commit: the run had it, so the resume has it too."""
    from test_early_stops import CHANGE
    block = git_repo / ".git" / "refs" / "heads" / "psf"
    block.write_text("0" * 40)
    code, item, text, _ = run(git_repo, capsys, "implement", how=CHANGE, args=[flag])
    assert code == 2 and f"psf resume {item['id']} {flag} --command" in text
    block.unlink()
    assert main(["resume", item["id"], "--command", f"python3 {git_repo / 'agent.py'}"]) == 0
    assert (git_repo / ".psf" / "worktrees" / item["id"] / "new.txt").exists()
    assert ("HandoffCommitted" in [e.type for e in EventLog(".psf/factory.db").for_work(item["id"])]) is (flag == "--commit")


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def busy(git_repo):  # noqa: F811
    """A repo in use: an edit and a new file that are not committed."""
    (git_repo / "README.txt").write_text("v1")
    git("add", "README.txt")
    git("commit", "-qm", "readme")
    (git_repo / "README.txt").write_text("not finished")
    (git_repo / "notes.txt").write_text("private")
    before = git("rev-parse", "main"), git("status", "--short")
    yield git_repo
    assert (git("rev-parse", "main"), git("status", "--short")) == before


@pytest.mark.parametrize("stop", ["timeout", "ctrl-c"])
def test_a_worktree_that_takes_too_long_leaves_nothing_half_done(busy, capsys, monkeypatch, stop):
    """git starts a helper that goes on writing; it must be gone before the clean-up."""
    hook = busy / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\n(i=0; while [ $i -lt 40 ]; do mkdir -p \"$PWD\"; echo $i > \"$PWD/late$i\"; i=$((i+1)); sleep 0.1; done)\n")
    hook.chmod(0o755)
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 1)
    capsys.readouterr()
    if stop == "ctrl-c":
        real = subprocess.Popen.communicate

        def interrupted(self, *args, **kwargs):
            if kwargs.get("timeout") == 1:
                time.sleep(0.5)
                raise KeyboardInterrupt
            return real(self, *args, **kwargs)
        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(subprocess.Popen, "communicate", interrupted)
            main(["run", "x", "--no-ask", "--commit", "--runner", "mock"])
    else:
        assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 2
        assert "gave no answer in 1 seconds" in capsys.readouterr().err
    work_id = EventLog(busy / ".psf/factory.db").work_ids()[0]
    time.sleep(0.5)
    assert not (busy / ".psf/worktrees" / work_id).exists() and work_id not in git("worktree", "list")
    hook.unlink()
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 60)
    assert main(["resume", work_id, "--commit"]) == 0
    assert git("log", "--format=%s", "-1", f"psf/{work_id}").strip() != "readme"


@pytest.mark.parametrize("command", ["resume", "handoff"])
def test_a_folder_that_is_not_the_worktree_is_never_committed(busy, capsys, command):
    """What a killed git can leave: files without .git, so that git there means the repo of the user."""
    (busy / ".git/refs/heads/psf").write_text("0" * 40)
    assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 2
    (busy / ".git/refs/heads/psf").unlink()
    work_id = EventLog(busy / ".psf/factory.db").work_ids()[0]
    half = busy / ".psf/worktrees" / work_id
    half.mkdir(parents=True)
    (half / "README.txt").write_text("v1")
    if command == "handoff":
        wf = Workflow(EventLog(busy / ".psf/factory.db"))
        for state in ("BUILD", "VERIFY", "REVIEW", "HANDOFF"):
            wf.log.append("StateChanged", {"from": "", "to": state, "reason": ""}, work_id=work_id)
    capsys.readouterr()
    assert main([command, work_id]) in (2, 3)
    err = capsys.readouterr().err
    assert "is not a git worktree of its own" in err and str(half) in err
    assert (half / "README.txt").exists()


def test_a_locked_worktree_that_is_elsewhere_keeps_its_registration(git_repo, capsys):  # noqa: F811
    (git_repo / ".git/refs/heads/psf").write_text("0" * 40)
    assert main(["run", "x", "--no-ask", "--git", "--runner", "mock"]) == 2
    (git_repo / ".git/refs/heads/psf").unlink()
    work_id = EventLog(git_repo / ".psf/factory.db").work_ids()[0]
    path = git_repo / ".psf/worktrees" / work_id
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(path))
    git("worktree", "lock", str(path))
    path.rename(git_repo / "away")
    assert main(["resume", work_id, "--git"]) == 2
    assert work_id in git("worktree", "list")


@pytest.mark.parametrize("args", [["feedback", "opt-out"], ["feedback", "opt-in"], ["mode", "yolo"], ["harness", "claude"]])
@pytest.mark.parametrize("fault", ["gates:\n  - [", None])
def test_a_command_that_writes_the_factory_file_says_what_is_wrong_with_it(repo, capsys, args, fault):  # noqa: F811
    f = repo / "factory" / "factory.yml"
    f.write_text(fault) if fault else f.unlink()
    assert main(args) == 5
    assert "error: " in capsys.readouterr().err
    assert f.read_text() == fault if fault else not f.exists()


def test_the_defaults_hold_however_the_missing_folder_is_written(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--factory", "./factory", "feedback", "status"]) == 0


@pytest.mark.parametrize("pinned", [True, False])
def test_the_printed_command_names_the_agent_of_the_run(git_repo, capsys, pinned):  # noqa: F811
    """`--runner subprocess` with a command in the factory file; and `--command` that the mock never used."""
    (git_repo / ".git/refs/heads/psf").write_text("0" * 40)
    if pinned:
        run(git_repo, capsys, "none")        # writes agent.py
        factory_text(git_repo, "runner: mock", f"runner: mock\nrunnerOptions:\n  command: [{sys.executable}, {git_repo / 'agent.py'}]")
        args = ["--runner", "subprocess"]
    else:
        args = ["--command", "false"]
    capsys.readouterr()
    assert main(["run", "x", "--no-ask", "--git", *args]) == 2
    said = capsys.readouterr().err.split("once git works: psf ")[1].strip()
    assert ("--runner subprocess" in said) is pinned and "--command" not in said
    (git_repo / ".git/refs/heads/psf").unlink()
    assert main(shlex.split(said)) == 0


def test_a_command_that_cannot_be_shown_is_not_shown_changed(git_repo, capsys):  # noqa: F811
    (git_repo / ".git/refs/heads/psf").write_text("0" * 40)
    (git_repo / "agent.py").write_text(AGENT % {"seen": str(git_repo / "seen"), "bad": "none", "times": 0, "how": "pass"})
    assert main(["run", "x", "--no-ask", "--git", "--runner", "subprocess", "--command", f"{sys.executable} agent.py caf\udce9"]) == 2
    assert "--command '<the same command>'" in capsys.readouterr().err


def test_a_draft_pr_without_an_answer_is_unknown_and_says_so(two, capsys, monkeypatch):  # noqa: F811
    from psf import github
    real = github._run

    def hang(args, cwd):
        if args[0] == "gh":
            raise subprocess.TimeoutExpired(args, 180, stderr=b"\xff")
        return real(args, cwd)
    monkeypatch.setattr(github, "_run", hang)
    _, _, text, _, _ = two(capsys)
    assert "no answer in 180 seconds" in text and "may exist" in text and "no draft PR" not in text


def test_a_gh_that_fails_without_a_word_or_cannot_start(two, tmp_path, capsys):  # noqa: F811
    (tmp_path / "ghbin" / "gh").write_text("#!/bin/sh\nexit 7\n")
    assert "gh pr create failed: exit code 7" in two(capsys)[2]


def test_a_gh_that_cannot_start(two, capsys, monkeypatch):  # noqa: F811
    from psf import github
    real = github._run

    def broken(args, cwd):
        if args[0] == "gh":
            raise PermissionError(13, "Permission denied", "gh")
        return real(args, cwd)
    monkeypatch.setattr(github, "_run", broken)         # never a broken file on PATH: the system would go on to the real gh
    assert "no draft PR: [Errno 13] Permission denied" in two(capsys)[2]


def test_a_missing_gh_says_where_the_work_is(two, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr("psf.github.available", lambda: False)
    text = two(capsys)[2]
    assert "`gh` not available" in text and "the work is on branch psf/W-" in text


def test_git_that_is_not_installed_or_does_not_trust_the_folder(git_repo, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    assert main(["run", "x", "--no-ask", "--git", "--runner", "mock"]) == 2
    assert "dubious ownership" in capsys.readouterr().err
    monkeypatch.setenv("PATH", "/nowhere")
    assert main(["run", "x", "--no-ask", "--git", "--runner", "mock"]) == 2
    assert "git cannot start" in capsys.readouterr().err


def test_the_audit_names_the_wrong_key(repo, capsys):  # noqa: F811
    factory_text(repo, "gates:", "gates:\n  verify_commands: pytest")
    main(["audit"])
    assert "did you mean 'verify_command'" in capsys.readouterr().out


def test_odd_bytes_in_the_model_of_a_built_in_adapter():
    from types import SimpleNamespace

    from psf.agents import agent_record
    from psf.canonical import digest
    factory = SimpleNamespace(runner="subprocess", runner_options={"command": [sys.executable, "-m", "psf.adapters.claude", "--model", "caf\udce9"]})
    assert digest(agent_record(factory))


def test_a_long_review_with_two_decisions_is_not_blamed_on_its_length_alone(capsys, tmp_path):
    got = answer(capsys, tmp_path, "review", '{"decision": "revise"}\n' + "x" * 25_000 + "\n" + APPROVE)
    assert got["ok"] is False and "no other decision before an approval" in got["summary"]
