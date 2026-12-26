"""The rules of ADR-0007 against synthetic evidence: a real Greenlight project, throwaway keys, two local repositories.

approval_model.py is not part of Greenlight; these cases are what B1 has to answer in the same way. There is no real key,
approver, branch or GitHub here, and at the end of every case the project is as unapproved as before.
"""
import copy
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock

import approval_model as model
from greenlight_core import approvals, strictjson
from support import ROOT
from test_integrity import VALIDATOR
from test_onboarding import APPLY, HALFWAY, Base, Faults, forked

SPEC = {"version": 1, "revision": 7}
SPEC_TEXT = (ROOT / "docs/spec/v1.md").read_text(encoding="utf-8")
ALICE, BOB, WORKER = 1001, 1002, 9001  # GitHub user ids, all made up
PROTECTED = {"rules": ["pull_request", "non_fast_forward", "deletion"], "bypass": []}
LEDGER = "R_synthetic_approvals"
BASE = {"rules": ["non_fast_forward", "deletion"], "bypass": []}
_model_answer = model.answer


def _same_answer(*given, **kw):
    """What the model says, only if the core says the same for the same reason (B1). Every case of this module asks through here."""
    said = _model_answer(*given, **kw)
    core = approvals.project(*given, **kw, env=dict(os.environ), tmp=tempfile.gettempdir())
    assert core == said or core[0] == said[0] == "unusable" and core[1].startswith("git ") and said[1].startswith("git "), f"the core says {core}, the model {said}"
    _same_answer.count += 1
    return said


_same_answer.count = 0


def setUpModule():
    model.answer = _same_answer  # also for the runs of the model
    unittest.addModuleCleanup(setattr, model, "answer", _model_answer)


class Case(Base):
    keys = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        p = subprocess.run(["ssh-keygen", "-Y", "find-principals", "-s", "/nonexistent", "-f", "/nonexistent"], capture_output=True, text=True)
        assert "illegal option" not in p.stderr + p.stdout and "unknown option" not in p.stderr + p.stdout, "these tests need an OpenSSH that signs files (8.2 or later)"
        cls.keys = pathlib.Path(tempfile.mkdtemp(prefix="greenlight-core-"))
        cls.addClassCleanup(shutil.rmtree, cls.keys)
        for who in (ALICE, BOB, WORKER):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", cls.keys / str(who)], check=True)

    ready = None  # (what the setup leaves in the test, copy of its files): made once for each module, put back at the same path for every test

    def setUp(self):
        super().setUp()
        self.known = {}
        self.allowed = {who: [" ".join((self.keys / f"{who}.pub").read_text().split()[:2])] for who in (ALICE, BOB)}
        self.approvals = self.w.tmp / "approvals"  # what a clone of the approvals repository would be
        if Case.ready is None:
            self.h = self.hash()
            self.do(h=self.h)
            self.assertTrue(self.verified())
            self.commit("bootstrap")
            self.approvals.mkdir()
            self.w.git("init", "-q", str(self.approvals))
            (self.approvals / "README").write_text("synthetic\n")
            self.start = self.commit("start", self.approvals)
            saved = tempfile.mkdtemp(prefix="greenlight-core-")
            unittest.addModuleCleanup(shutil.rmtree, saved)
            unittest.addModuleCleanup(setattr, Case, "ready", None)  # the next module has another world
            shutil.copytree(self.w.tmp, saved, symlinks=True, dirs_exist_ok=True)
            Case.ready = self.h, self.start, saved
        else:
            self.h, self.start, saved = Case.ready
            shutil.rmtree(self.w.tmp)
            shutil.copytree(saved, self.w.tmp, symlinks=True)
        self.host = model.Host(self.allowed, {}, SPEC, SPEC, True)

    # ---------------------------------------------------------------- the two repositories
    def commit(self, message, repo=None):
        repo = repo or self.repo
        self.w.git("add", "-A", ".", cwd=repo)
        self.w.git("commit", "-q", "--allow-empty", "-m", message, cwd=repo)
        return self.head(repo)

    def head(self, repo=None):
        return self.w.git("rev-parse", "HEAD", cwd=repo or self.repo)

    def facts(self):
        """The project, as Greenlight prints it today. Asked once for each state of the Registry."""
        state = tuple(p.read_bytes() for p in self.w.db_files())
        if state not in self.known:
            self.known[state] = json.dumps([self.record(), json.loads(self.w.run("config", "history", "--project", "alpha", check=True).stdout), self.status()])
        return json.loads(self.known[state])

    def draft(self, sequence=1, previous=None, approver=ALICE, **changes):
        out = model.draft(*self.facts(), self.head(), SPEC, LEDGER, sequence, previous, approver, "2026-12-23T12:00:00Z")
        return {**out, **changes}

    def revocation(self, sequence, previous, approver=ALICE):
        return {"kind": "project-revocation", "format": 1, "ledger": LEDGER, "project_id": self.a, "sequence": sequence, "previous": previous, "approver": approver,
                "signed_at": "2026-12-23T13:00:00Z", "reason": "synthetic"}

    def sign(self, data, key=ALICE, namespace=model.NAMESPACE):
        return subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", self.keys / str(key), "-n", namespace], input=data, capture_output=True, check=True).stdout

    def empty(self, commit=None):
        self.w.git("reset", "-q", "--hard", commit or self.start, cwd=self.approvals)

    def publish(self, record, key=None, data=None, signature=None, name=None, project=None):
        """What merging one entry leaves on the branch of the approvals."""
        d = self.approvals / "projects" / (project or self.a)
        d.mkdir(parents=True, exist_ok=True)
        data = model.canonical(record) if data is None else data
        name = name or f"{record['sequence']:06d}.json"
        (d / name).write_bytes(data)
        (d / f"{name}.sig").write_bytes(self.sign(data, key or record["approver"]) if signature is None else signature)
        self.commit("entry", self.approvals)
        return model.record_hash(record)

    def verified(self):
        """`init --verify`, for real: passes, finds a difference, or cannot tell."""
        return {0: True, 1: False, 2: None}[self.w.run("init", "--project", "alpha", "--verify").returncode]

    def evidence(self, in_use=None, project=None, ledger=None, base=None, host=None, verified_now=True):
        """Everything answer() is given. `verified_now` is only assumed here: the tests about it ask Greenlight."""
        rec, history, status = self.facts()
        rec = {**rec, "lifecycle": "READY" if in_use else rec["lifecycle"], **(project or {})}  # nothing in Greenlight can make it so
        rec = {**rec, "config": {**rec["config"], "approved_hash": in_use}}
        return (rec, history, status, dataclasses.replace(model.Branch(self.approvals, self.head(self.approvals), PROTECTED, LEDGER), **(ledger or {})),
                dataclasses.replace(model.Branch(self.repo, self.head(), BASE, rec["repo"]["node_id"]), **(base or {})), dataclasses.replace(self.host, **(host or {})), verified_now)

    def answer(self, in_use=None, taking_work=None, **changes):
        return model.answer(*self.evidence(in_use, **changes), taking_work=in_use is not None if taking_work is None else taking_work)

    def assertAnswer(self, kind, words, *args, **kw):
        got = self.answer(*args, **kw)
        self.assertEqual(got[0], kind, got)
        self.assertIn(words, got[1])

    def approved(self):
        self.assertTrue(self.facts()[0]["onboarding"]["state"] == "verified" or self.verified())
        h = self.publish(self.draft())
        self.assertEqual(self.answer(h), ("usable", h))
        return h


