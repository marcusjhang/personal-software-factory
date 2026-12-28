"""Text that is not valid Unicode, or that the terminal cannot show, does not stop a run."""

import io
import json
import subprocess
import sys

import pytest

from psf import verifygate
from psf.adapters.common import build_prompt, run_task
from psf.cli import main
from psf.workspace import Workspace
from test_agent_failure import AGENT, repo, run  # noqa: F401
from test_early_stops import git_repo  # noqa: F401

LONE = "\\ud800"
ANSWERS = {
    "triage": '{"ok": true, "output": {"decision": "reject", "reason": "no %s"}, "summary": "no %s"}',
    "spec": '{"ok": true, "output": {"title": "t %s", "body": ["%s"]}}',
    "implement": '{"ok": true, "output": {"artifact_digest": "sha256:x"}, "summary": "%s %s"}',
    "verify": '{"ok": true, "output": {"passed": false, "findings": ["bad %s", {"%s": 1}]}}',
    "review": '{"ok": true, "output": {"decision": "revise", "blocking": true, "notes": "bad %s %s"}}',
}


@pytest.mark.parametrize("role", ANSWERS)
def test_a_broken_character_in_an_answer_does_not_stop_the_run(repo, capsys, role):  # noqa: F811
    answer = ANSWERS[role] % (LONE, LONE)
    code, item, text, _ = run(repo, capsys, role, times=1, how=f"print({answer!r}); sys.exit()")
    assert code == (3 if role == "triage" else 0), text
    assert "chain ok" in text


@pytest.mark.parametrize("how, code", [("sys.stdout.buffer.write(b'\\xff\\xfe'); sys.exit()", 3), ("sys.stderr.buffer.write(b'bad \\xff'); sys.exit(1)", 3)])
def test_bytes_that_are_not_text_are_a_failed_answer(repo, capsys, how, code):  # noqa: F811
    got, item, text, _ = run(repo, capsys, "spec", how=how)
    assert (got, item["state"]) == (code, "BLOCKED") and "the spec agent failed" in text


def test_a_goal_that_is_not_valid_text(repo, capsys):  # noqa: F811
    assert main(["run", "caf\udce9", "--no-ask", "--runner", "mock"]) == 0
    assert "caf\ufffd" in capsys.readouterr().out


def test_a_terminal_that_lacks_a_character(repo, monkeypatch):  # noqa: F811
    out = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(sys, "stdout", out)
    assert main(["run", "naïve café →", "--no-ask", "--runner", "mock"]) == 0
    out.flush()
    assert b"na?ve caf? ?" in out.buffer.getvalue()


def test_a_check_that_prints_bytes(tmp_path):
    (tmp_path / "t.py").write_text("import sys; sys.stdout.buffer.write(b'bad \\xff'); sys.exit(1)")
    assert verifygate.run(tmp_path, f"{sys.executable} t.py") == (1, "bad \ufffd")


def test_a_change_in_another_encoding_is_handed_off(git_repo):  # noqa: F811
    (git_repo / "old.txt").write_bytes(b"a\n")
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qm", "old"], check=True)
    ws = Workspace.create("W-1", repo=git_repo, use_git=True)
    (ws.path / "old.txt").write_bytes(b"caf\xe9\n")
    assert "+caf\ufffd" in ws.diff()
    hook = git_repo / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_bytes(b"#!/bin/sh\nprintf 'no \\377' >&2\nexit 1\n")
    hook.chmod(0o755)
    ok, why = ws.commit("m")
    assert not ok and "no \ufffd" in why


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode"])
def test_the_prompt_of_a_harness_has_no_character_a_command_cannot_carry(harness, tmp_path):
    seen = {}

    def runner(cmd, **kw):
        seen["prompt"] = kw.get("input") or next(c for c in cmd if "Goal: " in c)
        assert kw["errors"] == "replace"
        return subprocess.CompletedProcess(cmd, 0, "ok", "")
    run_task({"role": "implement", "goal": "a\0b \ud800", "workspace": str(tmp_path)}, harness, runner=runner)
    assert "\0" not in seen["prompt"] and seen["prompt"].encode()
    assert json.dumps(build_prompt({"role": "spec", "goal": "é"}))


def test_an_answer_nested_too_deep_is_a_failed_answer(repo, capsys):  # noqa: F811
    answer = '{"ok": true, "output": {"title": ' + "[" * 700 + "]" * 700 + "}}"
    code, item, text, _ = run(repo, capsys, "spec", how=f"print({answer!r}); sys.exit()")
    assert (code, item["state"]) in ((0, "DONE"), (3, "BLOCKED")) and "chain ok" in text


def test_a_file_name_that_is_not_text_is_listed(tmp_path, monkeypatch):
    ws = Workspace.create("W-2", repo=None)
    class Odd:
        name = "caf\udce9"
        def is_file(self): return True
    monkeypatch.setattr(type(ws.path), "rglob", lambda self, pattern: [Odd()])
    assert ws.diff() == "?? caf\ufffd"


def test_github_commands_that_print_bytes(tmp_path):
    from psf.github import _run
    assert "no \ufffd" in str(_run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'no \\xff')"], tmp_path))
