# ADR-0011: A verification is of a commit, by commands that a person approved, and holds only while nothing changed

- Status: Accepted (2026-12-26, by the merge of #66 by the owner). Which check shows which criterion is decided in [ADR-0012](0012-the-ticket-says-what-shows-each-criterion.md)
- Spec: [§6](../spec/v1.md#6-configuration-and-policy), [§7](../spec/v1.md#history-phase-and-end), [§12.1](../spec/v1.md#121-verification), revision 7

## Context

After B4 a run says "verify" and nothing can. Four questions had no answer in the spec:

1. Which commands may run? Bootstrap finds test scripts in a repository, but it only shows them. §6 says that untrusted input never becomes authority, and what is in a repository is that.
2. What is it that is verified? A worktree has more than a commit: files that git ignores, work that is not committed, a `.git` that the worker writes.
3. How long is a result good for? §12 says that evidence of an earlier commit never counts, and says nothing of the configuration, the tools or the rules.
4. What does a run do with the result? §7 has the phases `VERIFYING` and `REVIEWING`, and no rows for them.

## Decision

1. **The commands are named in the configuration of the project**, in a key of its own, `add_verification`, that a layer can only add to. This is as with the required checks of GitHub: something more has to be met, and no permission is given. That commands may run at all stays a capability. They are a part of `effective_config_hash`, and so of the approval of the project. A program is a name, and the host says what it is.
2. **A commit is verified, in a clean copy** whose content is proved to be what the commit names. Work that is not committed gets a diagnosis, which can fail and can never pass.
3. **A manifest names everything that the answer depends on.** The result holds for as long as the manifest that is made now is the same and the evidence is what it was, and this is worked out each time. Nothing stored says "verified".
4. **Four results, and the worst one counts.** What is not known is never a success. A criterion that nothing shows is `UNKNOWN`, also when everything else passed.
5. **A failure is an answer.** The same question is not asked again until it passes. One without an answer is, a few times.
6. **Shadow mode.** A verification starts nothing and authorizes nothing. After a failure, and after a pass that has no reviewer yet, comes a person.
7. **The phase says that it is or was verified, and not with what result.** It goes back to `IMPLEMENTED` when the verification does not hold any more, and to `IMPLEMENTING` when the work was changed: evidence was invalidated, as ADR-0010 wants.
8. **No model decides here.** A reviewer and evals are gates of their own, after this one.

## Consequences

- `schemas/v1` does not change. The contracts have the classification `VERIFIED`, the gate statuses and the event `gate.decision` since A2. The manifest is internal, as the plan of Bootstrap and the effective configuration are.
- A configuration without checks keeps its hashes. A new revision of the spec ends every approval that names the old one. There are none.
- The configuration is where the operator says what runs. A repository cannot bring its own checks: somebody has to name them. This is work for each project, and it is the point.
- **Nothing says which check shows which criterion yet**, so on a real host no criterion is ever more than `UNKNOWN`. The right place is the ticket, because that is what is approved for this work. It changes the form of a ticket (ADR-0008), and so it is a decision of its own.
- A clean copy has no installed dependencies. A check installs them itself, and that takes time each time. The other way, to use what is in the worktree, would verify something that nobody else can have.
- The output of a check is not kept, so a person has to run it to see why it failed. To keep it needs a way to keep secrets out of it, and there is none that is sure.
- Claude Code, as it is started, cannot commit. Its work gets only a diagnosis until a step commits it. That step has to be a part of the end of the attempt: what is committed later is other work than the checkpoint says.
- A check is code of a worker. Nothing runs it on a real host before #47.

## Alternatives

- **Commands from what Bootstrap discovered**, confirmed once. A script of a `package.json` changes with each commit, and the one who changes it would be the worker. What is approved would be a name, and what runs something else, without anybody having named it for this.
- **A new capability for each command.** A layer can only take capabilities away, so an override could never name a check, and each project would need a profile of its own.
- **Verify in the worktree.** It is faster, and says something about this worktree only.
- **Record "verified" and end it when something changes.** Then something has to notice every change, and whatever it misses is a false success. To work it out each time costs a few digests.
- **Let a failure start another attempt.** §11 allows up to two corrections. It is the right step later, and not while nobody has seen what this does.
- **Keep trying until it passes**, for tests that fail now and then. That is how a real failure passes.
- **A model that judges what cannot be measured.** That is C3 and phase D, with evidence and a gate of their own.
