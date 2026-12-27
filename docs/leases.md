# Leases and the execution ledger (B2)

Who may work on a ticket now, what became of every claim, and what to do after an interruption. The rules are in the spec: [eligibility](spec/v1.md#eligibility-for-tickets),
["During a run"](spec/v1.md#approval-of-a-project), [resuming](spec/v1.md#94-resume-and-cognitive-checkpoints) and [leases](spec/v1.md#10-leases-and-scheduling-v1).

The dashboard and the [private note adapter](private-checkpoints.md) read recorded claims. Neither takes a lease or starts work. Nothing is eligible until the owner sets approvals up ([spec §17](spec/v1.md#17-open-questions-for-the-owner)), so nothing
can be claimed. Where a run works and who does the work are in [worktrees.md](worktrees.md) and [providers.md](providers.md) (B3), and what is written down of it in [checkpoints.md](checkpoints.md) (B4); its effects outside of the host are a later phase. It was built and tested with synthetic projects, Issues, keys and processes.

## A lease

One row in the Registry's database for each open run, made by an `INSERT` in a `BEGIN IMMEDIATE` transaction. Its keys are unique, so of any number of processes that try at once, one gets it:

| Key | What it keeps |
|---|---|
| the `node_id` of the repository | one open run for each repository, whatever the directory, the alias or the Issue. It is taken until the run is closed, also while the run is interrupted or blocked |
| the place on the host | one implementation at a time, across all projects. It is taken only while there is a process at work: a run that was interrupted leaves it to the others, and needs it again to go on |

It also has the holder (a random name and the pid), its last heartbeat, and when it expires: 120 seconds after that heartbeat.

**Who is at work is proved by a lock, not by a clock.** Whoever works on a project holds `lease-<project_id>.lock` meanwhile. The kernel lets go of it when that process ends, however it ends, so to have the lock is the proof that any other holder
named in the lease is gone. The pid is only information, because pids are used again. An expired lease proves nothing of that kind: it says that its holder gave no sign, and a holder can be late and alive.

- **Nothing takes a lease over**, expired or not. A claim is refused while the row is there, and says whose it is.
- **Only its holder renews it, and only in time.** One that was late, for example because the computer slept, has to reconcile and to ask for its approvals again.
- A holder that is late keeps its repository and the host until it reconciles, releases or ends. If it does none of them, a person has to end that process.

## A claim and its history

A claim is only added, never changed. It records the project and the revision of its record, the `node_id` of the repository, the Issue, the commit the work starts from, the hash of the text, of the configuration and of the policy, and **the approval of
the project, the approval of the ticket and the commit of the ledger they were found in**. What happens to it is added as events, and its state is read from them:

| State | Reached by | The ticket ([spec §7](spec/v1.md#7-ticket-state-machine)) | What can happen then |
|---|---|---|---|
| `active` | `claimed`, `resumed` | `CLAIMED`, and what later phases do from there | `interrupted`, `blocked`, `finished`, `abandoned` |
| `interrupted` | `interrupted`: its holder is gone, or was late | the same | `resumed`, `blocked`, `abandoned` |
| `blocked` | `blocked`: an approval could not be used | `BLOCKED` | `interrupted` (it stays `blocked`), `abandoned` |
| `finished` | `finished`: the run did its work. It does not say that the ticket is `DONE` | set by later phases | nothing |
| `abandoned` | `abandoned`: the run was closed and its work is not done | can be claimed again | nothing |

A history that does not add up is refused as inconsistent: another order of events, two claims at the same time, work that was taken again after it was finished under the same approval, an open run without its lease, a row of another project or repository. This is not the [Event Journal](spec/v1.md#8-event-journal) (B5), and it writes no events of `schemas/v1`.

## Operations

All of them need the lock of the lease. Repeating one, also after a failure that hid whether it had worked, makes no second claim and records nothing twice. A heartbeat is new each time.

| Operation | What it does | Repeated |
|---|---|---|
| `claim(run_id, issue)` | under the lock of the project, evaluates everything that [`tickets check`](tickets.md) evaluates. Then, in one transaction, reads the policy and the overrides once more, finds the project's record as it was evaluated, and takes the lease | the caller chooses the `run_id`; the same one gives the same claim, and nobody is asked |
| `go_on(run_id)` | asks for the approvals of the claim again. Before each effect, and to go on after an interruption | asks again; `resumed` is recorded once |
| `beat(run_id)` | the heartbeat | renews it again |
| `release(run_id, …)` | closes the run as `finished` or `abandoned`, and removes the lease | unchanged; as the other one, refused |
| `reconcile()` | records that the holder is gone or was late, and frees the place on the host | nothing |
| `confirm(run_id, reason)` | records that **a person** looked, and says that nothing is left of a session whose end could not be proved. Nothing in the core calls it | nothing |

`release` and `reconcile` are refused until it is proved, or confirmed by a person, that nothing is left of what the run started ([providers.md](providers.md#what-is-still-alive)), and `release` while an attempt, a [verification](verification.md) or a [review](review.md) has no end in the ledger: `settle` it first.

- **Work that was finished is not taken again** under the same approval of the ticket. Doing it again needs a new signed approval. After `abandoned` the same approval serves, if it is still in force.
- `finished` needs a run that is active and in time. `abandoned` is always possible, once the holder is this process or nobody and its attempts are settled.

### Approvals during a run

`go_on` accepts the approvals the claim recorded, and no others. A newer one is for the next claim. Any other answer blocks the run for good, also if it is good again later: an approval that ended or was replaced, one that cannot be used now, or no
answer, such as GitHub not being reachable. That is the rule of the spec for a run. If the approval only could not be used, nothing is said about it: a new claim can use it when that is over.

- An answer that blocks counts also if the project or its files changed while it was made. An answer that lets the run go on does not, nor if a run of another project saw another commit of the ledger meanwhile: the run stays as it was, and it has to be asked again. So it has while another operation holds the project: nobody was asked.
- What takes its time between that answer and the effect makes it old. So the effect is recorded in a transaction (`as_found`) that looks once more at the same things: the project's record, the policy and the overrides, and what this host has seen of the ledger.
- If an answer that blocks cannot be recorded, this process does not go on, whatever it is told later. If the process ends before it is recorded, nobody knows that answer: no effect was started after it, and whoever goes on with the run asks again.

**What the host remembers** ([spec §5](spec/v1.md#approval-of-a-project)), also for `tickets check`, which only reads it:

- **Ends.** An approval that a claim or a run **found** to have ended is over on this host, whatever GitHub shows later.
- **Commits.** The ledger and the base branch have to descend from the last commit of them that a claim or a run was given, when GitHub protected the branch and its whole history was there, whatever the answer was and whatever came of it. An older state of one of them, also a
  good one, is refused. The ledger is of the whole host: what a run of one project has seen of it counts for all.

A closed Issue does not stop a run (its own pull request closes it), and a reopened one does. The dependencies are not asked for again: they decided whether the work began.

## After an interruption

1. **Reconcile.** `reconcile(store)` goes through every lease of the host. One whose process is at work is left alone. So is one of which something that it started is alive, and it is named, or of which nothing proves that all has ended: then a person has to look, and to confirm it. The others become `interrupted`. One that cannot be looked at stops no other.
2. **Go on or give up.** For each interrupted run, `go_on` asks for the same approvals and takes the place on the host, or `release` abandons it. Nothing chooses between them by itself. What a run that goes on does next is in [checkpoints.md](checkpoints.md#how-a-run-goes-on).

A process killed at any write leaves the state before that write or the one after it, never half of it.

## Limits

- **The lock proves something about the process that has it, and about nobody else.** A child that inherits it keeps the others out for as long as it lives, and cannot go on, renew or release anything itself. The supervisor of a session inherits it. The provider
  does not, and its processes are followed ([providers.md](providers.md#what-is-still-alive)). Whatever another phase starts that can have effects has to do the same.
- **The legacy runner is not kept out** ([spec §10](spec/v1.md#10-leases-and-scheduling-v1)): `greenlight.sh` knows nothing of these leases. `run --legacy`, and `doctor` looking for its pidfile, do not exist yet, and are needed before the first real run (#44).
- One heavy validation at a time on the host is for the phase that validates.
- The reasons in the ledger are for the operator of this host: the one of a block or of a confirmation can have a path of it. A phase that shows them elsewhere has to leave them out.
- If what is recorded about the claims of a project does not add up, none of its leases can be reconciled. If one of them has the place on the host, no other project can be claimed until a person has looked at it.
- **One host has one Registry** ([ADR-0003](adr/0003-storage-sqlite-per-host.md)), and that is what "the host" means here. Two `GREENLIGHT_HOME` on one computer do not see each other's leases: nothing notices it, and it must not be done (#44).
- An answer of GitHub that contradicts itself says nothing, so it does not say how far the base branch is either.
- A ledger or a base branch whose history was rewritten is refused from then on, because it lacks a commit that was seen. No command makes the host forget what it has seen. For the ledger, the way out is another repository (spec §5).
- The interrupted run of a project whose own record is damaged can be reconciled, so it does not keep the host, and neither go on nor be abandoned until the record is repaired.
- `GREENLIGHT_HOME` has to be on a local disk, as for the Registry. Whoever deletes a lock file while it is in use takes its proof away; the row still allows only one holder.
- A clock that is set back makes a lease last longer. That lets nobody else in, and keeps nobody out who has the lock.
