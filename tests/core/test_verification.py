"""C2: whether a commit does what its ticket asks for, by commands, reports and files, and by nobody's opinion (spec v1 §7, §9, §12; #65; docs/verification.md).

Everything is synthetic: the commands are small programs of /bin/sh that the test wrote, in repositories that the test made. The processes, the locks and the supervisor are real.
"""
import ast
import contextlib
import hashlib
import itertools
import json
import os
import pathlib
import random
import re
import shutil
import signal
import struct
import subprocess
import time
import unittest
import unittest.mock
import zlib

from greenlight_core import attempts, checkpoints, checks, cli, eligibility, ids, journal, leases, policy, registry, resume, skills, statefiles, supervisor, verification, worktrees
from support import ROOT
from test_checkpoints import COMMIT, WORK, Runs
from test_integrity import VALIDATOR as V
from test_leases import START, stamp
from test_policy import PID, global_doc, overrides_doc, profile_doc
import test_providers
import test_worktrees

SECRET = "sk-synthetic-0123456789"
PASS, FAIL, UNKNOWN, SKIPPED = "PASS", "FAIL", "UNKNOWN", "SKIPPED"


def check(name="unit", adapter="command", argv=("sh", "-c", "true"), cwd=".", timeout_s=60):
    return {"id": name, "adapter": adapter, "argv": list(argv), "cwd": cwd, "timeout_s": timeout_s}


def sh(name, *does, adapter="command", **kw):
    return check(name, adapter, ("sh", "-c", "; ".join(does)), **kw)


def junit(passed=0, failed=0, skipped=0, inside="", suite="", **attributes):
    cases = ["<testcase name='a'/>"] * passed + ["<testcase name='b'><failure message='x'/></testcase>"] * failed + ["<testcase name='c'><skipped/></testcase>"] * skipped
    said = "".join(f" {k}='{v}'" for k, v in attributes.items())
    return f"<testsuites><testsuite name='s'{said}>{''.join(cases)}{inside}</testsuite></testsuites>"


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(width=2, height=1, colour=0, rows=None, first=b"IHDR", less=0, how=(8, 0, 0, 0, 0), line=b"\0", more=b""):
    return b"\x89PNG\r\n\x1a\n" + chunk(first, struct.pack(">IIBBBBB", width, height, *how)) + more + chunk(b"IDAT", zlib.compress((line + bytes([colour]) * width) * (height if rows is None else rows), 1)[:-less or None]) + chunk(b"IEND", b"")


def resolved(p=None, o=None, pid=PID, g=None):
    return policy.resolve(V, {"global": policy.checked(V, "global", g or global_doc()), "profile": policy.checked(V, "profile", p or profile_doc()), "overrides": o}, pid, "main")


class Named(unittest.TestCase):
    """AC2: which commands there are is said by the configuration, and by nothing else."""

    def refused(self, *words, **kw):
        with self.assertRaises(policy.PolicyError) as c:
            resolved(**kw)
        for w in words:
            self.assertIn(w, str(c.exception))
        self.assertTrue(str(c.exception).isprintable())

    def test_a_layer_adds_checks(self):
        a, b, c = check("a"), check("b", "tests"), check("c")
        e = resolved(p=profile_doc(add_verification=[b]), o=overrides_doc(add_verification=[c, a]))
        self.assertEqual(e.doc["verification"], [a, b, c])
        self.assertEqual(resolved(p=profile_doc(add_verification=[b]), o=overrides_doc(add_verification=[b])).doc["verification"], [b])  # said again
        self.refused("overrides", "'b'", p=profile_doc(add_verification=[b]), o=overrides_doc(add_verification=[check("b")]))
        self.refused("overrides", "'a'", o=overrides_doc(add_verification=[check("a"), check("a", timeout_s=61)]))

    def test_none_is_as_before(self):
        """A configuration without any has the hashes that it had (tests/core/policy-golden.json)."""
        e = resolved()
        self.assertNotIn("verification", e.doc)
        self.assertNotIn("verification", resolved(o=overrides_doc(add_verification=[])).doc)
        self.assertEqual(*(resolved(p=profile_doc(add_verification=order)).policy_hash for order in ([check("a"), check("b")], [check("b"), check("a")])))
        self.assertEqual([e.policy_hash, e.config_hash], json.loads((ROOT / "tests/core/policy-golden.json").read_text())["resolution"])
        self.assertNotEqual(resolved(o=overrides_doc(add_verification=[check()])).config_hash, resolved(o=overrides_doc()).config_hash)

    def test_what_a_check_can_be(self):
        """Closed, and nothing in it is given to a shell, is a path to a program, or leads out of the project."""
        for key, value in (("id", "Unit"), ("id", "a/b"), ("id", ""), ("id", "a b"), ("adapter", "llm"), ("adapter", "eval"), ("adapter", None), ("argv", []), ("argv", "true"), ("argv", ["/bin/sh"]), ("argv", ["./run.sh"]), ("argv", ["../x"]),
                           ("argv", ["sh", 1]), ("argv", ["sh", "a\0b"]), ("argv", ["sh", "a\nb"]), ("argv", ["sh", "a\u3164b"]), ("argv", ["sh", "a\u202eb"]), ("argv", ["-x"]), ("argv", ["sh"] * 65), ("cwd", "/"), ("cwd", ".."), ("cwd", "a/../b"), ("cwd", "a/"), ("cwd", ".git"), ("cwd", "a/.git"), ("cwd", ""),
                           ("timeout_s", 0), ("timeout_s", 1.5), ("timeout_s", None), ("env", {"TOKEN": SECRET}), ("shell", True), ("optional", True)):
            with self.subTest(key, value=value):
                for kind, doc in (("profile", profile_doc), ("overrides", overrides_doc)):
                    with self.assertRaises(policy.PolicyError):
                        policy.checked(V, kind, doc(add_verification=[{**check(), key: value}]))
        for key in check():
            with self.assertRaises(policy.PolicyError):
                policy.checked(V, "overrides", overrides_doc(add_verification=[{k: v for k, v in check().items() if k != key}]))
        with self.assertRaises(policy.PolicyError):
            policy.checked(V, "global", global_doc(add_verification=[check()]))

    def test_an_adapter_needs_what_the_profile_allows(self):
        """A check only adds something to be met. That a command may be run here at all is a capability, and no layer gives one."""
        every = global_doc(capabilities=["branch-push", "pr-open", "verify-local", "playwright", "ios-simulator"])
        for caps, adapter, good in ((["verify-local"], "command", True), (["verify-local"], "tests", True), (["pr-open"], "command", False), (["pr-open"], "tests", False), ([], "tests", False),
                                    (["verify-local"], "pictures", False), (["verify-local", "playwright"], "pictures", True), (["verify-local", "ios-simulator"], "pictures", True), (["playwright"], "pictures", False)):
            with self.subTest(caps, adapter=adapter):
                kw = {"g": every, "p": profile_doc(capabilities=caps), "o": overrides_doc(add_verification=[check(adapter=adapter)])}
                if good:
                    self.assertEqual(resolved(**kw).doc["capabilities"], sorted(caps))
                else:
                    self.refused("'unit'", "needs", **kw)
        self.refused("needs", g=every, p=profile_doc(capabilities=["verify-local"]), o=overrides_doc(capabilities=[], add_verification=[check()]))

    def test_every_profile_that_is_shipped(self):
        for name, adapters in (("cli", {"command", "tests"}), ("backend-api", {"command", "tests"}), ("ai-agent", {"command", "tests"}), ("web-react", {"command", "tests", "pictures"}), ("mobile", {"command", "tests", "pictures"}), ("generic", set())):
            able = set()
            for adapter in checks.ADAPTERS:
                with contextlib.suppress(policy.PolicyError):
                    policy.resolve(V, {**policy.read(V, cli.POLICY, name, 1), "overrides": overrides_doc(add_verification=[check(adapter=adapter)])}, PID, "main")
                    able.add(adapter)
            self.assertEqual(able, adapters, name)

    def test_its_time_is_within_the_one_of_the_ticket(self):
        self.refused("'unit'", "61", o=overrides_doc(limits={"task_timeout_s": 60}, add_verification=[check(timeout_s=61)]))
        resolved(o=overrides_doc(limits={"task_timeout_s": 60}, add_verification=[check(timeout_s=60)]))

    def test_to_drop_or_change_one_is_a_loosening(self):
        """Between two configurations of a project, as for the checks that GitHub has to show."""
        old = resolved(o=overrides_doc(add_verification=[check("a"), check("b")])).doc
        for what, new, said in (("dropped", [check("a")], "'b'"), ("changed", [check("a"), check("b", timeout_s=61)], "'b'"), ("none", [], "'a', 'b'")):
            with self.subTest(what):
                self.assertIn(said, "; ".join(policy.relaxations(old, resolved(o=overrides_doc(add_verification=new)).doc)))
        self.assertEqual(policy.relaxations(old, resolved(o=overrides_doc(add_verification=[check("a"), check("b"), check("c")])).doc), [])
        self.assertEqual(policy.relaxations(resolved().doc, old), [])


