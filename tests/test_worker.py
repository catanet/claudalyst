"""The worker: slots, the retry policy, the hourly budget and the lock discipline."""

import io
import itertools
import json
import os
import sqlite3
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, cast
from unittest import mock

from claudalyst import cli, db, deliver, items, jobs, lifetime, pipeline, transcript, worker
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from claudalyst.identity import resolve_repo
from claudalyst.paths import store_paths
from claudalyst.runner import MalformedOutput, RunnerError, TransientError, UsageLimitError
from claudalyst.skillfile import parse_skill_md
from tests.fixtures.sessions import CORRECTION, SessionBuilder, control_correction
from tests.helpers import ScriptedRunner, fake_repo, stub_env, temp_env
from tests.test_pipeline import (CONFIRM, REQUEST, SKILL_NAME, JudgeRunner, candidate,
                                 create_op, procedure, screen_answer, skill_op, write_answer)

ACCOUNT = "default"
SCREEN_EMPTY = {"candidates": [], "purpose": None}
SPAWNED = {"CLAUDALYST_WORKER": "1"}  # the mark a worker the hook starts carries


class WorkerCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.paths = self.env.paths
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.proj = fake_repo(self.env.home / "proj", remote="https://example.test/org/proj.git")
        self.repo = resolve_repo(str(self.proj))
        builder, _quote = control_correction(str(self.proj))
        self.builder = builder
        self.transcript = builder.write(self.env.home / "session.jsonl")
        self.size = transcript.complete_size(self.transcript)
        # Every worker run is sealed: PATH holds only the stub, which answers "malformed".
        self.sealed, self.sealed_log = stub_env(self.env.env, "malformed")

    # ------------------------------------------------------------ helpers

    def enqueue(self, job_id="job-1", created=10.0, **kw) -> str:
        values = dict(id=job_id, kind="segment", account=ACCOUNT, cwd=str(self.proj),
                      repo_id=self.repo.id, env_tag="os:linux",
                      session_id=self.builder.session_id,
                      transcript_path=str(self.transcript), start_offset=0,
                      end_offset=self.size, created=created)  # type: Dict[str, Any]
        values.update(kw)
        jobs.enqueue(self.paths, jobs.Job(**values))
        return job_id

    def pending(self) -> List[Dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8"))
                for p in sorted(self.paths.jobs_pending.glob("*.json"))]

    def running(self) -> List[Path]:
        return list(self.paths.jobs_running.glob("*.json"))

    def run_row(self, job_id: str):
        return self.conn.execute("SELECT * FROM runs WHERE job_id = ?", (job_id,)).fetchone()

    def log_records(self) -> List[Dict[str, Any]]:
        path = self.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def events(self, name: str) -> List[Dict[str, Any]]:
        return [r for r in self.log_records() if r["event"] == name]

    def stub(self, mode: str, answers: Optional[list] = None):
        env, log = stub_env(self.env.env, mode, answers)
        return env, log

    @staticmethod
    def stub_calls(log: Path) -> List[Dict[str, Any]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def work(self, env=None, runner=None, clock: Callable[[], float] = time.time,
             cfg: Optional[Config] = None, account: str = ACCOUNT) -> int:
        return worker.run_worker(self.paths, env if env is not None else self.sealed, account,
                                 runner=runner, clock=clock, cfg=cfg)

    def claim(self, now: float = 1e12) -> jobs.Claimed:
        c = jobs.claim(self.paths, ACCOUNT, now)
        assert c is not None
        return c

    def later(self, seconds: float) -> Callable[[], float]:
        return lambda: time.time() + seconds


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


class BudgetAndQueueTests(WorkerCase):
    def test_hourly_budget_leaves_jobs_pending(self):
        self.enqueue()
        db.run_started(self.conn, "earlier", ACCOUNT, None, time.time())
        runner = ScriptedRunner([])
        self.work(runner=runner, cfg=replace(Config(), hourly_job_budget=1))
        self.assertEqual([j["id"] for j in self.pending()], ["job-1"])
        self.assertEqual(runner.calls, [])
        self.assertIsNone(self.run_row("job-1"))

    def test_a_retried_job_keeps_its_place_in_the_budget(self):
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0, session_id="other-session")
        cfg = replace(Config(), hourly_job_budget=1)
        self.work(runner=ScriptedRunner([TransientError("down")]), cfg=cfg)
        retry = ScriptedRunner([SCREEN_EMPTY])
        self.work(runner=retry, clock=self.later(2 * worker.BACKOFF_S[0]), cfg=cfg)
        self.assertEqual(len(retry.calls), 1)
        self.assertEqual(self.run_row("job-a")["outcome"], "done")
        self.assertEqual([j["id"] for j in self.pending()], ["job-b"])  # a second job waits
        self.assertIsNone(self.run_row("job-b"))

    @staticmethod
    def append_unfinished(path: Path, at: Optional[float] = None) -> None:
        """Append a record that runs on unfinished past a 256-byte scan cap, written at `at`
        (now by default)."""
        with open(str(path), "ab") as handle:
            handle.write(b'{"pad": "' + b"x" * 512)
        if at is not None:
            os.utime(str(path), (at, at))

    def test_a_try_that_waits_for_an_unfinished_record_takes_no_place_in_the_budget(self):
        cfg = replace(Config(), hourly_job_budget=1)
        waits = self.env.home / "waits.jsonl"
        waits.write_bytes(self.transcript.read_bytes())
        self.append_unfinished(waits)
        self.enqueue("job-a", created=1.0, session_id="waits", transcript_path=str(waits))
        self.enqueue("job-b", created=2.0, session_id="other-session")
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", 256):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]), cfg=cfg)
        self.assertEqual(self.run_row("job-b")["outcome"], "done")  # the place was free
        self.assertEqual([j["id"] for j in self.pending()], ["job-a"])

    def test_a_worker_stopped_once_an_unfinished_try_is_requeued_holds_no_place(self):
        cfg = replace(Config(), hourly_job_budget=1)
        waits = self.env.home / "waits.jsonl"
        waits.write_bytes(self.transcript.read_bytes())
        self.append_unfinished(waits)
        self.enqueue("job-a", created=1.0, session_id="waits", transcript_path=str(waits))
        self.enqueue("job-b", created=2.0, session_id="other-session")
        real_requeue = jobs.requeue

        def requeued_then_stopped(*args: Any, **kw: Any) -> bool:
            real_requeue(*args, **kw)
            raise SystemExit(1)

        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", 256), \
                mock.patch.object(jobs, "requeue", requeued_then_stopped), \
                self.assertRaises(SystemExit):
            self.work(runner=ScriptedRunner([]), cfg=cfg)
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]), cfg=cfg)  # the next worker
        self.assertEqual([j["id"] for j in self.pending()], ["job-a"])  # the place was free
        self.assertEqual(self.run_row("job-b")["outcome"], "done")

    def test_a_place_an_earlier_try_took_stays_when_a_retry_waits_for_an_unfinished_record(
            self):
        cfg = replace(Config(), hourly_job_budget=1)
        other = self.env.home / "other.jsonl"
        other.write_bytes(self.transcript.read_bytes())
        self.enqueue("job-a", created=1.0)
        self.enqueue("job-b", created=2.0, session_id="other-session", transcript_path=str(other))
        failure = TransientError("down")
        failure.code, failure.exit, failure.status = "other", 1, 503
        self.work(runner=ScriptedRunner([failure]), cfg=cfg)
        fields = ("started", "finished", "outcome", "reason", "code", "exit_code", "api_status", "summary")
        taken = [self.run_row("job-a")[f] for f in fields]
        waited = {j["id"]: j["not_before"] for j in self.pending()}["job-a"]
        retry = self.later(worker.BACKOFF_S[0])
        self.append_unfinished(self.transcript, at=retry())  # still being written at the retry
        runner = ScriptedRunner([SCREEN_EMPTY])
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", 256):
            self.work(runner=runner, clock=retry, cfg=cfg)
        self.assertEqual(runner.calls, [])  # the hour's place is still job-a's
        self.assertEqual(sorted(j["id"] for j in self.pending()), ["job-a", "job-b"])
        # The place is the earlier try's, as it was, and the job waits on.
        self.assertEqual([self.run_row("job-a")[f] for f in fields], taken)
        self.assertGreater({j["id"]: j["not_before"] for j in self.pending()}["job-a"], waited)

    def beside_another_session(self, age: float, **kw: Any) -> None:
        """Run job-a (`kw` set on it), created `age` seconds ago, and then job-b of another
        session under a budget of one place."""
        made = time.time() - age
        self.enqueue("job-a", created=made, **kw)
        self.enqueue("job-b", created=made + 0.5, session_id="other-session")
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]),
                  cfg=replace(Config(), hourly_job_budget=1))

    def assert_waited_free(self) -> None:
        self.assertEqual([(j["id"], j["attempts"]) for j in self.pending()], [("job-a", 0)])
        self.assertEqual(self.pending()[0]["payload"]["wait"], "checkout")
        self.assertIsNone(self.run_row("job-a"))  # its place was given back
        self.assertEqual(self.run_row("job-b")["outcome"], "done")  # and the loop went on

    def test_a_gone_checkout_waits_without_an_attempt_or_a_place_within_the_limit(self):
        self.beside_another_session(worker.CHECKOUT_WAIT_S / 2, cwd=str(self.env.home / "gone"))
        self.assert_waited_free()

    def test_a_reused_checkout_path_waits_without_an_attempt_or_a_place_within_the_limit(self):
        self.beside_another_session(worker.CHECKOUT_WAIT_S / 2, repo_id="some-other-repo")
        self.assert_waited_free()

    def test_a_gone_checkout_counts_an_attempt_past_the_limit(self):
        self.beside_another_session(worker.CHECKOUT_WAIT_S + 60,
                                    cwd=str(self.env.home / "gone"))
        self.assertEqual({j["id"]: j["attempts"] for j in self.pending()}["job-a"], 1)
        self.assertEqual(self.run_row("job-a")["outcome"], "retry")

    def test_a_missing_transcript_counts_an_attempt_within_the_checkout_limit(self):
        self.beside_another_session(worker.CHECKOUT_WAIT_S / 2,
                                    transcript_path=str(self.env.home / "gone.jsonl"))
        self.assertEqual({j["id"]: j["attempts"] for j in self.pending()}["job-a"], 1)

    def test_a_retry_given_back_its_place_keeps_the_earlier_run_when_its_requeue_fails(self):
        self.enqueue("job-a", created=1.0)
        self.work(runner=ScriptedRunner([TransientError("down")]))  # the earlier try's run
        fields = ("started", "finished", "outcome", "reason", "code", "exit_code", "api_status", "summary")
        taken = [self.run_row("job-a")[f] for f in fields]
        retry = self.later(worker.BACKOFF_S[0])
        self.append_unfinished(self.transcript, at=retry())  # still being written at the retry
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", 256), \
                mock.patch.object(jobs, "requeue", return_value=False):
            self.work(runner=ScriptedRunner([]), clock=retry)
        self.assertEqual([self.run_row("job-a")[f] for f in fields], taken)

    def test_a_ready_retry_holding_a_place_runs_before_an_older_job_without_one(self):
        cfg = replace(Config(), hourly_job_budget=1)
        self.enqueue("retry", created=5.0)
        self.work(runner=ScriptedRunner([TransientError("down")]), cfg=cfg)
        self.enqueue("older", created=1.0, session_id="other-session")
        runner = ScriptedRunner([SCREEN_EMPTY])
        self.work(runner=runner, clock=self.later(2 * worker.BACKOFF_S[0]), cfg=cfg)
        self.assertEqual(self.run_row("retry")["outcome"], "done")
        self.assertEqual([j["id"] for j in self.pending()], ["older"])
        self.assertIsNone(self.run_row("older"))

    def test_a_purge_holding_the_store_stops_the_worker_before_it_claims(self):
        self.enqueue()
        release = lifetime.acquire_exclusive(self.paths)
        assert release is not None
        runner = ScriptedRunner([SCREEN_EMPTY])
        try:
            self.assertEqual(self.work(runner=runner), 0)
        finally:
            release()
        self.assertEqual((len(self.pending()), self.running(), runner.calls), (1, [], []))
        self.assertEqual(self.events("worker-finished"), [])
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertEqual(self.pending(), [])

    def test_a_missing_transcript_fails_the_first_job_and_the_later_one_waits(self):
        data = self.transcript.read_bytes()
        cut = data.index(b"\n") + 1  # the first range ends at a line boundary
        gone = self.env.home / "restored.jsonl"
        sid = self.builder.session_id
        self.enqueue("job-a", created=10.0, transcript_path=str(gone), end_offset=cut)
        self.enqueue("job-b", created=11.0, transcript_path=str(gone), start_offset=cut,
                     end_offset=len(data))
        runner = ScriptedRunner([])
        self.work(runner=runner)
        by_id = {j["id"]: j for j in self.pending()}
        self.assertEqual(set(by_id), {"job-a", "job-b"})
        self.assertEqual((by_id["job-a"]["attempts"], by_id["job-b"]["attempts"]), (1, 0))
        self.assertEqual((db.ledger_get(self.conn, sid).offset, runner.calls), (0, []))
        gone.write_bytes(data)
        self.work(runner=ScriptedRunner([SCREEN_EMPTY] * 4), clock=self.later(4 * 3600))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual([self.run_row(j)["outcome"] for j in ("job-a", "job-b")],
                         ["done", "done"])
        self.assertLessEqual(self.run_row("job-a")["started"], self.run_row("job-b")["started"])
        self.assertEqual(db.ledger_get(self.conn, sid).offset, len(data))

    def test_budget_check_and_record_are_one_transaction(self):
        rival = db.connect(self.paths.db, 0.05)
        self.addCleanup(rival.close)
        seen = []  # type: List[Exception]
        real = db.runs_since

        def competing(conn, account, since):
            count = real(conn, account, since)
            try:  # a second worker tries to record its run between the check and the insert
                db.run_started(rival, "rival", ACCOUNT, None, 1000.0)
            except Exception as exc:
                seen.append(exc)
            return count

        job = jobs.Job(id="mine", kind="segment", account=ACCOUNT, cwd="/w", repo_id="r",
                       env_tag="t")
        with mock.patch.object(db, "runs_since", competing):
            self.assertTrue(worker.start_run(self.conn, job, ACCOUNT, 1, 1000.0))
        self.assertEqual(len(seen), 1)
        self.assertTrue(db.is_busy(seen[0]))
        db.run_started(rival, "rival", ACCOUNT, None, 1000.0)
        self.assertFalse(worker.start_run(self.conn, replace(job, id="third"), ACCOUNT, 1,
                                          1000.0))

    def test_later_job_waits_for_an_earlier_range_of_its_session(self):
        self.enqueue("job-a", created=1.0, start_offset=0, end_offset=100,
                     not_before=time.time() + 5000)
        self.enqueue("job-b", created=2.0, start_offset=100, end_offset=self.size)
        runner = ScriptedRunner([])
        self.work(runner=runner)
        by_id = {j["id"]: j for j in self.pending()}
        self.assertEqual(sorted(by_id), ["job-a", "job-b"])
        self.assertEqual(by_id["job-b"]["attempts"], 0)
        self.assertGreaterEqual(by_id["job-b"]["not_before"], by_id["job-a"]["not_before"])
        self.assertEqual(runner.calls, [])
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.assertIsNone(self.run_row("job-b"))

    def test_waiting_job_does_not_loop_while_the_earlier_one_runs_first(self):
        self.enqueue("job-b", created=1.0, start_offset=self.size, end_offset=self.size + 10)
        self.enqueue("job-a", created=2.0, start_offset=0, end_offset=self.size)
        runner = ScriptedRunner([SCREEN_EMPTY])
        self.work(runner=runner)
        self.assertEqual(self.run_row("job-a")["outcome"], "done")
        self.assertEqual([j["id"] for j in self.pending()], ["job-b"])
        self.assertEqual(self.pending()[0]["attempts"], 0)

    def test_dropped_job_commits_the_ledger_only_when_it_reaches_its_start(self):
        self.enqueue("far", start_offset=50, end_offset=100, attempts=worker.MAX_RETRIES)
        self.assertEqual(worker.handle_failure(self.paths, self.claim(), RunnerError("x"),
                                               1e12, self.conn), "dropped")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.enqueue("near", start_offset=0, end_offset=100, attempts=worker.MAX_RETRIES)
        self.assertEqual(worker.handle_failure(self.paths, self.claim(), RunnerError("x"),
                                               1e12, self.conn), "dropped")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 100)

    def test_a_dropped_job_right_after_a_skipped_stretch_commits_across_it(self):
        db.ledger_skip(self.conn, self.builder.session_id, 50)  # a paused stretch, 0..50
        self.enqueue("after", start_offset=50, end_offset=100, attempts=worker.MAX_RETRIES)
        self.assertEqual(worker.handle_failure(self.paths, self.claim(), RunnerError("x"),
                                               1e12, self.conn), "dropped")
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 100)

    def drop_range(self, start: int, end: int, generation: int = 0) -> None:
        """Queue the capture job of a session range on its last attempt and fail it."""
        sid = self.builder.session_id
        self.enqueue(jobs.segment_job_id(sid, start, generation), start_offset=start,
                     end_offset=end, attempts=worker.MAX_RETRIES)
        self.assertEqual(worker.handle_failure(self.paths, self.claim(), RunnerError("x"),
                                               1e12, self.conn), "dropped")

    def test_a_range_dropped_beyond_outstanding_work_is_crossed_once_that_work_commits(self):
        sid = self.builder.session_id
        db.ledger_mark_enqueued(self.conn, sid, 100)  # the first range, 0..100, is in backoff
        db.ledger_skip(self.conn, sid, 150)  # a paused stretch follows it
        self.drop_range(150, 200)
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 0)
        db.ledger_commit(self.conn, sid, 100, None)  # the first range succeeds
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 200)

    def test_a_range_dropped_from_before_a_reset_skips_nothing_after_it(self):
        sid = self.builder.session_id
        db.ledger_reset(self.conn, sid, 0)  # the transcript shrank; its new bytes are queued
        self.drop_range(150, 200, generation=0)
        db.ledger_commit(self.conn, sid, 150, None)
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 150)

    def test_a_range_from_before_a_reset_dropped_once_its_start_is_reached_moves_nothing(self):
        sid = self.builder.session_id
        db.ledger_reset(self.conn, sid, 0)  # the transcript shrank
        db.ledger_commit(self.conn, sid, 150, None)  # its replacement is learned through 150
        self.drop_range(100, 200, generation=0)
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 150)

    def test_a_dropped_run_row_is_not_taken_off_a_retried_jobs_count(self):
        now = time.time()
        db.run_closed(self.conn, "job-1", ACCOUNT, self.repo.id, now - 10, "dropped", "x", now)
        db.run_started(self.conn, "other", ACCOUNT, self.repo.id, now - 5)
        self.enqueue()
        self.assertFalse(worker.start_run(self.conn, self.claim().job, ACCOUNT, 1, now))

    def test_a_job_whose_claims_expired_too_often_is_dropped_with_its_ledger_and_outcome(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        c = self.claim(now=time.time())
        worker.start_run(self.conn, c.job, ACCOUNT, 10, time.time())
        old = time.time() - 3 * 3600
        os.utime(str(c.path), (old, old))
        self.work(runner=ScriptedRunner([]))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)
        self.assertEqual(self.run_row("job-1")["outcome"], "dropped")

    def test_a_job_dropped_before_its_run_started_still_records_a_dropped_run(self):
        self.enqueue(kind="polish", session_id=None, attempts=worker.MAX_RETRIES,
                     created=time.time() - 2 * 3600)
        c = self.claim(now=time.time())  # its worker stops before `start_run`
        old = time.time() - 3 * 3600
        os.utime(str(c.path), (old, old))
        self.work(runner=ScriptedRunner([]))
        row = self.run_row("job-1")
        self.assertEqual((row["outcome"], row["reason"]), ("dropped", "retries-exhausted"))
        self.assertEqual(json.loads(row["summary"] or "{}").get("kind"), c.job.kind)
        self.assertEqual(db.runs_since(self.conn, ACCOUNT, time.time() - 3600), 0)

    def test_a_drop_interrupted_before_its_ledger_commit_is_finished_at_the_next_start(self):
        class Crash(BaseException):
            pass

        self.enqueue(attempts=worker.MAX_RETRIES)
        with mock.patch.object(db, "ledger_commit", side_effect=Crash()):
            with self.assertRaises(Crash):
                self.work(runner=ScriptedRunner([]))
        self.assertIsNone(db.ledger_get(self.conn, self.builder.session_id).record_id)
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, 0)
        self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)
        self.assertEqual(self.run_row("job-1")["outcome"], "dropped")

    def test_unsupported_kind_is_dropped(self):
        self.enqueue(kind="bogus")
        self.work(runner=ScriptedRunner([]))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertTrue([r for r in self.events("job_dropped") if r["job"] == "job-1"])

    def merge_job(self, job_id: str = "m1", attempts: int = 0,
                  texts=("Run the formatter before every commit.",
                         "Run the formatter before each commit.")):
        """Similar user rules (two by default) and a queued merge job over them; returns
        them."""
        pair = [items.Item(id=items.new_id("rule"), kind="rule", status="unconfirmed",
                           user_scope=True, repos=[], requirements=[], origin_repo="user",
                           text=text) for text in texts]
        for item in pair:
            items.put(self.conn, item)
        jobs.enqueue(self.paths, jobs.Job(
            id=job_id, kind="merge", account=ACCOUNT, cwd="", repo_id="", env_tag="",
            created=10.0, attempts=attempts,
            payload={"key": "group:x", "reason": "similar", "ids": [i.id for i in pair]}))
        return pair

    def test_merge_job_runs_the_merge_step_and_counts_against_the_budget(self):
        keep, gone = self.merge_job()
        answer = {"merges": [{"keep": keep.id, "absorb": [gone.id], "old": None, "new": None,
                              "about": "repo"}]}
        self.work(runner=ScriptedRunner([answer]))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(self.run_row("m1")["outcome"], "done")
        stored = items.get(self.conn, gone.id)
        assert stored is not None
        self.assertEqual((stored.status, stored.replaced_by), ("archived", keep.id))

    def test_a_merge_job_with_nothing_to_ask_uses_no_run_and_no_budget(self):
        jobs.enqueue(self.paths, jobs.Job(
            id="m3", kind="merge", account=ACCOUNT, cwd="", repo_id="", env_tag="", created=10.0,
            payload={"key": "group:x", "ids": []}))
        self.work(runner=ScriptedRunner([]), cfg=Config(hourly_job_budget=1))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertIsNone(self.run_row("m3"))
        self.assertEqual(db.runs_since(self.conn, ACCOUNT, 0.0), 0)

    def test_a_bad_merge_answer_is_retried_like_any_failure(self):
        keep, gone = self.merge_job()
        self.work(runner=ScriptedRunner([{"merges": "none"}]))
        (job,) = self.pending()
        self.assertEqual((job["id"], job["attempts"]), ("m1", 1))
        stored = items.get(self.conn, gone.id)
        assert stored is not None
        self.assertEqual(stored.status, "unconfirmed")

    def test_a_failed_drop_is_logged_and_not_counted(self):
        self.enqueue(kind="bogus")
        with mock.patch.object(jobs, "drop", return_value=False):
            self.work(runner=ScriptedRunner([]))
        self.assertTrue(self.events("job-lost"))
        self.assertEqual(self.events("worker-finished")[-1]["dropped"], 0)

    def test_already_done_job_is_finished_without_a_model_call(self):
        self.enqueue()
        db.ledger_commit(self.conn, self.builder.session_id, self.size, None)
        runner = ScriptedRunner([])
        self.work(runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.pending() + self.running(), [])
        self.assertIsNone(self.run_row("job-1"))

    def test_a_recovered_job_that_was_applied_closes_its_run_once(self):
        self.enqueue()
        db.run_started(self.conn, "job-1", ACCOUNT, self.repo.id, time.time())
        with db.transaction(self.conn):  # applied by this job: its commit carries its mark
            db.ledger_commit(self.conn, self.builder.session_id, self.size, None)
            db.mark_job_applied(self.conn, "job-1")
        self.work(runner=ScriptedRunner([]))
        row = self.run_row("job-1")
        self.assertEqual(row["outcome"], "done")
        self.assertIsNotNone(row["finished"])
        self.assertEqual(self.pending() + self.running(), [])
        self.assertFalse(db.job_applied(self.conn, "job-1"))
        self.enqueue()  # recovered again: the finished record stays as it was
        self.work(runner=ScriptedRunner([]), clock=self.later(60))
        self.assertEqual(tuple(self.run_row("job-1")), tuple(row))

    def test_a_job_that_applied_nothing_is_not_recorded_done_when_its_work_becomes_moot(self):
        # Its worker stopped in the model call, or the call failed; then other work committed
        # past its range, or the person archived an item of its group.
        moot = {"segment": "already-done", "merge": "nothing-to-merge"}
        for kind, attempts, left in itertools.product(moot, (0, worker.MAX_RETRIES),
                                                      ("open", "retry")):
            with self.subTest(kind=kind, attempts=attempts, left=left):
                job_id = "%s-%d-%s" % (kind, attempts, left)
                gone = self.merge_job(job_id, attempts)[1] if kind == "merge" else None
                if gone is None:
                    self.enqueue(job_id, attempts=attempts, session_id=job_id)
                c = self.claim(now=time.time())
                worker.start_run(self.conn, c.job, ACCOUNT, 100, time.time())
                if left == "retry":
                    db.run_finished(self.conn, job_id, "retry", "RunnerError", time.time())
                if gone is not None:
                    items.set_status(self.conn, gone.id, "archived")
                else:
                    db.ledger_commit(self.conn, job_id, self.size, None)
                self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
                self.assertEqual(self.pending() + self.running(), [])
                if attempts == worker.MAX_RETRIES:
                    want = ("dropped", "retries-exhausted")  # recovery retires it
                elif left == "retry":
                    want = ("retry", "RunnerError")  # how its last attempt ended stays
                else:
                    want = (moot[kind], None)  # closed as the job ended
                row = self.run_row(job_id)
                self.assertEqual((row["outcome"], row["reason"]), want)
                self.assertIsNotNone(row["finished"])

    def test_an_applied_job_records_its_run_before_its_queue_file_goes(self):
        self.enqueue()
        with mock.patch.object(jobs, "finish", side_effect=SystemExit(1)), \
                self.assertRaises(SystemExit):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertEqual(self.run_row("job-1")["outcome"], "done")
        self.assertFalse(db.job_applied(self.conn, "job-1"))  # forgotten with the record
        self.assertEqual(len(self.running()), 1)  # left for the next worker's recovery

    def test_a_job_applied_on_its_last_attempt_stays_done_when_recovery_retires_it(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        with mock.patch.object(jobs, "finish", side_effect=SystemExit(1)), \
                self.assertRaises(SystemExit):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(self.run_row("job-1")["outcome"], "done")

    def test_a_job_whose_claim_is_lost_after_it_was_recorded_done_stays_done(self):
        self.enqueue()
        with mock.patch.object(jobs, "finish", return_value=False):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertEqual(self.run_row("job-1")["outcome"], "done")

    def test_a_segment_applied_before_its_done_write_failed_is_closed_as_done(self):
        real = db.run_finished

        def fail_done(conn, job_id, outcome, *args):
            if outcome == "done":
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, job_id, outcome, *args)

        for attempts in (0, worker.MAX_RETRIES):
            with self.subTest(attempts=attempts):
                job_id = self.enqueue("job-%d" % attempts, attempts=attempts,
                                      session_id="session-%d" % attempts)
                with mock.patch.object(db, "run_finished", fail_done):
                    self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
                self.work(runner=ScriptedRunner([]), clock=self.later(4 * 3600))
                self.assert_closed_as_applied(job_id)

    def learned_first(self, path: Path) -> list:
        """The answers that store a rule from `CORRECTION` in the first segment of `path`."""
        segment = transcript.split_at_compactions(transcript.parse(path).events)[0]
        lines = condense(segment, str(self.proj), str(self.env.home), Limits()).user_lines
        n = next(k for k, v in lines.items() if v == CORRECTION)
        return [screen_answer(candidate(CORRECTION, [n])), write_answer(create_op())]

    def stop_after_a_segment_applied(self, attempts: int) -> None:
        """Run job-1 to the point where its segment stored a rule, then stop the worker in the
        delivery that comes before the commit that ends the job."""
        self.enqueue(attempts=attempts)
        answers = self.learned_first(self.transcript)
        with mock.patch.object(deliver, "deliver_safely", side_effect=SystemExit(1)), \
                self.assertRaises(SystemExit):
            self.work(runner=ScriptedRunner(answers))
        rules = self.conn.execute("SELECT id FROM items WHERE kind = 'rule'").fetchall()
        self.assertEqual(len(rules), 1)

    def listed_failures(self) -> List[str]:
        """The jobs `status` lists among its failures."""
        out = io.StringIO()
        self.assertEqual(cli.main(["status"], self.env.env, out), 0)
        return [run["job"] for run in json.loads(out.getvalue())["failures"]]

    def assert_closed_as_applied(self, job_id: str, partial: bool = False) -> None:
        """The job is finished, its run closed and counted in the hour, and its mark forgotten;
        `status` lists it as a failure only when it applied just part of its work."""
        self.assertEqual(self.pending() + self.running(), [])
        row = self.run_row(job_id)
        self.assertIsNotNone(row["finished"])
        self.assertEqual((row["outcome"], row["reason"]),
                         ("done", worker.PARTIAL_REASON if partial else None))
        self.assertIn(job_id, db.jobs_counted_since(self.conn, ACCOUNT, 0.0))
        self.assertFalse(db.job_applied(self.conn, job_id))
        self.assertEqual(job_id in self.listed_failures(), partial)

    def test_a_segment_applied_before_its_job_ended_is_closed_as_partial_by_recovery(self):
        self.stop_after_a_segment_applied(worker.MAX_RETRIES)
        self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
        self.assert_closed_as_applied("job-1", partial=True)
        # Its range never ends with its own commit: it goes out of the way as for a drop.
        self.assertEqual(db.ledger_get(self.conn, self.builder.session_id).offset, self.size)

    def test_a_segment_applied_on_an_earlier_attempt_stays_applied_when_its_last_one_fails(self):
        self.stop_after_a_segment_applied(worker.MAX_RETRIES - 1)
        # Recovered and run again on its last attempt, which fails after the model calls.
        with mock.patch.object(deliver, "deliver_safely",
                               side_effect=RuntimeError("boom")) as delivered:
            self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
        delivered.assert_called()  # the failure is the injected one, not a missing answer
        self.assert_closed_as_applied("job-1", partial=True)

    def test_a_job_that_applied_some_segments_stays_a_failure_and_a_complete_one_does_not(self):
        real = db.run_finished

        def fail_done(conn, job_id, outcome, *args):
            if outcome == "done":
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, job_id, outcome, *args)

        # The first segment stores a rule; then the second segment's model call fails, the
        # worker is killed in it, or it learns nothing and only the done write fails.
        for end in ("fails", "killed", "complete"):
            with self.subTest(end=end):
                builder = SessionBuilder(str(self.proj), session_id="session-" + end)
                for said in (CORRECTION, "Never print in library code, use logging instead."):
                    if said != CORRECTION:
                        builder.compact()  # the second correction starts the second segment
                    builder.user("write a helper that lists the config files")
                    builder.say("I will do that.")
                    builder.edit("src/files.py")
                    builder.user(said)
                    builder.say("Understood, switched.")
                    builder.edit("src/files.py")
                    builder.user("good, now add a test for it")
                    builder.say("Added the test.")
                path = builder.write(self.env.home / ("%s.jsonl" % end))
                size = transcript.complete_size(path)
                job_id = self.enqueue("job-" + end, attempts=worker.MAX_RETRIES,
                                      session_id=builder.session_id,
                                      transcript_path=str(path), end_offset=size)
                first = self.learned_first(path)
                if end == "killed":
                    with self.assertRaises(SystemExit):
                        self.work(runner=ScriptedRunner(first + [SystemExit(1)]))
                    self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
                elif end == "fails":
                    self.work(runner=ScriptedRunner(first + [RunnerError("bad answer")]))
                else:
                    with mock.patch.object(db, "run_finished", fail_done):
                        self.work(runner=ScriptedRunner(first + [SCREEN_EMPTY]))
                self.assert_closed_as_applied(job_id, partial=end != "complete")
                self.assertEqual(db.ledger_get(self.conn, builder.session_id).offset, size)

    def test_a_merge_that_applied_is_not_asked_again_after_its_done_write_failed(self):
        real = db.run_finished
        failed = []  # type: List[str]

        def fail_done_once(conn, job_id, outcome, *args):
            if outcome == "done" and not failed:
                failed.append(job_id)
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, job_id, outcome, *args)

        gone, _rest, answer = self.three_rule_merge()
        with mock.patch.object(db, "run_finished", fail_done_once):
            self.work(runner=ScriptedRunner([answer]))
        self.assertEqual([j["id"] for j in self.pending()], ["m1"])  # to be tried again
        runner = ScriptedRunner([RunnerError("bad answer")])
        self.work(runner=runner, clock=self.later(4 * 3600))
        self.assertEqual(runner.calls, [])
        self.assert_closed_as_applied("m1")
        stored = items.get(self.conn, gone.id)
        assert stored is not None
        self.assertEqual(stored.status, "archived")

    def three_rule_merge(self):
        """Three similar rules, whose remaining two still form a group after the first is
        merged, and the answer that merges one of them; returns (absorbed, rest, answer)."""
        keep, gone, rest = self.merge_job(texts=("Run the formatter before every commit.",
                                                 "Run the formatter before each commit.",
                                                 "Run the formatter before any commit."))
        return gone, rest, {"merges": [{"keep": keep.id, "absorb": [gone.id], "old": None,
                                        "new": None, "about": "repo"}]}

    def test_a_merge_recorded_done_is_not_asked_again_when_its_queue_file_survived(self):
        _gone, rest, answer = self.three_rule_merge()
        with mock.patch.object(jobs, "finish", side_effect=SystemExit(1)), \
                self.assertRaises(SystemExit):
            self.work(runner=ScriptedRunner([answer]))
        runner = ScriptedRunner([RunnerError("bad answer")])
        self.work(runner=runner, clock=self.later(3 * 3600))  # recovery reclaims the claim
        self.assertEqual(runner.calls, [])
        self.assert_closed_as_applied("m1")
        stored = items.get(self.conn, rest.id)
        assert stored is not None
        self.assertIn(stored.status, items.LIVE)

    def test_recovered_retry_leftover_cannot_rerun_a_dropped_merge(self):
        job_id = "interrupted"
        self.merge_job(job_id, attempts=worker.MAX_RETRIES)
        remove = jobs._remove
        with mock.patch.object(jobs, "_remove", lambda path: False if path.suffix == ".moving" else remove(path)):
            self.assertTrue(jobs.retry_now(self.paths, job_id, time.time()))
        claimed = self.claim()
        worker.handle_failure(self.paths, claimed, RunnerError("model failed"), time.time(), self.conn)
        dropped = self.run_row(job_id)
        self.assertEqual(dropped["outcome"], "dropped")
        (leftover,) = self.paths.jobs_pending.glob("*.moving")
        os.utime(leftover, (1, 1))
        jobs.reclaim_stale(self.paths, time.time(), 1)

        runner = ScriptedRunner([])
        self.work(runner=runner)
        self.assertFalse(runner.calls)
        self.assertEqual(tuple(self.run_row(job_id)), tuple(dropped))
        self.assertFalse(jobs.queued_jobs(self.paths, ACCOUNT))

    def test_recovery_retires_another_accounts_final_claim_without_requeueing(self):
        other = str(self.env.home / "other")
        job_id = self.enqueue(account=other)
        c = jobs.claim(self.paths, other, time.time())
        assert c is not None
        db.run_closed(self.conn, job_id, other, self.repo.id, c.job.created,
                      "dropped", "last-attempt", time.time())
        os.utime(c.path, (1, 1))
        self.work(runner=ScriptedRunner([]))
        self.assertFalse(jobs.queued_jobs(self.paths, other))

    def test_a_merge_applied_before_its_worker_stopped_is_closed_as_done(self):
        real = db.run_finished

        def stop_at_done(conn, job_id, outcome, *args):
            if outcome == "done":
                raise SystemExit(1)
            return real(conn, job_id, outcome, *args)

        # A merge applied, on the first and on the last attempt, and an answer that merged
        # nothing (the judgment is the job's work).
        for attempts, merged in ((0, True), (worker.MAX_RETRIES, True), (0, False)):
            with self.subTest(attempts=attempts, merged=merged):
                job_id = "m%d%s" % (attempts, "" if merged else "-none")
                keep, gone = self.merge_job(job_id, attempts)
                answer = {"merges": [{"keep": keep.id, "absorb": [gone.id], "old": None,
                                      "new": None, "about": "repo"}] if merged else []}
                with mock.patch.object(db, "run_finished", stop_at_done), \
                        self.assertRaises(SystemExit):
                    self.work(runner=ScriptedRunner([answer]))
                self.work(runner=ScriptedRunner([]), clock=self.later(3 * 3600))
                self.assertEqual(self.pending() + self.running(), [])
                row = self.run_row(job_id)
                self.assertEqual((row["outcome"], row["finished"] is not None), ("done", True))
                self.assertFalse(db.job_applied(self.conn, job_id))

    def test_inverted_range_is_not_done_and_resets_the_ledger(self):
        sid = self.builder.session_id
        db.ledger_commit(self.conn, sid, self.size, None)
        db.ledger_mark_enqueued(self.conn, sid, self.size + 50)
        self.enqueue(start_offset=self.size + 50, end_offset=self.size)
        runner = ScriptedRunner([])
        self.work(runner=runner)
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.pending() + self.running(), [])
        entry = db.ledger_get(self.conn, sid)
        self.assertEqual((entry.offset, entry.enqueued_offset), (0, 0))

    def test_stale_running_job_is_reclaimed(self):
        self.enqueue()
        claim = jobs.claim(self.paths, ACCOUNT, time.time())
        assert claim is not None
        old = time.time() - 3 * 3600
        os.utime(str(claim.path), (old, old))
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(self.run_row("job-1")["outcome"], "done")

    def test_a_claim_is_not_reclaimed_within_twice_the_model_timeout(self):
        self.enqueue()
        claim = jobs.claim(self.paths, ACCOUNT, time.time())
        assert claim is not None
        old = time.time() - 3000  # older than the default reclaim age, younger than 2 x 3600
        os.utime(str(claim.path), (old, old))
        runner = ScriptedRunner([])
        self.work(runner=runner, cfg=Config(model_timeout_s=3600))
        self.assertEqual(len(self.running()), 1)
        self.assertEqual((self.pending(), runner.calls), ([], []))

    def test_job_that_keeps_killing_its_worker_is_dropped(self):
        self.enqueue(attempts=worker.MAX_RETRIES)
        claim = jobs.claim(self.paths, ACCOUNT, time.time())
        assert claim is not None
        old = time.time() - 3 * 3600
        os.utime(str(claim.path), (old, old))
        runner = ScriptedRunner([])
        self.work(runner=runner)
        self.assertEqual(self.pending() + self.running(), [])
        self.assertEqual(runner.calls, [])
        self.assertTrue([r for r in self.events("job_dropped") if r["job"] == "job-1"])

    def test_only_the_workers_account_is_claimed(self):
        self.enqueue("mine")
        self.enqueue("theirs", account="other")
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertEqual([j["id"] for j in self.pending()], ["theirs"])

    def test_a_wait_for_an_unfinished_record_takes_no_place_an_earlier_try_no_longer_holds(
            self):
        cfg = replace(Config(), hourly_job_budget=1)
        other = self.env.home / "other.jsonl"
        other.write_bytes(self.transcript.read_bytes())
        self.enqueue("job-a", created=1.0)
        self.work(runner=ScriptedRunner([TransientError("down")]), cfg=cfg)  # an hour's place
        retry = self.later(2 * worker.HOUR_S)  # that hour is over
        self.append_unfinished(self.transcript, at=retry())
        self.enqueue("job-b", created=2.0, session_id="other-session", transcript_path=str(other))
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", 256):
            self.work(runner=ScriptedRunner([SCREEN_EMPTY]), clock=retry, cfg=cfg)
        self.assertEqual([j["id"] for j in self.pending()], ["job-a"])
        self.assertEqual(self.run_row("job-b")["outcome"], "done")  # the place was free


