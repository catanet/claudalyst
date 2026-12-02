import copy
import json
import sys
import unittest

from claudalyst import operations, schemas
from claudalyst.operations import (Candidate, CreateRule, CreateSkill, PatchRule, PatchSkill,
                                   RetireRule, Share, Skip, TriggerTests, Unshare)
from claudalyst.schemas import (MERGE_SCHEMA, SCREEN_SCHEMA, TRIGGER_SCHEMA, WRITE_SCHEMA,
                                SchemaError, check, parse_json_answer)
from tests.helpers import temp_env, typed

R1, R2, R9 = "r-" + "0" * 11 + "1", "r-" + "0" * 11 + "2", "r-" + "0" * 11 + "9"
S1, S2 = "s-" + "0" * 11 + "1", "s-" + "0" * 11 + "2"
QUOTE = "always run the tests before you say it is done"


def candidate_dict(**over):
    value = {"type": "correction", "title": "Run tests first", "lesson": "Run tests before claiming done.",
             "evidence": [0, 2], "quote": QUOTE, "target": None, "why": "The user corrected it."}
    value.update(over)
    return value


def rule_op(**over):
    value = {"op": "create_rule", "title": "Check first", "candidate": 0, "text": "Run the tests before saying done.",
             "description": "Verify the work before reporting its status.",
             "why": "untested claims waste time", "about": "user", "tied_to": None, "requirements": ["python"]}
    value.update(over)
    return value


def skill_op(**over):
    value = {"op": "create_skill", "candidate": 0, "name": "release-check", "title": "Release checks",
             "description": "Use when releasing.",
             "body": "## When to use\nx", "requirements": [], "about": "repo",
             "trigger_tests": {"should": ["a", "b", "c"], "should_not": ["d", "e", "f"]},
             "files": {"notes.md": "text"}}
    value.update(over)
    return value


def write_answer(*ops, **over):
    value = {"operations": list(ops), "skipped": []}
    value.update(over)
    return value


def all_schemas():
    return {"SCREEN_SCHEMA": SCREEN_SCHEMA, "WRITE_SCHEMA": WRITE_SCHEMA, "TRIGGER_SCHEMA": TRIGGER_SCHEMA,
            "MERGE_SCHEMA": MERGE_SCHEMA}


