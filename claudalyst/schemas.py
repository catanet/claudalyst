"""Schemas for model answers, a checker for the subset of JSON Schema they use, and a strict loader.

A model's answer is untrusted. `check` accepts a value only when it matches the schema exactly:
objects are closed (an unknown property is an error) unless `additionalProperties` is a schema for
the values, a boolean is never an integer, and no string holds a surrogate, a control character
other than newline and tab, or a Unicode line or paragraph separator. `singleLine` (a keyword of
this module, removed by `wire`) also forbids newline and tab. `anyOf` stands alone: a schema
that pairs it with any other keyword is rejected.
"""

import copy
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

# Keywords `check` understands; a schema that uses any other keyword is rejected.
SUPPORTED_KEYWORDS = ("type", "properties", "required", "additionalProperties", "enum", "items",
                      "anyOf", "minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum",
                      "maxProperties", "pattern", "singleLine")

# The keywords every JSON Schema implementation knows: the ones that go on the wire.
WIRE_KEYWORDS = tuple(k for k in SUPPORTED_KEYWORDS if k != "singleLine")

# Longest answer text that is parsed, in characters.
MAX_ANSWER_CHARS = 2000000

# Longest number literal that is converted, in characters.
MAX_NUMBER_CHARS = 20

# Deepest schema nesting that is followed.
MAX_SCHEMA_DEPTH = 32

# At most this many candidates per screen answer.
MAX_CANDIDATES = 5

_TYPES = ("object", "array", "string", "integer", "boolean", "null")
_FENCE = re.compile(r"\A```[A-Za-z0-9_+-]*[ \t]*\r?\n(.*?)\r?\n?[ \t]*```\Z", re.DOTALL)
# Surrogates, C0 and C1 controls except newline and tab, line and paragraph separators.
_BAD_CHARS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]")
_LINE_BREAKS = re.compile("[\n\r\t]")


class SchemaError(ValueError):
    """A value does not match its schema, or text is not one JSON value."""


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def _fail(path: str, message: str) -> None:
    raise SchemaError("%s: %s" % (path, message))


def _check_text(value: str, single_line: bool, path: str) -> None:
    if _BAD_CHARS.search(value):
        _fail(path, "holds a surrogate or control character")
    if single_line and _LINE_BREAKS.search(value):
        _fail(path, "must be one line")


def _check(value: Any, schema: dict, path: str, depth: int) -> None:
    if depth > MAX_SCHEMA_DEPTH:
        _fail(path, "nested too deeply")
    if not isinstance(schema, dict):
        _fail(path, "a schema must be an object")
    for key in schema:
        if key not in SUPPORTED_KEYWORDS:
            _fail(path, "unsupported schema keyword %r" % (key,))
    if "anyOf" in schema:
        if len(schema) > 1:
            _fail(path, "anyOf must stand alone")
        _check_any_of(value, schema["anyOf"], path, depth)
        return
    kind = _kind(value)
    wanted = schema.get("type")
    if wanted is not None:
        allowed = wanted if isinstance(wanted, list) else [wanted]
        for name in allowed:
            if name not in _TYPES:
                _fail(path, "unknown schema type %r" % (name,))
        if kind not in allowed:
            _fail(path, "expected %s, got %s" % ("/".join(allowed), kind))
    if "enum" in schema and not any(kind == _kind(c) and value == c for c in schema["enum"]):
        _fail(path, "not one of the allowed values")
    if kind == "string":
        _check_string(value, schema, path)
    elif kind == "integer":
        if value < schema.get("minimum", value):
            _fail(path, "below %s" % schema["minimum"])
        if value > schema.get("maximum", value):
            _fail(path, "above %s" % schema["maximum"])
    elif kind == "array":
        if len(value) > schema.get("maxItems", len(value)):
            _fail(path, "more than %s items" % schema["maxItems"])
        if len(value) < schema.get("minItems", 0):
            _fail(path, "fewer than %s items" % schema["minItems"])
        if "items" in schema:
            for index, item in enumerate(value):
                _check(item, schema["items"], "%s[%d]" % (path, index), depth + 1)
    elif kind == "object":
        _check_object(value, schema, path, depth)


def _check_string(value: str, schema: dict, path: str) -> None:
    _check_text(value, bool(schema.get("singleLine")), path)
    if len(value) > schema.get("maxLength", len(value)):
        _fail(path, "longer than %s characters" % schema["maxLength"])
    if len(value) < schema.get("minLength", 0):
        _fail(path, "shorter than %s characters" % schema["minLength"])
    if "pattern" in schema and ("\n" in value or "\r" in value):
        _fail(path, "does not have the required form")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        _fail(path, "does not have the required form")


