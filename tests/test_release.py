"""The release uploads assets only while the published tag names the event commit."""

import os
import re
import subprocess
import textwrap
import unittest

from tests.helpers import ROOT, temp_env


@unittest.skipIf(os.name == "nt", "the release runs on Linux")
class ReleaseTests(unittest.TestCase):
    def test_asset_upload_requires_the_published_commit(self):
        workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        blocks = re.findall(r"^        run: \|\n((?:          [^\n]*\n?)+)", workflow, re.M)
        upload = next(block for block in blocks if "gh release upload" in block)
        commands = """
            sha256sum() { :; }
            gh() {
                case "$1 $2" in
                    "api repos/$GITHUB_REPOSITORY/commits/tags/$TAG")
                        [ -n "$REMOTE_SHA" ] || return 1
                        echo "$REMOTE_SHA" ;;
                    "release upload") : > uploaded ;;
                    *) return 2 ;;
                esac
            }
        """
        with temp_env() as env:
            marker = env.home / "uploaded"
            for remote in ("replacement", "", "published"):
                with self.subTest(remote=remote):
                    marker.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["/bin/sh", "-ec", textwrap.dedent(commands) + textwrap.dedent(upload)],
                        cwd=env.home, env=dict(env.env, GITHUB_SHA="published",
                                              REMOTE_SHA=remote, GITHUB_REPOSITORY="sample/plugin",
                                              TAG="v1.0"), capture_output=True)
                    self.assertEqual(marker.exists(), remote == "published")
                    self.assertEqual(result.returncode == 0, remote == "published", result.stderr)
            self.assertRegex(workflow, r"(?m)^\s+ref: \$\{\{\s*github\.sha\s*\}\}\s*$")
