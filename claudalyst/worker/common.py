"""Constants, the worker's slots and the run rows it keeps, and helpers the worker's other modules
share."""

import hashlib
import json
import math
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from .. import accounts, db, jobs
from ..config import Config
from ..locks import LOCK_DENIED, OS_LOCK_FAILED, Lock
from ..paths import StorePaths
from ..runner import MAX_RETRY_AFTER, RunnerError


BACKOFF_S = (900, 1800, 3600, 7200)
MAX_RETRIES = 2
MAX_TRANSIENT = 6  # requeues of one job for transient failures before one counts an attempt
COOLDOWN_KEY = "usage-limited:"  # meta key prefix; the account hash follows
USAGE_KEY = "plan-usage:"  # meta key prefix for the plan usage calls last reported
HOLD_KEY = "credits-hold:"  # meta key prefix for the pause after a call billed to credits
PROBE_KEY = "usage-probe:"  # meta key prefix for the hourly try during a usage-limit wait
HOLD_WRITE_TRIES = 3  # attempts at recording a credits pause before the worker lets go
# How long the credits pause lasts when no event names the billed window's reset: one more
# call at most every five hours, rather than an account idle for days.
NO_RESET_HOLD_S = 5 * 3600.0
# The longest a usage-limit wait lasts when a try cannot bill credits the person chose not to
# spend, so a plan upgrade, an early reset or new credits are noticed within the hour.
PROBE_S = 3600.0
HOUR_S = 3600.0

# The lock window is at least this and three model timeouts; a worker that died on this host
# is detected by its pid at once.
LOCK_STALE_S = 1200.0
MIN_RECLAIM_MINUTES = 30
STORE_BUSY_TIMEOUT_S = 30.0
# A requeue never asks for more than the queue accepts (jobs caps not_before at one day).
MAX_DELAY_S = min(MAX_RETRY_AFTER, jobs.MAX_NOT_BEFORE_AHEAD_S)
WAIT_S = 60.0  # how long a job waits for an earlier range of its session
# The keeper's pause between tries at recording what the store refused (`_keep_hold`): it
# starts at the first and doubles up to the second.
KEEP_PAUSE_S = 60.0
KEEP_PAUSE_MAX_S = 600.0
# The reasons a run records for a try ended by the usage limit: recovering its job counts no
# attempt, as its requeue would not have (`_refused_last`).
LIMIT_REASONS = ("UsageLimitError", "AccountWaiting", "CreditsHeld", "TryUnreserved")
# How long after its creation a segment job waits, without counting attempts, for its checkout.
CHECKOUT_WAIT_S = 7 * 24 * 3600.0


class LockLost(RunnerError):
    """The worker's lock was taken over while a job ran."""


@dataclass
class Slot:
    """The two locks a worker holds: its account's and one of the machine-wide slots."""
    account_lock: Lock
    slot_lock: Lock

    def refresh(self) -> bool:
        """Refresh both locks; False when either is no longer this worker's."""
        account_ok = self.account_lock.refresh()
        slot_ok = self.slot_lock.refresh()
        return account_ok and slot_ok

    def release(self) -> None:
        self.slot_lock.release()
        self.account_lock.release()


def _account_hash(account: str) -> str:
    """A short name for the account, hashed over its filesystem bytes, so a configuration
    folder whose name is not valid UTF-8 has one too."""
    return hashlib.sha256(os.fsencode(account)).hexdigest()[:16]


def _account_lock_path(paths: StorePaths, account: str) -> Path:
    return paths.locks / ("account-%s.lock" % _account_hash(account))


def acquire_slot(paths: StorePaths, account: str, max_workers: int,
                 stale_after_s: float = LOCK_STALE_S,
                 seen: Optional[List[Optional[str]]] = None) -> Optional[Slot]:
    """The account lock, then the first free slot; None when either is not available. `seen`,
    when given, gets what file locking did to the account lock: None when it was taken, or the
    problem that kept it (`Lock.problem`); nothing when a holder simply has it."""
    paths.locks.mkdir(parents=True, exist_ok=True)
    account_lock = Lock(_account_lock_path(paths, account),
                        stale_after_s, os_held=True)  # a live worker keeps its account
    if not account_lock.acquire():
        if account_lock.problem is not None and seen is not None:
            seen.append(account_lock.problem)
        return None
    if seen is not None:
        seen.append(None)
    for i in range(max_workers):
        slot_lock = Lock(paths.locks / ("slot-%d.lock" % i), stale_after_s)
        if slot_lock.acquire():
            return Slot(account_lock, slot_lock)
    account_lock.release()
    return None


