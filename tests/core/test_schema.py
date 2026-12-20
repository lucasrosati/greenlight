"""Contract validator: the JSON Schema 2020-12 subset used by schemas/v1 (ADR-0002).

Independent of any JavaScript validator: the 57-case matrix (tests/contracts/v1-cases.json) carries
its own verdicts, and the keyword tests below pin the semantics the contracts rely on.
"""
import copy
import json
import pathlib
import unittest

from greenlight_core import schema

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "schemas" / "v1"
CASES = ROOT / "tests" / "contracts" / "v1-cases.json"


def apply_patch(doc, patch):
    doc = copy.deepcopy(doc)
    for op in patch:
        *parents, last = op["path"]
        target = doc
        for key in parents:
            target = target[key]
        if op["op"] == "remove":
            del target[last]
        elif op["op"] == "set":
            target[last] = op["value"]
        else:
            raise AssertionError(f"unknown patch op {op['op']}")
    return doc


def tiny(schema_body):
    """A one-off schema set with a single schema named 't'."""
    body = {"$schema": schema.DRAFT, "$id": "https://example.invalid/t.schema.json", **schema_body}
    return schema.Validator({"t": body})


class ConformanceMatrix(unittest.TestCase):
    """AC9: every case of the A2 matrix gets its stated verdict."""

    @classmethod
    def setUpClass(cls):
        cls.v = schema.Validator.from_dir(SCHEMAS)
        cls.matrix = json.loads(CASES.read_text())
        cls.examples = {
            n: json.loads((SCHEMAS / "examples" / f"{n}.example.json").read_text())
            for n in ("project", "event", "checkpoint")
        }

    def test_matrix_has_the_57_cases(self):
        self.assertEqual(len(self.matrix["cases"]), 57)
        self.assertEqual(sum(c["valid"] for c in self.matrix["cases"]), 12)

    def test_every_case(self):
        for case in self.matrix["cases"]:
            with self.subTest(case["name"]):
                doc = apply_patch(self.examples[case["example"]], case["patch"])
                errors = self.v.errors(case["schema"], doc)
                if case["valid"]:
                    self.assertEqual(errors, [], f"expected valid: {case['name']}")
                else:
                    self.assertNotEqual(errors, [], f"expected invalid: {case['name']}")


class UnsupportedIsRejected(unittest.TestCase):
    """AC9: keywords and regex constructs outside the subset fail at schema load, not silently."""

    def test_unknown_keywords(self):
        for kw, value in [
            ("anyOf", [{"type": "string"}]),
            ("else", {"type": "string"}),
            ("maxLength", 3),
            ("exclusiveMinimum", 0),
            ("dependentRequired", {"a": ["b"]}),
            ("$dynamicRef", "#x"),
            ("unevaluatedProperties", False),
            ("requird", ["a"]),  # a typo must not be ignored
        ]:
            with self.subTest(kw):
                with self.assertRaises(schema.UnsupportedKeyword):
                    tiny({"type": "object", kw: value})

    def test_unknown_keyword_nested(self):
        with self.assertRaises(schema.UnsupportedKeyword):
            tiny({"type": "object", "properties": {"a": {"type": "string", "maxLength": 3}}})

    def test_unknown_format(self):
        with self.assertRaises(schema.UnsupportedKeyword):
            tiny({"type": "string", "format": "email"})

    def test_regex_constructs_outside_the_portable_subset(self):
        for pattern in ["(?i)abc", "(?=a)b", "(?<=a)b", "(?P<n>a)", r"(a)\1", r"\p{L}", "(?:a)"]:
            with self.subTest(pattern):
                with self.assertRaises(schema.UnsupportedKeyword):
                    tiny({"type": "string", "pattern": pattern})

    def test_external_ref_rejected(self):
        with self.assertRaises(schema.SchemaError):
            tiny({"$ref": "https://example.invalid/other.json#/x"})

    def test_dangling_ref_rejected(self):
        with self.assertRaises(schema.SchemaError):
            tiny({"$defs": {"a": {"type": "string"}}, "$ref": "#/$defs/missing"})

    def test_real_contracts_load(self):
        schema.Validator.from_dir(SCHEMAS)  # must not raise