class ParseJsonAnswerTests(unittest.TestCase):
    def test_write_schema_requires_title_but_leaves_format_to_validation(self):
        from claudalyst.validate import TITLE_MAX
        op = rule_op(title="x" * (TITLE_MAX + 20))
        parsed, _ = operations.parse_write_answer(write_answer(op), 1)
        self.assertEqual(typed(parsed[0], CreateRule).title, op["title"])
        del op["title"]
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(op), 1)

    def test_plain_and_fenced_json_are_accepted(self):
        self.assertEqual(parse_json_answer('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_json_answer('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_json_answer('  ```\n[1, 2]\n```  \n'), [1, 2])

    def test_invalid_json_raises_schema_error(self):
        for text in ["", "   ", "not json", '{"a": 1', '{"a": 1} {"b": 2}', "```json\n```",
                     '{"a": NaN}', '{"a": Infinity}', '{"a": 1, "a": 2}', "```\n```\n{}\n```"]:
            with self.subTest(text=text):
                with self.assertRaises(SchemaError):
                    parse_json_answer(text)

    def test_non_text_input_raises_schema_error(self):
        for value in [None, 5, b'{"a": 1}', {"a": 1}]:
            with self.subTest(value=value):
                with self.assertRaises(SchemaError):
                    parse_json_answer(value)

    def test_deep_nesting_raises_schema_error_not_recursion_error(self):
        for text in ["[" * 200000, "[" * 200000 + "]" * 200000, '{"a":' * 100000 + "1" + "}" * 100000]:
            with self.subTest(size=len(text)):
                with self.assertRaises(SchemaError):
                    parse_json_answer(text)

    def test_nesting_is_limited_by_depth_not_by_the_interpreter(self):
        limit = schemas.MAX_JSON_DEPTH
        at_limit = "[" * limit + "]" * limit
        schemas.strict_loads(at_limit)  # at the limit: accepted
        with self.assertRaises(SchemaError):
            schemas.strict_loads("[" * (limit + 1) + "]" * (limit + 1))
        with self.assertRaises(SchemaError):
            schemas.strict_loads('{"a":' * (limit + 1) + "1" + "}" * (limit + 1))
        brackets_in_a_string = '{"text": "%s"}' % ("[" * (limit * 4))
        self.assertEqual(schemas.strict_loads(brackets_in_a_string)["text"], "[" * (limit * 4))
        escaped_quote = '{"text": "a\\"[[[[", "n": 1}'
        self.assertEqual(schemas.strict_loads(escaped_quote)["n"], 1)

    def test_huge_integer_and_oversized_text_raise_schema_error(self):
        with self.assertRaises(SchemaError):
            parse_json_answer("[" + "9" * 100000 + "]")
        with self.assertRaises(SchemaError):
            parse_json_answer('"' + "a" * (schemas.MAX_ANSWER_CHARS + 1) + '"')

    def test_text_is_never_evaluated(self):
        for text in ["__import__('os').getcwd()", "{'a': 1}", "1 + 1", "[1, 2,]"]:
            with self.subTest(text=text):
                with self.assertRaises(SchemaError):
                    parse_json_answer(text)


class CheckTests(unittest.TestCase):
    def test_rejects_missing_required_and_bad_enum(self):
        schema = {"type": "object", "properties": {"k": {"type": "string", "enum": ["a", "b"]}},
                  "required": ["k"]}
        check({"k": "a"}, schema)
        with self.assertRaises(SchemaError):
            check({}, schema)
        with self.assertRaises(SchemaError):
            check({"k": "c"}, schema)

    def test_unknown_properties_are_rejected_unless_the_schema_opens_the_object(self):
        closed = {"type": "object", "properties": {"k": {"type": "string", "maxLength": 3}}}
        with self.assertRaises(SchemaError):
            check({"k": "a", "extra": 1}, closed)
        check({"k": "a", "extra": 1}, dict(closed, additionalProperties=True))
        values = dict(closed, additionalProperties={"type": "string", "maxLength": 2})
        check({"x": "ab"}, values)
        with self.assertRaises(SchemaError):
            check({"x": "abc"}, values)
        with self.assertRaises(SchemaError):
            check({"x": 1}, values)

    def test_booleans_are_not_integers_and_integers_are_not_booleans(self):
        with self.assertRaises(SchemaError):
            check(True, {"type": "integer"})
        with self.assertRaises(SchemaError):
            check(1, {"type": "boolean"})
        with self.assertRaises(SchemaError):
            check(1.0, {"type": "integer"})
        check(1, {"type": "integer"})
        check(False, {"type": "boolean"})
        with self.assertRaises(SchemaError):
            check([True], {"type": "array", "items": {"type": "integer"}, "maxItems": 3})

    def test_bounds_on_strings_arrays_integers_and_objects(self):
        with self.assertRaises(SchemaError):
            check("abcd", {"type": "string", "maxLength": 3})
        with self.assertRaises(SchemaError):
            check("ab", {"type": "string", "minLength": 3})
        with self.assertRaises(SchemaError):
            check([1, 2, 3], {"type": "array", "items": {"type": "integer"}, "maxItems": 2})
        with self.assertRaises(SchemaError):
            check([], {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 2})
        with self.assertRaises(SchemaError):
            check(-1, {"type": "integer", "minimum": 0})
        with self.assertRaises(SchemaError):
            check(5, {"type": "integer", "maximum": 4})
        with self.assertRaises(SchemaError):
            check({"a": "x", "b": "y"}, {"type": "object", "additionalProperties": {"type": "string"},
                                          "maxProperties": 1})

    def test_type_list_allows_null_and_nothing_else(self):
        schema = {"type": ["string", "null"], "maxLength": 3}
        check(None, schema)
        check("abc", schema)
        with self.assertRaises(SchemaError):
            check(1, schema)
        with self.assertRaises(SchemaError):
            check("abcd", schema)

    def test_wrong_container_types_are_rejected(self):
        with self.assertRaises(SchemaError):
            check({"a": 1}, {"type": "array", "items": {"type": "integer"}, "maxItems": 2})
        with self.assertRaises(SchemaError):
            check(["a"], {"type": "object", "properties": {}})
        with self.assertRaises(SchemaError):
            check({"a": 1}, {"type": "string", "maxLength": 5})

    def test_unsupported_schema_keyword_is_an_error(self):
        with self.assertRaises(SchemaError):
            check("a", {"type": "string", "format": "date"})

    def test_deeply_nested_values_do_not_raise_recursion_error(self):
        deep = []
        for _ in range(3000):
            deep = [deep]
        for schema in (SCREEN_SCHEMA, WRITE_SCHEMA, {"type": "string", "maxLength": 5}):
            with self.assertRaises(SchemaError):
                check(deep, schema)
        nested = {}
        for _ in range(3000):
            nested = {"candidates": nested}
        with self.assertRaises(SchemaError):
            check(nested, SCREEN_SCHEMA)
        # A nesting the schema itself describes, far beyond any real answer, is also an error.
        schema = {"type": "array", "maxItems": 1}
        for _ in range(500):
            schema = {"type": "array", "items": schema, "maxItems": 1}
        value = []
        for _ in range(500):
            value = [value]
        with self.assertRaises(SchemaError):
            check(value, schema)

    def test_string_where_object_is_expected_and_container_where_string_is_expected(self):
        with self.assertRaises(SchemaError):
            check({"candidates": [candidate_dict(title={"a": ["b"]})], "purpose": None}, SCREEN_SCHEMA)
        with self.assertRaises(SchemaError):
            check({"candidates": ["text"], "purpose": None}, SCREEN_SCHEMA)


def schema_nodes(schema, path="$"):
    """Every node of a schema with its path: properties, items, additional properties and
    each `anyOf` variant."""
    yield path, schema
    for name, sub in (schema.get("properties") or {}).items():
        yield from schema_nodes(sub, path + "." + name)
    if isinstance(schema.get("items"), dict):
        yield from schema_nodes(schema["items"], path + "[]")
    if isinstance(schema.get("additionalProperties"), dict):
        yield from schema_nodes(schema["additionalProperties"], path + ".*")
    for index, sub in enumerate(schema.get("anyOf") or []):
        yield from schema_nodes(sub, "%s|%d" % (path, index))


class SchemaConstantTests(unittest.TestCase):
    def walk(self, schema):
        return schema_nodes(schema)

    def types_of(self, schema):
        kind = schema.get("type")
        return set(kind if isinstance(kind, list) else [kind])

    def test_schemas_serialize_and_round_trip(self):
        for name, schema in all_schemas().items():
            with self.subTest(schema=name):
                self.assertEqual(json.loads(json.dumps(schema)), schema)
                self.assertEqual(schema["type"], "object")

    def test_only_supported_keywords_are_used(self):
        for name, schema in all_schemas().items():
            for path, node in self.walk(schema):
                with self.subTest(schema=name, path=path):
                    self.assertLessEqual(set(node), set(schemas.SUPPORTED_KEYWORDS))

    def test_every_string_and_array_is_bounded_and_every_object_is_closed_or_bounded(self):
        for name, schema in all_schemas().items():
            for path, node in self.walk(schema):
                kinds = self.types_of(node)
                with self.subTest(schema=name, path=path):
                    if "string" in kinds and "enum" not in node:
                        self.assertIn("maxLength", node)
                    if "array" in kinds:
                        self.assertIn("maxItems", node)
                    if "integer" in kinds:
                        self.assertIn("maximum", node)
                    if "object" in kinds:
                        self.assertIn("properties", node)
                        extra = node.get("additionalProperties", False)
                        if extra is not False:
                            self.assertIsInstance(extra, dict)
                            self.assertIn("maxProperties", node)

    def test_screen_schema_rejects_too_many_candidates_and_out_of_range_quotes(self):
        check({"candidates": [candidate_dict()]}, SCREEN_SCHEMA)
        with self.assertRaises(SchemaError):
            check({"candidates": [candidate_dict()] * (schemas.MAX_CANDIDATES + 1)}, SCREEN_SCHEMA)
        for quote in ("q" * 19, "q" * 201):
            with self.assertRaises(SchemaError):
                check({"candidates": [candidate_dict(quote=quote)]}, SCREEN_SCHEMA)


class CandidateTests(unittest.TestCase):
    def test_candidates_parse_with_chunk(self):
        got = operations.parse_candidates({"candidates": [candidate_dict(),
                                                          candidate_dict(type="procedure", quote=None)],
                                           "purpose": None}, chunk=3)
        self.assertEqual([c.type for c in got], ["correction", "procedure"])
        self.assertTrue(all(isinstance(c, Candidate) and c.chunk == 3 for c in got))
        self.assertEqual(got[0].evidence, [0, 2])
        self.assertEqual(got[0].quote, QUOTE)
        self.assertIsNone(got[1].quote)
        self.assertIsNone(got[1].target)

    def test_optional_fields_default_to_none(self):
        value = candidate_dict()
        del value["quote"], value["target"]
        got = operations.parse_candidates({"candidates": [value]}, chunk=0)
        self.assertEqual((got[0].quote, got[0].target), (None, None))

    def test_empty_list_is_valid(self):
        self.assertEqual(operations.parse_candidates({"candidates": [], "purpose": "x"}, 0), [])

    def test_bad_candidates_raise_and_never_return_a_partial_list(self):
        bad = [candidate_dict(type="other"), candidate_dict(evidence=[True]), candidate_dict(evidence=[]),
               candidate_dict(evidence=[-1]), candidate_dict(evidence=["1"]), candidate_dict(quote="short"),
               candidate_dict(quote="q" * 201), candidate_dict(title=5), candidate_dict(extra="x"),
               candidate_dict(lesson="x" * 100000), candidate_dict(evidence=list(range(100000)))]
        for item in bad:
            with self.subTest(item=str(item)[:60]):
                with self.assertRaises(SchemaError):
                    operations.parse_candidates({"candidates": [candidate_dict(), item], "purpose": None}, 0)

    def test_more_than_five_candidates_is_rejected(self):
        with self.assertRaises(SchemaError):
            operations.parse_candidates({"candidates": [candidate_dict() for _ in range(6)]}, 0)
        self.assertEqual(len(operations.parse_candidates(
            {"candidates": [candidate_dict() for _ in range(5)]}, 0)), 5)

    def test_malformed_top_level_raises(self):
        for obj in [None, [], "x", {}, {"candidates": None}, {"candidates": {}}, {"candidates": [], "more": 1}]:
            with self.subTest(obj=obj):
                with self.assertRaises(SchemaError):
                    operations.parse_candidates(obj, 0)

    def test_bad_chunk_raises(self):
        for chunk in [True, -1, "0", None]:
            with self.subTest(chunk=chunk):
                with self.assertRaises(SchemaError):
                    operations.parse_candidates({"candidates": []}, chunk)


class WriteAnswerTests(unittest.TestCase):
    def test_every_operation_parses(self):
        answer = write_answer(
            rule_op(),
            {"op": "patch_rule", "candidate": 0, "id": R1, "old": "a", "new": "b", "effect": "confirms"},
            {"op": "retire_rule", "candidate": 1, "id": R2, "replaced_by": R1},
            skill_op(),
            {"op": "patch_skill", "candidate": 1, "id": S1, "old": "x", "new": "y",
             "effect": "contradicts", "file": None},
            {"op": "share", "candidate": 1, "id": S2},
            {"op": "unshare", "candidate": 1, "id": S2},
            skipped=[{"candidate": 2, "reason": "covered", "covered_by": R1}])
        ops, skips = operations.parse_write_answer(answer, 3)
        self.assertEqual([type(o) for o in ops], [CreateRule, PatchRule, RetireRule, CreateSkill,
                                                  PatchSkill, Share, Unshare])
        rule, patch, retire = typed(ops[0], CreateRule), typed(ops[1], PatchRule), typed(ops[2], RetireRule)
        skill, skill_patch = typed(ops[3], CreateSkill), typed(ops[4], PatchSkill)
        share, unshare = typed(ops[5], Share), typed(ops[6], Unshare)
        self.assertEqual((rule.candidate, rule.about, rule.tied_to, rule.requirements),
                         (0, "user", None, ["python"]))
        self.assertEqual((patch.id, patch.old, patch.new, patch.effect), (R1, "a", "b", "confirms"))
        self.assertEqual(retire.replaced_by, R1)
        self.assertIsInstance(skill.trigger_tests, TriggerTests)
        self.assertEqual(skill.trigger_tests.should, ["a", "b", "c"])
        self.assertEqual(skill.trigger_tests.should_not, ["d", "e", "f"])
        self.assertEqual(skill.files, {"notes.md": "text"})
        self.assertEqual((skill_patch.effect, skill_patch.file), ("contradicts", None))
        self.assertEqual((share.id, unshare.id), (S2, S2))
        self.assertEqual(skips, [Skip(candidate=2, reason="covered", covered_by=R1)])

    def test_optional_fields_default(self):
        ops, skips = operations.parse_write_answer(write_answer(
            {"op": "create_rule", "title": "Check first", "description": "Review", "candidate": 0,
             "text": "t", "why": "w", "about": "repo"},
            {"op": "retire_rule", "candidate": 0, "id": R1},
            skipped=[{"candidate": 1, "reason": "r"}]), 2)
        self.assertEqual((typed(ops[0], CreateRule).tied_to, typed(ops[0], CreateRule).requirements),
                         (None, []))
        self.assertIsNone(typed(ops[1], RetireRule).replaced_by)
        self.assertIsNone(skips[0].covered_by)

    def test_patch_skill_file_forms(self):
        add = {"op": "patch_skill", "candidate": 0, "id": S1, "old": "", "new": "content",
               "effect": "confirms", "file": "extra.md"}
        ops, _ = operations.parse_write_answer(write_answer(add), 1)
        first = typed(ops[0], PatchSkill)
        self.assertEqual((first.old, first.file), ("", "extra.md"))
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(dict(add, file=None)), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(dict(add, old="", file=None)), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(
                {"op": "patch_rule", "candidate": 0, "id": R1, "old": "", "new": "b",
                 "effect": "confirms"}), 1)

    def test_unknown_operation_raises(self):
        for op in ["delete_everything", "skip", "", "CREATE_RULE"]:
            with self.subTest(op=op):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(rule_op(op=op)), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer({"candidate": 0}), 1)

    def test_candidate_index_out_of_range_raises(self):
        for index in [1, 5, -1, True, "0", 1.0, None]:
            with self.subTest(index=index):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(rule_op(candidate=index)), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(
                skipped=[{"candidate": 3, "reason": "r", "covered_by": None}]), 3)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(rule_op(candidate=0)), 0)

    def test_replaced_by_candidate_reference_is_kept_as_given(self):
        ops, _ = operations.parse_write_answer(write_answer(
            rule_op(candidate=0),
            {"op": "retire_rule", "candidate": 1, "id": R9, "replaced_by": "candidate:0"}), 2)
        self.assertEqual(typed(ops[1], RetireRule).replaced_by, "candidate:0")

    def test_replaced_by_candidate_reference_must_be_well_formed_and_in_range(self):
        for ref in ["candidate:", "candidate:x", "candidate:-1", "candidate:2", "candidate:0 ",
                    "candidate:٣", "candidate:1:2", ""]:
            with self.subTest(ref=ref):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(
                        {"op": "retire_rule", "candidate": 0, "id": R1, "replaced_by": ref}), 2)

    @temp_env()
    def test_missing_required_field_raises(self):
        full = {"create_rule": rule_op(), "create_skill": skill_op(),
                "patch_rule": {"op": "patch_rule", "candidate": 0, "id": R1, "old": "a", "new": "b",
                               "effect": "confirms"},
                "patch_skill": {"op": "patch_skill", "candidate": 0, "id": S1, "old": "a", "new": "b",
                                "effect": "confirms"},
                "retire_rule": {"op": "retire_rule", "candidate": 0, "id": R1},
                "share": {"op": "share", "candidate": 0, "id": R1},
                "unshare": {"op": "unshare", "candidate": 0, "id": R1}}
        optional = {"tied_to", "requirements", "files", "file", "replaced_by"}
        for name, op in full.items():
            operations.parse_write_answer(write_answer(op), 1)
            for key in op:
                if key in optional or key == "op":
                    continue
                with self.subTest(op=name, missing=key):
                    broken = dict(op)
                    del broken[key]
                    with self.assertRaises(SchemaError):
                        operations.parse_write_answer(write_answer(broken), 1)

    def test_fields_of_another_operation_are_rejected(self):
        for op in [{"op": "share", "candidate": 0, "id": S1, "old": "x"},
                   rule_op(files={"a": "b"}),
                   skill_op(effect="confirms"),
                   {"op": "retire_rule", "candidate": 0, "id": R1, "text": "x"},
                   rule_op(unknown="x")]:
            with self.subTest(op=op["op"]):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(op), 1)

    def test_bad_enums_and_types_raise(self):
        bad = [rule_op(about="everyone"), rule_op(requirements="python"), rule_op(requirements=[1]),
               rule_op(text=["x"]), rule_op(text={"a": "b"}), rule_op(text=None),
               skill_op(trigger_tests=None), skill_op(trigger_tests={"should": ["a"]}),
               skill_op(trigger_tests={"should": "a", "should_not": []}),
               skill_op(files=["a"]), skill_op(files={"a": 1}), skill_op(files={"": "x"}),
               skill_op(files={"k" * 1000: "x"}),
               skill_op(files={str(i): "x" for i in range(10000)}),
               {"op": "patch_rule", "candidate": 0, "id": R1, "old": "a", "new": "b", "effect": "maybe"}]
        for op in bad:
            with self.subTest(op=str(op)[:80]):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(op), 1)

    def test_huge_strings_and_thousands_of_items_raise(self):
        props = WRITE_SCHEMA["properties"]
        over_ops = props["operations"]["maxItems"] + 1
        over_skips = props["skipped"]["maxItems"] + 1
        bad = [rule_op(text="x" * 10 ** 6), rule_op(requirements=["a"] * 10000),
               skill_op(body="x" * 10 ** 6), skill_op(name="n" * 5000),
               skill_op(trigger_tests={"should": ["a"] * 10000, "should_not": ["b", "c", "d"]})]
        for op in bad:
            with self.subTest(op=str(op)[:50]):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(op), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(*[rule_op() for _ in range(over_ops)]), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(
                skipped=[{"candidate": 0, "reason": "r"} for _ in range(over_skips)]), 1)

    def test_nested_structures_where_strings_are_expected_raise(self):
        deep = []
        for _ in range(sys.getrecursionlimit() + 100):
            deep = [deep]
        for field in ["text", "why", "about", "tied_to"]:
            with self.subTest(field=field):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(rule_op(**{field: deep})), 1)

    def test_one_bad_operation_means_no_result(self):
        answer = write_answer(rule_op(), rule_op(about="nobody"))
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(answer, 1)
        answer = write_answer(rule_op(), skipped=[{"candidate": 9, "reason": "r"}])
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(answer, 1)

    def test_malformed_top_level_raises(self):
        for obj in [None, [], "x", {}, {"operations": []}, {"skipped": []}, {"operations": {}, "skipped": []},
                    write_answer(extra=1)]:
            with self.subTest(obj=str(obj)):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(obj, 1)

    def test_bad_candidate_count_raises(self):
        for count in [True, -1, "1", None]:
            with self.subTest(count=count):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(), count)

    def test_empty_answer_is_valid(self):
        self.assertEqual(operations.parse_write_answer(write_answer(), 0), ([], []))

    def test_parse_does_not_modify_its_input(self):
        answer = write_answer(skill_op(), skipped=[{"candidate": 1, "reason": "r"}])
        before = copy.deepcopy(answer)
        ops, _ = operations.parse_write_answer(answer, 2)
        skill = typed(ops[0], CreateSkill)
        skill.files["new"] = "x"
        skill.trigger_tests.should.append("z")
        self.assertEqual(answer, before)


