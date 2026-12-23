"""The rules of ADR-0007 as a small program, to check them against synthetic evidence. NOT part of Greenlight.

Nothing in core/ imports this, and no command reads, writes or uses an approval. It answers one question, without
changing anything: with this evidence, could this approval be used now, and if not, is it over for good? What B1
implements has to give the same answers for the cases of test_approval_model.py.

Everything is passed in: the project as `projects show`, `config history` and `bootstrap status` print it; two branches,
the one of the approvals and the base branch of the project; and what the host knows. Nothing is looked up.
"""
import dataclasses
import os
import pathlib
import subprocess
import tempfile

from greenlight_core import bootstrap, policy, strictjson

NAMESPACE = "greenlight-approval"
ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
KEEPS_HISTORY = {"non_fast_forward", "deletion"}
_COMMON = {"kind": str, "format": int, "project_id": str, "sequence": int, "previous": (str, type(None)), "approver": int, "signed_at": str}
FIELDS = {
    "project-approval": {**_COMMON, "base_branch": str, "repository": dict, "bootstrap": dict, "config": dict, "artifacts": dict, "spec": dict},
    "project-revocation": {**_COMMON, "reason": str},
}
NESTED = {
    "repository": {"node_id": str, "canonical_remote": str}, "bootstrap": {"operation_id": str, "plan_hash": str, "last_operation_id": str},
    "config": {"revision": int, "effective_config_hash": str, "policy_hash": str}, "artifacts": {"commit": str, **dict.fromkeys(ARTIFACTS, str)},
    "spec": {"version": int, "revision": int},
}


class Unusable(Exception):
    """This cannot be used now, or nobody can tell. It says nothing about later."""


class Ended(Exception):
    """This approval is over, whatever happens later."""


@dataclasses.dataclass(frozen=True)
class Branch:
    """A branch on GitHub: a clone of it, the commit GitHub gives for it now, what GitHub shows of its protection, and
    the last commit of it that this host has seen."""
    repo: pathlib.Path
    head: str | None
    protection: dict | None
    seen: str | None = None


@dataclasses.dataclass(frozen=True)
class Host:
    accepted: dict  # approver -> public keys
    removed: dict  # the same, of keys that were accepted once; a key never goes back
    spec: dict  # the highest version and revision of the spec this host ever ran with
    isolated: bool | None  # whether workers are proved to be kept from the keys, the ledger and this very list
    ended: frozenset = frozenset()  # hashes of approvals this host has recorded as over


# ------------------------------------------------------------------------------------------ the record
def canonical(record) -> bytes:
    return strictjson.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def record_hash(record) -> str:
    """What `config.approved_hash` will hold."""
    return policy.digest(record)


def _typed(x, fields) -> bool:
    return isinstance(x, dict) and set(x) == set(fields) and all(isinstance(x[k], t) and not isinstance(x[k], bool) for k, t in fields.items())


def well_formed(e) -> bool:
    fields = FIELDS.get(e.get("kind")) if isinstance(e, dict) and isinstance(e.get("kind"), str) else None
    return fields is not None and _typed(e, fields) and all(_typed(e[k], v) for k, v in NESTED.items() if k in fields) and e["format"] == 1


def draft(project, history, status, commit, spec, sequence, previous, approver, signed_at) -> dict:
    """The record an operator would sign: only facts that Greenlight already stores or prints, and the commit they saw."""
    operation = _in_force(status)
    return {
        "kind": "project-approval", "format": 1, "project_id": project["project_id"], "sequence": sequence, "previous": previous,
        "approver": approver, "signed_at": signed_at, "base_branch": project["base_branch"], "spec": spec,
        "repository": {k: project["repo"][k] for k in ("node_id", "canonical_remote")},
        "bootstrap": {"operation_id": operation["operation_id"], "plan_hash": operation["plan_hash"], "last_operation_id": status["operations"][-1]["operation_id"]},
        "config": _config(project, history), "artifacts": {"commit": commit, **{f["path"]: f["after_sha256"] for f in operation["files"]}},
    }


