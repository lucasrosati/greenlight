"""The process between Greenlight and a provider, and what it knows of the processes that provider started (B3; docs/providers.md).

attempts.py starts command() as a program of its own. It starts the provider, ends it when its time is over, when it prints too much and when
Greenlight is gone, and does not end before everything the provider started has. All that time it holds the lock of the lease, which it inherited, so nobody else can
work on the project.

That lock alone is not enough: some programs, such as Node, do not give what they inherited to what they start. So this process also looks at the
process table twice a second, and writes down who belongs to the provider: by its parent, its session, or a mark in its environment, which every process
gets from the one that starts it. left() goes on from there when this process was killed too.

It gets what it has to do on its standard input, never as an argument or in a file.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
import pathlib
import select
import signal
import subprocess
import sys
import tempfile
import time

from . import executables, strictjson

LOOK = 0.5  # seconds between two looks at the process table
GRACE = 10  # seconds between asking a process to end and killing it
EMPTY = 2  # looks that have to show nobody: while a process changes its program, macOS does not say for a moment in which session it is
MARK = "GREENLIGHT_SESSION"
LINUX = sys.platform == "linux"


def command() -> list:
    return [executables.PYTHON, "-I", "-S", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from greenlight_core import supervisor; supervisor.main()", str(pathlib.Path(__file__).resolve().parents[1])]


# ------------------------------------------------------------------------------------------ what the system says
def _sysctl(name) -> bytes:
    """What macOS says of one name, or of one number after another; empty if it does not."""
    size, text, libc = ctypes.c_size_t(1 << 20), ctypes.create_string_buffer(1 << 20), ctypes.CDLL(None)
    failed = libc.sysctlbyname(name, text, ctypes.byref(size), None, 0) if isinstance(name, bytes) else libc.sysctl((ctypes.c_int * len(name))(*name), len(name), text, ctypes.byref(size), None, 0)
    return b"" if failed else ctypes.string_at(text, size.value)


def boot() -> str:
    """Another one each time the computer starts: then no process of before is left, whatever its number."""
    said = pathlib.Path("/proc/sys/kernel/random/boot_id").read_bytes() if LINUX else _sysctl(b"kern.bootsessionuuid")
    if not said.strip(b"\0\n"):
        raise OSError("the system does not say when it was started")
    return said.strip(b"\0\n").decode()


def table() -> dict:
    """{pid: (its parent, its session, when it started)} of every process that has not ended."""
    out = {}
    if LINUX:
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError), open(f"/proc/{pid}/stat", encoding="latin-1") as f:
                state, parent, _, session, *rest = f.read().rpartition(")")[2].split()
                if state not in "ZX":
                    out[int(pid)] = (int(parent), int(session), rest[15])
        return out
    said = executables.run_given("ps", ["/bin/ps", "-A", "-o", "pid=,ppid=,stat=,lstart="], {"LC_ALL": "C", "TZ": "UTC"}, capture_output=True, encoding="utf-8", check=True, timeout=30).stdout
    for line in said.splitlines():
        pid, parent, state, started = line.split(None, 3)
        if not state.startswith("Z"):  # it has ended, and nobody has waited for it yet
            session = 0
            with contextlib.suppress(ProcessLookupError):  # see EMPTY
                session = os.getsid(int(pid))
            out[int(pid)] = (int(parent), session, started.strip())
    return out


def marked(pid, mark) -> bool:
    """Whether a process has this mark in its environment. macOS does not show the one of a program that comes with it: then this says no."""
    if LINUX:
        env = []
        with contextlib.suppress(OSError):
            env = pathlib.Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    else:  # KERN_PROCARGS2: how many arguments, the program, zeros, the arguments, and then the environment
        said = _sysctl((1, 49, pid))
        env = said[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")[int.from_bytes(said[:4], sys.byteorder):]
    return f"{MARK}={mark}".encode() in env


# ------------------------------------------------------------------------------------------ who belongs to a provider
def follow(known, now, parent=None) -> dict:
    """What is left of `known`, {"pids": {pid: when it started}, "sessions": {pid of who began it: when that one started}, "mark": ...}, in the table `now`, and all that it started.

    A process belongs to it that is a child of one that does, in a session that one of them began, or marked. `parent` gets the children of those that ended.
    """
    began = {p: started for p, (_, _, started) in now.items()}
    pids = {p: s for p, s in known["pids"].items() if began.get(p) == s}  # the same number can be another process now
    sessions = {s: when for s, when in known["sessions"].items() if began.get(s, when) == when}  # and another session. One where nobody is seen now stays: see EMPTY
    while True:
        sessions = {**{p: s for p, s in pids.items() if now[p][1] == p}, **sessions}  # only those that one of them began: in another one there are others
        more = [p for p, (its, session, _) in now.items() if p not in pids and (its in pids or its == parent or session in sessions)]
        if not more:  # what is left could still have lost everybody who led to it
            more = [p for p in now if p not in pids and marked(p, known["mark"])]
        if not more:
            return {**known, "pids": pids, "sessions": sessions}
        pids |= {p: began[p] for p in more}


def left(known) -> set:
    """The processes that are alive of those that were written down, and of all that they started."""
    known = {**known, **{what: {int(p): s for p, s in known[what].items()} for what in ("pids", "sessions")}}
    if known["boot"] != boot() or known["over"]:
        return set()
    for _ in range(EMPTY):
        if found := set(follow(known, table())["pids"]):
            return found
        time.sleep(0.05)
    return set()


# ------------------------------------------------------------------------------------------ the program
def _write(path, value):
    """All of it or nothing, also when this process is killed meanwhile."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(f"{path}.new")
    with open(f"{path}.new", "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        f.write(strictjson.dumps(value))
    os.replace(f"{path}.new", path)


def _start(job, prompt, prints, gate, opens) -> int:
    """The provider, in a session of its own. It waits at the gate, and ends there if this process does."""
    pid = os.fork()
    if pid:
        return pid
    try:
        os.close(opens)
        os.setsid()
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and a program that is started inherits that
        if os.read(gate, 1):
            for theirs, own in enumerate((prompt, *prints)):
                os.dup2(own, theirs)
            os.fchdir(job["where"])
            executables.become(job["argv"], {**job["env"], MARK: job["mark"]})
    finally:
        os._exit(127)


def supervise(job):
    """`job`: files, mark, argv, env, prompt, timeout_s, the grace, the most bytes it may print, and `where`, the descriptor of its directory.

    Standard input stays open for as long as Greenlight is there.
    """
    files, own = job["files"], os.getpid() if LINUX else None
    os.set_inheritable(job["where"], False)
    if own and ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER: a process that lost its parent becomes a child of this one
        raise OSError("the system does not let this process adopt what the provider starts")
    woken, wakes = os.pipe()
    os.set_blocking(wakes, False)
    os.set_blocking(woken, False)
    signal.set_wakeup_fd(wakes)  # it gets the number of each signal
    for s in (signal.SIGCHLD, signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, lambda *_: None)
    gate, opens = os.pipe()
    with tempfile.TemporaryFile(dir=os.path.dirname(files)) as prompt:
        prompt.write(job["prompt"].encode())
        prompt.flush()
        prompt.seek(0)
        prints = [os.open(f"{files}.{x}", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600) for x in ("out", "err")]
        provider = _start(job, prompt.fileno(), prints, gate, opens)
    started = table()[provider][2]
    known = {"boot": boot(), "mark": job["mark"], "pids": {provider: started}, "sessions": {provider: started}, "over": False}

    def write_down():
        _write(f"{files}.processes", {**known, **{what: {str(p): s for p, s in known[what].items()} for what in ("pids", "sessions")}})
        return known

    def printed_now():
        return sum(os.fstat(fd).st_size for fd in prints)
    written = write_down()  # before it does anything: if this fails, or this process is killed here, it never does
    began, why, since, status, told, sources = time.monotonic(), None, None, None, set(), [0, woken]
    childless = asked = unwritten = late = False
    empty = 0
    os.write(opens, b"x")
    while True:
        if 0 in select.select(sources, [], [], 0.05 if why else LOOK)[0] and not os.read(0, 4096):
            sources.remove(0)
            asked = True
        try:
            now = table()
        except (OSError, ValueError, executables.ProgramError, subprocess.SubprocessError):
            now = None
        with contextlib.suppress(BlockingIOError):  # after the look: on macOS the end of `ps` wakes this process too
            asked |= bool(set(os.read(woken, 4096)) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
        try:
            while (ended := os.waitpid(-1, os.WNOHANG))[0]:
                (now or {}).pop(ended[0], None)  # its number is free from here on
                if ended[0] == provider:
                    status, late = ended[1], time.monotonic() - began >= job["timeout_s"]
        except ChildProcessError:  # on Linux, where it adopts them, that is the proof that nobody is left: a look at the table can miss who is just being started
            childless = True
        if now is None and not (own and childless):
            time.sleep(0.05)
            continue  # not to know is not that nobody is left
        known = follow(known, now or {}, own)
        if known != written:
            try:
                written = write_down()
            except OSError:  # whoever comes after this process would not know of them. It is tried again at the next look
                unwritten = True
        if why is None:
            late = late if status is not None else time.monotonic() - began >= job["timeout_s"]
            why = "printed-too-much" if printed_now() > job["bytes"] else "timed-out" if late else "stopped" if asked else "not-written-down" if unwritten else "exited" if status is not None else None
            if why:
                since = time.monotonic()
        empty = 0 if known["pids"] else empty + 1
        if childless and empty >= EMPTY:
            if why == "exited" and printed_now() > job["bytes"]:  # what stayed behind went on printing
                why = "printed-too-much"
            break
        if why:
            last = printed_now() > job["bytes"] or time.monotonic() - since >= job["grace"]  # it would fill the disk meanwhile
            for pid in known["pids"]:
                if last or pid not in told:
                    told.add(pid)
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL if last else signal.SIGTERM)
    known["over"] = True
    with contextlib.suppress(OSError):  # then whoever asks looks once more
        write_down()
    _write(f"{files}.end", {"why": why, "exit": os.waitstatus_to_exitcode(status), "duration_ms": int((since - began) * 1000), "stopped": len(told - {provider})})


def main():
    said = b""
    while not said.endswith(b"\n"):
        part = os.read(0, 1 << 20)
        if not part:
            return  # Greenlight was gone before it had said everything
        said += part
    supervise(strictjson.loads(said.decode()))
