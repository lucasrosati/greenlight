"""Validator for the JSON Schema 2020-12 subset that schemas/v1 uses (ADR-0002).

Not a general JSON Schema implementation. Every keyword outside SUPPORTED, every `format` other
than date-time, every external `$ref` and every regex construct outside a portable
ECMA-262/Python subset is rejected when the schema is loaded, so an unsupported rule can never be
skipped silently. Conformance is pinned by tests/contracts/v1-cases.json and tests/core/test_schema.py.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import re

DRAFT = "https://json-schema.org/draft/2020-12/schema"

# keyword -> how its value is walked when the schema is loaded
_SUBSCHEMA = {"items", "not", "if", "then", "propertyNames"}
_SUBSCHEMA_LIST = {"allOf", "oneOf"}
_SUBSCHEMA_MAP = {"properties", "$defs"}
_SUBSCHEMA_OR_BOOL = {"additionalProperties"}
_VALUE = {"type", "enum", "const", "required", "pattern", "minLength", "minimum", "maximum",
          "minItems", "maxItems", "uniqueItems", "format"}
_ANNOTATION = {"$schema", "$id", "title", "description"}
SUPPORTED = _SUBSCHEMA | _SUBSCHEMA_LIST | _SUBSCHEMA_MAP | _SUBSCHEMA_OR_BOOL | _VALUE | _ANNOTATION | {"$ref"}
FORMATS = {"date-time"}
TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}

# Regex: JSON Schema patterns are ECMA-262 (no flags). They are translated to Python with the same
# meaning for this subset: `$` = end of input (Python's also matches before a final newline), `.` =
# any char but ECMA line terminators, \d \w ASCII, \s/\S = the ECMA whitespace set. Constructs
# without an exact equivalent here are refused: `(?…)` groups, backreferences, \p \b \B \A \Z \z,
# possessive quantifiers, and negated shorthands inside a class.
_ECMA_WS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_ECMA_LT = "\n\r\u2028\u2029"
_SHORT = {"d": ("0-9", False), "w": ("A-Za-z0-9_", False), "s": (_ECMA_WS, False),
          "D": ("0-9", True), "W": ("A-Za-z0-9_", True), "S": (_ECMA_WS, True)}
_FORBIDDEN_ESC = set("123456789pPkKgGbBAZz")


def _ecma_to_python(pattern: str, where: str) -> str:
    out, i, in_class = [], 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            if i + 1 >= len(pattern):
                raise SchemaError(f"{where}: pattern ends with a backslash")
            e = pattern[i + 1]
            if e in _FORBIDDEN_ESC:
                raise UnsupportedKeyword(f"{where}: regex escape \\{e} is outside the portable subset")
            if e in _SHORT:
                chars, negated = _SHORT[e]
                if in_class:
                    if negated:
                        raise UnsupportedKeyword(f"{where}: negated shorthand \\{e} inside a class is not supported")
                    nxt = pattern[i + 2:i + 3]
                    if (out and out[-1] == "-" and len(out) >= 2 and out[-2] not in ("[", "^")) or \
                            (nxt == "-" and pattern[i + 3:i + 4] not in ("]", "")):
                        raise UnsupportedKeyword(f"{where}: shorthand \\{e} as a range bound inside a class is not supported")
                    out.append(chars)
                else:
                    out.append(f"[{'^' if negated else ''}{chars}]")
            else:
                out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if c == "]":
                in_class = False
            out.append(c)
        elif c == "[":
            in_class = True
            out.append(c)
            if pattern[i + 1:i + 2] == "^":
                out.append("^")
                i += 1
            if pattern[i + 1:i + 2] == "]":  # a leading ']' is a literal in Python but ends an ECMA class
                raise UnsupportedKeyword(f"{where}: a class starting with ']' is not portable")
        elif c == "(" and pattern[i + 1:i + 2] == "?":
            raise UnsupportedKeyword(f"{where}: '(?' groups are outside the portable subset")
        elif c == "$":
            out.append(r"\Z")
        elif c == ".":
            out.append(f"[^{_ECMA_LT}]")
        elif c in "*+?}" and pattern[i + 1:i + 2] == "+":
            raise UnsupportedKeyword(f"{where}: possessive quantifiers are outside the portable subset")
        else:
            out.append(c)
        i += 1
    if in_class:
        raise SchemaError(f"{where}: unterminated character class")
    return "".join(out)

_REF = re.compile(r"(?P<file>[a-z]+\.schema\.json)?#/\$defs/(?P<name>[A-Za-z0-9_]+)")
_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


class SchemaError(ValueError):
    """A schema that cannot be loaded."""


class UnsupportedKeyword(SchemaError):
    """A keyword, format or regex construct outside the supported subset."""


class ContractError(ValueError):
    """A document that does not satisfy its contract."""

    def __init__(self, schema_name, errors):
        self.errors = errors
        super().__init__(f"{schema_name}: " + "; ".join(errors[:5]) + (" …" if len(errors) > 5 else ""))


def _is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _json_equal(a, b):
    """JSON equality: 1 == 1.0, but true != 1 and false != 0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def _type_ok(t, x):
    if t == "null":
        return x is None
    if t == "boolean":
        return isinstance(x, bool)
    if t == "string":
        return isinstance(x, str)
    if t == "object":
        return isinstance(x, dict)
    if t == "array":
        return isinstance(x, list)
    if t == "number":
        return _is_number(x)
    if t == "integer":
        return isinstance(x, int) and not isinstance(x, bool) or isinstance(x, float) and x.is_integer()
    raise AssertionError(t)


