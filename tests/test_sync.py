"""Tests for delivering learned skills: materializing, ownership, names, links, swaps, failures and
retries."""

import errno
import json
import os
import unittest
from unittest import mock

from claudalyst import db, deliver, items, safedir, sync
from claudalyst.config import Config
from claudalyst.skillfile import render_skill_md
from tests.sync_support import PREFIX, SyncCase, needs_fd, sha, snapshot


class MaterializeTest(SyncCase):
    def test_writes_desired_set_with_ids(self):
        mine = self.skill("mine")
        shared = self.skill("shared", repos=[], user_scope=True)
        report = self.run_sync()
        self.assertEqual(self.read_id("mine"), mine.id)
        self.assertEqual(self.read_id("shared"), shared.id)
        self.assertEqual((self.folder("mine") / "notes.md").read_text(encoding="utf-8"),
                         "notes for mine")
        self.assertCountEqual(report.written, [PREFIX + "mine", PREFIX + "shared"])
        self.assertEqual(report.conflicts, [])
        self.assertFalse(report.fallback or report.busy)

    def test_extra_files_in_subfolders_are_written(self):
        self.skill("deep", files={"scripts/run.sh": "echo hi"})
        self.run_sync()
        self.assertEqual((self.folder("deep") / "scripts" / "run.sh").read_text(encoding="utf-8"),
                         "echo hi")

    def test_rows_record_what_was_written_with_a_hash_per_file(self):
        item = self.skill("rec", files={"a.md": "a", "scripts/b.sh": "b"})
        self.run_sync()
        [row] = self.rows()
        skill_md = (self.folder("rec") / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(row[:5], (self.repo.id, item.id, PREFIX + "rec", sha(skill_md),
                                   item.version))
        self.assertEqual(json.loads(row[5]),
                         {"SKILL.md": sha(skill_md), "a.md": sha("a"), "scripts/b.sh": sha("b")})
        self.assertEqual(self.states(), [(PREFIX + "rec", "done")])

    def test_second_sync_rewrites_nothing(self):
        self.skill("same")
        self.run_sync()
        target = self.folder("same") / "SKILL.md"
        before = os.stat(str(target)).st_mtime_ns
        report = self.run_sync()
        self.assertEqual(report.written, [])
        self.assertEqual(os.stat(str(target)).st_mtime_ns, before)
        self.assertEqual(len(self.rows()), 1)

    def test_changed_skill_is_rewritten_and_dropped_files_removed(self):
        item = self.skill("evolve", files={"old.md": "old", "keep.md": "keep"})
        self.run_sync()
        item.body = "## Steps\n1. New."
        item.files = {"keep.md": "keep"}
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertIn(PREFIX + "evolve", report.written)
        self.assertIn("New.", (self.folder("evolve") / "SKILL.md").read_text(encoding="utf-8"))
        self.assertFalse((self.folder("evolve") / "old.md").exists())
        self.assertTrue((self.folder("evolve") / "keep.md").exists())
        self.assertEqual(self.rows()[0][4], 2)
        self.assertEqual(sorted(json.loads(self.rows()[0][5])), ["SKILL.md", "keep.md"])
        self.assertEqual(self.states(), [(PREFIX + "evolve", "done")])

    def test_a_dropped_file_in_the_way_of_a_new_folder_is_replaced(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                name = "y" if interrupted else "x"
                item = self.skill(name, files={"notes": "n"})
                self.run_sync()
                item.files = {"notes/guide.md": "g"}
                items.put(self.conn, item)
                if interrupted:
                    with self.failing("write", when=lambda leaf: leaf == "guide.md"):
                        self.assertEqual(self.run_sync().kinds(PREFIX + name), [sync.IO_ERROR])
                report = self.run_sync()
                self.assertEqual((report.written, report.conflicts), ([PREFIX + name], []))
                guide = self.folder(name) / "notes" / "guide.md"
                self.assertEqual(guide.read_text(encoding="utf-8"), "g")
                [row] = [r for r in self.rows() if r[1] == item.id]
                self.assertEqual(sorted(json.loads(row[5])), ["SKILL.md", "notes/guide.md"])

    def test_a_dropped_folder_in_the_way_of_a_new_file_is_replaced(self):
        # interrupted before the new file is written, or while its emptied folders are removed
        for name, interrupted in (("x", None), ("y", "write"), ("z", "rmdir")):
            with self.subTest(interrupted=interrupted):
                item = self.skill(name, files={"notes/deep/guide.md": "g", "notes/a.md": "a"})
                self.run_sync()
                item.files = {"notes": "n"}
                items.put(self.conn, item)
                if interrupted is not None:
                    with self.failing(interrupted, when=lambda leaf: leaf == "notes"):
                        self.assertEqual(self.run_sync().kinds(PREFIX + name), [sync.IO_ERROR])
                report = self.run_sync()
                self.assertEqual((report.written, report.conflicts), ([PREFIX + name], []))
                self.assertEqual((self.folder(name) / "notes").read_text(encoding="utf-8"), "n")
                [row] = [r for r in self.rows() if r[1] == item.id]
                self.assertEqual(sorted(json.loads(row[5])), ["SKILL.md", "notes"])

    def test_a_folder_emptied_by_an_interrupted_update_is_removed_by_the_next_run(self):
        item = self.skill("x", files={"notes/a.md": "a"})
        self.run_sync()
        item.files = {}
        items.put(self.conn, item)
        failing = OSError(errno.EIO, "injected")
        with mock.patch.object(sync, "prune_dirs", side_effect=failing):  # after a.md went
            self.assertEqual(self.run_sync().kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.run_sync()
        self.assertFalse((self.folder("x") / "notes").exists())
        item = items.get(self.conn, item.id)
        assert item is not None
        item.files = {"notes": "n"}  # a file where the emptied folder was
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([PREFIX + "x"], []))

    def test_a_user_file_in_a_dropped_folder_in_the_way_of_a_new_file_stays(self):
        item = self.skill("x", files={"notes/guide.md": "g"})
        self.run_sync()
        mine = self.folder("x") / "notes" / "mine.txt"
        mine.write_text("mine", encoding="utf-8")
        item.files = {"notes": "n"}
        items.put(self.conn, item)
        for _ in range(2):
            self.assertEqual(self.run_sync().kinds(PREFIX + "x"), [sync.FOREIGN_FILE])
            self.assertEqual(mine.read_text(encoding="utf-8"), "mine")

    def test_an_empty_folder_the_user_made_where_a_new_file_goes_stays(self):
        # with no recorded file there, or beside a recorded one
        for name, before in (("x", {}), ("y", {"notes/guide.md": "g"})):
            with self.subTest(before=before):
                item = self.skill(name, files=before)
                self.run_sync()
                mine = self.folder(name) / "notes" / "keep" / "reports"
                mine.mkdir(parents=True)
                item.files = {"notes": "n"}
                items.put(self.conn, item)
                self.assertEqual(self.run_sync().kinds(PREFIX + name), [sync.FOREIGN_FILE])
                self.assertTrue(mine.is_dir())

    def test_a_changed_file_in_a_dropped_folder_in_the_way_of_a_new_file_stays(self):
        item = self.skill("x", files={"notes/guide.md": "g"})
        self.run_sync()
        guide = self.folder("x") / "notes" / "guide.md"
        guide.write_text("mine", encoding="utf-8")
        item.files = {"notes": "n"}
        items.put(self.conn, item)
        self.assertNotIn(PREFIX + "x", self.run_sync().written)
        self.assertEqual(guide.read_text(encoding="utf-8"), "mine")

    def test_a_changed_file_in_the_way_of_a_new_folder_stays(self):
        item = self.skill("x", files={"notes": "n"})
        self.run_sync()
        (self.folder("x") / "notes").write_text("mine", encoding="utf-8")
        item.files = {"notes/guide.md": "g"}
        items.put(self.conn, item)
        # the fixture's body lacks the skill sections, so the edit is rejected and the folder
        # left alone
        self.assertEqual(self.run_sync().kinds(PREFIX + "x"), [sync.EDIT_REJECTED])
        self.assertEqual((self.folder("x") / "notes").read_text(encoding="utf-8"), "mine")

    def test_scope_status_and_environment_decide_the_set(self):
        self.skill("elsewhere", repos=["other-repo"])
        self.skill("archived", status="archived")
        self.skill("windows", requirements=["os:win32"])
        gone = self.skill("tombstoned")
        found = items.get(self.conn, gone.id)
        assert found is not None
        items.tombstone(self.conn, found, self.repo.id)
        self.skill("here")
        report = self.run_sync(env_tag="os:linux")
        self.assertEqual(report.written, [PREFIX + "here"])
        self.assertEqual(sorted(p.name for p in self.skills.iterdir()), [PREFIX + "here"])
        self.run_sync(env_tag="os:win32")
        self.assertTrue(self.folder("windows").is_dir())

    def test_an_unowned_empty_folder_is_a_collision(self):
        self.skill("x")
        self.folder("x").mkdir(parents=True)
        report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.NO_ID])
        self.assertEqual((report.written, os.listdir(str(self.folder("x")))), ([], []))
        self.assertEqual(self.all_rows(), [])

    def test_duplicate_names_the_lowest_id_wins(self):
        first = self.skill("dup")
        second = self.skill("dup")
        report = self.run_sync()
        winner = min(first.id, second.id)
        self.assertEqual(report.written, [PREFIX + "dup"])
        self.assertEqual(self.read_id("dup"), winner)
        self.assertEqual(report.kinds(PREFIX + "dup"), [sync.INVALID_NAME])

    def test_no_temporary_files_remain(self):
        self.skill("clean")
        self.run_sync()
        self.assertEqual([p for p in self.skills.rglob("*")
                          if p.name.endswith(".tmp") or p.name.startswith(".")], [])

    def test_rows_follow_the_folders(self):
        a = self.skill("a")
        b = self.skill("b")
        self.run_sync()
        self.assertCountEqual(self.row_ids(), [a.id, b.id])
        self.archive(a)
        self.run_sync()
        self.assertEqual(self.row_ids(), [b.id])

    def test_other_repositories_rows_are_kept(self):
        self.conn.execute("INSERT INTO materialized (repo_id, checkout, checkout_root, item_id, "
                          "folder, hash, version, state) VALUES ('other-repo', 'c', '/x', "
                          "'skill-o', 'learned-o', 'h', 1, 'done')")
        self.conn.commit()
        self.skill("mine")
        self.run_sync()
        self.assertIn("skill-o", self.row_ids())

    def test_a_reused_name_replaces_the_old_skill_in_the_same_run(self):
        old = self.skill("foo")
        self.run_sync()
        self.archive(old)
        new = self.skill("foo")
        report = self.run_sync()
        self.assertEqual(self.read_id("foo"), new.id)
        self.assertEqual(report.conflicts, [])
        self.assertEqual(self.row_ids(), [new.id])
        self.assertEqual(report.written, [PREFIX + "foo"])

    def test_renamed_skill_moves_and_a_failed_removal_keeps_the_old_row(self):
        item = self.skill("before")
        self.run_sync()
        item.name = "after"
        items.put(self.conn, item)
        with self.failing("unlink"):
            report = self.run_sync()
        self.assertEqual(self.read_id("after"), item.id)
        self.assertEqual(report.kinds(PREFIX + "before"), [sync.IO_ERROR])
        self.assertIn((PREFIX + "before", "removing"), self.states())
        self.assertEqual(self.run_sync().removed, [PREFIX + "before"])
        self.assertFalse(self.folder("before").exists())
        self.assertEqual(self.states(), [(PREFIX + "after", "done")])


