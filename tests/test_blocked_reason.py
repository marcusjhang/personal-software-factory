"""A run that stops says why: at the end of the run, on resume, and later in `psf status`."""

import json

import pytest

from psf.cli import main
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import Workflow
from test_agent_failure import repo, run  # noqa: F401
from test_psf import make_factory

FAIL = "print(json.dumps({'ok': True, 'output': {'passed': False, 'findings': %r}})); sys.exit()"
LOST = FAIL % ["advisory: naming", "line 3 drops the last row"]


def status(capsys, *args):
    capsys.readouterr()
    assert main(["status", *args]) == 0
    return capsys.readouterr().out


def test_a_failed_verification_is_shown_when_no_attempts_are_left(repo, capsys):  # noqa: F811
    code, item, text, _ = run(repo, capsys, "verify", how=LOST)
    assert (code, item["state"]) == (3, "BLOCKED")
    assert "BLOCKED: no attempts left; line 3 drops the last row" in text and "naming" not in text
    assert item["blocked_reason"] == "no attempts left; line 3 drops the last row"
    assert "BLOCKED: no attempts left; line 3 drops the last row" in status(capsys)


def test_a_failed_verification_without_findings_says_so(repo, capsys):  # noqa: F811
    _, _, text, _ = run(repo, capsys, "verify", how=FAIL % [])
    assert "BLOCKED: no attempts left; the verification failed without a reason" in text


def test_the_reason_goes_when_the_item_goes_on(repo, capsys):  # noqa: F811
    _, item, _, _ = run(repo, capsys, "review", how="sys.exit('the disk is full')")
    assert "BLOCKED: the review agent failed: " in status(capsys, item["id"])
    assert main(["unblock", item["id"]]) == 0
    assert "BLOCKED" not in status(capsys) and json.loads(status(capsys, "--json"))[0]["blocked_reason"] == ""


def test_the_list_has_one_short_line_and_the_item_has_all(repo, capsys):  # noqa: F811
    _, item, _, _ = run(repo, capsys, "verify", how=FAIL % ["first\nsecond " + "x" * 900 + " THE END"])
    shown = [line for line in status(capsys).splitlines() if "BLOCKED:" in line]
    assert len(shown) == 1 and len(shown[0]) < 200 and "first second" in shown[0] and shown[0].endswith("...")
    assert "THE END" in status(capsys, item["id"])


def test_control_characters_do_not_reach_the_terminal(repo, capsys):  # noqa: F811
    _, item, text, _ = run(repo, capsys, "verify", how=FAIL % ["\x1b[2Jgone\x07"])
    assert "gone" in text and "\x1b" not in text + status(capsys, item["id"])


@pytest.mark.parametrize("reason, words", [
    ("budget:max_minutes", "the run took longer than max_minutes"), ("supervisor:no progress", "the supervisor stopped the run: no progress"),
    ("handoff:commit_failed: hook says no", "handoff commit failed: hook says no"), ("", "no reason was recorded"), ("wait for Ann", "wait for Ann")])
def test_every_reason_in_the_ledger_has_words(tmp_path, reason, words):
    foreman = Foreman(make_factory(tmp_path), Workflow(EventLog(tmp_path / "l.db")))
    work = foreman.wf.transition(foreman.wf.create("g"), "BLOCKED", reason=reason)
    assert foreman.wf.fold(work.id).why_blocked() == words
