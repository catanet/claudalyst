"""Repository profile scanner tests. Repositories are plain files in temp folders."""

import hashlib
import json
import os
import re
import subprocess
import sys
import unittest
import unicodedata
from pathlib import Path
from unittest import mock

from claudalyst import profile
from tests.helpers import ROOT, temp_env


def write(root: Path, rel: str, text: str) -> None:
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class ProfileCase(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.tmp = self.env.home
        self.root = self.tmp / "repo"
        self.root.mkdir()


class TestScan(ProfileCase):
    def test_manifest_tags(self):
        write(self.root, "package.json", json.dumps({
            "packageManager": "pnpm@9.1.0",
            "dependencies": {"next": "14.0.0", "zeta-lib": "1"},
            "devDependencies": {"dev-only-lib": "1"}}))
        write(self.root, "tsconfig.json", "{}")
        write(self.root, "foundry.toml",
              '[profile.default]\nsrc = "src"\nsolc = "0.8.24"\n')
        tags = profile.scan(self.root).tags
        for tag in ("fw:next", "pm:pnpm", "lang:typescript", "tool:foundry",
                    "solc:0.8", "dep:next", "dep:zeta-lib"):
            self.assertIn(tag, tags)
        self.assertNotIn("dep:dev-only-lib", tags)

    def test_lockfile_and_ci_tags(self):
        write(self.root, "package.json", "{}")
        write(self.root, "yarn.lock", "")
        write(self.root, ".github/workflows/test.yml", "name: t\n")
        write(self.root, "hardhat.config.ts", 'export default { solidity: "0.8.20" };\n')
        tags = profile.scan(self.root).tags
        self.assertIn("pm:yarn", tags)
        self.assertIn("ci:github-actions", tags)
        self.assertIn("tool:hardhat", tags)
        self.assertIn("solc:0.8", tags)

    def test_other_ecosystems(self):
        write(self.root, "Cargo.toml",
              '[package]\nname = "x"\n[dependencies]\nserde = "1"\n'
              'tokio = { version = "1" }\n[dev-dependencies]\nmockall = "1"\n')
        write(self.root, "pyproject.toml",
              '[project]\nname = "x"\ndependencies = [\n  "requests>=2",\n  "flask",\n]\n')
        write(self.root, "go.mod", "module example.test/x\n\nrequire (\n\texample.test/lib v1.0.0\n)\n")
        tags = profile.scan(self.root).tags
        for tag in ("lang:rust", "pm:cargo", "dep:serde", "dep:tokio", "lang:python",
                    "dep:requests", "fw:flask", "lang:go"):
            self.assertIn(tag, tags)
        self.assertNotIn("dep:mockall", tags)

    def test_dependencies_capped_and_sorted(self):
        deps = {"lib%02d" % i: "1" for i in range(40)}
        write(self.root, "package.json", json.dumps({"dependencies": deps}))
        dep_tags = [t for t in profile.scan(self.root).tags if t.startswith("dep:")]
        self.assertLessEqual(len(dep_tags), 15)
        self.assertEqual(dep_tags, sorted(dep_tags))

    def test_workspace_dependencies_included(self):
        write(self.root, "package.json", json.dumps({"workspaces": ["packages/*"]}))
        write(self.root, "packages/a/package.json",
              json.dumps({"dependencies": {"alpha-lib": "1"}}))
        write(self.root, "pnpm-workspace.yaml", "packages:\n  - 'apps/web'\n  - \"!apps/skip\"\n")
        write(self.root, "apps/web/package.json",
              json.dumps({"dependencies": {"beta-lib": "1"}}))
        write(self.root, "Cargo.toml", '[workspace]\nmembers = [\n  "crates/core",\n]\n')
        write(self.root, "crates/core/Cargo.toml", '[dependencies]\ngamma-lib = "1"\n')
        tags = profile.scan(self.root).tags
        for tag in ("dep:alpha-lib", "dep:beta-lib", "dep:gamma-lib"):
            self.assertIn(tag, tags)

    def test_workspace_cannot_escape_root(self):
        outside = self.tmp / "outside"
        write(outside, "package.json", json.dumps({"dependencies": {"leaked-lib": "1"}}))
        write(self.root, "package.json",
              json.dumps({"workspaces": ["../outside", str(outside), "link"]}))
        try:
            os.symlink(str(outside), str(self.root / "link"))
        except (OSError, NotImplementedError, AttributeError):
            pass
        write(self.root, "pnpm-workspace.yaml", "packages:\n  - '../outside'\n")
        self.assertNotIn("dep:leaked-lib", profile.scan(self.root).tags)

    def test_symlinked_manifest_outside_root_is_ignored(self):
        outside = self.tmp / "secret.json"
        outside.write_text(json.dumps({"dependencies": {"leaked-lib": "1"}}), encoding="utf-8")
        try:
            os.symlink(str(outside), str(self.root / "package.json"))
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks unavailable")
        self.assertNotIn("dep:leaked-lib", profile.scan(self.root).tags)

    def test_bad_manifest_is_skipped(self):
        write(self.root, "package.json", "{not json")
        write(self.root, "Cargo.toml", "[[[ nonsense\n=\n")
        (self.root / "go.mod").write_bytes(b"\xff\xfe\x00bad")
        write(self.root, "foundry.toml", '[profile.default]\nsolc = "0.8.24"\n')
        tags = profile.scan(self.root).tags
        self.assertIn("tool:foundry", tags)

    def test_name_that_is_not_utf8_does_not_stop_the_scan(self):
        bad = os.path.join(os.fsencode(str(self.root)), b"requirements-\xff.txt")
        try:
            with open(bad, "w", encoding="utf-8") as handle:
                handle.write("flask\n")
        except (OSError, ValueError):
            self.skipTest("file system refuses non-UTF-8 names")
        write(self.root, "go.mod", "module m\n")
        first = profile.scan(self.root)
        self.assertIn("lang:go", first.tags)
        self.assertEqual(first.fingerprint, profile.scan(self.root).fingerprint)
        for tag in first.tags:
            tag.encode("utf-8")

    def test_huge_manifest_is_skipped(self):
        big = json.dumps({"dependencies": {"huge-lib": "1"}}) + " " * (profile.MAX_FILE_BYTES + 10)
        write(self.root, "package.json", big)
        self.assertNotIn("dep:huge-lib", profile.scan(self.root).tags)

    def test_missing_root_gives_empty_profile(self):
        result = profile.scan(self.tmp / "absent")
        self.assertEqual(result.tags, [])
        self.assertTrue(result.fingerprint)

    def test_fingerprint_follows_manifests_only(self):
        write(self.root, "package.json", json.dumps({"dependencies": {"a-lib": "1"}}))
        write(self.root, "README.md", "first")
        before = profile.scan(self.root).fingerprint
        write(self.root, "README.md", "second")
        self.assertEqual(before, profile.scan(self.root).fingerprint)
        write(self.root, "package.json", json.dumps({"dependencies": {"b-lib": "1"}}))
        self.assertNotEqual(before, profile.scan(self.root).fingerprint)


    def test_only_digests_of_read_files_are_kept(self):
        write(self.root, "requirements.txt", "flask\n" * 100)
        write(self.root, "requirements-dev.txt", "pytest\n" * 100)
        write(self.root, "yarn.lock", "")
        out = profile._Collected(self.root)
        for rel in ("requirements.txt", "requirements-dev.txt"):
            self.assertIsNotNone(out.read(rel))
        self.assertTrue(out.lockfile("yarn.lock"))
        self.assertEqual(sorted(out.hashed),
                         ["requirements-dev.txt", "requirements.txt", "yarn.lock"])
        self.assertTrue(all(len(v) == 32 for v in out.hashed.values()))

    def test_fingerprint_hashes_each_manifest_path_and_content_digest(self):
        body = json.dumps({"dependencies": {"a-lib": "1"}})
        write(self.root, "package.json", body)
        expected = hashlib.sha256(
            b"package.json\0" + hashlib.sha256(body.encode("utf-8")).digest()).hexdigest()
        self.assertEqual(profile.scan(self.root).fingerprint, expected)


class TestReadme(ProfileCase):
    def test_a_purpose_after_html_badges_is_grounded(self):
        from claudalyst.pipeline import _grounded
        sentence = "Collect test coverage across packages."
        write(self.root, "README.md", '<p><img src="badge.png"></p>\n' * 40 + "<p>" + sentence + "</p>")
        opening = profile.readme_opening(self.root, len(sentence))
        self.assertTrue(_grounded(sentence, opening or ""))

    def test_readme_opening_is_clipped(self):
        write(self.root, "README.md", "# Title\n" + "word " * 2000)
        text = profile.readme_opening(self.root, 100)
        assert text is not None
        self.assertLessEqual(len(text), 100)

    def test_no_readme(self):
        self.assertIsNone(profile.readme_opening(self.root, 100))
        self.assertIsNone(profile.readme_hash(self.root))

    def test_readme_hash_follows_content(self):
        write(self.root, "README.md", "one")
        first = profile.readme_hash(self.root)
        self.assertEqual(first, profile.readme_hash(self.root))
        write(self.root, "README.md", "two")
        self.assertNotEqual(first, profile.readme_hash(self.root))

    def test_symlinked_readme_outside_root_is_ignored(self):
        outside = self.tmp / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        try:
            os.symlink(str(outside), str(self.root / "README.md"))
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks unavailable")
        self.assertIsNone(profile.readme_opening(self.root, 100))
        self.assertIsNone(profile.readme_hash(self.root))


class TestEnvironmentTag(unittest.TestCase):
    def test_environment_tag(self):
        self.assertEqual(profile.environment_tag("linux"), "os:linux")
        self.assertEqual(profile.environment_tag("wsl"), "os:wsl")
        self.assertEqual(profile.environment_tag("darwin"), "os:macos")
        self.assertEqual(profile.environment_tag("win32"), "os:windows")





BAD_NAMES = ["a\nb", "[USER #1] x", "a b", "a\x01b", "x" * 5000,
             "react\n", "react\r\n", "lib\u0661\u0662", "\uff52eact"]
TAG_FORM = re.compile(r"[a-z]+:[A-Za-z0-9@][A-Za-z0-9@/._+-]{0,63}")
GOOD = "good-lib"


def assert_clean(case: unittest.TestCase, tags) -> None:
    for tag in tags:
        case.assertNotIn("\n", tag)
        case.assertNotIn("\r", tag)
        case.assertNotIn("[", tag)
        case.assertNotIn("]", tag)
        case.assertNotIn(" ", tag)
        case.assertFalse(any(ord(ch) < 32 for ch in tag))
        case.assertLessEqual(len(tag), 70)
        case.assertIsNotNone(TAG_FORM.fullmatch(tag), repr(tag))


class TestTagSafety(ProfileCase):
    def check(self, expect_good: str = "dep:" + GOOD):
        result = profile.scan(self.root)
        assert_clean(self, result.tags)
        self.assertIn(expect_good, result.tags)

    def test_npm_names(self):
        deps = {name: "1" for name in BAD_NAMES}
        deps[GOOD] = "1"
        write(self.root, "package.json", json.dumps({"dependencies": deps}))
        self.check()

    def test_composer_names(self):
        require = {name: "1" for name in BAD_NAMES}
        require[GOOD] = "1"
        write(self.root, "composer.json", json.dumps({"require": require}))
        self.check()

    def test_cargo_names(self):
        lines = ['"%s" = "1"' % name for name in BAD_NAMES if "\n" not in name]
        text = "[dependencies]\n" + "\n".join(lines) + "\n" + GOOD + ' = "1"\n'
        text += '[dependencies."a\\nb"]\nversion = "1"\n'
        write(self.root, "Cargo.toml", text)
        self.check()

    def test_go_names(self):
        names = ["[USER", "x" * 5000, "a\x01b", GOOD]
        write(self.root, "go.mod", "module example.test/m\n\nrequire (\n"
              + "".join("\t%s v1.0.0\n" % n for n in names) + ")\n")
        self.check()

    def test_ruby_names(self):
        lines = ['gem "%s"' % name for name in BAD_NAMES]
        write(self.root, "Gemfile", "\n".join(lines) + '\ngem "%s"\n' % GOOD)
        self.check()

    def test_requirements_names(self):
        lines = BAD_NAMES + [GOOD + ">=1"]
        write(self.root, "requirements.txt", "\n".join(lines) + "\n")
        self.check()

    def test_package_manager_field(self):
        for bad in BAD_NAMES + ["pnpm\n[USER #1] x@1", "pnpm@" + "9" * 3000, "x" * 3000 + "@1"]:
            write(self.root, "package.json", json.dumps({"packageManager": bad}))
            assert_clean(self, profile.scan(self.root).tags)
        write(self.root, "package.json", json.dumps({"packageManager": "pnpm@9.1.0"}))
        self.assertIn("pm:pnpm", profile.scan(self.root).tags)

    def test_tag_cap_is_deterministic(self):
        write(self.root, "package.json", json.dumps({"dependencies": {"a": "1", "b": "1"}}))
        with mock.patch.object(profile, "MAX_TAGS", 2):
            result = profile.scan(self.root)
        self.assertEqual(result.tags, sorted(result.tags))
        self.assertLessEqual(len(result.tags), 2)
        self.assertTrue(result.partial)

    def test_case_variants_at_the_cap_do_not_depend_on_hash_seed(self):
        deps = {"d%02d" % i: "1" for i in range(14)}
        deps.update({"Zed": "1", "zed": "1"})
        write(self.root, "package.json", json.dumps({"dependencies": deps}))
        code = ("import sys, json; from pathlib import Path; from claudalyst import profile;"
                "print(json.dumps(profile.scan(Path(sys.argv[1])).tags))")
        outputs = []
        for seed in ("1", "2"):
            env = dict(self.env.env, PYTHONHASHSEED=seed, PYTHONPATH=str(ROOT))
            done = subprocess.run([sys.executable, "-c", code, str(self.root)],
                                  cwd=str(ROOT), env=env, stdout=subprocess.PIPE, timeout=60,
                                  check=True)
            outputs.append(done.stdout)
        self.assertEqual(len(set(outputs)), 1)
        tags = profile.scan(self.root).tags
        self.assertIn("dep:Zed", tags)
        self.assertNotIn("dep:zed", tags)


class TestWorkspaceLimits(ProfileCase):
    def make_subfolders(self, count: int = 49) -> None:
        for i in range(count):
            write(self.root, "pk/p%02d/package.json" % i,
                  json.dumps({"dependencies": {"sub%02d-lib" % i: "1"}}))

    def test_many_repeated_patterns_are_matched_once(self):
        self.make_subfolders(5)
        spellings = ["pk/*", "./pk/*", "pk//*", "pk/*/"]
        real = profile._match

        def matched(n):
            calls = []

            def match(out, pattern):
                calls.append(pattern)
                return real(out, pattern)

            write(self.root, "package.json",
                  json.dumps({"workspaces": [spellings[i % 4] for i in range(n)]}))
            with mock.patch.object(profile, "_match", match):
                result = profile.scan(self.root)
            self.assertIn("dep:sub00-lib", result.tags)
            return calls
        self.assertEqual(matched(100), ["pk/*"])
        self.assertEqual(matched(400), ["pk/*"])

    def test_entry_budget_marks_partial(self):
        self.make_subfolders(10)
        write(self.root, "package.json", json.dumps({"workspaces": ["pk/*"]}))
        with mock.patch.object(profile, "MAX_LIST_ENTRIES", 5):
            result = profile.scan(self.root)
        self.assertTrue(result.partial)

    def test_normal_scan_is_not_partial(self):
        write(self.root, "package.json", "{}")
        self.assertFalse(profile.scan(self.root).partial)

    def test_negation_removes_earlier_match(self):
        write(self.root, "package.json",
              json.dumps({"workspaces": ["packages/*", "!packages/skip"]}))
        write(self.root, "packages/keep/package.json",
              json.dumps({"dependencies": {"kept-lib": "1"}}))
        write(self.root, "packages/skip/package.json",
              json.dumps({"dependencies": {"skipped-lib": "1"}}))
        tags = profile.scan(self.root).tags
        self.assertIn("dep:kept-lib", tags)
        self.assertNotIn("dep:skipped-lib", tags)

    def test_cargo_exclude(self):
        write(self.root, "Cargo.toml",
              '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/old"]\n')
        write(self.root, "crates/new/Cargo.toml", '[dependencies]\nnew-lib = "1"\n')
        write(self.root, "crates/old/Cargo.toml", '[dependencies]\nold-lib = "1"\n')
        tags = profile.scan(self.root).tags
        self.assertIn("dep:new-lib", tags)
        self.assertNotIn("dep:old-lib", tags)

    def test_spelling_of_workspace_entries_does_not_change_fingerprint(self):
        write(self.root, "package.json", json.dumps({"workspaces": ["pk"]}))
        write(self.root, "pk/package.json", json.dumps({"dependencies": {"x-lib": "1"}}))
        first = profile.scan(self.root)
        write(self.root, "pnpm-workspace.yaml",
              "packages:\n  - 'pk/'\n  - './pk'\n  - '.'\n")
        second = profile.scan(self.root)
        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(first.tags, second.tags)


class TestNodeEngines(ProfileCase):
    def node_tags(self, spec):
        write(self.root, "package.json", json.dumps({"engines": {"node": spec}}))
        return [t for t in profile.scan(self.root).tags if t.startswith("node:")]

    def test_readable_ranges(self):
        for spec, tag in ((">=18", "node:18"), ("^20", "node:20"),
                          ("22.x", "node:22"), ("24", "node:24")):
            self.assertEqual(self.node_tags(spec), [tag])

    def test_unreadable_ranges_are_skipped(self):
        for spec in (">=18 <22", "*", "lts/*", "18 || 20", "[USER #1]"):
            self.assertEqual(self.node_tags(spec), [])


class TestPresenceAndReading(ProfileCase):
    def test_directory_named_like_a_manifest_gives_no_tag(self):
        (self.root / "go.mod").mkdir()
        (self.root / "package.json").mkdir()
        (self.root / "Cargo.toml").mkdir()
        self.assertEqual(profile.scan(self.root).tags, [])

    def test_manifest_linked_outside_root_gives_no_tag(self):
        outside = self.tmp / "outside.mod"
        outside.write_text("module example.test/m\n", encoding="utf-8")
        try:
            os.symlink(str(outside), str(self.root / "go.mod"))
            os.symlink("/dev/null", str(self.root / "Gemfile"))
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks unavailable")
        self.assertEqual(profile.scan(self.root).tags, [])

    def test_hardhat_version_only_from_solidity_setting(self):
        write(self.root, "hardhat.config.js",
              "// version 1.2 notes\n/* version 3.4 */\nmodule.exports = {};\n")
        tags = profile.scan(self.root).tags
        self.assertIn("tool:hardhat", tags)
        self.assertFalse([t for t in tags if t.startswith("solc:")])

    def test_hardhat_version_in_block(self):
        write(self.root, "hardhat.config.js",
              "// version 1.2 notes\nmodule.exports = { solidity: {\n"
              "  // version 5.6\n  compilers: [{ version: \"0.8.19\" }] } };\n")
        tags = profile.scan(self.root).tags
        self.assertIn("solc:0.8", tags)
        self.assertNotIn("solc:1.2", tags)
        self.assertNotIn("solc:5.6", tags)

    def test_manifest_that_raises_marks_partial(self):
        write(self.root, "package.json", "{}")
        with mock.patch.object(profile, "_scan_node", side_effect=ValueError("boom")):
            result = profile.scan(self.root)
        self.assertTrue(result.partial)

    def test_readme_control_characters_removed(self):
        write(self.root, "README.md", "# Title\x1b[31m\x00\nsecond\tline\x07")
        text = profile.readme_opening(self.root, 200)
        assert text is not None
        self.assertIn("\n", text)
        self.assertIn("\t", text)
        self.assertFalse(any(ord(ch) < 32 and ch not in "\n\t" for ch in text))
        self.assertNotIn("\x7f", text)

    def test_binary_readme_gives_none(self):
        (self.root / "README.md").write_bytes(b"\xff\xfe\xfd" * 300)
        self.assertIsNone(profile.readme_opening(self.root, 200))


class TestOtherManifests(ProfileCase):
    def test_requirements_variants_and_gemfile(self):
        write(self.root, "requirements-dev.txt", "# c\n-r base.txt\nfastapi==0.1\n")
        write(self.root, "Gemfile", 'source "https://rubygems.example.test"\ngem "rails"\n')
        tags = profile.scan(self.root).tags
        for tag in ("lang:python", "fw:fastapi", "dep:fastapi", "lang:ruby", "dep:rails"):
            self.assertIn(tag, tags)

    def test_composer(self):
        write(self.root, "composer.json", json.dumps(
            {"require": {"php": ">=8", "ext-json": "*", "vendor/pkg": "1"}}))
        tags = profile.scan(self.root).tags
        self.assertIn("lang:php", tags)
        self.assertIn("dep:vendor/pkg", tags)
        self.assertNotIn("dep:php", tags)
        self.assertNotIn("dep:ext-json", tags)

    def test_java_and_docker(self):
        write(self.root, "pom.xml", "<project/>")
        write(self.root, "build.gradle.kts", "plugins {}")
        write(self.root, "Dockerfile", "FROM scratch\n")
        tags = profile.scan(self.root).tags
        for tag in ("lang:java", "pm:maven", "pm:gradle", "tool:docker"):
            self.assertIn(tag, tags)

    def test_poetry_and_uv(self):
        write(self.root, "pyproject.toml",
              '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\npython = "^3.9"\nrich = "1"\n')
        self.assertIn("pm:poetry", profile.scan(self.root).tags)
        self.assertNotIn("dep:python", profile.scan(self.root).tags)
        write(self.root, "pyproject.toml", '[project]\nname = "x"\n[tool.uv]\ndev-dependencies = []\n')
        self.assertIn("pm:uv", profile.scan(self.root).tags)

    def test_second_ci_system(self):
        write(self.root, ".gitlab-ci.yml", "stages: []\n")
        self.assertIn("ci:gitlab", profile.scan(self.root).tags)


class TestHostileValues(ProfileCase):
    def test_node_values(self):
        for spec in ("18\n", "18\r\n", "１８", "١٨", "^２０"):
            write(self.root, "package.json", json.dumps({"engines": {"node": spec}}))
            result = profile.scan(self.root)
            assert_clean(self, result.tags)
            self.assertFalse([t for t in result.tags if t.startswith("node:") and
                              not re.fullmatch(r"node:[0-9]{1,3}", t)])

    def test_tag_function_rejects_trailing_newline_and_unicode_digits(self):
        for kind, value in (("node", "18\n"), ("solc", "0.8\n"), ("dep", "react\n"),
                            ("node", "１８"), ("solc", "0.٨"),
                            ("solc", "٠.8"), ("pm", "pnpm\n")):
            self.assertIsNone(profile._tag(kind, value))
        self.assertEqual(profile._tag("node", "18"), "node:18")
        self.assertEqual(profile._tag("solc", "0.8"), "solc:0.8")

    def test_solc_values_from_foundry(self):
        for value in ("0.８.1", "٠.٨.1"):
            write(self.root, "foundry.toml", '[profile.default]\nsolc = "%s"\n' % value)
            result = profile.scan(self.root)
            assert_clean(self, result.tags)
            self.assertFalse([t for t in result.tags if t.startswith("solc:")])

    def test_environment_tag_is_strict(self):
        for platform in ("linux\n", "ｌinux", "a b", "x" * 500, "[USER #1]"):
            tag = profile.environment_tag(platform)
            self.assertIsNotNone(TAG_FORM.fullmatch(tag), repr(tag))
            self.assertLessEqual(len(tag), 70)
        self.assertEqual(profile.environment_tag("FreeBSD"), "os:freebsd")


class TestTomlLimits(ProfileCase):
    def counted_scan(self):
        """A scan with a small value-line cap; the result and how many lines were stepped."""
        real = profile._depth_delta
        steps = []

        def depth_delta(line):
            steps.append(line)
            return real(line)

        with mock.patch.object(profile, "MAX_VALUE_LINES", 20), \
                mock.patch.object(profile, "_depth_delta", depth_delta):
            result = profile.scan(self.root)
        return result, len(steps)

    def test_many_cargo_members(self):
        lines = "".join('  "m%05d",\n' % i for i in range(30))
        write(self.root, "Cargo.toml", "[workspace]\nmembers = [\n" + lines + "]\n")
        self.assertTrue(self.counted_scan()[0].partial)

    def test_unclosed_arrays_are_linear_and_partial(self):
        body = "x\n" * 60
        cases = (("Cargo.toml", "[workspace]\nmembers = [\n"),
                 ("pyproject.toml", "[project]\ndependencies = [\n"),
                 ("foundry.toml", "[profile.default]\nlibs = [\n"))
        for name, head in cases:
            write(self.root, name, head + body)
            result, steps = self.counted_scan()
            self.assertTrue(result.partial, name)
            self.assertLessEqual(steps, len((head + body).splitlines()), name)
            (self.root / name).unlink()

    def test_unclosed_array_at_end_of_file_is_partial(self):
        write(self.root, "pyproject.toml", '[project]\ndependencies = [\n  "a",\n')
        self.assertTrue(profile.scan(self.root).partial)

    def test_closed_multiline_array_is_read(self):
        write(self.root, "pyproject.toml",
              '[project]\ndependencies = [\n  "requests>=2",  # note ]\n  "rich",\n]\n')
        result = profile.scan(self.root)
        self.assertIn("dep:requests", result.tags)
        self.assertIn("dep:rich", result.tags)
        self.assertFalse(result.partial)


class TestCapsAndHardhat(ProfileCase):
    def test_tag_cap_keeps_fixed_kinds_before_dependencies(self):
        deps = {"a%02d" % i: "1" for i in range(15)}
        write(self.root, "package.json", json.dumps(
            {"dependencies": deps, "packageManager": "pnpm@9", "engines": {"node": "20"}}))
        write(self.root, "foundry.toml", '[profile.default]\nsolc = "0.8.24"\n')
        with mock.patch.object(profile, "MAX_TAGS", 8):
            result = profile.scan(self.root)
        self.assertLessEqual(len(result.tags), 8)
        for tag in ("pm:pnpm", "node:20", "solc:0.8", "tool:foundry", "lang:javascript"):
            self.assertIn(tag, result.tags)
        self.assertEqual(result.tags, sorted(result.tags))

    def test_hardhat_version_stays_inside_solidity_block(self):
        write(self.root, "hardhat.config.js",
              'module.exports = { solidity: { settings: {} },\n'
              '  networks: { main: { version: "9.9.1" } } };\n')
        tags = profile.scan(self.root).tags
        self.assertFalse([t for t in tags if t.startswith("solc:")])

    def test_hardhat_setting_after_url_with_slashes(self):
        write(self.root, "hardhat.config.js",
              'const url = "https://rpc.example.test/x"; module.exports = { solidity: "0.8.26" };\n')
        self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_hardhat_setting_after_glob_in_string(self):
        write(self.root, "hardhat.config.js",
              "const g = 'src/**/*.sol'; const h = \"a//b\"; "
              "module.exports = { solidity: { version: '0.8.17' } };\n")
        self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_oversized_manifest_marks_partial(self):
        write(self.root, "package.json", "{}" + " " * (profile.MAX_FILE_BYTES + 10))
        self.assertTrue(profile.scan(self.root).partial)

    def test_readme_format_characters_and_line_separators(self):
        write(self.root, "README.md", "a\u200bb\u202ec\u2028d\u2029e\ufeff")
        text = profile.readme_opening(self.root, 100)
        self.assertEqual(text, "abc\nd\ne")


class TestLastRound(ProfileCase):
    def test_node_and_solc_tags_are_capped_and_cannot_push_out_others(self):
        write(self.root, "package.json",
              json.dumps({"packageManager": "pnpm@9", "workspaces": ["w0", "w1", "w2", "w3", "w4"]}))
        write(self.root, "foundry.toml", '[profile.default]\nsrc = "src"\n')
        for i, (node, solc) in enumerate((("16", "0.4"), ("18", "0.5"), ("20", "0.6"),
                                          ("22", "0.7"), ("24", "0.8"))):
            write(self.root, "w%d/package.json" % i,
                  json.dumps({"engines": {"node": node}}))
            write(self.root, "w%d/foundry.toml" % i,
                  '[profile.default]\nsolc = "%s.1"\n' % solc)
        result = profile.scan(self.root)
        self.assertLessEqual(len([t for t in result.tags if t.startswith("node:")]), 3)
        self.assertLessEqual(len([t for t in result.tags if t.startswith("solc:")]), 3)
        self.assertIn("pm:pnpm", result.tags)
        self.assertIn("tool:foundry", result.tags)
        self.assertTrue(result.partial)

    def test_oversized_pnpm_workspace_file_marks_partial(self):
        write(self.root, "pnpm-workspace.yaml",
              "packages:\n  - 'pk'\n" + "# pad\n" * (profile.MAX_FILE_BYTES // 6 + 10))
        self.assertTrue(profile.scan(self.root).partial)

    def test_value_past_the_line_cap_does_not_lose_later_sections(self):
        body = "x\n" * (profile.MAX_VALUE_LINES + 100)
        write(self.root, "pyproject.toml",
              "[project]\ndependencies = [\n" + body + "]\n[tool.uv]\nname = 1\n")
        result = profile.scan(self.root)
        self.assertIn("pm:uv", result.tags)
        self.assertTrue(result.partial)
        write(self.root, "pyproject.toml",
              "[project]\ndependencies = [\n" + body + "[tool.uv]\nname = 1\n")
        result = profile.scan(self.root)
        self.assertIn("pm:uv", result.tags)
        self.assertTrue(result.partial)

    def test_escaped_quote_in_toml_string(self):
        write(self.root, "pyproject.toml",
              '[project]\ndependencies = ["a\\"[", "rich"]\n[tool.uv]\nname = 1\n')
        result = profile.scan(self.root)
        self.assertIn("pm:uv", result.tags)
        self.assertFalse(result.partial)
        self.assertEqual(profile._strip_comment('x = "a\\"#b" # tail').strip(), 'x = "a\\"#b"')

    def test_environment_tag_inputs(self):
        for bad in (None, 5, ["linux"], b"linux", {"a": 1}, "Kelvin"):
            self.assertEqual(profile.environment_tag(bad), "os:unknown")
        self.assertEqual(profile.environment_tag("Linux"), "os:linux")
        self.assertEqual(profile.environment_tag("Plan9"), "os:plan9")

    def test_sources_hold_no_invisible_characters(self):
        for path in (Path(profile.__file__), Path(__file__)):
            for char in path.read_text(encoding="utf-8"):
                self.assertNotIn(unicodedata.category(char), ("Cf", "Zl", "Zp"))


class TestNestedWorkspaces(ProfileCase):
    def test_wildcards_match_folder_by_folder_and_recursively(self):
        write(self.root, "package.json",
              json.dumps({"workspaces": ["packages/**", "libs/*/crates/*"]}))
        write(self.root, "packages/first/inner/go.mod", "module m\n")
        write(self.root, "libs/a/crates/b/Cargo.toml", '[dependencies]\nnested-lib = "1"\n')
        result = profile.scan(self.root)
        for tag in ("lang:go", "lang:rust", "dep:nested-lib"):
            self.assertIn(tag, result.tags)
        self.assertFalse(result.partial)

    def test_a_recursive_match_cut_by_the_depth_cap_marks_partial(self):
        write(self.root, "package.json", json.dumps({"workspaces": ["packages/**"]}))
        deep = "packages/" + "/".join("d%d" % i for i in range(profile.MAX_GLOB_DEPTH + 1))
        write(self.root, deep + "/go.mod", "module m\n")
        result = profile.scan(self.root)
        self.assertNotIn("lang:go", result.tags)
        self.assertTrue(result.partial)

    def test_repeated_recursive_segments_never_hold_a_folder_twice(self):
        write(self.root, "package.json",
              json.dumps({"workspaces": ["a" + "/**" * 8]}))
        write(self.root, "a/b/c/d/package.json", json.dumps({"dependencies": {"deep-lib": "1"}}))
        real = profile._descend
        sizes = []

        def descend(out, start):
            found = real(out, start)
            sizes.append(len(found))
            return found

        with mock.patch.object(profile, "_descend", descend):
            result = profile.scan(self.root)
        self.assertIn("dep:deep-lib", result.tags)
        self.assertTrue(sizes)
        self.assertLessEqual(max(sizes), 4)  # a, a/b, a/b/c and a/b/c/d

    def test_a_brace_set_is_expanded_into_its_alternatives(self):
        write(self.root, "package.json",
              json.dumps({"workspaces": ["{apps,libs}/*", "!{libs}/skip"]}))
        write(self.root, "apps/demo/go.mod", "module m\n")
        write(self.root, "libs/a/Cargo.toml", '[dependencies]\nbrace-lib = "1"\n')
        write(self.root, "libs/skip/Cargo.toml", '[dependencies]\nskipped-lib = "1"\n')
        result = profile.scan(self.root)
        for tag in ("lang:go", "dep:brace-lib"):
            self.assertIn(tag, result.tags)
        self.assertNotIn("dep:skipped-lib", result.tags)
        self.assertFalse(result.partial)

    def test_a_brace_alternative_leaving_the_root_is_dropped(self):
        write(self.root, "package.json", json.dumps({"workspaces": ["{..,apps}/*"]}))
        write(self.root, "apps/demo/go.mod", "module m\n")
        self.assertIn("lang:go", profile.scan(self.root).tags)

    def test_nested_or_unbalanced_braces_mark_partial(self):
        for pattern in ("packages/{a,{b,c}}", "packages/{a,b"):
            with self.subTest(pattern=pattern):
                write(self.root, "package.json", json.dumps({"workspaces": [pattern]}))
                self.assertTrue(profile.scan(self.root).partial)

    def test_brace_alternatives_over_the_pattern_cap_mark_partial(self):
        pattern = "{%s}/*" % ",".join("p%d" % i for i in range(profile.MAX_PATTERNS + 1))
        write(self.root, "package.json", json.dumps({"workspaces": [pattern]}))
        self.assertTrue(profile.scan(self.root).partial)


class TestVerifiedReads(ProfileCase):
    def test_a_hard_linked_manifest_is_not_read(self):
        outside = self.tmp / "outside.mod"
        outside.write_text("module example.test/m\n", encoding="utf-8")
        try:
            os.link(str(outside), str(self.root / "go.mod"))
        except OSError:
            self.skipTest("hard links unavailable")
        self.assertNotIn("lang:go", profile.scan(self.root).tags)

    def test_a_manifest_behind_a_linked_folder_is_not_read(self):
        write(self.root, "real/go.mod", "module m\n")
        write(self.root, "package.json", json.dumps({"workspaces": ["link"]}))
        try:
            os.symlink(str(self.root / "real"), str(self.root / "link"))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.assertNotIn("lang:go", profile.scan(self.root).tags)

    def test_an_unreadable_manifest_marks_partial(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("file permissions do not bind this user")
        write(self.root, "go.mod", "module m\n")
        os.chmod(str(self.root / "go.mod"), 0)
        self.addCleanup(os.chmod, str(self.root / "go.mod"), 0o600)
        self.assertTrue(profile.scan(self.root).partial)

    def test_the_readme_listing_reads_at_most_the_entry_budget(self):
        for name in ("a", "b", "c", "README.md"):
            write(self.root, name, "# Title\n")
        with mock.patch.object(profile, "MAX_LIST_ENTRIES", 0):
            self.assertIsNone(profile.readme_opening(self.root, 100))
        self.assertEqual(profile.readme_opening(self.root, 100), "# Title")



class TestConsistentReads(ProfileCase):
    def test_a_manifest_that_changes_between_its_reads_marks_partial(self):
        write(self.root, "Cargo.toml", '[dependencies]\nold-lib = "1"\n')
        real = profile._fetch
        reads = []

        def fetch(root, rel, *args, **kw):
            data, outcome = real(root, rel, *args, **kw)
            if rel == "Cargo.toml" and data is not None:
                reads.append(rel)
                if len(reads) > 1:
                    data = b'[dependencies]\nnew-lib = "1"\n'
            return data, outcome

        with mock.patch.object(profile, "_fetch", fetch):
            result = profile.scan(self.root)
        self.assertGreater(len(reads), 1)
        self.assertTrue(result.partial)

    def test_an_inline_pnpm_list_keeps_unquoted_entries(self):
        write(self.root, "pnpm-workspace.yaml", "packages: [packages/core, 'apps/*']\n")
        write(self.root, "packages/core/go.mod", "module m\n")
        write(self.root, "apps/web/Cargo.toml", '[dependencies]\nweb-lib = "1"\n')
        result = profile.scan(self.root)
        for tag in ("lang:go", "dep:web-lib"):
            self.assertIn(tag, result.tags)
        self.assertFalse(result.partial)

    def test_an_inline_pnpm_list_left_open_marks_partial(self):
        write(self.root, "pnpm-workspace.yaml", "packages: [packages/core,\n  apps/*]\n")
        self.assertTrue(profile.scan(self.root).partial)

    def test_an_exclusion_applies_with_members_at_the_pattern_cap(self):
        members = ["crates/legacy"] + ["crates/m%03d" % i
                                       for i in range(profile.MAX_PATTERNS - 1)]
        write(self.root, "Cargo.toml", "[workspace]\nmembers = %s\nexclude = [\"crates/legacy\"]\n"
              % json.dumps(members))
        write(self.root, "crates/legacy/Cargo.toml", '[dependencies]\nlegacy-lib = "1"\n')
        write(self.root, "crates/m000/Cargo.toml", '[dependencies]\nkept-lib = "1"\n')
        tags = profile.scan(self.root).tags
        self.assertIn("dep:kept-lib", tags)
        self.assertNotIn("dep:legacy-lib", tags)

    def test_a_solidity_setting_inside_a_string_is_not_the_setting(self):
        write(self.root, "hardhat.config.js",
              "const help = 'solidity: \"0.7.0\"';\n"
              "module.exports = { solidity: \"0.8.24\" };\n")
        tags = profile.scan(self.root).tags
        self.assertIn("solc:0.8", tags)
        self.assertNotIn("solc:0.7", tags)

    def test_a_solidity_block_inside_a_string_is_not_the_setting(self):
        write(self.root, "hardhat.config.js",
              "const help = \"solidity: { version: '0.7.0' }\";\n"
              "module.exports = { solidity: { version: '0.8.24' } };\n")
        tags = profile.scan(self.root).tags
        self.assertIn("solc:0.8", tags)
        self.assertNotIn("solc:0.7", tags)

    def test_a_quote_inside_a_regex_literal_does_not_hide_the_solidity_setting(self):
        for regex in ("/'/", '/"/', "/[/']/"):
            with self.subTest(regex=regex):
                write(self.root, "hardhat.config.js",
                      "const quote = %s;\nexport default {solidity: \"0.8.24\"};\n" % regex)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_regex_literal_after_an_expression_keyword_is_recognized(self):
        uses = {
            "return": "function f(t) { return /'/.test(t); }",
            "typeof": "const a = typeof /'/;",
            "case": "switch (x) { case /'/.test(s): break; }",
            "throw": "function f() { throw /'/; }",
            "else": "if (x) {} else /'/.test(s);",
            "in": "const a = k in /'/;",
            "yield": "function* g() { yield /'/.test(s); }",
            "await": "async function f() { await /'/.test(s); }",
        }
        for keyword, use in uses.items():
            with self.subTest(keyword=keyword):
                write(self.root, "hardhat.config.js",
                      "%s\nmodule.exports = {solidity: \"0.8.24\"};\n" % use)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_regex_after_of_in_a_for_header_is_recognized(self):
        for header in ("for (const m of /'/.exec(s) || []) {}",
                       "for (const [a, b] of /'/g[Symbol.matchAll](s)) {}",
                       "async function f() { for await (x of /'/.exec(s)) {} }"):
            with self.subTest(header=header):
                write(self.root, "hardhat.config.js",
                      "%s\nmodule.exports = {solidity: \"0.8.24\"};\n" % header)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_by_a_variable_named_of_is_not_a_regex(self):
        write(self.root, "hardhat.config.js",
              "const of = 4;\nconst half = 10 / of / 2; // it's half\n"
              "module.exports = {solidity: \"0.8.24\"};\n")
        self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_after_a_property_named_like_a_keyword_is_not_a_regex(self):
        write(self.root, "hardhat.config.js",
              "const n = box.return / 2; const s = 'a/b';\n"
              "const config = {solidity: \"0.8.24\"}; const m = box.return / 3;\n")
        self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_after_a_property_name_split_from_its_dot_is_not_a_regex(self):
        for chain in ("o.\n  in / 2 // it's", "o. delete / 2 // it's", "o?.\n return / 2 // it's",
                      "this.#in / 2 // it's", "this.#new / 2 // it's", "o./* c */in / 2 // it's",
                      "o. // x\n in / 2 // it's"):
            with self.subTest(chain=chain):
                use = "const r = %s\n" % chain
                if "#" in chain:  # a private name is only valid inside its class
                    use = "class C { #in = 1; #new = 1; m() { %s} }\n" % use
                write(self.root, "hardhat.config.js",
                      "%s\nmodule.exports = {solidity: \"0.8.24\"};\n" % use)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_by_of_inside_a_method_named_for_is_not_a_regex(self):
        for call in ("o.for(of / 2) // it's", "Symbol.for(of / 2) // it's",
                     "o?. for(of / 2) // it's"):
            with self.subTest(call=call):
                write(self.root, "hardhat.config.js",
                      "const of = 4; const z = %s\nmodule.exports = {solidity: \"0.8.24\"};\n" % call)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_is_not_taken_for_a_regex_literal(self):
        write(self.root, "hardhat.config.js",
              "const half = (1 + 1) / 2, third = half / 3; const s = 'a';\n"
              "export default {solidity: \"0.8.24\"};\n")
        self.assertIn("solc:0.8", profile.scan(self.root).tags)

    def test_a_division_after_a_postfix_increment_is_not_a_regex_literal(self):
        for step in ("++", "--"):
            with self.subTest(step=step):
                write(self.root, "hardhat.config.js",
                      "let n = 4; const x = n%s / 2;\n"
                      "const config = {solidity: \"0.8.24\"}; const y = n / 2;\n" % step)
                self.assertIn("solc:0.8", profile.scan(self.root).tags)


class TestManifestDisappears(ProfileCase):
    def test_a_manifest_read_then_gone_is_not_cached_as_complete(self):
        write(self.root, "package.json", json.dumps({"dependencies": {"react": "1"}}))
        real, seen = profile._fetch, []

        def vanishing(root, rel, *args, **kwargs):
            if rel == "package.json":
                seen.append(rel)
                if len(seen) > 1:
                    return None, profile.ABSENT
            return real(root, rel, *args, **kwargs)

        with mock.patch.object(profile, "_fetch", vanishing):
            result = profile.scan(self.root)
        self.assertGreater(len(seen), 1)
        self.assertTrue(result.partial)

    def test_a_manifest_missing_at_first_and_back_at_the_second_read_is_partial(self):
        write(self.root, "package.json", json.dumps({"workspaces": ["pkg/*"]}))
        write(self.root, "pkg/svc/go.mod", "module x\n\ngo 1.21\n")
        real, seen = profile._fetch, []

        def late(root, rel, *args, **kwargs):
            if rel == "package.json":
                seen.append(rel)
                if len(seen) == 1:
                    return None, profile.ABSENT
            return real(root, rel, *args, **kwargs)

        with mock.patch.object(profile, "_fetch", late):
            result = profile.scan(self.root)
        self.assertGreater(len(seen), 1)
        self.assertTrue(result.partial)
        self.assertFalse(profile.scan(self.root).partial)


class TestReadmeAbsent(ProfileCase):
    def test_absent_only_when_nothing_failed_to_read(self):
        self.assertTrue(profile.readme_absent(self.root))
        write(self.root, "README.md", "# Title\n")
        self.assertFalse(profile.readme_absent(self.root))
        with mock.patch.object(profile, "_fetch", return_value=(None, profile.FAILED)):
            self.assertFalse(profile.readme_absent(self.root))

    def test_a_listing_cut_short_does_not_confirm_absence(self):
        names = ("a", "b", "c", "README.md")  # the README is past the cut
        for name in names:
            write(self.root, name, "# Title\n")
        with mock.patch.object(profile.Dir, "names", lambda _self: (n for n in names if (self.root / n).exists())):
            with mock.patch.object(profile, "MAX_LIST_ENTRIES", 2):
                self.assertFalse(profile.readme_absent(self.root))
            with mock.patch.object(profile, "MAX_LIST_ENTRIES", 4):
                self.assertFalse(profile.readme_absent(self.root))
            (self.root / "README.md").unlink()
            with mock.patch.object(profile, "MAX_LIST_ENTRIES", 3):
                self.assertTrue(profile.readme_absent(self.root))


if __name__ == "__main__":
    unittest.main()