class Read(unittest.TestCase):
    """AC3: what the end of a command, a report or a picture says. Whatever is not known is not a success."""

    def of(self, adapter, exit_=0, **files):
        result, _, reason = checks.ADAPTERS[adapter].judge(exit_, {n.replace("_", "."): d.encode() if isinstance(d, str) else d for n, d in files.items()})
        self.assertIn(reason, checks.REASONS)
        self.assertEqual(reason == "", result == PASS)
        return result

    def test_a_command(self):
        self.assertEqual([self.of("command", n) for n in (0, 1, 2, 124, 125)], [PASS, FAIL, FAIL, FAIL, FAIL])
        for n in (126, 127, 128, 137, 255, -9, -15, None):  # it was not started, or somebody ended it: that says nothing of the work
            self.assertEqual(self.of("command", n), UNKNOWN, n)

    def test_a_report_of_tests(self):
        for what, text, exit_, result in (
                ("all pass", junit(3), 0, PASS), ("one failed", junit(3, 1), 1, FAIL), ("one failed, and it ends with 0", junit(3, 1), 0, FAIL), ("an error", junit(1, inside="<testcase><error/></testcase>"), 1, FAIL),
                ("one was skipped", junit(3, 0, 1), 0, SKIPPED), ("all were skipped", junit(0, 0, 2), 0, SKIPPED), ("one failed and one was skipped", junit(1, 1, 1), 1, FAIL),
                ("no test", junit(), 0, UNKNOWN), ("it ends with 1, and no test failed", junit(3), 1, UNKNOWN), ("it was ended", junit(3), -9, UNKNOWN), ("only the suite says that one failed", junit(3, failures=1), 0, FAIL),
                ("only the suite says that one had an error", junit(3, errors="2"), 0, FAIL), ("only the suite says that one was skipped", junit(3, skipped=0, disabled="1"), 0, SKIPPED), ("the suite says that none did", junit(3, failures="0", errors="0", tests="3"), 0, PASS), ("it says that there were more than it shows", junit(3, tests="4"), 0, UNKNOWN), ("all of it does", "<testsuites tests='2'><testsuite><testcase/></testsuite></testsuites>", 0, UNKNOWN), ("one does, and another one says less", "<testsuites><testsuite tests='2'><testcase/></testsuite><testsuite><testcase/></testsuite></testsuites>", 0, UNKNOWN), ("one says less than it shows", junit(3, tests="2"), 0, UNKNOWN), ("one of its suites does", f"<testsuites tests='1'><testsuite tests='2'><testcase/></testsuite></testsuites>", 0, UNKNOWN),
                ("a number that is none", junit(3, failures="x"), 0, UNKNOWN), *(("one passed only when it was tried again", junit(2, inside=f"<testcase><{how}/></testcase>"), 0, UNKNOWN) for how in ("flakyFailure", "flakyError", "rerunFailure", "rerunError")),
                ("one suite", "<testsuite><testcase/></testsuite>", 0, PASS), ("suites in suites", "<testsuites><testsuite><testsuite><testcase><failure/></testcase></testsuite></testsuite></testsuites>", 0, FAIL)):
            with self.subTest(what):
                self.assertEqual(self.of("tests", exit_, report_xml=text), result)

    def test_a_test_passed_only_if_nothing_says_otherwise(self):
        """In it, about it, or next to it: as the programs write it that have no element for each."""
        ok, said = "<testcase name='a'/>", lambda k, n: f"<testsuite {k}='{n}'><testcase/></testsuite>"
        for what, text, result in (
                ("an error of a suite, as when its file cannot be loaded", junit(3, inside="<error message='x'/>"), FAIL), ("a failure of a suite", junit(3, inside="<failure/>"), FAIL), ("one of all suites", f"<testsuites><testsuite>{ok}</testsuite><error/></testsuites>", FAIL),
                ("one deeper in a test", junit(3, inside="<testcase><x><failure/></x></testcase>"), FAIL), ("one after a test in it", f"<testsuite><testcase>{ok}<failure/></testcase></testsuite>", FAIL), ("a suite that was skipped", junit(3, inside="<skipped/>"), SKIPPED), ("one that was tried again, of a suite", junit(3, inside="<flakyError/>"), UNKNOWN),
                *((f"its {name} is {word}", junit(3, inside=f"<testcase {name}='{word}'/>"), result) for name in ("status", "result") for words, result in (
                    (("run", "completed", "passed", "Passed", "pass", "success", "ok"), PASS), (("fail", "failed", "Failed", "failure", "error"), FAIL), (("notrun", "NotRun", "disabled", "suppressed", "skipped", "skip", "ignored", "pending"), SKIPPED), (("timedout", "", "0"), UNKNOWN)) for word in words),
                ("it was run, and has a failure", junit(3, inside="<testcase status='run'><failure/></testcase>"), FAIL), ("it is said to be good, and was skipped", junit(3, inside="<testcase status='run' result='skipped'/>"), SKIPPED), ("it says something unknown, and was skipped", junit(3, inside="<testcase status='x'><skipped/></testcase>"), UNKNOWN),
                *((f"only a number says it: {k}", said(k, 1), result) for k, result in (("skip", SKIPPED), ("skipped", SKIPPED), ("disabled", SKIPPED), ("flakes", UNKNOWN), ("errors", FAIL), ("failures", FAIL))),
                *((f"a number written in another way: {n}", said("failures", n), FAIL) for n in ("+1", " 1 ", "007")), ("the same, and none", said("failures", "+0"), PASS), ("a number that nobody can read", said("tests", "9" * 5000), UNKNOWN),
                *((f"with a prefix, which no report has: {tag}", f"<testsuite xmlns='u' xmlns:p='u'><testcase/><testcase><p:{tag}/></testcase></testsuite>", result) for tag, result in (("failure", FAIL), ("skipped", UNKNOWN), ("system-out", UNKNOWN), ("testcase", UNKNOWN), ("testcase status='fail'", FAIL), ("testsuite failures='1'", FAIL))), ("all of them have one", "<p:testsuite xmlns:p='u'><p:testcase/></p:testsuite>", UNKNOWN), ("the same, and one failed", "<p:testsuite xmlns:p='u'><p:testcase><p:failure/></p:testcase></p:testsuite>", FAIL), ("a name of its own for all of it", "<testsuite xmlns='u'><testcase/></testsuite>", PASS),
                *((f"less than none: {k}", said(k, -1), UNKNOWN) for k in ("tests", "failures", "errors", "skipped")), ("numbers of all suites", "<testsuites failures='1'><testsuite><testcase/></testsuite></testsuites>", FAIL),
                ("words that are none of these", junit(3, inside="<properties><property name='failure' value='error'/></properties><system-out>&lt;failure/&gt;<![CDATA[<failure/>]]></system-out>"), PASS)):
            with self.subTest(what):
                self.assertEqual(self.of("tests", 0, report_xml=text), result)

    def test_how_many_tests_a_suite_says_that_it_has(self):
        """None said is no contradiction. A number has to be one of the two that programs write: all tests in it, or what is directly in it, where a suite counts as one."""
        def suite(n, *inside, tag="testsuite"):
            return f"<{tag}{'' if n is None else f' tests={chr(39)}{n}{chr(39)}'}>{''.join(inside)}</{tag}>"
        one = "<testcase/>"
        three = suite(None, one, one, one)
        for what, text, result in (
                ("nothing", suite(None, one, one), PASS), ("as many", suite(2, one, one), PASS), ("more", suite(3, one, one), UNKNOWN), ("fewer", suite(1, one, one), UNKNOWN), ("none, and there are some", suite(0, one), UNKNOWN), ("none, and there is none", suite(None, suite(0), suite(1, one)), PASS),
                ("all in it, as PHPUnit", suite(4, one, suite(3, one, one, one)), PASS), ("what is directly in it, as Node", suite(2, one, suite(3, one, one, one)), PASS), ("only its own tests", suite(1, one, suite(3, one, one, one)), UNKNOWN), ("neither", suite(3, one, suite(3, one, one, one)), UNKNOWN), ("fewer than any", suite(0, three), UNKNOWN),
                ("three deep, all", suite(4, suite(4, one, three)), PASS), ("three deep, directly", suite(1, suite(2, one, three)), PASS), ("three deep, one of each", suite(4, suite(2, one, three)), PASS), ("only the inner one is wrong", suite(4, suite(4, one, suite(2, one, one, one))), UNKNOWN), ("only the outer one is wrong", suite(5, suite(4, one, three)), UNKNOWN),
                ("an empty suite is nothing in it", suite(2, one, suite(None)), UNKNOWN), ("the same, and it is not counted", suite(1, one, suite(0)), PASS),
                ("all suites together", suite(4, three, suite(1, one), tag="testsuites"), PASS), ("how many suites there are", suite(2, three, suite(1, one), tag="testsuites"), PASS), ("too few, of all together", suite(3, three, suite(1, one), tag="testsuites"), UNKNOWN), ("tests that are in no suite, as Node", suite(None, one, three, tag="testsuites"), PASS),
                ("a wrong number, and one failed", suite(1, one, "<testcase><failure/></testcase>"), FAIL), ("a wrong number, and one was skipped", suite(1, one, "<testcase><skipped/></testcase>"), UNKNOWN)):
            with self.subTest(what):
                self.assertEqual(self.of("tests", 0, report_xml=text), result)

    def test_what_nobody_knows_is_no_success(self):
        """An element that the format does not have can be a result. What it does have besides results says nothing, whatever is in it."""
        ok, of_suite, of_test = "<testcase/>", lambda x: f"<testsuites><testsuite><testcase/>{x}</testsuite></testsuites>", lambda x: f"<testsuite><testcase/><testcase>{x}</testcase></testsuite>"
        for where in (of_suite, of_test, lambda x: f"<testsuites><testsuite><testcase/></testsuite>{x}</testsuites>"):
            for inside, result in (
                    *((f"<{tag}/>", UNKNOWN) for tag in ("warning", "risky", "incomplete", "inconclusive", "aborted", "ignored", "Failure", "FAILED", "result", "rerun", "property", "stackTrace")),
                    ("<warning/><failure/>", FAIL), ("<unknown><failure/></unknown>", FAIL), ("<unknown><skipped/></unknown>", UNKNOWN), ("<unknown>text</unknown><skipped/>", UNKNOWN),
                    ("<properties/>", PASS), ("<properties><property name='result' value='failed'/><property name='x'>text</property></properties>", PASS), ("<system-out/><system-err>FAILED</system-err>", PASS), ("<properties><step name='1'><x:y/></step></properties><system-out><b>bold</b></system-out>", PASS),
                    ("<skipped><message>why</message></skipped>", SKIPPED), ("<flakyFailure><stackTrace>x</stackTrace><system-out/></flakyFailure>", UNKNOWN),
                    ("<system-out><testcase/></system-out>", UNKNOWN), ("<properties><testsuite tests='1'><testcase/></testsuite></properties>", UNKNOWN), ("<system-out><failure/></system-out>", FAIL)):
                with self.subTest(where("…"), inside=inside):
                    self.assertEqual(self.of("tests", 0, report_xml=where(inside)), result)
        for text in (of_test(ok), of_test(f"<testsuite>{ok}</testsuite>")):  # a test in a test
            self.assertEqual(self.of("tests", 0, report_xml=text), UNKNOWN)

    def test_a_suite_says_it_of_itself_too(self):
        """By the same two words as a test."""
        for tag in ("testsuite", "testsuites"):
            for name in ("status", "result"):
                for word, result in (("passed", PASS), ("run", PASS), ("Failed", FAIL), ("error", FAIL), ("skipped", SKIPPED), ("notrun", SKIPPED), ("aborted", UNKNOWN), ("", UNKNOWN)):
                    with self.subTest(tag, name=name, word=word):
                        self.assertEqual(self.of("tests", 0, report_xml=f"<{tag} {name}='{word}'><testsuite><testcase status='run'/></testsuite></{tag}>"), result)

    def test_reports_as_programs_write_them(self):
        """Made by hand in the form that the source of each has: what it writes when all is well, and nothing that this does not know."""
        for who, text in {
                "pytest": "<testsuites name='pytest tests'><testsuite name='pytest' errors='0' failures='0' skipped='0' tests='2' time='0.1' timestamp='x' hostname='h'><properties><property name='a' value='b'/></properties><testcase classname='t' name='a' time='0.1'><properties><property name='a' value='b'/></properties><system-out>x</system-out></testcase><testcase classname='t' name='b' time='0.1'/></testsuite></testsuites>",
                "jest-junit, Vitest and Playwright": "<testsuites name='x' tests='3' failures='0' errors='0' time='1'><testsuite name='a' tests='2' failures='0' errors='0' skipped='0' time='1'><testcase classname='a' name='1' time='1'/><testcase classname='a' name='2' time='1'><system-out/><system-err/></testcase></testsuite><testsuite name='b' tests='1' failures='0' skipped='0'><testcase name='3'/></testsuite></testsuites>",
                "mocha-junit-reporter": "<testsuites name='Mocha Tests' time='0.0' tests='1' failures='0'><testsuite name='Root Suite' timestamp='x' tests='0' time='0.0' failures='0'></testsuite><testsuite name='a' timestamp='x' tests='1' file='a.js' time='0.0' failures='0'><testcase name='a' time='0.0' classname='b'/></testsuite></testsuites>",
                "Node": "<testsuites><testsuite name='outer' time='0.1' disabled='0' errors='0' tests='2' failures='0' skipped='0' hostname='h'><testcase name='a' time='0.0' classname='test' file='a.js'/><testsuite name='inner' time='0.1' disabled='0' errors='0' tests='3' failures='0' skipped='0' hostname='h'><testcase name='b'/><testcase name='c'/><testcase name='d'/></testsuite></testsuite><!-- tests 4 --><testcase name='e' time='0.0' classname='test'/></testsuites>",
                "PHPUnit": "<testsuites><testsuite name='' tests='3' assertions='5' errors='0' warnings='0' failures='0' skipped='0' time='0.1'><testsuite name='A' file='A.php' tests='3' assertions='5' errors='0' warnings='0' failures='0' skipped='0' time='0.1'><testcase name='a' class='A' assertions='1'/><testsuite name='A::b' tests='2' assertions='4' errors='0' warnings='0' failures='0' skipped='0'><testcase name='b with data set 0'/><testcase name='b with data set 1'><system-out>x</system-out></testcase></testsuite></testsuite></testsuite></testsuites>",
                "GoogleTest": "<testsuites tests='2' failures='0' disabled='0' errors='0' time='0.' timestamp='x' name='AllTests'><testsuite name='A' tests='2' failures='0' disabled='0' skipped='0' errors='0' time='0.' timestamp='x'><properties><property name='k' value='v'/></properties><testcase name='a' file='a.cc' line='1' status='run' result='completed' time='0.' timestamp='x' classname='A'/><testcase name='b' status='run' result='completed' classname='A'><properties><property name='k' value='v'/></properties></testcase></testsuite></testsuites>",
                "Surefire": "<testsuite xmlns:xsi='http://www.w3.org/2001/XMLSchema-instance' xsi:noNamespaceSchemaLocation='x.xsd' version='3.0' name='A' time='0.1' tests='1' errors='0' skipped='0' failures='0'><properties><property name='java.version' value='21'/></properties><testcase name='a' classname='A' time='0.1'><system-out><![CDATA[x]]></system-out></testcase></testsuite>"}.items():
            with self.subTest(who):
                self.assertEqual(self.of("tests", 0, report_xml=text), PASS)
        self.assertEqual(self.of("tests", 0, report_xml="<testsuites><testsuite name='x' errors='0' failures='0' skipped='0' tests='5'><testcase name='a' status='run'/><testcase name='b' status='run'/></testsuite></testsuites>"), UNKNOWN)  # Catch2 writes how many assertions there were

    def test_a_failure_that_was_seen_is_not_lost(self):
        """What gives no answer can be asked again. So a failure that is taken for that could pass at the next try."""
        torn = "<testsuites><testsuite><testcase/><testcase><failure>\x1b[31m</failure></testcase></testsuite></testsuites>"
        for what, text in (("there were more tests than it shows", junit(2, 1, tests="4")), ("a number that is none, before it", junit(2, 1, errors="")), ("one that nobody can read, before it", junit(2, 1, errors="9" * 5000)), ("one after it", f"<testsuites>{junit(1, 1)[12:-13]}<testsuite tests='x'/></testsuites>"), ("a letter that XML does not have", torn), ("a prefix that nobody explains", "<testsuite><testcase><failure p:x='y'/></testcase></testsuite>"), ("cut off after it", junit(1, 1)[:-20]),
                           ("another one was tried again", junit(1, 1, inside="<testcase><flakyFailure/></testcase>")), ("a word that nobody knows", junit(1, 1, inside="<testcase status='?'/>"))):
            for exit_ in (0, 1, 125, 126, 200, 255, -6):  # some programs end with the number of the tests that failed
                with self.subTest(what, exit=exit_):
                    self.assertEqual(self.of("tests", exit_, report_xml=text), FAIL)
            self.assertEqual(self.of("tests", None, report_xml=text), UNKNOWN)  # Greenlight ended it, or nobody saw it end: that can be why it failed
        for exit_ in (126, 200, 255, -6):
            self.assertEqual(checks.ADAPTERS["tests"].judge(exit_, {"report.xml": junit(3).encode()}), (UNKNOWN, {}, "it was not started, or something ended it"))

    def test_what_a_test_printed_does_not_make_a_report_unreadable(self):
        page = "<!DOCTYPE html><!ENTITY x><p>"
        for inside in (f"<system-out><![CDATA[{page}]]></system-out>", f"<!-- {page} -->"):
            self.assertEqual([self.of("tests", 0, report_xml=junit(3, inside=inside)), self.of("tests", 1, report_xml=junit(3, 1, inside=inside))], [PASS, FAIL])

    def test_a_report_says_how_it_is_written(self):
        for code in ("utf-8", "utf-8-sig", "utf-16", "iso-8859-1", "windows-1252"):
            for failed, result in ((0, PASS), (1, FAIL)):
                text = f'<?xml version="1.0" encoding="{code.removesuffix("-sig")}"?>' + junit(2, failed, inside="<testcase name='não'/>")
                self.assertEqual(self.of("tests", failed, report_xml=text.encode(code)), result, code)
        for code in ("no-such-code", "utf-7", "rot13", "shift_jis"):
            self.assertEqual(self.of("tests", 0, report_xml=f'<?xml version="1.0" encoding="{code}"?>{junit(3)}'), UNKNOWN, code)

    def test_a_long_report_is_read_in_time(self):
        """It is read by the core itself, and nobody would end that."""
        began = time.monotonic()
        self.assertEqual(self.of("tests", 0, report_xml="<testsuites>" + "<testsuite tests='1'><testcase name='a'/></testsuite>" * 100_000 + "</testsuites>"), PASS)
        self.assertEqual(self.of("tests", 0, report_xml="<testsuite tests='1'>" * 100_000 + "<testsuite tests='100000'>" + "<testcase/>" * 100_000 + "</testsuite>" * 100_001), PASS)
        self.assertEqual(self.of("tests", 0, report_xml=f"<testsuite xmlns:p='{'u' * 500_000}'>" + "<testcase p:x='1'/>" * 100_000 + "</testsuite>"), PASS)  # a long name is not made longer by using it
        self.assertLess(time.monotonic() - began, 30)

    def test_what_is_no_report(self):
        bomb = "<!DOCTYPE x [<!ENTITY a 'aaaa'><!ENTITY b '&a;&a;'>]><testsuite><testcase name='&b;'/></testsuite>"
        for what, data in (("empty", ""), ("cut off", junit(3)[:-5]), ("no XML", "ok 1"), ("another document", "<html><testcase/></html>"), ("another one, with a word that a report has", "<html><error/></html>"), ("entities", bomb), ("two of them", junit(3) * 2), ("a list of names after nothing", "<!DOCTYPE testsuite><testsuite><testcase/></testsuite>"), ("the same, as something else", '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE x [<!ENTITY a "b">]><testsuite><testcase name="&a;"/></testsuite>'.encode("utf-16")),
                           ("no UTF-8", b"<testsuite><testcase name='\xff'/></testsuite>"), ("a name of an entity that is not there", "<testsuite><testcase name='&x;'/></testsuite>"), ("very deep, and not closed", "<testsuite>" * 200000), ("very deep", "<testsuite tests='1'>" * 100000 + "</testsuite>" * 100000)):
            with self.subTest(what):
                self.assertEqual(self.of("tests", 0, report_xml=data), UNKNOWN)
        self.assertEqual((self.of("tests", 0), self.of("tests", 1)), (UNKNOWN, UNKNOWN))  # there is none

    def test_what_a_report_says_is_only_counted(self):
        """The names of tests and the messages can have anything in them."""
        _, facts, _ = checks.ADAPTERS["tests"].judge(1, {"report.xml": junit(2, 1, 1, inside=f"<testcase name='{SECRET}'><failure message='{SECRET}'>{SECRET}</failure><system-out>{SECRET}</system-out></testcase>").encode()})
        self.assertEqual(facts, {"passed": 2, "failed": 2, "skipped": 1})
        for inside in ("<testcase><flakyFailure/></testcase>", "<testcase status='?'/>", "<testcase status='run'><rerunError/></testcase>"):  # nor is one said to have passed that did not just pass
            self.assertEqual(checks.ADAPTERS["tests"].judge(1, {"report.xml": junit(2, 1, inside=inside).encode()})[1], {"passed": 2, "failed": 1, "skipped": 0})
        for how in ("flakyFailure", "flakyError", "rerunFailure", "rerunError"):
            self.assertEqual(checks.ADAPTERS["tests"].judge(0, {"report.xml": junit(0, inside=f"<testcase><{how}/></testcase>").encode()})[1:], ({"passed": 0, "failed": 0, "skipped": 0}, "a test passed only when it was tried again"))
        self.assertEqual(checks.ADAPTERS["tests"].judge(1, {"report.xml": junit(1, inside="<testcase><skipped/><failure/></testcase>").encode()})[1], {"passed": 1, "failed": 1, "skipped": 0})
        with unittest.mock.patch.object(checks, "_counted", side_effect=AssertionError("it was read")):  # what Greenlight ended left it in any state
            self.assertEqual(self.of("tests", None, report_xml=junit(3)), UNKNOWN)

    def test_pictures(self):
        good = png()
        self.assertEqual(self.of("pictures", 0, before_png=good, after_png=png(3)), PASS)
        for what, kw in (("no picture before", {"after_png": good}), ("none after", {"before_png": good}), ("none", {}), ("cut off", {"before_png": good, "after_png": good[:-4]}), ("something else", {"before_png": good, "after_png": b"GIF89a" + good}), ("another signature", {"before_png": good, "after_png": b"GIF89a.." + good[8:]}),
                         ("no size", {"before_png": good, "after_png": png(0)}), ("empty", {"before_png": good, "after_png": b""}), ("a byte is another one", {"before_png": good, "after_png": good[:45] + b"x" + good[46:]}), ("something after its end", {"before_png": good, "after_png": good + b"x"}), ("another checksum", {"before_png": good, "after_png": good[:-1] + b"x"}), ("another first part", {"before_png": good, "after_png": png(first=b"IHDX")}), ("its data have no end", {"before_png": good, "after_png": png(less=4)}), ("a line that is written in no known way", {"before_png": good, "after_png": png(9, 9, line=b"\5")}),
                         *((f"colours that there are not: {how}", {"before_png": good, "after_png": png(how=how)}) for how in ((3, 0, 0, 0, 0), (8, 1, 0, 0, 0), (8, 0, 1, 0, 0), (8, 0, 0, 1, 0), (8, 0, 0, 0, 1), (8, 3, 0, 0, 0))),
                         ("too little in it", {"before_png": good, "after_png": png(2, 2, rows=1)}), ("too much in it", {"before_png": good, "after_png": png(2, 2, rows=3)}), ("nothing in it", {"before_png": good, "after_png": png(rows=0)})):
            with self.subTest(what):
                self.assertEqual(self.of("pictures", 0, **kw), UNKNOWN)
        self.assertEqual(self.of("pictures", 0, before_png=good, after_png=png(1, how=(3, 0, 0, 0, 0))), UNKNOWN)  # as many bytes as it needs, and no way to have colours
        self.assertEqual(self.of("pictures", 0, before_png=good, after_png=png(1500, 1000, colour=200)), PASS)  # it is unpacked in two parts, and the second one begins in the middle of a line
        begins, ends, inside = good[:33], chunk(b"IEND", b""), zlib.compress(b"\0\0\0")
        for what, data, result in (("in two parts", chunk(b"IDAT", inside[:5]) + chunk(b"IDAT", inside[5:]), PASS), ("with something between them", chunk(b"IDAT", inside[:5]) + chunk(b"tEXt", b"x") + chunk(b"IDAT", inside[5:]), UNKNOWN)):
            with self.subTest(what):
                self.assertEqual(self.of("pictures", 0, before_png=good, after_png=begins + data + ends), result)
        self.assertEqual(self.of("pictures", 0, before_png=good, after_png=good[:8] + chunk(b"IHDR", good[16:29] + b"x") + good[33:]), UNKNOWN)
        three = chunk(b"PLTE", b"\0" * 3)
        for what, more, end, result in (("with its colours", three, b"", PASS), ("with something that nobody has to know", chunk(b"gAMA", b"\0" * 4) + three + chunk(b"tEXt", b"x"), b"", PASS), ("no colour in it", chunk(b"PLTE", b""), b"", UNKNOWN), ("a part of a colour", chunk(b"PLTE", b"\0" * 4), b"", UNKNOWN),
                                        ("colours twice", three * 2, b"", UNKNOWN), ("something that it is not known how to read", three + chunk(b"NEWX", b""), b"", UNKNOWN), ("it begins twice", chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 3, 0, 0, 0)) + three, b"", UNKNOWN), ("something in its end", three, b"x", UNKNOWN),
                                        ("its data in two places", chunk(b"IDAT", b"") + three, b"", UNKNOWN)):
            self.assertEqual(self.of("pictures", 0, before_png=good, after_png=png(more=three)), UNKNOWN)  # colours for one that is grey
            with self.subTest(what):
                whole = png(how=(8, 3, 0, 0, 0), more=more)
                self.assertEqual(self.of("pictures", 0, before_png=good, after_png=whole.replace(chunk(b"IEND", b""), chunk(b"IEND", end))), result)
        large = png(100, 100)
        self.assertEqual(self.of("pictures", 0, before_png=large, after_png=large), PASS)
        with unittest.mock.patch.object(checks, "LARGEST", 5000):  # a small file can have any number of bytes in it
            self.assertEqual(self.of("pictures", 0, before_png=large, after_png=large), UNKNOWN)
        self.assertEqual((self.of("pictures", 1, before_png=good, after_png=good), self.of("pictures", None, before_png=good, after_png=good)), (UNKNOWN, UNKNOWN))
        self.assertEqual(checks.ADAPTERS["pictures"].judge(0, {"before.png": good, "after.png": png(3, 2)})[1], {"before": [2, 1], "after": [3, 2], "same": False})

    def test_nothing_here_starts_or_asks_anything(self):
        """The part that judges has numbers and bytes, and no way to a process, to the network or to a model."""
        tree = ast.parse(pathlib.Path(checks.__file__).read_text())
        imported = {(n.module or "") if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertLessEqual(imported, {"", "__future__", "re", "struct", "typing", "xml.parsers", "zlib"})


class Apart(unittest.TestCase):
    """AC6: nothing goes on because of a verification, and no command starts one."""
    CODE = {p.stem: p.read_text(encoding="utf-8") for p in pathlib.Path(verification.__file__).parent.glob("*.py")}

    def test_who_knows_it(self):
        def users(module):
            return {n for n, text in self.CODE.items() for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom)) for a in node.names if a.name == module}
        self.assertEqual(users("verification"), {"attempts", "checkpoints", "resume", "review", "views"})  # and nothing that decides on an approval, a claim or a release
        self.assertEqual(users("checks"), {"intake", "policy", "verification", "views"})
        self.assertEqual({w: re.findall(r"\bverification\.(\w+)\(", self.CODE[w]) for w in ("attempts", "resume", "views")}, {"attempts": ["settle"], "resume": ["settle"], "views": ["_record", "of"]})  # and views only looks whether what was kept is there
        for table in ("verifications", "verification_ends"):
            self.assertEqual({n for n, text in self.CODE.items() if re.search(rf"(FROM|INTO|JOIN|UPDATE) {table}\b", text)}, {"verification", "leases"})  # a run is not closed while one has no end