class TriggerSchemaTests(unittest.TestCase):
    def test_judgments_are_checked(self):
        check({"judgments": [{"index": 0, "loads": True}]}, TRIGGER_SCHEMA)
        for value in [{"judgments": [{"index": 0, "loads": "yes"}]},
                      {"judgments": [{"index": True, "loads": True}]},
                      {"judgments": [{"index": 0}]},
                      {"judgments": [{"index": 0, "loads": True, "x": 1}]},
                      {"judgments": [{"index": 0, "loads": True}] * 1000}]:
            with self.subTest(value=str(value)[:50]):
                with self.assertRaises(SchemaError):
                    check(value, TRIGGER_SCHEMA)


class MergeSchemaTests(unittest.TestCase):
    def entry(self, **over):
        value = {"keep": R1, "absorb": [R2], "old": None, "new": None, "about": "repo"}
        value.update(over)
        return value

    def test_a_merge_answer_is_checked(self):
        check({"merges": []}, MERGE_SCHEMA)
        check({"merges": [self.entry(), self.entry(keep=S1, absorb=[S2], old="a", new="b",
                                                    about="user")]}, MERGE_SCHEMA)
        bad_entry = self.entry()
        del bad_entry["new"]
        for value in [{"merges": [bad_entry]},
                      {"merges": [self.entry(x=1)]},
                      {"merges": [self.entry(keep="r-1")]},
                      {"merges": [self.entry(keep="not an id\n" + "0" * 4)]},
                      {"merges": [self.entry(absorb=[])]},
                      {"merges": [self.entry(absorb=[R2] * 10)]},
                      {"merges": [self.entry(about="everyone")]},
                      {"merges": [self.entry(old="a\u2028b", new="x")]},
                      {"merges": [self.entry()] * 6},
                      {"merges": [self.entry()], "extra": 1}]:
            with self.subTest(value=str(value)[:60]):
                with self.assertRaises(SchemaError):
                    check(value, MERGE_SCHEMA)

    def test_ids_are_single_line_and_the_answer_goes_over_the_wire_without_our_keywords(self):
        with self.assertRaises(SchemaError):
            check({"merges": [self.entry(keep=R1 + "\n")]}, MERGE_SCHEMA)
        self.assertIn("singleLine", json.dumps(MERGE_SCHEMA))
        self.assertNotIn("singleLine", json.dumps(schemas.wire(MERGE_SCHEMA)))


