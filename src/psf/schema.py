"""Factory-as-code: load and validate a ``factory.yml`` definition.

The factory definition is the authored authority: which specialist agents exist,
which runner executes them, and the gate/limit policy. The compiler rejects
missing roles, dangling prompt files, and unknown keys rather than guessing.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REQUIRED_ROLES = ("triage", "spec", "implement", "verify", "review")
SUPPORTED_SCHEMA = "psf/v1"
ALLOWED_TOP_KEYS = {
    "schemaVersion",
    "name",
    "description",
    "runner",
    "runnerOptions",
    "agents",
    "gates",
    "limits",
    "feedback",
    "mode",
    "classifier",
}
MODES = ("hitl", "yolo")
ALLOWED_GATE_KEYS = {"spec_approval", "verify_quorum", "verify_command", "code_review"}
ALLOWED_LIMIT_KEYS = {"max_attempts", "max_minutes", "max_usd"}
ALLOWED_AGENT_KEYS = {"prompt", "command", "model", "description"}


class FactoryError(Exception):
    pass


@dataclass
class AgentSpec:
    role: str
    prompt: str = ""
    prompt_path: str | None = None
    command: list[str] | None = None
    model: str | None = None
    description: str = ""


@dataclass
class Factory:
    name: str
    schema_version: str
    path: Path
    runner: str = "mock"
    runner_options: dict[str, Any] = field(default_factory=dict)
    agents: dict[str, AgentSpec] = field(default_factory=dict)
    gates: dict[str, Any] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)
    feedback: dict[str, Any] = field(default_factory=dict)
    mode: str = "hitl"  # hitl = human in the loop; yolo = human out (autonomous)
    classifier: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    @property
    def autonomous(self) -> bool:
        return self.mode == "yolo"

    @property
    def classifier_provider(self) -> str:
        return self.classifier.get("provider", "mock")

    @property
    def supervisor_enabled(self) -> bool:
        return bool((self.classifier.get("supervisor") or {}).get("enabled", False))

    @property
    def supervisor_config(self) -> dict[str, Any]:
        return self.classifier.get("supervisor") or {}

    @property
    def max_attempts(self) -> int:
        return int(self.limits.get("max_attempts", 2))

    @property
    def spec_approval(self) -> bool:
        return bool(self.gates.get("spec_approval", True))

    @property
    def verify_quorum(self) -> int:
        """Independent verifications per build; all must pass to reach REVIEW."""
        return int(self.gates.get("verify_quorum", 1))

    @property
    def verify_commands(self) -> list[str]:
        """Deterministic check(s) run in the workspace (e.g. `pytest -q`). One or many."""
        v = self.gates.get("verify_command")
        if not v:
            return []
        if isinstance(v, str):
            return [v]
        return [str(x) for x in v]

    @property
    def max_minutes(self) -> float | None:
        m = self.limits.get("max_minutes")
        return float(m) if m else None

    @property
    def max_usd(self) -> float | None:
        m = self.limits.get("max_usd")
        return float(m) if m else None

    def agent(self, role: str) -> AgentSpec:
        if role not in self.agents:
            raise FactoryError(f"factory '{self.name}' has no agent role '{role}'")
        return self.agents[role]


def read_raw(p: Path) -> Any:
    """The factory file as it is written, not validated."""
    if not p.is_file():
        raise FactoryError(f"factory definition not found: {p}")
    try:
        return yaml.safe_load(p.read_text())
    except yaml.YAMLError as e:
        raise FactoryError(f"invalid factory definition:\n  - {p} is not valid YAML: {' '.join(str(e).split())}") from e


def read_for_change(p: Path, *sections: str) -> dict[str, Any]:
    """The factory file for a command that changes it; each of `sections` is a mapping in it."""
    raw = read_raw(p)
    raw = {} if raw is None else raw
    for name, part in [("the file", raw), *((s, raw.get(s)) for s in sections if isinstance(raw, dict))]:
        if (part or (part is not None and part is raw)) and not isinstance(part, dict):     # `feedback: off` is an empty one
            raise FactoryError(f"invalid factory definition:\n  - {p}: {name} must have `key: value` lines, not {type(part).__name__}. Nothing was changed")
    for s in sections:
        raw[s] = raw.get(s) or {}
    return raw


def load(path: str | Path) -> Factory:
    """Load and validate a factory definition from a file or directory."""
    p = Path(path)
    if p.is_dir():
        p = p / "factory.yml"
    raw = read_raw(p)
    errors = validate(raw, base_dir=p.parent)
    if errors:
        raise FactoryError("invalid factory definition:\n  - " + "\n  - ".join(errors))
    return _build(raw, p)


def _build(raw: dict[str, Any], path: Path) -> Factory:
    base = path.parent
    agents: dict[str, AgentSpec] = {}
    for role, spec in (raw.get("agents") or {}).items():
        spec = spec or {}
        prompt, prompt_path = "", spec.get("prompt")
        if prompt_path:
            fp = (base / prompt_path).resolve()
            prompt = fp.read_text() if fp.exists() else ""
        agents[role] = AgentSpec(
            role=role,
            prompt=prompt,
            prompt_path=prompt_path,
            command=spec.get("command"),
            model=spec.get("model"),
            description=spec.get("description", ""),
        )
    return Factory(
        name=raw["name"],
        schema_version=raw["schemaVersion"],
        path=path,
        runner=raw.get("runner", "mock"),
        runner_options=raw.get("runnerOptions") or {},
        agents=agents,
        gates=raw.get("gates") or {},
        limits=raw.get("limits") or {},
        feedback=raw.get("feedback") or {},
        mode=raw.get("mode", "hitl"),
        classifier=raw.get("classifier") or {},
        description=raw.get("description", ""),
    )


def _unknown_keys(where: str, given: dict, known: set[str]) -> list[str]:
    """A misspelt gate or limit would silently not hold, so it is an error."""
    named = []
    for key in sorted(str(k) for k in given if k not in known):
        near = difflib.get_close_matches(key, sorted(known), n=1)
        named.append(repr(key) + (f" (did you mean {near[0]!r}?)" if near else ""))
    return [f"{where} has unknown keys: {', '.join(named)}"] if named else []


def validate(raw: Any, *, base_dir: Path) -> list[str]:
    """Return a list of human-readable errors (empty means valid)."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        return ["top level must be a mapping"]

    unknown = set(raw) - ALLOWED_TOP_KEYS
    if unknown:
        errors.append(f"unknown top-level keys: {sorted(unknown)}")
    if raw.get("mode", "hitl") not in MODES:
        errors.append(f"mode must be one of {MODES}, got {raw.get('mode')!r}")
    if raw.get("schemaVersion") != SUPPORTED_SCHEMA:
        errors.append(
            f"schemaVersion must be '{SUPPORTED_SCHEMA}', got {raw.get('schemaVersion')!r}"
        )
    if not raw.get("name"):
        errors.append("'name' is required")

    agents = raw.get("agents")
    if not isinstance(agents, dict) or not agents:
        errors.append("'agents' must be a non-empty mapping")
        return errors
    for role in REQUIRED_ROLES:
        if role not in agents:
            errors.append(f"missing required agent role '{role}'")

    for role, spec in agents.items():
        spec = spec or {}
        if not isinstance(spec, dict):
            errors.append(f"agent '{role}' must be a mapping")
            continue
        bad = set(spec) - ALLOWED_AGENT_KEYS
        if bad:
            errors.append(f"agent '{role}' has unknown keys: {sorted(bad)}")
        prompt = spec.get("prompt")
        if prompt and not (base_dir / prompt).resolve().exists():
            errors.append(f"agent '{role}' prompt not found: {prompt}")

    limits = raw.get("limits") or {}
    if not isinstance(limits, dict):
        errors.append("limits must be a mapping")
        limits = {}
    errors += _unknown_keys("limits", limits, ALLOWED_LIMIT_KEYS)
    if "max_attempts" in limits:
        ma = limits["max_attempts"]
        # bool is an int subclass; reject non-integers without crashing.
        if not isinstance(ma, int) or isinstance(ma, bool) or ma < 1:
            errors.append("limits.max_attempts must be an integer >= 1")
    for budget in ("max_minutes", "max_usd"):
        if budget in limits:
            val = limits[budget]
            if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
                errors.append(f"limits.{budget} must be a number > 0")
    gates = raw.get("gates") or {}
    if not isinstance(gates, dict):
        errors.append("gates must be a mapping")
        gates = {}
    errors += _unknown_keys("gates", gates, ALLOWED_GATE_KEYS)
    if "spec_approval" in gates and not isinstance(gates["spec_approval"], bool):
        errors.append("gates.spec_approval must be a boolean")
    vc = gates.get("verify_command")
    if vc is not None and not (isinstance(vc, str) or (isinstance(vc, list) and all(isinstance(x, str) for x in vc))):
        errors.append("gates.verify_command must be a string or a list of strings")
    cr = gates.get("code_review") if isinstance(gates, dict) else None
    if cr is not None:
        if not isinstance(cr, dict):
            errors.append("gates.code_review must be a mapping")
        else:
            for k, lo in (("max_highs", 0), ("max_rounds", 1)):
                if k in cr and (not isinstance(cr[k], int) or isinstance(cr[k], bool) or cr[k] < lo):
                    errors.append(f"gates.code_review.{k} must be an integer >= {lo}")
            bad = set(cr) - {"max_highs", "max_rounds"}
            if bad:
                errors.append(f"gates.code_review has unknown keys: {sorted(bad)}")
    if "verify_quorum" in gates:
        quorum = gates["verify_quorum"]
        # bool is an int subclass; ``true`` must not pass as 1.
        if not isinstance(quorum, int) or isinstance(quorum, bool) or quorum not in (1, 2):
            errors.append("gates.verify_quorum must be an integer, 1 or 2")

    if not isinstance(raw.get("runnerOptions") or {}, dict):
        errors.append("runnerOptions must be a mapping")

    feedback = {} if raw.get("feedback") is None else raw["feedback"]
    if not isinstance(feedback, dict):      # `feedback: off` is meant as an opt-out, so it is not taken for the default
        errors.append("feedback must be a mapping, such as `feedback: {mode: 'off'}`")
    else:
        if "upstream" in feedback and not isinstance(feedback["upstream"], str):
            errors.append("feedback.upstream must be a string (owner/repo)")
        if "publish" in feedback and not isinstance(feedback["publish"], bool):
            errors.append("feedback.publish must be a boolean")
        if "mode" in feedback and feedback["mode"] not in ("off", "hint", "auto"):
            errors.append("feedback.mode must be one of: off, hint, auto")

    classifier = raw.get("classifier") or {}
    if not isinstance(classifier, dict):
        errors.append("classifier must be a mapping")
    else:
        if "provider" in classifier and classifier["provider"] not in ("mock", "jev"):
            errors.append("classifier.provider must be one of: mock, jev")
        sup = classifier.get("supervisor") or {}
        if not isinstance(sup, dict):
            errors.append("classifier.supervisor must be a mapping")
        else:
            if "enabled" in sup and not isinstance(sup["enabled"], bool):
                errors.append("classifier.supervisor.enabled must be a boolean")
            th = sup.get("thresholds") or {}
            if not isinstance(th, dict) or any(not isinstance(v, (int, float)) for v in th.values()):
                errors.append("classifier.supervisor.thresholds must be a mapping of numbers")
    return errors
