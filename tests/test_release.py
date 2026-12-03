"""The release publishes a draft only once it targets the run's commit and its tag names nothing
else; it uploads nothing before then, as a published release can no longer change."""

import os
import re
import subprocess
import textwrap
import unittest

from tests.helpers import ROOT, temp_env

# The gh calls the workflow makes, answered from the environment: DRAFT is what the release reads
# (draft flag and target), TAGGED the commit the tag names before publishing ("fail": the lookup
# fails). Uploading and publishing leave marker files; a published tag names the run's commit.
FAKE_GH = """
    sha256sum() { :; }
    gh() {
        case "$1 $2" in
            "release view") echo "$DRAFT" ;;
            "api repos/$GITHUB_REPOSITORY/git/matching-refs/tags/$TAG")
                if [ -f published ]; then echo "$GITHUB_SHA"
                elif [ "$TAGGED" = fail ]; then return 1
                else echo "$TAGGED"; fi ;;
            "release upload") : > uploaded ;;
            "release edit") : > published ;;
            *) return 2 ;;
        esac
    }
"""


@unittest.skipIf(os.name == "nt", "the release runs on Linux")
class ReleaseTests(unittest.TestCase):
    def test_nothing_is_uploaded_or_published_unless_the_draft_and_tag_name_this_commit(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        blocks = re.findall(r"^        run: \|\n((?:          [^\n]*\n?)+)", workflow, re.M)
        check = next(block for block in blocks if "gh release view" in block)
        publish = next(block for block in blocks if "gh release upload" in block)
        script = textwrap.dedent(FAKE_GH) + textwrap.dedent(check) + textwrap.dedent(publish)
        cases = {  # (draft, tag before publishing): whether it may publish
            ("true run", ""): True,
            ("true run", "run"): True,
            ("true other", ""): False,
            ("false run", ""): False,
            ("true run", "other"): False,
            ("true run", "fail"): False,
        }
        with temp_env() as env:
            for (draft, tagged), allowed in cases.items():
                with self.subTest(draft=draft, tagged=tagged):
                    for name in ("uploaded", "published"):
                        (env.home / name).unlink(missing_ok=True)
                    result = subprocess.run(
                        ["/bin/sh", "-ec", script], cwd=env.home, capture_output=True,
                        env=dict(env.env, GITHUB_SHA="run", DRAFT=draft, TAGGED=tagged,
                                 GITHUB_REPOSITORY="sample/plugin", TAG="v1.0"))
                    self.assertEqual(result.returncode == 0, allowed, result.stderr)
                    self.assertEqual((env.home / "uploaded").exists(), allowed)
                    self.assertEqual((env.home / "published").exists(), allowed)
        self.assertRegex(workflow, r"(?m)^\s+ref: \$\{\{\s*github\.sha\s*\}\}\s*$")
