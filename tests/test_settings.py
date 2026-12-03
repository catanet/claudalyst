"""The `config`, `config set` and `init` commands."""

import io
import json
import sqlite3
import unittest
from typing import Any, Dict, Optional, Tuple
from unittest import mock

from claudalyst import cli, db, settings
from claudalyst.config import CHOICES, INITIALIZED, load_config
from claudalyst.locks import Lock
from tests.helpers import fake_repo, temp_env


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class _NoRead(io.StringIO):
    """A pipe-like input that must never be read."""

    def isatty(self) -> bool:
        return False

    def readline(self, size: Optional[int] = -1) -> str:
        raise AssertionError("read without a terminal")


class SettingsCase(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.config = self.env.paths.config

    def run_cli(self, *argv: str, stdin: Optional[io.StringIO] = None) -> Tuple[int, str]:
        out = io.StringIO()
        rc = cli.main(list(argv), self.env.env, out, stdin if stdin is not None else _NoRead())
        return rc, out.getvalue()

    def stored(self) -> Dict[str, Any]:
        """The file's keys other than the initialized flag."""
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data.pop(INITIALIZED, None)
        return data

    def initialized(self) -> bool:
        return settings.initialized(self.config)

    def effective(self, key: str) -> Any:
        return getattr(load_config(self.config), key)


class ConfigShowTest(SettingsCase):
    def test_help_lists_settable_keys_without_disclosing_saved_values(self):
        private_model = "my-private-model-name"
        self.config.write_text(json.dumps({"screen_model": private_model}), encoding="utf-8")
        rc, out = self.run_cli("config", "--help")
        self.assertEqual(rc, 0)
        keys = {line.split()[0] for line in out.splitlines() if line.strip()}
        self.assertFalse(settings.SETTABLE.keys() - keys)
        self.assertNotIn(private_model, out)

    def test_lists_each_setting_with_its_value_and_choices(self):
        rc, out = self.run_cli("config")
        self.assertEqual(rc, 0)
        for key, choices in CHOICES.items():
            [line] = [x for x in out.splitlines() if x.startswith(key)]
            self.assertIn(getattr(load_config(self.config), key), line)
            for choice in choices:
                self.assertIn(choice, line)

    def test_shows_the_value_in_effect(self):
        self.config.write_text(json.dumps({"git_exclude": "off"}), encoding="utf-8")
        [line] = [x for x in self.run_cli("config")[1].splitlines()
                  if x.startswith("git_exclude")]
        self.assertRegex(line, r"git_exclude\s*=\s*off")

    def test_takes_no_arguments_and_changes_nothing(self):
        self.assertEqual(self.run_cli("config", "bogus")[0], 2)
        self.run_cli("config")
        self.assertFalse(self.config.exists())
        self.assertFalse(self.initialized())


class ConfigSetTest(SettingsCase):
    def test_integer_settings_follow_the_loader_ranges(self):
        from claudalyst.config import RANGES
        for key, (low, high) in RANGES.items():
            for value in (low, high):
                self.assertIsNone(settings.check(key, str(value)))
            self.assertEqual(settings.check(key, str(high + 1)), "bad-value")

    def test_writes_the_key_and_keeps_every_other_one(self):
        self.config.write_text(json.dumps({"max_workers": 1, "future_key": [1, {"a": 2}]}),
                               encoding="utf-8")
        self.assertEqual(self.run_cli("config", "set", "shared_edits", "global")[0], 0)
        self.assertEqual(self.stored(), {"max_workers": 1, "future_key": [1, {"a": 2}],
                                         "shared_edits": "global"})
        self.run_cli("config", "set", "git_exclude", "off")
        self.assertEqual(self.effective("shared_edits"), "global")
        self.assertEqual(self.effective("git_exclude"), "off")

    def test_creates_the_file_and_leaves_no_temporary_one(self):
        self.assertEqual(self.run_cli("config", "set", "edits_confirm", "no")[0], 0)
        self.assertEqual(self.stored(), {"edits_confirm": "no"})
        self.assertEqual([p.name for p in self.config.parent.glob("config.json*")],
                         ["config.json"])

    def test_every_choice_of_every_setting_is_accepted(self):
        for key, choices in CHOICES.items():
            for choice in choices:
                with self.subTest(key=key, choice=choice):
                    self.assertEqual(self.run_cli("config", "set", key, choice)[0], 0)
                    self.assertEqual(self.effective(key), choice)

    def test_a_held_lock_refuses_the_change_until_it_is_released(self):
        lock = Lock(self.env.paths.locks / settings.LOCK_NAME, 60.0)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        with mock.patch.object(settings, "LOCK_WAIT_S", 0.1):
            self.assertEqual(self.run_cli("config", "set", "shared_edits", "global"),
                             (1, "claudalyst: store-busy\n"))
            self.assertFalse(self.config.exists())
            lock.release()
            self.assertEqual(self.run_cli("config", "set", "shared_edits", "global")[0], 0)
        self.assertEqual(self.effective("shared_edits"), "global")

    def test_marks_the_store_initialized(self):
        self.assertFalse(self.initialized())
        self.run_cli("config", "set", "git_exclude", "on")
        self.assertTrue(self.initialized())

    def test_a_store_marked_in_its_database_stays_initialized_after_the_upgrade(self):
        conn = self.env.conn()
        self.addCleanup(conn.close)
        self.assertFalse(self.initialized())
        self.assertFalse(self.config.exists())
        db.meta_set(conn, INITIALIZED, "1")  # where an older store recorded it
        self.config.write_text(json.dumps({"git_exclude": "off"}), encoding="utf-8")
        self.assertTrue(self.initialized())
        data = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual((data.get(INITIALIZED), data.get("git_exclude")), (True, "off"))

    def test_the_setting_and_the_initialized_flag_are_written_together(self):
        with mock.patch.object(settings, "atomic_write_text", side_effect=OSError(28, "full")):
            self.assertEqual(self.run_cli("config", "set", "git_exclude", "off")[0], 1)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.initialized())
        self.assertEqual(self.run_cli("config", "set", "git_exclude", "off")[0], 0)
        self.assertEqual(self.effective("git_exclude"), "off")
        self.assertTrue(self.initialized())

    def test_a_busy_store_does_not_fail_a_written_setting(self):
        busy = sqlite3.OperationalError("database is locked")
        with mock.patch.object(db, "meta_set", side_effect=busy):
            self.assertEqual(self.run_cli("config", "set", "git_exclude", "off"),
                             (0, "set git_exclude off\n"))
            self.assertEqual(self.run_cli("init", stdin=_Terminal("global\n"))[0], 0)
        self.assertEqual(self.effective("git_exclude"), "off")
        self.assertEqual(self.effective("shared_edits"), CHOICES["shared_edits"][0])
        self.assertTrue(self.initialized())

    def test_refuses_an_unknown_key_or_a_bad_value_and_changes_nothing(self):
        cases = [("nonsense", "x", "unknown-key"), ("max_workers", "0", "bad-value"),
                 ("shared_edits", "maybe", "bad-value"), ("shared_edits", "Local", "bad-value"),
                 ("git_exclude", "", "bad-value")]
        for key, value, code in cases:
            with self.subTest(key=key, value=value):
                self.assertEqual(self.run_cli("config", "set", key, value),
                                 (1, "claudalyst: %s\n" % code))
        self.assertFalse(self.config.exists())
        self.assertFalse(self.initialized())

    def test_wrong_argument_counts_are_usage_errors(self):
        for argv in (["config", "set"], ["config", "set", "shared_edits"],
                     ["config", "set", "shared_edits", "local", "x"], ["config", "other"],
                     ["config", "set", "-x", "local"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 2)

    def test_a_lock_taken_over_during_the_change_leaves_the_file_alone(self):
        self.config.write_text(json.dumps({"git_exclude": "off"}), encoding="utf-8")
        before = self.config.read_bytes()
        lock_path = self.env.paths.locks / settings.LOCK_NAME
        real = settings._read

        def read_then_lose_the_lock(path):
            data = real(path)
            lock_path.write_text(json.dumps({"host": "elsewhere", "pid": 1, "time": 1e12,
                                             "token": "another"}), encoding="utf-8")
            return data

        with mock.patch.object(settings, "_read", read_then_lose_the_lock):
            self.assertEqual(settings.write(self.config, {"git_exclude": "on"}, lock_path),
                             "store-busy")
        self.assertEqual(self.config.read_bytes(), before)

    def test_an_unreadable_file_keeps_an_initialized_flag_from_the_database(self):
        conn = self.env.conn()
        self.addCleanup(conn.close)
        db.meta_set(conn, INITIALIZED, "1")
        self.config.write_text("{not json", encoding="utf-8")
        self.assertTrue(self.initialized())
        self.assertEqual(self.config.read_text(encoding="utf-8"), "{not json")

    def test_an_unreadable_file_is_refused_and_left_as_it_is(self):
        lock_path = self.env.paths.locks / settings.LOCK_NAME
        for text in ("{not json", "[1, 2]", "[" * 100000):  # the last nests past the parser
            with self.subTest(text=text[:10]):
                self.config.write_text(text, encoding="utf-8")
                self.assertEqual(self.run_cli("config", "set", "shared_edits", "global"),
                                 (1, "claudalyst: config-unreadable\n"))
                self.assertEqual(settings.write(self.config, {"shared_edits": "global"},
                                                lock_path), "config-unreadable")
                self.assertEqual(self.config.read_text(encoding="utf-8"), text)
                self.assertFalse(self.initialized())
                lock = Lock(lock_path, settings.LOCK_STALE_S)
                self.assertTrue(lock.acquire())  # the refused change let the lock go
                lock.release()


class InitTest(SettingsCase):
    def test_without_a_terminal_it_prints_the_choices_and_changes_no_setting(self):
        rc, out = self.run_cli("init", stdin=_NoRead())
        self.assertEqual(rc, 0)
        for key, choices in CHOICES.items():
            self.assertIn(key, out)
            for choice in choices:
                self.assertIn(choice, out)
        self.assertIn("config set", out)
        self.assertEqual(self.stored(), {})
        self.assertTrue(self.initialized())

    def test_a_piped_output_does_not_consume_terminal_input(self):
        stdin = _Terminal("global\n")
        self.assertEqual(self.run_cli("init", stdin=stdin)[0], 0)
        self.assertEqual(stdin.tell(), 0)
        self.assertEqual(self.stored(), {})

    def test_interactive_setup_applies_all_answers_together(self):
        from claudalyst.app.ui import ScriptedUi, Ui
        answers = ["global", "propose", "immediate", "off", "use", "8", False]
        project = fake_repo(self.env.home / "project")
        with mock.patch.object(cli, "_cwd", return_value=str(project)), \
                mock.patch.object(Ui, "for_streams", return_value=ScriptedUi(answers)):
            self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.effective("hourly_job_budget"), 8)
        self.assertEqual(self.effective("shared_edits"), "global")
        self.assertEqual(self.effective("credits"), "use")

    def test_canceling_setup_before_the_last_choice_keeps_existing_settings(self):
        from claudalyst.app.ui import ScriptedUi, Ui
        self.config.write_text(json.dumps({"max_workers": 1}), encoding="utf-8")
        with mock.patch.object(Ui, "for_streams", return_value=ScriptedUi(["global"])):
            self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.stored(), {"max_workers": 1})

    def test_takes_no_arguments(self):
        self.assertEqual(self.run_cli("init", "now")[0], 2)


if __name__ == "__main__":
    unittest.main()