class OwnershipTest(SyncCase):
    def test_archived_skill_folder_is_removed_and_other_folders_stay(self):
        gone = self.skill("old")
        self.skill("kept")
        self.run_sync()
        (self.skills / (PREFIX + "mine")).mkdir()
        (self.skills / (PREFIX + "mine") / "SKILL.md").write_text("no id here\n", encoding="utf-8")
        (self.skills / "other").mkdir()
        (self.skills / "other" / "SKILL.md").write_bytes(b"---\nname: other\n---\nbody\n")
        keep = {k: v for k, v in snapshot(self.skills).items()
                if k.startswith((PREFIX + "mine", "other"))}
        self.archive(gone)
        report = self.run_sync()
        self.assertEqual(report.removed, [PREFIX + "old"])
        self.assertFalse(self.folder("old").exists())
        self.assertTrue(self.folder("kept").is_dir())
        self.assertEqual(keep, {k: v for k, v in snapshot(self.skills).items()
                                if k.startswith((PREFIX + "mine", "other"))})
        self.assertNotIn(gone.id, self.row_ids())

    def test_folder_without_id_is_never_overwritten(self):
        item = self.skill("x")
        self.folder("x").mkdir(parents=True)
        (self.folder("x") / "SKILL.md").write_bytes(b"---\nname: x\n---\nmy own text\n")
        before = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.skills))
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.NO_ID])
        self.assertEqual(report.written, [])
        self.assertNotIn(item.id, self.row_ids())

    def test_unknown_id_is_never_removed(self):
        self.commit_folder("shipped", "skill-never-seen", {"extra.md": "theirs"})
        before = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.skills))
        self.assertEqual(report.removed, [])
        self.assertEqual(report.kinds(PREFIX + "shipped"), [sync.FOREIGN_ID])

    def test_forged_real_id_without_a_row_is_never_removed_or_overwritten(self):
        real = self.skill("real", status="archived")
        self.commit_folder("forged", real.id, {"notes.md": "theirs"})
        live = self.skill("live")
        self.commit_folder("live", live.id, {"notes.md": "theirs"})
        before = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.skills))
        self.assertEqual(report.kinds(PREFIX + "forged"), [sync.FOREIGN_ID])
        self.assertEqual(report.kinds(PREFIX + "live"), [sync.FOREIGN_ID])
        self.assertEqual(self.all_rows(), [])

    def test_mismatched_id_is_a_conflict_and_the_row_is_dropped(self):
        item = self.skill("x")
        self.run_sync()
        (self.folder("x") / "SKILL.md").write_text(
            render_skill_md("x", "d", "b", "skill-someone-else", 1, False), encoding="utf-8")
        before = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.skills))
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_ID])
        self.assertNotIn(item.id, self.row_ids())

    def test_a_folder_that_is_not_the_one_written_is_never_recorded_as_kept(self):
        item = self.skill("x")
        self.run_sync()
        written = self.folder("x")
        written.rename(self.skills / "aside")
        written.mkdir()  # another folder at its path, carrying someone else's id
        (written / "SKILL.md").write_text(
            render_skill_md("x", "d", "b", "skill-someone-else", 1, False), encoding="utf-8")
        db.meta_set(self.conn, sync.PURGE_STARTED, "1")  # a purge that has not finished
        report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_ID])
        self.assertEqual(sync.purge_kept(self.conn), [])
        self.assertIn(item.id, self.row_ids())  # so the purge names its checkout as skipped

    def forget_notes(self):
        """Make the row stop listing notes.md, as if this code had not written it."""
        [row] = self.rows()
        recorded = json.loads(row[5])
        del recorded["notes.md"]
        self.conn.execute("UPDATE materialized SET files = ?", (json.dumps(recorded),))
        self.conn.commit()

    def test_a_folder_that_was_there_before_a_file_went_into_it_stays_the_users(self):
        for change in ("a file there", "file dropped", "skill removed"):
            with self.subTest(change=change):
                name = change.split()[0]
                item = self.skill(name, files={"other.md": "o"})
                self.run_sync()
                mine = self.folder(name) / "notes"
                mine.mkdir()  # the user's own, before the skill puts a file in it
                item.files = {"other.md": "o", "notes/guide.md": "g"}
                items.put(self.conn, item)
                self.assertEqual(self.run_sync().kinds(PREFIX + name), [])
                item = items.get(self.conn, item.id)
                assert item is not None
                if change == "skill removed":
                    self.archive(item)
                else:
                    item.files = ({"other.md": "o", "notes": "n"} if change == "a file there"
                                  else {"other.md": "o"})
                    items.put(self.conn, item)
                report = self.run_sync()
                self.assertTrue(mine.is_dir())
                if change == "a file there":
                    self.assertEqual(report.kinds(PREFIX + name), [sync.FOREIGN_FILE])
                else:  # the dropped file went, its folder stayed
                    self.assertFalse((mine / "guide.md").exists())

    def test_unrecorded_file_with_a_matching_name_survives_removal(self):
        item = self.skill("x")
        self.run_sync()
        self.forget_notes()
        self.archive(item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "notes.md").read_text(encoding="utf-8"),
                         "notes for x")
        self.assertFalse((self.folder("x") / "SKILL.md").exists())
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.USER_FILES_KEPT])
        self.assertEqual(self.all_rows(), [])

    def test_unrecorded_file_that_differs_blocks_an_update_and_keeps_the_row(self):
        item = self.skill("x")
        self.run_sync()
        self.forget_notes()
        before_rows = self.rows()
        (self.folder("x") / "notes.md").write_text("theirs", encoding="utf-8")
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "notes.md").read_text(encoding="utf-8"), "theirs")
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_FILE])
        self.assertEqual(self.rows(), before_rows)

    def test_an_unrecorded_identical_file_stays_foreign_and_survives_removal(self):
        item = self.skill("x")
        self.run_sync()
        before_rows = self.rows()
        (self.folder("x") / "mine.txt").write_text("same", encoding="utf-8")
        item.files = dict(item.files, **{"mine.txt": "same"})
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_FILE])
        self.assertEqual(self.rows(), before_rows)
        self.archive(item)
        self.run_sync()
        self.assertEqual((self.folder("x") / "mine.txt").read_text(encoding="utf-8"), "same")

    def test_a_recorded_file_the_user_changed_survives_removal(self):
        item = self.skill("x")
        self.run_sync()
        (self.folder("x") / "notes.md").write_text("my edit", encoding="utf-8")
        self.archive(item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "notes.md").read_text(encoding="utf-8"), "my edit")
        self.assertFalse((self.folder("x") / "SKILL.md").exists())
        self.assertCountEqual(report.kinds(PREFIX + "x"),
                              [sync.FOREIGN_FILE, sync.USER_FILES_KEPT])
        self.assertEqual(self.all_rows(), [])

    def test_an_edited_skill_file_is_not_overwritten(self):
        item = self.skill("x")
        self.run_sync()
        edited = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8") + "\nmy edit\n"
        (self.folder("x") / "SKILL.md").write_text(edited, encoding="utf-8")
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "SKILL.md").read_text(encoding="utf-8"), edited)
        # the fixture's body lacks the skill sections, so the edit is rejected and the folder
        # left alone
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.EDIT_REJECTED])

    def test_user_file_added_to_a_learned_folder_survives(self):
        item = self.skill("x")
        self.run_sync()
        (self.folder("x") / "mine.txt").write_text("my notes", encoding="utf-8")
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        self.run_sync()
        self.assertEqual((self.folder("x") / "mine.txt").read_text(encoding="utf-8"), "my notes")
        self.archive(item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "mine.txt").read_text(encoding="utf-8"), "my notes")
        self.assertFalse((self.folder("x") / "notes.md").exists())
        self.assertNotIn(PREFIX + "x", report.removed)
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.USER_FILES_KEPT])
        self.assertEqual(self.all_rows(), [])

    def test_removal_keeps_user_content_next_to_ours(self):
        item = self.skill("x", files={"scripts/run.sh": "echo"})
        self.run_sync()
        (self.folder("x") / "scripts" / "mine.sh").write_text("mine", encoding="utf-8")
        self.archive(item)
        self.run_sync()
        self.assertEqual((self.folder("x") / "scripts" / "mine.sh").read_text(encoding="utf-8"),
                         "mine")
        self.assertFalse((self.folder("x") / "scripts" / "run.sh").exists())

    def test_hard_linked_files_are_never_written_through_nor_unlinked(self):
        item = self.skill("x")
        self.run_sync()
        victim = self.outside / "victim.txt"
        victim.write_text("notes for x", encoding="utf-8")
        notes = self.folder("x") / "notes.md"
        os.unlink(str(notes))
        os.link(str(victim), str(notes))
        item.files = {"notes.md": "changed"}
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual(victim.read_text(encoding="utf-8"), "notes for x")
        self.assertEqual(report.written, [])
        stored = items.get(self.conn, item.id)
        assert stored is not None
        self.assertEqual(stored.files, {"notes.md": "changed"})
        self.archive(item)
        self.run_sync()
        self.assertEqual(victim.read_text(encoding="utf-8"), "notes for x")
        self.assertEqual(os.stat(str(victim)).st_nlink, 2)  # the linked name was kept


