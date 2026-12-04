"""Lessons of a workspace session are filed under the repository they worked in."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from claudalyst import db, deliver, items, pipeline
from claudalyst.identity import Repo, resolve_repo
from claudalyst.target import Owners, route
from claudalyst.transcript import Event
from tests.fixtures.sessions import CORRECTION, SessionBuilder
from claudalyst.worker import loop
from tests.helpers import fake_repo, temp_env
from tests.test_pipeline_transcript import stamp
from tests.pipeline_support import (PausingRunner, PipelineCase, candidate, create_op,
                                    screen_answer, write_answer)

APP = Repo("app-id", "remote", "/work/app", "/work/app", None)
API = Repo("api-id", "remote", "/work/api", "/work/api", None)


def owner(path):
    """The repository of a path as git would name it: /work/app and /work/api only."""
    return next((r for r in (APP, API) if path == r.root or path.startswith(r.root + "/")), None)


def user(cwd="/work"):
    return Event("user", None, src="typed", cwd=cwd)


def edit(path, cwd="/work"):
    return Event("edit", None, path=path, cwd=cwd)


def say(cwd):
    return Event("assistant", None, text="ok", cwd=cwd)


class RouteTest(unittest.TestCase):
    def pick(self, events, cited=(2,)):
        numbers = {n + 1: i for n, i in enumerate(i for i, e in enumerate(events) if e.kind == "user")}
        found = route(events, numbers, list(cited), owner)
        return found.root.rsplit("/", 1)[-1] if found else None

    def test_the_files_edited_around_the_correction_decide(self):
        events = [user(), edit("/work/app/x.py"), user(), edit("/work/app/y.py"), user()]
        self.assertEqual(self.pick(events), "app")

    def test_edits_in_two_repositories_or_outside_them_keep_the_workspace(self):
        two = [user(), edit("/work/app/x.py"), user(), edit("/work/api/y.py"), user()]
        root = [user(), edit("/work/notes.md"), user(), edit("/work/app/y.py"), user()]
        self.assertIsNone(self.pick(two))
        self.assertIsNone(self.pick(root))

    def test_without_edits_the_working_folders_decide(self):
        inside = [user(), say("/work/api"), user("/work/api"), say("/work/api"), user("/work/api")]
        moved = [user(), say("/work"), user("/work/api"), say("/work/api"), user()]
        self.assertEqual(self.pick(inside), "api")
        self.assertIsNone(self.pick(moved))  # part of the exchange ran at the workspace itself

    def test_each_cited_exchange_must_agree(self):
        events = [user(), edit("/work/app/x.py"), user(), say("/work"), user(),
                  say("/work/api"), user("/work/api"), say("/work/api"), user()]
        self.assertIsNone(self.pick(events, cited=(1, 4)))  # edits in app, work only in api
        self.assertEqual(self.pick(events, cited=(1,)), "app")
        self.assertEqual(self.pick(events, cited=(4,)), "api")

    def test_only_the_cited_exchange_counts(self):
        events = [user(), edit("/work/api/z.py"), user(), edit("/work/app/x.py"), user(),
                  edit("/work/app/y.py"), user()]
        self.assertEqual(self.pick(events, cited=(3,)), "app")
        self.assertIsNone(self.pick(events, cited=(9,)))  # a line not in the segment

    def test_owners_resolve_each_folder_once_within_their_limits(self):
        calls = []

        def git(cwd, *args, timeout=0.0):
            calls.append(cwd)
            return None  # outside Git
        owners = Owners(0.1, 10.0, git=git, max_folders=1)
        here = str(Path(__file__).parent)
        self.assertIsNone(owners(here + "/gone/deeper/file.py"))  # its nearest folder that exists
        self.assertIsNone(owners(here + "/other.py"))
        self.assertEqual(calls, [here])
        self.assertIsNone(owners("relative/path.py"))
        self.assertIsNone(owners(str(Path(__file__).parent.parent / "claudalyst" / "x.py")))
        self.assertEqual(calls, [here])  # over the folder limit: not resolved


class WorkspaceFilingTest(PipelineCase):
    def setUp(self):
        super().setUp()
        self.work = self.env.home / "work"
        self.app = fake_repo(self.work / "app", remote="https://example.test/org/app.git")
        self.repo = resolve_repo(str(self.work))  # the session's start folder, outside Git
        self.app_id = resolve_repo(str(self.app)).id

    def session_in_app(self):
        b = SessionBuilder(str(self.work))
        b.user("open the app and write a helper that lists the config files")
        b.cwd = str(self.app)
        b.say("I will use os.path.join to build each path.")
        b.edit("src/files.py")
        b.user(CORRECTION)
        b.say("Understood, I switched the helper to pathlib.")
        b.edit("src/files.py")
        b.user("good, now add a test for it")
        b.say("Added the test.")
        return b

    def run_job(self, builder):
        path = self.session(builder)
        n = self.line_of(path, CORRECTION)
        deps = self.deps([screen_answer(candidate(CORRECTION, [n])), write_answer(create_op())])
        return pipeline.process_job(self.job(builder, path, cwd=str(self.work)), deps)

    def test_a_lesson_about_a_repository_is_filed_there(self):
        self.run_job(self.session_in_app())
        [rule] = items.in_scope(self.conn, self.app_id, kind="rule")
        self.assertEqual((rule.origin_repo, rule.repos), (self.app_id, [self.app_id]))
        self.assertEqual(items.in_scope(self.conn, self.repo.id, kind="rule"), [])
        self.assertEqual([r.root for r in self.materialized], [str(self.app)])
        self.assertTrue(items.segment_applied(self.conn, items.evidence_for(self.conn, rule.id)[0].segment_ref))

    def test_a_paused_repository_gets_nothing_and_the_workspace_does_not_take_it(self):
        with db.transaction(self.conn):
            db.repo_insert_if_absent(self.conn, db.RepoRow(id=self.app_id, kind="remote",
                                                          identity="example.test/org/app",
                                                          root=str(self.app), common_dir=None))
        self.conn.execute("UPDATE repos SET paused = 1 WHERE id = ?", (self.app_id,))
        self.run_job(self.session_in_app())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        self.assertIn("target-paused", json.dumps(self.log_records()))


    def test_a_pause_of_the_repository_that_ended_still_keeps_what_it_covered(self):
        builder = self.session_in_app()
        when = 1_700_000_150.0
        for row in builder.rows:
            row["timestamp"] = stamp(when)
        db.session_seen(self.conn, builder.session_id, "t.jsonl", self.repo.id, "default",
                        when - 150)
        db.pause_begin(self.conn, self.app_id, lambda: (when - 50, None))
        db.pause_end(self.conn, self.app_id, lambda: (when + 50, None))
        self.run_job(builder)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        self.assertIn("target-paused", json.dumps(self.log_records()))


    def test_a_repository_paused_while_its_group_runs_leaves_the_others_to_finish(self):
        b = SessionBuilder(str(self.work))
        b.user("keep the workspace notes short and plain, one line per decision")
        b.say("Noted.")
        b.user("now open the app and write a helper that lists the config files")
        b.cwd = str(self.app)
        b.say("I will use os.path.join to build each path.")
        b.edit("src/files.py")
        b.user(CORRECTION)
        b.say("Understood, I switched the helper to pathlib.")
        b.edit("src/files.py")
        b.user("good, now add a test for it")
        b.say("Added the test.")
        path = self.session(b)
        notes = "keep the workspace notes short and plain, one line per decision"
        answers = [screen_answer(candidate(notes, [self.line_of(path, notes)], title="Short notes"),
                                 candidate(CORRECTION, [self.line_of(path, CORRECTION)])),
                   write_answer(create_op()),
                   write_answer(create_op(text="Keep workspace notes to one line per decision, "
                                               "because they are read in passing."))]
        deps = self.deps([])
        deps.runner = PausingRunner(answers, lambda: self.conn.execute(
            "UPDATE repos SET paused = 1 WHERE id = ?", (self.app_id,)))
        pipeline.process_job(self.job(b, path, cwd=str(self.work)), deps)
        self.assertEqual(items.in_scope(self.conn, self.app_id, kind="rule"), [])
        [own] = items.in_scope(self.conn, self.repo.id, kind="rule")
        self.assertIn("workspace notes", own.text)
        self.assertIn("target-paused", json.dumps(self.log_records()))


    def test_a_repository_excluded_while_its_group_runs_gets_nothing(self):
        b = SessionBuilder(str(self.work))
        b.user("keep the workspace notes short and plain, one line per decision")
        b.say("Noted.")
        b.user("now write a helper in the app that lists the config files")
        b.say("I will use os.path.join to build each path.")
        b.edit(str(self.app / "src/files.py"))
        b.user(CORRECTION)
        b.say("Understood, I switched the helper to pathlib.")
        b.edit(str(self.app / "src/files.py"))
        b.user("good, now add a test for it")
        b.say("Added the test.")
        path = self.session(b)
        notes = "keep the workspace notes short and plain, one line per decision"
        answers = [screen_answer(candidate(notes, [self.line_of(path, notes)], title="Short notes"),
                                 candidate(CORRECTION, [self.line_of(path, CORRECTION)])),
                   write_answer(create_op()),
                   write_answer(create_op(text="Keep workspace notes to one line per decision, "
                                               "because they are read in passing."))]
        deps = self.deps([])
        deps.runner = PausingRunner(answers, lambda: self.env.paths.config.write_text(
            json.dumps({"exclude_globs": [str(self.app)]}), encoding="utf-8"))
        pipeline.process_job(self.job(b, path, cwd=str(self.work)), deps)
        self.assertEqual(items.in_scope(self.conn, self.app_id, kind="rule"), [])
        [own] = items.in_scope(self.conn, self.repo.id, kind="rule")
        self.assertIn("workspace notes", own.text)
        self.assertIn("target-excluded", json.dumps(self.log_records()))


    def test_a_pause_of_the_job_repository_stops_a_routed_group(self):
        builder = self.session_in_app()
        path = self.session(builder)
        db.session_seen(self.conn, builder.session_id, "t.jsonl", "recorded-elsewhere",
                        "default", 1.0)
        n = self.line_of(path, CORRECTION)
        deps = self.deps([])
        deps.runner = PausingRunner([screen_answer(candidate(CORRECTION, [n])),
                                     write_answer(create_op())],
                                    lambda: self.conn.execute(
                                        "UPDATE repos SET paused = 1 WHERE id = ?",
                                        (self.repo.id,)))
        pipeline.process_job(self.job(builder, path, cwd=str(self.work)), deps)
        self.assertEqual(items.in_scope(self.conn, self.app_id, kind="rule"), [])


class SiblingFilingTest(PipelineCase):
    def test_a_lesson_taught_in_a_neighboring_repository_is_filed_there(self):
        other = fake_repo(self.env.home / "other", remote="https://example.test/org/other.git")
        b = SessionBuilder(str(self.proj))
        b.user("switch to the other repository and write a helper that lists the config files")
        b.cwd = str(other)
        b.say("I will use os.path.join to build each path.")
        b.edit("src/files.py")
        b.user(CORRECTION)
        b.say("Understood, I switched the helper to pathlib.")
        b.edit("src/files.py")
        b.user("good, now add a test for it")
        b.say("Added the test.")
        path = self.session(b)
        n = self.line_of(path, CORRECTION)
        deps = self.deps([screen_answer(candidate(CORRECTION, [n])), write_answer(create_op())])
        pipeline.process_job(self.job(b, path), deps)
        other_id = resolve_repo(str(other)).id
        [rule] = items.in_scope(self.conn, other_id, kind="rule")
        self.assertEqual(rule.origin_repo, other_id)
        self.assertEqual(self.rules(), [])

    def test_a_lesson_in_its_own_repository_stays(self):
        builder, path, job, deps, quote = self.correction_run([])
        n = self.line_of(path, quote)
        deps = self.deps([screen_answer(candidate(quote, [n])), write_answer(create_op())])
        pipeline.process_job(job, deps)
        self.assertEqual(len(self.rules()), 1)
        self.assertNotIn("candidates-routed", self.log_text())


class DeliveryTest(unittest.TestCase):
    def test_a_checkout_that_took_over_the_path_gets_nothing(self) -> None:
        with temp_env() as t:
            root = fake_repo(t.home / "app", remote="https://example.com/org/app.git")
            here = resolve_repo(str(root))
            deps = SimpleNamespace(cfg=None, paths=None, conn=None, home=str(t.home))  # type: Any
            job = SimpleNamespace(env_tag="os:linux")  # type: Any
            materialize = loop._delivery(deps, job, "acct")
            with mock.patch.object(loop, "_current_choices"), \
                    mock.patch.object(deliver, "deliver_safely") as delivered:
                materialize(Repo("before-id", "remote", here.identity, here.root, None))
                delivered.assert_not_called()
                materialize(here)
                delivered.assert_called_once()


if __name__ == "__main__":
    unittest.main()
