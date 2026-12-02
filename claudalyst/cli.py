"""The `claudalyst` command line.

Used by the hook to start a worker and by the in-session learn skill to review, confirm,
remove, restore and correct learned items. Exit codes: 0 done, 1 refused, 2 bad usage.

Help lists commands by task and gives each command its own usage and parameters. Refusals
carry fixed reason codes, with explanations on a terminal. Scripts receive the reason line
(`claudalyst: <code>`), one line per change, or the requested data.
"""

import errno
import itertools
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import (Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set,
                    TextIO, Tuple)

from . import cli_help, db, deliver, hook, items, lifetime, review, settings, sync
from .accounts import Account, config_root_for, resolve_account, shell_account
from .config import disabled, load_config
from .fsutil import atomic_write_text
from .gate import has_exclude_globs, runs_excluded, skip_reason
from .identity import Repo, inside, resolve_repo
from .locks import Lock
from .log import LOG_NAME, log
from .materialized import Rows, checkouts, has_rows
from .paths import (MARKER_TEXT, StorePaths, current_platform, ensure_dirs, home_from_env,
                    purge_in_progress, store_paths, store_root)
from .profile import environment_tag
from .rules import tilde
from .safedir import Dir
from .scrub import scrub
from .spawn import spawn_detached
from .transcript import complete_size, first_cwd, latest_cwd, session_cwd
from .validate import OpContext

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
            from .explain import REASONS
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