class Matrix(unittest.TestCase):
    """AC3: the criteria of the ticket, and what shows each of them."""

    def sum(self, results, shown_by, criteria=("AC1", "AC2"), adapters=None):
        return checks.sum_up([{"id": n, "adapter": (adapters or {}).get(n, "command"), "result": r} for n, r in results.items()], shown_by, list(criteria))

    def test_the_worst_counts(self):
        order = [FAIL, UNKNOWN, SKIPPED, PASS]
        for a, b in itertools.product(order, repeat=2):
            matrix, status = self.sum({"a": a, "b": b}, {"AC1": ["a", "b"]}, ["AC1"])
            worst = min(a, b, key=order.index)
            self.assertEqual((matrix, status), ({"AC1": {"result": worst, "checks": ["a", "b"]}}, {FAIL: "fail", UNKNOWN: "inconclusive", SKIPPED: "skip", PASS: "pass"}[worst]))

    def test_nothing_shows_it(self):
        """No evidence is not a success, also when everything else is one."""
        for what, shown_by in (("nobody says what would", {"AC1": ["a"]}), ("nothing", {"AC1": ["a"], "AC2": []}), ("a check that there is not", {"AC1": ["a"], "AC2": ["other"]}), ("one that there is, and one that there is not", {"AC1": ["a"], "AC2": ["a", "other"]})):
            with self.subTest(what):
                matrix, status = self.sum({"a": PASS}, shown_by)
                self.assertEqual((matrix["AC1"]["result"], matrix["AC2"]["result"], status), (PASS, UNKNOWN, "inconclusive"))

    def test_a_picture_shows_nothing_by_itself(self):
        """That there is one is a fact. What is on it is for somebody to look at."""
        both = {"look": "pictures"}
        self.assertEqual(self.sum({"look": PASS}, {"AC1": ["look"]}, ["AC1"], both)[0]["AC1"]["result"], UNKNOWN)
        self.assertEqual(self.sum({"look": PASS, "a": PASS}, {"AC1": ["look", "a"]}, ["AC1"], both), ({"AC1": {"result": PASS, "checks": ["a", "look"]}}, "pass"))
        self.assertEqual(self.sum({"look": UNKNOWN, "a": PASS}, {"AC1": ["look", "a"]}, ["AC1"], both)[1], "inconclusive")

    def test_a_check_that_shows_no_criterion_counts_too(self):
        """Something that worked before and does not now is a failure, whatever the ticket is about."""
        for result, status in ((FAIL, "fail"), (UNKNOWN, "inconclusive"), (SKIPPED, "skip"), (PASS, "pass")):
            matrix, got = self.sum({"a": PASS, "all": result}, {"AC1": ["a"]}, ["AC1"])
            self.assertEqual((matrix["AC1"]["result"], got), (PASS, status))

    def test_nothing_to_go_by(self):
        self.assertEqual(self.sum({}, {}), ({"AC1": {"result": UNKNOWN, "checks": []}, "AC2": {"result": UNKNOWN, "checks": []}}, "inconclusive"))
        self.assertEqual(self.sum({"a": PASS}, {}, []), ({}, "inconclusive"))

    def test_property_a_pass_has_everything(self):
        rnd, seen = random.Random(65), set()
        for _ in range(3000):
            names = "abc"[:rnd.randint(0, 3)]
            results = {n: rnd.choice([PASS, PASS, PASS, FAIL, UNKNOWN, SKIPPED]) for n in names}
            shown_by = {c: sorted({rnd.choice("abcx") if rnd.random() < 0.1 else rnd.choice(names or "x") for _ in range(rnd.randint(0, 2))}) for c in ("AC1", "AC2") if rnd.random() < 0.9}
            matrix, status = self.sum(results, shown_by)
            good = bool(results) and set(results.values()) == {PASS} and all(shown_by.get(c) and set(shown_by[c]) <= set(results) for c in ("AC1", "AC2"))
            self.assertEqual(status == "pass", good, (results, shown_by))
            self.assertEqual(status == "fail", FAIL in results.values())
            seen.add(status)
        self.assertEqual(seen, {"pass", "fail", "inconclusive", "skip"})