class Record(Case):
    def test_it_is_made_of_what_greenlight_already_stores(self):
        record = self.draft()
        self.assertTrue(model.well_formed(record))
        rec, history, status = self.facts()
        self.assertEqual(record["bootstrap"]["operation_id"], status["operations"][-1]["operation_id"])
        self.assertEqual(record["config"]["revision"], history[-1]["revision"])
        self.assertEqual({p: record["artifacts"][p] for p in model.ARTIFACTS}, {p: model.bootstrap.sha256((self.repo / p).read_bytes()) for p in model.ARTIFACTS})
        text = model.canonical(record).decode()
        for private in (rec["checkout_root"], str(self.w.home), "actor", rec["alias"], "PRIVATE KEY"):
            self.assertNotIn(private, text)

    def test_the_hash_is_of_the_whole_record_and_fits_the_contract(self):
        record = self.draft()
        h = model.record_hash(record)
        self.assertEqual(h, "sha256:" + hashlib.sha256(model.canonical(record)).hexdigest())  # so of the file in the ledger, too
        self.assertNotEqual(h, record["config"]["effective_config_hash"])
        rec = self.record()
        VALIDATOR.check("project", {**rec, "config": {**rec["config"], "approved_hash": h}})
        seen = {h}
        for path in (("approver",), ("signed_at",), ("ledger",), ("project_id",), ("base_branch",), ("repository", "node_id"), ("repository", "canonical_remote"), ("bootstrap", "operation_id"),
                     ("bootstrap", "plan_hash"), ("bootstrap", "last_operation_id"), ("config", "revision"), ("config", "effective_config_hash"), ("config", "policy_hash"), ("artifacts", "commit"),
                     ("artifacts", "AGENTS.md"), ("artifacts", "CLAUDE.md"), ("spec", "revision"), ("sequence",), ("previous",)):
            other = copy.deepcopy(record)
            at = other
            for p in path[:-1]:
                at = at[p]
            at[path[-1]] = "x"
            seen.add(model.record_hash(other))
        self.assertEqual(len(seen), 20)

    def test_one_signature_is_of_exactly_these_bytes_and_this_purpose(self):
        record = self.draft()
        data = model.canonical(record)
        for what, bad in {"another namespace, such as a ticket's": {"signature": self.sign(data, namespace="greenlight-ticket")}, "a git signature": {"signature": self.sign(data, namespace="git")},
                          "other bytes": {"signature": self.sign(data + b" ")}, "the key of a worker": {"key": WORKER}, "the key of another approver": {"key": BOB},
                          "no signature": {"signature": b""}}.items():
            with self.subTest(what):
                self.empty()
                self.publish(record, **bad)
                self.assertAnswer("unusable", "not signed by an approver")
        self.empty()
        self.publish({**record, "approver": WORKER})
        self.assertAnswer("unusable", "not signed by an approver")

    def test_only_the_canonical_form_is_a_record(self):
        record = self.draft()
        for data in (json.dumps(record, indent=2).encode(), model.canonical(record) + b"\n", model.canonical({**record, "note": "x"}),
                     model.canonical({k: v for k, v in record.items() if k != "spec"}), model.canonical({**record, "format": 2}), model.canonical({**record, "kind": "ticket-approval"}),
                     model.canonical({**record, "config": {**record["config"], "more": 1}}), model.canonical({**record, "sequence": True}),
                     model.canonical({**record, "signed_at": None}), model.canonical({**self.revocation(1, None), "format": True}), model.canonical({**record, "spec": []}), model.canonical(record).replace(b'"format":1,', b'"format":1,"format":1,'), b"\xff", b"[]"):
            with self.subTest(data[-40:]):
                self.empty()
                self.publish(record, data=data)
                self.assertAnswer("unusable", "not a canonical record")

    def test_it_is_about_one_project(self):
        """The same signed bytes in the place of another project, and an approval that names another one."""
        record = self.draft()
        other = "prj_" + "0" * 26
        self.publish(record, project=other)
        self.assertAnswer("unusable", "there is no approval")
        self.publish({**record, "project_id": other})
        self.assertAnswer("unusable", "does not follow")

    def test_the_commit_is_named_by_its_whole_hash(self):
        record = self.draft()
        for name in ("HEAD", "main", record["artifacts"]["commit"][:12], record["artifacts"]["commit"] + "\n"):
            with self.subTest(name):
                self.empty()
                self.publish({**record, "artifacts": {**record["artifacts"], "commit": name}})
                self.assertAnswer("unusable", "not named by its whole hash")

    def test_its_name_is_its_number(self):
        self.publish(self.draft(), name="1.json")
        self.assertAnswer("unusable", "does not follow")
        self.empty()
        self.publish(self.draft(5), name="000001.json")
        self.assertAnswer("unusable", "does not follow")

    def test_what_is_approved_is_in_the_commit_and_not_only_in_the_checkout(self):
        """Signed before the files of the bootstrap were merged, and with others in their place."""
        self.w.git("rm", "-q", "--cached", "CLAUDE.md", cwd=self.repo)
        self.w.git("commit", "-q", "-m", "without it", cwd=self.repo)
        self.publish(self.draft())
        self.assertAnswer("unusable", "git show failed")
        self.write({"CLAUDE.md": "@AGENTS.md\nand more\n"})
        self.commit("another content")
        self.empty()
        record = self.draft()
        self.publish(record)
        self.assertAnswer("ended", "CLAUDE.md is not what the approved plan gives")
        self.empty()  # nor does it help to sign what is in the commit instead
        self.publish({**record, "artifacts": {**record["artifacts"], "CLAUDE.md": model.bootstrap.sha256((self.repo / "CLAUDE.md").read_bytes())}})
        self.assertAnswer("ended", "CLAUDE.md is not what the approved plan gives")


