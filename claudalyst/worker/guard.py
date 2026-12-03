"""What stands between a worker and each model call: its locks and claim (`_GuardedRunner`), the
usage gate and report (`_UsageGuard`), and the hold on an account while the store refuses what
the worker must record (`_keep_hold`)."""

import os
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Callable, Dict, Optional, Tuple

from .. import db, jobs, lifetime
from ..config import Config
from ..locks import Lock
from ..log import log
from ..paths import StorePaths, purge_in_progress
from ..runner import ModelRunner, RateLimits
from .common import (HOLD_WRITE_TRIES, KEEP_PAUSE_MAX_S, KEEP_PAUSE_S, LockLost, MAX_DELAY_S,
                     PROBE_S, STORE_BUSY_TIMEOUT_S, Slot, _store_state)
from .usage import (AccountWaiting, CreditsHeld, TryUnreserved, _Wait, _billed_until, _credits,
                    _durable, _end_wait, _reserve_try, _set_usage_wait, credits_hold_until,
                    mirror_hold, record_limits, usage_wait, wait_until)

STORE_ID_KEY = "store-id"  # meta: a random name the store keeps for its life (`_store_id`)


def _store_id(conn: sqlite3.Connection, create: bool = False) -> Optional[str]:
    """The random name the store keeps for its life, by which a keeper tells the store that
    refused a write from one made at its path since (`_keep_hold`); None when it has none. With
    create, the store is given one first when it has none, and None also means that failed;
    without it, a read that fails raises sqlite3.Error."""
    if not create:
        return db.meta_get(conn, STORE_ID_KEY)
    try:
        if db.meta_get(conn, STORE_ID_KEY) is None:
            with db.transaction(conn):
                conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                             "ON CONFLICT (key) DO NOTHING", (STORE_ID_KEY, uuid.uuid4().hex))
        return db.meta_get(conn, STORE_ID_KEY)
    except sqlite3.Error:
        return None


class _GuardedRunner:
    """Refreshes the worker's locks and the running job's claim before each model call; a
    lost lock, or a claim that is gone, stops the job. `gate` runs before each call and may
    refuse it; `observe` gets the rate limits each call reported, and `plain` is called for a
    call answered with no report of them: one the runner says the CLI answered (`answered`),
    even when the answer then fails its own checks."""

    def __init__(self, inner: ModelRunner, slot: Slot,
                 claim: Optional[jobs.Claimed] = None,
                 gate: Optional[Callable[[], None]] = None,
                 observe: Optional[Callable[[RateLimits], None]] = None,
                 plain: Optional[Callable[[], None]] = None) -> None:
        self.inner = inner
        self.slot = slot
        self.claim = claim
        self.gate = gate
        self.observe = observe
        self.plain = plain

    def bound_to(self, claim: jobs.Claimed) -> "_GuardedRunner":
        return _GuardedRunner(self.inner, self.slot, claim, self.gate, self.observe, self.plain)

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        if not self.slot.refresh():
            raise LockLost("lock lost before a model call")
        if self.claim is not None:
            try:
                os.utime(str(self.claim.path))  # keeps the claim from looking abandoned
            except OSError:
                raise LockLost("claim lost before a model call")
        if self.gate is not None:
            self.gate()
        answered = False
        try:
            result = self.inner.run(prompt, model=model, effort=effort, schema=schema,
                                    timeout=timeout)
            answered = True
            return result
        finally:
            limits = getattr(self.inner, "limits", None)
            if isinstance(limits, RateLimits):
                if self.observe is not None:
                    self.observe(limits)
            elif self.plain is not None and getattr(self.inner, "answered", answered) is True:
                self.plain()


