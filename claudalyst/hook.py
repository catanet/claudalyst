"""Hook entry: reads the hook's JSON, dispatches by event, never fails.

Session start brings the repository's learned skill folders up to date (`deliver`), prints
the learned rules for the session's repository, and starts weekly upkeep in the background
when it is due. A folder outside the top folder its repository names (`core.worktree`) gets
the `user` rules only, and its captures are skipped (`root-mismatch`). The capture points
(pre-compact, session-end) enqueue the new part of the transcript and start a detached worker.
Every handler works within a short budget, reads no more of the transcript than its last
chunk, and treats any failure as "do nothing": the reason is logged and nothing is printed.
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
from typing import Callable, Dict, Iterator, List, Mapping, Optional, TextIO, Tuple

from claudalyst import db, items, jobs, lifetime, settings, upkeep_due
from claudalyst.accounts import Account, resolve_account, worker_env
from claudalyst.config import Config, disabled, load_config
from claudalyst.gate import skip_reason
from claudalyst.identity import Repo, inside, resolve_repo
from claudalyst.jobs import Job
from claudalyst.locks import Lock
from claudalyst.log import log
from claudalyst.paths import (StorePaths, current_platform, ensure_dirs, home_from_env,
                              purge_in_progress, store_paths, store_root)
from claudalyst.profile import environment_tag
from claudalyst.rules import ContextResult, applies_here, session_context, tilde
from claudalyst.spawn import spawn_detached
from claudalyst.transcript import complete_size

OUTPUT_CAP = 10_000
GIT_TIMEOUT_S = 0.25  # per git call, at most four: a hook never waits long for a repository
BUSY_TIMEOUT_S = 0.2  # a busy store makes the hook skip its work
CATCH_UP_SESSIONS = 5  # recent sessions a session start looks at for transcript growth
_NOT_LEARNED_LATER = ("paused", "excluded")  # the skipped period is never learned from
ROOT_MISMATCH = "root-mismatch"  # the repository's top folder does not hold the session's
UNMEASURED = "resume-unmeasured:"  # meta key prefix: a session resume could not measure
_STORE_ERRORS = (sqlite3.Error, OSError, db.SchemaTooNew)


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
    """The store's database, opened with the short hook timeout and closed afterwards."""
    ensure_dirs(ctx.paths)
    conn = db.connect(ctx.paths.db, BUSY_TIMEOUT_S)
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


def _store_error(ctx: HookContext, event: str, exc: BaseException,
                 logged_as: str = "hook-skipped") -> None:
    if isinstance(exc, db.SchemaTooNew):
        reason = "store-newer"
    elif isinstance(exc, sqlite3.Error):
        reason = "store-busy" if db.is_busy(exc) else "store-error"
    else:
        reason = "io-error"
    log(ctx.paths, logged_as, hook=event, reason=reason, error=type(exc).__name__)


def _spawn_worker(ctx: HookContext, account: Account) -> None:
    """Start a detached worker for the account; a failure to start is only logged."""
    argv = [sys.executable, str(ctx.plugin_root / "hooks" / "run.py"),
            "worker", "--account", account.key]
    try:
        ctx.spawn(argv, worker_env(ctx.env, account, ctx.paths.root), ctx.paths.worker_cwd,
                  ctx.paths.logs / "worker.log")
    except Exception as exc:
        log(ctx.paths, "worker-spawn-failed", account=account.key,
            error=type(exc).__name__)


def spawn_worker(ctx: HookContext, account: Account) -> None:
    """Start a detached worker for the account (used by the hook and the command line)."""
    _spawn_worker(ctx, account)


def _spawn_upkeep(ctx: HookContext, account: Account) -> None:
    """Start detached weekly upkeep for the account; a failure to start is only logged."""
    argv = [sys.executable, str(ctx.plugin_root / "hooks" / "run.py"),
            "upkeep", "--account", account.key]
    try:
        ctx.spawn(argv, worker_env(ctx.env, account, ctx.paths.root), ctx.paths.worker_cwd,
                  ctx.paths.logs / "upkeep.log")
    except Exception as exc:
        log(ctx.paths, "upkeep-spawn-failed", account=account.key, error=type(exc).__name__)


