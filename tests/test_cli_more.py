import errno
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import time
import unittest
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from unittest import mock

from claudalyst import (cli, db, deliver, gate, hook, items, jobs, lifetime, pipeline, safedir,
                        sync, transcript, upkeep_due)
from claudalyst.accounts import Account, resolve_account
from claudalyst.condense import condense
from claudalyst.config import CHOICES, Config, Limits
from claudalyst.identity import Repo, resolve_repo
from claudalyst.locks import Lock
from claudalyst.materialized import DONE, Row, Rows
from claudalyst.paths import ensure_dirs
from claudalyst.skillfile import content_hash, parse_skill_md, render_skill_md
from claudalyst.transcript import complete_size, parse, split_at_compactions
from tests.fixtures.sessions import CORRECTION, SessionBuilder
from tests.helpers import (ROOT, STUB, ScriptedRunner, fake_repo, fake_worktree, make_dir,
                           temp_env)

DAY = 86400.0
HINT = "the release steps we just worked out"


def _user_xattrs() -> bool:
    """Whether the temporary folder's file system keeps user extended attributes, which a
    purge retry needs to recognize the store root it was removing (`cli._root_is_recorded`)."""
    setxattr = getattr(os, "setxattr", None)
    if setxattr is None:
        return False
    probe = make_dir("claudalyst-xattr-")
    try:
        setxattr(str(probe), "user.claudalyst-probe", b"1")
        return True
    except OSError:
        return False
    finally:
        os.rmdir(str(probe))


USER_XATTRS = _user_xattrs()
NO_USER_XATTRS = "the temporary folder's file system keeps no user extended attributes"
needs_user_xattrs = unittest.skipUnless(USER_XATTRS, NO_USER_XATTRS)


def fresh_session(cwd: str) -> SessionBuilder:
    """A session of three typed turns with its own id."""
    b = SessionBuilder(cwd, str(uuid.uuid4()))
    b.user("write a helper that lists the config files")
    b.say("I will use os.path.join to build each path.")
    b.edit("src/files.py")
    b.user(CORRECTION)
    b.say("Understood, I switched the helper to pathlib.")
    b.edit("src/files.py")
    b.user("good, now add a test for it")
    b.say("Added the test.")
    return b


class MoreCase(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.te = stack.enter_context(temp_env())
        sealed = str(STUB) + os.pathsep + os.environ.get("PATH", "")
        stack.enter_context(mock.patch.dict(os.environ, {"PATH": sealed}))
        self.te.env["PATH"] = sealed
        self.spawned = []  # type: List[SimpleNamespace]
        stack.enter_context(mock.patch.object(cli, "spawn_detached", self.spawn))
        self.cwd = str(self.te.home)
        stack.enter_context(mock.patch.object(cli, "_cwd", lambda: self.cwd))

    def spawn(self, argv: Any, env: Any, cwd: Any, log_path: Any) -> int:
        self.spawned.append(SimpleNamespace(argv=list(argv), env=dict(env)))
        return 1

    def run_cli(self, *argv: str) -> Tuple[int, str]:
        out = io.StringIO()
        rc = cli.main(list(argv), self.te.env, out)
        return rc, out.getvalue()

    def repo(self, name: str = "proj") -> Tuple[Path, str]:
        path = fake_repo(self.te.home / name, remote="https://example.test/org/%s.git" % name)
        return path, resolve_repo(str(path)).id

    def transcript(self, builder: SessionBuilder, root: Optional[Path] = None,
                   age_days: float = 0.0) -> Path:
        folder = (root or self.te.home / ".claude") / "projects" / "slug"
        folder.mkdir(parents=True, exist_ok=True)
        path = builder.write(folder / (builder.session_id + ".jsonl"))
        when = time.time() - age_days * DAY
        os.utime(str(path), (when, when))
        return path

    def known_session(self, repo: Path, repo_id: str) -> Tuple[SessionBuilder, Path]:
        builder = fresh_session(str(repo))
        path = self.transcript(builder)
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, builder.session_id, str(path), repo_id, "default", time.time())
        return builder, path

    def pending(self) -> List[dict]:
        folder = self.te.paths.jobs_pending
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]

    def enqueued_offset(self, session_id: str) -> int:
        with closing(self.te.conn()) as conn:
            return db.ledger_get(conn, session_id).enqueued_offset

    def exclude(self, repo: Optional[Path]) -> None:
        """Exclude `repo` from learning; None ends the exclusion."""
        data = {"exclude_globs": [str(repo)]} if repo is not None else {}
        self.te.paths.config.write_text(json.dumps(data), encoding="utf-8")

    @staticmethod
    def untouched(path: Path) -> None:
        """Date the transcript's last write a minute back, well before a pause begun now."""
        old = time.time() - 60
        os.utime(str(path), (old, old))

    def small_scan_cap(self, cap: int = 256) -> ExitStack:
        """Every scan for a line end reads at most `cap` bytes, a quarter of it per read."""
        stack = ExitStack()
        stack.enter_context(mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap))
        stack.enter_context(mock.patch.multiple(hook, TAIL_SCAN_BYTES=cap,
                                                RESUME_SCAN_BYTES=cap // 4))
        return stack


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
                mock.patch.object(cli, "resolve_repo", watched(cli.resolve_repo)):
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
                mock.patch.object(cli, "resolve_repo", watched(cli.resolve_repo)):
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
                mock.patch.object(cli, "resolve_repo", watched(cli.resolve_repo)):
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

        return mock.patch.object(cli.os, "stat", denied)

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
        stack.enter_context(mock.patch.object(cli, "time", fake))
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


class StatusTest(MoreCase):
    def test_status_has_no_secret_item_text_transcript_path_or_home_path(self):
        repo, repo_id = self.repo()
        builder, path = self.known_session(repo, repo_id)
        text = "Keep zq7marker out of the output, because status shows counts only."
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=None))
            items.put(conn, items.Item(
                id=items.new_id("rule"), kind="rule", status="confirmed", user_scope=False,
                repos=[repo_id], requirements=[], origin_repo=repo_id, text=text, why="because"))
            account = str(self.te.home / "other-config")
            db.run_started(conn, "job-1", account, repo_id, 100.0)
            db.run_finished(conn, "job-1", "retry", "RunnerError", 101.0)
        rc, out = self.run_cli("status")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIn("repositories", data)
        for forbidden in ("zq7marker", str(path), str(self.te.home), builder.session_id):
            self.assertNotIn(forbidden, out)
        self.assertIn("RunnerError", out)
        self.assertIn(repo_id, out)

    def test_status_lists_stored_sync_conflicts_without_user_text(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=None))
            db.meta_set(conn, deliver.conflicts_key(repo_id), json.dumps([
                {"folder": "learned-x", "kind": sync.NO_ID},
                {"folder": "learned-y", "kind": "not-a-kind"},
                {"folder": "see /home/me/secret notes", "kind": sync.IO_ERROR},
                {"folder": ".claude/skills", "kind": sync.UNSAFE_PATH}]))
        [entry] = json.loads(self.run_cli("status")[1])["repositories"]
        self.assertEqual(entry["sync_conflicts"], [
            {"folder": "learned-x", "kind": sync.NO_ID},
            {"folder": ".claude/skills", "kind": sync.UNSAFE_PATH}])

    def test_status_works_on_an_empty_store(self):
        rc, out = self.run_cli("status")
        self.assertEqual(rc, 0)
        json.loads(out)

    def test_status_on_an_empty_machine_creates_nothing(self):
        nowhere = self.te.home / "no-store"
        self.te.env["CLAUDALYST_HOME"] = str(nowhere)
        rc, out = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["runs"], [])
        self.assertFalse(nowhere.exists())

    def test_status_hides_foreign_account_paths_and_scrubs_reasons(self):
        secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        with closing(self.te.conn()) as conn:
            db.run_started(conn, "job-1", "/elsewhere/account-folder", None, 100.0)
            db.run_finished(conn, "job-1", "retry", secret, 101.0)
            db.run_started(conn, "job-2", str(self.te.home / "acct"), None, 102.0)
        out = self.run_cli("status")[1]
        self.assertNotIn("/elsewhere", out)
        self.assertNotIn(secret, out)
        self.assertIn("<account>", out)
        self.assertIn("~/acct", out)

    def test_status_takes_no_arguments(self):
        self.assertEqual(self.run_cli("status", "extra")[0], 2)


