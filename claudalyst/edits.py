"""Edit and delete detection for learned skill folders.

`sync.sync_repo` runs `detect` after settle and before apply, under the same hold of the
repository lock. It reads only the `done` rows of the checkout being synced (rows are kept per
checkout, so a work tree or another clone of the repository never reads as an edit or a
deletion here). After settle they describe the disk except files settle reported
`foreign-file`: those keep a hash they do not match, and are judged as edits on the next run,
once nothing is pending for the folder.

Edit: a folder of a desired skill whose `done` row names that skill, whose SKILL.md carries
that skill's id, and whose listed files differ from the row (changed or missing). The import is
three-way: the base is the version the folder was written from (the row's version, kept in
`versions`), the user's side is the disk and the other side is the store now. Each part (the
description, each `## ` section of the body, each listed supporting file) the user changed
takes the user's text, and every other part keeps the store's current text; a version it
replaces stays in `versions`. When the store also changed a part the user changed, to other
text, nothing is imported (`store-changed`): the folder is left as the user wrote it. A listed
supporting file that is missing is dropped, and a file the user added is never read; a listed
file with more than one hard link is not read (its content may belong to any other path). The
result is checked like a `PatchSkill`: secrets and home paths as written and folded, the
scrubbed text equal to the text, the sections and limits (each supporting file's size
included), the frontmatter name unchanged, safe file names. A change the parser would drop
silently (an unknown frontmatter key or line) is refused as `unsupported-change`.

Two settings decide what an import does (`Config.shared_edits` and `Config.edits_confirm`):

- With `edits_confirm` `yes` (the default) a change of text is a new version with status
  `confirmed` and one more confirmation, the previous version archived; removing the "not yet
  confirmed" line from a folder written with it is a confirmation: status `confirmed` and one
  more confirmation, with no new version (a folder written from a confirmed version, before a
  later unconfirmed one reached it, confirms nothing). With `no` imported content is `unconfirmed`, with no confirmation counted, until a
  person confirms it in the review; removing the line alone imports nothing, and apply writes
  it back.
- Pure formatting (line endings, trailing whitespace, the version line, quoting) changes
  nothing in the store.

In each case the row then lists the files as read, at the store's version, in the same
transaction, so apply rewrites the folder from the store in the same run. That transaction
(pure formatting included), and the one that makes a local copy, also keeps the SKILL.md as
read in an `edit-base` marker (as a proposal does, below): when the folder is not rewritten (a
busy store, a crash before apply, a copy's rewrite that failed), a further edit is judged
against what the folder holds, not against the merged content the row names, which the folder
never held, so the store's change a part left alone took in stays (and a rejected change the
folder still shows does not come back). An import the store
refuses on its revision (a write racing in the same instant) stores nothing, apply leaves the
folder as it is, and it is retried on the next run. An import or a copy of a skill no longer
in the repository's scope (removed from it after the run chose what to deliver), read again in
the transaction that would store it as a proposal's is, stores nothing either: apply leaves the
folder as it is, and the next run, which no longer delivers the skill here, keeps the files the
user changed.

Local copy: with `shared_edits` `local` (the default), an edit (a change of text, or the "not
yet confirmed" line removed) of a skill that also lives elsewhere (shared with another
repository, or `user`-scoped), made in any repository, its origin included, never changes that
skill. It becomes a copy for this repository alone: a new item with the edited content,
`forked_from` naming the original, its status and confirmation as `edits_confirm` decides for
any import, and the original is tombstoned for this repository, so it is not delivered here
again; the other repositories keep it unchanged. The folder is rewritten in place with the copy's
id and the row names the copy; apply leaves the folder alone in that run. A folder whose row
still names the original while the skill desired there is a copy of it, or a copy of such a
copy (up the `forked_from` line, a bounded walk), is taken up by the next run: after a rewrite
that did not finish, after an accepted proposal, and in every other checkout of the repository.
One already carrying the copy's id is recorded as the copy's, as the rewrite wrote it (the
copy's marker holds the hash of that SKILL.md, stored before it was written), and a
change made since is judged as an edit of the copy; one still carrying the original's
id is replaced by the copy unless it was edited since its row was recorded. Such an edit is
judged as one of the copy, against what the folder held: the original at the row's version (as
apply wrote it), or a copy's content when a marker in `meta` records that copy for that very
row (its item and files). Making a copy, importing into a copy and accepting a proposal set the
marker whenever the row they record still names the original; the row keeps the original's
version. With `shared_edits` `global`, and for a skill that lives only here, an edit changes
the skill itself, wherever it is delivered, as `review.save` does. An invalid import stores
nothing,
leaves the folder as the user wrote it (it is `deferred`: apply neither rewrites nor restores any
of its files), is reported `edit-rejected`, and is logged once with a
reason code: a marker in `meta` records the judged state, so the same edit is not judged again.

Proposal: with `edits_confirm` `propose`, an edit that passes every check (a change of text, or
the "not yet confirmed" line removed) is not imported. It is held in `proposals` (`db.Proposal`:
the item, the checkout, the merged content and the folder's hashes as read, and the item's
version it was merged against), one per item and checkout, with an `edit-proposed` change row so
the review shows it. The folder is `deferred`, so apply neither rewrites nor removes it while the
proposal is pending, even when the folder is no longer desired because the prefix changed or
the skill was renamed (another skill may now be desired under its name): a folder holding a
pending proposal is still judged as the skill's, wherever that is now desired. It keeps the proposal: an edit of the skill in the folder now
desired is left as written (`deferred`) until the proposal is decided or dropped. The folder's
row is read again when the proposal is stored, so a proposal accepted or rejected while the run
judged the folder is not published again, and the folder is `deferred` for the next run to
judge against the row the decision recorded; so is the
skill, so an edit of a skill removed from the repository or changed in any way since it was
read (confirmed meanwhile, say) is not published: the folder is left as written and the next
run judges it against what the store then holds. Each run judges the folder again: the same
content keeps the proposal and its id; a newer edit replaces it under a new id; a folder put
back, deleted or edited into something refused drops it, as does a run under another setting.
`accept_proposal` imports it as the person's edit, `confirmed`, under `shared_edits` (into the
skill, or as this repository's copy), after the same checks, and refuses `store-changed` when
the skill's content changed since; a proposal that only confirms a skill confirmed since is
already satisfied, and accepting it copies and counts nothing. `reject_proposal` drops it and
records the folder as read, so the checkout's next sync writes the stored version back. Either
way the folder changes at that next sync. Both record the folder as read also when its row
still names an original the proposal's item was copied from (a folder the copy has not taken up
yet): accept with the marker of the content it made, reject with the marker the row had. The
transaction that stores a proposal also keeps the SKILL.md as read (its hash, description,
body and "not yet confirmed" line) in an `edit-base` marker in `meta`, one per folder and
SKILL.md hash (a later proposal of the folder adds its own), so a change before that
next sync is judged against what the folder holds: a part left as the proposal read it takes
the store's text (an accepted proposal's store-side changes stay; a rejected change does not
come back), and a part changed since for which the store holds other text (a change an
accepted proposal took in from the store, or a rejected change) is refused `store-changed`,
the folder left as written. The marker is used while the row lists exactly that SKILL.md, and
dropped once neither the row nor a pending proposal lists it. Each decision reads the proposal
again, and accept runs its checks, in the transaction that consumes it, so a proposal decided
meanwhile is refused `proposal-decided`. Neither takes the repository lock, so every
transaction of a run that stores what it judged reads the folder's row again: a folder whose
row a decision changed meanwhile is left as it is (`deferred`) for the next run to judge
against the new row.

Pause: the caller runs detection only while the repository is learned from (`sync_repo`'s
`learning`), a decision made before the run. Each transaction that imports, copies, proposes,
tombstones, records a refused edit's marker, records a formatting-only edit as read or records a
rewritten copy's folder as the copy's reads the
repository's pause again, so a pause completed since holds the folder as a paused run does:
nothing is stored, apply leaves the folder as it is, its marker and any proposal stay, and the
first run after resume judges it. So does a pause and resume both completed since the run
began: the repository's pause generation (`db.pause_generation`), read before any folder, has
moved, so what the run read may have been written during that pause and put back before the
resume; the next run reads the folder again. The end of the run reads the pause again too, in
the transaction that drops the markers and proposals no folder held: while paused, or after a
pause since the run began, it drops none, so a folder put back during the pause keeps its
proposal.

Delete: recorded folders of desired skills that are now missing, while at least one recorded
folder remains as a verified learned folder (a plain folder whose SKILL.md carries the recorded
id), are tombstoned for this repository and their rows dropped. When no recorded folder remains
(any count, including one; an empty folder at a recorded name does not count) it is a wipe:
nothing is tombstoned and apply writes everything again; when there is no skills folder at all
(so nothing is desired), the rows are dropped. Anything else at a recorded name (a link, a plain
file, a folder without the recorded id) is not a deletion, and its state is unknown: while no
verified folder remains, the missing folders are deferred, never tombstoned.
"""

