import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from claudalyst import (db, deliver, hook, items, jobs, lifetime, paths, transcript, upkeep_due,
                        worker)
from claudalyst.accounts import Account
from claudalyst.config import INITIALIZED, Config
from claudalyst.identity import Repo, resolve_repo
from claudalyst.locks import Lock
from claudalyst.log import log
from claudalyst.paths import current_platform
from claudalyst.profile import environment_tag
from claudalyst.rules import NOTICE_PREFIX
from claudalyst.sync import lock_path
from claudalyst.transcript import complete_size
from tests.helpers import ROOT, STUB, ScriptedRunner, fake_repo, temp_env

EVENTS = ("session-start", "pre-compact", "session-end")
CAPTURE_EVENTS = ("pre-compact", "session-end")


class _CountingFile:
    """A binary file that records how many bytes each read returned."""

    def __init__(self, handle: Any, tally: List[int]) -> None:
        self.handle = handle
        self.tally = tally

    def __enter__(self) -> "_CountingFile":
        return self

    def __exit__(self, *exc: object) -> None:
        self.handle.close()

    def seek(self, *args: Any) -> int:
        return self.handle.seek(*args)

    def tell(self) -> int:
        return self.handle.tell()

    def fileno(self) -> int:
        return self.handle.fileno()

    def read(self, size: int = -1) -> bytes:
        data = self.handle.read(size)
        self.tally.append(len(data))
        return data


