"""Hook entry: reads the hook's JSON, dispatches by event, never fails.

Session start brings the repository's learned skill folders up to date (`deliver`), prints
the learned rules for the session's repository, and starts weekly upkeep in the background
when it is due. A folder outside the top folder its repository names (`core.worktree`) gets
the `user` rules only, and its captures are skipped (`root-mismatch`). A session in a folder
outside Git that holds Git repositories (a workspace, `workspace.discover`) also gets each of
those repositories' own rules and skills, the skills as an index of the store's copies. The
capture points
(pre-compact, session-end) enqueue the new part of the transcript and start a detached worker.
Every handler works within a short budget, reads no more of a transcript than a bounded
stretch around a line end (`TAIL_SCAN_BYTES`) unless its writer stopped mid-record (the file
sat idle, `transcript.TAIL_IDLE_S`), its modification time is ahead of the clock, or it was
cut back below the offset a capture compares it with (`complete_size`'s `below`), plus the
bounded head and tail stretches that name a session's folder when exclude globs are set
(`transcript.HEAD_BYTES`), and treats any failure as "do nothing": the reason is logged and
nothing is printed.
"""

import json
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import (TYPE_CHECKING, Any, Callable, Dict, Iterator, List, Mapping, Optional,
                    TextIO, Tuple)

from claudalyst import db, items, jobs, lifetime, settings, upkeep_due, workspace
from claudalyst.accounts import Account, resolve_account, worker_env
from claudalyst.config import Config, disabled, load_config
from claudalyst.gate import runs_excluded, skip_reason
from claudalyst.identity import Repo, inside, resolve_repo
from claudalyst.jobs import Job
from claudalyst.locks import Lock
from claudalyst.log import log
from claudalyst.paths import (StorePaths, current_platform, ensure_dirs, home_from_env,
                              purge_in_progress, store_paths, store_root)
from claudalyst.profile import environment_tag
from claudalyst.rules import ContextResult, MemberContext, session_context, tilde
from claudalyst.spawn import spawn_detached
from claudalyst.transcript import TAIL_SCAN_BYTES, complete_size

if TYPE_CHECKING:
    from claudalyst.sync import SyncReport

OUTPUT_CAP = 10_000
# Per git call, at most four per folder resolved (the session's own, and with exclude globs set
# each other folder a caught-up session runs in): a hook never waits long for a repository. A
# workspace's repositories are resolved within `workspace.RESOLVE_BUDGET_S` in all.
GIT_TIMEOUT_S = 0.25
BUSY_TIMEOUT_S = 0.2  # a busy store makes the hook skip its work
CATCH_UP_SESSIONS = 5  # recent sessions a session start looks at for transcript growth
_NOT_LEARNED_LATER = ("paused", "excluded")  # the skipped period is never learned from
ROOT_MISMATCH = "root-mismatch"  # the repository's top folder does not hold the session's
# Meta key prefix: a session whose paused or excluded period is open (`mark_unmeasured`).
UNMEASURED = "resume-unmeasured:"
_SIZE_AT_RESUME = "size="  # a resume mark's value: the transcript's byte size it saw
_NO_SIZE = "unknown"  # a resume mark's value: no size bounds its paused period
RESUME_SCAN_BYTES = 65536  # the bytes read per step when looking for a line end
PAUSED_AT = "paused-at:"  # meta key prefix `cli pause` writes: when the repository was paused
_STORE_ERRORS = (sqlite3.Error, OSError, db.SchemaTooNew, db.UpgradePending)


@dataclass
class HookContext:
    env: Mapping[str, str]
    paths: StorePaths
    cfg: Config
    home: Path
    clock: Callable[[], float]
    spawn: Callable[..., int]
    plugin_root: Path


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


@contextmanager
def _store(ctx: HookContext) -> Iterator[sqlite3.Connection]:
    """The store's database, opened with the short hook timeout and closed afterward."""
    ensure_dirs(ctx.paths)
    conn = db.connect(ctx.paths.db, BUSY_TIMEOUT_S)
    try:
        db.migrate(conn, upgrade=False)
        yield conn
    finally:
        conn.close()


def _store_error(ctx: HookContext, event: str, exc: BaseException,
                 logged_as: str = "hook-skipped") -> None:
    if isinstance(exc, db.SchemaTooNew):
        reason = "store-newer"
    elif isinstance(exc, db.UpgradePending):
        reason = "store-upgrade-pending"
    elif isinstance(exc, sqlite3.Error):
        reason = "store-busy" if db.is_busy(exc) else "store-error"
    else:
        reason = "io-error"
    log(ctx.paths, logged_as, hook=event, reason=reason, error=type(exc).__name__)


def _spawn_worker(ctx: HookContext, account: Account) -> bool:
    """Report whether a detached worker started for the account."""
    argv = [sys.executable, "-I", str(ctx.plugin_root / "hooks" / "run.py"),
            "worker", "--account", account.key]
    try:
        ctx.spawn(argv, worker_env(ctx.env, account, ctx.paths.root), ctx.paths.worker_cwd,
                  ctx.paths.logs / "worker.log")
        return True
    except Exception as exc:
        log(ctx.paths, "worker-spawn-failed", account=account.key,
            error=type(exc).__name__)
        return False