import dataclasses
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import AbstractSet, Dict, List, Mapping, Optional, Set, Tuple

from . import db, items
from .config import Config, load_config
from .items import Item
from .log import log
from .materialized import DONE, Row, Rows
from .paths import StorePaths
from .safedir import SKILL_FILE, Dir, Unsafe, sha, split, walk
from .scrub import scrub
from .skillfile import (ID_KEY, UNCONFIRMED_LINE, VERSION_KEY, parse_skill_md, render_skill_md,
                        safe_relative_path)
from .validate import check_skill_content, scan_problem

IMPORT_MAX_BYTES = 64 * 1024  # per file read for an import
UNSUPPORTED = "unsupported-change"
_MARK = "edit-judged:"
_COPY = "edit-copy:"  # meta: the copy whose content a row naming its original lists
_BASE = "edit-base:"  # meta: a folder's SKILL.md as a proposal read it (`_Detector._base`)
_LINE_MAX = 32  # the copies of copies `_line` follows
_TOP_KEYS = ("name", "description")
_META_KEYS = (ID_KEY, VERSION_KEY)


@dataclass
class Detected:
    """What detection did; `sync` folds it into its report."""
    imported: List[str] = field(default_factory=list)
    tombstoned: List[str] = field(default_factory=list)
    rejected: List[str] = field(default_factory=list)
    proposed: List[str] = field(default_factory=list)  # held for the person; also `deferred`
    failed: List[Tuple[str, OSError]] = field(default_factory=list)
    deferred: Set[str] = field(default_factory=set)
    wiped: bool = False


@dataclass
class _Edit:
    description: str
    body: str
    files: Dict[str, str]
    hashes: Dict[str, str]  # the listed files as read
    confirms: bool  # the "not yet confirmed" line was removed
    read: "_Written"  # the SKILL.md as read: its description, body and "not yet confirmed" line


