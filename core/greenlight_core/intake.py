"""One GitHub Issue as a ticket (B1; spec v1 §7): asked for, validated, and what it depends on. Only reads.

GitHub is asked by the node id of the registered repository, so the answer cannot be about another one. The text of an Issue is
untrusted: it says what the work is and what has to come first, and nothing here acts on it, runs it or repeats it.
"""
from __future__ import annotations

import html
import re
import subprocess

from . import approvals, checks, executables, gitio, identity, policy, strictjson

MAX_DEPENDENCIES = 50

_TICKET = """query($repo:ID!,$ref:String!,$n:Int!){node(id:$repo){... on Repository{id ref(qualifiedName:$ref){target{__typename oid}}
ticket:issueOrPullRequest(number:$n){__typename ... on Issue{id number title body state stateReason repository{id} userContentEdits(first:1){totalCount}
timelineItems(itemTypes:[RENAMED_TITLE_EVENT],first:1){totalCount} reopenings:timelineItems(itemTypes:[REOPENED_EVENT],last:1){totalCount nodes{... on Node{id}}}
lastChange:timelineItems(itemTypes:[CLOSED_EVENT,REOPENED_EVENT],last:1){nodes{__typename ... on Node{id}}} blockedBy(first:50){totalCount nodes{number repository{id}}}}}}}}"""
_DEPENDENCY = """i%d:issueOrPullRequest(number:%d){__typename ... on Issue{number state stateReason closedByPullRequestsReferences(first:50,includeClosedPrs:true)
{totalCount nodes{id merged baseRefName baseRepository{id} mergeCommit{oid}}}}}"""

_ID, _COUNT, _NONE = {"id": str}, {"totalCount": int}, type(None)
_ISSUE = {"__typename": str, "id": str, "number": int, "title": str, "body": str, "state": str, "stateReason": (str, _NONE), "repository": _ID, "userContentEdits": _COUNT, "timelineItems": _COUNT,
          "reopenings": {"totalCount": int, "nodes": [_ID]}, "lastChange": {"nodes": [{"__typename": str, "id": str}]}, "blockedBy": {"totalCount": int, "nodes": [{"number": int, "repository": _ID}]}}
_CLOSED = {"__typename": str, "number": int, "state": str, "stateReason": (str, _NONE), "closedByPullRequestsReferences": {"totalCount": int, "nodes": list}}


class Unanswered(RuntimeError):
    """GitHub gave no answer, or not all of it. That is not a fact about the Issue."""


# ------------------------------------------------------------------------------------------ asking
def ask(query, variables, env) -> dict:
    """The `node` of a GraphQL query. What GitHub says does not exist is None in it; any other error is no answer."""
    try:
        p = executables.run("gh", ["api", "--hostname", "github.com", "graphql", "--input", "-"], identity.gh_env(env), capture_output=True, encoding="utf-8", errors="replace",
                            timeout=30, input=strictjson.dumps({"query": query, "variables": variables}))
        answer = strictjson.loads(p.stdout)
        node, errors = answer["data"]["node"], answer.get("errors", [])
        missing = {e["path"][1] for e in errors if e["type"] == "NOT_FOUND" and len(e["path"]) == 2 and e["path"][0] == "node"}
        # a branch that does not exist is null without an error
        whole = isinstance(node, dict) and len(missing) == len(errors) and missing == {k for k, v in node.items() if v is None and k != "ref"} and (p.returncode == 0 or errors)
    except executables.ProgramError as e:
        raise Unanswered(str(e)) from None
    except (subprocess.TimeoutExpired, ValueError, LookupError, TypeError, AttributeError):
        whole = False
    if not whole:
        raise Unanswered("GitHub gave no answer, or an incomplete one")
    return node


def read(rec, number, env) -> tuple[str | None, dict | None]:
    """(the commit of the base branch, the Issue) as GitHub has them now. None: there is no such branch, or no such Issue."""
    node = ask(_TICKET, {"repo": rec["repo"]["node_id"], "ref": f"refs/heads/{rec['base_branch']}", "n": number}, env)
    issue, ref = node.get("ticket"), node.get("ref")
    if not (approvals.fits(node, {"id": str, "ref": (dict, _NONE), "ticket": (dict, _NONE)}) and node["id"] == rec["repo"]["node_id"]
            and (ref is None or approvals.fits(ref, {"target": {"__typename": str, "oid": str}}) and ref["target"]["__typename"] == "Commit" and approvals.COMMIT.fullmatch(ref["target"]["oid"]))
            and (issue is None or issue == {"__typename": "PullRequest"} or approvals.fits(issue, _ISSUE) and (issue["__typename"], issue["number"]) == ("Issue", number))):
        raise Unanswered("GitHub gave no answer, or an incomplete one")
    if issue and "state" in issue and not _whole_history(issue):
        raise Unanswered("the history GitHub gives of the Issue contradicts itself or its state: whether it was reopened cannot be told")
    return ref and ref["target"]["oid"], issue