BAD_STRINGS = ["a\ud800b", "a\x00b", "a\x1bb", "a\x85b", "a\u2028b", "a\u2029b", "a\x7fb"]


class StringContentTests(unittest.TestCase):
    def test_checker_rejects_surrogates_controls_and_separators(self):
        for text in BAD_STRINGS:
            with self.subTest(text=repr(text)):
                with self.assertRaises(SchemaError):
                    check(text, {"type": "string", "maxLength": 20})
                with self.assertRaises(SchemaError):
                    check({text: 1}, {"type": "object", "properties": {}, "additionalProperties": True})
        check("a\nb\tc", {"type": "string", "maxLength": 20})

    def test_json_text_path_rejects_them_too(self):
        for text in BAD_STRINGS:
            with self.subTest(text=repr(text)):
                value = parse_json_answer(json.dumps({"text": text}))
                with self.assertRaises(SchemaError):
                    check(value, {"type": "object", "properties": {"text": {"type": "string", "maxLength": 20}},
                                  "additionalProperties": False})
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(rule_op(text=text)), 1)

    def test_single_line_rejects_line_breaks_and_tabs(self):
        schema = {"type": "string", "maxLength": 20, "singleLine": True}
        for text in ["a\nb", "a\rb", "a\tb"]:
            with self.assertRaises(SchemaError):
                check(text, schema)
        check("a b", schema)

    def test_single_line_fields_in_the_write_answer(self):
        for field_name in ["text", "why", "tied_to"]:
            with self.assertRaises(SchemaError):
                operations.parse_write_answer(write_answer(rule_op(**{field_name: "a\nb"})), 1)
        for field_name in ["name", "description"]:
            with self.assertRaises(SchemaError):
                operations.parse_write_answer(write_answer(skill_op(**{field_name: "a\nb"})), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(rule_op(requirements=["a\nb"])), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(skill_op(files={"a\nb": "x"})), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(
                skill_op(trigger_tests={"should": ["a\nb", "b", "c"], "should_not": ["d", "e", "f"]})), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(skipped=[{"candidate": 0, "reason": "a\nb"}]), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(
                skipped=[{"candidate": 0, "reason": "r", "covered_by": "a\nb"}]), 1)
        with self.assertRaises(SchemaError):
            operations.parse_candidates({"candidates": [candidate_dict(title="a\nb")]}, 0)
        with self.assertRaises(SchemaError):
            operations.parse_candidates(
                {"candidates": [candidate_dict(type="skill_feedback", target="a\nb")]}, 0)

    def test_multiline_text_is_allowed_where_the_schema_allows_it(self):
        ops, _ = operations.parse_write_answer(write_answer(skill_op(body="line one\nline two")), 1)
        self.assertIn("\n", typed(ops[0], CreateSkill).body)


