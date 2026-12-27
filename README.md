# greenlight

Serial task queue for headless Claude Code. Agents implement tasks and open PRs, CI gates by
name or by count, and **nothing merges without a human**.

```
queue.txt ─▶ for each task ─▶ clean base ─▶ claude -p < prompts/TASK.md ─▶ detect PR
          ─▶ CI gate (sha-bound) ─▶ [babysit once] ─▶ hand over to a human ─▶ wait for MERGE
          ─▶ validate merge on the base branch ─▶ next task
```

One task = one fresh headless session, run serially on a single checkout, so every task starts
from the base branch **with** the previous task merged. State lives in `state/`, so a crash or a
`kill` resumes exactly where it stopped without re-running finished work.

Current version: **v0.3.1** (`./greenlight.sh --version`) — history in [CHANGELOG.md](CHANGELOG.md).

Everything lives **outside** the target repo. The repo is only the target of operations
(`REPO_DIR`); the runner never writes inside it.

## Architecture

```mermaid
flowchart TD
    CONFIG["queue.txt &nbsp;·&nbsp; prompts/&lt;TASK&gt;.md<br/>greenlight.env &nbsp;·&nbsp; claude-settings.json"]
    STATE[("state/ — phases, crash-safe resume<br/>logs/ — session results, runner log")]
    ORCA["Orca worktree card<br/>(optional, best-effort)"]
    HUMAN["human"]

    subgraph RUNNER["greenlight.sh — serial, one task at a time"]
        A["1 · clean base<br/>checkout base · pull --ff-only · SYNC_COMMAND"]
        B["2 · headless session<br/>claude -p under allow/deny settings"]
        C["3 · detect the PR<br/>PR_NUMBER= marker, gh list fallback"]
        D["4 · CI gate — bound to the head sha<br/>required checks by name or by count"]
        E["5 · babysit — optional, at most once<br/>clean-tree contract · DEFERRED_FINDINGS=n"]
        F["6 · handover — ready for review"]
        G["7 · wait for MERGE<br/>validate the merge commit on the base branch"]
        A --> B --> C
        C -->|"phase: opened"| D
        D -->|"phase: gated"| E
        E -->|"phase: babysat"| F
        F --> G
        G -->|"phase: merged → next task"| A
    end

    subgraph TARGET["target repo (REPO_DIR)"]
        WT["checkout — written only by the headless<br/>sessions, never by the runner itself"]
    end

    subgraph GITHUB["GitHub"]
        PRN["pull request"]
        CI["check-runs"]
    end

    CONFIG --> RUNNER
    RUNNER -.-> STATE
    RUNNER -.-> ORCA
    B --> WT
    WT -->|"branch + push"| PRN
    D --> CI
    E -->|"fix CI, apply review, push"| PRN
    G -->|"poll state"| PRN
    F -.->|"the ball is with you"| HUMAN
    HUMAN -->|"reads the threads, merges —<br/>the runner never merges"| PRN
```

Two properties the diagram encodes: the runner and all of its files live **outside** `REPO_DIR`
(only headless sessions write to the checkout), and the loop has exactly one exit per task — a
**human** merging the PR. Phases land in `state/prs.txt` as they happen, which is what makes a
crash or a `kill` resumable.

## Requirements

`bash` 3.2+ (macOS default works), `git`, `gh` >= 2.30 (authenticated), `jq` >= 1.6, `perl`,
`claude` (Claude Code CLI). Optional: the `orca` CLI for progress reporting on an Orca ADE
worktree card — reporting is **off by default**; set `ORCA_ENABLED=1` to turn it on. Not an
Orca user? There is nothing to configure.

## Quick start

```bash
git clone <repo-url> greenlight
cd greenlight
cp examples/greenlight.env.example greenlight.env     # set REPO_DIR at minimum
cp examples/queue.example.txt queue.txt
mkdir -p prompts && $EDITOR prompts/TASK-101.md        # see docs/prompt-contract.md

./greenlight.sh queue.txt --dry-run     # prints the plan; no claude session, no gh writes
./greenlight.sh queue.txt               # runs

# in the background — survives the terminal closing AND keeps the machine awake (macOS)
nohup caffeinate -is ./greenlight.sh queue.txt > logs/run-$(date +%F).out 2>&1 &
disown   # zsh: also detach the job from this shell

# stop
kill -TERM $(cat state/runner.pid)
```

`--dry-run` is not dependency-free: it still needs `claude` and `gh` on PATH and a clean
`REPO_DIR` checkout — only `gh auth status` and the writes are skipped.

The order `nohup caffeinate …` matters: `nohup` protects only its direct child, so with
`caffeinate -is nohup …` the caffeinate dies on the terminal's SIGHUP and the runner keeps going
with a laptop that is free to sleep. Without `caffeinate` (Linux, or a machine that never
sleeps) plain `nohup ./greenlight.sh …` is fine.

