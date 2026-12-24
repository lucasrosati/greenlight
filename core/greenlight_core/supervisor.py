"""The process between Greenlight and a provider, and what it knows of the processes that provider started (B3; docs/providers.md).

attempts.py starts this file as a program of its own. It starts the provider, ends it when its time is over, when it prints too much
and when Greenlight is gone, and does not end before everything the provider started has. All that time it holds the lock of the lease, which it
inherited, so nobody else can work on the project.

That lock alone is not enough: some programs, such as Node, do not give what they inherited to what they start. So this process also looks at the
process table twice a second, and writes down who belongs to the provider: by its parent, its session, or a mark in its environment, which every process
gets from the one that starts it. left() reads that when this process was killed too.

It needs nothing of the rest of the core, and gets what it has to do on its standard input, never as an argument or in a file.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time

LOOK = 0.5  # seconds between two looks at the process table
GRACE = 10  # seconds between asking a process to end and killing it
MARK = "GREENLIGHT_SESSION"


def table() -> dict:
    """{pid: (its parent, its session, when it started)} of every process that has not ended."""
    out = {}
    if sys.platform == "linux":
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError), open(f"/proc/{pid}/stat", encoding="latin-1") as f:
                state, parent, _, session, *rest = f.read().rpartition(")")[2].split()
                if state not in "ZX":
                    out[int(pid)] = (int(parent), int(session), rest[15])
        return out
    said = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], env={"LC_ALL": "C", "TZ": "UTC"}, capture_output=True, text=True, check=True, timeout=30).stdout
    for line in said.splitlines():
        pid, parent, state, started = line.split(None, 3)
        if not state.startswith("Z"):
            with contextlib.suppress(ProcessLookupError):  # it ended meanwhile
                out[int(pid)] = (int(parent), os.getsid(int(pid)), started.strip())
    return out


def marked(pid, mark) -> bool:
    """Whether a process has this mark in its environment. macOS does not show the one of a program that comes with it: then this says no."""
    said = b""
    if sys.platform == "linux":
        with contextlib.suppress(OSError), open(f"/proc/{pid}/environ", "rb") as f:
            said = f.read()
    else:
        size, text = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20)
        if ctypes.CDLL(None).sysctl((ctypes.c_int * 3)(1, 49, pid), 3, text, ctypes.byref(size), None, 0) == 0:  # KERN_PROCARGS2
            said = ctypes.string_at(text, size.value)
    return f"\0{MARK}={mark}\0".encode() in b"\0" + said


def follow(known, now, parent=None) -> dict:
    """What is left of `known`, {"pids": {pid: when it started}, "sessions": [...], "mark": ...}, in the table `now`, and everything that it started.

    A process belongs to it that is a child of one that does, in a session that one of them began, or marked. `parent` gets the children of those that ended.
    """
    pids = {p: s for p, s in known["pids"].items() if p in now and now[p][2] == s}  # the same number can be another process now
    sessions = set(known["sessions"]) & {session for _, session, _ in now.values()}
    while True:
        sessions |= {now[p][1] for p in pids} - {os.getsid(0)}  # whoever looks is not one of them
        more = {p: started for p, (its, session, started) in now.items() if p not in pids and (its in pids or its == parent or session in sessions)}
        if not more:  # what is left could still have lost everybody who led to it
            more = {p: started for p, (_, _, started) in now.items() if p not in pids and p != os.getpid() and marked(p, known["mark"])}
        if not more:
            return {**known, "pids": pids, "sessions": sorted(sessions)}
        pids |= more


def left(directory) -> list[int]:
    """The processes that are alive of all that was started for a run. OSError if that cannot be told: it is never "none"."""
    found = set()
    try:
        for name in os.listdir(directory) if os.path.lexists(directory) else ():
            if name.endswith(".processes"):
                with open(os.path.join(directory, name), encoding="utf-8") as f:
                    known = json.load(f)
                if known["pids"] or known["sessions"]:
                    found |= set(follow({**known, "pids": {int(p): s for p, s in known["pids"].items()}}, table())["pids"])
    except (LookupError, TypeError, ValueError, AttributeError, subprocess.SubprocessError) as e:
        raise OSError(f"what was started for this run cannot be told ({type(e).__name__})") from None
    return sorted(found)


def _write(path, value):
    """All of it or nothing, also when this process is killed meanwhile."""
    with open(f"{path}.new", "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW, 0o600)) as f:
        json.dump(value, f)
    os.replace(f"{path}.new", path)


def _start(job, files, prompt, gate, opens) -> int:
    """The provider, in a session of its own. It waits at the gate, and ends there if this process does."""
    out, err = (os.open(f"{files}.{x}", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600) for x in ("out", "err"))
    pid = os.fork()
    if pid:
        os.close(out)
        os.close(err)
        return pid
    try:
        os.close(opens)
        os.setsid()
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and a program that is started inherits that
        if os.read(gate, 1):
            for theirs, own in enumerate((prompt, out, err)):
                os.dup2(own, theirs)
            os.chdir(job["cwd"])
            os.execve(job["argv"][0], job["argv"], {**job["env"], MARK: job["mark"]})
    finally:
        os._exit(127)


def supervise(job):
    """`job`: files, mark, argv, env, cwd, prompt, timeout_s, the grace, and the most bytes it may print. Standard input stays open for as long as Greenlight is there."""
    files, own = job["files"], os.getpid() if sys.platform == "linux" else None
    if own:
        ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER: a process that lost its parent becomes a child of this one
    woken, wakes = os.pipe()
    os.set_blocking(wakes, False)
    signal.set_wakeup_fd(wakes)  # it gets the number of each signal
    for s in (signal.SIGCHLD, signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, lambda *_: None)
    gate, opens = os.pipe()
    with tempfile.TemporaryFile(dir=os.path.dirname(files)) as prompt:
        prompt.write(job["prompt"].encode())
        prompt.flush()
        prompt.seek(0)
        provider = _start(job, files, prompt.fileno(), gate, opens)
    known = {"pids": {provider: table()[provider][2]}, "sessions": [provider], "mark": job["mark"]}
    _write(f"{files}.processes", known)  # before it does anything: if this fails, or this process is killed here, it never does
    began, why, since, status, told, stopped, sources = time.monotonic(), None, None, None, set(), 0, [0, woken]
    os.write(opens, b"x")
    while True:
        asked = False
        for source in select.select(sources, [], [], 0.05 if why else LOOK)[0]:
            said = os.read(source, 4096)
            asked |= source == 0 and not said or source == woken and bool(set(said) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
            if not said:
                sources.remove(source)
        with contextlib.suppress(ChildProcessError):
            while (ended := os.waitpid(-1, os.WNOHANG))[0]:
                status = ended[1] if ended[0] == provider else status
        try:
            now = table()
        except (OSError, ValueError, subprocess.SubprocessError):
            continue  # not to know is not that nobody is left
        before, known = known, follow(known, now, own)
        if known != before:
            with contextlib.suppress(OSError):
                _write(f"{files}.processes", known)
        if why is None:
            printed = sum(os.stat(f"{files}.{x}").st_size for x in ("out", "err"))
            why = "exited" if status is not None else "stopped" if asked else "timed-out" if time.monotonic() - began >= job["timeout_s"] else "printed-too-much" if printed > job["bytes"] else None
            if why:
                since, stopped = time.monotonic(), len(known["pids"]) if why == "exited" else 0
        if status is not None and not known["pids"]:
            break
        if why:
            last = time.monotonic() - since >= job["grace"]
            for pid in known["pids"]:
                if last or pid not in told:
                    told.add(pid)
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL if last else signal.SIGTERM)
    _write(f"{files}.end", {"why": why, "exit": os.waitstatus_to_exitcode(status), "duration_ms": int((since - began) * 1000), "stopped": stopped})


def main():
    said = b""
    while not said.endswith(b"\n"):
        part = os.read(0, 1 << 20)
        if not part:
            return  # Greenlight was gone before it had said everything
        said += part
    supervise(json.loads(said))


if __name__ == "__main__":
    main()
