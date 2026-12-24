"""Which programs Greenlight may start, and the only place that starts one (P3.1).

A program is looked for in a fixed list of directories, never in the caller's PATH, or named by an absolute
path in its own variable. Either way it must pass the same rule: every file, directory and link on the way to
it belongs to root or to this user, cannot be changed by others, and is not inside a git repository.

bin/greenlight applies the same rule in bash to choose the Python that runs this file. The two are kept equal
by tests/core/test_executables.py.
"""
from __future__ import annotations

import contextlib
import os
import resource
import stat
import subprocess
import sys

DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin", "/usr/bin", "/bin")
HOMEBREW = "/opt/homebrew"  # on Apple Silicon the prefix is itself Homebrew's git clone
PYTHON = sys.executable  # the launcher sets the path it chose: sys.executable can already be past its links
_VARIABLES = {"git": "GREENLIGHT_GIT", "gh": "GH_BIN", "ssh-keygen": "GREENLIGHT_SSH_KEYGEN"}
# groups that may write: root's, this user's private one (Linux), and on macOS the administrators, who own Homebrew
_GROUPS = {0, os.geteuid()} | ({80} if sys.platform == "darwin" else set())


class ProgramError(RuntimeError):
    """A program Greenlight needs is missing or cannot be trusted (exit code 2)."""


def _steps(path) -> list[str]:
    """Every directory, link and file the system goes through to reach `path`, each one without links before it."""
    steps, at, rest = ["/"], "", path.split("/")
    while rest:
        part = rest.pop(0)
        if part == "..":
            at = os.path.dirname(at).rstrip("/")
        elif part not in ("", "."):
            steps.append(f"{at}/{part}")
            if os.path.islink(steps[-1]):
                link = os.readlink(steps[-1])
                rest = link.split("/") + rest
                at = "" if link.startswith("/") else at
            else:
                at = steps[-1]
    return steps


def _repository(d) -> bool:
    return os.path.lexists(f"{d}/.git") or os.path.exists(f"{d}/HEAD") and os.path.exists(f"{d}/refs")


def why_not(path) -> str | None:
    """Why the program `path` cannot be trusted; None when it can."""
    if not path.startswith("/"):
        return "is not an absolute path"
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return "is not an executable file"
    steps = _steps(path)
    if any("\n" in s for s in steps):
        return "has a line break in its path"
    if any(_repository(s) for s in steps if s != HOMEBREW and not os.path.islink(s)):
        return "is inside a git repository"
    for st in map(os.lstat, steps):
        if st.st_uid not in (0, os.geteuid()):
            return "belongs to another user"
        shared = st.st_mode & 0o002 or st.st_mode & 0o020 and st.st_gid not in _GROUPS
        if shared and not stat.S_ISLNK(st.st_mode) and not (stat.S_ISDIR(st.st_mode) and st.st_mode & stat.S_ISVTX):
            return "can be changed by other users"
    return None


def find(name, env) -> str:
    """The absolute path of one of the programs. An explicit one that cannot be trusted is refused, never replaced."""
    variable = _VARIABLES[name]
    explicit = env.get(variable)
    if explicit:
        why = why_not(explicit)
        if why:
            raise ProgramError(f"{variable} ({explicit!r}) {why}; it is not run")
        return explicit
    refused = []
    for path in (f"{d}/{name}" for d in DIRS):
        if os.path.lexists(path):
            why = why_not(path)
            if not why:
                return path
            refused.append(f"{path} {why}")
    raise ProgramError("; ".join([f"{name} was not found in {', '.join(DIRS)} (set {variable} to its absolute path)", *refused]))


def refuse_untrusted(env):
    """An explicit choice is checked in every command, also in those that would not run it."""
    for name, variable in _VARIABLES.items():
        if env.get(variable):
            find(name, env)


def refuse_inside(roots, env):
    """The authorized roots hold the projects' files: neither this Python nor git or gh may come from there."""
    programs = {"Python": PYTHON}
    for name in _VARIABLES:
        with contextlib.suppress(ProgramError):  # missing: only a command that needs it fails
            programs[name] = find(name, env)
    for name, path in programs.items():
        if any(os.path.samefile(step, root) for step in _steps(path) for root in roots):
            raise ProgramError(f"{name} ({path}) is inside an authorized root; it is not used")


def run(name, args, env, input="", **options) -> subprocess.CompletedProcess:
    """Run git, gh or ssh-keygen. Whatever they start in turn comes from the operating system's own directories."""
    return run_given(name, [find(name, env), *args], env, input, **options)


def given(what, path) -> str:
    """`path`, if the host may use the program that it names there: the same rule as for a variable."""
    why = why_not(path)
    if why:
        raise ProgramError(f"{what} ({path!r}) {why}; it is not run")
    return path


def start(argv, env, **options) -> subprocess.Popen:
    """Start a program that find() or given() accepted, and do not wait for it. It gets this environment, and no other."""
    return subprocess.Popen(argv, env=env, **options)


def become(argv, env):
    """The same, in the place of this process."""
    os.execve(argv[0], argv, env)


def limit_files(most):
    """No file that this process writes, or whatever it starts, gets larger than this many bytes: the kernel keeps to it. It is not raised above what it is."""
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    most = most if hard == resource.RLIM_INFINITY else min(most, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (most, most))


def run_given(what, argv, env, input="", **options) -> subprocess.CompletedProcess:
    """Run a program that find() or given() accepted."""
    try:
        return subprocess.run(argv, env={**env, "PATH": "/usr/bin:/bin"}, input=input, **options)
    except OSError as e:
        raise ProgramError(f"{what} ({argv[0]}) could not be started ({e.strerror})") from None
