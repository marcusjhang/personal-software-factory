# Code review rules

<!-- psf:begin sdlc -->
## How to review

You did not write this change. Assume it has a bug and try to find it.

1. Read the request, then the whole diff against the base. Open the files around it, not only the changed lines.
2. For each value, state or rule the change touches, find every other place that reads or writes it. Do they still agree?
3. Follow the change with real inputs in your head, or better, run it: nothing, one, many, the exact limit, bad input,
   the same action twice, an edit or undo afterwards, a failure halfway, two at once, a user who is not allowed, old stored
   data. Prove a suspected bug by running it in a temporary copy when you can.
4. Check that the tests would fail if the change were wrong. A new or changed permission needs two: one for someone who
   may, and one for someone who may not.

**Important** (blocks the merge). Name the input or state that goes wrong. It is one of:
1. **Breaks behaviour:** a user flow, state, permission or amount ends up wrong, or a test asserts the wrong thing.
2. **Leaks data:** someone can read what is not theirs, or a secret or personal data lands in the repo or logs.
3. **Blocks rollback:** a step that cannot be undone, an edit to a migration that already ran, or a destructive
   migration with no way back.
4. **Misses the request:** something it clearly asks for is absent or different.
5. **Breaks a rule** in `AGENTS.md` or in this file.

**Do not report** what the project check already enforces, style preferences, or old problems outside the diff. If you are
unsure whether something is real, test it. Do not report guesses as Important.
**Nits:** at most 3, one line each. They never block.

Write each finding as `path:line`, what goes wrong with which input, and the smallest fix. End with the number of
Important findings and the commit you reviewed.
<!-- psf:end sdlc -->
