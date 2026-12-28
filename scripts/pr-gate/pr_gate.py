#!/usr/bin/env python3
"""PR gate: every pull request has the same structure and the same QA, tied to its exact head commit.

Installed by `psf template install`. Do not edit it here; change `sdlc.yml` or the template instead.
Standard library only (Python 3.9+), so it runs in any repo. Needs `git`, and `gh` for anything about a PR.

Before the PR (results are kept per commit, inside the git directory):
  pr_gate.py run-check                      run the project check on HEAD and record the result
  pr_gate.py record verify ...              record a real user-flow check, with its evidence folder
  pr_gate.py record code-review ...         record an independent review
After `gh pr create`:
  pr_gate.py publish --pr N                 post the records as receipts, judge the PR, set the `pr-gate` status
  pr_gate.py gate --pr N [--status]         judge the PR again

The last judgement before a merge must run the default branch's copy of this file, not the PR's: see docs/SDLC.md.

A receipt names one PR and one head commit. A new commit needs new receipts. Anything missing, malformed, stale, or
written by someone without write access fails. Receipts prove which commit was judged and leave a trail. They do not
prove who the reviewer was: the names are stated by the writer, not authenticated.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

GATE_PATH = "scripts/pr-gate/pr_gate.py"
CONFIG_PATH = "scripts/pr-gate/config.json"
MARKER = "<!-- pr-gate-receipt:v1 -->"
STATUS_CONTEXT = "pr-gate"
KINDS = ("check", "verify", "code-review")
WRITERS = {"admin", "maintain", "write"}
FULL_SECTIONS = ("Why", "What changed", "Scope", "Tradeoffs", "Blast Radius", "Verification")
TINY_SECTIONS = ("What changed", "Verification")
TITLE = re.compile(r"^(build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(\([^()\s][^()]*\))?!?: \S.*$")
SHA = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
NON_PRODUCTION = re.compile(r"^(local|ci|preview|staging)(-[a-z0-9.-]+)?$", re.I)
PLACEHOLDER = re.compile(r"^(todo|tbd|tbc|fixme|xxx|\.+|-+|n/?a|none)\s*[.:]?$", re.I)
BARE_TESTS_FIRST = re.compile(r"^[ \t*_>-]*Tests first:[ \t*_]*$", re.I | re.M)
IMAGE_BYTES = re.compile(rb"\x89PNG\r\n|\xff\xd8\xff|GIF8|RIFF....WEBP", re.S)
MAX_API_FILES = 3000   # GitHub lists at most this many files of a PR


CANNOT_JUDGE = 3       # exit code; 1 means "judged: not ready"


class GateError(Exception):
    """The gate could not judge. Callers must treat this as a failure, never as a pass."""


# --- pure rules ---------------------------------------------------------------------------------------------------

def glob_match(pattern: str, path: str) -> bool:
    """`*` stays inside a folder, `**` crosses folders."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.fullmatch(out, path) is not None


def any_match(patterns, path: str) -> bool:
    return any(glob_match(p, path) for p in patterns)


def strip_comments(body: str) -> str:
    return re.sub(r"<!--.*?(-->|\Z)", "", body.replace("\r\n", "\n"), flags=re.S)


def sections(body: str) -> "list[tuple[str, str]]":
    """`## Heading` sections in order. Headings inside code fences are content."""
    found, fence = [], None
    for line in strip_comments(body).split("\n"):
        mark = re.match(r"^\s{0,3}(```+|~~~+)", line)
        if mark:
            if fence is None:
                fence = mark.group(1)
            elif mark.group(1).startswith(fence):
                fence = None
        head = re.match(r"^##[ \t]+(\S.*)$", line) if fence is None and not mark else None
        if head:
            found.append((head.group(1).rstrip().rstrip("#").rstrip(), []))
        elif found:
            found[-1][1].append(line)
    return [(name, "\n".join(lines).strip()) for name, lines in found]


def is_tiny(labels, body: str) -> bool:
    return "size:tiny" in labels or re.search(r"^[ \t]*Size:[ \t]*tiny\b", strip_comments(body), re.I | re.M) is not None


