import json
import os
import socket
import unittest
from typing import Callable, TypeVar
from unittest import mock

from claudalyst import lifetime
from claudalyst.paths import store_paths
from tests.helpers import temp_env

T = TypeVar("T")


class LifetimeTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.paths = self.env.paths
        patcher = mock.patch.object(lifetime, "WAIT_S", 0.1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plant_holder(self, pid: int) -> None:
        folder = lifetime.lock_dir(self.paths)
        folder.mkdir(parents=True, exist_ok=True)
        record = {"host": socket.gethostname(), "pid": pid, "time": 0.0, "token": "t"}
        (folder / "shared-planted.lock").write_text(json.dumps(record), encoding="utf-8")

    def test_the_lock_lives_outside_the_store_root(self):
        folder = lifetime.lock_dir(self.paths)
        self.assertNotIn(self.paths.root, folder.parents)
        self.assertNotEqual(folder, self.paths.root)

    def test_a_live_shared_hold_keeps_the_exclusive_hold_out(self):
        self.plant_holder(os.getppid())
        self.assertIsNone(lifetime.acquire_exclusive(self.paths))

    def test_the_processs_own_shared_hold_does_not_keep_it_out(self):
        own = lifetime.acquire_shared(self.paths)
        assert own is not None
        self.addCleanup(own)
        release = lifetime.acquire_exclusive(self.paths)
        self.assertIsNotNone(release)
        assert release is not None
        release()

    def test_a_hold_left_by_a_dead_process_is_cleared(self):
        self.plant_holder(4_000_000_000 // 2 - 1)  # far above any live process id
        release = lifetime.acquire_exclusive(self.paths)
        self.assertIsNotNone(release)
        assert release is not None
        release()

    def test_an_exclusive_hold_refuses_shared_holds_until_released(self):
        release = lifetime.acquire_exclusive(self.paths)
        assert release is not None
        self.assertIsNone(lifetime.acquire_shared(self.paths))
        self.assertEqual([p.name for p in lifetime.lock_dir(self.paths).glob("shared-*")], [])
        release()
        shared = lifetime.acquire_shared(self.paths)
        self.assertIsNotNone(shared)
        assert shared is not None
        shared()
        self.assertEqual(list(lifetime.lock_dir(self.paths).glob("shared-*")), [])

    def test_a_refreshed_exclusive_hold_is_not_stale_to_a_shared_acquirer(self):
        hold = lifetime.acquire_exclusive(self.paths)
        assert hold is not None
        self.addCleanup(hold)
        path = lifetime.lock_dir(self.paths) / "exclusive.lock"
        record = json.loads(path.read_text(encoding="utf-8"))
        old = record["time"] - 700.0  # the purge stalled past the stale age
        path.write_text(json.dumps(dict(record, time=old)), encoding="utf-8")
        os.utime(str(path), (old, old))
        self.assertTrue(hold.refresh())
        self.assertIsNone(lifetime.acquire_shared(self.paths))

    @unittest.skipIf(os.name == "nt", "flock is a POSIX lock")
    def test_a_live_exclusive_hold_keeps_shared_holds_out_however_long_it_stalls(self):
        hold = lifetime.acquire_exclusive(self.paths)
        assert hold is not None
        self.addCleanup(hold)
        path = lifetime.lock_dir(self.paths) / "exclusive.lock"
        record = json.loads(path.read_text(encoding="utf-8"))
        old = record["time"] - 700.0  # stalled past the stale age, with no refresh
        path.write_text(json.dumps(dict(record, time=old)), encoding="utf-8")
        os.utime(str(path), (old, old))
        self.assertIsNone(lifetime.acquire_shared(self.paths))

    def test_what_a_purge_that_died_left_keeps_nobody_out(self):
        folder = lifetime.lock_dir(self.paths)
        folder.mkdir(parents=True)
        (folder / "exclusive.held").write_text("", encoding="utf-8")  # its OS lock went with it
        shared = lifetime.acquire_shared(self.paths)
        assert shared is not None
        shared()
        hold = lifetime.acquire_exclusive(self.paths)
        assert hold is not None
        hold()

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs a folder this user cannot list")
    def test_a_lock_folder_that_cannot_be_listed_rules_out_no_shared_hold(self):
        folder = lifetime.lock_dir(self.paths)
        folder.mkdir(parents=True)

        def unlisted(step: Callable[[], T]) -> T:
            folder.chmod(0o300)  # entries can be made and reached, but not listed
            try:
                return step()
            finally:
                folder.chmod(0o700)

        with self.subTest(step="acquire"):  # as purge starts
            taken = unlisted(lambda: lifetime.acquire_exclusive(self.paths))
            if taken is not None:
                taken()
            self.assertIsNone(taken)
        with self.subTest(step="confirm"):  # right before purge removes the store
            hold = lifetime.acquire_exclusive(self.paths)
            assert hold is not None
            self.addCleanup(hold)
            self.assertFalse(unlisted(hold.confirm))

    def test_the_exclusive_hold_sees_a_shared_holder_that_arrived_meanwhile(self):
        hold = lifetime.acquire_exclusive(self.paths)
        assert hold is not None
        self.addCleanup(hold)
        self.assertTrue(hold.confirm())
        self.plant_holder(os.getppid())
        self.assertFalse(hold.confirm())

    def test_a_second_exclusive_hold_is_refused(self):
        release = lifetime.acquire_exclusive(self.paths)
        assert release is not None
        self.addCleanup(release)
        self.assertIsNone(lifetime.acquire_exclusive(self.paths))

    def test_without_a_lock_folder_purge_refuses(self):
        with mock.patch.object(lifetime, "_ensure", return_value=False):
            self.assertIsNone(lifetime.acquire_exclusive(self.paths))

    def test_an_operation_that_cannot_publish_its_hold_is_refused(self):
        self.paths.root.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(lifetime, "_ensure", return_value=False):
            self.assertIsNone(lifetime.acquire_shared(self.paths))
        failing = OSError(28, "No space left on device")
        with mock.patch.object(lifetime.Lock, "acquire", side_effect=failing):
            self.assertIsNone(lifetime.acquire_shared(self.paths))
        self.assertEqual(list(lifetime.lock_dir(self.paths).glob("shared-*")), [])

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_every_path_to_one_store_shares_one_lock_folder(self):
        real = self.paths.root.parent / "real-store"
        real.mkdir()
        link = self.paths.root.parent / "link-store"
        link.symlink_to(real, target_is_directory=True)
        folder = lifetime.lock_dir(store_paths(real))
        self.assertEqual(lifetime.lock_dir(store_paths(link)), folder)
        own = lifetime.acquire_shared(store_paths(real))
        assert own is not None
        self.addCleanup(own)
        self.assertTrue(list(folder.glob("shared-*")))

    def test_a_shared_hold_that_cannot_be_written_backs_off_from_a_live_exclusive_hold(self):
        release = lifetime.acquire_exclusive(self.paths)
        assert release is not None
        self.addCleanup(release)
        failing = OSError(28, "No space left on device")
        with mock.patch.object(lifetime.Lock, "acquire", side_effect=failing):
            self.assertIsNone(lifetime.acquire_shared(self.paths))

    def test_the_shared_context_reports_whether_it_holds(self):
        with lifetime.shared(self.paths) as held:
            self.assertTrue(held)
        release = lifetime.acquire_exclusive(self.paths)
        assert release is not None
        self.addCleanup(release)
        with lifetime.shared(self.paths) as held:
            self.assertFalse(held)


if __name__ == "__main__":
    unittest.main()