class HookCase(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.te = stack.enter_context(temp_env())
        sealed = str(STUB) + os.pathsep + os.environ.get("PATH", "")
        stack.enter_context(mock.patch.dict(os.environ, {"PATH": sealed}))
        self.te.env["PATH"] = sealed
        self.spawned = []  # type: List[SimpleNamespace]
        self.now = 5000.0
        with closing(self.te.conn()) as conn:  # upkeep ran just now: not due
            db.meta_set(conn, upkeep_due.LAST_KEY, repr(self.now))
        self.mark_initialized(True)  # the settings were chosen: no notice about them

    def mark_initialized(self, done: bool) -> None:
        data = {INITIALIZED: True} if done else {}
        self.te.paths.config.write_text(json.dumps(data), encoding="utf-8")

    def spawn(self, argv: Any, env: Any, cwd: Any, log_path: Any) -> int:
        self.spawned.append(SimpleNamespace(argv=list(argv), env=dict(env), cwd=cwd))
        return 1

    def ctx(self, env: Optional[Dict[str, str]] = None,
            cfg: Optional[Config] = None) -> hook.HookContext:
        return hook.HookContext(env=env if env is not None else self.te.env,
                                paths=self.te.paths, cfg=cfg or Config(), home=self.te.home,
                                clock=lambda: self.now, spawn=self.spawn, plugin_root=ROOT)

    def repo(self, name: str):
        path = fake_repo(self.te.home / name, remote="https://example.com/org/%s.git" % name)
        return path, resolve_repo(str(path)).id

    def transcript(self, session_id: str, lines: int, tail: str = "") -> Path:
        path = self.te.home / ".claude" / "projects" / "slug" / (session_id + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(json.dumps({"type": "user", "n": i}) + "\n" for i in range(lines))
        path.write_text(body + tail, encoding="utf-8")
        return path

    def payload(self, repo: Path, session_id: str, transcript: Path, **extra: Any) -> dict:
        data = {"session_id": session_id, "transcript_path": str(transcript),
                "cwd": str(repo)}  # type: Dict[str, Any]
        data.update(extra)
        return data

    def add_rule(self, text: str, repo_id: Optional[str] = None,
                 status: str = "confirmed") -> items.Item:
        item = items.Item(id=items.new_id("rule"), kind="rule", status=status,
                          user_scope=repo_id is None, repos=[repo_id] if repo_id else [],
                          requirements=[], origin_repo=repo_id or "user", text=text)
        with closing(self.te.conn()) as conn:
            items.put(conn, item)
        return item

    def pending(self) -> List[dict]:
        folder = self.te.paths.jobs_pending
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]

    def events(self) -> List[dict]:
        path = self.te.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def logged(self, event: str, **match: Any) -> List[dict]:
        return [e for e in self.events() if e["event"] == event
                and all(e.get(k) == v for k, v in match.items())]

    def enqueued_offset(self, session_id: str) -> int:
        with closing(self.te.conn()) as conn:
            return db.ledger_get(conn, session_id).enqueued_offset

    def capture(self, payload: dict, event: str = "pre-compact",
                ctx: Optional[hook.HookContext] = None) -> str:
        return hook.HANDLERS[event](payload, ctx or self.ctx())


class TestSessionStart(HookCase):
    def test_first_capture_after_upgrade_registers_the_session_and_starts_at_zero(self) -> None:
        from claudalyst import cli
        repo, repo_id = self.repo("a")
        session = "short"
        path = self.transcript(session, 1)
        payload = self.payload(repo, session, path)
        with closing(self.te.conn()) as conn:
            conn.execute("PRAGMA user_version = 10")
            self.capture(payload, "session-start")
            self.assertIsNone(db.session_repo(conn, session))
        worker.run_worker(self.te.paths, self.spawned[-1].env, "default",
                          runner=ScriptedRunner([]), clock=lambda: self.now)
        self.capture(payload, "session-end")
        [first] = self.pending()
        self.assertEqual((first["session_id"], first["start_offset"], first["end_offset"]),
                         (session, 0, path.stat().st_size))
        self.transcript(session, 2)
        with mock.patch.object(cli, "_cwd", return_value=str(repo)), \
                mock.patch.object(cli.common, "spawn_detached", self.spawn):
            self.assertEqual(cli.main(["capture", "--session", session], self.te.env, io.StringIO()), 0)
        self.assertIn((repo_id, first["end_offset"], path.stat().st_size),
                      [(j["repo_id"], j["start_offset"], j["end_offset"]) for j in self.pending()])

    def test_capture_without_a_recorded_start_keeps_other_repositories_pauses(self) -> None:
        from claudalyst import pipeline
        repo, repo_id = self.repo("a")
        payload = self.payload(repo, "short", self.transcript("short", 1))
        self.capture(payload, "pre-compact")
        [(_, job)] = jobs.queued_jobs(self.te.paths, "default")
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.session_repo(conn, "short"), repo_id)
            pause_at = self.now + 600
            db.pause_begin(conn, "other-repo", lambda: (pause_at, None))
            db.pause_end(conn, "other-repo", lambda: (pause_at + 100, None))
            self.assertTrue(any(start <= pause_at <= end for start, end in pipeline.pause_windows(conn, job)))
            self.now += 60
            self.capture(payload, "session-start")
            self.assertFalse(any(start <= pause_at <= end for start, end in pipeline.pause_windows(conn, job)))

    def test_upgrade_notice_reports_an_unknown_account_or_failed_spawn(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "short", self.transcript("short", 1))
        with closing(self.te.conn()) as conn:
            conn.execute("PRAGMA user_version = 10")
        ok = self.capture(payload, "session-start")
        for ctx in (self.ctx(env=dict(self.te.env, CLAUDE_CONFIG_DIR="relative")),
                    replace(self.ctx(), spawn=mock.Mock(side_effect=OSError()))):
            out = self.capture(payload, "session-start", ctx)
            self.assertNotEqual(out, ok)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertIn("claudalyst status", out)

    def test_hooks_leave_an_older_store_to_a_worker_they_start(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        with closing(self.te.conn()) as conn:
            conn.execute("PRAGMA user_version = 10")
            for event in EVENTS:
                spawned = len(self.spawned)
                out = self.capture(payload, event)
                self.assertEqual(bool(out), event == "session-start")  # says why no rules came
                self.assertTrue(self.logged("hook-skipped", hook=event, reason="store-upgrade-pending"))
                self.assertEqual(len(self.spawned), spawned + 1)  # the worker upgrades it
                self.assertIn("worker", self.spawned[-1].argv)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)  # never in the hook
        self.assertFalse(list(self.te.paths.archive.iterdir()))
        self.assertFalse(any(p.is_file() for p in self.te.paths.jobs_pending.parent.rglob("*")))

    def test_prints_only_rules_in_scope(self) -> None:
        repo_a, id_a = self.repo("a")
        _repo_b, id_b = self.repo("b")
        self.add_rule("Use the everywhere rule.")
        self.add_rule("Use the rule of repo a.", id_a)
        self.add_rule("Use the rule of repo b.", id_b)
        out = hook.HANDLERS["session-start"](
            self.payload(repo_a, "s1", self.transcript("s1", 1)), self.ctx())
        self.assertIn("everywhere rule", out)
        self.assertIn("repo a", out)
        self.assertNotIn("repo b", out)

    def test_paused_repository_still_gets_its_rules(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertIn("repo a", out)

    def test_notice_counts_items_with_changes_above_their_mark(self) -> None:
        repo, repo_id = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        item = self.add_rule("A user rule.", status="unconfirmed")

        def noticed() -> bool:
            return NOTICE_PREFIX in self.capture(payload, "session-start")

        self.assertTrue(noticed())
        with closing(self.te.conn()) as conn:
            db.review_mark_set(conn, item.id, db.newest_change(conn, item.id))
        self.assertFalse(noticed())
        with closing(self.te.conn()) as conn:
            items.record_change(conn, item.id, "another-repo", "repo-added", 1.0)
        self.assertFalse(noticed())
        with closing(self.te.conn()) as conn:
            items.record_change(conn, item.id, repo_id, "repo-added", 1.0)
        self.assertTrue(noticed())

    def test_one_notice_line_points_to_the_learn_skill_until_initialized(self) -> None:
        repo, _repo_id = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        self.assertNotIn("(run claudalyst)", self.capture(payload, "session-start"))
        self.mark_initialized(False)
        out = self.capture(payload, "session-start")
        self.assertEqual(out.count(NOTICE_PREFIX), 1)
        [line] = [x for x in out.splitlines() if "(run claudalyst)" in x]
        self.assertTrue(line.startswith(NOTICE_PREFIX))
        self.mark_initialized(True)
        self.assertNotIn("(run claudalyst)", self.capture(payload, "session-start"))

    def test_carrying_an_older_initialized_marker_never_holds_up_a_session_start(self) -> None:
        from claudalyst import settings
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        self.te.paths.config.write_text("{}", encoding="utf-8")
        with closing(self.te.conn()) as conn:
            db.meta_set(conn, INITIALIZED, "1")  # where an older store recorded it
        held = Lock(self.te.paths.locks / settings.LOCK_NAME, settings.LOCK_STALE_S)
        self.assertTrue(held.acquire())
        waits = []  # type: List[float]
        # Only the settings module's clock is replaced: other waits in the hook (a git child
        # process waited on with a timeout, for one) are not the carry's and are not counted.
        settings_time = SimpleNamespace(monotonic=settings.time.monotonic, sleep=waits.append)
        for blocked in ("lock", "write"):
            with self.subTest(blocked=blocked), \
                    mock.patch.object(settings, "time", settings_time), \
                    mock.patch.object(settings, "atomic_write_text",
                                      side_effect=OSError(13, "denied")):
                out = self.capture(payload, "session-start")
                self.assertIn("Use the rule of repo a.", out)
                self.assertNotIn("settings", out)  # the marker counts for this start
                self.assertEqual(waits, [])
            if blocked == "lock":
                held.release()
        self.capture(payload, "session-start")
        data = json.loads(self.te.paths.config.read_text(encoding="utf-8"))
        self.assertIs(data.get(INITIALIZED), True)

    def test_the_settings_notice_and_the_review_notice_share_one_line(self) -> None:
        repo, _repo_id = self.repo("a")
        self.add_rule("A user rule.", status="unconfirmed")
        self.mark_initialized(False)
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertEqual(out.count(NOTICE_PREFIX), 1)
        [line] = [x for x in out.splitlines() if x.startswith(NOTICE_PREFIX)]
        self.assertIn("1 new or changed", line)
        self.assertIn("settings", line)

    def test_a_transcript_path_that_is_not_utf8_still_prints_the_rules_and_registers(
            self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        path = str(self.te.home / "proj-\udcff" / "s1.jsonl")
        out = self.capture(self.payload(repo, "s1", Path(path)), "session-start")
        self.assertIn("repo a", out)
        with closing(self.te.conn()) as conn:
            row = db.latest_session(conn, repo_id, "default")
        assert row is not None
        self.assertEqual(db.session_path(row["transcript_path"]), path)

    def test_an_account_folder_that_is_not_utf8_still_prints_the_rules_and_registers(
            self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        root = str(self.te.home / "acct-\udcff")
        path = Path(root) / "projects" / "p" / "s1.jsonl"
        out = self.capture(self.payload(repo, "s1", path), "session-start")
        self.assertIn("repo a", out)
        with closing(self.te.conn()) as conn:
            row = db.latest_session(conn, repo_id, root)
        assert row is not None
        self.assertEqual(db.account_key(row["account"]), root)

    def test_records_the_session_and_starts_a_worker_only_for_pending_jobs(self) -> None:
        repo, repo_id = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        self.capture(payload, "session-start")
        with closing(self.te.conn()) as conn:
            row = db.latest_session(conn, repo_id, "default")
        self.assertIsNotNone(row)
        self.assertEqual(self.spawned, [])
        jobs.enqueue(self.te.paths, jobs.Job(id="j1", kind="segment", account="default",
                                             cwd=str(repo), repo_id=repo_id, env_tag="os:linux"))
        self.capture(payload, "session-start")
        self.assertEqual(len(self.spawned), 1)
        self.assertEqual(self.spawned[0].argv[-3:], ["worker", "--account", "default"])
        self.assertEqual(self.spawned[0].env["CLAUDALYST_HOME"], str(self.te.paths.root))

    def test_the_pending_check_reads_no_job_file(self) -> None:
        repo, repo_id = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        for n in range(3):  # any account's backlog starts a worker, which claims its own
            jobs.enqueue(self.te.paths, jobs.Job(id="j%d" % n, kind="segment", account="other",
                                                 cwd=str(repo), repo_id=repo_id, env_tag="x"))
        with mock.patch.object(jobs, "_load", side_effect=AssertionError("parsed")), \
                mock.patch.object(jobs, "_list", side_effect=AssertionError("listed")):
            self.capture(payload, "session-start")
        self.assertEqual([s.argv[-1] for s in self.spawned], ["default"])

    def add_skill(self, repo_id: str, name: str = "deploy-site") -> items.Item:
        item = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed",
                          user_scope=False, repos=[repo_id], requirements=[],
                          origin_repo=repo_id, name=name,
                          description="Use when deploying the site",
                          body="## Steps\n1. Build, then publish.")
        with closing(self.te.conn()) as conn:
            items.put(conn, item)
        return item

    def test_a_new_skill_is_written_into_the_repository_at_the_next_start(self) -> None:
        repo, repo_id = self.repo("a")
        item = self.add_skill(repo_id)
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        out = self.capture(payload, "session-start")
        text = (repo / ".claude" / "skills" / "learned-deploy-site" / "SKILL.md").read_text(
            encoding="utf-8")
        self.assertIn(item.id, text)
        self.assertNotIn("deploy-site", out)
        self.assertIn("/.claude/skills/learned-*/",
                      (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

    def test_a_busy_repository_prints_the_rules_and_leaves_delivery_for_later(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        self.add_skill(repo_id)
        lock = Lock(lock_path(self.te.paths, repo_id), 600.0)
        self.te.paths.locks.mkdir(parents=True, exist_ok=True)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertIn("repo a", out)
        self.assertIn("deploy-site", out)  # indexed: no folder of it here yet
        self.assertFalse((repo / ".claude").exists())
        self.assertTrue(self.logged("delivery-skipped", reason="repo-busy"))
        lock.release()
        out = self.capture(self.payload(repo, "s2", self.transcript("s2", 1)), "session-start")
        self.assertTrue((repo / ".claude" / "skills" / "learned-deploy-site").is_dir())
        self.assertNotIn("deploy-site", out)

    def test_a_failing_delivery_never_stops_the_rules(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the rule of repo a.", repo_id)
        with mock.patch.object(deliver, "sync_repo", side_effect=ValueError("secret text")):
            out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)),
                               "session-start")
        self.assertIn("repo a", out)
        [record] = self.logged("delivery-failed", source="hook")
        self.assertEqual(record["reason"], "ValueError")
        self.assertNotIn("secret text", json.dumps(record))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "permission bits do not stop this user")
    def test_unwritable_folder_falls_back(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_skill(repo_id)
        (repo / ".claude").mkdir()
        (repo / ".claude").chmod(0o500)
        self.addCleanup((repo / ".claude").chmod, 0o700)
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertIn("deploy-site", out)
        self.assertIn("Use when deploying the site", out)
        self.assertFalse((repo / ".claude" / "skills").exists())

    def test_the_fallback_index_names_a_readable_copy_of_each_skill(self) -> None:
        home_id = resolve_repo(str(self.te.home)).id
        skills = [self.add_skill(home_id, "tidy-dotfiles"), self.add_skill(home_id, "sync-notes")]
        out = self.capture(self.payload(self.te.home, "s1", self.transcript("s1", 1)),
                           "session-start")
        for item in skills:
            [line] = [l for l in out.splitlines() if "`%s`" % item.name in l]
            found = re.search(r"~/[^\s`]+/SKILL\.md", line)
            assert found is not None, line
            path = Path(str(self.te.home) + found.group(0)[1:])
            self.assertIn(item.id, path.read_text(encoding="utf-8"))

    def test_a_rule_names_a_written_skill_by_its_folder_and_an_indexed_one_bare(self) -> None:
        repo, repo_id = self.repo("a")
        written, indexed = self.add_skill(repo_id, "alpha-tool"), self.add_skill(repo_id, "beta-tool")
        for skill in (written, indexed):
            rule = items.Item(id=items.new_id("rule"), kind="rule", status="confirmed",
                              user_scope=False, repos=[repo_id], requirements=[],
                              origin_repo=repo_id, text="Check the lockfile first.",
                              tied_to=skill.name)
            with closing(self.te.conn()) as conn:
                items.put(conn, rule)
        with mock.patch.object(hook, "_skill_index", return_value=[indexed]):
            out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)),
                               "session-start")
        self.assertIn("When using `learned-alpha-tool`:", out)
        self.assertIn("When using `beta-tool`:", out)
        self.assertNotIn("`learned-beta-tool`", out)

    def test_rules_left_out_for_lack_of_budget_are_recorded_for_the_repository(self) -> None:
        repo, repo_id = self.repo("a")
        rules = [self.add_rule("Rule %d. %s" % (n, "padding " * 12), repo_id) for n in range(4)]
        self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start",
                     self.ctx(cfg=Config(repo_rule_budget=250)))
        with closing(self.te.conn()) as conn:
            hidden = [r.id for r in rules if items.not_shown_in(conn, r.id) == [repo_id]]
            others = [r.id for r in rules if items.not_shown_in(conn, r.id) not in ([], [repo_id])]
        self.assertTrue(hidden)
        self.assertLess(len(hidden), len(rules))
        self.assertEqual(others, [])

    def test_a_working_folder_prints_no_skill_index(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_skill(repo_id)
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertNotIn("deploy-site", out)

    def test_a_session_of_an_unknown_account_delivers_nothing(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_skill(repo_id)
        env = dict(self.te.env, CLAUDE_CONFIG_DIR="relative/folder")
        self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start",
                     self.ctx(env=env))
        self.assertFalse((repo / ".claude").exists())

    def make_upkeep_due(self) -> None:
        with closing(self.te.conn()) as conn:
            db.meta_set(conn, upkeep_due.LAST_KEY, repr(self.now - 8 * 86400.0))

    def test_due_upkeep_is_started_for_the_session_account(self) -> None:
        repo, _ = self.repo("a")
        self.make_upkeep_due()
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        self.capture(payload, "session-start")
        (spawn,) = self.spawned
        self.assertEqual(spawn.argv[-3:], ["upkeep", "--account", "default"])
        self.assertEqual(spawn.argv[1], "-I")
        self.assertEqual(spawn.env["CLAUDALYST_WORKER"], "1")
        self.capture(payload, "session-start")  # the run may fail before it records anything
        self.assertEqual(len(self.spawned), 1)
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.meta_get(conn, upkeep_due.TRIED_KEY), repr(self.now))

    def test_upkeep_that_is_not_due_is_not_started(self) -> None:
        repo, _ = self.repo("a")
        self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start")
        self.assertEqual(self.spawned, [])

    def test_upkeep_is_not_started_for_an_unknown_account_or_by_a_capture(self) -> None:
        repo, _ = self.repo("a")
        self.make_upkeep_due()
        other = self.te.home / "other" / "projects" / "p" / "t.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text('{"type": "user"}\n', encoding="utf-8")
        self.capture(self.payload(repo, "s1", other), "session-start",
                     self.ctx(env=dict(self.te.env, CLAUDE_CONFIG_DIR="relative/folder")))
        self.capture(self.payload(repo, "s2", self.transcript("s2", 3)), "pre-compact")
        self.assertEqual([x.argv[-3] for x in self.spawned], ["worker"])

    def test_upkeep_is_not_started_while_its_lock_is_fresh_or_just_after_an_attempt(self) -> None:
        repo, _ = self.repo("a")
        self.make_upkeep_due()
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        lock = self.te.paths.locks / upkeep_due.LOCK_NAME
        lock.write_text("{}", encoding="utf-8")
        os.utime(str(lock), (self.now, self.now))
        self.capture(payload, "session-start")
        self.assertEqual(self.spawned, [])
        lock.unlink()
        with closing(self.te.conn()) as conn:
            db.meta_set(conn, upkeep_due.TRIED_KEY, repr(self.now - 60))
        self.capture(payload, "session-start")
        self.assertEqual(self.spawned, [])
        with closing(self.te.conn()) as conn:
            db.meta_set(conn, upkeep_due.TRIED_KEY, repr(self.now - upkeep_due.RETRY_S))
        self.capture(payload, "session-start")
        self.assertEqual(len(self.spawned), 1)

    def test_a_failure_to_start_upkeep_is_only_logged(self) -> None:
        repo, _ = self.repo("a")
        self.add_rule("Use the everywhere rule.")
        self.make_upkeep_due()

        def refuse(*args: Any) -> int:
            raise OSError("no")

        ctx = self.ctx()
        ctx.spawn = refuse
        out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start", ctx)
        self.assertIn("everywhere rule", out)
        self.assertTrue(self.logged("upkeep-spawn-failed"))

    def test_over_budget_queues_one_merge_job_per_scope(self) -> None:
        repo, repo_id = self.repo("a")
        cfg = replace(Config(), user_rule_budget=90, repo_rule_budget=90)
        for n in range(2):
            self.add_rule("Always do user thing number %d." % n)
            self.add_rule("Always do repo thing number %d." % n, repo_id)
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        outs = [self.capture(payload, "session-start", self.ctx(cfg=cfg)) for _ in range(2)]
        merges = self.pending()
        self.assertEqual({j["payload"]["key"] for j in merges},
                         {"rules:user", "rules:" + repo_id})
        self.assertEqual(len(merges), 2)
        self.assertTrue(all(j["kind"] == "merge" and j["payload"]["reason"] for j in merges))
        with closing(self.te.conn()) as conn:
            stored = items.in_scope(conn, repo_id, "rule")
        self.assertTrue(any(i.not_shown for i in stored))
        for item in stored:
            self.assertEqual(item.not_shown, item.text not in outs[0])

    def test_busy_bookkeeping_still_prints_the_rules(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the everywhere rule.")
        blocker = self.te.conn()
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        with mock.patch.object(hook, "BUSY_TIMEOUT_S", 0.01):
            out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)),
                               "session-start")
        self.assertIn("everywhere rule", out)
        self.assertTrue(self.logged("bookkeeping-skipped", reason="store-busy"))
        blocker.rollback()
        with closing(self.te.conn()) as conn:
            self.assertIsNone(db.latest_session(conn, repo_id, "default"))

    def test_unreadable_store_prints_nothing(self) -> None:
        repo, _ = self.repo("a")
        with mock.patch.object(items, "in_scope", side_effect=sqlite3.OperationalError("io")):
            out = self.capture(self.payload(repo, "s1", self.transcript("s1", 1)),
                               "session-start")
        self.assertEqual(out, "")
        self.assertTrue(self.logged("hook-skipped", hook="session-start"))

    def test_paused_repository_queues_nothing_about_itself(self) -> None:
        repo, repo_id = self.repo("a")
        for n in range(2):
            self.add_rule("Always do user thing number %d." % n)
            self.add_rule("Always do repo thing number %d." % n, repo_id)
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
        jobs.enqueue(self.te.paths, jobs.Job(id="j1", kind="segment", account="default",
                                             cwd=str(repo), repo_id=repo_id, env_tag="os:linux"))
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        roomy = replace(Config(), repo_rule_budget=90)
        self.assertIn("thing number", self.capture(payload, "session-start",
                                                   self.ctx(cfg=roomy)))
        self.assertEqual({j["kind"] for j in self.pending()}, {"segment"})
        self.assertEqual(self.spawned, [])
        tight = replace(Config(), user_rule_budget=90, repo_rule_budget=90)
        self.capture(payload, "session-start", self.ctx(cfg=tight))
        self.assertEqual({j["payload"]["key"] for j in self.pending() if j["kind"] == "merge"},
                         {"rules:user"})
        self.assertEqual(len(self.spawned), 1)

    def test_excluded_repository_queues_nothing_about_itself(self) -> None:
        repo, repo_id = self.repo("a")
        for n in range(2):
            self.add_rule("Always do repo thing number %d." % n, repo_id)
        cfg = replace(Config(), repo_rule_budget=90, exclude_globs=("example.com/org/*",))
        self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start",
                     self.ctx(cfg=cfg))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])

    def test_unknown_account_still_prints_rules_and_records_nothing(self) -> None:
        repo, repo_id = self.repo("a")
        self.add_rule("Use the everywhere rule.")
        other = self.te.home / "other" / "projects" / "p" / "t.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text('{"type": "user"}\n', encoding="utf-8")
        jobs.enqueue(self.te.paths, jobs.Job(id="j1", kind="segment", account="default",
                                             cwd=str(repo), repo_id=repo_id, env_tag="os:linux"))
        out = self.capture(self.payload(repo, "s1", other), "session-start",
                           self.ctx(env=dict(self.te.env, CLAUDE_CONFIG_DIR="relative/folder")))
        self.assertIn("everywhere rule", out)
        self.assertEqual(self.spawned, [])
        with closing(self.te.conn()) as conn:
            self.assertIsNone(db.latest_session(conn, repo_id, "default"))
        self.assertTrue(self.logged("rules-printed", reason="account-unknown"))

    def test_merge_job_is_not_queued_twice_across_accounts(self) -> None:
        repo, _ = self.repo("a")
        cfg = replace(Config(), user_rule_budget=90)
        for n in range(2):
            self.add_rule("Always do user thing number %d." % n)
        other_root = self.te.home / "acct2"
        env = dict(self.te.env, CLAUDE_CONFIG_DIR=str(other_root))
        payload = self.payload(repo, "s2", other_root / "projects" / "p" / "t.jsonl")
        self.capture(payload, "session-start", self.ctx(env=env, cfg=cfg))
        self.capture(self.payload(repo, "s1", self.transcript("s1", 1)), "session-start",
                     self.ctx(cfg=cfg))
        self.assertEqual(len([j for j in self.pending() if j["kind"] == "merge"]), 1)


