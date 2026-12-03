"""`purge`: remove everything Claudalyst stored, under the store's exclusive hold."""

import os
import re
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from typing import List, Optional, Sequence, TextIO, Tuple

from .. import db, lifetime, review, sync
from ..config import RANGES
from ..locks import Lock
from ..materialized import checkouts
from ..paths import StorePaths
from .common import _Context, _Usage, _parse, _say
from .removal import (_Left, _database_left, _drop_left_beside, _is_store, _judge_kept,
                      _left_beside, _left_path, _purge_checkout, _remove_store, _shown_path,
                      _skipped_before, _skipped_missing, _still_kept, _store_entries_left,
                      _token_of, _unlink)


def _take_store_locks(ctx: _Context) -> Optional[List[Lock]]:
    """The upkeep lock and every worker slot lock, taken the way a worker takes its own (same
    stale rule), or None, with nothing held, when one of them is busy. A worker holds a slot
    for its whole life, so holding all of them means none is running."""
    from .. import upkeep_due, worker  # imported here: only a purge needs the lock names
    stale = max(worker.LOCK_STALE_S, 3.0 * ctx.cfg.model_timeout_s)
    ctx.paths.locks.mkdir(parents=True, exist_ok=True)
    names = {"slot-%d.lock" % i for i in range(max(ctx.cfg.max_workers, 2))}
    names.update(p.name for p in ctx.paths.locks.glob("slot-*.lock"))
    wanted = [Lock(ctx.paths.locks / n, stale) for n in sorted(names)]
    wanted.append(Lock(ctx.paths.locks / upkeep_due.LOCK_NAME, stale))
    held = []  # type: List[Lock]
    for lock in wanted:
        if not lock.acquire():
            for taken in held:
                taken.release()
            return None
        held.append(lock)
    return held


def _mark_purging(paths: StorePaths) -> None:
    """Mark the store as being purged; hooks and commands see it and leave the store alone."""
    with open(str(paths.purging), "w", encoding="utf-8") as handle:
        handle.write("purging\n")


def _purge(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, switches=("--yes",))
    if words:
        raise _Usage()
    if not options.get("--yes"):
        raise review.Refused("needs-yes")
    if not _is_store(ctx.paths) and _left_beside(ctx.paths) is None:
        raise review.Refused("not-a-store")
    # Held exclusively through the final step: no operation starts until the root is gone.
    hold = lifetime.acquire_exclusive(ctx.paths)
    if hold is None:
        raise review.Refused("store-busy")
    # Beside the folder a linked store's link reaches, found through the link before it goes.
    left_file = _left_path(ctx.paths)
    try:
        before = _left_beside(ctx.paths)
        identified = True
        if _is_store(ctx.paths):
            left = _purge_held(ctx, hold, stdout, before)
        elif before is not None:
            left, identified = _finish_purge(ctx, before, stdout)
        else:
            raise review.Refused("not-a-store")
        _say(stdout, "purged")
        _say_left(stdout, ctx, left)
        if identified:
            _say_root_left(stdout, ctx)
        else:
            _say_root_unidentified(stdout, ctx)
        _drop_left_beside(left_file)  # named now: nothing is left to finish
    finally:
        hold()
    return 0


def _finish_purge(ctx: _Context, before: _Left, stdout: TextIO) -> Tuple[_Left, bool]:
    """Finish a purge that stopped after the store's database went: only the root was left to
    remove (`_remove_left_root`; nothing that is not known to be the purge's own leftover is
    removed, and no marker or database is written there). What it left (`before`) is judged
    again as a finished purge judges its records (`_judge_kept`), and returned to be named,
    with False when the root at the store's path is not known to be the one that purge was
    removing (`_root_is_recorded`: moved, or deleted and made again, since, or a record without
    its identity): nothing at that path is touched, and the purge ends naming it, since no
    retry can identify it either. A root that cannot be checked refuses the purge, and so does
    a database in the root (`_database_left`: one a session or command made there since, in a
    root that was not empty, so `ensure_dirs` did not mark it), whichever root it is: a purge
    never ends while such a database stays, and the folder is named for the user to delete."""
    kept, went = _judge_kept(before.kept)
    left = _Left(kept, before.missing + [r for r in went if r not in before.missing])
    try:
        ours = _root_is_recorded(ctx.paths.root, before)  # type: Optional[bool]
    except OSError:
        ours = None
    database = ours is not None and _database_left(ctx.paths)
    if ours is None or database or (ours and not _remove_left_root(ctx.paths)):
        _say_left(stdout, ctx, left)
        if database:
            _say_root_unidentified(stdout, ctx)
        raise review.Refused("purge-incomplete")
    return left, ours


