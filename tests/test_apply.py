import dataclasses
import json
import sqlite3
import unittest
from typing import Any, Dict
from unittest import mock

from claudalyst import apply, db, items
from claudalyst.apply import ApplyContext
from claudalyst.operations import (Candidate, CreateRule, PatchRule, RetireRule, Share, Skip,
                                   Unshare)
from tests.helpers import temp_env

OLD = "Run the tests before pushing, to catch breakage early."


def got(conn: sqlite3.Connection, item_id: str) -> items.Item:
    item = items.get(conn, item_id)
    assert item is not None, item_id
    return item


# The typed text of user line 0, which every candidate here cites: it holds each quote.
LINES = {0: "quote zero is here, long enough; quote one is here, long enough; "
            "quote two is here, long enough; a quote of about twenty characters"}


def cand(quote="a quote of about twenty characters", type="correction"):
    return Candidate(type=type, title="t", lesson="l", evidence=[0], why="w", quote=quote)


class ApplyCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.ctx = ApplyContext(self.conn, self.env.paths, "repo-a", "sess-1", "seg-1", 100.0,
                                [cand("quote zero is here, long enough"), cand("quote one is here, long enough")],
                                user_lines=LINES, home="/home/someone")

    def another(self) -> ApplyContext:
        """The context for another segment: a segment is applied once."""
        self.segments = getattr(self, "segments", 1) + 1
        return dataclasses.replace(self.ctx, segment_ref="seg-%d" % self.segments)

    def existing(self, **kw):
        base = dict(id=items.new_id("rule"), kind="rule", status="confirmed", user_scope=False,
                    repos=["repo-a"], requirements=[], origin_repo="repo-a", text=OLD,
                    why="w")  # type: Dict[str, Any]
        base.update(kw)
        item = items.Item(**base)
        items.put(self.conn, item)
        return item

    def create(self, **kw):
        base = dict(candidate=0, title="Check first", text="Prefer small commits, because review is easier.",
                    why="review", about="repo")  # type: Dict[str, Any]
        base.update(kw)
        return CreateRule(**base)

    def actions(self, item_id):
        return [c.action for c in items.changes_since(self.conn, 0.0) if c.item_id == item_id]


