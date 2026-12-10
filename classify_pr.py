#!/usr/bin/env python3
"""Classify a PR by the shape of its diff — the shared core of Phases 2-4.

Classification is computed from the PR's ACTUAL changed file paths. Never from
its title, its branch name, or the loop that claims to have produced it: a loop
that mislabels its own output would otherwise talk its way past the gate.

The governing rule: if ANY changed path falls outside the matched shape's
patterns, the shape does not match and the PR is `mixed`. `mixed` always routes
to human review. There is no partial credit — a PR that adds a test AND edits
source is not "mostly tests".

Usage:
    GATE_OWNERS=you,your-org python3 classify_pr.py   # classify all open PRs
    python3 classify_pr.py --validate                  # self-tests + live fixtures
    python3 classify_pr.py --json                      # machine-readable output
"""

import fnmatch
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# Installed as a top-level module beside this one. Every gh call in the
# package goes through it, so an environment with no usable `gh` binary --
# a cloud runner, a container -- still gets a real answer instead of a
# sweep that silently examined nothing. See gh_transport.__doc__.
import gh_transport

# Every account the fleet owns code under, from GATE_OWNERS="user,org,...".
#
# A list, never a single string. The fleet this was built for spans a personal
# account AND an org, and a single owner string meant `gh repo list $OWNER`
# never returned the org's repos -- so they were not DECLINED by the merge
# policy, they were invisible to it, and the gate reported a drained queue
# that never included them. verify-gates.py had the identical bug against the
# identical org. Resolved at import so every script sees one list; consumers
# that need a non-empty fleet call require_owners() and fail loudly.
OWNERS = [o.strip() for o in os.environ.get("GATE_OWNERS", "").split(",")
          if o.strip()]


# How many GitHub reads run at once, from GATE_WORKERS (default 8).
#
# The sweep was serial: ~8 gh round-trips per PR, ~110 PRs, and on Windows
# every call spawns gh.exe. The 2026-10-06 22:17 run spent its whole 420s
# budget enumerating and judged nothing. Eight is well under GitHub's
# concurrency guidance for secondary rate limits; raise it with care.
def _workers_from_env():
    raw = os.environ.get("GATE_WORKERS", "").strip()
    try:
        return max(1, int(raw)) if raw else 8
    except ValueError:
        return 8


DEFAULT_WORKERS = _workers_from_env()


class Abandoned(Exception):
    """A read was given up on because the budget ran out. Its result is
    never consulted, so it is neither a verdict nor a failure to reach one.
    """


def bail_if(stop):
    """Raise Abandoned when `stop` (a threading.Event, or None) is set.

    Called between gh calls by work running ahead of the budget, so a read
    nobody will consult does not keep spending the supervisor's time.
    """
    if stop is not None and stop.is_set():
        raise Abandoned()


def require_owners():
    """The configured owners, or a clear exit -- never an empty sweep.

    An empty OWNERS would make all_repos() enumerate nothing and every
    report print a clean, complete-looking zero. That is the exact failure
    this codebase exists to prevent, so it is refused at the door.
    """
    if not OWNERS:
        raise SystemExit('set GATE_OWNERS="<user>[,<org>...]" -- the accounts '
                         "whose repos the gate should enumerate")
    return OWNERS

LOCKFILES = {
    "package-lock.json", "bun.lockb", "bun.lock", "yarn.lock",
    "pnpm-lock.yaml", "poetry.lock", "uv.lock", "Cargo.lock",
    "Gemfile.lock", "composer.lock", "go.sum",
}

TEST_GLOBS = [
    "*.test.*", "*.spec.*", "tests/*", "tests/**", "test/*", "test/**",
    "__tests__/*", "__tests__/**", "**/tests/**", "**/__tests__/**",
    "**/*.test.*", "**/*.spec.*", "test_*.py", "**/test_*.py",
    "*_test.py", "**/*_test.py", "conftest.py", "**/conftest.py",
    "e2e/**", "**/e2e/**", "cypress/**", "playwright/**",
]

# Content lives in a lot of shapes across this fleet; match the containers,
# not the extension, so a .mdx component in src/ is not mistaken for a post.
CONTENT_GLOBS = [
    "content/**", "**/content/**", "posts/**", "**/posts/**",
    "_posts/**", "**/_posts/**", "blog/**", "**/blog/**",
    "src/content/**", "app/blog/**", "data/posts/**",
]

CI_GLOBS = [".github/workflows/*", ".github/workflows/**"]

# ci-fix is DEFAULT DENY. A diff only qualifies if it matches one of these
# explicitly reviewed, known-safe repair patterns. Adding to this list is a
# deliberate act, never an inference.
CI_FIX_WHITELIST = [
    r"actions/(checkout|setup-node|setup-python|cache|upload-artifact|download-artifact)@v?\d+",
    r"astral-sh/setup-uv@v?\d+",
]

# Dependency manifests — the file a human edits to declare a dependency, as
# opposed to the lockfile a tool regenerates from it. The distinction is why a
# package.json+lockfile bump is not `lockfile-only`: one of those two files is
# a real decision.
MANIFESTS = {
    "package.json", "pyproject.toml", "setup.py", "setup.cfg",
    "go.mod", "Cargo.toml", "Gemfile", "composer.json",
    "build.gradle", "build.gradle.kts", "pom.xml", "pubspec.yaml",
}

ALLOWLIST = {"lockfile-only", "tests-only", "data-artifact-only", "ci-fix",
             "dependency-bump"}

# ---------------------------------------------------------------------------
# Dependency-bump policy. These three constants ARE the policy; everything
# below them is mechanism. Changing what auto-merges should be a one-line
# edit here, not a hunt through the parser.
# ---------------------------------------------------------------------------

# Which version deltas may auto-merge. Majors carry breaking changes by
# definition, and several gates in this fleet are lint-only — green there does
# not mean "still works".
AUTO_MERGE_BUMP_KINDS = {"patch", "minor"}

# Under semver, 0.x has no stability guarantee: 0.27 -> 0.41 may break exactly
# as hard as 1.0 -> 2.0. Treating a 0.x minor as major is the strict reading,
# and it is the right default when the gate downstream may be a linter.
ZERO_MAJOR_MINOR_IS_BREAKING = True

# SHA-pinned action bumps (github/codeql-action from c3400c2f… to c4dd10e4…)
# carry NO version information whatsoever — there is nothing to compare, so
# "is this patch or minor?" is unanswerable rather than false. Unanswerable
# routes to a human. Set to True to trust SHA bumps of already-pinned actions.
TRUST_SHA_PINNED_ACTION_BUMPS = False


def _match(path, globs):
    return any(fnmatch.fnmatch(path, g) for g in globs)


def is_lockfile(p):
    """A tool-REGENERATED resolution artifact, not a human declaration.

    requirements*.txt used to be counted here and is not one. It is where a
    Python dependency is DECLARED, so treating it as a lockfile let every
    Python bump skip the version rule: pytest 7.4.4 -> 9.1.1, mypy 1.8 -> 2.2,
    kafka-python 2.0.2 -> 3.0.8 and cryptography 48 -> 50 all classified as
    `lockfile-only` and were eligible to auto-merge with no version check at
    all. It now lives in MANIFESTS, so patch/minor still merge and majors
    route to a human — the same rule every other ecosystem gets.
    """
    return p.rsplit("/", 1)[-1] in LOCKFILES


def is_test(p):
    return _match(p, TEST_GLOBS)


def is_content(p):
    return _match(p, CONTENT_GLOBS)


def is_ci(p):
    return _match(p, CI_GLOBS)


def is_manifest(p):
    base = p.rsplit("/", 1)[-1]
    if base in MANIFESTS or fnmatch.fnmatch(base, "requirements*.txt"):
        return True
    # requirements/base.txt, requirements/dev.txt: the pip-tools layout keeps
    # the manifests in a directory, so the basename alone never matches. It
    # failed closed (`mixed`, a human), but the comment above this line had
    # promised the layout was covered for weeks while it was not.
    return fnmatch.fnmatch(p, "requirements/*.txt") or \
        fnmatch.fnmatch(p, "*/requirements/*.txt")


# Dependabot states every version delta in the PR body, in one of three
# formats. Parsing the BODY rather than the title matters: a title like
# "bump the development-dependencies group across 1 directory with 21 updates"
# names no versions at all, while its body tabulates all 21 — including the
# two majors (jest-dom 6->7, jsdom 28->30) that must block the whole group.
_RE_TABLE_ROW = re.compile(
    r'^\|\s*\[?([^\]|]+?)\]?(?:\([^)]*\))?\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|',
    re.M)