class NotAffected(Case):
    """Commits that change nothing that was approved need no new approval."""

    def test_the_work_goes_on(self):
        h = self.approved()
        self.write({"main.go": "package main\n// work\n", "docs/x.md": "x"})
        self.commit("a ticket")
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))
        with open(self.repo / "go.mod", "a") as f:
            f.write("// a dependency, and no other command\n")
        self.commit("a dependency")
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))
        self.doctor()  # a new revision of the record
        self.assertEqual(self.answer(h, verified_now=self.verified()), ("usable", h))

    def test_a_branch_that_was_merged(self):
        """Also one that began before the approval, when the artifacts were not there yet."""
        self.w.git("branch", "old", "HEAD~1", cwd=self.repo)
        h = self.approved()
        self.w.git("checkout", "-q", "old", cwd=self.repo)
        self.w.git("merge", "-q", "--no-ff", "-m", "bring it up to date", "main", cwd=self.repo)
        self.w.git("checkout", "-q", "main", cwd=self.repo)
        for branch in ("old", "new"):
            self.w.git("checkout", "-q", *(["-b"] if branch == "new" else []), branch, cwd=self.repo)
            (self.repo / f"{branch}.go").write_text("package main\n")
            self.w.git("add", f"{branch}.go", cwd=self.repo)
            self.w.git("commit", "-q", "-m", branch, cwd=self.repo)
            self.w.git("checkout", "-q", "main", cwd=self.repo)
            self.w.git("merge", "-q", "--no-ff", "-m", "merge", branch, cwd=self.repo)
            self.assertEqual(self.answer(h), ("usable", h))

    def test_an_edit_in_a_branch_that_began_before(self):
        """The base branch only goes forward from the approved commit, so it was never at that edit. The merge keeps the approved files."""
        h = self.approved()
        approved, tree = self.head(), self.w.git("rev-parse", "HEAD^{tree}", cwd=self.repo)
        side = self.w.git("commit-tree", self.w.git("rev-parse", "HEAD~1^{tree}", cwd=self.repo), "-p", "HEAD~1", "-m", "other artifacts, after the approval", cwd=self.repo)
        merge = self.w.git("commit-tree", tree, "-p", approved, "-p", side, "-m", "keeps the approved ones", cwd=self.repo)
        self.w.git("reset", "-q", "--hard", merge, cwd=self.repo)
        self.assertEqual(self.answer(h), ("usable", h))

    def test_other_entries_and_other_projects(self):
        h = self.approved()
        other = "prj_" + "0" * 26
        self.publish({**self.draft(), "project_id": other}, project=other)
        self.assertEqual(self.answer(h), ("usable", h))
        self.publish({**self.revocation(2, "x"), "project_id": other}, project=other)
        self.assertEqual(self.answer(h), ("usable", h))


