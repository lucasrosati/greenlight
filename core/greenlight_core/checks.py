"""What verifies a commit: the commands that a configuration names, and what their end says (C2; spec v1 §6, §12; docs/verification.md).

Which commands there are is a part of the configuration of a project (policy.py), and so of what a person approves. A check only adds something that has to be met. That a command may be run on this
host at all is a capability of the profile, and no layer gives one. What Bootstrap discovers in a project is shown to a person, and is no command here.

This part only judges: it has an exit, a report or a picture, and says one of four words. It starts nothing, asks nobody, and no opinion of a model is in it. Whatever is not known is not a success.
"""
from __future__ import annotations

import re
import struct
import typing
import zlib
from xml.etree import ElementTree

from . import policy, strictjson

PASS, FAIL, UNKNOWN, SKIPPED = "PASS", "FAIL", "UNKNOWN", "SKIPPED"
_WORST = (FAIL, UNKNOWN, SKIPPED, PASS)
STATUS = {FAIL: "fail", UNKNOWN: "inconclusive", SKIPPED: "skip", PASS: "pass"}  # as the gates of the v1 contracts call them
LARGEST = 1 << 28  # bytes that a picture can have when it is unpacked: about 8000 by 8000 points
RULES = 1  # of all that is judged here: whoever changes what something means gives it another number, and what was verified by the ones before is verified again
REASONS = frozenset(("", "it ended with an error", "it was not started, or something ended it", "there is no report that can be read", "a test failed", "no test ran", "it ended with an error, and no test failed", "a test passed only when it was tried again",
                     "a test was skipped", "it did not end well", "there is no picture of before and of after"))  # nothing else is ever said of a result
_NAME = "[a-z0-9]+(-[a-z0-9]+)*"


class Adapter(typing.NamedTuple):
    needs: tuple  # capabilities: all of the first, and one of the second if there are any
    reads: tuple  # the files that it takes from the directory for its evidence, and no others
    at: tuple  # at which commits it is run: {name: which}
    judge: typing.Callable  # (exit, {file: bytes}) -> (result, facts, reason): numbers, and words that are known here
    shows: bool  # whether its result can show that a criterion is met


def _ended(exit_) -> str | None:
    """Why the exit of a program says nothing of the work, or None."""
    return "it was not started, or something ended it" if exit_ is None or exit_ < 0 or exit_ > 125 else None  # 126 and 127: it could not be started; above: a signal ended what it had started


def _command(exit_, _files):
    why = _ended(exit_)
    return (UNKNOWN, {}, why) if why else (FAIL, {}, "it ended with an error") if exit_ else (PASS, {}, "")


_AGAIN = ("flakyFailure", "flakyError", "rerunFailure", "rerunError")


def _tests(exit_, files):
    """A report as JUnit writes it, which nearly every program for tests can. Only counted: names and messages can have anything in them."""
    if why := _ended(exit_):
        return UNKNOWN, {}, why
    try:
        text = files["report.xml"].decode()
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError("it defines names of its own")
        root = ElementTree.fromstring(text)
        if root.tag not in ("testsuite", "testsuites"):
            raise ValueError("another document")
        suites = [e for e in root.iter() if e.tag in ("testsuite", "testsuites")]
        said = {k: any(int(s.get(k, "0")) for s in suites) for k in ("failures", "errors", "skipped", "disabled")}
        of = {k: 0 for k in ("passed", "failed", "skipped")}
        again = False
        for case in root.iter("testcase"):
            inside = {c.tag for c in case}
            again |= bool(inside & set(_AGAIN))
            of["failed" if inside & {"failure", "error"} else "skipped" if "skipped" in inside else "passed"] += 1
        there = {}
        for e in reversed(list(root.iter())):  # what is in an element comes after it
            there[e] = (e.tag == "testcase") + sum(there[c] for c in e)
        if any(int(s.get("tests", "0")) > there[s] for s in suites):
            raise ValueError("it says that there were more tests than it shows")
    except (LookupError, ValueError, RecursionError, ElementTree.ParseError):
        return UNKNOWN, {}, "there is no report that can be read"
    if of["failed"] or said["failures"] or said["errors"]:
        return FAIL, of, "a test failed"
    if not sum(of.values()):
        return UNKNOWN, of, "no test ran"
    if exit_:
        return UNKNOWN, of, "it ended with an error, and no test failed"
    if again:
        return UNKNOWN, of, "a test passed only when it was tried again"
    if of["skipped"] or said["skipped"] or said["disabled"]:
        return SKIPPED, of, "a test was skipped"
    return PASS, of, ""


_DEPTHS = {0: (1, (1, 2, 4, 8, 16)), 2: (3, (8, 16)), 3: (1, (1, 2, 4, 8)), 4: (2, (8, 16)), 6: (4, (8, 16))}  # {how a PNG has its colours: (numbers for each point, bits that each can have)}


_PARTS = re.compile(rb"IHDR([a-z]...)*(PLTE([a-z]...)*)?(IDAT)+([a-z]...)*IEND", re.DOTALL)  # and what nobody has to know, with a small letter


