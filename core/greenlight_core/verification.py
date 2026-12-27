"""Whether the commit of a run does what its ticket asks for, by commands that a person approved and by nobody's opinion (C2; spec v1 §7, §9, §12; docs/verification.md).

A verification has a manifest: everything that its answer depends on, and nothing else. It is written down before anything starts. The answer is good for as long as the manifest that is made now is the same
one and what is kept as evidence is what it was: that is worked out each time, and is stored nowhere.

What runs is the code of a worker. It runs in a copy of the commit and under the supervisor of B3, and is taken for what it is: its output is counted and not kept, and its reports are only counted too.

Which check shows which criterion is said by the ticket that a person approved, and was written down when its work was taken.

It is in shadow mode: it says what it found, and what comes next is for a person. No command uses it yet, and no host has a runner (runner()).
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import os
import stat
import time
import typing

from . import attempts, checkpoints, checks, executables, ids, journal, policy, registry, statefiles, strictjson, supervisor, worktrees

MOST = 8 << 20  # bytes of a report or of a picture. A larger one is not read
GONE, MOVED, LOOSE = "nobody saw it end", "something that it depends on was changed meanwhile", "the work is not committed"  # why a verification says nothing, whatever its checks do
_ENTRY = {"kind": str, "commit": (str, type(None)), "sha256": str, "bytes": int}
_CHECK = {"id": str, "adapter": str, "result": str, "reason": str, "evidence": [_ENTRY]}


class NotSetUp(registry.RegistryError):
    """This host cannot run the checks of the project. Nothing was started or recorded."""


class Runner(typing.NamedTuple):
    """What a host gives to the checks: the program of each name that a configuration can use, and all of their environment. Nothing of Greenlight's own environment is added."""
    programs: dict
    env: dict


def runner() -> Runner | None:
    """None, until what a worker wrote can run apart from Greenlight and from the operator, and that is proved (ADR-0009, #47)."""
    return None


def shown_by(store, run_id) -> dict:
    """{criterion of the ticket: the ids of the checks that show it}, as the approved ticket said it when it was claimed. One that is not in it is shown by nothing, and so is every one of a claim from before tickets said it."""
    out = {}
    for criterion, name in store.db.execute("SELECT criterion, check_id FROM claim_checks WHERE run_id = ? ORDER BY criterion, check_id", (run_id,)):
        out.setdefault(criterion, []).append(name)
    return out


# ------------------------------------------------------------------------------------------ what it depends on
def _digest(path) -> str:
    with open(path, "rb") as f:
        return f"sha256:{hashlib.file_digest(f, 'sha256').hexdigest()}"


def _host(env) -> tuple[Runner, list]:
    """What this host gives to a verification: its runner, and HEAVY_WRAPPER of the operator. Whoever verifies asks once, and goes by that until the end."""
    if (its := runner()) is None:
        raise NotSetUp("this host has nothing to run checks with; the owner has to set it up (spec §17)")
    return its, attempts.command("HEAVY_WRAPPER", env)


def _programs(todo, host) -> dict:
    """What would run now."""
    its, wrapper = host  # a program can be another one under another name, so where it is counts too
    return {"programs": {n: policy.digest([its.programs[n], _digest(executables.given(n, its.programs[n]))]) for n in sorted({c["argv"][0] for c in todo})}, "wrapper": {"argv": policy.digest(wrapper), "program": _digest(executables.given("HEAVY_WRAPPER", wrapper[0]))} if wrapper else None}


def _configuration(h) -> tuple[dict, dict]:
    """(what a manifest says of the configuration of the project, the configuration itself)."""
    rec, inputs = h.store.get_config(h.project_id)
    doc = policy.resolve(h.store.validator, inputs, h.project_id, rec["base_branch"]).doc
    return {"revision": h.store.db.execute("SELECT max(revision) FROM config_revisions WHERE project_id = ?", (h.project_id,)).fetchone()[0],  # one that was changed, and changed back, is another one
            "effective_config_hash": rec["config"]["effective_config_hash"], "policy_hash": rec["policy"]["policy_hash"], "skills_hash": policy.digest(doc["skills"]) if "skills" in doc else None}, doc