class _Reject(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _digest(folder: Dir, rel: str) -> Optional[str]:
    """The hash of folder/rel; None when it is absent. Unsafe when it, or a folder on the way,
    is a link or not plain, or it has more than one hard link."""
    parts, leaf = split(rel)
    with ExitStack() as stack:
        parent = walk(folder, parts, stack, False)
        st = None if parent is None else parent.stat(leaf)
        if parent is None or st is None:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise Unsafe("%s is not a plain file" % rel, rel)
        found = parent.digest(leaf)
        if found is None:
            raise Unsafe("%s changed while read" % rel, rel)
        return found


def _read_text(folder: Dir, rel: str) -> Tuple[str, str]:
    """(text, hash) of a plain file of at most IMPORT_MAX_BYTES, read through the handle."""
    parts, leaf = split(rel)
    with ExitStack() as stack:
        parent = walk(folder, parts, stack, False)
        st = None if parent is None else parent.stat(leaf)
        if parent is None or st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise Unsafe("%s is not a plain file" % rel, rel)
        if st.st_size > IMPORT_MAX_BYTES:
            raise _Reject("too-large")
        data = parent.read(leaf)
    if data is None:
        raise Unsafe("%s changed while read" % rel, rel)
    return _decode(data), sha(data)


def _decode(data: bytes) -> str:
    if len(data) > IMPORT_MAX_BYTES:
        raise _Reject("too-large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Reject("bad-encoding")


def _scan(text: str, home: str) -> None:
    """_Reject when the text holds a secret or a home path, or scrubbing would change it."""
    problem = scan_problem(text, home)
    if problem is not None:
        raise _Reject(problem)
    if scrub(text, home) != text:
        raise _Reject("secret")


def _form(text: str) -> Tuple[bool, bool]:
    """(every frontmatter line is one the parser reads, the body starts with the "not yet
    confirmed" line) for a SKILL.md that `parse_skill_md` accepts.

    The parser reads `name`, `description` and a `metadata:` block with the id and version;
    any other line there, or a key given twice, would be dropped without a trace.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    end = next(i for i in range(1, len(lines)) if lines[i].rstrip() == "---")
    seen = set()  # type: Set[str]
    in_meta = False
    clean = True
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, sep, value = line.strip().partition(":")
        if line[0] in " \t":
            name = "metadata." + key
            clean = clean and bool(sep) and in_meta and key in _META_KEYS and name not in seen
        else:
            in_meta = key == "metadata" and not value.strip()
            name = key
            clean = clean and bool(sep) and (in_meta or key in _TOP_KEYS) and name not in seen
        seen.add(name)
    body = "\n".join(lines[end + 1:]).strip("\n")
    marked = body == UNCONFIRMED_LINE or body.startswith(UNCONFIRMED_LINE + "\n")
    return clean, marked


def _loose(text: str) -> str:
    """The text without trailing whitespace on its lines or blank lines at either end."""
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n").strip()


@dataclass
class _Written:
    """The description, body and status of the version the folder was written from, as far as
    known; `unconfirmed` says whether its SKILL.md carried the "not yet confirmed" line."""
    description: str
    body: str
    unconfirmed: bool


_Copy = Tuple[str, int]  # a copy's id and version


def _written(conn: sqlite3.Connection, row: Row, item: Item,
             copy: Optional[_Copy] = None) -> _Written:
    """The SKILL.md content of the version the folder was written from: the row's version of
    the row's item, or, with `copy`, that version of a copy (`_copy_of`); `item`'s current
    content when that version is `item`'s current one or unknown."""
    source, version = copy if copy is not None else (row.item_id, row.version)
    if (source, version) != (item.id, item.version):
        content = items.version_content(conn, source, version)
        if content is not None:
            return _Written(str(content.get("description", "")), str(content.get("body", "")),
                            content.get("status") == "unconfirmed")
        other = items.get(conn, source) if source != item.id else None
        if other is not None and other.version == version:
            return _Written(other.description, other.body, other.status == "unconfirmed")
    return _Written(item.description, item.body, item.status == "unconfirmed")


_SECTION = re.compile(r"^##[ \t]+.*$", re.MULTILINE)


def _merge(base: str, mine: str, theirs: str) -> Optional[str]:
    """Three-way merge of one part, compared but for formatting: the side that changed it, or
    either when both made it the same; None when both changed it differently."""
    if _loose(mine) == _loose(base):
        return theirs
    if _loose(theirs) in (_loose(base), _loose(mine)):
        return mine
    return None


def _sections(body: str) -> List[str]:
    """The body cut before each `## ` heading line; the first piece is what precedes them."""
    starts = [m.start() for m in _SECTION.finditer(body)]
    bounds = [0] + starts + [len(body)]
    return [body[a:b] for a, b in zip(bounds, bounds[1:])]


def _heading(piece: str) -> str:
    return piece.split("\n", 1)[0].strip().casefold() if piece.startswith("##") else ""


def _merge_body(base: str, mine: str, theirs: str) -> str:
    """Three-way merge of a body, section by section when all three have the same headings in
    the same order; _Reject `store-changed` when both sides changed the same part."""
    whole = _merge(base, mine, theirs)
    if whole is not None:
        return whole
    pieces = [_sections(t) for t in (base, mine, theirs)]
    if len({tuple(_heading(p) for p in found) for found in pieces}) != 1:
        raise _Reject("store-changed")
    merged = []  # type: List[str]
    for b, m, t in zip(*pieces):
        part = _merge(b, m, t)
        if part is None:
            raise _Reject("store-changed")
        if merged and not merged[-1].endswith("\n"):
            merged[-1] += "\n\n"
        merged.append(part)
    return "".join(merged)


def _read_edit(fdir: Dir, folder: str, row: Row, item: Item, disk: Mapping[str, Optional[str]],
               skill_data: bytes, written: _Written, held: Optional[_Written],
               home: str) -> _Edit:
    """The edit as it would be stored: the user's changes merged into the store's current text.

    A part the user did not change (it equals, but for formatting, what `written` holds; for a
    supporting file, its hash is the row's) keeps the store's current text; a part both changed
    differently is _Reject `store-changed`. `held`, when known, is the SKILL.md the row lists as
    a proposal read it (an `edit-base` marker), and it replaces `written` as the base: a part
    left as it was then keeps the store's text, and a part changed since that the store holds
    other text for (one an accepted proposal took in from the store, or a rejected change) is
    `store-changed`, never merged against `written`, which the folder did not hold.
    """
    hashes = {SKILL_FILE: sha(skill_data)}
    description, body, confirms = item.description, item.body, False
    shown = held if held is not None else written  # what the folder held when last recorded
    read = shown
    if hashes[SKILL_FILE] != row.files.get(SKILL_FILE):
        text = _decode(skill_data)
        parsed = parse_skill_md(text)
        if parsed is None or parsed.item_id != row.item_id:
            raise Unsafe("SKILL.md changed while read", SKILL_FILE)
        if parsed.name != folder:
            raise _Reject("name-changed")
        clean, marked = _form(text)
        if not clean:
            raise _Reject(UNSUPPORTED)
        read = _Written(parsed.description, parsed.body, marked)
        # Removing the line confirms; a folder written without it (an earlier, confirmed
        # version) confirms nothing it never showed.
        confirms = item.status == "unconfirmed" and shown.unconfirmed and not marked
        merged = _merge(shown.description, parsed.description, item.description)
        if merged is None:
            raise _Reject("store-changed")
        description = merged
        body = _merge_body(shown.body, parsed.body, item.body)
    files = dict(item.files)
    for rel in sorted(row.files):
        if rel == SKILL_FILE:
            continue
        if disk[rel] == row.files[rel]:
            hashes[rel] = row.files[rel]  # untouched: the store's text stands
            continue
        # The row's hash is what the disk held before the user's change: the store changed
        # the file since when its text no longer has that hash.
        theirs = item.files.get(rel)
        moved = theirs is None or sha(theirs.encode("utf-8")) != row.files[rel]
        if disk[rel] is None:
            if moved and theirs is not None:
                raise _Reject("store-changed")
            files.pop(rel, None)
            continue
        files[rel], hashes[rel] = _read_text(fdir, rel)
        if moved and theirs != files[rel]:
            raise _Reject("store-changed")
    if not all(safe_relative_path(rel) for rel in files):
        raise _Reject("bad-path")
    # The SKILL.md as read too: a proposal keeps it as the folder's next merge base.
    for text in [description, body, read.description, read.body] + [
            t for pair in files.items() for t in pair]:
        _scan(text, home)
    return _Edit(description, body, files, hashes, confirms, read)


class _Detector:
    def __init__(self, conn: sqlite3.Connection, paths: StorePaths, repo_id: str, root: str,
                 desired: Mapping[str, Item], home: str, cfg: Config) -> None:
        self.conn = conn
        self.paths = paths
        self.repo_id = repo_id
        # Read before any folder: a pause or resume since changes it (`_paused`).
        self.generation = db.pause_generation(conn, repo_id)
        self.desired = desired
        self.home = home
        self.local = cfg.shared_edits != "global"  # an edit of a shared skill is copied here
        self.confirming = cfg.edits_confirm != "no"  # an imported edit counts as a confirmation
        self.proposing = cfg.edits_confirm == "propose"  # an edit is held, not imported
        self.rows = Rows(conn, repo_id, root)
        self.out = Detected()
        self.marks = self._load_marks()
        self.kept_marks = set()  # type: Set[str]
        self.kept_proposals = set()  # type: Set[str]
        # The folders a pause completed during the run holds (`_paused`).
        self.held = set()  # type: Set[str]

    def _repo_paused(self) -> bool:
        """True when the repository is paused, or was paused or resumed since the run began
        (its pause generation moved): what the run read may have been written during a pause
        that is already over."""
        row = db.repo_get(self.conn, self.repo_id)
        return (row is not None and row.paused) or db.pause_generation(
            self.conn, self.repo_id) != self.generation

    def _paused(self, folder: str) -> bool:
        """True when the repository is paused, read inside the caller's write transaction: a
        pause completed after the run decided to learn. So is a pause and resume both completed
        since the run began, so an edit read during that pause (and perhaps put back before the
        resume) is read again rather than published. The folder is then held as a paused run
        holds it: nothing is imported, copied, proposed, tombstoned or recorded as read or
        judged, apply leaves it as it is, its marker and proposal stay, and the next run judges
        it."""
        if not self._repo_paused():
            return False
        if folder not in self.held:
            log(self.paths, "edit-held-paused", repo=self.repo_id, folder=folder)
        self.held.add(folder)
        self.out.deferred.add(folder)
        return True

    def _hold(self, folder: str, row: Row, item_id: str) -> bool:
        """True, inside the caller's write transaction, when the folder is left for the next
        run: the repository's pause moved (`_paused`), or the folder's row is no longer `row`,
        the row it was judged against. A proposal accepted or rejected meanwhile (neither takes
        the repository lock) records the folder anew; apply leaves the folder, which no longer
        matches the row it works from, and the next run judges it against the new row."""
        if self._paused(folder):
            return True
        current = self.rows.reread(DONE, folder)
        if current is not None and (current.item_id, current.hash, current.version,
                                    current.files) == (row.item_id, row.hash, row.version,
                                                       row.files):
            return False
        log(self.paths, "edit-decided-meanwhile", repo=self.repo_id, item=item_id, folder=folder)
        self.out.deferred.add(folder)
        return True

    def _gone_here(self, folder: str, item_id: str) -> bool:
        """True, inside the caller's write transaction, when the skill is no longer in the
        repository's scope: removed from it, or everywhere, after the run chose what to deliver
        (the revision checks see only a removal made after the edit was read). Nothing is
        imported or copied, as `_propose` holds nothing (`_target_problem`); apply leaves the
        folder as it is, and the next run, which no longer delivers the skill here, treats the
        folder as one not desired."""
        if any(i.id == item_id for i in items.in_scope(self.conn, self.repo_id, "skill")):
            return False
        log(self.paths, "edit-not-imported", repo=self.repo_id, item=item_id, folder=folder,
            reason="not-in-scope")
        self.out.deferred.add(folder)
        return True

    # --- edit bases ----------------------------------------------------------------------------

    def _base_key(self, folder: str, digest: str) -> str:
        """One base per folder and SKILL.md hash: a later proposal of the folder adds its own
        and never replaces the one the row lists."""
        return "%s%s:%s:%s:%s" % (_BASE, self.repo_id, self.rows.checkout, folder, digest)

    def _keep_base(self, folder: str, found: _Edit) -> None:
        """Inside the caller's write transaction: keep the folder's SKILL.md as `found` read it
        (`_base`), for a row that lists that file while the folder holds it, not the content it
        was recorded as (a proposal decided since, an import or a copy the folder has not
        taken up yet, or a formatting change apply has not written back yet)."""
        base = json.dumps({"hash": found.hashes[SKILL_FILE],
                           "description": found.read.description, "body": found.read.body,
                           "unconfirmed": found.read.unconfirmed}, sort_keys=True)
        key = self._base_key(folder, found.hashes[SKILL_FILE])
        if db.meta_get(self.conn, key) != base:
            db.meta_set(self.conn, key, base)

    def _base(self, folder: str, row: Row) -> Optional[_Written]:
        """The SKILL.md the folder holds as it was read, when the row lists exactly that file
        and a marker kept it (`_keep_base`: a proposal accepted or rejected since recorded it,
        or an import, a copy or a formatting change recorded it while the folder still held
        it); else None."""
        digest = row.files.get(SKILL_FILE)
        raw = None if digest is None else db.meta_get(self.conn, self._base_key(folder, digest))
        try:
            mark = json.loads(raw) if raw is not None else None
        except ValueError:
            return None
        if not isinstance(mark, dict) or mark.get("hash") != digest:
            return None
        description, body, unconfirmed = (mark.get("description"), mark.get("body"),
                                          mark.get("unconfirmed"))
        if isinstance(description, str) and isinstance(body, str) and isinstance(unconfirmed,
                                                                                 bool):
            return _Written(description, body, unconfirmed)
        return None

    def clear_bases(self) -> None:
        """Drop this checkout's edit bases whose SKILL.md neither the folder's `done` row nor a
        pending proposal of the folder lists any more; each is checked again in the
        transaction that drops it."""
        start = "%s%s:%s:" % (_BASE, self.repo_id, self.rows.checkout)

        def stale() -> List[str]:
            pending = {(p.folder, p.hashes.get(SKILL_FILE))
                       for p in db.proposals(self.conn, self.repo_id, self.rows.checkout)}
            found = []  # type: List[str]
            for r in self.conn.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                                       (len(start), start)).fetchall():
                folder, _, digest = r["key"][len(start):].rpartition(":")
                try:
                    listed = json.loads(r["value"]).get("hash")
                except (ValueError, AttributeError):
                    listed = None
                row = self.rows.reread(DONE, folder)
                if listed != digest or ((row is None or row.files.get(SKILL_FILE) != listed)
                                        and (folder, listed) not in pending):
                    found.append(r["key"])
            return found

        if stale():
            with db.transaction(self.conn):
                for key in stale():
                    self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # --- judged markers ----------------------------------------------------------------------

    def _prefix(self) -> str:
        return "%s%s:%s:" % (_MARK, self.repo_id, self.rows.checkout)

    def mark_key(self, folder: str) -> str:
        return self._prefix() + folder

    def _load_marks(self) -> Dict[str, object]:
        start = self._prefix()
        found = {}  # type: Dict[str, object]
        for r in self.conn.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                                   (len(start), start)):
            try:
                found[r["key"]] = json.loads(r["value"])
            except ValueError:
                found[r["key"]] = None
        return found

    def clear_marks(self, keep: AbstractSet[str]) -> None:
        """Drop the markers of folders that no longer hold a judged edit."""
        keys = {self.mark_key(f) for f in keep} | self.kept_marks
        stale = [k for k in self.marks if k not in keys]
        if stale:
            with db.transaction(self.conn):
                for key in stale:
                    self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    def clear_proposals(self, keep: AbstractSet[str]) -> None:
        """Drop this checkout's proposals that no folder held this run: the folder was put
        back, deleted or edited into something refused, or the setting changed. Those of the
        folders in `keep`, which this run could not judge, stay."""
        for held in db.proposals(self.conn, self.repo_id, self.rows.checkout):
            if held.id not in self.kept_proposals and held.folder not in keep:
                db.proposal_drop(self.conn, held.id)

    def finish(self, keep: AbstractSet[str]) -> None:
        """Drop the markers and proposals no folder held this run (`clear_marks`,
        `clear_proposals`) in one transaction that reads the pause first: a pause completed
        during the run keeps them all, as a paused run does (a folder put back during the pause
        keeps its proposal), and so does a pause and resume completed since the run began. Then
        drop the stale copy markers and edit bases."""
        with db.transaction(self.conn):
            if not self._repo_paused():
                self.clear_marks(keep)
                self.clear_proposals(keep)
        self.clear_copies()
        self.clear_bases()

    # --- edits ---------------------------------------------------------------------------------

    def edit(self, fdir: Dir, folder: str, row: Row, item: Item,
             copy: Optional[_Copy] = None) -> None:
        """Judge the folder's edit as one of `item`. The folder carries the row's item: `item`
        itself, or, when adopting, an original `item` is a copy of. It was written from the
        row's version of the row's item, or holds the content of `copy` (`_copy_of`), or, when
        the row lists the SKILL.md a proposal read, that file (`_base`)."""
        disk = {rel: _digest(fdir, rel) for rel in sorted(row.files)}
        if disk == row.files or disk.get(SKILL_FILE) is None:
            return  # unchanged, or no SKILL.md: not an edit (apply reports the folder)
        skill_data = fdir.read(SKILL_FILE)
        parsed = None if skill_data is None else parse_skill_md(
            skill_data.decode("utf-8", "replace"))
        if skill_data is None or parsed is None or parsed.item_id != row.item_id:
            return  # not ours any more: apply reports it
        stored = items.get(self.conn, item.id)
        if stored is None or stored.status not in items.LIVE:
            return
        key = self.mark_key(folder)
        mark = {"item": item.id, "version": stored.version, "status": stored.status,
                "files": {rel: disk[rel] for rel in sorted(disk)}}
        previous = self.marks.get(key)
        if isinstance(previous, dict) and previous.get("mark") == mark:
            self.kept_marks.add(key)
            self.out.rejected.append(folder)
            self.out.deferred.add(folder)  # apply leaves the folder as the user wrote it
            return
        try:
            if stored.kind != "skill" or not stored.created_by_claudalyst:
                raise _Reject("not-claudalyst")
            written = _written(self.conn, row, stored, copy)
            found = _read_edit(fdir, folder, row, stored, disk, skill_data, written,
                               self._base(folder, row), self.home)
            found.confirms = found.confirms and self.confirming
            changed = (found.description, found.body, found.files) != (
                stored.description, stored.body, stored.files)
            if changed:
                problem = check_skill_content(found.description, found.body, found.files)
                if problem is not None:
                    raise _Reject(problem.reason or "invalid")
        except _Reject as rejected:
            with db.transaction(self.conn):
                if self._hold(folder, row, item.id):
                    return  # the earlier marker and any proposal stay
                db.meta_set(self.conn, key, json.dumps({"mark": mark,
                                                        "reason": rejected.reason}))
            self.kept_marks.add(key)
            self.out.rejected.append(folder)
            self.out.deferred.add(folder)  # apply leaves the folder as the user wrote it
            log(self.paths, "edit-rejected", repo=self.repo_id, item=item.id, folder=folder,
                reason=rejected.reason)
            return
        if (changed or found.confirms) and self.proposing:
            self._propose(folder, row, stored, found)
        elif (changed or found.confirms) and self._lives_elsewhere(stored):
            self._fork(fdir, folder, row, stored, found)
        elif changed or found.confirms:
            self._import(folder, row, stored, found)
        else:
            # Formatting only: the row lists the disk, and apply writes the store's text back.
            with db.transaction(self.conn):
                if self._hold(folder, row, item.id):
                    return
                _record_read(self.conn, self.rows, row, found.hashes, None)
                # Until apply writes it back the folder holds what was read (a rejected
                # change, say), not the row's version: a further edit is judged against it.
                self._keep_base(folder, found)

    def _propose(self, folder: str, row: Row, stored: Item, found: _Edit) -> None:
        """Hold the edit for the person (`edits_confirm` `propose`) in place of the folder's
        earlier one for the item (one per item and checkout); the folder is left as written. A
        held proposal of the same content keeps its id, so an id the review printed stays valid.

        The folder's row is read again in the transaction that stores the proposal: when it no
        longer is the row the edit was judged against (a proposal accepted or rejected since
        listed the disk), nothing is held, apply leaves the folder as it is, and the next run
        judges it against the new row (`_hold`). So is the skill: one gone, out of the
        repository's scope or at another version since (`_target_problem`, as accept would
        refuse it), or changed in any other way since it was read (confirmed meanwhile, say:
        a confirmation it no longer needs is not held), is not proposed, and the folder is left
        as written for the next run to judge. So is an edit of a skill whose pending proposal
        another folder of the checkout holds (`_moved`): that folder keeps it, and this one is
        judged once the proposal is decided or dropped.

        The same transaction keeps the SKILL.md as read (`_base`): once a decision on the
        proposal records the folder as read, a later edit of it is judged against what it
        holds, not against the accepted or rejected content."""
        now = time.time()
        with db.transaction(self.conn):
            if self._hold(folder, row, stored.id):
                return
            current = items.get(self.conn, stored.id)
            problem = _target_problem(self.conn, self.repo_id, current, stored.version)
            if problem is None and current is not None and current.revision != stored.revision:
                problem = "changed"
            if problem is not None:
                log(self.paths, "edit-not-proposed", repo=self.repo_id, item=stored.id,
                    folder=folder, reason=problem)
                self.out.deferred.add(folder)  # apply leaves the folder as the person wrote it
                return
            held = next((p for p in db.proposals(self.conn, self.repo_id, self.rows.checkout)
                         if p.item_id == stored.id), None)
            if held is not None and held.folder != folder:
                # Another folder of the checkout holds the skill's pending proposal (one the
                # prefix change or a rename carried over): it keeps it, and this edit waits,
                # as written, for the decision on it.
                log(self.paths, "edit-not-proposed", repo=self.repo_id, item=stored.id,
                    folder=folder, reason="proposal-pending")
                self.out.deferred.add(folder)
                return
            same = held is not None and (held.folder, held.description, held.body, held.files,
                                         held.confirms) == (folder, found.description,
                                                            found.body, found.files,
                                                            found.confirms)
            proposal = db.Proposal(
                id=held.id if held is not None and same else new_proposal_id(),
                item_id=stored.id, repo_id=self.repo_id, checkout=self.rows.checkout,
                root=self.rows.root, folder=folder, version=stored.version,
                description=found.description, body=found.body, files=dict(found.files),
                hashes=dict(found.hashes), confirms=found.confirms,
                created=held.created if held is not None and same else now)
            if proposal != held:
                db.proposal_put(self.conn, proposal)
                if not same:
                    items.record_change(self.conn, stored.id, self.repo_id, "edit-proposed", now)
            self._keep_base(folder, found)
        if proposal != held:
            if not same:
                log(self.paths, "edit-proposed", repo=self.repo_id, item=stored.id,
                    folder=folder, proposal=proposal.id)
        self.kept_proposals.add(proposal.id)
        self.out.proposed.append(folder)
        self.out.deferred.add(folder)  # apply leaves the folder as the person wrote it

    def _import(self, folder: str, row: Row, stored: Item, found: _Edit) -> None:
        try:
            with db.transaction(self.conn):
                if self._hold(folder, row, stored.id) or self._gone_here(folder, stored.id):
                    return
                _import_into(self.conn, self.repo_id, stored, found.description, found.body,
                             found.files, self.confirming)
                _record_read(self.conn, self.rows, row, found.hashes, stored)
                # Until apply rewrites the folder it holds what was read, not the merged
                # content the row's version names: a further edit is judged against it.
                self._keep_base(folder, found)
        except items.Conflict:
            # Changed in the store in the same instant: nothing is written; apply leaves the
            # folder and the next run judges the edit again.
            log(self.paths, "edit-conflict", repo=self.repo_id, item=stored.id, folder=folder)
            self.out.deferred.add(folder)
            return
        self.out.imported.append(folder)
        log(self.paths, "edit-imported", repo=self.repo_id, item=stored.id, folder=folder)
        self.store_files([stored.id])

    def store_files(self, item_ids: Optional[List[str]]) -> None:
        """Do the store's recorded file work (`items.do_files`); a failure is logged and the
        work left stays recorded for the next run."""
        try:
            items.do_files(self.conn, self.paths, item_ids)
        except (OSError, ValueError, sqlite3.Error) as exc:  # a busy store too: it committed
            log(self.paths, "edit-files-failed", error=type(exc).__name__)

    def _lives_elsewhere(self, item: Item) -> bool:
        """True when an edit here is copied: `shared_edits` is `local` and the skill also lives
        outside this repository (shared with another, or `user`-scoped)."""
        return self.local and _lives_elsewhere(item, self.repo_id)

    def _fork(self, fdir: Dir, folder: str, row: Row, stored: Item, found: _Edit) -> None:
        """Store the edit as this repository's own copy of the skill, and withdraw the original
        from this repository; then write the copy's SKILL.md into the folder. The hash of that
        SKILL.md is stored with the copy marker before it is written, so a run that finds the
        rewrite unrecorded (`adopt`) knows exactly what it wrote."""
        try:
            with db.transaction(self.conn):
                if self._hold(folder, row, stored.id) or self._gone_here(folder, stored.id):
                    return
                current = items.get(self.conn, stored.id)
                if current is None or current.revision != stored.revision:
                    raise items.Conflict("item changed: %s" % stored.id)
                fork = _fork_into(self.conn, self.repo_id, current, found.description,
                                  found.body, found.files, self.confirming)
                data = render_skill_md(folder, fork.description, fork.body, fork.id,
                                       fork.version, fork.status == "unconfirmed").encode("utf-8")
                # The folder as read, still under the original, marked as the copy's content:
                # a run that finds it so replaces it with the copy.
                _record_read(self.conn, self.rows, row, found.hashes, fork, sha(data))
                # Until `_take_over` rewrites the folder it holds what was read, not the copy.
                self._keep_base(folder, found)
        except items.Conflict:
            # Changed in the store meanwhile (confirmed, say, or copied by an accepted
            # proposal): apply leaves the folder and the next run judges it again.
            log(self.paths, "edit-conflict", repo=self.repo_id, item=stored.id, folder=folder)
            self.out.deferred.add(folder)
            return
        self.out.imported.append(folder)
        self.out.deferred.add(folder)  # what apply would write here this run is the original
        log(self.paths, "edit-forked", repo=self.repo_id, item=stored.id, fork=fork.id,
            folder=folder)
        self._take_over(fdir, folder, fork, found.hashes, data)
        self.store_files([fork.id])

    def _take_over(self, fdir: Dir, folder: str, fork: Item, hashes: Mapping[str, str],
                   data: bytes) -> None:
        """Rewrite the folder's SKILL.md as the copy's (`data`) and record the folder as the
        copy's."""
        try:
            fdir.write(SKILL_FILE, data)
        except (OSError, Unsafe) as exc:
            log(self.paths, "edit-fork-write-failed", repo=self.repo_id, item=fork.id,
                error=type(exc).__name__)
            return
        files = dict(hashes)
        files[SKILL_FILE] = sha(data)
        self.rows.put(Row(fork.id, folder, files[SKILL_FILE], fork.version, files, DONE))

    def adopt(self, fdir: Dir, folder: str, row: Row, item: Item, line: List[str]) -> None:
        """Record a folder already rewritten as `item`, a copy of the row's item, as the copy's;
        `line` holds the ids from `item` up to the row's item (`_line`).

        A folder still carrying the original's id whose files differ from the row was edited
        since the row recorded it: it is judged as an edit of the copy, against what the folder
        held. That is the original at the row's version (a folder apply wrote), or the content
        of a copy on the line when a marker records it for this row (`_copy_of`: an accepted
        proposal, or a copy whose rewrite did not finish).

        A folder carrying the copy's id was rewritten by `_take_over`, whose row was not
        recorded. When the marker names that copy, the row lists what the rewrite wrote (the
        SKILL.md whose hash `_fork` stored with the marker before writing it, or, for a marker
        without it, the copy's SKILL.md at the marker's version; the other files as the row
        lists them), not the disk: a change made since (during a pause, say) is then judged as
        an edit of the copy, never taken as written and overwritten."""
        data = fdir.read(SKILL_FILE)
        parsed = None if data is None else parse_skill_md(data.decode("utf-8", "replace"))
        mark = _copy_mark(self.conn, self.rows, row)
        copy = _copy_of(self.conn, self.rows, row)
        if parsed is not None and parsed.item_id == row.item_id:
            if {rel: _digest(fdir, rel) for rel in row.files} != row.files:
                self.edit(fdir, folder, row, item,
                          copy if copy is not None and copy[0] in line else None)
            return  # else unchanged: apply replaces it with the copy
        if parsed is None or parsed.item_id != item.id:
            return
        if copy is not None and copy[0] == item.id:
            files = dict(row.files)
            wrote = None if mark is None else mark.get("wrote")
            if isinstance(wrote, str):
                files[SKILL_FILE] = wrote
            else:
                was = _written(self.conn, row, item, copy)
                files[SKILL_FILE] = sha(render_skill_md(folder, was.description, was.body,
                                                        copy[0], copy[1],
                                                        was.unconfirmed).encode("utf-8"))
            version = copy[1]
        else:
            files = {}  # type: Dict[str, str]
            for rel in sorted(set(row.files) | {SKILL_FILE}):
                digest = _digest(fdir, rel)
                if digest is not None:
                    files[rel] = digest
            version = parsed.version if parsed.version is not None else item.version
        adopted = Row(item.id, folder, files[SKILL_FILE], version, files, DONE)
        with db.transaction(self.conn):
            if self._hold(folder, row, item.id):
                return
            self.rows.put(adopted)
        self.edit(fdir, folder, adopted, item)

    def clear_copies(self) -> None:
        """Drop this checkout's copy markers that no longer describe their folder's `done` row
        (apply replaced the folder with the copy, or the row is gone). Each is checked again,
        against the row as stored, in the transaction that drops it."""
        start = _copy_key(self.repo_id, self.rows.checkout, "")

        def stale() -> List[str]:
            found = []  # type: List[str]
            for r in self.conn.execute("SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
                                       (len(start), start)).fetchall():
                row = self.rows.reread(DONE, r["key"][len(start):])
                if row is None or _copy_of(self.conn, self.rows, row) is None:
                    found.append(r["key"])
            return found

        if stale():
            with db.transaction(self.conn):
                for key in stale():
                    self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # --- deletions -----------------------------------------------------------------------------

    def deletions(self, missing: List[str], present: int, unknown: int) -> None:
        if not missing:
            return
        if present == 0 and unknown:
            self.out.deferred.update(missing)  # a wipe or a deletion: decided next run
            return
        if present == 0:
            self.out.wiped = True
            return
        for folder in missing:
            row = self.rows.get(DONE, folder)
            item = self.desired.get(folder)
            if row is None or item is None or item.id != row.item_id:
                continue  # not desired here: apply drops the row
            with db.transaction(self.conn):
                if self._hold(folder, row, item.id):
                    continue
                items.tombstone(self.conn, item, self.repo_id)
                self.rows.drop(folder)
            self.out.tombstoned.append(folder)
            log(self.paths, "skill-deleted", repo=self.repo_id, item=item.id, folder=folder)


