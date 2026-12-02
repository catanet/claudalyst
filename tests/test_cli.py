import errno
import io
import json
import re
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, TextIO, Tuple, cast
from unittest import mock

from claudalyst import cli, db, items, paths, review
from claudalyst.skillfile import UNCONFIRMED_LINE
from tests.helpers import ROOT, stub_env, temp_env

BODY = ("## When to use\nWhen a package is ready to be published.\n\n"
        "## Steps\n1. Build from a clean checkout, because stale output hides errors.\n"
        "2. Publish with the release tag, because the tag names the files.\n\n"
        "## Pitfalls\nNever publish from a dirty tree, because the files then differ from the tag.\n\n"
        "## Verification\nInstall the published package in an empty folder and import it.")
RULE = "Run the formatter before every commit."
SECRET = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
GONE = "r-000000000000"


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def run_cli(self, *argv: str) -> Tuple[int, str]:
        out = io.StringIO()
        rc = cli.main(list(argv), self.env.env, out)
        return rc, out.getvalue()

    def rule(self, **kw: Any) -> items.Item:
        base = dict(id=items.new_id("rule"), kind="rule", status="unconfirmed", user_scope=False,
                    repos=["repo-a"], requirements=[], origin_repo="repo-a", text=RULE,
                    why="the CI rejects unformatted code")  # type: Dict[str, Any]
        base.update(kw)
        item = items.Item(**base)
        items.put(self.conn, item)
        return item

    def skill(self, **kw: Any) -> items.Item:
        base = dict(id=items.new_id("skill"), kind="skill", status="unconfirmed", user_scope=False,
                    repos=["repo-a"], requirements=[], origin_repo="repo-a", name="release-a-package",
                    description="Use when publishing a package", body=BODY,
                    files={})  # type: Dict[str, Any]
        base.update(kw)
        item = items.Item(**base)
        items.put(self.conn, item)
        return item

    def stored(self, item_id: str) -> items.Item:
        item = items.get(self.conn, item_id)
        assert item is not None
        return item

    def write(self, name: str, content: Any) -> str:
        path = self.env.home / name
        path.write_text(content if isinstance(content, str) else json.dumps(content),
                        encoding="utf-8")
        return str(path)

    def assertRefusal(self, result: Tuple[int, str], rc: int, code: Optional[str] = None) -> None:
        self.assertEqual(result[0], rc)
        lines = result[1].splitlines()
        self.assertEqual(len(lines), 1, result[1])
        self.assertTrue(lines[0].startswith("claudalyst: "))
        if code is not None:
            self.assertEqual(lines[0], "claudalyst: " + code)

    def assertBadUsage(self, result: Tuple[int, str], command: str) -> None:
        rc, output = result
        self.assertEqual(rc, 2)
        self.assertRegex(output, r"(?m)^\s*claudalyst %s\b" % command)


