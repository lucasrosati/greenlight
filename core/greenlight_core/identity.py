"""Repository identity and the candidate Registry record (spec v1 §4).

The identity is: the GitHub node id (immutable, survives renames), the canonical remote, and the
realpath of the checkout. A repository without a remote gets a provisional `local/<alias>` identity.
"""
from __future__ import annotations

import os
import re
import subprocess

from . import canon, executables, gitio, ids, paths, policy

_NODE_ID = re.compile(r"R_[A-Za-z0-9_-]+")
_GH_REDIRECTS = {"GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_REPO"}


class IdentityError(ValueError):
    pass


def gh_env(env) -> dict:
    """Pinned to github.com: GH_HOST or an enterprise token must not redirect a question."""
    return {k: v for k, v in env.items() if k not in _GH_REDIRECTS}


def github_node_id(owner, name, env) -> str:
    """The repository's GitHub node id through `gh api` (read-only). Fails closed."""
    try:
        p = executables.run("gh", ["api", "--hostname", "github.com", f"repos/{owner}/{name}", "--jq", ".node_id"], gh_env(env),
                            capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    except subprocess.TimeoutExpired:
        p = None
    node = p.stdout.strip() if p is not None and p.returncode == 0 else ""
    if not _NODE_ID.fullmatch(node):
        raise IdentityError(f"could not resolve the GitHub node_id of github.com/{owner}/{name} "
                            f"(gh api failed or returned no id); registration needs the repository identity")
    return node


def _stat(p):
    try:
        return os.stat(p)
    except OSError:
        raise paths.PathError("the checkout disappeared while it was being registered") from None


def local_identity(checkout, alias, env) -> dict:
    """The identity as the checkout's own config says it; node_id is still None."""
    url = gitio.origin_url(checkout, env)
    if url is None:
        return {"host": "local", "node_id": None, "owner": "local", "name": alias,
                "canonical_remote": f"local/{alias}", "provisional": True}
    remote = canon.canonical_remote(url)  # RemoteError messages carry no credentials
    return {"host": "github.com", "node_id": None, "owner": remote.owner, "name": remote.name,
            "canonical_remote": remote.canonical, "provisional": False}


def repo_identity(checkout, alias, env) -> dict:
    repo = local_identity(checkout, alias, env)
    return repo if repo["provisional"] else {**repo, "node_id": github_node_id(repo["owner"], repo["name"], env)}


def candidate(path, alias, roots, greenlight_home, env, lifecycle) -> dict:
    """A full, contract-shaped project record for `path` (nothing is written)."""
    checkout = paths.resolve_checkout(path, roots, greenlight_home=greenlight_home, env=env)
    before = _stat(checkout)
    repo = repo_identity(checkout, alias, env)
    # the identity was read through the path: re-authorize it and require the very same directory
    # (residual: a swap undone before this re-check is not visible; write access to a root is trusted)
    again = paths.resolve_checkout(path, roots, greenlight_home=greenlight_home, env=env)
    after = _stat(again)
    if again != checkout or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise paths.PathError("the checkout changed while its identity was being read; nothing was registered")
    t = ids.now()
    return {
        "schema_version": 1,
        "project_id": ids.new_project_id(),
        "revision": 1,
        "alias": alias,
        "lifecycle": lifecycle,
        "repo": repo,
        "base_branch": "main",
        "checkout_root": str(checkout),
        **policy.unconfigured(),
        "onboarding": {"state": "none", "plan_hash": None, "doctor": {"status": "ok", "observed_at": t, "reasons": []}},
        "blocked_reasons": [],
        "created_at": t,
        "updated_at": t,
    }


class Unverified(RuntimeError):
    """The identity or the policy could not be checked now: neither drift nor a pass (exit code 2). Nothing is recorded."""
    why = None


def recheck(rec, roots, greenlight_home, env) -> tuple[list[str], str | None]:
    """(why the project no longer matches its record, what could not be checked or None).

    A reason is always something that was read and differs. A failure of git, gh, the network or the disk is
    never a reason, and never hides one: the remote is compared before GitHub is asked.
    """
    reasons = []

    def compare(now, *keys):
        reasons.extend(f"identity: {k} changed ({rec['repo'][k]} -> {now[k]})" for k in keys if now[k] != rec["repo"][k])
    try:
        if os.path.realpath(rec["checkout_root"]) != rec["checkout_root"]:
            reasons.append("checkout: the path now resolves elsewhere")
        checkout = paths.resolve_checkout(rec["checkout_root"], roots, greenlight_home=greenlight_home, env=env)
        now = local_identity(checkout, rec["alias"], env)
        compare(now, "canonical_remote", "provisional")
        if not now["provisional"]:
            now["node_id"] = github_node_id(now["owner"], now["name"], env)
        compare(now, "node_id")
    except (paths.Unreadable, gitio.GitError, IdentityError, executables.ProgramError, OSError) as e:
        return reasons, str(e)
    except paths.PathError as e:
        return [*reasons, f"checkout: {e}"], None
    except canon.RemoteError as e:
        return [*reasons, f"identity: {e}"], None
    return reasons, None


def unverified(rec, why) -> Unverified:
    e = Unverified(f"'{rec['alias']}' could not be verified: {why}. This is neither drift nor a pass, "
                   "and nothing was recorded; try again")
    e.why = why
    return e
