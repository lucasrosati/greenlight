# Project Registry (P1)

The Registry is the control plane's list of repositories Greenlight may work on (spec v1 §4–§5,
§13; ADRs 0001–0003). P1 only **records** projects. Registering a project grants no permission,
starts no job, changes nothing on GitHub and never makes a project `READY`. The legacy runner
(`./greenlight.sh`) is unaffected and does not read the Registry.

## Setup

Requirements: Python ≥ 3.11 (standard library only), git, and `gh` authenticated, read-only use.
`gh` resolves the repository's GitHub node id, the identity that survives renames.

The state lives outside every repository, in `$GREENLIGHT_HOME`. The default is
`${XDG_STATE_HOME:-~/.local/state}/greenlight`. Greenlight refuses a location inside a git
repository or inside an authorized root.

Authorize one or more directories explicitly. Nothing is registered by scanning them:

```bash
mkdir -p ~/.local/state/greenlight
cat > ~/.local/state/greenlight/config.json <<'JSON'
{"schema_version": 1, "authorized_roots": ["/absolute/path/to/your/projects"]}
JSON
```

A root cannot be `/` or your home directory itself.

## Commands

```bash
bin/greenlight register --repo /abs/path/to/repo --name my-app --plan   # validate and show; writes nothing
bin/greenlight register --repo /abs/path/to/repo --name my-app          # record it (REGISTERED)
bin/greenlight projects list [--json]
bin/greenlight projects show my-app [--json]        # by alias or project_id only
bin/greenlight doctor --project my-app [--json]     # re-validate; BLOCKED on drift
```

Exit codes: `0` done; `1` refused (path, remote, identity, conflict, not found, doctor failing);
`2` usage or environment (no config, Python < 3.11, state inside a repository).

## What `register` checks

- **Path:**
  - absolute, resolved with realpath (so `..` and symlinks are resolved first);
  - strictly inside an authorized root;
  - the top level of a repository's main working tree.
  - Refused: subdirectories, linked (execution) worktrees, bare repositories, anything under
    `$GREENLIGHT_HOME`, and symlinks that resolve outside the root.
- **Remote (`origin`):**
  - `https://github.com/…`, `ssh://git@github.com/…` and `git@github.com:…` all become
    `github.com/<owner>/<name>`;
  - other hosts, look-alike hosts, `http`, `file` and local paths are refused;
  - credentials embedded in the URL are dropped while parsing: they are never stored, printed or logged.
  - A repository without `origin` gets a provisional identity `local/<alias>`.
- **Identity:**
  - the GitHub node id is read with `gh api repos/<owner>/<name> --jq .node_id`;
  - if it cannot be read, registration fails closed.
- **Deduplication:** one SQLite `BEGIN IMMEDIATE` transaction, backed by unique keys on alias,
  node id, canonical remote and checkout. The same registration repeated is a no-op (`unchanged`).
  These are refused, each with its reason:
  - the same repository under another alias;
  - the same repository from another checkout;
  - a remote that changed for the same identity (an explicit reconcile is not available in P1);
  - the same remote or checkout with a different identity;
  - a taken alias.
- **Contract:** every record is validated against `schemas/v1/project.schema.json` before it is
  written, and again when read.
- **Untrusted environment and repository config:**
  - git runs without any of the caller's `GIT_*` variables, so `GIT_DIR`, `GIT_WORK_TREE` and the
    like cannot point it at another repository;
  - git runs with Trace2 and the other traces disabled through the environment. Git reads
    `trace2.*` only from the global/system config and the environment, never from `-c`, so this
    keeps a trace target from recording `remote.origin.url` and its token;
  - fsmonitor and hooks are disabled;
  - the identity lookup is `gh api --hostname github.com …`, without `GH_HOST` or enterprise tokens;
  - the core runs as `python -I -B`: no `PYTHON*` variables, and no bytecode written.
- **Race:** after the remote is read, the checkout is authorized again and must be the same
  directory (realpath and device/inode). A directory swapped in the meantime is refused.

## Lifecycle in P1

| state | how |
|---|---|
| `DISCOVERED` | the record shown by `register --plan` (never stored) |
| `REGISTERED` | after `register` |
| `BLOCKED` | `doctor` found drift: the checkout moved or disappeared, or the remote, node id or provisional status changed |

- There is no command to `READY`. The store refuses it, and a `CHECK` constraint forbids it in the database.
- `doctor` never unblocks a project. Unblocking needs an explicit operator decision, which is not available in P1.
- History is append-only (`project_revisions`, protected by triggers), and projects are never deleted.
- Journal events start with the Event Journal (B5).

## Storage

- `$GREENLIGHT_HOME/greenlight.db` is SQLite in WAL mode. The directory is `0700` and the file `0600`.
- A file lock (`greenlight.db.init.lock`) serializes the schema initialization across processes.
- `register --plan` reads the database through an immutable read-only connection. It creates no file and changes none.

## Contract validator

- `core/greenlight_core/schema.py` implements exactly the JSON Schema 2020-12 subset that
  `schemas/v1` uses.
- It rejects at load time:
  - any other keyword;
  - any `format` other than `date-time`;
  - external `$ref`s;
  - regex constructs without an exact equivalent: `(?…)`, backreferences, `\p`, `\b`, `\B`,
    `\A`, `\Z`, `\z`, possessive quantifiers, and negated shorthands inside a class.
- Patterns keep their ECMA-262 meaning, the JSON Schema dialect. They are translated for Python:
  - `$` is the end of input (Python's `$` would also match before a final newline);
  - `.` excludes the ECMA line terminators;
  - `\d` and `\w` are ASCII;
  - `\s` is the ECMA whitespace set.
- Conformance is pinned by `tests/contracts/v1-cases.json`, the 57 cases from A2 (#11) stored as
  patches with their verdicts, and by keyword tests in `tests/core/test_schema.py`. No JavaScript
  validator or other project is involved.

## Limits (P1)

- Defaults for config, policy and agents are placeholders until P2. They grant no capability.
- A renamed repository, or a checkout moved to another path, is refused, not reconciled.
- `--plan` reads a snapshot. A registration that commits concurrently can still change the outcome of
  the real `register`, which decides inside its own transaction.
- The path is re-checked after the identity is read, not inside the database transaction. Two swaps
  go undetected: one made after that re-check and before the insert, and one made and undone
  before the re-check (git opens the checkout by path). Write access to an authorized root is
  trusted (spec §12: the worker's local reach is an open autonomy precondition).
- Contract note for the Event Journal (B5): `event.schema.json` rejects credential-like payload keys
  with an ECMA-262 pattern anchored by `$`. It therefore does not reject a key such as `"token\n"`,
  which ECMA-262 and this validator agree on. The Journal writer must reject keys with control
  characters. Tightening the pattern is a contract change (v2).
- Autonomy stays blocked (spec §12).
