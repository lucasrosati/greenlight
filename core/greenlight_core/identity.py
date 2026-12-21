"""Repository identity and the candidate Registry record (spec v1 §4).

The identity is: the GitHub node id (immutable, survives renames), the canonical remote, and the
realpath of the checkout. A repository without a remote gets a provisional `local/<alias>` identity.
"""
from __future__ import annotations

import os
import re
import subprocess

from . import canon, gitio, ids, paths

_NODE_ID = re.compile(r"R_[A-Za-z0-9_-]+")
_GH_REDIRECTS = {"GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_REPO"}


class IdentityError(ValueError):
    pass


def github_node_id(owner, name, env, gh_bin) -> str:
    """The repository's GitHub node id through `gh api` (read-only). Fails closed."""
    # pinned to github.com: GH_HOST or an enterprise token must not redirect the identity lookup
    gh_env = {k: v for k, v in env.items() if k not in _GH_REDIRECTS}
    try:
        p = subprocess.run([gh_bin, "api", "--hostname", "github.com", f"repos/{owner}/{name}", "--jq", ".node_id"],
                           capture_output=True, encoding="utf-8", errors="replace", env=gh_env, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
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


def repo_identity(checkout, alias, env, gh_bin) -> dict:
    url = gitio.origin_url(checkout, env)
    if url is None:
        return {"host": "local", "node_id": None, "owner": "local", "name": alias,
                "canonical_remote": f"local/{alias}", "provisional": True}
    remote = canon.canonical_remote(url)  # RemoteError messages carry no credentials
    return {"host": "github.com", "node_id": github_node_id(remote.owner, remote.name, env, gh_bin),
            "owner": remote.owner, "name": remote.name, "canonical_remote": remote.canonical,
            "provisional": False}


def candidate(path, alias, roots, greenlight_home, env, gh_bin, lifecycle) -> dict:
    """A full, contract-shaped project record for `path` (nothing is written)."""
    checkout = paths.resolve_checkout(path, roots, greenlight_home=greenlight_home, env=env)
    before = _stat(checkout)
    repo = repo_identity(checkout, alias, env, gh_bin)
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
        # P1 defaults; effective config and policy are P2 (nothing here grants a capability)
        "checkout_root": str(checkout),
        "config": {"profile": {"name": "generic", "version": 1}, "approved_hash": None, "effective_config_hash": None},
        "policy": {"policy_hash": None, "capabilities": [], "required_checks": []},
        "agents": {"implementer": "claude", "reviewer": "codex"},
        "limits": {"max_concurrent_implementations": 1, "max_attempts": 3, "task_timeout_s": 3600},
        "merge": {"mode": "human-only"},
        "credentials": {"worker": None, "gate": None},
        "onboarding": {"state": "none", "plan_hash": None, "doctor": {"status": "ok", "observed_at": t, "reasons": []}},
        "blocked_reasons": [],
        "created_at": t,
        "updated_at": t,
    }


def recheck(rec, roots, greenlight_home, env, gh_bin) -> list[str]:
    """Doctor: the reasons a registered project no longer matches its record ([] when it does)."""
    reasons = []
    try:
        checkout = paths.resolve_checkout(rec["checkout_root"], roots, greenlight_home=greenlight_home, env=env)
    except paths.PathError as e:
        return [f"checkout: {e}"]
    if str(checkout) != rec["checkout_root"]:
        reasons.append("checkout: the path now resolves elsewhere")
    try:
        now = repo_identity(checkout, rec["alias"], env, gh_bin)
    except (canon.RemoteError, IdentityError, gitio.GitError) as e:
        return reasons + [f"identity: {e}"]
    for key in ("canonical_remote", "node_id", "provisional"):
        if now[key] != rec["repo"][key]:
            reasons.append(f"identity: {key} changed ({rec['repo'][key]} -> {now[key]})")
    return reasons
