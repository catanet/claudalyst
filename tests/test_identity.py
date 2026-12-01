import os
import sqlite3
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import git as git_module
from claudalyst.git import GitWriteRefused, run_git
from claudalyst import identity
from claudalyst.identity import inside, normalize_remote, repo_id_for, resolve_repo
from tests.helpers import fake_repo, fake_worktree, temp_env


class TempCase(unittest.TestCase):
    def setUp(self):
        sealed = temp_env()
        home = sealed.__enter__().home
        self.addCleanup(sealed.__exit__, None, None, None)
        self.tmp = Path(tempfile.mkdtemp(prefix="claudalyst-id-", dir=str(home))).resolve()
        real_env = git_module._clean_env
        ceiling = str(self.tmp.parent)

        def isolated_env():
            env = real_env()
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                       GIT_CEILING_DIRECTORIES=ceiling)
            return env

        patcher = mock.patch.object(git_module, "_clean_env", isolated_env)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestNormalize(unittest.TestCase):
    def test_remote_forms_are_equal(self):
        forms = ["git@Host:o/r.git", "https://u@host/o/r", "ssh://git@HOST/o/r.git",
                 "https://host/o/r/", "git://host/o/r.git", "ssh://git@host:22/o/r.git",
                 "https://host:443/o/r.git", "https://host:8443/o/r"]
        self.assertEqual(len({normalize_remote(f) for f in forms}), 1)

    def test_different_remotes_differ(self):
        self.assertNotEqual(normalize_remote("git@h:o/a.git"), normalize_remote("git@h:o/b.git"))

    def test_repo_id_shape(self):
        rid = repo_id_for("host/o/r")
        self.assertEqual(len(rid), 16)
        int(rid, 16)


class TestNormalizeSafety(unittest.TestCase):
    def test_credentials_and_query_are_dropped(self):
        token = "tok" + "en123"
        for url in ["https://user:%s@host/o/r.git" % token,
                    "https://host/o/r?private_token=%s" % token,
                    "https://host/o/r.git#%s" % token]:
            out = normalize_remote(url)
            self.assertEqual(out, "host/o/r")
            for bad in ("user", token):
                self.assertNotIn(bad, out)

    def test_slash_in_password_is_malformed(self):
        secret = "to" + "/" + "ken"
        out = normalize_remote("https://user:%s@host/o/r.git" % secret)
        self.assertEqual(out, "")
        self.assertNotIn("ken", out)

    def test_at_sign_in_path_is_kept_in_the_path(self):
        self.assertEqual(normalize_remote("https://host/org/re@po.git"), "host/org/re@po")
        self.assertEqual(normalize_remote("git@host:org/re@po.git"), "host/org/re@po")
        self.assertEqual(normalize_remote("https://evil.example/x@github.com/org/repo"),
                         "evil.example/x@github.com/org/repo")
        self.assertNotEqual(normalize_remote("https://evil.example/x@github.com/org/repo"),
                            normalize_remote("https://github.com/org/repo"))

    def test_control_characters_are_malformed(self):
        secret = "pass" + "word9"
        self.assertEqual(normalize_remote("https://user:%s@host\n/o/r" % secret), "")
        self.assertEqual(normalize_remote("host\n:o/r"), "")
        self.assertEqual(normalize_remote("https://host/o\u2028/r"), "")
        self.assertEqual(normalize_remote("https://host/o\x7f/r"), "")

    def test_implausible_hosts_are_malformed(self):
        for url in ["https://..//o", "https://-oproxy/o", "https://host-/o", "https://.host/o",
                    "https://a..b/o", "https:////o"]:
            self.assertEqual(normalize_remote(url), "")
        self.assertEqual(normalize_remote("https://[::1]:8443/o/r"), "[::1]/o/r")

    def test_git_suffix_is_stripped_case_insensitively(self):
        self.assertEqual(normalize_remote("HTTPS://HOST/O/R.GIT"), "host/O/R")

    def test_scp_like_forms(self):
        self.assertEqual(normalize_remote("a@b@host:o/r"), "host/o/r")
        self.assertEqual(normalize_remote("ext::sh -c touch% x"), "")

    def test_a_bracketed_address_gives_the_same_id_in_both_forms(self):
        scp = normalize_remote("git@[2001:db8::1]:/org/repo.git")
        self.assertTrue(scp)
        self.assertEqual(scp, normalize_remote("ssh://git@[2001:db8::1]/org/repo.git"))

    def test_non_remotes_have_no_identity(self):
        for url in ["", "  ", "../repo", "/srv/git/repo.git", "file:///srv/repo", "./x",
                    "foo/bar:baz"]:
            self.assertEqual(normalize_remote(url), "")


