"""What was written into each checkout's skill folders: the `materialized` table.

Rows are kept per checkout: a main checkout, each of its work trees and each clone of one
repository share the repository id but have folders of their own, so each has rows of its own.
A checkout is named by `checkout_id`, a short hash of the real path of its root (a work tree's
own top level); `checkout_root` keeps that path so purge can visit every checkout. The path is
stored as the filesystem's own bytes (`root_value`), so a name that is not valid UTF-8 is kept
exactly and read back as the same path (`root_from_value`).

One row per repository, checkout, folder and state:
- `done`: what was last written and is complete: the item id, version, and a map of relative
  file name to content hash. Edit and delete detection runs after `sync.settle` and reads only
  `done` rows (`done_rows`); a user's edit it imports is listed as read, so apply rewrites it.
  `dirs` lists the folders inside the skill folder that this code made, the only ones it may
  remove; a folder that was there before a file was written into it stays the user's. NULL
  (None) means the row does not record them (a row an older store wrote): then every folder
  a listed file lies in counts as made. `ident` is the skill folder's own identity (`st_dev`,
  `st_ino`, as `[dev, ino]`) when this code wrote or last verified it; NULL when not recorded.
  A row written without either (`dirs` or `ident` None) keeps what the folder's row already
  records (`Rows.put`): a writer that does not know them (an edit taking a folder over for a
  copy) never widens what counts as made, or forgets the folder's identity.
- `pending`: the intent committed before a skill's files are written, with the names of the
  scratch folders and temporary files the write will create (`scratch`, relative to the
  skills folder). It is promoted to `done` or discarded by the next run.
- `removing`: a removal that has started and has not finished.

Every change is its own transaction, so a failure or a crash leaves the rows describing
either the old state or the new one, never a mixture.
"""

import hashlib
import json
import os
import sqlite3
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from . import db
from .skillfile import SKILL_FILE, safe_relative_path

DONE = "done"
PENDING = "pending"
REMOVING = "removing"
STATES = (DONE, PENDING, REMOVING)


class Row(NamedTuple):
    item_id: str
    folder: str
    hash: str
    version: int
    files: Dict[str, str]
    state: str
    scratch: Tuple[str, ...] = ()
    dirs: Optional[Tuple[str, ...]] = None  # the folders made inside it; None: not recorded
    ident: Optional[Tuple[int, int]] = None  # the folder's (st_dev, st_ino); None: not recorded


def _files(raw: object) -> Dict[str, str]:
    try:
        listed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        listed = None
    if not isinstance(listed, dict):
        return {}
    return {k: v for k, v in listed.items()
            if isinstance(v, str) and (k == SKILL_FILE or safe_relative_path(k))}


def _scratch(raw: object) -> Tuple[str, ...]:
    try:
        listed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        listed = None
    if not isinstance(listed, list):
        return ()
    return tuple(x for x in listed if isinstance(x, str))


def _dirs(raw: object) -> Optional[Tuple[str, ...]]:
    try:
        listed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        listed = None
    if not isinstance(listed, list):
        return None
    return tuple(sorted(x for x in listed if isinstance(x, str) and safe_relative_path(x)))


def _ident(raw: object) -> Optional[Tuple[int, int]]:
    try:
        listed = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        listed = None
    if not isinstance(listed, list) or len(listed) != 2 or not all(
            isinstance(x, int) and not isinstance(x, bool) for x in listed):
        return None
    return listed[0], listed[1]


def _row(r: sqlite3.Row) -> Row:
    return Row(r["item_id"], r["folder"], r["hash"], r["version"], _files(r["files"]),
               r["state"], _scratch(r["scratch"]), _dirs(r["dirs"]), _ident(r["ident"]))


_COLUMNS = "item_id, folder, state, hash, version, files, scratch, dirs, ident"


def checkout_root(root: str) -> str:
    """The real path of a checkout's root."""
    return os.path.realpath(str(root))


