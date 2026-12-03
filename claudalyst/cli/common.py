"""Constants and helpers every `claudalyst` command shares: usage and refusals, argument parsing,
the store context, and the repository and session a command acts on."""

import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, TextIO, Tuple

from .. import cli_help, db, hook, items, review
from ..accounts import Account, resolve_account, shell_account
from ..config import disabled, load_config
from ..identity import Repo, inside, resolve_repo
from ..log import log
from ..paths import (current_platform, ensure_dirs, home_from_env, purge_in_progress, store_paths,
                     store_root)
from ..profile import environment_tag
from ..scrub import scrub
from ..spawn import spawn_detached
from ..validate import OpContext


FILE_MAX_BYTES = 64 * 1024
BUSY_TIMEOUT_S = 5.0
RETRIES = 2  # attempts for a write that meets a concurrent change
GIT_TIMEOUT_S = 2.0  # per git call when resolving a folder to its repository
BACKFILL_DAYS = 30
BACKFILL_DAYS_MAX = 365
DAY_S = 86400.0
HINT_MAX = 300  # characters of a capture hint kept
RECENT_RUNS = 10
RECENT_FAILURES = 5
PAUSED_AT = hook.PAUSED_AT  # meta key prefix: when the repository was paused (read by pipeline)
MTIME_SLACK_S = 2.0  # a file system may round a modification time down by this much

USAGE = cli_help.overview()
_HELP_FLAGS = ("--help", "-h")
_STORE_ERRORS = (sqlite3.Error, OSError, db.SchemaTooNew)
_REPO_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
_REPO_MAX = 64
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")


class _Usage(Exception):
    """The command line is malformed."""


def _say(stdout: TextIO, text: str) -> None:
    try:
        stdout.write(text + "\n")
    except UnicodeEncodeError:
        stdout.write(text.encode("ascii", "replace").decode("ascii") + "\n")
    stdout.flush()


def _refuse(stdout: TextIO, code: str, rc: int = 1) -> int:
    try:
        _say(stdout, "claudalyst: " + code)
        if _is_terminal(stdout):
            from ..explain import REASONS
            message = REASONS.get(code)
            if message and code != "worker-spawn-failed":  # Run and Retry already explain it.
                _say(stdout, "  " + message)
    except (OSError, ValueError):
        pass  # the output is gone; the exit code still says what happened
    return rc


def _parse(args: Sequence[str], valued: Tuple[str, ...] = (),
           switches: Tuple[str, ...] = ()) -> Tuple[List[str], Dict[str, Any]]:
    """Positional words and options; an unknown or repeated option is a usage error, and so
    is a valued option whose value is one of the command's own options (`--hint --session`).
    A value that only starts with '-' is kept."""
    words = []  # type: List[str]
    options = {}  # type: Dict[str, Any]
    rest = iter(args)
    for arg in rest:
        if not arg.startswith("-"):
            words.append(arg)
        elif arg in options:
            raise _Usage("Give %s only once." % arg)
        elif arg in switches:
            options[arg] = True
        elif arg in valued:
            value = next(rest, None)
            if value is None or value in valued or value in switches:
                raise _Usage("%s requires a value." % arg)
            options[arg] = value
        else:
            raise _Usage("Unrecognized option for this command.")
    return words, options


_RECEIPT = re.compile(r"[0-9a-f]{1,32}\Z")
_PAGE = re.compile(r"[1-9][0-9]{0,3}\Z")


def _ids(words: List[str]) -> List[str]:
    if not words or not all(review.valid_id(w) for w in words):
        raise _Usage()
    return words


def _repo(options: Mapping[str, Any]) -> Optional[str]:
    value = options.get("--repo")
    if value is None:
        return None
    if not value or len(value) > _REPO_MAX or not set(value) <= _REPO_CHARS \
            or not value[0].isalnum():
        raise _Usage()
    return str(value)


def _home(env: Mapping[str, str]) -> Path:
    """The home folder (`paths.home_from_env`); refused as `home-unknown` without one."""
    home = home_from_env(env)
    if home is None:
        raise review.Refused("home-unknown")
    return home


class _Context:
    """The store a command works on."""

    def __init__(self, env: Mapping[str, str], create: bool = True) -> None:
        """`create` makes the store's folders first, before anything is read, logged or
        locked; `status` and `purge` do not create a store."""
        self.env = env
        self.home = _home(env)
        self.paths = store_paths(store_root(env, current_platform(), self.home))
        if create:
            if purge_in_progress(self.paths):
                raise review.Refused("store-busy")  # a purge is removing the store
            ensure_dirs(self.paths)
        self.cfg = load_config(self.paths.config)

    def connect(self, *, backup: bool = True) -> sqlite3.Connection:
        ensure_dirs(self.paths)
        conn = db.connect(self.paths.db, BUSY_TIMEOUT_S)
        try:
            db.migrate(conn, backup=backup)
        except BaseException:
            conn.close()
            raise
        return conn

    def op_context(self, conn: sqlite3.Connection, item: items.Item) -> OpContext:
        """Checks for a write to `item`, made for a repository whose scope holds it."""
        repos = review.scope_repos(conn, item)
        if not repos:
            raise review.Refused("not-in-scope")
        row = db.repo_get(conn, repos[0])
        return OpContext(
            conn=conn, repo_id=repos[0], tags=list(row.tags) if row else [],
            env_tag=environment_tag(current_platform()),
            in_scope={i.id: i for i in items.in_scope(conn, repos[0])},
            offered=set(), loaded_learned=set(), home=str(self.home),
            prefix=self.cfg.prefix, max_skills=self.cfg.max_skills_per_repo)


