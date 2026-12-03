"""Tests for settling delivered skills: edits between syncs, scratch files, prefixes, the skills
folder, the exclude line, removal, locking and migration."""

import dataclasses
import errno
import hashlib
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

from claudalyst import db, items, materialized, safedir, sync
from claudalyst.config import Config
from claudalyst.identity import Repo, repo_id_for, resolve_repo
from claudalyst.locks import Lock
from claudalyst.skillfile import parse_skill_md
from tests.helpers import fake_repo, fake_worktree, temp_env
from tests.sync_support import CFG, LINE, PREFIX, SyncCase, needs_fd, sha, snapshot


class SettleTest(SyncCase):
    def copy_done_as_pending(self, folder):
        rows = materialized.Rows(self.conn, self.repo.id, self.repo.root)
        done = rows.get(materialized.DONE, folder)
        assert done is not None
        rows.put(done._replace(state=materialized.PENDING))

    def settle(self):
        return sync.settle(self.conn, self.repo, CFG, self.home, self.user_skills)

    def test_settle_alone_makes_the_done_row_match_the_disk_after_a_crash(self):
        item = self.skill("x")
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        skill_md = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotEqual(self.rows()[0][3], sha(skill_md))
        self.settle()
        self.assertEqual(self.rows()[0][3], sha(skill_md))
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])

    def test_one_folder_that_cannot_be_opened_does_not_stop_the_others(self):
        self.skill("a")
        self.skill("b")
        self.run_sync()
        for folder in (PREFIX + "a", PREFIX + "b"):
            self.copy_done_as_pending(folder)
        with self.failing("child", when=lambda n: n == PREFIX + "a"):
            report = self.settle()
        self.assertEqual(report.kinds(PREFIX + "a"), [sync.IO_ERROR])
        self.assertEqual(sorted(self.states()), [(PREFIX + "a", "done"), (PREFIX + "a", "pending"),
                                                 (PREFIX + "b", "done")])

    def test_done_rows_reader_returns_only_done_rows_by_folder(self):
        item = self.skill("x")
        self.run_sync()
        self.copy_done_as_pending(PREFIX + "x")
        got = materialized.done_rows(self.conn, self.repo.id, self.repo.root)
        self.assertEqual(list(got), [PREFIX + "x"])
        self.assertEqual((got[PREFIX + "x"].item_id, got[PREFIX + "x"].state), (item.id, "done"))

    def assert_rows_describe_disk(self, foreign=()):
        """Every `done` row lists the disk, except the (folder, file) pairs in `foreign`."""
        for folder, row in materialized.done_rows(self.conn, self.repo.id, self.repo.root).items():
            self.assertEqual(row.hash, row.files.get("SKILL.md"))
            for rel, expected in row.files.items():
                if (folder, rel) not in foreign:
                    path = self.skills / folder / rel
                    got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                    self.assertEqual(got, expected, (folder, rel))
        self.assertEqual([s for s in self.states() if s[1] != "done"], [])

    def done_files(self):
        [row] = materialized.done_rows(self.conn, self.repo.id, self.repo.root).values()
        return row.files

    def update_with_stale_files(self):
        item = self.skill("x", files={"a.md": "a", "gone.md": "g", "scripts/old.sh": "o"})
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        item.files = {"a.md": "a2"}
        items.put(self.conn, item)
        return item

    def test_s1_a_failed_skill_file_write_unlists_the_stale_files_it_removed(self):
        self.update_with_stale_files()
        with self.failing("write", when=lambda n: n == "SKILL.md"):
            report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])  # the fault fired
        self.settle()
        self.assertEqual(sorted(self.done_files()), ["SKILL.md", "a.md"])
        self.assert_rows_describe_disk()

    def test_s2_a_crash_between_two_stale_removals_lists_only_the_file_left(self):
        self.update_with_stale_files()
        with self.failing("unlink", exc=RuntimeError("crash"), when=lambda n: n == "old.sh"):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.assertFalse((self.folder("x") / "gone.md").exists())
        self.settle()
        self.assertEqual(sorted(self.done_files()), ["SKILL.md", "a.md", "scripts/old.sh"])
        self.assert_rows_describe_disk()

    def crash_after_the_skill_file_then_edit(self):
        item = self.skill("x", files={"a.md": "a"})
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        item.files = {"a.md": "a2"}
        items.put(self.conn, item)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        (self.folder("x") / "a.md").write_text("mine", encoding="utf-8")
        return item

    def test_s4_a_crash_after_the_skill_file_then_a_user_edit_keeps_our_skill_file_ours(self):
        item = self.crash_after_the_skill_file_then_edit()
        report = self.settle()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_FILE])
        skill_md = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(self.done_files(), {"SKILL.md": sha(skill_md), "a.md": sha("a2")})
        self.assert_rows_describe_disk(foreign={(PREFIX + "x", "a.md")})
        self.archive(item)
        self.run_sync()
        self.assertEqual((self.folder("x") / "a.md").read_text(encoding="utf-8"), "mine")
        self.assertFalse((self.folder("x") / "SKILL.md").exists())

    def test_the_same_foreign_file_is_reported_once_per_run(self):
        self.crash_after_the_skill_file_then_edit()
        self.assertEqual(self.run_sync().kinds(PREFIX + "x"), [sync.FOREIGN_FILE])

    def test_a_user_edit_after_a_failed_update_is_reported_and_keeps_the_old_hash(self):
        self.update_with_stale_files()
        with self.failing("write", when=lambda n: n == "SKILL.md"):
            self.run_sync()
        (self.folder("x") / "a.md").write_text("mine", encoding="utf-8")
        report = self.settle()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.FOREIGN_FILE])
        self.assertEqual(self.done_files()["a.md"], sha("a"))
        self.assert_rows_describe_disk(foreign={(PREFIX + "x", "a.md")})

    def check_crash_at(self, scenario, method, name):
        item = self.skill("x", files={"a.md": "a", "gone.md": "g"})
        if scenario == "update":
            self.run_sync()
            item.body = "## Steps\n1. Changed."
            item.files = {"a.md": "a2"}
            items.put(self.conn, item)
        when = None if name is None else (lambda n: n == name or n.endswith(name))
        with self.failing(method, exc=RuntimeError("crash"), when=when):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.settle()
        if scenario == "update":  # a folder that existed keeps a done row to inspect
            self.assertIn(PREFIX + "x", materialized.done_rows(self.conn, self.repo.id,
                                                               self.repo.root))
        self.assert_rows_describe_disk()


