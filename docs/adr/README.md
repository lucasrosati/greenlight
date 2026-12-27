# Architecture decision records

| ADR | Title | Status |
|---|---|---|
| [0001](0001-preserve-legacy-runner-add-core.md) | Preserve the legacy runner; add a core beside it | Accepted 2026-12-20 |
| [0002](0002-core-runtime-python-stdlib.md) | Core runtime: Python ≥ 3.11, standard library only | Accepted 2026-12-20 (D1) |
| [0003](0003-storage-sqlite-per-host.md) | Storage: one SQLite database per host | Accepted 2026-12-20 (D2) |
| [0004](0004-control-center-local-read-only.md) | Control Center: local, read-only, no build step | Accepted 2026-12-20 (D3) |
| [0005](0005-separation-of-powers-and-autonomy-gate.md) | Separation of powers, threat model, autonomy gate | Accepted 2026-12-20 (D5) |
| [0006](0006-lifecycle-and-onboarding-are-independent.md) | Lifecycle and onboarding are independent; eligibility is decided, not stored | Accepted 2026-12-22 (#26) |
| [0007](0007-project-approval-model.md) | Approval of a project: a signed record in a protected ledger on GitHub | Accepted 2026-12-23 (#33) |
| [0008](0008-ticket-approval.md) | Approval of a ticket: its own signed record in the same ledger | Accepted 2026-12-23 (#35, #38) |
| [0009](0009-controller-and-workers-are-separate-identities.md) | The controller and the workers are separate identities | Proposed 2026-12-24 (#46), built in #47 |
| [0010](0010-history-phase-and-end-are-three-things.md) | History, the phase of a run and its end are three things | Accepted 2026-12-25 (#55) |
| [0011](0011-verification-is-of-a-commit-and-by-approved-commands.md) | A verification is of a commit, by commands that a person approved, and holds only while nothing changed | Accepted 2026-12-26 (#66) |
| [0012](0012-the-ticket-says-what-shows-each-criterion.md) | The ticket says which check shows which criterion, and its approval names that | Accepted 2026-12-26 (#76) |
| [0013](0013-a-reviewer-has-no-tools-and-its-answer-is-an-opinion.md) | A reviewer has no tools, and its answer is an opinion that can stop and never prove | Accepted 2026-12-26 (#82) |
| [0014](0014-what-the-dashboard-may-show-of-github-of-evidence-and-of-a-model.md) | What the dashboard may show of GitHub, of evidence and of a model | Proposed 2026-12-26 (#89) |
| [0015](0015-private-checkpoint-projection.md) | Private checkpoint projection and historical context | Proposed for #91 |

"Accepted" means the owner approved the decision on the date shown; the ADR text itself takes effect
when its PR is merged by a human. Superseding an ADR needs a new ADR and is a HIGH-risk change.
