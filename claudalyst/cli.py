"""The `claudalyst` command line.

Used by the hook to start a worker and by the in-session learn skill to review, confirm,
remove, restore and correct learned items. Exit codes: 0 done, 1 refused, 2 bad usage.

Output is plain text for a person or the in-session model: the review, the editable fields of
one item as JSON, one fixed line per change made, or one reason line (`claudalyst: <code>`).
Reason codes are fixed words; stored text, file content and exception messages are never
printed. The worker (and so the runner and the pipeline) is imported only by `worker`.
"""

import itertools
import json
import os
import re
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

from . import db, deliver, hook, items, lifetime, review, settings, sync
from .accounts import Account, config_root_for, resolve_account, shell_account
from .config import disabled, load_config
from .gate import skip_reason
from .identity import Repo, inside, resolve_repo
from .locks import Lock
from .log import LOG_NAME, log
from .materialized import Rows, checkouts, has_rows
from .paths import (MARKER_TEXT, StorePaths, current_platform, ensure_dirs, home_from_env,
                    purge_in_progress, store_paths, store_root)
from .profile import environment_tag
from .rules import tilde
from .scrub import scrub
from .spawn import spawn_detached
from .transcript import complete_size
from .validate import OpContext

FILE_MAX_BYTES = 64 * 1024
BUSY_TIMEOUT_S = 5.0
RETRIES = 2  # attempts for a write that meets a concurrent change
GIT_TIMEOUT_S = 2.0  # per git call when resolving a folder to its repository
BACKFILL_DAYS = 30
BACKFILL_DAYS_MAX = 365
DAY_S = 86400.0
HINT_MAX = 300  # characters of a capture hint kept
HEAD_BYTES = 128 * 1024  # of a transcript read to learn which folder it belongs to
HEAD_RECORDS = 40
LINE_MAX = 64 * 1024  # a longer line in a transcript's head is skipped
RECENT_RUNS = 10
RECENT_FAILURES = 5
PAUSED_AT = hook.PAUSED_AT  # meta key prefix: when the repository was paused (read by pipeline)
MTIME_SLACK_S = 2.0  # a file system may round a modification time down by this much

USAGE = ("usage: claudalyst worker --account KEY | upkeep --account KEY [--force] | "
         "review [--page N] | "
         "confirm (--all | ID...) | remove ID... [--repo R] | forget ID... [--repo R] | "
         "restore ID... [--repo R] | proposal ID | accept ID... | reject ID... | edit ID | "
         "save ID --file PATH | "
         "capture [--session ID] [--hint TEXT] | "
         "status | pause | resume | "
         "backfill [--days N] [--session ID] | config [set KEY VALUE] | init | purge --yes")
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
        elif arg in switches and arg not in options:
            options[arg] = True
        elif arg in valued and arg not in options:
            value = next(rest, None)
            if value is None or value in valued or value in switches:
                raise _Usage()
            options[arg] = value
        else:
            raise _Usage()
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

    def connect(self) -> sqlite3.Connection:
        ensure_dirs(self.paths)
        conn = db.connect(self.paths.db, BUSY_TIMEOUT_S)
        try:
            db.migrate(conn)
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
            notices[:] = [verdict.reason] if verdict.reason else []

        _retrying(act)
    _say(stdout, "saved " + item_id)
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
        reason = skip_reason(ctx.env, path, target.repo,
                             bool(row and row.paused), ctx.cfg.exclude_globs)
        if reason is not None:
            raise review.Refused(reason)
        job, why = hook.enqueue_segment(
            hctx, conn, "capture", account, target.repo, target.cwd,
            session["session_id"], path, None, hint)
    if job is None:
        raise review.Refused(why or "nothing-queued")
    hook.spawn_worker(hctx, account)
    _say(stdout, "queued " + job.id)
    return 0