class Verifying(Runs):
    """A host that has /bin/sh for the checks, and somebody who says what shows the criteria. A real host has neither."""
    profile = "web-react"  # it can run checks, and take pictures

    def setUp(self):
        super().setUp()
        (self.tmp / "checks").mkdir()
        self.host = verification.Runner({"sh": "/bin/sh"}, {"HOME": str(self.tmp / "checks"), "PATH": f"{os.path.dirname(test_worktrees.GIT)}:/usr/bin:/bin", "TOKEN": SECRET})
        self.shows = {"AC1": ["unit"], "AC2": ["unit"]}
        p = unittest.mock.patch.object(verification, "runner", lambda: self.host)
        p.start()
        self.addCleanup(p.stop)

    given = {}  # what a configuration has besides: skills

    def configure(self, *todo, alias="web", **limits):
        with self.store() as s, s.tx():  # and not apply_config(), which refuses to drop a check: one test has many
            rec = s.get(alias)
            s._write_config(rec, {**self.shipped(), **self.given, "overrides": {"schema_version": 1, "project_id": rec["project_id"], "restrict": {"add_verification": list(todo), **({"limits": limits} if limits else {})}}})

    @contextlib.contextmanager
    def implemented(self, *todo, work=(WORK, COMMIT), alias="web", **limits):
        """(the holder, a run whose ticket was implemented, its worktree)."""
        self.configure(*todo, alias=alias, **limits)
        with self.working(alias) as (h, run_id, where):
            self.implement(h, run_id, *work)
            yield h, run_id, where

    def verify(self, h, run_id, number=1):
        said, v = verification.verify(h, run_id, number, self.env)
        self.assertEqual(said, "ended")
        return v

    def said(self, v):
        return v["end"]["status"], {c["id"]: c["result"] for c in v["end"]["checks"]}, {c: m["result"] for c, m in v["end"]["matrix"].items()}

    def kinds(self, h, run_id):
        return [ck["classification"] for ck in self.kept(h, run_id)]

    def told(self, kind, run_id):
        return [json.loads(t)["payload"] for t, in self.sql("SELECT record_json FROM events WHERE type = ? AND run_id = ? ORDER BY event_id", kind, run_id)]

    def phases(self, run_id):
        return [(p["from"], p["to"], p["reason"]) for p in self.told("phase.transition", run_id)]

    def evidence(self, run_id, alias="web"):
        return self.artifacts(run_id, alias) / "evidence"

    def nothing_left(self, run_id, alias="web"):
        """No copy, and nothing that could be alive."""
        self.assertEqual([p.name for p in self.place(run_id, alias).parent.iterdir() if p.name.startswith(".")], [])


class Whole(Verifying):
    def test_from_a_commit_to_a_checkpoint(self):
        """AC1, AC4, AC6: what it depends on, what it found, what is kept of it, and what comes next."""
        report, self.given = junit(3), {"skills": skills.shipped(V, cli.SKILLS)}
        with self.implemented(sh("unit", f'echo "{report}" > {{evidence}}/report.xml; echo {SECRET}; echo {SECRET} >&2', adapter="tests"), sh("lint", "test -f code/new.txt", "pwd -P > $HOME/cwd", "env > $HOME/env")) as (h, run_id, where), self.only("web"):
            run, head, first = h.run(run_id), self.git("rev-parse", "HEAD", cwd=where), self.kept(h, run_id)[0]
            self.assertEqual(self.next(h, run_id)["next"], "verify")
            self.asked.clear()
            with self.nothing_moves(where, self.tmp / "dev"):
                v = self.verify(h, run_id)
            self.assertEqual(self.asked, [("web", 12, True)] * 2)  # when it was asked what comes next, and right before it began
            rec, inputs = h.store.get_config("web")
            doc, rev = policy.resolve(V, inputs, rec["project_id"], "main").doc, max(r for r, in self.sql("SELECT revision FROM config_revisions WHERE project_id = ?", self.ids["web"]))
            sha = policy.digest(["/bin/sh", "sha256:" + hashlib.sha256(pathlib.Path("/bin/sh").read_bytes()).hexdigest()])
            self.assertEqual(v["manifest"], {
                "kind": "verification-manifest", "schema_version": 2, "project_id": self.ids["web"], "run_id": run_id, "ticket": {"issue": 12, "spec_hash": run["spec_hash"], "approval": run["ticket_approval"]}, "attempt": 1, "base_sha": self.bases["web"], "head_sha": head,
                "checkpoint_id": first["checkpoint_id"], "fingerprint": self.sql("SELECT fingerprint FROM checkpoints")[0][0], "configuration": {"revision": rev, "effective_config_hash": run["effective_config_hash"], "policy_hash": run["policy_hash"], "skills_hash": policy.digest(doc["skills"])},
                "criteria": ["AC1", "AC2"], "shown_by": self.shows, "checks": doc["verification"], "programs": {"sh": sha}, "environment": policy.digest(self.host.env), "wrapper": None, "rules": 2})
            self.assertEqual((v["manifest_hash"], v["number"], v["ledger_commit"], v["started_at"]), (policy.digest(v["manifest"]), 1, self.heads[0], stamp(START)))
            self.assertEqual(self.said(v), ("pass", {"lint": PASS, "unit": PASS}, {"AC1": PASS, "AC2": PASS}))

            # what is kept
            cwd = (self.tmp / "checks/cwd").read_text().strip()
            self.assertRegex(cwd, rf"^{where.parent}/\.{where.name}\.verifying-[^/]+/copy$")
            env = dict(line.partition("=")[::2] for line in (self.tmp / "checks/env").read_text().splitlines())
            self.assertEqual({k: x for k, x in env.items() if k not in ("_", "SHLVL", "PWD", "OLDPWD", "__CF_USER_TEXT_ENCODING", "GREENLIGHT_SESSION")}, self.host.env)
            self.nothing_left(run_id)
            unit = next(c for c in v["end"]["checks"] if c["id"] == "unit")
            entry, = unit["evidence"]
            data = (self.evidence(run_id) / entry["sha256"].removeprefix("sha256:")).read_bytes()
            self.assertEqual((entry["kind"], entry["commit"], entry["bytes"], entry["sha256"]), ("result", head, len(data), "sha256:" + hashlib.sha256(data).hexdigest()))
            record, raw = json.loads(data), (report + "\n").encode()
            one, = record.pop("sessions")
            self.assertEqual(record, {"kind": "verification-result", "schema_version": 1, "project_id": self.ids["web"], "run_id": run_id, "verification": 1, "manifest": v["manifest_hash"], "id": "unit", "adapter": "tests", "result": PASS, "reason": "",
                                      "pictures": [], "facts": {"passed": 3, "failed": 0, "skipped": 0}, "read": {"report.xml": {"sha256": "sha256:" + hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}}})
            self.assertEqual({k: one[k] for k in one if k != "duration_ms"}, {"commit": head, "started_at": stamp(START), "why": "exited", "exit": 0, "stopped": 0, "printed": {"out": len(SECRET) + 1, "err": len(SECRET) + 1}})
            self.assertEqual(len(list(self.evidence(run_id).iterdir())), 2)
            for f in (self.evidence(run_id), *self.evidence(run_id).iterdir()):
                self.assertEqual(f.stat().st_mode & 0o777, 0o700 if f.is_dir() else 0o600)

            # what is said of it
            self.assertEqual(self.told("gate.decision", run_id), [{"gate": "verification", "mode": "shadow", "number": 1, "status": "pass", "manifest": v["manifest_hash"], "passed": 2, "failed": 0, "unknown": 0, "skipped": 0}])
            self.assertEqual(self.phases(run_id)[-1], ("IMPLEMENTED", "VERIFYING", "verification 1 began"))
            _, ck = self.kept(h, run_id)
            self.assertEqual(V.errors("checkpoint", ck), [])
            self.assertEqual({k: ck[k] for k in ("classification", "phase", "attempt", "previous_checkpoint_id", "git", "gates", "blockers", "next_action", "effects", "authorizes_transition")},
                             {"classification": "VERIFIED", "phase": "VERIFYING", "attempt": 1, "previous_checkpoint_id": first["checkpoint_id"], "git": first["git"], "gates": {**checkpoints.NOT_RUN, "verification": "pass"}, "blockers": [], "next_action": "review the work of attempt 1",
                              "effects": [], "authorizes_transition": False})
            self.assertEqual((ck["work"]["pending_criteria"], [(c["command"], c["exit_code"], c["evidence_sha256"]) for c in ck["work"]["commands"]]),
                             ([], [("claude", 0, None), *((f"check {c['id']}", 0, c["evidence"][0]["sha256"]) for c in v["end"]["checks"])]))
            with self.nothing():
                self.assertEqual(self.next(h, run_id), {"phase": "VERIFYING", "next": "review", "attempt": None, "checkpoint": ck["checkpoint_id"]})
                self.assertEqual(verification.verify(h, run_id, 1, self.env), ("unchanged", v))
                with self.assertRaisesRegex(registry.Conflict, "what comes next of .* is review"):
                    self.verify(h, run_id, 2)
                for wrong in (0, 3, -1):
                    with self.assertRaisesRegex(ValueError, "is number 2"):
                        self.verify(h, run_id, wrong)
                with self.assertRaisesRegex(registry.Conflict, "implemented it"):  # nor does anything else begin
                    self.implement(h, run_id, number=2)
            h.release(run_id, "finished")

    def test_no_secret_is_anywhere(self):
        """AC4: what a check prints, what is in its report and what it was given can have one."""
        case = f"<testcase name='{SECRET}'><failure message='{SECRET}'>{SECRET}</failure></testcase>"
        with self.implemented(sh("unit", f"echo {SECRET}; echo {SECRET} >&2; mkdir -p x/{SECRET}; echo \"{junit(1, inside=case)}\" > {{evidence}}/report.xml; echo {SECRET} > {{evidence}}/{SECRET}; exit 1", adapter="tests")) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id))[0], "fail")
            self.next(h, run_id)
        kept = [p for p in self.db.parent.rglob("*") if p.is_file() and self.db.parent / "worktrees" not in p.parents]
        self.assertIn(self.db, kept)
        found = [p for p in kept if SECRET.encode() in p.read_bytes() or SECRET in p.name]
        configured = self.sql("SELECT count(*) FROM config_revisions WHERE inputs_json LIKE ?", f"%{SECRET}%")[0][0]  # this test wrote it in its own command: that is what a person approves
        self.assertEqual((configured, {p.name.partition(".db")[0] for p in found}), (1, {"greenlight"}))
        for table, column in (("events", "record_json"), ("checkpoints", "record_json"), ("verification_ends", "result_json"), ("confirmations", "reason")):
            self.assertEqual(self.sql(f"SELECT count(*) FROM {table} WHERE {column} LIKE ?", f"%{SECRET}%"), [(0,)], table)

    def test_no_real_host_does_any_of_it(self):
        """Shadow mode: nothing to run anything with, and no approval that could be used."""
        unittest.mock.patch.stopall()
        self.assertIsNone(verification.runner())
        self.assertIsNone(eligibility.sources())

    def test_without_a_runner_nothing_begins(self):
        with self.implemented(check()) as (h, run_id, _):
            for host, words in ((None, "nothing to run checks with"), (verification.Runner({"bash": "/bin/bash"}, {}), "no program for 'sh'")):
                self.host = host
                self.assertEqual(self.next(h, run_id)["next"], "verify")
                with self.nothing(), self.assertRaisesRegex(verification.NotSetUp, words):
                    self.verify(h, run_id)
            bad = self.tmp / "sh"
            bad.write_text("#!/bin/sh\n")
            bad.chmod(0o777)
            self.host = verification.Runner({"sh": str(bad)}, {})
            with self.nothing(), self.assertRaisesRegex(RuntimeError, "can be changed by other users"):
                self.verify(h, run_id)
            self.nothing_left(run_id)

    def test_nothing_says_what_shows_a_criterion(self):
        """A ticket that says `none`, or a claim from before tickets said it: then every criterion is UNKNOWN, whatever passed."""
        self.shows = {}
        with self.implemented(check()) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id)), ("inconclusive", {"unit": PASS}, {"AC1": UNKNOWN, "AC2": UNKNOWN}))
            self.assertEqual(self.kinds(h, run_id), ["IMPLEMENTED"])

    def test_before_there_is_any_work(self):
        self.configure(check())
        with self.working() as (h, run_id, _):
            self.assertEqual(self.next(h, run_id)["next"], "implement")
            with self.nothing(), self.assertRaisesRegex(registry.Conflict, "is implement"):
                self.verify(h, run_id)

    def test_no_checks(self):
        with self.implemented() as (h, run_id, _):
            self.assertIsNone(verification.manifest(h, h.run(run_id), checkpoints.observed(h, h.run(run_id), self.env), (self.host, []))["configuration"]["skills_hash"])
            self.assertEqual(self.said(self.verify(h, run_id)), ("inconclusive", {}, {"AC1": UNKNOWN, "AC2": UNKNOWN}))