def _root_is_recorded(root: Path, before: _Left) -> bool:
    """True when the root at its path is the one a purge recorded (`before`): its identity
    (`_root_identity`) is the recorded one, and its folder has the recorded token
    (`_set_token`), which a folder made at that path since does not, even one given the old
    identity, as a file system that reuses a freed inode number gives it; True too when
    nothing is there. False for any other entry, for any entry when the record has no identity
    or no token, and for a link whose folder went (a purge stopped between the two: it is
    named, for the user to delete). Raises OSError when it cannot be checked."""
    recorded = before.root
    try:
        entry = os.lstat(str(root))
    except FileNotFoundError:
        return True  # nothing there to remove
    if recorded is None or before.token is None or (entry.st_dev, entry.st_ino) != recorded[:2]:
        return False
    if stat.S_ISLNK(entry.st_mode):
        try:
            real = os.stat(str(root))
        except FileNotFoundError:
            return False
        if (real.st_dev, real.st_ino) != recorded[2:]:
            return False
    elif recorded[:2] != recorded[2:]:
        return False
    return _token_of(root) == before.token


def _remove_left_root(paths: StorePaths) -> bool:
    """Remove the root a purge left once its database went, when the root is not a store
    (`_is_store`); True when it is gone, or when only entries that are not the store's keep it (as
    `_remove_root` judges a purge that did not stop). The record beside the store alone never makes
    a folder a store: the store's own folders are removed only when each of them holds nothing but
    empty folders (`_empty_tree`; removed with `os.rmdir`, which removes nothing else), and the root
    only when it is then empty (a linked store: the real folder first, then the link). The `locks`
    folder may also hold the files Claudalyst names its locks by (`_lock_files`), which go with it,
    as they would have in the stopped purge. Any other store entry (a folder that holds another file
    or a link, a link, the configuration) is in the way, and nothing is removed (False): it may be
    the user's, in a folder made at the root's path since."""
    entries = [str(e) for e in (paths.skills, paths.archive, paths.logs, paths.worker_cwd,
                                paths.jobs_pending.parent)]
    locks = str(paths.locks)
    try:
        if os.path.lexists(str(paths.config)):
            return False
        trees = [_empty_tree(e) for e in entries if os.path.lexists(e)]
        files = _lock_files(locks) if os.path.lexists(locks) else []
        if any(t is None for t in trees) or files is None:
            return False
        for name in files:
            os.unlink(os.path.join(locks, name))
        if os.path.lexists(locks):
            os.rmdir(locks)
        for tree in trees:
            for folder in tree or ():
                os.rmdir(folder)
    except OSError:
        return False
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
        return not _store_entries_left(paths)
    return True


# The name of a lock file Claudalyst keeps in `locks` (`worker.common`, `sync.lock_path`,
# `settings`, `upkeep_due`), matched whole; a worker slot only up to the ceiling of
# `max_workers`, as the worker names them. Any other name may be the user's, including one a
# lock leaves beside its file when it is stopped mid-way (`locks.Lock`).
_LOCK_FILE = re.compile(r"(?:account|repo)-[0-9a-f]{16}\.lock|config\.lock|upkeep\.lock|"
                        + "|".join(re.escape("slot-%d.lock" % i)
                                   for i in range(RANGES["max_workers"][1])))


def _lock_files(top: str) -> Optional[List[str]]:
    """The names in the `locks` folder at `top` when each is a regular file with a name
    Claudalyst gives its lock files (`_LOCK_FILE`), `top` itself not a link; None otherwise.
    An error listing it raises OSError."""
    if os.path.islink(top) or not os.path.isdir(top):
        return None
    names = os.listdir(top)
    for name in names:
        if not _LOCK_FILE.fullmatch(name) or not stat.S_ISREG(
                os.lstat(os.path.join(top, name)).st_mode):
            return None
    return names


def _empty_tree(top: str) -> Optional[List[str]]:
    """The folders of the tree at `top`, deepest first, when it holds folders only (no file, no
    link, `top` itself not a link); None otherwise. An error listing it raises OSError."""
    if os.path.islink(top) or not os.path.isdir(top):
        return None
    folders = []  # type: List[str]

    def fail(error: OSError) -> None:
        raise error

    for folder, subfolders, files in os.walk(top, topdown=False, onerror=fail):
        if files or any(os.path.islink(os.path.join(folder, d)) for d in subfolders):
            return None
        folders.append(folder)
    return folders


def _say_left(stdout: TextIO, ctx: _Context, left: _Left) -> None:
    """The lines naming what a purge left for the user to delete by hand."""
    for kept in left.kept:
        _say(stdout, "kept %s: it holds files changed or added since Claudalyst wrote it; "
                     "delete it by hand" % _shown_path(kept.folder, ctx.home))
    for root in left.missing:
        _say(stdout, "skipped %s: Claudalyst did not find the learned folders it wrote there "
                     "(the checkout was moved or unmounted, or another repository holds its "
                     "path now); delete them by hand where you find them"
             % _shown_path(root, ctx.home))