def new_proposal_id() -> str:
    return "p-" + secrets.token_hex(6)


def _lives_elsewhere(item: Item, repo_id: str) -> bool:
    """True when the skill also lives outside the repository: shared with another, or `user`."""
    return item.user_scope or any(r != repo_id for r in item.repos)


def _line(conn: sqlite3.Connection, item: Item, original: str) -> Optional[List[str]]:
    """The ids from `item` up its `forked_from` line to `original`, which is left out, when
    `item` is a copy of `original` or a copy of such a copy; None otherwise. The walk stops at
    a loop or after `_LINE_MAX` steps."""
    line = [item.id]
    parent = item.forked_from
    while parent is not None and parent not in line and len(line) <= _LINE_MAX:
        if parent == original:
            return line
        found = items.get(conn, parent)
        if found is None:
            return None
        line.append(parent)
        parent = found.forked_from
    return None


def _copy_key(repo_id: str, checkout: str, folder: str) -> str:
    return "%s%s:%s:%s" % (_COPY, repo_id, checkout, folder)


def _copy_mark(conn: sqlite3.Connection, rows: Rows, row: Row) -> Optional[Dict[str, object]]:
    """The copy marker set by `_record_read` for this very row (its item and files), else
    None."""
    raw = db.meta_get(conn, _copy_key(rows.repo_id, rows.checkout, row.folder))
    try:
        mark = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    if not isinstance(mark, dict) or (mark.get("of"), mark.get("files")) != (row.item_id,
                                                                            row.files):
        return None
    return mark


