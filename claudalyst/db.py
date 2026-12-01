"""The store database: one SQLite file per OS user, shared by hooks, workers and the CLI.

Concurrency model: WAL journal, explicit `BEGIN IMMEDIATE` write transactions and a
busy timeout chosen by the caller. A connection that cannot get the write lock in
time raises `sqlite3.OperationalError` ("database is locked"); hooks pass a very
short timeout and skip their work when that happens. Every statement is
parameterized.
"""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple, Union

BUSY_TIMEOUT_S = 10.0
SCHEMA_VERSION = 5
MATERIALIZED_SINCE = 3  # the version that gave `materialized` its checkout columns
ITEM_COLUMNS_SINCE = 4  # the version that gave `items` `forked_from` and `user_pending`
SEGMENTS_SINCE = 5  # the version that added `applied_segments` and `proposals`
MIN_SQLITE = (3, 24, 0)  # upsert syntax


class SchemaTooNew(Exception):
    """The database was written by a newer schema than this code knows."""


def is_busy(exc: BaseException) -> bool:
    """True when exc is SQLite's "database is locked or busy" error."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    name = getattr(exc, "sqlite_errorname", None)
    if name:
        return name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
    message = str(exc).lower()
    return "locked" in message or "busy" in message


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS repos (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        identity TEXT NOT NULL,
        root TEXT NOT NULL,
        common_dir TEXT,
        tags TEXT NOT NULL DEFAULT '[]',
        fingerprint TEXT NOT NULL DEFAULT '',
        purpose TEXT,
        readme_hash TEXT,
        paused INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT PRIMARY KEY,
        transcript_path TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        account TEXT NOT NULL,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS sessions_repo ON sessions (repo_id, account, last_seen)",
    """CREATE TABLE IF NOT EXISTS ledger (
        session_id TEXT PRIMARY KEY,
        offset INTEGER NOT NULL DEFAULT 0,
        record_id TEXT,
        enqueued_offset INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS runs (
        job_id TEXT PRIMARY KEY,
        account TEXT NOT NULL,
        repo_id TEXT,
        started REAL NOT NULL,
        finished REAL,
        outcome TEXT,
        reason TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS runs_account ON runs (account, started)",
    """CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        user_scope INTEGER NOT NULL DEFAULT 0,
        requirements TEXT NOT NULL DEFAULT '[]',
        origin_repo TEXT NOT NULL DEFAULT '',
        text TEXT NOT NULL DEFAULT '',
        why TEXT NOT NULL DEFAULT '',
        tied_to TEXT,
        name TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        files TEXT NOT NULL DEFAULT '{}',
        created_by_claudalyst INTEGER NOT NULL DEFAULT 1,
        version INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL DEFAULT 0,
        updated REAL NOT NULL DEFAULT 0,
        last_evidence REAL NOT NULL DEFAULT 0,
        evidence_count INTEGER NOT NULL DEFAULT 0,
        confirmations INTEGER NOT NULL DEFAULT 0,
        contradictions INTEGER NOT NULL DEFAULT 0,
        usage_count INTEGER NOT NULL DEFAULT 0,
        last_loaded REAL,
        replaced_by TEXT,
        not_shown INTEGER NOT NULL DEFAULT 0,
        stale_flag INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0,
        forked_from TEXT,
        user_pending INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS items_kind_status ON items (kind, status)",
    """CREATE TABLE IF NOT EXISTS item_repos (
        item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        repo_id TEXT NOT NULL,
        PRIMARY KEY (item_id, repo_id)
    )""",
    "CREATE INDEX IF NOT EXISTS item_repos_repo ON item_repos (repo_id)",
    """CREATE TABLE IF NOT EXISTS versions (
        item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        content TEXT NOT NULL,
        created REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (item_id, version)
    )""",
    """CREATE TABLE IF NOT EXISTS evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL REFERENCES items (id) ON DELETE CASCADE,
        session_id TEXT NOT NULL,
        segment_ref TEXT NOT NULL,
        quote TEXT,
        at REAL NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS evidence_item ON evidence (item_id)",
    """CREATE TABLE IF NOT EXISTS tombstones (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        key TEXT NOT NULL,
        repo_id TEXT,
        prior_status TEXT,
        created REAL NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS tombstones_repo ON tombstones (repo_id)",
    "CREATE INDEX IF NOT EXISTS tombstones_item ON tombstones (item_id)",
    """CREATE TABLE IF NOT EXISTS materialized (
        repo_id TEXT NOT NULL,
        checkout TEXT NOT NULL,
        checkout_root TEXT NOT NULL,
        folder TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('done', 'pending', 'removing')),
        item_id TEXT NOT NULL,
        hash TEXT NOT NULL,
        version INTEGER NOT NULL,
        files TEXT NOT NULL DEFAULT '{}',
        scratch TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (repo_id, checkout, folder, state)
    )""",
    """CREATE TABLE IF NOT EXISTS changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at REAL NOT NULL,
        item_id TEXT NOT NULL,
        repo_id TEXT,
        action TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS changes_at ON changes (at)",
    "CREATE INDEX IF NOT EXISTS changes_item ON changes (item_id)",
    """CREATE TABLE IF NOT EXISTS review_marks (
        item_id TEXT PRIMARY KEY REFERENCES items (id),
        through_change INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS merges (
        id INTEGER PRIMARY KEY,
        at REAL NOT NULL,
        keep_id TEXT NOT NULL,
        keep_before TEXT NOT NULL,
        absorbed TEXT NOT NULL,
        undone REAL
    )""",
    """CREATE TABLE IF NOT EXISTS not_shown (
        item_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        PRIMARY KEY (item_id, repo_id)
    )""",
    """CREATE TABLE IF NOT EXISTS file_work (
        item_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('archive', 'mirror')),
        version INTEGER NOT NULL,
        PRIMARY KEY (item_id, kind, version)
    )""",
    # One row per segment whose answer was applied: the unique key makes a second apply of
    # the same segment a conflict inside its own write transaction.
    """CREATE TABLE IF NOT EXISTS applied_segments (
        segment_ref TEXT PRIMARY KEY,
        at REAL NOT NULL DEFAULT 0
    )""",
    # An edit of a learned folder held for the person (`edits_confirm` `propose`): one per
    # item and checkout; `version` is the item's version the edit was merged against and
    # `hashes` the folder's listed files as read.
    """CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        checkout TEXT NOT NULL,
        checkout_root BLOB,
        folder TEXT NOT NULL,
        version INTEGER NOT NULL,
        description TEXT NOT NULL,
        body TEXT NOT NULL,
        files TEXT NOT NULL DEFAULT '{}',
        hashes TEXT NOT NULL DEFAULT '{}',
        confirms INTEGER NOT NULL DEFAULT 0,
        created REAL NOT NULL DEFAULT 0,
        UNIQUE (item_id, repo_id, checkout)
    )""",
)

