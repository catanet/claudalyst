"""Materialize learned skills into a repository and hide them from git.

Skills are written to `<root>/.claude/skills/<prefix><name>/` with their Claudalyst id in the
frontmatter, and the repository's local exclude file hides them (unless the `git_exclude`
setting is `off`: then the git folder is never touched, and the person adds the line
themselves). The repository is untrusted:
a clone controls its own `.claude/` folder and `.git/` contents. Link-safe access lives in
`safedir`; the record of what was written lives in `materialized`.

Ownership
- A folder is Claudalyst's only when the `materialized` table holds a row for it in this
  checkout (rows are kept per checkout: work trees and clones of one repository each have
  their own) and the id in the folder's SKILL.md equals the row's item id. Only files listed in the row are deleted,
  and only while their content still matches the recorded hash; nothing is deleted
  recursively. Anything else is reported as a conflict and left alone.
- Inside a learned folder, only a folder this code made is ever removed (`_made`, the row's
  `dirs`). A folder that was there before a file was written into it stays the user's: when
  it is in the way of a wanted file, the skill is reported `foreign-file`.
- A row records its folder's identity (`ident`: `st_dev`, `st_ino`) when this code writes or
  updates the folder. Where the SKILL.md no longer carries the row's id, only that identity
  ties the folder to the row: a folder at the path with another identity is not the one
  written (a moved checkout whose path another holds now). It is left alone and never
  recorded as kept; while a purge is under way its rows stay, so that purge names the
  checkout as skipped (`_remove_folder`).
- Only true absence or a content mismatch means "not ours". Any other read error is an
  `io-error` for that folder and leaves its rows unchanged; the next run retries.

Order of work, always under one hold of the repository lock
1. settle: remove the scratch folders and temporary files that `pending` rows name (only
   content the row recorded; anything else stays and is reported `foreign-file`), settle
   `pending` rows into `done` rows, and finish `removing` rows. Each folder is settled on its
   own, so one that cannot be opened does not stop the others. `settle` is public.
2. detect: edit and delete detection (`edits.detect`), after settle, reading only `done` rows,
   before anything is written: a user's edit is imported as a confirmed version, folders the
   user deleted are tombstoned for the repository, and a wipe (every recorded folder gone) is
   written again. When the repository is not learned from (`learning` false: paused or
   excluded), nothing is imported or tombstoned: a recorded folder the user changed or
   deleted is left as it is for this run, a wipe is still written again. Then `sync_repo`'s
   optional `between` callback, given a `SettledState`.
3. apply: remove folders that are no longer desired (a recorded folder whatever its prefix),
   then write the desired skills. An existing folder without a row is never reused, even
   when empty.

Invariant after settle: every `done` row describes the disk (each listed file exists with
the listed hash), except files settle reported as `foreign-file` and folders it could not
settle (reported as `io-error`).

Write order for one skill: commit the `pending` row (intended file hashes and the scratch
names), write supporting files, remove stale files, write SKILL.md last, then replace the
`done` row and delete the `pending` one in one transaction. A failure or crash before SKILL.md
leaves the previous `done` row true.

Conflicts are `Conflict(folder, kind)`; `folder` is the folder's name relative to
`.claude/skills`, or one of the fixed names `.claude`, `.claude/skills` and `info/exclude`.
For a skill that cannot be materialized (an invalid name or file path) it is the folder name
the skill would have, which is only text and is never used as a path.
"""

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Set, Tuple

from . import db, items
from .config import Config, valid_prefix
from .edits import detect
from .identity import Repo
from .items import Item
from .locks import Lock
from .materialized import DONE, PENDING, REMOVING, Row, Rows, done_rows
from .paths import StorePaths
from .rules import applies_here
from .safedir import (MAX_READ, NOT_EMPTY, SKILL_FILE, Dir, Unsafe, digest_rel, prune_dirs,
                      remove_recorded, sha, split, unlink_if, walk, walk_create)
from .skillfile import MAX_PATH_SEGMENTS, parse_skill_md, render_skill_md, safe_relative_path

LOCK_STALE_S = 600.0

# Conflict kinds: a same-named folder without an id; a folder with an id this code did not
# record writing here; a file this code wrote that has since changed (or is not ours); a link or
# other unexpected path; a failed read, write or removal; a skill that cannot be materialized
# safely; a folder kept because the user's own files remain in it; a user's edit that failed
# the checks and was not imported (the folder is left as the user wrote it).
NO_ID = "no-id"
FOREIGN_ID = "foreign-id"
FOREIGN_FILE = "foreign-file"
UNSAFE_PATH = "unsafe-path"
IO_ERROR = "io-error"
INVALID_NAME = "invalid-name"
USER_FILES_KEPT = "user-files-kept"
EDIT_REJECTED = "edit-rejected"
KINDS = (NO_ID, FOREIGN_ID, FOREIGN_FILE, UNSAFE_PATH, IO_ERROR, INVALID_NAME, USER_FILES_KEPT,
         EDIT_REJECTED)

_NAME = re.compile(r"[a-z0-9-]{1,64}\Z")
_FOLDER_MAX = 64  # a skill's name is its folder name, at most 64 characters
_REPO_ID = re.compile(r"[0-9a-f]{16}\Z")
_SCRATCH_PART = re.compile(r"\.?[A-Za-z0-9_][A-Za-z0-9._-]*\Z")
_TEMP_NAME = re.compile(r"\.(.+)\.[0-9a-f]{32}\.tmp\Z")
_PERMISSION = (errno.EACCES, errno.EPERM, errno.EROFS)

class KeptFolder(NamedTuple):
    """A learned folder a purge left in place, at `folder` (`<checkout>/.claude/skills/<name>`,
    so its checkout is three levels up), with its identity (`st_dev`, `st_ino`) and that of
    the skills folder that held it (`skills`) when it was kept; None where not recorded."""
    folder: Path
    identity: Optional[Tuple[int, int]]
    skills: Optional[Tuple[int, int]] = None


# Called with a recorded folder left in place, in the transaction that drops its rows. The
# record is built where the rows are dropped, from the skills folder that code holds open, so
# no second lookup of that folder can fail and leave the drop unrecorded.
Keep = Callable[[KeptFolder], None]


@dataclass(frozen=True)
class Conflict:
    folder: str
    kind: str

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError("unknown conflict kind: %r" % (self.kind,))


