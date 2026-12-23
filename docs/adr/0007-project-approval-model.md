# ADR-0007: Approval of a project: a signed record in a protected ledger on GitHub

- Status: Accepted (2026-12-23, owner's decision on #33)
- Spec: [§5](../spec/v1.md#approval-of-a-project), revision 3. Answers §17, question 2, for projects.
- Builds on [ADR-0005](0005-separation-of-powers-and-autonomy-gate.md) and [ADR-0006](0006-lifecycle-and-onboarding-are-independent.md)

## Context

Requirement 5 of [eligibility](../spec/v1.md#eligibility-for-tickets) is a human approval of exact content. The worker runs today with the
operator's GitHub login (finding F1), so what a GitHub account did does not prove who did it. The Registry can be edited by anything that
runs as the same user. The v1 contract has one field for an approval, `config.approved_hash`, and says nothing about its meaning.

## Decision

1. **Who.** An approval is an explicit act of a human operator whom the host accepts as approver. The list of approvers, each a GitHub user id with
   their public keys, is configuration of the host, outside of every repository. It is never read from the place where the approvals are.
2. **Source of truth: a ledger on GitHub.** Approvals are records, each with a detached signature, in a protected branch of a repository used only for them.
   No worker has access to write there. The Registry keeps a reference and the local history. It can never make an approval valid.
3. **The signature is on the record**, not on the commit. A squash merge or a merge button replaces the author's commit, and GitHub signs that one itself.
4. **One line of entries for each project**, numbered, each naming the hash of the one before it. The **last entry** is the only one that counts: an approval is in force until any
   entry follows it. A revocation is an entry too. Entries are only added, and that is checked in the history of the branch: GitHub's rules do not forbid a pull request that deletes a revocation, or a
   merge that leaves it behind. Each entry names its ledger, so that a new one does not accept the entries of the old.
5. **`config.approved_hash` is the SHA-256 of the canonical record** of the approval in use on this host, and `null` when there is none. It is not the hash of the configuration.
6. **What it names:** the project, the repository, the bootstrap operation, the configuration, the policy, the artifacts at one commit, and the revision of this spec.
7. **Ended is for good.** What ends an approval is read from things that keep their history (the ledger, the base branch, the operations and configurations of the Registry), not from a comparison of
   the present alone. So the same values coming back do not bring it back.
8. **Ended is not the same as unusable.** An error, a missing proof, a block or a verification that does not pass now stop the use and say nothing about the approval.
9. **Without proof there is no use.** The protection of the branch of the ledger and of the base branch of the project, the signature of an accepted approver, and that workers are kept
   from all of this have to be proved **now**. This holds for every run, also one that a person starts.
10. **Three separate permissions.** Approval of a project, approval of a ticket and authorization to merge have different records and purposes. None implies another, and a signature for one is
    not valid for another. A run asks for its own approval again before each external effect, never passes to a newer one, and after one refusal only closes what is open.
11. **Greenlight verifies and never signs.** No part of it holds, asks for or passes on a credential that can approve. No worker does either.

The rules in detail, with the format of the record, are in the [spec](../spec/v1.md#approval-of-a-project).

## Threats

| Threat | Answer |
|---|---|
| A worker approves its own project with the operator's GitHub login (F1) | a merge or a review proves nothing here; the signature does, with a key the worker does not have |
| A worker on the same machine signs with the key of the operator, or adds its own to the approvers | no approval can be used until workers are proved to be kept apart (spec §12, §17); the key should need a touch or a passphrase each time |
| Someone adds themselves as approver where the approvals are | the list is on the host |
| A record is copied to another project, or a signature made for something else is used | the record names project and repository; the signature has its own namespace |
| The approved state is left and restored: rollback and apply, another plan and its rollback, an edit and its revert, a spec that goes back, an approver who returns | read from what keeps its history: the operations since the last one the approver knew, the revision of the configuration, the base branch since the approved commit, the highest revision of the spec, the removed keys |
| The base branch is rewritten, or moved forward to a merge that hides an edit | it has to be protected too, and descend from the last commit the host has seen; every commit that descends from the approved one, also of merged branches, has to have the approved files |
| The ledger is replaced to get rid of a revocation | each entry names the repository of its ledger |
| An entry is deleted, rewritten or hidden, by a pull request that breaks no rule, or an old state of the ledger is shown | chain of hashes, no commit of the branch that is not an addition, and the last commit each host has seen |
| Two approvers act at the same time | the same number in the ledger: only one can be merged, and replacing it is a change |
| A damaged signature or an error of GitHub is taken for a revocation | it stops the use and ends nothing |
| A revocation arrives in the middle of a run | the question before each effect; one that was already started is reconciled and is the last |
| The Registry is edited to look approved | the reference has to be the last entry of the ledger, checked now |

## Consequences

- **Nothing can be approved today.** No command writes, reads or uses an approval; there is no list of approvers and no ledger, and workers run as the operator. B1 can be built and tested with synthetic approvals,
  and cannot take real work before the owner has a protected ledger, a key, a protected base branch in the project, and workers that are kept apart (§17, question 1).
- Restrictions of the GitHub plan apply: where the branch of a private repository cannot be protected, approvals cannot be used. The `main` branch of this repository is not protected either.
- `schemas/v1` does not change. The record of an approval is a format of its own, like the policy documents. The project contract accepts the new meaning of `approved_hash` as it is.
- A new revision of the spec ends every approval (it says so since revision 1). So does an edit of `AGENTS.md` or `CLAUDE.md`, also one that was undone later.
- Restoring a Registry needs a command that leaves every approval unused. A database copied back by hand cannot be told from the original: a limit.
- An approver who loses a key gets a new one, and the approvals signed with the old one end.
- **A ticket that edits `AGENTS.md` or `CLAUDE.md` and undoes it ends the approval**, unless its pull request is squashed. It is the price of not trusting the shape of the history.
- The restrict-only rule of the configuration ([policy.md](../policy.md)) stays as it is. Loosening a configuration would need its own decision; this approval is of a configuration that is already recorded.
- `tests/core/approval_model.py` is the set of rules as a small program, and `test_approval_model.py` its cases, with throwaway keys and local repositories. It is not part of
  Greenlight. B1 has to give the same answers.

## Alternatives

- **A GitHub review by an allowlisted account.** Simple, and tied to a commit. But while F1 stands, whoever has the login has the review; it is of a pull request, not of a state; and
  revoking or listing them needs more structure anyway.
- **A signed commit.** The signature would be lost or replaced when the pull request is merged, and it covers a tree, not a decision.
- **Approvals in the repository of the project.** One place less, but a worker has write access to that repository, and a mistake in its protection would be enough.
- **An expiry date.** A guess about how fast things change; the checks are made again each time work is taken (ADR-0006).
- **The approval in the Registry.** It is on the machine of the worker, and is protected from bugs, not from someone (spec §12).