class TestMergeQueueLock(HookCase):
    """The hook's own merge job is queued only under the upkeep lock."""

    def over_budget(self) -> Any:
        repo, repo_id = self.repo("a")
        for n in range(2):
            self.add_rule("Always do user thing number %d." % n)
        cfg = replace(Config(), user_rule_budget=90)
        return self.payload(repo, "s1", self.transcript("s1", 1)), cfg

    def test_a_running_upkeep_holds_the_hook_back_from_queueing(self) -> None:
        payload, cfg = self.over_budget()
        held = Lock(self.te.paths.locks / upkeep_due.LOCK_NAME, upkeep_due.LOCK_STALE_S)
        self.assertTrue(held.acquire())
        self.addCleanup(held.release)
        self.capture(payload, "session-start", self.ctx(cfg=cfg))
        self.assertEqual([j for j in self.pending() if j["kind"] == "merge"], [])

    def test_the_lock_is_released_after_queueing(self) -> None:
        payload, cfg = self.over_budget()
        self.capture(payload, "session-start", self.ctx(cfg=cfg))
        self.assertEqual(len([j for j in self.pending() if j["kind"] == "merge"]), 1)
        again = Lock(self.te.paths.locks / upkeep_due.LOCK_NAME, upkeep_due.LOCK_STALE_S)
        self.assertTrue(again.acquire())
        again.release()


