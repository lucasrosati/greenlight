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
- **Git metadata:** it must live inside the checkout. This is checked before git runs in the
  repository and before GitHub is asked. Refused:
  - `.git` as a symlink or as a file (worktree, submodule, `git init --separate-git-dir`);
  - `.git/commondir`;
  - any entry of `.git` (`HEAD`, `config`, `objects`, `refs`, `hooks`, …) that is a symlink leaving `.git`;
  - a `.git` owned by another user, or an incomplete one (git is given that exact directory and
    never climbs to an enclosing repository);
  - a repository config that uses `include.path`, `includeIf` or `url.*`, or a per-worktree remote.
- **Remote (`origin`):**
  - `remote.origin.url` is read from the checkout's own `.git/config` and nowhere else: a remote or an
    `insteadOf` in the user's or system's git config never defines the identity. An `origin` without
    exactly one URL is refused;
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
- **Consistency:** every read (`list`, `show`, `doctor`, deduplication, `--plan`) returns a project
  only if its columns, its `record_json` and the latest revision in its history agree. Otherwise
  the command is refused as inconsistent. Deduplication loads every project first, so an altered
  row cannot hide, and one inconsistent row stops registration. Nothing is repaired in P1.
- **Immutable fields:** an update cannot change `project_id`, `alias`, `repo`, `checkout_root` or
  `created_at`. `base_branch` and the policy fields change only through `config apply` ([policy.md](policy.md)).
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
| `BLOCKED` | `doctor` found drift: the checkout moved or disappeared, or the remote, node id or provisional status changed; or the policy of a configured project changed ([policy.md](policy.md)) |

- There is no command to `READY`. The store refuses it, and a `CHECK` constraint forbids it in the database.
- `doctor` never unblocks a project. Unblocking needs an explicit operator decision, which is not available in P1.
- History is append-only (`project_revisions`, protected by triggers), and projects are never deleted.
- Journal events start with the Event Journal (B5).

## Storage

- `$GREENLIGHT_HOME/greenlight.db` is SQLite in WAL mode. The directory is `0700` and the file `0600`.
- A file lock (`greenlight.db.init.lock`) serializes the schema initialization across processes.
- State files (`greenlight.db`, its `-wal`, `-shm`, `-journal` and `.init.lock`, and `config.json`)
  must be regular files of `$GREENLIGHT_HOME`. A symlink (dangling or not), a FIFO, a directory or a
  file with a second hard link is refused before anything opens it or changes its mode.
- `config.json` is strict JSON: no duplicate keys, and `schema_version` is the integer `1`.
- `register --plan` creates and changes nothing in `$GREENLIGHT_HOME`. It takes shared locks with
  SQLite's own protocol, so no commit or checkpoint can happen while it reads (a writer waits a few
  milliseconds), copies the
  database and its WAL to a private temporary directory, and queries the copy. Committed records that
  are still in the WAL are therefore seen. If the locks cannot be had for about two seconds, if there is
  a rollback journal, or if the temporary directory is not acceptable, the plan is refused. That
  directory is `TMPDIR` (or `/tmp`); it must be outside `$GREENLIGHT_HOME` and outside every git
  repository, and neither it nor its parents may be controlled by other users (a sticky `/tmp` is
  fine). The copy itself is in a new `0700` directory there; a killed plan can leave it behind.

## Contract validator

- `core/greenlight_core/schema.py` implements exactly the JSON Schema 2020-12 subset that
  `schemas/v1` uses.
- Documents must be JSON values at any depth, including where the contract is open: no
  `NaN`/`Infinity`, no non-string keys, no other Python types. The core reads and writes JSON only
  through `strictjson.py` (`allow_nan=False`, duplicate keys refused).
- It rejects at load time:
  - any other keyword;
  - any `format` other than `date-time`;
  - external or recursive `$ref`s;
  - any regex form outside an allowlist: printable ASCII literals; `\d \D \w \W \s \S`,
    `\t \n \r \f \v`, and `\` before a syntax character; `.` `^` `$`; capturing groups; `|`;
    `? * + {n} {n,} {n,m}`, optionally lazy; and classes of literals, ranges and `\d \w \s`.
- Patterns keep their ECMA-262 meaning with the `u` flag, the JSON Schema dialect: characters are code
  points. They are rebuilt for Python:
  - `$` is the end of input (Python's `$` would also match before a final newline);
  - `.` excludes the ECMA line terminators;
  - `\d` and `\w` are ASCII;
  - `\s` is the ECMA whitespace set.
- Conformance is pinned by `tests/contracts/v1-cases.json`, the 57 cases from A2 (#11) stored as
  patches with their verdicts, and by keyword tests in `tests/core/test_schema.py`. No JavaScript
  validator or other project is involved.

## Limits (P1)

- Config, policy and limits are placeholders without capabilities until `config apply` ([policy.md](policy.md)).
- A renamed repository, or a checkout moved to another path, is refused, not reconciled.
- `.git/objects/info/alternates` (`git clone --shared`/`--reference`) and symlinks deeper inside
  `.git` are not refused: P1 reads no objects and no refs.
- The temporary-directory check reads owner and mode, not ACLs: an ACL that lets another user rename
  entries of a parent of `TMPDIR` is trusted.
- `gh` keeps the operator's proxy settings; whoever can intercept that TLS connection is trusted.
- State files are checked before SQLite opens them by path. A swap by the same user in between is not
  detected; `$GREENLIGHT_HOME` is private to that user.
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