# Meta key prefixes, each the reason code of a problem file locking gave a worker's account lock
# (`Lock.problem`); the account hash follows, and the record holds when a worker of that account
# first met it (`note_os_lock`). An earlier version kept `os-lock-failed` for the whole store.
OS_LOCK_KEY = OS_LOCK_FAILED
LOCK_KEYS = (OS_LOCK_FAILED, LOCK_DENIED)


def _lock_key(problem: str, account: str) -> str:
    return "%s:%s" % (problem, _account_hash(account))


def note_os_lock(conn: sqlite3.Connection, account: str, problem: Optional[str],
                 now: float = 0.0) -> None:
    """Record that file locking kept a worker from the account's lock (`problem`, one of
    `LOCK_KEYS`), as of `now` unless that problem is on record already for the account, which
    keeps the time it was first met; or with None, that a worker took the account's lock,
    which also clears the store-wide record of an earlier version. Either way the account's
    record of any other problem goes; another account's records are kept. Nothing is written
    when there is nothing to change; a store that refuses the write is left as it is, for the
    next worker to try again."""
    stale = [_lock_key(key, account) for key in LOCK_KEYS if key != problem]
    stale += [OS_LOCK_KEY] if problem is None else []
    try:
        kept = problem is None or db.meta_get(conn, _lock_key(problem, account)) is not None
        if kept and all(db.meta_get(conn, key) is None for key in stale):
            return
        with db.transaction(conn):
            for key in stale:
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            if problem is not None and db.meta_get(conn, _lock_key(problem, account)) is None:
                db.meta_set(conn, _lock_key(problem, account), repr(now))
    except sqlite3.Error:
        pass


def lock_problem(conn: sqlite3.Connection, account: str) -> Optional[Tuple[str, float]]:
    """The problem file locking gave a worker of the account its lock since one last took it,
    as its reason code (`LOCK_KEYS`), with when a worker first met it: `os-lock-failed` while
    the store sits on a filesystem whose `flock` fails, `lock-denied` while the account's lock
    file, which this user cannot open, is kept as held. An earlier version's store-wide
    `os-lock-failed` counts for every account. None when there is none, or its record is not a
    time."""
    for key in [_lock_key(key, account) for key in LOCK_KEYS] + [OS_LOCK_KEY]:
        value = db.meta_get(conn, key)
        try:
            at = _number(float(value)) if value is not None else None
        except ValueError:
            at = None
        if at is not None:
            return key.split(":")[0], at
    return None


def _own_run_counted(conn: sqlite3.Connection, job_id: str, account: str,
                     since: float) -> bool:
    """True when `db.runs_since(conn, account, since)` counts the job's own run row."""
    row = conn.execute("SELECT account, started, outcome FROM runs WHERE job_id = ?",
                       (job_id,)).fetchone()
    return (row is not None and row["account"] == db.account_value(account)
            and row["started"] is not None and row["started"] >= since
            and row["outcome"] != "dropped")


