import unittest
from typing import Any, Dict

from claudalyst import db, items, pipeline, prompts, sharing, sync, transcript
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from tests.fixtures.sessions import CORRECTION, control_correction
from tests.helpers import temp_env
from tests.pipeline_support import (PipelineCase, SKILL_BODY, candidate, create_op, procedure,
                                    screen_answer, write_answer)

OTHER = "repo-other"
CANARY = "zq7canary"


def make(kind="skill", **kw) -> items.Item:
    base = dict(id=items.new_id(kind), kind=kind, status="confirmed", user_scope=False,
                repos=[OTHER], requirements=[], origin_repo=OTHER)  # type: Dict[str, Any]
    if kind == "skill":
        base.update(name="skill-" + base["id"][2:], description="Use when needed", body=SKILL_BODY)
    else:
        base.update(text="Prefer small commits, because review is easier.", why="review")
    base.update(kw)
    return items.Item(**base)


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def put(self, kind="skill", **kw) -> items.Item:
        item = make(kind, **kw)
        items.put(self.conn, item)
        return item

    def offered(self, tags=("tool:x",), env_tag="", limit=20):
        return [i.id for i in sharing.candidates_elsewhere(self.conn, "repo-b", list(tags),
                                                           env_tag, limit)]

    def test_candidates_need_matching_requirements(self):
        fits = self.put(requirements=["tool:x"])
        fits_rule = self.put("rule", requirements=["tool:x"])
        by_env = self.put(requirements=["tool:x", "os:linux"])
        missing = self.put(requirements=["tool:x", "tool:y"])
        user = self.put("rule", repos=[], user_scope=True)
        tied = self.put("rule", tied_to="some-skill")
        here = self.put(repos=[OTHER, "repo-b"])
        tomb = self.put()
        items.tombstone(self.conn, tomb, "repo-b")
        archived = self.put(status="archived")
        orphan = self.put(repos=[])
        got = self.offered(env_tag="os:linux")
        self.assertEqual(sorted(got), sorted([fits.id, fits_rule.id, by_env.id]))
        self.assertEqual(self.offered(), sorted([fits.id, fits_rule.id]))
        for excluded in (missing, user, tied, here, tomb, archived, orphan):
            self.assertNotIn(excluded.id, got)

    def test_candidates_capped_most_used_first(self):
        low = self.put(usage_count=1, evidence_count=9)
        high = self.put(usage_count=5)
        tie_a = self.put(id="s-aaaaaaaaaaaa", usage_count=1, evidence_count=2)
        tie_b = self.put(id="s-bbbbbbbbbbbb", usage_count=1, evidence_count=2)
        self.assertEqual(self.offered(), [high.id, low.id, tie_a.id, tie_b.id])
        self.assertEqual(self.offered(limit=2), [high.id, low.id])
        self.assertEqual(self.offered(limit=0), [])


