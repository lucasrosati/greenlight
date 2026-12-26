# ADR-0012: The ticket says which check shows which criterion, and its approval names that

- Status: Accepted (2026-12-26, owner's decision on #76, before its merge)
- Spec: [§7](../spec/v1.md#issues-that-are-tickets), [§12.1](../spec/v1.md#121-verification), revision 8
- Builds on [ADR-0008](0008-ticket-approval.md) (the form of a ticket and its approval) and [ADR-0011](0011-verification-is-of-a-commit-and-by-approved-commands.md) (verification)

## Context

ADR-0011 decided that a criterion which nothing shows is `UNKNOWN`, and left open who says what shows it. Without an answer no verification can pass on a real host. The one who says it decides what "done" means, so it has to be a person who approves, and not the worker, not a model and not a guess from names.

## Decision

1. **A ticket has a third section, `Verification`**, with one line for each criterion: the ids of the checks that show it, or `none`. It has to be there, and be complete. Nothing is derived from the text of a criterion.
2. **The signed approval names the mapping** as Greenlight read it, next to the criteria and the dependencies. Another one ends the approval.
3. **It names checks and brings none.** A check that the configuration of the project does not have is refused before work is taken. What a check runs is approved with the project, and only there.
4. **The claim records it**, in its own transaction, and a verification reads it there. The manifest names it, and the approval that it came from.
5. **`none` is allowed, and it is not a success.** Such a criterion is `UNKNOWN`, and a verification of that ticket does not pass.
6. **No opinion of a model turns an `UNKNOWN` into `PASS`** (owner's decision, 2026-12-26), of such a criterion or of any other. The reviewer (C3) has a gate of its own, and what it says stays there.

## Consequences

- This is a new revision of the spec, and a new field in format 1 of the record. ADR-0008 allows that for as long as there are no approvals: there are none. After the first one, another field needs another format.
- An Issue that was written for revision 7 is not a ticket any more, until it has the section. No Issue was approved.
- A ticket for a project with no checks says `none` for every criterion, and can be worked on. It cannot be `VERIFIED`.
- A check called `none` cannot be named by a ticket: the criterion is then `UNKNOWN`.
- A name in a ticket keeps its meaning: a configuration can add checks, and dropping, renaming or changing one is refused as a loosening ([policy.md](../policy.md#unauthorized-changes)).
- Whoever approves a ticket has to know the checks of the project. `config show` has them.
- A run that was claimed before this has no mapping, and its criteria stay `UNKNOWN`. There is none outside of tests.
- `schemas/v1` does not change. The database gets one table, `claim_checks`.

## Alternatives

- **In the configuration of the project.** It is approved once for all tickets, and `AC1` is another thing in each of them.
- **In the text of each criterion**, as `(unit, types)` at its end. Then every criterion would have to be read for something that is not its text, and a word in brackets could be taken for a check.
- **The section can be missing, and that means that nothing shows anything.** Then somebody who forgot it, or wrote its name wrongly, finds out after the work was done. `Depends on` has to be said for the same reason.
- **Refuse `none`.** Some criteria cannot be shown by a command, for example how something reads. Then somebody would name a check that does not show it.
- **Names of tests instead of checks.** A worker writes them, and a report can say anything. It is finer, and can come later as a part of what a check is.
- **A model that finds the checks that fit.** What decides what "done" means would be an opinion.
