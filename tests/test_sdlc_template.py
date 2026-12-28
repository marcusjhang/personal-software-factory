"""Installing the shared SDLC template, and finding drift afterwards."""

import json
import subprocess

import pytest

from psf import sdlc
from psf.adapter import AdapterError, parse_adapter, starter
from psf.cli import main


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "sdlc.yml").write_text(starter("demo", "web", ["pnpm check"], "local"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def errors(root):
    return [f"{f.path} {f.message}" for f in sdlc.doctor(root) if f.level == "error"]


def ok(root, **kw):
    plan = sdlc.install(root, **kw)
    assert not plan.problems, plan.problems
    return plan


def test_a_fresh_install_is_healthy_and_repeating_it_changes_nothing(root):
    ok(root)
    assert errors(root) == []
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    plan = ok(root)
    assert {a for a, _ in plan.actions} == {"unchanged"}
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_the_repos_own_text_and_settings_survive(root):
    (root / "AGENTS.md").write_text("# Mine\n\nHouse rules.\n")
    (root / ".claude").mkdir()
    (root / ".claude/settings.json").write_text(json.dumps({"permissions": {"deny": ["x"]}, "hooks": {
        "PreToolUse": [{"matcher": "Edit", "hooks": []}], "Stop": []}}))
    ok(root)
    agents = (root / "AGENTS.md").read_text()
    assert agents.startswith("# Mine\n\nHouse rules.\n") and "## Pull requests" in agents
    settings = json.loads((root / ".claude/settings.json").read_text())
    assert settings["permissions"] == {"deny": ["x"]} and "Stop" in settings["hooks"]
    assert len(settings["hooks"]["PreToolUse"]) == 2
    (root / "AGENTS.md").write_text(agents + "\nMore of mine.\n")
    ok(root)
    assert errors(root) == [] and "More of mine." in (root / "AGENTS.md").read_text()


@pytest.mark.parametrize("path,edit,message", [
    ("scripts/pr-gate/pr_gate.py", lambda t: t + "\n# hi\n", "template owns it"),
    ("scripts/pr-gate/config.json", lambda t: t.replace("pnpm check", "true"), "template owns it"),
    ("AGENTS.md", lambda t: t.replace("Work test first", "Work"), "inside the psf block"),
    ("AGENTS.md", lambda t: t.replace(sdlc.END, ""), "damaged"),
    ("AGENTS.md", lambda t: "# gone\n", "block is missing"),
    (".claude/settings.json", lambda t: "{}", "hook is missing"),
    (".claude/settings.json", lambda t: t.replace('"Bash"', '"Edit"'), "hook is missing"),
    (".claude/settings.json", lambda t: "[", "not valid JSON"),
    (".github/PULL_REQUEST_TEMPLATE.md", lambda t: "<<<<<<< a\n" + t, "conflict markers"),
    ("sdlc.yml", lambda t: t.replace("pnpm check", "true"), "changed since the last install"),
    ("sdlc.yml", lambda t: t.replace("kind: web", "kind: toaster"), "kind must be"),
])
def test_doctor_names_each_kind_of_drift(root, path, edit, message):
    ok(root)
    target = root / path
    target.write_text(edit(target.read_text()))
    found = errors(root)
    assert len(found) == 1 and path in found[0] and message in found[0], found
    assert main(["template", "doctor"]) == 1


def test_doctor_reports_missing_files_and_a_missing_or_broken_lock(root):
    assert "not installed" in errors(root)[0]
    ok(root)
    (root / "REVIEW.md").unlink()
    assert errors(root) == ["REVIEW.md is missing; run `psf template install`"]
    lock = json.loads((root / "sdlc.lock.json").read_text())
    for bad in ("{", "[]", json.dumps({**lock, "schema": "psf.sdlc-lock/v9"}),
                json.dumps({**lock, "files": {"../x": {"owner": "vendored", "sha256": "0"}}})):
        (root / "sdlc.lock.json").write_text(bad)
        assert len(errors(root)) == 1 and "sdlc.lock.json" in errors(root)[0]


def test_doctor_does_not_trust_an_edited_lock(root):
    ok(root)
    gate, path = root / "scripts/pr-gate/pr_gate.py", root / "sdlc.lock.json"
    lock = json.loads(path.read_text())
    gate.write_text("# neutered\n")
    lock["files"]["scripts/pr-gate/pr_gate.py"]["sha256"] = sdlc.sha("# neutered\n")
    path.write_text(json.dumps(lock))
    assert "is wrong about scripts/pr-gate/pr_gate.py" in errors(root)[0]
    gate.unlink()
    del lock["files"]["scripts/pr-gate/pr_gate.py"]
    path.write_text(json.dumps(lock))
    assert "is wrong about scripts/pr-gate/pr_gate.py" in errors(root)[0]


def test_doctor_does_not_call_an_unchecked_lock_healthy(root, capsys):
    ok(root)
    path = root / "sdlc.lock.json"
    path.write_text(path.read_text().replace('"template": "', '"template": "9.'))
    assert main(["template", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "healthy" not in out and "lock not checked" in out


def test_a_blocked_init_leaves_nothing_behind(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/PULL_REQUEST_TEMPLATE.md").write_text("## Summary\n")
    args = ["template", "init", "--kind", "python", "--check", "true", "--project", "demo"]
    assert main(args) == 1 and "added" not in capsys.readouterr().out
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", ".github"]
    (tmp_path / "sdlc.lock.json").write_text("{")
    assert main([*args, "--keep-mine"]) == 2 and not (tmp_path / "sdlc.yml").exists()
    (tmp_path / "sdlc.lock.json").unlink()
    assert main([*args, "--keep-mine"]) == 0 and main(["template", "doctor"]) == 0
    assert "lacks headings the pr-gate requires: Why" in capsys.readouterr().out


def test_an_install_that_would_lose_work_writes_nothing(root):
    (root / ".github").mkdir()
    (root / ".github/PULL_REQUEST_TEMPLATE.md").write_text("our own template\n")
    before = sorted(root.rglob("*"))
    plan = sdlc.install(root)
    assert plan.problems and sorted(root.rglob("*")) == before
    ok(root, keep_mine=True)
    assert (root / ".github/PULL_REQUEST_TEMPLATE.md").read_text() == "our own template\n"
    assert errors(root) == []
    ok(root)                                             # kept once, not asked again
    ok(root, force=True)
    assert "## Blast Radius" in (root / ".github/PULL_REQUEST_TEMPLATE.md").read_text()


def test_a_failed_write_puts_everything_back(root, monkeypatch):
    (root / "AGENTS.md").write_text("mine\n")
    real = type(root).write_bytes

    def write(self, data):
        if self.name == "SDLC.md":
            raise OSError("disk full")
        return real(self, data)

    monkeypatch.setattr(type(root), "write_bytes", write)
    with pytest.raises(sdlc.TemplateError, match="disk full"):
        sdlc.install(root)
    assert (root / "AGENTS.md").read_text() == "mine\n"
    assert not (root / "sdlc.lock.json").exists() and not (root / "scripts/pr-gate/pr_gate.py").exists()


def test_an_upgrade_merges_the_pr_template_and_replaces_the_gate(root, monkeypatch):
    ok(root)
    template = root / ".github/PULL_REQUEST_TEMPLATE.md"
    template.write_text(template.read_text() + "\n<!-- our reminder -->\n")
    real = sdlc._template
    monkeypatch.setattr(sdlc, "_template", lambda name: {
        "pr_gate.py": real(name) + "# v2\n",
        "PULL_REQUEST_TEMPLATE.md": real(name).replace("Fixes #\n", "Closes #\n")}.get(name, real(name))
        if name in ("pr_gate.py", "PULL_REQUEST_TEMPLATE.md") else real(name))
    ok(root)
    assert "Closes #" in template.read_text() and "our reminder" in template.read_text()
    assert (root / "scripts/pr-gate/pr_gate.py").read_text().endswith("# v2\n")
    assert errors(root) == []


def test_switching_the_runner_adds_and_removes_the_workflow(root):
    ok(root)
    workflow, adapter = root / ".github/workflows/pr-gate.yml", root / "sdlc.yml"
    assert not workflow.exists()
    adapter.write_text(adapter.read_text().replace("runner: local", "runner: actions"))
    ok(root)
    assert workflow.exists()
    adapter.write_text(adapter.read_text().replace("runner: actions", "runner: local"))
    ok(root)
    assert not workflow.exists() and errors(root) == []


def test_the_workflow_never_checks_out_or_runs_pr_code():
    import yaml

    job = yaml.safe_load(sdlc._template("pr-gate.yml"))
    assert "pull_request_target" in job[True]                  # YAML reads `on` as true
    assert job["permissions"]["contents"] == "read"
    steps = job["jobs"]["judge"]["steps"]
    assert [s["with"]["ref"] for s in steps if "uses" in s] == ["${{ github.event.repository.default_branch }}"]
    assert all("${{" not in s.get("run", "") for s in steps)   # no PR text reaches the shell


def test_a_link_out_of_the_repo_is_refused(root, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "AGENTS.md"
    outside.write_text("theirs\n")
    (root / "AGENTS.md").symlink_to(outside)
    assert any("leaves the repo" in p for p in sdlc.install(root).problems)
    assert outside.read_text() == "theirs\n"


@pytest.mark.parametrize("text", [
    "", "[]", "schema: psf.adapter/v2", "schema: psf.adapter/v1\nproject: A b\nkind: web\ncheck: [x]",
    "schema: psf.adapter/v1\nproject: a\nkind: web", "schema: psf.adapter/v1\nproject: a\nkind: web\ncheck: x",
    "schema: psf.adapter/v1\nproject: a\nkind: web\ncheck: [x]\ntypo: 1",
    "schema: psf.adapter/v1\nproject: a\nkind: web\ncheck: [x]\nverify: {screenshots: maybe}", "a: [",
])
def test_bad_adapters_are_refused(text):
    with pytest.raises(AdapterError):
        parse_adapter(text)


def test_cli_init_install_doctor(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    args = ["template", "init", "--kind", "mac-app", "--check", 'swift test --filter "A: b"', "--project", "demo"]
    assert main(args) == 2 and not (tmp_path / "sdlc.yml").exists()      # not a git repo
    (tmp_path / ".git").mkdir()
    assert main(args) == 0
    assert main(["template", "doctor", "--json"]) == 0
    assert "not a web page" not in capsys.readouterr().out
    assert "--surface app" in (tmp_path / "docs/SDLC.md").read_text()
    assert "phone" not in (tmp_path / "docs/SDLC.md").read_text()
    assert main(args) == 2                                                # sdlc.yml exists
    (tmp_path / "REVIEW.md").unlink()
    assert main(["template", "install", "--dry-run"]) == 0 and not (tmp_path / "REVIEW.md").exists()
    assert main(["template", "install"]) == 0 and main(["template", "doctor"]) == 0


def test_psf_init_ignores_its_runtime_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gitignore").write_text("node_modules")
    assert main(["init", "--mode", "hitl", "--feedback", "hint"]) == 0
    assert (tmp_path / ".gitignore").read_text() == "node_modules\n.psf/\n"
    assert main(["init", "--mode", "hitl", "--feedback", "hint", "--force"]) == 0
    assert (tmp_path / ".gitignore").read_text().count(".psf/") == 1


def test_psf_uses_its_own_current_template():
    repo = sdlc.TEMPLATE.parents[2]
    assert errors(repo) == []
    plan = sdlc.plan_install(repo)
    assert plan.problems == [] and {a for a, _ in plan.actions} == {"unchanged"}, "run `psf template install`"


def test_a_seeded_skill_belongs_to_the_repo_but_must_exist(root):
    ok(root)
    skill = root / ".claude/skills/verify-demo/SKILL.md"
    assert "390" in skill.read_text() and "`<surface>-<flow>.png`" in skill.read_text()
    skill.write_text("mine\n")
    ok(root, force=True)
    assert skill.read_text() == "mine\n" and errors(root) == []
    skill.unlink()
    assert any("verify-demo" in e for e in errors(root))
    ok(root)
    assert skill.exists()


@pytest.mark.parametrize("kind", ["web", "mac-app", "ios-app", "python", "newsletter", "library"])
def test_every_kind_gets_complete_skills(kind):
    items = sdlc.render(parse_adapter(starter("demo", kind, ["check"], "local")))
    skills = [i.text for i in items if i.path.endswith("SKILL.md")]
    assert len(skills) == 2 and all(t.startswith("---\nname: ") for t in skills)
    assert not [i.path for i in items if "@@" in i.text]
    assert "## 2. Run it" in skills[1] or "## 2. Run it" in skills[0]


def test_remove_gives_the_repo_back_as_it_was(root):
    (root / "AGENTS.md").write_text("# Mine\n\nHouse rules.\n\n## After\n\nMore.\n")
    (root / ".claude").mkdir()
    own = json.dumps({"hooks": {"Stop": [], "PreToolUse": [{"matcher": "Edit", "hooks": []}]}}, indent=2) + "\n"
    (root / ".claude/settings.json").write_text(own)
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file() and p.name != "sdlc.yml"}
    ok(root)
    sdlc.remove(root)
    after = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    skill = next(p for p in after if p.name == "SKILL.md")
    assert "verify-demo" in str(skill) and after.pop(skill)
    assert after == before
    with pytest.raises(sdlc.TemplateError):
        sdlc.remove(root)


def test_remove_keeps_a_file_the_repo_edited(root):
    ok(root)
    path = root / ".github/PULL_REQUEST_TEMPLATE.md"
    path.write_text(path.read_text() + "\n## Ours\n")
    gate = root / "scripts/pr-gate/pr_gate.py"
    gate.write_text(gate.read_text() + "# ours\n")
    plan = sdlc.remove(root)
    assert path.exists() and gate.exists() and not (root / "sdlc.lock.json").exists()
    assert ("kept", "scripts/pr-gate/pr_gate.py") in plan.actions


def test_cli_remove_dry_run_writes_nothing(root, capsys):
    ok(root)
    before = sorted(p for p in root.rglob("*"))
    assert main(["template", "remove", "--dry-run"]) == 0
    assert "nothing removed yet" in capsys.readouterr().out and before == sorted(p for p in root.rglob("*"))
    assert main(["template", "remove"]) == 0
    assert not (root / "sdlc.yml").exists() and not (root / "AGENTS.md").exists()


def test_a_claude_md_that_hides_the_rules_is_an_error(root, capsys):
    (root / "CLAUDE.md").write_text("# Mine\n")
    assert main(["template", "install"]) == 0
    assert "hides AGENTS.md" in capsys.readouterr().out
    assert any("hides AGENTS.md" in e for e in errors(root))
    (root / "CLAUDE.md").write_text("# Mine\n@AGENTS.md\n")
    assert errors(root) == []
    (root / "CLAUDE.md").unlink()
    (root / "CLAUDE.md").symlink_to("AGENTS.md")
    assert errors(root) == []


def test_remove_keeps_text_added_inside_a_block(root):
    ok(root)
    path = root / "AGENTS.md"
    path.write_text(path.read_text().replace(sdlc.END, "- Our house rule.\n" + sdlc.END))
    assert ("kept", "AGENTS.md") in sdlc.remove(root).actions
    assert "Our house rule." in path.read_text()


def test_the_tiny_path_in_the_skill_still_runs_the_checks(root):
    ok(root)
    text = (root / ".claude/skills/ship-change/SKILL.md").read_text()
    assert "then do step 4" in text and "--label size:tiny" in text


@pytest.mark.parametrize("rel,text,hidden", [
    (".claude/CLAUDE.md", "@AGENTS.md\n", True), (".claude/CLAUDE.md", "@../AGENTS.md\n", False),
    ("CLAUDE.md", "@../AGENTS.md\n", True), ("CLAUDE.md", "See @./AGENTS.md.\n", False),
    ("CLAUDE.md", "```\n@AGENTS.md\n```\n", True), ("CLAUDE.md", "use `@AGENTS.md`\n", True),
])
def test_imports_resolve_from_their_own_file(root, rel, text, hidden):
    (root / ".claude").mkdir(exist_ok=True)
    (root / rel).write_text(text)
    (root / "CLAUDE.local.md").write_text("@AGENTS.md\n")
    ok(root)
    message = sdlc.unread_rules(root)
    assert bool(message) is hidden
    if hidden:      # following the advice must fix it
        (root / rel).write_text(text + "\n" + message.split("`")[1] + "\n")
        assert sdlc.unread_rules(root) is None


def test_imports_are_followed_through_other_files(root):
    ok(root)
    (root / "CLAUDE.md").write_text("@notes/a.md\n")
    (root / "notes").mkdir()
    (root / "notes/a.md").write_text("@b.md\n@a.md\n@missing.md\n@/\n")      # a loop and dead links are harmless
    (root / "notes/b.md").write_text("nothing\n")
    assert sdlc.unread_rules(root)
    (root / "notes/b.md").write_text("@../AGENTS.md\n")
    assert sdlc.unread_rules(root) is None


@pytest.mark.parametrize("name", ["123", "yes", "null", "1e5", "2026-12-28"])
def test_a_project_name_that_looks_like_other_yaml_stays_text(name):
    assert parse_adapter(starter(name, "web", ["true"], "local")).project == name


def test_doctor_works_from_a_subfolder(tmp_path, monkeypatch, capsys):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    (tmp_path / "sdlc.yml").write_text(starter("demo", "web", ["true"], "local"))
    ok(tmp_path)
    (tmp_path / "src").mkdir()
    monkeypatch.chdir(tmp_path / "src")
    assert main(["template", "doctor"]) == 0 and "healthy" in capsys.readouterr().out
    assert main(["template", "install"]) == 2


@pytest.mark.parametrize("own", ['{\n    "model": "x",\n    "hooks": {}\n}', '{\n\t"model": "x"\n}\n', '{"model": "x"}\n'])
def test_install_and_remove_keep_the_layout_of_the_settings(root, own):
    (root / ".claude").mkdir()
    path = root / ".claude/settings.json"
    path.write_text(own)
    ok(root)
    sdlc.remove(root)
    assert path.read_text() == own.replace(',\n    "hooks": {}', "")


def test_files_that_all_import_each_other_are_read_once(root, monkeypatch):
    ok(root)
    names = [f"n{i}.md" for i in range(40)]
    for name in ["CLAUDE.md", *names]:
        (root / name).write_text("".join(f"@{n}\n" for n in names) + "@loop\n")
    (root / "loop").symlink_to("pool")
    (root / "pool").symlink_to("loop")
    reads, real = [], type(root).read_text
    monkeypatch.setattr(type(root), "read_text", lambda self, *a, **k: reads.append(self.name) or real(self, *a, **k))
    assert sdlc._imports(root / "CLAUDE.md", root / "AGENTS.md") is False
    assert len(reads) <= 42


# --- folders whose names differ only in case ----------------------------------------------------------------------

@pytest.fixture
def capitals(root):
    """A repo with Scripts/ and Docs/, as many Mac projects have."""
    (root / ".git").rmdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, check=True,
                                    capture_output=True, text=True).stdout
    git("init", "-q", "-b", "main")
    for name in ("Scripts/build.sh", "Docs/notes.md"):
        (root / name).parent.mkdir()
        (root / name).write_text("mine\n")
    if not (root / "scripts").exists():
        pytest.skip("this disk tells Scripts and scripts apart, so nothing can clash")
    git("add", "-A")
    git("commit", "-qm", "base")
    return root, git


def fix_from(text):
    return next(line.strip() for line in text.splitlines() if line.strip().startswith("git "))


@pytest.mark.parametrize("added_first", [False, True])
def test_install_says_how_to_track_the_gate_in_a_repo_with_a_scripts_folder(capitals, capsys, added_first):
    root, git = capitals
    (root / "sdlc.yml").unlink()
    assert main(["template", "init", "--kind", "mac-app", "--project", "demo", "--check", "true"]) == 0
    text = capsys.readouterr().out
    assert "Scripts" in text
    if added_first:
        git("add", "-A")
        assert "Scripts/pr-gate/pr_gate.py" in git("ls-files")
        assert any("scripts/pr-gate/pr_gate.py" in e for e in errors(root))
        main(["template", "doctor"])
        text = capsys.readouterr().out
    subprocess.run(fix_from(text), shell=True, cwd=root, check=True)
    git("add", "-A")
    git("commit", "-qm", "gate")
    files = git("ls-files").splitlines()
    assert "scripts/pr-gate/pr_gate.py" in files and "docs/SDLC.md" in files and "Scripts/pr-gate/pr_gate.py" not in files
    assert "Scripts/build.sh" in files and "Docs/notes.md" in files
    assert errors(root) == [] and git("status", "--porcelain") == ""
    assert main(["template", "install"]) == 0 and "Scripts" not in capsys.readouterr().out


def recorded(git):
    return [f for f in git("ls-files").splitlines() if "pr_gate.py" in f]


def test_a_folder_renamed_only_on_disk_is_still_a_clash(capitals):
    """git keeps the spelling in its index, so `git add` would still record Scripts/pr-gate."""
    root, git = capitals
    (root / "Scripts").rename(root / "tmp")
    (root / "tmp").rename(root / "scripts")
    assert git("status", "--porcelain", "--", "scripts") == ""
    ok(root)
    found = [e for e in errors(root) if "ignorecase" in e]
    assert found
    git("add", "-A")
    assert recorded(git) == ["Scripts/pr-gate/pr_gate.py"]
    subprocess.run(fix_from("\n".join(errors(root))), shell=True, cwd=root, check=True)
    assert recorded(git) == ["scripts/pr-gate/pr_gate.py"] and errors(root) == []


def test_both_spellings_tracked_is_repaired_even_with_staged_edits(capitals):
    root, git = capitals
    ok(root)
    git("add", "-A")
    gate = "scripts/pr-gate/pr_gate.py"
    git("-c", "core.ignorecase=false", "update-index", "--add", "--", gate)
    assert len(recorded(git)) == 2
    (root / "sdlc.yml").write_text((root / "sdlc.yml").read_text() + "# edited\n")
    ok(root)
    subprocess.run(fix_from("\n".join(errors(root))), shell=True, cwd=root, check=True)
    assert recorded(git) == [gate] and errors(root) == []
    git("add", "-A")


def test_a_tracked_name_that_is_not_utf8_does_not_stop_the_template(capitals):
    root, git = capitals
    blob = git("hash-object", "-w", "Scripts/build.sh").strip()
    subprocess.run([b"git", b"update-index", b"--add", b"--cacheinfo", b"100644," + blob.encode() + b",caf\xe9.txt"], cwd=root, check=True)
    ok(root)
    assert any("ignorecase" in e for e in errors(root))


def test_the_rule_about_accounts_reaches_every_repo_and_upgrades(root):
    owners = {i.path: i.owner for i in sdlc.render(parse_adapter(starter("demo", "python", ["x"], "local"))) if "fewest rights" in i.text}
    assert owners and sdlc.SEEDED not in owners.values()


def test_an_upgrade_keeps_paths_that_were_tracked_by_hand(capitals):
    root, git = capitals
    ok(root)
    git("-c", "core.ignorecase=false", "update-index", "--add", "--", *[i.path for i in sdlc.render(parse_adapter((root / "sdlc.yml").read_text()))])
    git("add", "-A")
    git("commit", "-qm", "gate")
    gate, lock = root / "scripts/pr-gate/pr_gate.py", json.loads((root / sdlc.LOCK_REL).read_text())
    gate.write_text("# an older gate\n")
    lock["files"]["scripts/pr-gate/pr_gate.py"]["sha256"], lock["template"] = sdlc.sha("# an older gate\n"), "0.2.0"
    (root / sdlc.LOCK_REL).write_text(json.dumps(lock))
    git("commit", "-qam", "as 0.2.0")
    ok(root)
    git("add", "-A")
    changed = git("diff", "--cached", "--name-only").splitlines()
    assert sorted(changed) == ["scripts/pr-gate/pr_gate.py", sdlc.LOCK_REL] and errors(root) == []


def test_a_mac_app_with_web_parts_counts_their_tests_and_styles():
    from psf.adapter import KINDS
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate", sdlc.TEMPLATE / "files/pr_gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    mac = KINDS["mac-app"]
    assert gate.any_match(mac["tests"], "src/ui.test.ts") and gate.any_match(mac["tests"], "src/__tests__/ui.ts")
    assert gate.any_match(mac["tiny"], "src/app.css") and not gate.any_match(mac["tests"] + mac["tiny"], "src/ui.ts")


def test_the_steps_name_the_remote_that_gets_the_prs(root):
    def steps(extra=""):
        items = {i.path: i.text for i in sdlc.render(parse_adapter(starter("demo", "python", ["x"], "local") + extra))}
        assert not any("@@" in text for text in items.values())
        return items["docs/SDLC.md"] + items[".claude/skills/ship-change/SKILL.md"], json.loads(items["scripts/pr-gate/config.json"])

    text, config = steps()
    assert "git fetch -q origin main && git show origin/main:scripts" in text and "merge `origin/<base>`" in text
    assert "--repo" not in text and "remote" not in config                     # nothing changes for the usual repo
    assert steps("remote: origin\n") [0] == text
    text, config = steps("remote: deploy\n")
    assert "git fetch -q deploy main && git show deploy/main:scripts" in text and "merge `deploy/<base>`" in text
    assert "origin" not in text and config["remote"] == "deploy"
    for command in ("gh pr create --repo <owner/name>", "publish --repo <owner/name> --pr <n>", "gate --repo <owner/name> --pr <n> --status"):
        assert command in text, command
    assert text.count("gh label create size:tiny") == text.count("gh label create size:tiny --force --repo <owner/name>") == 1
    skill = text[text.index("name: ship-change"):]
    assert "gh pr create --repo <owner/name>" in skill and "publish --repo <owner/name> --pr <n>" in skill


@pytest.mark.parametrize("remote", ["-x", "a b", "a;b", "$(x)", "a..b", "3", "[origin]", "''", "a/"])
def test_a_remote_that_is_not_a_plain_name_is_refused(remote):
    with pytest.raises(AdapterError, match="remote must"):
        parse_adapter(starter("demo", "python", ["x"], "local") + f"remote: {remote}\n")
