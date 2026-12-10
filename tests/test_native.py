"""native_auto_merge: in a repo that sets it, GitHub's own auto-merge is the
merge step. The gate grades CI without its own review contexts, arms the
judged head where it would have merged, and leaves a standing arm alone
unless a brake applies.

Pure, like test_review.py: every GitHub read is a stand-in.
"""
import json

import pytest
from hypothesis import given, strategies as st

import classify_pr as cp
import gate_ledger as ledger
import gh_transport
import merge_gate as mg
from conftest import NO_DIFF_REVIEW
from test_review import _loop_pr
from test_trust import _bot_pr, _gh, _merged_row, _merges, _repo, _rows, _run

REVIEW, DIFF = "merge-gate/review", "merge-gate/diff-review"
NATIVE = {"native_auto_merge": True, "allow_reviewed": True}
ARMED_READ = (".auto_merge != null", "true\nh7\nmain\nbase0")


def _arms(writes):
    return [w for w in writes if w[:2] == ("pr", "merge") and "--auto" in w]


def _disarms(writes):
    return [w for w in writes if w[:2] == ("pr", "merge") and "--disable-auto" in w]


def _evaluate(monkeypatch, cfg=NATIVE, *, pr=None, paths=("src/x.py",), review=None,
              diff=None, required=("ci", REVIEW), runs=None, statuses=(), armed=False,
              dry=False, merged=""):
    """Judge PR #7 on o/r; returns (sweep, writes). `review` / `diff` answer
    the two status reads, `statuses` the commit's combined status; `merged`
    is what the PR reads as after a write."""
    runs = runs if runs is not None else [_run("ci", "success")]
    answers = [ARMED_READ] if armed else []
    if diff is not None:
        answers.append((DIFF, diff))
    if review is not None:
        answers.append((REVIEW, review))
    answers.append(("/status?per_page", json.dumps(list(statuses))))
    answers += _repo(list(required), runs)
    writes = []
    monkeypatch.setattr(mg, "sh_strict", _gh(answers))
    monkeypatch.setattr(mg, "changed_paths", lambda *a: list(paths))
    monkeypatch.setattr(mg, "DRY_RUN", dry)
    monkeypatch.setattr(mg, "sh", lambda *a: writes.append(a) or (0, merged, ""))
    s = mg.Sweep()
    mg._evaluate(pr or _loop_pr(), "o/r", 7, s, mg.RepoCache({"r": cfg}))
    return s, writes


# --- the field ---------------------------------------------------------------

@pytest.mark.parametrize("value", [None, False, "yes", 1, "true"])
def test_native_mode_is_a_literal_true_only(value):
    assert cp.gate_fields({"native_auto_merge": value})["native_auto_merge"] is False
    assert cp.gate_fields({})["native_auto_merge"] is False
    assert cp.gate_fields({"native_auto_merge": True})["native_auto_merge"] is True


# --- blocker 1: the gate's own review contexts are not CI --------------------

def test_a_required_review_context_does_not_read_as_a_check_that_never_ran(monkeypatch):
    """sourceline#4: protection requires merge-gate/review, a commit status.
    Graded as a check-run it was "not run" for good, so the PR never reached
    the line the reviewers take their queue from."""
    s, writes = _evaluate(monkeypatch, review="")
    assert s.review[0][2].endswith(f"green, but {REVIEW} is not posted at h7")
    assert writes == []


def test_a_shaped_pr_in_a_native_repo_reaches_the_diff_reviewers_queue(monkeypatch):
    s, _ = _evaluate(monkeypatch, pr=_bot_pr(), paths=("uv.lock",), diff="", review="",
                     required=("ci", REVIEW, DIFF))
    assert s.review[0][2] == f"lockfile-only; green, but {DIFF} is not posted at h7"


def test_ci_is_still_graded_in_a_native_repo(monkeypatch):
    s, writes = _evaluate(monkeypatch, review="success", runs=[_run("ci", "failure")])
    assert "ci" in s.review[0][2] and REVIEW not in s.review[0][2]
    assert _arms(writes) == []


# --- protection is the switch: requiring the review makes a repo native ------

FLAGLESS = {"allow_reviewed": True}


