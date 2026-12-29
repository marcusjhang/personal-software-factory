# Changelog

What changed in psf and why. Newest first. Consumer projects get template changes with `psf upgrade`.

## 0.4.19 — 2026-12-29

### Added
- `psf stop <id>` ends the run of an item from another terminal, with its agent, and says how to go on.

### Fixed
- An agent no longer works on after its psf stopped waiting for it. Before, a build that ran into the timeout, or whose psf was killed, went on in the worktree, and the
  next attempt or `psf resume` started a second agent next to it. Now an agent that is stopped or fails ends with all that it started, also after `kill -9` of psf or when only the adapter or the harness dies,
  and `resume` waits for that. The same holds for the commands in `verify_command`. Limit: a
  background job (`cmd &`) is missed, as before, when the shell that started it ends within about a quarter of a second. It then works on, also next to a new agent.
- A stop while git works in the worktree lets git and its hooks end properly, so no `index.lock` is left behind.
- When git fails in the check for secrets, psf does not commit. Before, that counted as no secrets.
- `kill` of psf and closing its terminal end a run like Ctrl-C: the agent stops, the item is free at once, and psf says how to go on. The exit code is 143 or 129.
  `nohup psf run` still goes on.
- A killed psf that its parent has not noticed yet no longer blocks `psf resume`.

### Changed
- A server or other job that a failed agent or a failed `verify_command` leaves running ends with it. After a success it stays, as before, and so does every app that an agent opened with
  `open`.
- Ctrl-Z suspends psf and no longer its agent, which works on. `psf stop` ends both.
- Agents and check commands get no terminal: one that asks a question there gets no answer instead of waiting for it.

## 0.4.18 — 2026-12-29

### Fixed
- `psf run --commit`, `--github` and `psf handoff` never commit or push on another branch than the one of the item. An agent that switched the branch in its worktree, or let
  its `.git` name your checkout or another worktree, could make psf commit the work on your own branch, and `--github` push it. Now the item is BLOCKED, or
  there is no draft PR, with what to look at and how to go on. When a hook of the repo switches the branch during the commit, psf says where the commit is.
- `--github` pushes to the branch of the item also with `push.default=upstream`. Before, git could push the work to `main` on the remote.
- An agent that deletes its whole worktree gets its item BLOCKED with that reason, not a traceback.
- The way to go on after Ctrl-C names `--factory` and `--ledger` when the run had them.
- `psf feedback opt-out` repairs a factory file with `feedback: off`.
- `psf cancel` of an item in HANDOFF says that `psf handoff` finishes it.

## 0.4.17 — 2026-12-29

### Fixed
- Ctrl-C in `psf run` and `psf resume` ends with how to go on and exit code 130, not in a traceback.
- Ctrl-C while git makes the branch of an item no longer leaves git's lock on that branch, which stopped every resume. A long message of git keeps its start and its end.
- A stopped clean-up leaves no half worktree also when a hook made read-only folders in it.
- When the post-checkout hook of the repo fails, psf says so, and that a resume goes on without running it again.
- An agent that deletes the `.git` of its worktree in a `--git` run gets its item BLOCKED with the way to save the work. Before, the run ended DONE and showed your
  own unfinished changes as its diff. The same holds when it replaces `.git` with a repo of its own; before, `--commit` then committed to that repo.
- `psf feedback opt-in` and `opt-out` in a subfolder change the factory file of the repo.
- `psf feedback`, `mode` and `harness` say what is wrong with a factory file that is YAML of another shape, such as `feedback:` with a list. An empty `feedback:`
  or `runnerOptions:` is filled in.
- `feedback:` or `runnerOptions:` that is not a mapping, such as `feedback: off`, is an error in every command that reads the factory file. Before, `feedback: off` counted as
  the default, `hint`.
- `psf cancel` of a BLOCKED item says to run `psf unblock` first, or `psf handoff` when its work is approved and only has to be saved.

## 0.4.16 — 2026-12-29

### Changed
- `gates` and `limits` in `factory/factory.yml` refuse a key that psf does not know, and name the nearest one. Before, `verify_commands` instead of
  `verify_command` was ignored, so the check never ran. Until such a key is corrected, `psf run`, `resume` and every other command that needs the file stop,
  `psf audit` fails and names it, and `psf upgrade` rolls back.
- `psf feedback` stops when the factory file is broken. Before, it went on as if feedback was allowed, also when the file held an opt-out.
  In a subfolder of a repo the factory file of the repo counts, so its opt-out holds there too.