class NameTest(SyncCase):
    def test_unsafe_names_are_skipped_and_reported(self):
        # the last one fits as a name but not once the prefix makes it a 65-character folder
        names = ["../evil", "a/b", "Upper", "dot.name", "", "..", "a\\b", "x\x00y", "x" * 200,
                 "y" * (65 - len(PREFIX))]
        made = [self.skill(n) for n in names]
        before = self.world()
        report = self.run_sync()
        self.assertEqual(report.written, [])
        self.assertEqual(report.kinds(), [sync.INVALID_NAME] * len(names))
        self.assertEqual(before, self.world())
        self.assertTrue(set(self.row_ids()).isdisjoint(m.id for m in made))

    def test_unsafe_file_paths_skip_the_skill(self):
        rels = ["../escape.md", "/abs.md", "a/../../b.md", "a//b.md", "x\\y.md", "n\x00l.md",
                "SKILL.md", "skill.md", "SKILL.md/x"]
        for number, rel in enumerate(rels):
            self.skill("good%d" % number, files={rel: "x"})
        before = self.world()
        report = self.run_sync()
        self.assertEqual(report.written, [])
        self.assertEqual(report.kinds(), [sync.INVALID_NAME] * len(rels))
        self.assertEqual(before, self.world())

    def test_prefix_must_be_a_plain_segment(self):
        self.skill("x")
        before = self.world()
        report = self.run_sync(cfg=Config(prefix="../"))
        self.assertEqual(before, self.world())
        self.assertTrue(report.fallback)

    def test_conflict_kinds_are_a_fixed_set(self):
        with self.assertRaises(ValueError):
            sync.Conflict("learned-x", "something-else")


