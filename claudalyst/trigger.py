"""Trigger test for a new skill: would its description load for the right requests?

One screen-model call sees the description and the six test requests, shown in a
deterministic shuffled order, and judges for each whether the skill would load. The
judge never sees the body, the name or any file.
"""

import hashlib
import random
from typing import Dict, Optional

from claudalyst.config import Config
from claudalyst.operations import CreateSkill
from claudalyst.prompts import build_trigger_prompt
from claudalyst.runner import ModelRunner
from claudalyst.schemas import TRIGGER_SCHEMA, SchemaError, check

N_EACH = 3
MAX_SHOULD_NOT_LOADING = 1

BAD_TESTS = "bad-tests"
BAD_ANSWER = "bad-answer"
MISSED_SHOULD = "missed-should"
TOO_MANY_SHOULD_NOT = "too-many-should-not"


def passes(judgments: Dict[int, bool], n_should: int) -> bool:
    """True when every `should` request loads and at most one `should_not` loads.

    Requests are numbered `should` first: indexes below `n_should` are `should`.
    """
    return _reason(judgments, n_should) is None


def _reason(judgments: Dict[int, bool], n_should: int) -> Optional[str]:
    if not all(judgments.get(i) is True for i in range(n_should)):
        return MISSED_SHOULD
    loading = sum(1 for i, v in judgments.items() if i >= n_should and v is True)
    if loading > MAX_SHOULD_NOT_LOADING:
        return TOO_MANY_SHOULD_NOT
    return None


def _seed(op: CreateSkill) -> int:
    digest = hashlib.sha256()
    for part in [op.description] + op.trigger_tests.should + op.trigger_tests.should_not:
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return int.from_bytes(digest.digest()[:8], "big")


def _parse(answer: object, n: int) -> Optional[Dict[int, bool]]:
    """One boolean per index 0..n-1, exactly; None for anything else, including an answer
    that does not match `TRIGGER_SCHEMA` (such as one with an extra top-level field)."""
    if not isinstance(answer, dict):
        return None
    try:
        check(answer, TRIGGER_SCHEMA)
    except SchemaError:
        return None
    items = answer.get("judgments")
    if not isinstance(items, list) or len(items) != n:
        return None
    out = {}  # type: Dict[int, bool]
    for item in items:
        if not isinstance(item, dict) or set(item) != {"index", "loads"}:
            return None
        index, loads = item["index"], item["loads"]
        if type(index) is not int or type(loads) is not bool:
            return None
        if not 0 <= index < n or index in out:
            return None
        out[index] = loads
    return out


def trigger_test(op: CreateSkill, runner: ModelRunner, cfg: Config,
                 rng: Optional[random.Random] = None) -> Optional[str]:
    """None when the skill's description passes, else a short fixed reason code.

    Does nothing (None, no call) when `cfg.trigger_test` is false. The requests are
    shuffled with `rng`, by default a generator seeded from the description and the
    requests, so a rerun builds the same prompt. A malformed or incomplete answer is
    the reason `bad-answer`. A runner error (usage limit, malformed output, timeout)
    propagates as the runner's own exception so the worker can apply its retry policy.
    """
    if not cfg.trigger_test:
        return None
    should, should_not = op.trigger_tests.should, op.trigger_tests.should_not
    if len(should) != N_EACH or len(should_not) != N_EACH:
        return BAD_TESTS
    originals = list(should) + list(should_not)  # original index: should first
    n = len(originals)
    order = list(range(n))  # order[shown position] = original index
    (rng or random.Random(_seed(op))).shuffle(order)
    prompt = build_trigger_prompt(op.description, [originals[i] for i in order])
    answer = runner.run(prompt, model=cfg.screen_model, effort=cfg.screen_effort,
                        schema=TRIGGER_SCHEMA, timeout=cfg.model_timeout_s)
    shown = _parse(answer, n)
    if shown is None:
        return BAD_ANSWER
    return _reason({order[pos]: loads for pos, loads in shown.items()}, len(should))
