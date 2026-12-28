"""Shared runner-adapter core, harness-agnostic.

One implementation of the PSF runner protocol used by the Claude Code, opencode
(DeepSeek), and Codex backends. It builds the role prompt (using the factory's
`factory/agents/*.md` text passed in the task context), invokes the harness
non-interactively in the workspace, and returns the typed AgentResult.

Harnesses are selected by name; the command construction is the only difference.
Permissions are a single normalized profile (`safe|workspace|full`) mapped to
each harness's flags.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

from ..canonical import clean_text

DEFAULT_MODEL = {
    "claude": "sonnet",
    "opencode": "deepseek/deepseek-flash",
    "codex": None,  # use the codex default model
}

# Tools the Claude harness may use (edits + running tests), no network surprises.
CLAUDE_TOOLS = ["Bash", "Edit", "Write", "Read", "Glob", "Grep"]
CLAUDE_READONLY_TOOLS = ["Read", "Glob", "Grep"]

PROFILES = ("safe", "workspace", "full")


def capabilities(harness: str) -> dict:
    """Advertised harness capabilities (mirrors ACP `initialize` negotiation)."""
    return {
        "claude": {"sandbox": "permission-modes", "approvals": "prompt",
                   "steering": False, "streaming": False, "acp": False},
        "opencode": {"sandbox": "none", "approvals": "auto",
                     "steering": False, "streaming": False, "acp": True},
        "codex": {"sandbox": "read-only|workspace-write|danger-full-access",
                  "approvals": "approve-for-me|bypass", "steering": False,
                  "streaming": True, "acp": False},
    }.get(harness, {})


def emit(ok, output=None, summary=""):
    print(json.dumps({"ok": ok, "output": output or {}, "summary": summary}))
    sys.exit(0)


def last_json(text: str):
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


_DECISIONS = {**dict.fromkeys(("approve", "approved", "accept", "accepted"), "approve"),
              **dict.fromkeys(("revise", "reject", "rejected", "request_changes", "changes_requested", "block"), "revise")}


def decision_word(value):
    """`approve`, `revise`, or None when it is neither."""
    return _DECISIONS.get(re.sub(r"[\s-]+", "_", value.strip().lower())) if isinstance(value, str) else None


REVIEW_TAIL = 20_000        # bounded: each try reads on from its brace


def review_decision(text: str):
    """The JSON decision that ends the answer, on one line or many; None when the answer does not end with one. Prose is
    not read. An approval after another "decision" is None too: it may be an example of the answer after a fix."""
    text = text.rstrip(" \t\r\n`*.")
    tail = text[-REVIEW_TAIL:]
    for start in re.finditer("{", tail):        # the outermost object first
        try:
            data, end = json.JSONDecoder(strict=False).raw_decode(tail, start.start())
        except (ValueError, RecursionError):
            continue
        if end == len(tail):
            decision = decision_word(data.get("decision"))
            before = text[:len(text) - end + start.start()]
            if not decision or decision == "approve" and re.search(r"""["']decision\\*["']\s*:""", before, re.I):
                return None
            return {**data, "decision": decision}
    return None


_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".psf",
              "dist", "build", ".mypy_cache", ".pytest_cache", ".rag", ".tox"}
_MAX_FILE_BYTES = 1_000_000


def tree_digest(ws: str):
    """Hash the workspace tree, bounded: skips dependency/runtime dirs and large files."""
    ws = str(ws)
    files: dict[str, str] = {}
    for root, dirs, names in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in names:
            p = pathlib.Path(root) / name
            try:
                if p.stat().st_size > _MAX_FILE_BYTES:
                    continue
                files[str(p.relative_to(ws))] = hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                continue
    return "sha256:" + hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(), list(files)


def clip(text: str, size: int) -> str:
    """At most `size` characters of the text: its start, how much was cut, and its end, where errors name their cause."""
    if len(text) <= size:
        return text
    keep = max(size - 40, 0)        # room for the mark
    head = keep // 2
    return f"{text[:head]} [... {len(text) - keep} characters cut ...] {text[len(text) - (keep - head):]}"


FEEDBACK_SIZE, FEEDBACK_SHARE = 8000, 400        # the share a long item always gets, so that its cut text still says something
_FIRST = re.compile(r"verify_command failed|the \w+ agent failed: |the review asked for changes: ")


