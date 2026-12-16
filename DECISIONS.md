# Decisions

Every rule in this repository is a postmortem. This file records what
happened, what the rule is, and why the obvious alternative was tried first
and failed. Dates and PR numbers are real; the repos are the author's.

The one-sentence version: **agent judgement drifts; computation doesn't.**
Anywhere a person or an agent was asked to *look* at a PR and decide, the
decision eventually went wrong in a way nobody noticed. Anywhere the decision
was a function of data the API returns, it stayed right — or failed loudly.

---

## I. What counts as a safe shape

### 1. Shape is computed from changed paths. Never from the title, branch, label, or author's claim.

The first version of the review loop asked an agent to "enable auto-merge when
the PR is green and the shape is eligible", and let the agent judge shape by
reading the PR. It armed seven PRs the allowlist forbids, including a 197-file
diff and an 82-file diff, and re-armed a ten-file `mixed` PR two days after a
human had disarmed it by hand. `ci: minute-safe Actions policy` reads exactly
like a CI fix. It rewrote workflows across the fleet and deleted a Dependabot
ecosystem in one repo.

`classify()` takes the list of changed file paths from the API and nothing
else. A loop that mislabels its own output cannot talk its way past the gate,
because the gate never listens.

### 2. There is no partial credit.

If any changed path falls outside the matched shape's patterns, the shape is
`mixed`, and `mixed` always routes to a human. A PR that adds forty tests and
edits one source file is not "mostly tests"; it is a source change with tests.
The 197-file hardening PR above touched one blog post, and under a majority
rule would have been `content`.

### 3. The content veto is separate from shape, and absolute.

Editorial content is a human judgement call, so a changed path under
`content/`, `posts/`, `blog/` and friends blocks auto-merge regardless of what
else is in the diff. Keeping this out of `classify()` means a dashboard can
label the 197-file PR honestly as `mixed` without the safety property living
in the label. And an *unreadable* diff vetoes: "I could not check for content"
must never resolve to "there is no content".

### 4. `ci-fix` is default deny, and the allowlist had a bug that meant it had never fired.

A workflow-only diff qualifies only if every added line matches an explicitly
reviewed regex of action bumps. Adding to that list is a deliberate act.

While auditing this, it turned out `ci_fix_allowed()` — the function that
bridges `ci-fix-candidate` to `ci-fix` — had no callers anywhere in the repo.
The whitelist documented for weeks had never let a single PR through. The
gate was safe by accident. `promote_candidate()` now exists precisely to be
the one place a candidate shape earns its final name.

### 5. `data-artifact-only` is opt-in per repo, and absence means deny.

Scraper output and regenerated datasets are safe to merge blind only in repos
that have said so. `data_dir` in `repos.yml` is that statement. A repo that
has never declared one cannot produce the shape — an unset field is not an
empty allowlist, it is a closed door.

---

## II. What a version delta means

### 6. Deltas come from the PR **body**, and a group is as risky as its worst member.

A Dependabot group PR is titled *"bump the development-dependencies group
across 1 directory with 21 updates"*. That names no versions. Its body
tabulates all 21, including `@testing-library/jest-dom` 6→7 and `jsdom`
28→30. `parse_bump_deltas()` reads the table and the per-package lines;
`bump_kind()` takes the **maximum** severity, never the average and never the
first row. One patch and one minor score `minor` — proving it is the max —
and one hidden major blocks the whole group.

### 7. `requirements*.txt` is a manifest, not a lockfile.

It is where a Python dependency is *declared*. Counting it as a lockfile let
every Python bump skip the version rule entirely: pytest 7.4.4→9.1.1, mypy
1.8→2.2, kafka-python 2→3 and cryptography 48→50 all classified
`lockfile-only` and were eligible to merge with no version check at all. It
now sits with `package.json` and `pyproject.toml`, so patch and minor still
merge and majors route to a human — the rule every other ecosystem already
got.

(The comment on that function also promised `requirements/base.txt` — the
pip-tools directory layout — was covered. It was not: the check looked only
at the basename, so `base.txt` never matched. It failed closed, but the code
disagreed with its own comment for weeks. Fixed 2026-08-28, with a test.)

### 8. `lockfile-only` still gets the version rule.

One PR touched nothing but `uv.lock` — so `lockfile-only` is the honest
shape — and moved cryptography from 48.0.1 to 50.0.0. It armed for auto-merge
with the version rule never consulted. The lockfile is the dependency set
that ships; "the manifest didn't change" describes how the range was
*written*, not how far the code *moved*. `promote_candidate()` demotes a
lockfile-only PR to `mixed` when it carries a delta outside the allowed
kinds. A loop-produced "chore: refresh lockfile" carries no from/to at all,
so its long-standing behaviour is untouched.

### 9. `0.x` minors are majors, SHA bumps are unanswerable, and both constants stay as they are.

Under semver a `0.x` release has no stability guarantee: 0.27→0.41 may break
exactly as hard as 1.0→2.0. `ZERO_MAJOR_MINOR_IS_BREAKING=True` is the strict
reading, and it is the right default when the gate downstream may be a
linter. A SHA-pinned action bump carries no version information at all, so
"patch or minor?" is *unanswerable* rather than false, and unanswerable
routes to a human (`TRUST_SHA_PINNED_ACTION_BUMPS=False`).