class ApplyTest(ApplyCase):
    def test_the_stored_rule_keeps_its_title(self):
        [a] = apply.apply_operations(self.ctx, [self.create(title="Check first")], [])
        self.assertEqual(got(self.conn, a.item_id).title, "Check first")

    def test_create_repo_rule(self):
        [a] = apply.apply_operations(self.ctx, [self.create()], [])
        self.assertEqual(a.action, "created")
        item = got(self.conn, a.item_id)
        self.assertEqual((item.status, item.repos, item.user_scope), ("unconfirmed", ["repo-a"], False))
        [ev] = items.evidence_for(self.conn, a.item_id)
        self.assertEqual((ev.session_id, ev.segment_ref, ev.quote),
                         ("sess-1", "seg-1", "quote zero is here, long enough"))
        self.assertIn("created", self.actions(a.item_id))

    def test_a_new_user_rule_is_held_in_its_origin_until_earned(self):
        [a] = apply.apply_operations(self.ctx, [self.create(about="user")], [])
        item = got(self.conn, a.item_id)
        self.assertEqual((item.user_scope, item.user_pending, item.repos),
                         (False, True, ["repo-a"]))
        self.assertIn(a.item_id, [i.id for i in items.in_scope(self.conn, "repo-a")])
        self.assertNotIn(a.item_id, [i.id for i in items.in_scope(self.conn, "repo-b")])

    def test_personal_rules_decides_whether_a_new_user_rule_is_held_or_live_everywhere(self):
        for value, everywhere in (("hold", False), ("immediate", True)):
            with self.subTest(personal_rules=value):
                self.env.paths.config.write_text(json.dumps({"personal_rules": value}),
                                                 encoding="utf-8")
                op = self.create(about="user", text="Prefer %s commits." % value)
                [a] = apply.apply_operations(self.another(), [op], [])
                item = got(self.conn, a.item_id)
                self.assertEqual((item.user_scope, item.user_pending, item.status),
                                 (everywhere, not everywhere, "unconfirmed"))
                self.assertEqual(a.item_id in [i.id for i in items.in_scope(self.conn, "repo-b")],
                                 everywhere)

    def test_the_same_user_rule_learned_in_a_second_repository_goes_everywhere(self):
        [a] = apply.apply_operations(self.ctx, [self.create(about="user")], [])
        there = dataclasses.replace(self.ctx, repo_id="repo-b", segment_ref="seg-2")
        same = self.create(about="user", text="Prefer  small commits, because review is easier!")
        [b] = apply.apply_operations(there, [same], [])
        self.assertEqual((b.item_id, b.action), (a.item_id, "confirmed"))
        item = got(self.conn, a.item_id)
        self.assertEqual((item.user_scope, item.user_pending), (True, False))
        self.assertIn(a.item_id, [i.id for i in items.in_scope(self.conn, "repo-c")])
        self.assertEqual(len(items.evidence_for(self.conn, a.item_id)), 2)
        self.assertEqual(len(items.live(self.conn)), 1)

    def test_a_segment_already_applied_applies_nothing_again(self):
        [a] = apply.apply_operations(self.ctx, [self.create()], [])
        self.assertTrue(items.segment_applied(self.conn, self.ctx.segment_ref))
        again = apply.apply_operations(self.ctx, [self.create(text="Another rule, because.")], [])
        self.assertEqual(again, [])
        self.assertEqual(len(items.evidence_for(self.conn, a.item_id)), 1)
        self.assertEqual([i.id for i in items.live(self.conn)], [a.item_id])

    def test_a_retire_whose_replacement_is_gone_or_out_of_scope_is_stale(self):
        old = self.existing()
        removed = self.existing(text="Run the full suite before pushing, to be safe.")
        items.tombstone(self.conn, removed, None)
        elsewhere = self.existing(text="Run the quick suite first.", repos=["repo-b"])
        for replacement in (removed, elsewhere):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.another(), [RetireRule(
                    candidate=0, id=old.id, replaced_by=replacement.id)], [])
        after = got(self.conn, old.id)
        self.assertEqual((after.status, after.replaced_by), ("confirmed", None))

    def test_a_user_rule_requiring_a_stack_tag_is_never_made_user_wide(self):
        self.env.paths.config.write_text(json.dumps({"personal_rules": "immediate"}),
                                         encoding="utf-8")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [self.create(about="user",
                                                          requirements=["tool:hardhat"])], [])
        held = self.existing(status="unconfirmed", user_pending=True,
                             requirements=["tool:hardhat"])
        self.assertFalse(items.promote_pending(self.conn, held.id))
        self.assertEqual((got(self.conn, held.id).user_scope, got(self.conn, held.id).repos),
                         (False, ["repo-a"]))

    def test_a_held_user_rule_is_not_promoted_over_a_removal_elsewhere(self):
        [a] = apply.apply_operations(self.ctx, [self.create(about="user")], [])
        gone = self.existing(repos=["repo-c"], origin_repo="repo-c", text=got(self.conn, a.item_id).text)
        items.tombstone(self.conn, gone, "repo-c")
        self.assertFalse(items.promote_pending(self.conn, a.item_id))
        self.assertTrue(got(self.conn, a.item_id).user_pending)

    def test_a_rule_equal_to_a_live_one_in_scope_adds_evidence_instead(self):
        for about, user_scope in (("repo", False), ("user", True)):
            with self.subTest(about=about):
                old = self.existing(status="unconfirmed", user_scope=user_scope,
                                    repos=[] if user_scope else ["repo-a"])
                [a] = apply.apply_operations(self.another(), [self.create(text=OLD.upper(), about=about)], [])
                self.assertEqual((a.item_id, a.action), (old.id, "confirmed"))
                after = got(self.conn, old.id)
                self.assertEqual((after.evidence_count, after.confirmations), (1, 1))
                self.assertEqual(len(items.live(self.conn)), 1)
                items.set_status(self.conn, old.id, "archived")

    def test_a_rule_differing_only_in_a_symbol_is_a_new_rule(self):
        old = self.existing(text="Accept a count when x < 5.")
        [a] = apply.apply_operations(self.ctx, [self.create(text="Accept a count when x > 5.")], [])
        self.assertEqual(a.action, "created")
        self.assertNotEqual(a.item_id, old.id)
        self.assertEqual(got(self.conn, old.id).confirmations, 0)

    def test_a_reversal_leaves_the_new_rule_live(self):
        old = self.existing(text="Accept a count when x < 5.")
        retire = RetireRule(candidate=1, id=old.id, replaced_by="candidate:0")
        res = apply.apply_operations(
            self.ctx, [self.create(text="Accept a count when x > 5."), retire], [])
        self.assertEqual(sorted(a.action for a in res), ["created", "retired"])
        self.assertEqual([i.text for i in items.in_scope(self.conn, "repo-a")],
                         ["Accept a count when x > 5."])
        self.assertEqual(got(self.conn, old.id).status, "archived")

    def test_the_same_text_tied_to_another_skill_is_a_new_rule(self):
        old = self.existing(text=OLD, tied_to="preview-a")
        [a] = apply.apply_operations(self.ctx, [self.create(text=OLD, tied_to="preview-b")], [])
        self.assertEqual(a.action, "created")
        self.assertEqual(got(self.conn, a.item_id).tied_to, "preview-b")
        self.assertEqual(got(self.conn, old.id).confirmations, 0)

    def test_a_user_rule_equal_to_a_repository_rule_is_held_as_its_own(self):
        old = self.existing(status="unconfirmed")
        [a] = apply.apply_operations(self.ctx, [self.create(text=OLD, about="user")], [])
        self.assertEqual(a.action, "created")
        self.assertNotEqual(a.item_id, old.id)
        self.assertTrue(got(self.conn, a.item_id).user_pending)

    def test_tied_rule_is_not_user_scoped(self):
        [a] = apply.apply_operations(self.ctx, [self.create(about="user", tied_to="some-skill")], [])
        item = got(self.conn, a.item_id)
        self.assertFalse(item.user_scope)
        self.assertEqual(item.repos, ["repo-a"])
        self.assertNotIn(a.item_id, [i.id for i in items.in_scope(self.conn, "repo-b")])

    def test_patch_rule_versions_and_counts(self):
        old = self.existing()
        op = PatchRule(candidate=1, id=old.id, old=OLD, new="Run the tests first, to catch breakage.",
                       effect="contradicts")
        [a] = apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(a.action, "patched")
        item = got(self.conn, old.id)
        self.assertEqual((item.version, item.status, item.contradictions, item.confirmations),
                         (2, "unconfirmed", 1, 0))
        first = items.version_content(self.conn, old.id, 1)
        assert first is not None
        self.assertEqual(first["text"], OLD)
        self.assertEqual(len(items.evidence_for(self.conn, old.id)), 1)
        self.assertIn("updated", self.actions(old.id))

    def test_patch_confirms_counts_confirmation(self):
        old = self.existing()
        op = PatchRule(candidate=0, id=old.id, old=OLD, new="Run tests first.", effect="confirms")
        apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, old.id).confirmations, 1)

    def test_retire_with_replacement_in_same_answer(self):
        old = self.existing()
        retire = RetireRule(candidate=1, id=old.id, replaced_by="candidate:0")
        res = apply.apply_operations(self.ctx, [self.create(), retire], [])
        new_id = [a.item_id for a in res if a.action == "created"][0]
        item = got(self.conn, old.id)
        self.assertEqual((item.status, item.replaced_by, item.contradictions),
                         ("archived", new_id, 1))
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [new_id])
        self.assertIn("status:archived", self.actions(old.id))

    def test_retire_listed_before_the_create_it_names(self):
        old = self.existing()
        retire = RetireRule(candidate=1, id=old.id, replaced_by="candidate:0")
        res = apply.apply_operations(self.ctx, [retire, self.create()], [])
        new_id = [a.item_id for a in res if a.action == "created"][0]
        self.assertEqual(got(self.conn, old.id).replaced_by, new_id)

    def test_a_retire_whose_replacement_the_same_answer_retires_is_ignored(self):
        twin = "Run the full suite before pushing, to be safe."
        for retirer, literal in ((0, False), (1, False), (0, True), (1, True)):
            with self.subTest(retirer=retirer, literal=literal):
                old, other = self.existing(), self.existing(text=twin)
                ops = [self.create(candidate=retirer, text=twin),  # states `other` again
                       RetireRule(candidate=retirer, id=old.id,
                                  replaced_by=other.id if literal else "candidate:%d" % retirer),
                       RetireRule(candidate=1 - retirer, id=other.id)]
                res = apply.apply_operations(self.another(), ops, [])
                self.assertIn(("retire_rule", old.id, "ignored"),
                              [(a.op, a.item_id, a.action) for a in res])
                after = got(self.conn, old.id)
                self.assertEqual((after.status, after.replaced_by, after.contradictions),
                                 ("confirmed", None, 0))
                self.assertEqual(got(self.conn, other.id).status, "archived")
                items.set_status(self.conn, old.id, "archived")

    def test_retire_already_archived_is_noop(self):
        old = self.existing(status="archived")
        before = got(self.conn, old.id)
        [a] = apply.apply_operations(self.ctx, [RetireRule(candidate=0, id=old.id)], [])
        self.assertEqual(a.action, "ignored")
        after = got(self.conn, old.id)
        self.assertEqual((after.contradictions, after.revision), (0, before.revision))
        self.assertEqual(items.evidence_for(self.conn, old.id), [])

    def test_covered_skip_confirms(self):
        old = self.existing()
        [a] = apply.apply_operations(self.ctx, [], [Skip(candidate=1, reason="r", covered_by=old.id)])
        self.assertEqual(a.action, "confirmed")
        self.assertEqual(got(self.conn, old.id).confirmations, 1)
        [ev] = items.evidence_for(self.conn, old.id)
        self.assertEqual(ev.quote, "quote one is here, long enough")

    def test_covered_skip_outside_scope_is_ignored(self):
        archived = self.existing(status="archived")
        removed = self.existing()
        items.tombstone(self.conn, removed, None)
        other = self.existing(repos=["repo-b"])
        for target in (archived, removed, other):
            [a] = apply.apply_operations(
                self.another(), [], [Skip(candidate=0, reason="r", covered_by=target.id)])
            self.assertEqual(a.action, "ignored")
            self.assertEqual(got(self.conn, target.id).confirmations, 0)
            self.assertEqual(items.evidence_for(self.conn, target.id), [])

    def test_stale_patch_rolls_back_everything(self):
        old = self.existing(text="Something else entirely, for another reason.")
        ops = [self.create(), PatchRule(candidate=1, id=old.id, old=OLD, new="x y", effect="confirms")]
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, ops, [])
        self.assertIsInstance(apply.Stale("x"), items.Conflict)
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [old.id])
        self.assertEqual(self.actions(old.id), ["created"])
        self.assertFalse(self.conn.in_transaction)

    def test_conflict_from_items_rolls_back_everything(self):
        old = self.existing()
        real_put = items.put
        calls = []

        def flaky(conn, item):
            calls.append(item.id)
            if len(calls) == 2:
                raise items.Conflict("concurrent writer")
            real_put(conn, item)

        op = PatchRule(candidate=1, id=old.id, old=OLD, new="Run tests first.", effect="confirms")
        with mock.patch.object(items, "put", flaky):
            with self.assertRaises(items.Conflict):
                apply.apply_operations(self.ctx, [self.create(), op], [])
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [old.id])
        self.assertEqual(got(self.conn, old.id).text, OLD)
        self.assertEqual(items.evidence_for(self.conn, old.id), [])

    def test_all_or_nothing(self):
        with self.assertRaises(items.Conflict):
            apply.apply_operations(
                self.ctx, [self.create(), RetireRule(candidate=1, id="r-missing")], [])
        self.assertEqual(items.in_scope(self.conn, "repo-a"), [])
        self.assertEqual(items.changes_since(self.conn, 0.0), [])

    def test_substring_patch_applies(self):
        old = self.existing(text="Run the tests before pushing, to catch breakage early.")
        op = PatchRule(candidate=0, id=old.id, old="before pushing", new="before merging",
                       effect="confirms")
        apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, old.id).text,
                         "Run the tests before merging, to catch breakage early.")

    def test_patch_old_gone_or_twice_is_stale(self):
        old = self.existing(text="Run tests, then run tests again, to be sure.")
        for span in ("absent span", "tests"):
            op = PatchRule(candidate=0, id=old.id, old=span, new="zzz", effect="confirms")
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [self.create(), op], [])
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [old.id])
        self.assertEqual(got(self.conn, old.id).version, 1)

    def test_a_patch_span_that_overlaps_itself_is_stale(self):
        old = self.existing(text="Run test test test before pushing.")
        op = PatchRule(candidate=0, id=old.id, old="test test", new="the tests", effect="confirms")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, old.id).text, "Run test test test before pushing.")

    def test_creates_of_one_candidate_store_the_same_requirements_in_any_order(self):
        go, rust = self.create(requirements=["lang:go"]), self.create(requirements=["lang:rust"])
        here = apply.apply_operations(self.ctx, [go, rust], [])
        there = apply.apply_operations(
            dataclasses.replace(self.ctx, repo_id="repo-b", segment_ref="seg-b"), [rust, go], [])
        stored = [got(self.conn, a.item_id).requirements
                  for a in here + there if a.action == "created"]
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[0], stored[1])

    def test_patch_without_change_is_an_error(self):
        old = self.existing()
        op = PatchRule(candidate=0, id=old.id, old=OLD, new=OLD, effect="confirms")
        with self.assertRaises(ValueError):
            apply.apply_operations(self.ctx, [self.create(), op], [])
        self.assertEqual(got(self.conn, old.id).status, "confirmed")
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [old.id])

    def test_unresolvable_replacement_is_value_error(self):
        old = self.existing()
        op = RetireRule(candidate=0, id=old.id, replaced_by="candidate:1")
        with self.assertRaises(ValueError):
            apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, old.id).status, "confirmed")

    def test_refuses_to_run_inside_a_transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(RuntimeError):
                apply.apply_operations(self.ctx, [self.create()], [])
        finally:
            self.conn.execute("ROLLBACK")

    def test_the_check_runs_under_the_write_lock_and_its_refusal_stores_nothing(self):
        other = self.env.conn(0.0)
        self.addCleanup(other.close)
        locked = []

        def check():
            try:  # another writer, such as a pause, waits for this transaction
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
            except sqlite3.OperationalError as exc:
                locked.append(db.is_busy(exc))
            raise LookupError("refused")

        with self.assertRaises(LookupError):
            apply.apply_operations(dataclasses.replace(self.ctx, check=check), [self.create()], [])
        self.assertEqual(locked, [True])
        self.assertEqual((items.live(self.conn), items.segment_applied(self.conn, "seg-1")),
                         ([], False))
        self.assertEqual(len(apply.apply_operations(self.ctx, [self.create()], [])), 1)

    def test_change_rows_for_skip_patch_and_retire(self):
        skip_target = self.existing()
        apply.apply_operations(self.ctx, [], [Skip(candidate=0, reason="r", covered_by=skip_target.id)])
        self.assertTrue({"confirmed", "evidence"} <= set(self.actions(skip_target.id)))
        for effect, expected in (("confirms", "confirmed"), ("contradicts", "contradicted")):
            item = self.existing()
            op = PatchRule(candidate=0, id=item.id, old=OLD, new="Run tests first.", effect=effect)
            apply.apply_operations(self.another(), [op], [])
            self.assertTrue({"updated", "status:unconfirmed", expected, "evidence"}
                            <= set(self.actions(item.id)))
        gone = self.existing()
        apply.apply_operations(self.another(), [RetireRule(candidate=0, id=gone.id)], [])
        self.assertTrue({"status:archived", "contradicted", "evidence"} <= set(self.actions(gone.id)))

    def test_targets_changed_by_another_connection_are_stale(self):
        other = self.env.conn()
        self.addCleanup(other.close)

        def archive(item):
            items.set_status(other, item.id, "archived")

        def tombstone(item):
            items.tombstone(other, got(other, item.id), "repo-a")

        def retext(item):
            changed = got(other, item.id)
            changed.text = "Totally different wording, for another reason."
            items.put(other, changed)

        for change in (archive, tombstone, retext):
            target = self.existing()
            op = PatchRule(candidate=0, id=target.id, old=OLD, new="Run tests first.", effect="confirms")
            change(target)
            before = got(self.conn, target.id)
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [self.create(), op], [])
            after = got(self.conn, target.id)
            self.assertEqual((after.version, after.confirmations, after.status),
                             (before.version, 0, before.status))
            self.assertEqual(items.evidence_for(self.conn, target.id), [])
        self.assertEqual([i.text for i in items.in_scope(self.conn, "repo-a")
                          if i.text.startswith("Prefer")], [])

    def test_retire_of_other_scope_or_tombstoned_is_stale(self):
        elsewhere = self.existing(repos=["repo-b"])
        tomb = self.existing()
        items.tombstone(self.conn, tomb, "repo-a")
        for target in (elsewhere, tomb):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [RetireRule(candidate=0, id=target.id)], [])
            self.assertEqual(got(self.conn, target.id).contradictions, 0)

    def test_patch_of_archived_or_other_scope_is_stale(self):
        for target in (self.existing(status="archived"), self.existing(repos=["repo-b"])):
            op = PatchRule(candidate=0, id=target.id, old=OLD, new="Run tests first.", effect="confirms")
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [op], [])
            self.assertEqual(got(self.conn, target.id).text, OLD)

    def test_skip_on_item_tombstoned_for_this_repo_is_ignored(self):
        target = self.existing()
        items.tombstone(self.conn, target, "repo-a")
        [a] = apply.apply_operations(self.ctx, [], [Skip(candidate=0, reason="r", covered_by=target.id)])
        self.assertEqual(a.action, "ignored")
        self.assertEqual(items.evidence_for(self.conn, target.id), [])

    def test_a_user_scoped_rule_is_patched_or_retired_only_from_its_origin(self):
        theirs = self.existing(user_scope=True, repos=[], origin_repo="repo-b")
        patch = PatchRule(candidate=0, id=theirs.id, old=OLD, new="Run tests first.",
                          effect="confirms")
        for op in (patch, RetireRule(candidate=1, id=theirs.id)):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [op], [])
        self.assertEqual((got(self.conn, theirs.id).text, got(self.conn, theirs.id).status),
                         (OLD, "confirmed"))
        mine = self.existing(user_scope=True, repos=[], origin_repo="repo-a")
        res = apply.apply_operations(self.ctx, [dataclasses.replace(patch, id=mine.id)], [])
        self.assertEqual([a.action for a in res], ["patched"])

    def test_several_creates_for_one_candidate_resolve_in_a_fixed_order(self):
        results = []
        for flip in (False, True):
            with temp_env() as env:
                conn = env.conn()
                try:
                    old = items.Item(id="r-fixed", kind="rule", status="confirmed", user_scope=False,
                                     repos=["repo-a"], requirements=[], origin_repo="repo-a",
                                     text=OLD, why="w")
                    items.put(conn, old)
                    ctx = ApplyContext(conn, env.paths, "repo-a", "s", "g", 1.0, [cand(), cand()],
                                       user_lines=LINES)
                    ops = [self.create(text="Alpha rule, because reasons."),
                           self.create(text="Beta rule, because reasons."),
                           RetireRule(candidate=1, id="r-fixed", replaced_by="candidate:0")]
                    if flip:
                        ops.reverse()
                    apply.apply_operations(ctx, ops, [])
                    replacement = got(conn, "r-fixed").replaced_by
                    assert replacement is not None
                    target = got(conn, replacement)
                    results.append(target.text)
                finally:
                    conn.close()
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], "Alpha rule, because reasons.")

    def test_same_result_for_any_order(self):
        def run(order):
            with temp_env() as env:
                conn = env.conn()
                try:
                    def put(item_id, text):
                        items.put(conn, items.Item(
                            id=item_id, kind="rule", status="confirmed", user_scope=False,
                            repos=["repo-a"], requirements=[], origin_repo="repo-a",
                            text=text, why="w"))
                    put("r-retire", OLD)
                    put("r-patch", "Keep functions short, to stay readable.")
                    put("r-cover", "Name things well, to help readers.")
                    ctx = ApplyContext(conn, env.paths, "repo-a", "s", "g", 1.0,
                                       [cand("quote zero is here, long enough"),
                                        cand("quote one is here, long enough"),
                                        cand("quote two is here, long enough")],
                                       user_lines=LINES)
                    pieces = [("op", self.create()),
                              ("op", RetireRule(candidate=1, id="r-retire", replaced_by="candidate:0")),
                              ("op", PatchRule(candidate=2, id="r-patch", old="short", new="small",
                                               effect="contradicts")),
                              ("skip", Skip(candidate=0, reason="r", covered_by="r-cover"))]
                    seq = [pieces[k] for k in order]
                    ops = [p for kind, p in seq if kind == "op"]
                    skips = [p for kind, p in seq if kind == "skip"]
                    res = apply.apply_operations(ctx, ops, skips)
                    new_id = [a.item_id for a in res if a.action == "created"][0]

                    def norm(value):
                        return "NEW" if value == new_id else value
                    state = []
                    for item_id in ("r-retire", "r-patch", "r-cover", new_id):
                        item = got(conn, item_id)
                        state.append((norm(item_id), item.status, item.text, norm(item.replaced_by),
                                      item.confirmations, item.contradictions, item.version,
                                      [(e.segment_ref, e.quote) for e in items.evidence_for(conn, item_id)]))
                    changes = sorted((norm(c.item_id), c.repo_id, c.action)
                                     for c in items.changes_since(conn, 0.0))
                    return state, changes, [(a.op, norm(a.item_id), a.action) for a in res]
                finally:
                    conn.close()
        baseline = run((0, 1, 2, 3))
        for order in ((3, 2, 1, 0), (1, 3, 0, 2), (2, 0, 3, 1)):
            self.assertEqual(run(order), baseline, order)


