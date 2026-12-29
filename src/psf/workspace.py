"""Isolated workspaces for agent work.

By default work happens in a throwaway temp directory so the factory can run
without touching the caller's repository. With a git repository and
``use_git=True`` a dedicated ``git worktree`` is created so branches never
collide. Handoff turns the workspace state into a reviewable diff.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from .canonical import clean_text
from .state import GateError

COMMIT_TIMEOUT_SECONDS = 900
WORKTREE_TIMEOUT_SECONDS = 900      # a post-checkout hook may install things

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


def worktree_problem(path: Path, repo: Path, branch: str = "") -> str:
    """Why the work of an item must not be continued or committed in this folder; empty when it may. With `branch` for work
    that is finished and must be saved."""
    def git(*args: str) -> str:
        p = subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True, errors="surrogateescape")
        return p.stdout.rstrip("\n") if p.returncode == 0 else ""

    def command(*args: str) -> str:
        return "`" + shlex.join(["git", "-C", str(repo), "worktree", *args]) + "`"

    then = (f"move it away, make the worktree again with {command('add', '-f', '-f', str(path), branch)}, put the files back, "
            f"and then run `psf handoff {path.name}`") if branch else "move it away, and run this again"

    def common(folder: Path) -> str:
        p = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(folder), capture_output=True, text=True, errors="surrogateescape")
        return os.path.realpath(folder / p.stdout.rstrip("\n")) if p.returncode == 0 else ""

    def registered() -> bool:
        """git keeps in each worktree's own git dir where that worktree is. The checkout of the user has no such file."""
        own = Path(git("rev-parse", "--absolute-git-dir"))
        try:
            return os.path.samefile((own / (own / "gitdir").read_text(errors="surrogateescape").rstrip("\n")).parent, path)
        except OSError:
            return False

    if not path.is_dir():
        return f"the folder {path} is gone, and with it all work that was not committed; commits of the agent are still on psf/{path.name}. Start a new run"
    top = git("rev-parse", "--show-toplevel")
    if top and (common(path) != common(repo) or os.path.realpath(top) == os.path.realpath(path) and not registered()):
        # an agent ran `git init` in it, or let .git name another checkout: git would work on the branch of that one
        return (f"{path} is not the worktree that psf made in {repo}: its .git was replaced, or the repo was copied. Nothing was changed. "
                f"Look at what is in that folder, {then.replace('put the files back', 'put the files back without that .git')}")
    if not top or os.path.realpath(top) != os.path.realpath(path):      # git here would work on the repo around it
        said = "" if top else subprocess.run(["git", "status"], cwd=str(path), capture_output=True, text=True, errors="replace").stderr.strip()[:400]
        return f"{path} is not a git worktree of its own: it has no .git that works{f' (git says: {said})' if said else ''}. Nothing was changed. Look at what is in that folder, {then}"
    try:
        mark = (Path(git("rev-parse", "--absolute-git-dir")) / "locked").read_text(errors="replace").strip()
    except OSError:
        mark = ""
    if mark == "initializing":      # git's own mark until every file is there; stopped before that, it removes the folder
        return (f"git is still making the worktree {path}, or was killed while it did. Nothing was changed. Wait a moment and run this again. "
                f"If it stays so, look at what is in that folder: if no file is missing, take the mark away with {command('unlock', str(path))} "
                f"and run this again; else {then}")
    return ""


def branch_problem(path: Path, repo: Path, branch: str) -> str:
    """Why the work in this worktree must not be committed or pushed now: an agent left the branch of the item, and it
    would land on another one, maybe yours. Empty when it may."""
    def git(*args: str) -> tuple[int, str]:
        p = subprocess.run(["git", *args], cwd=str(path), capture_output=True, text=True, errors="surrogateescape")
        return p.returncode, p.stdout.strip()

    on = git("symbolic-ref", "-q", "HEAD")[1].removeprefix("refs/heads/")
    if on == branch:
        return ""
    if git("rev-parse", "-q", "--verify", "HEAD")[0]:       # `git switch --orphan`: all files would count as deleted
        then = f"nothing is checked out there now: save the new files elsewhere, switch to {branch}, put them back"
    elif git("merge-base", "--is-ancestor", f"refs/heads/{branch}", "HEAD")[0] == 1:
        then = f"{branch} has commits that are not in what is checked out now: bring them together by hand, switch to {branch}"
    else:
        then = f"if it is right, bring it back with `{shlex.join(['git', '-C', str(path), 'switch', '-C', branch])}`"
    return (f"the worktree {path} is not on {branch} but on {on or 'no branch'}; the agent or a hook must have switched. "
            f"Look at `{shlex.join(['git', '-C', str(path), 'log', '--oneline', '-5'])}` and at the files; {then}, and then run `psf handoff {path.name}`")