def _in_force(status) -> dict | None:
    undone = {o["undoes"] for o in status["operations"]}  # a rollback that started has only one way out
    return next((o for o in reversed(status["operations"]) if o["kind"] == "apply" and o["finished"] and o["operation_id"] not in undone), None)


def _config(project, history) -> dict:
    return {"revision": history[-1]["revision"], "effective_config_hash": project["config"]["effective_config_hash"], "policy_hash": project["policy"]["policy_hash"]}


# ------------------------------------------------------------------------------------------ the two branches
def git(repo, *args, ok=(0,)):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False, env=env)
    if p.returncode not in ok:
        raise Unusable(f"git {args[0]} failed")
    return p


def _changes(branch, since, *what) -> bool:
    """Whether a commit of the branch itself did that; what a merged branch did and undid on its own does not count."""
    revisions = f"{since}..{branch.head}" if since else branch.head
    return bool(git(branch.repo, "log", "--format=%H", "--first-parent", "-m", "--no-renames", revisions, *what).stdout.strip())


def _descends(branch, commit) -> bool:
    return git(branch.repo, "merge-base", "--is-ancestor", commit, branch.head, ok=(0, 1)).returncode == 0


def _keeps_history(branch, what, needed):
    p = branch.protection
    proved = isinstance(p, dict) and isinstance(p.get("rules"), list) and needed <= set(p["rules"]) and p.get("bypass") == []
    if not proved:
        raise Unusable(f"the {what} is not proved to be protected")
    if branch.head is None:
        raise Unusable(f"GitHub was not asked now about the {what}")
    git(branch.repo, "cat-file", "-e", f"{branch.head}^{{commit}}")
    if branch.seen and not _descends(branch, branch.seen):
        raise Unusable(f"the {what} no longer has a commit this host has seen")


def _signed_by(data, signature, principal, keys) -> bool:
    """Whether one of these keys of `principal` signed exactly these bytes, as an approval."""
    with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
        signers, sig = pathlib.Path(d, "allowed"), pathlib.Path(d, "sig")
        signers.write_text("".join(f'{principal} namespaces="{NAMESPACE}" {key}\n' for key in keys.get(principal, ())))
        sig.write_bytes(signature)
        return subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", str(principal), "-n", NAMESPACE, "-s", str(sig)],
                              input=data, capture_output=True, check=False).returncode == 0


def entries(ledger, project_id, host) -> list[dict]:
    """The entries of a project, oldest first. Anything that cannot be trusted makes the whole ledger unusable, never shorter."""
    _keeps_history(ledger, "ledger", KEEPS_HISTORY | {"pull_request"})
    where = f"projects/{project_id}"
    if _changes(ledger, None, "--diff-filter=a", "--", where):  # anything but an addition, ever
        raise Unusable("an entry of the ledger was changed or deleted once")
    listed = git(ledger.repo, "ls-tree", "--name-only", f"{ledger.head}:{where}", ok=(0, 128)).stdout.decode().split()
    names = sorted(n for n in listed if n.endswith(".json"))
    if sorted(listed) != sorted([*names, *(n + ".sig" for n in names)]):
        raise Unusable("the ledger has files that are not entries with their signature")
    out, previous, data, signature = [], None, b"", b""
    for i, name in enumerate(names, 1):
        data, signature = (git(ledger.repo, "show", f"{ledger.head}:{where}/{n}").stdout for n in (name, name + ".sig"))
        try:
            e = strictjson.loads(data.decode("utf-8"))
            good = well_formed(e) and data == canonical(e)
        except ValueError:
            good = False
        if not good:
            raise Unusable(f"{name} is not a canonical record")
        if (name, e["sequence"], e["previous"], e["project_id"]) != (f"{i:06d}.json", i, previous, project_id):
            raise Unusable(f"{name} does not follow the entry before it")
        out.append(e)
        previous = record_hash(e)
    # only the last one: it names the one before it, and so on
    if out and not _signed_by(data, signature, out[-1]["approver"], host.accepted):
        if _signed_by(data, signature, out[-1]["approver"], host.removed):
            raise Ended("it was signed with a key that this host accepts no more")
        raise Unusable("the last entry is not signed by an approver this host accepts")
    return out


