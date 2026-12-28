"""Isolated workspaces for agent work.

By default work happens in a throwaway temp directory so the factory can run
without touching the caller's repository. With a git repository and
``use_git=True`` a dedicated ``git worktree`` is created so branches never
collide. Handoff turns the workspace state into a reviewable diff.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from .canonical import clean_text

COMMIT_TIMEOUT_SECONDS = 900

_SECRET_NAMES = {".env", "credentials.json", "id_rsa", "id_ed25519", ".netrc"}
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _looks_secret(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name in _SECRET_NAMES or name.endswith(_SECRET_SUFFIXES):
        return True
    return name.startswith(".env.") and not name.endswith((".example", ".sample", ".template"))


def staged_secrets(path: str | Path) -> list[str]:
    """Newly added staged files that look like secrets. Only additions count, so a
    file the project already tracks on purpose never blocks a commit. NUL-separated
    output keeps non-ASCII paths unquoted."""
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=A", "-z"],
                         cwd=str(path), capture_output=True, text=True, errors="replace").stdout
    return [n for n in out.split("\0") if n and _looks_secret(n)]


_SKIP_COPY = (".git", ".psf", "node_modules", ".venv", "venv", "__pycache__",
              "dist", "build", ".mypy_cache", ".pytest_cache", ".tox", ".rag")


class Workspace:
    def __init__(self, path: Path, *, is_temp: bool, branch: str | None = None, repo: Path | None = None):
        self.path = path
        self.is_temp = is_temp
        self.branch = branch
        self.repo = repo

    @classmethod
    def create(cls, name: str, *, repo: str | Path | None = None, use_git: bool = False,
               base: str = "HEAD", seed_from: str | Path | None = None) -> "Workspace":
        if use_git and repo is not None:
            repo_path = Path(repo).resolve()
            branch = f"psf/{name}"
            wt_root = repo_path / ".psf" / "worktrees"
            wt_root.mkdir(parents=True, exist_ok=True)
            path = wt_root / name
            if path.exists():
                return cls(path, is_temp=False, branch=branch, repo=repo_path)  # reuse
            # A branch left by an aborted run of this item may hold committed work.
            # Never delete it: re-attach a worktree to it so the work carries on.
            subprocess.run(["git", "worktree", "prune"], cwd=str(repo_path),
                           check=False, capture_output=True, text=True, errors="replace")
            listing = subprocess.run(["git", "branch", "--list", branch, "--format", "%(refname)"],
                                     cwd=str(repo_path), capture_output=True, text=True, errors="replace")
            if listing.stdout.strip():
                add = ["git", "worktree", "add", str(path), branch]
            else:
                add = ["git", "worktree", "add", "-b", branch, str(path), base]
            try:
                subprocess.run(add, cwd=str(repo_path), check=True, capture_output=True, text=True, errors="replace", timeout=120)
            except subprocess.SubprocessError:
                # `path` did not exist before: what is there now is half a checkout, and a resume would take it for the work.
                subprocess.run(["git", "worktree", "remove", "-f", "-f", str(path)], cwd=str(repo_path), capture_output=True)
                shutil.rmtree(path, ignore_errors=True)
                raise
            return cls(path, is_temp=False, branch=branch, repo=repo_path)
        path = Path(tempfile.mkdtemp(prefix=f"psf-{name}-"))
        # A deterministic gate (e.g. `pytest`) needs the project present. With a
        # temp workspace (no --git), seed a copy of the repo so project-file
        # commands have something to run against — this is the no-git quickstart.
        if seed_from is not None:
            src = Path(seed_from).resolve()
            if src.is_dir():
                shutil.copytree(src, path, dirs_exist_ok=True, symlinks=True,
                                ignore=shutil.ignore_patterns(*_SKIP_COPY))
        return cls(path, is_temp=True)

    def diff(self) -> str:
        """Return a unified diff of the workspace (git) or a listing (temp)."""
        if self.repo is not None and not self.is_temp:
            r = subprocess.run(["git", "diff", "--no-color", "HEAD"], cwd=str(self.path),
                               capture_output=True, text=True, errors="replace")
            if r.stdout.strip():
                return r.stdout
            r = subprocess.run(["git", "status", "--porcelain"], cwd=str(self.path),
                               capture_output=True, text=True, errors="replace")
            return r.stdout
        files = sorted(p.name for p in self.path.rglob("*") if p.is_file())
        return clean_text("\n".join(f"?? {f}" for f in files))

    def dirty(self) -> bool:
        """True when a git worktree has uncommitted (staged, unstaged or untracked) changes."""
        if self.is_temp or self.repo is None or not self.path.exists():
            return False
        r = subprocess.run(["git", "status", "--porcelain"], cwd=str(self.path),
                           capture_output=True, text=True, errors="replace")
        return r.returncode != 0 or bool(r.stdout.strip())

    def commit(self, message: str) -> tuple[bool, str]:
        """Commit everything in a git worktree, running the project's hooks.

        Returns ``(True, sha)`` on a commit, ``(True, "")`` when there was nothing
        to commit, and ``(False, error)`` when staging, the secret check or the
        commit failed. On failure no commit is made and the files stay in place
        (staging is undone), so no work is lost.
        """
        if self.is_temp or self.repo is None:
            return False, "not a git worktree"
        add = subprocess.run(["git", "add", "-A"], cwd=str(self.path), capture_output=True, text=True, errors="replace")
        if add.returncode != 0:
            return False, f"git add failed: {(add.stderr or add.stdout).strip()[-500:]}"
        staged = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(self.path),
                                capture_output=True, text=True, errors="replace")
        if staged.returncode == 0:
            return True, ""
        if staged.returncode != 1:
            return False, f"git diff --cached failed: {staged.stderr.strip()[-500:]}"
        secrets = staged_secrets(self.path)
        if secrets:
            self._unstage()
            return False, "refusing to commit likely secrets (add them to .gitignore): " + ", ".join(secrets[:10])
        try:
            c = subprocess.run(["git", "commit", "-m", message], cwd=str(self.path),
                               capture_output=True, text=True, errors="replace", timeout=COMMIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self._unstage()
            return False, f"git commit timed out after {COMMIT_TIMEOUT_SECONDS}s (a hook hung?)"
        if c.returncode != 0:
            self._unstage()
            return False, f"git commit failed: {(c.stderr or c.stdout).strip()[-500:]}"
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.path),
                             capture_output=True, text=True, errors="replace").stdout.strip()
        return True, sha

    def _unstage(self) -> None:
        subprocess.run(["git", "reset", "-q"], cwd=str(self.path), capture_output=True, text=True, errors="replace")

    def cleanup(self, *, force: bool = False) -> bool:
        """Remove the workspace. A git worktree with uncommitted changes, or a branch
        whose commits exist nowhere else, is kept unless ``force``. Returns True if removed."""
        if self.is_temp:
            shutil.rmtree(self.path, ignore_errors=True)
            return True
        if self.repo is None:
            return False
        if self.dirty() and not force:
            return False
        rm = ["git", "worktree", "remove", str(self.path)] + (["--force"] if force else [])
        r = subprocess.run(rm, cwd=str(self.repo), check=False, capture_output=True, text=True, errors="replace")
        if r.returncode != 0:
            return False
        if self.branch:
            subprocess.run(["git", "branch", "-D" if force else "-d", self.branch], cwd=str(self.repo),
                           check=False, capture_output=True, text=True, errors="replace")
        return True

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, *exc: object) -> None:
        if self.is_temp:
            self.cleanup()
