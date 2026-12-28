"""The PR gate: a PR with a part missing must fail, and only results for the exact head count."""

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from psf.adapter import KINDS, parse_adapter

GATE = Path(__file__).parents[1] / "src/psf/template/files/pr_gate.py"
spec = importlib.util.spec_from_file_location("pr_gate", GATE)
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

HEAD, OLD, HASH = "a" * 40, "b" * 40, "c" * 64
BODY = """Fixes #1

## Why
Users lose their draft.

## What changed
Save on blur.

## Scope
The editor only.

## Tradeoffs
None: one obvious way.

## Blast Radius
The save call.

## Verification
Tests first: test_save_on_blur failed before, passes now.
"""
TINY = "Size: tiny\n\n## What changed\nFixed a typo.\n\n## Verification\nLooked at the page.\n"


def cfg(kind="web", extra=""):
    return parse_adapter(f"schema: psf.adapter/v1\nproject: demo\nkind: {kind}\ncheck: [make check]\n{extra}").gate_config()


def rec(kind, **over):
    base = {"kind": kind, "sha": HEAD, "pr": 7, "verdict": "PASS", "evidence_sha256": HASH}
    if kind == "check":
        base["commands"] = ["make check"]
    else:
        base.update(reviewer="fresh-agent", builder="author-agent", provider="claude")
    if kind == "code-review":
        base["important"] = 0
    if kind == "verify":
        base.update(environment="local", flows=["save a draft"], surfaces=["phone", "desktop"],
                    screenshots=[{"name": "phone-save.png", "sha256": HASH}, {"name": "desktop-save.png", "sha256": HASH}])
    return {**base, **over}


def comment(r, permission="write"):
    return {"body": g.format_receipt(r), "permission": permission}


def pr(**over):
    return {"number": 7, "title": "fix(editor): save on blur", "body": BODY, "labels": [], "head": HEAD, "base": OLD,
            "files": ["src/editor.ts", "src/editor.test.ts"], **over}


GOOD = [rec("check"), rec("verify"), rec("code-review")]


def judge(p=None, receipts=GOOD, ci=None, c=None):
    comments = [r if "body" in r else comment(r) for r in receipts]
    return g.judge(p or pr(), comments, ci or {}, c or cfg())


def test_a_complete_pr_passes():
    assert judge() == ([], [])


@pytest.mark.parametrize("name", g.FULL_SECTIONS)
def test_each_section_is_required_and_must_have_content(name):
    gone = BODY.replace(f"## {name}\n", f"### {name}\n")
    assert any(f"missing section `## {name}`" in p for p in judge(pr(body=gone))[0])
    head, tail = BODY.split(f"## {name}\n")
    rest = tail[tail.find("\n## "):] if "\n## " in tail else ""
    for filler in ("", "<!-- later -->\n", "TBD\n", "- N/A\n", "None\n"):
        assert any(f"`## {name}` is empty" in p for p in judge(pr(body=f"{head}## {name}\n{filler}{rest}"))[0]), filler


def test_sections_out_of_order_twice_or_hidden_do_not_count():
    swapped = BODY.replace("## Why", "## X").replace("## Scope", "## Why").replace("## X", "## Scope")
    assert any("out of order" in p for p in judge(pr(body=swapped))[0])
    assert any("appears 2 times" in p for p in judge(pr(body=BODY + "\n## Why\nagain\n"))[0])
    assert len([p for p in judge(pr(body=f"```\n{BODY}\n```"))[0] if "missing" in p]) == 6
    assert len([p for p in judge(pr(body=f"<!--\n{BODY}"))[0] if "missing" in p]) == 6


def test_the_unfilled_template_fails_everywhere():
    body = (GATE.parent / "PULL_REQUEST_TEMPLATE.md").read_text()
    problems = judge(pr(body=body))[0]
    for name in g.FULL_SECTIONS[:-1]:
        assert any(f"`## {name}` is empty" in p for p in problems)
    assert any("Tests first" in p for p in problems)


def test_windows_line_endings_are_fine():
    assert judge(pr(body=BODY.replace("\n", "\r\n"))) == ([], [])


@pytest.mark.parametrize("title", ["Save on blur", "fix save", "fix(editor) save", "wip: x", "fix: "])
def test_bad_titles_fail(title):
    assert any("title" in p for p in judge(pr(title=title))[0])


def test_tests_first():
    no_test = pr(files=["src/editor.ts"])
    assert any("no test file changed" in p for p in judge(no_test)[0])
    line = "Tests first: test_save_on_blur failed before, passes now."
    assert any("Tests first" in p for p in judge(pr(body=BODY.replace(line, "ran it")))[0])
    assert any("Tests first" in p for p in judge(pr(body=BODY.replace(line, "Tests first:\nran it all by hand")))[0])
    assert any("Tests first" in p for p in judge(pr(body=BODY.replace(line, "Tests first: none")))[0])
    excused = BODY.replace(line, "**Tests first:** none, only the build config moved.")
    assert judge(pr(files=["next.config.ts"], body=excused)) == ([], [])


@pytest.mark.parametrize("kind", g.KINDS)
def test_every_receipt_is_required(kind):
    assert any(p.startswith(f"{kind}: no receipt") for p in judge(receipts=[r for r in GOOD if r["kind"] != kind])[0])


@pytest.mark.parametrize("over", [{"sha": OLD}, {"pr": 8}])
@pytest.mark.parametrize("kind", g.KINDS)
def test_receipts_for_another_commit_or_pr_do_not_count(kind, over):
    receipts = [rec(k, **(over if k == kind else {})) for k in g.KINDS]
    assert any(p.startswith(f"{kind}: no receipt") for p in judge(receipts=receipts)[0])