def _check_any_of(value: Any, variants: list, path: str, depth: int) -> None:
    """The value must match one variant; a variant is picked by its `op` when the value names one."""
    named = value.get("op") if isinstance(value, dict) else None
    if isinstance(named, str):
        for variant in variants:
            ops = variant.get("properties", {}).get("op", {}).get("enum", [])
            if named in ops:
                try:
                    _check(value, variant, path, depth + 1)
                except SchemaError as exc:
                    raise SchemaError("%s (operation %r)" % (exc, named))
                return
    if isinstance(named, str):
        allowed = [o for v in variants for o in v.get("properties", {}).get("op", {}).get("enum", [])]
        _fail(path, "op %r is not one of %s" % (named[:40], allowed))
    for variant in variants:
        try:
            _check(value, variant, path, depth + 1)
            return
        except SchemaError:
            continue
    _fail(path, "matches none of the allowed forms")


def _check_object(value: dict, schema: dict, path: str, depth: int) -> None:
    if len(value) > schema.get("maxProperties", len(value)):
        _fail(path, "more than %s properties" % schema["maxProperties"])
    properties = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in value:
            _fail(path, "missing required property %r" % (name,))
    extra = schema.get("additionalProperties", False)
    for name, item in value.items():
        child = "%s.%s" % (path, repr(name if len(name) <= 40 else name[:40] + "..."))
        _check_text(name, True, child)
        if name in properties:
            _check(item, properties[name], child, depth + 1)
        elif extra is True:
            continue
        elif isinstance(extra, dict):
            _check(item, extra, child, depth + 1)
        else:
            _fail(child, "unknown property")


def check(value: Any, schema: dict) -> None:
    """Raise SchemaError unless `value` matches `schema`."""
    try:
        _check(value, schema, "$", 0)
    except RecursionError:
        raise SchemaError("$: nested too deeply")


def validate_schema(schema: Any, depth: int = 0) -> None:
    """Raise SchemaError unless `schema` itself is well formed and uses supported keywords only."""
    if depth > MAX_SCHEMA_DEPTH:
        raise SchemaError("schema nested too deeply")
    if not isinstance(schema, dict):
        raise SchemaError("a schema must be an object")
    if "anyOf" in schema and len(schema) > 1:
        raise SchemaError("anyOf must stand alone: its siblings would not be checked")
    for key, item in schema.items():
        if key not in SUPPORTED_KEYWORDS:
            raise SchemaError("unsupported schema keyword %r" % (key,))
        if key == "type":
            names = item if isinstance(item, list) else [item]
            if not names or any(n not in _TYPES for n in names):
                raise SchemaError("unknown schema type %r" % (item,))
        elif key == "properties":
            if not isinstance(item, dict):
                raise SchemaError("properties must be an object")
            for sub in item.values():
                validate_schema(sub, depth + 1)
        elif key == "required":
            names = schema.get("properties", {})
            if not isinstance(item, list) or any(n not in names for n in item):
                raise SchemaError("required names a property the schema does not declare")
        elif key == "additionalProperties":
            if isinstance(item, dict):
                validate_schema(item, depth + 1)
            elif not isinstance(item, bool):
                raise SchemaError("additionalProperties must be a boolean or a schema")
        elif key == "items":
            validate_schema(item, depth + 1)
        elif key == "anyOf":
            if not isinstance(item, list) or not item:
                raise SchemaError("anyOf must be a non-empty list")
            for sub in item:
                validate_schema(sub, depth + 1)
        elif key == "enum":
            if not isinstance(item, list) or not item:
                raise SchemaError("enum must be a non-empty list")
        elif key == "pattern":
            try:
                re.compile(item)
            except (re.error, TypeError):
                raise SchemaError("pattern does not compile")
        elif key == "singleLine":
            if not isinstance(item, bool):
                raise SchemaError("singleLine must be a boolean")
        elif isinstance(item, bool) or not isinstance(item, int):
            raise SchemaError("%s must be an integer" % key)


def wire(schema: dict) -> dict:
    """A deep copy of a schema without this module's own keywords, for the print-mode executable."""
    def walk(node: Any) -> Any:
        result = {}  # type: Dict[str, Any]
        for key, item in node.items():
            if key == "singleLine":
                continue
            if key == "properties":
                result[key] = {name: walk(sub) for name, sub in item.items()}
            elif key in ("items", "additionalProperties") and isinstance(item, dict):
                result[key] = walk(item)
            elif key == "anyOf":
                result[key] = [walk(sub) for sub in item]
            else:
                result[key] = copy.deepcopy(item)
        return result
    return walk(schema)


