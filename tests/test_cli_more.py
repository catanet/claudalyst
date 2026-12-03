"""More command-line tests: status, the configuration folder, backfill, entry points, store
lifetime, session paths and the learn skill."""

import io
import json
import os
import re
import socket
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from claudalyst import cli, db, deliver, items, lifetime, sync, transcript
from claudalyst.config import CHOICES, Config
from claudalyst.identity import Repo
from claudalyst.skillfile import parse_skill_md
from claudalyst.transcript import complete_size
from tests.cli_support import MoreCase, fresh_session
from tests.fixtures.sessions import SessionBuilder
from tests.helpers import ROOT, fake_repo, patch_shared, temp_env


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


class ConfigDirTest(unittest.TestCase):
    def test_dir_runs_the_command_as_that_folder(self):
        with temp_env() as env:
            (env.home / ".claude-work").mkdir()
            seen = []

            def dispatch(command, args, given, *rest):
                seen.append((command, args, given.get("CLAUDE_CONFIG_DIR")))
                return 0

            with mock.patch.object(cli, "_dispatch", side_effect=dispatch):
                for argv in (["--dir", "claude-work", "queue", "--json"], ["--dir=claude-work", "queue", "--json"]):
                    self.assertEqual(cli.main(argv, env.env, io.StringIO()), 0)
            self.assertEqual(seen, [("queue", ["--json"], str(env.home / ".claude-work"))] * 2)
            out, err = io.StringIO(), io.StringIO()
            for missing in ("claude-b", "~/.claude-work/../.claude-work"):  # a `..` part may cross a link
                self.assertEqual(cli.main(["--dir", missing, "queue"], env.env, out), 1)
            self.assertIn("config-dir-missing", out.getvalue())
            self.assertEqual(cli.main(["--dir"], env.env, io.StringIO(), stderr=err), 2)
            self.assertIn("--dir ", err.getvalue())  # the usage error shows an example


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

        with mock.patch.object(cli.common, "load_config", load):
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
                         ["init"], ["upkeep", "--account", "default"]):
                with self.subTest(argv=argv):
                    self.assertEqual(self.run_cli(*argv), (1, "claudalyst: store-busy\n"))
            # The background worker holds the store itself: it ends quietly, claiming nothing.
            self.assertEqual(self.run_cli("worker", "--account", "default"), (0, ""))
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

        with patch_shared(cli, "checkouts", return_value=[("r1", "/x/1"), ("r2", "/x/2")]), \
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
        # run by the plugin or by hand
        not_offered = {"worker", "upkeep", "init", "purge", "list", "show", "queue", "retry", "run"}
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
