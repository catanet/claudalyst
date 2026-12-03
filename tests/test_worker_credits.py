"""Tests for the credits pause, the plan usage calls report, and the keeper that holds an account
while the store refuses what its worker must record."""

import io
import json
import os
import sqlite3
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, List, cast
from unittest import mock

from claudalyst import cli, db, jobs, lifetime, worker
from claudalyst.worker import guard as worker_guard
from claudalyst.config import Config
from claudalyst.locks import Lock
from claudalyst.runner import (MalformedOutput, RateLimits, TransientError, UsageLimitError,
                               rate_limits)
from tests.helpers import ScriptedRunner
from tests.worker_support import ACCOUNT, SCREEN_EMPTY, WorkerCase


class CreditsTests(WorkerCase):
    def billed(self, answers: list) -> ScriptedRunner:
        """A runner whose every call reports it was billed to credits, the plan resetting in
        five hours."""
        self.reset = time.time() + 3 * 86400
        runner = ScriptedRunner(answers)
        setattr(runner, "limits", RateLimits("rejected", "seven_day", self.reset, "allowed",
                                             (self.reset,), (self.reset,), False, ()))
        return runner

    def guarded(self, runner: ScriptedRunner) -> worker._GuardedRunner:
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        return worker._GuardedRunner(runner, cast(Any, mock.Mock(refresh=lambda: True)),
                                     gate=guard.gate, observe=guard.observe)

    def test_a_call_billed_to_credits_keeps_its_answer_and_refuses_the_next(self):
        runner = self.billed([{"a": 1}, {"a": 2}])
        guarded = self.guarded(runner)
        self.assertEqual(guarded.run("x", model="m", effort="e", schema={}, timeout=1.0), {"a": 1})
        with self.assertRaises(worker.CreditsHeld) as caught:
            guarded.run("y", model="m", effort="e", schema={}, timeout=1.0)
        self.assertEqual(len(runner.calls), 1)
        assert caught.exception.retry_after is not None
        self.assertAlmostEqual(caught.exception.retry_after, 3 * 86400, delta=5)

    def test_the_pause_holds_even_when_the_store_cannot_record_it(self):
        runner = self.billed([{"a": 1}, {"a": 2}])
        guarded = self.guarded(runner)
        with mock.patch.object(db, "meta_set", side_effect=sqlite3.OperationalError("locked")):
            guarded.run("x", model="m", effort="e", schema={}, timeout=1.0)
        with self.assertRaises(worker.CreditsHeld):
            guarded.run("y", model="m", effort="e", schema={}, timeout=1.0)
        self.assertEqual(len(runner.calls), 1)

    def test_an_answered_call_the_plan_refused_was_billed(self):
        reset = time.time() + 86400
        runner = ScriptedRunner([{"a": 1}, {"a": 2}])
        setattr(runner, "limits", RateLimits("rejected", "seven_day", reset, "allowed",
                                             (), (reset,), True, ()))
        guarded = self.guarded(runner)
        guarded.run("x", model="m", effort="e", schema={}, timeout=1.0)
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), reset)

    def test_billing_holds_until_the_latest_billed_window_resets(self):
        now = 1_000_000.0

        def limits(billed=(), refusals=(), answered=False) -> RateLimits:
            return RateLimits(None, None, None, None, billed, refusals, answered, ())

        unknown = now + worker.NO_RESET_HOLD_S
        for case, until in ((limits(), None), (limits(billed=(now + 60, now + 600)), now + 600),
                            (limits(billed=(now - 10,)), None), (limits(billed=(None,)), unknown),
                            (limits(refusals=(now + 60,)), None),
                            (limits(refusals=(None,), answered=True), unknown)):
            with self.subTest(case=case):
                self.assertEqual(worker._billed_until(case, now), until)

    def test_a_shorter_pause_or_a_later_report_never_drops_one_the_store_refused(self):
        weekly = getattr(self.billed([]), "limits")
        short = time.time() + 3600
        answered = RateLimits("allowed", "five_hour", None, "allowed", (), (), True, ())
        for later in (weekly._replace(billed=(short,), refusals=(short,)), answered):
            with self.subTest(later=later.status):
                db.meta_set(self.conn, worker._hold_key(ACCOUNT), "0")
                guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time, lambda s: None)
                with mock.patch.object(worker, "record_limits", side_effect=sqlite3.OperationalError("locked")):
                    guard.observe(weekly)
                guard.observe(later)
                self.assertIsNone(guard.unsaved)
                self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)
                self.assertEqual((worker.plan_usage(self.conn, ACCOUNT) or {}).get("status"), later.status)

    def test_a_pause_the_store_refuses_holds_the_account_until_it_is_recorded(self):
        self.enqueue()
        runner = self.billed([SCREEN_EMPTY])
        failing = [mock.patch.object(worker, "record_limits",
                                     side_effect=sqlite3.OperationalError("full"))]
        seen = []  # type: List[bool]

        def sleep(seconds: float) -> None:
            if seconds < worker.KEEP_PAUSE_S or seen:
                return  # the guard's own quick retries come first
            seen.append(worker.acquire_slot(self.paths, ACCOUNT, 1) is None)  # the account stays held
            other = worker.acquire_slot(self.paths, "other-account", 1)  # its slot does not
            seen.append(other is not None)
            if other is not None:
                other.release()
            for patcher in failing:
                patcher.stop()

        for patcher in failing:
            patcher.start()
        worker.run_worker(self.paths, self.sealed, ACCOUNT, runner=runner, sleep=sleep)
        self.assertEqual(seen, [True, True])
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)
        freed = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert freed is not None
        self.addCleanup(freed.release)

    def test_a_kept_account_outlasts_a_failed_refresh_store_hold_or_purge_then_is_let_go(self):
        from claudalyst import locks
        self.enqueue()
        limits = getattr(self.billed([]), "limits")
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert slot is not None
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        guard.unsaved = (limits, time.time(), self.reset, self.reset)

        def stopped_with_nothing_due(*args: Any) -> bool:  # with a pause the store refused
            slot.slot_lock.release()
            args[6].append((slot.account_lock, guard))
            return False
        tick = [0]
        real_refresh, real_shared = locks.Lock.refresh, lifetime.acquire_shared
        failing = [mock.patch.object(worker, "record_limits",
                                     side_effect=sqlite3.OperationalError("full"))]

        def sleep(seconds: float) -> None:
            tick[0] += 1
            if tick[0] == 3:  # the store would take the record now, but a purge is marked
                for patcher in failing:
                    patcher.stop()

        def refresh(lock: Lock) -> bool:
            return False if tick[0] == 1 else real_refresh(lock)

        def shared(paths: Any) -> Any:
            if tick[0] == 3:
                raise AssertionError("the store was held while a purge was marked")
            return None if tick[0] == 2 else real_shared(paths)

        for patcher in failing:
            patcher.start()
        with mock.patch.object(worker, "_run_worker", stopped_with_nothing_due), \
                mock.patch.object(locks.Lock, "refresh", refresh), \
                mock.patch.object(lifetime, "acquire_shared", shared), \
                mock.patch.object(worker_guard, "purge_in_progress",
                                  side_effect=lambda paths: tick[0] == 3):
            worker.run_worker(self.paths, self.sealed, ACCOUNT, sleep=sleep)
        self.assertEqual(tick[0], 4)  # no store hold while the purge was marked
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)
        freed = worker.acquire_slot(self.paths, ACCOUNT, 1)  # the keeper let the account go
        assert freed is not None
        freed.release()

    def test_the_worker_command_holds_no_store_around_the_worker(self):
        shared = []  # type: List[List[str]]

        def run(paths: Any, *args: Any, **kwargs: Any) -> int:
            shared.append(sorted(p.name for p in lifetime.lock_dir(paths).glob("shared-*.lock")))
            return 0
        with mock.patch.object(worker, "run_worker", run):
            self.assertEqual(cli.main(["worker", "--account", ACCOUNT], self.sealed, io.StringIO()), 0)
        self.assertEqual(shared, [[]])

    def test_a_call_the_cli_answered_ends_the_wait_though_its_answer_fails_its_checks(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed", now)
        runner = ScriptedRunner([MalformedOutput("not the schema")])
        setattr(runner, "answered", True)
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        guarded = worker._GuardedRunner(runner, cast(Any, mock.Mock(refresh=lambda: True)),
                                        gate=guard.gate, observe=guard.observe, plain=guard.plain)
        with self.assertRaises(MalformedOutput):
            guarded.run("p", model="m", effort="low", schema={}, timeout=1)
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), 0.0)

    def test_the_shown_usage_stays_on_credits_until_the_latest_billed_window_resets(self):
        now = time.time()
        answered = RateLimits("allowed", None, None, None, (), (), True, ())
        worker.record_limits(self.conn, ACCOUNT, answered, now - 60, hold=now + 600,
                             billed=now + 900)
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")  # not enforced
        shown = worker.shown_usage(self.paths, self.conn, ACCOUNT, now) or {}
        self.assertEqual((shown.get("billed_until"), shown.get("overage")), (now + 900, True))
        out = io.StringIO()
        self.assertEqual(cli.main(["status"], self.sealed, out), 0)
        self.assertEqual(json.loads(out.getvalue())["plan"]["usage"]["billed_until"], now + 900)
        shown = worker.shown_usage(self.paths, self.conn, ACCOUNT, now + 700) or {}  # pause over
        self.assertEqual(shown.get("billed_until"), now + 900)

    def test_an_hourly_try_takes_its_hour_and_one_the_plan_takes_ends_the_wait(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        now = time.time()
        for job_id in ("job-1", "job-2"):
            self.enqueue(job_id, created=now)
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed")
        self.work(runner=ScriptedRunner([TransientError("timeout")]))  # settles nothing
        self.assertGreater(worker.usage_wait(self.paths, self.conn, Config(), ACCOUNT), now + 3000)
        # The report and the end of the wait are one write: neither without the other.
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed")
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        guard.gate()
        answered = RateLimits("allowed", "seven_day", None, "allowed", (), (), True, (),
                              succeeded=True)
        with mock.patch.object(worker, "_set_usage_wait", side_effect=sqlite3.OperationalError("locked")):
            guard.observe(answered)
        self.assertIsNone(worker.plan_usage(self.conn, ACCOUNT))
        # A call answered with no report at all (an older client) ends it too.
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed")
        guard.gate()
        guard.plain()
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), 0.0)

    def test_a_call_the_plan_takes_during_the_hourly_try_ends_the_wait(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed")
        self.enqueue()
        runner = ScriptedRunner([SCREEN_EMPTY])
        setattr(runner, "limits", RateLimits("allowed", "seven_day", None, "allowed", (), (), True,
                                             (), succeeded=True))
        self.work(runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.paths.config.write_text(json.dumps({"credits": "pause"}), encoding="utf-8")
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), 0.0)

    def test_a_try_that_did_not_plainly_succeed_leaves_the_wait(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        allowed = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "isUsingOverage": False}})
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        for flag, code in ((None, 0), (1, 0), (False, 1)):
            with self.subTest(flag=flag, code=code):
                now = time.time()
                worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed")
                guard.gate()
                last = json.dumps({"type": "result", "is_error": flag})
                limits = rate_limits(allowed + "\n" + last, code)
                assert limits is not None
                guard.observe(limits)
                self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), now + 3 * 86400)

    def test_under_pause_a_try_needs_a_report_that_says_it_was_not_billed(self):
        now = time.time()
        reset = now + 3600
        silent = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "resetsAt": reset}})
        answer = json.dumps({"type": "result", "is_error": False})
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        # A report that does not say whether the call billed pauses the account.
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "rejected")
        guard.gate()
        limits = rate_limits(silent + "\n" + answer, 0)
        assert limits is not None
        guard.observe(limits)
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), reset)
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), now + 3 * 86400)
        # An answered call with no report at all leaves the wait to its reset.
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        db.meta_set(self.conn, worker._hold_key(ACCOUNT), "0")
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "rejected")
        guard.gate()
        guard.plain()
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), now + 3 * 86400)

    def test_a_call_refused_before_it_starts_leaves_the_wait_as_it_is(self):
        self.enqueue()
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 7200, now + 3600, "rejected")
        worker.handle_failure(self.paths, self.claim(), worker.AccountWaiting(retry_after=7200.0), now + 5,
                              self.conn)
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), now + 7200)
        self.assertEqual(worker._probe(self.conn, ACCOUNT), (now + 3600, "rejected", 0.0))
        self.assertEqual([j["not_before"] for j in self.pending()], [now + 5])

    def test_a_refusal_after_a_billed_call_keeps_the_longer_pause(self):
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
        guard.observe(getattr(self.billed([]), "limits"))  # billed, then the call failed
        self.enqueue()
        worker.handle_failure(self.paths, self.claim(), UsageLimitError(), time.time(), self.conn)
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), self.reset)

    def test_the_pause_holds_the_account_until_the_setting_changes(self):
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0, session_id="other-session")
        runner = self.billed([SCREEN_EMPTY, SCREEN_EMPTY])
        self.work(runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)
        self.assertEqual([j["id"] for j in self.pending()], ["job-b"])
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.work(runner=runner)  # choosing to use credits lifts the pause at once
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(self.pending(), [])

    def test_with_credits_in_use_learning_goes_on(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0, session_id="other-session")
        runner = self.billed([SCREEN_EMPTY, SCREEN_EMPTY])
        self.work(runner=runner)
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), 0.0)
        self.assertEqual(self.pending(), [])

    def test_a_credits_pause_stops_an_earlier_version_and_is_no_usage_limit_wait(self):
        now = time.time()
        hold = now + 86400
        limits = RateLimits("allowed", "seven_day", hold, "allowed", (hold,), (), True, ())
        worker.record_limits(self.conn, ACCOUNT, limits, now, hold=hold, billed=hold)

        def cooling() -> bool:  # what an earlier version checks before it claims a job
            value = db.meta_get(self.conn, worker._cooldown_key(ACCOUNT))
            return value is not None and now < float(value) and float(value) >= hold
        self.assertTrue(cooling())
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), hold)
        self.assertFalse(worker._legacy_wait(self.conn, ACCOUNT, now))
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), 0.0)
        # A shorter usage-limit wait keeps its own reset and hourly try, and ending it keeps
        # the pause for an earlier version.
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3600, now + 600, "rejected", now)
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), now + 3600)
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), now + 600)
        self.assertTrue(cooling())
        self.assertTrue(worker._end_wait(self.paths, self.conn, ACCOUNT, now + 3600, now))
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), 0.0)
        self.assertTrue(cooling())


    def test_a_pause_recorded_alone_is_kept_for_an_earlier_version_as_a_worker_starts(self):
        now = time.time()
        hold = now + 86400

        def guard_starts() -> float:
            worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, lambda: now)
            return worker.cooldown_until(self.conn, ACCOUNT)

        # A usage-limit wait with its hourly try, then a pause recorded under its own key alone.
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3600, now + 600, "rejected", now)
        db.meta_set(self.conn, worker._hold_key(ACCOUNT), repr(hold))
        self.assertEqual(guard_starts(), hold)
        self.assertEqual(worker.wait_seen(self.paths, self.conn, ACCOUNT), (now + 3600, now))
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), now + 600)
        # A wait an earlier version recorded, not yet taken over, is left as it is.
        self.paths.config.write_text(json.dumps({"credits": "pause"}), encoding="utf-8")
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(now + 3600))
        with db.transaction(self.conn):
            self.conn.execute("DELETE FROM meta WHERE key = ?", (worker._probe_key(ACCOUNT),))
        self.assertEqual(guard_starts(), now + 3600)
        self.assertTrue(worker._legacy_wait(self.conn, ACCOUNT, now))