_ITEM_COLUMNS = (("forked_from", "TEXT"), ("user_pending", "INTEGER NOT NULL DEFAULT 0"))


def _enable_wal(conn: sqlite3.Connection, busy_timeout: float) -> None:
    """Switch to WAL, retrying while busy, within about the caller's timeout.

    SQLite can report busy for the journal-mode switch without calling the busy
    handler, so the timeout is honored here by retrying. Each attempt waits at most
    the time remaining; the caller's busy timeout is restored afterwards.
    """
    deadline = time.monotonic() + busy_timeout
    delay = 0.005
    try:
        while True:
            remaining = max(deadline - time.monotonic(), 0.001)
            conn.execute("PRAGMA busy_timeout = %d" % max(1, int(remaining * 1000)))
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if not is_busy(exc):
                    raise
                try:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                    if str(mode).lower() == "wal":
                        return
                except sqlite3.OperationalError as inner:
                    if not is_busy(inner):
                        raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.05)
    finally:
        conn.execute("PRAGMA busy_timeout = %d" % int(busy_timeout * 1000))


def _is_file_path(path: str) -> bool:
    return bool(path) and path != ":memory:" and not path.startswith("file:")


def _make_private(path: Path) -> None:
    """Create the database file as 0600, or tighten wide permissions on it and its
    -wal and -shm files. Does nothing when the parent folder is missing."""
    if not path.parent.is_dir():
        return
    if not path.exists():
        os.close(os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600))
        return
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            if candidate.stat().st_mode & 0o077:
                candidate.chmod(0o600)
        except OSError:
            pass


def connect(path: Union[str, Path], busy_timeout: float = BUSY_TIMEOUT_S) -> sqlite3.Connection:
    """Open the database with WAL, foreign keys, Row results and a busy timeout (seconds).

    Statements run in autocommit mode; writes go through `transaction`. A new
    database file is created readable by its owner only, and an existing one is
    tightened to that (the -wal and -shm files inherit it).
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError("SQLite %s or newer is required; found %s" % (
            ".".join(str(n) for n in MIN_SQLITE), sqlite3.sqlite_version))
    if os.name != "nt" and _is_file_path(str(path)):
        _make_private(Path(path))
    conn = sqlite3.connect(str(path), timeout=busy_timeout, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = %d" % int(busy_timeout * 1000))
        conn.execute("PRAGMA foreign_keys = ON")
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "wal":
            _enable_wal(conn, busy_timeout)
        conn.execute("PRAGMA synchronous = NORMAL")
    except BaseException:
        conn.close()
        raise
    if os.name != "nt" and _is_file_path(str(path)):
        _make_private(Path(path))
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Hold the write lock for the block: commit on success, roll back on any exception.

    Inside an open transaction the block joins it and the outer block decides.
    """
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    else:
        try:
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise


