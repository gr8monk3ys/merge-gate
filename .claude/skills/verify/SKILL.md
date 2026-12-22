---
name: verify
description: Runs merge-gate's classifier self-test from a fresh uv environment and checks every case passes, with no network or gh.
---

# Verify the classifier runs

merge-gate has no server. Its entry points (`merge-gate`, `ci-watchdog`, `classify-pr`) all call
`gh` against live repos except one mode: `classify_pr.py --validate`, which runs the built-in
shape and bump cases offline.

1. Install: `uv sync --frozen --extra dev`
2. Run: `uv run --frozen python classify_pr.py --validate`
3. Expect exit 0 and these lines (the counts grow as cases are added; passed must equal total):

   ```
   selftest(shape): 13/13 passed
   selftest(bump): 23/23 passed
   0/0 checked passed
   ```

   `0/0 checked` is the live-fixture count: `VALIDATION_CASES` is empty in this repo, so nothing
   is fetched. A `FAIL` line or a non-zero exit is a classifier regression.

Nothing to stop. The gate before a PR is `./scripts/verify` (Ruff, pytest, this same validation).
`merge_gate.py` and `ci_watchdog.py` need `gh` and a `repos.yml`, so they are not part of this.
The gate is a dry run unless `DRY_RUN=0` is set; never set it to try a change.

The top features, each with its check, are in `features/README.md`.
