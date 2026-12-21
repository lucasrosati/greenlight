"""Project Registry storage (spec v1 §4–§5, §13; ADR-0003).

One SQLite database per host, WAL mode, private permissions, outside every repository. Every record
is validated against schemas/v1/project.schema.json before it is written. Registration runs in one
`BEGIN IMMEDIATE` transaction with unique keys on alias, node_id, canonical remote and checkout, so
racing registrations cannot create a second project. History is append-only (`project_revisions`,
enforced by triggers). P1 has no path to READY: the code refuses it and a CHECK constraint forbids it.

Reads trust nothing by halves: a row is returned only if its relational columns, its record_json and
the append-only revision it claims to be all say the same thing; otherwise InconsistentRecord.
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

from . import ids, statefiles, strictjson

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
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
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
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=15, isolation_level=None)
        try:
            self.db.execute("PRAGMA busy_timeout = 15000")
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
            row = self.db.execute("SELECT value FROM meta WHERE key = 'db_schema_version'").fetchone()
            if row is None:
                self.db.execute("INSERT INTO meta VALUES ('db_schema_version', ?)", (DB_SCHEMA_VERSION,))
            elif row[0] != DB_SCHEMA_VERSION:
                raise RegistryError(f"registry database schema {row[0]} is not supported (expected {DB_SCHEMA_VERSION})")

    def close(self):
        self.db.close()
        _OPEN_STORES.discard(self)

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
    def list(self):
        return load_all(self.db, self.validator)

    def get(self, ref: str):
        """By exact alias or exact project_id only (never by remote, path or partial name)."""
        row = self.db.execute(_SELECT + " WHERE p.alias = ? OR p.project_id = ?", (ref, ref)).fetchone()
        if row is None:
            raise NotFound(f"no project with alias or project_id {ref!r}")
        return _load(self.validator, row)

    # ---------------------------------------------------------------- writes
    def _append(self, rec, reason):
        self.db.execute("INSERT INTO project_revisions VALUES (?, ?, ?, ?, ?, ?)",
                        (rec["project_id"], rec["revision"], strictjson.dumps(rec), _actor(), reason,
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
        if not _coherent_repo(rec["repo"]):
            raise InconsistentRecord("the new record is inconsistent: owner/name and canonical_remote disagree")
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
            self._append(rec, "registered")
            return "created", rec

    def update(self, ref, mutate, reason):
        """Apply mutate(record) as a new revision, validated, in one transaction."""
        with self.tx():
            rec = self.get(ref)
            before = rec["lifecycle"]
            new = strictjson.loads(strictjson.dumps(rec))
            mutate(new)
            changed = [f for f in _IMMUTABLE if new.get(f) != rec[f]]
            if changed:
                raise ImmutableField(f"an update cannot change {', '.join(changed)} of '{rec['alias']}'")
            if (before, new["lifecycle"]) not in P1_TRANSITIONS:
                raise LifecycleError(f"transition {before} -> {new['lifecycle']} is not available in P1")
            new["revision"] = rec["revision"] + 1
            new["updated_at"] = ids.now()
            self.validator.check("project", new)
            cur = self.db.execute("UPDATE projects SET lifecycle = ?, revision = ?, record_json = ?, updated_at = ? "
                            "WHERE project_id = ? AND revision = ?",
                            (new["lifecycle"], new["revision"], strictjson.dumps(new), new["updated_at"],
                             new["project_id"], rec["revision"]))
            if cur.rowcount != 1:
                raise RegistryError(f"'{rec['alias']}' changed while it was being updated")
            self._append(new, reason)
            return new

    def set_lifecycle(self, ref, lifecycle, reasons):
        if lifecycle not in P1_STORABLE or lifecycle == "DISCOVERED":
            raise LifecycleError(f"lifecycle {lifecycle} cannot be set in P1")

        def mutate(r):
            r["lifecycle"] = lifecycle
            r["blocked_reasons"] = list(reasons) if lifecycle == "BLOCKED" else []
        return self.update(ref, mutate, f"lifecycle -> {lifecycle}")


_IMMUTABLE = ("project_id", "alias", "repo", "checkout_root", "created_at")

# column -> where the same value lives in the record
_MIRRORED = {
    "project_id": lambda r: r["project_id"], "alias": lambda r: r["alias"],
    "node_id": lambda r: r["repo"]["node_id"], "canonical_remote": lambda r: r["repo"]["canonical_remote"],
    "checkout_root": lambda r: r["checkout_root"], "lifecycle": lambda r: r["lifecycle"],
    "revision": lambda r: r["revision"], "created_at": lambda r: r["created_at"], "updated_at": lambda r: r["updated_at"],
}
_SELECT = (f"SELECT {', '.join('p.' + c for c in _MIRRORED)}, p.record_json, v.record_json, "
           "(SELECT max(revision) FROM project_revisions h WHERE h.project_id = p.project_id) FROM projects p "
           "LEFT JOIN project_revisions v ON v.project_id = p.project_id AND v.revision = p.revision")


def _coherent_repo(repo):
    """The contract cannot relate fields: owner/name must spell the canonical remote."""
    canonical = f"local/{repo['name']}" if repo["provisional"] else f"github.com/{repo['owner']}/{repo['name']}"
    return repo["canonical_remote"] == canonical


def _load(validator, row):
    """The record of a _SELECT row, only if columns, record_json, contract and history agree."""
    *columns, record_json, revision_json, latest = row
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
    return rec


def load_all(conn, validator):
    lost = conn.execute("SELECT project_id FROM project_revisions EXCEPT SELECT project_id FROM projects").fetchone()
    if lost:
        raise InconsistentRecord(f"the registry is inconsistent: {lost[0]} has a history but no project")
    return [_load(validator, r) for r in conn.execute(_SELECT + " ORDER BY p.alias")]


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


def _private_tmp(home) -> pathlib.Path:
    """TMPDIR (or /tmp), refused where a copy left by a killed plan would be exposed or out of place.

    Not tempfile.gettempdir(): it writes a probe file in its candidates, the last being the working directory.
    """
    tmp = pathlib.Path(os.path.realpath(os.environ.get("TMPDIR") or "/tmp"))
    for d in (tmp, *tmp.parents):
        if d == home:
            why = "inside GREENLIGHT_HOME, which a plan must not write to"
        elif os.path.lexists(d / ".git") or all(os.path.lexists(d / n) for n in ("HEAD", "objects", "refs")):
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
        tmp_root = _private_tmp(home)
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
                yield conn
            finally:
                conn.close()
    except OSError as e:
        raise RegistryError(f"the registry could not be read consistently ({type(e).__name__}); nothing was planned") from None
