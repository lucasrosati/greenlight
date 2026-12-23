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
import re
import subprocess
import tempfile

from greenlight_core import bootstrap, policy, strictjson

NAMESPACE = "greenlight-approval"
ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
KEEPS_HISTORY = {"non_fast_forward", "deletion"}
_COMMON = {"kind": str, "format": int, "ledger": str, "project_id": str, "sequence": int, "previous": (str, type(None)), "approver": int, "signed_at": str}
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
    """A branch on GitHub: a clone of it, the commit GitHub gives for it now, what GitHub shows of its protection, the
    node id of its repository, and commits of it that were seen before."""
    repo: pathlib.Path
    head: str | None
    protection: dict | None
    node_id: str
    seen: tuple = ()


@dataclasses.dataclass(frozen=True)
class Host:
    accepted: dict  # approver -> public keys
    removed: dict  # the same, of keys that were accepted once; a key never goes back
    spec: dict  # version and revision of the spec of the Greenlight that runs
    highest_spec: dict  # the highest ones this host ever ran with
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


def draft(project, history, status, commit, spec, ledger, sequence, previous, approver, signed_at) -> dict:
    """The record an operator would sign: only facts that Greenlight already stores or prints, and the commit they saw."""
    operation = _in_force(status)
    return {
        "kind": "project-approval", "format": 1, "ledger": ledger, "project_id": project["project_id"], "sequence": sequence, "previous": previous,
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
def _run(argv, **kw):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull}  # the history as it is, not as the clone shows it
    try:
        return subprocess.run(argv, capture_output=True, check=False, env=env, timeout=30, **kw)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unusable(f"{argv[0]} did not run ({type(e).__name__})") from None


def git(repo, *args, ok=(0,)):
    p = _run(["git", "-C", str(repo), *args])
    if p.returncode not in ok:
        raise Unusable(f"git {args[0]} failed")
    return p


def _always_the_same(branch, since) -> bool:
    """Whether every commit that descends from `since` and led to the branch has the artifacts of `since`: the only ones the branch can
    have been at. Not a question of diffs: a merge can take an old file from a branch that never edited it, and another one can put the approved file back."""
    commits = [since, *git(branch.repo, "rev-list", "--ancestry-path", f"{since}..{branch.head}").stdout.decode().split()]
    return len({git(branch.repo, "ls-tree", c, "--", *ARTIFACTS).stdout for c in commits}) == 1  # with the mode: a link is another thing


def _not_only_added(branch, where) -> bool:
    """Whether any commit, compared with each of its parents, did something else than adding files there."""
    # --raw and no --diff-filter: git 2.39 compares nothing here, and says nothing, when it is not asked to print the differences
    changes = git(branch.repo, "log", "--format=", "--root", "--full-history", "--diff-merges=separate", "--no-renames", "--raw", branch.head, "--", where).stdout.splitlines()
    return any(line.split(b"\t")[0].split()[-1] != b"A" for line in changes if line)


def _descends(branch, commit) -> bool:
    return git(branch.repo, "merge-base", "--is-ancestor", commit, branch.head, ok=(0, 1)).returncode == 0


def _keeps_history(branch, what, needed):
    p = branch.protection
    proved = isinstance(p, dict) and isinstance(p.get("rules"), list) and all(isinstance(r, str) for r in p["rules"]) and needed <= set(p["rules"]) and p.get("bypass") == []
    if not proved:
        raise Unusable(f"the {what} is not proved to be protected")
    if branch.head is None:
        raise Unusable(f"GitHub was not asked now about the {what}")
    git(branch.repo, "cat-file", "-e", f"{branch.head}^{{commit}}")
    if git(branch.repo, "rev-parse", "--is-shallow-repository").stdout.strip() != b"false":
        raise Unusable(f"the clone of the {what} does not have the whole history")
    if not all(_descends(branch, commit) for commit in branch.seen):
        raise Unusable(f"the {what} no longer has a commit this host has seen")


def _key(line) -> tuple:
    """A public key without its comment, which is not part of it."""
    return tuple(line.split()[:2])


def _signed_by(data, signature, principal, keys) -> bool:
    """Whether one of these keys of `principal` signed exactly these bytes, as an approval."""
    with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
        signers, sig = pathlib.Path(d, "allowed"), pathlib.Path(d, "sig")
        signers.write_text("".join(f'{principal} namespaces="{NAMESPACE}" {key}\n' for key in keys.get(principal, ())))
        sig.write_bytes(signature)
        return _run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", str(principal), "-n", NAMESPACE, "-s", str(sig)], input=data).returncode == 0


