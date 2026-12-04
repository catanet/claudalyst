"""Tests for `capture` and the account a session is recorded under."""

import json
import shutil
import sqlite3
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple
from unittest import mock

from claudalyst import cli, db, gate, hook, jobs, pipeline
from claudalyst.accounts import resolve_account
from claudalyst.config import Config
from claudalyst.identity import Repo, resolve_repo
from claudalyst.transcript import complete_size
from tests.cli_support import HINT, MoreCase, fresh_session
from tests.fixtures.sessions import SessionBuilder
from tests.helpers import ScriptedRunner, fake_repo, patch_shared


class CaptureTest(MoreCase):
    def test_a_capture_marks_a_session_in_an_excluded_checkout_it_cannot_measure(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(private, repo_id)
        cap = 64
        with open(str(path), "ab") as handle:  # typed while excluded, still being written
            handle.write(b'{"type": "summary", "pad": "' + b"x" * (2 * cap))
        self.cwd = str(included)
        with self.small_scan_cap(cap):
            self.assertEqual(self.run_cli("capture", "--session", builder.session_id)[0], 1)
            self.exclude(None)
            with open(str(path), "ab") as handle:
                handle.write(b'"}\n')
                ended = handle.tell()
                handle.write(b'{"type": "summary"}\n')
            for _ in range(ended):  # a held mark moves on a scan's length per capture
                if self.run_cli("capture", "--session", builder.session_id)[0] == 0:
                    break
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                         [(ended, complete_size(path))])

    def test_capture_enqueues_one_fixed_range_with_the_hint_and_starts_a_worker(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--hint", HINT)[0], 0)
        [job] = self.pending()
        self.assertEqual((job["kind"], job["session_id"], job["repo_id"], job["start_offset"]),
                         ("segment", builder.session_id, repo_id, 0))
        self.assertEqual(job["end_offset"], complete_size(path))
        self.assertEqual(job["hint"], HINT)
        self.assertEqual(self.enqueued_offset(builder.session_id), job["end_offset"])
        self.assertEqual(len(self.spawned), 1)
        self.assertIn("worker", self.spawned[0].argv)

    def test_the_app_captures_as_the_command_does(self):
        from claudalyst import explain, review
        from claudalyst.app import data
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        ctx = cli._Context(self.te.env)
        job_id = data.capture_now(ctx)
        [job] = self.pending()
        self.assertEqual((job["id"], job["start_offset"], job["end_offset"]),
                         (job_id, 0, complete_size(path)))
        self.assertEqual(len(self.spawned), 1)
        with self.assertRaises(review.Refused) as again:  # nothing new since that checkpoint
            data.capture_now(ctx)
        self.assertNotEqual(explain.reason(again.exception.code), again.exception.code)

    def test_a_second_capture_never_overlaps_the_first(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("capture")
        first_end = self.pending()[0]["end_offset"]
        self.assertEqual(self.run_cli("capture")[0], 1)  # nothing new since the first range
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        starts = sorted(j["start_offset"] for j in self.pending())
        self.assertEqual(starts, [0, first_end])

    def test_hint_is_scrubbed_flattened_and_capped(self):
        repo, repo_id = self.repo()
        self.known_session(repo, repo_id)
        self.cwd = str(repo)
        secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        text = "line one %s\nline two %s %s" % (secret, self.te.home, "x" * 2000)
        self.assertEqual(self.run_cli("capture", "--hint", text)[0], 0)
        hint = self.pending()[0]["hint"]
        self.assertNotIn(secret, hint)
        self.assertNotIn(str(self.te.home), hint)
        self.assertNotIn("\n", hint)
        self.assertLessEqual(len(hint), cli.HINT_MAX)

    def test_hint_reaches_the_screen_prompt(self):
        repo, repo_id = self.repo()
        self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.run_cli("capture", "--hint", HINT)
        claimed = jobs.claim(self.te.paths, "default", time.time())
        assert claimed is not None
        runner = ScriptedRunner([{"candidates": [], "purpose": None}])
        with closing(self.te.conn()) as conn:
            deps = pipeline.Deps(paths=self.te.paths, conn=conn, cfg=Config(), runner=runner,
                                 clock=time.time, home=str(self.te.home))
            pipeline.process_job(claimed.job, deps)
        prompt = runner.calls[0]["prompt"]
        self.assertIn("<hint>", prompt)
        self.assertIn(HINT, prompt)

    def test_capture_with_a_session_id_selects_that_session(self):
        repo, repo_id = self.repo()
        older, _ = self.known_session(repo, repo_id)
        newer, _ = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--session", older.session_id)[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [older.session_id])
        self.assertEqual(self.enqueued_offset(newer.session_id), 0)

    def test_capture_without_the_flag_takes_the_latest_session(self):
        repo, repo_id = self.repo()
        self.known_session(repo, repo_id)
        newer, _ = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [newer.session_id])

    def test_a_session_of_another_repository_or_account_is_unknown(self):
        repo, repo_id = self.repo()
        other, other_id = self.repo("other")
        theirs, _ = self.known_session(other, other_id)
        foreign = fresh_session(str(repo))
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, foreign.session_id, str(self.transcript(foreign)), repo_id,
                            str(self.te.home / "acct"), time.time())
        self.cwd = str(repo)
        self.te.env["CLAUDE_CONFIG_DIR"] = str(self.te.home / ".claude")  # this shell's account
        for wanted in (theirs.session_id, foreign.session_id, "no-such-session"):
            with self.subTest(session=wanted):
                self.assertEqual(self.run_cli("capture", "--session", wanted),
                                 (1, "claudalyst: session-unknown\n"))
        self.assertEqual(self.pending(), [])

    def test_a_malformed_session_id_is_a_usage_error(self):
        for wanted in ("", "a b", "x" * 65, "../x"):
            with self.subTest(session=wanted):
                self.assertEqual(self.run_cli("capture", "--session", wanted)[0], 2)

    def test_capture_without_a_known_session_is_refused(self):
        repo, _ = self.repo()
        self.cwd = str(repo)
        rc, out = self.run_cli("capture")
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("claudalyst: "))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])

    def test_capture_refused_when_disabled_and_nothing_is_queued(self):
        repo, repo_id = self.repo()
        self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.te.env["CLAUDALYST_DISABLE"] = "1"
        self.assertEqual(self.run_cli("capture")[0], 1)
        self.assertEqual(self.pending(), [])

    def test_a_capture_refused_as_excluded_skips_what_the_session_wrote_so_far(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.exclude(repo)
        self.assertEqual(self.run_cli("capture")[0], 1)
        with open(str(path), "ab") as handle:  # typed while excluded
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 1)
        excluded = complete_size(path)
        self.exclude(None)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                         [(excluded, complete_size(path))])

    def two_checkouts(self) -> Tuple[Path, Path, str]:
        """Two checkouts of one repository, the second excluded by its path."""
        remote = "https://example.test/org/proj.git"
        included = fake_repo(self.te.home / "included" / "proj", remote=remote)
        private = fake_repo(self.te.home / "private" / "proj", remote=remote)
        self.exclude(private)
        return included, private, resolve_repo(str(included)).id

    def test_a_capture_from_an_excluded_checkout_skips_nothing_of_a_session_run_elsewhere(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(included, repo_id)
        self.cwd = str(private)
        self.assertEqual(self.run_cli("capture")[0], 1)
        self.cwd = str(included)
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                         [(0, complete_size(path))])

    def test_a_capture_skips_what_a_session_wrote_in_an_excluded_checkout(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(private, repo_id)
        self.cwd = str(included)
        self.assertEqual(self.run_cli("capture")[0], 1)
        excluded = complete_size(path)
        self.exclude(None)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                         [(excluded, complete_size(path))])

    def test_a_capture_skips_what_a_session_wrote_in_an_excluded_checkout_since_removed(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(private, repo_id)
        shutil.rmtree(str(private))
        self.cwd = str(included)
        self.assertEqual(self.run_cli("capture", "--session", builder.session_id)[0], 1)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def started_in(self, folder: Path) -> None:
        """A new session starts in `folder` (its hook's catch-up looks at the others)."""
        other = fresh_session(str(folder))
        hook.HANDLERS["session-start"]({"session_id": other.session_id, "cwd": str(folder),
                                        "transcript_path": str(self.transcript(other)),
                                        "source": "startup"},
                                       cli._hook_context(cli._Context(self.te.env)))

    def assert_skipped_not_queued(self, action: Callable[[Path], object],
                                  from_excluded: bool = False) -> None:
        """`action`, made in an included checkout (in the excluded one with `from_excluded`),
        treats a session that runs in an excluded checkout of the same repository as an
        excluded capture does: what it wrote is skipped, never queued, and a record it left
        unfinished is skipped through its line end. The transcript is dated before the action,
        so a resume keeps its offsets and only the action's own skip counts."""
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(private, repo_id)
        with open(str(path), "ab") as handle:  # a record still being written
            handle.write(b'{"type": "summary", "summary": "unfin')
        self.untouched(path)
        folder = private if from_excluded else included
        self.cwd = str(folder)
        action(folder)
        self.assertEqual([j for j in self.pending() if j["kind"] == "segment"], [])
        self.exclude(None)
        with open(str(path), "ab") as handle:
            handle.write(b'ished"}\n')
            seen = handle.tell()  # the unfinished record ends here
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("capture", "--session", builder.session_id)[0], 0)
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()
                          if j["kind"] == "segment"], [(seen, complete_size(path))])

    def test_a_session_start_skips_a_session_that_runs_in_an_excluded_checkout(self):
        self.assert_skipped_not_queued(self.started_in)

    def test_a_pause_skips_a_session_that_runs_in_an_excluded_checkout(self):
        self.assert_skipped_not_queued(lambda _: (self.run_cli("pause"), self.run_cli("resume")))

    def test_a_pause_from_the_excluded_checkout_a_session_runs_in_skips_it(self):
        self.assert_skipped_not_queued(lambda _: (self.run_cli("pause"), self.run_cli("resume")),
                                       from_excluded=True)

    def test_a_pause_from_an_excluded_checkout_queues_a_session_run_elsewhere_under_its_own(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(included, repo_id)
        before = complete_size(path)
        self.cwd = str(private)
        self.assertEqual(self.run_cli("pause")[0], 0)
        with open(str(path), "ab") as handle:  # it writes on during the pause
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("resume")[0], 0)
        resumed = complete_size(path)
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.cwd = str(included)
        self.assertEqual(self.run_cli("capture")[0], 0)
        self.assertEqual(sorted((j["start_offset"], j["end_offset"], j["cwd"])
                                for j in self.pending()),
                         [(0, before, str(included)),
                          (resumed, complete_size(path), str(included))])

    def paused_from_excluded(self, folder: Path) -> List[dict]:
        """A pause from the excluded checkout of a session of the repository that now runs in
        `folder`; the jobs it queued."""
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(included, repo_id)
        with open(str(path), "ab") as handle:
            handle.write(json.dumps({"type": "summary", "cwd": str(folder),
                                     "sessionId": builder.session_id}).encode() + b"\n")
        self.cwd = str(private)
        self.assertEqual(self.run_cli("pause")[0], 0)
        return self.pending()

    def test_a_pause_from_an_excluded_checkout_never_queues_under_another_repository(self):
        other = fake_repo(self.te.home / "other", remote="https://example.test/org/other.git")
        self.assertEqual(self.paused_from_excluded(other), [])

    def test_a_pause_from_an_excluded_checkout_never_queues_outside_a_repositorys_top_folder(
            self):
        outside = self.te.home / "outside"
        outside.mkdir()
        moved = fake_repo(self.te.home / "moved", remote="https://example.test/org/proj.git",
                          worktree=outside)
        self.assertEqual(self.paused_from_excluded(moved), [])

    def test_a_pause_skips_a_session_run_below_an_excluded_checkout_since_removed(self):
        included, private, repo_id = self.two_checkouts()
        (private / "src").mkdir()
        builder, path = self.known_session(private / "src", repo_id)
        shutil.rmtree(str(private))
        self.untouched(path)
        self.cwd = str(included)
        self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.enqueued_offset(builder.session_id), complete_size(path))

    def test_a_pause_runs_git_for_its_sessions_folders_before_its_write_transaction(self):
        included, private, repo_id = self.two_checkouts()
        self.known_session(included, repo_id)
        self.known_session(private, repo_id)
        self.cwd = str(private)
        held = []  # type: List[bool]
        under_lock = []  # type: List[str]
        real_transaction = db.transaction

        @contextmanager
        def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            held.append(True)
            try:
                with real_transaction(conn):
                    yield conn
            finally:
                held.pop()

        def watched(real: Callable[..., Repo]) -> Callable[..., Repo]:
            def resolve(folder: str, *args: Any, **kw: Any) -> Repo:
                if held:
                    under_lock.append(folder)
                return real(folder, *args, **kw)
            return resolve

        with mock.patch.object(db, "transaction", transaction), \
                mock.patch.object(gate, "resolve_repo", watched(gate.resolve_repo)), \
                patch_shared(cli, "resolve_repo", watched(cli.common.resolve_repo)):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual([j["cwd"] for j in self.pending()], [str(included)])
        self.assertEqual(under_lock, [])

    def test_a_pause_that_first_finds_its_repository_paused_runs_git_before_its_lock(self):
        included, private, repo_id = self.two_checkouts()
        _, path = self.known_session(included, repo_id)
        self.cwd = str(private)
        self.assertEqual(self.run_cli("pause")[0], 0)
        real_look = cli._folders_before_pause
        held = []  # type: List[bool]
        under_lock = []  # type: List[str]
        real_transaction = db.transaction
        resumed = []  # type: List[int]

        def write_on() -> None:
            with open(str(path), "ab") as handle:
                handle.write(b'{"type": "summary"}\n')

        def then_resumed(*args: Any) -> Dict[str, Repo]:
            found = real_look(*args)  # found it paused
            self.assertEqual(self.run_cli("resume")[0], 0)  # ended before this pause's lock
            resumed.append(path.stat().st_size)
            write_on()
            return found

        write_on()  # the session has grown when the pause first looks

        @contextmanager
        def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
            held.append(True)
            try:
                with real_transaction(conn):
                    yield conn
            finally:
                held.pop()

        def watched(real: Callable[..., Repo]) -> Callable[..., Repo]:
            def resolve(folder: str, *args: Any, **kw: Any) -> Repo:
                if held:
                    under_lock.append(folder)
                return real(folder, *args, **kw)
            return resolve

        with mock.patch.object(cli, "_folders_before_pause", then_resumed), \
                mock.patch.object(db, "transaction", transaction), \
                mock.patch.object(gate, "resolve_repo", watched(gate.resolve_repo)), \
                patch_shared(cli, "resolve_repo", watched(cli.common.resolve_repo)):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(under_lock, [])
        # What was written after the resume is queued, under the included checkout.
        self.assertIn((str(included), resumed[0], complete_size(path)),
                      [(j["cwd"], j["start_offset"], j["end_offset"]) for j in self.pending()])

    def test_a_pause_runs_git_once_for_a_folder_a_session_moved_to_after_its_first_look(self):
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(included, repo_id)
        moved = included / "src"
        moved.mkdir()
        real_look = cli._folders_before_pause

        def then_moved(*args: Any) -> Dict[str, Repo]:
            found = real_look(*args)
            with open(str(path), "ab") as handle:  # the session moves on after the first look
                handle.write(json.dumps({"type": "summary", "cwd": str(moved),
                                         "sessionId": builder.session_id}).encode() + b"\n")
            return found

        resolved = []  # type: List[str]

        def watched(real: Callable[..., Repo]) -> Callable[..., Repo]:
            def resolve(folder: str, *args: Any, **kw: Any) -> Repo:
                resolved.append(folder)
                return real(folder, *args, **kw)
            return resolve

        self.cwd = str(private)
        with mock.patch.object(cli, "_folders_before_pause", then_moved), \
                mock.patch.object(gate, "resolve_repo", watched(gate.resolve_repo)), \
                patch_shared(cli, "resolve_repo", watched(cli.common.resolve_repo)):
            self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual([j["cwd"] for j in self.pending()], [str(moved)])
        self.assertIn(str(moved), resolved)
        self.assertEqual(sorted(resolved), sorted(set(resolved)))

    def test_a_backfill_skips_a_session_that_runs_in_an_excluded_checkout(self):
        self.assert_skipped_not_queued(lambda _: self.run_cli("backfill"))

    def test_a_job_with_an_included_folder_skips_a_session_run_in_an_excluded_one(self):
        """The worker judges the session's own folder too: a job queued with another, included
        checkout's folder (queued before the exclusion) never reaches the model."""
        included, private, repo_id = self.two_checkouts()
        builder, path = self.known_session(private, repo_id)
        self.exclude(None)
        self.cwd = str(included)
        self.assertEqual(self.run_cli("capture")[0], 0)
        claimed = jobs.claim(self.te.paths, "default", time.time())
        assert claimed is not None
        self.assertEqual(claimed.job.cwd, str(included))
        runner = ScriptedRunner([])
        with closing(self.te.conn()) as conn:
            deps = pipeline.Deps(paths=self.te.paths, conn=conn,
                                 cfg=Config(), runner=runner,
                                 clock=time.time, home=str(self.te.home))
            self.exclude(private)
            results = pipeline.process_job(claimed.job, deps)
            committed = db.ledger_get(conn, builder.session_id).offset
        self.assertEqual([(r.status, r.reason) for r in results], [("skipped", "excluded")])
        self.assertEqual(runner.calls, [])
        self.assertEqual(committed, complete_size(path))

    def test_capture_usage_errors_are_2(self):
        for argv in (["capture", "--hint"], ["capture", "extra"], ["capture", "--bogus"],
                     ["capture", "--hint", "a", "--hint", "b"], ["capture", "--hint", "--session"],
                     ["capture", "--hint", "--hint"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 2)

    def test_a_valued_option_takes_a_value_that_only_looks_like_an_option(self):
        self.assertEqual(cli._parse(["--hint", "-x", "--yes"], ("--hint",), ("--yes",)),
                         ([], {"--hint": "-x", "--yes": True}))
        with self.assertRaises(cli._Usage):
            cli._parse(["--hint", "--yes"], ("--hint",), ("--yes",))


class OtherRootAccountTest(MoreCase):
    """Claude Code keeps its transcripts outside ~/.claude. A command takes its account from
    the shell's own environment; a session of another account is never adopted."""

    def setUp(self) -> None:
        super().setUp()
        self.root = self.te.home / ".config" / "claude"

    def recorded(self, repo: Path, repo_id: str) -> Tuple[SessionBuilder, str]:
        builder = fresh_session(str(repo))
        path = str(self.transcript(builder, self.root))
        key = resolve_account({}, path, self.te.home).key
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, builder.session_id, path, repo_id, key, time.time())
        return builder, key

    def scrubbed(self) -> None:
        self.te.env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"

    def test_an_unset_shell_runs_the_default_account_and_never_adopts_another(self):
        repo, repo_id = self.repo()
        builder, key = self.recorded(repo, repo_id)
        self.assertNotEqual(key, "default")
        self.transcript(fresh_session(str(repo)), self.root)  # an unrecorded session of it
        self.cwd = str(repo)
        for argv in (["capture"], ["capture", "--session", builder.session_id]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 1)
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])

    def test_backfill_of_an_unset_shell_reads_only_the_default_account(self):
        repo, repo_id = self.repo()
        self.recorded(repo, repo_id)
        mine = fresh_session(str(repo))
        self.transcript(mine)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual({(j["session_id"], j["account"]) for j in self.pending()},
                         {(mine.session_id, "default")})
        self.assertEqual(self.spawned[-1].argv[-2:], ["--account", "default"])

    def test_a_scrubbed_shell_names_the_account_by_a_recorded_session(self):
        repo, repo_id = self.repo()
        builder, key = self.recorded(repo, repo_id)
        path = self.root / "projects" / "slug" / (builder.session_id + ".jsonl")
        self.scrubbed()
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--session", builder.session_id)[0], 0)
        self.assertEqual({(j["session_id"], j["account"]) for j in self.pending()},
                         {(builder.session_id, key)})
        self.assertEqual(self.spawned[-1].env["CLAUDE_CONFIG_DIR"], str(self.root))
        with open(str(path), "ab") as handle:
            handle.write(b'{"type": "summary"}\n')
        self.assertEqual(self.run_cli("backfill", "--session", builder.session_id)[0], 0)
        self.assertEqual(self.spawned[-1].argv[-2:], ["--account", key])

    def test_a_scrubbed_default_session_sets_no_configuration_folder(self):
        repo, repo_id = self.repo()
        builder, _path = self.known_session(repo, repo_id)
        self.scrubbed()
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--session", builder.session_id)[0], 0)
        self.assertNotIn("CLAUDE_CONFIG_DIR", self.spawned[-1].env)
        self.assertEqual(self.spawned[-1].argv[-2:], ["--account", "default"])

    def test_a_scrubbed_shell_without_a_session_is_unknown(self):
        repo, repo_id = self.repo()
        self.recorded(repo, repo_id)
        self.known_session(repo, repo_id)
        self.scrubbed()
        self.cwd = str(repo)
        for argv in (["capture"], ["backfill"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv), (1, "claudalyst: account-unknown\n"))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])

    def test_a_session_whose_transcript_names_another_account_is_refused(self):
        repo, repo_id = self.repo()
        builder = fresh_session(str(repo))
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, builder.session_id, str(self.transcript(builder)), repo_id,
                            str(self.root), time.time())
        self.scrubbed()
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--session", builder.session_id),
                         (1, "claudalyst: account-unknown\n"))
        self.assertEqual(self.pending(), [])


class RootMismatchTest(MoreCase):
    def test_capture_and_backfill_refuse_a_folder_outside_its_repository_root(self):
        victim = self.te.home / "victim"
        victim.mkdir()
        evil = fake_repo(self.te.home / "evil", remote="https://example.test/org/proj.git",
                         worktree=victim)
        repo_id = resolve_repo(str(evil)).id
        self.known_session(evil, repo_id)
        self.transcript(fresh_session(str(evil)))
        self.cwd = str(evil)
        for command in ("capture", "backfill"):
            with self.subTest(command=command):
                self.assertEqual(self.run_cli(command), (1, "claudalyst: root-mismatch\n"))
        self.assertEqual(self.pending(), [])
        self.assertFalse((victim / ".claude").exists())


if __name__ == "__main__":
    unittest.main()
