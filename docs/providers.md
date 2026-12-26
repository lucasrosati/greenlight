# Providers and attempts (B3)

How Claude Code and Codex are started, what they are allowed, and what is known when they end. The rules are in the spec: [providers and budgets](spec/v1.md#11-resources-cost-and-providers), ["During a run"](spec/v1.md#approval-of-a-project) and
[leases](spec/v1.md#10-leases-and-scheduling-v1).

**No provider can be started yet.** No command calls this (`providers.py`, `attempts.py`, `supervisor.py`), and no host has a worker. There is none until workers have an identity of their own, apart from Greenlight and from the operator, and that is proved:
[ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md), to be built in #47, which blocks the first real run. It was built and tested with simulated providers. The answers they give have the documented form of the real ones.

## One interface

| | Claude Code | Codex |
|---|---|---|
| Started as | `claude -p --output-format json --restricted --strict-mcp-config --permission-mode acceptEdits --permission-prompts none --no-session-persistence`, and `--max-budget-usd` with a budget | `codex exec --json --sandbox workspace-write --ephemeral --ignore-user-config --ignore-rules -` |
| What it may do, as implementer | edit files of the worktree. It runs no commands | write in the worktree, with its sandbox |
| It is done when | it ends with 0, `subtype` is `success` **and** `is_error` is false | it ends with 0, after exactly one `turn.completed` |
| Tokens | the sum of `modelUsage`, with subagents and the cache | `usage` of `turn.completed` |
| Cost | `total_cost_usd`: its own **estimate** at API prices, not a bill | not reported: unknown |

- The prompt goes in on the standard input, the working directory is the worktree, and the environment is exactly the one that the host set for that worker, plus `GREENLIGHT_SESSION`, which marks the processes of the session with a random value that nobody else can have by chance. Only its digest is written down. Nothing of Greenlight's own environment gets there.
- **There is one provider: `agents.implementer` of the configuration that the claim names.** If it is missing, cannot be trusted or fails, the attempt is refused or fails. No other one is tried. Changing it takes another configuration, and so another approval.
- **These permissions are the implementer's.** Whoever reviews has no tools at all, and is started in another way: [review.md](review.md#what-it-can-do).
- What a provider prints decides nothing. It is read for numbers and for a few known words, and is neither repeated nor kept.
- Both are told to keep no session of their own (`--no-session-persistence`, `--ephemeral`).

## An attempt

`attempt(run_id, number, prompt)` is one session, from start to end. The caller says which number it is and repeats it when it does not know whether it was made: the same one is not made twice. In this order:

1. The run has its lease here and now, and the configuration is the one of the claim. The provider has a worker, and what is left of the attempts and of the budget allows one more. If the run was interrupted before and nobody wrote that down, that is done now.
2. There is room: on the disks, and by `LOAD_CHECK`.
3. The worktree is provably the one of the run. Its directory stays open from here on, so the session is in the one that was looked at. What is in it can be said by a checkpoint, and if the attempt before it implemented the ticket and the work is as it was left, there is no other one ([checkpoints.md](checkpoints.md#how-a-run-goes-on)).
4. `go_on` asks for the approvals of the claim again: a session is an effect ([leases.md](leases.md#approvals-during-a-run)). That takes its time, so after the first attempt the work is looked at once more: if somebody put it back as it was left, there is no other one either.
5. The disks are asked for room once more, because all of that took its time. The attempt is recorded, with what it is allowed, in a transaction that first looks once more: at the project and what this host has seen of the ledger, which cannot change until it is over, and at the files of the policy and the overrides, which are read again. If anything is not as it was when the approvals were found, or the configuration is not the one of the claim, nothing starts, and it has to be asked for again.
6. The session runs. Every 30 seconds the lease gets its heartbeat.
7. When it is proved that nothing is left of what it started, its end is recorded. If it implemented the ticket, its checkpoint is written in the same transaction.

## Limits of a session

| Limit | From | Kept by | When it is reached |
|---|---|---|---|
| room on the disks | 30 GiB free where Greenlight, the home and the temporary directory of the worker are (`/tmp`, if nothing else is said): 10 that always stay free, and 20 for the session | looked at before anything starts, and right before the session. The supervisor looks a last time, where the session will be | deferred. Nothing is recorded. If only the supervisor finds it, the session never begins, and is `interrupted` |
| room on the host | `LOAD_CHECK` of the operator's environment: an absolute path, and arguments | the supervisor, with a minute and the limits of a session for what it prints and writes | any answer but 0, or none in time, defers it. Nothing is recorded |
| attempts | `limits.max_attempts`: one, and up to two corrections | the ledger | no more, under this approval of the ticket, in any run |
| time | `limits.task_timeout_s` | the supervisor | the session is ended: `timed-out` |
| budget | `limits.budget` ([policy.md](policy.md#budgets)) | the provider, and the ledger after it | no other attempt. Claude Code is told how much is left, and stops by itself |
| what it prints | 8 MiB, on both outputs together | the supervisor accepts no more than that, so **it is exact**, whatever the provider does. It reads one byte more, only to know that there is more. What is still in the two pipes stays in the kernel, at most 64 KiB each, and is thrown away | the session is ended, at once: `failed` |
| one file | 2 GiB | the kernel (`RLIMIT_FSIZE`), for everything that the session starts: **exact** | the program that writes it is ended or gets an error |
| the disks meanwhile | 20 GiB less than at the start, whoever wrote them. So 10 GiB are still free then | the supervisor, at each of its looks: **not exact** | the session is ended, at once: `interrupted` |

- **What is printed goes into no file.** It goes through a pipe that only the supervisor reads, up to the limit, and into its memory. Reading an answer takes a small multiple of its size: at most about 200 MB for one that is made for it. The largest real answers that were seen have 0.4 MB.
- **Files are not limited all together.** Between two looks a session can write as fast as the disk takes it. The 10 GiB are there for that. A limit that the system keeps for all of a session, also for memory and processes, needs the identity of #47.
- A session can be ended because somebody else filled the disk. That is on purpose: nobody can tell who will need the rest.

- **Every attempt counts**, also one that failed or was interrupted.
- **A budget is per provider**, for each attempt, each run and each approval of a ticket, in `tokens` (in and out) and `cents`. An attempt may use the least of what is left in each.
- **What is not known is never 0.** An attempt whose usage is not known counts for all that it was allowed. If it had no limit, nothing says what is left, and there is no other attempt.
- **A budget of something that the provider does not report is refused** before anything starts: cents with Codex.
- A session can end above its budget: Claude Code only stops after the answer that crossed it, and tokens are counted at the end. Then it is not `done` but `over-budget`; one that failed for another reason stays that, and what was over is recorded with it. Nor is one `done` that had a budget and does not say what it used.
- Money is counted to the next whole cent of what the provider says, which is itself an estimate.
- `HEAVY_WRAPPER` is put before each check of a [verification](verification.md), and before no provider.

## What is recorded

Both rows are only added. The first is written before anything starts: the provider, the hash of the prompt, the commit of the ledger, the time, the tokens and the cents it may use. The second says how it ended:

| Outcome | Means |
|---|---|
| `done` | its exit, its answer and the worktree all say so. It does not say that the work is good: nobody has verified it |
| `failed` | any of the three does not |
| `timed-out`, `over-budget` | it reached that limit |
| `interrupted` | Greenlight went away or lost its lease, the disk was getting full, what it started could not be written down or seen, or nobody saw it end |

With it: the reason, the exit, the time it took, how many other processes had to be ended, how many bytes of what it printed were accepted, its turns, its usage with quality and source as in the v1 checkpoint contract, which amounts were more than allowed, and what is in the worktree (commits and counts).

**What was said is not kept.** Not the prompt (only its hash, to know whether an attempt is repeated), nor what the provider printed, nor the names that it gave to files, branches or commits. Any of them can have a secret in it. So:

- The supervisor reads the answer and writes down **numbers, and words that are known here**: an outcome, one of a fixed list of reasons, and the names of models, which are made of a family that is listed here (`claude-opus`, for example) and the numbers of a version and a date. A model with another name is unknown, and so is its name. The name that the provider gives to its session is not kept. The core checks all of that again when it reads it.
- `artifacts/<project_id>/<run_id>/` has two small files for each attempt: `<number>.processes`, with numbers of processes, and `<number>.end`. Neither has a text of the provider.
- No copy of the memory of a session, of its supervisor or of Greenlight is written when it crashes (`RLIMIT_CORE`). For Greenlight that begins when it takes the lease, so a prompt is made after that. On Linux a host can have a program that collects crashes, and that one gets the memory of a provider whatever its limits: what is done about it is a part of #47.
- There is no option to keep the raw output. A phase that needs one has to ask for that decision, and to say who removes the secrets. The findings of a review are kept, in a bounded form and with the private evidence only ([ADR-0013](adr/0013-a-reviewer-has-no-tools-and-its-answer-is-an-opinion.md)).
- What a later phase shows, sends or writes elsewhere (the journal, a page, a pull request, notes) can only come from these records. The worktree does have what the worker wrote, and stays on this host.

## What is still alive

A run keeps its lease, and the place on the host, **until it is proved that nothing is left** of what it started. Three things are looked at:

1. **The lock.** Between Greenlight and the provider there is a supervisor, a process of its own. It inherits the lock of the lease, so the kernel keeps everybody out while it is alive, also when Greenlight is not. The provider does not get the lock: it could let go of it, or keep it for ever.
2. **The process table.** Some programs do not hand on what they inherited (Node, for example). Twice a second on Linux, and four times on macOS, the supervisor looks for everything that comes from the provider: by its parent, by who started it (macOS remembers that also when that one is gone), by a session that one of them began, by the mark in its environment, and on Linux also by adopting who lost their parent: there, that it has no child left is the proof. It
   writes that down, and the provider does not begin before its own number is written. On macOS the system does not say for a moment in which session a new process is, so nobody is left only when two looks in a row show nobody. If it cannot be written, or the table cannot be read for ten seconds, the session is ended.
3. **What the provider was given.** Its two outputs, and one more pipe that nobody uses. Whoever still has one of them keeps it open, and the kernel says so, also if nobody sees that process.

**The end.** The supervisor ends every process that is left, first asking and ten seconds later by force. When nobody is left by all three, it writes that down as proved. When it cannot get there within another minute, it gives up, and says so.

### Who is ended

**Only a process that is proved to belong to the session, one at a time.** Its number is not enough, because it can be of somebody else a moment later. So a process is written down with who it is: on macOS by a number that no other process gets until the computer starts again, and on Linux by when it was started, to a hundredth of a second (Linux gives
no number a second time before it has given all the others, and nothing is started or ended while fewer than 20,000 are free). The signal goes through what names that one process to the kernel, a `pidfd` on Linux and its version on macOS, and only if it is still that one. If it is gone, nobody gets the signal.

A process belongs to a session only if one of these proves it: on macOS, that one of the session started it (a number for ever, too), or that it is in a session that one of them began, and so few processes began between both that this number cannot be of another one; on Linux, that it is the child of one of them, looked at once more
after the table was read, or that the supervisor has adopted it; on both, the mark. A program of the same user could copy that mark to somebody else on purpose; that is closed with #47. On a system that cannot do this nothing is started. Nothing is ever ended by a name, a pattern, a group or an age: the core has one place that ends a process, and a test looks for any other.

`LOAD_CHECK` runs under the same supervisor, with the same rules.

### When nothing proves it

Then the run keeps its lease and its place on the host, nothing else starts, and **a person has to look**. That is so when

- the supervisor was killed, or failed (then it first ends what it knows of), or gave up, because somebody could not be ended or still has something that the provider was given;
- somebody is there until the end of whom the system says nothing, unless that was so in the look before the session began; or who could still be of the session, and is not proved to be;
- what it wrote down is missing, cannot be read or has another form.

If a process that was written down is alive, it is named, and nothing else helps than its end. If not, `confirm(run_id, reason)` records that a person looked and what at, for that session and no other, and it is only added. Nothing in the core calls it. No command does yet either: the one that will has to be for a person at a terminal.
Starting the computer again is a proof too: nothing of before is left, and the record says of which start it is.

**When only Greenlight is gone**, none of this is needed. The supervisor notices at once, ends the session and proves its end. A new process reconciles, goes on with the same approvals, and `settle(run_id)` records how that attempt ended. A run with an attempt that has no end cannot be closed. The next one works in the same worktree, with whatever the last one left.

## Limits

- **A process can still get away unseen**: one that begins a session of its own, closes everything that the provider was given, whose parent ended before any look showed it, **and** whose environment does not have the mark, because it was cleared, or because on macOS the program comes with the system, which hides it. On Linux
  the supervisor adopts it all the same, so it only gets away if the supervisor is killed too, and then a person has to look. Closing that takes workers that run as another user, where "nobody is left" can be asked of the system (#47).
- On Linux, a program with the rights of root can choose the number of a process, for example to restore one from a checkpoint. If it gave the number of a process of a session to another one in the hundredth of a second in which that one had begun, nobody could tell them apart. An identity for workers does (#47).
- **What the supervisor writes is believed if it has the right form.** A worker of the same user could write there, or end the supervisor (#47).
- The number for ever and the signal to one process on macOS use calls that are not in its documentation. If they are gone in a later version, or do not tell a process from a later one any more, nothing is started.
- The 8 MiB and the other limits are constants. No profile or override changes them.
- Codex does not document whether its input tokens include the cached ones, nor its exit when it fails. The number is taken as it is.
- The options of Claude Code were checked against version 2.1.353, without a connection, and have not been checked against later ones. No real session was made.
