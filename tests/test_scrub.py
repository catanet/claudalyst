import contextlib
import json
import os
import random
import re
import uuid
import unittest
from pathlib import Path
from typing import Any, Callable, List
from unittest import mock

from claudalyst import accounts, scrub as scrub_module
from claudalyst.locks import Lock
from claudalyst.log import log
from claudalyst.paths import store_paths
from claudalyst.scrub import find_secret, has_home_path, scrub
from tests.helpers import temp_env


_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALNUM = _ALPHA + "0123456789"
_LOWER_DIGITS = "abcdefghijklmnopqrstuvwxyz0123456789"


def synthetic_secrets():
    rng = random.Random(7)
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    high_entropy = "".join(rng.choice(alphabet) for _ in range(40))
    return [
        "s" + "k-" + "Ab12" * 8,
        "gh" + "p_" + "Ab12" * 9,
        "github" + "_pat_" + "Ab12" * 6,
        "AK" + "IA" + "ABCDEFGH12345678",
        "xo" + "xb-" + "1234567890-abcdefghij",
        "ey" + "J" + "hbGciOiJIUzI1NiJ9" + ".ey" + "J" + "zdWIiOiIxMjM0In0" + ".c2lnbmF0dXJl",
        "0123456789abcdef" * 4,
        "-----BEGIN " + "PRIVATE KEY-----\nQUJDREVGRw==\n-----END " + "PRIVATE KEY-----",
        "postgres://user:" + "hun" + "ter2pw" + "@db.example.com/x",
        high_entropy,
    ]


class TestScrub(unittest.TestCase):
    def test_every_secret_shape_is_removed(self):
        for s in synthetic_secrets():
            out = scrub("value " + s + " end", "/tmp/h")
            self.assertNotIn(s, out)
            self.assertIsNone(find_secret(out), out)
            self.assertIsNotNone(find_secret(s))

    def test_connection_string_keeps_host(self):
        out = scrub("postgres://user:" + "hun" + "ter2pw" + "@db.example.com/x", "/tmp/h")
        self.assertNotIn("hunter2pw", out)
        self.assertIn("db.example.com", out)

    def test_keyword_labeled_values_are_removed(self):
        for label in ("api_key", "secret", "token", "password", "authorization",
                      "credentials", "private_key", "mnemonic"):
            for sep in ("=", ": ", '": "'):
                value = "zq" + "wv" + "7"
                out = scrub("cfg " + label + sep + value + " tail", "/tmp/h")
                self.assertNotIn(value, out, label + sep)
                self.assertIsNone(find_secret(out), out)

    def test_bearer_value_is_removed(self):
        value = "abc" + "def" + "123"
        out = scrub("Authorization: Bearer " + value, "/tmp/h")
        self.assertNotIn(value, out)

    def test_scrub_is_idempotent(self):
        text = " ".join(synthetic_secrets()) + " token=abc12"
        once = scrub(text, "/tmp/h")
        self.assertEqual(scrub(once, "/tmp/h"), once)

    def test_home_becomes_tilde(self):
        self.assertEqual(scrub("/tmp/h/me/x", "/tmp/h/me"), "~/x")
        self.assertEqual(scrub("\\tmp\\h\\me\\x", "/tmp/h/me"), "~\\x")
        self.assertEqual(scrub("C:\\Users\\a\\x", "C:\\Users\\a"), "~\\x")
        self.assertEqual(scrub("C:/Users/a/x", "C:\\Users\\a"), "~/x")

    def test_home_prefix_of_other_folder_is_kept(self):
        self.assertIn("/tmp/h/me2", scrub("/tmp/h/me2/x", "/tmp/h/me"))

    def test_several_homes_are_replaced_longest_first(self):
        homes = ["/tmp/h", "/tmp/h/me", "C:\\Users\\a"]
        self.assertEqual(scrub("/tmp/h/me/x /tmp/h/y c:/users/a/z", homes), "~/x ~/y ~/z")
        self.assertTrue(has_home_path("at /tmp/h/me/x", ["/nowhere/x", "/tmp/h/me"]))

    def test_a_home_with_dot_segments_also_scrubs_the_folder_it_names(self):
        with temp_env() as env:
            root = env.home
            (root / "alias").mkdir()
            spelled = str(root / "alias" / "..")
            text = "notes in %s/proj/a.md" % root
            self.assertEqual(scrub(text, spelled), "notes in ~/proj/a.md")
            self.assertTrue(has_home_path(text, spelled))

    def test_a_home_that_leads_to_the_root_does_not_scrub_every_path(self):
        with temp_env() as env:
            to_root = str(env.home) + "/.." * (len(env.home.parts) - 1)
            for text in ("see /+ordinary", "see /srv/x"):
                self.assertEqual(scrub(text, to_root), text)
                self.assertFalse(has_home_path(text, to_root))

    def test_a_home_link_pointed_elsewhere_is_resolved_again(self):
        with temp_env() as env:
            first, second, link = env.home / "a", env.home / "b", env.home / "me"
            first.mkdir()
            second.mkdir()
            link.symlink_to(first)
            self.assertEqual(scrub("%s/x" % first, str(link)), "~/x")
            link.unlink()
            link.symlink_to(second)
            self.assertEqual(scrub("%s/x" % second, str(link)), "~/x")
            self.assertTrue(has_home_path("%s/x" % second, str(link)))

    def test_uuid_is_kept(self):
        u = str(uuid.uuid4())
        self.assertIn(u, scrub("id " + u, "/tmp/h"))
        self.assertIsNone(find_secret(u))

    def test_plain_text_is_unchanged(self):
        text = "Run the tests before pushing to main, see src/app/main.py"
        self.assertEqual(scrub(text, "/tmp/h"), text)

    def test_home_path_detection(self):
        for p in ("/home/a/x", "/Users/a/x", "C:\\Users\\a\\x", "/root/x"):
            self.assertTrue(has_home_path(p, "/nowhere/x"), p)
        self.assertTrue(has_home_path("at /tmp/h/me/x", "/tmp/h/me"))
        self.assertFalse(has_home_path("~/x", "/tmp/h/me"))
        self.assertFalse(has_home_path("src/app.py", "/tmp/h/me"))


