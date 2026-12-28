"""A harness that ends well but says nothing has not done the step."""

import json
import os
import subprocess
import sys
import time

import pytest

from psf.adapters import common
from psf.cli import main


def answer(capsys, tmp_path, role, text, harness="claude", rc=0):
    def runner(cmd, **_):
        return subprocess.CompletedProcess(cmd, rc, json.dumps(text if isinstance(text, dict) else {"result": text}) if harness == "claude" else text, "")
    run_task = common.run_task
    common.run_task = lambda task, h, **kw: run_task(task, h, **kw, runner=runner)
    try:
        with pytest.raises(SystemExit):
            common.handle({"role": role, "goal": "g", "workspace": str(tmp_path)}, harness)
    finally:
        common.run_task = run_task
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("harness", ["claude", "opencode", "codex"])
@pytest.mark.parametrize("role", ["triage", "spec", "implement", "verify", "review"])
@pytest.mark.parametrize("text", ["", "  \n"])
def test_an_empty_answer_is_a_failure(capsys, tmp_path, role, text, harness):
    got = answer(capsys, tmp_path, role, text, harness)
    assert got["ok"] is False and "empty answer" in got["summary"]


@pytest.mark.parametrize("result", [{"type": "result", "subtype": "error"}, {"type": "result", "result": None}, {"result": None}])
def test_a_claude_report_without_a_result_is_an_empty_answer(capsys, tmp_path, result):
    got = answer(capsys, tmp_path, "implement", result)
    assert got["ok"] is False and "empty answer" in got["summary"]


@pytest.mark.parametrize("rc", [0, 1])
@pytest.mark.parametrize("role", ["spec", "implement", "review"])
def test_a_claude_report_without_a_result_keeps_its_error(capsys, tmp_path, role, rc):
    got = answer(capsys, tmp_path, role, {"type": "result", "is_error": True, "errors": ["529 overloaded"]}, rc=rc)
    assert got["ok"] is False and "529 overloaded" in got["summary"]


APPROVE = '{"decision": "approve", "notes": "ok", "blocking": false}'
REVISE = '{"decision": "revise", "notes": "loses data", "blocking": true}'


def lines(answer):
    return json.dumps(json.loads(answer), indent=1)


@pytest.mark.parametrize("text, want", [
    (APPROVE, "approve"),
    ("Looks right.\n\n" + APPROVE + "\n", "approve"),
    ("Looks right.\n```json\n" + lines(APPROVE) + "\n```\n", "approve"),
    ("Here is my verdict: `" + APPROVE + "`.", "approve"),
    ("Design decision: reject empty input early. The earlier verdict: revise is fixed.\n" + APPROVE, "approve"),
    ("It returns {id: 1} and {}.\n" + APPROVE, "approve"),
    ('{"decision": "approve", "notes": "POST /loans returns { decision: \'rejected\' } below 500"}', "approve"),
    (json.dumps({"decision": "approve", "notes": 'it rejects {"decision": "revise"} as it should'}), "approve"),
    ('{"decision": "Approved"}', "approve"),
    (lines(REVISE), "revise"),
    ("The bug is real.\n```json\n" + lines(REVISE) + "\n```", "revise"),
    ('{"decision": "revise", "notes": "line one\nline two"}', "revise"),
    ('{"decision": "changes requested", "notes": "n"}', "revise"),
    (APPROVE + "\nOn a second look:\n" + lines(REVISE), "revise"),
    (json.dumps({"decision": "revise", "examples": [{"decision": "approve"}]}, indent=1), "revise"),
    ('{"decision": "revise", "notes": "send {\\"decision\\": \\"approve\\"} only when it works"}', "revise")])
def test_the_decision_that_ends_a_review_counts(capsys, tmp_path, text, want):
    got = answer(capsys, tmp_path, "review", text)
    assert got["ok"] and got["output"]["decision"] == want


@pytest.mark.parametrize("text", [
    "This is wrong, do not merge.", '{"notes": "x"}', '{"decision": "maybe"}', '{"decision": ["approve"]}', '["approve"]',
    REVISE[:-1], "{'decision': 'revise'}", REVISE[:-1] + ",}",
    APPROVE + "\nWait, I was wrong. Do not merge.",
    REVISE + "\nOnce that is fixed:\n```json\n" + lines(APPROVE) + "\n```",
    lines(REVISE) + "\nOnce that is fixed:\n" + APPROVE,
    "{'decision': 'revise'}\nThen:\n" + APPROVE, REVISE + "\n" + "x" * 30_000 + "\n" + APPROVE,
    '{"decision": "revise", "notes": "say "no""}\nThen:\n' + APPROVE,
    '{"decision": "revise", notes: "n", "then": ' + APPROVE + "}", '{\\"decision\\": \\"revise\\"}\nThen:\n' + APPROVE])
def test_a_review_that_does_not_end_with_a_clear_decision_is_not_an_approval(capsys, tmp_path, text):
    got = answer(capsys, tmp_path, "review", text)
    assert got["ok"] is False and "no clear decision" in got["summary"]


@pytest.mark.parametrize("text", ["{" * 300_000, '{"a":' * 100_000, '{"a":[' * 100_000 + "}", '{"a' * 100_000 + "}", "{\n" * 100_000 + APPROVE])
def test_a_long_odd_review_is_read_quickly(text):
    start = time.monotonic()
    common.review_decision(text)
    assert time.monotonic() - start < 5


def test_prose_is_still_a_spec_and_a_build(capsys, tmp_path):
    assert answer(capsys, tmp_path, "spec", "Add a button.")["output"]["body"] == "Add a button."
    assert answer(capsys, tmp_path, "triage", "Go ahead.")["ok"]
    assert answer(capsys, tmp_path, "implement", "SUMMARY: added it")["ok"]


@pytest.mark.parametrize("silent", ["spec", "implement", "verify", "review"])
def test_a_silent_agent_never_ends_done(tmp_path, monkeypatch, capsys, silent):
    monkeypatch.chdir(tmp_path)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "claude").write_text(f"""#!{sys.executable}
import sys
p = sys.argv[2]
role = "implement" if "SUMMARY:" in p else "review" if '"decision":"approve"' in p else "verify" if '"passed"' in p else "triage" if '"decision":"spec"' in p else \\
    "spec"
if role != {silent!r}:
    print({{"review": '{{"decision":"approve"}}', "verify": '{{"passed": true}}'}}.get(role, "fine"))
""")
    (bin_ / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    assert main(["init"]) == 0
    assert main(["run", "x", "--no-ask", "--finish", "--harness", "claude"]) == 3
    out, err = capsys.readouterr()
    assert "BLOCKED" in out and f"the {silent} agent failed: " in err and "empty answer" in err