_OLD_MATERIALIZED = "materialized_before_checkouts"


def _old_materialized(conn: sqlite3.Connection) -> str:
    """Move a `materialized` table without checkout columns aside; the name it now has."""
    conn.execute("DROP TABLE IF EXISTS %s" % _OLD_MATERIALIZED)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(materialized)")}
    if columns and "checkout" not in columns:
        conn.execute("ALTER TABLE materialized RENAME TO %s" % _OLD_MATERIALIZED)
    else:
        conn.execute("CREATE TABLE %s (repo_id TEXT)" % _OLD_MATERIALIZED)
    return _OLD_MATERIALIZED


def _materialized_per_checkout(conn: sqlite3.Connection, old: str) -> None:
    """Copy each row of the old table to the checkout at its repository's recorded root.

    A row whose repository has no usable root (none recorded, or one stored with replaced
    bytes, which names no real folder) is dropped: nothing in a checkout is then owned by it.
    Whether the folder still holds that item, with those hashes, is checked by every sync
    before it changes anything. A row without files lists only its SKILL.md hash."""
    from . import materialized  # imports this module
    columns = {r[1] for r in conn.execute("PRAGMA table_info(%s)" % old)}
    needed = {"repo_id", "folder", "state", "item_id", "hash", "version"}
    if needed <= columns:
        files = "o.files" if "files" in columns else "NULL"
        scratch = "o.scratch" if "scratch" in columns else "'[]'"
        rows = conn.execute(
            "SELECT o.repo_id, o.folder, o.state, o.item_id, o.hash, o.version, "
            "%s AS files, %s AS scratch, r.root FROM %s o JOIN repos r ON r.id = o.repo_id"
            % (files, scratch, old)).fetchall()
        for row in rows:
            root = row["root"]
            if not isinstance(root, str) or not root or "\ufffd" in root:
                continue
            listed = row["files"] if isinstance(row["files"], str) else json.dumps(
                {"SKILL.md": row["hash"]})
            conn.execute(
                "INSERT OR IGNORE INTO materialized (repo_id, checkout, checkout_root, folder, "
                "state, item_id, hash, version, files, scratch) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["repo_id"], materialized.checkout_id(root),
                 materialized.root_value(materialized.checkout_root(root)), row["folder"],
                 row["state"], row["item_id"], row["hash"], row["version"], listed,
                 row["scratch"] if isinstance(row["scratch"], str) else "[]"))
    conn.execute("DROP TABLE %s" % old)


def _add_item_columns(conn: sqlite3.Connection) -> None:
    """Add the `items` columns a store older than ITEM_COLUMNS_SINCE lacks."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    for name, kind in _ITEM_COLUMNS:
        if name not in have:
            conn.execute("ALTER TABLE items ADD COLUMN %s %s" % (name, kind))


def migrate(conn: sqlite3.Connection) -> None:
    """Create or upgrade the schema; safe to call repeatedly and from several processes.

    A store older than MATERIALIZED_SINCE has its `materialized` table rebuilt in the
    per-checkout shape (`_materialized_per_checkout`): each row moves to the checkout at its
    repository's recorded root, so the folders written there stay owned. A store older than
    SEGMENTS_SINCE records every segment its evidence names as applied.
    """
    def current() -> int:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SchemaTooNew("database schema %d is newer than supported %d"
                               % (version, SCHEMA_VERSION))
        return version

    if current() == SCHEMA_VERSION:
        return
    with transaction(conn):
        found = current()
        if found == SCHEMA_VERSION:
            return
        old_rows = _old_materialized(conn) if 0 < found < MATERIALIZED_SINCE else None
        for statement in _SCHEMA:
            conn.execute(statement)
        if old_rows is not None:
            _materialized_per_checkout(conn, old_rows)
        if 0 < found < ITEM_COLUMNS_SINCE:
            _add_item_columns(conn)
        if 0 < found < SEGMENTS_SINCE:
            # A segment with evidence was applied before the table existed.
            conn.execute("INSERT OR IGNORE INTO applied_segments (segment_ref, at) "
                         "SELECT segment_ref, MIN(at) FROM evidence GROUP BY segment_ref")
        conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)


# meta

def meta_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


# ledger

@dataclass
class LedgerEntry:
    session_id: str
    offset: int = 0
    record_id: Optional[str] = None
    enqueued_offset: int = 0


def ledger_get(conn: sqlite3.Connection, session_id: str) -> LedgerEntry:
    row = conn.execute(
        "SELECT offset, record_id, enqueued_offset FROM ledger WHERE session_id = ?",
        (session_id,)).fetchone()
    if row is None:
        return LedgerEntry(session_id=session_id)
    return LedgerEntry(session_id=session_id, offset=row["offset"],
                       record_id=row["record_id"], enqueued_offset=row["enqueued_offset"])


def ledger_mark_enqueued(conn: sqlite3.Connection, session_id: str, offset: int) -> None:
    """Record how far jobs have been enqueued; never moves backward."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO ledger (session_id, offset, record_id, enqueued_offset) "
            "VALUES (?, 0, NULL, ?) "
            "ON CONFLICT (session_id) DO UPDATE SET "
            "enqueued_offset = MAX(enqueued_offset, excluded.enqueued_offset)",
            (session_id, offset))


