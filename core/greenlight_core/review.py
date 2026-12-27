"""Whether somebody who did not write the commit of a run finds something in it that has to be settled (C3; spec v1 §7, §9, §12.2; docs/review.md).

It is the opinion of a model, and a gate of its own. It is asked for only when the verification of exactly this commit passed and holds, it reads that and changes nothing in it, and it authorizes nothing.

The reviewer is the provider that the approved configuration names for that, and never the one that implemented the work. It has no tools: it runs in an empty directory, is given a text that the core makes (opinions.asked()), and answers in a fixed form.
So it cannot edit, run or decide anything. What it answers is kept with the evidence, for this user only. In the ledger, the Journal and a checkpoint there are counts, digests and known words.

It is in shadow mode: it says what it found, and what comes next is for a person. No command uses it yet, and no host has a reviewer (providers.reviewers()).
"""
from __future__ import annotations

import contextlib
import os
import pathlib

from . import attempts, checkpoints, executables, ids, journal, leases, opinions, policy, providers, registry, skills, statefiles, strictjson, supervisor, verification, worktrees

SKILLS = pathlib.Path(__file__).resolve().parents[2] / "skills"
NO_ANSWER, SILENT = "what it printed is not an answer", "it had a budget, and does not say what it used"
_ENTRY = {"kind": str, "commit": str, "sha256": str, "bytes": int}
_END = {"reason": str, "said": (str, type(None)), "alarm": bool, "found": dict.fromkeys(opinions.SEVERITIES, int), "usage": dict, "turns": (int, type(None)), "exit": (int, type(None)), "duration_ms": (int, type(None)), "stopped": (int, type(None)),
        "printed": (dict, type(None)), "over": [str], "evidence": _ENTRY}
REASONS = opinions.REASONS | providers.REASONS | {said for _, said in attempts._ENDS.values()} | {"it ended with an error", "it used more than it was allowed", verification.GONE, verification.MOVED, worktrees.LARGE, worktrees.UNSEEN, NO_ANSWER, SILENT}


class NotSetUp(registry.RegistryError):
    """This host cannot have the work of the project reviewed. Nothing was started or recorded."""


# ------------------------------------------------------------------------------------------ what it depends on
def _reviewer(h, made) -> tuple[str, providers.Worker]:
    """(the provider that reviews in this project, what this host gives to it). No other one takes its place, and none reviews what it wrote itself."""
    name = h.store.get(h.project_id)["agents"]["reviewer"]
    if name in {a["provider"] for a in made}:
        raise NotSetUp(f"{name} implemented a part of this work, so it cannot review it")
    if (its := providers.reviewers().get(name)) is None:
        raise NotSetUp(f"this host has no reviewer for {name}, the one of this project; the owner has to set it up (spec §17). No other one is used")
    return name, its


def _skills(h, run) -> skills.Given:
    return skills.of_run(h.store, SKILLS, run, "reviewer", "REVIEWING")


def _subject(plan) -> tuple:
    """Which work it is about, whoever looks at it, with what and from where: what was found in this commit is found, also if another reviewer would not find it."""
    return plan["ticket"], plan["head_sha"]