class SymlinkTest(SyncCase):
    def assert_untouched_and_reported(self, report, outside_before, folder):
        self.assertEqual(outside_before, snapshot(self.outside))
        self.assertEqual(report.kinds(folder), [sync.UNSAFE_PATH])
        self.assertEqual(report.written, [])
        self.assertEqual(report.removed, [])

    def test_symlinked_dot_claude(self):
        self.skill("x")
        (self.outside / "skills").mkdir()
        os.symlink(str(self.outside), str(self.root / ".claude"))
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assert_untouched_and_reported(report, before, ".claude")
        self.assertTrue(report.fallback)
        self.assertEqual(self.all_rows(), [])

    def test_symlinked_skills_dir(self):
        self.skill("x")
        (self.root / ".claude").mkdir()
        os.symlink(str(self.outside), str(self.root / ".claude" / "skills"))
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assert_untouched_and_reported(report, before, ".claude/skills")
        self.assertTrue(report.fallback)

    def test_symlinked_learned_folder_is_not_written_through(self):
        item = self.skill("x")
        target = self.make_outside_skill("victim")
        self.skills.mkdir(parents=True)
        os.symlink(str(target), str(self.folder("x")))
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assert_untouched_and_reported(report, before, PREFIX + "x")
        self.assertTrue(self.folder("x").is_symlink())
        self.assertNotIn(item.id, self.row_ids())

    def test_symlinked_learned_folder_is_not_removed_through(self):
        target = self.make_outside_skill("victim")
        self.skills.mkdir(parents=True)
        os.symlink(str(target), str(self.skills / (PREFIX + "old")))
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assert_untouched_and_reported(report, before, PREFIX + "old")
        self.assertTrue((self.skills / (PREFIX + "old")).is_symlink())

    def test_symlinked_file_inside_a_folder_is_not_written_through(self):
        item = self.skill("x")
        self.run_sync()
        victim = self.outside / "victim.txt"
        victim.write_text("original", encoding="utf-8")
        os.unlink(str(self.folder("x") / "notes.md"))
        os.symlink(str(victim), str(self.folder("x") / "notes.md"))
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.outside))
        self.assertTrue((self.folder("x") / "notes.md").is_symlink())
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.UNSAFE_PATH])
        self.assertIn(item.id, self.row_ids())

    def test_symlinked_skill_md_is_not_written_through(self):
        self.skill("x")
        self.run_sync()
        victim = self.outside / "victim.md"
        victim.write_text(render_skill_md("v", "d", "b", "skill-foreign", 1, False),
                          encoding="utf-8")
        os.unlink(str(self.folder("x") / "SKILL.md"))
        os.symlink(str(victim), str(self.folder("x") / "SKILL.md"))
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.outside))
        self.assertNotEqual(report.kinds(PREFIX + "x"), [])

    def test_symlinked_subfolder_is_not_written_through(self):
        item = self.skill("x", files={"scripts/run.sh": "echo"})
        self.run_sync()
        os.unlink(str(self.folder("x") / "scripts" / "run.sh"))
        os.rmdir(str(self.folder("x") / "scripts"))
        os.symlink(str(self.outside), str(self.folder("x") / "scripts"))
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        before = snapshot(self.outside)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.outside))
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.UNSAFE_PATH])

    def test_removal_does_not_follow_a_symlinked_file(self):
        item = self.skill("x")
        self.run_sync()
        victim = self.outside / "victim.txt"
        victim.write_text("original", encoding="utf-8")
        os.unlink(str(self.folder("x") / "notes.md"))
        os.symlink(str(victim), str(self.folder("x") / "notes.md"))
        self.archive(item)
        self.run_sync()
        self.assertEqual(victim.read_text(encoding="utf-8"), "original")

    def test_skills_dir_resolving_to_user_skills_is_never_used(self):
        self.skill("x")
        self.user_skills.mkdir(parents=True)
        (self.root / ".claude").mkdir()
        os.symlink(str(self.user_skills), str(self.root / ".claude" / "skills"))
        before = snapshot(self.user_skills)
        report = self.run_sync()
        self.assertEqual(before, snapshot(self.user_skills))
        self.assertTrue(report.fallback)


