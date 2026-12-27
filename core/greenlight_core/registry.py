"""Project Registry storage (spec v1 §4–§5, §13; ADR-0003).

One SQLite database per host, WAL mode, private permissions, outside every repository. Every record
is validated against schemas/v1/project.schema.json before it is written. Registration runs in one
`BEGIN IMMEDIATE` transaction with unique keys on alias, node_id, canonical remote and checkout, so
racing registrations cannot create a second project. History is append-only (`project_revisions`,
enforced by triggers). P1 has no path to READY: the code refuses it and a CHECK constraint forbids it.

Reads trust nothing by halves: a row is returned only if its relational columns, its record_json and
the append-only revision it claims to be all say the same thing; otherwise InconsistentRecord.
The policy-controlled fields are also recomputed from the inputs in `config_revisions` (P2), and the onboarding
state from the operations in `bootstrap_operations` (P4) by whoever uses them.
"""
from __future__ import annotations

import contextlib
import fcntl
import getpass
import os
import pathlib
import sqlite3
import stat
import tempfile
import threading
import time

from . import ids, journal, policy, skills, statefiles, strictjson

DB_SCHEMA_VERSION = "1"
PATIENCE = 15  # seconds to wait for another process, whatever it works on

# lifecycles P1 may store; READY is deliberately absent (spec §5: needs onboarding + human approval)
P1_STORABLE = ("DISCOVERED", "REGISTERED", "BLOCKED")
P1_TRANSITIONS = {("REGISTERED", "BLOCKED"), ("BLOCKED", "BLOCKED"), ("REGISTERED", "REGISTERED")}