def spawn_worker(ctx: HookContext, account: Account) -> bool:
    """Start a detached worker for the account (used by the hook and the command line)."""
    return _spawn_worker(ctx, account)


def _spawn_upkeep(ctx: HookContext, account: Account) -> None:
    """Start detached weekly upkeep for the account; a failure to start is only logged."""
    argv = [sys.executable, "-I", str(ctx.plugin_root / "hooks" / "run.py"),
            "upkeep", "--account", account.key]
    try:
        ctx.spawn(argv, worker_env(ctx.env, account, ctx.paths.root), ctx.paths.worker_cwd,
                  ctx.paths.logs / "upkeep.log")
    except Exception as exc:
        log(ctx.paths, "upkeep-spawn-failed", account=account.key, error=type(exc).__name__)


def _log_enqueued(ctx: HookContext, job: Job, **fields: object) -> None:
    log(ctx.paths, "job-enqueued", job=job.id, kind=job.kind, account=job.account,
        repo=job.repo_id, **fields)


def _notice(conn: sqlite3.Connection, repo_ids: List[str], initialized: bool) -> Optional[str]:
    """One line for the session start, or None: the settings not yet chosen, and the count of
    items with changes the person has not reviewed in the repository, or in a workspace and
    the repositories inside it, as Browse there counts them."""
    parts = []  # type: List[str]
    if not initialized:
        parts.append("settings not chosen yet")
    changed = db.review_pending_in(conn, repo_ids)
    if changed:
        parts.append("%d new or changed since the last review" % len(changed))
    if not parts:
        return None
    return "; ".join(parts) + " (run claudalyst)"


def _queue_merge(ctx: HookContext, account: Account, repo: Repo, cwd: str, env_tag: str,
                 scope: str) -> bool:
    """Queue a merge job for a scope whose rules do not all fit the budget, unless one is
    already waiting: the rules are shared by every account. The look-up and the publish are
    one critical section under the upkeep lock, as upkeep's own queueing is; while upkeep
    holds it, upkeep queues what is needed. True when a job was queued."""
    key = "rules:" + scope
    lock = Lock(ctx.paths.locks / upkeep_due.LOCK_NAME, upkeep_due.LOCK_STALE_S)
    if not lock.acquire():
        log(ctx.paths, "merge-skipped", key=key, reason="upkeep-busy")
        return False
    try:
        if not lock.held() or jobs.has_pending_any(ctx.paths, "merge", key):
            return False
        job = Job(id=jobs.new_job_id(), kind="merge", account=account.key, cwd=cwd,
                  repo_id=repo.id, env_tag=env_tag, created=ctx.clock(),
                  payload={"key": key, "scope": scope, "reason": "rules-over-budget"})
        jobs.enqueue(ctx.paths, job)
    finally:
        lock.release()
    _log_enqueued(ctx, job, key=key)
    return True


def _catch_up(conn: sqlite3.Connection, ctx: HookContext, account: Account, repo: Repo,
              cwd: str, session_id: str) -> None:
    """Enqueue the part of the latest few other sessions of this repository and account that
    no job covers yet, oldest first. A session is looked at only when its transcript's size (a
    `stat`) exceeds the enqueued offset, or a resume or an excluded capture left it marked, so a
    missed capture (a busy store, a killed hook) is made up at the next start. A session that
    runs in an excluded folder (another checkout of the repository, `gate.runs_excluded`, judged
    only when exclude globs are set) is caught up as an excluded capture: what it wrote is
    skipped and a record it left unfinished is marked, never queued with this session's
    folder."""
    # Folder -> resolves to an excluded repository; this session's folder resolves to `repo`.
    known = {cwd: skip_reason({}, None, repo, False, ctx.cfg.exclude_globs) == "excluded"}
    recent = conn.execute(
        "SELECT session_id, transcript_path FROM sessions WHERE repo_id = ? AND account = ? "
        "AND session_id != ? ORDER BY last_seen DESC, rowid DESC LIMIT ?",
        (repo.id, db.account_value(account.key), session_id, CATCH_UP_SESSIONS)).fetchall()
    for row in reversed(recent):
        path = db.session_path(row["transcript_path"])
        try:
            size = os.stat(path).st_size
        except OSError:
            continue  # nothing to measure: a resume's mark waits for the transcript to return
        # A session resume could not measure is measured now even without growth, so its
        # mark ends there (`enqueue_segment`).
        grown = (db.meta_get(conn, UNMEASURED + row["session_id"]) is not None
                 or size > db.ledger_get(conn, row["session_id"]).enqueued_offset)
        if grown and skip_reason(ctx.env, path, repo, False, ()) is None:
            excluded = runs_excluded(path, row["session_id"], ctx.cfg.exclude_globs,
                                     GIT_TIMEOUT_S, known)
            enqueue_segment(ctx, conn, "session-start", account, repo, cwd,
                            row["session_id"], path, "excluded" if excluded else None)


def _record_repo(conn: sqlite3.Connection, repo: Repo) -> None:
    # The profile is filled in by the worker; the kind lets a capture judge its identity.
    db.repo_insert_if_absent(conn, db.RepoRow(id=repo.id, kind=repo.kind,
                                              identity=repo.stored_identity,
                                              root=repo.stored_root,
                                              common_dir=repo.stored_common_dir))


