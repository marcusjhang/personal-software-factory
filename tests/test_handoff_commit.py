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


def test_secret_files_are_refused_and_unstaged(tmp_path):
    repo = _repo(tmp_path)
    ws = Workspace.create("W-s", repo=repo, use_git=True)
    (ws.path / ".env").write_text("SECRET=1")
    (ws.path / ".env.example").write_text("SECRET=")
    (ws.path / "f.txt").write_text("f")
    ok, err = ws.commit("m")
    assert not ok and ".env" in err and ".env.example" not in err
    assert _git(ws.path, "diff", "--cached", "--name-only") == ""  # staging undone
    assert (ws.path / "f.txt").exists() and _git(ws.path, "rev-parse", "HEAD") == _git(repo, "rev-parse", "main")


def test_hung_hook_times_out_to_failure(tmp_path, monkeypatch):
    import psf.workspace as wsmod
    monkeypatch.setattr(wsmod, "COMMIT_TIMEOUT_SECONDS", 1)
    repo = _repo(tmp_path)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nsleep 5\n")
    hook.chmod(0o755)
    ws = Workspace.create("W-t", repo=repo, use_git=True)
    (ws.path / "f.txt").write_text("f")
    ok, err = ws.commit("m")
    assert not ok and "timed out" in err and (ws.path / "f.txt").exists()


def test_post_commit_hook_change_is_success_with_flag(tmp_path):
    repo = _repo(tmp_path)
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text("#!/bin/sh\necho changed >> a.txt\n")
    hook.chmod(0o755)
    res, log = _run(tmp_path, repo, commit=True)
    assert res.work.state == "HANDOFF"
    ev = [e for e in log.for_work(res.work.id) if e.type == "HandoffCommitted"][0]
    assert ev.payload["sha"] == _git(repo, "rev-parse", f"psf/{res.work.id}") and ev.payload["dirty_after"]


def test_cleanup_force_removes_unmerged_branch(tmp_path):
    repo = _repo(tmp_path)
    ws = Workspace.create("W-f", repo=repo, use_git=True)
    (ws.path / "y.txt").write_text("y")
    assert ws.commit("y")[0]
    assert ws.cleanup(force=True) is True
    assert _git(repo, "branch", "--list", "psf/W-f") == ""


def test_cli_commit_then_handoff_retry(tmp_path, monkeypatch, capsys):
    from psf.cli import main
    repo = _repo(tmp_path)
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json,sys,pathlib\nt=json.load(sys.stdin)\n"
        "if t['role']=='implement' and t.get('workspace'): pathlib.Path(t['workspace'],'feature.txt').write_text('x')\n"
        "o={'triage':{'decision':'accept'},'spec':{'title':t['goal']},'implement':{'artifact_digest':'sha256:x'},"
        "'verify':{'passed':True,'findings':[]},'review':{'decision':'approve'}}[t['role']]\n"
        "print(json.dumps({'ok':True,'summary':'','output':o}))\n")
    monkeypatch.chdir(repo)
    assert main(["init", "--feedback", "off", "--mode", "yolo"]) == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "psf init")
    _failing_hook(repo)
    rc = main(["run", "--no-ask", "--mode", "yolo", "--runner", "subprocess",
               "--command", f"python3 {agent}", "--commit", "add feature"])
    err = capsys.readouterr().err
    assert rc == 3 and "BLOCKED: handoff commit failed" in err and "pre-commit: tests failed" in err
    wid = next((repo / ".psf" / "worktrees").iterdir()).name
    assert main(["handoff", wid]) == 3  # hook still failing: stays blocked
    (repo / ".git" / "hooks" / "pre-commit").unlink()
    assert main(["handoff", wid]) == 0
    assert "DONE" in capsys.readouterr().out
    from psf.events import EventLog as _L
    led = repo / ".psf" / "factory.db"
    produced = [e for e in _L(led).for_work(wid) if e.type == "HandoffProduced"]
    assert produced and "feature.txt" in produced[-1].payload["diff"]
    assert "feature.txt" in _git(repo, "show", "--name-only", "--format=", f"psf/{wid}")


def test_secret_check_handles_non_ascii_paths_and_tracked_files(tmp_path):
    repo = _repo(tmp_path)
    (repo / ".npmrc").write_text("registry=x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "tracked npmrc")
    ws = Workspace.create("W-q", repo=repo, use_git=True)
    (ws.path / ".npmrc").write_text("registry=y\n")  # tracked on purpose: allowed
    assert ws.commit("npmrc")[0]
    (ws.path / "café").mkdir()
    (ws.path / "café" / ".env").write_text("SECRET=1")
    ok, err = ws.commit("m")
    assert not ok and ".env" in err


def test_handoff_missing_worktree_keeps_blocked(tmp_path, monkeypatch, capsys):
    from psf.cli import main
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    assert main(["init", "--feedback", "off", "--mode", "yolo"]) == 0
    _failing_hook(repo)
    _git(repo, "add", "-A")
    subprocess.run(["git", "commit", "-qm", "init psf", "--no-verify"], cwd=repo, check=True)
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json,sys,pathlib\nt=json.load(sys.stdin)\n"
        "if t['role']=='implement' and t.get('workspace'): pathlib.Path(t['workspace'],'f.txt').write_text('x')\n"
        "o={'triage':{'decision':'accept'},'spec':{'title':t['goal']},'implement':{'artifact_digest':'sha256:x'},"
        "'verify':{'passed':True,'findings':[]},'review':{'decision':'approve'}}[t['role']]\n"
        "print(json.dumps({'ok':True,'summary':'','output':o}))\n")
    assert main(["run", "--no-ask", "--mode", "yolo", "--runner", "subprocess",
                 "--command", f"python3 {agent}", "--commit", "g"]) == 3
    wid = next((repo / ".psf" / "worktrees").iterdir()).name
    _git(repo, "worktree", "remove", "--force", str(repo / ".psf" / "worktrees" / wid))
    assert main(["handoff", wid]) == 2
    capsys.readouterr()
    assert main(["status"]) == 0
    assert "BLOCKED" in [l for l in capsys.readouterr().out.splitlines() if wid in l][0]
