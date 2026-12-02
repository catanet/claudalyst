"""Typed values built from checked model answers.

Every parser checks the whole answer against its schema, builds the typed values into local
lists, and returns only when all of them are built; any problem raises SchemaError.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from claudalyst.schemas import (MAX_CANDIDATES, OPERATION_FIELDS, SCREEN_SCHEMA, WRITE_SCHEMA,
                                SchemaError, check)

MAX_FILE_NAME = 200

_CANDIDATE_REF = re.compile(r"\Acandidate:(0|[1-9][0-9]{0,5})\Z")


@dataclass
class Candidate:
    type: str
    title: str
    lesson: str
    evidence: List[int]
    why: str
    quote: Optional[str] = None
    target: Optional[str] = None
    chunk: int = 0


@dataclass
class TriggerTests:
    should: List[str] = field(default_factory=list)
    should_not: List[str] = field(default_factory=list)


@dataclass
class CreateRule:
    candidate: int
    text: str
    why: str
    about: str
    title: str
    tied_to: Optional[str] = None
    requirements: List[str] = field(default_factory=list)
    description: str = ""



@dataclass
class PatchRule:
    candidate: int
    id: str
    old: str
    new: str
    effect: str
    title: Optional[str] = None


@dataclass
class RetireRule:
    candidate: int
    id: str
    replaced_by: Optional[str] = None


@dataclass
class CreateSkill:
    candidate: int
    name: str
    description: str
    body: str
    about: str
    trigger_tests: TriggerTests
    requirements: List[str] = field(default_factory=list)
    files: Dict[str, str] = field(default_factory=dict)
    title: str = ""


@dataclass
class PatchSkill:
    candidate: int
    id: str
    old: str
    new: str
    effect: str
    file: Optional[str] = None


@dataclass
class Share:
    candidate: int
    id: str


@dataclass
class Unshare:
    candidate: int
    id: str


@dataclass
class Skip:
    candidate: int
    reason: str
    covered_by: Optional[str] = None


Operation = Union[CreateRule, PatchRule, RetireRule, CreateSkill, PatchSkill, Share, Unshare]


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _index(value: Any, n_candidates: int, what: str) -> int:
    if not _is_count(value) or value >= n_candidates:
        raise SchemaError("%s: candidate index out of range" % what)
    return value


def parse_candidates(obj: dict, chunk: int) -> List[Candidate]:
    """The candidates of one screen answer, tagged with the chunk they came from."""
    if not _is_count(chunk):
        raise SchemaError("chunk must be a non-negative integer")
    check(obj, SCREEN_SCHEMA)
    result = []  # type: List[Candidate]
    for item in obj["candidates"]:
        if len(set(item["evidence"])) != len(item["evidence"]):
            raise SchemaError("candidate cites the same evidence twice")
        if item["type"] in ("skill_feedback", "shared_skill") and not item.get("target"):
            raise SchemaError("%s candidate needs a target" % item["type"])
        result.append(Candidate(
            type=item["type"], title=item["title"], lesson=item["lesson"],
            evidence=list(item["evidence"]), why=item["why"], quote=item.get("quote"),
            target=item.get("target"), chunk=chunk))
    return result


def _build_operation(item: dict, n_candidates: int) -> Operation:
    name = item["op"]
    if name not in OPERATION_FIELDS:
        raise SchemaError("unknown operation")
    candidate = _index(item["candidate"], n_candidates, name)
    if name == "create_rule":
        return CreateRule(candidate=candidate, text=item["text"], why=item["why"], about=item["about"],
                          title=item["title"], tied_to=item.get("tied_to"),
                          requirements=list(item.get("requirements", [])),
                          description=item.get("description", ""))
    if name == "patch_rule":
        if not item["old"]:
            raise SchemaError("patch_rule: old text is empty")
        return PatchRule(candidate=candidate, id=item["id"], old=item["old"], new=item["new"],
                         effect=item["effect"], title=item.get("title"))
    if name == "retire_rule":
        return RetireRule(candidate=candidate, id=item["id"], replaced_by=item.get("replaced_by"))
    if name == "create_skill":
        files = dict(item.get("files", {}))
        for file_name in files:
            if not 0 < len(file_name) <= MAX_FILE_NAME:
                raise SchemaError("create_skill: bad file name length")
        tests = item["trigger_tests"]
        return CreateSkill(candidate=candidate, name=item["name"], description=item["description"],
                           body=item["body"], about=item["about"],
                           trigger_tests=TriggerTests(should=list(tests["should"]),
                                                      should_not=list(tests["should_not"])),
                           requirements=list(item.get("requirements", [])), files=files, title=item.get("title", ""))
    if name == "patch_skill":
        if not item["old"] and item.get("file") is None:
            raise SchemaError("patch_skill: old text is empty and no file is named")
        return PatchSkill(candidate=candidate, id=item["id"], old=item["old"], new=item["new"],
                          effect=item["effect"], file=item.get("file"))
    if name == "share":
        return Share(candidate=candidate, id=item["id"])
    return Unshare(candidate=candidate, id=item["id"])


def _check_replacements(ops: List[Operation], n_candidates: int) -> None:
    """A `candidate:<n>` replacement must name a candidate that gets a CreateRule in this answer."""
    created = {op.candidate for op in ops if isinstance(op, CreateRule)}
    for op in ops:
        ref = op.replaced_by if isinstance(op, RetireRule) else None
        if ref is None or not ref.startswith("candidate:"):
            continue
        match = _CANDIDATE_REF.match(ref)
        if not match or int(match.group(1)) >= n_candidates or int(match.group(1)) not in created:
            raise SchemaError("replaced_by names a candidate that creates no rule in this answer")


def parse_write_answer(obj: dict, n_candidates: int) -> Tuple[List[Operation], List[Skip]]:
    """The operations and skips of one write answer, for `n_candidates` candidates.

    A candidate may have several operations. A candidate with an operation and a skip, or with two
    skips, is an error. A candidate with neither is allowed: the pipeline counts it as unanswered.
    """
    if not _is_count(n_candidates):
        raise SchemaError("n_candidates must be a non-negative integer")
    check(obj, WRITE_SCHEMA)
    ops = [_build_operation(item, n_candidates) for item in obj["operations"]]
    _check_replacements(ops, n_candidates)
    skips = []  # type: List[Skip]
    for item in obj["skipped"]:
        skips.append(Skip(candidate=_index(item["candidate"], n_candidates, "skipped"),
                          reason=item["reason"], covered_by=item.get("covered_by")))
    skipped = [skip.candidate for skip in skips]
    if len(set(skipped)) != len(skipped):
        raise SchemaError("a candidate is skipped twice")
    if set(skipped) & {op.candidate for op in ops}:
        raise SchemaError("a candidate has both an operation and a skip")
    return ops, skips
