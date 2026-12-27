# The Event Journal (B5)

What the core did on this host, in the order in which it was written down. The rules are in the spec: [Event Journal](spec/v1.md#8-event-journal). The contract is [`event.schema.json`](../schemas/v1/event.schema.json), which did not change.

**Nothing is decided by it.** The Registry says what a project is and the ledger ([leases.md](leases.md)) what became of a claim. The Journal tells of both, for whoever wants to follow: first of all the [dashboard](dashboard.md). The only thing that the core reads back is the last phase of a run: to say where a transition begins, to refuse one that cannot be, and to know that a run is on its way out of `FAILED`, which [asks for more](spec/v1.md#history-phase-and-end). No event proves anything.

## What holds

- **An event and what it tells of are one transaction.** So there is never one of them without the other, also if the process is killed or the disk fails at any write. An event cannot be written on its own.
- **An event is never changed or deleted.** `event_id` only grows on a host, and it is the cursor of whoever reads: `after=<event_id>`. Triggers of the database refuse everything else, also an id between two others.
- **The same fact has one event.** Its `idempotency_key` names the row of the ledger that it tells of, or the revision of a project. To append it again returns the first one and writes nothing, whatever phase the run is in by then. The same key for something else is refused, because one of the two would be lost.
- **Each event is of one project,** and if it names a run, of the project of that run. The core checks it, and so does the database. One that is damaged is told by its number only, and hides none of the others.
- **Each journal has a name.** The `journal_id` in `meta` scopes replay cursors. The [private note adapter](private-checkpoints.md) also uses it to distinguish equal event numbers in different journals.

## What an event can say

A payload has exactly the keys of its contract, and each value is a number, a time, an identifier, or a word that the core knows. There is no place for a text, so no reason of the ledger, no path, no name of a user and nothing that a person or a provider wrote can get in, whoever passes it on by mistake.
`sanitized: true` says that, and the tests try to put secrets everywhere.

`schemas/v1` closes the payloads of `phase.transition/1`, `effect/1` and `checkpoint.written/1`, and leaves the others to the ticket that first writes them (spec §8). Those are a closed table in the core, `PAYLOADS` in `journal.py`:

| Type | When | Payload |
|---|---|---|
| `registry.registered`, `registry.updated`, `registry.lifecycle`, `onboarding.planned`, `onboarding.applied`, `onboarding.verified` | each revision of a project has one, by what changed | `registry.revision/1`: `revision`, `lifecycle`, `onboarding`, `configuration` (its hash) |
| `run.started`, `run.finished` | a claim, and its end | `base_commit`; `outcome` (`finished` or `abandoned`) |
| `lease.acquired`, `lease.expired`, `lease.released` | the lease of a repository was taken (`resumed`: after an interruption), its holder was gone or late, it was let go of | `expires_at`, `resumed`; `why`, `last_sign`; nothing |
| `phase.transition` | the ticket was claimed, its worktree is ready, an attempt began, implemented it, a verification of its commit began, or an approval could not be used; or `resume` found that the work was changed, was put back, or has no attempt left, or that there is a verification of exactly this, or that one does not count any more. An attempt that begins on work that was changed says that first | `from`, `to`, `reason` (one of a few sentences) |
| `usage.observed` | a session of a provider ended | `attempt`, `provider`, `outcome`, `duration_ms`, `model`, tokens and cost with their quality and source; what is not known is `null`. For a [review](review.md) (`usage.observed.review/1`) `review` and `status` in the place of `attempt` and `outcome` |
| `checkpoint.written` | [checkpoints.md](checkpoints.md) | `checkpoint_id`, `classification` |
| `gate.decision` | a [verification](verification.md) ended. It authorizes nothing | `gate` (`verification`), `mode` (`shadow` or `diagnosis`), `number`, `status`, `manifest` (its hash), and how many criteria `passed`, `failed`, are `unknown` and were `skipped`. For a [review](review.md) (`gate.decision.review/1`) `gate` is `review`, `mode` is `shadow`, and it has how many findings are `critical`, `high`, `medium` and `low` |
| `github.observed` | an approval was found to have ended, for good; or somebody wrote down what they saw of an Issue or of a pull request, which no command does yet | `found`, `approval` (its hash). For what was seen of an Issue (`github.observed.issue/1`) `number` and `state`, and of a pull request (`github.observed.pull/1`) `number`, `issue`, `state`, `checks` and `commit`: only when it is not as it was seen before ([dashboard.md](dashboard.md#what-is-said-of-github)) |

An attempt that begins is a `phase.transition` to `IMPLEMENTING`, also from `IMPLEMENTING`: the phase begins anew.

**A phase can go back, and history cannot** ([ADR-0010](adr/0010-history-phase-and-end-are-three-things.md)). The transitions that there can be are a closed table in the [spec](spec/v1.md#history-phase-and-end) and in the core, each with its reasons. A run goes from `IMPLEMENTED` or `VERIFYING` back to `IMPLEMENTING` only because its work was changed, and from `VERIFYING` back to `IMPLEMENTED` only because its verification does not count any more. Each is
an event of its own. The core refuses any other transition, and any at all of a run that is finished, abandoned or blocked. `READY`, where a claim comes from, is never recorded itself: the claim is the first transition that there is.

**Not in it:**

- `effect.*`: there is no effect outside of the host yet (branches, pull requests, comments), and the checkpoints say so too. The first ticket that has one brings its intent and its confirmation.
- `lease.renewed`: a run gives a sign each half minute, and a day of them would bury the rest. The last one is in the lease.
- That a person confirmed that nothing is left of a session, how far a branch was seen, and that a worktree was deleted: v1 has no type for the first and the last, and the ledger has all three.
- `resource.observed`, `runner.heartbeat`: nothing does that yet.
- What happened before this version. An event is not made up afterwards.

`occurred_at` and `recorded_at` are the same for now: whatever is told of is known when it is written down. That a run was interrupted is known when somebody looks, and `last_sign` says when its holder was last there.

## Limits

- A damaged event is noticed if the core could not have written it like that: another ticket, another repository, an unknown word, numbers that do not belong together. One that somebody changed into another possible event is not. Whoever can write in the database can also take the triggers away. That is what [ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md) and #47 are for.
- Nothing is ever deleted, and there is no retention yet. A run has some ten to twenty events of less than 1 KB each.
