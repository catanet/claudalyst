import json
import os
import shutil
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from claudalyst import db, edits, items, materialized, review, sync, validate
from claudalyst.config import load_config
from claudalyst.identity import resolve_repo
from claudalyst.items import Item
from claudalyst.skillfile import UNCONFIRMED_LINE, parse_skill_md
from tests.helpers import fake_repo, fake_worktree
from tests.test_sync import PREFIX, SyncCase, sha, snapshot

BODY = ("## When to use\nWhen {n} is needed.\n\n## Steps\n1. Do {n}.\n\n"
        "## Pitfalls\nNone known.\n\n## Verification\nCheck {n}.")


class ChangesCase(SyncCase):
    def valid(self, name="x", **kw) -> Item:
        kw.setdefault("body", BODY.format(n=name))
        return self.skill(name, **kw)

    def get(self, item: Item) -> Item:
        found = items.get(self.conn, item.id)
        assert found is not None
        return found

    def skill_md(self, name="x") -> Path:
        return self.folder(name) / "SKILL.md"

    def edit_skill_md(self, name, old, new) -> str:
        text = self.skill_md(name).read_text(encoding="utf-8")
        self.assertIn(old, text)
        text = text.replace(old, new, 1)
        self.skill_md(name).write_text(text, encoding="utf-8")
        return text

    def log_events(self, event) -> List[dict]:
        path = self.env.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return [line for line in lines if line.get("event") == event]

    def policy(self, **values: str) -> None:
        self.env.paths.config.write_text(json.dumps(values), encoding="utf-8")

    def shared(self, name="shared", **kw) -> Item:
        """A skill shared with a second repository."""
        other = self.work / "other"
        if not other.exists():
            fake_repo(other, remote="https://example.test/acme/other.git")
        return self.valid(name, repos=[self.repo.id, resolve_repo(str(other)).id], **kw)

    def half_written_copy(self) -> Item:
        """A shared skill edited here whose copy's SKILL.md was written into the folder before a
        crash stopped the run from recording it; the original is returned."""
        shared = self.shared()
        self.run_sync()
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared my way.")
        real_put = materialized.Rows.put

        def crashing_put(rows, row):
            if row.item_id != shared.id:  # the copy's row, after its SKILL.md was rewritten
                raise RuntimeError("crash")
            return real_put(rows, row)

        with mock.patch.object(materialized.Rows, "put", crashing_put), \
                self.assertRaises(RuntimeError):
            self.run_sync()
        return shared

    def pause(self, paused: bool = True) -> None:
        """Pause or resume learning in the repository. `run_sync` still runs detection: as a
        run that read the state before a pause completed."""
        db.repo_insert_if_absent(self.conn, db.RepoRow(id=self.repo.id, kind="remote",
                                                       identity="i", root="r", common_dir=None))
        db.set_paused(self.conn, self.repo.id, paused)

    def tombstoned_here(self) -> List[str]:
        return [t.item_id for t in items.tombstones_for(self.conn, self.repo.id)
                if t.repo_id == self.repo.id]

    def store_text(self) -> str:
        """Every row of the database as SQL text, and every file of the store."""
        parts = list(self.conn.iterdump())
        for path in sorted(self.env.paths.root.rglob("*")):
            if path.is_file():
                parts.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(parts)


