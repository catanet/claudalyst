import json
import os
import subprocess
import unittest
from unittest import mock

from claudalyst import lifecycle
from claudalyst.app import launcher
from tests.helpers import temp_env


class LifecycleInventoryTest(unittest.TestCase):
    def test_partial_update_reports_the_failed_scope_without_forwarding_child_output(self):
        with temp_env() as t:
            installs = [{"id": "claudalyst@market", "scope": scope, "projectPath": str(t.home)}
                        for scope in ("user", "project")]
            private = "private-" + "credential"

            def run(env, args, cwd=None):
                if args[0] == "list":
                    return subprocess.CompletedProcess(args, 0, json.dumps(installs), "")
                if args[-1] == "project":
                    return subprocess.CompletedProcess(args, 1, private, "\x1b[2J")
                return subprocess.CompletedProcess(args, 0, "", "")

            lines = []
            with mock.patch.object(lifecycle, "_run", side_effect=run), self.assertRaises(lifecycle.Refused) as refused:
                lifecycle.update(t.env, t.home, lines.append)
            self.assertEqual(str(refused.exception), "claude-plugin-failed")
            output = "\n".join(lines)
            self.assertNotIn(private, output)
            self.assertNotIn("\x1b", output)
            self.assertTrue(any("user" in line for line in lines), lines)
            self.assertTrue(any("project" in line and "fail" in line.lower() for line in lines), lines)
            self.assertNotIn("/reload-plugins", output)

    def test_update_keeps_inventory_controls_and_launcher_errors_out_of_the_report(self):
        with temp_env() as t:
            root = t.home / "release"
            script = root / "hooks/launch.sh"
            script.parent.mkdir(parents=True)
            script.touch()
            launcher.install(t.home, t.env)
            entry = lifecycle.Install("claudalyst@market", "user", "version\nforged", str(root), None)
            private = "private-" + "address"
            lines = []
            with mock.patch.object(lifecycle, "installs", return_value=[entry]), \
                    mock.patch.object(lifecycle, "_run", return_value=subprocess.CompletedProcess([], 0)), \
                    mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, private)):
                lifecycle.update(t.env, t.home, lines.append)
            output = "\n".join(lines)
            self.assertNotIn(private, output)
            self.assertNotIn("version\nforged", output)
            self.assertTrue(any("launcher" in line.lower() or "terminal command" in line.lower()
                                for line in lines), lines)

    def test_uninstall_from_another_account_keeps_the_shared_launcher(self):
        with temp_env() as t:
            target = launcher.install(t.home, t.env)
            lines = []
            with mock.patch.object(lifecycle, "_inventory", return_value=[]):
                lifecycle.uninstall(dict(t.env, CLAUDE_CONFIG_DIR=str(t.home / "other")), t.home, lines.append)
                self.assertTrue(launcher.is_ours(target))
                self.assertTrue(any(str(target) in line for line in lines), lines)
                self.assertTrue(any("remove" in line.lower() for line in lines), lines)
                lifecycle.uninstall(dict(t.env, CLAUDE_CONFIG_DIR=str(t.home / ".claude")), t.home, lines.append)
            self.assertFalse(target.exists())

    def test_uninstall_keeps_launcher_when_remaining_installs_are_unknown(self):
        with temp_env() as t:
            target = launcher.install(t.home, t.env)
            lines = []
            with mock.patch.object(lifecycle, "_inventory",
                                   side_effect=[[], lifecycle.Refused("claude-plugin-failed")]):
                lifecycle.uninstall(t.env, t.home, lines.append)
            self.assertTrue(launcher.is_ours(target))
            self.assertTrue(any(str(target) in line for line in lines), lines)

    def test_uninstall_keeps_marketplace_in_use_or_with_uncertain_ownership(self):
        plugin = {"id": "claudalyst@claudalyst", "scope": "user"}
        neighbor = {"id": "neighbor@claudalyst", "scope": "local"}
        own = {"name": "claudalyst", "source": "github", "repo": "catanet/claudalyst"}
        other = dict(own, repo="someone/claudalyst")
        for before, after, markets in (
                ([plugin, neighbor], [neighbor], [own]),
                ([neighbor], [neighbor], [own]),
                ([plugin], [], [other]),
                ([plugin], [], [own, other]),
                ([plugin], [], {}),
                ([plugin], [{"id": "neighbor@unexpected@claudalyst"}], [own]),
                ([plugin], [{}], [own])):
            with self.subTest(before=before, after=after, markets=markets), temp_env() as t:
                snapshots = iter([before, after])

                def run(env, args, cwd=None):
                    if args[0] == "list":
                        result = next(snapshots)
                    elif args[:2] == ["marketplace", "list"]:
                        result = markets
                    else:
                        result = None
                    return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

                with mock.patch.object(lifecycle, "_run", side_effect=run) as commands:
                    lifecycle.uninstall(t.env, t.home, lambda line: None)
                self.assertFalse(any(c.args[1][:2] == ["marketplace", "remove"]
                                     for c in commands.call_args_list))

    def test_uninstall_retains_unsupported_scopes_and_removes_user_and_local(self):
        with temp_env() as t:
            plugin = {"id": "claudalyst@claudalyst"}
            kept = [dict(plugin, scope=s) for s in ("managed", "future")] + [plugin]
            scopes = [*kept, dict(plugin, scope="user"), dict(plugin, scope="local", projectPath=str(t.home))]
            snapshots = iter([scopes, kept])

            def run(env, args, cwd=None):
                result = next(snapshots) if args[0] == "list" else None
                return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

            launcher.install(t.home, t.env)
            lines = []
            with mock.patch.object(lifecycle, "_run", side_effect=run) as commands:
                lifecycle.uninstall(t.env, t.home, lines.append)
            removed = [c.args[1][-1] for c in commands.call_args_list if c.args[1][0] == "uninstall"]
            self.assertCountEqual(removed, ["user", "local"])
            for scope in ("managed", "future", "unknown"):
                self.assertTrue(any("kept" in line.lower() and scope in line for line in lines), lines)
            self.assertTrue(launcher.is_ours(launcher.path(t.home)))

    def test_refresh_skips_empty_and_relative_install_paths(self):
        with temp_env() as t:
            launcher.install(t.home, t.env)
            for base in (t.home, t.home / "subdir"):
                script = base / "hooks/launch.sh"
                script.parent.mkdir(parents=True)
                script.touch()
            installs = [lifecycle.Install("claudalyst@claudalyst", "user", "", path, None)
                        for path in ("", "subdir")]
            previous = os.getcwd()
            try:
                os.chdir(t.home)
                with mock.patch.object(subprocess, "run") as run:
                    lifecycle._refresh_launcher(t.env, t.home, installs, lambda line: None)
                run.assert_not_called()
            finally:
                os.chdir(previous)

    def test_mutations_require_supported_scopes_and_valid_project_roots(self):
        with temp_env() as t:
            plugin = {"id": "claudalyst@claudalyst"}
            relative = os.path.relpath(t.home)
            rows = [plugin, dict(plugin, scope="future"), dict(plugin, scope="managed"),
                    dict(plugin, scope="user")]
            for scope in ("project", "local"):
                rows.append(dict(plugin, scope=scope))
                rows.extend(dict(plugin, scope=scope, projectPath=p)
                            for p in (relative, str(t.home)))

            def run(env, args, cwd=None):
                result = rows if args[0] == "list" else None
                return subprocess.CompletedProcess(args, 0, json.dumps(result), "")

            for operation, allowed in ((lifecycle.update, ["user", "managed", "project", "local"]),
                                       (lifecycle.uninstall, ["user", "local"])):
                with self.subTest(operation=operation.__name__):
                    lines = []
                    with mock.patch.object(lifecycle, "_run", side_effect=run) as commands:
                        operation(t.env, t.home, lines.append)
                    mutations = [(c.args[1][-1], c.kwargs["cwd"]) for c in commands.call_args_list
                                 if c.args[1][0] == operation.__name__]
                    self.assertCountEqual([scope for scope, cwd in mutations], allowed)
                    self.assertTrue(all(cwd == str(t.home) for scope, cwd in mutations
                                        if scope in ("project", "local")))
                    self.assertTrue(any("future" in line for line in lines), lines)
                    self.assertFalse(any("future" in line and "up to date" in line for line in lines))
