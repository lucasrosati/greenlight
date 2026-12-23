"""The rules of ADR-0007 as a small program, to check them against synthetic evidence. NOT part of Greenlight.

Nothing in core/ imports this, and no command reads, writes or uses an approval. It answers one question, without
changing anything: with this evidence, could this approval be used now, and if not, has it ended for good? What B1
implements has to give the same answers for the cases of test_approval_model.py.

Everything is passed in: the project as `projects show`, `config history` and `bootstrap status` print it, the ledger as a
clone of the approvals repository, and what GitHub would say about its branch.
"""
import pathlib
import subprocess
import tempfile

from greenlight_core import bootstrap, policy, strictjson

NAMESPACE = "greenlight-approval"
ARTIFACTS = ("AGENTS.md", "CLAUDE.md")
NEEDED_PROTECTION = {"pull_request", "non_fast_forward", "deletion"}
_COMMON = {"kind", "format", "project_id", "sequence", "previous", "approver", "signed_at"}
FIELDS = {
    "project-approval": _COMMON | {"base_branch", "repository", "bootstrap", "config", "artifacts", "spec"},
    "project-revocation": _COMMON | {"reason"},
}
NESTED = {"repository": {"node_id", "canonical_remote"}, "bootstrap": {"operation_id", "plan_hash"}, "artifacts": {"commit", *ARTIFACTS},
          "config": {"revision", "effective_config_hash", "policy_hash"}, "spec": {"version", "revision"}}


class Unusable(Exception):
    """This cannot be used now, or nobody can tell. It says nothing about later."""


class Ended(Exception):
    """This approval is over, whatever happens later."""


def canonical(record) -> bytes:
    return strictjson.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def record_hash(record) -> str:
    """What `config.approved_hash` will hold."""
    return policy.digest(record)


def draft(project, history, status, work_commit, spec, sequence, previous, approver, signed_at) -> dict:
    """The record an operator would sign: only facts that Greenlight already stores or prints, and the commit they saw."""
    operation = next(o for o in reversed(status["operations"]) if o["kind"] == "apply" and o["plan_hash"] == project["onboarding"]["plan_hash"])
    return {
        "kind": "project-approval", "format": 1, "project_id": project["project_id"], "sequence": sequence, "previous": previous,
        "approver": approver, "signed_at": signed_at, "base_branch": project["base_branch"],
        "repository": {k: project["repo"][k] for k in ("node_id", "canonical_remote")},
        "bootstrap": {"operation_id": operation["operation_id"], "plan_hash": operation["plan_hash"]},
        "config": {"revision": history[-1]["revision"], "effective_config_hash": project["config"]["effective_config_hash"],
                   "policy_hash": project["policy"]["policy_hash"]},
        "artifacts": {"commit": work_commit, **{f["path"]: f["after_sha256"] for f in operation["files"]}}, "spec": spec,
    }



# ------------------------------------------------------------------------------------------ the source of truth
def git(repo, *args, ok=(0,)):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if p.returncode not in ok:
        raise Unusable(f"git {args[0]} failed")
    return p


def _signed_by(data, signature, principal, allowed) -> bool:
    """Whether one of the keys this host accepts for `principal` signed exactly these bytes, as an approval."""
    with tempfile.TemporaryDirectory(prefix="greenlight-core-") as d:
        signers, sig = pathlib.Path(d, "allowed"), pathlib.Path(d, "sig")
        signers.write_text("".join(f'{who} namespaces="{NAMESPACE}" {key}\n' for who, keys in allowed.items() for key in keys))
        sig.write_bytes(signature)
        return subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", str(principal), "-n", NAMESPACE, "-s", str(sig)],
                              input=data, capture_output=True, check=False).returncode == 0