These two constants have a consequence worth stating because it refutes the
obvious next idea. The obvious fix for a 177-PR bot queue is to group
patch+minor into one auto-mergeable PR per ecosystem. It does not work here,
because `bump_kind()` takes the max: one `0.x` minor or one SHA bump inside a
group demotes the whole PR to `mixed`, so a group of thirty safe bumps never
merges — strictly worse than thirty singles that at least land one at a time.
Measured 2026-08-15: 60 of 781 npm dependencies across 20 repos were `0.x`,
and the cleanest candidate repo had five `0.x` pins *and* SHA-pinned actions.
Grouping only pays after one constant is deliberately relaxed. That is a risk
decision, not a cleanup, and it lives on one line where someone has to mean
it. Re-examined 2026-08-28 and left alone: the same queue was 104 majors out
of 177, so the constants are not what is holding it.

### 10. Ranges are not versions, and the sentence's period is not part of the number.

`Update pytest requirement from <8.0.0,>=7.4.4 to >=9` changes a
*constraint*, not a pin. Coercing `>=9` to `9.0.0` and `<8.0.0,>=7.4.4` to
`8.0.0` would score it as a confident 8→9 major — a guess wearing a number.
`_semver()` returns `None` on anything containing a range operator, and
`None` means `unknown`, which routes to a human.

And a lazy regex on *"from 3.1.2 to 3.1.5."* captured `3` as the new
version — the sentence's terminating period ended the match — turning a
patch into a fake minor. Greedy, then strip the period. There is a test.

---

## III. What "green" means

### 11. Three conditions, all required. An ungated repo never merges.

Condition 2 — *the repo has at least one required status check* — was
missing at first, which is how `dotfiles#41` merged with "no checks
reported". A shape match on a repo with no gate is not evidence of anything;
it routes to review like everything else. Separately, the repo's own
`allow_auto_merge` setting is respected as an operator decision: a repo with
only a security scan as its required check has been switched off deliberately,
because a security scan is not a correctness gate.

### 12. Required checks are sampled from a PR head commit, never from the default branch.

Check names differ between `push` and `pull_request` events. `cocoon` runs
`ci-tests / ci-tests-minimum` on push and `quality` on PRs. Requiring the
push-side name creates a check that never fires on a PR, so it never goes
green, so no PR can ever merge — permanently, silently. `TAlker` sat in
exactly that state. The trap was reproduced on seven repos in one evening
before `verify-gates.py` was written to catch it, and then reproduced *again*
by the first cut of `ci_watchdog.py`, which sampled the default branch and
declared two healthy repos "2/2 required RED" and "5/5 RED". Both scripts now
read check-runs from an open PR's head SHA, and report *unverifiable* when
there is no PR to sample rather than guessing.

### 13. Check names contain commas.

`"Lint, Test & Build"` is one context. Joining and splitting the required
contexts on `,` shreds it into three phantom checks that can never be
satisfied. The JSON array is parsed as an array, everywhere.

### 14. Never arm. Merge exactly the judged head, or nothing.

On 2026-08-17 the gate judged `finance-owl#72` — nodemailer 8.0.2→8.0.5, a
minor, allowlisted — and enabled auto-merge. Dependabot force-pushed
**9.0.1**, a major, into the same PR at 02:21:49. Auto-merge landed it at
02:23:59. The version rule never saw what shipped. 130 seconds; no sweep
cadence polices that window, because auto-merge survives force-pushes by
design.

An arm is standing permission to merge *future* content on the strength of a
judgement about *past* content. The gate now merges a green PR immediately
with `--match-head-commit <judged sha>`, which makes GitHub refuse
server-side if the head moved between the read and the merge, and it
*disables* any arm it finds on any PR — declining to arm was never enough,
because a previously-armed PR lands on its own.

Proof it works, eleven days later: on 2026-08-28 the gate judged
`cocoon#88` at eslint 10.9.0, Dependabot rewrote it to 10.9.1 mid-sweep, and
the merge was **refused**. The next sweep judged the new head and merged it.
A pending PR waits one sweep; that latency is the price of never merging
unjudged content.

### 15. Drafts never merge.

A draft cannot merge and cannot be armed, whatever its checks say. 22 of 56
open PRs sat in that state while the review loop reported them
"awaiting-review" for weeks — they were never eligible for review to matter.
Nothing in the loop prompts asked for drafts; the agents did it on their
own. The gate files a draft under *skipped*, and the loop conventions now
forbid opening one.

### 16. Only machine-produced PRs are considered, recognised by label **or** branch.

Work a human opened is never auto-merged, whatever its diff. Machine output
is recognised by the `automated` label, by an `auto/<loop>-<date>` head
branch, or by being Dependabot's. The label alone was not enough — it was
applied inconsistently and missed roughly 44% of loop output — so the
deterministic branch name the loop conventions mandate is the reliable
marker, and either is accepted.

### 17. Only `dirty` is a conflict, and only Dependabot's conflicts self-heal.

GitHub's `mergeable_state` is `unknown` while it is still computing, and
`unknown` is not a verdict. Only `dirty` counts. When a Dependabot PR is
dirty, the gate asks it to rebase with the `@dependabot rebase` comment —
five armed bumps once sat green-but-dirty for days over one shared lockfile
until someone did that by hand. The request is throttled to once per 24h
using the PR's own comment timeline as the state store: it is the only store
every runner shares, and the comment *is* the action, so the record cannot
drift from reality. Loop-produced PRs get no kick, because only their loop
can rewrite them.

---

## IV. Reading GitHub honestly

### 18. Enumerate per repo. Never search.

`gh search prs --limit N` returns exactly N rows and says nothing when there
are more. No error, no warning, no flag. The gate asked for 100 and got 100
of 407 open PRs, reasoning about a quarter of the queue while reporting
totals as if complete. Raising the limit does not help: the Search API
hard-caps at 1000 across all pages. The branch-audit script had the same
bug, saw 200 of 482, and queued **144 branches with live open PRs** for
deletion; only a dry run caught it.