def _log_enqueued(ctx: HookContext, job: Job, **fields: object) -> None:
    log(ctx.paths, "job-enqueued", job=job.id, kind=job.kind, account=job.account,
        repo=job.repo_id, **fields)


def _notice(conn: sqlite3.Connection, repo_id: str, initialized: bool) -> Optional[str]:
    """One line for the session start, or None: the settings not yet chosen, and the count of
    items with changes the person has not reviewed."""
    parts = []  # type: List[str]
    if not initialized:
        parts.append("settings not chosen yet")
    changed = db.review_pending(conn, repo_id)
    if changed:
        parts.append("%d new or changed since the last review" % len(changed))
    if not parts:
        return None
    return "; ".join(parts) + " (run /claudalyst:learn)"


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
    no job covers yet, oldest first. A session is looked at only when its transcript's size
    (a `stat`) exceeds the enqueued offset, so a missed capture (a busy store, a killed hook)
    is made up at the next start."""
    recent = conn.execute(
        "SELECT session_id, transcript_path FROM sessions WHERE repo_id = ? AND account = ? "
        "AND session_id != ? ORDER BY last_seen DESC, rowid DESC LIMIT ?",
        (repo.id, db.account_value(account.key), session_id, CATCH_UP_SESSIONS)).fetchall()
    for row in reversed(recent):
        path = db.session_path(row["transcript_path"])
        if db.meta_get(conn, UNMEASURED + row["session_id"]) is not None:
            # A session resume could not measure is measured now even without growth, so its
            # mark ends there, or goes with a transcript that is gone (`enqueue_segment`).
            enqueue_segment(ctx, conn, "session-start", account, repo, cwd,
                            row["session_id"], path, None)
            continue
        try:
            grown = os.stat(path).st_size > db.ledger_get(conn, row["session_id"]).enqueued_offset
        except OSError:
            continue
        if grown and skip_reason(ctx.env, path, repo, False, ()) is None:
            enqueue_segment(ctx, conn, "session-start", account, repo, cwd,
                            row["session_id"], path, None)


def _record_start(conn: sqlite3.Connection, ctx: HookContext, account: Account,
                  repo: Repo, cwd: str, env_tag: str, session_id: str, transcript: str,
                  in_repo: List[items.Item], result: ContextResult,
                  not_learned: bool) -> bool:
    """The bookkeeping of a session start: the session, the hidden flags and the merge
    jobs. True when a worker should be started.

    A paused or excluded repository queues nothing about itself and starts no worker for
    its own sake; merging the `user` rules, which are not about it, is still allowed."""
    # The profile is filled in by the worker; the kind lets a capture judge its identity.
    db.repo_insert_if_absent(conn, db.RepoRow(id=repo.id, kind=repo.kind,
                                              identity=repo.stored_identity,
                                              root=repo.stored_root,
                                              common_dir=repo.stored_common_dir))
    if account.skip_reason is None and session_id and transcript:
        db.session_seen(conn, session_id, transcript, repo.id, account.key, ctx.clock())
    hidden = set(result.not_shown)
    items.set_not_shown(conn, hidden, [i.id for i in in_repo if i.id not in hidden], repo.id)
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
    # Any account's pending file counts: checking the account would parse every file.
    return jobs.has_pending_file(ctx.paths)


def _skill_index(conn: sqlite3.Connection, ctx: HookContext, account: Account, repo: Repo,
                 env_tag: str) -> Optional[List[items.Item]]:
    """Bring the repository's skill folders up to date; the skills that could not be written
    there (all of them when none can be, printed as an index instead), else None.

    A paused or excluded repository still gets its skills, but no edit or deletion in it is
    imported. A busy repository is not waited for: its skills with no verified folder in this
    checkout are indexed, and the next start or the worker delivers. Any failure is logged and
    leaves the rules to print."""
    if account.skip_reason is not None:
        log(ctx.paths, "delivery-skipped", source="hook", repo=repo.id,
            reason=account.skip_reason)
        return None
    # Imported here: a capture point never needs it.
    from claudalyst import deliver
    report = deliver.deliver_safely(conn, ctx.paths, repo, ctx.cfg, ctx.home, account.key,
                                    env_tag, "hook",
                                    learning=deliver.learning_allowed(conn, repo, ctx.cfg))
    skills = None if report is None else deliver.index_skills(conn, repo, report, env_tag)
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
    spawn = upkeep = False
    with _store(ctx) as conn:
        skill_index = _skill_index(conn, ctx, account, repo, env_tag)
        in_repo = items.in_scope(conn, repo.id, "rule")
        indexed = {i.id for i in skill_index or ()}  # not written as folders: shown bare
        names = {str(i.name): ctx.cfg.prefix + str(i.name)
                 for i in items.in_scope(conn, repo.id, "skill")
                 if i.id not in indexed and applies_here(i, env_tag)}
        result = session_context(
            [i for i in in_repo if i.user_scope], [i for i in in_repo if not i.user_scope],
            ctx.cfg, _notice(conn, repo.id, settings.initialized(ctx.paths.config)), skill_index, env_tag=env_tag, repo_id=repo.id,
            skills_dir=tilde(str(ctx.paths.skills), ctx.home), skill_names=names)
        row = db.repo_get(conn, repo.id)
        not_learned = skip_reason(ctx.env, transcript, repo, bool(row and row.paused),
                                  ctx.cfg.exclude_globs) in _NOT_LEARNED_LATER
        # The rules are read; the bookkeeping can wait for the next start.
        try:
            spawn = _record_start(conn, ctx, account, repo, cwd, env_tag, session_id,
                                  transcript, in_repo, result, not_learned)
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


def on_session_start(payload: dict, ctx: HookContext) -> str:
    """The learned rules for this session's repository; "" when they cannot be read."""
    try:
        return _session_start(payload, ctx)
    except _STORE_ERRORS as exc:
        _store_error(ctx, "session-start", exc)
        return ""


