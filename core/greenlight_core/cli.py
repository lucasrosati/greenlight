"""`bin/greenlight` commands: register (--plan), projects list/show, doctor (P1); config apply (--plan)/show/history (P2);
bootstrap discover, init --plan (P3).

Exit codes: 0 done; 1 refused (path, remote, identity, conflict, not found, doctor failing, a plan that is
blocked or waits for a decision);
2 usage or environment (no config, unsupported Python, state inside a repository, unsafe state file, a missing
or untrusted git or gh, an identity or a policy that could not be checked).
Registration is explicit per project. Nothing here makes a project READY or approves a configuration.
"""
from __future__ import annotations

import argparse
import contextlib
import os
import pathlib
import re
import shlex
import sqlite3
import sys

from . import VERSION, bootstrap, canon, executables, gitio, identity, paths, policy, registry, schema, statefiles, strictjson

SCHEMAS = pathlib.Path(__file__).resolve().parents[2] / "schemas" / "v1"
POLICY = SCHEMAS.parents[1] / "policy"
_ALIAS = re.compile(r"[a-z][a-z0-9-]{1,39}")  # fullmatch: no trailing newline


class EnvError(RuntimeError):
    """Environment problem (exit code 2)."""


def _alias(value):
    if not _ALIAS.fullmatch(value):
        raise argparse.ArgumentTypeError("alias must match ^[a-z][a-z0-9-]{1,39}$")
    return value


def _profile(value):
    m = re.fullmatch(r"([a-z][a-z-]*)@([1-9][0-9]{0,5})", value)
    if not m:
        raise argparse.ArgumentTypeError("profile must be <name>@<version>, for example cli@1")
    return m.group(1), int(m.group(2))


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
        roots = paths.authorized_roots(data.get("authorized_roots"), home=env.get("HOME", "/"), greenlight_home=home)
    except paths.PathError as e:
        raise EnvError(str(e)) from None
    executables.refuse_inside(roots, env)
    return roots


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
    db = home / "greenlight.db"
    if a.plan:
        rec = identity.candidate(a.repo, a.name, roots, home, env, lifecycle="DISCOVERED")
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
    rec = identity.candidate(a.repo, a.name, roots, home, env, lifecycle="REGISTERED")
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
        rec, inputs = store.get_config(a.project)
        reasons, unverified = identity.recheck(rec, roots, home, env)
        if inputs is not None:
            drift, unread = policy.drift(validator, POLICY, inputs)
            reasons += drift
            unverified = "; ".join(filter(None, (unverified, unread))) or None
        if unverified and not reasons:
            raise identity.unverified(rec, unverified)
        rec = store.record_doctor(rec, reasons)
        if reasons:
            status, note = "failing", "BLOCKED until an explicit operator decision"
        elif rec["lifecycle"] == "BLOCKED":
            status, note = "ok", "checks pass, but the project stays BLOCKED: unblocking needs an explicit operator decision (not available in P1)"
        else:
            status, note = "ok", "REGISTERED (not READY: onboarding and approval come later)"
    finally:
        store.close()
    out = {**_summary(rec), "status": status, "reasons": reasons, "unverified": unverified, "note": note}
    _print(out, a.json) if a.json else print(f"doctor '{rec['alias']}': {status} — {note}" + "".join(f"\n  - {r}" for r in reasons)
                                             + (f"\n  not verified: {unverified}" if unverified else ""))
    return 0 if status == "ok" and rec["lifecycle"] == "REGISTERED" else 1


def _read_overrides(home, validator, project_id):
    """The operator's file for exactly this project: never the target repository, the environment or the cwd."""
    path = home / f"overrides-{project_id}.json"
    if statefiles.check(path) is None:
        with contextlib.suppress(OSError):
            if path.name not in os.listdir(home):  # only a listing without it proves that there is none
                return None
        raise statefiles.StateError(f"whether state file {path} exists cannot be told")
    try:
        data = statefiles.read(path)
    except FileNotFoundError:  # not the same as never having had one
        raise statefiles.StateError(f"state file {path} disappeared while it was being read") from None
    return policy.parse(validator, "overrides", data)


