"""A review nobody can read is asked again on resume, from the same agent, and never approved on the way."""

import pytest

from psf.cli import main
from test_resume_agent import blocked, calls, repo  # noqa: F401


@pytest.mark.parametrize("harness", ["claude", "opencode", "codex"])
def test_an_unclear_review_is_asked_again(repo, capsys, harness):  # noqa: F811
    f = repo / "bin" / harness
    f.write_text(f.read_text().replace('sys.exit("review is down")', 'print("This loses data, do not merge.") or sys.exit()'))
    wid = blocked(capsys, "--harness", harness)
    assert main(["resume", wid]) == 3 and "no clear decision" in capsys.readouterr().err
    (repo / "ok").touch()
    assert main(["unblock", wid]) == 0 and main(["resume", wid]) == 0
    assert calls(repo)[-3:] == [f"{harness} review"] * 3