LEDGER_SKIPS_PREFIX = "ledger-skips:"  # meta key prefix: a session's skips not yet committed
LEDGER_SKIPPED_PREFIX = "ledger-skipped:"  # meta key prefix: every stretch a session skipped


def _pairs(conn: sqlite3.Connection, key: str) -> List[Tuple[int, int]]:
    """The `(start, end)` pairs stored under `key`, sorted by start; an entry that is not
    such a pair is left out."""
    try:
        value = json.loads(meta_get(conn, key) or "[]")
    except ValueError:
        return []
    pairs = []  # type: List[Tuple[int, int]]
    for pair in value if isinstance(value, list) else []:
        if (isinstance(pair, list) and len(pair) == 2
                and all(type(n) is int for n in pair) and pair[0] < pair[1]):
            pairs.append((pair[0], pair[1]))
    return sorted(pairs)


def _set_pairs(conn: sqlite3.Connection, key: str, pairs: List[Tuple[int, int]]) -> None:
    if pairs:
        meta_set(conn, key, json.dumps([list(pair) for pair in pairs]))
    else:
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))


def _skips(conn: sqlite3.Connection, session_id: str) -> List[Tuple[int, int]]:
    """The session's skipped stretches the committed offset has not crossed yet."""
    return _pairs(conn, LEDGER_SKIPS_PREFIX + session_id)


def _set_skips(conn: sqlite3.Connection, session_id: str,
               skips: List[Tuple[int, int]]) -> None:
    _set_pairs(conn, LEDGER_SKIPS_PREFIX + session_id, skips)