class Ends(Case):
    """Each of these ends an approval, and putting things back does not bring it back."""

    def test_an_artifact_that_changed_and_changed_back(self):
        h = self.approved()
        original = (self.repo / "AGENTS.md").read_text()
        self.write({"AGENTS.md": original + "\na note outside of the block\n"})
        self.assertEqual(self.verified(), True)  # Greenlight is satisfied with it
        self.commit("edit")
        self.assertAnswer("ended", "artifact changed", h)
        self.write({"AGENTS.md": original})
        self.commit("back")
        self.assertEqual(self.verified(), True)
        self.assertAnswer("ended", "artifact changed", h)

    def test_either_artifact(self):
        for name in model.ARTIFACTS:
            with self.subTest(name):
                self.empty()
                h = self.approved()
                original = (self.repo / name).read_text()
                for text in (original + "\nmore\n", original):
                    self.write({name: text})
                    self.commit("edit")
                self.assertAnswer("ended", "artifact changed", h)

    def test_a_link_with_the_same_bytes(self):
        """The blob is the same one; the path is not a regular file."""
        h = self.approved()
        approved = self.head()
        blob = self.w.git("rev-parse", "HEAD:CLAUDE.md", cwd=self.repo)
        self.w.git("update-index", "--cacheinfo", f"120000,{blob},CLAUDE.md", cwd=self.repo)
        self.w.git("commit", "-q", "-m", "a link", cwd=self.repo)
        linked = self.head()
        self.assertAnswer("ended", "artifact changed", h)
        self.w.git("commit", "-q", "--allow-empty", "-m", "more", cwd=self.repo)
        self.w.git("reset", "-q", "--hard", self.w.git("commit-tree", f"{approved}^{{tree}}", "-p", linked, "-m", "back", cwd=self.repo), cwd=self.repo)
        self.assertAnswer("ended", "artifact changed", h)
        self.empty()  # nor can the link itself be approved
        record = self.draft()
        self.publish({**record, "artifacts": {**record["artifacts"], "commit": linked}})
        self.assertAnswer("ended", "CLAUDE.md is not what the approved plan gives", base={"head": linked})

    def test_an_edit_hidden_behind_a_merge(self):
        """No forced push: the branch goes forward to a merge whose first parent is the approved commit, with its files."""
        h = self.approved()
        approved = self.head()
        original = (self.repo / "AGENTS.md").read_text()
        for text in ("another\n", original):
            self.write({"AGENTS.md": text})
            self.commit("edit")
        edited = self.head()
        merge = self.w.git("commit-tree", f"{approved}^{{tree}}", "-p", approved, "-p", edited, "-m", "merge", cwd=self.repo)
        self.w.git("merge", "-q", "--ff-only", merge, cwd=self.repo)
        self.assertEqual(self.w.git("log", "--first-parent", "--format=%H", f"{approved}..", cwd=self.repo), merge)
        self.assertAnswer("ended", "artifact changed", h)

    def test_an_edit_made_by_the_merges_themselves(self):
        h = self.approved()
        tree = self.w.git("rev-parse", "HEAD^{tree}", cwd=self.repo)
        self.write({"AGENTS.md": "another\n"})
        self.w.git("add", "AGENTS.md", cwd=self.repo)
        other = self.w.git("write-tree", cwd=self.repo)
        at = self.head()
        for t in (other, tree):
            side = self.w.git("commit-tree", f"{at}^{{tree}}", "-p", at, "-m", "side", cwd=self.repo)
            at = self.w.git("commit-tree", t, "-p", at, "-p", side, "-m", "merge", cwd=self.repo)
        self.w.git("reset", "-q", "--hard", at, cwd=self.repo)
        self.assertAnswer("ended", "artifact changed", h)

    def test_an_old_file_that_a_merge_takes_and_another_puts_back(self):
        """No commit edits it, and each merge agrees with one of its parents."""
        self.w.git("branch", "old", "HEAD~1", cwd=self.repo)
        h = self.approved()
        approved = self.head()
        old, good = self.w.git("rev-parse", "old^{tree}", cwd=self.repo), self.w.git("rev-parse", "HEAD^{tree}", cwd=self.repo)
        first = self.w.git("commit-tree", old, "-p", approved, "-p", "old", "-m", "takes the old files", cwd=self.repo)
        second = self.w.git("commit-tree", good, "-p", first, "-p", approved, "-m", "puts them back", cwd=self.repo)
        for hidden in (second, self.w.git("commit-tree", good, "-p", approved, "-p", second, "-m", "hides both", cwd=self.repo)):
            self.w.git("reset", "-q", "--hard", hidden, cwd=self.repo)
            self.assertAnswer("ended", "artifact changed", h)

    def test_an_edit_that_is_not_committed_is_not_in_the_work(self):
        h = self.approved()
        self.write({"AGENTS.md": (self.repo / "AGENTS.md").read_text() + "\nlocal\n"})
        self.assertEqual(self.answer(h), ("usable", h))  # the work starts from the commit

    def test_a_rollback_and_the_same_plan_again(self):
        self.apply(check=True)
        self.undo(self.h)
        h1 = self.hash()
        self.do(h=h1)
        h = self.approved()
        before = self.record()
        self.undo(h1)
        self.assertAnswer("ended", "bootstrap operation", h)
        self.do(h=h1)
        self.assertTrue(self.verified())
        after = self.record()
        self.assertEqual((before["config"], before["onboarding"]["plan_hash"]), (after["config"], after["onboarding"]["plan_hash"]))
        self.assertAnswer("ended", "bootstrap operation", h)

    def test_another_plan_that_was_applied_and_undone(self):
        """The approved operation is the one in force again, with the same files. The history says what happened meanwhile."""
        h = self.approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        self.do(h=second)
        self.assertAnswer("ended", "bootstrap operation", h)
        self.undo(second)
        (self.repo / "Makefile").unlink()
        self.assertTrue(self.verified())
        self.assertEqual(self.onboarding(), ("verified", self.h))
        self.assertAnswer("ended", "bootstrap operation", h)

    def test_another_configuration_and_one_with_the_same_hash_later(self):
        h = self.approved()
        history = self.facts()[1]
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        self.assertAnswer("ended", "configuration", h)
        rec, _, status, *others = self.evidence(h)
        rec["config"] = {**rec["config"], "effective_config_hash": history[-1]["effective_config_hash"]}
        again = [*history, {**history[-1], "revision": history[-1]["revision"] + 5}]  # the same content, once loosening exists
        got = model.answer(rec, again, status, *others)
        self.assertEqual(got, ("ended", "the configuration is not the approved one"))

    def test_another_repository_spec_or_history(self):
        h = self.approved()
        repo = self.record()["repo"]
        self.assertAnswer("ended", "repository", h, project={"repo": {**repo, "node_id": "R_other"}})
        self.assertAnswer("ended", "base branch", h, project={"base_branch": "develop"})
        self.assertAnswer("ended", "spec", h, host={"spec": {**SPEC, "revision": SPEC["revision"] + 1}, "highest_spec": {**SPEC, "revision": SPEC["revision"] + 1}})
        self.assertAnswer("unusable", "newer revision", h, host={"highest_spec": {**SPEC, "revision": SPEC["revision"] + 1}})  # going back does not lower it
        self.w.git("commit", "-q", "--amend", "-m", "rewritten", cwd=self.repo)
        self.assertAnswer("ended", "not in the history", h)

    def test_revoked(self):
        h = self.approved()
        self.publish(self.revocation(2, h, approver=BOB))  # by any approver
        self.assertAnswer("ended", "revoked", h)
        new = self.publish(self.draft(3, model.record_hash(self.revocation(2, h, approver=BOB))))
        self.assertAnswer("ended", "newer approval", h)  # the old one does not come back with it
        self.assertEqual(self.answer(new), ("usable", new))

    def test_replaced(self):
        h = self.approved()
        new = self.publish(self.draft(2, h, approver=BOB))
        self.assertAnswer("ended", "newer approval", h)
        self.assertEqual(self.answer(), ("usable", new))  # an operator can take it into use

    def test_an_approver_who_is_one_no_more(self):
        """Known from the list of the host, which keeps the keys it removed; not from a signature that does not verify."""
        h = self.approved()
        without = {"accepted": {BOB: self.allowed[BOB]}, "removed": {ALICE: self.allowed[ALICE]}}
        self.assertAnswer("ended", "accepts no more", h, host=without)
        self.assertAnswer("ended", "accepts no more", h, host={"removed": {ALICE: self.allowed[ALICE]}})  # listed again
        self.assertAnswer("ended", "accepts no more", h, host={"removed": {ALICE: self.allowed[ALICE]}, "accepted": {ALICE: [f"{k} a new label" for k in self.allowed[ALICE]]}})
        self.assertAnswer("ended", "accepts no more", h, host={"removed": {ALICE: self.allowed[ALICE]}, "accepted": {ALICE: self.allowed[ALICE], BOB: self.allowed[ALICE]}})
        self.publish(self.revocation(2, h))
        self.assertAnswer("unusable", "not signed by an approver", h, host=without)  # nobody who counts revoked it, or approves now
        self.empty("HEAD~1")
        self.assertAnswer("ended", "recorded its end", h, host={"ended": frozenset({h})})
        self.assertAnswer("unusable", "not signed by an approver", h, host={"accepted": {BOB: self.allowed[BOB]}})  # never heard of

    def test_a_restored_state_can_be_approved_again(self):
        """The old approval stays over, and it is not a dead end: a new one names the history up to now."""
        h = self.approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        self.do(h=second)
        self.undo(second)
        (self.repo / "Makefile").unlink()
        self.assertTrue(self.verified())
        self.assertAnswer("ended", "bootstrap operation", h)
        new = self.publish(self.draft(2, h))
        self.assertEqual(self.answer(new), ("usable", new))


