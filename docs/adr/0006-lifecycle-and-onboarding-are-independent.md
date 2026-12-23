# ADR-0006: Lifecycle and onboarding are independent dimensions; eligibility is decided, not stored

- Status: Accepted (2026-12-22, owner's decision on #26)
- Spec: [§5](../spec/v1.md#5-project-lifecycle), revision 2

## Context

Revision 1 of the spec had one line of states for a project, with `ONBOARDING` between `DISCOVERED` and
`REGISTERED` while a bootstrap plan "exists or is being applied". What was built (P1–P5) is different:

- a project is registered before its bootstrap can be planned, so that order never happens;
- a registered project can be onboarded, rolled back and onboarded again, and can be `BLOCKED` at any point of it;
- the project contract already has a second field for this, `onboarding.state`, and each bootstrap operation is
  stored with its steps.

B1 is the first phase that chooses projects to work on. It must not read either field as "this project may run".

## Decision

1. **Two dimensions.** `lifecycle` says what the operator lets happen to a project. `onboarding.state` says how far its
   bootstrap is. Neither implies the other. No revision of a record changes both.
   A command may look at the other dimension, and refuse because of it: `init --apply` needs `REGISTERED`, and
   `init --verify` does not pass while the project is `BLOCKED`.
2. **`ONBOARDING` is never written.** It would repeat what `onboarding.state` and the stored operations say, and could
   disagree with them. The value stays in the v1 contract, which is closed (§14). Greenlight's own database refuses it.
3. **Eligibility for tickets is decided when work is taken, and never stored.** The seven requirements are in
   [spec §5](../spec/v1.md#eligibility-for-tickets). Whoever takes work evaluates them again, under the project's lock, and commits the claim only
   if the record and the approval are still at the revision that was evaluated. The stored `verified`, the last result of `doctor` and `READY` are
   history: they can make a project ineligible, and never supply the proof that is needed now.
4. **An approval is of exact content.** It names the project, the repository and three hashes: `effective_config_hash`,
   `policy_hash` and `onboarding.plan_hash`. One of them alone is not enough: the first covers `project_id`, branch,
   profile and policy, but not the repository or the files; the plan covers those. The files have to be as the approved plan left
   them: `init --verify` alone would accept a manifest and a block of `AGENTS.md` that were changed together, under the same `plan_hash`. An
   approval that ended does not come back when the same hashes do.
5. **A provisional identity is never eligible.** Such a project can be registered, configured and onboarded
   (#31).

## Consequences

- No database migration and no contract change: this describes what is stored today. Nothing becomes `READY` with this
  ADR, and nothing evaluates eligibility yet.
- **The v1 contract is not the check.** For `READY` it requires `onboarding.state` `verified`, a `doctor` status `ok`, no blocked reasons, and that `approved_hash`,
  `effective_config_hash` and `policy_hash` are not null. It accepts a provisional identity, a verification without a `plan_hash`, a `doctor` result of any age or of no
  date, and an `approved_hash` that is not related to anything. `tests/core/test_lifecycle.py` keeps the list. B1 cannot conclude any of the requirements from a valid record.
- **For B1:** the contract requires `onboarding.state = verified` and an `approved_hash` in a `READY` record. So whatever
  takes one of them away, such as a new configuration, a rollback or a failed verification, first has to take the project out of `READY`: this is
  the one place where the dimensions meet, and it is the contract that says so.
- **For B1:** a test for each kind of interruption of a bootstrap (killed at each write of an apply and of a rollback) in which the
  project is not chosen.
- **The files of a bootstrap have to be merged first.** Work starts from a commit that GitHub gives, and bootstrap leaves its files uncommitted.
- **An edit of `AGENTS.md` or `CLAUDE.md` ends the approval**, also outside Greenlight's block. That is what spec §6 already asks for these files. A change of a manifest
  ends it only if it changes the commands.
- Evaluating again costs a few lookups on GitHub and reading a few files each time work is taken. Without a connection no work is
  taken.

## Alternatives

- **Store `ONBOARDING`**, as in revision 1: a migration of the `CHECK` constraint, and new rules for a project that is
  `BLOCKED` or already `REGISTERED` when a plan is applied, to say again what another field says.
- **Store an `eligible` flag, or trust `verified` for some time.** Files, policy, remote and GitHub change without telling Greenlight. A
  flag would be true about the past, and any time limit would be a guess about how fast that happens.
- **A v2 contract** without `ONBOARDING` and with the approval bound to the three hashes. Possible later; not needed to decide this.
