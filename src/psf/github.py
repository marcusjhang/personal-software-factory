"""GitHub adapter (host assumption: everyone uses GitHub).

Two responsibilities:

- **intake**: read open issues that carry the factory label.
- **handoff**: turn a finished worktree into a **draft pull request**.

Uses the user's authenticated ``gh`` session (a GitHub App is the production
path). All writes are effects: the caller records an intent first and settles a
receipt, so a lost response becomes ``UNKNOWN`` rather than a blind retry.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path


def available() -> bool:
    return shutil.which("gh") is not None


def _run(args: list[str], cwd: str | Path) -> tuple[int, str, str]:
    p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, errors="replace", timeout=180)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def list_issues(repo: str | None = None, label: str = "factory") -> list[dict]:
    """Intake: open issues carrying the factory label."""
    cmd = ["gh", "issue", "list", "--state", "open", "--label", label,
           "--json", "number,title,body,url"]
    if repo:
        cmd += ["--repo", repo]
    rc, out, _ = _run(cmd, cwd=".")
    if rc != 0 or not out:
        return []
    import json
    try:
        return json.loads(out)
    except ValueError:
        return []


def find_pr_for_branch(branch: str, repo: str | None = None) -> str | None:
    """Observation used to reconcile an UNKNOWN PR-create effect."""
    cmd = ["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "url,state"]
    if repo:
        cmd += ["--repo", repo]
    rc, out, _ = _run(cmd, cwd=".")
    if rc != 0 or not out:
        return None
    import json
    try:
        prs = json.loads(out)
    except ValueError:
        return None
    return prs[0]["url"] if prs else None


def repo_from_url(url: str) -> str:
    """`owner/name` from the URL of a git remote, or "" when it does not show one. The PR gate has the same function,
    because it runs in repos without psf."""
    m = re.fullmatch(r"(?:(?!file:)[\w+.-]+://[^/]+/|(?:[^/:@]+@)?[^/:@]+:)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url.strip())
    return m[1] if m else ""


def pr_target(root: str | Path) -> tuple[str, str | None]:
    """The git remote that gets the pull requests (`remote` in sdlc.yml), and its repo when that is not `origin`."""
    from .adapter import ADAPTER_REL, DEFAULT_REMOTE, load_adapter

    remote = load_adapter(Path(root)).remote if (Path(root) / ADAPTER_REL).exists() else DEFAULT_REMOTE
    if remote == DEFAULT_REMOTE:
        return remote, None
    rc, url, _ = _run(["git", "remote", "get-url", remote], cwd=root)
    repo = repo_from_url(url) if rc == 0 else ""
    if not repo:         # without the URL: it may hold a password
        raise ValueError(f"`remote: {remote}` in sdlc.yml is not a git remote whose URL shows an owner and a name")
    return remote, repo


def publish_draft_pr(workspace: str | Path, *, title: str, body: str,
                     base: str = "main", repo: str | None = None,
                     remote: str = "origin") -> tuple[str | None, str | None]:
    """Commit the worktree, push the branch, open a draft PR.

    Returns ``(pr_url, error)``. This is the only function in PSF that performs
    an external write, and it is only called when the operator opts in.
    """
    from .workspace import branch_problem, staged_secrets, worktree_problem

    ws = str(workspace)
    top, head = Path(ws).parents[2], f"psf/{Path(ws).name}"        # <repo>/.psf/worktrees/<id>
    problem = worktree_problem(Path(ws), top, head) or branch_problem(Path(ws), top, head)
    if problem:     # the item is finished, so the last step is another one here
        return None, problem.replace(f"run `psf handoff {Path(ws).name}`", "commit, push and open the PR by hand")
    rc, _, err = _run(["git", "add", "-A"], cwd=ws)
    if rc != 0:
        return None, f"git add failed: {err}"
    # allow an empty-tree guard: only commit if there is something to commit
    secrets = staged_secrets(ws)
    if secrets:
        _run(["git", "reset", "-q"], cwd=ws)
        return None, "refusing to commit likely secrets (add them to .gitignore): " + ", ".join(secrets[:10])
    rc, _, _ = _run(["git", "diff", "--cached", "--quiet"], cwd=ws)
    if rc != 0:
        rc, _, err = _run(["git", "commit", "-m", title], cwd=ws)
        if rc != 0:
            return None, f"git commit failed: {err}"

    rc, _, err = _run(["git", "push", "-u", remote, head], cwd=ws)
    if rc != 0:
        return None, f"git push failed: {err or f'exit code {rc}'}"

    cmd = ["gh", "pr", "create", "--draft", "--title", title, "--body", body,
           "--base", base, "--head", head]
    if repo:
        cmd += ["--repo", repo]
    rc, out, err = _run(cmd, cwd=ws)
    if rc != 0:
        return None, f"gh pr create failed: {err or out or f'exit code {rc}'}"
    return out.splitlines()[-1] if out else None, None
