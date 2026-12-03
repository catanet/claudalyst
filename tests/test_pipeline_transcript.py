"""Tests for how the pipeline reads a transcript's state and honors a pause."""

import dataclasses
import datetime
import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from typing import Any, List
from unittest import mock

from claudalyst import cli, db, items, jobs, materialized, pipeline, transcript, worker
from claudalyst.config import Config, Limits
from claudalyst.identity import resolve_repo
from claudalyst.runner import CliRunner
from claudalyst.schemas import SCREEN_SCHEMA, WRITE_SCHEMA
from tests.fixtures.sessions import SessionBuilder, control_correction
from tests.helpers import ScriptedRunner, fake_repo, fake_worktree, stub_env
from tests.pipeline_support import (PausingRunner, PipelineCase, REMOTE, REQUEST, SKILL_BODY,
                                    candidate, create_op, procedure, screen_answer, skill_op,
                                    write_answer)


class TranscriptStateTest(PipelineCase):
    def test_missing_transcript_is_a_failure_so_the_job_is_retried(self):
        builder, _ = control_correction(str(self.proj))
        job = self.job(builder, self.folder / "gone.jsonl", end=100)
        deps = self.deps([])
        with self.assertRaises(FileNotFoundError) as caught:
            pipeline.process_job(job, deps)
        self.assertNotIsInstance(caught.exception, pipeline.CheckoutMissing)  # it counts
        self.assertEqual(self.ledger_rows(), 0)
        self.assertEqual(self.runner.calls, [])

    def test_a_transcript_removed_during_the_parse_is_a_failure(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        job = self.job(builder, path)
        deps = self.deps([])
        with mock.patch.object(pipeline, "parse", side_effect=FileNotFoundError("gone")):
            with self.assertRaises(FileNotFoundError):
                pipeline.process_job(job, deps)
        self.assertEqual(self.ledger_rows(), 0)

    def test_a_job_without_a_transcript_path_is_still_skipped(self):
        builder, _ = control_correction(str(self.proj))
        job = dataclasses.replace(self.job(builder, self.folder / "x.jsonl", end=100),
                               transcript_path=None)
        results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-missing")])

    def test_shrunk_transcript_is_skipped_and_ledger_resets_to_the_start(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_commit(self.conn, builder.session_id, size + 500, "rec")
        deps = self.deps([])
        job = self.job(builder, path, start=size + 500, end=size + 900)
        results = pipeline.process_job(job, deps)
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-shrank")])
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (0, 0))
        self.assertIsNone(entry.record_id)
        self.assertEqual(self.runner.calls, [])

    def test_a_shrunk_transcript_restarts_past_the_paused_bytes_it_still_holds(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_skip(self.conn, builder.session_id, size + 500)  # skipped while paused
        job = self.job(builder, path, start=size + 500, end=size + 900)
        results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-shrank")])
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (size, size))

    def test_a_transcript_shorter_than_the_ranges_end_shrank_and_none_of_it_is_read(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)  # replaced while paused by a file shorter than the range
        size = transcript.complete_size(path)
        db.ledger_skip_shorter(self.conn, builder.session_id, size)  # as the resume found it
        job = self.job(builder, path, start=0, end=size + 500)  # queued before the pause
        results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-shrank")])
        self.assertEqual(self.runner.calls, [])
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (size, size))

    def test_a_transcript_shorter_than_what_was_queued_shrank_for_an_older_range(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)  # replaced while paused by a file shorter than the queue
        size = transcript.complete_size(path)
        db.ledger_mark_enqueued(self.conn, builder.session_id, size + 500)  # a later range
        db.ledger_skip_shorter(self.conn, builder.session_id, size)  # as the resume found it
        job = self.job(builder, path, start=0, end=size)  # queued first, fits the shorter file
        results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-shrank")])
        self.assertEqual(self.runner.calls, [])
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (size, size))

    def test_a_stretch_a_resume_skips_while_the_ledger_is_reset_is_never_queued(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)  # replaced while paused by a file shorter than the queue
        sid = builder.session_id
        db.ledger_mark_enqueued(self.conn, sid, transcript.complete_size(path) + 500)
        real = db.ledger_skipped_within
        inner = []  # type: List[bool]

        def resumed_meanwhile(conn, session_id, size):
            floor = real(conn, session_id, size)
            if not inner:  # a resume would commit the paused stretch it measured here
                with closing(self.env.conn(busy_timeout=0.05)) as other:
                    try:
                        with db.transaction(other):
                            cli._end_paused_period(other, sid, path, self.env.paths)
                        inner.append(True)
                    except sqlite3.OperationalError as exc:
                        if not db.is_busy(exc):  # only the held write lock counts
                            raise
                        inner.append(False)
            return floor

        job = self.job(builder, path, start=0, end=transcript.complete_size(path) + 500)
        with mock.patch.object(db, "ledger_skipped_within", side_effect=resumed_meanwhile):
            results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([r.reason for r in results], ["transcript-shrank"])
        self.assertEqual(inner, [False])  # held off until the reset is written
        with db.transaction(self.conn):
            cli._end_paused_period(self.conn, sid, path, self.env.paths)
        self.assertEqual(db.ledger_get(self.conn, sid).enqueued_offset,
                         transcript.complete_size(path))

    def test_a_resume_never_skips_a_range_a_capture_published_before_its_commit(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        end = transcript.complete_size(path)
        first = self.job(builder, path, start=0, end=end // 2,
                         id=jobs.segment_job_id(sid, 0))  # published, its ledger write lost
        jobs.enqueue(self.env.paths, first)
        with db.transaction(self.conn):
            cli._end_paused_period(self.conn, sid, path, self.env.paths)
        self.assertEqual(db.ledger_reach(self.conn, sid), 0)  # the skip starts past it
        self.assertEqual(db.ledger_get(self.conn, sid).enqueued_offset, end)

    def test_a_resume_keeps_a_shorter_file_below_a_published_range_paused(self):
        """Below a range a capture published and stopped before recording, a file that
        replaced the transcript during the pause is kept paused for the shrink."""
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        end = transcript.complete_size(path)
        first = self.job(builder, path, start=0, end=end,
                         id=jobs.segment_job_id(sid, 0))  # published, its ledger write lost
        jobs.enqueue(self.env.paths, first)
        data = path.read_bytes()
        path.write_bytes(data[:data.find(b"\n") + 1])
        shorter = transcript.complete_size(path)
        with db.transaction(self.conn):
            cli._end_paused_period(self.conn, sid, path, self.env.paths)
        self.assertEqual(db.ledger_get(self.conn, sid).enqueued_offset, end)
        self.assertEqual(db.ledger_skipped_within(self.conn, sid, shorter), shorter)

    def test_a_record_unfinished_past_the_scan_cap_stops_the_job_with_the_ledger_untouched(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_mark_enqueued(self.conn, builder.session_id, size)
        job = self.job(builder, path)
        cap = 256
        with open(str(path), "ab") as handle:  # a record still being written, past the cap
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        deps = self.deps([])
        written = path.stat().st_mtime
        deps.clock = lambda: written  # just written, by the job's clock
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
            with self.assertRaises(transcript.UnfinishedRecord):
                pipeline.process_job(job, deps)
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (0, size))
        self.assertEqual(self.runner.calls, [])

    def test_a_shorter_transcript_still_written_past_the_scan_cap_shrank_before_it_regrows(self):
        cap = 256
        # Its unfinished last record ends short of what was queued, or runs on past it by more
        # than the cap: either way the shrink is seen now, before that record ends past it.
        for past in (False, True):
            with self.subTest(past=past):
                builder, _ = control_correction(str(self.proj))
                path = self.session(builder, "s%d.jsonl" % past)
                queued = transcript.complete_size(path)
                db.ledger_mark_enqueued(self.conn, builder.session_id, queued)
                data = path.read_bytes()  # an older job: more was queued after its range
                job = self.job(builder, path, start=0, end=data.find(b"\n") + 1,
                               id="job-%d" % past)
                generation = db.ledger_generation(self.conn, builder.session_id)
                cut = data.rfind(b"\n", 0, queued - 2 * cap) + 1  # the shorter file's line end
                opened = b'{"pad": "'
                pad = (queued + 2 * cap if past else queued - 1) - cut - len(opened)
                path.write_bytes(data[:cut] + opened + b"x" * pad)  # replaced, still written
                deps = self.deps([])
                written = path.stat().st_mtime
                deps.clock = lambda: written  # just written, by the job's clock
                with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
                    results = pipeline.process_job(job, deps)
                self.assertEqual([(r.status, r.reason) for r in results],
                                 [("skipped", "transcript-shrank")])
                entry = db.ledger_get(self.conn, builder.session_id)
                self.assertEqual((entry.offset, entry.enqueued_offset), (0, 0))
                self.assertGreater(db.ledger_generation(self.conn, builder.session_id),
                                   generation)
                self.assertEqual(self.runner.calls, [])

    def test_a_shrink_found_first_is_never_reset_when_the_check_under_the_lock_cannot_measure(
            self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_mark_enqueued(self.conn, builder.session_id, size + 500)
        job = self.job(builder, path, start=0, end=size + 500)
        generation = db.ledger_generation(self.conn, builder.session_id)
        with mock.patch.object(pipeline, "complete_size",
                               side_effect=[size, transcript.UnfinishedRecord()]):
            with self.assertRaises(transcript.UnfinishedRecord):
                pipeline.process_job(job, self.deps([]))
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (0, size + 500))
        self.assertEqual(db.ledger_generation(self.conn, builder.session_id), generation)

    def test_a_shrink_found_first_is_reset_when_the_file_grew_past_the_range_since(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_mark_enqueued(self.conn, builder.session_id, size + 500)
        job = self.job(builder, path, start=0, end=size + 500)
        generation = db.ledger_generation(self.conn, builder.session_id)
        # The shorter file's unfinished record ends past the range before the locked check.
        with mock.patch.object(pipeline, "complete_size", side_effect=[size, size + 600]):
            results = pipeline.process_job(job, self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results],
                         [("skipped", "transcript-shrank")])
        entry = db.ledger_get(self.conn, builder.session_id)
        self.assertEqual((entry.offset, entry.enqueued_offset), (0, 0))
        self.assertGreater(db.ledger_generation(self.conn, builder.session_id), generation)
        self.assertEqual(self.runner.calls, [])

    def test_a_capture_that_measures_a_grown_transcript_meanwhile_is_no_shrink(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_mark_enqueued(self.conn, builder.session_id, size)

        def capture_meanwhile(measured_path, *rest, **kw):
            measured = transcript.complete_size(measured_path, *rest, **kw)
            with open(str(measured_path), "ab") as handle:
                handle.write(b'{"type":"summary"}\n')
            db.ledger_mark_enqueued(self.conn, builder.session_id,
                                    transcript.complete_size(measured_path))
            return measured

        with mock.patch.object(pipeline, "complete_size", side_effect=capture_meanwhile):
            results = pipeline.process_job(self.job(builder, path), self.deps([screen_answer()]))
        self.assertNotIn("transcript-shrank", [r.reason for r in results])
        self.assertEqual(self.ledger_offset(builder), size)

    def test_an_inverted_range_over_a_file_that_is_not_shorter_changes_nothing(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        size = transcript.complete_size(path)
        db.ledger_commit(self.conn, builder.session_id, size, "rec")
        db.ledger_mark_enqueued(self.conn, builder.session_id, size)
        for start in (size - 10, size):
            with self.subTest(start=start):
                job = self.job(builder, path, start=start, end=start - 20)
                results = pipeline.process_job(job, self.deps([]))
                self.assertEqual([r.status for r in results], ["skipped"])
                entry = db.ledger_get(self.conn, builder.session_id)
                self.assertEqual((entry.offset, entry.enqueued_offset, entry.record_id),
                                 (size, size, "rec"))
                self.assertEqual(self.runner.calls, [])

    def test_partial_last_line_is_left_for_the_next_job(self):
        builder, _ = control_correction(str(self.proj))
        path = builder.write(self.folder / "partial.jsonl", partial_tail=True)
        complete = transcript.complete_size(path)
        self.assertLess(complete, path.stat().st_size)
        deps = self.deps([screen_answer()])
        pipeline.process_job(self.job(builder, path, end_offset=None), deps)
        self.assertEqual(self.ledger_offset(builder), complete)

    def test_paused_and_excluded_repositories_are_skipped_and_committed(self):
        pipeline.refresh_profile(self.conn, self.repo)
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        for name, cfg in (("paused", Config()),
                          ("excluded", dataclasses.replace(Config(), exclude_globs=("example.test/*",)))):
            with self.subTest(name=name):
                db.set_paused(self.conn, self.repo.id, name == "paused")
                deps = self.deps([], cfg)
                results = pipeline.process_job(self.job(builder, path), deps)
                self.assertEqual([(r.status, r.reason) for r in results], [("skipped", name)])
                self.assertEqual(self.runner.calls, [])
                self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))
                db.ledger_reset(self.conn, builder.session_id, 0)

    def test_a_new_exclusion_skips_the_job_before_sending_its_transcript(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        env, log = stub_env(self.env.env, "success", [screen_answer()])
        deps = dataclasses.replace(self.deps([]), runner=CliRunner(env, self.env.home))
        self.env.paths.config.write_text(json.dumps({"exclude_globs": [str(self.proj)]}), encoding="utf-8")
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertFalse(log.exists())
        self.assertEqual(results[-1].reason, "excluded")
        self.assertEqual(self.ledger_offset(builder), path.stat().st_size)

    def test_a_shrink_keeps_the_bytes_excluded_by_the_worker(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        lines = path.read_bytes().splitlines(keepends=True)
        start = len(lines[0])
        db.ledger_commit(self.conn, builder.session_id, start, None)
        job = self.job(builder, path, start=start)
        deps = self.deps([], cfg=Config(exclude_globs=(str(self.proj),)))
        pipeline.process_job(job, deps)
        self.assertEqual(db.ledger_skipped_within(self.conn, builder.session_id, start), 0)
        self.env.paths.config.unlink()
        path.write_bytes(b"".join(lines[:2]))
        pipeline.process_job(job, deps)
        self.assertEqual(self.ledger_offset(builder), path.stat().st_size)

    def test_exclusion_set_by_screen_stops_the_writer(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        def exclude():
            self.env.paths.config.write_text(json.dumps({"exclude_globs": [str(self.proj)]}), encoding="utf-8")
        runner = PausingRunner([self.screen_for(path), write_answer(create_op())], exclude, schema=SCREEN_SCHEMA)
        results = pipeline.process_job(self.job(builder, path), dataclasses.replace(self.deps([]), runner=runner))
        self.assertNotIn(WRITE_SCHEMA, [call["schema"] for call in runner.calls])
        self.assertEqual(results[-1].reason, "excluded")
        self.assertEqual(self.ledger_offset(builder), path.stat().st_size)

    def record_checkout(self, root):
        rows = materialized.Rows(self.conn, self.repo.id, str(root))
        rows.put(materialized.Row("item-1", "learned-x", "h", 1, {}, materialized.DONE))

    def test_a_missing_working_folder_with_no_other_checkout_is_a_missing_checkout(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        deps = self.deps([])
        job = self.job(builder, path, cwd=str(self.env.home / "deleted"))
        with self.assertRaises(pipeline.CheckoutMissing):
            pipeline.process_job(job, deps)
        self.assertEqual(self.ledger_rows(), 0)
        self.assertEqual(self.runner.calls, [])

    def test_a_removed_worktree_runs_against_another_recorded_checkout(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        tree = fake_worktree(self.proj, self.env.home / "tree")
        self.assertEqual(resolve_repo(str(tree)).id, self.repo.id)
        self.record_checkout(self.proj)
        shutil.rmtree(tree)
        deps = self.deps([screen_answer()])
        results = pipeline.process_job(self.job(builder, path, cwd=str(tree)), deps)
        self.assertNotEqual([r.reason for r in results], ["repo-missing"])
        self.assertTrue(self.runner.calls)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_job_run_against_another_checkout_still_skips_its_own_excluded_one(self):
        builder, _ = control_correction(str(self.proj))  # the session runs in an included one
        path = self.session(builder)
        tree = fake_worktree(self.proj, self.env.home / "tree")
        self.record_checkout(self.proj)
        shutil.rmtree(tree)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(tree),))
        results = pipeline.process_job(self.job(builder, path, cwd=str(tree)),
                                       self.deps([screen_answer()], cfg))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "excluded")])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_gone_checkout_below_an_excluded_folder_is_skipped_without_a_substitute(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        outer = self.env.home / "outer"
        cfg = dataclasses.replace(Config(), exclude_globs=(str(outer),))
        results = pipeline.process_job(self.job(builder, path, cwd=str(outer / "tree")),
                                       self.deps([screen_answer()], cfg))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "excluded")])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_gone_checkout_of_a_repository_excluded_by_identity_is_skipped(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        tree = fake_worktree(self.proj, self.env.home / "tree")
        self.record_checkout(self.proj)
        shutil.rmtree(tree)
        cfg = dataclasses.replace(Config(), exclude_globs=("example.test/*",))
        results = pipeline.process_job(self.job(builder, path, cwd=str(tree)),
                                       self.deps([screen_answer()], cfg))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "excluded")])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_checkout_excluded_by_its_path_never_runs_an_included_ones_job(self):
        tree = fake_worktree(self.proj, self.env.home / "tree")
        builder, _ = control_correction(str(tree))  # the session runs in the included one
        path = self.session(builder)
        self.record_checkout(self.proj)
        shutil.rmtree(tree)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(self.proj),))
        with self.assertRaises(pipeline.CheckoutMissing):
            pipeline.process_job(self.job(builder, path, cwd=str(tree)),
                                 self.deps([screen_answer()], cfg))
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger_offset(builder), 0)

    def test_an_included_checkout_runs_the_job_over_an_excluded_one(self):
        tree = fake_worktree(self.proj, self.env.home / "tree")
        builder, _ = control_correction(str(tree))
        path = self.session(builder)
        work = fake_worktree(self.proj, self.env.home / "work")
        for root in (self.proj, work):
            self.record_checkout(root)
        shutil.rmtree(tree)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(self.proj),))
        results = pipeline.process_job(self.job(builder, path, cwd=str(tree)),
                                       self.deps([screen_answer()], cfg))
        self.assertNotIn("excluded", [r.reason for r in results])
        self.assertTrue(self.runner.calls)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_checkout_below_an_excluded_folder_but_not_excluded_itself_runs_the_job(self):
        tree = fake_worktree(self.proj, self.env.home / "tree")
        builder, _ = control_correction(str(tree))
        path = self.session(builder)
        outer = self.env.home / "outer"
        outer.mkdir()
        work = fake_worktree(self.proj, outer / "work")  # git tells its top folder
        self.record_checkout(work)
        shutil.rmtree(tree)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(outer),))
        results = pipeline.process_job(self.job(builder, path, cwd=str(tree)),
                                       self.deps([screen_answer()], cfg))
        self.assertNotIn("excluded", [r.reason for r in results])
        self.assertTrue(self.runner.calls)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_recorded_checkout_of_another_repository_is_not_used(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        other = fake_repo(self.env.home / "other", remote="https://example.test/org/other.git")
        self.record_checkout(other)
        job = self.job(builder, path, cwd=str(self.env.home / "deleted"))
        with self.assertRaises(pipeline.CheckoutMissing):
            pipeline.process_job(job, self.deps([]))
        self.assertEqual(self.ledger_rows(), 0)

    def test_a_moved_clone_runs_against_the_recorded_root_of_its_repository(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        db.repo_insert_if_absent(self.conn, db.RepoRow(
            id=self.repo.id, kind=self.repo.kind, identity=self.repo.stored_identity,
            root=self.repo.stored_root, common_dir=self.repo.stored_common_dir))
        clone = fake_repo(self.env.home / "clone", remote="https://example.test/org/proj.git")
        self.assertEqual(resolve_repo(str(clone)).id, self.repo.id)
        clone.rename(self.env.home / "clone-away")
        results = pipeline.process_job(self.job(builder, path, cwd=str(clone)),
                                       self.deps([screen_answer()]))
        self.assertTrue(results)
        self.assertTrue(self.runner.calls)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_recorded_root_that_now_names_another_repository_is_not_used(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        other = fake_repo(self.env.home / "other", remote="https://example.test/org/other.git")
        db.repo_insert_if_absent(self.conn, db.RepoRow(
            id=self.repo.id, kind=self.repo.kind, identity=self.repo.stored_identity,
            root=str(other), common_dir=None))
        job = self.job(builder, path, cwd=str(self.env.home / "deleted"))
        with self.assertRaises(pipeline.CheckoutMissing):
            pipeline.process_job(job, self.deps([]))
        self.assertEqual(self.ledger_rows(), 0)

    def test_a_temporarily_moved_checkout_loses_nothing(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        away = self.env.home / "away"
        self.proj.rename(away)
        with self.assertRaises(pipeline.CheckoutMissing):
            pipeline.process_job(self.job(builder, path), self.deps([]))
        self.assertEqual(self.ledger_rows(), 0)
        away.rename(self.proj)
        pipeline.process_job(self.job(builder, path), self.deps([screen_answer()]))
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def reused_checkout(self, record):
        """A job whose checkout of this repository moved away and whose path now holds an
        unrelated repository; `record` stores this repository's row rooted at the project."""
        if record:
            db.repo_insert_if_absent(self.conn, db.RepoRow(
                id=self.repo.id, kind=self.repo.kind, identity=self.repo.stored_identity,
                root=self.repo.stored_root, common_dir=self.repo.stored_common_dir))
        clone = fake_repo(self.env.home / "clone", remote=REMOTE)
        self.assertEqual(resolve_repo(str(clone)).id, self.repo.id)
        clone.rename(self.env.home / "clone-away")
        fake_repo(clone, remote="https://example.test/org/other.git")
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        return builder, path, self.job(builder, path, cwd=str(clone))

    def test_a_checkout_path_reused_by_another_repository_runs_against_a_recorded_checkout(self):
        builder, path, job = self.reused_checkout(record=True)
        pipeline.process_job(job, self.deps([screen_answer()]))
        self.assertTrue(self.runner.calls)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_checkout_path_reused_with_no_other_checkout_is_a_mismatch(self):
        builder, path, job = self.reused_checkout(record=False)
        with self.assertRaises(pipeline.RepoMismatch):
            pipeline.process_job(job, self.deps([]))
        self.assertEqual((self.ledger_rows(), self.runner.calls), (0, []))

    def test_a_reused_checkout_path_never_runs_against_a_checkout_excluded_by_its_root(self):
        _builder, _path, job = self.reused_checkout(record=True)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(self.proj),))
        with self.assertRaises(pipeline.RepoMismatch):
            pipeline.process_job(job, self.deps([screen_answer()], cfg))
        self.assertEqual((self.ledger_rows(), self.runner.calls), (0, []))

    def test_a_reused_checkout_path_that_is_excluded_skips_its_included_substitute(self):
        builder, path, job = self.reused_checkout(record=True)
        cfg = dataclasses.replace(Config(), exclude_globs=(job.cwd,))
        results = pipeline.process_job(job, self.deps([screen_answer()], cfg))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "excluded")])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_failed_identity_lookup_below_an_excluded_folder_waits_and_keeps_the_range(self):
        """Git names the checkout's top folder but no remote or root commit: the path identity
        differs from the job's, and a glob on a folder above that top folder does not exclude it."""
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        top_only = resolve_repo(
            str(self.proj),
            git=lambda cwd, *a, **kw: str(self.proj) if "--show-toplevel" in a else None)
        cfg = dataclasses.replace(Config(), exclude_globs=(str(self.proj.parent),))
        with mock.patch.object(pipeline, "resolve_repo", return_value=top_only):
            with self.assertRaises(pipeline.RepoMismatch):
                pipeline.process_job(self.job(builder, path), self.deps([], cfg))
        self.assertEqual((self.ledger_rows(), self.runner.calls), (0, []))

    def test_a_different_repository_is_a_retryable_error(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        deps = self.deps([])
        with self.assertRaises(pipeline.RepoMismatch):
            pipeline.process_job(self.job(builder, path, repo_id="another-repo"), deps)
        self.assertEqual(self.ledger_rows(), 0)
        self.assertEqual(self.runner.calls, [])

    def test_non_segment_job_is_refused(self):
        builder, _ = control_correction(str(self.proj))
        job = self.job(builder, self.folder / "x.jsonl", kind="merge")
        with self.assertRaises(ValueError):
            pipeline.process_job(job, self.deps([]))

    def test_a_job_queued_before_a_ledger_reset_never_moves_the_new_ledger(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        full = path.read_bytes()
        old = self.job(builder, path, id=jobs.segment_job_id(sid, 0), end=len(full))
        db.ledger_mark_enqueued(self.conn, sid, len(full))
        path.write_bytes(full[:full.index(b"\n") + 1])  # replaced by a shorter file
        self.assertEqual([r.reason for r in pipeline.process_job(old, self.deps([]))],
                         ["transcript-shrank"])
        db.ledger_mark_enqueued(self.conn, sid, transcript.complete_size(path))  # its capture
        path.write_bytes(full + full)  # the new transcript grows past the old range
        # Run again, as after a worker that stopped before it recorded the first run.
        results = pipeline.process_job(old, self.deps([]))
        self.assertEqual([r.reason for r in results], ["stale-generation"])
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 0)

    def test_a_shrink_report_under_a_generated_id_from_before_a_reset_never_resets_again(self):
        """Its generation travels in its payload: put back under a fresh id, it is stale."""
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        full = path.read_bytes()
        short = full[:full.index(b"\n") + 1]
        report = self.job(builder, path, id=jobs.new_job_id(), start=len(full), end=len(short),
                          payload={"generation": 0})
        db.ledger_mark_enqueued(self.conn, sid, len(full))
        db.ledger_reset(self.conn, sid, 0)  # an earlier range found the shrink first
        path.write_bytes(short)
        db.ledger_commit(self.conn, sid, len(short), None)  # the replacement, learned
        self.assertTrue(pipeline.stale_generation(self.conn, report))
        results = pipeline.process_job(report, self.deps([]))
        self.assertEqual([r.reason for r in results], ["stale-generation"])
        ledger = db.ledger_get(self.conn, sid)
        self.assertEqual((ledger.offset, ledger.enqueued_offset), (len(short), len(short)))
        self.assertEqual(db.ledger_generation(self.conn, sid), 1)

    def test_a_job_carrying_a_generation_the_ledger_has_not_reached_is_neither_run_nor_kept(
            self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        for generation in (0, 1):
            with self.subTest(ledger=generation):
                if generation:
                    db.ledger_reset(self.conn, sid, 0)
                ahead = self.job(builder, path, id=jobs.new_job_id(),
                                 payload={"generation": generation + 1})
                self.assertTrue(pipeline.stale_generation(self.conn, ahead))
                worker.failure._commit_dropped(self.conn, ahead)  # the drop path keeps nothing
                self.assertEqual(db.ledger_get(self.conn, sid).offset, 0)

    def test_a_legacy_claim_renamed_by_recovery_is_stale_after_a_reset(self):
        """A 0.2.0 job carries no generation: its id tells it, and a fresh id keeps that."""
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        own = jobs.segment_job_id(sid, 0)
        jobs.enqueue(self.env.paths, self.job(builder, path, id=own))
        claim = jobs.claim(self.env.paths, "default", 1e12)
        assert claim is not None
        jobs.enqueue(self.env.paths, self.job(builder, path, id=own, payload={"generation": 0}))
        self.assertTrue(jobs.requeue(self.env.paths, claim, 0.0, count_attempt=False))
        (renamed,) = [job for _state, job in jobs.queued_jobs(self.env.paths, None)
                      if "generation" not in job.payload]
        self.assertNotEqual(renamed.id, own)
        db.ledger_reset(self.conn, sid, 0)  # another range found the shrink first
        self.assertTrue(pipeline.stale_generation(self.conn, renamed))
        self.assertFalse(worker.failure._current_generation(self.conn, renamed))

    def test_a_reset_while_a_job_runs_keeps_its_commit_out_of_the_new_ledger(self):
        builder, _ = control_correction(str(self.proj))
        path = self.session(builder)
        sid = builder.session_id
        conn = self.conn

        class Resetting(ScriptedRunner):
            def run(self, prompt, *, model, effort, schema, timeout):
                db.ledger_reset(conn, sid, 0)
                return screen_answer()

        deps = dataclasses.replace(self.deps([]), runner=Resetting([]))
        pipeline.process_job(self.job(builder, path, id=jobs.segment_job_id(sid, 0)), deps)
        self.assertEqual(db.ledger_get(self.conn, sid).offset, 0)


def stamp(when):
    """`when` as a transcript writes a record's time."""
    moment = datetime.datetime.fromtimestamp(when, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def at(wall):
    """A clock read for the pause history that gives `wall`, with no boot clock."""
    return lambda: (wall, None)


class PauseGateTest(PipelineCase):
    T = 1700000000.0  # any time in the past

    def timed(self, *groups, session_id=None, pad=""):
        """A session of groups of three typed turns with replies; each record of a group
        `(word, when)` carries `when`: a time, a string as is, or None for no time. `pad`
        ends each typed turn."""
        builder = SessionBuilder(str(self.proj), session_id)
        for word, when in groups:
            first = len(builder.rows)
            for n in range(3):
                builder.user("%s turn %d: keep each helper small%s" % (word, n, pad))
                builder.say("Done %d." % n)
            for row in builder.rows[first:]:
                if when is None:
                    del row["timestamp"]
                else:
                    row["timestamp"] = when if isinstance(when, str) else stamp(when)
        return builder, self.session(builder, (session_id or "timed") + ".jsonl")

    def shown(self, builder, path):
        """Every prompt the job's run showed the model, as one text."""
        pipeline.process_job(self.job(builder, path), self.deps([screen_answer()] * 3))
        return "\n".join(c["prompt"] for c in self.runner.calls)

    def test_records_timed_in_a_pause_never_reach_a_prompt_and_are_passed_for_good(self):
        paused, resumed = self.T + 1000, self.T + 2000
        builder, path = self.timed(
            ("qqbefore", self.T), ("qqedge", paused - pipeline.PAUSE_SLACK_S / 2),
            ("qqpaused", paused + 500), ("qqafter", resumed + 3 * pipeline.PAUSE_SLACK_S))
        db.pause_begin(self.conn, self.repo.id, at(paused))
        db.pause_end(self.conn, self.repo.id, at(resumed))
        shown = self.shown(builder, path)
        for word in ("qqbefore", "qqafter"):
            self.assertIn(word, shown)
        for word in ("qqedge", "qqpaused"):  # one at the edge counts as paused
            self.assertNotIn(word, shown)
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_pause_still_open_withholds_everything_since_it_began(self):
        builder, path = self.timed(("qqbefore", self.T), ("qqpaused", self.T + 1000))
        db.pause_begin(self.conn, self.repo.id, at(self.T + 500))
        shown = self.shown(builder, path)
        self.assertIn("qqbefore", shown)
        self.assertNotIn("qqpaused", shown)

    def test_a_pause_recorded_during_a_model_call_ends_the_segment_before_its_next_step(self):
        # The pause's widened start covers records the gate let through when the segment began.
        cases = (("screen", SCREEN_SCHEMA, 1), ("write", SCREEN_SCHEMA, 1),
                 ("apply", WRITE_SCHEMA, 2), ("trigger", WRITE_SCHEMA, 2))
        for n, (step, during, calls) in enumerate(cases):
            with self.subTest(step=step):
                late = self.T + 10000 * (n + 1)
                builder, path = self.timed(  # long turns: the screen runs over three chunks
                    ("qqbefore", late - 1000), ("qqlate", late), session_id="late-" + step,
                    pad=" x" * 750 if step == "screen" else "")
                if step == "screen":
                    answers = [screen_answer()] * 3
                else:
                    cited = [self.line_of(path, "qqbefore turn 0: keep each helper small")]
                    answers = ([screen_answer(procedure(cited)), write_answer(skill_op())]
                               if step == "trigger" else
                               [screen_answer(candidate("keep each helper small", cited)),
                                write_answer(create_op())])
                deps = self.deps([], Config(limits=Limits(chunk=4000)))
                self.runner = deps.runner = PausingRunner(
                    answers, lambda when=late + 1: db.pause_begin(self.conn, self.repo.id,
                                                                  at(when)), schema=during)
                stored = self.all_items()
                results = pipeline.process_job(self.job(builder, path), deps)
                db.pause_end(self.conn, self.repo.id, at(late + 2))  # before the next case
                self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "paused")])
                self.assertEqual(len(self.runner.calls), calls)
                self.assertEqual((self.all_items(), self.ledger_offset(builder)), (stored, 0))

    def test_a_pause_recorded_after_the_gate_stops_the_first_prompt_from_being_sent(self):
        # The recheck runs before each send: a pause recorded once the segment passed the gate,
        # and before its first model call, means no prompt goes out at all.
        late = self.T + 90000
        builder, path = self.timed(("qqbefore", late - 1000), ("qqlate", late),
                                   session_id="late-first")
        real = pipeline.unpaused
        state = {"gated": False}

        def gate_then_pause(events, windows):
            kept = real(events, windows)
            if not state["gated"]:
                state["gated"] = True
                db.pause_begin(self.conn, self.repo.id, at(late + 1))
            return kept

        deps = self.deps([screen_answer()] * 3)
        with mock.patch.object(pipeline, "unpaused", gate_then_pause):
            results = pipeline.process_job(self.job(builder, path), deps)
        db.pause_end(self.conn, self.repo.id, at(late + 2))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "paused")])
        self.assertEqual(self.runner.calls, [])

    def test_a_segment_wholly_in_a_pause_makes_no_model_call(self):
        builder, path = self.timed(("qqpaused", self.T + 10))
        db.pause_begin(self.conn, self.repo.id, at(self.T))
        db.pause_end(self.conn, self.repo.id, at(self.T + 20))
        self.assertEqual(self.shown(builder, path), "")
        self.assertEqual(self.ledger_offset(builder), transcript.complete_size(path))

    def test_a_pause_of_the_sessions_recorded_repository_or_one_it_took_part_in_counts(self):
        for how in ("recorded", "recorded before", "noted"):
            with self.subTest(how=how):
                builder, path = self.timed(("qqbefore", self.T), ("qqpaused", self.T + 1000),
                                           session_id="gate-" + how.replace(" ", "-"))
                other = "other-" + how
                if how.startswith("recorded"):  # its start recorded another identity
                    db.session_seen(self.conn, builder.session_id, str(path), other,
                                    "default", self.T)
                if how == "recorded before":  # a later start recorded the job's repository
                    db.session_seen(self.conn, builder.session_id, str(path), self.repo.id,
                                    "default", self.T + 2000)
                db.pause_begin(self.conn, other, at(self.T + 500))
                if how == "noted":  # a capture found it in that repository's pause
                    db.pause_note(self.conn, other, builder.session_id)
                db.pause_end(self.conn, other, at(self.T + 1500))
                shown = self.shown(builder, path)
                self.assertIn("qqbefore", shown)
                self.assertNotIn("qqpaused", shown)

    def test_records_without_a_readable_time_are_withheld_once_the_repository_was_paused(self):
        # Another repository's pause, begun once the session's start was recorded.
        db.pause_begin(self.conn, "elsewhere", at(self.T - 1))
        for paused in (False, True):
            with self.subTest(paused=paused):
                if paused:  # long before every record
                    db.pause_begin(self.conn, self.repo.id, at(self.T - 9000))
                    db.pause_end(self.conn, self.repo.id, at(self.T - 8000))
                builder, path = self.timed(
                    ("qqtimed", self.T), ("qquntimed", None), ("qqgarbled", "not a time"),
                    session_id="untimed-%s" % paused)
                db.session_seen(self.conn, builder.session_id, str(path), self.repo.id,
                                "default", self.T - 100)
                shown = self.shown(builder, path)
                self.assertIn("qqtimed", shown)
                for word in ("qquntimed", "qqgarbled"):
                    (self.assertNotIn if paused else self.assertIn)(word, shown)

    def test_a_time_that_names_no_single_moment_is_withheld_once_a_pause_is_on_record(self):
        # A pause from 2023-11-14T22:13:20Z for an hour. A time cut short, or written without
        # its offset from UTC, may stand for a moment inside it, whatever it reads as.
        db.pause_begin(self.conn, self.repo.id, at(self.T))
        db.pause_end(self.conn, self.repo.id, at(self.T + 3600))
        builder, path = self.timed(
            ("qqbefore", self.T - 10000), ("qqdate", "2023-11-14"), ("qqhour", "2023-11-14T22"),
            ("qqlocal", "2023-11-15T01:30:00.000"), ("qqinside", "2023-11-15T01:30:00.000+03:00"),
            ("qqoutside", "2023-11-15T02:30:00.000+03:00"))
        shown = self.shown(builder, path)
        for word in ("qqbefore", "qqoutside"):
            self.assertIn(word, shown)
        for word in ("qqdate", "qqhour", "qqlocal", "qqinside"):
            self.assertNotIn(word, shown)

    def queued(self, builder, word, record, attachment, nested):
        """Three queued prompts, each an attachment and the record it pairs with, with replies:
        the attachment's record is timed `attachment` and holds the time `nested`; the user
        record and the reply are timed `record`."""
        for n in range(3):
            first = len(builder.rows)
            builder.queued_and_record("%s turn %d: keep each helper small" % (word, n))
            builder.say("Done %d." % n)
            for row in builder.rows[first:]:
                row["timestamp"] = stamp(attachment if row["type"] == "attachment" else record)
                if row["type"] == "attachment":
                    row["attachment"]["timestamp"] = stamp(nested)

    def test_a_queued_prompt_is_judged_by_every_time_that_bears_on_it(self):
        paused, resumed = self.T + 1000, self.T + 2000
        db.pause_begin(self.conn, self.repo.id, at(paused))
        db.pause_end(self.conn, self.repo.id, at(resumed))
        after = resumed + 3 * pipeline.PAUSE_SLACK_S
        builder, _ = self.timed(("qqtyped", self.T), session_id="queued-times")
        self.queued(builder, "qqbefore", self.T + 10, self.T + 10, self.T + 10)
        # Records in the pause, the time nested in the attachment before it.
        self.queued(builder, "qqnested", paused + 500, paused + 500, self.T + 20)
        # An attachment before the pause, paired with a record after it.
        self.queued(builder, "qqacross", after, self.T + 30, self.T + 30)
        shown = self.shown(builder, self.session(builder, "queued-times.jsonl"))
        for word in ("qqtyped", "qqbefore"):
            self.assertIn(word, shown)
        for word in ("qqnested", "qqacross"):
            self.assertNotIn(word, shown)

    def test_a_queued_record_whose_attachment_starts_the_next_range_is_judged_by_its_time(self):
        # The record ends one job's range; its attachment, holding the time the prompt was
        # typed (in the pause), starts the next job's.
        paused, resumed = self.T + 1000, self.T + 2000
        after = resumed + 3 * pipeline.PAUSE_SLACK_S
        for pause in (False, True):
            with self.subTest(pause=pause):
                if pause:
                    db.pause_begin(self.conn, self.repo.id, at(paused))
                    db.pause_end(self.conn, self.repo.id, at(resumed))
                builder, _ = self.timed(("qqtyped", after), session_id="split-%s" % pause)
                self.queued(builder, "qqsplit", after, after, paused + 500)
                first = next(n for n, r in enumerate(builder.rows) if r["type"] == "attachment")
                rows = builder.rows
                rows[first], rows[first + 1] = rows[first + 1], rows[first]
                path = self.session(builder, "split-%s.jsonl" % pause)
                cut = sum(map(len, path.read_bytes().splitlines(True)[:first + 1]))
                shown = ""
                for n, (start, end) in enumerate(((0, cut), (cut, None))):
                    job = self.job(builder, path, start, end, id="split-%s-%d" % (pause, n))
                    pipeline.process_job(job, self.deps([screen_answer()] * 3))
                    shown += "\n".join(c["prompt"] for c in self.runner.calls)
                self.assertIn("qqtyped", shown)
                (self.assertNotIn if pause else self.assertIn)("qqsplit turn 0", shown)

    def test_a_record_older_than_its_sessions_start_counts_every_pause_on_record(self):
        # A resumed, forked or background session carries copies of another session's
        # records, with that session's times and none of its ties to a pause.
        db.pause_begin(self.conn, "elsewhere", at(self.T + 1000))
        db.pause_end(self.conn, "elsewhere", at(self.T + 2000))
        db.pause_begin(self.conn, "elsewhere", at(self.T + 4000))  # after the session began
        db.pause_end(self.conn, "elsewhere", at(self.T + 5000))
        for started in (True, False):
            with self.subTest(started=started):
                builder, path = self.timed(
                    ("qqcopy", self.T + 500), ("qqcopiedpaused", self.T + 1500),
                    ("qqown", self.T + 4500), session_id="copies-%s" % started)
                if started:
                    db.session_seen(self.conn, builder.session_id, str(path), self.repo.id,
                                    "default", self.T + 3000)
                shown = self.shown(builder, path)
                self.assertIn("qqcopy", shown)
                self.assertNotIn("qqcopiedpaused", shown)
                # A session whose start was never recorded may have been anywhere since.
                (self.assertIn if started else self.assertNotIn)("qqown", shown)

    def late_session(self):
        """Typed turns timed `T`, then `T + 1000`: a pause begun at `T + 1001` covers the
        later ones, so once it is recorded the gate would withhold them."""
        return self.timed(("qqbefore", self.T), ("qqlate", self.T + 1000))

    def pause_late(self):
        db.pause_begin(self.conn, self.repo.id, at(self.T + 1001))

    def test_a_pause_recorded_during_the_screen_stops_the_purpose_it_answered(self):
        (self.proj / "README.md").write_text("# Proj\nHelpers that format dates.\n",
                                             encoding="utf-8")
        builder, path = self.late_session()
        deps = self.deps([])
        self.runner = deps.runner = PausingRunner(
            [screen_answer(purpose="Helpers that format dates.")], self.pause_late,
            schema=SCREEN_SCHEMA)
        results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "paused")])
        self.assertEqual((self.repo_row().purpose, self.ledger_offset(builder)), (None, 0))

    def test_a_pause_recorded_as_the_apply_begins_stores_nothing(self):
        builder, path = self.late_session()
        cited = [self.line_of(path, "qqbefore turn 0: keep each helper small")]
        deps = self.deps([screen_answer(candidate("keep each helper small", cited)),
                          write_answer(create_op())])
        real = pipeline.apply_operations

        def paused_then_applied(*args: Any) -> Any:
            self.pause_late()  # after every check made before the apply
            return real(*args)

        with mock.patch.object(pipeline, "apply_operations", paused_then_applied):
            results = pipeline.process_job(self.job(builder, path), deps)
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "paused")])
        self.assertEqual((self.all_items(), self.ledger_offset(builder)), ([], 0))

    def test_a_pause_recorded_after_the_gate_counts_no_load(self):
        skill = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed",
                           user_scope=False, repos=[self.repo.id], requirements=[],
                           origin_repo=self.repo.id, name="x-flow",
                           description="Use when deploying the site", body=SKILL_BODY)
        items.put(self.conn, skill)
        builder = SessionBuilder(str(self.proj))
        builder.user(REQUEST)
        builder.skill(Config().prefix + "x-flow")
        for row in builder.rows:
            row["timestamp"] = stamp(self.T + 1000)
        real = pipeline.unpaused
        gated = []  # type: List[bool]

        def gate_then_pause(events: Any, windows: Any) -> Any:
            kept = real(events, windows)
            if not gated:  # the segment's gate let every record through
                gated.append(True)
                self.pause_late()
            return kept

        with mock.patch.object(pipeline, "unpaused", gate_then_pause):
            results = pipeline.process_job(self.job(builder, self.session(builder)),
                                           self.deps([]))
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "paused")])
        self.assertEqual(self.item(skill.id).usage_count, 0)


if __name__ == "__main__":
    unittest.main()
