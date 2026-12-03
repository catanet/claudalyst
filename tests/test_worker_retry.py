"""Tests for the worker's retry policy: backoff, usage-limit waits and dropped jobs."""

import errno
import io
import json
import os
import sqlite3
import sys
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from typing import Any, List, Optional, cast
from unittest import mock

from claudalyst import cli, db, jobs, pipeline, spawn, transcript, worker
from claudalyst.config import Config
from claudalyst.locks import Lock
from claudalyst.runner import (MalformedOutput, RateLimits, RunnerError, TransientError,
                               UsageLimitError, Window, rate_limits)
from tests import ROOT
from tests.helpers import ScriptedRunner
from tests.worker_support import ACCOUNT, SCREEN_EMPTY, WorkerCase


class RetryPolicyTests(WorkerCase):
    def test_unreadable_segment_exclusions_defer_before_the_model_call(self):
        job_id = self.enqueue(attempts=worker.MAX_RETRIES)
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.paths.config.write_bytes(b'{"exclude_globs":')
        self.work(env, cfg=Config())
        self.assertFalse(self.stub_calls(log))
        [job] = self.pending()
        self.assertEqual((job["id"], job["attempts"]), (job_id, worker.MAX_RETRIES))
        self.assertIsNone(self.run_row(job_id))

        self.paths.config.unlink()  # a missing settings file uses the defaults
        self.work(env, clock=self.later(2 * worker.HOUR_S))
        self.assertTrue(self.stub_calls(log))
        self.assertEqual(self.run_row(job_id)["outcome"], "done")

    def test_a_failing_shrink_report_records_no_run_when_retried_or_dropped(self):
        gone = str(self.env.home / "gone.jsonl")  # its transcript is missing: the try fails
        self.enqueue("shrink-retry", start_offset=self.size, end_offset=1, transcript_path=gone)
        self.enqueue("shrink-drop", start_offset=self.size, end_offset=1, transcript_path=gone,
                     session_id="other", attempts=worker.MAX_RETRIES)
        self.work()
        self.assertEqual([j["id"] for j in self.pending()], ["shrink-retry"])
        self.assertEqual(self.conn.execute("SELECT job_id FROM runs").fetchall(), [])

    def test_a_job_under_the_id_of_a_legacy_shrink_run_is_recovered_and_runs(self):
        job_id = self.enqueue()
        moot = json.dumps({"kind": "segment", "applied": 0, "nothing": 0,
                           "skipped": {"no-new-data": 1}})  # as 0.2.0 writes for a shrink report
        db.run_closed(self.conn, job_id, ACCOUNT, self.repo.id, 1.0, "done", None, 2.0, moot)
        self.claim(now=1.0)  # its worker stopped before its run began, long ago
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.work(env)
        self.assertEqual(self.pending(), [])
        self.assertTrue(self.stub_calls(log))
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)

    def test_fill_run_keeps_its_kind_while_running_and_after_failure(self):
        self.enqueue(kind="polish")
        job = self.claim().job
        self.assertTrue(worker.start_run(self.conn, job, job.account, 1, time.time()))
        running = self.run_row(job.id)
        worker._finish_run(self.conn, job.id, "retry", "RunnerError", time.time())
        for row in (running, self.run_row(job.id)):
            self.assertEqual(json.loads(row["summary"] or "{}").get("kind"), job.kind)

    def test_success_finishes_job(self):
        self.enqueue()
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.assertEqual(self.work(env), 0)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.running(), [])
        self.assertTrue(self.stub_calls(log))
        self.assertEqual(self.run_row("job-1")["outcome"], "done")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)

    def test_a_finished_job_records_its_segment_summary(self):
        self.enqueue()
        results = [pipeline.SegmentResult("applied"), pipeline.SegmentResult("skipped", "empty")]
        with mock.patch.object(pipeline, "process_job", return_value=results):
            self.work(runner=ScriptedRunner([]))
        self.assertEqual(json.loads(self.run_row("job-1")["summary"]),
                         {"kind": "segment", "applied": 1, "nothing": 0, "skipped": {"empty": 1}})

    def test_usage_limit_requeues_same_account_with_backoff(self):
        self.enqueue()
        env, _ = self.stub("usage-limit")
        before = time.time()
        self.work(env)
        (job,) = self.pending()
        self.assertEqual(job["account"], ACCOUNT)
        self.assertGreater(job["not_before"], before)
        self.assertLessEqual(job["not_before"], time.time() + worker.MAX_DELAY_S)
        self.assertEqual(job["attempts"], 0)
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.assertEqual(self.run_row("job-1")["outcome"], "requeued-usage")

    def test_a_wait_for_an_unfinished_record_is_scheduled_later_on_the_backoff_steps(self):
        self.enqueue()
        now = 1e12
        waits = []
        for _ in range(3):
            c = self.claim(now)
            outcome = worker.handle_failure(self.paths, c, transcript.UnfinishedRecord(), now)
            (job,) = self.pending()
            self.assertEqual((outcome, job["attempts"]), ("requeued-unfinished", 0))
            self.assertGreater(job["not_before"], now)  # never claimed again at once
            self.assertEqual(job["payload"]["wait"], "unfinished")
            waits.append(job["not_before"] - now)
            now = job["not_before"]
        self.assertEqual(waits, sorted(waits))  # each wait at least as long as the last
        self.assertGreater(waits[-1], waits[0])  # and it steps up

    def test_other_failures_retry_twice_then_drop(self):
        self.enqueue()
        env, _ = self.stub("malformed")
        self.work(env)
        self.assertEqual([j["attempts"] for j in self.pending()], [1])
        self.work(env, clock=self.later(10_000))
        self.assertEqual([j["attempts"] for j in self.pending()], [2])
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.work(env, clock=self.later(20_000))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.running(), [])
        self.assertEqual(len([r for r in self.events("job_dropped") if r["job"] == "job-1"]), 1)
        self.assertEqual(self.run_row("job-1")["outcome"], "dropped")
        # The dropped range is skipped, so later jobs of the session are not held back.
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)

    def test_slow_run_without_output_is_requeued_without_an_attempt(self):
        self.enqueue()
        env, _ = self.stub("slow")
        cfg = replace(Config(), model_timeout_s=cast(Any, 0.3))
        self.work(env, cfg=cfg)
        self.assertEqual(self.run_row("job-1")["outcome"], "requeued-transient")
        self.assertEqual([j["attempts"] for j in self.pending()], [0])

    def test_a_transient_failure_never_drops_the_range_and_ends_the_loop(self):
        self.enqueue("job-a", created=1.0, attempts=worker.MAX_RETRIES)
        self.enqueue("job-b", created=2.0)
        runner = ScriptedRunner([TransientError("down")])
        self.work(runner=runner)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(sorted((j["id"], j["attempts"]) for j in self.pending()),
                         [("job-a", worker.MAX_RETRIES), ("job-b", 0)])
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.assertEqual(self.run_row("job-a")["outcome"], "requeued-transient")
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "transient")

    def test_a_record_unfinished_past_the_scan_cap_waits_without_an_attempt_and_no_drop(self):
        cap = 256
        self.enqueue(attempts=worker.MAX_RETRIES)  # a counted failure would drop it now
        db.ledger_mark_enqueued(self.conn, self.builder.session_id, self.size)  # its capture
        with open(str(self.transcript), "ab") as handle:  # a record still being written
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        runner = ScriptedRunner([])
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
            self.work(runner=runner)
            self.assertEqual([j["attempts"] for j in self.pending()], [worker.MAX_RETRIES])
            self.assertIsNone(self.run_row("job-1"))  # the try took no place in the budget
            self.assertEqual(runner.calls, [])
            entry = db.ledger_get(self.conn, self.builder.session_id)
            self.assertEqual((entry.offset, entry.enqueued_offset), (0, self.size))
            with open(str(self.transcript), "ab") as handle:  # the record ends
                handle.write(b'"}\n')
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]), clock=self.later(10_000))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.run_row("job-1")["outcome"], "done")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)

    def test_a_record_left_unfinished_is_read_up_to_at_the_next_try_once_the_file_sits_idle(
            self):
        cap = 256
        self.enqueue()
        db.ledger_mark_enqueued(self.conn, self.builder.session_id, self.size)  # its capture
        with open(str(self.transcript), "ab") as handle:  # a writer that stopped mid-record
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
            self.work(runner=ScriptedRunner([]))  # just written: it waits
            self.assertEqual(len(self.pending()), 1)
            runner = ScriptedRunner([SCREEN_EMPTY])
            self.work(runner=runner, clock=self.later(worker.BACKOFF_S[0]))  # it never ends
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.run_row("job-1")["outcome"], "done")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)
        self.assertNotIn("pad", runner.calls[0]["prompt"])

    def test_transient_failures_count_an_attempt_after_the_bound(self):
        self.enqueue(payload={"transient": worker.MAX_TRANSIENT})
        claim = self.claim()
        self.assertEqual(
            worker.handle_failure(self.paths, claim, TransientError("x"), 1e9), "retry")
        self.assertEqual([j["attempts"] for j in self.pending()], [1])

    def test_a_usage_limit_pauses_the_whole_account_until_its_reset(self):
        self.enqueue("job-a", created=1.0)
        env, log = self.stub("usage-limit")
        self.work(env)
        self.assertEqual(len(self.stub_calls(log)), 1)
        self.enqueue("job-b", created=2.0)
        self.work(env)  # a new worker, still inside the window: no call at all
        self.assertEqual(len(self.stub_calls(log)), 1)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")
        self.work(env, clock=self.later(worker.MAX_DELAY_S + 10))
        self.assertEqual(len(self.stub_calls(log)), 2)

    def test_repo_mismatch_past_the_checkout_wait_counts_an_attempt(self):
        self.enqueue(repo_id="some-other-repo", created=time.time() - worker.CHECKOUT_WAIT_S - 60)
        runner = ScriptedRunner([])
        self.work(runner=runner)
        self.assertEqual([j["attempts"] for j in self.pending()], [1])
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.run_row("job-1")["outcome"], "retry")

    def test_unexpected_error_does_not_stop_the_worker_or_reach_the_log(self):
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0)
        marker = "zq7-secret-marker"
        runner = ScriptedRunner([RuntimeError(marker), SCREEN_EMPTY])
        self.assertEqual(self.work(runner=runner), 0)
        self.assertEqual(self.run_row("job-a")["outcome"], "retry")
        self.assertEqual(self.run_row("job-b")["outcome"], "done")
        self.assertNotIn(marker, (self.paths.logs / "claudalyst.log").read_text(encoding="utf-8"))

    def test_a_failed_model_run_logs_the_cli_codes_and_no_text(self):
        self.enqueue("job-a", created=1.0)
        failure = RunnerError("model run failed (exit 1) zq7-secret-marker")
        failure.code, failure.exit, failure.status = "error_max_turns", 1, 400
        self.assertEqual(self.work(runner=ScriptedRunner([failure])), 0)
        row = self.run_row("job-a")
        self.assertEqual((row["code"], row["exit_code"], row["api_status"]), ("error_max_turns", 1, 400))
        [finished] = self.events("job-finished")
        self.assertEqual((finished["code"], finished["exit"], finished["status"]),
                         ("error_max_turns", 1, 400))
        self.assertNotIn("zq7-secret-marker",
                         (self.paths.logs / "claudalyst.log").read_text(encoding="utf-8"))

    def test_lost_claim_is_logged_and_the_loop_continues(self):
        self.enqueue("job-a", created=1.0, repo_id="some-other-repo")
        self.enqueue("job-b", created=2.0)
        runner = ScriptedRunner([SCREEN_EMPTY])
        with mock.patch.object(jobs, "requeue", return_value=False):
            self.work(runner=runner)
        self.assertTrue([r for r in self.events("job-lost") if r["job"] == "job-a"])
        self.assertEqual(self.run_row("job-b")["outcome"], "done")

    def test_usage_limit_without_a_reset_time_steps_through_the_backoff(self):
        self.enqueue()
        delays = []
        for _ in range(2):
            claim = jobs.claim(self.paths, ACCOUNT, 1e12)
            assert claim is not None
            start = time.time()
            self.assertEqual(worker.handle_failure(self.paths, claim, UsageLimitError(), start),
                             "requeued-usage")
            (job,) = self.pending()
            delays.append(job["not_before"] - start)
        self.assertGreater(delays[0], 0)
        self.assertLessEqual(delays[0], worker.BACKOFF_S[-1])
        self.assertGreater(delays[1], delays[0])

    def test_a_usage_limit_ends_the_loop(self):
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0)
        env, log = self.stub("usage-limit")
        self.work(env)
        self.assertEqual(len(self.stub_calls(log)), 1)
        self.assertEqual(len(self.pending()), 2)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")

    def test_a_worker_stopped_at_the_usage_limit_starts_nothing_and_ends(self):
        # This copy is installed for the account: the queued work waits for the next session
        # hook's worker, and nothing is started for it meanwhile.
        plugins = self.env.home / ".claude" / "plugins"
        plugins.mkdir(parents=True)
        (plugins / "installed_plugins.json").write_text(json.dumps(
            {"plugins": {"claudalyst@local": [{"installPath": str(ROOT)}]}}), encoding="utf-8")
        self.enqueue()
        env, _ = self.stub("usage-limit")
        real, started = spawn.spawn_detached, mock.Mock(return_value=1)
        with ExitStack() as stack:
            for module in list(sys.modules.values()):
                if getattr(module, "spawn_detached", None) is real:
                    stack.enter_context(mock.patch.object(module, "spawn_detached", started))
            self.assertEqual(cli.main(["worker", "--account", ACCOUNT], env, io.StringIO()), 0)
        started.assert_not_called()
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")
        self.assertEqual(len(self.pending()), 1)

    def test_unusable_reset_times_fall_back_to_the_backoff(self):
        for value in (-5.0, float("nan")):
            self.enqueue("job-%d" % int(abs(value) if value == value else 0))
            claim = self.claim()
            start = time.time()
            worker.handle_failure(self.paths, claim, UsageLimitError(retry_after=value), start)
            job = self.pending()[-1]
            self.assertGreater(job["not_before"], start)
            self.assertLessEqual(job["not_before"], start + worker.BACKOFF_S[-1] + 1)
            for p in self.paths.jobs_pending.glob("*.json"):
                p.unlink()

    def test_a_live_job_refreshes_its_claim_before_each_model_call(self):
        self.enqueue()
        claim = self.claim()
        os.utime(str(claim.path), (1.0, 1.0))  # looks long idle
        guarded = worker._GuardedRunner(ScriptedRunner([SCREEN_EMPTY]),
                                        mock.Mock(refresh=lambda: True)).bound_to(claim)
        guarded.run("p", model="m", effort="e", schema={}, timeout=1.0)
        self.assertGreater(os.stat(str(claim.path)).st_mtime, time.time() - 600)

    def test_a_claim_that_vanished_stops_the_job_before_the_model_call(self):
        self.enqueue()
        runner = ScriptedRunner([SCREEN_EMPTY])
        claim = self.claim()
        guarded = worker._GuardedRunner(runner, mock.Mock(refresh=lambda: True)).bound_to(claim)
        claim.path.unlink()
        with self.assertRaises(worker.LockLost):
            guarded.run("p", model="m", effort="e", schema={}, timeout=1.0)
        self.assertEqual(runner.calls, [])

    def test_a_lost_lock_during_a_job_requeues_without_an_attempt(self):
        self.enqueue()
        runner = ScriptedRunner([])
        with mock.patch.object(worker.Slot, "refresh", side_effect=[True, False]):
            self.work(runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertEqual([j["attempts"] for j in self.pending()], [0])
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "lock-lost")

    def test_reported_reset_time_is_clamped(self):
        self.enqueue()
        claim = jobs.claim(self.paths, ACCOUNT, 1e9)
        assert claim is not None
        start = time.time()
        worker.handle_failure(self.paths, claim, UsageLimitError(retry_after=1e12), start)
        (job,) = self.pending()
        self.assertLessEqual(job["not_before"], start + worker.MAX_DELAY_S)

    def test_a_reset_days_away_holds_the_account_until_then(self):
        self.enqueue()
        claim = jobs.claim(self.paths, ACCOUNT, 1e9)
        assert claim is not None
        start, days = time.time(), 3 * 86400.0  # a weekly limit that resets in three days
        worker.handle_failure(self.paths, claim, UsageLimitError(retry_after=days), start, self.conn)
        wait = worker.account_wait(self.paths, self.conn, Config(), ACCOUNT)
        self.assertGreater(wait, start + days - 60)
        self.assertLess(wait, start + days + 1)
        # The job stays due behind the account's wait, so ending the wait frees it.
        self.assertEqual([j["not_before"] for j in self.pending()], [start])

    def test_a_limit_wait_lasts_an_hour_when_a_try_cannot_bill_unwanted_credits(self):
        for setting, overage, probes in (("use", "allowed", True), ("pause", "allowed", False),
                                         ("pause", "rejected", True), ("pause", None, False),
                                         ("pause", "renamed", False)):
            with self.subTest(setting=setting, overage=overage):
                self.assertEqual(worker._may_probe(setting, overage), probes)
        self.enqueue()
        now, days = time.time(), 3 * 86400.0
        refused = UsageLimitError(retry_after=days, overage_status="allowed")
        worker.handle_failure(self.paths, self.claim(), refused, now, self.conn)
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), now + days)
        # The refusing call's own word decides, under the setting of the moment.
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.assertEqual(worker.account_wait(self.paths, self.conn, Config(), ACCOUNT), now + worker.PROBE_S)

    def test_a_wait_the_store_cannot_record_stays_on_the_job(self):
        # Even with credits in use, the hourly try is kept only when the refusing call ruled out
        # extra usage: the setting may change before the try.
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        days = 3 * 86400.0
        for status, wait in (("allowed", days), ("rejected", worker.PROBE_S)):
            with self.subTest(status=status):
                self.enqueue("job-" + status)
                now = time.time()
                refused = UsageLimitError(retry_after=days, overage_status=status)
                claim = jobs.claim(self.paths, ACCOUNT, now)
                assert claim is not None and claim.job.id == "job-" + status
                with mock.patch.object(worker, "_set_usage_wait",
                                       side_effect=sqlite3.OperationalError("locked")):
                    outcome = worker.handle_failure(self.paths, claim, refused, now, self.conn)
                self.assertEqual(outcome, "requeued-usage")
                self.assertEqual([j["not_before"] for j in self.pending() if j["id"] == "job-" + status],
                                 [now + wait])
        self.assertEqual(self.events("usage-record-error")[-1]["reason"], "OperationalError")

    def test_a_job_whose_requeue_failed_at_the_usage_limit_comes_back_without_an_attempt(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        with mock.patch.object(jobs, "_publish", side_effect=OSError("full")), \
                mock.patch.object(worker, "_finish_run", side_effect=sqlite3.OperationalError("locked")):
            self.work(runner=ScriptedRunner([UsageLimitError(retry_after=7200.0)]))
        self.reclaim_and_expect_no_attempt()

    def test_a_refusal_the_store_would_not_mark_is_written_before_the_account_goes(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        refused = mock.patch.object(worker, "_set_usage_wait",
                                    side_effect=sqlite3.OperationalError("full"))
        marked = []  # type: List[Any]

        def sleep(seconds: float) -> None:
            self.assertLess(len(marked), 20)  # never an endless hold
            if seconds >= worker.KEEP_PAUSE_S and not marked:
                marked.append(self.run_row("job-1")["reason"])  # held by the keeper meanwhile
                refused.stop()

        self.addCleanup(refused.stop)
        refused.start()
        with mock.patch.object(jobs, "_publish", side_effect=OSError("full")), \
                mock.patch.object(worker, "_finish_run",
                                  side_effect=sqlite3.OperationalError("locked")):
            worker.run_worker(self.paths, self.sealed, ACCOUNT, sleep=sleep, runner=ScriptedRunner(
                [UsageLimitError(retry_after=7200.0)]))
        self.assertEqual(marked, [None])
        self.assertEqual(self.run_row("job-1")["reason"], "UsageLimitError")
        self.reclaim_and_expect_no_attempt()

    def test_a_refusal_the_store_never_marks_holds_the_account_for_a_bounded_time(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        start = time.time()
        now = [start]

        def sleep(seconds: float) -> None:
            self.assertLess(now[0] - start, 10 * 3600)  # never an endless hold
            now[0] += seconds

        with mock.patch.object(worker, "MAX_DELAY_S", 3600), \
                mock.patch.object(worker, "_set_usage_wait",
                                  side_effect=sqlite3.OperationalError("full")), \
                mock.patch.object(worker, "_durable",  # nor later the wait and the mark
                                  side_effect=sqlite3.OperationalError("full")), \
                mock.patch.object(jobs, "_publish", side_effect=OSError("full")), \
                mock.patch.object(worker, "_finish_run",
                                  side_effect=sqlite3.OperationalError("locked")):
            worker.run_worker(self.paths, self.sealed, ACCOUNT, clock=lambda: now[0], sleep=sleep,
                              runner=ScriptedRunner([UsageLimitError(retry_after=60.0)]))
        self.assertGreaterEqual(now[0] - start, 3600)  # held while the mark was outstanding
        taken = worker.acquire_slot(self.paths, ACCOUNT, 1)  # then the account was let go
        assert taken is not None
        taken.slot_lock.release()
        taken.account_lock.release()

    def test_another_account_never_charges_a_job_while_its_account_is_held(self):
        # With OS locks a live holder is told, so its job is recovered free; without them (no
        # `fcntl`, or a filesystem without `flock`) the lock is judged by its file alone, and
        # recovery in another account's worker charges the attempt as usual.
        try:
            import fcntl
        except ImportError:
            fcntl = None
        supported = fcntl is not None
        if fcntl is not None:  # the filesystem the locks are on may not support `flock` either
            self.paths.locks.mkdir(parents=True, exist_ok=True)
            probe = self.paths.locks / "probe"
            fd = os.open(str(probe), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", None)):
                    raise
                supported = False
            finally:
                os.close(fd)
                probe.unlink()
        unsupported = OSError(errno.EOPNOTSUPP, "flock")
        for os_locks in ((True, False) if supported else (False,)):
            with self.subTest(os_locks=os_locks), ExitStack() as stack:
                if fcntl is not None and not os_locks:
                    stack.enter_context(mock.patch.object(fcntl, "flock",
                                                          side_effect=unsupported))
                for path in self.paths.jobs_pending.glob("*.json"):
                    path.unlink()
                self.enqueue()
                held = worker.acquire_slot(self.paths, ACCOUNT, 1)  # as a keeper holds it
                assert held is not None
                held.slot_lock.release()

                def stale_attempts() -> int:
                    claimed = self.claim()
                    os.utime(str(claimed.path), (time.time() - 7200, time.time() - 7200))
                    jobs.reclaim_stale(self.paths, time.time(), 1800, worker.MAX_RETRIES,
                                       is_free=lambda job: worker._free_on_recovery(
                                           self.paths, self.conn, "other-account", job))
                    return self.pending()[0]["attempts"]

                self.assertEqual(stale_attempts(), 0 if os_locks else 1)
                held.account_lock.release()
                self.assertEqual(stale_attempts(), 1 if os_locks else 2)

    def test_a_mark_the_keeper_records_as_it_lets_go_spares_the_job_an_attempt(self):
        self.enqueue()
        held = worker.acquire_slot(self.paths, ACCOUNT, 1)  # as a keeper holds it
        assert held is not None
        held.slot_lock.release()
        claimed = self.claim()
        self.assertTrue(worker.start_run(self.conn, claimed.job, ACCOUNT, 10, time.time()))
        os.utime(str(claimed.path), (time.time() - 7200, time.time() - 7200))
        probe = Lock._os_live
        let_go = []  # type: List[bool]

        def keeper_lets_go(lock: Lock) -> Optional[bool]:
            if not let_go:  # the keeper records the job's refusal, then lets the account go
                let_go.append(True)
                with db.transaction(self.conn):
                    self.conn.execute("UPDATE runs SET reason = 'UsageLimitError' "
                                      "WHERE job_id = ?", (claimed.job.id,))
                held.account_lock.release()
            return probe(lock)

        with mock.patch.object(Lock, "_os_live", keeper_lets_go):
            jobs.reclaim_stale(self.paths, time.time(), 1800, worker.MAX_RETRIES,
                               is_free=lambda job: worker._free_on_recovery(
                                   self.paths, self.conn, "other-account", job))
        self.assertEqual(let_go, [True])
        self.assertEqual(self.pending()[0]["attempts"], 0)

    def reclaim_and_expect_no_attempt(self) -> None:
        left = list(self.paths.jobs_running.glob("*.moving"))
        self.assertEqual(len(left), 1)
        os.utime(str(left[0]), (time.time() - 7200, time.time() - 7200))
        jobs.reclaim_stale(self.paths, time.time(), 1800, worker.MAX_RETRIES,
                           is_free=lambda job: worker._refused_last(self.conn, job))
        self.assertEqual([(j["id"], j["attempts"]) for j in self.pending()],
                         [("job-1", worker.MAX_RETRIES)])

    def test_a_run_that_cannot_be_closed_leaves_the_requeued_job_alone(self):
        self.enqueue()
        with mock.patch.object(worker, "_finish_run", side_effect=sqlite3.OperationalError("locked")):
            self.work(runner=ScriptedRunner([UsageLimitError(retry_after=7200.0)]))
        self.assertEqual([j["id"] for j in self.pending()], ["job-1"])
        self.assertEqual(self.events("run-record-error")[-1]["job"], "job-1")

    def test_a_wait_an_earlier_version_recorded_gets_the_hourly_try(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        until = time.time() + 20 * 3600
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(until))  # no hourly-try record
        self.enqueue(not_before=until)
        runner = ScriptedRunner([SCREEN_EMPTY])
        self.work(runner=runner)
        self.assertEqual(len(runner.calls), 1)

    def test_a_wait_an_earlier_version_set_after_this_one_is_taken_up_as_its_own(self):
        now = time.time()
        worker._set_usage_wait(self.conn, ACCOUNT, now + 3600, now + 600, "rejected", now - 60)
        until = now + 20 * 3600  # set by the earlier version, run again: no hourly-try record
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(until))
        self.enqueue(not_before=until)
        self.assertEqual(worker._probe(self.conn, ACCOUNT), (0.0, None, 0.0))
        self.assertTrue(worker._adopt_legacy_wait(self.paths, self.conn, ACCOUNT, now))
        self.assertLessEqual(self.pending()[0]["not_before"], time.time())
        self.assertEqual(worker._probe(self.conn, ACCOUNT)[0], now)

    def test_a_legacy_job_that_cannot_be_rewritten_leaves_the_wait_to_adopt_again(self):
        until = time.time() + 20 * 3600
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(until))  # no hourly-try record
        self.enqueue(not_before=until)
        with mock.patch.object(jobs, "_move_to_pending", side_effect=OSError("disk full")):
            worker.run_worker(self.paths, self.sealed, ACCOUNT)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")
        self.assertIsNone(db.meta_get(self.conn, worker._probe_key(ACCOUNT)))

    def test_a_legacy_adoption_the_store_will_not_record_leaves_the_wait_to_adopt_again(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        until = time.time() + 20 * 3600
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(until))  # no hourly-try record
        self.enqueue(not_before=until)
        meta_set = db.meta_set

        def locked(conn, key, value):
            if key == worker._probe_key(ACCOUNT):
                raise sqlite3.OperationalError("database is locked")
            meta_set(conn, key, value)

        with mock.patch.object(db, "meta_set", side_effect=locked):
            worker.run_worker(self.paths, self.sealed, ACCOUNT)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "usage-limit")
        self.assertIsNone(db.meta_get(self.conn, worker._probe_key(ACCOUNT)))

    def test_a_legacy_wait_cut_short_or_ended_by_hand_still_frees_its_jobs(self):
        until = time.time() + 20 * 3600
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(until))
        self.enqueue(not_before=until)
        with mock.patch.object(jobs, "retry_now", return_value=False):
            worker._adopt_legacy_wait(self.paths, self.conn, ACCOUNT, time.time())
        self.assertIsNone(db.meta_get(self.conn, worker._probe_key(ACCOUNT)))  # taken up again
        # A run cannot end it while a job of the account cannot be read: it might be one.
        with mock.patch.object(jobs, "queue_scan", return_value=([], False)):
            self.assertFalse(worker.end_wait(self.paths, self.conn, ACCOUNT, until))
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), until)
        # Run ends the wait: the job it held is due first.
        self.assertTrue(worker.end_wait(self.paths, self.conn, ACCOUNT, until))
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), 0.0)
        self.assertLessEqual(self.pending()[0]["not_before"], time.time())

    def test_a_worker_never_makes_a_store_in_a_folder_a_purge_left(self):
        for entry in (self.paths.marker, self.paths.db):
            entry.unlink()
        self.assertEqual(worker.run_worker(self.paths, self.sealed, ACCOUNT), 0)
        self.assertFalse(self.paths.db.exists())
        self.assertNotIn("gone", [e.get("reason") for e in self.events("worker-finished")])

    def test_a_worker_never_makes_a_store_a_purge_removed(self):
        import shutil
        shutil.rmtree(str(self.paths.root))
        self.assertEqual(cli.main(["worker", "--account", ACCOUNT], self.sealed, io.StringIO()), 0)
        self.assertEqual(worker.run_worker(self.paths, self.sealed, ACCOUNT), 0)
        self.assertFalse(self.paths.root.exists())

    def test_a_real_refusal_waits_an_hour_at_most_when_credits_are_in_use(self):
        self.paths.config.write_text(json.dumps({"credits": "use"}), encoding="utf-8")
        self.enqueue()
        start = time.time()
        self.work(runner=ScriptedRunner([UsageLimitError(retry_after=3 * 86400.0)]))
        wait = worker.account_wait(self.paths, self.conn, Config(), ACCOUNT)
        self.assertLessEqual(wait, time.time() + worker.PROBE_S)
        self.assertGreaterEqual(wait, start + worker.PROBE_S)

    def test_ending_a_wait_keeps_one_a_worker_set_since(self):
        db.meta_set(self.conn, worker._cooldown_key(ACCOUNT), repr(5000.0))
        self.assertFalse(worker.end_wait(self.paths, self.conn, ACCOUNT, 4000.0))
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), 5000.0)
        self.assertTrue(worker.end_wait(self.paths, self.conn, ACCOUNT, 5000.0))
        self.assertEqual(worker.cooldown_until(self.conn, ACCOUNT), 0.0)

    def test_a_late_report_never_replaces_a_newer_one_and_keeps_its_pause(self):
        now = time.time()
        newer = RateLimits("allowed", "five_hour", None, "allowed", (), (), True,
                           (Window("five_hour", 0.2, now + 100),))
        worker.record_limits(self.conn, ACCOUNT, newer, now)
        older = RateLimits("rejected", "seven_day", now + 500, "allowed", (now + 500,), (), True,
                           (Window("five_hour", 0.9, now + 100),))
        worker.record_limits(self.conn, ACCOUNT, older, now - 60, hold=now + 500, billed=now + 500)
        usage = worker.plan_usage(self.conn, ACCOUNT)
        assert usage is not None
        self.assertEqual((usage["status"], usage["windows"]["five_hour"][0]), ("allowed", 0.2))
        self.assertEqual((usage["billed_until"], usage["overage"]), (now + 500, True))
        self.assertEqual(worker.credits_hold_until(self.conn, ACCOUNT), now + 500)

    def test_plan_usage_keeps_a_window_left_out_until_it_resets(self):
        now = time.time()

        def limits(*windows: Window) -> RateLimits:
            return RateLimits("allowed", None, None, None, (), (), False, windows)

        worker.record_limits(self.conn, ACCOUNT, limits(Window("five_hour", 0.4, now + 100),
                                                        Window("seven_day", 0.2, now + 1000)), now)
        week = Window("seven_day", 0.3, now + 1000)
        worker.record_limits(self.conn, ACCOUNT, limits(week), now + 10)
        usage = worker.plan_usage(self.conn, ACCOUNT)
        assert usage is not None
        self.assertEqual(usage["windows"], {"five_hour": [0.4, now + 100], "seven_day": [0.3, now + 1000]})
        usage = worker.plan_usage(self.conn, ACCOUNT, now + 150)  # read after the five hours reset
        assert usage is not None
        self.assertEqual(list(usage["windows"]), ["seven_day"])
        worker.record_limits(self.conn, ACCOUNT, limits(week), now + 200)
        usage = worker.plan_usage(self.conn, ACCOUNT)
        assert usage is not None
        self.assertEqual(list(usage["windows"]), ["seven_day"])

    def test_plan_usage_keeps_a_window_s_share_only_for_a_report_of_its_own_reset(self):
        now = time.time()

        def record(used: Any, reset: float, at: float) -> Any:
            window = Window("five_hour", used, reset)
            worker.record_limits(self.conn, ACCOUNT, RateLimits(
                "allowed", None, None, None, (), (), False, (window,)), at)
            return (worker.plan_usage(self.conn, ACCOUNT) or {}).get("windows")

        record(0.98, now + 100, now)
        self.assertEqual(record(None, now + 100, now + 10), {"five_hour": [0.98, now + 100]})
        self.assertEqual(record(None, now + 5000, now + 20), {"five_hour": [None, now + 5000]})

    def test_a_stored_share_never_returns_to_a_report_that_named_no_reset_of_its_own(self):
        now = time.time()
        reset = now + 3600
        worker.record_limits(self.conn, ACCOUNT, RateLimits(
            "allowed", None, None, None, (), (), False, (Window("five_hour", 0.98, reset),)), now)

        def event(window: dict) -> str:
            return json.dumps({"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed", "isUsingOverage": False,
                "unifiedWindows": {"five_hour": window}}})
        stream = "\n".join([event({"utilization": 0.23, "resetsAt": reset}), event({})])
        limits = rate_limits(stream, 0)
        assert limits is not None
        worker.record_limits(self.conn, ACCOUNT, limits, now + 10)
        usage = worker.plan_usage(self.conn, ACCOUNT)
        assert usage is not None
        self.assertNotEqual(usage["windows"]["five_hour"][0], 0.98)

    def test_damaged_plan_usage_reads_without_failing(self):
        huge = "1" + "0" * 400
        db.meta_set(self.conn, worker._usage_key(ACCOUNT),
                    '{"at": 1, "resets_at": %s, "windows": {"five_hour": [%s, 5]}}' % (huge, huge))
        usage = worker.plan_usage(self.conn, ACCOUNT)
        assert usage is not None
        self.assertEqual(usage["windows"], {"five_hour": [None, 5.0]})
        self.assertIsNone(usage["resets_at"])

    def test_failures_use_the_attempt_count_to_decide(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        claim = jobs.claim(self.paths, ACCOUNT, 1e9)
        assert claim is not None
        self.assertEqual(worker.handle_failure(self.paths, claim, MalformedOutput("x"), 1e9),
                         "dropped")
        self.assertEqual(self.pending(), [])
        self.enqueue("job-2", attempts=0)
        claim = jobs.claim(self.paths, ACCOUNT, 1e9)
        assert claim is not None
        self.assertEqual(worker.handle_failure(self.paths, claim, RunnerError("x"), 1e9),
                         "retry")


if __name__ == "__main__":
    unittest.main()