### Added
- `psf resume --no-supervise` goes on without the supervisor that the run or the factory file uses.

### Fixed
- `psf run --git` or `--commit` where git cannot read a commit says so, in git's words, before any agent runs. Before, it showed a traceback after the spec.
  When git refuses the worktree later or takes too long, the message has the reason and the command to go on, and no half checkout stays behind.
- psf never goes on, commits or pushes in a worktree folder that has no `.git` of its own, as a killed git can leave one. git there would work on your own checkout.
  It also refuses a worktree that git has not finished making, says how to go on in both cases, and leaves the item as it is.
  A clean-up that is stopped too, by a second Ctrl-C, leaves no half worktree that a resume would use, and `resume` clears what is left of it.
- `psf run`, `resume` and `handoff` ignore `GIT_DIR` and the like, which git sets for a hook and for an alias in a linked worktree. Before, `--commit` then
  committed the work to your own branch.
- `psf resume` keeps `--git` and `--commit` of the run, whatever step it stopped at, for a run started with psf 0.4.13 or later. Before, a run that stopped before its worktree existed could go on
  without one, and its work was lost.
- `psf run --github` says why there is no draft PR when the push or `gh` fails, and where the work is. When `gh` gives no answer it says that the PR may
  exist. The exit code still tells how the run itself ended.
- A review of more than 20,000 characters without a clear decision is BLOCKED with that limit in the reason.
- `--command`, `--model` and `cancel --reason` with bytes that are not text no longer end in an encoding error, and a factory file that is missing or not YAML
  no longer in a traceback.

## 0.4.15 — 2026-12-29

### Fixed
- Long review notes no longer push the test failure out of what the next build is told. Each finding keeps its share of the room, and a mark shows how much
  was cut. When there are too many findings, the failures stay and a last line says how many were left out. A long spec is marked where it is cut too.
- Text that is not valid UTF-8 no longer stops a run: half a character in an answer or a goal, bytes in the output of a check or a git hook, or a changed file
  in another encoding. The ledger and the output show a replacement sign. A terminal that cannot show a character gets a `?`.
- Of two `psf resume` for the same item, the later one no longer builds it again when the first has just finished it.
- `psf resume` keeps the supervisor: a run started with `--supervise` or `--classifier` goes on with them. Before, only the one in `factory/factory.yml` was used.
- A run that is out of time after a review shows what the review asked for.
- A review that quotes a "revise" with escaped quotes before it approves gives no clear decision, as one with plain quotes already did.

## 0.4.14 — 2026-12-29

### Fixed
- With `remote` in `sdlc.yml`, `psf run --github` pushes the branch and opens the draft PR there. Before, it always used `origin`, which may be another project.
  When the remote is missing or its URL does not show an owner and a name, nothing is pushed and the finished work stays in its worktree.
- With that setting, `pr_gate.py publish` and `gate` without `--repo` use the repo of that remote (template 0.2.8). Before, they could judge the PR with the
  same number in the other project and set its status. When they cannot tell the repo, they stop and ask for `--repo`. A branch that still has the older
  template needs `--repo`, as the steps in `docs/SDLC.md` say.
- The hook that blocks an early `gh pr create` also reads quotes and backslashes inside the words, such as `g"h"`, and `$(which gh)`.
- The public `pr-gate` status also leaves out local paths written as `error:/…`, `C:/…`, `file:///…` or `/.folder/…`.

## 0.4.13 — 2026-12-28

### Fixed
- A triage agent that crashes ends the run BLOCKED with the reason. Before, the run ended REJECTED without one, and could not go on.
- A run that stopped at triage or at the spec can go on: `psf unblock`, then `psf resume`. That resume keeps the `--mode`, `--git`, `--commit` and `--no-approve` of the run.
  Before, `psf resume` refused it. `psf audit` also lists a run that was killed there. A run that an older psf stopped there must be started again.
- A goal that triage rejects shows what the triage agent said.
- `limits.max_minutes` is also checked between failed verifications, before the next build. Before, it was only checked at the start and after a review.
- In the reason of a BLOCKED item, the build crash that ended the run comes before older crashes; a finding that starts with "supervisor:" is shown; a check that
  fails without output shows its exit code; the cause of a refused handoff commit comes before the path of the worktree.

## 0.4.12 — 2026-12-28

### Added
- `remote` in `sdlc.yml` (template 0.2.7), for a repo whose pull requests go to a git remote that is not called `origin`. The steps in `docs/SDLC.md` use
  it and say to pass `--repo`, and the hook compares a docs change with it. Without the setting nothing changes.