def _copy_of(conn: sqlite3.Connection, rows: Rows, row: Row) -> Optional[_Copy]:
    """The id and version of the copy whose content the folder's `done` row lists while it
    still names the original, when a marker set by `_record_read` describes this very row
    (`_copy_mark`); None when the folder holds the row's item as written."""
    mark = _copy_mark(conn, rows, row)
    if mark is None:
        return None
    copy, version = mark.get("item"), mark.get("version")
    if isinstance(copy, str) and isinstance(version, int) and not isinstance(version, bool):
        return copy, version
    return None


def _record_read(conn: sqlite3.Connection, rows: Rows, row: Row, hashes: Mapping[str, str],
                 to: Optional[Item], wrote: Optional[str] = None) -> None:
    """Record the folder of `row` as read (`hashes`), with its copy marker, in one transaction.

    `to` is the item the folder's content went to. The row's own item: the row lists it at
    that item's version. A copy of the row's item, or a copy of such a copy, the folder has
    not taken up yet: the row keeps naming its item at its own version, and the marker records
    the copy's id and version, so a run that finds the folder edited again judges the edit
    against that content (`_copy_of`); `wrote`, the hash of the copy's SKILL.md about to be
    written into the folder (`_fork`), goes with it. None (formatting, or a rejected proposal):
    the folder's content went nowhere, and the marker the row had is kept."""
    listed = row._replace(hash=hashes[SKILL_FILE], files=dict(hashes))
    key = _copy_key(rows.repo_id, rows.checkout, row.folder)
    with db.transaction(conn):
        copy = None  # type: Optional[_Copy]
        if to is None:
            copy = _copy_of(conn, rows, row)
        elif to.id == row.item_id:
            listed = listed._replace(version=to.version)
        else:
            copy = (to.id, to.version)
        rows.put(listed)
        if copy is None:
            conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            mark = {"of": listed.item_id, "item": copy[0], "version": copy[1],
                    "files": listed.files}  # type: Dict[str, object]
            if wrote is not None:
                mark["wrote"] = wrote
            db.meta_set(conn, key, json.dumps(mark, sort_keys=True))


