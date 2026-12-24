"""Claude Code and Codex, as one thing: how a session is started, and what it says of itself when it ends (B3; spec v1 §11; docs/providers.md).

What a provider prints is untrusted. It is only read for numbers and for a few words that are known here; its text decides nothing and is not repeated.
What is not there, or is not what it should be, is unknown: null, and never 0.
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
    """What a session says of itself. `outcome` is "done", "failed" or "over-budget"."""
    outcome: str
    reason: str
    turns: int | None
    session: str | None
    usage: dict


class Adapter(typing.NamedTuple):
    argv: typing.Callable[[dict], list]  # what follows the program, for a session that is allowed this much
    read: typing.Callable[[str], Said]  # raises LookupError, TypeError or ValueError for what is no answer
    reports: frozenset  # what it says it used: a budget of anything else could not be kept


def workers() -> dict:
    """{provider: Worker} of this host. None: who a worker is, what it may run and how it is kept apart is a decision of the owner (spec §17)."""
    return {}


def usage(provider, model=None, tokens=None, source=None, cost=None, cost_source=None) -> dict:
    """As in the v1 checkpoint contract. Tokens and money are known, or not, each on its own."""
    return {"provider": provider, "model": model, "quality": "observed" if tokens else "unknown", "input_tokens": tokens and tokens[0], "output_tokens": tokens and tokens[1], "source": source if tokens else None,
            "cost_quality": "unknown" if cost is None else "estimated", "cost_usd": cost, "cost_source": None if cost is None else cost_source}


def _count(x) -> int:
    if not approvals.fits(x, int) or not 0 <= x < 2 ** 53:
        raise ValueError("not a count")
    return x


def _name(x) -> str | None:
    return x if isinstance(x, str) and re.fullmatch(r"[\w.:@/,\[\]-]{1,200}", x, re.ASCII) else None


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
    known = ("error_max_turns", "error_during_execution", "error_max_budget_usd", "error_max_structured_output_retries")
    done = r["subtype"] == "success" and not r["is_error"]  # an API error that ends a session is a "success" with is_error
    tokens = cost = model = turns = None
    with contextlib.suppress(LookupError, TypeError, ValueError):
        turns = _count(r["num_turns"])
    try:  # `usage` leaves out what subagents used
        by = r["modelUsage"]
        tokens = sum(_count(m[k]) for m in by.values() for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")), sum(_count(m["outputTokens"]) for m in by.values())
        model = _name(",".join(sorted(by)))
        tokens = tokens if by else None
    except (LookupError, TypeError, ValueError, AttributeError):
        tokens = None
    if approvals.fits(r.get("total_cost_usd"), (int, float)) and r["total_cost_usd"] >= 0:
        cost = r["total_cost_usd"]
    return Said("done" if done else "over-budget" if over else "failed", "" if done else f"it says {r['subtype'] if r['subtype'] in known else 'that it failed'}", turns,
                _name(r.get("session_id")), usage("claude", model, tokens, "claude: modelUsage", cost, "claude: total_cost_usd, its own estimate at API prices"))


# ------------------------------------------------------------------------------------------ Codex
def _codex_argv(_allowed) -> list:
    return ["exec", "--json", "--sandbox", "workspace-write", "--ephemeral", "--ignore-user-config", "--ignore-rules", "-"]


def _codex(text) -> Said:
    """One event in each line. https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs"""
    events = [strictjson.loads(line) for line in text.split("\n") if line.strip()]  # and not splitlines(): other line ends can be inside of a text
    ends = [e for e in events if e["type"] in ("turn.completed", "turn.failed")]
    done = [e["type"] for e in ends] == ["turn.completed"]
    if len(ends) > 1:
        raise ValueError("not one turn")
    tokens = None
    try:
        tokens = (_count(ends[0]["usage"]["input_tokens"]), _count(ends[0]["usage"]["output_tokens"]))
    except (LookupError, TypeError, ValueError):
        pass
    return Said("done" if done else "failed", "" if done else "it says that it failed" if ends else "it did not finish its turn", len(ends), _name(events[0].get("thread_id")), usage("codex", None, tokens, "codex: turn.completed"))


ADAPTERS = {"claude": Adapter(_claude_argv, _claude, frozenset(("tokens", "cents"))), "codex": Adapter(_codex_argv, _codex, frozenset(("tokens",)))}
