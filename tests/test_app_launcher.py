import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import review
from claudalyst.app import launcher
from tests.helpers import temp_env


def _enable(settings, key, on=True):
    settings.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except OSError:
        data = {}
    data.setdefault("enabledPlugins", {})[key] = on
    settings.write_text(json.dumps(data), encoding="utf-8")


def _record(config, plugins, enable=True):
    """Write the install record and, unless `enable` is False, turn each entry on in the
    settings of its scope, as Claude Code does on install."""
    record = config / "plugins/installed_plugins.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8")
    for key, entries in plugins.items() if enable else ():
        for entry in entries if isinstance(entries, list) else ():
            scope = entry.get("scope") if isinstance(entry, dict) else None
            project = entry.get("projectPath") if isinstance(entry, dict) else None
            if scope == "user":
                _enable(config / "settings.json", key)
            elif scope in ("project", "local") and project and "\0" not in project:
                name = "settings.json" if scope == "project" else "settings.local.json"
                _enable(Path(project) / ".claude" / name, key)


def _plugin(root, name):
    (root / "hooks").mkdir(parents=True)
    (root / "hooks/launch.sh").write_text('echo "' + name + ' $*"', encoding="utf-8")


def _run(path, cwd, env, *args):
    return subprocess.run(["sh", str(path), *(args or ("arg with spaces",))], cwd=cwd,
                          env=env, text=True, capture_output=True, timeout=5)