def _queue_before_pause(ctx: _Context, conn: sqlite3.Connection, repo: Repo,
                        cwd: str) -> Tuple[float, List[str]]:
    """Queue what each recorded session of the repository wrote before the pause, up to its
    transcript's current complete size (`hook.enqueue_segment`, oldest session first), under
    the account it was recorded with. Returns a time after every job's creation, and every
    session it looked at, whether its transcript could be measured or not (not written yet,
    moved away, or unreadable for now): any of them may write on while paused, so they take
    part in the pause (`hook.note_paused`). The jobs run although the repository is paused
    (`pipeline.paused_for`), at the account's next worker."""
    base = time.time()
    ticks = itertools.count()
    hctx = replace(_hook_context(ctx), clock=lambda: base + next(ticks) * 0.001)
    rows = conn.execute("SELECT session_id, transcript_path, account FROM sessions "
                        "WHERE repo_id = ? ORDER BY last_seen, rowid", (repo.id,)).fetchall()
    for row in rows:
        path = db.session_path(row["transcript_path"])
        try:
            grown = os.stat(path).st_size > db.ledger_get(conn, row["session_id"]).enqueued_offset
        except OSError:  # not written yet, moved away, or unreadable for now: nothing queued
            continue
        if grown and skip_reason(ctx.env, path, repo, False, ctx.cfg.exclude_globs) is None:
            hook.enqueue_segment(hctx, conn, "pause", Account(db.account_key(row["account"]), None, None),
                                 repo, cwd, row["session_id"], path, None)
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
    saw (`hook.forget_resume_size`). The notes of the pause go. A session a capture noted as
    taking part in this pause counts as one of the repository's sessions although its start
    recorded another identity of its folder (one with no remote yet, or known by its path
    while git was slow)."""
    at = db.meta_get(conn, PAUSED_AT + repo_id)
    for row in conn.execute("SELECT session_id, transcript_path, last_seen FROM sessions "
                            "WHERE repo_id = ? OR session_id IN (SELECT substr(key, ?) "
                            "FROM meta WHERE substr(key, 1, ?) = ? AND value = ?)",
                            (repo_id, len(hook.PAUSED_IN) + 1, len(hook.PAUSED_IN),
                             hook.PAUSED_IN, at)).fetchall():
        session_id = row["session_id"]
        path = Path(db.session_path(row["transcript_path"]))
        took_part = at is not None and db.meta_get(conn, hook.PAUSED_IN + session_id) == at
        conn.execute("DELETE FROM meta WHERE key = ?", (hook.PAUSED_IN + session_id,))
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
    """End, at a resume, the paused period of a session that ran during the pause: the range
    up to its transcript's complete size now is marked taken (`db.ledger_skip`), and a record
    still unfinished now was begun while paused, so it stays paused through its line end
    (`hook.mark_unfinished`). A transcript measured below its enqueued offset was replaced by
    a shorter file, or shrank and grew again while paused: what it holds is kept as paused
    for the shrink (`db.ledger_skip_shorter`). A transcript that cannot be read, or is
    missing (or behind a path through a file), is marked with the size its `stat` gives
    (`hook.mark_unmeasured`), so its first measurement afterwards ends the paused period
    instead and queues what follows (`hook.enqueue_segment`): a missing one restored later
    has its paused bytes skipped. A measurement here ends any mark an earlier resume left."""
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


def _unrecorded_sessions(ctx: _Context, conn: sqlite3.Connection, repo: Repo, since: float,
                         here: Dict[str, bool]) -> List[Tuple[str, Path, float]]:
    """The transcripts of the repository's sessions that no session start recorded under it
    (one may have found the store busy while the repository was paused, or recorded another
    identity of the same folder: one with no remote yet, or known by its path while git was
    slow), changed at or after `since`, as `(session id, path, modification time)`. They are
    found as `backfill` finds them, in the projects folders of every account the store
    recorded a session for and of this shell's, by the folder each transcript names. `here`
    keeps, for each such folder, whether it resolves to this repository, so a later scan with
    it seldom runs git."""
    keys = {db.account_key(r["account"])
            for r in conn.execute("SELECT DISTINCT account FROM sessions")}
    shell = shell_account(ctx.env, ctx.home)
    if shell is not None and shell.skip_reason is None:
        keys.add(shell.key)
    found = []  # type: List[Tuple[str, Path, float]]
    for key in sorted(keys):
        projects = config_root_for(key, ctx.home) / "projects"
        for mtime, name, path in _transcripts(projects, since):
            session_id = name[:-len(".jsonl")]
            if (not _SESSION_ID.match(session_id)
                    or db.session_repo(conn, session_id) == repo.id):
                continue
            cwd = _recorded_cwd(path, session_id)
            if cwd is None:
                continue
            if cwd not in here:
                here[cwd] = os.path.isdir(cwd) and _belongs(cwd, repo.id)
            if here[cwd]:
                found.append((session_id, path, mtime))
    return found


class _Scan(NamedTuple):
    paused_at: Optional[float]  # the pause it was made for; None: not paused, nothing found
    begun: float  # when it began
    found: List[Tuple[str, Path, float]]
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
    nothing: all changed since this pause began are found here. A session recorded under this
    repository since is left to `_skip_paused_period`. A note that a session takes part in
    this pause goes; one for another repository's pause stays for that resume."""
    same = scan.paused_at == paused_at
    since = max(scan.begun, paused_at) if same else paused_at
    late = _unrecorded_sessions(ctx, conn, repo, since - MTIME_SLACK_S, scan.here)
    paths = {session_id: path for session_id, path, _ in (scan.found if same else []) + late}
    at = db.meta_get(conn, PAUSED_AT + repo.id)
    for session_id, path in paths.items():
        if db.meta_get(conn, hook.PAUSED_IN + session_id) == at:
            conn.execute("DELETE FROM meta WHERE key = ?", (hook.PAUSED_IN + session_id,))
        if db.session_repo(conn, session_id) != repo.id:
            _end_paused_period(conn, session_id, path)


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
    transaction, so overlapping pauses and resumes run one after another."""
    if _parse(args)[0]:
        raise _Usage()
    cwd = _cwd()
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    scan = None if paused else _scan_before_resume(ctx, repo)
    with closing(ctx.connect()) as conn, db.transaction(conn):
        # One write transaction from the check to the change: a second pause or resume waits
        # for this one and then sees its result.
        row = _ensure_repo(conn, repo)
        was_paused = row is not None and row.paused
        if paused and not was_paused:
            now = time.time()
            taking_part = []  # type: List[str]
            if inside(repo.root, cwd):  # never queue for a folder outside its root
                now, taking_part = _queue_before_pause(ctx, conn, repo, cwd)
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
                repositories.append({
                    "id": row.id, "root": tilde(row.root, ctx.home), "paused": row.paused,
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
    if not value.isdigit() or not 1 <= int(value) <= BACKFILL_DAYS_MAX:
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


def _recorded_cwd(path: Path, session_id: str) -> Optional[str]:
    """The absolute folder the first records of a transcript name, or None.

    Reads a capped head line by line; a line longer than `LINE_MAX` is skipped, not the
    transcript. The first record with a folder decides: a relative or malformed one is None.
    """
    seen = 0
    records = 0
    try:
        with open(str(path), "rb") as handle:
            while seen < HEAD_BYTES and records < HEAD_RECORDS:
                limit = min(LINE_MAX, HEAD_BYTES - seen)
                line = handle.readline(limit)
                seen += len(line)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) < limit:
                        break  # the last line of the file, not yet complete
                    while seen < HEAD_BYTES:  # an oversized line: skip the rest of it
                        rest = handle.readline(min(LINE_MAX, HEAD_BYTES - seen))
                        seen += len(rest)
                        if not rest or rest.endswith(b"\n"):
                            break
                    continue
                records += 1
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                cwd = record.get("cwd") if isinstance(record, dict) else None
                if isinstance(cwd, str) and cwd:
                    if "\x00" in cwd or not os.path.isabs(cwd):
                        return None
                    return cwd if record.get("sessionId") in (None, session_id) else None
    except OSError:
        return None
    return None


def _belongs(cwd: str, repo_id: str) -> bool:
    """True when the folder resolves to the repository and lies inside its top folder."""
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    return repo.id == repo_id and inside(repo.root, cwd)


def _backfill(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--days", "--session"))
    wanted = options.get("--session")
    if words or (wanted is not None and not _SESSION_ID.match(wanted)):
        raise _Usage()
    days = _days(options.get("--days"))
    target = _target(ctx)
    base = time.time()
    ticks = itertools.count()
    # Each job is created a moment after the one before, so the queue runs oldest first.
    hctx = replace(_hook_context(ctx), clock=lambda: base + next(ticks) * 0.001)
    queued = 0
    with closing(ctx.connect()) as conn:
        row = _ensure_repo(conn, target.repo)
        reason = skip_reason(ctx.env, None, target.repo, bool(row and row.paused),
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
        projects = config_root_for(account.key, ctx.home) / "projects"
        here = {}  # type: Dict[str, bool]  # recorded folder -> resolves to this repository
        for _mtime, name, path in _transcripts(projects, base - days * DAY_S):
            session_id = name[:-len(".jsonl")]
            cwd = _recorded_cwd(path, session_id) if _SESSION_ID.match(session_id) else None
            if cwd is None:
                continue
            if cwd not in here:
                here[cwd] = os.path.isdir(cwd) and _belongs(cwd, target.repo.id)
            if here[cwd]:
                job, _why = hook.enqueue_segment(hctx, conn, "backfill", account,
                                                 target.repo, cwd, session_id, str(path), None)
                queued += job is not None
    if queued:
        hook.spawn_worker(hctx, account)
    _say(stdout, "queued %d" % queued)
    return 0


def _write_settings(ctx: _Context, changes: Mapping[str, str]) -> None:
    """Write the changes and mark the settings offered, in one write; refused on failure."""
    code = settings.write(ctx.paths.config, changes, ctx.paths.locks / settings.LOCK_NAME)
    if code is not None:
        raise review.Refused(code)


def _config(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """`config` prints the settings; `config set KEY VALUE` changes one."""
    if any(a.startswith("-") for a in args):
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
    them. Either way the settings count as offered afterwards."""
    if args:
        raise _Usage()
    if _is_terminal(stdin):
        def ask(text: str) -> None:
            stdout.write(text)
            stdout.flush()

        chosen = settings.walk_through(ctx.cfg, stdin, lambda text: _say(stdout, text), ask)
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
    version. Nothing is created or written. A newer schema raises `db.SchemaTooNew`."""
    try:
        if not stat.S_ISREG(os.lstat(str(paths.marker)).st_mode):
            return False
        with open(str(paths.marker), encoding="utf-8") as handle:
            if handle.read(len(MARKER_TEXT) + 1) != MARKER_TEXT:
                return False
        try:
            mode = os.lstat(str(paths.db)).st_mode
        except FileNotFoundError:
            return True
        if not stat.S_ISREG(mode):
            return False
        conn = sqlite3.connect(paths.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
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
    `foreign-id`): it is added to `purge-kept` in the transaction that drops its row
    (`sync.record_purge_kept`), so a purge stopped at any point still names it once it
    finishes (an ordinary run that settles a removal the purge left records it too). Not
    finished when the lock was busy or a removal failed or met a link: the rows are then still
    the record of which folders are ours."""
    repo = _checkout_repo(conn, repo_id, root)
    user_skills = ctx.home / ".claude" / "skills"
    skills = sync.skills_dir_for(repo, ctx.home, user_skills)

    def kept(folder: str) -> None:
        if skills is not None:
            sync.record_purge_kept(conn, skills / folder)

    report = sync.remove_all_learned(conn, ctx.paths, repo, ctx.home, user_skills, kept)
    return not report.busy and not any(
        c.kind in (sync.UNSAFE_PATH, sync.IO_ERROR) for c in report.conflicts)