class _UsageGuard:
    """Records the plan usage each model call reports and refuses calls while the account must
    wait. A call billed to credits with the `credits` setting at pause keeps its answer and
    pauses the account until the billed window resets; under pause, an event that does not say
    whether the call billed counts as billed. The pause is kept in memory too, so a
    store that fails to record it still stops this worker; a later write carries it, and
    `flush` records it before the worker lets the account go. A call made during a
    usage-limit wait takes that wait's hourly try (`_reserve_try`); one the plan takes ends
    the wait, in the transaction that records its report: the call plainly succeeded
    (`RateLimits.succeeded`), no event refused or billed it, and under pause every event said
    it was not billed. Under pause, an answered call with no report never ends the wait. As
    it starts, it keeps the account's cooldown at least as late as the credits pause in force,
    which an earlier version may have recorded alone (`mirror_hold`).

    It also keeps what the store refused to record (`unrecorded`): that pause (`unsaved`: the
    call's report, its time, the pause's end and its billed window's reset), a usage-limit wait
    (`wait`, `hold_wait`, which `gate` honors too) and the usage refusal of each try whose
    requeue failed (`marks`: the job's id and the reason its run records, `hold_mark`), the
    last two set by `handle_failure`. The worker holds the account until the store takes them
    or they are over (`flush`, `_keep_hold`): marks are let go `MAX_DELAY_S` after the first
    was held, after which recovery may charge their jobs an attempt. The jobs a refused wait
    left due at a deadline of their own (`deferred`: the id each requeue published, with that
    deadline) are made due behind it once the store records it (`record`), and are held until
    then or until that deadline."""

    def __init__(self, paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
                 clock: Callable[[], float], pause: Callable[[float], None] = time.sleep) -> None:
        self.paths, self.conn, self.cfg, self.account, self.clock = paths, conn, cfg, account, clock
        self.pause = pause
        self.held = 0.0
        self.unsaved = None  # type: Optional[Tuple[RateLimits, float, float, float]]
        self.wait = None  # type: Optional[_Wait]
        self.marks = {}  # type: Dict[str, str]
        self.marks_until = None  # type: Optional[float]  # when held marks are let go
        self.wait_kept = 0.0  # when the held wait is let go (`hold_wait`)
        self.deferred = {}  # type: Dict[str, float]  # jobs due at their own deadline meanwhile
        self.tried = 0.0  # the usage-limit wait the last call was tried during
        self.gated = 0.0  # the reset on record when the last call was let through
        self.store = _store_id(conn, create=True)  # the store `conn` opened (`_keep_hold`)
        mirror_hold(paths, conn, cfg, account, clock())  # a pause an earlier version recorded

    def gate(self) -> None:
        """Refuse the model call while the account must wait, else let it through, taking the
        hourly try of a usage-limit wait in force. When the store refused its id (`_store_id`)
        as the guard was made, the id is tried again first, through the store the worker
        opened, so a keeper of what the call leaves unrecorded knows it (`_keep_hold`)."""
        if self.store is None:
            self.store = _store_id(self.conn, create=True)
        now = self.clock()
        if _credits(self.paths, self.cfg) == "pause":
            hold = max(self.held, credits_hold_until(self.conn, self.account))
            if hold > now:
                raise CreditsHeld("paused after a call billed to credits", hold - now)
        refused = self.wait.until if self.wait is not None else 0.0  # one the store refused
        left = max(usage_wait(self.paths, self.conn, self.cfg, self.account), refused) - now
        if left > 0:
            raise AccountWaiting("usage limit reached", left)
        until = wait_until(self.paths, self.conn, self.account)
        self.gated = until
        if until > now and not _reserve_try(self.paths, self.conn, self.account, now):
            raise TryUnreserved("usage limit reached", PROBE_S, until=until)
        self.tried = until

    def observe(self, limits: RateLimits) -> None:
        now = self.clock()
        try:
            pausing = _credits(self.paths, self.cfg) == "pause"
            billed = _billed_until(limits, now, unstated=pausing)
            hold = None  # type: Optional[float]
            if billed is not None and pausing:
                self.held = max(self.held, billed)  # first, so a failed write still holds
                hold = self.held
            if self.unsaved is not None:  # a pause not kept yet goes with this write
                hold = self.held
                billed = max(billed or 0.0, self.unsaved[3])
            if hold is not None:
                self.unsaved = (limits, now, hold, billed or hold)
            # Only a call that plainly succeeded and that every event says the plan took
            # (under pause, saying so outright) ends the wait.
            unpaid = not limits.billed and not (pausing and limits.unstated)
            took = bool(self.tried) and limits.succeeded and not limits.refusals and unpaid

            def report() -> None:
                record_limits(self.conn, self.account, limits, now, hold, billed)
            if took:
                # The plan took the call: the wait it was tried during is over, with the older
                # one it superseded. A wait recorded since is kept (`_end_wait`).
                _end_wait(self.paths, self.conn, self.account, self.tried, now, also=report)
                self.tried = 0.0
            else:
                report()
            if hold is not None:
                self.unsaved = None
                log(self.paths, "credits-paused", reason="billed")
        except Exception as exc:  # the call's own result or error stands
            log(self.paths, "usage-record-error", reason=type(exc).__name__)

    def plain(self) -> None:
        """A call answered with no rate-limit report (an older client): when it was a usage-limit
        wait's hourly try under the `credits` setting at use, the plan took it, so that wait is
        over. Under pause nothing says the call was not billed, so the wait runs to its reset
        or to a try the plan reports taking (`observe`)."""
        if not self.tried:
            return
        try:
            if _credits(self.paths, self.cfg) != "pause":
                _end_wait(self.paths, self.conn, self.account, self.tried, self.clock())
        except sqlite3.Error as exc:
            log(self.paths, "usage-record-error", reason=type(exc).__name__)
        self.tried = 0.0

    def ahead(self) -> float:
        """When the account may make model calls again by what this worker holds in memory:
        the credits pause its calls started, while the `credits` setting is pause, and a
        usage-limit wait the store refused (`wait`); 0 when neither. The store may not hold
        them yet (`unrecorded`), so a worker stops at them as at the ones it records."""
        held = self.held if _credits(self.paths, self.cfg) == "pause" else 0.0
        return max(held, self.wait.until if self.wait is not None else 0.0)

    def hold_wait(self, wait: _Wait) -> None:
        """Keep a usage-limit wait the store refused until the store records it (`record`) or
        it is over: past its reset, and past the reset on record when the refused call was let
        through (`gate`). That older wait, an hourly try of which the refusal answers, would
        otherwise be in force again once a shorter new reset passed unrecorded."""
        self.wait = wait
        self.wait_kept = max(wait.until, self.gated)

    def hold_mark(self, job_id: str, reason: str, now: float) -> None:
        """Keep the usage refusal of a try whose requeue failed until the store records it, at
        most `MAX_DELAY_S` from the first mark held."""
        self.marks[job_id] = reason
        if self.marks_until is None:
            self.marks_until = now + MAX_DELAY_S

    def unrecorded(self, now: float) -> bool:
        """True while something the store refused is left that is not over: a pause whose
        reset is still ahead, a wait not yet let go (`hold_wait`), marks held less than
        `MAX_DELAY_S`, or a job not yet made due behind a wait (`deferred`) before its own
        deadline. What is over is let go."""
        if self.unsaved is not None and self.unsaved[2] <= now:
            self.unsaved = None
        if self.wait is not None and self.wait_kept <= now:
            self.wait = None
        if self.marks_until is not None and self.marks_until <= now:
            self.marks, self.marks_until = {}, None
        self.deferred = {job_id: due for job_id, due in self.deferred.items() if due > now}
        return (self.unsaved is not None or self.wait is not None or bool(self.marks)
                or bool(self.deferred))

    def record(self, conn: sqlite3.Connection) -> None:
        """Record what the store refused earlier through `conn`: the pause with its call's plan
        usage (`record_limits`, which never replaces a newer report), then the wait with the
        marks in one transaction, each made durable (`_durable`) before its copy here goes. A
        mark goes onto the job's run only while that run is open: no later try of the job can
        have started, as the worker has held the account since the try it marks. A wait whose
        reset has passed is recorded too, as it ends the older one it superseded. Once the wait
        is recorded, the jobs it left due at their own deadline (`deferred`) are made due
        behind it (`jobs.retry_now`); one that cannot be stays in `deferred` while its pending
        file is there, to be tried again. Raises sqlite3.Error while the store still
        refuses."""
        if self.unsaved is not None:
            limits, at, hold, billed = self.unsaved
            record_limits(conn, self.account, limits, at, hold, billed)
            self.unsaved = None
            log(self.paths, "credits-paused", reason="late")
        if self.wait is not None or self.marks:
            with _durable(conn), db.transaction(conn):
                if self.wait is not None:
                    _set_usage_wait(conn, self.account, *self.wait)
                for job_id, reason in sorted(self.marks.items()):
                    conn.execute("UPDATE runs SET reason = ? WHERE job_id = ? AND finished IS NULL",
                                 (reason, job_id))
            self.wait, self.marks, self.marks_until = None, {}, None
        for job_id in sorted(self.deferred):
            try:
                due = jobs.retry_now(self.paths, job_id, self.clock())
            except (OSError, ValueError):
                due = False
            if due or not _still_pending(self.paths, job_id):
                del self.deferred[job_id]  # made due, or claimed, finished or set aside

    def flush(self) -> bool:
        """Record what the store refused earlier (`record`), tried `HOLD_WRITE_TRIES` times.
        True when nothing is left unrecorded (`unrecorded`); otherwise the worker keeps the
        account until it is (`_keep_hold`)."""
        for attempt in range(HOLD_WRITE_TRIES):
            if not self.unrecorded(self.clock()):
                return True
            if attempt:
                self.pause(1.0)
            try:
                self.record(self.conn)
            except sqlite3.Error as exc:
                log(self.paths, "usage-record-error", reason=type(exc).__name__)
        if not self.unrecorded(self.clock()):
            return True
        log(self.paths, "credits-hold-unrecorded")
        return False


