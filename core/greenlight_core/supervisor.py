"""The process between Greenlight and a program that it does not trust, and what it knows of the processes that this one started (B3; docs/providers.md).

attempts.py starts command() as a program of its own. It starts the provider (or LOAD_CHECK), and ends it when its time is over, when it prints too much, when the disk
gets full and when Greenlight is gone. It does not end before everything the provider started has. All that time it holds the lock of the lease, which it inherited, so
nobody else can work on the project.

The provider does not get that lock. It gets a pipe that nobody uses, and gives it to what it starts: while its other end is open, somebody is there. Some programs, such
as Node, do not hand on what they inherited. So this process also looks at the process table a few times each second, and writes down who belongs to the provider: by its
parent, by who started it, by its session, or by a mark in its environment that nobody else can have, and which every process gets from the one that starts it.
Only who belongs to it is ever ended, one at a time, and never by a name.

It says that nobody is left only when that is proved. Otherwise, and when it was killed itself, a person has to look (leases.Holder.quiet).

What the provider prints goes through this process and nowhere else. It is read up to a limit, for numbers and known words (providers.py), and none of it is written anywhere.

It gets what it has to do on its standard input, never as an argument or in a file.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
import pathlib
import resource
import select
import signal
import struct
import sys
import time

from . import approvals, executables, providers, statefiles, strictjson

GRACE = 10  # seconds between asking a process to end and killing it
PATIENCE = 60  # seconds after that for whoever is still there, or cannot be seen. Then it is for a person
EMPTY = 2  # looks that have to show nobody: one that begins while the list is made is only in the next one
MARK = "GREENLIGHT_SESSION"
LINUX = sys.platform == "linux"
LOOK = 0.5 if LINUX else 0.25  # seconds between two looks at the process table. On macOS whoever comes and goes between two of them is not seen, and on Linux it is adopted
ROUND = 50_000 if not LINUX else int(pathlib.Path("/proc/sys/kernel/pid_max").read_bytes()) // 2  # so many processes after which a number can be given again: half of what there is
WHY = ("exited", "timed-out", "printed-too-much", "disk-full", "stopped", "not-written-down", "not-seen")  # why a session was over


def command() -> list:
    return [executables.PYTHON, "-I", "-S", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from greenlight_core import supervisor; supervisor.main()", str(pathlib.Path(__file__).resolve().parents[1])]


# ------------------------------------------------------------------------------------------ what the system says
_LIBC, _TEXT = ctypes.CDLL(None), ctypes.create_string_buffer(1 << 20)  # once: a look asks thousands of times


def _sysctl(name) -> bytes:
    """What macOS says of one name, or of one number after another; empty if it does not."""
    size = ctypes.c_size_t(len(_TEXT))
    failed = _LIBC.sysctlbyname(name, _TEXT, ctypes.byref(size), None, 0) if isinstance(name, bytes) else _LIBC.sysctl((ctypes.c_int * len(name))(*name), len(name), _TEXT, ctypes.byref(size), None, 0)
    return b"" if failed else ctypes.string_at(_TEXT, size.value)


def boot() -> str:
    """Another one each time the computer starts: then no process of before is left, whatever its number."""
    said = pathlib.Path("/proc/sys/kernel/random/boot_id").read_bytes() if LINUX else _sysctl(b"kern.bootsessionuuid")
    if not said.strip(b"\0\n"):
        raise OSError("the system does not say when it was started")
    return said.strip(b"\0\n").decode()


def _stat(pid) -> list:
    """What Linux says of a process, from its state on."""
    with open(f"/proc/{pid}/stat", encoding="latin-1") as f:
        return f.read().rpartition(")")[2].split()


def _info(pid, flavor, size) -> bytes | None:
    """What macOS says of one process (libproc.h), all of it at one moment. None if it is gone, and for a moment while it changes its program."""
    said = ctypes.create_string_buffer(size)
    return said.raw if _LIBC.proc_pidinfo(pid, flavor, ctypes.c_uint64(0), said, size) == size else None


def _unique(pid) -> tuple:
    """(its number for ever, the one of who started it, its version), of macOS: no other process gets the first two before the computer starts again, and it has another version
    after each change of its program. Or three times None."""
    said = _info(pid, 17, 56)  # PROC_PIDUNIQIDENTIFIERINFO
    return struct.unpack_from("QQI", said, 16) if said else (None, None, None)


def _row(pid) -> tuple | None:
    """What table() has of a process on macOS. All of it is of the same one: whoever has this number is asked before and after."""
    for _ in range(20):
        (who, origin, _), short, session = _unique(pid), _info(pid, 13, 64), None  # PROC_PIDT_SHORTBSDINFO: its number, and its parent's
        with contextlib.suppress(ProcessLookupError):
            session = os.getsid(pid)
        if who and short and session is not None and _unique(pid)[0] == who:
            return struct.unpack_from("I", short, 4)[0], session, str(who), who, origin
        there = _sysctl((1, 14, 1, pid))  # KERN_PROC_PID, which also shows one that changes its program
        if not there or there[36] == 5:  # SZOMB: it has ended, and nobody has waited for it yet
            return None
        time.sleep(0.001)
    return None, None, None, None, None


def table() -> dict:
    """{pid: (its parent, its session, who it is, its number for ever, the one of who started it)} of every process that has not ended.

    Who it is tells it from any other one that has this number before or after: the number for ever on macOS, and when it was started on Linux, which has no such number.
    Of one that is there, and of which nothing is said, all of it is None.
    """
    out = {}
    if LINUX:
        for pid in filter(str.isdigit, os.listdir("/proc")):
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                state, parent, _, session, *rest = _stat(pid)
                if state not in "ZX":
                    out[int(pid)] = (int(parent), int(session), rest[15], None, None)
        return out
    pids = (ctypes.c_int * (_LIBC.proc_listallpids(None, 0) + 1000))()
    count = _LIBC.proc_listallpids(pids, ctypes.sizeof(pids))
    if not 0 < count < len(pids):
        raise OSError("the system does not say which processes there are")
    for pid in pids[:count]:
        if row := _row(pid):
            out[pid] = row
    return out


def born(now) -> int:
    """How many processes began since the computer started. On macOS as far as the table shows: its numbers for ever are given one after another."""
    if LINUX:
        return int(pathlib.Path("/proc/stat").read_bytes().partition(b"\nprocesses ")[2].split(None, 1)[0])
    return max((row[3] or 0 for row in now.values()), default=0)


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


# ------------------------------------------------------------------------------------------ one process, and no other
def _hold(pid) -> tuple:
    """(who has this number now, as in table(), and what names that one to the kernel, and nobody who gets the number later): a descriptor on Linux, and the version of the process on macOS."""
    if not LINUX:
        who, _, version = _unique(pid)  # both at one moment
        return who and str(who), version
    held = os.pidfd_open(pid)  # first it is held, and then it is looked at
    try:
        return _stat(pid)[19], held
    except BaseException:
        os.close(held)
        raise


def _signal(pid, held, number) -> bool:
    if LINUX:
        signal.pidfd_send_signal(held, number)
        return True
    token = (ctypes.c_uint32 * 8)()  # audit_token_t
    token[5], token[7] = pid, held
    return _LIBC.proc_signal_with_audittoken(ctypes.byref(token), number) == 0


def end(pid, who, number) -> bool:
    """Give this signal to the process that has this number and is `who`, as in table(), and to no other: the number alone can be of somebody else by now. Whether it got it.

    The only place of the core that ends a process which is not its own child. There is no signal to a group, to a name or to everybody.
    """
    if pid <= 1:  # for the kernel, 0 and what is below are groups, and -1 is everybody
        return False
    with contextlib.suppress(OSError):  # it is gone, or of another user
        its, held = _hold(pid)
        try:
            return its is not None and its == who and _signal(pid, held, number)
        finally:
            if LINUX:
                os.close(held)
    return False


def _can_end():
    """Refuse a system where a signal cannot be given to one process only."""
    own = os.getpid()
    _, held = _hold(own)
    good = held is not None and _signal(own, held, 0 if LINUX else signal.SIGCONT)
    if LINUX:
        os.close(held)
    if not good or not LINUX and _signal(own, held ^ 1, signal.SIGCONT):  # a version that it does not have
        raise OSError("this system does not give a signal to one process only")


# ------------------------------------------------------------------------------------------ who belongs to a provider
def nobody(mark) -> dict:
    """What is written before anything starts. "over" says that nothing is left, and that this was proved."""
    return {"boot": boot(), "mark": mark, "pids": {}, "sessions": {}, "unique": [], "before": [], "over": True}


def follow(known, now, parent=None, fresh=True) -> dict:
    """What is left in the table `now` of `known`, and all that it started.

    `known`: {"pids": {pid: who it is}, "sessions": {pid of who began it: [who that one is, looks in a row that showed nobody in it]}, "unique": the numbers for ever of those pids, "before": of those at the look before, "mark": ...}.
    A process belongs to it that is a child of one that does, was started by one that does or did in the last two looks, is in a session that one of them began, or is marked. `parent`
    gets the children of those that ended. A look is not one moment. So what a number says of a parent or of a session only counts while it is `fresh`: when no number can have been given
    again since the last look began.
    """
    began, unsaid = {p: row[2] for p, row in now.items()}, any(row[1] is None for row in now.values())
    pids = {p: s for p, s in known["pids"].items() if p > 1 and p in now and began[p] in (s, None)}  # the same number can be another process now. One of which nothing is said is there
    sessions, unique = {}, {*known["unique"], *known["before"]}
    for s, (when, empty) in known["sessions"].items() if fresh else ():  # and another session: one where nobody is seen any more is forgotten, but not at once (see EMPTY)
        empty = 0 if any(row[1] == s for row in now.values()) else empty if unsaid else empty + 1
        if s > 1 and began.get(s, when) in (when, None) and empty < EMPTY:
            sessions[s] = [when, empty]
    while True:
        sessions = {**{p: [s, 0] for p, s in pids.items() if now[p][1] == p}, **sessions}  # only those that one of them began: in another one there are others
        unique |= {now[p][3] for p in pids if now[p][3]}
        more = [p for p, (its, session, _, _, origin) in now.items() if p > 1 and p not in pids and its is not None and (its == parent or origin in unique or fresh and (its in pids or session in sessions))]
        if not more:  # what is left could still have lost everybody who led to it
            more = [p for p in now if p > 1 and p not in pids and began[p] is not None and marked(p, known["mark"])]
        if not more:
            its = {now[p][3] for p in pids if now[p][3]}
            return {**known, "pids": pids, "sessions": sessions, "unique": sorted(its | set(known["unique"]) if unsaid else its), "before": known["before"] if unsaid else known["unique"]}
        pids |= {p: began[p] for p in more}


def read(text) -> dict:
    """What was written down of a session. ValueError if it is not that."""
    known = strictjson.loads(text)
    if not isinstance(known, dict) or not approvals.fits({**known, "pids": [], "sessions": []}, {"boot": str, "mark": str, "pids": [str], "sessions": [str], "unique": [int], "before": [int], "over": bool}):
        raise ValueError("it is not what a supervisor writes")
    known = {**known, **{what: {int(p): s for p, s in known[what].items()} for what in ("pids", "sessions")}}
    if not approvals.fits(list(known["pids"].values()), [str]) or any(not isinstance(s, list) or list(map(type, s)) != [str, int] for s in known["sessions"].values()):
        raise ValueError("it is not what a supervisor writes")
    return known


def proved(known) -> bool:
    """Whether it is proved that nothing is left: the supervisor said so at the end, or the computer was started again."""
    return known["over"] is True or known["boot"] != boot()


def left(known) -> dict:
    """{pid: who it is} of the processes that are alive of those that were written down, and of all that they started. That there is none is not a proof."""
    if proved(known):
        return {}
    for _ in range(EMPTY):
        if found := follow(known, table(), fresh=False)["pids"]:  # nobody has looked for a while
            return found
        time.sleep(0.05)
    return {}


# ------------------------------------------------------------------------------------------ the program
def write(path, value):
    """All of it or nothing, also when this process is killed meanwhile."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(f"{path}.new")
    with open(f"{path}.new", "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        f.write(strictjson.dumps(value))
    os.replace(f"{path}.new", path)


def _start(job, streams, kept, gate, opens) -> int:
    """The provider, in a session of its own. It waits at the gate, and ends there if this process does."""
    pid = os.fork()
    if pid:
        return pid
    try:
        os.close(opens)
        os.setsid()
        for s in (signal.SIGPIPE, signal.SIGXFSZ):  # Python ignores both, and a program that is started inherits that
            signal.signal(s, signal.SIG_DFL)
        executables.limit_files(job["file"])
        if os.read(gate, 1):
            for theirs, own in enumerate(streams):
                os.dup2(own, theirs)
            os.set_inheritable(kept, True)
            os.fchdir(job["where"])
            executables.become(job["argv"], {**job["env"], MARK: job["mark"]})
    finally:
        os._exit(127)


def _places(job) -> list:
    """A descriptor for every place where the provider is expected to write."""
    out = [job["where"], os.open(os.path.dirname(job["files"]), os.O_RDONLY)]
    for name in ("HOME", "TMPDIR"):
        with contextlib.suppress(KeyError, FileNotFoundError):
            out.append(os.open(job["env"][name], os.O_RDONLY | os.O_DIRECTORY))
    return out


def _nobody_has(ours) -> bool:
    """Whether the other end of each of these pipes is closed everywhere."""
    ends = select.poll()
    for fd in ours:
        ends.register(fd, select.POLLIN)
    return sum(bool(said & select.POLLHUP) for _, said in ends.poll(0)) == len(ours)


def _said(job, text) -> dict | None:
    """What the answer says, as numbers and known words, or None if it is no answer."""
    if job["reads"]:
        with contextlib.suppress(LookupError, TypeError, ValueError, AttributeError):
            return providers.ADAPTERS[job["reads"]].read(text.decode())._asdict()
    return None


def supervise(job):
    """`job`: files, mark, argv, env, prompt, `where`, the descriptor of its directory, `lock`, the one of the lease, `reads`, whose answer it is, and the limits: timeout_s, the grace and
    the patience, the most bytes it may print and have in one file, how many have to stay free on the disk, and how many may go meanwhile.

    Standard input stays open for as long as Greenlight is there.
    """
    files, own = job["files"], os.getpid() if LINUX else None
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # a copy of the memory of this process, or of the provider, would have what was said
    for fd in filter(None, (job["where"], job["lock"])):  # whoever has the lock could let go of it
        os.set_inheritable(fd, False)
    _can_end()
    if own and _LIBC.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER: a process that lost its parent becomes a child of this one
        raise OSError("the system does not let this process adopt what the provider starts")
    woken, wakes = os.pipe()
    os.set_blocking(wakes, False)
    os.set_blocking(woken, False)
    signal.set_wakeup_fd(wakes)  # it gets the number of each signal
    for s in (signal.SIGCHLD, signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, lambda *_: None)
    places, prompt = _places(job), job["prompt"].encode()
    (gate, opens), (theirs, feed), (out, prints_out), (err, prints_err), (last_one, kept) = (os.pipe() for _ in range(5))
    provider = _start(job, (theirs, prints_out, prints_err), kept, gate, opens)
    for fd in (gate, theirs, prints_out, prints_err, kept):
        os.close(fd)
    for fd in (feed, out, err):
        os.set_blocking(fd, False)
    now = table()
    *_, who, unique, _ = now[provider]
    if who is None:
        raise OSError("the system does not say who the provider is")
    known = {**nobody(job["mark"]), "pids": {provider: who}, "sessions": {provider: [who, 0]}, "unique": [unique] if unique else [], "over": False}

    def write_down():
        write(f"{files}.processes", {**known, **{what: {str(p): s for p, s in known[what].items()} for what in ("pids", "sessions")}})
        return known

    def full():
        try:
            return any(statefiles.free(fd) < before - job["disk"] for fd, before in disks)  # at least what is to be spared was left at the start
        except OSError:
            return True
    written = write_down()  # before it does anything: if this fails, or this process is killed here, it never does
    counts, strangers, fresh = [born(now)] * 2, {p for p, row in now.items() if row[0] is None}, True  # those of whom nothing was said before it began are not of it
    prints, printed, answer, sources = {out: "out", err: "err"}, {"out": 0, "err": 0}, bytearray(), [0, woken]
    began = looked = time.monotonic()
    why, since, status, told, over = None, began, None, set(), False
    childless = asked = unwritten = late = sure = False
    look, empty = began, 0
    disks = [(fd, statefiles.free(fd)) for fd in places]  # at the last moment
    if any(free < job["spare"] + job["disk"] for _, free in disks):
        why = "disk-full"  # the gate stays closed: it never begins
    else:
        os.write(opens, b"x")
    os.close(opens)
    try:
        while True:
            news = False
            ready, takes, _ = select.select([*sources, *(() if over else prints)], [feed] if prompt else [], [], max(0, look - time.monotonic()))
            if takes:
                try:
                    prompt = prompt[os.write(feed, prompt[:1 << 16]):]
                except BlockingIOError:
                    pass
                except BrokenPipeError:  # it does not read any more
                    prompt = b""
            if not prompt and feed is not None:
                os.close(feed)
                feed = None
            for fd in [fd for fd in ready if fd in prints]:
                room = job["bytes"] - sum(printed.values())
                part = os.read(fd, min(1 << 16, room + 1))  # one byte more only tells that there is more: it is not kept or counted, and nothing is read after it
                printed[prints[fd]] += min(len(part), room)
                if not part:
                    os.close(fd)
                    del prints[fd]
                elif len(part) > room:
                    over = news = True
                    answer.clear()
                    break
                elif fd == out:
                    answer += part
            if 0 in ready and not os.read(0, 4096):
                sources.remove(0)
                asked = news = True
            if not news and woken not in ready and time.monotonic() < look:
                continue
            try:
                now = table()
                counts = [*counts, born(now)]
                fresh = fresh and counts[-1] - counts[-3] < ROUND  # since before the last look began. If not, it is for a person in the end
            except (OSError, ValueError):
                now = None
            with contextlib.suppress(BlockingIOError):
                asked |= bool(set(os.read(woken, 4096)) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
            try:
                while (ended := os.waitpid(-1, os.WNOHANG))[0]:
                    (now or {}).pop(ended[0], None)  # its number is free from here on
                    if ended[0] == provider:
                        status, late = ended[1], time.monotonic() - began >= job["timeout_s"]
            except ChildProcessError:  # on Linux, where it adopts them, that is the proof that nobody is left: a look at the table can miss who is just being started
                childless = True
            moment = time.monotonic()
            if now is not None or own and childless:
                known, looked = follow(known, now or {}, own, fresh), moment
                somebody = known["pids"] or any(row[0] is None and p not in strangers for p, row in (now or {}).items())
                empty = 0 if somebody else empty + 1
            if known != written:
                try:
                    written = write_down()
                except OSError:  # whoever comes after this process would not know of them. It is tried again at the next look
                    unwritten = True
            if why is None:
                late = late if status is not None else moment - began >= job["timeout_s"]
                why = "printed-too-much" if over else "disk-full" if full() else "timed-out" if late else "stopped" if asked else "not-written-down" if unwritten else "not-seen" if moment - looked >= job["grace"] else "exited" if status is not None else None
                since = moment
            if childless and empty >= EMPTY and fresh and (over or not prints) and _nobody_has([last_one, *prints]):  # somebody who is not known can still have what the provider was given
                sure = True
                break
            if why:
                if moment - since >= job["grace"] + job["patience"]:
                    break
                last = over or moment - since >= job["grace"] or full()  # it would fill the disk meanwhile
                for pid, its in known["pids"].items():
                    if (last or pid not in told) and end(pid, its, signal.SIGKILL if last else signal.SIGTERM):
                        told.add(pid)
            look = time.monotonic() + (0.05 if why and moment - since < 2 else LOOK)
    except BaseException:  # a mistake here is no reason to leave the provider alone
        for pid, its in known["pids"].items():
            end(pid, its, signal.SIGKILL)
        raise
    if why == "exited" and over:  # what stayed behind went on printing
        why = "printed-too-much"
    known["over"] = sure
    with contextlib.suppress(OSError):  # then nobody says that it was proved
        write_down()
    write(f"{files}.end", {"why": why, "exit": None if status is None else os.waitstatus_to_exitcode(status), "duration_ms": int((since - began) * 1000), "stopped": len(told - {provider}), "printed": printed, "said": _said(job, answer)})


def main():
    said = b""
    while not said.endswith(b"\n"):
        part = os.read(0, 1 << 20)
        if not part:
            return  # Greenlight was gone before it had said everything
        said += part
    supervise(strictjson.loads(said.decode()))
