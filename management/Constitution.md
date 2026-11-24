---
type: constitution
project: project-os
---

# Engineering Constitution — Project OS

1. **Working software over documents.** Every feature ships with tests; documentation states what
   is implemented vs planned.
2. **Deterministic core.** Agents propose; the engine decides. No security control relies on a
   prompt alone.
3. **No shell.** Subprocesses use argv lists; configuration commands are argv arrays.
4. **Non-destructive by default.** Never overwrite, stash, reset, or delete user work. Dry-run
   for anything that writes into user repositories.
5. **Honest status.** Unknown metrics are unknown, not zero. Untested integrations are labelled.
   A task is done only with verification evidence.
6. **Least privilege.** Remote control, pushes, merges, and dangerous provider flags are off;
   projects may only tighten workspace policy.
7. **Small footprint.** No new runtime dependency without an ADR.
8. **Typed and checked.** mypy --strict, ruff, pytest must pass in CI on macOS and Linux.