def _valid_date_time(s):
    if not _DATE_TIME.fullmatch(s):
        return False
    try:
        datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _ptr(path):
    return "/" + "/".join(str(p) for p in path) if path else "/"


class Validator:
    """A set of named schemas (`project`, `event`, ...) that may $ref each other by file name."""

    def __init__(self, schemas: dict[str, dict]):
        self.schemas = {}
        self._by_file = {}
        for name, body in schemas.items():
            if not isinstance(body, dict):
                raise SchemaError(f"{name}: a schema must be an object")
            if body.get("$schema") != DRAFT:
                raise SchemaError(f"{name}: $schema must be {DRAFT}")
            self.schemas[name] = body
            self._by_file[f"{name}.schema.json"] = name
        self._patterns = {}
        for name, body in self.schemas.items():
            self._check(name, body, [name])

    @classmethod
    def from_dir(cls, directory) -> "Validator":
        directory = pathlib.Path(directory)
        found = {}
        for f in sorted(directory.glob("*.schema.json")):
            found[f.name[: -len(".schema.json")]] = json.loads(f.read_text(encoding="utf-8"))
        if not found:
            raise SchemaError(f"no *.schema.json in {directory}")
        return cls(found)

    # ---------------------------------------------------------------- load-time checks
    def _check(self, owner, s, where):
        if isinstance(s, bool):
            return
        if not isinstance(s, dict):
            raise SchemaError(f"{'/'.join(where)}: a subschema must be an object or a boolean")
        for k, v in s.items():
            loc = where + [k]
            if k not in SUPPORTED:
                raise UnsupportedKeyword(f"{'/'.join(loc)}: keyword '{k}' is not supported")
            if k in _SUBSCHEMA:
                self._check(owner, v, loc)
            elif k in _SUBSCHEMA_LIST:
                if not isinstance(v, list) or not v:
                    raise SchemaError(f"{'/'.join(loc)}: must be a non-empty list")
                for i, sub in enumerate(v):
                    self._check(owner, sub, loc + [str(i)])
            elif k in _SUBSCHEMA_MAP:
                if not isinstance(v, dict):
                    raise SchemaError(f"{'/'.join(loc)}: must be an object")
                for name, sub in v.items():
                    self._check(owner, sub, loc + [name])
            elif k in _SUBSCHEMA_OR_BOOL:
                self._check(owner, v, loc)
            elif k == "$ref":
                self._resolve(owner, v, loc)
            elif k == "format":
                if v not in FORMATS:
                    raise UnsupportedKeyword(f"{'/'.join(loc)}: format '{v}' is not supported")
            elif k == "pattern":
                self._compile(v, loc)
            elif k == "type":
                types = v if isinstance(v, list) else [v]
                if not types or any(t not in TYPES for t in types):
                    raise SchemaError(f"{'/'.join(loc)}: unknown type {v!r}")
            elif k == "required":
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise SchemaError(f"{'/'.join(loc)}: must be a list of strings")
            elif k == "enum":
                if not isinstance(v, list) or not v:
                    raise SchemaError(f"{'/'.join(loc)}: must be a non-empty list")
            elif k in ("minLength", "minItems", "maxItems"):
                if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                    raise SchemaError(f"{'/'.join(loc)}: must be a non-negative integer")
            elif k in ("minimum", "maximum"):
                if not _is_number(v):
                    raise SchemaError(f"{'/'.join(loc)}: must be a number")
            elif k == "uniqueItems":
                if not isinstance(v, bool):
                    raise SchemaError(f"{'/'.join(loc)}: must be a boolean")
        if "then" in s and "if" not in s:
            raise SchemaError(f"{'/'.join(where)}: 'then' without 'if'")

    def _compile(self, pattern, loc):
        if not isinstance(pattern, str):
            raise SchemaError(f"{'/'.join(loc)}: pattern must be a string")
        translated = _ecma_to_python(pattern, "/".join(loc))
        try:
            self._patterns[pattern] = re.compile(translated)
        except re.error as e:
            raise SchemaError(f"{'/'.join(loc)}: invalid pattern {pattern!r}: {e}") from None

    def _resolve(self, owner, ref, loc=None):
        m = _REF.fullmatch(ref) if isinstance(ref, str) else None
        if not m:
            raise SchemaError(f"{'/'.join(loc or [owner])}: unsupported $ref {ref!r} (only '#/$defs/x' or '<name>.schema.json#/$defs/x')")
        target = self._by_file.get(m.group("file"), None) if m.group("file") else owner
        if target is None or m.group("name") not in self.schemas[target].get("$defs", {}):
            raise SchemaError(f"{'/'.join(loc or [owner])}: $ref {ref!r} does not resolve")
        return target, self.schemas[target]["$defs"][m.group("name")]

    # ---------------------------------------------------------------- validation
    def errors(self, schema_name, doc) -> list[str]:
        if schema_name not in self.schemas:
            raise SchemaError(f"unknown schema {schema_name!r}")
        out: list[str] = []
        self._validate(schema_name, self.schemas[schema_name], doc, [], out)
        return out

    def check(self, schema_name, doc):
        errs = self.errors(schema_name, doc)
        if errs:
            raise ContractError(schema_name, errs)

    def _ok(self, owner, s, x):
        tmp: list[str] = []
        self._validate(owner, s, x, [], tmp)
        return not tmp

    def _validate(self, owner, s, x, path, out):  # noqa: C901 — one branch per keyword
        if s is True:
            return
        if s is False:
            out.append(f"{_ptr(path)}: not allowed here")
            return
        p = _ptr(path)
        if "$ref" in s:
            target, sub = self._resolve(owner, s["$ref"])
            self._validate(target, sub, x, path, out)
        if "type" in s:
            types = s["type"] if isinstance(s["type"], list) else [s["type"]]
            if not any(_type_ok(t, x) for t in types):
                out.append(f"{p}: expected type {'/'.join(types)}")
                return
        if "const" in s and not _json_equal(x, s["const"]):
            out.append(f"{p}: must equal {json.dumps(s['const'])}")
        if "enum" in s and not any(_json_equal(x, e) for e in s["enum"]):
            out.append(f"{p}: must be one of {json.dumps(s['enum'])}")
        if isinstance(x, str):
            if "minLength" in s and len(x) < s["minLength"]:
                out.append(f"{p}: shorter than {s['minLength']}")
            if "pattern" in s and not self._patterns[s["pattern"]].search(x):
                out.append(f"{p}: does not match {s['pattern']!r}")
            if s.get("format") == "date-time" and not _valid_date_time(x):
                out.append(f"{p}: not an RFC 3339 date-time")
        if _is_number(x):
            if "minimum" in s and x < s["minimum"]:
                out.append(f"{p}: below the minimum {s['minimum']}")
            if "maximum" in s and x > s["maximum"]:
                out.append(f"{p}: above the maximum {s['maximum']}")
        if isinstance(x, list):
            if "minItems" in s and len(x) < s["minItems"]:
                out.append(f"{p}: fewer than {s['minItems']} items")
            if "maxItems" in s and len(x) > s["maxItems"]:
                out.append(f"{p}: more than {s['maxItems']} items")
            if s.get("uniqueItems"):
                for i in range(len(x)):
                    if any(_json_equal(x[i], x[j]) for j in range(i)):
                        out.append(f"{p}: items are not unique")
                        break
            if "items" in s:
                for i, item in enumerate(x):
                    self._validate(owner, s["items"], item, path + [i], out)
        if isinstance(x, dict):
            for k in s.get("required", []):
                if k not in x:
                    out.append(f"{p}: missing required property '{k}'")
            props = s.get("properties", {})
            for k, v in x.items():
                if k in props:
                    self._validate(owner, props[k], v, path + [k], out)
                elif "additionalProperties" in s:  # `false` is a subschema that rejects every value
                    self._validate(owner, s["additionalProperties"], v, path + [k], out)
            if "propertyNames" in s:
                for k in x:
                    if not self._ok(owner, s["propertyNames"], k):
                        out.append(f"{p}: property name {k!r} is not allowed")
        for sub in s.get("allOf", []):
            self._validate(owner, sub, x, path, out)
        if "oneOf" in s:
            n = sum(self._ok(owner, sub, x) for sub in s["oneOf"])
            if n != 1:
                out.append(f"{p}: must match exactly one alternative (matched {n})")
        if "not" in s and self._ok(owner, s["not"], x):
            out.append(f"{p}: matches a forbidden form")
        if "if" in s and self._ok(owner, s["if"], x) and "then" in s:
            self._validate(owner, s["then"], x, path, out)