def structure_problems(title: str, body: str, labels, files, cfg: dict, gone=()) -> "list[str]":
    """What is wrong with the PR's shape: title, template sections, tests first, tiny scope.

    `gone` lists paths in `files` that no longer exist at the head; a deleted test is not a changed test.
    """
    problems = []
    if not TITLE.match(title.strip()):
        problems.append(f"title is not `type(scope): subject`: {title.strip()!r}")
    tiny = is_tiny(labels, body)
    wanted = TINY_SECTIONS if tiny else FULL_SECTIONS
    present = sections(body)
    names = [n.lower() for n, _ in present]
    for name in wanted:
        hits = [text for n, text in present if n.lower() == name.lower()]
        if not hits:
            problems.append(f"missing section `## {name}`")
        elif len(hits) > 1:
            problems.append(f"section `## {name}` appears {len(hits)} times")
        elif PLACEHOLDER.match(re.sub(r"[\s*_`>-]+", " ", BARE_TESTS_FIRST.sub("", hits[0])).strip() or "-"):
            problems.append(f"section `## {name}` is empty (write what applies, or `None: <reason>`)")
    order = [names.index(n.lower()) for n in wanted if n.lower() in names]
    if order != sorted(order):
        problems.append("sections are out of order; expected " + ", ".join(wanted))
    if not files:
        problems.append("the PR changes no files")
    if tiny:
        for f in files:
            if any_match(cfg["protected"], f):
                problems.append(f"tiny PR touches a protected path: {f}")
            elif not any_match(cfg["tiny"], f):
                problems.append(f"tiny PR touches logic: {f}")
        return problems
    needs_tests = [f for f in files if not any_match(cfg["tiny"], f) and not any_match(cfg["tests"], f)]
    verification = next((t for n, t in present if n.lower() == "verification"), "")
    line = re.search(r"^[ \t*_>-]*Tests first:[*_]*[ \t]*(.*)$", verification, re.I | re.M)
    said = line.group(1).strip() if line else ""
    if needs_tests and len(said) < 10:
        problems.append("`## Verification` needs a `Tests first: <which test failed before the change>` line, "
                        "or `Tests first: none, <reason>`")
    elif needs_tests and not re.match(r"none\b", said, re.I) and not any(
            any_match(cfg["tests"], f) for f in files if f not in gone):
        problems.append("`Tests first:` names a test but no test file changed; add it, or write `none, <reason>`")
    return problems


def required_kinds(files, labels, body: str, cfg: dict) -> "list[str]":
    """Every PR needs all three. A tiny PR that changes only documentation has no user flow to run."""
    docs_only = bool(files) and is_tiny(labels, body) and all(any_match(cfg["docs"], f) for f in files)
    kinds = [k for k in KINDS if not (k == "verify" and docs_only)]
    return [k for k in kinds if not (k == "check" and cfg["ci_checks"])]


def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def record_problem(rec, cfg: dict) -> "str | None":
    """Why a record does not pass, or None. Used for local records and for posted receipts."""
    if not isinstance(rec, dict) or rec.get("kind") not in KINDS:
        return "not a gate record"
    kind = rec["kind"]
    if not SHA.match(str(rec.get("sha", ""))) or not SHA256.match(str(rec.get("evidence_sha256", ""))):
        return f"{kind}: malformed commit or evidence hash"
    verdicts = ("PASS", "PASS+NOTES", "FAIL") if kind == "verify" else ("PASS", "FAIL")
    if rec.get("verdict") not in verdicts:
        return f"{kind}: unknown verdict {rec.get('verdict')!r}"
    if rec["verdict"] == "FAIL":
        return f"{kind}: verdict is FAIL"
    if kind == "check":
        want = list(cfg["check"])
        if not want or rec.get("commands") != want:
            return f"check: ran {rec.get('commands')!r}, the project check is {want!r} (is the branch up to date?)"
        return None
    if not all(_text(rec.get(k)) for k in ("reviewer", "builder", "provider")):
        return f"{kind}: reviewer, builder and provider are required"
    if rec["reviewer"].strip().casefold() == rec["builder"].strip().casefold():
        return f"{kind}: reviewer {rec['reviewer']!r} is also the builder"
    if kind == "code-review":
        if not _count(rec.get("important")):
            return "code-review: the number of Important findings is missing"
        return f"code-review: {rec['important']} Important finding(s) remain" if rec["important"] else None
    if not NON_PRODUCTION.match(str(rec.get("environment", ""))):
        return f"verify: environment {rec.get('environment')!r} is not local, ci, preview or staging"
    flows, shots = rec.get("flows"), rec.get("screenshots")
    if not isinstance(flows, list) or not flows or not all(_text(f) for f in flows):
        return "verify: name at least one user flow that was run"
    if not isinstance(shots, list) or not all(
            isinstance(s, dict) and _text(s.get("name")) and SHA256.match(str(s.get("sha256", ""))) for s in shots):
        return "verify: malformed screenshot list"
    surfaces = rec.get("surfaces")
    if not isinstance(surfaces, list):
        return "verify: surfaces are missing"
    want = cfg["verify"]["surfaces"]
    missed = [s for s in want if s not in surfaces]
    if missed:
        return f"verify: {' and '.join(missed)} not covered (this project's surfaces: {', '.join(want)})"
    unseen = [s for s in want if not any(shot_surface(shot["name"], s) for shot in shots)]
    if cfg["verify"]["screenshots"] and unseen:
        return f"verify: no screenshot of {' and '.join(unseen)} (name it {unseen[0]}-<flow>.png)"
    return None


def shot_surface(name: str, surface: str) -> bool:
    return re.match(re.escape(surface) + r"([-_.]|$)", Path(name).name, re.I) is not None