def _record_start(conn: sqlite3.Connection, ctx: HookContext, account: Account,
                  repo: Repo, cwd: str, env_tag: str, session_id: str, transcript: str,
                  in_repo: List[items.Item], result: ContextResult,
                  not_learned: bool, members: Optional[List[MemberContext]] = None) -> bool:
    """The bookkeeping of a session start: the session, the hidden flags and the merge
    jobs. True when a worker should be started.

    A paused or excluded repository queues nothing about itself and starts no worker for
    its own sake; merging the `user` rules, which are not about it, is still allowed. A
    session that starts in a paused repository takes part in its pause (`note_paused`), in
    the transaction that records it, so a later start elsewhere never takes it out."""
    _record_repo(conn, repo)
    with db.transaction(conn):
        if account.skip_reason is None and session_id and transcript:
            db.session_seen(conn, session_id, transcript, repo.id, account.key, ctx.clock())
        if session_id:
            note_paused(conn, session_id, repo.id)
    hidden = set(result.not_shown)
    items.set_not_shown(conn, hidden, [i.id for i in in_repo if i.id not in hidden], repo.id)
    for member in members or ():
        own = [i.id for i in member.rules + member.skills]
        items.set_not_shown(conn, [i for i in own if i in hidden],
                            [i for i in own if i not in hidden], member.repo_id)
    if account.skip_reason is not None:
        return False
    queued = False
    for scope in sorted(result.over_budget):
        if not_learned and scope != "user":
            continue
        queued = _queue_merge(ctx, account, repo, cwd, env_tag, scope) or queued
    if not_learned:
        return queued
    if session_id:
        _catch_up(conn, ctx, account, repo, cwd, session_id)
    # Any account's queued or claimed file counts: checking the account would parse every file.
    return jobs.has_pending_file(ctx.paths)


def _deliver(conn: sqlite3.Connection, ctx: HookContext, account: Account, repo: Repo,
             env_tag: str) -> Tuple[Optional["SyncReport"], Optional[Config]]:
    """Bring the repository's skill folders up to date (`deliver.deliver_with_settings`): the
    run's report, None when it failed or did not run, and the settings it read, None when it
    read none. Whether edits are imported, and the folder names the session is shown, come
    from those settings, never from the hook's own copy, which may hold defaults it fell back
    to or a choice changed since.

    A paused or excluded repository still gets its skills, but no edit or deletion in it is
    imported. Any failure is logged and leaves the rules to print."""
    if account.skip_reason is not None:
        log(ctx.paths, "delivery-skipped", source="hook", repo=repo.id,
            reason=account.skip_reason)
        return None, None
    # Imported here: a capture point never needs it.
    from claudalyst import deliver
    return deliver.deliver_with_settings(conn, ctx.paths, repo, ctx.home, account.key, env_tag,
                                         "hook")


def _skill_index(conn: sqlite3.Connection, ctx: HookContext, repo: Repo, env_tag: str,
                 report: Optional["SyncReport"]) -> Optional[List[items.Item]]:
    """The skills the delivery (`_deliver`) could not write there (all of them when none can
    be, printed as an index instead), else None. A busy repository is not waited for: its
    skills with no verified folder in this checkout are indexed, and the next start or the
    worker delivers."""
    if report is None:
        return None
    from claudalyst import deliver
    skills = deliver.index_skills(conn, repo, report, env_tag)
    if skills is None:
        return None
    deliver.refresh_mirrors(conn, ctx.paths, skills)  # the index tells the session to read these
    return skills


def _user_rules_only(ctx: HookContext, repo: Repo, env_tag: str) -> str:
    """The `user` rules alone, for a folder outside the top folder its repository names:
    nothing is delivered, recorded or queued for it."""
    log(ctx.paths, "delivery-skipped", source="hook", repo=repo.id, reason=ROOT_MISMATCH)
    with _store(ctx) as conn:
        user = [i for i in items.in_scope(conn, repo.id, "rule") if i.user_scope]
    return session_context(user, [], ctx.cfg, None, env_tag=env_tag, repo_id=repo.id).text


def _members(conn: sqlite3.Connection, ctx: HookContext,
             found: List[workspace.Member]) -> List[MemberContext]:
    """What a workspace session gets from each repository inside it: the repository's own
    rules and skills, the skills read from the store's copies, which are brought up to date."""
    out = []  # type: List[MemberContext]
    for member in found:
        own = [i for i in items.in_scope(conn, member.repo.id) if not i.user_scope]
        skills = [i for i in own if i.kind == "skill"]
        if skills:
            from claudalyst import deliver  # imported here: a capture point never needs it
            deliver.refresh_mirrors(conn, ctx.paths, skills)
        out.append(MemberContext(member.label, member.repo.id,
                                 [i for i in own if i.kind == "rule"], skills))
    return out