def _say_root_left(stdout: TextIO, ctx: _Context) -> None:
    """The line naming the store root when a finished purge emptied it but could not remove it
    (its parent folder, or the link's, does not allow it, or it is a mount point): no retry can
    remove it either, so the purge ends there and the user removes it by hand. A root still
    holding entries that are not the store's stays as the user's, unnamed. A root that cannot be
    listed is named without the claim that it is empty."""
    root = str(ctx.paths.root)
    try:
        if not os.path.lexists(root) or (os.path.isdir(root) and os.listdir(root)):
            return
    except OSError:
        # It is there and cannot be listed, so it is not known to be empty: a neutral line
        # that does not tell the user to delete what may hold their files.
        _say(stdout, "left %s: Claudalyst could not remove this folder or look inside it; "
                     "check it, and delete it by hand if nothing of yours is in it"
             % _shown_path(ctx.paths.root, ctx.home))
        return
    _say(stdout, "left %s: Claudalyst emptied the store folder but could not remove it; "
                 "delete it by hand" % _shown_path(ctx.paths.root, ctx.home))


def _say_root_unidentified(stdout: TextIO, ctx: _Context) -> None:
    """The line naming the folder at the store root's path when the purge that finished could
    not identify it as the store it was removing, and left it as it is."""
    _say(stdout, "left %s: Claudalyst could not identify this folder as the store it was "
                 "purging (it was moved or replaced, or the stopped purge had begun removing "
                 "it), so it did not touch it; delete the store folder by hand, here if this "
                 "is it, or wherever it went" % _shown_path(ctx.paths.root, ctx.home))


def _purge_held(ctx: _Context, hold: lifetime.ExclusiveHold, stdout: TextIO,
                before: Optional[_Left] = None) -> _Left:
    """The purge itself, under the exclusive store-lifetime hold, which it refreshes before
    each checkout; the learned folders kept for the user's files, with those an earlier purge
    that did not finish kept (`_still_kept`, and `before`, what one recorded beside the store
    before its database went), and the checkouts skipped because they were missing or
    replaced while learned folders were recorded there (`_skipped_missing`, and `_still_kept`
    for a kept folder no longer found where it was kept).
    A hold found lost at a refresh (another purge took it over) stops the purge there, and
    right before the store is removed, a shared holder that got in meanwhile (`hold.confirm`)
    stops it too: both refuse it as `store-busy`, with the store and its marker kept for a
    retry. A removal that fails after the database is gone prints the kept and skipped lines
    on `stdout` before refusing as `purge-incomplete`; the record beside the store, and the
    store marked again when its entries came back, keep them for the retry (`_remove_store`).
    """
    locks = _take_store_locks(ctx)
    if locks is None:
        raise review.Refused("store-busy")

    def release() -> None:
        for lock in locks:
            lock.release()

    try:
        _mark_purging(ctx.paths)
        complete = True
        with closing(ctx.connect(backup=False)) as conn:
            # Until the store is gone, an ordinary run that drops the row of a folder that stays
            # records it (`sync._purge_recorder`), so a retry still names it.
            db.meta_set(conn, sync.PURGE_STARTED, "1")
            missing = _skipped_before(conn)
            if before is not None:
                missing.extend(r for r in before.missing if r not in missing)
            for repo_id, root in checkouts(conn):  # a main checkout, its work trees, clones
                if not hold.refresh():
                    raise review.Refused("store-busy")
                done = _purge_checkout(ctx, conn, repo_id, root)
                complete = done and complete
                if done and Path(root) not in missing and _skipped_missing(conn, repo_id, root):
                    missing.append(Path(root))
            kept, went = _still_kept(conn, before.kept if before is not None else ())
            missing.extend(r for r in went if r not in missing)
            # Everything into the database file, so its sidecars can go first.
            complete = _checkpointed(conn) and complete
        left = _Left(kept, missing)
        if not hold.confirm():
            raise review.Refused("store-busy")
        gone = []  # type: List[bool]
        if not complete or not _remove_store(ctx.paths, release, lambda: gone.append(True),
                                             left):
            if gone:  # the database went: named here too, in case the store was not marked
                _say_left(stdout, ctx, left)
            raise review.Refused("purge-incomplete")
        return left
    finally:
        release()
        try:
            _unlink(ctx.paths.purging)  # a purge that did not finish blocks nobody
        except OSError:
            pass


def _checkpointed(conn: sqlite3.Connection) -> bool:
    """Copy the write-ahead log into the database file; False when that did not finish."""
    try:
        busy, log, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        return False
    return not busy and log == done