# one statement per item: sqlite3's executescript() would COMMIT the surrounding transaction
_DDL = [
"CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
f"""CREATE TABLE IF NOT EXISTS projects (
  project_id       TEXT PRIMARY KEY,
  alias            TEXT NOT NULL UNIQUE,
  node_id          TEXT UNIQUE,
  canonical_remote TEXT NOT NULL UNIQUE,
  checkout_root    TEXT NOT NULL UNIQUE,
  lifecycle        TEXT NOT NULL CHECK (lifecycle IN ({", ".join(repr(s) for s in P1_STORABLE)})),
  revision         INTEGER NOT NULL CHECK (revision >= 1),
  record_json      TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
)""",
"""CREATE TABLE IF NOT EXISTS project_revisions (
  project_id  TEXT NOT NULL REFERENCES projects(project_id),
  revision    INTEGER NOT NULL,
  record_json TEXT NOT NULL,
  actor       TEXT NOT NULL,
  reason      TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  PRIMARY KEY (project_id, revision)
)""",
"""CREATE TRIGGER IF NOT EXISTS project_revisions_no_update BEFORE UPDATE ON project_revisions
  BEGIN SELECT RAISE(ABORT, 'project_revisions is append-only'); END""",
"""CREATE TRIGGER IF NOT EXISTS project_revisions_no_delete BEFORE DELETE ON project_revisions
  BEGIN SELECT RAISE(ABORT, 'project_revisions is append-only'); END""",
"""CREATE TRIGGER IF NOT EXISTS projects_no_delete BEFORE DELETE ON projects
  BEGIN SELECT RAISE(ABORT, 'projects are archived, never deleted'); END""",
# inputs (global, profile, overrides) of the configuration that project revision introduced
"""CREATE TABLE IF NOT EXISTS config_revisions (
  project_id  TEXT NOT NULL,
  revision    INTEGER NOT NULL,
  inputs_json TEXT NOT NULL,
  PRIMARY KEY (project_id, revision),
  FOREIGN KEY (project_id, revision) REFERENCES project_revisions(project_id, revision)
)""",
"""CREATE TRIGGER IF NOT EXISTS config_revisions_no_update BEFORE UPDATE ON config_revisions
  BEGIN SELECT RAISE(ABORT, 'config_revisions is append-only'); END""",
"""CREATE TRIGGER IF NOT EXISTS config_revisions_no_delete BEFORE DELETE ON config_revisions
  BEGIN SELECT RAISE(ABORT, 'config_revisions is append-only'); END""",
# INSERT OR REPLACE deletes the old row without firing the delete triggers
*(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_replace BEFORE INSERT ON {t}
  WHEN EXISTS (SELECT 1 FROM {t} WHERE project_id = NEW.project_id AND revision = NEW.revision OR rowid = NEW.rowid)
  BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END""" for t in ("project_revisions", "config_revisions")),
# What each bootstrap operation set out to do (its manifest) and the steps it took: enough to finish or undo it
# after an interruption, and no more. This is not the Event Journal.
"""CREATE TABLE IF NOT EXISTS bootstrap_operations (
  seq           INTEGER PRIMARY KEY,
  operation_id  TEXT NOT NULL UNIQUE,
  project_id    TEXT NOT NULL REFERENCES projects(project_id),
  kind          TEXT NOT NULL CHECK (kind IN ('apply', 'rollback')),
  plan_hash     TEXT NOT NULL,
  manifest_json TEXT,
  undoes        TEXT REFERENCES bootstrap_operations(operation_id),
  actor         TEXT NOT NULL,
  started_at    TEXT NOT NULL
)""",
"""CREATE TABLE IF NOT EXISTS bootstrap_events (
  seq          INTEGER PRIMARY KEY,
  operation_id TEXT NOT NULL REFERENCES bootstrap_operations(operation_id),
  step         TEXT NOT NULL,
  status       TEXT NOT NULL CHECK (status IN ('intent', 'staged', 'displaced', 'done', 'kept')),
  access       TEXT,  -- staged: mode, owner, group, flags and ACL (its digest) of the file
  recorded_at  TEXT NOT NULL
)""",
# The execution ledger (B2, leases.py): what each claim was made of, and what happened to it. Not the Event Journal either.
"""CREATE TABLE IF NOT EXISTS claims (
  seq                   INTEGER PRIMARY KEY,
  run_id                TEXT NOT NULL UNIQUE,
  project_id            TEXT NOT NULL,
  repository            TEXT NOT NULL,  -- its node_id
  issue                 INTEGER NOT NULL CHECK (issue >= 1),
  revision              INTEGER NOT NULL,  -- of the project's record
  base_commit           TEXT NOT NULL,  -- where the work starts from
  spec_hash             TEXT NOT NULL,
  effective_config_hash TEXT NOT NULL,
  policy_hash           TEXT NOT NULL,
  project_approval      TEXT NOT NULL,
  ticket_approval       TEXT NOT NULL,
  ledger                TEXT NOT NULL,  -- where both were found: the node_id of its repository, and its commit
  ledger_commit         TEXT NOT NULL,
  actor                 TEXT NOT NULL,
  claimed_at            TEXT NOT NULL,
  UNIQUE (run_id, project_id),
  FOREIGN KEY (project_id, revision) REFERENCES project_revisions(project_id, revision)
)""",
"""CREATE TABLE IF NOT EXISTS claim_events (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  project_id  TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('claimed', 'interrupted', 'resumed', 'blocked', 'finished', 'abandoned')),
  reason      TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
# What this host has seen when it looked for the approvals of a project, and does not take back whatever it is shown later (spec §5): those that
# have ended, and the last commits of the two protected branches
"""CREATE TABLE IF NOT EXISTS approval_ends (
  seq         INTEGER PRIMARY KEY,
  project_id  TEXT NOT NULL REFERENCES projects(project_id),
  approval    TEXT NOT NULL,
  reason      TEXT NOT NULL,
  recorded_at TEXT NOT NULL
)""",
"""CREATE TABLE IF NOT EXISTS seen_commits (
  seq         INTEGER PRIMARY KEY,
  project_id  TEXT NOT NULL REFERENCES projects(project_id),
  branch      TEXT NOT NULL CHECK (branch IN ('ledger', 'base branch')),
  repository  TEXT NOT NULL,  -- its node_id
  commit_id   TEXT NOT NULL,
  recorded_at TEXT NOT NULL
)""",
# Who has a repository now. `slot` is the one place on the host for an implementation: taken while there is a holder
"""CREATE TABLE IF NOT EXISTS leases (
  run_id       TEXT PRIMARY KEY,
  project_id   TEXT NOT NULL UNIQUE,
  repository   TEXT NOT NULL UNIQUE,
  slot         INTEGER UNIQUE CHECK (slot = 1),
  holder       TEXT,
  pid          INTEGER,
  heartbeat_at TEXT NOT NULL,
  expires_at   TEXT NOT NULL,
  CHECK ((slot IS NULL) = (holder IS NULL) AND (slot IS NULL) = (pid IS NULL)),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
"""CREATE TRIGGER IF NOT EXISTS leases_no_replace BEFORE INSERT ON leases
  WHEN EXISTS (SELECT 1 FROM leases WHERE run_id = NEW.run_id OR project_id = NEW.project_id OR repository = NEW.repository OR slot = NEW.slot)
  BEGIN SELECT RAISE(ABORT, 'a lease is never replaced'); END""",
# What became of the worktree of a run (B3, worktrees.py). `building`: it is whole, and gets its name next; `removing`: it was proved that nothing
# would be lost
"""CREATE TABLE IF NOT EXISTS worktree_events (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  project_id  TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('building', 'ready', 'removing', 'removed')),
  made        TEXT NOT NULL,  -- which directory it is, and the digest of all that was in it
  recorded_at TEXT NOT NULL,
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
# Every session of a provider (B3, attempts.py): what it was allowed, written before it starts, and how it ended
"""CREATE TABLE IF NOT EXISTS attempts (
  seq           INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL,
  number        INTEGER NOT NULL CHECK (number >= 1),
  project_id    TEXT NOT NULL,
  provider      TEXT NOT NULL CHECK (provider IN ('claude', 'codex')),
  prompt_hash   TEXT NOT NULL,
  ledger_commit TEXT NOT NULL,  -- where the approvals of the claim were found right before it
  timeout_s     INTEGER NOT NULL,
  tokens        INTEGER,  -- the most it may use, NULL without a budget
  cents         INTEGER,
  started_at    TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
"""CREATE TABLE IF NOT EXISTS attempt_ends (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  number      INTEGER NOT NULL,
  outcome     TEXT NOT NULL CHECK (outcome IN ('done', 'failed', 'timed-out', 'over-budget', 'interrupted')),
  result_json TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, number) REFERENCES attempts(run_id, number)
)""",
# Every verification of the work of a run (C2, verification.py): all that it depends on, written before it starts, and how it ended
"""CREATE TABLE IF NOT EXISTS verifications (
  seq           INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL,
  number        INTEGER NOT NULL CHECK (number >= 1),
  project_id    TEXT NOT NULL,
  session       TEXT NOT NULL,  -- what its processes are written down under: no other verification ever has the same
  manifest_hash TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  ledger_commit TEXT NOT NULL,  -- where the approvals of the claim were found right before it
  started_at    TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
"""CREATE TABLE IF NOT EXISTS verification_ends (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  number      INTEGER NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('pass', 'fail', 'inconclusive', 'skip')),
  result_json TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, number) REFERENCES verifications(run_id, number)
)""",
# Every review of the work of a run (C3, review.py): all that it depends on and what it may use, written before it starts, and how it ended. What the reviewer found is in the evidence, and only counted here
"""CREATE TABLE IF NOT EXISTS reviews (
  seq           INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL,
  number        INTEGER NOT NULL CHECK (number >= 1),
  project_id    TEXT NOT NULL,
  session       TEXT NOT NULL,  -- what its processes are written down under: no other review ever has the same
  provider      TEXT NOT NULL,
  manifest_hash TEXT NOT NULL,
  manifest_json TEXT NOT NULL,
  asked_json    TEXT NOT NULL,  -- the digest and the size of what the reviewer was given, and of the change in it
  ledger_commit TEXT NOT NULL,  -- where the approvals of the claim were found right before it
  timeout_s     INTEGER NOT NULL,
  tokens        INTEGER,        -- what it may use of each, null: no limit
  cents         INTEGER,
  started_at    TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
"""CREATE TABLE IF NOT EXISTS review_ends (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  number      INTEGER NOT NULL,
  status      TEXT NOT NULL CHECK (status IN ('pass', 'fail', 'inconclusive')),
  result_json TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  UNIQUE (run_id, number),
  FOREIGN KEY (run_id, number) REFERENCES reviews(run_id, number)
)""",
# That a person looked, and says that nothing is left of what a run started, where the core could not prove it (B3, leases.py)
"""CREATE TABLE IF NOT EXISTS confirmations (
  seq         INTEGER PRIMARY KEY,
  run_id      TEXT NOT NULL,
  project_id  TEXT NOT NULL,
  session     TEXT NOT NULL,  -- the number of an attempt, or the session of a verification, of a review or of a LOAD_CHECK
  reason      TEXT NOT NULL,
  actor       TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  UNIQUE (run_id, session),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
# What the ticket of a claim has to fulfil (B4): every criterion is pending until a verification says otherwise
"""CREATE TABLE IF NOT EXISTS claim_criteria (
  seq        INTEGER PRIMARY KEY,
  run_id     TEXT NOT NULL,
  project_id TEXT NOT NULL,
  criterion  TEXT NOT NULL,
  UNIQUE (run_id, criterion),
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
# Which check shows which criterion (C2.1): what the approved ticket said when it was claimed. A criterion without a row is one that nothing shows
"""CREATE TABLE IF NOT EXISTS claim_checks (
  seq        INTEGER PRIMARY KEY,
  run_id     TEXT NOT NULL,
  criterion  TEXT NOT NULL,
  check_id   TEXT NOT NULL,
  UNIQUE (run_id, criterion, check_id),
  FOREIGN KEY (run_id, criterion) REFERENCES claim_criteria(run_id, criterion)
)""",
# What was seen of an Issue or of a pull request on GitHub, and when (C4, sightings.py). Nothing is decided by it
"""CREATE TABLE IF NOT EXISTS sightings (
  seq        INTEGER PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES projects(project_id),
  kind       TEXT NOT NULL CHECK (kind IN ('issue', 'pull')),
  number     INTEGER NOT NULL CHECK (number >= 1),
  issue      INTEGER NOT NULL CHECK (issue >= 1),  -- which Issue a pull request is for. An Issue is its own
  state      TEXT NOT NULL,
  checks     TEXT,                                 -- of a pull request. NULL: not known
  commit_id  TEXT,                                 -- the one that a pull request asks to merge
  seen_at    TEXT NOT NULL,
  after      INTEGER NOT NULL CHECK (after >= 0),  -- the last event at this look, also in the same second
  repeat_of  INTEGER REFERENCES sightings(seq)      -- unchanged looks have no event. Keep the link to the previous look of that project
)""",
# The Event Journal (B5, journal.py): the events of schemas/v1/event.schema.json, each in the transaction of what it tells of
"""CREATE TABLE IF NOT EXISTS events (
  event_id        INTEGER PRIMARY KEY,
  idempotency_key TEXT NOT NULL UNIQUE,
  type            TEXT NOT NULL,
  project_id      TEXT,
  run_id          TEXT,
  record_json     TEXT NOT NULL,
  recorded_at     TEXT NOT NULL
)""",
# What a run had done at some moment (B4, checkpoints.py). The approvals are here because the contract of the record has no field for them
"""CREATE TABLE IF NOT EXISTS checkpoints (
  seq                    INTEGER PRIMARY KEY,
  checkpoint_id          TEXT NOT NULL UNIQUE,
  previous_checkpoint_id TEXT UNIQUE REFERENCES checkpoints(checkpoint_id),
  event_id               INTEGER NOT NULL UNIQUE REFERENCES events(event_id),
  run_id                 TEXT NOT NULL,
  project_id             TEXT NOT NULL,
  classification         TEXT NOT NULL,
  project_approval       TEXT NOT NULL,
  ticket_approval        TEXT NOT NULL,
  ledger_commit          TEXT NOT NULL,  -- where both were found for the last attempt, or for the claim if there is none
  fingerprint            TEXT NOT NULL,  -- of the worktree, with what the contract has no field for either
  record_json            TEXT NOT NULL,
  recorded_at            TEXT NOT NULL,
  FOREIGN KEY (run_id, project_id) REFERENCES claims(run_id, project_id)
)""",
*(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_replace BEFORE INSERT ON {t}
  WHEN EXISTS (SELECT 1 FROM {t} WHERE {same})
  BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END""" for t, same in (
    ("claim_criteria", "run_id = NEW.run_id AND criterion = NEW.criterion OR seq = NEW.seq"), ("claim_checks", "(run_id, criterion, check_id) = (NEW.run_id, NEW.criterion, NEW.check_id) OR seq = NEW.seq"), ("events", "idempotency_key = NEW.idempotency_key OR event_id = NEW.event_id"),
    ("checkpoints", "checkpoint_id = NEW.checkpoint_id OR previous_checkpoint_id = NEW.previous_checkpoint_id OR event_id = NEW.event_id OR seq = NEW.seq"))),
*(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t}
  BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END""" for t in ("bootstrap_operations", "bootstrap_events", "claims", "claim_events", "approval_ends", "seen_commits", "worktree_events", "attempts", "attempt_ends", "confirmations",
                                                                     "claim_criteria", "claim_checks", "events", "checkpoints", "verifications", "verification_ends", "reviews", "review_ends", "sightings")
  for op in ("UPDATE", "DELETE")),
*(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_replace BEFORE INSERT ON {t}
  WHEN EXISTS (SELECT 1 FROM {t} WHERE {key} = NEW.{key} OR seq = NEW.seq)
  BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END"""
  for t, key in (("bootstrap_operations", "operation_id"), ("bootstrap_events", "seq"), ("claims", "run_id"), ("claim_events", "seq"), ("approval_ends", "seq"), ("seen_commits", "seq"), ("worktree_events", "seq"), ("sightings", "seq"))),
"""CREATE TRIGGER IF NOT EXISTS events_in_order BEFORE INSERT ON events
  WHEN NEW.event_id <= (SELECT max(event_id) FROM events)
  BEGIN SELECT RAISE(ABORT, 'events is append-only: an id is greater than all before it'); END""",
"""CREATE TRIGGER IF NOT EXISTS events_of_their_project BEFORE INSERT ON events
  WHEN NEW.project_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM projects WHERE project_id = NEW.project_id)
    OR NEW.run_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM claims WHERE run_id = NEW.run_id AND project_id = NEW.project_id)
  BEGIN SELECT RAISE(ABORT, 'an event is of its own project'); END""",
"CREATE INDEX IF NOT EXISTS events_by_project ON events (project_id, event_id)",
"CREATE INDEX IF NOT EXISTS events_by_run ON events (run_id, event_id)",
*(f"""CREATE TRIGGER IF NOT EXISTS {t}_no_replace BEFORE INSERT ON {t}
  WHEN EXISTS (SELECT 1 FROM {t} WHERE run_id = NEW.run_id AND {key} = NEW.{key} OR seq = NEW.seq)
  BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END""" for t, key in (("attempts", "number"), ("attempt_ends", "number"), ("verifications", "number"), ("verification_ends", "number"), ("reviews", "number"), ("review_ends", "number"), ("confirmations", "session"))),
]