def _run_on_terminal(path, cwd, env, answer, *args):
    """Run the launcher with a terminal for stdin and stdout, typing `answer`; returns the
    exit code and everything the terminal showed."""
    import pty
    import select
    main, other = pty.openpty()
    try:
        os.write(main, answer.encode("utf-8"))
        with subprocess.Popen(["sh", str(path), *args], cwd=cwd, env=env, stdin=other,
                              stdout=other, stderr=other) as done:
            os.close(other)
            other = -1
            shown = b""
            while True:
                ready, _, _ = select.select([main], [], [], 5)
                try:
                    chunk = os.read(main, 4096) if ready else b""
                except OSError:  # EIO once every writer is gone
                    chunk = b""
                if not chunk:
                    break
                shown += chunk
            return done.wait(timeout=5), shown.decode("utf-8", "replace")
    finally:
        os.close(main)
        if other != -1:
            os.close(other)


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

    def test_dir_reads_the_named_folders_install_record(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            for name, config in (("default", ".claude"), ("other", ".claude-work")):
                root = t.home / name
                (root / "hooks").mkdir(parents=True)
                (root / "hooks/launch.sh").write_text('echo "' + name + ' $CLAUDE_CONFIG_DIR $*"', encoding="utf-8")
                _record(t.home / config, {"claudalyst@claudalyst": [{"scope": "user", "installPath": str(root)}]})

            def run(*args):
                return subprocess.run(["sh", str(path), *args], cwd=t.home, env=t.env, text=True,
                                      capture_output=True, timeout=5).stdout.split()

            # The launcher applies --dir and passes on only the rest, which an older version reads.
            self.assertEqual(run("--dir", "claude-work", "status"),
                             ["other", str(t.home / ".claude-work"), "status"])
            self.assertEqual(run("--dir=~/.claude-work"), ["other", str(t.home / ".claude-work")])
            for missing in ("claude-b", "~/.claude-work/../.claude"):
                with self.subTest(missing=missing):
                    self.assertEqual(run("--dir", missing), ["claudalyst:", "config-dir-missing"])
            twice = subprocess.run(["sh", str(path), "--dir", "claude-work", "--dir=claude-b"], cwd=t.home,
                                   env=t.env, text=True, capture_output=True, timeout=5)
            self.assertEqual((twice.returncode, twice.stdout), (2, ""))

    def test_an_older_install_s_update_leaves_this_launcher_in_place(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            mine = path.read_text(encoding="utf-8")
            root = t.home / "old"
            (root / "hooks").mkdir(parents=True)
            # An older version's update writes its own launcher, one without --dir.
            (root / "hooks/launch.sh").write_text(
                'printf "#!/bin/sh\\n%s\\necho old\\n" "' + launcher.MARK + '" > "' + str(path) + '"\n'
                'echo "updated $*"\n', encoding="utf-8")
            _record(t.home / ".claude-work", {"claudalyst@claudalyst": [{"scope": "user", "installPath": str(root)}]})
            done = subprocess.run(["sh", str(path), "--dir", "claude-work", "update"], cwd=t.home, env=t.env,
                                  text=True, capture_output=True, timeout=10)
            self.assertEqual(done.stdout.split(), ["updated", "update"])
            self.assertEqual(path.read_text(encoding="utf-8"), mine)

    def _update_with(self, t, after_update):
        """Run `update` through a launcher whose older install runs `after_update` (shell text,
        with the launcher's path in `$own` and the resolver's pid in `$PPID`) after it rewrites
        the launcher the old way; returns the launcher's path, the result, and the launcher's
        text before the update."""
        path = launcher.install(t.home, t.env)
        mine = path.read_text(encoding="utf-8")
        root = t.home / "old"
        (root / "hooks").mkdir(parents=True)
        (root / "hooks/launch.sh").write_text(
            'own="' + str(path) + '"\nrm "$own"\nprintf "#!/bin/sh\\n%s\\necho old\\n" "' + launcher.MARK + '" > "$own"\n'
            + after_update + 'echo updated\n', encoding="utf-8")
        _record(t.home / ".claude-work", {"claudalyst@claudalyst": [{"scope": "user", "installPath": str(root)}]})
        done = subprocess.run(["sh", str(path), "--dir", "claude-work", "update"], cwd=t.home, env=t.env,
                              text=True, capture_output=True, timeout=10)
        return path, done, mine

    @unittest.skipIf(os.name == "nt", "POSIX links and FIFOs")
    def test_restoring_the_launcher_never_writes_through_a_planted_temporary_path(self):
        with temp_env() as t:
            victim = t.home / "victim"
            victim.write_text("keep", encoding="utf-8")
            victim.chmod(0o600)
            path, done, mine = self._update_with(t, 'ln -s "' + str(victim) + '" "$own.$PPID.tmp"\n')
            self.assertEqual(done.stdout.split(), ["updated"])
            self.assertEqual((victim.read_text(encoding="utf-8"), victim.stat().st_mode & 0o777), ("keep", 0o600))
            self.assertEqual(path.read_text(encoding="utf-8"), mine)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permissions that bind the user")
    def test_a_launcher_that_cannot_be_put_back_fails_the_update(self):
        with temp_env() as t:
            path, done, _ = self._update_with(t, 'chmod 555 "$(dirname "$own")"\n')
            path.parent.chmod(0o755)
            self.assertEqual((done.returncode, done.stdout.split()), (1, ["updated"]))
            self.assertIn("launcher-not-restored", done.stderr)

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "POSIX permissions that bind the user")
    def test_a_launcher_that_cannot_be_read_after_the_update_fails_it(self):
        with temp_env() as t:
            path, done, _ = self._update_with(t, 'chmod 000 "$own"\n')
            path.chmod(0o755)
            self.assertEqual((done.returncode, done.stdout.split()), (1, ["updated"]))
            self.assertIn("launcher-not-restored", done.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_restored_launcher_is_executable_and_leaves_no_temporary_file(self):
        with temp_env() as t:
            path, done, _ = self._update_with(t, "")
            self.assertTrue(launcher.is_ours(path))
            self.assertTrue(os.access(path, os.X_OK))
            self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs")
    def test_a_fifo_or_link_in_the_launcher_s_place_is_never_waited_on(self):
        for how in ("fifo", "link to a fifo"):
            with self.subTest(how=how), temp_env() as t:
                made = 'mkfifo "$own.fifo"\n' + ('mv "$own.fifo" "$own"\n' if how == "fifo" else
                                               'rm "$own"\nln -s "$own.fifo" "$own"\n')
                path, done, _ = self._update_with(t, made)
                self.assertEqual(done.stdout.split(), ["updated"])

    def test_a_relative_home_is_never_read(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            planted = t.home / "checkout"
            (planted / "hooks").mkdir(parents=True)
            (planted / "hooks/launch.sh").write_text("echo planted", encoding="utf-8")
            _record(planted / ".claude-work", {"claudalyst@x": [{"scope": "user", "installPath": str(planted)}]})
            result = subprocess.run(["sh", str(path), "--dir", "claude-work"], cwd=planted,
                                    env=dict(t.env, HOME="."), text=True, capture_output=True, timeout=5)
            self.assertNotIn("planted", result.stdout)
            self.assertNotEqual(result.returncode, 0)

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

    def test_only_an_installation_claude_code_loads_counts(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            _plugin(t.home / "plug", "plug")
            config = t.home / ".claude"
            key = "claudalyst@claudalyst"
            _record(config, {key: [{"scope": "user", "installPath": str(t.home / "plug")}]}, enable=False)
            settings = config / "settings.json"
            shared = t.home / "shared-settings.json"
            for how in ("missing", "malformed", "off", "on through a link"):
                with self.subTest(how=how):
                    if settings.exists() or settings.is_symlink():
                        settings.unlink()
                    if how == "malformed":
                        settings.write_text("{", encoding="utf-8")
                    elif how == "off":
                        _enable(settings, key, on=False)
                    elif how == "on through a link":
                        _enable(shared, key)
                        settings.symlink_to(shared)
                    result = _run(path, t.home, t.env)
                    ran = how == "on through a link"
                    self.assertEqual((result.returncode, result.stdout.strip()),
                                     (0, "plug arg with spaces") if ran else (1, ""))

    @unittest.skipIf(os.name == "nt", "POSIX terminals")
    def test_a_source_is_named_without_its_credentials(self):
        secret = "hunter" + "2"
        hidden = "<source not shown>"
        for url, named in (("git@example.test:org/claudalyst.git", "git@example.test:org/claudalyst.git"),
                           ("https://someone:%s@example.test/org/claudalyst.git" % secret, hidden),
                           ("https://someone:pa/%s@example.test/org/claudalyst.git" % secret, hidden),
                           ("https://example.test/org/claudalyst.git?token=%s" % secret, hidden),
                           ("someone:%s@example.test:org/claudalyst.git" % secret, hidden),
                           ("abc%s:x@example.test/org/claudalyst.git" % secret, hidden),
                           ("a@b.test:%s@example.test:org/claudalyst.git" % secret, hidden)):
            with self.subTest(url=url), temp_env() as t:
                path = launcher.install(t.home, t.env)
                (t.home / ".claude/plugins").mkdir(parents=True)
                (t.home / ".claude/plugins/known_marketplaces.json").write_text(json.dumps(
                    {"claudalyst": {"source": {"source": "git", "url": url}}}), encoding="utf-8")
                (t.home / ".claude-new").mkdir()
                code, shown = _run_on_terminal(path, t.home, t.env, "n\n", "--dir", "claude-new")
                self.assertEqual(code, 1)
                self.assertIn(named, shown)
                self.assertIn("as ~/.claude has it", shown)
                self.assertNotIn(secret, shown)
                self.assertEqual("[Y/n]" in shown, named != hidden)
                self.assertEqual("in place of <source not shown>" in shown, named == hidden)
                self.assertEqual("CLAUDE_CONFIG_DIR=~/.claude claude plugin marketplace list"
                                 in shown, named == hidden)

    @unittest.skipIf(os.name == "nt", "POSIX terminals")
    def test_an_unreadable_inventory_is_not_taken_for_no_install(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            (t.home / ".claude-new/plugins").mkdir(parents=True)
            (t.home / ".claude-new/plugins/installed_plugins.json").write_text("{", encoding="utf-8")
            code, shown = _run_on_terminal(path, t.home, t.env, "y\n", "--dir", "claude-new")
            self.assertEqual(code, 1)
            self.assertIn("cannot be read", shown)
            self.assertNotIn("[Y/n]", shown)

    @unittest.skipIf(os.name == "nt", "POSIX terminals")
    def test_a_marketplace_whose_source_cannot_be_shown_is_not_installed_from(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            (t.home / ".claude-new/plugins").mkdir(parents=True)
            (t.home / ".claude-new/plugins/known_marketplaces.json").write_text(json.dumps(
                {"claudalyst": {"source": {"source": "npm", "package": "x"}}}), encoding="utf-8")
            code, shown = _run_on_terminal(path, t.home, t.env, "y\n", "--dir", "claude-new")
            self.assertEqual(code, 1)
            self.assertIn("cannot be shown", shown)
            self.assertNotIn("[Y/n]", shown)

    def test_the_settings_that_decide_here_count_local_over_project_over_user(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            _plugin(t.home / "plug", "plug")
            key = "claudalyst@claudalyst"
            config, proj = t.home / ".claude", t.home / "proj"
            _record(config, {key: [{"scope": "user", "installPath": str(t.home / "plug")}]})
            _enable(proj / ".claude/settings.json", key, on=False)
            result = _run(path, proj, t.env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("proj/.claude/settings.json", result.stderr)  # named, not reinstalled
            self.assertNotIn("install", result.stderr.replace("installation", ""))
            _enable(proj / ".claude/settings.local.json", key)
            self.assertEqual(_run(path, proj, t.env).stdout.strip(), "plug arg with spaces")

    def test_a_project_installation_turned_off_is_turned_on_in_its_scope(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            _plugin(t.home / "plug", "plug")
            key = "claudalyst@claudalyst"
            proj = t.home / "proj"
            proj.mkdir()
            _record(t.home / ".claude", {key: [{"scope": "project", "installPath": str(t.home / "plug"),
                                                "projectPath": str(proj)}]}, enable=False)
            _enable(proj / ".claude/settings.json", key, on=False)
            result = _run(path, proj, t.env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("plugin enable " + key + " --scope project", result.stderr)

    def test_without_a_terminal_the_message_names_the_folder_and_the_commands(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            (t.home / ".claude-muse").mkdir()
            result = _run(path, t.home, t.env, "--dir", "claude-muse")
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertIn("~/.claude-muse", result.stderr)
            prefix = "CLAUDE_CONFIG_DIR=~/.claude-muse claude plugin "
            self.assertIn(prefix + "marketplace add catanet/claudalyst", result.stderr)
            self.assertIn(prefix + "install claudalyst@claudalyst", result.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX terminals")
    def test_setup_runs_only_the_installation_it_was_approved_for(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            _plugin(t.home / "plug", "plug")
            staged = t.home / "staged"  # another installation turns up while the step fails
            _record(staged, {"claudalyst@other": [{"scope": "user", "installPath": str(t.home / "plug")}]})
            (t.home / ".claude-muse").mkdir()
            fake = t.home / "fake-bin"
            fake.mkdir()
            (fake / "claude").write_text(
                '#!/bin/sh\n[ "$2" = install ] || exit 0\n'
                'cp -R "' + str(staged) + '/." "$CLAUDE_CONFIG_DIR"\nexit 1\n', encoding="utf-8")
            (fake / "claude").chmod(0o755)
            env = dict(t.env, PATH=str(fake) + os.pathsep + t.env["PATH"])
            code, shown = _run_on_terminal(path, t.home, env, "\n", "--dir", "claude-muse", "status")
            self.assertEqual(code, 1)
            self.assertNotIn("plug status", shown)
            self.assertIn("could not install", shown)

    @unittest.skipIf(os.name == "nt", "POSIX terminals")
    def test_on_a_terminal_the_launcher_installs_or_turns_on_and_runs_the_app(self):
        with temp_env() as t:
            path = launcher.install(t.home, t.env)
            _plugin(t.home / "plug", "plug")
            key = "claudalyst@claudalyst"
            entry = {"scope": "user", "installPath": str(t.home / "plug")}
            # What Claude Code writes on install, for the fake claude to copy in.
            staged = t.home / "staged"
            _record(staged, {key: [entry]})
            source = t.home / "checkout"
            listed = json.dumps({"claudalyst": {"source": {"source": "directory", "path": str(source)}}})
            for folder in (".claude", ".claude-off"):
                (t.home / folder / "plugins").mkdir(parents=True)
                (t.home / folder / "plugins/known_marketplaces.json").write_text(listed, encoding="utf-8")
            off = t.home / ".claude-off"
            _record(off, {key: [entry]}, enable=False)
            muse = t.home / ".claude-muse"
            muse.mkdir()
            fake = t.home / "fake-bin"
            fake.mkdir()
            calls = t.home / "calls"
            (fake / "claude").write_text(
                '#!/bin/sh\nprintf "%s|%s\\n" "$CLAUDE_CONFIG_DIR" "$*" >> "' + str(calls) + '"\n'
                'echo private-fetch-url\necho private-fetch-url >&2\n'
                '[ "$2" = install ] || [ "$2" = enable ] || exit 0\n'
                'cp -R "' + str(staged) + '/." "$CLAUDE_CONFIG_DIR"\n', encoding="utf-8")
            (fake / "claude").chmod(0o755)
            env = dict(t.env, PATH=str(fake) + os.pathsep + t.env["PATH"])
            for name, folder, answer, expected in (
                    ("declined", "claude-muse", "n\n", []),
                    ("installed", "claude-muse", "\n", [str(muse) + "|plugin marketplace add " + str(source),
                                                         str(muse) + "|plugin install " + key + " --scope user"]),
                    ("turned on", "claude-off", "y\n", [str(off) + "|plugin enable " + key + " --scope user"])):
                with self.subTest(name):
                    calls.unlink(missing_ok=True)
                    code, shown = _run_on_terminal(path, t.home, env, answer, "--dir", folder, "status")
                    made = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
                    self.assertEqual(made, expected)
                    self.assertEqual(code, 0 if expected else 1)
                    self.assertEqual("plug status" in shown, bool(expected))
                    self.assertNotIn("private-fetch-url", shown)
                    if name == "installed":  # the source is named before the question
                        self.assertLess(shown.index(str(source)), shown.index("[Y/n]"))