class EditTest(ChangesCase):
    def test_user_edit_is_imported_as_confirmed(self):
        item = self.valid("x", status="unconfirmed")
        self.run_sync()
        before = self.get(item)
        self.edit_skill_md("x", "1. Do x.", "1. Do x carefully.")
        (self.folder("x") / "notes.md").write_text("my notes", encoding="utf-8")
        report = self.run_sync()
        after = self.get(item)
        self.assertEqual(report.imported, [PREFIX + "x"])
        self.assertEqual(report.conflicts, [])
        self.assertEqual(after.status, "confirmed")
        self.assertEqual(after.confirmations, before.confirmations + 1)
        self.assertGreater(after.version, before.version)
        self.assertIn("Do x carefully.", after.body)
        self.assertEqual(after.files, {"notes.md": "my notes"})
        archived = self.env.paths.archive / item.id / str(before.version) / "SKILL.md"
        self.assertIn("1. Do x.", archived.read_text(encoding="utf-8"))
        self.assertIsNotNone(items.version_content(self.conn, item.id, before.version))
        self.assertIn("Do x carefully.",
                      (self.env.paths.skills / item.id / "SKILL.md").read_text(encoding="utf-8"))
        # the folder is rewritten from the store, so its hashes match the row again
        text = self.skill_md("x").read_text(encoding="utf-8")
        parsed = parse_skill_md(text)
        assert parsed is not None
        self.assertEqual((parsed.item_id, parsed.version), (item.id, after.version))
        self.assertNotIn(UNCONFIRMED_LINE, text)
        [row] = self.rows()
        self.assertEqual((row[3], row[4]), (sha(text), after.version))
        again = self.run_sync()
        self.assertEqual((again.imported, again.written, again.conflicts), ([], [], []))
        self.assertEqual(self.get(item).version, after.version)

    def test_store_files_a_failed_import_left_undone_are_written_at_the_next_sync(self):
        item = self.valid("x")
        self.run_sync()
        before = self.get(item)
        self.edit_skill_md("x", "1. Do x.", "1. Do x carefully.")
        with mock.patch.object(items, "write_skill_folder", side_effect=OSError(5, "injected")):
            self.assertEqual(self.run_sync().imported, [PREFIX + "x"])
        archived = self.env.paths.archive / item.id / str(before.version) / "SKILL.md"
        mirror = self.env.paths.skills / item.id / "SKILL.md"
        self.assertFalse(archived.exists())
        self.run_sync()
        self.assertIn("1. Do x.", archived.read_text(encoding="utf-8"))
        self.assertIn("Do x carefully.", mirror.read_text(encoding="utf-8"))

    def test_only_listed_files_are_imported_and_a_deleted_one_is_dropped(self):
        item = self.valid("x", files={"notes.md": "n", "keep.md": "k"})
        self.run_sync()
        (self.folder("x") / "mine.txt").write_text("my own file", encoding="utf-8")
        (self.folder("x") / "notes.md").unlink()
        self.edit_skill_md("x", "1. Do x.", "1. Do x twice.")
        report = self.run_sync()
        self.assertEqual(report.imported, [PREFIX + "x"])
        self.assertEqual(self.get(item).files, {"keep.md": "k"})
        self.assertEqual((self.folder("x") / "mine.txt").read_text(encoding="utf-8"),
                         "my own file")
        self.archive(item)
        self.assertIn(sync.USER_FILES_KEPT, self.run_sync().kinds(PREFIX + "x"))

    def test_edit_with_secret_never_reaches_store(self):
        secret = "gh" + "p_" + "aB3dE5fG7h" * 4
        place = str(self.home / "private-place" / "keys.txt")
        a = self.valid("a")
        b = self.valid("b")
        self.run_sync()
        self.edit_skill_md("a", "1. Do a.", "1. Do a with " + secret + ".")
        (self.folder("b") / "notes.md").write_text("see " + place, encoding="utf-8")
        before = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(report.imported, [])
        for name in ("a", "b"):
            self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + name))
        self.assertEqual(snapshot(self.skills), before)
        self.assertEqual((self.get(a).version, self.get(b).version), (a.version, b.version))
        stored = self.store_text()
        self.assertNotIn(secret, stored)
        self.assertNotIn("private-place", stored)

    def test_an_edit_that_breaks_the_sections_is_rejected_and_not_retried(self):
        item = self.valid("x")
        self.run_sync()
        self.edit_skill_md("x", "## Pitfalls", "## Gotchas")
        before = snapshot(self.skills)
        for _ in range(2):
            report = self.run_sync()
            self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + "x"))
            self.assertEqual(report.imported, [])
            self.assertEqual(snapshot(self.skills), before)
        self.assertEqual(len(self.log_events("edit-rejected")), 1)
        self.assertEqual(self.get(item).version, item.version)
        self.edit_skill_md("x", "## Gotchas", "## Pitfalls")
        self.edit_skill_md("x", "None known.", "Watch the cache.")
        self.assertEqual(self.run_sync().imported, [PREFIX + "x"])
        self.assertIn("Watch the cache.", self.get(item).body)

    def test_a_changed_name_or_id_is_not_imported(self):
        item = self.valid("x")
        other = self.valid("y")
        self.run_sync()
        self.edit_skill_md("x", 'name: "%sx"' % PREFIX, 'name: "%sz"' % PREFIX)
        self.edit_skill_md("y", other.id, "s-000000000000")
        report = self.run_sync()
        self.assertEqual(report.imported, [])
        self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + "x"))
        self.assertIn(sync.FOREIGN_ID, report.kinds(PREFIX + "y"))
        self.assertEqual((self.get(item).version, self.get(other).version),
                         (item.version, other.version))

    def test_a_user_edit_of_another_section_keeps_a_worker_patch(self):
        item = self.valid("x")
        self.run_sync()
        worker = self.get(item)
        worker.body = worker.body.replace("None known.", "From the worker.")
        items.put(self.conn, worker)
        self.edit_skill_md("x", "1. Do x.", "1. Do x by hand.")
        report = self.run_sync()
        self.assertEqual((report.imported, report.conflicts), ([PREFIX + "x"], []))
        stored = self.get(item)
        self.assertIn("by hand", stored.body)
        self.assertIn("From the worker.", stored.body)
        text = self.skill_md("x").read_text(encoding="utf-8")
        self.assertIn("by hand", text)
        self.assertIn("From the worker.", text)

    def test_a_user_edit_of_what_the_store_changed_since_is_not_imported(self):
        for where in ("body", "description", "file"):
            with self.subTest(where=where):
                name = "x" + where[0]
                item = self.valid(name, files={"a.md": "a"})
                self.run_sync()
                worker = self.get(item)
                if where == "body":
                    worker.body = worker.body.replace("None known.", "From the worker.")
                    self.edit_skill_md(name, "None known.", "From the user.")
                elif where == "description":
                    worker.description = "Use when the worker says so."
                    self.edit_skill_md(name, "Use when %s." % name, "Use when the user says so.")
                else:
                    worker.files = {"a.md": "from the worker"}
                    (self.folder(name) / "a.md").write_text("from the user", encoding="utf-8")
                items.put(self.conn, worker)
                report = self.run_sync()
                self.assertEqual(report.imported, [])
                self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + name))
                after = self.get(item)
                self.assertEqual((after.version, after.body, after.description, after.files),
                                 (worker.version, worker.body, worker.description, worker.files))
                self.assertEqual(self.log_events("edit-rejected")[-1].get("reason"),
                                 "store-changed")

    def test_a_rejected_deletion_of_a_file_the_store_changed_is_not_undone(self):
        item = self.valid("x", files={"notes.md": "n", "keep.md": "k"})
        self.run_sync()
        worker = self.get(item)
        worker.files = {"notes.md": "from the worker", "keep.md": "k"}
        items.put(self.conn, worker)
        (self.folder("x") / "notes.md").unlink()
        for _ in range(2):
            report = self.run_sync()
            self.assertEqual(report.imported, [])
            self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + "x"))
            self.assertFalse((self.folder("x") / "notes.md").exists())
        self.assertEqual(self.get(item).files, worker.files)

    def test_a_field_the_user_left_alone_keeps_the_worker_patch(self):
        item = self.valid("x")
        self.run_sync()
        worker = self.get(item)
        worker.body = worker.body.replace("None known.", "From the worker.")
        items.put(self.conn, worker)
        (self.folder("x") / "notes.md").write_text("my notes", encoding="utf-8")
        self.assertEqual(self.run_sync().imported, [PREFIX + "x"])
        stored = self.get(item)
        self.assertIn("From the worker.", stored.body)
        self.assertEqual(stored.files, {"notes.md": "my notes"})

    def test_an_edit_racing_a_worker_patch_is_imported_on_the_next_run(self):
        item = self.valid("x")
        self.run_sync()
        edited = self.edit_skill_md("x", "1. Do x.", "1. Do x by hand.")
        real_get = items.get
        fired: Dict[str, bool] = {}

        def racing_get(conn: sqlite3.Connection, item_id: str) -> Optional[Item]:
            """Read the item, then let a worker patch it on its own connection."""
            found = real_get(conn, item_id)
            if item_id == item.id and not fired:
                fired["yes"] = True
                other = self.env.conn()
                try:
                    worker = real_get(other, item_id)
                    assert worker is not None
                    worker.body = worker.body.replace("None known.", "From the worker.")
                    items.put(other, worker)
                finally:
                    other.close()
            return found

        with mock.patch.object(items, "get", racing_get):
            raced = self.run_sync()
        self.assertTrue(fired)
        self.assertEqual(raced.imported, [])
        self.assertEqual(self.skill_md("x").read_text(encoding="utf-8"), edited)
        self.assertNotIn("by hand", self.get(item).body)
        final = self.run_sync()
        self.assertEqual((final.imported, final.conflicts), ([PREFIX + "x"], []))
        self.assertIn("by hand", self.get(item).body)

    def test_a_second_edit_after_a_failed_rewrite_is_imported(self):
        item = self.valid("x")
        self.run_sync()
        self.edit_skill_md("x", "1. Do x.", "1. Do x first.")
        with self.failing("write", when=lambda n: n == "SKILL.md"):
            self.assertEqual(self.run_sync().imported, [PREFIX + "x"])
        self.edit_skill_md("x", "1. Do x first.", "1. Do x second.")
        imported = self.run_sync().imported + self.run_sync().imported
        self.assertEqual(imported, [PREFIX + "x"])
        self.assertIn("Do x second.", self.get(item).body)
        self.assertIn("Do x second.", self.skill_md("x").read_text(encoding="utf-8"))

    def test_an_edit_before_a_failed_rewrite_is_redone_keeps_the_store_change_it_took_in(self):
        """An import, or a copy, took in a store-side change but the folder was not rewritten;
        a further edit of another part must not revert that change."""
        for shared in (False, True):
            with self.subTest(shared=shared):
                name = "xs" if shared else "xl"
                self.shared(name) if shared else self.valid(name)
                self.run_sync()
                self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)
                [moved] = [i for i in items.in_scope(self.conn, self.repo.id, "skill")
                           if i.name == name]
                moved.body = moved.body.replace("Check %s." % name, "Check %s twice." % name)
                items.put(self.conn, moved)
                with self.failing("write", when=lambda n: n == "SKILL.md"):
                    self.assertEqual(self.run_sync().imported, [PREFIX + name])
                self.assertNotIn("twice", self.skill_md(name).read_text(encoding="utf-8"))
                self.edit_skill_md(name, "my way.", "my way, again.")
                # A folder apply failed to write is judged once settle has reported it.
                imported = self.run_sync().imported + self.run_sync().imported
                self.assertEqual(imported, [PREFIX + name])
                [now] = [i for i in items.in_scope(self.conn, self.repo.id, "skill")
                         if i.name == name]
                for text in (now.body, self.skill_md(name).read_text(encoding="utf-8")):
                    self.assertIn("Check %s twice." % name, text)
                    self.assertIn("my way, again.", text)
                self.run_sync()
                bases = self.conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                                          (len(edits._BASE), edits._BASE)).fetchall()
                self.assertEqual(bases, [])  # none outlives the folder's rewrite

    def test_an_edit_after_a_failed_update_is_imported(self):
        item = self.valid("x", files={"a.md": "a", "b.md": "b"})
        self.run_sync()
        stored = self.get(item)
        stored.body = stored.body.replace("None known.", "Changed.")
        stored.files = {"a.md": "a2", "b.md": "b"}
        items.put(self.conn, stored)
        with self.failing("write", when=lambda n: n == "SKILL.md"):
            self.run_sync()  # a.md is written, SKILL.md is not
        (self.folder("x") / "b.md").write_text("mine", encoding="utf-8")
        imported = self.run_sync().imported + self.run_sync().imported
        self.assertEqual(imported, [PREFIX + "x"])
        after = self.get(item)
        self.assertEqual(after.files, {"a.md": "a2", "b.md": "mine"})
        self.assertIn("Changed.", after.body)
        self.assertEqual((self.folder("x") / "b.md").read_text(encoding="utf-8"), "mine")

    def test_a_supporting_file_over_the_limit_is_not_imported(self):
        item = self.valid("x", files={"notes.md": "n"})
        self.run_sync()
        big = "word " * (validate.FILE_MAX_CHARS // 4)
        self.assertLess(len(big.encode("utf-8")), edits.IMPORT_MAX_BYTES)
        (self.folder("x") / "notes.md").write_text(big, encoding="utf-8")
        report = self.run_sync()
        self.assertEqual(report.imported, [])
        self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + "x"))
        self.assertEqual(self.get(item).files, {"notes.md": "n"})

    @unittest.skipIf(os.name == "nt", "needs hard links")
    def test_a_listed_file_with_another_link_is_never_read(self):
        item = self.valid("x", files={"notes.md": "n"})
        self.run_sync()
        private = self.outside / "private.txt"
        private.write_text("private outside text", encoding="utf-8")
        notes = self.folder("x") / "notes.md"
        notes.unlink()
        os.link(str(private), str(notes))
        self.run_sync()
        self.assertEqual(self.get(item).files, {"notes.md": "n"})
        self.assertNotIn("private outside text", self.store_text())

    def test_detection_after_a_crash_recovered_by_settle_never_imports_our_own_text(self):
        for crash in ("finish", "write"):
            with self.subTest(crash=crash):
                item = self.valid("c" + crash, status="unconfirmed", files={"a.md": "a"})
                self.run_sync()
                stored = self.get(item)
                stored.body = stored.body.replace("None known.", "Changed.")
                stored.files = {"a.md": "a2"}
                items.put(self.conn, stored)
                if crash == "finish":
                    with self.failing("finish", exc=RuntimeError("crash")):
                        with self.assertRaises(RuntimeError):
                            self.run_sync()
                else:
                    with self.failing("write", when=lambda n: n == "SKILL.md"):
                        self.run_sync()
                report = self.run_sync()
                after = self.get(item)
                self.assertEqual(report.imported, [])
                self.assertEqual((after.version, after.status, after.confirmations),
                                 (stored.version, "unconfirmed", stored.confirmations))
                text = self.skill_md("c" + crash).read_text(encoding="utf-8")
                self.assertIn("Changed.", text)

    def test_a_user_edit_settle_reported_is_imported_on_the_next_run(self):
        item = self.valid("x", files={"a.md": "a"})
        self.run_sync()
        stored = self.get(item)
        stored.files = {"a.md": "a2"}
        items.put(self.conn, stored)
        with self.failing("finish", exc=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.run_sync()
        (self.folder("x") / "a.md").write_text("mine", encoding="utf-8")
        first = self.run_sync()
        self.assertEqual(first.imported, [])
        self.assertIn(sync.FOREIGN_FILE, first.kinds(PREFIX + "x"))
        self.assertEqual(self.run_sync().imported, [PREFIX + "x"])
        self.assertEqual(self.get(item).files, {"a.md": "mine"})
        self.assertEqual((self.folder("x") / "a.md").read_text(encoding="utf-8"), "mine")


class DeleteTest(ChangesCase):
    def test_one_folder_deleted_is_tombstoned_here(self):
        a = self.valid("a")
        self.valid("b")
        self.run_sync()
        shutil.rmtree(str(self.folder("a")))
        others = snapshot(self.skills)
        report = self.run_sync()
        self.assertEqual(report.tombstoned, [PREFIX + "a"])
        self.assertFalse(report.wiped)
        self.assertEqual(report.written, [])
        self.assertFalse(self.folder("a").exists())
        self.assertEqual(snapshot(self.skills), others)
        self.assertEqual(self.tombstoned_here(), [a.id])
        self.assertNotIn(a.id, self.row_ids())
        self.assertEqual(self.run_sync().tombstoned, [])
        items.restore(self.conn, a.id, self.repo.id)
        self.assertEqual(self.run_sync().written, [PREFIX + "a"])
        self.assertEqual(self.read_id("a"), a.id)

    def test_shared_skill_deleted_here_stays_elsewhere(self):
        root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        repo2 = resolve_repo(str(root2))
        shared = self.valid("shared", repos=[self.repo.id, repo2.id])
        everywhere = self.valid("everywhere", repos=[], user_scope=True)
        self.valid("local")
        self.run_sync()
        self.run_sync(repo=repo2)
        there = snapshot(root2 / ".claude")
        for name in ("shared", "everywhere"):
            shutil.rmtree(str(self.folder(name)))
        report = self.run_sync()
        self.assertCountEqual(report.tombstoned, [PREFIX + "shared", PREFIX + "everywhere"])
        self.assertEqual(self.run_sync(repo=repo2).tombstoned, [])
        self.assertEqual(snapshot(root2 / ".claude"), there)
        self.assertEqual(self.get(shared).repos, [repo2.id])
        for item in (shared, everywhere):
            self.assertIn(self.get(item).status, items.LIVE)
            self.assertIn(item.id, [i.id for i in items.in_scope(self.conn, repo2.id)])
            self.assertNotIn(item.id, [i.id for i in items.in_scope(self.conn, self.repo.id)])

    def test_wipe_rematerializes(self):
        a = self.valid("a")
        b = self.valid("b")
        self.run_sync()
        shutil.rmtree(str(self.skills))
        report = self.run_sync()
        self.assertTrue(report.wiped)
        self.assertEqual(report.tombstoned, [])
        self.assertCountEqual(report.written, [PREFIX + "a", PREFIX + "b"])
        self.assertEqual((self.read_id("a"), self.read_id("b")), (a.id, b.id))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0], 0)

    def test_deleting_the_only_folder_is_a_wipe(self):
        a = self.valid("a")
        self.run_sync()
        shutil.rmtree(str(self.folder("a")))
        report = self.run_sync()
        self.assertTrue(report.wiped)
        self.assertEqual((report.tombstoned, report.written), ([], [PREFIX + "a"]))
        self.assertEqual(self.read_id("a"), a.id)
        self.assertEqual(self.tombstoned_here(), [])

    def test_a_folder_replaced_by_a_link_is_not_a_deletion(self):
        a = self.valid("a")
        self.valid("b")
        self.run_sync()
        os.rename(str(self.folder("a")), str(self.outside / "parked"))
        os.symlink(str(self.outside / "parked"), str(self.folder("a")))
        report = self.run_sync()
        self.assertEqual(report.tombstoned, [])
        self.assertIn(sync.UNSAFE_PATH, report.kinds(PREFIX + "a"))
        self.assertEqual(self.tombstoned_here(), [])
        self.assertIn(a.id, [i.id for i in items.in_scope(self.conn, self.repo.id)])

    def test_only_a_verified_learned_folder_survives_a_wipe(self):
        cases = ("link", "file", "other-id", "empty")
        for case in cases:
            with self.subTest(case=case):
                names = ["a" + case[0], "b" + case[0], "c" + case[0]]
                made = [self.valid(n) for n in names]
                self.run_sync()
                for n in names:
                    shutil.rmtree(str(self.folder(n)))
                first = self.folder(names[0])
                if case == "link":
                    if os.name == "nt":
                        continue
                    os.symlink(str(self.outside / "nowhere"), str(first))
                elif case == "file":
                    first.write_text("plain", encoding="utf-8")
                elif case == "other-id":
                    self.commit_folder(names[0], "s-000000000000")
                else:
                    first.mkdir()
                report = self.run_sync()
                self.assertEqual(report.tombstoned, [])
                self.assertEqual(self.tombstoned_here(), [])
                self.assertEqual(report.wiped, case == "empty")
                if case == "empty":
                    self.assertEqual([self.read_id(n) for n in names], [i.id for i in made])
                    self.assertEqual(self.run_sync().tombstoned, [])
                for item in made:  # out of the next case's way
                    self.archive(item)
                if first.is_symlink() or first.is_file():
                    first.unlink()
                self.run_sync()

    def test_a_folder_missing_only_its_skill_file_is_not_a_deletion(self):
        a = self.valid("a")
        self.valid("b")
        self.run_sync()
        self.skill_md("a").unlink()
        report = self.run_sync()
        self.assertEqual((report.tombstoned, report.imported), ([], []))
        self.assertIn(sync.NO_ID, report.kinds(PREFIX + "a"))
        self.assertEqual(self.tombstoned_here(), [])
        self.assertEqual(self.get(a).version, a.version)