class ExitCodeTest(CliCase):
    def test_bad_arguments_show_the_commands_own_synopsis(self):
        item = self.rule()
        for argv in (["review", "extra"], ["confirm"], ["confirm", "--all", item.id],
                     ["remove"], ["remove", item.id, "--bogus"], ["remove", item.id, "--repo"],
                     ["remove", item.id, "--repo", "a/b"], ["remove", item.id, "--repo", ".."],
                     ["edit"], ["edit", item.id, item.id], ["save", item.id], ["save", "--file", "x"],
                     ["worker"], ["worker", "--account"], ["worker", "--account", "k", "x"]):
            with self.subTest(argv=argv):
                self.assertBadUsage(self.run_cli(*argv), argv[0])

    def test_help_lists_each_command_on_its_own_line(self):
        commands = cli.COMMANDS | {c for c in cli._LIFECYCLE if not c.startswith("-")}
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                rc, output = self.run_cli(flag)
                self.assertEqual(rc, 0)
                rows = {line.split()[0] for line in output.splitlines() if line.strip()}
                self.assertFalse(commands - rows, commands - rows)

    def test_command_help_has_no_store_or_plugin_side_effects(self):
        env, log = stub_env(self.env.env, "ok")
        store = self.env.home / "unused-store"
        env["CLAUDALYST_HOME"] = str(store)
        for command, options in (("update", ()), ("purge", ("--yes",)),
                                 ("confirm", ("--all", "--receipt"))):
            for argv in (["help", command], [command, "-h"], [command, "--help"]):
                with self.subTest(argv=argv):
                    out = io.StringIO()
                    self.assertEqual(cli.main(argv, env, out), 0)
                    self.assertIn("claudalyst " + command, out.getvalue())
                    for option in options:
                        self.assertRegex(out.getvalue(), r"(?m)^\s*%s\b" % option)
                    self.assertFalse(store.exists())
                    self.assertFalse(log.exists())

    def test_usage_errors_do_not_echo_arbitrary_input_or_list_unrelated_commands(self):
        private = "--" + SECRET + "\nextra line"
        rc, unknown = self.run_cli(private)
        self.assertEqual(rc, 2)
        self.assertIn("help", unknown)
        self.assertNotIn(SECRET, unknown)
        rc, known = self.run_cli("update", private)
        self.assertBadUsage((rc, known), "update")
        self.assertNotIn(SECRET, known)
        self.assertNotIn("worker --account", known)

    def test_review_is_0(self):
        self.assertEqual(self.run_cli("review")[0], 0)

    def test_ids_with_path_characters_are_refused_before_any_lookup(self):
        item = self.rule()
        for bad in ("../x", "r-../../etc", item.id + "/", item.id + "\n", "r-ABCDEF123456", "/etc/passwd"):
            for command in ("confirm", "remove", "forget", "restore", "edit"):
                with self.subTest(command=command, bad=bad):
                    with mock.patch.object(items, "get", side_effect=AssertionError("looked up")):
                        self.assertBadUsage(self.run_cli(command, bad), command)
        self.assertEqual(self.stored(item.id).status, "unconfirmed")

    def test_an_unknown_id_is_1_and_changes_nothing(self):
        item = self.rule()
        for argv in (["confirm", GONE], ["confirm", item.id, GONE], ["remove", item.id, GONE],
                     ["restore", GONE], ["edit", GONE], ["save", GONE, "--file", self.write("f.json", {})]):
            with self.subTest(argv=argv):
                self.assertRefusal(self.run_cli(*argv), 1, "unknown-id")
        self.assertEqual(self.stored(item.id).status, "unconfirmed")

    def test_missing_claude_has_terminal_guidance_and_a_pipe_reason_code(self):
        class Terminal(io.StringIO):
            def isatty(self):
                return True

        env = dict(self.env.env, PATH=str(self.env.home / "empty-path"))
        terminal = Terminal()
        self.assertEqual(cli.main(["update"], env, terminal, Terminal()), 1)
        self.assertIn("no-claude", terminal.getvalue())
        self.assertIn("Claude Code", terminal.getvalue())
        self.assertIn("PATH", terminal.getvalue())

        pipe = io.StringIO()
        self.assertRefusal((cli.main(["update"], env, pipe), pipe.getvalue()), 1, "no-claude")

    def test_an_unexpected_failure_prints_a_fixed_line_only(self):
        with mock.patch.object(review, "page", side_effect=RuntimeError("detail-xyz")):
            result = self.run_cli("review")
        self.assertRefusal(result, 1, "error")
        self.assertNotIn("detail-xyz", result[1])

    def test_a_store_that_cannot_open_is_1(self):
        broken = self.env.home / "a-file"
        broken.write_text("x", encoding="utf-8")
        env = dict(self.env.env, CLAUDALYST_HOME=str(broken))
        out = io.StringIO()
        self.assertEqual(cli.main(["review"], env, out), 1)
        self.assertEqual(len(out.getvalue().splitlines()), 1)


class WorkerTest(CliCase):
    def test_worker_runs_for_its_account(self):
        with mock.patch("claudalyst.worker.run_worker", return_value=0) as run:
            self.assertEqual(self.run_cli("worker", "--account", "default")[0], 0)
        args = run.call_args[0]
        self.assertEqual((args[0].root, args[2]), (self.env.paths.root, "default"))
        self.assertEqual(args[1]["CLAUDALYST_HOME"], str(self.env.paths.root))

    def test_a_disabled_install_does_nothing(self):
        env = dict(self.env.env, CLAUDALYST_DISABLE="1")
        with mock.patch("claudalyst.worker.run_worker") as run:
            self.assertEqual(cli.main(["worker", "--account", "default"], env, io.StringIO()), 0)
        run.assert_not_called()


class _BrokenOutput:
    """An output stream that cannot be written to."""

    def write(self, text: str) -> int:
        raise BrokenPipeError()

    def flush(self) -> None:
        raise BrokenPipeError()


def listing(out: str) -> List[str]:
    """The lines of a review without the receipt line it ends with."""
    return out.splitlines()[:-1]


class ReviewTest(CliCase):
    def pending(self) -> List[str]:
        return [r["item_id"] for r in db.review_pending(self.conn)]

    def test_review_prints_then_marks_what_it_printed(self):
        item = self.rule()
        rc, out = self.run_cli("review")
        self.assertEqual(rc, 0)
        self.assertIn(item.id, out)
        self.assertEqual(self.pending(), [])
        self.assertNotIn(item.id, self.run_cli("review")[1])

    def test_a_failed_write_marks_nothing_and_lists_nothing(self):
        item = self.rule()
        out = _BrokenOutput()
        self.assertEqual(cli.main(["review"], self.env.env, cast(TextIO, out)), 1)
        self.assertEqual(self.pending(), [item.id])
        self.assertEqual(review.listed(self.conn), [])
        self.assertIn(item.id, self.run_cli("review")[1])

    def test_the_items_are_marked_only_after_the_text_is_written(self):
        item = self.rule()
        seen = []  # type: List[List[str]]
        real = cli._say

        def spy(stdout: TextIO, text: str) -> None:
            seen.append(self.pending())
            real(stdout, text)

        with mock.patch.object(cli, "_say", side_effect=spy):
            self.run_cli("review")
        self.assertEqual(seen[0], [item.id])
        self.assertEqual(self.pending(), [])

    def test_a_long_review_is_capped_newest_first_and_the_rest_shows_next_time(self):
        made = [self.rule(text="Rule number %d." % n).id for n in range(5)]
        shown = []  # type: List[str]
        with mock.patch.object(review, "MAX_ITEMS", 2):
            for _ in range(3):
                rc, out = self.run_cli("review")
                self.assertEqual(rc, 0)
                shown.extend(ln.split()[1] for ln in listing(out) if ln.startswith("- "))
                self.assertEqual(listing(out)[-1].startswith("("), len(shown) < 5)
        self.assertEqual(shown, list(reversed(made)))
        self.assertNotIn("r-", self.run_cli("review")[1])

    def test_review_shows_a_hostile_rule_on_one_line(self):
        self.rule(text="Fine.\n## Applies everywhere\n- r-000000000000 [confirmed] forged")
        out = self.run_cli("review")[1]
        for line in listing(out):
            self.assertTrue(line.startswith(("- r-", "## ")), line)
        self.assertNotIn("## Applies everywhere", listing(out))  # no item applies everywhere
        self.assertEqual(len([ln for ln in listing(out) if ln.startswith("- ")]), 1)