class Results(Verifying):
    """AC3: whatever is not a success is none, and is never written down as one."""

    def of(self, *todo, **kw):
        with self.implemented(*todo, **kw) as (h, run_id, _):
            v = self.verify(h, run_id)
            self.nothing_left(run_id)
            self.assertEqual("VERIFIED" in self.kinds(h, run_id), v["end"]["status"] == "pass")
            self.after = self.next(h, run_id)
            h.release(run_id, "abandoned")
        self.wrong = {"web": {"ticket": policy.digest(["another", run_id])}}
        return v

    def reason(self, v, name="unit"):
        return next(c["reason"] for c in v["end"]["checks"] if c["id"] == name)

    def test_a_failure(self):
        v = self.of(sh("unit", "exit 1"), sh("lint", "true"))
        self.assertEqual((self.said(v), self.reason(v)), (("fail", {"lint": PASS, "unit": FAIL}, {"AC1": FAIL, "AC2": FAIL}), "it ended with an error"))
        self.assertEqual((self.after["phase"], self.after["next"]), ("VERIFYING", "person"))

    def test_what_says_nothing(self):
        big = f'(echo "{junit(1)}"; head -c 200000 /dev/zero | tr "\\000" " ") > {{evidence}}/report.xml'
        every = {"it takes too long": (sh("late", "exec sleep 30", timeout_s=1), "its time was over"), "it takes too long, and ends well when it is asked to": (sh("asked", "trap 'exit 0' TERM; sleep 30 & wait", timeout_s=1), "its time was over"), "something ends it": (sh("killed", "kill -9 $$"), "something ended it"), "there is no such program": (sh("gone", "exec /nonexistent"), "it was not started"),
                 "it prints without end": (sh("loud", "head -c 300000 /dev/zero; exec sleep 30"), "it printed too much"), "no report": (sh("no-report", "true", adapter="tests"), "no report"), "its report is a link": (sh("link", f'echo "{junit(1)}" > x; ln -s $PWD/x {{evidence}}/report.xml', adapter="tests"), "no report"),
                 "its report is too long": (sh("long", big, adapter="tests"), "no report"), "its report is a pipe": (sh("pipe", "mkfifo {evidence}/report.xml", adapter="tests"), "no report"), "its directory is not there": (check("nowhere", cwd="code/none"), "is not there"),
                 "its directory is a file": (check("file", cwd="run.sh"), "is not there"), "a report that is as long as it can be": (sh("fits", big.replace("200000", "50000"), adapter="tests"), "")}
        self.shows = {"AC1": ["fits"], "AC2": ["fits", "late"]}
        with unittest.mock.patch.object(verification, "MOST", 100_000), unittest.mock.patch.object(attempts, "BYTES", 100_000):
            v = self.of(*(c for c, _ in every.values()))
        for what, (c, reason) in every.items():
            with self.subTest(what):
                self.assertEqual(self.said(v)[1][c["id"]], UNKNOWN if reason else PASS)
                self.assertIn(reason, self.reason(v, c["id"]))
        self.assertEqual((self.said(v)[0], self.said(v)[2]), ("inconclusive", {"AC1": PASS, "AC2": UNKNOWN}))
        self.assertEqual((self.after["phase"], self.after["next"]), ("VERIFYING", "verify"))  # it can be tried again

    def test_a_skipped_test(self):
        self.assertEqual(self.said(self.of(sh("unit", f"echo \"{junit(2, 0, 1)}\" > {{evidence}}/report.xml", adapter="tests"))), ("skip", {"unit": SKIPPED}, {"AC1": SKIPPED, "AC2": SKIPPED}))

    def test_each_criterion_has_its_own(self):
        self.shows = {"AC1": ["a"], "AC2": ["b"]}
        self.assertEqual(self.said(self.of(sh("a", "true"), sh("b", "exit 2")))[2], {"AC1": PASS, "AC2": FAIL})

    def test_pictures_of_before_and_after(self):
        """AC4: the one before is of the commit that the work began with. That they are there shows no criterion."""
        self.shows = {"AC1": ["unit", "look"], "AC2": ["unit"]}
        for n, name in ((0, "old"), (255, "new")):
            (self.tmp / "checks" / name).write_bytes(png(colour=n))
        v = self.of(check(), sh("look", "test -f code/new.txt && cp $HOME/new {evidence}/picture.png || cp $HOME/old {evidence}/picture.png", adapter="pictures"))
        self.assertEqual(self.said(v)[0], "pass")
        result, before, after = next(c["evidence"] for c in v["end"]["checks"] if c["id"] == "look")
        run_id = v["run_id"]
        self.assertEqual([(e["kind"], e["commit"], (self.evidence(run_id) / e["sha256"][7:]).read_bytes()) for e in (before, after)], [("before", self.bases["web"], png()), ("after", v["manifest"]["head_sha"], png(colour=255))])
        record = json.loads((self.evidence(run_id) / result["sha256"][7:]).read_bytes())
        self.assertEqual(([s["commit"] for s in record["sessions"]], record["facts"]["same"]), ([self.bases["web"], v["manifest"]["head_sha"]], False))
        self.shows = {"AC1": ["look"], "AC2": ["unit"]}
        v = self.of(check(), sh("look", "cp $HOME/new {evidence}/picture.png", adapter="pictures"), sh("new-only", "test -f code/new.txt && cp $HOME/new {evidence}/picture.png", adapter="pictures"), sh("text", f"echo {SECRET} > {{evidence}}/picture.png", adapter="pictures"))
        self.assertEqual(self.said(v), ("inconclusive", {"look": PASS, "new-only": UNKNOWN, "text": UNKNOWN, "unit": PASS}, {"AC1": UNKNOWN, "AC2": PASS}))
        self.assertEqual([len(c["evidence"]) for c in v["end"]["checks"]], [3, 1, 1, 1])  # what is no picture is not kept as one

    def test_its_time_is_the_one_of_the_ticket(self):
        """All of the checks together have no more than an attempt has."""
        now = itertools.chain([time.monotonic() - 57], iter(time.monotonic, None))  # when it began, for the clock that counts it
        copies, real = [], worktrees.copy
        with unittest.mock.patch.object(verification, "time", unittest.mock.Mock(monotonic=lambda: next(now))), unittest.mock.patch.object(worktrees, "copy", lambda *a: copies.append(1) or real(*a)):
            v = self.of(sh("a", "true"), sh("b", "exec sleep 8", timeout_s=30), sh("unit", "touch $HOME/ran", timeout_s=30), task_timeout_s=60)
        self.assertEqual({c["reason"] for c in v["end"]["checks"] if c["id"] != "a"}, {"its time was over"})
        self.assertFalse((self.tmp / "checks/ran").exists())  # nothing begins when nothing is left of it
        self.assertLess(len(copies), 3)  # nor is anything copied for it
        later = [0]  # and when it is over while a copy is made
        with unittest.mock.patch.object(verification, "time", unittest.mock.Mock(monotonic=lambda: time.monotonic() + later[0])), unittest.mock.patch.object(worktrees, "copy", lambda *a: later.__setitem__(0, 4000) or real(*a)):
            self.assertEqual(self.reason(self.of(sh("unit", "touch $HOME/ran"))), "its time was over")
        self.assertFalse((self.tmp / "checks/ran").exists())


class Copies(Verifying):
    """AC5: what is verified is the commit, and nothing that only this worktree has."""

    def test_only_what_is_in_the_commit(self):
        with self.implemented(sh("unit", "test ! -e a.log && test ! -e .git && test $(ls -A .. | wc -l) -eq 2 && test $(cat code/a.txt) = changed && test -L link && test -x run.sh && test ! -e left; e=$?; touch left; echo spoiled > code/a.txt; exit $e"), sh("zz", "test ! -e left && test $(cat code/a.txt) = changed"),
                              work=(WORK, COMMIT, "echo x > a.log")) as (h, run_id, where), self.nothing_moves(where):
            self.assertEqual(self.said(self.verify(h, run_id))[:2], ("pass", {"unit": PASS, "zz": PASS}))
        self.assertFalse(self.mark.exists())  # no program that the operator's repository names

    def test_what_a_check_leaves_behind_is_deleted(self):
        with self.implemented(sh("unit", "mkdir -p a/b; echo x > a/b/c; ln -s / a/out; chmod 500 a/b; chmod 0 a; chmod 0 ..")) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id))[0], "pass")
            self.nothing_left(run_id)

    def test_a_commit_that_is_not_what_its_name_says(self):
        """A worker writes the .git of its worktree. What is there under the name of a commit, of a directory or of a file has to be that, to the byte: also where git takes two for the same."""
        other = "p=$(git rev-parse {of}); f=.git/objects/$(echo $p | cut -c1-2)/$(echo $p | cut -c3-); chmod u+w $f; n=$(git rev-parse {by}); cp -f .git/objects/$(echo $n | cut -c1-2)/$(echo $n | cut -c3-) $f"
        for what, of, by in (("a file", "HEAD:code/new.txt", "HEAD:code/more.txt"), ("a file with other ends of its lines", "HEAD:code/new.txt", "$(printf 'new\\r\\n' | git hash-object -w --stdin --no-filters)"), ("a directory", "HEAD:code", "HEAD~1:code"), ("a commit", "HEAD", "HEAD~1")):
            with self.subTest(what), self.implemented(check(), work=(WORK, COMMIT, "echo more > code/more.txt", COMMIT)) as (h, run_id, where):
                proof, ran = checkpoints.observed(h, h.run(run_id), self.env), self.tmp / "checks/ran"
                self.git("rev-parse", "HEAD", cwd=where)
                subprocess.run(["/bin/sh", "-c", other.format(of=of, by=by)], cwd=where, env={"PATH": self.host.env["PATH"]}, check=True)
                with self.assertRaises(worktrees.WorktreeError):
                    worktrees.copy(h, h.run(run_id), proof.git["head_sha"], self.env)
                self.assertFalse(ran.exists())
                self.nothing_left(run_id)
                h.release(run_id, "abandoned")
                self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_it_is_as_git_checks_the_commit_out(self):
        """The rules for line ends are a part of the commit. Those that a worker wrote in its .git are none of it."""
        attributes = "printf '*.bat text eol=crlf\\n*.id ident\\n*.wide working-tree-encoding=UTF-32\\n' > .gitattributes; echo '$Id$' > code/x.id; printf wide | iconv -f UTF-8 -t UTF-32 > code/x.wide; printf 'one\\n' > code/x.bat; printf 'one\\n' > code/x.sh"
        (self.tmp / "home/.config/git").mkdir(parents=True)
        (self.tmp / "home/.config/git/attributes").write_text("*.sh text eol=crlf\n")  # nor those of the operator
        with self.implemented(sh("unit", "test $(wc -c < code/x.bat) -eq 5 && test $(wc -c < code/x.sh) -eq 4 && test $(wc -c < code/a.txt) -eq 8 && test \"$(cat code/x.id)\" = '$Id$' && test $(wc -c < code/x.wide) -eq 4"), work=(WORK, attributes, COMMIT, "mkdir -p .git/info; echo '* text eol=crlf' > .git/info/attributes; rm code/a.txt; git checkout -q code/a.txt")) as (h, run_id, where):
            self.assertEqual((where / "code/a.txt").read_bytes(), b"changed\r\n")
            self.assertEqual(self.said(self.verify(h, run_id))[0], "pass")

    def test_two_names_that_can_be_one_on_a_disk(self):
        """Two directories of the commit would be one on most Macs, and nobody else has that."""
        two = "p=$(echo x | git hash-object -w --stdin); printf '100644 blob %s\\ta/x\\n100644 blob %s\\tA/y\\n' $p $p | git update-index --index-info; git commit -q -m two; mkdir -p a; echo x > a/x; echo x > a/y"
        with self.implemented(check(), work=(two,)) as (h, run_id, where):
            head = self.git("rev-parse", "HEAD", cwd=where)
            self.assertEqual(self.git("ls-tree", "-r", "--name-only", head, "a", "A", cwd=where).split(), ["A/y", "a/x"])
            if os.path.exists(where / "CODE"):
                with self.assertRaisesRegex(worktrees.WorktreeError, "takes two names in it for the same"):
                    worktrees.copy(h, h.run(run_id), head, self.env)
            else:
                copied = worktrees.copy(h, h.run(run_id), head, self.env)
                self.assertTrue((copied / "copy/a/x").exists() and (copied / "copy/A/y").exists())
                worktrees.discard(copied)
            self.nothing_left(run_id)

    def test_a_check_that_changes_the_settings_of_the_worktree(self):
        """Git would start what they name, and nobody would look after it. The repository of the test has files with that filter."""
        does = "for w in $HOME/../state/worktrees/*/12-*; do git -C $w config filter.evil.smudge 'touch '$HOME/evil'; cat'; mkdir -p $w/.git/info; echo '*.sh filter=evil' > $w/.git/info/attributes; done"
        with self.implemented(sh("a", does), sh("unit", "touch $HOME/ran")) as (h, run_id, _):
            with self.assertRaisesRegex(worktrees.WorktreeError, "configuration is not the one"):
                self.verify(h, run_id)
            v, = verification.of(h.store.db, run_id)
            self.assertEqual((v["end"]["status"], v["end"]["reason"]), ("inconclusive", "nobody saw it end"))
            self.nothing_left(run_id)
        self.assertFalse((self.tmp / "checks/evil").exists() or self.mark.exists() or (self.tmp / "checks/ran").exists())

    def test_a_link_in_the_place_of_a_copy(self):
        """What it leads to is of somebody else."""
        theirs = self.tmp / "theirs"
        (theirs / "a").mkdir(parents=True)
        (theirs / "a").chmod(0o500)
        (self.tmp / "copy").symlink_to(theirs)
        worktrees.discard(self.tmp / "copy")
        self.assertEqual(((theirs / "a").stat().st_mode & 0o777, (self.tmp / "copy").is_symlink()), (0o500, True))
        (self.tmp / "other").mkdir()
        (self.tmp / "other" / "in-it").symlink_to(theirs / "a")
        worktrees.discard(self.tmp / "other")
        self.assertEqual(((theirs / "a").stat().st_mode & 0o777, (self.tmp / "other").exists()), (0o500, False))

    def test_whoever_is_gone_while_a_copy_is_made(self):
        """All that was written for it is in one place, and the next one deletes that."""
        with self.implemented(check()) as (h, run_id, where):
            real, run = worktrees._git, h.run(run_id)
            head = checkpoints.observed(h, run, self.env).git["head_sha"]
            for last in ("-c", "read-tree", "checkout-index"):  # the first one gets the commit
                def its(h_, at, args, *a, **kw):
                    if args[0] == last:
                        raise KeyboardInterrupt
                    return real(h_, at, args, *a, **kw)
                with self.subTest(last):
                    with unittest.mock.patch.object(worktrees, "_git", its), self.assertRaises(KeyboardInterrupt):
                        worktrees.copy(h, run, head, self.env)
                    self.assertEqual([p.name[:len(where.name) + 12] for p in where.parent.iterdir() if p != where], [f".{where.name}.verifying-"])
                    worktrees.discard_all(h, run)
                    self.nothing_left(run_id)

    def test_a_link_in_the_place_of_its_directory(self):
        """It could lead anywhere."""
        with self.implemented(sh("unit", "touch $HOME/ran", cwd="out/etc"), work=("ln -s / out", COMMIT)) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id))[0], "inconclusive")
        self.assertFalse((self.tmp / "checks/ran").exists())

    def test_a_commit_that_does_not_fit_on_the_disk(self):
        """One file can have any number of names in a tree."""
        with self.implemented(check(), work=("mkdir big; head -c 3000000 /dev/zero > big/0; for i in 1 2 3 4 5 6 7 8 9; do cp big/0 big/$i; done", COMMIT)) as (h, run_id, _):
            run, head = h.run(run_id), checkpoints.observed(h, h.run(run_id), self.env).git["head_sha"]
            with unittest.mock.patch.object(statefiles, "free", lambda where: statefiles.SPARE + 90_050_000), self.assertRaisesRegex(worktrees.Unavailable, "no room on the disk for a copy"):
                worktrees.copy(h, run, head, self.env)
            self.nothing_left(run_id)
            with unittest.mock.patch.object(statefiles, "free", lambda where: statefiles.SPARE + 93_000_000):  # three times: as an object, and with longer ends of lines
                worktrees.discard(worktrees.copy(h, run, head, self.env))
                (self.place(run_id) / ".github").mkdir()
                (self.place(run_id) / ".github" / "more").write_bytes(bytes(2_000_000))  # then there is no room, and that is known before
                real, ran = worktrees._git, []
                with unittest.mock.patch.object(worktrees, "_git", lambda h_, at, args, *a, **kw: (ran.append(args[0]), real(h_, at, args, *a, **kw))[1]), self.assertRaisesRegex(worktrees.Unavailable, "no room on the disk for a copy"):
                    worktrees.copy(h, run, None, self.env)
                self.assertNotIn("add", ran)
                self.nothing_left(run_id)

    def test_work_that_is_not_committed(self):
        """AC5: that says what it would be, and is never a verification: there is no commit that it could be of."""
        for what, work, fails in (("nothing is", (WORK,), False), ("a part is", ("echo new > code/new.txt", COMMIT, "echo changed > code/a.txt"), False), ("one new file is not, and it fails", ("echo changed > code/a.txt", COMMIT, "echo new > code/new.txt"), True)):
            with self.subTest(what), self.implemented(sh("unit", f"test $(cat code/a.txt) = changed && test $(cat code/new.txt) = {'other' if fails else 'new'}"), work=work) as (h, run_id, where), self.nothing_moves(where):
                v, result, status = self.verify(h, run_id), FAIL if fails else PASS, "fail" if fails else "inconclusive"
                self.assertEqual((self.said(v), v["end"]["reason"], v["manifest"]["head_sha"]), ((status, {"unit": result}, {"AC1": result, "AC2": result}), "the work is not committed", None))
                self.assertEqual((self.kinds(h, run_id), self.told("gate.decision", run_id)[0]["mode"], self.told("gate.decision", run_id)[0]["status"]), (["IMPLEMENTED"], "diagnosis", status))
                self.assertEqual({e["commit"] for c in v["end"]["checks"] for e in c["evidence"]}, {None})
                self.assertNotIn("VERIFYING", [p[1] for p in self.phases(run_id)])
                self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "IMPLEMENTED", "next": "person"})  # to ask again gives nothing else
                with self.assertRaisesRegex(registry.Conflict, "is person"):
                    self.verify(h, run_id, 2)
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}


