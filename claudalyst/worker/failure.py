"""The retry policy for a failed job (`handle_failure`), the record of a job dropped, and what
recovering a stale job charges (`_free_on_recovery`)."""

import json
import math
import sqlite3
from dataclasses import replace
from typing import Optional

from .. import db, jobs, pipeline
from ..config import ConfigUnreadable
from ..locks import Lock
from ..log import log
from ..paths import StorePaths
from ..runner import MIN_RETRY_AFTER, RunnerError, TransientError, UsageLimitError
from ..transcript import UnfinishedRecord
from .common import (BACKOFF_S, CHECKOUT_WAIT_S, FINAL_OUTCOMES, LOCK_STALE_S, LockLost,
                     MAX_DELAY_S, MAX_RETRIES, MAX_TRANSIENT, PARTIAL_REASON, PROBE_S,
                     _account_lock_path, _close_applied_run, _retries, _run_outcome,
                     _shrink_report, _transients)
from .guard import _UsageGuard
from .usage import (AccountWaiting, TryUnreserved, _Wait, _may_probe, _refused_last,
                    _set_usage_wait)


def _delay(exc: Exception, retries: int, probe: bool = False) -> float:
    """Seconds until the job may run again: the reported reset time, clamped, when there is
    one; otherwise the backoff step for this many earlier retries. With probe, a usage-limit
    wait lasts at most `PROBE_S`."""
    usage = isinstance(exc, UsageLimitError)
    reported = getattr(exc, "retry_after", None) if usage else None
    if (isinstance(reported, (int, float)) and not isinstance(reported, bool)
            and math.isfinite(reported) and reported > 0):
        delay = min(max(float(reported), MIN_RETRY_AFTER), MAX_DELAY_S)
    else:
        delay = float(BACKOFF_S[min(retries, len(BACKOFF_S) - 1)])
    return min(delay, PROBE_S) if usage and probe else delay


def _current_generation(conn: sqlite3.Connection, job: jobs.Job) -> bool:
    """True when the job is of the session's current ledger generation: the generation it
    carries (`jobs.job_generation`) is the ledger's, whatever its id; for a job that carries
    none (queued by 0.2.0), the session's ledger was never reset, or its first id
    (`jobs.first_id`) is the one a capture gives its range now (`jobs.segment_job_id`). A job
    queued before a reset, or carrying a generation the ledger has not reached, is not, as
    `pipeline.stale_generation` judges it."""
    session_id = job.session_id or ""
    generation = db.ledger_generation(conn, session_id)
    carried = jobs.job_generation(job)
    if carried is not None:
        return carried == generation
    if generation == 0:
        return True
    return jobs.first_id(job) == jobs.segment_job_id(session_id, job.start_offset, generation)


def _commit_dropped(conn: sqlite3.Connection, job: jobs.Job) -> None:
    """Take a dropped job's range out of the way of the session's later jobs, as it will never
    be processed. A range of the session's current generation (`_current_generation`) moves
    the ledger to its end when the ledger already reaches its start, across the skips it
    reaches too (`db.ledger_reach`), and is otherwise recorded as a skip
    (`db.ledger_skip_range`), crossed once the work before it commits. A range queued before a
    reset is left alone either way, as it says nothing about the transcript's new bytes."""
    if not job.session_id or job.end_offset is None or not _current_generation(conn, job):
        return
    if db.ledger_reach(conn, job.session_id) >= job.start_offset:
        db.ledger_commit(conn, job.session_id, job.end_offset, None)
    else:
        db.ledger_skip_range(conn, job.session_id, job.start_offset, job.end_offset)