class TestCatchUp(HookCase):
    """A session start enqueues what recent sessions of the repository have written since."""

    def start(self, repo: Path, session_id: str, **kw: Any) -> None:
        self.capture(self.payload(repo, session_id, self.transcript(session_id, 1)),
                     "session-start", **kw)

    def earlier(self, repo: Path, session_id: str, lines: int, at: float) -> Path:
        path = self.transcript(session_id, lines)
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, session_id, str(path), resolve_repo(str(repo)).id,
                            "default", at)
        return path

    def segments(self) -> List[dict]:
        return [j for j in self.pending() if j["kind"] == "segment"]

    def test_a_grown_earlier_session_is_enqueued_up_to_its_complete_size(self) -> None:
        repo, _ = self.repo("a")
        path = self.earlier(repo, "old", 3, 100.0)
        self.start(repo, "new")
        [job] = self.segments()
        self.assertEqual((job["session_id"], job["start_offset"], job["end_offset"]),
                         ("old", 0, complete_size(path)))
        self.assertEqual(self.enqueued_offset("old"), complete_size(path))
        self.assertEqual(len(self.spawned), 1)

    def test_a_session_that_has_not_grown_is_left_alone_without_reading_it(self) -> None:
        repo, _ = self.repo("a")
        path = self.earlier(repo, "old", 3, 100.0)
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, "old", path.stat().st_size)
        with mock.patch.object(hook, "complete_size", side_effect=AssertionError("read")):
            self.start(repo, "new")
        self.assertEqual(self.segments(), [])

    def test_a_session_resume_could_not_measure_ends_its_pause_at_catch_up(self) -> None:
        repo, _ = self.repo("a")
        for grown in (True, False):
            with self.subTest(grown=grown):
                name = "old-%s" % grown
                path = self.earlier(repo, name, 3, 100.0)
                with closing(self.te.conn()) as conn:
                    db.meta_set(conn, hook.UNMEASURED + name, "1")
                    if not grown:
                        db.ledger_mark_enqueued(conn, name, path.stat().st_size)
                self.start(repo, "new")
                self.assertEqual(self.segments(), [])
                self.assertEqual(self.enqueued_offset(name), path.stat().st_size)
                with closing(self.te.conn()) as conn:
                    self.assertIsNone(db.meta_get(conn, hook.UNMEASURED + name))

    def test_a_marked_session_that_cannot_be_measured_keeps_its_mark_at_catch_up(self) -> None:
        repo, _ = self.repo("a")
        for gone in (True, False):
            with self.subTest(gone=gone):
                name = "old-%s" % gone
                path = self.earlier(repo, name, 3, 100.0)
                with closing(self.te.conn()) as conn:
                    db.meta_set(conn, hook.UNMEASURED + name, "1")
                if gone:  # it may come back: its paused bytes stay unread then
                    path.unlink()
                    self.start(repo, "new")
                else:  # unreadable for now: measured at a later capture
                    with mock.patch.object(hook, "complete_size",
                                           side_effect=PermissionError()) as size_of:
                        self.start(repo, "new")
                    # Catch-up did try to measure it.
                    self.assertIn(path, [call[0][0] for call in size_of.call_args_list])
                with closing(self.te.conn()) as conn:
                    self.assertIsNotNone(db.meta_get(conn, hook.UNMEASURED + name))

    def test_only_the_latest_few_sessions_are_visited_and_not_the_current_one(self) -> None:
        repo, _ = self.repo("a")
        for n in range(hook.CATCH_UP_SESSIONS + 2):
            self.earlier(repo, "old%d" % n, 2, 100.0 + n)
        self.start(repo, "new")
        seen = {j["session_id"] for j in self.segments()}
        self.assertEqual(len(seen), hook.CATCH_UP_SESSIONS)
        self.assertNotIn("new", seen)
        self.assertNotIn("old0", seen)

    def test_another_repository_or_account_is_not_caught_up(self) -> None:
        repo, _ = self.repo("a")
        other, other_id = self.repo("b")
        path = self.transcript("theirs", 2)
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, "theirs", str(path), other_id, "default", 100.0)
            db.session_seen(conn, "foreign", str(path), resolve_repo(str(repo)).id,
                            str(self.te.home / "acct"), 101.0)
        self.start(repo, "new")
        self.assertEqual(self.segments(), [])

    def test_a_paused_repository_is_not_caught_up(self) -> None:
        repo, repo_id = self.repo("a")
        self.earlier(repo, "old", 3, 100.0)
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
        self.start(repo, "new")
        self.assertEqual(self.segments(), [])
        self.assertEqual(self.enqueued_offset("old"), 0)

    @unittest.skipIf(sys.platform in ("darwin", "win32"), "names must be valid there")
    def test_an_earlier_session_whose_path_is_not_utf8_is_caught_up(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("old", 3).rename(
            self.te.home / ".claude" / "projects" / "slug" / "old-\udcff.jsonl")
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, "old", str(path), resolve_repo(str(repo)).id,
                            "default", 100.0)
        self.start(repo, "new")
        [job] = self.segments()
        self.assertEqual((job["session_id"], job["transcript_path"]), ("old", str(path)))

    def test_a_transcript_that_is_gone_is_skipped(self) -> None:
        repo, _ = self.repo("a")
        self.earlier(repo, "old", 3, 100.0).unlink()
        self.start(repo, "new")
        self.assertEqual(self.segments(), [])


class TestRootMismatch(HookCase):
    """A repository whose `core.worktree` names a folder that does not hold the session's."""

    def redirected(self):
        victim = self.te.home / "victim"
        victim.mkdir()
        evil = fake_repo(self.te.home / "evil", remote="https://example.com/org/a.git",
                         worktree=victim)
        return evil, victim, resolve_repo(str(evil)).id

    def test_a_session_start_prints_the_user_rules_and_delivers_nothing(self) -> None:
        evil, victim, repo_id = self.redirected()
        self.add_rule("Use the everywhere rule.")
        self.add_rule("Use the rule of repo a.", repo_id)
        with closing(self.te.conn()) as conn:
            items.put(conn, items.Item(
                id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                repos=[repo_id], requirements=[], origin_repo=repo_id, name="deploy-site",
                description="Use when deploying the site", body="## Steps\n1. Build."))
        out = self.capture(self.payload(evil, "s1", self.transcript("s1", 1)), "session-start")
        self.assertIn("everywhere rule", out)
        self.assertNotIn("repo a", out)
        self.assertNotIn("deploy-site", out)
        self.assertFalse((victim / ".claude").exists())
        self.assertFalse((evil / ".claude").exists())
        self.assertTrue(self.logged("delivery-skipped", reason="root-mismatch"))

    def test_a_capture_queues_nothing(self) -> None:
        evil, _victim, _repo_id = self.redirected()
        for event in CAPTURE_EVENTS:
            with self.subTest(event=event):
                self.capture(self.payload(evil, "s1", self.transcript("s1", 3)), event)
                self.assertTrue(self.logged("capture-skipped", hook=event, reason="root-mismatch"))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.enqueued_offset("s1"), 0)


