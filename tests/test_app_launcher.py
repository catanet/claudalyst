import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import review
from claudalyst.app import launcher
from tests.helpers import temp_env


def _record(config, plugins):
    record = config / "plugins/installed_plugins.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8")


def _run(path, cwd, env):
    return subprocess.run(["sh", str(path), "arg with spaces"], cwd=cwd,
                          env=env, text=True, capture_output=True, timeout=5)


class LauncherTest(unittest.TestCase):
    def test_managed_install_resolves_outside_any_project(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            (t.home / "hooks").mkdir()
            (t.home / "hooks/launch.sh").write_text('echo "$1"', encoding="utf-8")
            _record(t.home / ".claude", {"claudalyst@test": [{"scope": "managed", "installPath": str(t.home)}]})
            self.assertEqual(_run(path, t.home, t.env).stdout.strip(), "arg with spaces")

    def test_path_uses_the_first_executable(self):
        with temp_env() as t:
            target = launcher.install(t.home, t.env)
            earlier = t.home / "bin"
            earlier.mkdir()
            shadow = earlier / target.name
            shadow.touch(mode=0o755)
            env = dict(t.env, PATH=os.pathsep.join(map(str, (earlier, target.parent))))
            self.assertFalse(launcher.on_path(env))
            shadow.unlink()
            shadow.symlink_to(target)
            self.assertTrue(launcher.on_path(env))

    def test_first_install_without_hard_links_preserves_existing_files(self):
        with temp_env() as t, mock.patch.object(os, "link", side_effect=OSError("hard links unavailable")):
            target = launcher.install(t.home, t.env)
            self.assertTrue(launcher.is_ours(target))
            self.assertTrue(os.access(target, os.X_OK))
            target.write_text("custom command", encoding="utf-8")
            with self.assertRaises(review.Refused):
                launcher.install(t.home, t.env)
            self.assertEqual(target.read_text(encoding="utf-8"), "custom command")

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions")
    def test_failed_first_install_without_hard_links_cleans_up_its_own_file(self):
        with temp_env() as t, mock.patch.object(os, "link", side_effect=OSError("hard links unavailable")):
            target = launcher.path(t.home)
            for replaced in (False, True):
                def fail_mode(fd, mode):
                    if replaced:
                        target.unlink()
                        target.write_text("custom command", encoding="utf-8")
                    raise PermissionError()
                with mock.patch.object(os, "fchmod", side_effect=fail_mode), self.assertRaises(PermissionError):
                    launcher.install(t.home, t.env)
                self.assertEqual(target.exists(), replaced)
                if replaced:
                    self.assertEqual(target.read_text(encoding="utf-8"), "custom command")

    def test_installed_record_is_resolved_for_each_invocation(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            self.assertEqual(_run(path, t.home, t.env).returncode, 1)
            entries = []
            outer = t.home / "repo"
            nested = outer / "nested"
            nested.mkdir(parents=True)
            for name, scope, project in (("other", "local", t.home / "repo-other"),
                                         ("user", "user", None), ("project", "project", outer),
                                         ("nested", "local", nested), ("unrelated", "project", nested)):
                root = t.home / name
                (root / "hooks").mkdir(parents=True)
                (root / "hooks/launch.sh").write_text('echo "' + name + ' $1"', encoding="utf-8")
                entries.append(dict(scope=scope, projectPath=str(project) if project else None,
                                    installPath=str(root), lastUpdated=name))
            config = t.home / ".claude"
            plugins = {"claudalyst@claudalyst": [*entries[:2], dict(entries[1], lastUpdated=7)],
                       "claudalyst@a-directory": entries[2:4],
                       "claudalyst-other@claudalyst": entries[4:], "claudalyst@invalid-list": None,
                       "claudalyst@invalid-rows": [None, dict(entries[0], projectPath="/bad\0path")]}
            _record(config, plugins)
            for cwd, name in ((nested, "nested"), (outer, "project"), (t.home, "user")):
                self.assertEqual(_run(path, cwd, t.env).stdout.strip(), name + " arg with spaces")
            # With only other projects installed, the command is unavailable here.
            plugins["claudalyst@claudalyst"] = entries[:1]
            _record(config, plugins)
            result = _run(path, t.home, t.env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("not installed", result.stderr)
            self.assertFalse(result.stdout)

    def test_config_dir_requires_an_unpadded_absolute_path(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            root = t.home / "installed"
            (root / "hooks").mkdir(parents=True)
            (root / "hooks/launch.sh").write_text("exit 0", encoding="utf-8")
            for raw in ("relative", str(t.home / "padded") + " "):
                with self.subTest(raw=raw):
                    _record(t.home / raw, {"claudalyst@test": [{"scope": "user", "installPath": str(root)}]})
                    result = _run(path, t.home, dict(t.env, CLAUDE_CONFIG_DIR=raw))
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("not installed", result.stderr)

    def test_install_preserves_foreign_file_and_link(self):
        with temp_env() as t:
            target = launcher.path(t.home)
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            with self.assertRaises(review.Refused):
                launcher.install(t.home, t.env)
            self.assertEqual(target.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")
            target.unlink()
            owned = launcher.install(t.home, t.env).rename(t.home / "owned")
            target.symlink_to(owned)
            with self.assertRaises(review.Refused):
                launcher.install(t.home, t.env)
            self.assertTrue(target.is_symlink())
            self.assertFalse(launcher.remove(t.home))
            self.assertTrue(target.is_symlink())

    def test_first_install_preserves_a_file_created_at_publication(self):
        with temp_env() as t:
            target = launcher.path(t.home)
            def concurrent(method):
                def publish(source, destination):
                    if Path(destination) == target:
                        target.touch(exist_ok=False)
                    return method(source, destination)
                return publish
            with mock.patch.object(os, "replace", concurrent(os.replace)), \
                    mock.patch.object(os, "link", concurrent(os.link)), self.assertRaises(review.Refused):
                launcher.install(t.home, t.env)
            self.assertEqual(target.read_bytes(), b"")
