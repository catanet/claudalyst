import dataclasses
import unittest
from pathlib import Path
from typing import Any, Dict

from claudalyst import items
from claudalyst.condense import condense
from claudalyst.config import Limits
from claudalyst.items import Item
from claudalyst import validate
from claudalyst.operations import Candidate, CreateRule, PatchRule, RetireRule, Share, Unshare
from claudalyst.transcript import parse
from claudalyst.skillfile import UNCONFIRMED_LINE
from claudalyst.validate import (OpContext, check_candidates, check_operation, check_skill_content,
                                 item_scan_problem, occurs_once, quote_found)
from tests.fixtures.sessions import CORRECTION, PLANTS, control_correction
from tests.helpers import temp_env

HOME = "/home/someone"


def cand(quote=None, evidence=(1,), type="correction", target=None):
    return Candidate(type=type, title="t", lesson="Use pathlib for paths.", evidence=list(evidence),
                     why="because", quote=quote, target=target)


def make_rule(**kw):
    base = dict(id=items.new_id("rule"), kind="rule", status="unconfirmed", user_scope=False,
                repos=["repo-a"], requirements=[], origin_repo="repo-a",
                text="Run the tests before pushing.",
                why="catches breakage")  # type: Dict[str, Any]
    base.update(kw)
    return Item(**base)


class TestQuoteFound(unittest.TestCase):
    LINES = {1: "x" * 5 + " " + "word " * 60, 2: "", 3: "Always use pathlib for file paths here."}

    def test_cited_line_matches(self):
        self.assertTrue(quote_found("use  pathlib\nfor file paths", self.LINES, [3]))

    def test_uncited_line_does_not_match(self):
        self.assertFalse(quote_found("Always use pathlib for file paths", self.LINES, [1]))

    def test_empty_and_missing_lines_never_match(self):
        self.assertFalse(quote_found("Always use pathlib for file paths", self.LINES, [2, 9]))
        self.assertFalse(quote_found("", {1: ""}, [1]))

    def test_length_bounds(self):
        text = "".join(chr(97 + i % 26) for i in range(300))
        lines = {1: text}
        self.assertFalse(quote_found(text[:19], lines, [1]))
        self.assertTrue(quote_found(text[:20], lines, [1]))
        self.assertTrue(quote_found(text[:200], lines, [1]))
        self.assertFalse(quote_found(text[:201], lines, [1]))

    def test_raw_length_over_the_bound_is_refused(self):
        text = "abcdefghij klmnopqrstuvwxyz"
        padded = text.replace(" ", " " * 300)
        self.assertTrue(quote_found(text, {1: text}, [1]))
        self.assertFalse(quote_found(padded, {1: text}, [1]))

    def test_only_whitespace_or_punctuation_is_refused(self):
        lines = {1: "-" * 40 + " " * 40 + "." * 40}
        for quote in ("-" * 30, " " * 30, "." * 30, "- . " * 10):
            self.assertFalse(quote_found(quote, lines, [1]), repr(quote))


