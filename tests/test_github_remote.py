"""`psf run --github` sends the branch and the draft PR to the remote that sdlc.yml names."""

import os
import subprocess
import sys

import pytest

from psf.adapter import starter
from test_agent_failure import repo, run  # noqa: F401
from test_early_stops import git_repo  # noqa: F401


@pytest.fixture
def two(git_repo, tmp_path, monkeypatch):  # noqa: F811
    def git(*args, cwd=git_repo):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    for name, url in (("origin", "git@github.com:someone/else.git"), ("deploy", "git@github.com:o/r.git")):
        git("init", "-q", "--bare", str(tmp_path / name))
        git("remote", "add", name, url)
        git("remote", "set-url", "--push", name, str(tmp_path / name))
    gh = tmp_path / "ghbin" / "gh"
    gh.parent.mkdir()
    gh.write_text(f"#!{sys.executable}\nimport sys\nopen({str(tmp_path / 'calls')!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\nprint('https://github.com/x/pull/1')\n")
    gh.chmod(0o755)
    # Only the fake gh. Should the real one be reached all the same, it has no login.
    path = [d for d in os.environ["PATH"].split(os.pathsep) if not os.path.exists(os.path.join(d, "gh"))]
    monkeypatch.setenv("PATH", os.pathsep.join([str(gh.parent), "/usr/bin", "/bin", *path]))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "no-login"))
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "none")

    def go(capsys, setting=None):
        if setting is not None:
            (git_repo / "sdlc.yml").write_text(starter("demo", "python", ["true"], "local") + setting)
            git("add", "-A")
            git("commit", "-qm", "sdlc")
        code, item, text, _ = run(git_repo, capsys, "none", args=["--commit", "--github"])
        pushed = {name: bool(git("branch", "--list", cwd=tmp_path / name)) for name in ("origin", "deploy")}
        calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
        return code, item, text, pushed, calls
    return go


def test_the_draft_pr_goes_to_the_remote_in_sdlc_yml(two, capsys):
    code, item, text, pushed, calls = two(capsys, "remote: deploy\n")
    assert (code, item["state"]) == (0, "DONE"), text
    assert pushed == {"origin": False, "deploy": True}
    assert "pr create --draft" in calls and "--repo o/r" in calls


@pytest.mark.parametrize("setting", [None, ""])
def test_without_the_setting_it_goes_to_origin_as_before(two, capsys, setting):
    code, _, text, pushed, calls = two(capsys, setting)
    assert code == 0 and pushed == {"origin": True, "deploy": False}, text
    assert "pr create --draft" in calls and "--repo" not in calls


@pytest.mark.parametrize("setting", ["remote: gone\n", "remote: [x]\n"])
def test_a_wrong_remote_pushes_nothing_and_keeps_the_work(two, capsys, setting):
    code, item, text, pushed, calls = two(capsys, setting)
    assert (code, item["state"]) == (0, "DONE")
    assert "no draft PR" in text and "remote" in text
    assert not any(pushed.values()) and not calls


def test_after_a_lost_answer_it_looks_for_the_pr_in_the_same_repo(two, capsys, monkeypatch):
    from dataclasses import replace

    from psf import github
    from psf.durability import Durability

    asked, record = [], Durability.record_effect

    def lost(self, *args, **kwargs):
        item = record(self, *args, **kwargs)
        return replace(item, status="UNKNOWN")
    monkeypatch.setattr(Durability, "record_effect", lost)
    monkeypatch.setattr(github, "find_pr_for_branch", lambda branch, repo=None: asked.append(repo))
    two(capsys, "remote: deploy\n")
    assert asked == ["o/r"]
