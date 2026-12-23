"""Whether an approval of a project or of a ticket can be used now (B1; spec v1 §5, §7; ADR-0007, ADR-0008).

This only verifies: it makes no approval, takes none into use, stores nothing and asks nobody. Whatever it judges is given to
it, and Greenlight has nowhere to get a ledger, approvers or a proof of isolation from yet (spec §17).

"ended" is for good, and only said of something that was read. Anything missing, unreadable or unproved is "unusable".
tests/core/approval_model.py is a second program with the rules for projects; its cases ask both, and want one answer.
"""
from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import re
import subprocess
import tempfile

from . import bootstrap, executables, gitio, policy, strictjson

SPEC = {"version": 1, "revision": 5}  # of docs/spec/v1.md: what this Greenlight follows, and what an approval has to name
ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
NAMESPACES = {"project": "greenlight-approval", "ticket": "greenlight-ticket-approval"}
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_KEEPS_HISTORY = {"non_fast_forward", "deletion"}
_LEDGER = _KEEPS_HISTORY | {"pull_request"}


class Unusable(Exception):
    """It cannot be used now. Nothing is said about the approval itself."""


class Ended(Exception):
    """It is over for good. `approval` is the hash of the one that is, when it is not the one that is being judged."""

    def __init__(self, why, approval=None):
        super().__init__(why)
        self.approval = approval


@dataclasses.dataclass(frozen=True)
class Branch:
    """A protected branch in a local clone. `head` and `protection` are what GitHub says now (None: not known)."""
    repo: pathlib.Path
    head: str | None
    protection: dict | None
    node_id: str
    seen: tuple = ()  # commits of it that this host has seen


@dataclasses.dataclass(frozen=True)
class Host:
    """What the operator set on this host, and what the host remembers. `isolated`: workers are proved to be kept from all this."""
    accepted: dict
    removed: dict
    spec: dict
    highest_spec: dict
    isolated: bool | None
    ended: frozenset = frozenset()


# ------------------------------------------------------------------------------------------ the records
_ENTRY = {"kind": str, "format": int, "ledger": str, "project_id": str, "sequence": int, "previous": (str, type(None)), "approver": int, "signed_at": str}
_REPOSITORY, _SPEC, _ISSUE = {"node_id": str, "canonical_remote": str}, {"version": int, "revision": int}, {"number": int, "node_id": str}
SHAPES = {
    "project-approval": {**_ENTRY, "base_branch": str, "repository": _REPOSITORY, "spec": _SPEC,
                         "bootstrap": {"operation_id": str, "plan_hash": str, "last_operation_id": str},
                         "config": {"revision": int, "effective_config_hash": str, "policy_hash": str},
                         "artifacts": {"commit": str, **dict.fromkeys(ARTIFACTS, str)}},
    "project-revocation": {**_ENTRY, "reason": str},
    "ticket-approval": {**_ENTRY, "repository": _REPOSITORY, "spec": _SPEC, "issue": _ISSUE, "specification": {"hash": str, "edits": int, "renames": int},
                        "reopenings": {"count": int, "last": (str, type(None))}, "acceptance_criteria": {"ids": [str], "hash": str}, "depends_on": [int]},
    "ticket-revocation": {**_ENTRY, "issue": _ISSUE, "reason": str},
}


def fits(x, shape) -> bool:
    """Whether a JSON value has exactly this shape: a closed object, a list of one shape, or a type. A bool is no number."""
    if isinstance(shape, dict):
        return isinstance(x, dict) and x.keys() == shape.keys() and all(fits(x[k], s) for k, s in shape.items())
    if isinstance(shape, list):
        return isinstance(x, list) and all(fits(v, shape[0]) for v in x)
    return isinstance(x, shape) and (shape is bool or not isinstance(x, bool))


def canonical(record) -> bytes:
    return strictjson.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


record_hash = policy.digest