def _still_pending(paths: StorePaths, job_id: str) -> bool:
    """False only when the job's pending file is positively gone (claimed, finished, or taken
    aside by a move recovery finishes); True while it is there or that cannot be told."""
    try:
        os.lstat(str(paths.jobs_pending / (job_id + ".json")))
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def _keep_hold(paths: StorePaths, account: str, lock: Lock, guard: _UsageGuard,
               clock: Callable[[], float], sleep: Callable[[float], None]) -> bool:
    """Hold the account while the store refuses what `guard` must record (`unrecorded`: a
    credits pause, a usage-limit wait, a try's usage refusal), whatever the `credits` setting
    says: no other worker of the account makes a model call or runs a job meanwhile, and the
    account's stale jobs are recovered without an attempt (`_free_on_recovery`). The worker
    holds only the account lock: its slot and the store are let go, so a purge is never
    blocked. Everything is tried again, the wait between tries doubling from `KEEP_PAUSE_S` to
    `KEEP_PAUSE_MAX_S` and never lasting past the moment one thing held is over (a pause's
    reset, a wait or marks let go, a deferred job's deadline), until the store takes it
    (`_UsageGuard.record`) or it is over. The store is
    held only while a try runs: never while a purge holds it (`lifetime.shared`) or its marker
    says one runs (`purge_in_progress`, which takes a marker past its age for a purge that
    died), and SQLite is opened only while the store is positively there (`_store_state`):
    one that cannot be inspected is tried again. Only positive evidence ends the hold early:
    the lock lost (`Lock.lost`: its file another's or gone, which a purge removes only once
    the database went), the store positively gone, or a store found at its path that is not
    the one the worker opened (`_store_id`, when the worker could give it one): a purge
    stopped between the database and `locks` and a store made since, which never gets what
    was held for the old one. A lock refresh or a store hold that fails for any other reason
    (a full disk, a purge that may still give up) is tried again. True when everything was
    recorded or is over."""
    pause = KEEP_PAUSE_S
    try:
        while guard.unrecorded(clock()):
            resets = [guard.unsaved[2]] if guard.unsaved is not None else []
            resets += [guard.wait_kept] if guard.wait is not None else []
            resets += [guard.marks_until] if guard.marks_until is not None else []
            resets += list(guard.deferred.values())
            sleep(max(0.0, min([pause] + [reset - clock() for reset in resets])))
            pause = min(pause * 2, KEEP_PAUSE_MAX_S)
            if not lock.refresh() and lock.lost():
                return False  # another holder has the account, or a purge removed the store
            if _store_state(paths) is False:
                return False  # nothing is left to protect
            if purge_in_progress(paths):
                continue  # a purge may still give up and leave the store: no hold is taken
            with lifetime.shared(paths) as held:
                present = _store_state(paths)
                if not held or present is None:
                    continue
                if present is False or lock.lost():
                    return False
                if not guard.unrecorded(clock()):
                    break
                try:
                    with closing(db.connect(paths.db, STORE_BUSY_TIMEOUT_S)) as conn:
                        if guard.store is not None and _store_id(conn) != guard.store:
                            return False  # a store made since: what was held is not its own
                        guard.record(conn)
                except (sqlite3.Error, OSError):
                    pass
        return True
    finally:
        lock.release()