class Unusable(Case):
    """Nothing here is said about the approval itself: it cannot be used while it is so."""

    def test_the_protection_of_both_branches_has_to_be_proved(self):
        h = self.approved()
        for branch, what, whole in (("ledger", "the ledger is not proved", PROTECTED), ("base", "the base branch is not proved", BASE)):
            for protection in (None, {}, [], {"rules": None, "bypass": []}, {"rules": [{}], "bypass": []}, {"rules": [*whole["rules"], {}], "bypass": []}, {"rules": whole["rules"]}, {"rules": [], "bypass": []},
                               *({**whole, "rules": [r for r in whole["rules"] if r != gone]} for gone in whole["rules"]), {**whole, "bypass": ["someone"]}, {**whole, "bypass": None}):
                with self.subTest(branch=branch, protection=protection):
                    self.assertAnswer("unusable", what, h, **{branch: {"protection": protection}})

    def test_the_protection_is_of_the_repository_of_the_project(self):
        h = self.approved()
        self.assertAnswer("unusable", "of another repository", h, base={"node_id": "R_other"})

    def test_workers_have_to_be_kept_away(self):
        h = self.approved()
        for isolated in (None, False):
            self.assertAnswer("unusable", "workers are not proved to be kept", h, host={"isolated": isolated})

    def test_what_was_not_asked_or_not_found_out(self):
        h = self.approved()
        for branch in ("ledger", "base"):
            self.assertAnswer("unusable", "not asked now", h, **{branch: {"head": None}})
            self.assertAnswer("unusable", "git cat-file failed", h, **{branch: {"repo": self.w.tmp}})
            self.assertAnswer("unusable", "git cat-file failed", h, **{branch: {"head": "0" * 40}})
        for now in (None, False):
            self.assertAnswer("unusable", "not verified now", h, verified_now=now)
        rec, _, status, *others = self.evidence(h)
        self.assertEqual(model.answer(rec, [], status, *others, taking_work=True)[0], "unusable")  # no history is no evidence of a change
        other = [{**self.facts()[1][-1], "policy_hash": "sha256:" + "0" * 64}]
        self.assertEqual(model.answer(rec, other, status, *others, taking_work=True), ("unusable", "the record of the project and its configuration history disagree"))
        given = self.evidence(h)
        run = model.Run(*given)
        with unittest.mock.patch.object(model.tempfile, "TemporaryDirectory", side_effect=PermissionError("no place to write")):
            self.assertEqual(model.answer(*given, taking_work=True), ("unusable", "no place to write"))
            self.assertFalse(run.may_start("push", *given))
        self.assertFalse(run.may_start("push", *given))
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("git", 30)):
            with unittest.mock.patch.object(model.subprocess, "run", side_effect=failure):
                self.assertEqual(model.answer(*given, taking_work=True), ("unusable", f"git did not run ({type(failure).__name__})"))
        self.assertAnswer("unusable", "not verified now", h, project={"onboarding": {**self.record()["onboarding"], "state": "applied"}})
        self.assertEqual(self.answer(h), ("usable", h))

    def test_a_signature_that_was_damaged_is_not_an_end(self):
        h = self.approved()
        def damaged(of):
            return unittest.mock.patch.object(of, "_signed_by", lambda data, signature, *a, real=of._signed_by: real(data, signature[:-40], *a))
        with damaged(model), damaged(approvals):
            self.assertAnswer("unusable", "not signed by an approver", h)
        self.assertEqual(self.answer(h), ("usable", h))

    def test_a_branch_that_was_rewritten_or_is_shown_as_it_was(self):
        h = self.approved()
        for branch, repo in (("ledger", self.approvals), ("base", self.repo)):
            old = self.head(repo)
            seen = self.commit("later", repo)
            self.assertEqual(self.answer(h, **{branch: {"seen": (seen,)}}), ("usable", h))
            self.assertAnswer("unusable", "has seen", h, **{branch: {"seen": (seen,), "head": old}})

    def test_the_project_itself(self):
        h = self.approved()
        self.assertAnswer("unusable", "provisional", h, project={"repo": {**self.record()["repo"], "provisional": True}})
        self.assertAnswer("unusable", "BLOCKED", h, project={"lifecycle": "BLOCKED", "blocked_reasons": ["x"]})
        self.assertAnswer("unusable", "disagree", h, project={"onboarding": {**self.record()["onboarding"], "plan_hash": "sha256:" + "0" * 64}})
        self.assertAnswer("unusable", "REGISTERED", h, project={"lifecycle": "REGISTERED"})  # enough to take it into use, not to take work
        self.assertAnswer("unusable", "the project is", h, project={"blocked_reasons": ["x"]})
        for lifecycle in ("BLOCKED", "PAUSED", "ARCHIVED", "DISCOVERED"):
            self.assertAnswer("unusable", lifecycle, h, project={"lifecycle": lifecycle})

    def test_an_unfinished_operation(self):
        """A rollback of the approved operation, killed half way."""
        h = self.approved()
        forked(self.w, ["init", "--project", "alpha", "--rollback", "--plan-hash", self.h], lambda argv: Faults.with_faults(Faults.kill, HALFWAY, argv))
        self.assertIsNotNone(self.status()["pending"])
        self.assertAnswer("ended", "bootstrap operation", h)  # there is no way back from it, only to its end

    def test_another_plan_that_was_never_finished(self):
        """Killed and undone: what was approved is still what is applied."""
        h = self.approved()
        self.write({"Makefile": "lint:\n"})
        second = self.hash()
        forked(self.w, ["init", "--project", "alpha", *APPLY, second], lambda argv: Faults.with_faults(Faults.kill, 8, argv))
        self.assertIsNotNone(self.status()["pending"])
        said = {**self.record()["onboarding"], "state": "verified", "plan_hash": self.h}
        self.assertAnswer("unusable", "not verified now", h, project={"onboarding": said})  # whatever else says so
        self.undo(second)
        (self.repo / "Makefile").unlink()
        self.assertTrue(self.verified())
        self.assertEqual(self.answer(h), ("usable", h))

    def test_no_approval_is_in_use_until_an_operator_takes_it(self):
        h = self.publish(self.draft())
        self.assertEqual(self.answer(), ("usable", h))
        self.assertAnswer("unusable", "no approval of the ledger is in use", taking_work=True)
        self.assertAnswer("unusable", "no approval of the ledger is in use", "sha256:" + "0" * 64)  # a reference to nothing proves nothing, and ends nothing

    def test_a_ledger_that_is_not_whole(self):
        h = self.approved()
        second = self.publish(self.draft(2, h))
        d = self.approvals / "projects" / self.a
        full = self.head(self.approvals)

        def damaged(what, words, change):
            with self.subTest(what):
                change()
                self.commit(what, self.approvals)
                self.assertAnswer("unusable", words, second)
                self.empty(full)
        once = "changed or deleted once"
        damaged("the last entry deleted", once, lambda: [(d / n).unlink() for n in ("000002.json", "000002.json.sig")])
        damaged("the first deleted", once, lambda: [(d / n).unlink() for n in ("000001.json", "000001.json.sig")])
        damaged("the first rewritten", once, lambda: self.publish(self.draft(1, None, signed_at="2026-12-24T00:00:00Z")))
        damaged("another signature for an old entry", once, lambda: (d / "000001.json.sig").write_bytes(b""))
        damaged("one renamed", once, lambda: (d / "000001.json").rename(d / "000003.json"))
        damaged("another start", "does not follow", lambda: self.publish(self.draft(3, "sha256:" + "0" * 64)))
        damaged("a number missing", "does not follow", lambda: self.publish(self.draft(4, second)))
        damaged("a file with no meaning", "not entries", lambda: (d / "note.txt").write_text("x"))
        damaged("a signature missing", "not entries", lambda: (d / "000003.json").write_bytes(b"{}"))
        damaged("an entry nobody signed, after a good one", "not signed", lambda: self.publish(self.draft(3, second), signature=b""))
        self.assertEqual(self.answer(second), ("usable", second))

    def test_a_new_ledger_does_not_take_the_entries_of_the_old_one(self):
        """The first approval, as it was signed, in a repository that never had its revocation."""
        h = self.publish(self.draft())
        self.assertEqual(self.answer(h), ("usable", h))
        self.assertAnswer("unusable", "does not follow", h, ledger={"node_id": "R_synthetic_new_ledger"})

    def test_a_revocation_hidden_behind_a_merge(self):
        h = self.approved()
        approved = self.head(self.approvals)
        self.publish(self.revocation(2, h))
        merge = self.w.git("commit-tree", f"{approved}^{{tree}}", "-p", approved, "-p", self.head(self.approvals), "-m", "merge", cwd=self.approvals)
        self.w.git("merge", "-q", "--ff-only", merge, cwd=self.approvals)
        self.assertAnswer("unusable", "changed or deleted once", h)
        self.w.git("config", "log.diffMerges", "first-parent", cwd=self.approvals)  # what the clone says about merges does not matter
        self.assertAnswer("unusable", "changed or deleted once", h)
        self.w.git("config", "--unset", "log.diffMerges", cwd=self.approvals)
        self.w.git("replace", "--graft", "HEAD", "HEAD^1", cwd=self.approvals)  # nor another parent for the merge
        self.assertAnswer("unusable", "changed or deleted once", h)

    def test_a_pull_request_with_corrections_has_to_be_squashed(self):
        """Merged as it is, its commits are commits of the branch, although the result only adds an entry."""
        h = self.approved()
        start = self.head(self.approvals)
        self.w.git("checkout", "-q", "-b", "request", cwd=self.approvals)
        self.publish(self.draft(2, h, signed_at="2026-12-24T00:00:00Z"))
        second = self.publish(self.draft(2, h))
        self.w.git("checkout", "-q", "main", cwd=self.approvals)
        self.w.git("merge", "-q", "--no-ff", "-m", "as it is", "request", cwd=self.approvals)
        self.assertAnswer("unusable", "changed or deleted once", second)
        self.empty(start)
        self.w.git("merge", "-q", "--squash", "request", cwd=self.approvals)
        self.commit("squashed", self.approvals)
        self.assertEqual(self.answer(second), ("usable", second))

    def test_a_revocation_cannot_be_deleted_by_a_pull_request(self):
        """Every rule of the branch is kept, the entry is gone, and this host never saw it."""
        h = self.approved()
        d = self.approvals / "projects" / self.a
        self.publish(self.revocation(2, h))
        for n in ("000002.json", "000002.json.sig"):
            (d / n).unlink()
        self.commit("tidy up", self.approvals)
        self.assertAnswer("unusable", "changed or deleted once", h)


