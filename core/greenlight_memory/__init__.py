"""A local, operator-invoked projection of committed checkpoints (C5, spec §9.4).

Nothing in the state machine consumes this adapter. A note is a copy of a few
historical facts. Even on a byte-for-byte match we return the facts from the core.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3

from greenlight_core import attempts, checkpoints, executables, gitio, identity, journal, leases, paths, registry, statefiles, strictjson
from . import storage


def add_commands(sub, issue, roots):
    """Expose only explicit local actions. No operational resume command is registered."""
    command = sub.add_parser("memory", help="private checkpoint notes on this host only (shadow mode)")
    command.add_argument("action", choices=("salvar", "retomar"), help="export a run or read its historical context")
    command.add_argument("--project", required=True, help="registered project_id, never an alias")
    command.add_argument("--ticket", required=True, type=issue, help="Issue number within this repository")
    command.add_argument("--run", required=True, help="run_id of this ticket")
    command.add_argument("--storage-project", required=True, help="private project_id from checkpoint where at the registered checkout")
    command.set_defaults(fn=_command, roots=roots)


class _Snapshot:
    """The read interface of checkpoints.of, on a committed database + WAL copy."""

    def __init__(self, path, db, validator):
        self.path, self.db, self.validator = path, db, validator

    def get(self, ref, shown=False):
        return registry.load_one(self.db, self.validator, ref, shown)[0]


# The v1 schema also names future phases. Only these pairs are written today.
# An implementation can finish after the claim was already blocked.
_PHASES = {
    "IMPLEMENTED": {"IMPLEMENTED", "BLOCKED"},
    "VERIFIED": {"VERIFYING"},
    "REVIEWED": {"REVIEWING"},
    "BLOCKED": {"BLOCKED"},
    "INTERRUPTED": {"CLAIMED", "IMPLEMENTING", "IMPLEMENTED", "VERIFYING", "REVIEWING", "FAILED"},
}


def _records(a, home, validator):
    if not re.fullmatch("prj_[0-9a-hjkmnp-tv-z]{26}", a.project) or not re.fullmatch("run_[0-9a-hjkmnp-tv-z]{26}", a.run):
        raise storage.Refused("identity")
    path = home / "greenlight.db"
    with registry.snapshot(path) as db:
        db.execute("PRAGMA query_only = ON")
        # Preserve an invalid UTF-8 value as a decoding error. SQLite's
        # default wraps it in OperationalError, just like an unavailable DB.
        db.text_factory = bytes.decode
        store = _Snapshot(path, db, validator)
        project = store.get(a.project)
        name = journal.name(db)
        run = next((r for r in leases.history(db, a.project) if r["run_id"] == a.run), None)
        if not name:
            raise storage.Refused("source")
        if project["project_id"] != a.project or not run or run["issue"] != a.ticket:
            raise storage.Refused("identity")
        chain = checkpoints.of(store, run, attempts.of(db, a.run))
        if not chain:
            raise storage.Refused("no_checkpoint")
        events = journal.read(db, validator, project_id=a.project, run_id=a.run, kinds=["checkpoint.written"], limit=len(chain) + 1)
        repo = project["repo"]
        if repo["provisional"] or not repo["node_id"]:
            raise storage.Refused("identity")
        repository = hashlib.sha256((repo["canonical_remote"] + "\0" + repo["node_id"]).encode()).hexdigest()
        records = []
        for ck, row in zip(chain, events, strict=True):
            if ck["phase"] not in _PHASES[ck["classification"]]:
                raise storage.Refused("source")
            event = row["event"]
            if not event or event["event_id"] != ck["event_id"] or event["payload"]["checkpoint_id"] != ck["checkpoint_id"]:
                raise storage.Refused("source")
            records.append({"version": 1, "journal_id": name, "event_id": row["event_id"], "project_id": a.project,
                            "repository_sha256": repository, "issue": a.ticket, "spec_hash": ck["ticket"]["spec_hash"],
                            "run_id": a.run, "checkpoint_id": ck["checkpoint_id"], "recorded_at": ck["created_at"],
                            "classification": ck["classification"], "recorded_phase": ck["phase"], "attempt": ck["attempt"],
                            "authorizes_transition": False})
    return project, records


def _checkout(project, roots, home, env):
    root = paths.resolve_checkout(project["checkout_root"], roots, home, env)
    now = identity.local_identity(root, project["alias"], env)
    if str(root) != project["checkout_root"] or now["canonical_remote"] != project["repo"]["canonical_remote"]:
        raise storage.Refused("identity")
    return root


def _command(a, env, home, validator):
    saving = a.action == "salvar"
    result = {"mode": "shadow", "authorizes_transition": False, "expected": None, "confirmed": 0, "created": 0}
    reason = "environment"
    try:
        roots = a.roots(home, env)
        user = storage.location(env, roots, home, registry.private_tmp(home))
        reason = "source"
        project, records = _records(a, home, validator)
        result["expected"] = len(records)
        reason = "identity"
        root = _checkout(project, roots, home, env)
        reason = "storage"
        with storage.session(user, root, a.storage_project, records[0]["journal_id"], saving) as confirm:
            for record in records:
                created = confirm(record)
                result["created"] += int(created)
                result["confirmed"] += 1
        if saving:
            result["status"] = "saved"
        else:
            result.update(status="historical", context=records[-1], requires_reconciliation=True)
    except storage.Refused as exc:
        reason = exc.reason
        if reason == "no_checkpoint":
            result["expected"] = 0
    except (executables.ProgramError, paths.Unreadable, gitio.GitUnavailable):
        reason = "environment"
    except registry.NotFound:
        reason = "identity"
    except registry.InconsistentRecord:
        reason = "source"
    except (registry.RegistryError, sqlite3.OperationalError, statefiles.StateError, OSError):
        if reason == "source":
            reason = "source_unavailable"
        elif reason == "identity":
            reason = "environment"
    except (sqlite3.Error, RuntimeError, ValueError, TypeError, LookupError, AttributeError, OverflowError):
        # An exception may quote arbitrary text from the registry, filesystem or local config.
        pass
    else:
        print(strictjson.dumps(result))
        return 0
    result.update(status="incomplete" if result["confirmed"] else "refused", reason=reason)
    print(strictjson.dumps(result))
    return 2 if reason == "environment" else 1
