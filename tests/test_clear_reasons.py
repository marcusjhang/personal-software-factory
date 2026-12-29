"""Six small stops that gave no reason, or the wrong one."""

import os
import shlex
import signal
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
        with monkeypatch.context() as m:
            m.setattr(subprocess.Popen, "communicate", interrupted)
            assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 130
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


def stopped_before_its_worktree(repo, capsys):  # noqa: F811
    """An item in READY: git refused its worktree."""
    (repo / ".git/refs/heads/psf").write_text("0" * 40)
    assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 2
    (repo / ".git/refs/heads/psf").unlink()
    capsys.readouterr()
    work_id = EventLog(repo / ".psf/factory.db").last().work_id
    return work_id, repo / ".psf/worktrees" / work_id


def to_handoff(repo, work_id):  # noqa: F811
    for state in ("BUILD", "VERIFY", "REVIEW", "HANDOFF"):
        EventLog(repo / ".psf/factory.db").append("StateChanged", {"from": "", "to": state, "reason": ""}, work_id=work_id)


def state(repo, work_id):  # noqa: F811
    return Workflow(EventLog(repo / ".psf/factory.db")).fold(work_id).state


@pytest.mark.parametrize("command", ["resume", "handoff"])
def test_a_folder_that_is_not_the_worktree_is_never_committed(busy, capsys, command):
    """What a killed git can leave: files without .git, so that git there means the repo of the user. The advice works."""
    work_id, half = stopped_before_its_worktree(busy, capsys)
    half.mkdir(parents=True)
    (half / "README.txt").write_text("v2")
    if command == "handoff":
        git("branch", f"psf/{work_id}")
        to_handoff(busy, work_id)
    before = state(busy, work_id)
    assert main([command, work_id]) == 2
    err = capsys.readouterr().err
    assert "is not a git worktree of its own" in err and str(half) in err and state(busy, work_id) == before
    assert (half / "README.txt").read_text() == "v2"
    half.rename(busy.parent / f"moved-{command}")
    if command == "handoff":
        subprocess.run(shlex.split(err.split("make the worktree again with `")[1].split("`")[0]), check=True)
        (half / "README.txt").write_text((busy.parent / f"moved-{command}/README.txt").read_text())
    assert main([command, work_id]) == 0
    if command == "handoff":
        assert git("show", f"psf/{work_id}:README.txt") == "v2"


@pytest.mark.parametrize("command", ["resume", "handoff"])
def test_a_worktree_that_git_did_not_finish_is_not_used(busy, capsys, command):
    """git marks it until every file is there. If that git still runs, it removes the folder when it is stopped."""
    work_id, half = stopped_before_its_worktree(busy, capsys)
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(half))
    lock = busy / ".git/worktrees" / work_id / "locked"
    lock.write_text("initializing")
    (half / "README.txt").unlink()      # not written yet
    if command == "handoff":
        to_handoff(busy, work_id)
    before = state(busy, work_id)
    assert main([command, work_id]) == 2
    err = capsys.readouterr().err
    assert "git is still making the worktree" in err and state(busy, work_id) == before
    assert git("log", "--format=%s", "-1", f"psf/{work_id}").strip() == "readme"
    (half / "work.txt").write_text("finished work")
    moved = busy.parent / f"unfinished-{command}"
    half.rename(moved)
    if command == "handoff":
        subprocess.run(shlex.split(err.split("make the worktree again with `")[1].split("`")[0]), check=True)
        (half / "work.txt").write_text((moved / "work.txt").read_text())
    assert main([command, work_id]) == 0
    files = git("ls-tree", "--name-only", f"psf/{work_id}")
    assert "README.txt" in files and ("work.txt" in files) == (command == "handoff")


@pytest.mark.parametrize("dotgit", [True, False])
def test_the_advice_works_when_the_mark_of_git_is_still_there(busy, capsys, dotgit):
    """A stopped clean-up can leave a folder without .git, or no folder, and git's mark."""
    work_id, half = stopped_before_its_worktree(busy, capsys)
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(half))
    (busy / ".git/worktrees" / work_id / "locked").write_text("initializing")
    if not dotgit:
        (half / ".git").unlink()
    assert main(["resume", work_id]) == 2 and "move it away, and run this again" in capsys.readouterr().err
    half.rename(busy.parent / f"marked-{dotgit}")
    assert main(["resume", work_id]) == 0
    assert "README.txt" in git("ls-tree", "--name-only", f"psf/{work_id}")


@pytest.mark.parametrize("at", ["rename", "git", "rmtree"])
def test_a_second_ctrl_c_in_the_clean_up_deletes_nothing_on_the_branch(busy, capsys, monkeypatch, at):
    """Stopped at any step, the resume makes a whole worktree or says why not; it never commits missing files as deleted."""
    hook = busy / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nsleep 5\n")       # git has taken its mark away by now
    hook.chmod(0o755)
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 1)
    real_run = subprocess.run

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    def delete_half(path, **kwargs):
        if path.exists():
            (path / "README.txt").unlink()
            stop()

    def run_or_stop(cmd, *args, **kwargs):
        return stop() if cmd[:3] == ["git", "worktree", "remove"] else real_run(cmd, *args, **kwargs)
    with monkeypatch.context() as m:
        if at == "rename":
            m.setattr("pathlib.Path.rename", stop)
        elif at == "git":
            m.setattr(subprocess, "run", run_or_stop)
        else:
            m.setattr("psf.workspace.shutil.rmtree", delete_half)
        assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 130
    hook.unlink()
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 60)
    work_id = EventLog(busy / ".psf/factory.db").last().work_id
    assert main(["resume", work_id]) == 0
    assert "README.txt" in git("ls-tree", "--name-only", f"psf/{work_id}")
    assert not list((busy / ".psf/worktrees").glob(".*"))