class RegistryError(ValueError):
    """Refused operation (exit code 1)."""


class Conflict(RegistryError):
    pass


class NotFound(RegistryError):
    pass


class LifecycleError(RegistryError):
    pass


class ImmutableField(RegistryError):
    pass


class InconsistentRecord(RegistryError):
    """A stored project whose columns, record and history disagree. Never returned, never repaired here."""


def _actor():
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 — no user name is not a reason to fail
        return "unknown"


class Store:
    """Open with `Store(path, validator)`; `create=False` never creates the database file."""

    def __init__(self, path, validator, create=True):
        self.path = pathlib.Path(path)
        self.validator = validator
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if statefiles.check_database(self.path) is None and not create:
            raise NotFound("no registry database yet")
        if create:
            os.chmod(self.path.parent, 0o700)
        # Creating the file, switching to WAL and creating the schema are serialized across processes with
        # a file lock: SQLite's busy handler does not cover the journal-mode switch on a new database.
        lock_fd = statefiles.open_checked(self.path.with_name(self.path.name + ".init.lock"), os.O_CREAT | os.O_RDWR)
        try:
            _flock(lock_fd, PATIENCE, "the registry is in use by a process that does not let go of it; nothing was written")
            self._open(create)
        finally:
            os.close(lock_fd)  # releases the lock

    def _open(self, create):
        st = statefiles.check_database(self.path)
        if st is None:
            if not create:
                raise NotFound("no registry database yet")
            os.close(statefiles.open_checked(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR))
        elif create and st.st_mode & 0o077:
            os.chmod(self.path, 0o600)
        with _ONE_READER:
            _OPEN_STORES.add(self)
        # never create by path here: the file exists and was checked
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=PATIENCE, isolation_level=None)
        try:
            self.db.execute(f"PRAGMA busy_timeout = {int(PATIENCE * 1000)}")
            self.db.execute("PRAGMA foreign_keys = ON")
            self._init_schema()
        except BaseException:
            self.close()
            raise

    def _init_schema(self):
        mode = self.db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode.lower() != "wal":
            raise RegistryError(f"could not enable WAL mode (got {mode})")
        with self.tx():
            for stmt in _DDL:  # idempotent
                self.db.execute(stmt)
            if "repeat_of" not in {c[1] for c in self.db.execute("PRAGMA table_info(sightings)")}:  # earlier C4 previews
                self.db.execute("ALTER TABLE sightings ADD COLUMN repeat_of INTEGER REFERENCES sightings(seq)")
            row = self.db.execute("SELECT value FROM meta WHERE key = 'db_schema_version'").fetchone()
            if row is None:
                self.db.execute("INSERT INTO meta VALUES ('db_schema_version', ?)", (DB_SCHEMA_VERSION,))
            elif row[0] != DB_SCHEMA_VERSION:
                raise RegistryError(f"registry database schema {row[0]} is not supported (expected {DB_SCHEMA_VERSION})")
            if journal.name(self.db) is None:  # which journal this is: a cursor of another one says nothing here
                self.db.execute("INSERT OR REPLACE INTO meta VALUES ('journal_id', ?)", (os.urandom(16).hex(),))

    def close(self):
        self.db.close()
        _OPEN_STORES.discard(self)

    @contextlib.contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:  # a COMMIT that failed can have ended it, or not
                self.db.execute("ROLLBACK")
            raise

    # ---------------------------------------------------------------- reads
    def list(self):
        return load_all(self.db, self.validator)

    def get(self, ref: str, shown=False):
        """By exact alias or exact project_id only (never by remote, path or partial name). `shown`: as for load_one()."""
        return load_one(self.db, self.validator, ref, shown)[0]

    def get_config(self, ref: str):
        """(record, inputs of its configuration or None)."""
        return load_one(self.db, self.validator, ref)

    # ---------------------------------------------------------------- writes
    def _append(self, rec, reason, kind):
        """A revision, and its event."""
        self.db.execute("INSERT INTO project_revisions VALUES (?, ?, ?, ?, ?, ?)",
                        (rec["project_id"], rec["revision"], strictjson.dumps(rec), _actor(), reason,
                         ids.now()))
        journal.append(self, kind, {"revision": rec["revision"], "lifecycle": rec["lifecycle"], "onboarding": rec["onboarding"]["state"], "configuration": rec["config"]["effective_config_hash"]},
                       rec["project_id"], f"revision-{rec['revision']}")

    @staticmethod
    def _identity_conflict(e, rec):
        """None when e is the same project as rec; otherwise the refusal reason."""
        same_node = rec["repo"]["node_id"] is not None and e["repo"]["node_id"] == rec["repo"]["node_id"]
        same_remote = e["repo"]["canonical_remote"] == rec["repo"]["canonical_remote"]
        same_path = e["checkout_root"] == rec["checkout_root"]
        same_alias = e["alias"] == rec["alias"]
        provisional_same = rec["repo"]["provisional"] and e["repo"]["provisional"] and same_remote
        if same_node or provisional_same:
            if not same_remote:
                return (f"this repository identity is registered as '{e['alias']}' with remote "
                        f"{e['repo']['canonical_remote']}, not {rec['repo']['canonical_remote']}; a renamed or moved "
                        f"remote needs an explicit reconcile (not available in P1)")
            if not same_path:
                return (f"this repository is already registered as '{e['alias']}' from another checkout "
                        f"({e['checkout_root']})")
            if not same_alias:
                return f"this repository is already registered as '{e['alias']}'"
            return None
        if same_remote:
            return (f"remote {rec['repo']['canonical_remote']} is registered as '{e['alias']}' with a different "
                    f"repository identity (node_id differs: deleted and recreated?)")
        if same_path:
            return (f"this checkout is registered as '{e['alias']}' for a different repository identity "
                    f"({e['repo']['canonical_remote']})")
        return f"alias '{rec['alias']}' is taken by another project ({e['repo']['canonical_remote']})"

    def find_conflicts(self, rec):
        return find_conflicts(self.db, self.validator, rec)

    def register(self, rec):
        if rec["lifecycle"] != "REGISTERED":
            raise LifecycleError("register stores REGISTERED only")
        self.validator.check("project", rec)
        if not _coherent_repo(rec["repo"]):
            raise InconsistentRecord("the new record is inconsistent: owner/name and canonical_remote disagree")
        if not _same_json({k: rec[k] for k in policy.CONTROLLED}, policy.unconfigured()):
            raise RegistryError("a project is registered without a configuration; use config apply")
        with self.tx():
            action, existing, reasons = self.find_conflicts(rec)
            if action == "refuse":
                raise Conflict("; ".join(reasons))
            if action == "unchanged":
                return "unchanged", existing
            self.db.execute(
                "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rec["project_id"], rec["alias"], rec["repo"]["node_id"], rec["repo"]["canonical_remote"],
                 rec["checkout_root"], rec["lifecycle"], rec["revision"], strictjson.dumps(rec),
                 rec["created_at"], rec["updated_at"]))
            self._append(rec, "registered", "registry.registered")
            return "created", rec

    def update(self, ref, mutate, reason):
        """Apply mutate(record) as a new revision, validated, in one transaction."""
        with self.tx():
            rec = self.get(ref)
            before = rec["lifecycle"]
            new = strictjson.loads(strictjson.dumps(rec))
            mutate(new)
            changed = [f for f in _IMMUTABLE if not _same_json(new.get(f), rec[f])]
            changed += [f"onboarding.{f}" for f in ("state", "plan_hash") if not _same_json(new["onboarding"].get(f), rec["onboarding"][f])]
            if changed:
                raise ImmutableField(f"an update cannot change {', '.join(changed)} of '{rec['alias']}'")
            if (before, new["lifecycle"]) not in P1_TRANSITIONS:
                raise LifecycleError(f"transition {before} -> {new['lifecycle']} is not available in P1")
            self._write_revision(rec, new, reason)
            return new

    def _write_revision(self, rec, new, reason):
        """Store `new` as the revision after `rec`. Inside the caller's transaction."""
        new["revision"] = rec["revision"] + 1
        new["updated_at"] = ids.now()
        self.validator.check("project", new)
        cur = self.db.execute("UPDATE projects SET lifecycle = ?, revision = ?, record_json = ?, updated_at = ? "
                              "WHERE project_id = ? AND revision = ?",
                              (new["lifecycle"], new["revision"], strictjson.dumps(new), new["updated_at"],
                               new["project_id"], rec["revision"]))
        if cur.rowcount != 1:
            raise RegistryError(f"'{rec['alias']}' changed while it was being updated")
        self._append(new, reason, _told_as(rec, new))

    def apply_config(self, ref, shipped, overrides):
        """Record a configuration as a new revision. The lifecycle and approved_hash are never touched."""
        with self.tx():
            action, rec, inputs = next_config(self.db, self.validator, ref, shipped, overrides)
            if action == "apply":
                rec = self._write_config(rec, inputs)
            return action, rec

    def _write_config(self, rec, inputs):
        e = policy.resolve(self.validator, inputs, rec["project_id"], rec["base_branch"])
        new = {**rec, **policy.record_fields(e)}
        # what doctor observed, and what was verified, was about the previous configuration
        state = rec["onboarding"]["state"]
        new["onboarding"] = {**rec["onboarding"], "state": "applied" if state == "verified" else state,
                             "doctor": {"status": "unknown", "observed_at": None, "reasons": []}}
        self._write_revision(rec, new, _APPLIED)
        self.db.execute("INSERT INTO config_revisions VALUES (?, ?, ?)",
                        (new["project_id"], new["revision"], strictjson.dumps(inputs)))
        return new

    def record_doctor(self, rec, reasons):
        """Store what doctor observed about `rec`; BLOCKED when there are reasons, never unblocked."""
        def observe(r):
            if r["revision"] != rec["revision"]:
                raise RegistryError(f"'{rec['alias']}' changed during the check; run doctor again")
            r["onboarding"]["doctor"] = {"status": "failing" if reasons else "ok", "observed_at": ids.now(), "reasons": reasons}
            if reasons:
                r["lifecycle"], r["blocked_reasons"] = "BLOCKED", reasons
        return self.update(rec["project_id"], observe, "doctor: blocked" if reasons else "doctor: ok")

    # ---------------------------------------------------------------- bootstrap (P4)
    def _onboarding(self, rec, state, plan_hash, reason):
        now = rec["onboarding"]
        if (now["state"], now["plan_hash"]) == (state, plan_hash):
            return rec
        new = {**rec, "onboarding": {**now, "state": state, "plan_hash": plan_hash}}
        self._write_revision(rec, new, reason)
        return new

    def _event(self, operation_id, step, status, access=None):
        self.db.execute("INSERT INTO bootstrap_events VALUES (NULL, ?, ?, ?, ?, ?)", (operation_id, step, status, access, ids.now()))

    def begin_bootstrap(self, rec, kind, plan_hash, manifest=None, undoes=None) -> dict:
        """Record an operation before its first effect. The caller holds the project's lock."""
        op = ids.new_operation_id()
        with self.tx():
            if self.get(rec["project_id"])["revision"] != rec["revision"]:
                raise RegistryError(f"'{rec['alias']}' changed in the meantime; nothing was written")
            self.db.execute("INSERT INTO bootstrap_operations VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (op, rec["project_id"], kind, plan_hash, manifest and strictjson.dumps(manifest), undoes, _actor(), ids.now()))
            return load_operations(self.db, self._onboarding(rec, "planned", plan_hash, f"bootstrap: {kind} started"))[2]

    def bootstrap_event(self, operation_id, step, status, access=None):
        with self.tx():
            self._event(operation_id, step, status, access)

    def finish_bootstrap(self, op, project_id, shipped=None, overrides=None) -> dict:
        """The end of an operation and what it means for the record, in one transaction. A configuration is never undone."""
        with self.tx():
            rec = self.get(project_id)
            pending = load_operations(self.db, rec)[2]
            if pending is None or pending["operation_id"] != op["operation_id"]:
                raise RegistryError(f"{op['operation_id']} is not the unfinished operation of '{rec['alias']}'")
            op = pending  # what was stored, not what the caller says it is
            if op["kind"] == "apply":
                if rec["lifecycle"] != "REGISTERED":
                    raise LifecycleError(f"'{rec['alias']}' is {rec['lifecycle']} now")
                action, rec, inputs = next_config(self.db, self.validator, project_id, shipped, overrides)
                if action == "apply":
                    rec = self._write_config(rec, inputs)
                proposed = op["manifest"]["plan"]["config"]["proposed"]
                if (rec["policy"]["policy_hash"], rec["config"]["effective_config_hash"]) != (proposed["policy_hash"], proposed["effective_config_hash"]):
                    raise RegistryError("the configuration is no longer the one of the plan")
            self._event(op["operation_id"], "operation", "done")
            _, stack, _ = _operations(self.db, rec)
            return self._onboarding(rec, *(("applied", stack[-1]["plan_hash"]) if stack else ("none", None)), f"bootstrap: {op['kind']} finished")

    def record_verification(self, rec, verified) -> dict:
        with self.tx():
            _, stack, pending = load_operations(self.db, rec)
            if pending or not stack:
                raise RegistryError(f"'{rec['alias']}' has no finished bootstrap operation to verify")
            if self.get(rec["project_id"])["revision"] != rec["revision"]:
                raise RegistryError(f"'{rec['alias']}' changed during the check; try again")
            return self._onboarding(rec, "verified" if verified else "applied", rec["onboarding"]["plan_hash"],
                                    "bootstrap: verified" if verified else "bootstrap: no longer verified")

    def set_lifecycle(self, ref, lifecycle, reasons):
        if lifecycle not in P1_STORABLE or lifecycle == "DISCOVERED":
            raise LifecycleError(f"lifecycle {lifecycle} cannot be set in P1")

        def mutate(r):
            r["lifecycle"] = lifecycle
            r["blocked_reasons"] = list(reasons) if lifecycle == "BLOCKED" else []
        return self.update(ref, mutate, f"lifecycle -> {lifecycle}")


class Reader(Store):
    """The Registry for whoever only looks (the dashboard). SQLite opens it for reading and refuses to write, no table is made, and no lock of Greenlight is taken. SQLite can still make its own -wal and -shm files."""

    def __init__(self, path, validator):
        self.path, self.validator = pathlib.Path(path), validator
        if statefiles.check_database(self.path) is None:
            raise NotFound("no registry database yet")
        with _ONE_READER:
            _OPEN_STORES.add(self)
        try:
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=PATIENCE, isolation_level=None)
        except BaseException:
            _OPEN_STORES.discard(self)
            raise
        self.db.execute("PRAGMA query_only = ON")
        self.db.text_factory = lambda text: text.decode(errors="replace")  # a text that is damaged fits no rule, and stops none of the others from being read


