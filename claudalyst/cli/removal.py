"""What `purge` removes: the store, learned folders and the files left beside a store root, and
the checks that each is Claudalyst's before it goes."""

import errno
import json
import os
import secrets
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Sequence, Set, Tuple

from .. import db, lifetime, review, sync
from ..fsutil import atomic_write_text
from ..identity import Repo
from ..materialized import Rows, checkouts, has_rows
from ..paths import MARKER_TEXT, StorePaths
from ..rules import tilde
from ..safedir import Dir
from .common import BUSY_TIMEOUT_S, _Context


def _is_store(paths: StorePaths) -> bool:
    """True when the root is a store: the marker file is there, and `state.db` is either absent
    (a store that only `init` or `config set` has touched) or opens with the expected schema
    version. A root whose marker is gone is a store only while its `state.db` records a purge
    that started (`sync.PURGE_STARTED`): a purge removes the marker before the database, so
    one that stopped in between is still finished by a retry. Nothing is created or written.
    A newer schema raises `db.SchemaTooNew`."""
    try:
        try:
            marked = stat.S_ISREG(os.lstat(str(paths.marker)).st_mode)
        except FileNotFoundError:
            marked = False
        else:
            if not marked:
                return False
            with open(str(paths.marker), encoding="utf-8") as handle:
                if handle.read(len(MARKER_TEXT) + 1) != MARKER_TEXT:
                    return False
        try:
            mode = os.lstat(str(paths.db)).st_mode
        except FileNotFoundError:
            return marked
        if not stat.S_ISREG(mode):
            return False
        conn = sqlite3.connect(paths.db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if not marked and conn.execute("SELECT 1 FROM meta WHERE key = ?",
                                           (sync.PURGE_STARTED,)).fetchone() is None:
                return False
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
    `foreign-id`): it is added to `purge-kept`, with its identity and that of its skills
    folder, in the transaction that drops its row (`sync.record_purge_kept`; the record is
    built where the row is dropped), so a purge stopped at any point still names it once it
    finishes (an ordinary run that drops the row of a folder that stays records it too). A
    missing checkout, and a recorded folder that is not known to be the one written (its
    identity is another: a moved checkout whose path another repository holds now), keep
    their rows and are not touched, so the checkout is named as skipped. Not finished when the
    lock was busy or a removal failed or met a link: the rows are then still the record of
    which folders are ours."""
    report = sync.remove_all_learned(
        conn, ctx.paths, _checkout_repo(conn, repo_id, root), ctx.home,
        ctx.home / ".claude" / "skills", lambda kept: sync.record_purge_kept(conn, kept))
    return not report.busy and not any(
        c.kind in (sync.UNSAFE_PATH, sync.IO_ERROR) for c in report.conflicts)


def _still_kept(conn: sqlite3.Connection, also: Sequence[sync.KeptFolder] = ()
                ) -> Tuple[List[sync.KeptFolder], List[Path]]:
    """The recorded kept folders a finished purge names, with `also` (those a purge that
    stopped after its database went left beside the store, `_left_beside`), and the
    checkouts it names as skipped because a kept folder is no longer found where it was
    kept (`_judge_kept`). A kept folder recorded by a row again is not named: its checkout's
    purge handles it."""
    recorded = set()  # type: Set[Path]
    for repo_id, root in checkouts(conn):
        skills = Path(root) / ".claude" / "skills"
        rows = Rows(conn, repo_id, root)
        recorded.update(skills / f for state in rows.by_state.values() for f in state)
    records = sync.purge_kept(conn)
    seen = {k.folder for k in records}
    return _judge_kept([k for k in records + [k for k in also if k.folder not in seen]
                        if k.folder not in recorded])


def _judge_kept(records: Sequence[sync.KeptFolder]
                ) -> Tuple[List[sync.KeptFolder], List[Path]]:
    """The kept folders to name, and the checkouts to name as skipped, of `records`.

    A kept folder is named while it is there and not empty (a record that outlived a refused
    purge can name a folder the user deleted since). One the user emptied since it was kept is
    removed here (`_removed_if_empty`), as a removal removes a recorded folder found empty. A
    record without an identity is named while a folder is there, and never removed.
    When the folder there is not the one kept (gone, or another identity), what decides is
    the skills folder that held it (`_skills_moved`): the same one means the user deleted or
    replaced the folder, which is not named; a missing or different one (the checkout moved,
    unmounted, or replaced by another repository or clone) names the checkout as skipped,
    since the user's files are wherever the checkout went. Nothing at such a path is touched.
    """
    named = []  # type: List[sync.KeptFolder]
    missing = []  # type: List[Path]
    for kept in records:
        try:
            st = os.lstat(str(kept.folder))  # type: Optional[os.stat_result]
        except FileNotFoundError:
            st = None
        except OSError:
            named.append(kept)  # it cannot be checked: named, never removed
            continue
        identity = kept.identity
        if st is not None and (identity is None or (st.st_dev, st.st_ino) == identity):
            if identity is None or not _removed_if_empty(kept.folder, identity):
                named.append(kept)
        elif _skills_moved(kept):
            checkout = kept.folder.parent.parent.parent  # <checkout>/.claude/skills/<name>
            if checkout not in missing:
                missing.append(checkout)
    return named, missing


def _skills_moved(kept: sync.KeptFolder) -> bool:
    """True when the skills folder that held a kept folder is not at its path now: it is
    missing, it cannot be checked, or it is another folder (its identity is not the recorded
    one). False for the same folder, and for a record without that identity (an older
    record), whose missing folder the user is taken to have deleted."""
    try:
        st = os.lstat(str(kept.folder.parent))
    except OSError:
        return True
    return kept.skills is not None and (st.st_dev, st.st_ino) != kept.skills


def _removed_if_empty(folder: Path, identity: Tuple[int, int]) -> bool:
    """Remove a recorded kept folder that is now empty; True when it went. Only the folder that
    was kept (its `identity`, `st_dev` and `st_ino`), reached without a link (its real path is
    the recorded one), is removed: anything else, and a folder that is not empty, stays. The
    removal is relative to the open parent folder (`safedir.Dir`), as every other write into a
    checkout is."""
    parent = str(folder.parent)
    try:
        if os.path.realpath(parent) != parent:
            return False
        with Dir.root(parent) as skills:
            st = skills.stat(folder.name)
            if st is None or not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != identity:
                return False
            skills.rmdir(folder.name)
    except OSError:
        return False
    return True


def _skipped_missing(conn: sqlite3.Connection, repo_id: str, root: str) -> bool:
    """True when rows of the checkout are left after its purge finished. That purge drops every
    row it reaches, so the checkout or its skills folder was not there (moved, renamed, or
    unmounted: an unmounted mount point can leave an empty folder), or a learned folder there
    was not the one written (another repository holds the path now). Its learned folders are
    elsewhere or come back with it, and the user deletes them by hand."""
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


_RootId = Tuple[int, int, int, int]  # the root's entry (a link, maybe), then its real folder


class _Left(NamedTuple):
    """What a purge leaves for the user: the kept folders and the skipped checkouts it names.
    Read back from the record beside the store (`_left_beside`), it also carries the identity
    of the root that purge was removing (`_root_identity`) and the token it put in that root
    (`_set_token`), each None in a record without one."""
    kept: List[sync.KeptFolder]
    missing: List[Path]
    root: Optional[_RootId] = None
    token: Optional[str] = None


def _remove_store(paths: StorePaths, release: Callable[[], None],
                  database_gone: Callable[[], None], left: _Left) -> bool:
    """Remove the store's own known entries; True when none is left.

    `release` gives up the locks the caller holds; it is called once every other folder and
    the configuration went. Then `left` is written beside the store (`_write_left`; nothing
    more is removed when that fails), and the purging mark, the marker, the database's
    sidecars and the database go, in that order, each only once the one before it went: until
    the database goes, it holds the notices `left` describes and the purge's start
    (`sync.PURGE_STARTED`), by which a retry recognizes the store even without its marker
    (`_is_store`); from then on the record beside the store does, until the purge that
    finishes has named them. `database_gone` is called once the database is removed. The
    `locks` folder goes only then, so a purge that gives up while the database stays leaves
    it, with the account lock a worker keeps for what the store refused to record
    (`worker._keep_hold`). Then the root goes (`_remove_root`, which marks the store again
    when the `locks` folder could not go).
    """
    failed = False
    for folder in (paths.skills, paths.archive, paths.logs, paths.worker_cwd,
                   paths.jobs_pending.parent):
        failed = not _remove_folder(folder) or failed
    try:
        _unlink(paths.config)
    except OSError:
        failed = True
    if failed:
        return False
    release()
    if _store_entries_left(paths, but=paths.locks) or not _write_left(paths, left):
        return False
    # The database last, its sidecars just before it (the caller closed it, checkpointed): any
    # of these that cannot go keeps the database, with the notices a retry prints.
    for last in [paths.purging, paths.marker] + [
            Path(str(paths.db) + s) for s in ("-journal", "-wal", "-shm", "")]:
        try:
            _unlink(last)
        except OSError:
            return False  # the database stays, so a retry still finds a store and its notices
    database_gone()
    _remove_folder(paths.locks)
    return _remove_root(paths, left)


def _remove_root(paths: StorePaths, left: _Left) -> bool:
    """Remove the store root, which goes only when nothing is in it (a linked store: the real
    folder first, then the link); True when it is gone, or when only entries that are not the
    store's keep it. When the store's own entries came back meanwhile (a writer that does not
    hold the store lock), it is marked as a store again, with `left` recorded, so a later
    purge finishes and still names them (False). A root that cannot be removed for another
    reason, with none of the store's entries in it, is True as well: the purge that finished
    names it (`_say_root_left`), since a retry cannot remove it either."""
    root = paths.root
    try:
        if root.is_symlink():
            try:
                root.resolve().rmdir()
            except FileNotFoundError:
                pass  # gone already: a purge stopped between the two
            root.unlink()
        else:
            root.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        if _store_entries_left(paths):
            _mark_store_again(paths, left)
            return False
    return True


_LEFT_NAME = "purge-left.json"  # beside the store, in the store-lifetime lock's folder
# An extended attribute of the root's folder (the one a link reaches), set just before the
# record beside it is written: a random token, also in that record, by which a retry knows the
# root is the one that purge was removing (`_root_is_recorded`). It goes with the folder when
# the folder is moved, and a folder made at the root's path since, even one given the old
# root's (`st_dev`, `st_ino`), does not have it. Unlike a file, it leaves the emptied root
# empty, so an operation that makes the store again there still marks it (`ensure_dirs`).
_TOKEN_ATTR = "user.claudalyst.purge"
_NO_ATTR = frozenset(e for e in (getattr(errno, "ENODATA", None), getattr(errno, "ENOATTR", None),
                                 errno.ENOTSUP, errno.EOPNOTSUPP) if e is not None)


def _set_token(root: Path) -> Optional[str]:
    """Give the root's folder a new token (`_TOKEN_ATTR`); None when its file system, or this
    platform, has no such attributes, or setting it failed: a retry then cannot identify the
    root and leaves it (`_root_is_recorded`)."""
    token = secrets.token_hex(16)
    try:
        os.setxattr(str(root), _TOKEN_ATTR, token.encode("ascii"))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    return token


def _token_of(root: Path) -> Optional[str]:
    """The token of the root's folder (`_TOKEN_ATTR`), or None when it has none. Raises
    OSError when it cannot be read."""
    try:
        value = os.getxattr(str(root), _TOKEN_ATTR)  # type: ignore[attr-defined]
    except AttributeError:
        return None
    except OSError as exc:
        if exc.errno in _NO_ATTR:
            return None
        raise
    try:
        return value.decode("ascii")
    except UnicodeDecodeError:
        return None


def _left_path(paths: StorePaths) -> Path:
    return lifetime.lock_dir(paths) / _LEFT_NAME


def _root_identity(root: Path) -> _RootId:
    """The identity (`st_dev`, `st_ino`) of the entry at the root's path, then that of the
    folder it is (the folder a link reaches; the same entry otherwise). Raises OSError."""
    entry, real = os.lstat(str(root)), os.stat(str(root))
    return (entry.st_dev, entry.st_ino, real.st_dev, real.st_ino)


def _write_left(paths: StorePaths, left: _Left) -> bool:
    """Record what a purge leaves (`left`) beside the store, outside its root, replacing an
    earlier record, with the identity of the root (`_root_identity`) and a new token, given to
    the root first (`_set_token`), by which a retry knows the root at that path is still the
    one this purge was removing; False when that failed."""
    token = _set_token(paths.root)
    try:
        record = {"kept": [sync.kept_value(k) for k in left.kept],
                  "missing": [str(r) for r in left.missing],
                  "root": list(_root_identity(paths.root)), "token": token}
        atomic_write_text(_left_path(paths), json.dumps(record))
    except (OSError, ValueError):
        return False
    return True


def _left_beside(paths: StorePaths) -> Optional[_Left]:
    """What a purge recorded beside the store before it removed the store's database
    (`_write_left`): a purge that stopped after that point left it, and the purge that
    finishes names it and then removes it. None when no record is there. One that is there but
    cannot be read, or is not of the form `_write_left` writes, refuses the purge as
    `purge-incomplete` and is kept: the notices it holds are never dropped unread."""
    path = _left_path(paths)
    try:
        with open(str(path), encoding="utf-8") as handle:
            record = json.load(handle)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        raise review.Refused("purge-incomplete")
    kept = record.get("kept") if isinstance(record, dict) else None
    missing = record.get("missing") if isinstance(record, dict) else None
    if not isinstance(kept, list) or not isinstance(missing, list):
        raise review.Refused("purge-incomplete")
    entries = [sync.kept_entry(e) for e in kept]
    folders = [k for k in entries if k is not None]
    if len(folders) != len(kept) or not all(isinstance(r, str) for r in missing):
        raise review.Refused("purge-incomplete")
    root = record.get("root")  # absent from an older record: its root is never identified
    if root is not None and not (isinstance(root, list) and len(root) == 4 and all(
            isinstance(n, int) and not isinstance(n, bool) for n in root)):
        raise review.Refused("purge-incomplete")
    token = record.get("token")  # likewise
    if token is not None and not isinstance(token, str):
        raise review.Refused("purge-incomplete")
    return _Left(folders, [Path(r) for r in missing],
                 None if root is None else (root[0], root[1], root[2], root[3]), token)


def _drop_left_beside(path: Path) -> None:
    """Remove the record beside the store (at `path`, `_left_path` taken while a linked
    store's link was still there) once the purge that finished named it. One that cannot be
    removed is named again by the next purge, which finds nothing else to do."""
    try:
        _unlink(path)
    except OSError:
        pass


def _store_entries_left(paths: StorePaths, but: Optional[Path] = None) -> bool:
    """True when one of the store's own folders or its configuration, other than `but`, is in
    the root."""
    return any(os.path.lexists(str(entry)) for entry in (
        paths.skills, paths.archive, paths.logs, paths.worker_cwd, paths.jobs_pending.parent,
        paths.locks, paths.config) if entry != but)


def _database_left(paths: StorePaths) -> bool:
    """True when the store's database, or one of its sidecars, is in the root, or one of them
    cannot be checked."""
    for name in ("", "-journal", "-wal", "-shm"):
        try:
            os.lstat(str(paths.db) + name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        return True
    return False


_PURGE_SKIPPED = "purge-skipped"  # `meta`: checkouts a purge named as skipped, for its retry


def _mark_store_again(paths: StorePaths, left: _Left) -> None:
    """Write the marker and a database recording the purge's start and what it leaves (`left`),
    which `_is_store` recognizes and a retry names again."""
    try:
        try:
            with open(str(paths.marker), "x", encoding="utf-8") as handle:
                handle.write(MARKER_TEXT)
        except FileExistsError:
            pass
        with closing(db.connect(paths.db, BUSY_TIMEOUT_S)) as conn:
            db.migrate(conn)
            with db.transaction(conn):
                db.meta_set(conn, sync.PURGE_STARTED, "1")
                for kept in left.kept:
                    sync.record_purge_kept(conn, kept)
                db.meta_set(conn, _PURGE_SKIPPED, json.dumps([str(r) for r in left.missing]))
    except (OSError, sqlite3.Error):
        pass


def _skipped_before(conn: sqlite3.Connection) -> List[Path]:
    """The checkouts an earlier purge named as skipped and recorded (`_mark_store_again`)."""
    try:
        listed = json.loads(db.meta_get(conn, _PURGE_SKIPPED) or "[]")
    except ValueError:
        return []
    return [Path(r) for r in listed if isinstance(r, str)] if isinstance(listed, list) else []