### Fixed
- `publish` no longer leaves an old green `pr-gate` status when it cannot read or post the results: the status becomes `error`. Run from a checkout
  that is not at the PR's head, it leaves the status alone.
- A PR that changes only docs no longer stops with an error when its base branch moves while it is judged.
- The hook also stops `"gh" pr create`, with quotes around `gh`.
- The steps for a PR that is behind say to merge `origin/<base>`. After a fetch your local copy of the base is still old.

## 0.4.11 — 2026-12-28

### Fixed
- The PR gate fails a PR that is behind its base branch (template 0.2.6). Before, a PR that was green stayed green after another PR was merged, and the
  two together could break the default branch although nothing conflicted. Merge the base into the branch and redo the checks; a PR that changes only docs, and no
  protected path, may be behind.
  The `pr-gate` status on GitHub does not change by itself when the base moves: the last judgement before the merge (`docs/SDLC.md`, step 7) finds it.
  The PR that upgrades to this template is still judged by the gate on your default branch, so by the old rule.

## 0.4.10 — 2026-12-28

### Fixed
- A run that ends BLOCKED always says why. Before, it gave no reason when the verification failed and no attempts were left, when the time limit was
  reached, or when the supervisor stopped it.
- `psf status` shows the reason below a BLOCKED item: one short line in the list, all of it with `psf status <id>`, and `blocked_reason` with `--json`.
- A crash comes before older findings, and a stop by the supervisor names what went wrong too. The time limit says where to raise it.
- Control characters in that reason are not sent to your terminal, and its later lines are indented.

## 0.4.9 — 2026-12-28

### Fixed
- When a review sends the work back, the agent that builds again gets the reviewer's notes, first in its feedback. Before, it was told nothing and could
  only guess. The notes also reach it after a failed build and after `psf resume`.
- The built-in agents get up to 8,000 characters of feedback, not 1,500, so a long review is not cut early.
- A run that stops because a review asks for changes and no attempts are left now says so and shows the notes. Before, it ended BLOCKED without a reason.
- 0.4.8, corrected: for a review by your own `--command`, the 20,000-character limit does not apply, and psf shows the decision and your `summary`.

## 0.4.8 — 2026-12-28

### Fixed
- A review that does not end with a decision is no longer an approval: the run ends BLOCKED and shows the end of the answer. After `psf unblock`,
  `psf resume` asks for the review again. Before, "this is wrong, do not merge" in plain words was recorded as an approval.
- The decision is the JSON object at the end of the answer, on one line or many. Before, a `revise` over several lines counted as an approval. An
  approval after another `"decision"` is unclear, because it may be an example of the answer after a fix. psf does not read the prose: an answer that
  objects in words but ends with an approval is still an approval.
- A review by your own `--command`: `approve`, `approved`, `accept` and `accepted` approve; `revise`, `reject`, `rejected`, `request changes`,
  `changes requested` and `block` ask for changes, which sends the work back only with `blocking: true` and notes, as before; any other decision, or
  none, ends BLOCKED. `approved`, `accept` and `accepted` now mean exactly `approve`, so `blocking: true` beside them no longer sends the work back.
- A decision object over 20,000 characters is not read: the run ends BLOCKED.

## 0.4.7 — 2026-12-28

### Fixed
- `psf resume` goes on with the agent of the run. Before, it forgot `--harness` and used the factory default. When that was the built-in mock, which
  approves whatever it is given, a change could end DONE without a real build check or review.
- It keeps the model and permissions of the run, also when they came from `PSF_MODEL` and `PSF_PERMISSIONS`. Changing the harness keeps the permissions.
  A run that had no model takes `PSF_MODEL` if it is set when you resume.
- If psf cannot tell the agent (a run from before this version, or one with your own `--command` that the factory file does not have), it asks for it.
  Of your own command the ledger keeps only a digest.

### Added
- `psf resume --harness claude|opencode|codex [--model M] [--permissions P]` goes on with another agent. The output names the agent and its permissions.
  With `--harness`, permissions that psf does not know are `workspace` unless you give `--permissions`, whatever the factory file or `PSF_PERMISSIONS` says.
  Two agents at once (`--harness` with `--command`, for example) are refused.

## 0.4.6 — 2026-12-28

### Fixed
- An agent that ends without an error but says nothing has failed its step: the run ends BLOCKED with the reason (at triage: REJECTED, without one). Before,
  a silent agent counted as a finished build or an approving review, and the run could end DONE. How an answer with text in it is read has not changed.