class BackfillTest(MoreCase):
    def session(self, repo: Path, age_days: float, root: Optional[Path] = None) -> SessionBuilder:
        builder = fresh_session(str(repo))
        self.transcript(builder, root, age_days)
        return builder

    def test_backfill_no_worker_queues_without_spawning(self):
        from claudalyst.app import data
        repo, _ = self.repo()
        self.session(repo, 1)
        self.cwd = str(repo)
        ctx = cli._Context(self.te.env)
        preview = data.backfill_preview(ctx, cli.BACKFILL_DAYS)
        rc, output = self.run_cli("backfill", "--no-worker")
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.pending()), preview.sessions - preview.covered)
        self.assertTrue(self.pending())
        self.assertFalse(self.spawned)
        self.assertIn("claudalyst run", output)
        self.assertIn("claudalyst queue", output)

    def test_backfill_oldest_first_this_account_only(self):
        repo, repo_id = self.repo()
        other, _ = self.repo("other")
        newer = self.session(repo, 2)
        older = self.session(fake_repo(self.te.home / "proj2", remote="https://example.test/org/proj.git"), 5)
        self.session(other, 3)  # another repository
        self.session(repo, 40)  # outside the window
        foreign_root = self.te.home / "other-config"
        self.session(repo, 4, foreign_root)  # another account's folder
        self.cwd = str(repo)
        rc, out = self.run_cli("backfill")
        self.assertEqual(rc, 0, out)
        queued = sorted(self.pending(), key=lambda j: j["created"])
        self.assertEqual([j["session_id"] for j in queued], [older.session_id, newer.session_id])
        self.assertTrue(all(j["repo_id"] == repo_id and j["account"] == "default" for j in queued))
        self.assertEqual(len(self.spawned), 1)

    def test_backfill_refuses_an_unknown_session_in_any_shell(self):
        repo, repo_id = self.repo()
        other, other_id = self.repo("other")
        theirs, _ = self.known_session(other, other_id)
        self.session(repo, 1)
        self.cwd = str(repo)
        for scrub in (False, True):
            if scrub:
                self.te.env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
            for wanted in ("no-such-session", theirs.session_id):
                with self.subTest(scrubbed=scrub, session=wanted):
                    self.assertEqual(self.run_cli("backfill", "--session", wanted),
                                     (1, "claudalyst: session-unknown\n"))
        self.assertEqual((self.pending(), self.spawned), ([], []))

    def test_backfill_accepts_a_session_of_this_repository(self):
        repo, repo_id = self.repo()
        builder, _ = self.known_session(repo, repo_id)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("backfill", "--session", builder.session_id)[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [builder.session_id])

    def test_backfill_ranges_follow_what_is_already_enqueued(self):
        repo, repo_id = self.repo()
        builder = self.session(repo, 1)
        path = self.te.home / ".claude" / "projects" / "slug" / (builder.session_id + ".jsonl")
        size = complete_size(path)
        half = size // 2
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, builder.session_id, half)
        done = self.session(repo, 2)
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, done.session_id,
                                    complete_size(path.with_name(done.session_id + ".jsonl")))
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("backfill")[0], 0)
        [job] = self.pending()  # the fully enqueued session has an empty range
        self.assertEqual((job["session_id"], job["start_offset"], job["end_offset"]),
                         (builder.session_id, half, size))
        self.assertEqual(self.enqueued_offset(builder.session_id), size)
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual(len(self.pending()), 1)  # a second run adds nothing

    def test_days_narrows_the_window(self):
        repo, _ = self.repo()
        self.session(repo, 10)
        recent = self.session(repo, 1)
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("backfill", "--days", "3")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [recent.session_id])

    def test_a_paused_repository_is_not_backfilled(self):
        repo, _ = self.repo()
        self.session(repo, 1)
        self.cwd = str(repo)
        self.run_cli("pause")
        self.assertEqual(self.run_cli("backfill")[0], 1)
        self.assertEqual(self.pending(), [])

    def test_usage_errors_are_2(self):
        for argv in (["backfill", "--days"], ["backfill", "--days", "x"], ["backfill", "--days", "0"],
                     ["backfill", "--days", "-3"], ["backfill", "--days", "\u00b2"], ["backfill", "extra"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 2)

    def raw_transcript(self, lines: List[bytes], session_id: Optional[str] = None) -> str:
        session_id = session_id or str(uuid.uuid4())
        folder = self.te.home / ".claude" / "projects" / "slug"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (session_id + ".jsonl")).write_bytes(b"\n".join(lines) + b"\n")
        return session_id

    def test_only_an_absolute_recorded_folder_counts(self):
        repo, _ = self.repo()
        self.cwd = str(repo)  # a relative folder would resolve to the repository
        for hostile in (".", "src/..", "", "a\x00b", str(repo) + "\x00"):
            self.raw_transcript([json.dumps({"cwd": hostile}).encode("utf-8")])
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual(self.pending(), [])
        good = self.raw_transcript([json.dumps({"cwd": str(repo)}).encode("utf-8")])
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [good])

    def test_a_record_naming_another_session_is_not_attributed(self):
        repo, _ = self.repo()
        self.raw_transcript([json.dumps({"cwd": str(repo), "sessionId": "another"}).encode("utf-8")])
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual(self.pending(), [])

    def test_an_oversized_first_line_is_skipped_not_the_whole_transcript(self):
        repo, _ = self.repo()
        cap = 512
        big = b'{"pad": "' + b"x" * (cap + 10) + b'"}'
        good = self.raw_transcript([big, json.dumps({"cwd": str(repo)}).encode("utf-8")])
        self.cwd = str(repo)
        with mock.patch.object(transcript, "LINE_MAX", cap):
            self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [good])

    def test_a_folder_named_only_beyond_the_head_is_not_read_for(self):
        repo, _ = self.repo()
        self.session(repo, 1)
        self.cwd = str(repo)
        with mock.patch.object(transcript, "HEAD_BYTES", 64):  # shorter than the first record
            self.assertEqual(self.run_cli("backfill")[0], 0)
        self.assertEqual(self.pending(), [])