def test_protection_that_requires_the_review_makes_a_repo_native_without_the_field(
        monkeypatch):
    """Requiring merge-gate/review on a repo without the flag used to block
    every PR there: the review was graded as a check that never ran. Now the
    protection itself turns native mode on, so the order flag-then-protection
    no longer matters."""
    s, writes = _evaluate(monkeypatch, FLAGLESS, review="")
    assert s.review[0][2].endswith(f"green, but {REVIEW} is not posted at h7")
    assert writes == []


def test_a_reviewed_pr_is_armed_where_protection_alone_requires_the_review(monkeypatch):
    s, writes = _evaluate(monkeypatch, FLAGLESS, review="success")
    [arm] = _arms(writes)
    assert arm[-1] == "h7" and _merges(writes) == [arm]
    assert len(s.native) == 1 and _rows()[0]["decision"] == "ARMED"


def test_a_standing_arm_off_the_allowlist_is_left_alone_where_protection_requires_the_review(
        monkeypatch):
    s, writes = _evaluate(monkeypatch, {}, armed=True)
    assert writes == [] and "DISARMED" not in s.review[0][2]


def test_a_paused_repo_disarms_where_protection_alone_requires_the_review(monkeypatch):
    s, writes = _evaluate(monkeypatch, {"merge_gate_paused": True}, armed=True)
    assert len(_disarms(writes)) == 1 and s.held[0][2].endswith("DISARMED")


def test_protection_is_not_read_for_an_unarmed_pr_the_gate_will_not_judge(monkeypatch):
    """Native mode only matters for an armed PR or one the gate judges, and
    judging already reads the required contexts: no read is added per PR."""
    monkeypatch.setattr(mg, "required_checks",
                        lambda *a: pytest.fail("read protection it did not need"))
    s, writes = _evaluate(monkeypatch, {})
    assert writes == [] and s.review


# --- required contexts may be commit statuses --------------------------------

def _status(context, state):
    return {"context": context, "state": state}


@pytest.mark.parametrize("state,verdict", [
    ("pending", "required check(s) still running: deploy-check"),
    ("failure", "required checks RED: deploy-check"),
    ("error", "required checks RED: deploy-check"),
])
def test_a_required_commit_status_is_graded_by_its_state(monkeypatch, state, verdict):
    s, writes = _evaluate(monkeypatch, NO_DIFF_REVIEW["*"], pr=_bot_pr(), paths=("uv.lock",),
                          required=("ci", "deploy-check"),
                          statuses=[_status("deploy-check", state)])
    assert verdict.split(": ")[1] in s.review[0][2]
    assert _merges(writes) == []


def test_a_required_commit_status_that_passed_is_green(monkeypatch):
    s, writes = _evaluate(monkeypatch, NO_DIFF_REVIEW["*"], pr=_bot_pr(), paths=("uv.lock",),
                          required=("ci", "deploy-check"),
                          statuses=[_status("deploy-check", "success")])
    assert len(_merges(writes)) == 1


def test_a_check_run_wins_over_a_status_of_the_same_name(monkeypatch):
    s, writes = _evaluate(monkeypatch, NO_DIFF_REVIEW["*"], pr=_bot_pr(), paths=("uv.lock",),
                          required=("ci", "deploy-check"),
                          runs=[_run("ci", "success"), _run("deploy-check", "failure")],
                          statuses=[_status("deploy-check", "success")])
    assert _merges(writes) == []


def test_statuses_are_read_only_when_a_required_context_has_no_check_run(monkeypatch):
    monkeypatch.setattr(mg, "commit_statuses",
                        lambda *a: pytest.fail("read statuses it did not need"))
    s, writes = _evaluate(monkeypatch, NO_DIFF_REVIEW["*"], pr=_bot_pr(), paths=("uv.lock",),
                          required=("ci",))
    assert len(_merges(writes)) == 1


# --- arming instead of merging -----------------------------------------------

def test_a_reviewed_green_pr_is_armed_at_its_judged_head_not_merged(monkeypatch):
    s, writes = _evaluate(monkeypatch, review="success")
    [arm] = _arms(writes)
    assert arm == ("pr", "merge", "7", "--repo", "o/r", "--auto", "--squash",
                   "--match-head-commit", "h7")
    assert _merges(writes) == [arm] and _disarms(writes) == []
    assert s.armed == s.native and len(s.native) == 1
    [row] = _rows()
    assert row["decision"] == "ARMED" and row["head_sha"] == "h7"
    assert row["review"] == "success" and row["merge_commit_sha"] is None