Resume by running the same command again: `state/prs.txt` records each task's phase, so a
finished gate or babysit is never repeated. That also covers a crash (pidfile left behind, no
`FAILED at` line in the log): the preflight reports the stale pidfile and resumes. Relaunch
with `>>` instead of `>` to keep the previous log. See [docs/runbook.md](docs/runbook.md).

The runner works from any cwd: paths default relative to the directory that holds
`greenlight.sh`, and a relative `REPO_DIR` or queue path is resolved against the caller's cwd.

## Configuration

All settings are environment variables. Put them in `greenlight.env` next to the script (loaded
automatically, gitignored), in any file passed with `--env <file>`, or in the shell. Precedence:
flags > shell environment > env file.
[examples/greenlight.env.example](examples/greenlight.env.example) lists every variable with its
default and a full worked example.

| setting | default | effect |
|---|---|---|
| `REPO_DIR` / `--repo-dir` | *(required)* | target checkout |
| `BASE_BRANCH` | `main` | branch tasks start from and PRs target |
| `QUEUE_FILE` / first argument | `./queue.txt` | the queue |
| `PROMPTS_DIR`, `STATE_DIR`, `LOGS_DIR` | `./prompts`, `./state`, `./logs` | runner files |
| `SETTINGS_FILE` | `./claude-settings.json`, else the example | allow/deny for headless sessions |
| `SYNC_COMMAND` | *(empty)* | run in `REPO_DIR` after each clean base (install, codegen) |
| `CHECKS_MODE` | `count` | `count` \| `names` \| `list` — see below |
| `BABYSIT_COMMAND` | *(empty = skip)* | run once per PR after the first green gate |
| `BABYSIT_DELAY_S` | 0 s | wait between the green gate and the babysit (late review bots) |
| `POLL_INTERVAL` / `--poll-interval` | 60 s | merge polling interval |
| `TASK_TIMEOUT_S` / `--task-timeout` | 3600 s | ceiling per task session |
| `BABYSIT_TIMEOUT_S` / `--babysit-timeout` | 1800 s | ceiling for the babysit command |
| `--skip-babysit` / `SKIP_BABYSIT=1` | off | skip the babysit even when configured |
| `ORCA_ENABLED` | `0` | `1` reports progress to an Orca ADE worktree card |

## The CI gate

The gate is one function and its evidence is bound to a **sha**, not to the PR rollup:

1. Pin the PR's `headRefOid`.
2. Wait for check-runs of that sha to **exist** (right after a push the list is empty).
3. `gh pr checks --watch --fail-fast` (red aborts the queue; nothing reviews code that is still changing).
4. Settle: re-read the sha's check-runs while a late one is still running — a job chained on CI
   completion (`workflow_run`) is created at the exact moment `--watch` returns — for at most
   `CHECKS_SETTLE_TRIES × CHECKS_SETTLE_SLEEP_S` (default 60 s), re-reading the head on every
   pass; if it moved during the gate, abort and ask for a rerun.
5. Validate the check-runs of the pinned sha according to `CHECKS_MODE`:

| mode | config | rule |
|---|---|---|
| `count` (default) | `MIN_CHECKS=1` | at least N `success`, none failed, nothing still running. Warns on every gate: a renamed or removed job still "passes". |
| `names` | `CHECKS_SOURCE` (file in the target repo) + `CHECKS_JQ_FILTER` | each name must exist on the sha with `conclusion=success`; a **non-required** check-run still running after the settle window is ignored with a warn |
| `list` | `REQUIRED_CHECKS="build,lint,e2e"` | same, from a literal list |

A required check that is **absent** on the sha fails the gate. "Green by absence" is the failure
mode name-based gating exists to catch.

## Babysit (optional, at most once, before handover)

`BABYSIT_COMMAND` runs in `REPO_DIR` once per PR, with `PR_NUMBER`, `TASK_ID`, `REPO_DIR`,
`BASE_BRANCH`, `SETTINGS_FILE` and `GREENLIGHT_DIR` exported. Typical use: a second headless
session that fixes red CI and applies objective review-bot comments, then pushes. If the head
moved, the full gate re-runs on the new sha. The phase is recorded before the re-gate, so a rerun
never repeats the babysit. Empty command = skipped with a log line.

Two contract clauses apply to the command (details in [docs/prompt-contract.md](docs/prompt-contract.md)):
it must exit with a clean tree (otherwise the runner saves the leftover diff and stops), and it may
print `DEFERRED_FINDINGS=<n>` for review findings it left to the author, which changes the handover
message to "ready, with n deferred finding(s) awaiting your judgment". Findings never block the
merge; they are surfaced so the human reads the threads before deciding.

## Headless permissions

Sessions run with `--settings <SETTINGS_FILE>` (the example is a sane starting point). The
`deny` list is what makes "nothing merges without a human" true for the agent: `gh pr merge`,
`gh pr close`, force push, push to the base branch, `git reset --hard`, `git clean`, and reading
`.env*`/credential files. `deny` wins over any `allow` in the target repo's own settings.

