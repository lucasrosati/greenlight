"""Project Registry storage (spec v1 §4–§5, §13; ADR-0003).

One SQLite database per host, WAL mode, private permissions, outside every repository. Every record
is validated against schemas/v1/project.schema.json before it is written. Registration runs in one
`BEGIN IMMEDIATE` transaction with unique keys on alias, node_id, canonical remote and checkout, so
racing registrations cannot create a second project. History is append-only (`project_revisions`,
enforced by triggers). P1 has no path to READY: the code refuses it and a CHECK constraint forbids it.
"""
from __future__ import annotations

import contextlib
import fcntl
import getpass
import json
import os
import pathlib
import sqlite3

from . import ids

DB_SCHEMA_VERSION = "1"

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
]


class RegistryError(ValueError):
    """Refused operation (exit code 1)."""


class Conflict(RegistryError):
    pass


class NotFound(RegistryError):
    pass


class LifecycleError(RegistryError):
    pass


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
        if not self.path.exists():
            if not create:
                raise NotFound("no registry database yet")
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        if create:
            os.chmod(self.path.parent, 0o700)
            os.chmod(self.path, 0o600)
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.execute("PRAGMA busy_timeout = 15000")
        self.db.execute("PRAGMA foreign_keys = ON")
        # Switching to WAL and creating the schema is serialized across processes with a file lock:
        # SQLite's busy handler does not cover the journal-mode switch on a brand-new database.
        lock_path = self.path.with_name(self.path.name + ".init.lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self._init_schema()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def _init_schema(self):
        mode = self.db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode.lower() != "wal":
            raise RegistryError(f"could not enable WAL mode (got {mode})")
        with self.tx():
            for stmt in _DDL:  # idempotent
                self.db.execute(stmt)
            row = self.db.execute("SELECT value FROM meta WHERE key = 'db_schema_version'").fetchone()
            if row is None:
                self.db.execute("INSERT INTO meta VALUES ('db_schema_version', ?)", (DB_SCHEMA_VERSION,))
            elif row[0] != DB_SCHEMA_VERSION:
                raise RegistryError(f"registry database schema {row[0]} is not supported (expected {DB_SCHEMA_VERSION})")

    def close(self):
        self.db.close()

    @contextlib.contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    # ---------------------------------------------------------------- reads
    def _load(self, row):
        rec = json.loads(row[0])
        self.validator.check("project", rec)  # a record that no longer validates is not trusted
        return rec

    def list(self):
        return [self._load(r) for r in self.db.execute("SELECT record_json FROM projects ORDER BY alias")]

    def get(self, ref: str):
        """By exact alias or exact project_id only (never by remote, path or partial name)."""
        row = self.db.execute("SELECT record_json FROM projects WHERE alias = ? OR project_id = ?", (ref, ref)).fetchone()
        if row is None:
            raise NotFound(f"no project with alias or project_id {ref!r}")
        return self._load(row)

    # ---------------------------------------------------------------- writes
    def _append(self, rec, reason):
        self.db.execute("INSERT INTO project_revisions VALUES (?, ?, ?, ?, ?, ?)",
                        (rec["project_id"], rec["revision"], json.dumps(rec, sort_keys=True), _actor(), reason,
                         ids.now()))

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
        with self.tx():
            action, existing, reasons = self.find_conflicts(rec)
            if action == "refuse":
                raise Conflict("; ".join(reasons))
            if action == "unchanged":
                return "unchanged", existing
            self.db.execute(
                "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rec["project_id"], rec["alias"], rec["repo"]["node_id"], rec["repo"]["canonical_remote"],
                 rec["checkout_root"], rec["lifecycle"], rec["revision"], json.dumps(rec, sort_keys=True),
                 rec["created_at"], rec["updated_at"]))
            self._append(rec, "registered")
            return "created", rec

    def update(self, ref, mutate, reason):
        """Apply mutate(record) as a new revision, validated, in one transaction."""
        with self.tx():
            rec = self.get(ref)
            before = rec["lifecycle"]
            new = json.loads(json.dumps(rec))
            mutate(new)
            if (before, new["lifecycle"]) not in P1_TRANSITIONS:
                raise LifecycleError(f"transition {before} -> {new['lifecycle']} is not available in P1")
            new["revision"] = rec["revision"] + 1
            new["updated_at"] = ids.now()
            self.validator.check("project", new)
            self.db.execute("UPDATE projects SET lifecycle = ?, revision = ?, record_json = ?, updated_at = ? "
                            "WHERE project_id = ? AND revision = ?",
                            (new["lifecycle"], new["revision"], json.dumps(new, sort_keys=True), new["updated_at"],
                             new["project_id"], rec["revision"]))
            self._append(new, reason)
            return new

    def set_lifecycle(self, ref, lifecycle, reasons):
        if lifecycle not in P1_STORABLE or lifecycle == "DISCOVERED":
            raise LifecycleError(f"lifecycle {lifecycle} cannot be set in P1")

        def mutate(r):
            r["lifecycle"] = lifecycle
            r["blocked_reasons"] = list(reasons) if lifecycle == "BLOCKED" else []
        return self.update(ref, mutate, f"lifecycle -> {lifecycle}")


def find_conflicts(conn, validator, rec):
    """Existing rows that share any identity key with rec, and the decision: create, unchanged or refuse."""
    rows = conn.execute(
        "SELECT record_json FROM projects WHERE alias = ? OR canonical_remote = ? OR checkout_root = ? "
        "OR (node_id IS NOT NULL AND node_id = ?)",
        (rec["alias"], rec["repo"]["canonical_remote"], rec["checkout_root"], rec["repo"]["node_id"])).fetchall()
    existing = [_load(validator, r) for r in rows]
    if not existing:
        return "create", None, []
    reasons = [r for r in (Store._identity_conflict(e, rec) for e in existing) if r]
    if not reasons and len(existing) == 1:
        return "unchanged", existing[0], []
    return "refuse", None, reasons or ["the identity matches more than one registered project"]


def _load(validator, row):
    rec = json.loads(row[0])
    validator.check("project", rec)
    return rec


def open_readonly_snapshot(path):
    """A connection that cannot write or create files (immutable), for --plan."""
    uri = pathlib.Path(path).resolve().as_uri() + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)
