import multiprocessing
import os
import sqlite3
import stat
import threading
from contextlib import closing
from typing import Callable, List, Optional
from unittest import mock
import unittest

from claudalyst import db
from claudalyst.paths import ensure_dirs
from tests.helpers import TempDir, temp_env


def at(wall: float, clock: Optional[db.BootClock] = None) -> Callable[[], db.Reading]:
    """A clock read that gives `wall`, with `clock` as the boot clock."""
    return lambda: (wall, clock)


def _child(db_path, tag, barrier):
    """Open a database that may not exist yet, migrate it and write 5 runs."""
    from pathlib import Path
    barrier.wait(60)
    conn = db.connect(Path(db_path))
    try:
        db.migrate(conn)
        for i in range(5):
            db.run_started(conn, "%s-%d" % (tag, i), "acct", None, float(i))
    finally:
        conn.close()


class DbTests(unittest.TestCase):
    def setUp(self):
        ctx = temp_env()
        self.env = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def test_migrating_a_v10_store_backs_it_up_first(self):
        # Rebuild the two tables with the v10 column sets on every supported SQLite.
        for table, extra in (("items", {"title"}), ("runs", {"code", "exit_code", "api_status", "summary"})):
            columns = [r[1] for r in self.conn.execute("PRAGMA table_info(%s)" % table) if r[1] not in extra]
            self.conn.execute("CREATE TABLE old AS SELECT %s FROM %s" % (", ".join(columns), table))
            self.conn.execute("DROP TABLE " + table)
            self.conn.execute("ALTER TABLE old RENAME TO " + table)
        self.conn.execute("PRAGMA user_version = 10")
        for text in ("Run x before y; never z.", "A (b) c", "long word " * 15):
            self.conn.execute("INSERT INTO items (id,kind,status,text) VALUES (?, 'rule','confirmed',?)",
                              (text, text))
        db.migrate(self.conn)
        backup, = self.env.paths.archive.glob("state-v10-*.db")
        with closing(sqlite3.connect(backup)) as copy:
            self.assertEqual(copy.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(copy.execute("SELECT text FROM items ORDER BY id").fetchall(),
                             [tuple(row) for row in self.conn.execute("SELECT text FROM items ORDER BY id")])
        if os.name != "nt":  # POSIX permissions
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertFalse(any(row[0] for row in self.conn.execute("SELECT title FROM items")))

    @unittest.skipIf(os.name == "nt", "directory symlinks require privileges on Windows")
    def test_migration_refuses_a_linked_archive(self):
        elsewhere = self.env.home / "elsewhere"
        elsewhere.mkdir()
        self.env.paths.archive.rmdir()
        self.env.paths.archive.symlink_to(elsewhere, target_is_directory=True)
        self.conn.execute("PRAGMA user_version = 10")
        with self.assertRaises(OSError):
            db.migrate(self.conn)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 10)

    @unittest.skipIf(os.name == "nt", "descriptor-relative publication")
    def test_backup_cannot_be_redirected_by_a_replaced_archive(self):
        archive = self.env.paths.archive
        moved = self.env.paths.root / "moved"
        elsewhere = self.env.home / "elsewhere"
        elsewhere.mkdir()
        self.conn.execute("PRAGMA user_version = 10")
        fsync = os.fsync

        def move_before_publish(fd):
            if not moved.exists():
                archive.rename(moved)
                archive.symlink_to(elsewhere, target_is_directory=True)
            fsync(fd)

        with mock.patch.object(os, "fsync", side_effect=move_before_publish):
            with self.assertRaises(OSError):
                db.migrate(self.conn)
        self.assertFalse(list(elsewhere.iterdir()))
        self.assertFalse(list(moved.iterdir()))
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 10)

    def test_only_complete_backups_get_the_rollback_name(self):
        self.conn.execute("PRAGMA user_version = 10")
        def interrupted(_fd):
            self.assertFalse(list(self.env.paths.archive.glob("state-v10-*.db")))
            raise OSError("interrupted")

        with mock.patch.object(os, "fsync", side_effect=interrupted):
            with self.assertRaises(OSError):
                db.migrate(self.conn)
        self.assertFalse(list(self.env.paths.archive.iterdir()))
        db.migrate(self.conn)
        backup, = self.env.paths.archive.glob("state-v10-*.db")
        with closing(sqlite3.connect(backup)) as copy:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_backup_waits_for_a_reader_pinning_the_wal(self):
        self.conn.execute("PRAGMA user_version = 10")
        with closing(sqlite3.connect(self.env.paths.db)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM meta").fetchall()
            db.meta_set(self.conn, "sample", "committed")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                db.migrate(self.conn)
            self.assertTrue(db.is_busy(caught.exception))
            self.assertFalse(list(self.env.paths.archive.glob("*.db")))
        db.migrate(self.conn)
        backup, = self.env.paths.archive.glob("*.db")
        with closing(sqlite3.connect(backup)) as copy:
            self.assertEqual(copy.execute("SELECT value FROM meta WHERE key = 'sample'").fetchone()[0],
                             "committed")

    def test_failed_migration_discards_only_its_new_backup(self):
        archive = self.env.paths.archive
        previous = archive / "state-v10-1.db"
        previous.write_bytes(b"previous backup")
        self.conn.execute("PRAGMA user_version = 10")
        for failure in ("schema", "commit"):
            with self.subTest(failure=failure):
                def authorize(action, first, second, *_):
                    schema_write = action == sqlite3.SQLITE_PRAGMA and first == "user_version" and second is not None
                    commit = action == sqlite3.SQLITE_TRANSACTION and first == "COMMIT"
                    if (failure == "schema" and schema_write) or (failure == "commit" and commit):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                self.conn.set_authorizer(authorize)
                try:
                    with self.assertRaises(sqlite3.DatabaseError):
                        db.migrate(self.conn)
                finally:
                    self.conn.set_authorizer(lambda *_: sqlite3.SQLITE_OK)
                self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 10)
                self.assertEqual(list(archive.iterdir()), [previous])
                self.assertEqual(previous.read_bytes(), b"previous backup")

    @unittest.skipIf(os.name == "nt", "descriptor-relative archive cleanup")
    def test_failed_migration_preserves_a_replacement_archive(self):
        archive = self.env.paths.archive
        moved = self.env.paths.root / "moved"
        self.conn.execute("PRAGMA user_version = 10")

        def move_archive():
            saved, = archive.glob("*.db")
            archive.rename(moved)
            archive.mkdir()
            saved.write_bytes(b"replacement")
            return 0

        self.conn.create_function("move_archive", 0, move_archive)
        with mock.patch.object(db, "_SCHEMA", ("SELECT move_archive()", "SELECT * FROM absent")):
            with self.assertRaises(sqlite3.OperationalError):
                db.migrate(self.conn)
        self.assertEqual(list(moved.iterdir()), [])
        replacement, = archive.iterdir()
        self.assertEqual(replacement.read_bytes(), b"replacement")

    def test_a_fresh_store_starts_at_the_current_schema(self):
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertFalse(list(self.env.paths.archive.glob("*.db")))

    def test_a_new_try_clears_the_previous_codes(self):
        db.run_started(self.conn, "job", "account", None, 1)
        db.run_finished(self.conn, "job", "retry", "RunnerError", 2, "other", 1, 400, "{}")
        db.run_started(self.conn, "job", "account", None, 3)
        row = self.conn.execute("SELECT code, exit_code, api_status, summary FROM runs").fetchone()
        self.assertTrue(all(value is None for value in row))

    def test_wal_mode(self):
        mode = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_migrate_is_idempotent(self):
        db.migrate(self.conn)
        db.migrate(self.conn)
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreater(version, 0)
        names = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("repos", "sessions", "ledger", "runs", "meta", "items",
                      "item_repos", "versions", "evidence", "tombstones",
                      "materialized", "changes", "merges"):
            self.assertIn(table, names)

    def test_materialized_state_is_required_and_constrained(self):
        insert = ("INSERT INTO materialized (repo_id, checkout, checkout_root, folder, item_id, "
                  "hash, version%s) VALUES ('r', 'c', '/r', 'f', 'i', 'h', 1%s)")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(insert % ("", ""))
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(insert % (", state", ", 'other'"))
        self.conn.execute(insert % (", state", ", 'done'"))

    def test_an_older_store_gets_materialized_rows_per_checkout(self):
        self.conn.execute("DROP TABLE materialized")
        self.conn.execute("CREATE TABLE materialized (repo_id TEXT NOT NULL, folder TEXT NOT NULL,"
                          " state TEXT NOT NULL, item_id TEXT NOT NULL, hash TEXT NOT NULL,"
                          " version INTEGER NOT NULL, PRIMARY KEY (repo_id, folder, state))")
        self.conn.execute("INSERT INTO materialized VALUES ('r', 'f', 'done', 'i', 'h', 1)")
        self.conn.execute("PRAGMA user_version = %d" % (db.MATERIALIZED_SINCE - 1))
        self.conn.commit()
        db.migrate(self.conn)
        columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(materialized)")]
        self.assertIn("checkout", columns)
        self.assertIn("checkout_root", columns)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM materialized").fetchone()[0], 0)

    def test_an_older_stores_rows_move_to_the_checkout_at_the_recorded_root(self):
        from claudalyst import materialized
        root = str(self.env.home / "proj")
        db.repo_put(self.conn, db.RepoRow("r", "remote", "x", root, None))
        db.repo_put(self.conn, db.RepoRow("lossy", "path", "y", "/odd-�", None))
        self.conn.execute("DROP TABLE materialized")
        self.conn.execute("CREATE TABLE materialized (repo_id TEXT NOT NULL, folder TEXT NOT NULL,"
                          " state TEXT NOT NULL, item_id TEXT NOT NULL, hash TEXT NOT NULL,"
                          " version INTEGER NOT NULL, PRIMARY KEY (repo_id, folder, state))")
        for repo_id in ("r", "lossy", "unknown"):
            self.conn.execute("INSERT INTO materialized VALUES (?, 'f', 'done', 'i', 'h', 1)",
                              (repo_id,))
        self.conn.execute("PRAGMA user_version = %d" % (db.MATERIALIZED_SINCE - 1))
        self.conn.commit()
        db.migrate(self.conn)
        rows = self.conn.execute("SELECT repo_id, checkout, files FROM materialized").fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [("r", materialized.checkout_id(root), '{"SKILL.md": "h"}')])
        self.assertEqual(materialized.checkouts(self.conn),
                         [("r", materialized.checkout_root(root))])
        tables = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertEqual(tables & {"materialized_before_checkouts"}, set())

    def test_an_older_store_gains_the_new_item_columns_with_their_defaults(self):
        columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(items)")
                   if r["name"] not in ("forked_from", "user_pending")]
        self.conn.execute("PRAGMA foreign_keys = OFF")
        self.conn.execute("CREATE TABLE older AS SELECT %s FROM items" % ", ".join(columns))
        self.conn.execute("DROP TABLE items")
        self.conn.execute("ALTER TABLE older RENAME TO items")
        self.conn.execute("INSERT INTO items (id, kind, status) VALUES ('r-000000000001', "
                          "'rule', 'unconfirmed')")
        self.conn.execute("PRAGMA user_version = %d" % (db.ITEM_COLUMNS_SINCE - 1))
        self.conn.execute("PRAGMA foreign_keys = ON")
        db.migrate(self.conn)
        row = self.conn.execute("SELECT forked_from, user_pending FROM items").fetchone()
        self.assertEqual((row["forked_from"], row["user_pending"]), (None, 0))
        tables = {r["name"] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue({"not_shown", "file_work"} <= tables)

    def test_an_older_store_gains_proposals_and_its_applied_segments_are_recorded(self):
        self.conn.execute("DROP TABLE proposals")
        self.conn.execute("DROP TABLE applied_segments")
        self.conn.execute("INSERT INTO items (id, kind, status) VALUES ('r-000000000001', "
                          "'rule', 'unconfirmed')")
        self.conn.execute("INSERT INTO evidence (item_id, session_id, segment_ref, at) "
                          "VALUES ('r-000000000001', 's', 'seg-old', 1.0)")
        self.conn.execute("PRAGMA user_version = %d" % (db.SEGMENTS_SINCE - 1))
        db.migrate(self.conn)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT segment_ref FROM "
                                                          "applied_segments")], ["seg-old"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 0)

    def test_an_older_store_opens_a_pause_for_each_paused_repository_and_moves_its_notes(self):
        self.conn.execute("DROP TABLE pause_sessions")
        self.conn.execute("DROP TABLE pauses")
        for repo_id, paused, at in (("on", True, "100.5"), ("garbled", True, "soon"),
                                    ("future", True, "1e300"), ("off", False, "50.0")):
            db.repo_put(self.conn, db.RepoRow(repo_id, "path", repo_id, "/" + repo_id, None))
            self.conn.execute("UPDATE repos SET paused = ? WHERE id = ?", (int(paused), repo_id))
            self.conn.execute("INSERT INTO meta VALUES (?, ?)", ("paused-at:" + repo_id, at))
        self.conn.execute("INSERT INTO meta VALUES ('paused-in:s1', '100.5')")  # "on"'s pause
        self.conn.execute("INSERT INTO meta VALUES ('paused-in:s2', '7.0')")  # no open pause
        self.conn.execute("PRAGMA user_version = %d" % (db.PAUSES_SINCE - 1))
        db.migrate(self.conn)
        self.assertEqual(db.pause_intervals(self.conn, ["on"], None), [(100.5, None)])
        for repo_id in ("garbled", "future"):  # an unusable time: every record counts as paused
            self.assertEqual(db.pause_intervals(self.conn, [repo_id], None), [(0.0, None)])
        self.assertEqual(db.pause_intervals(self.conn, ["off"], None), [])
        self.assertEqual(db.pause_noted(self.conn, "on"), {"s1"})
        self.assertEqual(db.pause_intervals(self.conn, [], "s1"), [(100.5, None)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM meta WHERE key LIKE "
                                           "'paused-in:%'").fetchone()[0], 0)

    def test_a_store_that_kept_no_ended_pause_counts_its_past_as_paused(self):
        import time
        from claudalyst import pipeline  # imports this module
        from claudalyst.jobs import Job
        from claudalyst.transcript import Event
        job = Job(id="j", kind="segment", account="a", cwd="/w", repo_id="r", env_tag="t",
                  session_id="s")
        past, future = time.time() - 3600, time.time() + 3600

        def kept() -> List[float]:
            events = [Event("user", time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(when)))
                      for when in (past, future)]
            windows = pipeline.pause_windows(self.conn, job)
            return [when for when, e in zip((past, future), events)
                    if e in pipeline.unpaused(events, windows)]

        self.conn.execute("PRAGMA user_version = %d" % db.PAUSES_SINCE)  # it keeps them
        db.migrate(self.conn)
        self.assertEqual(kept(), [past, future])
        self.conn.execute("DROP TABLE pause_sessions")
        self.conn.execute("DROP TABLE pauses")
        self.conn.execute("PRAGMA user_version = %d" % (db.PAUSES_SINCE - 1))
        db.migrate(self.conn)  # nothing paused now, and no trace of what was before
        self.assertEqual(kept(), [future])

    def test_a_session_keeps_the_pauses_of_every_repository_it_was_recorded_under(self):
        self.conn.execute("DROP TABLE session_repos")
        self.conn.execute("INSERT INTO sessions (session_id, transcript_path, repo_id, account, "
                          "first_seen, last_seen) VALUES ('s1', '/t/1', 'r1', 'a', 10.0, 10.0)")
        self.conn.execute("PRAGMA user_version = %d" % (db.SESSION_REPOS_SINCE - 1))
        db.migrate(self.conn)
        db.session_seen(self.conn, "s1", "/t/1", "r2", "a", 20.0)  # a later start elsewhere
        self.assertEqual(db.session_repo(self.conn, "s1"), "r2")
        db.pause_begin(self.conn, "r1", at(30.0))
        db.pause_begin(self.conn, "r2", at(40.0))
        db.pause_begin(self.conn, "r3", at(50.0))
        self.assertEqual(db.pause_intervals(self.conn, [], "s1"), [(30.0, None), (40.0, None)])

    def test_the_pause_history_only_grows(self):
        db.pause_begin(self.conn, "r", at(10.0))
        db.pause_begin(self.conn, "r", at(20.0))  # one is open: kept as it is
        db.pause_note(self.conn, "r", "s")
        db.pause_end(self.conn, "r", at(30.0))
        db.pause_end(self.conn, "r", at(40.0))  # none is open: nothing changes
        db.pause_note(self.conn, "r", "late")  # none is open: nothing is noted
        db.pause_begin(self.conn, "r", at(50.0))
        db.pause_end(self.conn, "r", at(45.0))  # a clock set back widens the pause
        self.assertEqual(db.pause_intervals(self.conn, ["r"], None),
                         [(10.0, 30.0), (45.0, 50.0)])
        self.assertEqual(db.pause_noted(self.conn, "r"), set())
        db.pause_begin(self.conn, "other", at(60.0))
        db.pause_note(self.conn, "other", "s")  # one note per pause: the first stays
        self.assertEqual(db.pause_noted(self.conn, "other"), {"s"})
        self.assertEqual(db.pause_intervals(self.conn, [], "s"), [(10.0, 30.0), (60.0, None)])
        self.assertEqual(db.pause_intervals(self.conn, [], "late"), [])

    def test_a_pause_holds_the_wall_times_of_its_records_through_clock_steps_one_way(self):
        # Paused at wall time 1000 with the boot clock at 50 and resumed at boot clock 250,
        # the wall clock stepped at the given boot clock times by the given sizes meanwhile.
        for repo_id, steps in (("still", ()), ("back", ((100, -300),)),
                               ("forward", ((100, 500),)),
                               ("back twice", ((80, -50), (150, -400)))):
            walls = [1000.0 + (boot - 50) + sum(size for when, size in steps if when <= boot)
                     for boot in range(50, 251)]
            db.pause_begin(self.conn, repo_id, at(walls[0], ("boot", 50.0)))
            db.pause_end(self.conn, repo_id, at(walls[-1], ("boot", 250.0)))
            [(low, high)] = db.pause_intervals(self.conn, [repo_id], None)
            self.assertTrue(all(low <= wall <= (high or 0.0) for wall in walls), repo_id)
        # Rebooted during the pause, the clock stepped back 400 s at 10 s into the new boot,
        # resumed at 60 s: what was written on the new boot after the step is held.
        db.pause_begin(self.conn, "rebooted", at(1000.0, ("boot", 50.0)))
        db.pause_end(self.conn, "rebooted", at(1100.0 + 60 - 400, ("next", 60.0)))
        [(low, high)] = db.pause_intervals(self.conn, ["rebooted"], None)
        self.assertTrue(low <= 1100.0 + 10 - 400 and (high or 0.0) >= 1000.0)

    def test_a_closed_pause_holds_its_start_and_end_whatever_the_boot_clock_reads(self):
        # A missing reading at either end, another boot, or a boot clock behind the one the
        # pause began with: the boot clock may widen a pause, never narrow it.
        readings = (None, ("boot", 10.0), ("boot", 500.0), ("next", 5.0))
        n = 0
        for begun in readings:
            for ended in readings:
                for start, end in ((100.0, 200.0), (200.0, 100.0)):
                    n += 1
                    repo_id = "r%d" % n
                    db.pause_begin(self.conn, repo_id, at(start, begun))
                    db.pause_end(self.conn, repo_id, at(end, ended))
                    [(low, high)] = db.pause_intervals(self.conn, [repo_id], None)
                    self.assertLessEqual(low, min(start, end), (begun, ended))
                    self.assertGreaterEqual(high or 0.0, max(start, end), (begun, ended))

    def test_a_pause_reads_its_times_under_the_write_lock(self):
        db.repo_put(self.conn, db.RepoRow("r", "path", "r", "/r", None))
        locked = []  # type: List[bool]

        def read() -> db.Reading:
            locked.append(self.conn.in_transaction)
            return 10.0 * len(locked), None

        db.pause_begin(self.conn, "r", read)
        db.pause_end(self.conn, "r", read)
        self.assertEqual(locked, [True, True])
        self.assertEqual(db.pause_intervals(self.conn, ["r"], None), [(10.0, 20.0)])

    def test_a_pause_stays_open_while_its_repository_reads_paused(self):
        db.repo_put(self.conn, db.RepoRow("r", "path", "r", "/r", None))
        db.pause_begin(self.conn, "r", at(10.0))
        db.set_paused(self.conn, "r", True)  # paused again before the resume closed it
        db.pause_end(self.conn, "r", at(20.0))
        self.assertEqual(db.pause_intervals(self.conn, ["r"], None), [(10.0, None)])
        db.set_paused(self.conn, "r", False)
        db.pause_end(self.conn, "r", at(30.0))
        self.assertEqual(db.pause_intervals(self.conn, ["r"], None), [(10.0, 30.0)])

    def test_an_older_store_gains_the_pause_clock_columns_and_keeps_its_pauses(self):
        self.conn.execute("DROP TABLE pauses")
        self.conn.execute("CREATE TABLE pauses (id INTEGER PRIMARY KEY AUTOINCREMENT, repo_id "
                          "TEXT NOT NULL, paused_at REAL NOT NULL, resumed_at REAL)")
        self.conn.execute("INSERT INTO pauses (repo_id, paused_at) VALUES ('r', 100.0)")
        self.conn.execute("PRAGMA user_version = %d" % (db.PAUSE_CLOCK_SINCE - 1))
        db.migrate(self.conn)
        db.pause_end(self.conn, "r", at(90.0, ("boot", 5.0)))  # its start was read on no clock
        db.pause_begin(self.conn, "r", at(200.0, ("boot", 10.0)))
        db.pause_end(self.conn, "r", at(150.0, ("boot", 110.0)))  # stepped back 150 s meanwhile
        self.assertEqual(db.pause_intervals(self.conn, ["r"], None),
                         [(90.0, 100.0), (50.0, 300.0)])

    def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            with db.transaction(self.conn):
                db.meta_set(self.conn, "k", "v")
                raise RuntimeError("boom")
        self.assertIsNone(db.meta_get(self.conn, "k"))
        self.assertFalse(self.conn.in_transaction)

    def test_transaction_commits(self):
        with db.transaction(self.conn):
            db.meta_set(self.conn, "k", "v")
        self.assertEqual(db.meta_get(self.conn, "k"), "v")
        db.meta_set(self.conn, "k", "w")
        self.assertEqual(db.meta_get(self.conn, "k"), "w")

    def test_ledger_defaults_to_zeros(self):
        entry = db.ledger_get(self.conn, "s1")
        self.assertEqual((entry.offset, entry.record_id, entry.enqueued_offset),
                         (0, None, 0))

    def test_ledger_only_moves_forward(self):
        db.ledger_commit(self.conn, "s1", 100, "r100")
        db.ledger_commit(self.conn, "s1", 50, "r50")
        entry = db.ledger_get(self.conn, "s1")
        self.assertEqual((entry.offset, entry.record_id), (100, "r100"))
        db.ledger_mark_enqueued(self.conn, "s1", 180)
        db.ledger_mark_enqueued(self.conn, "s1", 160)
        self.assertEqual(db.ledger_get(self.conn, "s1").enqueued_offset, 180)
        self.assertEqual(db.ledger_get(self.conn, "s1").offset, 100)
        db.ledger_reset(self.conn, "s1", 10)
        entry = db.ledger_get(self.conn, "s1")
        self.assertEqual((entry.offset, entry.enqueued_offset), (10, 10))

    def test_a_skip_is_crossed_once_a_commit_reaches_it_and_never_before(self):
        db.ledger_mark_enqueued(self.conn, "s1", 100)  # an earlier range is outstanding
        db.ledger_skip(self.conn, "s1", 200)
        db.ledger_skip(self.conn, "s1", 300)  # an adjoining skip
        self.assertEqual((db.ledger_get(self.conn, "s1").offset,
                          db.ledger_reach(self.conn, "s1")), (0, 0))
        db.ledger_commit(self.conn, "s1", 100, "r100")
        entry = db.ledger_get(self.conn, "s1")
        self.assertEqual((entry.offset, entry.record_id, entry.enqueued_offset),
                         (300, "r100", 300))
        db.ledger_skip(self.conn, "s2", 50)  # nothing known before it: reached, not committed
        self.assertEqual((db.ledger_get(self.conn, "s2").offset,
                          db.ledger_reach(self.conn, "s2")), (0, 50))
        db.ledger_reset(self.conn, "s2", 0)  # a reset forgets the skips
        self.assertEqual(db.ledger_reach(self.conn, "s2"), 0)

    def test_a_skipped_range_ahead_of_the_commit_waits_for_the_work_before_it(self):
        db.ledger_skip_range(self.conn, "s1", 200, 300)
        db.ledger_skip_range(self.conn, "s1", 200, 300)  # recorded again: nothing changes
        db.ledger_skip_range(self.conn, "s1", 250, 250)  # an empty range: nothing to record
        db.ledger_commit(self.conn, "s1", 150, "r150")
        self.assertEqual(db.ledger_get(self.conn, "s1").offset, 150)
        db.ledger_commit(self.conn, "s1", 200, "r200")
        self.assertEqual(db.ledger_get(self.conn, "s1").offset, 300)
        db.ledger_skip_range(self.conn, "s1", 100, 250)  # already committed: nothing to record
        self.assertIsNone(db.meta_get(self.conn, db.LEDGER_SKIPS_PREFIX + "s1"))

    def test_a_row_left_enqueued_below_its_committed_offset_reads_as_enqueued_there(self):
        self.conn.execute("INSERT INTO ledger (session_id, offset, record_id, enqueued_offset) "
                          "VALUES ('s1', 100, NULL, 0)")  # as an earlier version could leave it
        self.assertEqual(db.ledger_get(self.conn, "s1").enqueued_offset, 100)

    def test_a_range_done_counts_as_enqueued_though_its_capture_never_recorded_it(self):
        db.ledger_commit(self.conn, "s1", 100, "r100")
        self.assertEqual(db.ledger_get(self.conn, "s1").enqueued_offset, 100)
        db.ledger_skip_range(self.conn, "s1", 150, 200)  # processed with earlier work out
        self.assertEqual(db.ledger_get(self.conn, "s1").enqueued_offset, 200)

    def test_a_shrink_restarts_past_the_skipped_bytes_the_shorter_file_holds(self):
        db.ledger_mark_enqueued(self.conn, "s1", 100)
        db.ledger_skip(self.conn, "s1", 200)  # skipped while paused
        db.ledger_mark_enqueued(self.conn, "s1", 300)
        db.ledger_commit(self.conn, "s1", 300, "r300")  # a commit crosses the skip
        db.ledger_skip_range(self.conn, "s1", 300, 400)  # a dropped job's range is not skipped
        self.assertEqual([db.ledger_skipped_within(self.conn, "s1", n) for n in (50, 150, 450)],
                         [0, 150, 200])
        db.ledger_reset(self.conn, "s1", 150)  # what lies past the restart goes
        self.assertEqual(db.ledger_skipped_within(self.conn, "s1", 450), 150)
        db.ledger_reset(self.conn, "s1", 0)
        self.assertEqual(db.ledger_skipped_within(self.conn, "s1", 450), 0)

    def test_a_stretch_skipped_in_a_shorter_transcript_counts_only_for_the_shrink(self):
        db.ledger_mark_enqueued(self.conn, "s1", 500)
        db.ledger_skip_shorter(self.conn, "s1", 120)  # measured below the offset while paused
        entry = db.ledger_get(self.conn, "s1")
        self.assertEqual((entry.offset, entry.enqueued_offset, db.ledger_reach(self.conn, "s1")),
                         (0, 500, 0))
        self.assertEqual([db.ledger_skipped_within(self.conn, "s1", n) for n in (80, 200)],
                         [80, 120])

    def test_runs_since_leaves_out_dropped_runs(self):
        now = 1_000_000.0
        db.run_started(self.conn, "j1", "acct", "repo", now - 10)
        db.run_finished(self.conn, "j1", "dropped", "retries-exhausted", now)
        db.run_closed(self.conn, "j2", "acct", "repo", now - 10, "dropped", "x", now)
        self.assertEqual(db.runs_since(self.conn, "acct", now - 3600), 0)

    def test_runs_since_counts_window(self):
        now = 1_000_000.0
        db.run_started(self.conn, "j1", "acct", "repo", now - 4000)
        db.run_started(self.conn, "j2", "acct", "repo", now - 10)
        self.assertEqual(db.runs_since(self.conn, "acct", now - 3600), 1)
        self.assertEqual(db.runs_since(self.conn, "other", now - 3600), 0)
        db.run_finished(self.conn, "j2", "ok", None, now)
        recent = db.recent_runs(self.conn, 5)
        self.assertEqual(recent[0]["job_id"], "j2")
        self.assertEqual(recent[0]["outcome"], "ok")

    def test_repo_round_trip_and_pause(self):
        self.assertIsNone(db.repo_get(self.conn, "r1"))
        row = db.RepoRow(id="r1", kind="path", identity="x", root="/x",
                         common_dir=None, tags=["python", "os:linux"],
                         fingerprint="f", purpose="p")
        db.repo_put(self.conn, row)
        self.assertEqual(db.repo_get(self.conn, "r1"), row)
        db.set_paused(self.conn, "r1", True)
        got = db.repo_get(self.conn, "r1")
        assert got is not None
        self.assertTrue(got.paused)

    def test_repo_put_never_overwrites_the_pause(self):
        db.repo_put(self.conn, db.RepoRow(id="r1", kind="path", identity="x", root="/x",
                                          common_dir=None))
        db.set_paused(self.conn, "r1", True)
        db.repo_put(self.conn, db.RepoRow(id="r1", kind="path", identity="y", root="/y",
                                          common_dir=None, paused=False))
        got = db.repo_get(self.conn, "r1")
        assert got is not None
        self.assertEqual((got.identity, got.paused), ("y", True))

    def test_latest_session(self):
        db.session_seen(self.conn, "s1", "/t/1", "r1", "a", 10.0)
        db.session_seen(self.conn, "s2", "/t/2", "r1", "a", 20.0)
        db.session_seen(self.conn, "s3", "/t/3", "r1", "b", 30.0)
        db.session_seen(self.conn, "s1", "/t/1", "r1", "a", 5.0)
        latest = db.latest_session(self.conn, "r1", "a")
        assert latest is not None
        self.assertEqual(latest["session_id"], "s2")
        self.assertIsNone(db.latest_session(self.conn, "r2", "a"))

    def test_a_transcript_path_that_is_not_utf8_is_stored_and_read_back_exactly(self):
        for path in ("/t/proj-\udcff/1.jsonl", "/t/plain/1.jsonl"):
            with self.subTest(path=path):
                db.session_seen(self.conn, "s1", path, "r1", "a", 10.0)
                row = db.latest_session(self.conn, "r1", "a")
                assert row is not None
                self.assertEqual(db.session_path(row["transcript_path"]), path)

    def test_repo_insert_if_absent_keeps_an_existing_row(self):
        row = db.RepoRow(id="r1", kind="remote", identity="i", root="/r", common_dir=None)
        db.repo_insert_if_absent(self.conn, row)
        self.assertEqual(db.repo_get(self.conn, "r1"), row)
        db.set_paused(self.conn, "r1", True)
        db.repo_insert_if_absent(self.conn, db.RepoRow(id="r1", kind="path", identity="j",
                                                       root="/s", common_dir=None))
        kept = db.repo_get(self.conn, "r1")
        assert kept is not None
        self.assertEqual((kept.kind, kept.paused), ("remote", True))

    def test_session_repo(self):
        db.session_seen(self.conn, "s1", "/t/1", "r1", "b", 10.0)
        db.session_seen(self.conn, "s2", "/t/2", "r2", "a", 20.0)
        db.session_seen(self.conn, "s3", "/t/3", "r2", "a", 30.0)
        self.assertEqual(db.session_repo(self.conn, "s1"), "r1")
        self.assertIsNone(db.session_repo(self.conn, "s9"))

    def test_values_are_parameters(self):
        hostile = "x'); DROP TABLE meta; --"
        db.meta_set(self.conn, hostile, hostile)
        self.assertEqual(db.meta_get(self.conn, hostile), hostile)

    def test_concurrent_writers(self):
        errors = []

        def writer(tag):
            try:
                conn = self.env.conn()
                try:
                    for i in range(50):
                        db.run_started(conn, "%s-%d" % (tag, i), "acct", None, float(i))
                finally:
                    conn.close()
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(t,)) for t in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 100)

    def test_short_timeout_fails_fast_while_another_holds_write(self):
        holder = self.env.conn()
        self.addCleanup(holder.close)
        quick = self.env.conn(busy_timeout=0.05)
        self.addCleanup(quick.close)
        with db.transaction(holder):
            holder.execute("INSERT INTO meta (key, value) VALUES ('h', '1')")
            with self.assertRaises(sqlite3.OperationalError) as caught:
                db.meta_set(quick, "q", "1")
        self.assertTrue(db.is_busy(caught.exception))
        self.assertFalse(quick.in_transaction)
        db.meta_set(quick, "q", "1")
        self.assertEqual(db.meta_get(quick, "q"), "1")

    def test_is_busy_rejects_other_errors(self):
        try:
            self.conn.execute("SELECT * FROM no_such_table")
        except sqlite3.OperationalError as exc:
            self.assertFalse(db.is_busy(exc))
        self.assertFalse(db.is_busy(ValueError("database is locked")))

    def test_schema_too_new_is_refused(self):
        self.conn.execute("PRAGMA user_version = %d" % (db.SCHEMA_VERSION + 1))
        with self.assertRaises(db.SchemaTooNew):
            db.migrate(self.conn)

    def test_session_seen_ignores_older_event(self):
        db.session_seen(self.conn, "s1", "/new", "r-new", "a-new", 20.0)
        db.session_seen(self.conn, "s1", "/old", "r-old", "a-old", 10.0)
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id = 's1'").fetchone()
        self.assertEqual((row["transcript_path"], row["repo_id"], row["account"],
                          row["last_seen"]), ("/new", "r-new", "a-new", 20.0))
        db.session_seen(self.conn, "s1", "/newer", "r2", "a2", 30.0)
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id = 's1'").fetchone()
        self.assertEqual((row["transcript_path"], row["repo_id"]), ("/newer", "r2"))

    def test_processes_opening_a_fresh_store_together(self):
        path = self.env.paths.root / "fresh.db"
        self.assertFalse(path.exists())
        ctx = multiprocessing.get_context("spawn")
        tags = ["p0", "p1"]
        barrier = ctx.Barrier(len(tags))
        procs = [ctx.Process(target=_child, args=(str(path), t, barrier)) for t in tags]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(120)
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
        self.assertEqual([proc.exitcode for proc in procs], [0] * len(tags))
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                         5 * len(tags))
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0],
                         db.SCHEMA_VERSION)
        expected = set()
        for statement in db._SCHEMA:
            parts = statement.split()
            if parts[:3] == ["CREATE", "TABLE", "IF"]:
                expected.add(parts[5])
        names = {r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue(expected)
        self.assertLessEqual(expected, names)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_store_is_private_to_the_owner(self):
        old = os.umask(0o000)
        try:
            root = self.env.paths.root.parent / "private-store"
            paths = type(self.env.paths)(**{
                **self.env.paths.__dict__,
                "root": root, "db": root / "state.db"})
            ensure_dirs(paths)
            conn = db.connect(paths.db)
            self.addCleanup(conn.close)
            db.migrate(conn)
            db.meta_set(conn, "k", "v")  # leaves -wal and -shm behind
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode) & 0o077, 0)
        files = [paths.db, root / "state.db-wal", root / "state.db-shm"]
        for f in files:
            self.assertTrue(f.exists(), f.name)
            self.assertEqual(stat.S_IMODE(f.stat().st_mode) & 0o077, 0, f.name)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_existing_wide_database_is_tightened(self):
        path = self.env.paths.root / "wide.db"
        old = os.umask(0o000)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o666)
            os.close(fd)
            os.chmod(str(path), 0o666)
        finally:
            os.umask(old)
        conn = db.connect(path)
        self.addCleanup(conn.close)
        db.migrate(conn)
        db.meta_set(conn, "k", "v")
        for suffix in ("", "-wal", "-shm"):
            f = path.parent / (path.name + suffix)
            if f.exists():
                self.assertEqual(stat.S_IMODE(f.stat().st_mode) & 0o077, 0, f.name)

    def test_memory_and_missing_parent_keep_sqlite_behavior(self):
        from pathlib import Path
        with TempDir() as d:
            cwd = os.getcwd()
            os.chdir(d)
            try:
                conn = db.connect(":memory:")
                conn.close()
                self.assertEqual(os.listdir(d), [])
            finally:
                os.chdir(cwd)
            with self.assertRaises(sqlite3.Error):
                db.connect(Path(d) / "missing" / "state.db")
            self.assertEqual(os.listdir(d), [])

    def test_connect_with_busy_exclusive_lock_fails_within_timeout(self):
        path = self.env.paths.root / "locked.db"
        path.touch()
        holder = sqlite3.connect(str(path), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("PRAGMA journal_mode = DELETE")
        holder.execute("BEGIN EXCLUSIVE")
        with self.assertRaises(sqlite3.OperationalError) as caught:
            db.connect(path, busy_timeout=0.1)
        self.assertTrue(db.is_busy(caught.exception))

    def test_failed_commit_rolls_back_the_connection(self):
        reached = []
        with self.assertRaises(sqlite3.IntegrityError):
            with db.transaction(self.conn):
                self.conn.execute("PRAGMA defer_foreign_keys = ON")
                self.conn.execute(
                    "INSERT INTO item_repos (item_id, repo_id) VALUES ('missing', 'r')")
                reached.append(1)
        self.assertEqual(reached, [1])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM item_repos").fetchone()[0], 0)
        db.meta_set(self.conn, "k", "v")
        self.assertEqual(db.meta_get(self.conn, "k"), "v")

    def test_old_sqlite_is_refused_before_creating_a_file(self):
        path = self.env.paths.root / "old.db"
        with mock.patch.object(sqlite3, "sqlite_version_info", (3, 23, 1)):
            with self.assertRaises(RuntimeError):
                db.connect(path)
        self.assertFalse(path.exists())


class ReviewMarkTests(unittest.TestCase):
    def setUp(self):
        ctx = temp_env()
        self.env = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def item(self) -> str:
        from claudalyst import items
        item = items.Item(id=items.new_id("rule"), kind="rule", status="unconfirmed",
                          user_scope=False, repos=["repo-a"], requirements=[],
                          origin_repo="repo-a", text="A rule.")
        items.put(self.conn, item)
        return item.id

    def pending(self, repo_id=None):
        return [row["item_id"] for row in db.review_pending(self.conn, repo_id)]

    def test_a_store_from_before_the_marks_gains_the_table_on_connect(self):
        self.conn.execute("DROP TABLE review_marks")
        self.conn.execute("PRAGMA user_version = 1")
        self.conn.close()
        conn = db.connect(self.env.paths.db)
        try:
            db.migrate(conn)
            self.assertEqual(db.review_pending(conn), [])
            self.assertEqual(db.review_mark(conn, "r-000000000000"), 0)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        finally:
            conn.close()

    def test_pending_in_several_repositories_counts_each_item_once(self):
        from claudalyst import items
        folder = self.item()  # learned in repo-a, for that folder
        member = items.Item(id=items.new_id("rule"), kind="rule", status="unconfirmed",
                            user_scope=False, repos=["repo-b"], requirements=[],
                            origin_repo="repo-b", text="A rule of repo-b.")
        personal = items.Item(id=items.new_id("rule"), kind="rule", status="unconfirmed",
                              user_scope=True, repos=[], requirements=[],
                              origin_repo="repo-a", text="A personal rule.")
        items.put(self.conn, member)
        items.put(self.conn, personal)
        found = db.review_pending_in(self.conn, ["repo-a", "repo-b"])
        self.assertEqual(sorted(item_id for item_id, _ in found),
                         sorted([folder, member.id, personal.id]))
        self.assertEqual([n for _, n in found], sorted((n for _, n in found), reverse=True))

    def test_pending_is_ordered_by_commit_order_not_by_time(self):
        from claudalyst import items
        first, second = self.item(), self.item()
        self.assertEqual(self.pending(), [second, first])
        items.record_change(self.conn, first, None, "evidence", 1.0)  # stamped long ago
        self.assertEqual(self.pending(), [first, second])

    def test_a_mark_hides_changes_up_to_it_and_only_those(self):
        from claudalyst import items
        one = self.item()
        db.review_mark_set(self.conn, one, db.newest_change(self.conn, one))
        self.assertEqual(self.pending(), [])
        items.record_change(self.conn, one, None, "evidence", 1.0)
        self.assertEqual(self.pending(), [one])

    def test_a_mark_never_moves_back(self):
        one = self.item()
        newest = db.newest_change(self.conn, one)
        db.review_mark_set(self.conn, one, newest)
        db.review_mark_set(self.conn, one, 0)
        self.assertEqual(db.review_mark(self.conn, one), newest)
        self.assertEqual(db.review_mark(self.conn, "r-000000000000"), 0)

    def test_pending_can_be_limited_to_one_repository(self):
        from claudalyst import items
        one = self.item()
        db.review_mark_set(self.conn, one, db.newest_change(self.conn, one))
        items.record_change(self.conn, one, "repo-b", "repo-added", 1.0)
        self.assertEqual(self.pending("repo-a"), [])
        self.assertEqual(self.pending("repo-b"), [one])

    def test_changes_of_a_missing_item_are_not_pending(self):
        from claudalyst import items
        items.record_change(self.conn, "r-000000000000", None, "created", 1.0)
        self.assertEqual(self.pending(), [])

    def test_repo_ids(self):
        for name in ("b", "a"):
            db.repo_put(self.conn, db.RepoRow(id=name, kind="path", identity=name, root="/" + name,
                                              common_dir=None))
        self.assertEqual(db.repo_ids(self.conn), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
