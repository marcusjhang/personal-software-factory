"""The shared SDLC template: render it for a repo, install or upgrade it, and check it for drift.

Every installed file has an owner, recorded in `sdlc.lock.json`:

- vendored: the template's bytes. A local edit is drift, and `doctor` fails on it.
- managed:  the template's text plus the repo's own edits. An upgrade merges three ways.
- block:    one marked part of a file (or one hook entry in a JSON file). The rest belongs to the repo.
- seeded:   written once as a start. From then on it belongs to the repo and is never changed or checked, only required.

Everything not in the lock belongs to the repo. `install` plans everything first and writes nothing if any file
would lose local work. This is separate from `psf.lock.json`, which tracks the optional `factory/` pipeline.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .adapter import ADAPTER_REL, DEFAULT_REMOTE, Adapter, load_adapter
from .upgrade import _merge

LOCK_REL = "sdlc.lock.json"
LOCK_SCHEMA = "psf.sdlc-lock/v1"
TEMPLATE = Path(__file__).parent / "template"
VENDORED, MANAGED, BLOCK, SEEDED = "vendored", "managed", "block", "seeded"
SETTINGS_REL = ".claude/settings.json"
HOOK_COMMAND = 'python3 "$CLAUDE_PROJECT_DIR"/scripts/pr-gate/pr_gate.py hook'
BLOCK_HEADINGS = ("# AGENTS.md", "# Code review rules", "# How changes get made")
BEGIN, END = "<!-- psf:begin sdlc -->", "<!-- psf:end sdlc -->"


class TemplateError(Exception):
    pass


@dataclass
class Item:
    path: str
    owner: str
    text: str            # whole file, or only the block
    heading: str = ""    # first line of a block's file when it does not exist yet


@dataclass
class Plan:
    writes: dict[str, str] = field(default_factory=dict)
    deletes: list[str] = field(default_factory=list)
    actions: list[tuple[str, str]] = field(default_factory=list)   # (action, path)
    problems: list[str] = field(default_factory=list)
    lock: dict = field(default_factory=dict)


def template_version() -> str:
    return (TEMPLATE / "VERSION").read_text().strip()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _template(name: str) -> str:
    return (TEMPLATE / "files" / name).read_text(encoding="utf-8")


def _verify_skill(a: Adapter) -> str:
    how = dict(part.split("\n", 1) for part in _template("verify-how.md").split("=== ")[1:])[a.kind].strip()
    shots = f"Name each screenshot `<surface>-<flow>.png`. Every surface needs one: {', '.join(a.surfaces)}." \
        if a.screenshots else "Save the commands you ran and their full output."
    return _template("verify-common.md").replace("@@HOW@@", how).replace("@@SHOTS@@", shots) \
        .replace("@@VERIFY@@", f"verify-{a.project}").replace("@@PROJECT@@", a.project)


def render(a: Adapter) -> list[Item]:
    """Every file the template puts in this repo, with its owner."""
    sdlc = _template("sdlc-block.md")
    # With more than one remote, `gh` may pick the wrong repo, so the commands name it.
    repo = "" if a.remote == DEFAULT_REMOTE else " --repo <owner/name>"
    checks = [f"`{c}`" for c in a.check] or [f"CI check `{c}` on the head commit" for c in a.ci_checks]
    for key, value in {
        "@@KIND@@": a.kind,
        "@@REMOTE@@": a.remote,
        "@@REPO@@": repo,
        "@@VERIFY@@": f"verify-{a.project}",
        "@@CHECK@@": ", then ".join(checks),
        "@@SURFACES@@": ", ".join(a.surfaces),
        "@@SCREENSHOTS@@": (f"Each needs a screenshot named `<surface>-<flow>.png`, for example `{a.surfaces[0]}-home.png`."
                            if a.screenshots else "Keep the commands and their output as evidence."),
        "@@SURFACE_FLAGS@@": " ".join(f"--surface {s}" for s in a.surfaces),
    }.items():
        sdlc = sdlc.replace(key, value)
    items = [
        Item("scripts/pr-gate/pr_gate.py", VENDORED, _template("pr_gate.py")),
        Item("scripts/pr-gate/release.py", VENDORED, _template("release.py")),
        Item(".claude/skills/ship-change/SKILL.md", VENDORED,
             _template("ship-skill.md").replace("@@VERIFY@@", f"verify-{a.project}").replace("@@REPO@@", repo)),
        Item(f".claude/skills/verify-{a.project}/SKILL.md", SEEDED, _verify_skill(a)),
        Item("scripts/pr-gate/config.json", VENDORED, json.dumps(a.gate_config(), indent=2) + "\n"),
        Item(".github/PULL_REQUEST_TEMPLATE.md", MANAGED, _template("PULL_REQUEST_TEMPLATE.md")),
        Item(".github/PULL_REQUEST_TEMPLATE/tiny.md", MANAGED, _template("tiny.md")),
        Item("AGENTS.md", BLOCK, _template("agents-block.md"), "# AGENTS.md"),
        Item("REVIEW.md", BLOCK, _template("review-block.md"), "# Code review rules"),
        Item("docs/SDLC.md", BLOCK, sdlc, "# How changes get made"),
        Item(SETTINGS_REL, BLOCK, HOOK_COMMAND),
    ]
    if a.runner == "actions":
        items.append(Item(".github/workflows/pr-gate.yml", VENDORED, _template("pr-gate.yml")))
    return items


# --- blocks -------------------------------------------------------------------------------------------------------

def find_block(text: str) -> tuple[int, int] | None:
    """Offsets of the block's content. None when there is no block; an error when the markers are damaged."""
    begins, ends = text.count(BEGIN), text.count(END)
    if begins == 0 and ends == 0:
        return None
    start, stop = text.find(BEGIN) + len(BEGIN), text.find(END)
    if begins != 1 or ends != 1 or stop < start:
        raise TemplateError("damaged psf:begin/psf:end markers")
    return start, stop