def _record_drop(conn: sqlite3.Connection, job: jobs.Job, reason: str, now: float) -> None:
    """The terminal decision for a job about to be dropped, in one transaction and before its
    last queue file is removed: the ledger as `_commit_dropped` moves it, and the run's
    outcome. A job that never reached `start_run` gets a run row then, started at its
    creation, so the drop is on record; a dropped run takes no place in the hourly budget
    (`db.runs_since`).

    A job that applied its own work is not dropped: a run recorded done keeps it and the
    ledger, and a marked job's run left open or marked for another try is closed as done
    (`_close_applied_run`), which keeps its place in the hourly budget. A job that applied only
    some of its segments and never reached the commit that ends it is closed as done with the
    reason `PARTIAL_REASON`, so the failure stays listed (`status`). Its range still goes out
    of the way as for a drop: a job that stopped partway never commits the rest, and for one
    whose own commit ended it the ledger is already past it. Work other jobs did does not
    count. Doing it again changes nothing, so a drop interrupted after this is finished by the
    next worker's recovery (`jobs.reclaim_stale`). A shrink report (`_shrink_report`) has its
    range taken out of the way alone: no run row is read or written under its id."""
    with db.transaction(conn):
        if _shrink_report(job):
            _commit_dropped(conn, job)
            return
        if _run_outcome(conn, job.id) in FINAL_OUTCOMES:
            return
        applied = _close_applied_run(conn, job, now, PARTIAL_REASON)
        _commit_dropped(conn, job)
        if not applied:
            db.run_closed(conn, job.id, job.account, job.repo_id, job.created, "dropped",
                          reason, now, json.dumps({"kind": job.kind}))


def _free_on_recovery(paths: StorePaths, conn: sqlite3.Connection, account: str,
                      job: jobs.Job) -> bool:
    """True when recovering the stale job in a worker of `account` (`jobs.reclaim_stale`)
    counts no attempt: its last try ended at the usage limit (`_refused_last`), or it is
    another account's whose lock a live process holds, or may hold (its OS lock, `Lock`): that
    account's worker decides, and one that keeps the account for what the store refused
    (`_keep_hold`) may not have written the job's mark yet. Recovery puts such a job back as
    its requeue would have. The lock is looked at before the run: a keeper writes the mark
    before it lets the account go, so a lock found free means any mark it held is on record."""
    if job.account != account:
        holder = Lock(_account_lock_path(paths, job.account), LOCK_STALE_S, os_held=True)
        if holder._os_live() is not False:
            return True
    return _refused_last(conn, job)


def _waits_for_checkout(job: jobs.Job, exc: Exception, now: float) -> bool:
    """True when a segment job failed because its checkout is missing
    (`pipeline.CheckoutMissing`, `pipeline.RepoMismatch`) and, judged at `now`, it is less than
    `CHECKOUT_WAIT_S` old: the try waits for the checkout without counting an attempt."""
    return (job.kind == "segment"
            and isinstance(exc, (pipeline.CheckoutMissing, pipeline.RepoMismatch))
            and now - job.created < CHECKOUT_WAIT_S)