def checkout_id(root: str) -> str:
    """The checkout's name in the rows: a short hash of the real path of its root."""
    return hashlib.sha256(checkout_root(root).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def root_value(root: str) -> bytes:
    """The stored form of a checkout root: the path's filesystem bytes."""
    return os.fsencode(root)


def root_from_value(value: object) -> Optional[str]:
    """The checkout root a stored value names; None for a value of another type."""
    if isinstance(value, bytes):
        return os.fsdecode(value)
    return value if isinstance(value, str) else None


def done_rows(conn: sqlite3.Connection, repo_id: str, root: str) -> Dict[str, Row]:
    """folder -> the `done` row of the repository's checkout at `root`."""
    return {r["folder"]: _row(r) for r in conn.execute(
        "SELECT %s FROM materialized WHERE repo_id = ? AND checkout = ? AND state = 'done'"
        % _COLUMNS, (repo_id, checkout_id(root)))}


def has_rows(conn: sqlite3.Connection, repo_id: str, root: str) -> bool:
    """True when a row of the repository, in any state, names the checkout that `checkouts`
    lists as `root` (by its stored root, so a root that now resolves elsewhere still counts)."""
    return any(root_from_value(r["checkout_root"]) == root for r in conn.execute(
        "SELECT DISTINCT checkout_root FROM materialized WHERE repo_id = ?", (repo_id,)))


def checkouts(conn: sqlite3.Connection) -> List[Tuple[str, str]]:
    """(repository id, checkout root) of every checkout that has rows."""
    found = set()  # type: set
    for r in conn.execute("SELECT DISTINCT repo_id, checkout_root FROM materialized"):
        root = root_from_value(r["checkout_root"])
        if root is not None:
            found.add((r["repo_id"], root))
    return sorted(found)


class Rows:
    """The rows of one checkout of a repository, changed one transaction at a time."""

    def __init__(self, conn: sqlite3.Connection, repo_id: str, root: str) -> None:
        self.conn = conn
        self.repo_id = repo_id
        self.root = checkout_root(root)
        self.checkout = checkout_id(root)
        self.by_state = {s: {} for s in STATES}  # type: Dict[str, Dict[str, Row]]
        for r in conn.execute("SELECT %s FROM materialized WHERE repo_id = ? AND checkout = ?"
                              % _COLUMNS, (repo_id, self.checkout)):
            if r["state"] in self.by_state:
                self.by_state[r["state"]][r["folder"]] = _row(r)

    def get(self, state: str, folder: str) -> Optional[Row]:
        return self.by_state[state].get(folder)

    def reread(self, state: str, folder: str) -> Optional[Row]:
        """The folder's row as stored now, which another process may have changed since these
        rows were read; the rows held here take it too."""
        r = self.conn.execute(
            "SELECT %s FROM materialized WHERE repo_id = ? AND checkout = ? AND folder = ? "
            "AND state = ?" % _COLUMNS, (self.repo_id, self.checkout, folder, state)).fetchone()
        if r is None:
            self.by_state[state].pop(folder, None)
            return None
        row = _row(r)
        self.by_state[state][folder] = row
        return row

    def _insert(self, row: Row) -> Row:
        """Store the row and return it as stored: one without `dirs` or `ident` takes them
        from the row it replaces."""
        if row.dirs is None or row.ident is None:
            r = self.conn.execute(
                "SELECT dirs, ident FROM materialized WHERE repo_id = ? AND checkout = ? "
                "AND folder = ? AND state = ?",
                (self.repo_id, self.checkout, row.folder, row.state)).fetchone()
            if r is not None:
                row = row._replace(dirs=_dirs(r["dirs"]) if row.dirs is None else row.dirs,
                                   ident=_ident(r["ident"]) if row.ident is None else row.ident)
        self.conn.execute(
            "INSERT OR REPLACE INTO materialized "
            "(repo_id, checkout, checkout_root, folder, state, item_id, hash, version, files, "
            "scratch, dirs, ident) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.repo_id, self.checkout, root_value(self.root), row.folder, row.state, row.item_id,
             row.hash, row.version, json.dumps(row.files, sort_keys=True),
             json.dumps(list(row.scratch)),
             None if row.dirs is None else json.dumps(sorted(row.dirs)),
             None if row.ident is None else json.dumps(list(row.ident))))
        return row

    def _delete(self, folder: str, states: Tuple[str, ...]) -> None:
        for state in states:
            self.conn.execute("DELETE FROM materialized WHERE repo_id = ? AND checkout = ? "
                              "AND folder = ? AND state = ?",
                              (self.repo_id, self.checkout, folder, state))
            self.by_state[state].pop(folder, None)

    def put(self, row: Row) -> None:
        with db.transaction(self.conn):
            row = self._insert(row)
        self.by_state[row.state][row.folder] = row

    def drop(self, folder: str, *states: str,
             also: Optional[Callable[[], None]] = None) -> None:
        """Drop the folder's rows (in `states`, or all); `also` runs in the same transaction,
        so what it records and the drop are stored together or not at all."""
        with db.transaction(self.conn):
            if also is not None:
                also()
            self._delete(folder, states or STATES)

    def finish(self, row: Row) -> None:
        """Make `row` the folder's `done` row and discard its `pending` one, together."""
        done = row._replace(state=DONE, scratch=())
        with db.transaction(self.conn):
            self._delete(row.folder, (PENDING, REMOVING))
            done = self._insert(done)
        self.by_state[DONE][row.folder] = done

    def start_removal(self, row: Row) -> Row:
        moving = row._replace(state=REMOVING, scratch=())
        with db.transaction(self.conn):
            self._delete(row.folder, (DONE, PENDING))
            moving = self._insert(moving)
        self.by_state[REMOVING][row.folder] = moving
        return moving