@dataclass
class SyncReport:
    written: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    imported: List[str] = field(default_factory=list)
    tombstoned: List[str] = field(default_factory=list)
    conflicts: List[Conflict] = field(default_factory=list)
    wiped: bool = False
    fallback: bool = False
    busy: bool = False
    # A failure stopped the whole run (a full disk, say): what it reached is unknown.
    failed: bool = False
    # Ids of desired skills this run left without a folder of their own in the checkout (a
    # conflict, an invalid name, a failure): the session is given them as an index instead.
    undelivered: List[str] = field(default_factory=list)

    def kinds(self, folder: Optional[str] = None) -> List[str]:
        return [c.kind for c in self.conflicts if folder is None or c.folder == folder]

    def add(self, folder: str, kind: str) -> None:
        """Record a conflict, once per run."""
        conflict = Conflict(folder, kind)
        if conflict not in self.conflicts:
            self.conflicts.append(conflict)

    def not_delivered(self, item_id: str) -> None:
        if item_id not in self.undelivered:
            self.undelivered.append(item_id)


@dataclass(frozen=True)
class SettledState:
    """What `sync_repo`'s `between` callback is given, after settle and edit and delete
    detection and before apply, under the same hold of the repository lock.

    `skills` is the open skills folder, valid only during the call, or None when the
    repository has none (so no `done` row's folder exists). `done` maps folder to `done` row,
    read after detection; each describes the disk except the files settle reported as
    `foreign-file` and the user's edits that were not imported. `blocked` names the folders
    that could not be settled, or that detection failed on or left undecided: their rows may
    be stale and are left alone this run.
    """
    conn: sqlite3.Connection
    repo: Repo
    skills: Optional[Dir]
    done: Dict[str, Row]
    blocked: FrozenSet[str]


