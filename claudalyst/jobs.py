"""The job queue: one JSON file per job, moved between folders by atomic rename."""

import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, Iterator, List, Optional, Tuple

from claudalyst.fsutil import atomic_write_text
from claudalyst.log import log
from claudalyst.paths import StorePaths

MAX_JOB_BYTES = 1024 * 1024
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PENDING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.json$")
_RUNNING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[0-9a-f]{32}\.json$")
_MOVING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[0-9a-f]{32}\.moving$")
_NAME_RE = {"pending": _PENDING_NAME, "running": _RUNNING_NAME, "moving": _MOVING_NAME}
MAX_NOT_BEFORE_AHEAD_S = 86400.0


@dataclass
class Job:
    """A unit of work. It holds no environment values and no credentials."""
    id: str
    kind: str  # segment | merge | polish
    account: str
    cwd: str
    repo_id: str
    env_tag: str
    created: float = 0.0
    session_id: Optional[str] = None
    transcript_path: Optional[str] = None
    start_offset: int = 0
    end_offset: Optional[int] = None
    hint: Optional[str] = None
    attempts: int = 0
    not_before: float = 0.0
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Claimed:
    job: Job
    path: Path  # running/<id>.<token>.json, unique to this claim
    token: str = ""


def segment_job_id(session_id: str, start_offset: int, generation: int = 0) -> str:
    """The id of the segment job for a session's range starting at `start_offset`: the same
    range always has the same id, so a capture repeated after a crash finds its own job.
    `generation` counts the session's ledger resets, so that the range from the start of a
    transcript that shrank does not take the id of the first job."""
    text = "%s:%d" % (session_id, start_offset)
    if generation:
        text += ":%d" % generation
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
    return "seg-" + digest[:32]


def new_job_id(now: Optional[float] = None) -> str:
    """A time-ordered id made only of digits, hex digits and a dash."""
    stamp = int((time.time() if now is None else now) * 1000)
    return "%013d-%s" % (max(stamp, 0), uuid.uuid4().hex[:12])


def _is_num(value: Any) -> bool:
    try:
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value))
    except OverflowError:
        return False


MAX_INT_FIELD = 2 ** 53


def _is_int(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and abs(value) <= MAX_INT_FIELD)


def _from_dict(data: Any) -> Job:
    """Build a Job; ValueError for any content that is not a valid job."""
    if not isinstance(data, dict):
        raise ValueError("job is not an object")
    known = {f.name for f in fields(Job)}
    try:
        job = Job(**{k: v for k, v in data.items() if k in known})
    except TypeError as exc:
        raise ValueError("missing field") from exc
    for name in ("id", "kind", "account", "cwd", "repo_id", "env_tag"):
        if not isinstance(getattr(job, name), str):
            raise ValueError("bad " + name)
    if not _SAFE_ID.match(job.id):
        raise ValueError("bad id")
    for name in ("created", "not_before"):
        if not _is_num(getattr(job, name)):
            raise ValueError("bad " + name)
    for name in ("start_offset", "attempts"):
        if not _is_int(getattr(job, name)):
            raise ValueError("bad " + name)
    if job.end_offset is not None and not _is_int(job.end_offset):
        raise ValueError("bad end_offset")
    for name in ("session_id", "transcript_path", "hint"):
        value = getattr(job, name)
        if value is not None and not isinstance(value, str):
            raise ValueError("bad " + name)
    if not isinstance(job.payload, dict):
        raise ValueError("bad payload")
    return job


def _id_of(path: Path) -> str:
    """The job id a queue file name claims: the part before the first dot."""
    return path.name.split(".", 1)[0]


