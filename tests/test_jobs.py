"""Locks and the job queue, including races between separate processes."""

import json
import multiprocessing
import os
import socket
import subprocess
import sys
import time
import unittest
from dataclasses import asdict, fields
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Tuple
from unittest import mock

from claudalyst import fsutil, jobs, locks
from claudalyst.paths import StorePaths
from tests.helpers import temp_env

JOIN_TIMEOUT = 120.0


def claimed(paths: StorePaths, account: str, now: float,
            prefer: AbstractSet[str] = frozenset()) -> jobs.Claimed:
    """The claim of the next eligible job, which must exist."""
    c = jobs.claim(paths, account, now, prefer)
    assert c is not None
    return c


def judged_of(lock: locks.Lock) -> Tuple[str, float]:
    """The lock's stale judgment, which must exist."""
    judged = lock._judge_stale()
    assert judged is not None
    return judged


def make_job(job_id: str, account: str = "a", **kw) -> jobs.Job:
    base = dict(id=job_id, kind="segment", account=account, cwd="/work/r",
                repo_id="repo1", env_tag="linux", created=100.0)  # type: Dict[str, Any]
    base.update(kw)
    return jobs.Job(**base)


def _claim_worker(root, account, barrier, queue):
    from claudalyst.paths import store_paths
    paths = store_paths(Path(root))
    barrier.wait(JOIN_TIMEOUT)
    got = []
    while True:
        c = jobs.claim(paths, account, 1e12)
        if c is None:
            break
        got.append(c.job.id)
    queue.put(got)