class SymlinkPathModeTest(SymlinkTest):
    """The same checks on the path-based branch used where descriptors are not available."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(safedir, "USE_FD", False)
        patcher.start()
        self.addCleanup(patcher.stop)


# step -> (method, call to hook, swap the folder worked in rather than the entry, plant a bait
# entry of that name so a path-based step would visibly act on it, scenarios)
SWAP_STEPS = {
    "open-dot-claude": ("child", ".claude", False, False, ("create", "update", "remove")),
    "open-skills": ("child", "skills", False, False, ("create", "update", "remove")),
    "open-folder": ("child", PREFIX + "x", False, False, ("update", "remove")),
    "open-staging": ("child", lambda n: n.endswith(".tmp"), False, False, ("create",)),
    "open-scripts": ("child", "scripts", False, False, ("create", "update", "remove")),
    "open-info": ("child", "info", False, False, ("create", "update")),
    "mkdir": ("mkdir", "scripts", True, False, ("create",)),
    "rename": ("rename", lambda n: n.endswith(".tmp"), True, True, ("create",)),
    "unlink": ("unlink", "run.sh", True, False, ("update", "remove")),
    "rmdir": ("rmdir", PREFIX + "x", True, True, ("remove",)),
    "write-create": ("write", "notes.md", True, False, ("create",)),
    "write-update": ("write", "SKILL.md", True, False, ("update",)),
}


@needs_fd
class SwapTest(SyncCase):
    """A folder replaced by a link between the check and the use must not redirect the step."""

    def bait(self):
        bait = self.outside / "bait"
        for rel in ("SKILL.md", "notes.md", "run.sh", "skills/keep.md", "info/exclude"):
            path = bait / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("bait", encoding="utf-8")
        return bait

    def run_swapped(self, step, scenario):
        method, called, own, plant, _ = SWAP_STEPS[step]
        item = self.skill("x", files={"notes.md": "n", "scripts/run.sh": "echo"})
        sync.ensure_exclude(self.common, PREFIX)
        if scenario != "create":
            self.run_sync()
        if scenario == "update":
            item.body = "## Steps\n1. Changed."
            item.files = {"notes.md": "changed"}
            items.put(self.conn, item)
        if scenario == "remove":
            self.archive(item)
        bait = self.bait()
        before = (snapshot(self.outside), snapshot(self.home, skip=("store", "work", "outside")),
                  snapshot(self.root, skip=(".claude", ".git")))
        state = self.swap_for_link(method, called, bait, own, plant)
        self.run_sync()
        after = (snapshot(self.outside), snapshot(self.home, skip=("store", "work", "outside")),
                 snapshot(self.root, skip=(".claude", ".git")))
        self.assertTrue(state["fired"], "the swap point was never reached")
        if plant:
            planted = state["planted"]
            self.assertTrue(planted.is_dir() and not os.listdir(str(planted)))
            planted.rmdir()
            after = (snapshot(self.outside), after[1], after[2])
        self.assertEqual(before, after)


def _swap_case(step, scenario):
    def test(self):
        self.run_swapped(step, scenario)
    return test


for _step, (_m, _c, _o, _p, _scenarios) in SWAP_STEPS.items():
    for _scenario in _scenarios:
        setattr(SwapTest, "test_swap_at_%s_during_%s" % (_step.replace("-", "_"), _scenario),
                _swap_case(_step, _scenario))


class FailureTest(SyncCase):
    def update_fixture(self):
        item = self.skill("x", files={"a.md": "a", "gone.md": "g"})
        self.run_sync()
        before = self.rows()
        item.body = "## Steps\n1. Changed."
        item.files = {"a.md": "a2"}
        items.put(self.conn, item)
        return item, before

    def assert_converges(self, item):
        report = self.run_sync()
        self.assertEqual(report.conflicts, [])
        self.assertEqual((self.folder("x") / "a.md").read_text(encoding="utf-8"), "a2")
        self.assertFalse((self.folder("x") / "gone.md").exists())
        [row] = self.rows()
        skill_md = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(json.loads(row[5]), {"SKILL.md": sha(skill_md), "a.md": sha("a2")})
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])

    def test_a_skills_folder_that_cannot_be_listed_fails_the_run_and_indexes_the_skill(self):
        item = self.skill("x")
        with self.failing("listdir"):
            report = self.run_sync()
        self.assertTrue(report.failed)
        self.assertEqual(report.written, [])
        index = deliver.index_skills(self.conn, self.repo, report, "os:linux")
        self.assertEqual([i.id for i in index or []], [item.id])

    def check_failure_at(self, method, nth):
        item, before = self.update_fixture()
        with self.failing(method, nth):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(self.rows(), before)
        self.assert_converges(item)

    def test_a_crash_after_the_writes_and_before_the_rows_is_promoted_next_run(self):
        item, before = self.update_fixture()
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.assertEqual(self.rows(), before)
        self.assertIn((PREFIX + "x", "pending"), self.states())
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([], []))
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])
        skill_md = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(self.rows()[0][3], sha(skill_md))

    def test_a_crash_creating_a_folder_is_promoted_next_run(self):
        self.skill("x")
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.assertEqual(self.rows(), [])
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([], []))
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])

    def test_failed_new_folder_leaves_nothing_behind(self):
        self.skill("x", files={"scripts/run.sh": "echo"})
        with self.failing("write"):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(list(self.skills.iterdir()), [])
        self.assertEqual(self.all_rows(), [])

    def test_a_failed_create_whose_cleanup_fails_keeps_its_staging_folder_recorded(self):
        self.skill("x", files={"scripts/run.sh": "echo"})
        with self.failing("write"), self.failing("rmdir", when=lambda n: n.endswith(".tmp")):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(self.states(), [(PREFIX + "x", "pending")])
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])
        self.assertEqual([p.name for p in self.skills.iterdir()], [PREFIX + "x"])
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])

    def test_failed_unlink_is_an_io_error_and_the_removal_stays_recorded(self):
        item = self.skill("x")
        self.run_sync()
        self.archive(item)
        with mock.patch.object(safedir.Dir, "unlink",
                               side_effect=PermissionError(errno.EACCES, "denied")):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertTrue(report.fallback)
        self.assertEqual(self.states(), [(PREFIX + "x", "removing")])
        self.assertEqual(report.removed, [])
        self.assertEqual(self.run_sync().removed, [PREFIX + "x"])
        self.assertEqual(self.all_rows(), [])

    def test_a_failed_final_rmdir_is_reported_and_finished_next_run(self):
        item = self.skill("x")
        self.run_sync()
        self.archive(item)
        with self.failing("rmdir", exc=OSError(errno.EIO, "injected")):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(os.listdir(str(self.folder("x"))), [])
        self.assertEqual(self.states(), [(PREFIX + "x", "removing")])
        self.assertEqual(self.run_sync().removed, [PREFIX + "x"])
        self.assertFalse(self.folder("x").exists())
        self.assertEqual(self.all_rows(), [])

    def skip_unless_permissions_apply(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("folder permissions do not bind this user")

    def test_a_run_that_cannot_open_the_skills_folder_changes_no_row(self):
        self.skip_unless_permissions_apply()
        old = self.skill("old")
        self.skill("kept")
        self.run_sync()
        self.archive(old)
        before = self.all_rows()
        dot_claude = self.root / ".claude"
        os.chmod(str(dot_claude), 0o000)
        self.addCleanup(os.chmod, str(dot_claude), 0o700)
        report = self.run_sync()
        self.assertTrue(report.fallback)
        self.assertEqual(self.all_rows(), before)
        os.chmod(str(dot_claude), 0o700)
        self.assertEqual(self.run_sync().removed, [PREFIX + "old"])

    def test_unwritable_folder_falls_back(self):
        self.skip_unless_permissions_apply()
        self.skill("x")
        dot_claude = self.root / ".claude"
        dot_claude.mkdir()
        os.chmod(str(dot_claude), 0o500)
        self.addCleanup(os.chmod, str(dot_claude), 0o700)
        report = self.run_sync()
        self.assertTrue(report.fallback)
        self.assertEqual((report.written, self.all_rows()), ([], []))

    def test_unwritable_skills_folder_falls_back(self):
        self.skip_unless_permissions_apply()
        self.skill("x")
        self.skills.mkdir(parents=True)
        os.chmod(str(self.skills), 0o500)
        self.addCleanup(os.chmod, str(self.skills), 0o700)
        report = self.run_sync()
        self.assertTrue(report.fallback)
        self.assertEqual(self.all_rows(), [])
        self.assertEqual(list(self.skills.iterdir()), [])

    def test_nothing_desired_creates_no_folders(self):
        report = self.run_sync()
        self.assertFalse((self.root / ".claude").exists())
        self.assertFalse(report.fallback)


# the update sequence: supporting file, stale file, SKILL.md
for _method, _nth in (("write", 1), ("unlink", 1), ("write", 2)):
    setattr(FailureTest, "test_failure_at_%s_%d_keeps_the_previous_row_and_converges"
            % (_method, _nth),
            lambda self, m=_method, n=_nth: self.check_failure_at(m, n))


class RetryTest(SyncCase):
    """A transient error must never turn into a dropped row or an orphan."""

    def reuse_fixture(self):
        old = self.skill("foo")
        self.run_sync()
        self.archive(old)
        return old, self.skill("foo")

    def check_reuse_failure(self, method, name):
        old, new = self.reuse_fixture()
        with self.failing(method, when=lambda n: n == name):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "foo"), [sync.IO_ERROR])
        self.assertEqual(self.row_ids(), [old.id])
        self.assertEqual(self.read_id("foo"), old.id)
        report = self.run_sync()
        self.assertEqual((report.conflicts, report.written), ([], [PREFIX + "foo"]))
        self.assertEqual((self.read_id("foo"), self.row_ids()), (new.id, [new.id]))

    def test_a_failed_skill_file_read_is_not_taken_for_no_id(self):
        item = self.skill("x")
        self.run_sync()
        before = self.all_rows()
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        with self.failing("read", when=lambda n: n == "SKILL.md"):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(self.all_rows(), before)
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])

    def test_a_failed_supporting_file_read_during_an_archive_leaves_no_orphan(self):
        item = self.skill("x")
        self.run_sync()
        self.archive(item)
        with self.failing("digest", when=lambda n: n == "notes.md"):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(self.states(), [(PREFIX + "x", "removing")])
        self.assertEqual(self.run_sync().removed, [PREFIX + "x"])
        self.assertFalse(self.folder("x").exists())
        self.assertEqual(self.all_rows(), [])


for _method, _name in (("stat", PREFIX + "foo"), ("child", PREFIX + "foo"), ("read", "SKILL.md")):
    setattr(RetryTest, "test_a_failed_removal_at_%s_keeps_the_old_row_and_retries" % _method,
            lambda self, m=_method, n=_name: self.check_reuse_failure(m, n))


if __name__ == "__main__":
    unittest.main()