class ShareApplyTest(ApplyCase):
    def shared_elsewhere(self, **kw):
        return self.existing(repos=["repo-b"], **kw)

    def test_share_adds_the_repository_with_evidence_and_a_change_row(self):
        item = self.shared_elsewhere()
        [a] = apply.apply_operations(self.ctx, [Share(candidate=1, id=item.id)], [])
        self.assertEqual((a.action, a.item_id), ("shared", item.id))
        stored = got(self.conn, item.id)
        self.assertEqual((stored.repos, stored.status), (["repo-a", "repo-b"], "confirmed"))
        [ev] = items.evidence_for(self.conn, item.id)
        self.assertEqual((ev.segment_ref, ev.quote), ("seg-1", "quote one is here, long enough"))
        self.assertTrue({"repo-added", "evidence"} <= set(self.actions(item.id)))

    def test_share_into_a_repository_that_holds_it_changes_nothing(self):
        item = self.existing()
        [a] = apply.apply_operations(self.ctx, [Share(candidate=0, id=item.id)], [])
        self.assertEqual(a.action, "ignored")
        self.assertEqual(items.evidence_for(self.conn, item.id), [])

    def test_share_of_an_item_that_is_gone_or_tombstoned_here_is_stale(self):
        archived = self.shared_elsewhere()
        items.set_status(self.conn, archived.id, "archived")
        tomb = self.shared_elsewhere()
        items.tombstone(self.conn, tomb, "repo-a")
        user = self.existing(repos=[], user_scope=True)
        for target in (archived, tomb, user):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [Share(candidate=0, id=target.id)], [])
            self.assertEqual(items.evidence_for(self.conn, target.id), [])
        self.assertNotIn("repo-a", got(self.conn, tomb.id).repos)

    def test_sharing_a_held_user_rule_into_a_second_repository_promotes_it(self):
        held = self.existing(repos=["repo-b"], origin_repo="repo-b", requirements=["os:linux"],
                             user_pending=True)
        [a] = apply.apply_operations(self.ctx, [Share(candidate=0, id=held.id)], [])
        self.assertEqual(a.action, "shared")
        stored = got(self.conn, held.id)
        self.assertEqual((stored.user_scope, stored.user_pending), (True, False))

    def test_a_retire_or_contradiction_of_an_item_held_elsewhere_is_stale(self):
        item = self.existing(repos=["repo-a", "repo-b"])
        ops = (RetireRule(candidate=0, id=item.id),
               PatchRule(candidate=0, id=item.id, old=OLD, new="Run tests first.", effect="contradicts"))
        for op in ops:
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, item.id).status, "confirmed")
        confirm = PatchRule(candidate=0, id=item.id, old=OLD, new="Run tests first.", effect="confirms")
        apply.apply_operations(self.ctx, [confirm], [])
        self.assertEqual(got(self.conn, item.id).text, "Run tests first.")

    def test_unshare_removes_the_repository_counts_a_contradiction_and_tombstones(self):
        item = self.existing(repos=["repo-a", "repo-b"])
        [a] = apply.apply_operations(self.ctx, [Unshare(candidate=0, id=item.id)], [])
        self.assertEqual(a.action, "unshared")
        stored = got(self.conn, item.id)
        self.assertEqual((stored.repos, stored.status, stored.contradictions),
                         (["repo-b"], "confirmed", 1))
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [])
        self.assertEqual([t.item_id for t in items.tombstones_for(self.conn, "repo-a")], [item.id])
        [ev] = items.evidence_for(self.conn, item.id)
        self.assertEqual(ev.quote, "quote zero is here, long enough")
        self.assertTrue({"removed", "contradicted", "evidence"} <= set(self.actions(item.id)))

    def test_unshare_of_the_last_repository_is_stale(self):
        only = self.existing()
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [Unshare(candidate=0, id=only.id)], [])
        self.assertEqual(items.tombstones_for(self.conn, "repo-a"), [])
        self.assertEqual(got(self.conn, only.id).contradictions, 0)

    def test_unshare_of_a_user_item_withdraws_it_from_this_repository_alone(self):
        user = self.existing(repos=[], user_scope=True, origin_repo="repo-b")
        [a] = apply.apply_operations(self.ctx, [Unshare(candidate=0, id=user.id)], [])
        self.assertEqual(a.action, "unshared")
        self.assertNotIn(user.id, [i.id for i in items.in_scope(self.conn, "repo-a")])
        self.assertIn(user.id, [i.id for i in items.in_scope(self.conn, "repo-b")])
        self.assertEqual(got(self.conn, user.id).contradictions, 1)