class SlotAndLockTests(WorkerCase):
    def test_one_worker_per_account_two_overall(self):
        first = worker.acquire_slot(self.paths, "a", 2)
        self.assertIsNotNone(first)
        self.assertIsNone(worker.acquire_slot(self.paths, "a", 2))
        second = worker.acquire_slot(self.paths, "b", 2)
        self.assertIsNotNone(second)
        self.assertIsNone(worker.acquire_slot(self.paths, "c", 2))
        assert first is not None and second is not None
        first.release()
        third = worker.acquire_slot(self.paths, "c", 2)
        self.assertIsNotNone(third)
        for slot in (second, third):
            if slot is not None:
                slot.release()

    def test_account_key_may_be_a_path(self):
        slot = worker.acquire_slot(self.paths, str(self.env.home / "acct"), 1)
        assert slot is not None
        self.assertTrue(slot.refresh())
        slot.release()
        self.assertEqual(list(self.paths.locks.glob("*.lock")), [])

    def test_an_account_key_that_is_not_utf8_has_its_own_lock_and_budget(self):
        keys = [str(self.env.home / "acct-\udcff"), str(self.env.home / "acct-\udcfe")]
        first = worker.acquire_slot(self.paths, keys[0], 2)
        assert first is not None
        self.addCleanup(first.release)
        self.assertIsNone(worker.acquire_slot(self.paths, keys[0], 2))
        second = worker.acquire_slot(self.paths, keys[1], 2)
        assert second is not None
        second.release()
        job = jobs.Job(id="j1", kind="segment", account=keys[0], cwd=str(self.proj),
                       repo_id=self.repo.id, env_tag="os:linux")
        self.assertTrue(worker.start_run(self.conn, job, keys[0], 1, 100.0))
        self.assertFalse(worker.start_run(self.conn, replace(job, id="j2"), keys[0], 1, 101.0))
        self.assertEqual(db.runs_since(self.conn, keys[1], 0.0), 0)

    def test_locks_are_released_when_the_worker_exits(self):
        self.enqueue()
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        self.assertIsNotNone(slot)
        if slot is not None:
            slot.release()

    def test_a_lost_lock_stops_claiming(self):
        self.enqueue()
        runner = ScriptedRunner([])
        with mock.patch.object(worker.Slot, "refresh", return_value=False):
            self.assertEqual(self.work(runner=runner), 0)
        self.assertEqual([j["id"] for j in self.pending()], ["job-1"])
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "lock-lost")

    def test_locks_are_released_when_the_loop_raises(self):
        with mock.patch.object(worker, "_loop", side_effect=RuntimeError("x")):
            self.assertEqual(self.work(runner=ScriptedRunner([])), 0)
        self.assertTrue(self.events("worker-finished"))
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        self.assertIsNotNone(slot)
        if slot is not None:
            slot.release()

    def test_a_failing_config_load_still_logs_the_finish(self):
        with mock.patch.object(worker, "load_config", side_effect=RuntimeError("x")):
            self.assertEqual(worker.run_worker(self.paths, self.sealed, ACCOUNT), 0)
        self.assertTrue(self.events("worker-finished"))

    def test_busy_account_exits_quietly(self):
        held = worker.acquire_slot(self.paths, ACCOUNT, 2)
        assert held is not None
        self.enqueue()
        runner = ScriptedRunner([])
        self.assertEqual(self.work(runner=runner), 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual(len(self.pending()), 1)
        self.assertTrue(self.events("worker-finished"))
        held.release()

    def test_unopenable_store_exits_zero_and_releases_the_locks(self):
        self.conn.close()
        self.paths.db.unlink()
        self.paths.db.mkdir()
        self.assertEqual(self.work(runner=ScriptedRunner([])), 0)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "store-error")
        slot = worker.acquire_slot(self.paths, ACCOUNT, 1)
        self.assertIsNotNone(slot)
        if slot is not None:
            slot.release()


