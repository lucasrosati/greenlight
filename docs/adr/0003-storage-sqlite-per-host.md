# ADR-0003: Storage: one SQLite database per host

- Status: Accepted (2026-12-20, decision D2)

## Context

The Registry, the Event Journal, checkpoints and leases need atomic writes, uniqueness constraints,
ordered replay and concurrent readers (the dashboard) on one machine. The legacy runner uses
append-only text files whose lock is check-then-write (finding F6).

## Decision

- One SQLite database in WAL mode at `${GREENLIGHT_HOME:-${XDG_STATE_HOME:-~/.local/state}/greenlight}/greenlight.db`,
  outside every repository. Every row carries `project_id`; queries are scoped by it.
- Writes use `BEGIN IMMEDIATE`; a checkpoint and its event commit in one transaction; leases are rows
  with a unique key per repository and ticket.
- The journal's `event_id` is the row id and the replay cursor.
- Artifacts are files under `artifacts/<project_id>/<run_id>/`, referenced by sha256.
- The legacy `state/` files are not migrated or touched; legacy mode keeps them.

## Consequences

- Single host. A second host needs a new ADR (the VPS is out of scope).
- Backups are a file copy of the database with SQLite's backup API.

## Alternatives

- Postgres: no proven need for several hosts or services.
- JSON files with lockfiles: reproduces the non-atomic lock problem.