def _joined(pairs: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """The pairs with the ones that overlap or adjoin joined into one."""
    out = []  # type: List[Tuple[int, int]]
    for start, end in sorted(pairs):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _across(offset: int, skips: List[Tuple[int, int]]) -> int:
    """`offset` moved across each skip whose start it reaches, adjoining skips included."""
    for start, end in skips:
        if start > offset:
            break
        offset = max(offset, end)
    return offset


def ledger_reach(conn: sqlite3.Connection, session_id: str) -> int:
    """The committed offset moved across the skips it reaches: where the session's next range
    starts once the work before it is done."""
    return _across(ledger_get(conn, session_id).offset, _skips(conn, session_id))


def ledger_skip(conn: sqlite3.Connection, session_id: str, offset: int) -> None:
    """Mark the range from the enqueued offset up to `offset` taken without a job (a paused or
    excluded stretch), and record it as a skip, joined to a skip it adjoins. The committed
    offset is not moved here: a job published without its ledger write is invisible to the
    ledger, so the skip is crossed only when a commit reaches its start (`ledger_commit`), and
    never ahead of earlier outstanding work. Neither offset moves backward. The stretch is
    also kept after a commit crosses it, for a transcript that shrinks
    (`ledger_skipped_within`)."""
    with transaction(conn):
        start = ledger_get(conn, session_id).enqueued_offset
        if offset <= start:
            return
        ledger_mark_enqueued(conn, session_id, offset)
        skips = _skips(conn, session_id)
        if skips and skips[-1][1] == start:
            skips[-1] = (skips[-1][0], offset)
        else:
            skips.append((start, offset))
        _set_skips(conn, session_id, skips)
        key = LEDGER_SKIPPED_PREFIX + session_id
        _set_pairs(conn, key, _joined(_pairs(conn, key) + [(start, offset)]))


def ledger_skip_shorter(conn: sqlite3.Connection, session_id: str, offset: int) -> None:
    """Keep the stretch from 0 to `offset` as skipped, for a shrink only
    (`ledger_skipped_within`): a paused or excluded stretch of a transcript measured below
    its enqueued offset, so replaced by a shorter file or shrunk and grown again. Neither
    offset moves: the next capture declares the transcript shorter, and the ledger restarts
    past the stretch. What the shorter file kept from before is not learned again."""
    if offset <= 0:
        return
    with transaction(conn):
        key = LEDGER_SKIPPED_PREFIX + session_id
        _set_pairs(conn, key, _joined(_pairs(conn, key) + [(0, offset)]))


def ledger_skipped_within(conn: sqlite3.Connection, session_id: str, size: int) -> int:
    """Where the ledger of a session whose transcript shrank to the complete size `size`
    restarts: past the last stretch it skipped (`ledger_skip`, `ledger_skip_shorter`, while
    paused or excluded) that the shorter transcript still holds, cut at `size`, so a
    transcript that kept those bytes never has them queued; 0 when it holds none."""
    ends = [min(end, size) for start, end in _pairs(conn, LEDGER_SKIPPED_PREFIX + session_id)
            if start < size]
    return max(ends, default=0)


def ledger_skip_range(conn: sqlite3.Connection, session_id: str, start: int,
                      end: int) -> None:
    """Record the range from `start` to `end`, already enqueued, as a skip: it will never be
    processed (a dropped job), so a commit that reaches its start crosses it
    (`ledger_commit`), never ahead of the work before it. Neither offset moves here. A range
    that is empty, already committed or already recorded changes nothing."""
    with transaction(conn):
        if end <= start or end <= ledger_get(conn, session_id).offset:
            return
        skips = _skips(conn, session_id)
        if not any(s <= start and end <= e for s, e in skips):
            _set_skips(conn, session_id, sorted(skips + [(start, end)]))


def ledger_commit(conn: sqlite3.Connection, session_id: str, offset: int,
                  record_id: Optional[str]) -> None:
    """Record how far a transcript is processed; never moves backward. A committed offset that
    reaches the start of a skip moves across it, and across the skips adjoining it, keeping
    the record id (`ledger_skip`).

    The record id changes only together with an offset that is not behind.
    """
    with transaction(conn):
        conn.execute(
            "INSERT INTO ledger (session_id, offset, record_id, enqueued_offset) "
            "VALUES (?, ?, ?, 0) "
            "ON CONFLICT (session_id) DO UPDATE SET "
            "record_id = CASE WHEN excluded.offset >= ledger.offset "
            "THEN excluded.record_id ELSE ledger.record_id END, "
            "offset = MAX(ledger.offset, excluded.offset)",
            (session_id, offset, record_id))
        skips = _skips(conn, session_id)
        if not skips:
            return
        committed = ledger_get(conn, session_id).offset
        reached = _across(committed, skips)
        if reached > committed:
            conn.execute("UPDATE ledger SET offset = ? WHERE session_id = ?",
                         (reached, session_id))
        left = [pair for pair in skips if pair[1] > reached]
        if left != skips:
            _set_skips(conn, session_id, left)


LEDGER_GENERATION_PREFIX = "ledger-generation:"  # meta key prefix: the reset count of a session


def ledger_generation(conn: sqlite3.Connection, session_id: str) -> int:
    """How many times the session's ledger was reset."""
    try:
        return max(int(meta_get(conn, LEDGER_GENERATION_PREFIX + session_id) or 0), 0)
    except ValueError:
        return 0


def ledger_reset(conn: sqlite3.Connection, session_id: str, offset: int) -> None:
    """Set both offsets to a value, backward included, and forget the record id and the skips.
    Of the stretches kept for a shrink (`ledger_skipped_within`), only what lies before the
    value stays. The session's generation goes up by one."""
    with transaction(conn):
        _set_skips(conn, session_id, [])
        key = LEDGER_SKIPPED_PREFIX + session_id
        _set_pairs(conn, key, [(start, min(end, offset)) for start, end in _pairs(conn, key)
                               if start < offset])
        meta_set(conn, LEDGER_GENERATION_PREFIX + session_id,
                 str(ledger_generation(conn, session_id) + 1))
        conn.execute(
            "INSERT INTO ledger (session_id, offset, record_id, enqueued_offset) "
            "VALUES (?, ?, NULL, ?) "
            "ON CONFLICT (session_id) DO UPDATE SET "
            "offset = excluded.offset, record_id = NULL, "
            "enqueued_offset = excluded.enqueued_offset",
            (session_id, offset, offset))


# runs

def run_started(conn: sqlite3.Connection, job_id: str, account: str,
                repo_id: Optional[str], at: float) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO runs (job_id, account, repo_id, started) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (job_id) DO UPDATE SET account = excluded.account, "
            "repo_id = excluded.repo_id, started = excluded.started, "
            "finished = NULL, outcome = NULL, reason = NULL",
            (job_id, account_value(account), repo_id, at))


def run_finished(conn: sqlite3.Connection, job_id: str, outcome: str,
                 reason: Optional[str], at: float) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE runs SET finished = ?, outcome = ?, reason = ? WHERE job_id = ?",
            (at, outcome, reason, job_id))