class MissingEvidence(Case):
    """What cannot be read says nothing about the approval."""

    def test_a_commit_that_cannot_be_read(self):
        h = self.approved()
        self.write({"main.go": "package main\n// other\n"})
        self.commit("work")
        tree = self.w.git("rev-parse", "HEAD^{tree}", cwd=self.repo)
        self.write({"main.go": "package main\n// more\n"})
        self.commit("work")
        self.assertEqual(self.answer(h), ("usable", h))
        (self.repo / ".git/objects" / tree[:2] / tree[2:]).unlink()
        self.assertAnswer("unusable", "git ls-tree failed", h)

    def test_a_clone_without_the_whole_history(self):
        h = self.approved()
        for name, repo in (("ledger", self.approvals), ("base", self.repo)):
            with self.subTest(name):
                shallow = self.w.tmp / f"shallow-{name}"
                self.w.git("clone", "-q", "--depth", "1", f"file://{repo}", str(shallow))
                self.assertAnswer("unusable", "whole history", h, **{name: {"repo": shallow}})

    def test_operations_that_are_missing_or_disagree(self):
        h = self.approved()
        project, history, status, *rest = self.evidence(h)
        other = "sha256:" + "0" * 64
        changed = [{**o, "plan_hash": other} for o in status["operations"]]
        first = status["operations"][-1]
        without_it = [{**first, "operation_id": "older"}, {**first, "operation_id": "later", "kind": "rollback", "undoes": "another"}]
        with self.subTest("the approved one is missing"):
            last = {**self.draft(), "bootstrap": {"operation_id": first["operation_id"], "plan_hash": first["plan_hash"], "last_operation_id": "later"}}
            with self.assertRaises(model.Unusable):
                model._still_true(last, project, history, {**status, "operations": without_it}, rest[1], rest[2])
        for operations in ([], changed):
            with self.subTest(len(operations)):
                self.assertEqual(model.answer(project, history, {**status, "operations": operations}, *rest, taking_work=True)[0], "unusable")


