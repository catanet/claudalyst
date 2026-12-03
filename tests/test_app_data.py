import io
import json
import sqlite3
import unittest
from unittest.mock import patch

from claudalyst import cli, db, explain, items, jobs, polish
from claudalyst.app import data, screens
from claudalyst.app.ui import ScriptedUi
from claudalyst.identity import Repo
from tests.helpers import patch_shared, temp_env
from tests.test_items import make, stored


class AppDataTest(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.ctx = cli._Context(self.env.env)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        folder = str(self.env.home)
        self.repo = Repo("plain-folder", "path", folder, folder, None, git_top=False)
        for stub in (patch.object(cli, "_cwd", return_value=folder),
                     patch_shared(cli, "resolve_repo", return_value=self.repo)):
            stub.start()
            self.addCleanup(stub.stop)

    def test_plain_folder_honors_its_removal_of_an_everywhere_rule(self):
        shared = make(user_scope=True)
        local = make(repos=[self.repo.id])
        for item in (shared, local):
            items.put(self.conn, item)
        items.tombstone(self.conn, shared, self.repo.id)
        self.assertEqual(data.item_rows(self.ctx, "all", "updated"), [])
        self.assertEqual([row.id for row in data.item_rows(self.ctx, "removed", "updated")], [shared.id])
        self.assertEqual(data.item_detail(self.ctx, shared.id)["removal_scope"], self.repo.id)
        items.tombstone(self.conn, shared, None)
        self.assertIsNone(data.item_detail(self.ctx, shared.id)["removal_scope"])

    def test_empty_rule_title_displays_first_clause_without_saving_it(self):
        rule = make(user_scope=True, text="Run tests. Check coverage.")
        items.put(self.conn, rule)
        self.assertEqual(data.item_rows(self.ctx, "all", "updated")[0].title, db.derive_title(rule.text))
        self.assertEqual(data.item_detail(self.ctx, rule.id)["title"], db.derive_title(rule.text))
        self.assertEqual(stored(self.conn, rule.id).title, "")

    def test_skill_body_and_supporting_files_reach_show_and_browse(self):
        skill = make("skill", repos=[self.repo.id], files={"example.py": "if ready:\n\trun()"})
        items.put(self.conn, skill)
        repo = Repo(self.repo.id, "path", self.repo.root, self.repo.root, None)
        with patch_shared(cli, "resolve_repo", return_value=repo):
            out = io.StringIO()
            self.assertEqual(cli.main(["show", skill.id, "--json"], self.env.env, out), 0)
            detail = json.loads(out.getvalue())
            self.assertEqual(detail["text"], skill.body)
            self.assertEqual(detail["files"], skill.files)
            plain = io.StringIO()
            self.assertEqual(cli.main(["show", skill.id], self.env.env, plain), 0)
            ui = ScriptedUi(["back"])
            screens.item(ui, self.ctx, skill.id)
        for shown in (plain.getvalue(), ui.buffer.getvalue()):
            for content in [skill.description, skill.body, *skill.files, *skill.files.values()]:
                self.assertIn(content.expandtabs(), shown)

    def test_show_lists_evidence_dates_without_printing_private_quotes(self):
        rule = make(user_scope=True)
        items.put(self.conn, rule)
        quote = "Use the shared test fixture."
        items.add_evidence(self.conn, rule.id, items.Evidence("session", "segment", quote, 100000))
        date = data.item_detail(self.ctx, rule.id)["dates"][0]
        out = io.StringIO()
        self.assertEqual(cli.main(["show", rule.id], self.env.env, out), 0)
        self.assertIn(date, [line.strip() for line in out.getvalue().splitlines()])
        self.assertNotIn(quote, out.getvalue())

    def test_damaged_fill_job_remains_visible_to_queue_and_run_now(self):
        job = jobs.Job(jobs.new_job_id(), polish.KIND, "default", self.repo.root, self.repo.id, "",
                       payload={"items": 3})
        jobs.enqueue(self.env.paths, job)
        [row] = data.queue(self.ctx, job.created).rows
        self.assertEqual((row["id"], row["items"]), (job.id, 0))
        self.assertEqual(row["description"], explain.reason("bad-payload"))
        self.assertEqual(data.run_now(self.ctx), 1)

    def test_queue_reads_only_recent_or_queued_runs(self):
        now = 10000
        job = jobs.Job(jobs.new_job_id(), "merge", "default", self.repo.root, self.repo.id, "",
                       not_before=now + 5)
        jobs.enqueue(self.env.paths, job)
        old = "old-unqueued"
        for start, key in enumerate([old, job.id] + ["recent-%d" % n for n in range(cli.RECENT_RUNS)]):
            db.run_started(self.conn, key, job.account, job.repo_id, start)
            db.run_finished(self.conn, key, "failed", "RunnerTimeout", start + 1)

        fetched = set()

        def track(cursor, values):
            row = sqlite3.Row(cursor, values)
            if "job_id" in row.keys():
                fetched.add(row["job_id"])
            return row

        reader = self.env.conn()
        reader.row_factory = track
        with patch.object(self.ctx, "connect", return_value=reader):
            view = data.queue(self.ctx, now)
        self.assertNotIn(old, fetched)
        self.assertIn(explain.reason("RunnerTimeout"), view.rows[0]["description"])
