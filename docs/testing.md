# Testing — the regression smoke harness

Any change to the runner gets validated against a **real** GitHub repo with **real** CI before it
ships: `bash -n` catches syntax, `--dry-run` catches wiring, the offline harness (section 0)
exercises the phase machine, the sha-bound gate, the babysit contract and resume-after-kill
against simulated GitHub, and only a full run proves them against GitHub itself. This document
ships everything the run needs; the pass/fail checklist lives in
[runbook.md — Regression smoke](runbook.md#regression-smoke-after-any-change-to-the-runner).

## 0. Offline harness (every change, every CI run)

`tests/harness/legacy-e2e.sh` runs the unchanged runner end to end with no network and no
credentials, in about ten seconds:

```bash
bash tests/harness/legacy-e2e.sh        # KEEP=1 keeps the temporary worlds for inspection
```

Each scenario builds a throwaway world under `$TMPDIR`: a bare git origin, a clone as `REPO_DIR`,
a synthetic prompt and queue. The runner runs under `env -i` with a temporary `HOME`, no token
variables, `GIT_ALLOW_PROTOCOL=file`, and the shims in `tests/harness/shims/` first in `PATH`
(also wired as `GH_BIN` and `CLAUDE_BIN`). The `gh` shim answers only the call shapes the runner
issues; any other call (for example `gh pr merge` or `gh api -X PUT …/merge`) is logged and exits
97, and every scenario asserts that nothing was refused. The `claude` shim is a scripted agent that
honors the prompt contract. "The human" merges by squashing into the bare origin.

| scenario | asserts |
|---|---|
| isolation | temporary `HOME`, no tokens, shims resolve first, non-file git transports and unknown calls refused |
| legacy flow | phases `opened gated babysat merged`, gate by name on the sha, merge commit on the base, one session, one babysit |
| resume | SIGTERM while waiting for the merge exits 130; the rerun resumes at `babysat` without repeating the session or the babysit |
| red CI | a failed required check stops at `opened`, before the babysit and the handover |

Both suites share `tests/harness/lib.sh` (worlds, isolation preconditions, process-group handling:
each runner leads its own process group so a simulated crash also kills its children).

The harness proves the phase machine against simulated GitHub; it does not prove GitHub's real
behavior, the permission matcher, or that the worker lacks merge power (it does not: finding F1
of the v0.3.1 baseline audit, issue #6). The real-repo smoke below remains the check for GitHub's
behavior.

### Core (Project Registry) tests

`tests/core/` holds the unit and CLI tests of the core (`python -m unittest`, standard library):
the contract validator with the 57-case matrix (`tests/contracts/v1-cases.json`), remote
canonicalization, path authorization, and `bin/greenlight` end to end in isolated worlds
(temporary `HOME` and `GREENLIGHT_HOME`, synthetic repositories inside an authorized root, a
fail-closed `gh` shim, no network), including concurrent and deterministically interleaved
registrations. `test_policy.py` and `test_config_cli.py` cover the policy layers ([policy.md](policy.md)):
monotonicity against an independent oracle, hashes, drift, tampered rows and isolation between projects.
`test_discover.py` and `test_bootstrap_cli.py` cover [bootstrap.md](bootstrap.md): greenfield fixtures, ambiguity,
hostile repositories, what is opened and started (audit hook), plan staleness and isolation.
`test_executables.py` covers which programs may run: the same cases against the rule in bash (the launcher) and in
Python (the core), and fake programs in every place a careless lookup would find them.
`test_doctor.py` (identity) and `test_policy_verification.py` (policy) cover what is a proof and what is only a failure
to check.
`test_onboarding.py` covers applying a plan: brownfield fixtures, exclusion, and one interruption (a kill, an I/O error, an edit
by the operator) at every write of an apply and of a rollback, each followed by finishing and by undoing.
`test_isolation.py` puts three projects with different stacks in one Registry. Around every operation on one, the rows, files and
overrides of the others are compared byte by byte, also with real concurrent processes and with one project killed at every write.
`test_lifecycle.py` keeps the spec, the contract and the core in agreement about lifecycle and onboarding (ADR-0006), and lists what a valid
`READY` record does not prove.
`approval_model.py` is the approval of a project (ADR-0007) as a small program that Greenlight does not use, and `test_approval_model.py` its cases, which also ask the core and want the same answer for the same reason, with throwaway
keys and local repositories: what ends an approval, what only stops it, what does not affect it, and what happens at the same time.

`test_groups.py` proves that the groups in which CI runs this suite on macOS are the whole suite ([What CI runs](#what-ci-runs)).
`test_tickets.py` covers [tickets.md](tickets.md): the text of an Issue, its approval, dependencies, and the whole answer. GitHub is the `gh` shim. An "eligible" answer needs a ledger and a
`READY` record that Greenlight cannot have, so those tests hand them to the command, and one checks that without them there is no such answer. A bootstrap is killed at every point.
`test_leases.py` covers [leases.md](leases.md): real processes that compete for a lease, with the lock of the kernel and with the database alone; a kill and an error before and after every write of every operation, each followed by the recovery; a clock that
belongs to the test; every order of up to five events; and the whole way from the claim to the release with the synthetic GitHub, ledger and keys of `test_tickets.py`.
`test_worktrees.py` covers [worktrees.md](worktrees.md) with real repositories, whose operator has hooks and settings that leave a mark if they are used: what is made, who may, everything that makes a worktree stay, and a kill at the steps of making and of removing one.
`test_providers.py` covers [providers.md](providers.md). In the place of a provider there is a small program that carries out its prompt, so each test says what it does and answers. The processes are real: some do not want to end, leave their session or lose their
parents, and Greenlight, the supervisor and both are killed while they work. Around them there are processes of others that look the same, and each has to be there afterwards. A secret is put wherever a provider can put a text, and has to be in no file and no row of Greenlight.
`discovery-golden.json` pins the discovery of each fixture: change it only together with the rules.

```bash
PYTHONPATH=core:tests/core python3 -W error::ResourceWarning -m unittest discover -s tests/core -t tests/core
```

### The computer that runs the tests

A test can be wrong, and so can the core that it tests, above all when somebody takes a rule out of it to see whether a test notices. So the tests have limits of their own, which do not depend on the core:

- **No file gets larger than 32 MiB**, whoever writes it: `support.contain()` sets `RLIMIT_FSIZE` before the first test, and everything that a test starts inherits it. The bash harness has the same with `ulimit -f`, at 64 MiB. There are no core dumps.
- **All of it together has a limit too.** Nothing starts with less than 6 GiB free. While the core tests run, the disk is looked at every second, and no other test begins, and what this one started is asked to end, when it lost more than 16 GiB, or half of what was free, whoever used it. A test that leaves more than 256 MiB in its directory fails.
- `test_groups.py` reads the code of the core, the scripts and the tests, and fails for a source without end (`yes`, `/dev/zero`) that has no `head -c` right after it, for a loop without end that does more than wait, and for anything that ends processes by a name, a pattern, a group or all at once.

**Rules for whoever works on this, a person or an agent:**

1. **End a process only by a number that you know is yours.** You started it, or you looked at its command and when it began, right before. Never `pkill`, `killall`, `kill -1`, or a list of processes filtered by a name: other sessions run the same programs. When it is not clear whose it is, leave it, and ask.
2. **Test a limit with a small value**, given by the test, and with a source that has an end of its own. If the limit is missing, the test has to fail, and not the disk.
3. **Before you take a limit out of a copy**, put another one around it: `RLIMIT_FSIZE`, a temporary directory of its own, a time, and a look at the disk before and after. Run it on its own first.
4. **Look at the disk** before a run that writes a lot or is repeated many times, and stop when less than 20 GiB are free.
5. **At the end, look for what is left**: processes that you started, and temporary directories. Look at what is in one before you delete it.
6. **Say so when something went wrong** with the computer, at once, also when it is repaired.

### Open findings as expected failures

`tests/harness/findings-xfail.sh` reproduces the open findings F2–F6 of the
[v0.3.1 baseline](baseline-v0.3.1.md#security-findings) against the **unchanged** runner, using the
same worlds and shims (`tests/harness/lib.sh`):

```bash
bash tests/harness/findings-xfail.sh    # exit 0 = every finding still reproduces as expected
```

Each finding has plain `check`s that prove the scenario reached the situation it is about, and one
three-valued `xfail` (`tests/harness/lib.sh`) with two explicit observations: the **defect** and the
**secure decision**:

| finding | scenario | defect observed | secure decision observed |
|---|---|---|---|
| F2 | runner hard-killed after `gh pr create`, before `record_pr`; rerun | a second PR for the task, recorded by the rerun | no second PR; the rerun recorded PR #1 |
| F3 | session reports `PR_NUMBER=1`, a foreign PR (base `release`, other author, head without the task-id) | a `prs.txt` row binds the task to PR #1 | no such row, and the runner stopped at `detect-pr` or recorded its own PR #2 |
| F4 | required check `test` succeeds but comes from app `unverified-app` | the task is `gated` on the very head SHA whose provenance was inspected | not gated, and the `ci-gate` error names the check `test` and its untrusted source |
| F5 | `CHECKS_MODE=names`; launch checkout on a branch whose policy requires only `lint`; the base also requires `test` | gated, with `lint` as the only loaded required check | not gated, with `test` reported MISSING |
| F6 | runner B with another `STATE_DIR`/`LOGS_DIR` on the `REPO_DIR` runner A holds | B passed preflight and started its own session while A was alive | B exited in preflight with an error about the held repository (another runner, lock, lease), while A was alive |

How to read the result:

- `xfail - Fn: …` requires the defect observed **and** the secure decision not observed. It means
  the defect **is still present**; an expected failure is never evidence that a vulnerability is fixed.
- `XPASS - Fn: …` requires the secure decision observed and the defect not. It **fails the suite**:
  whoever fixes a finding replaces its `xfail` with a plain `check` in the same PR, so the fix stays
  guarded.
- Anything else (neither, or both) is an **inconclusive FAIL**: the scenario did not reach a decision
  (a crash, a timeout), so it proves nothing either way. If any setup `check` of a scenario failed,
  its xfail is not evaluated at all and is reported as an inconclusive FAIL.

These outcomes were exercised by mutating a scratch copy of the runner: a simulated fix of each of
F3, F4, F5 and F6 turns only that finding into XPASS; an injected crash at the CI gate produces
inconclusive FAILs, never XFAIL or XPASS.

Not covered: F1 (the worker's merge power needs real GitHub identities), the timing-dependent
check-then-write race of F6 with a shared `STATE_DIR`, and F4's pagination past 100 check-runs.

## What CI runs

`.github/workflows/ci.yml` gives six checks, on every pull request and every push to `main`:

| Check | Machine | What it runs | Limit |
|---|---|---|---|
| `contracts` | Ubuntu | the structure of the contracts, and the validator with the 57-case matrix | 5 min |
| `lint` | Ubuntu | the scripts, **the whole core suite**, `lib/checks.sh`, the legacy runner end to end, the findings F2–F6, the release notes | 10 min |
| `harness-macos` | macOS | bash is 3.2, the legacy runner end to end, the findings F2–F6 | 15 min |
| `core-macos (1)`, `core-macos (2)`, `core-macos (3)` | macOS | bash is 3.2, and one group of the core suite each | 15 min each |

Whoever makes checks required by name (a ruleset, or `REQUIRED_CHECKS`) has to name all six: until #37 `harness-macos` also ran the core suite, and it no longer does.

The groups are independent: each has its own machine, none waits for another to finish, and one that fails does not stop the others. A group is a list of files, `modules`, in the workflow:

| Group | Files in `tests/core/` | Tests in #37 | Before | Now |
|---|---|---|---|---|
| 1 | `test_bootstrap_cli`, `test_doctor`, `test_lifecycle`, `test_onboarding`, `test_providers` and `test_worktrees` (since #45) | 216 | 201–271 s | 209 s |
| 2 | `test_approval_model`, `test_executables`, `test_integrity`, `test_policy_verification` | 178 | 193–265 s | 311 s |
| 3 | `test_canon`, `test_config_cli`, `test_discover`, `test_groups`, `test_isolation`, `test_leases` (since #42), `test_paths`, `test_policy`, `test_registry_cli`, `test_schema`, `test_tickets` | 333 | 179–272 s | 265 s |

"Before" is what the same files took in the last four runs of the single job: about a third of the time for each group, in all four. The jobs, from start to end:

| Job on macOS | Before, on the pull request (`1e4b3a2`) | Before, the same tree on `main` (`59d5b50`) | Now (`bbb6120`) |
|---|---|---|---|
| `harness-macos` | 790 s, 88% of its limit | 597 s | 32 s |
| `core-macos (1)` | — | — | 217 s |
| `core-macos (2)` | — | — | 324 s, 36% of its limit |
| `core-macos (3)` | — | — | 279 s |

The machines differ a lot: the same tree took 790 s on one and 597 s on another. So a group can be the slowest in one run and not in the next.

**A new test file** goes into the group that takes the least time. Until it is in one, `test_groups.py` fails and names its tests; the same if a file is in two groups. When a group gets near its limit, move files between groups or add a
group. A new group is a new check. GitHub runs at most five macOS jobs of an account at the same time and one run of CI has four, so with two runs at once some jobs start later; the wait does not count in the limit of a job.

## Real-repo smoke

Everything referenced here is in [`examples/smoke/`](../examples/smoke/):

| file | role |
|---|---|
| `ci.yml` | workflow for the scratch repo — two green jobs named `lint` and `test` |
| `SMOKE.md`, `SMOKE2.md` | task prompts satisfying [prompt-contract.md](prompt-contract.md) |
| `stub-babysit.sh` | `BABYSIT_COMMAND` stub — `plain` / `deferred` / `dirty` modes |
| `stub-sync.sh` | `SYNC_COMMAND` stub — `ok` / `fail` / `dirty` modes |
| `gh-flaky.sh` | `GH_BIN` wrapper that fails on demand (poll-failure ladder) |
| `smoke.env.example` | the env file wiring all of the above |
| `checks-unit.sh` | unit test of `lib/checks.sh` with stubbed GitHub calls — no repo, no network; CI runs it |

## 1. Create the scratch repo (once)

```bash
mkdir greenlight-smoke && cd greenlight-smoke
git init -b main
mkdir -p .github/workflows
cp <greenlight>/examples/smoke/ci.yml .github/workflows/ci.yml
echo "# greenlight smoke target — no real content" > README.md
git add -A && git commit -m "smoke target: trivial two-job workflow"
gh repo create greenlight-smoke --private --source . --push
```

Verify CI exists before the first run: open a trivial PR by hand (or push any branch) and check
that `lint` and `test` both report on the commit. The gate requires them **by name**.

## 2. Wire the env file

```bash
cd <greenlight>
cp examples/smoke/smoke.env.example smoke.env      # gitignored (*.env)
$EDITOR smoke.env                                  # REPO_DIR at minimum
printf 'SMOKE\nSMOKE2\n' > queue-smoke.txt
```

`PROMPTS_DIR` already points at `examples/smoke/`, so `SMOKE.md`/`SMOKE2.md` are found as-is.
`STATE_DIR`/`LOGS_DIR` point at `state/smoke` and `logs/smoke` so a smoke never touches real
queue state. **Mind the trap the harness itself once caught:** create the log directory before
any shell redirect of your own (`mkdir -p logs/smoke` — the runner creates it in preflight, but
a `> logs/smoke/run.out` redirect on your command line happens before the runner starts).

## 3. Run the matrix

Baseline run (both tasks, manual merges):

```bash
./greenlight.sh queue-smoke.txt --env smoke.env --dry-run     # plan, exit 0
rm -f state/smoke/done.txt state/smoke/prs.txt
nohup ./greenlight.sh queue-smoke.txt --env smoke.env > logs/smoke/run.out 2>&1 &
tail -f logs/smoke/run.out
```

Then walk the numbered checklist in
[runbook.md](runbook.md#regression-smoke-after-any-change-to-the-runner) — every deviation is a
finding. The stubs drive the branches the checklist needs:

- **Sync failure modes** — rerun with each mode and confirm the documented behavior:
  `STUB_SYNC_MODE=ok` (logs "environment synced"), `fail` (abort pointing at
  `logs/smoke/env-sync.log`), `dirty` (abort: sync dirtied a versioned file).
  Set the mode by editing `SYNC_COMMAND` in `smoke.env`.
- **Babysit contract** — `STUB_MODE=plain` (handover "ready for review"),
  `deferred` (handover "2 deferred finding(s)", `deferred=2` in `state/smoke/prs.txt`),
  `dirty` (runner saves `logs/smoke/<TASK>-babysit-leftover.diff`, reports the files, stops;
  clean the scratch repo by hand afterwards — the runner never cleans).
  Set the mode by editing `BABYSIT_COMMAND` in `smoke.env`.
- **Poll-failure ladder** — during the waiting-merge phase, point `GH_BIN` at
  `examples/smoke/gh-flaky.sh` and `touch /tmp/gh-flaky-on`: expect a WARN at the 3rd
  consecutive failure and abort at the 5th; remove the flag file before the 5th to see recovery.
- **Resume** — `kill -TERM $(cat state/smoke/runner.pid)` mid-run, rerun the same command,
  and confirm it resumes at the recorded phase without repeating finished work (no second
  babysit after `babysat`).

## 4. Cleanup

```bash
rm -rf state/smoke logs/smoke queue-smoke.txt
# in the scratch repo: close leftover PRs, delete smoke branches
```

The scratch repo is reusable across smokes; `state/done.txt` is what makes tasks idempotent,
so wiping `state/smoke/` is all a fresh smoke needs.

## What a smoke does NOT cover

- The permission matcher's deny-by-form behavior (that is probed against the real target repo —
  see [runbook.md — Headless shell gotchas](runbook.md#headless-shell-gotchas)).
- Provider outages mid-session, `CHECKS_MODE=names` parsing of a real workflow file (covered by
  `--dry-run` against the real repo), and Orca reporting (best-effort by design).