class PurgeTest(MoreCase):
    def test_confirmed_purge_of_an_older_store_skips_the_migration_backup(self):
        with closing(self.te.conn()) as conn:
            conn.execute("PRAGMA user_version = 10")
        with mock.patch.object(db, "_backup_before_migrate", side_effect=OSError(errno.ENOSPC, "disk full")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.te.paths.root.exists())

    def learned(self, repo: Path, repo_id: str, folder: str, item_id: str, id_in_file: str) -> Path:
        skill = repo / ".claude" / "skills" / folder
        skill.mkdir(parents=True)
        text = render_skill_md("x", "Use when testing", "## When to use\nAlways.", id_in_file, 1, False)
        (skill / "SKILL.md").write_text(text, encoding="utf-8")
        st = skill.stat()  # recorded as sync records the folder it writes
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(repo)).put(Row(
                item_id, folder, content_hash(text), 1, {"SKILL.md": content_hash(text)}, DONE,
                dirs=(), ident=(st.st_dev, st.st_ino)))
        return skill

    def recorded_repo(self) -> Tuple[Path, str]:
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        return repo, repo_id

    def named(self, out: str, part: str) -> List[str]:
        """The lines after `purged` that name `part`."""
        return [ln for ln in out.splitlines() if ln != "purged" and part in ln]

    def test_purge_needs_yes_and_touches_only_id_folders(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        ours = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        swapped = self.learned(repo, repo_id, "learned-swapped", "s-000000000002", "s-00000000ffff")
        lookalike = repo / ".claude" / "skills" / "learned-mine"
        lookalike.mkdir()
        (lookalike / "SKILL.md").write_text("---\nname: mine\ndescription: x\n---\nmine\n",
                                            encoding="utf-8")
        plain = repo / ".claude" / "skills" / "my-own"
        plain.mkdir()
        (plain / "SKILL.md").write_text("mine", encoding="utf-8")
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("/.claude/skills/learned-*/\n", encoding="utf-8")
        ignore = repo / ".gitignore"
        ignore.write_text("build/\n", encoding="utf-8")
        stray = self.te.paths.root / "notes-of-mine.txt"
        stray.write_text("keep", encoding="utf-8")

        self.assertEqual(self.run_cli("purge")[0], 1)
        self.assertEqual(self.run_cli("purge", "--no")[0], 2)
        self.assertTrue(ours.is_dir() and self.te.paths.db.exists())

        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(ours.exists())
        self.assertTrue(swapped.is_dir())  # the id in the file is not the recorded one
        self.assertTrue(lookalike.is_dir() and plain.is_dir())
        self.assertEqual(exclude.read_text(encoding="utf-8"), "/.claude/skills/learned-*/\n")
        self.assertEqual(ignore.read_text(encoding="utf-8"), "build/\n")
        self.assertFalse(self.te.paths.db.exists())
        self.assertFalse(self.te.paths.skills.exists())
        self.assertEqual(stray.read_text(encoding="utf-8"), "keep")

    def test_purge_removes_the_learned_folders_of_every_checkout(self):
        repo, repo_id = self.repo()
        wt = fake_worktree(repo, self.te.home / "wt")
        self.assertEqual(resolve_repo(str(wt)).id, repo_id)
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        main = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        other = self.learned(wt, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(main.exists() or other.exists())
        self.assertFalse(self.te.paths.db.exists())

    def test_a_file_changed_by_the_user_is_kept_with_its_folder(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        extra = skill / "notes.md"
        extra.write_text("mine", encoding="utf-8")  # not listed in the row
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(extra.read_text(encoding="utf-8"), "mine")

    def test_a_changed_skill_md_is_kept_and_named_by_purge(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        with open(str(skill / "SKILL.md"), "a", encoding="utf-8") as handle:
            handle.write("A line of my own.\n")
        changed = (skill / "SKILL.md").read_text(encoding="utf-8")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), changed)
        self.assertFalse(self.te.paths.db.exists())
        self.assertTrue([ln for ln in out.splitlines() if ln != "purged" and "learned-ours" in ln])

    def test_a_missing_checkout_is_skipped_and_named_by_purge(self):
        repo, repo_id = self.repo()
        wt = fake_worktree(repo, self.te.home / "wt")
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        main = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        other = self.learned(wt, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        away = self.te.home / "wt-away"
        wt.rename(away)  # unmounted or moved at purge time
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(main.exists())  # the present checkout is still cleaned
        self.assertFalse(self.te.paths.db.exists())
        lines = out.splitlines()
        self.assertIn("purged", lines)
        self.assertTrue([ln for ln in lines if ln != "purged" and "~/wt" in ln])
        self.assertFalse([ln for ln in lines if str(self.te.home) in ln])  # home shown as ~
        away.rename(wt)
        self.assertTrue(other.is_dir())  # left for the user to delete by hand

    def test_a_checkout_whose_rows_purge_could_not_reach_is_named(self):
        _, repo_id = self.recorded_repo()
        mount = self.te.home / "mnt"
        mount.mkdir()  # an unmounted mount point: the folder stays, empty
        with closing(self.te.conn()) as conn:
            for root, state in ((mount, DONE), (self.te.home / "gone-a", "pending"),
                                (self.te.home / "gone-b", "removing")):
                Rows(conn, repo_id, str(root)).put(Row("s-000000000001", "learned-ours", "h", 1,
                                                       {"SKILL.md": "h"}, state))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.db.exists())
        for root in ("~/mnt", "~/gone-a", "~/gone-b"):
            self.assertEqual(len(self.named(out, root)), 1, root)

    def test_a_folder_whose_id_line_was_removed_is_kept_and_named_by_purge(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        lines = (skill / "SKILL.md").read_text(encoding="utf-8").splitlines(True)
        (skill / "SKILL.md").write_text("".join(ln for ln in lines if "s-000000000001" not in ln),
                                        encoding="utf-8")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(skill.is_dir())
        self.assertTrue(self.named(out, "learned-ours"))

    def test_a_folder_that_is_not_a_store_is_never_touched(self):
        root = self.te.home / "mine"
        for name in ("logs", "skills", "archive"):
            (root / name).mkdir(parents=True)
            (root / name / "keep.txt").write_text("keep", encoding="utf-8")
        (root / "config.json").write_text("{}", encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(root)
        before = sorted(str(p) for p in root.rglob("*"))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: not-a-store"))
        self.assertEqual(sorted(str(p) for p in root.rglob("*")), before)

    def test_a_mistyped_home_with_files_is_used_but_never_purged(self):
        mine = self.te.home / "mine"
        (mine / "docs").mkdir(parents=True)
        (mine / "notes.txt").write_text("keep", encoding="utf-8")
        (mine / "docs" / "a.txt").write_text("keep", encoding="utf-8")
        (mine / "skills").mkdir()
        (mine / "skills" / "mine.md").write_text("keep", encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(mine)
        self.assertEqual(self.run_cli("review")[0], 0)  # the store works there ...
        self.assertTrue((mine / "state.db").exists())
        self.assertFalse((mine / ".claudalyst-store").exists())
        rc, out = self.run_cli("purge", "--yes")  # ... but is never purged
        self.assertEqual((rc, out.strip()), (1, "claudalyst: not-a-store"))
        for kept in ("notes.txt", "docs/a.txt", "skills/mine.md"):
            self.assertEqual((mine / kept).read_text(encoding="utf-8"), "keep")

    def test_purge_refuses_while_a_worker_or_upkeep_holds_a_lock(self):
        self.te.conn().close()
        held = [Lock(self.te.paths.locks / name, 600.0)
                for name in ("slot-0.lock", "slot-7.lock", upkeep_due.LOCK_NAME)]
        for lock in held:
            with self.subTest(lock=lock.path.name):
                self.assertTrue(lock.acquire())
                self.assertEqual(self.run_cli("purge", "--yes"),
                                 (1, "claudalyst: store-busy\n"))
                self.assertTrue(self.te.paths.db.exists())
                lock.release()
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.db.exists())

    def test_purge_marks_the_store_while_it_runs_and_writers_are_refused(self):
        self.te.conn().close()
        seen = []

        def during(ctx, conn, repo_id, root):
            seen.append((self.te.paths.purging.exists(), self.run_cli("pause")))
            return True

        row = [("repo", "/nowhere")]
        with mock.patch.object(cli, "checkouts", return_value=row), \
                mock.patch.object(cli, "_purge_checkout", during):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(seen, [(True, (1, "claudalyst: store-busy\n"))])
        self.assertFalse(self.te.paths.root.exists())

    def test_an_incomplete_purge_does_not_leave_writers_blocked(self):
        self.te.conn().close()
        with mock.patch.object(cli.shutil, "rmtree", side_effect=OSError("denied")):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
        self.assertFalse(self.te.paths.purging.exists())

    def test_a_refused_purge_leaves_no_lock_behind(self):
        self.te.conn().close()
        busy = Lock(self.te.paths.locks / "slot-1.lock", 600.0)
        self.assertTrue(busy.acquire())
        self.addCleanup(busy.release)
        self.run_cli("purge", "--yes")
        self.assertEqual(sorted(p.name for p in self.te.paths.locks.iterdir()),
                         ["slot-1.lock"])

    def test_purge_refuses_while_another_process_holds_the_store_shared(self):
        self.te.conn().close()
        folder = lifetime.lock_dir(self.te.paths)
        folder.mkdir()
        holder = folder / "shared-other.lock"
        holder.write_text(json.dumps({"host": socket.gethostname(), "pid": os.getppid(),
                                      "time": time.time(), "token": "t"}), encoding="utf-8")
        with mock.patch.object(lifetime, "WAIT_S", 0.1):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertTrue(self.te.paths.db.exists())
        holder.unlink()
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.root.exists() or folder.exists())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_purge_through_a_link_waits_for_a_hold_taken_through_the_real_path(self):
        self.te.conn().close()
        link = self.te.home / "link-store"
        link.symlink_to(self.te.paths.root, target_is_directory=True)
        folder = lifetime.lock_dir(self.te.paths)  # a hold another process took by the real path
        folder.mkdir()
        (folder / "shared-other.lock").write_text(json.dumps({
            "host": socket.gethostname(), "pid": os.getppid(), "time": time.time(),
            "token": "t"}), encoding="utf-8")
        self.te.env["CLAUDALYST_HOME"] = str(link)
        with mock.patch.object(lifetime, "WAIT_S", 0.1):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertTrue(self.te.paths.db.exists())

    def test_a_command_that_cannot_publish_its_hold_does_not_touch_the_store(self):
        self.te.conn().close()
        before = self.te.paths.config.exists()
        failing = OSError(28, "No space left on device")
        with mock.patch.object(lifetime.Lock, "acquire", side_effect=failing):
            self.assertEqual(self.run_cli("config", "set", "git_exclude", "off"),
                             (1, "claudalyst: store-busy\n"))
        self.assertEqual(self.te.paths.config.exists(), before)

    def test_a_failed_database_removal_keeps_the_store_and_its_notices_for_a_retry(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        (skill / "notes.md").write_text("mine", encoding="utf-8")  # kept for the user's file
        real = cli._unlink
        failed = []

        def unlink(path):
            if path == self.te.paths.db and not failed:
                failed.append(path)
                raise PermissionError(13, "denied")
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes"),
                             (1, "claudalyst: purge-incomplete\n"))
        self.assertTrue(cli._is_store(self.te.paths) and self.te.paths.db.exists())
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(skill.is_dir())
        self.assertEqual(len(self.named(out, "learned-ours")), 1)  # the retry still names it

    def kept_and_removed(self) -> Tuple[Path, Path, str]:
        """learned-a, kept for a file of the user's, and learned-b, removed; and the repo id."""
        repo, repo_id = self.recorded_repo()
        kept = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        (kept / "notes.md").write_text("mine", encoding="utf-8")
        other = self.learned(repo, repo_id, "learned-b", "s-000000000002", "s-000000000002")
        return kept, other, repo_id

    def test_uninstall_purge_finishes_the_record_after_the_store_root_went(self):
        from claudalyst import lifecycle
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(cli, "_say_left", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        self.assertFalse(self.te.paths.root.exists())
        record = cli._left_path(self.te.paths)
        self.assertTrue(record.is_file())
        with mock.patch.object(lifecycle, "uninstall") as uninstall:
            rc, out = self.run_cli("uninstall", "--purge", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.named(out, kept.name))
        self.assertFalse(record.exists())
        uninstall.assert_called_once()

    def test_a_purge_stopped_right_after_keeping_a_folder_names_it_when_one_finishes(self):
        kept, other, _ = self.kept_and_removed()
        real = sync._remove_folder

        def remove(skills: Any, rows: Any, name: str, *rest: Any) -> bool:
            if name == other.name:
                raise KeyboardInterrupt  # after learned-a's row was dropped
            return real(skills, rows, name, *rest)

        with mock.patch.object(sync, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists() or other.exists())
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_sidecar_that_cannot_go_keeps_the_database_and_its_notices(self):
        kept, _, repo_id = self.kept_and_removed()
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(self.te.home / "gone")).put(
                Row("s-000000000003", "learned-c", "h", 1, {"SKILL.md": "h"}, DONE))
        wal = Path(str(self.te.paths.db) + "-wal")
        real = cli._unlink
        failed = []  # type: List[Path]

        def unlink(path: Path) -> None:
            if path == wal and not failed:
                failed.append(path)
                raise PermissionError(13, "denied")
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes"),
                             (1, "claudalyst: purge-incomplete\n"))
        self.assertTrue(cli._is_store(self.te.paths) and self.te.paths.db.exists())
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)
        self.assertEqual(len(self.named(out, "~/gone")), 1)

    def test_a_late_removal_failure_keeps_the_store_and_its_notices_for_a_retry(self):
        for entry in ("marker", "purging"):
            with self.subTest(failing=entry):
                kept, _, _ = self.kept_and_removed()
                failing = getattr(self.te.paths, entry)
                real = cli._unlink

                def unlink(path: Path, failing: Path = failing) -> None:
                    if path == failing:
                        raise PermissionError(13, "denied")
                    real(path)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertFalse(self.te.paths.root.exists())
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def test_a_kept_folder_whose_checkout_went_before_the_retry_names_the_checkout(self):
        # Nothing at its path, another checkout there, or one with a same-named folder.
        for theirs in (None, "", "learned-a"):
            with self.subTest(theirs=theirs):
                kept, _, _ = self.kept_and_removed()
                real = cli._unlink

                def unlink(path: Path) -> None:
                    if path == self.te.paths.db:
                        raise PermissionError(13, "denied")
                    real(path)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes")[0], 1)
                repo, moved = kept.parent.parent.parent, self.te.home / "moved"
                repo.rename(moved)
                if theirs is not None:
                    other = fake_repo(repo, remote="https://example.test/org/other.git")
                    (other / ".claude" / "skills" / theirs).mkdir(parents=True)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertEqual(len(self.named(out, "~/proj")), 1)
                self.assertTrue((moved / ".claude" / "skills" / "learned-a" / "notes.md").exists())
                if theirs:
                    self.assertTrue((repo / ".claude" / "skills" / theirs).is_dir())
                for checkout in (repo, moved):
                    shutil.rmtree(str(checkout), ignore_errors=True)
                ensure_dirs(self.te.paths)

    def test_a_kept_folder_is_named_whichever_lookup_of_its_skills_folder_fails(self):
        # `skills_dir_for` answers None on an error: the kept folder is still named, on its own
        # line or on its checkout's.
        real = sync.skills_dir_for
        failing = 0
        calls = []  # type: List[int]
        while not failing or len(calls) > failing:  # until a purge makes no later lookup
            failing += 1
            with self.subTest(failing=failing):
                kept, _, _ = self.kept_and_removed()
                calls = []

                def lookup(*args: Any, failing: int = failing) -> Optional[Path]:
                    calls.append(1)
                    return None if len(calls) == failing else real(*args)

                with mock.patch.object(sync, "skills_dir_for", lookup):
                    rc, out = self.run_cli("purge", "--yes")
                self.assertGreaterEqual(len(calls), failing)  # the failure was met
                self.assertEqual(rc, 0)
                self.assertTrue((kept / "notes.md").exists())
                self.assertEqual(len(self.named(out, "~/proj")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def test_a_purge_killed_after_its_database_went_is_finished_by_its_retry(self):
        for stop in ("killed", "unrecorded"):
            with self.subTest(stop=stop):
                if stop == "killed" and not USER_XATTRS:  # only its retry identifies the root
                    self.skipTest(NO_USER_XATTRS)
                kept, _, _ = self.kept_and_removed()
                real = cli._unlink

                def unlink(path: Path) -> None:
                    real(path)
                    if path == self.te.paths.db:
                        raise KeyboardInterrupt  # before the root went or anything was named

                def unwritable(path: Path, text: str) -> None:
                    raise OSError(28, "no space left")

                if stop == "killed":
                    with mock.patch.object(cli, "_unlink", unlink):
                        with self.assertRaises(KeyboardInterrupt):
                            self.run_cli("purge", "--yes")
                else:  # what it leaves cannot be recorded: nothing that marks the store goes
                    with mock.patch.object(cli, "atomic_write_text", unwritable):
                        self.assertEqual(self.run_cli("purge", "--yes"),
                                         (1, "claudalyst: purge-incomplete\n"))
                    self.assertTrue(cli._is_store(self.te.paths))
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertFalse(self.te.paths.root.exists())
                self.assertFalse(lifetime.lock_dir(self.te.paths).exists())  # nothing beside
                self.assertTrue(kept.is_dir())
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                ensure_dirs(self.te.paths)

    def killed_after_the_database(self) -> None:
        """Run a purge that is killed right after the store's database was removed."""
        real = cli._unlink

        def unlink(path: Path) -> None:
            real(path)
            if path == self.te.paths.db:
                raise KeyboardInterrupt

        with mock.patch.object(cli, "_unlink", unlink):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")

    def tree(self, top: Path) -> Dict[str, Any]:
        """Every entry under `top`, links not followed: relative path -> its content (a file's
        bytes, a link's target, None for a folder)."""
        found = {}  # type: Dict[str, Any]
        for folder, subfolders, files in os.walk(str(top)):
            for name in subfolders + files:
                path = Path(folder) / name
                found[str(path.relative_to(top))] = (
                    ("link", os.readlink(str(path))) if path.is_symlink()
                    else None if path.is_dir() else path.read_bytes())
        return found

    @needs_user_xattrs
    def test_a_record_beside_a_folder_that_is_not_a_store_never_makes_it_one(self):
        root = self.te.paths.root
        behind = self.te.home / "behind"  # what the link reaches, which stays as it is

        def mine_in(entry: Path) -> None:
            entry.mkdir()
            (entry / "mine.txt").write_text("mine", encoding="utf-8")

        def link(entry: Path) -> None:
            behind.mkdir()
            (behind / "sentinel.txt").write_text("sentinel", encoding="utf-8")
            entry.symlink_to(behind)

        def config(entry: Path) -> None:
            self.te.paths.config.write_text("{}", encoding="utf-8")

        for name, put in (("a file in a store folder", mine_in), ("a link", link),
                          ("a configuration", config)):
            with self.subTest(case=name):
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                (root / "notes.txt").write_text("notes", encoding="utf-8")  # the user's folder
                put(self.te.paths.logs)
                before = (self.tree(root), self.tree(behind) if behind.exists() else None)
                for _ in range(2):
                    rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual((rc, out.splitlines()[-1]),
                                     (1, "claudalyst: purge-incomplete"))
                    self.assertFalse(cli._is_store(self.te.paths))
                    self.assertEqual((self.tree(root), self.tree(behind) if behind.exists()
                                      else None), before)  # nothing touched, contents included
                    self.assertTrue(record.exists())
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                shutil.rmtree(str(kept.parent.parent.parent))
                shutil.rmtree(str(record.parent))
                if self.te.paths.logs.is_symlink():
                    self.te.paths.logs.unlink()
                    shutil.rmtree(str(behind))
                shutil.rmtree(str(root))
                ensure_dirs(self.te.paths)

    @needs_user_xattrs
    def test_a_retry_removes_only_the_empty_store_folders_a_killed_purge_left(self):
        for extra in (None, "notes.txt"):
            with self.subTest(extra=extra):
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                self.te.paths.jobs_pending.mkdir(parents=True)  # empty folders only
                self.te.paths.logs.mkdir()
                if extra is not None:
                    (self.te.paths.root / extra).write_text("mine", encoding="utf-8")
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                self.assertFalse(lifetime.lock_dir(self.te.paths).exists())
                left = (sorted(os.listdir(str(self.te.paths.root)))
                        if self.te.paths.root.exists() else [])
                self.assertEqual(left, [] if extra is None else [extra])
                shutil.rmtree(str(kept.parent.parent.parent))
                if self.te.paths.root.exists():
                    shutil.rmtree(str(self.te.paths.root))
                ensure_dirs(self.te.paths)

    def test_a_retry_leaves_a_root_it_cannot_identify_as_the_purged_one(self):
        # The folder at the store's path now is not the one the stopped purge was removing
        # (moved and replaced, or deleted and made again with the old identity, as a reused
        # inode number gives it, directly or behind a link), or the record names no identity.
        root = self.te.paths.root
        real = self.te.home / "real-store"
        moved = self.te.home / "moved-store"

        def rewrite(change: Callable[[Dict[str, Any]], None]) -> None:
            record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
            text = json.loads(record.read_text(encoding="utf-8"))
            change(text)
            record.write_text(json.dumps(text), encoding="utf-8")

        def replaced() -> None:
            root.rename(moved)
            root.mkdir()

        def replaced_behind_the_link() -> None:
            real.rename(moved)
            real.mkdir()

        def made_again() -> None:
            shutil.rmtree(str(root))
            root.mkdir()
            rewrite(lambda t: t.update(root=list(cli._root_identity(root))))

        def made_again_behind_the_link() -> None:
            shutil.rmtree(str(real))
            real.mkdir()
            rewrite(lambda t: t.update(root=list(cli._root_identity(root))))

        def link_whose_folder_went() -> None:
            shutil.rmtree(str(real))

        def unrecorded() -> None:
            def drop(text: Dict[str, Any]) -> None:
                del text["root"], text["token"]
            rewrite(drop)

        cases = [(False, replaced), (False, made_again), (False, unrecorded)]
        if os.name != "nt":
            cases += [(True, replaced_behind_the_link), (True, made_again_behind_the_link),
                      (True, link_whose_folder_went)]
        for linked, change in cases:
            with self.subTest(case=change.__name__):
                if linked:
                    root.rename(real)
                    root.symlink_to(real, target_is_directory=True)
                record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                kept, _, _ = self.kept_and_removed()
                self.killed_after_the_database()
                change()
                if root.is_dir():
                    self.te.paths.logs.mkdir(exist_ok=True)  # store-shaped: an empty folder
                before = self.tree(root)
                rc, out = self.run_cli("purge", "--yes")
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.lexists(str(root)))
                self.assertEqual(self.tree(root), before)  # nothing at the path touched
                self.assertTrue(self.named(out, "~/" + root.name))  # the user is told
                self.assertEqual(len(self.named(out, "learned-a")), 1)
                self.assertFalse(record.exists())
                shutil.rmtree(str(kept.parent.parent.parent))
                for path in (root, real, moved):
                    if path.is_symlink():
                        path.unlink()
                    elif path.exists():
                        shutil.rmtree(str(path))
                ensure_dirs(self.te.paths)

    def test_a_store_made_again_at_the_path_is_purged_and_the_moved_one_is_left(self):
        # The stopped purge's root was moved away and a store made at its path since: the retry
        # purges that store as any purge does, still names what the stopped purge kept, and
        # touches nothing in the moved folder.
        root, moved = self.te.paths.root, self.te.home / "moved-store"
        kept, _, _ = self.kept_and_removed()
        self.killed_after_the_database()
        root.rename(moved)
        ensure_dirs(self.te.paths)
        before = self.tree(moved)
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(root.exists())
        self.assertEqual(self.tree(moved), before)
        self.assertTrue(kept.is_dir())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_retry_leaves_a_root_whose_folder_could_not_be_marked(self):
        # A file system without extended attributes: the retry cannot identify the root.
        root = self.te.paths.root
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(os, "setxattr", create=True,
                               side_effect=OSError(errno.ENOTSUP, "not supported")):
            self.killed_after_the_database()
        self.te.paths.logs.mkdir()  # store-shaped: an empty store folder
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(self.te.paths.logs.is_dir())
        self.assertTrue(self.named(out, "~/" + root.name))
        self.assertFalse(record.exists())
        self.assertTrue(kept.is_dir())

    @needs_user_xattrs
    def test_a_retry_that_cannot_check_the_root_refuses_and_keeps_its_record(self):
        kept, _, _ = self.kept_and_removed()
        self.killed_after_the_database()
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        with mock.patch.object(cli, "_root_is_recorded",
                               side_effect=PermissionError(13, "denied")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.splitlines()[-1]), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.root.is_dir() and record.exists())
        self.assertEqual(len(self.named(out, "learned-a")), 1)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)  # checkable again: it finishes
        self.assertFalse(self.te.paths.root.exists() or record.exists())
        self.assertTrue(kept.is_dir())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_store_root_that_can_never_be_removed_is_named_and_the_purge_ends(self):
        # Its parent folder does not allow it: the plain root, or the link to a linked store.
        # In the purge itself, or in the retry of one killed after its database went.
        root = self.te.paths.root
        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
        real_rmdir, real_unlink = Path.rmdir, Path.unlink

        def denied(real: Callable[..., None]) -> Callable[..., None]:
            def call(path: Path, *args: Any) -> None:
                if str(path) == str(root):
                    raise PermissionError(13, "denied")
                real(path, *args)
            return call

        for linked in (False, True):
            for stop in ("purge", "retry"):
                with self.subTest(linked=linked, stop=stop):
                    if stop == "retry" and not USER_XATTRS:  # only a retry identifies the root
                        self.skipTest(NO_USER_XATTRS)
                    target = self.te.home / "real-store"
                    if linked:
                        root.rename(target)
                        root.symlink_to(target, target_is_directory=True)
                        record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                    kept, _, _ = self.kept_and_removed()
                    if stop == "retry":
                        self.killed_after_the_database()
                    with mock.patch.object(Path, "rmdir", denied(real_rmdir)), \
                            mock.patch.object(Path, "unlink", denied(real_unlink)):
                        rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                    self.assertEqual(len(self.named(out, "~/" + root.name)), 1)  # for the user
                    self.assertFalse(record.exists())  # named: nothing is left to finish
                    self.assertEqual(self.run_cli("purge", "--yes")[1].strip(),
                                     "claudalyst: not-a-store")  # it ended
                    shutil.rmtree(str(kept.parent.parent.parent))
                    if linked:
                        self.assertFalse(target.exists())
                        root.unlink()
                    ensure_dirs(self.te.paths)

    def test_a_record_beside_the_store_that_cannot_be_read_refuses_and_is_kept(self):
        def garbled(record: Path) -> Any:
            record.write_text("{not json", encoding="utf-8")
            return ExitStack()

        def malformed(record: Path) -> Any:
            record.write_text(json.dumps({"kept": [7], "missing": []}), encoding="utf-8")
            return ExitStack()

        def unreadable(record: Path) -> Any:
            real = open

            def fake(file: Any, *args: Any, **kwargs: Any) -> Any:
                if str(file) == str(record):
                    raise OSError(5, "Input/output error")
                return real(file, *args, **kwargs)

            return mock.patch("builtins.open", fake)

        for store in (False, True):
            for name, spoil in (("garbled", garbled), ("malformed", malformed),
                                ("unreadable", unreadable)):
                with self.subTest(store=store, record=name):
                    kept, _, _ = self.kept_and_removed()
                    self.killed_after_the_database()
                    record = lifetime.lock_dir(self.te.paths) / "purge-left.json"
                    text = record.read_text(encoding="utf-8")
                    if store:  # a fresh store made in the emptied root meanwhile
                        ensure_dirs(self.te.paths)
                        self.assertTrue(cli._is_store(self.te.paths))
                    with spoil(record):
                        self.assertEqual(self.run_cli("purge", "--yes"),
                                         (1, "claudalyst: purge-incomplete\n"))
                    self.assertTrue(record.exists())
                    self.assertEqual(cli._is_store(self.te.paths), store)
                    record.write_text(text, encoding="utf-8")  # readable again
                    rc, out = self.run_cli("purge", "--yes")
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(self.named(out, "learned-a")), 1)
                    self.assertFalse(record.exists())
                    shutil.rmtree(str(kept.parent.parent.parent))
                    ensure_dirs(self.te.paths)

    def test_a_purge_stopped_after_its_database_went_still_names_what_it_left(self):
        kept, _, repo_id = self.kept_and_removed()
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(self.te.home / "gone")).put(
                Row("s-000000000003", "learned-c", "h", 1, {"SKILL.md": "h"}, DONE))
        real = cli._unlink

        def unlink(path: Path) -> None:
            real(path)
            if path == self.te.paths.marker:  # a writer that does not hold the store lock
                self.te.paths.logs.mkdir(exist_ok=True)

        with mock.patch.object(cli, "_unlink", unlink):
            rc, first = self.run_cli("purge", "--yes")
        self.assertEqual((rc, first.splitlines()[-1]), (1, "claudalyst: purge-incomplete"))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists())
        self.assertTrue(kept.is_dir())
        for run in (first, out):  # named when it stopped, and by the purge that finished
            self.assertTrue(self.named(run, "learned-a"))
            self.assertTrue(self.named(run, "~/gone"))

    def test_a_kept_folder_deleted_after_a_refused_purge_is_not_named(self):
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(lifetime.ExclusiveHold, "confirm", lambda hold: False):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        for entry in kept.iterdir():
            entry.unlink()
        kept.rmdir()  # the user deletes it by hand
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_kept_folder_is_named_only_while_there_and_recorded_by_no_row(self):
        repo, repo_id = self.recorded_repo()
        skills = repo / ".claude" / "skills"
        again = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        mine, emptied, other, unknown = (skills / n for n in (
            "learned-k", "learned-e", "learned-o", "learned-u"))
        for folder in (mine, emptied, other, unknown):
            folder.mkdir()
        (mine / "notes.md").write_text("mine", encoding="utf-8")
        gone, elsewhere = skills / "learned-z", skills / "learned-m"

        def identity(folder: Path) -> Tuple[int, int]:
            st = os.lstat(str(folder))
            return st.st_dev, st.st_ino

        holder = identity(skills)
        with closing(self.te.conn()) as conn:
            for folder in (again, mine, emptied):
                sync.record_purge_kept(conn, sync.KeptFolder(folder, identity(folder), holder))
            sync.record_purge_kept(conn, sync.KeptFolder(gone, (0, 0), holder))
            dev, ino = identity(other)
            sync.record_purge_kept(conn, sync.KeptFolder(other, (dev, ino + 1), holder))
            sync.record_purge_kept(conn, sync.KeptFolder(unknown, None))
            # Kept in a skills folder that is not the one at that path now.
            sync.record_purge_kept(conn, sync.KeptFolder(elsewhere, (0, 0),
                                                         (holder[0], holder[1] + 1)))
            named, missing = cli._still_kept(conn)
        self.assertEqual(([k.folder for k in named], missing), ([mine, unknown], [repo]))
        self.assertFalse(emptied.exists())  # the user emptied it: removed, as a removal does
        self.assertTrue(other.is_dir() and unknown.is_dir())  # not known to be the kept one

    def test_a_folder_made_where_a_kept_one_was_is_left_alone(self):
        kept, _, _ = self.kept_and_removed()
        with mock.patch.object(lifetime.ExclusiveHold, "confirm", lambda hold: False):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        kept.rename(kept.parent / "aside")
        kept.mkdir()  # a distinct empty folder at the path the purge kept
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(kept.is_dir())
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_checkout_path_that_holds_another_repository_now_is_skipped(self):
        repo = fake_repo(self.te.home / "proj")  # known by its path: no commit, no remote
        found = resolve_repo(str(repo))
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=found.id, kind=found.kind, identity=found.stored_identity, root=str(repo),
                common_dir=str(repo / ".git")))
        self.learned(repo, found.id, "learned-ours", "s-000000000001", "s-000000000001")
        repo.rename(self.te.home / "moved")
        fake_repo(repo)  # another new repository at that path: the same identity
        theirs = repo / ".claude" / "skills" / "learned-ours"
        theirs.mkdir(parents=True)  # empty, the other repository's own
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertTrue(theirs.is_dir())
        self.assertEqual(len(self.named(out, "~/proj")), 1)

    def test_a_checkout_whose_repository_identity_changed_is_still_purged(self):
        repo, repo_id = self.recorded_repo()
        ours = self.learned(repo, repo_id, "learned-ours", "s-000000000001", "s-000000000001")
        config = repo / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8").replace("org/proj", "org/renamed"),
                          encoding="utf-8")  # its remote was changed
        self.assertNotEqual(resolve_repo(str(repo)).id, repo_id)
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out), (0, "purged\n"))
        self.assertFalse(ours.exists())

    def test_a_kept_folder_the_user_emptied_before_the_retry_is_removed_and_not_named(self):
        kept, other, _ = self.kept_and_removed()
        real = sync._remove_folder

        def remove(skills: Any, rows: Any, name: str, *rest: Any) -> bool:
            if name == other.name:
                raise KeyboardInterrupt  # after learned-a was kept and recorded
            return real(skills, rows, name, *rest)

        with mock.patch.object(sync, "_remove_folder", remove):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        (kept / "notes.md").unlink()
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(kept.exists())
        self.assertEqual(self.named(out, "learned-a"), [])

    def test_a_removal_a_stopped_purge_left_and_a_sync_settled_is_named_by_the_retry(self):
        kept, other, repo_id = self.kept_and_removed()
        real = sync.remove_recorded

        def interrupted(fdir: Any, files: Any, *rest: Any) -> Any:
            real(fdir, files, *rest)
            raise KeyboardInterrupt  # the row is `removing`, its SKILL.md gone

        with mock.patch.object(sync, "remove_recorded", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cli("purge", "--yes")
        repo = kept.parent.parent.parent
        with closing(self.te.conn()) as conn:  # the next hook's sync, before the retry
            report = sync.sync_repo(
                conn, self.te.paths, cli._checkout_repo(conn, repo_id, str(repo)),
                Config(), self.te.home, self.te.home / ".claude" / "skills", "os:linux")
        self.assertIn(sync.USER_FILES_KEPT, report.kinds(kept.name))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(self.te.paths.root.exists() or other.exists())
        self.assertTrue((kept / "notes.md").exists())
        self.assertEqual(len(self.named(out, "learned-a")), 1)

    def test_a_recorded_folder_the_user_emptied_is_removed_and_not_named(self):
        repo, repo_id = self.recorded_repo()
        skill = self.learned(repo, repo_id, "learned-a", "s-000000000001", "s-000000000001")
        (skill / "SKILL.md").unlink()
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual(rc, 0)
        self.assertFalse(skill.exists())
        self.assertEqual(self.named(out, "learned-a"), [])

    @unittest.skipUnless(safedir.USE_FD, "needs descriptor-relative steps")
    def test_an_emptied_kept_folder_is_removed_where_it_was_checked(self):
        repo, _ = self.recorded_repo()
        skills = repo / ".claude" / "skills"
        (skills / "learned-a").mkdir(parents=True)  # a kept folder the user emptied
        decoy = self.te.home / "decoy"
        (decoy / "learned-a").mkdir(parents=True)
        real = cli.stat.S_ISDIR
        swapped = []  # type: List[bool]

        def isdir(mode: int) -> bool:
            if not swapped:  # the skills folder is swapped for a link after the check
                swapped.append(True)
                skills.rename(repo / "moved")
                skills.symlink_to(decoy, target_is_directory=True)
            return real(mode)

        st = os.lstat(str(skills / "learned-a"))
        with mock.patch.object(cli.stat, "S_ISDIR", isdir):
            self.assertTrue(cli._removed_if_empty(skills / "learned-a", (st.st_dev, st.st_ino)))
        self.assertTrue((decoy / "learned-a").is_dir())
        self.assertFalse((repo / "moved" / "learned-a").exists())

    def test_purge_holds_the_store_exclusively_through_its_final_step(self):
        self.te.conn().close()
        seen = []
        real = cli._unlink

        def unlink(path):
            if path == self.te.paths.marker:
                seen.append(lifetime.acquire_shared(self.te.paths))
            real(path)

        with mock.patch.object(cli, "_unlink", unlink):
            self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertEqual(seen, [None])

    def test_a_store_entry_that_reappears_leaves_a_store_a_later_purge_recognizes(self):
        real = cli._unlink
        for moment in (self.te.paths.config, self.te.paths.marker):
            with self.subTest(moment=moment.name):
                self.te.conn().close()

                def unlink(path, moment=moment):
                    real(path)
                    if path == moment:  # a writer that does not hold the store lock
                        self.te.paths.logs.mkdir(exist_ok=True)

                with mock.patch.object(cli, "_unlink", unlink):
                    self.assertEqual(self.run_cli("purge", "--yes"),
                                     (1, "claudalyst: purge-incomplete\n"))
                self.assertTrue(self.te.paths.marker.exists() and self.te.paths.db.exists())
                self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
                self.assertFalse(self.te.paths.root.exists())
                ensure_dirs(self.te.paths)

    def test_a_fresh_store_is_purged_completely(self):
        fresh = self.te.home / "fresh"
        self.te.env["CLAUDALYST_HOME"] = str(fresh)
        self.assertEqual(self.run_cli("review")[0], 0)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(fresh.exists())

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_purge_through_a_linked_home_removes_the_real_root_and_the_link(self):
        real = self.te.home / "elsewhere" / "real-store"  # not beside the link
        real.mkdir(parents=True)
        link = self.te.home / "link-store"
        link.symlink_to(real, target_is_directory=True)
        self.te.env["CLAUDALYST_HOME"] = str(link)
        self.assertEqual(self.run_cli("review")[0], 0)
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(real.exists())
        self.assertFalse(link.is_symlink())
        self.assertEqual(os.listdir(str(real.parent)), [])  # no record left beside it

    def test_a_store_that_only_init_or_config_set_created_is_purged(self):
        for first in (("init",), ("config", "set", "edits_confirm", "propose")):
            with self.subTest(first=first):
                fresh = self.te.home / ("fresh-" + first[0])
                self.te.env["CLAUDALYST_HOME"] = str(fresh)
                self.assertEqual(self.run_cli(*first)[0], 0)
                self.assertFalse((fresh / "state.db").exists())
                self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
                self.assertFalse(fresh.exists())

    def test_a_folder_without_the_marker_is_not_a_store_even_with_the_store_folders(self):
        self.te.conn().close()  # a database that records no purge
        self.te.paths.marker.unlink()
        self.assertEqual(self.run_cli("purge", "--yes")[1].strip(), "claudalyst: not-a-store")
        self.assertTrue(self.te.paths.logs.is_dir() and self.te.paths.db.exists())

    def test_a_failed_removal_is_incomplete_and_keeps_the_database(self):
        self.te.conn().close()
        with mock.patch.object(cli.shutil, "rmtree", side_effect=OSError("denied")):
            rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue(self.te.paths.db.exists())
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)  # a retry finishes
        self.assertFalse(self.te.paths.db.exists())

    def test_a_link_in_the_way_is_incomplete_and_keeps_the_store(self):
        repo, repo_id = self.repo()
        with closing(self.te.conn()) as conn:
            db.repo_insert_if_absent(conn, db.RepoRow(
                id=repo_id, kind="remote", identity="example.test/org/proj", root=str(repo),
                common_dir=str(repo / ".git")))
        real = self.te.home / "elsewhere"
        skill = real / "learned-ours"
        skill.mkdir(parents=True)
        text = render_skill_md("x", "Use when testing", "## When to use\nAlways.",
                               "s-000000000001", 1, False)
        (skill / "SKILL.md").write_text(text, encoding="utf-8")
        (repo / ".claude").mkdir()
        (repo / ".claude" / "skills").symlink_to(real, target_is_directory=True)
        with closing(self.te.conn()) as conn:
            Rows(conn, repo_id, str(repo)).put(Row(
                "s-000000000001", "learned-ours", content_hash(text), 1,
                {"SKILL.md": content_hash(text)}, DONE))
        rc, out = self.run_cli("purge", "--yes")
        self.assertEqual((rc, out.strip()), (1, "claudalyst: purge-incomplete"))
        self.assertTrue((skill / "SKILL.md").exists())  # nothing behind the link is removed
        self.assertTrue(self.te.paths.db.exists())

    def test_a_root_that_cannot_be_listed_is_not_called_emptied(self):
        root = self.te.home / "left-root"
        root.mkdir()
        ctx = SimpleNamespace(paths=SimpleNamespace(root=root), home=self.te.home)

        def said() -> str:
            out = io.StringIO()
            cli._say_root_left(out, ctx)  # type: ignore[arg-type]
            return out.getvalue()

        emptied = said()  # confirmed empty: named for removal by hand
        with mock.patch.object(cli.os, "listdir", side_effect=PermissionError("denied")):
            unknown = said()
        self.assertIn("left-root", emptied)
        self.assertIn("left-root", unknown)  # still named, so the user knows it stayed
        self.assertRegex(emptied, r"(?i)\bempt")
        self.assertNotRegex(unknown, r"(?i)\bempt")  # but not claimed empty
        self.assertNotRegex(unknown, r"(?i)\btouch")  # nor untouched: the purge emptied it


