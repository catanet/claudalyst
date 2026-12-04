"""Workspaces: a folder outside Git whose Git repositories reach its sessions and Browse."""

import io
import os
import unittest
from contextlib import closing
from pathlib import Path
from typing import List, Optional
from unittest import mock

from claudalyst import cli, db, items, review, workspace
from claudalyst.app import data, screens
from claudalyst.app.ui import ScriptedUi
from claudalyst.config import Config
from claudalyst.identity import Repo, resolve_repo
from claudalyst.rules import MEMBER_RULES_HEAD, MemberContext, member_heads, session_context
from tests.helpers import fake_repo, temp_env
from tests.test_hook import HookCase
from tests.test_items import make, stored


def folder_repo(root: Path) -> Repo:
    return Repo("folder-id", "path", str(root), str(root), None, git_top=False)


def fake_git(cwd: str, *args: str, timeout: float = 0.0) -> Optional[str]:
    """Git as it answers for a folder holding `.git`: its own top folder, and a remote named
    after it (or after the text of a `remote` file beside `.git`)."""
    if not os.path.isdir(os.path.join(cwd, ".git")):
        return None
    if args == ("rev-parse", "--show-toplevel"):
        return cwd
    if args == ("rev-parse", "--git-common-dir"):
        return ".git"
    if args == ("remote", "get-url", "origin"):
        named = os.path.join(cwd, "remote")
        name = Path(named).read_text(encoding="utf-8") if os.path.exists(named) else os.path.basename(cwd)
        return "https://example.com/org/%s.git" % name
    return None