def _size(data) -> list | None:
    """[width, height] of a PNG, only if it is whole: each part has its checksum, and every line of the picture is there. None is taken that is made to appear bit by bit (interlaced): no program makes those of a screen."""
    try:
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        width, height, depth, colour, *methods = struct.unpack(">IIBBBBB", data[16:29])
        numbers, depths = _DEPTHS[colour]
        line, kinds, at, inflate, there = 1 + (width * depth * numbers + 7) // 8, [], 8, zlib.decompressobj(), 0
        while kinds[-1:] != [b"IEND"]:
            size, kind = struct.unpack(">I4s", data[at:at + 8])
            body, at = data[at + 8:at + 8 + size], at + 12 + size
            kinds.append(kind)
            if data[at - 4:at] != struct.pack(">I", zlib.crc32(kind + body)) or not {b"IHDR": size == 13, b"PLTE": size in range(3, 769, 3), b"IEND": size == 0}.get(kind, True):
                return None
            while kind == b"IDAT" and body:  # a little at a time: a small file can have any number of bytes in it
                part, body = inflate.decompress(body, 1 << 20), inflate.unconsumed_tail
                if there + len(part) > LARGEST or max(part[-there % line::line], default=0) > 4:  # how each line is written
                    return None
                there += len(part)
        good = min(width, height) > 0 and depth in depths and methods == [0, 0, 0] and (b"PLTE" in kinds or colour != 3) and not (b"PLTE" in kinds and colour in (0, 4)) and _PARTS.fullmatch(b"".join(kinds)) and at == len(data) and inflate.eof and there == height * line
        return [width, height] if good else None
    except (LookupError, struct.error, zlib.error):
        return None


def _pictures(exit_, files):
    """Before and after. That both were taken is a fact; what is on them is for somebody to look at."""
    if exit_ != 0:
        return UNKNOWN, {}, "it did not end well"
    sizes = {n: _size(files.get(f"{n}.png", b"")) for n in ("before", "after")}
    if None in sizes.values():
        return UNKNOWN, {}, "there is no picture of before and of after"
    return PASS, {**sizes, "same": files["before.png"] == files["after.png"]}, ""


ADAPTERS = {"command": Adapter((("verify-local",), ()), (), ("head",), _command, True), "tests": Adapter((("verify-local",), ()), ("report.xml",), ("head",), _tests, True),
            "pictures": Adapter((("verify-local",), ("playwright", "ios-simulator")), ("picture.png",), ("base", "head"), _pictures, False)}


# ------------------------------------------------------------------------------------------ in a configuration
def form() -> dict:
    """The schema of one check. Its program is a name that the host knows (verification.Runner), never a path; nothing of it is given to a shell, unless that is the program that it names."""
    part = "[A-Za-z0-9_-][A-Za-z0-9._-]*"
    props = {"id": {"type": "string", "pattern": f"^{_NAME}$"}, "adapter": {"enum": list(ADAPTERS)}, "argv": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "string"}},
             "cwd": {"type": "string", "pattern": f"^(\\.|{part}(/{part})*)$"}, "timeout_s": {"type": "integer", "minimum": 1}}
    return {"type": "object", "additionalProperties": False, "properties": props, "required": list(props)}


def valid(of, layer):
    """What the schema of a check cannot say."""
    for c in of:
        program = c["argv"][0]
        if not all(a.isprintable() and not strictjson.invisible(a) for a in c["argv"]) or not program or program[0] in "-." or not all(x.isalnum() or x in "._+-" for x in program) or not program.isascii():
            raise policy.PolicyError(f"{layer}: verification {c['id']!r}: its program is named, without a path, and nothing in it is hidden")


def added(above, new, layer) -> list[dict]:
    """The checks of the layer above and of this one, by their id."""
    by_id = {c["id"]: c for c in above}
    for c in new:
        if by_id.setdefault(c["id"], c) != c:
            raise policy.PolicyError(f"{layer}: verification {c['id']!r} is already another one")
    return [by_id[n] for n in sorted(by_id)]


def allowed(body):
    """Refuse a check that the capabilities or the limits of the same configuration do not allow."""
    for c in body.get("verification", ()):
        every, one = ADAPTERS[c["adapter"]].needs
        has = set(body["capabilities"])
        if not set(every) <= has or one and not has & set(one):
            raise policy.PolicyError(f"verification {c['id']!r} needs {' and '.join(filter(None, (*every, ' or '.join(one))))}, which this configuration does not have")
        if c["timeout_s"] > body["limits"]["task_timeout_s"]:
            raise policy.PolicyError(f"verification {c['id']!r} may take {c['timeout_s']} s, and all of a ticket has {body['limits']['task_timeout_s']}")


# ------------------------------------------------------------------------------------------ all of them together
def _worst(results) -> str:
    return min(results, key=_WORST.index)


def sum_up(done, shown_by, criteria) -> tuple[dict, str]:
    """({criterion: {result, checks}}, the status of all): `done` are the checks with their results, `shown_by` {criterion: which of them show it}.

    A criterion that nothing shows is UNKNOWN. All passes only if every criterion and every check does, also one that shows no criterion.
    """
    results, able, matrix = {c["id"]: c["result"] for c in done}, {c["id"] for c in done if ADAPTERS[c["adapter"]].shows}, {}
    for criterion in criteria:
        by = sorted(shown_by.get(criterion, ()))
        matrix[criterion] = {"result": _worst([results.get(n, UNKNOWN) for n in by] + ([] if able & set(by) else [UNKNOWN])), "checks": by}
    every = [*results.values(), *(m["result"] for m in matrix.values())]
    return matrix, STATUS[_worst(every if matrix else [*every, UNKNOWN])]