def entries(ledger, project_id, host) -> list[dict]:
    """The entries of a project, oldest first. Anything that cannot be trusted makes the whole ledger unusable, never shorter."""
    _keeps_history(ledger, "ledger", KEEPS_HISTORY | {"pull_request"})
    where = f"projects/{project_id}"
    if _not_only_added(ledger, where):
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
        if (name, e["sequence"], e["previous"], e["project_id"], e["ledger"]) != (f"{i:06d}.json", i, previous, project_id, ledger.node_id):
            raise Unusable(f"{name} does not follow the entry before it")
        out.append(e)
        previous = record_hash(e)
    # only the last one: it names the one before it, and so on
    gone = {_key(key) for keys in host.removed.values() for key in keys}
    accepted = {who: [key for key in keys if _key(key) not in gone] for who, keys in host.accepted.items()}
    if out and not _signed_by(data, signature, out[-1]["approver"], accepted):
        if out[-1]["kind"] == "project-approval" and _signed_by(data, signature, out[-1]["approver"], host.removed):
            raise Ended("it was signed with a key that this host accepts no more")
        raise Unusable("the last entry is not signed by an approver this host accepts")
    return out


# ------------------------------------------------------------------------------------------ the answer
def _still_true(approval, project, history, status, base, host):
    """Raise Ended for anything the approval names that is another thing now, or was in between."""
    if not history:
        raise Unusable("the configuration of the project is not known")
    if {k: history[-1][k] for k in ("effective_config_hash", "policy_hash")} != {k: v for k, v in _config(project, history).items() if k != "revision"}:
        raise Unusable("the record of the project and its configuration history disagree")
    if host.spec != host.highest_spec:
        raise Unusable("this host has already used a newer revision of the spec")
    operation, order = _in_force(status), [o["operation_id"] for o in status["operations"]]
    named = approval["bootstrap"]
    if not {named["operation_id"], named["last_operation_id"]} <= set(order) or not status["pending"] and project["onboarding"]["plan_hash"] != (operation and operation["plan_hash"]):
        raise Unusable("the operations of the project are missing or disagree with its record")
    later = status["operations"][order.index(named["last_operation_id"]) + 1:]
    for what, same in {
        "project": approval["project_id"] == project["project_id"],
        "base branch": approval["base_branch"] == project["base_branch"],
        "repository": approval["repository"] == {k: project["repo"][k] for k in ("node_id", "canonical_remote")},
        "configuration": approval["config"] == _config(project, history),
        "revision of the spec": approval["spec"] == host.spec,
        "bootstrap operation": operation is not None and (named["operation_id"], named["plan_hash"]) == (operation["operation_id"], operation["plan_hash"])
        and not any(o["kind"] == "apply" and o["finished"] for o in later),  # the history keeps what the state forgets
    }.items():
        if not same:
            raise Ended(f"the {what} is not the approved one")
    if base.node_id != project["repo"]["node_id"]:
        raise Unusable("what is known of the base branch is of another repository")
    _keeps_history(base, "base branch", KEEPS_HISTORY)
    since = approval["artifacts"]["commit"]
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", since):  # a name could be of another commit tomorrow
        raise Unusable("the approved commit is not named by its whole hash")
    if not _descends(base, since):
        raise Ended("the approved commit is not in the history of the base branch")
    if not _always_the_same(base, since):
        raise Ended("an approved artifact changed since, even if it changed back")
    planned = {f["path"]: f["after_sha256"] for f in operation["files"]}
    for path in ARTIFACTS:
        blob = git(base.repo, "show", f"{base.head}:{path}").stdout
        if not git(base.repo, "ls-tree", base.head, "--", path).stdout.startswith(b"100") or not approval["artifacts"][path] == planned.get(path) == bootstrap.sha256(blob):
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
        if project["blocked_reasons"] or project["lifecycle"] not in (("READY",) if taking_work else ("REGISTERED", "READY")):
            raise Unusable(f"the project is {project['lifecycle']}")
        return "usable", hashes[-1]
    except (Unusable, OSError) as e:
        return "unusable", str(e)
    except Ended as e:
        return "ended", str(e)


# ------------------------------------------------------------------------------------------ a run
class Run:
    """Work that was claimed under one approval, and what it may still do."""

    def __init__(self, project, history, status, ledger, base, host, verified_now):
        kind, said = answer(project, history, status, ledger, base, host, verified_now, taking_work=True)
        if kind != "usable":
            raise Unusable(said)
        self.approved_hash, self.ledger_commit, self.stopped, self.started = said, ledger.head, False, False

    def may_start(self, effect, project, history, status, ledger, base, host, verified_now) -> bool:
        """Whether an external effect may start now. Closing what is open is always allowed; after one refusal nothing else is.

        A yes counts as started: what comes next is its `effect.intent`, and an intent is reconciled."""
        if effect in CLOSING:
            return effect != "reconcile" or self.started
        ledger = dataclasses.replace(ledger, seen=(*ledger.seen, self.ledger_commit))
        if answer(project, history, status, ledger, base, host, verified_now, taking_work=True) != ("usable", self.approved_hash):
            self.stopped = True
        self.started |= not self.stopped
        return not self.stopped


CLOSING = {"reconcile", "take-back-credential", "release-lease"}
