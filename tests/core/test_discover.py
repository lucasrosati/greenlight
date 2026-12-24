"""Bootstrap discovery over synthetic trees: stack, commands, recommendation, preview (P3, AC3-AC6, AC8)."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

from greenlight_core import bootstrap, policy
from support import discard

REACT = {"react": "^19.0.0", "react-dom": "^19.0.0"}


def npm(**fields):
    return json.dumps({"name": "synthetic", "private": True, **fields})


def pyproject(*deps, extra=""):
    return f'[project]\nname = "synthetic"\nversion = "0.1.0"\ndependencies = {json.dumps(list(deps))}\n{extra}'


# what each ecosystem's own scaffolding leaves behind, reduced to what matters here
GREENFIELD = {
    "web-react": {
        "package.json": npm(type="module", scripts={"dev": "vite", "build": "vite build", "lint": "eslint .", "preview": "vite preview"},
                            dependencies=REACT, devDependencies={"vite": "^7.0.0", "eslint": "^9.0.0"}),
        "package-lock.json": "{}", "index.html": "<div id=root></div>", "src/main.jsx": "", ".gitignore": "node_modules\n"},
    "backend-api": {
        "pyproject.toml": pyproject("fastapi[standard]>=0.115", extra='[dependency-groups]\ndev = ["pytest>=8", "ruff"]\n'),
        "uv.lock": "version = 1\n", "main.py": ""},
    "ai-agent": {"pyproject.toml": pyproject("claude-agent-sdk>=0.1"), "uv.lock": "version = 1\n", "agent.py": ""},
    "cli": {"go.mod": "module example.invalid/tool\n\ngo 1.24\n\nrequire github.com/spf13/cobra v1.8.1\n", "go.sum": "", "main.go": "package main\n"},
    "mobile": {
        "package.json": npm(main="expo-router/entry", scripts={"start": "expo start", "lint": "expo lint"},
                            dependencies={"expo": "~54.0.0", "react": "19.1.0", "react-dom": "19.1.0", "react-native": "0.81.0"}),
        "package-lock.json": "{}", "ios/Podfile": "platform :ios\n", "android/build.gradle": "buildscript {}\n"},
}


class Tree(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-discover-")).resolve()
        self.addCleanup(discard, self.root)

    def write(self, files):
        for path, text in files.items():
            p = self.root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def scan(self, fn):
        fd = os.open(self.root, os.O_RDONLY)
        try:
            return fn(fd)
        finally:
            os.close(fd)

    def discover(self, files=None):
        self.write(files or {})
        return self.scan(bootstrap.discover)

    def fresh(self, files):
        shutil.rmtree(self.root)
        self.root.mkdir()
        return self.discover(files)

    def commands(self, d):
        return {(c["cwd"], c["kind"], " ".join(c["argv"])) for c in d["commands"]}

    def recommended(self, files):
        r = self.fresh(files)["recommendation"]
        return r["status"], r["profile"], r["candidates"]

    def undecided(self, files, status, *candidates):
        self.assertEqual(self.recommended(files), (status, None, list(candidates)))


class Greenfield(Tree):
    def test_each_scaffold_gets_its_profile_with_evidence(self):
        for profile, files in GREENFIELD.items():
            with self.subTest(profile):
                d = self.fresh(files)
                r = d["recommendation"]
                self.assertEqual((r["status"], r["profile"], r["candidates"], r["questions"]), ("recommended", profile, [profile], []))
                signals = [(c["path"], s["found"], s["profile"]) for c in d["components"] for s in c["signals"]]
                self.assertTrue(signals)
                self.assertEqual({s[2] for s in signals}, {profile})
                self.assertIn(d["components"][0]["manifest"], [f["path"] for f in d["files"]])

    def test_an_empty_repository_asks_instead_of_falling_back_to_generic(self):
        for files in ({}, {"README.md": "docs only\n"}):
            self.undecided(files, "unknown")
            self.assertIn("nothing in the repository", self.discover()["recommendation"]["questions"][0])

    def test_the_order_of_sets_never_shows(self):
        """Python orders sets of strings differently in each process."""
        self.write({**GREENFIELD["mobile"], "package.json": npm(dependencies={**REACT, "next": "1", "express": "1", "openai": "1", "ai": "1", "vue": "1"}), "yarn.lock": "",
                    "py/requirements.txt": "ruff\npytest\n", "py/requirements-dev.txt": "ruff\npytest\n", "go.mod": "", ".golangci.yml": "", ".golangci.yaml": "",
                    "Cargo.toml": "[package]\n", "clippy.toml": "", ".clippy.toml": "", "Gemfile": "", "pom.xml": "", "Makefile": "build test lint check verify:\n"})
        code = ("import os, sys\nfrom greenlight_core import bootstrap, policy\nfd = os.open(sys.argv[1], os.O_RDONLY)\n"
                "print(policy.digest([bootstrap.discover(fd)]))")
        core = str(pathlib.Path(bootstrap.__file__).parents[1])
        seen = {subprocess.run([sys.executable, "-B", "-c", code, str(self.root)], env={"PYTHONPATH": core, "PYTHONHASHSEED": str(seed)},
                               capture_output=True, text=True, check=True).stdout for seed in range(8)}
        self.assertEqual(len(seen), 1)

    def test_the_digest_is_pinned(self):
        """Any change of the rules or of the document shape shows up here."""
        got = {p: policy.digest(self.fresh(f)) for p, f in GREENFIELD.items()}
        golden = json.loads((pathlib.Path(__file__).parent / "discovery-golden.json").read_text())
        self.assertEqual(got, golden)

    def test_evidence_is_the_digest_of_the_bytes_read(self):
        import hashlib  # noqa: PLC0415
        d = self.discover(GREENFIELD["cli"])
        self.assertEqual(d["files"], [{"path": "go.mod", "sha256": "sha256:" + hashlib.sha256((self.root / "go.mod").read_bytes()).hexdigest()}])

    def test_creation_order_and_unrelated_files_do_not_matter(self):
        files = {**GREENFIELD["web-react"], "apps/b/package.json": npm(dependencies=REACT), "apps/a/package.json": npm(dependencies=REACT)}
        a = self.fresh(files)
        self.assertEqual(a, self.fresh(dict(reversed(files.items()))))
        self.write({"notes.txt": "x", ".env": "TOKEN=1", "src/other.jsx": "x"})
        self.assertEqual(self.discover(), a)


class Ambiguity(Tree):
    """AC5: one profile only when everything points to it."""

    def test_two_signals_in_one_manifest(self):
        self.undecided({"package.json": npm(dependencies={**REACT, "express": "5"})}, "ambiguous", "backend-api", "web-react")
        self.undecided({"pyproject.toml": pyproject("fastapi", "openai")}, "ambiguous", "ai-agent", "backend-api")
        self.undecided({"pyproject.toml": pyproject("fastapi", extra='[project.scripts]\nx = "x:main"\n')}, "ambiguous", "backend-api", "cli")

    def test_two_components(self):
        self.undecided({"apps/web/package.json": npm(dependencies=REACT), "apps/api/pyproject.toml": pyproject("django")},
                       "ambiguous", "backend-api", "web-react")

    def test_a_component_nothing_is_known_about_stops_the_recommendation(self):
        web = GREENFIELD["web-react"]
        for path, text in {"tools/package.json": npm(dependencies={"left-pad": "1"}), "Gemfile": "", "api/composer.json": "{}", "api/pom.xml": "",
                           "native/CMakeLists.txt": "", "api/App.csproj": "", "api/setup.py": "", "tools/go.mod": "module x\n", "lib/Cargo.toml": "[package]\n",
                           "tools/pyproject.toml": "[tool.x]\n", "d/pubspec.yaml": "name: x\n", "k/build.gradle.kts": "", "M.xcodeproj/project.pbxproj": "MACOSX_DEPLOYMENT_TARGET"}.items():
            with self.subTest(path):
                self.undecided({**web, path: text}, "ambiguous", "web-react")
                self.assertIn(path.split("/")[-1].replace("project.pbxproj", "xcodeproj"), " ".join(self.discover()["recommendation"]["questions"]))

    def test_a_known_framework_without_a_profile_is_not_ignored(self):
        self.undecided({"package.json": npm(dependencies={"vue": "3", "express": "5"})}, "ambiguous", "backend-api")
        self.undecided({"package.json": npm(dependencies={"svelte": "5"})}, "unknown")

    def test_optional_and_platform_dependencies_count(self):
        self.undecided({"package.json": npm(dependencies={"next": "15"}, optionalDependencies={"express": "5"})}, "ambiguous", "backend-api", "web-react")
        self.undecided({"pyproject.toml": pyproject("fastapi", extra='[project.optional-dependencies]\nx = ["typer"]\n')}, "ambiguous", "backend-api", "cli")
        self.undecided({"Cargo.toml": '[package]\n[dependencies]\naxum = "1"\n[target."cfg(unix)".dependencies]\nclap = "4"\n'}, "ambiguous", "backend-api", "cli")

    def test_words_that_are_not_declarations_are_not_signals(self):
        for files in ({"pubspec.yaml": "description: |\n  flutter:\n    sdk: flutter\n"}, {"pubspec.yaml": "dev_dependencies:\n  flutter:\n    sdk: flutter\n"},
                      {"pubspec.yaml": "description: |\n dependencies:\n  flutter:\n    sdk: flutter\n"}, {"pubspec.yaml": " dependencies:\n  flutter:\n   sdk: flutter\n"},
                      {"pubspec.yaml": "dependencies:\n  flutter:\n  sdk: flutter\n"}, {"pubspec.yaml": "dependencies:\n  x:\n    flutter:\n      sdk: flutter\n"},
                      {"build.gradle": "// not id 'com.android.application'\n/* id 'com.android.library'\n*/ plugins { id 'java' }\n"},
                      {"build.gradle": 'description = "uses com.android.application"\n'}, {"build.gradle": """description = "example: id 'com.android.application'"\n"""},
                      {"package.json": '{"dependencies": {"next": null}}'}, {"go.mod": "module x\nrequire (\n)\nexclude (\n\tgithub.com/spf13/cobra v1.8.0\n)\n"}, {"build.gradle": "/* id 'com.android.library'"},
                      {"App.xcodeproj/project.pbxproj": "// IPHONEOS_DEPLOYMENT_TARGET\n"},
                      {"go.mod": "module x\nexclude (\n\tgithub.com/spf13/cobra v1.8.0\n)\nreplace github.com/spf13/cobra v1.8.0 => ../x\n"}):
            with self.subTest(files):
                self.undecided(files, "unknown")

    def test_a_platform_folder_is_part_of_the_app_but_not_a_hiding_place(self):
        app = {"package.json": npm(dependencies={"expo": "54"})}
        self.assertEqual(self.recommended({**app, "android/CMakeLists.txt": "", "ios/X.xcodeproj/project.pbxproj": "", "android/app/build.gradle": ""})[1], "mobile")
        self.undecided({**app, "android/package.json": npm(dependencies={"next": "15"})}, "ambiguous", "mobile", "web-react")
        self.undecided({**app, "android/build.gradle": "id 'org.springframework.boot'"}, "ambiguous", "backend-api", "mobile")
        self.undecided({**app, "native/CMakeLists.txt": ""}, "ambiguous", "mobile")
        self.undecided({**app, "android/Gemfile": ""}, "ambiguous", "mobile")
        self.undecided({**GREENFIELD["web-react"], "android/CMakeLists.txt": ""}, "ambiguous", "web-react")
        self.assertEqual(self.fresh({**app, "android/build.gradle": ""})["commands"], [])
        self.fresh({**app, "android/x": ""})
        (self.root / "android/build.gradle").symlink_to("../elsewhere.gradle")
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")

    def test_dependencies_declared_elsewhere_are_a_question(self):
        self.undecided({"pyproject.toml": '[project]\ndynamic = ["dependencies"]\n[project.scripts]\nx = "x:main"\n'}, "ambiguous", "cli")
        self.undecided({"requirements.txt": "fastapi\n-r base.txt\n"}, "ambiguous", "backend-api")
        self.undecided({"requirements.txt": "fastapi\n--requirement=base.txt\n"}, "ambiguous", "backend-api")
        self.undecided({"requirements.txt": "fastapi\n-rbase.txt\n"}, "ambiguous", "backend-api")

    def test_an_invalid_declaration_is_a_question(self):
        for bad in ({"dependencies": {"express": "5", "next": None}}, {"dependencies": {"express": "5"}, "peerDependencies": ["next"]}, {"dependencies": {"express": "5"}, "bin": True}):
            self.undecided({"package.json": npm(**bad)}, "ambiguous", "backend-api")

    def test_only_a_link_to_a_file_beside_it_is_harmless(self):
        self.write({**GREENFIELD["cli"], "AGENTS.md": "x", "docs/x": ""})
        (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
        self.assertEqual(self.discover()["recommendation"]["status"], "recommended")
        (self.root / "uv.lock").symlink_to("AGENTS.md")  # a lockfile decides commands, whatever it links to
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")
        (self.root / "uv.lock").unlink()
        (self.root / "README.md").symlink_to("docs")
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")

    def test_a_manifest_of_the_wrong_type_is_not_ignored(self):
        self.write(GREENFIELD["cli"])
        for name, make in (("package.json", pathlib.Path.mkdir), ("Side.csproj", pathlib.Path.mkdir), ("Side.sln", lambda p: p.symlink_to("go.mod")), ("App.xcodeproj", pathlib.Path.touch), ("notes.md", lambda p: p.symlink_to("..")), ("Gemfile", lambda p: p.symlink_to("nowhere"))):
            with self.subTest(name):
                p = self.root / name
                make(p)
                r = self.discover()["recommendation"]
                self.assertEqual(r["status"], "ambiguous")
                self.assertIn(name, " ".join(r["questions"]))
                p.rmdir() if p.is_dir() and not p.is_symlink() else p.unlink()

    def test_another_repository_inside_is_not_part_of_this_one(self):
        d = self.discover({**GREENFIELD["cli"], "beta/.git/HEAD": "", "beta/package.json": npm(dependencies=REACT), "sub/.git": "gitdir: x", "sub/Gemfile": ""})
        self.assertEqual((d["recommendation"]["profile"], [f["path"] for f in d["files"]]), ("cli", ["go.mod"]))
        self.assertIn("beta: is another repository", " ".join(d["gaps"]))
        self.assertIn("sub: is another repository", " ".join(d["gaps"]))

    def test_no_file_of_a_nested_xcode_repository_is_opened(self):
        """Not even its project file, and it is not listed: only the presence of `.git` is checked."""
        ios = "IPHONEOS_DEPLOYMENT_TARGET = 18.0;"
        for git in (".git/HEAD", ".git"):  # a clone; a submodule or linked worktree
            for bundle in ("App.xcodeproj", "apps/ios/App.xcodeproj"):
                with self.subTest(git=git, bundle=bundle):
                    self.fresh({**GREENFIELD["web-react"], f"{bundle}/{git}": "gitdir: x", f"{bundle}/project.pbxproj": ios, f"{bundle}/package.json": "{"})
                    opened, listed, real, listdir = [], [], os.open, os.listdir

                    def list_spy(fd):
                        listed.append(os.fstat(fd).st_ino)
                        return listdir(fd)

                    def spy(path, flags, *a, dir_fd=None, **kw):
                        opened.append((path, os.fstat(dir_fd).st_ino if dir_fd is not None else None))
                        return real(path, flags, *a, dir_fd=dir_fd, **kw)
                    with unittest.mock.patch.object(os, "open", spy), unittest.mock.patch.object(os, "listdir", side_effect=list_spy):
                        d = self.scan(bootstrap.discover)
                    self.assertNotIn((self.root / bundle).stat().st_ino, listed)
                    self.assertIn(self.root.stat().st_ino, listed)
                    nested = {p.stat().st_ino for p in [self.root / bundle, *(self.root / bundle).rglob("*")]}
                    self.assertIn("App.xcodeproj", [name for name, _ in opened])  # the spy sees the directory itself
                    self.assertEqual([name for name, parent in opened if parent in nested], [])
                    self.assertEqual((d["recommendation"]["status"], d["recommendation"]["profile"]), ("recommended", "web-react"))
                    self.assertEqual([f["path"] for f in d["files"]], ["package.json"])
                    self.assertIn(f"{bundle}: is another repository; not looked at", d["gaps"])
        self.assertEqual(self.recommended({"App.xcodeproj/project.pbxproj": ios})[1], "mobile")  # its own project still counts

    def test_the_content_of_an_xcode_project_does_not_count_as_entries(self):
        many = {f"App.xcodeproj/f{i}": "" for i in range(12)}
        with unittest.mock.patch.object(bootstrap, "MAX_ENTRIES", 10):
            self.assertEqual(self.recommended({**many, "App.xcodeproj/project.pbxproj": "IPHONEOS_DEPLOYMENT_TARGET = 18.0;"})[1], "mobile")
            self.assertIn("App.xcodeproj: is another repository; not looked at", self.fresh({**GREENFIELD["cli"], **many, "App.xcodeproj/.git": ""})["gaps"])

    def test_an_xcode_project_is_not_read_when_its_git_cannot_be_checked(self):
        self.write({**GREENFIELD["cli"], "App.xcodeproj/project.pbxproj": "IPHONEOS_DEPLOYMENT_TARGET = 18.0;"})
        real = os.stat

        def failing(path, *a, **kw):
            if path == ".git":
                raise OSError(5, "Input/output error")
            return real(path, *a, **kw)
        with unittest.mock.patch.object(os, "stat", failing):
            d = self.discover()
        self.assertEqual([f["path"] for f in d["files"]], ["go.mod"])
        self.assertEqual(d["recommendation"], {"status": "ambiguous", "profile": None, "candidates": ["cli"],
                                               "questions": ["App.xcodeproj: cannot be inspected; not looked at"]})

    def test_an_xcode_project_that_cannot_be_inspected_is_a_question(self):
        self.write({**GREENFIELD["cli"], "App.xcodeproj/.git": ""})
        (self.root / "App.xcodeproj").chmod(0o400)
        self.addCleanup((self.root / "App.xcodeproj").chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")

    def test_react_alone_is_not_a_web_app(self):
        self.undecided({"package.json": npm(dependencies={"react": "19"})}, "unknown")

    def test_a_workspace_root_without_code_defers_to_its_packages(self):
        for root in ({"package.json": npm(workspaces=["apps/*"])}, {"package.json": npm(), "pnpm-workspace.yaml": "packages: [apps/*]\n"}):
            self.assertEqual(self.recommended({**root, "apps/web/package.json": npm(dependencies=REACT)}), ("recommended", "web-react", ["web-react"]))
        self.undecided({"package.json": npm(workspaces=["apps/*"], dependencies={"left-pad": "1"}), "apps/web/package.json": npm(dependencies=REACT)},
                       "ambiguous", "web-react")
        self.undecided({"package.json": npm(workspaces=["apps/*"])}, "unknown")
        self.undecided({"package.json": npm(workspaces=[]), "apps/web/package.json": npm(dependencies=REACT)}, "ambiguous", "web-react")

        for cargo, status in (("[workspace]\nmembers = []\n", "recommended"), ("[profile.release]\n", "ambiguous"), ('[workspace]\n[package]\nname = "x"\n', "ambiguous"), ('[package]\nname = "x"\n', "ambiguous")):
            self.assertEqual(self.recommended({"Cargo.toml": cargo, "api/Cargo.toml": '[dependencies]\nserde = "1"\naxum = "0.8"\n'})[0], status)

    def test_development_dependencies_do_not_define_the_stack(self):
        self.undecided({"package.json": npm(devDependencies=REACT)}, "unknown")
        self.undecided({"pyproject.toml": pyproject(extra='[dependency-groups]\ndev = ["fastapi"]\n')}, "unknown")
        self.undecided({"requirements.txt": "", "requirements-dev.txt": "fastapi\n"}, "unknown")

    def test_examples_and_installed_packages_are_not_the_project(self):
        other = npm(dependencies={"express": "5"})
        skipped = {f"{d}/package.json": other for d in ("node_modules/x", "vendor/x", "examples/x", "tests/fixtures", "dist", ".hidden", "Pods/x")}
        self.assertEqual(self.recommended({**GREENFIELD["web-react"], **skipped}), ("recommended", "web-react", ["web-react"]))


class Stacks(Tree):
    def test_signals_by_ecosystem(self):
        cases = {
            "web-react": [{"package.json": npm(dependencies={"next": "15"})}, {"package.json": npm(peerDependencies=REACT)}],
            "backend-api": [{"package.json": npm(dependencies={"@nestjs/core": "11"})}, {"requirements.txt": "# api\nFlask==3.0 ; python_version > '3'\n"},
                            {"requirements.txt": "--index-url https://u:p@example.invalid/\nuvicorn\nfastapi\n"},
                            {"pyproject.toml": '[tool.poetry.dependencies]\npython = "^3.12"\nDjango = "^5"\n', "poetry.lock": ""},
                            {"go.mod": "module x\nrequire (\n\tgithub.com/gin-gonic/gin v1.10.0\n\tgolang.org/x/net v0.1.0 // indirect\n)\n"},
                            {"go.mod": "module x\nrequire github.com/labstack/echo/v4 v4.13.0\n"},
                            {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\naxum = "0.8"\n'},
                            {"go.mod": 'module x\nrequire "github.com/gin-gonic/gin" v1.10.0\n'},
                            {"build.gradle.kts": 'plugins {\n  id(\n    "org.springframework.boot"\n  )\n}\n'}, {"build.gradle": "apply plugin: 'org.springframework.boot'\n"},
                            {"build.gradle.kts": 'apply(plugin = "org.springframework.boot")\n'},
                            {"build.gradle": "plugins { id 'org.springframework.boot' version '3.4.0' }\n"}],
            "ai-agent": [{"package.json": npm(dependencies={"@anthropic-ai/sdk": "1"})}, {"pyproject.toml": pyproject("Pydantic_AI")}],
            "cli": [{"package.json": npm(bin={"x": "x.js"})}, {"pyproject.toml": '[tool.poetry.scripts]\nx = "x:main"\n'}, {"pyproject.toml": pyproject(extra='[project.scripts]\nx = "x:main"\n')},
                    {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\nclap = { version = "4" }\n'}],
            "mobile": [{"pubspec.yaml": "name: x\ndependencies:\n# the SDK\n\n  flutter:\n    sdk: flutter\n", "macos/Runner.xcodeproj/project.pbxproj": "", "linux/CMakeLists.txt": ""},
                       {"pubspec.yaml": "dependencies:\n  x: ^1\n  flutter:\n   sdk: flutter\n"},
                       {"App.xcodeproj/project.pbxproj": "IPHONEOS_DEPLOYMENT_TARGET = 18.0;"},
                       {"build.gradle.kts": "alias(libs.plugins.android.application) apply false\n", "app/build.gradle.kts": 'id("com.android.application")\n'}],
        }
        for profile, trees in cases.items():
            for files in trees:
                with self.subTest(profile=profile, files=sorted(files)):
                    self.assertEqual(self.recommended(files), ("recommended", profile, [profile]))

    def test_an_indirect_go_module_is_not_a_signal(self):
        self.undecided({"go.mod": "module x\nrequire (\n\tgithub.com/spf13/cobra v1.8.1 // indirect\n)\n"}, "unknown")

    def test_similar_names_are_not_signals(self):
        self.undecided({"go.mod": "module x\nrequire github.com/spf13/cobra-extras v1.0.0\n"}, "unknown")
        self.undecided({"requirements.txt": "flask-extras\n"}, "unknown")


class Commands(Tree):
    def test_scripts_run_with_the_package_manager_of_the_lockfile(self):
        scripts = {"build": "x", "lint": "x", "test": "x", "typecheck": "x", "deploy": "x"}
        for lock, pm in (("package-lock.json", "npm"), ("yarn.lock", "yarn"), ("pnpm-lock.yaml", "pnpm"), ("bun.lock", "bun"), ("bun.lockb", "bun")):
            d = self.fresh({"package.json": npm(scripts=scripts), lock: ""})
            self.assertEqual(self.commands(d), {(".", k, f"{pm} run {s}") for k, s in (("build", "build"), ("lint", "lint"), ("test", "test"), ("verify", "typecheck"))})
            self.assertEqual(d["tools"], sorted({"node", pm} if pm != "bun" else {"bun"}))
            self.assertEqual({c["source"] for c in d["commands"]}, {"package.json"})

    def test_a_package_uses_the_lockfile_of_its_workspace(self):
        d = self.discover({"package.json": npm(workspaces=["apps/*"]), "pnpm-lock.yaml": "", "apps/web/package.json": npm(dependencies=REACT, scripts={"test": "x"})})
        self.assertEqual(self.commands(d), {("apps/web", "test", "pnpm run test")})
        self.assertNotIn("lockfile", " ".join(d["gaps"]))

    def test_conflicting_lockfiles_give_no_command(self):
        files = {"package.json": npm(scripts={"test": "x"}), "package-lock.json": "", "yarn.lock": ""}
        d = self.fresh(files)
        self.assertEqual(d["commands"], [])
        self.assertIn("package-lock.json and yarn.lock", " ".join(d["gaps"]))
        d = self.fresh({**files, "package.json": npm(scripts={"test": "x"}, packageManager="yarn@4.5.0+sha512.abc")})
        self.assertEqual(self.commands(d), {(".", "test", "yarn run test")})
        self.assertNotIn("package.json:", " ".join(d["gaps"]))
        d = self.fresh({"package.json": npm(dependencies=REACT, scripts={"test": "x"}, packageManager="yarn@4.5.0")})
        self.assertEqual(self.commands(d), {(".", "test", "yarn run test")})
        self.assertIn("package.json: no lockfile", " ".join(d["gaps"]))

    def test_an_unknown_package_manager_is_never_a_command(self):
        d = self.discover({"package.json": npm(scripts={"test": "x"}, packageManager="curl@1")})
        self.assertEqual(d["commands"], [])
        self.assertIn("packageManager", " ".join(d["gaps"]))

    def test_a_package_that_installs_nothing_needs_no_lockfile(self):
        self.assertNotIn("lockfile", " ".join(self.fresh({"package.json": npm(bin="x.js")})["gaps"]))
        self.assertIn("lockfile", " ".join(self.fresh({"package.json": npm(devDependencies={"x": "1"})})["gaps"]))

    def test_the_placeholder_of_npm_init_is_not_a_test(self):
        d = self.discover({"package.json": npm(scripts={"test": 'echo "Error: no test specified" && exit 1'})})
        self.assertEqual(d["commands"], [])
        self.assertIn("no test command", " ".join(d["gaps"]))

    def test_python(self):
        tools = '[build-system]\nrequires = ["hatchling"]\n[tool.ruff]\nline-length = 100\n[tool.mypy]\n[tool.pytest.ini_options]\n'
        expected = {("build", "python3 -m build"), ("lint", "ruff check ."), ("test", "python3 -m pytest"), ("verify", "mypy .")}
        for lock, prefix in ((None, ""), ("uv.lock", "uv run "), ("poetry.lock", "poetry run ")):
            d = self.fresh({"pyproject.toml": pyproject(extra=tools), **({lock: ""} if lock else {})})
            want = {(".", k, "uv build" if (k, lock) == ("build", "uv.lock") else "poetry build" if (k, lock) == ("build", "poetry.lock") else prefix + c) for k, c in expected}
            self.assertEqual(self.commands(d), want)
            self.assertEqual(d["tools"], {"uv.lock": ["uv"], "poetry.lock": ["poetry"]}.get(lock, ["mypy", "python3", "ruff"]))

    def test_python_tools_from_files_and_requirements(self):
        d = self.discover({"requirements.txt": "fastapi\nmypy\n", "requirements-dev.txt": "pytest\nmypy\n", ".flake8": "", "pytest.ini": ""})
        self.assertEqual({c["kind"]: c["source"] for c in d["commands"]}, {"test": "pytest.ini", "lint": ".flake8", "verify": "requirements-dev.txt"})
        self.assertEqual(d["components"][0]["manifest"], "requirements.txt")
        self.assertEqual(self.commands(d),
                         {(".", "test", "python3 -m pytest"), (".", "lint", "flake8"), (".", "verify", "mypy .")})

    def test_other_ecosystems(self):
        self.assertEqual(self.commands(self.fresh({"go.mod": "module x\n", ".golangci.yml": ""})),
                         {(".", "build", "go build ./..."), (".", "test", "go test ./..."), (".", "verify", "go vet ./..."), (".", "lint", "golangci-lint run")})
        self.assertEqual(self.commands(self.fresh({"Cargo.toml": "[package]\n", "clippy.toml": ""})),
                         {(".", "build", "cargo build"), (".", "test", "cargo test"), (".", "verify", "cargo check"), (".", "lint", "cargo clippy")})
        self.assertEqual(self.commands(self.fresh({"pubspec.yaml": "dependencies:\n  flutter:\n    sdk: flutter\n"})), {(".", "test", "flutter test"), (".", "lint", "flutter analyze")})
        d = self.fresh({"build.gradle": "", "gradlew": ""})
        self.assertEqual((self.commands(d), d["tools"]), ({(".", "build", "./gradlew build"), (".", "test", "./gradlew test")}, ["java"]))
        self.assertEqual(self.fresh({"build.gradle": ""})["tools"], ["gradle", "java"])

    def test_make_targets(self):
        d = self.discover({"Makefile": "build: x\n\tcc\ntest lint:\n\t./run\nCHECK := 1\ncheck := 2\nverify::\n\ttrue\n.PHONY: build\n"})
        self.assertEqual(self.commands(d), {(".", "build", "make build"), (".", "test", "make test"), (".", "lint", "make lint"), (".", "verify", "make verify")})
        self.assertEqual(self.fresh({"Makefile": "all:\n\ttest: helper\n"})["commands"], [])

    def test_only_a_regular_file_is_a_workflow(self):
        self.write({"x": "", ".github/workflows/README.md": ""})
        (self.root / ".github/workflows/dir.yml").mkdir(parents=True)
        (self.root / ".github/workflows/link.yml").symlink_to("../../x")
        self.assertIn("no CI workflow", " ".join(self.discover()["gaps"]))

    def test_missing_commands_and_ci_are_gaps(self):
        gaps = " ".join(self.discover()["gaps"])
        for word in ("no build command", "no lint command", "no test command", "no verify command", "no CI workflow"):
            self.assertIn(word, gaps)
        d = self.fresh({"package.json": npm(dependencies=REACT, scripts={"build": "x"}), ".github/workflows/ci.yml": "secret: body"})
        gaps = " ".join(d["gaps"])
        self.assertNotIn("CI", gaps)
        self.assertNotIn("no build", gaps)
        self.assertIn("package.json: no lockfile", gaps)
        self.assertIn(".github/workflows/ci.yml", d["markers"])
        self.assertEqual([f["path"] for f in d["files"]], ["package.json"])


class Untrusted(Tree):
    """The repository is input, never authority, and never a way to other files (AC3)."""

    def test_unusable_manifests_stop_the_recommendation(self):
        deep = "[" * 5000 + "]" * 5000
        for path, text in (("package.json", "{"), ("package.json", '{"a": 1, "a": 2}'), ("package.json", "[]"), ("package.json", '{"a": %s}' % deep),
                           ("package.json", " " * (bootstrap.MAX_BYTES + 1)), ("pyproject.toml", "x ="), ("pyproject.toml", f"x = {deep}"), ("Cargo.toml", "\x00"),
                           ("package.json", GREENFIELD["web-react"]["package.json"] + " " * bootstrap.MAX_BYTES)):
            with self.subTest(path=path, text=text[:20]):
                d = self.fresh({**{k: v for k, v in GREENFIELD["cli"].items()}, path: text})
                self.assertEqual((d["recommendation"]["status"], d["recommendation"]["profile"]), ("ambiguous", None))
                self.assertIn(path, " ".join(d["recommendation"]["questions"]))

    def test_a_manifest_that_is_not_text(self):
        for name in ("build.gradle", "pubspec.yaml", "requirements.txt", "Makefile", "pyproject.toml"):
            self.fresh(GREENFIELD["cli"])
            (self.root / name).write_bytes(b"\xff\xfe")
            r = self.discover()["recommendation"]
            self.assertEqual((r["status"], len(r["questions"])), ("ambiguous", 1), (name, r["questions"]))
        self.fresh(GREENFIELD["mobile"])
        (self.root / "go.mod").write_bytes(b"\xff\xfe")
        d = self.discover()
        self.assertEqual((d["recommendation"]["status"], [c for c in d["commands"] if c["argv"][0] == "go"]), ("ambiguous", []))

    def test_what_changes_between_listing_and_opening_is_not_read(self):
        """The type is checked again on what was opened; here, straight on the functions that open."""
        (self.root / "file").write_text("x")
        (self.root / "link").symlink_to("file")
        (self.root / "dir").mkdir()
        (self.root / "dirlink").symlink_to("dir")
        os.mkfifo(self.root / "fifo")
        (self.root / ".env").write_text("TOKEN=1")
        os.link(self.root / ".env", self.root / "hardlink")

        def check(fd):
            self.assertEqual((bootstrap._read(fd, "file"), bootstrap._read(fd, "gone")), (b"x", None))
            for name in ("link", "dir", "fifo", "hardlink"):
                with self.assertRaises(bootstrap._Unusable):
                    bootstrap._read(fd, name)
            s = bootstrap._Scan()
            for name in ("dirlink", "file", "gone"):
                s.enter(fd, name, name, lambda *_: self.fail("entered"))
            self.assertIsNone(s.text(fd, ".", "gone"))
            self.assertEqual(len(s.questions), 4)
        self.scan(check)
        (self.root / "AGENTS.md").mkdir()
        self.assertEqual([f["action"] for f in self.scan(lambda fd: bootstrap.preview(fd, [], "main"))], ["skip", "skip"])

    def test_no_descriptor_is_left_open(self):
        self.write({"a/b/go.mod": "", ".github/workflows/x.yml": ""})
        before = len(os.listdir("/dev/fd"))
        self.discover()
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_a_directory_that_lists_but_cannot_be_inspected(self):
        self.write({**GREENFIELD["cli"], "tools/package.json": "{}"})
        (self.root / "tools").chmod(0o400)
        self.addCleanup((self.root / "tools").chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")

    def test_github_without_workflows_is_not_a_question(self):
        self.assertEqual(self.recommended({**GREENFIELD["cli"], ".github/CODEOWNERS": ""})[0], "recommended")

    def test_binary_manifest(self):
        (self.root / "package.json").write_bytes(b'\xff\xfe{"dependencies": {"react-dom": "1"}}')
        self.assertEqual(self.discover()["recommendation"]["status"], "unknown")

    def test_odd_shapes_are_not_a_crash(self):
        for doc in ({"dependencies": []}, {"scripts": "x"}, {"scripts": {"test": 5}}, {"packageManager": 3}, {"workspaces": 1}, {"dependencies": {"react-dom": None}}, {"bin": 0}):
            self.fresh({"package.json": json.dumps(doc)})
        for text in ("project = 1\n", "[project]\ndependencies = 1\n", "[project]\ndependencies = [1]\n", "tool = 3\n", "[tool]\npoetry = 1\n", "dependency-groups = 1\n",
                     "[dependency-groups]\ndev = [{include-group = 'x'}]\n", "build-system = 1\n"):
            self.fresh({"pyproject.toml": text})
        for text in ("dependencies = 1\n", "[workspace]\nmembers = []\n"):
            self.fresh({"Cargo.toml": text})

    def test_symlinks_are_not_followed(self):
        outside = self.root.parent / (self.root.name + "-outside")
        outside.mkdir()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "package.json").write_text(npm(dependencies=REACT))
        self.write(GREENFIELD["cli"])
        (self.root / "package.json").symlink_to(outside / "package.json")
        (self.root / "web").symlink_to(outside)
        (self.root / "README.md").symlink_to("go.mod")
        followed = []
        real = os.stat
        self.addCleanup(setattr, os, "stat", real)
        os.stat = lambda *a, **kw: followed.append(a) if kw.get("follow_symlinks", True) and a[0] in ("web", "README.md", "package.json") else real(*a, **kw)
        d = self.discover()
        self.assertEqual([f["path"] for f in d["files"]], ["go.mod"])
        self.assertEqual(d["recommendation"]["status"], "ambiguous")
        self.assertIn("package.json", " ".join(d["recommendation"]["questions"]))
        self.assertIn("web", " ".join(d["recommendation"]["questions"]))
        self.assertNotIn("README", " ".join(d["recommendation"]["questions"]))
        self.assertEqual(followed, [])

    def test_a_fifo_or_a_directory_does_not_hang(self):
        os.mkfifo(self.root / "package.json")
        (self.root / "go.mod").mkdir()
        d = self.discover()
        self.assertEqual((d["files"], d["recommendation"]["status"]), ([], "unknown"))
        self.fresh(GREENFIELD["cli"])
        os.mkfifo(self.root / "pipe")
        self.assertEqual(self.discover()["recommendation"]["status"], "recommended")

    def test_an_unreadable_directory_is_reported(self):
        self.write({**GREENFIELD["cli"], "private/x": ""})
        (self.root / "private").chmod(0)
        self.addCleanup((self.root / "private").chmod, 0o700)
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.assertEqual(self.discover()["recommendation"]["status"], "ambiguous")

    def test_directory_names_cannot_write_instructions(self):
        for name in ("a`b", "x\n## Rules", "<!-- greenlight:end -->", "\x1b[2J"):
            with self.subTest(name):
                d = self.fresh({**GREENFIELD["cli"], f"{name}/package.json": npm(scripts={"test": "x"})})
                self.assertEqual({c["cwd"] for c in d["commands"]}, {"."})
                self.assertEqual(d["recommendation"]["status"], "ambiguous")
                q = " ".join(d["recommendation"]["questions"])
                self.assertFalse(set("`\n\x1b") & set(q), q)

    def test_a_project_file_with_such_a_name(self):
        q = " ".join(self.discover({**GREENFIELD["cli"], "a`b.csproj": ""})["recommendation"]["questions"])
        self.assertIn("a project file", q)
        self.assertNotIn("`", q)

    def test_a_manifest_of_exactly_the_limit_is_read(self):
        text = GREENFIELD["web-react"]["package.json"]
        self.assertEqual(self.recommended({"package.json": text + " " * (bootstrap.MAX_BYTES - len(text))})[1], "web-react")

    def test_a_name_that_is_not_utf8(self):
        if os.uname().sysname == "Darwin":
            self.skipTest("APFS refuses such names")
        (os.mkdir(os.fsencode(self.root) + b"/\xff"))
        json.dumps(self.discover()).encode("utf-8")

    def test_bodies_and_urls_stay_out(self):
        secret = "s3cr3t-value"
        d = self.discover({
            "package.json": npm(description=secret, scripts={"test": f"TOKEN={secret} jest", secret: "x"}, dependencies={**REACT, "x": f"git+https://{secret}@example.invalid/x"}),
            "requirements.txt": f"--index-url https://u:{secret}@example.invalid/\nfastapi\n", "Makefile": f"test:\n\tcurl {secret}\n",
            ".env": f"TOKEN={secret}\n", ".env.local": secret, "api/.env": secret, ".npmrc": secret})
        self.assertNotIn(secret, json.dumps(d))
        self.assertEqual([f["path"] for f in d["files"]], ["Makefile", "package.json", "requirements.txt"])
        self.assertNotIn(".env", json.dumps(d))

    def test_hostile_text_takes_linear_time(self):
        n = bootstrap.MAX_BYTES // 2
        t = time.monotonic()
        self.fresh({"pubspec.yaml": "\n" * n, "Makefile": "a" + " " * n, "go.mod": "a" + " " * n, "requirements.txt": " " * n,
                    "AGENTS.md": "<!-- greenlight:begin -->\n" * (n // 26)})
        self.fresh({"pubspec.yaml": "s" * n + ":\n" + " x\n" * (n // 4)})  # nothing is copied per line
        self.scan(lambda fd: bootstrap.preview(fd, [], "main"))
        self.assertLess(time.monotonic() - t, 5)

    def test_a_component_is_found_two_levels_down_and_not_deeper(self):
        self.assertEqual(self.recommended({"a/b/package.json": npm(dependencies=REACT), "a/b/c/package.json": npm(dependencies={"express": "5"})}),
                         ("recommended", "web-react", ["web-react"]))
        self.assertEqual(self.recommended({"a/b/App.xcodeproj/project.pbxproj": "IPHONEOS_DEPLOYMENT_TARGET = 18.0;"}), ("recommended", "mobile", ["mobile"]))

    def test_a_tree_too_large_is_refused(self):
        self.write({f"f{i}": "" for i in range(12)})
        old, bootstrap.MAX_ENTRIES = bootstrap.MAX_ENTRIES, 10
        self.addCleanup(setattr, bootstrap, "MAX_ENTRIES", old)
        with self.assertRaises(bootstrap.BootstrapError):
            self.discover()
        self.fresh({f"f{i}": "" for i in range(10)})  # exactly the limit
        with self.assertRaises(bootstrap.BootstrapError):
            self.fresh({f".github/workflows/{i}.yml": "" for i in range(12)})


class Tools(Tree):
    def test_a_tool_is_looked_up_on_the_host_not_in_the_project(self):
        host, inside = self.root / "host", self.root / "repo" / "node_modules" / ".bin"
        for d, tool in ((host, "node"), (inside, "npm")):
            d.mkdir(parents=True)
            (d / tool).write_text("")
            (d / tool).chmod(0o755)
        (host / "yarn").write_text("")  # not executable
        path = os.pathsep.join([str(inside), "", ".", str(self.root / "gone"), str(host)])
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(inside)
        self.assertEqual(bootstrap.missing_tools(["node", "npm", "yarn"], path, self.root / "repo"), ["npm", "yarn"])
        self.assertEqual(bootstrap.missing_tools(["node"], None, self.root / "repo"), ["node"])
        os.chdir(host)
        self.assertEqual(bootstrap.missing_tools(["node"], ".", self.root / "repo"), ["node"])
        if (self.root / "REPO").exists():  # a file system that ignores case
            self.assertEqual(bootstrap.missing_tools(["npm"], str(self.root / "REPO/node_modules/.bin"), self.root / "repo"), ["npm"])


class Preview(Tree):
    """AC8: what P4 would write, computed without writing."""
    COMMANDS = [{"kind": "test", "cwd": ".", "argv": ["npm", "run", "test"], "source": "package.json"},
                {"kind": "build", "cwd": "my app", "argv": ["go", "build", "./..."], "source": "go.mod"}]

    def preview(self, commands=None, base="main"):
        return {f["path"]: f for f in self.scan(lambda fd: bootstrap.preview(fd, self.COMMANDS if commands is None else commands, base))}

    def carry_out(self, files):
        """Do by hand exactly what the preview says."""
        for f in files.values():
            p = self.root / f["path"]
            if f["action"] == "create":
                p.write_bytes(f["text"].encode())
            elif f["action"] == "modify":
                old = p.read_bytes()
                self.assertEqual(f["before_sha256"], bootstrap.sha256(old))
                if f["change"] == "append":
                    p.write_bytes(old + f["text"].encode())
                else:
                    a, b = old.index(b"<!-- greenlight:begin -->"), old.index(b"<!-- greenlight:end -->\n") + len(b"<!-- greenlight:end -->\n")
                    p.write_bytes(old[:a] + f["text"].encode() + old[b:])
            self.assertEqual(f["after_sha256"], bootstrap.sha256(p.read_bytes()))

    def test_greenfield_creates_both_files_and_then_nothing(self):
        files = self.preview()
        self.assertEqual({p: (f["action"], f["before_sha256"]) for p, f in files.items()}, {"AGENTS.md": ("create", None), "CLAUDE.md": ("create", None)})
        text = files["AGENTS.md"]["text"]
        self.assertIn("- test: `npm run test`\n", text)
        self.assertIn("- build: `cd 'my app' && go build ./...`\n", text)
        self.assertIn("`main`", text)
        self.assertEqual(files["CLAUDE.md"]["text"], "@AGENTS.md\n")
        self.assertEqual(os.listdir(self.root), [])
        self.carry_out(files)
        self.assertEqual({f["action"] for f in self.preview().values()}, {"unchanged"})

    def test_existing_text_is_kept_and_never_shown(self):
        for existing in ("# Private notes\n", "# Private notes", "# Private\r\nnotes\r\n", ""):
            with self.subTest(existing):
                for name in ("AGENTS.md", "CLAUDE.md"):
                    (self.root / name).write_bytes(existing.encode())
                files = self.preview()
                self.assertEqual({f["action"] for f in files.values()}, {"modify"})
                self.assertNotIn("Private", json.dumps(files))
                blank = "\n" if existing.endswith("\n") else "\n\n"
                self.assertEqual(files["CLAUDE.md"]["text"], blank + "@AGENTS.md\n")
                self.carry_out(files)
                for name in ("AGENTS.md", "CLAUDE.md"):
                    self.assertTrue((self.root / name).read_bytes().startswith(existing.encode()))
                self.assertIn("\n@AGENTS.md\n", "\n" + (self.root / "CLAUDE.md").read_text())
                self.assertEqual({f["action"] for f in self.preview().values()}, {"unchanged"})

    def test_an_old_block_is_replaced_in_place(self):
        self.carry_out(self.preview())
        p = self.root / "AGENTS.md"
        p.write_text("before\n" + p.read_text() + "after\n")
        files = self.preview(commands=[])
        self.assertEqual((files["AGENTS.md"]["action"], files["AGENTS.md"]["change"]), ("modify", "replace-block"))
        self.carry_out(files)
        self.assertTrue(p.read_text().startswith("before\n<!-- greenlight:begin -->"))
        self.assertTrue(p.read_text().endswith("<!-- greenlight:end -->\nafter\n"))
        self.assertNotIn("npm", p.read_text())
        self.assertIn("\n- none\n", p.read_text())

    def test_the_markers_mean_nothing_in_the_other_file(self):
        (self.root / "CLAUDE.md").write_text("<!-- greenlight:begin -->\nx\n<!-- greenlight:end -->\n")
        self.assertEqual(self.preview()["CLAUDE.md"]["change"], "append")

    def test_what_cannot_be_edited_safely_is_left_alone(self):
        begin, end = "<!-- greenlight:begin -->\n", "<!-- greenlight:end -->\n"
        for text in (begin, end, end + begin, begin + end + begin + end, "x" + begin + end, begin + end.rstrip("\n") + " x\n"):
            with self.subTest(text):
                (self.root / "AGENTS.md").write_text(text)
                f = self.preview()["AGENTS.md"]
                self.assertEqual((f["action"], f["after_sha256"]), ("skip", None))
                self.assertIn("marker", f["reason"])
        (self.root / "AGENTS.md").write_bytes(b"\xff")
        self.assertEqual({p: f["action"] for p, f in self.preview().items()}, {"AGENTS.md": "skip", "CLAUDE.md": "skip"})

    def test_a_file_that_would_outgrow_the_limit_is_left_alone(self):
        (self.root / "AGENTS.md").write_text("x" * bootstrap.MAX_BYTES)
        f = self.preview()["AGENTS.md"]
        self.assertEqual((f["action"], f["after_sha256"]), ("skip", None))
        (self.root / "AGENTS.md").write_text("x\n")
        added = len(self.preview()["AGENTS.md"]["text"].encode())
        for size, action in ((bootstrap.MAX_BYTES - added, "modify"), (bootstrap.MAX_BYTES - added + 1, "skip")):
            (self.root / "AGENTS.md").write_text("x" * (size - 1) + "\n")
            self.assertEqual(self.preview()["AGENTS.md"]["action"], action)
        (self.root / "AGENTS.md").write_text("x" * (bootstrap.MAX_BYTES + 1))
        self.assertEqual(self.preview()["AGENTS.md"]["action"], "skip")
        (self.root / "AGENTS.md").unlink()
        many = [{**self.COMMANDS[0], "cwd": "d" * 200}] * (bootstrap.MAX_BYTES // 200)
        self.assertEqual(self.preview(commands=many)["AGENTS.md"]["action"], "skip")

    def test_links_between_the_two_files_are_left_alone(self):
        (self.root / "AGENTS.md").write_text("x\n")
        (self.root / "CLAUDE.md").symlink_to("AGENTS.md")
        files = self.preview()
        self.assertEqual((files["AGENTS.md"]["action"], files["CLAUDE.md"]["action"]), ("modify", "skip"))
        for name in ("AGENTS.md", "CLAUDE.md"):
            (self.root / name).unlink()
        (self.root / "CLAUDE.md").write_text("x\n")
        (self.root / "AGENTS.md").symlink_to("CLAUDE.md")
        self.assertEqual({f["action"] for f in self.preview().values()}, {"skip"})  # importing it would be a loop


if __name__ == "__main__":
    unittest.main()
