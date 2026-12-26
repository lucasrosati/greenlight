"""Where a run works (B3; spec v1 §5, §12, §13; docs/worktrees.md).

Each run has a repository of its own, with one branch that starts at the commit of its claim. It is not a linked worktree of the operator's checkout: git would
write into that checkout, and whoever works in it could change the operator's branches, hooks and configuration. So nothing is written there, and there is no remote either.

The core deletes one thing only: a directory that it made itself, and that is still exactly as it was made, its metadata included. Whatever anybody changed, added
or only touched stays, and so does what cannot be read.

What is in a worktree was written by a worker. No program that its git configuration, attributes or hooks name is started here.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import pathlib
import shutil
import stat
import tempfile
import typing

from . import executables, gitio, journal, onboarding, paths, registry, statefiles

PATIENCE = 600  # seconds for a git command: a repository can be large
LISTING = 64 << 20  # bytes of what git writes to look at a worktree: its index, and the names of the files
SLACK = 1 << 20  # bytes of one file, above twice what a new worktree is thought to need
_ALONE = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.attributesFile", "GIT_CONFIG_VALUE_0": os.devnull}  # nor the attributes of the operator or of the system
_FAILURES = (gitio.GitError, executables.ProgramError, OSError)


class WorktreeError(registry.RegistryError):
    """The worktree is not there, or not provably the one of this run. It is not used, and nothing in it is touched."""


class Unavailable(WorktreeError):
    """It could not be looked at now, because of this computer and not of what is in it. So nothing is known of it, and it can be asked again."""


def _unexamined(e, where) -> WorktreeError:
    """What to say of a worktree when something failed while it was looked at. git only says that it failed. So before that is held against what is there, everything that it reads is read here,
    and something is written where it writes."""
    computer = statefiles.of_the_computer(e)
    if isinstance(e, gitio.GitError) and not computer:
        try:
            computer = statefiles.free(where) < 4 * LISTING
            _inventory(where / ".git")
            with tempfile.TemporaryFile(dir=where.parent) as f:  # where its index is, while it looks
                f.write(bytes(SLACK))
                f.flush()
                os.fsync(f.fileno())
        except OSError as its:
            computer = statefiles.of_the_computer(its)
    return (Unavailable if computer else WorktreeError)(f"the worktree cannot be examined ({_why(e)})")


def _why(e) -> str:
    """What went wrong, without the name of a file: whoever worked there chose it."""
    if isinstance(e, paths.PathError):
        return "its .git is not a repository of its own"
    return e.strerror if isinstance(e, OSError) and e.filename is not None else str(e)


def path(store, run) -> pathlib.Path:
    return store.path.parent / "worktrees" / run["project_id"] / f"{run['issue']}-{run['run_id']}"


def branch(run) -> str:
    return f"greenlight/{run['issue']}-{run['run_id']}"


def _git(h, where, args, env, most=None, spool=None, tree=None, patience=None, **extra) -> bytes:
    """It keeps the lease of the project while it runs, also if whoever started it is gone. `tree`: other files than those of the worktree."""
    rc, out = gitio.run([f"--git-dir={where}/.git", f"--work-tree={tree or where}", *args], tree or where, env, patience or PATIENCE, b"", {**_ALONE, **extra}, (h.lock,), most, spool)
    if rc != 0:
        raise gitio.GitError(f"git {args[0]} failed (exit {rc})")
    return out


# ------------------------------------------------------------------------------------------ what was recorded
def _said(h, run) -> list[tuple[str, str]]:
    """What was recorded of its worktree: (status, which directory it is and what was in it), the last one first."""
    return h.store.db.execute("SELECT status, made FROM worktree_events WHERE run_id = ? ORDER BY seq DESC", (run["run_id"],)).fetchall()


def _last(h, run) -> tuple[str | None, str | None]:
    return next((s for s in _said(h, run) if s[0] != "building"), (None, None))


def _say(h, run, status, made):
    h.store.db.execute("INSERT INTO worktree_events VALUES (NULL, ?, ?, ?, ?, ?)", (run["run_id"], run["project_id"], status, made, registry.ids.now()))


# ------------------------------------------------------------------------------------------ what is there
def _identity(where, env) -> str:
    """What tells the directory that was made from any other one, and its git settings from any others. Refuses one where git could be led elsewhere.

    A setting can name a program or another place, or hide a change. So they are all as git wrote them, except for who the author of a commit is.
    """
    if not os.path.isdir(where):
        raise WorktreeError(f"{where} is not a directory")
    git = where / ".git"
    try:
        paths._require_internal_metadata(where, env)
        for at, dirs, names in os.walk(git):
            if any(os.path.islink(os.path.join(at, n)) for n in (*dirs, *names)):
                raise WorktreeError("there is a link in its .git")
        if os.path.lexists(git / "objects" / "info" / "alternates"):
            raise WorktreeError("its .git takes objects from another repository")
        settings = (gitio.config(gitio.read_config(git / "config"), ["--null", "--list"], env) or "").split("\0")
        others = "\0".join(sorted(s for s in settings if not s.startswith(("user.name\n", "user.email\n"))))
        return f"{os.lstat(where).st_ino} {hashlib.sha256(others.encode('utf-8', 'surrogateescape')).hexdigest()}"
    except (paths.PathError, *_FAILURES) as e:
        raise _unexamined(e, where) from None


def _about(fd) -> bytes:
    """Who may do what with an open file or directory, its flags and its attributes."""
    return f"{onboarding._access_of(fd)} ".encode() + onboarding._attributes(fd)


def _abouts(where) -> list[bytes]:
    """Of a worktree, of its .git, and of the index of git with how many names it has."""
    out = []
    for d in (where, where / ".git"):
        with _held(d) as fd:
            out.append(_about(fd))
    index = os.open(where / ".git" / "index", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return [*out, _about(index) + f" {os.fstat(index).st_nlink}".encode()]
    finally:
        os.close(index)


def _inventory(where, inside=True) -> dict:
    """{name: (mode, when anything about it was changed last, what is inside)} of everything that is in it. The system sets that time, also when only an attribute, an owner or a date
    changes, and nobody can set it back."""
    out, where = {}, os.fsencode(where)

    def failed(e):
        raise e
    for at, dirs, names in os.walk(where, onerror=failed):
        dirs.sort()
        for path_ in (os.path.join(at, n) for n in sorted((*dirs, *names))):
            name, st, its = os.path.relpath(path_, where), os.lstat(path_), b""
            if inside and stat.S_ISREG(st.st_mode):
                with open(path_, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
                    its = hashlib.file_digest(f, "sha256").digest()
            elif stat.S_ISLNK(st.st_mode):
                its = os.readlink(path_)
            out[name] = st.st_mode, st.st_ctime_ns, its
    return out


def _digest(about, inventory) -> str:
    """Of all of its inventory, byte for byte, and of who may do what with it.

    Only what is in the index of git is left out, which git writes anew when it looks. Its directory changes with it, and the one of the worktree with its name: of these three everything but that time is compared.
    """
    said = hashlib.sha256(b"".join(about))
    for name, (mode, changed, inside) in inventory.items():
        if name != b".git/index":
            said.update(repr((name, mode, changed if name != b".git" else None, inside)).encode())
    return said.hexdigest()


def _content(where) -> str:
    return _digest(_abouts(where), _inventory(where))


def _check(where, made, env):
    """`made` is what was recorded: its identity, and its content."""
    now, then = _identity(where, env), made.rpartition(" ")[0]
    if now.split()[0] != then.split()[0]:
        raise WorktreeError(f"{where} is not the directory that Greenlight made")
    if now != then:
        raise WorktreeError("its git configuration is not the one it was made with")


def _entries(h, where, commit, env) -> tuple[list, list, list]:
    """What is not as in the commit, as `git status` says it, what is staged, as `git diff-index --raw` says it, and the submodules of the commit. The first with an index of its own: the one that is
    there can hide a change.
    It has names in it that a worker gave, so it is next to the worktree, and stays there if this process is killed."""
    with tempfile.TemporaryDirectory(prefix=f".{where.name}.looking-", dir=where.parent) as tmp:
        if (free := statefiles.free(tmp)) < 4 * LISTING:
            raise Unavailable(f"there is no room on the disk to look at a worktree: {free} bytes are free")
        limits = {"most": LISTING, "spool": tmp, "GIT_INDEX_FILE": f"{tmp}/index"}
        files = _git(h, where, ["ls-tree", "-r", "-z", commit], env, **limits).split(b"\0")  # a worker can make a tree without end: this one stops at the limit, and read-tree would first have all of it in memory
        _git(h, where, ["read-tree", commit], env, **limits)
        # a submodule is a repository with a configuration of its own: git does not look into it
        entries = _git(h, where, ["status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignore-submodules=all"], env, **limits).split(b"\0")[:-1]
        del limits["GIT_INDEX_FILE"]
        return entries, _git(h, where, ["diff-index", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev", commit], env, **limits).split(b"\0")[:-1], [f.partition(b"\t")[2] for f in files if f.startswith(b"160000 ")]


def _files(entries, staged) -> tuple[list, list]:
    """The names of (files that are not as in the commit, also if that is only staged; files that are not in it, and not staged)."""
    names = set(staged[1::2])  # after each a line about it
    return sorted(names | {e[3:] for e in entries if not e.startswith(b"??")}), sorted({e[3:] for e in entries if e.startswith(b"??")} - names)


def _changed(h, where, run, made, env) -> tuple[str | None, dict]:
    """(why it is not as it was made, or None: then nothing is lost with it; what was looked at, with the directory itself as b"")."""
    _check(where, made, env)
    about, seen = _abouts(where), _inventory(where)
    same, seen[b""] = _digest(about, seen) == made.rpartition(" ")[2], about[0]
    if not same:
        return "it is not as it was made: something in it was changed, added or taken away", seen
    if _git(h, where, ["diff-index", "--cached", "--name-only", run["base_commit"]], env):
        return "something is staged in it", seen
    return None, seen


def _delete(fd, name, seen, at=b""):
    """Delete `name` in the directory `fd`, and what is in it, for as long as it is what was `seen`. What was added or changed since then stays, and all that it is in."""
    its, st = at + name, os.lstat(name, dir_fd=fd)
    if seen.get(its, ())[:2] != (st.st_mode, st.st_ctime_ns):
        raise WorktreeError("something in it was changed, added or taken away after it was looked at")
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=fd)
        return
    inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    try:
        if not os.path.samestat(os.fstat(inner), st):
            raise WorktreeError("something in it was replaced after it was looked at")
        about = _about(inner)
        if (now := os.fstat(inner)) and seen[its][:2] != (now.st_mode, now.st_ctime_ns):
            raise WorktreeError("a directory in it was changed after it was looked at")
        for n in os.listdir(inner):
            _delete(inner, os.fsencode(n), seen, its + b"/")
        if _about(inner) != about or not os.path.samestat(os.fstat(inner), os.lstat(name, dir_fd=fd)):
            raise WorktreeError("a directory in it was changed or replaced while it was emptied")
    finally:
        os.close(inner)
    os.rmdir(name, dir_fd=fd)  # refused by the system if something is in it


@contextlib.contextmanager
def _held(where):
    """The descriptor of a directory, which stays the same one whatever its name is given to."""
    try:
        fd = os.open(where, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise (Unavailable if statefiles.of_the_computer(e) else WorktreeError)(f"{where} is not a directory that can be opened ({e.strerror})") from None
    try:
        yield fd
    finally:
        os.close(fd)


def _move(a, b):
    """Give a directory another name, never one that something has, not even an empty directory."""
    fd = os.open(a.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        onboarding._rename(fd, a.name, b.name, onboarding._NEW_NAME)
    finally:
        os.close(fd)


def look(h, run, env) -> dict:
    """What there is in the worktree of a run now: its head and its branch, how many commits it has since the claim, and how many files are changed or not in the head.

    Refused when it is not provably the one of this run: its branch has to be there, and to come from the commit of the claim.
    """
    return _look(h, run, env)[0]


def _look(h, run, env) -> tuple[dict, tuple]:
    """look(), and the _entries() that it is made of."""
    where, base, (status, made) = path(h.store, run), run["base_commit"], _last(h, run)
    if status != "ready":
        raise WorktreeError(f"{run['run_id']} has no worktree")
    _check(where, made, env)
    try:
        head, its = (_git(h, where, ["rev-parse", "--verify", f"{ref}^{{commit}}"], env).decode().strip() for ref in ("HEAD", f"refs/heads/{branch(run)}"))
        if any(_git(h, where, ["rev-list", "--max-count=1", base, "--not", c], env) for c in (head, its)):
            raise WorktreeError("the work in it does not come from the commit of the claim")
        entries = _entries(h, where, head, env)
        changed, added = map(len, _files(*entries[:2]))
        return {"head": head, "branch": its, "commits": int(_git(h, where, ["rev-list", "--count", its, "--not", base], env)), "changed": changed, "added": added}, entries
    except WorktreeError:
        raise
    except _FAILURES as e:
        raise _unexamined(e, where) from None


_GONE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


@contextlib.contextmanager
def _in(fd, name):
    """(the directory of a worktree that a file is in, its last name). No link is followed on the way: then it is gone, wherever that leads."""
    *way, last = name.split(b"/")
    with contextlib.ExitStack() as held:
        for part in way:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            held.callback(os.close, fd)
        yield fd, last


def _listed(fd, name) -> list | None:
    """What is in a directory of a worktree, or None if there is no such directory. Something else that has its name counts as full."""
    try:
        with _in(fd, name) as (d, last):
            if not stat.S_ISDIR(os.lstat(last, dir_fd=d).st_mode):
                return [last]
            its = os.open(last, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=d)
            try:
                return os.listdir(its)
            finally:
                os.close(its)
    except OSError as e:
        if e.errno not in _GONE:
            raise
        return None


def _inside(fd, name) -> tuple[bytes, bytes]:
    """The mode of a file of a worktree as git would have it, and the digest of what is in it. Of one that is gone, or that something else took the place of, there is neither."""
    try:
        with _in(fd, name) as (d, last):
            st = os.lstat(last, dir_fd=d)
            if stat.S_ISLNK(st.st_mode):
                return b"120000", hashlib.sha256(os.readlink(last, dir_fd=d)).hexdigest().encode()
            if stat.S_ISREG(st.st_mode):
                with open(os.open(last, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=d), "rb") as f:
                    return b"100755" if st.st_mode & 0o100 else b"100644", hashlib.file_digest(f, "sha256").hexdigest().encode()
    except OSError as e:
        if e.errno not in _GONE:
            raise
    return b"-", b"-"


class Evidence(typing.NamedTuple):
    """What a checkpoint says of a worktree. No name and no content of a file is in it."""
    git: dict  # as the contract has it (spec §9.3)
    own: bool  # whether what is checked out is the branch of the run
    fingerprint: str  # of all that was looked at, also what the contract has no place for: modes of new files, and `own`


def _digest_of(data) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def nothing(h, run) -> Evidence:
    """Of a run that has no worktree yet."""
    return Evidence({"branch": branch(run), "worktree_id": path(h.store, run).name, "base_sha": run["base_commit"], "head_sha": None,
                     "uncommitted": {"diff_sha256": None, "untracked_sha256": None, "changed_files": 0, "untracked_files": 0}}, True, _digest_of(b""))


def evidence(h, run, env) -> Evidence:
    """Any other work has another fingerprint, also when the head, the counts, the sizes and the dates are the same. Nothing in the worktree changes."""
    where, (seen, (entries, staged, submodules)), base = path(h.store, run), _look(h, run, env), nothing(h, run)
    try:
        own = _git(h, where, ["rev-parse", "--symbolic-full-name", "HEAD"], env).decode("utf-8", "replace").strip() == f"refs/heads/{branch(run)}"
        changed, added = _files(entries, staged)
        with _held(where) as fd:
            inner = {n: _listed(fd, n) for n in sorted({*submodules, *(n for line, n in zip(staged[::2], staged[1::2]) if line.split()[1] == b"160000")})}
            if any(n.endswith(b"/") for n in added) or any(inner.values()):
                raise WorktreeError("there is another repository in it")  # git does not say what changes in there
            tracked = b"".join(b"%s %s %s\n" % (n, *_inside(fd, n)) for n in changed) + b"\0" + b"\0".join(staged)
            new = [(n, *_inside(fd, n)) for n in added]
    except _FAILURES as e:
        raise _unexamined(e, where) from None
    git = {**base.git, "head_sha": None if seen["head"] == run["base_commit"] else seen["head"],
           "uncommitted": {"diff_sha256": _digest_of(tracked) if changed else None, "untracked_sha256": _digest_of(b"".join(b"%s %s\n" % (n, inside) for n, _, inside in new)) if added else None,
                           "changed_files": len(changed), "untracked_files": len(added)}}
    return Evidence(git, own, _digest_of(b"\0\0".join((str(own).encode(), seen["head"].encode(), repr(inner).encode(), tracked, *(b"%s %s %s" % n for n in new)))))


def aside(h, run) -> pathlib.Path:
    """A new directory next to the worktree of a run. All that is written for a copy is in it, so that whoever comes after an interruption finds it (discard_all)."""
    where = path(h.store, run)
    return pathlib.Path(tempfile.mkdtemp(prefix=f".{where.name}.verifying-", dir=where.parent))


def _room(new, files):
    """`files`: (its name, how large it is). It is written as an object, and with up to two characters for each end of a line; the disk gives whole blocks, also to each directory."""
    need = sum(3 * size + 4096 * (2 + name.count(b"/")) for name, size in files)
    if (free := statefiles.free(new)) < statefiles.SPARE + need:
        raise Unavailable(f"there is no room on the disk for a copy: {free} bytes are free, and {statefiles.SPARE + need} are needed")


def _listed_tree(h, repo, commit, env, spool) -> list:
    """[(its name, how large it is)] of the files of a commit. A tree can name one file any number of times: before anything of it is written, it is known how much that is. A submodule has none."""
    return [(name, size) for name, (_, size) in _tree(h, repo, commit, env, spool).items() if size is not None]


def _tree(h, repo, commit, env, spool) -> dict:
    """{name: ((mode, what it is), its size)} of a commit."""
    listed = [e.partition(b"\t") for e in _git(h, repo, ["ls-tree", "-r", "-l", "-z", commit], env, LISTING, spool).split(b"\0")[:-1]]
    return {name: ((about[0], about[2]), int(about[3]) if about[3].isdigit() else None) for about, _, name in ((a.split(), t, n) for a, t, n in listed)}


def _fetched(h, where, new, commits, env):
    """A repository of the core in `new`, with these commits of a worktree and without their history. What a worker wrote in its .git has no say: git works out the digest of everything that it gets, and what is not there under its own digest is not there."""
    own = new / "git"
    if gitio.run(["init", "--quiet", "--template=", f"--object-format={'sha256' if len(commits[0]) == 64 else 'sha1'}", str(own)], new, env, extra=_ALONE, keep=(h.lock,))[0] != 0:
        raise gitio.GitError("git init failed")
    os.mkdir(own / ".git" / "info")
    (own / ".git" / "info" / "attributes").write_text("* -ident !working-tree-encoding\n")  # these come before those of the commit. What else git can put into a file makes it any number of times as large
    _git(h, own, ["-c", "protocol.version=2", "-c", "fetch.unpackLimit=1", "fetch", "--quiet", "--depth=1", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-maintenance", where.as_uri(), *commits], env, spool=new, GIT_ALLOW_PROTOCOL="file")
    return own


LOOKED, WORK = 8 << 20, 60  # bytes of the files that are different, before and after, that git is let to compare, and for how many seconds: less than a lease lasts
LARGE, UNSEEN = "the change is larger than what a reviewer can be given", "a part of the change cannot be shown as a text"


def change(h, run, base, head, env, most) -> tuple[bytes | None, list[str], str]:
    """(what is different between two commits, as git shows it; the names of all files that either of them has; "", or why it cannot be shown whole, and then there is nothing). As with copy(), it is of what the commits name, and nothing in the
    worktree changes."""
    where, new = path(h.store, run), None
    _check(where, _last(h, run)[1], env)
    try:
        new = aside(h, run)
        trees = [_tree(h, where, c, env, new) for c in (base, head)]
        names = sorted({os.fsdecode(name) for t in trees for name in t})
        differ = [t[name] for name in trees[0].keys() | trees[1].keys() if trees[0].get(name) != trees[1].get(name) for t in trees if name in t]
        if any(size is None for _, size in differ):  # a submodule: only the name of its commit is there
            return None, names, UNSEEN
        if sum(size for _, size in differ) > LOOKED:
            return None, names, LARGE
        _room(new, ((name, size or 0) for t in trees for name, (_, size) in t.items()))
        own = _fetched(h, where, new, list(dict.fromkeys((base, head))), env)
        # no name, attribute or setting of the repository changes how it is shown: there is no worktree and no index that git could read them from
        shown = ["-c", "core.quotePath=false", "diff-tree", "-r", "-p", "--text", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "--full-index", "-U20", "--diff-algorithm=myers", "--no-indent-heuristic", "--src-prefix=a/", "--dst-prefix=b/", base, head]
        try:
            blobs = gitio.objects(sorted({its.decode() for (_, its), _ in differ}), own, env, (h.lock,))
        except gitio.TooMuch:
            raise Unavailable("git took too long to read what is different: it can be asked again") from None
        if any(b"\0" in data for data in blobs):  # git takes it for no text, and would only say that it is another one
            return None, names, UNSEEN
        try:
            return _git(h, own, shown, env, most, new, patience=WORK), names, ""
        except gitio.TooMuch:
            return None, names, LARGE
    except WorktreeError:
        raise
    except _FAILURES as e:
        raise _unexamined(e, where) from None
    finally:
        if new:
            discard(new)


def copy(h, run, commit, env) -> pathlib.Path:
    """A new directory next to the worktree of a run, with the files of a commit in its `copy`, or, without a commit, with those that are in the worktree now and that git does not ignore. Nothing in the
    worktree changes, and nothing that is only there gets in: no other file, no hook and no setting. It is for whoever asked to delete it.

    A copy of a commit has its files as git stores them, with the ends of lines that its own .gitattributes ask for (_fetched).
    """
    where = path(h.store, run)
    _check(where, _last(h, run)[1], env)  # its settings are those that it was made with
    new = aside(h, run)
    own = new / "git"

    def git(args, tree=None, **extra) -> bytes:
        return _git(h, own, args, env, spool=new, tree=tree, **extra)
    try:
        head = commit or _git(h, where, ["rev-parse", "--verify", "HEAD^{commit}"], env).decode().strip()
        _room(new, _listed_tree(h, where, head, env, new))
        _fetched(h, where, new, [head], env)
        git(["read-tree", head])
        if not commit:
            _room(new, ((os.fsencode(at), os.lstat(os.path.join(at, n)).st_size) for at, _, names in os.walk(where) if not f"{at}/".startswith(f"{where}/.git/") for n in names))
            git(["add", "--all"], where)
        git(["checkout-index", "--all", f"--prefix={new}/copy/"])
        for d in ("copy", "evidence"):
            statefiles.directory(new / d)
        named = {e.partition(b"\t")[2] for e in git(["ls-files", "--stage", "-z"]).split(b"\0")[:-1] if not e.startswith(b"160000 ")}
        if named != {name for name, (mode, *_) in _inventory(new / "copy", inside=False).items() if not stat.S_ISDIR(mode)}:
            raise WorktreeError("this disk takes two names in it for the same")  # `a/x` and `A/y`
        discard(own)
        return new
    except WorktreeError:
        discard(new)
        raise
    except _FAILURES as e:
        discard(new)
        raise _unexamined(e, where) from None


def discard(copied):
    """Delete a copy, and whatever was done in it. What cannot be deleted stays, for a person, and so does a link in its place: that leads to something else."""
    if os.path.islink(copied):
        return
    with contextlib.suppress(OSError):
        os.chmod(copied, 0o700)
    for at, dirs, _ in os.walk(copied):  # from above: a program can leave directories that nobody may change
        for d in (os.path.join(at, d) for d in dirs):
            if not os.path.islink(d):
                with contextlib.suppress(OSError):
                    os.chmod(d, 0o700)
    shutil.rmtree(copied, ignore_errors=True)


def left(h, run) -> list:
    """The copies of a run that are there."""
    where = path(h.store, run)
    return list(where.parent.glob(f".{where.name}.verifying-*"))


def discard_all(h, run):
    """The copies of a run that somebody made who is gone. Only when nothing is left of what the run started."""
    for its in left(h, run):
        discard(its)


def changed_after(h, run, moment) -> bool:
    """Whether anything in the worktree of a run was changed after a moment, in nanoseconds. The system sets the time of the last change of everything, and nobody can set it back."""
    where = path(h.store, run)
    try:
        return max(os.lstat(where).st_ctime_ns, *(changed for _, changed, _ in _inventory(where, inside=False).values())) > moment
    except OSError as e:
        raise _unexamined(e, where) from None


def ready(h, run) -> bool:
    return _last(h, run)[0] == "ready"


# ------------------------------------------------------------------------------------------ its life
def _needs(h, checkout, base, env) -> int:
    """About how many bytes a repository of its own takes: the history of the commit, as it is stored in the checkout, and its files."""
    said = []
    for args in (["rev-list", "--disk-usage", "--objects", base], ["ls-tree", "-r", "-l", "-z", base]):
        rc, out = gitio.run([f"--git-dir={checkout}/.git", *args], checkout, env, PATIENCE, b"", _ALONE, (h.lock,))
        if rc != 0:
            raise gitio.GitError(f"git {args[0]} failed (exit {rc})")
        said.append(out)
    return int(said[0]) + sum(int(size) for size in (e.partition(b"\t")[0].rpartition(b" ")[2] for e in said[1].split(b"\0")[:-1]) if size.isdigit())  # a submodule has none


def _build(h, run, where, env) -> tuple[pathlib.Path, str]:
    """(where it is, what to record of it): the commit of the claim and its history, copied from the checkout, which is only read. It has no name yet."""
    base, own, checkout = run["base_commit"], f"refs/heads/{branch(run)}", h.store.get(h.project_id)["checkout_root"]
    need = 2 * _needs(h, checkout, base, env)
    if (free := statefiles.free(where.parent)) < statefiles.SPARE + need:
        raise WorktreeError(f"there is no room on the disk for a worktree: {free} bytes are free, and {statefiles.SPARE + need} are needed")
    new, most = pathlib.Path(tempfile.mkdtemp(prefix=f".{where.name}.building-", dir=where.parent)), need + SLACK
    if gitio.run(["init", "--quiet", "--template=", f"--object-format={'sha256' if len(base) == 64 else 'sha1'}", f"--initial-branch={branch(run)}", str(new)], new, env, extra=_ALONE, keep=(h.lock,), most=most)[0] != 0:
        raise gitio.GitError("git init failed")
    _git(h, new, ["-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--update-head-ok", "--no-recurse-submodules", "--no-auto-maintenance", checkout, f"{base}:{own}"],
         env, most, GIT_ALLOW_PROTOCOL="file")
    _git(h, new, ["read-tree", "-m", "-u", "HEAD"], env, most)
    if any(_files(*_entries(h, new, base, env)[:2])):
        raise WorktreeError("it did not become the commit of the claim")
    return new, f"{_identity(new, env)} {_content(new)}"


def create(h, run_id, env) -> tuple[str, pathlib.Path]:
    """("created", its path), or ("unchanged", its path) when it was there. Only for the run that this process has the lease of."""
    from . import attempts, checkpoints
    run = h.at_work(run_id)
    where = path(h.store, run)
    if _last(h, run)[0]:
        look(h, run, env)
        return "unchanged", where
    checkpoints.noted(h, run_id, attempts.of(h.store.db, run_id), env)  # an interruption is written down before anything goes on (spec §9.2)
    try:
        statefiles.directory(where.parent.parent)
        statefiles.directory(where.parent)
        if os.path.lexists(where):  # it got its name, and nobody wrote that down; or it is somebody else's
            made = f"{_identity(where, env)} {_content(where)}"
            if ("building", made) not in _said(h, run):
                raise WorktreeError(f"there is something at {where} that Greenlight did not make, or that is not as it was made")
        else:
            new, made = _build(h, run, where, env)
            with h._tx():
                h.at_work(run_id)
                _say(h, run, "building", made)
            _move(new, where)
    except _FAILURES as e:
        raise WorktreeError(f"the worktree could not be made ({_why(e)})") from None
    with h._tx():
        h.at_work(run_id)
        _say(h, run, "ready", made)
        journal.moved(h.store, run, "IMPLEMENTING", "its worktree is ready")
    return "created", where


def use(h, run_id, env) -> tuple[pathlib.Path, dict]:
    """(its path, what is in it), for a run that this process has the lease of."""
    run = h.at_work(run_id)
    return path(h.store, run), look(h, run, env)


@contextlib.contextmanager
def opened(h, run_id, env):
    """The descriptor of its directory, looked at while it is open: whatever gets its name later is not it."""
    where = path(h.store, h.at_work(run_id))
    with _held(where) as fd:
        use(h, run_id, env)
        if not os.path.samestat(os.fstat(fd), os.lstat(where)):
            raise WorktreeError(f"{where} was replaced while it was looked at")
        yield fd


def remove(h, run_id, env) -> tuple[str, str | None]:
    """("removed", None), ("unchanged", None) when there was none or it is gone, or ("kept", why). Only of a run that is closed.

    It is first moved out of everybody's way, and then looked at, so that what is looked at is what is deleted. A deletion that stopped half way is for a person to finish.
    """
    run = h.run(run_id)
    if run["lease"]:
        raise registry.RegistryError(f"{run_id} is not closed: its worktree stays")
    h.quiet(run_id)
    where, (said, made) = path(h.store, run), _last(h, run)
    away = where.with_name(f".{where.name}.removing")
    if said is None and (os.path.lexists(where) or os.path.lexists(away)) and (built := _said(h, run)):  # it got its name, and the process died before it was given to the run
        said, made = "ready", built[0][1]
    if said in (None, "removed"):
        return "unchanged", None
    if said == "ready" and os.path.lexists(where) == os.path.lexists(away):
        raise WorktreeError(f"{where} is {'there twice' if os.path.lexists(away) else 'gone, and Greenlight did not remove it'}")
    if said == "ready" and os.path.lexists(where):
        if str(os.lstat(where).st_ino) != made.split()[0]:
            return "kept", f"{where} is not the directory that Greenlight made"
        from . import attempts, checkpoints
        try:
            checkpoints.noted(h, run_id, attempts.of(h.store.db, run_id), env)  # what happened to the run is written down first (spec §9.2)
        except Unavailable:
            raise
        except WorktreeError as e:
            return "kept", str(e)
        _move(where, away)
    if os.path.lexists(away):
        try:
            with _held(away) as fd:
                why, seen = _changed(h, away, run, made, env)
                if not os.path.samestat(os.fstat(fd), os.lstat(away)):
                    raise WorktreeError(f"{away} was replaced while it was looked at")
                if not why:
                    if said == "ready":
                        with h._tx():
                            _say(h, run, "removing", made)
                        said = "removing"
                        if not os.path.samestat(os.fstat(fd), os.lstat(away)) or _about(fd) != seen[b""]:  # somebody moved or changed it: that is a doubt, and it stays
                            raise WorktreeError(f"{away} was replaced or changed after it was looked at")
                    for name in os.listdir(fd):  # through its descriptor: whatever gets its name meanwhile is not it
                        _delete(fd, os.fsencode(name), seen)
                    if not os.path.samestat(os.fstat(fd), os.lstat(away)) or _about(fd) != seen[b""]:
                        raise WorktreeError(f"{away} was replaced or changed while it was deleted")
                    os.rmdir(away)
        except (WorktreeError, *_FAILURES) as e:
            why = _why(e)
        if why and said == "removing":
            return "kept", f"its deletion stopped half way, and what is left in {away} is for a person: {why}"
        if why:
            if str(os.lstat(away).st_ino) == made.split()[0]:  # what is of somebody else stays where they put it
                _move(away, where)
            return "kept", why.replace(str(away), str(where))
    with h._tx():
        _say(h, run, "removed", made)
    return "removed", None
