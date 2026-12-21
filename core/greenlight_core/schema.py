"""Validator for the JSON Schema 2020-12 subset that schemas/v1 uses (ADR-0002).

Not a general JSON Schema implementation. Every keyword outside SUPPORTED, every `format` other
than date-time, every external `$ref` and every regex construct outside a portable
ECMA-262/Python subset is rejected when the schema is loaded, so an unsupported rule can never be
skipped silently. Conformance is pinned by tests/contracts/v1-cases.json and tests/core/test_schema.py.
"""
from __future__ import annotations

import datetime
import pathlib
import re

from . import strictjson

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

# Regex: JSON Schema patterns are ECMA-262 with Unicode semantics (the "u" flag; 2020-12 core 6.4), so
# characters are code points, as in Python. This is an allowlist: only the forms parsed
# below exist, and each one is *rebuilt* for Python (literals through re.escape) with its ECMA
# meaning, so nothing Python-only can pass through. Supported: printable ASCII literals; the escapes
# \d \D \w \W \s \S, \t \n \r \f \v and \ before a syntax character (plus \- in a class); `.`, `^`,
# `$`; capturing groups; `|`; ? * + {n} {n,} {n,m}, optionally lazy; classes of literals, a-b ranges
# and \d \w \s. Everything else is refused.
_ECMA_WS = r"\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_SHORTHAND = {"d": "0-9", "w": "A-Za-z0-9_", "s": _ECMA_WS}
_CONTROL = {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v"}
_SYNTAX = set("^$\\.*+?()[]{}|/")
_BRACES = re.compile(r"\{([0-9]{1,4})(?:(,)([0-9]{1,4})?)?\}")


class _Pattern:
    def __init__(self, pattern: str, where: str):
        self.p, self.i, self.where = pattern, 0, where

    def bad(self, what):
        raise UnsupportedKeyword(f"{self.where}: {what} in pattern {self.p!r} is outside the portable regex subset")

    def next(self):
        if self.i >= len(self.p):
            self.bad("an unterminated construct")
        c = self.p[self.i]
        if not " " <= c <= "~":
            self.bad("a character other than printable ASCII")
        self.i += 1
        return c

    def peek(self):
        return self.p[self.i:self.i + 1]

    def escape(self, in_class):
        """After a backslash: (literal character, None) or (None, class content)."""
        e = self.next()
        if e in _SYNTAX or (in_class and e == "-"):
            return e, None
        if e in _CONTROL:
            return _CONTROL[e], None
        if e in _SHORTHAND:
            return None, _SHORTHAND[e]
        if not in_class and e.lower() in _SHORTHAND:
            return None, "^" + _SHORTHAND[e.lower()]
        self.bad(f"escape \\{e}")

    def class_(self):
        out = ["["]
        if self.peek() == "^":
            self.i += 1
            out.append("^")
        items = 0
        while (c := self.next()) != "]":
            lit, short = self.escape(True) if c == "\\" else (c, None)
            # an unescaped '-' here is not between two bounds: literal only at the start or the end
            if c == "-" and items and self.peek() != "]":
                self.bad("an ambiguous '-'")
            items += 1
            if self.peek() == "-" and self.p[self.i + 1:self.i + 2] not in ("", "]") and c != "-":
                self.i += 1
                c2 = self.next()
                hi, short2 = self.escape(True) if c2 == "\\" else (c2, None)
                if short or short2 or lit > hi:
                    self.bad("an invalid range")
                out.append(f"{re.escape(lit)}-{re.escape(hi)}")
            else:
                out.append(short or re.escape(lit))
        if not items:
            self.bad("an empty class")
        return "".join(out) + "]"

    def quantifier(self):
        if self.peek() in ("?", "*", "+") and self.peek():
            q = self.next()
        elif self.peek() == "{":
            m = _BRACES.match(self.p, self.i)
            if not m or (m.group(3) and int(m.group(1)) > int(m.group(3))):
                self.bad("an invalid {n,m}")
            self.i, q = m.end(), m.group(0)
        else:
            return ""
        if self.peek() == "?":  # lazy, same meaning in both dialects
            q += self.next()
        return q  # a second quantifier (repeated or possessive) is refused by translate() as unescaped

    def translate(self) -> str:
        out, depth = [], 0
        while self.i < len(self.p):
            c = self.next()
            if c in "^$|(":  # what follows is never a quantifier, so `(?`, `^*`, `|+` are refused below
                depth += c == "("
                out.append({"^": r"\A", "$": r"\Z"}.get(c, c))
                continue
            if c == ")":
                depth -= 1
                if depth < 0:
                    self.bad("an unbalanced ')'")
                atom = c
            elif c == "[":
                atom = self.class_()
            elif c == ".":
                atom = r"[^\n\r\u2028\u2029]"
            elif c == "\\":
                lit, chars = self.escape(False)
                atom = f"[{chars}]" if lit is None else re.escape(lit)
            elif c in "?*+{}]":
                self.bad(f"a '{c}' with nothing to apply to")
            else:
                atom = re.escape(c)
            out.append(atom + self.quantifier())
        if depth:
            self.bad("an unbalanced '('")
        return "".join(out)


_REF = re.compile(r"(?P<file>[a-z]+\.schema\.json)?#/\$defs/(?P<name>[A-Za-z0-9_]+)")
_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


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
    """JSON equality: 1 == 1.0, but true != 1 and false != 0 (_is_number excludes bool)."""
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
        datetime.datetime.fromisoformat(s.upper().replace("Z", "+00:00"))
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
            if any(strictjson.problems(body)):
                raise SchemaError(f"{name}: not a JSON document")
            if body.get("$schema") != DRAFT:
                raise SchemaError(f"{name}: $schema must be {DRAFT}")
            self.schemas[name] = body
            self._by_file[f"{name}.schema.json"] = name
        self._patterns = {}
        try:
            for name, body in self.schemas.items():
                self._check(name, body, [name])
            for name, body in self.schemas.items():
                self._refuse_recursion(name, body, ())
        except RecursionError:
            raise SchemaError("a pattern or $ref chain is nested too deeply") from None

    @classmethod
    def from_dir(cls, directory) -> "Validator":
        directory = pathlib.Path(directory)
        found = {}
        for f in sorted(directory.glob("*.schema.json")):
            try:
                found[f.name[: -len(".schema.json")]] = strictjson.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise SchemaError(f"{f.name}: not readable as JSON ({type(e).__name__})") from None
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
                if not isinstance(v, str) or v not in FORMATS:
                    raise UnsupportedKeyword(f"{'/'.join(loc)}: format '{v}' is not supported")
            elif k == "pattern":
                self._compile(v, loc)
            elif k == "type":
                types = v if isinstance(v, list) else [v]
                if not types or any(not isinstance(t, str) or t not in TYPES for t in types):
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

    def _refuse_recursion(self, owner, s, open_refs):
        """v1 has no recursive $ref, and one would let validation run forever: refused at load."""
        if isinstance(s, list):
            for x in s:
                self._refuse_recursion(owner, x, open_refs)
        elif isinstance(s, dict):
            for k, v in s.items():
                if k == "$ref":
                    if (owner, v) in open_refs:
                        raise UnsupportedKeyword(f"{owner}: recursive $ref {v!r} is not supported")
                    target, sub = self._resolve(owner, v)
                    self._refuse_recursion(target, sub, (*open_refs, (owner, v)))
                elif k in _SUBSCHEMA_MAP:  # its keys are names, not keywords
                    self._refuse_recursion(owner, list(v.values()), open_refs)
                elif k not in ("const", "enum"):
                    self._refuse_recursion(owner, v, open_refs)

    def _compile(self, pattern, loc):
        if not isinstance(pattern, str):
            raise SchemaError(f"{'/'.join(loc)}: pattern must be a string")
        translated = _Pattern(pattern, "/".join(loc)).translate()
        try:
            self._patterns[pattern] = re.compile(translated)
        except (re.error, OverflowError) as e:
            raise SchemaError(f"{'/'.join(loc)}: invalid pattern ({type(e).__name__})") from None

    def _resolve(self, owner, ref, loc=None):
        m = _REF.fullmatch(ref) if isinstance(ref, str) else None
        if not m:
            raise SchemaError(f"{'/'.join(loc or [owner])}: unsupported $ref {ref!r} (only '#/$defs/x' or '<name>.schema.json#/$defs/x')")
        target = self._by_file.get(m.group("file"), None) if m.group("file") else owner
        defs = self.schemas[target].get("$defs") if target else None
        if not isinstance(defs, dict) or m.group("name") not in defs:
            raise SchemaError(f"{'/'.join(loc or [owner])}: $ref {ref!r} does not resolve")
        return target, defs[m.group("name")]

    # ---------------------------------------------------------------- validation
    def errors(self, schema_name, doc) -> list[str]:
        if schema_name not in self.schemas:
            raise SchemaError(f"unknown schema {schema_name!r}")
        # first the JSON data model, everywhere in the document (also where the schema is open)
        out = [f"{_ptr(p)}: {m}" for p, m in strictjson.problems(doc)]
        if not out:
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
            out.append(f"{p}: must equal {strictjson.dumps(s['const'])}")
        if "enum" in s and not any(_json_equal(x, e) for e in s["enum"]):
            out.append(f"{p}: must be one of {strictjson.dumps(s['enum'])}")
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