def _reject_constant(name: str) -> Any:
    raise SchemaError("not JSON: " + name)


def _no_duplicates(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result = {}  # type: Dict[str, Any]
    for key, value in pairs:
        if key in result:
            raise SchemaError("duplicate key in JSON object")
        result[key] = value
    return result


MAX_JSON_DEPTH = 64  # nesting of arrays and objects any accepted text may reach


def _too_deep(text: str, limit: int = MAX_JSON_DEPTH) -> bool:
    """Whether arrays and objects in `text` nest deeper than `limit`, ignoring string contents.

    Decided by one pass over the text before parsing, so the limit never depends on the
    interpreter's recursion limit or stack size.
    """
    depth = 0
    in_string = escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > limit:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def strict_loads(text: str, max_number_chars: int = MAX_NUMBER_CHARS,
                 max_chars: int = MAX_ANSWER_CHARS) -> Any:
    """Parse text that is exactly one JSON value; the loader for every model-produced text.

    Rejects non-text, text over MAX_ANSWER_CHARS, nesting deeper than MAX_JSON_DEPTH, duplicate
    keys, NaN and the infinities, and number literals over `max_number_chars` characters
    (checked before conversion). Never raises anything but SchemaError.
    """
    if not isinstance(text, str):
        raise SchemaError("answer is not text")
    if len(text) > max_chars:
        raise SchemaError("answer is too long")
    if _too_deep(text):
        raise SchemaError("answer is nested too deeply")

    def parse_int(literal: str) -> int:
        if len(literal) > max_number_chars:
            raise SchemaError("number is too long")
        return int(literal)

    def parse_float(literal: str) -> float:
        if len(literal) > max_number_chars:
            raise SchemaError("number is too long")
        number = float(literal)
        if not math.isfinite(number):
            raise SchemaError("number is out of range")
        return number

    try:
        return json.loads(text, parse_int=parse_int, parse_float=parse_float,
                          parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except SchemaError:
        raise
    except RecursionError:
        raise SchemaError("answer is nested too deeply")
    except ValueError as exc:
        raise SchemaError("answer is not valid JSON: %s" % str(exc)[:80])


def cap_numbers(value: Any, max_number_chars: int = MAX_NUMBER_CHARS) -> None:
    """Raise SchemaError when an integer inside an already parsed value is over the length cap."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, int) and not isinstance(item, bool) and len(str(item)) > max_number_chars:
            raise SchemaError("number is too long")


def parse_json_answer(text: str) -> Any:
    """Parse text that is one JSON value, optionally inside one code fence; never evaluates it."""
    if not isinstance(text, str):
        raise SchemaError("answer is not text")
    if len(text) > MAX_ANSWER_CHARS:
        raise SchemaError("answer is too long")
    body = text.strip()
    fenced = _FENCE.match(body)
    if fenced:
        body = fenced.group(1).strip()
    if not body:
        raise SchemaError("answer is empty")
    return strict_loads(body)


def _string(limit: int, minimum: int = 0, single_line: bool = False,
            pattern: Optional[str] = None) -> dict:
    schema = {"type": "string", "maxLength": limit}  # type: Dict[str, Any]
    if minimum:
        schema["minLength"] = minimum
    if single_line:
        schema["singleLine"] = True
    if pattern:
        schema["pattern"] = pattern
    return schema


def _line(limit: int, minimum: int = 1, pattern: Optional[str] = None) -> dict:
    return _string(limit, minimum, True, pattern)


def _nullable(schema: dict) -> dict:
    return dict(schema, type=["string", "null"])


def _object(properties: dict, required: List[str]) -> dict:
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


def _index(maximum: int = 1000000) -> dict:
    return {"type": "integer", "minimum": 0, "maximum": maximum}


def _array(items: dict, max_items: int, min_items: int = 0) -> dict:
    schema = {"type": "array", "items": items, "maxItems": max_items}  # type: Dict[str, Any]
    if min_items:
        schema["minItems"] = min_items
    return schema


SCREEN_SCHEMA = _object({
    "candidates": _array(_object({
        "type": {"type": "string", "enum": ["correction", "procedure", "skill_feedback", "shared_skill"]},
        "title": _line(120),
        "lesson": _string(1000, 1),
        "evidence": _array(_index(100000), 20, 1),
        "quote": _nullable(_string(200, 20)),
        "target": _nullable(_line(200)),
        "why": _string(600, 1),
    }, ["type", "title", "lesson", "evidence", "why"]), MAX_CANDIDATES),
    "purpose": _nullable(_string(500)),
}, ["candidates"])

# Shapes of item ids: `r-` for a rule, `s-` for a skill, then 12 lowercase hex characters.
_RULE_ID = "^r-[0-9a-f]{12}$"
_SKILL_ID = "^s-[0-9a-f]{12}$"
_ANY_ID = "^[rs]-[0-9a-f]{12}$"
# A rule id, or the rule created from candidate n of the same answer (no leading zeros).
_REPLACED_BY = "^(r-[0-9a-f]{12}|candidate:(0|[1-9][0-9]{0,5}))$"

# Per operation: (required fields, optional fields), besides `op` and `candidate`. The write
# schema and the parser are both built from this table.
OPERATION_FIELDS = {
    "create_rule": (("title", "description", "text", "why", "about"), ("tied_to", "requirements")),
    "patch_rule": (("id", "old", "new", "effect"), ("title",)),
    "retire_rule": (("id",), ("replaced_by",)),
    "create_skill": (("name", "title", "description", "body", "about", "trigger_tests"),
                     ("requirements", "files")),
    "patch_skill": (("id", "old", "new", "effect"), ("file",)),
    "share": (("id",), ()),
    "unshare": (("id",), ()),
}  # type: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]]

_ID_PATTERNS = {"patch_rule": _RULE_ID, "retire_rule": _RULE_ID, "patch_skill": _SKILL_ID,
                "share": _ANY_ID, "unshare": _ANY_ID}


def _field_schema(op: str, name: str) -> dict:
    if name == "id":
        return _line(14, 14, _ID_PATTERNS[op])
    fields = {
        "title": _line(240),
        "text": _line(600),
        "why": _line(600),
        "about": {"type": "string", "enum": ["user", "repo"]},
        "tied_to": _nullable(_line(200)),
        "requirements": _array(_line(100), 20),
        "old": _string(20000),
        "new": _string(20000),
        "effect": {"type": "string", "enum": ["confirms", "contradicts"]},
        "replaced_by": _nullable(_line(20, 1, _REPLACED_BY)),
        "name": _line(64),
        "description": _line(300),
        "body": _string(12000, 1),
        "trigger_tests": _object({"should": _array(_line(600), 3, 3),
                                  "should_not": _array(_line(600), 3, 3)}, ["should", "should_not"]),
        "files": {"type": "object", "properties": {}, "additionalProperties": _string(12000),
                  "maxProperties": 10},
        "file": _nullable(_line(200)),
    }
    return fields[name]


def _variant(op: str) -> dict:
    required, optional = OPERATION_FIELDS[op]
    properties = {"op": {"type": "string", "enum": [op]}, "candidate": _index()}  # type: Dict[str, Any]
    for name in required + optional:
        properties[name] = _field_schema(op, name)
    return _object(properties, ["op", "candidate"] + list(required))


WRITE_SCHEMA = _object({
    "operations": _array({"anyOf": [_variant(op) for op in OPERATION_FIELDS]}, 20),
    "skipped": _array(_object({
        "candidate": _index(),
        "reason": _line(600),
        "covered_by": _nullable(_line(200)),
    }, ["candidate", "reason"]), 20),
}, ["operations", "skipped"])

# One judgment per trigger request: three that should load the skill and three that should not.
TRIGGER_SCHEMA = _object({
    "judgments": _array(_object({"index": _index(5), "loads": {"type": "boolean"}},
                                ["index", "loads"]), 6),
}, ["judgments"])

# The most items one merge job shows, and so the most absorbed into one kept item.
MAX_MERGE_ITEMS = 10

# Which items of one group state the same lesson: each merge keeps one item, absorbs others, and
# may patch the kept text (`old` and `new` are both null, or both a span and its replacement).
MERGE_SCHEMA = _object({
    "merges": _array(_object({
        "keep": _line(14, 14, _ANY_ID),
        "absorb": _array(_line(14, 14, _ANY_ID), MAX_MERGE_ITEMS - 1, 1),
        "old": _nullable(_string(20000)),
        "new": _nullable(_string(20000)),
        "about": {"type": "string", "enum": ["user", "repo"]},
    }, ["keep", "absorb", "old", "new", "about"]), MAX_MERGE_ITEMS // 2),
}, ["merges"])