class EntryPointTest(MoreCase):
    def test_launcher_explains_persistent_and_current_shell_path(self):
        rc, output = self.run_cli("launcher")
        self.assertEqual(rc, 0, output)
        for startup in ("~/.bashrc", "~/.zshrc", "~/.profile"):
            self.assertIn(startup, output)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', output)
        self.assertIn("terminal", output.lower())
        # first on PATH, so a claudalyst command installed on this machine cannot win
        self.te.env["PATH"] = str(self.te.home / ".local/bin") + os.pathsep + self.te.env["PATH"]
        self.assertNotIn("export PATH", self.run_cli("launcher")[1])

    def test_show_prints_skill_procedure_and_multiline_files(self):
        skill = items.Item(items.new_id("skill"), "skill", "confirmed", True, [], [], "origin",
                           name="run-check", description="Check a change", body="Read the log.\nRun the check.",
                           files={"checks.md": "First check.\nSecond check."})
        with closing(self.te.conn()) as conn:
            items.put(conn, skill)
        rc, output = self.run_cli("show", skill.id)
        self.assertEqual(rc, 0, output)
        self.assertIn(skill.body, output)
        for name, content in skill.files.items():
            self.assertIn(name, output)
            self.assertIn(content, output)

    def test_the_store_exists_before_the_configuration_is_read(self):
        fresh = self.te.home / "fresh"
        self.te.env["CLAUDALYST_HOME"] = str(fresh)
        seen = []  # type: List[bool]

        def load(path: Path) -> Config:
            seen.append((fresh / ".claudalyst-store").exists())
            return Config()

        with mock.patch.object(cli, "load_config", load):
            self.assertEqual(self.run_cli("confirm", "--all")[0], 0)
        self.assertEqual(seen, [True])

    def test_a_repository_row_is_built_from_storable_text(self):
        odd = "/tmp/\udcff-checkout"
        repo = Repo("r" * 16, "path", odd, odd, None)
        with closing(self.te.conn()) as conn:
            row = cli._ensure_repo(conn, repo)
        assert row is not None
        self.assertEqual(row.root, repo.stored_root)

    def run_upkeep(self, *extra: str) -> Dict[str, Any]:
        from claudalyst import upkeep
        with mock.patch.object(upkeep, "run_upkeep") as run:
            self.assertEqual(self.run_cli("upkeep", "--account", "default", *extra)[0], 0)
        return dict(run.call_args.kwargs)

    def test_a_manual_upkeep_can_be_forced(self):
        self.assertTrue(self.run_upkeep("--force").get("force"))
        self.assertFalse(self.run_upkeep().get("force", False))