def set_block(text: str | None, item: Item) -> str:
    content = f"\n{item.text.strip()}\n"
    if text is None:
        return f"{item.heading}\n\n{BEGIN}{content}{END}\n"
    at = find_block(text)
    if at:
        return text[:at[0]] + content + text[at[1]:]
    return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"{BEGIN}{content}{END}\n"


def drop_block(text: str) -> str | None:
    """The file without the block. None when nothing of the repo's own is left."""
    at = find_block(text)
    if at is None:
        return text
    before, after = text[:at[0] - len(BEGIN)].rstrip("\n"), text[at[1] + len(END):].lstrip("\n")
    rest = "\n\n".join(part for part in (before, after) if part.strip())
    own = [line for line in rest.splitlines() if line.strip()]
    return None if not own or own in ([h] for h in BLOCK_HEADINGS) else rest.rstrip("\n") + "\n"


def drop_hook(text: str) -> str | None:
    data = _settings(text)
    kept = []
    for entry in data.get("hooks", {}).get("PreToolUse", []):
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(hooks, list) and any(isinstance(h, dict) and h.get("command") == HOOK_COMMAND for h in hooks):
            hooks = [h for h in hooks if not (isinstance(h, dict) and h.get("command") == HOOK_COMMAND)]
            if hooks:
                kept.append({**entry, "hooks": hooks})
        else:
            kept.append(entry)
    if kept == data.get("hooks", {}).get("PreToolUse", []):
        return text
    data["hooks"]["PreToolUse"] = kept
    if not kept:
        del data["hooks"]["PreToolUse"]
    if not data["hooks"]:
        del data["hooks"]
    return _dump(data, text) if data else None