class _Progress:
    """The ids a command has changed so far, printed as one line each whatever happens next."""

    def __init__(self) -> None:
        self.verb = ""
        self.ids = []  # type: List[str]
        self.skipped = []  # type: List[Tuple[str, str]]
        self.left = []  # type: List[str]  # kept items whose merge a restore left in place

    def report(self, stdout: TextIO) -> None:
        for item_id in self.ids:
            _say(stdout, "%s %s" % (self.verb, item_id))
        for keep_id in dict.fromkeys(self.left):
            _say(stdout, "merge left in place %s" % keep_id)
        for item_id, reason in dict.fromkeys(self.skipped):
            _say(stdout, "skipped %s %s" % (item_id, reason))


def _retrying(action: Callable[[], None]) -> None:
    """Run `action` again when it meets a concurrent change; `Refused` after the last attempt."""
    for _ in range(RETRIES):
        try:
            action()
            return
        except items.Conflict:
            continue
    raise review.Refused("conflict")


def _read_fields(path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The JSON object in a small regular file, or a reason code.

    A link, a pipe or any other special file is refused without being opened for reading.
    """
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            return None, "file-not-regular"
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    except OSError:
        return None, "file-unreadable"
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (
                os.name != "nt" and (opened.st_dev, opened.st_ino)
                != (before.st_dev, before.st_ino)):
            return None, "file-not-regular"
        chunks = []  # type: List[bytes]
        size = 0
        while size <= FILE_MAX_BYTES:
            chunk = os.read(fd, FILE_MAX_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        return None, "file-unreadable"
    finally:
        os.close(fd)
    if size > FILE_MAX_BYTES:
        return None, "file-too-large"
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except Exception:
        return None, "file-not-json"
    if not isinstance(data, dict):
        return None, "file-bad-fields"
    return data, None


# --- capture, status, pause, backfill and purge --------------------------------------------


def _cwd() -> str:
    return os.getcwd()


def _hook_context(ctx: _Context) -> hook.HookContext:
    return hook.HookContext(env=ctx.env, paths=ctx.paths, cfg=ctx.cfg, home=ctx.home,
                            clock=time.time, spawn=spawn_detached,
                            plugin_root=Path(__file__).resolve().parent.parent.parent)


class _Target(NamedTuple):
    account: Optional[Account]  # None: a scrubbed shell, which cannot tell its account
    repo: Repo
    cwd: str


def _target(ctx: _Context) -> _Target:
    """The account of this shell and the repository of the current folder.

    The account comes from the shell's own environment (`accounts.shell_account`): the
    variable decides when set, absent and not scrubbed is the default account, and scrubbed
    without the variable is None, which a command resolves by `--session`. A session of
    another account is never adopted. A folder outside the top folder its repository names
    (`core.worktree`) is refused as `root-mismatch`."""
    if disabled(ctx.env):
        raise review.Refused("disabled")
    account = shell_account(ctx.env, ctx.home)
    if account is not None and account.skip_reason is not None:
        raise review.Refused(account.skip_reason)
    cwd = _cwd()
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    if not inside(repo.root, cwd):
        log(ctx.paths, "capture-skipped", source="cli", repo=repo.id, reason=hook.ROOT_MISMATCH)
        raise review.Refused(hook.ROOT_MISMATCH)
    return _Target(account, repo, cwd)


def _session(conn: sqlite3.Connection, target: _Target,
             wanted: Optional[str]) -> Optional[sqlite3.Row]:
    """The recorded session a command acts on, or None. `--session` names one of this
    repository (and this shell's account, when it has one). Without it the latest session of
    this shell's account; a shell that cannot tell its account is refused as
    `account-unknown`."""
    if wanted is None:
        if target.account is None:
            raise review.Refused("account-unknown")
        return db.latest_session(conn, target.repo.id, target.account.key)
    session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (wanted,)).fetchone()
    if session is not None and (
            session["repo_id"] != target.repo.id
            or (target.account is not None and db.account_key(session["account"]) != target.account.key)):
        return None
    return session


def _recorded_account(ctx: _Context, session: sqlite3.Row) -> Account:
    """The account recorded for a session, as its transcript path resolves it now; a session
    whose path names another account is refused as `account-unknown`."""
    account = resolve_account(ctx.env, db.session_path(session["transcript_path"]), ctx.home)
    if account.skip_reason is not None or account.key != db.account_key(session["account"]):
        raise review.Refused("account-unknown")
    return account


def _clean_hint(raw: Optional[str], home: Path) -> Optional[str]:
    """One short line of printable text with secrets and the home folder removed, or None."""
    if raw is None:
        return None
    text = " ".join(scrub(raw, str(home)).split())
    text = "".join(c for c in text if c.isprintable())[:HINT_MAX].strip()
    return text or None


def _ensure_repo(conn: sqlite3.Connection, repo: Repo) -> Optional[db.RepoRow]:
    db.repo_insert_if_absent(conn, db.RepoRow(
        id=repo.id, kind=repo.kind, identity=repo.stored_identity, root=repo.stored_root,
        common_dir=repo.stored_common_dir))
    return db.repo_get(conn, repo.id)


def _is_terminal(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False
