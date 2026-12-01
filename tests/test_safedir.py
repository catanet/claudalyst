import errno
import itertools
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import safedir
from tests.helpers import make_dir


class DirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(make_dir("claudalyst-safedir-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.dir = safedir.Dir.root(str(self.tmp))
        self.addCleanup(self.dir.close)

    def test_absent_and_linked_files_read_as_none(self):
        (self.tmp / "target.txt").write_text("x", encoding="utf-8")
        os.symlink(str(self.tmp / "target.txt"), str(self.tmp / "link.txt"))
        for name in ("missing.txt", "link.txt"):
            self.assertIsNone(self.dir.read(name))
            self.assertIsNone(self.dir.digest(name))

    def test_a_read_error_other_than_absence_propagates(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("file permissions do not bind this user")
        target = self.tmp / "locked.txt"
        target.write_text("x", encoding="utf-8")
        os.chmod(str(target), 0o000)
        self.addCleanup(os.chmod, str(target), 0o600)
        with self.assertRaises(PermissionError):
            self.dir.read("locked.txt")
        with self.assertRaises(PermissionError):
            self.dir.digest("locked.txt")

    def test_a_closed_folder_refuses_every_step_and_never_acts_on_the_working_folder(self):
        if not safedir.USE_FD:
            self.skipTest("descriptor-relative steps are not available")
        cwd = self.tmp / "cwd"
        cwd.mkdir()
        (cwd / "f").write_text("keep", encoding="utf-8")
        (cwd / "d").mkdir()
        old = os.getcwd()
        os.chdir(str(cwd))
        self.addCleanup(os.chdir, old)
        before = sorted(os.listdir("."))
        closed = safedir.Dir.root(str(self.tmp))
        closed.close()
        steps = {
            "stat": lambda: closed.stat("f"), "child": lambda: closed.child("d"),
            "listdir": closed.listdir, "mkdir": lambda: closed.mkdir("new"),
            "unlink": lambda: closed.unlink("f"), "rmdir": lambda: closed.rmdir("d"),
            "rename": lambda: closed.rename("f", self.dir, "moved"),
            "read": lambda: closed.read("f"), "write": lambda: closed.write("new.txt", b"x"),
            "append": lambda: closed.append("f", b"x"), "identity": closed.identity,
        }
        for name, step in steps.items():
            with self.subTest(step=name):
                self.assertRaises(ValueError, step)
        self.assertEqual(sorted(os.listdir(".")), before)
        self.assertEqual((cwd / "f").read_text(encoding="utf-8"), "keep")

    def test_write_uses_the_named_temporary_file_and_leaves_none_behind(self):
        self.dir.write("a.txt", b"one", tmp=".a.txt.chosen.tmp")
        self.assertEqual(sorted(os.listdir(str(self.tmp))), ["a.txt"])
        self.assertEqual(self.dir.read("a.txt"), b"one")
        (self.tmp / ".a.txt.chosen.tmp").write_bytes(b"sentinel")
        with self.assertRaises(FileExistsError):
            self.dir.write("a.txt", b"two", tmp=".a.txt.chosen.tmp")
        self.assertEqual((self.tmp / ".a.txt.chosen.tmp").read_bytes(), b"sentinel")
        self.assertEqual(self.dir.read("a.txt"), b"one")

    def test_a_failed_check_of_an_opened_file_closes_it(self):
        if not os.path.isdir("/proc/self/fd"):
            self.skipTest("open descriptors cannot be listed")
        (self.tmp / "f.txt").write_bytes(b"abc")
        real = os.fstat
        for step, failing_call in (("read", 1), ("digest", 1), ("digest", 2)):
            calls = []

            def fstat(fd, failing_call=failing_call, calls=calls):
                calls.append(fd)
                if len(calls) == failing_call:
                    raise OSError(errno.EIO, "I/O error")
                return real(fd)

            with self.subTest(step=step, call=failing_call):
                before = set(os.listdir("/proc/self/fd"))
                with mock.patch.object(safedir.os, "fstat", fstat):
                    with self.assertRaises(OSError):
                        getattr(self.dir, step)("f.txt")
                self.assertEqual(len(calls), failing_call)
                self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_a_hard_linked_file_is_neither_read_nor_hashed(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("private", encoding="utf-8")
        try:
            os.link(str(outside), str(self.tmp / "notes.md"))
        except OSError:
            self.skipTest("hard links unavailable")
        self.assertIsNone(self.dir.read("notes.md"))
        self.assertIsNone(self.dir.digest("notes.md"))
        self.assertIsNone(self.dir.read("outside.txt"))

    def test_a_file_over_the_read_limit_is_not_hashed(self):
        (self.tmp / "big.txt").write_bytes(b"x" * 9)
        (self.tmp / "small.txt").write_bytes(b"x" * 8)
        with mock.patch.object(safedir, "MAX_READ", 8):
            self.assertIsNone(self.dir.digest("big.txt"))
            self.assertIsNotNone(self.dir.digest("small.txt"))

    def test_a_capped_read_skips_or_truncates(self):
        (self.tmp / "f.txt").write_bytes(b"abcdef")
        self.assertIsNone(self.dir.read("f.txt", cap=4))
        self.assertEqual(self.dir.read("f.txt", cap=4, truncate=True), b"abcd")
        self.assertEqual(self.dir.read("f.txt", cap=6), b"abcdef")

    def test_a_removal_prunes_only_the_folders_it_is_given(self):
        for name in ("made", "theirs"):
            (self.tmp / name).mkdir()
            (self.tmp / name / "a.md").write_text("a", encoding="utf-8")
        files = {"made/a.md": safedir.sha(b"a"), "theirs/a.md": safedir.sha(b"a")}
        self.assertEqual(safedir.remove_recorded(self.dir, files, {"made"}), [])
        self.assertEqual(sorted(os.listdir(str(self.tmp))), ["theirs"])

    def test_an_open_folders_identity_is_its_own_by_descriptor_or_by_path(self):
        (self.tmp / "sub").mkdir()
        st = (self.tmp / "sub").stat()
        for folder in (self.dir.child("sub"), safedir.Dir(None, str(self.tmp / "sub"))):
            assert folder is not None
            with folder:
                self.assertEqual(folder.identity(), (st.st_dev, st.st_ino))

    def test_names_streams_entries_without_following_links(self):
        for name in ("b", "a", "c"):
            (self.tmp / name).write_text("x", encoding="utf-8")
        self.assertEqual(sorted(self.dir.names()), ["a", "b", "c"])
        self.assertEqual(len(list(itertools.islice(self.dir.names(), 2))), 2)


if __name__ == "__main__":
    unittest.main()
