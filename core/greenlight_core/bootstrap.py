"""Bootstrap discovery and plan (spec v1 §3, §5; P3): what a repository is, observed without running or changing it.

The checkout is untrusted input. It is read through directory descriptors that never follow a symlink, only
the manifests named here are opened, and nothing from them reaches the output except names this module knows.
A profile is recommended only when every component points to the same one; anything else is a question for a
human, because P2 cannot loosen a configuration once it is applied.

The plan is a pure function of the project's identity, the files read, the policy and the profile, so a stale one
is refused by computing it again and comparing the hash. It approves nothing. This module only reads; carrying
out a plan is onboarding.py.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import re
import shlex
import shutil
import stat
import tempfile
import tomllib
import typing

from . import executables, gitio, identity, policy, registry, strictjson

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
_PLUGIN = r"""(?:^|[{;])[ \t]*(?:(?:id|classpath|apply[ \t]+plugin:)(?:[ \t]*\(\s*|[ \t]*)["']%s|apply\(\s*plugin\s*=\s*["']%s|alias\(\s*libs\.plugins\.%s)"""
_TEXT = {  # manifests that are not data formats: the declarations that count
    "gradle": [(re.compile(_PLUGIN % (r"com\.android\.", r"com\.android\.", r"android\."), re.M), "android gradle plugin", "mobile"),
               (re.compile(_PLUGIN % (r"org\.springframework\.boot", r"org\.springframework\.boot", "spring"), re.M), "spring boot", "backend-api")],
    "xcode": [(re.compile(r"IPHONEOS_DEPLOYMENT_TARGET[ \t]*="), "iOS target", "mobile")],
}
_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)|//[^\n]*", re.S)
_GRADLE = ("build.gradle", "build.gradle.kts")
_UNSUPPORTED = {"Gemfile", "composer.json", "pom.xml", "mix.exs", "build.sbt", "CMakeLists.txt", "Package.swift", "deno.json"}
_UNSUPPORTED_SUFFIX = (".csproj", ".fsproj", ".sln")
_MANIFESTS = {"package.json", "pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.py", "go.mod", "Cargo.toml",
              "pubspec.yaml", "Makefile", *_GRADLE, *_UNSUPPORTED}
_LOCKS = {"package-lock.json": "npm", "yarn.lock": "yarn", "pnpm-lock.yaml": "pnpm", "bun.lock": "bun", "bun.lockb": "bun"}
_MARKERS = {*_LOCKS, "pnpm-workspace.yaml", "uv.lock", "poetry.lock", "pytest.ini", "ruff.toml", ".ruff.toml", ".flake8", "mypy.ini",
            ".golangci.yml", ".golangci.yaml", "clippy.toml", ".clippy.toml", "gradlew"}
# folders a cross-platform framework generates inside its own project, and the manifests that are its own there
_NATIVE = {"CMakeLists.txt", "Package.swift"}
_PLATFORMS = {"npm": {"android", "ios"}, "flutter": {"android", "ios", "macos", "linux", "windows", "web"}}
_SCRIPTS = {"build": "build", "lint": "lint", "test": "test", "verify": "verify", "validate": "verify", "check": "verify",
            "typecheck": "verify", "type-check": "verify"}
_RUNTIME = {"npm": "node", "yarn": "node", "pnpm": "node", "gradle": "java", "./gradlew": "java"}


class BootstrapError(ValueError):
    """Discovery cannot give a trustworthy answer (exit code 1)."""


class Mismatch(BootstrapError):
    """The checkout is not the registered project any more. Read, not assumed."""


class _Unusable(Exception):
    """A file that exists but is not read, with the reason. Never quotes the file."""


class _Unreadable(_Unusable):
    """It is, or may be, a plain file, and it could not be opened: nothing is known about its content."""


def _is(fd, name, kind) -> bool:
    """Whether `name` is of that kind. Not being able to look is a yes: it is no proof of the contrary."""
    try:
        return kind(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _read(fd, name) -> bytes | None:
    """The bytes of one regular file of the directory `fd`; None when it does not exist."""
    try:
        f = os.open(name, _FILE, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError:
        raise (_Unreadable if _is(fd, name, stat.S_ISREG) else _Unusable)("is a symlink or cannot be opened") from None
    try:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:  # a second name could be that of a secret
            raise _Unusable("is not a regular file, or has another hard link")
        with os.fdopen(f, "rb", closefd=False) as file:
            data = file.read(MAX_BYTES + 1)
    finally:
        os.close(f)
    if len(data) > MAX_BYTES:
        raise _Unusable("is too large")
    return data


def _safe(name):
    """Names end up in a Markdown file agents read, and in a terminal: nothing that could leave a code span."""
    return name.isprintable() and not set("`<") & set(name)


def _project_file(name):
    return name in _MANIFESTS or name.endswith(_UNSUPPORTED_SUFFIX)


def _go_requires(text):
    """The direct dependencies of a go.mod."""
    inside = False
    for line in text.splitlines():
        code, _, comment = line.partition("//")
        words = code.replace("(", " ( ").split()
        if words[:2] == ["require", "("]:
            inside = True
        elif words[:1] == [")"]:
            inside = False
        elif words and comment.strip() != "indirect" and (inside or words[0] == "require"):
            yield (words[0] if inside else "".join(words[1:2])).strip('"`')


def _uses_flutter(text):
    """dependencies / flutter / `sdk: flutter` in a pubspec, in block style only."""
    where = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            indent = len(line) - len(line.lstrip(" "))
            where = [*(w for w in where if w[0] < indent), (indent, line.strip())]
            if where[0][0] == 0 and [entry for _, entry in where] == ["dependencies:", "flutter:", "sdk: flutter"]:
                return True
    return False


def _table(x):
    return x if isinstance(x, dict) else {}


def _strings(x):
    return [v for v in x if isinstance(v, str)] if isinstance(x, list) else []


def _shown(name):
    return name if _safe(name) else "a project file"


def _requirement(line):
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
    return m and re.sub(r"[-_.]+", "-", m[1]).lower()


class _Scan:
    def __init__(self):
        self.entries = 0
        self.names = {}  # directory -> its regular files
        self.components, self.files, self.markers, self.commands, self.gaps, self.questions = [], [], [], [], [], []
        self.unread = []  # what could not be looked at: said in the questions too, but there it is mixed with what was

    # ---------------------------------------------------------------- walking
    def list(self, fd):
        listed = os.listdir(fd)
        self.entries += len(listed)
        if self.entries > MAX_ENTRIES:
            raise BootstrapError(f"the first levels of the repository have more than {MAX_ENTRIES} entries; discovery refuses to guess")
        return listed

    def foreign(self, fd, path) -> bool:
        """Whether a directory is another repository, or may be. Asked before anything in it is listed or counted."""
        try:
            os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError:
            self.unread.append(path)
            self.questions.append(f"{path}: cannot be inspected; not looked at")
        else:
            self.gaps.append(f"{path}: is another repository; not looked at")
        return True

    def walk(self, fd, path=".", depth=0, native=False):
        """`native`: inside a platform folder of a mobile app, whose native projects are the app's own."""
        listed = self.list(fd)
        regular, dirs, links = set(), [], []
        for name in listed:
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            except OSError:
                self.unread.append(f"an entry of {path}")
                self.questions.append(f"{path}: has an entry that cannot be inspected")
                continue
            bundle = name.endswith(".xcodeproj")  # a manifest that is a directory
            if stat.S_ISREG(mode) and not bundle:
                regular.add(name)
            elif _project_file(name) or bundle and not stat.S_ISDIR(mode):
                self.questions.append(f"{_at(path, _shown(name))}: is not the type of file it should be; not read")
            elif stat.S_ISDIR(mode):
                dirs.append(name)
            elif stat.S_ISLNK(mode):
                links.append(name)
        self.names[path] = regular
        links = [n for n in links if n in _MARKERS or not _beside(fd, n, regular)]
        self.markers += [_at(path, n) for n in regular & _MARKERS]
        platforms = self.manifests(fd, path, regular, native)
        for name in dirs + links:
            bundle = name.endswith(".xcodeproj")
            if name.startswith(".") or name in _SKIPPED or depth == MAX_DEPTH and not bundle:
                continue
            if not _safe(name):
                self.questions.append(f"{path}: has a directory or link whose name cannot be shown safely; not looked at")
            elif bundle:
                self.enter(fd, name, _at(path, name), lambda sub, at: self.marked(sub, at, "project.pbxproj", "xcode", native))
            else:
                inner = native or name in platforms
                self.enter(fd, name, _at(path, name), lambda sub, at: self.walk(sub, at, depth + 1, inner))  # noqa: B023 — called now

    def enter(self, fd, name, at, visit):
        try:
            sub = os.open(name, _DIR, dir_fd=fd)
        except OSError:
            if _is(fd, name, stat.S_ISDIR):
                self.unread.append(at)
            self.questions.append(f"{at}: is a symlink or cannot be opened; not looked at")
            return
        try:
            if not self.foreign(sub, at):
                visit(sub, at)
        finally:
            os.close(sub)

    def workflows(self, fd):
        def names(sub, at):
            self.markers += [f"{at}/{n}" for n in self.list(sub) if re.fullmatch(r"[A-Za-z0-9._-]+\.ya?ml", n)
                             and stat.S_ISREG(os.stat(n, dir_fd=sub, follow_symlinks=False).st_mode)]
        try:
            hidden = os.open(".github", _DIR, dir_fd=fd)
        except OSError:
            if _is(fd, ".github", stat.S_ISDIR):
                self.unread.append(".github")
            return
        try:
            if not self.foreign(hidden, ".github") and "workflows" in self.list(hidden):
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
            if isinstance(e, _Unreadable):
                self.unread.append(at)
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

    def manifests(self, fd, path, names, native) -> set:
        """Every manifest of one directory; returns the platform folders of the mobile app it is, if it is one."""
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
        if "pubspec.yaml" in names and self.marked(fd, path, "pubspec.yaml", "flutter", False):
            platforms |= _PLATFORMS["flutter"]
            self.command(path, "test", _at(path, "pubspec.yaml"), "flutter", "test")
            self.command(path, "lint", _at(path, "pubspec.yaml"), "flutter", "analyze")
        for name in _GRADLE:
            if name in names:
                self.marked(fd, path, name, "gradle", native)
                run = "./gradlew" if "gradlew" in names else "gradle"
                for kind in () if native else ("build", "test"):
                    self.command(path, kind, _at(path, name), run, kind)
        if "Makefile" in names:
            self.make(fd, path)
        for name in names:
            if (name in _UNSUPPORTED or name.endswith(_UNSUPPORTED_SUFFIX)) and not (native and name in _NATIVE):
                self.questions.append(f"{_at(path, _shown(name))}: discovery does not support this kind of project")
        return platforms

    def marked(self, fd, path, name, kind, native):
        text = self.text(fd, path, name)
        if text is None:
            return False
        if kind == "flutter":
            signals = [("flutter", "mobile")] if _uses_flutter(text) else []
        else:
            text = _COMMENT.sub(" ", text)
            signals = [(found, profile) for pattern, found, profile in _TEXT[kind] if pattern.search(text)]
        self.component(kind, _at(path, name), signals, neutral=native)
        return bool(signals)

    def npm(self, fd, path) -> set:
        at = _at(path, "package.json")
        doc = self.text(fd, path, "package.json", lambda t: _object(strictjson.loads(t)))
        if doc is None:
            return set()
        runtime = {d for k in ("dependencies", "optionalDependencies", "peerDependencies")
                   for d, version in _table(doc.get(k)).items() if isinstance(version, str)}
        signals = {(d, _NPM[d]) for d in runtime if d in _NPM}
        mobile = any(p == "mobile" for _, p in signals)
        if mobile:  # react-dom is how a mobile app also renders on the web
            signals.discard(("react-dom", "web-react"))
        if doc.get("bin") and isinstance(doc["bin"], (str, dict)):
            signals.add(("bin", "cli"))
        elif doc.get("bin"):
            self.questions.append(f"{at}: bin is not valid")
        for k in ("dependencies", "optionalDependencies", "peerDependencies"):
            declared = doc.get(k) or {}
            if not isinstance(declared, dict) or not all(isinstance(v, str) for v in declared.values()):
                self.questions.append(f"{at}: {k} is not valid")
        workspace = bool(doc.get("workspaces")) or "pnpm-workspace.yaml" in self.names[path]
        self.component("npm", at, signals, neutral=workspace and not runtime)
        pm = self.package_manager(path, at, doc, bool(runtime or _table(doc.get("devDependencies"))))
        for script, body in _table(doc.get("scripts")).items():
            if pm and script in _SCRIPTS and isinstance(body, str) and "no test specified" not in body:
                self.command(path, _SCRIPTS[script], at, pm, "run", script)
        return _PLATFORMS["npm"] if mobile else set()

    def package_manager(self, path, at, doc, installs):
        near = (self.names.get(d, set()) & set(_LOCKS) for d in [path, *_parents(path)])  # a workspace keeps one lockfile at its root
        locks = sorted(next(filter(None, near), ()))
        if installs and not locks:
            self.gaps.append(f"{at}: no lockfile")
        declared = doc.get("packageManager")
        if declared is not None:
            m = re.match(r"(npm|yarn|pnpm|bun)@", declared) if isinstance(declared, str) else None
            if not m:
                self.gaps.append(f"{at}: packageManager is not npm, yarn, pnpm or bun; its scripts are not listed as commands")
            return m and m[1]
        if len({_LOCKS[n] for n in locks}) > 1:
            self.gaps.append(f"{at}: conflicting lockfiles {' and '.join(locks)}; its scripts are not listed as commands")
            return None
        return _LOCKS[locks[0]] if locks else "npm"

    def python(self, fd, path, names):
        manifest = _at(path, "pyproject.toml" if "pyproject.toml" in names else "requirements.txt")
        doc = self.text(fd, path, "pyproject.toml", tomllib.loads) if "pyproject.toml" in names else {}
        project, tool = _table(_table(doc).get("project")), _table(_table(doc).get("tool"))
        poetry = _table(tool.get("poetry"))
        extras = [r for g in _table(project.get("optional-dependencies")).values() for r in _strings(g)]
        runtime = {_requirement(r) for r in [*_strings(project.get("dependencies")), *extras, *_table(poetry.get("dependencies"))]}
        groups = list(_table(_table(doc).get("dependency-groups")).values())
        groups += [list(_table(_table(g).get("dependencies"))) for g in _table(poetry.get("group")).values()]
        found = {d: manifest for d in [*runtime, *(_requirement(r) for g in groups for r in _strings(g))]}
        for name in sorted(names & {"requirements.txt", "requirements-dev.txt"}):
            text = self.text(fd, path, name)
            if text is None:
                doc = None
                continue
            deps = {_requirement(line) for line in text.splitlines()}
            found = {**dict.fromkeys(deps, _at(path, name)), **found}
            if name == "requirements.txt":
                runtime |= deps
                if re.search(r"^[ \t]*(?:-r|--requirement)", text, re.M):
                    self.questions.append(f"{_at(path, name)}: includes another requirements file, which is not read")
        if "dependencies" in _strings(project.get("dynamic")):
            self.questions.append(f"{manifest}: its dependencies are declared elsewhere")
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
        direct = set(_go_requires(text))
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
        tables = [doc, *map(_table, _table(doc.get("target")).values())]
        self.component("rust", at, {(d, _RUST[d]) for t in tables for d in _table(t.get("dependencies")) if d in _RUST},
                       neutral="workspace" in doc and "package" not in doc)
        for kind, verb in (("build", "build"), ("test", "test"), ("verify", "check")):
            self.command(path, kind, at, "cargo", verb)
        for config in sorted(names & {"clippy.toml", ".clippy.toml"})[:1]:
            self.command(path, "lint", _at(path, config), "cargo", "clippy")

    def make(self, fd, path):
        rules = re.findall(r"^([A-Za-z0-9_.][A-Za-z0-9_. \t-]*)::?(?![:=])", self.text(fd, path, "Makefile") or "", re.M)
        for target in {t for r in rules for t in r.split()} & set(_SCRIPTS):
            self.command(path, _SCRIPTS[target], _at(path, "Makefile"), "make", target)


def _at(path, name):
    return name if path == "." else f"{path}/{name}"


def _beside(fd, name, files):
    """Whether a link names a file of its own directory, such as CLAUDE.md -> AGENTS.md. Only the link is read."""
    try:
        return os.readlink(name, dir_fd=fd) in files
    except OSError:
        return False


def _parents(path):
    return [str(p) for p in pathlib.PurePosixPath(path).parents]


def _object(doc):
    if not isinstance(doc, dict):
        raise ValueError
    return doc


def discover(fd, project_gaps=(), unread=None) -> dict:
    """Everything observed in the checkout open at `fd`. The same content always gives the same document.

    What could not be looked at is added to `unread`, for whoever has to tell it from what was found different.
    """
    s = _Scan()
    s.walk(fd)
    s.workflows(fd)
    s.gaps += [f"no {k} command was found" for k in KINDS if k not in {c["kind"] for c in s.commands}]
    if not any(m.startswith(".github/workflows/") for m in s.markers):
        s.gaps.append("no CI workflow in .github/workflows")
    if unread is not None:
        unread += s.unread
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


def _inside(path, checkout) -> bool:
    """By file identity: the same directory can be spelled in more than one way."""
    real = pathlib.Path(os.path.realpath(path))
    return any(os.path.exists(p) and os.path.samefile(p, checkout) for p in (real, *real.parents))


def _host_path(path, checkout) -> str:
    """PATH without relative directories and without any inside the checkout: its programs are the project's."""
    return os.pathsep.join(d for d in (path or "").split(os.pathsep) if os.path.isabs(d) and not _inside(d, checkout))


def missing_tools(tools, path, checkout) -> list[str]:
    """The tools the host does not have. Looked up only: running one could run something of the project."""
    return [t for t in tools if not shutil.which(t, path=_host_path(path, checkout))]


# -------------------------------------------------------------------- the files a plan writes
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


def _span(text):
    """Where the managed block is, or None when its markers are not exactly one pair on lines of their own."""
    if text.count(_BEGIN) == text.count(_END) == 1:
        span = re.search(rf"^{_BEGIN}\n.*?^{_END}(?:\n|\Z)", text, re.M | re.S)
        return span and span.span()
    return None


def block_of(data: bytes) -> str:
    text = data.decode("utf-8")
    a, b = _span(text)
    return text[a:b]


def _with_block(data: bytes, block) -> bytes:
    text = data.decode("utf-8")
    a, b = _span(text)
    return (text[:a] + block + text[b:]).encode("utf-8")


def carried_out(entry, old: bytes | None) -> bytes:
    """The content of the file once `entry` is carried out on `old`."""
    if entry["change"] == "replace-block":
        return _with_block(old, entry["text"])
    return (old or b"") + entry["text"].encode("utf-8")


def undone(entry, replaced, new: bytes) -> bytes | None:
    """What carried_out() was given, from what it returned; `replaced` is the block that was there. None: no file."""
    if entry["change"] == "replace-block":
        return _with_block(new, replaced)
    return None if entry["change"] == "create" else new.removesuffix(entry["text"].encode("utf-8"))


def _edit(path, old, block, managed):
    """The entry for a file that must contain `block`; `managed` blocks are found again by their markers."""
    if old is None:
        if len(block.encode("utf-8")) > MAX_BYTES:
            return _entry(path, "skip", "would become too large")
        return _entry(path, "create", "does not exist", None, block.encode("utf-8"), "create", block)
    try:
        text = old.decode("utf-8")
    except UnicodeDecodeError:
        return _entry(path, "skip", "is not UTF-8 text", old)
    if managed and (_BEGIN in text or _END in text):
        span = _span(text)
        if not span:
            return _entry(path, "skip", "its greenlight markers are damaged; fix them by hand", old)
        a, b = span
        new, change, added = text[:a] + block + text[b:], "replace-block", block
    elif not managed and block.strip() in (line.strip() for line in text.splitlines()):
        new, change, added = text, None, None
    else:
        added = ("" if text.endswith("\n") else "\n") + "\n" + block
        new, change = text + added, "append"
    if new == text:
        return _entry(path, "unchanged", "already up to date", old, old)
    if len(new.encode("utf-8")) > MAX_BYTES:
        return _entry(path, "skip", "would become too large", old)
    return _entry(path, "modify", "the rest of the file is kept", old, new.encode("utf-8"), change, added)


class Seen(typing.NamedTuple):
    """One of the two files on its own: what a plan would do with it, and what that answer rests on."""
    entry: dict
    read: bool = True  # False: it is there, or may be, and could not be looked at
    block: bool = False  # it has Greenlight's block, so what is right for it depends on what discovery found
    error: OSError | None = None


def _has_block(data) -> bool:
    try:
        return data is not None and _span(data.decode("utf-8")) is not None
    except UnicodeDecodeError:
        return False


def _listed(fd) -> list[str]:
    return os.listdir(fd)


def _confirmed(fd, name) -> bool:
    """Whether a file that could not be opened as if it were not there is absent: only a listing without it says so."""
    try:
        return name not in _listed(fd)
    except OSError:
        return False


def artifacts(fd, commands, base_branch) -> list[Seen]:
    out = []
    for path, block, managed in (("AGENTS.md", _agents_block(commands, base_branch), True), ("CLAUDE.md", _IMPORT + "\n", False)):
        try:
            data = _read(fd, path)
            read = data is not None or _confirmed(fd, path)
            out.append(Seen(_edit(path, data, block, managed), read, managed and _has_block(data)))
        except _Unusable as e:
            out.append(Seen(_entry(path, "skip", str(e)), read=not isinstance(e, _Unreadable)))
        except OSError as e:
            out.append(Seen(_entry(path, "skip", "cannot be read"), read=False, error=e))
    return out


def preview(fd, commands, base_branch) -> list[dict]:
    """What the plan writes in the repository. Existing text is only described by its digest."""
    agents, claude = artifacts(fd, commands, base_branch)
    if agents.error:
        raise agents.error
    if agents.entry["action"] == "skip":  # it may even be a link to CLAUDE.md
        return [agents.entry, _entry("CLAUDE.md", "skip", "would import AGENTS.md, which is skipped")]
    if claude.error:
        raise claude.error
    return [agents.entry, claude.entry]


# -------------------------------------------------------------------- one registered project
def _replaced(fd, root):
    if not os.path.samestat(os.fstat(fd), os.stat(root)):
        raise BootstrapError("the checkout was replaced while it was being checked; try again")


@contextlib.contextmanager
def checkout(rec, roots, home, env):
    """The open directory of a registered project whose checkout and identity still match its record."""
    root = rec["checkout_root"]
    try:
        fd = os.open(root, _DIR)
    except (FileNotFoundError, NotADirectoryError):
        raise Mismatch(f"the checkout of '{rec['alias']}' is not there any more") from None
    except OSError as e:
        raise BootstrapError(f"the checkout of '{rec['alias']}' cannot be opened ({e.strerror})") from None
    try:
        reasons, unverified = identity.recheck(rec, roots, home, env)
        if reasons:
            raise Mismatch(f"'{rec['alias']}' does not match its record: {'; '.join(reasons)}")
        if unverified:
            raise identity.unverified(rec, unverified)
        with _reading(rec):
            _replaced(fd, root)  # whoever uses fd uses what was checked
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _reading(rec):
    try:
        yield
    except OSError as e:
        raise BootstrapError(f"the checkout of '{rec['alias']}' changed while it was being read ({type(e).__name__})") from None


def _discovery(rec, fd, env, unread=None) -> dict:
    root = rec["checkout_root"]
    with _reading(rec):
        gaps = ["no remote: a pull request needs one"] if rec["repo"]["provisional"] else []
        base = [f"refs/heads/{rec['base_branch']}", f"refs/remotes/origin/{rec['base_branch']}"]
        refs = gitio.git([f"--git-dir={root}/.git", "for-each-ref", "--format=%(refname)", *base], root, env).splitlines()
        if not set(refs) & set(base):
            gaps.append(f"no commit on the base branch {rec['base_branch']}")
        _replaced(fd, root)  # git was given the path
        return discover(fd, gaps, unread)


def look(rec, fd, env) -> tuple[dict, list[dict]]:
    """(discovery, file preview) of the checkout open at `fd`: what a plan is made of."""
    discovery = _discovery(rec, fd, env)
    with _reading(rec):
        return discovery, preview(fd, discovery["commands"], rec["base_branch"])


def inspect(rec, fd, env) -> tuple[list[str], list[Seen]]:
    """(why discovery is incomplete, the two files): what a verification is made of. One failure does not hide the rest."""
    unread, commands = [], []
    try:
        commands = _discovery(rec, fd, env, unread)["commands"]
        unread = [f"{path} cannot be read" for path in dict.fromkeys(unread)]
    except (BootstrapError, gitio.GitError, executables.ProgramError) as e:
        unread = [str(e)]
    with _reading(rec):
        seen = artifacts(fd, commands, rec["base_branch"])
        _replaced(fd, rec["checkout_root"])
    return unread, seen


def _lay_out(rec, commit, env, d):
    """The first levels of a commit as files in the empty directory `d`: names and types, and the content of what discovery reads.

    No checkout: that would run the filters the repository configures, and trust what is in it now.
    """
    listing = gitio.read(["ls-tree", "-r", "-t", "-l", "-z", "--full-tree", commit], rec["checkout_root"], env)[1]
    content = []
    for line in os.fsdecode(listing).split("\0")[:-1]:
        meta, _, path = line.partition("\t")
        mode, kind, oid, size = meta.split()
        parts = path.split("/")
        if any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
            raise BootstrapError("the commit has a path that no checkout can have")
        if len(parts) > MAX_DEPTH + 2:  # App.xcodeproj/project.pbxproj in the deepest directory
            continue
        at = d / path
        if kind != "blob":  # a directory, or a submodule, which is another repository
            at.mkdir(mode=0o700)
        elif mode == "120000":
            content.append((oid, at.symlink_to))
        else:
            with open(at, "xb") as f:
                if int(size) > MAX_BYTES:
                    f.truncate(MAX_BYTES + 1)  # to be found too large
                elif _project_file(at.name) or at.name in ("AGENTS.md", "CLAUDE.md", "project.pbxproj"):
                    content.append((oid, at.write_bytes))
    # links last: nothing is written through one
    content.sort(key=lambda c: c[1].__name__ == "symlink_to")
    for (_, put), data in zip(content, gitio.objects([oid for oid, _ in content], rec["checkout_root"], env)):
        put(data if put.__name__ == "write_bytes" else os.fsdecode(data))


def inspect_commit(rec, commit, env, tmp) -> tuple[list[str], list[Seen]]:
    """inspect(), of a commit in the repository of the project instead of the files of its checkout."""
    with tempfile.TemporaryDirectory(prefix="greenlight-plan-", dir=tmp) as d:
        try:
            _lay_out(rec, commit, env, pathlib.Path(d))
            fd = os.open(d, _DIR)
        except (BootstrapError, gitio.GitError, executables.ProgramError, OSError, ValueError) as e:
            return [f"the commit {commit} could not be looked at ({e.strerror if isinstance(e, OSError) else e})"], []
        try:
            unread = []
            commands = discover(fd, (), unread)["commands"]
            return [f"{path} cannot be read" for path in dict.fromkeys(unread)], artifacts(fd, commands, rec["base_branch"])
        except (BootstrapError, OSError) as e:
            return [str(e)], []
        finally:
            os.close(fd)


def observe(rec, roots, home, env) -> tuple[dict, list[dict]]:
    with checkout(rec, roots, home, env) as fd:
        return look(rec, fd, env)


def plan(rec, discovery, files, overrides, option) -> dict:
    """The document a human reviews. `overrides` are the applied ones; `option` is what `config apply` would record."""
    def overrides_hash(doc):
        return doc and policy.digest(doc)

    return {
        "kind": "bootstrap-plan", "schema_version": 1,
        "project": registry.plan_identity(rec),
        "profile": option["profile"],
        "config": {"action": option["action"],
                   "current": {"policy_hash": rec["policy"]["policy_hash"], "effective_config_hash": rec["config"]["effective_config_hash"],
                               "overrides_hash": overrides_hash(overrides)},
                   "proposed": {"policy_hash": option["policy_hash"], "effective_config_hash": option["effective_config_hash"],
                                "overrides_hash": overrides_hash(option["overrides"])}},
        "discovery": discovery, "discovery_hash": policy.digest(discovery),
        "files": files,
    }
