# ADR-0014: What the dashboard may show of GitHub, of evidence and of a model

- Status: Proposed 2026-12-26 (#89). It is accepted when its PR is merged by the owner
- Adds to [ADR-0004](0004-control-center-local-read-only.md) (local, read-only), and does not change it. Builds on [ADR-0010](0010-history-phase-and-end-are-three-things.md) and [ADR-0013](0013-a-reviewer-has-no-tools-and-its-answer-is-an-opinion.md)

## Context

The Control Center has to show tickets, pull requests, verifications and reviews in one place. Three things about that were open:

1. **Where is a pull request from?** The core opens and watches none. The dashboard asks no other computer, and has no credential for one.
2. **Does a result still count?** Only the core can say it, after it looked at the work with git and with the lease of the repository. The dashboard has neither.
3. **What a reviewer found is a text of a model about code** that can be private. A loopback port has no owner: every program of the computer can read it (#57).

## Decision

1. **What is shown of GitHub is what was seen there, and when.** The core can write down the state of an Issue and of a pull request: numbers, known words and a commit, with no title, no text and no name. The table is only added to, and the event is `github.observed`, which v1 has. Nothing is decided by it: whatever the core has to know of GitHub, it asks for anew.
   Where nobody looked, that is said, and not "open". If something happened in the run of a ticket after somebody looked, that is said too.
2. **The dashboard reports observations.** The operational phase, historical verdict, recorded relevance and file integrity are distinct. Project, approval, run, attempt, commit and manifest identify a result. A later checkpoint can show different work even when a run stops before the next phase transition. A later configuration revision can invalidate a result despite an unchanged phase. Ambiguous ordering or missing attribution leaves relevance unknown. A later claim supersedes the previous run's positive results for that ticket within the same project. Every view computes that order before filtering. The PR column keeps a rejection for that exact SHA under that ticket approval across attempts and runs. A review PASS also needs the named verification and both sets of evidence. Only the core can re-evaluate current work.
3. **The text of a finding is given of a synthetic project, and of no other one.** The server decides that by the mark in the database, not the page. Of a real one there are the verdict and how many of each severity. To show more needs #57 and an authorization of the owner for that project.
   Synthetic findings go in as text and never as markup, as everything does.
4. **What was used for the implementation and for the review are two numbers**, also where there is a sum. What is not known is missing in each, and is told.

## Consequences

- No command writes down what is seen on GitHub yet, so a real computer says that nobody looked. Whoever builds that later (a pull request is an effect, and needs an identity of its own) uses what is there.
- The reader accepts GET only on 127.0.0.1. Clients using HEAD must switch to GET.
- The database gets one table. Repeat observations link to the preceding row of the same item, since the Journal records changes only. An earlier C4 preview gets the optional column at the next write. An older dashboard shows the new events as damaged, because it does not know their contracts. `schemas/v1`, the spec and the approvals do not change.
- Somebody who can write in the database can put the mark into a real registry. They can read the evidence as well.
- "Nothing newer" is not "it holds". Somebody can have changed the work since, and the core notices when it looks.

## Alternatives

- **Let the dashboard ask GitHub.** It would need a credential in a program that every page of a browser can reach, and would show another moment than the rest.
- **Show nothing of pull requests until the core opens them.** Then nobody can see whether the page is of use before that is built.
- **Keep it in the Journal only.** An event tells of something that is recorded, and is no record of its own (spec §8).
- **Hide the findings in the page.** Whoever asks the API has them all the same.