def _session_start(payload: dict, ctx: HookContext) -> str:
    cwd = _text(payload, "cwd")
    if not cwd:
        log(ctx.paths, "hook-skipped", hook="session-start", reason="bad-payload")
        return ""
    session_id = _text(payload, "session_id")
    transcript = _text(payload, "transcript_path")
    account = resolve_account(ctx.env, transcript or None, ctx.home)
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    env_tag = environment_tag(current_platform())
    if not inside(repo.root, cwd):
        return _user_rules_only(ctx, repo, env_tag)
    found = workspace.discover(repo, ctx.home, GIT_TIMEOUT_S)
    spawn = upkeep = False
    with _store(ctx) as conn:
        report, delivered = _deliver(conn, ctx, account, repo, env_tag)
        skill_index = _skill_index(conn, ctx, repo, env_tag, report)
        in_repo = items.in_scope(conn, repo.id, "rule")
        indexed = {i.id for i in skill_index or ()}  # not written as folders: shown bare
        from claudalyst import deliver  # imported here: a capture point never needs it
        # The folders' names as they are on disk: from the run's settings when it wrote them,
        # else from the folders an earlier delivery recorded.
        names = deliver.skill_names(conn, repo, report, delivered, indexed, env_tag)
        members = _members(conn, ctx, found)
        notice = _notice(conn, [repo.id] + [m.repo_id for m in members],
                         settings.initialized(ctx.paths.config))
        result = session_context(
            [i for i in in_repo if i.user_scope], [i for i in in_repo if not i.user_scope],
            ctx.cfg, notice, skill_index, env_tag=env_tag, repo_id=repo.id,
            skills_dir=tilde(str(ctx.paths.skills), ctx.home), skill_names=names,
            members=members)
        row = db.repo_get(conn, repo.id)
        not_learned = skip_reason(ctx.env, transcript, repo, bool(row and row.paused),
                                  ctx.cfg.exclude_globs) in _NOT_LEARNED_LATER
        # The rules are read; the bookkeeping can wait for the next start.
        try:
            spawn = _record_start(conn, ctx, account, repo, cwd, env_tag, session_id,
                                  transcript, in_repo, result, not_learned, members)
            upkeep = (account.skip_reason is None
                      and not upkeep_due.running(ctx.paths, ctx.clock())
                      and upkeep_due.due(conn, ctx.clock(), ctx.cfg.upkeep_interval_days))
            if upkeep:  # recorded before the run starts, so nothing it fails at can respawn it
                db.meta_set(conn, upkeep_due.TRIED_KEY, repr(ctx.clock()))
        except _STORE_ERRORS as exc:
            _store_error(ctx, "session-start", exc, "bookkeeping-skipped")
    if account.skip_reason is not None:
        log(ctx.paths, "rules-printed", hook="session-start", reason=account.skip_reason)
    elif spawn:
        _spawn_worker(ctx, account)
    if upkeep:
        _spawn_upkeep(ctx, account)
    return result.text


UPGRADE_NOTICE = ("Claudalyst started a worker to upgrade its store. "
                  "If the upgrade stays pending, run claudalyst status.")


def _upgrade_in_background(payload: dict, ctx: HookContext, event: str, exc: BaseException) -> bool:
    """Try to start a worker so the database backup and upgrade run outside the hook."""
    _store_error(ctx, event, exc)
    account = resolve_account(ctx.env, _text(payload, "transcript_path") or None, ctx.home)
    return account.skip_reason is None and _spawn_worker(ctx, account)


def on_session_start(payload: dict, ctx: HookContext) -> str:
    """The learned rules for this session's repository; "" when they cannot be read."""
    try:
        return _session_start(payload, ctx)
    except db.UpgradePending as exc:
        if _upgrade_in_background(payload, ctx, "session-start", exc):
            return UPGRADE_NOTICE
        return "Claudalyst's store needs an upgrade and no worker started. Run claudalyst status to upgrade it."
    except _STORE_ERRORS as exc:
        _store_error(ctx, "session-start", exc)
        return ""


def mark_unmeasured(conn: sqlite3.Connection, session_id: str, transcript: str) -> None:
    """Mark a session whose transcript a resume, or a capture of an excluded repository
    (`_unreadable`), could not measure (`UNMEASURED`), because it is unreadable or missing or
    its last record runs unfinished at or past `TAIL_SCAN_BYTES`, or whose last record such a
    capture found unfinished (`enqueue_segment`), with the transcript's byte size then when a
    `stat` gives one: its paused or excluded period runs through the line that holds the last
    byte of that size, which its next measurement places (`_paused_end`). Without a size, that
    measurement stands in for the resume."""
    try:
        value = _SIZE_AT_RESUME + str(os.stat(transcript).st_size)
    except OSError:
        value = _NO_SIZE
    db.meta_set(conn, UNMEASURED + session_id, value)


def mark_unfinished(conn: sqlite3.Connection, session_id: str, seen: int, end: int) -> None:
    """After a resume measured a session's transcript at complete size `end` and byte size
    `seen`: a record still unfinished then (`seen` past `end`) was begun while paused, so its
    whole line is paused, through a line end a later measurement places (the mark keeps
    `seen`, `_paused_end`); otherwise the session's mark goes."""
    if seen > end:
        db.meta_set(conn, UNMEASURED + session_id, _SIZE_AT_RESUME + str(seen))
    else:
        conn.execute("DELETE FROM meta WHERE key = ?", (UNMEASURED + session_id,))