class WireTests(unittest.TestCase):
    def test_wire_form_holds_only_standard_keywords_and_leaves_the_original(self):
        before = copy.deepcopy(all_schemas())
        walker = SchemaConstantTests()
        for name, schema in all_schemas().items():
            wired = schemas.wire(schema)
            json.dumps(wired)
            for path, node in SchemaShapeTests().nodes(wired):
                with self.subTest(schema=name, path=path):
                    self.assertLessEqual(set(node), set(schemas.WIRE_KEYWORDS))
        self.assertEqual(all_schemas(), before)
        self.assertIn("singleLine", json.dumps(WRITE_SCHEMA))
        self.assertNotIn("singleLine", json.dumps(schemas.wire(WRITE_SCHEMA)))
        self.assertIsNotNone(walker)


class ReplacementAndIdTests(unittest.TestCase):
    def retire(self, ref):
        return {"op": "retire_rule", "candidate": 1, "id": R1, "replaced_by": ref}

    def test_reference_needs_a_create_rule_for_that_candidate(self):
        ok, _ = operations.parse_write_answer(write_answer(rule_op(candidate=0), self.retire("candidate:0")), 2)
        self.assertEqual(typed(ok[1], RetireRule).replaced_by, "candidate:0")
        share = {"op": "share", "candidate": 0, "id": S1}
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(share, self.retire("candidate:0")), 2)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(self.retire("candidate:0")), 2)

    def test_reference_spelling_is_canonical_only(self):
        for ref in ["candidate:00", "candidate:01", "Candidate:0", " candidate:0", "candidate:0 ",
                    "candidate: 0"]:
            with self.subTest(ref=ref):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(rule_op(candidate=0), self.retire(ref)), 2)

    def test_other_replaced_by_values_must_be_rule_ids(self):
        for ref in ["../x", "r1", S1, "R-" + "0" * 12, "r-" + "0" * 11 + "G"]:
            with self.subTest(ref=ref):
                with self.assertRaises(SchemaError):
                    operations.parse_write_answer(write_answer(self.retire(ref)), 2)

    def test_id_shapes_per_operation(self):
        for bad_id in ["../x", "", "r-1", "r-" + "0" * 13, "r-" + "A" * 12, " " + R1]:
            items = {
                "patch_rule": {"op": "patch_rule", "candidate": 0, "id": bad_id, "old": "a", "new": "b",
                               "effect": "confirms"},
                "retire_rule": {"op": "retire_rule", "candidate": 0, "id": bad_id},
                "share": {"op": "share", "candidate": 0, "id": bad_id},
                "unshare": {"op": "unshare", "candidate": 0, "id": bad_id}}
            for op, item in items.items():
                with self.subTest(op=op, id=bad_id):
                    with self.assertRaises(SchemaError):
                        operations.parse_write_answer(write_answer(item), 1)
            with self.assertRaises(SchemaError):
                operations.parse_write_answer(write_answer(
                    {"op": "patch_skill", "candidate": 0, "id": bad_id, "old": "a", "new": "b",
                     "effect": "confirms"}), 1)
        wrong_kind = [
            {"op": "patch_rule", "candidate": 0, "id": S1, "old": "a", "new": "b", "effect": "confirms"},
            {"op": "retire_rule", "candidate": 0, "id": S1},
            {"op": "patch_skill", "candidate": 0, "id": R1, "old": "a", "new": "b", "effect": "confirms"}]
        for item in wrong_kind:
            with self.assertRaises(SchemaError):
                operations.parse_write_answer(write_answer(item), 1)
        ops, _ = operations.parse_write_answer(write_answer(
            {"op": "share", "candidate": 0, "id": R1}, {"op": "unshare", "candidate": 0, "id": S1}), 1)
        self.assertEqual(len(ops), 2)


