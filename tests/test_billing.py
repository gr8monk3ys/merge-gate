"""A job GitHub never started says nothing about the code.

Since 2026-12-12 Actions refuses to start jobs on this fleet's private repos
(billing). Each still reports a check run that concludes `failure`, so every
PR read as red and every base as broken. Pure: every GitHub read is a stand-in.
"""
import json

import pytest
from hypothesis import given, strategies as st

import merge_gate as mg
from test_trust import _gh, _repo, _run

BILLING = ("The job was not started because recent account payments have failed or your "
           "spending limit needs to be increased. Please check the 'Billing & plans' "
           "section in your settings")
REAL = "Process completed with exit code 1."
# `[steps executed, runner name]` of the Actions job behind a check run.
UNSTARTED_JOB, RAN_JOB = '[0, ""]', '[4, "GitHub Actions 12"]'


def _answers(required, runs, base_runs=(), notes=None, statuses="[]"):
    """`_repo`, plus each run's annotations: notes = {run id: [messages]}."""
    return ([(f"check-runs/{i}/annotations", json.dumps(m)) for i, m in (notes or {}).items()]
            + [("actions/jobs/", UNSTARTED_JOB)]
            + [("/status?per_page", statuses)]
            + _repo(required, runs, base_runs=list(base_runs)))


def test_a_billing_refusal_is_a_job_that_never_started(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh([("check-runs/5/annotations", json.dumps([BILLING])),
                                              ("actions/jobs/5", UNSTARTED_JOB)]))
    assert mg.never_started("o/r", _run("test", "failure", id=5))


@pytest.mark.parametrize("job", [RAN_JOB, '[0, "GitHub Actions 12"]', '[1, ""]'])
def test_a_job_that_ran_cannot_claim_it_never_started(monkeypatch, job):
    """Annotations are written by the job's own code (`::error::`), so the
    text alone would let a failing job on main hide itself."""
    monkeypatch.setattr(mg, "sh_strict", _gh([("check-runs/5/annotations", json.dumps([BILLING])),
                                              ("actions/jobs/5", job)]))
    assert not mg.never_started("o/r", _run("test", "failure", id=5))


def test_a_job_that_ran_and_failed_did_start(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh([("check-runs/5/annotations", json.dumps([REAL]))]))
    assert not mg.never_started("o/r", _run("test", "failure", id=5))


@pytest.mark.parametrize("run", [
    _run("test", "success", id=5), _run("test", None, id=5), _run("test", "skipped", id=5),
    _run("deploy", "failure", id=5, app="vercel"),
])
def test_only_a_failed_actions_run_is_asked_about(monkeypatch, run):
    monkeypatch.setattr(mg, "sh_strict", _gh([]))  # any read is an error
    assert not mg.never_started("o/r", run)


@pytest.mark.parametrize("answer", [None, "<html>502</html>"])
@pytest.mark.parametrize("unreadable", ["/annotations", "actions/jobs/"])
def test_a_read_that_fails_is_not_an_answer(monkeypatch, answer, unreadable):
    monkeypatch.setattr(mg, "sh_strict", _gh([
        (unreadable, answer), ("/annotations", json.dumps([BILLING])), ("actions/jobs/", UNSTARTED_JOB)]))
    with pytest.raises(mg.ReadFailed):
        mg.never_started("o/r", _run("test", "failure", id=5))


def test_on_a_pr_head_it_is_not_run_rather_than_red(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh(_answers(
        ["test"], [_run("test", "failure", id=5)], notes={5: [BILLING]})))
    st_ = mg.read_state("o/r", 7)
    assert st_.failed == [] and st_.missing == ["test"]
    assert mg.judge(st_) == (False, "required check(s) not run: test")


def test_a_commit_status_of_the_same_name_does_not_stand_in_for_it(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh(_answers(
        ["test", "lint"], [_run("test", "failure", id=5)], notes={5: [BILLING]},
        statuses=json.dumps([{"context": "test", "state": "success"},
                             {"context": "lint", "state": "success"}]))))
    st_ = mg.read_state("o/r", 7)
    assert st_.missing == ["test"] and mg.judge(st_)[0] is False


def test_a_real_failure_on_a_pr_head_is_still_red(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh(_answers(
        ["test"], [_run("test", "failure", id=5)], notes={5: [REAL]})))
    st_ = mg.read_state("o/r", 7)
    assert st_.failed == ["test"] and mg.judge(st_)[1].startswith(mg.RED_CHECKS)


def test_on_a_base_it_is_not_a_red_main(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh(_answers(
        ["test"], [_run("test", "success", id=1)],
        base_runs=[_run("test", "failure", id=9), _run("build", "failure", id=10)],
        notes={9: [BILLING], 10: [REAL]})))
    assert mg.read_state("o/r", 7).base_red == ["build"]


def test_a_refused_rerun_does_not_hide_the_real_failure_before_it(monkeypatch):
    monkeypatch.setattr(mg, "sh_strict", _gh(_answers(
        ["test"], [_run("test", "success", id=1)],
        base_runs=[_run("test", "failure", id=8, done="2026-11-01T00:00:00Z"),
                   _run("test", "failure", id=9, done="2026-11-02T00:00:00Z")],
        notes={8: [REAL], 9: [BILLING]})))
    assert mg.read_state("o/r", 7).base_red == ["test"]


OUTCOME = st.sampled_from(["success", "failed", "never started"])


@given(st.dictionaries(st.sampled_from(["test", "build", "lint", "typecheck"]), OUTCOME, min_size=1))
def test_green_means_every_required_check_ran_and_passed(outcomes):
    """Whatever mix of results a head carries: a job that never started is
    never counted as failed, and never lets the PR through."""
    runs, notes = [], {}
    for i, (name, outcome) in enumerate(sorted(outcomes.items()), start=1):
        runs.append(_run(name, "success" if outcome == "success" else "failure", id=i))
        notes[i] = [] if outcome == "success" else [BILLING if outcome == "never started" else REAL]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mg, "sh_strict", _gh(_answers(sorted(outcomes), runs, notes=notes)))
        st_ = mg.read_state("o/r", 7)
    want = lambda o: sorted(n for n, got in outcomes.items() if got == o)  # noqa: E731
    assert (sorted(st_.missing), sorted(st_.failed)) == (want("never started"), want("failed"))
    assert (mg.judge(st_)[0] is True) == (set(outcomes.values()) == {"success"})


def test_every_attempt_is_read_not_only_the_latest(monkeypatch):
    """GitHub lists only the latest attempt of each check by default, which
    would show a refused re-run and hide the real failure it re-ran."""
    seen = []
    monkeypatch.setattr(mg, "sh_strict", lambda *a: seen.append(a) or "[]")
    mg.check_runs("o/r", "base0")
    assert "filter=all" in seen[0][1]