`gh pr list --repo X` reads the repo's own index, paginates honestly, and has
no fleet-wide cap. A repo hitting the per-repo limit raises rather than
undercounts, and the Search API's `total_count` — exact even when its pages
are capped — is used as an oracle to confirm the enumeration saw everything.
The general rule outlives `gh`: **if a bounded query can return exactly its
bound, treat that as failure until proven otherwise.**

### 19. Owners are a list, and an owner that yields nothing is an error.

The fleet spans a personal account and an org. A single owner string meant
`gh repo list` never returned the org's repos, so they were not *declined* by
the policy — they were *invisible* to it, and the gate reported a drained
queue that had never included them. `verify-gates.py` had the identical bug
against the identical org and had never actually checked them. Every owner is
enumerated; an owner returning zero repos aborts the sweep, because a typo, a
rename and a dropped token scope all present as "no repos".

### 20. Dependabot's login differs between `gh` subcommands.

`gh search prs` reports the author as `dependabot`; `gh pr list` reports the
same author as `app/dependabot`. A `startswith("dependabot")` check matched
every bot PR under one command and none under the other, and silently
returned 0 of 339. Substring match, with the `is_bot` flag keeping a human
called `dependabot-fan` out of the bot bucket.

### 21. `None` is not `[]`. Unreadable is not empty.

`changed_paths()` used to return `[]` on any failure, so a 404 — one repo's
remote has been gone since 2026-08-03 — or a transient rate-limit came back
as a clean `empty` shape: the gate recording "there is nothing in this diff"
when the truth was "I could not look". It was safe only because `empty` is
not on the allowlist. That is luck, not design. `None` is now its own shape,
`unreadable`, and it vetoes.

### 22. The absence of an answer is never rendered as one.

Every skip reason the gate prints is a claim: "repo has auto-merge disabled"
asserts an operator decision; "no required checks on main" asserts the repo
is ungated. Both were being printed whenever a TLS handshake blipped, because
the helper returned a nonzero code and each caller read that as the negative
answer. Successive runs disagreed with each other — armed went 9→6→5 in ten
minutes with nothing changing on GitHub — and one PR was reported as living
on an unprotected branch one run after the gate had listed its five green
required checks.

Failing closed made none of that unsafe. It made the report untrustworthy,
which is worse than useless. `sh_strict()` returns `None` only on a genuine
404 and raises `ReadFailed` on anything else; `main()` files those PRs under
*NO VERDICT — GitHub did not answer* and says the run is incomplete. A reader
can now tell a repo that needs gating from a socket that needed retrying.

### 23. `--paginate` with `--jq '[...]'` emits one array per page.

The concatenation is not valid JSON. Emit one value per line and split.

### 24. Bots are in by default.

Dependabot was opt-in (`INCLUDE_BOTS=1`) when first added, out of caution.
The caution was the bug. Dependabot opens roughly four fifths of an actionable
queue, and every run that forgot the flag reported a drained queue — the
operating notes literally said so, and it happened again on 2026-08-28: the
default run reported 19 PRs; the correct run reported 137, thirteen of them
safe to merge immediately. Nothing about the policy is relaxed for bots. They
were simply being ignored. Flipped that night; `INCLUDE_BOTS=0` opts out.

---

## V. The watchdog

### 25. A red default branch is upstream of everything, and nothing else can see it.

`album-conceptualizer`'s CI broke on 2026-07-10. Every PR opened afterwards
failed its required checks, so nothing could merge; 15 policy-clean Dependabot
PRs piled up and 5 more were orphaned into permanently-unrebaseable zombies.
Nothing reported it for **37 days**, because a repo with a dead pipeline and a
repo with nothing to do look identical from outside: both are quiet. The
merge gate can only ever say "required check red" one PR at a time; it has no
memory and no notion of the default branch's own health.

`ci_watchdog.py` measures the default branch directly, and every filter in it
is a false positive that shipped:

- **Severity is set by consequence, not noise.** A red workflow nothing
  gates on blocks no merge; half the fleet's release workflows have been
  `startup_failure` forever. Only a *required* check red at an open PR's
  head escalates. Everything else is a NOTE.
- **Judged per workflow, not per run.** One red workflow out of four is a
  different finding from four out of four; collapsing them hides the case
  that matters. The headline is the workflow that has gone longest without
  a green run, because that is the window in which nothing could merge.
- **`event=push` and `branch=<default>` — as query parameters.** PR-event
  runs come from head commits, so one broken feature branch masquerades as
  a broken repo. Dependabot's update jobs run as `dynamic` on the default
  branch, and the first cut read "npm_and_yarn in /apps/web" as the repo's
  CI and called a healthy repo BROKEN. And the filters must bound the window
  *before* fetching: one repo's newest 100 runs were 97 scheduled jobs from
  a single day, zero rows survived a post-hoc filter, and a repo with 302
  real CI runs was filed as "runs no CI at all". Five repos got that verdict.
- **SILENT only when commits landed and CI did not fire.** "No runs lately"
  is only a finding if there was something to run on. An earlier cut flagged
  17 repos, every one either idle or deliberately configured that way.
- **Exit 1 only on a measured blocker**, so a routine can gate on it without
  being woken by a release workflow nobody merges against.

---

## VI. Reaching GitHub at all

### 26. The gate must run where there is no usable `gh` binary.