def _run_row(conn: sqlite3.Connection, job_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs WHERE job_id = ?", (job_id,)).fetchone()


def _give_back_place(conn: sqlite3.Connection, job_id: str,
                     before: Optional[sqlite3.Row]) -> None:
    """Put the job's run row back as it was before `start_run` (`before`; None: it had none),
    for a try that never reached the model: its transcript could not be measured yet
    (`transcript.UnfinishedRecord`) or its checkout is missing (`_waits_for_checkout`), both
    raised before the pipeline changes anything. So the try takes no place in the hourly
    budget, while a place an earlier try of the job took stays."""
    with db.transaction(conn):
        if before is None:
            conn.execute("DELETE FROM runs WHERE job_id = ?", (job_id,))
        else:
            conn.execute("UPDATE runs SET account = ?, repo_id = ?, started = ?, finished = ?, "
                         "outcome = ?, reason = ?, code = ?, exit_code = ?, api_status = ?, "
                         "summary = ? WHERE job_id = ?",
                         (before["account"], before["repo_id"], before["started"],
                          before["finished"], before["outcome"], before["reason"], before["code"],
                          before["exit_code"], before["api_status"], before["summary"], job_id))


def start_run(conn: sqlite3.Connection, job: jobs.Job, account: str, budget: int,
              now: float) -> bool:
    """Record the run unless the account has used its hourly budget; check and record are
    one transaction, so two workers cannot both take the last place. A retried job's own run
    row is not counted against it: the row is reused, so the job keeps its place. The row
    starts afresh; the job's applied mark (`db.job_applied`) is kept, as an earlier attempt's
    work stays applied (job ids are not reused)."""
    since = now - HOUR_S
    with db.transaction(conn):
        used = db.runs_since(conn, account, since)
        if _own_run_counted(conn, job.id, account, since):
            used -= 1
        if used >= budget:
            return False
        db.run_started(conn, job.id, account, job.repo_id, now, json.dumps({"kind": job.kind}))
    return True


FINAL_OUTCOMES = ("done", "dropped")  # a run's outcome that no later step changes
# The reason of a done run whose job applied some of its segments and was then dropped.
PARTIAL_REASON = "partially-applied"


def _legacy_shrink_run(row: sqlite3.Row) -> bool:
    """True for a run row 0.2.0 writes for a shrink report that found no shrink: done, its
    summary, read as JSON, applying nothing and skipping only `no-new-data`. A 0.2.0 copy
    still running on the same store writes them too; this version writes none
    (`_shrink_report`). Such a row is no receipt for its id, which a capture gives the range
    later queued from the same offset (`jobs.segment_job_id`)."""
    if row["outcome"] != "done" or row["finished"] is None or not isinstance(row["summary"], str):
        return False
    try:
        summary = json.loads(row["summary"])
    except (ValueError, RecursionError):
        return False
    return (isinstance(summary, dict) and summary.get("applied") == 0
            and summary.get("nothing") == 0 and summary.get("skipped") == {"no-new-data": 1})


def _run_outcome(conn: sqlite3.Connection, job_id: str) -> Optional[str]:
    """The outcome on record for the job's run: None without a run row, "" while it is open
    (started and not finished). Every check that takes a finished run as the receipt for a job
    id reads it here (`_run_job`, the `is_final` of recovery, `_record_drop`,
    `_close_applied_run`, `_finish_run`), so a row that is no receipt (`_legacy_shrink_run`)
    reads as none: the job under that id runs, is recovered, and records its own run over it."""
    row = conn.execute("SELECT finished, outcome, summary FROM runs WHERE job_id = ?",
                       (job_id,)).fetchone()
    if row is None or _legacy_shrink_run(row):
        return None
    return (row["outcome"] or "") if row["finished"] is not None else ""


def _shrink_report(job: jobs.Job) -> bool:
    """True for a segment job whose range ends before it starts: a capture that measured the
    transcript below the ledger's enqueued offset reports a shrink, which the pipeline measures
    again (`pipeline.process_job`). It makes no model call, and running it twice is harmless,
    so the worker records no run for it in any outcome: it leaves no receipt for its id, takes
    no place in the hourly budget and shows no run."""
    return (job.kind == "segment" and job.end_offset is not None
            and job.end_offset < job.start_offset)


def _close_applied_run(conn: sqlite3.Connection, job: jobs.Job, now: float,
                       partial: Optional[str] = None) -> bool:
    """When the job applied its own work (`db.job_applied`), record its run as done and forget
    the mark, in one transaction, and return True: a run left unfinished (its worker stopped
    after the apply) or marked for another try (a write after the apply failed). With
    `partial`, a job that applied only part of its work (`db.job_applied_in_part`) keeps it as
    the run's reason, so it is still listed as a failure. A final outcome (`FINAL_OUTCOMES`)
    is kept. False, with nothing written, for a job that applied nothing, whatever other work
    did since."""
    with db.transaction(conn):
        if not db.job_applied(conn, job.id):
            return False
        if _run_outcome(conn, job.id) not in FINAL_OUTCOMES:
            reason = partial if db.job_applied_in_part(conn, job.id) else None
            db.run_closed(conn, job.id, job.account, job.repo_id, job.created, "done", reason,
                          now, json.dumps({"kind": job.kind}))
        db.forget_job_applied(conn, job.id)
    return True


def _close_moot_run(conn: sqlite3.Connection, job: jobs.Job, outcome: str, now: float) -> None:
    """Close the run of a job finished without a model call (`already-done`,
    `nothing-to-merge`): as done when the job applied its own work (`_close_applied_run`);
    otherwise a run its worker left open takes `outcome`, and a run that recorded how its last
    attempt ended keeps it."""
    with db.transaction(conn):
        if not _close_applied_run(conn, job, now):
            conn.execute("UPDATE runs SET finished = ?, outcome = ?, reason = NULL "
                         "WHERE job_id = ? AND finished IS NULL", (now, outcome, job.id))


def _finish_run(conn: sqlite3.Connection, job_id: str, outcome: str, reason: Optional[str],
                at: float, failure: Optional[RunnerError] = None) -> None:
    """`db.run_finished`, keeping a final outcome already on record: a job recorded done, or
    decided dropped, is not relabeled by a later step of the same claim."""
    with db.transaction(conn):
        if _run_outcome(conn, job_id) not in FINAL_OUTCOMES:
            db.run_finished(conn, job_id, outcome, reason, at, failure.code if failure else None,
                            failure.exit if failure else None, failure.status if failure else None)


def _retries(job: jobs.Job) -> int:
    value = job.payload.get("retries", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _transients(job: jobs.Job) -> int:
    value = job.payload.get("transient", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _number(value: object, low: float = 0.0, high: float = 1e12) -> Optional[float]:
    """A stored number within low..high; None for anything else, however large or malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and low <= number <= high else None


def _store_state(paths: StorePaths) -> Optional[bool]:
    """True when the root holds a store: its marker or its database, as regular files. False
    when it positively holds none: each is missing or is not a regular file. None when that
    cannot be told now (an inspection failed and neither was found), which never reads as a
    store that is gone. A purge removes both and may leave the root when other entries keep
    it, so a folder alone is never taken for a store."""
    known = True
    for entry in (paths.marker, paths.db):
        try:
            if stat.S_ISREG(os.lstat(str(entry)).st_mode):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            known = False
    return False if known else None


def _store_present(paths: StorePaths) -> bool:
    """True only when the root positively holds a store (`_store_state`), as before anything
    is written into it."""
    return _store_state(paths) is True


def _account_problem(env: Mapping[str, str], account: str, home: str) -> Optional[str]:
    """A reason code when the environment and the account argument disagree about which
    account the model runs would bill, or when a named account cannot be bound; None when
    they agree.

    A worker started by hand (its environment lacks the `CLAUDALYST_WORKER` mark a spawned
    worker carries) is unbound unless its shell resolves to the account
    (`accounts.shell_account`), whatever the shell names: a scrubbed shell without the variable
    cannot tell, not even the default account. A spawned worker inherits its session's
    environment as is: a named account is unbound in a scrubbed environment without the
    configuration variable, and a variable naming another account is a mismatch."""
    if account != accounts.DEFAULT and not os.path.isabs(account):
        return "account-invalid"
    expected = (account if account == accounts.DEFAULT
                else os.path.normpath(os.path.abspath(account)))
    if env.get("CLAUDALYST_WORKER") != "1":
        shell = accounts.shell_account(env, Path(home))
        if shell is None or shell.skip_reason is not None or shell.key != expected:
            return "account-unbound"
        return None
    if account != accounts.DEFAULT and not env.get("CLAUDE_CONFIG_DIR", ""):
        if not accounts.from_transcript(env):
            return "account-unbound"  # scrubbed and unnamed: the model run could not be bound
    if env.get("CLAUDE_CONFIG_DIR", ""):
        resolved = accounts.resolve_account(env, None, Path(home))
        if resolved.skip_reason is not None or resolved.key != expected:
            return "account-mismatch"
    return None


def reclaim_age(cfg: Config) -> float:
    """How old a claim grows before a worker recovers it (`jobs.reclaim_stale`): a claim is
    refreshed before each model call, so it outlasts one call."""
    return max(max(cfg.reclaim_minutes, MIN_RECLAIM_MINUTES) * 60.0, 2.0 * cfg.model_timeout_s)