class TestLeakRegressions(unittest.TestCase):
    def assertClean(self, text, secret, home="/tmp/h/me"):
        out = scrub(text, home)
        self.assertNotIn(secret, out)
        self.assertIsNone(find_secret(out), out)
        self.assertEqual(scrub(out, home), out)

    def test_mnemonic_phrase_is_fully_removed(self):
        words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf",
                 "hotel", "india", "juliet", "kilo", "lima"]
        phrase = " ".join(words)
        self.assertClean("mnemonic: " + phrase + " done", phrase)
        out = scrub("mnemonic: " + phrase, "/tmp/h")
        for w in words:
            self.assertNotIn(w, out)

    def test_quoted_multi_word_value_is_fully_removed(self):
        out = scrub('{"password": "two' + ' words"}', "/tmp/h")
        self.assertNotIn("words", out)
        self.assertNotIn("two", out)
        self.assertIsNone(find_secret(out))

    def test_prefixed_hex_key_is_removed(self):
        key = "0x" + "ab12" * 16
        self.assertClean("key " + key, key)
        self.assertIsNotNone(find_secret(key))

    def test_base64_with_slash_is_removed(self):
        for seed in range(20):
            rng = random.Random(seed)
            chars = [rng.choice(_ALNUM) for _ in range(44)]
            chars[11] = "/"
            chars[29] = "/"
            secret = "".join(chars)
            self.assertClean("blob " + secret + " end", secret)
            self.assertIsNotNone(find_secret(secret))

    def test_home_prefixed_path_keeps_its_tail(self):
        home = "/tmp/h/me"
        tail = "/Projects/ClaudeCode2025/plugins/MyPlugin/hooks"
        self.assertEqual(scrub(home + tail, home), "~" + tail)
        self.assertIsNone(find_secret("~" + tail))

    def test_connection_string_forms(self):
        pw = "hun" + "ter2pw"
        self.assertClean("redis://:" + pw + "@host:6379", pw)
        self.assertIn("host:6379", scrub("redis://:" + pw + "@host:6379", "/tmp/h"))
        tail = "ss" + "word9"
        self.assertClean("postgres://u:p@" + tail + "@host/db", tail)
        self.assertIn("@host/db", scrub("postgres://u:p@" + tail + "@host/db", "/tmp/h"))

    def test_home_forms(self):
        self.assertEqual(scrub("'C:\\\\Users\\\\a\\\\y'", "C:\\Users\\a"), "'~\\\\y'")
        self.assertEqual(scrub("c:\\Users\\a\\y", "C:\\Users\\a"), "~\\y")
        self.assertTrue(has_home_path("/mnt/c/Users/a/y", "/nowhere/x"))
        self.assertTrue(has_home_path("d:\\users\\a\\y", "/nowhere/x"))
        self.assertTrue(has_home_path("'C:\\\\Users\\\\a'", "/nowhere/x"))

    def test_pathological_input_is_linear(self):
        def work(text):
            scrub(text, "/tmp/h")
            find_secret(text)
        for unit in ("a.a.a.", "a-a-a-", "a:a:a:", "a://a:"):
            with self.subTest(unit=unit):
                _scans_grow_linearly(self, lambda n, unit=unit: unit * n, work, 300)


