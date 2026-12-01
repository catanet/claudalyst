"""Read-only git calls: what a command that returns a path gives back."""

import os
import unittest

from claudalyst.git import run_git
from claudalyst.identity import inside, resolve_repo
from tests.helpers import fake_repo
from tests.test_identity import TempCase


class PathOutputTest(TempCase):
    def test_a_top_folder_whose_name_ends_in_a_space_keeps_it(self):
        repo = fake_repo(self.tmp / "proj ", remote="https://example.test/org/proj.git")
        top = run_git(str(repo), "rev-parse", "--show-toplevel")
        self.assertEqual(top, str(repo))
        resolved = resolve_repo(str(repo))
        self.assertEqual(os.path.basename(resolved.root), "proj ")
        self.assertTrue(inside(resolved.root, str(repo)))


if __name__ == "__main__":
    unittest.main()
