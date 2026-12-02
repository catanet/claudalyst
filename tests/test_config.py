import errno
import json
import unittest
from pathlib import Path
from unittest import mock

from claudalyst.config import (CHOICES, LIMIT_RANGE, RANGES, Config, Limits, disabled,
                               load_config, read_config)
from claudalyst.schemas import MAX_CANDIDATES
from tests.helpers import make_dir, temp_env


class ConfigTests(unittest.TestCase):
    def setUp(self):
        sealed = temp_env()
        self.home = sealed.__enter__().home
        self.addCleanup(sealed.__exit__, None, None, None)

    def _config_file(self) -> Path:
        """A config path in its own folder under the sealed home, so logs never mix."""
        return make_dir(parent=self.home) / "config.json"

    def _load(self, text):
        f = self._config_file()
        if text is not None:
            f.write_text(text, encoding="utf-8")
        return load_config(f)

    def test_missing_or_bad_config_gives_defaults(self):
        self.assertEqual(self._load(None), Config())
        self.assertEqual(self._load("{not json"), Config())
        self.assertEqual(self._load("[1, 2]"), Config())
        self.assertEqual(self._load("[" * 100000), Config())  # nests past the parser
        got = self._load(json.dumps({"hourly_job_budget": "x"}))
        self.assertEqual(got.hourly_job_budget, Config().hourly_job_budget)

    def test_a_failed_read_is_not_the_default_configuration(self):
        f = self._config_file()
        self.assertEqual(read_config(f), Config())  # no file: the defaults are the choice
        f.write_text(json.dumps({"git_exclude": "off"}), encoding="utf-8")
        with mock.patch("builtins.open", side_effect=OSError(errno.EIO, "I/O error")):
            self.assertIsNone(read_config(f))
            self.assertEqual(load_config(f), Config())
        self.assertEqual(read_config(f), load_config(f))

    def test_a_file_that_does_not_parse_gives_the_defaults(self):
        f = self._config_file()
        for text in ("{not json", "[1, 2]", "\ufeff{}"):
            f.write_text(text, encoding="utf-8")
            self.assertEqual((read_config(f), load_config(f)), (Config(), Config()))

    def test_strict_read_requires_a_valid_settings_object(self):
        f = self._config_file()
        self.assertEqual(read_config(f, strict=True), Config())
        for data in (b"\xff", b'{"exclude_globs":', b"[]", b"null",
                     b'{"exclude_globs":NaN}', b'{"exclude_globs":["private/*",3]}',
                     b'{"exclude_globs":["private/*"],"exclude_globs":[]}'):
            with self.subTest(data=data):
                f.write_bytes(data)
                self.assertIsNone(read_config(f, strict=True))
        f.write_text(json.dumps({"exclude_globs": ["private/*"]}), encoding="utf-8")
        cfg = read_config(f, strict=True)
        assert cfg is not None
        self.assertEqual(cfg.exclude_globs, ("private/*",))

    def test_config_overrides_apply(self):
        got = self._load(json.dumps({"hourly_job_budget": 3, "limits": {"reply": 50}}))
        self.assertEqual(got.hourly_job_budget, 3)
        self.assertEqual(got.limits.reply, 50)
        self.assertEqual(got.limits.command, Limits().command)

    def test_wrong_types_and_unknown_keys_fall_back(self):
        got = self._load(json.dumps({
            "hourly_job_budget": True, "trigger_test": "yes", "screen_model": 5,
            "exclude_globs": ["a/*", 3], "limits": {"reply": "x"}, "bogus": 1,
        }))
        d = Config()
        self.assertEqual(got.hourly_job_budget, d.hourly_job_budget)
        self.assertEqual(got.trigger_test, d.trigger_test)
        self.assertEqual(got.screen_model, d.screen_model)
        self.assertEqual(got.exclude_globs, d.exclude_globs)
        self.assertEqual(got.limits, d.limits)

    def test_integers_outside_their_range_fall_back_to_the_default(self):
        for key, (low, high) in RANGES.items():
            default = getattr(Config(), key)
            self.assertTrue(low <= default <= high, key)
            for value in (low, high):
                self.assertEqual(getattr(self._load(json.dumps({key: value})), key), value)
            for value in (low - 1, high + 1, -(10 ** 9), 10 ** 9):
                self.assertEqual(getattr(self._load(json.dumps({key: value})), key), default,
                                 (key, value))

    def test_the_review_found_unbounded_keys_are_bounded(self):
        cases = {"max_skills_per_repo": (-1, 0, 31), "candidates_elsewhere_max": (-1, 21, 99),
                 "readme_chars": (-1, 2001, 5000), "user_rule_budget": (-1, 0, 8001),
                 "repo_rule_budget": (-1, 0, 8001)}
        for key, bad in cases.items():
            for value in bad:
                with self.subTest(key=key, value=value):
                    self.assertEqual(getattr(self._load(json.dumps({key: value})), key),
                                     getattr(Config(), key))

    def test_enumeration_settings_take_only_their_choices(self):
        for key, choices in CHOICES.items():
            self.assertIn(getattr(Config(), key), choices, key)
            for value in choices:
                with self.subTest(key=key, value=value):
                    self.assertEqual(getattr(self._load(json.dumps({key: value})), key), value)
            for value in ("", "Local", "maybe", 1, True, None, ["local"]):
                with self.subTest(key=key, bad=value):
                    self.assertEqual(getattr(self._load(json.dumps({key: value})), key),
                                     getattr(Config(), key))

    def test_an_invalid_enumeration_value_is_logged(self):
        f = self._config_file()
        f.write_text(json.dumps({"git_exclude": "sometimes"}), encoding="utf-8")
        load_config(f)
        lines = (f.parent / "logs" / "claudalyst.log").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual([r["key"] for r in map(json.loads, lines)
                          if r["event"] == "config-invalid"], ["git_exclude"])

    def test_limits_are_ranged_too(self):
        low, high = LIMIT_RANGE
        for key in Limits.__dataclass_fields__:
            default = getattr(Limits(), key)
            got = self._load(json.dumps({"limits": {key: low - 1}})).limits
            self.assertEqual(getattr(got, key), default, key)
            got = self._load(json.dumps({"limits": {key: high + 1}})).limits
            self.assertEqual(getattr(got, key), default, key)

    def test_hard_ceilings_hold_whatever_the_file_says(self):
        got = self._load(json.dumps({"max_workers": 3, "candidate_cap": MAX_CANDIDATES + 1}))
        self.assertLessEqual(got.max_workers, 2)
        self.assertLessEqual(got.candidate_cap, MAX_CANDIDATES)
        self.assertGreaterEqual(self._load(json.dumps({"max_workers": 0})).max_workers, 1)

    def test_an_out_of_range_value_is_logged(self):
        f = self._config_file()
        f.write_text(json.dumps({"max_workers": 9}), encoding="utf-8")
        load_config(f)
        lines = (f.parent / "logs" / "claudalyst.log").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual([r["key"] for r in map(json.loads, lines)
                          if r["event"] == "config-invalid"], ["max_workers"])

    def test_exclude_globs_become_tuple(self):
        got = self._load(json.dumps({"exclude_globs": ["a/*", "b"]}))
        self.assertEqual(got.exclude_globs, ("a/*", "b"))

    def test_prefix_is_hyphen_joined_words_ending_in_a_hyphen(self):
        for good in ("learned-", "my-team-", "a1-", "p" * 15 + "-"):
            with self.subTest(prefix=good):
                self.assertEqual(self._load(json.dumps({"prefix": good})).prefix, good)
        for bad in ("learned", "-x-", "a--", "Up-", "a_b-", "../", "", "-", "p" * 16 + "-",
                    "a b-", "a-\n", 5):
            with self.subTest(prefix=bad):
                self.assertEqual(self._load(json.dumps({"prefix": bad})).prefix, Config().prefix)

    def prefix_log(self, prefix):
        f = self._config_file()
        f.write_text(json.dumps({"prefix": prefix}), encoding="utf-8")
        load_config(f)
        log_file = f.parent / "logs" / "claudalyst.log"
        if not log_file.exists():
            return []
        lines = log_file.read_text(encoding="utf-8").splitlines()
        return [r for r in map(json.loads, lines) if r.get("key") == "prefix"]

    def test_an_invalid_prefix_is_logged_and_a_valid_one_is_not(self):
        self.assertNotEqual(self.prefix_log("../"), [])
        self.assertEqual(self.prefix_log("team-"), [])

    def test_disabled_env(self):
        self.assertTrue(disabled({"CLAUDALYST_DISABLE": "1"}))
        self.assertFalse(disabled({}))


if __name__ == "__main__":
    unittest.main()
