"""Command-line interface for the Personal Software Factory."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__
from .audit import FAIL, WARN, run_audit
from .bench import run_benchmark
from .events import EventLog
from .foreman import Foreman
from .improve import run_improvement
from .scaffold import (DEFAULT_UPSTREAM, Lock, digest, factory_file,
                       render_template, write_lock, write_scaffold)
from .schema import FactoryError, load as load_factory, read_for_change
from .state import GateError, Workflow

DEFAULT_FACTORY = "factory"
DEFAULT_LEDGER = ".psf/factory.db"

def _factory_here(factory: str) -> Path | None:
    """The factory of a feedback command. In a subfolder the one of the repo counts: it may hold an opt-out. None: no factory."""
    path = Path(factory)
    if path != Path(DEFAULT_FACTORY) or factory_file(path).exists():
        return path
    here = Path.cwd()
    while not (here / ".git").exists() and here != here.parent:
        here = here.parent
        if factory_file(here / DEFAULT_FACTORY).is_file():
            return here / DEFAULT_FACTORY
    return None


def _feedback_cfg(args) -> tuple[str | None, str]:
    path = _factory_here(args.factory)
    if path is None:
        return None, "hint"
    factory = load_factory(path)        # a broken file is an error for the same reason
    fb = getattr(factory, "feedback", {}) or {}
    mode = fb.get("mode") or ("auto" if fb.get("publish") else "hint")
    return fb.get("upstream"), mode


def _set_feedback(*, mode: str | None = None, upstream: str | None = None,
                  factory_path: str = "factory") -> Path:
    import re

    import yaml

    p = factory_file(_factory_here(factory_path) or factory_path)
    raw = read_for_change(p, "feedback")
    fb = raw["feedback"]
    if mode is not None:
        fb["mode"] = mode
        fb.pop("publish", None)
    if upstream is not None:
        fb["upstream"] = upstream
    text = yaml.safe_dump(raw, sort_keys=False)
    # YAML 1.1 parses bare `off`/`on` as booleans; keep mode a string.
    text = re.sub(r"(?m)^(\s*mode:\s*)(off|on|hint|auto)\s*$", r"\1'\2'", text)
    p.write_text(text)
    return p


def _worktree_repo(work_id: str) -> Path:
    """Where `psf run --git` put this item's worktree: the cwd (as run uses), else
    the git top level; the cwd when neither has it."""
    cwd = Path.cwd()
    if (cwd / ".psf" / "worktrees" / work_id).exists():
        return cwd
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = Path(top.stdout.strip()) if top.returncode == 0 and top.stdout.strip() else None
    if root is not None and (root / ".psf" / "worktrees" / work_id).exists():
        return root
    # Anywhere else: ask git where the item's branch is checked out.
    wl = subprocess.run(["git", "worktree", "list", "--porcelain"], capture_output=True, text=True)
    path = None
    for line in wl.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/psf/{work_id}" and path is not None:
            if path.name == work_id and path.parent.name == "worktrees" and path.parent.parent.name == ".psf":
                return path.parents[2]
    return cwd


def _load(args) -> tuple:
    factory = load_factory(args.factory)
    ledger = Path(args.ledger)
    log = EventLog(ledger)
    return factory, log, Workflow(log)


def _ignore_runtime() -> bool:
    """Make git ignore `.psf/`, unless some ignore rule already covers it."""
    ignored = subprocess.run(["git", "check-ignore", "-q", ".psf/factory.db"], capture_output=True)
    if ignored.returncode == 0:
        return False
    path = Path(".gitignore")
    text = path.read_text() if path.exists() else ""
    if any(line.strip() in (".psf", ".psf/", "/.psf", "/.psf/") for line in text.splitlines()):
        return False
    path.write_text(text + ("" if not text or text.endswith("\n") else "\n") + ".psf/\n")
    return True


def cmd_init(args) -> int:
    root = Path(args.factory)
    if root.exists() and any(root.iterdir()) and not args.force:
        print(f"refusing to overwrite existing {root} (use --force)", file=sys.stderr)
        return 2

    # Feedback consent is chosen at install time and changeable anytime.
    upstream = args.upstream or DEFAULT_UPSTREAM
    fb_mode = args.feedback
    if fb_mode is None:
        if sys.stdin.isatty():
            try:
                ans = input("Share anonymous usage feedback upstream? [off/hint/auto] (hint): ").strip().lower()
            except EOFError:
                ans = ""
            fb_mode = ans if ans in ("off", "hint", "auto") else "hint"
        else:
            fb_mode = "hint"

    # Autonomy mode is chosen at install and switchable anytime (`psf mode`).
    mode = args.mode
    if mode is None:
        if sys.stdin.isatty():
            try:
                ans = input("Autonomy mode? [hitl = you approve; yolo = autonomous] (hitl): ").strip().lower()
            except EOFError:
                ans = ""
            mode = ans if ans in ("hitl", "yolo") else "hitl"
        else:
            mode = "hitl"

    (root / "agents").mkdir(parents=True, exist_ok=True)
    write_scaffold(root, Path("."), upstream, fb_mode, mode, force=True)
    Path(".psf").mkdir(exist_ok=True)
    if _ignore_runtime():
        print("added .psf/ to .gitignore (local ledger and worktrees; never commit it)")
    from .evaluation import ensure_eval_dir

    ensure_eval_dir("eval")
    # Pin the template we just installed: the base for any future `psf upgrade`.
    files = render_template(upstream, fb_mode, mode)
    write_lock(Path("."), Lock(revision=f"psf {__version__}",
                               template_digest=digest(files), base=files).stamp())
    print(f"initialized factory in {root}/  (agents/, factory.yml, eval/)")
    print(f"autonomy: mode={mode}  (switch anytime: `psf mode hitl|yolo`)")
    print(f"feedback: mode={fb_mode} upstream={upstream}  (change with `psf feedback opt-out|opt-in`)")
    print(f"template pinned: {digest(files)[:19]}…  (update later with `psf upgrade`)")
    print("next: psf validate && psf run \"<your goal>\"")
    return 0


def cmd_upgrade(args) -> int:
    from .upgrade import run_upgrade

    try:
        rep = run_upgrade(".", args.factory, source=args.from_dir, revision=args.to,
                          pretend=args.pretend, check=args.check, force=args.force,
                          verify=not args.no_verify, resolved=args.resolved)
    except (FileNotFoundError, ValueError) as e:
        print(f"upgrade: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        verb = "would change" if (args.pretend or args.check) else ("applied" if rep.applied else "not applied")
        print(f"upgrade {rep.revision}: {verb}  (base {rep.base_digest[:19] or '(none)'} -> target {rep.target_digest[:19]})")
        for c in rep.changes:
            flag = " [CONFLICT]" if c.conflict else ""
            print(f"  {c.action:9} {c.path}{flag}")
        for n in rep.notes:
            print(f"  note: {n}")
        if not rep.changes and not (args.resolved and not rep.applied):
            print("  up to date")
    if args.check:
        return 1 if rep.drifted else 0
    if rep.conflict and not args.force:
        return 1
    if not rep.applied and rep.drifted and not (args.pretend or args.check):
        return 2
    if args.resolved and not rep.applied and not (args.pretend or args.check):
        return 1                           # refused: the conflict is still unresolved
    return 0


def cmd_template(args) -> int:
    """The shared SDLC template: init | install | doctor | remove."""
    from . import adapter as ad, sdlc

    root, created = Path("."), None
    try:
        if args.force and args.keep_mine:
            raise sdlc.TemplateError("choose one of --force and --keep-mine")
        if args.action == "init" and args.dry_run:
            raise sdlc.TemplateError("--dry-run works with install, not init")
        if args.action != "doctor" and not (root / ".git").exists():
            raise sdlc.TemplateError("run this at the root of a git repository")
        if args.action == "doctor":         # read-only, so it may also run from a folder inside the repo
            here = root.resolve()
            root = next((p for p in (here, *here.parents) if (p / ".git").exists()), root)
            found = sdlc.doctor(root)
            errors = [f for f in found if f.level == "error"]
            if args.json:
                print(json.dumps({"healthy": not errors, "findings": [vars(f) for f in found]}, indent=2))
            else:
                for f in found:
                    print(f"  {f.level:5} {f.path}: {f.message}")
                partly = any("was not checked" in f.message for f in found)
                print(f"template doctor: {'drift' if errors else 'no drift found, lock not checked' if partly else 'healthy'}")
            return 1 if errors else 0
        if args.action == "init":
            path = root / ad.ADAPTER_REL
            if path.exists():
                raise sdlc.TemplateError(f"{ad.ADAPTER_REL} exists; edit it, then run `psf template install`")
            if not args.kind or not args.check:
                raise sdlc.TemplateError("init needs --kind and at least one --check command")
            name = args.project or re.sub(r"[^a-z0-9]+", "-", root.resolve().name.lower()).strip("-")
            text = ad.starter(name, args.kind, args.check, args.runner)
            ad.parse_adapter(text)
            path.write_text(text, encoding="utf-8")
            created = path
        if args.action == "remove":
            plan = sdlc.plan_remove(root) if args.dry_run else sdlc.remove(root)
            for action, path in plan.actions:
                print(f"  {action:8} {path}")
            print("template: " + ("nothing removed yet (dry run)" if args.dry_run else "removed; review the diff and commit"))
            return 0
        if args.dry_run:
            plan = sdlc.plan_install(root, force=args.force, keep_mine=args.keep_mine)
        else:
            plan = sdlc.install(root, force=args.force, keep_mine=args.keep_mine)
        if args.action == "init":
            if not plan.problems:
                print(f"wrote {ad.ADAPTER_REL}")
                created = None
    except (sdlc.TemplateError, ad.AdapterError, OSError) as e:
        print(f"template: {e}", file=sys.stderr)
        return 2
    finally:
        if created:                        # init failed: leave nothing behind
            created.unlink()
    if plan.problems:
        for problem in plan.problems:
            print(f"  blocked  {problem}", file=sys.stderr)
        print("template: nothing was written", file=sys.stderr)
        return 1
    for action, path in plan.actions:
        if action != "unchanged":
            print(f"  {action:8} {path}")
    print(f"template {plan.lock['template']}: {'planned' if args.dry_run else 'installed'}")
    if ("updated", "scripts/pr-gate/config.json") in plan.actions:
        print("If the project check changed, the PR needs `Check changed: <old, new and why>` under Verification.")
    if sdlc.unread_rules(root):
        print(f"To do: {sdlc.unread_rules(root)}")
    clash = None if args.dry_run else sdlc.case_clash(root, plan.lock["files"])
    if clash:
        print(f"To do: {clash}")
    return 0


def cmd_validate(args) -> int:
    try:
        factory = load_factory(args.factory)
    except FactoryError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"valid: {factory.name} — roles {sorted(factory.agents)} runner={factory.runner}")
    return 0


def cmd_improve(args) -> int:
    factory = load_factory(args.factory)
    # YOLO mode promotes automatically (still eval/audit/canary gated); HITL needs --promote.
    promote = args.promote or (factory.autonomous and not args.rollback)
    cand = args.candidate
    if cand is not None and str(cand).isdigit():
        cand = int(cand)
    r = run_improvement(args.factory, args.ledger, promote=promote, rollback=args.rollback,
                        field=args.field, candidate=cand)
    if args.rollback:
        print("rolled back" if r.rolled_back else "nothing to roll back")
        return 0 if r.rolled_back else 1
    p = r.proposal
    print(f"proposal: {p.field} {p.current} -> {p.candidate}  ({p.reason})")
    for n in r.notes:
        print(f"  {n}")
    if r.promoted:
        print("status: PROMOTED — the factory improved itself with human authorization")
        return 0
    if not r.actionable:
        print("status: no actionable improvement — no human action needed")
        return 0
    return 10  # recommendation made, awaiting human authorization


def _set_mode(mode: str, factory_path: str = "factory") -> Path:
    if mode not in ("hitl", "yolo"):
        raise ValueError("mode must be hitl or yolo")
    import yaml

    p = factory_file(factory_path)
    raw = read_for_change(p)
    raw["mode"] = mode
    # yolo/hitl are not YAML booleans, but quote for safety/consistency
    text = yaml.safe_dump(raw, sort_keys=False)
    import re
    text = re.sub(r"(?m)^(mode:\s*)(hitl|yolo)\s*$", r"\1'\2'", text)
    p.write_text(text)
    return p


def cmd_mode(args) -> int:
    if args.value:
        _set_mode(args.value, args.factory)
        print(f"autonomy mode set to {args.value}  (hitl = you approve; yolo = autonomous)")
        return 0
    f = load_factory(args.factory)
    print(f"autonomy mode: {f.mode}")
    return 0


def _set_harness(value: str, *, model: str | None = None, permissions: str | None = None,
                 factory_path: str = "factory") -> Path:
    import yaml

    p = factory_file(factory_path)
    raw = read_for_change(p, "runnerOptions")
    raw["runner"] = "subprocess"
    cmd = [sys.executable, "-m", f"psf.adapters.{value}"]
    if model:
        cmd += ["--model", model]
    if permissions:
        cmd += ["--permissions", permissions]
    ro = raw["runnerOptions"]
    ro["command"] = cmd
    if permissions:
        ro["permissions"] = permissions
    elif "permissions" in ro:
        del ro["permissions"]
    p.write_text(yaml.safe_dump(raw, sort_keys=False))
    return p


def cmd_harness(args) -> int:
    if args.value:
        _set_harness(args.value, model=args.model, permissions=args.permissions, factory_path=args.factory)
        extra = []
        if args.model:
            extra.append(f"model={args.model}")
        if args.permissions:
            extra.append(f"permissions={args.permissions}")
        print(f"harness set to {args.value}  ({', '.join(extra) or 'defaults'})  — `psf run \"<goal>\"` will use it")
        return 0
    factory = load_factory(args.factory)
    ro = factory.runner_options or {}
    print(f"harness runner: {factory.runner}")
    print(f"command:        {ro.get('command', '(none)')}")
    if ro.get("permissions"):
        print(f"permissions:    {ro['permissions']}")
    return 0


def _printable(text: str) -> str:
    """Text of an agent for the terminal: no control characters, nothing its encoding lacks, and later lines indented,
    so it cannot look like a line of psf."""
    text = "".join(c if c == "\n" or c.isprintable() else " " for c in text.strip())
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, "replace").decode(encoding).replace("\n", "\n    ")


def _print_blocked(result) -> None:
    if result.work.state == "BLOCKED":
        print(f"  BLOCKED: {_printable(result.work.why_blocked())}", file=sys.stderr)
    elif result.work.state == "REJECTED" and result.findings:
        print(f"  REJECTED: {_printable(result.findings[-1])}", file=sys.stderr)


def _use_harness(factory, args) -> None:
    """`--harness claude|opencode|codex [--model M]` -> subprocess runner."""
    harness = getattr(args, "harness", None)
    if harness:
        factory.runner = "subprocess"
        cmd = [sys.executable, "-m", f"psf.adapters.{harness}"]
        if getattr(args, "model", None):
            cmd += ["--model", args.model]
        perms = getattr(args, "permissions", None) or (factory.runner_options.get("permissions"))
        if perms:
            cmd += ["--permissions", perms]
        factory.runner_options["command"] = cmd


def _supervisor(factory):
    from .classifier import build_classifier

    return build_classifier(factory.classifier) if factory.supervisor_enabled else None


def _git_error(e: subprocess.SubprocessError) -> str:
    said = getattr(e, "stderr", None) or ""
    if isinstance(e, subprocess.TimeoutExpired):        # its stderr is bytes, and half a story
        said = f"`{' '.join(map(str, e.cmd[:3]))}` gave no answer in {e.timeout:g} seconds; a hook or a filter of the repo may be slow"
    said = said.strip() or str(e)
    return "git failed: " + _printable(said if len(said) <= 1600 else f"{said[:600]}\n[...]\n{said[-1000:]}")


def _git_head_error() -> str:
    """Why git cannot read a commit here; empty when it can."""
    try:
        p = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], capture_output=True, text=True, errors="replace")
    except OSError as e:
        return f"git cannot start: {e}"
    return "" if p.returncode == 0 else f"git says: {_printable(p.stderr[-400:])}"


def _paths(args) -> str:
    """` --factory f --ledger l`, as far as the user gave them."""
    import shlex

    return "".join(f" --{name} {shlex.quote(getattr(args, name))}" for name, default in (("factory", DEFAULT_FACTORY), ("ledger", DEFAULT_LEDGER))
                   if getattr(args, name) != default)


def _resume_command(args, factory, work_id: str, git_flag: str) -> str:
    import shlex

    from .agents import built_in

    if factory.runner == "mock" or built_in(factory):       # the ledger has it
        agent = []
    elif getattr(args, "command", None):
        agent = ["--command", args.command if args.command.isprintable() else "<the same command>"]
    else:
        agent = ["--runner", "subprocess"] if getattr(args, "runner", None) == "subprocess" else []
    return " ".join([f"psf{_paths(args)}", "resume", work_id, *filter(None, [git_flag]), *map(shlex.quote, agent)])


class Stopped(KeyboardInterrupt):
    """SIGTERM (`psf stop`, `kill`) or SIGHUP (the terminal closed). It ends a run in the same way as Ctrl-C."""

    def __init__(self, signum: int):
        super().__init__()
        self.signum = signum


@contextlib.contextmanager
def _stop_signals():
    """While an agent may run, a signal that would end psf at once lets it stop the agent and give back the item first."""
    def stop(signum, _):
        for name in mine:       # a closing terminal sends more than one
            signal.signal(name, signal.SIG_IGN)
        raise Stopped(signum)

    # Not one that is ignored: `nohup psf run` must go on. In a thread Python cannot set any.
    mine = [n for n in (signal.SIGTERM, getattr(signal, "SIGHUP", None))
            if n and threading.current_thread() is threading.main_thread() and signal.getsignal(n) is signal.SIG_DFL]
    for name in mine:
        signal.signal(name, stop)
    try:
        yield
    finally:
        for name in mine:
            signal.signal(name, signal.SIG_DFL)


def _stop_code(e: KeyboardInterrupt) -> int:
    return 128 + getattr(e, "signum", signal.SIGINT)


def _way_on(args, w, resume: str) -> str:
    """The command that goes on with an item from where it is."""
    from .foreman import resumable

    if resumable(w):
        return resume
    if w.state == "HANDOFF" or w.blocked_from == "HANDOFF":
        return f"psf{_paths(args)} handoff {w.id}"
    return f"psf{_paths(args)} unblock {w.id}, and then {resume}" if w.state == "BLOCKED" else ""


def _stopped(args, wf, work_id: str, resume: str, code: int = 130) -> int:
    """After Ctrl-C or `psf stop`: where the item is, and how to go on from there."""
    w = wf.fold(work_id)
    how = _way_on(args, w, resume)
    print(f"stopped: {work_id} is {w.state}" + (f"\n  to go on: {how}" if how else ""), file=sys.stderr)
    return code


def _forget_git_variables() -> None:
    """git sets these for a hook, and in a linked worktree for an alias. They would point the git of an item's worktree at
    the repo of the user. (`psf review` in a hook needs them.)"""
    import os

    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        os.environ.pop(name, None)


def cmd_run(args) -> int:
    _forget_git_variables()
    factory, log, wf = _load(args)
    git_flag = "--commit" if getattr(args, "commit", False) else "--git" if args.git else ""
    problem = _git_head_error() if git_flag else ""
    if problem:
        print(f"{git_flag} needs a git repo with at least one commit. Nothing was started. {problem}", file=sys.stderr)
        return 2
    if getattr(args, "runner", None):
        factory.runner = args.runner
    if getattr(args, "command", None):
        import shlex
        factory.runner_options["command"] = shlex.split(args.command)

    # Autonomy mode: flag > interactive prompt (each run) > factory default.
    mode = getattr(args, "mode", None) or factory.mode
    if getattr(args, "mode", None) is None and sys.stdin.isatty() and not getattr(args, "no_ask", False):
        try:
            ans = input(f"Autonomy mode? [hitl/yolo] ({factory.mode}): ").strip().lower()
        except EOFError:
            ans = ""
        if ans in ("hitl", "yolo"):
            mode = ans
    factory.mode = mode
    log.append("ModeSelected", {"mode": mode, "surface": "run"}, actor="owner")

    # Classifier / supervisor overrides (advisory only).
    if getattr(args, "classifier", None):
        factory.classifier["provider"] = args.classifier
    if getattr(args, "supervise", False):
        factory.classifier.setdefault("supervisor", {})["enabled"] = True

    _use_harness(factory, args)
    classifier = _supervisor(factory)

    repo = Path.cwd()
    from .durability import Durability

    from .durability import Fenced

    durability = Durability(Path(args.ledger).with_name("durability.db"))
    foreman = Foreman(factory, wf, durability=durability, classifier=classifier)
    try:
        result = foreman.run(
            args.goal, approve=not args.no_approve, finish=args.finish,
            repo=repo, use_git=args.git or getattr(args, "commit", False),
            commit=getattr(args, "commit", False),
        )
    except (GateError, Fenced) as e:
        print(f"run stopped: {e}", file=sys.stderr)
        return 2
    except subprocess.SubprocessError as e:
        print(f"run stopped: {_git_error(e)}\n  to go on once git works: {_printable(_resume_command(args, factory, foreman.work_id, git_flag))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt as e:
        if not foreman.work_id:
            raise
        return _stopped(args, wf, foreman.work_id, _printable(_resume_command(args, factory, foreman.work_id, git_flag)), _stop_code(e))
    ok, msg = log.verify_chain()
    work = result.work
    print(f"{work.id}  {work.state}  {work.goal}")
    print(f"  attempts {work.attempts}/{work.max_attempts}  spec {work.spec_digest}")
    if result.diff:
        print("  diff:")
        for line in result.diff.splitlines()[:20]:
            print("    " + line)
    _print_blocked(result)
    print(f"  ledger: {log.count()} events, chain {msg}")
    if not ok:
        return 4

    if getattr(args, "github", False) and work.state in ("HANDOFF", "DONE") and (args.git or getattr(args, "commit", False)):
        from .github import available, find_pr_for_branch, pr_target, publish_draft_pr

        wt = repo / ".psf" / "worktrees" / work.id
        branch = f"psf/{work.id}"
        where = f"\n  look for the work in {wt}; its branch is {branch}"
        if not available():
            print(f"  github: `gh` not available; skipping draft PR{where}", file=sys.stderr)
            return 0
        try:
            remote, pr_repo = pr_target(repo)
        except ValueError as e:
            print(f"  github: no draft PR: {e}{where}", file=sys.stderr)
        else:
            key = f"{work.id}:github.pr"

            why = ""

            def _sender():
                nonlocal why
                try:
                    url, err = publish_draft_pr(wt, title=work.goal,
                                                body=f"Work item {work.id}\nspec {work.spec_digest}",
                                                remote=remote, repo=pr_repo)
                except subprocess.TimeoutExpired as e:
                    why = (f"draft PR UNKNOWN: `{' '.join(e.cmd[:2])}` gave no answer in {e.timeout:g} seconds. The branch or the PR may exist: "
                           "look on GitHub before you try again")
                    raise
                except OSError as e:
                    why = f"no draft PR: {e}"
                    raise
                if err:
                    why = f"no draft PR: {err}"
                    raise RuntimeError(err)
                return {"url": url}

            item = durability.record_effect(work.id, "github.pr", {"branch": branch}, key=key)
            if item.status == "UNKNOWN":
                # reconcile by observing the remote before any resend
                existing = find_pr_for_branch(branch, pr_repo)
                item = durability.reconcile(key, lambda: {"url": existing} if existing else None)
            if item.status != "CONFIRMED":
                item = durability.send(key, _sender)
            if why:
                print(f"  github: {_printable(why)}{where}", file=sys.stderr)
            else:
                print(f"  github: draft PR {item.status} ({item.response_digest or item.status})")
    return 0 if work.state in ("DONE", "HANDOFF") else 3


def cmd_eval_e2e_live(args) -> int:
    from .e2elive import run_live, run_live_suite

    if args.all:
        rep = run_live_suite([("opencode", args.model or "deepseek/deepseek-flash"),
                              ("claude", None)])
    else:
        rep = run_live(args.harness or "opencode", model=args.model, github_repo=args.github_repo)
    print(json.dumps(rep, indent=2))
    if isinstance(rep, dict) and "results" in rep:
        return 0 if rep["resolved"] == rep["total"] else 1
    return 0 if rep.get("resolved") else 1


def cmd_cancel(args) -> int:
    _, log, wf = _load(args)
    w = wf.fold(args.work_id)
    if "HANDOFF" in (w.state, w.blocked_from):
        there = (_worktree_repo(w.id) / ".psf" / "worktrees" / w.id).exists()
        print(f"{w.id} cannot be cancelled: its work is approved and " + (f"only has to be saved, with `psf handoff {w.id}`" if there else
              "its worktree is gone. There is nothing left to do for it"), file=sys.stderr)
        return 5
    if w.state == "BLOCKED":
        print(f"{w.id} is BLOCKED. Run `psf unblock {w.id}` first, and then `psf cancel {w.id}`", file=sys.stderr)
        return 5
    w = wf.transition(w, "CANCELLED", actor="owner", reason=args.reason or "cancelled by owner")
    print(f"{w.id}  {w.state}")
    return 0


def cmd_stop(args) -> int:
    """End the psf that works on an item, with its agent. The item stays where it is, for `psf resume`."""
    import os
    import time

    from .durability import Durability, owner_alive

    _, log, wf = _load(args)
    w = wf.fold(args.work_id)
    durability = Durability(Path(args.ledger).with_name("durability.db"))
    held = durability.lease(w.id)
    if not held or owner_alive(held["owner"]) is False:
        print(f"{w.id} is {w.state}; no psf works on it", file=sys.stderr)
        return 2
    pid, _, start = held["owner"].removeprefix("psf-").partition("@")
    if not pid.isdigit() or not start:      # it may be the number of another program by now
        print(f"{w.id}: psf cannot tell for sure which process works on it (lease of {held['owner']}); nothing was stopped", file=sys.stderr)
        return 2
    try:
        os.kill(int(pid), signal.SIGTERM)
        os.kill(int(pid), signal.SIGCONT)       # a run that Ctrl-Z suspended gets the first one only when it goes on
    except ProcessLookupError:
        pass
    except PermissionError:
        print(f"{w.id}: process {pid} belongs to another user; nothing was stopped", file=sys.stderr)
        return 2
    end = time.monotonic() + args.wait
    while owner_alive(held["owner"]) is not False:
        if not time.monotonic() < end:
            print(f"{w.id}: process {pid} was told to stop and has not ended after {args.wait:g} seconds", file=sys.stderr)
            return 3
        time.sleep(0.1)
    w = wf.fold(w.id)
    used = next((e.payload for e in reversed(log.for_work(w.id)) if e.type == "AgentChosen"), {})
    own = " --command \"<the command of the run>\"" if used.get("command_digest") else ""
    how = _way_on(args, w, f"psf{_paths(args)} resume {w.id}{own}")
    print(f"{w.id}  {w.state}  " + (f"stopped (process {pid})\n  to go on: {how}" if how else "its run had come to its end"))
    return 0


def cmd_handoff(args) -> int:
    """Retry the handoff commit for an item blocked by handoff:commit_failed (or left in HANDOFF)."""
    from .foreman import commit_handoff
    from .workspace import Workspace, worktree_problem

    _forget_git_variables()
    _, log, wf = _load(args)
    w = wf.fold(args.work_id)
    if not (w.state == "HANDOFF" or (w.state == "BLOCKED" and w.blocked_from == "HANDOFF")):
        print(f"{w.id} is {w.state}; handoff needs HANDOFF or BLOCKED from HANDOFF", file=sys.stderr)
        return 2
    repo = _worktree_repo(w.id)
    path = repo / ".psf" / "worktrees" / w.id
    if not path.exists():
        print(f"no worktree at {path}", file=sys.stderr)
        return 2
    problem = worktree_problem(path, repo, f"psf/{w.id}")
    if problem:
        print(f"{w.id}: {problem}", file=sys.stderr)
        return 2
    if w.state == "BLOCKED":
        w = wf.transition(w, "HANDOFF", actor="owner", reason="retry handoff commit")
    ws = Workspace(path, is_temp=False, branch=f"psf/{w.id}", repo=repo)
    diff = ws.diff()  # before the commit, as `psf run` records it
    findings: list[str] = []
    w = commit_handoff(wf, w, ws, w.goal, findings)
    if w.state != "HANDOFF":
        print(f"{w.id}  {w.state}\n  BLOCKED: {findings[0]}", file=sys.stderr)
        return 3
    log.append("HandoffProduced", {"diff": diff[:16000]}, actor="owner", work_id=w.id)
    w = wf.finish(w)
    print(f"{w.id}  {w.state}  committed on psf/{w.id}")
    return 0


def cmd_resume(args) -> int:
    """Resume an interrupted item, with its approved spec when it has one."""
    from .agents import agent_name, agent_record
    from .durability import Durability, Fenced
    from .foreman import resumable

    _forget_git_variables()
    factory, log, wf = _load(args)
    mock = args.runner == "mock"
    if bool(args.harness) + bool(args.command) + mock > 1:
        print("choose one agent: --harness, --command or --runner mock", file=sys.stderr)
        return 2
    if (args.model or args.permissions) and not args.harness:
        print("--model and --permissions need --harness", file=sys.stderr)
        return 2
    used = next((e.payload for e in reversed(log.for_work(args.work_id)) if e.type == "AgentChosen"), {})
    if args.runner:
        factory.runner = args.runner
    if args.command:
        import shlex
        factory.runner, factory.runner_options["command"] = "subprocess", shlex.split(args.command)
    elif mock:
        pass
    elif args.harness or used.get("harness"):       # the agent of the run, not the factory default
        args.harness = args.harness or used["harness"]
        if args.harness == used.get("harness"):
            args.model = args.model or used["model"]
        args.permissions = args.permissions or used.get("permissions") or "workspace"      # never wider unless asked
        _use_harness(factory, args)
    elif used.get("runner") == "mock" and not args.runner:
        factory.runner = "mock"
    elif used.get("runner") == "mock" and factory.runner_options.get("command"):
        pass        # --runner subprocess: from the mock to the command in the factory file
    elif log.for_work(args.work_id) and used != agent_record(factory) and resumable(wf.fold(args.work_id)):
        print(f"{args.work_id}: psf cannot tell which agent this run used. Resume again with the options of the run: `--harness "
              "claude|opencode|codex` (with its `--model` and `--permissions`), `--command \"...\"` for your own, or `--runner mock`. "
              "Add `--git` or `--commit` if the run had it.", file=sys.stderr)
        return 2
    work = wf.fold(args.work_id) if log.for_work(args.work_id) else None
    had_spec = bool(work and work.approval_digest)
    options = work and work.options or {}
    supervisor = options.get("supervisor")
    if args.no_supervise:
        factory.classifier["supervisor"] = {**factory.supervisor_config, "enabled": False}
    elif supervisor:      # `--supervise` and `--classifier` of the run still hold
        factory.classifier["provider"] = supervisor
        factory.classifier["supervisor"] = {**factory.supervisor_config, "enabled": True}
    repo = _worktree_repo(args.work_id)
    commit = bool(args.commit or options.get("commit"))
    has_branch = bool(subprocess.run(["git", "branch", "--list", f"psf/{args.work_id}"], cwd=str(repo),
                                     capture_output=True, text=True).stdout.strip())
    use_git = bool(args.git or commit or options.get("git") or has_branch
                   or (repo / ".psf" / "worktrees" / args.work_id).exists())
    durability = Durability(Path(args.ledger).with_name("durability.db"))
    try:
        result = Foreman(factory, wf, durability=durability, classifier=_supervisor(factory)).resume(
            args.work_id, repo=repo, use_git=use_git, finish=True, commit=commit)
    except (GateError, Fenced) as e:
        print(f"{args.work_id}: {e}", file=sys.stderr)
        return 2
    except subprocess.SubprocessError as e:
        print(f"{args.work_id}: {_git_error(e)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt as e:
        return _stopped(args, wf, args.work_id, "run the same command again", _stop_code(e))
    ok, msg = log.verify_chain()
    w = result.work
    print(f"{w.id}  {w.state}  {w.goal}")
    print(f"  attempts {w.attempts}/{w.max_attempts}  spec {w.spec_digest}" + (" (approved spec kept)" if had_spec else ""))
    permissions = agent_record(factory).get("permissions")
    print(f"  agent: {agent_name(factory)}" + (f" (permissions {permissions})" if permissions else ""))
    _print_blocked(result)
    print(f"  ledger: {log.count()} events, chain {msg}")
    if not ok:
        return 4
    return 0 if w.state in ("DONE", "HANDOFF") else 3


def cmd_unblock(args) -> int:
    _, log, wf = _load(args)
    w = wf.fold(args.work_id)
    if w.state != "BLOCKED" or not w.blocked_from:
        print(f"{w.id} is {w.state}, not BLOCKED", file=sys.stderr)
        return 2
    w = wf.transition(w, w.blocked_from, actor="owner", reason="unblocked by owner")
    print(f"{w.id}  {w.state}")
    return 0


def cmd_eval_e2e(args) -> int:
    from .e2e import run_e2e

    rep = run_e2e()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for e in rep["evals"]:
            print(f"[{'PASS' if e['status'] == 'pass' else 'FAIL'}] {e['id']:4} {e['name']}")
        print(f"e2e evals: {rep['passed']}/{rep['total']} passed")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    return 0 if rep["failed"] == 0 else 1


def cmd_eval_guardrails(args) -> int:
    from .guardeval import run_guardrail_eval

    rep = run_guardrail_eval()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for e in rep["evals"]:
            print(f"[{'PASS' if e['status'] == 'pass' else 'FAIL'}] {e['id']:4} {e['name']}")
        print(f"guardrail evals: {rep['passed']}/{rep['total']} passed")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    return 0 if rep["failed"] == 0 else 1


def cmd_status(args) -> int:
    _, log, wf = _load(args)
    ids = [args.work_id] if args.work_id else log.work_ids()
    if args.json:
        print(json.dumps([wf.fold(wid).to_dict() for wid in ids], indent=2))
        return 0
    if not ids:
        print("no work items")
        return 0
    for wid in ids:
        w = wf.fold(wid)
        print(f"{w.id}  {w.state:12}  {w.goal}  attempts {w.attempts}/{w.max_attempts}")
        if w.state == "BLOCKED":
            why = _printable(w.why_blocked())
            if not args.work_id:        # one short line each; `psf status <id>` has all of it
                why = " ".join(why.split())
                why = why if len(why) <= 160 else why[:157] + "..."
            print(f"  BLOCKED: {why}")
    return 0


def cmd_feedback(args) -> int:
    from .feedback import export, ingest, ingest_issues, publish_issue, report

    if args.action == "opt-out":
        _set_feedback(mode="off", factory_path=args.factory)
        print("feedback: OFF — nothing will be sent; re-enable with `psf feedback opt-in`")
        return 0
    if args.action == "opt-in":
        path = _factory_here(args.factory)
        if path is not None and factory_file(path).exists():
            load_factory(path)      # before it is written, not after
        mode = "auto" if getattr(args, "auto", False) else "hint"
        _set_feedback(mode=mode, factory_path=args.factory)
        upstream, _ = _feedback_cfg(args)
        print(f"feedback: {mode.upper()} (upstream={upstream or '(unset)'})")
        return 0
    if args.action == "status":
        upstream, mode = _feedback_cfg(args)
        print(f"feedback: mode={mode} upstream={upstream or '(unset)'}")
        return 0

    if args.action == "export":
        from .feedback import build_envelope, has_new_work, latest_export

        upstream, mode = _feedback_cfg(args)
        local = getattr(args, "local", False)
        if local and args.github:
            print("error: --local never publishes; drop --github", file=sys.stderr)
            return 2
        if getattr(args, "if_changed", False) and (not local or args.out):
            print("error: --if-changed needs --local and the default output (.psf/feedback/)", file=sys.stderr)
            return 2
        if mode == "off" and not local:
            print("feedback is OFF — `psf feedback opt-in` to enable, or `--local` for a local file only (nothing was sent)")
            return 0
        target = None if local else (args.github or (upstream if mode == "auto" else None))
        env = build_envelope(args.factory, args.ledger, repo=target)
        if getattr(args, "if_changed", False):
            if not has_new_work(env, latest_export(Path(".psf/feedback"))):
                print("no new work since the last export: skipped")
                return 0
        path = export(args.factory, args.ledger, out=args.out, repo=target, env=env)
        print(f"wrote {path}")
        if local:
            return 0
        if target:
            import json as _json
            env = _json.loads(Path(path).read_text())
            url, err = publish_issue(target, env)
            if not url:
                print(f"feedback: issue create failed: {err}", file=sys.stderr)
                return 1  # never report silent success
            print(f"feedback: filed {url}")
        elif upstream:
            print(f"hint: send this upstream with `psf feedback export --github {upstream}`")
            print("      (`psf feedback opt-in --auto` to publish by default; `psf feedback opt-out` to disable)")
    elif args.action == "ingest":
        if args.issues:
            upstream, _ = _feedback_cfg(args)
            repo = args.github or upstream
            if not repo:
                print("error: ingest --issues needs --github <owner/repo> or feedback.upstream",
                      file=sys.stderr)
                return 2
            n = ingest_issues(".psf/feedback/inbox", repo=repo)
            print(f"ingested {n} envelope(s) from factory-feedback issues in {repo}")
        elif args.path:
            n = ingest(".psf/feedback/inbox", args.path)
            print(f"ingested {n} envelope(s)")
        else:
            print("error: ingest needs a file/dir, or --issues --github <repo>", file=sys.stderr)
            return 2
    else:  # report
        print(json.dumps(report(".psf/feedback/inbox"), indent=2))
    return 0


def cmd_calibrate(args) -> int:
    from .calibrate import records_from_ledger, reliability, sweep

    _, log, _ = _load(args)
    recs = records_from_ledger(log, question=args.question)
    rep = {"question": args.question, "n": len(recs), "sweep": sweep(recs),
           "reliability": reliability(recs)}
    print(json.dumps(rep, indent=2))
    return 0


def cmd_eval_adapters(args) -> int:
    from .adaptereval import run_adapter_eval

    rep = run_adapter_eval()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for e in rep["evals"]:
            print(f"[{'PASS' if e['status'] == 'pass' else 'FAIL'}] {e['id']:4} {e['name']}")
        print(f"adapter evals: {rep['passed']}/{rep['total']} passed")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    return 0 if rep["failed"] == 0 else 1


def cmd_eval_supervisor(args) -> int:
    from .supveval import run_supervisor_eval

    rep = run_supervisor_eval()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for e in rep["evals"]:
            print(f"[{'PASS' if e['status'] == 'pass' else 'FAIL'}] {e['id']:4} {e['name']}")
        print(f"supervisor evals: {rep['passed']}/{rep['total']} passed")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    return 0 if rep["failed"] == 0 else 1


def cmd_eval_oss(args) -> int:
    from .ossbench import run_oss_task

    if args.claude_script:
        args.claude_script = str(Path(args.claude_script).resolve())
    specs = (args.repos or "/tmp/oss/flask:change").split(",")
    results = []
    for spec in specs:
        path, _, kind = spec.partition(":")
        results.append(run_oss_task(path, kind=kind or "change", claude_script=args.claude_script))
    rep = {"total": len(results), "resolved": sum(1 for r in results if r.get("resolved")),
           "results": results}
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for r in results:
            print(f"{r['repo']:10} {r['kind']:12} resolved={r.get('resolved')} "
                  f"state={r.get('state')} attempts={r.get('attempts')} "
                  f"stats={r.get('stats', {}).get('files')} files "
                  f"{r.get('error') or ''}")
        print(f"resolved {rep['resolved']}/{rep['total']}")
    return 0 if rep["resolved"] == rep["total"] else 1


def cmd_eval_repos(args) -> int:
    from .repobench import run_matrix

    if args.claude_script:
        args.claude_script = str(Path(args.claude_script).resolve())

    rep = run_matrix(
        sizes=args.sizes.split(",") if args.sizes else None,
        domains=args.domains.split(",") if args.domains else None,
        mode=args.mode, root=args.root, claude_script=args.claude_script,
    )
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0 if rep["resolve_rate"] == 1.0 else 1
    print(f"mode={args.mode}  repos={rep['total']}  resolved={rep['resolved']} "
          f"({rep['resolve_rate']:.0%})")
    print("by size:", {k: f"{v['resolved']}/{v['total']}" for k, v in rep["by_size"].items()})
    for r in rep["repos"]:
        if not r["resolved"]:
            print(f"  UNRESOLVED {r['repo']}  state={r['state']} attempts={r['attempts']}")
    if args.out:
        print(f"wrote {args.out}")
    return 0 if rep["resolve_rate"] == 1.0 else 1


def cmd_evals(args) -> int:
    from .evalgov import (add_candidate, approve_candidate, integrity, retire_case,
                          rotate_holdout, status as gov_status)

    d = args.eval_dir
    if args.action == "add":
        p = add_candidate(d, case_id=args.case_id, goal=args.goal,
                          solves_on_attempt=args.solves_on_attempt, source=args.source,
                          owner=args.owner)
        print(f"candidate added to {p} (provenance {args.source})")
    elif args.action == "approve":
        case = approve_candidate(d, args.case_id, approver=args.approver, author=args.author)
        print(f"approved {case['id']} by {args.approver} (author {args.author})")
    elif args.action == "rotate":
        out = rotate_holdout(d, n=args.n, approver=args.approver, author=args.author)
        print(f"rotated: {out}")
    elif args.action == "retire":
        case = retire_case(d, args.case_id, reason=args.reason, approver=args.approver, author=args.author)
        print(f"retired {case['id']}: {case['reason']}")
    else:  # status
        print(json.dumps({"status": gov_status(d), "integrity": integrity(d)}, indent=2))
    return 0


def cmd_eval_gov(args) -> int:
    from .evalgov import run_governance_eval

    rep = run_governance_eval()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        for e in rep["evals"]:
            print(f"[{'PASS' if e['status'] == 'pass' else 'FAIL'}] {e['id']:5} {e['name']}")
        print(f"governance evals: {rep['passed']}/{rep['total']} passed")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    return 0 if rep["failed"] == 0 else 1


def cmd_eval_self(args) -> int:
    from .selfeval import run_self_eval

    rep = run_self_eval()
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0 if rep["failed"] == 0 else 1
    for e in rep["evals"]:
        mark = "PASS" if e["status"] == "pass" else "FAIL"
        print(f"[{mark}] {e['id']:5} {e['name']}")
    print(f"self-eval: {rep['passed']}/{rep['total']} passed")
    if rep["issues"]:
        print("issues:")
        for i in rep["issues"]:
            print(f"  - {i['id']} {i['name']}: {i['detail']}")
    if args.out:
        print(f"wrote {args.out}")
    return 0 if rep["failed"] == 0 else 1


def cmd_eval_suite(args) -> int:
    from .evalsuite import run_suite

    rep = run_suite(seeds=args.seeds, per_tier=args.per_tier, q=args.q, verify_quorum=args.verify_quorum)
    if args.out:
        Path(args.out).write_text(json.dumps(rep, indent=2) + "\n")
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(f"{'tier':7} {'att':>4} {'base ok':>8} {'base def':>9} {'resolved':>9} "
          f"{'shipped def':>12} {'unres':>6} {'attempts':>9}")
    for tier, t in rep["process"]["tiers"].items():
        print(f"{tier:7} {t['attempted']:>4} {t['baseline_success']:>8} {t['baseline_defects']:>9} "
              f"{t['resolved']:>9} {t['shipped_defects']:>12} {t['unresolved']:>6} {t['avg_attempts']:>9}")
    v = rep["verifier"]
    print(f"verifier: TP {v['tp_rate']:.0%} ({v['true_positive']}/{v['n_bad']}, ci {v['tp_ci']})  "
          f"FP {v['fp_rate']:.0%} ({v['false_positive']}/{v['n_good']})")
    print("findings:")
    for f in rep["findings"]:
        print(f"  [{f['status']:8}] {f['id']} ({f['severity']}) {f['claim']}")
    if args.out:
        print(f"wrote {args.out}")
    return 0


def cmd_eval(args) -> int:
    from .evaluation import run_eval

    factory, _, _ = _load(args)
    candidate = args.candidate or (factory.max_attempts + 1)
    ev = run_eval("eval", baseline_attempts=factory.max_attempts, candidate_attempts=candidate)
    print(json.dumps(ev.to_dict(), indent=2))
    return 0 if ev.decision == "PROMOTE" else 1


def cmd_outcome(args) -> int:
    _, log, _ = _load(args)
    log.append("OutcomeRecorded", {
        "accepted": args.accepted, "review_escape": args.escape,
        "cost_usd": args.cost, "human_minutes": args.minutes,
    }, work_id=args.work_id, actor="owner")
    print(f"recorded outcome for {args.work_id}")
    return 0


def cmd_metrics(args) -> int:
    _, log, wf = _load(args)
    states: dict[str, int] = {}
    attempts = retries = blocked = 0
    for wid in log.work_ids():
        w = wf.fold(wid)
        states[w.state] = states.get(w.state, 0) + 1
        attempts += w.attempts
        retries += max(0, w.attempts - 1)
        if w.state == "BLOCKED":
            blocked += 1
    ok, msg = log.verify_chain()
    # outcome signals (M4)
    accepted = escapes = 0
    cost = minutes = 0.0
    for e in log.all():
        if e.type == "OutcomeRecorded":
            accepted += int(bool(e.payload.get("accepted")))
            escapes += int(bool(e.payload.get("review_escape")))
            cost += float(e.payload.get("cost_usd", 0) or 0)
            minutes += float(e.payload.get("human_minutes", 0) or 0)
    if args.json:
        print(json.dumps({
            "work_items": sum(states.values()),
            "states": {s: states[s] for s in sorted(states)},
            "attempts": attempts, "retries": retries, "blocked": blocked,
            "outcomes": {
                "accepted": accepted, "review_escape": escapes,
                "cost_usd": cost, "human_minutes": minutes,
            },
            "events": log.count(),
            "chain": {"ok": ok, "message": msg},
        }, indent=2))
        return 0 if ok else 4
    print(f"work items: {sum(states.values())}")
    for s in sorted(states):
        print(f"  {s:12} {states[s]}")
    print(f"attempts: {attempts}  retries: {retries}  blocked: {blocked}")
    print(f"outcomes: accepted {accepted}  review-escape {escapes}  cost ${cost:.2f}  human {minutes:.0f} min")
    print(f"events: {log.count()}  chain: {msg}")
    return 0 if ok else 4


def cmd_log(args) -> int:
    _, log, _ = _load(args)
    events = log.for_work(args.work_id) if args.work_id else log.all()
    if args.json:
        print(json.dumps([e.to_dict() for e in events], indent=2))
    else:
        for e in events:
            print(f"{e.seq:4} {e.ts}  {e.type:18} {e.work_id or '-':14} {e.actor}")
    ok, msg = log.verify_chain()
    print(f"chain: {msg}", file=sys.stderr)
    return 0 if ok else 4


def cmd_audit(args) -> int:
    report = run_audit(args.factory, args.ledger, include_bench=not args.fast)
    for c in report.checks:
        mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[c.status]
        print(f"[{mark}] {c.name:32} {c.detail}")
    print(f"healthy: {report.healthy}")
    if not report.healthy:
        return 4
    return 0


def cmd_bench(args) -> int:
    report = run_benchmark(max_attempts=args.max_attempts)
    print(f"{'task':10} {'baseline':>9} {'factory':>8}")
    for d in report.details:
        print(f"{d['task']:10} {str(d['baseline']):>9} {str(d['factory']):>8}")
    print("-" * 29)
    print(f"{'PASS RATE':10} {report.baseline_rate:>8.0%} {report.factory_rate:>8.0%}")
    return 0 if report.factory_pass >= report.baseline_pass else 1



def cmd_review(args) -> int:
    """OCR delegate-mode code-review loop (see the code-review-loop skill)."""
    from . import codereview as cr

    repo = Path.cwd()
    try:
        if args.action == "start":
            # A missing factory means defaults; an invalid one must not silently
            # weaken the configured gate (FactoryError propagates -> exit 5).
            gates = load_factory(args.factory).gates if factory_file(args.factory).exists() else {}
            base = cr.Settings.from_gates(gates)
            settings = cr.Settings(args.max_highs if args.max_highs is not None else base.max_highs,
                                   args.max_rounds if args.max_rounds is not None else base.max_rounds)
            state = cr.start(repo, full=args.full, base=args.base, settings=settings)
            if args.json:
                print(json.dumps(state, indent=2))
            else:
                print(f"session {state['session']}  mode={state['mode']}  files={len(state['files'])}  "
                      f"rule groups={len(state['rule_groups'])}  stop: <={state['max_highs']} verified "
                      f"high+ / cap {state['max_rounds']} rounds")
                for f in state["files"]:
                    print(f"  {f}")
                print(f"rules + files: .psf/review/{state['session']}.json"
                      + ("  (nothing to review: DONE)" if state["result"] == cr.DONE else ""))
            return 0
        if args.action == "record":
            if not args.path:
                raise cr.ReviewError("record needs a findings JSON file")
            findings = json.loads(Path(args.path).read_text())
            rnd = cr.record(repo, findings, session=args.session)
            print(f"round {rnd['round']}: {len(rnd['findings'])} findings, "
                  f"{rnd['verified_highs']} verified high+ -> {rnd['decision']}")
            return {cr.DONE: 0, cr.CONTINUE: 10, cr.STOP: 11}[rnd["decision"]]
        state = cr.load(repo, args.session)
        print(json.dumps(state, indent=2) if args.json else cr.summary_markdown(state), end="")
        return 0
    except cr.ReviewError as e:
        print(f"review error: {e}", file=sys.stderr)
        return 2
    except (OSError, json.JSONDecodeError) as e:
        print(f"review error: cannot read findings: {e}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="psf", description="Personal Software Factory")
    p.add_argument("--factory", default=DEFAULT_FACTORY, help="factory directory (default: ./factory)")
    p.add_argument("--ledger", default=DEFAULT_LEDGER, help="ledger path (default: .psf/factory.db)")
    p.add_argument("--version", action="version", version=f"psf {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="scaffold factory/ and .psf/")
    s.add_argument("--force", action="store_true")
    s.add_argument("--feedback", choices=["off", "hint", "auto"],
                   help="feedback consent at install time (default: ask, else hint)")
    s.add_argument("--upstream", help="upstream repo for feedback (owner/repo)")
    s.add_argument("--mode", choices=["hitl", "yolo"],
                   help="autonomy at install time (default: ask, else hitl)")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("upgrade", help="merge newer factory template defaults into this repo")
    s.add_argument("--from", dest="from_dir", help="template dir (or a repo with factory/) to merge from")
    s.add_argument("--to", help="label the applied revision (default: current)")
    s.add_argument("--pretend", action="store_true", help="show the plan; write nothing")
    s.add_argument("--check", action="store_true", help="exit 1 if an upgrade would change anything (CI)")
    s.add_argument("--force", action="store_true", help="apply even if verification fails, and keep conflicts")
    s.add_argument("--no-verify", action="store_true", help="skip validate/audit before applying")
    s.add_argument("--resolved", action="store_true",
                   help="after resolving upgrade conflicts by hand: advance the base (refuses while markers remain)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_upgrade)

    s = sub.add_parser("template", help="the shared SDLC template: same PR structure and QA in every repo")
    s.add_argument("action", choices=["init", "install", "doctor", "remove"],
                   help="init: write sdlc.yml and install; install: apply or upgrade; doctor: check for drift; remove: take it out, keeping your own text")
    s.add_argument("--kind", choices=["web", "mac-app", "ios-app", "python", "newsletter", "library"], help="init: what the repo is")
    s.add_argument("--check", action="append", default=[], help="init: a command of the project check (repeat)")
    s.add_argument("--project", help="init: short project name (default: the folder name)")
    s.add_argument("--runner", choices=["local", "actions"], default="local",
                   help="init: actions also judges every push in GitHub Actions (uses minutes)")
    s.add_argument("--dry-run", action="store_true", help="install, remove: show the plan, write nothing")
    s.add_argument("--force", action="store_true", help="replace local edits that block the install")
    s.add_argument("--keep-mine", action="store_true",
                   help="keep your version of a PR template that clashes, and count it as merged")
    s.add_argument("--json", action="store_true", help="doctor: machine-readable output")
    s.set_defaults(func=cmd_template)

    s = sub.add_parser("validate", help="compile-check the factory definition")
    s.set_defaults(func=cmd_validate)

    s = sub.add_parser("run", help="run one goal through the factory",
                       epilog="PSF_TIMEOUT sets the seconds allowed per agent call (default 900). "
                              "Raise it for long builds: PSF_TIMEOUT=3600 psf run ...")
    s.add_argument("goal")
    s.add_argument("--no-approve", action="store_true", help="stop at SPEC_REVIEW and wait")
    s.add_argument("--finish", action="store_true", default=True)
    s.add_argument("--git", action="store_true", help="isolate work in a git worktree and keep it as the handoff branch")
    s.add_argument("--commit", action="store_true",
                   help="commit the handoff in its worktree (implies --git; runs your hooks); "
                        "a failed commit blocks the item and keeps the worktree")
    s.add_argument("--runner", choices=["mock", "subprocess"], help="override the factory runner")
    s.add_argument("--command", help="command for the subprocess runner (shell-split)")
    s.add_argument("--github", action="store_true", help="publish the handoff as a draft GitHub PR (needs gh)")
    s.add_argument("--mode", choices=["hitl", "yolo"], help="autonomy for this run (overrides the factory default)")
    s.add_argument("--no-ask", action="store_true", help="do not prompt for the mode")
    s.add_argument("--classifier", choices=["mock", "jev"], help="advisory classifier provider")
    s.add_argument("--supervise", action="store_true", help="enable the advisory supervisor for this run")
    s.add_argument("--harness", choices=["claude", "opencode", "codex"], help="coding-agent harness (sets the subprocess runner)")
    s.add_argument("--model", help="model id for the harness (e.g. deepseek/deepseek-v4-pro)")
    s.add_argument("--permissions", choices=["safe", "workspace", "full"], help="normalized autonomy profile for the harness")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("mode", help="show or set autonomy mode (hitl | yolo); switchable anytime")
    s.add_argument("value", nargs="?", choices=["hitl", "yolo"])
    s.set_defaults(func=cmd_mode)

    s = sub.add_parser("harness", help="show or pin the coding-agent harness for this repo")
    s.add_argument("value", nargs="?", choices=["claude", "opencode", "codex"])
    s.add_argument("--model", help="model id (e.g. deepseek/deepseek-v4-pro)")
    s.add_argument("--permissions", choices=["safe", "workspace", "full"])
    s.set_defaults(func=cmd_harness)

    s = sub.add_parser("cancel", help="cancel a work item")
    s.add_argument("work_id")
    s.add_argument("--reason", default="")
    s.set_defaults(func=cmd_cancel)

    s = sub.add_parser("stop", help="stop the run of an item and its agent; `psf resume` goes on with it")
    s.add_argument("work_id")
    s.add_argument("--wait", type=float, default=20, help="seconds to wait until it has ended (default 20)")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("handoff", help="retry the handoff commit of a HANDOFF item (or one blocked by a failed commit), then finish it")
    s.add_argument("work_id")
    s.set_defaults(func=cmd_handoff)

    s = sub.add_parser("resume", help="resume an interrupted item, with its approved spec if it had one")
    s.add_argument("work_id")
    s.add_argument("--git", action="store_true", help="use the item's git worktree (auto when it exists)")
    s.add_argument("--commit", action="store_true", help="commit the handoff in its worktree (implies --git)")
    s.add_argument("--runner", choices=["mock", "subprocess"], help="override the factory runner")
    s.add_argument("--command", help="command for the subprocess runner (shell-split)")
    s.add_argument("--harness", choices=["claude", "opencode", "codex"], help="go on with this agent (default: the one the run used)")
    s.add_argument("--model", help="model id for --harness")
    s.add_argument("--permissions", choices=["safe", "workspace", "full"], help="autonomy profile for --harness")
    s.add_argument("--no-supervise", action="store_true", help="go on without the supervisor that the run or factory.yml uses")
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("unblock", help="return a BLOCKED work item to its saved state")
    s.add_argument("work_id")
    s.set_defaults(func=cmd_unblock)

    s = sub.add_parser("eval-guardrails", help="guardrail evals (H1..H11)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_guardrails)

    s = sub.add_parser("eval-e2e-live", help="live e2e: full loop through a real harness")
    s.add_argument("--harness", choices=["opencode", "claude", "codex"], default="opencode")
    s.add_argument("--model", help="model id (e.g. deepseek/deepseek-v4-pro)")
    s.add_argument("--github-repo", help="scratch repo to open a draft PR against")
    s.add_argument("--all", action="store_true", help="run opencode/DeepSeek and Claude")
    s.set_defaults(func=cmd_eval_e2e_live)

    s = sub.add_parser("eval-e2e", help="end-to-end tests per SDLC stage (X1..X8)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_e2e)

    s = sub.add_parser("status", help="show work items")
    s.add_argument("work_id", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("metrics", help="outcome signals from the ledger")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_metrics)

    s = sub.add_parser("eval", help="run the protected evaluation (M3)")
    s.add_argument("--candidate", type=int, help="candidate max_attempts (default: current+1)")
    s.set_defaults(func=cmd_eval)

    s = sub.add_parser("eval-self", help="self-improvement eval suite (E1..E27)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_self)

    s = sub.add_parser("eval-gov", help="run the eval-governance eval suite (G1..G8)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_gov)

    _claude_default = "scripts/psf_agent_claude.py"
    s = sub.add_parser("eval-repos", help="multi-repo capability eval (sizes x domains)")
    s.add_argument("--mode", choices=["process", "real"], default="process")
    s.add_argument("--sizes", help="comma list: tiny,small,medium,large")
    s.add_argument("--domains", help="comma list: cli,api,etl,lib,script")
    s.add_argument("--claude-script", default=_claude_default,
                   help="path to the claude runner script (real mode)")
    s.add_argument("--root", help="root dir to build repos under")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_repos)

    s = sub.add_parser("eval-oss", help="real OSS-repo eval (localization / change)")
    s.add_argument("--repos", help="comma list of path[:kind], e.g. /tmp/oss/flask:change")
    s.add_argument("--claude-script", default=_claude_default,
                   help="path to the claude runner script")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_oss)

    s = sub.add_parser("eval-adapters", help="harness-adapter conformance evals (A1..A8)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_adapters)

    s = sub.add_parser("eval-supervisor", help="supervisor/classifier evals (S1..S13, C1..C3)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_supervisor)

    s = sub.add_parser("calibrate", help="calibrate classifier thresholds from recorded outcomes")
    s.add_argument("--question", default="worker_stuck")
    s.set_defaults(func=cmd_calibrate)

    s = sub.add_parser("evals", help="govern the eval suite: add / approve / rotate / retire / status")
    s.add_argument("action", choices=["add", "approve", "rotate", "retire", "status"])
    s.add_argument("--eval-dir", default="eval")
    s.add_argument("--case-id")
    s.add_argument("--goal")
    s.add_argument("--solves-on-attempt", type=int, default=1)
    s.add_argument("--source", help="provenance: finding id / issue / spec")
    s.add_argument("--owner", default="owner")
    s.add_argument("--approver", default="owner")
    s.add_argument("--author", default="system")
    s.add_argument("--n", type=int, default=1, help="cases to rotate into the holdout")
    s.add_argument("--reason", default="")
    s.set_defaults(func=cmd_evals)

    s = sub.add_parser("eval-suite", help="run the process + verifier eval suite (see docs/EVAL-PLAN.md)")
    s.add_argument("--seeds", type=int, default=5)
    s.add_argument("--per-tier", type=int, default=20)
    s.add_argument("--q", type=float, default=0.9, help="verifier detection probability")
    s.add_argument("--verify-quorum", type=int, default=1, help="independent verifications per build")
    s.add_argument("--json", action="store_true")
    s.add_argument("--out", help="write the JSON report to this path")
    s.set_defaults(func=cmd_eval_suite)

    s = sub.add_parser("outcome", help="record an outcome for a work item (M4)")
    s.add_argument("work_id")
    s.add_argument("--accepted", action="store_true")
    s.add_argument("--escape", action="store_true", help="review escaped a defect")
    s.add_argument("--cost", type=float, default=0.0)
    s.add_argument("--minutes", type=float, default=0.0, help="human minutes spent")
    s.set_defaults(func=cmd_outcome)

    s = sub.add_parser("feedback", help="consumer feedback loop (export / ingest / report / opt-out / opt-in / status)")
    s.add_argument("action", choices=["export", "ingest", "report", "opt-out", "opt-in", "status"])
    s.add_argument("path", nargs="?", help="for ingest: an export file or directory")
    s.add_argument("--out", help="for export: output file")
    s.add_argument("--github", help="for export: file the envelope as an issue; for ingest: read issues from this repo")
    s.add_argument("--issues", action="store_true",
                   help="for ingest: pull envelopes from factory-feedback issues (requires --github or feedback.upstream)")
    s.add_argument("--auto", action="store_true", help="for opt-in: publish automatically")
    s.add_argument("--local", action="store_true",
                   help="for export: write a local file only, never publish (works even when feedback mode is off)")
    s.add_argument("--if-changed", action="store_true",
                   help="for export: skip when there is no new work since the newest local export")
    s.set_defaults(func=cmd_feedback)

    s = sub.add_parser("review", help="OCR delegate code-review loop: start | record <findings.json> | status")
    s.add_argument("action", choices=["start", "record", "status"])
    s.add_argument("path", nargs="?", help="for record: findings JSON file")
    s.add_argument("--full", action="store_true", help="for start: review every tracked code file, not just the diff")
    s.add_argument("--base", help="for start: diff from this ref to HEAD (default: uncommitted workspace changes)")
    s.add_argument("--max-highs", type=int, help="stop when verified high+ findings <= N (default 2)")
    s.add_argument("--max-rounds", type=int, help="round cap (default 5)")
    s.add_argument("--session", help="review session id (default: latest)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("log", help="print the ledger")
    s.add_argument("work_id", nargs="?")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_log)

    s = sub.add_parser("improve", help="governed improvement: propose -> evaluate -> canary -> human promote")
    s.add_argument("--promote", action="store_true", help="authorize promotion if the candidate is safe and better")
    s.add_argument("--rollback", action="store_true", help="restore the previous factory revision")
    s.add_argument("--field", help="propose a specific allow-listed field (protected fields are refused)")
    s.add_argument("--candidate", help="candidate value for --field")
    s.set_defaults(func=cmd_improve)

    s = sub.add_parser("audit", aliases=["doctor"], help="self-check: ledger, factory, state integrity, benchmark")
    s.add_argument("--fast", action="store_true", help="skip the benchmark check")
    s.set_defaults(func=cmd_audit)

    s = sub.add_parser("bench", help="run the internal benchmark")
    s.add_argument("--max-attempts", type=int, default=2)
    s.set_defaults(func=cmd_bench)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")        # a terminal without a character shows "?"; the command goes on
    args = build_parser().parse_args(argv)
    try:
        with _stop_signals() if args.func in (cmd_run, cmd_resume) else contextlib.nullcontext():
            return args.func(args)
    except (FactoryError, GateError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 5
    except KeyboardInterrupt as e:
        print("stopped", file=sys.stderr)
        return _stop_code(e)


if __name__ == "__main__":
    raise SystemExit(main())