class Stale(Verifying):
    """AC5, AC7: it is good for exactly what it was made of, and for as long as its evidence is what it was."""

    @contextlib.contextmanager
    def verified(self, *todo, **kw):
        with self.implemented(*(todo or (check(),)), **kw) as (h, run_id, where):
            self.assertEqual(self.said(self.verify(h, run_id))[0], "pass")
            self.assertEqual(self.next(h, run_id)["next"], "review")
            yield h, run_id, where

    def test_the_work(self):
        with self.verified() as (h, run_id, where):
            last = self.next(h, run_id)["checkpoint"]
            for what, change, back in (("a file", lambda: (where / "code/a.txt").write_text("by hand\n"), lambda: self.git("checkout", "-q", "code/a.txt", cwd=where)), ("a new one", lambda: (where / "more").write_text(""), lambda: (where / "more").unlink()),
                                       ("another commit", lambda: self.git("commit", "-q", "--allow-empty", "-m", "x", cwd=where), lambda: self.git("reset", "-q", "--soft", "HEAD~1", cwd=where))):
                with self.subTest(what):
                    change()
                    self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next", "attempt")}, {"phase": "IMPLEMENTING", "next": "implement", "attempt": 2})
                    self.assertEqual(self.phases(run_id)[-1], ("VERIFYING", "IMPLEMENTING", journal.CHANGED))
                    with self.assertRaisesRegex(registry.Conflict, "is implement"):
                        self.verify(h, run_id, 2)
                    back()
                    self.assertEqual(self.next(h, run_id), {"phase": "VERIFYING", "next": "review", "attempt": None, "checkpoint": last})
                    self.assertEqual(self.phases(run_id)[-2:], [("IMPLEMENTING", "IMPLEMENTED", journal.RESTORED), ("IMPLEMENTED", "VERIFYING", journal.OF_THIS)])

    def test_an_attempt_that_begins_on_changed_work_says_so(self):
        with self.verified() as (h, run_id, where):
            (where / "code/a.txt").write_text("by hand\n")
            self.implement(h, run_id, "echo more > code/more.txt", COMMIT, number=2)
            self.assertEqual(self.phases(run_id)[-3:], [("VERIFYING", "IMPLEMENTING", journal.CHANGED), ("IMPLEMENTING", "IMPLEMENTING", "attempt 2 began"), ("IMPLEMENTING", "IMPLEMENTED", "attempt 2 implemented it")])

    def test_everything_else_that_it_depends_on(self):
        """Each of them alone. What is as it was holds again, but for a configuration that was changed and changed back: that is another revision."""
        def program(text):
            p = self.tmp / "sh"
            p.write_text(text)
            p.chmod(0o755)
            return verification.Runner({"sh": str(p)}, self.host.env)
        with self.verified() as (h, run_id, _):
            before = self.host, dict(self.env)
            wrapper = {**self.env, "HEAVY_WRAPPER": "/usr/bin/env A=1"}
            for what, change in (("another environment", lambda: setattr(self, "host", self.host._replace(env={**self.host.env, "X": "1"}))), ("another program", lambda: setattr(self, "host", program("#!/bin/sh\nexit 0\n"))), ("the same name, and another content", lambda: setattr(self, "host", program("#!/bin/sh\nexit 1\n"))),
                                 ("no program", lambda: setattr(self, "host", self.host._replace(programs={}))), ("the same program, under another name", lambda: (shutil.copy("/bin/sh", self.tmp / "other"), setattr(self, "host", self.host._replace(programs={"sh": str(self.tmp / "other")})))), ("no runner", lambda: setattr(self, "host", None)), ("a wrapper", lambda: setattr(self, "env", wrapper)),
                                 ("other rules", lambda: self.enterContext(unittest.mock.patch.object(checks, "RULES", checks.RULES - 1)))):
                with self.subTest(what):
                    change()
                    self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "IMPLEMENTED", "next": "verify"})
                    self.assertEqual(self.phases(run_id)[-1], ("VERIFYING", "IMPLEMENTED", journal.OVER))
                    self.host, self.env = before
                    if what != "other rules":
                        self.assertEqual(self.next(h, run_id)["next"], "review")

    def test_what_shows_a_criterion(self):
        """It is written down when the work is taken, and never changed. If it is another one nevertheless, nothing that was verified by it holds."""
        with self.verified() as (h, run_id, _):
            self.sql("INSERT INTO claim_checks VALUES (NULL, ?, 'AC2', 'lint')", run_id)
            self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "IMPLEMENTED", "next": "verify"})
            self.assertEqual(self.said(self.verify(h, run_id, 2)), ("inconclusive", {"unit": PASS}, {"AC1": PASS, "AC2": UNKNOWN}))

    def test_a_configuration_that_was_changed_and_changed_back(self):
        """Its digest is the same. Whoever changed it wanted something else meanwhile."""
        with self.verified() as (h, run_id, _):
            text, = self.sql("SELECT inputs_json FROM config_revisions WHERE project_id = ? ORDER BY revision DESC LIMIT 1", self.ids["web"])[0]
            before = self.next(h, run_id)
        with self.store() as s:
            rec, inputs = s.get_config("web")
            for change in ({**inputs, "overrides": {**inputs["overrides"], "restrict": {**inputs["overrides"]["restrict"], "limits": {"max_attempts": 1}}}}, inputs):
                with s.tx():  # `config apply` refuses the way back: that needs a person (P2)
                    s._write_config(s.get("web"), change)
        self.assertEqual(self.sql("SELECT inputs_json FROM config_revisions WHERE project_id = ? ORDER BY revision DESC LIMIT 1", self.ids["web"])[0], (text,))
        with self.at("web") as h:
            h.reconcile()
            now = self.next(h, run_id)
            self.assertEqual((before["next"], now["phase"], now["next"]), ("review", "IMPLEMENTED", "verify"))
            self.assertEqual(self.said(self.verify(h, run_id, 2))[0], "pass")
            self.assertEqual((self.kinds(h, run_id), self.next(h, run_id)["next"]), (["IMPLEMENTED", "VERIFIED", "INTERRUPTED", "VERIFIED"], "review"))

    def test_evidence_that_is_not_what_it_was(self):
        """AC7: then nothing is verified any more, and it can be done again."""
        (self.tmp / "checks/new").write_bytes(png())
        with self.verified(check(), sh("look", "cp $HOME/new {evidence}/picture.png", adapter="pictures"), max_attempts=3) as (h, run_id, _):
            files = sorted(self.evidence(run_id).iterdir())
            self.assertEqual(len(files), 3)  # two results, and one picture that was there before and after
            run, v = h.run(run_id), verification.of(h.store.db, run_id)[0]
            for what, change in (("a picture less", lambda e: e.pop()), ("the other way round", lambda e: (e[1].update(kind="after"), e[2].update(kind="before"))), ("of another commit", lambda e: e[1].update(commit="1" * 40)), ("the result of another commit", lambda e: e[0].update(commit="1" * 40)), ("no evidence", lambda e: e.clear())):
                with self.subTest(what):
                    other = json.loads(json.dumps(v))
                    change(other["end"]["checks"][0]["evidence"])
                    self.assertEqual((other["end"]["checks"][0]["id"], verification.whole(h.store, run, other)), ("look", False))
            for f in files:
                data = f.read_bytes()
                for what, do in (("changed", lambda: f.write_bytes(data[:-1] + b" ")), ("longer", lambda: f.write_bytes(data + b" ")), ("empty", lambda: f.write_bytes(b"")), ("gone", f.unlink), ("a link", lambda: (f.rename(f"{f}.x"), f.symlink_to(f"{f}.x"))), ("a directory", lambda: (f.unlink(), f.mkdir()))):
                    with self.subTest(what, file=files.index(f)):
                        do()
                        self.assertFalse(verification.whole(h.store, run, v))
                        if f.is_dir() and not f.is_symlink():
                            f.rmdir()
                        for x in (f, pathlib.Path(f"{f}.x")):
                            x.unlink(missing_ok=True)
                        f.write_bytes(data)
                        self.assertTrue(verification.whole(h.store, run, v))
            f, = (f for f in files if f.read_bytes() == png())
            f.write_bytes(b"x")
            self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "IMPLEMENTED", "next": "verify"})
            self.assertEqual(self.phases(run_id)[-1], ("VERIFYING", "IMPLEMENTED", journal.OVER))
            self.assertEqual(self.said(self.verify(h, run_id, 2))[0], "pass")
            self.assertEqual((self.next(h, run_id)["next"], f.read_bytes(), self.kinds(h, run_id)), ("review", png(), ["IMPLEMENTED", "VERIFIED", "VERIFIED"]))

    def test_what_is_kept_of_another_one_is_none_of_it(self):
        """AC7: the result of another verification, run or project, with all of its digests right."""
        with self.verified() as (h, run_id, _):
            mine, v = h.run(run_id), verification.of(h.store.db, run_id)[0]
        self.reconcile()
        with self.verified(alias="api") as (h, other, _):
            theirs = verification.of(h.store.db, other)[0]
            for f in self.evidence(other, "api").iterdir():
                (self.evidence(run_id) / f.name).write_bytes(f.read_bytes())
            taken = {**v, "end": {**v["end"], "checks": theirs["end"]["checks"]}}
            self.assertEqual([verification.whole(h.store, r, x) for r, x in ((mine, v), (h.run(other), theirs), (mine, taken), (mine, theirs), (h.run(other), v))], [True, True, False, False, False])

    def test_a_disk_that_does_not_answer(self):
        """That says nothing about the evidence."""
        with self.verified() as (h, run_id, _):
            real = os.open
            for what in ("evidence", "[0-9a-f]{64}"):
                def broken(path, *a, **kw):
                    if re.fullmatch(what, str(path)):
                        raise OSError(5, "Input/output error")
                    return real(path, *a, **kw)
                with self.nothing(), unittest.mock.patch.object(os, "open", broken), self.assertRaises(worktrees.Unavailable):
                    self.next(h, run_id)
            self.assertEqual(self.next(h, run_id)["next"], "review")

    def test_evidence_that_is_gone_before_it_ended(self):
        """What passed is written down with all that it is made of, or it did not pass."""
        (self.tmp / "checks/new").write_bytes(png())
        self.shows = {"AC1": ["unit", "a-look"], "AC2": ["unit"]}
        with self.implemented(sh("a-look", "cp $HOME/new {evidence}/picture.png", adapter="pictures"), sh("unit", "for f in $HOME/../state/artifacts/*/*/evidence/*; do grep -q verification-result $f || rm $f; done")) as (h, run_id, _):
            v = self.verify(h, run_id)
            self.assertEqual((self.said(v), self.kinds(h, run_id)), (("inconclusive", {"a-look": UNKNOWN, "unit": PASS}, {"AC1": UNKNOWN, "AC2": PASS}), ["IMPLEMENTED"]))  # nor does its criterion pass
            self.assertEqual(v["end"]["checks"][0]["reason"], "something that it depends on was changed meanwhile")

    def test_a_failure_whose_evidence_is_gone(self):
        """It did fail."""
        with self.implemented(sh("a", "exit 1"), sh("unit", "rm $HOME/../state/artifacts/*/*/evidence/*")) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id))[:2], ("fail", {"a": FAIL, "unit": PASS}))

    def test_what_is_no_file(self):
        os.mkfifo(self.tmp / "pipe")
        (self.tmp / "file").write_bytes(b"x")
        with worktrees._held(self.tmp) as where:
            self.assertEqual([verification._taken(where, n, 10) for n in ("pipe", "checks", "none", "file")], [None, None, None, b"x"])

    def test_a_link_in_the_place_of_a_directory_for_evidence(self):
        """What is somewhere else was not made by this check, and nothing is written there."""
        there = self.tmp / "checks/there"
        there.mkdir()
        (there / "report.xml").write_text(junit(3))
        with self.implemented(sh("unit", "rmdir {evidence} && ln -s $HOME/there {evidence}", adapter="tests")) as (h, run_id, _):
            self.assertEqual(self.said(self.verify(h, run_id))[0], "inconclusive")
        self.wrong = {"web": {"ticket": policy.digest(["another"])}}
        with self.at("web") as h:
            h.reconcile()
            h.release(run_id, "abandoned")
        kept = "for d in $HOME/../state/artifacts/*/*/evidence; do rm -rf $d; ln -s $HOME/there $d; done"
        with self.implemented(sh("a", kept), check()) as (h, run_id, _):
            with self.assertRaises(OSError):
                self.verify(h, run_id)
        self.assertEqual([p.name for p in there.iterdir()], ["report.xml"])

    def test_a_link_on_the_way_to_the_evidence(self):
        """A run whose directory leads to another one has none of its own."""
        with self.verified() as (h, run_id, _):
            run, v, mine = h.run(run_id), verification.of(h.store.db, run_id)[0], self.artifacts(run_id)
            for what in (mine, mine.parent, mine.parent.parent):
                with self.subTest(what.name[:4]):
                    what.rename(f"{what}.x")
                    what.symlink_to(f"{what}.x")
                    self.assertFalse(verification.whole(h.store, run, v))
                    with self.assertRaises(OSError):
                        verification._keep(h.store, run, "result", None, b"x")
                    what.unlink()
                    pathlib.Path(f"{what}.x").rename(what)
            f, = self.evidence(run_id).iterdir()
            (self.tmp / "another-name").hardlink_to(f)
            self.assertFalse(verification.whole(h.store, run, v))
            (self.tmp / "another-name").unlink()
            self.assertTrue(verification.whole(h.store, run, v))

    def test_a_host_that_gives_something_else_meanwhile(self):
        """What is written down is what runs, and what was tried before is held against that."""
        with self.implemented(sh("unit", "exit $N")) as (h, run_id, _):
            fails, other = (self.host._replace(env={**self.host.env, "N": n}) for n in "10")
            self.host = fails
            self.assertEqual(self.said(self.verify(h, run_id))[0], "fail")
            asked = iter([fails, other, other, other])
            with unittest.mock.patch.object(verification, "runner", lambda: next(asked, other)), self.assertRaisesRegex(registry.Conflict, "is person"):
                self.verify(h, run_id, 2)
            self.assertEqual(self.sql("SELECT count(*) FROM verifications"), [(1,)])
            self.host = other
            asked = iter([other, other])  # when it began, and when it was asked what comes next
            with unittest.mock.patch.object(verification, "runner", lambda: next(asked, fails)):
                v = self.verify(h, run_id, 2)
            self.assertEqual((v["end"]["status"], v["end"]["reason"], self.said(v)[1]), ("inconclusive", "something that it depends on was changed meanwhile", {"unit": PASS}))

    def test_a_configuration_that_was_another_one_before(self):
        with self.implemented(check()) as (h, run_id, _):
            self.configure(check(), sh("lint", "true"))
            with self.assertRaisesRegex(registry.RegistryError, "is not the one of the claim"):
                self.verify(h, run_id)
            self.assertEqual(self.sql("SELECT count(*) FROM verifications"), [(0,)])

    def test_what_changes_in_the_last_moment(self):
        """What passed is written down by who has the run, and for the configuration that is there then."""
        for what, change, error in (("it is late", lambda: setattr(self, "clock", self.clock + 2 * leases.SECONDS), leases.Stale), ("the configuration was written anew", lambda: self.configure(check()), registry.RegistryError)):
            real, ran = verification._end, []
            with self.subTest(what), self.implemented(check()) as (h, run_id, _):
                with unittest.mock.patch.object(verification, "_end", lambda *a: (ran or change(), ran.append(1), real(*a))), self.assertRaises(error):
                    self.verify(h, run_id)
                self.assertEqual((verification.of(h.store.db, run_id)[0]["end"]["reason"], self.kinds(h, run_id)), ("nobody saw it end", ["IMPLEMENTED"]))
                h.reconcile()
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_a_configuration_that_is_another_one_meanwhile(self):
        """Then no other check of the old one begins."""
        with self.implemented(sh("a", "true"), sh("unit", "touch $HOME/ran")) as (h, run_id, _):
            real, ran = verification._session, []

            def its(*a):
                if ran:
                    self.configure(sh("a", "true"))
                ran.append(1)
                return real(*a)
            with unittest.mock.patch.object(verification, "_session", its), self.assertRaisesRegex(registry.RegistryError, "is not the one of the claim"):
                self.verify(h, run_id)
            self.assertEqual((verification.of(h.store.db, run_id)[0]["end"]["status"], (self.tmp / "checks/ran").exists()), ("inconclusive", False))

    def test_a_program_that_is_another_one_meanwhile(self):
        """What it was is there again in the end. What ran in between was something else, so it did not run."""
        tool = self.tmp / "tool"
        tool.write_text("#!/bin/sh\nexit 1\n")
        tool.chmod(0o755)
        self.host = verification.Runner({"sh": "/bin/sh", "tool": str(tool)}, self.host.env)
        self.shows = {"AC1": ["b"], "AC2": ["b"]}
        there = f"{tool}"
        with self.implemented(sh("a", f"cp {there} $HOME/tool", f"printf '#!/bin/sh\\ntouch %s/ran\\n' $HOME > {there}"), check("b", argv=("tool",)), sh("c", f"cat $HOME/tool > {there}")) as (h, run_id, _):
            v = self.verify(h, run_id)
            self.assertEqual({c["id"]: (c["result"], c["reason"]) for c in v["end"]["checks"] if c["id"] != "a"}["b"], (UNKNOWN, "something that it depends on was changed meanwhile"))
            self.assertNotEqual(v["end"]["status"], "pass")
        self.assertFalse((self.tmp / "checks/ran").exists())

    def test_a_record_that_does_not_add_up(self):
        """AC7: then none of the checkpoints is used."""
        with self.verified() as (h, run_id, _):
            pass
        whole = self.saved()
        triggers = [f"DROP TRIGGER IF EXISTS {t}_no_{op}" for t in ("verifications", "verification_ends") for op in ("update", "delete", "replace")]

        def manifest(change):
            text, = self.sql("SELECT manifest_json FROM verifications")[0]
            doc = json.loads(text)
            change(doc)
            return [("UPDATE verifications SET manifest_json = ?, manifest_hash = ?", (json.dumps(doc, sort_keys=True), policy.digest(doc)))]

        def result(change):
            text, = self.sql("SELECT result_json FROM verification_ends")[0]
            doc = json.loads(text)
            change(doc)
            return [("UPDATE verification_ends SET result_json = ?", (json.dumps(doc, sort_keys=True),))]
        for what, how in {
                "another manifest under its digest": lambda: ["UPDATE verifications SET manifest_json = replace(manifest_json, 'unit', 'other')"], "another digest": lambda: [f"UPDATE verifications SET manifest_hash = 'sha256:{'1' * 64}'"], "of another commit": lambda: manifest(lambda d: d.update(head_sha="1" * 40)),
                "of other work": lambda: manifest(lambda d: d.update(fingerprint="sha256:" + "1" * 64)), "of another run": lambda: manifest(lambda d: d.update(run_id="run_" + "0" * 26)), "of an attempt that there was not": lambda: manifest(lambda d: d.update(attempt=2)), "of no commit": lambda: manifest(lambda d: d.update(head_sha=None)),
                "it failed": lambda: ["UPDATE verification_ends SET status = 'fail'"], "a check that failed": lambda: result(lambda d: d["checks"][0].update(result=FAIL)), "a check less": lambda: result(lambda d: d["checks"].clear()), "a check of another kind": lambda: result(lambda d: d["checks"][0].update(adapter="tests")),
                "a reason that nobody knows": lambda: result(lambda d: d.update(reason=SECRET)), "a check with one": lambda: result(lambda d: d["checks"][0].update(reason=SECRET)), "evidence somewhere else": lambda: result(lambda d: d["checks"][0]["evidence"][0].update(sha256="sha256:../../x")), "no JSON": lambda: ["UPDATE verification_ends SET result_json = '{'"],
                "it has no end": lambda: ["DELETE FROM verification_ends"], "it is gone": lambda: ["DELETE FROM verification_ends", "DELETE FROM verifications"], "another number": lambda: ["PRAGMA foreign_keys = OFF", "UPDATE verifications SET number = 2", "UPDATE verification_ends SET number = 2"],
                "its checkpoint is gone": lambda: ["PRAGMA foreign_keys = OFF", "DELETE FROM events WHERE event_id = (SELECT max(event_id) FROM checkpoints)", "DELETE FROM checkpoints WHERE classification = 'VERIFIED'"],
                "its checkpoint says less": lambda: [self.rewritten(lambda d: d["gates"].update(verification="not_run"), classification="VERIFIED")], "the first one says more": lambda: [self.rewritten(lambda d: d["gates"].update(verification="pending"))],
                "something is still pending": lambda: [self.rewritten(lambda d: d["work"].update(pending_criteria=["AC1"]), classification="VERIFIED")], "its review too": lambda: [self.rewritten(lambda d: d["gates"].update(review="pass"), classification="VERIFIED")],
                "its checkpoint is of another commit": lambda: [self.rewritten(lambda d: d["git"].update(head_sha="1" * 40), classification="VERIFIED")]}.items():
            with self.subTest(what):
                self.restore(whole)
                self.tampered(*triggers, *how())
                alone = what in ("another manifest under its digest", "another digest", "of another run", "of no commit", "it failed", "a check that failed", "a check less", "a check of another kind", "a reason that nobody knows", "a check with one", "evidence somewhere else", "no JSON", "another number")  # that needs no checkpoint to be seen
                with self.at("web") as h, self.nothing(), self.assertRaisesRegex(registry.InconsistentRecord, "verification 1 of .* does not add up" if alone else "the checkpoints of .* do not add up"):
                    self.next(h, run_id)
        self.restore(whole)
        for statement in ("UPDATE verifications SET number = 2", "DELETE FROM verifications", "UPDATE verification_ends SET status = 'fail'", "DELETE FROM verification_ends", "INSERT OR REPLACE INTO verification_ends SELECT * FROM verification_ends", "INSERT OR REPLACE INTO verifications SELECT * FROM verifications"):
            with self.assertRaises(Exception, msg=statement) as c:
                self.sql(statement)
            self.assertIn("append-only", str(c.exception))

    def test_a_change_while_it_runs(self):
        """What passed then is not what is there now. What failed did fail."""
        by_hand = "for w in $HOME/../state/worktrees/*/12-*; do echo by hand > $w/code/a.txt; done"
        for what, c, status in (("it passes", sh("unit", by_hand), "inconclusive"), ("it fails", sh("unit", by_hand, "exit 1"), "fail")):
            with self.subTest(what), self.implemented(c) as (h, run_id, _):
                v = self.verify(h, run_id)
                self.assertEqual((v["end"]["status"], v["end"]["reason"], self.kinds(h, run_id)), (status, "something that it depends on was changed meanwhile", ["IMPLEMENTED"]))
                self.assertEqual(self.next(h, run_id)["next"], "implement")
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}