def test_only_writers_count_and_the_newest_receipt_decides():
    outsider = [comment(r, "read") for r in GOOD]
    assert len(judge(receipts=outsider)[0]) == 3
    assert any("FAIL" in p for p in judge(receipts=[*GOOD, rec("verify", verdict="FAIL")])[0])
    assert judge(receipts=[rec("verify", verdict="FAIL"), *GOOD]) == ([], [])
    assert judge(receipts=[*GOOD, comment(rec("verify", verdict="FAIL"), "none")]) == ([], [])


@pytest.mark.parametrize("kind,over,why", [
    ("code-review", {"important": 1}, "Important"),
    ("code-review", {"important": None}, "missing"),
    ("code-review", {"important": True}, "missing"),
    ("code-review", {"reviewer": " Author-Agent "}, "also the builder"),
    ("verify", {"reviewer": "author-agent"}, "also the builder"),
    ("verify", {"provider": ""}, "required"),
    ("verify", {"environment": "production"}, "production"),
    ("verify", {"environment": "local\nproduction"}, "environment"),
    ("verify", {"flows": []}, "user flow"),
    ("verify", {"surfaces": ["phone"]}, "desktop not covered"),
    ("verify", {"screenshots": []}, "no screenshot of phone"),
    ("verify", {"screenshots": [{"name": "phone-a.png", "sha256": HASH}]}, "no screenshot of desktop"),
    ("verify", {"screenshots": [{"name": "phone-a.png"}]}, "malformed"),
    ("verify", {"evidence_sha256": "x"}, "malformed"),
    ("verify", {"verdict": "LGTM"}, "unknown verdict"),
    ("check", {"commands": ["true"]}, "project check is"),
    ("check", {"verdict": "FAIL"}, "FAIL"),
])
def test_receipts_that_do_not_prove_the_check_fail(kind, over, why):
    problems = judge(receipts=[rec(k, **(over if k == kind else {})) for k in g.KINDS])[0]
    assert len(problems) == 1 and why in problems[0], problems


def test_a_receipt_with_two_json_blocks_or_a_late_marker_is_ignored():
    good = g.format_receipt(rec("verify"))
    assert g.parse_receipt(good) == rec("verify")
    assert g.parse_receipt(good + good) is None
    assert g.parse_receipt("hi\n" + good) is None
    assert g.parse_receipt(g.MARKER + "\n```json\n[1]\n```") is None


def test_tiny_prs():
    tiny = pr(title="docs: fix typo", body=TINY, files=["docs/a.md"])
    assert judge(tiny, [rec("check"), rec("code-review")]) == ([], [])          # docs only: no flow to run
    styled = {**tiny, "files": ["src/app.css"]}
    assert any("verify" in p for p in judge(styled, [rec("check"), rec("code-review")])[0])
    assert judge(styled) == ([], [])
    assert any("touches logic" in p for p in judge({**tiny, "files": ["src/a.ts"]})[0])
    for path in (".github/workflows/ci.yml", "AGENTS.md", "sdlc.yml", "docs/SDLC.md", "scripts/x.md"):
        assert any("protected" in p for p in judge({**tiny, "files": [path]})[0]), path
    assert any("missing section" in p for p in judge({**tiny, "body": "Fixed a typo"} | {"labels": ["size:tiny"]})[0])


def test_ci_checks_replace_the_local_check_receipt():
    c = cfg(extra="ci_checks: [ci]")
    two = [rec("verify"), rec("code-review")]
    assert judge(receipts=two, c=c, ci={"ci": "success"}) == ([], [])
    assert judge(receipts=two, c=c, ci={"ci": "pending"}) == ([], ["CI check `ci` is still running"])
    for ci in ({}, {"ci": "failure"}, {"ci": "skipped"}, {"ci": "cancelled"}):
        assert judge(receipts=two, c=c, ci=ci)[0]


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_asks_only_for_its_own_surfaces(kind):
    c = cfg(kind)
    names = [f"{s}-home.png" for s in c["verify"]["surfaces"]] if c["verify"]["screenshots"] else []
    verify = rec("verify", surfaces=c["verify"]["surfaces"], screenshots=[{"name": n, "sha256": HASH} for n in names])
    assert g.record_problem(verify, c) is None
    assert (kind == "web") == ("phone" in c["verify"]["surfaces"])