class FormTest(ChangesCase):
    def test_pure_formatting_is_written_back_silently(self):
        item = self.valid("x")
        self.run_sync()
        text = self.skill_md("x").read_text(encoding="utf-8")
        text = text.replace("claudalyst-version: 1", "claudalyst-version: 7")
        text = text.replace("None known.", "None known.   ")
        self.skill_md("x").write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
        report = self.run_sync()
        self.assertEqual((report.imported, report.conflicts), ([], []))
        after = self.get(item)
        self.assertEqual((after.version, after.status, after.confirmations, after.body),
                         (item.version, item.status, item.confirmations, item.body))
        self.assertNotIn(b"\r", self.skill_md("x").read_bytes())
        self.assertEqual(self.run_sync().written, [])

    def test_removing_the_unconfirmed_line_confirms_without_a_new_version(self):
        item = self.valid("x", status="unconfirmed")
        self.run_sync()
        self.edit_skill_md("x", UNCONFIRMED_LINE + "\n\n", "")
        report = self.run_sync()
        self.assertEqual((report.imported, report.conflicts), ([PREFIX + "x"], []))
        after = self.get(item)
        self.assertEqual((after.status, after.confirmations, after.version, after.body),
                         ("confirmed", item.confirmations + 1, item.version, item.body))
        self.assertNotIn(UNCONFIRMED_LINE, self.skill_md("x").read_text(encoding="utf-8"))

    def test_a_touch_of_a_folder_written_confirmed_does_not_confirm_a_later_version(self):
        item = self.valid("x")
        self.run_sync()
        patched = self.get(item)
        patched.body = patched.body.replace("None known.", "None known yet.")
        patched.status = "unconfirmed"
        items.put(self.conn, patched)
        self.edit_skill_md("x", "Check x.", "Check x.   ")
        report = self.run_sync()
        self.assertEqual(report.imported, [])
        after = self.get(item)
        self.assertEqual((after.status, after.confirmations, after.version),
                         ("unconfirmed", patched.confirmations, patched.version))

    def test_a_change_the_parser_ignores_is_rejected_and_left_as_written(self):
        item = self.valid("x")
        self.run_sync()
        self.edit_skill_md("x", "metadata:", "allowed-tools: Bash\nmetadata:")
        before = snapshot(self.skills)
        for _ in range(2):
            report = self.run_sync()
            self.assertIn(sync.EDIT_REJECTED, report.kinds(PREFIX + "x"))
            self.assertEqual(snapshot(self.skills), before)
        self.assertEqual([e.get("reason") for e in self.log_events("edit-rejected")],
                         ["unsupported-change"])
        self.assertEqual(self.get(item).version, item.version)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_rejection_survives_a_run_that_skipped_the_folder(self):
        self.valid("x")
        self.run_sync()
        self.edit_skill_md("x", "## Pitfalls", "## Gotchas")
        self.run_sync()
        notes = self.folder("x") / "notes.md"
        saved = notes.read_bytes()
        notes.unlink()
        os.symlink(str(self.outside), str(notes))
        self.assertIn(sync.UNSAFE_PATH, self.run_sync().kinds(PREFIX + "x"))
        notes.unlink()
        notes.write_bytes(saved)
        self.assertIn(sync.EDIT_REJECTED, self.run_sync().kinds(PREFIX + "x"))
        self.assertEqual(len(self.log_events("edit-rejected")), 1)


