"""Tests for `purge`."""

import errno
import io
import json
import os
import shutil
import socket
import stat
import time
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

from claudalyst import cli, db, lifetime, safedir, sync, upkeep_due
from claudalyst.config import Config
from claudalyst.identity import resolve_repo
from claudalyst.locks import Lock
from claudalyst.materialized import DONE, Row, Rows
from claudalyst.paths import ensure_dirs
from claudalyst.skillfile import content_hash, render_skill_md
from tests.cli_support import MoreCase, NO_USER_XATTRS, USER_XATTRS, needs_user_xattrs
from tests.helpers import fake_repo, fake_worktree, patch_shared


class PurgeTest(MoreCase):
    def test_confirmed_purge_of_an_older_store_skips_the_migration_backup(self):
        with closing(self.te.conn()) as conn:
            conn.execute("PRAGMA user_version = 10")
        with mock.patch.object(db, "_backup_before_migrate", side_effect=OSError(errno.ENOSPC, "disk full")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.te.paths.root.exists())

    def learned(self, repo: Path, repo_id: str, folder: str, item_id: str, id_in_file: str) -> Path:
        skill = repo / ".claude" / "skills" / folder
        skill.mkdir(parents=True)
        text = render_skill_md("x", "Use when testing", "## When to use\nAlways.", id_in_file, 1, False)
        (skill / "SKILL.md").write_text(text, encoding="utf-8")
        st = skill.stat()  # recorded as sync records the folder it writes
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(repo)).put(Row(
                item_id, folder, content_hash(text), 1, {"SKILL.md": content_hash(text)}, DONE,
                dirs=(), ident=(st.st_dev, st.st_ino)))
        return skill

    def recorded_repo(self) -> Tuple[Path, str]:
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        return repo, repo_id

    def named(self, out: str, part: str) -> List[str]:
        """The lines after `purged` that name `part`."""
        return [ln for ln in out.splitlines() if ln != "purged" and part in ln]

    def test_purge_needs_yes_and_touches_only_id_folders(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        ours = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        swapped = self.learned(repo, repo_id, "learned-swapped", "s-000000000002", "s-00000000ffff")
        lookalike = repo / ".claude" / "skills" / "learned-mine"
        lookalike.mkdir()
        (lookalike / "SKILL.md").write_text("---\nname: mine\ndescription: x\n---\nmine\n",
                                            encoding="utf-8")
        plain = repo / ".claude" / "skills" / "my-own"
        plain.mkdir()
        (plain / "SKILL.md").write_text("mine", encoding="utf-8")
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("/.claude/skills/learned-*/\n", encoding="utf-8")
        ignore = repo / ".gitignore"
        ignore.write_text("build/\n", encoding="utf-8")
        stray = self.te.paths.root / "notes-of-mine.txt"
        stray.write_text("keep", encoding="utf-8")

        self.assertEqual(self.run_cli("purge")[0], 1)
        self.assertEqual(self.run_cli("purge", "--no")[0], 2)
        self.assertTrue(ours.is_dir() and self.te.paths.db.exists())

        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(ours.exists())
        self.assertTrue(swapped.is_dir())  # the id in the file is not the recorded one
        self.assertTrue(lookalike.is_dir() and plain.is_dir())
        self.assertEqual(exclude.read_text(encoding="utf-8"), "/.claude/skills/learned-*/\n")
        self.assertEqual(ignore.read_text(encoding="utf-8"), "build/\n")
        self.assertFalse(self.te.paths.db.exists())
        self.assertFalse(self.te.paths.skills.exists())
        self.assertEqual(stray.read_text(encoding="utf-8"), "keep")

    def test_purge_removes_the_learned_folders_of_every_checkout(self):
        repo, repo_id = self.repo()
        wt = fake_worktree(repo, self.te.home / "wt")
        self.assertEqual(resolve_repo(str(wt)).id, repo_id)
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        main = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        other = self.learned(wt, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(main.exists() or other.exists())
        self.assertFalse(self.te.paths.db.exists())

    def test_a_file_changed_by_the_user_is_kept_with_its_folder(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        extra = skill / "notes.md"
        extra.write_text("mine", encoding="utf-8")  # not listed in the row
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(extra.read_text(encoding="utf-8"), "mine")

    def test_a_changed_skill_md_is_kept_and_named_by_purge(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        with open(str(skill / "SKILL.md"), "a", encoding="utf-8") as handle:
            handle.write("A line of my own.\n")
        changed = (skill / "SKILL.md").read_text(encoding="utf-8")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), changed)
        self.assertFalse(self.te.paths.db.exists())
        self.assertTrue([ln for ln in out.splitlines() if ln != "purged" and "learned-ours" in ln])

    def test_a_missing_checkout_is_skipped_and_named_by_purge(self):
        repo, repo_id = self.repo()
        wt = fake_worktree(repo, self.te.home / "wt")
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        main = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        other = self.learned(wt, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        away = self.te.home / "wt-away"
        wt.rename(away)  # unmounted or moved at purge time
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(main.exists())  # the present checkout is still cleaned
        self.assertFalse(self.te.paths.db.exists())
        lines = out.splitlines()
        self.assertIn("purged", lines)
        self.assertTrue([ln for ln in lines if ln != "purged" and "~/wt" in ln])
        self.assertFalse([ln for ln in lines if str(self.te.home) in ln])  # home shown as ~
        away.rename(wt)
        self.assertTrue(other.is_dir())  # left for the user to delete by hand

    def test_a_checkout_whose_rows_purge_could_not_reach_is_named(self):
        _, repo_id = self.recorded_repo()
        mount = self.te.home / "mnt"
        mount.mkdir()  # an unmounted mount point: the folder stays, empty
        with closing(self.te.conn()) as conn:
            for root, state in ((mount, DONE), (self.te.home / "gone-a", "pending"),
                                (self.te.home / "gone-b", "removing")):
                Rows(conn, repo_id, str(root)).put(Row("s-000000000001", "learned-ours", "h", 1,
                                                       {"SKILL.md": "h"}, state))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.db.exists())
        for root in ("~/mnt", "~/gone-a", "~/gone-b"):
            self.assertEqual(len(self.named(out, root)), 1, root)

    def test_a_folder_whose_id_line_was_removed_is_kept_and_named_by_purge(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        lines = (skill / "SKILL.md").read_text(encoding="utf-8").splitlines(True)
        (skill / "SKILL.md").write_text("".join(ln for ln in lines if "s-000000000001" not in ln),
                                        encoding="utf-8")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(skill.is_dir())
        self.assertTrue(self.named(out, "learned-ours"))

    def test_a_folder_that_is_not_a_store_is_never_touched(self):
        root = self.te.home / "mine"
        for name in ("logs", "skills", "archive"):
            (root / name).mkdir(parents=True)
            (root / name / "keep.txt").write_text("keep", encoding="utf-8")
        (root / "config.json").write_text("{}", encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(root)
        before = sorted(str(p) for p in root.rglob("*"))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: not-a-store"))
        self.assertEqual(sorted(str(p) for p in root.rglob("*")), before)

    def test_a_mistyped_home_with_files_is_used_but_never_purged(self):
        mine = self.te.home / "mine"
        (mine / "docs").mkdir(parents=True)
        (mine / "notes.txt").write_text("keep", encoding="utf-8")
        (mine / "docs" / "a.txt").write_text("keep", encoding="utf-8")
        (mine / "skills").mkdir()
        (mine / "skills" / "mine.md").write_text("keep", encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(mine)
        self.assertEqual(self.run_cli("review")[0], 0)  # the store works there ...
        self.assertTrue((mine / "state.db").exists())
        self.assertFalse((mine / ".claudalyst-store").exists())
        rc, out = self.run_cli("purge", "--yes")  # ... but is never purged
        self.assertEqual((rc, out.strip()), (1, "claudalyst: not-a-store"))
        for kept in ("notes.txt", "docs/a.txt", "skills/mine.md"):
            self.assertEqual((mine / kept).read_text(encoding="utf-8"), "keep")

    def test_purge_refuses_while_a_worker_or_upkeep_holds_a_lock(self):
        self.te.conn().close()
        held = [Lock(self.te.paths.locks / name, 600.0)
                for name in ("slot-0.lock", "slot-7.lock", upkeep_due.LOCK_NAME)]
        for lock in held:
            with self.subTest(lock=lock.path.name):
                self.assertTrue(lock.acquire())
                self.assertEqual(self.run_cli("purge", "--yes"),
                                 (1, "claudalyst: store-busy\n"))
                self.assertTrue(self.te.paths.db.exists())
                lock.release()
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.db.exists())

    def test_purge_marks_the_store_while_it_runs_and_writers_are_refused(self):
        self.te.conn().close()
        seen = []

        def during(ctx, conn, repo_id, root):
            seen.append((self.te.paths.purging.exists(), self.run_cli("pause")))
            return True

        row = [("repo", "/nowhere")]
        with patch_shared(cli, "checkouts", return_value=row), \
                mock.patch.object(cli, "_purge_checkout", during):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(seen, [(True, (1, "claudalyst: store-busy\n"))])
        self.assertFalse(self.te.paths.root.exists())

    def test_an_incomplete_purge_does_not_leave_writers_blocked(self):
        self.te.conn().close()
        with mock.patch.object(shutil, "rmtree", side_effect=OSError("denied")):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
        self.assertFalse(self.te.paths.purging.exists())

    def test_a_refused_purge_leaves_no_lock_behind(self):
        self.te.conn().close()
        busy = Lock(self.te.paths.locks / "slot-1.lock", 600.0)
        self.assertTrue(busy.acquire())
        self.addCleanup(busy.release)
        self.run_cli("purge", "--yes")
        self.assertEqual(sorted(p.name for p in self.te.paths.locks.iterdir()),
                         ["slot-1.lock"])

    def test_purge_refuses_while_another_process_holds_the_store_shared(self):
        self.te.conn().close()
        folder = lifetime.lock_dir(self.te.paths)
        folder.mkdir()
        holder = folder / "shared-other.lock"
        holder.write_text(json.dumps({"host": socket.gethostname(), "pid": os.getppid(),
                                      "time": time.time(), "token": "t"}), encoding="utf-8")
        with mock.patch.object(lifetime, "WAIT_S", 0.1):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertTrue(self.te.paths.db.exists())
        holder.unlink()
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.root.exists() or folder.exists())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_purge_through_a_link_waits_for_a_hold_taken_through_the_real_path(self):
        self.te.conn().close()
        link = self.te.home / "link-store"
        link.symlink_to(self.te.paths.root, target_is_directory=True)
        folder = lifetime.lock_dir(self.te.paths)  # a hold another process took by the real path
        folder.mkdir()
        (folder / "shared-other.lock").write_text(json.dumps({
            "host": socket.gethostname(), "pid": os.getppid(), "time": time.time(),
            "token": "t"}), encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(link)
        with mock.patch.object(lifetime, "WAIT_S", 0.1):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertTrue(self.te.paths.db.exists())

    def test_a_command_that_cannot_publish_its_hold_does_not_touch_the_store(self):
        self.te.conn().close()
        before = self.te.paths.config.exists()
        failing = OSError(28, "No space left on device")
        with mock.patch.object(lifetime.Lock, "acquire", side_effect=failing):
            self.assertEqual(self.run_cli("config", "set", "git_exclude", "off"),
                             (1, "claudalyst: store-busy\n"))
        self.assertEqual(self.te.paths.config.exists(), before)

    def test_a_failed_database_removal_keeps_the_store_and_its_notices_for_a_retry(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        (skill / "notes.md").write_text("mine", encoding="utf-8")  # kept for the user's file
        real = cli._unlink
        failed = []

        def unlink(path):
            if path == self.te.paths.db and not failed:
                failed.append(path)
                raise PermissionError(13, "denied")
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes"),
                             (1, "claudalyst: purge-incomplete\n"))
        self.assertTrue(cli._is_store(self.te.paths) and self.te.paths.db.exists())
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(skill.is_dir())
        self.assertEqual(len(self.named(out, "learned-ours")), 1)  # the retry still names it

    def kept_and_removed(self) -> Tuple[Path, Path, str]:
        """learned-a, kept for a file of the user's, and learned-b, removed; and the repo id."""
        repo, repo_id = self.recorded_repo()
        kept = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        (kept / "notes.md").write_text("mine", encoding="utf-8")
        other = self.learned(repo, repo_id, "learned-b", "s-000000000002", "s-000000000002")
        return kept, other, repo_id

    def test_uninstall_purge_finishes_the_record_after_the_store_root_went(self):
        from claudalyst import lifecycle
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(cli, "_say_left", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        self.assertFalse(self.te.paths.root.exists())
        record = cli._left_path(self.te.paths)
        self.assertTrue(record.is_file())
        with mock.patch.object(lifecycle, "uninstall") as uninstall:
            rc, out = self.run_cli("uninstall", "--purge", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.named(out, kept.name))
        self.assertFalse(record.exists())
        uninstall.assert_called_once()

    def test_a_purge_stopped_right_after_keeping_a_folder_names_it_when_one_finishes(self):
        kept, other, _ = self.kept_and_removed()
        real = sync._remove_folder

        def remove(skills: Any, rows: Any, name: str, *rest: Any) -> bool:
            if name == other.name:
                raise KeyboardInterrupt  # after learned-a's row was dropped
            return real(skills, rows, name, *rest)

        with mock.patch.object(sync, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists() or other.exists())
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_sidecar_that_cannot_go_keeps_the_database_and_its_notices(self):
        kept, _, repo_id = self.kept_and_removed()
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(self.te.home / "gone")).put(
                Row("s-000000000003", "learned-c", "h", 1, {"SKILL.md": "h"}, DONE))
        wal = Path(str(self.te.paths.db) + "-wal")
        real = cli._unlink
        failed = []  # type: List[Path]

        def unlink(path: Path) -> None:
            if path == wal and not failed:
                failed.append(path)
                raise PermissionError(13, "denied")
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes"),
                             (1, "claudalyst: purge-incomplete\n"))
        self.assertTrue(cli._is_store(self.te.paths) and self.te.paths.db.exists())
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)
        self.assertEqual(len(self.named(out, "~/gone")), 1)

    def test_a_late_removal_failure_keeps_the_store_and_its_notices_for_a_retry(self):
        for entry in ("marker", "purging"):
            with self.subTest(failing=entry):
                kept, _, _ = self.kept_and_removed()
                failing = getattr(self.te.paths, entry)
                real = cli._unlink

                def unlink(path: Path, failing: Path = failing) -> None:
                    if path == failing:
                        raise PermissionError(13, "denied")
                    real(path)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertFalse(self.te.paths.root.exists())
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def test_a_kept_folder_whose_checkout_went_before_the_retry_names_the_checkout(self):
        # Nothing at its path, another checkout there, or one with a same-named folder.
        for theirs in (None, "", "learned-a"):
            with self.subTest(theirs=theirs):
                kept, _, _ = self.kept_and_removed()
                real = cli._unlink

                def unlink(path: Path) -> None:
                    if path == self.te.paths.db:
                        raise PermissionError(13, "denied")
                    real(path)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
                repo, moved = kept.parent.parent.parent, self.te.home / "moved"
                repo.rename(moved)
                if theirs is not None:
                    other = fake_repo(repo, remote="https://example.test/org/other.git")
                    (other / ".claude" / "skills" / theirs).mkdir(parents=True)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertEqual(len(self.named(out, "~/proj")), 1)
                self.assertTrue((moved / ".claude" / "skills" / "learned-a" / "notes.md").exists())
                if theirs:
                    self.assertTrue((repo / ".claude" / "skills" / theirs).is_dir())
                for checkout in (repo, moved):
                    shutil.rmtree(str(checkout), ignore_errors=True)
                ensure_dirs(self.te.paths)

    def test_a_kept_folder_is_named_whichever_lookup_of_its_skills_folder_fails(self):
        # `skills_dir_for` answers None on an error: the kept folder is still named, on its own
        # line or on its checkout's.
        real = sync.skills_dir_for
        failing = 0
        calls = []  # type: List[int]
        while not failing or len(calls) > failing:  # until a purge makes no later lookup
            failing += 1
            with self.subTest(failing=failing):
                kept, _, _ = self.kept_and_removed()
                calls = []

                def lookup(*args: Any, failing: int = failing) -> Optional[Path]:
                    calls.append(1)
                    return None if len(calls) == failing else real(*args)

                with mock.patch.object(sync, "skills_dir_for", lookup):
                    rc, out = self.run_cli("purge", "--yes")
                self.assertGreaterEqual(len(calls), failing)  # the failure was met
                self.assertEqual(rc, 0)
                self.assertTrue((kept / "notes.md").exists())
                self.assertEqual(len(self.named(out, "~/proj")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def test_a_purge_killed_after_its_database_went_is_finished_by_its_retry(self):
        for stop in ("killed", "unrecorded"):
            with self.subTest(stop=stop):
                if stop == "killed" and not USER_XATTRS:  # only its retry identifies the root
                    self.skipTest(NO_USER_XATTRS)
                kept, _, _ = self.kept_and_removed()
                real = cli._unlink

                def unlink(path: Path) -> None:
                    real(path)
                    if path == self.te.paths.db:
                        raise KeyboardInterrupt  # before the root went or anything was named

                def unwritable(path: Path, text: str) -> None:
                    raise OSError(28, "no space left")

                if stop == "killed":
                    with mock.patch.object(cli, "_unlink", unlink):
                        with self.assertRaises(KeyboardInterrupt):
                            self.run_cli("purge", "--yes")
                else:  # what it leaves cannot be recorded: nothing that marks the store goes
                    with mock.patch.object(cli.removal, "atomic_write_text", unwritable):
                        self.assertEqual(self.run_cli("purge", "--yes"),
                                         (1, "claudalyst: purge-incomplete\n"))
                    self.assertTrue(cli._is_store(self.te.paths))
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertFalse(self.te.paths.root.exists())
                self.assertFalse(lifetime.lock_dir(self.te.paths).exists())  # nothing beside
                self.assertTrue(kept.is_dir())
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def killed_after_the_database(self) -> None:
        """Run a purge that is killed right after the store's database, and then its `locks`
        folder, were removed."""
        real = cli._remove_folder

        def remove(folder: Path) -> bool:
            done = real(folder)
            if folder == self.te.paths.locks:
                self.assertFalse(self.te.paths.db.exists())
                raise KeyboardInterrupt
            return done

        with mock.patch.object(cli, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")

    def tree(self, top: Path) -> Dict[str, Any]:
        """Every entry under `top`, links not followed: relative path -> its content (a file's
        bytes, a link's target, None for a folder)."""
        found = {}  # type: Dict[str, Any]
        for folder, subfolders, files in os.walk(str(top)):
            for name in subfolders + files:
                path = Path(folder) / name
                found[str(path.relative_to(top))] = (
                    ("link", os.readlink(str(path))) if path.is_symlink()
                    else None if path.is_dir() else path.read_bytes())
        return found

    @needs_user_xattrs
    def test_a_record_beside_a_folder_that_is_not_a_store_never_makes_it_one(self):
        root = self.te.paths.root
        behind = self.te.home / "behind"  # what the link reaches, which stays as it is

        def mine_in(entry: Path) -> None:
            entry.mkdir()
            (entry / "mine.txt").write_text("mine", encoding="utf-8")

        def link(entry: Path) -> None:
            behind.mkdir()
            (behind / "sentinel.txt").write_text("sentinel", encoding="utf-8")
            entry.symlink_to(behind)

        def config(entry: Path) -> None:
            self.te.paths.config.write_text("{}", encoding="utf-8")

        for name, put in (("a file in a store folder", mine_in), ("a link", link),
                          ("a configuration", config)):
            with self.subTest(case=name):
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                (root / "notes.txt").write_text("notes", encoding="utf-8")  # the user's folder
                put(self.te.paths.logs)
                before = (self.tree(root), self.tree(behind) if behind.exists() else None)
                for _ in range(2):
                    rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual((rc, out.splitlines()[-1]),
                                     (1, "claudalyst: purge-incomplete"))
                    self.assertFalse(cli._is_store(self.te.paths))
                    self.assertEqual((self.tree(root), self.tree(behind) if behind.exists()
                                      else None), before)  # nothing touched, contents included
                    self.assertTrue(record.exists())
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                shutil.rmtree(str(record.parent))
                if self.te.paths.logs.is_symlink():
                    self.te.paths.logs.unlink()
                    shutil.rmtree(str(behind))
                shutil.rmtree(str(root))
                ensure_dirs(self.te.paths)

    @needs_user_xattrs
    def test_a_retry_removes_only_the_empty_store_folders_a_killed_purge_left(self):
        for extra in (None, "notes.txt"):
            with self.subTest(extra=extra):
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                self.te.paths.jobs_pending.mkdir(parents=True)  # empty folders only
                self.te.paths.logs.mkdir()
                if extra is not None:
                    (self.te.paths.root / extra).write_text("mine", encoding="utf-8")
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                self.assertFalse(lifetime.lock_dir(self.te.paths).exists())
                left = (sorted(os.listdir(str(self.te.paths.root)))
                        if self.te.paths.root.exists() else [])
                self.assertEqual(left, [] if extra is None else [extra])
                shutil.rmtree(str(kept.parent.parent.parent))
                if self.te.paths.root.exists():
                    shutil.rmtree(str(self.te.paths.root))
                ensure_dirs(self.te.paths)

    def killed_before_the_locks(self) -> None:
        """Run a purge that is killed right after the store's database went, before its `locks`
        folder did."""
        real = cli._remove_folder

        def remove(folder: Path) -> bool:
            if folder == self.te.paths.locks:
                raise KeyboardInterrupt
            return real(folder)

        with mock.patch.object(cli, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        self.assertFalse(self.te.paths.db.exists())

    def opened_by_a_hook(self) -> None:
        """What a hook does to the store before it records anything (`hook._store`)."""
        ensure_dirs(self.te.paths)
        with closing(db.connect(self.te.paths.db, 1.0)) as conn:
            db.migrate(conn, upgrade=False)

    @needs_user_xattrs
    def test_a_store_a_hook_opens_after_a_killed_purge_holds_the_retry_until_deleted(self):
        kept, _, _ = self.kept_and_removed()
        self.killed_before_the_locks()
        self.opened_by_a_hook()
        self.assertFalse(cli._is_store(self.te.paths))  # the folder held `locks`: never marked
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.splitlines()[-1]), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.db.exists())
        shutil.rmtree(str(self.te.paths.root))  # as the `left ...` line asks
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(lifetime.lock_dir(self.te.paths).exists())
        self.assertEqual(len(self.named(out, "learned-a")), 1)
        self.assertTrue(kept.is_dir())

    @needs_user_xattrs
    def test_a_retry_never_calls_purged_a_root_that_holds_a_database(self):
        # The root also holds the user's file, so the hook's store is not marked; or the root
        # is not known to be the purged one.
        root = self.te.paths.root
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"

        def theirs() -> None:
            (root / "notes.txt").write_text("mine", encoding="utf-8")

        def unidentified() -> None:
            text = json.loads(record.read_text(encoding="utf-8"))
            text["token"] = "0" * 32
            record.write_text(json.dumps(text), encoding="utf-8")

        for change in (theirs, unidentified):
            with self.subTest(case=change.__name__):
                kept, _, _ = self.kept_and_removed()
                self.killed_before_the_locks()
                change()
                self.opened_by_a_hook()
                self.assertFalse(cli._is_store(self.te.paths))
                for _ in range(2):
                    rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual((rc, out.splitlines()[-1]),
                                     (1, "claudalyst: purge-incomplete"))
                    self.assertTrue(self.te.paths.db.exists() and record.exists())
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                shutil.rmtree(str(record.parent))
                shutil.rmtree(str(root))
                ensure_dirs(self.te.paths)

    @needs_user_xattrs
    def test_a_retry_removes_the_lock_files_a_killed_purge_left(self):
        # Only Claudalyst's own lock names, matched whole; a file a lock left beside its own
        # (a `.release` or an `.aside-` copy) may be the user's and holds the retry.
        for extra in (None, "notes.txt", "poetry.lock", "account-mine.lock", "config.lock\n",
                      "slot-0001.lock", "slot-2.lock",
                      "config.lock.aside-0123456789abcdef",
                      "repo-0123456789abcdef.lock.%s.release" % ("0" * 32)):
            with self.subTest(extra=extra):
                kept, _, _ = self.kept_and_removed()
                self.killed_before_the_locks()
                locks = self.te.paths.locks
                for name in ("account-0123456789abcdef.lock", "repo-0123456789abcdef.lock",
                             "slot-1.lock", "config.lock", "upkeep.lock"):
                    (locks / name).write_text("{}", encoding="utf-8")
                if extra is not None:
                    (locks / extra).write_text("mine", encoding="utf-8")
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0 if extra is None else 1)
                self.assertEqual(self.te.paths.root.exists(), extra is not None)
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                shutil.rmtree(str(lifetime.lock_dir(self.te.paths)), ignore_errors=True)
                shutil.rmtree(str(self.te.paths.root), ignore_errors=True)
                ensure_dirs(self.te.paths)

    def test_a_retry_leaves_a_root_it_cannot_identify_as_the_purged_one(self):
        # The folder at the store's path now is not the one the stopped purge was removing
        # (moved and replaced, or deleted and made again with the old identity, as a reused
        # inode number gives it, directly or behind a link), or the record names no identity.
        root = self.te.paths.root
        real = self.te.home / "real-store"
        moved = self.te.home / "moved-store"

        def rewrite(change: Callable[[Dict[str, Any]], None]) -> None:
            record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
            text = json.loads(record.read_text(encoding="utf-8"))
            change(text)
            record.write_text(json.dumps(text), encoding="utf-8")

        def replaced() -> None:
            root.rename(moved)
            root.mkdir()

        def replaced_behind_the_link() -> None:
            real.rename(moved)
            real.mkdir()

        def made_again() -> None:
            shutil.rmtree(str(root))
            root.mkdir()
            rewrite(lambda t: t.update(root=list(cli._root_identity(root))))

        def made_again_behind_the_link() -> None:
            shutil.rmtree(str(real))
            real.mkdir()
            rewrite(lambda t: t.update(root=list(cli._root_identity(root))))

        def link_whose_folder_went() -> None:
            shutil.rmtree(str(real))

        def unrecorded() -> None:
            def drop(text: Dict[str, Any]) -> None:
                del text["root"], text["token"]
            rewrite(drop)

        cases = [(False, replaced), (False, made_again), (False, unrecorded)]
        if os.name != "nt":
            cases += [(True, replaced_behind_the_link), (True, made_again_behind_the_link),
                      (True, link_whose_folder_went)]
        for linked, change in cases:
            with self.subTest(case=change.__name__):
                if linked:
                    root.rename(real)
                    root.symlink_to(real, target_is_directory=True)
                record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                change()
                if root.is_dir():
                    self.te.paths.logs.mkdir(exist_ok=True)  # store-shaped: an empty folder
                before = self.tree(root)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.lexists(str(root)))
                self.assertEqual(self.tree(root), before)  # nothing at the path touched
                self.assertTrue(self.named(out, "~/" + root.name))  # the user is told
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                self.assertFalse(record.exists())
                shutil.rmtree(str(kept.parent.parent.parent))
                for path in (root, real, moved):
                    if path.is_symlink():
                        path.unlink()
                    elif path.exists():
                        shutil.rmtree(str(path))
                ensure_dirs(self.te.paths)

    def test_a_store_made_again_at_the_path_is_purged_and_the_moved_one_is_left(self):
        # The stopped purge's root was moved away and a store made at its path since: the retry
        # purges that store as any purge does, still names what the stopped purge kept, and
        # touches nothing in the moved folder.
        root, moved = self.te.paths.root, self.te.home / "moved-store"
        kept, _, _ = self.kept_and_removed()
        self.killed_after_the_database()
        root.rename(moved)
        ensure_dirs(self.te.paths)
        before = self.tree(moved)
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(root.exists())
        self.assertEqual(self.tree(moved), before)
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_retry_leaves_a_root_whose_folder_could_not_be_marked(self):
        # A file system without extended attributes: the retry cannot identify the root.
        root = self.te.paths.root
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(os, "setxattr", create=True,
                               side_effect=OSError(errno.ENOTSUP, "not supported")):
            self.killed_after_the_database()
        self.te.paths.logs.mkdir()  # store-shaped: an empty store folder
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(self.te.paths.logs.is_dir())
        self.assertTrue(self.named(out, "~/" + root.name))
        self.assertFalse(record.exists())
        self.assertTrue(kept.is_dir())

    @needs_user_xattrs
    def test_a_retry_that_cannot_check_the_root_refuses_and_keeps_its_record(self):
        kept, _, _ = self.kept_and_removed()
        self.killed_after_the_database()
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        with mock.patch.object(cli, "_root_is_recorded",
                               side_effect=PermissionError(13, "denied")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.splitlines()[-1]), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.root.is_dir() and record.exists())
        self.assertEqual(len(self.named(out, "learned-a")), 1)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)  # checkable again: it finishes
        self.assertFalse(self.te.paths.root.exists() or record.exists())
        self.assertTrue(kept.is_dir())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_store_root_that_can_never_be_removed_is_named_and_the_purge_ends(self):
        # Its parent folder does not allow it: the plain root, or the link to a linked store.
        # In the purge itself, or in the retry of one killed after its database went.
        root = self.te.paths.root
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        real_rmdir, real_unlink = Path.rmdir, Path.unlink

        def denied(real: Callable[..., None]) -> Callable[..., None]:
            def call(path: Path, *args: Any) -> None:
                if str(path) == str(root):
                    raise PermissionError(13, "denied")
                real(path, *args)
            return call

        for linked in (False, True):
            for stop in ("purge", "retry"):
                with self.subTest(linked=linked, stop=stop):
                    if stop == "retry" and not USER_XATTRS:  # only a retry identifies the root
                        self.skipTest(NO_USER_XATTRS)
                    target = self.te.home / "real-store"
                    if linked:
                        root.rename(target)
                        root.symlink_to(target, target_is_directory=True)
                        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                    kept, _, _ = self.kept_and_removed()
                    if stop == "retry":
                        self.killed_after_the_database()
                    with mock.patch.object(Path, "rmdir", denied(real_rmdir)), \
                            mock.patch.object(Path, "unlink", denied(real_unlink)):
                        rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                    self.assertEqual(len(self.named(out, "~/" + root.name)), 1)  # for the user
                    self.assertFalse(record.exists())  # named: nothing is left to finish
                    self.assertEqual(self.run_cli("purge", "--yes")[1].strip(),
                                     "claudalyst: not-a-store")  # it ended
                    shutil.rmtree(str(kept.parent.parent.parent))
                    if linked:
                        self.assertFalse(target.exists())
                        root.unlink()
                    ensure_dirs(self.te.paths)

    def test_a_record_beside_the_store_that_cannot_be_read_refuses_and_is_kept(self):
        def garbled(record: Path) -> Any:
            record.write_text("{not json", encoding="utf-8")
            return ExitStack()

        def malformed(record: Path) -> Any:
            record.write_text(json.dumps({"kept": [7], "missing": []}), encoding="utf-8")
            return ExitStack()

        def unreadable(record: Path) -> Any:
            real = open

            def fake(file: Any, *args: Any, **kwargs: Any) -> Any:
                if str(file) == str(record):
                    raise OSError(5, "Input/output error")
                return real(file, *args, **kwargs)

            return mock.patch("builtins.open", fake)

        for store in (False, True):
            for name, spoil in (("garbled", garbled), ("malformed", malformed),
                                ("unreadable", unreadable)):
                with self.subTest(store=store, record=name):
                    kept, _, _ = self.kept_and_removed()
                    self.killed_after_the_database()
                    record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                    text = record.read_text(encoding="utf-8")
                    if store:  # a fresh store made in the emptied root meanwhile
                        ensure_dirs(self.te.paths)
                        self.assertTrue(cli._is_store(self.te.paths))
                    with spoil(record):
                        self.assertEqual(self.run_cli("purge", "--yes"),
                                         (1, "claudalyst: purge-incomplete\n"))
                    self.assertTrue(record.exists())
                    self.assertEqual(cli._is_store(self.te.paths), store)
                    record.write_text(text, encoding="utf-8")  # readable again
                    rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                    self.assertFalse(record.exists())
                    shutil.rmtree(str(kept.parent.parent.parent))
                    ensure_dirs(self.te.paths)

    def test_a_purge_stopped_after_its_database_went_still_names_what_it_left(self):
        kept, _, repo_id = self.kept_and_removed()
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(self.te.home / "gone")).put(
                Row("s-000000000003", "learned-c", "h", 1, {"SKILL.md": "h"}, DONE))
        real = cli._unlink

        def unlink(path: Path) -> None:
            real(path)
            if path == self.te.paths.marker:  # a writer that does not hold the store lock
                self.te.paths.logs.mkdir(exist_ok=True)

        with mock.patch.object(cli, "_unlink", unlink):
            rc, first = self.run_cli("purge", "--yes")
        self.assertEqual((rc, first.splitlines()[-1]), (1, "claudalyst: purge-incomplete"))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(kept.is_dir())
        for run in (first, out):  # named when it stopped, and by the purge that finished
            self.assertTrue(self.named(run, "learned-a"))
            self.assertTrue(self.named(run, "~/gone"))

    def test_a_kept_folder_deleted_after_a_refused_purge_is_not_named(self):
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(lifetime.ExclusiveHold, "confirm", lambda hold: False):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        for entry in kept.iterdir():
            entry.unlink()
        kept.rmdir()  # the user deletes it by hand
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_kept_folder_is_named_only_while_there_and_recorded_by_no_row(self):
        repo, repo_id = self.recorded_repo()
        skills = repo / ".claude" / "skills"
        again = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        mine, emptied, other, unknown = (skills / n for n in (
            "learned-k", "learned-e", "learned-o", "learned-u"))
        for folder in (mine, emptied, other, unknown):
            folder.mkdir()
        (mine / "notes.md").write_text("mine", encoding="utf-8")
        gone, elsewhere = skills / "learned-z", skills / "learned-m"

        def identity(folder: Path) -> Tuple[int, int]:
            st = os.lstat(str(folder))
            return st.st_dev, st.st_ino

        holder = identity(skills)
        with closing(self.te.conn()) as conn:
            for folder in (again, mine, emptied):
                sync.record_purge_kept(conn, sync.KeptFolder(folder, identity(folder), holder))
            sync.record_purge_kept(conn, sync.KeptFolder(gone, (0, 0), holder))
            dev, ino = identity(other)
            sync.record_purge_kept(conn, sync.KeptFolder(other, (dev, ino + 1), holder))
            sync.record_purge_kept(conn, sync.KeptFolder(unknown, None))
            # Kept in a skills folder that is not the one at that path now.
            sync.record_purge_kept(conn, sync.KeptFolder(elsewhere, (0, 0),
                                                         (holder[0], holder[1] + 1)))
            named, missing = cli._still_kept(conn)
        self.assertEqual(([k.folder for k in named], missing), ([mine, unknown], [repo]))
        self.assertFalse(emptied.exists())  # the user emptied it: removed, as a removal does
        self.assertTrue(other.is_dir() and unknown.is_dir())  # not known to be the kept one

    def test_a_folder_made_where_a_kept_one_was_is_left_alone(self):
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(lifetime.ExclusiveHold, "confirm", lambda hold: False):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        kept.rename(kept.parent / "aside")
        kept.mkdir()  # a distinct empty folder at the path the purge kept
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(kept.is_dir())
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_checkout_path_that_holds_another_repository_now_is_skipped(self):
        repo = fake_repo(self.te.home / "proj")  # known by its path: no commit, no remote
        found = resolve_repo(str(repo))
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=found.id, kind=found.kind, identity=found.stored_identity, root=str(repo),
                common_dir=str(repo / ".git")))
        self.learned(repo, found.id, "learned-ours", "s-000000000001", "s-000000000001")
        repo.rename(self.te.home / "moved")
        fake_repo(repo)  # another new repository at that path: the same identity
        theirs = repo / ".claude" / "skills" / "learned-ours"
        theirs.mkdir(parents=True)  # empty, the other repository's own
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(theirs.is_dir())
        self.assertEqual(len(self.named(out, "~/proj")), 1)

    def test_a_checkout_whose_repository_identity_changed_is_still_purged(self):
        repo, repo_id = self.recorded_repo()
        ours = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        config = repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8").replace("org/proj", "org/renamed"),
                          encoding="utf-8")  # its remote was changed
        self.assertNotEqual(resolve_repo(str(repo)).id, repo_id)
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out), (0, "purged\n"))
        self.assertFalse(ours.exists())

    def test_a_kept_folder_the_user_emptied_before_the_retry_is_removed_and_not_named(self):
        kept, other, _ = self.kept_and_removed()
        real = sync._remove_folder

        def remove(skills: Any, rows: Any, name: str, *rest: Any) -> bool:
            if name == other.name:
                raise KeyboardInterrupt  # after learned-a was kept and recorded
            return real(skills, rows, name, *rest)

        with mock.patch.object(sync, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        (kept / "notes.md").unlink()
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(kept.exists())
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_removal_a_stopped_purge_left_and_a_sync_settled_is_named_by_the_retry(self):
        kept, other, repo_id = self.kept_and_removed()
        real = sync.remove_recorded

        def interrupted(fdir: Any, files: Any, *rest: Any) -> Any:
            real(fdir, files, *rest)
            raise KeyboardInterrupt  # the row is `removing`, its SKILL.md gone

        with mock.patch.object(sync, "remove_recorded", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        repo = kept.parent.parent.parent
        with closing(self.te.conn()) as conn:  # the next hook's sync, before the retry
            report = sync.sync_repo(
                conn, self.te.paths, cli._checkout_repo(conn, repo_id, str(repo)),
                Config(), self.te.home, self.te.home / ".claude" / "skills", "os:linux")
        self.assertIn(sync.USER_FILES_KEPT, report.kinds(kept.name))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists() or other.exists())
        self.assertTrue((kept / "notes.md").exists())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_recorded_folder_the_user_emptied_is_removed_and_not_named(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        (skill / "SKILL.md").unlink()
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(skill.exists())
        self.assertEqual(self.named(out, "learned-a"), [])

    @unittest.skipUnless(safedir.USE_FD, "needs descriptor-relative steps")
    def test_an_emptied_kept_folder_is_removed_where_it_was_checked(self):
        repo, _ = self.recorded_repo()
        skills = repo / ".claude" / "skills"
        (skills / "learned-a").mkdir(parents=True)  # a kept folder the user emptied
        decoy = self.te.home / "decoy"
        (decoy / "learned-a").mkdir(parents=True)
        real = stat.S_ISDIR
        swapped = []  # type: List[bool]

        def isdir(mode: int) -> bool:
            if not swapped:  # the skills folder is swapped for a link after the check
                swapped.append(True)
                skills.rename(repo / "moved")
                skills.symlink_to(decoy, target_is_directory=True)
            return real(mode)

        st = os.lstat(str(skills / "learned-a"))
        with mock.patch.object(stat, "S_ISDIR", isdir):
            self.assertTrue(cli._removed_if_empty(skills / "learned-a", (st.st_dev, st.st_ino)))
        self.assertTrue((decoy / "learned-a").is_dir())
        self.assertFalse((repo / "moved" / "learned-a").exists())

    def test_purge_holds_the_store_exclusively_through_its_final_step(self):
        self.te.conn().close()
        seen = []
        real = cli._unlink

        def unlink(path):
            if path == self.te.paths.marker:
                seen.append(lifetime.acquire_shared(self.te.paths))
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(seen, [None])

    def test_a_store_entry_that_reappears_leaves_a_store_a_later_purge_recognizes(self):
        real = cli._unlink
        for moment in (self.te.paths.config, self.te.paths.marker):
            with self.subTest(moment=moment.name):
                self.te.conn().close()

                def unlink(path, moment=moment):
                    real(path)
                    if path == moment:  # a writer that does not hold the store lock
                        self.te.paths.logs.mkdir(exist_ok=True)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes"),
                                     (1, "claudalyst: purge-incomplete\n"))
                self.assertTrue(self.te.paths.marker.exists() and self.te.paths.db.exists())
                self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
                self.assertFalse(self.te.paths.root.exists())
                ensure_dirs(self.te.paths)

    def test_a_fresh_store_is_purged_completely(self):
        fresh = self.te.home / "fresh"
        self.te.env["CLAUDALYST_HOME"] = str(fresh)
        self.assertEqual(self.run_cli("review")[0], 0)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(fresh.exists())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_purge_through_a_linked_home_removes_the_real_root_and_the_link(self):
        real = self.te.home / "elsewhere" / "real-store"  # not beside the link
        real.mkdir(parents=True)
        link = self.te.home / "link-store"
        link.symlink_to(real, target_is_directory=True)
        self.te.env["CLAUDALYST_HOME"] = str(link)
        self.assertEqual(self.run_cli("review")[0], 0)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(real.exists())
        self.assertFalse(link.is_symlink())
        self.assertEqual(os.listdir(str(real.parent)), [])  # no record left beside it

    def test_a_store_that_only_init_or_config_set_created_is_purged(self):
        for first in (("init",), ("config", "set", "edits_confirm", "propose")):
            with self.subTest(first=first):
                fresh = self.te.home / ("fresh-" + first[0])
                self.te.env["CLAUDALYST_HOME"] = str(fresh)
                self.assertEqual(self.run_cli(*first)[0], 0)
                self.assertFalse((fresh / "state.db").exists())
                self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
                self.assertFalse(fresh.exists())

    def test_a_folder_without_the_marker_is_not_a_store_even_with_the_store_folders(self):
        self.te.conn().close()  # a database that records no purge
        self.te.paths.marker.unlink()
        self.assertEqual(self.run_cli("purge", "--yes")[1].strip(), "claudalyst: not-a-store")
        self.assertTrue(self.te.paths.logs.is_dir() and self.te.paths.db.exists())

    def test_a_failed_removal_is_incomplete_and_keeps_the_database(self):
        self.te.conn().close()
        with mock.patch.object(shutil, "rmtree", side_effect=OSError("denied")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.db.exists())
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)  # a retry finishes
        self.assertFalse(self.te.paths.db.exists())

    def test_a_purge_that_gives_up_before_the_database_keeps_the_account_locks(self):
        from claudalyst import worker
        self.te.conn().close()
        slot = worker.acquire_slot(self.te.paths, "default", 1)
        assert slot is not None
        slot.slot_lock.release()  # a worker keeping an unrecorded credits pause holds only this
        self.addCleanup(slot.account_lock.release)
        real = cli._remove_folder

        def remove(folder: Path) -> bool:
            return False if folder == self.te.paths.archive else real(folder)
        with mock.patch.object(cli, "_remove_folder", remove):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.db.exists())
        self.assertTrue(slot.account_lock.held())

    def test_a_purge_that_cannot_remove_the_database_keeps_the_account_locks(self):
        from claudalyst import worker
        self.te.conn().close()
        slot = worker.acquire_slot(self.te.paths, "default", 1)
        assert slot is not None
        slot.slot_lock.release()  # a worker keeping what the store refused holds only this
        self.addCleanup(slot.account_lock.release)
        real = cli._unlink

        def unlink(path: Path) -> None:
            if path == self.te.paths.db:
                raise OSError("busy")
            real(path)
        with mock.patch.object(cli, "_unlink", unlink):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.db.exists())
        self.assertTrue(slot.account_lock.held())
        self.assertIsNone(worker.acquire_slot(self.te.paths, "default", 1))

    def test_a_link_in_the_way_is_incomplete_and_keeps_the_store(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        real = self.te.home / "elsewhere"
        skill = real / "learned-ours"
        skill.mkdir(parents=True)
        text = render_skill_md("x", "Use when testing", "## When to use\nAlways.",
                               "s-000000000001", 1, False)
        (skill / "SKILL.md").write_text(text, encoding="utf-8")
        (repo / ".claude").mkdir()
        (repo / ".claude" / "skills").symlink_to(real, target_is_directory=True)
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(repo)).put(Row(
                "s-000000000001", "learned-ours", content_hash(text), 1,
                {"SKILL.md": content_hash(text)}, DONE))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue((skill / "SKILL.md").exists())  # nothing behind the link is removed
        self.assertTrue(self.te.paths.db.exists())

    def test_a_root_that_cannot_be_listed_is_not_called_emptied(self):
        root = self.te.home / "left-root"
        root.mkdir()
        ctx = SimpleNamespace(paths=SimpleNamespace(root=root), home=self.te.home)

        def said() -> str:
            out = io.StringIO()
            cli._say_root_left(out, ctx)  # type: ignore[arg-type]
            return out.getvalue()

        emptied = said()  # confirmed empty: named for removal by hand
        with mock.patch.object(os, "listdir", side_effect=PermissionError("denied")):
            unknown = said()
        self.assertIn("left-root", emptied)
        self.assertIn("left-root", unknown)  # still named, so the user knows it stayed
        self.assertRegex(emptied, r"(?i)\bempt")
        self.assertNotRegex(unknown, r"(?i)\bempt")  # but not claimed empty
        self.assertNotRegex(unknown, r"(?i)\btouch")  # nor untouched: the purge emptied it


if __name__ == "__main__":
    unittest.main()