def test_only_real_images_count_as_screenshots(tmp_path):
    (tmp_path / "phone-a.png").write_text("hi")
    (tmp_path / "desktop-a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 9)
    assert [s["name"] for s in g.hash_evidence(tmp_path)[1]] == ["desktop-a.png"]


def test_an_unfilled_verification_fails_for_files_that_need_no_test():
    body = BODY.replace("Tests first: test_save_on_blur failed before, passes now.", "Tests first:")
    assert any("`## Verification` is empty" in p for p in judge(pr(body=body, files=["src/a.test.ts"]))[0])


def test_a_label_without_a_reason_is_empty():
    for filler in ("None:", "TODO:", "**N/A**"):
        assert any("`## Why` is empty" in p for p in judge(pr(body=BODY.replace("Users lose their draft.", filler)))[0])


def test_scripts_in_public_are_logic():
    assert any("touches logic" in p for p in judge(pr(body=TINY, files=["public/sw.js"]))[0])


def test_checks_that_share_a_name_must_all_pass():
    def all_of(*states):
        return g.combine([("ci", s) for s in states] + [("other", "failure")], ["ci", "gone"])
    assert all_of("failure", "success") == all_of("success", "failure") == all_of("failure", "pending") == {"ci": "failure"}
    assert all_of("pending", "success") == {"ci": "pending"} and all_of("success", "success") == {"ci": "success"}


def test_globs():
    assert g.glob_match("**/*.md", "a.md") and g.glob_match("**/*.md", "a/b/c.md")
    assert g.glob_match("docs/**", "docs/a/b") and not g.glob_match("docs/**", "src/docs/a")
    assert g.glob_match("*.md", "a.md") and not g.glob_match("*.md", "a/b.md")
    assert not g.glob_match("*.md", "a.md\nx")


def test_a_config_without_any_check_is_refused():
    broken = {**cfg(), "check": []}
    with pytest.raises(g.GateError):
        g.valid_config(broken)


# --- end to end, with a fake GitHub -------------------------------------------------------------------------------

FAKE_GH = (Path(__file__).parents[1] / "canaries/fake_gh.py").read_text()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from psf.adapter import starter
    from psf.sdlc import install

    root = tmp_path / "repo"
    root.mkdir()
    sh = lambda *a: subprocess.run(a, cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    sh("git", "init", "-q", "-b", "main")
    sh("git", "config", "user.email", "t@example.com")
    sh("git", "config", "user.name", "t")
    (root / "sdlc.yml").write_text(starter("demo", "python", ["test -f app.py"], "local"))
    assert not install(root).problems
    sh("git", "add", "-A")
    sh("git", "commit", "-qm", "base")
    base = sh("git", "rev-parse", "HEAD")
    sh("git", "switch", "-qc", "change")
    (root / "app.py").write_text("print('hi')\n")
    (root / "tests").mkdir()
    (root / "tests/test_app.py").write_text("def test_app(): pass\n")
    sh("git", "add", "-A")
    sh("git", "commit", "-qm", "change")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "gh").write_text(f"#!{sys.executable}\n{FAKE_GH}")
    (bin_ / "gh").chmod(0o755)
    state = tmp_path / "gh.json"
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH", str(state))

    class Repo:
        def __init__(self):
            self.root, self.sh, self.tmp = root, sh, tmp_path

        def gh(self, **over):
            data = json.loads(state.read_text()) if state.exists() else {
                "title": "feat(app): say hi", "body": BODY, "files": sh("git", "diff", "--name-only", base, "HEAD").split("\n"),
                "comments": [], "statuses": [], "head": sh("git", "rev-parse", "HEAD"), "base": base}
            data.update(over)
            state.write_text(json.dumps(data))
            return data

        def gate(self, *args, stdin=None):
            return subprocess.run([sys.executable, "scripts/pr-gate/pr_gate.py", *args], cwd=root,
                                  capture_output=True, text=True, input=stdin)

        def hook(self, command, cwd=None):
            return self.gate("hook", stdin=json.dumps({"tool_input": {"command": command}, "cwd": str(cwd or root)}))

        def record_all(self):
            evidence = tmp_path / "evidence"
            evidence.mkdir(exist_ok=True)
            (evidence / "home.png").write_text("not an image")
            (evidence / "run.txt").write_text("$ python app.py\nhi\n")
            who = ["--reviewer", "fresh", "--builder", "author", "--provider", "claude", "--evidence", str(evidence)]
            for args in (["run-check"], ["record", "verify", "--verdict", "PASS", "--surface", "run", "--flow", "run it", *who],
                         ["record", "code-review", "--verdict", "PASS", "--important", "0", *who]):
                p = self.gate(*args)
                assert p.returncode == 0, p.stderr
    return Repo()


def test_flow_from_blocked_to_green_to_stale(repo):
    blocked = repo.hook("gh pr create --fill")
    assert blocked.returncode == 2 and "check: not recorded" in blocked.stderr
    repo.record_all()
    assert repo.hook("gh pr create --fill").returncode == 0
    repo.gh()
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == 1 and "no receipt" in p.stdout
    p = repo.gate("publish", "--pr", "7", "--repo", "o/r")
    assert p.returncode == 0, p.stdout + p.stderr
    data = repo.gh()
    assert len(data["comments"]) == 3
    assert [s[1] for s in data["statuses"]] == ["state=failure", "state=success"]
    assert repo.gate("publish", "--pr", "7", "--repo", "o/r").returncode == 0
    assert len(repo.gh()["comments"]) == 3                                 # nothing is posted twice
    repo.sh("git", "commit", "-q", "--allow-empty", "-m", "one more")
    repo.gh(head=repo.sh("git", "rev-parse", "HEAD"))
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r")
    assert p.returncode == 1 and p.stdout.count("no receipt for head") == 3
    assert repo.hook("gh pr create --fill").returncode == 2


def test_a_pr_cannot_weaken_the_gate_that_judges_it(repo):
    gate, config = repo.root / "scripts/pr-gate/pr_gate.py", repo.root / "scripts/pr-gate/config.json"
    gate.write_text(gate.read_text().replace("problems, waiting = judge(", "problems, waiting = [], [] or judge("))
    config.write_text(json.dumps({**json.loads(config.read_text()), "check": ["true"]}))
    repo.sh("git", "commit", "-qam", "weaken")
    repo.gh()
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r")
    assert p.returncode == 1 and "judging with the gate from `main`" in p.stdout
    assert "check: no receipt" in p.stdout and "Check changed" in p.stdout


def test_a_failed_check_is_recorded_as_a_failure(repo):
    repo.sh("git", "rm", "-q", "app.py")
    repo.sh("git", "commit", "-qm", "break it")
    assert repo.gate("run-check").returncode == 1
    assert "check: verdict is FAIL" in repo.hook("gh pr create").stderr


def test_results_need_a_clean_commit_and_real_evidence(repo):
    (repo.root / "new.py").write_text("x")
    assert "commit or remove" in repo.gate("run-check").stderr
    (repo.root / "new.py").unlink()
    empty = repo.tmp / "empty"
    empty.mkdir()
    p = repo.gate("record", "code-review", "--verdict", "PASS", "--important", "0", "--reviewer", "a", "--builder", "b",
                  "--provider", "c", "--evidence", str(empty))
    assert p.returncode == g.CANNOT_JUDGE and "is empty" in p.stderr


def test_hook_only_stops_pr_creation(repo):
    for command in ("ls", "gh pr view 3", "gh pr list", "echo hi", "gh -Ro/r pr list", "gh pr -R o/r view 3", "gh pr -R new view 3"):
        assert repo.hook(command).returncode == 0, command
    for command in ("gh pr create", "gh  pr  new --fill", "git push && gh pr create", "gh -R o/r pr create",
                    "gh pr create --label size:tiny", "gh -Ro/r pr create", "gh -R=o/r pr create", "gh --repo=o/r pr new",
                    "gh pr -Ro/r create", "gh pr -R o/r create", "gh pr --repo=o/r new", "gh pr \\\n  create --fill",
                    "gh \\\n  -Ro/r pr create", 'gh "-Ro/r" pr create', "gh -R 'o/r' pr create",
                    'gh --repo "$(git remote get-url origin)" pr create', 'gh --repo="$(git remote get-url origin)" pr create',
                    'gh -R "$OWNER"/repo pr create', 'gh --repo "$OWNER"/repo pr new', "gh -R 'o'/r pr create",
                    'gh "pr" create', "gh pr -t 'my title' create", 'url="$(gh -Ro/r pr create --fill)"', "bash -c 'gh pr -Ro/r create'",
                    "gh -t it\\'s pr create -b x", 'gh --repo="$(tr -d \\"<repo.txt)" pr create', 'gh -R o/r -t say\\"hi pr create',
                    "gh -t -R pr create", "bash -c 'gh -R '\\''o/r'\\'' pr create'",
                    '"gh" pr create', "'gh' pr create --fill", '"gh" -R o/r pr new', '"/opt/my tools/gh" pr create', '"gh" "pr" create', '"gh" -R "a b" pr create', '"gh" pr -R o/r create', "'gh' -t it\\'s pr create",
                    'g"h" pr create', '"g"h pr new', "g'h' -R o/r pr create", "g''h pr create", "\\gh pr create", 'gh p"r" create', 'gh pr cr"eate" --fill',
                    "$(which gh) pr create", "`which gh` pr create"):
        assert repo.hook(command).returncode == 2, command
    assert repo.hook(f"cd {repo.root} && gh pr create", cwd=repo.tmp).returncode == 2
    assert repo.gate("hook", stdin="not json").returncode == 0


@pytest.mark.parametrize("words", ['"-a" ', "-a b ", "-R 'a' ", '-R "a ', "pr -a ", "gh -a pr -a ", "gh -a ", '"gh" -a '])
def test_the_hook_reads_a_long_command_quickly(words):
    start = time.monotonic()
    g.is_pr_create("gh " + words * 2000 + "x")
    assert time.monotonic() - start < 2


def test_an_incomplete_file_list_stops_the_gate(repo):
    repo.gh()
    state = Path(os.environ["FAKE_GH"])
    script = Path(os.environ["PATH"].split(os.pathsep)[0]) / "gh"
    script.write_text(script.read_text().replace('"changed_files": len(d["files"])', '"changed_files": 99'))
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == g.CANNOT_JUDGE and "2 of 99" in p.stderr
    assert [s[1] for s in json.loads(state.read_text())["statuses"]] == ["state=error"]    # replaces an old success


def publish(repo):
    return repo.gate("publish", "--pr", "7", "--repo", "o/r")


def test_an_old_pass_cannot_cancel_a_newer_fail(repo):
    repo.record_all()
    data = repo.gh()
    assert publish(repo).returncode == 0
    mine = [g.parse_receipt(c["body"]) for c in repo.gh()["comments"]]
    review = next(r for r in mine if r["kind"] == "code-review")
    fail = {**review, "verdict": "FAIL", "important": 2, "recorded_at": review["recorded_at"] + 1}
    comments = repo.gh()["comments"]
    comments.append({"id": 4, "body": g.format_receipt(fail), "user": {"login": "me"}})
    repo.gh(comments=comments)
    assert publish(repo).returncode == 1 and len(repo.gh()["comments"]) == 4
    # the same when the older result was never posted
    repo.gh(comments=[{"id": 1, "body": g.format_receipt(fail), "user": {"login": "me"}}])
    p = publish(repo)
    assert p.returncode == 1 and "newer code-review" in p.stdout
    repo.record_all()                                                     # a real new review counts
    assert publish(repo).returncode == 0 and data


def test_a_fail_is_always_posted_and_an_undated_fail_holds(repo):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    where = Path(repo.sh("git", "rev-parse", "--path-format=absolute", "--git-path", "pr-gate"))
    path = where / repo.sh("git", "rev-parse", "HEAD") / "code-review.json"
    mine = json.loads(path.read_text())
    path.write_text(json.dumps({**mine, "verdict": "FAIL", "important": 3, "recorded_at": 1}))
    assert publish(repo).returncode == 1
    undated = {k: v for k, v in {**mine, "verdict": "FAIL", "important": 1, "pr": 7}.items() if k != "recorded_at"}
    repo.gh(comments=[{"id": 1, "body": g.format_receipt(undated), "user": {"login": "me"}}])
    path.write_text(json.dumps(mine))
    assert publish(repo).returncode == 1


def test_a_branch_that_is_behind_keeps_the_default_branchs_check(repo):
    repo.record_all()
    repo.sh("git", "switch", "-q", "main")
    config = repo.root / "scripts/pr-gate/config.json"
    config.write_text(config.read_text().replace("test -f app.py", "test -s app.py"))
    repo.sh("git", "commit", "-qam", "tighter")
    repo.sh("git", "switch", "-q", "change")
    repo.gh(body=BODY + "Check changed: a claim that does not apply here.\n")
    p = publish(repo)
    assert p.returncode == 1 and "is the branch up to date?" in p.stdout and "removes" not in p.stdout


def test_the_last_judgement_ignores_an_edited_copy_in_the_pr(repo):
    gate = repo.root / "scripts/pr-gate/pr_gate.py"
    gate.write_text(gate.read_text().replace("def main(argv=None) -> int:\n", "def main(argv=None) -> int:\n    return 0\n"))
    repo.sh("git", "commit", "-qam", "always green")
    repo.gh()
    trusted = repo.tmp / "pr_gate.py"
    trusted.write_text(repo.sh("git", "show", "main:scripts/pr-gate/pr_gate.py") + "\n")
    p = subprocess.run([sys.executable, "-I", str(trusted), "gate", "--pr", "7", "--repo", "o/r"], cwd=repo.root,
                       capture_output=True, text=True)
    assert p.returncode == 1 and p.stdout.count("no receipt") == 3


def test_run_check_refuses_a_config_older_than_sdlc_yml(repo):
    with (repo.root / "sdlc.yml").open("a") as f:
        f.write("# edited\n")
    repo.sh("git", "commit", "-qam", "edit")
    p = repo.gate("run-check")
    assert p.returncode == g.CANNOT_JUDGE and "psf template install" in p.stderr


@pytest.mark.parametrize("left, code", [("sleep 30 &", 0), ("(while :; do echo tick; sleep 0.1; done) &", 0), ("sleep 30 & false", 1)],
                         ids=["silent", "chatty", "failed"])
def test_a_process_the_check_leaves_running_does_not_hold_the_result(repo, left, code):
    config = repo.root / "scripts/pr-gate/config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "check": [f"echo checked; {left}"]}))
    repo.sh("git", "commit", "-qam", "x")
    start = time.monotonic()
    p = subprocess.Popen([sys.executable, "scripts/pr-gate/pr_gate.py", "run-check"], cwd=repo.root, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out = p.communicate(timeout=20)[0].decode()
        assert p.returncode == code and time.monotonic() - start < 15
        assert "checked" in out and "still running" in out
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, 9)         # only this test's own processes


def test_all_output_of_a_check_is_read(repo):
    config = repo.root / "scripts/pr-gate/config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "check": [f"{sys.executable} -c \"print('x' * 3000000 + 'END')\""]}))
    repo.sh("git", "commit", "-qam", "x")
    p = repo.gate("run-check")
    assert p.returncode == 0 and p.stdout.count("x") > 3000000 and "END" in p.stdout and "still running" not in p.stdout


