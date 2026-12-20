# Baseline v0.3.1: audit before the multi-project evolution

This document records the runner as it stands at `v0.3.1` (commit `9395d49`) before any change
for the multi-project work. Later work must preserve the behavior listed here or document a
migration. The security findings are open until a later ticket closes them with a test.
Line references point at `9395d49`.

## Checks run against the baseline

| Command | Result |
|---|---|
| `bash -n greenlight.sh lib/*.sh examples/smoke/*.sh scripts/*.sh` | ok |
| `shellcheck -S error` on the same files | ok |
| `bash examples/smoke/checks-unit.sh` | 9 passed, 0 failed |
| `scripts/release-notes.sh v0.3.1` | ok |
| `./greenlight.sh --version` | `greenlight 0.3.1` |

There is no offline end-to-end test of the phase machine. A full run needs a real GitHub scratch
repo with real CI ([testing.md](testing.md)).

## Behavior to preserve

- Serial queue from `queue.txt`; task-ids `^[A-Za-z0-9][A-Za-z0-9._-]*$`; duplicates ignored;
  `state/done.txt` makes tasks idempotent.
- `state/prs.txt` is append-only, last line per task wins, phases
  `opened → gated → babysat → merged`, optional fifth column `deferred=<n>`.
- Prompt contract: `PR_NUMBER=<n>` marker, narrow `gh pr list` fallback, clean tree at the end.
- `SYNC_COMMAND`, `BABYSIT_COMMAND` (at most once, recorded before the re-gate),
  `DEFERRED_FINDINGS=<n>`, `BABYSIT_DELAY_S`.
- `CHECKS_MODE=count|names|list`; a missing required check fails the gate; the gate is bound to
  the head sha and dies if the head moves.
- The runner never merges, never cleans or stashes, never writes inside `REPO_DIR`; merge is
  validated by ancestry of the PR's `mergeCommit` on the base branch.
- `bash 3.2` compatibility; `perl alarm` timeouts (exit 142); the pidfile and heartbeat.

## Security findings

Found by reading the code and by the prefix semantics of Claude Code permission rules. **No
bypass was attempted against any real repository.**

### F1: the worker holds merge power (blocks any autonomy)

- The example settings allow `Bash(gh api:*)` and `Bash(git push:*)`
  ([claude-settings.example.json:10, :30](../examples/claude-settings.example.json)) and deny only
  specific prefixes (lines 64–71: `gh pr merge`, `git push origin main`, force pushes...).
  Permission rules match by prefix, so forms such as `gh api -X PUT repos/<o>/<r>/pulls/<n>/merge`
  or `git push origin <branch>:main` match an allow rule and no deny rule.
- The headless session runs with the operator's own `gh` identity, whose token typically carries
  the `repo` and `workflow` scopes: the same identity that can merge and edit workflows.
- The deny list is a speed bump, not a boundary. Only GitHub-side enforcement (branch rules or
  rulesets that require a PR and checks and block direct pushes, applied to the worker's
  identity) plus a separate, least-privilege worker identity can make "the worker cannot merge"
  true.

### F2: crash window between PR creation and `record_pr`

The PR exists on GitHub before `record_pr … opened`
([greenlight.sh:366](../greenlight.sh)). A runner killed in between has no record, so the rerun
starts the task again (lines 601–616) and may open a second PR.

### F3: the PR number comes from agent text and is not bound to the task

`step_detect_pr` trusts the last `PR_NUMBER=` in the session result (line 341) and checks only
that the PR is `OPEN` and that its head is not the base branch (lines 359–365). The base branch is
logged, not compared with `BASE_BRANCH`; author, repository and the head-contains-task-id rule of
the fallback are not applied to the marker.

### F4: check-runs carry no provenance

`sha_check_runs` keeps only `name`, `status` and `conclusion` (lines 382–385): no app or
workflow identity, and a single page of 100 check-runs. A pull request that edits its own
workflow can produce a job with a required name. Name-based gating proves "a check with this
name passed", not "the trusted check passed".

### F5: required check names are read before the base is checked out

`checks_load` runs in `preflight` (line 273), before `step_clean_base` checks out the base branch
(line 598). In `CHECKS_MODE=names`, the required names come from whatever branch the checkout is
on at launch.

### F6: the single-runner lock is not atomic and is keyed on `STATE_DIR`

`pidfile_check` reads the pidfile and `preflight` writes it later (lines 239–281): two launches
can both pass. Two runners with different `STATE_DIR` values on the same `REPO_DIR` do not see each
other at all.

## Status

- All merges stay human. Autonomy (any auto-merge mode, including LOW) stays **blocked** until F1
  is closed by an enforced separation of identities and permissions, verified on GitHub, and F3–F4
  are closed with tests.
- F2, F5 and F6 are reliability defects; they are scheduled with the lease and checkpoint work.
- `greenlight.sh` is unchanged by this audit.
