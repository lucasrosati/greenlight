"""Read-only git plumbing for the Registry.

Only commands that neither run hooks nor touch the network are used (`rev-parse`, `ls-remote
--get-url`), with fsmonitor and hooks disabled on the command line, because a candidate repository's
own config is untrusted input. Git's stderr is never passed through: it can echo a remote URL.
"""
from __future__ import annotations

import subprocess

_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]


class GitError(RuntimeError):
    pass


def git(args, cwd, env, timeout=20) -> str:
    try:
        p = subprocess.run(["git", *_SAFE, "-C", str(cwd), *args], capture_output=True, text=True,
                           env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]} could not run ({type(e).__name__})") from None
    if p.returncode != 0:
        raise GitError(f"git {args[0]} failed (exit {p.returncode})")
    return p.stdout


def origin_url(cwd, env) -> str | None:
    """The fetch URL git would use for `origin` (insteadOf applied, no network), or None without one."""
    try:
        names = git(["remote"], cwd, env).split()
    except GitError:
        return None
    if "origin" not in names:
        return None
    return git(["ls-remote", "--get-url", "origin"], cwd, env).strip() or None