class SharedEditTest(ChangesCase):
    def setUp(self):
        super().setUp()
        self.root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        self.repo2 = resolve_repo(str(self.root2))

    def there(self, name="shared") -> Path:
        return self.root2 / ".claude" / "skills" / (PREFIX + name) / "SKILL.md"

    def edit_there(self, old, new) -> None:
        text = self.there().read_text(encoding="utf-8")
        self.assertIn(old, text)
        self.there().write_text(text.replace(old, new, 1), encoding="utf-8")

    def fork_of(self, item: Item) -> Item:
        [fork] = [i for i in items.in_scope(self.conn, self.repo2.id, "skill")
                  if i.forked_from == item.id]
        return fork

    def copies(self) -> List[Item]:
        return [i for i in items.live(self.conn) if i.forked_from]

    def test_an_edit_of_a_skill_removed_here_after_the_run_chose_it_is_not_stored(self):
        real = sync.detect
        for value in ("local", "global"):
            with self.subTest(shared_edits=value):
                self.policy(shared_edits=value)
                name = "shared-" + value
                shared = self.valid(name, repos=[self.repo.id, self.repo2.id])
                self.run_sync()
                text = self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)

                def remove_first(*args, shared=shared, **kw):
                    other = self.env.conn()
                    try:
                        review.remove(other, self.env.paths, shared.id, self.repo.id)
                    finally:
                        other.close()
                    return real(*args, **kw)

                with mock.patch.object(sync, "detect", remove_first):
                    self.assertEqual(self.run_sync().imported, [])
                self.run_sync()
                self.assertEqual((self.get(shared).body,
                                  [c.id for c in self.copies() if c.forked_from == shared.id],
                                  [i.id for i in items.in_scope(self.conn, self.repo.id)
                                   if i.name == name],
                                  self.skill_md(name).read_text(encoding="utf-8")),
                                 (shared.body, [], [], text))

    def test_with_shared_edits_global_an_edit_anywhere_reaches_every_repository(self):
        self.policy(shared_edits="global")
        shared = self.valid("shared", repos=[self.repo.id, self.repo2.id])
        self.run_sync()
        self.run_sync(repo=self.repo2)
        self.edit_there("1. Do shared.", "1. Do shared with care.")
        self.assertEqual(self.run_sync(repo=self.repo2).imported, [PREFIX + "shared"])
        self.assertIn("with care", self.get(shared).body)
        self.assertEqual(self.run_sync().written, [PREFIX + "shared"])
        self.assertIn("with care", self.skill_md("shared").read_text(encoding="utf-8"))
        self.assertEqual(self.copies(), [])

    def test_with_shared_edits_local_an_edit_in_the_origin_stays_there(self):
        shared = self.valid("shared", title="Shared procedure", repos=[self.repo.id, self.repo2.id])
        self.run_sync()
        self.run_sync(repo=self.repo2)
        there = self.there().read_text(encoding="utf-8")
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared with care.")
        self.assertEqual(self.run_sync().imported, [PREFIX + "shared"])
        [copy] = self.copies()
        self.assertEqual((copy.forked_from, copy.repos), (shared.id, [self.repo.id]))
        self.assertEqual(copy.title, shared.title)
        self.assertIn("with care", copy.body)
        self.assertEqual(self.get(shared).body, shared.body)
        self.assertNotIn(shared.id, [i.id for i in items.in_scope(self.conn, self.repo.id)])
        self.assertEqual(self.run_sync(repo=self.repo2).written, [])
        self.assertEqual(self.there().read_text(encoding="utf-8"), there)

    def test_edits_confirm_sets_the_status_of_an_import_and_of_a_copy(self):
        for confirm, status, count in (("yes", "confirmed", 1), ("no", "unconfirmed", 0)):
            with self.subTest(edits_confirm=confirm):
                self.policy(edits_confirm=confirm)
                own = self.valid("own-" + confirm, status="unconfirmed")
                shared = self.valid("shared-" + confirm, status="confirmed",
                                    repos=[self.repo.id, self.repo2.id])
                self.run_sync()
                for name in (own.name, shared.name):
                    self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)
                self.run_sync()
                imported = self.get(own)
                [copy] = [i for i in self.copies() if i.forked_from == shared.id]
                for item in (imported, copy):
                    self.assertIn("my way", item.body)
                    self.assertEqual((item.status, item.confirmations), (status, count))

    def test_with_edits_confirm_no_removing_the_line_confirms_nothing(self):
        self.policy(edits_confirm="no")
        item = self.valid("x", status="unconfirmed")
        self.run_sync()
        self.edit_skill_md("x", UNCONFIRMED_LINE + "\n\n", "")
        self.assertEqual(self.run_sync().imported, [])
        after = self.get(item)
        self.assertEqual((after.status, after.confirmations), ("unconfirmed", 0))
        self.assertIn(UNCONFIRMED_LINE, self.skill_md("x").read_text(encoding="utf-8"))

    def test_an_edit_in_another_repository_becomes_a_local_copy_there(self):
        for user_scope in (False, True):
            with self.subTest(user_scope=user_scope):
                name = "shared" if not user_scope else "everywhere"
                shared = self.valid(name, status="unconfirmed", user_scope=user_scope,
                                    repos=[] if user_scope else [self.repo.id, self.repo2.id])
                self.run_sync()
                self.run_sync(repo=self.repo2)
                here = self.skill_md(name).read_text(encoding="utf-8")
                path = self.root2 / ".claude" / "skills" / (PREFIX + name) / "SKILL.md"
                path.write_text(path.read_text(encoding="utf-8").replace(
                    "1. Do %s." % name, "1. Do %s my way." % name), encoding="utf-8")
                report = self.run_sync(repo=self.repo2)
                self.assertEqual((report.imported, report.conflicts), ([PREFIX + name], []))
                after = self.get(shared)
                self.assertEqual((after.version, after.status, after.body),
                                 (shared.version, "unconfirmed", shared.body))
                self.assertNotIn(shared.id, [i.id for i in items.in_scope(self.conn, self.repo2.id)])
                self.assertIn(shared.id, [i.id for i in items.in_scope(self.conn, self.repo.id)])
                fork = [i for i in items.in_scope(self.conn, self.repo2.id, "skill")
                        if i.forked_from == shared.id][0]
                self.assertEqual((fork.repos, fork.origin_repo, fork.user_scope, fork.status),
                                 ([self.repo2.id], self.repo2.id, False, "confirmed"))
                self.assertIn("my way", fork.body)
                text = path.read_text(encoding="utf-8")
                parsed = parse_skill_md(text)
                assert parsed is not None
                self.assertEqual(parsed.item_id, fork.id)
                self.assertIn("my way", text)
                again = self.run_sync(repo=self.repo2)
                self.assertEqual((again.imported, again.written, again.conflicts), ([], [], []))
                self.assertEqual(self.run_sync().written, [])
                self.assertEqual(self.skill_md(name).read_text(encoding="utf-8"), here)

    def test_a_confirmation_in_another_repository_confirms_only_its_copy(self):
        shared = self.valid("shared", status="unconfirmed", repos=[self.repo.id, self.repo2.id])
        self.run_sync()
        self.run_sync(repo=self.repo2)
        self.edit_there(UNCONFIRMED_LINE + "\n\n", "")
        self.assertEqual(self.run_sync(repo=self.repo2).imported, [PREFIX + "shared"])
        fork = self.fork_of(shared)
        self.assertEqual((fork.status, fork.confirmations), ("confirmed", 1))
        self.assertEqual((self.get(shared).status, self.get(shared).confirmations),
                         ("unconfirmed", shared.confirmations))
        self.assertIn(UNCONFIRMED_LINE, self.skill_md("shared").read_text(encoding="utf-8"))

    def test_another_checkout_of_the_repository_switches_to_the_copy(self):
        shared = self.valid("shared", repos=[self.repo.id, self.repo2.id])
        wt = fake_worktree(self.root2, self.work / "wt2")
        wt_repo = resolve_repo(str(wt))
        for repo in (self.repo, self.repo2, wt_repo):
            self.run_sync(repo=repo)
        self.edit_there("1. Do shared.", "1. Do shared my way.")
        self.run_sync(repo=self.repo2)
        fork = self.fork_of(shared)
        report = self.run_sync(repo=wt_repo)
        self.assertEqual((report.imported, report.conflicts), ([], []))
        text = (wt / ".claude" / "skills" / (PREFIX + "shared") / "SKILL.md").read_text(
            encoding="utf-8")
        parsed = parse_skill_md(text)
        assert parsed is not None
        self.assertEqual(parsed.item_id, fork.id)
        self.assertIn("my way", text)

    def test_an_edit_in_another_checkout_keeps_what_the_copy_took_in_the_first(self):
        shared = self.valid("shared", repos=[self.repo.id, self.repo2.id])
        moved = self.get(shared)
        moved.body = moved.body.replace("Check shared.", "Check shared again.")
        items.put(self.conn, moved)  # the original's version number meets the copy's below
        wt = fake_worktree(self.root, self.work / "wt")
        wt_repo = resolve_repo(str(wt))
        self.run_sync()
        self.run_sync(repo=wt_repo)
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared my way.")
        self.run_sync()  # the copy, made in this checkout
        self.edit_skill_md("shared", "my way.", "my way, twice.")
        self.run_sync()  # imported into the copy
        path = wt / ".claude" / "skills" / (PREFIX + "shared") / "SKILL.md"
        path.write_text(path.read_text(encoding="utf-8").replace("None known.", "Watch out."),
                        encoding="utf-8")
        report = self.run_sync(repo=wt_repo)
        self.assertEqual((report.imported, report.conflicts), ([PREFIX + "shared"], []))
        [copy] = self.copies()
        for text in (copy.body, path.read_text(encoding="utf-8")):
            self.assertIn("my way, twice.", text)
            self.assertIn("Watch out.", text)

    def test_a_copy_left_half_written_is_taken_up_by_the_next_run(self):
        real_put = materialized.Rows.put
        for crash in ("write", "row"):
            with self.subTest(crash=crash):
                name = "s" + crash
                shared = self.valid(name, repos=[self.repo.id, self.repo2.id])
                self.run_sync(repo=self.repo2)
                path = self.root2 / ".claude" / "skills" / (PREFIX + name) / "SKILL.md"
                path.write_text(path.read_text(encoding="utf-8").replace(
                    "1. Do %s." % name, "1. Do %s my way." % name), encoding="utf-8")

                def crashing_put(rows, row, shared_id=shared.id):
                    if row.item_id != shared_id:  # the copy's row, after its folder write
                        raise RuntimeError("crash")
                    return real_put(rows, row)

                if crash == "write":
                    with self.failing("write", when=lambda n: n == "SKILL.md"):
                        self.run_sync(repo=self.repo2)
                else:
                    with mock.patch.object(materialized.Rows, "put", crashing_put):
                        with self.assertRaises(RuntimeError):
                            self.run_sync(repo=self.repo2)
                fork = self.fork_of(shared)
                self.assertEqual(self.run_sync(repo=self.repo2).conflicts, [])
                text = path.read_text(encoding="utf-8")
                parsed = parse_skill_md(text)
                assert parsed is not None
                self.assertEqual(parsed.item_id, fork.id)
                self.assertIn("my way", text)
                self.assertEqual(self.run_sync(repo=self.repo2).written, [])


    def test_an_edit_of_a_copy_left_half_written_is_judged_as_an_edit_of_the_copy(self):
        shared = self.half_written_copy()
        self.policy(edits_confirm="propose")
        notes = self.folder("shared") / "notes.md"
        notes.write_text("later notes", encoding="utf-8")
        for _ in range(2):
            self.assertEqual(self.run_sync().written, [])
        [copy] = [i for i in self.copies() if i.forked_from == shared.id]
        [proposal] = db.proposals(self.conn)
        self.assertEqual((proposal.item_id, proposal.files.get("notes.md")),
                         (copy.id, "later notes"))
        self.assertEqual(notes.read_text(encoding="utf-8"), "later notes")

    def test_a_copy_left_half_written_then_widened_and_unconfirmed_is_not_confirmed(self):
        shared = self.half_written_copy()
        [copy] = [i for i in self.copies() if i.forked_from == shared.id]
        copy.user_scope, copy.status = True, "unconfirmed"  # as a merge that widens it leaves it
        items.put(self.conn, copy)
        self.assertEqual(self.run_sync().imported, [])
        after = self.get(copy)
        self.assertEqual((after.status, after.confirmations), ("unconfirmed", copy.confirmations))
        self.assertEqual([i for i in self.copies() if i.forked_from == copy.id], [])