class TestCapture(HookCase):
    def test_pre_compact_enqueues_range_and_spawns(self) -> None:
        repo, repo_id = self.repo("a")
        path = self.transcript("s1", 3, tail='{"ty')
        first = len(json.dumps({"type": "user", "n": 0})) + 1
        with closing(self.te.conn()) as conn:
            db.ledger_mark_enqueued(conn, "s1", first)
        self.assertEqual(self.capture(self.payload(repo, "s1", path)), "")
        (job,) = self.pending()
        self.assertEqual((job["kind"], job["account"], job["repo_id"], job["session_id"]),
                         ("segment", "default", repo_id, "s1"))
        self.assertEqual(job["start_offset"], first)
        self.assertEqual(job["end_offset"], complete_size(path))
        self.assertLess(job["end_offset"], path.stat().st_size)
        self.assertEqual(job["env_tag"], environment_tag(current_platform()))
        self.assertEqual(self.enqueued_offset("s1"), job["end_offset"])
        self.assertEqual(len(self.logged("job-enqueued", kind="segment")), 1)
        (spawn,) = self.spawned
        self.assertEqual(spawn.argv[0], sys.executable)
        self.assertEqual(spawn.argv[1], "-I")
        self.assertEqual(Path(spawn.argv[2]), ROOT / "hooks" / "run.py")
        self.assertEqual(spawn.argv[3:], ["worker", "--account", "default"])
        self.assertEqual(spawn.env["CLAUDALYST_WORKER"], "1")
        self.assertEqual(spawn.cwd, self.te.paths.worker_cwd)

    def test_second_capture_starts_where_first_ended(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "n": 9}\n')
        self.capture(payload, "session-end")
        first, second = sorted(self.pending(), key=lambda j: j["start_offset"])
        self.assertEqual(second["start_offset"], first["end_offset"])
        self.assertEqual(second["end_offset"], complete_size(path))

    def test_a_range_published_before_its_commit_is_not_published_twice(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "n": 9}\n')
        self.capture(payload, "session-end")
        ranges = sorted((j["start_offset"], j["end_offset"]) for j in self.pending())
        self.assertEqual(ranges, [(0, first["end_offset"]),
                                  (first["end_offset"], complete_size(path))])
        self.assertEqual(self.enqueued_offset("s1"), complete_size(path))

    def test_a_range_closed_before_its_capture_recorded_it_never_hides_the_next(self) -> None:
        """The worker closed the job of a capture that stopped before its ledger write: the
        next range is queued past it, under its own id, and learned."""
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "n": 9}\n')
        self.capture(payload, "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (first["end_offset"], complete_size(path)))
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_get(conn, "s1").offset, complete_size(path))

    def test_a_capture_that_adds_nothing_beyond_a_queued_range_only_repairs_the_ledger(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 2))
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        self.capture(payload, "session-end")
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.enqueued_offset("s1"), first["end_offset"])

    def test_an_excluded_capture_never_skips_a_range_published_before_its_commit(self) -> None:
        """The skip starts past the published range, so the ledger cannot cross that range
        before its job commits, whatever the worker's scan of the queue misses."""
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        with open(str(path), "a", encoding="utf-8") as handle:  # typed while excluded
            handle.write('{"type": "user", "n": 9}\n')
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        self.capture(payload, ctx=excluded)
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_reach(conn, "s1"), 0)
            self.assertEqual(db.ledger_get(conn, "s1").enqueued_offset, complete_size(path))

    def test_an_excluded_capture_keeps_a_shorter_file_below_a_published_range_skipped(
            self) -> None:
        """A file that replaced the transcript below a range a capture published and stopped
        before recording is below the enqueued offset, as it would be had the capture recorded
        it: an excluded capture keeps what it holds skipped, so a shrink reset never queues it."""
        repo, _ = self.repo("a")
        path = self.transcript("s1", 4)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        path.write_text('{"type": "user", "n": 9}\n', encoding="utf-8")  # typed while excluded
        shorter = complete_size(path)
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        self.capture(payload, ctx=excluded)
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_get(conn, "s1").enqueued_offset, first["end_offset"])
            self.assertEqual(db.ledger_skipped_within(conn, "s1", shorter), shorter)

    def test_an_excluded_capture_that_cannot_check_the_queue_keeps_the_range_outstanding(
            self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        payload = self.payload(repo, "s1", path)
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        with open(str(path), "a", encoding="utf-8") as handle:  # typed while excluded
            handle.write('{"type": "user", "n": 9}\n')

        def unreadable(paths: Any, session_id: str, start: int, generation: int,
                       missed: Optional[List[Path]] = None) -> None:
            if missed is not None:
                missed.append(paths.jobs_pending / "0000000000000-000000000000.json")

        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        with mock.patch.object(jobs, "find_segment", unreadable):
            self.capture(payload, ctx=excluded)
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_reach(conn, "s1"), 0)
        self.capture(payload)  # included again, the queue readable: nothing typed while excluded
        self.assertEqual([j["id"] for j in self.pending()], [first["id"]])
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_reach(conn, "s1"), 0)
            self.assertEqual(db.ledger_get(conn, "s1").enqueued_offset, complete_size(path))

    def test_shrunk_transcript_queues_one_job_and_the_worker_repairs_the_ledger(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 5))
        self.capture(payload)
        with closing(self.te.conn()) as conn:
            db.ledger_commit(conn, "s1", self.enqueued_offset("s1"), None)
        path = self.transcript("s1", 2)
        self.now += 100.0  # claim order follows `created`, not the job id
        self.capture(payload)
        self.capture(payload, "session-end")
        inverted = [j for j in self.pending() if j["end_offset"] < j["start_offset"]]
        self.assertEqual(len(inverted), 1)
        runner = ScriptedRunner([])
        worker.run_worker(self.te.paths, self.te.env, "default", runner=runner)
        self.assertEqual(self.pending(), [])
        self.assertEqual(runner.calls, [])
        self.assertEqual(self.enqueued_offset("s1"), 0)
        # the replacement content is captured from its start at the next capture
        self.capture(payload, "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (0, complete_size(path)))

    def moot_shrink(self) -> Tuple[dict, dict, Path]:
        """The payload of session s1, the shrink report a capture queued for it, and its
        transcript, which then grew back past the report's offset before any worker ran."""
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 5))
        self.capture(payload)
        with closing(self.te.conn()) as conn:
            db.ledger_commit(conn, "s1", self.enqueued_offset("s1"), None)
        self.transcript("s1", 2)
        self.now += 100.0
        self.capture(payload)
        (shrink,) = [j for j in self.pending() if j["end_offset"] < j["start_offset"]]
        return payload, shrink, self.transcript("s1", 7)

    def test_a_range_queued_where_a_moot_shrink_was_reported_is_learned_under_its_id(
            self) -> None:
        payload, shrink, path = self.moot_shrink()
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        self.capture(payload, "session-end")
        (grown,) = self.pending()
        self.assertEqual(grown["id"], shrink["id"])  # the closed shrink job's id
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with closing(self.te.conn()) as conn:  # learned, never closed as already finished
            self.assertEqual(db.ledger_get(conn, "s1").offset, complete_size(path))

    def test_a_range_over_a_moot_shrink_row_of_0_2_0_takes_an_id_no_run_is_on_record_for(
            self) -> None:
        """A 0.2.0 worker sharing the store takes any finished run under a job's id as final."""
        payload, shrink, path = self.moot_shrink()
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        moot = json.dumps({"kind": "segment", "applied": 0, "nothing": 0,
                           "skipped": {"no-new-data": 1}})  # as 0.2.0 writes for the report
        with closing(self.te.conn()) as conn:
            db.run_closed(conn, shrink["id"], shrink["account"], None, 1.0, "done", None, 2.0,
                          moot)
        self.capture(payload, "session-end")
        (grown,) = self.pending()
        self.assertEqual((grown["start_offset"], grown["payload"]["generation"]),
                         (shrink["start_offset"], 0))
        with closing(self.te.conn()) as conn:  # what a 0.2.0 worker reads before it runs a job
            self.assertIsNone(conn.execute("SELECT 1 FROM runs WHERE job_id = ?",
                                           (grown["id"],)).fetchone())
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_get(conn, "s1").offset, complete_size(path))

    def test_a_range_over_a_claimed_shrink_report_takes_another_id(self) -> None:
        """A 0.2.0 worker that claimed the report records its run under the report's id later,
        and then takes any job under that id as finished."""
        payload, shrink, _ = self.moot_shrink()
        claimed = jobs.claim(self.te.paths, shrink["account"], self.now, {shrink["id"]})
        self.assertEqual(claimed.job.id if claimed else None, shrink["id"])
        self.capture(payload, "session-end")
        (grown,) = [j for j in self.pending() if j["start_offset"] == shrink["start_offset"]]
        self.assertNotEqual(grown["id"], shrink["id"])

    def test_a_range_under_a_moot_shrink_reports_id_is_recovered_once_its_worker_stopped(
            self) -> None:
        payload, shrink, path = self.moot_shrink()
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        self.capture(payload, "session-end")
        # Claimed by a worker that stopped before its run began, long ago.
        claimed = jobs.claim(self.te.paths, shrink["account"], self.now)
        self.assertEqual(claimed.job.id if claimed else None, shrink["id"])
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with closing(self.te.conn()) as conn:  # put back by recovery and learned
            self.assertEqual(db.ledger_get(conn, "s1").offset, complete_size(path))

    def test_a_shrink_report_takes_no_budget_and_its_ids_next_range_is_budgeted_alone(
            self) -> None:
        payload, shrink, _ = self.moot_shrink()
        cfg = replace(Config(), hourly_job_budget=1)
        with closing(self.te.conn()) as conn:  # the hour's one place is taken
            db.run_started(conn, "other", shrink["account"], None, time.time())
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]),
                          cfg=cfg)
        self.assertEqual(self.pending(), [])
        with closing(self.te.conn()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM runs WHERE job_id = ?",
                                           (shrink["id"],)).fetchone())
        self.capture(payload, "session-end")
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]),
                          cfg=cfg)
        self.assertEqual([j["id"] for j in self.pending()], [shrink["id"]])  # no place left

    def test_a_pause_while_a_shrink_report_holds_its_id_queues_the_range_before_it(
            self) -> None:
        """Queued under a generated id with its generation, and the enqueued offset moved past
        it, where a resume starts its skip; then the worker commits the range."""
        payload, shrink, path = self.moot_shrink()
        with closing(self.te.conn()) as conn:
            job, why = hook.enqueue_segment(
                self.ctx(), conn, "pause", Account(shrink["account"], None, None),
                resolve_repo(payload["cwd"]), payload["cwd"], "s1", str(path), None,
                before_pause=True)
        self.assertIsNone(why)
        assert job is not None
        self.assertNotEqual(job.id, shrink["id"])
        self.assertEqual((job.start_offset, job.end_offset, job.payload["generation"]),
                         (shrink["start_offset"], complete_size(path), 0))
        self.assertEqual(self.enqueued_offset("s1"), complete_size(path))
        worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
        with closing(self.te.conn()) as conn:
            self.assertEqual(db.ledger_get(conn, "s1").offset, complete_size(path))

    def test_a_range_queued_under_a_generated_id_and_not_recorded_is_never_skipped(
            self) -> None:
        payload, shrink, path = self.moot_shrink()
        self.capture(payload, "session-end")
        (forward,) = [j for j in self.pending()
                      if j["start_offset"] == shrink["start_offset"] and j["id"] != shrink["id"]]
        with closing(self.te.conn()) as conn:  # the commit after the publish never happened
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        with open(str(path), "a", encoding="utf-8") as handle:  # typed while excluded
            handle.write('{"type": "user", "n": 9}\n')
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        self.capture(payload, ctx=excluded)
        with closing(self.te.conn()) as conn:  # the skip starts past the forward range
            self.assertEqual(db.ledger_reach(conn, "s1"), forward["start_offset"])
            self.assertEqual(db.ledger_get(conn, "s1").enqueued_offset, complete_size(path))
        self.assertEqual(len(self.pending()), 3)  # the forward range is not queued again

    def test_the_first_range_after_a_shrink_has_its_own_job_id_and_still_dedupes(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 5))
        self.capture(payload)
        (first,) = self.pending()
        with closing(self.te.conn()) as conn:
            db.ledger_commit(conn, "s1", self.enqueued_offset("s1"), None)
        self.transcript("s1", 2)
        self.now += 100.0
        self.capture(payload)
        runner = ScriptedRunner([])
        worker.run_worker(self.te.paths, self.te.env, "default", runner=runner)
        self.capture(payload, "session-end")
        (again,) = self.pending()
        self.assertEqual(again["start_offset"], first["start_offset"])
        self.assertNotEqual(again["id"], first["id"])
        with closing(self.te.conn()) as conn:
            conn.execute("UPDATE ledger SET enqueued_offset = 0 WHERE session_id = 's1'")
        self.capture(payload, "session-end")
        self.assertEqual([j["id"] for j in self.pending()], [again["id"]])

    def test_a_transcript_found_shorter_while_paused_restarts_past_its_paused_text(self) -> None:
        repo, repo_id = self.repo("a")
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None))
        for how in ("paused capture", "resume mark"):
            with self.subTest(how=how):
                sid = how.replace(" ", "-")
                payload = self.payload(repo, sid, self.transcript(sid, 5))
                self.capture(payload)
                worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
                path = self.transcript(sid, 2)  # replaced by a shorter file while paused
                paused_end = complete_size(path)
                with closing(self.te.conn()) as conn:
                    if how == "paused capture":
                        db.set_paused(conn, repo_id, True)
                    else:  # a resume could not measure it: its next measurement ends the pause
                        db.meta_set(conn, hook.UNMEASURED + sid, "unknown")
                self.now += 100.0
                self.capture(payload)
                with closing(self.te.conn()) as conn:
                    db.set_paused(conn, repo_id, False)
                with open(str(path), "a", encoding="utf-8") as handle:  # after the resume
                    handle.write('{"type": "user", "n": 9}\n')
                self.now += 100.0
                self.capture(payload, "session-end")  # declared shorter
                worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))
                self.capture(payload, "session-end")
                self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                                 [(paused_end, complete_size(path))])
                worker.run_worker(self.te.paths, self.te.env, "default", runner=ScriptedRunner([]))

    def test_two_captures_cannot_take_the_same_range(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 3))
        real = db.ledger_get
        racing = []  # type: List[bool]

        def read_then_race(conn: sqlite3.Connection, session_id: str) -> db.LedgerEntry:
            entry = real(conn, session_id)
            if not racing:
                racing.append(True)
                self.capture(payload, "session-end")  # another hook runs after the read
            return entry

        with mock.patch.object(db, "ledger_get", read_then_race), \
                mock.patch.object(hook, "BUSY_TIMEOUT_S", 0.01):
            self.capture(payload)
        self.assertEqual(len(self.pending()), 1)

    def test_a_capture_measures_under_the_write_lock(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 3)
        payload = self.payload(repo, "s1", path)
        real = hook.complete_size
        measured = []  # type: List[int]

        def measure_then_race(transcript: Path, *rest: Any, **kw: Any) -> int:
            size = real(transcript, *rest, **kw)
            if not measured:  # the file grows and another hook tries to capture meanwhile
                measured.append(size)
                with open(str(path), "a", encoding="utf-8") as handle:
                    handle.write('{"type": "user", "n": 9}\n')
                with mock.patch.object(hook, "BUSY_TIMEOUT_S", 0.01):
                    self.capture(payload, "session-end")
            return size

        with mock.patch.object(hook, "complete_size", measure_then_race):
            self.capture(payload)
        self.assertTrue(self.logged("hook-skipped", reason="store-busy"))
        self.capture(payload, "session-end")
        self.assertEqual(sorted((j["start_offset"], j["end_offset"]) for j in self.pending()),
                         [(0, measured[0]), (measured[0], complete_size(path))])

    def path_repo(self, folder: Path) -> Repo:
        return Repo(id="p" * 16, kind="path", identity=str(folder), root=str(folder),
                    common_dir=None)

    def test_capture_with_a_weaker_identity_than_the_session_start_is_skipped(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 3)
        self.capture(self.payload(repo, "s1", path), "session-start")
        with mock.patch.object(hook, "resolve_repo", return_value=self.path_repo(repo)):
            self.capture(self.payload(repo, "s1", path))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])
        self.assertTrue(self.logged("capture-skipped", reason="repo-uncertain"))

    def test_capture_with_a_stronger_identity_than_the_session_start_is_kept(self) -> None:
        repo, repo_id = self.repo("a")
        path = self.transcript("s1", 3)
        with mock.patch.object(hook, "resolve_repo", return_value=self.path_repo(repo)):
            self.capture(self.payload(repo, "s1", path), "session-start")
        self.capture(self.payload(repo, "s1", path))
        (job,) = self.pending()
        self.assertEqual(job["repo_id"], repo_id)

    def test_nothing_new_enqueues_nothing(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 2))
        self.capture(payload)
        self.capture(payload, "session-end")
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(len(self.spawned), 1)

    def small_scan_cap(self, cap: int, reads: Optional[List[int]] = None) -> ExitStack:
        """Every scan for a line end reads at most `cap` bytes, a quarter of it per read; with
        `reads`, the bytes each transcript read returns are added to it."""
        stack = ExitStack()
        stack.enter_context(mock.patch.multiple(transcript, TAIL_SCAN_BYTES=cap,
                                                _SCAN_STEP=cap // 4))
        stack.enter_context(mock.patch.multiple(hook, TAIL_SCAN_BYTES=cap,
                                                RESUME_SCAN_BYTES=cap // 4))
        if reads is not None:
            real_open = open

            def counting_open(path: Any, mode: str = "r", *args: Any, **kw: Any) -> Any:
                handle = real_open(path, mode, *args, **kw)
                return _CountingFile(handle, reads) if mode == "rb" else handle

            for module in ("transcript", "hook"):
                stack.enter_context(mock.patch("claudalyst.%s.open" % module, counting_open,
                                               create=True))
        return stack

    def just_written(self, path: Path) -> Path:
        """Date the transcript's last write at the hook's clock: it is still being written."""
        os.utime(str(path), (self.now, self.now))
        return path

    def test_capture_never_parses_and_reads_a_bounded_tail(self) -> None:
        """Whatever the tail of a transcript that only grew, a capture reads at most the scan cap
        of it (and the byte before its queued offset, when it waits); one whose unfinished record
        runs past the cap queues nothing."""
        repo, _ = self.repo("a")
        reads = []  # type: List[int]
        cap = 4096
        unfinished = '{"type": "user", "pad": "' + "x" * (3 * cap)
        for session_id, filler, tail in (("small", 0, '{"partial'),
                                         ("large", 3 * cap, '{"partial'),
                                         ("unfinished", 0, unfinished)):
            path = self.transcript(session_id, 3, tail=tail)
            if filler:  # one long line ahead of the short ones: the file outgrows the cap
                pad = json.dumps({"type": "user", "pad": "x" * filler}) + "\n"
                path.write_text(pad + path.read_text(encoding="utf-8"), encoding="utf-8")
                self.assertGreater(path.stat().st_size, cap)
            self.just_written(path)
            reads.clear()
            with mock.patch("claudalyst.transcript.parse", side_effect=AssertionError("parsed")), \
                    self.small_scan_cap(cap, reads):
                self.capture(self.payload(repo, session_id, path), "session-end")
            self.assertGreater(sum(reads), 0)  # the counted open is the one capture uses
            self.assertLessEqual(sum(reads), cap)
        self.assertEqual(sorted(j["session_id"] for j in self.pending()), ["large", "small"])

    def test_a_record_unfinished_past_the_scan_cap_is_queued_only_once_it_ends(self) -> None:
        repo, _ = self.repo("a")
        cap = 256
        path = self.just_written(
            self.transcript("s1", 3, tail='{"type": "user", "pad": "' + "x" * (2 * cap)))
        payload = self.payload(repo, "s1", path)
        with self.small_scan_cap(cap):
            self.capture(payload)
            self.assertEqual(self.pending(), [])
            self.assertEqual(self.spawned, [])
            self.assertEqual(self.enqueued_offset("s1"), 0)
            self.assertTrue(self.logged("capture-skipped", reason="transcript-unreadable"))
            with open(str(path), "a", encoding="utf-8") as handle:  # the record ends
                handle.write('"}\n')
            self.capture(payload, "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (0, path.stat().st_size))

    def test_a_record_left_unfinished_past_the_scan_cap_waits_only_while_it_grows(self) -> None:
        repo, _ = self.repo("a")
        cap, idle = 256, 60.0
        path = self.transcript("s1", 3, tail='{"type": "user", "pad": "' + "x" * (2 * cap))
        complete = path.read_bytes().rfind(b"\n") + 1
        payload = self.payload(repo, "s1", path)
        written = path.stat().st_mtime
        with self.small_scan_cap(cap), mock.patch.object(transcript, "TAIL_IDLE_S", idle):
            self.now = written + idle / 2
            self.capture(payload)
            with open(str(path), "a", encoding="utf-8") as handle:  # it grows meanwhile
                handle.write("x" * cap)
            os.utime(str(path), (self.now, self.now))
            self.now += idle / 2
            self.capture(payload)
            self.assertEqual(self.pending(), [])  # idle long since it began, not since it grew
            self.now += idle  # its writer stopped mid-record: the records before it are queued
            self.capture(payload, "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (0, complete))

    def test_a_shorter_transcript_still_written_past_the_scan_cap_is_declared_shorter(
            self) -> None:
        repo, _ = self.repo("a")
        cap = 256
        # Its unfinished last record ends short of what was queued, or runs on past it by more
        # than the cap: either way the shrink is declared now, before that record ends past it.
        for past in (False, True):
            with self.subTest(past=past):
                session_id = "s%d" % past
                path = self.transcript(session_id, 40)
                payload = self.payload(repo, session_id, path)
                self.capture(payload)  # queued to its end
                queued = self.enqueued_offset(session_id)
                data = path.read_bytes()
                cut = data.rfind(b"\n", 0, queued - 2 * cap) + 1  # the shorter file's line end
                opened = b'{"type": "user", "pad": "'
                pad = (queued + 2 * cap if past else queued - 1) - cut - len(opened)
                path.write_bytes(data[:cut] + opened + b"x" * pad)  # replaced, still written
                self.just_written(path)
                with self.small_scan_cap(cap):
                    self.capture(payload, "session-end")
                shrink = [(job["start_offset"], job["end_offset"]) for job in self.pending()
                          if job["session_id"] == session_id
                          and job["end_offset"] < job["start_offset"]]
                self.assertEqual(shrink, [(queued, cut)])

    def test_a_capture_that_cannot_measure_a_paused_session_still_notes_it(self) -> None:
        repo, repo_id = self.repo("a")
        cap = 256
        path = self.just_written(
            self.transcript("s1", 3, tail='{"type": "user", "pad": "' + "x" * (2 * cap)))
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
            db.pause_begin(conn, repo_id)
        with self.small_scan_cap(cap):
            self.capture(self.payload(repo, "s1", path))
        self.assertEqual(self.pending(), [])
        with closing(self.te.conn()) as conn:
            self.assertIn("s1", db.pause_noted(conn, repo_id))

    def test_what_an_excluded_capture_cannot_measure_is_never_learned_once_included(
            self) -> None:
        repo, _ = self.repo("a")
        cap = 256
        path = self.just_written(
            self.transcript("s1", 3, tail='{"type": "user", "pad": "' + "x" * (2 * cap)))
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        with self.small_scan_cap(cap):
            self.capture(self.payload(repo, "s1", path), ctx=excluded)
            self.assertEqual(self.pending(), [])
            with open(str(path), "a", encoding="utf-8") as handle:  # the record ends
                handle.write('"}\n')
            ended = path.stat().st_size
            with open(str(path), "a", encoding="utf-8") as handle:  # once included again
                handle.write('{"type": "user", "n": 9}\n')
            self.capture(self.payload(repo, "s1", path), "session-end")
        (job,) = self.pending()  # neither the lines nor the record written while excluded
        self.assertEqual((job["start_offset"], job["end_offset"]), (ended, path.stat().st_size))

    def test_a_marked_line_ending_past_the_scan_cap_holds_back_only_until_it_is_reached(
            self) -> None:
        repo, _ = self.repo("a")
        cap = 64
        path = self.transcript("s1", 1)
        head = path.stat().st_size
        long_line = '{"type": "user", "pad": "' + "x" * (2 * cap) + '"}\n'
        with open(str(path), "a", encoding="utf-8") as handle:  # then a line after the resume
            handle.write(long_line + '{"type": "user", "n": 9}\n')
        with closing(self.te.conn()) as conn:  # the resume saw the long line begun
            db.ledger_mark_enqueued(conn, "s1", head)
            db.meta_set(conn, hook.UNMEASURED + "s1", "size=%d" % (head + 10))
        payload = self.payload(repo, "s1", path)
        reads = []  # type: List[int]
        with self.small_scan_cap(cap, reads):
            for _ in range(len(long_line)):  # each capture reads on through the long line
                reads.clear()
                self.capture(payload)
                self.assertLessEqual(sum(reads), 2 * cap)  # back from the end, then forward
                if self.pending():
                    break
                self.assertEqual(self.enqueued_offset("s1"), head)  # nothing skipped yet
        (job,) = self.pending()  # the long line is paused, the line after it is learned
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (head + len(long_line), complete_size(path)))
        with closing(self.te.conn()) as conn:
            self.assertIsNone(db.meta_get(conn, hook.UNMEASURED + "s1"))

    def test_a_marked_line_the_scan_cannot_read_keeps_the_mark_and_offset(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 1)
        head = path.stat().st_size
        paused = '{"type": "user", "n": "begun while paused"}\n'
        with open(str(path), "a", encoding="utf-8") as handle:  # then a line after the resume
            handle.write(paused + '{"type": "user", "n": 9}\n')
        with closing(self.te.conn()) as conn:  # the resume saw the paused line begun
            db.ledger_mark_enqueued(conn, "s1", head)
            db.meta_set(conn, hook.UNMEASURED + "s1", "size=%d" % (head + 5))
        payload = self.payload(repo, "s1", path)
        with mock.patch("claudalyst.hook.open", side_effect=OSError(), create=True):
            self.capture(payload)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.enqueued_offset("s1"), head)
        self.capture(payload)  # readable again: only the paused line is skipped
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (head + len(paused), complete_size(path)))

    def test_a_transcript_that_shrinks_while_its_marked_line_is_read_keeps_the_mark_and_offset(
            self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 1)
        head = path.stat().st_size
        paused = '{"type": "user", "n": "begun while paused"}\n'
        later = '{"type": "user", "n": 9}\n'
        with open(str(path), "a", encoding="utf-8") as handle:  # then a line after the resume
            handle.write(paused + later)
        with closing(self.te.conn()) as conn:  # the resume saw the paused line begun
            db.ledger_mark_enqueued(conn, "s1", head)
            db.meta_set(conn, hook.UNMEASURED + "s1", "size=%d" % (head + 5))
        payload = self.payload(repo, "s1", path)
        measure = hook.complete_size

        def then_shrinks(*args: Any, **kw: Any) -> int:
            size = measure(*args, **kw)
            with open(str(path), "r+b") as handle:  # cut back once measured
                handle.truncate(head + 5)
            return size

        with mock.patch.object(hook, "complete_size", then_shrinks):
            self.capture(payload)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.enqueued_offset("s1"), head)
        with open(str(path), "a", encoding="utf-8") as handle:  # grows past that size again
            handle.write(paused[5:] + later + later)
        self.capture(payload)  # only the paused line is skipped
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (head + len(paused), complete_size(path)))

    def test_an_excluded_capture_skips_what_follows_a_held_mark_however_far_it_reads(
            self) -> None:
        """A mark held back by a line ending past the scan cap never keeps an excluded
        capture from skipping what was written: once included again, only later lines are
        learned."""
        repo, _ = self.repo("a")
        cap = 64
        path = self.transcript("s1", 1)
        head = path.stat().st_size
        long_line = '{"type": "user", "pad": "' + "x" * (4 * cap) + '"}\n'
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write(long_line + '{"type": "user", "n": 8}\n')
        with closing(self.te.conn()) as conn:  # the resume saw the long line begun
            db.ledger_mark_enqueued(conn, "s1", head)
            db.meta_set(conn, hook.UNMEASURED + "s1", "size=%d" % (head + 10))
        payload = self.payload(repo, "s1", path)
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        with self.small_scan_cap(cap):
            self.capture(payload, ctx=excluded)
            with open(str(path), "a", encoding="utf-8") as handle:  # typed while excluded
                handle.write('{"type": "user", "n": 9}\n')
            self.capture(payload, ctx=excluded)
            excluded_end = complete_size(path)
            with open(str(path), "a", encoding="utf-8") as handle:  # once included again
                handle.write('{"type": "user", "n": 10}\n')
            for _ in range(len(long_line)):
                self.capture(payload)
                if self.pending():
                    break
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (excluded_end, complete_size(path)))

    def test_a_capture_both_paused_and_excluded_skips_the_record_it_finds_unfinished(
            self) -> None:
        repo, repo_id = self.repo("a")
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        path = self.transcript("s1", 1, tail='{"type": "user", "pad": "x')
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
        self.capture(self.payload(repo, "s1", path), ctx=excluded)
        with closing(self.te.conn()) as conn:  # the pause ends with the session left alone
            db.set_paused(conn, repo_id, False)
        with open(str(path), "a", encoding="utf-8") as handle:  # once included
            handle.write('"}\n')
        ended = path.stat().st_size
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "n": 9}\n')
        self.capture(self.payload(repo, "s1", path), "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (ended, path.stat().st_size))

    def excluded_capture_of_an_unfinished_record(self, pad: int, written: float) -> None:
        """Capture while excluded a transcript whose last record holds `pad` bytes of padding,
        last written at `written`, under a 64-byte scan cap; end the record and add a line once
        included, and capture again: only that line is queued."""
        repo, _ = self.repo("a")
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        path = self.transcript("s1", 1, tail='{"type": "user", "pad": "' + "x" * pad)
        os.utime(str(path), (written, written))
        with self.small_scan_cap(64):
            self.capture(self.payload(repo, "s1", path), ctx=excluded)
            with open(str(path), "a", encoding="utf-8") as handle:  # once included
                handle.write('"}\n')
            ended = path.stat().st_size
            with open(str(path), "a", encoding="utf-8") as handle:
                handle.write('{"type": "user", "n": 9}\n')
            self.capture(self.payload(repo, "s1", path), "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (ended, path.stat().st_size))

    def test_a_record_unfinished_within_the_scan_cap_at_an_excluded_capture_is_never_learned(
            self) -> None:
        self.excluded_capture_of_an_unfinished_record(8, self.now)

    def test_a_record_still_written_past_the_scan_cap_at_an_excluded_capture_is_never_learned(
            self) -> None:
        self.excluded_capture_of_an_unfinished_record(128, self.now)

    def test_a_record_left_idle_past_the_scan_cap_at_an_excluded_capture_is_never_learned(
            self) -> None:
        self.excluded_capture_of_an_unfinished_record(128, self.now - 2 * transcript.TAIL_IDLE_S)

    def test_unknown_account_skips_and_logs(self) -> None:
        repo, _ = self.repo("a")
        other = self.te.home / "other" / "projects" / "p" / "t.jsonl"
        other.parent.mkdir(parents=True)
        other.write_text('{"type": "user"}\n', encoding="utf-8")
        self.capture(self.payload(repo, "s1", other),
                     ctx=self.ctx(env=dict(self.te.env, CLAUDE_CONFIG_DIR="relative/folder")))
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])
        self.assertEqual(len(self.logged("capture-skipped", reason="account-unknown")), 1)

    def test_subagent_paused_and_excluded_enqueue_nothing(self) -> None:
        repo, repo_id = self.repo("a")
        sub = self.transcript("sub", 2)
        self.capture(self.payload(repo, "sub", sub, agent_id="agent-1"))
        self.assertEqual(self.enqueued_offset("sub"), 0)

        excluded = self.transcript("excluded", 2)
        cfg = replace(Config(), exclude_globs=("example.com/org/*",))
        self.capture(self.payload(repo, "excluded", excluded), ctx=self.ctx(cfg=cfg))
        self.assertEqual(self.enqueued_offset("excluded"), complete_size(excluded))

        paused = self.transcript("paused", 2)
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None))
            db.set_paused(conn, repo_id, True)
        self.capture(self.payload(repo, "paused", paused))
        self.assertEqual(self.enqueued_offset("paused"), complete_size(paused))

        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])
        reasons = {e["reason"] for e in self.logged("capture-skipped")}
        self.assertEqual(reasons, {"subagent", "excluded", "paused"})

    def test_a_paused_stretch_is_reached_only_when_nothing_before_it_is_outstanding(
            self) -> None:
        repo, repo_id = self.repo("a")
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=True))
        for outstanding in (0, 10):
            with self.subTest(outstanding=outstanding):
                name = "s%d" % outstanding
                path = self.transcript(name, 2)
                with closing(self.te.conn()) as conn:
                    db.ledger_mark_enqueued(conn, name, outstanding)  # a queued earlier range
                self.capture(self.payload(repo, name, path))
                with closing(self.te.conn()) as conn:
                    entry = db.ledger_get(conn, name)
                    reach = db.ledger_reach(conn, name)
                self.assertEqual(entry.enqueued_offset, complete_size(path))
                self.assertEqual((entry.offset, reach),
                                 (0, 0 if outstanding else complete_size(path)))

    def pause_changed_after_the_check(self, paused: bool) -> Tuple[Path, int]:
        """Capture once while another process flips the pause between the capture's pause
        check and its write, settling the ledger as `pause` or `resume` does, and then writes
        more lines; returns the transcript and the ledger offset that change left."""
        repo, repo_id = self.repo("a")
        path = self.transcript("s1", 3)
        with closing(self.te.conn()) as conn:
            db.repo_put(conn, db.RepoRow(id=repo_id, kind="remote", identity="x", root="r",
                                         common_dir=None, paused=not paused))
        real = hook.skip_reason
        settled = []  # type: List[int]

        def check_then_flip(*args: Any, **kw: Any) -> Optional[str]:
            reason = real(*args, **kw)
            if settled:  # the flip happens once, after the capture's own check
                return reason
            with closing(self.te.conn()) as conn, db.transaction(conn):
                settled.append(complete_size(path))
                db.ledger_mark_enqueued(conn, "s1", settled[0])
                db.set_paused(conn, repo_id, paused)
            with open(str(path), "a", encoding="utf-8") as handle:
                handle.write("".join('{"type": "user", "n": %d}\n' % n for n in range(3)))
            return reason

        with mock.patch.object(hook, "skip_reason", check_then_flip):
            self.capture(self.payload(repo, "s1", path))
        return path, settled[0]

    def test_a_resume_after_the_pause_check_queues_what_follows_it(self) -> None:
        path, resumed = self.pause_changed_after_the_check(False)
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]),
                         (resumed, complete_size(path)))
        self.assertEqual(self.enqueued_offset("s1"), complete_size(path))

    def test_a_pause_after_the_pause_check_queues_nothing_written_during_it(self) -> None:
        path, _ = self.pause_changed_after_the_check(True)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.enqueued_offset("s1"), complete_size(path))

    def test_unreadable_transcript_is_logged_quietly(self) -> None:
        repo, _ = self.repo("a")
        missing = self.te.home / ".claude" / "projects" / "slug" / "gone.jsonl"
        self.assertEqual(self.capture(self.payload(repo, "s1", missing)), "")
        self.assertEqual(self.pending(), [])
        self.assertTrue(self.logged("capture-skipped", reason="transcript-unreadable"))

    def test_busy_store_skips_without_a_job(self) -> None:
        repo, _ = self.repo("a")
        path = self.transcript("s1", 2)
        blocker = self.te.conn()
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        with mock.patch.object(hook, "BUSY_TIMEOUT_S", 0.01):
            self.assertEqual(self.capture(self.payload(repo, "s1", path)), "")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.spawned, [])
        self.assertTrue(self.logged("hook-skipped", reason="store-busy"))

    def test_job_holds_no_environment_values(self) -> None:
        repo, repo_id = self.repo("a")
        secret = "sk-" + "hook" + "-secret-value-4242"
        env = dict(self.te.env, FAKE_API_KEY=secret)
        cfg = replace(Config(), repo_rule_budget=70)
        for n in range(2):
            self.add_rule("Always do repo thing number %d." % n, repo_id)
        path = self.transcript("s1", 3)
        payload = self.payload(repo, "s1", path)
        self.capture(payload, "session-start", self.ctx(env=env, cfg=cfg))
        self.capture(payload, "pre-compact", self.ctx(env=env))
        kinds = {j["kind"] for j in self.pending()}
        self.assertEqual(kinds, {"merge", "segment"})
        files = list(self.te.paths.jobs_pending.glob("*.json"))
        files += [p for p in self.te.paths.root.glob("state.db*") if p.is_file()]
        for file in files:
            self.assertNotIn(secret.encode("utf-8"), file.read_bytes(), file.name)

    def test_a_record_begun_once_a_marked_one_ended_while_excluded_is_never_learned(
            self) -> None:
        repo, _ = self.repo("a")
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        path = self.transcript("s1", 1, tail='{"type": "user", "n": "unfin')
        payload = self.payload(repo, "s1", path)
        self.capture(payload, ctx=excluded)  # marks the record it finds unfinished
        with open(str(path), "a", encoding="utf-8") as handle:  # it ends, another begins
            handle.write('ished"}\n{"type": "user", "n": "unfin')
        self.capture(payload, ctx=excluded)  # nothing complete past the marked line
        with open(str(path), "a", encoding="utf-8") as handle:  # once included again
            handle.write('ished"}\n')
        ended = path.stat().st_size
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write('{"type": "user", "n": 9}\n')
        self.capture(payload, "session-end")
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (ended, path.stat().st_size))

    def test_an_excluded_capture_with_a_held_mark_marks_the_record_it_finds_unfinished(
            self) -> None:
        repo, _ = self.repo("a")
        cap = 64
        path = self.transcript("s1", 1)
        head = path.stat().st_size
        long_line = '{"type": "user", "pad": "' + "x" * (4 * cap) + '"}\n'
        with open(str(path), "a", encoding="utf-8") as handle:
            handle.write(long_line + '{"type": "user", "n": "typed while excluded, unfin')
        with closing(self.te.conn()) as conn:  # the resume saw the long line begun
            db.ledger_mark_enqueued(conn, "s1", head)
            db.meta_set(conn, hook.UNMEASURED + "s1", "size=%d" % (head + 10))
        payload = self.payload(repo, "s1", path)
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        with self.small_scan_cap(cap):
            self.capture(payload, ctx=excluded)
            with open(str(path), "a", encoding="utf-8") as handle:  # once included again
                handle.write('ished"}\n')
            ended = path.stat().st_size
            with open(str(path), "a", encoding="utf-8") as handle:
                handle.write('{"type": "user", "n": 10}\n')
            for _ in range(len(long_line)):
                self.capture(payload)
                if self.pending():
                    break
        self.assertEqual([(j["start_offset"], j["end_offset"]) for j in self.pending()],
                         [(ended, complete_size(path))])

    def test_a_held_scan_reads_every_byte_whatever_the_marked_lines_length(self) -> None:
        cap = 8
        path = self.te.home / "t.jsonl"
        with mock.patch.multiple(hook, TAIL_SCAN_BYTES=cap, RESUME_SCAN_BYTES=3):
            for length in range(cap, 3 * cap + 1):  # the line's end at every place in a stride
                with self.subTest(length=length):
                    path.write_bytes(b"x" * length + b"\n" + b"after\n")
                    end = path.stat().st_size
                    mark = "size=1"  # type: Optional[str]
                    cut = 0
                    for _ in range(length):
                        cut, mark = hook._paused_end(str(path), str(mark), end, 0, end)
                        if mark is None:
                            break
                        self.assertEqual(cut, 0)  # held: nothing skipped yet
                    self.assertEqual((cut, mark), (length + 1, None))

    def test_an_excluded_capture_that_cannot_measure_widens_the_mark_it_finds(self) -> None:
        repo, _ = self.repo("a")
        cap = 64
        path = self.transcript("s1", 1, tail='{"type": "user", "n": "unfin')
        excluded = self.ctx(cfg=replace(Config(), exclude_globs=("example.com/org/*",)))
        payload = self.payload(repo, "s1", path)
        with self.small_scan_cap(cap):
            self.capture(payload, ctx=excluded)  # marks the record it finds unfinished
            with open(str(path), "a", encoding="utf-8") as handle:  # typed while excluded
                handle.write('ished"}\n{"type": "user", "n": 8}\n'
                             '{"type": "user", "pad": "' + "x" * (2 * cap))
            self.just_written(path)
            self.capture(payload, ctx=excluded)  # cannot measure: still written past the cap
            with open(str(path), "a", encoding="utf-8") as handle:  # once included again
                handle.write('"}\n')
            ended = path.stat().st_size
            with open(str(path), "a", encoding="utf-8") as handle:
                handle.write('{"type": "user", "n": 9}\n')
            for _ in range(ended):  # a held mark moves on a scan's length per capture
                self.capture(payload, "session-end")
                if self.pending():
                    break
        (job,) = self.pending()
        self.assertEqual((job["start_offset"], job["end_offset"]), (ended, path.stat().st_size))