def run_closed(conn: sqlite3.Connection, job_id: str, account: str, repo_id: Optional[str],
               started: float, outcome: str, reason: Optional[str], at: float) -> None:
    """`run_finished`, adding the row first when the job never reached `run_started`; an
    added row's start is `started`."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO runs (job_id, account, repo_id, started, finished, outcome, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (job_id) DO UPDATE SET finished = excluded.finished, "
            "outcome = excluded.outcome, reason = excluded.reason",
            (job_id, account_value(account), repo_id, started, at, outcome, reason))


JOB_APPLIED_PREFIX = "job-applied:"  # meta key prefix: a job that applied its own work
_JOB_APPLIED_PART = "part"  # the mark's value while the job applied only some of its work


def mark_job_applied(conn: sqlite3.Connection, job_id: str, complete: bool = True) -> None:
    """Record that the job applied its own work: all of it, or with `complete` false only some
    of it (a segment of a job that has not reached its end). A partial mark never replaces a
    complete one. Written in the transaction of the apply, so a worker that stops before it
    records the run leaves the fact for the next one; the worker forgets it when it closes the
    run (`forget_job_applied`)."""
    if complete:
        meta_set(conn, JOB_APPLIED_PREFIX + job_id, "1")
        return
    with transaction(conn):
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                     (JOB_APPLIED_PREFIX + job_id, _JOB_APPLIED_PART))


def job_applied(conn: sqlite3.Connection, job_id: str) -> bool:
    """True when the job applied its own work, in full or in part (`mark_job_applied`), and
    its run was not closed since."""
    return meta_get(conn, JOB_APPLIED_PREFIX + job_id) is not None


def job_applied_in_part(conn: sqlite3.Connection, job_id: str) -> bool:
    """True when the job's mark says it applied only some of its work (`mark_job_applied`)."""
    return meta_get(conn, JOB_APPLIED_PREFIX + job_id) == _JOB_APPLIED_PART


def forget_job_applied(conn: sqlite3.Connection, job_id: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM meta WHERE key = ?", (JOB_APPLIED_PREFIX + job_id,))


_COUNTED_RUNS = ("FROM runs WHERE account = ? AND started >= ? "
                 "AND (outcome IS NULL OR outcome != 'dropped')")


def runs_since(conn: sqlite3.Connection, account: str, since: float) -> int:
    """The account's runs started at or after `since`, the hourly budget's count; a dropped
    run is left out, so a drop never takes a place in the budget."""
    row = conn.execute("SELECT COUNT(*) AS n " + _COUNTED_RUNS,
                       (account_value(account), since)).fetchone()
    return int(row["n"])


def jobs_counted_since(conn: sqlite3.Connection, account: str, since: float) -> Set[str]:
    """The jobs whose runs `runs_since` counts."""
    return {row["job_id"] for row in conn.execute("SELECT job_id " + _COUNTED_RUNS,
                                                  (account_value(account), since))}


def recent_runs(conn: sqlite3.Connection, limit: int) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM runs ORDER BY started DESC, rowid DESC LIMIT ?", (limit,)).fetchall()


# repos

@dataclass
class RepoRow:
    id: str
    kind: str
    identity: str
    root: str
    common_dir: Optional[str]
    tags: List[str] = field(default_factory=list)
    fingerprint: str = ""
    purpose: Optional[str] = None
    readme_hash: Optional[str] = None
    paused: bool = False


def repo_get(conn: sqlite3.Connection, repo_id: str) -> Optional[RepoRow]:
    row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
    if row is None:
        return None
    return RepoRow(
        id=row["id"], kind=row["kind"], identity=row["identity"], root=row["root"],
        common_dir=row["common_dir"], tags=list(json.loads(row["tags"])),
        fingerprint=row["fingerprint"], purpose=row["purpose"],
        readme_hash=row["readme_hash"], paused=bool(row["paused"]))


def repo_put(conn: sqlite3.Connection, row: RepoRow) -> None:
    """Insert or update a repository row. `paused` is taken from `row` only for a new row;
    an existing row's pause is changed by `set_paused` alone."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO repos (id, kind, identity, root, common_dir, tags, fingerprint, "
            "purpose, readme_hash, paused) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, "
            "identity = excluded.identity, root = excluded.root, "
            "common_dir = excluded.common_dir, tags = excluded.tags, "
            "fingerprint = excluded.fingerprint, purpose = excluded.purpose, "
            "readme_hash = excluded.readme_hash",
            (row.id, row.kind, row.identity, row.root, row.common_dir,
             json.dumps(list(row.tags)), row.fingerprint, row.purpose,
             row.readme_hash, 1 if row.paused else 0))


def repo_insert_if_absent(conn: sqlite3.Connection, row: RepoRow) -> None:
    """Store the row only when no row has this id; an existing row is left untouched."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO repos (id, kind, identity, root, common_dir, tags, fingerprint, "
            "purpose, readme_hash, paused) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (id) DO NOTHING",
            (row.id, row.kind, row.identity, row.root, row.common_dir,
             json.dumps(list(row.tags)), row.fingerprint, row.purpose,
             row.readme_hash, 1 if row.paused else 0))


