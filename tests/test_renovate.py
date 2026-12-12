"""Renovate states its version deltas in a different table from dependabot's.

The fixtures are bodies of real Renovate PRs (`source` in each file), so the
parser is held to what the Mend app writes, not to what we imagine it writes.
"""
import json
import pathlib

import pytest

import classify_pr as cp

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "renovate"


def pr(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name, kind", [
    ("group-non-major-bun", "minor"),        # 2.6.9 -> 2.6.10, 4.168.0 -> 4.171.1
    ("major-range-npm", "major"),            # ^30.0.0 -> ^31.0.0
    ("major-action", "major"),               # v4 -> v7
    ("docker-digest", "sha"),                # a0f5706 -> aa943ce
    ("group-zero-major-go", "major"),        # v0.60.0 -> v0.61.0: 0.x minor
    ("group-lockfile-only-cargo", "minor"),  # Type and Update columns
    ("lock-file-maintenance", None),         # "All locks refreshed": no delta
])
def test_bump_kind_of_a_real_renovate_body(name, kind):
    p = pr(name)
    assert cp.bump_kind(p["title"], p["body"]) == kind
    # Older Renovate wrote the arrow in ASCII.
    assert cp.bump_kind(p["title"], p["body"].replace("→", "->")) == kind


def test_every_row_of_a_group_is_read():
    p = pr("group-non-major-bun")
    assert cp.parse_bump_deltas(p["title"], p["body"]) == [
        ("@biomejs/biome", "2.6.9", "2.6.10"),
        ("wrangler", "4.168.0", "4.171.1"),
    ]


def test_shape_follows_the_delta():
    group, major = pr("group-non-major-bun"), pr("major-range-npm")
    assert cp.promote_candidate(
        "dependency-bump-candidate", group["title"], group["body"]) == "dependency-bump"
    assert cp.promote_candidate(
        "dependency-bump-candidate", major["title"], major["body"]) == "mixed"


def test_a_lockfile_only_renovate_pr_still_meets_the_version_rule():
    minor, major = pr("group-lockfile-only-cargo"), pr("major-range-npm")
    assert cp.classify(minor["files"]) == "lockfile-only"
    assert cp.promote_candidate("lockfile-only", minor["title"], minor["body"]) == "lockfile-only"
    assert cp.promote_candidate("lockfile-only", major["title"], major["body"]) == "mixed"


# --- the preset the fleet's repos extend -----------------------------------

PRESET = json.loads(
    (pathlib.Path(__file__).parent.parent / "renovate-fleet.json").read_text(encoding="utf-8"))


def _values(node, key):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from _values(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from _values(item, key)


def test_the_preset_never_lets_renovate_merge():
    """Only the gate merges. A rule that turns automerge on anywhere in the
    preset is Renovate merging unjudged, so say it at the top and nowhere else."""
    assert PRESET["automerge"] is False
    assert PRESET["platformAutomerge"] is False
    assert list(_values(PRESET, "automerge")) == [False]
    assert list(_values(PRESET, "platformAutomerge")) == [False]


def test_the_preset_labels_its_prs_for_the_gate():
    assert "automated" in PRESET["labels"]