def _told_as(rec, new) -> str:
    """The type of the event of a revision, by what changed. An onboarding that goes back a step, because it was undone or is not verified any more, is only an update."""
    before, now = rec["onboarding"]["state"], new["onboarding"]["state"]
    if new["lifecycle"] != rec["lifecycle"]:
        return "registry.lifecycle"
    return f"onboarding.{now}" if now not in (before, "none") and (before, now) != ("verified", "applied") else "registry.updated"


_APPLIED = "config applied"

# identity, plus what only apply_config may change
_IMMUTABLE = ("project_id", "alias", "repo", "checkout_root", "created_at", "base_branch", *policy.CONTROLLED)

# column -> where the same value lives in the record
_MIRRORED = {
    "project_id": lambda r: r["project_id"], "alias": lambda r: r["alias"],
    "node_id": lambda r: r["repo"]["node_id"], "canonical_remote": lambda r: r["repo"]["canonical_remote"],
    "checkout_root": lambda r: r["checkout_root"], "lifecycle": lambda r: r["lifecycle"],
    "revision": lambda r: r["revision"], "created_at": lambda r: r["created_at"], "updated_at": lambda r: r["updated_at"],
}
_SELECT = (f"SELECT {', '.join('p.' + c for c in _MIRRORED)}, p.record_json, v.record_json, "
           "(SELECT max(revision) FROM project_revisions h WHERE h.project_id = p.project_id), "
           "c.revision, c.inputs_json FROM projects p "
           "LEFT JOIN project_revisions v ON v.project_id = p.project_id AND v.revision = p.revision "
           "LEFT JOIN config_revisions c ON c.project_id = p.project_id AND c.revision = "
           "(SELECT max(revision) FROM config_revisions k WHERE k.project_id = p.project_id)")