def test_a_lock_of_a_person_on_a_missing_worktree_stays(busy, capsys):
    work_id, path = stopped_before_its_worktree(busy, capsys)
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(path))
    git("worktree", "lock", "--reason", "on a stick", str(path))
    path.rename(busy.parent / "stick")
    assert main(["resume", work_id]) == 2 and "locked" in capsys.readouterr().err
    assert "locked on a stick" in git("worktree", "list", "--porcelain")


def test_a_lock_that_a_person_put_on_the_worktree_is_no_obstacle(busy, capsys):
    work_id, path = stopped_before_its_worktree(busy, capsys)
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(path))
    git("worktree", "lock", "--reason", "on a stick", str(path))
    assert main(["resume", work_id]) == 0


@pytest.mark.parametrize("how", ["killed", "closed"])
def test_a_resume_after_a_stop_in_a_slow_checkout(busy, capsys, how):
    """psf is killed: git goes on, so an early resume waits for the person, and a later one works. The terminal closes: psf stops
    its git and clears up, so a resume works at once."""
    (busy / ".gitattributes").write_text("slow*.txt filter=slow\n")
    git("config", "filter.slow.smudge", "sleep 0.3; cat")
    for n in range(8):
        (busy / f"slow{n}.txt").write_text(str(n))
    git("add", ".gitattributes", *[f"slow{n}.txt" for n in range(8)])
    git("commit", "-qm", "slow")
    work = subprocess.Popen([sys.executable, "-m", "psf.cli", "run", "x", "--no-ask", "--commit", "--runner", "mock"], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    marks = busy / ".git/worktrees"
    for _ in range(200):
        if list(marks.glob("*/locked")) and list((busy / ".psf/worktrees").glob("*/.git")):
            break
        time.sleep(0.05)
    work.kill() if how == "killed" else os.killpg(work.pid, signal.SIGHUP)
    work.wait()
    work_id = EventLog(busy / ".psf/factory.db").last().work_id
    if how == "killed":
        assert main(["resume", work_id]) == 2 and "git is still making the worktree" in capsys.readouterr().err
        for _ in range(200):
            if not list(marks.glob("*/locked")):
                break
            time.sleep(0.05)
    assert main(["resume", work_id]) == 0
    assert git("ls-tree", "--name-only", f"psf/{work_id}").count("slow") == 8
    git("reset", "-q", "--soft", "HEAD~1")
    git("rm", "-q", "-f", "--cached", ".gitattributes", *[f"slow{n}.txt" for n in range(8)])
    for name in [".gitattributes", *[f"slow{n}.txt" for n in range(8)]]:
        (busy / name).unlink()


def test_a_git_that_is_killed_from_outside_leaves_nothing(busy, capsys):
    hook = busy / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nkill -9 $PPID\n")
    hook.chmod(0o755)
    assert main(["run", "x", "--no-ask", "--commit", "--runner", "mock"]) == 2
    work_id = EventLog(busy / ".psf/factory.db").last().work_id
    assert not (busy / ".psf/worktrees" / work_id).exists() and work_id not in git("worktree", "list")


@pytest.mark.parametrize("command", ["run", "resume", "handoff"])
def test_git_variables_of_a_hook_or_an_alias_do_not_redirect_the_commit(busy, capsys, monkeypatch, command):
    if command != "run":
        work_id, path = stopped_before_its_worktree(busy, capsys)
    if command == "handoff":
        git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(path))
        (path / "new.txt").write_text("x")
        to_handoff(busy, work_id)
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(busy / ".git"))
        m.setenv("GIT_WORK_TREE", str(busy))
        m.setenv("GIT_INDEX_FILE", str(busy / ".git/index"))
        args = ["run", "x", "--no-ask", "--commit", "--runner", "mock"] if command == "run" else [command, work_id]
        assert main(args) == 0
    work_id = EventLog(busy / ".psf/factory.db").last().work_id
    assert git("rev-list", "--count", f"main..psf/{work_id}").strip() == "1"


def test_the_feedback_opt_out_holds_in_a_subfolder(git_repo, capsys, monkeypatch):  # noqa: F811
    assert main(["feedback", "opt-out"]) == 0
    (git_repo / "a/b").mkdir(parents=True)
    monkeypatch.chdir(git_repo / "a/b")
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: pytest.fail("it called gh") if cmd[0] == "gh" else real(cmd, *a, **k))
    capsys.readouterr()
    assert main(["feedback", "export", "--github", "o/r"]) == 0 and "feedback is OFF" in capsys.readouterr().out


def test_the_opt_out_of_a_repo_around_this_one_does_not_count(git_repo, capsys, monkeypatch):  # noqa: F811
    assert main(["feedback", "opt-out"]) == 0
    (git_repo / "inner/.git").mkdir(parents=True)
    monkeypatch.chdir(git_repo / "inner")
    capsys.readouterr()
    assert main(["feedback", "status"]) == 0 and "mode=hint" in capsys.readouterr().out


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
    assert "`gh` not available" in text and "its branch is psf/W-" in text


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
