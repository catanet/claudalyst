import difflib
import json
import os
import sqlite3
import time
import unittest
from typing import Any, Dict
from unittest import mock

from claudalyst import db, items
from claudalyst.items import Evidence, Item
from claudalyst.skillfile import UNCONFIRMED_LINE, parse_skill_md
from tests.helpers import temp_env


def stored(conn, item_id) -> Item:
    item = items.get(conn, item_id)
    assert item is not None, item_id
    return item


def make(kind="rule", repos=None, user_scope=False, **kw) -> Item:
    base = dict(id=items.new_id(kind), kind=kind, status="unconfirmed",
                user_scope=user_scope, repos=list(repos or []), requirements=["tool:x"],
                origin_repo="repo-a")  # type: Dict[str, Any]
    if kind == "rule":
        base.update(text="Run the tests before pushing, to catch breakage early.",
                    why="catches breakage")
    else:
        base.update(name="release-checklist", description="Use when releasing.",
                    body="## Steps\n1. Do it.", files={"notes.md": "hello"})
    base.update(kw)
    return Item(**base)


class ItemsTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def test_a_title_only_change_keeps_the_old_title_in_history(self):
        item = make(title="Check first")
        items.put(self.conn, item)
        version = item.version
        item.title = "Check state"
        items.put(self.conn, item)
        self.assertEqual((items.version_content(self.conn, item.id, version) or {})["title"],
                         "Check first")
        from claudalyst.validate import item_scan_problem
        item.title = str(self.env.home / "private")
        self.assertEqual(item_scan_problem(item, str(self.env.home)), "home-path")

    def test_new_id_shape(self):
        self.assertRegex(items.new_id("rule"), r"^r-[0-9a-f]{12}$")
        self.assertRegex(items.new_id("skill"), r"^s-[0-9a-f]{12}$")

    def test_put_and_get_round_trip(self):
        item = make("skill", repos=["repo-a", "repo-b"], tied_to="other", created=5.0,
                    updated=6.0, last_loaded=7.0, not_shown=True)
        items.put(self.conn, item)
        got = stored(self.conn, item.id)
        self.assertEqual(got, item)
        self.assertIsNone(items.get(self.conn, "r-missing"))

    def test_set_not_shown_is_bookkeeping_only(self):
        hidden, shown = make(), make(not_shown=True)
        for item in (hidden, shown):
            items.put(self.conn, item)
        before = {i.id: (i.revision, i.version) for i in (hidden, shown)}
        changes = len(items.changes_since(self.conn, 0.0))
        items.set_not_shown(self.conn, [hidden.id], [shown.id])
        self.assertTrue(stored(self.conn, hidden.id).not_shown)
        self.assertFalse(stored(self.conn, shown.id).not_shown)
        for item_id, pair in before.items():
            got = stored(self.conn, item_id)
            self.assertEqual((got.revision, got.version), pair)
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), changes)
        items.set_not_shown(self.conn, [], [])

    def test_an_edit_keeps_the_not_shown_flag_a_start_set_meanwhile(self):
        rule = make()
        items.put(self.conn, rule)
        items.set_not_shown(self.conn, [rule.id], [])
        rule.text = "Run the full test suite before pushing, to catch breakage."
        items.put(self.conn, rule)
        self.assertTrue(stored(self.conn, rule.id).not_shown)

    def test_not_shown_is_recorded_per_repository(self):
        rule = make(repos=["repo-a", "repo-b"])
        items.put(self.conn, rule)
        items.set_not_shown(self.conn, [rule.id], [], "repo-a")
        items.set_not_shown(self.conn, [], [rule.id], "repo-b")
        self.assertEqual(items.not_shown_in(self.conn, rule.id), ["repo-a"])
        items.set_not_shown(self.conn, [], [rule.id], "repo-a")
        self.assertEqual(items.not_shown_in(self.conn, rule.id), [])

    def test_review_notices_count_only_what_reaches_the_repository(self):
        theirs = make(repos=["repo-c"], origin_repo="repo-c")
        everywhere = make(repos=[], user_scope=True)
        joined = make(repos=["repo-c"], origin_repo="repo-c")
        for item in (theirs, everywhere, joined):
            items.put(self.conn, item)
        items.add_repo(self.conn, joined.id, "repo-d")
        pending = {r["item_id"] for r in db.review_pending(self.conn, "repo-d")}
        self.assertEqual(pending, {everywhere.id, joined.id})
        self.assertEqual({r["item_id"] for r in db.review_pending(self.conn)},
                         {theirs.id, everywhere.id, joined.id})

    def test_a_repository_that_removed_an_item_gets_no_notice_of_its_later_changes(self):
        shared = make(repos=["repo-c", "repo-d"], origin_repo="repo-c")
        items.put(self.conn, shared)
        items.tombstone(self.conn, shared, "repo-d")
        [row] = db.review_pending(self.conn, "repo-d")
        db.review_mark_set(self.conn, shared.id, row["newest"])
        later = stored(self.conn, shared.id)
        later.text = "Run the tests twice before pushing."
        items.put(self.conn, later)
        self.assertEqual(db.review_pending(self.conn, "repo-d"), [])
        self.assertEqual([r["item_id"] for r in db.review_pending(self.conn, "repo-c")],
                         [shared.id])

    def test_item_defaults_construct(self):
        item = make()
        self.assertEqual(item.files, {})
        self.assertEqual((item.created, item.updated, item.last_evidence), (0.0, 0.0, 0.0))

    def test_update_keeps_previous_version(self):
        item = make()
        first_text = item.text
        items.put(self.conn, item)
        item.text = "Use tabs, not spaces, because the linter requires it."
        items.put(self.conn, item)
        got = stored(self.conn, item.id)
        self.assertEqual(got.version, 2)
        self.assertEqual((items.version_content(self.conn, item.id, 1) or {})["text"], first_text)
        self.assertIsNone(items.version_content(self.conn, item.id, 2))

    def test_update_keeps_counters_and_replaces_repos(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.add_evidence(self.conn, item.id, Evidence("s1", "seg", None, 10.0))
        item.repos = ["repo-b"]
        items.put(self.conn, item)
        got = stored(self.conn, item.id)
        self.assertEqual(got.repos, ["repo-b"])
        self.assertEqual(got.evidence_count, 1)

    def test_put_is_atomic(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        before = stored(self.conn, item.id)
        item.text = "changed"
        self.conn.execute("DROP TABLE changes")  # make the last write of put fail
        with self.assertRaises(sqlite3.OperationalError):
            items.put(self.conn, item)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertIsNone(items.version_content(self.conn, item.id, 1))

    def test_in_scope_never_returns_another_repos_item(self):
        mine = make(repos=["repo-a"])
        other = make(repos=["repo-b"])
        user = make(user_scope=True)
        for it in (mine, other, user):
            items.put(self.conn, it)
        ids = [i.id for i in items.in_scope(self.conn, "repo-a")]
        self.assertIn(mine.id, ids)
        self.assertIn(user.id, ids)
        self.assertNotIn(other.id, ids)
        ids_b = [i.id for i in items.in_scope(self.conn, "repo-b")]
        self.assertEqual(sorted(ids_b), sorted([other.id, user.id]))

    def test_live_lists_every_live_item_of_any_scope(self):
        a = make(repos=["repo-a"])
        b = make("skill", user_scope=True)
        c = make(repos=["repo-b"], status="archived")
        for item in (a, b, c):
            items.put(self.conn, item)
        self.assertEqual({i.id for i in items.live(self.conn)}, {a.id, b.id})
        self.assertEqual([i.id for i in items.live(self.conn, ("archived",))], [c.id])
        self.assertEqual(items.live(self.conn, ()), [])

    def test_carry_activity_moves_times_forward_only_and_leaves_the_counters(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.record_load(self.conn, item.id, 50.0)
        items.add_evidence(self.conn, item.id, Evidence("s", "ref", None, 40.0))
        before = stored(self.conn, item.id)
        items.carry_activity(self.conn, item.id, 80.0, 70.0)
        moved = stored(self.conn, item.id)
        self.assertEqual((moved.last_loaded, moved.last_evidence), (80.0, 70.0))
        self.assertEqual((moved.usage_count, moved.evidence_count, moved.revision),
                         (before.usage_count, before.evidence_count, before.revision))
        items.carry_activity(self.conn, item.id, 10.0, 5.0)
        items.carry_activity(self.conn, item.id, None, 0.0)
        again = stored(self.conn, item.id)
        self.assertEqual((again.last_loaded, again.last_evidence), (80.0, 70.0))
        fresh = make(repos=["repo-a"])
        items.put(self.conn, fresh)
        items.carry_activity(self.conn, fresh.id, 30.0, 0.0)
        self.assertEqual(stored(self.conn, fresh.id).last_loaded, 30.0)

    def test_in_scope_filters_kind_and_status(self):
        rule = make(repos=["repo-a"])
        skill = make("skill", repos=["repo-a"], status="archived")
        items.put(self.conn, rule)
        items.put(self.conn, skill)
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a", kind="skill")], [])
        self.assertEqual(
            [i.id for i in items.in_scope(self.conn, "repo-a", kind="skill",
                                          statuses=("archived",))], [skill.id])
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [rule.id])

    def test_tombstone_and_restore(self):
        item = make(repos=["repo-a"], status="confirmed")
        items.put(self.conn, item)
        items.tombstone(self.conn, item, None)
        self.assertEqual(stored(self.conn, item.id).status, "removed")
        self.assertEqual(items.in_scope(self.conn, "repo-a"), [])
        for variant in (item.text.upper(), "  " + item.text.replace(" ", "   ") + " "):
            self.assertTrue(items.is_tombstoned(self.conn, "rule", variant, "repo-a"))
        self.assertFalse(items.is_tombstoned(self.conn, "skill", item.text, "repo-a"))
        self.assertFalse(items.is_tombstoned(self.conn, "rule", "Something else entirely.",
                                             "repo-a"))
        items.restore(self.conn, item.id, None)
        self.assertEqual(stored(self.conn, item.id).status, "confirmed")
        self.assertFalse(items.is_tombstoned(self.conn, "rule", item.text, "repo-a"))

    def test_near_match_tombstone(self):
        item = make("skill", repos=["repo-a"])
        items.put(self.conn, item)
        items.tombstone(self.conn, item, None)
        self.assertTrue(items.is_tombstoned(self.conn, "skill", "release-checklists", "repo-z"))

    def test_repo_tombstone_keeps_item_elsewhere(self):
        item = make(repos=["repo-a", "repo-b"])
        items.put(self.conn, item)
        items.tombstone(self.conn, item, "repo-b")
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [item.id])
        self.assertEqual(items.in_scope(self.conn, "repo-b"), [])
        self.assertEqual(stored(self.conn, item.id).status, "unconfirmed")
        self.assertTrue(items.is_tombstoned(self.conn, "rule", item.text, "repo-b"))
        self.assertFalse(items.is_tombstoned(self.conn, "rule", item.text, "repo-a"))
        self.assertEqual([t.item_id for t in items.tombstones_for(self.conn, "repo-b")],
                         [item.id])
        self.assertEqual(items.tombstones_for(self.conn, "repo-a"), [])
        items.restore(self.conn, item.id, "repo-b")
        self.assertIn(item.id, [i.id for i in items.in_scope(self.conn, "repo-b")])

    def test_user_scoped_item_tombstoned_in_one_repo_stays_out_there(self):
        item = make(user_scope=True)
        items.put(self.conn, item)
        items.tombstone(self.conn, item, "repo-b")
        self.assertEqual(items.in_scope(self.conn, "repo-b"), [])
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a")], [item.id])
        items.restore(self.conn, item.id, "repo-b")
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-b")], [item.id])

    def test_restore_archived(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.set_status(self.conn, item.id, "archived")
        self.assertEqual(items.in_scope(self.conn, "repo-a"), [])
        items.restore(self.conn, item.id, None)
        self.assertIn(stored(self.conn, item.id).status, items.LIVE)

    def test_nothing_is_deleted(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.add_evidence(self.conn, item.id, Evidence("s1", "seg", "q", 1.0))
        items.tombstone(self.conn, item, None)
        self.assertIsNotNone(stored(self.conn, item.id))
        self.assertEqual(len(items.evidence_for(self.conn, item.id)), 1)

    def test_evidence_and_counts(self):
        item = make()
        items.put(self.conn, item)
        items.add_evidence(self.conn, item.id, Evidence("s1", "seg-1", "quote", 50.0))
        items.add_evidence(self.conn, item.id, Evidence("s2", "seg-2", None, 40.0))
        items.bump(self.conn, item.id, confirmations=2)
        items.bump(self.conn, item.id, contradictions=1)
        items.record_load(self.conn, item.id, 99.0)
        got = stored(self.conn, item.id)
        self.assertEqual(got.evidence_count, 2)
        self.assertEqual(got.last_evidence, 50.0)
        self.assertEqual((got.confirmations, got.contradictions), (2, 1))
        self.assertEqual((got.usage_count, got.last_loaded), (1, 99.0))
        self.assertEqual([e.session_id for e in items.evidence_for(self.conn, item.id)],
                         ["s2", "s1"])

    def test_set_status_rejects_unknown(self):
        item = make()
        items.put(self.conn, item)
        with self.assertRaises(ValueError):
            items.set_status(self.conn, item.id, "bogus")

    def test_skill_files_mirror_and_archive(self):
        skill = make("skill", repos=["repo-a"])
        items.put(self.conn, skill)
        skill = stored(self.conn, skill.id)
        items.mirror_files(self.env.paths, skill)
        md = (self.env.paths.skills / skill.id / "SKILL.md").read_text(encoding="utf-8")
        parsed = parse_skill_md(md)
        assert parsed is not None
        self.assertEqual(parsed.item_id, skill.id)
        self.assertEqual(parsed.name, skill.name)
        self.assertEqual((self.env.paths.skills / skill.id / "notes.md")
                         .read_text(encoding="utf-8"), "hello")
        items.archive_files(self.env.paths, skill)
        archived = self.env.paths.archive / skill.id / str(skill.version)
        self.assertTrue((archived / "SKILL.md").is_file())
        self.assertTrue((archived / "notes.md").is_file())

    def test_rules_have_no_files(self):
        rule = make()
        items.put(self.conn, rule)
        items.mirror_files(self.env.paths, rule)
        items.archive_files(self.env.paths, rule)
        self.assertFalse((self.env.paths.skills / rule.id).exists())
        self.assertFalse((self.env.paths.archive / rule.id).exists())

    def test_changes_newest_first(self):
        item = make()
        items.put(self.conn, item)
        items.record_change(self.conn, item.id, "repo-a", "first", 10.0)
        items.record_change(self.conn, item.id, None, "second", 20.0)
        items.record_change(self.conn, item.id, None, "third", 20.0)
        got = [c for c in items.changes_since(self.conn, 10.0)
               if c.action in ("first", "second", "third")]
        self.assertEqual([c.action for c in got], ["third", "second", "first"])
        self.assertEqual(items.changes_since(self.conn, 1e12), [])

    def test_writes_record_changes(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.tombstone(self.conn, item, "repo-a")
        actions = [c.action for c in items.changes_since(self.conn, 0.0)]
        self.assertIn("created", actions)
        self.assertIn("removed", actions)

    def _other(self):
        other = db.connect(self.env.paths.db)
        self.addCleanup(other.close)
        return other

    def test_stale_put_after_other_writer_conflicts(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        stale = stored(self.conn, item.id)
        items.add_repo(self._other(), item.id, "repo-b")
        before = stored(self.conn, item.id)
        stale.text = "A different rule, for a different reason."
        with self.assertRaises(items.Conflict):
            items.put(self.conn, stale)
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertIn("repo-b", before.repos)

    def test_stale_put_cannot_resurrect_removed_item(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        stale = stored(self.conn, item.id)
        items.tombstone(self._other(), stored(self.conn, item.id), None)
        before = stored(self.conn, item.id)
        with self.assertRaises(items.Conflict):
            items.put(self.conn, stale)
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertEqual(before.status, "removed")
        # even an object at the stored version cannot leave removed through put
        fresh = stored(self.conn, item.id)
        fresh.status = "unconfirmed"
        with self.assertRaises(items.Conflict):
            items.put(self.conn, fresh)
        self.assertEqual(stored(self.conn, item.id).status, "removed")

    def test_failed_put_leaves_object_untouched(self):
        item = make()
        items.put(self.conn, item)
        stale = stored(self.conn, item.id)
        newer = stored(self.conn, item.id)
        newer.stale_flag = True
        items.put(self.conn, newer)
        before = (stale.version, stale.updated)
        with self.assertRaises(items.Conflict):
            items.put(self.conn, stale)
        self.assertEqual((stale.version, stale.updated), before)

    def test_put_rolls_back_between_version_and_update(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        before = stored(self.conn, item.id)
        changes = len(items.changes_since(self.conn, 0.0))
        self.conn.execute("CREATE TRIGGER boom BEFORE UPDATE ON items "
                          "BEGIN SELECT RAISE(ABORT, 'boom'); END")
        item.text = "changed"
        item.repos = ["repo-z"]
        with self.assertRaises(sqlite3.DatabaseError):
            items.put(self.conn, item)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertIsNone(items.version_content(self.conn, item.id, 1))
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), changes)

    def test_put_rejects_bad_kind_and_status(self):
        with self.assertRaises(ValueError):
            items.put(self.conn, make(status="bogus"))
        with self.assertRaises(ValueError):
            items.put(self.conn, make(kind="rule", status="removed"))
        bad = make()
        bad.kind = "note"
        with self.assertRaises(ValueError):
            items.put(self.conn, bad)
        with self.assertRaises(ValueError):
            items.new_id("note")

    def test_set_status_guards(self):
        item = make()
        items.put(self.conn, item)
        with self.assertRaises(ValueError):
            items.set_status(self.conn, item.id, "removed")
        with self.assertRaises(ValueError):
            items.set_status(self.conn, item.id, "bogus")
        self.assertEqual(stored(self.conn, item.id).status, "unconfirmed")
        count = len(items.changes_since(self.conn, 0.0))
        with self.assertRaises(KeyError):
            items.set_status(self.conn, "r-missing", "confirmed")
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), count)
        items.tombstone(self.conn, item, None)
        with self.assertRaises(items.Conflict):
            items.set_status(self.conn, item.id, "confirmed")
        self.assertEqual(stored(self.conn, item.id).status, "removed")

    def test_set_status_uses_one_time(self):
        item = make()
        items.put(self.conn, item)
        items.set_status(self.conn, item.id, "confirmed")
        change = [c for c in items.changes_since(self.conn, 0.0)
                  if c.action == "status:confirmed"][0]
        self.assertEqual(stored(self.conn, item.id).updated, change.at)

    def test_unknown_item_id_raises_and_writes_nothing(self):
        before = items.changes_since(self.conn, 0.0)
        calls = (lambda: items.bump(self.conn, "r-x", confirmations=1),
                 lambda: items.record_load(self.conn, "r-x", 1.0),
                 lambda: items.remove_repo(self.conn, "r-x", "repo-a"),
                 lambda: items.add_repo(self.conn, "r-x", "repo-a"),
                 lambda: items.add_evidence(self.conn, "r-x", Evidence("s", "g", None, 1.0)))
        for call in calls:
            with self.assertRaises(KeyError):
                call()
        self.assertEqual(items.changes_since(self.conn, 0.0), before)

    def test_double_repo_tombstone_then_one_restore(self):
        item = make(repos=["repo-a", "repo-b"], status="confirmed")
        items.put(self.conn, item)
        items.tombstone(self.conn, item, "repo-b")
        count = len(items.changes_since(self.conn, 0.0))
        items.tombstone(self.conn, item, "repo-b")
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), count)
        items.restore(self.conn, item.id, "repo-b")
        self.assertIn(item.id, [i.id for i in items.in_scope(self.conn, "repo-b")])
        self.assertFalse(items.is_tombstoned(self.conn, "rule", item.text, "repo-b"))
        self.assertEqual(items.tombstones_for(self.conn, "repo-b"), [])

    def test_double_global_tombstone_then_one_restore(self):
        item = make(repos=["repo-a"], status="confirmed")
        items.put(self.conn, item)
        items.tombstone(self.conn, item, None)
        items.tombstone(self.conn, item, None)
        items.restore(self.conn, item.id, None)
        self.assertEqual(stored(self.conn, item.id).status, "confirmed")
        self.assertIn(item.id, [i.id for i in items.in_scope(self.conn, "repo-a")])
        self.assertFalse(items.is_tombstoned(self.conn, "rule", item.text, "repo-a"))

    def test_rule_tombstone_is_exact_after_normalization(self):
        def tomb(text):
            rule = make(repos=["repo-a"], text=text)
            items.put(self.conn, rule)
            items.tombstone(self.conn, rule, None)
        tomb("Use pnpm, not npm.")
        tomb("Use tabs for indentation.")
        self.assertFalse(items.is_tombstoned(self.conn, "rule", "Use npm, not pnpm.", "repo-a"))
        self.assertFalse(items.is_tombstoned(
            self.conn, "rule", "Use spaces for indentation.", "repo-a"))
        self.assertTrue(items.is_tombstoned(
            self.conn, "rule", "  USE   pnpm,  not npm  ", "repo-a"))

    def test_skill_names_match_fuzzily_but_not_different_names(self):
        skill = make("skill", repos=["repo-a"], name="run-tests")
        items.put(self.conn, skill)
        items.tombstone(self.conn, skill, None)
        self.assertTrue(items.is_tombstoned(self.conn, "skill", "run-test", "repo-a"))
        self.assertFalse(items.is_tombstoned(self.conn, "skill", "run-lints", "repo-a"))

    def test_a_long_key_costs_no_full_similarity_scan_against_short_keys(self):
        with db.transaction(self.conn):
            for n in range(20):
                self.conn.execute(
                    "INSERT INTO tombstones (item_id, kind, key, repo_id, created) "
                    "VALUES (?, ?, ?, NULL, 0)", ("s-%d" % n, "skill", "skill-name-%d x" % n))
        with mock.patch.object(difflib.SequenceMatcher, "ratio") as ratio:
            self.assertFalse(items.is_tombstoned(self.conn, "skill", "q" * 20000, "repo-a"))
            self.assertFalse(items.is_tombstoned(self.conn, "rule", "q" * 20000, "repo-a"))
        ratio.assert_not_called()

    def test_membership_and_status_changes_leave_version_alone(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        stale = stored(self.conn, item.id)
        for repo in ("repo-b", "repo-c", "repo-d"):
            items.add_repo(self.conn, item.id, repo)
        items.set_status(self.conn, item.id, "confirmed")
        items.remove_repo(self.conn, item.id, "repo-b")
        got = stored(self.conn, item.id)
        self.assertEqual(got.version, 1)
        self.assertIsNone(items.version_content(self.conn, item.id, 1))
        self.assertGreater(got.revision, stale.revision)
        with self.assertRaises(items.Conflict):
            items.put(self.conn, stale)
        # counters do not move the revision
        items.bump(self.conn, item.id, confirmations=1)
        items.record_load(self.conn, item.id, 5.0)
        items.add_evidence(self.conn, item.id, Evidence("s", "g", None, 1.0))
        self.assertEqual(stored(self.conn, item.id).revision, got.revision)

    def test_put_moves_version_only_for_content_changes(self):
        item = make()
        items.put(self.conn, item)
        item.status = "confirmed"
        items.put(self.conn, item)
        self.assertEqual(item.version, 1)
        self.assertEqual(item.revision, 2)
        self.assertIsNone(items.version_content(self.conn, item.id, 1))
        item.why = "another reason"
        items.put(self.conn, item)
        self.assertEqual(item.version, 2)
        self.assertEqual((items.version_content(self.conn, item.id, 1) or {})["status"], "confirmed")

    def test_put_refreshes_the_object(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        items.add_evidence(self.conn, item.id, Evidence("s", "g", None, 7.0))
        before = stored(self.conn, item.id)
        item.text = "New wording, for a reason."
        items.put(self.conn, item)
        self.assertEqual(item.evidence_count, 1)
        self.assertEqual(item, stored(self.conn, item.id))
        self.assertNotEqual(item.revision, before.revision)

    def test_tombstone_does_not_rearm_a_stale_object(self):
        item = make(repos=["repo-a", "repo-b"])
        items.put(self.conn, item)
        stale = stored(self.conn, item.id)
        items.add_repo(self._other(), item.id, "repo-c")
        before = (stale.status, list(stale.repos), stale.version, stale.revision)
        items.tombstone(self.conn, stale, "repo-b")
        self.assertEqual((stale.status, list(stale.repos), stale.version, stale.revision),
                         before)
        stale.text = "Edited from a stale read, for no good reason."
        with self.assertRaises(items.Conflict):
            items.put(self.conn, stale)
        self.assertIn("repo-c", stored(self.conn, item.id).repos)
        gone = make()
        items.put(self.conn, gone)
        items.tombstone(self.conn, gone, None)
        self.assertEqual(gone.status, "unconfirmed")

    def test_add_repo_and_put_refuse_a_tombstoned_repo(self):
        item = make(repos=["repo-a", "repo-b"])
        items.put(self.conn, item)
        items.tombstone(self.conn, item, "repo-b")
        with self.assertRaises(items.Conflict):
            items.add_repo(self.conn, item.id, "repo-b")
        fresh = stored(self.conn, item.id)
        fresh.repos = ["repo-a", "repo-b"]
        with self.assertRaises(items.Conflict):
            items.put(self.conn, fresh)
        self.assertEqual(stored(self.conn, item.id).repos, ["repo-a"])

    def test_restore_returns_exactly_the_prior_membership(self):
        member = make(repos=["repo-a", "repo-b"])
        scoped = make(user_scope=True, repos=["repo-a"])
        for it in (member, scoped):
            items.put(self.conn, it)
            items.tombstone(self.conn, it, "repo-b")
            items.restore(self.conn, it.id, "repo-b")
        self.assertEqual(stored(self.conn, member.id).repos, ["repo-a", "repo-b"])
        self.assertEqual(stored(self.conn, scoped.id).repos, ["repo-a"])

    def test_empty_normalized_keys_match_nothing(self):
        for text in ("\U0001F600", "...", "?!"):
            rule = make(text=text)
            items.put(self.conn, rule)
            items.tombstone(self.conn, rule, None)
        for key in ("...", "", "\U0001F601", "  "):
            self.assertFalse(items.is_tombstoned(self.conn, "rule", key, "repo-a"))

    def test_normalization_keeps_hyphenated_words_apart(self):
        rule = make(text="Use foo-bar.")
        items.put(self.conn, rule)
        items.tombstone(self.conn, rule, None)
        self.assertFalse(items.is_tombstoned(self.conn, "rule", "use foobar", "repo-a"))
        self.assertTrue(items.is_tombstoned(self.conn, "rule", "USE foo-bar", "repo-a"))

    def test_a_rule_tombstone_keeps_its_symbols(self):
        rule = make(text="Retry when n <= 3.")
        items.put(self.conn, rule)
        items.tombstone(self.conn, rule, None)
        self.assertFalse(items.is_tombstoned(self.conn, "rule", "Retry when n >= 3.", "repo-a"))
        self.assertTrue(items.is_tombstoned(self.conn, "rule", "retry when  n <= 3", "repo-a"))

    def test_composed_and_decomposed_spellings_match(self):
        rule = make(text="Keep the caf\u00e9 menu.")
        items.put(self.conn, rule)
        items.tombstone(self.conn, rule, None)
        self.assertTrue(items.is_tombstoned(
            self.conn, "rule", "keep the cafe\u0301 menu", "repo-a"))

    def test_set_status_to_current_status_writes_nothing(self):
        item = make()
        items.put(self.conn, item)
        before = stored(self.conn, item.id)
        count = len(items.changes_since(self.conn, 0.0))
        items.set_status(self.conn, item.id, "unconfirmed")
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), count)

    def test_put_rejects_kind_change(self):
        item = make()
        items.put(self.conn, item)
        item.kind = "skill"
        with self.assertRaises(ValueError):
            items.put(self.conn, item)
        self.assertEqual(stored(self.conn, item.id).kind, "rule")

    def test_put_membership_change_is_recorded(self):
        item = make(repos=["repo-a", "repo-c"])
        items.put(self.conn, item)
        item.repos = ["repo-a"]
        items.put(self.conn, item)
        item.repos = ["repo-a", "repo-d"]
        items.put(self.conn, item)
        changes = items.changes_since(self.conn, 0.0)
        self.assertIn(("repo-c", "repo-removed"), [(c.repo_id, c.action) for c in changes])
        self.assertIn(("repo-d", "repo-added"), [(c.repo_id, c.action) for c in changes])

    def test_blind_item_conflicts_on_update(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        blind = make(repos=["repo-a"], id=item.id)
        with self.assertRaises(items.Conflict):
            items.put(self.conn, blind)
        self.assertEqual(stored(self.conn, item.id).revision, 1)

    def test_put_without_changes_writes_nothing(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        before = stored(self.conn, item.id)
        count = len(items.changes_since(self.conn, 0.0))
        items.put(self.conn, item)
        self.assertEqual(stored(self.conn, item.id), before)
        self.assertEqual(len(items.changes_since(self.conn, 0.0)), count)
        self.assertEqual(item, before)

    def test_combining_marks_keep_keys_apart(self):
        first = make(text="Use \u0915\u093f here.")
        second = make(text="Use \u0915\u0940 here.")
        items.put(self.conn, first)
        items.put(self.conn, second)
        items.tombstone(self.conn, first, None)
        self.assertTrue(items.is_tombstoned(self.conn, "rule", first.text, "repo-a"))
        self.assertFalse(items.is_tombstoned(self.conn, "rule", second.text, "repo-a"))

    def test_version_row_created_is_when_content_was_written(self):
        item = make(created=100.0, updated=100.0)
        items.put(self.conn, item)
        items.set_status(self.conn, item.id, "confirmed")  # moves updated, not content
        item = stored(self.conn, item.id)
        item.text = "Second wording, for a reason."
        items.put(self.conn, item)
        item.text = "Third wording, for a reason."
        items.put(self.conn, item)
        rows = {r["version"]: r["created"] for r in self.conn.execute(
            "SELECT version, created FROM versions WHERE item_id = ?", (item.id,))}
        self.assertEqual(rows[1], 100.0)
        self.assertGreaterEqual(rows[2], rows[1])
        self.assertLessEqual(rows[2], time.time())
        second_written = json.loads(self.conn.execute(
            "SELECT content FROM versions WHERE item_id = ? AND version = 1",
            (item.id,)).fetchone()["content"])["superseded_at"]
        self.assertEqual(rows[2], second_written)


    def test_items_elsewhere_offers_qualifying_items_most_used_first(self):
        def add(name, kind="skill", repos=("repo-b",), requirements=("tool:x",), usage=0,
                status="confirmed", **kw):
            extra = dict(name=name) if kind == "skill" else {}
            extra.update(kw)
            item = make(kind, repos=list(repos), requirements=list(requirements),
                        status=status, usage_count=usage, **extra)
            items.put(self.conn, item)
            return item
        low, high = add("low-use", usage=1), add("high-use", usage=5)
        rule = add("", kind="rule", usage=3)
        add("needs-more", requirements=("tool:x", "tool:y"))
        add("already-here", repos=("repo-a", "repo-b"))
        add("everywhere", repos=(), user_scope=True)
        add("tied", kind="rule", tied_to="high-use")
        add("no-repository", repos=())
        gone = add("tombstoned-here")
        items.tombstone(self.conn, gone, "repo-a")
        add("archived", status="archived")
        offered = items.items_elsewhere(self.conn, "repo-a", ["tool:x"], 10)
        self.assertEqual([i.id for i in offered], [high.id, rule.id, low.id])
        self.assertEqual([i.id for i in items.items_elsewhere(self.conn, "repo-a", ["tool:x"], 1)],
                         [high.id])

    def test_a_rule_that_requires_nothing_is_never_offered_elsewhere(self):
        bare = make("rule", repos=["repo-b"], requirements=[])
        skill = make("skill", repos=["repo-b"], requirements=[])
        for item in (bare, skill):
            items.put(self.conn, item)
        offered = [i.id for i in items.items_elsewhere(self.conn, "repo-a", ["tool:x"], 10)]
        self.assertEqual(offered, [skill.id])

    def test_items_elsewhere_breaks_usage_ties_by_evidence_then_id(self):
        few = make("skill", repos=["repo-b"], name="few", evidence_count=1)
        many = make("rule", repos=["repo-b"], evidence_count=3)
        for item in (few, many):
            items.put(self.conn, item)
        offered = items.items_elsewhere(self.conn, "repo-a", ["tool:x"], 10)
        self.assertEqual([i.id for i in offered], [many.id, few.id])

    def test_segment_applied_follows_evidence(self):
        item = make(repos=["repo-a"])
        items.put(self.conn, item)
        self.assertFalse(items.segment_applied(self.conn, "seg-1"))
        items.add_evidence(self.conn, item.id, Evidence("s", "seg-1", None, 1.0))
        self.assertTrue(items.segment_applied(self.conn, "seg-1"))
        self.assertFalse(items.segment_applied(self.conn, "seg-2"))


class FileWorkTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def published(self, **kw) -> Item:
        skill = make("skill", repos=["repo-a"], **kw)
        items.put(self.conn, skill)
        items.queue_files(self.conn, skill)
        items.do_files(self.conn, self.env.paths)
        return stored(self.conn, skill.id)

    def work(self):
        return [tuple(r) for r in self.conn.execute("SELECT item_id, kind FROM file_work")]

    def test_a_publication_holds_every_writer_off_until_its_work_is_cleared(self):
        skill = make("skill", repos=["repo-a"])
        items.put(self.conn, skill)
        items.queue_files(self.conn, skill)
        other = self.env.conn(busy_timeout=0.0)
        self.addCleanup(other.close)
        seen = []
        real = items.write_skill_folder

        def spy(*args):
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                seen.append("held" if db.is_busy(exc) else repr(exc))
            else:
                other.execute("ROLLBACK")
                seen.append("free")
            real(*args)

        with mock.patch.object(items, "write_skill_folder", spy):
            items.do_files(self.conn, self.env.paths)
        self.assertEqual(seen, ["held"])
        self.assertEqual(self.work(), [])

    def republish(self, skill: Item) -> None:
        items.put(self.conn, skill)
        items.queue_files(self.conn, skill)
        items.do_files(self.conn, self.env.paths)

    def test_the_store_copy_keeps_only_what_the_item_lists(self):
        skill = self.published(files={"notes.md": "hello", "docs/old.md": "old", "keep.md": "k"})
        folder = self.env.paths.skills / skill.id
        (folder / "residue.tmp").write_text("not listed", encoding="utf-8")
        skill.files = {"keep.md": "k"}
        self.republish(skill)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["SKILL.md", "keep.md"])
        self.assertEqual(self.work(), [])

    def test_a_dropped_file_in_the_way_of_a_new_folder_is_replaced(self):
        skill = self.published(files={"notes": "n"})
        skill.files = {"notes/guide.md": "g"}
        self.republish(skill)
        folder = self.env.paths.skills / skill.id
        self.assertEqual((folder / "notes" / "guide.md").read_text(encoding="utf-8"), "g")
        self.assertEqual(self.work(), [])

    def test_replayed_work_clears_residue_a_refresh_left(self):
        skill = self.published()
        folder = self.env.paths.skills / skill.id
        (folder / ".notes.md.partial").write_text("half", encoding="utf-8")
        items.queue_files(self.conn, skill)  # a refresh interrupted after queuing its repair
        items.do_files(self.conn, self.env.paths)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["SKILL.md", "notes.md"])
        self.assertTrue(items.mirror_current(self.env.paths, skill))
        self.assertEqual(self.work(), [])

    def test_text_with_carriage_returns_is_published_as_it_is(self):
        skill = self.published(files={"a.md": "one\r\ntwo\r\n"})
        self.assertTrue(items.mirror_current(self.env.paths, skill))
        self.assertEqual(self.work(), [])

    def test_work_whose_copy_does_not_match_afterwards_stays_recorded(self):
        skill = self.published()
        skill.body = "## Steps\n1. Do it again."
        items.put(self.conn, skill)
        items.queue_files(self.conn, skill)
        with mock.patch.object(items, "write_skill_folder"), self.assertRaises(OSError):
            items.do_files(self.conn, self.env.paths)
        self.assertEqual(self.work(), [(skill.id, "mirror")])

    def test_one_failed_copy_does_not_stop_the_others(self):
        first, second = sorted((make("skill", repos=["repo-a"]) for _ in range(2)),
                               key=lambda i: i.id)
        for skill in (first, second):
            items.put(self.conn, skill)
            items.queue_files(self.conn, skill)
        self.env.paths.skills.mkdir(parents=True, exist_ok=True)
        (self.env.paths.skills / first.id).write_text("in the way", encoding="utf-8")
        with self.assertRaises(OSError):
            items.do_files(self.conn, self.env.paths)
        self.assertTrue(items.mirror_current(self.env.paths, second))
        self.assertEqual(self.work(), [(first.id, "mirror")])

    def test_a_status_change_queues_the_store_copy(self):
        skill = self.published()
        md = self.env.paths.skills / skill.id / "SKILL.md"
        self.assertIn(UNCONFIRMED_LINE, md.read_text(encoding="utf-8"))
        items.set_status(self.conn, skill.id, "confirmed")
        self.assertEqual(self.work(), [(skill.id, "mirror")])
        items.do_files(self.conn, self.env.paths)
        self.assertNotIn(UNCONFIRMED_LINE, md.read_text(encoding="utf-8"))
        self.assertEqual(self.work(), [])

    def test_an_unreadable_folder_in_the_store_copy_keeps_the_work(self):
        skill = self.published()
        extra = self.env.paths.skills / skill.id / "extra"
        extra.mkdir()
        (extra / "partial").write_text("half", encoding="utf-8")
        real = os.scandir

        def refuse(path=".", *args, **kwargs):
            if os.path.basename(str(path)) == "extra":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *args, **kwargs)

        items.queue_files(self.conn, skill)
        with mock.patch.object(items.os, "scandir", refuse):
            with self.assertRaises(OSError):
                items.do_files(self.conn, self.env.paths)
        self.assertEqual(self.work(), [(skill.id, "mirror")])

    def test_file_work_is_never_done_inside_an_open_transaction(self):
        with db.transaction(self.conn):
            with self.assertRaises(RuntimeError):
                items.do_files(self.conn, self.env.paths)


if __name__ == "__main__":
    unittest.main()