def format_receipt(rec: dict) -> str:
    lines = [MARKER, f"**{rec['kind']}: {rec['verdict']}** at `{rec['sha'][:12]}`"]
    if rec["kind"] != "check":
        lines[-1] += f" by {rec['reviewer']} ({rec['provider']})"
    lines += [f"- {f}" for f in rec.get("flows", [])]
    return "\n".join(lines) + "\n\n```json\n" + json.dumps(rec, sort_keys=True) + "\n```\n"


def parse_receipt(body: str) -> "dict | None":
    if not body.startswith(MARKER):
        return None
    blocks = re.findall(r"^```json\r?\n(.*?)\r?\n```", body, re.S | re.M)
    if len(blocks) != 1:
        return None
    try:
        rec = json.loads(blocks[0])
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def with_head_check(cfg: dict, head_cfg: "dict | None", body: str, files) -> "tuple[dict, list[str]]":
    """A PR may change the project check, or it could never pass; it must say so, and the review covers it.

    Only `check` and `ci_checks` come from the head. Every other rule stays the base's.
    """
    if CONFIG_PATH not in files:      # untouched by this PR; if it differs, the branch is only behind
        return cfg, []
    if head_cfg is None:
        return cfg, [f"the PR removes {CONFIG_PATH}"]
    keys = ("check", "ci_checks")
    if all(cfg[k] == head_cfg[k] for k in keys):
        return cfg, []
    verification = next((t for n, t in sections(body) if n.lower() == "verification"), "")
    problems = []
    if not re.search(r"^[ \t*_>-]*Check changed:[*_]*[ \t]*\S.{9,}$", verification, re.I | re.M):
        problems.append("the PR changes the project check; add `Check changed: <old, new and why>` to `## Verification`")
    return {**cfg, **{k: head_cfg[k] for k in keys}}, problems


def combine(results, names) -> dict:
    """Per name: any failure decides, then anything still running, then success."""
    out = {}
    for name in names:
        states = [state for n, state in results if n == name]
        bad = [state for state in states if state not in ("success", "pending")]
        if states:
            out[name] = bad[0] if bad else "pending" if "pending" in states else "success"
    return out


def all_docs(files, cfg: dict) -> bool:
    return bool(files) and all(any_match(cfg["docs"], f) and not any_match(cfg["protected"], f) for f in files)


def judge(pr: dict, comments, ci: dict, cfg: dict) -> "tuple[list[str], list[str]]":
    """(problems, waiting). The PR passes only when both are empty. Comments must be oldest first."""
    problems = structure_problems(pr["title"], pr["body"], pr["labels"], pr["files"], cfg, pr.get("gone", ()))
    waiting = []
    if pr.get("behind") and not all_docs(pr["files"], cfg):
        n = pr["behind"]
        problems.insert(0, f"{n} commit{'s'[:n > 1]} behind `{pr['base']}`: bring the branch up to date, then redo the checks")
    for kind in required_kinds(pr["files"], pr["labels"], pr["body"], cfg):
        mine = [r for r in (parse_receipt(c["body"]) for c in comments if c["permission"] in WRITERS)
                if r and r.get("kind") == kind and r.get("pr") == pr["number"] and r.get("sha") == pr["head"]]
        problem = record_problem(mine[-1], cfg) if mine else f"{kind}: no receipt for head {pr['head'][:12]}"
        if problem:
            problems.append(problem)
    for name in cfg["ci_checks"]:
        state = ci.get(name, "missing")
        if state == "pending":
            waiting.append(f"CI check `{name}` is still running")
        elif state != "success":
            problems.append(f"CI check `{name}` is {state} on head {pr['head'][:12]}")
    return problems, waiting


REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def valid_config(cfg) -> dict:
    lists = ("check", "ci_checks", "tests", "tiny", "docs", "protected")
    ok = isinstance(cfg, dict) and all(
        isinstance(cfg.get(k), list) and all(_text(v) for v in cfg[k]) for k in lists)
    verify = cfg.get("verify") if ok else None
    if (not ok or not isinstance(verify, dict) or not isinstance(verify.get("surfaces"), list)
            or not verify["surfaces"] or not all(_text(s) for s in verify["surfaces"])
            or not isinstance(verify.get("screenshots"), bool) or not (cfg["check"] or cfg["ci_checks"])
            or not isinstance(cfg.get("remote", "origin"), str) or not REMOTE.fullmatch(cfg.get("remote", "origin"))):
        raise GateError(f"{CONFIG_PATH} is not a valid gate config; run `psf template install`")
    return cfg


# --- git and GitHub -----------------------------------------------------------------------------------------------

def run(*args: str, cwd=None) -> str:
    try:
        p = subprocess.run(args, capture_output=True, text=True, cwd=cwd)
    except OSError as e:
        raise GateError(f"cannot run {args[0]}: {e}") from None
    if p.returncode != 0:
        raise GateError(f"{' '.join(args[:4])} failed: {p.stderr.strip()[:400]}")
    return p.stdout


