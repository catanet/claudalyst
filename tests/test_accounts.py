"""Account resolution and the worker environment."""

import os
import unittest
from pathlib import Path

from claudalyst import accounts
from tests.helpers import temp_env


def transcript_in(root: Path, slug: str = "proj-slug", name: str = "abc.jsonl") -> str:
    return str(root / "projects" / slug / name)


class AccountsTest(unittest.TestCase):
    def setUp(self):
        sealed = temp_env()
        self.home = sealed.__enter__().home
        self.addCleanup(sealed.__exit__, None, None, None)
        self.default_root = self.home / ".claude"
        self.other_root = self.home / "acct-two"

    def test_dir_option_names_a_folder_in_home_or_a_path(self):
        named = self.home / ".claude-work"
        named.mkdir()
        (self.home / "work/.claude-b").mkdir(parents=True)
        for value in ("claude-work", ".claude-work", "~/.claude-work", str(named), str(named) + "/"):
            self.assertEqual(accounts.named_config_dir(value, self.home), str(named), value)
        self.assertEqual(accounts.named_config_dir("~/work/.claude-b", self.home), str(self.home / "work/.claude-b"))
        for value in ("", "claude-b", "~/missing", str(self.home / "missing")):
            self.assertIsNone(accounts.named_config_dir(value, self.home), value)

    def test_env_var_wins(self):
        other = self.home / "acct-three"
        for scrub in ("1", ""):
            env = {"CLAUDE_CONFIG_DIR": str(self.other_root) + "/../acct-two/",
                   "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": scrub}
            account = accounts.resolve_account(env, transcript_in(other), self.home)
            self.assertEqual(account.key, str(self.other_root), scrub)
            self.assertIsNone(account.worker_config_dir)
            self.assertIsNone(account.skip_reason)

    def test_env_var_default_folder_is_default_key(self):
        env = {"CLAUDE_CONFIG_DIR": str(self.default_root) + os.sep}
        account = accounts.resolve_account(env, None, self.home)
        self.assertEqual(account.key, accounts.DEFAULT)
        self.assertIsNone(account.worker_config_dir)

    def test_scrubbed_default_root_stays_unset(self):
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        account = accounts.resolve_account(env, transcript_in(self.default_root), self.home)
        self.assertEqual(account.key, accounts.DEFAULT)
        self.assertIsNone(account.skip_reason)
        self.assertNotIn("CLAUDE_CONFIG_DIR", accounts.worker_env(env, account))

    def test_scrubbed_other_root_is_set(self):
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        account = accounts.resolve_account(env, transcript_in(self.other_root), self.home)
        self.assertEqual(account.key, str(self.other_root))
        self.assertEqual(account.worker_config_dir, str(self.other_root))
        self.assertEqual(accounts.worker_env(env, account)["CLAUDE_CONFIG_DIR"],
                         str(self.other_root))

    def test_scrubbed_unknown_root_skips(self):
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        for path in (None, "", "/not/a/transcript.jsonl"):
            account = accounts.resolve_account(env, path, self.home)
            self.assertTrue(account.skip_reason)
            self.assertIsNone(account.worker_config_dir)

    def test_unscrubbed_unset_other_root_is_keyed_by_the_transcript_root(self):
        path = transcript_in(self.other_root)
        account = accounts.resolve_account({}, path, self.home)
        self.assertEqual(account.key, str(self.other_root))
        self.assertIsNone(account.skip_reason)
        # the worker runs under the login the account is keyed by, not the default one
        self.assertEqual(account.worker_config_dir, str(self.other_root))
        self.assertEqual(accounts.worker_env({}, account)["CLAUDE_CONFIG_DIR"],
                         str(self.other_root))
        # the scrubbed session gets the same key, with the folder set
        scrubbed = accounts.resolve_account(
            {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, path, self.home)
        self.assertEqual(scrubbed.key, account.key)
        self.assertEqual(scrubbed.worker_config_dir, str(self.other_root))

    def test_scrub_flag_spellings(self):
        # Only a scrubbed session without a usable transcript root is a skip.
        for value in ("1", "true", "TRUE", "Yes", " on ", "On\n"):
            account = accounts.resolve_account(
                {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": value}, None, self.home)
            self.assertEqual(account.skip_reason, "account-unknown", value)
        for value in ("0", "", "no", "false"):
            account = accounts.resolve_account(
                {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": value}, None, self.home)
            self.assertIsNone(account.skip_reason, value)
            self.assertEqual(account.key, accounts.DEFAULT, value)

    def test_empty_env_var_is_absent(self):
        env = {"CLAUDE_CONFIG_DIR": ""}
        account = accounts.resolve_account(env, None, self.home)
        self.assertEqual(account.key, accounts.DEFAULT)
        self.assertIsNone(account.skip_reason)
        scrubbed = dict(env, CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1")
        self.assertEqual(
            accounts.resolve_account(scrubbed, None, self.home).skip_reason,
            "account-unknown")

    def test_env_var_not_absolute_skips(self):
        for value in ("relative/dir", "./x", "~/.claude-two", "~"):
            env = {"CLAUDE_CONFIG_DIR": value}
            account = accounts.resolve_account(
                env, transcript_in(self.default_root), self.home)
            self.assertEqual(account.skip_reason, "account-unknown", value)
            self.assertIsNone(account.worker_config_dir)

    def test_whitespace_only_env_var_skips(self):
        for value in (" ", "\t"):
            env = {"CLAUDE_CONFIG_DIR": value}
            account = accounts.resolve_account(env, transcript_in(self.other_root), self.home)
            self.assertEqual(account.skip_reason, "account-unknown")
            self.assertFalse(accounts.from_transcript(env))

    def test_worker_env_pins_the_store_root_when_given(self):
        account = accounts.Account(accounts.DEFAULT, None, None)
        env = {"CLAUDALYST_HOME": "relative/elsewhere"}
        self.assertEqual(accounts.worker_env(env, account, self.home / "store")[
            "CLAUDALYST_HOME"], str(self.home / "store"))
        self.assertEqual(accounts.worker_env(env, account)["CLAUDALYST_HOME"],
                         "relative/elsewhere")

    def test_shell_account_follows_the_shells_own_environment(self):
        other = str(self.other_root)
        cases = [({}, accounts.DEFAULT), ({"CLAUDE_CONFIG_DIR": other}, other),
                 ({"CLAUDE_CONFIG_DIR": str(self.default_root)}, accounts.DEFAULT)]
        for env, key in cases:
            shell = accounts.shell_account(env, self.home)
            assert shell is not None
            self.assertEqual((shell.key, shell.skip_reason), (key, None), env)
        # scrubbed without the variable: the shell cannot tell
        self.assertIsNone(accounts.shell_account(
            {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, self.home))
        bad = accounts.shell_account({"CLAUDE_CONFIG_DIR": "rel"}, self.home)
        assert bad is not None
        self.assertEqual(bad.skip_reason, "account-unknown")

    def test_env_var_with_surrounding_whitespace_skips(self):
        office = str(self.home / "office")
        exact = accounts.resolve_account({"CLAUDE_CONFIG_DIR": office}, None, self.home)
        self.assertEqual(exact.key, office)
        for value in (office + " ", " " + office, office + "\t", office + "\n"):
            account = accounts.resolve_account(
                {"CLAUDE_CONFIG_DIR": value}, transcript_in(self.default_root), self.home)
            self.assertEqual(account.skip_reason, "account-unknown", repr(value))
            self.assertIsNone(account.worker_config_dir)

    def test_relative_transcript_path_has_no_root(self):
        self.assertIsNone(accounts.config_root_from_transcript(
            "acct/projects/slug/f.jsonl"))
        self.assertIsNone(accounts.config_root_from_transcript(
            "/projects/slug/f.jsonl"))
        self.assertEqual(accounts.config_root_from_transcript(
            "/acct/projects/slug/f.jsonl"), os.path.abspath("/acct"))
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        for path in ("acct/projects/slug/f.jsonl", "/projects/slug/f.jsonl"):
            self.assertEqual(
                accounts.resolve_account(env, path, self.home).skip_reason,
                "account-unknown")

    @unittest.skipIf(os.name == "nt", "leading double slash is POSIX-specific")
    def test_double_leading_slash_is_one_key(self):
        single = str(self.other_root)
        double = "/" + single
        self.assertEqual(
            accounts.resolve_account({"CLAUDE_CONFIG_DIR": double}, None, self.home).key,
            single)
        self.assertEqual(
            accounts.config_root_from_transcript(double + "/projects/s/f.jsonl"), single)
        default_double = "/" + str(self.default_root)
        self.assertEqual(
            accounts.resolve_account(
                {"CLAUDE_CONFIG_DIR": default_double}, None, self.home).key,
            accounts.DEFAULT)
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        account = accounts.resolve_account(
            env, default_double + "/projects/s/f.jsonl", self.home)
        self.assertEqual(account.key, accounts.DEFAULT)
        self.assertIsNone(account.worker_config_dir)

    def test_variable_and_scrubbed_routes_give_same_key(self):
        via_var = accounts.resolve_account(
            {"CLAUDE_CONFIG_DIR": str(self.other_root)}, None, self.home)
        via_scrub = accounts.resolve_account(
            {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"},
            transcript_in(self.other_root), self.home)
        self.assertEqual(via_var.key, via_scrub.key)
        self.assertEqual(via_scrub.worker_config_dir, via_var.key)

    def test_unscrubbed_unset_default_cases(self):
        for path in (None, transcript_in(self.default_root)):
            account = accounts.resolve_account({}, path, self.home)
            self.assertEqual(account.key, accounts.DEFAULT)
            self.assertIsNone(account.worker_config_dir)

    def test_empty_env_var_counts_as_unset(self):
        env = {"CLAUDE_CONFIG_DIR": "", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        account = accounts.resolve_account(env, None, self.home)
        self.assertTrue(account.skip_reason)

    def test_links_are_not_resolved(self):
        shared = self.home / "shared"
        (shared / "projects" / "proj-slug").mkdir(parents=True)
        link = self.home / "linked-acct"
        try:
            link.symlink_to(shared, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        path = transcript_in(link)
        self.assertEqual(accounts.config_root_from_transcript(path), str(link))
        env = {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
        account = accounts.resolve_account(env, path, self.home)
        self.assertEqual(account.key, str(link))
        self.assertNotEqual(account.key, str(shared))

    def test_config_root_from_transcript_shapes(self):
        self.assertEqual(
            accounts.config_root_from_transcript(transcript_in(self.other_root)),
            str(self.other_root))
        for bad in ("", "x.jsonl", "/a/b/c.jsonl", "/a/projects/c.jsonl"):
            self.assertIsNone(accounts.config_root_from_transcript(bad))

    def test_config_root_for(self):
        self.assertEqual(accounts.config_root_for(accounts.DEFAULT, self.home),
                         self.default_root)
        self.assertEqual(accounts.config_root_for(str(self.other_root), self.home),
                         self.other_root)

    def test_worker_env_changes_nothing_else(self):
        env = {"PATH": "/x", "FOO": "bar", "CLAUDE_CONFIG_DIR": "/keep/me"}
        account = accounts.Account(key="k", worker_config_dir=None, skip_reason=None)
        out = accounts.worker_env(env, account)
        for key, value in env.items():
            self.assertEqual(out[key], value)
        self.assertEqual(out["CLAUDALYST_WORKER"], "1")
        self.assertNotIn("CLAUDALYST_WORKER", env)
        self.assertIsNot(out, env)

    def test_worker_env_overrides_config_dir_only_when_set(self):
        account = accounts.Account(key="k", worker_config_dir="/set/this", skip_reason=None)
        out = accounts.worker_env({"A": "1"}, account)
        self.assertEqual(out["CLAUDE_CONFIG_DIR"], "/set/this")
        self.assertEqual(out["A"], "1")


if __name__ == "__main__":
    unittest.main()