def feedback_text(items: list) -> str:
    """The feedback in its own order. When it is too long, a short item stays whole and the long ones share the rest, so
    long notes never push out a test failure. With too many items the failures are kept first and advice is left out first."""
    texts = [str(i) for i in items]
    if len("; ".join(texts)) <= FEEDBACK_SIZE:
        return "; ".join(texts)
    ranked = sorted(range(len(texts)), key=lambda i: 0 if _FIRST.match(texts[i]) else 2 if texts[i].lower().startswith("advisory") else 1)
    room, kept, sizes = FEEDBACK_SIZE - 40, [], {}
    for i in ranked:
        least = min(len(texts[i]), FEEDBACK_SHARE) + 2
        if least > room:
            break
        kept.append(i)
        room -= least
    kept, left_out = sorted(kept), len(texts) - len(kept)
    room = FEEDBACK_SIZE - 40 - 2 * len(kept)
    for n, i in enumerate(sorted(kept, key=lambda i: len(texts[i]))):        # shortest first: what it does not use goes to the rest
        sizes[i] = min(len(texts[i]), room // (len(kept) - n))
        room -= sizes[i]
    out = [clip(texts[i], sizes[i]) for i in kept]
    return "; ".join(out + ([f"[{left_out} more findings left out]"] if left_out > 0 else []))


def build_prompt(task: dict) -> str:
    """Compose the role prompt: factory prompt (if provided) + goal + context."""
    role = task["role"]
    goal = task["goal"]
    ctx = task.get("context") or {}
    base = (ctx.get("prompt") or "").strip() or f"You are the {role.upper()} agent in a software factory."
    parts = [base, f"Goal: {goal}"]
    if ctx.get("spec"):
        parts.append("Spec: " + clip(json.dumps(ctx["spec"]), 2000))
    if ctx.get("acceptance"):
        parts.append("Acceptance: " + clip(json.dumps(ctx["acceptance"]), 1500))
    if task.get("feedback"):
        parts.append("Prior feedback: " + feedback_text(task["feedback"]))
    if role == "triage":
        parts.append('End with exactly one JSON line: {"decision":"spec"} (or "reject").')
    elif role == "spec":
        parts.append('End with exactly one JSON line: {"title": "...", "body": "...", "acceptance": ["..."]}.')
    elif role == "verify":
        parts.append('Inspect the current directory and end with exactly one JSON line: '
                     '{"passed": true|false, "findings": ["..."]}.')
    elif role == "review":
        parts.append('End with exactly one JSON line: '
                     '{"decision":"approve"|"revise", "notes":"...", "blocking": true|false}.')
    elif role == "implement":
        parts.append("Make the smallest correct change in the current directory. Do not commit. "
                     "End with a line: SUMMARY: <one sentence>.")
    # A command line cannot carry a NUL.
    return clean_text("\n\n".join(parts)).replace("\0", " ")


def command(harness: str, prompt: str, ws: str, model: str | None,
            out_file: str | None = None, permissions: str = "workspace") -> list[str]:
    if permissions not in PROFILES:
        raise ValueError(f"unknown permissions profile: {permissions}")
    if harness == "claude":
        if permissions == "full":
            cmd = ["claude", "-p", prompt, "--dangerously-skip-permissions",
                   "--output-format", "json"]
        else:
            mode = "acceptEdits" if permissions == "workspace" else "default"
            tools = CLAUDE_READONLY_TOOLS if permissions == "safe" else CLAUDE_TOOLS
            cmd = ["claude", "-p", prompt, "--permission-mode", mode, "--allowedTools", *tools,
                   "--output-format", "json"]
        if model:
            cmd += ["--model", model]
        return cmd
    if harness == "opencode":
        cmd = ["opencode", "run", "--dir", ws]
        if permissions in ("workspace", "full"):
            cmd += ["--auto"]
        cmd += ["--model", model or DEFAULT_MODEL["opencode"], prompt]
        return cmd
    if harness == "codex":
        if permissions == "full":
            cmd = ["codex", "exec", "--cd", ws, "--skip-git-repo-check",
                   "--dangerously-bypass-approvals-and-sandbox"]
        else:
            sandbox = "read-only" if permissions == "safe" else "workspace-write"
            cmd = ["codex", "exec", "--cd", ws, "--skip-git-repo-check", "--sandbox", sandbox]
        if model:
            cmd += ["-m", model]
        if out_file:
            cmd += ["-o", out_file]
        cmd += ["-"]  # prompt is read from stdin (last)
        return cmd
    raise ValueError(f"unknown harness: {harness}")


def run_task(task: dict, harness: str, *, model: str | None = None, timeout: int = 900,
             permissions: str = "workspace", runner=subprocess.run):
    ws = task.get("workspace") or os.getcwd()
    prompt = build_prompt(task)
    if harness == "codex":
        # codex reads the prompt from stdin and can write its last message to a file
        import tempfile
        fd, out_file = tempfile.mkstemp(prefix="psf-codex-", suffix=".txt")
        os.close(fd)
        try:
            cmd = command(harness, prompt, ws, model, out_file=out_file, permissions=permissions)
            p = runner(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=ws)
            try:
                out = pathlib.Path(out_file).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                out = ""
            return ws, p.returncode, out or (p.stdout or "").strip(), (p.stderr or "").strip()
        finally:
            try:
                os.unlink(out_file)
            except OSError:
                pass
    cmd = command(harness, prompt, ws, model, permissions=permissions)
    p = runner(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, cwd=ws)
    out = (p.stdout or "").strip()
    if harness == "claude":
        # `--output-format json` wraps the agent's final text in {"result": ...}
        try:
            wrapper = json.loads(out)
            if isinstance(wrapper, dict) and ("result" in wrapper or wrapper.get("type") == "result"):
                if wrapper.get("result") is None:       # no answer: what claude reports is the reason
                    return ws, p.returncode, "", (p.stderr or "").strip() or out
                out = str(wrapper["result"]).strip()
        except ValueError:
            pass
    return ws, p.returncode, out, (p.stderr or "").strip()


def handle(task: dict, harness: str, *, model: str | None = None, timeout: int = 900,
           permissions: str = "workspace") -> None:
    role = task["role"]
    ws, rc, out, err = run_task(task, harness, model=model, timeout=timeout, permissions=permissions)
    if rc == 0 and not out:
        emit(False, {"returncode": rc}, f"{harness} gave an empty answer" + (f": {err[-300:]}" if err else ""))
    if role == "implement":
        digest, files = tree_digest(ws)
        emit(rc == 0, {"artifact_digest": digest, "files": files, "returncode": rc},
             out.strip().splitlines()[-1] if out.strip() else err[-200:])
    # Fail closed: a harness that exited non-zero is an infrastructure failure, not
    # an agent verdict. Never let it masquerade as a passing triage/spec/verify/review.
    if rc != 0:
        emit(False, {"returncode": rc}, (err.strip() or out.strip() or f"harness exited {rc}")[-400:])
    data = last_json(out)
    if role == "triage":
        emit(True, data or {"decision": "spec"}, out[-200:])
    if role == "spec":
        emit(True, data or {"title": task["goal"], "body": out[:500], "acceptance": []}, out[-200:])
    if role == "verify":
        passed = bool((data or {}).get("passed"))
        emit(passed, {"passed": passed, "findings": (data or {}).get("findings", [])}, out[-200:])
    if role == "review":
        data = review_decision(out)
        if not data:
            if len(out) > REVIEW_TAIL:
                emit(False, {}, f"no clear decision in the review of {len(out)} characters. The decision that ends it must fit in the last "
                                f"{REVIEW_TAIL}, with no other decision before an approval: ...{out[-60:]}")
            emit(False, {}, f"no clear decision in the review: {out[-200:]}")
        emit(True, data, out[-200:])
    emit(False, {}, f"unknown role {role}")


def main(harness: str, argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    model = None
    permissions = os.environ.get("PSF_PERMISSIONS", "workspace")
    timeout = int(os.environ.get("PSF_TIMEOUT", "900"))
    for i, a in enumerate(argv):
        if a in ("--model", "-m") and i + 1 < len(argv):
            model = argv[i + 1]
        if a == "--timeout" and i + 1 < len(argv):
            timeout = int(argv[i + 1])
        if a == "--permissions" and i + 1 < len(argv):
            permissions = argv[i + 1]
    if model is None:
        model = os.environ.get("PSF_MODEL") or None
    task = json.load(sys.stdin)
    handle(task, harness, model=model, timeout=timeout, permissions=permissions)