def api(path: str, *extra: str):
    return json.loads(run("gh", "api", path, *extra))


def api_pages(path: str) -> list:
    return [item for page in json.loads(run("gh", "api", path, "--paginate", "--slurp")) for item in page]


def head_sha(cwd=None) -> str:
    return run("git", "rev-parse", "HEAD", cwd=cwd).strip()


def top(cwd=None) -> Path:
    return Path(run("git", "rev-parse", "--show-toplevel", cwd=cwd).strip())


def records_dir(sha: str, cwd=None) -> Path:
    where = run("git", "rev-parse", "--path-format=absolute", "--git-path", "pr-gate", cwd=cwd).strip()
    return Path(where) / sha


def local_config(cwd=None) -> dict:
    try:
        return valid_config(json.loads((top(cwd) / CONFIG_PATH).read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise GateError(f"cannot read {CONFIG_PATH}: {e}") from None


def file_at(repo: str, path: str, ref: str) -> "bytes | None":
    """A file at a commit, or None when the commit does not have it. Any other error stops the gate."""
    try:
        data = api(f"repos/{repo}/contents/{path}?ref={ref}")
    except GateError as e:
        if "HTTP 404" in str(e):
            return None
        raise
    return base64.b64decode(data["content"])


def commits_behind(repo: str, base: str, head: str) -> int:
    """Page 2 of one commit: the count without the diff. The PR's own `base.sha` is old, so ask by the branch name."""
    return api(f"repos/{repo}/compare/{quote(base, safe='')}...{head}?per_page=1&page=2")["behind_by"]


def load_pr(repo: str, number: int) -> dict:
    raw = api(f"repos/{repo}/pulls/{number}")
    files = api_pages(f"repos/{repo}/pulls/{number}/files?per_page=100")
    if len(files) != raw["changed_files"] or len(files) >= MAX_API_FILES:
        raise GateError(f"GitHub listed {len(files)} of {raw['changed_files']} changed files; split the PR")
    renamed = {f["previous_filename"] for f in files if f.get("previous_filename")}
    names = {f["filename"] for f in files} | renamed
    gone = {f["filename"] for f in files if f.get("status") == "removed"} | renamed
    default = raw["base"]["repo"]["default_branch"]
    return {"number": number, "title": raw["title"] or "", "body": raw["body"] or "", "state": raw["state"],
            "labels": [x["name"] for x in raw["labels"]], "files": sorted(names), "gone": gone,
            "head": raw["head"]["sha"], "base": raw["base"]["ref"], "default": default,
            "behind": commits_behind(repo, raw["base"]["ref"], raw["head"]["sha"]),
            "rules": api(f"repos/{repo}/commits/{default}")["sha"]}


def load_comments(repo: str, number: int) -> "list[dict]":
    allowed, out = {}, []
    for c in api_pages(f"repos/{repo}/issues/{number}/comments?per_page=100"):
        login, body = (c.get("user") or {}).get("login"), c.get("body") or ""
        if not login or not body.startswith(MARKER):
            continue
        if login not in allowed:
            try:
                allowed[login] = api(f"repos/{repo}/collaborators/{login}/permission")["permission"]
            except GateError:   # a read-only token may not ask; then only the owner counts
                allowed[login] = "admin" if c.get("author_association") == "OWNER" else "none"
        out.append({"body": body, "permission": allowed[login], "id": c["id"]})
    return sorted(out, key=lambda c: c["id"])


def load_ci(repo: str, sha: str, names) -> dict:
    """One result per wanted check. Checks that share a name must all pass."""
    if not names:
        return {}
    runs = [c for page in json.loads(run("gh", "api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
                                         "--paginate", "--slurp")) for c in page["check_runs"]]
    results = [(c["name"], (c["conclusion"] or "missing") if c["status"] == "completed" else "pending") for c in runs]
    newest = {s["context"]: s["state"] for s in reversed(api_pages(f"repos/{repo}/commits/{sha}/statuses?per_page=100"))}
    return combine([*results, *newest.items()], names)


# --- commands -----------------------------------------------------------------------------------------------------

def save_record(rec: dict) -> Path:
    where = records_dir(rec["sha"])
    where.mkdir(parents=True, exist_ok=True)
    path = where / f"{rec['kind']}.json"
    path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def read_records(sha: str, cwd=None) -> "dict[str, dict]":
    out = {}
    for kind in KINDS:
        path = records_dir(sha, cwd) / f"{kind}.json"
        if path.exists():
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                raise GateError(f"unreadable {kind} record; make it again") from None
            if not isinstance(rec, dict) or rec.get("kind") != kind or rec.get("sha") != sha:
                raise GateError(f"the {kind} record is for something else; make it again")
            out[kind] = rec
    return out


def clean_head() -> str:
    dirty = run("git", "status", "--porcelain", "--untracked-files=normal").strip()
    if dirty:
        raise GateError("commit or remove these first; a result must describe the commit:\n" + dirty[:600])
    # `git status` stays silent about changes to, or the absence of, files marked assume-unchanged or skip-worktree.
    hidden = [line[2:] for line in run("git", "ls-files", "-v", "-z", "--full-name", ":/").split("\0")
              if line and (line[0].islower() or line[0] == "S")]
    if hidden:
        raise GateError("changes to these are hidden from git, so a result would not describe the commit; undo `git update-index "
                        "--assume-unchanged` or `--skip-worktree`, or use a full checkout (`git sparse-checkout disable`):\n"
                        + "\n".join(hidden)[:600])
    return head_sha()


def report(rec: dict, cfg: dict) -> int:
    """Save a result. An unusable PASS is refused, so it cannot replace a good one; a FAIL is always kept."""
    rec["recorded_at"] = time.time_ns()
    problem = record_problem(rec, cfg)
    if problem and rec["verdict"] != "FAIL":
        print(f"pr-gate: not recorded: {problem}", file=sys.stderr)
        return 1
    path = save_record(rec)
    print(f"pr-gate: recorded {rec['kind']} {rec['verdict']} for {rec['sha'][:12]} ({path})")
    return 1 if problem else 0


def output_of(p: subprocess.Popen):
    """What a command prints, until it ends. A server or other process it leaves running keeps the pipe open; do not wait for that."""
    fd, stop = p.stdout.fileno(), None
    while stop is None or time.monotonic() < stop:
        if stop is None and p.poll() is not None:
            stop = time.monotonic() + 5            # what it printed is already in the pipe; the limit is for a chatty leftover
        if select.select([fd], [], [], 0.5)[0]:
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            yield chunk
        elif stop is not None:
            break
    print("\npr-gate: the command ended, but a process it started is still running. Its output is closed now, so it may stop. "
          "If the check needs it, `wait` for it, or send its output to a file.", flush=True)


def cmd_run_check(_args) -> int:
    cfg, sha = local_config(), clean_head()
    adapter = top() / "sdlc.yml"
    if cfg.get("adapter_sha256") and adapter.exists() \
            and hashlib.sha256(adapter.read_bytes()).hexdigest() != cfg["adapter_sha256"]:
        raise GateError("sdlc.yml changed since the last install; run `psf template install` and commit")
    log, failed = hashlib.sha256(), None
    (records_dir(sha) / "check.json").unlink(missing_ok=True)   # whatever happens now replaces the old result
    for command in cfg["check"]:
        print(f"$ {command}", flush=True)
        # Python's cache folders would make the commit look changed in a repo that does not ignore them.
        # No input: a check that asks for some would wait forever when nobody is there to answer.
        p = subprocess.Popen(command, shell=True, cwd=top(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        for chunk in output_of(p):
            log.update(chunk)
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        if p.wait() != 0:
            failed = command
            break
    if not cfg["check"]:
        print("pr-gate: nothing to run here; this project's check runs in CI (" + ", ".join(cfg["ci_checks"]) + ")")
        return 0
    if not failed and clean_head() != sha:
        raise GateError("HEAD moved while the check ran; run it again")
    return report({"kind": "check", "sha": sha, "verdict": "FAIL" if failed else "PASS",
                   "commands": cfg["check"], "evidence_sha256": log.hexdigest()}, cfg)


def hash_evidence(path: Path) -> "tuple[str, list[dict]]":
    if not path.exists():
        raise GateError(f"evidence {path} does not exist")
    files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
    root = path.parent if path.is_file() else path
    if not files or not any(p.stat().st_size for p in files):
        raise GateError(f"evidence {path} is empty")
    total, shots = hashlib.sha256(), []
    for p in files:
        digest, name = hashlib.sha256(p.read_bytes()).hexdigest(), p.relative_to(root).as_posix()
        total.update(f"{name}\0{digest}\n".encode())
        if IMAGE_BYTES.match(p.read_bytes()[:16]):
            shots.append({"name": name, "sha256": digest})
    return total.hexdigest(), shots


def cmd_record(args) -> int:
    cfg, sha = local_config(), clean_head()
    unknown = [s for s in args.surface if s not in cfg["verify"]["surfaces"]]
    if unknown:
        raise GateError(f"unknown surface {', '.join(unknown)}; this project has {', '.join(cfg['verify']['surfaces'])}")
    digest, shots = hash_evidence(Path(args.evidence))
    rec = {"kind": args.kind, "sha": sha, "verdict": args.verdict, "reviewer": args.reviewer,
           "builder": args.builder, "provider": args.provider, "evidence_sha256": digest}
    if args.kind == "code-review":
        rec["important"] = args.important
        if args.important:
            rec["verdict"] = "FAIL"
    else:
        rec.update(environment=args.environment, surfaces=args.surface, flows=args.flow, screenshots=shots)
    return report(rec, cfg)


def repo_from_url(url: str) -> str:
    """`owner/name` from the URL of a git remote, or "" when it does not show one: a local path, or more folders than two."""
    m = re.fullmatch(r"(?:(?!file:)[\w+.-]+://[^/]+/|(?:[^/:@]+@)?[^/:@]+:)([\w.-]+/[\w.-]+?)(?:\.git)?/?", url.strip())
    return m[1] if m else ""


def repo_name(args) -> str:
    """The repo that gets the PRs. With another remote than `origin`, `gh` would name the wrong one."""
    if args.repo:
        return args.repo
    hint = "pass --repo <owner/name>"
    try:
        remote = local_config().get("remote", "origin") if (top() / CONFIG_PATH).exists() else "origin"
    except GateError:            # judging reports the broken config; it must still find the PR, to replace an old success
        adapter = top() / "sdlc.yml"
        named = re.search(r"""^remote:\s*["']?([\w.-]+)""", adapter.read_text(encoding="utf-8"), re.M) if adapter.exists() else None
        remote = named[1] if named else "origin"
    if remote == "origin":
        return run("gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
    try:
        name = repo_from_url(run("git", "remote", "get-url", remote))
    except GateError:
        raise GateError(f"this checkout has no git remote `{remote}`; {hint}") from None
    if not name:         # without the URL: it may hold a password
        raise GateError(f"the URL of the git remote `{remote}` does not show which GitHub repo it is; {hint}")
    return name


def cmd_publish(args) -> int:
    repo, sha = repo_name(args), head_sha()
    try:
        pr = load_pr(repo, args.pr)
        if pr["head"] == sha:
            post_records(repo, sha, args)
    except Exception as e:
        replace_old_status(repo, args.pr, e, only_at=sha)
        raise
    if pr["head"] != sha:        # says nothing about the PR's commit, so its status stays
        raise GateError(f"PR #{args.pr} head is {pr['head'][:12]}, this checkout is {sha[:12]}")
    args.status = True
    return cmd_gate(args)


def post_records(repo: str, sha: str, args) -> None:
    records = read_records(sha)
    posted = [parse_receipt(c["body"]) for c in load_comments(repo, args.pr) if c["permission"] in WRITERS]
    for kind, rec in records.items():
        receipt = dict(rec, pr=args.pr)
        same = [r for r in posted if r and r.get("kind") == kind and r.get("pr") == args.pr and r.get("sha") == sha]
        if receipt in same:
            continue
        # An older PASS must not cancel a newer result that someone else posted. A FAIL is always posted.
        if rec["verdict"] != "FAIL" and any(
                r["recorded_at"] > rec["recorded_at"] if isinstance(r.get("recorded_at"), int) else r.get("verdict") == "FAIL"
                for r in same):
            print(f"pr-gate: a newer {kind} result is already on the PR; kept that one")
            continue
        run("gh", "pr", "comment", str(args.pr), "--repo", repo, "--body", format_receipt(receipt))
        print(f"pr-gate: posted {kind} {rec['verdict']} for #{args.pr}")


def trusted_rules(repo: str, pr: dict) -> "tuple[dict, int | None]":
    """The rules come from the default branch as it is now, so neither a PR nor its base branch can change them.

    Returns the config, and an exit code when the default branch's own (different) gate did the judging.
    """
    script = file_at(repo, GATE_PATH, pr["rules"])
    config = file_at(repo, CONFIG_PATH, pr["rules"])
    if script is None or config is None:
        print(f"pr-gate: `{pr['default']}` has no gate yet, so this PR is judged by its own copy")
        return local_config(), None
    if script != Path(__file__).read_bytes():
        if os.environ.get("PR_GATE_TRUSTED"):
            raise GateError(f"the gate on `{pr['default']}` changed while it ran; run it again")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "pr_gate.py"
            path.write_bytes(script)
            print(f"pr-gate: judging with the gate from `{pr['default']}` at {pr['rules'][:12]}", flush=True)
            return {}, subprocess.run([sys.executable, "-I", str(path), *sys.argv[1:], "--repo", repo],
                                      env=dict(os.environ, PR_GATE_TRUSTED="1")).returncode
    return parse_config(config, pr["default"]), None


def parse_config(data: bytes, where: str) -> dict:
    try:
        return valid_config(json.loads(data))
    except ValueError:
        raise GateError(f"{CONFIG_PATH} on `{where}` is not JSON") from None


def set_status(repo: str, sha: str, context: str, state: str, text: str) -> None:
    run("gh", "api", f"repos/{repo}/statuses/{sha}", "-f", f"state={state}", "-f", f"context={context}",
        "-f", f"description={text[:135]}")


def status_context(pr: dict) -> str:
    """A status belongs to a commit, not to a PR. Only a PR into the default branch may set the one that merges need."""
    return STATUS_CONTEXT if pr["base"] == pr["default"] else f"{STATUS_CONTEXT}/{pr['base']}"


def public_reason(why: Exception) -> str:
    """Everyone can read a status, so a reason that names a local path, and with it a user, stays in the terminal."""
    has_path = re.search(r"""(?<![\w./-])/\S|\\""", re.sub(r"https?://[\w.-]+(:\d+)?", "url", str(why)))
    return "could not judge; the output of the gate says why" if has_path else f"could not judge: {why}"


def replace_old_status(repo: str, number: int, why: Exception, only_at: str = "") -> None:
    """An earlier success on this commit must not outlive a judge that could not finish."""
    try:
        raw = api(f"repos/{repo}/pulls/{number}")
        if only_at and raw["head"]["sha"] != only_at:
            return
        where = {"base": raw["base"]["ref"], "default": raw["base"]["repo"]["default_branch"]}
        set_status(repo, raw["head"]["sha"], status_context(where), "error", public_reason(why))
    except Exception as also:
        print(f"pr-gate: the old status may still show; could not replace it: {also}", file=sys.stderr)


def cmd_gate(args) -> int:
    repo = repo_name(args)
    try:
        return judge_pr(repo, args)
    except Exception as e:
        if args.status:
            replace_old_status(repo, args.pr, e)
        raise


def judge_pr(repo: str, args) -> int:
    pr = load_pr(repo, args.pr)
    cfg, done = trusted_rules(repo, pr)
    if done is not None:
        return done
    head_config = file_at(repo, CONFIG_PATH, pr["head"])
    cfg, extra = with_head_check(cfg, parse_config(head_config, "the PR head") if head_config else None, pr["body"], pr["files"])
    problems, waiting = judge(pr, load_comments(repo, args.pr), load_ci(repo, pr["head"], cfg["ci_checks"]), cfg)
    problems = extra + problems
    after = api(f"repos/{repo}/pulls/{args.pr}")
    if after["head"]["sha"] != pr["head"] or after["base"]["ref"] != pr["base"] \
            or not all_docs(pr["files"], cfg) and commits_behind(repo, pr["base"], pr["head"]) != pr["behind"]:
        raise GateError("the PR's head or base moved while judging; run the gate again")
    state = "failure" if problems else "pending" if waiting else "success"
    print(f"pr-gate: #{args.pr} at {pr['head'][:12]}: {state}")
    for line in problems + waiting:
        print(f"  - {line}")
    if args.status:
        text = (problems + waiting or ["structure, check, verify and code-review pass on this commit"])
        more = f" (+{len(text) - 1} more)" if len(text) > 1 else ""
        set_status(repo, pr["head"], status_context(pr), state, text[0][:120] + more)
    return 0 if state == "success" else 1


def docs_only(cfg: dict, cwd: Path) -> bool:
    """Every file on this branch is documentation. False when that cannot be told."""
    for base in (f"{cfg.get('remote', 'origin')}/{name}" for name in ("HEAD", "main", "master")):
        try:
            changed = run("git", "diff", "--name-only", "-z", f"{base}...HEAD", cwd=cwd).split("\0")
            break
        except GateError:
            continue
    else:
        return False
    return all_docs([f for f in changed if f], cfg)


def uses_gate(cwd: Path) -> bool:
    """False for another repo that never installed the gate: this project's hook has no say there."""
    try:
        if (top(cwd) / CONFIG_PATH).exists():
            return True
    except GateError as e:
        if cwd.is_dir() and "not a git repository" in str(e):
            return False
        raise             # an unreadable target, such as `cd "$DIR"`, may be this project: block
    common = ("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    return run(*common, cwd=cwd) == run(*common, cwd=Path(__file__).parent)


QUOTES = r"""["'\\]*"""          # the shell drops these, also inside a word: g"h", \gh
GH = rf"""\bg{QUOTES}h["'\\)`]*\s+"""          # also $(which gh)
CREATE = QUOTES + "(?:" + "|".join(QUOTES.join(word) for word in ("create", "new")) + r")\b"
SHELL_WORD = re.compile(r"""((?:"[^"]*"|'[^']*'|[^\s"'])+)\s+""")          # quotes may be anywhere in a word


def is_pr_create(command: str) -> bool:
    """`gh pr create`, with options before or after `pr`. Reads word by word and visits each place once, so it stays fast."""
    joined = command.replace("\\\n", "")                         # as the shell reads it, also inside a word
    return any(_is_pr_create(text) for text in {joined, command.replace("\\\n", " ")})


def _is_pr_create(text: str) -> bool:
    todo, seen = [(m.end(), False) for m in re.finditer(GH, text)], set()
    while todo:
        at, after_pr = place = todo.pop()
        if place in seen:
            continue
        seen.add(place)
        if after_pr and re.compile(CREATE).match(text, at):
            return True
        found = SHELL_WORD.match(text, at)
        if not found:
            continue
        word = re.sub(QUOTES, "", found[1])
        if word == "pr" and not after_pr:
            todo.append((found.end(), True))
        elif word.startswith("-"):
            value = SHELL_WORD.match(text, found.end())
            takes_value = word in ("-R", "--repo")
            if not takes_value:                                 # an unknown option: the next word may be its value or not
                todo.append((found.end(), after_pr))
            if value and (takes_value or value[1].strip("\"'")[:1] != "-"):
                todo.append((value.end(), after_pr))
    # Words with escaped quotes defeat the reader above; this plain pattern takes any text as a word.
    return re.search(GH + r"(?:-\S+(?:\s+|=)\S+\s+)*pr\s+(?:create|new)\b", text) is not None


def first_cd(command: str) -> str:
    """The folder of a `cd` that starts the command, or "" without one. Stops when only a shell could tell the folder."""
    cd = re.match(r"""\s*cd[ \t]+(?:--[ \t]+)?("[^"]*"|'[^']*'|(?:\\.|[^\s;&|"'\\])+)([^;&|\n]*)""", command)
    if not cd:
        return ""
    folder, rest = cd.groups()
    if (folder[0] != "'" and re.search(r"[$`]", folder)) or re.search(r"[$`]", rest) or rest[:1].strip():
        raise GateError(f"cannot tell which folder `{cd.group(0).strip()}` means; write the folder out")
    return folder[1:-1] if folder[0] in "\"'" else os.path.expanduser(re.sub(r"\\(.)", r"\1", folder))


def cmd_hook(_args) -> int:
    """Claude Code PreToolUse hook. Exit 2 blocks `gh pr create` and shows the reason to the agent."""
    try:
        event = json.loads(sys.stdin.read() or "{}")
        command = (event.get("tool_input") or {}).get("command")
    except (ValueError, AttributeError):
        return 0
    if not isinstance(command, str) or not is_pr_create(command):
        return 0
    try:
        cwd = Path(event.get("cwd") or ".")
        cwd = cwd / first_cd(command)
        if not uses_gate(cwd):
            return 0
        cfg, sha = local_config(cwd), head_sha(cwd)
        records = read_records(sha, cwd)
        no_flow = re.search(r"\bsize:\s*tiny\b", command, re.I) and docs_only(cfg, cwd)
        problems = []
        for kind in KINDS:
            if (kind == "verify" and no_flow) or (kind == "check" and cfg["ci_checks"]):
                continue
            problem = record_problem(records[kind], cfg) if kind in records else f"{kind}: not recorded"
            if problem:
                problems.append(problem)
    except GateError as e:
        problems, sha = [str(e)], "unknown"
    if problems:
        print(f"Blocked: this PR is not ready at HEAD {sha[:12]}.\n- " + "\n- ".join(problems)
              + f"\nSee docs/SDLC.md; record results with `python3 {GATE_PATH}`.", file=sys.stderr)
        return 2
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="pr_gate.py", description="Same structure and QA for every PR, per head commit.")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("run-check", help="run the project check on HEAD and record it").set_defaults(func=cmd_run_check)
    r = sub.add_parser("record", help="record a verify or code-review result for HEAD")
    r.add_argument("kind", choices=["verify", "code-review"])
    r.add_argument("--verdict", required=True, choices=["PASS", "PASS+NOTES", "FAIL"])
    r.add_argument("--reviewer", required=True, help="who judged; must differ from the builder")
    r.add_argument("--builder", required=True, help="who wrote the change")
    r.add_argument("--provider", required=True, help="model or person behind the reviewer")
    r.add_argument("--evidence", required=True, help="file or folder with the evidence (review text, screenshots, output)")
    r.add_argument("--important", type=int, help="code-review: Important findings still open")
    r.add_argument("--environment", default="local", help="verify: local, ci, preview or staging")
    r.add_argument("--surface", action="append", default=[], help="verify: a surface covered (repeat)")
    r.add_argument("--flow", action="append", default=[], help="verify: a user flow that was run (repeat)")
    r.set_defaults(func=cmd_record)
    for name, func, text in (("publish", cmd_publish, "post HEAD's records on the PR, then judge it"),
                             ("gate", cmd_gate, "judge a PR on its exact head commit")):
        s = sub.add_parser(name, help=text)
        s.add_argument("--pr", type=int, required=True)
        s.add_argument("--repo", help="owner/name (default: this checkout's repo)")
        if name == "gate":
            s.add_argument("--status", action="store_true", help="also set the `pr-gate` commit status")
        s.set_defaults(func=func)
    sub.add_parser("hook", help="PreToolUse hook: block `gh pr create` until HEAD is ready").set_defaults(func=cmd_hook)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except GateError as e:
        print(f"pr-gate: {e}", file=sys.stderr)
    except Exception as e:   # a bug or an unexpected answer is never "judged"
        print(f"pr-gate: unexpected {type(e).__name__}: {e}", file=sys.stderr)
    return CANNOT_JUDGE


if __name__ == "__main__":
    sys.exit(main())