class SchemaShapeTests(unittest.TestCase):
    def nodes(self, schema):
        return schema_nodes(schema)

    def test_every_constant_validates(self):
        for name, schema in all_schemas().items():
            with self.subTest(schema=name):
                schemas.validate_schema(schema)

    def test_validate_schema_rejects_bad_schemas(self):
        for bad in [{"type": "strng"}, {"type": []}, {"foo": 1}, {"required": ["x"]},
                    {"type": "object", "properties": {"a": {"type": "nope"}}},
                    {"type": "string", "maxLength": True}, {"anyOf": []}, {"pattern": "("},
                    {"type": "integer", "anyOf": [{"enum": ["x"]}]},
                    {"anyOf": [{"type": "string", "maxLength": 1}], "maxLength": 1}]:
            with self.subTest(schema=bad):
                with self.assertRaises(SchemaError):
                    schemas.validate_schema(bad)
        with self.assertRaises(SchemaError):
            check("x", {"type": "strng"})

    def test_additional_properties_is_explicit_on_every_object(self):
        walker = SchemaConstantTests()
        for name, schema in all_schemas().items():
            for path, node in self.nodes(schema):
                if "object" in walker.types_of(node):
                    with self.subTest(schema=name, path=path):
                        self.assertIn("additionalProperties", node)

    def test_operation_schema_and_parser_come_from_one_table(self):
        variants = WRITE_SCHEMA["properties"]["operations"]["items"]["anyOf"]
        self.assertEqual({v["properties"]["op"]["enum"][0] for v in variants}, set(schemas.OPERATION_FIELDS))
        for variant in variants:
            op = variant["properties"]["op"]["enum"][0]
            required, optional = schemas.OPERATION_FIELDS[op]
            self.assertEqual(set(variant["properties"]), {"op", "candidate"} | set(required) | set(optional))
            self.assertEqual(set(variant["required"]), {"op", "candidate"} | set(required))
            self.assertIs(variant["additionalProperties"], False)

    def test_missing_field_fails_in_the_schema_and_names_the_operation(self):
        item = rule_op()
        del item["text"]
        with self.assertRaises(SchemaError) as caught:
            check(write_answer(item), WRITE_SCHEMA)
        self.assertIn("create_rule", str(caught.exception))

    def test_limits_match_later_validation(self):
        props = {v["properties"]["op"]["enum"][0]: v["properties"]
                 for v in WRITE_SCHEMA["properties"]["operations"]["items"]["anyOf"]}
        self.assertLessEqual(props["create_skill"]["name"]["maxLength"], 64)
        self.assertLessEqual(props["create_skill"]["description"]["maxLength"], 300)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(skill_op(name="n" * 65)), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(skill_op(description="d" * 301)), 1)
        three = ["a", "b", "c"]
        operations.parse_write_answer(write_answer(skill_op(
            trigger_tests={"should": three, "should_not": three})), 1)
        for should, should_not in ((three[:2], three), (three + ["d"], three),
                                   (three, three[:2]), (three, three + ["d"])):
            with self.assertRaises(SchemaError):
                operations.parse_write_answer(write_answer(skill_op(
                    trigger_tests={"should": should, "should_not": should_not})), 1)
        seven = [{"index": 0, "loads": True}] * 7
        with self.assertRaises(SchemaError):
            check({"judgments": seven}, TRIGGER_SCHEMA)
        with self.assertRaises(SchemaError):
            check({"judgments": [{"index": 6, "loads": True}]}, TRIGGER_SCHEMA)

    def test_candidate_cap_constant_is_used_by_schema_and_parser(self):
        self.assertEqual(SCREEN_SCHEMA["properties"]["candidates"]["maxItems"], schemas.MAX_CANDIDATES)
        self.assertIs(operations.MAX_CANDIDATES, schemas.MAX_CANDIDATES)
        too_many = [candidate_dict() for _ in range(schemas.MAX_CANDIDATES + 1)]
        with self.assertRaises(SchemaError):
            operations.parse_candidates({"candidates": too_many}, 0)