The permission matcher matches by **form**, and several common shapes are denied even when
every command in them is allowed. Read the gotchas in [docs/runbook.md](docs/runbook.md#headless-shell-gotchas)
before writing prompts.

## Auto-merge is a design decision, not a missing feature

greenlight will not merge a PR, and will not grow a flag to do so. A green gate is a
precondition for handover, not proof of readiness: a review bot can defer a finding to the
author, a renamed job can turn a gate green by absence, and only a human reads the threads.
The runner's job ends at "the ball is with you". See [docs/design.md](docs/design.md#non-goals)
before opening an issue or PR that adds merging.

## Contributing

Issues and PRs are welcome for bugs, portability (bash 3.2 stays a requirement), new
`CHECKS_MODE` sources and doc fixes. CI runs `bash -n` and `shellcheck` on every PR. For any
change to the runner itself, run the full regression smoke: [docs/testing.md](docs/testing.md)
ships the harness (scratch-repo workflow, smoke prompts, stubs).

## Releases

`scripts/release.sh X.Y.Z` bumps `GREENLIGHT_VERSION`, turns the CHANGELOG's `## Unreleased`
into `## vX.Y.Z — <date>`, commits and tags (`--preview` only prints the notes that would ship).
`git push --follow-tags` then triggers `.github/workflows/release.yml`, which refuses a tag that
does not match `GREENLIGHT_VERSION` and publishes the GitHub Release with that CHANGELOG section
as notes. Deciding to release stays a human command; only the publishing is automated.

## Docs

- [docs/runbook.md](docs/runbook.md) — stop, resume, phase table, failure modes, state cleanup, shell gotchas.
- [docs/prompt-contract.md](docs/prompt-contract.md) — what a task prompt must do for the runner to pick up its PR.
- [docs/design.md](docs/design.md) — invariants, phase machine, why the gate is sha-bound, squash-merge validation.
- [docs/testing.md](docs/testing.md) — the regression smoke harness: scratch repo, prompts, stubs, run matrix.
- [docs/baseline-v0.3.1.md](docs/baseline-v0.3.1.md) — audited baseline: behavior to preserve and open security findings.
- [docs/spec/v1.md](docs/spec/v1.md) — multi-project spec v1: approved decisions, state machines, Journal and Checkpoint contracts ([schemas/v1](schemas/v1)), security model.
- [docs/adr/](docs/adr/README.md) — architecture decision records.
- [docs/bootstrap.md](docs/bootstrap.md) — Bootstrap (P3, P4): read-only discovery, profile recommendation, the hashed plan, and applying, verifying or undoing it.
- [docs/policy.md](docs/policy.md) — effective configuration (P2): restrict-only layers, hashes, revisions, drift.
- [docs/skills.md](docs/skills.md) — Skills (C1): the texts on how to work that a provider is given, which ones, pinned by hash to what is approved. No session gets any yet.
- [docs/tickets.md](docs/tickets.md) — Tickets (B1): whether work could be taken for a GitHub Issue, requirement by requirement. Read-only; nothing is eligible yet.
- [docs/leases.md](docs/leases.md) — Leases and the execution ledger (B2) describe who may work on a ticket and how to recover a claim. The observation commands take no lease.
- [docs/worktrees.md](docs/worktrees.md) — Worktrees of a run (B3): where a run works, and the one thing Greenlight may delete. No command uses them yet.
- [docs/providers.md](docs/providers.md) — Providers and attempts (B3): how Claude Code and Codex are started, their limits, what is recorded, and what keeps a run exclusive. No provider can be started yet.
- [docs/checkpoints.md](docs/checkpoints.md) — The Checkpoint Engine (B4) records what happened. The core reconciles current evidence before selecting a next step.
- [docs/private-checkpoints.md](docs/private-checkpoints.md) — Local save and resume (C5). `bin/greenlight memory salvar` exports private notes for one run. `bin/greenlight memory retomar` checks them and returns historical context only.
- [docs/verification.md](docs/verification.md) — Verification (C2): whether a commit does what its ticket asks for, by commands that a person approved, with evidence that is checked again each time. In shadow mode, and no host can run any yet.
- [docs/review.md](docs/review.md) — Review (C3): what a model that did not write a verified commit finds in it. It has no tools, its answer has a fixed form, and it changes no verification. In shadow mode, and no host has a reviewer yet.
- [docs/dashboard.md](docs/dashboard.md) — the read-only Control Center for tickets, runs, reviews, events and usage. Run the synthetic demo with `python3 tests/core/dashboard_demo.py`. Real data remains gated by #57
- [docs/journal.md](docs/journal.md) — the Event Journal (B5): what the core writes down, and what it never does
- [docs/registry.md](docs/registry.md) — Project Registry (P1): `bin/greenlight register/projects/doctor`, setup, what is checked, several projects on one host (P5), limits.

## License

MIT — see [LICENSE](LICENSE).
