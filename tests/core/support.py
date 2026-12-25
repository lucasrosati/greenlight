"""Test worlds for the core: temporary HOME and GREENLIGHT_HOME, an authorized root with synthetic
git repositories, and a fail-closed `gh` shim. Nothing reads the caller's HOME, credentials or network."""
import atexit
import contextlib
import json
import os
import pathlib
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import traceback
import urllib.request  # noqa: F401 — pathlib imports it for as_uri(); once here, not in every fork

ROOT = pathlib.Path(__file__).resolve().parents[2]
PYTHON = os.path.realpath(sys.executable)  # of a virtual environment, the Python it was made from
CLI = ROOT / "bin" / "greenlight"
# What a test may do to the disk, whatever is wrong with it, or taken out of the core that it tests (docs/testing.md)
FILE = 32 << 20  # bytes of one file: the kernel keeps to it, in this process and in all that it starts
ALL = 256 << 20  # bytes that one test may leave in its directory
ROOM = 6 << 30  # bytes that have to be free before anything begins
START = shutil.disk_usage(tempfile.gettempdir()).free
LOST = min(16 << 30, START // 2)  # bytes that may go while the tests run, whoever uses them


class DiskLost(KeyboardInterrupt):
    """Not a failure of one test: no other one begins. When this process is gone, every supervisor that it started ends its session."""


def contain():
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if free < ROOM:
        raise RuntimeError(f"not enough room for the tests: {free} bytes are free, and {ROOM} are needed")
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    most = FILE if hard == resource.RLIM_INFINITY else min(FILE, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (most, most))
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))  # the core has to take the rest away by itself

    def look(*_):
        free_now = shutil.disk_usage(tempfile.gettempdir()).free
        if free_now < START - LOST:
            signal.setitimer(signal.ITIMER_REAL, 0)
            with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):  # as far as they are told
                with subprocess.Popen(["/bin/ps", "-A", "-o", "pid=,ppid="], stdout=subprocess.PIPE, text=True) as ps:
                    for pid, parent in (map(int, line.split()) for line in ps.stdout.read().splitlines()):
                        if parent == os.getpid() and pid != ps.pid:  # a child that nobody has waited for keeps its number. A supervisor that is asked to end ends its session first
                            with contextlib.suppress(OSError):
                                os.kill(pid, signal.SIGTERM)
            raise DiskLost(f"the disk lost {START - free_now} bytes while the tests ran: they stop")
    signal.signal(signal.SIGALRM, look)
    signal.setitimer(signal.ITIMER_REAL, 1, 1)  # it interrupts whatever the test waits for. What it starts does not inherit it
    atexit.register(signal.setitimer, signal.ITIMER_REAL, 0)


contain()


def discard(tmp):
    """Delete the directory of a test, which fails if it wrote more than a test should."""
    size = sum(os.lstat(os.path.join(d, n)).st_blocks * 512 for d, _, names in os.walk(tmp) for n in names)
    shutil.rmtree(tmp, ignore_errors=True)
    assert size <= ALL, f"a test wrote {size} bytes"

GH_SHIM = textwrap.dedent('''\
    #!/usr/bin/env python3
    # Fail-closed gh stand-in: answers only `api repos/<owner>/<name> --jq .node_id` from SHIM_NODE_IDS.
    import json, os, sys
    log = os.environ.get("SHIM_LOG")
    if log:
        with open(log, "a") as f:
            f.write(" ".join(sys.argv[1:]) + "\\n")
    a = sys.argv[1:]
    ids = json.loads(os.environ.get("SHIM_NODE_IDS", "{}"))
    # exactly: api --hostname github.com repos/<owner>/<name> --jq .node_id (the host is pinned)
    if len(a) == 6 and a[:3] == ["api", "--hostname", "github.com"] and a[3].startswith("repos/") \
            and a[4:] == ["--jq", ".node_id"]:
        repo = a[3][len("repos/"):]
        if repo in ids:
            print(ids[repo])
            sys.exit(0)
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        sys.exit(1)
    # exactly: a GraphQL query on stdin; SHIM_GITHUB is a file with {node id: {"id", "ref", "issues": {number: ...}}}
    if a == ["api", "--hostname", "github.com", "graphql", "--input", "-"] and os.environ.get("SHIM_GITHUB"):
        import re
        asked = json.load(sys.stdin)
        query, v = asked["query"], asked["variables"]
        if "mutation" in query:
            sys.exit(97)
        world = json.load(open(os.environ["SHIM_GITHUB"]))
        if "raw" in world:
            print(world["raw"])
            sys.exit(world.get("exit", 0))
        repo, errors = world.get(v["repo"]), []
        def issue(alias, number, fields):
            found = repo["issues"].get(str(number))
            if found is None:
                errors.append({"type": "NOT_FOUND", "path": ["node", alias], "message": "Could not resolve"})
                return None
            return {"__typename": found["__typename"], **({k: found[k] for k in fields} if found["__typename"] == "Issue" else {})}
        if repo is None:
            node = None
        elif "n" in v:
            node = {"id": repo["id"], "ref": repo["ref"], "ticket": issue("ticket", v["n"], ["id", "number", "title", "body", "state", "repository",
                                                                                          "userContentEdits", "timelineItems", "blockedBy", "stateReason", "reopenings", "lastChange"])}
        else:
            node = {alias: issue(alias, number, ["number", "state", "stateReason", "closedByPullRequestsReferences"])
                    for alias, number in re.findall(r"(\\w+):issueOrPullRequest\\(number:(\\d+)\\)", query)}
        print(json.dumps({"data": {"node": node}, **({"errors": errors} if errors else {})}))
        sys.exit(1 if errors else 0)
    if os.environ.get("SHIM_REFUSED"):
        with open(os.environ["SHIM_REFUSED"], "a") as f:
            f.write(" ".join(a) + "\\n")
    print("gh-shim: refused", file=sys.stderr)
    sys.exit(97)
''')