def _delete(folder: Path) -> None:
    """Delete it, also when a hook made folders in it read-only."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.is_dir() and not folder.is_symlink():
        with contextlib.suppress(OSError):
            os.chmod(folder, 0o700)
        for top, folders, _ in os.walk(folder):     # top down: each is opened before os.walk goes in
            for name in folders:
                if not os.path.islink(os.path.join(top, name)):
                    with contextlib.suppress(OSError):      # of another user: it stays, and is in nobody's way
                        os.chmod(os.path.join(top, name), 0o700)
        shutil.rmtree(folder, ignore_errors=True)


def _forget_stopped(path: Path, repo: Path) -> None:
    """Clear what a stopped git or a stopped clean-up left of a worktree whose folder is gone. git keeps such a registration
    for ever while it has git's own mark; one that a person locked stays."""
    for half in path.parent.glob(f".{path.name}.removed*"):
        _delete(half)
    listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(repo), capture_output=True, text=True, errors="surrogateescape")
    for entry in listing.stdout.split("\n\n"):
        lines = entry.splitlines()
        if "locked initializing" in lines and lines[0].startswith("worktree "):
            there = Path(lines[0][len("worktree "):])
            if there.name == path.name and os.path.realpath(there.parent) == os.path.realpath(path.parent):
                subprocess.run(["git", "worktree", "remove", "-f", "-f", str(there)], cwd=str(repo), capture_output=True)


def _add_worktree(cmd: list[str], path: Path, repo: Path) -> None:
    """`git worktree add`, in a process group of its own: git writes the files through helpers and hooks, and those must be
    gone too before the half checkout is removed. Only for a `path` that did not exist before."""
    def clean_up() -> None:
        p.kill()
        try:
            for _ in range(100):        # until the last of them is gone, 5 seconds at most
                os.killpg(p.pid, signal.SIGKILL)
                p.poll()
                time.sleep(0.05)
        except (AttributeError, OSError):       # none left; or a system without process groups
            pass
        p.wait()
        half = path.with_name(f".{path.name}.removed-{uuid.uuid4().hex[:8]}")       # a new name: an old one may still be there
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)       # a hook can have made it read-only
        try:
            path.rename(half)       # in one step: stopped halfway through a delete, the folder would look like a worktree
        except OSError:     # git had not made it yet; or it cannot move, and without .git it is not taken for a worktree
            with contextlib.suppress(OSError):
                (path / ".git").unlink()
        if ref_lock:        # its git is gone, and nothing else makes this branch
            with contextlib.suppress(OSError):
                ref_lock.unlink()
        subprocess.run(["git", "worktree", "remove", "-f", "-f", str(path)], cwd=str(repo), capture_output=True)
        _delete(half)
        problem = worktree_problem(path, repo) if path.exists() else ""
        if problem:
            raise GateError(problem) from None

    where = subprocess.run(["git", "rev-parse", "--git-path", f"refs/heads/psf/{path.name}.lock"], cwd=str(repo), capture_output=True,
                           text=True, errors="surrogateescape")
    ref_lock = repo / where.stdout.rstrip("\n") if where.returncode == 0 else None
    if ref_lock and ref_lock.exists():      # not ours: git will name it
        ref_lock = None
    # LANGUAGE: git translates the mark that worktree_problem() reads.
    p = subprocess.Popen(cmd, cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True,
                         env={**os.environ, "LANGUAGE": "C"})
    try:
        out, err = p.communicate(timeout=WORKTREE_TIMEOUT_SECONDS)
    except BaseException:       # Ctrl-C too
        clean_up()
        raise
    if p.returncode < 0:        # killed from outside
        clean_up()
    if p.returncode > 0 and (path / ".git").exists() and not worktree_problem(path, repo):
        err = (f"{err.strip()}\nThe post-checkout hook of the repo failed (exit code {p.returncode}). The worktree is whole and stays, and the hook "
               f"will not run again: do by hand what it had to do in {path}, or go on without it").strip()
    if p.returncode:        # git has cleaned up after itself, or only a hook failed
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)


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
                problem = worktree_problem(path, repo_path)
                if problem:
                    raise GateError(problem)
                return cls(path, is_temp=False, branch=branch, repo=repo_path)  # reuse
            _forget_stopped(path, repo_path)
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
            _add_worktree(add, path, repo_path)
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
            if worktree_problem(self.path, self.repo):
                return ""       # git would show the changes of the repo around it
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
        if worktree_problem(self.path, self.repo):
            return True         # git cannot tell; keep it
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
        problem = worktree_problem(self.path, self.repo, self.branch or "") or (self.branch and branch_problem(self.path, self.repo, self.branch))
        if problem:
            return False, problem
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
        def tip() -> str:
            return subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{self.branch}" if self.branch else "HEAD"], cwd=str(self.path),
                                  capture_output=True, text=True, errors="replace").stdout.strip()
        before = tip()
        try:
            c = subprocess.run(["git", "commit", "-m", message], cwd=str(self.path),
                               capture_output=True, text=True, errors="replace", timeout=COMMIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self._unstage()
            return False, f"git commit timed out after {COMMIT_TIMEOUT_SECONDS}s (a hook hung?)"
        if c.returncode != 0:
            self._unstage()
            return False, f"git commit failed: {(c.stderr or c.stdout).strip()[-500:]}"
        sha = tip()
        if sha == before:
            return False, ("a hook of the repo switched the branch, so the commit is on that one: "
                           + (branch_problem(self.path, self.repo, self.branch or "") or f"look for it with `git -C {shlex.quote(str(self.path))} reflog`"))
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
