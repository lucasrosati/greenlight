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

`test_groups.py` has the cases of the guard of the groups in which CI runs this suite, `tests/ci/check_core_groups.py`, of the program that runs a group, `tests/ci/run_core_group.py`, and of the one that looks at what the browser tests did, `tests/ci/check_browser_tests.py`. It proves what CI may do and which checks it gives ([What CI runs](#what-ci-runs)).
`test_tickets.py` covers [tickets.md](tickets.md): the text of an Issue, its approval, dependencies, and the whole answer. GitHub is the `gh` shim. An "eligible" answer needs a ledger and a
`READY` record that Greenlight cannot have, so those tests hand them to the command, and one checks that without them there is no such answer. A bootstrap is killed at every point.
`test_leases.py` covers [leases.md](leases.md): real processes that compete for a lease, with the lock of the kernel and with the database alone; a kill and an error before and after every write of every operation, each followed by the recovery; a clock that
belongs to the test; every order of up to five events; and the whole way from the claim to the release with the synthetic GitHub, ledger and keys of `test_tickets.py`.
`test_worktrees.py` covers [worktrees.md](worktrees.md) with real repositories, whose operator has hooks and settings that leave a mark if they are used: what is made, who may, everything that makes a worktree stay, and a kill at the steps of making and of removing one.
`test_providers.py` covers [providers.md](providers.md). In the place of a provider there is a small program that carries out its prompt, so each test says what it does and answers. The processes are real: some do not want to end, leave their session or lose their
parents, and Greenlight, the supervisor and both are killed while they work. Around them there are processes of others that look the same, and each has to be there afterwards. A secret is put wherever a provider can put a text, and has to be in no file and no row of Greenlight.
`test_checkpoints.py` covers [checkpoints.md](checkpoints.md) with the same repositories and provider: every field of a checkpoint, every kind of change in a worktree, some thirty ways in which what is recorded can contradict itself, each step that can come next, and the core killed or without a disk before and after each write while a run is resumed.
`test_journal.py` covers [journal.md](journal.md): what every operation writes and that both are there or neither, ids, the same event twice, many processes at once, what cannot get into an event, and what a damaged one hides. Its class `Phases` has every transition of a run that is allowed and every one that is not, compared with the table of the [spec](spec/v1.md#history-phase-and-end): what takes a phase back, the one way out of `FAILED`, and that nobody comes back from an end.
`test_verification.py` covers [verification.md](verification.md) with small programs of `/bin/sh`: what a configuration can name, every way in which a command, a report or a picture says nothing, the matrix, that a copy is the commit and only that, also when a worker changed the objects of its repository, each thing that a verification depends on changed alone, evidence that was changed, is gone or is of somebody else, some twenty ways in which what is recorded can contradict itself, and a verification that was killed, was late or could not write. The commands are synthetic; the processes, the repositories and the supervisor are real.
`test_skills.py` covers [skills.md](skills.md) with synthetic skills: everything that a catalog, an entry, a name, a file or a text can have wrong, the layers, that every change is another configuration and ends an approval and a claim, who is given what, byte for byte, and that nothing else on the computer is read. Its class `Shipped` holds the skills that come with Greenlight, each version by its digest in `skills-golden.json`.
`test_dashboard.py` covers the server of [dashboard.md](dashboard.md), always as another process that the command started: who gets an answer, that nothing changes whatever is asked, each filter, what is unknown or damaged, and a stream that is lost again and again while somebody writes and the server is started anew.
`test_control_center.py` covers what it says of tickets, reviews, usage and evidence: that no finding of a real project is in any answer, that nothing of one project is in an answer about another one, also when both have the same number of a ticket, and what is outdated, gone or damaged. `test_sightings.py` covers what is written down of GitHub.
`dashboard_demo.py` is no test: it is the dashboard with synthetic projects, for a person or for the browser tests. It begins after half a minute or so.
`discovery-golden.json` pins the discovery of each fixture: change it only together with the rules.

```bash
PYTHONPATH=core:tests/core python3 -W error::ResourceWarning -m unittest discover -s tests/core -t tests/core
```

### The dashboard in a browser

`dashboard/tests/` has the browser tests of the pages, with `@playwright/test`, the only dependency there is, pinned in `dashboard/` and used by nothing else ([ADR-0004](adr/0004-control-center-local-read-only.md)):

```bash
cd dashboard
npm ci && npx playwright install chromium     # once
npm test                                      # one worker: there is one synthetic demo, and the tests follow each other
PICTURES=../docs/images npx playwright test --workers=1 pictures   # new pictures for docs/dashboard.md. Without PICTURES they stay in test-results/ until the next run
```

They go through the pages with the mouse and the keyboard, use every filter, look at seven widths from 320 to 1920 pixels in light and dark, watch a run happen, stop the server and start it again, hide the page, and put another registry in the place of the one that is shown. Every test fails if the page asks another address, asks with anything but GET, or the browser complains.

**CI runs all of them** in the job `dashboard`, on Ubuntu and with one worker. `tests/ci/check_browser_tests.py` then compares each test that is written in `dashboard/` with the report of Playwright, and the job fails if one did not run exactly once and pass: if it is skipped, focused, expected to fail, passes only when it is tried again, or is where Playwright does not find it. Playwright itself ends with 0 for most of these.
So a test is written as `test("text", …)` at the start of a line, and the job fails for any other call of `test`: `test.skip`, `test.describe`, a title that is put together. A loop goes inside of the test: nobody could say how often one around it has to run. A test in a comment counts as written too: delete it. On macOS they run where somebody starts them, and it is the same page. Three complete runs of the job in #56 took 76, 78 and 78 s of its 600.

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

`.github/workflows/ci.yml` gives fifteen checks when a pull request is opened or reopened, and on a push to it or to `main`. GitHub can start none, for example for a pull request with conflicts or because of `[skip ci]` in a commit message; a required check is missing then, and that is no success.

| Check | Machine | What it proves | Limit |
|---|---|---|---|
| `contracts` | Ubuntu | the structure of the contracts and their examples (`jq`). The validator and its 57 cases are in the core suite | 5 min |
| `lint` | Ubuntu | the scripts parse and pass shellcheck, the credential check works, the release notes can be extracted, and **every core test is in exactly one group, and the workflow is the one that was looked at** | 10 min |
| `harness-ubuntu` | Ubuntu, bash 5 | `lib/checks.sh`, the legacy runner end to end, the findings F2–F6 | 10 min |
| `harness-macos` | macOS, bash 3.2 | the legacy runner end to end, the findings F2–F6 | 15 min |
| `core-ubuntu (1)` to `(5)` | Ubuntu | one group of the core suite each | 15 min each |
| `core-macos (1)` to `(5)` | macOS, launcher under bash 3.2 | the same groups | 15 min each |
| `dashboard` | Ubuntu, Chromium | the pages of the dashboard on the synthetic demo, **every browser test once and in its first try** | 10 min |

The jobs are independent: each has its own machine, none needs another one, and one that fails does not stop the others. Only a machine can be missing, on macOS ([The groups](#the-groups)).

A push to a pull request cancels the run of the commit before it, whose checks then end as `cancelled`, which is no success. Only the checks of the last commit count. A run on `main` is never cancelled by another one.

### Checks to require

`main` is not protected yet, and nothing here changes that. Whoever protects it, or names checks in `REQUIRED_CHECKS`, has to name all fifteen, as GitHub shows them:

```text
contracts
lint
harness-ubuntu
harness-macos
core-ubuntu (1)
core-ubuntu (2)
core-ubuntu (3)
core-ubuntu (4)
core-ubuntu (5)
core-macos (1)
core-macos (2)
core-macos (3)
core-macos (4)
core-macos (5)
dashboard
```

- **None of them stands for another one.** Whoever required the twelve of #52 has to add `dashboard`: no other one opens the page. The core suite is divided among the groups, so whoever required the four groups of #52 or the three of #48 has to add `core-ubuntu (5)`, `core-macos (5)` and the ones before them: a part of the tests runs only there. `lint` ran the whole core suite and the harness until #48, and `harness-macos` ran the core suite until #37. Whoever required only those has to add the others.
- `lint` has to be one of them: only there the guard runs whatever the groups are.
- A check that is required and does not come keeps a pull request from being merged. So the names change in the ruleset and in the workflow together. `test_groups.py` compares this list with the workflow.
- GitHub also has to require them from the GitHub Actions app, and the branch to be up to date ([ADR-0005](adr/0005-separation-of-powers-and-autonomy-gate.md)). That is a decision of the owner, and is made on GitHub.

### The groups

A group is a list of files, `modules`, in the workflow. There is one list for both systems. The groups are made for macOS, which takes about three times as long. The times are of the tests alone: for each file the median of three runs of 26 December, of #76, of `main` after it and of #82 (`test_review` was only in the last one). The groups were divided anew for that file in #81. There are five groups since #69: with four, a group passed two thirds of its limit on a slow machine, and they were even, so that moving files did not help any more.

| Group | Files in `tests/core/` | macOS |
|---|---|---|
| 1 | `test_providers` (319 s), `test_isolation` (92), `test_config_cli` (65), `test_executables` (42) | about 519 s |
| 2 | `test_verification` (326 s), `test_policy_verification` (78), `test_doctor` (60), `test_integrity` (54), `test_discover`, `test_schema` (2 together) | about 519 s |
| 3 | `test_review` (387 s), `test_dashboard` (92), `test_bootstrap_cli` (33), `test_lifecycle` (7) | about 519 s |
| 4 | `test_onboarding` (254 s), `test_journal` (124), `test_leases` (72), `test_worktrees` (45), `test_skills` (23), `test_paths` (2) | about 519 s |
| 5 | `test_checkpoints` (270 s), `test_approval_model` (102), `test_tickets` (89), `test_registry_cli` (35), `test_groups` (19), `test_canon`, `test_policy` (4 together); and since #89 `test_control_center` (about 100, by its time on another computer) and `test_sightings` (1) | about 620 s |

The same tree can take a third longer from one run to the next, because the machines differ: in those runs a whole job took between 423 and 620 s, of 900.

- **A new test file** goes into the group that takes the least time. Until it is in one, `lint` fails and names it; the same if a file is in two groups, or if a name in a list is no file.
- **The rest of the workflow is held by its digest.** GitHub counts a job or a step that was skipped as passed, and there are many ways to skip one: a condition, an extra entry in the matrix, a job that waits for another. So the guard does not look for them. It fails for any change of `ci.yml` outside the lists of files, also a harmless one (if CI starts at all: with another `on:` the required checks do not come, and that keeps a pull request from being merged),
  and says the new digest. Whoever changes the workflow looks at whether every job, step and test still runs, and then writes the digest into `tests/ci/check_core_groups.py`.
- **The tests are in `tests/core/test_<name>.py`,** and the name is one that Python can import. `lint` fails for a test in any other file of `tests/`, of `core/`, or directly in the root, because unittest says nothing about a file that it does not find.
- **Every `def test…` in the files of a group has to run, once.** `tests/ci/run_core_group.py` runs a group, and compares what is written with what began. unittest says nothing about a copy whose name was not changed, a class that is no test case, or a test that runs again in another class or file.
  A test that is deleted, or gets a name that does not begin with `test`, is not noticed: whoever reviews the change sees it.
- **The classes of a group run at the same time,** in as many processes as the machine has cores, at least two and never more than four. The times in the table are of tests that run one after another, so a job takes less. The tests of one class still follow each other in one process. So a test cannot count on being alone on the computer: what it looks at has to be its own, and a limit of time has to leave room.
  A process that is done with a class takes the next one, and a class cannot be divided: the longest one is the least that a group can take. While they run, the log has one line for each test that began; what the tests say comes when all processes have ended. A process that does not come to its end fails the group, and so does one that ends with anything but 0, also after its last test. Each is a new Python that loads the files itself, and no fork, because on macOS a fork cannot do everything that a program can (#58). Each looks at the disk. When it is lost in one of them, or the program that waits for them is gone, no other test begins in any.
- **A skipped test fails its group,** because unittest counts it as passed. A few have nothing to test on one of the systems. Those are named in `run_core_group.py`, and none is there for both systems. The same for a test that is expected to fail, or that ends the program, also with 0.
- When a group takes more than two thirds of its limit, move files between groups, or add a group. A file cannot be divided: `test_review` alone takes about three quarters of its group. A new group is two new checks, and has to be required too.
- GitHub runs at most [five macOS jobs](https://docs.github.com/en/actions/reference/limits) of an account at the same time, whatever the repository, and one run of CI has six since there are five groups. When all five machines are taken, the next job waits until one is free. With one run that is one job, and with two runs at once it is more. The jobs on Ubuntu do not wait for that, and the wait does not count in the limit of a job.
- No job has more than a read-only token, none leaves it in the checkout, and the only action that is used is `actions/checkout`, by its commit. `test_groups.py` says so if that changes.

### What comes from outside

Only the job `dashboard` installs something, and only for the time of the job. Nothing that it makes is uploaded.

| What | From | What holds it |
|---|---|---|
| `@playwright/test` and its two parts | npm | the exact version in `dashboard/package.json`, and the sha512 of each in the lock file. `npm ci --ignore-scripts`: none of them runs a script of its own. `test_groups.py` fails for one without a digest, or from another place |
| Chromium, without a window, and the `ffmpeg` that comes with it | the servers of Playwright | the builds that this version of Playwright names. Playwright does not look at the bytes, so the workflow has the sha256 of all files, and nothing of them runs before that is compared. The files of Chromium are, byte for byte, the ones that Google publishes. `ffmpeg` is a build of Playwright, which nobody else publishes; it is for videos, and no test makes one |
| Node, npm and the libraries that Chromium needs | the machine of GitHub (`ubuntu-latest`) | nothing. It is the machine that also gives bash, git, jq and Python to the other jobs. There is no second action for it, and no `apt` |

- **When a server does not answer,** both programs try again by themselves, for `ffmpeg` also at the two other addresses that Playwright has, and then the job fails. There is no cache and no way around the browser. Run the job again when they answer.
- **For another version of Playwright,** change it in `dashboard/` with `npm install --save-dev --save-exact --ignore-scripts @playwright/test@<version>`. If any file of the browser is another one, the job then fails and prints the new sha256. Do not copy it from there: make it on another computer, as below, and compare the files of Chromium with the ones of Google. Then write it into the workflow, and the digest of the workflow into its guard.

```bash
cd dashboard && npm ci --ignore-scripts
export PLAYWRIGHT_BROWSERS_PATH="$(mktemp -d)" PLAYWRIGHT_HOST_PLATFORM_OVERRIDE=ubuntu26.04-x64   # the files for Linux, also on a Mac
npx --no playwright install --only-shell chromium   # it says the version of Chromium
cd "$PLAYWRIGHT_BROWSERS_PATH"
find . ! -type d ! -path './.links/*' -print0 | LC_ALL=C sort -z | xargs -0 shasum -a 256 | shasum -a 256   # for the workflow
curl -fsS -o google.zip "https://storage.googleapis.com/chrome-for-testing-public/<version of Chromium>/linux64/chrome-headless-shell-linux64.zip"
unzip -q google.zip -d google && diff -r google/chrome-headless-shell-linux64 chromium_headless_shell-*/chrome-headless-shell-linux64 && echo the same
```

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
