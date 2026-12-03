"""Tests for `pause` and `resume`."""

import json
import os
import sqlite3
import time
import unittest
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List, Optional, Tuple
from unittest import mock

from claudalyst import cli, db, hook, items, jobs, pipeline, transcript
from claudalyst.accounts import Account
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from claudalyst.identity import Repo, resolve_repo
from claudalyst.transcript import complete_size, parse, split_at_compactions
from tests.cli_support import DAY, MoreCase, fresh_session
from tests.fixtures.sessions import CORRECTION, SessionBuilder
from tests.helpers import ScriptedRunner, fake_repo, patch_shared


class PauseTest(MoreCase):
    def test_pause_stops_capture_and_resume_skips_what_was_written_meanwhile(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        before = complete_size(path)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("pause")[0], 0)
        with closing(self.te.conn()) as conn:
            row = db.repo_get(conn, repo_id)
            assert row is not None
            self.assertTrue(row.paused)
        self.assertEqual(self.run_cli("capture")[0], 1)
        self.assertEqual(self.enqueued_offset(builder.session_id), before)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        paused_size = complete_size(path)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.enqueued_offset(builder.session_id), paused_size)
        self.assertEqual(self.run_cli("capture")[0], 1)  # nothing since the resume
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(sorted((j["start_offset"], j["end_offset"]) for j in self.pending()),
                         [(0, before), (paused_size, complete_size(path))])

    def test_work_written_before_a_pause_is_queued_and_no_worker_starts(self):
        repo, repo_id = self.repo()
        first, first_path = self.known_session(repo, repo_id)
        live, live_path = self.known_session(repo, repo_id)  # another terminal
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, first.session_id, 10)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(sorted((j["session_id"], j["start_offset"], j["end_offset"])
                                for j in self.pending()),
                         sorted([(first.session_id, 10, complete_size(first_path)),
                                 (live.session_id, 0, complete_size(live_path))]))
        self.assertEqual(self.spawned, [])  # a worker now would find the repository paused
        self.assertEqual(self.run_cli("pause")[0], 0)  # pausing again queues nothing more
        self.assertEqual(len(self.pending()), 2)

    def test_a_second_pause_cannot_pass_its_check_while_the_first_is_under_way(self):
        repo, repo_id = self.repo()
        _builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        real = cli._ensure_repo
        inner = []  # type: List[Tuple[int, str]]

        def checked_then_race(conn: Any, target: Repo) -> Optional[db.RepoRow]:
            row = real(conn, target)
            if not inner:  # another pause runs between this one's check and its change
                inner.append(self.run_cli("pause"))
                with open(str(path), "ab") as handle:  # the session writes after it
                    handle.write(b'{"type": "summary"}\n' * 3)
            return row

        with mock.patch.object(cli, "_ensure_repo", checked_then_race), \
                mock.patch.object(cli, "BUSY_TIMEOUT_S", 0.05):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(inner, [(1, "claudalyst: store-busy\n")])
        with closing(self.te.conn()) as conn:
            row = db.repo_get(conn, repo_id)
            assert row is not None
            self.assertTrue(row.paused)

    def run_queue(self, answers: List[Any]) -> List[pipeline.SegmentResult]:
        """Process every queued job of the default account, as a worker would."""
        runner = self.runner = ScriptedRunner(answers)
        results = []  # type: List[pipeline.SegmentResult]
        with closing(self.te.conn()) as conn:
            deps = pipeline.Deps(paths=self.te.paths, conn=conn, cfg=Config(), runner=runner,
                                 clock=time.time, home=str(self.te.home))
            while True:
                claimed = jobs.claim(self.te.paths, "default", time.time())
                if claimed is None:
                    return results
                results += pipeline.process_job(claimed.job, deps)
                jobs.finish(self.te.paths, claimed)

    def test_a_range_the_pause_queued_is_learned_by_a_worker_that_runs_while_paused(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("pause")[0], 0)
        segment = split_at_compactions(parse(path).events)[0]
        lines = condense(segment, str(repo), str(self.te.home), Limits()).user_lines
        [n] = [k for k, typed in lines.items() if typed == CORRECTION]
        rule = "Use pathlib for every file path, because the project avoids os.path."
        results = self.run_queue([
            {"candidates": [{"type": "correction", "title": "Use pathlib", "why": "Recurs.",
                             "lesson": "Use pathlib.", "evidence": [n], "quote": CORRECTION}],
             "purpose": None},
            {"operations": [{"op": "create_rule", "title": "Check first",
                             "description": "Choose the project's path library.", "candidate": 0, "text": rule,
                             "why": "the project avoids os.path", "about": "repo"}],
             "skipped": []}])
        self.assertEqual([r.status for r in results], ["applied"])
        with closing(self.te.conn()) as conn:
            self.assertIn(rule, [i.text for i in items.in_scope(conn, repo_id, "rule")])
        with open(str(path), "ab") as handle:  # written during the pause: never learned
            handle.write(b'{"type": "summary"}\n')
        later = jobs.Job(id=jobs.new_job_id(), kind="segment", account="default", cwd=str(repo),
                         repo_id=repo_id, env_tag="os:linux", created=time.time() + 1.0,
                         session_id=builder.session_id, transcript_path=str(path),
                         start_offset=self.enqueued_offset(builder.session_id),
                         end_offset=complete_size(path))
        jobs.enqueue(self.te.paths, later)
        self.assertEqual([(r.status, r.reason) for r in self.run_queue([])],
                         [("skipped", "paused")])

    def test_a_pause_and_resume_keeps_another_live_sessions_pre_pause_bytes(self):
        repo, repo_id = self.repo()
        live, path = self.known_session(repo, repo_id)
        before = complete_size(path)
        self.cwd = str(repo)
        self.run_cli("pause")
        with open(str(path), "ab") as handle:  # the live session goes on during the pause
            handle.write(b'{"type": "summary"}\n')
        self.run_cli("resume")
        [job] = self.pending()
        self.assertEqual((job["session_id"], job["start_offset"], job["end_offset"]),
                         (live.session_id, 0, before))
        self.assertEqual(self.enqueued_offset(live.session_id), complete_size(path))

    def test_a_pause_while_a_shrink_report_holds_its_id_keeps_every_pre_pause_byte(self):
        """The pause queues the range under a generated id, and the resume skips only what
        follows it: the worker learns the text before the pause, never the text during it."""
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        sid = builder.session_id
        first = complete_size(path)
        with closing(self.te.conn()) as conn:  # learned, then reported shorter by a capture
            db.ledger_commit(conn, sid, first, None)
        jobs.enqueue(self.te.paths, jobs.Job(
            id=jobs.segment_job_id(sid, first), kind="segment", account="default",
            cwd=str(repo), repo_id=repo_id, env_tag="os:linux", created=time.time() - 10.0,
            session_id=sid, transcript_path=str(path), start_offset=first, end_offset=1,
            payload={"generation": 0, "key": "shrunk:" + sid}))
        self.timed_turns(path, sid, str(repo), "qqbefore", time.time() - 60.0)
        before = complete_size(path)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(sorted((j["start_offset"], j["end_offset"]) for j in self.pending()),
                         [(first, 1), (first, before)])
        self.timed_turns(path, sid, str(repo), "qqduring")
        self.assertEqual(self.run_cli("resume")[0], 0)
        with closing(self.te.conn()) as conn:  # skipped from the queued range's end, not before
            self.assertEqual(db.ledger_skipped_within(conn, sid, before), 0)
            self.assertEqual(db.ledger_skipped_within(conn, sid, complete_size(path)),
                             complete_size(path))
        shown = self.shown()
        self.assertIn("qqbefore", shown)
        self.assertNotIn("qqduring", shown)
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_get(conn, sid).offset, complete_size(path))

    def test_resume_leaves_an_old_session_untouched_during_the_pause_for_backfill(self):
        repo, repo_id = self.repo()
        now = time.time()
        old = fresh_session(str(repo))
        old_path = self.transcript(old, age_days=3)
        started = fresh_session(str(repo))
        started_path = self.transcript(started, age_days=1)  # only its start is in the pause
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(id=repo_id, kind="remote", identity="i",
                                                      root=str(repo), common_dir=None))
            db.session_seen(conn, old.session_id, str(old_path), repo_id, "default",
                            now - 3 * DAY)
            db.session_seen(conn, started.session_id, str(started_path), repo_id, "default", now)
            db.set_paused(conn, repo_id, True)  # as a pause a minute ago left it
            db.meta_set(conn, cli.PAUSED_AT + repo_id, repr(now - 60.0))
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.enqueued_offset(old.session_id), 0)
        self.assertEqual(self.enqueued_offset(started.session_id), complete_size(started_path))
        with closing(self.te.conn()) as conn:
            self.assertIsNone(db.meta_get(conn, cli.PAUSED_AT + repo_id))
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [old.session_id])

    def session_ranges(self, session_id: str) -> List[Tuple[int, int]]:
        return sorted((j["start_offset"], j["end_offset"]) for j in self.pending()
                      if j["session_id"] == session_id)

    def seen_during_pause(self, builder: SessionBuilder, path: Path, repo_id: str) -> None:
        with closing(self.te.conn()) as conn:
            paused_at = float(db.meta_get(conn, cli.PAUSED_AT + repo_id) or "")
            db.session_seen(conn, builder.session_id, str(path), repo_id, "default", paused_at)

    def stat_denied(self, path: Path) -> Any:
        """`os.stat` fails for `path` only."""
        real = os.stat

        def denied(where: Any, *args: Any, **kw: Any) -> Any:
            if str(where) == str(path):
                raise PermissionError()
            return real(where, *args, **kw)

        return mock.patch.object(os, "stat", denied)

    def test_a_record_unfinished_at_resume_is_paused_through_its_line_end(self):
        long = b'{"pad": "' + b"x" * (2 * hook.RESUME_SCAN_BYTES) + b'", "type": '
        cases = (b'{"type": "summary"}\n{"type": ',  # the last paused line unfinished
                 long)  # no line finished during the pause, unfinished over several reads
        for how in ("measured", "unreadable", "no stat"):
            for n, paused in enumerate(cases):
                with self.subTest(how=how, case=n):
                    repo, repo_id = self.repo("p%d%s" % (n, how.replace(" ", "")))
                    builder, path = self.known_session(repo, repo_id)
                    self.cwd = str(repo)
                    self.run_cli("pause")
                    before = self.enqueued_offset(builder.session_id)
                    with open(str(path), "ab") as handle:  # written during the pause
                        handle.write(paused)
                    with ExitStack() as stack:
                        if how != "measured":
                            stack.enter_context(mock.patch.object(
                                cli, "complete_size", side_effect=PermissionError()))
                        if how == "no stat":  # the next measurement stands in for the resume
                            stack.enter_context(self.stat_denied(path))
                        self.assertEqual(self.run_cli("resume")[0], 0)
                    # Captured while the paused record is still unfinished: nothing is queued.
                    self.assertEqual(self.run_cli("capture"), (1, "claudalyst: paused-period\n"))
                    finished = path.stat().st_size + len(b'"summary"}\n')
                    with open(str(path), "ab") as handle:  # its end, then a line, after resume
                        handle.write(b'"summary"}\n{"type": "summary"}\n')
                    self.assertEqual(self.run_cli("capture")[0], 0)
                    self.assertEqual(self.session_ranges(builder.session_id),
                                     [(0, before), (finished, complete_size(path))])

    def test_a_record_unfinished_past_the_scan_cap_at_resume_is_paused_through_its_line_end(self):
        cap = 256
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        before = self.enqueued_offset(builder.session_id)
        with open(str(path), "ab") as handle:  # written during the pause, unfinished past the cap
            handle.write(b'{"type": "summary"}\n{"pad": "' + b"x" * (2 * cap))
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
            self.assertEqual(self.run_cli("resume")[0], 0)
            self.assertIsNotNone(self.mark(builder.session_id))  # measured at a later capture
            self.assertEqual(self.run_cli("capture"), (1, "claudalyst: transcript-unreadable\n"))
            finished = path.stat().st_size + len(b'", "type": "summary"}\n')
            with open(str(path), "ab") as handle:  # its end, then a line, after the resume
                handle.write(b'", "type": "summary"}\n{"type": "summary"}\n')
            self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(0, before), (finished, complete_size(path))])
        self.assertIsNone(self.mark(builder.session_id))

    def pause_over_a_record_unfinished_past_the_scan_cap(self, ends_while_paused: bool) -> None:
        """Pause while a record runs unfinished past the scan cap, end it while paused or
        after the resume, and capture what follows: the pause queues the records before it,
        and neither the record nor anything written while paused is queued."""
        cap = 256
        rest = b'", "type": "summary"}\n'
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        written = path.stat().st_size
        with open(str(path), "ab") as handle:  # still being written at the pause
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        with mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap):
            self.assertEqual(self.run_cli("pause")[0], 0)
            if ends_while_paused:
                with open(str(path), "ab") as handle:  # then a line, paused too
                    handle.write(rest + b'{"type": "summary"}\n')
            self.assertEqual(self.run_cli("resume")[0], 0)
            if not ends_while_paused:
                with open(str(path), "ab") as handle:
                    handle.write(rest)
            paused = complete_size(path)
            with open(str(path), "ab") as handle:  # written after the resume
                handle.write(b'{"type": "summary"}\n')
            self.assertEqual(self.run_cli("capture")[0], 0)
        before, after = self.session_ranges(builder.session_id)
        # The worker reads every record complete before the pause, and nothing more.
        self.assertEqual(before, (0, written))
        self.assertEqual(after, (paused, complete_size(path)))

    def test_a_pause_queues_the_records_before_one_unfinished_past_the_scan_cap(self):
        self.pause_over_a_record_unfinished_past_the_scan_cap(ends_while_paused=True)

    def test_a_record_unfinished_past_the_scan_cap_from_pause_to_resume_stays_paused(self):
        self.pause_over_a_record_unfinished_past_the_scan_cap(ends_while_paused=False)

    @staticmethod
    def typed_lines(builder: SessionBuilder, path: Path, *texts: str) -> List[bytes]:
        """The line each typed turn of the session would add, leaving the transcript as it
        is."""
        before = path.read_bytes()
        for text in texts:
            builder.user(text)
        added = builder.write(path).read_bytes()[len(before):]
        path.write_bytes(before)
        return added.splitlines(keepends=True)

    def test_a_record_begun_before_a_pause_and_left_alone_during_it_is_learned_once_it_ends(
            self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        before = complete_size(path)
        (line,) = self.typed_lines(builder, path, "begun before the pause " + "x" * 600)
        with open(str(path), "ab") as handle:
            handle.write(line[:-10])
        self.untouched(path)
        with self.small_scan_cap():
            self.assertEqual(self.run_cli("pause")[0], 0)
            self.assertEqual(self.run_cli("resume")[0], 0)
            with open(str(path), "ab") as handle:  # it ends after the resume
                handle.write(line[-10:])
            self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(0, before), (before, complete_size(path))])
        self.assertIn("begun before the pause",
                      transcript.typed_text(parse(path, before, complete_size(path)).events))

    def test_pauses_over_one_unfinished_record_queue_no_range_inside_it(self):
        cap = 64
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        before = complete_size(path)
        with open(str(path), "ab") as handle:
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        self.untouched(path)
        with self.small_scan_cap(cap):
            for grown in (False, True):
                if grown:  # it grows between pauses, its time left as it was
                    with open(str(path), "ab") as handle:
                        handle.write(b"y" * cap)
                    self.untouched(path)
                self.assertEqual(self.run_cli("pause")[0], 0)
                self.assertEqual(self.run_cli("resume")[0], 0)
                self.assertEqual(self.session_ranges(builder.session_id), [(0, before)])

    def test_a_record_begun_while_paused_is_never_queued_though_a_later_pause_finds_it(self):
        cap = 128
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        line, after = self.typed_lines(builder, path, "paused " + "x" * cap + " paused",
                                       "typed after both pauses")
        cut = 2 * cap  # where it stands at the next pause, past the cap from the resume's mark
        self.assertGreater(len(line), cut)
        with self.small_scan_cap(cap):
            self.assertEqual(self.run_cli("pause")[0], 0)
            begun = path.stat().st_size
            with open(str(path), "ab") as handle:  # begun while paused
                handle.write(line[:cap // 2])
            self.assertEqual(self.run_cli("resume")[0], 0)
            with open(str(path), "ab") as handle:  # it runs on after the resume
                handle.write(line[cap // 2:cut])
            self.untouched(path)  # and is left alone during a second pause
            self.assertEqual(self.run_cli("pause")[0], 0)
            self.assertEqual(self.run_cli("resume")[0], 0)
            with open(str(path), "ab") as handle:
                handle.write(line[cut:] + after)
        self.assertEqual(self.run_cli("capture")[0], 0)  # its scan reaches the line's end
        ended = begun + len(line)
        for start, end in self.session_ranges(builder.session_id):
            self.assertTrue(end <= begun or start >= ended, (start, end))
        # What follows the line is queued: only delayed, never lost.
        self.assertEqual(self.session_ranges(builder.session_id)[-1], (ended, complete_size(path)))

    def pause_unable_to_measure(self) -> None:
        """Pause while no transcript can be measured, so the pause queues nothing."""
        with mock.patch.object(hook, "complete_size", side_effect=PermissionError()):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(self.pending(), [])

    def test_a_capture_while_paused_changes_nothing_the_resume_keeps(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.untouched(path)  # written before the pause, and not during it
        self.pause_unable_to_measure()
        self.assertEqual(self.run_cli("capture")[0], 1)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id), [(0, complete_size(path))])

    def test_a_capture_while_paused_and_excluded_skips_what_the_pause_left_unqueued(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.untouched(path)  # written before the pause, and not during it
        self.pause_unable_to_measure()
        self.exclude(repo)
        self.assertEqual(self.run_cli("capture")[0], 1)
        excluded = complete_size(path)
        self.exclude(None)
        self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(excluded, complete_size(path))])

    def test_a_pause_reads_a_marked_line_through_to_its_end_however_long(self):
        cap = 64
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        head = complete_size(path)
        long_line = b'{"type": "summary", "pad": "' + b"x" * (2 * cap) + b'"}\n'
        with open(str(path), "ab") as handle:  # a line an earlier resume saw begun, then one
            handle.write(long_line + b'{"type": "summary"}\n')
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, builder.session_id, head)
            db.meta_set(conn, hook.UNMEASURED + builder.session_id, "size=%d" % (head + 10))
        with self.small_scan_cap(cap):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(head + len(long_line), complete_size(path))])

    def test_a_hook_capture_while_paused_and_excluded_skips_what_it_cannot_measure(self):
        cap = 64
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        before = complete_size(path)
        with open(str(path), "ab") as handle:  # unfinished past the cap
            handle.write(b'{"pad": "' + b"x" * (2 * cap))
        self.untouched(path)  # written before the pause, yet not left idle
        payload = {"session_id": builder.session_id, "transcript_path": str(path),
                   "cwd": str(repo)}
        with self.small_scan_cap(cap):
            self.assertEqual(self.run_cli("pause")[0], 0)  # queues the records before it
            self.exclude(repo)
            hook.on_capture_point(payload, cli._hook_context(cli._Context(self.te.env)),
                                  "pre-compact")
            self.exclude(None)
            self.assertEqual(self.run_cli("resume")[0], 0)
            with open(str(path), "ab") as handle:  # the record ends once included
                handle.write(b'"}\n')
            ended = path.stat().st_size
            with open(str(path), "ab") as handle:
                handle.write(b'{"type": "summary"}\n')
            self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(0, before), (ended, complete_size(path))])

    def test_an_excluded_capture_that_cannot_stat_the_transcript_skips_its_last_record(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.exclude(repo)
        with open(str(path), "ab") as handle:  # a record begun while excluded
            handle.write(b'{"type": "summary", "summary": "unfin')
        with self.stat_denied(path):
            self.assertEqual(self.run_cli("capture")[0], 1)
        self.exclude(None)
        with open(str(path), "ab") as handle:
            handle.write(b'ished"}\n')
        self.run_cli("capture")
        ended = complete_size(path)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(ended, complete_size(path))])

    def test_a_transcript_resume_cannot_measure_ends_the_pause_at_its_next_measurement(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        before = self.enqueued_offset(builder.session_id)
        self.seen_during_pause(builder, path, repo_id)
        with open(str(path), "ab") as handle:  # written during the pause
            handle.write(b'{"type": "summary"}\n')
        with mock.patch.object(cli, "complete_size", side_effect=PermissionError()), \
                self.stat_denied(path):
            self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:  # not told apart from the pause: taken as paused
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture"), (1, "claudalyst: paused-period\n"))
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))
        measured = complete_size(path)
        with open(str(path), "ab") as handle:  # written after that measurement
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(sorted((j["start_offset"], j["end_offset"]) for j in self.pending()),
                         [(0, before), (measured, complete_size(path))])

    def test_a_second_pause_is_not_learned_through_the_size_an_earlier_resume_saw(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        before = self.enqueued_offset(builder.session_id)
        with open(str(path), "ab") as handle:  # written during the first pause
            handle.write(b'{"type": "summary"}\n')
        with mock.patch.object(cli, "complete_size", side_effect=PermissionError()):
            self.assertEqual(self.run_cli("resume")[0], 0)
        with mock.patch.object(hook, "complete_size", side_effect=PermissionError()):
            self.assertEqual(self.run_cli("pause")[0], 0)  # unreadable still: nothing queued
        with open(str(path), "ab") as handle:  # written during the second pause
            handle.write(b'{"type": "summary"}\n' * 3)
        with self.stat_denied(path):  # whether it changed during the pause is not known
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.run_cli("capture")
        self.assertEqual(self.session_ranges(builder.session_id), [(0, before)])

    def mark(self, session_id: str) -> Optional[str]:
        with closing(self.te.conn()) as conn:
            return db.meta_get(conn, hook.UNMEASURED + session_id)

    def missing_at_resume(self, moved: Path, behind_a_file: bool) -> None:
        """Resume while `moved` is away, with a file in its place when `behind_a_file`."""
        away = moved.with_name(moved.name + ".away")
        moved.rename(away)
        if behind_a_file:
            moved.write_bytes(b"")
        self.assertEqual(self.run_cli("resume")[0], 0)
        if behind_a_file:
            moved.unlink()
        away.rename(moved)

    def test_a_transcript_missing_at_resume_has_its_paused_bytes_skipped_once_back(self):
        for n, behind_a_file in enumerate((False, True)):  # not found, not a directory
            with self.subTest(behind_a_file=behind_a_file):
                repo, repo_id = self.repo("m%d" % n)
                builder, path = self.known_session(repo, repo_id)
                self.cwd = str(repo)
                self.run_cli("pause")
                before = self.enqueued_offset(builder.session_id)
                self.seen_during_pause(builder, path, repo_id)
                with open(str(path), "ab") as handle:  # written during the pause
                    handle.write(b'{"type": "summary"}\n')
                self.missing_at_resume(path.parent if behind_a_file else path, behind_a_file)
                self.run_cli("capture", "--session", builder.session_id)
                self.assertEqual(self.session_ranges(builder.session_id), [(0, before)])
                self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_transcript_missing_at_resume_and_recreated_shorter_is_declared_shorter(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        before = self.enqueued_offset(builder.session_id)
        self.seen_during_pause(builder, path, repo_id)
        path.unlink()
        self.assertEqual(self.run_cli("resume")[0], 0)
        path.write_bytes(b'{"type": "summary"}\n')  # recreated, below what was queued
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(0, before), (before, complete_size(path))])

    def test_a_resume_that_measures_the_transcript_ends_an_earlier_mark(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        with closing(self.te.conn()) as conn:  # left by an earlier resume
            db.meta_set(conn, hook.UNMEASURED + builder.session_id, "1")
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertIsNone(self.mark(builder.session_id))
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_session_older_than_the_pause_is_never_marked(self):
        repo, repo_id = self.repo()
        now = time.time()
        old = fresh_session(str(repo))
        old_path = self.transcript(old, age_days=3)
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(id=repo_id, kind="remote", identity="i",
                                                      root=str(repo), common_dir=None))
            db.session_seen(conn, old.session_id, str(old_path), repo_id, "default",
                            now - 3 * DAY)
            db.set_paused(conn, repo_id, True)
            db.meta_set(conn, cli.PAUSED_AT + repo_id, repr(now - 60.0))
        self.cwd = str(repo)
        with self.stat_denied(old_path):
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertIsNone(self.mark(old.session_id))
        self.assertEqual(self.enqueued_offset(old.session_id), 0)  # kept for `backfill`

    def test_a_session_in_the_pause_is_marked_when_resume_cannot_find_or_stat_it(self):
        for n, how in enumerate(("file", "folder", "stat", "unwritten", "no stat at the pause")):
            with self.subTest(how=how):
                repo, repo_id = self.repo("a%d" % n)
                builder, path = self.known_session(repo, repo_id)  # started before the pause
                self.cwd = str(repo)
                body = path.read_bytes()
                if how == "unwritten":  # nothing written yet when the pause starts
                    path.unlink()
                with ExitStack() as stack:
                    if how == "no stat at the pause":  # its pre-pause text is not queued
                        stack.enter_context(self.stat_denied(path))
                    self.run_cli("pause")
                if how == "unwritten":
                    path.write_bytes(body)
                queued = self.session_ranges(builder.session_id)
                with open(str(path), "ab") as handle:  # it writes on while paused
                    handle.write(b'{"type": "summary"}\n' * 3)
                if how in ("file", "folder"):
                    self.missing_at_resume(path.parent if how == "folder" else path, False)
                else:
                    with self.stat_denied(path):
                        self.assertEqual(self.run_cli("resume")[0], 0)
                self.run_cli("capture", "--session", builder.session_id)
                self.assertEqual(self.session_ranges(builder.session_id), queued)
                self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_capture_while_paused_puts_its_session_in_the_pause(self):
        repo, repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        builder = fresh_session(str(repo))
        path = self.transcript(builder)
        with closing(self.te.conn()) as conn:  # a start that read its clock before the pause
            db.session_seen(conn, builder.session_id, str(path), repo_id, "default",
                            time.time() - 60.0)
        self.assertEqual(self.paused_capture(repo, builder, path), (None, "paused"))
        with open(str(path), "ab") as handle:  # written later in the pause
            handle.write(b'{"type": "summary"}\n' * 3)
        with self.stat_denied(path):
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.run_cli("capture", "--session", builder.session_id)
        self.assertEqual(self.session_ranges(builder.session_id), [])
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_resume_skips_the_paused_text_of_a_session_no_start_recorded(self):
        repo, _repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        builder = fresh_session(str(repo))  # its start found the store busy: never recorded
        path = self.transcript(builder)  # written during the pause
        self.assertEqual(self.run_cli("resume")[0], 0)
        paused_end = complete_size(path)
        with open(str(path), "ab") as handle:  # written after the resume
            handle.write(b'{"type": "summary"}\n')
        self.session_end(repo, builder, path)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(paused_end, complete_size(path))])

    def session_end(self, repo: Path, builder: SessionBuilder, path: Path) -> None:
        hook.on_capture_point({"session_id": builder.session_id, "transcript_path": str(path),
                               "cwd": str(repo)}, cli._hook_context(cli._Context(self.te.env)),
                              "session-end")

    def test_resume_finds_an_unrecorded_session_written_while_it_waits_for_the_lock(self):
        repo, _repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        early = fresh_session(str(repo))  # no start recorded either session
        late = fresh_session(str(repo))
        written = [(early, self.transcript(early))]
        real = cli._scan_before_resume
        with ExitStack() as stack:

            def scanned_then_written(ctx: Any, target: Repo) -> Any:
                scan = real(ctx, target)
                written.append((late, self.transcript(late)))  # before the resume's write lock
                # The folder the scan resolved is not resolved again (git) under the lock.
                stack.enter_context(mock.patch.object(cli, "_belongs",
                                                      side_effect=AssertionError("git")))
                return scan

            stack.enter_context(mock.patch.object(cli, "_scan_before_resume",
                                                  scanned_then_written))
            self.assertEqual(self.run_cli("resume")[0], 0)
        for builder, path in written:
            with self.subTest(late=builder is late):
                paused_end = complete_size(path)
                with open(str(path), "ab") as handle:  # written after the resume
                    handle.write(b'{"type": "summary"}\n')
                self.session_end(repo, builder, path)
                self.assertEqual(self.session_ranges(builder.session_id),
                                 [(paused_end, complete_size(path))])

    def test_a_scan_made_for_an_earlier_pause_never_decides_which_folders_belong(self):
        repo, repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        spot = self.te.home / "spot"  # no checkout there yet
        builder = fresh_session(str(spot))  # no start recorded; its first records name `spot`
        path = self.transcript(builder)
        real = cli._scan_before_resume
        scans = []  # type: List[Any]
        nested = []  # type: List[int]

        def scanned_then_paused_again(ctx: Any, target: Repo) -> Any:
            scan = real(ctx, target)
            scans.append(scan)
            if len(scans) == 1:
                # Before this resume's write lock, another resume and pause run, and `spot`
                # becomes a checkout of the repository, where the session writes on.
                nested.extend(self.run_cli(command)[0] for command in ("resume", "pause"))
                fake_repo(spot, remote="https://example.test/org/proj.git")
                with open(str(path), "ab") as handle:
                    handle.write(b'{"type": "summary"}\n')
            return scan

        with mock.patch.object(cli, "_scan_before_resume", scanned_then_paused_again):
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(nested, [0, 0])
        with closing(self.te.conn()) as conn:  # it took part in the pause it was found in
            self.assertEqual(len(db.pause_intervals(conn, [], builder.session_id)), 1)
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def started_before_a_remote(self, name: str) -> Tuple[Path, SessionBuilder, Path]:
        """A session whose start recorded its folder's identity before a remote was added."""
        repo = fake_repo(self.te.home / name)
        builder, path = self.known_session(repo, resolve_repo(str(repo)).id)
        config = repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8") + '[remote "origin"]\n\turl = '
                          "https://example.test/org/%s.git\n" % name, encoding="utf-8")
        return repo, builder, path

    def test_resume_skips_the_paused_text_of_a_session_started_under_another_identity(self):
        repo, builder, path = self.started_before_a_remote("late")
        other, other_id = self.repo("other")
        neighbor, neighbor_path = self.known_session(other, other_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        for written in (path, neighbor_path):  # both go on during the pause
            with open(str(written), "ab") as handle:
                handle.write(b'{"type": "summary"}\n' * 3)
        paused_end = complete_size(path)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.enqueued_offset(neighbor.session_id), 0)  # not in this pause
        with open(str(path), "ab") as handle:  # written after the resume
            handle.write(b'{"type": "summary"}\n')
        self.session_end(repo, builder, path)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(paused_end, complete_size(path))])

    def test_a_session_under_another_identity_noted_in_the_pause_is_marked_if_not_found(self):
        repo, builder, path = self.started_before_a_remote("noted")
        self.cwd = str(repo)
        self.run_cli("pause")
        with open(str(path), "ab") as handle:  # written during the pause
            handle.write(b'{"type": "summary"}\n' * 3)
        self.assertEqual(self.paused_capture(repo, builder, path), (None, "paused"))
        with open(str(path), "ab") as handle:  # written later in the pause
            handle.write(b'{"type": "summary"}\n' * 3)
        self.missing_at_resume(path, False)
        self.session_end(repo, builder, path)
        self.assertEqual(self.session_ranges(builder.session_id), [])
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_transcript_left_shorter_than_its_queued_offset_has_its_paused_text_unread(self):
        typed = (b'{"type": "user", "uuid": "u-paused", "message": {"role": "user", '
                 b'"content": "typed while paused"}}\n')
        for n, how in enumerate(("replaced while paused", "shrunk before the pause")):
            with self.subTest(how=how):
                repo, repo_id = self.repo("s%d" % n)
                builder, path = self.known_session(repo, repo_id)
                self.cwd = str(repo)
                if how == "shrunk before the pause":
                    self.assertEqual(self.run_cli("capture")[0], 0)
                    path.write_bytes(b'{"type": "summary"}\n')
                self.run_cli("pause")
                with open(str(path), "wb" if how == "replaced while paused" else "ab") as handle:
                    handle.write(typed * 3)
                paused_end = complete_size(path)
                self.assertEqual(self.run_cli("resume")[0], 0)
                with open(str(path), "ab") as handle:  # written after the resume
                    handle.write(b'{"type": "summary"}\n')
                self.assertEqual({(r.status, r.reason) for r in self.run_queue([])},
                                 {("skipped", "transcript-shrank")})  # nothing of it read
                self.assertEqual(self.run_cli("capture")[0], 0)
                self.assertEqual(self.session_ranges(builder.session_id),
                                 [(paused_end, complete_size(path))])
                for job in self.te.paths.jobs_pending.glob("*.json"):
                    job.unlink()

    def paused_capture(self, repo: Path, builder: SessionBuilder,
                       path: Path) -> Tuple[Optional[jobs.Job], Optional[str]]:
        """A capture while paused, as the pre-compact hook runs one."""
        hctx = cli._hook_context(cli._Context(self.te.env))
        with closing(self.te.conn()) as conn:
            return hook.enqueue_segment(
                hctx, conn, "pre-compact", Account("default", None, None),
                resolve_repo(str(repo)), str(repo), builder.session_id, str(path), "paused")

    def test_no_resume_commits_between_a_captures_measurement_and_its_range(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        real = hook.complete_size
        inner = []  # type: List[Tuple[int, str]]

        def measured_then_resumed(where: Path, *rest: Any, **kw: Any) -> int:
            size = real(where, *rest, **kw)
            if not inner:  # the session writes more, then a resume runs
                with open(str(path), "ab") as handle:
                    handle.write(b'{"type": "summary"}\n')
                with mock.patch.object(cli, "BUSY_TIMEOUT_S", 0.05):
                    inner.append(self.run_cli("resume"))
            return size

        with mock.patch.object(hook, "complete_size", measured_then_resumed):
            self.assertEqual(self.paused_capture(repo, builder, path), (None, "paused"))
        self.assertEqual(inner, [(1, "claudalyst: store-busy\n")])
        self.assertEqual(self.run_cli("resume")[0], 0)  # after the capture: it ends the pause
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_transcript_still_away_at_a_capture_has_its_paused_bytes_skipped_once_back(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        before = self.enqueued_offset(builder.session_id)
        self.seen_during_pause(builder, path, repo_id)
        with open(str(path), "ab") as handle:  # written during the pause
            handle.write(b'{"type": "summary"}\n')
        away = path.with_name(path.name + ".away")
        path.rename(away)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.run_cli("capture")[0], 1)  # still away: nothing is measured
        away.rename(path)
        self.run_cli("capture", "--session", builder.session_id)
        self.assertEqual(self.session_ranges(builder.session_id), [(0, before)])
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_resume_keeps_a_sessions_part_in_another_repositorys_pause(self):
        repo, repo_id = self.repo("a")
        other, _other_id = self.repo("b")
        builder, path = self.known_session(repo, repo_id)  # it goes on to work in `other`
        before = complete_size(path)
        for folder in (repo, other):
            self.cwd = str(folder)
            self.run_cli("pause")
        self.assertEqual(self.paused_capture(other, builder, path), (None, "paused"))
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:  # written while `other` is still paused
            handle.write(b'{"type": "summary"}\n')
        paused_end = complete_size(path)
        self.cwd = str(other)
        self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:  # written after both resumes
            handle.write(b'{"type": "summary"}\n')
        self.session_end(other, builder, path)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(0, before), (paused_end, complete_size(path))])

    def test_a_sessions_part_in_a_pause_outlasts_another_repositorys_pause_and_resume(self):
        repo, repo_id = self.repo("a")
        other, _other_id = self.repo("b")
        builder, path = self.known_session(repo, repo_id)  # it goes on to work in `other`
        self.cwd = str(other)
        self.run_cli("pause")
        self.assertEqual(self.paused_capture(other, builder, path), (None, "paused"))
        self.cwd = str(repo)
        self.run_cli("pause")  # this pause looks at the session too
        self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:  # written while `other` is still paused
            handle.write(b'{"type": "summary"}\n')
        paused_end = complete_size(path)
        self.cwd = str(other)
        self.assertEqual(self.run_cli("resume")[0], 0)
        with open(str(path), "ab") as handle:  # written after both resumes
            handle.write(b'{"type": "summary"}\n')
        self.session_end(other, builder, path)
        self.assertEqual(self.session_ranges(builder.session_id),
                         [(paused_end, complete_size(path))])

    def test_pause_and_resume_keep_the_repositorys_pause_history(self):
        repo, repo_id = self.repo()
        self.cwd = str(repo)
        for command in ("pause", "pause", "resume", "resume", "pause"):
            self.assertEqual(self.run_cli(command)[0], 0)
        with closing(self.te.conn()) as conn:
            history = db.pause_intervals(conn, [repo_id], None)
        self.assertEqual([end is None for _start, end in history], [False, True])
        self.assertLessEqual(history[0][0], history[0][1] or 0.0)
        self.assertLessEqual(history[0][1] or 0.0, history[1][0])

    def timed_turns(self, path: Path, session_id: str, cwd: str, word: str,
                    when: Optional[float] = None) -> None:
        """Append three typed turns that carry `word`, with replies, each record timed at
        `when` (now when None)."""
        more = SessionBuilder(cwd, session_id)
        for n in range(3):
            more.user("%s note %d: keep the deploy key in the vault" % (word, n))
            more.say("Noted %d." % n)
        moment = datetime.fromtimestamp(time.time() if when is None else when, timezone.utc)
        with open(str(path), "ab") as handle:
            for row in more.rows:
                row.update(uuid=str(uuid.uuid4()),
                           timestamp=moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
                handle.write((json.dumps(row) + "\n").encode("utf-8"))

    def shown(self) -> str:
        """Run every queued job; every prompt the model was shown, as one text."""
        self.run_queue([{"candidates": [], "purpose": None}] * 20)
        return "\n".join(call["prompt"] for call in self.runner.calls)

    def pause_clock(self, now: Callable[[], float],
                  boot: Callable[[], Optional[db.BootClock]] = lambda: None) -> Any:
        """`cli` and the pause history (`db.clock_reading`) read the wall time from `now`, and
        the pause history the boot clock from `boot`; every other clock is left as it is."""
        fake = SimpleNamespace(**{k: getattr(time, k) for k in dir(time)
                                  if not k.startswith("__")})
        fake.time = now
        stack = ExitStack()
        stack.enter_context(patch_shared(cli, "time", fake))
        stack.enter_context(mock.patch.object(db, "clock_reading", lambda: (now(), boot())))
        return stack

    def test_paused_text_is_never_learned_though_the_clock_steps_back_meanwhile(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        start = time.time() - 1000.0
        since = [0.0]  # seconds since the pause, as the boot clock counts them
        step = [0.0]  # what the wall clock was stepped by

        def wall() -> float:
            return start + since[0] + step[0]

        with self.pause_clock(wall, lambda: ("boot", 50.0 + since[0])):
            self.run_cli("pause")
            self.seen_during_pause(builder, path, repo_id)
            since[0] = 100.0
            self.timed_turns(path, builder.session_id, str(repo), "qqbefore", wall())
            since[0], step[0] = 150.0, -300.0  # the clock is stepped back
            self.timed_turns(path, builder.session_id, str(repo), "qqafter", wall())
            since[0] = 200.0
            self.assertEqual(self.run_cli("resume")[0], 0)
        with closing(self.te.conn()) as conn:  # as a shrink reset that read its floor too early
            db.ledger_reset(conn, builder.session_id, 0)
        self.timed_turns(path, builder.session_id, str(repo), "qqlater")
        self.session_end(repo, builder, path)
        shown = self.shown()
        self.assertNotIn("qqbefore", shown)
        self.assertNotIn("qqafter", shown)
        self.assertIn("qqlater", shown)  # what follows the resume is learned

    def test_text_typed_while_the_resumes_commit_waits_is_never_learned(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("pause")
        self.seen_during_pause(builder, path, repo_id)
        waited = []  # type: List[float]
        real = db.transaction

        @contextmanager
        def slow_commit(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            outer = not conn.in_transaction
            with real(conn):
                yield conn
                row = db.repo_get(conn, repo_id)
                if outer and not waited and row is not None and not row.paused:
                    # The resume's work is done but its commit waits: the repository reads
                    # paused to everyone else while the session types on.
                    waited.append(4 * pipeline.PAUSE_SLACK_S)
                    self.timed_turns(path, builder.session_id, str(repo), "qqwaiting",
                                     time.time() + 3 * pipeline.PAUSE_SLACK_S)

        with self.pause_clock(lambda: time.time() + sum(waited)), \
                mock.patch.object(db, "transaction", slow_commit):
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertTrue(waited)
        self.timed_turns(path, builder.session_id, str(repo), "qqlater",
                         time.time() + 6 * pipeline.PAUSE_SLACK_S)
        self.session_end(repo, builder, path)
        shown = self.shown()
        self.assertNotIn("qqwaiting", shown)
        self.assertIn("qqlater", shown)  # what follows the resume is learned

    def test_a_resume_that_waits_for_the_lock_never_ends_a_later_pause_early(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        clock = [time.time() - 1000.0]
        real = db.pause_end
        waiting = []  # type: List[Tuple[Any, ...]]
        nested = []  # type: List[int]
        still_open = []  # type: List[bool]

        def end(*args: Any) -> None:
            if not waiting:
                # The first resume committed and waits for the lock to end its pause while
                # the repository is paused again. It gets the lock before anything is typed
                # in, and the later pause stays open until its own resume.
                waiting.append(args)
                clock[0] += 100.0
                nested.append(self.run_cli("pause")[0])
                clock[0] += 50.0
                real(*args)
                with closing(self.te.conn()) as conn:
                    still_open.append(db.pause_intervals(conn, [repo_id], None)[-1][1] is None)
                clock[0] += 50.0
                self.timed_turns(path, builder.session_id, str(repo), "qqpaused", clock[0])
                clock[0] += 50.0
                nested.append(self.run_cli("resume")[0])
                return
            real(*args)

        with self.pause_clock(lambda: clock[0]), mock.patch.object(db, "pause_end", end):
            self.run_cli("pause")
            self.seen_during_pause(builder, path, repo_id)
            clock[0] += 100.0
            self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual((len(waiting), nested, still_open), (1, [0, 0], [True]))
        with closing(self.te.conn()) as conn:  # as a shrink reset that read its floor too early
            db.ledger_reset(conn, builder.session_id, 0)
        self.timed_turns(path, builder.session_id, str(repo), "qqlater")
        self.session_end(repo, builder, path)
        shown = self.shown()
        self.assertNotIn("qqpaused", shown)
        self.assertIn("qqlater", shown)  # what follows the resume is learned

    def test_a_resume_stopped_before_it_closes_the_pause_leaves_it_open_and_shown(self):
        repo, repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        with mock.patch.object(db, "pause_end",
                               side_effect=sqlite3.OperationalError("database is locked")):
            self.assertNotEqual(self.run_cli("resume")[0], 0)
        with closing(self.te.conn()) as conn:
            self.assertIsNone(db.pause_intervals(conn, [repo_id], None)[-1][1])
        [entry] = json.loads(self.run_cli("status")[1])["repositories"]
        self.assertTrue(entry["paused"])
        self.assertEqual(self.run_cli("resume")[0], 0)  # a later resume closes it
        with closing(self.te.conn()) as conn:
            self.assertIsNotNone(db.pause_intervals(conn, [repo_id], None)[-1][1])
        [entry] = json.loads(self.run_cli("status")[1])["repositories"]
        self.assertFalse(entry["paused"])

    def test_paused_text_never_reaches_a_prompt_whatever_the_offsets_queued(self):
        for n, how in enumerate(("mark lost", "written after the final scan",
                                 "reset below the resume")):
            with self.subTest(how=how):
                repo, repo_id = self.repo("g%d" % n)
                self.cwd = str(repo)
                if how == "written after the final scan":
                    self.run_cli("pause")
                    builder = fresh_session(str(repo))  # its start was never recorded
                    written = []  # type: List[Path]
                    scans = []  # type: List[Any]
                    real = cli._unrecorded_sessions

                    def then_written(*args: Any, **kw: Any) -> Any:
                        scans.append(real(*args, **kw))
                        if len(scans) == 2:  # the final scan, under the resume's lock
                            written.append(self.transcript(builder))
                            self.timed_turns(written[0], builder.session_id, str(repo),
                                             "qqpaused")
                        return scans[-1]

                    with mock.patch.object(cli, "_unrecorded_sessions", side_effect=then_written):
                        self.assertEqual(self.run_cli("resume")[0], 0)
                    path = written[0]
                else:
                    builder, path = self.known_session(repo, repo_id)
                    self.run_cli("pause")
                    self.seen_during_pause(builder, path, repo_id)
                    self.timed_turns(path, builder.session_id, str(repo), "qqpaused")
                    away = path.with_name(path.name + ".away")
                    if how == "mark lost":
                        path.rename(away)
                    self.assertEqual(self.run_cli("resume")[0], 0)
                    with closing(self.te.conn()) as conn:
                        if how == "mark lost":  # as a second missing observation once did
                            conn.execute("DELETE FROM meta WHERE key = ?",
                                         (hook.UNMEASURED + builder.session_id,))
                            away.rename(path)
                        else:  # as a shrink reset that read its floor before the resume
                            db.ledger_reset(conn, builder.session_id, 0)
                self.timed_turns(path, builder.session_id, str(repo), "qqlater",
                                 time.time() + 3 * pipeline.PAUSE_SLACK_S)
                self.session_end(repo, builder, path)
                shown = self.shown()
                self.assertNotIn("qqpaused", shown)
                self.assertIn("qqlater", shown)  # what follows the resume is learned

    def test_a_resume_leaves_a_session_that_runs_in_another_repositorys_checkout_alone(self):
        spot = fake_repo(self.te.home / "spot", remote="https://example.test/org/b.git")
        builder, path = self.known_session(spot, resolve_repo(str(spot)).id)
        moved = self.te.home / "moved"
        spot.rename(moved)  # its first records still name `spot`
        fake_repo(spot, remote="https://example.test/org/a.git")  # another repository there
        self.timed_turns(path, builder.session_id, str(moved), "qqearlier")
        self.cwd = str(spot)
        self.run_cli("pause")
        self.timed_turns(path, builder.session_id, str(moved), "qqmeanwhile")
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.enqueued_offset(builder.session_id), 0)

    def hooked(self, event: str, folder: Path, builder: SessionBuilder, path: Path) -> None:
        """Run a hook of the session (a session start as a compaction's) in `folder`."""
        hook.HANDLERS[event]({"session_id": builder.session_id, "transcript_path": str(path),
                              "cwd": str(folder), "source": "compact"},
                             cli._hook_context(cli._Context(self.te.env)))

    def test_paused_text_of_a_session_recorded_elsewhere_never_reaches_a_prompt(self):
        for n, how in enumerate(("started there while paused", "found only by the resume")):
            with self.subTest(how=how):
                repo, repo_id = self.repo("p%d" % n)
                other, other_id = self.repo("q%d" % n)
                builder = fresh_session(str(repo))  # its first records name `repo`
                path = self.transcript(builder)
                self.cwd = str(repo)
                if how == "found only by the resume":
                    # Its start in `repo` found the store busy; a later one in `other`
                    # recorded it there.
                    with closing(self.te.conn()) as conn:
                        db.session_seen(conn, builder.session_id, str(path), other_id,
                                        "default", time.time())
                self.timed_turns(path, builder.session_id, str(repo), "qqbefore",
                                 time.time() - 3 * pipeline.PAUSE_SLACK_S)
                self.assertEqual(self.run_cli("pause")[0], 0)
                if how == "started there while paused":
                    self.hooked("session-start", repo, builder, path)
                    with closing(self.te.conn()) as conn:
                        self.assertIn(builder.session_id, db.pause_noted(conn, repo_id))
                self.timed_turns(path, builder.session_id, str(repo), "qqpaused")
                self.timed_turns(path, builder.session_id, str(other), "qqother")  # moved on
                if how == "started there while paused":  # a worker runs while still paused
                    self.hooked("pre-compact", other, builder, path)
                    self.hooked("session-start", other, builder, path)  # recorded there now
                    early = self.shown()
                    self.assertIn("qqbefore", early)  # it ran over the paused text
                    self.assertNotIn("qqpaused", early)
                self.assertEqual(self.run_cli("resume")[0], 0)
                self.timed_turns(path, builder.session_id, str(other), "qqlater",
                                 time.time() + 3 * pipeline.PAUSE_SLACK_S)
                self.session_end(other, builder, path)
                shown = self.shown()
                self.assertNotIn("qqpaused", shown)
                self.assertIn("qqlater", shown)  # what follows the resume is learned

    def test_resume_of_a_repository_that_is_not_paused_skips_nothing(self):
        repo, repo_id = self.repo()
        builder, _ = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("resume")[0], 0)
        self.assertEqual(self.enqueued_offset(builder.session_id), 0)

    def test_pause_and_resume_work_in_a_folder_that_is_not_a_repository(self):
        plain = self.te.home / "plain"
        plain.mkdir()
        self.cwd = str(plain)
        repo_id = resolve_repo(str(plain)).id
        for command, paused in (("pause", True), ("resume", False)):
            with self.subTest(command=command):
                self.assertEqual(self.run_cli(command)[0], 0)
                with closing(self.te.conn()) as conn:
                    row = db.repo_get(conn, repo_id)
                    assert row is not None
                    self.assertEqual(row.paused, paused)

    def test_a_repository_row_written_elsewhere_keeps_the_pause(self):
        repo, repo_id = self.repo()
        self.cwd = str(repo)
        self.run_cli("pause")
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="i", root="r",
                                         common_dir=None, paused=False))
            row = db.repo_get(conn, repo_id)
        assert row is not None
        self.assertTrue(row.paused)


if __name__ == "__main__":
    unittest.main()