_RE_FROM_TO = re.compile(
    r'(?:Bumps|Updates)\s+\[?`?([^\s`\]]+)`?\]?(?:\([^)]*\))?\s+'
    # Greedy, then strip the sentence-ending period in code. A lazy match here
    # read "from 3.1.2 to 3.1.5." as a bump to version "3" — the `.` of the
    # sentence terminated the capture — turning a patch into a fake minor.
    r'from\s+([^\s,;]+?)\s+to\s+(\S+)', re.I)
# Renovate puts both versions in ONE cell, behind whatever columns its config
# adds (Type, Update, Age): | [pkg](url) | ... | `1.2.3` → `1.3.0` | ... |,
# the pair sometimes wrapped in a diff link. Older releases wrote `->`.
_RE_RENOVATE_ROW = re.compile(
    r'^\|\s*\[?([^\]|\s]+)[^|\n]*\|'
    r'.*?`([^`\n]+)`\s*(?:→|->)\s*`([^`\n]+)`', re.M)
# Titles must keep commas: pip ranges look like "from <8.0.0,>=7.4.4 to >=9",
# and splitting on the comma silently loses the constraint.
_RE_TITLE_FROM_TO = re.compile(r'\bfrom\s+(\S+)\s+to\s+(\S+)', re.I)
_RE_SHA = re.compile(r'^[0-9a-f]{7,40}$', re.I)


def parse_bump_deltas(title="", body=""):
    """Every (name, old, new) version pair a dependabot or Renovate PR declares.

    Returns [] when the PR is not a dependency bump at all.
    """
    out = []
    for m in _RE_TABLE_ROW.finditer(body or ""):
        name, old, new = (x.strip() for x in m.groups())
        # Skip the markdown header separator row (| --- | --- | --- |).
        if set(old) <= set("- ") or set(new) <= set("- "):
            continue
        out.append((name, old, new))
    for m in _RE_FROM_TO.finditer(body or ""):
        out.append(tuple(x.strip().rstrip(".") for x in m.groups()))
    for m in _RE_RENOVATE_ROW.finditer(body or ""):
        out.append(tuple(x.strip() for x in m.groups()))
    if not out:
        m = _RE_TITLE_FROM_TO.search(title or "")
        if m:
            out.append(("", m.group(1).strip(), m.group(2).strip()))
    # Dedupe while preserving order; group bodies repeat a package in both the
    # summary table and its per-package "Updates x from a to b" line.
    seen, uniq = set(), []
    for row in out:
        if row[1:] not in seen:
            seen.add(row[1:])
            uniq.append(row)
    return uniq


def _semver(s):
    """Leading numeric version triple, or None if there isn't one.

    Tolerates `v7`, `7`, `7.0`, `1.2.3-rc1`, `^1.2.3`, `~1.2.3`. Returns None
    for a git SHA or a version RANGE.

    Ranges must not be coerced. `<8.0.0,>=7.4.4` would otherwise read as
    8.0.0, so "Update pytest requirement from <8.0.0,>=7.4.4 to >=9" would be
    scored as a confident 8->9 major when what actually changed is a
    constraint, not a pin. Scoring a constraint change as a version delta is
    a guess wearing a number. The one range shape with an unambiguous number
    in it -- a lone lower bound -- is handled by _floor(), not here.
    """
    s = (s or "").strip()
    if re.search(r'[<>,|*\s]', s):
        return None
    m = re.match(r'^[\^~=v]*(\d+)(?:\.(\d+))?(?:\.(\d+))?', s)
    if not m:
        return None
    return tuple(int(x) if x else 0 for x in m.groups())


# Exactly one lower bound and nothing else: `>=1.2.3`. A ceiling (`<8`), a
# compound (`>=7.4.4,<8`) or an exclusion (`!=1.5`) does not match.
_RE_FLOOR = re.compile(r'^>=\s*([^\s<>=!,|*]+)$')


def _floor(s):
    """The version a spec demands at minimum, or None if that is not knowable.

    Dependabot's pip "requirement" PRs -- `update python-dotenv requirement
    from >=1.2.2 to >=1.2.3` -- move a manifest's lower bound, not a pin.
    Their body names no versions at all ("Updates the requirements on [pkg]
    to permit the latest version"), so the title's bounds are the only delta
    there is, and a lone `>=X` has exactly one number in it: the floor the
    manifest will now demand. Comparing floors is not the range-coercion
    guess that _semver() refuses -- `>=1.2.2` to `>=1.2.3` cannot mean
    anything other than "1.2.3 is now the minimum".

    Anything with a second constraint stays None: `<8.0.0,>=7.4.4` to `>=9`
    also drops a ceiling, and what the resolver may now pick is unbounded
    above, which no single number describes.
    """
    m = _RE_FLOOR.match((s or "").strip())
    return _semver(m.group(1)) if m else _semver(s)


# A fully bounded range: a floor AND a ceiling, nothing else. `>=2.1.0,<3.0.0`
# in either order. An exclusion (`!=1.5`) or a wildcard does not match.
_RE_BOUNDED = re.compile(
    r'^(?:>=\s*(?P<lo1>[^\s<>=!,|*]+)\s*,\s*<\s*(?P<hi1>[^\s<>=!,|*]+)'
    r'|<\s*(?P<hi2>[^\s<>=!,|*]+)\s*,\s*>=\s*(?P<lo2>[^\s<>=!,|*]+))$')


def _bounded(s):
    """(floor, ceiling) when a spec pins both ends, else None.

    `_floor()` refuses anything with a second constraint, and is right to for
    the case it describes: `<8.0.0,>=7.4.4` to `>=9` drops the ceiling, so
    what the resolver may now pick is unbounded above and no single number
    describes it.

    But two-sided TO two-sided is not that case. `>=2.1.0,<3.0.0` to
    `>=2.14.2,<3.0.0` is fully described at both ends: the floor moved a
    minor, the ceiling did not move at all, and nothing was opened up. Reading
    it is not the range-coercion guess `_semver()` refuses -- both numbers are
    stated.

    Measured on the fleet that produced this rule: of 10 such PRs open in one
    repo, 4 were a floor moving within an unchanged major (sqlalchemy
    2.0.25->2.0.51, pydantic 2.5.3->2.13.4) and were being refused as
    `unknown` -- not by policy, but because nothing could read them.
    """
    m = _RE_BOUNDED.match((s or "").strip())
    if not m:
        return None
    lo = _semver(m.group("lo1") or m.group("lo2"))
    hi = _semver(m.group("hi1") or m.group("hi2"))
    return (lo, hi) if lo and hi else None


def delta_kind(old, new):
    """Severity of a single version delta: patch | minor | major | unknown."""
    if _RE_SHA.match(old or "") and _RE_SHA.match(new or ""):
        return "sha"

    # Both ends pinned on both sides: judge the floor and the ceiling, take
    # the worse. Raising a ceiling across a major admits a major the manifest
    # previously excluded, which is exactly as risky as moving a pin there.
    ob, nb = _bounded(old), _bounded(new)
    if ob and nb:
        return max((_triple_kind(ob[0], nb[0]), _triple_kind(ob[1], nb[1])),
                   key=lambda k: _SEVERITY[k])

    a, b = _floor(old), _floor(new)
    if a is None or b is None:
        return "unknown"
    return _triple_kind(a, b)


def _triple_kind(a, b):
    """Severity between two version triples."""
    if a is None or b is None:
        return "unknown"
    if a[0] != b[0]:
        return "major"
    # 0.x: the minor position carries the breaking changes.
    if a[0] == 0 and ZERO_MAJOR_MINOR_IS_BREAKING and a[1] != b[1]:
        return "major"
    if a[1] != b[1]:
        return "minor"
    if a[2] != b[2]:
        return "patch"
    return "patch"


_SEVERITY = {"patch": 0, "minor": 1, "sha": 2, "unknown": 3, "major": 4}


def bump_kind(title="", body=""):
    """Worst-case severity across every delta in the PR, or None if not a bump.

    A group bump is exactly as risky as the riskiest package inside it, so the
    maximum — never the average and never the first — is the honest answer.
    """
    deltas = parse_bump_deltas(title, body)
    if not deltas:
        return None
    kinds = [delta_kind(o, n) for _, o, n in deltas]
    if TRUST_SHA_PINNED_ACTION_BUMPS:
        kinds = ["patch" if k == "sha" else k for k in kinds]
    return max(kinds, key=lambda k: _SEVERITY[k])


