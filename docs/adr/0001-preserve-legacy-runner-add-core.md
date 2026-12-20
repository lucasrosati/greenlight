# ADR-0001: Preserve the legacy runner; add a core beside it

- Status: Accepted (2026-12-20)
- Spec: [v1 §1, §3](../spec/v1.md)

## Context

`greenlight.sh` (bash 3.2, 660 lines) is a working serial runner with a documented phase machine,
an offline harness (#9) and production use. The multi-project goals need durable structured state,
atomic leases, an HTTP endpoint and JSON contracts, which bash 3.2 does poorly.

## Decision

- `greenlight.sh` stays as the **legacy mode**, behavior unchanged, guarded by the offline harness.
  It is edited only by a ticket that explicitly authorizes it and keeps the harness green.
- New capabilities live in a separate core (ADR-0002) behind one CLI, `bin/greenlight`: the legacy
  entry is explicit (`greenlight run --legacy …` delegates to `greenlight.sh`), every other
  subcommand goes to the core.
- Fixes for findings F2–F6 land in the core's path first; any change to the legacy runner is its own
  ticket with a harness test that fails before and passes after.

## Consequences

- Two entry points exist for a while. The repository lease (spec §10) covers `greenlight run
  --legacy`, but not a direct `./greenlight.sh` invocation, which only checks its own `STATE_DIR`
  pidfile; closing that needs a ticket that authorizes changing the legacy runner.
- No rewrite of bash for preference; migration is per capability.

## Alternatives

- Rewrite the runner in Python now: rejected, it discards a tested behavior and mixes two risks.
- Grow the bash runner: rejected for SQLite/HTTP/JSON Schema work.
