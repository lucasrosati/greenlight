# ADR-0015 — Private checkpoint projection

- Proposed for #91, HIGH, subject to human review
- Implements [spec v1 §9.4](../spec/v1.md#94-resume-and-cognitive-checkpoints) under [ADR-0010](0010-history-phase-and-end-are-three-things.md)

## Context

A committed checkpoint and its Journal event already form a transaction. A person may start the next session after a crash, with an incomplete export or with a note from before the work changed. The private tool stores human logs under project and session identities. Its normal save operation deliberately chooses a fresh timestamped name on every call.

## Decision

Keep the adapter in `core/greenlight_memory`, outside the operational package. Register explicit CLI actions. Take a read-only snapshot of the committed ledger and WAL, verify the full run with the Checkpoint Engine, and match the scoped Journal events. Check the registered repository locally and require a named private binding. The adapter writes a projection in the existing private session format. It owns no database, cursor, scheduler or mutable approval state.

The key is the private project, Journal identity and event ID. The deterministic filename is independent of time and of the session running the command. Exporters serialize on the session directory. Each writer syncs a private staging file, links it to the final name without replacement, removes only its staging name, syncs the directory and checks the final bytes. A reader holds a shared lock and compares each expected file with the canonical record. It never executes or trusts a note.

## Alternatives considered

- Calling the personal save command for each retry can duplicate the same event after an interruption. A cursor stored elsewhere introduces another commit boundary and can hide a missing note.
- Writing a private file inside the checkpoint transaction ties operational progress to a separate filesystem and can publish an uncommitted fact.
- Interpreting narrative to select a phase bypasses the ledger, current approvals and evidence checks.

## Consequences

Storage failure is visible to the caller and leaves operational history intact. The operator can replay an interrupted run without redoing work. The adapter depends on the private store's directory and identity conventions. A change to that format needs an interoperability check. Consolidation stays a separate human decision at retrospective. No global skill, host job or synchronization setting changes.

See the [operator guide](../private-checkpoints.md) for the exact record, recovery procedure and limits.