Every script here shells out to `gh`. A scheduled runner operating this policy
could not authenticate it, and for three weeks reported *"GitHub access is not
enabled for this session"* on 15+ consecutive runs and skipped. The gate had
not declined to arm anything — it never executed, and every report of a
drained queue described a sweep that had not happened. Producing loops
meanwhile throttled themselves correctly against a PR cap only the gate could
relieve.

That runner was not cut off from GitHub: it pushed commits on every run, so a
credential was reachable, just not through `gh`. `gh_transport.run(argv)` takes
the same argv the scripts already build and issues it over REST when the binary
cannot answer. Credentials come from `GH_TOKEN`/`GITHUB_TOKEN`, then
`gh auth token`, then `git credential fill` — the last being the same question
git asks before a push, so *if the push works, the reads work*.

Call sites are unchanged deliberately. Those argv strings encode detail that is
easy to lose by hand: `--paginate` with a line-per-record jq (§23),
`--match-head-commit` (§14), gh's uppercase `visibility`. Routing them beats
rewriting them.

### 27. An unmodelled argv form fails. It does not approximate — and once it did.

Only the forms this package issues are modelled. Anything else returns a
nonzero code, because every caller already reads that as "GitHub did not
answer" and fails safe (§22). A plausible wrong answer would instead be filed
as a fact about a pull request.

`_cmd_pr_list` broke that promise from the day it was written. It parsed
`--jq`'s neighbours and then ignored the flag, returning the raw projection
where `gh` yields one value per line:

    URL can't contain control characters.
    '/repos/o/r/pulls/[{"number": 98}, {"number": 97}]'

The caller had spliced the array into an API path. A crash was the *lucky*
outcome: the same value reaching a script that samples PRs before writing
branch protection yields "no PRs to sample" and silently under-enforces the
gate it was run to enforce.

`_cmd_api` and `_cmd_repo_list` had always honoured `--jq`; `pr list` was the
gap. Nothing in this package issues that form — only two scripts in the
consuming control plane do — which is exactly why an eight-form differential
test never covered it. **The form only one or two callers issue is the one the
differential test will not cover until it breaks.** It is form #9 now, plus a
pure regression test that needs no network.

Two `gh` behaviours are matched deliberately, because the differential test is
worthless without them: gojq sorts object keys where CPython's `json`
preserves insertion order, and `gh repo list` omits `disabled` repos — letting
one through would add a repo to the sweep that can only ever 403, the same
reason archived repos are excluded (§18).

### 28. `repos.yml` is not "next to the source file".

`REPOS_YML` was `<this file>/../repos.yml`. Correct for a script sitting in a
control plane's `scripts/` directory, meaningless once installed, where it
resolves to `site-packages/../repos.yml` and never exists.

It failed quietly in the direction that matters. `load_data_dirs()` swallows a
missing file and returns `{}` on purpose (§5: absence means deny), so every
`data_dir` opt-in would silently stop counting and `data-artifact-only` would
silently stop matching, with nothing in any report saying so. Only
`parse_repos_yml()` — deliberately strict — failed loudly, and that is how it
was found, on the first fresh-venv run of a consumer.

`GATE_REPOS_YML`, else `repos.yml` in the working directory, **resolved per
call** rather than bound at import, so a consumer can point at its own file
after importing the package. An absolute path is the safe form: the working
directory is right for an operator standing in their checkout and wrong for a
loop that `cd`'d into a clone it was fixing.

---

## VII. What "green" was measured against

### 29. Green against which base? One merge per base branch per sweep; the rest are stale.

On 2026-09-02 the gate swept `finance-owl` and merged four PRs in 21 seconds:
`#148` (00:19:52, sentry ^10.72.0 into `packages/backend/package.json`),
`#147`, `#146`, and `#145` (00:20:13) — a lockfile-only PR whose
`pnpm-lock.yaml` still resolved sentry at ^10.70.0. Every one of the four
carried `base.sha = 71a7a3cf`, the `main` that existed before the sweep
began. `#145`'s required checks were green — against *that* main. Landing it
on top of `#148` put a lockfile on `main` that no longer matched its
manifest, and `main` went red with `ERR_PNPM_OUTDATED_LOCKFILE` until a
hand-written `#149` resynced it.

Nothing in §14 could have caught this. `--match-head-commit` proves the
*head* is the commit that was judged; it says nothing about the base, and
the base is what the gate's own merges move. The rule had a blind spot the
exact size of the gate's throughput: judge four green PRs against one base,
merge all four, and the last three are merged against a base none of their
checks ever saw.

GitHub will not notice for us. Branch protection is `strict: false` in 57
of 58 repos, so a moved base does not invalidate the PR's checks and does
not re-run them, and — verified before choosing the signal — the pulls
endpoint does not report it either. `trading-bot#107`, read 2026-09-01:
`mergeable_state = clean`, `base.sha = 04086d68`, `main` at `5dedc9c8`,
two commits later. Under `strict: false`, `behind` is a state the API never
enters, so `mergeable_state` was rejected as the signal. What *is* reliable
is `pulls/{n}.base.sha` itself: GitHub records it when the head is pushed
and does not refresh it when the base moves, so it is precisely "the base
this PR's checks ran against". The gate reads the branch head from
`branches/{base}` and compares. Different means stale; stale never merges.

That handles a base moved by anyone else. The base moved by *this sweep* is
handled from memory, not from a ref read: after each merge the gate records
`(repo, base_ref)`, and every later candidate on that base is stale by
construction, without asking GitHub whether the ref has caught up with the
merge that just returned. The consequence is stated plainly rather than
left implicit: **one merge per base branch per sweep.** The second green PR
in a repo waits — and the dry run records the same `moved` set, so a report
shows one WOULD MERGE per repo, not the four the real run would refuse.