class Again(Verifying):
    """What failed is not asked until it passes."""

    def test_a_failure_is_an_answer(self):
        with self.implemented(sh("unit", "echo x >> $HOME/n; test $(wc -l < $HOME/n) -gt 1"), max_attempts=3) as (h, run_id, where):  # it would pass the second time
            self.assertEqual(self.said(self.verify(h, run_id))[0], "fail")
            self.assertEqual([json.loads(t)["severity"] for t, in self.sql("SELECT record_json FROM events WHERE type = 'gate.decision'")], ["warning"])
            for _ in range(2):
                self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "VERIFYING", "next": "person"})
                with self.nothing(), self.assertRaisesRegex(registry.Conflict, "is person"):
                    self.verify(h, run_id, 2)
            with self.nothing(), self.assertRaisesRegex(registry.Conflict, "implemented it"):  # and what is there is the work of an attempt that is over
                self.implement(h, run_id, number=2)
            (where / "code/a.txt").write_text("somebody looked\n")
            self.assertEqual(self.next(h, run_id)["next"], "implement")
            self.implement(h, run_id, WORK, "echo 2 > code/more.txt", COMMIT, number=2)
            v = self.verify(h, run_id, 2)  # another commit
            self.assertEqual((self.said(v)[0], v["manifest"]["attempt"], self.next(h, run_id)["next"]), ("pass", 2, "review"))

    def leave(self, h, run_id):
        """What is written down of a session is damaged, so nothing proves that nobody is left."""
        its, = self.artifacts(run_id).glob("verification-*.processes")
        its.write_text("{")
        h.quiet(run_id)

    def test_a_failure_before_something_else_went_wrong(self):
        """That Greenlight itself fails after it takes nothing back: it would be asked again, until it passes."""
        real = verification._check
        with self.implemented(sh("a", "exit 1"), check(), max_attempts=3) as (h, run_id, _):  # somebody could still be there, and a person has to look before anything is written down
            with unittest.mock.patch.object(verification, "_check", lambda *a: real(*a) if a[4]["id"] == "a" else self.leave(h, run_id)), self.assertRaises(leases.Alive):
                self.verify(h, run_id)
            self.assertEqual(self.sql("SELECT count(*) FROM verification_ends"), [(0,)])
            h.confirm(run_id, "looked at the process table")
            self.assertEqual(self.next(h, run_id)["next"], "person")
            self.assertEqual(self.said(verification.of(h.store.db, run_id)[0]), ("fail", {"a": FAIL, "unit": UNKNOWN}, {"AC1": UNKNOWN, "AC2": UNKNOWN}))
            h.release(run_id, "abandoned")
        self.wrong = {"web": {"ticket": policy.digest(["another"])}}
        for what, where, error in (("while the next one runs", (attempts, "_supervise"), attempts.Deferred("synthetic")), ("while the work is looked at again", (verification, "_end"), OSError(5, "Input/output error"))):
            real, ran = getattr(*where), []

            def its(*a):
                ran.append(1)
                if len(ran) == (3 if where[1] == "_supervise" else 1):
                    raise error
                return real(*a)
            with self.subTest(what), self.implemented(sh("a", "exit 1"), sh("b", "true"), check()) as (h, run_id, _):
                with unittest.mock.patch.object(*where, its), self.assertRaises(type(error)):
                    self.verify(h, run_id)
                v, = verification.of(h.store.db, run_id)
                self.assertEqual((v["end"]["status"], v["end"]["reason"], v["end"]["checks"][0]["result"], len(v["end"]["checks"][0]["evidence"])), ("fail", "nobody saw it end", FAIL, 1))
                self.assertEqual(v["end"]["checks"][1]["result"], UNKNOWN)  # that it passed is of no use without the others
                self.assertEqual(self.next(h, run_id)["next"], "person")
                self.host = self.host._replace(env={**self.host.env, "X": what})  # another question. What failed for the one before is no answer to it
                with unittest.mock.patch.object(verification, "_check", lambda *_: 1 / 0), self.assertRaises(ZeroDivisionError):
                    self.verify(h, run_id, 2)
                self.assertEqual(verification.of(h.store.db, run_id)[1]["end"]["status"], "inconclusive")
                h.release(run_id, "abandoned")
            self.wrong = {"web": {"ticket": policy.digest(["another", what])}}

    def test_no_answer_can_be_asked_for_again_a_few_times(self):
        with self.implemented(sh("unit", "kill -9 $$"), max_attempts=2) as (h, run_id, _):
            for n, following in ((1, "verify"), (2, "person")):
                self.assertEqual(self.said(self.verify(h, run_id, n))[0], "inconclusive")
                self.assertEqual(self.next(h, run_id)["next"], following)
            with self.nothing(), self.assertRaisesRegex(registry.Conflict, "is person"):
                self.verify(h, run_id, 3)
            self.assertEqual(self.phases(run_id)[-2:], [("IMPLEMENTED", "VERIFYING", "verification 1 began"), ("VERIFYING", "VERIFYING", "verification 2 began")])
            before = self.host
            self.host = self.host._replace(env={**self.host.env, "X": "1"})
            self.assertEqual(self.next(h, run_id)["next"], "verify")  # that is another question
            self.host = before
            self.assertEqual(self.next(h, run_id)["next"], "person")
            self.assertEqual(self.phases(run_id)[-1], ("IMPLEMENTED", "VERIFYING", "there is a verification of exactly this"))  # and not that it passed


