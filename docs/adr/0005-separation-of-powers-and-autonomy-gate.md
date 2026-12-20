# ADR-0005: Separation of powers, threat model and the autonomy gate

- Status: Accepted (2026-12-20, decision D5)
- Findings: [baseline v0.3.1](../baseline-v0.3.1.md#security-findings)

## Context

The rules that allow a merge must be more trustworthy than the agent whose work they judge. Today
the headless worker runs with the operator's `gh` identity (`repo`, `workflow`), its allow list
contains `gh api:*` and `git push:*`, and `main` has no ruleset (finding F1).

## Threat model

| Actor / input | Threat | Mitigation in v1 | Status |
|---|---|---|---|
| Implementing agent | merges or pushes to the base itself (F1) | human-only merge; documented ruleset; separate worker identity | **open: blocks autonomy** |
| Implementing agent | reports a PR that is not its own or targets another base (F3) | gate verifies repo, base, head branch, author and run binding | open (A4 test) |
| PR code | produces a check with a required name from an untrusted source, or edits the trusted workflow so it reports success (F4) | gate requires source identity: app + workflow file identical to the base's (`workflow_from: base`); a PR touching it is HIGH | open (A4 test) |
| Worker under the core's OS account | edits the Registry, Journal or checkpoints in `GREENLIGHT_HOME` | separate OS user or sandbox without write access to `GREENLIGHT_HOME` | **open: blocks autonomy** |
| Direct `greenlight.sh` run | drives a repository the core holds (legacy lock is per `STATE_DIR`) | `run --legacy` takes the lease; `doctor` reports a live legacy pidfile; runbook rule | partial until the legacy runner takes the lease |
| Launch state | required checks read from a non-base branch (F5) | policy loaded from the protected base / control plane | open (A4 test) |
| Concurrency | two runners drive one repository (F6), crash duplicates a PR (F2) | repository lease; effect intent/reconcile | open (A4 tests) |
| Issue/PR/log/notes text | prompt injection into commands or approvals | text is data; approvals are identity-bound records | by design |
| Config inside the target repo | relaxes global policy | restrict-only layering; hashes pinned per run | by design (P2) |
| Dashboard | XSS, path traversal, remote exposure | escape, canonical ids, loopback only, read-only | by design (B5) |
| CI | PR code reads a write token | `permissions: contents: read`, `persist-credentials: false`, no `pull_request_target` | done (#9) |

## Decision

- Four roles with separate identities: **worker** (branch + PR only), **reviewer/verifier**
  (read-only), **gate** (reads trusted state and policy, emits decisions), **merger** (minimal,
  allowlisted per `project_id` + repository, kill switch, audit).
- Merge mode is `human-only` by default; `shadow` only records what a gate would decide. No other
  mode exists in v1.
- The autonomy gate opens only when every precondition in spec §12 holds, verified on GitHub, and
  the owner approves a specific repository and risk level. HIGH risk is never automatic.
- Branch protection is documented, not configured, by Greenlight (D5).

## Consequences

- Until F1 is closed, every PR waits for a human no matter what the gate says.
- A change to the gate, policy, evals or this ADR is HIGH risk and cannot be approved by the agent
  that made it.
