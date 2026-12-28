"""Eight small faults: stops with Ctrl-C, failing hooks, a deleted .git, and factory files of another shape."""

import os
import signal
import subprocess
import sys
import time

import pytest

from psf.cli import main
from psf.events import EventLog
from psf.workspace import Workspace
from test_agent_failure import repo  # noqa: F401
from test_clear_reasons import busy, factory_text, git, state, stopped_before_its_worktree  # noqa: F401
from test_early_stops import git_repo  # noqa: F401

RUN = ["run", "x", "--no-ask", "--runner", "mock"]


def hook(repo, name, text):  # noqa: F811
    f = repo / ".git/hooks" / name
    f.write_text(f"#!/bin/sh\n{text}\n")
    f.chmod(0o755)
    return f


def last(repo):  # noqa: F811
    return EventLog(repo / ".psf/factory.db").last().work_id


@pytest.mark.parametrize("flag", [[], ["--commit"]])
def test_ctrl_c_says_how_to_go_on(busy, capsys, monkeypatch, flag):  # noqa: F811
    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr("psf.foreman.Foreman._deliver", stop)
        assert main([*RUN, *flag]) == 130
        err = capsys.readouterr().err
        assert " ".join(["to go on: psf resume", last(busy), *flag]) in err
        assert main(["resume", last(busy)]) == 130 and "Run the same command" in capsys.readouterr().err
    assert main(err.split("to go on: psf ")[1].split()) == 0


def test_ctrl_c_while_git_makes_the_branch_leaves_no_lock(busy, capsys):  # noqa: F811
    slow = hook(busy, "reference-transaction", 'if [ "$1" = prepared ]; then touch "$(git rev-parse --git-common-dir)/here"; sleep 5; fi')
    work = subprocess.Popen([sys.executable, "-m", "psf.cli", *RUN, "--commit"], stderr=subprocess.PIPE, text=True, start_new_session=True,
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler))
    for _ in range(200):
        if list(busy.glob(".git/refs/heads/psf/*.lock")):
            break
        time.sleep(0.05)
    else:
        pytest.fail("git never made the lock")
    os.killpg(work.pid, signal.SIGINT)
    err = work.communicate()[1]
    assert work.returncode == 130 and "Traceback" not in err
    slow.unlink()
    assert not list(busy.glob(".git/refs/heads/psf/*.lock"))
    assert main(["resume", last(busy)]) == 0


def test_a_lock_of_another_git_stays_and_is_named(busy, capsys):  # noqa: F811
    work_id, _ = stopped_before_its_worktree(busy, capsys)
    lock = busy / f".git/refs/heads/psf/{work_id}.lock"
    lock.parent.mkdir(exist_ok=True)
    lock.touch()
    assert main(["resume", work_id]) == 2
    assert f"psf/{work_id}.lock" in capsys.readouterr().err and lock.exists()


def test_a_clean_up_with_read_only_folders_leaves_nothing(busy, capsys, monkeypatch):  # noqa: F811
    slow = hook(busy, "post-checkout", 'mkdir -p "$PWD/ro/in"; touch "$PWD/ro/in/f"; chmod 500 "$PWD/ro/in" "$PWD/ro" "$PWD"; sleep 5')
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 1)
    old = busy / ".psf/worktrees"
    assert main([*RUN, "--commit"]) == 2
    assert not list(old.iterdir())
    half = old / f".{last(busy)}.removed-old"       # of a clean-up that was stopped
    (half / "ro").mkdir(parents=True)
    (half / "ro/f").touch()
    (half / "ro").chmod(0o500)
    slow.unlink()
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 60)
    assert main(["resume", last(busy)]) == 0
    assert [p.name for p in old.iterdir()] == [last(busy)]


def test_a_half_worktree_that_cannot_be_moved_is_not_used(busy, capsys, monkeypatch):  # noqa: F811
    slow = hook(busy, "post-checkout", "sleep 5")
    monkeypatch.setattr("psf.workspace.WORKTREE_TIMEOUT_SECONDS", 1)

    def refuse(*args, **kwargs):
        raise PermissionError
    real = subprocess.run
    with monkeypatch.context() as m:
        m.setattr("pathlib.Path.rename", refuse)
        m.setattr(subprocess, "run", lambda cmd, *a, **k: real(["true"]) if cmd[:3] == ["git", "worktree", "remove"] else real(cmd, *a, **k))
        assert main([*RUN, "--commit"]) == 2
    slow.unlink()
    assert "is not a git worktree of its own" in capsys.readouterr().err
    assert main(["resume", last(busy)]) == 2