def test_an_arm_that_merged_at_once_records_the_merge_commit(monkeypatch):
    s, _ = _evaluate(monkeypatch, review="success", merged="true\nm3rg3d")
    assert _rows()[0]["merge_commit_sha"] == "m3rg3d"


def test_a_shaped_pr_needs_the_review_context_github_requires_too(monkeypatch):
    """A diff review alone is not what protection reads: arming on it would
    leave an arm that waits for a status nobody is going to post."""
    s, writes = _evaluate(monkeypatch, pr=_bot_pr(), paths=("uv.lock",), diff="success",
                          review="")
    assert _arms(writes) == []
    assert s.review[0][2] == f"lockfile-only; green, but {REVIEW} is not posted at h7"
    s, writes = _evaluate(monkeypatch, pr=_bot_pr(), paths=("uv.lock",), diff="success",
                          review="success")
    assert len(_arms(writes)) == 1


def test_a_refused_arm_is_not_recorded_as_one(monkeypatch):
    s, writes = _evaluate(monkeypatch, review="success")
    monkeypatch.setattr(mg, "sh", lambda *a: (1, "", "head moved"))
    s = mg.Sweep()
    mg._evaluate(_loop_pr(), "o/r", 7, s, mg.RepoCache({"r": NATIVE}))
    assert s.armed == [] and "arm refused: head moved" in s.skipped[0][2]


def test_a_dry_run_says_what_it_would_arm_and_writes_nothing(monkeypatch, capsys):
    s, writes = _evaluate(monkeypatch, review="success", dry=True)
    assert writes == [] and len(s.native) == 1
    assert _rows()[0]["decision"] == "WOULD_ARM"
    mg.report(s)
    out = capsys.readouterr().out
    assert "WOULD ARM (GitHub auto-merge, judged head) (1)" in out
    assert "WOULD MERGE (judged head) (0)" in out
    assert "armed=1" in out and "merged=0" in out


def test_native_mode_without_the_required_context_is_drift_and_arms_nothing(monkeypatch):
    """Auto-merge survives a push by anyone with write access. Only a
    required per-commit status stops the new head merging on the old review."""
    s, writes = _evaluate(monkeypatch, review="success", required=("ci",), armed=True)
    assert _arms(writes) == [] and len(_disarms(writes)) == 1
    assert "DRIFT" in s.drift[0][2] and REVIEW in s.drift[0][2]
    assert s.drift[0][2].endswith("DISARMED")


# --- standing arms ------------------------------------------------------------

def test_a_standing_arm_is_left_alone_while_github_is_still_waiting(monkeypatch):
    for kw in ({"review": ""}, {"review": "pending"},
               {"review": "success", "runs": [_run("ci", None)]},
               {"review": "success", "runs": [_run("ci", "failure")]}):
        s, writes = _evaluate(monkeypatch, armed=True, **kw)
        assert writes == [], kw


def test_a_standing_arm_outside_the_allowlist_is_left_to_github(monkeypatch):
    s, writes = _evaluate(monkeypatch, {"native_auto_merge": True}, armed=True)
    assert writes == [] and "DISARMED" not in s.review[0][2]


def test_an_already_armed_reviewed_pr_is_not_armed_twice(monkeypatch):
    s, writes = _evaluate(monkeypatch, review="success", armed=True)
    assert _merges(writes) == [] and len(s.native) == 1
    assert _rows()[0]["decision"] == "ARMED"


def test_without_the_field_a_standing_arm_is_retired_as_before(monkeypatch):
    s, writes = _evaluate(monkeypatch, {"allow_reviewed": True}, review="success",
                          required=("ci",), armed=True)
    assert len(_disarms(writes)) == 1 and _arms(writes) == []
    assert _rows()[0]["decision"] == "MERGED"


# --- brakes -------------------------------------------------------------------

def test_a_paused_native_repo_disarms_whatever_state_the_pr_is_in(monkeypatch):
    paused = dict(NATIVE, merge_gate_paused=True)
    for kw in ({"review": "success"}, {"review": ""},
               {"review": "success", "runs": [_run("ci", None)]}):
        s, writes = _evaluate(monkeypatch, paused, armed=True, **kw)
        assert len(_disarms(writes)) == 1 and _arms(writes) == [], kw
        assert "PAUSED" in s.held[0][2] and s.held[0][2].endswith("DISARMED")
    s, writes = _evaluate(monkeypatch, dict(paused, allow_reviewed=False), armed=True)
    assert len(_disarms(writes)) == 1 and "PAUSED" in s.held[0][2]