class StoreLifetimeTest(MoreCase):
    def test_every_command_but_purge_refuses_while_a_purge_holds_the_store(self):
        release = lifetime.acquire_exclusive(self.te.paths)
        assert release is not None
        try:
            for argv in (["review"], ["status"], ["pause"], ["config"], ["config", "set", "git_exclude", "off"],
                         ["init"], ["upkeep", "--account", "default"],
                         ["worker", "--account", "default"]):
                with self.subTest(argv=argv):
                    self.assertEqual(self.run_cli(*argv), (1, "claudalyst: store-busy\n"))
        finally:
            release()
        self.assertEqual(self.run_cli("review")[0], 0)

    def test_a_purge_that_finds_a_shared_holder_before_removal_keeps_the_store(self):
        real = cli._take_store_locks
        folder = lifetime.lock_dir(self.te.paths)
        planted = folder / "shared-planted.lock"

        def taken_then_joined(ctx: Any) -> Any:
            held = real(ctx)  # an operation joins while the purge works
            planted.write_text(json.dumps({"host": socket.gethostname(), "pid": os.getppid(),
                                           "time": time.time(), "token": "t"}),
                               encoding="utf-8")
            return held

        with mock.patch.object(cli, "_take_store_locks", taken_then_joined):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertTrue(self.te.paths.marker.exists())
        self.assertTrue(self.te.paths.db.exists())
        planted.unlink()
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.root.exists())

    def test_a_purge_that_lost_its_hold_stops_before_the_next_checkout(self):
        purged = []  # type: List[str]
        exclusive = lifetime.lock_dir(self.te.paths) / "exclusive.lock"

        def taken_over(ctx: Any, conn: Any, repo_id: str, root: str) -> bool:
            purged.append(repo_id)
            if repo_id == "r1":
                exclusive.unlink()  # another purge took the hold over and let it go
            return True

        with mock.patch.object(cli, "checkouts", return_value=[("r1", "/x/1"), ("r2", "/x/2")]), \
                mock.patch.object(cli, "_purge_checkout", taken_over):
            self.assertEqual(self.run_cli("purge", "--yes"), (1, "claudalyst: store-busy\n"))
        self.assertEqual(purged, ["r1"])
        self.assertTrue(self.te.paths.marker.exists() and self.te.paths.db.exists())
        self.assertEqual(self.run_cli("purge", "--yes")[0], 0)
        self.assertFalse(self.te.paths.root.exists())

    def test_a_command_on_a_machine_without_a_store_creates_nothing_beside_it(self):
        gone = self.te.home / "no-store"
        self.te.env["CLAUDALYST_HOME"] = str(gone)
        for argv in (["status"], ["config"], ["nonsense"]):
            self.run_cli(*argv)
        self.assertEqual(sorted(p.name for p in self.te.home.iterdir() if "no-store" in p.name),
                         [])