class EnvironmentTests(WorkerCase):
    def test_background_run_carries_the_guard(self):
        self.enqueue()
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.assertNotIn("CLAUDALYST_WORKER", env)
        self.work(env)
        (call,) = self.stub_calls(log)[:1]
        self.assertEqual(call["CLAUDALYST_WORKER"], "1")
        self.assertIsNone(call["CLAUDE_CONFIG_DIR"])
        self.assertIsNone(call["env"]["CLAUDE_CODE_EFFORT_LEVEL"])
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(str(self.paths.worker_cwd)))

    def test_effort_override_is_not_inherited(self):
        self.enqueue()
        env, log = self.stub("success", [SCREEN_EMPTY])
        env["CLAUDE_CODE_EFFORT_LEVEL"] = "max"
        self.work(env)
        self.assertIsNone(self.stub_calls(log)[0]["env"]["CLAUDE_CODE_EFFORT_LEVEL"])

    def test_environment_naming_another_account_claims_nothing(self):
        cases = [(ACCOUNT, str(self.env.home / "other")), (ACCOUNT, "relative/dir"),
                 (ACCOUNT, " "), ("relative", "")]
        for account, configured in cases:
            with self.subTest(account=account, configured=configured):
                self.enqueue(account=account)
                env, log = self.stub("success", [SCREEN_EMPTY])
                env["CLAUDE_CONFIG_DIR"] = configured
                self.work(env, account=account)
                self.assertEqual(self.stub_calls(log), [])
                self.assertEqual(len(self.pending()), 1)
                self.assertEqual(self.events("worker-finished")[-1]["jobs"], 0)
                self.assertTrue(self.events("account-mismatch"))
                for p in self.paths.jobs_pending.glob("*.json"):
                    p.unlink()

    def test_a_scrubbed_environment_without_the_variable_refuses_a_named_account(self):
        account = str(self.env.home / "acct")
        scrub = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        home = str(self.env.home)
        self.assertEqual(worker._account_problem(scrub, account, home), "account-unbound")
        # A scrubbed shell cannot tell its account, the default one included.
        self.assertEqual(worker._account_problem(scrub, ACCOUNT, home), "account-unbound")
        self.assertIsNone(worker._account_problem(dict(scrub, **SPAWNED), ACCOUNT, home))
        self.assertIsNone(worker._account_problem(SPAWNED, account, home))
        bound = dict(scrub, CLAUDE_CONFIG_DIR=account)
        self.assertIsNone(worker._account_problem(bound, account, home))

    def test_a_hand_run_worker_needs_its_shell_to_resolve_to_the_account(self):
        account = str(self.env.home / "acct")
        home = str(self.env.home)
        self.assertEqual(worker._account_problem({}, account, home), "account-unbound")
        self.assertIsNone(worker._account_problem({}, ACCOUNT, home))
        self.assertIsNone(worker._account_problem({"CLAUDE_CONFIG_DIR": account}, account, home))

    def test_a_hand_run_shell_bound_elsewhere_is_unbound_and_a_spawned_one_mismatched(self):
        home = str(self.env.home)
        bound = {"CLAUDE_CONFIG_DIR": str(self.env.home / "a")}
        for asked in (str(self.env.home / "b"), ACCOUNT):
            with self.subTest(asked=asked):
                self.assertEqual(worker._account_problem(bound, asked, home), "account-unbound")
                self.assertEqual(worker._account_problem(dict(bound, **SPAWNED), asked, home),
                                 "account-mismatch")

    def test_a_hand_run_scrubbed_worker_claims_no_default_job(self):
        self.enqueue()
        env, log = self.stub("success", [SCREEN_EMPTY])
        env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        self.work(env)
        self.assertEqual(self.stub_calls(log), [])
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "account-unbound")

    def test_a_hand_run_worker_for_another_account_claims_nothing(self):
        account = str(self.env.home / "acct")
        self.enqueue(account=account)
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.work(env, account=account)
        self.assertEqual(self.stub_calls(log), [])
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "account-unbound")

    def test_a_refused_scrubbed_worker_claims_nothing(self):
        account = str(self.env.home / "acct")
        self.enqueue(account=account)
        env, log = self.stub("success", [SCREEN_EMPTY])
        env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        self.work(env, account=account)
        self.assertEqual(self.stub_calls(log), [])
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.running(), [])

    def test_environment_naming_the_account_is_inherited(self):
        account = str(self.env.home / "acct")
        self.enqueue(account=account)
        env, log = self.stub("success", [SCREEN_EMPTY])
        env["CLAUDE_CONFIG_DIR"] = account
        self.work(env, account=account)
        self.assertEqual(self.stub_calls(log)[0]["CLAUDE_CONFIG_DIR"], account)

    def test_the_account_argument_alone_never_sets_the_config_folder(self):
        account = str(self.env.home / "acct")
        self.enqueue(account=account)
        env, log = self.stub("success", [SCREEN_EMPTY])
        self.work(dict(env, **SPAWNED), account=account)
        self.assertIsNone(self.stub_calls(log)[0]["CLAUDE_CONFIG_DIR"])

    def test_a_fresh_store_is_made_private_and_marked_before_anything_is_written(self):
        fresh = store_paths(self.env.home / "fresh-store")
        self.assertEqual(worker.run_worker(fresh, self.sealed, ACCOUNT), 0)
        self.assertTrue(fresh.marker.is_file())
        if os.name != "nt":
            for folder in (fresh.root, fresh.logs, fresh.locks, fresh.worker_cwd):
                self.assertEqual(folder.stat().st_mode & 0o077, 0)
            self.assertEqual((fresh.logs / "claudalyst.log").stat().st_mode & 0o077, 0)