def test_a_paused_native_repo_arms_nothing(monkeypatch):
    s, writes = _evaluate(monkeypatch, dict(NATIVE, merge_gate_paused=True), review="success")
    assert writes == [] and "PAUSED" in s.held[0][2]


def test_a_revert_pause_disarms_in_a_native_repo(monkeypatch):
    ledger.append({"event": "pause", "repo": "o/r", "base_ref": "main",
                   "revert_sha": "c0ffee" + "0" * 34, "pr": 4, "reverted_sha": "a" * 40})
    s, writes = _evaluate(monkeypatch, review="", armed=True)
    assert len(_disarms(writes)) == 1
    assert "c0ffee000000" in s.held[0][2] and s.held[0][2].endswith("DISARMED")


def test_the_daily_cap_counts_arms_and_disarms_past_it(monkeypatch):
    for i in range(2):
        ledger.append(_merged_row(pr=10 + i, hours_ago=1, decision="ARMED"))
    ledger.append(_merged_row(pr=12, hours_ago=1))
    s, writes = _evaluate(monkeypatch, review="success", armed=True)
    assert len(_disarms(writes)) == 1 and _arms(writes) == []
    assert "merge rate: 3" in s.held[0][2] and s.held[0][2].endswith("DISARMED")


def test_a_pr_does_not_count_against_its_own_cap(monkeypatch):
    """Armed last sweep and still waiting: its own row is not a fourth."""
    for pr in (7, 7, 10, 11):
        ledger.append(_merged_row(pr=pr, hours_ago=1, decision="ARMED"))
    s, writes = _evaluate(monkeypatch, review="success", armed=True)
    assert _merges(writes) == _disarms(writes) == [] and s.held == []
    assert len(s.native) == 1


def test_a_dry_run_arm_does_not_count(monkeypatch):
    for i in range(3):
        ledger.append(_merged_row(pr=10 + i, decision="WOULD_ARM", dry_run=True))
    s, writes = _evaluate(monkeypatch, review="success")
    assert len(_arms(writes)) == 1


def test_a_red_base_holds_and_disarms(monkeypatch):
    monkeypatch.setattr(mg, "check_runs", lambda repo, sha: [
        _run("ci", "success" if sha == "h7" else "failure")])
    s, writes = _evaluate(monkeypatch, review="success", armed=True)
    assert len(_disarms(writes)) == 1 and "main is red" in s.held[0][2]


def test_a_revert_of_an_armed_pr_is_detected_like_one_of_a_merge():
    rows = [_merged_row(pr=4, decision="ARMED", sha=None)]
    found, _ = mg.detect_reverts(rows, read=lambda *a: [("c" * 40, "Reverts o/r#4")])
    assert [p["pr"] for p in found] == [4]
    assert mg.detect_reverts([_merged_row(pr=4, decision="WOULD_ARM", dry_run=True)],
                             read=lambda *a: [("c" * 40, "Reverts o/r#4")])[0] == []


def test_real_merges_still_means_merges():
    rows = [_merged_row(pr=1), _merged_row(pr=2, decision="ARMED")]
    assert [r["pr"] for r in ledger.real_merges(rows)] == [1]
    assert [r["pr"] for r in ledger.real_merges(rows, decisions=ledger.LANDED)] == [1, 2]


# --- the transport ------------------------------------------------------------

def test_the_rest_transport_arms_through_graphql_with_the_judged_head(monkeypatch):
    calls = []
    monkeypatch.setattr(gh_transport, "_pr_node_id", lambda repo, num: "NODE")
    monkeypatch.setattr(gh_transport, "_request",
                        lambda m, p, b=None: calls.append((m, p, b)) or (200, {}, ""))
    r = gh_transport.rest_run(["gh", "pr", "merge", "7", "--repo", "o/r", "--auto",
                               "--squash", "--match-head-commit", "cafe1234"])
    [(method, path, body)] = calls
    assert r.returncode == 0 and (method, path) == ("POST", "graphql")
    assert "enablePullRequestAutoMerge" in body["query"]
    assert body["variables"] == {"id": "NODE", "sha": "cafe1234", "method": "SQUASH"}