def _load(path: Path, check_name: bool = True) -> Job:
    """Read a job file. ValueError means the content is bad; OSError means try later."""
    info = os.lstat(str(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    if info.st_size > MAX_JOB_BYTES:
        raise ValueError("job file too large")
    try:
        job = _from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (RecursionError, OverflowError) as exc:
        raise ValueError("unparsable content") from exc
    if check_name and job.id != _id_of(path):
        raise ValueError("name does not match id")
    # The file's modification time is when it was written: a time claimed beyond it
    # cannot be true, and the cap stays the same on every later load.
    job.not_before = min(job.not_before, info.st_mtime + MAX_NOT_BEFORE_AHEAD_S)
    job.created = min(job.created, info.st_mtime)
    return job


def _dump(job: Job) -> str:
    return json.dumps(asdict(job), sort_keys=True)


def _set_aside(paths: StorePaths, path: Path, why: str) -> None:
    """Move an unusable job file out of the queue and log it."""
    try:
        paths.jobs_bad.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(str(path), str(paths.jobs_bad / (uuid.uuid4().hex[:12] + ".json")))
    except OSError:
        pass
    log(paths, "job_unreadable", reason=why)


def _list(paths: StorePaths, folder: Path, kind: str, repair: bool = True) -> List[Path]:
    """Regular files of the right shape for this folder. A *.json file with any other
    name is set aside; a link, FIFO, temporary or foreign file is never opened."""
    found = []
    try:
        names = sorted(folder.iterdir())
    except OSError:
        return []
    suffix = ".moving" if kind == "moving" else ".json"
    for p in names:
        if p.suffix != suffix:
            continue
        try:
            if not stat.S_ISREG(os.lstat(str(p)).st_mode):
                continue
        except OSError:
            continue
        if _NAME_RE[kind].match(p.name):
            found.append(p)
        elif repair and kind != "moving":
            _set_aside(paths, p, "unexpected name")
    return found


def _scan(paths: StorePaths, folder: Path, kind: str, repair: bool = True) -> Iterator[Tuple[Path, Job]]:
    """Yield (path, job) for each valid job file. A file with bad content is set aside;
    one that cannot be read right now is skipped and left for the next round."""
    for path in _list(paths, folder, kind, repair):
        try:
            yield path, _load(path, check_name=kind != "moving")
        except ValueError as exc:  # includes JSON and encoding errors
            if repair:
                _set_aside(paths, path, type(exc).__name__)
        except OSError:
            continue


def _publish(src: Path, target: Path) -> bool:
    """Make src's content appear as target without replacing an existing target.
    False when target exists. Without hard links it checks for target and then uses
    os.replace, which leaves a race with a concurrent creator of the same name; the
    source is consumed then. Otherwise the source stays and the caller removes it."""
    try:
        os.link(str(src), str(target))
        return True
    except FileExistsError:
        return False
    except OSError:
        if target.exists():
            return False
        os.replace(str(src), str(target))
        return True


def _unique(prefix: str) -> str:
    return prefix + "." + uuid.uuid4().hex


def enqueue(paths: StorePaths, job: Job) -> Path:
    """Write the job file atomically into pending/ and return its path.

    Sets job.id: an id that is not a plain token, or that already exists in pending/,
    is replaced by a generated one, so a file name comes only from code and no pending
    job is overwritten."""
    if not isinstance(job.id, str) or not _SAFE_ID.match(job.id):
        job.id = new_job_id()
    if not job.created:
        job.created = time.time()
    paths.jobs_pending.mkdir(parents=True, exist_ok=True, mode=0o700)
    for _ in range(8):
        target = paths.jobs_pending / (job.id + ".json")
        staging = paths.jobs_pending / (_unique(job.id) + ".tmp")
        atomic_write_text(staging, _dump(job))
        published = False
        try:
            published = _publish(staging, target)
        finally:
            _remove(staging)
        if published:
            return target
        job.id = new_job_id()
    raise OSError("could not enqueue job")


def claim(paths: StorePaths, account: str, now: float,
          prefer: AbstractSet[str] = frozenset()) -> Optional[Claimed]:
    """Move the oldest eligible job of this account to running/, an eligible job named in
    `prefer` before any other; None when none is left."""
    eligible = [(job.id not in prefer, job.created, path.name, path, job)
                for path, job in _scan(paths, paths.jobs_pending, "pending")
                if job.account == account and job.not_before <= now]
    eligible.sort(key=lambda entry: entry[:3])
    paths.jobs_running.mkdir(parents=True, exist_ok=True, mode=0o700)
    for _other, _created, _name, path, scanned in eligible:
        job_id = scanned.id
        token = uuid.uuid4().hex
        target = paths.jobs_running / ("%s.%s.json" % (job_id, token))
        try:
            # The running age counts from the claim. Stamping before the rename means
            # a loser of the race finds the file already gone.
            os.utime(str(path), (now, now))
            os.replace(str(path), str(target))
        except OSError:
            continue
        try:
            job = _load(target)
            job.created = min(job.created, scanned.created)  # keep the caps from pending
            job.not_before = min(job.not_before, scanned.not_before)
            return Claimed(job, target, token)
        except ValueError as exc:
            _set_aside(paths, target, type(exc).__name__)
        except OSError:  # unreadable for the moment: back to pending for a later round
            try:
                if _publish(target, path):
                    _remove(target)
            except OSError:
                pass  # the running file vanished meanwhile
    return None


def _own(c_path: Path, folder: Optional[Path] = None) -> Optional[Path]:
    """Take exclusive hold of a queue file under a name stamped with the wall clock."""
    mine = (folder or c_path.parent) / ("%s.%s.moving" % (_id_of(c_path), uuid.uuid4().hex))
    try:
        stamp = time.time()
        os.utime(str(c_path), (stamp, stamp))
        os.rename(str(c_path), str(mine))
    except OSError:
        return None
    return mine


def _move_to_pending(paths: StorePaths, held: Path, job: Job) -> Optional[Path]:
    """Publish the job from its owned file into pending/ without replacing a pending
    job of the same id. A running job gets a fresh id on collision. A reschedule
    keeps the published copy and returns None. The new content is written to a
    temporary file first; only then is ownership confirmed by renaming the held
    file to a name nobody else knows (OSError if the claim was lost meanwhile), the
    content put in place and the file linked into pending. The held path is never
    re-created. A stall of more than max_age_s inside the few calls after the
    confirmation is the one gap left."""
    mine = None  # type: Optional[Path]
    for _ in range(8):
        staging = held.with_name("%s.%s.tmp" % (_id_of(held), uuid.uuid4().hex))
        try:
            atomic_write_text(staging, _dump(job))
            stamp = time.time()
            if mine is None:
                os.utime(str(held), (stamp, stamp))
                mine = held.with_name("%s.%s.moving" % (_id_of(held), uuid.uuid4().hex))
                os.rename(str(held), str(mine))
            else:
                os.utime(str(mine), (stamp, stamp))
            os.replace(str(staging), str(mine))
        finally:
            _remove(staging)
        target = paths.jobs_pending / (job.id + ".json")
        if _publish(mine, target):
            _remove(mine)
            return target
        if held.parent == paths.jobs_pending:
            _remove(mine)
            return None
        job.id = new_job_id()
    raise OSError("could not move job to pending")


def reclaim_stale(paths: StorePaths, now: float, max_age_s: float,
                  max_attempts: Optional[int] = None,
                  on_drop: Optional[Callable[[Job], None]] = None,
                  is_final: Optional[Callable[[Job], bool]] = None) -> int:
    """Return running jobs older than max_age_s to pending/, counting an attempt for
    each; with max_attempts, a job that exceeds it is dropped. An owned (.moving) file
    in running/ older than max_age_s is recovered the same way. An owned file in pending/
    is an interrupted reschedule and becomes eligible without using an attempt, unless
    its published copy already carries the work. A job
    to drop that has another file running, being moved or pending (`_queued_besides`) is not
    dropped: that file carries it, and the stale one is removed. A leftover name for the very
    file being dropped is not another file: the drop is recorded, and the leftover is removed
    as final when it goes stale.
    Returns how many were put back. now is the caller's clock, the same one claim() was
    given; owned and temporary files are stamped and judged with the wall clock.

    A job that `is_final` recognizes is removed without using another attempt.
    `on_drop` records a drop's outcome before the job's last file is removed; when it
    raises, the file stays owned, and a later call recovers it and drops it again, so
    `on_drop` must be idempotent."""
    moved = 0
    candidates = (_list(paths, paths.jobs_running, "running")
                  + _list(paths, paths.jobs_running, "moving")
                  + _list(paths, paths.jobs_pending, "moving"))
    wall = time.time()
    for path in candidates:
        try:
            info = os.lstat(str(path))
            if path.suffix == ".moving":
                if info.st_nlink > 1:  # already linked into pending: only the leftover
                    _remove(path)
                    continue
                if wall - info.st_mtime <= max_age_s:  # owned files carry wall-clock stamps
                    continue
            elif now - info.st_mtime <= max_age_s:
                continue
        except OSError:
            continue
        held = _own(path)
        if held is None:
            continue
        try:
            job = _load(held, check_name=False)
        except ValueError as exc:
            _set_aside(paths, held, type(exc).__name__)
            continue
        except OSError:
            continue
        if is_final is not None and is_final(job):
            _remove(held)
            continue
        rescheduling = path.parent == paths.jobs_pending
        if rescheduling:
            copy = _queued_besides(paths, job.id, held)
            if copy is not None:
                if copy.suffix == ".json":
                    _remove(held)
                    continue
                # Let a worker's requeue or another live reschedule publish first.
                try:
                    if copy.parent == paths.jobs_running or wall - copy.lstat().st_mtime <= max_age_s:
                        continue
                except OSError:
                    continue
            job.not_before = min(job.not_before, now)
        else:
            job.attempts += 1
        if not rescheduling and max_attempts is not None and job.attempts > max_attempts:
            if _queued_besides(paths, job.id, held, other_file=True):  # the copy runs, and decides the drop
                _remove(held)
                continue
            if on_drop is not None:
                try:
                    on_drop(job)
                except Exception:
                    log(paths, "job-lost", job=job.id, step="drop")
                    continue
            log(paths, "job_dropped", job=job.id, kind=job.kind, reason="retries-exhausted")
            _remove(held)
            continue
        try:
            if _move_to_pending(paths, held, job) is not None:
                moved += 1
        except OSError:
            continue
    for folder in (paths.jobs_pending, paths.jobs_running):
        try:
            for p in folder.iterdir():
                if p.suffix == ".tmp" and wall - os.lstat(str(p)).st_mtime > max_age_s:
                    _remove(p)
        except OSError:
            continue
    return moved


def _remove(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def finish(paths: StorePaths, c: Claimed) -> bool:
    """Remove the claim's running file; False when the claim was lost to a reclaim."""
    return _remove(c.path)


def requeue(paths: StorePaths, c: Claimed, not_before: float, count_attempt: bool) -> bool:
    """Put the job back in pending/ for the same account, eligible at not_before.
    False, changing nothing, when the claim was lost to a reclaim; also False when a
    later step fails, in which case the owned file stays in running/ for reclaim_stale
    to restore."""
    held = _own(c.path)
    if held is None:
        return False
    job = replace(c.job, not_before=not_before,
                  attempts=c.job.attempts + (1 if count_attempt else 0))
    try:
        _move_to_pending(paths, held, job)
    except OSError:
        return False
    c.job = job
    return True


def drop(paths: StorePaths, c: Claimed, reason: str) -> bool:
    """Log and remove the claim's running file; False when the claim was lost."""
    if not _remove(c.path):
        return False
    log(paths, "job_dropped", job=c.job.id, kind=c.job.kind, reason=reason)
    return True


def queued_jobs(paths: StorePaths, account: Optional[str]) -> List[Tuple[str, Job]]:
    found = {}
    for folder, kind in _scan_order(paths) + ((paths.jobs_running, "running"),):
        for _, job in _scan(paths, folder, kind, repair=False):
            if account is None or account == job.account:
                found[job.id] = ("pending" if kind == "pending" else "running", job)
    return sorted(found.values(), key=lambda entry: (entry[1].created, entry[1].id))


def retry_now(paths: StorePaths, job_id: str, now: float) -> bool:
    if not _PENDING_NAME.fullmatch(job_id + ".json"):
        return False
    path = paths.jobs_pending / (job_id + ".json")
    held = _own(path)
    if held is None:
        return False
    try:
        job = _load(held)
        job.not_before = now
        return _move_to_pending(paths, held, job) is not None
    except FileNotFoundError:
        return False


def find_queued(paths: StorePaths, job_id: str) -> Optional[Job]:
    """The job with this id when it is pending, being moved or running, else None."""
    for folder, how in _scan_order(paths):
        for _p, job in _scan(paths, folder, how):
            if job.id == job_id:
                return job
    return None


def has_pending_file(paths: StorePaths) -> bool:
    """True when the pending folder holds a job file of any account. It stops at the first
    one and reads, sorts and sets aside nothing, so its cost does not grow with the backlog;
    the account is not in the file name, so a worker it starts may find nothing of its own."""
    try:
        with os.scandir(str(paths.jobs_pending)) as entries:
            for entry in entries:
                if ((_PENDING_NAME.match(entry.name) or _MOVING_NAME.match(entry.name))
                        and entry.is_file(follow_symlinks=False)):
                    return True
    except OSError:
        return False
    return False


def pending_count(paths: StorePaths, account: str) -> int:
    return sum(1 for _p, job in _scan(paths, paths.jobs_pending, "pending")
               if job.account == account)


def _scan_order(paths: StorePaths) -> Tuple[Tuple[Path, str], ...]:
    """The folders of a queue-wide scan, in the order a job travels when it goes back to the
    queue (running, then moving, then pending), so a job requeued during the scan is seen in
    whichever folder the scan has reached."""
    return ((paths.jobs_running, "running"), (paths.jobs_running, "moving"),
            (paths.jobs_pending, "moving"), (paths.jobs_pending, "pending"))


def _file_of(path: Path) -> Optional[Tuple[int, int]]:
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _queued_besides(paths: StorePaths, job_id: str, held: Path,
                    other_file: bool = False) -> Optional[Path]:
    """Another file carrying this job, preferring a published copy, then a worker's move.
    With other_file, another name for held's own file, such as the owned name a publication
    left behind, does not count: it carries nothing held does not."""
    own = _file_of(held) if other_file else None
    moving = None
    for folder, how in _scan_order(paths) + ((paths.jobs_running, "running"),):
        for path, job in _scan(paths, folder, how):
            if job.id != job_id or path == held or own is not None and _file_of(path) == own:
                continue
            if how != "moving":
                return path
            if moving is None or folder == paths.jobs_running:
                moving = path
    return moving


def _has_job(paths: StorePaths, account: Optional[str], kind: str, key: str) -> bool:
    for folder, how in _scan_order(paths):
        for _p, job in _scan(paths, folder, how):
            if ((account is None or job.account == account) and job.kind == kind
                    and job.payload.get("key") == key):
                return True
    return False


def has_pending(paths: StorePaths, account: str, kind: str, key: str) -> bool:
    """True when a job of this account, kind and key is running, being moved or pending.
    The folders are scanned in that order, so a job that goes back to the queue during the
    scan is still seen; a job claimed during it can be missed."""
    return _has_job(paths, account, kind, key)


def has_pending_any(paths: StorePaths, kind: str, key: str) -> bool:
    """Like `has_pending`, for a job of any account."""
    return _has_job(paths, None, kind, key)


def earlier_jobs(paths: StorePaths, session_id: str, start_offset: int,
                 exclude_id: str) -> List[Job]:
    """The other jobs of this session that start before start_offset and are running, being
    moved or pending. The folders are scanned running, moving, pending and running again, so
    a job that goes back to the queue during the scan is still seen, and so is one claimed
    during the pending pass."""
    found = {}  # type: Dict[str, Job]
    for folder, how in _scan_order(paths) + ((paths.jobs_running, "running"),):
        for _p, job in _scan(paths, folder, how):
            if (job.session_id == session_id and job.id != exclude_id
                    and job.start_offset < start_offset):
                found.setdefault(job.id, job)
    return list(found.values())
