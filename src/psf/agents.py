"""Agent runners.

A runner executes one specialist role against a bounded task and returns a
structured result. PSF is model-agnostic: swap ``mock`` for ``subprocess`` and
point ``command`` at any harness. The controller never trusts agent prose as
authority; it consumes only the typed result and enforces the gate.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import procs
from .canonical import clean_text, digest, digest_bytes
from .durability import owner_name


@dataclass
class AgentTask:
    role: str
    goal: str
    context: dict[str, Any] = field(default_factory=dict)
    workspace: Path | None = None
    attempt: int = 0
    feedback: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role, "goal": self.goal, "context": self.context,
            "workspace": str(self.workspace) if self.workspace else None,
            "attempt": self.attempt, "feedback": self.feedback,
        }


@dataclass
class AgentResult:
    ok: bool
    output: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "output": self.output, "summary": self.summary, "usage": self.usage}


class Runner(Protocol):
    def run(self, task: AgentTask) -> AgentResult:  # pragma: no cover - protocol
        ...


class MockRunner:
    """Deterministic offline runner for tests and benchmarks.

    The implement role writes a real artifact into the workspace and returns its
    digest. No network, no model.
    """

    def run(self, task: AgentTask) -> AgentResult:
        role = task.role
        if role == "triage":
            return AgentResult(True, {"decision": "spec", "scope": task.goal})
        if role == "spec":
            return AgentResult(True, {
                "title": task.goal,
                "body": f"Deliver: {task.goal}",
                "acceptance": ["artifact exists and matches the goal"],
            })
        if role == "implement":
            ws = task.workspace or Path(tempfile.mkdtemp())
            ws.mkdir(parents=True, exist_ok=True)
            content = f"goal={task.goal}\nattempt={task.attempt}\n".encode()
            (ws / "artifact.txt").write_bytes(content)
            return AgentResult(True, {"artifact_digest": digest_bytes(content), "path": "artifact.txt"},
                               summary=f"wrote artifact.txt on attempt {task.attempt}")
        if role == "verify":
            ws = task.workspace
            ok = bool(ws) and (ws / "artifact.txt").exists()
            return AgentResult(ok, {"passed": ok, "findings": [] if ok else ["artifact.txt missing"]})
        if role == "review":
            return AgentResult(True, {"decision": "approve", "notes": "looks good"})
        return AgentResult(False, {}, summary=f"unknown role {role}")


def _answer(stdout: str) -> dict[str, Any] | None:
    """The result in the last line of an agent; None when there is none."""
    try:
        data = clean_text(json.loads(stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError, RecursionError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("output") or {}, dict) else None


class SubprocessRunner:
    """Bring-your-own-agent runner.

    Serializes the :class:`AgentTask` as JSON on stdin and reads a JSON
    ``AgentResult`` (``{ok, output, summary}``) from stdout's last line.
    """

    def __init__(self, default_command: list[str] | None = None, timeout: int = 900,
                 env: dict[str, str] | None = None):
        self.default_command = default_command
        self.timeout = timeout
        # Ensure the child can import the psf package (adapter commands run with
        # their cwd set to the workspace, where a relative PYTHONPATH won't resolve).
        child_env = {**os.environ, **(env or {})}
        try:
            import psf

            root = str(Path(psf.__file__).resolve().parent.parent)
            pp = child_env.get("PYTHONPATH", "")
            if root not in pp.split(os.pathsep):
                child_env["PYTHONPATH"] = root + (os.pathsep + pp if pp else "")
        except Exception:  # noqa: BLE001
            pass
        self.env = child_env

    def run(self, task: AgentTask) -> AgentResult:
        command = task.context.get("command") or self.default_command
        if not command:
            raise RuntimeError("subprocess runner has no command configured")
        try:
            proc = procs.run(command, input=json.dumps(task.to_dict()), timeout=self.timeout, env=self.env, owner=owner_name(),
                             # A failed answer may mean that the harness died and its tools are still at work.
                             keep=lambda out: bool((_answer(out) or {}).get("ok")))
        except FileNotFoundError:
            return AgentResult(False, {}, summary=f"harness command not found: {command[0]}")
        except subprocess.TimeoutExpired:
            return AgentResult(False, {}, summary=f"harness timed out after {self.timeout}s")
        except OSError as e:  # noqa: BLE001 - never abort the loop on a runner failure
            return AgentResult(False, {}, summary=f"harness failed to start: {e}")
        if proc.returncode != 0:
            return AgentResult(False, {"returncode": proc.returncode}, summary=proc.stderr.strip()[-2000:] or f"exit code {proc.returncode}, no message")
        data = _answer(proc.stdout)
        if data is None:
            return AgentResult(False, {"raw": proc.stdout[:2000]}, summary="unparseable agent output")
        return AgentResult(
            ok=bool(data.get("ok", False)),
            output=data.get("output", {}) or {},
            summary=data.get("summary", ""),
            usage=data.get("usage", {}) or {},
        )


HARNESSES = ("claude", "opencode", "codex")


def built_in(factory: Any) -> tuple[str, dict[str, str]] | None:
    """(harness, its --model and --permissions) for exactly the command psf writes itself, also from an install with
    another Python. A wrapper around an adapter, or one with other options, is the user's own command."""
    cmd = [str(c) for c in factory.runner_options.get("command") or []]
    if factory.runner == "mock" or len(cmd) % 2 == 0 or cmd[1:2] != ["-m"] or not (
            cmd[0] == sys.executable or re.fullmatch(r"python[\d.]*", os.path.basename(cmd[0]))):
        return None
    harness, flags = cmd[2].removeprefix("psf.adapters."), cmd[3::2]
    if cmd[2] != f"psf.adapters.{harness}" or harness not in HARNESSES or not set(flags) <= {"--model", "--permissions"}:
        return None
    return harness, dict(zip(flags, cmd[4::2]))


def agent_name(factory: Any) -> str:
    """`mock`, the harness of a built-in adapter (`claude`), or `own command`."""
    if factory.runner == "mock":
        return "mock"
    known = built_in(factory)
    return known[0] if known else "own command"


def agent_record(factory: Any) -> dict[str, Any]:
    """What the ledger keeps about the agent. Of a command of the user's own only a digest: it may hold a secret."""
    if factory.runner == "mock":
        return {"runner": "mock"}
    known = built_in(factory)
    if not known:
        return {"runner": "subprocess", "command_digest": digest(clean_text([str(c) for c in factory.runner_options.get("command") or []]))}
    # The adapter reads these two from the environment when they are not given, and that may differ at the resume.
    options = {"--permissions": os.environ.get("PSF_PERMISSIONS") or "workspace", "--model": os.environ.get("PSF_MODEL", ""), **known[1]}
    return clean_text({"runner": "subprocess", "harness": known[0], "permissions": options["--permissions"], "model": options["--model"]})


def build_runner(factory: Any) -> Runner:
    """Instantiate the runner named by the factory definition."""
    if factory.runner == "mock":
        return MockRunner()
    if factory.runner in ("subprocess", "cli"):
        cmd = factory.runner_options.get("command")
        timeout = int(factory.runner_options.get("timeout", 900))
        return SubprocessRunner(default_command=cmd, timeout=timeout)
    raise ValueError(f"unknown runner '{factory.runner}'")