def set_paused(conn: sqlite3.Connection, repo_id: str, paused: bool) -> None:
    with transaction(conn):
        conn.execute("UPDATE repos SET paused = ? WHERE id = ?",
                     (1 if paused else 0, repo_id))


# sessions

def _path_value(path: str) -> Union[str, bytes]:
    """The stored form of a transcript path: the text itself, or, for a name that is not
    valid UTF-8, the path's filesystem bytes (as checkout roots are kept), read back exactly
    by `session_path`."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return os.fsencode(path)
    return path


def session_path(value: object) -> str:
    """The transcript path a stored `sessions.transcript_path` value names."""
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return value if isinstance(value, str) else ""


def account_value(key: str) -> Union[str, bytes]:
    """The stored form of an account key, which may be a configuration folder: kept as a
    path is (`_path_value`), so a folder name that is not valid UTF-8 is stored and matched
    as its filesystem bytes. Every query that binds an account binds this form."""
    return _path_value(key)


def account_key(value: object) -> str:
    """The account key a stored `account` value names."""
    return session_path(value)


def session_seen(conn: sqlite3.Connection, session_id: str, transcript_path: str,
                 repo_id: str, account: str, at: float) -> None:
    """Record a session; a transcript path or an account key that is not valid UTF-8 is kept
    as its bytes."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO sessions (session_id, transcript_path, repo_id, account, "
            "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (session_id) DO UPDATE SET "
            "transcript_path = CASE WHEN excluded.last_seen >= sessions.last_seen "
            "THEN excluded.transcript_path ELSE sessions.transcript_path END, "
            "repo_id = CASE WHEN excluded.last_seen >= sessions.last_seen "
            "THEN excluded.repo_id ELSE sessions.repo_id END, "
            "account = CASE WHEN excluded.last_seen >= sessions.last_seen "
            "THEN excluded.account ELSE sessions.account END, "
            "last_seen = MAX(sessions.last_seen, excluded.last_seen)",
            (session_id, _path_value(str(transcript_path)), repo_id, account_value(account),
             at, at))


def session_repo(conn: sqlite3.Connection, session_id: str) -> Optional[str]:
    """The repository recorded for a session, or None."""
    row = conn.execute("SELECT repo_id FROM sessions WHERE session_id = ?",
                       (session_id,)).fetchone()
    return None if row is None else row["repo_id"]


def latest_session(conn: sqlite3.Connection, repo_id: str,
                   account: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE repo_id = ? AND account = ? "
        "ORDER BY last_seen DESC, rowid DESC LIMIT 1",
        (repo_id, account_value(account))).fetchone()


# review marks

def repo_ids(conn: sqlite3.Connection) -> List[str]:
    """Every repository the store knows."""
    return [row["id"] for row in conn.execute("SELECT id FROM repos ORDER BY id")]


def newest_change(conn: sqlite3.Connection, item_id: str) -> int:
    """The row id of the item's newest change record; 0 when it has none."""
    return conn.execute("SELECT COALESCE(MAX(id), 0) FROM changes WHERE item_id = ?",
                        (item_id,)).fetchone()[0]


def review_mark(conn: sqlite3.Connection, item_id: str) -> int:
    """The change row id up to which the item has been reviewed; 0 when never."""
    row = conn.execute("SELECT through_change FROM review_marks WHERE item_id = ?",
                       (item_id,)).fetchone()
    return 0 if row is None else row["through_change"]