class DeliveryTests(WorkerCase):
    """A skill created by a job is in the repository before the job ends."""

    def skill_job(self) -> JudgeRunner:
        builder = SessionBuilder(str(self.proj))
        builder.user(REQUEST)
        builder.say("I will build and publish it.")
        builder.bash("npm run build", "ok")
        builder.bash("npm publish", "published")
        builder.user(CONFIRM)
        builder.say("Done.")
        builder.user("good, now tidy the changelog")
        builder.say("Tidied.")
        path = builder.write(self.env.home / "skill-session.jsonl")
        segment = transcript.split_at_compactions(transcript.parse(path).events)[0]
        lines = condense(segment, str(self.proj), str(self.env.home), Limits()).user_lines
        n = next(k for k, v in lines.items() if v == REQUEST)
        self.enqueue(session_id=builder.session_id, transcript_path=str(path),
                     end_offset=transcript.complete_size(path))
        return JudgeRunner([screen_answer(procedure([n])), write_answer(skill_op())])

    def folder(self) -> Path:
        return self.proj / ".claude" / "skills" / ("learned-" + SKILL_NAME)

    def test_apply_rematerializes_live_repo(self):
        self.work(runner=self.skill_job())
        self.assertEqual(self.events("worker-finished")[-1]["done"], 1)
        [skill] = items.in_scope(self.conn, self.repo.id, kind="skill")
        parsed = parse_skill_md((self.folder() / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.item_id if parsed else None, skill.id)

    def test_a_failed_delivery_does_not_fail_the_job(self):
        runner = self.skill_job()
        with mock.patch.object(deliver, "sync_repo", side_effect=OSError("secret text")):
            self.work(runner=runner)
        self.assertEqual(self.events("worker-finished")[-1]["done"], 1)
        self.assertEqual(self.pending(), [])
        [record] = self.events("delivery-failed")
        self.assertEqual((record["source"], record["reason"]), ("worker", "io-error"))
        self.assertNotIn("secret text", json.dumps(record))
        self.assertFalse(self.folder().exists())

    def test_delivery_uses_the_settings_chosen_while_the_job_ran(self):
        self.paths.config.write_text(json.dumps({"shared_edits": "global",
                                                 "edits_confirm": "yes"}), encoding="utf-8")
        runner = self.skill_job()
        screen = runner.run

        def screen_then_choose(prompt: str, **kw: Any) -> dict:
            self.paths.config.write_text(json.dumps({"shared_edits": "local",
                                                     "edits_confirm": "propose"}),
                                         encoding="utf-8")
            return screen(prompt, **kw)

        seen = []  # type: List[Config]
        real = deliver.deliver

        def spy(*args: Any, **kw: Any) -> Any:
            seen.append(args[3])
            return real(*args, **kw)

        with mock.patch.object(runner, "run", screen_then_choose), \
                mock.patch.object(deliver, "deliver", spy):
            self.work(runner=runner)
        self.assertTrue(seen)
        self.assertEqual({(c.shared_edits, c.edits_confirm) for c in seen},
                         {("local", "propose")})


if __name__ == "__main__":
    unittest.main()