# A reader disregards a revision whose own record names a different project. A configuration
# also needs its own application revision. A row moved over a doctor or lifecycle update
# with the same number must never become that project's configuration.
_SHOWN = _SELECT.replace("h.project_id = p.project_id)", "h.project_id = p.project_id AND coalesce(CASE WHEN json_valid(h.record_json) THEN json_extract(h.record_json, '$.project_id') END, p.project_id) = p.project_id)") \
    .replace("k.project_id = p.project_id)", f"k.project_id = p.project_id AND k.revision <= p.revision AND EXISTS (SELECT 1 FROM project_revisions r WHERE r.project_id = k.project_id AND r.revision = k.revision AND r.reason = '{_APPLIED}'))")


def shown_config(conn, project_id):
    """Latest application recorded by this project, even if its inputs have since gone missing."""
    return conn.execute("SELECT r.revision, r.recorded_at FROM project_revisions r JOIN projects p USING (project_id) "
                        "WHERE r.project_id = ? AND r.reason = ? AND r.revision <= p.revision "
                        "AND CASE WHEN json_valid(r.record_json) THEN json_extract(r.record_json, '$.project_id') END = r.project_id "
                        "ORDER BY r.revision DESC LIMIT 1", (project_id, _APPLIED)).fetchone()


def _same_json(a, b):
    """The same JSON text: Python also calls 1, 1.0 and True equal, and their hashes differ."""
    return strictjson.dumps(a) == strictjson.dumps(b)


