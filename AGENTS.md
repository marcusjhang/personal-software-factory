# AGENTS.md

<!-- psf:begin sdlc -->
## Pull requests

Every change reaches the default branch through a PR with the same structure and the same QA. Follow `docs/SDLC.md`.

- Work test first: show the test failing, then make it pass.
- Before `gh pr create`: run the project check, run the changed user flows for real, and get a code review from someone
  who did not write the change. Record each with `python3 scripts/pr-gate/pr_gate.py`.
- Fill in every heading of `.github/PULL_REQUEST_TEMPLATE.md`. Only copy, styling or docs may use the tiny template.
- The `pr-gate` status must be green on the exact head commit before a merge. A new commit needs new results.
- Never weaken `scripts/pr-gate/`, `sdlc.yml` or `sdlc.lock.json` to get a PR through.
<!-- psf:end sdlc -->