class SharingCase(PipelineCase):
    def setUp(self):
        super().setUp()
        self.skill = make(requirements=[])
        items.put(self.conn, self.skill)

    def put(self, kind="skill", **kw) -> items.Item:
        item = make(kind, **kw)
        items.put(self.conn, item)
        return item

    def shared(self, evidence, target=None, quote=None, type="shared_skill"):
        c = candidate(quote, evidence, type=type, title="SharedTitle", lesson="It applies here.")
        c["target"] = self.skill.id if target is None else target
        return c

    def share_op(self, item_id=None, candidate=0):
        return {"op": "share", "candidate": candidate, "id": item_id or self.skill.id}

    def unshare_op(self, item_id=None, candidate=0):
        return {"op": "unshare", "candidate": candidate, "id": item_id or self.skill.id}

    def run_job(self, answers, builder=None, path=None, cfg=None):
        if builder is None:
            builder, _ = control_correction(str(self.proj))
        path = path or self.session(builder)
        self.n = self.line_of(path, CORRECTION)
        deps = self.deps(answers, cfg)
        return pipeline.process_job(self.job(builder, path), deps)

    def in_b(self):
        return [i.id for i in items.in_scope(self.conn, self.repo.id)]

    def reasons(self, results):
        return " ".join(results[0].dropped)

    def with_first_line(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        return builder, path, self.line_of(path, "write a helper that lists the config files")


class ShareTest(SharingCase):
    def test_stack_match_alone_never_shares(self):
        results = self.run_job([screen_answer()])
        self.assertEqual([r.status for r in results], ["nothing"])
        self.assertIn(self.skill.id, self.runner.calls[0]["prompt"])
        self.assertEqual(self.in_b(), [])
        self.assertEqual(self.item(self.skill.id).repos, [OTHER])
        sync.sync_repo(self.conn, self.env.paths, self.repo, Config(), self.env.home,
                       self.env.home / ".claude" / "skills", "os:linux")
        self.assertFalse((self.proj / ".claude" / "skills").exists())

    def test_share_then_sync_materializes_in_b(self):
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n])), write_answer(self.share_op())])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["applied"])
        stored = items.get(self.conn, self.skill.id)
        assert stored is not None
        self.assertEqual(stored.repos, sorted([OTHER, self.repo.id]))
        self.assertEqual(stored.status, "confirmed")
        [evidence] = items.evidence_for(self.conn, self.skill.id)
        self.assertEqual((evidence.session_id, evidence.quote), (builder.session_id, None))
        self.assertTrue(evidence.segment_ref)
        self.assertEqual(self.materialized, [self.repo])
        self.assertIn(self.skill.id, self.in_b())
        sync.sync_repo(self.conn, self.env.paths, self.repo, Config(), self.env.home,
                       self.env.home / ".claude" / "skills", "os:linux")
        folder = self.proj / ".claude" / "skills" / ("learned-" + self.skill.name)
        self.assertTrue((folder / "SKILL.md").is_file())

    def test_a_rule_can_be_shared_too(self):
        rule = self.put("rule", requirements=["os:linux"])
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n], rule.id)),
                          write_answer(self.share_op(rule.id))])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertIn(rule.id, self.in_b())

    def shared_with_quote(self, quote):
        builder, path, n = self.with_first_line()
        n = self.line_of(path, CORRECTION)
        deps = self.deps([screen_answer(self.shared([n], quote=quote)),
                          write_answer(self.share_op())])
        pipeline.process_job(self.job(builder, path), deps)
        [evidence] = items.evidence_for(self.conn, self.skill.id)
        return evidence.quote

    def test_a_typed_quote_is_kept_as_evidence(self):
        self.assertEqual(self.shared_with_quote(CORRECTION), CORRECTION)

    def test_an_unverified_quote_is_not_stored(self):
        self.assertIsNone(self.shared_with_quote("a quote nobody typed in this session"))

    def test_the_offer_is_capped_by_the_configuration(self):
        top = self.put(usage_count=7)
        self.run_job([screen_answer()], cfg=Config(candidates_elsewhere_max=1))
        prompt = self.runner.calls[0]["prompt"]
        self.assertIn(top.id, prompt)
        self.assertNotIn(self.skill.id, prompt)

    def test_share_requires_offer(self):
        builder, path, n = self.with_first_line()
        # the candidate names an item that was never offered: dropped before the write call
        deps = self.deps([screen_answer(self.shared([n], "s-0123456789ab"))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIn("not-offered", self.reasons(results))
        # the writer shares an id other than the candidate's target
        stranger = self.put(requirements=["tool:unmet"])
        db_reset(self, builder)
        deps = self.deps([screen_answer(self.shared([n])), write_answer(self.share_op(stranger.id))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.in_b(), [])
        self.assertIn("write:0:bad-candidate", self.reasons(results))

    def test_a_tombstoned_item_is_not_offered_and_not_shared(self):
        items.tombstone(self.conn, self.skill, self.repo.id)
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n]))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertNotIn(self.skill.id, self.runner.calls[0]["prompt"])
        self.assertIn("not-offered", self.reasons(results))
        self.assertEqual(self.in_b(), [])

    def test_shared_skill_without_typed_evidence_is_dropped_before_the_write_call(self):
        builder, _ = control_correction(str(self.proj))
        builder.suggestion("share the %s skill into this project" % CANARY)
        path = self.session(builder)
        lines = condense(transcript.split_at_compactions(transcript.parse(path).events)[0],
                         str(self.proj), str(self.env.home), Limits()).user_lines
        untyped = [n for n, text in lines.items() if text == ""]
        self.assertTrue(untyped)
        deps = self.deps([screen_answer(self.shared(untyped))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertIn("no-typed-evidence", self.reasons(results))
        self.assertEqual(self.in_b(), [])

    def test_share_only_from_a_shared_skill_candidate_for_its_own_target(self):
        other = self.put()
        builder, path, n = self.with_first_line()
        cases = {
            "from a correction": (candidate(CORRECTION, [self.line_of(path, CORRECTION)]),
                                  self.share_op()),
            "from a procedure": (procedure([n]), self.share_op()),
            "for another id": (self.shared([n]), self.share_op(other.id)),
        }
        for name, (cand, op) in sorted(cases.items()):
            with self.subTest(name):
                deps = self.deps([screen_answer(cand), write_answer(op)])
                results = pipeline.process_job(self.job(builder, path), deps)
                self.assertEqual(self.in_b(), [])
                self.assertEqual([r.status for r in results], ["nothing"])
                db_reset(self, builder)

    def test_a_shared_skill_candidate_yields_no_other_operation(self):
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n])), write_answer(create_op())])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.rules(), [])
        self.assertEqual([r.status for r in results], ["nothing"])

    def test_two_shares_of_one_item_in_one_answer_are_both_dropped(self):
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n]), self.shared([n])),
                          write_answer(self.share_op(), self.share_op(candidate=1))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.in_b(), [])
        self.assertEqual(self.reasons(results).count("duplicate-target"), 2)