def test_a_check_that_reads_input_gets_none(repo):
    config = repo.root / "scripts/pr-gate/config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "check": ["cat; echo read"]}))
    repo.sh("git", "commit", "-qam", "x")
    p = subprocess.Popen([sys.executable, "scripts/pr-gate/pr_gate.py", "run-check"], cwd=repo.root, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        assert p.wait(timeout=15) == 0 and b"read" in p.stdout.read()       # its own input is still open
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, 9)


@pytest.mark.parametrize("command", ["gh pr cre\\\nate --fill", "g\\\nh pr create", "gh p\\\nr create", "gh \\\n  pr \\\n  create"])
def test_the_hook_reads_a_command_the_way_the_shell_joins_it(repo, command):
    assert repo.hook(command).returncode == 2


def test_long_blank_bodies_are_judged_quickly():
    import time
    start = time.monotonic()
    judge(pr(body=BODY + "\n" * 60000 + "## a" + " " * 60000 + "b\n"))
    assert g.sections("## Why ##  \nx") == [("Why", "x")]
    assert time.monotonic() - start < 2


def test_a_pr_into_another_branch_cannot_turn_the_commit_green(repo):
    repo.record_all()
    repo.sh("git", "branch", "weak", "main")
    repo.gh(ref="weak")
    assert publish(repo).returncode == 0
    assert repo.gh()["statuses"][-1][2] == "context=pr-gate/weak"


