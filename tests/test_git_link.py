"""An agent changes what git in its worktree works on. psf must never commit or push the work to a branch of the user."""

import os
import shlex
import subprocess

import pytest

from psf.cli import main
from psf.workspace import Workspace, worktree_problem
from test_agent_failure import repo, run  # noqa: F401
from test_clear_reasons import busy, factory_text, git, state, stopped_before_its_worktree  # noqa: F401
from test_early_stops import git_repo  # noqa: F401
from test_github_remote import two  # noqa: F401
from test_small_leftovers import RUN, hook, last


def link(path, repo):  # noqa: F811
    (path / ".git").unlink()
    (path / ".git").symlink_to(repo / ".git")


def file(path, repo):  # noqa: F811
    (path / ".git").write_text(f"gitdir: {repo / '.git'}\n")


def other_worktree(path, repo):  # noqa: F811
    git("worktree", "add", "-q", "-b", "mine", str(repo.parent / f"mine-{path.name}"))
    (path / ".git").write_text((repo.parent / f"mine-{path.name}/.git").read_text())


def after_create(monkeypatch, repo, change):  # noqa: F811
    real = Workspace.create

    def changed(*args, **kwargs):
        ws = real(*args, **kwargs)
        (ws.path / "work.txt").write_text("work")
        change(ws.path, repo)
        return ws
    monkeypatch.setattr(Workspace, "create", changed)


@pytest.mark.parametrize("flag", ["--git", "--commit"])
@pytest.mark.parametrize("change", [link, file, other_worktree])
def test_a_dot_git_that_names_another_checkout(busy, capsys, monkeypatch, change, flag):  # noqa: F811
    with monkeypatch.context() as m:
        after_create(m, busy, change)
        assert main([*RUN, flag]) == 3
    got, work_id = capsys.readouterr(), last(busy)
    assert state(busy, work_id) == "BLOCKED" and "its .git was replaced" in got.err and "not finished" not in got.out
    assert "work.txt" not in git("log", "--all", "--name-only", "--format=")
    path, moved = busy / ".psf/worktrees" / work_id, busy.parent / f"link-{work_id}"
    path.rename(moved)
    subprocess.run(shlex.split(got.err.split("make the worktree again with `")[1].split("`")[0]), check=True)
    (path / "work.txt").write_text((moved / "work.txt").read_text())
    assert main(["handoff", work_id]) == 0 and git("show", f"psf/{work_id}:work.txt") == "work"


@pytest.mark.parametrize("how", [["switch", "-q", "yours"], ["switch", "-q", "-c", "agents-own"], ["switch", "-q", "--detach"],
                                 ["switch", "-q", "--ignore-other-worktrees", "main"]])
def test_an_agent_that_leaves_its_branch(busy, capsys, monkeypatch, how):  # noqa: F811
    git("branch", "yours")
    with monkeypatch.context() as m:
        after_create(m, busy, lambda path, _: subprocess.run(["git", *how], cwd=path, check=True))
        assert main([*RUN, "--commit"]) == 3
    err, work_id = capsys.readouterr().err, last(busy)
    assert state(busy, work_id) == "BLOCKED" and f"not on psf/{work_id}" in err
    assert "work.txt" not in git("log", "--all", "--name-only", "--format=")
    subprocess.run(shlex.split(err.split("bring it back with `")[1].split("`")[0]), check=True)
    assert main(["handoff", work_id]) == 0 and git("show", f"psf/{work_id}:work.txt") == "work"
    assert git("rev-parse", "yours") == git("rev-parse", "main")


def test_no_advice_that_drops_commits_of_the_branch(busy, capsys, monkeypatch):  # noqa: F811
    def leave(path, _):
        for args in (["add", "-A"], ["commit", "-qm", "of the agent"], ["switch", "-q", "--detach", "main"]):
            subprocess.run(["git", *args], cwd=path, check=True)
        (path / "more.txt").write_text("more")
    with monkeypatch.context() as m:
        after_create(m, busy, leave)
        assert main([*RUN, "--commit"]) == 3
    err = capsys.readouterr().err
    assert "not on psf/" in err and "bring it back with" not in err and "has commits" in err


@pytest.mark.parametrize("flag", ["--git", "--commit"])
def test_an_agent_that_deletes_its_whole_worktree(git_repo, capsys, flag):  # noqa: F811
    how = f"import glob, shutil; [shutil.rmtree(p) for p in glob.glob({str(git_repo / '.psf/worktrees/*')!r})]"
    code, item, text, _ = run(git_repo, capsys, "review", how=how, args=[flag])
    assert code == 3 and item["state"] == "BLOCKED" and "is gone" in text and "Traceback" not in text