def test_the_rest_transport_refuses_to_arm_without_a_head(monkeypatch):
    monkeypatch.setattr(gh_transport, "_request", lambda *a: pytest.fail("issued a write"))
    r = gh_transport.rest_run(["gh", "pr", "merge", "7", "--repo", "o/r", "--auto", "--squash"])
    assert r.returncode != 0


def test_the_rest_transport_reads_a_review_status():
    expr = f'[.[] | select(.context == "{REVIEW}")][0].state // ""'
    doc = [{"context": DIFF, "state": "failure"}, {"context": REVIEW, "state": "success"},
           {"context": REVIEW, "state": "pending"}]
    assert gh_transport.jq(expr, doc) == ["success"]
    assert gh_transport.jq(expr, []) == [""]


# --- properties ---------------------------------------------------------------

STATE = st.sampled_from(["success", "failure", "pending", "error", None])


@st.composite
def readings(draw, native):
    """A PR as the read phase could leave it, and its sweep's ledger."""
    cfg = cp.gate_fields({"native_auto_merge": native,
                          "merge_gate_paused": draw(st.booleans()),
                          "require_diff_review": False})
    r = mg.Reading(_loop_pr(), "o/r", 7)
    r.cfg, r.native = cfg, native
    r.shape, r.why = "mixed", "mixed"
    r.armed = draw(st.booleans())
    r.mergeable = draw(st.booleans())
    r.review_required = r.mergeable and draw(st.booleans())
    r.diff_review_required = r.mergeable and not r.review_required and draw(st.booleans())
    r.review, r.diff_review = draw(STATE), draw(STATE)
    r.evidence_why = draw(st.sampled_from([None, "a test failed at head"]))
    r.base_ref = "main"
    if r.mergeable:
        s_ = r.state = mg.State("o/r", 7, "h7", "main", "base0",
                                draw(st.sampled_from(["false", "true"])),
                                draw(st.sampled_from(["clean", "dirty"])), cfg)
        s_.allow_auto = draw(st.booleans())
        s_.required = draw(st.sampled_from([[], ["ci"], ["codeql"]]))
        s_.review_enforced = draw(st.booleans())
        s_.missing, s_.failed, s_.pending, s_.skipped = (
            draw(st.sampled_from([[], ["ci"]])) for _ in range(4))
        s_.branch_head = draw(st.sampled_from(["base0", "base1"]))
        s_.base_red = draw(st.sampled_from([[], ["ci"]]))
    rows = [_merged_row(pr=draw(st.integers(1, 9)), hours_ago=1,
                        decision=draw(st.sampled_from(["MERGED", "ARMED"])))
            for _ in range(draw(st.integers(0, 4)))]
    return r, rows


def _decide(r, rows):
    writes = []
    real = mg.sh, mg.base_head, mg.DRY_RUN
    mg.sh = lambda *a: writes.append(a) or (0, "", "")
    mg.base_head = lambda repo, base: "base0"
    mg.DRY_RUN = False
    try:
        s = mg.Sweep(record=False)
        s.history = rows
        mg._decide(r, s)
    finally:
        mg.sh, mg.base_head, mg.DRY_RUN = real
    return s, writes


@given(readings(native=True))
def test_native_mode_never_calls_the_merge_path(case):
    _, writes = _decide(*case)
    assert all("--auto" in w or "--disable-auto" in w for w in _merges(writes) + _disarms(writes))
    assert all("--match-head-commit" in w for w in _arms(writes))


@given(readings(native=True))
def test_a_head_without_a_passing_review_is_never_armed(case):
    r, rows = case
    s, writes = _decide(r, rows)
    if _arms(writes) or s.native:
        assert r.review == "success" and r.state.review_enforced
        assert r.state.branch_head == r.state.base_sha and not r.state.base_red
        assert not r.cfg["merge_gate_paused"] and not r.evidence_why
        assert _arms(writes) == [] or _arms(writes)[0][-1] == r.state.sha


@given(readings(native=True))
def test_a_native_arm_is_removed_only_with_a_reason(case):
    r, rows = case
    s, writes = _decide(r, rows)
    if _disarms(writes):
        assert r.armed
        [(_, _, why, _)] = s.held + s.drift + s.review
        assert why.endswith("DISARMED")


@given(readings(native=False))
def test_with_the_field_off_nothing_is_armed_and_every_standing_arm_is_retired(case):
    r, rows = case
    s, writes = _decide(r, rows)
    assert _arms(writes) == [] and s.native == []
    assert len(_disarms(writes)) == (1 if r.armed else 0)
