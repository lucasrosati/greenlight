# Checkpoints and how a run goes on (B4)

What a run had done at some moment, written down by the core, and what comes next. The rules are in the spec: [Checkpoint Engine](spec/v1.md#9-checkpoint-engine). The contract is
[`checkpoint.schema.json`](../schemas/v1/checkpoint.schema.json), which did not change.

The core writes operational checkpoints and owns reconciliation. The dashboard reads history. The [private note adapter](private-checkpoints.md) exports committed observations and checks them on request. No command advances a run from a note.

## What a checkpoint is, and what it is not

| | A checkpoint of Greenlight | A session note (`/salvar`) |
|---|---|---|
| Who writes it | the core, by itself | an assistant for a person, or the C5 adapter for an explicit export |
| About | one run of one ticket | what somebody worked on |
| Where | the database in `$GREENLIGHT_HOME` | wherever that person keeps notes |
| Form | the v1 contract with identifiers, digests, counts and known words | human prose or a short, allowlisted historical record |
| What decides on it | the core compares the record with current evidence | nothing operational, even after an exact match |

**A checkpoint proves no approval, no verification and no merge.** One that says `VERIFIED` tells that a verification passed; whether it holds is [worked out from its evidence](verification.md#the-manifest) each time. `authorizes_transition` is always `false`. Nothing that decides on an approval, a claim, a lease or a release knows checkpoints. A run that goes on asks for the approvals of its claim again, and what an old checkpoint says about that time does not count.

It is not a git commit either. Nothing is committed, staged, stashed or reset for it, and looking at a worktree changes nothing in it.

## When one is written

| Classification | When | In the same transaction |
|---|---|---|
| `IMPLEMENTED` | an attempt ended well **and** its work is on the branch of the run, committed or not | the end of the attempt, and the event |
| `VERIFIED` | a [verification](verification.md) of the commit passed | the end of the verification, and both events |
| `REVIEWED` | a [review](review.md) of the commit passed, after a verification that holds | the end of the review, and its events |
| `INTERRUPTED` | the process at work was gone, or late; or a session was stopped while the run went on, for example because the disk was getting full | the event |
| `BLOCKED` | an approval of the claim could not be used | the event |

- **The end of an implementation and its checkpoint are written together, or not at all.** So there is no moment in which work is known to be implemented and has no checkpoint, and no verification can come first. If the disk fails, the attempt has no end: the run is not closed and nothing goes on until it is written.
- **That a provider says that it is done is not enough.** Without a change there is no checkpoint, and what comes next is another attempt. With another branch checked out, or none, the attempt failed.
- **Only what the provider left is its work.** If anything in the worktree was changed after it was seen that nothing is left of the session, and before the checkpoint was made, nobody can say what of it is whose: the attempt counts as interrupted, and what is there stays. The system keeps the time of the last change of every file, and nobody can set it back.
- **A computer that cannot look says nothing about the work.** Without room on the disk, or with an error of it, the attempt keeps having no end, and it is asked again. It does not fail for that.
- An interruption or a block is written down before anything else begins, also when somebody makes the worktree or starts an attempt without asking what comes next, and **before the worktree of the run is deleted**. The run can be closed without it.
- The other classifications of the contract belong to steps that do not exist yet. One that says `MERGED` is refused, whoever wrote it, and so is a `VERIFIED` or a `REVIEWED` one without a verification or a review that passed.
- The same fact has one checkpoint: its `idempotency_key` names the attempt or the event of the claim. To write it again changes nothing.

Each has its `checkpoint.written` event, as §9.2 wants, among the other events of the run in the [Event Journal](journal.md).

## What is in it

The project, the ticket and the digest of its text, the run, the number of the attempt, the digests of the configuration and of the policy, the commits, the worktree, the criteria of the ticket that are pending (all of them, but in a `VERIFIED` and a `REVIEWED` one), the gates (`not_run`, but for the verification in a `VERIFIED` one, and that and the review in a `REVIEWED` one), how each attempt ended, what the last one used, and who had the lease.

**The approvals are next to it.** The contract has no field for them, so the approval of the project, the approval of the ticket and the commit of the ledger where both were found for the last attempt (for the claim, if there is none, and for its own review in a `REVIEWED` one) are columns of the same row. They have to be the ones of the claim. So is a **fingerprint** of the worktree, with what the contract has no field for either: whether the branch of the run is checked out, and which new files can be executed. A name that somebody gave to a branch is not repeated.

What is not committed is there as counts and two digests:

- `untracked_sha256`: of the lines `<path> <sha256 of the content>`, sorted, of the files that are not in git and not ignored.
- `diff_sha256`: of the lines `<path> <mode> <sha256 of the content>`, sorted, of the files that differ from the head or are staged (`- -` if one is gone), a zero byte, and what is staged as `git diff-index --cached --raw -z` says it. It is not the text of a patch, which two versions of git can write differently.

So any other work has another digest or another fingerprint, also if the head, the counts, the sizes and the dates are the same. A file that git ignores is in neither. No link is followed, also not one that took the place of a directory. Git does not say what changes in a repository inside of the worktree, so an attempt that leaves one, committed or not, failed, and
a submodule of the project has to stay the empty directory that it is: with something in it, the run cannot go on until a person has looked.

No name and no content of a file, no prompt, nothing that a provider printed and no value of the environment is in a checkpoint. The reason for a block can name anything, so it stays in the ledger, and the checkpoint has words of its own.

## Reading them

All checkpoints of a run are read together, and used only if everything adds up: the contract, the chain (each names the one before it), the event of each, the claim with its approvals, the fact that it is about, the attempts that had ended by then, and the commit of the ledger where the approvals were found: the one of the last of those attempts, or of the claim if there was none. An attempt that implemented the ticket has to have one, and so does a verification that passed. If anything does not add up, **none is used, also no older one**, and a person has to look.

## How a run goes on

`resume(run_id)` is for the process that has the lock of the project. In this order ([§9.4](spec/v1.md#94-resume-and-cognitive-checkpoints)):

1. It reads the checkpoints. What does not add up stops here, before anything is written.
2. It reconciles the lease, and proves that nothing is left of what the run started. What cannot be proved is for a person ([leases.md](leases.md)).
3. It writes down how the last attempt ended, if nobody did, and the interruption.
4. It asks for the approvals of the claim. If they cannot be used, the run is blocked for good.
5. It compares the worktree with the checkpoint, and says what comes next:

| Phase | `next` | When |
|---|---|---|
| `CLAIMED` | `prepare` | there is no worktree |
| `IMPLEMENTING` | `implement`, and the number of the attempt | no attempt implemented the ticket, or somebody changed the work since then |
| `IMPLEMENTED` | `verify` | the last attempt implemented it, and the work is exactly as its checkpoint says |
| `IMPLEMENTED` or `VERIFYING` | `verify`, `review` or `person` | it was verified, or somebody tried to: [verification.md](verification.md#what-comes-next) |
| `VERIFYING` or `REVIEWING` | `review` or `person` | it was reviewed, or somebody tried to: [review.md](review.md#what-comes-next) |
| `FAILED` | `person` | another attempt would be needed, and the attempts or the budget are used up. If the work is put back exactly, it is `IMPLEMENTED` again |
| `BLOCKED` | `person` | an approval cannot be used |
| none | none | the run is closed |

**The same facts give the same step**, whoever asks, how often and when. No clock, no text and no name of a process is a fact here. `resume` starts nothing: it says what comes next.

- **Nothing is done twice.** While the work is as its checkpoint says, another attempt is refused, also if it is asked for directly.
- **A stale checkpoint proves nothing.** If anybody changed the work after it was written down, the implementation is that step again, as §9.4 says. What they changed stays, and the next attempt finds it there.
- **What a phase may do is a closed table** in the spec ([History, phase and end](spec/v1.md#history-phase-and-end)). It goes back only because the work was changed, and that is written down before anything else. Out of `FAILED` there is one way back, with an open claim, the work exactly as it was and the approvals of the claim,
  which are asked for once more, and then the work is looked at once more. If that gives another answer, no phase is recorded and whoever asked asks again; what changes later is for the next step, which asks and looks again. It gives no attempt and no budget back. A run that is closed or blocked does not come back, whatever its worktree is.
- There are no effects outside of the host yet (branches, pull requests, comments). The first ticket that has one writes its intent and its confirmation in the Journal, and `effects` is empty until then.

## Limits

- Whoever can write in the database can write a chain that adds up. A worker must not be able to: that is what [ADR-0009](adr/0009-controller-and-workers-are-separate-identities.md) and #47 are for. Even then such a chain gives no approval; it could make a run skip an implementation, and what would be verified is what is in the worktree.
- Between the look that shows that nothing is left of a session and the clock there can be a few milliseconds. What somebody changes in them counts as work of the session.
- When git fails, it does not say why. Greenlight then reads its files itself, and only if that works is it held against what is there.
- An interruption is written down when the run goes on, and not when it happens: nobody is there then. Of two that followed each other with nothing in between, the last one has a checkpoint.
- A run that was claimed by a version before B4 has no criteria on record, and cannot have a checkpoint. There is none outside of tests.