def _import_into(conn: sqlite3.Connection, repo_id: str, stored: Item, description: str,
                 body: str, files: Mapping[str, str], confirming: bool) -> None:
    """Store an edit as the skill's new content, inside the caller's transaction: `confirmed`
    with one more confirmation when `confirming`, else `unconfirmed`; the previous version is
    archived. `stored` is refreshed, version included."""
    before = dataclasses.replace(stored, files=dict(stored.files))
    stored.description, stored.body, stored.files = description, body, dict(files)
    stored.status = "confirmed" if confirming else "unconfirmed"
    now = time.time()
    items.put(conn, stored)
    if confirming:
        items.bump(conn, stored.id, confirmations=1)
    if before.status != stored.status:
        items.record_change(conn, stored.id, None, "status:" + stored.status, now)
    items.record_change(conn, stored.id, repo_id, "user-edit", now)
    items.queue_files(conn, stored, before if stored.version != before.version else None)


def _fork_into(conn: sqlite3.Connection, repo_id: str, current: Item, description: str,
               body: str, files: Mapping[str, str], confirming: bool) -> Item:
    """Store an edit as the repository's own copy of `current`, inside the caller's
    transaction, and tombstone the original for the repository; the copy is returned."""
    now = time.time()
    fork = Item(
        id=items.new_id("skill"), kind="skill",
        status="confirmed" if confirming else "unconfirmed", user_scope=False,
        repos=[repo_id], requirements=list(current.requirements), origin_repo=repo_id,
        title=current.title, name=current.name, description=description, body=body, files=dict(files),
        created=now, updated=now, forked_from=current.id)
    items.put(conn, fork)
    if confirming:
        items.bump(conn, fork.id, confirmations=1)
    items.record_change(conn, fork.id, repo_id, "user-edit", now)
    items.queue_files(conn, fork)
    items.tombstone(conn, current, repo_id)
    return fork