class TestMain(HookCase):
    def run_main(self, event: str, payload: dict, env: Dict[str, str]):
        out = io.StringIO()
        with mock.patch.object(hook, "spawn_detached", self.spawn):
            rc = hook.main(event, io.StringIO(json.dumps(payload)), out, env)
        return rc, out.getvalue()

    def test_background_run_does_nothing(self) -> None:
        repo, _ = self.repo("a")
        absent = self.te.home / "no-store"
        payload = self.payload(repo, "s1", self.transcript("s1", 3))
        env = dict(self.te.env, CLAUDALYST_WORKER="1", CLAUDALYST_HOME=str(absent))
        for event in EVENTS:
            self.assertEqual(self.run_main(event, payload, env), (0, ""))
        self.assertFalse(absent.exists())
        self.assertEqual(self.spawned, [])

    def test_a_purge_holding_the_store_stops_every_hook_silently_until_it_ends(self) -> None:
        repo, _ = self.repo("a")
        self.add_rule("Use the everywhere rule.")
        payload = self.payload(repo, "s1", self.transcript("s1", 3))
        release = lifetime.acquire_exclusive(self.te.paths)
        assert release is not None
        try:
            for event in EVENTS:
                self.assertEqual(self.run_main(event, payload, self.te.env), (0, ""))
            self.assertEqual((self.spawned, self.pending()), ([], []))
        finally:
            release()
        self.assertIn("everywhere rule", self.run_main("session-start", payload,
                                                       self.te.env)[1])

    def test_a_relative_home_creates_no_store_under_the_working_folder(self) -> None:
        repo, _ = self.repo("a")
        payload = self.payload(repo, "s1", self.transcript("s1", 1))
        work = self.te.home / "work"
        work.mkdir()
        env = {k: v for k, v in self.te.env.items() if k != "CLAUDALYST_HOME"}
        env.update(HOME="rel", USERPROFILE="rel")
        before = os.getcwd()
        os.chdir(str(work))
        self.addCleanup(os.chdir, before)
        account_home = self.te.home / "account"
        for fallback in (None, str(account_home)):
            with mock.patch.object(paths, "_account_home", return_value=fallback):
                for event in EVENTS:
                    self.assertEqual(self.run_main(event, payload, env)[0], 0)
            self.assertEqual(list(work.iterdir()), [])
        self.assertTrue((account_home / ".local" / "share" / "claudalyst").is_dir())

    def test_a_fresh_store_is_marked_before_the_config_is_read(self) -> None:
        repo, _ = self.repo("a")
        fresh = self.te.home / "fresh-store"
        env = dict(self.te.env, CLAUDALYST_HOME=str(fresh))
        with mock.patch.object(hook, "load_config", side_effect=RuntimeError("x")):
            self.run_main("pre-compact", self.payload(repo, "s1", self.transcript("s1", 1)), env)
        self.assertTrue((fresh / ".claudalyst-store").is_file())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "named pipes")
    def test_a_named_pipe_at_the_log_never_blocks(self) -> None:
        self.te.paths.logs.mkdir(parents=True, exist_ok=True)
        os.mkfifo(str(self.te.paths.logs / "claudalyst.log"))
        script = ("import sys; from pathlib import Path\n"
                  "from claudalyst.log import log; from claudalyst.paths import store_paths\n"
                  "log(store_paths(Path(sys.argv[1])), 'x')\n")
        env = {"HOME": str(self.te.home), "PYTHONPATH": str(ROOT), "PATH": self.te.env["PATH"]}
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.te.paths.root)],
                                env=env, cwd=str(self.te.home), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        try:
            _, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()  # a blocking open fails here instead of hanging the suite
            proc.communicate()
            self.fail("log blocked on the named pipe")
        self.assertEqual(proc.returncode, 0, err)

    def test_broken_store_is_silent(self) -> None:
        repo, _ = self.repo("a")
        broken = self.te.home / "store-is-a-file"
        broken.write_text("x", encoding="utf-8")
        env = dict(self.te.env, CLAUDALYST_HOME=str(broken))
        payload = self.payload(repo, "s1", self.transcript("s1", 3))
        for event in EVENTS:
            self.assertEqual(self.run_main(event, payload, env), (0, ""))
        self.assertEqual(self.spawned, [])

    def test_hooks_never_import_the_runner(self) -> None:
        repo, _ = self.repo("a")
        self.add_rule("Use the everywhere rule.")
        script = (
            "import io, os, sys\n"
            "from claudalyst import hook\n"
            "hook.spawn_detached = lambda *a, **k: 1\n"
            "banned = ('claudalyst.runner', 'claudalyst.pipeline', 'claudalyst.worker',\n"
            "          'claudalyst.upkeep')\n"
            "for event in ('session-start', 'pre-compact', 'session-end'):\n"
            "    hook.main(event, io.StringIO(sys.argv[1]), io.StringIO(), os.environ)\n"
            "    found = [m for m in banned if m in sys.modules]\n"
            "    if found:\n"
            "        print(event, found)\n"
            "        sys.exit(1)\n")
        payload = self.payload(repo, "s1", self.transcript("s1", 3))
        env = {"HOME": str(self.te.home), "USERPROFILE": str(self.te.home),
               "CLAUDALYST_HOME": str(self.te.paths.root), "PYTHONPATH": str(ROOT),
               "PATH": self.te.env["PATH"]}
        done = subprocess.run([sys.executable, "-c", script, json.dumps(payload)], env=env,
                              cwd=str(self.te.home), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(len(self.pending()), 1)


if __name__ == "__main__":
    unittest.main()
