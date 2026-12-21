"""Read-only git plumbing for the Registry.

Only commands that neither run hooks nor touch the network are used (`rev-parse`, `config`,
`ls-remote --get-url`). Untrusted inputs are neutralized:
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
        p = subprocess.run(["git", *_SAFE, "-C", str(cwd), *args], capture_output=True, text=True,
                           env=clean_env(env), timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]} could not run ({type(e).__name__})") from None
    return p.returncode, p.stdout


def git(args, cwd, env, timeout=20) -> str:
    rc, out = run(args, cwd, env, timeout)
    if rc != 0:
        raise GitError(f"git {args[0]} failed (exit {rc})")
    return out


def has_config_include(config_file, env) -> bool:
    """Whether a config file has include.path/includeIf. Run outside any repository, without following them."""
    if not os.path.lexists(config_file):
        return False
    rc, _ = run(["config", "--file", str(config_file), "--no-includes", "--name-only", "--get-regexp",
                 r"^include(if)?\."], "/", env)
    if rc not in (0, 1):
        raise GitError(f"git config failed (exit {rc}) while checking {os.path.basename(config_file)}")
    return rc == 0


def origin_url(cwd, env) -> str | None:
    """The fetch URL git would use for `origin` (insteadOf applied, no network), or None when the
    repository has no `remote.origin.*` at all. Any other failure is an error, never "no remote"."""
    rc, _ = run(["config", "--name-only", "--get-regexp", r"^remote\.origin\."], cwd, env)
    if rc == 1:
        return None
    if rc != 0:
        raise GitError(f"git config failed (exit {rc}) while reading remote.origin")
    url = git(["ls-remote", "--get-url", "origin"], cwd, env).strip()
    if not url:
        raise GitError("remote.origin exists but has no URL")
    return url
