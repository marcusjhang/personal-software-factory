"""`sdlc.yml`: what the shared SDLC template needs to know about one repo.

It sits at the repo root, not in `.psf/`, because `.psf/` is local runtime state and is gitignored.
Kinds only set defaults. `paths` in the file adds to them, and `verify` replaces them.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ADAPTER_REL = "sdlc.yml"
ADAPTER_SCHEMA = "psf.adapter/v1"
CHANNELS = ("patch", "minor", "pin")
RUNNERS = ("local", "actions")
DEFAULT_REMOTE = "origin"
PATH_GROUPS = ("tests", "tiny", "docs", "protected")

# Paths a tiny PR may never touch, whatever the project is.
PROTECTED = [".github/**", ".claude/**", ".agents/**", "scripts/**", "AGENTS.md", "**/AGENTS.md", "CLAUDE.md",
             "**/CLAUDE.md", "REVIEW.md", "docs/SDLC.md", "sdlc.yml", "sdlc.lock.json", "psf.lock.json"]
DOCS = ["docs/**/*.md", "*.md"]
TESTS = ["tests/**", "test/**", "**/tests/**", "**/test_*.py", "**/*_test.py"]
IMAGES = ["**/*.svg", "**/*.png", "**/*.jpg", "**/*.webp"]
SWIFT_TESTS = TESTS + ["**/*Tests/**", "**/*UITests/**", "**/*Tests.swift"]
SWIFT_TINY = DOCS + IMAGES + ["**/*.strings", "**/*.xcstrings", "**/*.xcassets/**"]

# surfaces: where the user meets the product. Phone and desktop widths only make sense for the web.
KINDS: dict[str, dict] = {
    "web": {"surfaces": ["phone", "desktop"], "screenshots": True,
            "tests": TESTS + ["e2e/**", "**/__tests__/**", "**/*.test.*", "**/*.spec.*"],
            "tiny": DOCS + IMAGES + ["**/*.css", "messages/*.json", "**/*.woff2"]},
    "mac-app": {"surfaces": ["app"], "screenshots": True,          # may have a web part, as Tauri and Electron apps do
                "tests": SWIFT_TESTS + ["**/__tests__/**", "**/*.test.*", "**/*.spec.*"], "tiny": SWIFT_TINY + ["**/*.css"]},
    "ios-app": {"surfaces": ["iphone"], "screenshots": True, "tests": SWIFT_TESTS, "tiny": SWIFT_TINY},
    "python": {"surfaces": ["run"], "screenshots": False, "tests": TESTS, "tiny": DOCS + IMAGES},
    "newsletter": {"surfaces": ["email"], "screenshots": True, "tests": TESTS + ["**/*.test.*", "**/*.spec.*"],
                   "tiny": DOCS + IMAGES + ["**/*.css"]},
    "library": {"surfaces": ["run"], "screenshots": False,
                "tests": TESTS + ["**/__tests__/**", "**/*.test.*", "**/*.spec.*"], "tiny": DOCS + IMAGES},
}


class AdapterError(ValueError):
    pass


@dataclass
class Adapter:
    project: str
    kind: str
    check: list[str] = field(default_factory=list)
    ci_checks: list[str] = field(default_factory=list)
    channel: str = "patch"
    runner: str = "local"
    remote: str = DEFAULT_REMOTE
    surfaces: list[str] = field(default_factory=list)
    screenshots: bool = False
    paths: dict[str, list[str]] = field(default_factory=dict)
    source_sha256: str = ""

    def gate_config(self) -> dict:
        """What `scripts/pr-gate/pr_gate.py` reads. JSON, so the gate needs no YAML parser."""
        return {"check": self.check, "ci_checks": self.ci_checks,
                "verify": {"surfaces": self.surfaces, "screenshots": self.screenshots},
                **{group: self.paths[group] for group in PATH_GROUPS},
                **({"remote": self.remote} if self.remote != DEFAULT_REMOTE else {}),
                "adapter_sha256": self.source_sha256}


def _strings(raw: object, name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(v, str) and v.strip() for v in raw):
        raise AdapterError(f"{name} must be a list of non-empty strings")
    return [v.strip() for v in raw]


def _choice(raw: dict, name: str, allowed, default: str | None = None) -> str:
    value = raw.get(name, default)
    if value not in allowed:
        raise AdapterError(f"{name} must be one of {', '.join(allowed)} (got {value!r})")
    return value


def _only(raw: dict, allowed, where: str) -> None:
    unknown = sorted(str(k) for k in set(raw) - set(allowed))
    if unknown:
        raise AdapterError(f"unknown key in {where}: {', '.join(unknown)}")


def parse_adapter(text: str) -> Adapter:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise AdapterError(f"not valid YAML: {str(e).splitlines()[0]}") from None
    if not isinstance(raw, dict):
        raise AdapterError("must be a mapping")
    _only(raw, ("schema", "project", "kind", "check", "ci_checks", "channel", "runner", "remote", "verify", "paths"), ADAPTER_REL)
    if raw.get("schema") != ADAPTER_SCHEMA:
        raise AdapterError(f"schema must be {ADAPTER_SCHEMA} (got {raw.get('schema')!r})")
    project = raw.get("project")
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", project):
        raise AdapterError("project must be a short lowercase name (letters, digits, hyphens)")
    remote = raw.get("remote", DEFAULT_REMOTE)
    if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9]+([._-][A-Za-z0-9]+)*", remote):   # it goes into shell commands
        raise AdapterError("remote must be the name of a git remote (letters, digits, and single . _ - between them)")
    kind = _choice(raw, "kind", KINDS)
    defaults = KINDS[kind]
    verify, paths = raw.get("verify") or {}, raw.get("paths") or {}
    if not isinstance(verify, dict) or not isinstance(paths, dict):
        raise AdapterError("verify and paths must be mappings")
    _only(verify, ("surfaces", "screenshots"), "verify")
    _only(paths, PATH_GROUPS, "paths")
    screenshots = verify.get("screenshots", defaults["screenshots"])
    if not isinstance(screenshots, bool):
        raise AdapterError("verify.screenshots must be true or false")
    surfaces = _strings(verify.get("surfaces"), "verify.surfaces") or list(defaults["surfaces"])
    if not all(re.fullmatch(r"[a-z0-9]+", s) for s in surfaces):
        raise AdapterError("verify.surfaces must be single lowercase words")
    base = {"tests": defaults["tests"], "tiny": defaults["tiny"], "docs": DOCS, "protected": PROTECTED}
    adapter = Adapter(
        project=project, kind=kind, check=_strings(raw.get("check"), "check"),
        ci_checks=_strings(raw.get("ci_checks"), "ci_checks"),
        channel=_choice(raw, "channel", CHANNELS, "patch"), runner=_choice(raw, "runner", RUNNERS, "local"),
        remote=remote,
        surfaces=surfaces, screenshots=screenshots, source_sha256=hashlib.sha256(text.encode()).hexdigest(),
        paths={g: list(dict.fromkeys(base[g] + _strings(paths.get(g), f"paths.{g}"))) for g in PATH_GROUPS})
    if not adapter.check and not adapter.ci_checks:
        raise AdapterError("set `check` (commands to run locally) or `ci_checks` (CI check names to require)")
    return adapter


def load_adapter(repo_root: Path) -> Adapter:
    path = Path(repo_root) / ADAPTER_REL
    if not path.is_file():
        raise AdapterError(f"no {ADAPTER_REL}; create one with `psf template init`")
    return parse_adapter(path.read_bytes().decode("utf-8"))


def starter(project: str, kind: str, check: list[str], runner: str) -> str:
    """A new `sdlc.yml`, with the optional keys shown as comments."""
    import json

    commands = "\n".join(f"  - {json.dumps(c, ensure_ascii=False)}" for c in check)
    return f"""# What the shared SDLC template knows about this repo. After a change: `psf template install`.
schema: {ADAPTER_SCHEMA}
project: {json.dumps(project)}
kind: {kind}          # {' | '.join(KINDS)}
channel: patch        # which template upgrades to propose: patch | minor | pin
runner: {runner}         # local = the gate runs on your machine; actions = also on every push (uses Actions minutes)
check:                # the full project check, in order
{commands}
# remote: origin      # the git remote whose repo gets the pull requests, when it is not origin
# ci_checks: [ci]     # require these CI checks on the head commit instead of a local `check` receipt
# verify: {{surfaces: [phone, desktop], screenshots: true}}
# paths: {{tests: [], tiny: [], docs: [], protected: []}}   # globs added to the defaults for this kind
"""