def ledger(repo, head, project_id, allowed, protection, seen, in_use) -> list[dict]:
    """[the last entry of a project], or []. An entry that cannot be trusted makes the whole ledger unusable, never shorter."""
    if protection is None or not NEEDED_PROTECTION <= set(protection["rules"]) or protection["bypass"] != []:
        raise Unusable("the branch of the approvals is not proved to be protected")
    if head is None:
        raise Unusable("GitHub was not asked now")
    git(repo, "cat-file", "-e", f"{head}^{{commit}}")
    listed = git(repo, "ls-tree", "--name-only", f"{head}:projects/{project_id}", ok=(0, 128)).stdout.decode().split()
    names = sorted(n for n in listed if n.endswith(".json"))
    if sorted(listed) != sorted([*names, *(n + ".sig" for n in names)]):
        raise Unusable("the ledger has files that are not entries with their signature")
    entries, previous = [], None
    for i, name in enumerate(names, 1):
        data, signature = (git(repo, "show", f"{head}:projects/{project_id}/{n}").stdout for n in (name, name + ".sig"))
        try:
            e = strictjson.loads(data.decode("utf-8"))
            well_formed = (set(e) == FIELDS[e["kind"]] and all(set(e[k]) == v for k, v in NESTED.items() if k in e) and e["format"] == 1 and data == canonical(e))
        except (KeyError, TypeError, ValueError):
            well_formed = False
        if not well_formed:
            raise Unusable(f"{name} is not a canonical record")
        if (name, e["sequence"], e["previous"], e["project_id"]) != (f"{i:06d}.json", i, previous, project_id):
            raise Unusable(f"{name} does not follow the entry before it")
        entries.append({**e, "_data": data, "_signature": signature})
        previous = record_hash(e)
    if seen and (len(entries) < seen["sequence"] or record_hash(_plain(entries[seen["sequence"] - 1])) != seen["hash"]):
        raise Unusable("the ledger no longer has an entry this host has seen")
    entries = entries[-1:]  # the others are history: the last one names the one before it, and so on
    if entries and not _signed_by(entries[0]["_data"], entries[0]["_signature"], entries[0]["approver"], allowed):
        raise (Ended if previous == in_use else Unusable)("the last entry is not signed by an approver this host accepts")
    return [_plain(e) for e in entries]


def _plain(e):
    return {k: v for k, v in e.items() if not k.startswith("_")}


# ------------------------------------------------------------------------------------------ the answer
def _still_true(approval, project, history, status, work, spec):
    """Raise Ended for anything the approval names that is another thing now, or was in between."""
    now = {
        "project": (approval["project_id"], project["project_id"]), "base branch": (approval["base_branch"], project["base_branch"]),
        "repository": (approval["repository"], {k: project["repo"][k] for k in ("node_id", "canonical_remote")}),
        "configuration": (approval["config"], {"revision": history[-1]["revision"], "effective_config_hash": project["config"]["effective_config_hash"],
                                               "policy_hash": project["policy"]["policy_hash"]} if history else None),
        "spec": (approval["spec"], spec),
    }
    # the last plan ever applied, also if a later one was undone: the history keeps what the state forgets
    last = [o for o in status["operations"] if o["kind"] == "apply" and o["finished"]][-1:]
    undone = {o["undoes"] for o in status["operations"]}  # a rollback that started has only one way out
    now["bootstrap operation"] = (approval["bootstrap"], {k: o[k] for o in last if o["operation_id"] not in undone for k in ("operation_id", "plan_hash")})
    for what, (approved, current) in now.items():
        if approved != current:
            raise Ended(f"the {what} is not the approved one")
    if work is None:
        raise Unusable("the commit to work from is not known")
    repo, commit = work
    since = approval["artifacts"]["commit"]
    if git(repo, "merge-base", "--is-ancestor", since, commit, ok=(0, 1)).returncode:
        raise Ended("the approved commit is not in the history of the base branch")
    if git(repo, "log", "--format=%H", "--first-parent", f"{since}..{commit}", "--", *ARTIFACTS).stdout.strip():
        raise Ended("an approved artifact changed on the base branch since, even if it changed back")
    for path in ARTIFACTS:
        if bootstrap.sha256(git(repo, "show", f"{commit}:{path}").stdout) != approval["artifacts"][path]:
            raise Ended(f"{path} is not the approved one")


def answer(project, history, status, *, repo, head, allowed, protection, work, spec, seen=None, ended=(), verified_now=None, taking_work=False):
    """("usable", hash), ("ended", why) or ("unusable", why) for the approval of a project.

    An operator takes an approval into use on a host; `taking_work` asks about that one, and no other.
    """
    in_use = project["config"]["approved_hash"]
    try:
        if project["repo"]["provisional"]:
            raise Unusable("a provisional identity cannot be approved")
        entries = ledger(repo, head, project["project_id"], allowed, protection, seen, in_use)
        if not entries or taking_work and in_use is None:
            raise Unusable("there is no approval" if not entries else "no approval is in use on this host")
        last, = entries
        if last["kind"] == "project-revocation":
            raise Ended("the approval was revoked")
        if record_hash(last) in ended:
            raise Ended("this host has seen it end")
        if taking_work and record_hash(last) != in_use:
            raise Ended("a newer approval replaced the one in use")
        _still_true(last, project, history, status, work, spec)
        if status["pending"] or project["onboarding"]["state"] != "verified" or verified_now is not True:
            raise Unusable("the onboarding is not verified now")
        if project["blocked_reasons"] or project["lifecycle"] == "BLOCKED":
            raise Unusable("the project is BLOCKED")
        return "usable", record_hash(last)
    except Unusable as e:
        return "unusable", str(e)
    except Ended as e:
        return "ended", str(e)

