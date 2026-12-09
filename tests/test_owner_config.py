"""A registry entry belongs to one owner's repo, not to every repo of that
name. Two accounts in one fleet can each have a `ui`.

Pure: every GitHub read is a stand-in.
"""
import importlib.util
import pathlib

import pytest
from hypothesis import given, strategies as st

import classify_pr as cp
import merge_gate as mg
from conftest import NO_DIFF_REVIEW
from test_policy import _enum
from test_review import _owner_pr
from test_trust import _bot_pr, _gh, _merges, _repo, _run

OWNERS = ["me", "Org"]


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """repos.yml as the fleet writes it: bare keys, `owner:` where it is not
    the first owner."""
    pytest.importorskip("yaml")
    y = tmp_path / "repos.yml"
    y.write_text("defaults:\n  require_diff_review: false\n"
                 "repos:\n"
                 "  ui: { owner: Org, allow_reviewed: true, data_dir: [data] }\n"
                 "  blog: { allow_reviewed: true, data_dir: [data] }\n")
    monkeypatch.setenv("GATE_REPOS_YML", str(y))
    monkeypatch.setattr(cp, "OWNERS", OWNERS)
    return cp.load_gate_config()


def test_an_entry_reaches_only_the_owner_it_names(registry):
    theirs, mine = cp.gate_config(registry, "Org/ui"), cp.gate_config(registry, "me/ui")
    assert theirs["allow_reviewed"] is True and theirs["data_dir"] == ["data"]
    assert mine["allow_reviewed"] is False and mine["data_dir"] == []
    assert mine == cp.gate_config(registry, "me/never-listed")


def test_owner_names_match_whatever_their_case(registry):
    assert cp.gate_config(registry, "org/ui")["allow_reviewed"] is True
    assert cp.gate_config(registry, "ME/blog")["allow_reviewed"] is True


def test_an_entry_with_no_owner_is_the_first_owners(registry):
    assert cp.gate_config(registry, "me/blog")["allow_reviewed"] is True


def test_a_bare_name_another_owner_also_has_is_an_error_not_a_guess(registry):
    with pytest.raises(cp.AmbiguousRepo, match="blog.*owner: Org"):
        cp.gate_config(registry, "Org/blog")
    with pytest.raises(mg.ReadFailed, match="blog"):
        mg.RepoCache(registry).config("Org/blog")


def test_with_one_owner_no_bare_name_is_ambiguous(registry, monkeypatch):
    monkeypatch.setattr(cp, "OWNERS", ["me"])
    assert cp.gate_config(registry, "me/blog")["allow_reviewed"] is True


def test_an_owners_pr_queues_only_in_the_repo_that_opted_in(registry):
    def pr(repo):
        return dict(_owner_pr("me"), repository={"nameWithOwner": repo})
    assert mg.in_queue(pr("Org/ui"), registry) is True
    assert mg.in_queue(pr("me/ui"), registry) is False


def test_an_ambiguous_repo_gets_no_verdict_and_no_merge(registry, monkeypatch):
    """The owner's PR is queued so the sweep says why; a stranger's is not."""
    mine = dict(_owner_pr("me"), repository={"nameWithOwner": "Org/blog"})
    assert mg.in_queue(mine, registry) is True
    assert mg.in_queue(dict(mine, author={"login": "a-stranger"}), registry) is False

    writes = []
    monkeypatch.setattr(mg, "sh_strict", _gh(_repo(["ci"], [_run("ci", "success")])))
    monkeypatch.setattr(mg, "changed_paths", lambda *a: ["uv.lock"])
    monkeypatch.setattr(mg, "DRY_RUN", False)
    monkeypatch.setattr(mg, "sh", lambda *a: writes.append(a) or (0, "", ""))
    monkeypatch.setattr(mg, "load_gate_config", lambda: registry)
    monkeypatch.setattr(mg, "enumerate_open_prs",
                        lambda deadline=None, clock=None, workers=None: _enum([mine]))
    s = mg.sweep()
    assert _merges(writes) == []
    [(repo, _, why, _)] = s.failed
    assert repo == "Org/blog" and "owner: Org" in why


def _shape(monkeypatch, registry, repo):
    monkeypatch.setattr(mg, "sh_strict", _gh(_repo(["ci"], [_run("ci", "success")])))
    monkeypatch.setattr(mg, "changed_paths", lambda *a: ["data/feed.json"])
    return mg._read(_bot_pr(), repo, 7, mg.RepoCache(registry)).shape


def test_a_data_dir_opt_in_reaches_only_the_owner_it_names(registry, monkeypatch):
    assert _shape(monkeypatch, registry, "Org/ui") == "data-artifact-only"
    assert _shape(monkeypatch, registry, "me/ui") != "data-artifact-only"


# An entry: who it says it is for (or nothing), and whether it grants anything.
ENTRY = st.fixed_dictionaries({"allow_reviewed": st.booleans(),
                               "data_dir": st.lists(st.just("data"), max_size=1)},
                              optional={"owner": st.sampled_from(["me", "Org", "ORG", "else"])})


@given(ENTRY, st.sampled_from(["me", "Org"]))
def test_a_repo_is_never_granted_what_another_owners_entry_says(entry, owner):
    """Whatever `r`'s entry says: a repo reads it only if the entry is for
    its owner, and otherwise reads as unregistered or not at all."""
    registry = {"r": entry, **NO_DIFF_REVIEW}
    try:
        got = cp.gate_config(registry, f"{owner}/r")
    except cp.AmbiguousRepo:
        assert "owner" not in entry and owner != "me"
        return
    if entry.get("owner", "me").lower() == owner.lower():
        assert got == cp.gate_fields(entry, NO_DIFF_REVIEW[cp.FLEET])
    else:
        assert got == cp.gate_config(NO_DIFF_REVIEW, f"{owner}/r")


@pytest.fixture(autouse=True)
def _two_owners(monkeypatch):
    monkeypatch.setattr(cp, "OWNERS", OWNERS)


def _verify_gates():
    path = pathlib.Path(__file__).parent.parent / "verify-gates.py"
    spec = importlib.util.spec_from_file_location("verify_gates", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_verify_gates_refuses_a_bare_name_two_owners_have(monkeypatch):
    vg = _verify_gates()
    monkeypatch.setenv("GATE_OWNERS", ",".join(OWNERS))
    monkeypatch.setattr(vg, "gh", lambda *a: "x" if a[1].endswith("/ui") else None)
    with pytest.raises(SystemExit, match="me/ui.*Org/ui"):
        vg.split_repo("ui")
    assert vg.split_repo("Org/ui") == ("Org", "ui")
    monkeypatch.setattr(vg, "gh", lambda *a: "x" if a[1] == "repos/Org/voice" else None)
    assert vg.split_repo("voice") == ("Org", "voice")