def _check_config(validator, rec, inputs_json, where):
    """The stored inputs, only if recomputing them gives exactly the policy fields of `rec`."""
    try:
        inputs = None if inputs_json is None else strictjson.loads(inputs_json)
        fields = policy.unconfigured() if inputs_json is None else policy.record_fields(
            policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"]))
    except (TypeError, ValueError) as e:  # ValueError covers PolicyError
        raise InconsistentRecord(f"{where}: its configuration is not valid ({e})") from None
    wrong = [k for k in policy.CONTROLLED if not _same_json(rec[k], fields[k])]
    if wrong:
        raise InconsistentRecord(f"{where}: {', '.join(wrong)} do not follow from its configuration history")
    return inputs


def _coherent_repo(repo):
    """The contract cannot relate fields: owner/name must spell the canonical remote."""
    canonical = f"local/{repo['name']}" if repo["provisional"] else f"github.com/{repo['owner']}/{repo['name']}"
    return repo["canonical_remote"] == canonical


def _load(validator, row):
    """(record, config inputs or None) of a _SELECT row, only if columns, record, contract and history agree."""
    *columns, record_json, revision_json, latest, config_revision, inputs_json = row
    where = f"project {columns[1]!r} is inconsistent"
    try:
        rec = strictjson.loads(record_json)
        validator.check("project", rec)
    except (TypeError, ValueError) as e:  # ValueError covers ContractError
        raise InconsistentRecord(f"{where}: its record is not valid ({e})") from None
    wrong = [c for (c, of), value in zip(_MIRRORED.items(), columns) if of(rec) != value]
    if wrong:
        raise InconsistentRecord(f"{where}: columns and record disagree on {', '.join(wrong)}")
    if record_json != revision_json:
        raise InconsistentRecord(f"{where}: the record is not the one in its history (revision {rec['revision']})")
    if rec["revision"] != latest:
        raise InconsistentRecord(f"{where}: its history already has revision {latest}")
    if not _coherent_repo(rec["repo"]):
        raise InconsistentRecord(f"{where}: owner/name and canonical_remote disagree")
    if rec["lifecycle"] not in P1_STORABLE:
        raise InconsistentRecord(f"{where}: lifecycle {rec['lifecycle']} cannot exist in P1")
    if config_revision is not None and config_revision > rec["revision"]:
        raise InconsistentRecord(f"{where}: its configuration history already has revision {config_revision}")
    return rec, _check_config(validator, rec, inputs_json, where)


def load_one(conn, validator, ref, shown=False):
    """`shown`: for who only shows it. Whoever decides goes on with no registry in which a row is of another project than it says."""
    row = conn.execute((_SHOWN if shown else _SELECT) + " WHERE p.alias = ?1 OR p.project_id = ?1 ORDER BY p.project_id = ?1 DESC", (ref,)).fetchone()  # no alias has the form of an id. If one has it all the same, the id is meant
    if row is None:
        raise NotFound(f"no project with alias or project_id {ref!r}")
    return _load(validator, row)


def load_all(conn, validator):
    lost = conn.execute("SELECT project_id FROM project_revisions EXCEPT SELECT project_id FROM projects").fetchone()
    if lost:
        raise InconsistentRecord(f"the registry is inconsistent: {lost[0]} has a history but no project")
    return [_load(validator, r)[0] for r in conn.execute(_SELECT + " ORDER BY p.alias")]


def next_config(conn, validator, ref, shipped, overrides):
    """("apply" or "unchanged", current record, inputs) for a configuration; raises when it is refused.

    `shipped` is the global policy and profile in force; every document ever applied on this host is
    compared with it, whichever project used it.
    """
    rec, current = load_one(conn, validator, ref)
    inputs = {**shipped, "overrides": overrides}
    for (known,) in conn.execute("SELECT DISTINCT inputs_json FROM config_revisions"):
        try:
            known = strictjson.loads(known)
            known = {k: policy.checked(validator, k, known[k]) for k in ("global", "profile")} | {"skills": skills.checked(validator, known.get("skills", []))}
        except (TypeError, KeyError, ValueError) as e:  # ValueError covers PolicyError
            raise InconsistentRecord(f"the configuration history of this registry is inconsistent ({e})") from None
        policy.refuse_reissued(shipped, known)
    new = policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"])
    if current is not None:
        old = policy.resolve(validator, current, rec["project_id"], rec["base_branch"])
        relaxed = policy.relaxations(old.doc, new.doc)
        if relaxed:
            raise RegistryError(f"less restrictive than the current configuration of '{rec['alias']}': {'; '.join(relaxed)}. "
                                "That needs a human approval, which is not available yet")
    return "unchanged" if inputs == current else "apply", rec, inputs


def config_history(conn, validator, ref):
    """Every configuration of a project, oldest first, each one checked against the record it produced."""
    rec, _ = load_one(conn, validator, ref)
    lost = conn.execute("SELECT revision FROM project_revisions WHERE project_id = ? AND reason = ? EXCEPT "
                        "SELECT revision FROM config_revisions WHERE project_id = ?", (rec["project_id"], _APPLIED, rec["project_id"])).fetchone()
    if lost:
        raise InconsistentRecord(f"project {rec['alias']!r} is inconsistent: the configuration applied in revision {lost[0]} is missing")
    out = []
    for revision, inputs_json, record_json, actor, at in conn.execute(
            "SELECT c.revision, c.inputs_json, r.record_json, r.actor, r.recorded_at FROM config_revisions c "
            "LEFT JOIN project_revisions r USING (project_id, revision) WHERE c.project_id = ? ORDER BY c.revision", (rec["project_id"],)):
        where = f"project {rec['alias']!r} is inconsistent: revision {revision}"
        try:
            then = strictjson.loads(record_json)
            validator.check("project", then)
        except (TypeError, ValueError) as e:
            raise InconsistentRecord(f"{where}: its record is not valid ({e})") from None
        if (then["project_id"], then["revision"]) != (rec["project_id"], revision):
            raise InconsistentRecord(f"{where}: its record belongs to another project or revision")
        inputs = _check_config(validator, then, inputs_json, where)
        out.append({"revision": revision, "recorded_at": at, "actor": actor, "global_version": inputs["global"]["version"],
                    "profile": then["config"]["profile"], "overrides": inputs["overrides"],
                    "policy_hash": then["policy"]["policy_hash"], "effective_config_hash": then["config"]["effective_config_hash"]})
    return out


def plan_identity(rec) -> dict:
    """The part of a plan that says which project it is of. None of these fields can change in a record."""
    return {k: rec[k] for k in ("project_id", "alias", "checkout_root", "base_branch", "repo")}


def _operations(conn, rec):
    """(operations oldest first, applied ones not undone, the unfinished one or None), if they tell one story."""
    ops, by_id, stack, pending = [], {}, [], None
    for op_id, kind, plan_hash, manifest, undoes, actor, at in conn.execute(
            "SELECT operation_id, kind, plan_hash, manifest_json, undoes, actor, started_at FROM bootstrap_operations "
            "WHERE project_id = ? ORDER BY seq", (rec["project_id"],)).fetchall():
        events = [dict(zip(("step", "status", "access", "recorded_at"), e)) for e in
                  conn.execute("SELECT step, status, access, recorded_at FROM bootstrap_events WHERE operation_id = ? ORDER BY seq", (op_id,))]
        where = f"project {rec['alias']!r} is inconsistent: bootstrap operation {op_id}"
        try:
            manifest = manifest and strictjson.loads(manifest)
            fits = (pending is None and undoes is None and policy.digest(manifest["plan"]) == plan_hash
                    and _same_json(manifest["plan"]["project"], plan_identity(rec)) if kind == "apply" else
                    manifest is None and undoes in by_id and by_id[undoes] is (pending or stack[-1]) and by_id[undoes]["plan_hash"] == plan_hash)
        except (IndexError, KeyError, TypeError, ValueError):
            fits = False
        if not fits:
            raise InconsistentRecord(f"{where} does not follow from the ones before it")
        op = {"operation_id": op_id, "kind": kind, "plan_hash": plan_hash, "manifest": manifest, "undoes": undoes, "actor": actor,
              "started_at": at, "events": events, "last": {e["step"]: e["status"] for e in events}, "access": {e["step"]: e["access"] for e in events if e["access"]}}
        op["finished"] = op["last"].get("operation") == "done"
        ops.append(op)
        by_id[op_id] = op
        if not op["finished"]:
            pending = op
        elif kind == "apply":
            stack.append(op)
        else:
            stack = [o for o in stack if o["operation_id"] != undoes]
            pending = None
    return ops, stack, pending


def load_operations(conn, rec):
    """_operations(), only if the record says the same about the onboarding."""
    ops, stack, pending = _operations(conn, rec)
    states, plan_hash = (("planned",), pending["plan_hash"]) if pending else (("applied", "verified"), stack[-1]["plan_hash"]) if stack else (("none",), None)
    if rec["onboarding"]["state"] not in states or rec["onboarding"]["plan_hash"] != plan_hash:
        raise InconsistentRecord(f"project {rec['alias']!r} is inconsistent: its onboarding does not follow from its bootstrap operations")
    return ops, stack, pending


def _flock(fd, wait, why):
    until = time.monotonic() + wait
    while True:
        try:
            return fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= until:
                raise RegistryError(why) from None
            time.sleep(0.05)


@contextlib.contextmanager
def project_lock(home, project_id, wait=0.0):
    """One operation on a project at a time, across processes. The kernel releases it when the process ends, however it ends."""
    fd = statefiles.open_checked(pathlib.Path(home) / f"project-{project_id}.lock", os.O_CREAT | os.O_RDWR)
    try:
        _flock(fd, wait, "another operation on this project is running; nothing was written")
        yield
    finally:
        os.close(fd)


def find_conflicts(conn, validator, rec):
    """Projects that share any identity key with rec, and the decision: create, unchanged or refuse.

    Every project is loaded (and so checked) before any is compared: filtering in SQL would let a row
    with altered columns hide from deduplication.
    """
    def key(r):
        return r["alias"], r["repo"]["canonical_remote"], r["checkout_root"], r["repo"]["node_id"]

    existing = [e for e in load_all(conn, validator)
                if any(a is not None and a == b for a, b in zip(key(e), key(rec)))]
    if not existing:
        return "create", None, []
    reasons = [r for r in (Store._identity_conflict(e, rec) for e in existing) if r]
    if not reasons and len(existing) == 1:
        return "unchanged", existing[0], []
    return "refuse", None, reasons or ["the identity matches more than one registered project"]


# -------------------------------------------------------------------- reading without any effect (--plan)
# Lock bytes of SQLite's own protocol (os_unix.c, wal.c; https://sqlite.org/walformat.html, "Locks")
_DB_SHARED = (0x40000002, 510)  # a shared lock here: nobody can delete the WAL, or write outside WAL mode
_SHM_WRITE_CKPT = (120, 2)  # shared locks here: nobody can commit (append to or restart the WAL) or checkpoint
# POSIX locks belong to the process, and closing any descriptor of a file drops them all: within one
# process a snapshot excludes other snapshots and any open Store.
_ONE_READER = threading.Lock()
_OPEN_STORES = set()


class _Busy(Exception):
    pass


def _lock_shared(fd, region):
    start, length = region
    try:
        fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, length, start)
    except OSError:
        raise _Busy from None


