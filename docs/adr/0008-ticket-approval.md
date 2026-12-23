# ADR-0008: Approval of a ticket: its own signed record in the same ledger

- Status: Accepted (2026-12-23, owner's decision on #35)
- Spec: [§7](../spec/v1.md#approval-of-a-ticket), revision 4. Answers §17, question 2, for tickets.
- Builds on [ADR-0007](0007-project-approval-model.md)

## Context

ADR-0007 decided how a project is approved, and left open where the approval of a ticket lives. An Issue can be edited by whoever has write access, which today includes the worker (finding F1), and GitHub shows
only its last text. So an approval has to name the exact text, and a change that was undone has to be noticed.

## Decision

1. **The same protected ledger, and a signed record**, by an approver whom the host accepts.
2. **Independent of project approvals:** its own kinds (`ticket-approval`, `ticket-revocation`), its own chain of entries for each Issue, and its own signature namespace. Neither is ever accepted for the other. Work needs both.
3. **What it names:** the project, the repository, the Issue, the hash of its title and body, the acceptance criteria and the dependencies as Greenlight read them, and the revision of the spec. A change of any of them ends it.
4. **Changed back is changed.** GitHub counts the edits of a body and the changes of a title. The record names both counts. More of them now is a change, whatever the text says; fewer is missing evidence.
5. **An Issue that is a ticket has a fixed form** for its criteria and dependencies, and what the page would hide is refused. The approver signs what Greenlight read, so a page that still looks different misleads nobody who reads the record.
6. **A dependency is met by a merge, not by a closed Issue.** Anyone with write access can close one.
7. **A GitHub review can be evidence of review, and never the approval.**

## Consequences

- Nothing can be approved yet, as in ADR-0007. B1 verifies approvals with synthetic ledgers and keys only.
- The new revision of the spec ends every approval; there are none.
- Checking a box or correcting a typo in an approved Issue needs a new approval.
- An Issue that was closed and reopened cannot automatically use again the approval it had before: it needs a new one (owner's decision, 2026-12-23, #38). Nothing enforces this yet. It goes into §7, in a new revision of the
  spec, and into the core before the first ticket is taken for work.
- An Issue without the two sections is not a ticket. The Issues this repository has so far are not.
- `schemas/v1` does not change: the contracts have no field for the approval of a ticket.

## Alternatives

- **A GitHub review by an allowlisted account.** An Issue has no reviews, and while F1 stands whoever has the login has the review.
- **A label or a comment.** Whoever can edit the Issue can make one.
- **Tickets in the chain of their project.** One place less, but every ticket would then need a new number in the chain that decides about the project, and a damaged entry about one would stop all the others.
- **Only the hash of the text.** An edit that is undone would not be seen.