def forget_resume_size(conn: sqlite3.Connection, session_id: str) -> None:
    """Keep a session's resume mark, if it has one, without the size an earlier resume saw.
    A later resume that cannot tell whether the transcript changed during its pause calls
    this: bytes past that size may have been written during the later pause, so the next
    measurement ends the paused period at the size it measures."""
    conn.execute("UPDATE meta SET value = ? WHERE key = ?", (_NO_SIZE, UNMEASURED + session_id))


def note_paused(conn: sqlite3.Connection, session_id: str, repo_id: str) -> None:
    """Record that a session takes part in its repository's open pause (`db.pause_note`):
    the pause looked at it, whether its transcript could be measured or not, it started
    there while paused, a capture ran there while paused (measured or not), or the resume
    found it there (`cli._end_unrecorded`). A resume that cannot `stat` such a session's
    transcript marks it (`mark_unmeasured`) instead of keeping its offset as for a session
    older than the pause, and the worker drops the session's records timed in that pause
    whichever repository a later job names (`pipeline.pause_windows`). The note is kept per
    session and pause, so another repository's pause never replaces it. Without an open pause
    nothing is noted."""
    db.pause_note(conn, repo_id, session_id)


def _paused_end(transcript: str, mark: str, end: int, start: int, seen: int,
                capped: bool = True) -> Tuple[int, Optional[str]]:
    """Where the paused period of a marked session ends, and the mark it leaves (None: no
    mark), given its transcript's complete size `end` and byte size `seen`, both measured now,
    and the ledger's enqueued offset `start` (a line end, at most `end`).

    The paused period runs through the line holding the last byte the resume saw: the mark's
    size, or `seen` when the mark holds none (this measurement stands in for the resume) or
    when the transcript is smaller now. A record unfinished at the resume was begun while
    paused, so its whole line is paused. The scan reads forward from that byte to the first
    line end, at most `TAIL_SCAN_BYTES` unless `capped` is false (a pause, which has no time
    budget, reads on to `end`). When that line is not complete within `end`, the period ends
    at `end` and the mark keeps the size for the next measurement. When the line is complete
    within `end` but its end lies beyond what the scan may read, nothing ends: the period ends
    at `start` and the mark moves on to the size the scan reached, still inside that line, so
    the next measurement reads on from there and the lines after it wait, unqueued, until one
    reaches its end (`enqueue_segment`). A size at or below `start` ends nothing, and the mark
    goes. A transcript the scan cannot read, or finds shorter than `end`, raises `OSError`: the
    caller leaves the ledger as it is and keeps the mark, which an excluded repository widens
    (`_unreadable`)."""
    digits = mark[len(_SIZE_AT_RESUME):] if mark.startswith(_SIZE_AT_RESUME) else ""
    limit = min(int(digits), seen) if digits.isascii() and digits.isdigit() else seen
    if limit <= start:
        return start, None
    at = limit - 1  # the last byte seen: its line ends at the first line end from here
    stop = min(end, at + TAIL_SCAN_BYTES) if capped else end
    with open(transcript, "rb") as handle:
        handle.seek(at)
        while at < stop:
            chunk = handle.read(min(RESUME_SCAN_BYTES, stop - at))
            if not chunk:  # shorter than measured: measured again by a later capture
                raise OSError("transcript shrank during the scan")
            found = chunk.find(b"\n")
            if found >= 0:
                return at + found + 1, None
            at += len(chunk)
    if stop <= at < end:  # the line ends past what the scan may read: read on from `at` later
        return start, _SIZE_AT_RESUME + str(at)
    return end, _SIZE_AT_RESUME + str(limit)


def _unreadable(ctx: HookContext, conn: sqlite3.Connection, event: str, session_id: str,
                repo: Repo, transcript: str, reason: Optional[str],
                why: str = "transcript-unreadable") -> Tuple[Optional[Job], Optional[str]]:
    """Skip a capture whose transcript could not be measured: unreadable, gone, or with its
    last record unfinished at or past `TAIL_SCAN_BYTES` while it is still being written
    (`transcript.UnfinishedRecord`), so nothing is queued until that record ends or the file
    sits idle (`transcript.TAIL_IDLE_S`). It also skips, as `queue-unreadable`, a capture that
    would skip a stretch whose start the queue could not be checked at (`_published_through`),
    with the ledger untouched. The session's resume mark (`UNMEASURED`) stays, for a
    transcript that is gone too: one that comes back has its paused bytes skipped at its
    first measurement. A capture in a repository whose pause is open notes the session as
    taking part in it all the same (`note_paused`), as the pause notes one it cannot measure,
    and leaves its offsets to the resume, which keeps the text of a session older than the
    pause. A capture in an excluded repository (`_excluded`, paused or not) cannot skip what
    it did not measure, so it marks the session instead (`mark_unmeasured`, widening a mark it
    had): the next measurement skips through the line holding the last byte it saw, and what
    was written while excluded is never learned."""
    if _excluded(ctx, repo, transcript, reason):
        mark_unmeasured(conn, session_id, transcript)
    note_paused(conn, session_id, repo.id)
    log(ctx.paths, "capture-skipped", hook=event, reason=why, session=session_id)
    return None, why


