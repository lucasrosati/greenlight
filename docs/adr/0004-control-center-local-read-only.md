# ADR-0004: Control Center: local, read-only, no build step

- Status: Accepted (2026-12-20, decision D3)

## Context

The Control Center must show projects, runs, Issues/PRs, evals and usage in near real time, start
and stop by explicit command, consume no tokens, and never become a second scheduler.

## Decision

- Served by the core's HTTP server, bound to `127.0.0.1` by default, port configurable, started and
  stopped only by `greenlight dashboard start|stop|status`. No daemon, launchd job, tunnel or remote
  login.
- Read-only API (summary, projects, runs, events, evidence, usage, resources) over projections of
  the Registry and Journal; live updates by Server-Sent Events with `Last-Event-ID` = `event_id`,
  plus a light polling fallback.
- Static HTML/CSS/JS with no build step. Untrusted text (Issue/PR bodies, logs) is rendered as text;
  artifacts are served only by id after canonicalization (no path traversal, no symlink escape).
- Browser tests with `@playwright/test` pinned as a devDependency of `dashboard/` only, run with
  `--workers=1`.
- No action that changes state in v1: no merge, deploy, credential or protection buttons.

## Consequences

- The UI can be closed or crash without affecting execution; it rebuilds from the journal.
- Same-origin and restrictive CORS are enough for loopback; any remote access needs a new ADR.

## Alternatives

- React SPA with a bundler: more weight than the read-only views need.
