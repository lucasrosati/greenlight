"""Effective configuration and policy (spec v1 §6): global minimum policy -> versioned profile -> project overrides.

Every layer may only restrict the one above. A layer can narrow capabilities, lower limits and add
required checks; its closed format has no key for anything else, so a merge mode, a credential, an
agent or autonomy cannot even be written down. A valid configuration is not an approval: nothing here
sets approved_hash or a lifecycle.

Pure functions over documents; registry.py stores the inputs and recomputes the result on every read.
"""
from __future__ import annotations

import contextlib
import copy
import dataclasses
import functools
import hashlib
import os
import pathlib
import re
import stat

from . import checks, schema, skills, strictjson

KINDS = ("global", "profile", "overrides")


class PolicyError(ValueError):
    """An invalid, conflicting or widening policy document."""


class Unavailable(RuntimeError):
    """A policy document could not be read (exit code 2). It proves nothing about the document."""


@dataclasses.dataclass(frozen=True)
class Effective:
    doc: dict
    policy_hash: str
    config_hash: str


def unconfigured() -> dict:
    """The policy-controlled fields of a project nobody configured: placeholders without capabilities."""
    return {
        "config": {"profile": {"name": "generic", "version": 1}, "approved_hash": None, "effective_config_hash": None},
        "policy": {"policy_hash": None, "capabilities": [], "required_checks": []},
        "agents": {"implementer": "claude", "reviewer": "codex"},
        "limits": {"max_concurrent_implementations": 1, "max_attempts": 3, "task_timeout_s": 3600},
        "merge": {"mode": "human-only"},
        "credentials": {"worker": None, "gate": None},
    }


CONTROLLED = tuple(unconfigured())


def _canonical(doc) -> str:
    return strictjson.dumps(doc, separators=(",", ":"), ensure_ascii=False)


def digest(doc) -> str:
    """sha256 of canonical JSON: sorted keys, UTF-8, no insignificant whitespace."""
    return "sha256:" + hashlib.sha256(_canonical(doc).encode("utf-8")).hexdigest()


@functools.lru_cache(maxsize=8)
def _formats(contracts: schema.Validator) -> schema.Validator:
    """Closed formats of the three documents, built from the v1 project contract's own definitions."""
    project = contracts.schemas["project"]["properties"]
    policy, limits = project["policy"]["properties"], project["limits"]["properties"]

    def closed(props, optional=False):
        return {"type": "object", "additionalProperties": False, "properties": props, "required": [] if optional else list(props)}

    one, version = {"const": 1}, {"type": "integer", "minimum": 1}
    lowerable = {k: limits[k] for k in ("max_attempts", "task_timeout_s")}
    scopes = closed(dict.fromkeys(("attempt", "run", "ticket"), closed(dict.fromkeys(("tokens", "cents"), {**version, "maximum": 2 ** 53 - 1}), optional=True)), optional=True)
    budget = closed(dict.fromkeys(project["agents"]["properties"]["implementer"]["enum"], scopes), optional=True)  # the project contract leaves its shape open
    restrict = closed({"capabilities": policy["capabilities"], "add_required_checks": policy["required_checks"],
                       "skills": {"type": "array", "uniqueItems": True, "items": {"type": "string", "pattern": f"^{skills._NAME}$"}},  # only names: which version is not for a layer to say
                       "add_verification": {"type": "array", "uniqueItems": True, "maxItems": 32, "items": checks.form()},
                       "limits": closed({**lowerable, "budget": budget}, optional=True)}, optional=True)
    formats = {
        "global": closed({"schema_version": one, "version": version, "capabilities": policy["capabilities"],
                          "required_checks": policy["required_checks"], "agents": project["agents"],
                          "limits": closed({"max_concurrent_implementations": limits["max_concurrent_implementations"], **lowerable}),
                          "merge": closed({"mode": {"const": "human-only"}})}),
        "profile": closed({"schema_version": one, "name": project["config"]["properties"]["profile"]["properties"]["name"],
                           "version": version, "restrict": restrict}),
        "overrides": closed({"schema_version": one, "project_id": {"$ref": "common.schema.json#/$defs/project_id"},
                             "restrict": restrict}),
    }
    return schema.Validator({"common": contracts.schemas["common"], **{k: {"$schema": schema.DRAFT, **v} for k, v in formats.items()}})


def _has_float(x):
    if isinstance(x, (dict, list)):
        return any(map(_has_float, x.values() if isinstance(x, dict) else x))
    return isinstance(x, float)


def checked(contracts, kind, doc) -> dict:
    """A validated copy with its sets in canonical order, so that order never changes a hash."""
    errors = _formats(contracts).errors(kind, doc)
    if not errors and _has_float(doc):  # 3.0 is an integer in JSON Schema, but not the same canonical JSON
        errors = ["numbers must be written as integers"]
    if errors:
        raise PolicyError(f"{kind}: " + "; ".join(errors[:5]))
    doc = copy.deepcopy(doc)
    body = doc if kind == "global" else doc["restrict"]
    if kind != "global":
        checks.valid(body.get("add_verification", ()), kind)
    for key in ("capabilities", "required_checks", "add_required_checks", "skills", "add_verification"):
        if key in body:
            body[key].sort(key=_canonical)
    return doc