class PauseTest(ChangesCase):
    def test_a_pause_completed_after_the_run_decided_to_learn_holds_edits_until_resume(self):
        root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        shared = self.valid("shared", repos=[self.repo.id, resolve_repo(str(root2)).id])
        own = self.valid("own")
        self.valid("gone")
        self.run_sync()
        self.pause()
        texts = {name: self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)
                 for name in ("shared", "own")}
        shutil.rmtree(str(self.folder("gone")))
        report = self.run_sync()
        self.assertEqual((report.imported, report.tombstoned, report.written), ([], [], []))
        for name, text in texts.items():
            self.assertEqual(self.skill_md(name).read_text(encoding="utf-8"), text)
        self.assertEqual((self.get(own).body, self.get(shared).body), (own.body, shared.body))
        self.assertEqual(([i for i in items.live(self.conn) if i.forked_from],
                          self.tombstoned_here()), ([], []))
        self.pause(False)
        report = self.run_sync()
        self.assertEqual((sorted(report.imported), report.tombstoned),
                         ([PREFIX + "own", PREFIX + "shared"], [PREFIX + "gone"]))
        self.assertIn("my way", self.get(own).body)

    def test_a_formatting_edit_during_a_pause_is_left_as_written_until_resume(self):
        self.valid("x")
        self.run_sync()
        self.pause()
        text = self.edit_skill_md("x", "1. Do x.", "1. Do x.   ")
        self.assertEqual(self.run_sync().written, [])
        self.assertEqual(self.skill_md("x").read_text(encoding="utf-8"), text)
        self.pause(False)
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])

    def test_an_edit_of_a_copy_left_half_written_is_held_while_paused_and_imported_at_resume(self):
        shared = self.half_written_copy()
        self.pause()
        text = self.edit_skill_md("shared", "my way.", "my way, paused.")
        self.assertEqual(self.run_sync().written, [])
        self.assertEqual(self.skill_md("shared").read_text(encoding="utf-8"), text)
        self.pause(False)
        self.assertEqual(self.run_sync().imported, [PREFIX + "shared"])
        [copy] = [i for i in items.live(self.conn) if i.forked_from == shared.id]
        for found in (copy.body, self.skill_md("shared").read_text(encoding="utf-8")):
            self.assertIn("my way, paused.", found)


    def test_an_edit_read_during_a_pause_and_put_back_before_resume_is_not_stored(self):
        cases = (("shared-global", {"shared_edits": "global"}, "_import"),
                 ("own-propose", {"edits_confirm": "propose"}, "_propose"))
        for name, policy, publish in cases:
            with self.subTest(publish=publish):
                self.policy(**policy)
                if publish == "_import":
                    self.shared(name)  # stored there, the edit would reach the other repository
                else:
                    self.valid(name)
                self.run_sync()
                original = self.skill_md(name).read_bytes()
                real_edit, real_publish = edits._Detector.edit, getattr(edits._Detector, publish)

                def edit(detector, fdir, folder, *args, name=name, **kw):
                    if folder == PREFIX + name:
                        self.pause()
                        self.edit_skill_md(name, "1. Do %s." % name, "1. A passing thought.")
                    return real_edit(detector, fdir, folder, *args, **kw)

                def put_back(detector, *args, name=name, original=original,
                             real_publish=real_publish, **kw):
                    self.skill_md(name).write_bytes(original)
                    self.pause(False)
                    return real_publish(detector, *args, **kw)

                with mock.patch.object(edits._Detector, "edit", edit), \
                        mock.patch.object(edits._Detector, publish, put_back):
                    self.run_sync()
                self.run_sync()
                self.assertNotIn("passing thought", self.store_text())
                self.assertEqual(self.skill_md(name).read_bytes(), original)


