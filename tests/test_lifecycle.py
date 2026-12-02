import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from claudalyst import cli
from claudalyst.app import launcher
from tests.helpers import ROOT, STUB, stub_env, temp_env

PLUGIN = "claudalyst@claudalyst"


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        context = temp_env()
        self.t = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.env, self.log = stub_env(self.t.env, "success")
        self.env["CLAUDALYST_STUB_PLUGIN_ROOT"] = str(ROOT)
        self.shim = Path(self.env["PATH"].split(os.pathsep)[1])
        self.project = self.t.home / "project"
        self.project.mkdir()

    def plugin(self, *args, cwd=None):
        """Set up Claude Code's side, as a user's own `claude plugin` command would."""
        subprocess.run([str(STUB / "claude"), "plugin", *args], env=self.env, cwd=cwd,
                       stdin=subprocess.DEVNULL, capture_output=True, check=True)

    def installed(self, *scopes):
        self.plugin("marketplace", "add", "catanet/claudalyst")
        for scope in scopes:
            self.plugin("install", PLUGIN, "-s", scope, cwd=self.project)
        self.log.unlink()

    def cli(self, *argv, env=None):
        out = io.StringIO()
        rc = cli.main(list(argv), env or self.env, out, io.StringIO(""))
        return rc, out.getvalue()

    def calls(self):
        """Each `claude plugin` command run since setup, with the folder it ran in."""
        if not self.log.exists():
            return []
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [(r["argv"][1:], r["cwd"]) for r in records if r["argv"][:1] == ["plugin"]]

    def test_update_brings_each_install_up_in_its_own_scope_and_refreshes_the_command(self):
        self.installed("user", "project")
        self.plugin("install", "claudalyst-other@claudalyst")  # another plugin is never touched
        self.log.unlink()
        target = launcher.path(self.t.home)
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\n%s\necho stale\n" % launcher.MARK)
        self.env["CLAUDALYST_STUB_LATEST"] = "9.9.9"
        rc, out = self.cli("update")
        self.assertEqual(rc, 0, out)
        calls = self.calls()
        self.assertEqual([c for c, _ in calls if c[0] == "marketplace"], [["marketplace", "update", "claudalyst"]])
        updates = {c[-1]: cwd for c, cwd in calls if c[0] == "update"}
        self.assertEqual(set(updates), {"user", "project"})
        self.assertEqual(updates["project"], os.path.realpath(str(self.project)))
        self.assertFalse(any("claudalyst-other@claudalyst" in c for c, _ in calls))
        latest = self.env["CLAUDALYST_STUB_LATEST"]
        for scope in updates:
            self.assertTrue(any(scope in line and latest in line for line in out.splitlines()), out)
        self.assertIn("/reload-plugins", [line.strip() for line in out.splitlines()])
        self.assertTrue(launcher.is_ours(target))
        self.assertNotIn("stale", target.read_text())
        rc, out = self.cli("update")
        for scope in updates:
            self.assertTrue(any(scope in line and latest in line for line in out.splitlines()), out)
        self.assertNotIn("/reload-plugins", out)

    def test_update_refreshes_the_command_only_with_an_install_that_runs_in_this_folder(self):
        self.installed("project")
        target = launcher.path(self.t.home)
        target.parent.mkdir(parents=True)
        target.write_text("#!/bin/sh\n%s\necho stale\n" % launcher.MARK)
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(str(self.t.home))  # outside the project: its install's code does not run here
        rc, out = self.cli("update")
        self.assertEqual(rc, 0, out)
        self.assertIn("stale", target.read_text())
        self.assertIn("claudalyst launcher", out)
        os.chdir(str(self.project))
        rc, out = self.cli("update")
        self.assertEqual(rc, 0, out)
        self.assertTrue(launcher.is_ours(target))
        self.assertNotIn("stale", target.read_text())

    def test_uninstall_asks_first_and_keeps_project_installs_learnings_and_foreign_commands(self):
        self.installed("user", "project")
        launcher.install(self.t.home, self.env)
        self.assertEqual(self.cli("uninstall"), (1, "claudalyst: needs-yes\n"))  # no terminal to ask on

        class Terminal(io.StringIO):
            def isatty(self):
                return True
        out = Terminal()
        self.assertEqual(cli.main(["uninstall"], self.env, out, Terminal("n\n")), 0)
        self.assertTrue(out.getvalue().endswith("[y/N] Nothing was changed.\n"))
        self.assertEqual(self.calls(), [])
        rc, out = self.cli("uninstall", "--yes")
        self.assertEqual(rc, 0, out)
        commands = [c for c, _ in self.calls()]
        self.assertIn(["uninstall", PLUGIN, "-s", "user"], commands)
        self.assertNotIn(["uninstall", PLUGIN, "-s", "project"], commands)
        self.assertFalse(any(c[:2] == ["marketplace", "remove"] for c in commands))  # still in use
        self.assertTrue(any("kept" in line.lower() and str(self.project) in line for line in out.splitlines()), out)
        self.assertTrue(launcher.is_ours(launcher.path(self.t.home)))
        self.assertIn(str(launcher.path(self.t.home)), out)
        self.assertTrue(self.t.paths.root.exists())
        self.assertIn(str(self.t.paths.root.relative_to(self.t.home)), out)
        launcher.path(self.t.home).write_text("#!/bin/sh\necho another program\n")
        self.cli("uninstall", "--yes")
        self.assertTrue(launcher.path(self.t.home).exists())

    def test_uninstall_purge_deletes_the_learnings_then_the_plugin_and_its_marketplace(self):
        self.installed("user")
        rc, out = self.cli("uninstall", "--purge", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.t.paths.root.exists())
        self.assertLess(out.index("purged"), out.index("Uninstalled"))
        self.assertEqual([c for c, _ in self.calls() if c[0] != "list" and c[:2] != ["marketplace", "list"]],
                         [["uninstall", PLUGIN, "-s", "user"], ["marketplace", "remove", "claudalyst", "--scope", "user"]])

    def test_without_claude_code_only_the_version_answers(self):
        bare = dict(self.env, PATH=str(self.shim))
        manifest = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
        self.assertEqual(self.cli("--version", env=bare), (0, "claudalyst %s\n" % manifest["version"]))
        launcher.install(self.t.home, bare)
        for command in (["update"], ["uninstall", "--yes"]):
            self.assertEqual(self.cli(*command, env=bare), (1, "claudalyst: no-claude\n"))
        self.assertTrue(launcher.path(self.t.home).exists())

    def test_setup_after_the_installer_never_offers_the_command_again(self):
        from claudalyst import config
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        ctx = cli._Context(self.env)
        chosen = [screens.value_text(ctx.cfg, key) for key in (*config.CHOICES, "hourly_job_budget")]
        launcher.install(self.t.home, self.env)
        # Back on the last step returns to the last setting; then save, then skip past sessions
        ui = ScriptedUi(chosen + ["back", chosen[-1], "save", "back"])
        with patch.object(cli, "_cwd", return_value=str(self.project)):
            screens.init_flow(ui, ctx)
        self.assertNotIn("terminal command", ui.buffer.getvalue())
        self.assertTrue(launcher.is_ours(launcher.path(self.t.home)))

    def installer_tools(self, *tools):
        for tool in tools:
            (self.shim / tool).symlink_to(shutil.which(tool) or "/bin/" + tool)

    def install(self, *args, script=None, env=None, cwd=None):
        if script is None:
            script = (ROOT / "install.sh").read_bytes()
        return subprocess.run(["/bin/sh", "-s", "--", *args], input=script, env=env or self.env,
                              cwd=str(cwd or self.t.home), capture_output=True, timeout=60)

    def test_installer_help_lists_its_options_without_starting_an_install(self):
        help_text = self.install("--help")
        self.assertEqual(help_text.returncode, 0)
        self.assertFalse(help_text.stderr)
        lines = help_text.stdout.splitlines()
        self.assertTrue(any(b"--version" in line and b"--help" not in line for line in lines))
        self.assertTrue(any(b"--help" in line and b"--version" not in line for line in lines))
        self.assertFalse(self.calls())

    def test_installer_piped_into_sh_installs_the_plugin_and_a_working_command(self):
        self.installer_tools("uname", "sh", "git")
        tag = "v1.2.3"
        release = self.t.home / "release"
        for folder in ("hooks", "claudalyst"):
            shutil.copytree(ROOT / folder, release / folder,
                            ignore=shutil.ignore_patterns("vendor", "__pycache__"))
        (release / ".claude-plugin").mkdir()
        (release / ".claude-plugin/plugin.json").write_text(json.dumps({"version": tag[1:]}), encoding="utf-8")
        self.env["CLAUDALYST_STUB_PLUGIN_REFS"] = json.dumps({tag: str(release)})

        done = self.install("--version", tag)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        commands = [c for c, _ in self.calls()]
        self.assertIn(["marketplace", "add", "catanet/claudalyst#" + tag], commands)
        self.assertTrue(any(c[:2] == ["install", PLUGIN] for c in commands))
        self.assertFalse(any(c[0] == "update" for c in commands))
        self.assertIn(b"~/.local/bin/claudalyst", [line.strip() for line in done.stdout.splitlines()])
        self.assertIn(b"~/.bashrc", done.stdout)
        self.assertIn(b"new terminal", done.stdout.lower())

        def version():
            command = subprocess.run(["/bin/sh", str(launcher.path(self.t.home)), "--version"], env=self.env,
                                     cwd=str(self.t.home), capture_output=True, text=True, timeout=60)
            self.assertEqual(command.returncode, 0, command.stderr)
            return command.stdout

        self.assertEqual(version(), "claudalyst %s\n" % tag[1:])
        self.log.unlink()
        self.env["PATH"] += os.pathsep + str(launcher.path(self.t.home).parent)
        for args in (("--version", "v2.0.0"), ()):
            again = self.install(*args)
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertIn(b"claudalyst", [line.strip() for line in again.stdout.splitlines()])
            self.assertNotIn(b"export PATH", again.stdout)
            self.assertEqual(version(), "claudalyst %s\n" % tag[1:])
        refreshes = [c for c, _ in self.calls()]
        self.assertFalse(any(c[:2] == ["marketplace", "add"] for c in refreshes))
        self.assertIn(["marketplace", "update", "claudalyst"], refreshes)
        self.assertIn(["update", PLUGIN, "-s", "user"], refreshes)

    def test_installer_reports_required_refresh_failures(self):
        self.installer_tools("uname", "sh", "git")
        self.installed("user")
        for command in ("marketplace update", "update"):
            with self.subTest(command=command):
                done = self.install(env=dict(self.env, CLAUDALYST_STUB_PLUGIN_FAIL=command))
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(command.encode().split()[0], done.stderr.lower())
                self.assertNotIn(b"/reload-plugins", done.stdout)

    def test_fresh_install_checks_the_registered_marketplace_source(self):
        self.installer_tools("uname", "sh", "git")
        for source in ("other/market", str(self.project), "https://example.test/market.git"):
            with self.subTest(source=source):
                self.plugin("marketplace", "add", source if source == str(self.project) else source + "#pinned")
                self.log.unlink()
                requested = "alternate/source"
                done = self.install(env=dict(self.env, CLAUDALYST_SOURCE=requested), cwd=self.project)
                self.assertNotEqual(done.returncode, 0)
                lines = [line.strip() for line in done.stderr.splitlines()]
                self.assertTrue(any(source.encode() in line and requested.encode() not in line for line in lines))
                self.assertTrue(any(requested.encode() in line and source.encode() not in line for line in lines))
                self.assertIn(b"CLAUDALYST_SOURCE", done.stderr)
                self.assertIn(b"claude plugin marketplace remove claudalyst", lines)
                self.assertRegex(lines[-1].lower(), rb"\brun|\brerun|claudalyst_source|marketplace remove|install\.sh")
                self.assertTrue(all(c[0] == "list" or c[:2] == ["marketplace", "list"] for c, _ in self.calls()))
                if source == str(self.project):
                    export = b'export CLAUDALYST_SOURCE="$PWD"'
                    self.assertIn(export, lines)
                    script = export + b"\n" + (ROOT / "install.sh").read_bytes()
                    match = self.install("--version", "v2", script=script, cwd=self.project)
                else:
                    match = self.install("--version", "v2", env=dict(self.env, CLAUDALYST_SOURCE=source))
                self.assertEqual(match.returncode, 0, match.stderr)
                self.assertFalse(any(c[:2] == ["marketplace", "add"] for c, _ in self.calls()))
                self.plugin("uninstall", PLUGIN)

    def test_installer_hides_marketplace_credentials(self):
        self.installer_tools("uname", "sh", "git")
        private = ("private-user", "private-password", "signed-query", "private-ref")
        source = "https://%s:%s@code.example.test/team/market.git?signature=%s#%s" % private
        fresh = self.install(env=dict(self.env, CLAUDALYST_SOURCE=source))
        self.assertEqual(fresh.returncode, 0)
        self.plugin("uninstall", PLUGIN)
        requested = "https://%s:%s@other.example.test/fork.git?key=%s#%s" % private
        mismatch = self.install(env=dict(self.env, CLAUDALYST_SOURCE=requested))
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn(b"code.example.test/team/market.git", mismatch.stderr)
        self.assertIn(b"other.example.test/fork.git", mismatch.stderr)
        for result in (fresh, mismatch):
            with self.subTest(status=result.returncode):
                for part in private:
                    self.assertNotIn(part.encode(), result.stdout + result.stderr)

    def test_fresh_install_keeps_equivalent_git_marketplace_registration(self):
        self.installer_tools("uname", "sh", "git")
        for registered, requested in (
                ("https://github.com/catanet/claudalyst.git", "catanet/claudalyst"),
                ("https://gitlab.com/group/subgroup/project.git", "https://gitlab.com/group/subgroup/project/")):
            with self.subTest(registered=registered):
                self.plugin("marketplace", "add", registered + "#pinned")
                self.log.unlink()
                done = self.install("--version", "another-tag", env=dict(self.env, CLAUDALYST_SOURCE=requested))
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse(any(c[:2] in (["marketplace", "add"], ["marketplace", "remove"])
                                     for c, _ in self.calls()))
                self.plugin("uninstall", PLUGIN)

    def test_installer_refuses_both_empty_release_tag_forms(self):
        self.installer_tools("uname", "sh", "git")
        for args in (("--version=",), ("--version", "")):
            with self.subTest(args=args):
                done = self.install(*args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(b"--version", done.stderr)
                self.assertEqual(self.calls(), [])

    def test_installer_keeps_foreign_launcher_and_reports_plugin_success(self):
        self.installer_tools("uname", "sh", "git")
        command = launcher.path(self.t.home)
        command.parent.mkdir(parents=True)
        command.write_text("personal wrapper\n", encoding="utf-8")
        done = self.install()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(b"~/.local/bin/claudalyst", done.stdout + done.stderr)
        self.assertIn(b"/reload-plugins", done.stdout)
        self.assertNotIn(b"claudalyst", [line.strip() for line in done.stdout.splitlines()])
        self.assertEqual(command.read_text(encoding="utf-8"), "personal wrapper\n")

    def test_installer_reports_unreadable_inventory_without_a_traceback(self):
        self.installer_tools("uname", "sh", "git")
        done = self.install(env=dict(self.env, CLAUDALYST_STUB_PLUGIN_LIST="{"))
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(done.stderr.strip())
        self.assertNotIn(b"Traceback", done.stderr)
        self.assertEqual([cmd[0] for cmd, _ in self.calls()], ["list"])

    def test_installer_reports_a_launcher_failure_after_the_plugin_install(self):
        self.installer_tools("uname", "sh", "git")
        release = self.t.home / "release"
        (release / ".claude-plugin").mkdir(parents=True)
        (release / ".claude-plugin/plugin.json").write_text('{"version":"1"}', encoding="utf-8")
        (release / "hooks").mkdir()
        (release / "hooks/launch.sh").write_text(
            "echo raw-launcher-output\necho raw-launcher-error >&2\nexit 1\n", encoding="utf-8")
        done = self.install(env=dict(self.env, CLAUDALYST_STUB_PLUGIN_ROOT=str(release)))
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(any(cmd[:2] == ["install", PLUGIN] for cmd, _ in self.calls()))
        self.assertIn(b"plugin", done.stderr.lower())
        self.assertIn(b"install", done.stderr.lower())
        self.assertNotIn(b"raw-launcher-", done.stdout + done.stderr)

    def test_installer_requires_an_absolute_user_install_path(self):
        self.installer_tools("uname", "sh", "git")
        self.installed("user")
        (self.t.home / "release").symlink_to(ROOT, target_is_directory=True)
        for scope, path in (("user", "release"), ("user", ""), ("project", str(ROOT))):
            with self.subTest(scope=scope, path=path):
                row = {"id": PLUGIN, "scope": scope, "installPath": path}
                done = self.install(env=dict(self.env, CLAUDALYST_STUB_PLUGIN_LIST=json.dumps([row])))
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse(launcher.path(self.t.home).exists())
        available = {"id": PLUGIN, "scope": "user", "installPath": str(ROOT)}
        inventory = {"available": [available], "installed": []}
        done = self.install(env=dict(self.env, CLAUDALYST_STUB_PLUGIN_LIST=json.dumps(inventory)))
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(launcher.path(self.t.home).exists())

    def test_installer_checks_git_and_claude_before_install(self):
        self.installer_tools("uname", "sh")
        missing = self.install()
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(b"git", missing.stderr.lower())
        self.assertEqual(self.calls(), [])
        self.installer_tools("git")
        missing = self.install(env=dict(self.env, PATH=str(self.shim)))
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(b"Claude Code", missing.stderr)

    def test_installer_prerequisite_probes_isolate_python(self):
        self.installer_tools("uname", "sh", "git")
        # Record the flags of both probes and stop at the missing Claude prerequisite.
        python = self.shim / "python3"
        python.unlink()
        python.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/probes"\nexec "$TEST_PYTHON" "$@"\n',
                          encoding="utf-8")
        python.chmod(0o755)
        done = self.install(env=dict(self.env, PATH=str(self.shim), TEST_PYTHON=sys.executable))
        self.assertIn(b"Claude Code", done.stderr)
        probes = (self.t.home / "probes").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("sqlite3" in p for p in probes))
        self.assertTrue(any("version_info" in p for p in probes))
        self.assertTrue(all("-I" in p.split("-c")[0].split() for p in probes))

    def test_truncated_installer_does_not_start(self):
        self.installer_tools("uname", "sh", "git")
        script = (ROOT / "install.sh").read_bytes()
        prefix, _, _ = script.rpartition(b'main "$@"')
        self.assertTrue(prefix)
        self.install("--help", script=prefix + b"main")
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