def promote_candidate(shape, title="", body="", diff_text=None):
    """Resolve a `*-candidate` shape into its final, allowlist-eligible name.

    classify() is a pure function of file paths, so it can only ever say
    "these paths COULD be a safe shape". Deciding whether they actually are
    needs the PR's version metadata, which is why the candidate shapes exist.

    This step was missing entirely: `ci-fix` sat in ALLOWLIST while classify()
    only ever returned `ci-fix-candidate`, and ci_fix_allowed() — the function
    that bridges them — had no callers anywhere in the repo. The whitelist
    documented in DECISIONS.md had therefore never let a single PR through.
    """
    kind = bump_kind(title, body)

    # A lockfile-only diff still ships a version change. One PR touched
    # nothing but uv.lock -- so `lockfile-only` is the honest shape -- while
    # moving cryptography from 48.0.1 to 50.0.0, and it armed for auto-merge
    # with the version rule never consulted. Whether the manifest changed
    # describes how the range was WRITTEN, not how far the code MOVED.
    #
    # Only demote when there is metadata to demote on: a loop-produced
    # "chore: refresh lockfile" carries no from/to at all, so bump_kind() is
    # None and its long-standing behaviour is untouched.
    if shape == "lockfile-only":
        if kind is not None and kind not in AUTO_MERGE_BUMP_KINDS:
            return "mixed"
        return shape

    if shape not in ("dependency-bump-candidate", "ci-fix-candidate"):
        return shape

    if kind is not None:
        return "dependency-bump" if kind in AUTO_MERGE_BUMP_KINDS else "mixed"

    # No bump metadata: not dependabot's work. A hand-written CI repair can
    # still qualify via the explicitly reviewed action whitelist, which stays
    # default-deny — a diff we cannot read never qualifies.
    if shape == "ci-fix-candidate" and diff_text and ci_fix_allowed(diff_text):
        return "ci-fix"
    return "mixed"


def classify(paths, data_dirs=None):
    """Return the diff shape for a list of changed paths.

    data_dirs: paths a repo has explicitly opted into via repos.yml `data_dir`.
    Absence means DENY — an unset field can never yield data-artifact-only.
    """
    # None is "the API could not be read", NOT "the diff is empty". Keep them
    # distinct all the way through so an unreachable repo can never present as
    # a clean shape. Neither value is on the allowlist, so both route to human
    # review — but only one of them is a fact about the PR.
    if paths is None:
        return "unreadable"

    paths = [p for p in paths if p]
    if not paths:
        return "empty"

    # Shape uses the same strict all-paths rule as every other shape, so a
    # 197-file hardening PR that happens to touch one post is `mixed`, not
    # `content`. The safety property does NOT live here — it lives in
    # content_veto(), which blocks auto-merge on ANY content path regardless
    # of shape. Keeping the two separate means the dashboard can label a PR
    # honestly without weakening the gate.
    if all(is_content(p) for p in paths):
        return "content"

    if all(is_lockfile(p) for p in paths):
        return "lockfile-only"

    if all(is_test(p) for p in paths):
        return "tests-only"

    if data_dirs:
        dd = [d.rstrip("/") for d in data_dirs]
        if all(any(p == d or p.startswith(d + "/") for d in dd) for p in paths):
            return "data-artifact-only"

    if all(is_ci(p) for p in paths):
        return "ci-fix-candidate"  # promote_candidate() judges the versions

    # Manifest + its lockfile. Deliberately BELOW lockfile-only, so a pure
    # lockfile diff keeps its existing (already-approved) shape and is not
    # newly subjected to the version rule. This branch is only reached when a
    # manifest is genuinely part of the diff — i.e. a declared dependency
    # changed, not just a transitive one.
    if all(is_manifest(p) or is_lockfile(p) for p in paths):
        return "dependency-bump-candidate"  # promote_candidate() judges it

    return "mixed"


def content_veto(paths):
    """True if ANY changed path is editorial content.

    Independent of shape, and absolute: content is a human judgement call, so
    it never auto-merges no matter how clean the rest of the diff looks. This
    is what stops a mostly-tests PR from sneaking a blog post past the gate.

    An unreadable diff (None) vetoes: "I could not check for content" must
    never resolve to "there is no content".
    """
    if paths is None:
        return True
    return any(is_content(p) for p in paths)


def auto_mergeable(shape, paths):
    return shape in ALLOWLIST and not content_veto(paths)