def test_a_failed_checkout_hook_is_named(busy, capsys):  # noqa: F811
    hook(busy, "post-checkout", "echo no network >&2; exit 3")
    assert main([*RUN, "--commit"]) == 2
    err = capsys.readouterr().err
    assert "no network" in err and "post-checkout hook" in err and "will not run again" in err
    assert main(["resume", last(busy)]) == 0


def test_an_agent_that_deletes_dot_git_does_not_hand_over_your_changes(busy, capsys, monkeypatch):  # noqa: F811
    real = Workspace.create

    def without(*args, **kwargs):
        ws = real(*args, **kwargs)
        (ws.path / ".git").unlink()
        (ws.path / "work.txt").write_text("work")
        return ws
    monkeypatch.setattr(Workspace, "create", without)
    assert main([*RUN, "--git"]) == 3
    got = capsys.readouterr()
    out = got.out + got.err
    assert state(busy, last(busy)) == "BLOCKED" and "not finished" not in out and "notes.txt" not in out
    assert "has no .git" in out and "psf handoff" in out
    path = busy / ".psf/worktrees" / last(busy)
    assert (path / "work.txt").exists() and Workspace(path, is_temp=False, repo=busy).dirty()


def test_feedback_in_a_subfolder_changes_the_file_of_the_repo(git_repo, capsys, monkeypatch):  # noqa: F811
    (git_repo / "sub").mkdir()
    monkeypatch.chdir(git_repo / "sub")
    for command in ("opt-out", "opt-in"):
        assert main(["feedback", command]) == 0
        assert ("mode: 'off'" in (git_repo / "factory/factory.yml").read_text()) == (command == "opt-out")
    assert not list((git_repo / "sub").iterdir())
    f = git_repo / "factory/factory.yml"
    f.write_text(broken := f.read_text().replace("verify_quorum", "verify_quorums", 1))
    assert "verify_quorums" in broken
    assert main(["feedback", "opt-in"]) == 5 and f.read_text() == broken


SHAPES = [("feedback", ["feedback", "opt-out"]), ("feedback", ["feedback", "opt-in"]), ("runnerOptions", ["harness", "claude"])]


@pytest.mark.parametrize("section, command", SHAPES)
@pytest.mark.parametrize("value, code", [("\n  - x", 5), (" off", 5), ("", 0)])
def test_a_section_of_another_shape(repo, capsys, section, command, value, code):  # noqa: F811
    f = repo / "factory/factory.yml"
    lines, skip = [], False
    for line in f.read_text().splitlines():
        skip = line.startswith(section) or (skip and line.startswith((" ", "-")))
        lines += [] if skip else [line]
    text = "\n".join([*lines, f"{section}:{value}", ""])
    f.write_text(text)
    assert main(command) == code
    if code:
        assert section in capsys.readouterr().err and f.read_text() == text


@pytest.mark.parametrize("command", [["feedback", "opt-out"], ["mode", "yolo"], ["harness", "claude"]])
def test_a_file_that_is_a_list(repo, capsys, command):  # noqa: F811
    f = repo / "factory/factory.yml"
    f.write_text("- a\n")
    assert main(command) == 5 and "not list" in capsys.readouterr().err and f.read_text() == "- a\n"


def test_cancel_of_a_blocked_item_says_unblock_first(repo, capsys):  # noqa: F811
    from psf.state import Workflow

    main(RUN[:3] + ["--no-approve", "--runner", "mock"])
    wf = Workflow(EventLog(repo / ".psf/factory.db"))
    work = wf.create("y", None)
    work = wf.transition(work, "TRIAGE", actor="foreman")
    wf.transition(work, "BLOCKED", actor="foreman", reason="r")
    capsys.readouterr()
    assert main(["cancel", work.id]) == 5 and f"psf unblock {work.id}" in capsys.readouterr().err
    assert main(["unblock", work.id]) == 0 and main(["cancel", work.id]) == 0