def _settings(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        raise TemplateError("not valid JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict) \
            or not isinstance(data.get("hooks", {}).get("PreToolUse", []), list):
        raise TemplateError("unexpected `hooks` shape")
    return data


def _dump(data: dict, like: str = "") -> str:
    """JSON with the indent and last line break of the text it replaces."""
    indent = re.search(r"^([ \t]+)\S", like, re.M)
    one_line = like.strip() not in ("", "{}") and "\n" not in like.strip()
    text = json.dumps(data, indent=None if one_line else indent.group(1) if indent else 2, ensure_ascii=False)
    return text + ("\n" if not like or like.endswith("\n") else "")


def has_hook(text: str) -> bool:
    """The gate hook is present under a matcher that covers Bash."""
    for entry in _settings(text).get("hooks", {}).get("PreToolUse", []):
        if isinstance(entry, dict) and entry.get("matcher") in ("Bash", "*", "", None):
            hooks = entry.get("hooks")
            if isinstance(hooks, list) and any(
                    isinstance(h, dict) and h.get("command") == HOOK_COMMAND and h.get("type") == "command" for h in hooks):
                return True
    return False


def add_hook(text: str | None) -> str:
    if text is not None and has_hook(text):
        return text
    data = _settings(text) if text is not None else {}
    data.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
        {"matcher": "Bash", "hooks": [{"type": "command", "command": HOOK_COMMAND}]})
    return _dump(data, text or "")


# --- lock ---------------------------------------------------------------------------------------------------------

def read_lock(root: Path) -> dict | None:
    path = root / LOCK_REL
    if not path.is_file():
        return None
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise TemplateError(f"{LOCK_REL} is not valid JSON") from None
    files = lock.get("files") if isinstance(lock, dict) else None
    if not isinstance(files, dict) or lock.get("schema") != LOCK_SCHEMA:
        raise TemplateError(f"{LOCK_REL} is not a {LOCK_SCHEMA} lock; was it written by a newer psf?")
    for rel, entry in files.items():
        parts = PurePosixPath(rel)
        if parts.is_absolute() or ".." in parts.parts or "\\" in rel:
            raise TemplateError(f"{LOCK_REL} names a path outside the repo: {rel}")
        if not isinstance(entry, dict) or entry.get("owner") not in (VENDORED, MANAGED, BLOCK, SEEDED) \
                or not isinstance(entry.get("sha256"), str) \
                or (entry["owner"] == MANAGED and not isinstance(entry.get("base"), str)):
            raise TemplateError(f"{LOCK_REL} has a malformed entry for {rel}")
    return lock


def _read(root: Path, rel: str) -> str | None:
    path = root / rel
    if not path.resolve().is_relative_to(root.resolve()):
        raise TemplateError("is a link that leaves the repo")
    if path.is_dir():
        raise TemplateError("is a folder")
    try:
        return path.read_bytes().decode("utf-8") if path.exists() else None
    except UnicodeDecodeError:
        raise TemplateError("is not UTF-8 text") from None


# --- install ------------------------------------------------------------------------------------------------------

def _plan_item(item: Item, mine: str | None, old: dict | None, force: bool, keep_mine: bool) -> tuple[str, str | None]:
    """(action, new file text or None for no write). Raises when the repo's own work would be lost."""
    if item.path == SETTINGS_REL:
        new = add_hook(mine)
    elif item.owner == SEEDED:
        new = item.text if mine is None else mine
    elif item.owner == BLOCK:
        at = find_block(mine) if mine is not None else None
        if at and not force:
            inside = mine[at[0]:at[1]].strip()
            if inside != item.text.strip() and (old is None or sha(inside) != old["sha256"]):
                raise TemplateError("was edited inside the psf block; move the edit outside it, or use --force")
        new = set_block(mine, item)
    elif mine is None or mine == item.text:
        new = item.text
    elif force:
        new = item.text
    elif item.owner == VENDORED:
        if old is None:
            raise TemplateError("already exists and is not from the template; move it, or use --force to replace it")
        if sha(mine) != old["sha256"]:
            raise TemplateError("was edited locally, but the template owns it; undo the edit, or use --force")
        new = item.text
    else:
        if old is None or old["owner"] != MANAGED:
            new, conflict = mine, True
        else:
            new, conflict = _merge(mine, old["base"], item.text, item.path)
        if conflict and not keep_mine:
            raise TemplateError("clashes with the template; use --keep-mine to keep yours, or --force to replace it")
        if conflict:
            new = mine
    if new == mine:
        return "unchanged", None
    return ("added" if mine is None else "updated"), new


def plan_install(root: Path, *, force: bool = False, keep_mine: bool = False) -> Plan:
    root = Path(root)
    adapter, lock, plan = load_adapter(root), read_lock(root), Plan()
    before = lock["files"] if lock else {}
    items = render(adapter)
    files = {}
    for item in items:
        try:
            action, text = _plan_item(item, _read(root, item.path), before.get(item.path), force, keep_mine)
        except TemplateError as e:
            plan.problems.append(f"{item.path} {e}")
            continue
        plan.actions.append((action, item.path))
        if text is not None:
            plan.writes[item.path] = text
        files[item.path] = {"owner": item.owner,
                            "sha256": _item_sha(item)}
        if item.owner == MANAGED:
            files[item.path]["base"] = item.text
    for rel in sorted(set(before) - {i.path for i in items}):     # the template no longer has this file
        try:
            mine = _read(root, rel)
        except TemplateError as e:
            plan.problems.append(f"{rel} {e}")
            continue
        if mine is not None and before[rel]["owner"] in (VENDORED, MANAGED) and sha(mine) == before[rel]["sha256"]:
            plan.deletes.append(rel)
            plan.actions.append(("removed", rel))
        else:
            plan.actions.append(("released", rel))                # edited or shared: it is the repo's file now
    plan.lock = {"schema": LOCK_SCHEMA, "template": template_version(), "adapter_sha256": _adapter_sha(root),
                 "files": files}
    return plan


def _adapter_sha(root: Path) -> str:
    return hashlib.sha256((root / ADAPTER_REL).read_bytes()).hexdigest()


def plan_remove(root: Path) -> Plan:
    """Take the template out again. Edited and seeded files stay, as the repo's own."""
    root, plan = Path(root), Plan()
    lock = read_lock(root)
    if lock is None:
        raise TemplateError("the SDLC template is not installed here")
    for rel, entry in sorted(lock["files"].items()):
        mine = _read(root, rel)
        if mine is None:
            continue
        action = "kept"
        if rel == SETTINGS_REL:
            new = drop_hook(mine)
        elif entry["owner"] == BLOCK:
            at = find_block(mine)
            own_edit = at is not None and sha(mine[at[0]:at[1]].strip()) != entry["sha256"]
            new = mine if own_edit else drop_block(mine)
        else:
            new = None if entry["owner"] != SEEDED and sha(mine) == entry["sha256"] else mine
        if new is None:
            plan.deletes.append(rel)
            action = "removed"
        elif new != mine:
            plan.writes[rel] = new
            action = "updated"
        plan.actions.append((action, rel))
    plan.deletes += [rel for rel in (LOCK_REL, ADAPTER_REL) if (root / rel).exists()]
    plan.actions += [("removed", rel) for rel in plan.deletes if rel in (LOCK_REL, ADAPTER_REL)]
    return plan


def remove(root: Path) -> Plan:
    plan = plan_remove(root)
    _apply(Path(root), plan.writes, plan.deletes)
    return plan


def install(root: Path, *, force: bool = False, keep_mine: bool = False) -> Plan:
    """Apply a plan completely or not at all."""
    root = Path(root)
    plan = plan_install(root, force=force, keep_mine=keep_mine)
    if plan.problems:
        return plan
    _apply(root, {**plan.writes, LOCK_REL: json.dumps(plan.lock, indent=2, sort_keys=True) + "\n"}, plan.deletes)
    return plan


def _apply(root: Path, writes: dict[str, str], deletes: list[str]) -> None:
    touched = [*writes, *deletes]
    backup = {rel: (root / rel).read_bytes() if (root / rel).exists() else None for rel in touched}
    try:
        for rel, text in writes.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
        for rel in deletes:
            (root / rel).unlink()
    except OSError as e:
        for rel, data in backup.items():
            if data is not None:
                (root / rel).write_bytes(data)
            elif (root / rel).exists():
                (root / rel).unlink()
        raise TemplateError(f"nothing was changed: {e}") from e
    for rel in deletes:                    # drop folders this emptied
        folder = (root / rel).parent
        while folder != root:
            if folder.is_dir():
                if any(folder.iterdir()):
                    break
                folder.rmdir()
            folder = folder.parent


# --- names that differ only in case -------------------------------------------------------------------------------

def _other_case(root: Path, rel: str) -> bool:
    """On a disk that ignores case, this path lands in a folder or file that is spelled differently."""
    folder = root
    for part in PurePosixPath(rel).parts:
        try:
            names = os.listdir(folder)
        except OSError:
            return False
        if part not in names:
            return (folder / part).exists()
        folder /= part
    return False


def case_clash(root: Path, paths) -> str | None:
    """Git records the spelling that is on disk (`Scripts/pr-gate`), but GitHub and the gate look for the exact path."""
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, errors="surrogateescape").stdout
    tracked = set(git("ls-files", "-z").split("\0"))
    # With this setting git follows the spelling it already has for a folder, whatever the disk says now.
    follows = git("config", "--type=bool", "core.ignorecase").strip() == "true"
    files, folders = {}, {}
    for t in tracked if follows else ():
        files.setdefault(t.lower(), set()).add(t)
        for parent in PurePosixPath(t).parents:
            folders.setdefault(str(parent).lower(), set()).add(str(parent))

    def clashes(rel: str) -> bool:
        if files.get(rel.lower(), set()) - {rel}:
            return True
        return rel not in tracked and (_other_case(root, rel) or any(
            folders.get(str(p).lower(), set()) - {str(p)} for p in PurePosixPath(rel).parents))
    todo = [rel for rel in sorted(paths) if clashes(rel)]
    if not todo:
        return None
    lower = {rel.lower() for rel in todo}
    wrong = sorted(t for t in tracked - set(todo) if t.lower() in lower)
    drop = f"git rm -q -f --cached -- {shlex.join(wrong)} && " if wrong else ""
    return ("this repo spells a folder or file differently (such as `Scripts` for `scripts`), so git would record these paths in a way "
            f"the gate cannot find. Run this once at the root of the repo, then commit:\n    {drop}git -c core.ignorecase=false update-index --add -- {shlex.join(todo)}")