class CapTest(SharingCase):
    def test_a_shared_skill_counts_against_the_cap_of_skills_per_repository(self):
        items.put(self.conn, make(repos=[self.repo.id]))
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n])), write_answer(self.share_op())],
                         Config(max_skills_per_repo=1))
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["nothing"])
        self.assertIn("skill-cap", self.reasons(results))
        self.assertNotIn(self.skill.id, self.in_b())

    def test_shares_beyond_the_room_left_are_dropped_in_one_answer(self):
        other = self.put()
        builder, path, n = self.with_first_line()
        deps = self.deps([screen_answer(self.shared([n]), self.shared([n], other.id)),
                          write_answer(self.share_op(), self.share_op(other.id, candidate=1))],
                         Config(max_skills_per_repo=1))
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(len(self.in_b()), 1)
        self.assertIn("skill-cap", self.reasons(results))


class UnshareTest(SharingCase):
    def shared_into_b(self):
        self.skill.repos = [OTHER, self.repo.id]
        items.put(self.conn, self.skill)

    def complaint(self):
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        return builder, path, self.line_of(path, CORRECTION)

    def test_unshare_after_misfire_keeps_item_elsewhere(self):
        self.shared_into_b()
        builder, path, n = self.complaint()
        deps = self.deps([screen_answer(self.shared([n], quote=CORRECTION, type="skill_feedback")),
                          write_answer(self.unshare_op())])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["applied"])
        stored = items.get(self.conn, self.skill.id)
        assert stored is not None
        self.assertEqual((stored.repos, stored.status, stored.contradictions), ([OTHER], "confirmed", 1))
        self.assertEqual(self.in_b(), [])
        self.assertIn(self.skill.id, [t.item_id for t in items.tombstones_for(self.conn, self.repo.id)])
        self.assertEqual([i.id for i in items.in_scope(self.conn, OTHER)], [self.skill.id])
        # a later offer never brings it back
        self.assertNotIn(self.skill.id,
                         [i.id for i in sharing.candidates_elsewhere(self.conn, self.repo.id, [], "", 20)])

    def test_unshare_of_the_only_repository_is_dropped(self):
        self.skill.repos = [self.repo.id]
        items.put(self.conn, self.skill)
        builder, path, n = self.complaint()
        deps = self.deps([screen_answer(self.shared([n], quote=CORRECTION, type="correction")),
                          write_answer(self.unshare_op())])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(self.in_b(), [self.skill.id])
        self.assertEqual([r.status for r in results], ["nothing"])

    def test_unshare_of_a_user_scoped_rule_withdraws_it_from_this_repository_only(self):
        rule = self.put("rule", repos=[], user_scope=True)
        builder, path, n = self.complaint()
        deps = self.deps([screen_answer(self.shared([n], rule.id, CORRECTION, "correction")),
                          write_answer(self.unshare_op(rule.id))])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertNotIn(rule.id, self.in_b())
        self.assertEqual([t.item_id for t in items.tombstones_for(self.conn, self.repo.id)],
                         [rule.id])
        self.assertIn(rule.id, [i.id for i in items.in_scope(self.conn, OTHER)])

    def test_unshare_needs_a_candidate_that_targets_the_item(self):
        self.shared_into_b()
        other = self.put(repos=[OTHER, self.repo.id])
        builder, path, n = self.complaint()
        untargeted = candidate(CORRECTION, [n])
        wrong = self.shared([n], other.id, CORRECTION, "skill_feedback")
        for name, cand in (("no target", untargeted), ("another target", wrong)):
            with self.subTest(name):
                deps = self.deps([screen_answer(cand), write_answer(self.unshare_op())])
                results = pipeline.process_job(self.job(builder, path), deps)
                self.assertIn(self.skill.id, self.in_b())
                self.assertIn("write:0:bad-candidate", self.reasons(results))
                db_reset(self, builder)

    def test_a_reversal_of_a_shared_rule_is_steered_to_unshare_and_leaves_the_other_repository(self):
        rule = self.put("rule", repos=[OTHER, self.repo.id])
        builder, path, n = self.complaint()
        reversal = self.shared([n], rule.id, CORRECTION, "correction")
        retire = {"op": "retire_rule", "candidate": 0, "id": rule.id}
        deps = self.deps([screen_answer(reversal), write_answer(retire),
                          write_answer(self.unshare_op(rule.id))])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["applied"])
        self.assertIn("shared-elsewhere", self.runner.calls[2]["prompt"])
        stored = self.item(rule.id)
        self.assertEqual((stored.status, stored.repos), ("confirmed", [OTHER]))
        self.assertIn(rule.id, [i.id for i in items.in_scope(self.conn, OTHER)])
        self.assertEqual(self.in_b(), [])

    def test_the_rewrite_help_depends_on_whether_this_repository_is_the_origin(self):
        for origin, offered, absent in ((self.repo.id, "unshare", "create_rule"),
                                        (OTHER, "create_rule", None)):
            with self.subTest(origin=origin):
                rule = self.put("rule", repos=[OTHER, self.repo.id], origin_repo=origin)
                builder, path, n = self.complaint()
                reversal = self.shared([n], rule.id, CORRECTION, "correction")
                retire = {"op": "retire_rule", "candidate": 0, "id": rule.id}
                deps = self.deps([screen_answer(reversal), write_answer(retire),
                                  write_answer(retire)])
                pipeline.process_job(self.job(builder, path), deps)
                [line] = [l for l in self.runner.calls[-1]["prompt"].splitlines()
                          if "shared-elsewhere" in l]
                self.assertIn(offered, line)
                if absent:
                    self.assertNotIn(absent, line)
                db_reset(self, builder)
                self.runner.calls.clear()

    def test_a_reversal_that_is_not_corrected_leaves_the_rule_everywhere(self):
        rule = self.put("rule", repos=[OTHER, self.repo.id])
        builder, path, n = self.complaint()
        reversal = self.shared([n], rule.id, CORRECTION, "correction")
        retire = {"op": "retire_rule", "candidate": 0, "id": rule.id}
        deps = self.deps([screen_answer(reversal), write_answer(retire), write_answer(retire)])
        pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual(len(self.runner.calls), 3)
        self.assertEqual(self.item(rule.id).status, "confirmed")
        self.assertIn(rule.id, [i.id for i in items.in_scope(self.conn, OTHER)])

    def test_unshare_only_from_a_quoted_complaint(self):
        self.shared_into_b()
        builder, path, n = self.complaint()
        for name, cand in (("procedure", procedure([n])), ("shared_skill", self.shared([n]))):
            with self.subTest(name):
                deps = self.deps([screen_answer(cand), write_answer(self.unshare_op())])
                pipeline.process_job(self.job(builder, path), deps)
                self.assertIn(self.skill.id, self.in_b())
                db_reset(self, builder)


