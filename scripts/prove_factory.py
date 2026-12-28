#!/usr/bin/env python3
"""Prove the SDLC template on five kinds of repo, for real. Needs macOS with Xcode and XcodeGen, Node and uv.

  uv run python scripts/prove_factory.py [--kind web] [--json out.json]

For each canary: install the last released template, upgrade it, roll back, remove it; make a change; run its real
project check and its real user flow (browser, simulator, app window or command); then judge complete PRs, and PRs with one
rule broken each, with the installed gate. GitHub is a local stand-in, so nothing is posted and no Actions run.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASED = "v0.4.1"
CHECKS = {
    "web": "npm run -s check",
    "python": "python3 -m unittest discover -s tests",
    "newsletter": "python3 -m unittest discover -s tests",
    "mac-app": "swift test -q",
    "ios-app": "./check.sh",
}
BROWSER = {"web", "newsletter"}
SECTIONS = {"Why": "People asked for it.", "What changed": "One small feature.", "Scope": "This screen only.",
            "Tradeoffs": "None: there was one simple way.", "Blast Radius": "The one place that shows it.",
            "Verification": "Tests first: the new test failed before the change and passes now."}


def body(**over) -> str:
    return "\n\n".join(f"## {k}\n{v}" for k, v in {**SECTIONS, **over}.items() if v is not None)


class Canary:
    def __init__(self, kind: str, tmp: Path):
        self.kind, self.rows = kind, []
        self.repo, self.evidence, self.state = tmp / "repo", tmp / "evidence", tmp / "gh.json"
        self.evidence.mkdir()
        (tmp / "bin").mkdir()
        gh = tmp / "bin/gh"
        gh.write_text(f"#!{sys.executable}\n" + (ROOT / "canaries/fake_gh.py").read_text())
        gh.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_GH": str(self.state),
                    "GIT_AUTHOR_NAME": "canary", "GIT_AUTHOR_EMAIL": "canary@psf.test",
                    "GIT_COMMITTER_NAME": "canary", "GIT_COMMITTER_EMAIL": "canary@psf.test"}
        self.old = tmp / "old"
        data = subprocess.run(["git", "archive", RELEASED, "src"], cwd=ROOT, capture_output=True).stdout
        if not data:
            sys.exit(f"tag {RELEASED} is not here; run `git fetch --tags`")
        tarfile.open(fileobj=io.BytesIO(data)).extractall(self.old, filter="data")

    def sh(self, *args, ok=True, stdin=None, env=None):
        p = subprocess.run(args, cwd=self.repo, env=env or self.env, capture_output=True, text=True, input=stdin)
        if ok and p.returncode:
            raise RuntimeError(f"{' '.join(map(str, args))[:120]} -> {p.returncode}\n{(p.stdout + p.stderr)[-1500:]}")
        return p

    def psf(self, *args, old=False, ok=True):
        env = {**self.env, "PYTHONPATH": str(self.old / "src" if old else ROOT / "src")}
        return self.sh(sys.executable, "-m", "psf.cli", "template", *args, env=env, ok=ok)

    def gate(self, *args, **kw):
        return self.sh("python3", "scripts/pr-gate/pr_gate.py", *args, **kw)

    def release(self, *args, **kw):
        return self.sh("python3", "scripts/pr-gate/release.py", *args, **kw)

    def commit(self, message: str) -> str:
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-qm", message)
        return self.head()

    def head(self) -> str:
        return self.sh("git", "rev-parse", "HEAD").stdout.strip()

    def tree(self) -> str:
        return self.sh("git", "rev-parse", "HEAD^{tree}").stdout.strip()

    def note(self, group: str, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append({"kind": self.kind, "group": group, "name": name, "ok": bool(ok), "detail": detail.strip()[-1500:]})

    # --- lifecycle
    def lifecycle(self) -> None:
        shutil.copytree(ROOT / "canaries" / self.kind / "base", self.repo)
        self.sh("git", "init", "-q", "-b", "main")
        self.commit("app")
        plain = self.tree()
        self.psf("init", "--kind", self.kind, "--check", CHECKS[self.kind], "--project", "canary", old=True)
        self.note("lifecycle", f"install {RELEASED}", self.psf("doctor", old=True, ok=False).returncode == 0)
        self.commit("template: old")
        old = self.tree()
        self.psf("install")
        self.note("lifecycle", "upgrade", self.psf("doctor", ok=False).returncode == 0)
        self.commit("template: new")
        new = self.tree()
        self.sh("git", "revert", "--no-edit", "HEAD")
        self.note("lifecycle", "roll back the upgrade",
                  self.tree() == old and self.psf("doctor", old=True, ok=False).returncode == 0)
        self.sh("git", "revert", "--no-edit", "HEAD")
        self.note("lifecycle", "upgrade again", self.tree() == new)
        self.psf("remove")
        verify = self.repo / ".claude/skills/verify-canary/SKILL.md"
        kept = verify.exists()
        shutil.rmtree(verify.parent, ignore_errors=True)       # only this: anything else left behind is a failure
        self.commit("template: removed")
        self.note("lifecycle", "remove leaves only the app and its own verify notes", kept and self.tree() == plain)
        self.sh("git", "reset", "-q", "--hard", "HEAD~1")
        self.psf("install")
        self.note("lifecycle", "install twice changes nothing", not self.sh("git", "status", "--porcelain").stdout)

    # --- the real work
    def work(self) -> None:
        self.base = self.head()
        self.sh("git", "switch", "-qc", "change")
        shutil.copytree(ROOT / "canaries" / self.kind / "change", self.repo, dirs_exist_ok=True)
        self.commit("feat(app): canary change")
        event = json.dumps({"tool_input": {"command": "gh pr create --fill"}, "cwd": str(self.repo)})
        self.note("work", "hook blocks an unready PR", self.gate("hook", stdin=event, ok=False).returncode == 2)
        start = time.monotonic()
        p = self.gate("run-check", ok=False)
        self.note("work", f"real project check: {CHECKS[self.kind]}", p.returncode == 0,
                  p.stdout + p.stderr if p.returncode else f"{time.monotonic() - start:.0f}s")
        runner = ["uv", "run", "-q", "--no-project", "--with", "playwright==1.58.0", "python"] \
            if self.kind in BROWSER else [sys.executable]
        start = time.monotonic()
        p = self.sh(*runner, str(ROOT / "canaries" / self.kind / "flow.py"), str(self.repo), str(self.evidence), ok=False)
        self.note("work", "real user flow", p.returncode == 0,
                  p.stdout + p.stderr if p.returncode else f"{time.monotonic() - start:.0f}s")
        surfaces = json.loads((self.repo / "scripts/pr-gate/config.json").read_text())["verify"]["surfaces"]
        who = ["--reviewer", "fresh", "--builder", "author", "--provider", "script", "--evidence", str(self.evidence)]
        self.gate("record", "verify", "--verdict", "PASS", "--flow", "canary flow", *who,
                  *[x for s in surfaces for x in ("--surface", s)])
        self.gate("record", "code-review", "--verdict", "PASS", "--important", "0", *who)
        self.note("work", "hook allows a ready PR", self.gate("hook", stdin=event, ok=False).returncode == 0)

        items = [x for i in ("new-user", "main-flows", "empty-states", "error-states") for x in ("--pass", f"{i}=ran it")]
        self.note("release", "not ready without a new-user pass", self.release("check", ok=False).returncode == 1)
        self.release("record", *who, *items, "--serious-bug", "loses data", ok=False)
        self.note("release", "not ready with a known serious bug", self.release("check", ok=False).returncode == 1)
        self.release("record", *who, *items, "--no-serious-bugs")
        p = self.release("check", ok=False)
        self.note("release", "ready when all is shown", p.returncode == 0, p.stdout if p.returncode else "")

    # --- structure
    def pr(self, **over) -> None:
        head = self.head()
        files = self.sh("git", "diff", "--name-only", "main", "HEAD").stdout.split()
        self.state.write_text(json.dumps({"title": "feat(app): canary change", "body": body(), "files": files, "base": self.base,
                                          "head": head, "comments": [], "statuses": [], **over}))

    def judged(self, name: str, want: str | None, receipts=None, **over) -> None:
        """`want` is None for a PR that must pass, else words that must be the only complaint."""
        state = json.loads(self.state.read_text())
        state.update({"title": "feat(app): canary change", "body": body(), "removed": [], **over})
        state["comments"] = receipts if receipts is not None else self.receipts
        self.state.write_text(json.dumps(state))
        p = self.gate("gate", "--pr", "7", "--repo", "o/r", "--status", ok=False)
        found = [line[4:] for line in p.stdout.splitlines() if line.startswith("  - ")]
        status = json.loads(self.state.read_text())["statuses"][-1][1]
        if want is None:
            ok = p.returncode == 0 and status == "state=success" and not found
        else:
            ok = p.returncode == 1 and status == "state=failure" and len(found) == 1 and want in found[0]
        self.note("valid" if want is None else "broken", name, ok, "" if ok else p.stdout + p.stderr)

    def structure(self) -> None:
        self.pr()
        self.gate("publish", "--pr", "7", "--repo", "o/r")
        self.receipts = json.loads(self.state.read_text())["comments"]
        recs = [json.loads(c["body"].split("```json\n")[1].split("\n```")[0]) for c in self.receipts]

        def change(kind, **over):
            out = []
            for i, r in enumerate(recs):
                r = {**r, **(over if r["kind"] == kind else {})}
                out.append({"id": i + 1, "user": {"login": "me"}, "body": f"<!-- pr-gate-receipt:v1 -->\n\n```json\n{json.dumps(r)}\n```\n"})
            return out

        def without(kind):
            return [c for c, r in zip(self.receipts, recs) if r["kind"] != kind]

        self.judged("complete full PR", None)
        for name in SECTIONS:
            if name != "Verification":           # its absence also removes the test evidence: two complaints
                self.judged(f"section missing: {name}", f"missing section `## {name}`", body=body(**{name: None}))
                self.judged(f"section empty: {name}", f"`## {name}` is empty", body=body(**{name: "TBD"}))
        self.judged("no test evidence", "Tests first", body=body(Verification="I ran it and it works."))
        self.judged("bad title", "title", title="Canary change")
        for kind, what in (("check", "no project check"), ("verify", "no user-flow proof"), ("code-review", "no independent review")):
            self.judged(what, f"{kind}: no receipt", receipts=without(kind))
            self.judged(f"stale commit: {kind}", f"{kind}: no receipt", receipts=change(kind, sha=self.base))
        self.judged("builder reviews own code", "also the builder", receipts=change("code-review", reviewer="author"))
        self.judged("builder verifies own work", "also the builder", receipts=change("verify", reviewer="Author "))
        self.judged("Important finding left", "Important", receipts=change("code-review", important=1))
        main = self.sh("git", "rev-parse", "main").stdout.strip()
        moved = self.sh("git", "commit-tree", "main^{tree}", "-p", "main", "-m", "another PR").stdout.strip()
        self.sh("git", "update-ref", "refs/heads/main", moved)
        self.judged("main moved on after the checks", "behind `main`")
        self.sh("git", "update-ref", "refs/heads/main", main)
        self.judged("failed project check", "FAIL", receipts=change("check", verdict="FAIL"))
        self.judged("failed user flow", "FAIL", receipts=change("verify", verdict="FAIL"))
        self.judged("different check was run", "project check is", receipts=change("check", commands=["true"]))
        self.judged("verified in production", "environment", receipts=change("verify", environment="production"))
        shots = next(r for r in recs if r["kind"] == "verify")["screenshots"]
        if shots:
            self.judged("no screenshots", "no screenshot", receipts=change("verify", screenshots=[]))
        surfaces = next(r for r in recs if r["kind"] == "verify")["surfaces"]
        self.judged("a surface was not checked", f"{surfaces[-1]} not covered", receipts=change("verify", surfaces=surfaces[:-1]))
        self.judged("tiny PR with logic", "touches logic", body="Size: tiny\n\n## What changed\nx y\n\n## Verification\nlooked",
                    files=[f for f in json.loads(self.state.read_text())["files"] if "est" not in f][:1])
        self.tiny()

    def tiny(self) -> None:
        self.sh("git", "switch", "-qc", "docs", "main")
        with (self.repo / "README.md").open("a") as f:
            f.write("\nMade for testing.\n")
        self.commit("docs: say what this is for")
        self.gate("run-check")
        self.gate("record", "code-review", "--verdict", "PASS", "--important", "0", "--reviewer", "fresh", "--builder",
                  "author", "--provider", "script", "--evidence", str(self.evidence))
        text = "Size: tiny\n\n## What changed\nOne line in the README.\n\n## Verification\nRead it."
        self.pr(title="docs: say what this is for", body=text)
        self.gate("publish", "--pr", "7", "--repo", "o/r")
        self.receipts = json.loads(self.state.read_text())["comments"]
        self.judged("complete tiny PR", None, title="docs: say what this is for", body=text)
        self.judged("tiny PR touches a protected path", "protected path", title="docs: x", body=text, files=["AGENTS.md"])


def prove(kind: str) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix=f"psf-{kind}-") as d:
        canary = Canary(kind, Path(d).resolve())
        device = None
        try:
            if kind == "ios-app":                       # its own simulator, so other work on this Mac cannot disturb it
                device = subprocess.run(["xcrun", "simctl", "create", "psf-canary", "iPhone 17"],
                                        capture_output=True, text=True, check=True).stdout.strip()
                canary.env["DEVICE"] = device
                # Booted once and kept up: a device that restarts between two test runs refuses the second ("Busy").
                subprocess.run(["xcrun", "simctl", "bootstatus", device, "-b"], capture_output=True, check=True)
            canary.lifecycle()
            canary.work()
            canary.structure()
        except Exception as e:  # noqa: BLE001 - one canary's crash is a failed row, not the end of the run
            canary.note("crash", type(e).__name__, False, str(e))
        finally:
            if device:
                subprocess.run(["xcrun", "simctl", "shutdown", device], capture_output=True)
                subprocess.run(["xcrun", "simctl", "delete", device], capture_output=True)
        return canary.rows


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--kind", action="append", choices=list(CHECKS))
    p.add_argument("--json", type=Path, help="also write every row here")
    args = p.parse_args()
    kinds = args.kind or list(CHECKS)
    with ThreadPoolExecutor(len(kinds)) as pool:
        rows = [row for result in pool.map(prove, kinds) for row in result]
    if args.json:
        args.json.write_text(json.dumps(rows, indent=1) + "\n")
    groups = ["lifecycle", "work", "release", "valid", "broken"]
    print(f"| kind | {' | '.join(groups)} |\n|---|{'---|' * len(groups)}")
    for kind in kinds:
        cells = []
        for group in groups:
            mine = [r["ok"] for r in rows if r["kind"] == kind and r["group"] == group]
            cells.append(f"{sum(mine)}/{len(mine)}")
        print(f"| {kind} | {' | '.join(cells)} |")
    failed = [r for r in rows if not r["ok"]]
    for r in failed:
        print(f"\nFAIL {r['kind']} / {r['group']} / {r['name']}\n{r['detail']}")
    print(f"\n{len(rows) - len(failed)}/{len(rows)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