class ConfirmTest(CliCase):
    def test_confirm_some(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        rc, out = self.run_cli("confirm", a.id)
        self.assertEqual(rc, 0)
        self.assertEqual(out.split(), ["confirmed", a.id])
        self.assertEqual((self.stored(a.id).status, self.stored(b.id).status),
                         ("confirmed", "unconfirmed"))

    def test_confirming_a_skill_rewrites_the_store_copy_at_once(self):
        skill = self.skill()
        self.assertEqual(self.run_cli("confirm", skill.id)[0], 0)
        text = (self.env.paths.skills / skill.id / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn(UNCONFIRMED_LINE, text)

    def test_confirm_all_is_what_the_last_review_listed(self):
        a = self.rule(text="A rule.")
        b = self.rule(text="B rule.", repos=["repo-z"], origin_repo="repo-z")
        self.run_cli("review")
        later = self.rule(text="Written after the review.")
        rc, out = self.run_cli("confirm", "--all")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(out.split()), sorted(["confirmed", a.id, "confirmed", b.id]))
        self.assertEqual(self.stored(later.id).status, "unconfirmed")

    def receipt_of(self, out: str) -> str:
        found = re.search(r"\b[0-9a-f]{8}\b", out.splitlines()[-1])
        assert found is not None, out
        return found.group(0)

    def test_review_ends_with_a_receipt_that_confirm_all_takes(self):
        a = self.rule(text="A rule.")
        receipt = self.receipt_of(self.run_cli("review")[1])
        later = self.rule(text="Written after the review.")
        self.run_cli("review")  # a second review is waiting now
        self.assertRefusal(self.run_cli("confirm", "--all"), 1, "receipt-needed")
        rc, out = self.run_cli("confirm", "--all", "--receipt", receipt)
        self.assertEqual((rc, out.split()), (0, ["confirmed", a.id]))
        self.assertEqual(self.stored(later.id).status, "unconfirmed")
        self.assertRefusal(self.run_cli("confirm", "--all", "--receipt", receipt), 1,
                           "unknown-receipt")

    def test_a_malformed_receipt_is_a_usage_error(self):
        for argv in (["--receipt", "../x"], ["--receipt"], ["a-id", "--receipt", "ab12cd34"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli("confirm", *argv)[0], 2)

    def test_confirm_all_skips_an_item_rewritten_after_the_review(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        self.run_cli("review")
        a.text = "A rule, rewritten."
        a.revision = self.stored(a.id).revision
        items.put(self.conn, a)
        rc, out = self.run_cli("confirm", "--all")
        self.assertEqual((rc, out.splitlines()),
                         (0, ["confirmed " + b.id, "skipped %s changed" % a.id]))
        self.assertEqual(self.stored(a.id).status, "unconfirmed")

    def test_a_confirm_is_not_news_at_the_next_review_whatever_else_is_waiting(self):
        a = self.rule()
        self.run_cli("review")
        other = self.rule(text="Written after the review.")
        self.run_cli("confirm", a.id)
        out = self.run_cli("review")[1]
        self.assertIn(other.id, out)
        self.assertNotIn(a.id, out)

    def test_ids_changed_before_a_store_error_are_still_reported(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        real = items.set_status
        for error, code in ((sqlite3.OperationalError("database is locked"), "store-busy"),
                            (OSError("disk"), "io-error")):

            def b_fails(conn: Any, item_id: str, status: str) -> None:
                if item_id == b.id:
                    raise error
                real(conn, item_id, status)

            with self.subTest(code=code):
                with mock.patch.object(items, "set_status", side_effect=b_fails):
                    rc, out = self.run_cli("confirm", a.id, b.id)
                self.assertEqual((rc, out.splitlines()), (1, ["confirmed " + a.id, "claudalyst: " + code]))
                items.set_status(self.conn, a.id, "unconfirmed")

    def test_a_removed_item_is_refused(self):
        item = self.rule()
        items.tombstone(self.conn, item, None)
        self.assertRefusal(self.run_cli("confirm", item.id), 1, "not-live")

    def interfere_once(self, action: Any) -> Any:
        real = db.transaction
        state = {"done": False}

        @contextmanager
        def wrapper(conn: Any) -> Iterator[Any]:
            if not state["done"]:
                state["done"] = True
                action()
            with real(conn) as inner:
                yield inner

        return mock.patch.object(db, "transaction", wrapper)

    def test_an_item_archived_or_rewritten_in_the_window_is_skipped_with_its_id(self):
        a = self.rule(text="A rule.")
        self.run_cli("review")
        with self.interfere_once(lambda: items.set_status(self.conn, a.id, "archived")):
            rc, out = self.run_cli("confirm", "--all")
        self.assertEqual((rc, out.split()), (0, ["skipped", a.id, "not-unconfirmed"]))
        self.assertEqual(self.stored(a.id).status, "archived")
        b = self.rule(text="B rule.")
        self.run_cli("review")

        def rewrite() -> None:
            patched = self.stored(b.id)
            patched.text = "Patched by a worker."
            items.put(self.conn, patched)

        with self.interfere_once(rewrite):
            rc, out = self.run_cli("confirm", "--all")
        self.assertEqual(rc, 0)
        self.assertIn("skipped %s changed" % b.id, out.splitlines())
        self.assertEqual(self.stored(b.id).status, "unconfirmed")

    def test_a_named_item_that_could_not_be_confirmed_is_a_refusal(self):
        a = self.rule()
        with self.interfere_once(lambda: items.set_status(self.conn, a.id, "archived")):
            rc, out = self.run_cli("confirm", a.id)
        self.assertEqual((rc, out.split()), (1, ["skipped", a.id, "not-unconfirmed"]))

    def test_a_confirm_after_a_worker_patch_lists_the_item_again(self):
        a = self.rule()
        self.run_cli("review")
        patched = self.stored(a.id)
        patched.text = "Patched by a worker."
        items.put(self.conn, patched)
        self.run_cli("confirm", a.id)
        self.assertIn(a.id, self.run_cli("review")[1])

    def test_ids_changed_before_a_failure_are_still_reported(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        real = items.set_status

        def b_fails(conn: Any, item_id: str, status: str) -> None:
            if item_id == b.id:
                raise items.Conflict("changed")
            real(conn, item_id, status)

        with mock.patch.object(items, "set_status", side_effect=b_fails):
            rc, out = self.run_cli("confirm", a.id, b.id)
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), ["confirmed " + a.id, "claudalyst: conflict"])

    def test_a_retry_reports_each_id_once(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        real = items.set_status
        calls = []  # type: List[str]

        def b_fails_once(conn: Any, item_id: str, status: str) -> None:
            calls.append(item_id)
            if item_id == b.id and calls.count(b.id) == 1:
                raise items.Conflict("changed")
            real(conn, item_id, status)

        with mock.patch.object(items, "set_status", side_effect=b_fails_once):
            rc, out = self.run_cli("confirm", a.id, b.id)
        self.assertEqual((rc, sorted(out.splitlines())),
                         (0, sorted(["confirmed " + a.id, "confirmed " + b.id])))


class RestoreCapTest(CliCase):
    def test_restore_honors_the_configured_skill_cap(self):
        self.env.paths.config.write_text(json.dumps({"max_skills_per_repo": 1}),
                                         encoding="utf-8")
        live = self.skill(name="live-one", created_by_claudalyst=True, status="confirmed")
        gone = self.skill(name="gone-one", created_by_claudalyst=True, status="confirmed")
        self.assertEqual(self.run_cli("remove", gone.id)[0], 0)
        self.assertRefusal(self.run_cli("restore", gone.id), 1, "skill-cap")
        self.assertEqual(self.run_cli("remove", live.id)[0], 0)
        self.assertEqual(self.run_cli("restore", gone.id)[0], 0)


class RemoveRestoreTest(CliCase):
    def test_remove_then_restore(self):
        item = self.rule()
        self.assertEqual(self.run_cli("remove", item.id)[0], 0)
        self.assertEqual(self.stored(item.id).status, "removed")
        self.assertEqual(self.run_cli("restore", item.id)[0], 0)
        self.assertEqual(self.stored(item.id).status, "unconfirmed")

    def merge(self, keep: items.Item, absorbed: List[items.Item]) -> None:
        """Merge the items into `keep` through the merge job."""
        from claudalyst.config import Config
        from claudalyst.jobs import Job
        from claudalyst.pipeline import Deps
        from claudalyst import upkeep
        from tests.helpers import ScriptedRunner
        answer = {"merges": [{"keep": keep.id, "absorb": [i.id for i in absorbed], "old": None,
                              "new": None, "about": "repo"}]}
        job = Job(id="m", kind="merge", account="default", cwd="", repo_id="", env_tag="",
                  payload={"key": "group:x", "ids": [keep.id] + [i.id for i in absorbed],
                           "revisions": {i.id: self.stored(i.id).revision
                                         for i in [keep] + absorbed}})
        upkeep.process_merge(job, Deps(paths=self.env.paths, conn=self.conn, cfg=Config(),
                                       runner=ScriptedRunner([answer]), clock=lambda: 1.0,
                                       home=str(self.env.home)))
        self.assertEqual(self.stored(absorbed[0].id).status, "archived")

    def merged(self):
        """A kept rule with two absorbed rules, merged through the merge job."""
        keep = self.rule()
        one = self.rule(text="Run the formatter before each commit.")
        two = self.rule(text="Run the formatter prior to each commit.")
        self.merge(keep, [one, two])
        return keep, one, two

    def test_a_merge_of_two_skills_of_one_name_is_undone(self):
        keep = self.skill(name="build-check")
        other = self.skill(name="build-check", repos=["repo-b"], origin_repo="repo-b")
        self.merge(keep, [other])
        self.assertEqual(self.run_cli("restore", other.id), (0, "restored %s\n" % other.id))
        self.assertEqual(self.stored(other.id).status, "unconfirmed")
        self.assertEqual(self.stored(keep.id).repos, ["repo-a"])

    def test_a_refused_undo_changes_no_id_listed_before_it(self):
        plain = self.rule(text="A rule.")
        items.tombstone(self.conn, plain, None)
        keep = self.skill(name="build-one")
        two = self.skill(name="build-two", repos=["repo-b"], origin_repo="repo-b")
        three = self.skill(name="build-three", repos=["repo-c"], origin_repo="repo-c")
        self.merge(keep, [two, three])
        self.skill(name="build-three", repos=["repo-c"], origin_repo="repo-c")
        self.assertRefusal(self.run_cli("restore", plain.id, two.id), 1, "name-taken")
        self.assertEqual([self.stored(i.id).status for i in (plain, two, three)],
                         ["removed", "archived", "archived"])

    def test_ids_checked_together_see_what_the_earlier_ones_bring_back(self):
        self.env.paths.config.write_text(json.dumps({"max_skills_per_repo": 1}),
                                         encoding="utf-8")
        one = self.skill(name="build-one", created_by_claudalyst=True)
        two = self.skill(name="build-two", created_by_claudalyst=True)
        items.tombstone(self.conn, one, None)
        items.tombstone(self.conn, two, None)
        self.assertRefusal(self.run_cli("restore", one.id, two.id), 1, "skill-cap")
        self.assertEqual([self.stored(i.id).status for i in (one, two)], ["removed", "removed"])

    def test_restoring_two_items_of_one_merge_prints_both_and_succeeds(self):
        _keep, one, two = self.merged()
        rc, out = self.run_cli("restore", one.id, two.id)
        self.assertEqual((rc, sorted(out.splitlines())),
                         (0, sorted(["restored " + one.id, "restored " + two.id])))
        self.assertEqual(self.stored(two.id).status, "unconfirmed")

    def test_restoring_after_an_edit_says_the_merge_was_left_in_place(self):
        keep, one, two = self.merged()
        edited = self.stored(keep.id)
        edited.text = "Run the formatter before every commit and push."
        items.put(self.conn, edited)
        rc, out = self.run_cli("restore", one.id)
        self.assertEqual((rc, out.splitlines()),
                         (0, ["restored " + one.id, "merge left in place " + keep.id]))
        self.assertEqual(self.stored(two.id).status, "archived")

    def test_forget_is_remove(self):
        item = self.rule()
        self.assertEqual(self.run_cli("forget", item.id)[0], 0)
        self.assertEqual(self.stored(item.id).status, "removed")

    def test_a_repository_only_removal(self):
        item = self.rule(repos=["repo-a", "repo-b"])
        self.assertEqual(self.run_cli("remove", item.id, "--repo", "repo-a")[0], 0)
        self.assertEqual(self.stored(item.id).status, "unconfirmed")
        self.assertNotIn(item.id, {i.id for i in items.in_scope(self.conn, "repo-a")})
        self.assertIn(item.id, {i.id for i in items.in_scope(self.conn, "repo-b")})
        self.assertRefusal(self.run_cli("restore", item.id), 1, "not-removed")
        self.assertEqual(self.run_cli("restore", item.id, "--repo", "repo-a")[0], 0)
        self.assertIn(item.id, {i.id for i in items.in_scope(self.conn, "repo-a")})

    def test_a_repository_removal_needs_the_item_in_that_repository(self):
        item = self.rule()
        self.assertRefusal(self.run_cli("remove", item.id, "--repo", "repo-z"), 1, "not-in-scope")
        self.assertEqual(self.stored(item.id).repos, ["repo-a"])

    def test_ids_removed_before_a_failure_are_reported_first(self):
        a, b = self.rule(text="A rule."), self.rule(text="B rule.")
        real = review.remove

        def b_refused(conn: Any, paths: Any, item_id: str, repo_id: Optional[str]) -> None:
            if item_id == b.id:
                raise review.Refused("unknown-id")
            real(conn, paths, item_id, repo_id)

        with mock.patch.object(review, "remove", side_effect=b_refused):
            rc, out = self.run_cli("remove", a.id, b.id)
        self.assertEqual((rc, out.splitlines()), (1, ["removed " + a.id, "claudalyst: unknown-id"]))
        self.assertEqual(self.stored(a.id).status, "removed")

    def test_nothing_is_changed_when_one_id_is_refused(self):
        a = self.rule(text="A rule.")
        b = self.rule(text="B rule.")
        items.tombstone(self.conn, b, None)
        self.assertRefusal(self.run_cli("restore", a.id, b.id), 1, "not-removed")
        self.assertEqual(self.stored(b.id).status, "removed")


class ProposalTest(CliCase):
    def held(self, item: items.Item, proposal_id: str = "p-0123456789ab", checkout: str = "c",
             root: Optional[str] = None, words: str = "fresh clone",
             created: float = 0.0) -> db.Proposal:
        """A held edit of the skill, as a sync under `edits_confirm` `propose` stores it."""
        proposal = db.Proposal(
            id=proposal_id, item_id=item.id, repo_id="repo-a", checkout=checkout, root=root,
            folder="learned-" + item.name, version=item.version, description=item.description,
            body=item.body.replace("clean checkout", words), files={}, hashes={},
            confirms=False, created=created)
        db.proposal_put(self.conn, proposal)
        return proposal

    def line_of(self, out: str, proposal_id: str) -> str:
        [line] = [x for x in out.splitlines() if proposal_id in x]
        return line

    def test_review_names_each_proposal_checkout_and_proposal_prints_the_change(self):
        item = self.skill(created_by_claudalyst=True)
        main = self.held(item, "p-00000000000a", "c1", str(self.env.home / "main-copy"),
                         "fresh clone", 1.0)
        other = self.held(item, "p-00000000000b", "c2", str(self.env.home / "side-copy"),
                          "second clone", 2.0)
        out = self.run_cli("review")[1]
        self.assertIn("main-copy", self.line_of(out, main.id))
        self.assertIn("side-copy", self.line_of(out, other.id))
        rc, shown = self.run_cli("proposal", other.id)
        self.assertEqual(rc, 0)
        self.assertIn("second clone", shown)
        self.assertIn("clean checkout", shown)  # the stored text it replaces
        self.assertNotIn("fresh clone", shown)
        self.assertEqual(db.proposals(self.conn)[0].id, other.id)  # reading changes nothing
        self.assertRefusal(self.run_cli("proposal", "p-000000000000"), 1, "unknown-id")
        for argv in (["proposal"], ["proposal", item.id], ["proposal", main.id, other.id]):
            self.assertBadUsage(self.run_cli(*argv), argv[0])

    def test_review_pages_through_older_proposals(self):
        item = self.skill(created_by_claudalyst=True)
        held = [self.held(item, "p-%012x" % n, "c%d" % n, None, "clone %d" % n, float(n))
                for n in range(review.MAX_PROPOSALS + 1)]
        oldest = held[0].id
        first = self.run_cli("review")[1]
        self.assertNotIn(oldest, first)
        self.assertIn(held[-1].id, first)
        rc, second = self.run_cli("review", "--page", "2")
        self.assertEqual(rc, 0)
        self.assertIn(oldest, second)
        self.assertNotIn(held[-1].id, second)
        for bad in ("0", "x", "-1"):
            self.assertBadUsage(self.run_cli("review", "--page", bad), "review")

    def test_review_lists_a_proposal_and_accept_imports_it(self):
        item = self.skill(created_by_claudalyst=True)
        proposal = self.held(item)
        rc, out = self.run_cli("review")
        self.assertEqual(rc, 0)
        self.assertIn(proposal.id, out)
        self.assertEqual(self.run_cli("accept", proposal.id),
                         (0, "accepted %s %s\n" % (proposal.id, item.id)))
        after = self.stored(item.id)
        self.assertEqual((after.status, "fresh clone" in after.body), ("confirmed", True))
        self.assertEqual(db.proposals(self.conn), [])

    def test_reject_drops_it_and_changes_no_item(self):
        item = self.skill(created_by_claudalyst=True)
        proposal = self.held(item)
        self.assertEqual(self.run_cli("reject", proposal.id), (0, "rejected %s\n" % proposal.id))
        self.assertEqual((db.proposals(self.conn), self.stored(item.id).body), ([], item.body))

    def test_an_unknown_or_malformed_proposal_id(self):
        for command in ("accept", "reject"):
            with self.subTest(command=command):
                self.assertRefusal(self.run_cli(command, "p-000000000000"), 1, "unknown-id")
                for argv in ([command], [command, "s-000000000000"], [command, "p-../x"]):
                    self.assertBadUsage(self.run_cli(*argv), command)


class EditTest(CliCase):
    def test_edit_prints_only_the_fields_as_json(self):
        item = self.rule()
        rc, out = self.run_cli("edit", item.id)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {"title": item.title, "description": item.description,
                                           "text": RULE, "why": item.why,
                                           "revision": item.revision})
        s = self.skill(files={"a.md": "x"})
        fields = json.loads(self.run_cli("edit", s.id)[1])
        self.assertEqual(set(fields), {"name", "title", "description", "body", "files", "revision"})
        self.assertEqual(fields["files"], ["a.md"])

    def test_a_removed_item_is_not_editable(self):
        item = self.rule()
        items.tombstone(self.conn, item, None)
        self.assertRefusal(self.run_cli("edit", item.id), 1, "not-live")


class SaveTest(CliCase):
    def save(self, item: items.Item, content: Any) -> Tuple[int, str]:
        """Save a file as `edit` then a person's changes would make it: with the revision read."""
        if isinstance(content, dict):
            content = dict(content)
            content.setdefault("revision", self.stored(item.id).revision)
        return self.run_cli("save", item.id, "--file", self.write("fields.json", content))

    def test_a_save_after_a_worker_patch_is_refused_as_stale(self):
        item = self.rule()
        fields = json.loads(self.run_cli("edit", item.id)[1])
        patched = self.stored(item.id)
        patched.text = "Patched by a worker."
        items.put(self.conn, patched)
        fields["text"] = "My own text."
        self.assertRefusal(self.save(item, fields), 1, "stale")
        self.assertEqual(self.stored(item.id).text, "Patched by a worker.")
        fresh = json.loads(self.run_cli("edit", item.id)[1])
        fresh["text"] = "My own text."
        self.assertEqual(self.save(item, fresh)[0], 0)

    def test_a_file_without_a_revision_is_refused(self):
        item = self.rule()
        path = self.write("norev.json", {"text": "Fine text.", "why": "w"})
        self.assertRefusal(self.run_cli("save", item.id, "--file", path), 1, "bad-fields")

    def unchanged(self, item: items.Item) -> None:
        stored = self.stored(item.id)
        self.assertEqual((stored.text, stored.version, stored.status, stored.confirmations),
                         (item.text, 1, "unconfirmed", 0))

    def test_a_valid_save_confirms(self):
        item = self.rule()
        result = self.save(item, {"text": "Run the linter before every commit.", "why": "CI"})
        self.assertEqual(result[0], 0)
        stored = self.stored(item.id)
        self.assertEqual((stored.text, stored.status, stored.version, stored.confirmations),
                         ("Run the linter before every commit.", "confirmed", 2, 1))

    def test_a_valid_skill_save(self):
        s = self.skill()
        fields = json.loads(self.run_cli("edit", s.id)[1])
        fields["description"] = "Use when publishing a library"
        self.assertEqual(self.save(s, fields)[0], 0)
        stored = self.stored(s.id)
        self.assertEqual((stored.description, stored.status), ("Use when publishing a library",
                                                                "confirmed"))

    def test_a_committed_save_succeeds_when_its_store_copy_fails(self):
        s = self.skill()
        fields = json.loads(self.run_cli("edit", s.id)[1])
        fields["description"] = "Use when publishing a library"
        with mock.patch.object(items, "do_files", side_effect=OSError(errno.ENOSPC, "full")):
            rc, out = self.save(s, fields)
        lines = out.splitlines()
        self.assertEqual((rc, lines[0]), (0, "saved " + s.id))
        self.assertIn("pending", lines[1])  # a notice that the file repair is pending
        self.assertIn(s.id, lines[1])
        self.assertEqual(self.stored(s.id).version, 2)
        queued = [tuple(r) for r in self.conn.execute("SELECT item_id, kind FROM file_work")]
        self.assertIn((s.id, "mirror"), queued)

    def test_refusals_print_the_code_and_never_the_content(self):
        item = self.rule()
        long_text = " ".join(["word%d" % n for n in range(30)])
        for content, code in (({"text": long_text, "why": "w"}, "too-long"),
                              ({"text": "Use " + SECRET + " now.", "why": "w"}, "secret"),
                              ({"text": "Fine text.", "why": "see " + SECRET}, "secret"),
                              ({"text": "Fine text."}, "bad-fields"),
                              (["not", "an", "object"], "file-bad-fields"),
                              ("{ not json " + SECRET, "file-not-json")):
            with self.subTest(code=code):
                result = self.save(item, content)
                self.assertRefusal(result, 1, code)
                self.assertNotIn(SECRET, result[1])
                self.assertNotIn("word1", result[1])
        self.unchanged(item)

    def test_an_item_in_no_repository_is_refused_as_out_of_scope(self):
        item = self.rule(repos=[])
        self.assertRefusal(self.save(item, {"text": "Fine text.", "why": "w"}), 1, "not-in-scope")
        self.unchanged(item)

    def test_a_save_after_a_review_is_not_news_at_the_next_one(self):
        item = self.rule()
        self.run_cli("review")
        self.save(item, {"text": "Fine text.", "why": "w"})
        self.assertNotIn(item.id, self.run_cli("review")[1])

    def test_a_file_over_the_cap_is_refused(self):
        item = self.rule()
        big = {"text": "Fine text.", "why": "x" * (cli.FILE_MAX_BYTES + 1)}
        self.assertRefusal(self.save(item, big), 1, "file-too-large")
        self.unchanged(item)

    def test_a_file_exactly_at_the_cap_is_read(self):
        item = self.rule()
        head = '{"revision": %d, "text": "Fine text.", "why": "' % self.stored(item.id).revision
        pad = cli.FILE_MAX_BYTES - len(head) - len('"}')
        path = self.write("edge.json", head + "x" * pad + '"}')
        rc, out = self.run_cli("save", item.id, "--file", path)
        self.assertEqual((rc, out.strip()), (1, "claudalyst: too-long"))

    def test_a_symlink_is_refused(self):
        item = self.rule()
        target = self.write("real.json", {"text": "Fine text.", "why": "w"})
        link = self.env.home / "link.json"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("no symbolic links")
        self.assertRefusal(self.run_cli("save", item.id, "--file", str(link)), 1, "file-not-regular")
        self.unchanged(item)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes")
    def test_a_named_pipe_is_refused_without_blocking(self):
        item = self.rule()
        fifo = self.env.home / "pipe.json"
        os.mkfifo(str(fifo))
        env, _ = stub_env(self.env.env, "ok")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "hooks" / "run.py"), "save", item.id, "--file", str(fifo)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(self.env.home))
        try:
            out, _ = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()  # a blocking open fails here instead of hanging the suite
            proc.communicate()
            self.fail("save blocked on the named pipe")
        self.assertRefusal((proc.returncode, out.decode("utf-8")), 1, "file-not-regular")

    def test_a_missing_file_or_folder_is_refused(self):
        item = self.rule()
        self.assertRefusal(self.run_cli("save", item.id, "--file", str(self.env.home / "none")),
                           1, "file-unreadable")
        self.assertRefusal(self.run_cli("save", item.id, "--file", str(self.env.home)),
                           1, "file-not-regular")

    def test_a_conflict_is_retried_once_then_refused(self):
        item = self.rule()
        real = review.save
        calls = []  # type: List[int]

        def flaky(*args: Any, **kw: Any):
            calls.append(1)
            if len(calls) == 1:
                raise items.Conflict("changed")
            return real(*args, **kw)

        with mock.patch.object(review, "save", side_effect=flaky):
            self.assertEqual(self.save(item, {"text": "Fine text.", "why": "w"})[0], 0)
        self.assertEqual(len(calls), 2)
        other = self.rule(text="Another rule.")
        with mock.patch.object(review, "save", side_effect=items.Conflict("changed")) as always:
            self.assertRefusal(self.save(other, {"text": "Fine text two.", "why": "w"}), 1, "conflict")
        self.assertEqual(always.call_count, cli.RETRIES)

    def test_a_concurrent_change_between_reading_and_writing_is_not_overwritten(self):
        item = self.rule()
        real = review.save

        def interleaved(conn, paths, item_id, fields, ctx):
            patched = items.get(conn, item_id)
            assert patched is not None
            patched.text = "Patched by a worker."
            items.put(conn, patched)  # another writer gets in first
            return real(conn, paths, item_id, fields, ctx)

        with mock.patch.object(review, "save", side_effect=interleaved):
            result = self.save(item, {"text": "Fine text.", "why": "w"})
        self.assertRefusal(result, 1, "stale")
        self.assertEqual(self.stored(item.id).text, "Patched by a worker.")


class RoutingTest(CliCase):
    def run_script(self, *argv: str, stdin: str = "") -> subprocess.CompletedProcess:
        env, _ = stub_env(self.env.env, "ok")
        return subprocess.run([sys.executable, str(ROOT / "hooks" / "run.py")] + list(argv),
                              input=stdin.encode("utf-8"), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, cwd=str(self.env.home), timeout=60)

    def test_a_command_without_an_absolute_home_is_refused(self):
        env = dict(self.env.env, HOME="rel", USERPROFILE="rel")
        out = io.StringIO()
        with mock.patch.object(paths, "_account_home", return_value=None):
            for argv in (["status"], ["review"], ["purge", "--yes"]):
                out.seek(0)
                out.truncate()
                self.assertEqual(cli.main(argv, env, out), 1)
                self.assertEqual(out.getvalue(), "claudalyst: home-unknown\n")

    def test_commands_go_to_the_command_line(self):
        item = self.rule()
        done = self.run_script("review")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(item.id, done.stdout.decode("utf-8"))
        self.assertEqual(self.run_script("nonsense").returncode, 2)

    def test_command_help_goes_to_stdout_and_argument_errors_to_stderr(self):
        help_text = self.run_script("update", "--help")
        self.assertEqual(help_text.returncode, 0)
        self.assertIn(b"claudalyst update", help_text.stdout)
        self.assertFalse(help_text.stderr)

        invalid = self.run_script("update", "--unsupported")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn(b"claudalyst update", invalid.stderr)
        self.assertFalse(invalid.stdout)

    def test_hooks_never_import_the_command_line_or_the_runner(self):
        script = (
            "import io, runpy, sys\n"
            "run = runpy.run_path(sys.argv[1])['run']\n"
            "import claudalyst.hook as hook\n"
            "real, reached = hook.main, []\n"
            "def spy(event, *rest):\n"
            "    reached.append(event)\n"
            "    return real(event, *rest)\n"
            "hook.main = spy\n"
            "events = ('session-start', 'pre-compact', 'session-end', 'other', '')\n"
            "for argv in [['hook', e] for e in events] + [['hook']]:\n"
            "    sys.stdin = io.TextIOWrapper(io.BytesIO(b'{}'))\n"
            "    sys.stdout = io.TextIOWrapper(io.BytesIO())\n"
            "    assert run(argv) == 0\n"
            "assert reached == list(events) + [''], reached\n"
            "banned = ('claudalyst.cli', 'claudalyst.review', 'claudalyst.runner',\n"
            "          'claudalyst.pipeline', 'claudalyst.worker', 'claudalyst.sync',\n"
            "          'claudalyst.upkeep')\n"
            "found = [m for m in banned if m in sys.modules]\n"
            "sys.stderr.write(repr(found))\n"
            "sys.exit(1 if found else 0)\n")
        env, _ = stub_env(self.env.env, "ok")
        done = subprocess.run([sys.executable, "-c", script, str(ROOT / "hooks" / "run.py")],
                              input=b"{}", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, cwd=str(self.env.home), timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