def _worker(args: Sequence[str], env: Mapping[str, str], stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--account",))
    account = options.get("--account")
    if words or not account:
        raise _Usage()
    if disabled(env):
        return 0
    from . import worker  # imported here: only a worker needs the runner and the pipeline
    ctx = _Context(env)
    return worker.run_worker(ctx.paths, env, account)


def _upkeep(args: Sequence[str], env: Mapping[str, str], stdout: TextIO) -> int:
    """One upkeep pass for the account: staleness, budgets and queued merge jobs. The account
    key must be one a worker would accept. `--force` runs it although one finished within the
    interval (a manual run); the pass the hook starts does not pass it."""
    words, options = _parse(args, valued=("--account",), switches=("--force",))
    account = options.get("--account")
    if words or not account:
        raise _Usage()
    if disabled(env):
        return 0
    from . import upkeep, worker  # imported here: a hook or a review never needs them
    ctx = _Context(env)
    problem = worker._account_problem(env, account, str(ctx.home))
    if problem is not None:
        return _refuse(stdout, problem)
    with closing(ctx.connect()) as conn:
        db.meta_set(conn, upkeep.TRIED_KEY, repr(time.time()))
        upkeep.run_upkeep(conn, ctx.paths, ctx.cfg, account, time.time(),
                          force=bool(options.get("--force")))
    return 0


def _review(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """review [--page N]: the unreviewed items, and page N of the held edits (the first by
    default)."""
    words, options = _parse(args, valued=("--page",))
    page_no = options.get("--page", "1")
    if words or not _PAGE.match(page_no):
        raise _Usage()
    with closing(ctx.connect()) as conn:
        pg = review.page(conn, proposals_page=int(page_no))
        _say(stdout, review.render_page(pg))  # the items are marked only once this is written
        receipt = review.commit_review(conn, pg)
    _say(stdout, "receipt: " + receipt)  # `confirm --all --receipt` takes it
    return 0


def _proposal(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """proposal ID: what a held edit changes (`review.proposal_text`); it changes nothing."""
    words, _ = _parse(args)
    if len(words) != 1 or not review.valid_proposal_id(words[0]):
        raise _Usage()
    with closing(ctx.connect()) as conn:
        text = review.proposal_text(conn, words[0])
    _say(stdout, text)
    return 0


def _confirm(args: Sequence[str], ctx: _Context, progress: _Progress) -> int:
    words, options = _parse(args, valued=("--receipt",), switches=("--all",))
    receipt = options.get("--receipt")
    if receipt is not None and (not options.get("--all") or not _RECEIPT.match(receipt)):
        raise _Usage()
    if options.get("--all"):
        if words:
            raise _Usage()
        wanted = None  # type: Optional[List[str]]
    else:
        wanted = _ids(words)
    progress.verb = "confirmed"
    with closing(ctx.connect()) as conn:

        def act() -> None:
            review.confirm(conn, wanted, progress.ids, progress.skipped, receipt,
                           paths=ctx.paths)

        _retrying(act)
    # A skipped item of a named list was not confirmed; one of `--all` is only left alone.
    return 1 if progress.skipped and wanted is not None else 0


# An act may report further items it brought back or a merge it left in place.
_Act = Callable[[sqlite3.Connection, StorePaths, str, Optional[str]], Optional[review.Restored]]
# The reason the whole list would be refused, or None.
_Check = Callable[[sqlite3.Connection, List[str], Optional[str]], Optional[str]]


def _check_each(conn: sqlite3.Connection, ids: List[str], repo_id: Optional[str]) -> Optional[str]:
    """`review.check_remove` of each id in turn: the first reason found, or None."""
    for item_id in ids:
        code = review.check_remove(conn, item_id, repo_id)
        if code is not None:
            return code
    return None


def _move(args: Sequence[str], ctx: _Context, progress: _Progress, verb: str, act: _Act,
          check: _Check) -> int:
    """remove, forget and restore: every id is checked first, then each is changed."""
    words, options = _parse(args, valued=("--repo",))
    ids = _ids(words)
    repo_id = _repo(options)
    progress.verb = verb
    with closing(ctx.connect()) as conn:
        code = check(conn, ids, repo_id)
        if code is not None:
            raise review.Refused(code)
        for item_id in ids:
            if item_id in progress.ids:  # already brought back with an earlier item
                continue
            result = []  # type: List[review.Restored]

            def once() -> None:
                result[:] = [r for r in [act(conn, ctx.paths, item_id, repo_id)] if r]

            _retrying(once)
            progress.ids.append(item_id)
            for done in result:
                progress.ids.extend(i for i in done.also if i not in progress.ids)
                if done.left_in_place:
                    progress.left.append(done.left_in_place)
    return 0


def _decide(args: Sequence[str], ctx: _Context, progress: _Progress, accept: bool) -> int:
    """accept and reject: each held edit in turn (`review.accept`, `review.reject`). An accepted
    one prints the id of the item it went to after its own."""
    words, _ = _parse(args)
    if not words or not all(review.valid_proposal_id(w) for w in words):
        raise _Usage()
    progress.verb = "accepted" if accept else "rejected"
    with closing(ctx.connect()) as conn:
        for proposal_id in dict.fromkeys(words):
            target = []  # type: List[str]

            def once() -> None:
                if accept:
                    target[:] = [review.accept(conn, ctx.paths, proposal_id, ctx.cfg,
                                               str(ctx.home))]
                else:
                    review.reject(conn, ctx.paths, proposal_id)

            _retrying(once)
            progress.ids.append(" ".join([proposal_id] + target))
    return 0


def _edit(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, _ = _parse(args)
    if len(words) != 1:
        raise _Usage()
    [item_id] = _ids(words)
    with closing(ctx.connect()) as conn:
        item = items.get(conn, item_id)
    if item is None:
        return _refuse(stdout, "unknown-id")
    if item.status not in items.LIVE:
        return _refuse(stdout, "not-live")
    _say(stdout, json.dumps(review.edit_fields(item), ensure_ascii=True, indent=2))
    return 0


def _save(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--file",))
    if len(words) != 1 or not options.get("--file"):
        raise _Usage()
    [item_id] = _ids(words)
    fields, code = _read_fields(options["--file"])
    if fields is None:
        return _refuse(stdout, code or "file-unreadable")
    notices = []  # type: List[str]
    with closing(ctx.connect()) as conn:

        def act() -> None:
            item = items.get(conn, item_id)
            if item is None:
                raise review.Refused("unknown-id")
            if item.status not in items.LIVE:
                raise review.Refused("no-target")
            verdict = review.save(conn, ctx.paths, item_id, fields, ctx.op_context(conn, item))
            if not verdict.ok:
                raise review.Refused(verdict.reason or "refused")
            notices[:] = verdict.warnings + ([verdict.reason] if verdict.reason else [])

        _retrying(act)
    _say(stdout, "saved " + item_id)
    for warning in notices:
        if warning != review.FILES_PENDING:
            _say(stdout, "Saved with a format warning: " + warning)
    if review.FILES_PENDING in notices:
        _say(stdout, "store files pending repair at the next sync " + item_id)
    return 0


# --- capture, status, pause, backfill and purge --------------------------------------------


def _cwd() -> str:
    return os.getcwd()


def _hook_context(ctx: _Context) -> hook.HookContext:
    return hook.HookContext(env=ctx.env, paths=ctx.paths, cfg=ctx.cfg, home=ctx.home,
                            clock=time.time, spawn=spawn_detached,
                            plugin_root=Path(__file__).resolve().parent.parent)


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


def _capture(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--hint", "--session"))
    wanted = options.get("--session")
    if words or (wanted is not None and not _SESSION_ID.match(wanted)):
        raise _Usage()
    hint = _clean_hint(options.get("--hint"), ctx.home)
    target = _target(ctx)
    hctx = _hook_context(ctx)
    with closing(ctx.connect()) as conn:
        session = _session(conn, target, wanted)
        if session is None:
            raise review.Refused("no-session" if wanted is None else "session-unknown")
        account = (target.account if target.account is not None
                   else _recorded_account(ctx, session))
        row = db.repo_get(conn, target.repo.id)
        path = db.session_path(session["transcript_path"])
        reason = skip_reason(ctx.env, path, target.repo, False, ctx.cfg.exclude_globs)
        if reason in (None, "excluded"):
            # The session is picked by repository, so it may run in another checkout of it
            # than this shell's: exclusion is judged by the folder the session runs in.
            if runs_excluded(path, session["session_id"], ctx.cfg.exclude_globs, GIT_TIMEOUT_S,
                             resolved={target.cwd: target.repo}):
                reason = "excluded"
            elif reason == "excluded":
                raise review.Refused(reason)
        if reason is None and row is not None and row.paused:
            reason = "paused"
        # A capture of a session that runs in an excluded folder, paused or not, skips what
        # the session wrote so far, as a hook's does (`hook.enqueue_segment`), so that text is
        # never learned once the exclusion ends; it is refused all the same. One from an
        # excluded folder of a session that runs elsewhere, or whose folder cannot be told, is
        # refused with nothing changed, as is a paused one: the pause queued what the session
        # wrote before it and the resume skips what it wrote during it, while the session named
        # here may have written nothing since.
        if reason is not None and reason != "excluded":
            raise review.Refused(reason)
        job, why = hook.enqueue_segment(
            hctx, conn, "capture", account, target.repo, target.cwd,
            session["session_id"], path, reason, hint)
    if job is None:
        raise review.Refused(why or "nothing-queued")
    hook.spawn_worker(hctx, account)
    _say(stdout, "queued " + job.id)
    return 0


def _pause_rows(conn: sqlite3.Connection, repo_id: str) -> List[sqlite3.Row]:
    """The sessions recorded under the repository, oldest first."""
    return conn.execute("SELECT session_id, transcript_path, account FROM sessions "
                        "WHERE repo_id = ? ORDER BY last_seen, rowid", (repo_id,)).fetchall()


def _grown(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """True when a session's transcript is larger than its enqueued offset; False when its
    `stat` fails (not written yet, moved away, or unreadable for now)."""
    try:
        size = os.stat(db.session_path(row["transcript_path"])).st_size
    except OSError:
        return False
    return size > db.ledger_get(conn, row["session_id"]).enqueued_offset


def _folders_before_pause(ctx: _Context, repo: Repo, cwd: str) -> Dict[str, Repo]:
    """What each folder the repository's grown sessions run in (`transcript.session_cwd`)
    resolves to now, read before the pause's write transaction, which may wait for the lock:
    this reads transcript tails and runs git, once per folder. The shell's folder `cwd`, which
    resolves to `repo`, is there from the start. Only folders that exist are resolved, and none
    when no exclude glob is set (no folder is judged then). A repository paused already has
    them resolved too: a resume may end that pause before the write transaction begins.
    `_queue_before_pause` judges these folders without git and resolves under the lock only one
    a transcript named since."""
    folders = {cwd: repo}  # type: Dict[str, Repo]
    if not has_exclude_globs(ctx.cfg.exclude_globs):
        return folders
    with closing(ctx.connect()) as conn:
        grown = [(r["session_id"], db.session_path(r["transcript_path"]))
                 for r in _pause_rows(conn, repo.id) if _grown(conn, r)]
    for session_id, path in grown:
        folder = session_cwd(Path(path), session_id)
        if folder is not None and folder not in folders and os.path.isdir(folder):
            folders[folder] = resolve_repo(folder, timeout=GIT_TIMEOUT_S)
    return folders


def _own_checkout(ctx: _Context, path: str, session_id: str, repo_id: str,
                  folders: Dict[str, Repo]) -> Optional[Tuple[Repo, str]]:
    """The checkout of the repository that a session runs in, and its folder: the folder its
    newest records name (`transcript.latest_cwd`), resolved by `folders` (by git when it is not
    there, and kept in it). None when no folder is named or it is gone, or it resolves now to
    another repository, outside its top folder, or to an excluded repository."""
    folder = latest_cwd(Path(path), session_id)
    if folder is None or not os.path.isdir(folder):
        return None
    found = folders.get(folder)
    if found is None:
        found = folders[folder] = resolve_repo(folder, timeout=GIT_TIMEOUT_S)
    if (found.id != repo_id or not inside(found.root, folder)
            or skip_reason({}, None, found, False, ctx.cfg.exclude_globs) is not None):
        return None
    return found, folder


def _queue_before_pause(ctx: _Context, conn: sqlite3.Connection, repo: Repo, cwd: str,
                        folders: Dict[str, Repo]) -> Tuple[float, List[str]]:
    """Queue what each recorded session of the repository wrote before the pause, up to its
    transcript's current complete size (`hook.enqueue_segment`, oldest session first), under
    the account it was recorded with. A session that runs in an excluded folder, judged as
    `_capture` judges it (`gate.runs_excluded`), has what it wrote skipped instead, never
    queued. From an excluded folder, a session that runs in an included checkout of the
    repository is queued under that checkout (`_own_checkout`), which the worker judges, so its
    text from before the pause is kept; one whose newest records name no folder it can read
    is left to the resume. `folders` holds the folders resolved before the write transaction
    (`_folders_before_pause`), so git seldom runs under it, and keeps each one resolved under
    it, so git runs once per folder. The scan for that size is not capped (`before_pause`), so
    a transcript whose last record runs unfinished at or past `transcript.TAIL_SCAN_BYTES` has
    the records complete before that one queued, and the record is left to the resume. Returns
    a time after every job's creation, and every session it looked at, whether its transcript
    could be measured or not (not written yet, moved away, or unreadable for now): any of them
    may write on while paused, so they take part in the pause (`hook.note_paused`). The jobs
    run although the repository is paused (`pipeline.paused_for`), at the account's next
    worker."""
    base = time.time()
    ticks = itertools.count()
    hctx = replace(_hook_context(ctx), clock=lambda: base + next(ticks) * 0.001)
    rows = _pause_rows(conn, repo.id)
    globs = ctx.cfg.exclude_globs
    # Folder -> resolves to an excluded repository: those resolved before the transaction, and
    # this shell's folder, which resolves to `repo`.
    known = {folder: skip_reason({}, None, found, False, globs) == "excluded"
             for folder, found in folders.items()}
    known[cwd] = skip_reason({}, None, repo, False, globs) == "excluded"
    for row in rows:
        if not _grown(conn, row):  # unwritten, moved, unreadable for now, or nothing new
            continue
        path = db.session_path(row["transcript_path"])
        # Judged as `_capture` judges it: by the folder the session runs in.
        reason = skip_reason(ctx.env, path, repo, False, globs)
        if reason not in (None, "excluded"):
            continue
        at = (repo, cwd)  # type: Optional[Tuple[Repo, str]]
        if runs_excluded(path, row["session_id"], globs, GIT_TIMEOUT_S, known, folders):
            reason = "excluded"
        elif reason == "excluded":  # this shell's folder only: queued where the session runs
            at, reason = _own_checkout(ctx, path, row["session_id"], repo.id, folders), None
        if at is None:
            continue
        account = Account(db.account_key(row["account"]), None, None)
        hook.enqueue_segment(hctx, conn, "pause", account, at[0], at[1], row["session_id"],
                             path, reason, before_pause=True)
    return max(time.time(), hctx.clock()), [row["session_id"] for row in rows]


def _paused_at(conn: sqlite3.Connection, repo_id: str) -> Optional[float]:
    try:
        return float(db.meta_get(conn, PAUSED_AT + repo_id) or "")
    except ValueError:
        return None


def _skip_paused_period(conn: sqlite3.Connection, repo_id: str,
                        paused_at: Optional[float]) -> None:
    """Mark the repository's sessions that ran during the pause as enqueued up to their
    transcript's current complete size (`_end_paused_period`), so the bytes written while
    learning was paused are never learned from. A session ran during the pause when it
    started at or after `paused_at` or its transcript changed since then; an older session
    keeps its offset, for `backfill`. Without a recorded pause time every session is
    advanced. A session whose row was last seen before the pause is older unless its
    transcript's `stat` shows a change since then. When that `stat` fails, a session that
    took part in this pause (`hook.note_paused`: the pause looked at it, measurable or not,
    or a capture found the repository paused) is marked
    (`hook.mark_unmeasured`), since it may have written meanwhile; any other keeps its offset
    and is never marked, and a mark an earlier resume left on it loses the size that resume
    saw (`hook.forget_resume_size`). The notes are kept per session and pause, so a session
    noted in another repository's pause stays noted for that resume. A session a capture
    noted as taking part in this pause counts as one of the repository's sessions although
    its start recorded another identity of its folder (one with no remote yet, or known by
    its path while git was slow)."""
    noted = db.pause_noted(conn, repo_id)
    for row in conn.execute("SELECT session_id, transcript_path, last_seen FROM sessions "
                            "WHERE repo_id = ? OR session_id IN (%s)" % db.NOTED_SESSIONS,
                            (repo_id, repo_id)).fetchall():
        session_id = row["session_id"]
        path = Path(db.session_path(row["transcript_path"]))
        took_part = session_id in noted
        if paused_at is not None and row["last_seen"] < paused_at:
            try:
                if os.stat(str(path)).st_mtime < paused_at - MTIME_SLACK_S:
                    continue
            except OSError:
                if took_part:
                    hook.mark_unmeasured(conn, session_id, str(path))
                else:
                    hook.forget_resume_size(conn, session_id)
                continue
        _end_paused_period(conn, session_id, path)


def _end_paused_period(conn: sqlite3.Connection, session_id: str, path: Path) -> None:
    """End, at a resume, the paused period of a session that ran during the pause: the range up
    to its transcript's complete size now is marked taken (`db.ledger_skip`), and a record still
    unfinished now was begun while paused, so it stays paused through its line end
    (`hook.mark_unfinished`). A transcript measured below its enqueued offset was replaced by a
    shorter file, or shrank and grew again while paused: what it holds is kept as paused for the
    shrink (`db.ledger_skip_shorter`). A transcript that cannot be read or measured (its last
    record unfinished at or past `transcript.TAIL_SCAN_BYTES` while it is still being written),
    or is missing (or behind a path through a file), is marked with the size its `stat` gives
    (`hook.mark_unmeasured`), so its first measurement afterward ends the paused period instead
    and queues what follows (`hook.enqueue_segment`): a missing one restored later has its
    paused bytes skipped. A measurement here ends any mark an earlier resume left."""
    try:
        end = complete_size(path)
        seen = os.stat(str(path)).st_size
    except OSError:
        hook.mark_unmeasured(conn, session_id, str(path))
        return
    if end < db.ledger_get(conn, session_id).enqueued_offset:
        db.ledger_skip_shorter(conn, session_id, end)
    else:
        db.ledger_skip(conn, session_id, end)
    hook.mark_unfinished(conn, session_id, seen, end)


class _Found(NamedTuple):
    """A session `_unrecorded_sessions` found by the folder its transcript names first."""
    session_id: str
    path: Path
    mtime: float
    elsewhere: bool  # it runs in a checkout of the repository it is recorded under (`_runs_in`)


def _unrecorded_sessions(ctx: _Context, conn: sqlite3.Connection, repo: Repo, since: float,
                         here: Dict[str, bool]) -> List[_Found]:
    """The transcripts of the repository's sessions that no session start recorded under it
    (one may have found the store busy while the repository was paused, or recorded another
    identity of the same folder: one with no remote yet, or known by its path while git was
    slow), changed at or after `since`. They are found as `backfill` finds them, in the
    projects folders of every account the store recorded a session for and of this shell's,
    by the folder each transcript names. `here` keeps, for each such folder, whether it
    resolves to this repository, so a later scan with it seldom runs git. A session recorded
    under another repository whose newest records name a checkout of that repository,
    verified now under a remote or root-commit identity (`_runs_in`), is found `elsewhere`:
    its first folder may since hold this repository (a reused path), so its offsets are that
    repository's, but it may have typed here during the pause all the same."""
    keys = {db.account_key(r["account"])
            for r in conn.execute("SELECT DISTINCT account FROM sessions")}
    shell = shell_account(ctx.env, ctx.home)
    if shell is not None and shell.skip_reason is None:
        keys.add(shell.key)
    found = []  # type: List[_Found]
    for key in sorted(keys):
        projects = config_root_for(key, ctx.home) / "projects"
        for mtime, name, path in _transcripts(projects, since):
            session_id = name[:-len(".jsonl")]
            if not _SESSION_ID.match(session_id):
                continue
            recorded = db.session_repo(conn, session_id)
            if recorded == repo.id:
                continue
            cwd = first_cwd(path, session_id)
            if cwd is None:
                continue
            if cwd not in here:
                here[cwd] = os.path.isdir(cwd) and _belongs(cwd, repo.id)
            if here[cwd]:
                found.append(_Found(session_id, path, mtime, recorded is not None
                                    and _runs_in(recorded, path, session_id)))
    return found


def _runs_in(repo_id: str, path: Path, session_id: str) -> bool:
    """True when the newest records of the session's transcript (`transcript.latest_cwd`) name
    a folder that resolves now to that repository under a remote or root-commit identity,
    inside its top folder."""
    latest = latest_cwd(path, session_id)
    if latest is None or not os.path.isdir(latest):
        return False
    current = resolve_repo(latest, timeout=GIT_TIMEOUT_S)
    return current.id == repo_id and current.kind != "path" and inside(current.root, latest)


class _Scan(NamedTuple):
    paused_at: Optional[float]  # the pause it was made for; None: not paused, nothing found
    begun: float  # when it began
    found: List[_Found]
    here: Dict[str, bool]  # recorded folder -> resolves to this repository


def _scan_before_resume(ctx: _Context, repo: Repo) -> _Scan:
    """The repository's unrecorded sessions changed since its pause began
    (`_unrecorded_sessions`), read before the resume's write transaction, which may wait for
    the lock: the scan reads transcript heads and runs git."""
    begun = time.time()
    here = {}  # type: Dict[str, bool]
    with closing(ctx.connect()) as conn:
        row = db.repo_get(conn, repo.id)
        paused_at = _paused_at(conn, repo.id)
        if row is None or not row.paused or paused_at is None:
            return _Scan(None, begun, [], here)
        found = _unrecorded_sessions(ctx, conn, repo, paused_at - MTIME_SLACK_S, here)
    return _Scan(paused_at, begun, found, here)


def _end_unrecorded(ctx: _Context, conn: sqlite3.Connection, repo: Repo, scan: _Scan,
                    paused_at: float) -> None:
    """End, under the resume's write transaction, the paused period of the sessions no
    session start recorded under this repository (`_unrecorded_sessions`): those the scan
    before it found, and those changed since that scan began, found again here with its
    folders so git seldom runs under the lock. A scan made for another pause counts for
    nothing, its folders included: all changed since this pause began are found here, and
    their folders are resolved again. A session recorded under this
    repository since is left to `_skip_paused_period`, and one found `elsewhere` keeps its
    offsets. Every session found takes part in this pause (`hook.note_paused`), so the pause
    gate drops its records timed in the pause whichever repository its jobs name
    (`pipeline.pause_windows`): what one found `elsewhere` typed here while paused is never
    learned, while what it wrote before and after the pause still is."""
    same = scan.paused_at == paused_at
    since = max(scan.begun, paused_at) if same else paused_at
    late = _unrecorded_sessions(ctx, conn, repo, since - MTIME_SLACK_S,
                                scan.here if same else {})
    # The latest finding of a session counts: the scan under the lock comes last.
    found = {f.session_id: f for f in (scan.found if same else []) + late}
    for session_id, f in found.items():
        hook.note_paused(conn, session_id, repo.id)
        if not f.elsewhere and db.session_repo(conn, session_id) != repo.id:
            _end_paused_period(conn, session_id, f.path)


def _pause(args: Sequence[str], ctx: _Context, stdout: TextIO, paused: bool) -> int:
    """Pause or resume learning for the current folder, under the identity the hook uses
    (a plain folder is learned from by its path, so it can be paused).

    Pausing first queues what the repository's sessions wrote before it, records the pause
    time in `meta` (`paused-at:<repo>`), and notes the sessions that take part in the pause.
    Resuming skips what the sessions that ran during the pause wrote meanwhile, including
    sessions no session start recorded under the repository (`_scan_before_resume`,
    `_end_unrecorded`), and clears the pause time. Pausing queues only the sessions recorded
    under it: one recorded under another identity of its folder loses its text from before
    the pause when it writes during it. The state check, the queueing and the change are one write
    transaction, so overlapping pauses and resumes run one after another.

    Each pause is also kept in the repository's pause history (`db.pause_begin`,
    `db.pause_end`), which the worker's pause gate reads (`pipeline.pause_windows`). Both read
    their time once they hold the write lock. A pause starts before it queues anything or
    commits, and ends only once the resume's commit is visible, in a transaction of its own,
    so a record written while the pause takes effect, or while the resume's commit waits,
    counts as paused, and a resume that waits for the lock never ends a later pause early. A
    resume stopped between the two leaves the pause open: nothing is learned from the
    repository's sessions until a later resume closes it, and `status` shows the repository
    paused meanwhile."""
    if _parse(args)[0]:
        raise _Usage()
    cwd = _cwd()
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    scan = None if paused else _scan_before_resume(ctx, repo)
    # Resolved before the write transaction, as the resume's scan is: git runs outside it.
    folders = (_folders_before_pause(ctx, repo, cwd) if paused and inside(repo.root, cwd)
               else {})  # type: Dict[str, Repo]
    with closing(ctx.connect()) as conn:
        with db.transaction(conn):
            # One write transaction from the check to the change: a second pause or resume
            # waits for this one and then sees its result.
            row = _ensure_repo(conn, repo)
            was_paused = row is not None and row.paused
            if paused:  # a pause already open is kept as it is
                db.pause_begin(conn, repo.id)
            if paused and not was_paused:
                now = time.time()
                taking_part = []  # type: List[str]
                if inside(repo.root, cwd):  # never queue for a folder outside its root
                    now, taking_part = _queue_before_pause(ctx, conn, repo, cwd, folders)
                db.meta_set(conn, PAUSED_AT + repo.id, repr(now))
                for session_id in taking_part:
                    hook.note_paused(conn, session_id, repo.id)
                db.set_paused(conn, repo.id, True)
            elif not paused and was_paused:
                paused_at = _paused_at(conn, repo.id)
                _skip_paused_period(conn, repo.id, paused_at)
                if paused_at is not None and scan is not None:
                    _end_unrecorded(ctx, conn, repo, scan, paused_at)
                db.set_paused(conn, repo.id, False)
                conn.execute("DELETE FROM meta WHERE key = ?", (PAUSED_AT + repo.id,))
            else:
                db.set_paused(conn, repo.id, paused)
        if not paused:
            db.pause_end(conn, repo.id)
    _say(stdout, ("paused " if paused else "resumed ") + repo.id)
    return 0


def _counts(conn: sqlite3.Connection, where: str, args: Tuple[Any, ...] = ()
            ) -> Dict[str, Dict[str, int]]:
    """Item counts by kind and status for a fixed `where` clause."""
    out = {}  # type: Dict[str, Dict[str, int]]
    for row in conn.execute("SELECT kind, status, COUNT(*) AS n FROM items WHERE " + where
                            + " GROUP BY kind, status", args):
        out.setdefault(row["kind"], {})[row["status"]] = row["n"]
    return out


def _stamp(at: Optional[float]) -> Optional[str]:
    if at is None:
        return None
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _account_view(key: str, home: Path) -> str:
    """An account key as `default`, a path under the home folder, or a fixed placeholder."""
    shown = tilde(key, home)
    return shown if key == "default" or shown.startswith("~") else "<account>"


def _run_view(row: sqlite3.Row, home: Path) -> Dict[str, Any]:
    """One run as a reason code and times; the stored reason is a class name, never text."""
    reason = row["reason"]
    if reason is not None:
        reason = scrub(reason, str(home))
        if not _CODE.match(reason):
            reason = "other"
    return {"job": row["job_id"], "account": _account_view(db.account_key(row["account"]), home),
            "repo": row["repo_id"], "started": _stamp(row["started"]),
            "finished": _stamp(row["finished"]), "outcome": row["outcome"], "reason": reason}


def _pending_jobs(paths: StorePaths) -> int:
    try:
        return sum(1 for p in paths.jobs_pending.iterdir() if p.suffix == ".json")
    except OSError:
        return 0


def _status(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    if _parse(args)[0]:
        raise _Usage()
    repositories = []  # type: List[Dict[str, Any]]
    everywhere = {}  # type: Dict[str, Dict[str, int]]
    runs = []  # type: List[Dict[str, Any]]
    failures = []  # type: List[Dict[str, Any]]
    if ctx.paths.db.exists():  # a machine without a store gets zero counts and creates nothing
        with closing(ctx.connect()) as conn:
            for repo_id in db.repo_ids(conn):
                row = db.repo_get(conn, repo_id)
                if row is None:
                    continue
                # A pause still open counts: a resume stopped before closing it (`_pause`).
                paused = effectively_paused(conn, row.id, row)
                repositories.append({
                    "id": row.id, "root": tilde(row.root, ctx.home), "paused": paused,
                    "items": _counts(conn, "user_scope = 0 AND id IN "
                                           "(SELECT item_id FROM item_repos WHERE repo_id = ?)",
                                     (row.id,)),
                    "sync_conflicts": deliver.stored_conflicts(conn, row.id)})
            everywhere = _counts(conn, "user_scope = 1")
            runs = [_run_view(r, ctx.home) for r in db.recent_runs(conn, RECENT_RUNS)]
            failures = [_run_view(r, ctx.home) for r in conn.execute(
                "SELECT * FROM runs WHERE reason IS NOT NULL OR outcome IN ('dropped', 'lost') "
                "ORDER BY started DESC, rowid DESC LIMIT ?", (RECENT_FAILURES,))]
    data = {
        "store": tilde(str(ctx.paths.root), ctx.home),
        "log": tilde(str(ctx.paths.logs / LOG_NAME), ctx.home),
        "repositories": repositories,
        "everywhere": everywhere,
        "pending_jobs": _pending_jobs(ctx.paths),
        "runs": runs,
        "failures": failures,
    }  # type: Dict[str, Any]
    _say(stdout, json.dumps(data, ensure_ascii=True, indent=2))
    return 0


def _days(value: Optional[str]) -> int:
    if value is None:
        return BACKFILL_DAYS
    if not value.isdecimal() or not 1 <= int(value) <= BACKFILL_DAYS_MAX:
        raise _Usage()
    return int(value)


def _transcripts(root: Path, since: float) -> List[Tuple[float, str, Path]]:
    """`(mtime, name, path)` of the transcripts under `root/*/` changed since `since`, oldest
    first. Links are not followed."""
    found = []  # type: List[Tuple[float, str, Path]]
    try:
        with os.scandir(str(root)) as folders:
            names = [f.path for f in folders if f.is_dir(follow_symlinks=False)]
    except OSError:
        return found
    for folder in names:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                        if mtime >= since:
                            found.append((mtime, entry.name, Path(entry.path)))
        except OSError:
            continue
    found.sort()
    return found


def _belongs(cwd: str, repo_id: str, resolved: Optional[Dict[str, Repo]] = None) -> bool:
    """True when the folder resolves to the repository and lies inside its top folder.
    `resolved` keeps, per folder, what git resolved it to, read before git runs."""
    repo = resolved.get(cwd) if resolved is not None else None
    if repo is None:
        repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
        if resolved is not None:
            resolved[cwd] = repo
    return repo.id == repo_id and inside(repo.root, cwd)


def effectively_paused(conn, repo_id, row):
    return bool(row and row.paused) or any(end is None for _, end in db.pause_intervals(conn, [repo_id], None))


def discover_sessions(ctx: _Context, target: _Target, account: Account, since: float):
    projects = config_root_for(account.key, ctx.home) / "projects"
    here = {}  # type: Dict[str, bool]  # recorded folder -> resolves to this repository
    # Folder -> resolves to an excluded repository; this shell's resolves to one that is not.
    known = {target.cwd: False}
    resolved = {target.cwd: target.repo}  # folder -> what git resolved it to
    for _mtime, name, path in _transcripts(projects, since):
        session_id = name[:-len(".jsonl")]
        cwd = first_cwd(path, session_id) if _SESSION_ID.match(session_id) else None
        if cwd is None:
            continue
        if cwd not in here:
            here[cwd] = os.path.isdir(cwd) and _belongs(cwd, target.repo.id, resolved)
        if here[cwd]:
            # Judged as `_capture` judges it: a session that runs in an excluded folder has
            # what it wrote skipped, never queued.
            excluded = runs_excluded(str(path), session_id, ctx.cfg.exclude_globs,
                                     GIT_TIMEOUT_S, known, resolved)
            yield session_id, cwd, path, excluded


def _backfill(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    _queue_backfill(args, ctx, stdout)
    return 0


def _queue_backfill(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """Queue uncovered sessions and return the number of jobs created."""
    words, options = _parse(args, valued=("--days", "--session"), switches=("--no-worker",))
    wanted = options.get("--session")
    if words or (wanted is not None and not _SESSION_ID.match(wanted)):
        raise _Usage()
    days = _days(options.get("--days"))
    target = _target(ctx)
    base = time.time()
    ticks = itertools.count()
    # Each job is created a moment after the one before, so the queue runs oldest first.
    hctx = replace(_hook_context(ctx), clock=lambda: base + next(ticks) * 0.001)
    queued = covered = 0
    with closing(ctx.connect()) as conn:
        row = _ensure_repo(conn, target.repo)
        reason = skip_reason(ctx.env, None, target.repo, effectively_paused(conn, target.repo.id, row),
                             ctx.cfg.exclude_globs)
        if reason is not None:
            raise review.Refused(reason)
        session = None
        if wanted is not None:
            session = _session(conn, target, wanted)
            if session is None:
                raise review.Refused("session-unknown")
        account = target.account
        if account is None:
            if session is None:
                raise review.Refused("account-unknown")
            account = _recorded_account(ctx, session)
        for session_id, cwd, path, excluded in discover_sessions(ctx, target, account, base - days * DAY_S):
            job, _why = hook.enqueue_segment(hctx, conn, "backfill", account,
                                                 target.repo, cwd, session_id, str(path),
                                                 "excluded" if excluded else None)
            queued += job is not None
            covered += _why == "no-new-data"
        used = db.runs_since(conn, account.key, base - 3600)
    _say(stdout, "queued %d; %d already covered" % (queued, covered))
    if queued:
        waiting = max(0, used + queued - 1) // ctx.cfg.hourly_job_budget
        _say(stdout, "Estimated final batch: %s. Run claudalyst queue to follow it." %
             datetime.fromtimestamp(base + waiting * 3600).strftime("%b %d %H:%M"))
        if "--no-worker" in options:
            _say(stdout, "Use claudalyst run or wait for the next session to start learning.")
        else:
            _say(stdout, "Starting a worker uses your Claude plan.")
            hook.spawn_worker(hctx, account)
    return queued


def _write_settings(ctx: _Context, changes: Mapping[str, str]) -> None:
    """Write the changes and mark the settings offered, in one write; refused on failure."""
    code = settings.write(ctx.paths.config, changes, ctx.paths.locks / settings.LOCK_NAME)
    if code is not None:
        raise review.Refused(code)


def _config(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """`config` prints the settings; `config set KEY VALUE` changes one."""
    if any(a.startswith("-") for a in args[:2]):
        raise _Usage()
    if not args:
        for line in settings.show(ctx.cfg):
            _say(stdout, line)
        return 0
    if len(args) != 3 or args[0] != "set":
        raise _Usage()
    _write_settings(ctx, {args[1]: args[2]})
    _say(stdout, "set %s %s" % (args[1], args[2]))
    return 0


def _init(args: Sequence[str], ctx: _Context, stdout: TextIO, stdin: TextIO) -> int:
    """Offer the settings: asked one by one on a terminal, otherwise listed with how to set
    them. Either way the settings count as offered afterward."""
    if args:
        raise _Usage()
    from .app.ui import Canceled, Ui
    ui = Ui.for_streams(stdin, stdout, ctx.env)
    if ui.interactive:
        from .app.screens import init_flow
        try:
            with ui.workspace(ctx):
                init_flow(ui, ctx)
        except Canceled:
            pass
        return 0
    else:
        chosen = {}  # type: Dict[str, str]
        for line in settings.show(ctx.cfg):
            _say(stdout, line)
        _say(stdout, settings.CHANGE_HINT)
    _write_settings(ctx, chosen)
    return 0


def _is_terminal(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _is_store(paths: StorePaths) -> bool:
    """True when the root is a store: the marker file is there, and `state.db` is either absent
    (a store that only `init` or `config set` has touched) or opens with the expected schema
    version. A root whose marker is gone is a store only while its `state.db` records a purge
    that started (`sync.PURGE_STARTED`): a purge removes the marker before the database, so
    one that stopped in between is still finished by a retry. Nothing is created or written.
    A newer schema raises `db.SchemaTooNew`."""
    try:
        try:
            marked = stat.S_ISREG(os.lstat(str(paths.marker)).st_mode)
        except FileNotFoundError:
            marked = False
        else:
            if not marked:
                return False
            with open(str(paths.marker), encoding="utf-8") as handle:
                if handle.read(len(MARKER_TEXT) + 1) != MARKER_TEXT:
                    return False
        try:
            mode = os.lstat(str(paths.db)).st_mode
        except FileNotFoundError:
            return marked
        if not stat.S_ISREG(mode):
            return False
        conn = sqlite3.connect(paths.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if not marked and conn.execute("SELECT 1 FROM meta WHERE key = ?",
                                           (sync.PURGE_STARTED,)).fetchone() is None:
                return False
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    if version > db.SCHEMA_VERSION:
        raise db.SchemaTooNew("schema %d is newer than %d" % (version, db.SCHEMA_VERSION))
    return version >= 1


def _checkout_repo(conn: sqlite3.Connection, repo_id: str, root: str) -> Repo:
    row = db.repo_get(conn, repo_id)
    return (Repo(repo_id, "path", "", root, None) if row is None
            else Repo(row.id, row.kind, row.identity, root, row.common_dir))


def _purge_checkout(ctx: _Context, conn: sqlite3.Connection, repo_id: str, root: str) -> bool:
    """Remove the learned folders of one checkout of a repository (`sync.remove_all_learned`);
    True when that finished. A folder left in place holds files the user changed or added
    (`user-files-kept`), or its SKILL.md no longer carries the id it recorded (`no-id`,
    `foreign-id`): it is added to `purge-kept`, with its identity and that of its skills
    folder, in the transaction that drops its row (`sync.record_purge_kept`; the record is
    built where the row is dropped), so a purge stopped at any point still names it once it
    finishes (an ordinary run that drops the row of a folder that stays records it too). A
    missing checkout, and a recorded folder that is not known to be the one written (its
    identity is another: a moved checkout whose path another repository holds now), keep
    their rows and are not touched, so the checkout is named as skipped. Not finished when the
    lock was busy or a removal failed or met a link: the rows are then still the record of
    which folders are ours."""
    report = sync.remove_all_learned(
        conn, ctx.paths, _checkout_repo(conn, repo_id, root), ctx.home,
        ctx.home / ".claude" / "skills", lambda kept: sync.record_purge_kept(conn, kept))
    return not report.busy and not any(
        c.kind in (sync.UNSAFE_PATH, sync.IO_ERROR) for c in report.conflicts)


def _still_kept(conn: sqlite3.Connection, also: Sequence[sync.KeptFolder] = ()
                ) -> Tuple[List[sync.KeptFolder], List[Path]]:
    """The recorded kept folders a finished purge names, with `also` (those a purge that
    stopped after its database went left beside the store, `_left_beside`), and the
    checkouts it names as skipped because a kept folder is no longer found where it was
    kept (`_judge_kept`). A kept folder recorded by a row again is not named: its checkout's
    purge handles it."""
    recorded = set()  # type: Set[Path]
    for repo_id, root in checkouts(conn):
        skills = Path(root) / ".claude" / "skills"
        rows = Rows(conn, repo_id, root)
        recorded.update(skills / f for state in rows.by_state.values() for f in state)
    records = sync.purge_kept(conn)
    seen = {k.folder for k in records}
    return _judge_kept([k for k in records + [k for k in also if k.folder not in seen]
                        if k.folder not in recorded])


def _judge_kept(records: Sequence[sync.KeptFolder]
                ) -> Tuple[List[sync.KeptFolder], List[Path]]:
    """The kept folders to name, and the checkouts to name as skipped, of `records`.

    A kept folder is named while it is there and not empty (a record that outlived a refused
    purge can name a folder the user deleted since). One the user emptied since it was kept is
    removed here (`_removed_if_empty`), as a removal removes a recorded folder found empty. A
    record without an identity is named while a folder is there, and never removed.
    When the folder there is not the one kept (gone, or another identity), what decides is
    the skills folder that held it (`_skills_moved`): the same one means the user deleted or
    replaced the folder, which is not named; a missing or different one (the checkout moved,
    unmounted, or replaced by another repository or clone) names the checkout as skipped,
    since the user's files are wherever the checkout went. Nothing at such a path is touched.
    """
    named = []  # type: List[sync.KeptFolder]
    missing = []  # type: List[Path]
    for kept in records:
        try:
            st = os.lstat(str(kept.folder))  # type: Optional[os.stat_result]
        except FileNotFoundError:
            st = None
        except OSError:
            named.append(kept)  # it cannot be checked: named, never removed
            continue
        identity = kept.identity
        if st is not None and (identity is None or (st.st_dev, st.st_ino) == identity):
            if identity is None or not _removed_if_empty(kept.folder, identity):
                named.append(kept)
        elif _skills_moved(kept):
            checkout = kept.folder.parent.parent.parent  # <checkout>/.claude/skills/<name>
            if checkout not in missing:
                missing.append(checkout)
    return named, missing


def _skills_moved(kept: sync.KeptFolder) -> bool:
    """True when the skills folder that held a kept folder is not at its path now: it is
    missing, it cannot be checked, or it is another folder (its identity is not the recorded
    one). False for the same folder, and for a record without that identity (an older
    record), whose missing folder the user is taken to have deleted."""
    try:
        st = os.lstat(str(kept.folder.parent))
    except OSError:
        return True
    return kept.skills is not None and (st.st_dev, st.st_ino) != kept.skills


def _removed_if_empty(folder: Path, identity: Tuple[int, int]) -> bool:
    """Remove a recorded kept folder that is now empty; True when it went. Only the folder that
    was kept (its `identity`, `st_dev` and `st_ino`), reached without a link (its real path is
    the recorded one), is removed: anything else, and a folder that is not empty, stays. The
    removal is relative to the open parent folder (`safedir.Dir`), as every other write into a
    checkout is."""
    parent = str(folder.parent)
    try:
        if os.path.realpath(parent) != parent:
            return False
        with Dir.root(parent) as skills:
            st = skills.stat(folder.name)
            if st is None or not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != identity:
                return False
            skills.rmdir(folder.name)
    except OSError:
        return False
    return True


def _skipped_missing(conn: sqlite3.Connection, repo_id: str, root: str) -> bool:
    """True when rows of the checkout are left after its purge finished. That purge drops every
    row it reaches, so the checkout or its skills folder was not there (moved, renamed, or
    unmounted: an unmounted mount point can leave an empty folder), or a learned folder there
    was not the one written (another repository holds the path now). Its learned folders are
    elsewhere or come back with it, and the user deletes them by hand."""
    return has_rows(conn, repo_id, root)


def _shown_path(path: Path, home: Path) -> str:
    """A path for one output line: under the home folder as `~/...`, quoted as JSON when it
    holds a character that cannot be printed (a line break, say)."""
    text = tilde(str(path), home)
    return text if text.isprintable() else json.dumps(text)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _remove_folder(folder: Path) -> bool:
    """Remove a store folder (or the link that stands for it); False when that failed."""
    try:
        if folder.is_symlink():
            folder.unlink()
        elif folder.is_dir():
            shutil.rmtree(str(folder))
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


_RootId = Tuple[int, int, int, int]  # the root's entry (a link, maybe), then its real folder


class _Left(NamedTuple):
    """What a purge leaves for the user: the kept folders and the skipped checkouts it names.
    Read back from the record beside the store (`_left_beside`), it also carries the identity
    of the root that purge was removing (`_root_identity`) and the token it put in that root
    (`_set_token`), each None in a record without one."""
    kept: List[sync.KeptFolder]
    missing: List[Path]
    root: Optional[_RootId] = None
    token: Optional[str] = None


def _remove_store(paths: StorePaths, release: Callable[[], None],
                  database_gone: Callable[[], None], left: _Left) -> bool:
    """Remove the store's own known entries; True when none is left.

    `release` gives up the locks the caller holds; it is called before the `locks` folder is
    removed, which goes last among the folders. Then `left` is written beside the store
    (`_write_left`; nothing more is removed when that fails), and the purging mark, the
    marker, the database's sidecars and the database go, in that order, each only once the one
    before it went: until the database goes, it holds the notices `left` describes and the
    purge's start (`sync.PURGE_STARTED`), by which a retry recognizes the store even without
    its marker (`_is_store`); from then on the record beside the store does, until the purge
    that finishes has named them. `database_gone` is called once the database is removed.
    Then the root goes (`_remove_root`).
    """
    failed = False
    for folder in (paths.skills, paths.archive, paths.logs, paths.worker_cwd,
                   paths.jobs_pending.parent):
        failed = not _remove_folder(folder) or failed
    release()
    failed = not _remove_folder(paths.locks) or failed
    try:
        _unlink(paths.config)
    except OSError:
        failed = True
    if failed or _store_entries_left(paths) or not _write_left(paths, left):
        return False
    # The database last, its sidecars just before it (the caller closed it, checkpointed): any
    # of these that cannot go keeps the database, with the notices a retry prints.
    for last in [paths.purging, paths.marker] + [
            Path(str(paths.db) + s) for s in ("-journal", "-wal", "-shm", "")]:
        try:
            _unlink(last)
        except OSError:
            return False  # the database stays, so a retry still finds a store and its notices
    database_gone()
    return _remove_root(paths, left)


def _remove_root(paths: StorePaths, left: _Left) -> bool:
    """Remove the store root, which goes only when nothing is in it (a linked store: the real
    folder first, then the link); True when it is gone, or when only entries that are not the
    store's keep it. When the store's own entries came back meanwhile (a writer that does not
    hold the store lock), it is marked as a store again, with `left` recorded, so a later
    purge finishes and still names them (False). A root that cannot be removed for another
    reason, with none of the store's entries in it, is True as well: the purge that finished
    names it (`_say_root_left`), since a retry cannot remove it either."""
    root = paths.root
    try:
        if root.is_symlink():
            try:
                root.resolve().rmdir()
            except FileNotFoundError:
                pass  # gone already: a purge stopped between the two
            root.unlink()
        else:
            root.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        if _store_entries_left(paths):
            _mark_store_again(paths, left)
            return False
    return True


_LEFT_NAME = "purge-left.json"  # beside the store, in the store-lifetime lock's folder
# An extended attribute of the root's folder (the one a link reaches), set just before the
# record beside it is written: a random token, also in that record, by which a retry knows the
# root is the one that purge was removing (`_root_is_recorded`). It goes with the folder when
# the folder is moved, and a folder made at the root's path since, even one given the old
# root's (`st_dev`, `st_ino`), does not have it. Unlike a file, it leaves the emptied root
# empty, so an operation that makes the store again there still marks it (`ensure_dirs`).
_TOKEN_ATTR = "user.claudalyst.purge"
_NO_ATTR = frozenset(e for e in (getattr(errno, "ENODATA", None), getattr(errno, "ENOATTR", None),
                                 errno.ENOTSUP, errno.EOPNOTSUPP) if e is not None)


def _set_token(root: Path) -> Optional[str]:
    """Give the root's folder a new token (`_TOKEN_ATTR`); None when its file system, or this
    platform, has no such attributes, or setting it failed: a retry then cannot identify the
    root and leaves it (`_root_is_recorded`)."""
    token = secrets.token_hex(16)
    try:
        os.setxattr(str(root), _TOKEN_ATTR, token.encode("ascii"))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    return token


def _token_of(root: Path) -> Optional[str]:
    """The token of the root's folder (`_TOKEN_ATTR`), or None when it has none. Raises
    OSError when it cannot be read."""
    try:
        value = os.getxattr(str(root), _TOKEN_ATTR)  # type: ignore[attr-defined]
    except AttributeError:
        return None
    except OSError as exc:
        if exc.errno in _NO_ATTR:
            return None
        raise
    try:
        return value.decode("ascii")
    except UnicodeDecodeError:
        return None


def _left_path(paths: StorePaths) -> Path:
    return lifetime.lock_dir(paths) / _LEFT_NAME


def _root_identity(root: Path) -> _RootId:
    """The identity (`st_dev`, `st_ino`) of the entry at the root's path, then that of the
    folder it is (the folder a link reaches; the same entry otherwise). Raises OSError."""
    entry, real = os.lstat(str(root)), os.stat(str(root))
    return (entry.st_dev, entry.st_ino, real.st_dev, real.st_ino)


def _write_left(paths: StorePaths, left: _Left) -> bool:
    """Record what a purge leaves (`left`) beside the store, outside its root, replacing an
    earlier record, with the identity of the root (`_root_identity`) and a new token, given to
    the root first (`_set_token`), by which a retry knows the root at that path is still the
    one this purge was removing; False when that failed."""
    token = _set_token(paths.root)
    try:
        record = {"kept": [sync.kept_value(k) for k in left.kept],
                  "missing": [str(r) for r in left.missing],
                  "root": list(_root_identity(paths.root)), "token": token}
        atomic_write_text(_left_path(paths), json.dumps(record))
    except (OSError, ValueError):
        return False
    return True


def _left_beside(paths: StorePaths) -> Optional[_Left]:
    """What a purge recorded beside the store before it removed the store's database
    (`_write_left`): a purge that stopped after that point left it, and the purge that
    finishes names it and then removes it. None when no record is there. One that is there but
    cannot be read, or is not of the form `_write_left` writes, refuses the purge as
    `purge-incomplete` and is kept: the notices it holds are never dropped unread."""
    path = _left_path(paths)
    try:
        with open(str(path), encoding="utf-8") as handle:
            record = json.load(handle)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        raise review.Refused("purge-incomplete")
    kept = record.get("kept") if isinstance(record, dict) else None
    missing = record.get("missing") if isinstance(record, dict) else None
    if not isinstance(kept, list) or not isinstance(missing, list):
        raise review.Refused("purge-incomplete")
    entries = [sync.kept_entry(e) for e in kept]
    folders = [k for k in entries if k is not None]
    if len(folders) != len(kept) or not all(isinstance(r, str) for r in missing):
        raise review.Refused("purge-incomplete")
    root = record.get("root")  # absent from an older record: its root is never identified
    if root is not None and not (isinstance(root, list) and len(root) == 4 and all(
            isinstance(n, int) and not isinstance(n, bool) for n in root)):
        raise review.Refused("purge-incomplete")
    token = record.get("token")  # likewise
    if token is not None and not isinstance(token, str):
        raise review.Refused("purge-incomplete")
    return _Left(folders, [Path(r) for r in missing],
                 None if root is None else (root[0], root[1], root[2], root[3]), token)


def _drop_left_beside(path: Path) -> None:
    """Remove the record beside the store (at `path`, `_left_path` taken while a linked
    store's link was still there) once the purge that finished named it. One that cannot be
    removed is named again by the next purge, which finds nothing else to do."""
    try:
        _unlink(path)
    except OSError:
        pass


def _store_entries_left(paths: StorePaths) -> bool:
    """True when one of the store's own folders or its configuration is in the root."""
    return any(os.path.lexists(str(entry)) for entry in (
        paths.skills, paths.archive, paths.logs, paths.worker_cwd, paths.jobs_pending.parent,
        paths.locks, paths.config))


_PURGE_SKIPPED = "purge-skipped"  # `meta`: checkouts a purge named as skipped, for its retry


def _mark_store_again(paths: StorePaths, left: _Left) -> None:
    """Write the marker and a database recording the purge's start and what it leaves (`left`),
    which `_is_store` recognizes and a retry names again."""
    try:
        try:
            with open(str(paths.marker), "x", encoding="utf-8") as handle:
                handle.write(MARKER_TEXT)
        except FileExistsError:
            pass
        with closing(db.connect(paths.db, BUSY_TIMEOUT_S)) as conn:
            db.migrate(conn)
            with db.transaction(conn):
                db.meta_set(conn, sync.PURGE_STARTED, "1")
                for kept in left.kept:
                    sync.record_purge_kept(conn, kept)
                db.meta_set(conn, _PURGE_SKIPPED, json.dumps([str(r) for r in left.missing]))
    except (OSError, sqlite3.Error):
        pass


def _skipped_before(conn: sqlite3.Connection) -> List[Path]:
    """The checkouts an earlier purge named as skipped and recorded (`_mark_store_again`)."""
    try:
        listed = json.loads(db.meta_get(conn, _PURGE_SKIPPED) or "[]")
    except ValueError:
        return []
    return [Path(r) for r in listed if isinstance(r, str)] if isinstance(listed, list) else []


def _take_store_locks(ctx: _Context) -> Optional[List[Lock]]:
    """The upkeep lock and every worker slot lock, taken the way a worker takes its own (same
    stale rule), or None, with nothing held, when one of them is busy. A worker holds a slot
    for its whole life, so holding all of them means none is running."""
    from . import upkeep_due, worker  # imported here: only a purge needs the lock names
    stale = max(worker.LOCK_STALE_S, 3.0 * ctx.cfg.model_timeout_s)
    ctx.paths.locks.mkdir(parents=True, exist_ok=True)
    names = {"slot-%d.lock" % i for i in range(max(ctx.cfg.max_workers, 2))}
    names.update(p.name for p in ctx.paths.locks.glob("slot-*.lock"))
    wanted = [Lock(ctx.paths.locks / n, stale) for n in sorted(names)]
    wanted.append(Lock(ctx.paths.locks / upkeep_due.LOCK_NAME, stale))
    held = []  # type: List[Lock]
    for lock in wanted:
        if not lock.acquire():
            for taken in held:
                taken.release()
            return None
        held.append(lock)
    return held


def _mark_purging(paths: StorePaths) -> None:
    """Mark the store as being purged; hooks and commands see it and leave the store alone."""
    with open(str(paths.purging), "w", encoding="utf-8") as handle:
        handle.write("purging\n")


def _purge(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, switches=("--yes",))
    if words:
        raise _Usage()
    if not options.get("--yes"):
        raise review.Refused("needs-yes")
    if not _is_store(ctx.paths) and _left_beside(ctx.paths) is None:
        raise review.Refused("not-a-store")
    # Held exclusively through the final step: no operation starts until the root is gone.
    hold = lifetime.acquire_exclusive(ctx.paths)
    if hold is None:
        raise review.Refused("store-busy")
    # Beside the folder a linked store's link reaches, found through the link before it goes.
    left_file = _left_path(ctx.paths)
    try:
        before = _left_beside(ctx.paths)
        identified = True
        if _is_store(ctx.paths):
            left = _purge_held(ctx, hold, stdout, before)
        elif before is not None:
            left, identified = _finish_purge(ctx, before, stdout)
        else:
            raise review.Refused("not-a-store")
        _say(stdout, "purged")
        _say_left(stdout, ctx, left)
        if identified:
            _say_root_left(stdout, ctx)
        else:
            _say_root_unidentified(stdout, ctx)
        _drop_left_beside(left_file)  # named now: nothing is left to finish
    finally:
        hold()
    return 0


def _finish_purge(ctx: _Context, before: _Left, stdout: TextIO) -> Tuple[_Left, bool]:
    """Finish a purge that stopped after the store's database went: only the root was left to
    remove (`_remove_left_root`; nothing that is not known to be the purge's own leftover is
    removed, and no marker or database is written there). What it left (`before`) is judged
    again as a finished purge judges its records (`_judge_kept`), and returned to be named,
    with False when the root at the store's path is not known to be the one that purge was
    removing (`_root_is_recorded`: moved, or deleted and made again, since, or a record without
    its identity): nothing at that path is touched, and the purge ends naming it, since no
    retry can identify it either. A root that cannot be checked refuses the purge."""
    kept, went = _judge_kept(before.kept)
    left = _Left(kept, before.missing + [r for r in went if r not in before.missing])
    try:
        ours = _root_is_recorded(ctx.paths.root, before)  # type: Optional[bool]
    except OSError:
        ours = None
    if ours is None or (ours and not _remove_left_root(ctx.paths)):
        _say_left(stdout, ctx, left)
        raise review.Refused("purge-incomplete")
    return left, ours


def _root_is_recorded(root: Path, before: _Left) -> bool:
    """True when the root at its path is the one a purge recorded (`before`): its identity
    (`_root_identity`) is the recorded one, and its folder has the recorded token
    (`_set_token`), which a folder made at that path since does not, even one given the old
    identity, as a file system that reuses a freed inode number gives it; True too when
    nothing is there. False for any other entry, for any entry when the record has no identity
    or no token, and for a link whose folder went (a purge stopped between the two: it is
    named, for the user to delete). Raises OSError when it cannot be checked."""
    recorded = before.root
    try:
        entry = os.lstat(str(root))
    except FileNotFoundError:
        return True  # nothing there to remove
    if recorded is None or before.token is None or (entry.st_dev, entry.st_ino) != recorded[:2]:
        return False
    if stat.S_ISLNK(entry.st_mode):
        try:
            real = os.stat(str(root))
        except FileNotFoundError:
            return False
        if (real.st_dev, real.st_ino) != recorded[2:]:
            return False
    elif recorded[:2] != recorded[2:]:
        return False
    return _token_of(root) == before.token


def _remove_left_root(paths: StorePaths) -> bool:
    """Remove the root a purge left once its database went, when the root is not a store
    (`_is_store`); True when it is gone, or when only entries that are not the store's keep it
    (as `_remove_root` judges a purge that did not stop). The record beside the store alone
    never makes a folder a store: the store's own folders are removed only when each of them
    holds nothing but empty folders (`_empty_tree`; removed with `os.rmdir`, which removes
    nothing else), and the root only when it is then empty (a linked store: the real folder
    first, then the link). Any other store entry (a folder that holds a file or a link, a link,
    the configuration) is in the way, and nothing is removed (False): it may be the user's, in
    a folder made at the root's path since."""
    entries = [str(e) for e in (paths.skills, paths.archive, paths.logs, paths.worker_cwd,
                                paths.jobs_pending.parent, paths.locks)]
    try:
        if os.path.lexists(str(paths.config)):
            return False
        trees = [_empty_tree(e) for e in entries if os.path.lexists(e)]
        if any(t is None for t in trees):
            return False
        for tree in trees:
            for folder in tree or ():
                os.rmdir(folder)
    except OSError:
        return False
    root = paths.root
    try:
        if root.is_symlink():
            try:
                root.resolve().rmdir()
            except FileNotFoundError:
                pass  # gone already: a purge stopped between the two
            root.unlink()
        else:
            root.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        return not _store_entries_left(paths)
    return True


def _empty_tree(top: str) -> Optional[List[str]]:
    """The folders of the tree at `top`, deepest first, when it holds folders only (no file, no
    link, `top` itself not a link); None otherwise. An error listing it raises OSError."""
    if os.path.islink(top) or not os.path.isdir(top):
        return None
    folders = []  # type: List[str]

    def fail(error: OSError) -> None:
        raise error

    for folder, subfolders, files in os.walk(top, topdown=False, onerror=fail):
        if files or any(os.path.islink(os.path.join(folder, d)) for d in subfolders):
            return None
        folders.append(folder)
    return folders


def _say_left(stdout: TextIO, ctx: _Context, left: _Left) -> None:
    """The lines naming what a purge left for the user to delete by hand."""
    for kept in left.kept:
        _say(stdout, "kept %s: it holds files changed or added since Claudalyst wrote it; "
                     "delete it by hand" % _shown_path(kept.folder, ctx.home))
    for root in left.missing:
        _say(stdout, "skipped %s: Claudalyst did not find the learned folders it wrote there "
                     "(the checkout was moved or unmounted, or another repository holds its "
                     "path now); delete them by hand where you find them"
             % _shown_path(root, ctx.home))


def _say_root_left(stdout: TextIO, ctx: _Context) -> None:
    """The line naming the store root when a finished purge emptied it but could not remove it
    (its parent folder, or the link's, does not allow it, or it is a mount point): no retry can
    remove it either, so the purge ends there and the user removes it by hand. A root still
    holding entries that are not the store's stays as the user's, unnamed. A root that cannot be
    listed is named without the claim that it is empty."""
    root = str(ctx.paths.root)
    try:
        if not os.path.lexists(root) or (os.path.isdir(root) and os.listdir(root)):
            return
    except OSError:
        # It is there and cannot be listed, so it is not known to be empty: a neutral line
        # that does not tell the user to delete what may hold their files.
        _say(stdout, "left %s: Claudalyst could not remove this folder or look inside it; "
                     "check it, and delete it by hand if nothing of yours is in it"
             % _shown_path(ctx.paths.root, ctx.home))
        return
    _say(stdout, "left %s: Claudalyst emptied the store folder but could not remove it; "
                 "delete it by hand" % _shown_path(ctx.paths.root, ctx.home))


def _say_root_unidentified(stdout: TextIO, ctx: _Context) -> None:
    """The line naming the folder at the store root's path when the purge that finished could
    not identify it as the store it was removing, and left it as it is."""
    _say(stdout, "left %s: Claudalyst could not identify this folder as the store it was "
                 "purging (it was moved or replaced, or the stopped purge had begun removing "
                 "it), so it did not touch it; delete the store folder by hand, here if this "
                 "is it, or wherever it went" % _shown_path(ctx.paths.root, ctx.home))


def _purge_held(ctx: _Context, hold: lifetime.ExclusiveHold, stdout: TextIO,
                before: Optional[_Left] = None) -> _Left:
    """The purge itself, under the exclusive store-lifetime hold, which it refreshes before
    each checkout; the learned folders kept for the user's files, with those an earlier purge
    that did not finish kept (`_still_kept`, and `before`, what one recorded beside the store
    before its database went), and the checkouts skipped because they were missing or
    replaced while learned folders were recorded there (`_skipped_missing`, and `_still_kept`
    for a kept folder no longer found where it was kept).
    A hold found lost at a refresh (another purge took it over) stops the purge there, and
    right before the store is removed, a shared holder that got in meanwhile (`hold.confirm`)
    stops it too: both refuse it as `store-busy`, with the store and its marker kept for a
    retry. A removal that fails after the database is gone prints the kept and skipped lines
    on `stdout` before refusing as `purge-incomplete`; the record beside the store, and the
    store marked again when its entries came back, keep them for the retry (`_remove_store`).
    """
    locks = _take_store_locks(ctx)
    if locks is None:
        raise review.Refused("store-busy")

    def release() -> None:
        for lock in locks:
            lock.release()

    try:
        _mark_purging(ctx.paths)
        complete = True
        with closing(ctx.connect(backup=False)) as conn:
            # Until the store is gone, an ordinary run that drops the row of a folder that stays
            # records it (`sync._purge_recorder`), so a retry still names it.
            db.meta_set(conn, sync.PURGE_STARTED, "1")
            missing = _skipped_before(conn)
            if before is not None:
                missing.extend(r for r in before.missing if r not in missing)
            for repo_id, root in checkouts(conn):  # a main checkout, its work trees, clones
                if not hold.refresh():
                    raise review.Refused("store-busy")
                done = _purge_checkout(ctx, conn, repo_id, root)
                complete = done and complete
                if done and Path(root) not in missing and _skipped_missing(conn, repo_id, root):
                    missing.append(Path(root))
            kept, went = _still_kept(conn, before.kept if before is not None else ())
            missing.extend(r for r in went if r not in missing)
            # Everything into the database file, so its sidecars can go first.
            complete = _checkpointed(conn) and complete
        left = _Left(kept, missing)
        if not hold.confirm():
            raise review.Refused("store-busy")
        gone = []  # type: List[bool]
        if not complete or not _remove_store(ctx.paths, release, lambda: gone.append(True),
                                             left):
            if gone:  # the database went: named here too, in case the store was not marked
                _say_left(stdout, ctx, left)
            raise review.Refused("purge-incomplete")
        return left
    finally:
        release()
        try:
            _unlink(ctx.paths.purging)  # a purge that did not finish blocks nobody
        except OSError:
            pass


def _checkpointed(conn: sqlite3.Connection) -> bool:
    """Copy the write-ahead log into the database file; False when that did not finish."""
    try:
        busy, log, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        return False
    return not busy and log == done


COMMANDS = frozenset((
    "worker", "upkeep", "review", "confirm", "remove", "forget", "restore", "accept", "reject",
    "proposal", "edit", "save", "list", "show", "queue", "retry", "run",
    "capture", "status", "pause", "resume", "backfill", "config", "init", "purge"))
# About the installation itself, not the store: they hold no store lock.
_LIFECYCLE = frozenset(("version", "--version", "launcher", "update", "uninstall"))


def _dispatch(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
              progress: _Progress, stdin: TextIO) -> int:
    """Run a command holding the store shared (`lifetime`), so a purge never removes the store
    under it; a purge in progress refuses it as `store-busy`. `purge` takes the exclusive hold
    itself; a command that only reads and finds no store takes none."""
    if command in _LIFECYCLE:
        return _lifecycle_command(command, args, env, stdout, progress, stdin)
    if command and command not in COMMANDS:
        raise _Usage()
    if command == "purge":
        return _dispatch_held(command, args, env, stdout, progress, stdin)
    paths = store_paths(store_root(env, current_platform(), _home(env)))
    if not paths.root.exists() and (command == "status" or (command == "config" and not args)):
        return _dispatch_held(command, args, env, stdout, progress, stdin)
    with lifetime.shared(paths) as held:
        if not held:
            raise review.Refused("store-busy")
        return _dispatch_held(command, args, env, stdout, progress, stdin)


def _lifecycle_command(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
                       progress: _Progress, stdin: TextIO) -> int:
    from . import lifecycle
    from .app import launcher
    words, options = _parse(args, switches=("--purge", "--yes") if command == "uninstall" else ())
    if words:
        raise _Usage("This command takes no positional arguments.")

    def say(text: str) -> None:
        _say(stdout, text)
    if command in ("version", "--version"):
        say("claudalyst " + lifecycle.version())
        return 0
    home = _home(env)
    if command == "launcher":
        target = launcher.install(home, env)
        say("Terminal command installed\n  " + _shown_path(target, home))
        if not launcher.on_path(env):
            say("\nShell PATH\n  " + launcher.PATH_ADVICE.replace("\n", "\n  "))
        return 0
    if command == "update":
        lifecycle.update(env, home, say)
        return 0
    lifecycle.claude_path(env)  # refused as `no-claude` before anything is asked or removed
    root = store_root(env, current_platform(), home)
    purge = bool(options.get("--purge"))
    if not options.get("--yes"):
        if not (_is_terminal(stdin) and _is_terminal(stdout)):
            raise review.Refused("needs-yes")
        say("Uninstall Claudalyst")
        say("  Delete Claudalyst's store and the learned files it can safely remove." if purge else
            "  Keep what Claudalyst learned in " + _shown_path(root, home))
        stdout.write("\nContinue? [y/N] ")
        stdout.flush()
        if stdin.readline().strip().lower() not in ("y", "yes"):
            say("Nothing was changed.")
            return 0
    if purge and (root.exists() or _left_beside(store_paths(root)) is not None):
        _dispatch("purge", ["--yes"], env, stdout, progress, stdin)
    lifecycle.uninstall(env, home, say)
    if not purge and root.exists():
        say("\nLearnings\n  Saved in %s. Reinstall to use them again." % _shown_path(root, home))
    return 0


def _app_command(command, args, ctx, stdout, stdin):
    from dataclasses import asdict
    from .app import data, screens
    from .app.ui import Ui
    ui = Ui.for_streams(stdin, stdout, ctx.env)
    if not command:
        return screens.run(ui, ctx)
    words, flags = _parse(args, valued=("--page", "--filter", "--sort") if command == "list" else (),
                          switches=("--yes",) if command == "run" else
                          ("--json",) if command in ("list", "show", "queue") else ())
    if len(words) != int(command in ("show", "retry")):
        raise _Usage()
    if command in ("retry", "run"):
        if command == "retry":
            data.retry(ctx, words[0])
            result = screens.launch(ctx, words[0])
            ui.line("The job is due now. " + result.message)
            started = result.started
        else:
            started = screens.start(ui, ctx)
        if not started:
            raise review.Refused("worker-spawn-failed")
        return 0
    if command == "list":
        chosen, sort, page = flags.get("--filter", "all"), flags.get("--sort", "updated"), flags.get("--page", "1")
        if chosen not in data.FILTERS or sort not in data.SORTS or not page.isdecimal() or int(page) < 1:
            raise _Usage()
        pg = data.items_page(ctx, chosen, int(page), sort=sort)
        payload = asdict(pg)
        if "--json" not in flags:
            ui.table(("ID", "State", "Title", "Scope"),
                     [[r.id, r.state, r.title, r.scope] for r in pg.rows])
            return 0
    elif command == "queue":
        view = data.queue(ctx, time.time())
        payload = asdict(view)
        if "--json" not in flags:
            screens.queue_rows(ui, view)
            return 0
    else:
        payload = data.item_detail(ctx, words[0])
        if "--json" not in flags:
            screens.show_detail(ui, payload)
            return 0
    _say(stdout, json.dumps(payload, ensure_ascii=True))
    return 0


def _dispatch_held(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
                   progress: _Progress, stdin: TextIO) -> int:
    if command == "worker":
        return _worker(args, env, stdout)
    if command == "upkeep":
        return _upkeep(args, env, stdout)
    # `status`, `purge` and a bare `config` only read; they create no store.
    reads = command in ("status", "purge") or (command == "config" and not args)
    ctx = _Context(env, create=not reads)
    if command in ("", "list", "show", "queue", "retry", "run"):
        return _app_command(command, args, ctx, stdout, stdin)
    if command == "review":
        return _review(args, ctx, stdout)
    if command == "confirm":
        return _confirm(args, ctx, progress)
    if command in ("remove", "forget"):
        return _move(args, ctx, progress, "removed", review.remove, _check_each)
    if command == "restore":
        cap = ctx.cfg.max_skills_per_repo
        # The ids are tried in order and rolled back, each judged as `review.restore` judges it.
        return _move(args, ctx, progress, "restored",
                     lambda conn, paths, item_id, repo_id: review.restore(
                         conn, paths, item_id, repo_id, cap),
                     lambda conn, ids, repo_id: review.check_restores(conn, ids, repo_id, cap))
    if command in ("accept", "reject"):
        return _decide(args, ctx, progress, command == "accept")
    if command == "proposal":
        return _proposal(args, ctx, stdout)
    if command == "edit":
        return _edit(args, ctx, stdout)
    if command == "save":
        return _save(args, ctx, stdout)
    if command == "capture":
        return _capture(args, ctx, stdout)
    if command == "status":
        return _status(args, ctx, stdout)
    if command in ("pause", "resume"):
        return _pause(args, ctx, stdout, command == "pause")
    if command == "backfill":
        return _backfill(args, ctx, stdout)
    if command == "purge":
        return _purge(args, ctx, stdout)
    if command == "config":
        return _config(args, ctx, stdout)
    if command == "init":
        return _init(args, ctx, stdout, stdin)
    raise _Usage()


def _stop(stdout: TextIO, progress: _Progress, code: str) -> int:
    """End a command that failed: the lines for what it did change, then the reason line."""
    try:
        progress.report(stdout)
    except (OSError, ValueError):
        pass
    return _refuse(stdout, code)


def main(argv: List[str], env: Mapping[str, str] = os.environ,
         stdout: TextIO = sys.stdout, stdin: Optional[TextIO] = None,
         stderr: Optional[TextIO] = None) -> int:
    """Run one command. The executable sends usage errors to stderr. Embedded callers
    can provide a single output stream for both results and diagnostics."""
    command, args = (argv[0], argv[1:]) if argv else ("", [])
    progress = _Progress()
    try:
        if command in ("help", *_HELP_FLAGS):
            if not args:
                _say(stdout, USAGE)
                return 0
            if len(args) > 1:
                raise _Usage("Choose one command to look up.")
            command, args = args[0], ["--help"]
        if len(args) == 1 and args[0] in _HELP_FLAGS:
            text = cli_help.command_help(command)
            if text is None:
                raise _Usage()
            _say(stdout, text)
            return 0
        rc = _dispatch(command, args, env, stdout, progress,
                       stdin if stdin is not None else sys.stdin)
        progress.report(stdout)
        return rc
    except _Usage as exc:
        message = cli_help.command_help(command, problem=str(exc) or "Check the arguments below.")
        if message is None:
            message = "Unknown Claudalyst command\n\nList available commands\n  claudalyst --help"
        try:
            _say(stderr if stderr is not None else stdout, message)
        except (OSError, ValueError):
            pass
        return 2
    except review.Refused as exc:
        return _stop(stdout, progress, exc.code)
    except db.SchemaTooNew:
        return _stop(stdout, progress, "store-newer")
    except sqlite3.Error as exc:
        return _stop(stdout, progress, "store-busy" if db.is_busy(exc) else "store-error")
    except OSError:
        return _stop(stdout, progress, "io-error")
    except Exception as exc:
        try:
            log(_Context(env, create=False).paths, "cli-error", command=command,
                error=type(exc).__name__)
        except Exception:
            pass
        return _stop(stdout, progress, "error")
