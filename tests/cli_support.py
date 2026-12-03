"""Shared case and helpers for the command-line tests."""

import io
import json
import os
import time
import unittest
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple
from unittest import mock

from claudalyst import cli, db, hook, transcript
from claudalyst.identity import resolve_repo
from tests.fixtures.sessions import CORRECTION, SessionBuilder
from tests.helpers import STUB, fake_repo, make_dir, temp_env


DAY = 86400.0
HINT = "the release steps we just worked out"


def _user_xattrs() -> bool:
    """Whether the temporary folder's file system keeps user extended attributes, which a
    purge retry needs to recognize the store root it was removing (`cli._root_is_recorded`)."""
    setxattr = getattr(os, "setxattr", None)
    if setxattr is None:
        return False
    probe = make_dir("claudalyst-xattr-")
    try:
        setxattr(str(probe), "user.claudalyst-probe", b"1")
        return True
    except OSError:
        return False
    finally:
        os.rmdir(str(probe))


USER_XATTRS = _user_xattrs()
NO_USER_XATTRS = "the temporary folder's file system keeps no user extended attributes"
needs_user_xattrs = unittest.skipUnless(USER_XATTRS, NO_USER_XATTRS)


def fresh_session(cwd: str) -> SessionBuilder:
    """A session of three typed turns with its own id."""
    b = SessionBuilder(cwd, str(uuid.uuid4()))
    b.user("write a helper that lists the config files")
    b.say("I will use os.path.join to build each path.")
    b.edit("src/files.py")
    b.user(CORRECTION)
    b.say("Understood, I switched the helper to pathlib.")
    b.edit("src/files.py")
    b.user("good, now add a test for it")
    b.say("Added the test.")
    return b


class MoreCase(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.te = stack.enter_context(temp_env())
        sealed = str(STUB) + os.pathsep + os.environ.get("PATH", "")
        stack.enter_context(mock.patch.dict(os.environ, {"PATH": sealed}))
        self.te.env["PATH"] = sealed
        self.spawned = []  # type: List[SimpleNamespace]
        stack.enter_context(mock.patch.object(cli.common, "spawn_detached", self.spawn))
        self.cwd = str(self.te.home)
        stack.enter_context(mock.patch.object(cli, "_cwd", lambda: self.cwd))

    def spawn(self, argv: Any, env: Any, cwd: Any, log_path: Any) -> int:
        self.spawned.append(SimpleNamespace(argv=list(argv), env=dict(env)))
        return 1

    def run_cli(self, *argv: str) -> Tuple[int, str]:
        out = io.StringIO()
        rc = cli.main(list(argv), self.te.env, out)
        return rc, out.getvalue()

    def repo(self, name: str = "proj") -> Tuple[Path, str]:
        path = fake_repo(self.te.home / name, remote="https://example.test/org/%s.git" % name)
        return path, resolve_repo(str(path)).id

    def transcript(self, builder: SessionBuilder, root: Optional[Path] = None,
                   age_days: float = 0.0) -> Path:
        folder = (root or self.te.home / ".claude") / "projects" / "slug"
        folder.mkdir(parents=True, exist_ok=True)
        path = builder.write(folder / (builder.session_id + ".jsonl"))
        when = time.time() - age_days * DAY
        os.utime(str(path), (when, when))
        return path

    def known_session(self, repo: Path, repo_id: str) -> Tuple[SessionBuilder, Path]:
        builder = fresh_session(str(repo))
        path = self.transcript(builder)
        with closing(self.te.conn()) as conn:
            db.session_seen(conn, builder.session_id, str(path), repo_id, "default", time.time())
        return builder, path

    def pending(self) -> List[dict]:
        folder = self.te.paths.jobs_pending
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]

    def enqueued_offset(self, session_id: str) -> int:
        with closing(self.te.conn()) as conn:
            return db.ledger_get(conn, session_id).enqueued_offset

    def exclude(self, repo: Optional[Path]) -> None:
        """Exclude `repo` from learning; None ends the exclusion."""
        data = {"exclude_globs": [str(repo)]} if repo is not None else {}
        self.te.paths.config.write_text(json.dumps(data), encoding="utf-8")

    @staticmethod
    def untouched(path: Path) -> None:
        """Date the transcript's last write a minute back, well before a pause begun now."""
        old = time.time() - 60
        os.utime(str(path), (old, old))

    def small_scan_cap(self, cap: int = 256) -> ExitStack:
        """Every scan for a line end reads at most `cap` bytes, a quarter of it per read."""
        stack = ExitStack()
        stack.enter_context(mock.patch.object(transcript, "TAIL_SCAN_BYTES", cap))
        stack.enter_context(mock.patch.multiple(hook, TAIL_SCAN_BYTES=cap,
                                                RESUME_SCAN_BYTES=cap // 4))
        return stack