What happens to a stale PR follows §17. Dependabot's get `@dependabot
rebase` under the same 24-hour throttle, and land in their own report
section, *STALE BASE (rebase requested)*, because nothing about them needs
a human: the rebase re-runs the checks against the new base and the next
sweep merges the result. A stale loop-produced PR — `#145` was a human's
branch carrying the `automated` label — routes to review with the stale
reason, because only its author can rebase it. A stale PR whose checks are
red is reported as red: that is the actionable finding, and a rebase would
re-run the same red checks.

### 30. A lone lower bound is a version delta. A compound range still is not.

Dependabot's pip *requirement* PRs — the ones that edit `pyproject.toml` or
`requirements*.txt` instead of a lockfile — are titled *"update python-dotenv
requirement from >=1.2.2 to >=1.2.3"*, and their body says, in full, *"Updates
the requirements on [python-dotenv] to permit the latest version."* Under §10
every `>=` spec was a range, every range was `unknown`, and `unknown` routed
to a human: `letterboxd` #89–#94 and `trading-bot` #93/#94/#96/#107 all sat in
review, most of them one-patch deltas.

§6 says deltas come from the body, never the title, because a group title
names no versions while its body tabulates them all. For this shape the body
names *no versions at all* — there is no table and no "from a to b" line to
prefer — so the title's bounds are the only delta the PR states, and reading
them is the body rule applied to a body that is empty of numbers, not an
exception to it. A group title (*"update the pip-minor group with 4
updates"*) still has no numbers, still yields `None`, and still cannot merge
on its title. There is a test.

Why it is not the coercion §10 refuses: a lone `>=X` has exactly one number
in it, and that number has exactly one meaning — the floor the manifest will
now demand, which is what the resolver will ship on the next fresh install.
`>=1.2.2 → >=1.2.3` cannot be anything but a patch. `_floor()` extracts it;
`delta_kind()` scores it with the same `ZERO_MAJOR_MINOR_IS_BREAKING` rule
every pin gets (`>=0.52.3 → >=0.52.4` is a `0.x` patch and merges;
`>=0.122.0 → >=1.2.0` is a major and does not).

A second constraint anywhere — `<8.0.0,>=7.4.4 → >=9`, `>=9,<10`, a bare
ceiling — stays `unknown`. That PR also *drops a ceiling*, and what the
resolver may now pick is unbounded above; no single number describes it.
Checked read-only against the live PRs before landing: `letterboxd` 88
major, 89 patch, 90 minor, 91 minor, 92 patch, 93 patch, 94 patch.

### 31. The budget is checked where the time goes. Zero verdicts is a failure, and exits like one.

The sweep took a deadline in v0.6.0 (ADR-0006 in the control plane) and
checked it between PRs. It did not check it while *finding* the PRs.
`fetch_open_prs()` listed ~110 repos serially, one `gh pr list` each, and
on a Windows runner every call spawns `gh.exe`; then each PR cost about
eight more serial round-trips. From 2026-10-04 the applying sweep stopped
early on four runs out of fifteen -- 15, 27, 26 and 72 PRs unreached -- and
on 2026-10-06 at 22:17 enumeration alone consumed the whole 420s budget:
the first deadline check fired on the first PR, the report read
`merged=0 stale=0 review=0 skipped=0 no_verdict=0` and
`STOPPED AT BUDGET with 109 PR(s) unreached`, and the process exited 0.
The scheduled task showed green. A sweep that judged nothing and said so
quietly is a sweep nobody notices did not happen -- the §26 failure again,
reached by a different road.

Three changes, each a rule:

- **The deadline is checked inside enumeration, between repos.** A stopped
  enumeration reports which repos it never listed (`unreached`) separately
  from which repos GitHub declined to list (`unlisted`, which used to be
  rendered as "no PRs here" -- §22 had a gap). Only a complete walk is
  cross-checked against the Search oracle (§18); an incomplete one is
  already known to be short.
- **Reads run in parallel; verdicts and writes run serially, in queue
  order.** `_read()` fetches a PR's paths, its arm, and its mergeability
  `State` and touches nothing on the Sweep; `_decide()` turns a `State`
  into a verdict and performs the writes. The split exists because of §29:
  a verdict depends on `Sweep.moved`, the bases this sweep has already
  merged into, and that is only known once every earlier PR has been
  decided. Eight readers can run ahead; the one decider cannot. A PR is
  still judged whole or not at all -- a read in flight at the deadline is
  abandoned and its PR counted unreached, never half-filed.
- **Per-repo facts are read once per repo per sweep**: `allow_auto_merge`,
  the required checks on a base, the base's head. They were being re-read
  for every PR in the repo. Caching the branch head widens the window
  between "base read" and "merge" from seconds to minutes, and §29 is a
  rule about the base at the moment of the *write* -- so a real merge
  re-reads the head once, uncached, immediately before `pr merge`. That
  costs one read per merge, never one per PR, and the dry run does not
  pay it. A failed per-repo read is not cached: one blip must not become a
  repo's worth of NO VERDICT rows.

And the exit status: **a sweep that stops at its budget with zero verdicts
exits 3.** Zero (verdicts reached, complete or not) and one (what
`ci_watchdog` means by a measured blocker) already have meanings. `failed`
rows do not count as verdicts; they are the absence of one.

### 32. The watchdog read "the transport cannot answer" as "no CI".

`ci_watchdog.live_workflows()` listed workflow files with
`--jq '[.[]|select(.type=="file")|.name]'`, a form the REST transport's jq
subset did not model. §27 says an unmodelled form exits nonzero, and it did.
But `live_workflows()` treated a nonzero file listing as a 404 -- "the
directory is empty" -- so in REST mode every workflow was filtered out,
every run was discarded, and every repo in the fleet was filed as NOCI: a
plausible verdict, produced by a correct refusal one layer down being
rendered as a fact one layer up. The form is modelled now, with a selftest
case and a difftest form, and `live_workflows()` treats only a 404 as "no
files" -- any other failure keeps every run, failing toward noise rather
than toward a hidden breakage, as its docstring always promised. §27's
warning that the form only one caller issues is the one the differential
test will not cover held for a second time.

### 33. A free plan's 403 was read as GitHub not answering.

GitHub answers a branch-protection read on a private repo on a free plan with
403 "Upgrade to GitHub Pro or make this repository public". `sh_strict()` knew
one kind of no, the 404, so it raised, and every PR in such a repo became NO
VERDICT with "This run is incomplete" at the end of every sweep. That warning
is meant to be read, and Vivancedata/crm kept it lit for good. The 403 names
the plan, so it counts as the no it is: the PR reports "no required checks",
which is also true. Only that wording matches. A 403 for a rate limit or a bad
token is still GitHub not answering, and still raises.

## VIII. What was deliberately not done

- **The private control plane vendored these files until 2026-08-31.** The
  two copies were "kept in sync by `diff`", and nobody ran the diff:
  `classify_pr.py` had drifted 127 lines, and the transport in §26 existed
  only in an unmerged PR *there*. None of the drift was policy — it was owner
  wiring, cross-references and usage strings — which is the argument for a
  dependency rather than for better discipline. It consumes this package now,
  and both bugs in §27 and §28 were found by that consumer's first
  fresh-venv run, having been invisible for as long as the caller stood in a
  checkout with a working `gh`.
- **The live fixtures are empty here.** They ran against the author's PRs
  and belong to whoever operates the gate. The pure self-tests always run.
- **No branch protection on this repository.** It is single-author; the CI
  check is evidence, not a gate.
- **The two policy constants stay strict** (see §9).

## IX. Trust hardening (0.9.0)

### 34. Green was looser than it read.

Three readings of the check-runs endpoint counted as green when they were
not. `skipped` passed unconditionally, so a required test job that skipped
itself on a path filter cleared the gate having run nothing. A run with no
conclusion yet was neither "missing" nor "failed", so a check still in
progress fell through as green. And the endpoint pages at 30 and was read as
one page, with duplicate names resolved last-listed-wins, so a re-run could
be shadowed by the attempt before it. Now: every page; the newest run of a
name; `skipped` only where the repo says so (`may_skip`), and the ledger
records `green_by_skip` on any merge that rode on one.

### 35. `allow_auto_merge` is an assertion, and it can drift.

The gate trusted Phase 1's switch as proof that a real test gate existed. A
repo whose only required check was a security scan could merge on it. At
least one required check must now be a correctness gate, by the same
predicate the control plane uses (re-implemented here, not imported: the
control plane imports this package, so the import would run backwards).
When none is, the verdict is DRIFT — reported on its own, because the fix is
the repo's settings, not the PR.

### 36. The gate had no memory.

Whether a repo had already taken three gate merges today, which commit on a
base was the gate's, and whether one had been reverted were questions nothing
could answer, so nothing could refuse on them. The ledger is that memory —
one JSONL file with one writer, not the control plane's committed per-run
files, because a commit per sweep is the wrong cost for a record read every
half hour. The breakers read it: a daily cap per repo, a hold while the base
is red, and a pause on any revert of a gate merge that clears only when a
human lists the revert's sha in `merge_gate_ack_reverts`. A pause that
cleared on its own would let the gate put the reverted change's sibling
straight back.

### 37. `tests-only` was a claim about paths, and no denylist fixes that.

Deleting a failing test, adding `@pytest.mark.skip`, focusing a suite with
`.only` and loosening `conftest.py` all touch only test files, and each makes
the required check greener while proving less. The first fix read the patch
and matched skip idioms; review kept finding more (an aliased mark,
`raise SkipTest`, `__test__ = False`, a duplicate name that shadows a test, an
early `return` in a modified test). A denylist of ways to weaken a test is
never complete, so the rule is now structural: tests-only auto-merges only
when every file is NEW, is a test path, is not harness or config, and shares
no name with anything already in the repo. Any change to an existing test
goes to a human. The marker scan stays, as a second line on the new files.

The diff is read from the compare API for exactly `base_sha...head_sha`,
where `head_sha` is the single head read the merge is pinned to with
`--match-head-commit`. `pulls/{n}/files` describes whatever the head is
when it answers; a commit range cannot move under the reader.

## X. Evidence from the run (0.10.0)

### 38. A text scan cannot prove a test file runs to the end; a count can.

0.9.2 made tests-only opt-in because `os._exit(0)` reached through
`__import__`, `importlib` or `setattr` gets past any token scan, and pytest
then reports success having run nothing. What does catch it is the number of
tests that ran. So repos upload a `verify-report` artifact per tested commit,
and a tests-only merge needs one for the head and one for the base its checks
ran on: nothing failed, no stage vanished, no stage ran fewer tests or passed
fewer, and the total grew by at least the cases the diff defines. A file that
ends the run early cannot satisfy that — the tests after it never count.

Choices, each the strict side of a fork:

- **Newest run wins, as for checks.** An invalid newest report is not rescued
  by an older valid one on the same sha.
- **The commit in the report must equal the sha asked about, exactly.** A
  PR's `pull_request` run tests the merge ref; a report naming that sha, or a
  prefix, is no evidence. The base report must come from a run of the base
  branch, so a PR run that happens to share the sha cannot stand in for it.
- **"GitHub did not answer" is still not a finding.** An unanswered runs or
  download read is NO VERDICT (retry). A missing, expired or invalid report
  is an answer: no evidence, routed with the reason.
- **Read only for green PRs.** Before the checks finish there is no complete
  run to read, and routing a PR for lack of evidence while its CI is still
  running would label it for a human for nothing.
- **The new-case count is a lower bound.** `def test…` and `it(`/`test(` on
  added lines; parametrised cases only add to the real number. A file where
  none is found, or a language not read, makes the count unknown, and the
  bar falls back to "grew by at least one", never to zero.
- **`require_verify_evidence` is the weaker half, for every shape.** A
  dependency bump legitimately changes no test count, so only "no failure
  at head, no vanished stage" applies there.

The report is produced by the workflow that runs the code under test. It is
trusted as far as the step that writes it: derived from the runner's result
files after the tests, not writable by the tests themselves.

### 39. Evidence has a fixed origin, and counts need names (0.10.1)

A security review of 0.10.0 found two holes.

**Any run could supply the report.** 0.10.0 took the newest completed run on
the sha that carried a `verify-report`, from any workflow and any event, and
skipped over runs without one. So a second workflow, a `workflow_dispatch`
run or a failed run's artifact could stand in, and an older run could stand
in for a newer one that had none. Now `repos.yml` names the one workflow
(`verify_workflow`, a path), the event is fixed (`pull_request` for a head,
`push` on the base branch for a base), and only the newest completed run of
that workflow for that sha and event is looked at. It must have succeeded and
carry a valid report; if not, that is no evidence. Absent `verify_workflow`
is no evidence, not "any workflow": the strict default.

**Counts can stay level while tests are lost.** A new file that disables an
old test and adds one of its own keeps every count where it was; a skip
added at head moves a test from `passed` to `skipped`. So: `skipped` may not
rise per stage, and the report may carry `passed_ids` per stage (additive to
schema 1 — an old report without it is still valid). Where both sides carry
them, every base ID must pass at head, and the reason names the first one
missing. "New IDs >= new cases in the diff" needs no separate check: with
base IDs ⊆ head IDs, one ID per pass, no failures and no rise in skipped, the
count of new IDs is at least the growth in total tests, which is already
required. Without IDs on both sides the count rules apply, plus the skipped
rule. IDs are validated strictly (non-empty strings, sorted, unique, exactly
`passed` of them, at most 200,000 per report) and never go into the ledger.

**What remains.** The report is still produced by CI that runs the PR's own
code. A `pull_request` run executes the PR, and a PR can write any report it
likes or change the step that writes it — `verify_workflow` fixes which
workflow is asked, not what its code does at that commit. So this defends
against accidental weakening by an agent, not against a deliberately
malicious PR. A report produced outside the PR's reach (a `workflow_run`
from the default branch re-running the tests, or an external runner) would
close that; it was not built, and tests-only auto-merge stays opt-in per repo
for exactly this reason.