_B64 = _ALNUM + "+/"
_B64URL = _ALNUM + "_-"
_HEX = "0123456789abcdef"
_SAMPLES = 3
# Home folders whose names hold "." or "-", with the name parts that must vanish.
_HOMES = [
    ("/home/first-last", ("first", "last")),
    ("/home/first.last", ("first", "last")),
    ("/Users/given.family-name", ("given", "family")),
    ("C:\\Users\\first.last", ("first", "last")),
]


def _rand(rng, alphabet, length):
    return "".join(rng.choice(alphabet) for _ in range(length))


def _slash_at_34(rng):
    chars = [rng.choice(_B64) for _ in range(64)]
    chars[34] = "/"
    return "".join(chars)


# (name, make secret, place it in text, prefix that must survive)
_SECRET_CASES = [
    ("base64-44", lambda r: _rand(r, _B64, 44), lambda s: "k " + s + " z", "k "),
    ("base64-88", lambda r: _rand(r, _B64, 88), lambda s: "k " + s + " z", "k "),
    ("base64-172", lambda r: _rand(r, _B64, 172), lambda s: "k " + s + " z", "k "),
    ("base64url-43", lambda r: _rand(r, _B64URL, 43), lambda s: "k " + s + " z", "k "),
    ("base64url-86", lambda r: _rand(r, _B64URL, 86), lambda s: "k " + s + " z", "k "),
    ("slash-at-34", _slash_at_34, lambda s: "k " + s + " z", "k "),
    ("mixed-64", lambda r: _rand(r, _B64 + "_-", 64), lambda s: "k " + s + " z", "k "),
    ("tokens-prefix", lambda r: _rand(r, _ALPHA, 40), lambda s: "x tokens/" + s, "x "),
    ("webhook-url", lambda r: _rand(r, _LOWER_DIGITS, 40),
     lambda s: "https://hooks.example.com/services/" + s, "https://hooks.example."),
]


