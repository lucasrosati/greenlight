"""Bootstrap discovery and plan (spec v1 §3, §5; P3): what a repository is, observed without running or changing it.

The checkout is untrusted input. It is read through directory descriptors that never follow a symlink, only
the manifests named here are opened, and nothing from them reaches the output except names this module knows.
A profile is recommended only when every component points to the same one; anything else is a question for a
human, because P2 cannot loosen a configuration once it is applied.

The plan is a pure function of the project's identity, the files read, the policy and the profile, so P4 can
refuse a stale one by computing it again and comparing the hash. It is never stored and approves nothing.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shlex
import shutil
import stat
import tomllib

from . import gitio, identity, policy, strictjson

MAX_DEPTH = 2  # apps/web is a component; anything deeper is not looked at
MAX_BYTES = 1 << 20
MAX_ENTRIES = 50_000
KINDS = ("build", "lint", "test", "verify")

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

# not the project's own code: installed, generated or sample trees (hidden directories are skipped too)
_SKIPPED = {"node_modules", "vendor", "third_party", "Pods", "venv", "env", "site-packages", "__pycache__",
            "build", "dist", "out", "target", "coverage", "example", "examples", "fixtures", "testdata"}


def _signals(**profiles):
    return {name: profile.replace("_", "-") for profile, names in profiles.items() for name in names.split()}


# dependency -> profile; None is a framework no profile covers
_NPM = {
    **_signals(web_react="react-dom next gatsby @remix-run/react", mobile="react-native expo",
               backend_api="express fastify koa hono @nestjs/core @hapi/hapi",
               ai_agent="@anthropic-ai/sdk @anthropic-ai/claude-agent-sdk openai @openai/agents ai langchain @langchain/core @langchain/langgraph",
               cli="commander yargs @oclif/core ink"),
    **dict.fromkeys(("vue", "nuxt", "svelte", "@angular/core", "astro", "solid-js", "electron")),
}
_PYTHON = _signals(backend_api="fastapi flask django starlette litestar",
                   ai_agent="anthropic claude-agent-sdk openai openai-agents langchain langgraph llama-index crewai pydantic-ai",
                   cli="click typer")
_GO = _signals(backend_api="github.com/gin-gonic/gin github.com/labstack/echo github.com/go-chi/chi github.com/gofiber/fiber",
               cli="github.com/spf13/cobra github.com/urfave/cli")
_RUST = _signals(backend_api="axum actix-web rocket warp", cli="clap")
_TEXT = {  # manifests that are not data formats: one known marker each
    "pubspec.yaml": [(re.compile(r"^[ \t]*sdk:[ \t]*flutter[ \t]*$", re.M), "flutter", "mobile")],
    "gradle": [(re.compile(r"com\.android\.|libs\.plugins\.android\."), "android gradle plugin", "mobile"),
               (re.compile(r"org\.springframework\.boot"), "spring boot", "backend-api")],
    "xcodeproj": [(re.compile(r"IPHONEOS_DEPLOYMENT_TARGET"), "iOS target", "mobile")],
}
_GRADLE = ("build.gradle", "build.gradle.kts")
_UNSUPPORTED = {"Gemfile", "composer.json", "pom.xml", "mix.exs", "build.sbt", "CMakeLists.txt", "Package.swift", "deno.json"}
_UNSUPPORTED_SUFFIX = (".csproj", ".fsproj", ".sln")
_MANIFESTS = {"package.json", "pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.py", "go.mod", "Cargo.toml",
              "pubspec.yaml", "Makefile", *_GRADLE, *_UNSUPPORTED}
_LOCKS = {"package-lock.json": "npm", "yarn.lock": "yarn", "pnpm-lock.yaml": "pnpm", "bun.lock": "bun", "bun.lockb": "bun"}
_MARKERS = {*_LOCKS, "pnpm-workspace.yaml", "uv.lock", "poetry.lock", "pytest.ini", "ruff.toml", ".ruff.toml", ".flake8", "mypy.ini",
            ".golangci.yml", ".golangci.yaml", "clippy.toml", ".clippy.toml", "gradlew"}
# folders a cross-platform framework generates inside its own project
_PLATFORMS = {"npm": {"android", "ios"}, "flutter": {"android", "ios", "macos", "linux", "windows", "web"}}
_SCRIPTS = {"build": "build", "lint": "lint", "test": "test", "verify": "verify", "validate": "verify", "check": "verify",
            "typecheck": "verify", "type-check": "verify"}
_RUNTIME = {"npm": "node", "yarn": "node", "pnpm": "node", "gradle": "java", "./gradlew": "java"}


class BootstrapError(ValueError):
    """Discovery cannot give a trustworthy answer (exit code 1)."""


class _Unusable(Exception):
    """A file that exists but is not read, with the reason. Never quotes the file."""


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _read(fd, name) -> bytes | None:
    """The bytes of one regular file of the directory `fd`; None when it does not exist."""
    try:
        f = os.open(name, _FILE, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise _Unusable("is a symlink or cannot be opened") from None
    with os.fdopen(f, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise _Unusable("is not a regular file")
        data = f.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise _Unusable("is too large")
    return data


def _safe(name):
    """Names end up in a Markdown file agents read, and in a terminal: nothing that could leave a code span."""
    return name.isprintable() and not set("`<") & set(name)


def _table(x):
    return x if isinstance(x, dict) else {}


def _strings(x):
    return [v for v in x if isinstance(v, str)] if isinstance(x, list) else []


def _requirement(line):
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
    return m and re.sub(r"[-_.]+", "-", m[1]).lower()


class _Scan:
    def __init__(self):
        self.entries = 0
        self.names = {}  # directory -> its regular files
        self.components, self.files, self.markers, self.commands, self.gaps, self.questions = [], [], [], [], [], []

    # ---------------------------------------------------------------- walking
    def walk(self, fd, path=".", depth=0):
        listed = sorted(os.listdir(fd))
        self.entries += len(listed)
        if self.entries > MAX_ENTRIES:
            raise BootstrapError(f"the first levels of the repository have more than {MAX_ENTRIES} entries; discovery refuses to guess")
        regular, dirs, links = set(), [], []
        for name in listed:
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode):
                regular.add(name)
            elif stat.S_ISDIR(mode):
                dirs.append(name)
            elif name in _MANIFESTS:
                self.questions.append(f"{_at(path, name)}: is a symlink or a special file; not read")
            elif stat.S_ISLNK(mode):
                links.append(name)
        self.names[path] = regular
        self.markers += [_at(path, n) for n in regular & _MARKERS]
        skipped = _SKIPPED | self.manifests(fd, path, regular)
        for name in dirs + links:
            project = name.endswith(".xcodeproj")  # a manifest that is a directory
            if name.startswith(".") or name in skipped or depth == MAX_DEPTH and not project:
                continue
            if not _safe(name):
                self.questions.append(f"{path}: has a directory or link whose name cannot be shown safely; not looked at")
            elif name in links:
                if _is_dir(fd, name):
                    self.questions.append(f"{_at(path, name)}: is a symlink to a directory; not followed")
            elif project:
                self.enter(fd, name, _at(path, name), lambda sub, at: self.marked(sub, at, "project.pbxproj", "xcodeproj"))
            else:
                self.enter(fd, name, _at(path, name), lambda sub, at: self.walk(sub, at, depth + 1))

    def enter(self, fd, name, at, visit):
        try:
            sub = os.open(name, _DIR, dir_fd=fd)
        except OSError:
            self.questions.append(f"{at}: could not be opened; not looked at")
            return
        try:
            visit(sub, at)
        finally:
            os.close(sub)

    def workflows(self, fd):
        def names(sub, at):
            found = [n for n in sorted(os.listdir(sub)) if re.fullmatch(r"[A-Za-z0-9._-]+\.ya?ml", n)]
            self.markers += [f"{at}/{n}" for n in found]
        try:
            hidden = os.open(".github", _DIR, dir_fd=fd)
        except OSError:
            return
        try:
            if "workflows" in os.listdir(hidden):
                self.enter(hidden, "workflows", ".github/workflows", names)
        finally:
            os.close(hidden)

    # ---------------------------------------------------------------- manifests
    def text(self, fd, path, name, parse=lambda text: text):
        """parse(content) with its digest recorded, or None and a question when it is unusable."""
        at = _at(path, name)
        try:
            data = _read(fd, name)
            if data is None:
                raise _Unusable("disappeared")
            self.files.append({"path": at, "sha256": sha256(data)})
            return parse(data.decode("utf-8"))
        except _Unusable as e:
            why = str(e)
        except (ValueError, RecursionError):  # the parser's message could quote the file
            why = "is not valid"
        self.questions.append(f"{at}: {why}")
        return None

    def component(self, ecosystem, manifest, signals, neutral=False):
        signals = [{"found": f, "profile": p} for f, p in sorted(signals)]
        self.components.append({"path": manifest.rpartition("/")[0] or ".", "manifest": manifest, "ecosystem": ecosystem, "signals": signals})
        self.questions += [f"{manifest}: {s['found']} has no Greenlight profile" for s in signals if s["profile"] is None]
        if not signals and not neutral:
            self.questions.append(f"{manifest}: nothing known says what kind of project this is")

    def command(self, path, kind, source, *argv):
        self.commands.append({"kind": kind, "cwd": path, "argv": list(argv), "source": source})

    def manifests(self, fd, path, names) -> set:
        """Every manifest of one directory; returns the generated platform folders to leave out below it."""
        platforms = set()
        if "package.json" in names:
            platforms |= self.npm(fd, path)
        if names & {"pyproject.toml", "requirements.txt"}:
            self.python(fd, path, names)
        elif "setup.py" in names:
            self.questions.append(f"{_at(path, 'setup.py')}: is code, not data; not read")
        if "go.mod" in names:
            self.go(fd, path, names)
        if "Cargo.toml" in names:
            self.rust(fd, path, names)
        if "pubspec.yaml" in names and self.marked(fd, path, "pubspec.yaml", "pubspec.yaml"):
            platforms |= _PLATFORMS["flutter"]
            self.command(path, "test", _at(path, "pubspec.yaml"), "flutter", "test")
            self.command(path, "lint", _at(path, "pubspec.yaml"), "flutter", "analyze")
        for name in _GRADLE:
            if name in names:
                self.marked(fd, path, name, "gradle")
                run = "./gradlew" if "gradlew" in names else "gradle"
                for kind in ("build", "test"):
                    self.command(path, kind, _at(path, name), run, kind)
        if "Makefile" in names:
            self.make(fd, path)
        for name in sorted(names):
            if name in _UNSUPPORTED or name.endswith(_UNSUPPORTED_SUFFIX):
                shown = name if _safe(name) else "a project file"
                self.questions.append(f"{_at(path, shown)}: discovery does not support this kind of project")
        return platforms

    def marked(self, fd, path, name, kind):
        text = self.text(fd, path, name)
        if text is None:
            return False
        signals = [(found, profile) for pattern, found, profile in _TEXT[kind] if pattern.search(text)]
        self.component(kind.partition(".")[0], _at(path, name), signals)
        return bool(signals)

    def npm(self, fd, path) -> set:
        at = _at(path, "package.json")
        doc = self.text(fd, path, "package.json", lambda t: _object(strictjson.loads(t)))
        if doc is None:
            return set()
        runtime = {**_table(doc.get("dependencies")), **_table(doc.get("peerDependencies"))}
        signals = {(d, _NPM[d]) for d in runtime if d in _NPM}
        mobile = any(p == "mobile" for _, p in signals)
        if mobile:  # react-dom is how a mobile app also renders on the web
            signals.discard(("react-dom", "web-react"))
        if doc.get("bin"):
            signals.add(("bin", "cli"))
        workspace = bool(doc.get("workspaces")) or "pnpm-workspace.yaml" in self.names[path]
        self.component("npm", at, signals, neutral=workspace and not runtime)
        pm = self.package_manager(path, at, doc, bool(runtime or _table(doc.get("devDependencies"))))
        for script, body in _table(doc.get("scripts")).items():
            if pm and script in _SCRIPTS and isinstance(body, str) and "no test specified" not in body:
                self.command(path, _SCRIPTS[script], at, pm, "run", script)
        return _PLATFORMS["npm"] if mobile else set()

    def package_manager(self, path, at, doc, installs):
        declared = doc.get("packageManager")
        if declared is not None:
            m = re.match(r"(npm|yarn|pnpm|bun)@", declared) if isinstance(declared, str) else None
            if not m:
                self.gaps.append(f"{at}: packageManager is not npm, yarn, pnpm or bun; its scripts are not listed as commands")
            return m and m[1]
        for d in [path, *_parents(path)]:  # a workspace keeps one lockfile at its root
            locks = sorted(self.names.get(d, set()) & set(_LOCKS))
            if len({_LOCKS[n] for n in locks}) > 1:
                self.gaps.append(f"{at}: conflicting lockfiles {' and '.join(locks)}; its scripts are not listed as commands")
                return None
            if locks:
                return _LOCKS[locks[0]]
        if installs:
            self.gaps.append(f"{at}: no lockfile; npm is assumed")
        return "npm"

    def python(self, fd, path, names):
        manifest = _at(path, "pyproject.toml" if "pyproject.toml" in names else "requirements.txt")
        doc = self.text(fd, path, "pyproject.toml", tomllib.loads) if "pyproject.toml" in names else {}
        project, tool = _table(_table(doc).get("project")), _table(_table(doc).get("tool"))
        poetry = _table(tool.get("poetry"))
        runtime = {_requirement(r) for r in [*_strings(project.get("dependencies")), *_table(poetry.get("dependencies"))]}
        groups = [*_table(project.get("optional-dependencies")).values(), *_table(_table(doc).get("dependency-groups")).values()]
        groups += [list(_table(_table(g).get("dependencies"))) for g in _table(poetry.get("group")).values()]
        found = {d: manifest for d in [*runtime, *(_requirement(r) for g in groups for r in _strings(g))]}
        for name in ("requirements.txt", "requirements-dev.txt"):
            if name in names:
                deps = {_requirement(line) for line in (self.text(fd, path, name) or "").splitlines()}
                found = {**dict.fromkeys(deps, _at(path, name)), **found}
                runtime |= deps if name == "requirements.txt" else set()
        signals = {(d, _PYTHON[d]) for d in runtime if d in _PYTHON}
        if _table(project.get("scripts")) or _table(poetry.get("scripts")):
            signals.add(("scripts", "cli"))
        if doc is not None:
            self.component("python", manifest, signals)

        def source(name, *files):
            """The file that shows this project uses a tool, or None."""
            config = next((_at(path, f) for f in files if f in names), None)
            return config or (manifest if name in tool else found.get(name))

        own = "uv" if "uv.lock" in names else "poetry" if "poetry.lock" in names else None
        prefix = [own, "run"] if own else []
        if _table(_table(doc).get("build-system")):
            self.command(path, "build", manifest, *([own, "build"] if own else ["python3", "-m", "build"]))
        if at := source("pytest", "pytest.ini"):
            self.command(path, "test", at, *prefix, "python3", "-m", "pytest")
        if at := source("ruff", "ruff.toml", ".ruff.toml"):
            self.command(path, "lint", at, *prefix, "ruff", "check", ".")
        elif at := source("flake8", ".flake8"):
            self.command(path, "lint", at, *prefix, "flake8")
        if at := source("mypy", "mypy.ini"):
            self.command(path, "verify", at, *prefix, "mypy", ".")

    def go(self, fd, path, names):
        text = self.text(fd, path, "go.mod")
        if text is None:
            return
        at = _at(path, "go.mod")
        direct = re.findall(r"^[ \t]*(?:require[ \t]+)?([^\s()]+)[ \t]+v\S+[ \t]*$", text, re.M)  # `// indirect` does not match
        self.component("go", at, {(s, p) for s, p in _GO.items() for m in direct if m == s or m.startswith(s + "/")})
        for kind, verb in (("build", "build"), ("test", "test"), ("verify", "vet")):
            self.command(path, kind, at, "go", verb, "./...")
        for config in sorted(names & {".golangci.yml", ".golangci.yaml"})[:1]:
            self.command(path, "lint", _at(path, config), "golangci-lint", "run")

    def rust(self, fd, path, names):
        doc = self.text(fd, path, "Cargo.toml", tomllib.loads)
        if doc is None:
            return
        at = _at(path, "Cargo.toml")
        self.component("rust", at, {(d, _RUST[d]) for d in _table(doc.get("dependencies")) if d in _RUST},
                       neutral="workspace" in doc and "package" not in doc)
        for kind, verb in (("build", "build"), ("test", "test"), ("verify", "check")):
            self.command(path, kind, at, "cargo", verb)
        for config in sorted(names & {"clippy.toml", ".clippy.toml"})[:1]:
            self.command(path, "lint", _at(path, config), "cargo", "clippy")

    def make(self, fd, path):
        rules = re.findall(r"^([A-Za-z0-9_. \t-]+)::?(?![:=])", self.text(fd, path, "Makefile") or "", re.M)
        for target in sorted({t for r in rules for t in r.split()} & set(_SCRIPTS)):
            self.command(path, _SCRIPTS[target], _at(path, "Makefile"), "make", target)


def _at(path, name):
    return name if path == "." else f"{path}/{name}"


def _parents(path):
    return [] if path == "." else [str(p) for p in pathlib.PurePosixPath(path).parents]


def _object(doc):
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def _is_dir(fd, name):
    try:
        return stat.S_ISDIR(os.stat(name, dir_fd=fd).st_mode)
    except OSError:
        return False


def discover(fd, project_gaps=()) -> dict:
    """Everything observed in the checkout open at `fd`. The same content always gives the same document."""
    s = _Scan()
    s.walk(fd)
    s.workflows(fd)
    s.gaps += [f"no {k} command was found" for k in KINDS if k not in {c["kind"] for c in s.commands}]
    if not any(m.startswith(".github/workflows/") for m in s.markers):
        s.gaps.append("no CI workflow in .github/workflows")
    programs = {c["argv"][0] for c in s.commands}
    candidates = sorted({x["profile"] for c in s.components for x in c["signals"]} - {None})
    questions = sorted(s.questions) or ([] if candidates else ["nothing in the repository says what kind of project it is"])
    one = len(candidates) == 1 and not questions
    return {
        "kind": "bootstrap-discovery", "schema_version": 1,
        "components": sorted(s.components, key=lambda c: c["manifest"]),
        "commands": sorted(s.commands, key=lambda c: (c["cwd"], KINDS.index(c["kind"]), c["argv"])),
        "tools": sorted(programs - {"./gradlew"} | {_RUNTIME[p] for p in programs & set(_RUNTIME)}),
        "gaps": sorted([*s.gaps, *project_gaps]),
        "files": sorted(s.files, key=lambda f: f["path"]),
        "markers": sorted(s.markers),
        "recommendation": {"status": "recommended" if one else "ambiguous" if candidates else "unknown",
                           "profile": candidates[0] if one else None, "candidates": candidates, "questions": questions},
    }


def missing_tools(tools, path, checkout) -> list[str]:
    """The tools the host does not have. Looked up only: running one could run something of the project."""
    root = pathlib.Path(os.path.realpath(checkout))
    dirs = [d for d in (path or "").split(os.pathsep) if os.path.isabs(d) and not pathlib.Path(os.path.realpath(d)).is_relative_to(root)]
    return [t for t in tools if not shutil.which(t, path=os.pathsep.join(dirs))]


# -------------------------------------------------------------------- the files P4 would write
_BEGIN, _END = "<!-- greenlight:begin -->", "<!-- greenlight:end -->"
_IMPORT = "@AGENTS.md"


def _agents_block(commands, base_branch):
    def shown(c):
        return ("" if c["cwd"] == "." else f"cd {shlex.quote(c['cwd'])} && ") + shlex.join(c["argv"])

    found = "".join(f"- {c['kind']}: `{shown(c)}`\n" for c in commands) or "- none\n"
    return (f"{_BEGIN}\n## Greenlight\n\nCommands found in this repository (Greenlight did not run them):\n\n{found}\n"
            "Rules for agents:\n\n"
            "- One ticket, one branch, one pull request.\n"
            f"- A human merges. Never merge, and never push to `{base_branch}`.\n"
            "- Never read, print or commit secrets or `.env` files.\n"
            f"{_END}\n")


def _entry(path, action, reason, old=None, new=None, change=None, text=None):
    return {"path": path, "action": action, "reason": reason, "change": change, "text": text,
            "before_sha256": None if old is None else sha256(old), "after_sha256": None if new is None else sha256(new)}


def _edit(path, old, block, managed):
    """The entry for a file that must contain `block`; `managed` blocks are found again by their markers."""
    if old is None:
        return _entry(path, "create", "does not exist", None, block.encode(), "create", block)
    try:
        text = old.decode("utf-8")
    except UnicodeDecodeError:
        return _entry(path, "skip", "is not UTF-8 text", old)
    if managed and (_BEGIN in text or _END in text):
        once = text.count(_BEGIN) == text.count(_END) == 1
        span = once and re.search(rf"^{_BEGIN}\n.*?^{_END}(?:\n|\Z)", text, re.M | re.S)
        if not span:
            return _entry(path, "skip", "its greenlight markers are damaged; fix them by hand", old)
        a, b = span.span()
        new, change, added = text[:a] + block + text[b:], "replace-block", block
    elif not managed and block.strip() in (line.strip() for line in text.splitlines()):
        new, change, added = text, None, None
    else:
        added = ("" if text.endswith("\n") else "\n") + "\n" + block
        new, change = text + added, "append"
    if new == text:
        return _entry(path, "unchanged", "already up to date", old, old)
    return _entry(path, "modify", "the rest of the file is kept", old, new.encode("utf-8"), change, added)


def preview(fd, commands, base_branch) -> list[dict]:
    """What P4 would write in the repository. Existing text is only described by its digest."""
    out = []
    for path, block, managed in (("AGENTS.md", _agents_block(commands, base_branch), True), ("CLAUDE.md", _IMPORT + "\n", False)):
        try:
            out.append(_edit(path, _read(fd, path), block, managed))
        except _Unusable as e:
            out.append(_entry(path, "skip", str(e)))
            if path == "AGENTS.md":  # it may lead to CLAUDE.md itself
                out.append(_entry("CLAUDE.md", "skip", "would import AGENTS.md, which is skipped"))
                break
    return out


# -------------------------------------------------------------------- one registered project
def observe(rec, roots, home, env, gh_bin) -> tuple[dict, list[dict]]:
    """(discovery, file preview) of a registered project whose checkout and identity still match its record."""
    root = rec["checkout_root"]
    try:
        fd = os.open(root, _DIR)
    except OSError as e:
        raise BootstrapError(f"the checkout of '{rec['alias']}' cannot be opened ({e.strerror})") from None
    try:
        reasons = identity.recheck(rec, roots, home, env, gh_bin)
        if reasons:
            raise BootstrapError(f"'{rec['alias']}' does not match its record: {'; '.join(reasons)}")
        gaps = ["no remote: a pull request needs one"] if rec["repo"]["provisional"] else []
        base = [f"refs/heads/{rec['base_branch']}", f"refs/remotes/origin/{rec['base_branch']}"]
        refs = gitio.git([f"--git-dir={root}/.git", "for-each-ref", "--format=%(refname)", *base], root, env).splitlines()
        if not set(refs) & set(base):
            gaps.append(f"no commit on the base branch {rec['base_branch']}")
        if not os.path.samestat(os.fstat(fd), os.stat(root)):  # everything below is read through fd
            raise BootstrapError("the checkout was replaced while it was being checked; try again")
        discovery = discover(fd, gaps)
        return discovery, preview(fd, discovery["commands"], rec["base_branch"])
    except OSError as e:
        raise BootstrapError(f"the checkout of '{rec['alias']}' changed while it was being read ({type(e).__name__})") from None
    finally:
        os.close(fd)


def plan(rec, discovery, files, option) -> dict:
    """The document a human reviews. `option` is the chosen profile as `config apply` would record it now."""
    return {
        "kind": "bootstrap-plan", "schema_version": 1,
        "project": {"project_id": rec["project_id"], "alias": rec["alias"], "checkout_root": rec["checkout_root"],
                    "base_branch": rec["base_branch"], "repo": rec["repo"]},
        "profile": option["profile"],
        "config": {"action": option["action"],
                   "current": {"policy_hash": rec["policy"]["policy_hash"], "effective_config_hash": rec["config"]["effective_config_hash"]},
                   "proposed": {"policy_hash": option["policy_hash"], "effective_config_hash": option["effective_config_hash"]}},
        "discovery": discovery, "discovery_hash": policy.digest(discovery),
        "files": files,
    }