class _Skip(Exception):
    """The skill is left as it is."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def exclude_line(prefix: str) -> str:
    return "/.claude/skills/%s*/" % prefix


def valid_name(name: object) -> bool:
    return isinstance(name, str) and bool(_NAME.match(name))


def _folder_id(folder: Dir) -> Optional[str]:
    """The Claudalyst id in the folder's SKILL.md, or None when there is no such id.

    A read error other than absence raises OSError.
    """
    data = folder.read(SKILL_FILE)
    if data is None or len(data) > MAX_READ:
        return None
    parsed = parse_skill_md(data.decode("utf-8", "replace"))
    return parsed.item_id if parsed is not None and parsed.item_id else None


# --- exclude entry -------------------------------------------------------------------------

def exclude_status(common_dir: Path, prefix: str) -> str:
    """"added", "present" or "refused" for the entry in <common_dir>/info/exclude."""
    if not valid_prefix(prefix):
        return "refused"
    line = exclude_line(prefix)
    try:
        with ExitStack() as stack:
            common = stack.enter_context(Dir.root(str(common_dir)))
            info = common.child("info")
            if info is None:
                common.mkdir("info")
                info = common.child("info")
                if info is None:
                    return "refused"
            stack.enter_context(info)
            existing = ""
            if info.stat("exclude") is not None:
                data = info.read("exclude")
                if data is None:
                    return "refused"
                existing = data.decode("utf-8", "replace")
                if any(row.rstrip("\r") == line for row in existing.split("\n")):
                    return "present"
            lead = "\n" if existing and not existing.endswith("\n") else ""
            info.append("exclude", (lead + line + "\n").encode("utf-8"))
    except (OSError, Unsafe):
        return "refused"
    return "added"


def ensure_exclude(common_dir: Path, prefix: str) -> bool:
    """Append the exclude line once to <common_dir>/info/exclude; True when it was added.

    Nothing else under the git folder is touched. A link at `info` or `info/exclude`, or a
    missing git folder, is refused (False, nothing written). `sync_repo` uses `exclude_status`,
    which also tells "present" from "refused".
    """
    return exclude_status(Path(common_dir), prefix) == "added"


# --- where skills go -----------------------------------------------------------------------

def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return a.resolve() == b.resolve()


def skills_dir_for(repo: Repo, home: Path, user_skills_dir: Path) -> Optional[Path]:
    """<root>/.claude/skills, or None when it is the home folder's or the user's own.

    None when the root is the home folder, or when the skills folder resolves to
    `user_skills_dir` or to the home folder's own skills folder.
    """
    try:
        root = Path(repo.root)
        skills = root / ".claude" / "skills"
        if _same(root, Path(home)):
            return None
        for user in (Path(user_skills_dir), Path(home) / ".claude" / "skills"):
            if _same(skills, user) or skills.resolve() == user.resolve():
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    return skills


# --- the sync ------------------------------------------------------------------------------

def lock_path(paths: StorePaths, repo_id: str) -> Path:
    """The repository lock's file; an id that is not 16 hex digits is hashed first."""
    if not _REPO_ID.match(repo_id):
        repo_id = hashlib.sha256(repo_id.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return paths.locks / ("repo-%s.lock" % repo_id)


_lock_path = lock_path  # the name `cli.purge` still calls


def _under_lock(paths: StorePaths, repo_id: str, report: SyncReport,
                work: Callable[[], None]) -> None:
    """Run `work` holding the repository lock; `busy` is set, and nothing run, when it is held."""
    paths.locks.mkdir(parents=True, exist_ok=True)
    lock = Lock(lock_path(paths, repo_id), LOCK_STALE_S)
    if not lock.acquire():
        report.busy = True
        return
    try:
        if not lock.held():
            report.busy = True
            return
        work()
    finally:
        lock.release()


def _desired(conn, repo: Repo, cfg: Config, env_tag: str, report: SyncReport
             ) -> Dict[str, Tuple[Item, str, Dict[str, bytes]]]:
    """folder name -> (item, SKILL.md text, extra files) for the skills that belong here.

    The frontmatter name is the folder name, so a folder name over 64 characters is refused.
    When two skills share a name the one with the lowest id wins and the other is reported.
    """
    out = {}  # type: Dict[str, Tuple[Item, str, Dict[str, bytes]]]
    scoped = sorted(items.in_scope(conn, repo.id, kind="skill"), key=lambda i: i.id)
    for item in scoped:
        if not applies_here(item, env_tag):
            continue
        folder = cfg.prefix + str(item.name)
        if not valid_name(item.name) or len(folder) > _FOLDER_MAX or folder in out:
            report.add(folder, INVALID_NAME)
            report.not_delivered(item.id)
            continue
        files = dict(item.files)
        rels = [str(r).casefold() for r in files]
        bad = [r for r in files if not safe_relative_path(r)]
        clash = len(set(rels)) != len(rels) or any(
            a != b and b.startswith(a + "/") for a in rels for b in rels)
        if bad or clash:
            report.add(folder, INVALID_NAME)
            report.not_delivered(item.id)
            continue
        text = render_skill_md(folder, item.description, item.body, item.id, item.version,
                               item.status == "unconfirmed")
        out[folder] = (item, text, {r: str(t).encode("utf-8") for r, t in files.items()})
    return out


def _open_skills(root: Dir, stack: ExitStack, create: bool) -> Optional[Dir]:
    """The repository's skills folder, opened link-safe; None when absent and not `create`."""
    current = root
    for part in (".claude", "skills"):
        try:
            nxt = current.child(part)
            if nxt is None:
                if not create:
                    return None
                current.mkdir(part)
                nxt = current.child(part)
                if nxt is None:
                    raise Unsafe("%s vanished" % part, part)
        except Unsafe as exc:
            raise Unsafe(str(exc), part if part == ".claude" else ".claude/skills")
        stack.enter_context(nxt)
        current = nxt
    return current


def _skills_folder(repo: Repo, stack: ExitStack, create: bool, report: SyncReport
                   ) -> Tuple[bool, Optional[Dir]]:
    """(usable, folder): the folder is None when absent; not usable when a link is in the way."""
    root = stack.enter_context(Dir.root(str(repo.root)))
    try:
        return True, _open_skills(root, stack, create)
    except Unsafe as exc:
        report.fallback = True
        report.add(exc.where, UNSAFE_PATH)
        return False, None


def _record_failure(report: SyncReport, folder: str, exc: BaseException) -> None:
    if isinstance(exc, OSError) and exc.errno in _PERMISSION:
        report.fallback = True
    report.add(folder, IO_ERROR)


def _temp_target(entry: str) -> Optional[str]:
    """The file a recorded temporary file was staging, relative to its skill folder."""
    parts = entry.split("/")
    match = _TEMP_NAME.match(parts[-1])
    return "/".join(parts[1:-1] + [match.group(1)]) if match and len(parts) > 1 else None


def _clean_scratch(skills: Dir, pending: Row, report: SyncReport) -> None:
    """Remove the scratch folders and temporary files a `pending` row names.

    A name is considered only because a row recorded it, never because of how it looks, and
    only content the row recorded is deleted: a temporary file whose content is the pending
    hash of the file it was staging, and in a staging folder the files whose names and hashes
    the row lists. Anything else stays and is reported `foreign-file`.
    """
    for entry in pending.scratch:
        parts = entry.split("/")
        if not all(_SCRATCH_PART.match(p) for p in parts):
            continue
        if len(parts) > 1:
            target = _temp_target(entry)
            expected = pending.files.get(target) if target is not None else None
            # An empty expected hash matches no file: an unrecognized one stays.
            if not unlink_if(skills, entry, expected or ""):
                report.add(parts[0], FOREIGN_FILE)
            continue
        st = skills.stat(entry)
        if st is None or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            staged = skills.child(entry)
        except Unsafe:
            continue
        if staged is None:
            continue
        with staged:
            remove_recorded(staged, pending.files)
        try:
            skills.rmdir(entry)
        except OSError as exc:
            if exc.errno not in NOT_EMPTY:
                raise
            report.add(entry, FOREIGN_FILE)


def _settle_pending(skills: Dir, rows: Rows, folder: str, pending: Row,
                    report: SyncReport) -> None:
    """Settle a `pending` row into the folder's `done` row, so that row describes the disk.

    The write finished when SKILL.md matches the pending hash, or when there is no `done` row
    (a new folder is renamed into place whole): the pending row is promoted. Otherwise the
    `done` row stays, with its SKILL.md hash. Either way each file is listed with whichever
    of the pending and the done hash the disk matches; a stale file this code removed, and a
    new file not yet written, are unlisted. A file that matches neither is reported
    `foreign-file` and keeps a hash it does not match (the pending one when promoted, else the
    done one, if any), so it reads as a user edit and is never deleted. The folders such a
    removed file lay in, where the pending write puts a file, are removed while empty and made
    by this code (`_made`): a run interrupted while clearing them (`_update`) left them, and
    unlisted they own nothing. A `done` row that stays also records the folders the
    interrupted write made. Either row records the folder's identity: it carries the id.
    """
    _clean_scratch(skills, pending, report)
    try:
        staged = skills.child(folder)
    except Unsafe:
        staged = None
    if staged is None:
        rows.drop(folder, PENDING)
        return
    done = rows.get(DONE, folder)
    old = done.files if done is not None else {}
    with staged:
        if _folder_id(staged) != pending.item_id or (
                done is not None and done.item_id != pending.item_id):
            rows.drop(folder, PENDING)
            return
        on_disk = {rel: digest_rel(staged, rel) for rel in set(pending.files) | set(old)}
        made = _made(pending) | (_made(done) if done is not None else set())
        prune_dirs(staged, [rel for rel in old if rel not in pending.files and on_disk[rel] is None
                            and any(rel.startswith(p + "/") for p in pending.files)], made)
        # Folders the interrupted write made, which a `done` row that stays must not forget.
        also_made = sorted(d for d in set(pending.dirs or ()) - _recorded_dirs(done)
                           if _is_folder(staged, d))
        ident = staged.identity()
    written = done is None or (
        SKILL_FILE in pending.files and on_disk[SKILL_FILE] == pending.files[SKILL_FILE])
    files = {}  # type: Dict[str, str]
    for rel in sorted(on_disk):
        disk, new_hash, old_hash = on_disk[rel], pending.files.get(rel), old.get(rel)
        if disk is not None and disk in (new_hash, old_hash):
            files[rel] = disk
        elif disk is None and (new_hash is None or (old_hash is None and not written)):
            continue  # removed as stale, or not written yet
        else:
            report.add(folder, FOREIGN_FILE)
            kept = new_hash if written else old_hash
            if kept is not None:
                files[rel] = kept
    if written:
        rows.finish(pending._replace(files=files, ident=ident))
    else:
        assert done is not None
        dirs = None if done.dirs is None else tuple(sorted(set(done.dirs) | set(also_made)))
        rows.finish(done._replace(files=files, dirs=dirs, ident=ident))


def _recorded_dirs(row: Optional[Row]) -> Set[str]:
    """The folders a row records as made (none when it records none, or for no row)."""
    return set(row.dirs) if row is not None and row.dirs is not None else set()


def _settle(skills: Dir, rows: Rows, report: SyncReport,
            kept: Optional[Keep] = None) -> Set[str]:
    """Settle `pending` and `removing` rows, each folder on its own (`kept` as in
    `_remove_folder`).

    Returns the folders that could not be settled; they are left alone for this run.
    """
    blocked = set()  # type: Set[str]
    for folder, pending in sorted(rows.by_state[PENDING].items()):
        try:
            _settle_pending(skills, rows, folder, pending, report)
        except (OSError, Unsafe) as exc:
            _record_failure(report, folder, exc)
            blocked.add(folder)
    for folder, removing in sorted(rows.by_state[REMOVING].items()):
        try:
            _remove_folder(skills, rows, folder, removing, report, kept)
        except OSError as exc:
            _record_failure(report, folder, exc)
            blocked.add(folder)
    return blocked


def _create(skills: Dir, folder: str, staging: str, wanted: Dict[str, bytes]) -> None:
    """Create the folder from the staging folder (already recorded in a `pending` row)."""
    skills.mkdir(staging)
    staged = skills.child(staging)
    if staged is None:
        raise Unsafe("%s vanished" % staging, staging)
    with staged:
        for rel in sorted(wanted, key=lambda r: (r == SKILL_FILE, r)):
            parts, leaf = split(rel)
            with ExitStack() as stack:
                walk_create(staged, parts, stack).write(leaf, wanted[rel])
    skills.rename(staging, skills, folder)


def _discard_staging(skills: Dir, staging: str, hashes: Dict[str, str]) -> bool:
    """Remove what a failed create wrote to its staging folder; True when the folder is gone."""
    try:
        staged = skills.child(staging)
        if staged is not None:
            with staged:
                remove_recorded(staged, hashes)
            skills.rmdir(staging)
    except (OSError, Unsafe):
        pass
    try:
        return skills.stat(staging) is None
    except OSError:
        return False


def _update(fdir: Dir, rows: Rows, owned: Row, new: Row, wanted: Dict[str, bytes],
            report: SyncReport) -> bool:
    """Bring an owned folder to the wanted content; True when anything was written.

    A file that no longer matches what was recorded (the user changed it) is never replaced
    or removed; it is reported as `foreign-file`. So is an existing file the row does not
    list, even when its content is what is wanted: only a `pending` row (settled before this
    runs) makes a file this code wrote its own.

    A dropped file that stands where a wanted file needs a folder is removed first, once the
    `pending` row is committed, and only while it still has its recorded content; a run
    interrupted after that removal finds the folder free (settle unlists the file). The same
    holds the other way: a folder standing where a wanted file goes is cleared first when it
    holds only dropped files with their recorded content (`_under_the_way`) and every folder in
    it, itself included, holds a file the row lists (`_owned_folders`); a run interrupted after
    that removal leaves the emptied folders to settle (`_settle_pending`). A folder holding
    anything else, or one this code did not make (`_made`: an empty one the user made, or one
    that was there before a file was written into it), is the user's and the skill is reported
    `foreign-file`. The new row records the folders the wanted files lie in that this code
    made or makes now; a stale file's folder is removed only when this code made it.
    """
    made = _made(owned)
    stale = sorted(set(owned.files) - set(wanted))
    in_the_way = _in_the_way(fdir, owned, stale, wanted)
    under = _under_the_way(fdir, owned, stale, wanted)
    clear = set()  # type: Set[str]
    todo = []  # type: List[str]
    for rel in wanted:
        parts, leaf = split(rel)
        if any("/".join(parts[:depth]) in in_the_way for depth in range(1, len(parts) + 1)):
            todo.append(rel)  # its folder is created once the file in the way is gone
            continue
        with ExitStack() as stack:
            parent = walk(fdir, parts, stack, False)
            st = None if parent is None else parent.stat(leaf)
            if parent is None or st is None:
                todo.append(rel)
                continue
            if stat.S_ISDIR(st.st_mode):
                present, folders = _tree(fdir, rel)
                ours = _owned_folders(owned, rel) & made
                if present - under or not ours.issuperset(folders + [rel]):
                    raise _Skip(FOREIGN_FILE)  # it holds what this code did not write
                clear |= ours
                todo.append(rel)  # written once the folder in the way is gone
                continue
            if not stat.S_ISREG(st.st_mode):
                raise Unsafe("%s is not a plain file" % rel, rel)
            if rel not in owned.files:
                raise _Skip(FOREIGN_FILE)
            current = parent.digest(leaf)
            if current == new.files[rel]:
                continue
            if current is not None and current == owned.files.get(rel):
                todo.append(rel)
                continue
            raise _Skip(FOREIGN_FILE)
    new = new._replace(dirs=tuple(sorted(d for d in _listed_folders(wanted)
                                         if d in made or not _is_folder(fdir, d))))
    if not todo and not stale:
        if owned != new:
            rows.put(new)
        return False
    temps = {}  # type: Dict[str, str]
    scratch = []  # type: List[str]
    for rel in sorted(todo):
        parts, leaf = split(rel)
        temps[rel] = ".%s.%s.tmp" % (leaf, uuid.uuid4().hex)
        scratch.append("/".join([new.folder] + parts + [temps[rel]]))
    rows.put(new._replace(state=PENDING, scratch=tuple(scratch)))
    for rel in sorted(in_the_way) + sorted(under):
        if not unlink_if(fdir, rel, owned.files[rel]):
            raise Unsafe("%s changed" % rel, rel)
    _remove_folders(fdir, clear)
    for rel in sorted(todo):
        if rel != SKILL_FILE:
            parts, leaf = split(rel)
            with ExitStack() as stack:
                walk_create(fdir, parts, stack).write(leaf, wanted[rel], temps[rel])
    kept = [rel for rel in stale if rel not in in_the_way and rel not in under
            and not unlink_if(fdir, rel, owned.files[rel])]
    prune_dirs(fdir, stale, made)
    if kept:
        report.add(new.folder, FOREIGN_FILE)
    if SKILL_FILE in todo:
        fdir.write(SKILL_FILE, wanted[SKILL_FILE], temps[SKILL_FILE])
    rows.finish(new)
    return True


def _in_the_way(fdir: Dir, owned: Row, stale: List[str], wanted: Dict[str, bytes]) -> Set[str]:
    """The dropped files at a name a wanted file needs as a folder, while they still have their
    recorded content; _Skip `foreign-file` when one was changed (it is the user's now)."""
    found = set()  # type: Set[str]
    for rel in stale:
        if not any(other.startswith(rel + "/") for other in wanted):
            continue
        current = digest_rel(fdir, rel)
        if current == owned.files[rel]:
            found.add(rel)
        elif current is not None:
            raise _Skip(FOREIGN_FILE)
    return found


def _under_the_way(fdir: Dir, owned: Row, stale: List[str], wanted: Dict[str, bytes]
                   ) -> Set[str]:
    """The dropped files inside a folder at a name a wanted file needs, when they still have
    their recorded content and the folder holds nothing else; _Skip `foreign-file` when one
    was changed or the folder holds a file the row does not list (it is the user's)."""
    found = set()  # type: Set[str]
    for rel in wanted:
        below = {other for other in stale if other.startswith(rel + "/")}
        if not below:
            continue
        present = _tree(fdir, rel)[0]
        if present - below or any(digest_rel(fdir, other) != owned.files[other]
                                  for other in below & present):
            raise _Skip(FOREIGN_FILE)
        found |= below
    return found


# Folder levels _tree descends below where it starts. A supporting file has at most
# MAX_PATH_SEGMENTS segments, so nothing this code writes lies deeper; the cap keeps the open
# folders (one per level) far below any descriptor limit however deep a user's chain goes.
_TREE_DEPTH = MAX_PATH_SEGMENTS


def _tree(fdir: Dir, rel: str) -> Tuple[Set[str], List[str]]:
    """(every entry that is not a folder, every folder) below fdir/rel, links never followed,
    as paths relative to fdir; nothing when rel is not a folder. A folder _TREE_DEPTH levels
    down is not entered and counts as an entry that is not a folder, so a caller sees something
    it did not write there (`foreign-file`) instead of running out of descriptors."""
    files = set()  # type: Set[str]
    folders = []  # type: List[str]
    parts, leaf = split(rel)
    with ExitStack() as stack:
        parent = walk(fdir, parts, stack, False)
        st = None if parent is None else parent.stat(leaf)
        if parent is None or st is None or not stat.S_ISDIR(st.st_mode):
            return files, folders
        top = parent.child(leaf)
        if top is None:
            return files, folders
        # Depth first, one open folder per level: a folder is closed once its entries are done,
        # so a wide tree never holds its siblings open (on an error the stack closes the rest).
        levels = [(stack.enter_context(top), rel, iter(sorted(top.listdir())))]
        while levels:
            folder, where, names = levels[-1]
            name = next(names, None)
            if name is None:
                levels.pop()
                folder.close()
                continue
            path = where + "/" + name
            found = folder.stat(name)
            if found is not None and stat.S_ISDIR(found.st_mode) and len(levels) < _TREE_DEPTH:
                inner = folder.child(name)
                if inner is not None:
                    folders.append(path)
                    levels.append((stack.enter_context(inner), path,
                                   iter(sorted(inner.listdir()))))
            else:
                files.add(path)
    return files, folders


def _listed_folders(files: Iterable[str]) -> Set[str]:
    """Every folder one of the files lies in, relative to the skill folder."""
    found = set()  # type: Set[str]
    for rel in files:
        parts, _ = split(rel)
        found.update("/".join(parts[:n]) for n in range(1, len(parts) + 1))
    return found


def _made(row: Row) -> Set[str]:
    """The folders inside the row's folder this code made, the only ones it may remove: the
    row's `dirs`, or, for a row that does not record them, every folder a listed file lies
    in."""
    return set(row.dirs) if row.dirs is not None else _listed_folders(row.files)


def _is_folder(fdir: Dir, rel: str) -> bool:
    """True when fdir/rel is a folder reached through folders only: anything else on the way
    (nothing, a file, a link) is False."""
    parts, leaf = split(rel)
    with ExitStack() as stack:
        current = fdir
        for part in parts:
            st = current.stat(part)
            if st is None or not stat.S_ISDIR(st.st_mode):
                return False
            inner = current.child(part)
            if inner is None:
                return False
            current = stack.enter_context(inner)
        st = current.stat(leaf)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _owned_folders(owned: Row, rel: str) -> Set[str]:
    """rel and the folders below it that hold a file the row lists (the caller keeps those it
    made, `_made`)."""
    depth = rel.count("/") + 1
    found = set()  # type: Set[str]
    for path in owned.files:
        if path.startswith(rel + "/"):
            parts, _ = split(path)
            found.update("/".join(parts[:n]) for n in range(depth, len(parts) + 1))
    return found


def _remove_folders(fdir: Dir, folders: Set[str]) -> None:
    """Remove the given folders below fdir, deepest first, once they hold nothing; OSError when
    one is not empty (something was put there meanwhile)."""
    for path in sorted(folders, key=lambda p: (-p.count("/"), p)):
        parts, leaf = split(path)
        with ExitStack() as stack:
            parent = walk(fdir, parts, stack, False)
            st = None if parent is None else parent.stat(leaf)
            if parent is not None and st is not None and stat.S_ISDIR(st.st_mode):
                parent.rmdir(leaf)


def _materialize(skills: Dir, rows: Rows, folder: str, item: Item, text: str,
                 files: Dict[str, bytes], report: SyncReport) -> bool:
    """Write one desired skill; True when anything was written. _Skip leaves it alone."""
    wanted = dict(files)
    wanted[SKILL_FILE] = text.encode("utf-8")
    hashes = {rel: sha(data) for rel, data in wanted.items()}
    # A new folder is made whole in a staging folder: every folder in it is this code's.
    new = Row(item.id, folder, hashes[SKILL_FILE], item.version, hashes, DONE, (),
              tuple(sorted(_listed_folders(hashes))))
    done = rows.get(DONE, folder)
    owned = done if done is not None and done.item_id == item.id else None
    fdir = None  # type: Optional[Dir]
    st = skills.stat(folder)
    if st is not None:
        if not stat.S_ISDIR(st.st_mode):
            raise _Skip(UNSAFE_PATH)
        try:
            fdir = skills.child(folder)
        except Unsafe:
            raise _Skip(UNSAFE_PATH)
    if fdir is not None:
        with fdir:
            found = _folder_id(fdir)
            if found is None and owned is not None and not fdir.listdir():
                pass  # this item's own recorded folder, emptied: written again
            elif found is None:
                raise _Skip(NO_ID)
            elif found != item.id or owned is None:
                raise _Skip(FOREIGN_ID)
            else:
                return _update(fdir, rows, owned, new._replace(ident=fdir.identity()), wanted,
                               report)
        skills.rmdir(folder)
    staging = "%s.%s.tmp" % (folder, uuid.uuid4().hex)
    rows.put(new._replace(state=PENDING, scratch=(staging,)))
    try:
        _create(skills, folder, staging, wanted)
    except BaseException:
        # The pending row names the staging folder and stays until that folder is gone, so
        # the next settle removes what this cleanup could not.
        if _discard_staging(skills, staging, hashes):
            try:
                rows.drop(folder, PENDING)
            except Exception:
                pass
        raise
    created = skills.stat(folder)
    rows.finish(new._replace(ident=None if created is None else _identity(created)))
    return True


def _identity(st: os.stat_result) -> Tuple[int, int]:
    return st.st_dev, st.st_ino


def _replaced(row: Row, st: os.stat_result) -> bool:
    """True when the folder `st` describes is positively not the one the row recorded (its
    identity is recorded, and is another)."""
    return row.ident is not None and row.ident != _identity(st)


def _remove_folder(skills: Dir, rows: Rows, name: str, row: Optional[Row],
                   report: SyncReport, kept: Optional[Keep] = None) -> bool:
    """Remove an undesired folder this code recorded writing; True when the folder is gone.

    Only the recorded files whose content still matches are deleted. The row becomes
    `removing` before anything is deleted and is dropped when the work is finished; a failure
    raises OSError and leaves the row for the next run. A folder carrying an id it is not
    recorded for is reported `foreign-id`, and a recorded folder that carries no id (its id
    line was removed) `no-id`; either is left alone (False). A recorded folder the user
    emptied completely is this code's own, as `_materialize` treats it, and is removed. A
    folder already gone is True. `kept` is called with a recorded folder left in place
    (`user-files-kept`, `no-id`, `foreign-id`) in the transaction that drops its row
    (`_drop_kept`).

    Where the SKILL.md does not carry the row's id, only the folder's identity ties it to the
    row. A folder whose identity is not the recorded one (`_replaced`: a moved checkout whose
    path another holds), and an emptied folder whose row records none (one an older store
    wrote, which a removal had not started on), is not known to be this code's: it is left
    alone (`no-id` or `foreign-id`) and nothing is recorded through `kept` (False). While a
    purge is under way (`kept` given) its rows stay, so the purge names its checkout as
    skipped; otherwise they are dropped.
    """
    st = skills.stat(name)
    if st is None:
        rows.drop(name)
        return True
    fdir = None  # type: Optional[Dir]
    try:
        if not stat.S_ISDIR(st.st_mode):
            raise Unsafe("%s is not a folder" % name, name)
        fdir = skills.child(name)
    except Unsafe:
        report.add(name, UNSAFE_PATH)
        rows.drop(name)
        return False
    if fdir is None:
        rows.drop(name)
        return True
    with fdir:
        found = _folder_id(fdir)
        emptied = found is None and row is not None and not fdir.listdir()
        if row is not None and found != row.item_id and (_replaced(row, st) or (
                emptied and row.ident is None and row.state != REMOVING)):
            report.add(name, NO_ID if found is None else FOREIGN_ID)
            if kept is None:
                rows.drop(name)
            return False
        if row is None or not (found == row.item_id or emptied
                               or (row.state == REMOVING and found is None)):
            if found is not None:
                report.add(name, FOREIGN_ID)
            elif row is not None:
                report.add(name, NO_ID)
            if row is not None:
                _drop_kept(skills, rows, name, kept, st)
            return False
        working = row if row.state == REMOVING else rows.start_removal(row)
        changed = remove_recorded(fdir, working.files, _made(working))
    try:
        skills.rmdir(name)
    except OSError as exc:
        if exc.errno not in NOT_EMPTY:
            raise
    gone = skills.stat(name) is None
    if changed:
        report.add(name, FOREIGN_FILE)
    if gone:
        report.removed.append(name)
        rows.drop(name)
    else:
        report.add(name, USER_FILES_KEPT)
        _drop_kept(skills, rows, name, kept, st)
    return gone


def _drop_kept(skills: Dir, rows: Rows, name: str, kept: Optional[Keep],
               st: Optional[os.stat_result], *states: str) -> None:
    """Drop the rows (in `states`, or all) of a recorded folder left in place in `skills`,
    whose `lstat` is `st` (None once it is gone), recording it through `kept` in the same
    transaction: a crash between the two never loses the folder's record. The record names
    the folder by the open skills folder's path and carries both identities; when the skills
    folder's own cannot be read, OSError is raised and no row is dropped."""
    if kept is None or st is None:
        rows.drop(name, *states)
        return
    record = KeptFolder(Path(skills.path) / name, _identity(st), skills.identity())
    rows.drop(name, *states, also=lambda: kept(record))


def _apply(skills: Dir, rows: Rows, cfg: Config,
           desired: Dict[str, Tuple[Item, str, Dict[str, bytes]]], blocked: Set[str],
           report: SyncReport, kept: Optional[Keep] = None) -> None:
    """Remove folders that are no longer desired, then write the desired skills.

    A folder whose removal did not finish is skipped for the rest of the run: nothing new is
    written into it and no row is dropped; the next run retries. A failure to list the skills
    folder propagates: the caller fails the whole run. `kept` is called, as in
    `_remove_folder`, for every recorded folder whose rows are dropped while it stays.
    """
    listed = skills.listdir()
    # A listed folder is considered only under the current prefix; a recorded one whatever
    # its prefix, so folders written under an earlier prefix are removed by their rows.
    names = {n for n in listed
             if n.startswith(cfg.prefix) and valid_name(n[len(cfg.prefix):])}
    for state in (DONE, REMOVING):
        names |= {n for n in rows.by_state[state] if valid_name(n)}
    for name in sorted(names):
        if name in blocked:
            continue
        wanted = desired.get(name)
        done = rows.get(DONE, name)
        removing = rows.get(REMOVING, name)
        if wanted is not None and removing is None and (
                done is None or done.item_id == wanted[0].id):
            continue
        try:
            gone = _remove_folder(skills, rows, name, removing or done, report, kept)
        except OSError as exc:
            _record_failure(report, name, exc)
            blocked.add(name)
            continue
        if not gone and wanted is not None:
            blocked.add(name)

    for folder, (item, text, files) in desired.items():
        if folder in blocked:
            continue
        try:
            if _materialize(skills, rows, folder, item, text, files, report):
                report.written.append(folder)
        except _Skip as skip:
            report.add(folder, skip.kind)
            if skip.kind in (NO_ID, FOREIGN_ID):
                # The folder no longer carries this item. A row naming another item was
                # removed above, or the folder was blocked, so the rows left are this item's.
                # One that is not the folder written is never recorded as kept, and its rows
                # stay while a purge is under way, as `_remove_folder` does.
                try:
                    done = rows.get(DONE, folder)
                    st = skills.stat(folder) if done is not None else None
                    if done is None or st is None or not _replaced(done, st):
                        _drop_kept(skills, rows, folder, kept, st, DONE, PENDING)
                    elif kept is None:
                        rows.drop(folder, DONE, PENDING)
                except OSError as exc:
                    _record_failure(report, folder, exc)
        except Unsafe:
            report.add(folder, UNSAFE_PATH)
        except OSError as exc:
            _record_failure(report, folder, exc)
    for folder, (item, _, _) in sorted(desired.items()):
        done = rows.get(DONE, folder)
        if done is None or done.item_id != item.id:
            report.not_delivered(item.id)


def _exclude_ok(repo: Repo, cfg: Config, report: SyncReport) -> bool:
    """False, with `fallback` set, when the exclude entry cannot be ensured. With the
    `git_exclude` setting `off` the git folder is never touched, and this is always True."""
    if cfg.git_exclude == "off":
        return True
    if repo.common_dir and exclude_status(Path(repo.common_dir), cfg.prefix) == "refused":
        report.fallback = True
        report.add("info/exclude", UNSAFE_PATH)
        return False
    return True


def _detect(conn, paths: StorePaths, repo: Repo, skills: Optional[Dir],
            desired: Dict[str, Tuple[Item, str, Dict[str, bytes]]], blocked: Set[str],
            home: Path, report: SyncReport, cfg: Config) -> None:
    """Edit and delete detection (`edits.detect`, with the sync's own configuration), folded
    into the report.

    A folder detection failed on, or could not decide, joins `blocked` and is left alone by
    apply this run.
    """
    settled_foreign = {c.folder for c in report.conflicts if c.kind == FOREIGN_FILE}
    found = detect(conn, paths, repo.id, repo.root, skills,
                   {f: d[0] for f, d in desired.items()}, frozenset(blocked), settled_foreign,
                   home, cfg)
    report.imported.extend(found.imported)
    report.tombstoned.extend(found.tombstoned)
    report.wiped = report.wiped or found.wiped
    for folder in found.rejected:
        report.add(folder, EDIT_REJECTED)
    for folder, exc in found.failed:
        _record_failure(report, folder, exc)
        blocked.add(folder)
    blocked.update(found.deferred)


def _hold_changes(skills: Optional[Dir], rows: Rows, blocked: Set[str]) -> None:
    """For a repository that is not learned from: block every recorded folder the user
    changed (a listed file differs or is gone) or deleted, so apply leaves it as it is.

    Nothing is imported or tombstoned. When every recorded folder is gone and nothing is
    undecided, it is a wipe and apply writes everything again, as detection would."""
    if skills is None:
        return
    missing = []  # type: List[str]
    held = False
    for folder, row in sorted(rows.by_state[DONE].items()):
        if folder in blocked or not valid_name(folder):
            continue
        try:
            st = skills.stat(folder)
            if st is None:
                missing.append(folder)
                continue
            held = True
            if not stat.S_ISDIR(st.st_mode):
                continue  # apply reports it
            fdir = skills.child(folder)
            if fdir is None:
                missing.append(folder)
                continue
            with fdir:
                if any(digest_rel(fdir, rel) != hashed for rel, hashed in row.files.items()):
                    blocked.add(folder)
        except (OSError, Unsafe):
            blocked.add(folder)
    if held or blocked:
        blocked.update(missing)


def _sync_locked(conn, paths: StorePaths, repo: Repo, cfg: Config, home: Path,
                 user_skills_dir: Path, env_tag: str,
                 between: Optional[Callable[[SettledState], None]],
                 report: SyncReport, learning: bool = True) -> None:
    if not valid_prefix(cfg.prefix):
        report.fallback = True
        report.add(cfg.prefix, INVALID_NAME)
        return
    if skills_dir_for(repo, home, user_skills_dir) is None:
        report.fallback = True
        return

    desired = _desired(conn, repo, cfg, env_tag, report)
    if desired and not _exclude_ok(repo, cfg, report):
        return

    rows = Rows(conn, repo.id, repo.root)
    try:
        with ExitStack() as stack:
            usable, skills = _skills_folder(repo, stack, bool(desired), report)
            if not usable:
                return
            # While a purge that started has not finished, every row dropped for a folder that
            # stays records it, so the purge that finishes still names it.
            kept = _purge_recorder(conn)
            blocked = _settle(skills, rows, report, kept) if skills is not None else set()
            if learning:
                _detect(conn, paths, repo, skills, desired, blocked, home, report, cfg)
            else:
                _hold_changes(skills, rows, blocked)
            if between is not None:
                try:
                    between(SettledState(conn, repo, skills,
                                         done_rows(conn, repo.id, repo.root),
                                         frozenset(blocked)))
                finally:
                    left_open = conn.in_transaction
                    if left_open:
                        conn.rollback()
                if left_open:
                    raise RuntimeError("between left a transaction open; it was rolled back")
            # Detection and the callback may change items and rows: apply works from what
            # they left. Detection never adds a desired skill; the callback may.
            rows = Rows(conn, repo.id, repo.root)
            desired = _desired(conn, repo, cfg, env_tag, report)
            if between is not None and desired and not _exclude_ok(repo, cfg, report):
                return
            if skills is not None:
                _apply(skills, rows, cfg, desired, blocked, report, kept)
    except OSError as exc:
        # A failure that stops the whole run changes no row: every previous row stands.
        report.failed = True
        _record_failure(report, ".claude/skills", exc)


def settle(conn, repo: Repo, cfg: Config, home: Path, user_skills_dir: Path) -> SyncReport:
    """Settle the repository's `pending` and `removing` rows, without writing any skill.

    The caller holds the repository lock (`sync_repo` does, and runs this step first).
    Creates nothing; a repository without a skills folder has nothing to settle.

    Invariant afterwards: every `done` row describes the disk (each listed file exists with
    the listed hash), except files reported as `foreign-file` and folders reported as
    `io-error`, which could not be settled and are retried next run.
    """
    report = SyncReport()
    if not valid_prefix(cfg.prefix) or skills_dir_for(repo, home, user_skills_dir) is None:
        return report
    try:
        with ExitStack() as stack:
            _, skills = _skills_folder(repo, stack, False, report)
            if skills is not None:
                _settle(skills, Rows(conn, repo.id, repo.root), report, _purge_recorder(conn))
    except OSError as exc:
        _record_failure(report, ".claude/skills", exc)
    return report


def sync_repo(conn, paths: StorePaths, repo: Repo, cfg: Config, home: Path,
              user_skills_dir: Path, env_tag: str,
              between: Optional[Callable[[SettledState], None]] = None,
              learning: bool = True) -> SyncReport:
    """Make the repository's learned skill folders match the store, under the repository lock.

    `busy` is set, and nothing is touched, when another process holds the lock. `fallback`
    is set when the skills cannot be written here, so the caller prints the skill index
    instead. Paths that are links, folders this code did not record writing, and names that
    are not plain segments are reported in `conflicts` as (folder, kind) and left alone.

    Edit and delete detection runs after settle and before apply in every run that reaches
    settle (`imported`, `tombstoned`, `wiped`, and `edit-rejected` conflicts). With
    `learning` false (a paused or excluded repository) it does not run: the store's skills are
    still written, but a folder the user changed or deleted is left alone and nothing is
    imported or tombstoned. `undelivered` lists the desired skills left without a folder.

    `between`, when given, is called once with a `SettledState` after detection and before
    apply, inside the same hold of the lock. It is not
    called when the run stops before settle (an invalid prefix, a refused exclude entry, a
    link in place of `.claude` or `.claude/skills`, a skills folder that cannot be opened).
    It may change items and `done` rows in its own committed transactions, and apply works
    from what it left. A skill it makes desired in a repository with no skills folder is
    written on the next run, because the folder is created only when the run starts with
    something desired. The `SettledState.skills` handle is closed when the run ends; any
    later use of it raises ValueError. A transaction it leaves open is rolled back and
    `RuntimeError` is raised before apply. An `OSError` it raises is reported as an
    `io-error` for `.claude/skills` and apply is skipped. Any other exception escapes. In
    every case the lock is released and no transaction is left open.

    `sqlite3.Error` from the database (for example a busy database) is not caught: it escapes
    after the lock is released, and the rows then describe either the old state or the new one,
    so the next run settles whatever is left.
    """
    report = SyncReport()
    _under_lock(paths, repo.id, report, lambda: _sync_locked(
        conn, paths, repo, cfg, home, user_skills_dir, env_tag, between, report, learning))
    return report


def verified_ids(conn, repo: Repo) -> Set[str]:
    """Ids of the skills with a verified folder in this checkout: a `done` row and a SKILL.md
    there that carries the row's id. Read only, without the lock (for a session whose
    delivery found the lock busy); a folder that cannot be read is not verified."""
    found = set()  # type: Set[str]
    try:
        with ExitStack() as stack:
            root = stack.enter_context(Dir.root(str(repo.root)))
            skills = _open_skills(root, stack, False)
            if skills is None:
                return found
            for folder, row in done_rows(conn, repo.id, repo.root).items():
                try:
                    fdir = skills.child(folder) if valid_name(folder) else None
                    if fdir is not None:
                        with fdir:
                            if _folder_id(fdir) == row.item_id:
                                found.add(row.item_id)
                except (OSError, Unsafe):
                    continue
    except (OSError, Unsafe):
        pass
    return found


# --- what a purge keeps --------------------------------------------------------------------

PURGE_STARTED = "purge-started"  # `meta`: a purge started; it goes with the store it removes
PURGE_KEPT = "purge-kept"  # `meta`: the folders a purge kept, named again by its retry


def _pair(entry: Dict[str, object], first: str, second: str) -> Optional[Tuple[int, int]]:
    a, b = entry.get(first), entry.get(second)
    if isinstance(a, int) and isinstance(b, int) and not isinstance(a, bool) \
            and not isinstance(b, bool):
        return a, b
    return None


def kept_entry(entry: object) -> Optional[KeptFolder]:
    """The kept folder a stored entry describes (`kept_value`); None for one of another form.
    A bare path (an older record) has neither identity."""
    if isinstance(entry, str):
        return KeptFolder(Path(entry), None)
    if not isinstance(entry, dict) or not isinstance(entry.get("folder"), str):
        return None
    return KeptFolder(Path(entry["folder"]), _pair(entry, "dev", "ino"),
                      _pair(entry, "skills_dev", "skills_ino"))


def kept_value(kept: KeptFolder) -> Dict[str, object]:
    """The stored form of a kept folder, which `kept_entry` reads back."""
    value = {"folder": str(kept.folder)}  # type: Dict[str, object]
    if kept.identity is not None:
        value.update(dev=kept.identity[0], ino=kept.identity[1])
    if kept.skills is not None:
        value.update(skills_dev=kept.skills[0], skills_ino=kept.skills[1])
    return value


def purge_kept(conn) -> List[KeptFolder]:
    """The folders recorded in `purge-kept` by a purge, this one or an earlier one that did not
    finish (their rows are gone)."""
    try:
        listed = json.loads(db.meta_get(conn, PURGE_KEPT) or "[]")
    except ValueError:
        listed = []
    found = [kept_entry(e) for e in listed] if isinstance(listed, list) else []
    return [k for k in found if k is not None]


def record_purge_kept(conn, kept: KeptFolder) -> None:
    """Record a kept folder in `purge-kept`, with its identities, replacing an earlier record of
    the same path (joining the caller's transaction)."""
    listed = [k for k in purge_kept(conn) if k.folder != kept.folder] + [kept]
    db.meta_set(conn, PURGE_KEPT, json.dumps([kept_value(k) for k in listed]))


def _purge_recorder(conn) -> Optional[Keep]:
    """The `kept` recorder an ordinary run passes settle and apply while a purge that started
    has not finished (`purge-started` is set until its store is gone): a recorded folder whose
    rows that run drops while the folder stays (a `removing` row the purge left, a folder
    whose id line the user removed) is recorded, so the retry still names it. None otherwise.
    It needs no lookup of the skills folder: `_drop_kept` names the folder it drops."""
    if db.meta_get(conn, PURGE_STARTED) is None:
        return None
    return lambda kept: record_purge_kept(conn, kept)


def remove_all_learned(conn, paths: StorePaths, repo: Repo, home: Path, user_skills_dir: Path,
                       kept: Optional[Keep] = None) -> SyncReport:
    """Remove every learned folder this code owns in the repository, under its lock.

    Settles first, then removes each folder with a `done` row whose id its SKILL.md carries,
    deleting only the files the row lists that still match their hashes (`removed`; a folder
    kept for the user's files is `user-files-kept`, and one whose SKILL.md no longer carries
    the recorded id `foreign-id` or `no-id`; `kept` is called with each such folder, as a
    `KeptFolder`, in the transaction that drops its row). `busy` is set, and nothing touched,
    when the lock is held. A failed removal is an `io-error` and keeps its row for a later call.
    A repository whose root is gone, or that has no skills folder, has nothing to remove and
    keeps every row, so a caller can tell it was skipped (a missing or unmounted checkout
    whose folders come back with it): a finished call drops every row it reaches, but, when
    `kept` is given, those of a recorded folder not known to be the one written
    (`_remove_folder`).
    `sqlite3.Error` escapes after the lock is released, as in `sync_repo`.
    """
    report = SyncReport()
    if skills_dir_for(repo, home, user_skills_dir) is None:
        return report

    def work() -> None:
        try:
            with ExitStack() as stack:
                _, skills = _skills_folder(repo, stack, False, report)
                if skills is None:
                    return
                rows = Rows(conn, repo.id, repo.root)
                blocked = _settle(skills, rows, report, kept)
                for folder, row in sorted(rows.by_state[DONE].items()):
                    if folder in blocked:
                        continue
                    try:
                        _remove_folder(skills, rows, folder, row, report, kept)
                    except OSError as exc:
                        _record_failure(report, folder, exc)
        except FileNotFoundError:
            pass  # the repository is gone: nothing of ours is left in it
        except OSError as exc:
            _record_failure(report, ".claude/skills", exc)

    _under_lock(paths, repo.id, report, work)
    return report