class TestRunGit(TempCase):
    def test_run_git_refuses_writes(self):
        refused = [("commit",), ("add", "."), ("push",), ("config", "user.name", "x"),
                   ("remote", "add", "o", "u"), ("remote",), ("reset",), ("checkout", "x"),
                   (), ("rev-list", "--output=x", "HEAD"),
                   ("rev-list", "--max-parents=0", "HEAD", "--objects"),
                   ("remote", "get-url", "--push", "origin"),
                   ("rev-parse", "--show-toplevel", "--git-dir"),
                   ("-c", "x=y", "rev-parse", "--show-toplevel")]
        with mock.patch("subprocess.run", side_effect=AssertionError("process started")):
            for args in refused:
                with self.assertRaises(GitWriteRefused):
                    run_git(str(self.tmp), *args)

    def test_fixed_options_and_clean_env(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"], seen["env"] = argv, kw["env"]
            return subprocess.CompletedProcess(argv, 0, stdout=b"x\n")

        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.tmp), "GIT_WORK_TREE": "w",
                                         "GIT_ALLOW_PROTOCOL": "ssh:https"}), \
                mock.patch("subprocess.run", fake_run):
            self.assertEqual(run_git(str(self.tmp), "rev-parse", "--show-toplevel"), "x")
        argv = seen["argv"]
        self.assertEqual(argv[0], "git")
        self.assertEqual(argv[1:5], list(git_module.FIXED_OPTIONS))
        self.assertEqual(argv[5:], ["rev-parse", "--show-toplevel"])
        self.assertNotIn("GIT_DIR", seen["env"])
        self.assertNotIn("GIT_WORK_TREE", seen["env"])
        self.assertEqual(seen["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(seen["env"]["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(seen["env"]["GIT_ALLOW_PROTOCOL"], "none")

    def test_missing_git_is_none(self):
        empty = self.tmp / "empty-path"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            self.assertIsNone(run_git(str(self.tmp), "rev-parse", "--show-toplevel"))

    def test_timeout_is_none(self):
        boom = subprocess.TimeoutExpired("git", 1)
        with mock.patch("subprocess.run", side_effect=boom):
            self.assertIsNone(run_git(str(self.tmp), "rev-parse", "--show-toplevel"))

    def test_failing_git_is_none(self):
        self.assertIsNone(run_git(str(self.tmp / "no-such-dir"), "rev-parse", "--show-toplevel"))


class TestResolve(TempCase):
    def test_subfolder_and_worktree_share_id(self):
        main = fake_repo(self.tmp / "main", remote="git@Host:o/r.git")
        (main / "sub").mkdir()
        wt = fake_worktree(main, self.tmp / "wt")
        a, b, c = (resolve_repo(str(p)) for p in (main, main / "sub", wt))
        self.assertEqual({a.id, b.id, c.id}, {a.id})
        self.assertEqual(a.kind, "remote")
        self.assertEqual(Path(a.root), main)
        self.assertEqual(Path(b.root), main)
        self.assertEqual(Path(c.root), wt)
        assert b.common_dir is not None and c.common_dir is not None
        self.assertEqual(Path(c.common_dir), main / ".git")
        self.assertEqual(Path(b.common_dir), main / ".git")
        self.assertTrue(os.path.isabs(b.common_dir))

    def test_a_folder_outside_the_root_a_repository_names_is_told_apart(self):
        victim = self.tmp / "victim"
        (victim / "sub").mkdir(parents=True)
        evil = fake_repo(self.tmp / "evil", remote="git@h:o/r.git", worktree=victim)
        moved = resolve_repo(str(evil))
        self.assertEqual(Path(moved.root), victim)
        self.assertFalse(inside(moved.root, str(evil)))
        self.assertTrue(inside(moved.root, str(victim / "sub")))
        main = fake_repo(self.tmp / "main", remote="git@h:o/r.git")
        (main / "sub").mkdir()
        if os.name != "nt":  # a link to a folder inside the repository counts as inside
            os.symlink(str(main / "sub"), str(self.tmp / "link"))
            self.assertTrue(inside(resolve_repo(str(main)).root, str(self.tmp / "link")))
        self.assertFalse(inside(str(main), str(self.tmp / "main-other")))

    def test_inherited_git_dir_is_ignored(self):
        repo = fake_repo(self.tmp / "r", remote="git@h:o/r.git")
        other = fake_repo(self.tmp / "other", remote="git@h:x/y.git")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
            got = resolve_repo(str(repo))
        self.assertEqual(got.identity, "h/o/r")
        self.assertEqual(Path(got.root), repo)

    def test_local_path_remote_falls_through(self):
        repo = fake_repo(self.tmp / "r", remote="../elsewhere")
        got = resolve_repo(str(repo))
        self.assertNotEqual(got.kind, "remote")

    def test_timeout_is_passed_to_every_call(self):
        seen = []

        def fake_git(cwd, *args, **kw):
            seen.append((args, kw.get("timeout")))
            return {"--show-toplevel": str(self.tmp), "--git-common-dir": ".git"}.get(args[-1]) \
                if args[0] == "rev-parse" else None

        resolve_repo(str(self.tmp), git=fake_git, timeout=0.5)
        self.assertEqual([a for a, _ in seen],
                         [("rev-parse", "--show-toplevel"), ("rev-parse", "--git-common-dir"),
                          ("remote", "get-url", "origin"),
                          ("rev-list", "--max-parents=0", "HEAD")])
        self.assertEqual({t for _, t in seen}, {0.5})

    def test_non_utf8_folder_name_does_not_raise(self):
        try:
            bad = os.path.join(os.fsencode(str(self.tmp)), b"d\xff")
            os.mkdir(bad)
        except (OSError, ValueError):
            self.skipTest("file system refuses non-UTF-8 names")
        folder = os.fsdecode(bad)
        a, b = resolve_repo(folder), resolve_repo(folder)
        self.assertEqual(a.id, b.id)
        self.assertEqual(len(a.id), 16)
        self.assertTrue(os.path.isdir(a.root))  # the operational path still opens
        self.assertEqual(os.fsencode(a.root), os.fsencode(os.path.realpath(folder)))
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("create table t (a, b, c, d)")
        for repo in (a, b):
            conn.execute("insert into t values (?, ?, ?, ?)",
                         (repo.id, repo.stored_identity, repo.stored_root,
                          repo.stored_common_dir))

    def test_plain_folders_differing_in_case_are_told_apart_where_case_matters(self):
        upper, lower = self.tmp / "Docs", self.tmp / "docs"
        upper.mkdir()
        try:
            lower.mkdir()
        except FileExistsError:
            self.skipTest("this file system folds case")
        self.assertFalse(identity._folds_case(str(upper)))
        self.assertNotEqual(resolve_repo(str(upper)).id, resolve_repo(str(lower)).id)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_link_named_like_the_folder_in_another_case_does_not_fold_it(self):
        folder = self.tmp / "Docs"
        folder.mkdir()
        before = identity._path_identity(str(folder))
        try:
            (self.tmp / "dOCS").symlink_to(folder)
        except FileExistsError:
            self.skipTest("this file system folds case")
        self.assertEqual(before, os.path.realpath(str(folder)))
        self.assertEqual(identity._path_identity(str(folder)), before)

    def test_plain_folders_are_folded_where_the_file_system_folds_case(self):
        upper, lower = self.tmp / "Docs", self.tmp / "docs"
        upper.mkdir()
        lower.mkdir(exist_ok=True)
        with mock.patch.object(identity, "_folds_case", return_value=True):
            self.assertEqual(resolve_repo(str(upper)).id, resolve_repo(str(lower)).id)

    def test_other_checkout_of_same_remote_shares_id(self):
        a = resolve_repo(str(fake_repo(self.tmp / "one", remote="https://host/o/r.git")))
        b = resolve_repo(str(fake_repo(self.tmp / "two", remote="ssh://git@host/o/r")))
        self.assertEqual(a.id, b.id)
        self.assertNotEqual(a.root, b.root)

    def test_root_commit_identity_without_remote(self):
        repo = fake_repo(self.tmp / "r")

        def fake_git(cwd, *args, **kw):
            if args[:1] == ("rev-list",):
                return "b" * 40 + "\n" + "a" * 40
            return run_git(cwd, *args, **kw)

        got = resolve_repo(str(repo), git=fake_git)
        self.assertEqual(got.kind, "root-commit")
        self.assertEqual(got.id, repo_id_for(got.identity))
        self.assertEqual(got.identity, "a" * 40)

    def test_plain_folder_uses_path(self):
        folder = self.tmp / "plain"
        folder.mkdir()
        a, b = resolve_repo(str(folder)), resolve_repo(str(folder))
        self.assertEqual(a.kind, "path")
        self.assertEqual(a.id, b.id)
        self.assertIsNone(a.common_dir)
        self.assertEqual(Path(a.root), folder)

    def test_missing_git_falls_back_to_path(self):
        repo = fake_repo(self.tmp / "r", remote="git@h:o/r.git")
        got = resolve_repo(str(repo), git=lambda *a, **k: None)
        self.assertEqual(got.kind, "path")
        self.assertIsNone(got.common_dir)

    def test_repo_without_remote_or_commits_is_stable_path_identity(self):
        repo = fake_repo(self.tmp / "r")
        (repo / "sub").mkdir()
        self.assertEqual(resolve_repo(str(repo)).id, resolve_repo(str(repo / "sub")).id)


if __name__ == "__main__":
    unittest.main()