class ProposeTest(ChangesCase):
    def setUp(self):
        super().setUp()
        self.policy()

    def policy(self, **values: str) -> None:
        values.setdefault("edits_confirm", "propose")
        self.env.paths.config.write_text(json.dumps(values), encoding="utf-8")

    def proposed(self) -> List[db.Proposal]:
        return db.proposals(self.conn)

    def edited(self, name="x", text="1. Do x my way.") -> Item:
        """A synced skill whose folder the person edited, held as a proposal by a sync."""
        item = self.valid(name, status="unconfirmed")
        self.run_sync()
        self.edit_skill_md(name, "1. Do %s." % name, text)
        report = self.run_sync()
        self.assertEqual((report.imported, report.written, report.conflicts), ([], [], []))
        return item

    def accept(self, proposal: db.Proposal) -> str:
        return review.accept(self.conn, self.env.paths, proposal.id,
                             load_config(self.env.paths.config), str(self.home))

    def test_an_edit_is_held_as_a_proposal_and_the_folder_left_as_written(self):
        item = self.edited()
        written = snapshot(self.skills)
        [proposal] = self.proposed()
        self.assertEqual((proposal.item_id, proposal.repo_id, proposal.folder),
                         (item.id, self.repo.id, PREFIX + "x"))
        self.assertIn("my way", proposal.body)
        after = self.get(item)
        self.assertEqual((after.version, after.status, after.body),
                         (item.version, "unconfirmed", item.body))
        self.run_sync()
        self.assertEqual(snapshot(self.skills), written)
        self.assertEqual([p.id for p in self.proposed()], [proposal.id])
        self.assertIn(item.id, [r["item_id"] for r in db.review_pending(self.conn, self.repo.id)])

    def test_accepting_marks_the_persons_own_edit_seen(self):
        item = self.edited()
        [proposal] = self.proposed()
        review.mark_seen(self.conn, [item.id])  # the person saw the proposal, then accepts it
        self.accept(proposal)
        pending = db.review_pending(self.conn, self.repo.id)
        self.assertNotIn(item.id, [r["item_id"] for r in pending])

    def test_a_newer_edit_replaces_the_pending_proposal(self):
        self.edited()
        [first] = self.proposed()
        self.edit_skill_md("x", "1. Do x my way.", "1. Do x another way.")
        self.run_sync()
        [second] = self.proposed()
        self.assertNotEqual(second.id, first.id)
        self.assertIn("another way", second.body)

    def test_accepting_imports_it_confirmed_and_the_next_sync_rewrites_the_folder(self):
        item = self.edited()
        [proposal] = self.proposed()
        self.assertEqual(self.accept(proposal), item.id)
        after = self.get(item)
        self.assertEqual((after.status, after.confirmations), ("confirmed", item.confirmations + 1))
        self.assertIn("my way", after.body)
        self.assertEqual(self.proposed(), [])
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])
        text = self.skill_md("x").read_text(encoding="utf-8")
        self.assertIn("my way", text)
        self.assertNotIn(UNCONFIRMED_LINE, text)
        self.assertEqual((self.run_sync().written, self.proposed()), ([], []))

    def test_a_busy_store_after_a_committed_accept_leaves_its_files_pending(self):
        item = self.edited()
        other = self.edited("y", "1. Do y my way.")
        [first] = [p for p in self.proposed() if p.item_id == item.id]
        [second] = [p for p in self.proposed() if p.item_id == other.id]
        busy = sqlite3.OperationalError("database is locked")
        with mock.patch.object(items, "_do_piece", side_effect=busy):
            accepted = self.accept(first)
        self.assertEqual((accepted, getattr(accepted, "files_pending")), (item.id, True))
        self.assertIn("my way", self.get(item).body)
        self.assertEqual([p.id for p in self.proposed()], [second.id])
        accepted = self.accept(second)  # the next id goes on
        self.assertEqual((accepted, getattr(accepted, "files_pending")), (other.id, False))
        self.run_sync()  # the queued store files are written
        mirror = self.env.paths.skills / item.id / "SKILL.md"
        self.assertIn("my way", mirror.read_text(encoding="utf-8"))

    def test_an_edit_after_accepting_is_proposed_against_the_accepted_version(self):
        item = self.edited()
        [proposal] = self.proposed()
        self.accept(proposal)
        accepted = self.get(item)
        self.edit_skill_md("x", "1. Do x my way.", "1. Do x my way, twice.")
        report = self.run_sync()
        self.assertEqual((report.imported, report.conflicts, self.log_events("edit-rejected")),
                         ([], [], []))
        [second] = self.proposed()
        self.assertIn("twice", second.body)
        self.assertEqual((second.version, self.get(item).body), (accepted.version, accepted.body))

    def test_rejecting_drops_it_and_the_next_sync_writes_the_stored_version_back(self):
        item = self.edited()
        [proposal] = self.proposed()
        review.reject(self.conn, self.env.paths, proposal.id)
        self.assertEqual(self.proposed(), [])
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])
        self.assertNotIn("my way", self.skill_md("x").read_text(encoding="utf-8"))
        self.assertEqual((self.get(item).version, self.proposed()), (item.version, []))

    def test_a_rejection_during_the_sync_that_judges_the_edit_is_not_undone(self):
        item = self.edited()
        [proposal] = self.proposed()
        real = edits._Detector._propose

        def reject_first(detector, *args, **kw):
            review.reject(self.conn, self.env.paths, proposal.id)
            return real(detector, *args, **kw)

        with mock.patch.object(edits._Detector, "_propose", reject_first):
            written = self.run_sync().written
        self.assertEqual(self.proposed(), [])
        written += self.run_sync().written
        self.assertEqual(written, [PREFIX + "x"])  # the stored version, written back once
        self.assertNotIn("my way", self.skill_md("x").read_text(encoding="utf-8"))
        self.assertEqual((self.get(item).version, self.proposed()), (item.version, []))

    def accepted_while_judged(self, judged: str, **policy: str) -> str:
        """A shared skill whose edit here is held as a proposal, edited again, and the run that
        judges the newer edit under `policy` reaching `judged` (a `_Detector` method) just as
        the person accepts the proposal as a copy. That run leaves the folder as it is and
        reports nothing; the copy's id is returned."""
        self.shared()
        self.run_sync()
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared my way.")
        self.run_sync()
        [first] = self.proposed()
        self.edit_skill_md("shared", "my way.", "my way, twice.")
        self.policy(**policy)
        before = snapshot(self.skills)
        real = getattr(edits._Detector, judged)
        forks = []  # type: List[str]

        def accept_first(detector, *args, **kw):
            forks.append(self.accept(first))
            return real(detector, *args, **kw)

        with mock.patch.object(edits._Detector, judged, accept_first):
            self.assertEqual(self.run_sync().conflicts, [])
        self.assertEqual(snapshot(self.skills), before)
        self.assertEqual(self.run_sync().conflicts, [])
        return forks[0]

    def test_a_copy_accepted_during_the_sync_that_judges_a_newer_edit_leaves_the_folder(self):
        fork = self.accepted_while_judged("_propose")
        [second] = self.proposed()
        self.assertEqual((second.item_id, "twice" in second.body), (fork, True))

    def test_a_copy_accepted_during_the_sync_that_copies_a_newer_edit_leaves_the_folder(self):
        fork = self.accepted_while_judged("_fork", edits_confirm="yes")
        landed = items.get(self.conn, fork)
        assert landed is not None
        self.assertIn("twice", landed.body)
        self.assertIn("twice", self.skill_md("shared").read_text(encoding="utf-8"))

    def proposed_again(self, item: Item, setting: str) -> str:
        """The folder of `item`, whose last proposal was decided and which was edited again
        since, held as a proposal by a sync, then judged by another sync under `setting`: the
        body that lands (the proposal, whose id stays, or the store's)."""
        self.run_sync()
        [second] = [p for p in self.proposed() if p.item_id == item.id]
        self.policy(edits_confirm=setting)
        self.run_sync()
        if setting != "propose":
            return self.get(item).body
        [again] = [p for p in self.proposed() if p.item_id == item.id]
        self.assertEqual(again.id, second.id)
        return again.body

    def test_an_edit_after_accepting_keeps_the_store_change_the_proposal_took_in(self):
        for setting in ("propose", "yes"):
            with self.subTest(edits_confirm=setting):
                self.policy()
                name = "x-" + setting
                item = self.edited(name, "1. Do %s my way." % name)
                moved = self.get(item)
                moved.body = moved.body.replace("Check %s." % name, "Check %s twice." % name)
                items.put(self.conn, moved)  # the store's own change, which the proposal takes in
                self.run_sync()
                [first] = [p for p in self.proposed() if p.item_id == item.id]
                self.accept(first)
                self.edit_skill_md(name, "my way.", "my way, again.")
                body = self.proposed_again(item, setting)
                self.assertEqual([t in body for t in ("Check %s twice." % name, "my way, again")],
                                 [True, True])

    def test_an_unrelated_edit_after_rejecting_does_not_bring_the_rejected_text_back(self):
        for setting, formatted in (("propose", False), ("yes", False), ("propose", True),
                                   ("yes", True)):
            with self.subTest(edits_confirm=setting, formatted=formatted):
                self.policy()
                name = "x-%s-%s" % (setting, "f" if formatted else "e")
                item = self.edited(name, "1. Do %s my way." % name)
                [first] = [p for p in self.proposed() if p.item_id == item.id]
                review.reject(self.conn, self.env.paths, first.id)
                if formatted:
                    # Only formatting changed, recorded as read, and the write-back failed.
                    self.edit_skill_md(name, "None known.", "None known.   ")
                    with mock.patch.object(sync, "_apply", side_effect=OSError("write-back")):
                        self.run_sync()
                self.edit_skill_md(name, "Check %s." % name, "Check %s by hand." % name)
                body = self.proposed_again(item, setting)
                self.assertEqual(("my way" in body, "by hand" in body), (False, True))

    def test_an_edit_after_rejecting_a_confirmation_does_not_confirm(self):
        self.valid("x", status="unconfirmed")
        self.run_sync()
        self.edit_skill_md("x", UNCONFIRMED_LINE + "\n", "")
        self.run_sync()
        [first] = self.proposed()
        review.reject(self.conn, self.env.paths, first.id)
        self.edit_skill_md("x", "Check x.", "Check x by hand.")
        self.run_sync()
        [second] = self.proposed()
        self.assertEqual((second.confirms, "by hand" in second.body), (False, True))

    def test_a_rejected_edit_leaves_no_text_in_the_database_once_written_back(self):
        self.edited()
        [proposal] = self.proposed()
        review.reject(self.conn, self.env.paths, proposal.id)
        # Edited again before the write-back: a second proposal, also rejected.
        self.edit_skill_md("x", "Check x.", "Check x by hand.")
        for _ in range(2):
            self.run_sync()
        [second] = self.proposed()
        review.reject(self.conn, self.env.paths, second.id)
        for _ in range(2):
            self.run_sync()
        dump = "\n".join(self.conn.iterdump())
        self.assertEqual(("my way" in dump, "by hand" in dump), (False, False))

    def refused_again(self, item: Item, setting: str, old: str, new: str) -> None:
        """Under `setting`, the folder of `item`, whose last proposal was decided, edited again
        in a part where the store holds other text than the folder showed: nothing is proposed
        or imported, and the folder is left as written."""
        before = self.get(item)
        self.policy(edits_confirm=setting)
        text = self.edit_skill_md(item.name, old, new)
        self.run_sync()
        after = self.get(item)
        self.assertEqual(([p for p in self.proposed() if p.item_id == item.id],
                          (after.version, after.description, after.body),
                          self.skill_md(item.name).read_text(encoding="utf-8")),
                         ([], (before.version, before.description, before.body), text))

    def test_a_part_the_store_changed_edited_again_after_accepting_is_refused(self):
        for setting in ("propose", "yes"):
            with self.subTest(edits_confirm=setting):
                self.policy()
                name = "x-" + setting
                item = self.valid(name, status="unconfirmed")
                self.run_sync()
                self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)
                moved = self.get(item)
                moved.body = moved.body.replace("Check %s." % name, "Check %s twice." % name)
                items.put(self.conn, moved)  # the store's own change, which the proposal takes in
                self.run_sync()
                [first] = [p for p in self.proposed() if p.item_id == item.id]
                self.accept(first)
                # The folder still shows Verification as it was before the store changed it.
                self.refused_again(item, setting, "Check %s." % name, "Check %s by hand." % name)
                self.assertIn("Check %s twice." % name, self.get(item).body)

    def test_a_part_edited_again_after_rejecting_it_is_refused(self):
        for setting in ("propose", "yes"):
            for part in ("description", "body"):
                with self.subTest(edits_confirm=setting, part=part):
                    self.policy()
                    name = "x-%s-%s" % (setting, part)
                    item = self.valid(name, status="unconfirmed")
                    self.run_sync()
                    old = item.description if part == "description" else "1. Do %s." % name
                    self.edit_skill_md(name, old, old + " Rejected words.")
                    self.run_sync()
                    [first] = [p for p in self.proposed() if p.item_id == item.id]
                    review.reject(self.conn, self.env.paths, first.id)
                    self.refused_again(item, setting, "Rejected words.", "Rejected words. More.")

    def edited_in_both_folders(self, prefix: str) -> None:
        """A pending proposal carried over by a change of the prefix to `prefix`, and the
        folder now desired edited as well: over several syncs the carried folder keeps the
        proposal and its id and the new folder is left as written; once the proposal is
        accepted, the old folder goes and the new folder's edit is proposed."""
        self.edited()
        [proposal] = self.proposed()
        self.policy(prefix=prefix)
        self.run_sync()
        new = self.skills / (prefix + "x") / "SKILL.md"
        text = new.read_text(encoding="utf-8").replace("Check x.", "Check x in the new folder.")
        new.write_text(text, encoding="utf-8")
        for _ in range(3):
            self.assertEqual(self.run_sync().conflicts, [])
            self.assertEqual([(p.id, p.folder) for p in self.proposed()],
                             [(proposal.id, PREFIX + "x")])
        self.assertEqual(new.read_text(encoding="utf-8"), text)
        self.accept(proposal)
        self.assertEqual(self.run_sync().conflicts, [])
        [second] = self.proposed()
        self.assertEqual((second.folder, "my way" in second.body, "new folder" in second.body),
                         (prefix + "x", True, True))
        self.assertFalse(self.folder("x").exists())

    def test_an_edit_in_a_folder_judged_before_the_carried_one_waits_for_its_proposal(self):
        self.edited_in_both_folders("a-")

    def test_an_edit_in_a_folder_judged_after_the_carried_one_waits_for_its_proposal(self):
        self.edited_in_both_folders("z-")

    def confirmation_held(self) -> Item:
        """An unconfirmed shared skill whose "not yet confirmed" line was removed here."""
        shared = self.shared(status="unconfirmed")
        self.run_sync()
        self.edit_skill_md("shared", UNCONFIRMED_LINE + "\n", "")
        return shared

    def test_a_confirmation_made_while_the_run_judges_it_is_not_proposed(self):
        shared = self.confirmation_held()
        real = edits._Detector._propose

        def confirm_first(detector, *args, **kw):
            review.confirm(self.conn, [shared.id])
            return real(detector, *args, **kw)

        with mock.patch.object(edits._Detector, "_propose", confirm_first):
            self.run_sync()
        self.assertEqual(self.proposed(), [])
        self.run_sync()
        self.assertEqual((self.proposed(), [i for i in items.live(self.conn) if i.forked_from]),
                         ([], []))

    def test_accepting_a_confirmation_of_a_skill_confirmed_since_copies_nothing(self):
        shared = self.confirmation_held()
        self.run_sync()
        [proposal] = self.proposed()
        review.confirm(self.conn, [shared.id])
        confirmed = self.get(shared)
        self.assertEqual(self.accept(proposal), shared.id)
        after = self.get(shared)
        self.assertEqual((after.status, after.confirmations),
                         ("confirmed", confirmed.confirmations))
        self.assertEqual(([i for i in items.live(self.conn) if i.forked_from],
                          self.tombstoned_here(), self.proposed()), ([], [], []))
        self.assertEqual(self.run_sync().conflicts, [])

    def test_a_prefix_change_carries_a_pending_proposal_and_its_folder(self):
        self.edited()
        [proposal] = self.proposed()
        self.policy(prefix="my-")
        for _ in range(2):
            self.assertEqual(self.run_sync().conflicts, [])
            self.assertEqual([p.id for p in self.proposed()], [proposal.id])
        self.assertIn("my way", self.skill_md("x").read_text(encoding="utf-8"))
        self.accept(proposal)
        self.run_sync()
        self.assertFalse(self.folder("x").exists())
        self.assertIn("my way", (self.skills / "my-x" / "SKILL.md").read_text(encoding="utf-8"))

    def test_a_rename_carries_a_pending_proposal_when_another_skill_takes_the_old_name(self):
        item = self.edited()
        [proposal] = self.proposed()
        renamed = self.get(item)
        renamed.name = "y"
        items.put(self.conn, renamed)
        other = self.valid("x")
        for _ in range(2):
            self.run_sync()
            self.assertEqual([p.id for p in self.proposed()], [proposal.id])
            self.assertIn("my way", self.skill_md("x").read_text(encoding="utf-8"))
        self.accept(proposal)
        self.run_sync()
        self.assertEqual((self.read_id("x"), self.read_id("y")), (other.id, item.id))
        self.assertIn("my way", self.skill_md("y").read_text(encoding="utf-8"))

    def test_a_pause_completed_after_the_run_decided_to_learn_keeps_the_proposal_held(self):
        self.edited()
        held = self.proposed()
        self.pause()
        text = self.edit_skill_md("x", "1. Do x my way.", "1. Do x another way.")
        self.assertEqual(self.run_sync().written, [])
        self.assertEqual((self.proposed(), self.skill_md("x").read_text(encoding="utf-8")),
                         (held, text))
        self.pause(False)
        self.run_sync()
        [after] = self.proposed()
        self.assertIn("another way", after.body)

    def test_a_folder_refused_or_put_back_during_a_pause_keeps_its_proposal(self):
        self.edited("refused", "1. Do refused my way.")
        self.edited("back", "1. Do back my way.")
        held = sorted(p.id for p in self.proposed())
        self.pause()
        self.edit_skill_md("refused", "my way.", "my way, see %s/notes." % self.home)
        self.edit_skill_md("back", "1. Do back my way.", "1. Do back.")
        report = self.run_sync()
        self.assertEqual((report.conflicts, report.written), ([], []))
        self.assertEqual(sorted(p.id for p in self.proposed()), held)
        self.assertEqual(self.log_events("edit-rejected"), [])
        self.pause(False)
        report = self.run_sync()
        self.assertEqual([c.folder for c in report.conflicts], [PREFIX + "refused"])
        self.assertEqual((self.proposed(), len(self.log_events("edit-rejected"))), ([], 1))

    def test_an_edit_of_a_skill_removed_or_changed_while_judged_is_not_proposed(self):
        real = edits._Detector._propose
        for change in ("remove", "save"):
            with self.subTest(change=change):
                item = self.valid("x-" + change)
                self.run_sync()
                text = self.edit_skill_md(item.name, "1. Do %s." % item.name,
                                          "1. Do %s my way." % item.name)

                def change_first(detector, *args, item=item, change=change, **kw):
                    other = self.env.conn()
                    try:
                        if change == "remove":
                            review.remove(other, self.env.paths, item.id, self.repo.id)
                        else:
                            moved = items.get(other, item.id)
                            assert moved is not None
                            moved.body = moved.body.replace("None known.", "Watch out.")
                            items.put(other, moved)
                    finally:
                        other.close()
                    return real(detector, *args, **kw)

                with mock.patch.object(edits._Detector, "_propose", change_first):
                    self.assertEqual(self.run_sync().written, [])
                self.assertEqual(
                    (self.proposed(), self.skill_md(item.name).read_text(encoding="utf-8")),
                    ([], text))
                self.run_sync()
                self.assertEqual([(p.item_id, p.version) for p in self.proposed()],
                                 [(item.id, self.get(item).version)] if change == "save" else [])

    def test_putting_the_folder_back_drops_the_proposal(self):
        self.edited()
        self.edit_skill_md("x", "1. Do x my way.", "1. Do x.")
        self.run_sync()
        self.assertEqual(self.proposed(), [])

    def test_a_proposal_whose_item_changed_since_is_refused_and_dropped(self):
        item = self.edited()
        [proposal] = self.proposed()
        changed = self.get(item)
        changed.description = "Use when x is needed at once."
        items.put(self.conn, changed)
        with self.assertRaises(review.Refused) as caught:
            self.accept(proposal)
        self.assertEqual(caught.exception.code, "store-changed")
        self.assertEqual((self.proposed(), self.get(item).body), ([], item.body))

    def test_accepting_a_shared_skill_follows_shared_edits(self):
        root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        repo2 = resolve_repo(str(root2))
        for value in ("local", "global"):
            with self.subTest(shared_edits=value):
                self.policy(shared_edits=value)
                name = "shared-" + value
                shared = self.valid(name, title="Shared procedure", repos=[self.repo.id, repo2.id])
                self.run_sync(repo=repo2)
                self.run_sync()
                self.edit_skill_md(name, "1. Do %s." % name, "1. Do %s my way." % name)
                self.run_sync()
                [proposal] = self.proposed()
                target = self.accept(proposal)
                self.assertEqual(target == shared.id, value == "global")
                landed = items.get(self.conn, target)
                assert landed is not None
                self.assertEqual(landed.title, shared.title)
                self.assertEqual(landed.status, "confirmed")
                self.assertIn("my way", landed.body)
                self.assertEqual("my way" in self.get(shared).body, value == "global")
                self.run_sync()
                text = self.skill_md(name).read_text(encoding="utf-8")
                parsed = parse_skill_md(text)
                assert parsed is not None
                self.assertEqual((parsed.item_id, "my way" in text), (target, True))
                self.assertEqual(self.proposed(), [])

    def copy_proposed(self) -> Tuple[str, db.Proposal]:
        """A shared skill whose edit here was accepted as this repository's copy, then edited
        again before the next sync took the folder up: (the copy's id, the proposal held for
        the copy)."""
        root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        repo2 = resolve_repo(str(root2))
        shared = self.valid("shared", repos=[self.repo.id, repo2.id])
        self.run_sync()
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared my way.")
        self.run_sync()
        [first] = self.proposed()
        fork = self.accept(first)
        self.assertNotEqual(fork, shared.id)
        self.edit_skill_md("shared", "1. Do shared my way.", "1. Do shared my way, twice.")
        report = self.run_sync()
        self.assertEqual(report.conflicts, [])
        [second] = self.proposed()
        self.assertEqual(second.item_id, fork)
        return fork, second

    def test_an_edit_after_accepting_a_copy_is_proposed_for_the_copy(self):
        fork, second = self.copy_proposed()
        self.assertIn("twice", second.body)
        self.accept(second)
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([PREFIX + "shared"], []))
        text = self.skill_md("shared").read_text(encoding="utf-8")
        parsed = parse_skill_md(text)
        assert parsed is not None
        self.assertEqual((parsed.item_id, "twice" in text), (fork, True))
        self.assertEqual((self.run_sync().written, self.proposed()), ([], []))

    def test_a_folder_put_back_after_a_second_accepted_copy_edit_is_held_not_overwritten(self):
        fork, second = self.copy_proposed()
        self.accept(second)
        put_back = self.edit_skill_md("shared", "1. Do shared my way, twice.",
                                      "1. Do shared my way.")
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([], []))
        self.assertEqual(self.skill_md("shared").read_text(encoding="utf-8"), put_back)
        [third] = self.proposed()
        self.assertEqual((third.item_id, "twice" in third.body), (fork, False))

    def test_rejecting_an_edit_of_a_copy_writes_the_copy_back(self):
        fork, second = self.copy_proposed()
        review.reject(self.conn, self.env.paths, second.id)
        self.assertEqual(self.run_sync().written, [PREFIX + "shared"])
        text = self.skill_md("shared").read_text(encoding="utf-8")
        parsed = parse_skill_md(text)
        assert parsed is not None
        self.assertEqual((parsed.item_id, "twice" in text, self.proposed()), (fork, False, []))

    def test_a_folder_put_back_after_its_copy_was_copied_again_is_held_for_the_new_copy(self):
        fork, second = self.copy_proposed()
        items.add_repo(self.conn, fork, resolve_repo(str(self.work / "other")).id)
        target = self.accept(second)  # the copy lives elsewhere now: accepted as its own copy
        landed = items.get(self.conn, target)
        assert landed is not None
        self.assertEqual(landed.forked_from, fork)
        put_back = self.edit_skill_md("shared", "1. Do shared my way, twice.",
                                      "1. Do shared my way.")
        report = self.run_sync()
        self.assertEqual((report.written, report.conflicts), ([], []))
        self.assertEqual(self.skill_md("shared").read_text(encoding="utf-8"), put_back)
        self.assertTrue((self.folder("shared") / "notes.md").is_file())
        [third] = self.proposed()
        self.assertEqual((third.item_id, "twice" in third.body), (target, False))

    def before_its_transaction(self, action: Callable[[sqlite3.Connection], object]):
        """Run `action` on a second connection when this connection next opens a write
        transaction, before it takes the lock: another command between a read and a write."""
        real = db.transaction
        fired = []  # type: List[bool]

        @contextmanager
        def hooked(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            if not fired and conn is self.conn:
                fired.append(True)
                other = self.env.conn()
                try:
                    action(other)
                finally:
                    other.close()
            with real(conn) as joined:
                yield joined

        return mock.patch.object(db, "transaction", hooked)

    def test_accept_rechecks_a_removal_from_the_repository_made_meanwhile(self):
        root2 = fake_repo(self.work / "other", remote="https://example.test/acme/other.git")
        repo2 = resolve_repo(str(root2))
        shared = self.valid("shared", repos=[self.repo.id, repo2.id])
        self.run_sync()
        self.edit_skill_md("shared", "1. Do shared.", "1. Do shared my way.")
        self.run_sync()
        [proposal] = self.proposed()

        def remove_here(other: sqlite3.Connection) -> None:
            review.remove(other, self.env.paths, shared.id, self.repo.id)

        with self.before_its_transaction(remove_here), self.assertRaises(review.Refused) as caught:
            self.accept(proposal)
        self.assertEqual(caught.exception.code, "not-in-scope")
        self.assertEqual([i for i in items.live(self.conn) if i.forked_from], [])
        self.assertNotIn(shared.id, [i.id for i in items.in_scope(self.conn, self.repo.id)])
        self.assertEqual((self.proposed(), self.get(shared).body), ([], shared.body))

    def test_a_proposal_decided_meanwhile_is_refused(self):
        for first in ("accept", "reject"):
            with self.subTest(first=first):
                item = self.edited("x-" + first, "1. Do x-%s my way." % first)
                [proposal] = self.proposed()
                cfg = load_config(self.env.paths.config)

                def decide(other: sqlite3.Connection) -> None:
                    if first == "accept":
                        review.accept(other, self.env.paths, proposal.id, cfg, str(self.home))
                    else:
                        review.reject(other, self.env.paths, proposal.id)

                with self.before_its_transaction(decide), \
                        self.assertRaises(review.Refused) as caught:
                    if first == "accept":
                        review.reject(self.conn, self.env.paths, proposal.id)
                    else:
                        self.accept(proposal)
                self.assertEqual(caught.exception.code, "proposal-decided")
                self.assertEqual("my way" in self.get(item).body, first == "accept")
                self.assertEqual(self.proposed(), [])


class CheckoutTest(ChangesCase):
    def setUp(self):
        super().setUp()
        self.wt = fake_worktree(self.root, self.work / "wt")
        self.wt_repo = resolve_repo(str(self.wt))
        self.assertEqual(self.wt_repo.id, self.repo.id)

    def wt_folder(self, name):
        return self.wt / ".claude" / "skills" / (PREFIX + name)

    def test_each_checkout_keeps_its_own_rows(self):
        self.valid("x")
        self.run_sync()
        self.run_sync(repo=self.wt_repo)
        main = materialized.done_rows(self.conn, self.repo.id, self.repo.root)
        wt = materialized.done_rows(self.conn, self.repo.id, self.wt_repo.root)
        self.assertEqual((list(main), list(wt)), ([PREFIX + "x"], [PREFIX + "x"]))
        roots = [r for _, r in materialized.checkouts(self.conn)]
        self.assertCountEqual(roots, [self.repo.root, self.wt_repo.root])

    def test_a_worker_patch_synced_in_one_checkout_is_not_an_edit_in_the_other(self):
        item = self.valid("x")
        self.run_sync()
        self.run_sync(repo=self.wt_repo)
        worker = self.get(item)
        worker.body = worker.body.replace("None known.", "From the worker.")
        items.put(self.conn, worker)
        self.assertEqual(self.run_sync().written, [PREFIX + "x"])
        report = self.run_sync(repo=self.wt_repo)
        self.assertEqual((report.imported, report.conflicts), ([], []))
        self.assertEqual(report.written, [PREFIX + "x"])
        after = self.get(item)
        self.assertEqual((after.version, after.confirmations), (worker.version, 0))
        self.assertIn("From the worker.",
                      (self.wt_folder("x") / "SKILL.md").read_text(encoding="utf-8"))

    def test_a_skill_created_in_one_checkout_is_not_tombstoned_by_the_other(self):
        self.valid("a")
        self.run_sync(repo=self.wt_repo)
        b = self.valid("b")
        self.run_sync()
        report = self.run_sync(repo=self.wt_repo)
        self.assertEqual((report.tombstoned, report.written), ([], [PREFIX + "b"]))
        self.assertEqual(self.tombstoned_here(), [])
        parsed = parse_skill_md((self.wt_folder("b") / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(parsed.item_id if parsed else None, b.id)


class NoSkillsFolderTest(ChangesCase):
    def test_rows_of_a_removed_skills_folder_are_dropped_not_wiped_each_run(self):
        item = self.valid("a")
        self.run_sync()
        shutil.rmtree(str(self.root / ".claude"))
        self.archive(item)
        for _ in range(2):
            report = self.run_sync()
            self.assertFalse(report.wiped)
            self.assertEqual(self.all_rows(), [])
        self.assertFalse((self.root / ".claude").exists())


if __name__ == "__main__":
    unittest.main()