def _parsed(data, what) -> dict | None:
    """The entry these bytes are, only if they are its one canonical form."""
    try:
        e = strictjson.loads(data.decode("utf-8"))
        kind = e.get("kind") if isinstance(e, dict) else None
        good = kind in (f"{what}-approval", f"{what}-revocation") and fits(e, SHAPES[kind]) and e["format"] == 1 and canonical(e) == data
    except (TypeError, ValueError):
        return None
    return e if good else None


# ------------------------------------------------------------------------------------------ the two branches
def _proved(branch, what, rules, env):
    """Refuse a branch whose history could be another one than GitHub has, or that GitHub does not protect."""
    p = branch.protection
    if not (isinstance(p, dict) and p.get("bypass") == [] and isinstance(p.get("rules"), list) and fits(p["rules"], [str]) and rules <= set(p["rules"])):
        raise Unusable(f"the {what} is not proved to be protected")
    if branch.head is None:
        raise Unusable(f"GitHub was not asked now about the {what}")
    gitio.read(["cat-file", "-e", f"{branch.head}^{{commit}}"], branch.repo, env)
    if shallow(branch.repo, env):
        raise Unusable(f"the clone of the {what} does not have the whole history")
    if not all(descends(branch.repo, branch.head, c, env) for c in branch.seen):
        raise Unusable(f"the {what} no longer has a commit this host has seen")


def seen(ledger, base, node_id, env) -> dict:
    """{branch: [node_id, commit]} for each of the two that GitHub gives, protects and has whole now, whatever the approvals say. `node_id` is of the project."""
    out = {}
    for what, branch, rules in (("ledger", ledger, _LEDGER), ("base branch", base, _KEEPS_HISTORY)):
        with contextlib.suppress(Unusable, OSError, gitio.GitError, executables.ProgramError):
            _proved(branch, what, rules, env)
            if what == "ledger" or branch.node_id == node_id:
                out[what] = [branch.node_id, branch.head]
    return out


def shallow(repo, env) -> bool:
    """Whether the clone may lack some of the history: then what is not found in it proves nothing."""
    return gitio.read(["rev-parse", "--is-shallow-repository"], repo, env)[1].strip() != b"false"


def descends(repo, head, commit, env) -> bool:
    return gitio.read(["merge-base", "--is-ancestor", commit, head], repo, env, ok=(0, 1))[0] == 0


def _only_added(ledger, where, env) -> bool:
    """Whether every commit, compared with each of its parents, only added files there."""
    commits = gitio.read(["rev-list", ledger.head], ledger.repo, env)[1]
    changes = gitio.read(["diff-tree", "--stdin", "--always", "-r", "-m", "--root", "--raw", "--no-renames", "--", where], ledger.repo, env, commits)[1].splitlines()
    if {line.split()[0] for line in changes if not line.startswith(b":")} != set(commits.split()):  # it says nothing of a commit it cannot read
        raise gitio.GitError("git diff-tree failed")
    return all(line.split(b"\t")[0].endswith(b" A") for line in changes if line.startswith(b":"))


def _artifacts_of(tree, size) -> list[tuple]:
    """(name, mode, object) of the two files in the bytes of a tree object, whose hashes have `size` bytes."""
    found = []
    while tree:
        entry, _, rest = tree.partition(b"\0")
        mode, _, name = entry.partition(b" ")
        if name.decode("utf-8", "surrogateescape") in ARTIFACTS:
            found.append((name, mode, rest[:size]))
        tree = rest[size:]
    return found