class ReviewFindingsTest(ApplyCase):
    """Evidence quotes, shared items, tombstones, whole-item scans, caps and covered skips."""

    def with_candidates(self, *candidates, **kw):
        self.ctx = dataclasses.replace(self.ctx, candidates=list(candidates), **kw)

    def test_a_quote_is_stored_only_when_it_lies_in_a_cited_typed_line(self):
        secret = "token sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        self.with_candidates(cand("a quote nobody typed in this session"), cand(secret),
                             cand("quote one is here, long enough", type="procedure"),
                             user_lines={0: LINES[0] + " " + secret})
        applied = apply.apply_operations(self.ctx, [self.create(candidate=k, text="Rule %d, because." % k)
                                                    for k in range(3)], [])
        quotes = [items.evidence_for(self.conn, a.item_id)[0].quote for a in applied]
        self.assertEqual(sorted(quotes, key=str), [None, None, "quote one is here, long enough"])

    def test_a_session_changes_a_shared_item_only_from_its_origin(self):
        theirs = self.existing(repos=["repo-a", "repo-b"], origin_repo="repo-b")
        for effect in ("confirms", "contradicts"):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [PatchRule(candidate=0, id=theirs.id, old=OLD,
                                                            new="Run tests first.", effect=effect)], [])
        self.assertEqual(got(self.conn, theirs.id).text, OLD)

    def test_a_user_rule_removed_in_another_repository_is_not_created_again(self):
        gone = self.existing(repos=["repo-b"], origin_repo="repo-b", text="Never commit build output.")
        items.tombstone(self.conn, gone, "repo-b")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [self.create(text=gone.text, about="user")], [])
        here = self.existing(text="Always rebase before merging.")
        items.tombstone(self.conn, here, "repo-a")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [self.create(text=here.text)], [])
        [a] = apply.apply_operations(self.ctx, [self.create(text=gone.text)], [])
        self.assertEqual(got(self.conn, a.item_id).repos, ["repo-a"])

    def skill(self, name, repos, **kw):
        item = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                          repos=repos, requirements=[], origin_repo=repos[0], name=name,
                          description="Use when " + name, body="b", **kw)
        items.put(self.conn, item)
        return item

    def test_a_share_rechecks_tombstones_names_and_the_cap(self):
        removed = self.existing(text="Pin every dependency version.")
        items.tombstone(self.conn, removed, "repo-a")
        same_text = self.existing(repos=["repo-b"], origin_repo="repo-b", text=removed.text)
        self.skill("deploy-flow", ["repo-a"])
        same_name = self.skill("deploy-flow", ["repo-b"])
        other = self.skill("audit-flow", ["repo-b"])
        for target, cap in ((same_text, 30), (same_name, 30), (other, 1)):
            with self.subTest(target=target.id):
                self.with_candidates(cand(), max_skills=cap)
                with self.assertRaises(apply.Stale):
                    apply.apply_operations(self.ctx, [Share(candidate=0, id=target.id)], [])
                self.assertNotIn("repo-a", got(self.conn, target.id).repos)
        self.with_candidates(cand(), max_skills=2)
        apply.apply_operations(self.ctx, [Share(candidate=0, id=other.id)], [])
        self.assertIn("repo-a", got(self.conn, other.id).repos)

    def test_a_skill_create_rechecks_the_cap(self):
        from claudalyst.operations import CreateSkill, TriggerTests
        self.skill("deploy-flow", ["repo-a"])
        op = CreateSkill(candidate=0, name="audit-flow", description="Use when auditing the flow",
                         body="b", about="repo", trigger_tests=TriggerTests())
        self.with_candidates(cand(type="procedure"), max_skills=1)
        with mock.patch.object(apply, "check_skill_content", return_value=None):
            with self.assertRaises(apply.Stale):
                apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(len(items.in_scope(self.conn, "repo-a", kind="skill")), 1)

    def test_the_whole_patched_rule_is_scanned_before_it_is_stored(self):
        rule = self.existing(text="Read the notes under /home/ before editing.")
        op = PatchRule(candidate=0, id=rule.id, old=" before editing.", new="other/notes before editing.",
                       effect="confirms")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, rule.id).text, rule.text)

    def test_a_patch_is_rechecked_against_the_tombstones_of_every_repository_it_lives_in(self):
        rule = self.existing(repos=["repo-a", "repo-b"], text="Use the fast runner for checks.")
        gone = self.existing(repos=["repo-b"], origin_repo="repo-b",
                             text="Use the sample runner for checks.")
        items.tombstone(self.conn, gone, "repo-b")
        op = PatchRule(candidate=0, id=rule.id, old="fast", new="sample", effect="confirms")
        with self.assertRaises(apply.Stale):
            apply.apply_operations(self.ctx, [op], [])
        self.assertEqual(got(self.conn, rule.id).text, rule.text)

    def test_a_patch_is_rechecked_for_form_and_length(self):
        rule = self.existing(text=" ".join(["word"] * 23) + ".")
        for new in ("word word word word word.", "word.\nword."):
            with self.subTest(new=new):
                op = PatchRule(candidate=0, id=rule.id, old="word.", new=new, effect="confirms")
                with self.assertRaises(apply.Stale):
                    apply.apply_operations(self.ctx, [op], [])
                self.assertEqual(got(self.conn, rule.id).text, rule.text)

    def test_retires_and_covered_skips_keep_to_the_candidates_target(self):
        named = self.existing(text="Keep the named rule.")
        other = self.existing(text="Keep the other rule.")
        aimed = Candidate(type="correction", title="t", lesson="l", evidence=[0], why="w",
                          quote="quote zero is here, long enough", target=named.id)
        self.with_candidates(aimed)
        res = apply.apply_operations(self.ctx, [RetireRule(candidate=0, id=other.id)],
                                     [Skip(candidate=0, reason="r", covered_by=other.id)])
        self.assertEqual([a.action for a in res], ["ignored"])
        self.assertEqual((got(self.conn, other.id).status, got(self.conn, other.id).confirmations),
                         ("confirmed", 0))
        res = apply.apply_operations(self.another(), [], [Skip(candidate=0, reason="r",
                                                         covered_by=named.id)])
        self.assertEqual([a.action for a in res], ["confirmed"])

    def test_a_covered_skip_confirms_only_from_a_quote_checked_candidate(self):
        target = self.existing()
        self.with_candidates(cand(type="procedure"), cand(type="shared_skill"), cand())
        skips = [Skip(candidate=k, reason="covered", covered_by=target.id) for k in range(3)]
        apply.apply_operations(self.ctx, [], skips)
        self.assertEqual(got(self.conn, target.id).confirmations, 1)
        self.assertEqual(len(items.evidence_for(self.conn, target.id)), 1)


if __name__ == "__main__":
    unittest.main()