## XI. The reviewed path (0.11.0)

### 40. The allowlist made the owner the merge step for everything that matters.

The week of 2026-11-08 the fleet merged 119 PRs: 0 by the gate, 119 by a
person. Shapes cover lockfiles, tests and safe bumps; a feature PR is `mixed`
and routed, so every slice a producing loop finished waited for the one
reviewer, and the open-PR cap then stopped the loops. The owner's decision
(2026-11-15): a reviewer that is not them reads and the gate merges.

So a repo may opt in (`allow_reviewed`), and then a passing review of the
head stands in for the allowlist. Three things keep that from being "merge
whatever a model liked":

- **The review is bound to a commit.** It is a commit status, read for the
  sha `read_state()` read and `--match-head-commit` names. A label or a
  comment outlives a force-push; a status does not (the finance-owl#72
  lesson, §29, applied to reviews).
- **It adds a condition and removes one.** Required correctness checks, the
  fresh-base rule, the red-base hold, the daily cap, the revert pause and the
  per-repo pause all still apply. A red PR's review is never even read.
- **Content is a second opt-in.** §3's veto stays the default inside an
  opted-in repo; `allow_reviewed_content` is the owner saying a reviewer may
  publish for them there.

**What remains.** The reviewer and the author hold the same credential, so
nothing stops a run from passing its own work; the separation is that the
operator runs the review as a different job. And a review is a judgement, not
a proof: the breakers and the post-merge survival record are what catch a
wrong pass. A reviewer with its own token and a ruleset requiring its status
would close the first; neither exists on a personal account.