def _size_of(path: str) -> Optional[int]:
    try:
        return complete_size(Path(path))
    except OSError:
        return None


def _gone(path: str) -> bool:
    """True when nothing is at `path` or a part of it is a file, so it cannot be measured."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _unreadable(ctx: HookContext, conn: sqlite3.Connection, event: str, session_id: str,
                transcript: str) -> Tuple[Optional[Job], Optional[str]]:
    """Skip a capture whose transcript could not be measured. A transcript that is gone is
    never measured again, so the session's resume mark (`UNMEASURED`) is deleted with it."""
    key = UNMEASURED + session_id
    if _gone(transcript) and db.meta_get(conn, key) is not None:
        with db.transaction(conn):
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))
    log(ctx.paths, "capture-skipped", hook=event, reason="transcript-unreadable",
        session=session_id)
    return None, "transcript-unreadable"


def _weaker_than_recorded(conn: sqlite3.Connection, session_id: str, repo: Repo) -> bool:
    """True when this capture knows the repository only by its path (git was slow or
    failed) while the session start recorded a remote or root-commit identity. A job for
    the weaker identity would fail as a repository mismatch."""
    recorded = db.session_repo(conn, session_id)
    if recorded is None or recorded == repo.id or repo.kind != "path":
        return False
    row = db.repo_get(conn, recorded)
    return row is not None and row.kind in ("remote", "root-commit")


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
                    reason: Optional[str], hint: Optional[str] = None
                    ) -> Tuple[Optional[Job], Optional[str]]:
    """Enqueue the part of a transcript that no job covers yet as one job.

    Returns `(job, None)`, or `(None, why)` when nothing was enqueued. The range runs from the
    ledger's enqueued offset to the end of the last complete line and is marked taken in the
    same transaction, so ranges are fixed and never overlap. The transcript is declared shorter
    (a range that ends before it starts, which the worker turns into a ledger reset) only when
    its complete size, measured again under that transaction, is below the offset. `reason` is
    a skip reason from `_NOT_LEARNED_LATER` (or None): nothing is enqueued for it, and the
    range is marked taken so that resuming later does not learn from the skipped period. The
    caller's pause check is only a fast path: the pause is read again under the transaction,
    so a pause or resume that commits in between decides (`_pause_now`). A session marked
    `resume-unmeasured:` (a resume could not measure its transcript) is not queued: its size,
    measured again under the transaction and so after that resume, ends its paused period, so
    the range up to it is marked taken and the mark is cleared (`paused-period`). A transcript
    that is gone takes the mark with it (`_unreadable`). `hint` is stored in the job.
    """
    if _weaker_than_recorded(conn, session_id, repo):
        log(ctx.paths, "capture-skipped", hook=event, reason="repo-uncertain",
            session=session_id)
        return None, "repo-uncertain"
    end = _size_of(transcript)
    if end is None:
        return _unreadable(ctx, conn, event, session_id, transcript)
    with db.transaction(conn):
        # Read and written under the write lock: two captures cannot take one range.
        start = db.ledger_get(conn, session_id).enqueued_offset
        generation = db.ledger_generation(conn, session_id)
        if end < start:
            # Measured before the write lock, so another capture may since have queued past
            # it: the transcript shrank only when its complete size now is below the offset.
            fresh = _size_of(transcript)
            if fresh is None:
                return _unreadable(ctx, conn, event, session_id, transcript)
            end = fresh
        if db.meta_get(conn, UNMEASURED + session_id) is not None:
            # Resume could not measure this transcript. The resume committed its mark before
            # this transaction began, while `end` may have been measured before the resume:
            # the size measured now is where the paused period ends, so everything up to it
            # is marked taken, unqueued.
            resumed = _size_of(transcript)
            if resumed is None:
                return _unreadable(ctx, conn, event, session_id, transcript)
            db.ledger_skip(conn, session_id, resumed)
            conn.execute("DELETE FROM meta WHERE key = ?", (UNMEASURED + session_id,))
            log(ctx.paths, "capture-skipped", hook=event, reason="paused-period",
                session=session_id)
            return None, "paused-period"
        reason = _pause_now(ctx, conn, repo, transcript, reason)
        if reason is not None:
            log(ctx.paths, "capture-skipped", hook=event, reason=reason,
                session=session_id)
            if end > start:
                # Resuming later must not learn from the period that was skipped.
                db.ledger_skip(conn, session_id, end)
            return None, reason
        if end == start:
            log(ctx.paths, "capture-skipped", hook=event, reason="no-new-data",
                session=session_id)
            return None, "no-new-data"
        while end > start:
            # A capture that published its range and stopped before recording it left the
            # job queued under its own id: record it, and publish only what comes after.
            queued = jobs.find_queued(ctx.paths, jobs.segment_job_id(session_id, start, generation))
            if queued is None or queued.end_offset is None or queued.end_offset <= start:
                break
            start = min(queued.end_offset, end)
            db.ledger_mark_enqueued(conn, session_id, start)
        if end == start:
            log(ctx.paths, "capture-skipped", hook=event, reason="no-new-data",
                session=session_id)
            return None, "no-new-data"
        job_payload = {}  # type: Dict[str, str]
        if end < start:
            # The transcript shrank: the worker repairs the ledger, once per session.
            key = "shrunk:" + session_id
            if jobs.has_pending(ctx.paths, account.key, "segment", key):
                log(ctx.paths, "capture-skipped", hook=event, reason="shrink-pending",
                    session=session_id)
                return None, "shrink-pending"
            job_payload["key"] = key
        job = Job(id=jobs.segment_job_id(session_id, start, generation), kind="segment", account=account.key, cwd=cwd,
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
    with _store(ctx) as conn:
        row = db.repo_get(conn, repo.id)
        reason = skip_reason(ctx.env, transcript, repo, bool(row and row.paused),
                             ctx.cfg.exclude_globs, _text(payload, "agent_id") or None)
        if reason is not None and reason not in _NOT_LEARNED_LATER:
            log(ctx.paths, "capture-skipped", hook=event, reason=reason, session=session_id)
            return
        job, _ = enqueue_segment(ctx, conn, event, account, repo, cwd, session_id, transcript,
                                 reason)
    if job is not None:
        _spawn_worker(ctx, account)


def on_capture_point(payload: dict, ctx: HookContext, event: str = "capture") -> str:
    """Enqueue the new part of the transcript and start a worker; prints nothing."""
    try:
        _capture(payload, ctx, event)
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
