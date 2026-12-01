import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from claudalyst import census
from claudalyst.transcript import parse
from tests.fixtures.sessions import SessionBuilder
from tests.helpers import temp_env


def full_session() -> SessionBuilder:
    b = SessionBuilder("/work/demo")
    b.user("start with the parser SECRETWORD")
    b.say("Looking at it.")
    b.bash("ls", "a.py")
    b.bash("make", "boom", error=True)
    b.edit("src/a.py")
    b.skill("review")
    b.queued("also keep it small")
    b.queued_and_record("and keep it fast")
    b.queued_record_only("and one more thing")
    b.suggestion("run the tests")
    b.paste("see this", "line one\nline two")
    b.answer("Which style?", "the short one")
    b.reject("Bash", "not that, use make")
    b.permission_denied("Bash")
    b.interrupted_tool("Bash")
    b.slash("review", "the diff")
    b.slash("clear")
    b.slash("review", "again", human_origin=True)
    b.bang("git status")
    b.task_notification("job done")
    b.sdk_prompt("do the thing")
    b.meta("<system-reminder>be careful</system-reminder>")
    b.skill_body("review")
    b.interrupt()
    b.compact()
    b.sidechain_user("agent prompt")
    b.unknown_record()
    return b


class TestCensus(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.file = env.home / "session.jsonl"

    def test_classes_match_builder(self):
        b = full_session()
        b.write(self.file)
        self.assertEqual(census.record_classes(self.file), dict(b.expected_classes))

    def test_classes_match_builder_with_block_content_and_partial_tail(self):
        b = full_session()
        b.content_as_blocks = True
        b.write(self.file, partial_tail=True)
        self.assertEqual(census.record_classes(self.file), dict(b.expected_classes))

    def test_end_offset_limits_the_range(self):
        first = SessionBuilder("/work/demo")
        first.user("one")
        first.bash("make", "boom", error=True)
        first.write(self.file)
        cut = self.file.stat().st_size
        both = SessionBuilder("/work/demo")
        both.user("one")
        both.bash("make", "boom", error=True)
        both.user("two")
        both.write(self.file)
        self.assertEqual(census.record_classes(self.file, end=cut), dict(first.expected_classes))
        self.assertGreater(census.record_classes(self.file)["typed"], 1)

    def test_human_classes_agree_with_the_events_of_the_same_parse(self):
        b = full_session()
        b.write(self.file)
        parsed = parse(self.file)
        classes = census.record_classes(self.file)
        by = {}
        for e in parsed.events:
            key = (e.kind, e.src if e.kind == "user" else e.how if e.kind == "skill" else None)
            by[key] = by.get(key, 0) + 1
        self.assertEqual(classes["typed"], by[("user", "typed")])
        self.assertEqual(classes["suggestions"], by[("user", "suggestion")])
        self.assertEqual(classes["queued_only"], by[("user", "queued")])
        self.assertEqual(classes["answers"], by[("user", "answer")])
        self.assertEqual(classes["denials_with_reason"], by[("user", "denial")])
        self.assertEqual(classes["skill_loads_model"], by[("skill", "model")])
        self.assertEqual(classes["skill_loads_slash"], by[("skill", "user")])
        self.assertEqual(classes["compactions"], by[("compact", None)])
        self.assertEqual(classes, parsed.classes)

    def test_pairing_window_is_the_parsers(self):
        b = SessionBuilder("/work/demo")
        b.queued("X")
        b.user("a")
        b.user("b")
        b.queued_record_only("X")
        b.write(self.file)
        parsed = parse(self.file)
        users = [e for e in parsed.events if e.kind == "user"]
        self.assertEqual(census.record_classes(self.file)["queued_only"],
                         len([e for e in users if e.src == "queued"]))

    def test_slash_skill_with_non_human_origin_is_not_counted(self):
        b = SessionBuilder("/work/demo")
        b.slash("review", "x")
        b.write(self.file)
        rows = [json.loads(l) for l in self.file.read_text().splitlines()]
        rows[0]["origin"] = {"kind": "task-notification"}
        self.file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertNotIn("skill_loads_slash", census.record_classes(self.file))
        self.assertEqual([e for e in parse(self.file).events if e.kind == "skill"], [])

    def test_skill_call_in_a_synthetic_reply_is_not_counted(self):
        b = SessionBuilder("/work/demo")
        b.skill("review")
        b.write(self.file)
        rows = [json.loads(l) for l in self.file.read_text().splitlines()]
        rows[0]["message"]["model"] = "<synthetic>"
        self.file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertNotIn("skill_loads_model", census.record_classes(self.file))

    def test_pastes_in_queued_prompts_are_counted_once(self):
        block = '<pasted_content id="1">\nPASTED\n</pasted_content id="1">'
        b = SessionBuilder("/work/demo")
        b.queued("look at this " + block)
        b.write(self.file)
        classes = census.record_classes(self.file)
        self.assertEqual(classes.get("pastes"), 1)
        self.assertEqual(classes.get("queued_only"), 1)
        self.assertNotIn("typed", classes)

    def test_classes_never_count_zero(self):
        b = SessionBuilder("/work/demo")
        b.say("hello")
        b.write(self.file)
        self.assertEqual(census.record_classes(self.file), {})

    def test_main_prints_counts_only(self):
        b = full_session()
        b.write(self.file)
        out = io.StringIO()
        with redirect_stdout(out):
            code = census.main([str(self.file)])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(all(isinstance(v, int) for v in data.values()))
        for text in ("SECRETWORD", "parser", "make", "the short one", "use make", "demo"):
            self.assertNotIn(text, out.getvalue())

    def test_main_rejects_a_missing_file(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = census.main([str(self.file.with_name("absent.jsonl"))])
        self.assertNotEqual(code, 0)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