def review_mark_set(conn: sqlite3.Connection, item_id: str, through_change: int) -> None:
    """Record the item as reviewed through that change row; a mark never moves back."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO review_marks (item_id, through_change) VALUES (?, ?) "
            "ON CONFLICT (item_id) DO UPDATE SET "
            "through_change = MAX(through_change, excluded.through_change)",
            (item_id, through_change))


def review_pending(conn: sqlite3.Connection, repo_id: Optional[str] = None) -> List[sqlite3.Row]:
    """Items with a change record above their review mark, newest change first.

    Each row holds `item_id` and `newest`, the id of the item's newest change row (the order
    rows were committed in, whatever time they carry). With `repo_id`, only the changes that
    concern every repository or that one count, and only for the items whose audience holds
    that repository: a `user` item not removed there, an item of that repository or learned in
    it, and an item with a change recorded for it. For an item removed in that repository only
    the changes recorded for it count (its removal), not later changes elsewhere.
    """
    where = ("WHERE (c.repo_id IS NULL OR c.repo_id = ?) AND ("
             "(i.user_scope = 1 AND i.id NOT IN "
             "(SELECT item_id FROM tombstones WHERE repo_id = ?)) "
             "OR i.origin_repo = ? "
             "OR i.id IN (SELECT item_id FROM item_repos WHERE repo_id = ?) "
             "OR i.id IN (SELECT item_id FROM changes WHERE repo_id = ?)) "
             "AND (c.repo_id = ? OR i.id NOT IN "
             "(SELECT item_id FROM tombstones WHERE repo_id = ?)) "
             if repo_id is not None else "")
    args = (repo_id,) * 7 if repo_id is not None else ()
    return conn.execute(
        "SELECT c.item_id AS item_id, MAX(c.id) AS newest FROM changes c "
        "JOIN items i ON i.id = c.item_id "
        "LEFT JOIN review_marks m ON m.item_id = c.item_id " + where +
        "GROUP BY c.item_id HAVING MAX(c.id) > COALESCE(MAX(m.through_change), 0) "
        "ORDER BY newest DESC", args).fetchall()


# merges

def merge_insert(conn: sqlite3.Connection, at: float, keep_id: str, keep_before: str,
                 absorbed: str) -> int:
    """Record a merge (JSON text of the kept item before it, and of the absorbed items)."""
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO merges (at, keep_id, keep_before, absorbed) VALUES (?, ?, ?, ?)",
            (at, keep_id, keep_before, absorbed))
    return int(cur.lastrowid or 0)


def merge_get(conn: sqlite3.Connection, merge_id: int) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM merges WHERE id = ?", (merge_id,)).fetchone()


def merges_open(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    """Merges not yet undone, newest first."""
    return conn.execute("SELECT * FROM merges WHERE undone IS NULL ORDER BY id DESC").fetchall()


def merge_set_before(conn: sqlite3.Connection, merge_id: int, keep_before: str) -> None:
    with transaction(conn):
        conn.execute("UPDATE merges SET keep_before = ? WHERE id = ?", (keep_before, merge_id))


def merge_set_undone(conn: sqlite3.Connection, merge_id: int, at: float) -> None:
    with transaction(conn):
        conn.execute("UPDATE merges SET undone = ? WHERE id = ?", (at, merge_id))


# proposals

@dataclass
class Proposal:
    """An edit of a learned folder held until the person accepts or rejects it."""
    id: str
    item_id: str
    repo_id: str
    checkout: str
    root: Optional[str]  # the checkout's root, as recorded
    folder: str
    version: int  # the item's version the edit was merged against
    description: str
    body: str
    files: Dict[str, str]
    hashes: Dict[str, str]  # the folder's listed files as read
    confirms: bool  # the "not yet confirmed" line was removed
    created: float = 0.0


def _json_map(raw: object) -> Dict[str, str]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _proposal(row: sqlite3.Row) -> Proposal:
    root = row["checkout_root"]
    return Proposal(
        id=row["id"], item_id=row["item_id"], repo_id=row["repo_id"],
        checkout=row["checkout"],
        root=os.fsdecode(root) if isinstance(root, bytes) else (
            root if isinstance(root, str) else None),
        folder=row["folder"], version=row["version"], description=row["description"],
        body=row["body"], files=_json_map(row["files"]), hashes=_json_map(row["hashes"]),
        confirms=bool(row["confirms"]), created=row["created"])


def proposal_put(conn: sqlite3.Connection, p: Proposal) -> None:
    """Store the proposal in place of any other for the same item and checkout."""
    with transaction(conn):
        conn.execute("DELETE FROM proposals WHERE id = ? OR "
                     "(item_id = ? AND repo_id = ? AND checkout = ?)",
                     (p.id, p.item_id, p.repo_id, p.checkout))
        conn.execute(
            "INSERT INTO proposals (id, item_id, repo_id, checkout, checkout_root, folder, "
            "version, description, body, files, hashes, confirms, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (p.id, p.item_id, p.repo_id, p.checkout,
             None if p.root is None else os.fsencode(p.root), p.folder, p.version,
             p.description, p.body, json.dumps(p.files, sort_keys=True),
             json.dumps(p.hashes, sort_keys=True), int(p.confirms), p.created))


def proposal_get(conn: sqlite3.Connection, proposal_id: str) -> Optional[Proposal]:
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return None if row is None else _proposal(row)


def proposals(conn: sqlite3.Connection, repo_id: Optional[str] = None,
              checkout: Optional[str] = None) -> List[Proposal]:
    """The proposals, of one repository and checkout when given, newest first."""
    if repo_id is None:
        rows = conn.execute("SELECT * FROM proposals ORDER BY created DESC, rowid DESC")
    else:
        rows = conn.execute("SELECT * FROM proposals WHERE repo_id = ? AND checkout = ? "
                            "ORDER BY created DESC, rowid DESC", (repo_id, checkout))
    return [_proposal(r) for r in rows]


def proposal_drop(conn: sqlite3.Connection, proposal_id: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM proposals WHERE id = ?", (proposal_id,))
