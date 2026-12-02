import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import hook
from tests.helpers import ROOT, make_dir, run_launcher, temp_env

FIXTURE = json.dumps({"session_id": "s1", "transcript_path": "/nonexistent/t.jsonl",
                      "cwd": "/nonexistent"})
EVENTS = ("session-start", "pre-compact", "session-end")


def _shim(folder: Path, name: str, record: Path, fail_checks: bool = False,
          drop_dash3: bool = False) -> None:
    lines = ["#!/bin/sh"]
    if drop_dash3:
        lines += ['[ "$1" = "-3" ] || exit 1', "shift"]
    lines.append('echo %s "$1" >> %s' % (shlex.quote(name), shlex.quote(str(record))))
    if fail_checks:
        lines.append("exit 1")
    lines.append('exec %s "$@"' % shlex.quote(sys.executable))
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o755)


class TestLauncher(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(make_dir("claudalyst-launch-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.record = self.tmp / "record"
        self.store = self.home / "store"

    def env(self, **extra):
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home),
               "CLAUDALYST_HOME": str(self.store), "PATH": str(self.bin)}
        env.update(extra)
        return env

    def run_hook(self, event, stdin=FIXTURE, root=ROOT, cwd=None, **extra):
        return run_launcher(["hook", event], stdin, self.env(**extra), root=root,
                            cwd=cwd or self.work)

    def recorded(self):
        try:
            return self.record.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

    def test_hooks_json_registers_three_events(self):
        data = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        for name, event in (("SessionStart", "session-start"),
                            ("PreCompact", "pre-compact"),
                            ("SessionEnd", "session-end")):
            commands = [h for g in data["hooks"][name] for h in g["hooks"]]
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0]["type"], "command")
            self.assertIn("hooks/launch.sh", commands[0]["command"])
            self.assertTrue(commands[0]["command"].rstrip().endswith("hook " + event))

    def test_session_start_exits_zero_with_fixture_input(self):
        _shim(self.bin, "python3", self.record)
        self.assertEqual(self.run_hook("session-start").returncode, 0)

    def test_capture_events_print_nothing(self):
        _shim(self.bin, "python3", self.record)
        for event, stdin in (("pre-compact", FIXTURE), ("session-end", "{not json"),
                             ("pre-compact", "")):
            done = self.run_hook(event, stdin=stdin)
            self.assertEqual(done.returncode, 0)
            self.assertEqual(done.stdout, b"")

    def test_finds_python3(self):
        _shim(self.bin, "python3", self.record)
        _shim(self.bin, "python", self.record)
        done = self.run_command()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.recorded(), ["python3 -I", "python3 -I"])

    def test_finds_python_without_python3(self):
        _shim(self.bin, "python", self.record)
        self.assertEqual(self.run_hook("pre-compact").returncode, 0)
        self.assertEqual(self.recorded(), ["python -I", "python -I"])

    def test_finds_py_launcher(self):
        _shim(self.bin, "py", self.record, drop_dash3=True)
        done = self.run_hook("pre-compact")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.recorded(), ["py -I", "py -I"])
        self.assertEqual(done.stdout, b"")

    def test_too_old_interpreter_is_skipped(self):
        _shim(self.bin, "python3", self.record, fail_checks=True)
        _shim(self.bin, "python", self.record)
        self.assertEqual(self.run_hook("pre-compact").returncode, 0)
        names = self.recorded()
        self.assertEqual(names[0], "python3 -I")
        self.assertEqual(names[-1], "python -I")

    def test_no_interpreter(self):
        done = self.run_hook("session-start")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(len(done.stdout.decode("utf-8").splitlines()), 1)
        done = self.run_hook("pre-compact")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")

    def test_the_inactivity_notice_honors_the_disable_and_worker_guards(self):
        for name, value in (("CLAUDALYST_DISABLE", "1"), ("CLAUDALYST_DISABLE", "TRUE"),
                            ("CLAUDALYST_WORKER", "1")):
            with self.subTest(guard=name, value=value):
                done = run_launcher(["hook", "session-start"], FIXTURE,
                                    self.env(**{name: value}), cwd=self.work)
                self.assertEqual((done.returncode, done.stdout), (0, b""))
        for value in ("0", "false", "False", ""):
            with self.subTest(disable=value):
                done = self.run_hook("session-start", CLAUDALYST_DISABLE=value)
                self.assertEqual(len(done.stdout.decode("utf-8").splitlines()), 1)

    def run_command(self, root=ROOT, **extra):
        return run_launcher(["status"], "", self.env(**extra), root=root, cwd=self.work)

    def test_a_command_without_python_fails(self):
        done = self.run_command()
        self.assertNotEqual(done.returncode, 0)
        self.assertTrue(done.stdout.decode("utf-8").startswith("claudalyst: "))

    def test_a_command_without_its_entry_script_fails_but_a_hook_does_not(self):
        _shim(self.bin, "python3", self.record)
        plug = self.tmp / "plug"
        (plug / "hooks").mkdir(parents=True)
        shutil.copy(str(ROOT / "hooks" / "launch.sh"), str(plug / "hooks" / "launch.sh"))
        self.assertNotEqual(self.run_command(root=plug).returncode, 0)
        self.assertEqual(self.run_hook("pre-compact", root=plug).returncode, 0)

    def test_disabled_prints_nothing(self):
        _shim(self.bin, "python3", self.record)
        done = self.run_hook("session-start", CLAUDALYST_DISABLE="1")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")

    def test_bare_name_from_inside_hooks_folder_exits_zero(self):
        _shim(self.bin, "python3", self.record)
        done = subprocess.run(
            ["/bin/sh", "launch.sh", "hook", "pre-compact"], input=b"",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(),
            cwd=str(ROOT / "hooks"), timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")

    def test_bare_name_from_inside_hooks_folder_finds_the_entry_script(self):
        _shim(self.bin, "python3", self.record)
        done = subprocess.run(
            ["/bin/sh", "launch.sh", "status"], input=b"",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env(),
            cwd=str(ROOT / "hooks"), timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_a_cdpath_does_not_change_the_resolved_root(self):
        _shim(self.bin, "python3", self.record)
        done = subprocess.run(
            ["/bin/sh", "hooks/launch.sh", "status"], input=b"",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=self.env(CDPATH=str(ROOT)), cwd=str(ROOT), timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_worker_run_prints_nothing(self):
        _shim(self.bin, "python3", self.record)
        done = self.run_hook("session-start", CLAUDALYST_WORKER="1")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")

    def test_launcher_with_space_and_unicode_in_paths(self):
        _shim(self.bin, "python3", self.record)
        plug = self.tmp / "plug in ü"
        shutil.copytree(str(ROOT / "hooks"), str(plug / "hooks"))
        shutil.copytree(str(ROOT / "claudalyst"), str(plug / "claudalyst"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        repo = self.tmp / "repo ü x"
        repo.mkdir()
        for event in ("session-start", "pre-compact"):
            done = self.run_hook(event, root=plug, cwd=repo)
            self.assertEqual(done.returncode, 0)
            if event != "session-start":
                self.assertEqual(done.stdout, b"")
        self.assertIn("python3 -I", self.recorded())


class TestHookMain(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(make_dir("claudalyst-main-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        (self.tmp / "bin").mkdir()
        (self.tmp / "work").mkdir()
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(str(self.tmp / "work"))
        patcher = mock.patch.dict(os.environ, {"PATH": str(self.tmp / "bin")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.spawned = []
        spawn_patch = mock.patch.object(
            hook, "spawn_detached",
            lambda *a, **k: self.spawned.append((a, k)) or 1)
        spawn_patch.start()
        self.addCleanup(spawn_patch.stop)

    def run_main(self, event, stdin, env):
        env = dict(env, PATH=str(self.tmp / "bin"))
        out = io.StringIO()
        rc = hook.main(event, io.StringIO(stdin), out, env)
        return rc, out.getvalue()

    def test_handlers_cover_all_events(self):
        for event in EVENTS:
            self.assertIn(event, hook.HANDLERS)

    def test_handler_exception_is_swallowed(self):
        with temp_env() as te:
            def boom(payload, ctx):
                raise RuntimeError("detail-from-the-message")
            with mock.patch.dict(hook.HANDLERS, {"pre-compact": boom}):
                rc, out = self.run_main("pre-compact", FIXTURE, te.env)
            self.assertEqual(rc, 0)
            self.assertEqual(out, "")
            lines = (te.paths.logs / "claudalyst.log").read_text(
                encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["event"], "hook-error")
            self.assertNotIn("detail-from-the-message", lines[0])

    def test_a_purge_in_progress_stops_the_hook_before_it_creates_anything(self):
        with temp_env() as te:
            te.paths.purging.write_text("x", encoding="utf-8")
            ran = []
            for folder in (te.paths.logs, te.paths.locks):
                folder.rmdir()
            with mock.patch.dict(hook.HANDLERS, {"pre-compact": lambda p, c: ran.append(1) or ""}):
                rc, out = self.run_main("pre-compact", FIXTURE, te.env)
            self.assertEqual((rc, out, ran), (0, "", []))
            self.assertFalse(te.paths.logs.exists())
            self.assertFalse(te.paths.locks.exists())

    def test_only_session_start_text_is_printed(self):
        with temp_env() as te:
            def handler(payload, ctx):
                return "context"
            with mock.patch.dict(hook.HANDLERS, {"pre-compact": handler,
                                                 "session-start": handler}):
                self.assertEqual(self.run_main("pre-compact", FIXTURE, te.env)[1], "")
                self.assertEqual(self.run_main("session-start", FIXTURE, te.env)[1],
                                 "context")

    def test_session_start_output_is_capped(self):
        with temp_env() as te:
            with mock.patch.dict(hook.HANDLERS,
                                 {"session-start": lambda p, c: "x" * 50000}):
                _, out = self.run_main("session-start", FIXTURE, te.env)
            self.assertLessEqual(len(out), 10000)

    def test_unknown_event_and_bad_input(self):
        with temp_env() as te:
            for stdin in ("", "[1,2", "[]", "null"):
                self.assertEqual(self.run_main("session-start", stdin, te.env), (0, ""))
            self.assertEqual(self.run_main("nonsense", FIXTURE, te.env), (0, ""))

    def test_spawn_is_injected_into_the_context(self):
        with temp_env() as te:
            def handler(payload, ctx):
                ctx.spawn(["x"], {}, ctx.paths.worker_cwd, ctx.paths.logs / "w.log")
                return ""
            with mock.patch.dict(hook.HANDLERS, {"pre-compact": handler}):
                self.assertEqual(self.run_main("pre-compact", FIXTURE, te.env), (0, ""))
            self.assertEqual(len(self.spawned), 1)

    def test_home_comes_from_the_passed_env(self):
        with temp_env() as te:
            seen = []
            def handler(payload, ctx):
                seen.append(ctx.home)
                return ""
            other = self.tmp / "other-home"
            with mock.patch.dict(hook.HANDLERS, {"pre-compact": handler}):
                self.run_main("pre-compact", FIXTURE, dict(te.env, HOME=str(other)))
            self.assertEqual(seen, [other])

    def test_disabled_and_worker_do_nothing(self):
        with temp_env() as te:
            handler = mock.Mock(return_value="context")
            absent = te.home / "no-store"
            with mock.patch.dict(hook.HANDLERS, {"session-start": handler}):
                for key in ("CLAUDALYST_DISABLE", "CLAUDALYST_WORKER"):
                    env = dict(te.env, CLAUDALYST_HOME=str(absent), **{key: "1"})
                    self.assertEqual(self.run_main("session-start", FIXTURE, env),
                                     (0, ""))
            handler.assert_not_called()
            self.assertFalse(absent.exists())


if __name__ == "__main__":
    unittest.main()