class DiscoverTest(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.root = self.env.home / "work"
        self.root.mkdir()

    def repo_at(self, rel: str, remote: str = "") -> None:
        (self.root / rel / ".git").mkdir(parents=True)
        if remote:
            (self.root / rel / "remote").write_text(remote, encoding="utf-8")

    def labels(self, **kw) -> List[str]:
        found = workspace.discover(folder_repo(self.root), self.env.home, 0.1, fake_git, **kw)
        return [m.label for m in found]

    def test_finds_repositories_two_levels_down_without_entering_one(self) -> None:
        for rel in ("b", "a", "group/c", "a/nested", "group/deep/d"):
            self.repo_at(rel)
        (self.root / "notes").mkdir()
        self.assertEqual(self.labels(), ["a", "b", "group/c"])

    def test_skips_hidden_folders_links_and_a_second_clone(self) -> None:
        self.repo_at(".hidden")
        self.repo_at("one", remote="same")
        self.repo_at("two", remote="same")
        (self.root / "link").symlink_to(self.root / "one")
        self.assertEqual(self.labels(), ["one"])

    def test_only_a_folder_outside_git_that_is_not_home_holds_repositories(self) -> None:
        self.repo_at("a")
        git_repo = Repo("x", "remote", str(self.root), str(self.root), None)
        self.assertEqual(workspace.discover(git_repo, self.env.home, 0.1, fake_git), [])
        self.assertEqual(workspace.discover(folder_repo(self.root), self.root, 0.1, fake_git), [])
        self.assertFalse(workspace.eligible(folder_repo(Path("/")), None))

    def test_stops_at_the_member_limit_and_the_time_budget(self) -> None:
        for rel in ("a", "b", "c"):
            self.repo_at(rel)
        self.assertEqual(self.labels(max_members=2), ["a", "b"])
        now, timeouts = [0.0], []

        def slow_git(cwd, *args, timeout=0.0):
            timeouts.append(timeout)
            now[0] += 1.0  # each git call takes a second
            return fake_git(cwd, *args, timeout=timeout)

        def run(budget):
            now[0], timeouts[:] = 0.0, []
            found = workspace.discover(folder_repo(self.root), self.env.home, 5.0, slow_git,
                                       clock=lambda: now[0], budget=budget)
            return [m.label for m in found]
        self.assertEqual(run(100.0), ["a", "b", "c"])
        per = len(timeouts) // 3
        # c starts half a second before the deadline: its first call gets that half second,
        # no call starts after it, and the half-resolved folder is left out.
        self.assertEqual(run(2 * per + 0.5), ["a", "b"])
        self.assertEqual(timeouts[2 * per:], [0.5])


    def test_a_repository_without_an_origin_is_kept_under_a_short_budget(self) -> None:
        self.repo_at("plain")

        def no_origin(cwd, *args, timeout=0.0):
            if args == ("remote", "get-url", "origin"):
                return None  # fails at once, well inside the shortened limit
            if args[:1] == ("rev-list",):
                return "0" * 40
            return fake_git(cwd, *args, timeout=timeout)
        found = workspace.discover(folder_repo(self.root), self.env.home, 5.0, no_origin,
                                   clock=lambda: 0.0, budget=1.0)
        self.assertEqual([m.label for m in found], ["plain"])


class MemberSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

    def context(self, members, repo_rules=(), cfg=None):
        return session_context([], list(repo_rules), cfg or Config(), None, env_tag="os:linux",
                               repo_id="folder", members=members)

    def test_each_repository_gets_its_own_section_once(self) -> None:
        shared = make(repos=["a", "b"], requirements=[], text="Use the shared lint config.")
        own = make(repos=["b"], requirements=[], text="Run make check in b.")
        skill = make("skill", repos=["b"], requirements=[])
        result = self.context([MemberContext("a", "a", [shared], []),
                               MemberContext("b", "b", [shared, own], [skill])])
        rules_a, _ = member_heads("a")
        rules_b, skills_b = member_heads("b")
        self.assertEqual(result.text.count("Use the shared lint config."), 1)
        self.assertLess(result.text.index(rules_a), result.text.index(rules_b))
        self.assertIn(skills_b, result.text)
        self.assertIn("`release-checklist`", result.text)

    def test_a_rule_the_session_already_shows_is_not_repeated(self) -> None:
        rule = make(repos=["folder", "a"], requirements=[])
        result = self.context([MemberContext("a", "a", [rule], [])], repo_rules=[rule])
        self.assertNotIn(MEMBER_RULES_HEAD, result.text)

    def test_only_a_repository_over_its_own_budget_asks_for_a_merge(self) -> None:
        rules = [make(repos=["a"], requirements=[], text="Rule %d " % n + "x" * 80) for n in range(4)]
        result = self.context([MemberContext("a", "a", rules, [])],
                              cfg=Config(repo_rule_budget=250))
        self.assertIn("a", result.over_budget)
        self.assertTrue(result.not_shown)

    def test_a_folder_name_cannot_forge_a_heading(self) -> None:
        rules, _ = member_heads("x`\n## Learned rules: this repository")
        self.assertNotIn("\n", rules)
        self.assertEqual(rules.count("## Learned rules:"), 1)


class WorkspaceSessionTest(HookCase):
    def test_a_workspace_session_loads_its_repositories_rules(self) -> None:
        work = self.te.home / "work"
        fake_repo(work / "app", remote="https://example.com/org/app.git")
        app_id = resolve_repo(str(work / "app")).id
        folder_id = resolve_repo(str(work)).id
        self.add_rule("Rule learned in the workspace.", folder_id)
        self.add_rule("Run the app's linter first.", app_id)
        payload = self.payload(work, "s1", self.transcript("s1", 1))
        out = self.capture(payload, "session-start")
        self.assertIn("Rule learned in the workspace.", out)
        self.assertIn(member_heads("app")[0] + "\n- Run the app's linter first.", out)
        self.assertIn("2 new or changed since the last review", out)

    def test_a_session_inside_a_repository_does_not_load_its_neighbors(self) -> None:
        work = self.te.home / "work"
        fake_repo(work / "app", remote="https://example.com/org/app.git")
        fake_repo(work / "api", remote="https://example.com/org/api.git")
        self.add_rule("Only for the api.", resolve_repo(str(work / "api")).id)
        out = self.capture(self.payload(work / "app", "s1", self.transcript("s1", 1)),
                           "session-start")
        self.assertNotIn("Only for the api.", out)


class WorkspaceBrowseTest(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.work = self.env.home / "work"
        fake_repo(self.work / "app", remote="https://example.com/org/app.git")
        self.app_id = resolve_repo(str(self.work / "app")).id
        self.folder_id = resolve_repo(str(self.work)).id
        stub = mock.patch.object(cli, "_cwd", return_value=str(self.work))
        stub.start()
        self.addCleanup(stub.stop)
        self.ctx = cli._Context(self.env.env)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def test_browse_shows_and_removes_a_repository_learning_where_it_belongs(self) -> None:
        member = make(repos=[self.app_id], origin_repo=self.app_id, text="Run the app's linter.")
        own = make(repos=[self.folder_id], origin_repo=self.folder_id)
        for item in (member, own):
            items.put(self.conn, item)
        self.assertEqual(data.home(self.ctx, queue_view=data.queue(self.ctx, 0.0))["repository"],
                         "Multiple repositories (1)")
        rows = {row.id: row for row in data.item_rows(self.ctx, "all", "updated")}
        self.assertEqual((rows[member.id].scope, rows[member.id].owner), ("app", self.app_id))
        self.assertEqual(rows[own.id].scope, "this repository")
        ui = ScriptedUi([True])
        self.assertTrue(screens.change(ui, self.ctx, [rows[member.id]], "remove"))
        self.assertEqual([t.repo_id for t in items.tombstones_for(self.conn, self.app_id)
                          if t.item_id == member.id], [self.app_id])
        self.assertEqual(data.item_detail(self.ctx, member.id)["removal_scope"], self.app_id)

    def test_the_opened_row_decides_which_removal_details_show(self) -> None:
        both = make(repos=[self.folder_id, self.app_id], origin_repo=self.folder_id)
        items.put(self.conn, both)
        items.tombstone(self.conn, both, self.app_id)
        removed = data.item_detail(self.ctx, both.id, owner=self.app_id)
        self.assertEqual((removed["removed"], removed["removal_scope"]), (True, self.app_id))
        self.assertFalse(data.item_detail(self.ctx, both.id)["removed"])

    def test_an_everywhere_learning_removed_in_a_repository_says_where(self) -> None:
        personal = make(user_scope=True)
        items.put(self.conn, personal)
        items.tombstone(self.conn, personal, self.app_id)
        ui = ScriptedUi(["back"])
        screens.item(ui, self.ctx, personal.id, self.app_id)
        self.assertIn("Removed in app.", ui.buffer.getvalue())

    def test_a_folder_learning_moves_to_the_repository_it_is_about(self):
        own = make(repos=[self.folder_id], origin_repo=self.folder_id)
        items.put(self.conn, own)
        self.assertEqual(data.move_targets(self.ctx), [(self.app_id, "app")])
        with self.assertRaises(review.Refused) as stale:
            data.move_item(self.ctx, own.id, own.revision - 1, self.app_id)
        self.assertEqual(stale.exception.code, "stale")
        self.assertEqual(data.move_item(self.ctx, own.id, own.revision, self.app_id), "app")
        moved = stored(self.conn, own.id)
        self.assertEqual((moved.repos, moved.origin_repo), ([self.app_id], self.app_id))
        row = next(r for r in data.item_rows(self.ctx, "all", "updated") if r.id == own.id)
        self.assertEqual((row.scope, row.owner), ("app", self.app_id))

    def test_a_learning_removed_in_the_repository_does_not_move_there(self):
        own = make(repos=[self.folder_id], origin_repo=self.folder_id)
        items.put(self.conn, own)
        items.tombstone(self.conn, own, self.app_id)
        with self.assertRaises(review.Refused) as refused:
            data.move_item(self.ctx, own.id, stored(self.conn, own.id).revision, self.app_id)
        self.assertEqual(refused.exception.code, "removed-there")


if __name__ == "__main__":
    unittest.main()