class NonUtf8SessionPathTest(MoreCase):
    def stored(self) -> Tuple[Path, str, str]:
        repo, repo_id = self.repo()
        builder = fresh_session(str(repo))
        name = "odd\udcff-" + builder.session_id + ".jsonl"
        folder = self.te.home / ".claude" / "projects" / "slug"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            builder.write(folder / name)
        except (OSError, UnicodeEncodeError):
            self.skipTest("this filesystem does not take non-UTF-8 names")
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, builder.session_id, str(folder / name), repo_id, "default",
                            time.time())
            stored = conn.execute("SELECT transcript_path FROM sessions").fetchone()[0]
        self.assertIsInstance(stored, bytes)
        self.cwd = str(repo)
        return folder / name, builder.session_id, repo_id

    def test_capture_of_a_session_stored_with_a_non_utf8_path(self):
        _path, session_id, _repo_id = self.stored()
        self.assertEqual(self.run_cli("capture", "--session", session_id)[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [session_id])

    def test_a_scrubbed_shell_resolves_the_account_of_such_a_session(self):
        _path, session_id, _repo_id = self.stored()
        self.te.env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        self.assertEqual(self.run_cli("capture", "--session", session_id)[0], 0)

    def test_an_account_folder_that_is_not_utf8(self):
        repo, repo_id = self.repo()
        root = self.te.home / "acct-\udcff"
        try:
            root.mkdir()
        except (OSError, UnicodeEncodeError):
            self.skipTest("this filesystem does not take non-UTF-8 names")
        self.te.env["CLAUDE_CONFIG_DIR"] = str(root)
        captured, paused = fresh_session(str(repo)), fresh_session(str(repo))
        with closing(self.te.conn()) as conn:
            for builder in (captured, paused):
                db.session_seen(conn, builder.session_id, str(self.transcript(builder, root)),
                                repo_id, str(root), time.time())
            db.run_started(conn, "job-1", str(root), repo_id, time.time())
        self.cwd = str(repo)
        self.assertEqual(self.run_cli("capture", "--session", captured.session_id)[0], 0)
        self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual(sorted(j["session_id"] for j in self.pending()),
                         sorted([captured.session_id, paused.session_id]))
        rc, out = self.run_cli("status")
        self.assertEqual((rc, json.loads(out)["runs"][0]["account"]), (0, "~/acct-\udcff"))

    def test_pause_and_resume_with_such_a_session(self):
        _path, session_id, _repo_id = self.stored()
        self.assertEqual(self.run_cli("pause")[0], 0)
        self.assertEqual([j["session_id"] for j in self.pending()], [session_id])
        self.assertEqual(self.run_cli("resume")[0], 0)


class LearnSkillTest(unittest.TestCase):
    def test_learn_skill_frontmatter(self):
        text = (ROOT / "skills" / "learn" / "SKILL.md").read_text(encoding="utf-8")
        parsed = parse_skill_md(text)
        assert parsed is not None
        self.assertEqual(parsed.name, "learn")
        self.assertTrue(parsed.description.startswith("Use when"))
        self.assertIn("hooks/launch.sh", parsed.body)
        for heading in ("When to use", "Steps", "Pitfalls", "Verification"):
            self.assertIn("## " + heading, parsed.body)
        self.assertLessEqual(len(parsed.body.split()), 500)

    def test_learn_skill_lists_every_command_the_cli_has(self):
        body = (ROOT / "skills" / "learn" / "SKILL.md").read_text(encoding="utf-8")
        bullets = [line for line in body.splitlines() if line.startswith("- `")]
        self.assertFalse([b for b in bullets if b.startswith("- `purge")])  # never offered
        sections = dict(re.findall(r"(?ms)^## (.+?)\n(.*?)(?=^## |\Z)", body))
        steps, pitfalls = sections["Steps"], sections["Pitfalls"]
        # The command a step bullet names: at its start, or after "or", "and", "then" or ";".
        named = {word for line in steps.splitlines() if line.startswith("- `")
                 for word in re.findall(r"(?:^- |\bor |\band |\bthen |; )`([a-z]+)[ `]", line)}
        not_offered = {"worker", "upkeep", "init", "purge", "list", "show", "queue", "retry", "run"}  # run by the plugin or by hand
        self.assertEqual(named, set(cli.COMMANDS) - not_offered)
        self.assertNotIn("purge", steps)  # offered nowhere in the steps
        self.assertRegex(pitfalls, r"(?m)^- .*`purge`")  # a standing prohibition bullet
        self.assertIn("stop", steps.lower())  # the missing-base-directory rule

    def test_learn_skill_names_every_setting_with_all_its_choices(self):
        body = (ROOT / "skills" / "learn" / "SKILL.md").read_text(encoding="utf-8")
        for key, choices in CHOICES.items():
            [line] = [x for x in body.splitlines() if "`%s`" % key in x]
            for choice in choices:
                self.assertIn("`%s`" % choice, line)

    def test_no_machine_path_in_the_public_text(self):
        # An absolute home, temporary or drive path; a URL or relative path never matches.
        machine = re.compile(r"(?<![\w./:-])"
                             r"(?:/(?:home|Users|root|mnt|tmp|var)/|[A-Za-z]:[\\/])")
        for name in ("README.md", "skills/learn/SKILL.md"):
            self.assertIsNone(machine.search((ROOT / name).read_text(encoding="utf-8")), name)


if __name__ == "__main__":
    unittest.main()