def ci_fix_allowed(diff_text):
    """A ci-fix-candidate only becomes ci-fix if its diff matches the whitelist."""
    added = [ln for ln in diff_text.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    if not added:
        return False
    return all(
        any(re.search(pat, line) for pat in CI_FIX_WHITELIST)
        for line in added
    )


# ---------------------------------------------------------------------------
# tests-only merges brand-new test files, and nothing else.
#
# Every path being a test file says nothing about what the diff does to the
# tests. Deleting a failing test, marking it skipped, focusing a suite with
# `.only`, an early `return` in a test body, a duplicate name that shadows a
# test, `__test__ = False`, an aliased mark -- each makes the required check
# greener while proving less, and a denylist of idioms can never be complete.
# So the rule is structural: a tests-only PR auto-merges only when every file
# is NEW (status `added`), is a test path, is not test harness or config, and
# does not share a name with anything already in the repo. Any change to an
# existing test routes to a human. The marker scan below is a second line of
# defence on the new files, not the rule.
# ---------------------------------------------------------------------------

# Added lines matching any of these switch a test off (or switch every other
# test off). Named, so the reason says which rule fired. Deliberately broad:
# a false positive costs a review, a false negative costs a test.
TEST_DISABLERS = [
    # Any `.skip` / `.xfail` / `.only` / `.todo` attribute, called or not:
    # pytest.mark.skip, mark.skip, an aliased `m.skip`, it.skip, describe.only.
    (".skip/.xfail/.only/.todo attribute", r"\.(skip|skipif|xfail|only|todo)\b"),
    ("pytestmark", r"\bpytestmark\b"),
    ("__test__ =", r"\b__test__\s*="),
    ("SkipTest", r"\bSkipTest\b"),
    ("xfail", r"\bxfail\b"),
    ("pytest.skip/importorskip", r"\bpytest\.(skip|importorskip)\b"),
    ("unittest skip decorator", r"@(skip|skipIf|skipUnless|expectedFailure)\b"
                                r"|\bunittest\.(skip|skipIf|skipUnless|expectedFailure)\b"
                                r"|\bskipTest\b"),
    ("import of a skip helper", r"\bimport\b.*\b(skip|skipif|skipIf|skipUnless|"
                                r"expectedFailure|xfail|SkipTest|mark)\b"),
    ("xit/xdescribe/fit/fdescribe", r"\b(x|f)(it|describe|test)\s*\("),
    ("t.Skip(", r"\bt\.Skip(Now|f)?\s*\("),
    ("#[ignore]", r"#\[ignore\]"),
    # Ending the process early makes a runner report success having run
    # nothing: `os._exit(0)` at import time kills pytest with exit status 0.
    ("process exit", r"\b(os\._exit|sys\.exit|pytest\.exit|process\.exit|"
                     r"process\.kill|os\.Exit|runtime\.Goexit)\b"
                     r"|^\s*(exit|quit)\s*\(|\bfunc\s+TestMain\b"),
    ("sys.modules / builtins patching", r"\bsys\.modules\b|\bbuiltins\.\w+\s*="),
]

# What a test RUN is configured by. A new file here changes what runs, not
# just what is tested: conftest.py fixtures apply to every test below them.
_HARNESS_DIRS = {"e2e", "playwright", "cypress"}
_HARNESS_FILES = [
    r"^conftest\.py$", r"^\.?pytest\.(ini|toml)$", r"^tox\.ini$", r"^setup\.cfg$",
    r"^pyproject\.toml$", r"^\.coveragerc$", r"^__init__\.py$",
    r"^package\.json$", r"^tsconfig(\.[\w-]+)?\.json$",
    r"^babel\.config\.\w+$", r"^\.babelrc(\.\w+)?$", r"^\.env(\..*)?$",
    r"^playwright\.config\.\w+$", r"^cypress\.config\.\w+$", r"^cypress\.json$",
    r"^jest\.config\.\w+$", r"^jest\.setup\.\w+$", r"^vitest\.config\.\w+$",
    r"^vitest\.workspace\.\w+$", r"^vitest\.setup\.\w+$", r"^setupTests\.\w+$",
    r"^karma\.conf\.\w+$", r"^\.mocharc(\.\w+)?$",
]

# The only new files a tests-only PR may add: modules a test runner collects
# and executes as tests. Helpers, fixtures data, configs, dotfiles and
# __init__.py change what runs without being tests themselves.
_TEST_MODULE_NAMES = [
    r"^test_[\w-]+\.py$", r"^[\w-]+_test\.py$",
    r"^[\w.-]+\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs|mts|cts)$",
    r"^[\w-]+_test\.go$", r"^[\w-]+_spec\.rb$",
]


def is_test_module(path):
    """A file a test runner collects as tests (by its name), not a helper."""
    base = (path or "").rsplit("/", 1)[-1]
    return any(re.match(p, base) for p in _TEST_MODULE_NAMES)


_RE_PY_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
# A JS/TS test case: `it(`, `test(`, `it.each(`. `describe(` is a group, not a case.
_RE_JS_TEST_CASE = re.compile(r"^\s*(?:it|test)(?:\.each\b[^(]*\([^)]*\))?\s*\(")
_JS_TEST_EXT = re.compile(r"\.(js|jsx|ts|tsx|mjs|cjs|mts|cts)$")


def count_new_tests(files):
    """How many test cases the added lines define, or None when that cannot
    be counted for every file: a language not read here, or a file in which
    no test is found. A lower bound -- parametrised cases add more at run
    time -- so a count that the CI-reported delta must reach is never too
    strict for an honest PR."""
    total = 0
    for f in files or []:
        name = f.get("filename") or ""
        if name.endswith(".py"):
            pat = _RE_PY_TEST_DEF
        elif _JS_TEST_EXT.search(name):
            pat = _RE_JS_TEST_CASE
        else:
            return None
        n = sum(1 for line in (f.get("patch") or "").splitlines()
                if line.startswith("+") and pat.match(line[1:]))
        if n == 0:
            return None
        total += n
    return total or None


def is_test_harness(path):
    """conftest.py, test-runner config, or anything in e2e/Playwright/Cypress."""
    parts = (path or "").split("/")
    base = parts[-1]
    return (any(re.match(p, base) for p in _HARNESS_FILES)
            or any(seg in _HARNESS_DIRS for seg in parts[:-1]))


def tests_only_veto(files, existing_paths=()):
    """Why a `tests-only` diff must not auto-merge, or None.

    `files` is the compare API's file list for the exact commit range being
    merged: dicts with filename, status, patch and (for renames)
    previous_filename. `existing_paths` is every path in the base tree; None
    means it could not be listed. Either being None vetoes: "I could not
    check" never resolves to "there is nothing there". Reasons name the
    file and the rule.
    """
    if files is None:
        return "could not read the diff to check test content"
    if not files:
        return "the diff lists no files"
    if existing_paths is None:
        return "could not list the base tree to check new test names for collisions"

    def key(p):
        return p.rsplit("/", 1)[-1].lower()
    existing = {}
    for p in existing_paths:
        existing.setdefault(key(p), p)
    new_names = {}

    for f in files:
        name = f.get("filename") or ""
        status = f.get("status") or ""
        for p in (name, f.get("previous_filename")):
            if p and is_test_harness(p):
                return f"touches test harness/config: {p}"
        if status != "added":
            was = f.get("previous_filename")
            return (f"{status or 'changed'} existing test file "
                    f"{(was + ' -> ') if was else ''}{name}: only brand-new test "
                    "files auto-merge")
        if not is_test(name):
            return f"{name} is not a test path"
        if not is_test_module(name):
            return (f"{name} is not a test module (only files named like "
                    "test_*.py, *_test.py, *.test.ts, *.spec.js, *_test.go auto-merge)")
        # A new test module named like an existing file can shadow it (pytest
        # rootdir-less imports, jest haste maps), and two new ones can shadow
        # each other.
        clash = existing.get(key(name)) or new_names.get(key(name))
        if clash:
            return f"new test file {name} shares its name with {clash}"
        new_names[key(name)] = name
        patch = f.get("patch")
        if patch is None:
            return f"no readable patch for {name} (binary or too large to judge)"
        defs = {}
        for line in patch.splitlines():
            if line.startswith("-") and line[1:].strip():
                # An `added` file has no removals; one that does is not new.
                return f"{name} is listed as added but its patch removes lines"
            if not line.startswith("+"):
                continue
            body = line[1:]
            for label, pat in TEST_DISABLERS:
                if re.search(pat, body):
                    return (f"adds a test-disabling marker ({label}) in {name}: "
                            f"{body.strip()[:80]}")
            m = _RE_PY_TEST_DEF.match(body)
            if m:
                if m.group(1) in defs:
                    return (f"defines {m.group(1)} twice in {name}; the second "
                            "shadows the first")
                defs[m.group(1)] = True
    return None


def gh_json(*args):
    r = _run_gh(["gh", *args])
    if r.returncode != 0:
        return None
    return json.loads(r.stdout) if r.stdout.strip() else None


def repos_yml_path():
    """Where the operator's repos.yml lives.

    This used to be `<this file>/../repos.yml`, which is right for a script
    sitting in a control plane's `scripts/` directory and meaningless for an
    installed package: site-packages/../repos.yml does not exist and never
    will. The failure was quiet in the direction that matters --
    load_data_dirs() swallows a missing file and returns {}, so every
    `data_dir` opt-in would silently stop counting and `data-artifact-only`
    would stop matching, with no error anywhere.

    So: explicit via GATE_REPOS_YML, else `repos.yml` in the working
    directory, which is the control-plane checkout the gate is run from.
    Resolved per call, not once at import, so a caller can set it late.
    """
    return os.environ.get("GATE_REPOS_YML") or os.path.join(os.getcwd(),
                                                            "repos.yml")


# Back-compat name; prefer repos_yml_path(), which honours a late
# GATE_REPOS_YML. Kept because it reads clearly in error messages.
REPOS_YML = repos_yml_path()


def _repos_doc(path=None):
    """repos.yml as parsed YAML. Raises as parse_repos_yml documents."""
    try:
        import yaml
    except ImportError:
        raise SystemExit("repos.yml needs PyYAML to parse: pip install pyyaml")
    with open(path or repos_yml_path()) as f:
        return yaml.safe_load(f) or {}


def _fleet_defaults(doc):
    """The one gate field `defaults:` may set for every repo, if it does."""
    d = doc.get("defaults")
    return ({"require_diff_review": d["require_diff_review"]}
            if isinstance(d, dict) and "require_diff_review" in d else {})


# The registry key holding the fleet's defaults. Not a possible repo name.
FLEET = "*"


def gate_fields(body, defaults=None):
    """One repo's gate settings from its repos.yml entry (see load_gate_config).

    The one place an absent or malformed field takes its value, and a repo
    with no entry is the same call with an empty `body`: being left out of
    the registry never reads differently from being listed with nothing set.

    A field that lets more merge is granted only by the entry itself: a
    literal `true`, a list of names, a workflow path. The diff review is owed
    unless the entry, or else the fleet's `defaults:`, says a literal
    `false`. The rest (a pause, a cap, verify evidence) are brakes an entry
    may add, and absent adds none.
    """
    body, defaults = body or {}, defaults or {}
    return {
        "data_dir": list(body.get("data_dir") or []),
        "may_skip": list(body.get("may_skip") or []),
        "correctness_checks": list(body.get("correctness_checks") or []),
        "merge_gate_max_per_day": body.get("merge_gate_max_per_day"),
        "max_fix_attempts": body.get("max_fix_attempts"),
        "merge_gate_paused": bool(body.get("merge_gate_paused", False)),
        "merge_gate_ack_reverts": [str(s) for s in
                                   body.get("merge_gate_ack_reverts") or []],
        "allow_tests_only": body.get("allow_tests_only") is True,
        "require_verify_evidence": body.get("require_verify_evidence") is True,
        "gate_required_checks": list(body.get("gate_required_checks") or []),
        "allow_reviewed": body.get("allow_reviewed") is True,
        "allow_reviewed_content": body.get("allow_reviewed_content") is True,
        "require_diff_review": body.get(
            "require_diff_review", defaults.get("require_diff_review")) is not False,
        "native_auto_merge": body.get("native_auto_merge") is True,
        # The one workflow whose runs may supply a verify-report, by path
        # (".github/workflows/ci.yml"). Absent: no evidence, ever.
        "verify_workflow": (body.get("verify_workflow")
                            if isinstance(body.get("verify_workflow"), str)
                            else None),
    }


class AmbiguousRepo(Exception):
    """A registry entry that does not say which owner's repo it is for."""


def gate_config(registry, repo):
    """The gate's settings for `owner/name`, given load_gate_config()'s registry.

    The registry is keyed by bare name, and two owners can each have a repo
    of one name. An entry is for the owner its `owner:` names. One without
    `owner:` is the first configured owner's, as it is wherever the registry
    is turned into repo names; asked about the same name under another
    owner, it cannot say which repo it meant, and that raises.
    """
    owner, _, name = repo.rpartition("/")
    entry = registry.get(name) or {}
    claimed = entry.get("owner")
    if claimed is None:
        if name in registry and len(OWNERS) > 1 and owner.lower() != OWNERS[0].lower():
            raise AmbiguousRepo(
                f"repos.yml entry `{name}` has no `owner:` and {repo} is not "
                f"{OWNERS[0]}'s: add `owner: {owner}` if it is for this repo, "
                f"`owner: {OWNERS[0]}` if it is not")
    elif str(claimed).lower() != owner.lower():
        entry = {}
    return gate_fields(entry, registry.get(FLEET))


def parse_repos_yml(path=None):
    """repos.yml's `repos:` block as {key: {loops, paused, base, status, data_dir}}.

    A real YAML load, not a regex sweep. The regex version this replaces was
    correct on the file as written and silently wrong on the file as edited:
    re-indenting to four spaces, or writing one entry block-style instead of
    as a flow mapping, dropped entries with no error at all -- and a dropped
    entry for an archived repo is invisible to every consumer, because it
    appears in neither the drift list nor the coverage list. The audit exited
    0 reporting "no drift" on a parse that had found nothing.

    safe_load never writes, so the comments carrying this file's audit
    history (which base_branch was dropped, which PR it stranded) are
    untouched -- that was the stated reason for hand-parsing, and it was
    wrong.

    Raises SystemExit if PyYAML is absent: a caller asking what repos.yml
    says must never receive a guess. load_data_dirs() below deliberately
    softens that for consumers who only want an optional enrichment.
    """
    doc = _repos_doc(path)
    defaults = _fleet_defaults(doc)
    out = {}
    for key, body in (doc.get("repos") or {}).items():
        body = body or {}
        out[key] = {
            "loops": list(body.get("loops") or []),
            "paused": bool(body.get("paused", False)),
            "base": body.get("base_branch"),
            "status": body.get("status", "?"),
            # Which account owns this repo (one fleet can span a personal
            # account and an org with overlapping repo names). None when the
            # operator did not say: the first configured owner's, and
            # gate_config() refuses to stretch it to another's.
            "owner": body.get("owner"),
            **gate_fields(body, defaults),
        }
    return out


def load_data_dirs():
    """Optional `data_dir` declarations, {repo: [dirs]}.

    Forgiving on purpose, unlike parse_repos_yml: this only enriches the
    `data-artifact-only` shape check, so a missing file or missing PyYAML
    should degrade to "no data dirs declared" rather than halt a merge sweep.

    Keyed by bare name, so it cannot tell two owners' repos apart. The gate
    itself reads `data_dir` through gate_config(), which can.
    """
    try:
        return {k: e["data_dir"] for k, e in parse_repos_yml().items()
                if e["data_dir"]}
    except (OSError, SystemExit):
        return {}


def load_gate_config():
    """The gate's registry: {bare repo name: {field: value, "owner": ...}},
    plus the fleet's defaults under FLEET. Read one repo's settings with
    gate_config(), never by key: it matches the owner too, and also answers
    for a repo the registry does not list.

      data_dir                paths the repo regenerates (scraper output,
                              rendered data). A PR touching nothing else is
                              `data-artifact-only`. Absent: no PR is.

      may_skip                required check names that may pass as `skipped`
                              (a path-filtered job). Absent: a skipped
                              required check is NOT green.
      correctness_checks      check names a human asserts ARE correctness
                              gates when their names do not say so -- the same
                              field the control plane's is_correctness_check
                              reads.
      merge_gate_max_per_day  overrides MERGE_GATE_MAX_PER_DAY for this repo.
      max_fix_attempts        overrides MERGE_GATE_MAX_FIX_ATTEMPTS: how many
                              distinct heads of one PR may have red required
                              checks before its verdict says FIX CAP and the
                              auto-fixers leave it to a human.
      merge_gate_paused       true: hold every gate merge in this repo.
      allow_tests_only        true: tests-only PRs may auto-merge (still only
                              brand-new test modules). Absent: they route to
                              review. Set it once CI uploads a verify-report
                              artifact: a tests-only merge needs one for both
                              the head and the base (merge_gate.verify_report).
      require_verify_evidence true: EVERY shape the gate merges here needs a
                              verify-report at head and base, with no failed
                              test at head and no stage missing from it.
      verify_workflow         the workflow path (".github/workflows/ci.yml")
                              whose runs alone may supply a verify-report: a
                              successful pull_request run for a head, a
                              successful push run of the base branch for a
                              base. Absent: no evidence, so both flags above
                              route everything they cover.
      gate_required_checks    check-run names the gate requires on a base
                              GitHub reports no required checks for (a private
                              repo on a free plan cannot have any). One still
                              has to be a correctness check. GitHub's own list
                              wins where it exists.
      allow_reviewed          true: a PR whose shape is not on the allowlist
                              may merge once a reviewer has posted a
                              `merge-gate/review` commit status of `success`
                              on the exact head the gate judges. Every other
                              rule still applies. Absent: it routes to a human.
      allow_reviewed_content  true: the same for a PR the content veto stops.
                              Only read where allow_reviewed is also true.
      require_diff_review     a PR merging on its allowlisted shape also needs
                              a `merge-gate/diff-review` commit status of
                              `success` on the exact head. Never satisfies the
                              reviewed path. Owed unless the repo says a
                              literal `false`, or it says nothing and the
                              registry's top-level `defaults:` says `false`.
      native_auto_merge       true: GitHub's own auto-merge is the merge step
                              here. The gate leaves its two review contexts
                              out of the checks it grades, arms the judged
                              head where it would have merged, and removes a
                              standing arm only for a reason it prints (see
                              merge_gate._decide). Needs `merge-gate/review`
                              among the base's required status checks.
                              Absent: the same holds wherever the base's
                              protection requires `merge-gate/review`;
                              elsewhere the gate merges and retires every arm.
      merge_gate_ack_reverts  revert commit SHAs a human has looked at. A
                              pause raised by a detected revert clears only
                              when its SHA is listed here.

    Forgiving in the same way as load_data_dirs: a missing file or missing
    PyYAML yields {}, which gate_config() reads as no repo having an entry.
    That grants nothing and owes the diff review, so degrading cannot loosen
    the gate.
    """
    try:
        doc = _repos_doc()
    except (OSError, SystemExit):
        return {}
    defaults = _fleet_defaults(doc)
    return {**{k: dict(gate_fields(body, defaults), owner=(body or {}).get("owner"))
               for k, body in (doc.get("repos") or {}).items()},
            FLEET: defaults}


# ---------------------------------------------------------------------------
# Which check names count as a gate on the code still working.
#
# Kept in step with the control plane's `_fleet.is_correctness_check` (same
# lists, same `declared` override). It is re-implemented here rather than
# imported because the import would run the wrong way: `_fleet` imports this
# module at load time, sets GATE_OWNERS and exits if it is unhappy, and does
# not exist at all where the package runs standalone. The control plane can
# import this one instead and keep a single definition.
# ---------------------------------------------------------------------------

NOT_CORRECTNESS = [
    r"ci-tests-minimum",
    r"codeql", r"semgrep", r"trivy", r"gitleaks", r"trufflehog", r"osv",
    r"snyk", r"bandit", r"sast", r"secret", r"security", r"audit",
    r"license", r"dependabot", r"dependency.review",
    r"deploy", r"vercel", r"netlify", r"preview", r"lighthouse",
    r"analyze", r"codecov", r"coverage.upload", r"comment", r"label",
    r"summary", r"notify", r"release", r"publish",
]

CORRECTNESS = [
    r"\btest", r"\bspec\b", r"build", r"lint", r"typecheck", r"type.check",
    r"tsc\b", r"compile", r"quality", r"\bci\b", r"ci-tests", r"e2e",
    r"pytest", r"jest", r"vitest", r"unit", r"integration", r"precommit",
    r"pre-commit", r"validate", r"check",
]


def is_correctness_check(name, declared=None):
    """Is this check a gate on the code still working?

    An explicit per-repo declaration (`correctness_checks`) wins over both
    lists. Otherwise deny beats allow: "Dependency Review / build" contains a
    correctness word and is still not a gate.
    """
    if declared and name in declared:
        return True
    n = (name or "").lower()
    if any(re.search(p, n) for p in NOT_CORRECTNESS):
        return False
    return any(re.search(p, n) for p in CORRECTNESS)


_TRANSIENT = ("connection reset", "read tcp", "timeout", "eof",
              "tls: failed to verify", "certificate signed by unknown",
              "no such host",
              "rate limit", "secondary rate", "was submitted too quickly",
              "abuse",
              "502", "503", "504", "bad gateway", "temporarily unavailable")


def _run_gh(argv, retries=4):
    """One gh call, retrying transient network/rate failures.

    all_repos() deliberately RAISES rather than returning a partial fleet, so
    a single reset TCP connection would otherwise abort a whole sweep. The
    strictness is right; it just needs to not fire on a blip.
    """
    delay = 2.0
    for attempt in range(retries + 1):
        r = gh_transport.run(argv)
        if r.returncode == 0:
            return r
        if attempt < retries and any(s in (r.stderr or "").lower()
                                     for s in _TRANSIENT):
            time.sleep(delay)
            delay *= 2
            continue
        return r
    return r


def is_dependabot(pr):
    """Author-identity check that works across BOTH gh subcommands.

    `gh search prs` reports dependabot's login as `dependabot`; `gh pr list`
    reports the identical author as `app/dependabot`. A naive
    `login.startswith("dependabot")` therefore matches every bot PR under one
    command and none under the other — it silently returned 0 of 339 here.
    Match on the substring and let `is_bot` keep a human named e.g.
    "dependabot-fan" out of the bot bucket.
    """
    author = pr.get("author") or {}
    login = (author.get("login") or "").lower()
    if not login:
        return False
    if "dependabot" not in login:
        return False
    return author.get("is_bot", True)


def is_conflict(mergeable_state):
    """Only "dirty" is a conflict verdict. "unknown", "", and None mean
    GitHub has not answered yet, and the absence of an answer is never
    rendered as one. One definition, so the gate's verdict and every
    report reading the same field cannot drift apart.
    """
    return (mergeable_state or "").strip() == "dirty"


def conflict_self_heals(pr):
    """Which conflicted PRs resolve without a human: dependabot's, because
    the gate can ask it to rebase. Loop-produced auto/* PRs get no kick —
    only their loop can rewrite them. The gate reads this to act; triage
    reads it to bucket. Changing the policy is one edit both follow.
    """
    return is_dependabot(pr)


# Substring of the error a repo-scoped session's GitHub proxy returns for
# `gh repo list` — not a GitHub API message, one that sandboxed runners
# (Claude Code on the web, similar CI sandboxes) emit when the credential in
# use can only see repos explicitly attached to the session, and org-wide
# listing endpoints are refused outright rather than answered short. Matched
# narrowly on purpose: a rate limit, a typo'd owner, or a dropped token scope
# must still raise, per the docstring below. Only THIS specific refusal is
# something an offline registry can stand in for.
_REPO_SCOPED_SESSION_ERROR = "bound to their configured repositories"


def _repos_yml_fallback():
    """Every repos.yml entry as nameWithOwner, when GitHub cannot be listed.

    Not a live count -- it does not know which entries are archived, renamed,
    or gone, and returns everything the registry names regardless. That is
    the correct trade for what calls this: a session whose credential cannot
    enumerate the fleet at all would otherwise have nothing to count with, and
    a registry a human maintains and `audit_repos_yml.py` checks against
    GitHub is a better fallback than treating "cannot enumerate" as "empty".
    Downstream calls (fetch_open_prs, gate writes) already handle one bad
    repo in the list on its own terms -- a 404 or 403 for that one name --
    rather than needing this function to have filtered it out first.

    Raises the same way parse_repos_yml() does when the registry itself
    cannot be read: a fallback that silently degrades to `[]` would make
    all_repos() report a drained fleet, which is the exact failure this
    exists to avoid.
    """
    owners = require_owners()
    entries = parse_repos_yml()
    return sorted(f"{entry.get('owner') or owners[0]}/{key}"
                  for key, entry in entries.items())


def all_repos():
    """Every non-archived repo under any OWNERS entry, from the repo-list API.

    Deliberately NOT a hand-maintained repo list: when this fleet kept one,
    11 of its 79 keys no longer resolved to a real repo, one recorded a name
    GitHub had since renamed away, and anything created after the last
    hand-edit was invisible to it. The repo list is generated by GitHub and
    cannot drift.

    Archived repos are excluded because every write against them 403s; there
    is no point enumerating PRs the gate could never act on.

    An owner that yields nothing raises rather than contributing zero repos. A
    typo, a renamed org and a dropped token scope all present as "no repos", and
    quietly enumerating one owner where two were configured is precisely how a
    whole org stays out of the queue without anything looking wrong.

    One exception to "raise on any failure": a session whose GitHub credential
    is bound to a fixed set of repos (see `_REPO_SCOPED_SESSION_ERROR`) cannot
    answer "list every repo under this owner" no matter how many times it is
    asked -- retrying or widening OWNERS never fixes it, because the proxy
    refuses the endpoint itself, not this particular call. Raising there would
    make every caller fail closed forever in that environment. Falling back to
    `repos.yml` for the WHOLE sweep (not just the owner that failed) keeps the
    enumeration one consistent source rather than mixing a live partial list
    with an offline one, which would double-count or silently drop repos
    depending on which owner happened to answer first.
    """
    repos = []
    for owner in require_owners():
        r = _run_gh(
            ["gh", "repo", "list", owner, "--limit", "500", "--no-archived",
             "--json", "nameWithOwner", "--jq", ".[].nameWithOwner"])
        if r.returncode != 0:
            stderr = r.stderr or ""
            if _REPO_SCOPED_SESSION_ERROR in stderr.lower():
                return _repos_yml_fallback()
            raise RuntimeError(
                f"cannot enumerate repos for {owner}: {stderr.strip()}")
        found = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        if not found:
            raise RuntimeError(
                f"{owner} returned zero non-archived repos — refusing to run "
                "against a partial fleet")
        repos.extend(found)
    return sorted(repos)


def repo_visibility():
    """{nameWithOwner: "PUBLIC"|"PRIVATE"} for every non-archived repo.

    One call per owner. Callers need this to protect the capped ~2000 private
    Actions min/month — public repos have unlimited minutes, so anything
    CI-heavy should drain there first.

    A missing entry here is read by callers as "not public" and skips the repo
    under ONLY_PUBLIC, so an owner this failed to read costs coverage rather
    than safety. That is the intended direction, but it is why the map must
    cover every owner rather than just the first.
    """
    vis = {}
    for owner in OWNERS:
        r = _run_gh(
            ["gh", "repo", "list", owner, "--limit", "500", "--no-archived",
             "--json", "nameWithOwner,visibility"])
        if r.returncode != 0:
            continue
        vis.update({x["nameWithOwner"]: x["visibility"]
                    for x in json.loads(r.stdout or "[]")})
    return vis


def _search_total(query):
    """Ground-truth open-PR count from the Search API's own total_count."""
    r = _run_gh(
        ["gh", "api", f"search/issues?q={query}&per_page=1", "--jq", ".total_count"])
    if r.returncode != 0:
        return None
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


class Enumeration:
    """What one walk of the fleet's open PRs found, and how far it got.

    A list of PRs cannot say whether it is the whole queue. This can:
    `complete` is True only when every repo was asked and every repo
    answered. The three ways a repo can be missing are kept apart because
    they call for different actions -- `unreached` means the budget ran out
    before it was asked (run again, or widen the budget), `unlisted` means
    GitHub did not answer for it (retry; not a fact about the repo).
    """

    def __init__(self, repos):
        self.repos = list(repos)
        self.prs = []
        self.listed = []        # repos whose open PRs were read
        self.unlisted = []      # repos GitHub did not answer for
        self.unreached = []     # repos never asked: the budget ran out first
        self.stopped_early = False

    @property
    def complete(self):
        return not self.stopped_early and not self.unlisted


def enumerate_open_prs(deadline=None, clock=time.monotonic, workers=None):
    """Open PRs the gate should consider — enumerated PER REPO, never searched.

    `gh search prs --limit N` truncates at N silently: no error, no warning,
    no partial-results flag. The previous implementation asked for 100 and got
    exactly 100 of the 407 open PRs, so the gate was reasoning about a quarter
    of the queue while reporting totals as if they were complete. Raising the
    limit does not fix it — the Search API hard-caps at 1000 results across
    ALL pages regardless of what you ask for, and 342 dependabot PRs plus
    human PRs is already close enough to that ceiling to be unsafe.

    `gh pr list --repo X` reads the repo's own PR index instead. It paginates
    honestly and has no fleet-wide cap, so the only truncation risk is a single
    repo holding more than PER_REPO_LIMIT open PRs — which the assertion below
    turns into a loud failure rather than a silent undercount.

    Dependabot's PRs are included by default; INCLUDE_BOTS=0 leaves them
    out. They were opt-in at first, and the opt-in was the bug: dependabot
    opens roughly four fifths of the actionable queue, so every run that
    forgot the flag reported a drained queue that was nothing of the kind.
    Nothing about the policy is relaxed for bots: they still need an
    allowlisted shape and a green required check, exactly like anything else.

    Repos are listed `workers` at a time, and `deadline` -- a `clock()` value,
    both injected so a test can reproduce the run -- is checked between
    repos. The walk used to be serial and unbudgeted: with ~110 repos and a
    gh.exe spawn per call, one run spent its entire 420s budget in here, so
    the sweep's own deadline, checked only after this returned, fired on the
    first PR and the run reported zero verdicts. A stopped enumeration says
    how far it got (`unreached`) instead of being killed saying nothing.
    """
    PER_REPO_LIMIT = 300
    include_bots = os.environ.get("INCLUDE_BOTS", "1") != "0"
    # `body` is required: it is the only place dependabot states the version
    # deltas for a group bump, whose title names no versions at all.
    fields = "number,title,body,labels,createdAt,author,isDraft,headRefName"

    repos = all_repos()
    e = Enumeration(repos)
    stop = threading.Event()

    def list_repo(repo):
        bail_if(stop)
        return gh_json("pr", "list", "--repo", repo, "--state", "open",
                       "--limit", str(PER_REPO_LIMIT), "--json", fields)

    results = {}
    with ThreadPoolExecutor(max_workers=workers or DEFAULT_WORKERS) as pool:
        futures = {repo: pool.submit(list_repo, repo) for repo in repos}
        for i, repo in enumerate(repos):
            if deadline is not None and clock() >= deadline:
                # Out of time. Keep every answer already in hand, cancel what
                # has not started, and let anything mid-call finish unread.
                e.stopped_early = True
                stop.set()
                for rest in repos[i:]:
                    f = futures[rest]
                    if not f.cancel() and f.done():
                        try:
                            results[rest] = f.result()
                        except Abandoned:
                            pass
                break
            results[repo] = futures[repo].result()

    truncated = []
    for repo in repos:
        if repo not in results:
            e.unreached.append(repo)
            continue
        rows = results[repo]
        if rows is None:
            # gh did not answer for this repo. Not "no PRs here": the
            # absence of an answer is never rendered as one (§22). The repo
            # is reported, and its PRs are simply not in this walk.
            e.unlisted.append(repo)
            continue
        e.listed.append(repo)
        if len(rows) >= PER_REPO_LIMIT:
            truncated.append(repo)
        for pr in rows:
            if is_dependabot(pr) and not include_bots:
                continue
            # Re-attach the field the rest of the pipeline reads. `gh pr list`
            # omits it because the repo is implied by the query; `gh search`
            # supplied it, and every caller still expects that shape.
            pr["repository"] = {"nameWithOwner": repo, "name": repo.split("/")[1]}
            e.prs.append(pr)

    if truncated:
        raise RuntimeError(
            f"per-repo PR limit hit in {truncated} — raise PER_REPO_LIMIT; "
            "refusing to run against a truncated queue")

    # Cross-check against the Search API's total_count. total_count is exact
    # even when the result PAGES are capped, so it is a usable oracle for
    # "did we actually see everything?" without being usable to fetch them.
    # Repeated `user:` qualifiers OR together, and `user:` matches an org as
    # well as an account (verified: gr8monk3ys=322, Vivancedata=12, both=334).
    # The oracle must span the same owners as the enumeration, or it reports a
    # smaller expectation than reality and the "did we see everything?" check
    # passes by being asked the wrong question.
    #
    # Only a complete walk is asked the question: a stopped or partly
    # unlisted one is already known to be short, and the oracle costs a call.
    if include_bots and e.complete:
        scope = "+".join(f"user:{o}" for o in OWNERS)
        expected = _search_total(f"is:pr+is:open+{scope}+author:app/dependabot")
        if expected is not None:
            got = sum(1 for p in e.prs if is_dependabot(p))
            # Archived repos are excluded above but still counted by search,
            # so seeing FEWER is expected; seeing more means the enumeration
            # is wrong.
            if got > expected:
                raise RuntimeError(f"enumerated {got} dependabot PRs but search "
                                   f"reports {expected} — enumeration is wrong")
            if expected - got > 0:
                print(f"note: {expected - got} dependabot PR(s) sit in archived "
                      f"repos and are excluded (search total={expected}, "
                      f"actionable={got})", file=sys.stderr)
    return e


def fetch_open_prs(workers=None):
    """Every open PR the gate should consider, as a list. See enumerate_open_prs.

    No deadline, so the walk is complete unless GitHub declined to list a
    repo -- which is said on stderr, because a caller holding a plain list
    has no other way to learn that the list is short.
    """
    e = enumerate_open_prs(workers=workers)
    if e.unlisted:
        print(f"warning: {len(e.unlisted)} repo(s) could not be listed and "
              f"are missing from this walk: {', '.join(e.unlisted[:6])}"
              f"{' …' if len(e.unlisted) > 6 else ''}", file=sys.stderr)
    return e.prs


def changed_paths(repo, number):
    """Changed file paths, or None if the API could not be read.

    None and [] mean different things and must never be conflated. This used
    to `return []` on any failure, so a 404 (seo-wordbubble's remote has been
    gone since 2026-08-03) or a transient rate-limit came back as a clean
    `empty` shape — the gate recording "there is nothing in this diff" when
    the truth was "I could not look". It fails safe today only because
    `empty` is not on the allowlist; that is luck, not design.
    """
    # NOT --jq '[.[].filename]': with --paginate that emits one JSON array PER
    # PAGE, and the concatenation is not valid JSON. Emit one filename per line
    # and split, which paginates cleanly for PRs of any size.
    r = _run_gh(
        ["gh", "api", f"repos/{repo}/pulls/{number}/files",
         "--paginate", "--jq", ".[].filename"])
    if r.returncode != 0:
        return None
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


# Live fixtures: (owner/repo, PR number, expected promoted shape). These run
# against the real GitHub API under --validate, so they belong to whoever
# operates the gate -- add PRs from your own fleet whose shape you have
# verified by hand. The pure-function cases in selftest() always run.
#
# A fixture whose repo has since been deleted or renamed SKIPS rather than
# FAILS: that is not a classifier defect and must not read as one. (One used
# to cover `tests-only` until its remote 404'd, and reported FAIL for months
# for a reason that had nothing to do with the classifier.)
VALIDATION_CASES = [
    # ("owner/repo", 123, "mixed"),
]


def selftest():
    """Pure-function checks — no network, so the gate logic stays verifiable."""
    cases = [
        (["bun.lockb"], None, "lockfile-only", True),
        (["src/a.test.ts", "src/b.test.ts"], None, "tests-only", True),
        (["src/a.test.ts", "src/main.ts"], None, "mixed", False),
        (["content/posts/x.md"], None, "content", False),
        # veto: clean tests-only shape, but a post rode along -> not mergeable
        (["tests/x_test.py", "content/posts/x.md"], None, "mixed", False),
        (["data/out.csv"], ["data"], "data-artifact-only", True),
        (["data/out.csv"], None, "mixed", False),   # unset data_dir => deny
        ([], None, "empty", False),
        # "could not read the diff" is its own shape and vetoes. Distinct from
        # `empty`, which is a real (if odd) fact about a real PR.
        (None, None, "unreadable", False),
        # requirements.txt is a MANIFEST. As a "lockfile" it let major Python
        # bumps (pytest 7->9, cryptography 48->50) auto-merge unversioned.
        (["requirements.txt"], None, "dependency-bump-candidate", False),
        (["requirements-dev.txt"], None, "dependency-bump-candidate", False),
        (["uv.lock"], None, "lockfile-only", True),
        (["pyproject.toml", "uv.lock"], None, "dependency-bump-candidate", False),
    ]
    bad = 0
    for paths, dd, want_shape, want_merge in cases:
        shape = classify(paths, dd)
        merge = auto_mergeable(shape, paths)
        if shape != want_shape or merge != want_merge:
            bad += 1
            print(f"FAIL {paths} dd={dd}: shape={shape}(want {want_shape}) "
                  f"mergeable={merge}(want {want_merge})")
    print(f"selftest(shape): {len(cases)-bad}/{len(cases)} passed")
    return bad + _selftest_bumps()


# Bodies below are trimmed verbatim from real dependabot PRs, so the parser is
# tested against the formats GitHub actually emits rather than idealised ones.
_BODY_SINGLE = "Bumps [fast-uri](https://github.com/x/y) from 3.1.2 to 3.1.5.\n"
_BODY_SHA = ("Bumps [github/codeql-action/init](https://github.com/github/codeql-action) "
             "from c3400c2f38909e0dcf3c3a41f2030a8217be5d3e to "
             "c4dd10e44af883a891fe31ced449bcb4a6728b9b.\n")
_BODY_GROUP_SAFE = """Bumps the development-dependencies group with 2 updates:

| Package | From | To |
| --- | --- | --- |
| [@vitest/ui](https://github.com/vitest-dev/vitest) | `4.1.8` | `4.1.10` |
| [eslint](https://github.com/eslint/eslint) | `9.39.4` | `9.41.0` |
"""
# ^ one patch and one minor: the group must score `minor`, proving the result
#   is the maximum across packages rather than the first row parsed.
# Same shape, but two majors hide inside — the whole group must be blocked.
_BODY_GROUP_MAJOR = """Bumps the development-dependencies group with 3 updates:

| Package | From | To |
| --- | --- | --- |
| [@vitest/ui](https://github.com/vitest-dev/vitest) | `4.1.8` | `4.1.10` |
| [@testing-library/jest-dom](https://github.com/x/y) | `6.9.1` | `7.0.0` |
| [jsdom](https://github.com/jsdom/jsdom) | `28.1.0` | `30.0.1` |
"""
_BODY_ANCESTOR = ("Bumps [postcss](https://github.com/postcss/postcss) to 8.5.23 and "
                  "updates ancestor dependency [next](https://github.com/vercel/next.js).\n\n"
                  "Updates `postcss` from 8.4.31 to 8.5.23\n"
                  "Updates `next` from 14.0.0 to 16.2.11\n")


def _selftest_bumps():
    """Version-policy checks. Pure functions, no network."""
    cases = [
        # (title, body, expected bump_kind)
        ("bump fast-uri from 3.1.2 to 3.1.5 in /mobile", _BODY_SINGLE, "patch"),
        ("bump actions/setup-node from 6.2.0 to 6.4.0", "", "minor"),
        ("bump actions/checkout from 4.3.1 to 7.0.1", "", "major"),
        ("Bump actions/setup-python from 5 to 7", "", "major"),
        # 0.x: minor position is breaking under semver's own rules.
        ("bump uvicorn from 0.27.0 to 0.41.0", "", "major"),
        ("bump esbuild from 0.27.7 to 0.27.9", "", "patch"),
        # 0.x -> 1.x is a major by the major position alone.
        ("bump starlette from 0.52.1 to 1.3.1", "", "major"),
        # SHA-pinned actions carry no version to compare.
        ("bump github/codeql-action/init from c3400c2f to c4dd10e4", _BODY_SHA, "sha"),
        # Group bumps take the WORST delta inside them, not the first.
        ("bump the development-dependencies group with 2 updates", _BODY_GROUP_SAFE, "minor"),
        ("bump the development-dependencies group with 3 updates", _BODY_GROUP_MAJOR, "major"),
        ("bump postcss and next in /site", _BODY_ANCESTOR, "major"),
        # Range updates ("to >=9") have no comparable target version.
        ("Update pytest requirement from <8.0.0,>=7.4.4 to >=9", "", "unknown"),
        # Not a dependency bump at all.
        ("fix: correct the retry backoff", "", None),
    ]
    bad = 0
    for title, body, want in cases:
        got = bump_kind(title, body)
        if got != want:
            bad += 1
            print(f"FAIL bump_kind({title[:48]!r}) = {got!r}, want {want!r}")

    # Promotion: candidate shapes resolve by version, majors fall to `mixed`.
    promo = [
        ("dependency-bump-candidate", "bump x from 1.2.3 to 1.2.4", "", "dependency-bump"),
        ("dependency-bump-candidate", "bump x from 1.2.3 to 2.0.0", "", "mixed"),
        ("ci-fix-candidate", "bump actions/setup-node from 6.2.0 to 6.4.0", "", "dependency-bump"),
        ("ci-fix-candidate", "bump actions/checkout from 4.3.1 to 7.0.1", "", "mixed"),
        # No bump metadata and no diff to check the whitelist against -> deny.
        ("ci-fix-candidate", "ci: minute-safe Actions policy", "", "mixed"),
        # No bump metadata (loop-produced lockfile refresh) -> unchanged.
        ("lockfile-only", "chore: refresh lockfile", "", "lockfile-only"),
        # A pure uv.lock diff that crosses two majors is still a major.
        ("lockfile-only", "bump cryptography from 48.0.1 to 50.0.0", "", "mixed"),
        ("lockfile-only", "bump undici from 7.28.0 to 7.29.0", "", "lockfile-only"),
    ]
    for shape, title, body, want in promo:
        got = promote_candidate(shape, title, body)
        if got != want:
            bad += 1
            print(f"FAIL promote({shape}, {title[:40]!r}) = {got!r}, want {want!r}")

    # A promoted dependency-bump must actually be allowlisted, and a group
    # containing a major must not be.
    checks = [
        (promote_candidate("dependency-bump-candidate", "", _BODY_GROUP_SAFE),
         ["package.json", "package-lock.json"], True),
        (promote_candidate("dependency-bump-candidate", "", _BODY_GROUP_MAJOR),
         ["package.json", "package-lock.json"], False),
    ]
    for shape, paths, want in checks:
        if auto_mergeable(shape, paths) != want:
            bad += 1
            print(f"FAIL auto_mergeable({shape}, {paths}) != {want}")

    total = len(cases) + len(promo) + len(checks)
    print(f"selftest(bump): {total-bad}/{total} passed")
    return bad


def main():
    as_json = "--json" in sys.argv
    validate = "--validate" in sys.argv
    registry = load_gate_config()

    def data_dirs(repo):
        try:
            return gate_config(registry, repo)["data_dir"]
        except AmbiguousRepo as exc:
            raise SystemExit(str(exc))

    if validate:
        failures = selftest()
        print("\n=== classifier validation against known cases ===")
        if not VALIDATION_CASES:
            print("(no live fixtures configured -- add PRs from your own fleet "
                  "to VALIDATION_CASES to check the classifier against them)")
        skipped = 0
        for repo, num, expected in VALIDATION_CASES:
            paths = changed_paths(repo, num)
            if paths is None:
                # The fixture is gone (repo deleted/renamed) or the API is
                # unreachable. That is not a classifier defect, so it must not
                # read as one — but it is also not a pass, so it is counted.
                skipped += 1
                print(f"SKIP  {repo}#{num}: fixture unreachable (repo gone or API error)")
                continue
            # Validate the shape the GATE acts on, which is the promoted one.
            # Checking classify() alone would pass while the PR still merged
            # (or didn't) for reasons this suite never looked at.
            meta = gh_json("pr", "view", str(num), "--repo", repo,
                           "--json", "title,body") or {}
            got = promote_candidate(
                classify(paths, data_dirs(repo)),
                meta.get("title", ""), meta.get("body", "") or "")
            ok = "PASS" if got == expected else "FAIL"
            if got != expected:
                failures += 1
            print(f"{ok}  {repo}#{num}: expected={expected} got={got}")
            print(f"      paths: {paths[:6]}{' …' if len(paths) > 6 else ''}")
        checked = len(VALIDATION_CASES) - skipped
        print(f"\n{checked - failures}/{checked} checked passed"
              + (f", {skipped} skipped" if skipped else ""))
        return 1 if failures else 0

    rows = []
    for pr in fetch_open_prs():
        repo = pr["repository"]["nameWithOwner"]
        paths = changed_paths(repo, pr["number"])
        shape = promote_candidate(classify(paths, data_dirs(repo)),
                                  pr.get("title", ""), pr.get("body", ""))
        rows.append({
            "repo": repo, "number": pr["number"], "title": pr["title"],
            "shape": shape, "files": -1 if paths is None else len(paths),
            "bump": bump_kind(pr.get("title", ""), pr.get("body", "")),
            "labels": [lb["name"] for lb in pr.get("labels", [])],
            "createdAt": pr["createdAt"],
            "auto_mergeable": auto_mergeable(shape, paths),
            "content_veto": content_veto(paths),
        })

    if as_json:
        print(json.dumps(rows, indent=2))
        return 0

    by_shape = {}
    for r in rows:
        by_shape.setdefault(r["shape"], []).append(r)
    for shape in sorted(by_shape):
        print(f"\n=== {shape}  ({len(by_shape[shape])}) ===")
        for r in sorted(by_shape[shape], key=lambda x: x["createdAt"]):
            print(f"  {r['repo']}#{r['number']:<4} {r['files']:>3}f  {r['title'][:64]}")
    print(f"\ntotal: {len(rows)} open PRs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