class Interrupted(Verifying):
    """AC7: whoever verifies can be gone at any moment."""

    def crash(self, run_id, before):
        """Another process verifies, and is killed when before() says so."""
        def work():
            with self.at("web") as h:
                h.reconcile()
                verification.verify(h, run_id, 1, self.env)
        pid = os.fork()
        if pid == 0:
            with contextlib.suppress(BaseException):
                work()
            os._exit(0)
        try:
            until = time.monotonic() + 20
            while not before():
                self.assertLess(time.monotonic(), until)
                time.sleep(0.02)
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)

    def implemented_by_somebody_else(self, *todo, **limits):
        with self.implemented(*todo, **limits) as (_, run_id, _):
            pass
        return run_id

    def test_the_process_is_killed_while_a_check_runs(self):
        run_id = self.implemented_by_somebody_else(sh("unit", "echo $$ > $HOME/pid; test -e $HOME/again || exec sleep 60"), max_attempts=2)
        its = self.tmp / "checks/pid"
        self.crash(run_id, lambda: its.exists() and its.read_text().strip())
        until = time.monotonic() + 20
        while self.alive(int(its.read_text())):  # the supervisor sees to it
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        while True:  # it has the lock until it is sure that nobody is left
            with contextlib.suppress(leases.Held):
                with self.at("web"):
                    break
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        self.assertEqual(self.sql("SELECT count(*) FROM verification_ends"), [(0,)])
        with self.at("web") as h:
            h.reconcile()
            with self.assertRaisesRegex(registry.RegistryError, "a verification of .* has no end"):
                h.release(run_id, "abandoned")
            now = self.next(h, run_id)
            v, = verification.of(h.store.db, run_id)
            self.assertEqual((now["phase"], now["next"], self.said(v), v["end"]["reason"]), ("VERIFYING", "verify", ("inconclusive", {"unit": UNKNOWN}, {"AC1": UNKNOWN, "AC2": UNKNOWN}), "nobody saw it end"))
            self.nothing_left(run_id)
            (self.tmp / "checks/again").touch()
            self.assertEqual(verification.verify(h, run_id, 1, self.env), ("unchanged", v))
            self.assertEqual(self.said(self.verify(h, run_id, 2))[0], "pass")
            self.assertEqual([p["status"] for p in self.told("gate.decision", run_id)], ["inconclusive", "pass"])
            kept = self.kept(h, run_id)
            self.assertEqual([(ck["classification"], ck["gates"]["verification"]) for ck in kept], [("IMPLEMENTED", "not_run"), ("INTERRUPTED", "not_run"), ("INTERRUPTED", "not_run"), ("VERIFIED", "pass")])

    def test_somebody_who_could_still_be_there(self):
        """That has to be proved, or a person looks. Until then nothing goes on, and the run is not closed."""
        run_id = self.implemented_by_somebody_else(check())
        with self.at("web") as h:
            h.reconcile()
            with self.supervised_with(test_providers.BLIND), self.assertRaises(leases.Alive):
                self.lost(h, run_id)
            for refused in (lambda: self.next(h, run_id), lambda: h.release(run_id, "abandoned"), lambda: self.implement(h, run_id, number=2), lambda: verification.verify(h, run_id, 1, self.env)):
                with self.nothing(), self.assertRaises(leases.Alive):
                    refused()
            self.finish(self.pid_of_lost)
            with self.assertRaises(leases.Alive):
                self.next(h, run_id)
            session, = h.confirm(run_id, "looked at the process table")
            self.assertRegex(session, "^verification-1-[0-9a-f]{16}$")  # so that this is said of no other one
            self.assertEqual(self.next(h, run_id)["next"], "verify")

    def lost(self, h, run_id):
        """A check that leaves somebody behind whom the supervisor does not see."""
        real = attempts._supervise

        def its(h_, run_id_, job):
            job["argv"] = ["/bin/sh", "-c", f"{test_providers.AWAY} $HOME/pid; while ! test -s $HOME/pid; do sleep 0.02; done"]
            return real(h_, run_id_, job)
        with unittest.mock.patch.object(attempts, "_supervise", its):
            try:
                verification.verify(h, run_id, 1, self.env)
            finally:
                self.pid_of_lost = int((self.tmp / "checks/pid").read_text())
                self.who[self.pid_of_lost] = supervisor.table()[self.pid_of_lost][2]

    def test_a_supervisor_that_never_began(self):
        """How the check before it ended is not how this one did."""
        real, ran = attempts._supervise, []
        with self.implemented(sh("a", "true"), check()) as (h, run_id, _):
            with unittest.mock.patch.object(attempts, "_supervise", lambda *a: ran.append(1) or len(ran) == 1 and real(*a)):
                v = self.verify(h, run_id)
            self.assertEqual(({c["id"]: (c["result"], c["reason"]) for c in v["end"]["checks"]}, len(ran)), ({"a": (PASS, ""), "unit": (UNKNOWN, "nobody saw it end")}, 2))

    def test_when_nothing_can_be_written(self):
        """AC6: a verification that passed and its checkpoint are written together, or not at all."""
        with self.implemented(check()) as (h, run_id, _):
            for n, (what, table, when) in enumerate((("its end", "verification_ends", "1"), ("the event of its gate", "events", "NEW.type = 'gate.decision'"), ("its checkpoint", "checkpoints", "NEW.classification = 'VERIFIED'"), ("the event of its checkpoint", "events", "NEW.record_json LIKE '%VERIFIED%'")), 1):
                with self.subTest(what):
                    self.host = self.host._replace(env={**self.host.env, "N": str(n)})  # another question each time: one can only be asked a few times
                    self.sql(f"CREATE TRIGGER full BEFORE INSERT ON {table} WHEN {when} BEGIN SELECT RAISE(ABORT, 'no room'); END")
                    with self.assertRaisesRegex(Exception, "no room"):
                        self.verify(h, run_id, n)
                    self.assertEqual(self.sql("SELECT count(*) FROM checkpoints WHERE classification = 'VERIFIED'"), [(0,)])
                    self.assertEqual(self.sql("SELECT status FROM verification_ends WHERE number = ?", n), [("inconclusive",)] if "checkpoint" in what else [])
                    self.sql("DROP TRIGGER full")
                    self.assertEqual(self.next(h, run_id)["next"], "verify")
            self.assertEqual(self.said(self.verify(h, run_id, 5))[0], "pass")
            for f in self.artifacts(run_id).glob("verification-*.processes"):  # what was proved and settled is not asked for again
                f.write_text("{")
            self.assertEqual(self.next(h, run_id)["next"], "review")
            h.release(run_id, "abandoned")

    def test_no_place_for_evidence_any_more(self):
        with self.implemented(check()) as (h, run_id, _):
            with unittest.mock.patch.object(verification, "_check", lambda *_: shutil.rmtree(self.evidence(run_id)) or 1 / 0), self.assertRaises(ZeroDivisionError):
                self.verify(h, run_id)
            self.assertEqual(verification.of(h.store.db, run_id)[0]["end"]["reason"], "nobody saw it end")

    def test_what_was_written_down_of_a_session_is_gone(self):
        """Then nothing says who is left."""
        with self.implemented(check()) as (h, run_id, _):
            def lost(*_):
                its, = self.artifacts(run_id).glob("verification-*.processes")
                its.unlink()
                h.quiet(run_id)
            with unittest.mock.patch.object(verification, "_check", lost), self.assertRaises(leases.Alive):
                self.verify(h, run_id)

    def test_a_holder_that_was_late(self):
        """It says nothing for a run that it does not hold any more."""
        with self.implemented(check()) as (h, run_id, _):
            real = verification._check

            def late(*a):
                self.clock += 2 * leases.SECONDS
                return real(*a)
            with unittest.mock.patch.object(verification, "_check", late), self.assertRaises(leases.Stale):
                self.verify(h, run_id)
            v, = verification.of(h.store.db, run_id)
            self.assertEqual((v["end"]["status"], v["end"]["reason"], self.kinds(h, run_id)), ("inconclusive", "nobody saw it end", ["IMPLEMENTED"]))

    def test_an_approval_that_is_over(self):
        """AC6: what a worker wrote runs only under the approvals of its claim. Nothing that was verified gives one."""
        with self.implemented(sh("unit", "touch $HOME/ran")) as (h, run_id, _):
            self.wrong = {"web": {"ticket": ("failed", policy.digest(["newer"]))}}
            with self.assertRaisesRegex(registry.Conflict, "is person"):
                self.verify(h, run_id)
            self.assertFalse((self.tmp / "checks/ran").exists())
            self.assertEqual(self.sql("SELECT count(*) FROM verifications"), [(0,)])
        with self.at("web") as h:
            self.assertEqual(self.next(h, run_id)["phase"], "BLOCKED")

    def test_an_approval_that_ends_after_it(self):
        with self.implemented(check()) as (h, run_id, _):
            self.verify(h, run_id)
            self.wrong = {"web": {"project": ("failed", policy.digest(["newer"]))}}
            self.assertEqual({k: self.next(h, run_id)[k] for k in ("phase", "next")}, {"phase": "BLOCKED", "next": "person"})
            self.assertEqual(self.phases(run_id)[-1][:2], ("VERIFYING", "BLOCKED"))
            kept = self.kept(h, run_id)[-1]
            self.assertEqual((kept["classification"], kept["gates"]["verification"], kept["work"]["pending_criteria"]), ("BLOCKED", "not_run", ["AC1", "AC2"]))  # nobody looked for it whether that still holds


class Limits(Verifying):
    """AC7: the protections of B3, for what a check starts."""

    def test_the_host_has_no_room(self):
        with self.implemented(sh("unit", "touch $HOME/ran")) as (h, run_id, _):
            for what, change in (("the disk", lambda: unittest.mock.patch.object(statefiles, "free", lambda _: 0)), ("enough to look at the work, and not for a session", lambda: unittest.mock.patch.object(statefiles, "free", lambda _: 3 << 30)), ("LOAD_CHECK", lambda: unittest.mock.patch.dict(self.env, LOAD_CHECK="/usr/bin/false"))):
                with self.subTest(what), change(), self.assertRaises((attempts.Deferred, worktrees.Unavailable)):
                    self.verify(h, run_id)
                self.assertEqual(self.sql("SELECT count(*) FROM verifications"), [(0,)])
            self.assertFalse((self.tmp / "checks/ran").exists())
            self.assertEqual(self.said(self.verify(h, run_id))[0], "pass")

    def test_the_wrapper_of_the_operator(self):
        """Spec §11: it is put before every check."""
        w = self.tmp / "bin/heavy"
        w.write_text("#!/bin/sh\necho \"$1\" >> $HOME/wrapped; shift; exec \"$@\"\n")
        w.chmod(0o755)
        self.env = {**self.env, "HEAVY_WRAPPER": f"{w} 'one word'"}
        with self.implemented(check(), sh("lint", "true")) as (h, run_id, _):
            v = self.verify(h, run_id)
            self.assertEqual((self.said(v)[0], (self.tmp / "checks/wrapped").read_text(), v["manifest"]["wrapper"]["program"]), ("pass", "one word\n" * 2, "sha256:" + hashlib.sha256(w.read_bytes()).hexdigest()))
            for bad in ("heavy", "'", "/nonexistent"):
                self.env = {**self.env, "HEAVY_WRAPPER": bad}
                with self.nothing(), self.assertRaisesRegex(RuntimeError, "HEAVY_WRAPPER"):
                    self.verify(h, run_id, 2)

    def test_who_stays_behind_is_ended(self):
        with self.implemented(sh("unit", "sleep 60 & echo $! > $HOME/pid")) as (h, run_id, _):
            v = self.verify(h, run_id)
            self.assertEqual(self.said(v)[0], "pass")
            self.assertFalse(self.alive(int((self.tmp / "checks/pid").read_text())))
            record = json.loads(next(self.evidence(run_id).iterdir()).read_bytes())
            self.assertEqual(record["sessions"][0]["stopped"], 1)

    def test_a_large_file(self):
        with unittest.mock.patch.object(attempts, "FILE", 1 << 20), self.implemented(sh("unit", "head -c 3000000 /dev/zero > big")) as (h, run_id, _):
            self.assertNotEqual(self.said(self.verify(h, run_id))[0], "pass")


class Projects(Verifying):
    def test_none_knows_of_another(self):
        """AC7: the same check in two projects, at the same time as far as there can be."""
        self.configure(check(), alias="api")
        with self.implemented(sh("unit", "exit 1")) as (h, run_id, _):
            with self.only("web"):
                self.assertEqual(self.said(self.verify(h, run_id))[0], "fail")
            files = self.files(self.artifacts(run_id))
        self.assertEqual(self.reconcile()["web"], "interrupted")
        with self.working("api") as (h, other, _):
            self.implement(h, other, WORK, COMMIT)
            mine = self.rows(self.ids["web"])
            self.assertEqual(self.said(self.verify(h, other))[0], "pass")
            self.assertEqual(self.rows(self.ids["web"]), mine)
            self.assertEqual(self.files(self.artifacts(run_id)), files)
            with self.assertRaises(registry.NotFound):
                verification.verify(h, run_id, 1, self.env)
            self.assertEqual({p.name for p in (self.db.parent / "artifacts").iterdir()}, {self.ids["web"], self.ids["api"]})


if __name__ == "__main__":
    unittest.main()