def _read_all(fd) -> bytes:
    """The whole file through fd itself: closing even a dup() would drop this process's locks on it."""
    parts, offset = [], 0
    while part := os.pread(fd, 1 << 20, offset):
        parts.append(part)
        offset += len(part)
    return b"".join(parts)


def _read_committed(path):
    """(database bytes, WAL bytes or None) of one committed state, or _Busy. Only reads and shared locks.

    While the locks are held neither file can change: only a checkpoint writes the database, only a
    writer writes the WAL. Writers wait for the few milliseconds this takes (their busy timeout).
    Without a -shm file nobody is using the WAL; one that shows up during the read (it cannot be deleted
    under our lock) means somebody started to, and the read is repeated with its locks. The result is
    what SQLite's own recovery would give, including a commit whose final sync failed.
    """
    def name(suffix):
        return path.with_name(path.name + suffix)

    with contextlib.ExitStack() as fds:  # closing any descriptor of a file drops its locks: only at the end
        def opened(p):
            try:
                fd = statefiles.open_checked(p, os.O_RDONLY)
            except FileNotFoundError:
                return None
            fds.callback(os.close, fd)
            return fd

        statefiles.check_database(path)
        init = opened(name(".init.lock"))  # taken exclusively while the schema is being created
        if init is not None:
            try:
                fcntl.flock(init, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                raise _Busy from None
        db = opened(path)
        if db is None:
            raise RegistryError("the registry database disappeared; nothing was planned")
        _lock_shared(db, _DB_SHARED)
        if os.path.lexists(name("-journal")):
            raise RegistryError("the registry database has a rollback journal (interrupted initialization); nothing was planned")
        shm = opened(name("-shm"))
        if shm is not None:
            _lock_shared(shm, _SHM_WRITE_CKPT)
        main = _read_all(db)
        try:
            wal = statefiles.read(name("-wal"))
        except FileNotFoundError:
            wal = None
        if shm is None and os.path.lexists(name("-shm")):
            raise _Busy
        return main, wal


def private_tmp(home) -> pathlib.Path:
    """TMPDIR (or /tmp), refused where a copy left by a killed plan would be exposed or out of place.

    Not tempfile.gettempdir(): it writes a probe file in its candidates, the last being the working directory.
    """
    tmp = pathlib.Path(os.path.realpath(os.environ.get("TMPDIR") or "/tmp"))
    for d in (tmp, *tmp.parents):
        if d == home:
            why = "inside GREENLIGHT_HOME, which a plan must not write to"
        elif os.path.lexists(d / ".git") or os.path.lexists(d / "HEAD") and os.path.lexists(d / "refs"):
            why = f"inside the git repository {d}"
        else:
            st = os.stat(d)
            sticky_or_closed = st.st_mode & stat.S_ISVTX or not st.st_mode & 0o022
            if st.st_uid in (0, os.geteuid()) and sticky_or_closed:
                continue
            why = f"not private: other users control {d}"
        raise RegistryError(f"the temporary directory (TMPDIR) is {why}; nothing was planned")
    return tmp


@contextlib.contextmanager
def snapshot(path, attempts=40, pause=0.05):
    """A connection to a private copy of the committed state (database + WAL). GREENLIGHT_HOME is only read.

    SQLite itself cannot open a live WAL database without effects: immutable=1 ignores the WAL (and so
    committed records), and mode=ro may create or keep -wal/-shm. A state that stays locked is refused.
    """
    path = pathlib.Path(path)
    home = pathlib.Path(os.path.realpath(path.parent))

    try:
        tmp_root = private_tmp(home)
        for _ in range(attempts):
            try:
                with _ONE_READER:
                    if _OPEN_STORES:
                        raise RegistryError("this process has the registry open; a snapshot would drop its locks")
                    main, wal = _read_committed(path)
                break
            except _Busy:
                time.sleep(pause)
        else:
            raise RegistryError("the registry is in use and could not be read consistently; try again")
        with tempfile.TemporaryDirectory(prefix="greenlight-plan-", dir=tmp_root) as tmp:  # 0700
            copy = pathlib.Path(tmp) / "greenlight.db"
            copy.write_bytes(main)
            if wal is not None:
                copy.with_name("greenlight.db-wal").write_bytes(wal)
            conn = sqlite3.connect(copy)
            try:
                version = conn.execute("SELECT value FROM meta WHERE key = 'db_schema_version'").fetchone()
                if version is None or version[0] != DB_SCHEMA_VERSION:
                    raise RegistryError("the registry database schema is missing or not supported")
                for stmt in _DDL:  # only in the copy: a database last written by P1 has no config_revisions
                    conn.execute(stmt)
                yield conn
            finally:
                conn.close()
    except OSError as e:
        raise RegistryError(f"the registry could not be read consistently ({type(e).__name__}); nothing was planned") from None