def handle_failure(paths: StorePaths, c: jobs.Claimed, exc: Exception, now: float,
                   conn: Optional[sqlite3.Connection] = None,
                   guard: Optional[_UsageGuard] = None) -> str:
    """Apply the retry policy to a failed claim.

    Returns "requeued-usage", "requeued-transient", "requeued-unfinished", "requeued-checkout"
    (a missing checkout, `_waits_for_checkout`), "requeued-config", "requeued-lock", "retry", "dropped", or "lost"
    when another worker now owns the job. With conn, a job to drop has its decision recorded
    (`_record_drop`) before its file is removed. A usage limit sets the account's wait: its
    reset, and an hourly try (`PROBE_S`) that `usage_wait` allows under the `credits` setting
    of the moment, judged by what the refusing call said about extra usage. The job stays due
    behind that wait, so ending it frees the job. Without conn, or when the store refuses the
    wait, the job keeps the wait itself, with the hourly try only when the refusing call said
    extra usage is refused; a wait the store refused goes to `guard` too (`hold_wait`), whose
    worker keeps the account until the store takes it or it is over (`_keep_hold`), so no other
    job of the account runs through it, and which makes the job due behind the wait once the
    store records it (`_UsageGuard.deferred`). A call refused before it started because the
    account waits (`AccountWaiting`, `CreditsHeld`) leaves the job due and the wait as it is;
    one refused because the wait's hourly try could not be taken (`TryUnreserved`) waits its
    `retry_after`, never past that wait's reset. Any usage refusal is marked on the job's run,
    with the wait, before the job is published again, so recovering a job whose requeue failed
    counts no attempt (`_refused_last`); a mark the store refused, of a job whose requeue
    failed, goes to `guard`, which writes it before its worker lets the account go."""
    job = c.job
    if isinstance(exc, LockLost):
        if jobs.requeue(paths, c, now, count_attempt=False):
            log(paths, "job-requeued", job=job.id, outcome="requeued-lock", reason="LockLost")
            return "requeued-lock"
        log(paths, "job-lost", job=job.id, step="requeue")
        return "lost"
    usage = isinstance(exc, UsageLimitError)
    transients = _transients(job)
    transient = isinstance(exc, TransientError) and transients < MAX_TRANSIENT
    # The transcript cannot be measured until its last record ends: never a reason to drop.
    unfinished = isinstance(exc, UnfinishedRecord)
    checkout = _waits_for_checkout(job, exc, now)
    config_unreadable = isinstance(exc, ConfigUnreadable)
    free = usage or transient or unfinished or checkout or config_unreadable
    if not free and job.attempts >= MAX_RETRIES:
        if conn is not None:
            with db.transaction(conn):
                _record_drop(conn, job, type(exc).__name__, now)
                if isinstance(exc, RunnerError) and _run_outcome(conn, job.id) == "dropped":
                    conn.execute("UPDATE runs SET code=?, exit_code=?, api_status=? WHERE job_id=?",
                                 (exc.code, exc.exit, exc.status, job.id))
        if jobs.drop(paths, c, "retries-exhausted"):
            return "dropped"
        log(paths, "job-lost", job=job.id, step="drop")
        return "lost"
    retries = _retries(job)
    held = isinstance(exc, AccountWaiting)
    due_now = held and not isinstance(exc, TryUnreserved)
    not_before = now if due_now else now + _delay(exc, retries)
    if isinstance(exc, TryUnreserved) and exc.until:
        not_before = max(now, min(not_before, exc.until))  # the next try, or the reset if sooner
    unmarked = None  # type: Optional[str]  # the usage refusal the store would not mark
    if usage and conn is not None:
        until, status = not_before, getattr(exc, "overage_status", None)
        if not isinstance(status, str):
            status = None
        try:
            # Before the job is published again, so a retry never sees it without its wait.
            with db.transaction(conn):
                if not held:
                    _set_usage_wait(conn, job.account, until, now + PROBE_S, status, now)
                conn.execute("UPDATE runs SET reason = ? WHERE job_id = ? AND finished IS NULL",
                             (type(exc).__name__, job.id))
            if not held:
                not_before = now
        except sqlite3.Error as err:
            log(paths, "usage-record-error", reason=type(err).__name__)
            unmarked = type(exc).__name__
            if not held:
                if guard is not None:
                    guard.hold_wait(_Wait(until, now + PROBE_S, status, now))
                if _may_probe("pause", status):
                    # Judged as if credits were paused: the setting may change before the try.
                    not_before = min(until, now + PROBE_S)
    payload = dict(job.payload, retries=retries + 1)
    payload.pop("wait", None)
    if checkout or unfinished:
        payload["wait"] = "checkout" if checkout else "unfinished"
    elif config_unreadable:
        payload["wait"] = "config"
    if isinstance(exc, TransientError):
        payload["transient"] = transients + 1
    c.job = replace(job, payload=payload)
    if jobs.requeue(paths, c, not_before, count_attempt=not free):
        outcome = ("requeued-usage" if usage
                   else "requeued-transient" if transient
                   else "requeued-unfinished" if unfinished
                   else "requeued-config" if config_unreadable
                   else "requeued-checkout" if checkout else "retry")
        log(paths, "job-requeued", job=job.id, outcome=outcome, reason=type(exc).__name__)
        if unmarked is not None and not held and guard is not None:
            # Due behind the wait once the store records it: the id the requeue published.
            guard.deferred[c.job.id] = c.job.not_before
        return outcome
    c.job = job
    if unmarked is not None and guard is not None:
        guard.hold_mark(job.id, unmarked, now)  # the file recovery finds needs it
    log(paths, "job-lost", job=job.id, step="requeue")
    return "lost"
