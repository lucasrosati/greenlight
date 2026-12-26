# ADR-0013: A reviewer has no tools, and its answer is an opinion that can stop and never prove

- Status: Proposed 2026-12-26 (#81). It is accepted when its PR is merged by the owner
- Spec: [§7](../spec/v1.md#history-phase-and-end), [§11](../spec/v1.md#11-resources-cost-and-providers), [§12.2](../spec/v1.md#122-review), revision 9
- Builds on [ADR-0009](0009-controller-and-workers-are-separate-identities.md) (who may do what), [ADR-0011](0011-verification-is-of-a-commit-and-by-approved-commands.md) and [ADR-0012](0012-the-ticket-says-what-shows-each-criterion.md) (verification)

## Context

A run says `review` after a verification that holds, and nothing could. §11 names `codex exec --sandbox read-only` for it. Five questions were open:

1. **What may a reviewer do?** A read-only sandbox keeps it from writing. It can still run every program that is there, also the scripts of the project that a worker wrote.
2. **What does it look at?** A worktree has more than the commit, and its `.git` is the worker's.
3. **What is its answer worth**, next to a result that commands proved?
4. **What is done with one that is no answer**, or that says two things at once?
5. **May its text be kept?** Until now nothing that a provider wrote is ([providers.md](../providers.md#what-is-recorded)). A finding without its text is of no use.

## Decision

1. **A reviewer has no tools.** It gets one text that the core makes, in an empty directory, and answers. So there is nothing that it could edit or run, and what it was given is known to the byte.
2. **It is asked only after a verification that holds**, and reads its result. No opinion changes it. A review passes only while that verification holds.
3. **Its answer has a closed form**, and amounts to one of three words. What is not in the form, not whole, of something else, contradictory or over a limit is `UNKNOWN`.
4. **A failure is of the work.** It is not asked again until it passes, for this commit under this approval, whoever would be asked and in whichever run. The same if an answer that counts for nothing says that something is wrong: that is for a person.
5. **The findings are kept**, bounded and in their form, in the private evidence of the run. Everywhere else there are counts, known words and digests.
6. **The reviewer is another provider than the one that implemented**, by the configuration and by the attempts of the run.
7. **Shadow mode.** A review starts nothing and authorizes nothing. After it comes a person, also after a pass.

## Consequences

- The reviewer sees the change with 20 lines around each part, and no other file. That is less than a person has. It can be given more later, by the core and as text.
- A change of more than 1 MiB is not reviewed, and neither is one with a file that is no text, for example a picture. A person looks at those. For some projects that is every second change, and showing pictures needs a decision of its own (#80).
- An older dashboard shows the events of a review as damaged: it does not know their contracts. `schemas/v1` does not change: it has had the phase, the classification, the gate and both types of event since A2.
- The database gets two tables. A new revision of the spec ends every approval that names the one before. There are none.
- The options that take the tools away were read and not tried. The first host has to prove them, and #47 has to enforce them.
- A pass is worth what the model is worth. How good it is, is for the evals of phase D.

## Alternatives

- **Let it read a copy of the commit.** It would see more. Codex reads with a shell, and with a shell it can run what is in the copy. To allow only some commands means to understand every command line.
- **Let it comment on the pull request.** There is none yet, and a comment is an effect that needs an approval and a credential.
- **Take an answer apart as well as possible**, for example a JSON in a text. Then what counts depends on how it is taken apart, and somebody who writes into the change can aim at that.
- **Ask several times and take the majority**, or until it passes. That is how a fault that one of three finds is outvoted.
- **A failure that ends when the reviewer changes.** Then a new version of a program would make faults go away.
- **Keep only counts.** Then somebody has to pay for the same review again to learn what it said.
- **Take over a pass after an interruption.** It is cheap, and nobody would have looked whether it is still about what is there.