def _ordinary_texts():
    rng = random.Random(2024)
    h1, h2, h3 = (_rand(rng, _HEX, 40) for _ in range(3))
    u1, u2 = (str(uuid.UUID(int=rng.getrandbits(128), version=4)) for _ in range(2))
    return [
        "Users/Alice/Documents/Projects2024/MyWebApp/src",
        "packages/ReactDOM18/lib/ServerComponents/Render2",
        "github.com/AnthropicAI/claude-code2/blob/main/README",
        "node_modules/@Types/NodeJS20/Global/TypeScript5/lib",
        "https://github.com/SomeOrg/SomeRepo/blob/" + h1 + "/src/Main.py",
        "https://github.com/SomeOrg/SomeRepo/commit/" + h2,
        ".git/objects/ab/" + _rand(rng, _HEX, 38),
        ".git/refs/remotes/origin/" + h1 + "/" + h2 + "/" + u1,
        "sessions/" + u1 + "/transcript.jsonl",
        "projects/-tmp-work/" + u2 + "/subagents/agent-" + u1 + ".jsonl",
        "https://storage.googleapis.com/MyBucket2/v3/Assets/Img4K/Hero1080p.png",
        "docs/RFC7231/Sec6/P2/Table4/Fig3/Note1/Ex2",
        "assets/img/Logo2x/Icon3x/Hero4K/Banner1080p/Thumb720p",
        "venv/lib/python3.11/site-packages/pydantic_core/core_schema.py",
        "src/main/java/org/apache/commons/lang3/StringUtils.java",
        "node_modules/.pnpm/@scope+name@1.2.3/node_modules/@scope/name/dist/index.js",
        "C:/Program Files/NodeJS20/Packages/TypeScript5/lib/Server",
        "feature/improve-session-transcript-parsing-for-large-files",
        # More of the same kind.
        "see https://github.com/OtherOrg/Tooling2/commit/" + h3 + " for the fix",
        "usr/local/lib/python3/site-packages/some_package_name",
        "https://github.com/SomeOrg/MyRepo2/tree/main/src/Components",
        "src/main/java/com/Example/App2/service/UserAccountService",
        "D:/Projects/MyCompanyApp/src/Controllers/UserAccountController.cs",
        "bugfix/handle-missing-config-when-plugin-directory-is-read-only",
        "tests/test_secret_after_path_prefix_is_removed_and_host_kept",
        "src/components/Dashboard/Widgets/RevenueChart/RevenueChartTooltip.tsx",
        "app/api/v2/organizations/members/invitations/accept/route.ts",
        "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects",
        "/usr/lib/x86_64-linux-gnu/libstdc++.so.6",
        "packages/eslint-plugin-react-hooks/src/RulesOfHooks/ExhaustiveDeps",
        "s3://data-lake-prod/raw/events/year=2024/month=11/day=30/part-00000.parquet",
        "refs/heads/release/2024-11-30/hotfix-login-redirect-loop",
        "AppData/Roaming/Code/User/globalStorage/ms-python.python/pythonFiles",
        "com/fasterxml/jackson/databind/deser/std/StdDeserializer",
        "MyProject/Sources/MyProjectCore/Networking/HTTPClient/URLSessionHTTPClient.swift",
        "github.com/golang/protobuf/proto/v2/internal/impl/MessageInfo",
        "frontend/src/i18n/locales/pt-BR/translation.json",
        "lib/XMLHttpRequestPolyfillForLegacyBrowsers/index",
        "target/x86_64-unknown-linux-gnu/release/build/openssl-sys-" + _rand(rng, _HEX, 16),
        "chore/bump-typescript-eslint-parser-to-v8-and-fix-lint-errors",
        "github.com/aws/aws-sdk-go-v2/service/s3/internal/customizations",
        "frontend/node_modules/@tanstack/react-query-devtools/build/modern/QueryPanel",
    ]


class _CountingPattern:
    """A compiled pattern that adds one per call, plus the length of each string
    argument, to a shared tally before delegating to the real pattern."""

    def __init__(self, pattern: Any, tally: List[int]):
        self._pattern = pattern
        self._tally = tally

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._pattern, name)
        if not callable(attr):
            return attr

        def counted(*args: Any, **kwargs: Any) -> Any:
            self._tally[0] += 1 + sum(len(a) for a in args if isinstance(a, str))
            return attr(*args, **kwargs)
        return counted


def _scan_cost(run: Callable[[], Any]) -> int:
    """Calls plus characters handed to the scrubber's patterns while run() executes."""
    tally = [0]

    def wrap(pattern: Any) -> Any:
        return None if pattern is None else _CountingPattern(pattern, tally)

    real_home_regex = scrub_module._home_regex
    with contextlib.ExitStack() as stack:
        for name, value in list(vars(scrub_module).items()):
            if isinstance(value, re.Pattern):
                stack.enter_context(mock.patch.object(scrub_module, name, wrap(value)))
        stack.enter_context(mock.patch.object(
            scrub_module, "_PATTERNS", [(n, wrap(p), r) for n, p, r in scrub_module._PATTERNS]))
        stack.enter_context(mock.patch.object(
            scrub_module, "_HOME_PATTERNS", [wrap(p) for p in scrub_module._HOME_PATTERNS]))
        stack.enter_context(mock.patch.object(
            scrub_module, "_home_regex", lambda home: wrap(real_home_regex(home))))
        run()
    return tally[0]


