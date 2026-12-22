# Top features

What an operator relies on this gate for, each with a check that needs no `gh` and no network. Rerun these after
changing the classifier or the gate, and fix this file when one drifts.

| Feature | Check | Expect |
|---|---|---|
| Classify a PR by shape and by version bump | `uv run --frozen python classify_pr.py --validate` | `selftest(shape): 13/13 passed`, `selftest(bump): 23/23 passed` |
| Refuse to run without named owners | `env -u GATE_OWNERS uv run --frozen merge-gate` | exit 1, `set GATE_OWNERS=...` |
| Hold the gate's invariants on arbitrary input | `uv run --frozen pytest -q tests/test_*_props.py` | `20 passed` |
