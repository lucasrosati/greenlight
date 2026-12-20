# ADR-0002: Core runtime: Python ≥ 3.11, standard library only

- Status: Accepted (2026-12-20, decision D1)

## Context

The core needs SQLite with transactions, a loopback HTTP server with Server-Sent Events, JSON,
hashing and a test runner, on macOS (development host) and `ubuntu-latest` (CI), with no new
dependency to audit. Measured on the host: Python 3.14 (Homebrew) and 3.9 (`/usr/bin`), Node 22
(`node:sqlite` still prints an experimental warning).

## Decision

- Python **≥ 3.11**, the same floor as agent-throttle; standard library only: `sqlite3`,
  `http.server`, `json`, `hashlib`, `unittest`, `subprocess`.
- No pip packages. A dependency needs its own ADR with license, version pin and need.
- The core refuses to start on an older interpreter, naming the version found.

## Consequences

- `/usr/bin/python3` 3.9 on macOS is not enough; the doctor reports it and the operator points
  `GREENLIGHT_PYTHON` at a newer one.
- A JSON Schema validator for the v1 contracts is written in the core (subset used by `schemas/v1`).

## Alternatives

- Node 22 + TypeScript: needs a build step and an experimental SQLite module.
- Python with `jsonschema`/`pydantic`: adds supply-chain surface for a small subset of features.
