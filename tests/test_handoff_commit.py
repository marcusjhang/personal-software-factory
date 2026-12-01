"""M1a: a psf-owned handoff commit. A failed commit blocks the item and keeps the
worktree; a stale branch is re-attached, never deleted; cleanup never drops work."""
import os
import stat
import subprocess
from pathlib import Path

from psf.agents import MockRunner
from psf.events import EventLog
from psf.foreman import Foreman
from psf.schema import load as load_factory
from psf.state import Workflow
from psf.workspace import Workspace


def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("hi")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo


def _failing_hook(repo: Path) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'pre-commit: tests failed' >&2\nexit 1\n")
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)


def _factory(tmp_path: Path):
    root = tmp_path / "factory"
    (root / "agents").mkdir(parents=True)
    roles = ("triage", "spec", "implement", "verify", "review")
    (root / "factory.yml").write_text(
        "schemaVersion: psf/v1\nname: t\nrunner: mock\n"
        "agents:\n" + "".join(f"  {r}: {{ prompt: agents/{r}.md }}\n" for r in roles)
        + "gates:\n  spec_approval: true\nlimits:\n  max_attempts: 2\n")
    for r in roles:
        (root / "agents" / f"{r}.md").write_text("p")
    return load_factory(root)


class WritingRunner(MockRunner):
    """Mock runner whose implement step writes a file into the workspace."""

    def run(self, task):
        if task.role == "implement" and task.workspace is not None:
            Path(task.workspace, "feature.txt").write_text("built\n")
        return super().run(task)


def _run(tmp_path, repo, **kw):
    log = EventLog(tmp_path / "ledger.db")
    wf = Workflow(log)
    f = Foreman(_factory(tmp_path), wf, runner=WritingRunner())
    return f.run("add a feature", repo=repo, use_git=True, finish=False, **kw), log


def test_commit_success_records_sha(tmp_path):
    repo = _repo(tmp_path)
    res, log = _run(tmp_path, repo, commit=True)
    assert res.work.state == "HANDOFF"
    ev = [e for e in log.for_work(res.work.id) if e.type == "HandoffCommitted"]
    assert ev and ev[0].payload["sha"]
    assert _git(repo, "log", "-1", "--format=%s", f"psf/{res.work.id}").startswith(f"psf {res.work.id}")
    assert "feature.txt" in _git(repo, "show", "--name-only", "--format=", f"psf/{res.work.id}")


def test_failed_commit_blocks_and_keeps_worktree(tmp_path):
    repo = _repo(tmp_path)
    _failing_hook(repo)
    res, log = _run(tmp_path, repo, commit=True)
    assert res.work.state == "BLOCKED" and res.work.blocked_from == "HANDOFF"
    wt = repo / ".psf" / "worktrees" / res.work.id
    assert (wt / "feature.txt").read_text() == "built\n"  # the work is still there
    reason = [e.payload["reason"] for e in log.for_work(res.work.id) if e.type == "StateChanged"][-1]
    assert reason.startswith("handoff:commit_failed") and "pre-commit: tests failed" in reason
    assert any(f.startswith("handoff commit failed") for f in res.findings)
    assert not [e for e in log.for_work(res.work.id) if e.type in ("HandoffCommitted", "HandoffProduced")]


def test_no_commit_flag_keeps_old_behaviour(tmp_path):
    repo = _repo(tmp_path)
    res, _ = _run(tmp_path, repo)
    assert res.work.state == "HANDOFF"
    assert _git(repo, "rev-parse", f"psf/{res.work.id}") == _git(repo, "rev-parse", "main")


def test_stale_branch_is_reattached_not_deleted(tmp_path):
    repo = _repo(tmp_path)
    ws = Workspace.create("W-stale", repo=repo, use_git=True)
    (ws.path / "x.txt").write_text("committed work")
    ok, sha = ws.commit("work")
    assert ok and sha
    _git(repo, "worktree", "remove", "--force", str(ws.path))  # e.g. a crashed run's dir is gone
    again = Workspace.create("W-stale", repo=repo, use_git=True)
    assert (again.path / "x.txt").read_text() == "committed work"
    assert _git(repo, "rev-parse", "psf/W-stale") == sha


def test_cleanup_keeps_unmerged_branch(tmp_path):
    repo = _repo(tmp_path)
    ws = Workspace.create("W-c", repo=repo, use_git=True)
    (ws.path / "y.txt").write_text("y")
    ok, sha = ws.commit("y")
    assert ok and sha
    assert ws.cleanup() is True  # clean worktree goes...
    assert _git(repo, "rev-parse", "psf/W-c") == sha  # ...but the unmerged branch stays


def test_commit_nothing_to_commit_is_not_failure(tmp_path):
    repo = _repo(tmp_path)
    ws = Workspace.create("W-e", repo=repo, use_git=True)
    assert ws.commit("nothing") == (True, "")
