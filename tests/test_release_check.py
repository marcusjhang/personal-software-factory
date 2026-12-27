"""The release check: is a commit a finished product?"""

import json
import subprocess
import sys

import pytest

from psf import sdlc
from psf.adapter import starter

ITEMS = ["new-user", "main-flows", "empty-states", "error-states"]


@pytest.fixture
def run(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.test", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-qb", "main")
    (repo / "sdlc.yml").write_text(starter("demo", "python", ["true"], "local"))
    assert not sdlc.install(repo).problems
    (repo / "app.py").write_text("print('hi')\n")

    def go(*args, script="release.py"):
        p = subprocess.run([sys.executable, f"scripts/pr-gate/{script}", *args], cwd=repo, capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def commit(**files):
        for name, text in files.items():
            (repo / name.replace("__", ".")).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "x", "--allow-empty")

    def record(*extra, items=ITEMS, reviewer="fresh", bugs=("--no-serious-bugs",)):
        (tmp_path / "ev.txt").write_text("ran it")
        return go("record", "--reviewer", reviewer, "--builder", "me", "--provider", "p", "--evidence", str(tmp_path / "ev.txt"),
                  *[x for i in items for x in ("--pass", f"{i}=did it")], *bugs, *extra)

    go.commit, go.record, go.repo = commit, record, repo
    commit()
    return go


def test_ready_only_with_scan_check_and_new_user_pass(run):
    code, out = run("check")
    assert code == 1 and "check: not run" in out and "no new-user pass" in out
    assert run("run-check", script="pr_gate.py")[0] == 0
    assert run.record()[0] == 0
    assert run("check") == (0, run("check")[1]) and "ready" in run("check")[1]
    run.commit(new__py="x = 1\n")
    assert run("check")[0] == 1, "a new commit needs a new pass"


@pytest.mark.parametrize("kwargs,words", [
    ({"items": ITEMS[1:]}, "new-user: not shown"),
    ({"reviewer": "Me"}, "also the builder"),
    ({"bugs": ("--serious-bug", "loses notes")}, "known serious bug: loses notes"),
])
def test_what_blocks_a_release(run, kwargs, words):
    code, out = run.record(**kwargs)
    assert code == 1 and words in out
    assert words in run("check")[1]


def test_skips_and_missing_answers(run):
    assert run.record("--skip", "empty-states=a command has no empty screen", items=["new-user", "main-flows", "error-states"])[0] == 0
    assert run.record("--skip", "new-user=no time", items=ITEMS[1:])[0] == 1
    assert run.record("--fail", "main-flows=crashes")[0] == 1
    assert run.record(bugs=())[0] == 3
    assert run.record("--pass", "nonsense=x")[0] == 3


@pytest.mark.parametrize("name,text,what", [
    ("page__html", "<p>Lorem ipsum dolor</p>", "placeholder"),
    ("page__html", "<h2>Coming soon</h2>", "placeholder"),
    ("page__html", '<a href="#">Terms</a>', "does nothing"),
    ("App__swift", 'Button("Share") { }', "does nothing"),
    ("App__swift", 'fatalError("TODO")', "unfinished"),
    ("x__py", "# TODO: handle errors", "unfinished"),
    ("x__py", "raise NotImplementedError", "unfinished"),
    ("x__py", 'SUPPORT = "help@example.com"', "sample address"),
])
def test_scan_finds_leftovers(run, name, text, what):
    run.commit(**{name: text + "\n"})
    code, out = run("scan")
    assert code == 1 and what in out and ":1:" in out


def test_scan_leaves_normal_code_alone(run):
    run.commit(x__py='todo = ["buy milk"]\nprint("Your todo list")\nURL = "https://example.com"  # release-ok: shown as a format hint\n',
               test_x__py="# TODO more\n", page__html='<input placeholder="Search"><a href="#top">Top</a>\n')
    assert run("scan") == (0, "release: 0 leftover(s)\n")


def test_a_damaged_record_is_not_a_pass(run):
    run("run-check", script="pr_gate.py")
    run.record()
    path = next(run.repo.rglob("release.json"))
    path.write_text(json.dumps({**json.loads(path.read_text()), "items": []}))
    code, out = run("check")
    assert code == 1 and "malformed" in out
