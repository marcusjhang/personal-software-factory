# The shared SDLC template (`psf template`)

One pull request structure and one set of checks, installed into any repo and kept in step by `psf`. It is separate from
the `factory/` pipeline and from `psf upgrade`; a repo can use either or both.

## Install

```bash
psf template init --kind python --check "pytest -q"   # new repo: writes sdlc.yml, installs
psf template install                                  # after editing sdlc.yml, or after upgrading psf
psf template install --dry-run                        # show the plan
psf template doctor [--json]                          # exit 1 when an installed file drifted
psf template remove [--dry-run]                       # take it out again; your own text stays
```

Commit everything it writes, including `sdlc.lock.json`.

## What it installs

| File | Owner | Your edits |
|---|---|---|
| `.claude/skills/ship-change/SKILL.md`: the way from a request to a ready PR | vendored | not allowed |
| `.claude/skills/verify-<project>/SKILL.md`: how to use this product as its user does | seeded | yours from the start |
| `scripts/pr-gate/pr_gate.py`, `release.py`, `config.json` | vendored | not allowed; `doctor` fails |
| `.github/workflows/pr-gate.yml` (only with `runner: actions`) | vendored | not allowed |
| `.github/PULL_REQUEST_TEMPLATE.md`, `PULL_REQUEST_TEMPLATE/tiny.md` | managed | kept; upgrades merge three ways |
| a marked part of `AGENTS.md`, `REVIEW.md`, `docs/SDLC.md` | block | free outside the markers |
| one hook in `.claude/settings.json` | block | everything else in the file is yours |

If the repo has a `CLAUDE.md`, it must contain the line `@AGENTS.md` (`@../AGENTS.md` in `.claude/CLAUDE.md`); without it Claude Code never reads the rules, and
`doctor` fails. After changing the surfaces in `sdlc.yml`, update your verify skill by hand: it is yours.

If an install would lose local work, it writes nothing and names the file. `--keep-mine` keeps your PR template;
`--force` takes the template's version.

## What the gate requires

| | Full PR | Tiny PR (copy, styling, docs) |
|---|---|---|
| Title | `type(scope): subject` | same |
| Sections, in order, not empty | Why, What changed, Scope, Tradeoffs, Blast Radius, Verification | What changed, Verification |
| Test first | a changed test and a `Tests first:` line, or `none, <reason>` | no |
| Project check | yes | yes |
| Real user flows with evidence | yes | yes, unless only docs changed |
| Independent review, 0 Important | yes | yes |
| Paths | any | no logic, no protected path |

The installed `docs/SDLC.md` has the commands. `sdlc.yml` decides the surfaces: `web` needs phone and desktop
screenshots, `mac-app` the app, `ios-app` an iPhone, `newsletter` the email. `python` and `library` need command output.

## Upgrade, roll back, remove

- Upgrade: update psf, run `psf template install`, commit. That commit holds the whole upgrade.
- Roll back: `git revert` that commit. The repo is then exactly as it was, lock included.
- Remove: `psf template remove`. It deletes what the template owns and its marked blocks. Files you edited and the verify
  skill stay.

## Before a release

A set of merged PRs is not a finished product. `scripts/pr-gate/release.py check` says `ready` for a commit only when:
- no shipped file has placeholder text, unfinished code, a control that does nothing or a sample address
  (`release-ok: <reason>` on the line, or a line in `release-ok.txt`, allows one);
- the project check passed on that commit (read from GitHub when it runs in CI);
- someone who did not build it used the product as a new user and recorded: first setup, main flows, empty states, error
  states, and that no serious bug is known.

The scan matches known patterns only. The new-user pass is what finds the rest.

## How this is proven

`uv run python scripts/prove_factory.py` runs everything above on five real example repos in `canaries/`: a web app, a
Python command, a newsletter, a Mac app and an iOS app. For each it installs the last release, upgrades, rolls back and
removes; runs the real project check and drives the product (browser, simulator, app window or command); then checks that
complete PRs pass and that PRs with one rule broken are blocked for that reason only. It needs a Mac with Xcode, XcodeGen,
Node and uv, and permission for the terminal to control and record the screen. It posts nothing.

## Local first, Actions optional

Results are recorded per commit on your machine, posted to the PR as receipts, and judged by the same script, which sets
the `pr-gate` commit status. No CI minutes are needed. `runner: actions` also judges on every push and edit, so an
unfinished PR shows a red status by itself; on private repos that costs about one Actions minute each time.

A receipt posted later does not start the workflow. `publish` and `gate --status` update the status instead.

If the pull requests go to a remote that is not called `origin`, set `remote: <name>`. The steps in `docs/SDLC.md` then use it and
tell you to pass `--repo <owner/name>`, and the hook compares a docs change with that remote's default branch.

To require a CI check instead of a local check result, set `ci_checks: [<check name>]`.

## What it does and does not prove

- Receipts bind a verdict to one PR and one commit, fail closed, and stay in the PR as a record.
- The Actions workflow, and the last step in `docs/SDLC.md`, run the gate from the tip of the default branch, so a PR
  cannot change what judges it. A gate started from the PR's own checkout hands over to that copy too, but an edited
  copy could skip the handover: treat its result as a preview. The first PR that installs the gate is judged by its own copy.
- The one exception is the project check itself (`check`, `ci_checks`). A PR that changes it is judged with the new check,
  must say so with `Check changed: <old, new and why>`, cannot be tiny, and relies on the independent review.
- Only a PR into the default branch sets `pr-gate`. A PR into another branch sets `pr-gate/<branch>`, so it cannot turn
  a commit green for the default branch.
- Reviewer and builder names are stated by whoever posts the receipt. If all your agents share one GitHub account, the
  gate cannot tell them apart. Whoever merges must read the evidence.
- The `pr-gate` status blocks a merge only if branch protection requires it. Without branch protection, do
  the last step in `docs/SDLC.md` before every merge.
