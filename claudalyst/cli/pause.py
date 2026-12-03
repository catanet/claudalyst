"""`pause` and `resume`: pausing queues what the repository's sessions wrote before it; resuming
skips what they wrote during it, sessions no session start recorded included."""

import itertools
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Sequence, TextIO, Tuple

from .. import db, hook
from ..accounts import Account, config_root_for, shell_account
from ..gate import has_exclude_globs, runs_excluded, skip_reason
from ..identity import Repo, inside, resolve_repo
from ..paths import StorePaths
from ..transcript import complete_size, first_cwd, latest_cwd, session_cwd
from .backfill import _belongs, _transcripts
from .common import (GIT_TIMEOUT_S, MTIME_SLACK_S, PAUSED_AT, _Context, _SESSION_ID, _Usage, _cwd,
                     _ensure_repo, _hook_context, _parse, _say)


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
                        paused_at: Optional[float], paths: StorePaths) -> None:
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
        _end_paused_period(conn, session_id, path, paths)


def _end_paused_period(conn: sqlite3.Connection, session_id: str, path: Path,
                       paths: StorePaths) -> None:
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
    paused bytes skipped. A measurement here ends any mark an earlier resume left. A job a
    capture published from the enqueued offset and stopped before recording is recorded first
    (`hook._published_through`), so the skip never covers it; when the queue cannot be checked
    there, the transcript is marked as unmeasured instead, and the next capture settles it."""
    try:
        end = complete_size(path)
        seen = os.stat(str(path)).st_size
    except OSError:
        hook.mark_unmeasured(conn, session_id, str(path))
        return
    start = db.ledger_get(conn, session_id).enqueued_offset
    if end > start:
        published, unchecked = hook._published_through(
            paths, session_id, start, end, db.ledger_generation(conn, session_id))
        if unchecked:
            hook.mark_unmeasured(conn, session_id, str(path))
            return
        if published > start:
            db.ledger_mark_enqueued(conn, session_id, published)
            start = published  # past `end` when a shorter file replaced the transcript
    if end < start:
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
            _end_paused_period(conn, session_id, f.path, ctx.paths)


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
                _skip_paused_period(conn, repo.id, paused_at, ctx.paths)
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
