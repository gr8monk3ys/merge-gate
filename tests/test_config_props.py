"""Property tests for how a registry resolves to one repo's gate settings.

The rule: taking something out of the registry (a field, a repo's entry, the
fleet default) never lets more merge than leaving it in. The one exception is
the operator's own: where `defaults:` declines the diff review for the fleet,
a repo's `require_diff_review: true` is what holds it there.
"""
from hypothesis import assume, given, strategies as st

import classify_pr as cp

NAMES = ["ci", "test", "lint"]
JUNK = st.sampled_from([None, "yes", "true", 1, 0, "", []])
FLAG = st.one_of(st.booleans(), JUNK)
LIST = st.one_of(st.lists(st.sampled_from(NAMES), unique=True), st.none())
ENTRY = st.fixed_dictionaries({}, optional={
    "allow_tests_only": FLAG, "allow_reviewed": FLAG, "allow_reviewed_content": FLAG,
    "require_diff_review": FLAG, "require_verify_evidence": FLAG,
    "merge_gate_paused": FLAG, "may_skip": LIST, "correctness_checks": LIST,
    "gate_required_checks": LIST, "merge_gate_ack_reverts": LIST, "data_dir": LIST,
    "verify_workflow": st.one_of(st.none(), st.just(".github/workflows/ci.yml"), st.just(7)),
    "merge_gate_max_per_day": st.one_of(st.none(), st.integers(0, 9)),
})
REGISTRY = st.fixed_dictionaries(
    {}, optional={"r": st.one_of(ENTRY, st.none()), "other": ENTRY,
                  cp.FLEET: st.fixed_dictionaries({}, optional={"require_diff_review": FLAG})})

# What each field lets through. A field not listed here (merge_gate_paused,
# require_verify_evidence, the two caps) is a brake a repo may add: taking it
# out releases that brake and nothing else.
GRANTS = ("allow_tests_only", "allow_reviewed", "allow_reviewed_content")
NAMED = ("may_skip", "correctness_checks", "gate_required_checks", "merge_gate_ack_reverts",
         "data_dir")


def no_looser(a, b):
    """Does `a` let through nothing that `b` does not?"""
    return (all(b[f] or not a[f] for f in GRANTS)
            and all(set(a[f]) <= set(b[f]) for f in NAMED)
            and (a["require_diff_review"] or not b["require_diff_review"])
            and a["verify_workflow"] in (None, b["verify_workflow"]))


@st.composite
def pruned(draw):
    """(registry, the same registry with some fields or entries taken out)."""
    full = draw(REGISTRY)
    less = {}
    for key, body in full.items():
        if draw(st.booleans()):
            continue
        less[key] = body and {f: v for f, v in body.items() if draw(st.booleans())}
    return full, less


@given(pruned())
def test_removing_from_the_registry_never_loosens_a_repo(pair):
    full, less = pair
    assume((full.get(cp.FLEET) or {}).get("require_diff_review") is not False)
    assert no_looser(cp.gate_config(less, "o/r"), cp.gate_config(full, "o/r"))


@given(REGISTRY)
def test_removing_the_fleet_default_never_loosens_a_repo(registry):
    less = {k: v for k, v in registry.items() if k != cp.FLEET}
    assert no_looser(cp.gate_config(less, "o/r"), cp.gate_config(registry, "o/r"))


@given(REGISTRY)
def test_nothing_is_stricter_on_these_fields_than_no_registry(registry):
    assert no_looser(cp.gate_config({}, "o/r"), cp.gate_config(registry, "o/r"))


@given(REGISTRY)
def test_an_unregistered_repo_reads_as_an_empty_entry(registry):
    registry.pop("r", None)
    assert cp.gate_config(registry, "o/r") == cp.gate_config(dict(registry, r={}), "o/r")


@given(REGISTRY)
def test_resolving_twice_changes_nothing(registry):
    once = cp.gate_config(registry, "o/r")
    assert cp.gate_config(dict(registry, r=once), "o/r") == once
