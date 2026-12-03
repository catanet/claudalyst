import os
import time
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

from claudalyst import fsutil, paths
from claudalyst.paths import (MARKER_TEXT, PURGE_STALE_S, ensure_dirs, home_from_env,
                              purge_in_progress, store_paths, store_root)
from tests.helpers import TempDir


class StoreRootTests(unittest.TestCase):
    def test_store_root_by_platform(self):
        h = Path("/h")
        self.assertEqual(store_root({"CLAUDALYST_HOME": "/s"}, "linux", h), Path("/s"))
        self.assertEqual(store_root({"XDG_DATA_HOME": "/x"}, "linux", h), Path("/x/claudalyst"))
        self.assertEqual(store_root({}, "linux", h), h / ".local/share/claudalyst")
        self.assertEqual(store_root({}, "wsl", h), h / ".local/share/claudalyst")
        self.assertEqual(store_root({}, "darwin", h), h / "Library/Application Support/claudalyst")
        self.assertEqual(store_root({"LOCALAPPDATA": "/l"}, "win32", h), Path("/l") / "claudalyst")

    def test_relative_base_folders_are_ignored(self):
        h = Path("/h")
        self.assertEqual(store_root({"XDG_DATA_HOME": "data"}, "linux", h),
                         store_root({}, "linux", h))
        self.assertEqual(store_root({"LOCALAPPDATA": "local"}, "win32", h),
                         store_root({}, "win32", h))
        self.assertTrue(store_root({"XDG_DATA_HOME": "data"}, "linux", h).is_absolute())

    def test_purge_marker_counts_only_while_fresh(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            ensure_dirs(p)
            self.assertFalse(purge_in_progress(p))
            p.purging.write_text("x", encoding="utf-8")
            self.assertTrue(purge_in_progress(p))
            old = time.time() - PURGE_STALE_S - 5
            os.utime(str(p.purging), (old, old))
            self.assertFalse(purge_in_progress(p))  # a purge that died does not block forever

    def test_a_relative_home_never_names_the_store(self):
        account_home = os.path.abspath(os.sep + "account-home")
        with mock.patch.object(paths, "_account_home", return_value=account_home):
            for env in ({"HOME": "rel"}, {"HOME": "rel", "USERPROFILE": "rel"}, {}):
                home = home_from_env(env)
                self.assertEqual(home, Path(account_home))
                assert home is not None
                self.assertTrue(store_root(env, "linux", home).is_absolute())
            self.assertEqual(home_from_env({"HOME": account_home + "2"}),
                             Path(account_home + "2"))
        for fallback in (None, "rel"):
            with mock.patch.object(paths, "_account_home", return_value=fallback):
                self.assertIsNone(home_from_env({"HOME": "rel"}))

    def test_known_homes_hold_the_normalized_and_the_resolved_spelling(self):
        with TempDir() as d:
            real = Path(d).resolve() / "real"
            (real / "alias").mkdir(parents=True)
            link = Path(d).resolve() / "link"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("no symbolic links")
            spelled = str(link / "alias" / "..")
            with mock.patch.object(paths, "_account_home", return_value=None):
                homes = paths.known_homes({"HOME": spelled})
            for form in (spelled, str(link), str(real)):
                self.assertIn(form, homes)

    def test_known_homes_hold_the_folder_a_dot_dot_after_a_link_reaches(self):
        with TempDir() as d:
            root = Path(d).resolve()
            (root / "sub").mkdir()
            try:
                (root / "alias").symlink_to(root / "sub")
            except (OSError, NotImplementedError):
                self.skipTest("no symbolic links")
            spelled = str(root / "alias" / "..")
            with mock.patch.object(paths, "_account_home", return_value=None):
                homes = paths.known_homes({"HOME": spelled})
            self.assertEqual(os.path.realpath(spelled), str(root))
            self.assertIn(str(root), homes)

    def test_store_root_ignores_config_dir(self):
        self.assertEqual(
            store_root({"CLAUDE_CONFIG_DIR": "/c"}, "linux", Path("/h")),
            store_root({}, "linux", Path("/h")),
        )


class StorePathsTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_store_folders_are_private_and_a_wide_root_is_tightened(self):
        old = os.umask(0o000)
        try:
            with TempDir() as d:
                p = store_paths(Path(d) / "store")
                p.root.mkdir(mode=0o755)
                p.root.chmod(0o755)
                ensure_dirs(p)
                folders = [p.root, p.skills, p.archive, p.logs, p.worker_cwd,
                           p.jobs_pending, p.jobs_pending.parent, p.jobs_running, p.jobs_bad, p.locks]
                for folder in folders:
                    self.assertEqual(folder.stat().st_mode & 0o077, 0, str(folder.name))
        finally:
            os.umask(old)

    def test_all_paths_sit_under_root_and_dirs_are_created(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            ensure_dirs(p)
            ensure_dirs(p)
            for name in ("skills", "archive", "logs", "worker_cwd",
                         "jobs_pending", "jobs_running", "jobs_bad", "locks"):
                folder = getattr(p, name)
                self.assertTrue(folder.is_dir(), name)
                self.assertIn(p.root, folder.parents)
            self.assertIn(p.root, p.db.parents)
            self.assertIn(p.root, p.config.parents)


class MarkerTests(unittest.TestCase):
    def test_ensure_dirs_marks_the_folder_once_and_keeps_an_existing_marker(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            ensure_dirs(p)
            self.assertEqual(p.marker.read_text(encoding="utf-8"), MARKER_TEXT)
            p.marker.write_text("changed", encoding="utf-8")
            ensure_dirs(p)
            self.assertEqual(p.marker.read_text(encoding="utf-8"), "changed")

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_link_at_the_marker_is_not_followed(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            p.root.mkdir()
            target = Path(d) / "target.txt"
            p.marker.symlink_to(target)
            ensure_dirs(p)
            self.assertFalse(target.exists())


class MarkerRuleTests(unittest.TestCase):
    def test_an_empty_existing_root_is_marked(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            p.root.mkdir()
            ensure_dirs(p)
            self.assertTrue(p.marker.is_file())

    def test_a_root_with_other_entries_is_used_but_never_marked(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            p.root.mkdir()
            (p.root / "notes.txt").write_text("mine", encoding="utf-8")
            ensure_dirs(p)
            self.assertFalse(p.marker.exists())
            self.assertTrue(p.logs.is_dir())  # the store still works there
            ensure_dirs(p)
            self.assertFalse(p.marker.exists())

    def test_a_database_alone_does_not_earn_a_marker(self):
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            p.root.mkdir()
            p.db.write_bytes(b"")
            ensure_dirs(p)
            self.assertFalse(p.marker.exists())

    def test_a_relative_home_is_ignored_and_logged_once_the_store_exists(self):
        h = Path("/h")
        self.assertEqual(store_root({"CLAUDALYST_HOME": "rel/dir"}, "linux", h),
                         h / ".local/share/claudalyst")
        with TempDir() as d:
            p = store_paths(Path(d) / "store")
            ensure_dirs(p)
            self.assertIn("home-relative", (p.logs / "claudalyst.log").read_text(encoding="utf-8"))
            self.assertTrue(p.marker.is_file())  # logging did not stop a fresh root being marked

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_linked_subfolder_gets_nothing_created_in_it(self):
        with TempDir() as d:
            outside = Path(d) / "outside"
            outside.mkdir()
            p = store_paths(Path(d) / "store")
            p.root.mkdir()
            (p.root / "jobs").symlink_to(outside, target_is_directory=True)
            (p.root / "skills").symlink_to(outside, target_is_directory=True)
            ensure_dirs(p)
            self.assertEqual(list(outside.iterdir()), [])
            self.assertIn("store-link", (p.logs / "claudalyst.log").read_text(encoding="utf-8"))


class AtomicWriteTests(unittest.TestCase):
    def test_atomic_write_replaces_and_leaves_no_temp(self):
        with TempDir() as d:
            f = Path(d) / "a.txt"
            fsutil.atomic_write_text(f, "one")
            fsutil.atomic_write_text(f, "two")
            self.assertEqual(f.read_text(encoding="utf-8"), "two")
            self.assertEqual([x.name for x in Path(d).iterdir()], ["a.txt"])

    def test_atomic_write_bytes(self):
        with TempDir() as d:
            f = Path(d) / "b.bin"
            fsutil.atomic_write_bytes(f, b"\x00\x01")
            self.assertEqual(f.read_bytes(), b"\x00\x01")

    def test_atomic_write_failure_keeps_old_content(self):
        with TempDir() as d:
            f = Path(d) / "a.txt"
            fsutil.atomic_write_text(f, "old")
            with mock.patch("os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    fsutil.atomic_write_text(f, "new")
            self.assertEqual(f.read_text(encoding="utf-8"), "old")
            self.assertEqual([x.name for x in Path(d).iterdir()], ["a.txt"])


class RenameNoReplaceTests(unittest.TestCase):
    def test_renames_onto_a_free_name_and_refuses_a_taken_one(self):
        with TempDir() as d:
            src, dst, taken = (Path(d) / name for name in ("src", "dst", "taken"))
            src.write_text("mine", encoding="utf-8")
            taken.write_text("theirs", encoding="utf-8")
            refused = fsutil.rename_noreplace(src, taken)
            if refused is None:
                self.skipTest("this filesystem offers no no-replace rename")
            self.assertFalse(refused)
            self.assertEqual(taken.read_text(encoding="utf-8"), "theirs")
            self.assertTrue(fsutil.rename_noreplace(src, dst))
            self.assertEqual((dst.read_text(encoding="utf-8"), src.exists()), ("mine", False))

    def test_a_system_without_one_leaves_both_files_for_the_caller(self):
        with TempDir() as d:
            src, dst = Path(d) / "src", Path(d) / "dst"
            src.write_text("mine", encoding="utf-8")
            with mock.patch.object(fsutil, "_noreplace_call", return_value=None), \
                    mock.patch.object(fsutil.os, "name", "posix"):
                self.assertIsNone(fsutil.rename_noreplace(src, dst))
            self.assertEqual((src.exists(), dst.exists()), (True, False))


class WindowsHomeTests(unittest.TestCase):
    def test_a_drive_relative_rooted_home_is_not_qualified(self):
        with mock.patch.object(paths.os, "name", "nt"):
            self.assertFalse(paths._qualified("\\devhome"))
            self.assertTrue(paths._qualified("C:\\Users\\demo"))
            self.assertTrue(paths._qualified("\\\\host\\share\\demo"))

    def test_a_rooted_value_is_skipped_for_the_next_qualified_one(self):
        env = {"HOME": "\\devhome", "USERPROFILE": "C:\\Users\\demo"}
        with mock.patch.object(paths.os, "name", "nt"), \
                mock.patch.object(paths, "Path", PureWindowsPath), \
                mock.patch.object(paths.os.path, "isabs", lambda v: v[:1] in ("\\", "C")):
            self.assertEqual(str(home_from_env(env)), "C:\\Users\\demo")

    def test_an_account_fallback_home_without_a_drive_is_not_used(self):
        with mock.patch.object(paths.os, "name", "nt"), \
                mock.patch.object(paths.os.path, "isabs", lambda v: v[:1] in ("\\", "C")), \
                mock.patch.object(paths, "_account_home", return_value="\\devhome"):
            self.assertIsNone(home_from_env({"USERPROFILE": "\\devhome"}))


if __name__ == "__main__":
    unittest.main()