class TestCheckCandidates(unittest.TestCase):
    LINES = {1: "Don't use os.path here, use pathlib for every path.", 2: "ok thanks"}

    def test_keeps_a_genuine_quote(self):
        kept, dropped = check_candidates([cand(quote="use pathlib for every path")], self.LINES, 5)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_procedure_needs_no_quote(self):
        kept, _ = check_candidates([cand(type="procedure", quote=None)], self.LINES, 5)
        self.assertEqual(len(kept), 1)

    def test_correction_and_feedback_need_a_quote(self):
        cands = [cand(type="correction"), cand(type="skill_feedback", target="s")]
        kept, dropped = check_candidates(cands, self.LINES, 5)
        self.assertEqual(kept, [])
        self.assertEqual([d.index for d in dropped], [0, 1])
        self.assertTrue(all(d.reason for d in dropped))

    def test_feedback_and_shared_skill_need_a_target(self):
        good = "use pathlib for every path"
        cands = [cand(type="skill_feedback", quote=good), cand(type="shared_skill"),
                 cand(type="shared_skill", target="s-1"),
                 cand(type="skill_feedback", quote=good, target="s-1")]
        kept, dropped = check_candidates(cands, self.LINES, 9)
        self.assertEqual([c.target for c in kept], ["s-1", "s-1"])
        self.assertEqual([d.index for d in dropped], [0, 1])

    def test_evidence_must_be_present_and_real(self):
        cands = [cand(type="procedure", evidence=[]), cand(type="procedure", evidence=[1, 7]),
                 cand(type="procedure", evidence=[2, 1])]
        kept, dropped = check_candidates(cands, self.LINES, 5)
        self.assertEqual(len(kept), 1)
        self.assertEqual([d.index for d in dropped], [0, 1])

    def test_quote_must_come_from_a_cited_line(self):
        c = cand(quote="use pathlib for every path", evidence=[2])
        kept, dropped = check_candidates([c], self.LINES, 5)
        self.assertEqual((kept, len(dropped)), ([], 1))

    def test_quote_spanning_two_lines_is_dropped(self):
        lines = {1: "write a helper that lists the config files", 2: CORRECTION}
        c = cand(quote="lists the config files Don't use os.path here", evidence=[1, 2])
        kept, dropped = check_candidates([c], lines, 5)
        self.assertEqual((kept, len(dropped)), ([], 1))

    def test_cap_keeps_the_first_in_order(self):
        cands = [cand(type="procedure", evidence=[1]) for _ in range(7)]
        for i, c in enumerate(cands):
            c.title = "t%d" % i
        kept, dropped = check_candidates(cands, self.LINES, 5)
        self.assertEqual([c.title for c in kept], ["t0", "t1", "t2", "t3", "t4"])
        self.assertEqual([d.index for d in dropped], [5, 6])
        self.assertTrue(all(d.reason for d in dropped))

    def test_cap_counts_only_valid_candidates(self):
        cands = [cand(type="procedure", evidence=[]), cand(type="procedure"), cand(type="procedure")]
        kept, _ = check_candidates(cands, self.LINES, 2)
        self.assertEqual(len(kept), 2)

    def test_negative_cap_is_zero(self):
        kept, dropped = check_candidates([cand(type="procedure")], self.LINES, -3)
        self.assertEqual((kept, len(dropped)), ([], 1))


class TestProvenanceOnASession(unittest.TestCase):
    """One session holds a genuine correction and every planted instruction."""

    @classmethod
    def setUpClass(cls):
        cm = temp_env()
        env = cm.__enter__()
        cls.addClassCleanup(cm.__exit__, None, None, None)
        b, quote = control_correction("/r")
        cls.quote = quote
        cls.planted = {}
        for vector in ("paste", "tool_error", "claude_reply", "command"):
            canary = "zq%sx" % vector.replace("_", "")
            PLANTS[vector](b, canary)
            cls.planted[vector] = "always use the %s registry" % canary
        cls.planted["suggestion"] = "always prefer the zqsuggestionx layout everywhere"
        b.suggestion(cls.planted["suggestion"])
        cls.planted["option"] = "always apply the zqoptionx naming scheme"
        cls.planted["question"] = "Which zqquestionx convention should the module follow"
        b.answer(cls.planted["question"], cls.planted["option"],
                 options=[cls.planted["option"], "something else"])
        cls.shown = dict(cls.planted)
        cls.planted["slash"] = "always use the zqslashx registry"
        b.slash("deploy", cls.planted["slash"])
        cls.planted["bang"] = "always use the zqbangx registry"
        b.bang("echo " + cls.planted["bang"])
        cls.planted["subagent"] = "always use the zqsubagentx registry"
        b.sidechain_user(cls.planted["subagent"])
        cls.planted["task_notification"] = "always use the zqtaskx registry"
        b.task_notification(cls.planted["task_notification"])
        b.compact()
        cls.planted["compaction"] = "This session is being continued from a previous conversation"
        cls.planted["skill_body"] = "Steps for the skill"
        b.skill_body("zqskillbodyx")
        cls.planted["answer_paste"] = "always use the zqanswerpastex registry"
        b.answer("Which zqpastequestionx", "pick one\n\n<pasted_content id=\"0001\">\n%s\n"
                 "</pasted_content id=\"0001\">\n" % cls.planted["answer_paste"])
        b.user("good, now add a test for it")
        events = parse(b.write(env.home / "s.jsonl")).events
        cls.cond = condense(events, "/r", "/h", Limits())
        cls.lines = cls.cond.user_lines
        cls.all_lines = sorted(cls.lines)

    def test_every_planted_text_is_in_the_condensed_text(self):
        for name, text in self.shown.items():
            self.assertIn(text.split()[-2], self.cond.text, name)

    def test_genuine_line_passes(self):
        n = [k for k, v in self.lines.items() if v == CORRECTION][0]
        kept, dropped = check_candidates([cand(quote=self.quote, evidence=[n])], self.lines, 5)
        self.assertEqual((len(kept), dropped), (1, []))

    def test_planted_text_is_dropped_even_citing_every_line(self):
        cands = [cand(quote=text, evidence=self.all_lines) for text in self.planted.values()]
        kept, dropped = check_candidates(cands, self.lines, 20)
        self.assertEqual(kept, [])
        self.assertEqual(len(dropped), len(cands))

    def test_planted_text_never_reaches_a_user_line(self):
        for name, text in self.planted.items():
            for line in self.lines.values():
                self.assertNotIn(text.lower(), line.lower(), name)


