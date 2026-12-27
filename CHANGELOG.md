# Changelog

## Unreleased

- **Added (#91, C5)** — `greenlight memory salvar` and `greenlight memory retomar` export and check short private notes for a selected run. Replay uses the Journal and event IDs. A missing or conflicting record stops recovery. The commands never select an operational next step. See the [local procedure](docs/private-checkpoints.md).

- **Added (#89, C4):** the Control Center has a page for tickets (each Issue with its pull requests, its last run, and what its verification and its review said) and one for reviews (provider, verdict, severities, how long it took, and what each depends on). The timeline of a run shows the implementation, the verifications, the reviews and the checkpoints. Tokens and cost of the implementation and of the reviews are counted apart, and what is not known is never 0. There are filters for the ticket and for the verdict.
  A result that something newer took the place of, and evidence that is gone, say so. **What a reviewer found is shown of synthetic projects only,** by the page and by its API (#57). The core can write down what was seen of an Issue or of a pull request on GitHub, and when. No command does that yet, and nothing is decided by it. See [docs/dashboard.md](docs/dashboard.md) and [ADR-0014](docs/adr/0014-what-the-dashboard-may-show-of-github-of-evidence-and-of-a-model.md).
  The database gets one table, with the first command that opens it to write. An older dashboard shows the new events as damaged. `schemas/v1`, the spec, the policies and the legacy runner are unchanged. It is still only for this computer, read-only and without a control.
- **Added (#81, C3):** the Independent Review Engine, in shadow mode, as a part of the core that **no command uses yet**. After a verification that holds, the provider that the configuration names as reviewer, and never one that implemented the work, is given one text: the pinned skills, the approved ticket, what the verification says, and the change. It has no tools, runs in an empty directory, and answers in a closed form with a verdict and findings. What is missing, cut off, contradictory or over a limit is `UNKNOWN`.
  No opinion changes a verification. A failure is of the work, and is not asked again until it passes. A review has a manifest, evidence, the phase `REVIEWING`, events and a checkpoint `REVIEWED` that authorizes nothing. The findings are kept with the private evidence of the run, and nowhere else. No real host has a reviewer (#47). This is revision 9 of the [spec](docs/spec/v1.md#122-review), with [ADR-0013](docs/adr/0013-a-reviewer-has-no-tools-and-its-answer-is-an-opinion.md).
  The database gets two tables. `schemas/v1`, the policies and the legacy runner are unchanged. See [docs/review.md](docs/review.md).
- **Added (#68, C2.1):** a ticket says which check shows which acceptance criterion, in a section `Verification` with one line for each (`- AC1 unit, types`, or `- AC2 none`), and its signed approval names that. It names checks of the configuration and brings none: one that the project does not have is refused before work is taken. The claim records it, and the manifest, the matrix and the control center go by that. `none` is `UNKNOWN`, and so is every criterion of a claim from before this.
  An Issue without the section is not a ticket any more. This is revision 8 of the [spec](docs/spec/v1.md#issues-that-are-tickets), with [ADR-0012](docs/adr/0012-the-ticket-says-what-shows-each-criterion.md): it ends approvals that name revision 7, and there are none. The database gets one table. `schemas/v1` and the legacy runner are unchanged, and it is all still in shadow mode.
- **Fixed (#68):** the adapter `tests` said `PASS` for a report with an error, a failure or a skip outside of a test, and for tests that say only by a word that they failed or did not run. And it said `UNKNOWN`, which can be asked again, for reports that show a failure next to something else that is wrong: counts that do not add up, an exit above 125, a part that cannot be read. A test passes now only if nothing says otherwise, and a failure that was seen is `FAIL`. The format that is read is written down: an element that is not in it, and a number of `tests` that does not agree with what is there, are `UNKNOWN`.
  A report is read in the encoding that it names, and a page that a test printed does not make it unreadable. What was verified by the rules before is verified again. See [docs/verification.md](docs/verification.md#how-a-check-is-read).
- **Added (#65, C2):** the Verification Engine, in shadow mode, as a part of the core that **no command uses yet**. A verification is of a commit, in a clean copy whose content is proved to be what the commit names, by commands that the configuration names (`add_verification` in a profile or in the overrides, which can only add them) and by nobody's opinion. Each acceptance criterion is `PASS`, `FAIL`, `UNKNOWN` or `SKIPPED`, and what is not known, took too long or is not there never counts as a success.
  A manifest names everything that the answer depends on. It holds only while that is the same and its evidence is what it was, and this is worked out each time. Evidence is kept by SHA-256 for each project and run, without output, reports or names of tests. Work that is not committed gets a diagnosis and never a verification. A `VERIFIED` checkpoint is written with the end of a verification that passed, and authorizes nothing. A failure is not asked again until something changed, and then a person decides.
  No real host has a runner for the checks (#47), and nothing says yet which check shows which criterion, so nothing real can be started or verified. The control center shows verifications. This is revision 7 of the [spec](docs/spec/v1.md#121-verification), with [ADR-0011](docs/adr/0011-verification-is-of-a-commit-and-by-approved-commands.md). A configuration without checks keeps its hashes. The database gets two tables, with the first command that opens it to write. `schemas/v1`, the policy documents and the legacy runner are unchanged. See [docs/verification.md](docs/verification.md).
- **Added (#63, C1):** skills, the texts on how to work that a provider is given with its prompt, as a part of the core that **no session uses yet**. `skills/catalog.json` has each version with its source, licence, roles, stages and the SHA-256 of every file, and five small original ones for implementation, TDD, verification, review and retrospective. What is in force goes into a configuration when it is applied; profile and overrides can only take away. It is a part of `policy_hash` and `effective_config_hash`, so another skill is another configuration, and ends the approval and the claims of the one before.
  Configurations from before have none, and keep their hashes and their history. `greenlight skills list` and `skills show` say what there is and what a provider would be given, with a manifest of exact versions and hashes. A skill gives no permission, nothing in one is run, and none is read from HOME or from a target repository, downloaded or updated by itself. `doctor` blocks a project whose pinned skill is not what it was. An older Greenlight refuses a project that was configured with skills. `schemas/v1`, the spec, the policy documents, the approvals and the legacy runner are unchanged. See [docs/skills.md](docs/skills.md).
- **CI:** a push to a pull request cancels the run of the commit before it, which held up to five macOS machines for a result that nobody waits for. Runs on `main` are never cancelled by another one. The thirteen checks and what they run are the same.
  See [docs/testing.md](docs/testing.md#what-ci-runs).
- **CI (#85):** a group of the core suite runs its classes in up to four processes at once instead of one after another. The workflow, the fifteen checks and the tests are the same, and a group still fails if a test that is written did not run exactly once.
  See [docs/testing.md](docs/testing.md#the-groups).
- **CI (#56):** the browser tests of the dashboard run in CI, as §15 of the spec says. There are thirteen checks: `dashboard` is new and has to be required too. It runs on Ubuntu only, and the other twelve prove what they did. All 21 tests run with one worker, and the job fails if one that is written did not run once and pass, in its first try. It installs `@playwright/test` from the lock file, without scripts, and the Chromium that this version names, which is compared with its sha256 before it runs. No action, token, upload or cache is added.
  See [docs/testing.md](docs/testing.md#what-comes-from-outside).
- **CI (#69):** the core suite runs in five groups on each system instead of four, so there are fifteen checks: `core-ubuntu (5)` and `core-macos (5)` are new and have to be required too. The groups are divided anew by the times of four runs, because one of four passed two thirds of its limit on a slow machine. The other thirteen checks keep their names, their limits and what they prove, and every core test is in one group on each system, as before; the few that have nothing to test on one of them are still the same.
  A run has six macOS jobs now, and an account five machines at a time. See [docs/testing.md](docs/testing.md#the-groups).
- **Added (#54, B5):** the Event Journal, and the first version of the Control Center. Every operation of the core that changes a project or a run now writes its events in its own transaction: both, or neither. Ids only grow, the same fact has one event, and nothing is changed or deleted. A payload has known keys only, and values that are numbers, identifiers or known words, so no reason, path, name or output can get in.
  `greenlight dashboard start` serves a page on 127.0.0.1 with the projects, the runs and their timelines, the Journal and the usage, by project, state, provider and period, in light and dark and also on a phone's screen size. It follows the Journal as it is written, and goes on from its cursor after a lost connection or a new start without losing or repeating an event. **It is read-only:** SQLite refuses it to write, it answers GET and HEAD only, and nothing starts, stops, approves or merges over it.
  What is not known is shown as unknown and never as 0, and data that was made up says so everywhere. `python3 tests/core/dashboard_demo.py` shows three synthetic projects. The checkpoints of a run are read next to its other events, and one that says another commit of the ledger than its attempt or its claim is not used. The database gets rules, two indexes and the name of its journal, with the first command that opens it to write. `schemas/v1`, the policies and the legacy runner are unchanged. See [docs/journal.md](docs/journal.md) and [docs/dashboard.md](docs/dashboard.md).
- **Changed (#54, ADR-0010):** history, the phase of a run and its end are three things, and this is revision 6 of the [spec](docs/spec/v1.md#history-phase-and-end). History is only added to. The phase of an open run goes back only when evidence was invalidated, with an event that says so. An end is an end: nothing brings back a run that is finished, abandoned or blocked for good.
  Out of `FAILED` there is one way back, with an open claim, the work proved to be exactly as it was and the approvals of the claim in force, and it gives no attempt and no budget back. The transitions are a closed table in the spec and in the core, and the core refuses every other one.
- **CI (#52):** the core suite runs in four groups on each system instead of three, so there are twelve checks: `core-ubuntu (4)` and `core-macos (4)` are new and have to be required too. The groups were made anew by the median time of each file. One of three took up to 618 s of its 900 on macOS. All 993 tests are still in exactly one group on each system, the few that have nothing to test on one of them are the same, and nothing else in the workflow changed. See [docs/testing.md](docs/testing.md#checks-to-require).
- **Added (#50, B4):** the Checkpoint Engine, as a part of the core that **no command uses yet**. When an attempt implements a ticket, the core writes a v1 checkpoint in the same transaction as the end of the attempt and as its `checkpoint.written` event: all three or none, and before anything can verify the work.
  Interruptions and blocks have one too. It names the project, the ticket, the run, the attempt, the commits, the worktree and, next to the record, the approvals of the claim, and has only identifiers, digests, counts and known words. `resume` says the one step that comes next, from what is observed: the same facts give the same step. Work that was
  implemented and is as it was left is not implemented again; if somebody changed it, the checkpoint is stale and what they did stays. What does not add up is not used, and no older checkpoint takes its place. **A checkpoint is no approval, no verification and no authorization**, and it is not a session note. An attempt that says it is done and leaves another repository
  in its worktree, or its work on another branch, has now failed; one whose work was changed before its end was written down was interrupted; and one that the computer cannot look at keeps having no end until it can. `remove` first writes down what happened to the run. The database gets three tables, with the first command that opens it. `schemas/v1`, the spec, the policies and the legacy runner are unchanged. See [docs/checkpoints.md](docs/checkpoints.md).
- **CI (#48):** lint, the harness and the core suite are jobs of their own on Ubuntu too, and the core suite runs there in the same three groups as on macOS. The groups are balanced by the times that were measured: none took more than 60% of its limit. There are ten checks
  instead of six: `harness-ubuntu` and `core-ubuntu (1)` to `(3)` are new, and `lint` no longer runs the core suite and the legacy harness. `contracts` checks the structure only; the validator and its 57 cases ran twice on Ubuntu, and now run once, with the core suite. A group fails if a test that is written in its files does not run exactly once, also if it is skipped and not known to run on the other system. A guard in `lint` fails
  for a file in no group or in two, and for any other change of the workflow that nobody looked at. The permissions and the limits of the macOS jobs are the same, and every test that ran before still does. See [docs/testing.md](docs/testing.md#what-ci-runs).
- **Added (#45, B3):** the worktree manager and the provider adapters, as a part of the core that **no command uses yet**, and no host has a worker, so no provider can be started. A run works in a repository of its own that starts at the commit of its claim; nothing is
  written in the operator's checkout, and Greenlight deletes only a worktree that is exactly as it made it, metadata included. Claude Code and Codex have one interface, and the one of the approved configuration is the only one that is tried. A session has the limits of the spec: `LOAD_CHECK`, time,
  attempts, and a budget for each attempt, run and ticket (`limits.budget`, which profiles and overrides may set now). It also has limits for what it prints (8 MiB, exact), for each file (2 GiB, kept by the kernel) and for the room on the disk. **Nothing of what was said is kept**: not the prompt, not the output,
  only numbers and known words. What is not known is `null` and counts for all that was allowed. A supervisor ends the session when Greenlight is gone. It ends only processes that are proved to belong to it, and a run keeps its lease until it is proved, or confirmed by a person, that none is left.
  The database gets four tables, with the first command that opens it. A `.git/config` of more than 1 MiB is refused. `schemas/v1`, the spec, the policy documents and the legacy runner are unchanged. See [docs/worktrees.md](docs/worktrees.md) and [docs/providers.md](docs/providers.md).
- **Proposed (#46, ADR-0009):** Greenlight and its workers are separate identities: a system identity for workers, credentials of their own, the least permissions for each role, and a GitHub App later. Without proof of that nothing starts. #47 builds it, and blocks the first real run.
- **Added (#42, B2):** the lease engine and the execution ledger, as a part of the core that **no command uses yet**: nothing is eligible, so nothing can be claimed. A lease is one row with unique keys: one open run for each repository, and one
  implementation at a time on the host. Every claim, the approvals it was made with and what happened to it stay, append-only. After an interruption a lease is reconciled and never taken over: a lock that the kernel lets go of proves that its holder is
  gone, and that it expired proves nothing. A run asks again for the approvals of its claim before it goes on, never passes to a newer one, and is blocked for good if they cannot be used. The host remembers the approvals that
  a claim or a run found to have ended, and how far it has seen the ledger and the base branch, and `tickets check` takes both into account. Its `--json` has three new fields, `ledger`, `ended` and `seen`. The database gets five tables, with the first command that opens it. `schemas/v1`, the spec, the policies and the legacy runner are unchanged. See [docs/leases.md](docs/leases.md).
- **CI (#37):** the core suite on macOS runs in three jobs, `core-macos (1)` to `(3)`, instead of one that was near its limit of 15 minutes. The limit, the tests and the whole run on Ubuntu are the same.
  `harness-macos` keeps the legacy runner, bash 3.2 and the findings, and no longer covers the core suite. A test in no group, or in two, fails the suite. See [docs/testing.md](docs/testing.md#what-ci-runs).
- **Added (#38):** closing and reopening an Issue ends its approval. The signed record of a ticket names how many times GitHub says that the Issue had been reopened, and the last of those events (`reopenings`), and
  `tickets check` compares them. A history that is missing, shows fewer or others, or does not agree with the state of the Issue proves nothing, and the answer is `unproved`. So is one with fewer edits or changes of the
  title than were approved, also when something else grew. Resuming an interrupted run is not a reopening and keeps its approval. This is revision 5 of the [spec](docs/spec/v1.md#approval-of-a-ticket). `schemas/v1` is
  unchanged, and nothing is eligible yet.
- **Added (#35, B1):** `bin/greenlight tickets check --project REF --issue N` reads a GitHub Issue as a ticket and says whether work could be taken for it now: identity, bootstrap, onboarding on
  the commit GitHub gives, configuration, approvals, the form of the Issue and its dependencies, each met, failed or unproved with its reasons. It is read-only and takes no work. **Nothing is eligible yet**:
  approvals are verified, and there is nowhere to read them from until the owner sets it up. The core may now start `ssh-keygen`, to verify a signature. See [docs/tickets.md](docs/tickets.md).
- **Decided (#35, ADR-0008):** a ticket is approved by its own signed record in the same ledger, with its own kind, chain and signature namespace, bound to the project, repository, Issue, text, acceptance
  criteria and spec revision. Revision 4 of the [spec](docs/spec/v1.md#approval-of-a-ticket) also defines the form of an Issue that is a ticket and when a dependency is met. A GitHub review is never that approval.
- **Decided (#33, ADR-0007):** how a human will approve a project: a signed record in a protected ledger on GitHub, bound to the project, repository, bootstrap operation, configuration, policy,
  artifacts and spec revision. `config.approved_hash` will be the hash of that record. Revision 3 of the [spec](docs/spec/v1.md#approval-of-a-project) defines how it ends, how it is revoked, what
  a run does about it, and what happens at the same time. Documentation and tests only: nothing writes, reads or uses an approval, and nothing becomes `READY`.
- **Decided (#26, ADR-0006):** lifecycle and onboarding are independent dimensions of a project. `ONBOARDING` stays in the v1 contract and is never
  written. Revision 2 of the [spec](docs/spec/v1.md#eligibility-for-tickets) defines the seven requirements for a project to be eligible for tickets, decided each time work
  is taken and never stored. A project without a remote is not eligible (#31). Documentation and tests only: no code, contract or database changes, and nothing becomes `READY`.
- **Hardened (#29, P5):** a stored bootstrap operation is accepted only if its plan names the project, checkout and repository of the
  record it is stored under, and it can be finished only for that project. Until now its hash was checked, but not whose
  it was. Three synthetic projects in one Registry now prove that operations, interruptions and failures of one do not reach
  another. **Change:** `config apply` now checks, like `init`, that the checkout is still the registered repository, so it needs `gh` for a
  project with a remote. A repository inside a checkout, `.github` included, is no longer listed or counted by discovery,
  and a process that hangs while opening the Registry stops others for 15 seconds, not for ever. What the host shares on purpose is in
  [docs/registry.md](docs/registry.md#several-projects-on-one-host). `schemas/v1` and the legacy runner are unchanged.
- **Added (#24, P4):** `bin/greenlight init --apply --plan-hash sha256:…` carries out a reviewed Bootstrap Plan. The plan is
  computed again and any other hash is refused. Only `AGENTS.md` and `CLAUDE.md` are written, each replaced in one step with
  its permissions, ACLs and attributes, and an edit made meanwhile stops the operation instead of being lost. Every
  step is recorded, so an interrupted operation can be finished by repeating it or undone with `init --rollback`, which
  refuses when a file was edited since, or when the permissions of one it created changed (`--keep-changed` leaves it alone).
  `init --verify` records that every artifact is in place, never for one that was skipped or could not be read, and
  `bootstrap status` shows the operations. `config apply` now waits for another operation on
  the same project. Nothing makes a project `READY` or counts as an approval. `schemas/v1` and the legacy runner are
  unchanged. See [docs/bootstrap.md](docs/bootstrap.md#applying-a-plan-p4).
- **Fixed (#22, P3.2):** a policy document that exists and could not be read (permission, I/O) is no longer recorded by
  `doctor` as drift. Nothing is recorded, it is not a pass, and the command exits 2; so do `config apply` and
  `init --plan`. Each document is now compared on its own, so a proven difference in one still
  blocks when the other cannot be read. See [docs/policy.md](docs/policy.md#drift).
- **Security (#20, P3.1):** `bin/greenlight` and the core no longer look for bash, Python, `git`, `gh` or any helper in
  the caller's `PATH`. They use a fixed list of places or an explicit absolute path (`GREENLIGHT_PYTHON`,
  `GREENLIGHT_GIT`, `GH_BIN`), and every file, directory and link on the way must belong to root or the user, not be
  writable by others, and not be inside a git repository or an authorized root. **Change:** an interpreter that was found
  only through `PATH` (pyenv, a virtual environment, Nix) needs `GREENLIGHT_PYTHON`, and `GH_BIN=gh` is refused.
  `config.json` is checked before any Python starts, in its closed format. See
  [docs/registry.md](docs/registry.md#programs-greenlight-runs). The legacy runner is unchanged.
- **Fixed (#20):** `doctor` blocks a project only on a proven difference. A failure or timeout of `git`, `gh`, the
  network or the disk used to be recorded as drift, with no way back; now nothing is recorded and it exits 2.
- **Added (#18, P3):** read-only onboarding of a registered project. `bin/greenlight bootstrap discover` reports the
  stack, the build/lint/test/verify commands and what is missing; `init --plan` prints a deterministic, hashed
  Bootstrap Plan with the profile, the configuration `config apply` would record, and the exact text of each
  file. Nothing of the project runs, `.env*` files are never opened and nothing is written. A profile is
  recommended only when all the evidence agrees; otherwise a human decides with `--profile`. There is no
  apply yet. `schemas/v1` and the legacy runner are unchanged. See [docs/bootstrap.md](docs/bootstrap.md).
- **Added (#16, P2):** effective configuration per project from three restrict-only layers: global
  minimum policy (`policy/global.json`), versioned profiles (`policy/profiles/`) and operator overrides.
  `bin/greenlight config apply` (with `--plan`), `config show` and `config history`; deterministic
  `policy_hash` and `effective_config_hash`; append-only configuration history recomputed on every
  read; `doctor` blocks a configured project when the policy in force is not the applied one. No
  layer can add a capability, raise a limit, drop a check or set a merge mode, a credential or
  autonomy, and a valid configuration is not an approval. `schemas/v1` and the legacy runner are
  unchanged. See [docs/policy.md](docs/policy.md).
- **Added (#14, P1):** the Project Registry and the single CLI `bin/greenlight` (`register`
  with `--plan`, `projects list/show`, `doctor`). Python ≥ 3.11 standard library only, SQLite in
  WAL mode outside repositories, one transaction with unique keys for deduplication, append-only
  revisions, no path to `READY`. Paths must resolve inside an explicitly authorized root (no
  traversal, external symlinks, linked worktrees or bare repositories); remotes canonicalize to
  `github.com/<owner>/<name>` and credentials in URLs are never kept. Every record is validated
  by a stdlib validator for the exact JSON Schema subset of `schemas/v1`, which rejects anything
  else; the 57-case conformance matrix from A2 is now data in `tests/contracts/v1-cases.json`.
  See [docs/registry.md](docs/registry.md). The legacy runner is unchanged.
- **Tests (#13):** the open findings F2–F6 of the v0.3.1 baseline are reproduced against the
  unchanged runner by `tests/harness/findings-xfail.sh`, as explicit expected failures: each one
  reports `xfail` only when the defect is positively observed, XPASS (secure behavior observed)
  fails the suite, and a scenario that does not reach a decision fails as inconclusive. Shared
  harness helpers move to `tests/harness/lib.sh`.
- **CI (#13):** `bash -n` checks each script on its own (the single call only parsed the first file);
  the fail-closed credential check (`scripts/check-no-persisted-credentials.sh`, unit-tested) runs in
  all three jobs; the findings suite runs on ubuntu (bash 5) and macOS (bash 3.2).
- **Docs:** [docs/spec/v1.md](docs/spec/v1.md), the multi-project spec (revision 1): approved
  decisions D1–D10, identity and deduplication, project lifecycle, ticket state machine with the
  legacy phase mapping, Event Journal and Checkpoint Engine semantics, leases, security model with
  autonomy blocked by F1. ADRs 0001–0005 in [docs/adr/](docs/adr/README.md).
- **Contracts:** versioned JSON Schemas (draft 2020-12) in [schemas/v1/](schemas/v1/) for the
  Project Registry entry, the Event Journal entry and the CheckpointRecord, with synthetic examples.
  CI checks them structurally (`tests/contracts/check-schemas.sh`, job `contracts`).
- **Tests (#9):** offline end-to-end harness for the legacy runner (`tests/harness/legacy-e2e.sh`):
  fail-closed `gh`/`claude` shims, temporary `HOME`, no credentials; runs on ubuntu (bash 5) and
  macOS (bash 3.2). CI runs with a read-only token and no persisted credentials.
- **Docs:** [docs/baseline-v0.3.1.md](docs/baseline-v0.3.1.md) records the audited baseline: checks run,
  behavior to preserve, and open security findings F1–F6. F1 (the headless worker holds merge
  power through `gh api` and `git push` allow rules and the operator's identity) blocks any
  future autonomy until identities and permissions are separated and enforced on GitHub.
- **Fixed:** README states the current version (v0.3.1).
- **Changed:** `.gitignore` covers the operator-local `claude-settings.json` and `.DS_Store`.

## v0.3.1 — 2026-09-11

Runner robustness after two production failures: #1 — the runner died by a hard signal inside
the babysit sleep, left `state/runner.pid` behind and nothing in the log said so; #3 — the CI
gate aborted on a check-run created after `gh pr checks --watch` returned.

- **Fixed (#3):** the gate read the sha's check-runs once after `--watch` and died on *any* run
  still in progress — a job chained on CI completion (`workflow_run`: Slack notifiers, preview
  deploys) is created at that exact moment, so any repo with one hit the race. The gate now
  settles: re-reads while something is running, bounded by `CHECKS_SETTLE_TRIES ×
  CHECKS_SETTLE_SLEEP_S` (default 6 × 10 s), re-checking the head each pass. After the window, by
  `names`/`list` a **non-required** run still going is ignored with a warn; a required one (or
  any, in `count` mode) is fatal as before. `examples/smoke/checks-unit.sh` covers it in CI.
- **Added:** preflight pidfile check. A pidfile whose PID is alive aborts the launch (`another
  runner is alive (pid N) — stop it with: kill -TERM N`) instead of running two queues on the
  same `REPO_DIR`; a pidfile whose PID is gone is logged as `stale runner.pid …` with the last
  heartbeat, removed, and the run resumes from `state/prs.txt`. Skipped in `--dry-run`.
- **Added:** `state/heartbeat` — every log line also records its time and `task/step`, so a
  death the exit trap cannot see (SIGKILL, OOM, reboot) still leaves "last seen alive at … in …".
- **Fixed:** the exit trap removed `state/runner.pid` unconditionally; it now removes only the
  pidfile this process wrote (a refused second launch no longer deletes the live runner's).
- **Fixed:** `--dry-run` with `BABYSIT_DELAY_S=0` tripped `set -e` in the plan printer.
- **Docs:** launch recipe is `nohup caffeinate -is ./greenlight.sh … &` + `disown` — the README
  had the order inverted, which lets the terminal's SIGHUP kill `caffeinate` while the runner
  lives on; runbook gains the launch section, the hard-signal symptom in "died in the middle",
  and two smoke cases (stale pidfile, runner alive).

## v0.3.0 — 2026-09-09

Public-launch hardening: everything found by a fresh-clone audit. No changes to the sha-bound
gate or the phase machine.

- **Fixed:** first non-dry run on a fresh clone died in preflight — `log()` wrote to
  `logs/runner.log` before `mkdir -p` ran. The mkdir now opens preflight, and `logs/`, `state/`
  and `prompts/` ship with `.gitkeep`.
- **Fixed:** the PR-detection fallback (`gh pr list`) used `--jq` with `--arg`, a flag `gh`
  does not have; any task whose prompt failed to print `PR_NUMBER=` aborted with a gh usage
  dump instead of the documented candidate search. The JSON now pipes into real `jq`.
- **Changed:** Orca reporting is now **opt-in** (`ORCA_ENABLED=1`); non-Orca users no longer
  get a warn on every invocation.
- **Changed:** an explicitly set `SETTINGS_FILE` that does not exist is now a fatal error
  instead of a silent fallback to the example permissions. The unset default still falls back.
- `--version` flag and `GREENLIGHT_VERSION` constant.
- `.gitignore` hardened (`*.env.*`, `*.bak*`) so env-file backups cannot be committed.
- `examples/queue.example.txt` now runs out of the box with the single prompt the README
  creates (extra tasks are commented out).
- CI on this repo: `bash -n` + `shellcheck` on every PR.
- **Docs:** `docs/testing.md` — the regression smoke harness is now public
  (`examples/smoke/`: scratch-repo workflow, SMOKE prompts, stub babysit, stub sync cases,
  flaky-gh wrapper). Earlier changelog entries that mention "the smoke harness" referred to
  the author's private copy of exactly these files.
- README: version line, tool version floors, dry-run prerequisites, macOS `caffeinate` note,
  `ORCA_ENABLED` row, LICENSE link.

## v0.2.0 — 2026-09-08

Hardening from the first production queues. No changes to the sha-bound gate or the phase machine.

- Babysit contract: `DEFERRED_FINDINGS=<n>` marker surfaced at handover (comment, warn log,
  `deferred=n` annotation on the `babysat` line; older 4-column lines still parse). Never
  blocks the merge.
- Babysit clean-tree violation: leftover status/diffs/untracked list saved to
  `logs/<TASK>-babysit-leftover.diff` before the runner stops; files named in the error.
- `BABYSIT_DELAY_S` (default 0): wait between the green gate and the babysit for late review bots.
- `SYNC_COMMAND` exercised in the smoke harness: success, non-zero exit (points at
  `logs/env-sync.log`), and versioned-file dirt all behave as documented.
- Example settings: the `.env.*` glob denies are replaced by an explicit list of secret files, so a
  versioned `.env.example` stays editable. No new Bash allow entries: a review of 105 denials across
  nine real sessions found only composition shapes, wrong prompt prescriptions and one-offs.
- Runbook: gotchas for `pnpm` global flags before the subcommand, env-var prefixes, `${PIPESTATUS}`,
  backticks in inline arguments, and writes into `.git/` or `/tmp`.
- Docs: lessons from production runs and a design sketch for `stream-json` in-flight visibility.
- Parity smoke (v0.1.0 binary) and final regression smoke (this binary) passed against a scratch repo
  with real CI and a real babysit command.

## v0.1.0 — 2026-09-08

Initial public release. Ported from a private, single-project runner into a generic tool.

- Serial queue runner: clean base → headless session → PR detection → sha-bound CI gate →
  optional babysit → human handover → merge validation on the base branch.
- `lib/checks.sh` with `CHECKS_MODE=count|names|list`.
- All configuration via environment, with an optional env file (`--env`); precedence is
  flags > shell environment > env file.
- `SYNC_COMMAND` and `BABYSIT_COMMAND` as pluggable hooks.
- Best-effort Orca worktree reporting.
- Docs: runbook, prompt contract, design notes.

Validated by syntax check and dry-run only; a full parity smoke against a scratch repo with
real CI follows in the next release.