def parse(contracts, kind, data: bytes) -> dict:
    try:
        doc = strictjson.loads(data.decode("utf-8"))
    except ValueError as e:
        raise PolicyError(f"{kind}: not valid JSON ({e})") from None
    return checked(contracts, kind, doc)


def _absent(path) -> bool:
    """Whether a name that could not be opened is known not to exist: its directory was listed without it."""
    try:
        return path.name not in os.listdir(path.parent)
    except NotADirectoryError:
        return True
    except FileNotFoundError:
        return _absent(path.parent)
    except OSError:
        return False


def _bytes(kind, path) -> bytes:
    """A policy file. PolicyError when it is not there or not a file, Unavailable when that cannot be told."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # some, like a socket, cannot even be opened
            raise PolicyError(f"{kind}: {path.name} is not a regular file")
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError) as e:
        if _absent(path):
            raise PolicyError(f"{kind}: {path.name} does not exist") from None
        raise Unavailable(f"{kind}: {path.name} cannot be read ({e.strerror})") from None
    except OSError as e:
        raise Unavailable(f"{kind}: {path.name} cannot be read ({e.strerror})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # replaced meanwhile
            raise PolicyError(f"{kind}: {path.name} is not a regular file")
        data = b""
        while part := os.read(fd, 1 << 20):
            data += part
        return data
    except OSError as e:
        raise Unavailable(f"{kind}: {path.name} cannot be read ({e.strerror})") from None
    finally:
        with contextlib.suppress(OSError):  # everything needed was read, or the failure is already known
            os.close(fd)


def _shipped(contracts, directory, kind, profile, version) -> dict:
    """One document shipped with Greenlight: the global policy, or one profile version."""
    directory = pathlib.Path(directory)
    if kind == "global":
        return parse(contracts, kind, _bytes(kind, directory / "global.json"))
    names = contracts.schemas["project"]["properties"]["config"]["properties"]["profile"]["properties"]["name"]["enum"]
    if profile not in names:  # before it becomes part of a path
        raise PolicyError(f"profile: unknown profile {profile!r} (one of {', '.join(names)})")
    doc = parse(contracts, kind, _bytes(kind, directory / "profiles" / f"{profile}.v{version}.json"))
    if (doc["name"], doc["version"]) != (profile, version):
        raise PolicyError(f"profile: {profile}.v{version}.json declares {doc['name']} version {doc['version']}")
    return doc


def read(contracts, directory, profile, version) -> dict:
    """The global policy and one profile version shipped with Greenlight."""
    return {kind: _shipped(contracts, directory, kind, profile, version) for kind in ("profile", "global")}


def latest(directory) -> dict:
    """The newest version of every profile shipped with Greenlight, by name."""
    try:
        names = os.listdir(pathlib.Path(directory) / "profiles")
    except OSError as e:
        raise Unavailable(f"the profiles cannot be listed ({e.strerror})") from None
    versions = {}
    for m in filter(None, (re.fullmatch(r"([a-z-]+)\.v([1-9][0-9]{0,5})\.json", n) for n in names)):
        versions[m[1]] = max(int(m[2]), versions.get(m[1], 0))
    return versions


def _amounts(body) -> dict:
    """{(provider, scope, measure): the most of it} of the budget, which can be missing."""
    return {(p, s, m): n for p, scopes in body["limits"].get("budget", {}).items() for s, measures in scopes.items() for m, n in measures.items()}


def relaxations(above: dict, below: dict) -> list[str]:
    """Every way `below` is less restrictive than `above` ([] when it only restricts). Another skill is none: it gives no permission, and it makes another configuration, which needs an approval of its own."""
    out = []
    extra = sorted(set(below["capabilities"]) - set(above["capabilities"]))
    if extra:
        out.append(f"capabilities adds {', '.join(extra)}")
    lost = [repr(c["name"]) for c in above["required_checks"] if c not in below["required_checks"]]
    if lost:
        out.append(f"required_checks drops or changes {', '.join(lost)}")
    lost = [repr(c["id"]) for c in above.get("verification", ()) if c not in below.get("verification", ())]
    if lost:
        out.append(f"verification drops or changes {', '.join(lost)}")
    for k, limit in above["limits"].items():
        if k != "budget" and below["limits"][k] > limit:
            out.append(f"limits.{k} grows from {limit} to {below['limits'][k]}")
    now = _amounts(below)
    for amount, limit in _amounts(above).items():
        if amount not in now or now[amount] > limit:
            out.append(f"limits.budget.{'.'.join(amount)} grows from {limit} to {now.get(amount, 'no limit')}")
    # no order between these values: any difference needs a decision
    out += [f"{k} changes" for k in ("agents", "merge") if below[k] != above[k]]
    return out


def _restrict(above, layer, name):
    r = layer["restrict"]
    below = {**above, "capabilities": r.get("capabilities", above["capabilities"]),
             "limits": {**above["limits"], **r.get("limits", {})},
             "required_checks": above["required_checks"] + [c for c in r.get("add_required_checks", []) if c not in above["required_checks"]]}
    if r.get("add_verification"):
        below["verification"] = checks.added(above.get("verification", ()), r["add_verification"], name)
    if "skills" in r:
        below["skills"] = skills.narrowed(above.get("skills"), r["skills"], name)
    widened = relaxations(above, below)
    if widened:
        raise PolicyError(f"{name} may only restrict the layer above: " + "; ".join(widened))
    _one_source_per_check(below, name)
    return below


def _one_source_per_check(body, name):
    names = [c["name"] for c in body["required_checks"]]
    for n in names:
        if names.count(n) > 1:
            raise PolicyError(f"{name}: required check {n!r} has more than one source")


def resolve(contracts, inputs, project_id, base_branch) -> Effective:
    """Apply the three layers of `inputs` for one project. Shares nothing with `inputs` (checked copies them).

    `skills` is a fourth input: those in force when the configuration was applied, which belong to the global layer. One that was applied before there were any does not have it, and keeps its hashes.
    """
    if not isinstance(inputs, dict) or set(inputs) - {"skills"} != set(KINDS):
        raise PolicyError("the inputs must be exactly global, profile and overrides, and skills if there are any")
    g, p = (checked(contracts, k, inputs[k]) for k in ("global", "profile"))
    body = {k: g[k] for k in ("capabilities", "required_checks", "agents", "limits", "merge")}
    pinned = {"skills": skills.checked(contracts, inputs["skills"])} if "skills" in inputs else {}
    body |= pinned
    if g["agents"]["implementer"] == g["agents"]["reviewer"]:
        raise PolicyError("global: the reviewer must be a different agent from the implementer")
    body = _restrict(body, p, "profile")
    if inputs["overrides"] is not None:
        o = checked(contracts, "overrides", inputs["overrides"])
        if o["project_id"] != project_id:
            raise PolicyError(f"overrides: project_id is {o['project_id']}, not {project_id}")
        body = _restrict(body, o, "overrides")
    body["required_checks"] = sorted(body["required_checks"], key=_canonical)
    checks.allowed(body)
    policy_hash = digest({"kind": "policy", "schema_version": 1, "global": g, "profile": p, **pinned})
    doc = {"kind": "effective-config", "schema_version": 1, "project_id": project_id, "base_branch": base_branch,
                         "profile": {"name": p["name"], "version": p["version"]}, "policy_hash": policy_hash, **body}
    return Effective(doc, policy_hash, digest(doc))


def record_fields(e: Effective) -> dict:
    """The policy-controlled fields of the project record. approved_hash is always null: no approval exists yet."""
    d = copy.deepcopy(e.doc)
    return {
        "config": {"profile": d["profile"], "approved_hash": None, "effective_config_hash": e.config_hash},
        "policy": {"policy_hash": e.policy_hash, "capabilities": d["capabilities"], "required_checks": d["required_checks"]},
        "agents": d["agents"], "limits": d["limits"], "merge": d["merge"],
        "credentials": {"worker": None, "gate": None},
    }


def refuse_reissued(current: dict, known: dict):
    """A released (name, version) is immutable, and the global version never goes back."""
    skills.refuse_reissued(current.get("skills", []), known.get("skills", []))
    g, k = current["global"], known["global"]
    if g["version"] < k["version"]:
        raise PolicyError(f"global: version {g['version']} is older than version {k['version']}, already used on this host")
    if g["version"] == k["version"] and g != k:
        raise PolicyError(f"global: the policy changed but still says version {g['version']}; a change needs a new version")
    p, k = current["profile"], known["profile"]
    if (p["name"], p["version"]) == (k["name"], k["version"]) and p != k:
        raise PolicyError(f"profile: {p['name']} changed but still says version {p['version']}; a change needs a new version")


def drift(contracts, directory, recorded: dict) -> tuple[list[str], str | None]:
    """Doctor: (why the policy in force is not the one recorded for a project, what could not be checked or None).

    Each document is compared on its own, so that a failure to read one never hides a difference in the other.
    """
    reasons, failures = [], []
    for kind in ("global", "profile"):
        try:
            current = _shipped(contracts, directory, kind, recorded["profile"]["name"], recorded["profile"]["version"])
        except Unavailable as e:
            failures.append(f"policy: {e}")
        except PolicyError as e:
            reasons.append(f"policy: {e}")
        else:
            if current != recorded[kind]:
                reasons.append(f"policy: {kind} in force is not the one applied (version {recorded[kind]['version']}, "
                               f"now version {current['version']})")
    return reasons, "; ".join(failures) or None