def _published_through(paths: StorePaths, session_id: str, start: int, end: int,
                       generation: int) -> Tuple[int, bool]:
    """Where the jobs a capture published from the enqueued offset `start` without recording
    them end, and whether the queue could not be checked there. It is past `end` when the
    transcript, measured at `end`, is now shorter than one of them (replaced by a shorter file,
    or shrunk): the caller then finds it below its enqueued offset, as it would had the capture
    recorded the range, and keeps what a skip covers for the shrink. A capture that
    published its range and stopped before its ledger write left the job queued under its own
    id (`jobs.segment_job_id`), or under a generated one carrying its generation when its own
    was taken (`enqueue_segment`), so looking up the range from `start` by session, offset and
    generation (`jobs.find_segment`) finds each in turn. A job the worker closed before the
    caller's write transaction began needs no search: its range already counts as enqueued
    (`db.ledger_commit`, `db.ledger_skip_range`), and one cannot close during the search, since
    closing it records its range in the ledger first, under a write lock the caller holds. The
    flag is true when no job was found at the offset returned while a queue file that could
    hold one could not be read, or was moved away once listed."""
    while end > start:
        missed = []  # type: List[Path]
        queued = jobs.find_segment(paths, session_id, start, generation, missed)
        if queued is None or queued.end_offset is None or queued.end_offset <= start:
            return start, queued is None and bool(missed)
        start = queued.end_offset
    return start, False


def _weaker_than_recorded(conn: sqlite3.Connection, session_id: str, repo: Repo) -> bool:
    """True when this capture knows the repository only by its path (git was slow or
    failed) while the session start recorded a remote or root-commit identity. A job for
    the weaker identity would fail as a repository mismatch."""
    recorded = db.session_repo(conn, session_id)
    if recorded is None or recorded == repo.id or repo.kind != "path":
        return False
    row = db.repo_get(conn, recorded)
    return row is not None and row.kind in ("remote", "root-commit")


def _excluded(ctx: HookContext, repo: Repo, transcript: str, reason: Optional[str]) -> bool:
    """True when a capture is of an excluded repository, judged apart from its pause: one both
    paused and excluded is excluded too, although `skip_reason` names the pause first. A
    `reason` of `excluded` is the caller's own finding (`cli._capture` judges the folder the
    session runs in)."""
    return reason == "excluded" or skip_reason(ctx.env, transcript, repo, False,
                                               ctx.cfg.exclude_globs) == "excluded"


def _pause_now(ctx: HookContext, conn: sqlite3.Connection, repo: Repo, transcript: str,
               reason: Optional[str]) -> Optional[str]:
    """The skip reason with the repository's pause as it is now, read under the caller's
    write transaction: `paused` while it is paused (an exclusion the caller found stays), and
    the reason without the pause once it is no longer paused."""
    row = db.repo_get(conn, repo.id)
    if row is not None and row.paused:
        return reason or "paused"
    if reason == "paused":
        return skip_reason(ctx.env, transcript, repo, False, ctx.cfg.exclude_globs)
    return reason


