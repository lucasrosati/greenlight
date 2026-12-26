# ADR-0008: Approval of a ticket: its own signed record in the same ledger

- Status: Accepted (2026-12-23, owner's decision on #35)
- Spec: [§7](../spec/v1.md#approval-of-a-ticket), revision 4; decision 8 since revision 5 (#38). Answers §17, question 2, for tickets. The third section of a ticket, and its field in the record, are of [ADR-0012](0012-the-ticket-says-what-shows-each-criterion.md), revision 8.
- Builds on [ADR-0007](0007-project-approval-model.md)

## Context

ADR-0007 decided how a project is approved, and left open where the approval of a ticket lives. An Issue can be edited by whoever has write access, which today includes the worker (finding F1), and GitHub shows
only its last text. So an approval has to name the exact text, and a change that was undone has to be noticed.

## Decision

1. **The same protected ledger, and a signed record**, by an approver whom the host accepts.
2. **Independent of project approvals:** its own kinds (`ticket-approval`, `ticket-revocation`), its own chain of entries for each Issue, and its own signature namespace. Neither is ever accepted for the other. Work needs both.
3. **What it names:** the project, the repository, the Issue, the hash of its title and body, the acceptance criteria and the dependencies as Greenlight read them, and the revision of the spec. A change of any of them ends it.
4. **Changed back is changed.** GitHub counts the edits of a body and the changes of a title. The record names both counts. More of them now is a change, whatever the text says; fewer of one is missing evidence, whatever the other says.
5. **An Issue that is a ticket has a fixed form** for its criteria and dependencies, and what the page would hide is refused. The approver signs what Greenlight read, so a page that still looks different misleads nobody who reads the record.
6. **A dependency is met by a merge, not by a closed Issue.** Anyone with write access can close one.
7. **A GitHub review can be evidence of review, and never the approval.**
8. **Closing and reopening the Issue ends it** (owner's decision on #38, 2026-12-23). The record names how many times GitHub says that the Issue had been reopened, and the last of those events. More of them now, with another last event, is an end. Any other difference, or a
   history that does not agree with the state of the Issue, is missing evidence: an end is for good, so it is only said when both show it and nothing in the answer contradicts it. Closing alone ends nothing, because a merged pull request closes its Issue while the run still has to finish. Resuming an interrupted run is not a reopening: it is the same claim, and keeps its approval.

## Consequences

- Nothing can be approved yet, as in ADR-0007. B1 verifies approvals with synthetic ledgers and keys only.
- The new revision of the spec ends every approval; there are none. So revision 5 adds a field to format 1 of the record. Once there are approvals, another field needs another format, and the core has to go on reading the old one: an entry it
  cannot read makes a chain unusable, and entries are never removed.
- Checking a box or correcting a typo in an approved Issue needs a new approval.
- An Issue closed by mistake and reopened at once needs a new approval too.
- An Issue without the two sections is not a ticket. The Issues this repository has so far are not.
- `schemas/v1` does not change: the contracts have no field for the approval of a ticket.

## Alternatives

- **A GitHub review by an allowlisted account.** An Issue has no reviews, and while F1 stands whoever has the login has the review.
- **A label or a comment.** Whoever can edit the Issue can make one.
- **Tickets in the chain of their project.** One place less, but every ticket would then need a new number in the chain that decides about the project, and a damaged entry about one would stop all the others.
- **Only the hash of the text.** An edit that is undone would not be seen.
- **The mark `REOPENED` that GitHub gives an Issue, instead of the count.** It is not on every Issue that was reopened, and it does not tell a second time from the first.
- **One reopening for each closing.** An Issue whose reason for being closed was changed has two closings and one reopening, and it is a good one.
