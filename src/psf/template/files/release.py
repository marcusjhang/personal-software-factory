#!/usr/bin/env python3
"""Release check: is this commit a finished product, not only a set of merged PRs?

Installed by `psf template install`. Do not edit it here. Run it on the commit you want to release.

  release.py scan                find leftovers in the shipped files: placeholders, unfinished code, dead buttons
  release.py record ...          record what a fresh person or agent found by using the product as a new user
  release.py check               judge HEAD: scan, project check and record must all pass

A line that looks like a leftover but is meant to be there ends with `release-ok: <reason>`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True      # a cache folder here would make the commit look changed
import pr_gate as g  # noqa: E402

ITEMS = {
    "new-user": "a new user got from nothing to the first useful result with only what the product and its README say",
    "main-flows": "every main flow works from start to finish",
    "empty-states": "every screen or output makes sense with nothing in it",
    "error-states": "bad input, no network and failed steps say what happened and what to do",
}
MAY_SKIP = {"empty-states", "error-states"}
TEXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte", ".html", ".css", ".swift", ".m", ".kt", ".go",
        ".rs", ".rb", ".php", ".json", ".strings", ".xcstrings", ".plist", ".txt", ".toml", ".yml", ".yaml", ".j2", ".njk"}
NOT_SHIPPED = ["scripts/pr-gate/**", ".github/**", ".claude/**", ".agents/**", "docs/**", "**/*lock*", "sdlc.yml",
               "**/fixtures/**", "**/node_modules/**", "**/vendor/**"]
LEFTOVERS = [
    ("placeholder text", re.compile(r"lorem ipsum|\bcoming soon\b|\byour (?:text|title|name|company|email|link) here\b|"
                                    r"\b(?:insert|replace) (?:text|title|image|link|this)\b|\bplaceholder (?:text|copy|image)\b", re.I)),
    ("unfinished code", re.compile(r"(?:#|//|/\*|<!--|\*)\s*(?:TODO|FIXME|XXX|HACK)\b|\bNotImplementedError\b|"
                                   r"\bfatalError\(\"(?:TODO|not implemented)|\bnot (?:yet )?implemented\b", re.I)),
    ("control that does nothing", re.compile(r"href=[\"']#[\"']|href=[\"']javascript:void|onClick=\{\s*\(\)\s*=>\s*\{\s*\}\s*\}|"
                                             r"\bButton\([^)]*\)\s*\{\s*\}|\baction:\s*\{\s*\}")),
    ("sample address", re.compile(r"\b(?:https?://(?:www\.)?|@)example\.(?:com|org|net)\b|\b555-01\d\d\b", re.I)),
]
ALLOWED = re.compile(r"release-ok:\s*\S.{4,}")


def scan(root: Path, cfg: dict) -> "list[str]":
    found = []
    for rel in g.run("git", "ls-files", "-z", cwd=root).split("\0"):
        path = root / rel
        if not rel or path.suffix.lower() not in TEXT or not path.is_file() \
                or g.any_match(NOT_SHIPPED, rel) or g.any_match(cfg["tests"], rel):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if ALLOWED.search(line):
                continue
            for what, pattern in LEFTOVERS:
                hit = pattern.search(line)
                if hit:
                    found.append(f"{rel}:{number}: {what}: {hit.group(0)[:60]}")
    return found


def record_path(sha: str) -> Path:
    return g.records_dir(sha) / "release.json"


def record_problems(rec: dict, cfg: dict, sha: str) -> "list[str]":
    if not isinstance(rec, dict) or rec.get("sha") != sha or not isinstance(rec.get("items"), dict):
        return ["the release record is for another commit or is malformed"]
    problems = []
    for name, meaning in ITEMS.items():
        item = rec["items"].get(name) or {}
        state, note = item.get("state"), item.get("note")
        if state == "skip" and name in MAY_SKIP and note:
            continue
        if state != "pass" or not note:
            problems.append(f"{name}: {'failed: ' + str(note) if state == 'fail' else 'not shown'} ({meaning})")
    if str(rec.get("reviewer", "")).strip().casefold() == str(rec.get("builder", "")).strip().casefold():
        problems.append("the reviewer is also the builder")
    bugs = rec.get("serious_bugs")
    if not isinstance(bugs, list):
        problems.append("known serious bugs were not stated")
    else:
        problems += [f"known serious bug: {bug}" for bug in bugs]
    if cfg["verify"]["screenshots"]:
        names = [s.get("name", "") for s in rec.get("screenshots") or []]
        problems += [f"no screenshot of {s} (name it {s}-<flow>.png)" for s in cfg["verify"]["surfaces"]
                     if not any(g.shot_surface(n, s) for n in names)]
    return problems


def pairs(values, state: str) -> dict:
    out = {}
    for value in values:
        name, _, note = value.partition("=")
        if name not in ITEMS or not note.strip():
            raise g.GateError(f"write {state} items as <item>=<what was done>; items: {', '.join(ITEMS)}")
        out[name] = {"state": state, "note": note.strip()}
    return out


def cmd_scan(_args) -> int:
    found = scan(g.top(), g.local_config())
    for line in found:
        print(line)
    print(f"release: {len(found)} leftover(s)")
    return 1 if found else 0


def cmd_record(args) -> int:
    cfg, sha = g.local_config(), g.clean_head()
    if args.no_serious_bugs == bool(args.serious_bug):
        raise g.GateError("state the known serious bugs: --no-serious-bugs, or --serious-bug \"...\" for each")
    digest, shots = g.hash_evidence(Path(args.evidence))
    rec = {"kind": "release", "sha": sha, "reviewer": args.reviewer, "builder": args.builder, "provider": args.provider,
           "items": {**pairs(args.passed, "pass"), **pairs(args.skip, "skip"), **pairs(args.failed, "fail")},
           "serious_bugs": args.serious_bug, "evidence_sha256": digest, "screenshots": shots, "recorded_at": time.time_ns()}
    path = record_path(sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    problems = record_problems(rec, cfg, sha)
    print(f"release: recorded for {sha[:12]}")
    for p in problems:
        print(f"  - {p}")
    return 1 if problems else 0


def cmd_check(_args) -> int:
    cfg, sha = g.local_config(), g.clean_head()
    problems = scan(g.top(), cfg)
    if cfg["check"]:
        done = g.read_records(sha).get("check")
        problem = g.record_problem(done, cfg) if done else "check: not run on this commit (pr_gate.py run-check)"
        problems += [problem] if problem else []
    path = record_path(sha)
    problems += record_problems(json.loads(path.read_text(encoding="utf-8")), cfg, sha) if path.exists() \
        else ["no new-user pass was recorded for this commit (release.py record)"]
    print(f"release: {sha[:12]}: {'not ready' if problems else 'ready'}")
    for p in problems:
        print(f"  - {p}")
    if not problems and not cfg["check"]:
        print("  note: the project check runs in CI; confirm it passed on this commit")
    return 1 if problems else 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="release.py", description="Is this commit a finished product?")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("scan", help="find placeholders, unfinished code and dead controls").set_defaults(func=cmd_scan)
    r = sub.add_parser("record", help="record a new-user pass on HEAD; items: " + ", ".join(ITEMS))
    r.add_argument("--reviewer", required=True)
    r.add_argument("--builder", required=True)
    r.add_argument("--provider", required=True)
    r.add_argument("--evidence", required=True, help="file or folder")
    r.add_argument("--pass", dest="passed", action="append", default=[], metavar="ITEM=NOTE")
    r.add_argument("--fail", dest="failed", action="append", default=[], metavar="ITEM=NOTE")
    r.add_argument("--skip", action="append", default=[], metavar="ITEM=REASON", help=", ".join(sorted(MAY_SKIP)) + " only")
    r.add_argument("--serious-bug", action="append", default=[], metavar="TEXT")
    r.add_argument("--no-serious-bugs", action="store_true")
    r.set_defaults(func=cmd_record)
    sub.add_parser("check", help="judge HEAD").set_defaults(func=cmd_check)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (g.GateError, ValueError, OSError) as e:
        print(f"release: {e}", file=sys.stderr)
        return g.CANNOT_JUDGE


if __name__ == "__main__":
    sys.exit(main())
