# ADR-0009: The controller and the workers are separate identities

- Status: Proposed. The owner decided its four principles on 2026-12-24, in the review of #46, and asked for this record. It is accepted when a human merges it.
- Builds on [ADR-0005](0005-separation-of-powers-and-autonomy-gate.md) (roles and threat model) and [ADR-0007](0007-project-approval-model.md) (nothing is approved while workers are not kept apart)
- Built and proved in #47, which blocks the first real run. Nothing of it exists yet

## Context

Greenlight starts a program that it does not trust: a coding agent that reads untrusted text and changes files. Phase B3 put a supervisor between both. It limits a session, follows its processes, ends only what is proved to belong to it, and keeps
nothing of what was said but numbers and known words. All of that is done by one system user for another program **of the same user**, and the kernel protects a user from others, not from itself. So a worker of today could read the operator's credentials, merge with the operator's login (finding F1), write in
`GREENLIGHT_HOME`, end the supervisor or get away from it.

Spec §12 already asks for a separate worker identity, and §17 leaves open which one.

## Decision

**1. Two sides.** The **controller** is Greenlight: the Registry, the leases, the ledger of attempts, the supervisor, approvals, gates and everything that has an effect outside. A **worker** is a session of a provider: it gets a prompt and a worktree, and gives back
files and an answer. A worker decides nothing, and what it says of itself is not a proof.

**2. An identity of its own.** A worker runs as a system identity made for workers, which is neither the one of the controller nor the one of the operator. The kernel keeps them apart, not a convention. That identity
- cannot read or write `GREENLIGHT_HOME`, the home of the operator, or another project or run;
- cannot signal, trace or replace a process of the controller or of the operator;
- lets the controller ask the system, and not a list that it looked at, whether anything of a session is left, and end all of it and nothing else;
- has limits for all of a session together, which the system keeps: storage, memory, processes and time.

**3. Isolated credentials.** A worker never has a credential of the operator, of the controller, of an approver or of another run. What a session needs (its provider, and at most a branch of its repository) is made or lent for that session, reaches it in a way that leaves
no copy in an argument, a file, a log or a record, and is taken back at its end, also after an interruption.

**4. The least permissions, by role.** They are of the role, not of the provider:

| Role | Files | GitHub | Never |
|---|---|---|---|
| implementer | writes in its worktree and in its own temporary directory | later: pushes its branch and opens a pull request | merge, approve, the ledger, the rules of a branch, a trusted check |
| reviewer, verifier | reads | reads | writes anywhere |
| controller | `GREENLIGHT_HOME`; the operator's checkout is read | what the approvals of a claim allow | signs an approval ([ADR-0007](0007-project-approval-model.md)) |
| operator, approver | theirs | merges, and signs approvals | is imitated by any of the others |

So `--sandbox workspace-write` of Codex and `--permission-mode acceptEdits` of Claude Code are for the implementer. The `--sandbox read-only` of spec §11 is for the reviewer. No reviewer is started yet, and it gets an adapter of its own.

**5. A GitHub App, later.** What a worker does on GitHub will be done as a GitHub App, with an installation token of short life, for one repository, that can write contents and pull requests and cannot administer, change workflows or get around a ruleset. It is
not the login of a person, so what a person did can be told from what a worker did. It needs the ruleset of D5. Until then a worker has no access to GitHub at all.

**6. Without proof nothing starts.** That the two are apart is checked right before each session. As long as it cannot be, there is no worker on a host (`providers.workers()` is empty), whatever the configuration says. No setting, flag or approval replaces it.

**7. A doubt is for a person.** Where the controller cannot prove that a session has ended, the run keeps its lease and its place on the host until a person confirms it. No worker can, and nothing that works by itself may.

## Threats

| Threat | Today (B3) | With this |
|---|---|---|
| A worker merges or approves with the operator's login (F1) | no worker can be started | it has no such credential, and GitHub refuses its own |
| It changes the Registry, a lease or a confirmation | what the supervisor wrote is checked for its form; what is false and has the right form is believed | it cannot write there |
| It ends the supervisor | nothing is taken for ended, and a person has to look | it cannot reach it |
| A process hides from the supervisor | on Linux it is adopted, and found. On macOS it is noticed if it kept anything that the provider was given, or if a look showed who started it; if not, it is not | the system is asked for everything of that identity |
| A process of somebody else is ended by mistake | only one that is proved to belong to the session gets a signal, and the kernel is asked for that one. A program of the same user could give the mark of a session to somebody else on purpose | what ends a session can reach that session only. #47 has to prove that for what it chooses |
| It fills the disk | the kernel limits each file, and the supervisor what is printed; the whole is only looked at a few times each second | a limit for all of it, kept by the system |
| A secret gets into a record, a log or a page | nothing that was said is kept, only numbers and known words | the worker does not have secrets of others |
| It reads or changes another project | nothing prevents it | it cannot |

## Consequences

- **No real run before #47.** It has to choose the mechanism for macOS and for Linux (a system user, a sandbox, a container or a virtual machine), build it, and prove it with real processes of that identity. This record does not choose one.
- Setting it up needs an administrator once. Greenlight does not get those rights, and does not create users or credentials by itself.
- The worktree belongs to one side and is used by both. How it is handed over is a part of #47.
- The spec does not change here: §12 already asks for it. Question 1 of §17 is answered as an architecture and stays open for the mechanism. The next revision of the spec comes with #47. `schemas/v1` does not change.
- Everything that B3 does stays useful: limits, supervision and records without text are the second line behind the identity, not a replacement for it.

## Alternatives

- **Trust the options of the provider** (`--restricted`, `--sandbox`). They are used, and are a good second line. They are made by the vendor, differ between the two, and cannot be the proof.
- **One identity, and more supervision.** B3 went as far as that goes. What it cannot see, another round of it would not see either.
- **Only a container.** It could be the mechanism. It is not the decision: credentials, GitHub and the question of who may confirm are outside of it.