class KeeperTests(WorkerCase):
    """The keeper: a worker that holds its account while the store refuses a credits pause, a
    usage-limit wait or a try's usage refusal, until the store takes it or it is over."""

    def weekly(self) -> RateLimits:
        self.reset = time.time() + 3 * 86400
        return RateLimits("rejected", "seven_day", self.reset, "allowed", (self.reset,),
                          (self.reset,), False, ())

    def stopping(self, patcher: Any) -> Any:
        """Start `patcher`, stopped at the latest when the test ends."""
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_a_wait_the_store_refuses_holds_the_account_until_it_is_recorded(self):
        self.enqueue("job-1")
        self.enqueue("job-2", created=20.0, session_id="other-session")
        refused = mock.patch.object(worker, "_set_usage_wait",
                                    side_effect=sqlite3.OperationalError("full"))
        seen = []  # type: List[bool]
        rounds = []  # type: List[float]

        def sleep(seconds: float) -> None:
            rounds.append(seconds)
            self.assertLess(len(rounds), 20)  # never an endless hold
            if seconds < worker.KEEP_PAUSE_S or seen:
                return  # the guard's own quick retries come first
            seen.append(worker.acquire_slot(self.paths, ACCOUNT, 1) is None)  # still held
            # A run the person asks for cannot end a wait the store never recorded.
            shown = worker.wait_seen(self.paths, self.conn, ACCOUNT)
            seen.append(worker.end_wait(self.paths, self.conn, ACCOUNT, *shown))
            refused.stop()

        self.stopping(refused)
        start = time.time()
        runner = ScriptedRunner([UsageLimitError(retry_after=7200.0)])
        worker.run_worker(self.paths, self.sealed, ACCOUNT, runner=runner, sleep=sleep)
        self.assertEqual(seen, [True, False])
        self.assertEqual(len(runner.calls), 1)
        self.assertGreaterEqual(worker.cooldown_until(self.conn, ACCOUNT), start + 7200)
        freed = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert freed is not None
        freed.release()

    def test_a_keeper_never_makes_a_database_where_no_store_is_shown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.paths.db) + suffix)
            if path.exists():
                path.unlink()
        self.paths.marker.unlink()
        self.paths.marker.mkdir()  # not a regular file: no store
        clock = [time.time()]
        self.assertFalse(self.keep(lambda s: clock.__setitem__(0, clock[0] + s), lambda: clock[0]))
        self.assertFalse(os.path.lexists(str(self.paths.db)))

    def test_a_run_ends_only_the_refusal_it_saw_even_with_the_same_reset(self):
        now = time.time()
        until = now + 7 * 86400  # a weekly reset two refusals both report
        worker._set_usage_wait(self.conn, ACCOUNT, until, now + 600, "rejected", now - 60)
        seen = worker.wait_seen(self.paths, self.conn, ACCOUNT)
        worker._set_usage_wait(self.conn, ACCOUNT, until, now + 600, "rejected", now)  # refused again
        self.assertFalse(worker.end_wait(self.paths, self.conn, ACCOUNT, *seen))
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), until)
        self.assertTrue(worker.end_wait(self.paths, self.conn, ACCOUNT,
                                        *worker.wait_seen(self.paths, self.conn, ACCOUNT)))
        self.assertEqual(worker.wait_until(self.paths, self.conn, ACCOUNT), 0.0)

    def test_a_commit_that_sets_or_extends_a_credits_pause_reaches_the_disk(self):
        levels = []  # type: List[int]
        real = db.meta_set

        def recording(conn: sqlite3.Connection, key: str, value: str) -> None:
            if key == worker._hold_key(ACCOUNT):
                levels.append(conn.execute("PRAGMA synchronous").fetchone()[0])
            real(conn, key, value)
        limits, now = self.weekly(), time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 7200, now - 1, "rejected", now - 60)
        with mock.patch.object(db, "meta_set", recording):
            worker.record_limits(self.conn, ACCOUNT, limits, now, hold=self.reset, billed=self.reset)
            worker._end_wait(self.paths, self.conn, ACCOUNT, now + 7200, now,
                             also=lambda: worker.record_limits(self.conn, ACCOUNT, limits, now,
                                                               self.reset + 60, self.reset + 60))
        self.assertEqual(levels, [2, 2])  # FULL
        self.assertEqual(self.conn.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_a_try_that_cannot_be_reserved_waits_for_the_next_try(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed", now - 60)
        self.enqueue()
        runner = ScriptedRunner([SCREEN_EMPTY])
        with mock.patch.object(worker, "_reserve_try", return_value=False):
            self.work(runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertGreaterEqual(self.pending()[0]["not_before"], now + worker.PROBE_S)

    def test_a_try_that_cannot_be_reserved_waits_no_later_than_the_reset(self):
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 120, now - 1, "rejected", now - 60)
        self.enqueue()
        with mock.patch.object(worker, "_reserve_try", return_value=False):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertLessEqual(self.pending()[0]["not_before"], now + 120)

    def keep(self, sleep: Callable[[float], None], clock: Callable[[], float] = time.time) -> bool:
        """The keeper over a pause of `self.reset` the store refused, holding the account's
        lock."""
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert slot is not None
        slot.slot_lock.release()
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, clock)
        guard.unsaved = (self.weekly(), clock(), self.reset, self.reset)
        return worker._keep_hold(self.paths, ACCOUNT, slot.account_lock, guard, clock, sleep)

    def account_free(self) -> bool:
        other = worker.acquire_slot(self.paths, ACCOUNT, 1)
        if other is None:
            return False
        other.release()
        return True

    def test_a_keeper_never_sleeps_past_the_moment_its_marks_are_let_go(self):
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert slot is not None
        slot.slot_lock.release()
        clock = [time.time()]
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, lambda: clock[0])
        guard.hold_mark("job-1", "UsageLimitError", clock[0] - worker.MAX_DELAY_S + 10)
        slept = []  # type: List[float]

        def sleep(seconds: float) -> None:
            slept.append(seconds)
            clock[0] += seconds

        with mock.patch.object(worker, "_durable", side_effect=sqlite3.OperationalError("full")):
            self.assertTrue(worker._keep_hold(self.paths, ACCOUNT, slot.account_lock, guard,
                                              lambda: clock[0], sleep))
        self.assertLess(sum(slept), 11)  # let go at the marks' bound, not a pause later
        self.assertTrue(self.account_free())

    def test_a_keeper_is_not_stopped_by_a_purge_marker_past_its_age(self):
        from claudalyst.paths import PURGE_STALE_S
        self.paths.purging.write_text("purging\n", encoding="utf-8")
        old = time.time() - PURGE_STALE_S - 60
        os.utime(str(self.paths.purging), (old, old))
        clock = [time.time()]
        self.assertTrue(self.keep(lambda s: clock.__setitem__(0, clock[0] + s), lambda: clock[0]))
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)

    def test_a_keeper_never_writes_into_a_store_made_after_the_one_that_refused_it(self):
        replaced = []  # type: List[bool]

        def sleep(seconds: float) -> None:
            if replaced:
                return
            replaced.append(True)
            # A purge removes the database and stops before `locks`; a session makes it again.
            self.conn.close()
            for suffix in ("-wal", "-shm", "-journal", ""):
                path = Path(str(self.paths.db) + suffix)
                if path.exists():
                    path.unlink()
            with closing(db.connect(self.paths.db)) as fresh:
                db.migrate(fresh)

        self.assertFalse(self.keep(sleep))
        self.assertEqual(replaced, [True])
        with closing(db.connect(self.paths.db)) as fresh:
            self.assertEqual(worker.credits_hold_until(fresh, ACCOUNT), 0.0)
        self.assertTrue(self.account_free())

    def test_a_keeper_whose_store_id_was_refused_at_start_still_stops_at_a_new_store(self):
        real = worker_guard._store_id
        refused = []  # type: List[bool]

        def busy_once(conn: sqlite3.Connection, create: bool = False) -> Any:
            if create and not refused:
                refused.append(True)
                return None  # the store was busy as the worker started
            return real(conn, create)

        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        assert slot is not None
        slot.slot_lock.release()
        with mock.patch.object(worker_guard, "_store_id", busy_once):
            guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, time.time)
            guard.gate()  # the next model call
        guard.unsaved = (self.weekly(), time.time(), self.reset, self.reset)
        replaced = []  # type: List[bool]

        def sleep(seconds: float) -> None:
            if replaced:
                return
            replaced.append(True)
            # A purge removes the database and stops before `locks`; a session makes it again.
            self.conn.close()
            for suffix in ("-wal", "-shm", "-journal", ""):
                path = Path(str(self.paths.db) + suffix)
                if path.exists():
                    path.unlink()
            with closing(db.connect(self.paths.db)) as fresh:
                db.migrate(fresh)

        self.assertFalse(worker._keep_hold(self.paths, ACCOUNT, slot.account_lock, guard,
                                           time.time, sleep))
        self.assertEqual((refused, replaced), ([True], [True]))
        with closing(db.connect(self.paths.db)) as fresh:
            self.assertEqual(worker.credits_hold_until(fresh, ACCOUNT), 0.0)

    def test_a_keeper_holds_the_account_whatever_the_credits_setting(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        failing = mock.patch.object(worker, "record_limits",
                                    side_effect=sqlite3.OperationalError("full"))
        held = []  # type: List[bool]

        def sleep(seconds: float) -> None:
            held.append(not self.account_free())
            if len(held) == 2:
                failing.stop()

        self.stopping(failing)
        self.assertTrue(self.keep(sleep))
        self.assertEqual(held, [True, True])
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)

    def refused_wait(self, now: float, refusal: UsageLimitError,
                     clock: Callable[[], float]) -> worker._UsageGuard:
        """A guard holding the wait `refusal` sets, the store refusing to record it."""
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, clock)
        guard.gate()
        with mock.patch.object(worker, "_set_usage_wait",
                               side_effect=sqlite3.OperationalError("full")):
            worker.handle_failure(self.paths, self.claim(), refusal, now, self.conn, guard)
        return guard

    def test_a_job_left_at_a_refused_wait_s_reset_is_due_behind_it_once_recorded(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.enqueue()
        now = time.time()
        guard = self.refused_wait(now, UsageLimitError(retry_after=3 * 86400.0,
                                                       overage_status="allowed"), lambda: now)
        self.assertGreater(self.pending()[0]["not_before"], now + worker.PROBE_S)
        guard.record(self.conn)
        self.assertEqual([job["not_before"] for job in self.pending()], [now])
        self.assertEqual(worker.usage_wait(self.paths, self.conn, Config(), ACCOUNT),
                         now + worker.PROBE_S)  # the hourly try, not the reset

    def test_a_job_left_at_a_refused_wait_s_reset_is_due_behind_it_though_a_try_fails(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.enqueue()
        now = time.time()
        claim = self.claim()
        self.enqueue(not_before=now + 600)  # a copy under its id: the requeue takes a new one
        guard = worker._UsageGuard(self.paths, self.conn, Config(), ACCOUNT, lambda: now,
                                   lambda s: None)
        guard.gate()
        with mock.patch.object(worker, "_set_usage_wait",
                               side_effect=sqlite3.OperationalError("full")):
            worker.handle_failure(self.paths, claim, UsageLimitError(
                retry_after=3 * 86400.0, overage_status="allowed"), now, self.conn, guard)
        retry_now = jobs.retry_now
        failed = []  # type: List[str]

        def once(paths: Any, job_id: str, at: float) -> bool:
            if not failed:
                failed.append(job_id)
                raise OSError("busy")
            return retry_now(paths, job_id, at)
        with mock.patch.object(jobs, "retry_now", once):
            self.assertTrue(guard.flush())
        self.assertEqual(failed, [claim.job.id])
        self.assertNotEqual(claim.job.id, "job-1")
        self.assertEqual(sorted((j["id"] == "job-1", j["not_before"]) for j in self.pending()),
                         [(False, now), (True, now + 600)])

    def test_a_refused_wait_whose_reset_passed_still_ends_the_older_one_it_answers(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.enqueue()
        now = time.time()
        clock = [now]
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3 * 86400, now - 1, "allowed", now - 60)
        guard = self.refused_wait(now, UsageLimitError(retry_after=900.0, overage_status="allowed"),
                                  lambda: clock[0])  # the weekly wait's hourly try
        clock[0] = now + 960  # the store refused past the new reset
        self.assertTrue(guard.unrecorded(clock[0]))
        guard.record(self.conn)
        self.assertLessEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT),
                             clock[0])

    def test_a_paid_pause_recorded_only_as_the_worker_stops_counts_as_the_usage_limit(self):
        self.enqueue("job-1")
        self.enqueue("job-2", created=20.0, session_id="other-session",
                     not_before=time.time() + 600)
        real = worker.record_limits
        failed = []  # type: List[bool]

        def record_limits(*args: Any, **kwargs: Any) -> None:
            if not failed:
                failed.append(True)
                raise sqlite3.OperationalError("locked")  # the report's first write only
            real(*args, **kwargs)
        runner = ScriptedRunner([SCREEN_EMPTY])
        setattr(runner, "limits", self.weekly())  # billed to credits
        with mock.patch.object(worker, "record_limits", record_limits):
            worker._run_worker(self.paths, self.sealed, ACCOUNT, runner, time.time, None,
                               sleep=lambda s: None)
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), self.reset)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")

if __name__ == "__main__":
    unittest.main()
