# Providers and attempts (B3)

How Claude Code and Codex are started, what they are allowed, and what is known when they end. The rules are in the spec: [providers and budgets](spec/v1.md#11-resources-cost-and-providers), ["During a run"](spec/v1.md#approval-of-a-project) and
[leases](spec/v1.md#10-leases-and-scheduling-v1).

**No provider can be started yet.** No command calls this (`providers.py`, `attempts.py`, `supervisor.py`), and no host has a worker: which program it is, with which identity, credential and permissions, and how it is kept apart, is a decision of the owner that
[spec §17](spec/v1.md#17-open-questions-for-the-owner) still asks for. It was built and tested with simulated providers. The answers they give have the documented form of the real ones.

## One interface

| | Claude Code | Codex |
|---|---|---|
| Started as | `claude -p --output-format json --restricted --strict-mcp-config --permission-mode acceptEdits --permission-prompts none --no-session-persistence`, and `--max-budget-usd` with a budget | `codex exec --json --sandbox workspace-write --ephemeral --ignore-user-config --ignore-rules -` |
| What it may do | edit files of the worktree. It runs no commands | what its sandbox allows. Spec §11 names `read-only`, for the reviewer (D8); who implements has to write |
| It is done when | it ends with 0, `subtype` is `success` **and** `is_error` is false | it ends with 0, after exactly one `turn.completed` |
| Tokens | the sum of `modelUsage`, with subagents and the cache | `usage` of `turn.completed` |
| Cost | `total_cost_usd`: its own **estimate** at API prices, not a bill | not reported: unknown |

- The prompt goes in on the standard input, the working directory is the worktree, and the environment is exactly the one that the host set for that worker, plus `GREENLIGHT_SESSION`, which marks the processes of the session. Nothing of Greenlight's own environment gets there.
- **There is one provider: `agents.implementer` of the configuration that the claim names.** If it is missing, cannot be trusted or fails, the attempt is refused or fails. No other one is tried. Changing it takes another configuration, and so another approval.
- What a provider prints decides nothing. It is read for numbers and for a few known words, and is not repeated in any message.

## An attempt

`attempt(run_id, number, prompt)` is one session, from start to end. The caller says which number it is and repeats it when it does not know whether it was made: the same one is not made twice. In this order:

1. The run has its lease here and now, and the configuration is the one of the claim. The provider has a worker, and what is left of the attempts and of the budget allows one more.
2. `LOAD_CHECK` says that there is room.
3. The worktree is provably the one of the run. Its directory stays open from here on, so the session is in the one that was looked at.
4. `go_on` asks for the approvals of the claim again: a session is an effect ([leases.md](leases.md#approvals-during-a-run)).
5. The attempt is recorded, with what it is allowed.
6. The session runs. Every 30 seconds the lease gets its heartbeat.
7. When nothing that it started is alive, its end is recorded.

## Limits of a session

| Limit | From | When it is reached |
|---|---|---|
| room on the host | `LOAD_CHECK` of the operator's environment: an absolute path, and arguments | any answer but 0, or none within a minute, defers it. Nothing is recorded |
| attempts | `limits.max_attempts`: one, and up to two corrections | no more, under this approval of the ticket, in any run |
| time | `limits.task_timeout_s` | the session is ended: `timed-out` |
| budget | `limits.budget` ([policy.md](policy.md#budgets)) | no other attempt. Claude Code is told how much is left, and stops by itself |
| what it prints | 64 MiB | the session is ended, at once: `failed` |

- **Every attempt counts**, also one that failed or was interrupted.
- **A budget is per provider**, for each attempt, each run and each approval of a ticket, in `tokens` (in and out) and `cents`. An attempt may use the least of what is left in each.
- **What is not known is never 0.** An attempt whose usage is not known counts for all that it was allowed. If it had no limit, nothing says what is left, and there is no other attempt.
- **A budget of something that the provider does not report is refused** before anything starts: cents with Codex.
- A session can end above its budget: Claude Code only stops after the answer that crossed it, and tokens are counted at the end. Then it is not `done` but `over-budget`; one that failed for another reason stays that, and what was over is recorded with it. Nor is one `done` that had a budget and does not say what it used.
- Money is counted to the next whole cent of what the provider says, which is itself an estimate.
- `HEAVY_WRAPPER` is for the phase that validates.

## What is recorded

Both rows are only added. The first is written before anything starts: the provider, the hash of the prompt, the commit of the ledger, the time, the tokens and the cents it may use. The second says how it ended:

| Outcome | Means |
|---|---|
| `done` | its exit, its answer and the worktree all say so. It does not say that the work is good: nobody has verified it |
| `failed` | any of the three does not |
| `timed-out`, `over-budget` | it reached that limit |
| `interrupted` | Greenlight went away or lost its lease, what it started could not be written down, or nobody saw it end |

With it: the reason, the exit, the time it took, how many other processes had to be ended, its turns and session, its usage with quality and source as in the v1 checkpoint contract, which amounts were more than allowed, what is in the worktree (commits and counts), and the SHA-256 of what it printed.

What it printed stays in `artifacts/<project_id>/<run_id>/<number>.out` and `.err`, private files for the operator. **They are as the provider wrote them, and nobody has removed secrets from them**: no phase may show or copy them before it does.

## What is still alive

A run keeps its lease, and the place on the host, for as long as anything that it started is alive. Three things prove it:

1. **The lock.** Between Greenlight and the provider there is a supervisor, a process of its own. It and the provider inherit the lock of the lease, so the kernel keeps everybody out while one of them is alive, also when Greenlight is not.
2. **The process table.** Some programs do not hand on what they inherited (Node, for example). Twice a second the supervisor looks for everything that comes from the provider: by its parent, by a session that one of them began, by the mark in its environment, and on Linux also by adopting who lost their parent: there, that it has no child left is the proof. It
   writes that down, and the provider does not begin before its own number is written. On macOS the system does not say for a moment in which session a new process is, so nobody is left only when two looks in a row show nobody. If it cannot be written, the session is ended.
3. **The end.** The supervisor ends every process that is left, first asking and ten seconds later by force, and only then says how the session ended. `reconcile` and `release` are refused while a process that was written down is alive.

**When Greenlight is gone**, the supervisor notices at once and ends the session. A new process reconciles, goes on with the same approvals, and `settle(run_id)` records how that attempt ended. A run with an attempt that has no end cannot be closed. The next one works in the same worktree, with whatever the last one left.

**When the computer was started again**, nothing of before is left, and the record says of which start it is.

**When the supervisor is killed too**, nobody ends the provider. It keeps the lock, and `reconcile` says `held`, or names the processes that are left. Nothing kills them: a person looks, and ends them.

## Limits

- **A process can still get away**: one that begins a session of its own, does not keep the lock, whose parents end within half a second, **and** whose environment does not have the mark, because it was cleared, or because on macOS the program comes with the system, which hides it. On Linux
  the supervisor adopts it all the same, so it only gets away if the supervisor is killed in that half second. Closing that takes workers that run as another user, where "none is left" can be asked of the system ([spec §12](spec/v1.md#12-security-model-and-autonomy)).
- A process is told from another one with the same number by when it started, a moment before it is ended. No system call of macOS does both at once.
- `LOAD_CHECK` is a program of the operator, not of the run. It is not followed: after a minute it is ended, and what it started is not.
- The provider has the descriptor of the lock, and could unlock it. As the same user it could do worse. The process table does not depend on that.
- If the process table cannot be read, the supervisor waits, and keeps the lease. If what was written of the processes cannot be read, the run cannot be reconciled until a person has looked.
- Codex does not document whether its input tokens include the cached ones, nor its exit when it fails. The number is taken as it is.
- The options of Claude Code were checked against version 2.1.353, without a connection. No real session was made.