# --- doctor -------------------------------------------------------------------------------------------------------

@dataclass
class Finding:
    level: str      # error | info
    path: str
    message: str


def _imports(path: Path, target: Path) -> bool:
    """Does this file import the target, itself or through others? Claude Code follows four hops.

    Imports resolve from the file's own folder and do not count inside code.
    """
    target, now, seen = target.resolve(), {path}, set()
    for _hop in range(4):
        found = set()
        for file in now:
            try:
                text = file.read_text(encoding="utf-8", errors="replace")
            except OSError:                    # a dead link, a folder or an unreadable file imports nothing
                continue
            text = re.sub(r"(?ms)^\s*(```|~~~).*?^\s*\1|`[^`\n]*`", "", text)
            for ref in re.findall(r"(?:^|(?<=\s))@(\S+)", text):
                try:
                    found.add((file.parent / ref.rstrip(".,;:)")).resolve())
                except (OSError, RuntimeError, ValueError):     # a link that points to itself, or no path at all
                    continue
        if target in found:
            return True
        seen |= now
        now = found - seen
    return False


def unread_rules(root: Path) -> str | None:
    """Claude Code reads AGENTS.md by itself only when the repo has no CLAUDE.md. A personal CLAUDE.local.md is not judged."""
    root = Path(root)
    rules = root / "AGENTS.md"
    files = {rel: root / rel for rel in ("CLAUDE.md", ".claude/CLAUDE.md") if (root / rel).is_file()}
    if not files or any(p.resolve() == rules.resolve() or _imports(p, rules) for p in files.values()):
        return None
    rel = next(iter(files))
    line = "@AGENTS.md" if rel == "CLAUDE.md" else "@../AGENTS.md"
    return f"{rel} hides AGENTS.md from Claude Code; add the line `{line}` to it"