class Keywords(unittest.TestCase):
    """Semantics the contracts rely on."""

    def ok(self, body, doc):
        self.assertEqual(tiny(body).errors("t", doc), [])

    def bad(self, body, doc):
        self.assertNotEqual(tiny(body).errors("t", doc), [])

    def test_integer_excludes_bool_and_fractions(self):
        self.ok({"type": "integer"}, 3)
        self.ok({"type": "integer"}, 3.0)
        self.bad({"type": "integer"}, True)
        self.bad({"type": "integer"}, 3.5)
        self.bad({"type": "number"}, False)

    def test_type_list_and_null(self):
        self.ok({"type": ["string", "null"]}, None)
        self.bad({"type": ["string", "null"]}, 1)

    def test_const_and_enum_do_not_confuse_bool_and_int(self):
        self.bad({"const": 1}, True)
        self.bad({"const": False}, 0)
        self.bad({"enum": [1, 2]}, True)
        self.ok({"const": 1}, 1.0)

    def test_pattern_is_a_search_and_ascii(self):
        self.ok({"type": "string", "pattern": "b"}, "abc")
        self.bad({"type": "string", "pattern": r"^\d$"}, "\u0663")  # Arabic-Indic digit is not \d

    def test_pattern_and_length_ignore_non_strings(self):
        self.ok({"pattern": "^a$", "minLength": 2}, 5)

    def test_minlength_counts_code_points(self):
        self.ok({"type": "string", "minLength": 2}, "\U0001F600a")

    def test_required_and_additional_properties(self):
        body = {"type": "object", "required": ["a"], "properties": {"a": {}}, "additionalProperties": False}
        self.ok(body, {"a": 1})
        self.bad(body, {})
        self.bad(body, {"a": 1, "b": 2})

    def test_additional_properties_schema(self):
        body = {"type": "object", "additionalProperties": {"type": ["string", "number"]}}
        self.ok(body, {"a": "x", "b": 2})
        self.bad(body, {"a": {"nested": 1}})

    def test_property_names(self):
        body = {"type": "object", "propertyNames": {"not": {"pattern": "^token$"}}}
        self.ok(body, {"tokens": 1})
        self.bad(body, {"token": 1})

    def test_one_of_requires_exactly_one(self):
        body = {"oneOf": [{"type": "integer"}, {"type": "number"}]}
        self.ok(body, 1.5)
        self.bad(body, 1)  # matches both

    def test_all_of_if_then_without_else(self):
        body = {"type": "object", "allOf": [{"if": {"properties": {"k": {"const": "a"}}},
                                              "then": {"required": ["x"]}}]}
        self.ok(body, {"k": "b"})
        self.ok(body, {"k": "a", "x": 1})
        self.bad(body, {"k": "a"})

    def test_items_unique_min_max(self):
        body = {"type": "array", "items": {"type": "integer"}, "uniqueItems": True, "minItems": 1, "maxItems": 2}
        self.ok(body, [1, 2])
        self.bad(body, [])
        self.bad(body, [1, 2, 3])
        self.bad(body, [1, 1.0])  # JSON equality: 1 == 1.0
        self.ok({"type": "array", "uniqueItems": True}, [1, True])  # but true != 1

    def test_minimum_maximum(self):
        self.ok({"minimum": 1, "maximum": 3}, 3)
        self.bad({"minimum": 1, "maximum": 3}, 0)

    def test_not(self):
        self.ok({"not": {"pattern": r"\.git$"}}, "github.com/a/b")
        self.bad({"not": {"pattern": r"\.git$"}}, "github.com/a/b.git")

    def test_date_time_format_is_checked(self):
        self.ok({"type": "string", "format": "date-time"}, "2026-12-20T12:00:00Z")
        self.bad({"type": "string", "format": "date-time"}, "2026-13-40T99:00:00Z")

    def test_error_messages_carry_the_path(self):
        errs = tiny({"type": "object", "properties": {"a": {"type": "string"}}}).errors("t", {"a": 1})
        self.assertTrue(any(e.startswith("/a") for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
