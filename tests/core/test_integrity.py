"""Findings R1-R5 of the second independent review of P1 (PR #15).

R1 plan reads committed WAL content; R2 git metadata stays inside the checkout; R3 state files are
regular files of GREENLIGHT_HOME; R4 columns and record_json agree on every read and identity is
immutable; R5 only the JSON data model and an allowlisted regex subset are accepted.
"""
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest

from greenlight_core import identity, paths, registry, schema
from support import ROOT, World

VALIDATOR = schema.Validator.from_dir(ROOT / "schemas" / "v1")
EXAMPLES = ROOT / "schemas" / "v1" / "examples"


def example(name):
    return json.loads((EXAMPLES / f"{name}.example.json").read_text())


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()
        self.db = self.w.ghome / "greenlight.db"

    def register(self, repo, name, *more, **kw):
        return self.w.run("register", "--repo", str(repo), "--name", name, *more, **kw)

    def candidate(self, repo, alias):
        env = self.w.env()
        roots = paths.authorized_roots([str(self.w.root)], home=self.w.home, greenlight_home=self.w.ghome)
        return identity.candidate(str(repo), alias, roots, self.w.ghome, env, env["GH_BIN"], lifecycle="REGISTERED")

    def store(self):
        s = registry.Store(self.db, VALIDATOR)
        self.addCleanup(s.close)
        return s

    def repo_b(self):
        return self.w.repo("b", remote="https://github.com/synthetic/fixture-b.git", node_id="R_synthB")

    def refused(self, p, *words):
        self.assertIn(p.returncode, (1, 2), p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        for word in words:
            self.assertIn(word, p.stderr)


class R1PlanSeesTheWal(Base):
    def open_writer_with_beta_in_the_wal(self):
        self.register(self.w.repo("a"), "alpha", check=True)  # checkpointed into the main file
        b = self.repo_b()
        writer = self.store()
        writer.db.execute("PRAGMA wal_autocheckpoint = 0")
        rec = self.candidate(b, "beta")
        self.assertEqual(writer.register(rec)[0], "created")  # committed; lives only in the WAL
        self.assertNotIn(rec["project_id"].encode(), self.db.read_bytes())
        self.assertIn(rec["project_id"].encode(), self.db.with_name("greenlight.db-wal").read_bytes())
        return b, rec

    def test_committed_record_in_the_wal_is_recognized(self):
        b, rec = self.open_writer_with_beta_in_the_wal()
        before = self.w.snapshot()
        p = self.register(b, "beta", "--plan", "--json")
        out = json.loads(p.stdout)
        self.assertEqual((out["action"], out["record"]["project_id"]), ("unchanged", rec["project_id"]))
        self.assertEqual(self.w.snapshot(), before)

    def test_conflict_that_only_exists_in_the_wal_is_refused(self):
        b, _ = self.open_writer_with_beta_in_the_wal()
        p = self.register(b, "beta-two", "--plan", "--json")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(json.loads(p.stdout)["action"], "refuse")

    def test_wal_left_by_a_killed_writer_is_read_and_left_alone(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        b = self.repo_b()
        rec = self.candidate(b, "beta")
        code = ("import json, os, sys; from greenlight_core import registry, schema; "
                "s = registry.Store(sys.argv[1], schema.Validator.from_dir(sys.argv[2])); "
                "s.db.execute('PRAGMA wal_autocheckpoint = 0'); s.register(json.loads(sys.argv[3])); os._exit(9)")
        p = subprocess.run([sys.executable, "-B", "-c", code, str(self.db), str(ROOT / "schemas" / "v1"), json.dumps(rec)],
                           env={**self.w.env(), "PYTHONPATH": str(ROOT / "core")}, timeout=60)
        self.assertEqual(p.returncode, 9)
        before = self.w.snapshot()
        self.assertIn("greenlight.db-wal", before)
        out = json.loads(self.register(b, "beta", "--plan", "--json", check=True).stdout)
        self.assertEqual((out["action"], out["record"]["project_id"]), ("unchanged", rec["project_id"]))
        self.assertEqual(self.w.snapshot(), before)

    def test_plan_leaves_no_temporary_copy_behind(self):
        b, _ = self.open_writer_with_beta_in_the_wal()
        before = sorted(p.name for p in self.w.tmp.iterdir())
        self.register(b, "beta", "--plan", check=True)
        self.assertEqual(sorted(p.name for p in self.w.tmp.iterdir()), before)

    def test_state_that_never_settles_is_refused_not_guessed(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        original, n = registry._read_state, iter(range(10**6))
        registry._read_state = lambda path: (original(path)[0], str(next(n)).encode())
        self.addCleanup(setattr, registry, "_read_state", original)
        with self.assertRaises(registry.RegistryError):
            with registry.snapshot(self.db):
                self.fail("an unstable state must not produce a snapshot")

    def test_rollback_journal_is_refused(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        self.db.with_name("greenlight.db-journal").write_bytes(b"hot journal")
        self.refused(self.register(repo, "alpha", "--plan"), "journal")


class R2GitMetadataStaysInside(Base):
    def external(self):
        ext = self.w.tmp / "external"
        ext.mkdir()
        self.w.git("init", "-q", str(ext))
        self.w.git("remote", "add", "origin", "https://github.com/synthetic/external.git", cwd=ext)
        self.w.node_ids["synthetic/external"] = "R_external"
        return ext

    def assert_refused_before_identity(self, checkout, *words):
        log = self.w.tmp / "gh.log"
        for more in (["--plan"], []):
            self.refused(self.register(checkout, "alpha", *more, SHIM_LOG=str(log)), *words)
        self.assertFalse(log.exists(), "GitHub was consulted for a refused checkout")
        self.assertEqual(self.w.db_files(), [])

    def test_git_symlink_to_an_external_repository(self):
        ext = self.external()
        checkout = self.w.root / "a"
        checkout.mkdir()
        os.symlink(ext / ".git", checkout / ".git")
        self.assert_refused_before_identity(checkout, ".git is a symlink")

    def test_separate_git_dir(self):
        checkout = self.w.root / "a"
        self.w.git("init", "-q", "--separate-git-dir", str(self.w.tmp / "sep.git"), str(checkout))
        self.w.git("remote", "add", "origin", "https://github.com/synthetic/fixture-a.git", cwd=checkout)
        self.w.node_ids["synthetic/fixture-a"] = "R_synthA"
        self.assertTrue((checkout / ".git").is_file())
        self.assert_refused_before_identity(checkout, ".git is a file")

    def test_metadata_inside_git_dir_pointing_outside(self):
        ext = self.external()
        for name in ("config", "HEAD", "objects", "refs"):
            with self.subTest(name):
                checkout = self.w.repo(f"link-{name.lower()}", node_id=None)
                target = checkout / ".git" / name
                shutil.rmtree(target) if target.is_dir() else target.unlink()
                os.symlink(ext / ".git" / name, target)
                self.assert_refused_before_identity(checkout, name)

    def test_commondir_file(self):
        ext = self.external()
        checkout = self.w.repo("a")
        (checkout / ".git" / "commondir").write_text(str(ext / ".git") + "\n")
        self.assert_refused_before_identity(checkout, "commondir")

    def test_config_include_is_refused(self):
        ext = self.external()
        for i, key in enumerate(("include.path", "includeIf.gitdir:/.path")):
            with self.subTest(key):
                checkout = self.w.repo(f"inc-{i}", remote=None)
                self.w.git("config", key, str(ext / ".git" / "config"), cwd=checkout)
                self.assert_refused_before_identity(checkout, "include")

    def test_registered_project_whose_metadata_moves_out_is_blocked_by_doctor(self):
        for i, breaks in enumerate((
                lambda g: (shutil.move(g, self.w.tmp / "moved.git"), os.symlink(self.w.tmp / "moved.git", g)),
                lambda g: (g / "config").write_text("[broken"))):
            with self.subTest(i):
                n = f"p-{i}"
                repo = self.w.repo(n, remote=f"https://github.com/synthetic/{n}.git", node_id=f"R_{i}")
                self.register(repo, n, check=True)
                breaks(repo / ".git")
                self.assertEqual(self.w.run("doctor", "--project", n).returncode, 1)
                shown = json.loads(self.w.run("projects", "show", n, check=True).stdout)
                self.assertEqual(shown["lifecycle"], "BLOCKED")

    def test_git_is_not_run_before_the_metadata_check(self):
        ext = self.external()
        checkout = self.w.root / "a"
        checkout.mkdir()
        os.symlink(ext / ".git", checkout / ".git")
        original = paths.git
        paths.git = lambda *a, **k: self.fail("git ran on external metadata")
        self.addCleanup(setattr, paths, "git", original)
        roots = paths.authorized_roots([str(self.w.root)], home=self.w.home, greenlight_home=self.w.ghome)
        with self.assertRaises(paths.PathError):
            paths.resolve_checkout(str(checkout), roots, greenlight_home=self.w.ghome, env=self.w.env())


class R3StateFilesStayInside(Base):
    COMMANDS = (["projects", "list"], ["projects", "show", "alpha"], ["doctor", "--project", "alpha"])

    def outside(self, name, content=b"external content\n"):
        d = self.w.tmp / "victim"
        d.mkdir(exist_ok=True)
        f = d / name
        f.write_bytes(content)
        f.chmod(0o644)
        return f

    def commands(self, repo):
        reg = ["register", "--repo", str(repo), "--name", "alpha"]
        return [reg, reg + ["--plan"], *self.COMMANDS]

    def assert_all_refuse_and_leave(self, repo, victim, link):
        def look():
            if victim is None:
                return sorted(os.listdir(self.w.tmp / "victim"))
            st = victim.stat()
            return victim.read_bytes(), st.st_mode, st.st_mtime_ns
        before, state = look(), os.readlink(link)
        for args in self.commands(repo):
            with self.subTest(args[:2]):
                self.refused(self.w.run(*args), link.name)
                self.assertEqual(look(), before)
                self.assertEqual(os.readlink(link), state)

    def test_symlinks_to_existing_files(self):
        repo = self.w.repo("a")
        for name in ("greenlight.db", "greenlight.db.init.lock", "greenlight.db-wal", "greenlight.db-shm"):
            with self.subTest(name):
                if not name.endswith(".db"):
                    self.register(repo, "alpha", check=True)
                link = self.w.ghome / name
                link.unlink(missing_ok=True)
                victim = self.outside(name)
                os.symlink(victim, link)
                self.assert_all_refuse_and_leave(repo, victim, link)
                for f in self.w.db_files() + [link]:
                    f.unlink(missing_ok=True)

    def test_symlink_to_a_real_database_in_a_repository(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        inside_repo = repo / "stolen.db"
        shutil.move(self.db, inside_repo)
        inside_repo.chmod(0o644)
        os.symlink(inside_repo, self.db)
        self.assert_all_refuse_and_leave(repo, inside_repo, self.db)

    def test_dangling_symlinks_are_refused_and_create_nothing(self):
        repo = self.w.repo("a")
        (self.w.tmp / "victim").mkdir()
        for name in ("greenlight.db", "greenlight.db.init.lock"):
            with self.subTest(name):
                if name != "greenlight.db":
                    self.register(repo, "alpha", check=True)
                link = self.w.ghome / name
                link.unlink(missing_ok=True)
                os.symlink(self.w.tmp / "victim" / "not-there", link)
                self.assert_all_refuse_and_leave(repo, None, link)
                for f in self.w.db_files() + [link]:
                    f.unlink(missing_ok=True)

    def test_config_symlink_existing_and_dangling(self):
        repo = self.w.repo("a")
        cfg = self.w.ghome / "config.json"
        victim = self.outside("config.json", cfg.read_bytes())
        for target in (victim, self.w.tmp / "victim" / "not-there"):
            with self.subTest(str(target)):
                cfg.unlink()
                os.symlink(target, cfg)
                for more in ([], ["--plan"]):
                    self.refused(self.register(repo, "alpha", *more), "config.json")
        self.assertEqual(self.w.db_files(), [])

    def test_non_regular_files(self):
        repo = self.w.repo("a")
        for name in ("greenlight.db", "greenlight.db.init.lock", "config.json"):
            for make in (os.mkfifo, os.mkdir):
                with self.subTest(name=name, kind=make.__name__):
                    path = self.w.ghome / name
                    path.unlink(missing_ok=True)
                    make(path)
                    self.refused(self.register(repo, "alpha"), name)
                    self.refused(self.register(repo, "alpha", "--plan"), name)
                    os.rmdir(path) if path.is_dir() else path.unlink()
                    self.w.configure()
                    for f in self.w.db_files():
                        f.unlink()

    def test_hard_link_to_an_external_file(self):
        repo = self.w.repo("a")
        victim = self.outside("greenlight.db", b"")
        os.link(victim, self.db)
        self.refused(self.register(repo, "alpha"), "greenlight.db")
        self.assertEqual((victim.read_bytes(), victim.stat().st_mode & 0o777), (b"", 0o644))

    def test_a_companion_being_deleted_is_not_a_hard_link(self):
        """st_nlink is 0 while SQLite's last user unlinks -wal: gone, not dangerous."""
        from greenlight_core import statefiles
        f = self.w.tmp / "greenlight.db-wal"
        f.write_bytes(b"")
        with open(f, "rb") as held:
            f.unlink()
            st = os.fstat(held.fileno())
            self.assertEqual(st.st_nlink, 0)
            statefiles._refuse(f, st)  # must not raise

    def test_dangling_greenlight_home_is_judged_by_its_target(self):
        repo = self.w.repo("a")
        link = self.w.tmp / "home-link"
        os.symlink(repo / "state", link)  # would land inside a repository
        p = self.w.run("projects", "list", GREENLIGHT_HOME=str(link))
        self.refused(p, "outside")
        self.assertFalse((repo / "state").exists())


class R4RecordsAreConsistent(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.w.repo("a")
        self.register(self.repo, "alpha", check=True)

    def sql(self, statement, *args):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            c.execute(statement, args)

    def tamper_json(self, change):
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            rec = json.loads(c.execute("SELECT record_json FROM projects").fetchone()[0])
            change(rec)
            self.assertEqual(VALIDATOR.errors("project", rec), [], "the tampered record must satisfy the contract")
            c.execute("UPDATE projects SET record_json = ?", (json.dumps(rec, sort_keys=True),))

    def assert_no_read_trusts_it(self):
        store = self.store()
        rec = self.candidate(self.repo, "alpha")
        for name, read in {
            "get": lambda: store.get("alpha"),
            "list": store.list,
            "find_conflicts": lambda: store.find_conflicts(rec),
            "register": lambda: store.register(rec),
            "set_lifecycle": lambda: store.set_lifecycle("alpha", "BLOCKED", ["x"]),
        }.items():
            with self.subTest(name), self.assertRaises(registry.InconsistentRecord):
                read()
        store.close()
        for args in (["projects", "list"], ["projects", "show", "alpha"], ["doctor", "--project", "alpha"],
                     ["register", "--repo", str(self.repo), "--name", "alpha"],
                     ["register", "--repo", str(self.repo), "--name", "alpha", "--plan"]):
            with self.subTest(args[:2]):
                p = self.w.run(*args)
                self.refused(p, "inconsistent")
                self.assertNotIn("READY", p.stdout)

    def test_contract_valid_ready_in_record_json_only(self):
        h = "sha256:" + "a" * 64

        def ready(r):
            r["lifecycle"] = "READY"
            r["config"].update(approved_hash=h, effective_config_hash=h)
            r["policy"]["policy_hash"] = h
            r["onboarding"]["state"] = "verified"
        self.tamper_json(ready)
        self.assert_no_read_trusts_it()

    def test_every_mirrored_field_in_record_json(self):
        changes = {
            "project_id": lambda r: r.update(project_id="prj_" + "0" * 26),
            "alias": lambda r: r.update(alias="other"),
            "node_id": lambda r: r["repo"].update(node_id="R_other"),
            "canonical_remote": lambda r: r["repo"].update(canonical_remote="github.com/synthetic/other"),
            "owner": lambda r: r["repo"].update(owner="someone"),
            "checkout_root": lambda r: r.update(checkout_root="/elsewhere"),
            "revision": lambda r: r.update(revision=7),
            "created_at": lambda r: r.update(created_at="2020-01-01T00:00:00Z"),
            "updated_at": lambda r: r.update(updated_at="2020-01-01T00:00:00Z"),
            "unmirrored capability": lambda r: r["policy"].update(capabilities=["pr-open"]),
        }
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            original = c.execute("SELECT record_json FROM projects").fetchone()[0]
        store = self.store()
        for name, change in changes.items():
            with self.subTest(name):
                self.tamper_json(change)
                for read in (lambda: store.get("alpha"), store.list):
                    with self.assertRaises(registry.InconsistentRecord):
                        read()
                self.sql("UPDATE projects SET record_json = ?", original)
        self.assertEqual(store.get("alpha")["alias"], "alpha")

    def test_every_relational_column(self):
        for col, value in {"alias": "other", "node_id": "R_other", "canonical_remote": "github.com/synthetic/other",
                           "checkout_root": "/elsewhere", "lifecycle": "BLOCKED", "revision": 7,
                           "created_at": "2020-01-01T00:00:00Z", "updated_at": "2020-01-01T00:00:00Z"}.items():
            with self.subTest(col):
                with contextlib.closing(sqlite3.connect(self.db)) as c:
                    old = c.execute(f"SELECT {col} FROM projects").fetchone()[0]
                self.sql(f"UPDATE projects SET {col} = ?", value)
                store = self.store()
                with self.assertRaises(registry.InconsistentRecord):
                    store.list()
                store.close()
                self.sql(f"UPDATE projects SET {col} = ?", old)

    def test_altered_columns_cannot_hide_a_project_from_deduplication(self):
        self.sql("UPDATE projects SET alias = 'x-1', node_id = 'R_x', canonical_remote = 'github.com/x/x', checkout_root = '/x'")
        for more in (["--plan"], []):
            self.refused(self.register(self.repo, "alpha", *more), "inconsistent")
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM projects").fetchone()[0], 1)

    def test_record_json_that_is_not_strict_json(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            good = c.execute("SELECT record_json FROM projects").fetchone()[0]
        for bad in ("{", "[]", "null", good[:-1] + ', "lifecycle": "REGISTERED"}',
                    good.replace('"task_timeout_s": 3600', '"budget": {"usd": NaN}, "task_timeout_s": 3600')):
            with self.subTest(bad[-60:]):
                self.sql("UPDATE projects SET record_json = ?", bad)
                self.refused(self.w.run("projects", "list"), "inconsistent")

    def test_ready_forged_in_every_copy_is_still_refused(self):
        """Columns, record and a new history revision all agree on READY (CHECK constraints switched off)."""
        h = "sha256:" + "a" * 64
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as c:
            c.execute("PRAGMA ignore_check_constraints = ON")
            rec = json.loads(c.execute("SELECT record_json FROM projects").fetchone()[0])
            rec.update(lifecycle="READY", revision=2)
            rec["config"].update(approved_hash=h, effective_config_hash=h)
            rec["policy"]["policy_hash"] = h
            rec["onboarding"]["state"] = "verified"
            self.assertEqual(VALIDATOR.errors("project", rec), [])
            text = json.dumps(rec, sort_keys=True)
            c.execute("UPDATE projects SET lifecycle = 'READY', revision = 2, record_json = ?", (text,))
            c.execute("INSERT INTO project_revisions VALUES (?, 2, ?, 'x', 'x', 'x')", (rec["project_id"], text))
        self.assert_no_read_trusts_it()

    def test_register_refuses_a_record_whose_owner_does_not_spell_its_remote(self):
        rec = self.candidate(self.repo_b(), "beta")
        rec["repo"]["owner"] = "someone-else"
        self.assertEqual(VALIDATOR.errors("project", rec), [])
        store = self.store()
        with self.assertRaises(registry.InconsistentRecord):
            store.register(rec)
        self.assertEqual([p["alias"] for p in store.list()], ["alpha"])

    def test_update_cannot_change_identity(self):
        store = self.store()
        before = store.get("alpha")
        for name, mutate in {
            "project_id": lambda r: r.update(project_id="prj_" + "0" * 26),
            "alias": lambda r: r.update(alias="other"),
            "repo.node_id": lambda r: r["repo"].update(node_id="R_other"),
            "repo.canonical_remote": lambda r: r["repo"].update(canonical_remote="github.com/synthetic/other", name="other"),
            "checkout_root": lambda r: r.update(checkout_root="/elsewhere"),
            "created_at": lambda r: r.update(created_at="2020-01-01T00:00:00Z"),
        }.items():
            with self.subTest(name):
                with self.assertRaises(registry.ImmutableField) as ctx:
                    store.update("alpha", mutate, "attempt")
                self.assertIn(name.split(".")[0], str(ctx.exception))
                self.assertEqual(store.get("alpha"), before)
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM project_revisions").fetchone()[0], 1)


class R5JsonModel(unittest.TestCase):
    NAN, INF = float("nan"), float("inf")

    def test_non_finite_numbers_in_contract_documents(self):
        for bad in (self.NAN, self.INF, -self.INF):
            with self.subTest(bad):
                ck = example("checkpoint")
                ck["usage"].update(cost_quality="estimated", cost_usd=bad, cost_source="price table")
                self.assertNotEqual(VALIDATOR.errors("checkpoint", ck), [])
                pr = example("project")
                pr["limits"]["budget"] = {"usd": bad}
                self.assertNotEqual(VALIDATOR.errors("project", pr), [])
                ev = example("event")
                ev.update(type="usage.observed", payload_schema="usage.observed/1", payload={"cost": bad})
                self.assertNotEqual(VALIDATOR.errors("event", ev), [])

    def test_values_outside_the_json_model_at_any_depth(self):
        for bad in ({1: "x"}, {None: 1}, {True: 1}, (1, 2), {1, 2}, b"bytes", object(), 1j, "\ud800", {"\ud800": 1}):
            with self.subTest(repr(bad)):
                pr = example("project")
                pr["limits"]["budget"] = {"deep": [{"er": bad}]}
                self.assertNotEqual(VALIDATOR.errors("project", pr), [])

    def test_cyclic_document_is_an_error_not_a_crash(self):
        pr = example("project")
        pr["limits"]["budget"] = {}
        pr["limits"]["budget"]["self"] = pr["limits"]["budget"]
        self.assertNotEqual(VALIDATOR.errors("project", pr), [])

    def test_plain_json_values_stay_valid(self):
        pr = example("project")
        pr["limits"]["budget"] = {"usd": 1.5, "n": 0, "on": True, "note": None, "tags": ["é", "\U0001F600"], "o": {}}
        self.assertEqual(VALIDATOR.errors("project", pr), [])

    def test_strict_serialization_and_parsing(self):
        from greenlight_core import strictjson
        for bad in (self.NAN, self.INF, {"a": [self.NAN]}, {1: 2}, (1,)):
            with self.subTest(repr(bad)), self.assertRaises(ValueError):
                strictjson.dumps(bad)
        for text in ("NaN", "Infinity", "-Infinity", '{"a": NaN}', "1e999", '{"a": 1, "a": 2}', "[" * 100000, "{", "9" * 5000):
            with self.subTest(text[:20]), self.assertRaises(ValueError):
                strictjson.loads(text)
        self.assertEqual(strictjson.loads(strictjson.dumps({"b": 1, "a": [1.5, None]})), {"a": [1.5, None], "b": 1})

    def test_the_core_never_serializes_with_the_permissive_default(self):
        for f in sorted((ROOT / "core" / "greenlight_core").glob("*.py")):
            if f.name != "strictjson.py":
                self.assertNotRegex(f.read_text(), r"\bjson\.(dumps?|loads?)\(", f.name)


class R5RegexAllowlist(unittest.TestCase):
    def compile(self, pattern):
        return schema.Validator({"t": {"$schema": schema.DRAFT, "type": "string", "pattern": pattern}})

    def test_every_escape_is_refused_unless_allowlisted(self):
        allowed = set("dDwWsS") | set("tnrfv") | set("^$\\.*+?()[]{}|/")
        for code in range(0x20, 0x7F):
            ch = chr(code)
            with self.subTest(ch):
                if ch in allowed:
                    self.compile("a\\" + ch)
                else:
                    with self.assertRaises(schema.UnsupportedKeyword):
                        self.compile("a\\" + ch)

    def test_python_only_forms(self):
        for p in [r"\a", r"\U0001F600", r"\N{DIGIT ONE}", r"[\a]", r"[\U00000041]", r"[\N{DIGIT ONE}]", r"[\b]", r"\x41",
                  r"\u0041", r"\0", r"\e", r"\cA", "a{,3}", "a{", "a}", "]", "a{3,2}", "a**", "a{2}{3}", "*a", "(*a)", "^*",
                  "a|*", "[]", "[^]", "[]a]", "[z-a]", "[a-c-e]", "[a", "(a", "a)", "é", "\U0001F600", "a\n", "a\\"]:
            with self.subTest(p), self.assertRaises(schema.UnsupportedKeyword):
                self.compile(p)

    def test_supported_forms_keep_their_meaning(self):
        for pattern, yes, no in [
            (r"^[\w.-]+$", ["a.b-c_1"], ["a b", "é"]), (r"^[-a]+$", ["-a"], ["b"]), (r"^[a\-z]$", ["-", "z"], ["b"]),
            (r"^[&&~~||]$", ["&", "~", "|"], ["a"]), (r"^[[a]$", ["[", "a"], ["b"]), (r"^[\]\\]$", ["]", "\\"], ["a"]),
            (r"^a{2,3}$", ["aa", "aaa"], ["a", "aaaa"]), (r"^a{2,}?$", ["aa", "aaaa"], ["a"]), (r"^(a|bc)*$", ["", "abca"], ["b"]),
            (r"^\t\/\.$", ["\t/."], ["t/."]), (r"^ #$", [" #"], ["#"]), (r"^[^a-c]$", ["d", "\n"], ["b"]),
        ]:
            v = self.compile(pattern)
            for s in yes:
                self.assertEqual(v.errors("t", s), [], (pattern, s))
            for s in no:
                self.assertNotEqual(v.errors("t", s), [], (pattern, s))


class R5Config(Base):
    def test_schema_version_and_strict_config(self):
        repo = self.w.repo("a")
        cfg = self.w.ghome / "config.json"
        roots = json.dumps([str(self.w.root)])
        for text in ('{"schema_version": true, "authorized_roots": %s}', '{"schema_version": 1.0, "authorized_roots": %s}',
                     '{"schema_version": "1", "authorized_roots": %s}',
                     '{"schema_version": 2, "schema_version": 1, "authorized_roots": %s}'):
            with self.subTest(text):
                cfg.write_text(text % roots)
                for more in (["--plan"], []):
                    p = self.register(repo, "alpha", *more)
                    self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                    self.assertIn("config.json", p.stderr)
        cfg.write_text('{"schema_version": 1, "authorized_roots": ["/tmp/\\u0000x"]}')
        self.refused(self.register(repo, "alpha"))
        self.assertEqual(self.w.db_files(), [])


if __name__ == "__main__":
    unittest.main()