def test_kinds_of_real_worktrees_are_fine(busy, capsys, monkeypatch):  # noqa: F811
    work_id, path = stopped_before_its_worktree(busy, capsys)
    git("worktree", "add", "-q", "-b", f"psf/{work_id}", str(path))
    assert worktree_problem(path, busy) == ""
    pointer = busy / ".git/worktrees" / work_id / "gitdir"
    pointer.write_text(os.path.relpath(path / ".git", pointer.parent) + "\n")      # as git writes it with worktree.useRelativePaths
    assert worktree_problem(path, busy) == ""
    seen = busy.parent / f"seen-{work_id}"
    seen.symlink_to(busy)
    assert worktree_problem(seen / ".psf/worktrees" / work_id, seen) == ""


def test_ctrl_c_with_another_factory_and_ledger(busy, capsys, monkeypatch):  # noqa: F811
    (busy / "factory").rename(busy / "my factory")

    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    paths = ["--factory", "my factory", "--ledger", ".psf/other.db"]
    with monkeypatch.context() as m:
        m.setattr(Workspace, "commit", stop)
        assert main([*paths, *RUN, "--commit"]) == 130
    how = shlex.split(capsys.readouterr().err.split("to go on: psf ")[1])
    assert how[:4] == paths and how[4] == "handoff" and main(how) == 0
    (busy / "my factory").rename(busy / "factory")


def test_cancel_of_an_item_in_handoff(busy, capsys, monkeypatch):  # noqa: F811
    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(Workspace, "commit", stop)
        main([*RUN, "--commit"])
    capsys.readouterr()
    assert main(["cancel", last(busy)]) == 5 and "cannot be cancelled" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["off", "false", "''", "[]"])
def test_opt_out_repairs_a_bare_off(repo, capsys, value):  # noqa: F811
    f = repo / "factory/factory.yml"
    f.write_text(f.read_text().split("\nfeedback:")[0] + f"\nfeedback: {value}\n")
    assert main(["feedback", "opt-in"]) == 5
    assert main(["feedback", "opt-out"]) == 0 and "mode: 'off'" in f.read_text()


@pytest.mark.parametrize("to", ["-c agents-own", "--ignore-other-worktrees main"])
def test_no_push_of_another_branch(two, git_repo, capsys, monkeypatch, to):  # noqa: F811
    after_create(monkeypatch, git_repo, lambda path, _: None)       # with work, so that there is a commit
    hook(git_repo, "post-commit", f"unset GIT_DIR GIT_INDEX_FILE; git switch -q {to}")
    code, item, text, pushed, calls = two(capsys)
    assert item["state"] == "DONE" and not any(pushed.values()) and not calls
    assert "no draft PR" in text and f"not on psf/{item['id']}" in text and "by hand" in text and "psf handoff" not in text


@pytest.mark.parametrize("flag", ["--git", "--commit"])
@pytest.mark.parametrize("merge", ["always", "inherit"])
def test_the_push_goes_to_the_branch_of_the_item_whatever_push_default_says(two, git_repo, tmp_path, capsys, monkeypatch, flag, merge):  # noqa: F811
    git("push", "-q", "-u", "origin", "main")
    before = git("-C", str(tmp_path / "origin"), "rev-parse", "main")
    git("config", "push.default", "upstream")
    git("config", "branch.autoSetupMerge", merge)
    after_create(monkeypatch, git_repo, lambda path, _: None)
    assert main([*RUN, flag, "--github"]) == 0
    remote = tmp_path / "origin"
    assert git("-C", str(remote), "rev-parse", "main") == before
    assert git("-C", str(remote), "show", f"psf/{last(git_repo)}:work.txt") == "work"


def test_a_pre_commit_hook_that_switches_the_branch(busy, capsys, monkeypatch):  # noqa: F811
    hook(busy, "pre-commit", "unset GIT_DIR GIT_INDEX_FILE; git switch -q -c elsewhere")
    after_create(monkeypatch, busy, lambda path, _: None)
    assert main([*RUN, "--commit"]) == 3
    err, work_id = capsys.readouterr().err, last(busy)
    assert "so the commit is on that one" in err and "elsewhere" in err
    (busy / ".git/hooks/pre-commit").unlink()
    subprocess.run(shlex.split(err.split("bring it back with `")[1].split("`")[0]), check=True)
    assert main(["handoff", work_id]) == 0 and git("show", f"psf/{work_id}:work.txt") == "work"


def test_no_advice_that_deletes_files_after_an_orphan_branch(busy, capsys, monkeypatch):  # noqa: F811
    after_create(monkeypatch, busy, lambda path, _: subprocess.run(["git", "switch", "-q", "--orphan", "new"], cwd=path, check=True))
    assert main([*RUN, "--commit"]) == 3
    err = capsys.readouterr().err
    assert "nothing is checked out there now" in err and "bring it back with" not in err