def _lock_worker(lock_path, marker_path, rounds, barrier, queue):
    barrier.wait(JOIN_TIMEOUT)
    violations = 0
    entered = 0
    deadline = time.time() + JOIN_TIMEOUT
    while entered < rounds and time.time() < deadline:
        lock = locks.Lock(Path(lock_path), stale_after_s=3600)
        if not lock.acquire():
            time.sleep(0.001)
            continue
        try:
            try:
                fd = os.open(marker_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
            except FileExistsError:
                violations += 1
            else:
                os.unlink(marker_path)
            entered += 1
        finally:
            lock.release()
    queue.put((entered, violations))


def _stale_race_worker(lock_path, marker_dir, n, barrier, attempted, queue):
    barrier.wait(JOIN_TIMEOUT)
    lock = locks.Lock(Path(lock_path), stale_after_s=3600)
    won = lock.acquire()
    if won:
        (Path(marker_dir) / ("won-%d" % os.getpid())).write_text("x", encoding="utf-8")
    with attempted.get_lock():
        attempted.value += 1
    deadline = time.time() + JOIN_TIMEOUT
    while won and attempted.value < n and time.time() < deadline:
        time.sleep(0.001)
    if won:
        lock.release()
    queue.put(won)


def _run_processes(ctx, target, args_for, count):
    queue = ctx.Queue()
    barrier = ctx.Barrier(count)
    procs = [ctx.Process(target=target, args=args_for(barrier, queue)) for _ in range(count)]
    started = []
    try:
        for p in procs:
            p.start()
            started.append(p)
        results = [queue.get(timeout=JOIN_TIMEOUT) for _ in procs]  # drained before the joins
        for p in started:
            p.join(JOIN_TIMEOUT)
    finally:  # a child that failed must not leave the others running past the fixture
        for p in started:
            if p.is_alive():
                p.terminate()
        for p in started:
            p.join(JOIN_TIMEOUT)
        queue.close()
        queue.cancel_join_thread()
    return results, procs



class LockTests(unittest.TestCase):
    def test_lock_is_exclusive(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            first, second = locks.Lock(path, 3600), locks.Lock(path, 3600)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()
            self.assertFalse(path.exists())

    def test_context_manager_raises_when_busy(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            with locks.Lock(path, 3600):
                with self.assertRaises(locks.LockBusy):
                    with locks.Lock(path, 3600):
                        pass
            self.assertFalse(path.exists())

    def test_release_leaves_a_lock_taken_over_by_another(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            old = locks.Lock(path, 10, clock=lambda: now[0])
            self.assertTrue(old.acquire())
            now[0] += 100
            new = locks.Lock(path, 10, clock=lambda: now[0])
            self.assertTrue(new.acquire())
            old.release()
            self.assertTrue(path.exists())
            self.assertFalse(locks.Lock(path, 10, clock=lambda: now[0]).acquire())

    def test_release_of_a_taken_over_lock_never_moves_the_file(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            old = locks.Lock(path, 10, clock=lambda: now[0])
            self.assertTrue(old.acquire())
            now[0] += 100
            new = locks.Lock(path, 10, clock=lambda: now[0])
            self.assertTrue(new.acquire())
            with mock.patch.object(locks.os, "rename") as rename:
                old.release()
            rename.assert_not_called()
            self.assertTrue(new.held())

    def test_dead_pid_lock_is_taken_over(self):
        with temp_env() as t:
            child = subprocess.Popen([sys.executable, "-c", "pass"])
            child.wait(timeout=60)
            self.assertFalse(locks.pid_alive(child.pid))
            path = t.paths.locks / "x.lock"
            path.write_text(json.dumps({"pid": child.pid, "time": time.time()}),
                            encoding="utf-8")
            lock = locks.Lock(path, 3600)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_old_lock_is_taken_over_and_fresh_one_is_not(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            path.write_text(json.dumps({"pid": os.getpid(), "time": 1000.0}),
                            encoding="utf-8")
            self.assertFalse(locks.Lock(path, 60, clock=lambda: 1030.0).acquire())
            lock = locks.Lock(path, 60, clock=lambda: 1100.0)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_unreadable_lock_content_falls_back_to_file_age(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            path.write_text("", encoding="utf-8")
            self.assertFalse(locks.Lock(path, 3600).acquire())
            old = time.time() - 7200
            os.utime(str(path), (old, old))
            lock = locks.Lock(path, 3600)
            self.assertTrue(lock.acquire())
            lock.release()

    def _dead_pid(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=60)
        return child.pid

    def _write_lock(self, path, pid, when, host=None, token="old"):
        path.write_text(json.dumps({"host": host or socket.gethostname(), "pid": pid,
                                    "time": when, "token": token}), encoding="utf-8")

    def test_failed_stat_after_creating_the_lock_raises_the_os_error(self):
        with temp_env() as t:
            lock = locks.Lock(t.paths.locks / "x.lock", 3600)
            with mock.patch.object(locks.os, "fstat", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    lock._create()

    def test_takeover_leaves_a_lock_created_after_the_judgment(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            clock = lambda: now[0]
            old = locks.Lock(path, 10, clock=clock)
            self.assertTrue(old.acquire())
            now[0] += 100
            a = locks.Lock(path, 10, clock=clock)
            judged = judged_of(a)
            old.release()
            c = locks.Lock(path, 10, clock=clock)
            self.assertTrue(c.acquire())
            a._token = "a-token"
            self.assertFalse(a._take_over(judged))
            self.assertTrue(c.held())
            self.assertFalse(a.held())

    def test_release_does_not_remove_a_lock_taken_over_during_it(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            clock = lambda: now[0]
            holder = locks.Lock(path, 10, clock=clock)
            self.assertTrue(holder.acquire())
            taker = locks.Lock(path, 10, clock=clock)
            real_rename = os.rename
            done = []

            def rename_then_take_over(src, dst):
                real_rename(src, dst)
                if not done:
                    done.append(True)
                    self.assertTrue(taker.acquire())

            with mock.patch.object(locks.os, "rename", rename_then_take_over):
                holder.release()
            self.assertTrue(taker.held())
            self.assertFalse(locks.Lock(path, 10, clock=clock).acquire())

    def test_two_takers_of_one_stale_judgment_leave_one_holder(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, self._dead_pid(), time.time())
            x, y = locks.Lock(path, 3600), locks.Lock(path, 3600)
            judged_x, judged_y = judged_of(x), judged_of(y)
            self.assertEqual(judged_x, judged_y)
            x._token, y._token = "x-token", "y-token"
            self.assertTrue(x._take_over(judged_x))
            self.assertFalse(y._take_over(judged_y))
            self.assertTrue(x.held())
            self.assertFalse(y.held())
            self.assertTrue(x.held())
            self.assertFalse(list(t.paths.locks.glob("x.lock.*.stale")))

    def test_stale_lock_race_has_exactly_one_winner(self):
        ctx = multiprocessing.get_context("spawn")
        with temp_env() as t:
            path = t.paths.locks / "race.lock"
            self._write_lock(path, self._dead_pid(), time.time())
            n = 4
            attempted = ctx.Value("i", 0)
            results, procs = _run_processes(
                ctx, _stale_race_worker,
                lambda b, q: (str(path), str(t.paths.worker_cwd), n, b, attempted, q), n)
            self.assertEqual(sum(1 for r in results if r), 1)
            self.assertEqual(len(list(t.paths.worker_cwd.glob("won-*"))), 1)
            for p in procs:
                self.assertEqual(p.exitcode, 0)

    def test_refresh_keeps_a_slow_holder_fresh(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            clock = lambda: now[0]
            holder = locks.Lock(path, 60, clock=clock)
            self.assertTrue(holder.acquire())
            now[0] += 50
            self.assertTrue(holder.refresh())
            now[0] += 50  # 100 s after creation, 50 s after the refresh
            self.assertFalse(locks.Lock(path, 60, clock=clock).acquire())
            self.assertTrue(holder.held())

    def test_refresh_and_held_are_false_after_a_takeover(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            now = [1000.0]
            clock = lambda: now[0]
            holder = locks.Lock(path, 10, clock=clock)
            self.assertTrue(holder.acquire())
            now[0] += 100
            taker = locks.Lock(path, 10, clock=clock)
            self.assertTrue(taker.acquire())
            self.assertFalse(holder.held())
            self.assertFalse(holder.refresh())
            self.assertFalse(holder.acquire())
            self.assertTrue(taker.held())

    def test_lock_from_another_host_is_judged_by_age_only(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, self._dead_pid(), 1000.0, host="some-other-host")
            self.assertFalse(locks.Lock(path, 60, clock=lambda: 1030.0).acquire())
            lock = locks.Lock(path, 60, clock=lambda: 1100.0)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_out_of_range_pid_is_not_alive_and_does_not_raise(self):
        self.assertFalse(locks.pid_alive(2 ** 31))
        self.assertFalse(locks.pid_alive(2 ** 70))
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, 2 ** 40, time.time())
            lock = locks.Lock(path, 3600)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_failed_content_write_removes_the_file(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            lock = locks.Lock(path, 3600)
            with mock.patch.object(locks.os, "write", side_effect=OSError("disk full")):
                self.assertFalse(lock.acquire())
            self.assertFalse(path.exists())
            self.assertTrue(lock.acquire())
            lock.release()

    def test_acquire_on_a_holder_reports_whether_it_still_holds(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            lock = locks.Lock(path, 3600)
            self.assertTrue(lock.acquire())
            self.assertTrue(lock.acquire())
            path.unlink()
            self.assertFalse(lock.acquire())

    def _old(self, path, age=7200):
        old = time.time() - age
        os.utime(str(path), (old, old))

    def test_nested_or_huge_lock_content_is_judged_by_age(self):
        with temp_env() as t:
            for text in ("[" * 200000, '{"pid": 1, "time": ' + "9" * 400 + "}"):
                path = t.paths.locks / "x.lock"
                path.write_text(text, encoding="utf-8")
                self.assertFalse(locks.Lock(path, 3600).acquire())
                self.assertFalse(locks.Lock(path, 3600).held())
                self._old(path)
                lock = locks.Lock(path, 3600)
                self.assertTrue(lock.acquire())
                lock.release()

    def test_non_finite_or_future_time_is_judged_by_modification_time(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            for when in ("1e999", repr(time.time() + 10 ** 6)):
                path.write_text('{"pid": %d, "time": %s}' % (os.getpid(), when),
                                encoding="utf-8")
                self.assertFalse(locks.Lock(path, 60).acquire())
                self._old(path)
                lock = locks.Lock(path, 60)
                self.assertTrue(lock.acquire())
                lock.release()

    def test_release_looks_again_when_the_path_is_briefly_empty(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 3600)
            self.assertTrue(holder.acquire())
            real = os.rename
            calls = []

            def first_fails(src, dst):
                calls.append(1)
                if len(calls) == 1:
                    raise FileNotFoundError()
                return real(src, dst)

            with mock.patch.object(locks.os, "rename", first_fails):
                holder.release()
            self.assertFalse(path.exists())

    def test_refresh_only_touches_the_modification_time(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 3600)
            self.assertTrue(holder.acquire())
            before = path.read_text(encoding="utf-8")
            self._old(path)
            self.assertTrue(holder.refresh())
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            self.assertGreater(path.stat().st_mtime, time.time() - 60)
            holder.release()

    def test_taker_whose_claim_was_swept_leaves_the_lock_alone(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, self._dead_pid(), time.time())
            taker = locks.Lock(path, 3600)
            judged = judged_of(taker)
            taker._token = "taker"
            real_side = taker._side

            def side_after_sweep(suffix):
                for p in t.paths.locks.glob("x.lock.*.takeover"):
                    p.unlink()
                return real_side(suffix)

            with mock.patch.object(taker, "_side", side_after_sweep):
                self.assertFalse(taker._take_over(judged))
            self.assertEqual(path.read_text(encoding="utf-8"), judged[0])

    def test_a_failed_takeover_drops_its_claim_so_the_next_taker_is_not_held_up(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, self._dead_pid(), time.time())
            taker = locks.Lock(path, 3600)
            judged = judged_of(taker)
            self._old(path, age=10)  # a refresh lands between the judgment and the rename
            taker._token = "taker"
            self.assertFalse(taker._take_over(judged))
            self.assertEqual(list(t.paths.locks.glob("x.lock.*.takeover")), [])
            lock = locks.Lock(path, 3600)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_a_claim_holding_another_token_is_left_in_place(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            self._write_lock(path, self._dead_pid(), time.time())
            taker = locks.Lock(path, 3600)
            judged = judged_of(taker)
            taker._token = "taker"
            real_side = taker._side

            def side_after_replacement(suffix):
                for p in t.paths.locks.glob("x.lock.*.takeover"):
                    p.write_text("other", encoding="utf-8")
                return real_side(suffix)

            with mock.patch.object(taker, "_side", side_after_replacement):
                self.assertFalse(taker._take_over(judged))
            claims = list(t.paths.locks.glob("x.lock.*.takeover"))
            self.assertEqual([p.read_text(encoding="utf-8") for p in claims], ["other"])

    def test_sweep_matches_only_its_own_side_files(self):
        with temp_env() as t:
            hexa = "a" * 32
            own = t.paths.locks / ("x.lock." + hexa + ".stale")
            sibling = t.paths.locks / ("x.lock.y." + hexa + ".stale")
            odd = t.paths.locks / "x.lock.notahex.stale"
            tmp = t.paths.locks / "x.lock.ab12_XY9.tmp"
            for p in (own, sibling, odd, tmp):
                p.write_text("x", encoding="utf-8")
                self._old(p)
            locks.Lock(t.paths.locks / "x.lock", 60)._sweep()
            self.assertFalse(own.exists())
            self.assertFalse(tmp.exists())
            self.assertTrue(sibling.exists())
            self.assertTrue(odd.exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_fifo_at_the_lock_path_never_blocks(self):
        import threading
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            os.mkfifo(str(path))
            result = []
            lock = locks.Lock(path, 60)

            def work():
                result.append(lock.acquire())
                lock.held()

            thread = threading.Thread(target=work, daemon=True)
            thread.start()
            thread.join(30)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [False])
            self._old(path)
            self.assertTrue(lock.acquire())
            lock.release()

    @unittest.skipIf(os.name == "nt", "symbolic links")
    def test_symlink_at_the_lock_path_is_not_followed(self):
        with temp_env() as t:
            target = t.paths.root / "target.txt"
            target.write_text("keep", encoding="utf-8")
            path = t.paths.locks / "x.lock"
            os.symlink(str(target), str(path))
            self.assertFalse(locks.Lock(path, 3600).acquire())
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_partial_writes_are_completed(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            real = os.write
            lock = locks.Lock(path, 3600)
            with mock.patch.object(locks.os, "write", lambda fd, b: real(fd, b[:3])):
                self.assertTrue(lock.acquire())
            self.assertTrue(lock.held())
            lock.release()

    def test_acquire_sweeps_old_temporary_files(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 3600)
            self.assertTrue(holder.acquire())
            tmp = t.paths.locks / "x.lock.ab12_XY9.tmp"
            tmp.write_text("x", encoding="utf-8")
            self._old(tmp)
            self.assertFalse(locks.Lock(path, 3600).acquire())
            self.assertFalse(tmp.exists())
            holder.release()

    def test_refresh_between_judgment_and_rename_is_noticed(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 60)
            self.assertTrue(holder.acquire())
            old = time.time() - 7200
            os.utime(str(path), (old, old))
            taker = locks.Lock(path, 60, clock=lambda: time.time() + 7200)
            judged = judged_of(taker)
            self.assertTrue(holder.refresh())  # lands after the judgment
            taker._token = "taker"
            self.assertFalse(taker._take_over(judged))
            self.assertTrue(holder.held())
            holder.release()

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs unix sockets")
    def test_socket_at_the_lock_path_is_judged_by_age(self):
        with temp_env() as t:
            # Bind by a relative name so the address length never depends on TMPDIR.
            here = os.getcwd()
            os.chdir(str(t.paths.locks))
            try:
                path = t.paths.locks / "x.lock"
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.bind("x.lock")
                    self.assertFalse(locks.Lock(path, 60).acquire())
                    self._old(path)
                    lock = locks.Lock(path, 60)
                    self.assertTrue(lock.acquire())
                    lock.release()
                finally:
                    sock.close()
            finally:
                os.chdir(here)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs POSIX permissions and a non-root user")
    def test_unreadable_lock_is_judged_by_age(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            path.write_text("{}", encoding="utf-8")
            path.chmod(0)
            self.assertFalse(locks.Lock(path, 60).acquire())
            self._old(path)
            lock = locks.Lock(path, 60)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_unusable_lock_with_a_far_future_modification_time_is_stale(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            path.write_text("garbage", encoding="utf-8")
            future = time.time() + 10 * 3600
            os.utime(str(path), (future, future))
            lock = locks.Lock(path, 60)
            self.assertTrue(lock.acquire())
            lock.release()

    def test_a_folder_at_the_lock_path_is_never_taken_over(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            path.mkdir()
            (path / "inner").write_text("x", encoding="utf-8")
            self._old(path)
            notes = []
            lock = locks.Lock(path, 60, notify=notes.append)
            self.assertFalse(lock.acquire())
            self.assertFalse(lock.acquire())
            self.assertEqual(len(notes), 1)
            self.assertTrue((path / "inner").exists())
            self.assertEqual(list(t.paths.locks.glob("x.lock.*")), [])

    @unittest.skipIf(os.name == "nt", "no flock")
    def test_a_live_holder_of_an_os_held_lock_keeps_it_past_its_age(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 60, clock=lambda: 1000.0, os_held=True)
            self.assertTrue(holder.acquire())
            os.utime(str(path), (1000.0, 1000.0))
            for later in (9000.0, 1000.0 + 30 * 86400):  # a machine asleep for a month
                self.assertFalse(locks.Lock(path, 60, clock=lambda: later).acquire())
            self.assertTrue(holder.held())
            holder.release()
            dead = locks.Lock(path, 60, clock=lambda: 1000.0, os_held=True)
            self.assertTrue(dead.acquire())
            os.utime(str(path), (1000.0, 1000.0))
            dead._drop_os()  # as when its process ends
            taker = locks.Lock(path, 60, clock=lambda: 9000.0)
            self.assertTrue(taker.acquire())
            taker.release()

    @unittest.skipIf(os.name == "nt", "no flock")
    def test_an_os_lock_that_cannot_be_taken_or_told_protects_nothing_by_guess(self):
        import errno
        import fcntl

        def failing(code: int) -> Any:
            def call(fd: int, operation: int) -> None:
                raise OSError(code, "flock")
            return call

        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            for code, taken in ((errno.ENOLCK, False), (errno.EOPNOTSUPP, True)):
                with self.subTest(code=code):
                    lock = locks.Lock(path, 60, os_held=True)
                    with mock.patch.object(fcntl, "flock", side_effect=failing(code)):
                        self.assertEqual(lock.acquire(), taken)
                    self.assertEqual(lock.os_refused, not taken)  # the store's locks fail
                    self.assertEqual(path.exists(), taken)  # a refused lock leaves no file
                    lock.release()
            # A contender old enough to take over for its age, whose OS lock cannot be probed:
            # kept while its process lives, taken over once it is positively gone.
            for pid, taken in ((os.getpid(), False), (2 ** 31 - 1, True)):
                with self.subTest(pid=pid):
                    path.write_text(json.dumps({"host": socket.gethostname(), "pid": pid,
                                                "time": 1.0}), encoding="utf-8")
                    self._old(path)
                    taker = locks.Lock(path, 60)
                    with mock.patch.object(fcntl, "flock", side_effect=failing(errno.ENOLCK)):
                        self.assertEqual(taker.acquire(), taken)
                    # Kept, it names the failing probe rather than a plain live holder.
                    self.assertEqual(taker.problem, None if taken else locks.OS_LOCK_FAILED)
                    taker.release()
                    if path.exists():
                        path.unlink()

    @unittest.skipIf(os.name == "nt", "no flock")
    def test_an_os_held_lock_is_never_won_without_shown_ownership(self):
        import fcntl
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            # A read of its own file that fails just after `flock` is no hold.
            lock = locks.Lock(path, 60, os_held=True)
            with mock.patch.object(locks.Lock, "held", return_value=False):
                self.assertFalse(lock.acquire())
            lock.release()
            # A holder that takes its OS lock after a taker's probe keeps its file.
            path.write_text(json.dumps({"host": socket.gethostname(), "pid": os.getpid(),
                                        "time": 1.0, "token": "holder"}), encoding="utf-8")
            self._old(path)
            probe = locks.Lock._os_live
            held = []  # type: List[int]

            def probed(lock: locks.Lock) -> Any:
                found = probe(lock)
                fd = os.open(str(path), os.O_RDWR)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(fd)
                return found

            with mock.patch.object(locks.Lock, "_os_live", autospec=True, side_effect=probed):
                self.assertFalse(locks.Lock(path, 60, os_held=True).acquire())
            os.close(held[0])
            self.assertIn("holder", path.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs flock, POSIX permissions and a non-root user")
    def test_an_os_held_lock_this_user_can_no_longer_open_is_kept(self):
        with temp_env() as t:
            path = t.paths.locks / "x.lock"
            holder = locks.Lock(path, 60, clock=lambda: 1000.0, os_held=True)
            self.assertTrue(holder.acquire())
            for stamp in (1000.0, time.time()):  # past its age, and recent
                with self.subTest(stamp=stamp):
                    os.utime(str(path), (stamp, stamp))
                    path.chmod(0)
                    contender = locks.Lock(path, 60, os_held=True)
                    try:
                        self.assertFalse(contender.acquire())
                    finally:
                        path.chmod(0o600)
                    self.assertEqual(contender.problem, locks.LOCK_DENIED)  # kept, told apart
            self.assertTrue(holder.held())
            holder.release()

    @unittest.skipIf(os.name == "nt", "no flock")
    def test_an_exclusive_os_lock_is_taken_through_a_writable_descriptor(self):
        import errno
        import fcntl
        flock = fcntl.flock

        def nfs(fd: int, operation: int) -> None:
            # Byte-range lock emulation refuses an exclusive lock on a read-only descriptor.
            mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
            if operation & fcntl.LOCK_EX and mode == os.O_RDONLY:
                raise OSError(errno.EBADF, "flock")
            flock(fd, operation)

        with temp_env() as t:
            lock = locks.Lock(t.paths.locks / "x.lock", 60, os_held=True)
            with mock.patch.object(fcntl, "flock", side_effect=nfs):
                self.assertTrue(lock.acquire())
            self.assertFalse(lock.os_refused)
            lock.release()

    def test_a_lock_is_never_made_through_a_linked_folder(self):
        with temp_env() as t:
            elsewhere = t.paths.root / "elsewhere"
            elsewhere.mkdir()
            linked = t.paths.root / "linked"
            try:
                linked.symlink_to(elsewhere, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("no symbolic links here")
            self.assertFalse(locks.Lock(linked / "x.lock", 60).acquire())
            self.assertEqual(list(elsewhere.iterdir()), [])

    def test_pid_alive(self):
        self.assertTrue(locks.pid_alive(os.getpid()))
        self.assertFalse(locks.pid_alive(0))
        self.assertFalse(locks.pid_alive(-5))

    def test_processes_take_one_lock_one_at_a_time(self):
        ctx = multiprocessing.get_context("spawn")
        with temp_env() as t:
            path = str(t.paths.locks / "race.lock")
            marker = str(t.paths.locks / "race.inside")
            n, rounds = 4, 5
            results, procs = _run_processes(
                ctx, _lock_worker, lambda b, q: (path, marker, rounds, b, q), n)
            for entered, violations in results:
                self.assertEqual(violations, 0)
                self.assertEqual(entered, rounds)
            for p in procs:
                self.assertEqual(p.exitcode, 0)
            self.assertFalse(Path(path).exists())


class JobTests(unittest.TestCase):
    def test_interrupted_retry_now_recovers_without_charging_an_attempt(self):
        for interrupted in ("atomic_write_text", "_publish"):
            with self.subTest(interrupted=interrupted), temp_env() as t:
                job = make_job("last-try", attempts=2, not_before=500)
                jobs.enqueue(t.paths, job)
                with mock.patch.object(jobs, interrupted, side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        jobs.retry_now(t.paths, job.id, 100)
                self.assertIsNotNone(jobs.find_queued(t.paths, job.id))
                for folder in (t.paths.jobs_pending, t.paths.jobs_running):
                    for path in folder.iterdir():
                        os.utime(path, (1, 1))
                self.assertEqual(jobs.reclaim_stale(t.paths, 200, 30, job.attempts), 1)
                recovered = claimed(t.paths, job.account, 200)
                self.assertEqual((recovered.job.id, recovered.job.attempts), (job.id, job.attempts))

    def test_retry_now_preserves_attempts_and_only_changes_pending_jobs(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("first", attempts=1, not_before=200))
            jobs.enqueue(t.paths, make_job("second", account="b"))
            self.assertTrue(jobs.retry_now(t.paths, "first", 120))
            (state, job), = jobs.queued_jobs(t.paths, "a")
            self.assertEqual((state, job.attempts, job.not_before), ("pending", 1, 120))
            claimed(t.paths, "a", 120)
            self.assertFalse(jobs.retry_now(t.paths, "first", 120))
            self.assertFalse(jobs.retry_now(t.paths, "absent", 120))
            self.assertEqual(len(self._copies(t)), 2)

    def test_interrupted_retry_after_publication_keeps_only_the_advanced_job(self):
        for running in (False, True):
            with self.subTest(running=running), temp_env() as t:
                job = make_job("retry", not_before=500)
                jobs.enqueue(t.paths, job)
                remove = jobs._remove
                with mock.patch.object(jobs, "_remove",
                                       lambda p: False if p.suffix == ".moving" else remove(p)):
                    self.assertTrue(jobs.retry_now(t.paths, job.id, 100))
                leftover, = t.paths.jobs_pending.glob("*.moving")
                self.assertTrue(jobs.requeue(t.paths, claimed(t.paths, job.account, 100), 200, True))
                if running:
                    claimed(t.paths, job.account, 200)
                os.utime(leftover, (1, 1))
                self.assertEqual(jobs.reclaim_stale(t.paths, 200, 30), 0)
                self.assertFalse(leftover.exists())
                [(state, kept)] = jobs.queued_jobs(t.paths, job.account)
                self.assertEqual(state, "running" if running else "pending")
                self.assertEqual((kept.id, kept.not_before, kept.attempts), (job.id, 200, 1))

    def test_an_exhausted_claim_of_a_retried_job_is_dropped_despite_the_retry_leftover(self):
        with temp_env() as t:
            job = make_job("retry", attempts=2, not_before=500)
            jobs.enqueue(t.paths, job)
            remove = jobs._remove
            with mock.patch.object(jobs, "_remove",
                                   lambda p: False if p.suffix == ".moving" else remove(p)):
                self.assertTrue(jobs.retry_now(t.paths, job.id, 100))
            leftover, = t.paths.jobs_pending.glob("*.moving")
            os.utime(claimed(t.paths, job.account, 100).path, (1, 1))  # its worker died on the last try
            dropped = []  # type: List[jobs.Job]
            final = lambda j: any(d.id == j.id for d in dropped)
            jobs.reclaim_stale(t.paths, 200, 30, job.attempts, on_drop=dropped.append, is_final=final)
            os.utime(leftover, (1, 1))
            jobs.reclaim_stale(t.paths, 200, 30, job.attempts, on_drop=dropped.append, is_final=final)
            self.assertEqual([d.id for d in dropped], [job.id])
            self.assertIsNone(jobs.find_queued(t.paths, job.id))

    def test_drop_of_a_running_leftover_preserves_a_reschedule_in_progress(self):
        with temp_env() as t:
            job = make_job("retry", attempts=2)
            jobs.enqueue(t.paths, job)
            c = claimed(t.paths, job.account, 100)
            remove = jobs._remove
            with mock.patch.object(jobs, "_remove",
                                   lambda p: False if p.suffix == ".moving" else remove(p)):
                self.assertTrue(jobs.requeue(t.paths, c, 200, False))
            leftover, = t.paths.jobs_running.glob("*.moving")
            with mock.patch.object(jobs, "_publish", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    jobs.retry_now(t.paths, job.id, 100)
            os.utime(leftover, (1, 1))
            dropped = []  # type: List[jobs.Job]
            jobs.reclaim_stale(t.paths, 200, 30, job.attempts, on_drop=dropped.append)
            self.assertEqual(dropped, [])
            self.assertIsNotNone(jobs.find_queued(t.paths, job.id))

    def test_two_interrupted_reschedules_recover_one_job(self):
        with temp_env() as t:
            job = make_job("retry")
            jobs.enqueue(t.paths, job)
            remove = jobs._remove
            with mock.patch.object(jobs, "_remove",
                                   lambda p: False if p.suffix == ".moving" else remove(p)):
                self.assertTrue(jobs.retry_now(t.paths, job.id, 100))
            with mock.patch.object(jobs, "_publish", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    jobs.retry_now(t.paths, job.id, 100)
            leftovers = list(t.paths.jobs_pending.glob("*.moving"))
            # A reschedule still owned by another caller must finish before the stale one.
            os.utime(leftovers[0], (1, 1))
            self.assertEqual(jobs.reclaim_stale(t.paths, 200, 30), 0)
            for path in t.paths.jobs_pending.glob("*.moving"):
                os.utime(path, (1, 1))

            publish = jobs._publish
            recovered = []
            def concurrent(src, target, held=False):
                # Another recovery publishes the other leftover just before this one.
                with mock.patch.object(jobs, "_publish", publish):
                    recovered.append(jobs.reclaim_stale(t.paths, 200, 30))
                return publish(src, target, held)

            with mock.patch.object(jobs, "_publish", concurrent):
                recovered.append(jobs.reclaim_stale(t.paths, 200, 30))
            for path in t.paths.jobs_pending.glob("*.moving"):
                os.utime(path, (1, 1))
            recovered.append(jobs.reclaim_stale(t.paths, 200, 30))
            self.assertEqual(sum(recovered), 1)
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [t.paths.jobs_pending / (job.id + ".json")])

    def test_slow_claimer_cannot_destroy_a_reclaimed_claim(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            w1 = claimed(t.paths, "a", 1000.0)
            self.assertEqual(jobs.reclaim_stale(t.paths, 1000.0 + 1801, 1800.0), 1)
            w2 = claimed(t.paths, "a", 1e12)
            self.assertNotEqual(w1.path, w2.path)
            self.assertFalse(jobs.finish(t.paths, w1))
            self.assertFalse(jobs.requeue(t.paths, w1, 0.0, True))
            self.assertFalse(jobs.drop(t.paths, w1, "late"))
            self.assertTrue(w2.path.exists())
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [])
            self.assertTrue(jobs.finish(t.paths, w2))

    def _copies(self, t):
        return (list(t.paths.jobs_pending.glob("*.json"))
                + list(t.paths.jobs_running.glob("*.json"))
                + list(t.paths.jobs_running.glob("*.moving")))

    def test_requeue_crash_between_its_steps_leaves_one_copy_that_reclaim_restores(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1000.0)
            with mock.patch.object(jobs.os, "link", side_effect=OSError("crash")), \
                    mock.patch.object(jobs.os, "replace", side_effect=OSError("crash")):
                self.assertFalse(jobs.requeue(t.paths, c, 5.0, True))
            self.assertEqual(len(self._copies(t)), 1)
            self.assertEqual(jobs.reclaim_stale(t.paths, time.time() + 10, 1800.0), 0)
            for p in t.paths.jobs_running.glob("*.moving"):
                os.utime(str(p), (1.0, 1.0))
            self.assertEqual(jobs.reclaim_stale(t.paths, time.time(), 1800.0), 1)
            self.assertEqual(len(self._copies(t)), 1)
            restored = claimed(t.paths, "a", 1e12)
            self.assertEqual(restored.job.id, "j1")
            self.assertEqual(restored.job.attempts, 1)

    def test_reclaim_during_a_requeue_cannot_duplicate_the_job(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            w1 = claimed(t.paths, "a", 1000.0)
            real = jobs._move_to_pending
            seen = []

            def hooked(paths, held, job):
                seen.append(jobs.reclaim_stale(paths, time.time() + 10, 1800.0))
                seen.append(jobs.claim(paths, "a", 1e12))
                return real(paths, held, job)

            with mock.patch.object(jobs, "_move_to_pending", hooked):
                self.assertTrue(jobs.requeue(t.paths, w1, 0.0, False))
            self.assertEqual(seen, [0, None])
            self.assertEqual([p.name for p in self._copies(t)], ["j1.json"])

    def test_requeue_during_a_reclaim_returns_false(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            w1 = claimed(t.paths, "a", 1000.0)
            real = jobs._move_to_pending
            late = []

            def hooked(paths, held, job):
                late.append(jobs.requeue(paths, w1, 0.0, True))
                late.append(jobs.finish(paths, w1))
                return real(paths, held, job)

            with mock.patch.object(jobs, "_move_to_pending", hooked):
                self.assertEqual(jobs.reclaim_stale(t.paths, 1000.0 + 2000, 1800.0), 1)
            self.assertEqual(late, [False, False])
            self.assertEqual([p.name for p in self._copies(t)], ["j1.json"])

    def test_requeue_keeps_a_pending_job_with_the_same_id(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1", hint="first"))
            c = claimed(t.paths, "a", 1000.0)
            jobs.enqueue(t.paths, make_job("j1", hint="second"))  # gets its own id or name
            self.assertTrue(jobs.requeue(t.paths, c, 0.0, False))
            hints = sorted(json.loads(p.read_text(encoding="utf-8"))["hint"]
                           for p in t.paths.jobs_pending.glob("*.json"))
            self.assertEqual(hints, ["first", "second"])

    def test_reclaim_keeps_a_pending_job_with_the_same_id(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1", hint="first"))
            jobs.claim(t.paths, "a", 1000.0)
            (t.paths.jobs_pending / "j1.json").write_text(
                json.dumps(asdict(make_job("j1", hint="newer"))), encoding="utf-8")
            self.assertEqual(jobs.reclaim_stale(t.paths, 1000.0 + 2000, 1800.0), 1)
            hints = sorted(json.loads(p.read_text(encoding="utf-8"))["hint"]
                           for p in t.paths.jobs_pending.glob("*.json"))
            self.assertEqual(hints, ["first", "newer"])
            self.assertEqual(jobs.pending_count(t.paths, "a"), 2)

    def test_deeply_nested_or_huge_job_content_is_set_aside(self):
        with temp_env() as t:
            (t.paths.jobs_pending / "deep.json").write_text("[" * 200000, encoding="utf-8")
            data = asdict(make_job("big"))
            text = json.dumps(data).replace('"created": 100.0', '"created": 1e999')
            (t.paths.jobs_pending / "big.json").write_text(text, encoding="utf-8")
            data = asdict(make_job("huge"))
            data["created"] = 10 ** 400  # an integer too large for a float
            (t.paths.jobs_pending / "huge.json").write_text(json.dumps(data), encoding="utf-8")
            self.assertIsNone(jobs.claim(t.paths, "a", 1e12))
            self.assertEqual(len(list(t.paths.jobs_bad.iterdir())), 3)

    def test_unexpected_names_are_set_aside(self):
        with temp_env() as t:
            good = json.dumps(asdict(make_job("j1")))
            (t.paths.jobs_pending / "j1.extra.json").write_text(good, encoding="utf-8")
            (t.paths.jobs_running / "j1.json").write_text(good, encoding="utf-8")
            jobs.reclaim_stale(t.paths, time.time(), 1800.0)
            self.assertEqual(jobs.claim(t.paths, "a", 1e12), None)
            self.assertEqual(len(list(t.paths.jobs_bad.iterdir())), 2)
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_has_pending_counts_running_and_owned_jobs(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("m1", kind="merge", payload={"key": "k"}))
            c = claimed(t.paths, "a", 1000.0)
            self.assertTrue(jobs.has_pending(t.paths, "a", "merge", "k"))
            held = jobs._own(c.path)
            self.assertTrue(jobs.has_pending(t.paths, "a", "merge", "k"))
            self.assertFalse(jobs.has_pending(t.paths, "a", "merge", "other"))
            self.assertIsNotNone(held)

    def test_has_pending_any_ignores_the_account(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("m1", kind="merge", payload={"key": "k"}))
            self.assertTrue(jobs.has_pending_any(t.paths, "merge", "k"))
            self.assertFalse(jobs.has_pending(t.paths, "b", "merge", "k"))
            self.assertFalse(jobs.has_pending_any(t.paths, "segment", "k"))
            self.assertFalse(jobs.has_pending_any(t.paths, "merge", "other"))

    def test_far_future_times_are_clamped_to_the_file_write_time(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("j1", not_before=1e300, created=1e300))
            wrote = path.stat().st_mtime
            self.assertIsNone(jobs.claim(t.paths, "a", wrote + 1000))
            cap = jobs.MAX_NOT_BEFORE_AHEAD_S
            self.assertIsNone(jobs.claim(t.paths, "a", wrote + cap - 5))
            # the cap is tied to the file, so it does not slide with the wall clock
            old = wrote - 3 * cap
            os.utime(str(path), (old, old))
            c = claimed(t.paths, "a", old + cap + 1)
            self.assertEqual(c.job.id, "j1")
            self.assertLessEqual(c.job.created, old + 1)

    def test_future_created_does_not_sort_last(self):
        with temp_env() as t:
            x = jobs.enqueue(t.paths, make_job("x", created=1e15))
            os.utime(str(x), (1000.0, 1000.0))
            jobs.enqueue(t.paths, make_job("z", created=2000.0))
            self.assertEqual(claimed(t.paths, "a", 1e12).job.id, "x")

    def test_requeue_stalled_past_the_age_limit_cannot_publish_twice(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            w1 = claimed(t.paths, "a", 1000.0)
            real = jobs.atomic_write_text
            fired = []

            def stalled(path, text):
                if not fired:
                    fired.append(True)
                    for p in t.paths.jobs_running.glob("*.moving"):
                        os.utime(str(p), (1.0, 1.0))
                    self.assertEqual(jobs.reclaim_stale(t.paths, time.time(), 1800.0), 1)
                return real(path, text)

            with mock.patch.object(jobs, "atomic_write_text", stalled):
                self.assertFalse(jobs.requeue(t.paths, w1, 0.0, False))
            self.assertEqual([p.name for p in self._copies(t)], ["j1.json"])
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_reclaim_only_unlinks_an_owned_file_that_is_already_published(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1000.0)
            held = jobs._own(c.path)
            assert held is not None
            os.link(str(held), str(t.paths.jobs_pending / "j1.json"))
            self.assertEqual(jobs.reclaim_stale(t.paths, time.time(), 1800.0), 0)
            self.assertFalse(held.exists())
            self.assertEqual([p.name for p in self._copies(t)], ["j1.json"])

    def test_a_published_moves_leftover_is_never_dropped_while_its_copy_waits(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1", attempts=2))
            c = claimed(t.paths, "a", 1000.0)
            real = jobs._remove
            # Stopped after the link into pending, before the owned name went.
            with mock.patch.object(jobs, "_remove",
                                   lambda p: False if p.suffix == ".moving" else real(p)):
                self.assertTrue(jobs.requeue(t.paths, c, 0.0, False))
            leftover = list(t.paths.jobs_running.glob("*.moving"))
            # The copy is claimed and put back: it moves on to another file.
            self.assertTrue(jobs.requeue(t.paths, claimed(t.paths, "a", 1e12), 0.0, False))
            for p in leftover:
                os.utime(str(p), (1.0, 1.0))
            dropped = []  # type: List[jobs.Job]
            jobs.reclaim_stale(t.paths, time.time(), 1800.0, 2, on_drop=dropped.append)
            self.assertEqual(dropped, [])
            self.assertEqual([p.name for p in self._copies(t)], ["j1.json"])

    def test_owned_and_temporary_files_are_judged_by_the_wall_clock(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1000.0)
            held = jobs._own(c.path)
            assert held is not None
            tmp = t.paths.jobs_pending / "x.abc.tmp"
            tmp.write_text("x", encoding="utf-8")
            far = time.time() + 10 ** 7
            self.assertEqual(jobs.reclaim_stale(t.paths, far, 1800.0), 0)
            self.assertTrue(held.exists())
            self.assertTrue(tmp.exists())

    def test_claim_survives_a_running_file_that_vanishes(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1", created=1.0))
            jobs.enqueue(t.paths, make_job("j2", created=2.0))
            real = jobs._load

            def vanish(path, **kw):
                if path.parent == t.paths.jobs_running and path.name.startswith("j1."):
                    path.unlink()
                    raise OSError("transient")
                return real(path, **kw)

            with mock.patch.object(jobs, "_load", vanish):
                c = claimed(t.paths, "a", 1e12)
            self.assertEqual(c.job.id, "j2")

    def test_oversized_integer_fields_are_content_errors(self):
        for override in ({"attempts": 2 ** 60}, {"start_offset": -2 ** 60},
                         {"end_offset": 2 ** 54}):
            with temp_env() as t:
                data = asdict(make_job("j1"))
                data.update(override)
                (t.paths.jobs_pending / "j1.json").write_text(json.dumps(data), encoding="utf-8")
                self.assertIsNone(jobs.claim(t.paths, "a", 1e12), str(override))
                self.assertEqual(len(list(t.paths.jobs_bad.iterdir())), 1)

    def test_job_file_round_trip(self):
        with temp_env() as t:
            job = make_job("j1", session_id="s", transcript_path="/t/x.jsonl",
                           start_offset=5, end_offset=9, hint="h",
                           payload={"key": "k", "n": [1, 2]})
            path = jobs.enqueue(t.paths, job)
            self.assertEqual(path.parent, t.paths.jobs_pending)
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(on_disk), {f.name for f in fields(jobs.Job)})
            c = claimed(t.paths, "a", 1e12)
            self.assertEqual(asdict(c.job), asdict(job))

    def test_job_has_defaults_for_python_39(self):
        job = make_job("j1")
        self.assertEqual(job.payload, {})
        self.assertIsNot(job.payload, make_job("j2").payload)

    def test_claim_moves_to_running(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1e12)
            self.assertEqual(c.job.id, "j1")
            self.assertEqual(c.path.parent, t.paths.jobs_running)
            self.assertTrue(c.path.exists())
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [])
            self.assertIsNone(jobs.claim(t.paths, "a", 1e12))

    def test_claim_takes_oldest_first(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("new", created=300.0))
            jobs.enqueue(t.paths, make_job("old", created=100.0))
            jobs.enqueue(t.paths, make_job("mid", created=200.0))
            order = [claimed(t.paths, "a", 1e12).job.id for _ in range(3)]
            self.assertEqual(order, ["old", "mid", "new"])

    def test_claim_takes_a_preferred_job_before_older_ones(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("old", created=100.0))
            jobs.enqueue(t.paths, make_job("new", created=300.0))
            jobs.enqueue(t.paths, make_job("later", created=200.0, not_before=500.0))
            prefer = {"new", "later", "absent"}
            order = [claimed(t.paths, "a", 100.0, prefer).job.id for _ in range(2)]
            self.assertEqual(order, ["new", "old"])

    def test_claim_filters_account_and_not_before(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("other", account="b", created=1.0))
            jobs.enqueue(t.paths, make_job("later", not_before=500.0, created=2.0))
            jobs.enqueue(t.paths, make_job("ready", created=3.0))
            self.assertEqual(claimed(t.paths, "a", 100.0).job.id, "ready")
            self.assertIsNone(jobs.claim(t.paths, "a", 100.0))
            self.assertEqual(claimed(t.paths, "a", 500.0).job.id, "later")
            self.assertEqual(claimed(t.paths, "b", 100.0).job.id, "other")

    def test_one_claimer_wins(self):
        ctx = multiprocessing.get_context("spawn")
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("only"))
            results, _ = _run_processes(
                ctx, _claim_worker, lambda b, q: (str(t.paths.root), "a", b, q), 3)
            claimed = [i for got in results for i in got]
            self.assertEqual(claimed, ["only"])

    def test_many_claimers_claim_each_job_once(self):
        ctx = multiprocessing.get_context("spawn")
        with temp_env() as t:
            ids = ["job%02d" % i for i in range(24)]
            for i, name in enumerate(ids):
                jobs.enqueue(t.paths, make_job(name, created=float(i)))
            results, procs = _run_processes(
                ctx, _claim_worker, lambda b, q: (str(t.paths.root), "a", b, q), 4)
            claimed = [i for got in results for i in got]
            self.assertEqual(sorted(claimed), sorted(ids))
            self.assertEqual(len(claimed), len(set(claimed)))
            for p in procs:
                self.assertEqual(p.exitcode, 0)
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [])

    def test_reclaim_stale(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("old"))
            jobs.enqueue(t.paths, make_job("fresh", created=200.0))
            jobs.claim(t.paths, "a", 1000.0)
            jobs.claim(t.paths, "a", 1900.0)
            self.assertEqual(jobs.reclaim_stale(t.paths, 1000.0 + 1800.0 + 1, 1800.0), 1)
            self.assertEqual([p.stem for p in t.paths.jobs_pending.iterdir()], ["old"])
            self.assertEqual([p.name.split(".")[0] for p in t.paths.jobs_running.iterdir()],
                             ["fresh"])
            self.assertEqual(claimed(t.paths, "a", 1e12).job.id, "old")

    def test_an_exhausted_job_is_recorded_before_it_is_removed_and_kept_when_that_fails(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1", attempts=2))
            jobs.claim(t.paths, "a", 1000.0)
            later = 1000.0 + 1801

            def refuse(job: jobs.Job) -> None:
                raise OSError("store unavailable")

            self.assertEqual(jobs.reclaim_stale(t.paths, later, 1800.0, 2, on_drop=refuse), 0)
            [kept] = list(t.paths.jobs_running.iterdir())
            os.utime(str(kept), (1.0, 1.0))  # its owner is long gone
            recorded = []  # type: list
            jobs.reclaim_stale(t.paths, later, 1800.0, 2, on_drop=recorded.append)
            self.assertEqual([j.id for j in recorded], ["j1"])
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_claim_stamps_running_age_from_the_claim(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("j1"))
            os.utime(str(path), (1.0, 1.0))
            jobs.claim(t.paths, "a", 5000.0)
            self.assertEqual(jobs.reclaim_stale(t.paths, 5000.0 + 10, 1800.0), 0)

    def test_requeue_and_drop(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1e12)
            jobs.requeue(t.paths, c, not_before=900.0, count_attempt=False)
            self.assertFalse(c.path.exists())
            self.assertIsNone(jobs.claim(t.paths, "a", 800.0))
            c = claimed(t.paths, "a", 900.0)
            self.assertEqual((c.job.attempts, c.job.account), (0, "a"))
            jobs.requeue(t.paths, c, not_before=0.0, count_attempt=True)
            c = claimed(t.paths, "a", 900.0)
            self.assertEqual(c.job.attempts, 1)
            jobs.drop(t.paths, c, "gave up")
            self.assertFalse(c.path.exists())
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [])
            log_text = (t.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertIn("gave up", log_text)

    def test_finish_removes_running_file(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("j1"))
            c = claimed(t.paths, "a", 1e12)
            jobs.finish(t.paths, c)
            jobs.finish(t.paths, c)  # already gone is fine
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_pending_count_and_has_pending(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("m1", kind="merge", payload={"key": "scope-1"}))
            jobs.enqueue(t.paths, make_job("s1"))
            jobs.enqueue(t.paths, make_job("x1", account="b"))
            self.assertEqual(jobs.pending_count(t.paths, "a"), 2)
            self.assertTrue(jobs.has_pending(t.paths, "a", "merge", "scope-1"))
            self.assertFalse(jobs.has_pending(t.paths, "a", "merge", "scope-2"))
            self.assertFalse(jobs.has_pending(t.paths, "b", "merge", "scope-1"))
            self.assertFalse(jobs.has_pending(t.paths, "a", "segment", "scope-1"))

    def test_has_pending_file_stops_at_a_job_file_without_reading_it(self):
        with temp_env() as t:
            self.assertFalse(jobs.has_pending_file(t.paths))  # no folder yet
            t.paths.jobs_pending.mkdir(parents=True, exist_ok=True)
            (t.paths.jobs_pending / "j0.json.tmp").write_text("x", encoding="utf-8")
            (t.paths.jobs_pending / "bad name.json").write_text("x", encoding="utf-8")
            (t.paths.jobs_pending / "d1.json").mkdir()
            with mock.patch.object(jobs, "_load", side_effect=AssertionError("parsed")), \
                    mock.patch.object(jobs, "_list", side_effect=AssertionError("listed")):
                self.assertFalse(jobs.has_pending_file(t.paths))
                jobs.enqueue(t.paths, make_job("x1", account="b"))
                self.assertTrue(jobs.has_pending_file(t.paths))

    def test_has_pending_file_skips_an_entry_it_cannot_inspect_or_whose_name_only_starts_right(
            self):
        """A claim-shaped name with a trailing line feed is no claim, and an entry whose type
        cannot be read now does not hide a later claim in the same folder."""
        claim = "c1.%s.json" % ("0" * 32)

        class Entry:
            def __init__(self, name: str, kind: Any) -> None:
                self.name, self.kind = name, kind

            def is_file(self, follow_symlinks: bool = True) -> bool:
                if isinstance(self.kind, Exception):
                    raise self.kind
                return bool(self.kind)

        def listing(*entries: Entry) -> Any:
            def scandir(folder: str) -> Any:
                found = list(entries) if folder.endswith("running") else []
                return mock.MagicMock(__enter__=lambda _: iter(found),
                                      __exit__=lambda *_: False)
            return scandir

        with temp_env() as t:
            for entries, expected in (
                    ((Entry(claim + "\n", True), Entry(claim, OSError(5, "io"))), False),
                    ((Entry(claim, OSError(5, "io")), Entry("c2.%s.moving" % ("0" * 32), True)),
                     True)):
                with mock.patch.object(jobs.os, "scandir", listing(*entries)):
                    self.assertIs(jobs.has_pending_file(t.paths), expected)

    def test_has_pending_file_counts_a_claim_left_in_running(self):
        """A job whose requeue failed sits only in `running/`: a session start must still start
        a worker, whose recovery puts it back."""
        with temp_env() as t:
            t.paths.jobs_running.mkdir(parents=True, exist_ok=True)
            (t.paths.jobs_running / "notes.json").write_text("x", encoding="utf-8")
            self.assertFalse(jobs.has_pending_file(t.paths))
            for name in ("c1.%s.json" % ("0" * 32), "c2.%s.moving" % ("0" * 32)):
                path = t.paths.jobs_running / name
                path.write_text("x", encoding="utf-8")
                self.assertTrue(jobs.has_pending_file(t.paths), name)
                path.unlink()

    def test_earlier_jobs_sees_a_job_claimed_during_the_pending_pass(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("e1", session_id="s", start_offset=0, end_offset=10))
            jobs.enqueue(t.paths, make_job("l1", session_id="s", start_offset=10,
                                           end_offset=20, created=300.0))
            real = jobs._scan
            state = {"claimed": False}

            def scan(paths, folder, kind, **kwargs):
                if kind == "pending" and not state["claimed"]:
                    state["claimed"] = True
                    claimed(paths, "a", 1000.0)  # claimed after the running pass looked
                yield from real(paths, folder, kind, **kwargs)

            with mock.patch.object(jobs, "_scan", scan):
                self.assertEqual([j.id for j in jobs.earlier_jobs(t.paths, "s", 10, "l1")],
                                 ["e1"])

    def test_find_queued_sees_a_job_claimed_during_the_pending_pass(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("e1"))
            real = jobs._scan
            state = {"claimed": False}

            def scan(paths, folder, kind, **kwargs):
                if kind == "pending" and not state["claimed"]:
                    state["claimed"] = True
                    claimed(paths, "a", 1000.0)  # claimed after the running pass looked
                yield from real(paths, folder, kind, **kwargs)

            with mock.patch.object(jobs, "_scan", scan):
                found = jobs.find_queued(t.paths, "e1")
            self.assertEqual(found.id if found else None, "e1")

    def test_find_queued_sees_a_job_rewritten_during_the_pending_pass(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("e1"))
            real = jobs._scan
            state = {"moved": False}

            def scan(paths, folder, kind, **kwargs):
                if kind == "pending" and not state["moved"]:
                    state["moved"] = True  # `retry_now` took it aside after the moving pass
                    path.rename(path.with_name("e1.%s.moving" % ("0" * 32)))
                yield from real(paths, folder, kind, **kwargs)

            with mock.patch.object(jobs, "_scan", scan):
                found = jobs.find_queued(t.paths, "e1")
            self.assertEqual(found.id if found else None, "e1")

    def test_find_queued_sees_a_job_a_whole_retry_takes_aside_during_the_pending_pass(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("e1", not_before=500.0))
            load, listing, move = jobs._load, jobs._list, jobs._move_to_pending
            deferred = []  # type: List[Any]  # the rest of a `retry_now` that took the job aside
            state = {"retried": False}

            def aside(p: Path, check_name: bool = True) -> jobs.Job:
                if p == path and not state["retried"]:  # listed by the pending pass
                    state["retried"] = True
                    with mock.patch.object(jobs, "_move_to_pending",
                                           lambda *args, **kw: deferred.append(args)):
                        jobs.retry_now(t.paths, "e1", 100.0)
                return load(p, check_name)

            def listed(*args: Any, **kw: Any) -> List[Path]:
                while deferred:  # put back in pending before the next pass lists its folder
                    move(*deferred.pop())
                return listing(*args, **kw)

            with mock.patch.object(jobs, "_load", aside), mock.patch.object(jobs, "_list", listed):
                found = jobs.find_queued(t.paths, "e1")
            self.assertTrue(state["retried"])
            self.assertEqual(found.not_before if found else None, 100.0)

    def test_find_segment_sees_a_range_queued_under_a_generated_id(self):
        with temp_env() as t:
            own = jobs.segment_job_id("s", 10, 1)
            jobs.enqueue(t.paths, make_job(own, session_id="s", start_offset=10, end_offset=5,
                                           payload={"generation": 1}))  # a shrink report
            forward = make_job(own, session_id="s", start_offset=10, end_offset=30,
                               payload={"generation": 1})
            jobs.enqueue(t.paths, forward)
            self.assertNotEqual(forward.id, own)
            found = jobs.find_segment(t.paths, "s", 10, 1)
            self.assertEqual(found.id if found else None, forward.id)
            self.assertIsNone(jobs.find_segment(t.paths, "s", 10, 2))

    def test_find_segment_judges_a_carried_generation_alone_and_a_legacy_job_by_first_id(self):
        with temp_env() as t:
            own = jobs.segment_job_id("s", 10, 2)
            jobs.enqueue(t.paths, make_job(own, session_id="s", start_offset=10, end_offset=30,
                                           payload={"generation": 1}))
            self.assertIsNone(jobs.find_segment(t.paths, "s", 10, 2))  # the worker drops it
            legacy = make_job(jobs.new_job_id(), session_id="s", start_offset=40, end_offset=50,
                              payload={"first_id": jobs.segment_job_id("s", 40, 2)})
            jobs.enqueue(t.paths, legacy)  # 0.2.0's range, given a fresh id by recovery
            found = jobs.find_segment(t.paths, "s", 40, 2)
            self.assertEqual(found.id if found else None, legacy.id)

    def test_find_counts_a_listed_file_moved_away_before_it_is_read_as_unchecked(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("e1"))
            load = jobs._load

            def moved(p: Path, check_name: bool = True) -> jobs.Job:
                if p == path:  # moved on twice, out of every later pass's sight
                    p.unlink()
                return load(p, check_name)

            missed = []  # type: List[Path]
            with mock.patch.object(jobs, "_load", moved):
                self.assertIsNone(jobs.find_queued(t.paths, "e1", missed))
            self.assertIn(path, missed)

    def test_an_id_is_taken_while_a_queue_file_is_named_for_it(self):
        with temp_env() as t:
            self.assertFalse(jobs.id_taken(t.paths, "e1"))
            jobs.enqueue(t.paths, make_job("e1"))
            self.assertTrue(jobs.id_taken(t.paths, "e1"))
            claimed(t.paths, "a", 1000.0)
            self.assertTrue(jobs.id_taken(t.paths, "e1"))  # claimed: no run on record yet
            self.assertFalse(jobs.id_taken(t.paths, "e2"))
            with mock.patch.object(jobs.os, "listdir", side_effect=PermissionError):
                self.assertTrue(jobs.id_taken(t.paths, "e2"))  # cannot be ruled out

    def test_find_queued_counts_only_unreadable_files_that_may_hold_the_job(self):
        with temp_env() as t:
            path = jobs.enqueue(t.paths, make_job("other"))
            with mock.patch.object(jobs, "_load", side_effect=PermissionError):
                missed = []  # type: List[Path]
                self.assertIsNone(jobs.find_queued(t.paths, "mine", missed))
                self.assertEqual(missed, [])  # named for another job: it cannot hold this one
                os.rename(str(path), str(path.with_name("other.%s.moving" % ("0" * 32))))
                self.assertIsNone(jobs.find_queued(t.paths, "mine", missed))
                self.assertNotEqual(missed, [])  # a moving file may hold any job
                missed.clear()
                jobs.enqueue(t.paths, make_job("mine"))
                self.assertIsNone(jobs.find_queued(t.paths, "mine", missed))
                self.assertIn(t.paths.jobs_pending / "mine.json", missed)

    def test_job_generation_reads_only_a_non_negative_int(self):
        found = [jobs.job_generation(make_job("e1", payload=payload))
                 for payload in ({"generation": 2}, {"generation": 0}, {"generation": True},
                                 {"generation": -1}, {"generation": "1"}, {})]
        self.assertEqual(found, [2, 0, None, None, None, None])

    def test_two_publishers_of_one_name_never_both_succeed_without_hard_links(self):
        with temp_env() as t:
            t.paths.jobs_pending.mkdir(parents=True, exist_ok=True)
            target = t.paths.jobs_pending / "e1.json"
            first, second = (t.paths.jobs_pending / (name + ".tmp") for name in "ab")
            for src in (first, second):
                src.write_text("{}", encoding="utf-8")
            real = os.replace
            outcomes = []  # type: List[Any]

            def replace(src: Any, dst: Any) -> None:
                if src == str(first) and not outcomes:  # the second runs between check and act
                    try:
                        outcomes.append(jobs._publish(second, target))
                    except OSError:
                        outcomes.append("busy")
                real(src, dst)

            with mock.patch.object(jobs.os, "link", side_effect=PermissionError), \
                    mock.patch.object(jobs.os, "replace", replace), \
                    mock.patch.object(jobs, "_PUBLISH_TRIES", 1):
                outcomes.append(jobs._publish(first, target))
            self.assertEqual(outcomes.count(True), 1)

    def test_a_publisher_with_hard_links_never_lands_between_the_check_and_act_of_one_without(
            self):
        with temp_env() as t:
            t.paths.jobs_pending.mkdir(parents=True, exist_ok=True)
            target = t.paths.jobs_pending / "e1.json"
            first, second = (t.paths.jobs_pending / (name + ".tmp") for name in "ab")
            for src in (first, second):
                src.write_text("{}", encoding="utf-8")
            real_link, real_replace = os.link, os.replace
            outcomes = []  # type: List[Any]

            def link(src: Any, dst: Any) -> None:
                if src == str(first):  # only the first publisher cannot make hard links
                    raise PermissionError(src)
                real_link(src, dst)

            def replace(src: Any, dst: Any) -> None:
                if src == str(first) and not outcomes:  # the second runs between check and act
                    try:
                        outcomes.append(jobs._publish(second, target))
                    except OSError:
                        outcomes.append("busy")
                real_replace(src, dst)

            with mock.patch.object(jobs.os, "link", link), \
                    mock.patch.object(jobs.os, "replace", replace), \
                    mock.patch.object(jobs, "_PUBLISH_TRIES", 1):
                outcomes.append(jobs._publish(first, target))
            self.assertEqual(outcomes.count(True), 1)

    def test_a_publisher_waits_only_for_one_publishing_the_same_name(self):
        with temp_env() as t:
            t.paths.jobs_pending.mkdir(parents=True, exist_ok=True)
            first, second = (t.paths.jobs_pending / (name + ".tmp") for name in "ab")
            for src in (first, second):
                src.write_text("{}", encoding="utf-8")
            other = t.paths.jobs_pending / "other.json"
            held = locks.Lock(jobs._publish_lock(other), jobs.PUBLISH_LOCK_STALE_S)
            self.assertTrue(held.acquire())
            try:
                with mock.patch.object(jobs, "_PUBLISH_TRIES", 1):
                    self.assertTrue(jobs._publish(first, t.paths.jobs_pending / "e1.json"))
                    with self.assertRaises(OSError):
                        jobs._publish(second, other)
            finally:
                held.release()

    def test_a_publish_without_hard_links_never_replaces_a_file_written_after_its_check(self):
        # A publisher that takes no publish lock (0.2.0 or 0.3.0) writes the name between this
        # publisher's check and its rename: the check is made to miss that file.
        with temp_env() as t:
            t.paths.jobs_pending.mkdir(parents=True, exist_ok=True)
            probe = t.paths.jobs_pending / "probe"
            probe.write_text("", encoding="utf-8")
            if fsutil.rename_noreplace(probe, probe.with_name("probed")) is None:
                self.skipTest("this system offers no no-replace rename, so the check-and-replace stays")
            src = t.paths.jobs_pending / "a.tmp"
            src.write_text("mine", encoding="utf-8")
            target = t.paths.jobs_pending / "e1.json"
            target.write_text("theirs", encoding="utf-8")
            with mock.patch.object(jobs.os, "link", side_effect=PermissionError(1, "no links")), \
                    mock.patch.object(Path, "exists", return_value=False):
                published = jobs._publish(src, target)
            self.assertFalse(published)
            self.assertEqual(target.read_text(encoding="utf-8"), "theirs")

    def test_a_retry_refused_by_a_busy_publish_lock_changes_nothing(self):
        with temp_env() as t:
            later = time.time() + 3 * 86400
            jobs.enqueue(t.paths, make_job("x", not_before=later))
            path = t.paths.jobs_pending / "x.json"
            held = locks.Lock(jobs._publish_lock(path), jobs.PUBLISH_LOCK_STALE_S)
            self.assertTrue(held.acquire())
            try:
                with mock.patch.object(jobs, "_PUBLISH_TRIES", 1):
                    self.assertFalse(jobs.retry_now(t.paths, "x", time.time()))
            finally:
                held.release()
            self.assertEqual([p.name for p in t.paths.jobs_pending.iterdir()], ["x.json"])
            self.assertEqual(jobs._load(path).not_before, later)

    def test_a_job_whose_generation_is_present_but_invalid_is_set_aside(self):
        with temp_env() as t:
            for value in ("1", -1, True, None):
                jobs.enqueue(t.paths, make_job(jobs.new_job_id(), payload={"generation": value}))
            self.assertIsNone(jobs.claim(t.paths, "a", 1e12))
            self.assertEqual(len(list(t.paths.jobs_bad.iterdir())), 4)

    def test_earlier_jobs_lists_same_session_jobs_that_start_sooner(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("e1", session_id="s", start_offset=0, end_offset=10))
            jobs.enqueue(t.paths, make_job("e2", session_id="s", start_offset=10,
                                           end_offset=20, created=200.0))
            jobs.enqueue(t.paths, make_job("l1", session_id="s", start_offset=20,
                                           end_offset=30, created=300.0))
            jobs.enqueue(t.paths, make_job("o1", session_id="other", start_offset=0))
            ids = lambda: sorted(j.id for j in jobs.earlier_jobs(t.paths, "s", 20, "l1"))
            self.assertEqual(ids(), ["e1", "e2"])
            claimed(t.paths, "a", 1000.0)  # e1 now runs; it still counts
            self.assertEqual(ids(), ["e1", "e2"])
            self.assertEqual(jobs.earlier_jobs(t.paths, "s", 0, "e1"), [])

    def requeue_after_first_scan(self, c):
        """A `_scan` that puts the claimed job back in pending/ once its first folder is read."""
        real = jobs._scan
        state = {"scans": 0}

        def scan(paths, folder, kind, **kwargs):
            yield from real(paths, folder, kind, **kwargs)
            state["scans"] += 1
            if state["scans"] == 1:
                self.assertTrue(jobs.requeue(paths, c, 0.0, count_attempt=False))

        return mock.patch.object(jobs, "_scan", scan)

    def test_an_earlier_job_requeued_during_the_scan_is_still_seen(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("e1", session_id="s", start_offset=0, end_offset=10))
            c = claimed(t.paths, "a", 1000.0)
            jobs.enqueue(t.paths, make_job("l1", session_id="s", start_offset=10,
                                           end_offset=20, created=300.0))
            with self.requeue_after_first_scan(c):
                self.assertEqual([j.id for j in jobs.earlier_jobs(t.paths, "s", 10, "l1")],
                                 ["e1"])

    def test_a_keyed_job_requeued_during_the_scan_is_still_seen(self):
        with temp_env() as t:
            jobs.enqueue(t.paths, make_job("m1", kind="merge", payload={"key": "k"}))
            c = claimed(t.paths, "a", 1000.0)
            with self.requeue_after_first_scan(c):
                self.assertTrue(jobs.has_pending(t.paths, "a", "merge", "k"))

    def test_unparsable_job_is_set_aside_not_retried(self):
        with temp_env() as t:
            (t.paths.jobs_pending / "broken.json").write_text("{not json", encoding="utf-8")
            (t.paths.jobs_pending / "wrong.json").write_text(
                json.dumps({"id": "wrong", "kind": 5}), encoding="utf-8")
            (t.paths.jobs_pending / "list.json").write_text("[1]", encoding="utf-8")
            jobs.enqueue(t.paths, make_job("good"))
            self.assertEqual(claimed(t.paths, "a", 1e12).job.id, "good")
            self.assertEqual(sorted(t.paths.jobs_pending.iterdir()), [])
            self.assertEqual(jobs.pending_count(t.paths, "a"), 0)
            bad = t.paths.jobs_pending.parent / "bad"
            self.assertEqual(len(list(bad.iterdir())), 3)
            self.assertEqual(bad, t.paths.jobs_bad)
            self.assertTrue((t.paths.logs / "claudalyst.log").exists())

    def test_unparsable_running_file_is_set_aside_at_claim(self):
        with temp_env() as t:
            (t.paths.jobs_pending / "id1.json").write_text(
                json.dumps({"id": "id1"}), encoding="utf-8")
            self.assertIsNone(jobs.claim(t.paths, "a", 1e12))
            self.assertEqual(list(t.paths.jobs_pending.iterdir()), [])
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_hostile_values_cannot_escape_the_queue(self):
        with temp_env() as t:
            before = {p for p in t.paths.root.parent.rglob("*")}
            hostile = "../../../escape"
            job = make_job(hostile, account="a/../x", session_id=hostile,
                           transcript_path=hostile + "/t.jsonl", cwd=hostile,
                           hint=hostile, payload={"key": hostile})
            path = jobs.enqueue(t.paths, job)
            self.assertEqual(path.parent, t.paths.jobs_pending)
            self.assertNotIn("..", path.name)
            self.assertNotIn(os.sep, path.name)
            c = claimed(t.paths, "a/../x", 1e12)
            self.assertEqual(c.path.parent, t.paths.jobs_running)
            self.assertEqual(c.job.session_id, hostile)  # data stays data
            jobs.requeue(t.paths, c, 0.0, True)
            c = claimed(t.paths, "a/../x", 1e12)
            jobs.finish(t.paths, c)
            created = {p for p in t.paths.root.parent.rglob("*")} - before
            for p in created:
                self.assertIn(t.paths.root, p.parents, str(p))  # not a sibling like store-x
            self.assertFalse((t.paths.root.parent.parent / "escape").exists())

    def test_job_file_with_hostile_id_is_not_trusted(self):
        with temp_env() as t:
            (t.paths.jobs_pending / "x.json").write_text(json.dumps(
                asdict(make_job("../../escape"))), encoding="utf-8")
            self.assertIsNone(jobs.claim(t.paths, "a", 1e12))
            self.assertEqual(list(t.paths.jobs_running.iterdir()), [])

    def test_new_job_ids_are_safe_and_ordered(self):
        a, b = jobs.new_job_id(1000.0), jobs.new_job_id(2000.0)
        self.assertLess(a, b)
        for value in (a, b):
            self.assertRegex(value, r"^[0-9a-f-]+$")

    def test_job_carries_no_environment_fields(self):
        names = {f.name.lower() for f in fields(jobs.Job)}
        for forbidden in ("env", "environ", "token", "secret", "password", "credentials"):
            self.assertNotIn(forbidden, names)


if __name__ == "__main__":
    unittest.main()