# every step of the write sequence: (scenario, method, the name the step acts on)
CRASH_POINTS = {
    "create_at_write": ("create", "write", "a.md"),
    "create_at_rename": ("create", "rename", ".tmp"),
    "create_at_finish": ("create", "finish", None),
    "update_at_write": ("update", "write", "a.md"),
    "update_at_stale_removal": ("update", "unlink", "gone.md"),
    "update_at_skill_file": ("update", "write", "SKILL.md"),
    "update_at_finish": ("update", "finish", None),
}
for _case, _args in CRASH_POINTS.items():
    setattr(SettleTest, "test_done_rows_describe_the_disk_after_a_crash_%s" % _case,
            lambda self, a=_args: self.check_crash_at(*a))


class BetweenTest(SyncCase):
    def test_between_runs_after_settle_and_before_apply_under_the_lock(self):
        item = self.skill("x")
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.skill("y")
        seen: Dict[str, Any] = {}

        def between(state):
            probe = Lock(self.env.paths.locks / ("repo-%s.lock" % self.repo.id), 600.0)
            seen["lock-free"] = probe.acquire()
            if seen["lock-free"]:
                probe.release()
            seen["states"] = self.states()
            seen["y-written"] = self.folder("y").exists()
            seen["state"] = (state.conn is self.conn, state.repo == self.repo,
                             state.skills is not None, sorted(state.done))
            seen["hash"] = state.done[PREFIX + "x"].hash

        report = self.run_sync(between=between)
        skill_md = (self.folder("x") / "SKILL.md").read_text(encoding="utf-8")
        self.assertFalse(seen["lock-free"])
        self.assertEqual(seen["states"], [(PREFIX + "x", "done")])
        self.assertFalse(seen["y-written"])
        self.assertEqual(seen["state"], (True, True, True, [PREFIX + "x"]))
        self.assertEqual(seen["hash"], sha(skill_md))
        self.assertEqual(report.written, [PREFIX + "y"])

    def test_apply_sees_what_between_changed(self):
        item = self.skill("x")
        self.run_sync()
        for path in sorted(self.folder("x").rglob("*"), reverse=True):
            path.unlink()
        self.folder("x").rmdir()

        def between(state):
            found = items.get(state.conn, item.id)
            assert found is not None
            items.tombstone(state.conn, found, state.repo.id)
            materialized.Rows(state.conn, state.repo.id, state.repo.root).drop(PREFIX + "x")

        report = self.run_sync(between=between)
        self.assertEqual(report.written, [])
        self.assertFalse(self.folder("x").exists())
        self.assertEqual(self.all_rows(), [])

    def lock_is_free(self):
        probe = Lock(self.env.paths.locks / ("repo-%s.lock" % self.repo.id), 600.0)
        free = probe.acquire()
        if free:
            probe.release()
        return free

    def assert_rows_match_the_disk(self):
        for folder, row in materialized.done_rows(self.conn, self.repo.id, self.repo.root).items():
            for rel, expected in row.files.items():
                path = self.skills / folder / rel
                got = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                self.assertEqual(got, expected, (folder, rel))

    @needs_fd
    def test_a_handle_kept_past_the_run_refuses_to_act(self):
        self.skill("x")
        self.run_sync()
        kept = []
        self.run_sync(between=lambda state: kept.append(state.skills))
        cwd = self.work / "cwd"
        cwd.mkdir()
        old = os.getcwd()
        os.chdir(str(cwd))
        self.addCleanup(os.chdir, old)
        with self.assertRaises(ValueError):
            kept[0].mkdir("planted")
        self.assertEqual(os.listdir("."), [])

    def test_a_transaction_left_open_is_rolled_back_and_the_run_stops(self):
        self.skill("x")
        self.run_sync()
        self.skill("y")
        before = self.all_rows()

        def between(state):
            state.conn.execute("BEGIN")
            state.conn.execute("DELETE FROM materialized")

        with self.assertRaises(RuntimeError):
            self.run_sync(between=between)
        self.assertFalse(self.conn.in_transaction)
        self.assertTrue(self.lock_is_free())
        self.assertEqual(self.all_rows(), before)
        self.assertFalse(self.folder("y").exists())
        self.assert_rows_match_the_disk()

    def test_an_exception_in_between_releases_the_lock_and_leaves_rows_true(self):
        item = self.skill("x")
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()

        def between(state):
            state.conn.execute("BEGIN")
            raise KeyError("boom")

        with self.assertRaises(KeyError):
            self.run_sync(between=between)
        self.assertFalse(self.conn.in_transaction)
        self.assertTrue(self.lock_is_free())
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])
        self.assert_rows_match_the_disk()


class ChangedFileTest(SyncCase):
    def test_a_new_folder_whose_rows_were_lost_to_a_crash_survives_a_user_edit(self):
        item = self.skill("x")
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        (self.folder("x") / "notes.md").write_text("my edit", encoding="utf-8")
        report = self.run_sync()
        self.assertIn(sync.FOREIGN_FILE, report.kinds(PREFIX + "x"))
        self.assertNotIn(sync.FOREIGN_ID, report.kinds(PREFIX + "x"))
        self.assertEqual(self.states(), [(PREFIX + "x", "done")])
        self.archive(item)
        self.run_sync()
        self.assertEqual((self.folder("x") / "notes.md").read_text(encoding="utf-8"), "my edit")
        self.assertFalse((self.folder("x") / "SKILL.md").exists())

    def test_a_stale_file_the_user_changed_is_kept_and_reported(self):
        item = self.skill("x", files={"a.md": "a", "gone.md": "g"})
        self.run_sync()
        (self.folder("x") / "gone.md").write_text("mine", encoding="utf-8")
        item.files = {"a.md": "a"}
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual((self.folder("x") / "gone.md").read_text(encoding="utf-8"), "mine")
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.EDIT_REJECTED])
        self.assertNotIn(PREFIX + "x", report.written)  # a rejected edit's folder is left alone


