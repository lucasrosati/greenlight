"""Read-only git plumbing for the Registry.

Only commands that neither run hooks nor touch the network are used (`rev-parse`, `config --file`).
Untrusted inputs are neutralized:
- the caller's GIT_* variables are dropped (GIT_DIR/GIT_WORK_TREE/GIT_COMMON_DIR could point git at
  another repository; GIT_TRACE*/GIT_CONFIG_PARAMETERS could log or inject config);
- fsmonitor and hooks are disabled on the command line, which overrides the repository's config;
- tracing is disabled through the environment: git reads trace2.* only from the system/global config
  and the environment, never from `-c`, and the environment wins (a Trace2 target with configParams
  would record remote.origin.url and its token);
- git's stderr is never passed through: it can echo a remote URL;
- the history is the one in the commits: no replaced object, graft or commit-graph file says otherwise, and an object
  that is missing (partial clone) is an error, never a question to a remote.
"""
from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import tempfile

from . import canon, executables

_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.commitGraph=false"]
_NO_TRACE = {"GIT_TRACE": "0", "GIT_TRACE2": "0", "GIT_TRACE2_EVENT": "0", "GIT_TRACE2_PERF": "0",
             "GIT_TRACE2_CONFIG_PARAMS": "", "GIT_TRACE2_ENV_VARS": "", "GIT_TRACE_PACKET": "0",
             "GIT_TRACE_CURL": "0", "GIT_TRACE_PERFORMANCE": "0", "GIT_TRACE_SETUP": "0"}
_AS_IT_IS = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none"}


def clean_env(env) -> dict:
    """The caller's environment without any GIT_* variable; tracing off, non-interactive, lock-free."""
    e = {k: v for k, v in env.items() if not k.startswith("GIT_")}
    e.update(_NO_TRACE)
    e.update(_AS_IT_IS)
    e.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    return e


class GitError(RuntimeError):
    pass


class GitUnavailable(GitError):
    """no answer from git (killed, timed out) or from the disk: this says nothing about the repository."""


class TooMuch(GitUnavailable):
    """It was ended because it would have written more than it may, or worked longer."""


def run(args, cwd, env, timeout=20, input="", extra=(), keep=(), most=None, spool=None):
    """(returncode, stdout) of a sanitized git command; stderr is discarded. With bytes as `input` the output is bytes, exactly.

    `extra` are GIT_* variables of the core itself: those of the caller never get through. `keep` are descriptors that git inherits.
    `most`: the kernel ends a git that makes a larger file. With `spool`, a private directory, its output is one of these files, and not kept in memory before its size is known.
    """
    text = {} if isinstance(input, bytes) else {"encoding": "utf-8", "errors": "surrogateescape"}  # as Python decodes paths
    limited = {} if most is None else {"preexec_fn": lambda: executables.limit_files(most)}
    with tempfile.TemporaryFile(dir=spool) if spool else contextlib.nullcontext(subprocess.PIPE) as out:
        try:
            p = executables.run("git", [*_SAFE, "-C", str(cwd), *args], {**clean_env(env), **dict(extra)}, stdout=out, stderr=subprocess.DEVNULL, timeout=timeout, input=input, pass_fds=keep, **limited, **text)
        except subprocess.TimeoutExpired as e:
            raise TooMuch(f"git {args[0]} could not run ({type(e).__name__})") from None
        if p.returncode == -signal.SIGXFSZ:
            raise TooMuch(f"git {args[0]} would have written more than {most} bytes")
        if p.returncode < 0:
            raise GitUnavailable(f"git {args[0]} was killed (signal {-p.returncode})")
        if spool:
            out.seek(0)
        return p.returncode, out.read() if spool else p.stdout


def git(args, cwd, env, timeout=20) -> str:
    rc, out = run(args, cwd, env, timeout)
    if rc != 0:
        raise GitError(f"git {args[0]} failed (exit {rc})")
    return out


def read(args, repo, env, input=b"", ok=(0,), keep=()) -> tuple[int, bytes]:
    """run() in the repository whose .git is in `repo`, and in no other above it."""
    rc, out = run([f"--git-dir={repo}/.git", *args], repo, env, input=input, keep=keep)
    if rc not in ok:
        raise GitError(f"git {args[0]} failed")
    return rc, out


def objects(names, repo, env, keep=()) -> list[bytes]:
    """The content of each object, in the order of `names`."""
    data, out = read(["cat-file", "--batch"], repo, env, "".join(f"{n}\n" for n in names).encode("utf-8", "surrogateescape"), keep=keep)[1], []
    at = 0
    for _ in names:
        end = data.find(b"\n", at)
        size = data[at:max(end, at)].rpartition(b" ")[2]
        if not size.isdigit():  # "<name> missing"
            raise GitError("git cat-file failed")
        out.append(data[end + 1:end + 1 + int(size)])
        at = end + 2 + int(size)
    return out


def read_config(config) -> str:
    """The text of a git config file, "" when it does not exist. git itself answers "not found" for one it cannot open."""
    name = os.path.basename(config)
    try:
        try:
            fd = os.open(config, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            return ""
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise GitUnavailable(f"{name} is not a regular file")
            data = b""
            while part := os.read(fd, 1 << 20):
                data += part
                if len(data) > 1 << 20:
                    raise GitUnavailable(f"{name} is larger than a configuration is")
        finally:
            os.close(fd)
    except OSError as e:
        raise GitUnavailable(f"{name} cannot be read ({e.strerror})") from None
    return data.decode("utf-8", "surrogateescape")


def config(text, args, env) -> str | None:
    """`git config` on one text: no file, repository, user or system config, and no includes followed."""
    rc, out = run(["config", "--file", "-", "--no-includes", *args], "/", env, input=text)
    if rc not in (0, 1):
        raise GitError(f"git config failed (exit {rc})")
    return out if rc == 0 else None


def origin_url(checkout, env) -> str | None:
    """remote.origin.url of the checkout's own .git/config, or None when it has no `remote.origin.*`.

    Read from that file alone, so the identity cannot come from the user's or system's git config
    (remote.*, url.*.insteadOf) or from a legacy .git/remotes file. Any failure is an error, never
    "no remote", and so is an origin without exactly one URL.
    """
    text = read_config(os.path.join(checkout, ".git", "config"))
    if config(text, ["--name-only", "--get-regexp", r"^remote\.origin\."], env) is None:
        return None
    urls = (config(text, ["--null", "--get-all", "remote.origin.url"], env) or "").split("\0")[:-1]
    if len(urls) != 1 or not urls[0]:
        raise canon.RemoteError("remote.origin must have exactly one URL")
    return urls[0]