def test_a_pr_can_change_the_project_check_when_it_says_so(repo):
    adapter = repo.root / "sdlc.yml"
    adapter.write_text(adapter.read_text().replace("test -f app.py", "test -s app.py"))
    from psf.sdlc import install
    assert not install(repo.root).problems
    repo.sh("git", "commit", "-qam", "new check")
    repo.record_all()
    repo.gh()
    p = publish(repo)
    assert p.returncode == 1 and p.stdout.count("\n  - ") == 1 and "Check changed" in p.stdout
    repo.gh(body=BODY + "Check changed: -f to -s, an empty app is broken too.\n")
    assert publish(repo).returncode == 0


def test_a_failed_rerun_that_leaves_files_behind_replaces_the_pass(repo):
    config = repo.root / "scripts/pr-gate/config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "check": ["touch junk; test -f ../go"]}))
    repo.sh("git", "commit", "-qam", "x")
    (repo.tmp / "go").write_text("")
    repo.gate("run-check")
    (repo.root / "junk").unlink()
    (repo.tmp / "go").unlink()
    assert repo.gate("run-check").returncode == 1
    (repo.root / "junk").unlink()
    assert "check: verdict is FAIL" in repo.hook("gh pr create").stderr


def test_a_deleted_test_is_not_a_test(repo):
    repo.record_all()
    repo.gh(removed=["tests/test_app.py"])
    p = publish(repo)
    assert p.returncode == 1 and "no test file changed" in p.stdout


def test_an_unusable_pass_does_not_replace_a_good_result(repo):
    repo.record_all()
    who = ["--builder", "author", "--provider", "claude", "--evidence", str(repo.tmp / "evidence")]
    p = repo.gate("record", "code-review", "--verdict", "PASS", "--important", "0", "--reviewer", "Author", *who)
    assert p.returncode == 1 and "not recorded" in p.stderr and "recorded code-review PASS" not in p.stdout
    assert repo.hook("gh pr create").returncode == 0
    assert repo.gate("record", "code-review", "--verdict", "PASS", "--important", "2", "--reviewer", "r", *who).returncode == 1
    assert repo.hook("gh pr create").returncode == 2                      # open findings do replace it
    p = repo.gate("record", "verify", "--verdict", "PASS", "--surface", "phone", "--flow", "x", "--reviewer", "r", *who)
    assert "unknown surface phone" in p.stderr