class CandidateRulesTests(unittest.TestCase):
    def test_evidence_limits_and_duplicates(self):
        for evidence in [[1, 1], list(range(21)), [100001]]:
            with self.subTest(evidence=evidence):
                with self.assertRaises(SchemaError):
                    operations.parse_candidates({"candidates": [candidate_dict(evidence=evidence)]}, 0)
        operations.parse_candidates({"candidates": [candidate_dict(evidence=[0, 100000])]}, 0)

    def test_feedback_and_shared_skill_need_a_target(self):
        for kind in ("skill_feedback", "shared_skill"):
            for target in (None, ""):
                with self.subTest(kind=kind, target=target):
                    with self.assertRaises(SchemaError):
                        operations.parse_candidates(
                            {"candidates": [candidate_dict(type=kind, target=target)]}, 0)
            got = operations.parse_candidates(
                {"candidates": [candidate_dict(type=kind, target="skill-x")]}, 0)
            self.assertEqual(got[0].target, "skill-x")


class CandidateAccountingTests(unittest.TestCase):
    def test_operation_plus_skip_or_two_skips_is_an_error(self):
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(rule_op(), skipped=[{"candidate": 0, "reason": "r"}]), 1)
        with self.assertRaises(SchemaError):
            operations.parse_write_answer(write_answer(skipped=[{"candidate": 0, "reason": "r"},
                                                                {"candidate": 0, "reason": "s"}]), 1)

    def test_several_operations_and_unanswered_candidates_are_allowed(self):
        ops, skips = operations.parse_write_answer(write_answer(rule_op(), rule_op(text="Other rule.")), 3)
        self.assertEqual((len(ops), skips), (2, []))