def _always_the_same(base, since, env) -> bool:
    """Whether both files are the ones of `since` in every commit the branch can have been at after it."""
    commits = [since, *gitio.read(["rev-list", "--ancestry-path", f"{since}..{base.head}"], base.repo, env)[1].decode().split()]
    first, *later = (_artifacts_of(t, len(since) // 2) for t in gitio.objects([f"{c}^{{tree}}" for c in commits], base.repo, env))
    return all(t == first for t in later)


# ------------------------------------------------------------------------------------------ the ledger
def _key(line) -> tuple:
    return tuple(line.split()[:2])  # without its comment


def _signed_by(data, signature, principal, keys, namespace, env, tmp) -> bool:
    """Whether one of the keys of `principal` signed exactly these bytes, for this purpose."""
    with tempfile.TemporaryDirectory(prefix="greenlight-plan-", dir=tmp) as d:
        allowed, sig = pathlib.Path(d, "allowed"), pathlib.Path(d, "sig")
        allowed.write_text("".join(f'{principal} namespaces="{namespace}" {" ".join(_key(k))}\n' for k in keys.get(principal, ())), encoding="utf-8")
        sig.write_bytes(signature)
        try:
            p = executables.run("ssh-keygen", ["-Y", "verify", "-f", str(allowed), "-I", str(principal), "-n", namespace, "-s", str(sig)], env, input=data,
                                capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            raise Unusable("ssh-keygen did not answer") from None
        return p.returncode == 0


def _entries(ledger, what, where, about, host, env, tmp) -> list[dict]:
    """The chain of one project or ticket, oldest first. What cannot be trusted makes all of it unusable, never shorter.

    `about` is what every entry of it has to say about itself, given the first one.
    """
    _proved(ledger, "ledger", _LEDGER, env)
    if not _only_added(ledger, where, env):
        raise Unusable("an entry of the ledger was changed or deleted once")
    listing = gitio.read(["ls-tree", "-r", "-z", "--full-tree", ledger.head, "--", f"{where}/"], ledger.repo, env)[1].decode("utf-8", "surrogateescape")
    files = {}
    for line in listing.split("\0")[:-1]:
        meta, _, path = line.partition("\t")
        files[path.removeprefix(f"{where}/")] = meta.split()[2]
    names = sorted(n for n in files if n.endswith(".json"))
    if files.keys() != {*names, *(f"{n}.sig" for n in names)}:
        raise Unusable("the ledger has files that are not entries with their signature")
    contents = gitio.objects([files[n + end] for n in names for end in ("", ".sig")], ledger.repo, env)
    chain, previous = [], None
    for i, (name, data) in enumerate(zip(names, contents[::2]), 1):
        e = _parsed(data, what)
        if e is None:
            raise Unusable(f"{name} is not a canonical record")
        if (name, e["sequence"], e["previous"], e["ledger"]) != (f"{i:06d}.json", i, previous, ledger.node_id) or not about(e, chain[0] if chain else e):
            raise Unusable(f"{name} does not follow the entry before it")
        chain.append(e)
        previous = record_hash(e)
    if chain:  # the last one names the one before it, and so on: its signature is for all of them
        last, signed = chain[-1], (contents[-2], contents[-1], chain[-1]["approver"])
        gone = {_key(k) for keys in host.removed.values() for k in keys}
        if not _signed_by(*signed, {who: [k for k in keys if _key(k) not in gone] for who, keys in host.accepted.items()}, NAMESPACES[what], env, tmp):
            if last["kind"].endswith("-approval") and _signed_by(*signed, host.removed, NAMESPACES[what], env, tmp):
                raise Ended("it was signed with a key that this host accepts no more", previous)
            raise Unusable("the last entry is not signed by an approver this host accepts")
    return chain


def _in_force(chain) -> tuple[dict, str]:
    """(the last entry, its hash), only if it approves."""
    if chain[-1]["kind"].endswith("-revocation"):
        raise Ended("the approval was revoked", next((record_hash(e) for e in reversed(chain) if e["kind"].endswith("-approval")), None))
    return chain[-1], record_hash(chain[-1])


def _not_over(h, host):
    if h in host.ended:
        raise Ended("this host has recorded its end")


def _spec_in_use(host):
    if host.spec != host.highest_spec:
        raise Unusable("this host has already used a newer revision of the spec")


def _kept_apart(host):
    if host.isolated is not True:
        raise Unusable("workers are not proved to be kept from what approves")


def _verdict(judge, ended) -> tuple[str, str]:
    judged = []  # the hash of the approval in force, once it is known
    try:
        return "usable", judge(judged)
    except Ended as e:
        ended.update((h, str(e)) for h in ([e.approval] if e.approval else judged))
        return "ended", str(e)
    except (Unusable, OSError, gitio.GitError, executables.ProgramError) as e:
        return "unusable", str(e)


# ------------------------------------------------------------------------------------------ a project
def _applied(operations) -> dict | None:
    """The apply that is in force: the last one that finished and that no rollback, finished or not, is about."""
    undone = {o["undoes"] for o in operations}
    applied = [o for o in operations if o["kind"] == "apply" and o["finished"] and o["operation_id"] not in undone]
    return applied[-1] if applied else None


def _same_project(approval, project, history, status, base, host, env):
    """Raise Ended for anything the approval names that is another thing now, or was in between."""
    if not history:
        raise Unusable("the configuration of the project is not known")
    config = {"revision": history[-1]["revision"], "effective_config_hash": project["config"]["effective_config_hash"], "policy_hash": project["policy"]["policy_hash"]}
    if any(history[-1][k] != v for k, v in config.items()):
        raise Unusable("the record of the project and its configuration history disagree")
    _spec_in_use(host)
    operations, named = status["operations"], approval["bootstrap"]
    order, applied = [o["operation_id"] for o in operations], _applied(operations)
    if not {named["operation_id"], named["last_operation_id"]} <= set(order) or not status["pending"] and project["onboarding"]["plan_hash"] != (applied and applied["plan_hash"]):
        raise Unusable("the operations of the project are missing or disagree with its record")
    since_then = operations[order.index(named["last_operation_id"]) + 1:]
    same_operation = applied is not None and (applied["operation_id"], applied["plan_hash"]) == (named["operation_id"], named["plan_hash"])
    for what, now, then in (
            ("project", project["project_id"], approval["project_id"]),
            ("base branch", project["base_branch"], approval["base_branch"]),
            ("repository", {k: project["repo"][k] for k in _REPOSITORY}, approval["repository"]),
            ("configuration", config, approval["config"]),
            ("revision of the spec", host.spec, approval["spec"]),
            ("bootstrap operation", same_operation and not any(o["kind"] == "apply" and o["finished"] for o in since_then), True)):
        if now != then:
            raise Ended(f"the {what} is not the approved one")
    if base.node_id != project["repo"]["node_id"]:
        raise Unusable("what is known of the base branch is of another repository")
    _proved(base, "base branch", _KEEPS_HISTORY, env)
    since = approval["artifacts"]["commit"]
    if not COMMIT.fullmatch(since):  # a name could be of another commit tomorrow
        raise Unusable("the approved commit is not named by its whole hash")
    if not descends(base.repo, base.head, since, env):
        raise Ended("the approved commit is not in the history of the base branch")
    if not _always_the_same(base, since, env):
        raise Ended("an approved artifact changed since, even if it changed back")
    planned = {f["path"]: f["after_sha256"] for f in applied["files"]}
    there = {name.decode(): (mode, oid.hex()) for name, mode, oid in _artifacts_of(gitio.objects([f"{base.head}^{{tree}}"], base.repo, env)[0], len(since) // 2)}
    for path in ARTIFACTS:
        if path not in there:
            raise gitio.GitError(f"git cat-file failed: there is no {path} in the commit")
        mode, oid = there[path]
        if not mode.startswith(b"100") or not approval["artifacts"][path] == planned.get(path) == bootstrap.sha256(gitio.objects([oid], base.repo, env)[0]):
            raise Ended(f"{path} is not what the approved plan gives")


def project(record, history, status, ledger, base, host, verified_now, taking_work=False, *, env, tmp, ended=None) -> tuple[str, str]:
    """("usable", its hash), ("ended", why) or ("unusable", why) for the approval of a project.

    `history` and `status` are what `config history` and `bootstrap status` print. `taking_work` asks about the approval in use
    on this host (`config.approved_hash`) and no other; without it, whether the one in force could be taken into use.
    `ended` is a dict that gets the hash of the approval that has ended, and why.
    """
    def judge(judged):
        if record["repo"]["provisional"]:
            raise Unusable("a provisional identity cannot be approved")
        _kept_apart(host)
        chain = _entries(ledger, "project", f"projects/{record['project_id']}", lambda e, _: e["project_id"] == record["project_id"], host, env, tmp)
        if not chain:
            raise Unusable("there is no approval")
        in_use = record["config"]["approved_hash"]
        if taking_work and in_use not in map(record_hash, chain):
            raise Unusable("no approval of the ledger is in use on this host")
        last, h = _in_force(chain)
        if taking_work and in_use != h:
            raise Ended("a newer approval replaced the one in use", in_use)
        judged.append(h)
        _not_over(h, host)
        _same_project(last, record, history, status, base, host, env)
        if status["pending"] or record["onboarding"]["state"] != "verified" or verified_now is not True:
            raise Unusable("the onboarding is not verified now")
        if record["blocked_reasons"] or record["lifecycle"] not in (("READY",) if taking_work else ("REGISTERED", "READY")):
            raise Unusable(f"the project is {record['lifecycle']}")
        return h
    return _verdict(judge, {} if ended is None else ended)


# ------------------------------------------------------------------------------------------ a ticket
def ticket(record, facts, ledger, host, *, env, tmp, ended=None) -> tuple[str, str]:
    """The same for the approval of a ticket. `facts` is what intake.facts() read of the Issue now, also when it is no ticket any more;
    None: there is no Issue, or it could not be read."""
    def judge(judged):
        _kept_apart(host)
        if facts is None:
            raise Unusable("the Issue could not be read")
        where = f"tickets/{record['project_id']}/{facts['issue']['number']}"

        def about(e, first):  # nor does an entry about another Issue with this number, such as a revocation, say anything about this one
            return (e["project_id"], e["issue"]["number"]) == (record["project_id"], facts["issue"]["number"]) and e["issue"] == first["issue"]
        chain = _entries(ledger, "ticket", where, about, host, env, tmp)
        if not chain:
            raise Unusable("there is no approval")
        last, h = _in_force(chain)
        judged.append(h)
        _not_over(h, host)
        _spec_in_use(host)
        then, now = last["specification"], facts["specification"]
        seen, approved = facts["reopenings"], last["reopenings"]
        possible = approved["last"] is None if approved["count"] == 0 else approved["count"] > 0 and (approved["last"] or "").strip()
        if not possible or min(then["edits"], then["renames"]) < 0:
            raise Unusable("the approval names a history of the Issue that contradicts itself")

        def compare(*what):
            for name, same in what:
                if not same:
                    raise Ended(f"the {name} is not the approved one")
        compare(("repository", last["repository"] == {k: record["repo"][k] for k in _REPOSITORY}), ("Issue", last["issue"] == facts["issue"]), ("revision of the spec", last["spec"] == host.spec))
        reopened = seen["count"] > approved["count"]
        if now["edits"] < then["edits"] or now["renames"] < then["renames"] or seen["count"] < approved["count"] or reopened != (seen["last"] != approved["last"]):
            raise Unusable("GitHub shows fewer edits or reopenings than were approved, or other ones")  # an older state, or a part of it: it proves no change either
        if reopened:
            raise Ended("the Issue was closed and reopened since: it needs a new approval")
        if (now["edits"], now["renames"]) != (then["edits"], then["renames"]):
            raise Ended("the Issue was edited since, even if it was changed back")
        compare(("repository", last["repository"]["node_id"] == facts["repository"]), ("text of the Issue", then["hash"] == now["hash"]), ("list of acceptance criteria", last["acceptance_criteria"] == facts["acceptance_criteria"]),
                ("list of dependencies", last["depends_on"] == facts["depends_on"]))
        return h
    return _verdict(judge, {} if ended is None else ended)
