import dataclasses
import errno
import json
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, List
from unittest import mock

from claudalyst import db, deliver, items, safedir, sync
from claudalyst.config import INITIALIZED, Config, load_config
from claudalyst.identity import resolve_repo
from claudalyst.locks import Lock
from tests.helpers import fake_repo, fake_worktree, temp_env
from tests.test_hook import HookCase

CFG = Config()


class DeliverCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.root = fake_repo(self.env.home / "proj", remote="https://example.test/o/proj.git")
        self.repo = resolve_repo(str(self.root))

    def skill(self, name: str) -> items.Item:
        item = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed",
                          user_scope=False, repos=[self.repo.id], requirements=[],
                          origin_repo=self.repo.id, name=name, description="Use when " + name,
                          body="## Steps\n1. Do it.")
        items.put(self.conn, item)
        return item

    def go(self, account: str = "default"):
        return deliver.deliver(self.conn, self.env.paths, self.repo, CFG, self.env.home,
                               account, "os:linux")

    def stored(self) -> List[dict]:
        return deliver.stored_conflicts(self.conn, self.repo.id)

    def plant_unowned_folder(self, name: str) -> Path:
        folder = self.root / ".claude" / "skills" / (CFG.prefix + name)
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("mine, not learned\n", encoding="utf-8")
        return folder


