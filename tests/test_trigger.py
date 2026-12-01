import random
import unittest
from typing import Any, Dict, List

from claudalyst import trigger
from claudalyst.config import Config
from claudalyst.operations import CreateSkill, TriggerTests
from claudalyst.runner import MalformedOutput, UsageLimitError
from claudalyst.schemas import TRIGGER_SCHEMA
from tests.helpers import ScriptedRunner

SHOULD = ["alpha request one", "alpha request two", "alpha request three"]
SHOULD_NOT = ["omega request one", "omega request two", "omega request three"]


def make_op(**kw) -> CreateSkill:
    args = dict(candidate=0, name="sentinel-name-xq", description="Use when doing alpha work.",
                body="sentinel-body-xq", about="sentinel-about-xq",
                trigger_tests=TriggerTests(should=list(SHOULD), should_not=list(SHOULD_NOT)),
                files={"extra.md": "sentinel-file-xq"})  # type: Dict[str, Any]
    args.update(kw)
    return CreateSkill(**args)


def requests_in(prompt: str) -> Dict[int, str]:
    """Map the shown index to the request text, read from the prompt's numbered lines."""
    found = {}
    for line in prompt.splitlines():
        if line.startswith("[") and "] " in line:
            head, text = line[1:].split("] ", 1)
            if head.isdigit():
                found[int(head)] = text
    return found


def answer(loads_for: List[bool]) -> dict:
    return {"judgments": [{"index": i, "loads": v} for i, v in enumerate(loads_for)]}


class SmartJudge:
    """Loads exactly the requests that were `should` in the original order."""

    def __init__(self, extra_loads=()):
        self.extra = set(extra_loads)
        self.calls = []

    def run(self, prompt, *, model, effort, schema, timeout):
        self.calls.append(prompt)
        shown = requests_in(prompt)
        return answer([shown[i] in SHOULD or shown[i] in self.extra for i in range(6)])


class Misser(SmartJudge):
    def run(self, prompt, **kw):
        shown = requests_in(prompt)
        return answer([shown[i] in SHOULD[1:] for i in range(6)])


class PassRule(unittest.TestCase):
    def test_pass_rule(self):
        base = {i: i < 3 for i in range(6)}
        self.assertTrue(trigger.passes(base, 3))
        one_extra = dict(base)
        one_extra[3] = True
        self.assertTrue(trigger.passes(one_extra, 3))
        two_extra = dict(one_extra)
        two_extra[4] = True
        self.assertFalse(trigger.passes(two_extra, 3))
        missed = dict(base)
        missed[1] = False
        self.assertFalse(trigger.passes(missed, 3))


class TriggerTest(unittest.TestCase):
    def test_exact_mapping_whatever_the_shuffle(self):
        for seed in range(30):
            judge = SmartJudge()
            result = trigger.trigger_test(make_op(), judge, Config(), rng=random.Random(seed))
            self.assertIsNone(result)
            self.assertEqual(len(judge.calls), 1)

    def test_shuffle_actually_varies(self):
        orders = set()
        for seed in range(30):
            judge = SmartJudge()
            trigger.trigger_test(make_op(), judge, Config(), rng=random.Random(seed))
            shown = requests_in(judge.calls[0])
            orders.add(tuple(shown[i] for i in range(6)))
        self.assertGreater(len(orders), 1)

    def test_default_order_is_deterministic(self):
        prompts = []
        for _ in range(2):
            judge = SmartJudge()
            self.assertIsNone(trigger.trigger_test(make_op(), judge, Config()))
            prompts.append(judge.calls[0])
        self.assertEqual(prompts[0], prompts[1])

    def test_missed_should_fails(self):
        self.assertEqual(trigger.trigger_test(make_op(), Misser(), Config()), "missed-should")

    def test_two_should_not_loading_fails(self):
        judge = SmartJudge(extra_loads=SHOULD_NOT[:2])
        self.assertEqual(trigger.trigger_test(make_op(), judge, Config()), "too-many-should-not")
        judge = SmartJudge(extra_loads=SHOULD_NOT[:1])
        self.assertIsNone(trigger.trigger_test(make_op(), judge, Config()))

    def test_judge_sees_description_only(self):
        judge = SmartJudge()
        trigger.trigger_test(make_op(), judge, Config())
        prompt = judge.calls[0]
        self.assertIn("Use when doing alpha work.", prompt)
        for sentinel in ("sentinel-body-xq", "sentinel-name-xq", "sentinel-file-xq",
                         "sentinel-about-xq", "extra.md"):
            self.assertNotIn(sentinel, prompt)

    def test_call_uses_screen_model_and_schema(self):
        runner = ScriptedRunner([answer([True] * 3 + [False] * 3)])
        cfg = Config()
        trigger.trigger_test(make_op(), runner, cfg)
        call = runner.calls[0]
        self.assertEqual(call["model"], cfg.screen_model)
        self.assertEqual(call["effort"], cfg.screen_effort)
        self.assertIs(call["schema"], TRIGGER_SCHEMA)

    def test_disabled_makes_no_call(self):
        runner = ScriptedRunner([])
        cfg = Config(trigger_test=False)
        self.assertIsNone(trigger.trigger_test(make_op(), runner, cfg))
        self.assertEqual(runner.calls, [])

    def test_bad_answers_fail_with_a_code(self):
        good = [{"index": i, "loads": i < 3} for i in range(6)]
        head = good[:5]
        bad = [
            {},
            {"judgments": "x"},
            {"judgments": head},
            {"judgments": good + [{"index": 0, "loads": True}]},
            {"judgments": head + [{"index": 4, "loads": False}]},
            {"judgments": head + [{"index": 6, "loads": False}]},
            {"judgments": head + [{"index": -1, "loads": False}]},
            {"judgments": head + [{"index": True, "loads": False}]},
            {"judgments": head + [{"index": 5, "loads": "false"}]},
            {"judgments": head + [{"index": 5, "loads": 0}]},
            {"judgments": head + [{"index": 5.0, "loads": False}]},
            {"judgments": head + [{"index": 5}]},
            {"judgments": head + ["nope"]},
            {"judgments": head + [{"index": 5, "loads": False, "why": "free text"}]},
            {"judgments": good, "note": "free text"},
        ]
        for case in bad:
            result = trigger.trigger_test(make_op(), ScriptedRunner([case]), Config())
            self.assertEqual(result, "bad-answer", case)

    def test_reasons_never_carry_answer_text(self):
        marker = "free-text-marker"
        case = {"judgments": [{"index": i, "loads": False, "why": marker} for i in range(6)]}
        result = trigger.trigger_test(make_op(), ScriptedRunner([case]), Config())
        self.assertNotIn(marker, str(result))

    def test_wrong_request_counts_fail_without_a_call(self):
        runner = ScriptedRunner([])
        op = make_op(trigger_tests=TriggerTests(should=SHOULD[:2], should_not=SHOULD_NOT))
        self.assertEqual(trigger.trigger_test(op, runner, Config()), "bad-tests")
        self.assertEqual(runner.calls, [])

    def test_runner_errors_propagate(self):
        for exc in (UsageLimitError(), MalformedOutput("x")):
            with self.assertRaises(type(exc)):
                trigger.trigger_test(make_op(), ScriptedRunner([exc]), Config())


if __name__ == "__main__":
    unittest.main()
