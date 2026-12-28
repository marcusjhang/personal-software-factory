"""`psf resume` goes on with the agent of the run. It never falls back to the mock, which approves everything."""

import json
import os
import subprocess
import sys

import pytest

from psf.cli import main
from psf.events import EventLog

AGENT = """#!{py}
import pathlib, sys
name = pathlib.Path(sys.argv[0]).name
p = sys.stdin.read() if name == "codex" else " ".join(sys.argv[1:])
role = "implement" if "SUMMARY:" in p else "review" if '"decision":"approve"' in p else "verify" if '"passed"' in p else "other"
with open({log!r}, "a") as f:
    f.write(name + " " + role + (" opus" if "opus" in sys.argv else "") + "\\n")
if role == "review" and not pathlib.Path({ok!r}).exists():
    sys.exit("review is down")
text = {{"review": '{{"decision":"approve"}}', "verify": '{{"passed": true}}'}}.get(role, "fine")
out = [a for a in sys.argv if "psf-codex-" in a]
pathlib.Path(out[0]).write_text(text) if out else print(text)
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    d = tmp_path / "repo"
    d.mkdir()
    monkeypatch.chdir(d)
    subprocess.run("git init -q -b main . && git config user.email a@b.c && git config user.name n && git commit -q --allow-empty -m i", shell=True, check=True)
    (tmp_path / "bin").mkdir()
    for name in ("claude", "opencode", "codex"):
        f = tmp_path / "bin" / name
        f.write_text(AGENT.format(py=sys.executable, log=str(tmp_path / "calls"), ok=str(tmp_path / "ok")))
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    assert main(["init"]) == 0
    return tmp_path


def blocked(capsys, *args):
    """A run that is blocked at review, then unblocked."""
    assert main(["run", "x", "--no-ask", "--git", *args]) == 3
    capsys.readouterr()
    main(["status", "--json"])
    wid = json.loads(capsys.readouterr().out)[-1]["id"]
    assert main(["unblock", wid]) == 0
    return wid


def calls(repo):
    return (repo / "calls").read_text().splitlines()


@pytest.mark.parametrize("harness", ["claude", "opencode", "codex"])
def test_resume_asks_the_agent_of_the_run(repo, capsys, harness):
    wid = blocked(capsys, "--harness", harness)
    before = len(calls(repo))
    assert main(["resume", wid]) == 3                       # still down: not approved by anyone
    assert calls(repo)[before:] == [f"{harness} review"]
    (repo / "ok").touch()
    assert main(["unblock", wid]) == 0 and main(["resume", wid]) == 0
    assert calls(repo)[-1] == f"{harness} review" and f"agent: {harness}" in capsys.readouterr().out


def test_resume_keeps_the_model_and_wins_from_a_pinned_harness(repo, capsys):
    main(["harness", "codex"])
    wid = blocked(capsys, "--harness", "claude", "--model", "opus")
    (repo / "ok").touch()
    assert main(["resume", wid]) == 0
    assert calls(repo)[-1] == "claude review opus"


def test_resume_can_change_the_agent(repo, capsys):
    wid = blocked(capsys, "--harness", "claude")
    assert main(["resume", wid, "--harness", "codex"]) == 3
    assert calls(repo)[-1] == "codex review"
    (repo / "ok").touch()
    assert main(["unblock", wid]) == 0 and main(["resume", wid]) == 0
    assert calls(repo)[-1] == "codex review"                # the last choice counts


def test_resume_of_a_run_with_its_own_command_asks_for_it_again(repo, capsys):
    cmd = f"{sys.executable} -m psf.adapters.claude".replace("-m psf", "-B -m psf")
    wid = blocked(capsys, "--runner", "subprocess", "--command", cmd)
    before = len(calls(repo))
    assert main(["resume", wid]) == 2
    assert "--command" in capsys.readouterr().err and len(calls(repo)) == before
    (repo / "ok").touch()
    assert main(["resume", wid, "--command", cmd]) == 0
    assert calls(repo)[-1] == "claude review"


def test_a_run_from_before_this_was_recorded_is_not_given_to_the_mock(repo, capsys, monkeypatch):
    append = EventLog.append
    monkeypatch.setattr(EventLog, "append", lambda self, type_, *a, **k: None if type_ == "AgentChosen" else append(self, type_, *a, **k))
    wid = blocked(capsys, "--harness", "claude")
    assert main(["resume", wid]) == 2
    assert "--harness" in capsys.readouterr().err
    assert main(["resume", wid, "--harness", "claude"]) == 3
    assert calls(repo)[-1] == "claude review"


def test_a_run_with_its_own_command_is_not_given_to_a_pinned_harness(repo, capsys):
    wid = blocked(capsys, "--runner", "subprocess", "--command", f"{sys.executable} -B -m psf.adapters.claude")
    main(["harness", "codex"])
    before = len(calls(repo))
    assert main(["resume", wid]) == 2 and len(calls(repo)) == before


def test_a_model_without_a_harness_is_not_ignored(repo, capsys):
    wid = blocked(capsys, "--harness", "claude")
    before = len(calls(repo))
    assert main(["resume", wid, "--model", "opus"]) == 2 and len(calls(repo)) == before
    assert "--harness" in capsys.readouterr().err


def test_a_finished_item_is_not_asked_for_its_agent(repo, capsys):
    (repo / "ok").touch()
    assert main(["run", "x", "--no-ask", "--git", "--runner", "subprocess", "--command", f"{sys.executable} -B -m psf.adapters.claude"]) == 0
    capsys.readouterr()
    main(["status", "--json"])
    wid = json.loads(capsys.readouterr().out)[-1]["id"]
    assert main(["resume", wid]) == 2
    assert "not resumable" in capsys.readouterr().err


def test_a_run_with_its_own_command_is_not_given_to_another_own_command(repo, capsys):
    a, b = (f"{sys.executable} {flag} -m psf.adapters.claude" for flag in ("-B", "-BB"))
    wid = blocked(capsys, "--runner", "subprocess", "--command", a)
    before = len(calls(repo))
    pin(b)
    assert main(["resume", wid]) == 2 and len(calls(repo)) == before
    pin(a)                                                  # the command of the run is the factory's: nothing to ask
    assert main(["resume", wid]) == 3 and calls(repo)[-1] == "claude review"
    assert a not in "".join(json.dumps(e.payload) for e in EventLog(".psf/factory.db"))


def pin(command, runner="subprocess"):
    import yaml
    from psf.cli import factory_file
    f = factory_file("factory")
    raw = yaml.safe_load(f.read_text())
    raw.update(runner=runner, runnerOptions={"command": command.split()})
    f.write_text(yaml.safe_dump(raw))


def test_a_mock_run_is_not_given_to_a_real_agent(repo, capsys, monkeypatch):
    from psf.agents import AgentResult, MockRunner
    real = MockRunner.run
    monkeypatch.setattr(MockRunner, "run", lambda self, t: AgentResult(False, {}, "down") if t.role == "review" else real(self, t))
    wid = blocked(capsys, "--runner", "mock")
    main(["harness", "claude"])
    monkeypatch.setattr(MockRunner, "run", real)
    assert main(["resume", wid]) == 0
    assert "agent: mock" in capsys.readouterr().out and not (repo / "calls").exists()


def test_another_harness_keeps_the_permissions_of_the_run(repo, capsys):
    wid = blocked(capsys, "--harness", "claude", "--permissions", "safe")
    main(["resume", wid, "--harness", "codex"])
    last = [e.payload for e in EventLog(".psf/factory.db") if e.type == "AgentChosen"][-1]
    assert (last["harness"], last["permissions"]) == ("codex", "safe")


def test_an_older_run_is_not_given_to_a_pinned_harness(repo, capsys, monkeypatch):
    append = EventLog.append
    monkeypatch.setattr(EventLog, "append", lambda self, type_, *a, **k: None if type_ == "AgentChosen" else append(self, type_, *a, **k))
    wid = blocked(capsys, "--harness", "claude")
    main(["harness", "codex"])
    before = len(calls(repo))
    assert main(["resume", wid]) == 2 and len(calls(repo)) == before


def ledger():
    return [e.payload for e in EventLog(".psf/factory.db") if e.type == "AgentChosen"]


@pytest.mark.parametrize("command", [f"{sys.executable} -m psf.adapters.claude --token SECRET", "/usr/bin/env {py} -m psf.adapters.claude --permissions full"])
def test_a_command_around_an_adapter_is_the_users_own(repo, capsys, command):
    wid = blocked(capsys, "--runner", "subprocess", "--command", command.format(py=sys.executable))
    assert set(ledger()[-1]) == {"runner", "command_digest"}
    before = len(calls(repo))
    assert main(["resume", wid]) == 2 and len(calls(repo)) == before


def test_resume_never_widens_the_permissions_of_the_run(repo, capsys, monkeypatch):
    wid = blocked(capsys, "--harness", "claude")
    main(["harness", "codex", "--permissions", "full"])
    monkeypatch.setenv("PSF_PERMISSIONS", "full")
    for args in ([], ["--harness", "claude"], ["--harness", "codex"]):
        main(["resume", wid, *args])
        main(["unblock", wid])
        assert ledger()[-1]["permissions"] == "workspace"


def test_settings_from_the_environment_are_kept(repo, capsys, monkeypatch):
    monkeypatch.setenv("PSF_PERMISSIONS", "safe")
    monkeypatch.setenv("PSF_MODEL", "opus")
    wid = blocked(capsys, "--harness", "claude")
    monkeypatch.delenv("PSF_PERMISSIONS")
    monkeypatch.delenv("PSF_MODEL")
    main(["resume", wid])
    assert calls(repo)[-1] == "claude review opus" and ledger()[-1]["permissions"] == "safe"


def test_the_same_harness_keeps_its_model_and_another_does_not(repo, capsys):
    wid = blocked(capsys, "--harness", "claude", "--model", "opus")
    main(["resume", wid, "--harness", "claude"])
    assert calls(repo)[-1] == "claude review opus"
    main(["unblock", wid])
    main(["resume", wid, "--harness", "codex"])
    assert calls(repo)[-1] == "codex review"


def test_runner_subprocess_alone_goes_on_with_the_agent_of_the_run(repo, capsys):
    wid = blocked(capsys, "--harness", "claude", "--permissions", "safe")
    main(["harness", "codex", "--permissions", "full"])
    assert main(["resume", wid, "--runner", "subprocess"]) == 3
    assert calls(repo)[-1] == "claude review" and ledger()[-1]["permissions"] == "safe"


@pytest.mark.parametrize("args", [["--runner", "mock", "--command", "x"], ["--harness", "claude", "--command", "x"], ["--runner", "mock", "--harness", "claude"]])
def test_two_agents_are_refused(repo, capsys, args):
    wid = blocked(capsys, "--harness", "claude")
    assert main(["resume", wid, *args]) == 2 and "choose one agent" in capsys.readouterr().err


def test_an_unknown_item_is_said_to_be_unknown(repo, capsys):
    assert main(["resume", "W-nope"]) == 2 and "unknown work item" in capsys.readouterr().err


@pytest.fixture
def mock_run(repo, capsys, monkeypatch):
    from psf.agents import AgentResult, MockRunner
    real = MockRunner.run
    monkeypatch.setattr(MockRunner, "run", lambda self, t: AgentResult(False, {}, "down") if t.role == "review" else real(self, t))
    wid = blocked(capsys, "--runner", "mock")
    monkeypatch.setattr(MockRunner, "run", real)
    return wid


def test_runner_subprocess_without_a_command_is_not_the_mock(mock_run, capsys):
    assert main(["resume", mock_run, "--runner", "subprocess"]) == 2
    assert "cannot tell which agent" in capsys.readouterr().err


def test_runner_subprocess_takes_a_mock_run_to_the_command_of_the_factory(mock_run, repo, capsys):
    pin(f"{sys.executable} -B -m psf.adapters.claude", runner="mock")
    assert main(["resume", mock_run, "--runner", "subprocess"]) == 3
    assert calls(repo)[-1] == "claude review"


def test_runner_subprocess_goes_on_with_the_command_of_the_factory(repo, capsys):
    pin(f"{sys.executable} -B -m psf.adapters.claude", runner="mock")
    wid = blocked(capsys, "--runner", "subprocess")
    assert main(["resume", wid]) == 2
    assert main(["resume", wid, "--runner", "subprocess"]) == 3
    assert calls(repo)[-1] == "claude review"


def test_unknown_permissions_are_not_widened(repo, capsys, monkeypatch):
    append = EventLog.append
    with monkeypatch.context() as m:
        m.setattr(EventLog, "append", lambda self, type_, *a, **k: None if type_ == "AgentChosen" else append(self, type_, *a, **k))
        wid = blocked(capsys, "--harness", "claude")
    main(["harness", "claude", "--permissions", "full"])
    monkeypatch.setenv("PSF_PERMISSIONS", "full")
    main(["resume", wid, "--harness", "claude"])
    assert "agent: claude (permissions workspace)" in capsys.readouterr().out and ledger()[-1]["permissions"] == "workspace"
    main(["unblock", wid])
    main(["resume", wid, "--harness", "claude", "--permissions", "full"])
    assert ledger()[-1]["permissions"] == "full"


def test_a_harness_pinned_by_another_install_keeps_its_permissions(repo, capsys, monkeypatch):
    other = repo / "bin" / "python3.11"
    other.symlink_to(sys.executable)
    pin(f"{sys.executable} -m psf.adapters.claude")
    monkeypatch.setattr("psf.agents.sys.executable", str(other))
    wid = blocked(capsys)
    monkeypatch.setenv("PSF_PERMISSIONS", "full")
    main(["resume", wid])
    assert (ledger()[-1]["harness"], ledger()[-1]["permissions"]) == ("claude", "workspace")