# ------------------------------------------------------------------------------------------ the answer
def _still_true(approval, project, history, status, base, host):
    """Raise Ended for anything the approval names that is another thing now, or was in between."""
    operation, order = _in_force(status), [o["operation_id"] for o in status["operations"]]
    named = approval["bootstrap"]
    later = status["operations"][order.index(named["last_operation_id"]) + 1:] if named["last_operation_id"] in order else None
    for what, same in {
        "project": approval["project_id"] == project["project_id"],
        "base branch": approval["base_branch"] == project["base_branch"],
        "repository": approval["repository"] == {k: project["repo"][k] for k in ("node_id", "canonical_remote")},
        "configuration": bool(history) and approval["config"] == _config(project, history),
        "revision of the spec": approval["spec"] == host.spec,
        "bootstrap operation": operation is not None and later is not None and (named["operation_id"], named["plan_hash"]) == (operation["operation_id"], operation["plan_hash"])
        and not any(o["kind"] == "apply" and o["finished"] for o in later),  # the history keeps what the state forgets
    }.items():
        if not same:
            raise Ended(f"the {what} is not the approved one")
    _keeps_history(base, "base branch", KEEPS_HISTORY)
    since = approval["artifacts"]["commit"]
    if not _descends(base, since):
        raise Ended("the approved commit is not in the history of the base branch")
    if _changes(base, since, "--", *ARTIFACTS):
        raise Ended("an approved artifact changed on the base branch since, even if it changed back")
    planned = {f["path"]: f["after_sha256"] for f in operation["files"]}
    for path in ARTIFACTS:
        if not approval["artifacts"][path] == planned.get(path) == bootstrap.sha256(git(base.repo, "show", f"{base.head}:{path}").stdout):
            raise Ended(f"{path} is not what the approved plan gives")


def answer(project, history, status, ledger, base, host, verified_now, taking_work=False):
    """("usable", hash), ("ended", why) or ("unusable", why) for the approval of a project.

    An operator takes an approval into use on a host; `taking_work` asks about that one, and no other.
    """
    in_use = project["config"]["approved_hash"]
    try:
        if project["repo"]["provisional"]:
            raise Unusable("a provisional identity cannot be approved")
        if host.isolated is not True:
            raise Unusable("workers are not proved to be kept from what approves")
        known = entries(ledger, project["project_id"], host)
        if not known:
            raise Unusable("there is no approval")
        last, hashes = known[-1], [record_hash(e) for e in known]
        if taking_work and in_use not in hashes:
            raise Unusable("no approval of the ledger is in use on this host")
        if last["kind"] == "project-revocation":
            raise Ended("the approval was revoked")
        if taking_work and in_use != hashes[-1]:
            raise Ended("a newer approval replaced the one in use")
        if hashes[-1] in host.ended:
            raise Ended("this host has recorded its end")
        _still_true(last, project, history, status, base, host)
        if status["pending"] or project["onboarding"]["state"] != "verified" or verified_now is not True:
            raise Unusable("the onboarding is not verified now")
        if project["blocked_reasons"] or project["lifecycle"] not in ("REGISTERED", "READY"):
            raise Unusable(f"the project is {project['lifecycle']}")
        return "usable", hashes[-1]
    except Unusable as e:
        return "unusable", str(e)
    except Ended as e:
        return "ended", str(e)


# ------------------------------------------------------------------------------------------ a run
def claim(ledger, *evidence, **more) -> dict | None:
    """What a claim records about its approval; None when there is no claim."""
    kind, said = answer(*evidence[:3], ledger, *evidence[3:], taking_work=True, **more)
    return {"approved_hash": said, "ledger_commit": ledger.head} if kind == "usable" else None


def may_dispatch(claimed, ledger, *evidence, **more) -> bool:
    """Whether the next external effect of a run may start: the approval of its claim, and no other, is usable now."""
    ledger = dataclasses.replace(ledger, seen=ledger.seen or claimed["ledger_commit"])
    return answer(*evidence[:3], ledger, *evidence[3:], taking_work=True, **more) == ("usable", claimed["approved_hash"])
