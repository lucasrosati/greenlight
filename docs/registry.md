# Project Registry (P1)

The Registry is the control plane's list of repositories Greenlight may work on (spec v1 §4–§5,
§13; ADRs 0001–0003). P1 only **records** projects. Registering a project grants no permission,
starts no job, changes nothing on GitHub and never makes a project `READY`. The legacy runner
(`./greenlight.sh`) is unaffected and does not read the Registry.

## Setup

Requirements: Python ≥ 3.11 (standard library only), git, and `gh` authenticated, read-only use. They are
found without configuration in the [usual places](#programs-greenlight-runs).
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
`2` usage or environment (no config, Python < 3.11, state inside a repository, a missing or untrusted program, an
identity or a policy that [could not be verified](#what-doctor-records)).

## Programs Greenlight runs

`bin/greenlight` starts Python, and the core starts only `git`, `gh` and, to verify the signature of an approval, `ssh-keygen`. None of them is looked up in the caller's
`PATH` or working directory, so a file of a repository cannot run in their place.

| Program | Default | Explicit choice |
|---|---|---|
| Python ≥ 3.11 | the first in the places below | `GREENLIGHT_PYTHON` |
| git | same | `GREENLIGHT_GIT` |
| gh | same | `GH_BIN` |
| ssh-keygen | same | `GREENLIGHT_SSH_KEYGEN` |

Places, in order: `/opt/homebrew/bin`, `/usr/local/bin`, `/home/linuxbrew/.linuxbrew/bin`, `/usr/bin`, `/bin`. For
Python, `python3` is tried in all of them first, then `python3.14` down to `python3.11`. An explicit choice must be an
absolute path. If it cannot be trusted, the command is refused with the reason and exit code 2; it is never replaced
by another program.

**Trusted** means that the file, and every directory and link on the way to it:

- belongs to root or to you;
- cannot be written by others. Group write is accepted for group 0, for a group with your own user number (Linux
  private groups) and, on macOS, for `admin`, which owns Homebrew. A sticky directory such as `/tmp` is accepted;
- is not inside a git repository. The one exception is `/opt/homebrew` itself, which is Homebrew's own clone;
- is not inside an authorized root. The launcher checks its Python; the core checks all of them, in the
  commands that work on a repository.

Nothing is run before it passes, not even to ask its version. The launcher uses `/bin/bash -p`, which ignores
`BASH_ENV` and exported functions, plus `ls` and `readlink` from `/bin` or `/usr/bin`. It drops `DEVELOPER_DIR`,
`SDKROOT` and `TOOLCHAINS`, which redirect Apple's `git` and `python3`, `BASH_ENV`, `ENV` and every `PYTHON*` variable. Python, `git`
and `gh` start with `PATH=/usr/bin:/bin`. The caller's `PATH` is used for one thing: telling which tools of
a project are missing on the host, without running them.

Limits:

- A Python from pyenv, or from a virtual environment inside a checkout, is inside a git repository and is refused.
  Python, git or gh from Nix, MacPorts, Snap or a version manager need an explicit choice that passes the rule.
- An absolute path you choose yourself is your decision, wherever you are: it is not refused for being below the
  current directory, only for breaking the rule.
- The launcher reads `config.json` before any Python runs, named or found, so it takes only the closed format: the two
  keys, absolute roots, no JSON backslash escapes. If the file, or the way to it, cannot be read or understood, every
  command is refused with exit code 2 and no Python starts. Without a `config.json` nothing is authorized yet, and
  there is nothing to compare.
- `/bin/bash` must exist (it does not on NixOS or the BSDs).
- `/bin`, `/usr/bin` and the operating system are trusted. Access control lists are not read: one that lets another
  user write is not noticed.
- Variables the system's loader obeys (`LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_*`) act before the first line of the
  launcher. Whoever controls your environment can also set the variables above to any program you own.
- `bash bin/greenlight` uses the bash, and the `BASH_ENV`, of whoever typed it. Run the file itself.
- The check happens before the program starts. Someone who can already write as you, or as root, can swap it.
- The legacy runner `./greenlight.sh` still uses `PATH`.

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
- **Immutable fields:** an update cannot change `project_id`, `alias`, `repo`, `checkout_root`,
  `created_at` or `base_branch`. The policy fields change only through `config apply` ([policy.md](policy.md)).
- **Untrusted environment and repository config:**
  - git runs without any of the caller's `GIT_*` variables, so `GIT_DIR`, `GIT_WORK_TREE` and the
    like cannot point it at another repository;
  - git runs with Trace2 and the other traces disabled through the environment. Git reads
    `trace2.*` only from the global/system config and the environment, never from `-c`, so this
    keeps a trace target from recording `remote.origin.url` and its token;
  - fsmonitor and hooks are disabled;
  - the identity lookup is `gh api --hostname github.com …`, without `GH_HOST` or enterprise tokens;
  - Python, git and gh come from [trusted places](#programs-greenlight-runs), never from `PATH`;
  - the core runs as `python -I -B`: no `PYTHON*` variables, and no bytecode written.
- **Race:** after the remote is read, the checkout is authorized again and must be the same
  directory (realpath and device/inode). A directory swapped in the meantime is refused.

## Lifecycle in P1

| state | how |
|---|---|
| `DISCOVERED` | the record shown by `register --plan` (never stored) |
| `REGISTERED` | after `register`, and through the whole [bootstrap](bootstrap.md#the-lifecycle-is-another-dimension), whose progress is in `onboarding.state` |
| `BLOCKED` | `doctor` [proved](#what-doctor-records) drift: the checkout moved or disappeared, or the remote, node id or provisional status changed; or the policy of a configured project changed ([policy.md](policy.md)) |

- There is no command to `READY`. The store refuses it, and a `CHECK` constraint forbids it in the database.
- `doctor` never unblocks a project, so it blocks only on a proof. Unblocking needs an explicit operator decision, which is not available in P1.
- History is append-only (`project_revisions`, protected by triggers), and projects are never deleted.
- Each revision has its event in the [Event Journal](journal.md), in the same transaction.

### What `doctor` records

| Observed | Recorded | Exit code |
|---|---|---|
| everything was read and matches | a pass | 0, or 1 if the project was already `BLOCKED` |
| something was read and differs: the checkout, `.git`, the remote, the node id, the policy | `BLOCKED`, with what differs | 1 |
| nothing differs, but something could not be checked | **nothing** | 2 |

The third row is neither drift nor a pass. It covers `git` or `gh` failing, killed, missing or timing out, GitHub not
reachable or refusing, and files that exist and cannot be read, the [policy](policy.md#drift) included. The last recorded result stays as it was, with its own
date. When one thing differs and another cannot be checked, the project is blocked for the first, and the output names
the second in `unverified`. The remote is compared before GitHub is asked, so a changed remote blocks offline too.

- GitHub answers 404 both for a deleted repository and for one this login cannot see, so a 404 is not a proof.
- A checkout that is gone is a proof. A disk that is not mounted looks the same, unless the authorized root is on it:
  then every command is refused before anything is recorded.

## Storage

- `$GREENLIGHT_HOME/greenlight.db` is SQLite in WAL mode. The directory is `0700` and the file `0600`.
- A file lock (`greenlight.db.init.lock`) serializes the schema initialization across processes.
- `project-<project_id>.lock` keeps two operations on one project apart ([bootstrap.md](bootstrap.md#applying-a-plan-p4)). It
  is empty and stays there. `lease-<project_id>.lock` is held by whoever is at work on the project ([leases.md](leases.md)).
- `worktrees/<project_id>/` has the [worktree of each run](worktrees.md), and `artifacts/<project_id>/<run_id>/` how its [sessions](providers.md#what-is-recorded) ended: numbers and known words, and nothing of what was said in them. No command makes either yet.
- State files (`greenlight.db`, its `-wal`, `-shm`, `-journal` and `.init.lock`, the locks of projects and leases, and `config.json`)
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

## Several projects on one host

One host has one Registry (ADR-0003), and any number of projects in it. They are kept apart by `project_id` and by the identity
of their repository, not by separate files. What is done to one project does not change another:

| Of each project | How it is told apart |
|---|---|
| record, revisions, configurations, bootstrap operations and their steps | every row belongs to one `project_id`, directly or through its operation, and is read back only if it agrees with the record |
| overrides | `overrides-<project_id>.json`, which also has to name that `project_id` inside |
| effective configuration and plan | both contain the identity of the project, so equal projects have different hashes |
| a stored bootstrap operation | its plan has to name the project, alias, checkout, base branch and repository of the record it is stored under |
| files | written only through the open directory of the checkout whose identity was just checked |
| claims, what happened to them, and the lease ([leases.md](leases.md)) | every row has the `project_id`, and is read back only if it agrees with the others and with the repository of the record |
| worktrees, attempts and how they ended ([worktrees.md](worktrees.md), [providers.md](providers.md)) | each belongs to one run, and has the `project_id` and the `run_id` in its path. A run is only found by whoever works on its project |
| checkpoints, their events, the criteria of a claim and what shows them ([checkpoints.md](checkpoints.md), [verification.md](verification.md#which-check-shows-which-criterion)) | each belongs to one run, and is read back only if it agrees with the claim, with its approvals and with the ones before it |
| mutual exclusion | `project-<project_id>.lock`: operations on different projects run at the same time. `lease-<project_id>.lock`: who is at work on it |

- A project is named by its exact alias or its exact `project_id`. Part of a name, a remote, a path or the working directory never chooses one.
- A plan hash, an unfinished operation or an overrides file of another project is refused, and nothing is written, except that the refused operation may leave the empty lock file of its own project.
  One of them is more than a refusal: `init --verify` with overrides that are not the project's records that the project is not verified any more.
- An operation that was interrupted concerns only its project. The others can be configured, onboarded and rolled back meanwhile.
- A link in one checkout that leads to a file of another is skipped, like any link.

**Shared by the host, on purpose:**

- **The policy in force.** `policy/` belongs to Greenlight, not to a project. After a new global version each project keeps the configuration it has
  until its own `config apply`, and its own `doctor` says that it differs. Once one project uses a version, no project can be given an older one, and `--verify` says so.
- **The authorized roots.** While `config.json` is there and cannot be read, every command is refused ([above](#programs-greenlight-runs)). While it is missing, or names a
  directory that does not exist, every command that checks a repository is refused, for every project; those that only read what is stored go on.
- **The documents ever used.** A configuration is judged against every policy document used on the host. If the global policy or the profile stored in the
  history of one project cannot be read back, `config apply`, `init --plan`, `--apply` and `--verify` are refused for **all**, and nothing changes; `doctor`, `bootstrap status` and `--rollback` of the others go on.
- **Looking at every project.** `projects list` and `register` read all records, and are refused while one is inconsistent.
- **The place for an implementation.** One run at a time is at work on the host, whatever its project. One that was interrupted gives it back as soon as it is [reconciled](leases.md#after-an-interruption).
  A claim that has to wait says only that another run is at work, not whose it is.
- **How far the ledger of approvals has been seen.** A commit of it that a run of one project was given is one that this host has seen, for all of them.
- **The database file.** The first command of a newer Greenlight that opens it adds the tables that are missing and a name for its [Journal](journal.md), and changes no row. Writes wait for each other for some milliseconds. Each wait, for the lock that opens the Registry, for
  the project and for each write, is of up to about 15 seconds; then the command fails, and never leaves half a write.

**Projects without a remote** are weaker here. Their identity is `provisional` (spec §4): the path and the alias, and nothing in the repository itself. If you move one away
and put another repository without a remote in its place, Greenlight takes it for the same project. A project with a remote is told apart by its GitHub node id.
They can be registered, configured and onboarded, but they will **not be eligible for tickets** ([spec §5](spec/v1.md#eligibility-for-tickets)) while this limitation exists (#31).

`register`, `doctor`, `config apply`, `bootstrap discover` and every form of `init` check the identity of the repository. `projects list`, `projects show`, `config show`, `config history`
and `bootstrap status` only read what is stored about a project, chosen by its `project_id`.

A program that runs as the same user can still write to the database or to any checkout (spec §12). This is separation between projects, not a defense against that.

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
- Contract note for the [Event Journal](journal.md): `event.schema.json` rejects credential-like payload keys
  with an ECMA-262 pattern anchored by `$`. It therefore does not reject a key such as `"token\n"`,
  which ECMA-262 and this validator agree on. The Journal writer must reject keys with control
  characters. Tightening the pattern is a contract change (v2).
- Autonomy stays blocked (spec §12).