def manifest(h, run, proof, host) -> dict:
    """Everything that the answer depends on, for the work that is there now. The same facts give the same manifest: it has no time, no number of a process and no path that the core made."""
    its, (configuration, doc), db, git = host[0], _configuration(h), h.store.db, proof.git
    made, todo = attempts.of(db, run["run_id"]), doc.get("verification", [])
    if missing := sorted({c["argv"][0] for c in todo} - its.programs.keys()):
        raise NotSetUp(f"this host has no program for {', '.join(map(repr, missing))}, which the checks of this project need; the owner has to set it up. No other one is used")
    loose = git["uncommitted"]["changed_files"] or git["uncommitted"]["untracked_files"]
    return {"kind": "verification-manifest", "schema_version": 2, "project_id": h.project_id, "run_id": run["run_id"], "ticket": {"issue": run["issue"], "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}, "attempt": made[-1]["number"],
            "base_sha": run["base_commit"], "head_sha": None if loose else git["head_sha"],  # work that is not committed has no name
            "checkpoint_id": checkpoints.holds(h, run, made, proof), "fingerprint": proof.fingerprint,
            "configuration": configuration,
            "criteria": [c for c, in db.execute("SELECT criterion FROM claim_criteria WHERE run_id = ? ORDER BY seq", (run["run_id"],))], "shown_by": shown_by(h.store, run["run_id"]),
            "checks": todo, **_programs(todo, host), "environment": policy.digest(its.env), "rules": checks.RULES}


# ------------------------------------------------------------------------------------------ the ledger
def _says(plan, done, reason) -> tuple[dict, str]:
    """(the matrix of the criteria, the status). It is worked out from what the checks said, whenever it is asked for."""
    matrix, status = checks.sum_up(done, plan["shown_by"], plan["criteria"])
    return matrix, status if status == "fail" or not reason else "inconclusive"


def of(conn, run_id, project_id=None, recorded=None) -> list[dict]:
    """The verifications of a run, oldest first, each with its `manifest` and its `end` or None. Only if all of them add up. `project_id`: whose run it is, for who only shows it: one that is of another project, and was made for another run, is not of this one."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'verifications'").fetchone():  # a registry from before there were any, for whoever only reads
        return []
    found = conn.execute("SELECT v.*, e.status, e.result_json, e.recorded_at AS ended_at FROM verifications v LEFT JOIN verification_ends e USING (run_id, number) WHERE v.run_id = ? ORDER BY v.seq", (run_id,))
    names, out = [c[0] for c in found.description], []
    for row in found.fetchall():
        v = dict(zip(names, row))
        plan, status, result, at = (v.pop(k) for k in ("manifest_json", "status", "result_json", "ended_at"))
        try:
            if recorded is not None and not recorded(run_id, "verification", v["number"]):
                status = None  # only the dashboard filters unattributed ends
            v |= {"manifest": (plan := strictjson.loads(plan)), "end": None}
            if project_id not in (None, v["project_id"]) and plan["run_id"] != run_id:
                continue
            good = v["number"] == len(out) + 1 and (not out or out[-1]["end"]) and policy.digest(plan) == v["manifest_hash"] and (plan["run_id"], plan["project_id"]) == (run_id, v["project_id"]) and strictjson.fits(plan["head_sha"], (str, type(None))) and strictjson.fits(plan["attempt"], int) and strictjson.fits(plan["fingerprint"], str)
            if status is not None:
                end = strictjson.loads(result)
                matrix, its = _says(plan, end["checks"], end["reason"])
                good = good and status == its and strictjson.fits(end, {"reason": str, "checks": [_CHECK]}) and [(c["id"], c["adapter"]) for c in end["checks"]] == [(c["id"], c["adapter"]) for c in plan["checks"]] and all(c["reason"] in REASONS for c in end["checks"]) \
                    and end["reason"] in ((GONE, LOOSE) if plan["head_sha"] is None else ("", GONE, MOVED)) and all(journal.HASH.fullmatch(e["sha256"]) for c in end["checks"] for e in c["evidence"])
                v["end"] = {**end, "status": status, "matrix": matrix, "recorded_at": at}
        except (LookupError, TypeError, ValueError, AttributeError):
            good = False
        if not good:
            raise registry.InconsistentRecord(f"verification {len(out) + 1} of {run_id} does not add up")
        out.append(v)
    return out


# ------------------------------------------------------------------------------------------ evidence
def _inside(where, name) -> int:
    """A directory in another one. No link is followed on the way: it could lead out of it."""
    fd = os.open(where, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in name.split("/") if name != "." else ():
            its = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = its
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def _evidence(store, run):
    """The directory where the evidence of a run is kept."""
    fd = _inside(store.path.parent, f"artifacts/{run['project_id']}/{run['run_id']}/evidence")
    try:
        yield fd
    finally:
        os.close(fd)


def _taken(where, name, most) -> bytes | None:
    """A file of an open directory, if it is one and not larger than that. No link is followed."""
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=where), "rb") as f:
            its = os.fstat(f.fileno())
            data = f.read(its.st_size + 1) if stat.S_ISREG(its.st_mode) and its.st_nlink == 1 and its.st_size <= most else None  # with another name it is of somebody else. `most` can be any number of the ledger, so nothing is read by it
    except OSError as e:
        if statefiles.of_the_computer(e):
            raise worktrees.Unavailable("evidence cannot be read now: it can be asked again") from None
        return None
    return data if data is not None and len(data) <= most else None


def _named(data) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _there(store, run, entry) -> bytes | None:
    """What is kept under a name, only if it is that."""
    try:
        with _evidence(store, run) as where:
            data = _taken(where, entry["sha256"].removeprefix("sha256:"), entry["bytes"])
    except OSError as e:
        if statefiles.of_the_computer(e):
            raise worktrees.Unavailable("evidence cannot be read now: it can be asked again") from None
        return None
    return data if data is not None and (len(data), _named(data)) == (entry["bytes"], entry["sha256"]) else None


def _keep(store, run, kind, commit, data) -> dict:
    """Keep something by its digest, for nobody else to read, and say what it is of."""
    entry = {"kind": kind, "commit": commit, "sha256": _named(data), "bytes": len(data)}
    if _there(store, run, entry) is None:
        name = entry["sha256"].removeprefix("sha256:")
        with _evidence(store, run) as where:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f"{name}.new", dir_fd=where)
            with open(f"{name}.new", "xb", opener=lambda p, flags: os.open(p, flags, 0o600, dir_fd=where)) as f:
                f.write(data)
            os.replace(f"{name}.new", name, src_dir_fd=where, dst_dir_fd=where)
    return entry


def _about(run, v, c) -> dict:
    """Whose result it is. It is in what is kept of it, so that what is kept of another verification, run or project never passes for it."""
    return {"kind": "verification-result", "schema_version": 1, "project_id": run["project_id"], "run_id": run["run_id"], "verification": v["number"], "manifest": v["manifest_hash"], **{k: c[k] for k in ("id", "adapter", "result", "reason")}}


def _record(store, run, v, c) -> dict | None:
    """What is kept of the result of a check, if all that belongs to it is there as it was, and says what the ledger says."""
    first, *more = c["evidence"] or [None]
    try:
        said = strictjson.loads(_there(store, run, first).decode())
        good = registry._same_json({k: said[k] for k in (*_about(run, v, c), "pictures")}, {**_about(run, v, c), "pictures": more}) and (first["kind"], first["commit"]) == ("result", v["manifest"]["head_sha"])
        return said if good and all(_there(store, run, e) is not None for e in more) else None
    except worktrees.Unavailable:
        raise
    except (LookupError, TypeError, ValueError, AttributeError):
        return None


def whole(store, run, v) -> bool:
    """Whether all that a verification kept is there. It is read each time that somebody goes by it."""
    return all(_record(store, run, v, c) for c in v["end"]["checks"])


# ------------------------------------------------------------------------------------------ what comes next
def stage(h, run, made, proof, env) -> tuple[str, str, int | None, str | None]:
    """checkpoints.stage(), and what the verifications of exactly this work add to it."""
    found = checkpoints.stage(h, run, made, proof)
    if found[1] != "verify":
        return found
    try:
        plan = manifest(h, run, proof, _host(env))
    except (NotSetUp, executables.ProgramError):
        return found
    return _following(h, run, made, plan)


def holding(h, run, proof, env) -> dict | None:
    """The verification that makes stage() say `review`: the last one of exactly what is there now, which need not be the last one of all."""
    try:
        now = policy.digest(manifest(h, run, proof, _host(env)))
    except (NotSetUp, executables.ProgramError):
        return None
    last = next((v for v in reversed(of(h.store.db, run["run_id"])) if v["manifest_hash"] == now), None)
    return last if last and last["end"]["status"] == "pass" and whole(h.store, run, last) else None


def _following(h, run, made, plan) -> tuple[str, str, int | None, str | None]:
    """What comes next of implemented work with this manifest, as stage() says it: whether a verification holds, whether another one could say more, or whether a person has to look."""
    same = [v for v in of(h.store.db, run["run_id"]) if v["manifest_hash"] == policy.digest(plan)]
    if not same:
        return "IMPLEMENTED", "verify", None, plan["checkpoint_id"]
    last, ck = same[-1], plan["checkpoint_id"]
    status, reason, passed = last["end"]["status"], last["end"]["reason"], last["end"]["status"] == "pass"
    if passed and whole(h.store, run, last):
        return "VERIFYING", "review", None, checkpoints.passed(h.store, run, made, "VERIFIED", last["number"])
    phase = "IMPLEMENTED" if passed or last["manifest"]["head_sha"] is None else "VERIFYING"  # evidence that is not there any more has to be made again
    over = status == "fail" or reason == LOOSE or any(v["end"]["status"] == "fail" for v in same) or len(same) >= h.store.get(h.project_id)["limits"]["max_attempts"]  # nobody asks until the answer is another one
    return phase, "person" if over else "verify", None, ck


# ------------------------------------------------------------------------------------------ one check
_WHY = {**{why: said for why, (_, said) in attempts._ENDS.items()}, "not-started": "the directory that it starts in is not there", "gone": GONE, "replaced": MOVED}
REASONS = checks.REASONS | set(_WHY.values())


def _session(h, run, v, files, c, commit, until, host, env) -> tuple[dict, dict]:
    """(how one run of a check ended, {name: bytes} of the files that its adapter reads). In a copy that nobody used before, under the supervisor and its limits, and with nothing left of it afterwards."""
    (its, wrapper), run_id, began = host, run["run_id"], ids.now()
    said = {"commit": commit, "started_at": began, "why": "not-started", "exit": None, "duration_ms": None, "stopped": None, "printed": None}
    if until <= time.monotonic():
        return {**said, "why": "timed-out"}, {}
    attempts._space(h, its)
    copied = worktrees.copy(h, run, commit, env)
    h.beat(run_id)  # that took its time
    with contextlib.ExitStack() as held:
        evidence, plan = held.enter_context(worktrees._held(copied / "evidence")), v["manifest"]  # whatever gets its name later is not it
        try:
            where = _inside(copied / "copy", c["cwd"])
        except OSError:
            worktrees.discard(copied)
            return said, {}
        held.callback(os.close, where)
        same = _programs(plan["checks"], host) == {k: plan[k] for k in ("programs", "wrapper")}  # another check could have put something else there
        attempts._as_claimed(h, h.at_work(run_id))
        left = min(c["timeout_s"], until - time.monotonic())  # after all that takes time
        if not same or left <= 0:
            worktrees.discard(copied)
            return {**said, "why": "timed-out" if same else "replaced"}, {}
        with contextlib.suppress(FileNotFoundError):  # of the one before it: if this one is killed, that is not how it ended
            os.unlink(f"{files}.end")
        mark = attempts._mark(run_id, files.name)
        supervisor.write(f"{files}.processes", supervisor.nobody(mark))
        name, *rest = c["argv"]
        attempts._supervise(h, run_id, {"files": str(files), "mark": mark, "argv": [*wrapper, its.programs[name], *(a.replace("{evidence}", str(copied / "evidence")) for a in rest)],
                                        "env": its.env, "where": where, "prompt": "", "reads": None, "timeout_s": left, **attempts._limits()})
        h.quiet(run_id)
        said["why"] = "gone"
        if end := attempts._told(files):
            said |= {k: end[k] for k in ("why", "exit", "duration_ms", "stopped", "printed")}
        got = {n: data for n in checks.ADAPTERS[c["adapter"]].reads if (data := _taken(evidence, n, MOST)) is not None}
    worktrees.discard(copied)
    return said, got


def _check(h, run, v, files, c, until, host, env) -> dict:
    """What one check says, with its evidence. The raw report is not kept, only how long it is and its digest: there can be anything in it. A picture is, if it is one."""
    adapter, plan, ran, got = checks.ADAPTERS[c["adapter"]], v["manifest"], [], {}
    for at in adapter.at:
        said, its = _session(h, run, v, files, c, plan["base_sha"] if at == "base" else plan["head_sha"], until, host, env)
        ran.append(said)
        got |= its if len(adapter.at) == 1 else {f"{'before' if at == 'base' else 'after'}.png": data for data in its.values()}
    ends = [s["exit"] if s["why"] == "exited" else None for s in ran]
    result, facts, reason = adapter.judge(None if None in ends else next((n for n in ends if n), 0), got)
    why = next((s["why"] for s in ran if s["why"] != "exited"), None)
    out = {"id": c["id"], "adapter": c["adapter"], "result": result, "reason": _WHY.get(why, reason)}
    pictures = [_keep(h.store, run, n.removesuffix(".png"), s["commit"], got[n]) for n, s in zip(("before.png", "after.png"), ran) if result == checks.PASS and n in got]
    record = {**_about(run, v, out), "facts": facts, "sessions": ran, "read": {n: {"sha256": _named(data), "bytes": len(data)} for n, data in sorted(got.items())}, "pictures": pictures}
    return {**out, "evidence": [_keep(h.store, run, "result", plan["head_sha"], strictjson.dumps(record).encode()), *pictures]}


# ------------------------------------------------------------------------------------------ a verification
def verify(h, run_id, number, env) -> tuple[str, dict]:
    """("ended", the verification), or ("unchanged", the verification) when this number was made before, whatever it said. Waits until it is over.

    Only of what resume() says is to be verified. The approvals of the claim are asked for right before it: to run what a worker wrote is an effect.
    """
    from . import resume
    h.run(run_id)  # of this project
    settle(h, run_id)
    made = of(h.store.db, run_id)
    if 0 < number <= len(made):
        return "unchanged", made[number - 1]
    if number != len(made) + 1:
        raise ValueError(f"the next verification of {run_id} is number {len(made) + 1}")

    def refuse(following):
        if following != "verify":
            raise registry.Conflict(f"what comes next of {run_id} is {following or 'nothing'}, and not to verify it")
    host = _host(env)
    refuse(resume.resume(h, run_id, env)["next"])
    files = attempts._place(h, run_id)
    for d in (files.parent.parent, files.parent, files, files / "evidence"):
        statefiles.directory(d)
    files = files / f"verification-{number}-{os.urandom(8).hex()}"  # what a person confirms of one is never said of another
    attempts._space(h, host[0])
    attempts._room(h, run_id, env)
    commit = checkpoints.going_on(h, run_id, env)
    run = h.run(run_id)
    proof = checkpoints.observed(h, run, env)
    before, plan = attempts.of(h.store.db, run_id), manifest(h, run, proof, host)
    refuse(_following(h, run, before, plan)[1] if plan["checkpoint_id"] else "implement")
    supervisor.write(f"{files}.processes", supervisor.nobody(attempts._mark(run_id, files.name)))  # before it is recorded: when that is there and this is not, somebody took it away
    with h.as_found():
        h.at_work(run_id)
        attempts._as_claimed(h, run)
        h.store.db.execute("INSERT INTO verifications VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, number, h.project_id, files.name, policy.digest(plan), strictjson.dumps(plan), commit, ids.now()))
        if plan["head_sha"]:
            journal.moved(h.store, run, "VERIFYING", f"verification {number} began", f"verification-{number}")
    v, until = of(h.store.db, run_id)[-1], time.monotonic() + h.store.get(h.project_id)["limits"]["task_timeout_s"]
    try:
        done = [_check(h, run, v, files, c, until, host, env) for c in plan["checks"]]
        done = [c if c["result"] == checks.FAIL or _record(h.store, run, v, c) else {**c, "result": checks.UNKNOWN, "reason": MOVED, "evidence": []} for c in done]  # another check could have taken it away
        now = checkpoints.observed(h, run, env)
        same = policy.digest(manifest(h, run, now, _host(env))) == v["manifest_hash"]
        _end(h, run_id, v, done, LOOSE if plan["head_sha"] is None else "" if same else MOVED, now)
    finally:
        settle(h, run_id)
    return "ended", of(h.store.db, run_id)[-1]


def _end(h, run_id, v, done, reason, proof=None):
    """Write down how a verification ended, what the Journal says of it, and its checkpoint if it passed: all of it, or nothing."""
    plan, number = v["manifest"], v["number"]
    matrix, status = _says(plan, done, reason)
    with h._tx():
        run = h.run(run_id)
        h.store.db.execute("INSERT INTO verification_ends VALUES (NULL, ?, ?, ?, ?, ?)", (run_id, number, status, strictjson.dumps({"reason": reason, "checks": done}), ids.now()))
        count = collections.Counter(m["result"] for m in matrix.values())
        journal.append(h.store, "gate.decision", {"gate": "verification", "mode": "shadow" if plan["head_sha"] else "diagnosis", "number": number, "status": status, "manifest": v["manifest_hash"],
                                                  "passed": count[checks.PASS], "failed": count[checks.FAIL], "unknown": count[checks.UNKNOWN], "skipped": count[checks.SKIPPED]}, h.project_id, f"verification-{number}", run)
        if status == "pass":
            run = h.at_work(run_id)
            if _configuration(h)[0] != plan["configuration"]:
                raise registry.RegistryError("the configuration was changed while the verification was written down")
            ran = [{"command": f"check {c['id']}", "exit_code": s["exit"], "started_at": s["started_at"], "duration_ms": s["duration_ms"], "evidence_sha256": c["evidence"][0]["sha256"]} for c in done for s in _record(h.store, run, v, c)["sessions"]]
            checkpoints.write(h, run, attempts.of(h.store.db, run_id), "VERIFIED", number, "VERIFYING", proof, ran)


def _failed(store, run, v) -> dict:
    """{id: what it said} of the checks of a verification that had failed before it was interrupted. That was kept as soon as it was known, so nobody has to be there any more who saw it."""
    out = {}
    try:
        with _evidence(store, run) as where:
            kept = [(n, data) for n in sorted(os.listdir(where)) if (data := _taken(where, n, 1 << 16)) is not None]  # a result is short
    except FileNotFoundError:
        return out
    for n, data in kept:
        with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):
            said = strictjson.loads(data.decode())
            c = {**{k: said[k] for k in ("id", "adapter", "result", "reason")}, "evidence": [{"kind": "result", "commit": v["manifest"]["head_sha"], "sha256": f"sha256:{n}", "bytes": len(data)}]}
            if c["result"] == checks.FAIL and _record(store, run, v, c):
                out[c["id"]] = c
    return out


def settle(h, run_id):
    """Write down that the last verification of a run ended before all of it was done, if it has no end: whoever made it is gone, or failed. Then it has no answer, but if one of its checks had failed: that is one,
    whatever happened afterwards. Refused until it is proved, or confirmed, that nothing is left of what it started."""
    made = of(h.store.db, run_id)
    if not made or made[-1]["end"]:
        return
    h.quiet(run_id)
    run = h.run(run_id)
    worktrees.discard_all(h, run)
    failed = _failed(h.store, run, made[-1])
    _end(h, run_id, made[-1], [failed.get(c["id"]) or {"id": c["id"], "adapter": c["adapter"], "result": checks.UNKNOWN, "reason": GONE, "evidence": []} for c in made[-1]["manifest"]["checks"]], GONE)