def enqueue_segment(ctx: HookContext, conn: sqlite3.Connection, event: str, account: Account,
                    repo: Repo, cwd: str, session_id: str, transcript: str,
                    reason: Optional[str], hint: Optional[str] = None,
                    before_pause: bool = False) -> Tuple[Optional[Job], Optional[str]]:
    """Enqueue the part of a transcript that no job covers yet as one job.

    Returns `(job, None)`, or `(None, why)` when nothing was enqueued. The range runs from the
    ledger's enqueued offset to the end of the last complete line, measured under the write
    transaction that marks it taken, so ranges are fixed and never overlap, and no pause or
    resume commits between the measurement and the range. The transcript is declared shorter
    (a range that ends before it starts, which the worker turns into a ledger reset) only when
    that complete size is below the offset. `reason` is a skip reason from `_NOT_LEARNED_LATER`
    (or None): nothing is enqueued for it, and the range is marked taken so that resuming
    later does not learn from the skipped period. A job carries the ledger generation its
    range was measured under (payload `generation`), so the worker tells it stale after a
    ledger reset whatever its id (`pipeline.stale_generation`): its own id
    (`jobs.segment_job_id`), or a generated one when a queue file is named for that id, as a
    shrink report from the same offset is, pending, claimed or being moved, or the queue
    cannot be read to rule one out (`jobs.id_taken`, `jobs.enqueue`), or when that id has a run
    on record, which only 0.2.0 writes under it (for such a report): a 0.2.0 worker sharing
    the store would take that report's run as the range's own. A job a capture published and
    stopped before recording (`_published_through`, which finds one under either id) is
    recorded before anything is skipped or queued, so no skip ever covers it and only what
    follows is queued. When a queue file that cannot be read, or one moved away once listed,
    may hold such a job (`jobs.find_segment`), a capture that would skip from there skips
    nothing and keeps its mark (`queue-unreadable`), as for a transcript it cannot measure
    (`_unreadable`), so the stretch stays outstanding until a capture can check. The caller's
    pause check is only a fast path: the pause is read again under the transaction
    (`_pause_now`), and a capture that finds the repository paused notes the session as taking
    part in the pause (`note_paused`). A capture in an excluded repository, paused or not
    (`_excluded`), that finds the last record unfinished marks the session as a resume does
    (`mark_unmeasured`), so that record, begun while excluded, is skipped through its line end
    too. A session marked `resume-unmeasured:` (its paused or excluded period is still open) has
    the range up to where that period ends marked taken (`_paused_end`: through the line holding
    the last byte the mark saw, or without a size the last byte now), and what follows is queued
    as usual (`paused-period` when nothing does); the mark stays while that line is unfinished,
    and while its end lies beyond what one scan may read, nothing is queued and the mark moves
    on through the line, a scan's length per measurement. A skipped or still paused stretch of
    a transcript measured below the offset (replaced by a shorter file, or shrunk and grown
    again) is measured from its start and kept for the shrink (`db.ledger_skip_shorter`), so
    the ledger restarts past it. A transcript that cannot be measured (unreadable, or its last
    record unfinished at or past `TAIL_SCAN_BYTES` while it is still being written,
    `complete_size`), or is gone, queues nothing and keeps the mark, which an excluded
    repository widens (`_unreadable`), until a later capture measures it. One below the offset
    is measured all the same, past the cap (`complete_size`'s `below`), so it is declared
    shorter before its unfinished record can end past the offset and hide the shrink. `hint` is
    stored in the job.

    With `before_pause` (the pause, a command with no time budget, queues what was written
    before it, `cli._queue_before_pause`), neither scan for a line end is capped, so a
    transcript whose last record runs unfinished at or past `TAIL_SCAN_BYTES` has every record
    complete before that one queued, a marked line is read through to its end however long
    (`_paused_end`), and the offsets stay on line ends. The record itself is left to the
    resume: learned once it ends when the session did not run during the pause
    (`cli._skip_paused_period`), and skipped with the paused period otherwise.
    """
    if _weaker_than_recorded(conn, session_id, repo):
        log(ctx.paths, "capture-skipped", hook=event, reason="repo-uncertain",
            session=session_id)
        return None, "repo-uncertain"
    with db.transaction(conn):
        # Measured, read and written under the write lock: two captures cannot take one
        # range, and a pause or resume commits before the measurement or after the range.
        start = db.ledger_get(conn, session_id).enqueued_offset
        try:
            # Measured past the cap when shorter than the offset, so a shrink is never missed.
            end = complete_size(Path(transcript), ctx.clock, capped=not before_pause, below=start)
        except OSError:  # `transcript.UnfinishedRecord` too
            return _unreadable(ctx, conn, event, session_id, repo, transcript, reason)
        generation = db.ledger_generation(conn, session_id)
        # Recorded before anything is skipped or published: a skip never covers a range a
        # capture published and stopped before recording, and only what follows is published.
        published, unchecked = _published_through(ctx.paths, session_id, start, end, generation)
        if published > start:
            db.ledger_mark_enqueued(conn, session_id, published)
            start = published
        mark = db.meta_get(conn, UNMEASURED + session_id)
        if unchecked and (mark is not None
                          or _pause_now(ctx, conn, repo, transcript, reason) is not None):
            # A skip from here could cover a job the queue may hold: the stretch stays
            # outstanding, and an excluded one marked, until a capture can check.
            return _unreadable(ctx, conn, event, session_id, repo, transcript, reason,
                               "queue-unreadable")
        held = False
        if mark is not None:
            # A resume, or a capture while excluded, left this session's period open. The
            # period up to `_paused_end` is marked taken, unqueued, and what was written after
            # it is queued as usual. A transcript now below the offset was replaced, or shrank
            # and grew: its paused period, measured from its start, is kept for the shrink,
            # and it is declared shorter below.
            shorter = end < start
            try:
                seen = os.stat(transcript).st_size
                cut, left = _paused_end(transcript, mark, end, 0 if shorter else start, seen,
                                        capped=not before_pause)
            except OSError:
                return _unreadable(ctx, conn, event, session_id, repo, transcript, reason)
            if left is None:
                conn.execute("DELETE FROM meta WHERE key = ?", (UNMEASURED + session_id,))
            else:
                db.meta_set(conn, UNMEASURED + session_id, left)
            # The marked line is complete but its end lies beyond what the scan may read:
            # nothing ends this time, and what follows waits for a measurement that reaches it.
            held = left is not None and cut < end
            if not held and shorter:
                db.ledger_skip_shorter(conn, session_id, cut)
            elif not held:
                db.ledger_skip(conn, session_id, cut)
                start = db.ledger_get(conn, session_id).enqueued_offset
        excluded = _excluded(ctx, repo, transcript, reason)
        reason = _pause_now(ctx, conn, repo, transcript, reason)
        if reason is not None:
            note_paused(conn, session_id, repo.id)
            log(ctx.paths, "capture-skipped", hook=event, reason=reason,
                session=session_id)
            # Resuming later must not learn from the period that was skipped, nor a shrink
            # restart below it in a transcript now shorter than the offset.
            if end > start:
                db.ledger_skip(conn, session_id, end)
            elif end < start:
                db.ledger_skip_shorter(conn, session_id, end)
            if excluded:
                # A record unfinished now was begun while excluded: its whole line is skipped,
                # through the line end a later measurement places, as for a record a resume
                # finds unfinished (`mark_unfinished`).
                try:
                    unfinished = os.stat(transcript).st_size > end
                except OSError:
                    unfinished = True
                if unfinished:
                    mark_unmeasured(conn, session_id, transcript)
            return None, reason
        if held or (mark is not None and end == start):
            log(ctx.paths, "capture-skipped", hook=event, reason="paused-period",
                session=session_id)
            return None, "paused-period"
        if end == start:
            log(ctx.paths, "capture-skipped", hook=event, reason="no-new-data",
                session=session_id)
            return None, "no-new-data"
        job_payload = {"generation": generation}  # type: Dict[str, Any]
        if end < start:
            # The transcript shrank: the worker repairs the ledger, once per session.
            key = "shrunk:" + session_id
            if jobs.has_pending(ctx.paths, account.key, "segment", key):
                log(ctx.paths, "capture-skipped", hook=event, reason="shrink-pending",
                    session=session_id)
                return None, "shrink-pending"
            job_payload["key"] = key
        job_id = jobs.segment_job_id(session_id, start, generation)
        if (conn.execute("SELECT 1 FROM runs WHERE job_id = ?", (job_id,)).fetchone()
                or jobs.id_taken(ctx.paths, job_id)):
            # Not this range's run, or a file not of this range: a shrink report from this
            # offset, queued or claimed, or the run 0.2.0 records for one, which a 0.2.0
            # worker sharing the store takes as final for the id.
            job_id = jobs.new_job_id()
        job = Job(id=job_id, kind="segment", account=account.key, cwd=cwd,
                  repo_id=repo.id, env_tag=environment_tag(current_platform()),
                  created=ctx.clock(), session_id=session_id,
                  transcript_path=transcript, start_offset=start, end_offset=end,
                  hint=hint, payload=dict(job_payload))
        db.ledger_mark_enqueued(conn, session_id, end)
        jobs.enqueue(ctx.paths, job)
    _log_enqueued(ctx, job, session=session_id, start=start, end=end)
    return job, None


