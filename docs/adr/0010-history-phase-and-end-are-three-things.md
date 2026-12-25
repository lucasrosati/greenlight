# ADR-0010: History, the phase of a run and its end are three things

- Status: Accepted (2026-12-25, owner's decision 7 on #55)
- Spec: [§7](../spec/v1.md#history-phase-and-end), §8 and §9.4, revision 6

## Context

Revision 5 of the spec said two things that cannot both be taken literally:

- §7: "Transitions are monotonic", and `FAILED` means that the attempts are exhausted, with no way out;
- §9.4: a proof whose inputs changed is stale, and its phase is run again.

B4 built the second one: a run whose work was changed after its checkpoint is to be implemented again, and one that has no attempt left for that is `FAILED` until the work is put back. It only said so when it was asked. B5 is the first to write phases down,
so its Journal had transitions that go back, one from `IMPLEMENTED` straight to `FAILED` that did not say that anything had been invalidated, and nothing in one place that said which transitions there can be.

"Monotonic" had been said of three different things: what happened, where a run is, and whether it can still go on.

## Decision

1. **History is immutable.** Events and the ledger are only added to, and the ids of the events only grow. A step back is one more event.
2. **The phase of an open run is operational:** what its evidence allows now. It goes back only when evidence was invalidated, to the phase whose evidence has to be made again, with a transition of its own that says so. So work that was changed is always `IMPLEMENTED` to `IMPLEMENTING` first, also if the run
   then turns out to have no attempt left, or if an attempt begins without anybody having asked what comes next.
3. **An end is terminal.** A run that is finished, abandoned, or blocked because an approval of its claim could not be used has no transition any more, and neither has a ticket that is merged, but for `RETRO` and `DONE`.
4. **`FAILED` is a phase, and no end, while the claim is open.** Its only ways are to `BLOCKED`, and to `IMPLEMENTED` if the claim is open, the work is proved to be exactly as the checkpoint of its last attempt says, and the approvals of the claim are usable. The work is looked at, the approvals are asked for, and the work is looked at again, as before an attempt; if it says something else then, no phase is recorded. No attempt and no budget comes back.
5. **The transitions are a closed table** in the spec and in the core, which a test compares. The core refuses to write another one, and an event with another one is damaged for whoever reads it.

## Consequences

- `schemas/v1` does not change: `phase.transition/1` has `from`, `to` and `reason`, and that is enough. The reason is one of a few sentences, and each transition allows its own.
- A new revision of the spec ends every approval that names the old one. There are none.
- The end of an attempt is written down whatever its run became meanwhile: if the run was blocked first, without a transition, and with a checkpoint that says that a person has to abandon it. A phase never keeps the ledger from saying what happened. If somebody changes the Journal by hand, a run can be stopped by that, and a person abandons it; the repository is free then as always.
- Nothing locks a worktree against other programs, or an approval against being revoked. What was found can be out of date a moment later, before or after it is recorded, so no phase is a proof for the next step, and each asks and looks again.
- Out of `FAILED` only, the approvals are asked for a second time and the work is looked at a second time. Not for the other transitions: a question without an answer blocks a run for good, and a long look takes its time from the lease. They are recorded as they were found with one of each, as before.
- The checkpoint of an interruption has the phase that is recorded when it is written, and the work that is there then. An attempt that had ended before the interruption was settled by that time. Whether the run is in another phase is found after it, with the approvals.
- A worktree that takes longer to look at than a lease lasts (120 s) does not get out of `FAILED`. No attempt can begin in it either, which was so before this decision.
- A phase says nothing about the attempts that are left, and a checkpoint of work that was restored is no verification.
- A phase that is built later (verification, review, a pull request) adds its rows to the table with its ticket. What takes it back has to be evidence of its own that was invalidated, for example another head commit.
- What a run does next is decided from the ledger, the worktree and the checkpoint, as before. The Journal is asked only for the last phase: to say where a transition begins, to refuse one that cannot be, and to know that a run is on its way out of `FAILED`. What proves anything is never an event.

## Alternatives

- **A phase that never goes back**, with another field that says "stale". Two fields that have to be read together, and one that says `IMPLEMENTED` of work that nobody implemented.
- **`FAILED` as an end.** Somebody who changes a file by mistake, and changes it back, would lose work that is proved to be there. It would also need a decision about when it is final, because the same run is `FAILED` or not depending on its worktree.
- **A new run for each step back.** It would need a new claim and so a new approval for work that was approved, and would start its attempts and its budget again: the opposite of a limit.
- **Record only the way forward.** The history would leave out what somebody needs most to understand a run.
