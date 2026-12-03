"""Tests for the pipeline's skill path."""

import dataclasses
import datetime
import json
import unittest
from typing import Any, Dict
from unittest import mock

from claudalyst import db, items, pipeline, transcript
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from claudalyst.runner import MalformedOutput
from claudalyst.schemas import SCREEN_SCHEMA, TRIGGER_SCHEMA, WRITE_SCHEMA
from tests.fixtures.sessions import CORRECTION, SessionBuilder, control_correction
from tests.pipeline_support import (CANARY, CONFIRM, JudgeRunner, PipelineCase, REQUEST, RULE,
                                    SKILL_BODY, SKILL_NAME, candidate, create_op, procedure,
                                    screen_answer, skill_op, write_answer)


class SkillPathTest(PipelineCase):
    def judged(self, answers, cfg=None, loads=None):
        self.runner = JudgeRunner(answers) if loads is None else JudgeRunner(answers, loads)
        return pipeline.Deps(paths=self.env.paths, conn=self.conn, cfg=cfg or Config(),
                             runner=self.runner, clock=lambda: 1000.0, home=str(self.env.home),
                             materialize=self.materialized.append)

    def procedure_session(self, extra=None):
        builder = SessionBuilder(str(self.proj))
        builder.user(REQUEST)
        builder.say("I will build and publish it.")
        builder.bash("npm run build", "ok")
        if extra:
            extra(builder)
        builder.bash("npm publish", "published")
        builder.user(CONFIRM)
        builder.say("Done.")
        builder.user("good, now tidy the changelog")
        builder.say("Tidied.")
        path = self.session(builder)
        return builder, path, self.line_of(path, REQUEST)

    def skills(self):
        return items.in_scope(self.conn, self.repo.id, kind="skill")

    def schemas(self):
        return [c["schema"] for c in self.runner.calls]

    def existing_skill(self, name="deploy-a-site", **kw):
        values = dict(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                      repos=[self.repo.id], requirements=[], origin_repo=self.repo.id, name=name,
                      description="Use when deploying the site", body=SKILL_BODY)  # type: Dict[str, Any]
        values.update(kw)
        item = items.Item(**values)
        items.put(self.conn, item)
        return item

    def log_reasons(self, event):
        return [r["reason"] for r in self.log_records() if r["event"] == event]

    # ------------------------------------------------------------ the procedure path

    def test_a_procedure_with_typed_evidence_becomes_a_skill(self):
        builder, path, n = self.procedure_session()
        deps = self.judged([screen_answer(procedure([n], "ProcedureTitle")),
                            write_answer(skill_op(files={"scripts/run.sh": "npm publish\n"}))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["applied"])
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA, TRIGGER_SCHEMA])
        self.assertIn("ProcedureTitle", self.runner.calls[1]["prompt"])
        [skill] = self.skills()
        self.assertEqual((skill.name, skill.status, skill.repos, skill.user_scope),
                         (SKILL_NAME, "unconfirmed", [self.repo.id], False))
        self.assertEqual(skill.files, {"scripts/run.sh": "npm publish\n"})
        [evidence] = items.evidence_for(self.conn, skill.id)
        self.assertIsNone(evidence.quote)
        self.assertTrue((self.env.paths.skills / skill.id / "SKILL.md").is_file())
        self.assertEqual(self.materialized, [self.repo])

    def test_a_procedure_citing_only_untyped_lines_never_reaches_the_writer(self):
        planted = {
            "suggestion": lambda b: b.suggestion("run the %s registry publish again" % CANARY),
            "picked option": lambda b: b.answer("Which registry?", CANARY, options=[CANARY, "other"]),
            "slash command": lambda b: b.slash("deploy", CANARY),
            "shell line": lambda b: b.bang("echo " + CANARY),
            "paste only": lambda b: b.paste("", "Note: always use the %s registry." % CANARY),
        }
        for kind, plant in sorted(planted.items()):
            with self.subTest(kind=kind):
                builder, path, _ = self.procedure_session(plant)
                lines = condense(transcript.split_at_compactions(transcript.parse(path).events)[0],
                                 str(self.proj), str(self.env.home), Limits()).user_lines
                untyped = [n for n, text in lines.items() if text == ""]
                self.assertTrue(untyped)
                deps = self.judged([screen_answer(procedure(untyped, "PlantedTitle"))])
                results = pipeline.process_job(self.job(builder, path), deps)
                self.assertEqual(self.schemas(), [SCREEN_SCHEMA])
                self.assertEqual([r.status for r in results], ["nothing"])
                self.assertTrue(any("no-typed-evidence" in d for d in results[0].dropped))
                self.assertEqual(self.all_items(), [])
                db.ledger_reset(self.conn, builder.session_id, 0)

    def test_a_procedure_that_cites_no_real_line_never_reaches_the_writer(self):
        builder, path, _ = self.procedure_session()
        for evidence in ([999], [0]):
            with self.subTest(evidence=evidence):
                deps = self.judged([screen_answer(procedure(evidence))])
                pipeline.process_job(self.job(builder, path), deps)
                self.assertEqual(self.schemas(), [SCREEN_SCHEMA])
                db.ledger_reset(self.conn, builder.session_id, 0)

    def test_a_rule_from_a_procedure_candidate_is_dropped_as_no_quote(self):
        builder, path, n = self.procedure_session()
        deps = self.judged([screen_answer(procedure([n])), write_answer(create_op())])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA])
        self.assertEqual(self.all_items(), [])
        self.assertEqual([r.status for r in results], ["nothing"])
        self.assertEqual(self.log_reasons("operation-dropped"), ["no-quote"])

    def test_a_failed_trigger_test_drops_the_skill_and_says_why(self):
        builder, path, n = self.procedure_session()
        deps = self.judged([screen_answer(procedure([n])), write_answer(skill_op())],
                           loads=lambda text: False)
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA, TRIGGER_SCHEMA])
        self.assertEqual([r.status for r in results], ["nothing"])
        self.assertEqual(self.all_items(), [])
        self.assertEqual(list(self.env.paths.skills.iterdir()), [])
        self.assertEqual(self.materialized, [])
        [record] = [r for r in self.log_records() if r.get("stage") == "trigger"]
        self.assertEqual((record["event"], record["op"], record["reason"]),
                         ("operation-dropped", "create_skill", "missed-should"))
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_disabled_trigger_test_makes_no_call(self):
        builder, path, n = self.procedure_session()
        deps = self.judged([screen_answer(procedure([n])), write_answer(skill_op())],
                           cfg=Config(trigger_test=False), loads=lambda text: False)
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA])
        self.assertEqual(len(self.skills()), 1)

    def test_a_runner_error_in_the_trigger_test_propagates_and_stores_nothing(self):
        builder, path, n = self.procedure_session()
        deps = self.deps([screen_answer(procedure([n])), write_answer(skill_op()),
                          MalformedOutput("bad")])
        with self.assertRaises(MalformedOutput):
            pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual((self.all_items(), self.ledger_rows()), ([], 0))

    def test_the_call_budget_is_screen_write_rewrite_and_one_trigger_per_skill(self):
        builder, path, n = self.procedure_session()
        long_body = SKILL_BODY + " " + " ".join(["word"] * 500)
        first = write_answer(skill_op(0), skill_op(1, name="audit-a-lockfile", body=long_body))
        second = write_answer(skill_op(0), skill_op(1, name="audit-a-lockfile"))
        deps = self.judged([screen_answer(procedure([n], "One"), procedure([n], "Two")), first, second])
        pipeline.process_job(self.job(builder, path), deps)
        triggers = self.schemas().count(TRIGGER_SCHEMA)
        self.assertEqual(triggers, 2)
        self.assertLessEqual(len(self.runner.calls), 1 + 1 + 1 + triggers)
        self.assertEqual(sorted(s.name for s in self.skills()), ["audit-a-lockfile", SKILL_NAME])

    def test_two_new_skills_with_one_name_are_both_dropped_before_any_trigger_call(self):
        builder, path, n = self.procedure_session()
        deps = self.judged([screen_answer(procedure([n], "One"), procedure([n], "Two")),
                            write_answer(skill_op(0), skill_op(1))])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA])
        self.assertEqual(self.log_reasons("operation-dropped"), ["duplicate-name"] * 2)
        self.assertEqual(self.all_items(), [])

    def test_new_skills_beyond_the_cap_are_dropped(self):
        builder, path, n = self.procedure_session()
        cfg = dataclasses.replace(Config(), max_skills_per_repo=1)
        deps = self.judged([screen_answer(procedure([n], "One"), procedure([n], "Two")),
                            write_answer(skill_op(0), skill_op(1, name="audit-a-lockfile"))], cfg)
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([s.name for s in self.skills()], [SKILL_NAME])
        self.assertEqual(self.log_reasons("operation-dropped"), ["skill-cap"])
        self.assertEqual(self.schemas().count(TRIGGER_SCHEMA), 1)

    def test_one_skill_per_candidate_bounds_the_trigger_calls(self):
        builder, path, n = self.procedure_session()
        names = ["alpha-flow", "beta-flow", "gamma-flow", "delta-flow", "omega-flow", "sigma-flow"]
        ops = [skill_op(k % 2, name=name) for k, name in enumerate(names)]
        deps = self.judged([screen_answer(procedure([n], "One"), procedure([n], "Two")),
                            write_answer(*ops)])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.schemas().count(TRIGGER_SCHEMA), 2)
        self.assertEqual(sorted(s.name for s in self.skills()), ["alpha-flow", "beta-flow"])
        self.assertEqual(self.log_reasons("operation-dropped"), ["one-skill-per-candidate"] * 4)

    # ------------------------------------------------------------ feedback on a skill

    def feedback_run(self, target, patch):
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback",
                             title="Skill feedback")
        feedback["target"] = target.id
        deps = self.judged([screen_answer(feedback), write_answer(patch)])
        return pipeline.process_job(self.job(builder, path), deps)

    def patch_op(self, target, **kw):
        values = {"op": "patch_skill", "candidate": 0, "id": target.id,
                  "old": "Build from a clean checkout", "new": "Build from a fresh clone",
                  "effect": "contradicts", "file": None}  # type: Dict[str, Any]
        values.update(kw)
        return values

    def test_feedback_on_a_skill_patches_it_and_archives_the_old_version(self):
        old = self.existing_skill()
        results = self.feedback_run(old, self.patch_op(old))
        self.assertEqual([r.status for r in results], ["applied"])
        self.assertEqual(self.schemas(), [SCREEN_SCHEMA, WRITE_SCHEMA])
        stored = self.item(old.id)
        self.assertEqual((stored.version, stored.status, stored.contradictions), (2, "unconfirmed", 1))
        self.assertIn("fresh clone", stored.body)
        self.assertTrue((self.env.paths.archive / old.id / "1" / "SKILL.md").is_file())

    def test_a_patch_of_a_skill_that_is_not_claudalyst_s_is_dropped(self):
        foreign = self.existing_skill(name="their-skill", created_by_claudalyst=False)
        self.feedback_run(foreign, self.patch_op(foreign))
        self.assertEqual(self.item(foreign.id).version, 1)
        self.assertEqual(self.log_reasons("operation-dropped"), ["no-target"])

    def test_a_new_skill_and_a_share_of_one_name_are_both_dropped(self):
        offered = self.existing_skill(name="deploy-flow", repos=["other-repo"],
                                      origin_repo="other-repo")
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        n = self.line_of(path, CORRECTION)
        shared = candidate(quote, [n], type="shared_skill")
        shared["target"] = offered.id
        deps = self.judged([screen_answer(candidate(quote, [n]), procedure([n]), shared),
                            write_answer(create_op(), skill_op(1, name="deploy-flow"),
                                         {"op": "share", "candidate": 2, "id": offered.id})])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["applied"])
        self.assertEqual([r.text for r in self.rules()], [RULE])
        self.assertEqual(self.log_reasons("operation-dropped"), ["duplicate-name"] * 2)
        self.assertEqual(self.item(offered.id).repos, ["other-repo"])
        self.assertEqual(self.skills(), [])

    def test_a_feedback_target_named_with_the_prefix_reaches_the_writer(self):
        old = self.existing_skill()
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback")
        feedback["target"] = Config().prefix + old.name
        pipeline.process_job(self.job(builder, path),
                             self.judged([screen_answer(feedback), write_answer()]))
        self.assertIn(old.id, self.runner.calls[1]["prompt"])
        self.assertIn("Build from a clean checkout", self.runner.calls[1]["prompt"])

    def test_two_patches_to_one_skill_in_one_answer_are_both_dropped(self):
        old = self.existing_skill(files={"notes.md": "old note"})
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback")
        feedback["target"] = old.id
        patches = [self.patch_op(old), self.patch_op(old, old="old note", new="new note",
                                                    file="notes.md")]
        deps = self.judged([screen_answer(feedback), write_answer(*patches)])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.item(old.id).version, 1)
        self.assertEqual(self.log_reasons("operation-dropped"), ["duplicate-target"] * 2)

    # ------------------------------------------------------------------ loads

    def load_session(self, *names):
        builder = SessionBuilder(str(self.proj))
        builder.user(REQUEST)
        for name in names:
            builder.skill(name)
        builder.say("Done.")
        return builder, self.session(builder)

    def test_loads_of_learned_skills_are_counted_and_unknown_names_ignored(self):
        mine = self.existing_skill(name="x-flow")
        foreign = self.existing_skill(name="y-flow", created_by_claudalyst=False)
        other = self.existing_skill(name="z-flow", repos=["other-repo"], origin_repo="other-repo")
        archived = self.existing_skill(name="w-flow", status="archived")
        builder, path = self.load_session(
            "learned-x-flow", "learned-x-flow", "learned-y-flow", "learned-z-flow",
            "learned-w-flow", "learned-nothing", "learned-", "x-flow", "other:plugin-skill")
        pipeline.process_job(self.job(builder, path), self.judged([screen_answer()]))
        counts = {i.id: self.item(i.id).usage_count for i in (mine, foreign, other, archived)}
        self.assertEqual(counts, {mine.id: 2, foreign.id: 0, other.id: 0, archived.id: 0})
        self.assertIsNotNone(self.item(mine.id).last_loaded)
        self.assertIsNone(self.item(foreign.id).last_loaded)

    def test_loads_are_counted_once_however_often_the_job_is_retried(self):
        mine = self.existing_skill(name="x-flow")
        builder = SessionBuilder(str(self.proj))
        builder.user(REQUEST)
        builder.skill("learned-x-flow")
        builder.say("Done.")
        builder.compact()
        for k in range(3):
            builder.user("write helper number %d that lists the files" % k)
            builder.say("Done.")
        path = self.session(builder)
        job = self.job(builder, path)
        for _ in range(2):
            with self.assertRaises(MalformedOutput):
                pipeline.process_job(job, self.judged([screen_answer(), MalformedOutput("bad")]))
        pipeline.process_job(job, self.judged([screen_answer(), screen_answer()]))
        self.assertEqual(self.item(mine.id).usage_count, 1)

    def test_loads_reach_the_operation_checks(self):
        mine = self.existing_skill(name="x-flow")
        builder, path = self.load_session("learned-x-flow")
        n = self.line_of(path, REQUEST)
        seen = []
        real = pipeline.check_operation

        def spy(op, ctx):
            seen.append(set(ctx.loaded_learned))
            return real(op, ctx)
        deps = self.judged([screen_answer(procedure([n])), write_answer(skill_op())])
        with mock.patch.object(pipeline, "check_operation", spy):
            pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(seen, [{mine.id}])

    def test_a_failed_segment_still_counts_its_loads_once(self):
        mine = self.existing_skill(name="x-flow")
        builder, path = self.load_session("learned-x-flow")
        for _ in range(2):
            with self.assertRaises(MalformedOutput):
                pipeline.process_job(self.job(builder, path), self.judged([MalformedOutput("bad")]))
        self.assertEqual(self.item(mine.id).usage_count, 1)

    def stamped_session(self, *names):
        builder, path = self.load_session(*names)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            if row["type"] == "assistant":
                row["timestamp"] = "2020-01-02T03:04:05.000Z"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return builder, path

    EVENT_TIME = datetime.datetime(2020, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc).timestamp()

    def process_loads(self, session, clock):
        builder, path = session
        deps = self.judged([screen_answer()])
        deps.clock = lambda: clock
        pipeline.process_job(self.job(builder, path), deps)

    def test_a_load_is_stamped_with_its_event_time(self):
        mine = self.existing_skill(name="x-flow")
        self.process_loads(self.stamped_session("learned-x-flow"), self.EVENT_TIME + 3600)
        self.assertEqual(self.item(mine.id).last_loaded, self.EVENT_TIME)
        self.assertEqual(self.item(mine.id).usage_count, 1)

    def test_an_older_load_never_moves_the_load_time_back(self):
        mine = self.existing_skill(name="x-flow")
        stored = self.EVENT_TIME + 1000
        items.record_load(self.conn, mine.id, stored)
        self.process_loads(self.stamped_session("learned-x-flow"), stored + 3600)
        self.assertEqual(self.item(mine.id).last_loaded, stored)
        self.assertEqual(self.item(mine.id).usage_count, 2)

    def test_a_load_time_ahead_of_the_clock_is_clamped_and_heals_a_stored_one(self):
        mine = self.existing_skill(name="x-flow")
        items.record_load(self.conn, mine.id, 5e9)
        self.process_loads(self.stamped_session("learned-x-flow"), self.EVENT_TIME - 3600)
        self.assertEqual(self.item(mine.id).last_loaded, self.EVENT_TIME - 3600 + pipeline.CLOCK_SKEW_S)

    def test_a_load_without_a_usable_time_is_stamped_with_the_clock(self):
        mine = self.existing_skill(name="x-flow")
        builder, path = self.load_session("learned-x-flow")
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            row["timestamp"] = "not a time"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        pipeline.process_job(self.job(builder, path), self.judged([screen_answer()]))
        self.assertEqual(self.item(mine.id).last_loaded, 1000.0)

    # ------------------------------------------------------------ review findings

    def test_a_procedure_quote_is_kept_only_when_it_lies_in_a_cited_typed_line(self):
        builder, path, n = self.procedure_session()
        typed = procedure([n], "One")
        typed["quote"] = "publish the package to the registry"
        untyped = procedure([n], "Two")
        untyped["quote"] = "a quote nobody typed in this session"
        deps = self.judged([screen_answer(typed, untyped),
                            write_answer(skill_op(0), skill_op(1, name="audit-a-lockfile"))])
        pipeline.process_job(self.job(builder, path), deps)
        quotes = {s.name: items.evidence_for(self.conn, s.id)[0].quote for s in self.skills()}
        self.assertEqual(quotes, {SKILL_NAME: typed["quote"], "audit-a-lockfile": None})

    def test_a_covered_skip_from_a_procedure_confirms_nothing(self):
        old = self.existing_skill()
        builder, path, n = self.procedure_session()
        skip = {"candidate": 0, "reason": "covered", "covered_by": old.id}
        results = pipeline.process_job(self.job(builder, path),
                                       self.judged([screen_answer(procedure([n])),
                                                    write_answer(skipped=[skip])]))
        self.assertEqual([r.status for r in results], ["nothing"])
        self.assertEqual(self.item(old.id).confirmations, 0)
        self.assertEqual(items.evidence_for(self.conn, old.id), [])

    def test_a_covered_skip_resolves_the_target_with_the_configured_prefix(self):
        old = self.existing_skill()
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback")
        feedback["target"] = "local-" + old.name
        skip = {"candidate": 0, "reason": "covered", "covered_by": old.id}
        deps = self.judged([screen_answer(feedback), write_answer(skipped=[skip])],
                           dataclasses.replace(Config(), prefix="local-"))
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.item(old.id).confirmations, 1)

    def test_a_skill_patch_must_target_the_candidate_s_target(self):
        named = self.existing_skill()
        other = self.existing_skill(name="other-flow")
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback")
        feedback["target"] = named.id
        patch = self.patch_op(other)
        pipeline.process_job(self.job(builder, path),
                             self.judged([screen_answer(feedback), write_answer(patch),
                                          write_answer(patch)]))
        self.assertEqual(self.item(other.id).version, 1)
        self.assertIn("wrong-target", self.log_reasons("operation-dropped"))

    def test_a_rule_from_feedback_on_a_store_skill_is_a_repository_rule_tied_to_it(self):
        named = self.existing_skill()
        for label, target, op, created in (
                ("untied", named.id, create_op(), False),
                ("user", named.id, dict(create_op(about="user"), tied_to=None), False),
                ("other skill", named.id, dict(create_op(), tied_to="other-flow"), False),
                ("tied by id", named.id, dict(create_op(), tied_to=named.name), True),
                ("tied by prefixed name", "learned-" + named.name,
                 dict(create_op(), tied_to="learned-" + named.name), True)):
            with self.subTest(label=label):
                self.conn.execute("DELETE FROM evidence")
                self.conn.execute("DELETE FROM applied_segments")
                self.conn.execute("DELETE FROM items WHERE kind = 'rule'")
                builder, quote = control_correction(str(self.proj))
                path = self.session(builder)
                feedback = candidate(quote, [self.line_of(path, CORRECTION)], type="skill_feedback")
                feedback["target"] = target
                before = len(self.rules())
                pipeline.process_job(self.job(builder, path),
                                     self.judged([screen_answer(feedback), write_answer(op),
                                                  write_answer(op)]))
                self.assertEqual(len(self.rules()) - before, 1 if created else 0)

    def test_loads_are_counted_for_a_segment_the_gate_skips(self):
        mine = self.existing_skill(name="x-flow")
        builder = SessionBuilder(str(self.proj))
        builder.skill("learned-x-flow")
        builder.say("Done.")
        results = pipeline.process_job(self.job(builder, self.session(builder)), self.judged([]))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "no-human-turn")])
        self.assertEqual(self.item(mine.id).usage_count, 1)

    def test_loads_are_counted_once_on_a_replay(self):
        mine = self.existing_skill(name="x-flow")
        builder, path = self.load_session("learned-x-flow")
        n = self.line_of(path, REQUEST)
        deps = self.judged([screen_answer(procedure([n])), write_answer(skill_op())])
        deps.materialize = mock.Mock(side_effect=OSError("disk"))
        with self.assertRaises(OSError):
            pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.item(mine.id).usage_count, 1)
        for _ in range(2):
            results = pipeline.process_job(self.job(builder, path), self.judged([]))
            self.assertEqual([r.reason for r in results], ["already-applied"])
        self.assertEqual(self.item(mine.id).usage_count, 1)

    # ------------------------------------------------------------ removed skills

    def test_the_screen_sees_the_description_of_a_removed_skill(self):
        gone = self.existing_skill(name="old-flow", description="Use when GONEDESC applies")
        items.tombstone(self.conn, gone, None)
        builder, path, _ = self.procedure_session()
        pipeline.process_job(self.job(builder, path), self.judged([screen_answer()]))
        prompt = self.runner.calls[0]["prompt"]
        self.assertIn("old-flow", prompt)
        self.assertIn("GONEDESC", prompt)


if __name__ == "__main__":
    unittest.main()