### Added
- `docs/SDLC.md` says what a project does when it cannot start agents for the review and the user check (template 0.2.5).

## 0.4.5 — 2026-12-28

Fixes found by repos that adopted the SDLC template (template 0.2.4). Evidence is in the PR.

### Fixed
- In a repo with a folder such as `Scripts/`, git on a Mac recorded the gate as `Scripts/pr-gate`, where the gate cannot find it. `psf template install`
  now gives the one command that records the right path, and `psf template doctor` reports it until that is done.
- The PR hook also stops `gh pr create` when a `\` line break falls inside a word.
- `run-check` gives the check no input, so a check that asks for some no longer waits forever.
- `run-check` says that the output of a process the check left running is closed, and what to do about it.

### Changed
- `mac-app`: tests beside the code (`*.test.*`, `*.spec.*`, `__tests__/`) count as tests, and CSS counts as styling, for apps with a web part.
- Review rules: a new or changed permission needs a test for who may and for who may not; an edit to a migration that already ran blocks the merge.
- Whoever verifies a change uses the account with the fewest rights that can do the flow.

## 0.4.4 — 2026-12-28

The project check no longer hangs on a process it left running (template 0.2.3). Evidence is in the PR.

### Fixed
- `pr_gate.py run-check` waited until every process that held the check's output was gone. A check that left a server or helper running
  never returned and recorded no result. Now it stops reading when the command ends, says that something is still running, and records the result.
- Correction to 0.4.3: a crashed triage agent ends REJECTED, but psf does not print its reason yet.

## 0.4.3 — 2026-12-28

A crashed agent no longer counts as finished work. The SDLC template is unchanged. Evidence is in the PR.

### Fixed
- `psf run` ended DONE with exit 0 when the spec, implement or review agent crashed or answered `ok: false`. Now a failed build is a failed
  attempt: it is not verified, and the next attempt gets the reason. A failed spec or review ends BLOCKED.
- `psf resume` builds again after a failed build; it no longer verifies the half-finished files. Without retries left it stays BLOCKED.
- An agent answer that is JSON but not an object is a failure, not a traceback.
- `psf audit` no longer reports an unblocked item as an illegal transition.
- A failed verifier fails the check also when its output says `passed: true`.
- `psf run` and `psf resume` print which agent failed and why. After a failed review, `psf unblock` and `psf resume` continue with the same build
  when the run used `--git`.

## 0.4.2 — 2026-12-28

One gap in the PR hook closed (template 0.2.2). Evidence is in the PR.

### Fixed
- The PR hook also stops `gh -Rowner/repo pr create`, `gh pr -R owner/repo create`, a repo in quotes such as `"$OWNER"/repo`, and a command split over lines with `\`.

## 0.4.1 — 2026-12-28

Small fixes found while the factory was tested (template 0.2.1). Evidence is in the PR.

### Fixed
- `psf template doctor` works from a folder inside the repo.
- `psf template init` accepts project names that look like other YAML values, such as `123` or `yes`.
- `doctor` follows `CLAUDE.md` imports through other files, up to Claude Code's four hops.
- Installing and removing the hook keeps the indent and final line break of `.claude/settings.json`.
- `run-check` no longer leaves Python cache folders that make the commit look changed.
- The release check finds a visible TODO, TBD or FIXME in HTML pages.
- A result is refused while files are marked `assume-unchanged` or `skip-worktree`, which hides changes from git. A sparse
  checkout is refused for the same reason: its result would not describe the whole commit.
- The PR hook says what to do when `cd "$VAR"` hides which folder is meant, and no longer judges the wrong folder after
  `cd $(...)` or after a `cd` on its own line.

## 0.4.0 — 2026-12-27

Second part of the shared SDLC template (template 0.2.0). Evidence is in the PR.

### Added
- **`ship-change` skill**: one short process from a request to a ready PR, for any agent. It maps what a change touches and
  the unspoken cases before building, then runs a fresh reviewer and a fresh verifier side by side.
- **`verify-<project>` skill**: how to use this product as its user does, started per repo type and then owned by the repo.
- **`scripts/pr-gate/release.py`**: a release check for placeholders, unfinished code, dead controls, new-user setup, empty
  and error states, and known serious bugs.
- **`psf template remove`**.
- `psf template doctor` fails when a `CLAUDE.md` hides `AGENTS.md`, and so the rules, from Claude Code.
- **`scripts/prove_factory.py`** and `canaries/`: installs, upgrades, rolls back, removes and uses the template on five real
  repos, and breaks 28 or 29 PR rules one at a time on each.

### Changed
- `REVIEW.md` tells the reviewer how to look for a bug, and counts a missed part of the request as Important.

## 0.3.0 — 2026-12-27

Verified and merged by sidework.software-builder. First part of the shared SDLC template (T1 and the PR gate). Evidence is
in the PR.

### Added
- **`psf template init | install | doctor`**: one PR structure and one set of checks for every repo. `sdlc.yml` describes
  the repo (web, mac-app, ios-app, python, newsletter, library) and `sdlc.lock.json` records who owns each installed file
  (vendored, managed, block). An install changes everything or nothing, and never overwrites local work without a flag.
- **`scripts/pr-gate/pr_gate.py`**, installed by the template: fails a PR with a missing or empty section, no test-first
  line, or no passing check, user-flow and independent review result for the exact head commit. The rules come from the
  base branch. It runs locally and sets a `pr-gate` commit status; an Actions workflow is optional.
- psf uses the template itself.

### Fixed
- `psf init` adds `.psf/` to `.gitignore`. Why: consumer feedback (ops home app).
- `psf run --help` explains `PSF_TIMEOUT`. Why: consumer feedback (ops home app).

## 0.2.4 — 2026-12-05

Verified and merged by sidework.software-builder (autonomy v2). Milestone M1b of the psf improvement plan. Evidence is
in the PR.

### Added
- **`psf resume <id>`** continues an item whose run died in READY, BUILD, VERIFY or REVIEW. The approved spec is kept
  (no new spec, no new approval). A kept worktree is reused, so an interrupted verify or review does not rebuild; when
  the workspace is gone it rebuilds. Why: consumer feedback (items stuck in BUILD/VERIFY after a session ended, 3 reports).
- **`psf audit` → `state.orphaned`** warns about mid-delivery items with no live lease, and names the resume command.

### Fixed
- **A stale worker can no longer write.** The foreman renews its lease before every ledger write. A worker whose lease
  was taken over stops without writing, and a step that outlives the lease no longer fences a live worker. Resume takes a lease over only from an owner process that is no longer running (owner ids carry the process start time, so a reused pid is not mistaken for the owner). A resumed item keeps its retry and time budgets.
- **The review step now gets the worktree** like implement and verify, so harness adapters no longer review the
  caller's cwd. Found as a stuck item in psf's own ledger by the new orphan check.

## 0.2.3 — 2026-12-01

Verified and merged by sidework.software-builder (autonomy v2, 1 Dec). First milestone (M1a) of the psf improvement
plan. Evidence is in the PR.

### Added
- **`psf run --commit`** (implies `--git`): psf commits the handoff on `psf/<id>`, running your hooks, and logs
  `HandoffCommitted{sha}`. Why: consumer feedback (ops home app); every project was writing its own commit script.
- **`psf handoff <id>`** retries the commit of an item left in HANDOFF or blocked by a failed commit, then finishes it.

### Fixed
- **A failed handoff commit can no longer lose work.** It moves the item to BLOCKED (`handoff:commit_failed`, with the
  hook's message), undoes staging and keeps the worktree. A hung hook times out into the same state. Why: consumer
  feedback (asian-bounty, high severity: a failed pre-commit was logged as "nothing to commit" and the worktree deleted).
- **Likely secrets are never committed** (`.env`, `.env.*` except examples, `credentials.json`, `*.pem`, `*.key`, …).
- **A stale `psf/<id>` branch is re-attached, never deleted**, and `Workspace.cleanup` keeps dirty worktrees and
  unmerged branches unless forced.
- README: working install commands (psf is not on PyPI), current test count, the lock is `psf.lock.json`.

## 0.2.2 — 2026-11-21

Verified and merged by sidework.productivity under Marcus's standing permission. Evidence is in the PR.

### Fixed
- **`psf upgrade` silently skipped new template files and lines in repos created before the lock existed.** Bootstrap
  pinned the *current* template as the merge base, so everything added since 0.1.0 (`agents/code-review.md`,
  `gates.code_review`) looked like a local deletion and never arrived, while `psf validate` still passed. Bootstrap
  now pins a frozen copy of the 0.1.0 template (`src/psf/template_history.py`). A one-time migration
  (`2026-11-rebase-bootstrap-base`) repairs every lock the old bootstrap wrote (also where owners restored the files by
  hand, since the lines were still missing; review R-f6501094 F2), so the next `psf upgrade` adds what was skipped. If the repo also changed `factory.yml`, that surfaces as a conflict to
  resolve by hand (see docs/UPGRADE.md). Why: consumer feedback (experiments). It was confirmed in 5 repos.
- **A conflicted upgrade no longer crashes.** The post-merge check now catches unresolved markers and a factory that no
  longer parses, then rolls back instead of throwing a YAML traceback. Why: consumer feedback (asian-bounty).
- **A rolled-back upgrade restores the lock.** The bootstrap and the old-lock repair write `psf.lock.json` before the merge; a
  rollback now puts it back exactly, so a failed upgrade can't leave a repo stuck in a permanent conflict. Why: independent
  review R-378237e8 (F2).
- **A conflict never writes markers without `--force`**, even with `--no-verify` (review R-f6501094 F3). After a forced
  conflicted upgrade, the base moves to the target for every file that merged cleanly, so files it added stay deletable
  (F1).
- **Every migration id is recorded.** After a bootstrap, the lock listed only the bootstrap id, so deleting a template file
  added since 0.1.0 later re-triggered the repair and brought the file back. Why: independent review R-378237e8 (F1).
### Added
- `psf upgrade --resolved`: after `psf upgrade --force` and a hand resolution, it advances the base of the files the
  forced merge left in conflict (recorded in the lock as `conflicts`), so `--check` stops reporting the same conflict
  forever, while other pending upstream changes still arrive and deliberately deleted files stay deleted. It refuses
  (exit 1) with no forced conflict pending, a different target, remaining markers, or a factory that doesn't verify, and
  writes nothing under `--check`/`--pretend`. Why: consumer feedback (asian-bounty); reviews R-378237e8 (F3–F5),
  R-aaf05b23 (F1–F3).
### Docs
- `docs/research/ARCHDEV-FACTORY.md`: full reference for Calvin Grunewald's *A Look Inside the Factory* (archdev,
  19 Nov 2026), with Top's comparison against psf 0.2.1. Why: the post-finals psf improvement plan works from the whole
  article. Docs only.

## 0.2.1 — 2026-11-16

Verified and merged by sidework.productivity under Marcus's standing permission. Evidence is in the PR.

### Added
- `psf feedback export --local`: always writes a local file and never publishes, even when `feedback.mode` is `auto`
  or `off`. Why: consumers export weekly as a local file only. `auto` mode silently filed a GitHub issue, and `off`
  mode silently wrote nothing (consumer feedback).
- `psf feedback export --if-changed`: skips when there is no new work since the newest local export, and skips an
  empty first export. Why: export only in weeks that had work, with no empty exports.
- Envelopes carry `source`, a random per-repo id kept in `.psf/source-id`. It is stable from any folder and is not derived from the path. Why: dedupe.
- `--if-changed` requires `--local` and the default output, so an unpublished or custom-named export can't hide new work.

### Fixed
- `psf feedback report` double-counted, because exports are cumulative and report summed every envelope from the
  same repo. It now keeps the newest envelope per `source` and reports `superseded`. A malformed `source` from an issue no longer crashes `report`.

### Changed
- The template AGENTS feedback step is now `psf feedback export --local --if-changed`; `--github` is used only when the
  maintainer asks.

## 0.2.0 — 2026-11-16

Verified and merged by sidework.productivity under Marcus's standing permission (16 Nov 2026). Evidence is in the PR.
Upgrade: reinstall psf (`install.sh`, or `uv tool install --force git+https://github.com/marcusjhang/personal-software-factory@v0.2.0`), then run `psf upgrade` in your repo.

### Added
- **`psf review`: the OCR delegate code-review loop.** Why: psf gated on correctness only; nothing caught
  duplication, dead code, weak error handling or complexity. `psf review start [--base REF | --full]` selects files
  (the diff through `ocr delegate preview`, or every tracked code file) and resolves rules (`ocr delegate rule`).
  `psf review record` scores a round and returns DONE, CONTINUE or STOP: stop at ≤2 verified high/critical findings,
  with a cap of 5 rounds. Without `ocr` it fails closed.
- **Template:** `gates.code_review` (stop rule), `agents/code-review.md` (reviewer procedure), and a
  "Code review loop" step in `AGENTS.md`. Existing projects get them with `psf upgrade`.
- **Skill `code-review-loop`.** The feedback-ingestion skill reuses it, so there is one loop and no copied steps.