def doctor(root: Path) -> list[Finding]:
    """Read-only. Any error means the installed template is not what the lock says."""
    root = Path(root)
    try:
        lock = read_lock(root)
    except TemplateError as e:
        return [Finding("error", LOCK_REL, str(e))]
    if lock is None:
        return [Finding("error", LOCK_REL, "the SDLC template is not installed; run `psf template init`")]
    out, adapter = [], None
    clash = case_clash(root, lock["files"])
    if clash:
        out.append(Finding("error", "scripts/pr-gate/pr_gate.py" if "scripts/pr-gate/pr_gate.py" in clash else LOCK_REL, clash))
    if unread_rules(root):
        out.append(Finding("error", "AGENTS.md", unread_rules(root)))
    try:
        adapter = load_adapter(root)
        if _adapter_sha(root) != lock.get("adapter_sha256"):
            out.append(Finding("error", ADAPTER_REL, "changed since the last install; run `psf template install`"))
            adapter = None
    except (ValueError, OSError) as e:
        out.append(Finding("error", ADAPTER_REL, str(e)))
    for rel, entry in sorted(lock["files"].items()):
        try:
            message = _drift(rel, entry, _read(root, rel))
        except TemplateError as e:
            message = str(e)
        if message:
            out.append(Finding("error", rel, message))
        elif entry["owner"] == MANAGED and _read(root, rel) != entry["base"]:
            out.append(Finding("info", rel, "has local edits (kept on upgrade)"))
        if entry["owner"] == MANAGED:
            lost = _lost_headings(entry["base"], _read(root, rel) or "")
            if lost:
                out.append(Finding("info", rel, f"lacks headings the pr-gate requires: {', '.join(lost)}"))
    if adapter and lock.get("template") == template_version():
        # The lock itself can be edited. With the same template at hand, compare it with what it should say.
        # A seeded file's hash only says how it started, which an older template may have done differently.
        want = {i.path: (i.owner, i.owner == SEEDED or _item_sha(i)) for i in render(adapter)}
        have = {rel: (e["owner"], e["owner"] == SEEDED or e["sha256"]) for rel, e in lock["files"].items()}
        for rel in sorted(set(want) | set(have)):
            if want.get(rel) != have.get(rel):
                out.append(Finding("error", LOCK_REL, f"is wrong about {rel}; run `psf template install --force`"))
    if lock.get("template") != template_version():
        out.append(Finding("info", LOCK_REL, f"template {lock.get('template')} is installed and this psf has {template_version()}, "
                                             "so the lock itself was not checked; run `psf template install` to upgrade"))
    return out


def _item_sha(item: Item) -> str:
    return sha(item.text.strip() if item.owner == BLOCK else item.text)


def _lost_headings(base: str, mine: str) -> list[str]:
    headings = [line[3:].strip() for line in base.splitlines() if line.startswith("## ")]
    return [h for h in headings if f"## {h}".lower() not in (line.strip().lower() for line in mine.splitlines())]


def _drift(rel: str, entry: dict, mine: str | None) -> str | None:
    if mine is None:
        return "is missing; run `psf template install`"
    if rel == SETTINGS_REL:
        return None if has_hook(mine) else "the pr-gate hook is missing"
    if entry["owner"] == SEEDED:
        return None
    if entry["owner"] == VENDORED:
        return None if sha(mine) == entry["sha256"] else "was edited, but the template owns it; undo it, or run `psf template install --force`"
    if entry["owner"] == BLOCK:
        at = find_block(mine)
        if at is None:
            return "the psf block is missing"
        return None if sha(mine[at[0]:at[1]].strip()) == entry["sha256"] else \
            "was edited inside the psf block; undo it, or run `psf template install --force`"
    marks = ("<<<<<<< ", ">>>>>>> ")
    return "has unresolved conflict markers" if any(l.startswith(marks) for l in mine.splitlines()) else None
