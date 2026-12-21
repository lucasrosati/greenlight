"""bin/greenlight register/list/show/doctor end to end (AC1–AC8, AC10).

Every test runs the real CLI in a fresh world: temporary HOME and GREENLIGHT_HOME, synthetic
repositories inside an authorized root, the fail-closed gh shim, no network."""
import contextlib
import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import unittest

from greenlight_core import schema
from support import CLI, ROOT, World

SECRET = "ghp_SYNTHETICsecret0123456789"
VALIDATOR = schema.Validator.from_dir(ROOT / "schemas" / "v1")


def rows(world):
    db = world.ghome / "greenlight.db"
    with contextlib.closing(sqlite3.connect(db)) as c:
        return [json.loads(r[0]) for r in c.execute("SELECT record_json FROM projects ORDER BY alias")]


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.w.configure()

    def register(self, repo, name, *more, **kw):
        return self.w.run("register", "--repo", str(repo), "--name", name, *more, **kw)


class Environment(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def test_no_config_means_no_authorized_root(self):
        repo = self.w.repo("a")
        p = self.w.run("register", "--repo", str(repo), "--name", "alpha")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("authorized_roots", p.stderr)
        self.assertFalse((self.w.ghome / "greenlight.db").exists())

    def test_python_too_old_is_refused(self):
        p = subprocess.run([str(CLI), "projects", "list"], capture_output=True, text=True,
                           env=self.w.env(GREENLIGHT_PYTHON="/usr/bin/false"))
        self.assertEqual(p.returncode, 2)
        self.assertIn("Python", p.stderr)

    def test_greenlight_home_inside_a_repository_is_refused(self):
        repo = self.w.repo("a")
        inside = repo / ".state"
        self.w.ghome = inside
        self.w.configure()
        p = self.w.run("projects", "list")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("outside", p.stderr)

    def test_usage(self):
        self.assertEqual(self.w.run().returncode, 2)
        self.assertEqual(self.w.run("nope").returncode, 2)
        self.assertEqual(self.w.run("--version", check=True).stdout.strip().split()[0], "greenlight")


class Plan(Base):
    def test_plan_writes_nothing_when_no_database_exists(self):
        repo = self.w.repo("a")
        p = self.register(repo, "alpha", "--plan", "--json", check=True)
        plan = json.loads(p.stdout)
        self.assertEqual(plan["action"], "create")
        self.assertEqual(VALIDATOR.errors("project", plan["record"]), [])
        self.assertEqual(plan["record"]["lifecycle"], "DISCOVERED")
        self.assertEqual(self.w.db_files(), [])

    def test_plan_leaves_an_existing_database_byte_identical(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        before = self.w.snapshot()
        b = self.w.repo("b", remote="https://github.com/synthetic/fixture-b.git", node_id="R_synthB")
        self.register(b, "beta", "--plan", check=True)
        self.assertEqual(self.w.snapshot(), before)

    def test_plan_reports_a_conflict_without_writing(self):
        a = self.w.repo("a")
        self.register(a, "alpha", check=True)
        before = self.w.snapshot()
        p = self.register(a, "alpha-two", "--plan", "--json")
        self.assertEqual(p.returncode, 1)
        out = json.loads(p.stdout)
        self.assertEqual(out["action"], "refuse")
        self.assertTrue(any("already registered" in r for r in out["reasons"]), out)
        self.assertEqual(self.w.snapshot(), before)

    def test_plan_of_an_identical_registration_is_unchanged(self):
        a = self.w.repo("a")
        pid = json.loads(self.register(a, "alpha", "--json", check=True).stdout)["project_id"]
        out = json.loads(self.register(a, "alpha", "--plan", "--json", check=True).stdout)
        self.assertEqual((out["action"], out["record"]["project_id"]), ("unchanged", pid))


class Register(Base):
    def test_registers_a_valid_registered_record(self):
        repo = self.w.repo("a")
        p = self.register(repo, "alpha", "--json", check=True)
        out = json.loads(p.stdout)
        self.assertEqual(out["action"], "created")
        [rec] = rows(self.w)
        self.assertEqual(VALIDATOR.errors("project", rec), [])
        self.assertEqual(rec["lifecycle"], "REGISTERED")
        self.assertEqual(rec["repo"]["canonical_remote"], "github.com/synthetic/fixture-a")
        self.assertEqual(rec["repo"]["node_id"], "R_synthA")
        self.assertEqual(rec["checkout_root"], str(repo.resolve()))
        self.assertEqual(rec["merge"]["mode"], "human-only")
        self.assertRegex(rec["project_id"], r"^prj_[0-9a-hjkmnp-tv-z]{26}$")

    def test_reregistering_the_same_project_is_a_no_op(self):
        repo = self.w.repo("a")
        first = json.loads(self.register(repo, "alpha", "--json", check=True).stdout)
        before = rows(self.w)
        again = json.loads(self.register(repo, "alpha", "--json", check=True).stdout)
        self.assertEqual(again["action"], "unchanged")
        self.assertEqual(again["project_id"], first["project_id"])
        self.assertEqual(rows(self.w), before)

    def test_equivalent_remote_spelling_is_the_same_project(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        self.w.git("remote", "set-url", "origin", "git@github.com:Synthetic/fixture-a.git", cwd=repo)
        again = json.loads(self.register(repo, "alpha", "--json", check=True).stdout)
        self.assertEqual(again["action"], "unchanged")

    def test_provisional_project_without_remote(self):
        repo = self.w.repo("local-only", remote=None)
        self.register(repo, "drafty", check=True)
        [rec] = rows(self.w)
        self.assertTrue(rec["repo"]["provisional"])
        self.assertEqual(rec["repo"]["canonical_remote"], "local/drafty")
        self.assertIsNone(rec["repo"]["node_id"])

    def test_db_is_private_and_in_wal_mode(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        db = self.w.ghome / "greenlight.db"
        self.assertEqual(stat.S_IMODE(db.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.w.ghome.stat().st_mode), 0o700)
        with contextlib.closing(sqlite3.connect(db)) as c:
            self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_unknown_node_id_fails_closed(self):
        repo = self.w.repo("a", node_id=None)
        p = self.register(repo, "alpha")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("node_id", p.stderr)
        self.assertFalse((self.w.ghome / "greenlight.db").exists())

    def test_invalid_alias(self):
        p = self.register(self.w.repo("a"), "Bad_Alias")
        self.assertEqual(p.returncode, 2)

    def test_gh_shim_was_never_asked_anything_else(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        self.assertFalse(self.w.refused.exists())


class Conflicts(Base):
    """AC4: one repository, one project; mismatches are refused with a reason."""

    def setUp(self):
        super().setUp()
        self.a = self.w.repo("a")
        self.register(self.a, "alpha", check=True)

    def refused(self, p, words):
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        for word in words:
            self.assertIn(word, p.stderr)
        self.assertEqual(len(rows(self.w)), 1)

    def test_alias_taken(self):
        b = self.w.repo("b", remote="https://github.com/synthetic/fixture-b.git", node_id="R_synthB")
        self.refused(self.register(b, "alpha"), ["alias"])

    def test_same_repository_under_another_alias(self):
        self.refused(self.register(self.a, "alpha-two"), ["already registered"])

    def test_same_repository_from_another_checkout(self):
        clone = self.w.repo("a-clone")  # same remote and node id, different path
        self.refused(self.register(clone, "alpha"), ["checkout"])

    def test_same_remote_with_a_different_identity(self):
        self.w.node_ids["synthetic/fixture-a"] = "R_recreated"
        clone = self.w.root / "a2"
        clone.mkdir()
        self.w.git("init", "-q", str(clone))
        self.w.git("remote", "add", "origin", "https://github.com/synthetic/fixture-a.git", cwd=clone)
        self.refused(self.register(clone, "alpha-new"), ["identity"])

    def test_same_path_with_a_different_identity(self):
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/other.git", cwd=self.a)
        self.w.node_ids["synthetic/other"] = "R_other"
        self.refused(self.register(self.a, "alpha"), ["identity"])

    def test_same_identity_after_a_rename_is_refused_not_silently_updated(self):
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/renamed.git", cwd=self.a)
        self.w.node_ids["synthetic/renamed"] = "R_synthA"
        self.refused(self.register(self.a, "alpha"), ["remote"])


class Concurrency(Base):
    """AC3: registrations racing on one database leave exactly one project."""

    def race(self, argvs):
        procs = [subprocess.Popen([str(CLI), *a], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=self.w.env()) for a in argvs]
        return [(p.wait(timeout=60), *p.communicate()) for p in procs]

    def test_same_registration_raced(self):
        repo = self.w.repo("a")
        results = self.race([["register", "--repo", str(repo), "--name", "alpha", "--json"]] * 8)
        self.assertTrue(all(rc == 0 for rc, _, _ in results), results)
        actions = sorted(json.loads(out)["action"] for _, out, _ in results)
        self.assertEqual(actions.count("created"), 1, actions)
        self.assertEqual(len(rows(self.w)), 1)

    def test_same_repository_raced_under_different_aliases(self):
        repo = self.w.repo("a")
        results = self.race([["register", "--repo", str(repo), "--name", f"alias-{i}"] for i in range(8)])
        self.assertEqual(sum(rc == 0 for rc, _, _ in results), 1, results)
        self.assertTrue(all(rc in (0, 1) for rc, _, _ in results), results)
        self.assertEqual(len(rows(self.w)), 1)
        with contextlib.closing(sqlite3.connect(self.w.ghome / "greenlight.db")) as c:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(c.execute("SELECT count(*) FROM project_revisions").fetchone()[0], 1)


class Credentials(Base):
    """AC6: a token in a remote URL is never stored, printed or logged."""

    def test_token_in_remote_never_persisted_or_printed(self):
        repo = self.w.repo("a", remote=f"https://x-access-token:{SECRET}@github.com/synthetic/fixture-a.git")
        outs = []
        for args in (["register", "--repo", str(repo), "--name", "alpha", "--plan", "--json"],
                     ["register", "--repo", str(repo), "--name", "alpha", "--json"],
                     ["projects", "list", "--json"], ["projects", "show", "alpha", "--json"],
                     ["doctor", "--project", "alpha", "--json"]):
            p = self.w.run(*args, check=True)
            outs.append(p.stdout + p.stderr)
        for o in outs:
            self.assertNotIn(SECRET, o)
        for f in self.w.ghome.rglob("*"):
            if f.is_file():
                self.assertNotIn(SECRET.encode(), f.read_bytes(), f.name)
        self.assertEqual(rows(self.w)[0]["repo"]["canonical_remote"], "github.com/synthetic/fixture-a")

    def test_token_in_a_refused_remote_is_not_echoed(self):
        repo = self.w.repo("a", remote=f"https://u:{SECRET}@gitlab.com/o/r.git", node_id=None)
        p = self.register(repo, "alpha")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn(SECRET, p.stdout + p.stderr)


class Lifecycle(Base):
    """AC7: never READY; doctor blocks on drift."""

    def test_no_command_reaches_ready(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        for args in (["projects", "ready", "alpha"], ["register", "--ready"], ["projects", "set", "alpha", "READY"]):
            self.assertNotEqual(self.w.run(*args).returncode, 0)
        self.assertEqual(rows(self.w)[0]["lifecycle"], "REGISTERED")

    def test_store_refuses_ready(self):
        from greenlight_core import registry
        self.register(self.w.repo("a"), "alpha", check=True)
        store = registry.Store(self.w.ghome / "greenlight.db", VALIDATOR)
        self.addCleanup(store.close)
        with self.assertRaises(registry.LifecycleError):
            store.set_lifecycle("alpha", "READY", reasons=[])
        with self.assertRaises(sqlite3.IntegrityError):  # and the database itself forbids it
            store.db.execute("UPDATE projects SET lifecycle = 'READY'")

    def test_doctor_ok(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        out = json.loads(self.w.run("doctor", "--project", "alpha", "--json", check=True).stdout)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(rows(self.w)[0]["lifecycle"], "REGISTERED")

    def test_doctor_blocks_on_remote_drift(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/elsewhere.git", cwd=repo)
        self.w.node_ids["synthetic/elsewhere"] = "R_else"
        p = self.w.run("doctor", "--project", "alpha", "--json")
        self.assertEqual(p.returncode, 1)
        rec = rows(self.w)[0]
        self.assertEqual(rec["lifecycle"], "BLOCKED")
        self.assertTrue(rec["blocked_reasons"])
        self.assertEqual(VALIDATOR.errors("project", rec), [])

    def test_doctor_blocks_when_checkout_disappears(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        repo.rename(self.w.root / "moved")
        p = self.w.run("doctor", "--project", "alpha")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(rows(self.w)[0]["lifecycle"], "BLOCKED")

    def test_blocked_stays_blocked_even_when_checks_pass_again(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/elsewhere.git", cwd=repo)
        self.w.node_ids["synthetic/elsewhere"] = "R_else"
        self.w.run("doctor", "--project", "alpha")
        self.w.git("remote", "set-url", "origin", "https://github.com/synthetic/fixture-a.git", cwd=repo)
        p = self.w.run("doctor", "--project", "alpha", "--json")
        self.assertEqual(rows(self.w)[0]["lifecycle"], "BLOCKED")
        self.assertIn("explicit", p.stdout + p.stderr)

    def test_revisions_are_appended(self):
        repo = self.w.repo("a")
        self.register(repo, "alpha", check=True)
        self.w.run("doctor", "--project", "alpha", check=True)
        with contextlib.closing(sqlite3.connect(self.w.ghome / "greenlight.db")) as c:
            revs = [r[0] for r in c.execute("SELECT revision FROM project_revisions ORDER BY revision")]
        self.assertEqual(revs, [1, 2])
        self.assertEqual(rows(self.w)[0]["revision"], 2)


class Isolation(Base):
    """AC8: projects are addressed only by alias or project_id; nothing leaks between them."""

    def test_two_projects_stay_apart(self):
        a = self.w.repo("a")
        b = self.w.repo("b", remote="https://github.com/synthetic/fixture-b.git", node_id="R_synthB")
        pa = json.loads(self.register(a, "alpha", "--json", check=True).stdout)["project_id"]
        pb = json.loads(self.register(b, "beta", "--json", check=True).stdout)["project_id"]
        self.assertNotEqual(pa, pb)
        listed = json.loads(self.w.run("projects", "list", "--json", check=True).stdout)
        self.assertEqual(sorted(p["alias"] for p in listed), ["alpha", "beta"])
        show_a = json.loads(self.w.run("projects", "show", pa, "--json", check=True).stdout)
        self.assertEqual(show_a["alias"], "alpha")
        self.assertEqual(show_a["repo"]["canonical_remote"], "github.com/synthetic/fixture-a")
        self.assertEqual(json.loads(self.w.run("projects", "show", "beta", "--json", check=True).stdout)["project_id"], pb)

    def test_unknown_or_ambiguous_reference(self):
        self.register(self.w.repo("a"), "alpha", check=True)
        for ref in ("gamma", "github.com/synthetic/fixture-a", "fixture-a", "1", str(self.w.root / "a")):
            with self.subTest(ref):
                self.assertEqual(self.w.run("projects", "show", ref).returncode, 1)

    def test_list_empty_without_database_does_not_create_it(self):
        p = self.w.run("projects", "list", "--json", check=True)
        self.assertEqual(json.loads(p.stdout), [])
        self.assertEqual(self.w.db_files(), [])


class NoAutoRegistration(Base):
    def test_existing_repositories_are_not_registered_implicitly(self):
        self.w.repo("a")
        self.w.repo("b", remote="https://github.com/synthetic/fixture-b.git", node_id="R_synthB")
        self.w.run("projects", "list", check=True)
        self.w.run("doctor", "--project", "a")
        self.assertEqual(self.w.db_files(), [])



class InterleavedTransactions(unittest.TestCase):
    """AC3, deterministic: two connections are forced to read the Registry at the same time; the
    transaction design must still let exactly one of them create the project."""

    def test_two_writers_that_read_together_cannot_both_create(self):
        import threading
        from greenlight_core import identity, paths, registry

        w = World()
        self.addCleanup(w.close)
        w.configure()
        repo = w.repo("a")
        env = w.env()
        roots = paths.authorized_roots([str(w.root)], home=w.home, greenlight_home=w.ghome)
        recs = [identity.candidate(str(repo), "alpha", roots, w.ghome, env, env["GH_BIN"], lifecycle="REGISTERED")
                for _ in range(2)]
        self.assertNotEqual(recs[0]["project_id"], recs[1]["project_id"])
        registry.Store(w.ghome / "greenlight.db", VALIDATOR).close()  # schema in place

        barrier = threading.Barrier(2, timeout=2)
        original = registry.find_conflicts

        def read_then_wait(conn, validator, rec):
            decision = original(conn, validator, rec)
            try:
                barrier.wait()  # both readers meet here unless the design serializes them
            except threading.BrokenBarrierError:
                pass
            return decision

        registry.find_conflicts = read_then_wait
        self.addCleanup(setattr, registry, "find_conflicts", original)
        results = [None, None]

        def writer(i):
            store = registry.Store(w.ghome / "greenlight.db", VALIDATOR)
            try:
                results[i] = store.register(recs[i])[0]
            except Exception as e:  # noqa: BLE001 — any exception is a failure of the design
                results[i] = f"{type(e).__name__}: {e}"
            finally:
                store.close()

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(sorted(results), ["created", "unchanged"], results)
        self.assertEqual(len(rows(w)), 1)

    def test_database_keys_refuse_duplicates_even_without_the_application_check(self):
        from greenlight_core import registry

        w = World()
        self.addCleanup(w.close)
        w.configure()
        w.run("register", "--repo", str(w.repo("a")), "--name", "alpha", check=True)
        store = registry.Store(w.ghome / "greenlight.db", VALIDATOR)
        self.addCleanup(store.close)
        [rec] = rows(w)
        base = (rec["project_id"], rec["alias"], rec["repo"]["node_id"], rec["repo"]["canonical_remote"],
                rec["checkout_root"])
        for col, value in enumerate(base):
            with self.subTest(column=["project_id", "alias", "node_id", "canonical_remote", "checkout_root"][col]):
                row = [f"x-{i}" for i in range(5)]
                row[col] = value  # only this key collides with the registered project
                with self.assertRaises(sqlite3.IntegrityError):
                    store.db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?, 'REGISTERED', 1, '{}', 't', 't')", row)
        with self.assertRaises(sqlite3.IntegrityError):  # history is append-only
            store.db.execute("UPDATE project_revisions SET reason = 'x'")
        with self.assertRaises(sqlite3.IntegrityError):  # projects are never deleted
            store.db.execute("DELETE FROM projects")


class HostileEnvironment(Base):
    """Review findings: the caller's environment and the candidate repository's own config are untrusted."""

    def test_git_dir_and_work_tree_from_the_caller_are_ignored(self):
        a = self.w.repo("a")
        other = self.w.repo("other", remote="https://github.com/synthetic/other.git", node_id="R_other")
        p = self.register(a, "alpha", "--json", GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other),
                          GIT_COMMON_DIR=str(other / ".git"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(rows(self.w)[0]["repo"]["canonical_remote"], "github.com/synthetic/fixture-a")

    def test_git_dir_cannot_make_a_plain_directory_look_like_a_repository(self):
        plain = self.w.root / "plain"
        plain.mkdir()
        other = self.w.repo("other", remote="https://github.com/synthetic/other.git", node_id="R_other")
        p = self.register(plain, "plain", GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(plain))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("not a git repository", p.stderr)

    def test_git_trace_never_receives_the_token(self):
        repo = self.w.repo("a", remote=f"https://{SECRET}@github.com/synthetic/fixture-a.git")
        traces = self.w.tmp / "traces"
        traces.mkdir()
        with open(self.w.home / ".gitconfig", "a") as f:  # trace targets from the user's config, too
            # configParams makes Trace2 record config values: remote.origin.url carries the token
            f.write(f"[trace2]\n\teventTarget = {traces / 'cfg-event'}\n\tnormalTarget = {traces / 'cfg-normal'}\n"
                    f"\tperfTarget = {traces / 'cfg-perf'}\n\tconfigParams = remote.*.url\n")
        env = {k: str(traces / k) for k in ("GIT_TRACE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF",
                                             "GIT_TRACE_PACKET", "GIT_TRACE_CURL")}
        env["GIT_TRACE2_CONFIG_PARAMS"] = "remote.*.url"
        for args in (["--plan"], [], ["--json"]):
            self.register(repo, "alpha", *args, check=True, **env)
        self.w.run("doctor", "--project", "alpha", check=True, **env)
        leaked = [f.name for f in traces.iterdir() if SECRET.encode() in f.read_bytes()]
        self.assertEqual(leaked, [], f"token written to trace files: {leaked}")

    def test_identity_lookup_is_pinned_to_github_com(self):
        repo = self.w.repo("a")
        p = self.register(repo, "alpha", GH_HOST="ghe.example.invalid")
        self.assertEqual(p.returncode, 0, p.stderr)  # the shim answers only --hostname github.com
        self.assertFalse(self.w.refused.exists())

    def test_alias_with_a_trailing_newline_is_a_usage_error(self):
        p = self.register(self.w.repo("a"), "alpha\n")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)

    def test_unreadable_remote_config_fails_closed_not_provisional(self):
        repo = self.w.repo("a")
        self.w.git("config", "remote.origin.mirror", "not-a-bool", cwd=repo)
        self.w.git("config", "--unset", "remote.origin.url", cwd=repo)
        p = self.register(repo, "alpha")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.w.db_files(), [])

    def test_plan_writes_no_bytecode_on_a_cold_checkout(self):
        import shutil
        cold = self.w.tmp / "cold"
        for d in ("bin", "core", "schemas"):
            shutil.copytree(ROOT / d, cold / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        before = sorted(str(p.relative_to(cold)) for p in cold.rglob("*"))
        repo = self.w.repo("a")
        p = subprocess.run([str(cold / "bin" / "greenlight"), "register", "--repo", str(repo), "--name", "alpha",
                            "--plan"], capture_output=True, text=True, env=self.w.env(), timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        after = sorted(str(p.relative_to(cold)) for p in cold.rglob("*"))
        self.assertEqual(after, before)
        self.assertEqual(self.w.db_files(), [])


class CheckoutSwappedDuringRegistration(unittest.TestCase):
    """Review finding (TOCTOU): the checkout replaced by a symlink after authorization is refused."""

    def test_swap_for_another_directory_at_the_same_path(self):
        """Same realpath, inside the root, different directory: only the inode check can see it."""
        from greenlight_core import gitio, identity, paths

        w = World()
        self.addCleanup(w.close)
        repo = w.repo("a")
        impostor = w.repo("impostor", remote="https://github.com/synthetic/impostor.git", node_id="R_imp")
        env = w.env()
        roots = paths.authorized_roots([str(w.root)], home=w.home, greenlight_home=w.ghome)
        original = gitio.origin_url

        def swap_then_read(cwd, e):
            repo.rename(w.root / "a-moved")
            impostor.rename(repo)  # a different repository now sits at the authorized path
            return original(cwd, e)

        gitio.origin_url = swap_then_read
        self.addCleanup(setattr, gitio, "origin_url", original)
        with self.assertRaises(paths.PathError):
            identity.candidate(str(repo), "alpha", roots, w.ghome, env, env["GH_BIN"], lifecycle="REGISTERED")

    def test_swap_between_authorization_and_identity(self):
        from greenlight_core import gitio, identity, paths

        w = World()
        self.addCleanup(w.close)
        repo = w.repo("a")
        outside = w.tmp / "outside"
        outside.mkdir()
        w.git("init", "-q", str(outside))
        w.git("remote", "add", "origin", "https://github.com/synthetic/outside.git", cwd=outside)
        w.node_ids["synthetic/outside"] = "R_outside"
        env = w.env()
        roots = paths.authorized_roots([str(w.root)], home=w.home, greenlight_home=w.ghome)
        original = gitio.origin_url

        def swap_then_read(cwd, e):
            moved = w.root / "a-moved"
            repo.rename(moved)
            os.symlink(outside, repo)  # same path now points outside the root
            return original(cwd, e)

        gitio.origin_url = swap_then_read
        self.addCleanup(setattr, gitio, "origin_url", original)
        with self.assertRaises(paths.PathError):
            identity.candidate(str(repo), "alpha", roots, w.ghome, env, env["GH_BIN"], lifecycle="REGISTERED")


class CheckoutVanishes(unittest.TestCase):
    def test_checkout_removed_during_registration_is_a_refusal(self):
        import shutil
        from greenlight_core import gitio, identity, paths

        w = World()
        self.addCleanup(w.close)
        repo = w.repo("a")
        env = w.env()
        roots = paths.authorized_roots([str(w.root)], home=w.home, greenlight_home=w.ghome)
        original = gitio.origin_url

        def read_then_vanish(cwd, e):
            url = original(cwd, e)
            shutil.rmtree(repo)
            return url

        gitio.origin_url = read_then_vanish
        self.addCleanup(setattr, gitio, "origin_url", original)
        with self.assertRaises(paths.PathError):
            identity.candidate(str(repo), "alpha", roots, w.ghome, env, env["GH_BIN"], lifecycle="REGISTERED")


class StatRefusal(unittest.TestCase):
    def test_stat_of_a_vanished_checkout_is_a_path_error(self):
        from greenlight_core import identity, paths
        with self.assertRaises(paths.PathError):
            identity._stat("/nonexistent/greenlight/checkout")


class OriginLookupFailsClosed(unittest.TestCase):
    """Review finding: a git failure while reading remote.origin is an error, never "no remote"."""

    def test_config_error_is_not_absence(self):
        from greenlight_core import gitio
        original = gitio.run
        gitio.run = lambda args, cwd, env, timeout=20: (128, "")  # git config could not read the config
        self.addCleanup(setattr, gitio, "run", original)
        with self.assertRaises(gitio.GitError):
            gitio.origin_url("/nonexistent", {})

    def test_no_origin_keys_is_absence(self):
        from greenlight_core import gitio
        original = gitio.run
        gitio.run = lambda args, cwd, env, timeout=20: (1, "")
        self.addCleanup(setattr, gitio, "run", original)
        self.assertIsNone(gitio.origin_url("/nonexistent", {}))


if __name__ == "__main__":
    unittest.main()