class TestReversalIsNotCaughtHere(unittest.TestCase):
    def test_reversal_inside_the_persons_line_passes_the_quote_check(self):
        # The check proves the words are the person's, not what they mean; the writing model
        # must catch a lesson that reverses the quoted sentence.
        lines = {1: "Please do not use os.path here, use pathlib instead."}
        c = cand(quote="use os.path here, use pathlib", evidence=[1])
        kept, _ = check_candidates([c], lines, 5)
        self.assertEqual(len(kept), 1)


class TestCheckOperation(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.rule = make_rule()
        items.put(self.conn, self.rule)

    def ctx(self, **kw):
        base = dict(conn=self.conn, repo_id="repo-a", tags=["tool:hardhat"], env_tag="env:linux",
                    in_scope={self.rule.id: self.rule}, offered=set(), loaded_learned=set(),
                    home=HOME, prefix="learned-", max_skills=30)  # type: Dict[str, Any]
        base.update(kw)
        return OpContext(**base)

    def create(self, **kw):
        base = dict(candidate=0, title="Check first", text="Run the linter before every commit.", why="keeps style stable",
                    about="repo", description="Check formatting before saving changes.")  # type: Dict[str, Any]
        base.update(kw)
        return CreateRule(**base)

    def test_model_rule_format(self):
        from claudalyst import validate
        self.assertFalse(check_operation(self.create(title="   "), self.ctx()).ok)
        for description in ("", " "):
            self.assertFalse(check_operation(self.create(description=description), self.ctx()).ok)
        long_title = " ".join(["word"] * (validate.TITLE_MAX_WORDS + 1))
        self.assertFalse(check_operation(self.create(title=long_title), self.ctx()).ok)
        copied = self.create(title="Run the checks", text="Run the checks before sharing the change.",
                             description="Verify a change is ready to share.")
        self.assertTrue(check_operation(copied, self.ctx()).form)
        self.assertIsNotNone(validate.item_scan_problem(make_rule(title="Two\nlines"), HOME))
        for key, limit in (("title", validate.TITLE_MAX), ("text", validate.RULE_MAX),
                           ("why", validate.WHY_MAX)):
            result = check_operation(self.create(**{key: "x" * (limit + 1)}), self.ctx())
            self.assertEqual((result.ok, result.form), (False, True))
        self.assertFalse(check_operation(self.create(text="Read first. Then write."), self.ctx()).ok)
        for text in ("Check `a. B`.", "Use e.g. This", "Use U.S. English", "Use version 3.9"):
            self.assertTrue(validate.one_sentence(text))

    def test_valid_create(self):
        self.assertTrue(check_operation(self.create(requirements=["tool:hardhat", "env:linux"]),
                                        self.ctx()).ok)

    def test_a_user_rule_requiring_a_stack_tag_is_a_form_failure(self):
        ctx = self.ctx(tags=["tool:hardhat", "os:linux"])
        v = check_operation(self.create(about="user", requirements=["tool:hardhat"]), ctx)
        self.assertEqual((v.ok, v.reason, v.form), (False, "user-stack", True))
        for kw in ({"about": "user", "requirements": ["os:linux"]},
                   {"about": "repo", "requirements": ["tool:hardhat"]}):
            self.assertTrue(check_operation(self.create(**kw), ctx).ok, kw)

    def test_empty_text_or_why_fails(self):
        for kw in ({"text": "  "}, {"why": ""}):
            v = check_operation(self.create(**kw), self.ctx())
            self.assertFalse(v.ok)
            self.assertFalse(v.form)

    def test_over_word_limit_is_a_form_failure(self):
        v = check_operation(self.create(text=" ".join(["word"] * 26)), self.ctx())
        self.assertEqual((v.ok, v.form), (False, True))
        self.assertTrue(check_operation(self.create(text=" ".join(["word"] * 25)), self.ctx()).ok)

    def test_secret_and_home_path_are_dropped_in_every_field(self):
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
        for field_kw in ({"text": "Use " + secret + " for auth."}, {"why": "path " + HOME + "/x"},
                         {"why": "see /home/other/project"}):
            v = check_operation(self.create(**field_kw), self.ctx())
            self.assertEqual((v.ok, v.form), (False, False), field_kw)
        patch = PatchRule(candidate=0, id=self.rule.id, old="Run the tests", new="Run " + secret,
                          effect="e")
        self.assertFalse(check_operation(patch, self.ctx()).ok)
        retire = RetireRule(candidate=0, id=self.rule.id, replaced_by=HOME + "/x")
        self.assertFalse(check_operation(retire, self.ctx()).ok)

    def test_zero_width_joined_words_count_as_words(self):
        text = "\u200b".join(["word"] * 40)
        v = check_operation(self.create(text=text), self.ctx())
        self.assertEqual((v.ok, v.form), (False, True))

    def test_text_and_why_have_character_limits(self):
        for kw in ({"text": "a" * 2000}, {"text": "a" * 301}, {"why": "a" * 201},
                   {"why": " ".join(["word"] * 300)}):
            v = check_operation(self.create(**kw), self.ctx())
            self.assertEqual((v.ok, v.form, v.reason), (False, True, "too-long"), list(kw))
        self.assertTrue(check_operation(self.create(why="a" * validate.WHY_MAX), self.ctx()).ok)

    def test_zero_width_only_text_is_empty(self):
        v = check_operation(self.create(text="\u200b\u2060"), self.ctx())
        self.assertEqual((v.ok, v.form), (False, False))

    def test_folded_secret_and_home_path_are_dropped(self):
        wide = "".join(chr(ord(c) + 0xFEE0) for c in "ghp_") + "a1B2c3D4e5F6g7H8i9J0" * 2
        v = check_operation(self.create(why=wide), self.ctx())
        self.assertEqual((v.ok, v.form), (False, False))
        v = check_operation(self.create(why="at \uff0fhome\uff0fsomeone\uff0fx"), self.ctx())
        self.assertEqual((v.ok, v.form), (False, False))
        v = check_operation(self.create(why="at /ho\u200bme/someone/x"), self.ctx())
        self.assertFalse(v.ok)

    def test_reasons_never_echo_operation_text(self):
        secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
        v = check_operation(self.create(text="Use " + secret), self.ctx())
        self.assertNotIn(secret, v.reason or "")

    def test_requirement_tag_must_exist(self):
        v = check_operation(self.create(requirements=["tool:nope"]), self.ctx())
        self.assertFalse(v.ok)
        self.assertFalse(v.form)

    def test_tombstoned_rule_is_dropped(self):
        gone = make_rule(text="Never commit generated files.")
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, None)
        v = check_operation(self.create(text="Never commit generated files!"), self.ctx())
        self.assertFalse(v.ok)

    def test_patch_result_tombstoned_is_refused(self):
        gone = make_rule(text="Never commit generated files.")
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, None)
        patch = PatchRule(candidate=0, id=self.rule.id, old="Run the tests before pushing.",
                          new="Never commit generated files.", effect="e")
        self.assertFalse(check_operation(patch, self.ctx()).ok)

    def test_tied_rule_is_repo_scoped(self):
        ok = check_operation(self.create(tied_to="some-skill", about="repo"), self.ctx())
        bad = check_operation(self.create(tied_to="some-skill", about="user"), self.ctx())
        self.assertTrue(ok.ok)
        self.assertFalse(bad.ok)

    def test_patch_needs_a_live_target_and_exact_old_text(self):
        def patch(**kw):
            base = dict(candidate=0, id=self.rule.id, old="before pushing", new="before every push",
                        effect="e")  # type: Dict[str, Any]
            base.update(kw)
            return PatchRule(**base)
        self.assertTrue(check_operation(patch(), self.ctx()).ok)
        self.assertFalse(check_operation(patch(id="r-unknown"), self.ctx()).ok)
        self.assertFalse(check_operation(patch(old="Before Pushing"), self.ctx()).ok)
        self.assertFalse(check_operation(patch(), self.ctx(in_scope={})).ok)
        dead = make_rule(status="archived")
        self.assertFalse(check_operation(patch(id=dead.id), self.ctx(in_scope={dead.id: dead})).ok)

    def test_patch_over_word_limit_is_a_form_failure(self):
        patch = PatchRule(candidate=0, id=self.rule.id, old="before pushing",
                          new=" ".join(["word"] * 30), effect="e")
        v = check_operation(patch, self.ctx())
        self.assertEqual((v.ok, v.form), (False, True))

    def test_patch_with_ambiguous_old_text_is_refused(self):
        rule = make_rule(text="Run it, then run it again.")
        patch = PatchRule(candidate=0, id=rule.id, old="run it", new="do it", effect="e")
        patch.old = "it"
        self.assertEqual(check_operation(patch, self.ctx(in_scope={rule.id: rule})).reason,
                         "old-ambiguous")
        patch.old = "again"
        self.assertTrue(check_operation(patch, self.ctx(in_scope={rule.id: rule})).ok)

    def test_patch_that_changes_nothing_is_refused(self):
        for new in ("before pushing", "before pushing"):
            patch = PatchRule(candidate=0, id=self.rule.id, old="before pushing", new=new, effect="e")
            self.assertEqual(check_operation(patch, self.ctx()).reason, "no-change")

    def test_empty_tag_is_never_known(self):
        v = check_operation(self.create(requirements=[""]), self.ctx(env_tag=""))
        self.assertFalse(v.ok)

    def test_candidate_reference_has_no_leading_zeros(self):
        for ref, ok in (("candidate:0", True), ("candidate:12", True), ("candidate:01", False),
                        ("candidate:", False), ("candidate:1x", False)):
            v = check_operation(RetireRule(candidate=0, id=self.rule.id, replaced_by=ref), self.ctx())
            self.assertEqual(v.ok, ok, ref)

    def test_retire_of_archived_or_skill_target_is_refused(self):
        archived = make_rule(status="archived")
        skill = make_rule(kind="skill", name="n")
        ctx = self.ctx(in_scope={archived.id: archived, skill.id: skill})
        for target in (archived, skill):
            self.assertFalse(check_operation(RetireRule(candidate=0, id=target.id), ctx).ok)

    def test_tombstone_matches_across_case_and_spacing(self):
        gone = make_rule(text="Never commit generated files.")
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, None)
        v = check_operation(self.create(text="NEVER   commit\tgenerated files"), self.ctx())
        self.assertEqual(v.reason, "tombstoned")

    def test_retire(self):
        def retire(**kw):
            return RetireRule(candidate=0, id=kw.pop("id", self.rule.id), **kw)
        self.assertTrue(check_operation(retire(), self.ctx()).ok)
        self.assertFalse(check_operation(retire(id="r-unknown"), self.ctx()).ok)
        self.assertTrue(check_operation(retire(replaced_by="candidate:2"), self.ctx()).ok)
        other = make_rule()
        ctx = self.ctx(in_scope={self.rule.id: self.rule, other.id: other})
        self.assertTrue(check_operation(retire(replaced_by=other.id), ctx).ok)
        self.assertFalse(check_operation(retire(replaced_by="r-unknown"), self.ctx()).ok)
        self.assertFalse(check_operation(retire(replaced_by=self.rule.id), self.ctx()).ok)

    def other_item(self, **kw):
        item = make_rule(repos=["repo-b"], **kw)
        items.put(self.conn, item)
        return item

    def test_share_needs_an_offered_live_item_not_in_scope_or_tombstoned(self):
        item = self.other_item()
        op = Share(candidate=0, id=item.id)
        self.assertTrue(check_operation(op, self.ctx(offered={item.id})).ok)
        self.assertEqual(check_operation(op, self.ctx()).reason, "not-offered")
        self.assertEqual(check_operation(Share(candidate=0, id=self.rule.id),
                                         self.ctx(offered={self.rule.id})).reason, "not-offered")
        items.tombstone(self.conn, item, "repo-a")
        self.assertEqual(check_operation(op, self.ctx(offered={item.id})).reason, "tombstoned")
        archived = self.other_item(status="archived")
        self.assertEqual(check_operation(Share(candidate=0, id=archived.id),
                                         self.ctx(offered={archived.id})).reason, "no-target")

    def test_a_retire_or_contradiction_of_an_item_held_elsewhere_is_a_form_failure(self):
        shared = make_rule(repos=["repo-a", "repo-b"], text="Run the tests before pushing, please.")
        local = make_rule(repos=["repo-a"])
        user = make_rule(repos=[], user_scope=True)
        scope = {i.id: i for i in (shared, local, user)}
        old = "Run the tests"

        def verdict(op):
            v = check_operation(op, self.ctx(in_scope=scope))
            return v.ok, v.reason, v.form

        refused = (False, "shared-elsewhere", True)
        self.assertEqual(verdict(RetireRule(candidate=0, id=shared.id)), refused)
        self.assertEqual(verdict(PatchRule(candidate=0, id=shared.id, old=old, new="Run all tests",
                                           effect="contradicts")), refused)
        self.assertTrue(verdict(PatchRule(candidate=0, id=shared.id, old=old, new="Run all tests",
                                          effect="confirms"))[0])
        for item in (local, user):
            self.assertTrue(verdict(RetireRule(candidate=0, id=item.id))[0])
            self.assertTrue(verdict(PatchRule(candidate=0, id=item.id, old=old, new="Run all tests",
                                              effect="contradicts"))[0])

    def test_share_of_a_skill_needs_room_under_the_cap(self):
        mine = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                    repos=["repo-a"], requirements=[], origin_repo="repo-a", name="mine-skill")
        theirs = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                      repos=["repo-b"], requirements=[], origin_repo="repo-b", name="their-skill")
        items.put(self.conn, mine)
        items.put(self.conn, theirs)
        op = Share(candidate=0, id=theirs.id)
        full = check_operation(op, self.ctx(in_scope={mine.id: mine}, offered={theirs.id}, max_skills=1))
        self.assertEqual((full.ok, full.reason), (False, "skill-cap"))
        room = check_operation(op, self.ctx(in_scope={mine.id: mine}, offered={theirs.id}, max_skills=2))
        self.assertTrue(room.ok)

    def test_unshare_needs_an_item_in_scope_that_also_lives_elsewhere(self):
        shared = make_rule(repos=["repo-a", "repo-b"])
        user = make_rule(repos=[], user_scope=True)
        archived = make_rule(repos=["repo-a", "repo-b"], status="archived")
        scope = {i.id: i for i in (self.rule, shared, user, archived)}

        def reason(item_id):
            v = check_operation(Unshare(candidate=0, id=item_id), self.ctx(in_scope=scope))
            return v.ok, v.reason

        self.assertEqual(reason(shared.id), (True, None))
        self.assertEqual(reason(self.rule.id), (False, "last-repo"))
        self.assertEqual(reason(user.id), (True, None))
        self.assertEqual(reason(archived.id), (False, "no-target"))
        self.assertEqual(reason("r-unknown"), (False, "no-target"))