class DeliverTest(DeliverCase):
    def test_conflicts_are_stored_replaced_and_cleared(self):
        self.skill("x")
        self.plant_unowned_folder("x")
        self.assertEqual(self.go().kinds(), [sync.NO_ID])
        self.assertEqual(self.stored(), [{"folder": CFG.prefix + "x", "kind": sync.NO_ID}])
        self.skill("y")
        self.go()
        self.assertEqual(len(self.stored()), 1)  # replaced, not appended to
        (self.root / ".claude" / "skills" / (CFG.prefix + "x") / "SKILL.md").unlink()
        (self.root / ".claude" / "skills" / (CFG.prefix + "x")).rmdir()
        self.go()
        self.assertEqual(self.stored(), [])

    def test_a_busy_repository_is_reported_and_keeps_the_stored_conflicts(self):
        self.skill("x")
        self.plant_unowned_folder("x")
        self.go()
        lock = Lock(sync.lock_path(self.env.paths, self.repo.id), 600.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        self.assertTrue(self.go().busy)
        self.assertEqual(len(self.stored()), 1)

    def test_a_clean_delivery_stores_nothing(self):
        self.skill("x")
        self.assertEqual(self.go().written, [CFG.prefix + "x"])
        self.assertIsNone(self.conn.execute(
            "SELECT value FROM meta WHERE key LIKE ?",
            (deliver.CONFLICTS_PREFIX + "%",)).fetchone())

    def test_the_account_decides_which_skills_folder_is_the_users_own(self):
        self.skill("x")
        account = str(self.root / ".claude")  # this account's configuration folder is the repository's
        report = self.go(account)
        self.assertTrue(report.fallback)
        self.assertFalse((self.root / ".claude" / "skills").exists())

    def test_a_failure_is_logged_as_a_reason_code_only(self):
        with mock.patch.object(deliver, "sync_repo", side_effect=KeyError("secret text")):
            report = deliver.deliver_safely(self.conn, self.env.paths, self.repo, CFG,
                                            self.env.home, "default", "os:linux", "worker")
        self.assertIsNone(report)
        log = (self.env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
        record = json.loads(log.splitlines()[-1])
        self.assertEqual((record["event"], record["reason"]), ("delivery-failed", "KeyError"))
        self.assertNotIn("secret text", log)


class CheckoutConflictsTest(DeliverCase):
    def test_each_checkout_keeps_its_own_conflicts(self):
        self.skill("x")
        tree = resolve_repo(str(fake_worktree(self.root, self.env.home / "tree")))
        self.assertEqual(tree.id, self.repo.id)
        self.plant_unowned_folder("x")
        self.go()
        deliver.deliver(self.conn, self.env.paths, tree, CFG, self.env.home, "default",
                        "os:linux")
        clash = [{"folder": CFG.prefix + "x", "kind": sync.NO_ID}]
        self.assertEqual(deliver.stored_conflicts(self.conn, self.repo.id, self.repo.root), clash)
        self.assertEqual(deliver.stored_conflicts(self.conn, self.repo.id, tree.root), [])
        self.assertEqual(self.stored(), clash)  # every checkout of the repository

    def test_a_delivery_replaces_the_list_older_stores_kept_for_every_checkout(self):
        db.meta_set(self.conn, deliver.conflicts_key(self.repo.id),
                    json.dumps([{"folder": CFG.prefix + "old", "kind": sync.NO_ID}]))
        self.skill("x")
        self.go()
        self.assertIsNone(db.meta_get(self.conn, deliver.conflicts_key(self.repo.id)))
        self.assertEqual(self.stored(), [])


    def test_a_checkout_reads_the_older_shared_list_until_its_own_is_stored(self):
        old = [{"folder": CFG.prefix + "old", "kind": sync.NO_ID}]
        db.meta_set(self.conn, deliver.conflicts_key(self.repo.id), json.dumps(old))
        self.assertEqual(deliver.stored_conflicts(self.conn, self.repo.id, self.repo.root), old)
        db.meta_set(self.conn, deliver.conflicts_key(self.repo.id, self.repo.root), "[]")
        self.assertEqual(deliver.stored_conflicts(self.conn, self.repo.id, self.repo.root), [])


class ChoicesTest(DeliverCase):
    def test_delivery_uses_the_settings_chosen_after_the_caller_loaded_them(self):
        self.env.paths.config.write_text(json.dumps({"shared_edits": "global",
                                                     "edits_confirm": "yes"}),
                                         encoding="utf-8")
        cfg = load_config(self.env.paths.config)
        self.env.paths.config.write_text(json.dumps({"shared_edits": "local",
                                                     "edits_confirm": "propose"}),
                                         encoding="utf-8")
        seen = []  # type: List[Config]
        real = deliver.sync_repo

        def spy(*args: Any, **kw: Any) -> Any:
            seen.append(args[3])
            return real(*args, **kw)

        with mock.patch.object(deliver, "sync_repo", spy):
            deliver.deliver_safely(self.conn, self.env.paths, self.repo, cfg, self.env.home,
                                   "default", "os:linux", "hook")
        self.assertEqual([(c.shared_edits, c.edits_confirm) for c in seen],
                         [("local", "propose")])


class SavedPrefixTest(DeliverCase):
    def test_the_prefix_saved_applies_when_the_caller_fell_back_to_the_defaults(self):
        self.env.paths.config.write_text(json.dumps({"prefix": "my-"}), encoding="utf-8")
        item = self.skill("x")
        skills = self.root / ".claude" / "skills"
        for _ in range(2):  # the second run keeps what the first delivered
            report = deliver.deliver_safely(self.conn, self.env.paths, self.repo, Config(),
                                            self.env.home, "default", "os:linux", "hook")
            self.assertIsNotNone(report)
            self.assertEqual(sorted(p.name for p in skills.iterdir()), ["my-x"])
        self.assertIsNotNone(items.get(self.conn, item.id))
        exclude = Path(self.repo.common_dir or "") / "info" / "exclude"
        text = exclude.read_text(encoding="utf-8")
        self.assertIn("/.claude/skills/my-*/", text)
        self.assertNotIn("learned-", text)


class IndexTest(DeliverCase):
    def test_a_skill_blocked_by_a_conflict_is_indexed_and_a_written_one_is_not(self):
        blocked, written = self.skill("x"), self.skill("y")
        self.plant_unowned_folder("x")
        report = self.go()
        self.assertFalse(report.fallback)
        index = deliver.index_skills(self.conn, self.repo, report)
        self.assertEqual([i.id for i in index or []], [blocked.id])
        self.assertNotIn(written.id, report.undelivered)

    def test_nothing_is_indexed_when_everything_was_written(self):
        self.skill("x")
        self.assertIsNone(deliver.index_skills(self.conn, self.repo, self.go()))

    def test_a_fallback_indexes_every_skill(self):
        self.skill("x")
        report = sync.SyncReport(fallback=True)
        self.assertEqual(len(deliver.index_skills(self.conn, self.repo, report) or []), 1)

    def test_a_busy_lock_indexes_the_skills_without_a_verified_folder_here(self):
        written, replaced = self.skill("x"), self.skill("y")
        self.go()
        skill_md = self.root / ".claude" / "skills" / (CFG.prefix + "y") / "SKILL.md"
        skill_md.write_text("no id any more\n", encoding="utf-8")
        new = self.skill("z")
        elsewhere = self.skill("w")
        elsewhere.requirements = ["os:win32"]  # does not apply here
        items.put(self.conn, elsewhere)
        lock = Lock(sync.lock_path(self.env.paths, self.repo.id), 600.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        report = self.go()
        self.assertTrue(report.busy)
        index = deliver.index_skills(self.conn, self.repo, report, "os:linux")
        self.assertEqual(sorted(i.id for i in index or []), sorted([replaced.id, new.id]))
        self.assertNotIn(written.id, [i.id for i in index or []])

    def test_a_run_wide_failure_indexes_the_skills_without_a_verified_folder_here(self):
        x = self.skill("x")
        elsewhere = self.skill("w")
        elsewhere.requirements = ["os:win32"]  # does not apply here
        items.put(self.conn, elsewhere)
        real = safedir.Dir.mkdir

        def full(d: safedir.Dir, name: str) -> None:
            if name == "skills":
                raise OSError(errno.ENOSPC, "No space left on device")
            real(d, name)

        with mock.patch.object(safedir.Dir, "mkdir", full):
            report = self.go()
        index = deliver.index_skills(self.conn, self.repo, report, "os:linux")
        self.assertEqual([i.id for i in index or []], [x.id])

    def test_a_busy_lock_indexes_nothing_when_every_folder_is_verified(self):
        self.skill("x")
        self.go()
        lock = Lock(sync.lock_path(self.env.paths, self.repo.id), 600.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        self.assertIsNone(deliver.index_skills(self.conn, self.repo, self.go(), "os:linux"))


class NotLearningTest(DeliverCase):
    def setUp(self):
        super().setUp()
        db.repo_put(self.conn, db.RepoRow(self.repo.id, self.repo.kind, self.repo.identity,
                                          self.repo.root, self.repo.common_dir))
        self.x, self.y = self.skill("x"), self.skill("y")
        self.go()

    def skill(self, name: str) -> items.Item:
        item = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed",
                          user_scope=False, repos=[self.repo.id], requirements=[],
                          origin_repo=self.repo.id, name=name, description="Use when " + name,
                          body=("## When to use\nWhen %s.\n\n## Steps\n1. Do %s.\n\n"
                                "## Pitfalls\n- Avoid a, because b.\n\n## Verification\n"
                                "Check it." % (name, name)))
        items.put(self.conn, item)
        return item

    def skill_md(self, name: str) -> Path:
        return self.root / ".claude" / "skills" / (CFG.prefix + name) / "SKILL.md"

    def edit_x(self) -> str:
        edited = self.skill_md("x").read_text(encoding="utf-8").replace("Do x.", "Do x well.")
        self.skill_md("x").write_text(edited, encoding="utf-8")
        return edited

    def safely(self) -> Any:
        """A session start's delivery: the caller loaded the defaults and allows learning."""
        return deliver.deliver_safely(self.conn, self.env.paths, self.repo, CFG, self.env.home,
                                      "default", "os:linux", "hook", learning=True)

    def save(self, text: str) -> None:
        self.env.paths.config.write_text(text, encoding="utf-8")

    def test_an_exclusion_read_at_delivery_stops_learning_the_caller_allowed(self):
        self.save(json.dumps({"exclude_globs": [self.repo.root]}))
        self.edit_x()
        report = self.safely()
        self.assertEqual(report.imported if report else None, [])
        stored = items.get(self.conn, self.x.id)
        self.assertEqual(stored.version if stored else None, self.x.version)

    def test_settings_that_cannot_be_read_again_deliver_nothing_until_they_can(self):
        self.save(json.dumps({"edits_confirm": "propose", "git_exclude": "off"}))
        exclude = Path(self.repo.common_dir or "") / "info" / "exclude"
        exclude.write_text("", encoding="utf-8")  # a guessed "on" would add the line again
        edited = self.edit_x()
        self.skill("z")

        def proposals() -> int:
            return self.conn.execute("SELECT count(*) FROM proposals").fetchone()[0]

        with mock.patch("claudalyst.config.open", create=True,
                        side_effect=OSError(errno.EIO, "Input/output error")):
            self.assertIsNone(self.safely())
        record = json.loads((self.env.paths.logs / "claudalyst.log")
                            .read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((record["event"], record["reason"]),
                         ("delivery-failed", "config-unreadable"))
        stored = items.get(self.conn, self.x.id)
        self.assertEqual(stored.version if stored else None, self.x.version)
        self.assertFalse(self.skill_md("z").exists())
        self.assertEqual((proposals(), exclude.read_text(encoding="utf-8")), (0, ""))
        report = self.safely()  # readable again: delivered under the saved choices
        self.assertTrue(report is not None and self.skill_md("z").exists())
        self.assertEqual(self.skill_md("x").read_text(encoding="utf-8"), edited)
        self.assertEqual((proposals(), exclude.read_text(encoding="utf-8")), (1, ""))

    def test_a_settings_file_that_does_not_parse_delivers_under_the_defaults(self):
        self.save("{not json")
        self.edit_x()
        report = self.safely()
        self.assertEqual(report.imported if report else None, [CFG.prefix + "x"])

    def check_nothing_learned(self, cfg: Config) -> None:
        edited = self.edit_x()
        self.skill_md("y").unlink()
        self.skill_md("y").parent.rmdir()
        new = self.skill("z")
        report = deliver.deliver(self.conn, self.env.paths, self.repo, cfg, self.env.home,
                                 "default", "os:linux")
        self.assertEqual((report.imported, report.tombstoned), ([], []))
        stored = items.get(self.conn, self.x.id)
        assert stored is not None
        self.assertEqual(stored.version, self.x.version)
        self.assertEqual(self.skill_md("x").read_text(encoding="utf-8"), edited)
        self.assertFalse(self.skill_md("y").parent.exists())  # not written again either
        live = [i.id for i in items.in_scope(self.conn, self.repo.id, "skill")]
        self.assertIn(self.y.id, live)  # not tombstoned
        self.assertIn(new.id, live)
        self.assertTrue(self.skill_md("z").exists())  # existing items are still delivered

    def test_a_paused_repository_imports_no_edit_or_deletion(self):
        db.set_paused(self.conn, self.repo.id, True)
        self.assertFalse(deliver.learning_allowed(self.conn, self.repo, CFG))
        self.check_nothing_learned(CFG)

    def test_an_excluded_repository_imports_no_edit_or_deletion(self):
        cfg = Config(exclude_globs=(self.repo.root,))
        self.assertFalse(deliver.learning_allowed(self.conn, self.repo, cfg))
        self.check_nothing_learned(cfg)

    def test_a_folder_deleted_while_paused_is_indexed_and_never_named(self):
        db.set_paused(self.conn, self.repo.id, True)
        self.skill_md("y").unlink()
        self.skill_md("y").parent.rmdir()
        report = self.go()
        self.assertFalse(report.busy or report.failed or report.fallback)
        indexed = [i.id for i in deliver.index_skills(self.conn, self.repo, report,
                                                      "os:linux") or []]
        self.assertEqual(indexed, [self.y.id])
        for given in ([], indexed):
            names = deliver.skill_names(self.conn, self.repo, report, CFG, given, "os:linux")
            self.assertNotIn(str(self.y.name), names)
            self.assertTrue(names)
            for folder in names.values():
                md = self.root / ".claude" / "skills" / folder / "SKILL.md"
                self.assertIn(self.x.id, md.read_text(encoding="utf-8"))

    def test_the_edit_is_imported_once_learning_resumes(self):
        db.set_paused(self.conn, self.repo.id, True)
        self.edit_x()
        self.go()
        db.set_paused(self.conn, self.repo.id, False)
        self.assertEqual(self.go().imported, [CFG.prefix + "x"])

    def test_detection_uses_the_configuration_the_sync_was_given(self):
        self.edit_x()
        cfg = dataclasses.replace(CFG, edits_confirm="no")
        report = deliver.deliver(self.conn, self.env.paths, self.repo, cfg, self.env.home,
                                 "default", "os:linux")
        self.assertEqual(report.imported, [CFG.prefix + "x"])
        stored = items.get(self.conn, self.x.id)
        assert stored is not None
        self.assertEqual(stored.status, "unconfirmed")


class MirrorTest(DeliverCase):
    def test_a_file_the_item_no_longer_lists_leaves_the_mirror(self):
        item = self.skill("x")
        item.files = {"notes.md": "n", "docs/deep.md": "d"}
        items.put(self.conn, item)
        items.mirror_files(self.env.paths, item)
        folder = self.env.paths.skills / item.id
        self.assertTrue((folder / "docs" / "deep.md").exists())
        item.files = {"notes.md": "n"}
        items.put(self.conn, item)
        stored = items.get(self.conn, item.id)
        assert stored is not None
        deliver.refresh_mirrors(self.conn, self.env.paths, [stored])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["SKILL.md", "notes.md"])

    def test_a_refresh_publishes_the_stored_revision_not_the_one_it_was_given(self):
        item = self.skill("x")
        stale = items.get(self.conn, item.id)
        assert stale is not None
        item.body = "## Steps\n1. Do it the newer way."
        item.version += 1
        items.put(self.conn, item)
        deliver.refresh_mirrors(self.conn, self.env.paths, [stale])
        text = (self.env.paths.skills / item.id / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("newer way", text)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM file_work").fetchone()[0], 0)

    def test_an_interrupted_refresh_given_a_stale_item_keeps_the_stored_files(self):
        item = self.skill("x")
        item.files = {"notes.md": "n"}
        items.put(self.conn, item)
        stale = items.get(self.conn, item.id)
        assert stale is not None
        item.files = {"notes.md": "n", "new.md": "added"}
        item.version += 1
        items.put(self.conn, item)
        stored = items.get(self.conn, item.id)
        assert stored is not None
        items.mirror_files(self.env.paths, stored)
        with mock.patch.object(items, "do_files", side_effect=OSError(28, "full")):
            deliver.refresh_mirrors(self.conn, self.env.paths, [stale])
        folder = self.env.paths.skills / item.id
        self.assertTrue((folder / "new.md").exists())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM file_work").fetchone()[0], 1)


class SessionStartSettingsTest(HookCase):
    """A session start shows and learns under the settings its delivery read, not under the
    hook's own copy (defaults after a failed read, or a choice changed since)."""

    def setUp(self) -> None:
        super().setUp()
        self.root, self.repo_id = self.repo("a")
        self.x = items.Item(id=items.new_id("skill"), kind="skill", status="confirmed",
                            user_scope=False, repos=[self.repo_id], requirements=[],
                            origin_repo=self.repo_id, name="build-check",
                            description="Use when building",
                            body=("## When to use\nWhen building.\n\n## Steps\n1. Build.\n\n"
                                  "## Pitfalls\n- Avoid a, because b.\n\n## Verification\n"
                                  "Check it."))
        with closing(self.te.conn()) as conn:
            items.put(conn, self.x)

    def start(self, cfg: Config) -> str:
        return self.capture(self.payload(self.root, "s1", self.transcript("s1", 1)),
                            "session-start", self.ctx(cfg=cfg))

    def tie_a_rule(self) -> None:
        rule = items.Item(id=items.new_id("rule"), kind="rule", status="confirmed",
                          user_scope=False, repos=[self.repo_id], requirements=[],
                          origin_repo=self.repo_id, text="Check the lockfile first.",
                          tied_to=self.x.name)
        with closing(self.te.conn()) as conn:
            items.put(conn, rule)

    def assert_names_the_folder_on_disk(self, out: str) -> None:
        [folder] = [p.name for p in (self.root / ".claude" / "skills").iterdir()]
        self.assertIn("When using `%s`" % folder, out)

    def test_a_tied_rule_names_the_folder_delivery_wrote(self) -> None:
        self.tie_a_rule()
        self.te.paths.config.write_text(json.dumps({"prefix": "my-", INITIALIZED: True}),
                                        encoding="utf-8")
        out = self.start(Config())  # the hook's own read fell back to the defaults
        [folder] = [p.name for p in (self.root / ".claude" / "skills").iterdir()]
        self.assertIn("`%s`" % folder, out)
        self.assertNotIn("`%s`" % (Config().prefix + self.x.name), out)

    def test_a_busy_lock_names_the_folder_an_earlier_delivery_wrote(self) -> None:
        self.tie_a_rule()
        self.start(Config())
        self.te.paths.config.write_text(json.dumps({"prefix": "my-", INITIALIZED: True}),
                                        encoding="utf-8")
        lock = Lock(sync.lock_path(self.te.paths, self.repo_id), 600.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        for cfg in (Config(prefix="my-"), Config()):  # the hook's read succeeded, or failed
            self.assert_names_the_folder_on_disk(self.start(cfg))

    def test_a_busy_lock_never_names_a_recorded_folder_that_is_gone(self) -> None:
        self.tie_a_rule()
        keep = dataclasses.replace(self.x, id=items.new_id("skill"), name="zz-keep")
        with closing(self.te.conn()) as conn:
            items.put(conn, keep)
        self.te.paths.config.write_text(json.dumps({"prefix": "a-", INITIALIZED: True}),
                                        encoding="utf-8")
        self.start(Config())
        with closing(self.te.conn()) as conn:  # paused: the deleted folder's row is kept
            db.set_paused(conn, self.repo_id, True)
        skills_dir = self.root / ".claude" / "skills"
        md = skills_dir / ("a-" + self.x.name) / "SKILL.md"
        md.unlink()
        md.parent.rmdir()
        self.te.paths.config.write_text(json.dumps({"prefix": "my-", INITIALIZED: True}),
                                        encoding="utf-8")
        self.start(Config())
        lock = Lock(sync.lock_path(self.te.paths, self.repo_id), 600.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        out = self.start(Config(prefix="my-"))
        [line] = [line for line in out.splitlines() if "When using" in line]
        named = line.split("`")[1]
        md = skills_dir / named / "SKILL.md"
        self.assertTrue(md.is_file(), line)
        self.assertIn(self.x.id, md.read_text(encoding="utf-8"), line)  # the tied skill's

    def test_an_unreadable_config_names_the_folder_an_earlier_delivery_wrote(self) -> None:
        self.tie_a_rule()
        self.te.paths.config.write_text(json.dumps({"prefix": "my-", INITIALIZED: True}),
                                        encoding="utf-8")
        self.start(Config())
        with mock.patch.object(deliver, "current_choices", return_value=None):
            self.assert_names_the_folder_on_disk(self.start(Config()))

    def test_an_exclusion_cleared_before_delivery_read_it_does_not_skip_an_edit(self) -> None:
        self.start(Config())
        md = self.root / ".claude" / "skills" / (Config().prefix + self.x.name) / "SKILL.md"
        md.write_text(md.read_text(encoding="utf-8").replace("1. Build.", "1. Build twice."),
                      encoding="utf-8")
        self.start(Config(exclude_globs=("example.com/org/*",)))  # cleared since the hook read
        with closing(self.te.conn()) as conn:
            stored = items.get(conn, self.x.id)
        self.assertIn("Build twice", stored.body if stored else "")


if __name__ == "__main__":
    unittest.main()