class PatternAndOpTests(unittest.TestCase):
    def test_pattern_alone_does_not_let_a_trailing_newline_through(self):
        schema = {"type": "string", "maxLength": 10, "pattern": "^ab$"}
        check("ab", schema)
        for text in ["ab\n", "ab\r", "a\nb"]:
            with self.assertRaises(SchemaError):
                check(text, schema)

    def test_unknown_op_error_names_op_and_lists_allowed_values(self):
        with self.assertRaises(SchemaError) as caught:
            check(write_answer(rule_op(op="bogus")), WRITE_SCHEMA)
        message = str(caught.exception)
        self.assertIn("op", message)
        self.assertIn("create_rule", message)


class NumberAndLoaderTests(unittest.TestCase):
    def test_long_numbers_are_rejected_before_conversion(self):
        for text in ["[" + "9" * 21 + "]", "[1." + "0" * 30 + "]", "[1e" + "9" * 30 + "]", "-" + "9" * 25]:
            with self.subTest(text=text[:20]):
                with self.assertRaises(SchemaError):
                    parse_json_answer(text)
                with self.assertRaises(SchemaError):
                    schemas.strict_loads(text)
        self.assertEqual(parse_json_answer("[12345678901234567890]"), [12345678901234567890])
        with self.assertRaises(SchemaError):
            parse_json_answer("[1e999]")

    def test_strict_loads_rejects_duplicates_constants_and_non_text(self):
        for text in ['{"a": 1, "a": 2}', "[NaN]", "[-Infinity]", "{", "", None, b"{}"]:
            with self.subTest(text=text):
                with self.assertRaises(SchemaError):
                    schemas.strict_loads(text)
        self.assertEqual(schemas.strict_loads('{"a": [1, 2.5, null]}'), {"a": [1, 2.5, None]})


if __name__ == "__main__":
    unittest.main()