class AtTheSameTime(Case):
    def test_two_approvals_from_the_same_state_cannot_both_be_merged(self):
        """They want the same name in the ledger: git, and so the pull request, stops the second."""
        h = self.approved()
        start = self.head(self.approvals)
        self.w.git("checkout", "-q", "-b", "alice", cwd=self.approvals)
        self.publish(self.draft(2, h, approver=ALICE))
        self.w.git("checkout", "-q", "-b", "bob", start, cwd=self.approvals)
        bob = self.publish(self.draft(2, h, approver=BOB))
        self.w.git("checkout", "-q", "main", cwd=self.approvals)
        self.w.git("merge", "-q", "--no-ff", "-m", "bob", "bob", cwd=self.approvals)
        p = subprocess.run(["git", "-C", self.approvals, "merge", "-q", "--no-ff", "-m", "alice", "alice"], capture_output=True, env=self.w.env())
        self.assertNotEqual(p.returncode, 0)
        # and whoever settles the conflict in favour of the second has changed an entry
        self.w.git("checkout", "-q", "--theirs", ".", cwd=self.approvals)
        self.commit("alice wins", self.approvals)
        self.assertAnswer("unusable", "changed or deleted once")
        self.empty("HEAD~1")
        self.assertEqual(self.answer(bob), ("usable", bob))

    def test_a_revocation_that_races_with_an_approval(self):
        h = self.approved()
        start = self.head(self.approvals)
        self.w.git("checkout", "-q", "-b", "revoke", cwd=self.approvals)
        self.publish(self.revocation(2, h))
        self.w.git("checkout", "-q", "-b", "renew", start, cwd=self.approvals)
        self.publish(self.draft(2, h))
        self.w.git("checkout", "-q", "main", cwd=self.approvals)
        self.w.git("merge", "-q", "--no-ff", "-m", "revoke", "revoke", cwd=self.approvals)
        self.assertNotEqual(subprocess.run(["git", "-C", self.approvals, "merge", "-q", "renew"], capture_output=True, env=self.w.env()).returncode, 0)
        self.w.git("merge", "--abort", cwd=self.approvals)
        self.assertAnswer("ended", "revoked", h)

    def test_what_changed_while_it_was_being_signed(self):
        """The record names what the operator saw: it is over before it is used."""
        record = self.draft()
        self.overrides(self.a, limits={"max_attempts": 1})
        self.apply(check=True)
        self.publish(record)
        self.assertAnswer("ended", "configuration")

    def test_a_run_asks_again_before_each_effect(self):
        h = self.approved()
        approved = self.head(self.approvals)
        self.commit("something else", self.approvals)
        run = model.Run(*self.evidence(h))
        self.assertEqual((run.approved_hash, run.ledger_commit), (h, self.head(self.approvals)))
        self.assertTrue(run.may_start("push", *self.evidence(h)))
        seen = (self.start,)  # what the host remembers does not replace what the claim saw
        for stop in ({"project": {"lifecycle": "PAUSED"}}, {"verified_now": None}, {"ledger": {"protection": None}}, {"ledger": {"head": self.start}},
                     {"ledger": {"head": approved, "seen": seen}}, {"host": {"isolated": None}}):
            with self.subTest(stop):
                run = model.Run(*self.evidence(h))
                self.assertFalse(run.may_start("push", *self.evidence(h, **stop)))
                self.assertFalse(run.may_start("push", *self.evidence(h)))  # one refusal is the end of the run, not of the approval: the next one starts
                self.assertTrue(all(run.may_start(e, *self.evidence(h, **stop)) for e in ("take-back-credential", "release-lease")))
                self.assertFalse(run.may_start("reconcile", *self.evidence(h)))  # nothing was started
        run = model.Run(*self.evidence(h))
        self.assertTrue(run.may_start("push", *self.evidence(h)))
        self.publish(self.revocation(2, h))
        self.assertFalse(run.may_start("pull-request", *self.evidence(h)))
        self.assertTrue(run.may_start("reconcile", *self.evidence(h)))
        with self.assertRaisesRegex(model.Unusable, "revoked"):
            model.Run(*self.evidence(h))

    def test_a_run_does_not_pass_to_a_newer_approval(self):
        """The work was claimed under one approval. Another one, even a good one, is for the next claim."""
        h = self.approved()
        run = model.Run(*self.evidence(h))
        new = self.publish(self.draft(2, h))
        self.assertEqual(model.Run(*self.evidence(new)).approved_hash, new)
        self.assertFalse(run.may_start("push", *self.evidence(new)))

    def test_an_approval_that_was_never_taken_into_use_before_a_restore(self):
        """What the ledger has in force at the restore is over for this host, whether it was in use or not."""
        h = self.publish(self.draft())
        self.assertEqual(self.answer(), ("usable", h))
        after = {"ended": frozenset({h})}
        self.assertAnswer("ended", "recorded its end", host=after)
        new = self.publish(self.draft(2, h))
        self.assertEqual(self.answer(host=after), ("usable", new))