def _capture(payload: dict, ctx: HookContext, event: str) -> None:
    session_id = _text(payload, "session_id")
    transcript = _text(payload, "transcript_path")
    cwd = _text(payload, "cwd")
    if not (session_id and transcript and cwd):
        log(ctx.paths, "capture-skipped", hook=event, reason="bad-payload")
        return
    account = resolve_account(ctx.env, transcript, ctx.home)
    if account.skip_reason is not None:
        log(ctx.paths, "capture-skipped", hook=event, reason=account.skip_reason,
            session=session_id)
        return
    repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
    if not inside(repo.root, cwd):
        log(ctx.paths, "capture-skipped", hook=event, reason=ROOT_MISMATCH, session=session_id)
        return
    reason = skip_reason(ctx.env, transcript, repo, False, ctx.cfg.exclude_globs,
                         _text(payload, "agent_id") or None)
    if reason is not None and reason not in _NOT_LEARNED_LATER:
        log(ctx.paths, "capture-skipped", hook=event, reason=reason, session=session_id)
        return

    with _store(ctx) as conn, db.transaction(conn):
        if db.session_repo(conn, session_id) is None:
            _record_repo(conn, repo)
            db.session_seen(conn, session_id, transcript, repo.id, account.key, ctx.clock(), started=False)
        job, _ = enqueue_segment(ctx, conn, event, account, repo, cwd, session_id, transcript,
                                 reason)
    if job is not None:
        _spawn_worker(ctx, account)


def on_capture_point(payload: dict, ctx: HookContext, event: str = "capture") -> str:
    """Enqueue the new part of the transcript and start a worker; prints nothing."""
    try:
        _capture(payload, ctx, event)
    except db.UpgradePending as exc:
        _upgrade_in_background(payload, ctx, event, exc)
    except _STORE_ERRORS as exc:
        _store_error(ctx, event, exc)
    return ""


HANDLERS = {
    "session-start": on_session_start,
    "pre-compact": partial(on_capture_point, event="pre-compact"),
    "session-end": partial(on_capture_point, event="session-end"),
}  # type: Dict[str, Callable[[dict, HookContext], str]]


def _read_payload(stdin: TextIO) -> dict:
    try:
        data = json.loads(stdin.read())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def main(event: str, stdin: TextIO, stdout: TextIO, env: Mapping[str, str]) -> int:
    """Run the handler for one event. Always returns 0."""
    paths = None
    try:
        if disabled(env) or env.get("CLAUDALYST_WORKER") == "1":
            return 0
        handler = HANDLERS.get(event)
        if handler is None:
            return 0
        home = home_from_env(env)
        if home is None:
            return 0  # no absolute home folder: no store can be named, so nothing is logged
        paths = store_paths(store_root(env, current_platform(), home))
        if purge_in_progress(paths):
            return 0
        with lifetime.shared(paths) as held:
            if not held:
                return 0  # a purge is removing the store; nothing is written, not even a log
            ensure_dirs(paths)
            ctx = HookContext(env=env, paths=paths, cfg=load_config(paths.config),
                              home=home, clock=time.time, spawn=spawn_detached,
                              plugin_root=Path(__file__).resolve().parent.parent)
            text = handler(_read_payload(stdin), ctx)
            if event == "session-start" and text:
                stdout.write(text[:OUTPUT_CAP])
    except Exception as exc:
        if paths is not None:
            log(paths, "hook-error", hook=event, error=type(exc).__name__)
    return 0