PROPOSAL_DECIDED = "proposal-decided"


class ProposalRefused(Exception):
    """A proposal that cannot be accepted or rejected; `code` is a fixed reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _target_problem(conn: sqlite3.Connection, repo_id: str, stored: Optional[Item],
                    version: int) -> Optional[str]:
    """Why an edit merged against `version` of a skill can no longer go to it (`stored`, read
    now), else None: the skill is gone, out of the repository's scope, or at another version
    (`store-changed`)."""
    if (stored is None or stored.status not in items.LIVE or stored.kind != "skill"
            or not stored.created_by_claudalyst):
        return "no-target"
    if not any(i.id == stored.id for i in items.in_scope(conn, repo_id, "skill")):
        return "not-in-scope"
    if stored.version != version:
        return "store-changed"
    return None


def _proposal_problem(conn: sqlite3.Connection, p: db.Proposal, stored: Optional[Item],
                      home: str) -> Optional[str]:
    """Why the proposal can no longer be accepted, else None: the skill is gone, out of the
    repository's scope or changed since (`_target_problem`), or the content fails the checks
    an import passes."""
    problem = _target_problem(conn, p.repo_id, stored, p.version)
    if problem is not None:
        return problem
    if not all(safe_relative_path(rel) for rel in p.files):
        return "bad-path"
    try:
        for text in [p.description, p.body] + [t for pair in p.files.items() for t in pair]:
            _scan(text, home)
    except _Reject as rejected:
        return rejected.reason
    problem = check_skill_content(p.description, p.body, p.files)
    return None if problem is None else problem.reason or "invalid"


def _held_rows(conn: sqlite3.Connection, p: db.Proposal) -> Tuple[Optional[Rows], Optional[Row]]:
    """The rows of the proposal's checkout and the folder's `done` row, when it still names the
    proposal's item, or an original that item is a copy of (`_line`: a folder the copy has not
    taken up yet, which `adopt` judges as the copy's)."""
    if p.root is None:
        return None, None
    rows = Rows(conn, p.repo_id, p.root)
    row = rows.get(DONE, p.folder) if rows.checkout == p.checkout else None
    if row is not None and row.item_id != p.item_id:
        item = items.get(conn, p.item_id)
        if item is None or _line(conn, item, row.item_id) is None:
            row = None
    return rows, row


def _list_disk(conn: sqlite3.Connection, p: db.Proposal, accepted: Optional[Item] = None) -> None:
    """Record the folder as the proposal read it, so the checkout's next sync replaces it: with
    the stored version (rejected), or with `accepted`, the item the edit went to (the skill
    itself or a copy: `_record_read`)."""
    rows, row = _held_rows(conn, p)
    if rows is not None and row is not None and SKILL_FILE in p.hashes:
        _record_read(conn, rows, row, p.hashes, accepted)


class Accepted(str):
    """The id of the item an accepted proposal went to. `files_pending`: the accept committed,
    but writing the store's files then failed (a busy store, say); the work stays queued for
    the next sync."""

    files_pending = False

    def __new__(cls, target: str, files_pending: bool = False) -> "Accepted":
        made = super().__new__(cls, target)
        made.files_pending = files_pending
        return made


def accept_proposal(conn: sqlite3.Connection, paths: StorePaths, proposal_id: str, cfg: Config,
                    home: str) -> Accepted:
    """Import a proposal as the person's edit, confirmed, and drop it; the id of the item the
    edit went to is returned (`Accepted`). Once the import is committed the accept has
    succeeded: when writing the store's files then fails, the work stays queued for the next
    sync and the result is `files_pending`. The person's own accept is marked seen
    (`db.review_mark_set`) in its transaction, unless an earlier change was waiting.

    It is imported as a sync would import it under `cfg.shared_edits`: into the skill itself,
    or, for a skill that also lives elsewhere under `local`, as a copy for the proposal's
    repository (the original is tombstoned there). The proposal is read again, and the checks
    run, in the transaction that imports it, so a removal, a change of the skill or a decision
    on the proposal made meanwhile is seen. A proposal that fails them is dropped and
    `ProposalRefused` raised with the reason (`store-changed` when the skill's content changed
    since the edit was read); one already accepted or rejected is `proposal-decided`. A
    proposal that only confirms (the "not yet confirmed" line removed, no change of text) of a
    skill confirmed since is already satisfied: it is dropped and the folder recorded as read,
    with no copy made and no confirmation counted again. The checkout's next sync writes the
    folder from the store."""
    if db.proposal_get(conn, proposal_id) is None:
        raise ProposalRefused("unknown-id")
    target = ""
    with db.transaction(conn):
        p = _undecided(conn, proposal_id)
        mark, newest = db.review_mark(conn, p.item_id), db.newest_change(conn, p.item_id)
        stored = items.get(conn, p.item_id)
        code = _proposal_problem(conn, p, stored, home)
        if code is None:
            assert stored is not None  # _proposal_problem refuses a missing skill
            if _satisfied(p, stored):
                _list_disk(conn, p, stored)
                target = stored.id
            else:
                target = _import_proposal(conn, p, stored, cfg)
            # The person's own accept is seen, as `review.confirm`'s is: the skill unless an
            # earlier change was still waiting, and any copy the accept made.
            for seen in {p.item_id, target} - (set() if newest <= mark else {p.item_id}):
                db.review_mark_set(conn, seen, db.newest_change(conn, seen))
        db.proposal_drop(conn, p.id)
    if code is not None:
        log(paths, "edit-proposal-dropped", item=p.item_id, proposal=p.id, reason=code)
        raise ProposalRefused(code)
    log(paths, "edit-accepted", repo=p.repo_id, item=p.item_id, target=target, proposal=p.id)
    try:
        items.do_files(conn, paths, [target])
    except (OSError, ValueError, sqlite3.Error) as exc:
        # The accept is committed; its store files stay queued for the next sync (a busy store
        # included: the piece's own transaction rolled back, so its work is still recorded).
        log(paths, "edit-files-failed", item=target, error=type(exc).__name__)
        return Accepted(target, files_pending=True)
    return Accepted(target)