def _still_kept(conn: sqlite3.Connection, ctx: _Context) -> List[Path]:
    """The recorded kept folders a finished purge names: those still there, not empty, and
    that no row records (a record that outlived a refused purge can name a folder the user
    deleted since, or one a later sync wrote again). One the user emptied since it was kept
    is removed here (`_removed_if_empty`), as a removal removes a recorded folder found empty."""
    recorded = set()  # type: Set[Path]
    user_skills = ctx.home / ".claude" / "skills"
    for repo_id, root in checkouts(conn):
        skills = sync.skills_dir_for(_checkout_repo(conn, repo_id, root), ctx.home, user_skills)
        if skills is not None:
            rows = Rows(conn, repo_id, root)
            recorded.update(skills / f for state in rows.by_state.values() for f in state)
    return [f for f in sync.purge_kept(conn)
            if os.path.lexists(str(f)) and f not in recorded and not _removed_if_empty(f)]


def _removed_if_empty(folder: Path) -> bool:
    """Remove a recorded kept folder that is now empty; True when it went. Only a folder
    reached without a link (its real path is the recorded one) is removed: anything else, and
    a folder that is not empty, stays and is named."""
    path = str(folder)
    try:
        if os.path.realpath(path) != path or not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        os.rmdir(path)
    except OSError:
        return False
    return True


