import dataclasses
import time
import unittest
from unittest.mock import patch

from claudalyst import db, items, jobs, polish, worker
from claudalyst.identity import resolve_repo
from tests.helpers import ScriptedRunner, temp_env
from tests.test_items import make, stored


class PolishTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.paths = self.env.paths
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.repo = resolve_repo(str(self.env.home))
        self.runner = ScriptedRunner([{"learnings": [{"index": 0, "title": "Release checklist",
                                                       "description": "Check the package before release."}]}])

    def queued(self, kind="rule", attempts=0, **fields):
        item = make(kind, repos=[self.repo.id], **fields)
        items.put(self.conn, item)
        job = jobs.Job(jobs.new_job_id(), polish.KIND, "default", self.repo.root, self.repo.id,
                       "", attempts=attempts, payload={"items": {item.id: item.revision}})
        jobs.enqueue(self.paths, job)
        return item

    def work(self):
        worker.run_worker(self.paths, self.env.env, "default", runner=self.runner)

    def assert_deferred(self, item):
        self.assertEqual(stored(self.conn, item.id), item)
        [(state, pending)] = jobs.queued_jobs(self.paths, "default")
        self.assertEqual(state, "pending")
        self.assertEqual(pending.attempts, worker.MAX_RETRIES)
        self.assertGreater(pending.not_before, time.time())

    def test_unreadable_config_defers_before_model(self):
        item = self.queued(attempts=worker.MAX_RETRIES)
        self.paths.config.mkdir()
        self.work()
        self.assertFalse(self.runner.calls)
        self.assert_deferred(item)
        self.assertEqual(db.runs_since(self.conn, "default", 0), 0)

    def test_unreadable_config_defers_before_commit(self):
        item = self.queued(attempts=worker.MAX_RETRIES)
        respond = self.runner.run

        def lose_config(*args, **kwargs):
            self.paths.config.write_bytes(b'{"exclude_globs":')
            return respond(*args, **kwargs)

        with patch.object(self.runner, "run", side_effect=lose_config):
            self.work()
        self.assertTrue(self.runner.calls)
        self.assert_deferred(item)
        self.assertEqual(db.runs_since(self.conn, "default", 0), 1)

    def test_invalid_config_cannot_authorize_a_fill(self):
        item = self.queued(attempts=worker.MAX_RETRIES)
        self.paths.config.write_bytes(b"[]")
        self.work()
        self.assertFalse(self.runner.calls)
        self.assert_deferred(item)

    def test_foreign_skill_is_skipped_even_if_already_queued(self):
        item = self.queued("skill", created_by_claudalyst=False)
        self.work()
        self.assertFalse(self.runner.calls)
        self.assertFalse(polish.eligible(item))
        self.assertEqual(stored(self.conn, item.id), item)

    def test_title_only_skill_fill_archives_and_refreshes_mirror(self):
        item = self.queued("skill")
        items.queue_files(self.conn, item)
        items.do_files(self.conn, self.paths)
        previous = (self.paths.skills / item.id / "SKILL.md").read_bytes()
        self.work()
        updated = stored(self.conn, item.id)
        self.assertTrue(updated.title)
        self.assertEqual(updated.description, item.description)
        self.assertTrue(items.mirror_current(self.paths, updated))
        archive = self.paths.archive / item.id / str(item.version) / "SKILL.md"
        self.assertEqual(archive.read_bytes(), previous)

    def test_fill_preserves_title_equal_to_rule_opening(self):
        item = self.queued(title="Run tests", text="Run tests: validate release packages.")
        self.work()
        updated = stored(self.conn, item.id)
        self.assertTrue(updated.description)
        self.assertEqual(updated.title, item.title)

    def test_a_learning_edited_while_queued_is_filled_when_selected_again(self):
        item = make(repos=[self.repo.id])
        items.put(self.conn, item)
        polish.enqueue(self.paths, "default", self.repo, [stored(self.conn, item.id)])
        items.put(self.conn, dataclasses.replace(stored(self.conn, item.id), why="catches breakage before review"))
        self.assertEqual(polish.enqueue(self.paths, "default", self.repo, [stored(self.conn, item.id)]), 1)
        self.work()
        self.assertEqual(stored(self.conn, item.id).title, "Release checklist")