def _satisfied(p: db.Proposal, stored: Item) -> bool:
    """True for a proposal that only confirms a skill no longer unconfirmed."""
    return p.confirms and stored.status != "unconfirmed" and (
        p.description, p.body, p.files) == (stored.description, stored.body, stored.files)


def reject_proposal(conn: sqlite3.Connection, paths: StorePaths, proposal_id: str) -> None:
    """Drop a proposal; the checkout's next sync writes the stored version into its folder.

    The proposal is read again and dropped in one transaction: one accepted or rejected
    meanwhile is `proposal-decided`, and nothing is written."""
    if db.proposal_get(conn, proposal_id) is None:
        raise ProposalRefused("unknown-id")
    with db.transaction(conn):
        p = _undecided(conn, proposal_id)
        _list_disk(conn, p)
        db.proposal_drop(conn, p.id)
    log(paths, "edit-rejected-by-person", repo=p.repo_id, item=p.item_id, proposal=p.id)


def _undecided(conn: sqlite3.Connection, proposal_id: str) -> db.Proposal:
    """The proposal, read inside the caller's transaction; `proposal-decided` when it was
    accepted or rejected since the caller first found it."""
    p = db.proposal_get(conn, proposal_id)
    if p is None:
        raise ProposalRefused(PROPOSAL_DECIDED)
    return p


def _import_proposal(conn: sqlite3.Connection, p: db.Proposal, stored: Item, cfg: Config) -> str:
    """Import the proposal inside the caller's transaction (`accept_proposal`); the id of the
    item it went to."""
    if cfg.shared_edits != "global" and _lives_elsewhere(stored, p.repo_id):
        fork = _fork_into(conn, p.repo_id, stored, p.description, p.body, p.files, True)
        # The row keeps naming the original, marked as the copy's content: the next sync
        # replaces the folder with the copy, and a further edit of it is judged against it.
        _list_disk(conn, p, fork)
        return fork.id
    _import_into(conn, p.repo_id, stored, p.description, p.body, p.files, True)
    # The folder is recorded as the proposal read it, as the accepted content: the next sync
    # writes it from the store, and a further edit of it is judged against that content.
    _list_disk(conn, p, stored)
    return stored.id


_VERIFIED, _EMPTY, _OTHER = "verified", "empty", "other"


def _state(skills: Dir, folder: str, row: Row, st: "os.stat_result") -> str:
    """What is at a recorded folder name: a plain folder whose SKILL.md carries the recorded id
    (`verified`), an empty plain folder (`empty`), or anything else (`other`)."""
    if not stat.S_ISDIR(st.st_mode):
        return _OTHER
    try:
        fdir = skills.child(folder)
    except Unsafe:
        return _OTHER
    if fdir is None:
        return _OTHER
    with fdir:
        if not fdir.listdir():
            return _EMPTY
        data = fdir.read(SKILL_FILE)
    parsed = None if data is None else parse_skill_md(data.decode("utf-8", "replace"))
    return _VERIFIED if parsed is not None and parsed.item_id == row.item_id else _OTHER


def _moved(conn: sqlite3.Connection, desired: Mapping[str, Item], item_id: str
           ) -> Optional[Item]:
    """The skill desired under another folder name (the prefix changed, or the skill was
    renamed, perhaps with another skill now desired under the old name) that is the row's
    item, or a copy of it (`_line`); None when there is none. A
    folder holding a pending proposal is judged as that skill's, so the proposal and the
    folder's row are carried over, and an edit in the folder now desired waits for the decision
    (`_propose`); apply removes it once nothing in it waits for a decision."""
    found = next((i for i in desired.values() if i.id == item_id), None)
    if found is None:
        found = next((i for i in desired.values() if _line(conn, i, item_id) is not None), None)
    return found


def _plain_folder(name: str) -> bool:
    return "/" not in name and safe_relative_path(name)


def detect(conn: sqlite3.Connection, paths: StorePaths, repo_id: str, root: str,
           skills: Optional[Dir], desired: Mapping[str, Item], blocked: AbstractSet[str],
           settled_foreign: AbstractSet[str], home: Path,
           cfg: Optional[Config] = None) -> Detected:
    """Find the user's edits and deletions among the checkout's `done` rows and act on them.

    `root` is the checkout's root, `skills` its open skills folder (None when there is none),
    `desired` maps folder to the skill apply would write there, `blocked` names the folders
    settle could not settle, and `settled_foreign` those it reported `foreign-file` this run:
    their edits are judged on the next run. A folder that fails with OSError is listed in
    `failed` and left alone; folders whose deletion cannot be decided this run are listed in
    `deferred`. The store's file work left undone by an earlier write (`items.do_files`) is done
    first. `cfg` holds the edit settings; None reads the store's configuration file.
    `sqlite3.Error` escapes.
    """
    found = _Detector(conn, paths, repo_id, root, desired, str(home),
                      cfg if cfg is not None else load_config(paths.config))
    found.store_files(None)  # what an earlier write left undone
    done = {f: r for f, r in found.rows.by_state[DONE].items()
            if f not in blocked and _plain_folder(f)}
    if skills is None:
        # No skills folder, so nothing was desired at the start of the run: nothing to write
        # again, and the rows describe folders that are gone.
        for folder in sorted(done):
            found.rows.drop(folder, DONE)
        found.finish(set(blocked))
        return found.out
    missing = []  # type: List[str]
    proposed = {p.folder for p in db.proposals(conn, repo_id, found.rows.checkout)}
    skipped = set(blocked) | set(settled_foreign)  # type: Set[str]
    present = 0
    unknown = len(blocked)
    for folder, row in sorted(done.items()):
        try:
            st = skills.stat(folder)
            state = None if st is None else _state(skills, folder, row, st)
        except OSError as exc:
            found.out.failed.append((folder, exc))
            skipped.add(folder)
            unknown += 1
            continue
        if st is None:
            missing.append(folder)
            continue
        if state == _VERIFIED:
            present += 1
        elif state == _OTHER:
            unknown += 1
        item = desired.get(folder)
        if folder in proposed and (item is None or (
                item.id != row.item_id and _line(conn, item, row.item_id) is None)):
            # Not desired here any more, or desired for another skill that took the name.
            item = _moved(conn, desired, row.item_id)
        line = None if item is None or item.id == row.item_id else _line(conn, item, row.item_id)
        if item is None or (item.id != row.item_id and line is None) \
                or folder in settled_foreign or not stat.S_ISDIR(st.st_mode):
            continue
        try:
            fdir = skills.child(folder)
            if fdir is None:
                continue
            with fdir:
                if line is not None:
                    found.adopt(fdir, folder, row, item, line)
                else:
                    found.edit(fdir, folder, row, item)
        except Unsafe:
            skipped.add(folder)  # a link or a swapped path: apply reports it
        except OSError as exc:
            found.out.failed.append((folder, exc))
            skipped.add(folder)
    found.deletions(missing, present, unknown)
    skipped |= found.held  # a pause completed during the run: kept as a paused run keeps them
    found.finish(skipped)
    return found.out