def _skipped_missing(conn: sqlite3.Connection, repo_id: str, root: str) -> bool:
    """True when rows of the checkout are left after its purge finished. That purge drops every
    row it reaches, so the checkout or its skills folder was not there: moved, renamed, or
    unmounted (an unmounted mount point can leave an empty folder). Its learned folders come
    back with it, and the user deletes them by hand."""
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


def _remove_store(paths: StorePaths, release: Callable[[], None]) -> bool:
    """Remove the store's own known entries; True when none is left.

    `release` gives up the locks the caller holds; it is called before the `locks` folder is
    removed, which goes last among the folders. The database and its sidecars go after all of
    them, and the marker after those, so a store that could not be emptied is still recognized
    by a later purge. The root itself goes only when nothing else is in it.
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
    if failed or _store_entries_left(paths):
        return False
    # The sidecars before the database (the caller closed it, checkpointed): a sidecar that
    # cannot go keeps the database, with the notices a retry prints.
    for last in [Path(str(paths.db) + s) for s in ("-journal", "-wal", "-shm", "")]:
        try:
            _unlink(last)
        except OSError:
            failed = True
            break
    if failed:
        return False  # the marker stays while the database does, so a retry still finds a store
    try:
        _unlink(paths.marker)
    except OSError:
        failed = True
    try:
        _unlink(paths.purging)
    except OSError:
        failed = True
    root = paths.root
    try:
        if root.is_symlink():  # a linked store: the real folder first, then the link
            root.resolve().rmdir()
            root.unlink()
        else:
            root.rmdir()
    except OSError:
        # Something is left in it. When it is the store's own (a writer that does not hold
        # the store lock), the folder is marked as a store again, so a later purge finishes.
        if _store_entries_left(paths):
            _mark_store_again(paths)
            return False
    return not failed


def _store_entries_left(paths: StorePaths) -> bool:
    """True when one of the store's own folders or its configuration is in the root."""
    return any(os.path.lexists(str(entry)) for entry in (
        paths.skills, paths.archive, paths.logs, paths.worker_cwd, paths.jobs_pending.parent,
        paths.locks, paths.config))


