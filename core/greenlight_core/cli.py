"""`bin/greenlight` commands for P1: register (--plan), projects list/show, doctor.

Exit codes: 0 done; 1 refused (path, remote, identity, conflict, not found, doctor failing);
2 usage or environment (no config, unsupported Python, state inside a repository, unsafe state file).
Registration is explicit per project and never makes a project READY.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import re
import sqlite3
import sys

from . import VERSION, canon, gitio, identity, paths, registry, schema, statefiles, strictjson

SCHEMAS = pathlib.Path(__file__).resolve().parents[2] / "schemas" / "v1"
_ALIAS = re.compile(r"[a-z][a-z0-9-]{1,39}")  # fullmatch: no trailing newline


class EnvError(RuntimeError):
    """Environment problem (exit code 2)."""


def _alias(value):
    if not _ALIAS.fullmatch(value):
        raise argparse.ArgumentTypeError("alias must match ^[a-z][a-z0-9-]{1,39}$")
    return value


def greenlight_home(env) -> pathlib.Path:
    if env.get("GREENLIGHT_HOME"):
        p = pathlib.Path(env["GREENLIGHT_HOME"])
    else:
        base = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME", ""), ".local", "state")
        p = pathlib.Path(base) / "greenlight"
    if not p.is_absolute():
        raise EnvError("GREENLIGHT_HOME must be an absolute path")
    real = pathlib.Path(os.path.realpath(p))  # also resolves a dangling symlink to its target
    for d in [real, *real.parents]:
        if (d / ".git").exists():
            raise EnvError(f"GREENLIGHT_HOME ({real}) is inside the git repository {d}; keep the state outside repositories")
    return real


def load_roots(home: pathlib.Path, env):
    cfg = home / "config.json"
    try:
        text = statefiles.read(cfg)
    except FileNotFoundError:
        raise EnvError(f"no {cfg}: create it with {{\"schema_version\": 1, \"authorized_roots\": [\"/absolute/dir\"]}} "
                       f"(registration needs explicitly authorized_roots)") from None
    try:
        data = strictjson.loads(text.decode("utf-8"))
    except ValueError:
        raise EnvError(f"{cfg} is not valid JSON") from None
    version = data.get("schema_version") if isinstance(data, dict) else None
    if type(version) is not int or version != 1 or set(data) - {"schema_version", "authorized_roots"}:
        raise EnvError(f"{cfg} must be {{\"schema_version\": 1, \"authorized_roots\": [...]}} with no other keys")
    try:
        return paths.authorized_roots(data.get("authorized_roots"), home=env.get("HOME", "/"), greenlight_home=home)
    except paths.PathError as e:
        raise EnvError(str(e)) from None


def _print(obj, as_json):
    if isinstance(obj, list) and not as_json:
        for p in obj:
            print(f"{p['alias']:<24} {p['lifecycle']:<11} {p['repo']['canonical_remote']:<44} {p['project_id']}")
    else:
        print(strictjson.dumps(obj, indent=2))


def _summary(rec):
    return {"project_id": rec["project_id"], "alias": rec["alias"], "lifecycle": rec["lifecycle"],
            "canonical_remote": rec["repo"]["canonical_remote"], "checkout_root": rec["checkout_root"]}


def cmd_register(a, env, home, validator):
    roots = load_roots(home, env)
    gh = env.get("GH_BIN", "gh")
    db = home / "greenlight.db"
    if a.plan:
        rec = identity.candidate(a.repo, a.name, roots, home, env, gh, lifecycle="DISCOVERED")
        validator.check("project", rec)
        action, existing, reasons = "create", None, []
        if statefiles.check_database(db) is not None:
            with registry.snapshot(db) as conn:
                action, existing, reasons = registry.find_conflicts(conn, validator, rec)
        out = {"action": action, "record": existing or rec, "reasons": reasons, "writes": "none",
               "note": "plan only: nothing was written; project_id is assigned when registering"}
        _print(out, a.json) if a.json else print(
            f"plan: {action} '{a.name}' {rec['repo']['canonical_remote']} at {rec['checkout_root']} (nothing written)"
            + ("".join(f"\n  refused: {r}" for r in reasons)))
        return 1 if action == "refuse" else 0
    rec = identity.candidate(a.repo, a.name, roots, home, env, gh, lifecycle="REGISTERED")
    store = registry.Store(db, validator)
    try:
        action, stored = store.register(rec)
    finally:
        store.close()
    out = {"action": action, **_summary(stored)}
    _print(out, a.json) if a.json else print(
        f"{action}: '{stored['alias']}' {stored['project_id']} {stored['repo']['canonical_remote']} "
        f"({stored['lifecycle']}; registration grants no permission)")
    return 0


def _open_existing(home, validator):
    db = home / "greenlight.db"
    if statefiles.check_database(db) is None:
        return None
    return registry.Store(db, validator, create=False)


def cmd_list(a, env, home, validator):
    store = _open_existing(home, validator)
    try:
        projects = [] if store is None else store.list()
    finally:
        if store:
            store.close()
    _print(projects, a.json)
    return 0


def cmd_show(a, env, home, validator):
    store = _open_existing(home, validator)
    if store is None:
        raise registry.NotFound(f"no project with alias or project_id {a.ref!r}")
    try:
        rec = store.get(a.ref)
    finally:
        store.close()
    _print(rec, True)
    return 0


def cmd_doctor(a, env, home, validator):
    roots = load_roots(home, env)
    store = _open_existing(home, validator)
    if store is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    try:
        rec = store.get(a.project)
        reasons = identity.recheck(rec, roots, home, env, env.get("GH_BIN", "gh"))
        t = registry.ids.now()
        if reasons:
            def block(r):
                r["lifecycle"] = "BLOCKED"
                r["blocked_reasons"] = reasons
                r["onboarding"]["doctor"] = {"status": "failing", "observed_at": t, "reasons": reasons}
            rec = store.update(rec["project_id"], block, "doctor: blocked")
            status, note = "failing", "BLOCKED until an explicit operator decision"
        elif rec["lifecycle"] == "BLOCKED":
            def observe(r):
                r["onboarding"]["doctor"] = {"status": "ok", "observed_at": t, "reasons": []}
            rec = store.update(rec["project_id"], observe, "doctor: ok while blocked")
            status, note = "ok", "checks pass, but the project stays BLOCKED: unblocking needs an explicit operator decision (not available in P1)"
        else:
            def observe(r):
                r["onboarding"]["doctor"] = {"status": "ok", "observed_at": t, "reasons": []}
            rec = store.update(rec["project_id"], observe, "doctor: ok")
            status, note = "ok", "REGISTERED (not READY: onboarding and approval come later)"
    finally:
        store.close()
    out = {**_summary(rec), "status": status, "reasons": reasons, "note": note}
    _print(out, a.json) if a.json else print(f"doctor '{rec['alias']}': {status} — {note}" + "".join(f"\n  - {r}" for r in reasons))
    return 0 if status == "ok" and rec["lifecycle"] == "REGISTERED" else 1


def build_parser():
    p = argparse.ArgumentParser(prog="greenlight", description="Greenlight control plane (P1: Project Registry).")
    p.add_argument("--version", action="version", version=f"greenlight {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("register", help="register one explicitly authorized repository (never READY)")
    r.add_argument("--repo", required=True, help="absolute path of the repository's top level")
    r.add_argument("--name", required=True, type=_alias, help="unique alias")
    r.add_argument("--plan", action="store_true", help="validate and show the record; write nothing")
    r.add_argument("--json", action="store_true")
    r.set_defaults(fn=cmd_register)
    pr = sub.add_parser("projects", help="read the Registry")
    psub = pr.add_subparsers(dest="pcmd", required=True)
    pl = psub.add_parser("list")
    pl.add_argument("--json", action="store_true")
    pl.set_defaults(fn=cmd_list)
    ps = psub.add_parser("show")
    ps.add_argument("ref", help="alias or project_id")
    ps.add_argument("--json", action="store_true")
    ps.set_defaults(fn=cmd_show)
    d = sub.add_parser("doctor", help="re-validate a registered project; blocks it on drift")
    d.add_argument("--project", required=True, help="alias or project_id")
    d.add_argument("--json", action="store_true")
    d.set_defaults(fn=cmd_doctor)
    return p


def main(argv=None) -> int:
    if sys.version_info < (3, 11):
        print("greenlight: needs Python >= 3.11", file=sys.stderr)
        return 2
    os.umask(0o077)
    a = build_parser().parse_args(argv)
    env = dict(os.environ)
    try:
        home = greenlight_home(env)
        validator = schema.Validator.from_dir(SCHEMAS)
        return a.fn(a, env, home, validator)
    except (EnvError, statefiles.StateError, schema.SchemaError) as e:
        print(f"greenlight: {e}", file=sys.stderr)
        return 2
    except (paths.PathError, canon.RemoteError, identity.IdentityError, gitio.GitError,
            registry.RegistryError, schema.ContractError) as e:
        print(f"greenlight: refused: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"greenlight: the state directory could not be used ({type(e).__name__}: {e.strerror})", file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        print(f"greenlight: refused: registry database unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
