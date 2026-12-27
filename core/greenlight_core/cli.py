"""`bin/greenlight` commands: register (--plan), projects list/show, doctor (P1); config apply (--plan)/show/history (P2);
bootstrap discover, init --plan (P3); init --apply/--rollback/--verify, bootstrap status (P4); tickets check (B1); dashboard start/stop/status (B5); skills list, skills show (C1). The C5 memory adapter reads history without taking a lease.
Its JSON results distinguish incomplete delivery (1) from host setup errors (2).

Exit codes: 0 done; 1 refused (path, remote, identity, conflict, not found, doctor failing, a plan that is
blocked or waits for a decision);
2 usage or environment (no config, unsupported Python, state inside a repository, unsafe state file, a missing
or untrusted git or gh, an identity, a policy or a requirement that could not be checked, a write that failed).
Registration is explicit per project. Nothing here makes a project READY or approves a configuration.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import os
import pathlib
import re
import shlex
import sqlite3
import sys
import tempfile

from . import VERSION, bootstrap, canon, eligibility, executables, gitio, identity, intake, leases, onboarding, paths, policy, registry, schema, skills, statefiles, strictjson

SCHEMAS = pathlib.Path(__file__).resolve().parents[2] / "schemas" / "v1"
POLICY, SKILLS, UI = (SCHEMAS.parents[1] / d for d in ("policy", "skills", "dashboard/ui"))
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


def _issue(value):
    if not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise argparse.ArgumentTypeError("the Issue is named by its number, for example 12")
    return int(value)


def _port(value):
    if not re.fullmatch(r"0|[1-9][0-9]{3,4}", value) or not (value == "0" or 1024 <= int(value) <= 65535):
        raise argparse.ArgumentTypeError("a port is a number from 1024 to 65535, or 0 for any that is free")
    return int(value)


def _plan_hash(value):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("the plan hash must be complete: sha256: and 64 hexadecimal digits")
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


def _shipped(validator, name, version) -> dict:
    """What Greenlight has for a configuration: the global policy, one profile, and the skills in force."""
    return {**policy.read(validator, POLICY, name, version), "skills": skills.shipped(validator, SKILLS)}


def _drift(validator, inputs) -> tuple[list[str], str | None]:
    """(why the policy or a skill is not the one that was applied, what could not be checked or None)."""
    found = policy.drift(validator, POLICY, inputs), skills.drift(validator, SKILLS, inputs.get("skills", []))
    return [r for reasons, _ in found for r in reasons], "; ".join(filter(None, (unread for _, unread in found))) or None


def cmd_doctor(a, env, home, validator):
    roots = load_roots(home, env)
    store = _open_existing(home, validator)
    if store is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    try:
        rec, inputs = store.get_config(a.project)
        reasons, unverified = identity.recheck(rec, roots, home, env)
        if inputs is not None:
            drift, unread = _drift(validator, inputs)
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


def _same_project(rec, roots, home, env):
    """For an operation that does not open the checkout: it is still there, and still the repository of the record."""
    with bootstrap.checkout(rec, roots, home, env):
        pass


def cmd_config_apply(a, env, home, validator):
    db = home / "greenlight.db"
    if statefiles.check_database(db) is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    roots = load_roots(home, env)
    shipped = _shipped(validator, *a.profile)
    if a.plan:
        with registry.snapshot(db) as conn:
            rec, _ = registry.load_one(conn, validator, a.project)
            _same_project(rec, roots, home, env)
            action, rec, inputs = registry.next_config(conn, validator, a.project, shipped, _read_overrides(home, validator, rec["project_id"]))
    else:
        with _operating(a, home, validator, wait=registry.PATIENCE) as (store, rec, _):
            _same_project(rec, roots, home, env)
            action, rec = store.apply_config(rec["project_id"], shipped, _read_overrides(home, validator, rec["project_id"]))
            inputs = store.get_config(rec["project_id"])[1]
        action = {"apply": "applied"}.get(action, action)
    e = policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"])
    fields, chosen = policy.record_fields(e), [skills.spell(s) for s in e.doc["skills"]]
    out = {"action": action, "project_id": rec["project_id"], "alias": rec["alias"], "lifecycle": rec["lifecycle"], "approved": False,
           "policy_hash": fields["policy"]["policy_hash"], "effective_config_hash": fields["config"]["effective_config_hash"],
           **{k: fields["policy"][k] for k in ("capabilities", "required_checks")}, "limits": fields["limits"], "skills": chosen, "verification": e.doc.get("verification", [])}
    if a.plan:
        out["writes"] = "none"
    _print(out, a.json) if a.json else print(
        f"{'plan: ' if a.plan else ''}{action}: '{rec['alias']}' {out['effective_config_hash']} "
        f"({rec['lifecycle']}; {'nothing written; ' if a.plan else ''}a valid configuration is not an approval)\nskills: {', '.join(chosen) or 'none'}"
        + "".join(f"\ncheck {c['id']} ({c['adapter']}, in {c['cwd']}, {c['timeout_s']} s): {shlex.join(c['argv'])}" for c in out["verification"]))
    return 0


@contextlib.contextmanager
def _operating(a, home, validator, wait=0.0):
    """(store, record, configuration inputs) of a project nobody else is operating on."""
    store = _open_existing(home, validator)
    if store is None:
        raise registry.NotFound(f"no project with alias or project_id {a.project!r}")
    try:
        project_id = store.get(a.project)["project_id"]
        with registry.project_lock(home, project_id, wait):
            yield store, *store.get_config(project_id)
    finally:
        store.close()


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


def cmd_skills_list(a, env, home, validator):
    """Every version in the catalog, and whether its files are what it says. Reads nothing of any project."""
    doc, out = skills.catalog(validator, SKILLS), []
    for e in sorted(doc["skills"], key=lambda e: (e["id"], e["version"])):
        problem = None
        try:
            skills.texts(SKILLS, e)
        except policy.PolicyError as error:
            problem = str(error)
        out.append({**e, "in_force": {k: e[k] for k in ("id", "version")} in doc["in_force"], "problem": problem})
    wrong = any(e["problem"] for e in out)
    if not wrong:
        skills.shipped(validator, SKILLS, doc)  # and those in force fit together
    _print({"version": doc["version"], "skills": out}, True) if a.json else print("\n".join([
        f"catalog {doc['version']}", *(f"  {skills.spell(e):<24} {'in force' if e['in_force'] else '-':<9} {','.join(e['roles'])} at {','.join(e['stages'])}; {e['license']}, {e['source']}"
                                       + (f"@{e['reference'][:12]}" if e["reference"] else "") + (f"\n    {e['problem']}" if e["problem"] else "") for e in out)]))
    return 1 if wrong else 0


def cmd_skills_show(a, env, home, validator):
    """What a provider would be given by the configuration of a project as it is recorded. Nothing is started."""
    with _snapshot(home, a.project) as conn:
        rec, inputs = registry.load_one(conn, validator, a.project)
    if inputs is None:
        raise registry.RegistryError(f"'{rec['alias']}' has no configuration yet: run config apply")
    got = skills.given(validator, SKILLS, policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"]), a.role, a.stage)
    if a.text:
        sys.stdout.buffer.write(got.data)
    elif a.json:
        _print({"manifest": got.manifest, "manifest_hash": got.manifest_hash, "data_hash": got.data_hash, "bytes": len(got.data), "approved": False}, True)
    else:
        print("\n".join([f"'{rec['alias']}': the {a.role} ({got.manifest['provider']}) at {a.stage}", *([f"  {skills.spell(s)}" for s in got.manifest["skills"]] or ["  none"]),
                         f"manifest {got.manifest_hash}, {len(got.data)} bytes; a skill gives no permission, and nothing was started"]))
    return 0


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
        shipped = _shipped(validator, name, version)
        action, rec, inputs = registry.next_config(conn, validator, rec["project_id"], shipped, overrides)
        e = policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"])
    except registry.InconsistentRecord:
        raise
    except (policy.PolicyError, registry.RegistryError) as e:
        return {**out, "reason": str(e)}
    return {**out, "action": action, "policy_hash": e.policy_hash, "effective_config_hash": e.config_hash, "capabilities": e.doc["capabilities"]}


def _propose(conn, home, validator, rec, inputs, observed, profile, pending=None) -> dict:
    """The plan for what was `observed`, or why there is none. `pending` is an apply being finished."""
    overrides = _read_overrides(home, validator, rec["project_id"])
    found, files = observed
    r, latest = found["recommendation"], policy.latest(POLICY)
    if profile:
        source, chosen = "operator", profile
    elif pending:
        source, chosen = "operation", tuple(pending["manifest"]["plan"]["profile"][k] for k in ("name", "version"))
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
    status = "blocked" if blockers else "proposed" if choice else "needs-decision"
    # only a complete plan has a hash: there is nothing to approve in the others
    plan = bootstrap.plan(rec, found, files, inputs and inputs["overrides"], {**choice, "overrides": overrides}) if status == "proposed" else None
    return {"status": status, "plan": plan, "source": source, "choice": choice, "options": options, "blockers": blockers, "overrides": overrides}


def cmd_init_plan(a, env, home, validator):
    roots = load_roots(home, env)
    with _snapshot(home, a.project) as conn:
        rec, inputs = registry.load_one(conn, validator, a.project)
        pending = registry.load_operations(conn, rec)[2]
        found, files = observed = bootstrap.observe(rec, roots, home, env)
        p = _propose(conn, home, validator, rec, inputs, observed, a.profile)
    plan, choice, source, blockers, status = p["plan"], p["choice"], p["source"], p["blockers"], p["status"]
    if pending:  # half of its files may be written: a plan of that would be of a state nobody wants
        plan, status = None, "blocked"
        blockers.insert(0, _unfinished(pending))
    r, notes = found["recommendation"], []
    if choice and r["profile"] != choice["profile"]["name"]:
        notes.append(f"the profile was chosen by a human ({source}); discovery "
                     + (f"points to {r['profile']}" if r["profile"] else f"is {r['status']}: {'; '.join(r['questions']) or ', '.join(r['candidates'])}"))
    notes += [f"{f['path']} is skipped ({f['reason']}): the onboarding cannot be verified while it is" for f in files if f["action"] == "skip"]
    missing = bootstrap.missing_tools(found["tools"], env.get("PATH"), rec["checkout_root"])
    out = {**_summary(rec), "status": status, "plan_hash": plan and policy.digest(plan), "plan": plan, "profile_source": source,
           "recommendation": r, "options": p["options"], "blockers": blockers, "notes": notes, "missing_tools": missing,
           "approved": False, "writes": "none"}
    if a.json:
        _print(out, True)
    else:
        print("\n".join([f"plan '{rec['alias']}': {status}" + (f" {_spell(choice['profile'])} ({source}) {out['plan_hash']}" if plan else ""),
                         *(f"blocked: {b}" for b in blockers), *(f"note: {n}" for n in notes), *_describe(found, missing),
                         *(_files(files) if plan else _decide(p["options"])), "nothing was written; a plan is not an approval"]))
    return 0 if plan else 1


def _unfinished(op):
    return (f"an unfinished {op['kind']} of plan {op['plan_hash']}: finish it with init --{op['kind']} --plan-hash {op['plan_hash']}"
            + (", or undo it with --rollback" if op["kind"] == "apply" else ""))


def _report(a, rec, action, op, files, note):
    o = rec["onboarding"]
    out = {**_summary(rec), "action": action, "plan_hash": o["plan_hash"] if op is None else op["plan_hash"], "operation_id": op and op["operation_id"],
           "files": files, "onboarding": o["state"], "effective_config_hash": rec["config"]["effective_config_hash"], "approved": False, "note": note}
    _print(out, a.json) if a.json else print("\n".join([
        f"{action}: '{rec['alias']}' {out['plan_hash'] or ''}".rstrip(), *(f"  {status} {path}" for path, status in files.items()),
        f"onboarding: {o['state']}; {rec['lifecycle']}; {note}"]))
    return 0


@contextlib.contextmanager
def _recording(what):
    try:
        yield
    except sqlite3.Error as e:
        raise onboarding.Interrupted(f"{what} could not be recorded ({e}); no file was written, and bootstrap status shows what was") from None


def cmd_init_apply(a, env, home, validator):
    """Carry out the plan the operator reviewed, or finish it. Only that plan, computed again here."""
    roots = load_roots(home, env)
    note = "this is not an approval, and the project is not READY"
    with _operating(a, home, validator) as (store, rec, inputs):
        _, stack, pending = registry.load_operations(store.db, rec)
        if pending and (pending["kind"], pending["plan_hash"]) != ("apply", a.plan_hash):
            raise bootstrap.BootstrapError(f"there is {_unfinished(pending)}")
        with bootstrap.checkout(rec, roots, home, env) as fd:
            p = _propose(store.db, home, validator, rec, inputs, bootstrap.look(rec, fd, env), a.profile, pending)
            way_out = f". There is {_unfinished(pending)}" if pending else ""
            if p["status"] != "proposed":
                raise bootstrap.BootstrapError(("; ".join(p["blockers"]) or "a human must decide: repeat the --profile of the reviewed plan") + way_out)
            plan, known = p["plan"], pending or (stack[-1] if stack else None)
            files = {f["path"]: f["action"] for f in plan["files"]}
            idle = plan["config"]["action"] == "unchanged" and set(files.values()) <= {"unchanged", "skip"}
            again = known is not None and known["plan_hash"] == a.plan_hash \
                and policy.digest(onboarding.as_planned(plan, known["manifest"]["plan"])) == a.plan_hash
            if policy.digest(plan) != a.plan_hash and not (again and (pending or idle)):
                raise bootstrap.BootstrapError("that is not the plan of this project as it is now; nothing was written. "
                                               f"Run init --plan and review it again{way_out}")
            if not pending and stack and idle:
                return _report(a, rec, "unchanged", None, files, note)
            todo = onboarding.steps(pending["manifest"] if pending else {"plan": plan})
            op = pending
            if op is None:
                onboarding.check(fd, todo)
                manifest = onboarding.manifest(fd, plan)
                with _recording("the operation"):
                    op = store.begin_bootstrap(rec, "apply", a.plan_hash, manifest)
            with onboarding.open_operation(a.plan_hash, "apply"):
                files = {f["path"]: f["action"] for f in op["manifest"]["plan"]["files"]} | onboarding.perform(store, op, fd, todo, a.umask)
                if _read_overrides(home, validator, rec["project_id"]) != p["overrides"]:
                    raise bootstrap.BootstrapError("the overrides changed in the meantime")
                shipped = _shipped(validator, *(plan["profile"][k] for k in ("name", "version")))
                rec = store.finish_bootstrap(op, rec["project_id"], shipped, p["overrides"])
    return _report(a, rec, "applied", op, files, note)


def cmd_init_rollback(a, env, home, validator):
    """Undo the files of the last applied plan, or of an interrupted one. The configuration stays: it can only get tighter."""
    roots = load_roots(home, env)
    note = "the configuration stays as it is"
    with _operating(a, home, validator) as (store, rec, _):
        ops, stack, pending = registry.load_operations(store.db, rec)
        if pending and pending["plan_hash"] != a.plan_hash:
            raise bootstrap.BootstrapError(f"there is {_unfinished(pending)}")
        resumed = pending if pending and pending["kind"] == "rollback" else None
        target = next(o for o in ops if o["operation_id"] == resumed["undoes"]) if resumed else pending or (stack[-1] if stack else None)
        if target is None or target["plan_hash"] != a.plan_hash:
            if ops and ops[-1]["kind"] == "rollback" and ops[-1]["plan_hash"] == a.plan_hash:
                _same_project(rec, roots, home, env)
                return _report(a, rec, "unchanged", ops[-1], {}, note)
            raise bootstrap.BootstrapError("that is not the last plan applied to this project; nothing was written")
        with bootstrap.checkout(rec, roots, home, env) as fd:
            if pending:
                with onboarding.open_operation(a.plan_hash, "rollback"):
                    onboarding.settle(store, target, fd, onboarding.steps(target["manifest"]))
                    if resumed:
                        onboarding.settle(store, resumed, fd, onboarding.to_undo(target))
            todo = onboarding.to_undo(target)
            try:
                if not a.keep_changed:
                    onboarding.check(fd, todo, resumed)
            except bootstrap.BootstrapError as e:
                raise bootstrap.BootstrapError(f"{e}. Nothing was undone; --keep-changed leaves files changed since as they are and undoes the rest") from None
            with _recording("the operation"):
                op = resumed or store.begin_bootstrap(rec, "rollback", a.plan_hash, undoes=target["operation_id"])
            with onboarding.open_operation(a.plan_hash, "rollback"):
                files = onboarding.perform(store, op, fd, todo, a.umask, a.keep_changed)
                rec = store.finish_bootstrap(op, rec["project_id"])
    return _report(a, rec, "rolled-back", op, files, note)


def _evidence(seen, incomplete):
    """(artifacts that are not in place, with the reason; artifacts that could not be looked at). None of either: both are in place."""
    found = {s.entry["path"]: s for s in seen}
    wrong, unread = [], []
    for path in onboarding.ARTIFACTS:
        s = found.get(path)
        if s is None:
            wrong.append(f"{path}: there is no evidence of it")
        elif not s.read:
            unread.append(path)
        elif s.entry["action"] == "unchanged" or s.block and incomplete:  # what the block should say is not known: no proof
            continue
        elif s.entry["action"] == "skip":
            wrong.append(f"{path}: {s.entry['reason']}; Greenlight does not manage it, so nothing shows that it works")
        else:
            wrong.append(f"{path}: does not have what a plan would write now")
    return wrong, unread


def _configuration(conn, home, validator, rec, inputs):
    """(why the applied configuration is not the current one, what could not be checked). Each input on its own."""
    if inputs is None:
        return ["no configuration is applied"], []
    wrong, unknown = _drift(validator, inputs)
    unknown = [unknown] if unknown else []
    try:  # what was applied, against every document ever used on this host
        registry.next_config(conn, validator, rec["project_id"], {k: doc for k, doc in inputs.items() if k != "overrides"}, inputs["overrides"])
    except registry.InconsistentRecord:
        raise
    except (policy.PolicyError, registry.RegistryError) as e:
        wrong.append(f"policy: {e}")
    try:
        if _read_overrides(home, validator, rec["project_id"]) != inputs["overrides"]:
            wrong.append("the overrides are not the ones that were applied: run config apply")
    except (policy.Unavailable, statefiles.StateError) as e:
        unknown.append(str(e))
    except policy.PolicyError as e:
        wrong.append(f"the overrides: {e}")
    return wrong, unknown


def cmd_init_verify(a, env, home, validator):
    """Record whether every artifact is in place, as the current policy and repository ask for. Never blocks.

    Only positive evidence verifies: a file that Greenlight skips has none, whoever approved the plan that says so.
    What differs is recorded; what could not be looked at is neither (exit code 2), and hides no difference.
    """
    roots = load_roots(home, env)
    with _operating(a, home, validator) as (store, rec, inputs):
        _, stack, pending = registry.load_operations(store.db, rec)
        if pending:
            raise bootstrap.BootstrapError(f"there is {_unfinished(pending)}")
        if not stack:
            raise bootstrap.BootstrapError("no bootstrap plan is applied to this project")
        reasons, unverified = _configuration(store.db, home, validator, rec, inputs)
        reasons += [f"the project is BLOCKED: {b}" for b in rec["blocked_reasons"]]
        seen = []
        try:
            with bootstrap.checkout(rec, roots, home, env) as fd:
                incomplete, seen = bootstrap.inspect(rec, fd, env)
        except bootstrap.Mismatch as e:
            reasons.append(str(e))
        except identity.Unverified as e:
            unverified.append(e.why)
        except bootstrap.BootstrapError as e:
            unverified.append(str(e))
        else:
            wrong, unread = _evidence(seen, bool(incomplete))
            reasons += wrong
            unverified += incomplete + [f"{path} cannot be read" for path in unread]
        if unverified and not reasons:
            raise identity.unverified(rec, "; ".join(unverified))
        with _recording("the verification"):
            rec = store.record_verification(rec, not reasons)
    if reasons:
        raise bootstrap.BootstrapError(f"the onboarding is not verified: {'; '.join([*reasons, *(f'not checked: {u}' for u in unverified)])}")
    return _report(a, rec, "verified", None, {s.entry["path"]: s.entry["action"] for s in seen}, "this is not an approval, and the project is not READY")


def cmd_init(a, env, home, validator):
    if bool(a.plan_hash) != (a.apply or a.rollback):
        a.usage("--plan-hash goes with --apply and --rollback, and they need it")
    if a.profile and not (a.plan or a.apply):
        a.usage("--profile goes with --plan and --apply")
    if a.keep_changed and not a.rollback:
        a.usage("--keep-changed goes with --rollback")
    run = cmd_init_apply if a.apply else cmd_init_rollback if a.rollback else cmd_init_verify if a.verify else cmd_init_plan
    return run(a, env, home, validator)


def _status(rec, ops, pending):
    """What of the operations is printed, and what an approval is compared with."""
    def shown(op):
        plan = op["manifest"] and op["manifest"]["plan"]
        return {**{k: op[k] for k in ("operation_id", "kind", "plan_hash", "undoes", "actor", "started_at", "finished")},
                "events": [{k: e[k] for k in ("step", "status", "recorded_at")} for e in op["events"]],
                "profile": plan and plan["profile"], "config": plan and plan["config"]["proposed"],
                "files": plan and [{k: f[k] for k in ("path", "action", "change", "before_sha256", "after_sha256")} for f in plan["files"]]}

    return {"onboarding": rec["onboarding"]["state"], "plan_hash": rec["onboarding"]["plan_hash"], "approved": rec["config"]["approved_hash"] is not None,
            "pending": pending and pending["operation_id"], "operations": [shown(op) for op in ops]}


def cmd_bootstrap_status(a, env, home, validator):
    with _snapshot(home, a.project) as conn:
        rec, inputs = registry.load_one(conn, validator, a.project)
        ops, _, pending = registry.load_operations(conn, rec)
    o = rec["onboarding"]
    out = {**_summary(rec), "configured": inputs is not None, "effective_config_hash": rec["config"]["effective_config_hash"],
           **_status(rec, ops, pending)}
    _print(out, a.json) if a.json else print("\n".join([
        f"'{rec['alias']}' {rec['lifecycle']}", f"configuration applied: {out['effective_config_hash'] or 'no'}", f"onboarding: {o['state']}",
        f"approved: {'yes' if out['approved'] else 'no'}",
        *(line for op in ops for line in (f"{op['started_at']} {op['kind']} {op['plan_hash']}: {'finished' if op['finished'] else 'UNFINISHED'}",
                                          *(f"  {status} {step}" for step, status in op["last"].items() if step != "operation")))]))
    return 0


def _onboarded(rec, commit, env, tmp):
    """What `init --verify` asks of the files, asked of a commit."""
    if commit is None:
        return eligibility.Found((), [f"GitHub has no commit for the base branch {rec['base_branch']}"])
    try:
        gitio.read(["cat-file", "-e", f"{commit}^{{commit}}"], rec["checkout_root"], env)
    except (gitio.GitError, executables.ProgramError) as e:
        return eligibility.Found((), [f"the commit {commit} of {rec['base_branch']} is not in the checkout ({e}): run git fetch there, Greenlight does not"])
    incomplete, seen = bootstrap.inspect_commit(rec, commit, env, tmp)
    if incomplete and not seen:
        return eligibility.Found((), incomplete)
    wrong, unread = _evidence(seen, bool(incomplete))
    return eligibility.Found(wrong, [*incomplete, *(f"{path} cannot be read" for path in unread)])


def _evaluate(conn, home, validator, roots, env, ref, number, going_on=False):
    """(record, whether work could be taken for one Issue now and why not, how to read the policy and the overrides once more).

    What `tickets check` prints, and what leases.py asks before work is taken and, `going_on`, during a run: its dependencies decided whether it began.
    """
    unseen = eligibility.Found((), ["not looked at: the identity of the project is not proved"])
    found, commit, issue, ticket = dict.fromkeys(("onboarding", "issue", "dependencies"), unseen), None, None, None
    with tempfile.TemporaryDirectory(prefix="greenlight-plan-", dir=registry.private_tmp(home)) as tmp:
        rec, inputs = registry.load_one(conn, validator, ref)
        ops, _, pending = registry.load_operations(conn, rec)
        history = registry.config_history(conn, validator, rec["project_id"])
        found["configuration"] = eligibility.Found(*_configuration(conn, home, validator, rec, inputs))
        reasons, unverified = identity.recheck(rec, roots, home, env)
        if rec["repo"]["provisional"]:
            reasons.append("its identity is provisional: without a remote, nothing tells its repository from another one put in its place (#31)")
        found["identity"] = eligibility.Found(reasons, [unverified] if unverified else [])
        if found["identity"].met:
            try:
                commit, issue = intake.read(rec, number, env)
            except intake.Unanswered as e:
                found.update(dict.fromkeys(("onboarding", "issue", "dependencies"), eligibility.Found((), [str(e)])))
            else:
                found["onboarding"] = _onboarded(rec, commit, env, tmp)
                ticket, problems = intake.facts(issue, rec["repo"]["node_id"])
                problems += intake.without_checks(ticket, policy.resolve(validator, inputs, rec["project_id"], rec["base_branch"]).doc if inputs else {})
                found["issue"] = eligibility.Found(problems)
                found["dependencies"] = eligibility.Found(*intake.dependencies(rec, ticket, issue, commit, env)) if not problems and not going_on else eligibility.Found((), ["not looked at: " + ("it is not a ticket" if problems else "the work has begun")])
        given = eligibility.sources()
        if given:  # what this host has seen before
            ledger, base = leases.seen(conn, rec["project_id"], given.ledger.node_id)
            given = eligibility.Sources(dataclasses.replace(given.ledger, seen=(*given.ledger.seen, *ledger)), dataclasses.replace(given.base, seen=(*given.base.seen, *base)),
                                        dataclasses.replace(given.host, ended=given.host.ended | leases.ended(conn, rec["project_id"])))
        out = eligibility.decide(rec, history, _status(rec, ops, pending), commit, ticket, found, given, env, tmp)
    return rec, out, lambda: _configuration(conn, home, validator, rec, inputs)


def cmd_tickets_check(a, env, home, validator):
    """Say whether work could be taken for one Issue now, and why not. Takes none, and writes nothing."""
    roots = load_roots(home, env)
    with _snapshot(home, a.project) as conn:
        rec, out, _ = _evaluate(conn, home, validator, roots, env, a.project, a.issue)
    note = "this is about now: no work was taken, and the answer is stored nowhere"
    out = {**_summary(rec), "issue": a.issue, **out, "note": note, "writes": "none"}
    _print(out, a.json) if a.json else print("\n".join([
        f"ticket #{a.issue} of '{rec['alias']}': {'eligible' if out['eligible'] else 'not eligible'}",
        *(f"  {r['state']:<8} {r['requirement']}" + (f": {'; '.join(r['reasons'])}" if r["reasons"] else "") for r in out["requirements"]), note]))
    return 0 if out["eligible"] else 1 if any(r["state"] == "failed" for r in out["requirements"]) else 2


def cmd_dashboard(a, env, home, validator):
    from . import dashboard  # its server is for nobody else
    if a.dcmd == "start":
        dashboard.start(home, validator, UI, a.port, lambda url: print(f"dashboard: {url} (only on this computer, read-only)\nctrl-C here, or `greenlight dashboard stop`, ends it", flush=True))
        print("dashboard: stopped")
        return 0
    if a.dcmd == "stop":
        print("dashboard: stopped" if dashboard.stop(home) else "dashboard: not running")
        return 0
    url = dashboard.running(home)
    _print({"running": url is not None, "url": url}, True) if a.json else print(f"dashboard: {url or 'not running'}")
    return 0 if url else 1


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
    from greenlight_memory import add_commands
    sub = p.add_subparsers(dest="cmd", required=True)
    add_commands(sub, _issue, load_roots)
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
    sk = sub.add_parser("skills", help="the texts on how to work that a provider is given, read-only: they give no permission")
    ssub = sk.add_subparsers(dest="scmd", required=True)
    sl = ssub.add_parser("list", help="every version in the catalog; ends with 1 if a file is not what the catalog says")
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(fn=cmd_skills_list)
    ss = ssub.add_parser("show", help="what a provider would be given by the configuration of a project; starts none")
    ss.add_argument("--project", required=True, help="alias or project_id")
    ss.add_argument("--role", required=True, choices=list(skills.ROLES))
    ss.add_argument("--stage", required=True, choices=[s for stages in skills.ROLES.values() for s in stages])
    form = ss.add_mutually_exclusive_group()
    form.add_argument("--text", action="store_true", help="the text itself, byte for byte")
    form.add_argument("--json", action="store_true", help="the manifest and the hashes")
    ss.set_defaults(fn=cmd_skills_show)
    b = sub.add_parser("bootstrap", help="onboarding, read-only: what is there, and what was done")
    bsub = b.add_subparsers(dest="bcmd", required=True)
    bd = bsub.add_parser("discover", help="stack, commands, missing prerequisites and a recommended profile; writes and runs nothing")
    bd.add_argument("--project", required=True, help="alias or project_id")
    bd.add_argument("--json", action="store_true")
    bd.set_defaults(fn=cmd_bootstrap_discover)
    bs = bsub.add_parser("status", help="the operations carried out, with their manifest and steps")
    bs.add_argument("--project", required=True, help="alias or project_id")
    bs.add_argument("--json", action="store_true")
    bs.set_defaults(fn=cmd_bootstrap_status)
    t = sub.add_parser("tickets", help="GitHub Issues as tickets, read-only")
    tsub = t.add_subparsers(dest="tcmd", required=True)
    tc = tsub.add_parser("check", help="whether work could be taken for an Issue now, and why not; takes none and writes nothing")
    tc.add_argument("--project", required=True, help="alias or project_id")
    tc.add_argument("--issue", required=True, type=_issue, metavar="NUMBER")
    tc.add_argument("--json", action="store_true")
    tc.set_defaults(fn=cmd_tickets_check)
    h = sub.add_parser("dashboard", help="the Control Center: a page on this computer that shows projects, runs, events and usage, and changes nothing")
    hsub = h.add_subparsers(dest="dcmd", required=True)
    hs = hsub.add_parser("start", help="serve it on 127.0.0.1 until ctrl-C or `dashboard stop`")
    hs.add_argument("--port", type=_port, default=4780, help="4780 if not given")
    hsub.add_parser("stop")
    hsub.add_parser("status", help="its address; ends with 1 if it is not running").add_argument("--json", action="store_true")
    h.set_defaults(fn=cmd_dashboard)
    i = sub.add_parser("init", help="the bootstrap plan of a registered project: show, apply, undo, verify")
    i.add_argument("--project", required=True, help="alias or project_id")
    what = i.add_mutually_exclusive_group(required=True)
    what.add_argument("--plan", action="store_true", help="show the plan; write nothing")
    what.add_argument("--apply", action="store_true", help="carry out the reviewed plan named by --plan-hash, or finish it after an interruption")
    what.add_argument("--rollback", action="store_true", help="undo the files of the plan named by --plan-hash")
    what.add_argument("--verify", action="store_true", help="record whether the applied onboarding is in place; not an approval")
    i.add_argument("--plan-hash", type=_plan_hash, metavar="sha256:HEX", help="the plan_hash you reviewed")
    i.add_argument("--keep-changed", action="store_true", help="with --rollback: leave files changed since as they are")
    i.add_argument("--profile", type=_profile, metavar="NAME@VERSION", help="the human decision, when discovery cannot recommend one profile")
    i.add_argument("--json", action="store_true")
    i.set_defaults(fn=cmd_init, usage=i.error)
    return p


def main(argv=None) -> int:
    if sys.version_info < (3, 11):
        print("greenlight: needs Python >= 3.11", file=sys.stderr)
        return 2
    umask = os.umask(0o077)
    a = build_parser().parse_args(argv)
    a.umask = umask  # for new files of the operator's repository; everything else is private
    env = dict(os.environ)
    try:
        executables.refuse_untrusted(env)
        home = greenlight_home(env)
        validator = schema.Validator.from_dir(SCHEMAS)
        return a.fn(a, env, home, validator)
    except (EnvError, executables.ProgramError, identity.Unverified, onboarding.Interrupted, policy.Unavailable, statefiles.StateError, schema.SchemaError) as e:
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