def _whole_history(issue) -> bool:
    """Whether the reopenings name their last one, and nothing says that there is another. GitHub can lack events, or be late with them."""
    last, change = issue["reopenings"]["nodes"], issue["lastChange"]["nodes"]
    if len(last) != min(issue["reopenings"]["totalCount"], 1) or not all(e["id"].strip() for e in last):
        return False
    reopened_last = change == [{"__typename": "ReopenedEvent", **e} for e in last]
    if issue["state"] == "OPEN":
        return reopened_last and issue["stateReason"] in ((None, "REOPENED") if last else (None,))
    closed_last = [e["__typename"] for e in change] == ["ClosedEvent"] and bool(change[0]["id"].strip()) and change[0]["id"] not in [e["id"] for e in last]
    return (closed_last or reopened_last) and issue["stateReason"] != "REOPENED"  # reopened last: only the closing is missing


# ------------------------------------------------------------------------------------------ the text
# What cannot be told apart without all of Markdown is refused, not guessed: the page could show something else
_FENCE = re.compile(r"(`{3,})[^`]*|(~{3,}).*")
_INSIDE = r"[ \t>*+\-0-9.)]"  # before a line that is in a list or a quotation
_INNER_FENCE = re.compile(rf"{_INSIDE}+(?:`{{3}}|~{{3}})")  # it ends where the list or the quotation ends
_HEADING = re.compile(rf"({_INSIDE}*)#{{1,6}}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
_UNDERLINE = re.compile(rf"{_INSIDE}*?(?:=+|-+)[ \t]*")
_ITEM = re.compile(r" {0,3}(?:[*+-]|[0-9]+[.)]|>|#{1,6})[ \t]")
# the start of a definition: a label and its colon, or one that goes on in the next line
_LABEL = re.compile(rf"{_INSIDE}*(?:\[[ xX]\][ \t]+)?+\[(?:(?:\\.|[^\]\\])*$|.*\]:)")
_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_HTML = re.compile(r"<(?!https?://)[A-Za-z/!?]")
_LINK = re.compile(r"<https?://")
_CRITERION = re.compile(r"- (?:\[[ xX]\] )?(AC[1-9][0-9]{0,8}) +(\S.*)")
_DEPENDS = re.compile(r"- (?:#([1-9][0-9]{0,8})|none)")
_SHOWN = re.compile(rf"- (AC[1-9][0-9]{{0,8}}) +({checks.NAME}(?:, *{checks.NAME})*)")
def _name(heading) -> str:
    """The letters of a heading: markup, spaces and punctuation do not make it another one."""
    return "".join(re.findall(r"[^\W_]", heading)).casefold()


def _split(body, problems):
    """(lines that are not code, {name of a heading: the content of each section with that name})."""
    text, sections, content, fence, before = [], {}, [], None, ""
    for line in body.split("\n"):
        mark = _FENCE.fullmatch(line)
        if fence is None and mark:
            fence = mark[1] or mark[2]
        elif fence is not None:
            if re.fullmatch(rf" {{0,3}}{fence[0]}{{{len(fence)},}}[ \t]*", line):
                fence = None
        else:
            text.append(line)
            if _INNER_FENCE.match(line):
                problems.append("it has a code block that does not begin at the start of a line")
            if _UNDERLINE.fullmatch(line) and before.strip() and not (line[0] in "-=" and _ITEM.match(before)):  # after a list it is a rule
                problems.append("it has an underlined heading; write it with #")
            before = line
            if heading := _HEADING.fullmatch(line):
                if set(heading[2]) & set("[]<>&\\"):
                    problems.append("it has a heading with a link or an escape")
                here = []
                sections.setdefault(_name(heading[2]), []).append(here)
                if not heading[1]:
                    content = here
                    continue
                if re.fullmatch(" {1,3}", heading[1]):  # after an item of a list it is a part of that, or ends it
                    problems.append("it has a heading that does not begin at the start of a line")
        content.append(line)
    return text, sections


def _without_code(lines):
    """The lines without `code`, unless a backtick anywhere leaves a doubt about where code begins and ends."""
    out = [_SPAN.sub("", line) for line in lines]
    doubt = any("`" in line for line in out) or any("\\`" in line or "`" in line and _LINK.search(line) for line in lines)
    return lines if doubt else out


def _criteria(lines, problems) -> list[dict]:
    out = []
    for line in filter(str.strip, lines):
        if m := _CRITERION.fullmatch(line.rstrip()):
            if m[1] in (c["id"] for c in out):
                problems.append(f"{m[1]} is there twice")
            out.append({"id": m[1], "text": m[2]})
        elif out and line[0] in " \t":
            out[-1]["text"] += "\n" + line.strip()
        else:
            problems.append("a line under Acceptance criteria is not a criterion (- AC1 text)")
            return []
    if not out:
        problems.append("it has no acceptance criteria")
    return out


def _verification(lines, criteria, problems) -> list[dict]:
    """[{criterion, checks: the ids of what shows it}], in the order of the criteria. Whether the project has those checks is not known here."""
    by, before = {}, len(problems)
    for line in filter(str.strip, lines):
        m = _SHOWN.fullmatch(line.rstrip())
        names = re.split(", *", m[2]) if m else []
        if not m or "none" in names and len(names) > 1:
            problems.append("a line under Verification is not a criterion and its checks (- AC1 unit, types, or - AC1 none)")
            return []
        if m[1] in by:
            problems.append(f"under Verification {m[1]} is there twice")
        if len(set(names)) < len(names):
            problems.append(f"{m[1]} names a check twice")
        by[m[1]] = sorted(set(names) - {"none"})
    if criteria:  # if not, that is the problem
        problems += [f"under Verification there is {c}, which is no criterion" for c in by if c not in criteria]
        if missing := [c for c in criteria if c not in by]:
            problems.append(f"it does not say what shows {', '.join(missing)} (none, when nothing does)")
    return [{"criterion": c, "checks": by[c]} for c in criteria] if len(problems) == before else []


def _depends_on(lines, number, problems) -> list[int]:
    items = [_DEPENDS.fullmatch(line.rstrip()) for line in filter(str.strip, lines)]
    if None in items:
        problems.append("a line under Depends on is not a dependency (- #12, an Issue of the same repository, or - none)")
        return []
    numbers = [int(m[1]) for m in items if m[1]]
    if not items:
        problems.append("it does not say what it depends on (- none, when it is nothing)")
    if len(numbers) != len(items) and len(items) > 1:
        problems.append("it depends on none and something")
    problems += [f"#{n} is there twice" for n in sorted({n for n in numbers if numbers.count(n) > 1})]
    if number in numbers:
        problems.append("it depends on itself")
    if len(numbers) > MAX_DEPENDENCIES:
        problems.append(f"it has too many dependencies (more than {MAX_DEPENDENCIES})")
    return numbers


def facts(issue, repository=None) -> tuple[dict | None, list[str]]:
    """(what an approval of this Issue names, why it is not a ticket). None: there is no Issue. Never quotes it."""
    if issue is None:
        return None, ["there is no such Issue"]
    if issue["__typename"] != "Issue":
        return None, ["it is a pull request, not an Issue"]
    problems = []
    if repository is not None and issue["repository"]["id"] != repository:
        problems.append("it is in another repository now")
    if issue["state"] != "OPEN":
        problems.append(f"it is {'CLOSED' if issue['state'] == 'CLOSED' else 'not open'}")
    if not issue["title"].strip():
        problems.append("it has no title")
    body = issue["body"].replace("\r\n", "\n")
    text, sections = _split(body, problems)
    plain = _without_code(text)
    if any(map(strictjson.invisible, (issue["title"], body, html.unescape("\n".join(plain))))):
        problems.append("it has invisible or control characters")
    if any(_HTML.search(line) for line in plain):
        problems.append("it has HTML outside of code, which the page may not show")
    if any(map(_LABEL.match, text)):
        problems.append("it has a line that begins a link or footnote definition ([name]:), which the page does not show")
    found = {}
    for name in ("Acceptance criteria", "Verification", "Depends on"):
        same = sections.get(_name(name), [])
        if len(same) != 1:
            problems.append(f"it has {'more than one' if same else 'no'} section {name}")
        found[name] = same[0] if len(same) == 1 else None
    criteria = [] if found["Acceptance criteria"] is None else _criteria(found["Acceptance criteria"], problems)
    shown = [] if found["Verification"] is None else _verification(found["Verification"], [c["id"] for c in criteria], problems)
    depends = [] if found["Depends on"] is None else _depends_on(found["Depends on"], issue["number"], problems)
    return {"issue": {"number": issue["number"], "node_id": issue["id"]}, "repository": issue["repository"]["id"], "depends_on": depends,
            "specification": {"hash": policy.digest({"title": issue["title"], "body": issue["body"]}), "edits": issue["userContentEdits"]["totalCount"],
                              "renames": issue["timelineItems"]["totalCount"]},
            "reopenings": {"count": issue["reopenings"]["totalCount"], "last": next((e["id"] for e in issue["reopenings"]["nodes"]), None)},
            "acceptance_criteria": {"ids": [c["id"] for c in criteria], "hash": policy.digest(criteria)}, "verification": shown}, problems


def without_checks(ticket, configuration) -> list[str]:
    """Why the checks that a ticket names cannot show anything in this project: the ones that its configuration does not have would never run."""
    there = {c["id"] for c in configuration.get("verification", ())}
    return [f"{v['criterion']} names a check that the configuration of the project does not have" for v in (ticket or {"verification": ()})["verification"] if not there.issuperset(v["checks"])]


# ------------------------------------------------------------------------------------------ what comes first
def dependencies(rec, ticket, issue, commit, env) -> tuple[list[str], list[str]]:
    """(why a dependency is not met, what could not be told) for a ticket whose work would start from `commit`."""
    wrong, unknown, own = [], [], rec["repo"]["node_id"]
    blocks = issue["blockedBy"]
    if len({(b["repository"]["id"], b["number"]) for b in blocks["nodes"]}) != blocks["totalCount"]:
        unknown.append("not all of the Issues that block it were read")
    if any(b["repository"]["id"] != own for b in blocks["nodes"]):
        wrong.append("an Issue of another repository blocks it")
    numbers = sorted({*ticket["depends_on"], *(b["number"] for b in blocks["nodes"] if b["repository"]["id"] == own)})
    if not numbers:
        return wrong, unknown
    if commit is None:
        return wrong, [*unknown, "there is no commit to look for their merges in"]
    try:
        found = ask("query($repo:ID!){node(id:$repo){... on Repository{%s}}}" % " ".join(_DEPENDENCY % (n, n) for n in numbers), {"repo": own}, env)
        if found.keys() != {f"i{n}" for n in numbers}:
            raise Unanswered("GitHub gave no answer, or an incomplete one")
    except Unanswered as e:
        return wrong, [*unknown, f"its dependencies: {e}"]
    for n in numbers:
        no, untold = _unmet(rec, found[f"i{n}"], n, commit, env)
        wrong += [f"#{n} {no}"] if no else []
        unknown += [f"#{n}: {untold}"] if untold else []
    return wrong, unknown


def _unmet(rec, dep, number, commit, env) -> tuple[str | None, str | None]:
    """(why it is not met, why that cannot be told); (None, None) when it is met."""
    if dep is None:
        return "does not exist", None
    if dep == {"__typename": "PullRequest"}:
        return "is a pull request, not an Issue", None
    pull = {"id": str, "merged": bool, "baseRefName": str, "baseRepository": (dict, _NONE), "mergeCommit": (dict, _NONE)}
    if not approvals.fits(dep, _CLOSED) or (dep["__typename"], dep["number"]) != ("Issue", number):
        return None, "GitHub gave an incomplete answer"
    pulls = dep["closedByPullRequestsReferences"]
    if not approvals.fits(pulls["nodes"], [pull]) or any(p["baseRepository"] is not None and not approvals.fits(p["baseRepository"], _ID) for p in pulls["nodes"]) \
            or len({p["id"] for p in pulls["nodes"]}) != len(pulls["nodes"]) or len(pulls["nodes"]) > pulls["totalCount"]:
        return None, "GitHub gave an incomplete answer"
    if dep["state"] != "CLOSED":
        return "is open", None
    if dep["stateReason"] != "COMPLETED":
        return "was closed, but not as completed", None
    merges = [p["mergeCommit"] for p in pulls["nodes"] if p["merged"] and p["baseRefName"] == rec["base_branch"] and p["baseRepository"] == {"id": rec["repo"]["node_id"]}]
    untold = "whether its merge is in the commit the work would start from cannot be told"
    named = [m["oid"] for m in merges if approvals.fits(m, {"oid": str}) and approvals.COMMIT.fullmatch(m["oid"])]
    try:
        if any(approvals.descends(rec["checkout_root"], commit, m, env) for m in named):
            return None, None
        if merges and (len(named) < len(merges) or approvals.shallow(rec["checkout_root"], env)):
            return None, untold
    except (gitio.GitError, executables.ProgramError):
        return None, untold
    if len(pulls["nodes"]) < pulls["totalCount"]:
        return None, "not all of its pull requests were read"
    return ("was merged, but that is not in the commit the work would start from" if merges else f"was closed by no pull request merged into {rec['base_branch']}"), None