def _mark_store_again(paths: StorePaths) -> None:
    """Write the marker and an empty database, which `_is_store` recognizes."""
    try:
        with open(str(paths.marker), "x", encoding="utf-8") as handle:
            handle.write(MARKER_TEXT)
        conn = db.connect(paths.db, BUSY_TIMEOUT_S)
        try:
            db.migrate(conn)
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        pass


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
    if not _is_store(ctx.paths):
        raise review.Refused("not-a-store")
    # Held exclusively through the final step: no operation starts until the root is gone.
    hold = lifetime.acquire_exclusive(ctx.paths)
    if hold is None:
        raise review.Refused("store-busy")
    try:
        kept, missing = _purge_held(ctx, hold)
    finally:
        hold()
    _say(stdout, "purged")
    for folder in kept:
        _say(stdout, "kept %s: it holds files changed or added since Claudalyst wrote it; "
                     "delete it by hand" % _shown_path(folder, ctx.home))
    for root in missing:
        _say(stdout, "skipped %s: the checkout or its .claude/skills folder was not found; "
                     "delete its learned folders by hand if they come back"
             % _shown_path(root, ctx.home))
    return 0


def _purge_held(ctx: _Context, hold: lifetime.ExclusiveHold) -> Tuple[List[Path], List[Path]]:
    """The purge itself, under the exclusive store-lifetime hold, which it refreshes before
    each checkout; the learned folders kept for the user's files, with those an earlier purge
    that did not finish kept (`_still_kept`), and the checkouts skipped because they were
    missing while learned folders were recorded there (`_skipped_missing`).
    A hold found lost at a refresh (another purge took it over) stops the purge there, and
    right before the store is removed, a shared holder that got in meanwhile (`hold.confirm`)
    stops it too: both refuse it as `store-busy`, with the store and its marker kept for a
    retry."""
    locks = _take_store_locks(ctx)
    if locks is None:
        raise review.Refused("store-busy")

    def release() -> None:
        for lock in locks:
            lock.release()

    try:
        _mark_purging(ctx.paths)
        complete = True
        missing = []  # type: List[Path]
        with closing(ctx.connect()) as conn:
            # Until the store is gone, an ordinary run that settles a removal this purge left
            # records a folder it keeps (`sync._purge_recorder`), so a retry still names it.
            db.meta_set(conn, sync.PURGE_STARTED, "1")
            for repo_id, root in checkouts(conn):  # a main checkout, its work trees, clones
                if not hold.refresh():
                    raise review.Refused("store-busy")
                done = _purge_checkout(ctx, conn, repo_id, root)
                complete = done and complete
                if done and Path(root) not in missing and _skipped_missing(conn, repo_id, root):
                    missing.append(Path(root))
            kept = _still_kept(conn, ctx)
            # Everything into the database file, so its sidecars can go first.
            complete = _checkpointed(conn) and complete
        if not hold.confirm():
            raise review.Refused("store-busy")
        if not complete or not _remove_store(ctx.paths, release):
            raise review.Refused("purge-incomplete")
        return kept, missing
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
    "proposal", "edit", "save",
    "capture", "status", "pause", "resume", "backfill", "config", "init", "purge"))