def test_the_hook_waives_the_flow_check_only_for_docs(repo):
    repo.sh("git", "update-ref", "refs/remotes/origin/main", "main")
    repo.sh("git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    repo.record_all()
    where = Path(repo.sh("git", "rev-parse", "--path-format=absolute", "--git-path", "pr-gate"))
    (where / repo.sh("git", "rev-parse", "HEAD") / "verify.json").unlink()
    assert "verify: not recorded" in repo.hook("gh pr create --label size:tiny").stderr
    repo.sh("git", "switch", "-qc", "docs", "main")
    (repo.root / "README.md").write_text("hi\n")
    (repo.root / "app.py").write_text("")
    repo.sh("git", "add", "README.md")
    repo.sh("git", "commit", "-qm", "docs")
    p = repo.hook("gh pr create --label size:tiny")
    assert p.returncode == 2 and "verify" not in p.stderr
    repo.sh("git", "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
    assert "verify" not in repo.hook("gh pr create --label size:tiny").stderr


def test_the_hook_leaves_other_repos_alone(repo):
    other = repo.tmp / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=other, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x"],
                   cwd=other, check=True)
    assert repo.hook(f"cd {other} && gh pr create").returncode == 0
    plain = repo.tmp / "plain"
    plain.mkdir()
    assert repo.hook("gh pr create -R a/b", cwd=plain).returncode == 0
    for target in ('"$WT"', "$CLAUDE_PROJECT_DIR", "/no/such/folder"):
        assert repo.hook(f"cd {target} && gh pr create --fill").returncode == 2, target
    repo.sh("git", "rm", "-q", "scripts/pr-gate/config.json")
    assert repo.hook("gh pr create").returncode == 2                      # removing the config here is no way out


def test_the_hook_says_what_to_do_about_a_folder_it_cannot_read(repo):
    p = repo.hook('cd "$WT" && gh pr create')
    assert p.returncode == 2 and "write the folder out" in p.stderr


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("change", ["none", "edit", "delete", "dead link"])
def test_changes_hidden_from_git_stop_a_result(repo, flag, change):
    name = "app.py" if (repo.root / "app.py").exists() else repo.sh("git", "ls-files").splitlines()[-1]
    path, before = repo.root / name, (repo.root / name).read_bytes()
    repo.sh("git", "update-index", flag, name)
    if change == "edit":
        path.write_text("other")
    elif change != "none":
        path.unlink()
        if change == "dead link":
            path.symlink_to("nowhere")
    p = repo.gate("run-check")
    assert p.returncode != 0 and name in p.stderr and "hidden" in p.stderr
    path.unlink(missing_ok=True)
    path.write_bytes(before)
    repo.sh("git", "update-index", flag.replace("--", "--no-"), name)
    assert repo.gate("run-check").returncode == 0


def test_the_hook_does_not_guess_a_computed_folder(repo):
    repo.record_all()
    assert repo.hook("gh pr create").returncode == 0
    for target in ("$(echo /other)", "`echo /other`", '"$(echo /a && echo /b)"', "~/x$Y"):
        p = repo.hook(f"cd {target} && gh pr create")
        assert p.returncode == 2 and "write the folder out" in p.stderr, target
    for name in ("a$b", "it's", "two words"):
        (repo.root / name).mkdir()
    for command in ("cd 'a$b' && gh pr create", 'gh pr create --title "$T"', f'cd {repo.root}\ngh pr create --title "$T"',
                    f'cd {repo.root}\ngh pr create --body "$(cat <<\'EOF\'\nx\nEOF\n)"', f'cd {repo.root} || exit 1\ngh pr create --body "$B"',
                    "cd \"it's\" && gh pr create --title 'pay $5'", "cd two\\ words; gh pr create", "cd -- 'two words' && gh pr create",
                    f"cd {repo.root} 2>/dev/null && gh pr create"):
        p = repo.hook(command)
        assert p.returncode == 0, (command, p.stderr)
    for command in ("cd /no/such/folder\ngh pr create", "cd 'a'$B && gh pr create", 'cd "a"/b && gh pr create'):
        assert repo.hook(command).returncode == 2, command
    # a `cd` on its own line counts: here the other checkout has no results yet
    repo.sh("git", "worktree", "add", "-q", "--detach", str(repo.tmp / "tree"), "HEAD~1")
    assert repo.hook(f"cd {repo.tmp / 'tree'}\ngh pr create").returncode == 2


def move(repo, branch="main"):
    """One more commit on a branch that is not checked out, as when another PR is merged."""
    new = repo.sh("git", "commit-tree", f"{branch}^{{tree}}", "-p", branch, "-m", "another PR")
    repo.sh("git", "update-ref", f"refs/heads/{branch}", new)


def test_a_green_pr_fails_once_its_base_moves_on(repo):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    move(repo)
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == 1 and "1 commit behind `main`" in p.stdout
    assert p.stdout.count("  - ") == 1 and repo.gh()["statuses"][-1][1] == "state=failure"
    move(repo)
    assert "2 commits behind `main`" in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout
    repo.sh("git", "merge", "-q", "--no-edit", "main")
    repo.gh(head=repo.sh("git", "rev-parse", "HEAD"))
    assert "behind" not in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout       # current again; the new commit needs new receipts


def test_a_pr_is_compared_with_its_own_base(repo):
    repo.sh("git", "branch", "release/1.0", "main")
    move(repo)
    repo.gh(ref="release/1.0")
    assert "behind" not in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout
    move(repo, "release/1.0")
    assert "1 commit behind `release/1.0`" in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout


@pytest.mark.parametrize("files, stops", [(["README.md", "docs/a.md"], False), (["README.md", "app.py"], True), (["AGENTS.md"], True)])
def test_only_a_docs_pr_may_be_behind(repo, files, stops):
    move(repo)
    repo.gh(files=files)
    assert ("behind `main`" in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout) is stops


def test_the_gate_stops_when_github_cannot_say_how_far_behind(repo):
    repo.gh(ref="gone")
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == g.CANNOT_JUDGE and repo.gh()["statuses"][-1][1] == "state=error"


def test_a_base_branch_may_have_an_odd_name(repo):
    repo.sh("git", "branch", "rel/50%25#1", "main")
    move(repo, "rel/50%25#1")
    repo.gh(ref="rel/50%25#1")
    assert "1 commit behind `rel/50%25#1`" in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout


def test_code_renamed_to_a_doc_is_not_a_docs_pr(repo):
    move(repo)
    repo.gh(files=["docs/a.md"], renamed={"docs/a.md": "app.py"})
    assert "behind `main`" in repo.gate("gate", "--pr", "7", "--repo", "o/r").stdout


def base_moves_while_the_comments_are_read():
    script = Path(os.environ["PATH"].split(os.pathsep)[0]) / "gh"
    script.write_text(script.read_text().replace('if "/comments" in path: ', """if "/comments" in path:
    new = subprocess.run(["git", "commit-tree", "main^{tree}", "-p", "main", "-m", "x"], capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "update-ref", "refs/heads/main", new], check=True)
    """))


def test_a_base_that_moves_while_judging_stops_the_gate(repo):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    base_moves_while_the_comments_are_read()
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == g.CANNOT_JUDGE and "moved while judging" in p.stderr
    assert repo.gh()["statuses"][-1][1] == "state=error"


def test_a_docs_pr_does_not_stop_when_the_base_moves_while_judging(repo):
    move(repo)
    repo.gh(files=["README.md"])
    base_moves_while_the_comments_are_read()
    p = repo.gate("gate", "--pr", "7", "--repo", "o/r", "--status")
    assert p.returncode == 1 and "moved while judging" not in p.stderr
    assert repo.gh()["statuses"][-1][1] == "state=failure"                  # judged: the receipts are missing


def fail_when(word):
    script = Path(os.environ["PATH"].split(os.pathsep)[0]) / "gh"
    lines = script.read_text().split("\n", 1)
    script.write_text(f"{lines[0]}\nimport sys\nif ' '.join(sys.argv[1:]).startswith({word!r}): sys.exit('HTTP 502')\n{lines[1]}")


def test_publish_that_cannot_post_a_result_does_not_leave_the_old_green(repo):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    p = repo.gate("record", "code-review", "--verdict", "FAIL", "--important", "1", "--reviewer", "a", "--builder", "b",
                  "--provider", "c", "--evidence", str(repo.root / "app.py"))
    assert p.returncode == 1
    fail_when("pr comment")
    p = publish(repo)
    assert p.returncode == g.CANNOT_JUDGE and repo.gh()["statuses"][-1][1] == "state=error"


@pytest.mark.parametrize("damage,said", [
    (lambda f: f.write_text("{"), "could not judge: unreadable check record; make it again"),
    (lambda f: f.write_text("[]"), "could not judge: the check record is for something else; make it again"),
    (lambda f: (f.unlink(), f.mkdir()), "could not judge; the output of the gate says why")])          # the error names a local path
def test_publish_with_an_unreadable_record_does_not_leave_the_old_green(repo, damage, said):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    damage(Path(repo.sh("git", "rev-parse", "--absolute-git-dir"), "pr-gate", repo.sh("git", "rev-parse", "HEAD"), "check.json"))
    assert publish(repo).returncode == g.CANNOT_JUDGE
    assert repo.gh()["statuses"][-1][1] == "state=error"
    assert f"description={said}" in repo.gh()["statuses"][-1]


@pytest.mark.parametrize("why,shown", [
    ("fatal: not a git repository: /Users/ann lee/x", False), ("cannot open '/home/ann/x'", False), ("C:\\Users\\ann\\x", False), ("see ~/x", False),
    ("failed: error:/Users/ann/x", False), ("C:/Users/ann/x", False), ("file:///Users/ann/x", False), ("cannot open /.ann/x", False),
    ("see https://github.com/o/r then /Users/ann", False), ("see https://github.com/o/r,/Users/ann", False), ("gh api repos/o/r/contents/.github/x.yml?ref=a failed: HTTP 502", True),
    ("gh api repos/o/r/pulls/7 failed: HTTP 502 (https://api.github.com/repos/o/r)", True), ("the PR's head or base moved while judging", True)])
def test_a_public_status_never_names_a_local_path(why, shown):
    assert g.public_reason(g.GateError(why)) == (f"could not judge: {why}" if shown else "could not judge; the output of the gate says why")


def test_publish_from_another_commit_leaves_the_status_alone(repo):
    repo.record_all()
    repo.gh()
    assert publish(repo).returncode == 0
    repo.sh("git", "commit", "-q", "--allow-empty", "-m", "not pushed")
    p = publish(repo)
    assert p.returncode == g.CANNOT_JUDGE and "this checkout is" in p.stderr
    assert repo.gh()["statuses"][-1][1] == "state=success"
    fail_when("api repos/o/r/pulls/7/files")                                 # also when it cannot read all of the PR
    p = publish(repo)
    assert p.returncode == g.CANNOT_JUDGE and "HTTP 502" in p.stderr
    assert repo.gh()["statuses"][-1][1] == "state=success"


def test_the_hook_compares_a_docs_change_with_the_configured_remote(repo):
    """Two remotes: `origin` is another project, the PR goes to `deploy`."""
    from psf.sdlc import install

    repo.sh("git", "switch", "-q", "main")
    adapter = repo.root / "sdlc.yml"
    adapter.write_text(adapter.read_text() + "remote: deploy\n")
    assert not install(repo.root).problems
    repo.sh("git", "commit", "-qam", "remote")
    repo.sh("git", "update-ref", "refs/remotes/origin/main", repo.sh("git", "rev-parse", "main~1"))
    repo.sh("git", "switch", "-qc", "docs-change")
    (repo.root / "README.md").write_text("hi\n")
    repo.sh("git", "add", "-A")
    repo.sh("git", "commit", "-qm", "docs")
    assert "verify: not recorded" in repo.hook("gh pr create --label size:tiny").stderr      # `deploy` was never fetched: ask for more
    repo.sh("git", "update-ref", "refs/remotes/deploy/main", repo.sh("git", "rev-parse", "main"))
    p = repo.hook("gh pr create --label size:tiny")
    assert p.returncode == 2 and "verify" not in p.stderr and "check: not recorded" in p.stderr


@pytest.mark.parametrize("remote", ["", 3, "-x", "a b", ["origin"]])
def test_a_bad_remote_in_the_config_stops_the_gate(remote):
    with pytest.raises(g.GateError):
        g.valid_config({**cfg("python"), "remote": remote})


@pytest.mark.parametrize("url,name", [
    ("https://github.com/o/r.git", "o/r"), ("https://github.com/o/r", "o/r"), ("https://github.com/o/r/", "o/r"), ("git@github.com:o/my.app.git", "o/my.app"),
    ("work-alias:o/r.git", "o/r"), ("ssh://git@github.com:22/o/r.git", "o/r"), ("https://me:secret@github.com/o/r.git", "o/r"),
    ("/srv/git/o/r.git", ""), ("../o/r", ""), ("file:///srv/o/r.git", ""), ("https://gitlab.com/group/sub/r.git", ""), ("https://github.com/r", "")])
def test_the_repo_name_comes_from_the_url_of_the_remote(url, name):
    from psf.github import repo_from_url

    assert g.repo_from_url(url) == repo_from_url(url) == name


def two_remotes(repo, url="git@github.com:o/r.git"):
    path = repo.root / "scripts/pr-gate/config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "remote": "deploy"}))
    repo.sh("git", "commit", "-qam", "remote")
    repo.sh("git", "remote", "add", "origin", "git@github.com:someone/else.git")
    if url:
        repo.sh("git", "remote", "add", "deploy", url)


def test_without_repo_the_gate_judges_the_pr_of_the_configured_remote(repo):
    """`gh repo view` would name the other project; the fake gh does not answer it."""
    two_remotes(repo)
    repo.record_all()
    repo.gh()
    assert repo.gate("publish", "--pr", "7").returncode == 0
    p = repo.gate("gate", "--pr", "7", "--status")
    assert p.returncode == 0, p.stdout + p.stderr
    assert [s[1] for s in repo.gh()["statuses"]] == ["state=success"] * 2
    fail_when("api repos/o/r/")                                           # so every question went to that repo
    assert "HTTP 502" in repo.gate("gate", "--pr", "7").stderr


@pytest.mark.parametrize("url", ["", "/srv/git/o/r.git", "https://me:secret@example.com/a/b/c.git"])
def test_a_remote_without_a_clear_repo_stops_the_gate(repo, url):
    two_remotes(repo, url)
    repo.gh()
    p = repo.gate("gate", "--pr", "7", "--status")
    assert p.returncode == g.CANNOT_JUDGE and "secret" not in p.stderr
    assert "pass --repo" in p.stderr and "`deploy`" in p.stderr
    assert not repo.gh()["statuses"]
    assert repo.gate("gate", "--pr", "7", "--repo", "o/r").returncode == 1        # the name given by hand still works


def test_the_older_gate_on_the_default_branch_is_told_the_repo(repo):
    """On the PR that upgrades the template: the old gate would ask `gh repo view`, which names the other project."""
    gate = repo.root / "scripts/pr-gate/pr_gate.py"
    new = gate.read_text()
    repo.sh("git", "switch", "-q", "main")
    old = new.replace('if remote == "origin":', "if True:")
    assert old != new
    gate.write_text(old)
    repo.sh("git", "commit", "-qam", "older gate")
    repo.sh("git", "switch", "-q", "change")
    repo.sh("git", "merge", "-q", "main")
    gate.write_text(new)
    two_remotes(repo)
    repo.gh()
    p = repo.gate("gate", "--pr", "7", "--status")
    assert p.returncode == 1 and "judging with the gate from `main`" in p.stdout, p.stdout + p.stderr
    assert repo.gh()["statuses"][-1][1] == "state=failure"


@pytest.mark.parametrize("setting", ["", "remote: deploy\n"])
def test_a_broken_config_does_not_leave_the_old_green(repo, setting):
    repo.gh()
    two_remotes(repo)
    with (repo.root / "sdlc.yml").open("a") as f:
        f.write(setting)
    (repo.root / "scripts/pr-gate/config.json").write_text("{")
    repo.sh("git", "commit", "-qam", "broken")
    repo.gh(head=repo.sh("git", "rev-parse", "HEAD"))
    script = Path(os.environ["PATH"].split(os.pathsep)[0]) / "gh"
    lines = script.read_text().split("\n", 1)
    script.write_text(f"{lines[0]}\nimport sys\nif sys.argv[1:3] == ['repo', 'view']: print('other/project'); sys.exit()\n{lines[1]}")
    p = repo.gate("gate", "--pr", "7", "--status")
    assert p.returncode == g.CANNOT_JUDGE
    assert repo.gh()["statuses"][-1][1] == "state=error"
    fail_when("api repos/o/r/")                                           # which project it asked
    assert ("HTTP 502" in repo.gate("gate", "--pr", "7").stderr) == bool(setting)
