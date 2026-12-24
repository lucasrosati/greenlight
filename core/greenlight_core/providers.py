"""Claude Code and Codex, as one thing: how a session is started, and what it says of itself when it ends (B3; spec v1 §11; docs/providers.md).

What a provider prints is untrusted. It is only read for numbers and for a few words that are known here; its text decides nothing, and is neither repeated nor kept.
What is not there, or is not what it should be, is unknown: null, and never 0.

Both are for whoever implements, and may write. Whoever reviews may not (spec §11, ADR-0009): no reviewer is started here.
"""
from __future__ import annotations

import contextlib
import re
import typing

from . import approvals, strictjson


class Worker(typing.NamedTuple):
    """What a host gives to the sessions of one provider: its program, and all of its environment. Nothing of Greenlight's own environment is added."""
    program: str
    env: dict


class Said(typing.NamedTuple):
    """What a session says of itself. `outcome` is "done", "failed" or "over-budget", and `reason` one of REASONS."""
    outcome: str
    reason: str
    turns: int | None
    session: str | None
    usage: dict


class Adapter(typing.NamedTuple):
    argv: typing.Callable[[dict], list]  # what follows the program, for a session of an implementer that is allowed this much
    read: typing.Callable[[str], Said]  # raises LookupError, TypeError or ValueError for what is no answer
    reports: frozenset  # what it says it used: a budget of anything else could not be kept


def workers() -> dict:
    """{provider: Worker} of this host. None, until workers are kept apart from Greenlight and from the operator, and that is proved (ADR-0009, #47)."""
    return {}


_ERRORS = ("error_max_turns", "error_during_execution", "error_max_budget_usd", "error_max_structured_output_retries")  # of Claude Code
REASONS = frozenset(("", "it says that it failed", "it did not finish its turn", *(f"it says {e}" for e in _ERRORS)))
_SOURCES = {"claude": ("claude: modelUsage", "claude: total_cost_usd, its own estimate at API prices"), "codex": ("codex: turn.completed", None)}


def usage(provider, model=None, tokens=None, cost=None) -> dict:
    """As in the v1 checkpoint contract. Tokens and money are known, or not, each on its own."""
    return {"provider": provider, "model": model, "quality": "observed" if tokens else "unknown", "input_tokens": tokens and tokens[0], "output_tokens": tokens and tokens[1], "source": _SOURCES[provider][0] if tokens else None,
            "cost_quality": "unknown" if cost is None else "estimated", "cost_usd": cost, "cost_source": None if cost is None else _SOURCES[provider][1]}


def _count(x) -> int:
    if not approvals.fits(x, int) or not 0 <= x < 2 ** 53:
        raise ValueError("not a count")
    return x


def _money(x) -> int | float | None:
    return x if approvals.fits(x, (int, float)) and x >= 0 else None


def _session(x) -> str | None:
    """Both providers name a session by a UUID. Anything else could be something that nobody should keep."""
    return x if isinstance(x, str) and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", x) else None


def _models(x) -> str | None:
    """The names of the models, only if all have the form of one: short words in small letters. A key or a token does not."""
    return x if isinstance(x, str) and len(x) <= 200 and re.fullmatch(r"(?:(?:^|,)[a-z0-9]{1,12}(?:[.:@/-][a-z0-9]{1,12}){0,9}(?:\[1m\])?)+", x) else None


def told(provider, said) -> Said:
    """What another process wrote down of an answer, only if read() could have given it. ValueError if not."""
    if not approvals.fits(said, {"outcome": str, "reason": str, "turns": (int, type(None)), "session": (str, type(None)), "usage": dict}):
        raise ValueError("not an answer")
    said, u = Said(**said), said["usage"]
    tokens = (_count(u.get("input_tokens")), _count(u.get("output_tokens"))) if u.get("quality") == "observed" else None
    if said.outcome not in ("done", "failed", "over-budget") or said.reason not in REASONS or said.turns is not None and _count(said.turns) != said.turns or _session(said.session) != said.session \
            or not strictjson.dumps(u) == strictjson.dumps(usage(provider, _models(u.get("model")), tokens, _money(u.get("cost_usd")))):
        raise ValueError("not an answer")
    return said


# ------------------------------------------------------------------------------------------ Claude Code
def _claude_argv(allowed) -> list:
    """It edits the files of the worktree, and runs no commands: what a worker may run is for the owner to decide, with who it is."""
    return ["-p", "--output-format", "json", "--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--no-session-persistence",
            *(["--max-budget-usd", f"{allowed['cents'] // 100}.{allowed['cents'] % 100:02d}"] if allowed["cents"] is not None else [])]


def _claude(text) -> Said:
    """The one object of `--output-format json`. https://code.claude.com/docs/en/agent-sdk/typescript (SDKResultMessage)"""
    r = strictjson.loads(text)
    if r["type"] != "result" or not isinstance(r["is_error"], bool):
        raise ValueError("not a result")
    over = r["subtype"] == "error_max_budget_usd"
    done = r["subtype"] == "success" and not r["is_error"]  # an API error that ends a session is a "success" with is_error
    tokens = model = turns = None
    with contextlib.suppress(LookupError, TypeError, ValueError):
        turns = _count(r["num_turns"])
    try:  # `usage` leaves out what subagents used
        by = r["modelUsage"]
        tokens = sum(_count(m[k]) for m in by.values() for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")), sum(_count(m["outputTokens"]) for m in by.values())
        model = _models(",".join(sorted(by)))
        tokens = tokens if by else None
    except (LookupError, TypeError, ValueError, AttributeError):
        tokens = None
    return Said("done" if done else "over-budget" if over else "failed", "" if done else f"it says {r['subtype'] if r['subtype'] in _ERRORS else 'that it failed'}", turns,
                _session(r.get("session_id")), usage("claude", model, tokens, _money(r.get("total_cost_usd"))))


# ------------------------------------------------------------------------------------------ Codex
def _codex_argv(_allowed) -> list:
    """It writes in the worktree, as an implementer has to. The `read-only` of spec §11 is for a reviewer."""
    return ["exec", "--json", "--sandbox", "workspace-write", "--ephemeral", "--ignore-user-config", "--ignore-rules", "-"]


def _codex(text) -> Said:
    """One event in each line. https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs"""
    first, ends = None, []
    for line in re.finditer(r"[^\n]+", text):  # and not splitlines(): other line ends can be inside of a text. One at a time: only what is needed stays in memory
        if line[0].strip():
            e = strictjson.loads(line[0])
            first = first or e
            if e["type"] in ("turn.completed", "turn.failed"):
                ends = [*ends[:1], e]
    done = [e["type"] for e in ends] == ["turn.completed"]
    if len(ends) > 1:
        raise ValueError("not one turn")
    tokens = None
    try:
        tokens = (_count(ends[0]["usage"]["input_tokens"]), _count(ends[0]["usage"]["output_tokens"]))
    except (LookupError, TypeError, ValueError):
        pass
    return Said("done" if done else "failed", "" if done else "it says that it failed" if ends else "it did not finish its turn", len(ends), _session(first.get("thread_id")), usage("codex", None, tokens))


ADAPTERS = {"claude": Adapter(_claude_argv, _claude, frozenset(("tokens", "cents"))), "codex": Adapter(_codex_argv, _codex, frozenset(("tokens",)))}
