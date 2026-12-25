"""The JSON data model, strictly (RFC 8259): the only place the core parses or writes JSON.

Python's json module accepts NaN/Infinity, turns 1e999 into inf, keeps the last of two equal keys and
stringifies non-string keys. Here all of that is an error.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata

MAX_DEPTH = 100


def problems(x, path=(), depth=0):
    """Yield (path, message) for every value outside the JSON data model (cycles end at MAX_DEPTH)."""
    if depth > MAX_DEPTH:
        yield path, "nested too deeply"
    elif x is None or isinstance(x, (bool, int)):
        pass
    elif isinstance(x, float):
        if not math.isfinite(x):
            yield path, "not a finite number"
    elif isinstance(x, str):
        if not _is_unicode(x):
            yield path, "string with an unpaired surrogate"
    elif isinstance(x, list):
        for i, v in enumerate(x):
            yield from problems(v, (*path, i), depth + 1)
    elif isinstance(x, dict):
        for k, v in x.items():
            if not isinstance(k, str) or not _is_unicode(k):
                yield path, f"object key {k!r} is not a JSON string"
            else:
                yield from problems(v, (*path, k), depth + 1)
    else:
        yield path, f"{type(x).__name__} is not a JSON value"


def _is_unicode(s):
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


_EMOJI = re.compile("(?<=[\u2190-\u2bff\U0001f000-\U0001faff])\ufe0f|(?<=[\u2190-\u2bff\U0001f000-\U0001faff\ufe0f])\u200d(?=[\u2190-\u2bff\U0001f000-\U0001faff])")
_IGNORED = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]")  # shown as nothing, whatever their category


def invisible(text) -> bool:
    """Whether a text that a person has to judge has characters that are not shown."""
    text = _EMOJI.sub("", text)
    return bool(_IGNORED.search(text)) or any(c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf", "Co", "Cn", "Cs", "Zl", "Zp") for c in text)


def _check(x):
    for path, message in problems(x):
        raise ValueError(f"/{'/'.join(map(str, path))}: {message}")
    return x


def _no_constant(name):
    raise ValueError(f"{name} is not JSON")


def _unique(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise ValueError("duplicate object key")
    return d


def loads(text):
    """Parse JSON text; ValueError on anything outside the data model or with duplicate keys."""
    try:
        return _check(json.loads(text, parse_constant=_no_constant, object_pairs_hook=_unique))
    except RecursionError:
        raise ValueError("nested too deeply") from None


def dumps(x, **kw):
    return json.dumps(_check(x), allow_nan=False, sort_keys=True, **kw)


def fits(x, shape) -> bool:
    """Whether a JSON value has exactly this shape: a closed object, a list of one shape, or a type. A bool is no number."""
    if isinstance(shape, dict):
        return isinstance(x, dict) and x.keys() == shape.keys() and all(fits(x[k], s) for k, s in shape.items())
    if isinstance(shape, list):
        return isinstance(x, list) and all(fits(v, shape[0]) for v in x)
    return isinstance(x, shape) and (shape is bool or not isinstance(x, bool))