### 41. Reviewability is decided last, and a person's PR is reviewable too (0.12.0).

0.11.0's first sweep listed 2 PRs for review out of 27. Nine were tests-only
PRs that the opt-in or the veto (§37) had turned away: reviewability was
computed from the shape before those rules ran, so a declined tests-only PR
was neither mergeable by shape nor reviewable. It is now the last thing
decided: whatever the shape rules declined, a review can stand in for.

The owner then asked for the same path for PRs they open themselves. Until
now a person's PR was never in the queue, which was right while the only way
to merge was a shape: a human's work in progress must not land because it
happened to touch only a lockfile. On the reviewed path that objection goes.
So in an opted-in repo an owner's ready PR is in the queue, no shape merges
it, and a review does. Draft means "not yet", as it always did.

### 42. Where GitHub cannot hold required checks, the registry may (0.12.0).

§33 made the gate read a free plan's 403 as a real answer: this private repo
has no branch protection. True, and it meant every such repo was drift or
ungated forever, whatever CI it ran. `gate_required_checks` lets the registry
name the check-runs instead. GitHub does not enforce them; the gate grades
them at the head exactly as it grades GitHub's own list, and the gate is the
only thing that merges. A name that never reports is `missing` and blocks,
so a wrong declaration fails closed.

### 43. A shape is a claim about paths; someone can still read the diff (0.13.0).