class Document(unittest.TestCase):
    """The spec and the program that checks its rules say the same."""

    def test_the_fields_of_the_record(self):
        text = SPEC_TEXT[SPEC_TEXT.index("**The record** is a closed object"):SPEC_TEXT.index("It has no local path")]
        rows = [line.split("|")[1:3] for line in text.splitlines() if line.startswith("| `")]
        named = {name for cell, _ in rows for name in re.findall(r"`(\w+)`", cell)}
        self.assertEqual(named, set(model.FIELDS["project-approval"]))
        content = {re.findall(r"`(\w+)`", cell)[0]: said for cell, said in rows if len(re.findall(r"`(\w+)`", cell)) == 1}
        for field, inner in model.NESTED.items():
            for name in inner:
                self.assertIn(f"`{name}`", content[field], field)
        self.assertIn("A `project-revocation` has the fields of the first row and `project_id`, `approver`, `signed_at` and a `reason`", SPEC_TEXT)

    def test_the_revision_and_the_words_it_depends_on(self):
        self.assertIn(f"| Revision | {SPEC['revision']} (", SPEC_TEXT)
        self.assertIn(f"namespace {model.NAMESPACE}", SPEC_TEXT)
        flat = " ".join(SPEC_TEXT.split())
        for rule in ("**Only the last entry counts.**", "is the SHA-256 of the canonical record of the approval in use on this host, or `null`",
                     "to require a pull request and to refuse forced pushes and deletion, with nobody who can bypass it", "None implies another",
                     "**Entries are only added.**", "a key that was removed is never accepted again, for anybody", "This holds for **every** run, also one started by hand",
                     "A newer approval is for the next claim, not for this run",
                     "Any of these ends an approval **for good**", "never in the configuration, the environment, the files or the process of a worker"):
            self.assertIn(rule, flat)


class OnlyVerified(Case):
    """Greenlight verifies approvals. It makes none, and takes none into use."""

    def test_the_core_is_not_the_model_and_never_signs(self):
        for f in (ROOT / "core").rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            for word in ("import approval_model", '"sign"', "PRIVATE KEY"):
                self.assertNotIn(word, text, f.name)
        self.assertEqual((approvals.SPEC, approvals.record_hash(self.draft())), (SPEC, model.record_hash(self.draft())))

    def test_the_cases_ask_the_core_too(self):
        before = _same_answer.count
        self.approved()
        self.assertEqual(_same_answer.count, before + 1)

    def test_a_usable_approval_changes_nothing_here(self):
        self.approved()
        rec = self.record()
        self.assertEqual((rec["lifecycle"], rec["config"]["approved_hash"], self.status()["approved"]), ("REGISTERED", None, False))
        self.assertEqual((rec["merge"], rec["credentials"]), ({"mode": "human-only"}, {"worker": None, "gate": None}))
        self.assertEqual(strictjson.loads(model.canonical(self.draft()).decode())["kind"], "project-approval")  # of a project: no ticket and no merge in it


del Base

if __name__ == "__main__":
    unittest.main()
