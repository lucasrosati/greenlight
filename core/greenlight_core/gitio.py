"""Read-only git plumbing for the Registry.

Only commands that neither run hooks nor touch the network are used (`rev-parse`, `config --file`).
Untrusted inputs are neutralized:
- the caller's GIT_* variables are dropped (GIT_DIR/GIT_WORK_TREE/GIT_COMMON_DIR could point git at
  another repository; GIT_TRACE*/GIT_CONFIG_PARAMETERS could log or inject config);
- fsmonitor and hooks are disabled on the command line, which overrides the repository's config;
- tracing is disabled through the environment: git reads trace2.* only from the system/global config
  and the environment, never from `-c`, and the environment wins (a Trace2 target with configParams
  would record remote.origin.url and its token);
- git's stderr is never passed through: it can echo a remote URL.
"""
from __future__ import annotations

import os
import subprocess

_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
_NO_TRACE = {"GIT_TRACE": "0", "GIT_TRACE2": "0", "GIT_TRACE2_EVENT": "0", "GIT_TRACE2_PERF": "0",
             "GIT_TRACE2_CONFIG_PARAMS": "", "GIT_TRACE2_ENV_VARS": "", "GIT_TRACE_PACKET": "0",
             "GIT_TRACE_CURL": "0", "GIT_TRACE_PERFORMANCE": "0", "GIT_TRACE_SETUP": "0"}


def clean_env(env) -> dict:
    """The caller's environment without any GIT_* variable; tracing off, non-interactive, lock-free."""
    e = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    e.update(_NO_TRACE)
    e.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    return e


class GitError(RuntimeError):
    pass


def run(args, cwd, env, timeout=20):
    """(returncode, stdout) of a sanitized git command; stderr is discarded."""
    try:
        p = subprocess.run(["git", *_SAFE, "-C", str(cwd), *args], capture_output=True,
                           encoding="utf-8", errors="surrogateescape",  # as Python decodes paths
                           env=clean_env(env), timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]} could not run ({type(e).__name__})") from None
    return p.returncode, p.stdout


def git(args, cwd, env, timeout=20) -> str:
    rc, out = run(args, cwd, env, timeout)
    if rc != 0:
        raise GitError(f"git {args[0]} failed (exit {rc})")
    return out


def config_file(config, args, env):
    """`git config` on one file only: no repository, user or system config, and no includes followed."""
    rc, out = run(["config", "--file", str(config), "--no-includes", *args], "/", env)
    if rc not in (0, 1):
        raise GitError(f"git config failed (exit {rc}) while reading {os.path.basename(config)}")
    return out if rc == 0 else None


def origin_url(checkout, env) -> str | None:
    """remote.origin.url of the checkout's own .git/config, or None when it has no `remote.origin.*`.

    Read from that file alone, so the identity cannot come from the user's or system's git config
    (remote.*, url.*.insteadOf) or from a legacy .git/remotes file. Any failure is an error, never
    "no remote", and so is an origin without exactly one URL.
    """
    config = os.path.join(checkout, ".git", "config")
    if config_file(config, ["--name-only", "--get-regexp", r"^remote\.origin\."], env) is None:
        return None
    urls = (config_file(config, ["--null", "--get-all", "remote.origin.url"], env) or "").split("\0")[:-1]
    if len(urls) != 1 or not urls[0]:
        raise GitError("remote.origin must have exactly one URL")
    return urls[0]