def forked(world, argv, main=None, **extra):
    """What World.run() returns, without starting bash and Python again."""
    from greenlight_core import cli  # noqa: PLC0415 — not needed by every user of this module
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        pid = os.fork()
        if pid == 0:
            rc = 99
            try:
                os.dup2(out.fileno(), 1)
                os.dup2(err.fileno(), 2)
                sys.stdout, sys.stderr = open(1, "w", closefd=False), open(2, "w", closefd=False)
                os.environ.clear()
                os.environ.update(world.env(**extra))
                rc = (main or cli.main)(argv)
            except SystemExit as e:  # argparse
                rc = e.code
            except BaseException:  # noqa: BLE001 — the parent looks for a traceback
                traceback.print_exc()
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(rc)
        _, status = os.waitpid(pid, 0)
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(argv, os.waitstatus_to_exitcode(status), out.read().decode(), err.read().decode())


class World:
    """One isolated world. Call close() (tests use addCleanup).

    `quick` runs `main()` in a fork instead of bin/greenlight. The modules about the Registry, doctor and the programs do not use it.
    """
    quick = False

    def __init__(self, node_ids=None, roots=("dev",)):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-")).resolve()
        self.home = self.tmp / "home"
        self.ghome = self.tmp / "state" / "greenlight"
        self.bin = self.tmp / "bin"
        for d in (self.home, self.bin):
            d.mkdir(parents=True)
        self.roots = []
        for r in roots:
            p = self.tmp / r
            p.mkdir(parents=True)
            self.roots.append(p)
        self.root = self.roots[0] if self.roots else None
        self.node_ids = dict(node_ids or {})
        gh = self.bin / "gh"
        gh.write_text(GH_SHIM.replace("/usr/bin/env python3", PYTHON))
        gh.chmod(0o755)
        self.cli = CLI
        self.refused = self.tmp / "gh-refused.log"
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = greenlight-test\n\temail = test@example.invalid\n"
                                  "[init]\n\tdefaultBranch = main\n")

    def close(self):
        discard(self.tmp)

    # ------------------------------------------------------------------ environment
    def env(self, **extra):
        path = os.pathsep.join([str(self.bin), "/usr/bin", "/bin", "/usr/sbin", "/sbin",
                                os.path.dirname(shutil.which("git")),
                                os.path.dirname(sys.executable)])
        e = {
            "PATH": path, "HOME": str(self.home), "TMPDIR": str(self.tmp), "LANG": "C", "LC_ALL": "C",
            "GREENLIGHT_HOME": str(self.ghome), "GREENLIGHT_PYTHON": PYTHON,
            "GH_BIN": str(self.bin / "gh"),
            "GIT_CONFIG_GLOBAL": str(self.gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0",
            "SHIM_NODE_IDS": json.dumps(self.node_ids), "SHIM_REFUSED": str(self.refused),
        }
        e.update(extra)
        return e

    def configure(self, roots=None):
        self.ghome.mkdir(parents=True, exist_ok=True)
        cfg = {"schema_version": 1, "authorized_roots": [str(r) for r in (roots if roots is not None else self.roots)]}
        (self.ghome / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def own_checkout(self):
        """Run from a private copy of Greenlight, so a test can change the policy files it ships."""
        copy = self.tmp / "greenlight-copy"
        for d in ("bin", "core", "schemas", "policy", "skills"):
            shutil.copytree(ROOT / d, copy / d, ignore=shutil.ignore_patterns("__pycache__"))
        self.cli = copy / "bin" / "greenlight"
        return copy

    def run(self, *args, check=False, cwd=..., **extra):
        # another Greenlight and a process with threads need the real launcher; so does whoever says `cwd`, also None: a process of its own
        if self.quick and self.cli == CLI and cwd is ... and threading.active_count() == 1:
            p = forked(self, list(args), **extra)
        else:
            p = subprocess.run([str(self.cli), *args], cwd=None if cwd is ... else cwd, capture_output=True, text=True, env=self.env(**extra), timeout=60)
        if check and p.returncode != 0:
            raise AssertionError(f"greenlight {' '.join(args)} -> {p.returncode}\n{p.stdout}\n{p.stderr}")
        return p

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=self.env(),
                              check=True).stdout.strip()

    # ------------------------------------------------------------------ fixtures
    def repo(self, rel, remote="https://github.com/synthetic/fixture-a.git", node_id="R_synthA", commit=True):
        path = self.root / rel if not os.path.isabs(str(rel)) else pathlib.Path(rel)
        path.mkdir(parents=True)
        self.git("init", "-q", str(path))
        if commit:
            (path / "README.md").write_text("synthetic fixture\n")
            self.git("add", "README.md", cwd=path)
            self.git("commit", "-q", "-m", "fixture", cwd=path)
        if remote:
            self.git("remote", "add", "origin", remote, cwd=path)
        if remote and node_id:
            from greenlight_core import canon  # noqa: PLC0415 — only to key the shim
            r = canon.canonical_remote(remote)
            self.node_ids[f"{r.owner}/{r.name}"] = node_id
        return path

    def db_files(self):
        return sorted(p for p in self.ghome.glob("greenlight.db*")) if self.ghome.exists() else []

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.db_files()}
