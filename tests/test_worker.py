"""Tests for the worker: slots and locks, the environment it runs in, and delivery after a run."""

import errno
import io
import json
import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any, List
from unittest import mock

from claudalyst import accounts, cli, db, deliver, items, jobs, transcript, worker
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from claudalyst.paths import store_paths
from claudalyst.skillfile import parse_skill_md
from tests.fixtures.sessions import SessionBuilder
from tests.helpers import ScriptedRunner, patch_shared
from tests.pipeline_support import (CONFIRM, JudgeRunner, REQUEST, SKILL_NAME, procedure,
                                    screen_answer, skill_op, write_answer)
from tests.worker_support import ACCOUNT, SCREEN_EMPTY, SPAWNED, WorkerCase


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

    @unittest.skipIf(os.name == "nt", "no flock")
    def test_an_account_lock_the_system_refuses_is_shown_until_a_worker_takes_one(self):
        import fcntl
        self.enqueue()

        def refused(fd: int, operation: int) -> None:
            raise OSError(errno.ENOLCK, "flock")

        with mock.patch.object(fcntl, "flock", side_effect=refused):
            self.work(runner=ScriptedRunner([]))
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "os-lock-failed")
        self.assertEqual(len(self.pending()), 1)  # refused, never claimed
        out = io.StringIO()
        self.assertEqual(cli.main(["status"], self.sealed, out), 0)
        self.assertEqual(json.loads(out.getvalue())["locking"]["reason"], "os-lock-failed")
        self.work(runner=ScriptedRunner([SCREEN_EMPTY]))
        self.assertIsNone(worker.lock_problem(self.conn, ACCOUNT))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs flock, POSIX permissions and a non-root user")
    def test_an_account_lock_file_this_user_cannot_open_is_shown_from_its_first_time(self):
        self.enqueue()
        self.paths.locks.mkdir(parents=True, exist_ok=True)
        path = worker._account_lock_path(self.paths, ACCOUNT)
        path.write_text("{}", encoding="utf-8")
        old = time.time() - 2 * worker.LOCK_STALE_S
        os.utime(str(path), (old, old))  # old enough to take over, could its holder be told
        path.chmod(0)
        try:
            for at in (1000.0, 2000.0):
                self.work(runner=ScriptedRunner([]), clock=lambda: at)
        finally:
            path.chmod(0o600)
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "lock-denied")
        self.assertEqual(len(self.pending()), 1)  # kept as held, never claimed
        self.assertEqual(worker.lock_problem(self.conn, ACCOUNT), ("lock-denied", 1000.0))
        for command in (["status"], ["queue", "--json"]):
            out = io.StringIO()
            self.assertEqual(cli.main(command, self.sealed, out), 0)
            shown = json.loads(out.getvalue())
            self.assertEqual(shown["locking"]["reason"] if "locking" in shown
                             else shown["lock_reason"], "lock-denied")
        # Repaired: a worker that takes the account lock clears it, though no slot is free.
        busy = [worker.acquire_slot(self.paths, name, 2) for name in ("other-a", "other-b")]
        try:
            self.work(runner=ScriptedRunner([]))
        finally:
            for slot in busy:
                if slot is not None:
                    slot.release()
        self.assertEqual(self.events("worker-finished")[-1]["reason"], "no-slot")
        self.assertIsNone(worker.lock_problem(self.conn, ACCOUNT))

    def test_a_lock_problem_is_kept_and_cleared_per_account(self):
        worker.note_os_lock(self.conn, "a", "lock-denied", 1000.0)
        worker.note_os_lock(self.conn, "b", None)  # b's worker takes its own lock
        self.assertEqual(worker.lock_problem(self.conn, "a"), ("lock-denied", 1000.0))
        self.assertIsNone(worker.lock_problem(self.conn, "b"))
        worker.note_os_lock(self.conn, "a", None)
        self.assertIsNone(worker.lock_problem(self.conn, "a"))
        # The store-wide record of an earlier version counts for every account until one
        # takes its lock.
        db.meta_set(self.conn, "os-lock-failed", "500.0")
        self.assertEqual(worker.lock_problem(self.conn, "a"), ("os-lock-failed", 500.0))
        worker.note_os_lock(self.conn, "b", None)
        self.assertIsNone(worker.lock_problem(self.conn, "a"))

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
        with patch_shared(worker, "load_config", side_effect=RuntimeError("x")):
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

    def test_an_unscrubbed_session_of_a_second_folder_bills_that_folder_s_login(self):
        folder = self.env.home / ".claude-a"
        env, log = self.stub("success", [SCREEN_EMPTY])
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", None)
        account = accounts.resolve_account(
            env, str(folder / "projects" / "slug" / "session.jsonl"), self.env.home)
        self.enqueue(account=account.key)
        self.work(accounts.worker_env(env, account), account=account.key)
        self.assertEqual(self.stub_calls(log)[0]["CLAUDE_CONFIG_DIR"], str(folder))

    def test_a_store_is_made_private_before_anything_is_written(self):
        fresh = store_paths(self.env.home / "fresh-store")
        fresh.root.mkdir(mode=0o755)  # made by its hook, marked; the worker completes it
        fresh.marker.write_text("claudalyst store\n", encoding="utf-8")
        self.assertEqual(worker.run_worker(fresh, self.sealed, ACCOUNT), 0)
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
