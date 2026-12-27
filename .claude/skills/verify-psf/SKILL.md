---
name: verify-psf
description: Check a change in psf by using the product the way its user does. Use after the project check passes and before a PR, as someone who did not build the change.
---

# Verify psf

This file belongs to the repo. When you work out something the next person needs (a start command, a login, a seed step),
write it here.

You did not build this change. Your job is to find where it fails for a user, not to confirm that it works.

## 1. Plan
Read the request and `git diff <base>...HEAD`. Write down the user flows it changes and the flows next to them that use
the same data. For each, note what a user should see.

## 2. Run it
psf notes: run the commands with `uv run psf …` in a temporary git repo, never in this one. For template changes also run
`uv run python scripts/prove_factory.py --kind <type>`; it drives real example repos and posts nothing.

Run the real command or service from a clean folder, as `README.md` says, with throwaway data. Do not import its functions
as a stand-in. Save each command with its full output and exit code. Look at what it wrote to disk or sent back.

## 3. Try to break it
For each changed flow, do what fits:
- the normal path from start to finish, then the same thing a second time
- nothing there yet, one item, many items, very long text, text with `<`, quotes and emoji
- wrong or missing input; stop halfway; restart and look again
- change or undo what you just did, and check that every other place showing it agrees
- limits: exactly at, just below and just above; dates near midnight and in another time zone when dates matter
- someone who should not be allowed, when there are users
Compare results with the request and with your own arithmetic, not with what the code says it does.

## 4. Report
Verdict: **PASS**, **PASS+NOTES** (only small things) or **FAIL** (a user would get a wrong result, lose data, get stuck or
see something broken). For each flow: what you did, what you expected, what happened. For each problem: the exact steps.
Say what you could not check. Put the evidence in a folder outside the repo.
Save the commands you ran and their full output.