def manifest(h, run, proof, reviewer, v) -> dict:
    """Everything that the answer depends on, for the work that is there now and the verification that holds for it, `v`. The same facts give the same manifest: it has no time, no number of a process and no path that the core made."""
    (name, its), its_skills = reviewer, _skills(h, run)
    made = attempts.of(h.store.db, run["run_id"])
    return {"kind": "review-manifest", "schema_version": 1, "project_id": h.project_id, "run_id": run["run_id"], "ticket": {"issue": run["issue"], "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}, "project_approval": run["project_approval"], "attempt": made[-1]["number"],
            "base_sha": run["base_commit"], "head_sha": proof.git["head_sha"], "fingerprint": proof.fingerprint,
            "verification": {"number": v["number"], "manifest": v["manifest_hash"], "checkpoint_id": checkpoints.passed(h.store, run, made, "VERIFIED", v["number"])}, "configuration": verification._configuration(h)[0],
            "skills": {"manifest": its_skills.manifest_hash, "sha256": its_skills.data_hash},
            "reviewer": {"provider": name, "program": policy.digest([its.program, verification._digest(executables.given(name, its.program))]), "environment": policy.digest(its.env), "arguments": policy.digest(providers.REVIEWERS[name].argv({"cents": None}, "{form}"))},
            "rules": opinions.RULES}


# ------------------------------------------------------------------------------------------ the ledger
def of(conn, run_id, project_id=None, recorded=None) -> list[dict]:
    """The reviews of a run, oldest first, each with its `manifest`, what it was `asked` and its `end` or None. Only if all of them add up. `project_id`: as for verification.of()."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'reviews'").fetchone():  # a registry from before there were any, for whoever only reads
        return []
    found = conn.execute("SELECT r.*, e.status, e.result_json, e.recorded_at AS ended_at FROM reviews r LEFT JOIN review_ends e USING (run_id, number) WHERE r.run_id = ? ORDER BY r.seq", (run_id,))
    names, out = [c[0] for c in found.description], []
    for row in found.fetchall():
        r = dict(zip(names, row))
        plan, asked, status, result, at = (r.pop(k) for k in ("manifest_json", "asked_json", "status", "result_json", "ended_at"))
        try:
            if recorded is not None and not recorded(run_id, "review", r["number"]):
                status = None  # only the dashboard filters unattributed ends
            r |= {"manifest": (plan := strictjson.loads(plan)), "asked": strictjson.loads(asked), "end": None}
            if project_id not in (None, r["project_id"]) and plan["run_id"] != run_id:
                continue
            good = r["number"] == len(out) + 1 and (not out or out[-1]["end"]) and policy.digest(plan) == r["manifest_hash"] and (plan["run_id"], plan["project_id"], plan["reviewer"]["provider"]) == (run_id, r["project_id"], r["provider"]) and plan["head_sha"] is not None and strictjson.fits(plan["attempt"], int) and strictjson.fits(plan["fingerprint"], str)
            if status is not None:
                end = strictjson.loads(result)
                good = good and strictjson.fits(end, _END) and end["reason"] in REASONS and end["said"] in (None, *opinions.STATUS) and status == _status(end) and min(end["found"].values()) >= 0 and set(end["over"]) <= set(attempts._MEASURES) \
                    and (end["evidence"]["kind"], end["evidence"]["commit"]) == ("review", plan["head_sha"]) and journal.HASH.fullmatch(end["evidence"]["sha256"]) and providers.sound(r["provider"], end["usage"])
                r["end"] = {**end, "status": status, "recorded_at": at}
        except (LookupError, TypeError, ValueError, AttributeError):
            good = False
        if not good:
            raise registry.InconsistentRecord(f"review {len(out) + 1} of {run_id} does not add up")
        out.append(r)
    return out


def _status(end) -> str:
    """What a review amounts to. Whatever kept it from being an answer, it is none; and what it says has to go with what it found."""
    settle = any(end["found"][s] for s in opinions.SETTLE)
    if end["reason"]:
        return "inconclusive"
    if end["said"] not in (opinions.PASS, opinions.FAIL) or settle != (end["said"] == opinions.FAIL) or end["alarm"] != settle:
        raise ValueError("it contradicts itself")
    return opinions.STATUS[end["said"]]


# ------------------------------------------------------------------------------------------ evidence
def _about(run, r) -> dict:
    """Whose it is. It is in what is kept of it, so that what is kept of another review, run or project never passes for it."""
    return {"kind": "review-result", "schema_version": 1, "project_id": run["project_id"], "run_id": run["run_id"], "review": r["number"], "manifest": r["manifest_hash"], "asked": r["asked"]}


def _record(store, run, r) -> dict | None:
    """What is kept of a review, if it is there as it was and says what the ledger says."""
    try:
        kept = strictjson.loads(verification._there(store, run, r["end"]["evidence"]).decode())
        said = {"said": r["end"]["said"], "reason": r["end"]["reason"], "alarm": r["end"]["alarm"]}
        good = registry._same_json({k: v for k, v in kept.items() if k != "findings"}, {**_about(run, r), **said}) and strictjson.fits(kept["findings"], [opinions._FINDING]) and opinions.count(kept["findings"]) == r["end"]["found"]
        return kept if good else None
    except worktrees.Unavailable:
        raise
    except (LookupError, TypeError, ValueError, AttributeError):
        return None


def findings(store, run, r) -> list[dict] | None:
    """What a review found, for whoever may read the evidence of this run. None if what was kept is not what it was. It is a text of a provider: whoever shows it takes it for one."""
    kept = _record(store, run, r)
    return kept and kept["findings"]


# ------------------------------------------------------------------------------------------ what comes next
def stage(h, run, made, proof, env) -> tuple[str, str, int | None, str | None]:
    """verification.stage(), and what the reviews of exactly this work add to it. Without a verification that holds there is nothing to add."""
    found = verification.stage(h, run, made, proof, env)
    if found[1] != "review":
        return found
    plan = None
    with contextlib.suppress(NotSetUp, executables.ProgramError, policy.PolicyError, policy.Unavailable):
        if v := verification.holding(h, run, proof, env):
            plan = manifest(h, run, proof, _reviewer(h, made), v)
    if plan is None:  # nobody could be asked now. What was found is found all the same
        subject = _subject({"ticket": {"issue": run["issue"], "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}, "head_sha": proof.git["head_sha"]})
        return (found[0], "person", *found[2:]) if any(map(_wrong, _same(h, run, subject))) else found
    return _following(h, run, made, plan, found)


def _runs(h, run) -> list[str]:
    """Every run under this approval of the ticket, oldest first: to abandon one and to claim the same again makes nothing undone."""
    return [r for r, in h.store.db.execute("SELECT run_id FROM claims WHERE project_id = ? AND ticket_approval = ? ORDER BY seq", (h.project_id, run["ticket_approval"]))]


def _same(h, run, subject) -> list[dict]:
    """The reviews of this work, in any of these runs."""
    return [r for its in _runs(h, run) for r in of(h.store.db, its) if _subject(r["manifest"]) == subject]


def _wrong(r) -> bool:
    """Whether a review said that something has to be settled, whatever else became of it. Nobody asks until the answer is another one."""
    return bool(r["end"]) and (r["end"]["status"] == "fail" or r["end"]["alarm"])


def _following(h, run, made, plan, found) -> tuple[str, str, int | None, str | None]:
    """What comes next of verified work with this manifest, as stage() says it: whether a review holds, whether another one could say more, or whether a person has to look."""
    every, over = _same(h, run, _subject(plan)), False
    same = [r for r in every if r["manifest"]["base_sha"] == plan["base_sha"]]  # from another base it is another change: what could not be shown or answered there says nothing here
    try:
        _left(h, run, plan["reviewer"]["provider"])
    except (attempts.Exhausted, attempts.Unmeasured):
        over = True
    wrong = any(map(_wrong, every))
    if not same:
        return (found[0], "person", *found[2:]) if over or wrong else found
    last, ck = same[-1], found[3]
    exactly, passed = last["manifest_hash"] == policy.digest(plan), last["end"]["status"] == "pass"  # which run it is of is in the manifest too
    there = exactly and (not passed or _record(h.store, run, last) is not None)  # evidence that is not there any more has to be made again
    if there and passed and not wrong:
        return "REVIEWING", "person", None, checkpoints.passed(h.store, run, made, "REVIEWED", last["number"])
    over = over or wrong or last["end"]["reason"] in (worktrees.LARGE, worktrees.UNSEEN) or len(same) >= h.store.get(h.project_id)["limits"]["max_attempts"]
    return "REVIEWING" if there else "VERIFYING", "person" if over else "review", None, ck


def _left(h, run, provider) -> dict:
    """What the next review may use: the budget of its provider is for all that it does under this approval of the ticket."""
    return attempts.left(h.store.get(h.project_id)["limits"], provider, run["run_id"], [s for its in _runs(h, run) for s in (*attempts.of(h.store.db, its), *(r for r in of(h.store.db, its) if r["asked"]["text"]))])  # where nobody was asked, nothing was used


# ------------------------------------------------------------------------------------------ a review
def review(h, run_id, number, ticket, env) -> tuple[str, dict]:
    """("ended", the review), or ("unchanged", the review) when this number was made before, whatever it said. Waits until it is over.

    `ticket` is {title, body} as GitHub gives them: the text that was approved, or it is refused. The caller says which review it is, counting from 1.
    """
    from . import resume
    h.run(run_id)  # of this project
    settle(h, run_id)
    made = of(h.store.db, run_id)
    if 0 < number <= len(made):
        return "unchanged", made[number - 1]
    if number != len(made) + 1:
        raise ValueError(f"the next review of {run_id} is number {len(made) + 1}")

    def refuse(following):
        if following != "review":
            raise registry.Conflict(f"what comes next of {run_id} is {following or 'nothing'}, and not to review it")
    run = h.run(run_id)
    if not strictjson.fits(ticket, {"title": str, "body": str}) or policy.digest(ticket) != run["spec_hash"]:
        raise registry.Conflict("this is not the text of the ticket that was approved")
    provider, its = reviewer = _reviewer(h, attempts.of(h.store.db, run_id))
    limits = _left(h, run, provider)
    refuse(resume.resume(h, run_id, env)["next"])
    files = attempts._place(h, run_id)
    for d in (files.parent.parent, files.parent, files, files / "evidence"):
        statefiles.directory(d)
    files = files / f"review-{number}-{os.urandom(8).hex()}"  # what a person confirms of one is never said of another
    attempts._space(h, its)
    attempts._room(h, run_id, env)
    head = checkpoints.observed(h, run, env).git["head_sha"]
    proof = checkpoints.observed(h, run, env)
    v = verification.holding(h, run, proof, env)
    if head is None or v is None:
        raise worktrees.Unavailable("its work or its verification was changed while it was looked at: ask again")
    change, names, unshown = worktrees.change(h, run, run["base_commit"], head, env, opinions.ASKED)
    h.beat(run_id)  # that took its time
    text = receipt = None
    if change is not None:
        text, receipt = opinions.asked(_skills(h, run).data, policy.digest(first := manifest(h, run, proof, reviewer, v)), ticket, run["issue"], run["base_commit"], head, v["end"]["matrix"], change.decode("utf-8", "backslashreplace"))
        if len(text.encode()) > opinions.ASKED:
            text, unshown = None, worktrees.LARGE
    asked = {what: None if data is None else {"sha256": verification._named(data), "bytes": len(data)} for what, data in (("change", change), ("text", None if text is None else text.encode()))}
    with contextlib.ExitStack() as held:
        new, begun = worktrees.aside(h, run), []
        held.callback(lambda: begun or worktrees.discard(new))  # once somebody could be in it, only settle() deletes it: when it is proved that nobody is
        empty, form = new / "empty", new / "form.json"
        statefiles.directory(empty)
        form.write_text(strictjson.dumps(opinions.form()), encoding="utf-8")
        where = held.enter_context(worktrees._held(empty))
        commit = checkpoints.going_on(h, run_id, env)  # right before it: a session is an effect
        run, before = h.run(run_id), attempts.of(h.store.db, run_id)
        proof = checkpoints.observed(h, run, env)
        found = verification.stage(h, run, before, proof, env)  # that took its time, and all of it has to be so still
        refuse(found[1])
        now = verification.holding(h, run, proof, env)
        if proof.git["head_sha"] != head or now is None or now["number"] != v["number"]:
            raise worktrees.Unavailable("its work or its verification was changed while it was looked at: ask again")
        plan = manifest(h, run, proof, reviewer, v)
        if text and plan != first:
            raise worktrees.Unavailable("something that a review depends on was changed while it was made: ask again")
        refuse(_following(h, run, before, plan, found)[1])
        attempts._space(h, its)
        mark = attempts._mark(run_id, files.name)
        supervisor.write(f"{files}.processes", supervisor.nobody(mark))  # before it is recorded: when that is there and this is not, somebody took it away
        with h.as_found():
            h.at_work(run_id)
            attempts._as_claimed(h, run)
            h.store.db.execute("INSERT INTO reviews VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (run_id, number, h.project_id, files.name, provider, policy.digest(plan), strictjson.dumps(plan), strictjson.dumps(asked), commit, *limits.values(), ids.now()))
            journal.moved(h.store, run, "REVIEWING", f"review {number} began", f"review-{number}")
        begun.append(True)
        r = of(h.store.db, run_id)[-1]
        try:
            if text is None:
                _end(h, run, r, {**_nothing(provider), "reason": unshown}, [])
            else:
                attempts._supervise(h, run_id, {"files": str(files), "mark": mark, "argv": [executables.given(provider, its.program), *providers.REVIEWERS[provider].argv(limits, str(form))], "env": its.env, "where": where, "prompt": text, "reads": provider,
                                                "review": {"receipt": receipt, "names": [n for n in names if strictjson._is_unicode(n)]}, "timeout_s": limits["timeout_s"], **attempts._limits()})
                h.quiet(run_id)
                end, its_findings = _judged(r, attempts._told(files))
                if not end["reason"] and end["said"] == opinions.PASS:
                    proof = checkpoints.observed(h, run, env)
                    if os.listdir(where):
                        end["reason"] = "it did something else than answer"
                    elif (now := verification.holding(h, run, proof, env)) is None or policy.digest(manifest(h, run, proof, _reviewer(h, before), now)) != r["manifest_hash"]:
                        end["reason"] = verification.MOVED
                _end(h, run, r, end, its_findings, proof)
        finally:
            settle(h, run_id)
    return "ended", of(h.store.db, run_id)[-1]


def _nothing(provider) -> dict:
    """The end of a review that nobody knows anything of."""
    return {"reason": verification.GONE, "said": None, "alarm": False, "usage": providers.usage(provider), "turns": None, "exit": None, "duration_ms": None, "stopped": None, "printed": None, "over": []}


def _judged(r, end) -> tuple[dict, list]:
    """(what is to be written down of a review, what it found) by what its supervisor saw. Only an answer that is whole, and was given within all limits, is one. What it says is wrong is known also if it is none."""
    out, said, opinion = _nothing(r["provider"]), None, None
    if end is None:
        return out, []
    with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):
        its = dict(end["said"])
        opinion = opinions.told(its.pop("opinion"))  # it can be there also when nothing else can be read
        said = providers.told(r["provider"], its)
    used = said.usage if said else providers.usage(r["provider"])
    counts = {m: count(used) for m, count in attempts._MEASURES.items() if r[m] is not None}
    over = [m for m, n in counts.items() if n is not None and n > r[m]]
    if end["why"] != "exited":
        reason = attempts._ENDS[end["why"]][1]
    elif said is None:
        reason = NO_ANSWER
    elif said.outcome != "done":
        reason = said.reason or "it says that it failed"
    elif end["exit"] != 0:
        reason = "it ended with an error"
    else:
        reason = "it used more than it was allowed" if over else SILENT if None in counts.values() else opinion["reason"]
    kept = opinion["findings"] if opinion else []
    return {**out, "reason": reason, "said": opinion and opinion["verdict"], "alarm": bool(opinion and opinion["alarm"]), "usage": used, "turns": said and said.turns, **{k: end[k] for k in ("exit", "duration_ms", "stopped", "printed")}, "over": over}, kept


def _end(h, run, r, end, its_findings, proof=None):
    """Write down how a review ended, what the Journal says of it, and its checkpoint if it passed: all of it, or nothing. Only then is it forgotten what the supervisor wrote."""
    run_id, number, plan = run["run_id"], r["number"], r["manifest"]
    evidence = verification._keep(h.store, run, "review", plan["head_sha"], strictjson.dumps({**_about(run, r), **{k: end[k] for k in ("said", "reason", "alarm")}, "findings": its_findings}).encode())
    end = {**end, "found": opinions.count(its_findings), "evidence": evidence}
    status = _status(end)
    with h._tx():
        run = h.run(run_id)
        h.store.db.execute("INSERT INTO review_ends VALUES (NULL, ?, ?, ?, ?, ?)", (run_id, number, status, strictjson.dumps(end), ids.now()))
        journal.append(h.store, "usage.observed", {"review": number, "status": status, "duration_ms": end["duration_ms"], **end["usage"]}, h.project_id, f"review-{number}", run)
        journal.append(h.store, "gate.decision", {"gate": "review", "mode": "shadow", "number": number, "status": status, "manifest": r["manifest_hash"], **end["found"]}, h.project_id, f"review-{number}", run)
        if status == "pass":
            run, v = h.at_work(run_id), verification.of(h.store.db, run_id)[plan["verification"]["number"] - 1]
            if verification._configuration(h)[0] != plan["configuration"] or v["manifest_hash"] != plan["verification"]["manifest"] or not verification.whole(h.store, run, v):
                raise registry.RegistryError("the configuration or the verification was changed while the review was written down")
            ran = [{"command": f"review by {r['provider']}", "exit_code": end["exit"], "started_at": r["started_at"], "duration_ms": end["duration_ms"], "evidence_sha256": evidence["sha256"]}]
            checkpoints.write(h, run, attempts.of(h.store.db, run_id), "REVIEWED", number, "REVIEWING", proof, ran, end["usage"], r["ledger_commit"])
    _forget(h, run_id, r)


def _forget(h, run_id, r):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(attempts._place(h, run_id) / f"{r['session']}.end")


def settle(h, run_id):
    """Write down how the last review of a run ended, if it has no end: whoever made it is gone, or failed. What the supervisor saw is still there. That something is wrong is not lost, and that nothing is does not count: nobody looked whether
    all that it depends on was still so. Refused until it is proved, or confirmed, that nothing is left of what it started."""
    made, run = of(h.store.db, run_id), h.run(run_id)
    if not made or made[-1]["end"]:
        for r in made[-1:]:
            _forget(h, run_id, r)
        if worktrees.left(h, run):  # of somebody who is gone, before there was a review or after its end
            with contextlib.suppress(leases.Alive):
                h.quiet(run_id)
                worktrees.discard_all(h, run)
        return
    h.quiet(run_id)
    r = made[-1]
    worktrees.discard_all(h, run)
    end, its_findings = _judged(r, attempts._told(attempts._place(h, run_id) / r["session"]))
    if not end["reason"] and end["said"] == opinions.PASS:
        end["reason"] = verification.GONE
    _end(h, run, r, end, its_findings)