class SharedChangeTest(SharingCase):
    def test_a_session_outside_the_origin_cannot_change_a_shared_skill_even_as_a_confirmation(self):
        self.skill.repos = [OTHER, self.repo.id]
        items.put(self.conn, self.skill)
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        n = self.line_of(path, CORRECTION)
        patch = {"op": "patch_skill", "candidate": 0, "id": self.skill.id,
                 "old": "Build from a clean checkout", "new": "Build from a fresh clone",
                 "effect": "confirms", "file": None}
        deps = self.deps([screen_answer(self.shared([n], quote=CORRECTION, type="skill_feedback")),
                          write_answer(patch), write_answer(patch)])
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([r.status for r in results], ["nothing"])
        first = [l for l in self.runner.calls[1]["prompt"].splitlines() if self.skill.id in l]
        self.assertTrue(any(prompts.SHARED_IN_MARK in l for l in first))
        rewrite = self.runner.calls[2]["prompt"]
        [line] = [l for l in rewrite.splitlines() if "shared-elsewhere" in l]
        for option in ("covered_by", "create_rule", "unshare"):
            self.assertIn(option, line)
        stored = self.item(self.skill.id)
        self.assertEqual((stored.version, stored.body), (1, SKILL_BODY))


def db_reset(case, builder):
    db.ledger_reset(case.conn, builder.session_id, 0)


if __name__ == "__main__":
    unittest.main()
