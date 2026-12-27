# Code review rules

<!-- psf:begin sdlc -->
## How to review

Review the whole diff against the base. You did not write this change.

**Important** (blocks the merge). Name the input or state that goes wrong. It is one of:
1. **Breaks behaviour:** a user flow, state, permission or amount ends up wrong, or a test asserts the wrong thing.
2. **Leaks data:** someone can read what is not theirs, or a secret or personal data lands in the repo or logs.
3. **Blocks rollback:** a step that cannot be undone, or a destructive migration with no way back.
4. **Breaks a rule** in `AGENTS.md` or in this file.

**Do not report** what the project check already enforces, style preferences, or old problems outside the diff.
**Nits:** at most 3, one line each. They never block.

Write each finding as `path:line`, what goes wrong, and the smallest fix.
<!-- psf:end sdlc -->
