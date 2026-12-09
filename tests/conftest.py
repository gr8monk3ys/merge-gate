import os
import sys

import pytest
from hypothesis import settings

# The fuzz budget CI's `fuzz` job runs the property tests with:
# `pytest --hypothesis-profile=release`. Seeds are random, so each run
# explores new inputs; a failure prints the blob that reproduces it.
settings.register_profile("release", max_examples=5_000, deadline=None,
                          print_blob=True)

# The scripts live at the repo root and import each other by bare name.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# A registry for a fleet that has declined the diff review, so a test about
# any other rule can watch a shaped PR merge. Spread it into a registry:
# `{"r": {...}, **NO_DIFF_REVIEW}`. The key is classify_pr.FLEET.
NO_DIFF_REVIEW = {"*": {"require_diff_review": False}}


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path, monkeypatch):
    """No test may append to the operator's real merge ledger."""
    monkeypatch.setenv("MERGE_GATE_LEDGER", str(tmp_path / "ledger.jsonl"))
    return tmp_path / "ledger.jsonl"
