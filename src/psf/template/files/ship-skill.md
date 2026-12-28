---
name: ship-change
description: Take any change in this repo (feature, bug fix, refactor, copy) from request to a PR that is ready to merge. Use for every change here, before editing code.
---

# Ship a change

Ends in one of two ways: a PR whose `pr-gate` status is green on its head commit, or a plain note saying where it
stopped and why. Rules and commands: `docs/SDLC.md`. Never merge it yourself unless the owner told you to.

## 1. Understand
- Restate the goal in one sentence. Read `AGENTS.md`, then the code on the path the user takes.
- For a bug, reproduce it first and find the first place that goes wrong. Fix that, not the symptom.
- Ask only product questions, in plain words, with your recommendation first. If nobody can answer now, take the
  safest reading and write it under Tradeoffs. Decide engineering questions yourself.
- Tiny (copy, styling, docs; no logic): skip steps 2 and 3. Edit, commit, then do step 4. Docs only needs no Verify agent.

## 2. Map what the change touches
Before editing, list every place that reads or writes the data or behaviour you will change: other screens, commands and
jobs, stored data, exports, tests. For each, say what must stay true. Then list the cases the request implies but may not
say: data that already exists, nothing there yet, bad input, doing it twice, changing or undoing it later, failing
halfway, someone who is not allowed. This list becomes your tests and the Blast Radius section.

## 3. Build
- Write the test that shows the change is missing. Run it and see it fail for the right reason.
- Make the smallest change that passes. Use what the repo has before adding something new.
- Add a test for each case in your list that could really happen. Test what a user or caller sees.
- Read your whole diff once as a stranger. Remove what the goal does not need. Commit.

## 4. Prove it on that commit
1. `python3 scripts/pr-gate/pr_gate.py run-check`
2. Start two fresh agents **at the same time**. They must not be you, and they get no hint of what you expect:
   - **Verify:** "You did not build this. Follow `.claude/skills/@@VERIFY@@/SKILL.md` for the change
     `<base>...HEAD`. The request was: `<request, word for word>`. If the product has accounts, use the one with the
     fewest rights that can do the flow, and name it. Edit nothing in the repo."
   - **Review:** "You did not build this. Follow `REVIEW.md` for `git diff <base>...HEAD`. The request was: `<request,
     word for word>`. Edit nothing in the repo. Return each finding and the count of Important ones."
   If you cannot start agents, do not check your own work. Follow "When you cannot start agents" in `docs/SDLC.md`.
3. Judge each finding on its merits and fix every Important one, with a test. Commit, then repeat this step on the new
   commit. For a small fix, both agents may check only what changed since the last round, plus the main flow.
   The same holds after you merged the base branch in: they check where the two changes meet, plus the main flow.
4. Record both results with the commands in `docs/SDLC.md`. Record what they said, not what you hoped.
5. Three rounds without a clean result means the approach is wrong. Stop and report.

## 5. Open the PR
Fill in the template (`.github/PULL_REQUEST_TEMPLATE.md`; for tiny `.github/PULL_REQUEST_TEMPLATE/tiny.md`, keep its
`Size: tiny` line, run `gh label create size:tiny --force@@REPO@@` once, and pass `--label size:tiny`). Say what you did not test. Then `gh pr create@@REPO@@`,
`python3 scripts/pr-gate/pr_gate.py publish@@REPO@@ --pr <n>`, and report the link and the status.