def _dispatch(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
              progress: _Progress, stdin: TextIO) -> int:
    """Run a command holding the store shared (`lifetime`), so a purge never removes the store
    under it; a purge in progress refuses it as `store-busy`. `purge` takes the exclusive hold
    itself; a command that only reads and finds no store takes none."""
    if command not in COMMANDS:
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


def _dispatch_held(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
                   progress: _Progress, stdin: TextIO) -> int:
    if command == "worker":
        return _worker(args, env, stdout)
    if command == "upkeep":
        return _upkeep(args, env, stdout)
    # `status`, `purge` and a bare `config` only read; they create no store.
    reads = command in ("status", "purge") or (command == "config" and not args)
    ctx = _Context(env, create=not reads)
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
         stdout: TextIO = sys.stdout, stdin: Optional[TextIO] = None) -> int:
    """Run one command; returns 0, 1 (refused) or 2 (bad usage). `stdin` is read only by
    `init`, and only when it is a terminal."""
    if not argv:
        return _refuse(stdout, USAGE, 2)
    progress = _Progress()
    try:
        rc = _dispatch(argv[0], argv[1:], env, stdout, progress,
                       stdin if stdin is not None else sys.stdin)
        progress.report(stdout)
        return rc
    except _Usage:
        return _refuse(stdout, USAGE, 2)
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
            log(_Context(env, create=False).paths, "cli-error", command=argv[0],
                error=type(exc).__name__)
        except Exception:
            pass
        return _stop(stdout, progress, "error")