class FrontmatterTest(SyncCase):
    def test_the_frontmatter_name_is_the_folder_name(self):
        self.skill("x")
        self.run_sync()
        parsed = parse_skill_md((self.folder("x") / "SKILL.md").read_text(encoding="utf-8"))
        assert parsed is not None
        self.assertEqual(parsed.name, PREFIX + "x")


class ScratchTest(SyncCase):
    def pending(self, folder, item_id, scratch, files=None):
        materialized.Rows(self.conn, self.repo.id, self.repo.root).put(materialized.Row(
            item_id, folder, "h", 1, dict(files or {}), materialized.PENDING, tuple(scratch)))

    def test_a_look_alike_staging_folder_the_repository_ships_is_untouched(self):
        self.skill("x")
        shipped = self.skills / (PREFIX + "x." + "a" * 32 + ".tmp")
        (shipped / "scripts").mkdir(parents=True)
        (shipped / "scripts" / "run.sh").write_text("theirs", encoding="utf-8")
        before = snapshot(shipped)
        self.run_sync()
        self.assertEqual(before, snapshot(shipped))

    def test_staging_folder_named_in_a_pending_row_is_removed(self):
        staging = PREFIX + "x." + "a" * 32 + ".tmp"
        (self.skills / staging / "scripts").mkdir(parents=True)
        (self.skills / staging / "scripts" / "run.sh").write_text("ours", encoding="utf-8")
        self.pending(PREFIX + "x", "skill-x", [staging], {"scripts/run.sh": sha("ours")})
        report = self.run_sync()
        self.assertFalse((self.skills / staging).exists())
        self.assertEqual((report.conflicts, self.all_rows()), ([], []))

    def test_a_recorded_staging_folder_keeps_what_the_row_does_not_name_or_hash(self):
        staging = PREFIX + "x." + "a" * 32 + ".tmp"
        (self.skills / staging / "scripts").mkdir(parents=True)
        (self.skills / staging / "scripts" / "run.sh").write_text("ours", encoding="utf-8")
        (self.skills / staging / "notes.md").write_text("changed", encoding="utf-8")
        (self.skills / staging / "user-notes.txt").write_text("mine", encoding="utf-8")
        self.pending(PREFIX + "x", "skill-x", [staging],
                     {"scripts/run.sh": sha("ours"), "notes.md": sha("ours")})
        report = self.run_sync()
        self.assertFalse((self.skills / staging / "scripts").exists())
        self.assertEqual(sorted(os.listdir(str(self.skills / staging))),
                         ["notes.md", "user-notes.txt"])
        self.assertIn(sync.FOREIGN_FILE, report.kinds(staging))
        self.assertEqual(self.all_rows(), [])

    def test_a_recorded_temporary_file_is_removed_only_while_it_matches_its_target(self):
        item = self.skill("x")
        self.run_sync()
        [done] = materialized.done_rows(self.conn, self.repo.id, self.repo.root).values()
        files = dict(done.files, **{"notes.md": sha("new")})
        partial = ".notes.md." + "b" * 32 + ".tmp"
        complete = ".notes.md." + "c" * 32 + ".tmp"
        (self.folder("x") / partial).write_text("ne", encoding="utf-8")
        (self.folder("x") / complete).write_text("new", encoding="utf-8")
        self.pending(PREFIX + "x", item.id,
                     [PREFIX + "x/" + partial, PREFIX + "x/" + complete], files)
        report = self.run_sync()
        self.assertTrue((self.folder("x") / partial).exists())
        self.assertFalse((self.folder("x") / complete).exists())
        self.assertIn(sync.FOREIGN_FILE, report.kinds(PREFIX + "x"))

    def test_a_temporary_file_left_by_a_killed_write_is_cleaned_before_a_later_removal(self):
        item = self.skill("x")
        self.run_sync()
        item.files = {"notes.md": "changed"}
        items.put(self.conn, item)
        with mock.patch.object(safedir.os, "replace", side_effect=OSError(errno.EIO, "kill")):
            with mock.patch.object(safedir.Dir, "unlink", side_effect=OSError(errno.EIO, "kill")):
                self.run_sync()
        leftovers = [p.name for p in self.folder("x").iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(len(leftovers), 1)
        self.archive(item)
        report = self.run_sync()
        self.assertFalse(self.folder("x").exists())
        self.assertEqual((report.removed, report.conflicts), ([PREFIX + "x"], []))
        self.assertEqual(self.all_rows(), [])


class PrefixChangeTest(SyncCase):
    def test_a_new_prefix_leaves_only_the_new_folders(self):
        self.skill("x")
        self.skill("y")
        self.run_sync()
        theirs = self.commit_folder("z", "skill-theirs")
        report = self.run_sync(cfg=Config(prefix="local-"))
        self.assertEqual(sorted(report.removed), [PREFIX + "x", PREFIX + "y"])
        self.assertEqual(report.tombstoned, [])
        self.assertEqual(sorted(p.name for p in self.skills.iterdir()),
                         sorted(["local-x", "local-y", theirs.name]))
        self.assertEqual(sorted(f for f, _ in self.states()), ["local-x", "local-y"])
        again = self.run_sync(cfg=Config(prefix="local-"))
        self.assertEqual((again.written, again.removed, again.conflicts), ([], [], []))

    def test_an_old_prefix_file_the_user_changed_is_kept(self):
        self.skill("x")
        self.run_sync()
        (self.folder("x") / "notes.md").write_text("mine", encoding="utf-8")
        report = self.run_sync(cfg=Config(prefix="local-"))
        self.assertTrue((self.skills / "local-x").is_dir())
        self.assertEqual(os.listdir(str(self.folder("x"))), ["notes.md"])
        self.assertIn(sync.USER_FILES_KEPT, report.kinds(PREFIX + "x"))
        self.assertEqual(sorted(f for f, _ in self.states()), ["local-x"])


class SkillsDirTest(SyncCase):
    def test_returns_the_repo_skills_folder(self):
        got = sync.skills_dir_for(self.repo, self.home, self.user_skills)
        self.assertEqual(got, Path(self.repo.root) / ".claude" / "skills")

    def test_home_folder_is_never_materialized(self):
        self.skill("x", repos=[], user_scope=True)
        home_repo = Repo(repo_id_for("home"), "path", "home", str(self.home), None)
        self.assertIsNone(sync.skills_dir_for(home_repo, self.home, self.user_skills))
        before = self.world()
        report = self.run_sync(repo=home_repo)
        self.assertEqual(before, self.world())
        self.assertTrue(report.fallback)
        self.assertEqual(report.written, [])

    def test_home_folder_through_a_link_is_never_materialized(self):
        alias = self.work / "alias"
        os.symlink(str(self.home), str(alias))
        repo = Repo(repo_id_for("alias"), "path", "alias", str(alias), None)
        self.assertIsNone(sync.skills_dir_for(repo, self.home, self.user_skills))

    def test_user_skills_folder_is_never_materialized(self):
        self.user_skills.mkdir(parents=True)
        (self.root / ".claude").mkdir()
        os.symlink(str(self.user_skills), str(self.root / ".claude" / "skills"))
        self.assertIsNone(sync.skills_dir_for(self.repo, self.home, self.user_skills))

    def test_repo_whose_dot_claude_is_the_users_config_folder(self):
        (self.home / ".claude").mkdir(exist_ok=True)
        os.symlink(str(self.home / ".claude"), str(self.root / ".claude"))
        self.assertIsNone(sync.skills_dir_for(self.repo, self.home, self.user_skills))


class ExcludeTest(SyncCase):
    def exclude(self):
        return self.common / "info" / "exclude"

    def test_added_once_in_common_dir(self):
        common = self.common
        self.assertEqual(sync.exclude_status(common, PREFIX), "added")
        self.assertEqual(sync.exclude_status(common, PREFIX), "present")
        self.assertFalse(sync.ensure_exclude(common, PREFIX))
        self.assertEqual(self.exclude().read_text(encoding="utf-8").splitlines().count(LINE), 1)
        self.assertFalse((self.root / ".gitignore").exists())

    def test_existing_content_is_kept_and_a_missing_newline_is_handled(self):
        common = self.common
        (common / "info").mkdir()
        self.exclude().write_text("# mine\n*.log", encoding="utf-8")
        sync.ensure_exclude(common, PREFIX)
        self.assertEqual(self.exclude().read_text(encoding="utf-8").splitlines(),
                         ["# mine", "*.log", LINE])

    def test_a_longer_line_is_not_a_match(self):
        common = self.common
        (common / "info").mkdir()
        self.exclude().write_text(LINE + "x\n #" + LINE + "\n", encoding="utf-8")
        self.assertTrue(sync.ensure_exclude(common, PREFIX))

    def test_sync_adds_the_line_once_and_never_gitignore(self):
        self.skill("x")
        self.run_sync()
        self.run_sync()
        self.assertEqual(self.exclude().read_text(encoding="utf-8").splitlines().count(LINE), 1)
        self.assertFalse((self.root / ".gitignore").exists())

    def test_worktree_writes_the_main_repositories_exclude(self):
        wt = fake_worktree(self.root, self.work / "wt")
        wt_repo = resolve_repo(str(wt))
        self.assertEqual(wt_repo.common_dir, str(self.common))
        self.skill("x", repos=[], user_scope=True)
        wt_git = (wt / ".git").read_bytes()
        self.run_sync(repo=wt_repo)
        self.assertIn(LINE, self.exclude().read_text(encoding="utf-8").splitlines())
        self.assertTrue((wt / ".claude" / "skills" / (PREFIX + "x") / "SKILL.md").is_file())
        self.assertEqual(wt_git, (wt / ".git").read_bytes())
        self.assertFalse((wt / ".gitignore").exists())
        self.assertFalse((self.common / "worktrees" / "wt" / "info").exists())

    def test_no_other_git_change(self):
        self.skill("x")
        before = snapshot(self.root / ".git")
        self.run_sync()
        after = snapshot(self.root / ".git")
        changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
        self.assertEqual(changed, {"info", os.path.join("info", "exclude")})

    def test_info_symlink_is_refused(self):
        common = self.common
        os.symlink(str(self.outside), str(common / "info"))
        before = snapshot(self.outside)
        self.assertEqual(sync.exclude_status(common, PREFIX), "refused")
        self.assertEqual(before, snapshot(self.outside))

    def test_hard_linked_exclude_is_refused_and_nothing_is_appended(self):
        common = self.common
        (common / "info").mkdir(exist_ok=True)
        target = self.outside / "target"
        target.write_text("original\n", encoding="utf-8")
        os.link(str(target), str(common / "info" / "exclude"))
        self.assertEqual(sync.exclude_status(common, PREFIX), "refused")
        self.skill("x")
        report = self.run_sync()
        self.assertIn(sync.UNSAFE_PATH, report.kinds("info/exclude"))
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")

    def test_exclude_symlink_is_refused(self):
        common = self.common
        (common / "info").mkdir()
        target = self.outside / "target"
        target.write_text("original\n", encoding="utf-8")
        os.symlink(str(target), str(common / "info" / "exclude"))
        self.assertEqual(sync.exclude_status(common, PREFIX), "refused")
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")

    def test_sync_writes_nothing_when_the_exclude_is_refused(self):
        item = self.skill("x")
        common = self.common
        (common / "info").mkdir()
        target = self.outside / "target"
        target.write_text("original\n", encoding="utf-8")
        os.symlink(str(target), str(common / "info" / "exclude"))
        report = self.run_sync()
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertFalse((self.root / ".claude").exists())
        self.assertTrue(report.fallback)
        self.assertEqual(report.kinds(), [sync.UNSAFE_PATH])
        self.assertNotIn(item.id, self.row_ids())

    def test_with_git_exclude_off_the_skills_are_written_and_git_is_untouched(self):
        self.skill("x")
        before = snapshot(self.root / ".git")
        report = self.run_sync(cfg=dataclasses.replace(CFG, git_exclude="off"))
        self.assertEqual(report.written, [PREFIX + "x"])
        self.assertFalse(report.fallback)
        self.assertEqual(before, snapshot(self.root / ".git"))

    def test_with_git_exclude_off_a_linked_exclude_neither_blocks_nor_is_touched(self):
        (self.common / "info").mkdir()
        target = self.outside / "target"
        target.write_text("original\n", encoding="utf-8")
        os.symlink(str(target), str(self.common / "info" / "exclude"))
        self.skill("x")
        report = self.run_sync(cfg=dataclasses.replace(CFG, git_exclude="off"))
        self.assertEqual(report.written, [PREFIX + "x"])
        self.assertEqual(report.kinds(), [])
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")

    def test_repository_without_a_git_folder_needs_no_exclude(self):
        plain = self.work / "plain"
        plain.mkdir()
        repo = Repo(repo_id_for("plain"), "path", "plain", str(plain), None)
        self.skill("x", repos=[repo.id])
        report = self.run_sync(repo=repo)
        self.assertEqual(report.written, [PREFIX + "x"])
        self.assertFalse(report.fallback)
        self.assertTrue((plain / ".claude" / "skills" / (PREFIX + "x") / "SKILL.md").is_file())


class RemoveAllTest(SyncCase):
    def remove_all(self, kept=None):
        return sync.remove_all_learned(self.conn, self.env.paths, self.repo, self.home,
                                       self.user_skills, kept)

    def test_every_row_owned_folder_goes_and_nothing_else(self):
        a = self.skill("a")
        self.skill("b")
        self.run_sync()
        (self.folder("b") / "mine.txt").write_text("mine", encoding="utf-8")
        self.commit_folder("shipped", a.id)
        (self.skills / "other").mkdir()
        report = self.remove_all()
        self.assertEqual(report.removed, [PREFIX + "a"])
        self.assertEqual(report.kinds(PREFIX + "b"), [sync.USER_FILES_KEPT])
        self.assertEqual(sorted(p.name for p in self.skills.iterdir()),
                         [PREFIX + "b", PREFIX + "shipped", "other"])
        self.assertEqual(os.listdir(str(self.folder("b"))), ["mine.txt"])
        self.assertEqual(self.all_rows(), [])

    def test_a_pending_row_is_settled_first(self):
        item = self.skill("x")
        self.run_sync()
        item.body = "## Steps\n1. Changed."
        items.put(self.conn, item)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.assertEqual(self.remove_all().removed, [PREFIX + "x"])
        self.assertFalse(self.folder("x").exists())
        self.assertEqual(self.all_rows(), [])

    def test_a_held_lock_touches_nothing(self):
        self.skill("x")
        self.run_sync()
        before = (snapshot(self.root), self.all_rows())
        holder = Lock(self.env.paths.locks / ("repo-%s.lock" % self.repo.id), 600.0)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        self.assertTrue(self.remove_all().busy)
        self.assertEqual(before, (snapshot(self.root), self.all_rows()))

    def test_a_failed_removal_is_reported(self):
        self.skill("x")
        self.run_sync()
        with self.failing("unlink"):
            report = self.remove_all()
        self.assertEqual(report.kinds(PREFIX + "x"), [sync.IO_ERROR])
        self.assertEqual(self.remove_all().removed, [PREFIX + "x"])

    def test_a_recorded_folder_whose_id_line_was_removed_is_kept_and_reported(self):
        self.skill("x")
        self.run_sync()
        skill_md = self.folder("x") / "SKILL.md"
        skill_md.write_text("---\nname: %sx\ndescription: Mine.\n---\nMine.\n" % PREFIX,
                            encoding="utf-8")
        report = self.remove_all()
        self.assertEqual((report.removed, report.kinds(PREFIX + "x")), ([], [sync.NO_ID]))
        self.assertTrue(skill_md.exists())

    def test_a_recorded_folder_the_user_emptied_is_removed(self):
        self.skill("x")
        self.run_sync()
        for entry in self.folder("x").iterdir():
            entry.unlink()  # SKILL.md included
        report = self.remove_all()
        self.assertEqual((report.removed, report.conflicts), ([PREFIX + "x"], []))
        self.assertFalse(self.folder("x").exists())
        self.assertEqual(self.all_rows(), [])

    def test_a_recorded_folder_that_is_not_the_one_written_is_left_with_its_rows(self):
        self.skill("x")
        self.run_sync()
        written, aside = self.folder("x"), self.skills / "aside"
        written.rename(aside)
        written.mkdir()  # empty, at its path: another folder (a reused checkout path)
        recorded = []  # type: list
        report = self.remove_all(lambda *kept: recorded.append(kept))
        self.assertEqual((report.removed, report.kinds(PREFIX + "x")), ([], [sync.NO_ID]))
        self.assertTrue(written.is_dir())
        self.assertEqual(recorded, [])  # never named as a folder the purge kept
        self.assertTrue(self.rows())  # the record of the folder, which is elsewhere now
        written.rmdir()
        aside.rename(written)  # back: it is the folder written again
        self.assertEqual(self.remove_all().removed, [PREFIX + "x"])
        self.assertEqual(self.all_rows(), [])

    def test_a_removal_of_a_folder_an_older_store_recorded_finishes_only_on_that_folder(self):
        item = self.skill("x")
        self.run_sync()
        self.conn.execute("UPDATE materialized SET ident = NULL")  # written before identities
        self.conn.commit()
        self.archive(item)
        with self.failing("rmdir"):  # stopped once its files went, before the folder
            self.assertEqual(self.run_sync().kinds(PREFIX + "x"), [sync.IO_ERROR])
        written = self.folder("x")
        written.rename(self.skills / "aside")
        written.mkdir()  # another folder at its path, with a copy of a file the skill had
        (written / "notes.md").write_text("notes for x", encoding="utf-8")
        report = self.run_sync()
        self.assertEqual((report.removed, report.kinds(PREFIX + "x")), ([], [sync.NO_ID]))
        self.assertEqual((written / "notes.md").read_text(encoding="utf-8"), "notes for x")

    def test_a_row_written_without_its_folder_record_keeps_the_one_stored(self):
        self.skill("x", files={"notes/a.md": "a"})
        self.run_sync()
        rows = materialized.Rows(self.conn, self.repo.id, self.repo.root)
        before = rows.get(materialized.DONE, PREFIX + "x")
        assert before is not None and before.ident is not None
        # A writer that does not know them, as an edit taking the folder over for a copy.
        rows.put(materialized.Row("s-000000000002", before.folder, before.hash, 2,
                                  before.files, materialized.DONE))
        [after] = materialized.done_rows(self.conn, self.repo.id, self.repo.root).values()
        self.assertEqual((after.item_id, after.dirs, after.ident),
                         ("s-000000000002", before.dirs, before.ident))

    def test_a_kept_folder_is_recorded_in_the_transaction_that_drops_its_row(self):
        self.skill("x")
        self.run_sync()
        (self.folder("x") / "mine.md").write_text("mine", encoding="utf-8")
        skills = sync.skills_dir_for(self.repo, self.home, self.user_skills)
        assert skills is not None
        real = materialized.Rows._delete
        for fails in ("record", "drop"):
            with self.subTest(fails=fails):
                def kept(record: sync.KeptFolder) -> None:
                    if fails == "record":
                        raise sqlite3.OperationalError("disk I/O error")
                    sync.record_purge_kept(self.conn, record)

                def delete(rows: Any, folder: str, states: Any) -> None:
                    if fails == "drop" and set(states) == set(materialized.STATES):
                        raise sqlite3.OperationalError("disk I/O error")  # the row drop
                    real(rows, folder, states)

                with mock.patch.object(materialized.Rows, "_delete", delete):
                    with self.assertRaises(sqlite3.Error):
                        sync.remove_all_learned(self.conn, self.env.paths, self.repo, self.home,
                                                self.user_skills, kept)
                self.assertTrue(self.all_rows())  # the row stays
                self.assertEqual(sync.purge_kept(self.conn), [])  # and no record outlives it
        named = []  # type: List[sync.KeptFolder]
        report = sync.remove_all_learned(self.conn, self.env.paths, self.repo, self.home,
                                         self.user_skills, named.append)
        folder, holder = os.lstat(str(self.folder("x"))), os.lstat(str(skills))
        self.assertEqual((report.kinds(PREFIX + "x"), named), ([sync.USER_FILES_KEPT], [
            sync.KeptFolder(skills / (PREFIX + "x"), (folder.st_dev, folder.st_ino),
                            (holder.st_dev, holder.st_ino))]))
        self.assertEqual(self.all_rows(), [])

    def test_a_folder_that_stays_is_recorded_when_the_lookup_of_its_skills_folder_fails(self):
        # `skills_dir_for` answers None on an error. A sync looks the folder up once, so that
        # one answer fails; the row of a folder that stays is never dropped without its record.
        db.meta_set(self.conn, sync.PURGE_STARTED, "1")  # a purge that has not finished
        item = self.skill("x")
        self.run_sync()
        (self.folder("x") / "mine.md").write_text("mine", encoding="utf-8")
        self.archive(item)
        answers = []  # type: List[Optional[Path]]

        def lookup(*args: Any) -> Optional[Path]:
            answers.append(None)
            return None

        with mock.patch.object(sync, "skills_dir_for", lookup):
            self.run_sync()
        self.assertEqual(answers, [None])  # the lookup ran, and answered None
        self.assertTrue(self.folder("x").is_dir())
        self.assertTrue([r for r in self.all_rows() if r[2] == PREFIX + "x"]
                        or self.folder("x") in [k.folder for k in sync.purge_kept(self.conn)])

    def test_a_removal_a_purge_left_is_recorded_when_a_sync_keeps_its_folder(self):
        skills = sync.skills_dir_for(self.repo, self.home, self.user_skills)
        assert skills is not None
        for started in (False, True):
            with self.subTest(started=started):
                self.skill("x")
                self.run_sync()
                rows = materialized.Rows(self.conn, self.repo.id, self.repo.root)
                rows.start_removal(rows.by_state[materialized.DONE][PREFIX + "x"])
                (self.folder("x") / "SKILL.md").unlink()  # the purge stopped mid-removal
                (self.folder("x") / "mine.md").write_text("mine", encoding="utf-8")
                if started:
                    db.meta_set(self.conn, sync.PURGE_STARTED, "1")
                report = self.run_sync()
                self.assertIn(sync.USER_FILES_KEPT, report.kinds(PREFIX + "x"))
                self.assertEqual([k.folder for k in sync.purge_kept(self.conn)],
                                 [skills / (PREFIX + "x")] if started else [])
                (self.folder("x") / "mine.md").unlink()
                self.folder("x").rmdir()

    def test_a_sync_that_drops_the_row_of_a_folder_that_stays_records_it_for_a_purge(self):
        skills = sync.skills_dir_for(self.repo, self.home, self.user_skills)
        assert skills is not None
        db.meta_set(self.conn, sync.PURGE_STARTED, "1")  # a purge that has not finished
        kept_for_id = self.skill("x")
        not_desired = self.skill("y")
        self.run_sync()
        skill_md = self.folder("x") / "SKILL.md"
        skill_md.write_text(skill_md.read_text(encoding="utf-8").replace(kept_for_id.id, "mine"),
                            encoding="utf-8")  # its id line is no longer the one recorded
        self.archive(not_desired)
        (self.folder("y") / "mine.md").write_text("mine", encoding="utf-8")
        self.run_sync()
        self.assertEqual(self.all_rows(), [])
        recorded = {k.folder: (k.identity, k.skills) for k in sync.purge_kept(self.conn)}
        holder = os.lstat(str(skills))
        for name in ("x", "y"):
            st = os.lstat(str(self.folder(name)))
            self.assertEqual(recorded.get(skills / (PREFIX + name)),
                             ((st.st_dev, st.st_ino), (holder.st_dev, holder.st_ino)))

    def test_a_repository_that_is_gone_is_nothing_to_do(self):
        self.skill("x")
        self.run_sync()
        missing = Repo(self.repo.id, self.repo.kind, self.repo.identity,
                       str(self.work / "gone"), self.repo.common_dir)
        report = sync.remove_all_learned(self.conn, self.env.paths, missing, self.home,
                                         self.user_skills)
        self.assertEqual((report.conflicts, report.busy), ([], False))


class LockTest(SyncCase):
    def lock_path(self):
        return self.env.paths.locks / ("repo-%s.lock" % self.repo.id)

    def test_sync_and_materialize_share_repo_lock(self):
        item = self.skill("x")
        self.run_sync()
        self.archive(item)
        self.skill("y")
        (self.folder("x") / "SKILL.md").unlink()  # a deletion that must not be acted on
        before_tree = snapshot(self.root)
        before_rows = self.all_rows()
        holder = Lock(self.lock_path(), 600.0)
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        report = self.run_sync()
        self.assertTrue(report.busy)
        self.assertEqual((report.written, report.removed, report.imported, report.tombstoned,
                          report.conflicts), ([], [], [], [], []))
        self.assertEqual(before_tree, snapshot(self.root))
        self.assertEqual(before_rows, self.all_rows())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0], 0)

    def test_lock_is_released_after_a_sync(self):
        self.skill("x")
        self.run_sync()
        self.assertFalse(self.lock_path().exists())
        self.assertFalse(self.run_sync().busy)

    def test_lock_is_released_when_the_sync_raises(self):
        self.skill("x")
        with mock.patch.object(items, "in_scope", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        self.assertFalse(self.lock_path().exists())

    def test_odd_repository_id_never_shapes_the_lock_path(self):
        self.skill("x", repos=["../../escape"])
        repo = Repo("../../escape", "path", "x", str(self.root), self.repo.common_dir)
        seen = []
        real = sync.Lock

        class Spy(real):
            def __init__(self, path, *args, **kwargs):
                seen.append(Path(path))
                super().__init__(path, *args, **kwargs)

        with mock.patch.object(sync, "Lock", Spy):
            report = self.run_sync(repo=repo)
        self.assertFalse(report.busy)
        self.assertEqual([p.parent for p in seen], [self.env.paths.locks])
        self.assertNotIn("..", seen[0].name)


class CheckoutPathTest(SyncCase):
    def test_a_checkout_path_that_is_not_utf8_is_written_and_listed_as_it_is(self):
        if os.name == "nt" or sys.platform == "darwin":
            self.skipTest("the filesystem requires valid names")
        name = os.fsdecode(b"proj-\xff")
        try:
            root = fake_repo(self.work / name, remote="https://example.test/acme/odd.git")
        except (OSError, UnicodeError):
            self.skipTest("the filesystem refuses the name")
        repo = resolve_repo(str(root))
        self.skill("x", repos=[repo.id], origin_repo=repo.id)
        self.assertEqual(self.run_sync(repo=repo).written, [PREFIX + "x"])
        self.assertIn((repo.id, os.path.realpath(str(root))), materialized.checkouts(self.conn))
        self.assertEqual(self.run_sync(repo=repo).written, [])  # the rows are found again


class MigrationTest(SyncCase):
    def to_version_2(self):
        """Rebuild `materialized` in its version-2 shape (no checkout columns)."""
        self.conn.executescript("""
            BEGIN;
            CREATE TABLE m2 (repo_id TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
              item_id TEXT NOT NULL, hash TEXT NOT NULL, version INTEGER NOT NULL,
              files TEXT NOT NULL DEFAULT '{}', scratch TEXT NOT NULL DEFAULT '[]',
              PRIMARY KEY (repo_id, folder, state));
            INSERT INTO m2 SELECT repo_id, folder, state, item_id, hash, version, files, scratch
              FROM materialized;
            DROP TABLE materialized;
            ALTER TABLE m2 RENAME TO materialized;
            PRAGMA user_version = 2;
            COMMIT;""")

    def test_rows_of_a_version_2_store_stay_owned_by_the_recorded_checkout(self):
        db.repo_put(self.conn, db.RepoRow(self.repo.id, self.repo.kind, self.repo.identity,
                                          self.repo.root, self.repo.common_dir))
        item = self.skill("x")
        self.run_sync()
        before = self.all_rows()
        self.to_version_2()
        db.migrate(self.conn)
        self.assertEqual(self.all_rows(), before)
        item.body += "\n2. Then check it."
        item.version += 1
        items.put(self.conn, item)
        report = self.run_sync()
        self.assertEqual((report.written, report.kinds()), ([PREFIX + "x"], []))
        self.archive(item)
        self.assertEqual(self.run_sync().removed, [PREFIX + "x"])

    def test_rows_from_before_the_made_folders_record_count_their_files_folders_as_made(self):
        item = self.skill("x", files={"notes/a.md": "a"})
        self.run_sync()
        self.conn.executescript("""
            BEGIN;
            CREATE TABLE m6 (repo_id TEXT NOT NULL, checkout TEXT NOT NULL,
              checkout_root TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
              item_id TEXT NOT NULL, hash TEXT NOT NULL, version INTEGER NOT NULL,
              files TEXT NOT NULL DEFAULT '{}', scratch TEXT NOT NULL DEFAULT '[]',
              PRIMARY KEY (repo_id, checkout, folder, state));
            INSERT INTO m6 SELECT repo_id, checkout, checkout_root, folder, state, item_id, hash,
              version, files, scratch FROM materialized;
            DROP TABLE materialized;
            ALTER TABLE m6 RENAME TO materialized;
            PRAGMA user_version = %d;
            COMMIT;""" % (db.DIRS_SINCE - 1))
        db.migrate(self.conn)
        [row] = materialized.done_rows(self.conn, self.repo.id, self.repo.root).values()
        self.assertIsNone(row.dirs)
        item.files = {}
        items.put(self.conn, item)
        self.assertEqual(self.run_sync().kinds(), [])
        self.assertFalse((self.folder("x") / "notes").exists())

    def test_rows_from_before_the_identity_record_get_it_from_a_folder_carrying_their_id(self):
        self.skill("x")
        emptied = self.skill("y")
        self.run_sync()
        self.conn.executescript("""
            BEGIN;
            CREATE TABLE m8 (repo_id TEXT NOT NULL, checkout TEXT NOT NULL,
              checkout_root TEXT NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL,
              item_id TEXT NOT NULL, hash TEXT NOT NULL, version INTEGER NOT NULL,
              files TEXT NOT NULL DEFAULT '{}', scratch TEXT NOT NULL DEFAULT '[]', dirs TEXT,
              PRIMARY KEY (repo_id, checkout, folder, state));
            INSERT INTO m8 SELECT repo_id, checkout, checkout_root, folder, state, item_id, hash,
              version, files, scratch, dirs FROM materialized;
            DROP TABLE materialized;
            ALTER TABLE m8 RENAME TO materialized;
            PRAGMA user_version = %d;
            COMMIT;""" % (db.IDENT_SINCE - 1))
        db.migrate(self.conn)
        done = materialized.done_rows(self.conn, self.repo.id, self.repo.root)
        self.assertEqual([r.ident for r in done.values()], [None, None])
        for entry in self.folder("y").iterdir():
            entry.unlink()  # emptied: nothing ties it to its row now
        self.archive(emptied)
        report = self.run_sync()
        self.assertEqual(report.kinds(PREFIX + "y"), [sync.NO_ID])
        self.assertTrue(self.folder("y").is_dir())
        st = self.folder("x").stat()
        done = materialized.done_rows(self.conn, self.repo.id, self.repo.root)
        self.assertEqual(done[PREFIX + "x"].ident, (st.st_dev, st.st_ino))


class NotLearningTest(SyncCase):
    def test_a_wipe_is_written_again_and_a_single_deletion_is_held(self):
        self.skill("x")
        self.skill("y")
        self.run_sync()
        for name in ("x", "y"):
            for path in self.folder(name).iterdir():
                path.unlink()
            self.folder(name).rmdir()
        report = sync.sync_repo(self.conn, self.env.paths, self.repo, CFG, self.home,
                                self.user_skills, "os:linux", learning=False)
        self.assertEqual(sorted(report.written), [PREFIX + "x", PREFIX + "y"])
        for path in self.folder("y").iterdir():
            path.unlink()
        self.folder("y").rmdir()
        report = sync.sync_repo(self.conn, self.env.paths, self.repo, CFG, self.home,
                                self.user_skills, "os:linux", learning=False)
        self.assertEqual((report.written, report.tombstoned), ([], []))
        self.assertFalse(self.folder("y").exists())
        self.assertEqual(len(items.in_scope(self.conn, self.repo.id, "skill")), 2)


@needs_fd
class TreeTest(unittest.TestCase):
    def tree(self, base: Path, rel: str):
        """sync._tree(base, rel) with (files, folders, the most folders open at once); fails
        when a folder it opened is left open."""
        live = set()  # type: set
        peak = [0]
        real_child, real_close = safedir.Dir.child, safedir.Dir.close

        def child(folder: safedir.Dir, name: str) -> Optional[safedir.Dir]:
            found = real_child(folder, name)
            if found is not None:
                live.add(found)
                peak[0] = max(peak[0], len(live))
            return found

        def close(folder: safedir.Dir) -> None:
            live.discard(folder)
            real_close(folder)

        with safedir.Dir.root(str(base)) as root, \
                mock.patch.object(safedir.Dir, "child", child), \
                mock.patch.object(safedir.Dir, "close", close):
            files, folders = sync._tree(root, rel)
        self.assertEqual(live, set())
        return files, folders, peak[0]

    def test_a_wide_tree_holds_one_open_folder_per_level(self):
        with temp_env() as env:
            base = env.home / "skill"
            names = ["d%d" % i for i in range(6)]
            for name in names:
                (base / "a" / name / "deep").mkdir(parents=True)
                (base / "a" / name / "deep" / "f.md").write_text("x", encoding="utf-8")
            files, folders, peak = self.tree(base, "a")
            self.assertEqual(files, {"a/%s/deep/f.md" % n for n in names})
            self.assertEqual(set(folders), {"a/" + n for n in names}
                             | {"a/%s/deep" % n for n in names})
            self.assertLessEqual(peak, 3)  # a, one of its folders, its deep: depth, not width

    def test_a_deep_chain_is_cut_at_the_cap_and_reported_as_an_entry(self):
        with temp_env() as env:
            base = env.home / "skill"
            chain = ["a"] + ["x"] * (sync._TREE_DEPTH + 3)
            base.joinpath(*chain).mkdir(parents=True)
            base.joinpath(*chain, "f.md").write_text("x", encoding="utf-8")
            (base / "a" / "f.md").write_text("x", encoding="utf-8")
            files, folders, peak = self.tree(base, "a")
            cut = "/".join(chain[:sync._TREE_DEPTH + 1])
            self.assertEqual(files, {cut, "a/f.md"})
            self.assertEqual(set(folders), {"/".join(chain[:n])
                                            for n in range(2, sync._TREE_DEPTH + 1)})
            self.assertLessEqual(peak, sync._TREE_DEPTH)  # bounded by the cap, not the chain
            owned = materialized.Row("id", "skill", sha("s"), 1, {"a/f.md": sha("x")}, "done")
            with safedir.Dir.root(str(base)) as root:
                with self.assertRaises(sync._Skip) as caught:  # the chain is not this code's
                    sync._under_the_way(root, owned, ["a/f.md"], {"a": b"y"})
            self.assertEqual(caught.exception.kind, sync.FOREIGN_FILE)


if __name__ == "__main__":
    unittest.main()
