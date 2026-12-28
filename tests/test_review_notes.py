"""What a review objects to reaches the agent that builds again, and the person who reads why the run stopped."""

import json

import pytest

from psf.adapters.common import build_prompt
from psf.agents import AgentResult, MockRunner
from psf.events import EventLog
from psf.foreman import Foreman
from psf.state import Workflow
from test_agent_failure import repo, run  # noqa: F401
from test_psf import make_factory

NOTES = "line 3 drops the last row"
REVISE = "print(json.dumps({'ok': True, 'output': {'decision': 'revise', 'notes': %r, 'blocking': True}})); sys.exit()" % NOTES


def builds(repo):  # noqa: F811
    tasks = [json.loads(line) for line in (repo / "seen.tasks").read_text().splitlines()]
    return [t["feedback"] for t in tasks if t["role"] == "implement"]


def test_the_next_build_gets_the_notes_of_the_review(repo, capsys):  # noqa: F811
    code, item, text, _ = run(repo, capsys, "review", times=1, how=REVISE)
    assert (code, item["state"]) == (0, "DONE") and "BLOCKED" not in text
    first, second = builds(repo)
    assert first == [] and second[0] == f"the review asked for changes: {NOTES}"


def test_a_build_after_a_failed_one_still_gets_the_notes(repo, capsys, monkeypatch):  # noqa: F811
    f = repo / "factory" / "factory.yml"
    f.write_text(f.read_text().replace("max_attempts: 2", "max_attempts: 3"))
    crash_second = "\nif role == 'implement' and calls.count(role) == 1: sys.exit('the disk is full')"
    code, item, _, _ = run(repo, capsys, "review", times=1, how=REVISE + crash_second)
    assert code == 0 and item["attempts"] == 3
    third = builds(repo)[2]
    assert NOTES in third[0] and "the disk is full" in third[-1]


def test_a_resumed_build_still_gets_the_notes(tmp_path):
    seen = []

    class Agent(MockRunner):
        def run(self, task):
            if task.role == "review" and len(seen) < 2:
                return AgentResult(True, {"decision": "revise", "notes": NOTES, "blocking": True})
            if task.role == "implement":
                seen.append(task.feedback)
                if len(seen) == 2:
                    raise KeyboardInterrupt
            return super().run(task)

    foreman = Foreman(make_factory(tmp_path, max_attempts=3), Workflow(EventLog(tmp_path / "l.db")), Agent())
    with pytest.raises(KeyboardInterrupt):
        foreman.run("g")
    work_id = foreman.wf.log.work_ids()[-1]
    assert foreman.resume(work_id).work.state == "DONE"
    assert NOTES in seen[1][0] and NOTES in seen[2][0]


def test_a_run_that_ends_on_a_review_says_what_it_asked_for(repo, capsys):  # noqa: F811
    code, item, text, _ = run(repo, capsys, "review", how=REVISE)
    assert (code, item["state"]) == (3, "BLOCKED")
    assert f"BLOCKED: no attempts left; the review asked for changes: {NOTES}" in text


def test_an_advisory_revise_is_not_sent_back(repo, capsys):  # noqa: F811
    code, _, text, _ = run(repo, capsys, "review", how=REVISE.replace("True}})", "False}})"))
    assert code == 0 and len(builds(repo)) == 1 and "BLOCKED" not in text


@pytest.mark.parametrize("size", [1400, 5000])
def test_the_prompt_has_all_of_a_long_review(size):
    task = {"role": "implement", "goal": "g", "feedback": ["x" * size + " THE END"]}
    assert "THE END" in build_prompt(task)