def cmd_config_apply(a, env, home, validator):
    db = home / "greenlight.db"
    if statefiles.check_database(db) is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    shipped = policy.read(validator, POLICY, *a.profile)
    if a.plan:
        with registry.snapshot(db) as conn:
            rec, _ = registry.load_one(conn, validator, a.project)
            action, rec, inputs = registry.next_config(conn, validator, a.project, shipped, _read_overrides(home, validator, rec["project_id"]))
        fields = policy.record_fields(policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"]))
    else:
        store = registry.Store(db, validator, create=False)
        try:
            overrides = _read_overrides(home, validator, store.get(a.project)["project_id"])
            action, rec = store.apply_config(a.project, shipped, overrides)
        finally:
            store.close()
        action, fields = {"apply": "applied"}.get(action, action), rec
    out = {"action": action, "project_id": rec["project_id"], "alias": rec["alias"], "lifecycle": rec["lifecycle"], "approved": False,
           "policy_hash": fields["policy"]["policy_hash"], "effective_config_hash": fields["config"]["effective_config_hash"],
           **{k: fields["policy"][k] for k in ("capabilities", "required_checks")}, "limits": fields["limits"]}
    if a.plan:
        out["writes"] = "none"
    _print(out, a.json) if a.json else print(
        f"{'plan: ' if a.plan else ''}{action}: '{rec['alias']}' {out['effective_config_hash']} "
        f"({rec['lifecycle']}; {'nothing written; ' if a.plan else ''}a valid configuration is not an approval)")
    return 0


def _with_store(a, home, validator, fn):
    store = _open_existing(home, validator)
    if store is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    try:
        _print(fn(store), True)
    finally:
        store.close()
    return 0


def cmd_config_show(a, env, home, validator):
    def show(store):
        rec, inputs = store.get_config(a.project)
        e = inputs and policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"])
        return {"project_id": rec["project_id"], "alias": rec["alias"], "lifecycle": rec["lifecycle"], "configured": inputs is not None,
                "approved": False, "policy_hash": rec["policy"]["policy_hash"], "effective_config_hash": rec["config"]["effective_config_hash"],
                "overrides": inputs and inputs["overrides"], "effective": e and e.doc}
    return _with_store(a, home, validator, show)


def cmd_config_history(a, env, home, validator):
    return _with_store(a, home, validator, lambda store: registry.config_history(store.db, validator, a.project))


def _snapshot(home, ref):
    db = home / "greenlight.db"
    if statefiles.check_database(db) is None:
        raise registry.NotFound(f"no project with alias or project_id {ref!r}")
    return registry.snapshot(db)


def _spell(profile):
    return f"{profile['name']}@{profile['version']}"


def cmd_bootstrap_discover(a, env, home, validator):
    roots = load_roots(home, env)
    with _snapshot(home, a.project) as conn:
        rec, _ = registry.load_one(conn, validator, a.project)
    found, _ = bootstrap.observe(rec, roots, home, env)
    r = found["recommendation"]
    profile = r["profile"] and {"name": r["profile"], "version": policy.latest(POLICY).get(r["profile"], 1)}
    missing = bootstrap.missing_tools(found["tools"], env.get("PATH"), rec["checkout_root"])
    out = {**_summary(rec), "discovery": found, "discovery_hash": policy.digest(found), "recommended_profile": profile,
           "missing_tools": missing, "writes": "none"}
    _print(out, a.json) if a.json else print("\n".join([
        f"discover '{rec['alias']}': {r['status']} {_spell(profile) if profile else ', '.join(r['candidates'])}".rstrip(),
        *_describe(found, missing)]))
    return 0


def _describe(found, missing):
    evidence = [f"  {c['manifest']}: {', '.join(s['found'] for s in c['signals']) or 'no known signal'}" for c in found["components"]]
    commands = [f"  {c['kind']}: {shlex.join(c['argv'])} (in {c['cwd']}, from {c['source']})" for c in found["commands"]]
    return ["stack:", *(evidence or ["  nothing found"]), "commands (not run):", *(commands or ["  none"]),
            *(f"missing on this host: {t}" for t in missing), *(f"gap: {g}" for g in found["gaps"]),
            *(f"question: {q}" for q in found["recommendation"]["questions"])]


def _option(conn, validator, rec, name, version, overrides):
    """One profile as `config apply` would judge it now; "refused" with the reason when P2 would refuse it."""
    out = {"profile": {"name": name, "version": version}, "action": "refused", "reason": None,
           "policy_hash": None, "effective_config_hash": None, "capabilities": []}
    try:
        shipped = policy.read(validator, POLICY, name, version)
        action, rec, inputs = registry.next_config(conn, validator, rec["project_id"], shipped, overrides)
        e = policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"])
    except registry.InconsistentRecord:
        raise
    except (policy.PolicyError, registry.RegistryError) as e:
        return {**out, "reason": str(e)}
    return {**out, "action": action, "policy_hash": e.policy_hash, "effective_config_hash": e.config_hash, "capabilities": e.doc["capabilities"]}


def cmd_init(a, env, home, validator):
    roots = load_roots(home, env)
    with _snapshot(home, a.project) as conn:
        rec, inputs = registry.load_one(conn, validator, a.project)
        overrides = _read_overrides(home, validator, rec["project_id"])
        found, files = bootstrap.observe(rec, roots, home, env)
        r, latest = found["recommendation"], policy.latest(POLICY)
        if a.profile:
            source, chosen = "operator", a.profile
        elif inputs is not None:
            source, chosen = "registry", (inputs["profile"]["name"], inputs["profile"]["version"])
        elif r["profile"]:
            source, chosen = "recommendation", (r["profile"], latest.get(r["profile"], 1))
        else:
            source, chosen = None, None
        options = [_option(conn, validator, rec, n, v, overrides) for n, v in sorted(latest.items())]
        choice = chosen and _option(conn, validator, rec, *chosen, overrides)
    for o in options:
        o["evidence"] = [f"{c['manifest']}: {s['found']}" for c in found["components"] for s in c["signals"] if s["profile"] == o["profile"]["name"]]
    blockers = [f"the project is BLOCKED: {b}" for b in rec["blocked_reasons"]] if rec["lifecycle"] == "BLOCKED" else []
    if choice and choice["action"] == "refused":
        blockers.append(f"{_spell(choice['profile'])}: {choice['reason']}")
    notes = []
    if choice and r["profile"] != choice["profile"]["name"]:
        notes.append(f"the profile was chosen by a human ({source}); discovery "
                     + (f"points to {r['profile']}" if r["profile"] else f"is {r['status']}: {'; '.join(r['questions']) or ', '.join(r['candidates'])}"))
    status = "blocked" if blockers else "proposed" if choice else "needs-decision"
    # only a complete plan has a hash: there is nothing to approve in the others
    plan = bootstrap.plan(rec, found, files, inputs and inputs["overrides"], {**choice, "overrides": overrides}) if status == "proposed" else None
    missing = bootstrap.missing_tools(found["tools"], env.get("PATH"), rec["checkout_root"])
    out = {**_summary(rec), "status": status, "plan_hash": plan and policy.digest(plan), "plan": plan, "profile_source": source,
           "recommendation": r, "options": options, "blockers": blockers, "notes": notes, "missing_tools": missing,
           "approved": False, "writes": "none"}
    if a.json:
        _print(out, True)
    else:
        print("\n".join([f"plan '{rec['alias']}': {status}" + (f" {_spell(choice['profile'])} ({source}) {out['plan_hash']}" if plan else ""),
                         *(f"blocked: {b}" for b in blockers), *(f"note: {n}" for n in notes), *_describe(found, missing),
                         *(_files(files) if plan else _decide(options)), "nothing was written; a plan is not an approval"]))
    return 0 if plan else 1


def _files(files):
    for f in files:
        yield f"{f['action']} {f['path']}: {f['reason']}"
        yield from (f"  | {line}" for line in (f["text"] or "").splitlines())


def _decide(options):
    yield "profiles:"
    for o in options:
        yield f"  {_spell(o['profile'])}: {o['action']}" + (f" ({o['reason']})" if o["reason"] else f"; capabilities {', '.join(o['capabilities']) or 'none'}")
        yield from (f"    evidence: {e}" for e in o["evidence"])
    yield "a human decides: run again with --profile NAME@VERSION. Once applied, a configuration cannot be loosened"


def build_parser():
    p = argparse.ArgumentParser(prog="greenlight", description="Greenlight control plane (Project Registry, configuration and policy).")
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
    c = sub.add_parser("config", help="effective configuration of a project (never an approval)")
    csub = c.add_subparsers(dest="ccmd", required=True)
    ca = csub.add_parser("apply", help="global policy + profile + $GREENLIGHT_HOME/overrides-<project_id>.json")
    ca.add_argument("--project", required=True, help="alias or project_id")
    ca.add_argument("--profile", required=True, type=_profile, metavar="NAME@VERSION")
    ca.add_argument("--plan", action="store_true", help="resolve and show the result; write nothing")
    ca.add_argument("--json", action="store_true")
    ca.set_defaults(fn=cmd_config_apply)
    for name, fn in (("show", cmd_config_show), ("history", cmd_config_history)):
        cs = csub.add_parser(name)
        cs.add_argument("--project", required=True, help="alias or project_id")
        cs.set_defaults(fn=fn)
    b = sub.add_parser("bootstrap", help="onboarding, read-only")
    bsub = b.add_subparsers(dest="bcmd", required=True)
    bd = bsub.add_parser("discover", help="stack, commands, missing prerequisites and a recommended profile; writes and runs nothing")
    bd.add_argument("--project", required=True, help="alias or project_id")
    bd.add_argument("--json", action="store_true")
    bd.set_defaults(fn=cmd_bootstrap_discover)
    i = sub.add_parser("init", help="the bootstrap plan of a registered project")
    i.add_argument("--project", required=True, help="alias or project_id")
    i.add_argument("--plan", action="store_true", required=True, help="show the plan; write nothing (applying it is not available yet)")
    i.add_argument("--profile", type=_profile, metavar="NAME@VERSION", help="the human decision, when discovery cannot recommend one profile")
    i.add_argument("--json", action="store_true")
    i.set_defaults(fn=cmd_init)
    return p


def main(argv=None) -> int:
    if sys.version_info < (3, 11):
        print("greenlight: needs Python >= 3.11", file=sys.stderr)
        return 2
    os.umask(0o077)
    a = build_parser().parse_args(argv)
    env = dict(os.environ)
    try:
        executables.refuse_untrusted(env)
        home = greenlight_home(env)
        validator = schema.Validator.from_dir(SCHEMAS)
        return a.fn(a, env, home, validator)
    except (EnvError, executables.ProgramError, identity.Unverified, policy.Unavailable, statefiles.StateError, schema.SchemaError) as e:
        print(f"greenlight: {e}", file=sys.stderr)
        return 2
    except (bootstrap.BootstrapError, paths.PathError, canon.RemoteError, identity.IdentityError, gitio.GitError,
            policy.PolicyError, registry.RegistryError, schema.ContractError) as e:
        print(f"greenlight: refused: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"greenlight: the state directory could not be used ({type(e).__name__}: {e.strerror})", file=sys.stderr)
        return 2
    except sqlite3.Error as e:
        print(f"greenlight: refused: registry database unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
