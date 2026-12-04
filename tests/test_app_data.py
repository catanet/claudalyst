import io
import json
import shlex
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from claudalyst import cli, db, explain, hook, items, jobs, polish, review, worker
from claudalyst.app import data, screens
from claudalyst.app.ui import ScriptedUi
from claudalyst.identity import Repo
from tests.helpers import patch_shared, temp_env
from tests.test_items import make, stored
from tests.test_jobs import make_job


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
        self.assertEqual([row.id for row in data.item_rows(self.ctx, "all", "updated")], [local.id])
        self.assertEqual([row.id for row in data.item_rows(self.ctx, "removed", "updated")], [shared.id])
        self.assertEqual(data.item_detail(self.ctx, shared.id)["removal_scope"], self.repo.id)
        items.tombstone(self.conn, shared, None)
        self.assertIsNone(data.item_detail(self.ctx, shared.id)["removal_scope"])

    def test_plain_folder_shows_and_counts_its_own_learnings(self):
        items.put(self.conn, make(user_scope=True))
        items.put(self.conn, make(repos=[self.repo.id], origin_repo=self.repo.id))
        shown = data.item_rows(self.ctx, "all", "updated")
        self.assertEqual(len(shown), 2)
        self.assertEqual(data.home(self.ctx, queue_view=data.queue(self.ctx, 0.0))["new"], 2)
        self.assertEqual(hook._notice(self.conn, [self.repo.id], True),
                         "2 new or changed since the last review (run claudalyst)")

    def test_the_install_command_quotes_a_folder_a_shell_would_split(self):
        home = self.env.home
        plain, spaced = str(home / ".claude-work"), str(home / ".claude work")
        self.assertEqual(data._install_command(plain, home),
                         "CLAUDE_CONFIG_DIR=~/.claude-work claude plugin install claudalyst@claudalyst")
        self.assertEqual(shlex.split(data._install_command(spaced, home))[0],
                         "CLAUDE_CONFIG_DIR=" + spaced)

    def test_home_notes_a_claude_code_folder_no_session_has_run_from(self):
        home = data.home(self.ctx, queue_view=data.queue(self.ctx, 0.0))
        self.assertEqual(home["unseen_folder"], "~/.claude")
        self.assertEqual(home["install_command"], "claude plugin install claudalyst@claudalyst")
        self.assertIn(home["install_command"], "\n".join(screens.unseen_folder_lines(home)))
        db.session_seen(self.conn, "s1", "/t.jsonl", self.repo.id, "default", 1.0)
        home = data.home(self.ctx, queue_view=data.queue(self.ctx, 0.0))
        self.assertIsNone(home["unseen_folder"])
        self.assertEqual(screens.unseen_folder_lines(home), [])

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

    def test_queue_reads_the_wait_and_the_credits_pause_from_one_state(self):
        until = 4102444800.0  # far ahead
        real = worker.held_until

        def paused_meanwhile(paths, conn, *args, **kwargs):
            with closing(self.env.conn()) as writer, db.transaction(writer):
                # A worker commits a pause after the wait was read.
                db.meta_set(writer, worker._hold_key("default"), repr(until))
            return real(paths, conn, *args, **kwargs)

        with patch.object(worker, "held_until", side_effect=paused_meanwhile):
            view = data.queue(self.ctx, 10000)
        self.assertEqual((view.cooldown, view.held), (0.0, None))
        self.assertEqual(data.queue(self.ctx, 10000).held, until)  # the next look shows it

    def test_run_skips_a_job_it_cannot_move_and_makes_the_rest_due(self):
        later = time.time() + 3 * 86400
        for key in ("stuck", "free"):
            jobs.enqueue(self.env.paths, make_job(key, account="default", not_before=later))
        hold = jobs._hold_publish

        def busy(target):
            if target.name.startswith("stuck"):
                raise OSError("the queue's publish lock is busy")
            return hold(target)

        with patch.object(jobs, "_hold_publish", side_effect=busy):
            self.assertEqual(data.run_now(self.ctx), 1)
        free = jobs.find_queued(self.env.paths, "free")
        assert free is not None
        self.assertLess(free.not_before, later)

    def test_run_sets_aside_a_damaged_job_and_makes_the_rest_due(self):
        later = time.time() + 3 * 86400
        for key in ("damaged", "sound"):
            jobs.enqueue(self.env.paths, make_job(key, account="default", not_before=later))
        own = jobs._own

        def damaged_after_the_scan(path, folder=None):
            held = own(path, folder)
            if held is not None and path.name == "damaged.json":
                held.write_text("{", encoding="utf-8")
            return held

        with patch.object(jobs, "_own", side_effect=damaged_after_the_scan):
            self.assertEqual(data.run_now(self.ctx), 1)
        sound = jobs.find_queued(self.env.paths, "sound")
        assert sound is not None
        self.assertLess(sound.not_before, later)
        self.assertEqual(len(list(self.env.paths.jobs_bad.iterdir())), 1)

    def test_a_refused_retry_makes_no_earlier_part_due(self):
        later = time.time() + 3 * 86400
        for key, offset, owner in (("first", 0, "other"), ("second", 100, "default"),
                                   ("third", 200, "default")):
            jobs.enqueue(self.env.paths, make_job(key, account=owner, session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        with self.assertRaises(review.Refused) as caught:
            data.retry(self.ctx, "third")
        self.assertEqual(caught.exception.code, "earlier-elsewhere")
        self.assertTrue(all(job.not_before == later
                            for _, job in jobs.queued_jobs(self.env.paths, None)))