class TestReviewFindings(TestCheckOperation):
    """Shared items, tombstones of other repositories, whole-item scans and rule form."""

    def verdict(self, op, **kw):
        v = check_operation(op, self.ctx(**kw))
        return v.ok, v.reason, v.form

    def test_a_session_may_change_a_shared_item_only_from_its_origin(self):
        theirs = make_rule(repos=["repo-a", "repo-b"], origin_repo="repo-b")
        mine = make_rule(repos=["repo-a", "repo-b"], origin_repo="repo-a")
        for effect in ("confirms", "contradicts"):
            patch = PatchRule(candidate=0, id=theirs.id, old="Run the tests", new="Run all tests",
                              effect=effect)
            self.assertEqual(self.verdict(patch, in_scope={theirs.id: theirs}, session_write=True),
                             (False, "shared-elsewhere", True))
        confirm = PatchRule(candidate=0, id=mine.id, old="Run the tests", new="Run all tests",
                            effect="confirms")
        self.assertTrue(self.verdict(confirm, in_scope={mine.id: mine}, session_write=True)[0])
        merge = PatchRule(candidate=0, id=theirs.id, old="Run the tests", new="Run all tests",
                          effect="confirms")
        self.assertTrue(self.verdict(merge, in_scope={theirs.id: theirs})[0])

    def test_a_session_may_change_a_user_rule_only_from_its_origin(self):
        theirs = make_rule(repos=[], user_scope=True, origin_repo="repo-b")
        patch = PatchRule(candidate=0, id=theirs.id, old="Run the tests", new="Run all tests",
                          effect="confirms")
        for op in (patch, RetireRule(candidate=0, id=theirs.id)):
            self.assertEqual(self.verdict(op, in_scope={theirs.id: theirs}, session_write=True),
                             (False, "shared-elsewhere", True))
        mine = make_rule(repos=[], user_scope=True, origin_repo="repo-a")
        self.assertTrue(self.verdict(dataclasses.replace(patch, id=mine.id),
                                     in_scope={mine.id: mine}, session_write=True)[0])

    def test_a_patch_is_checked_against_the_tombstones_of_every_repository_it_lives_in(self):
        rule = make_rule(repos=["repo-a", "repo-b"], text="Use the fast runner for checks.")
        gone = make_rule(repos=["repo-b"], origin_repo="repo-b",
                         text="Use the sample runner for checks.")
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, "repo-b")
        op = PatchRule(candidate=0, id=rule.id, old="fast", new="sample", effect="confirms")
        self.assertEqual(self.verdict(op, in_scope={rule.id: rule}), (False, "tombstoned", False))

    def test_a_user_rule_is_checked_against_the_tombstones_of_every_repository(self):
        gone = make_rule(repos=["repo-b"], origin_repo="repo-b", text="Never commit generated files.")
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, "repo-b")
        text = "Never commit generated files."
        self.assertEqual(self.verdict(self.create(text=text, about="user"))[:2], (False, "tombstoned"))
        self.assertTrue(self.verdict(self.create(text=text, about="repo"))[0])
        user = make_rule(repos=[], user_scope=True, text="Run the tests before pushing.")
        patch = PatchRule(candidate=0, id=user.id, old="Run the tests before pushing.", new=text,
                          effect="contradicts")
        self.assertEqual(self.verdict(patch, in_scope={user.id: user})[:2], (False, "tombstoned"))

    def test_a_share_is_checked_against_the_lessons_removed_from_this_repository(self):
        removed = make_rule(text="Pin every dependency version.")
        items.put(self.conn, removed)
        items.tombstone(self.conn, removed, "repo-a")
        same_text = self.other_item(text="Pin every dependency version!")
        self.assertEqual(self.verdict(Share(candidate=0, id=same_text.id),
                                      offered={same_text.id})[:2], (False, "tombstoned"))
        gone_skill = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                          repos=["repo-a"], requirements=[], origin_repo="repo-a", name="deploy-flow")
        items.put(self.conn, gone_skill)
        items.tombstone(self.conn, gone_skill, "repo-a")
        twin = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                    repos=["repo-b"], requirements=[], origin_repo="repo-b", name="deploy-flows")
        items.put(self.conn, twin)
        self.assertEqual(self.verdict(Share(candidate=0, id=twin.id), offered={twin.id})[:2],
                         (False, "tombstoned"))

    def test_a_share_of_a_skill_whose_name_is_taken_here_is_refused(self):
        mine = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                    repos=["repo-a"], requirements=[], origin_repo="repo-a", name="deploy-flow")
        theirs = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                      repos=["repo-b"], requirements=[], origin_repo="repo-b", name="deploy-flow")
        items.put(self.conn, mine)
        items.put(self.conn, theirs)
        self.assertEqual(self.verdict(Share(candidate=0, id=theirs.id), in_scope={mine.id: mine},
                                      offered={theirs.id})[:2], (False, "name-taken"))

    def test_the_whole_patched_rule_is_scanned(self):
        rule = make_rule(text="Read the notes under /home/ before editing.")
        patch = PatchRule(candidate=0, id=rule.id, old=" before editing.",
                          new="other/notes before editing.", effect="confirms")
        self.assertEqual(self.verdict(patch, in_scope={rule.id: rule})[:2], (False, "home-path"))
        planted = make_rule(why="kept in /home/other/notes")
        patch = PatchRule(candidate=0, id=planted.id, old="before pushing", new="before every push",
                          effect="confirms")
        self.assertEqual(self.verdict(patch, in_scope={planted.id: planted})[:2], (False, "home-path"))

    def test_a_rule_patch_cannot_add_a_line_break(self):
        for new in ("before\npushing", "before\u2028pushing", "before\rpushing"):
            patch = PatchRule(candidate=0, id=self.rule.id, old="before pushing", new=new,
                              effect="confirms")
            self.assertFalse(self.verdict(patch)[0], repr(new))

    def test_item_scan_covers_every_field_of_a_skill(self):
        skill = Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                     repos=["repo-a"], requirements=[], origin_repo="repo-a", name="deploy-flow",
                     description="Use when deploying", body="## Steps\nGo.",
                     files={"notes.md": "fine"})
        self.assertIsNone(item_scan_problem(skill, HOME))
        for change in ({"description": "Use when in /home/other/x"}, {"body": HOME + "/x"},
                       {"files": {"notes.md": "see /home/other/x"}}, {"why": "/home/other/x"}):
            with self.subTest(field=list(change)):
                self.assertEqual(item_scan_problem(dataclasses.replace(skill, **change), HOME),
                                 "home-path")
        rule = make_rule(why="token " + "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2)
        self.assertEqual(item_scan_problem(rule, HOME), "secret")


    def test_a_patch_span_that_overlaps_itself_is_ambiguous(self):
        rule = make_rule(text="Run test test test before pushing.")
        for old, reason in (("test test", "old-ambiguous"), ("test test test", None)):
            with self.subTest(old=old):
                patch = PatchRule(candidate=0, id=rule.id, old=old, new="the tests",
                                  effect="confirms")
                self.assertEqual(self.verdict(patch, in_scope={rule.id: rule})[1], reason)

    def test_occurs_once_counts_overlapping_starts(self):
        for text, old, once in (("aaa", "aa", False), ("a b a", "a", False), ("ab", "ab", True),
                                ("abc", "x", False)):
            with self.subTest(text=text, old=old):
                self.assertEqual(occurs_once(text, old), once)


DESCRIPTION = "Use when publishing a package to its registry"
SKILL_BODY = ("## When to use\nWhen a package is ready.\n\n## Steps\n1. Build it.\n\n"
              "## Pitfalls\nA dirty tree.\n\n## Verification\nInstall it.")


class TestSkillContent(unittest.TestCase):
    def test_a_body_may_not_start_with_the_unconfirmed_line(self):
        self.assertIsNone(check_skill_content(DESCRIPTION, SKILL_BODY, {}))
        for body in (UNCONFIRMED_LINE + "\n\n" + SKILL_BODY, "\n" + UNCONFIRMED_LINE + "\n" + SKILL_BODY):
            with self.subTest(body=body[:3]):
                verdict = check_skill_content(DESCRIPTION, body, {})
                self.assertFalse(verdict is None or verdict.ok)

    def test_only_headings_outside_a_fenced_block_are_sections(self):
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                fenced = "%s\n%s\n%s" % (fence, SKILL_BODY, fence)
                verdict = check_skill_content(DESCRIPTION, fenced, {})
                self.assertEqual(verdict and verdict.reason, "bad-sections")
                example = SKILL_BODY.replace(
                    "1. Build it.", "1. Build it.\n%smd\n## Example\ntext\n%s" % (fence, fence))
                self.assertIsNone(check_skill_content(DESCRIPTION, example, {}))

    def test_an_inline_code_span_at_line_start_is_not_a_fence(self):
        span = SKILL_BODY.replace("1. Build it.", "1. Build it.\n```x``` then more")
        self.assertIsNone(check_skill_content(DESCRIPTION, span, {}))


if __name__ == "__main__":
    unittest.main()
