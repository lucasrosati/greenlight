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
import hashlib
import os
import pathlib
import resource
import select
import signal
import struct
import sys
import time

from . import executables, providers, statefiles, strictjson

GRACE = 10  # seconds between asking a process to end and killing it
PATIENCE = 60  # seconds after that for whoever is still there, or cannot be seen. Then it is for a person
EMPTY = 2  # looks in a row that have to show nobody: one that begins while the list is made is only in the next one
MARK = "GREENLIGHT_SESSION"
LINUX = sys.platform == "linux"
LOOK = 0.5 if LINUX else 0.25  # seconds between two looks at the process table. On macOS whoever comes and goes between two of them is not seen, and on Linux it is adopted
ROUND = 80_000  # macOS gives 99,999 numbers one after another, without those in use: after so many processes none can have been given again
WHY = ("exited", "timed-out", "printed-too-much", "disk-full", "stopped", "not-written-down", "not-seen")  # why a session was over


def command() -> list:
    return [executables.PYTHON, "-I", "-S", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from greenlight_core import supervisor; supervisor.main()", str(pathlib.Path(__file__).resolve().parents[1])]


# ------------------------------------------------------------------------------------------ what the system says
_LIBC, _TEXT = ctypes.CDLL(None), ctypes.create_string_buffer(1 << 20)  # once: a look asks thousands of times


def _sysctl(name) -> bytes | None:
    """What macOS says of one name, or of one number after another: nothing when there is no such process, and None when it fails."""
    size = ctypes.c_size_t(len(_TEXT))
    failed = _LIBC.sysctlbyname(name, _TEXT, ctypes.byref(size), None, 0) if isinstance(name, bytes) else _LIBC.sysctl((ctypes.c_int * len(name))(*name), len(name), _TEXT, ctypes.byref(size), None, 0)
    return None if failed else ctypes.string_at(_TEXT, size.value)


def private():
    """Nobody gets a copy of the memory of this process when it crashes: the prompt would be in it. Before it hears of one."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))
    if LINUX and _LIBC.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE: a program of the host that collects crashes does not ask for that limit
        raise OSError("the system does not keep the memory of this process to itself")


def boot() -> str:
    """Another one each time the computer starts: then no process of before is left, whatever its number."""
    said = pathlib.Path("/proc/sys/kernel/random/boot_id").read_bytes() if LINUX else _sysctl(b"kern.bootsessionuuid")
    if not said or not said.strip(b"\0\n"):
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
        if there is not None and (not there or there[36] == 5):  # SZOMB: it has ended, and nobody has waited for it yet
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


def digest(mark) -> str:
    """What is written down of a mark: whoever reads that does not have it."""
    return hashlib.sha256(mark.encode()).hexdigest()


def marked(pid, mark) -> bool:
    """Whether a process has the mark with this digest in its environment. macOS does not show the one of a program that comes with it: then this says no."""
    if LINUX:
        env = []
        with contextlib.suppress(OSError):
            env = pathlib.Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    else:  # KERN_PROCARGS2: how many arguments, the program, zeros, the arguments, and then the environment
        said = _sysctl((1, 49, pid)) or b"\0" * 4
        env = said[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")[int.from_bytes(said[:4], sys.byteorder):]
    return any(hashlib.sha256(e.partition(b"=")[2]).hexdigest() == mark for e in env if e.startswith(f"{MARK}=".encode()))


# ------------------------------------------------------------------------------------------ one process, and no other
def _hold(pid) -> tuple:
    """(who has this number now, as in table(), and what names that one to the kernel, and nobody who gets the number later): a descriptor on Linux, and the version of the process on macOS."""
    if not LINUX:
        who, _, version = _unique(pid)  # both at one moment
        return who and str(who), version
    if int(pathlib.Path("/proc/sys/kernel/pid_max").read_bytes()) - int(pathlib.Path("/proc/loadavg").read_bytes().split()[3].partition(b"/")[2]) < 20_000:
        raise OSError("so few numbers are free that one could come again within one tick, which is what tells two processes apart")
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
    try:
        _, held = _hold(own)
    except OSError as e:
        raise OSError(f"this system does not give a signal to one process only ({e})") from None
    good = held is not None and _signal(own, held, 0 if LINUX else signal.SIGCONT)
    if LINUX:
        os.close(held)
    if not good or not LINUX and _signal(own, held ^ 1, signal.SIGCONT):  # a version that it does not have
        raise OSError("this system does not give a signal to one process only")


# ------------------------------------------------------------------------------------------ who belongs to a provider
def nobody(mark) -> dict:
    """What is written before anything starts. "over" says that nothing is left, and that this was proved."""
    return {"boot": boot(), "mark": digest(mark), "pids": {}, "sessions": {}, "over": True}


def _who(pid) -> tuple:
    """(who has this number at this moment, as in table(), and the number of its parent on Linux)."""
    if not LINUX:
        who = _unique(pid)[0]
        return who and str(who), None
    with contextlib.suppress(OSError):
        said = _stat(pid)
        return said[19], int(said[1])
    return None, None


def follow(known, now, parent=None, ever=None) -> dict:
    """What is left in the table `now` of `known`, and all that it started. Only who is proved to belong to it: whoever is found here can be ended.

    `known`: {"pids": {pid: who it is}, "sessions": {pid of who began it: who that one is}, "mark": ...}. `ever`: the numbers for ever of all that ever belonged to it, to which the new ones are added.

    On macOS a process belongs to it that was started by one that does, or ever did: that is a number for ever. So does one in a session that one of them began, if fewer
    than ROUND processes began between both: until then nobody else can have the number of that session. On Linux it is the child of one that does, or of `parent`, who adopts the
    children of those that ended. On both, one with the mark, which it can only have from there. A table is not read in one moment, so what was read in it of a parent, and what is read
    after it, is looked at again: it has to be of the same processes.
    """
    pids = {p: s for p, s in known["pids"].items() if p > 1 and p in now and now[p][2] in (s, None)}  # the same number can be another process now. One of which nothing is said is there
    sessions, ever = {s: who for s, who in known["sessions"].items() if s > 1}, set() if ever is None else ever
    ever |= {int(who) for who in (*known["pids"].values(), *sessions.values())}  # on Linux it says nothing, and nobody asks

    def belongs(p, row):
        its, session, who, own, origin = row
        if own is None:
            return its == parent or its in pids and _who(its)[0] == pids[its] and _who(p) == (who, its) and _who(its)[0] == pids[its]
        return origin in ever or session in sessions and own - int(sessions[session]) < ROUND
    while True:
        sessions |= {p: s for p, s in pids.items() if now[p][1] == p and now[p][3]}
        ever |= {now[p][3] for p in pids if now[p][3]}
        more = [p for p, row in now.items() if p > 1 and p not in pids and row[0] is not None and belongs(p, row)]
        if not more:  # what is left could still have lost everybody who led to it
            more = [p for p, row in now.items() if p > 1 and p not in pids and row[0] is not None and marked(p, known["mark"]) and _who(p)[0] == row[2]]
        if not more:
            return {**known, "pids": pids, "sessions": sessions}
        pids |= {p: now[p][2] for p in more}


def doubtful(known, now, strangers) -> bool:
    """Whether somebody in the table could still be of it, who is not proved to be: nothing is said of that one, and it was not there before; or, on macOS, it has the number of one of its
    sessions, and so many processes began meanwhile that this says nothing. Nobody is ended for that."""
    return any(row[0] is None and p not in strangers or row[3] is not None and row[1] in known["sessions"] and p not in known["pids"] for p, row in now.items())


def read(text) -> dict:
    """What was written down of a session. ValueError if it is not that."""
    known = strictjson.loads(text)
    names = {"pids", "sessions"}
    if not isinstance(known, dict) or not strictjson.fits({k: v for k, v in known.items() if k not in names}, {"boot": str, "mark": str, "over": bool}) \
            or any(not isinstance(known.get(n), dict) or not strictjson.fits(list(known[n].values()), [str]) for n in names):
        raise ValueError("it is not what a supervisor writes")
    return {**known, **{n: {int(p): s for p, s in known[n].items()} for n in names}}


def proved(known) -> bool:
    """Whether it is proved that nothing is left: the supervisor said so at the end, or the computer was started again."""
    return known["over"] is True or known["boot"] != boot()


def left(known) -> dict:
    """{pid: who it is} of the processes that are alive of those that were written down, and of all that they started. That there is none is not a proof."""
    if proved(known):
        return {}
    for _ in range(EMPTY):
        if found := follow(known, table())["pids"]:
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
    for place in statefiles.places(job["env"]):
        out.append(os.open(place, getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY))  # only to ask for its disk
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
            return providers.reviewed(job["reads"], bytes(text), job["review"]) if "review" in job else providers.ADAPTERS[job["reads"]].read(text.decode())._asdict()
    return None


def supervise(job):
    """`job`: files, mark, argv, env, prompt, `where`, the descriptor of its directory, `lock`, the one of the lease, `reads`, whose answer it is, `review`, what it was asked about if it is one of a reviewer, and the limits: timeout_s, the grace and
    the patience, the most bytes it may print and have in one file, how many have to stay free on the disk, and how many may go meanwhile.

    Standard input stays open for as long as Greenlight is there.
    """
    files, own = job["files"], os.getpid() if LINUX else None
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # and for the provider. What else gets a copy of that one: docs/providers.md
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
    known = {**nobody(job["mark"]), "pids": {provider: who}, "sessions": {provider: who} if unique else {}, "over": False}
    ever = set()

    def write_down():
        write(f"{files}.processes", {**known, **{what: {str(p): s for p, s in known[what].items()} for what in ("pids", "sessions")}})
        return known

    def full():
        try:
            return any(statefiles.free(fd) < before - job["disk"] for fd, before in disks)  # at least what is to be spared was left at the start
        except OSError:
            return True
    written = write_down()  # before it does anything: if this fails, or this process is killed here, it never does
    strangers = {p for p, row in now.items() if row[0] is None}  # nothing was said of them before it began: they are not of it
    prints, printed, answer, sources = {out: "out", err: "err"}, {"out": 0, "err": 0}, bytearray(), [0, woken]
    began = looked = time.monotonic()
    why, since, status, told, over = None, began, None, set(), False
    childless = asked = unwritten = sure = False
    gone = None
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
                    if "review" not in job:
                        answer.clear()
                    elif fd == out:  # what a reviewer said is wrong is heard also in a part of it
                        answer += part[:room]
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
            except (OSError, ValueError):
                now = None
            with contextlib.suppress(BlockingIOError):
                asked |= bool(set(os.read(woken, 4096)) & {signal.SIGTERM, signal.SIGHUP, signal.SIGINT})
            try:
                for _ in range(1000):  # and not until there is none: somebody could go on without end
                    ended = os.waitpid(-1, os.WNOHANG)
                    if not ended[0]:
                        break
                    (now or {}).pop(ended[0], None)  # its number is free from here on
                    if ended[0] == provider:
                        status = ended[1]
            except ChildProcessError:  # on Linux, where it adopts them, that is the proof that nobody is left: a look at the table can miss who is just being started
                childless = True
            moment, seen = time.monotonic(), time.time_ns()  # after both looks, and not before: until then somebody of it could write
            if now is not None or own and childless:
                known, looked = follow(known, now or {}, own, ever), moment
                empty = 0 if known["pids"] or doubtful(known, now or {}, strangers) else empty + 1
                gone = None if not (childless and empty) else gone or seen  # the first of the looks that prove it: what is changed from here on is of somebody else
            if known != written:
                try:
                    written = write_down()
                except OSError:  # whoever comes after this process would not know of them. It is tried again at the next look
                    unwritten = True
            if why is None:
                why = "printed-too-much" if over else "disk-full" if full() else "timed-out" if moment - began >= job["timeout_s"] else "stopped" if asked else "not-written-down" if unwritten else "not-seen" if moment - looked >= job["grace"] else "exited" if status is not None else None
                since = moment
            if childless and empty >= EMPTY and (over or not prints) and _nobody_has([last_one, *prints]):  # somebody who is not known can still have what the provider was given
                sure = True
                break
            if why:
                if moment - since >= job["grace"] + job["patience"]:
                    break
                filled = full()  # what stayed behind goes on writing
                why = "disk-full" if filled and why == "exited" else why
                last = over or filled or moment - since >= job["grace"]  # it would fill the disk meanwhile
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
    if why == "exited" and full():  # or writing, until the very end
        why = "disk-full"
    known["over"] = sure
    with contextlib.suppress(OSError):  # then nobody says that it was proved
        write_down()
    write(f"{files}.end", {"why": why, "gone": gone if sure else None, "exit": None if status is None else os.waitstatus_to_exitcode(status), "duration_ms": int((since - began) * 1000), "stopped": len(told - {provider}), "printed": printed, "said": _said(job, answer)})


def main():
    private()
    said = b""
    while not said.endswith(b"\n"):
        part = os.read(0, 1 << 20)
        if not part:
            return  # Greenlight was gone before it had said everything
        said += part
    supervise(strictjson.loads(said.decode()))
