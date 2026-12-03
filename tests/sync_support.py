"""Shared case and helpers for the sync tests."""

import errno
import hashlib
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

from claudalyst import items, materialized, safedir, sync
from claudalyst.config import Config, load_config
from claudalyst.identity import resolve_repo
from claudalyst.items import Item
from claudalyst.skillfile import parse_skill_md, render_skill_md
from tests.helpers import fake_repo, temp_env


CFG = Config()
PREFIX = CFG.prefix
LINE = "/.claude/skills/%s*/" % PREFIX
needs_fd = unittest.skipUnless(safedir.USE_FD, "descriptor-relative steps are not available")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot(root: Path, skip=()) -> dict:
    """Every entry under root (without following links): relative path -> kind and content."""
    out = {}
    root = Path(root)
    for current, dirs, files in os.walk(str(root)):
        dirs[:] = [d for d in dirs if d not in skip or Path(current) != root]
        for name in dirs + files:
            path = Path(current) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                out[rel] = ("link", os.readlink(str(path)))
            elif path.is_dir():
                out[rel] = ("dir", None)
            else:
                out[rel] = ("file", path.read_bytes())
    return out


class SyncCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.home = self.env.home
        self.work = self.home / "work"
        self.work.mkdir()
        self.root = fake_repo(self.work / "proj", remote="https://example.test/acme/proj.git")
        self.repo = resolve_repo(str(self.root))
        self.user_skills = self.home / ".claude" / "skills"
        self.outside = self.home / "outside"
        self.outside.mkdir()
        self.skills = self.root / ".claude" / "skills"

    @property
    def common(self) -> Path:
        assert self.repo.common_dir is not None
        return Path(self.repo.common_dir)

    def skill(self, name="x", repos=None, user_scope=False, status="confirmed", **kw):
        base: Dict[str, Any] = dict(
            id=items.new_id("skill"), kind="skill", status=status, user_scope=user_scope,
            repos=[self.repo.id] if repos is None else list(repos),
            requirements=[], origin_repo=self.repo.id, name=name,
            description="Use when " + name + ".", body="## Steps\n1. Do " + name + ".",
            files={"notes.md": "notes for " + name})
        base.update(kw)
        item = Item(**base)
        items.put(self.conn, item)
        return item

    def run_sync(self, repo=None, env_tag="os:linux", cfg=None, between=None):
        """A sync with `cfg`, or, as in use, with the store's configuration file."""
        return sync.sync_repo(self.conn, self.env.paths, repo or self.repo,
                              cfg or load_config(self.env.paths.config),
                              self.home, self.user_skills, env_tag, between)

    def all_rows(self):
        return [tuple(r) for r in self.conn.execute(
            "SELECT repo_id, item_id, folder, hash, version, files, state FROM materialized "
            "ORDER BY folder, state").fetchall()]

    def rows(self):
        """The `done` rows: repo, item, folder, hash, version, files (a JSON map)."""
        return [r[:6] for r in self.all_rows() if r[6] == "done"]

    def row_ids(self):
        return [r[1] for r in self.rows()]

    def states(self):
        return [(r[2], r[6]) for r in self.all_rows()]

    def folder(self, name):
        return self.skills / (PREFIX + name)

    def read_id(self, name):
        parsed = parse_skill_md((self.folder(name) / "SKILL.md").read_text(encoding="utf-8"))
        return None if parsed is None else parsed.item_id

    def world(self):
        """Everything the tests own except the store: repository work, home and outside."""
        return snapshot(self.home, skip=("store",))

    def make_outside_skill(self, name="victim"):
        """A folder outside the repository that looks like Claudalyst's own."""
        target = self.outside / name
        target.mkdir()
        (target / "SKILL.md").write_text(
            render_skill_md(name, "d", "b", "skill-foreign", 1, False), encoding="utf-8")
        (target / "notes.md").write_text("keep", encoding="utf-8")
        return target

    def archive(self, item):
        items.set_status(self.conn, item.id, "archived")

    def commit_folder(self, name, item_id, files=None):
        """A learned folder as a repository could ship it: an id, but no recorded write."""
        folder = self.folder(name)
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            render_skill_md(name, "d", "b", item_id, 1, False), encoding="utf-8")
        for rel, text in (files or {}).items():
            (folder / rel).write_text(text, encoding="utf-8")
        return folder

    def swap_for_link(self, method, called, target, own_folder=False, plant=False):
        """Before the first `_Dir.<method>` call named `called` (a string or a predicate),
        move the folder away and put a link to `target` there. With own_folder the folder
        being worked in is swapped, not the entry named. Returns a dict with `fired`."""
        real = getattr(safedir.Dir, method)
        state: Dict[str, Any] = {"fired": False}
        matches = called if callable(called) else (lambda n: n == called)

        def wrapper(dself, name, *args, **kwargs):
            if matches(name) and not state["fired"]:
                state["fired"] = True
                path = Path(dself.path) if own_folder else Path(dself.path) / name
                if path.exists():
                    os.rename(str(path), str(self.work / ("parked-" + path.name)))
                os.symlink(str(target), str(path))
                if plant and not (Path(target) / name).exists():
                    (Path(target) / name).mkdir()
                    state["planted"] = Path(target) / name
            return real(dself, name, *args, **kwargs)

        patcher = mock.patch.object(safedir.Dir, method, wrapper)
        patcher.start()
        self.addCleanup(patcher.stop)
        return state

    @contextmanager
    def failing(self, method, nth=1, exc: Optional[BaseException] = None, when=None):
        """Make the nth `Dir.<method>` call raise (or, for "finish", the Rows one).

        With `when`, only calls whose first argument satisfies it are counted."""
        owner = materialized.Rows if method == "finish" else safedir.Dir
        real = getattr(owner, method)
        count = {"n": 0}

        def wrapper(*args, **kwargs):
            if when is None or (len(args) > 1 and when(args[1])):
                count["n"] += 1
                if count["n"] == nth:
                    raise exc or OSError(errno.EIO, "injected")
            return real(*args, **kwargs)

        with mock.patch.object(owner, method, wrapper):
            yield
