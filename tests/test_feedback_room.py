"""A build that is asked again gets the test failure beside long notes, and sees where text was cut."""

import pytest

from psf.adapters.common import build_prompt

FAILED = "verify_command failed (pytest -q): test_total: expected 3, got 4"


def prompt(*feedback):
    return build_prompt({"role": "implement", "goal": "g", "feedback": list(feedback)})


def test_short_feedback_is_passed_on_as_it_is():
    assert "Prior feedback: one; two" in prompt("one", "two")


@pytest.mark.parametrize("order", [1, -1])
def test_a_test_failure_keeps_its_room_beside_long_notes(order):
    notes = "the review asked for changes: START " + "n" * 30_000 + " END"
    text = prompt(*[notes, FAILED][::order])
    assert FAILED in text and "START" in text and "END" in text
    assert "characters cut" in text and len(text) < 9_000


def test_exactly_the_limit_is_not_cut():
    assert "cut" not in prompt("x" * 8000)
    assert "x" * 8000 in prompt("x" * 8000)
    assert "characters cut" in prompt("x" * 8001)


def test_the_number_of_cut_characters_is_right():
    text = prompt("x" * 20_000)
    cut = int(text.split("[... ")[1].split(" characters cut")[0])
    assert text.split("Prior feedback: ")[1].split("\n\n")[0].count("x") + cut == 20_000


def test_many_findings_leave_the_failures_and_say_how_many_are_missing():
    text = prompt(*[f"advisory: {i} " + "a" * 200 for i in range(300)], *[f"finding {i} " + "b" * 200 for i in range(300)], FAILED, "the implement agent failed: disk full",
                  *[f"advisory: late {i} " + "a" * 200 for i in range(300)])
    assert FAILED in text and "the implement agent failed: disk full" in text and "finding 0 " in text
    assert "more findings left out" in text and "advisory" not in text and len(text) < 9_000


def test_a_long_spec_says_that_it_was_cut():
    text = build_prompt({"role": "implement", "goal": "g", "context": {"spec": {"body": "s" * 9000}, "acceptance": ["a" * 9000]}})
    assert text.count("characters cut") == 2 and len(text) < 4_500


@pytest.mark.parametrize("count, size, whole", [(30, 280, 28), (100, 100, 78), (300, 60, 128), (60, 1000, 0)])
def test_the_room_is_used_whatever_the_size_of_the_findings(count, size, whole):
    text = prompt(*[f"{i:03} " + "a" * (size - 4) for i in range(count)]).split("Prior feedback: ")[1].split("\n\n")[0]
    parts = text.split("; ")
    assert 7_300 < len(text) <= 8_000 and sum(len(part) == size for part in parts) == whole
    assert parts[-1] == f"[{count - len(parts) + 1} more findings left out]"