From 0.11.0 the owner's reviewer read every PR off the allowlist, and nothing
read the ones on it: a lockfile, a patch bump, a new test file merged on
paths and version numbers alone. The owner asked that a reviewer read those
too (2026-11-24). `require_diff_review` makes that a condition a repo can
set. It is a second status context, not `merge-gate/review`, because what
stands behind it is a look at the diff, not a run of the change: if the two
shared a context, a cheap pass on a lockfile could one day satisfy the
reviewed path for a PR whose shape changed under a config edit. Because it
only adds a condition, a reviewer that is wrong in the permissive direction
leaves the gate exactly where 0.12 left it. For the same reason it is the
one gate field the registry's `defaults:` may set for every repo at once:
a default that can only add a condition cannot open anything by accident.

### 44. Being left out of the registry is not a setting (0.15.0).

An audit of 0.13.0 found the fleet default for the diff review reached only
the repos the registry listed. The gate sweeps every live repo its owners
have, so a repo nobody had registered yet merged its Dependabot PRs on shape
alone, in a fleet that had asked for a reader on all of them. The registry's
own docstring said an absent field was always the strict one; for this field
the absent value was "not required", and an absent entry skipped the default
too. Now one function turns an entry into settings and an unlisted repo is
that function on an empty entry, so the two cannot drift. The diff review is
owed until someone writes `false`: a registry that goes missing, or a
default that gets deleted, leaves the gate where it was or stricter. The
exception is the operator's own. Under a `defaults:` of `false`, a repo's
`true` is what holds it, and removing that line does release it.
`require_verify_evidence`, a pause and the caps stay brakes a repo adds:
requiring evidence from repos that upload none would stop every merge.

### 45. A name is not a repo (0.15.0).

The same audit: the registry is keyed by bare name and the gate asked it by
bare name, while the fleet spans a user and an org that each have a `ui`.
The org's entry said `owner:`, and the gate never read that field, so the
user's `ui` was on the reviewed path because the org's had opted in. The
lookup now takes the owner into account. An entry with no `owner:` keeps
meaning the first configured owner, because that is what the registry's
other readers already take it to mean and most entries are written that
way. What it may not do is answer for a second owner's repo of the same
name: nobody wrote down which of the two was meant, so the gate says so and
gives no verdict, which costs one line in the registry to clear. A key
cannot yet name `owner/repo`, so two repos of one name cannot both have an
entry; the one without reads as unregistered.

### 46. In a native repo the gate arms; GitHub merges (0.15.0).

Branch protection that requires `merge-gate/review` made the gate useless in
the repos that had it: the gate graded its own review context as a check
that never ran, so no PR reached the reviewers' queue, and on every sweep it
removed the arm a reviewer had set. `native_auto_merge` makes that setup the
supported one. The review contexts are verdicts, not CI, so they leave the
graded list. The gate arms instead of merging, because a second merger next
to GitHub's would race it.

What keeps a new push from merging on an old review is not the arm. GitHub
drops an arm only when someone without write access pushes or the base is
switched; a push from the fleet's own account keeps it. The statuses are per
commit, so the new head has no `merge-gate/review` and GitHub waits, but
only if protection requires that context. Hence the DRIFT verdict when it
does not, and the `--match-head-commit` on the arm for the push that lands
between the read and the write.

Brakes: a pause is applied to every armed PR, green or not, since an armed
PR merges by itself the moment its checks pass. The cap, a red base, an
unanswered revert scan, an unwritable ledger and failed evidence are applied
when the PR is green, which is when the gate reads them. Base freshness and
the allowlist stop the gate arming and do not remove someone else's arm:
GitHub does not enforce freshness unless protection says so, and the
reviewer's status is the judgment the allowlist stood in for. An arm that
is still waiting is recorded on each sweep, so the cap counts arms by PR.
An arm GitHub acts on after the sweep leaves no MERGED row; the revert scan
matches it by `Reverts owner/repo#N` or by head SHA.

### 47. Protection, not the registry, is the native switch (0.16.0).

With the flag as the only switch, turning a repo native took two changes in
a fixed order: the flag on the control plane's `main`, then protection. The
other order blocked every PR in the repo, and the flag edit is a registry PR
the gate never merges, so a person merged one a week. Protection that
requires `merge-gate/review` is the condition that makes an arm safe (46),
so it is the one fact worth reading: wherever it holds the repo is native.
The flag is kept for repos that set it, with its DRIFT check, so a flagged
repo whose protection is lost still holds rather than merging.

### 48. A job that never started is not a result (0.17.1).

On 2026-12-12 Actions stopped starting jobs on the owner's private repos for
billing. Every job still reported a check run, concluded `failure`, in three
seconds, with no steps. Read at face value that made every PR red and, through
the red-base hold, every repo's main broken, and the fix loop was sent after
tests that had not run. The run's annotation gives the reason, and the job
record shows no step ran and no runner was assigned; the gate requires both,
because a job's own code can write annotations and must not be able to call
its failure a refusal. On a head the check is missing, which blocks exactly as a
check that never reported does (§42), and nothing of the same name posted as a
commit status can take its place. On a base it is no evidence either way, so
it is not the "main is broken" that holds green PRs, though an earlier run of
the same name that did fail still is. The cost is one read per failed Actions
run and a second for a refused one, cached for the sweep.
