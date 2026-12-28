# How changes get made

<!-- psf:begin sdlc -->
## How a change gets merged

| Size | What it is | Needs before a merge |
|---|---|---|
| Tiny | copy, styling or docs; no logic, no protected path | tiny template, project check, code review, and a look at the changed screen (not for docs only) |
| Normal | everything else | full template, tests first, project check, real user flows, code review |

This is a `python` project.
- **Project check:** `uv run -q --extra dev --with pytest-xdist pytest -q -n 6`, then `uv run -q psf eval`
- **Real user flows** cover: run. Keep the commands and their output as evidence.
- There is no preview environment. Run the app locally (or in CI) and check it there.

### Steps
1. Branch from the default branch, freshly fetched from `origin`. Write the failing test, then the change.
2. Commit, then run the project check on that commit:
   `python3 scripts/pr-gate/pr_gate.py run-check`
3. Run the changed flows as a user would and keep the evidence in a folder outside the repo:
   `python3 scripts/pr-gate/pr_gate.py record verify --verdict PASS --reviewer <who checked> --builder <who built> --provider <model> --surface run --flow "<what you did>" --evidence <folder>`
4. Get an independent review against `REVIEW.md`. Fix every Important finding:
   `python3 scripts/pr-gate/pr_gate.py record code-review --verdict PASS --important 0 --reviewer <who reviewed> --builder <who built> --provider <model> --evidence <review file>`
5. Open the PR (`gh pr create`) with `.github/PULL_REQUEST_TEMPLATE.md`, or with `.github/PULL_REQUEST_TEMPLATE/tiny.md` and the label
   `size:tiny`. Under Verification, `Tests first:` names the test that failed before the change. A Claude Code hook blocks `gh pr create` until steps 2 to 4 pass on HEAD.
6. `python3 scripts/pr-gate/pr_gate.py publish --pr <n>` posts the results as receipts and sets the `pr-gate` status.
7. Whoever merges judges the PR one last time with the default branch's copy of the gate, because the copy in the PR's
   checkout could have been edited. Merge only on success (use your default branch's name for `main`):
   `git fetch -q origin main && git show origin/main:scripts/pr-gate/pr_gate.py > /tmp/pr_gate.py && python3 -I /tmp/pr_gate.py gate --pr <n> --status`
   A PR that is behind its base branch fails here even if it was green before, because the two together were never checked (a PR that
   changes only docs, and no protected path, may be behind). So merge one PR at a time. For the next one: `git fetch origin`, merge `origin/<base>`
   (your local copy of the base is still old), redo steps 2 to 4 on the new commit, push, then steps 6 and 7. The PR stays open.

### When you cannot start agents
Steps 3 and 4 (and the check before a release) need someone who did not build the change. If this project may not start agents, or no review tool is set
up, ask whoever runs the project for an agent from outside it. Do not check your own work, and do not open the PR yet.
1. Hand over: the repo, the base and the exact head commit, the request word for word, the two prompts in step 4 of
   `.claude/skills/ship-change/SKILL.md`, and the project's limits (which models, no production, no real data).
2. The helper works in its own worktree at that commit and changes nothing. It returns, for each of the two checks: the
   verdict, the flows that were run, the findings, the count of Important ones, who checked with which model, and a folder
   or file with the evidence.
3. The builder reads the evidence, judges the findings and records both results in its own worktree with the commands in
   steps 3 and 4. A fix is a new commit, so it goes back to the helper.

### Receipts
A receipt is a PR comment that names one PR, one head commit, the verdict and a hash of the evidence. The newest
receipt for the head decides, so a later FAIL cancels an earlier PASS. A new commit needs new receipts. Only people
with write access count, and the reviewer must differ from the builder. The gate and its rules come from the
default branch, so in step 7 a PR cannot change what judges it. The one exception is the project check: a PR that changes it says
so with a `Check changed:` line under Verification, and the reviewer judges that change. Receipts prove which commit was judged. They do not prove who the
reviewer was, so whoever merges reads the evidence.

### Before a release
Merged PRs do not make a finished product. On the commit you want to release:
1. `python3 scripts/pr-gate/release.py scan` lists placeholders, unfinished code and controls that do nothing. Fix them.
   A line that is meant to be there ends with `release-ok: <reason>`, or is listed in `release-ok.txt` as
   `<path> | <the exact text> | <reason>`.
2. `python3 scripts/pr-gate/pr_gate.py run-check`
3. A fresh agent who did not build it uses the product as a new user, from an empty start, following
   `.claude/skills/verify-psf/SKILL.md`: set up, every main flow, empty screens, errors. Record what it found:
   `python3 scripts/pr-gate/release.py record --reviewer <who> --builder <who built> --provider <model> --evidence <folder> --pass new-user="<what was done>" --pass main-flows="..." --pass empty-states="..." --pass error-states="..." --no-serious-bugs`
4. `python3 scripts/pr-gate/release.py check` must say `ready`.
<!-- psf:end sdlc -->