def _scans_grow_linearly(test, make, work, small):
    """Count the pattern work of work(make(n)) at small and 4 * small; a quadratic cost fails.

    The inputs are built before counting. Work inside a single regex call (backtracking)
    is not counted, only the calls and the characters each one is handed.
    """
    small_text, large_text = make(small), make(4 * small)
    cost_small = _scan_cost(lambda: work(small_text))
    cost_large = _scan_cost(lambda: work(large_text))
    test.assertGreater(cost_small, 0)
    test.assertLess(cost_large, 6 * cost_small)


class TestEntropyBattery(unittest.TestCase):
    """Acceptance battery for the high-entropy layer (seeded, unfiltered samples)."""

    def assertSettled(self, out, home):
        self.assertIsNone(find_secret(out), out)
        self.assertEqual(scrub(out, home), out)

    def assertWholeOrGone(self, secret, out):
        if secret in out:
            return
        for k in range(len(secret) - 11):
            self.assertNotIn(secret[k:k + 12], out)

    def _run_case(self, index, case, home=None, name_parts=(), samples=_SAMPLES):
        name, make, place, prefix = case
        caught = 0
        for n in range(samples):
            secret = make(random.Random(1000 * index + n))
            if home is None:
                text, scrub_home = place(secret), "/tmp/h/me"
            else:
                sep = "\\" if "\\" in home else "/"
                text, scrub_home = home + sep + secret + sep + "out.log", home
            out = scrub(text, scrub_home)
            caught += secret not in out
            self.assertWholeOrGone(secret, out)
            self.assertSettled(out, scrub_home)
            if home is None:
                self.assertTrue(out.startswith(prefix), out)
                if secret not in out:
                    self.assertIsNotNone(find_secret(text), text)
            else:
                self.assertFalse(has_home_path(out, home), out)
                for part in name_parts:
                    self.assertNotIn(part, out)
        self.assertEqual(caught, samples, name)

    def test_secrets_are_removed_whole(self):
        for index, case in enumerate(_SECRET_CASES):
            with self.subTest(case=case[0]):
                self._run_case(index, case)

    def test_secrets_after_a_home_with_dots_and_dashes(self):
        for index, case in enumerate(_SECRET_CASES):
            for home, parts in _HOMES:
                with self.subTest(case=case[0], home=home):
                    self._run_case(index, case, home, parts, samples=1)

    def test_home_name_is_never_cut(self):
        secret = _rand(random.Random(5), _B64URL, 43)
        for home, parts in _HOMES:
            sep = "\\" if "\\" in home else "/"
            out = scrub(home + sep + secret + sep + "out.log", home)
            self.assertTrue(out.startswith("~"), out)
            self.assertFalse(has_home_path(out, home), out)
            for part in parts:
                self.assertNotIn(part, out)

    def test_secret_with_several_slashes_is_removed_whole(self):
        caught = 0
        for n in range(_SAMPLES):
            rng = random.Random(70000 + n)
            chars = [rng.choice(_ALNUM + "+") for _ in range(64)]
            for i in rng.sample(range(2, 62), 3):
                chars[i] = "/"
            secret = "".join(chars)
            out = scrub("k " + secret + " z", "/tmp/h/me")
            caught += secret not in out
            self.assertWholeOrGone(secret, out)
            self.assertSettled(out, "/tmp/h/me")
        self.assertEqual(caught, _SAMPLES)

    def test_ordinary_text_survives(self):
        for text in _ordinary_texts():
            self.assertEqual(scrub(text, "/tmp/h/me"), text)
            self.assertIsNone(find_secret(text), text)

    def test_slash_heavy_input_is_linear(self):
        rng = random.Random(3)
        sample = _rand(rng, _B64, 4096)
        makers = {
            "short-segments": lambda n: "/".join(sample[i % 4000:i % 4000 + 5] for i in range(n // 4)),
            "slash-pairs": lambda n: "a/" * (n // 2),
            "ordinary-paths": lambda n: ("/".join(_ordinary_texts()) * 20)[:n],
            "random-base64": lambda n: sample[:n] if n <= 4096 else sample * (n // 4096 + 1),
            "long-runs": lambda n: (("Q7x9Kp2Lm4Zr8Wn3/" + "A" * 200 + "Ba/") * n)[:n],
        }
        for name, make in makers.items():
            with self.subTest(case=name):
                _scans_grow_linearly(self, make, lambda text: scrub(text, "/tmp/h/me"), 2000)


class TestLog(unittest.TestCase):
    def test_log_is_scrubbed(self):
        with temp_env() as env:
            secret = "gh" + "p_" + "Ab12" * 9
            where = str(env.home) + "/x"
            log(env.paths, "e", detail=secret + " " + where, nested={"k": [secret]})
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertNotIn(secret, text)
            self.assertNotIn(str(env.home), text)
            record = json.loads(text.splitlines()[-1])
            self.assertEqual(record["event"], "e")

    def test_log_scrubs_the_home_the_entry_points_resolve(self):
        # A relative HOME is skipped by `home_from_env` for the absolute USERPROFILE.
        with temp_env() as env, mock.patch.dict(os.environ, {"HOME": "."}):
            log(env.paths, "e", account=str(env.home / ".claude"))
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertNotIn(str(env.home), text)
            self.assertEqual(json.loads(text.splitlines()[-1])["account"],
                             str(Path("~") / ".claude"))

    def test_log_scrubs_every_home_the_process_knows(self):
        # With HOME unset, the USERPROFILE home and the one the system records both count.
        with temp_env() as env:
            account = env.home.parent / "account"
            os.environ.pop("HOME")
            with mock.patch("claudalyst.paths._account_home", return_value=str(account)):
                log(env.paths, "e", profile=str(env.home / "a"), account=str(account / "b"))
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertNotIn(str(env.home), text)
            self.assertNotIn(str(account), text)

    def test_log_scrubs_a_home_set_with_dot_segments_from_a_normalized_account_key(self):
        with temp_env() as env:
            spelled = str(env.home / "alias" / "..")
            named = env.home / "named"
            with mock.patch.dict(os.environ, {"HOME": spelled, "USERPROFILE": spelled}):
                account = accounts.resolve_account(
                    {"CLAUDE_CONFIG_DIR": str(named)}, None, Path(spelled))
                log(env.paths, "e", account=account.key)
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertNotIn(str(env.home), text)

    def test_log_scrubs_an_account_named_through_a_link_to_the_home(self):
        # `/home` a link to `/var/home`: the home is the real folder and the account is named
        # through the link, a spelling no home form holds.
        with temp_env() as env:
            real = env.home.parent / "var" / "home"
            (real / "u" / ".claude-a").mkdir(parents=True)
            link = env.home.parent / "linked"
            link.symlink_to(real, target_is_directory=True)
            home = str(real / "u")
            with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}), \
                    mock.patch("claudalyst.paths._account_home", return_value=home):
                account = accounts.resolve_account(
                    {"CLAUDE_CONFIG_DIR": str(link / "u" / ".claude-a")}, None, Path(home))
                log(env.paths, "e", account=account.key)
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertNotIn(str(link / "u"), text)
            self.assertNotIn(home, text)

    def test_log_keeps_the_spelling_of_a_home_path_that_links_elsewhere_in_the_home(self):
        # A dotfiles setup: ~/.claude links to ~/dotfiles/claude, and is logged as spelled.
        with temp_env() as env:
            (env.home / "dotfiles" / "claude").mkdir(parents=True)
            (env.home / ".claude-dot").symlink_to(env.home / "dotfiles" / "claude",
                                                  target_is_directory=True)
            log(env.paths, "e", account=str(env.home / ".claude-dot"))
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertEqual(json.loads(text.splitlines()[-1])["account"],
                             str(Path("~") / ".claude-dot"))

    def test_log_keeps_a_path_outside_every_home(self):
        with temp_env() as env:
            outside = env.home.parent / "elsewhere"
            outside.mkdir()
            log(env.paths, "e", where=str(outside))
            text = (env.paths.logs / "claudalyst.log").read_text(encoding="utf-8")
            self.assertEqual(json.loads(text.splitlines()[-1])["where"], str(outside))

    def test_log_rotates_past_one_megabyte(self):
        with temp_env() as env:
            path = env.paths.logs / "claudalyst.log"
            path.write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
            log(env.paths, "after")
            self.assertTrue((env.paths.logs / "claudalyst.log.1").exists())
            self.assertLess(path.stat().st_size, 1024 * 1024)

    def oversized(self, env: Any) -> Any:
        path = env.paths.logs / "claudalyst.log"
        path.write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
        (env.paths.logs / "claudalyst.log.1").write_text("history\n", encoding="utf-8")
        return path

    def test_a_held_rotation_lock_skips_rotation_and_still_appends(self):
        with temp_env() as env:
            path = self.oversized(env)
            other = Lock(env.paths.logs / "claudalyst.log.lock", 60.0)
            self.assertTrue(other.acquire())  # another process is rotating
            log(env.paths, "after")
            other.release()
            self.assertEqual((env.paths.logs / "claudalyst.log.1").read_text(encoding="utf-8"),
                             "history\n")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")[1024 * 1024 + 1:])
                             ["event"], "after")

    def test_a_log_rotated_by_another_process_meanwhile_is_not_rotated_again(self):
        with temp_env() as env:
            path = self.oversized(env)
            real = Lock.acquire
            calls = []  # type: List[Lock]

            def rotated_first(lock: Lock) -> bool:
                calls.append(lock)
                os.replace(str(path), str(env.paths.logs / "claudalyst.log.1"))
                return real(lock)  # the other process rotated between the size check and here

            with mock.patch.object(Lock, "acquire", rotated_first):
                log(env.paths, "after")
            self.assertEqual(len(calls), 1)
            self.assertEqual((env.paths.logs / "claudalyst.log.1").stat().st_size,
                             1024 * 1024 + 1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["event"], "after")

    def test_a_rotation_lock_lost_before_the_move_skips_rotation_and_still_appends(self):
        with temp_env() as env:
            path = self.oversized(env)
            lock_path = env.paths.logs / "claudalyst.log.lock"
            real = Lock.acquire

            def taken_over_after(lock: Lock) -> bool:
                taken = real(lock)  # then this process stalls and another takes the lock over
                lock_path.write_text(json.dumps({"host": "h", "pid": 1, "time": 0.0,
                                                 "token": "other"}), encoding="utf-8")
                return taken

            with mock.patch.object(Lock, "acquire", taken_over_after):
                log(env.paths, "after")
            self.assertEqual((env.paths.logs / "claudalyst.log.1").read_text(encoding="utf-8"),
                             "history\n")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")[1024 * 1024 + 1:])
                             ["event"], "after")

    @unittest.skipIf(os.name == "nt", "POSIX symbolic links")
    def test_a_link_at_the_log_is_never_rotated(self):
        with temp_env() as env:
            big = self.oversized(env)
            elsewhere = env.home / "elsewhere.log"
            os.replace(str(big), str(elsewhere))
            big.symlink_to(elsewhere)
            log(env.paths, "after")
            self.assertTrue(big.is_symlink())
            self.assertEqual((env.paths.logs / "claudalyst.log.1").read_text(encoding="utf-8"),
                             "history\n")
            self.assertEqual(elsewhere.stat().st_size, 1024 * 1024 + 1)

    def test_a_stale_rotation_lock_is_taken_over(self):
        with temp_env() as env:
            path = self.oversized(env)
            stale = env.paths.logs / "claudalyst.log.lock"
            stale.write_text(json.dumps({"host": "elsewhere", "pid": 1, "time": 0.0,
                                         "token": "t"}), encoding="utf-8")
            os.utime(str(stale), (0.0, 0.0))
            log(env.paths, "after")
            self.assertLess(path.stat().st_size, 1024 * 1024)
            self.assertFalse(stale.exists())

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_log_file_is_private(self):
        with temp_env() as env:
            log(env.paths, "e")
            self.assertEqual((env.paths.logs / "claudalyst.log").stat().st_mode & 0o077, 0)

    def test_log_does_not_create_a_missing_store(self):
        with temp_env() as env:
            missing = store_paths(env.home / "no-store")
            log(missing, "e")
            self.assertFalse(missing.root.exists())

    def test_log_never_raises(self):
        with temp_env() as env:
            env.paths.logs.rmdir()
            env.paths.logs.write_text("not a folder", encoding="utf-8")
            log(env.paths, "e", detail="x")
            log(env.paths, "e", odd=object())


if __name__ == "__main__":
    unittest.main()
