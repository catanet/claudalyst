"""Review of learned items: what changed, and the actions a person takes on it.

The review lists the items with changes the person has not seen (each item has a mark: the
newest change row it was reviewed through), grouped as the person thinks of them:
`user` rules ("applies everywhere"), each repository, and `skill:<name>` for rules tied to a
skill Claudalyst did not create. Stored text is untrusted on the way out, so every field is
cleaned to one line by the same function that cleans the session-start text. After the items
come the edits held for the person (`edits_confirm` `propose`), a page at a time; `proposal_text`
shows what one changes, and `accept` and `reject` take them.

Every write goes through `items`, so its revision rules and tombstone rules hold. A function
that needs a retry raises `items.Conflict`; `Refused` carries a fixed reason code for a request
that cannot be done.
"""

import dataclasses
import difflib
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import db, edits, items, upkeep
from .log import log
from .operations import PatchRule
from .paths import StorePaths
from .rules import NAME_LIMIT, TEXT_LIMIT, WHY_LIMIT, one_line
from .scrub import find_secret, has_home_path
from .config import Config
from .validate import (DESCRIPTION_MAX, WHY_MAX_CHARS, OpContext, Verdict, check_operation, check_skill_content,
                       format_warnings, has_line_break, item_scan_problem, name_taken, rule_text_problem)

LISTED_PREFIX = "review-listed:"  # meta key prefix: the ids a review printed, by receipt
RECEIPTS_KEY = "review-receipts"  # meta key: the receipts not yet used, oldest first
RECEIPTS_KEPT = 5
MAX_ITEMS = 60  # a review prints at most this many items ...
MAX_CHARS = 8000  # ... or about this many characters
USER_KEY = "user"
SKILL_PREFIX = "skill:"
USER_LABEL = "Applies everywhere"
LABEL_LIMIT = 120
NOTHING = "Nothing new to review."
FILES_PENDING = "files-pending"  # a committed save whose store files are queued for repair
SAVED_PREFIX = "save-committed:"  # meta key prefix: an item's last committed save, by item id
PROPOSALS_LABEL = "Proposed edits (proposal ID shows one; accept ID or reject ID)"
MAX_PROPOSALS = 20  # a review lists at most this many proposals
_DEFAULT_MAX_SKILLS = Config().max_skills_per_repo

_ID_SHAPE = re.compile(r"\A[rs]-[0-9a-f]{12}\Z")
_PROPOSAL_SHAPE = re.compile(r"\Ap-[0-9a-f]{12}\Z")
_RECEIPT_SHAPE = re.compile(r"\A[0-9a-f]{8}\Z")
_RULE_FIELDS = ("text", "why", "title", "description")
_SKILL_FIELDS = ("name", "description", "body", "title")


class Refused(Exception):
    """A request that cannot be done; `code` is a fixed reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class ReviewLine:
    item_id: str
    kind: str
    what: str
    why: str
    evidence: int
    confirmations: int
    contradictions: int
    status: str
    not_shown: bool
    stale: bool
    tied_to: Optional[str]
    not_shown_in: List[str] = dataclasses.field(default_factory=list)  # repositories left out
    title: str = ""
    held: bool = False  # a `user` rule held in its origin repository until confirmed


@dataclass
class ReviewGroup:
    key: str
    label: str
    lines: List[ReviewLine]


def valid_id(value: object) -> bool:
    """True for the shape of an item id, which is safe to use in a folder name."""
    return isinstance(value, str) and _ID_SHAPE.match(value) is not None


def valid_proposal_id(value: object) -> bool:
    """True for the shape of a proposal id (`edits_confirm` `propose`)."""
    return isinstance(value, str) and _PROPOSAL_SHAPE.match(value) is not None


@dataclass
class ProposalLine:
    """One held edit: the skill, the repository and checkout it was made in, and what it
    changes."""
    proposal_id: str
    item_id: str
    name: str
    repo: str
    changes: List[str]
    checkout: str = ""


def _checkout_label(p: db.Proposal) -> str:
    """A short name for the proposal's checkout: its folder's name and the start of its id."""
    short = one_line(p.checkout, NAME_LIMIT)[:6]
    base = os.path.basename((p.root or "").rstrip("/\\"))
    base = one_line(base, NAME_LIMIT)
    return "%s (%s)" % (base, short) if base else short


def _changes(p: db.Proposal, item: items.Item) -> List[str]:
    """The parts the proposal changes: `description`, `body`, `file <name>`, or `confirmation`
    for a removed "not yet confirmed" line."""
    changes = [n for n in ("description", "body") if getattr(p, n) != getattr(item, n)]
    changes += ["file " + one_line(rel, NAME_LIMIT)
                for rel in sorted(set(p.files) | set(item.files))
                if p.files.get(rel) != item.files.get(rel)]
    if p.confirms:
        changes.append("confirmation")
    return changes


def proposal_lines(conn: sqlite3.Connection, page_no: int = 1,
                   repo_id: Union[None, str, Sequence[str]] = None) -> Tuple[List[ProposalLine], int]:
    """The proposals of page `page_no` (MAX_PROPOSALS each, newest first), and how many older
    ones there are after it; with `repo_id`, those of that repository, or of any of several
    (a workspace and the repositories inside it)."""
    wanted = None if repo_id is None else {repo_id} if isinstance(repo_id, str) else set(repo_id)
    found = [p for p in db.proposals(conn) if wanted is None or p.repo_id in wanted]
    start = (max(page_no, 1) - 1) * MAX_PROPOSALS
    lines = []  # type: List[ProposalLine]
    for p in found[start:start + MAX_PROPOSALS]:
        item = items.get(conn, p.item_id)
        if item is None:
            continue
        lines.append(ProposalLine(p.id, item.id, one_line(item.name, NAME_LIMIT),
                                  _repo_label(conn, p.repo_id), _changes(p, item),
                                  _checkout_label(p)))
    return lines, max(len(found) - start - MAX_PROPOSALS, 0)


def render_proposals(lines: Sequence[ProposalLine], more: int = 0, page_no: int = 1) -> str:
    """The held edits as text: a heading and one line each."""
    out = ["## " + PROPOSALS_LABEL]
    for line in lines:
        where = one_line(line.repo, LABEL_LIMIT)
        if line.checkout:
            where += ", checkout " + one_line(line.checkout, LABEL_LIMIT)
        out.append("- %s skill %s (%s) in %s | changes %s" % (
            line.proposal_id, one_line(line.name, NAME_LIMIT), line.item_id, where,
            ", ".join(line.changes) or "nothing"))
    if more:
        out.append("(%d older proposals not shown; run review --page %d to see them.)"
                   % (more, page_no + 1))
    return "\n".join(out)


def _shown(line: str) -> str:
    """A line of stored text as printed: control and format characters dropped, tabs kept."""
    return "".join(ch for ch in line if ch == "\t" or unicodedata.category(ch)[0] != "C")


def _part_diff(label: str, stored: Optional[str], proposed: Optional[str]) -> List[str]:
    """The lines showing how one part changes: a unified diff of its lines, then a note for
    what a line diff cannot show (a file added or removed, a final newline added or removed,
    other line-ending changes). None means the part is absent."""
    old, new = stored or "", proposed or ""
    out = [_shown(line) for line in difflib.unified_diff(
        old.splitlines(), new.splitlines(), "stored " + label, "proposed " + label,
        lineterm="")]
    if stored is None:
        out.append("%s: added%s" % (label, "" if new else ", empty"))
    elif proposed is None:
        out.append("%s: removed%s" % (label, "" if old else ", it was empty"))
    elif old and new and old.endswith("\n") != new.endswith("\n"):
        out.append("%s: final newline %s" % (label, "added" if new.endswith("\n")
                                             else "removed"))
    elif not out:
        out.append("%s: line endings changed" % label)
    return out


def proposal_text(conn: sqlite3.Connection, proposal_id: str) -> str:
    """What a held edit changes, for the person to read: a heading line, then a unified diff
    of each part it changes against the stored skill, with a note for a change a line diff
    cannot show (`_part_diff`). Reads only; `Refused` `unknown-id` for
    an id that names no proposal, `no-target` when its skill is gone."""
    p = db.proposal_get(conn, proposal_id) if valid_proposal_id(proposal_id) else None
    if p is None:
        raise Refused("unknown-id")
    item = items.get(conn, p.item_id)
    if item is None:
        raise Refused("no-target")
    out = ["proposal %s: skill %s (%s) in %s, checkout %s" % (
        p.id, one_line(item.name, NAME_LIMIT), item.id, _repo_label(conn, p.repo_id),
        _checkout_label(p))]
    parts = [("description", item.description, p.description),
             ("body", item.body, p.body)]  # type: List[Tuple[str, Optional[str], Optional[str]]]
    parts += [("file " + rel, item.files.get(rel), p.files.get(rel))
              for rel in sorted(set(p.files) | set(item.files))]
    for name, stored, proposed in parts:
        if stored != proposed:
            out.extend(_part_diff(one_line(name, NAME_LIMIT), stored, proposed))
    if p.confirms:
        out.append("removes the \"not yet confirmed\" line")
    if len(out) == 1:
        out.append("no change")
    return "\n".join(out)


def _line(item: items.Item, not_shown_in: Sequence[str] = ()) -> ReviewLine:
    """The one-line view of an item; for a skill `what` is its name and `why` its description.
    `not_shown_in` names the repositories whose last session start left it out."""
    if item.kind == "skill":
        what, why = item.name, item.description
    else:
        what, why = item.text, item.why
    tied = one_line(item.tied_to, NAME_LIMIT).replace("`", "") if item.tied_to else None
    return ReviewLine(
        item_id=item.id, kind=item.kind, what=one_line(what, TEXT_LIMIT),
        why=one_line(why, WHY_LIMIT), evidence=item.evidence_count,
        confirmations=item.confirmations, contradictions=item.contradictions,
        status=item.status, not_shown=item.not_shown, stale=item.stale_flag,
        tied_to=tied or None, not_shown_in=[one_line(r, NAME_LIMIT) for r in not_shown_in],
        held=item.user_pending, title=one_line(item.title, TEXT_LIMIT))


def _repo_label(conn: sqlite3.Connection, repo_id: str) -> str:
    row = db.repo_get(conn, repo_id)
    return one_line(row.identity if row is not None and row.identity else repo_id, LABEL_LIMIT)


def _group_of(conn: sqlite3.Connection, item: items.Item,
              labels: Dict[str, str]) -> List[str]:
    """The group keys an item is listed under; remembers each group's label. A rule tied to
    a skill is grouped by repository and skill."""
    if item.user_scope:
        labels.setdefault(USER_KEY, USER_LABEL)
        return [USER_KEY]
    name = one_line(item.tied_to, NAME_LIMIT).replace("`", "") if item.tied_to else ""
    keys = []  # type: List[str]
    for repo_id in item.repos or [item.origin_repo]:
        repo_key = one_line(repo_id, NAME_LIMIT)
        if repo_key not in labels:
            labels[repo_key] = _repo_label(conn, repo_id)
        if name:  # a skill's name is only unique within its repository
            key = "%s%s:%s" % (SKILL_PREFIX, repo_key, name)
            labels.setdefault(key, "Rules tied to skill %s (%s)" % (name, labels[repo_key]))
            keys.append(key)
        else:
            keys.append(repo_key)
    return keys


@dataclass
class Page:
    """One review: the groups printed, what to mark as reviewed, and how many items remain."""
    groups: List[ReviewGroup]
    listed: List[Tuple[str, int]]  # (item id, revision) of each item printed
    marks: List[Tuple[str, int]]  # (item id, newest change row) of each item printed
    more: int
    proposals: List[ProposalLine] = dataclasses.field(default_factory=list)
    proposals_more: int = 0
    proposals_page: int = 1


def _groups(conn: sqlite3.Connection, ids: Sequence[str],
            cache: Dict[str, items.Item]) -> List[ReviewGroup]:
    """The ids (newest change first) grouped; `cache` holds the items read."""
    grouped = {}  # type: Dict[str, List[ReviewLine]]
    labels = {}  # type: Dict[str, str]
    for item_id in ids:
        item = cache.get(item_id) or items.get(conn, item_id)
        if item is None:
            continue
        cache[item_id] = item
        line = _line(item, items.not_shown_in(conn, item_id))
        for key in _group_of(conn, item, labels):
            grouped.setdefault(key, []).append(line)
    # A group is as new as its first line, so the groups keep the order the items came in.
    rank = {n: i for i, n in enumerate(ids)}
    order = sorted(grouped, key=lambda k: (k != USER_KEY, rank[grouped[k][0].item_id], k))
    return [ReviewGroup(key=key, label=labels[key], lines=grouped[key]) for key in order]


def review_groups(conn: sqlite3.Connection) -> List[ReviewGroup]:
    """Every item with a change not yet reviewed, grouped, newest first.

    `user` comes first, then the other groups by their newest item. Within a group the item
    changed most recently comes first (by the order changes were committed, not their time).
    Removed and archived items are listed with their status.
    """
    return _groups(conn, [row["item_id"] for row in db.review_pending(conn)], {})


def page(conn: sqlite3.Connection, max_items: Optional[int] = None,
         max_chars: Optional[int] = None, proposals_page: int = 1) -> Page:
    """The newest unreviewed items that fit in `max_items` and `max_chars`, with the rest counted,
    and page `proposals_page` of the held edits (`proposal_lines`).

    The characters counted are those of `render_page`, its last line included, though a page
    always holds at least one item.
    """
    max_items = MAX_ITEMS if max_items is None else max_items
    max_chars = MAX_CHARS if max_chars is None else max_chars
    pending = [(row["item_id"], row["newest"]) for row in db.review_pending(conn)]
    held, held_more = proposal_lines(conn, proposals_page)
    cache = {}  # type: Dict[str, items.Item]
    take = min(len(pending), max(max_items, 1))
    while True:
        groups = _groups(conn, [n for n, _ in pending[:take]], cache)
        pg = Page(groups=groups, listed=[], marks=pending[:take], more=len(pending) - take,
                  proposals=held, proposals_more=held_more, proposals_page=proposals_page)
        if take <= 1 or len(render_page(pg)) <= max_chars:
            break
        take -= 1
    pg.listed = [(n, cache[n].revision) for n, _ in pending[:take] if n in cache]
    return pg


def _flags(line: ReviewLine) -> str:
    parts = ["evidence %d" % line.evidence, "confirmed %d" % line.confirmations,
             "contradicted %d" % line.contradictions]
    if line.not_shown_in:
        parts.append("not shown in %s: no room in the budget" % ", ".join(
            one_line(r, NAME_LIMIT) for r in line.not_shown_in))
    elif line.not_shown:
        parts.append("not shown: no room in the budget")
    if line.held:
        parts.append("applies everywhere once confirmed")
    if line.stale:
        parts.append("flagged as stale")
    return ", ".join(parts)


def render(groups: Sequence[ReviewGroup]) -> str:
    """Plain text for a person to read: a heading per group and one line per item."""
    if not groups:
        return NOTHING
    out = []  # type: List[str]
    for group in groups:
        key = one_line(group.key, LABEL_LIMIT)
        head = "## " + one_line(group.label, LABEL_LIMIT)
        if key != USER_KEY and not key.startswith(SKILL_PREFIX):
            head += " [%s]" % key
        out.append(head)
        for line in group.lines:
            what = one_line(line.what, TEXT_LIMIT)
            why = one_line(line.why, WHY_LIMIT)
            kind = "skill " if line.kind == "skill" else ""
            text = "- %s [%s] %s%s" % (one_line(line.item_id, NAME_LIMIT),
                                       one_line(line.status, NAME_LIMIT), kind, what)
            if line.title:
                text += " [" + line.title + "]"
            if why:
                text += " (%s)" % why
            out.append(text + " | " + _flags(line))
    return "\n".join(out)


def render_page(pg: Page) -> str:
    """The page as text, then the held edits, with a last line saying how many unreviewed items
    it left out."""
    text = render(pg.groups) if pg.groups or not pg.proposals else ""
    if pg.proposals:
        text = "\n".join(t for t in (text, render_proposals(pg.proposals, pg.proposals_more,
                                                                pg.proposals_page))
                         if t)
    if pg.more:
        text += "\n(%d more items not shown; run review again to see them.)" % pg.more
    return text


def _receipts(conn: sqlite3.Connection) -> List[str]:
    try:
        data = json.loads(db.meta_get(conn, RECEIPTS_KEY) or "[]")
    except ValueError:
        return []
    return [r for r in data if isinstance(r, str) and _RECEIPT_SHAPE.match(r)] \
        if isinstance(data, list) else []


def _set_receipts(conn: sqlite3.Connection, receipts: List[str]) -> None:
    db.meta_set(conn, RECEIPTS_KEY, json.dumps(receipts))


def mark_seen(conn: sqlite3.Connection, item_ids: Sequence[str]) -> None:
    with db.transaction(conn):
        for item_id in item_ids:
            db.review_mark_set(conn, item_id, db.newest_change(conn, item_id))


def commit_review(conn: sqlite3.Connection, pg: Page) -> str:
    """Record that the page was printed: mark its items as reviewed and remember them under a
    new receipt, which is returned.

    `confirm --all` with that receipt later confirms those items, but only if they are still at
    the revision printed. The last RECEIPTS_KEPT receipts not yet used are kept.
    """
    receipt = secrets.token_hex(4)
    with db.transaction(conn):
        for item_id, newest in pg.marks:
            db.review_mark_set(conn, item_id, newest)
        kept = _receipts(conn) + [receipt]
        for old in kept[:-RECEIPTS_KEPT]:
            conn.execute("DELETE FROM meta WHERE key = ?", (LISTED_PREFIX + old,))
        db.meta_set(conn, LISTED_PREFIX + receipt,
                    json.dumps([list(pair) for pair in pg.listed]))
        _set_receipts(conn, kept[-RECEIPTS_KEPT:])
    return receipt


def listed(conn: sqlite3.Connection, receipt: Optional[str] = None) -> List[Tuple[str, int]]:
    """The (id, revision) pairs the review with this receipt printed; without one, those of
    every receipt not yet used, oldest first."""
    pairs = []  # type: List[Tuple[str, int]]
    for key in _receipts(conn) if receipt is None else [receipt]:
        try:
            data = json.loads(db.meta_get(conn, LISTED_PREFIX + key) or "[]")
        except ValueError:
            continue
        for entry in data if isinstance(data, list) else []:
            if (isinstance(entry, list) and len(entry) == 2 and valid_id(entry[0])
                    and isinstance(entry[1], int)):
                pairs.append((entry[0], entry[1]))
    return pairs


def _page_of(conn: sqlite3.Connection,
             receipt: Optional[str]) -> Tuple[Optional[str], List[Tuple[str, int]]]:
    """The receipt to use and the page it printed, nothing consumed yet. Without a receipt, the
    one review printed since the last `confirm --all`, if there is exactly one; none gives no
    receipt and an empty page, several `receipt-needed`. A receipt not kept is
    `unknown-receipt`."""
    kept = _receipts(conn)
    if receipt is None:
        if len(kept) > 1:
            raise Refused("receipt-needed")
        if not kept:
            return None, []
        receipt = kept[0]
    if receipt not in kept:
        raise Refused("unknown-receipt")
    return receipt, listed(conn, receipt)


def _spend_receipt(conn: sqlite3.Connection, receipt: str) -> None:
    """Use the receipt up, once every item of its page has been handled."""
    with db.transaction(conn):
        conn.execute("DELETE FROM meta WHERE key = ?", (LISTED_PREFIX + receipt,))
        _set_receipts(conn, [r for r in _receipts(conn) if r != receipt])


def _existing(conn: sqlite3.Connection, item_id: str) -> items.Item:
    item = items.get(conn, item_id) if valid_id(item_id) else None
    if item is None:
        raise Refused("unknown-id")
    return item


def _own_mark(conn: sqlite3.Connection, item_id: str) -> Tuple[int, int]:
    """The item's mark and its newest change row, read before a write of the person's own."""
    return db.review_mark(conn, item_id), db.newest_change(conn, item_id)


def _mark_own(conn: sqlite3.Connection, item_id: str, before: Tuple[int, int]) -> None:
    """Mark the person's own change rows as reviewed, unless something newer was waiting.

    Only an item that had no unseen change before the write is marked through its newest
    row; otherwise the mark stays, and the item is listed again with that earlier change.
    """
    mark, newest = before
    if newest <= mark:
        db.review_mark_set(conn, item_id, db.newest_change(conn, item_id))


def confirm(conn: sqlite3.Connection, ids: Optional[List[str]],
            done: Optional[List[str]] = None,
            skipped: Optional[List[Tuple[str, str]]] = None,
            receipt: Optional[str] = None, paths: Optional[StorePaths] = None) -> List[str]:
    """Confirm the named live items, or those the review with `receipt` printed and nothing
    changed since (`ids` None; without a receipt, the one review printed since the last such
    call, see `_page_of`).

    A `user` rule held in its origin repository until earned becomes live everywhere
    (`items.promote_pending`). Each item is read again inside its write transaction and
    skipped, with a reason, when it is no longer unconfirmed (`not-unconfirmed`) or, for the review's items, no longer at the
    revision printed (`changed`). Named items are all checked before any is changed.
    The receipt is used up only after every item has been handled, so a failure part way leaves
    the rest confirmable by the same receipt (already confirmed ones are then skipped).
    Returns the ids changed by this call; each is also appended to `done` as it happens, and
    each skip to `skipped`, so a caller keeps them if a later one fails. The status change
    queues the store's copy of a skill; with `paths` it is written after (`_files`), else the
    next sync writes it.
    """
    wanted = []  # type: List[Tuple[str, Optional[int]]]
    spend = None  # type: Optional[str]
    if ids is None:
        spend, page_pairs = _page_of(conn, receipt)
        wanted = [(n, r) for n, r in page_pairs]
    else:
        targets = [_existing(conn, n) for n in dict.fromkeys(ids)]
        if any(i.status not in items.LIVE for i in targets):
            raise Refused("not-live")
        wanted = [(i.id, None) for i in targets if i.status == "unconfirmed"]
    changed = []  # type: List[str]
    for item_id, revision in wanted:
        with db.transaction(conn):
            item = items.get(conn, item_id)
            reason = None
            if item is None or item.status != "unconfirmed":
                reason = "not-unconfirmed"
            elif revision is not None and item.revision != revision:
                reason = "changed"
            if reason is not None:
                if skipped is not None:
                    skipped.append((item_id, reason))
                continue
            before = _own_mark(conn, item_id)
            items.set_status(conn, item_id, "confirmed")
            items.promote_pending(conn, item_id)
            _mark_own(conn, item_id, before)
        changed.append(item_id)
        if done is not None:
            done.append(item_id)
    if spend is not None:
        _spend_receipt(conn, spend)
    if paths is not None:
        _files(conn, paths, changed)
    return changed


def _files(conn: sqlite3.Connection, paths: StorePaths, item_ids: List[str]) -> None:
    """Do the store file work the items' changes queued; a failure is logged, and the work left
    stays queued for the next sync."""
    try:
        items.do_files(conn, paths, item_ids)
    except (OSError, ValueError, sqlite3.Error) as exc:  # a busy store too: the change committed
        log(paths, "files-failed", error=type(exc).__name__)


def _in_scope(conn: sqlite3.Connection, item: items.Item, repo_id: str) -> bool:
    return any(i.id == item.id for i in items.in_scope(conn, repo_id, statuses=(item.status,)))


def scope_repos(conn: sqlite3.Connection, item: items.Item) -> List[str]:
    """The repositories whose scope holds the item.

    A repository-scoped item has its own repositories. A `user` item is in every known
    repository (its origin first) that it is not tombstoned for.
    """
    if item.user_scope:
        candidates = [item.origin_repo] + db.repo_ids(conn)
    else:
        candidates = list(item.repos)
    return [r for r in dict.fromkeys(c for c in candidates if c) if _in_scope(conn, item, r)]


def check_remove(conn: sqlite3.Connection, item_id: str,
                 repo_id: Optional[str]) -> Optional[str]:
    """The reason `remove` would be refused, or None."""
    item = items.get(conn, item_id)
    if item is None:
        return "unknown-id"
    if repo_id is not None and not _in_scope(conn, item, repo_id):
        return "not-in-scope"
    return None


def _returns_to(conn: sqlite3.Connection, item: items.Item, repo_id: Optional[str]) -> List[str]:
    """The repositories a restore brings the item back into."""
    if repo_id is not None:
        return [repo_id]
    candidates = db.repo_ids(conn) if item.user_scope else list(item.repos)
    return [r for r in dict.fromkeys(candidates)
            if not any(t.item_id == item.id and t.repo_id == r
                       for t in items.tombstones_for(conn, r))]


def _fit_problem(conn: sqlite3.Connection, item: items.Item, repos: Sequence[str],
                 max_skills: int) -> Optional[str]:
    """Why an item coming back does not fit a repository it returns to, else None: for a skill,
    another live skill of its name is in scope there (`name-taken`), or the repository is full
    (`skill-cap`); for any item, another item's tombstone there records its lesson
    (`tombstoned`, `items.tombstoned_by_another`)."""
    for repo_id in repos:
        if item.kind == "skill":
            others = [i for i in items.in_scope(conn, repo_id, "skill") if i.id != item.id]
            if name_taken(item.name, others):
                return "name-taken"
            if item.created_by_claudalyst and \
                    sum(1 for i in others if i.created_by_claudalyst) >= max_skills:
                return "skill-cap"
        if items.tombstoned_by_another(conn, item, repo_id):
            return "tombstoned"
    return None


def _undo_problem(conn: sqlite3.Connection, item_ids: Sequence[str],
                  max_skills: int) -> Optional[str]:
    """Why the state an undone merge left does not hold, else None: `_fit_problem` for the kept
    item and every item brought back, in each repository whose scope holds it now."""
    for item_id in item_ids:
        item = items.get(conn, item_id)
        if item is not None and item.status in items.LIVE:
            problem = _fit_problem(conn, item, scope_repos(conn, item), max_skills)
            if problem is not None:
                return problem
    return None


def check_restore(conn: sqlite3.Connection, item_id: str, repo_id: Optional[str],
                  max_skills: int = _DEFAULT_MAX_SKILLS) -> Optional[str]:
    """The reason `restore` would be refused, or None.

    An item is refused when it would come back into a repository where another item's
    tombstone records its lesson; a skill also when a live skill of its name is in scope there,
    or the repository already holds `max_skills` live Claudalyst skills (`_fit_problem`)."""
    item = items.get(conn, item_id)
    if item is None:
        return "unknown-id"
    if repo_id is None:
        found = item.status in ("removed", "archived")
    else:
        found = any(t.item_id == item_id and t.repo_id == repo_id
                    for t in items.tombstones_for(conn, repo_id))
    if not found:
        return "not-removed"
    return _fit_problem(conn, item, _returns_to(conn, item, repo_id), max_skills)


def remove(conn: sqlite3.Connection, paths: StorePaths, item_id: str,
           repo_id: Optional[str]) -> None:
    """Tombstone the item everywhere, or only for `repo_id`, so it is never learned again. The
    person's own removal is seen (`_mark_own`)."""
    code = check_remove(conn, item_id, repo_id)
    if code is not None:
        raise Refused(code)
    with db.transaction(conn):
        before = _own_mark(conn, item_id)
        items.tombstone(conn, _existing(conn, item_id), repo_id)
        _mark_own(conn, item_id, before)
    log(paths, "item-removed", item=item_id, repo=repo_id)


@dataclass
class Restored:
    """What `restore` brought back besides the named item."""
    also: List[str]  # other items of an undone merge
    left_in_place: Optional[str] = None  # kept item of a merge that could not be undone


def _restore_in(conn: sqlite3.Connection, item_id: str, repo_id: Optional[str],
                max_skills: int) -> Tuple[Optional[Tuple[int, str]], List[str], Optional[str]]:
    """The writes and checks of `restore`, inside the caller's transaction: (the merge found,
    the absorbed items it brought back, the kept item of a merge left in place). `Refused` is
    raised after a failed check; the caller's transaction then rolls back."""
    restored = []  # type: List[str]
    left = None  # type: Optional[str]
    merge = upkeep.open_merge_of(conn, item_id) if repo_id is None else None
    if merge is not None:
        try:
            restored = upkeep.undo_merge(conn, merge[0])
        except upkeep.MergeChanged:
            left = merge[1]
        else:
            code = _undo_problem(conn, [merge[1]] + restored, max_skills)
            if code is not None:
                raise Refused(code)
    if merge is None or left is not None:
        code = check_restore(conn, item_id, repo_id, max_skills)
        if code is not None:
            raise Refused(code)
        if merge is None:
            items.restore(conn, item_id, repo_id)
        else:
            upkeep.restore_absorbed(conn, merge[0], item_id)
    return merge, restored, left


def _merge_members(conn: sqlite3.Connection, item_id: str) -> List[str]:
    """The kept and absorbed items of the open merge that archived this item; [] for none."""
    merge = upkeep.open_merge_of(conn, item_id)
    row = db.merge_get(conn, merge[0]) if merge is not None else None
    if merge is None or row is None:
        return []
    return [merge[1]] + [str(entry["id"]) for entry in json.loads(row["absorbed"])]


class _Trial(Exception):
    """Raised at the end of a trial run so its transaction rolls back."""


def check_restores(conn: sqlite3.Connection, item_ids: Sequence[str], repo_id: Optional[str],
                   max_skills: int = _DEFAULT_MAX_SKILLS) -> Optional[str]:
    """The reason `restore` of these ids, one after another, would be refused, or None.

    Every restore runs as `restore` runs it (a merge undo is judged by the state after the
    undo), each on the state the ones before it left, inside one transaction that is always
    rolled back, so nothing changes. An id an earlier undo already brought back is skipped.
    It cannot run inside an open transaction, which the trial would join."""
    if conn.in_transaction:
        raise RuntimeError("check_restores needs its own transaction")
    code = None  # type: Optional[str]
    try:
        with db.transaction(conn):
            back = set()  # type: Set[str]
            for item_id in item_ids:
                if item_id in back:
                    continue
                try:
                    merge, restored, _left = _restore_in(conn, item_id, repo_id, max_skills)
                except Refused as exc:
                    code = exc.code
                    break
                back.update(restored if merge is not None else [])
            raise _Trial()
    except _Trial:
        pass
    return code


def restore(conn: sqlite3.Connection, paths: StorePaths, item_id: str,
            repo_id: Optional[str], max_skills: int = _DEFAULT_MAX_SKILLS, *,
            expected_revision: Optional[int] = None) -> Restored:
    """Lift the tombstone for the same scope it was made for, or revive an archived item.

    When the caller supplies the displayed revision, the same removal must still exist.
    An item that a merge absorbed is revived by undoing the whole merge: the kept item and
    every absorbed item go back to their state before it, and that state is checked as a whole
    (`_undo_problem`: names, the cap and tombstones for each of them in every repository it
    then lives in); a failed check is `Refused` and nothing changes. When the kept item was
    changed since (`upkeep.MergeChanged`), the named item alone goes back after the checks of
    `check_restore`, and the merge stays in place (`left_in_place` names the kept item). Each
    path, checks included, is one transaction. The store files the restore queued are written
    after it commits; a failure there is logged, and they stay queued for the next sync. The
    person's own restore is seen (`_mark_own`): the named item and, when a merge is undone,
    each item of the merge."""
    with db.transaction(conn):
        before = {i: _own_mark(conn, i) for i in [item_id] + (
            _merge_members(conn, item_id) if repo_id is None else [])}
        if expected_revision is not None and conn.execute(
                "SELECT 1 FROM items JOIN tombstones ON items.id=tombstones.item_id "
                "WHERE items.id=? AND items.revision=? AND tombstones.repo_id IS ?",
                (item_id, expected_revision, repo_id)).fetchone() is None:
            raise Refused("stale")
        merge, restored, left = _restore_in(conn, item_id, repo_id, max_skills)
        for member, mark in before.items():
            _mark_own(conn, member, mark)
    _files(conn, paths, [item_id] + ([merge[1]] + restored if merge is not None else []))
    if merge is None:
        log(paths, "item-restored", item=item_id, repo=repo_id)
        return Restored([])
    if left is not None:
        log(paths, "merge-left-in-place", item=item_id, merge=merge[0])
        return Restored([], left)
    log(paths, "merge-undone", item=item_id, merge=merge[0], restored=len(restored))
    return Restored([i for i in restored if i != item_id])


def accept(conn: sqlite3.Connection, paths: StorePaths, proposal_id: str, cfg: Config,
           home: str) -> edits.Accepted:
    """Accept a held edit (`edits.accept_proposal`); the id of the item it went to. Once the
    accept is committed it has succeeded: when writing the store's files then fails, the result
    is `files_pending` (`FILES_PENDING` for the person) and the work stays queued for the next
    sync."""
    if not valid_proposal_id(proposal_id):
        raise Refused("unknown-id")
    try:
        return edits.accept_proposal(conn, paths, proposal_id, cfg, home)
    except edits.ProposalRefused as exc:
        raise Refused(exc.code)


def reject(conn: sqlite3.Connection, paths: StorePaths, proposal_id: str) -> None:
    """Reject a held edit (`edits.reject_proposal`)."""
    if not valid_proposal_id(proposal_id):
        raise Refused("unknown-id")
    try:
        edits.reject_proposal(conn, paths, proposal_id)
    except edits.ProposalRefused as exc:
        raise Refused(exc.code)


def edit_fields(item: items.Item) -> Dict[str, Any]:
    """The fields a person may correct, plus the fixed skill name and file names.

    `revision` is the stored revision they were read at; `save` refuses a file read at another.
    """
    if item.kind == "skill":
        return {"name": item.name, "title": item.title, "description": item.description, "body": item.body,
                "files": sorted(item.files), "revision": item.revision}
    return {"title": item.title, "description": item.description, "text": item.text,
            "why": item.why, "revision": item.revision}


def _field_problem(item: items.Item, fields: Mapping[str, Any]) -> Optional[Verdict]:
    """A verdict for fields that do not have the shape `edit_fields` prints, else None."""
    names = _SKILL_FIELDS if item.kind == "skill" else _RULE_FIELDS
    optional = {"files"} if item.kind == "skill" else set()
    keys = set(fields)
    if not set(names) | {"revision"} <= keys or keys - set(names) - optional - {"revision"}:
        return Verdict(False, "bad-fields")
    if any(not isinstance(fields[n], str) for n in names):
        return Verdict(False, "bad-fields")
    revision = fields["revision"]
    if not isinstance(revision, int) or isinstance(revision, bool):
        return Verdict(False, "bad-fields")
    if revision != item.revision:
        return Verdict(False, "stale")
    if item.kind == "skill":
        if fields["name"] != item.name:
            return Verdict(False, "name-fixed")
        if "files" in fields and fields["files"] != sorted(item.files):
            return Verdict(False, "files-fixed")
    return None


def _request_digest(item: items.Item, fields: Mapping[str, Any], *, legacy: bool = False) -> str:
    """A digest of the contents a save requested: the editable fields, without the revision."""
    names = _SKILL_FIELDS if item.kind == "skill" else _RULE_FIELDS
    supplied = {n: fields[n] for n in names if n in fields}
    if "files" in fields and not legacy:
        # The file names are fixed and checked before a retry can succeed.
        supplied["files"] = sorted(item.files)
    data = json.dumps(list(supplied.values()) if legacy else supplied)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _record_save(conn: sqlite3.Connection, item_id: str, base: int, digest: str) -> None:
    """Inside the save's transaction: remember the request and the revision it left."""
    stored = items.get(conn, item_id)
    if stored is not None:
        db.meta_set(conn, SAVED_PREFIX + item_id, json.dumps(
            {"base": base, "digest": digest, "revision": stored.revision}))


def _already_saved(conn: sqlite3.Connection, item: items.Item,
                   fields: Mapping[str, Any]) -> bool:
    """True when this exact request, from this base revision, is the item's last committed
    save and nothing has changed the item since: a retry of a save that already succeeded."""
    try:
        record = json.loads(db.meta_get(conn, SAVED_PREFIX + item.id) or "null")
    except ValueError:
        return False
    if (not isinstance(record, dict) or record.get("base") != fields["revision"]
            or record.get("revision") != item.revision):
        return False
    if record.get("digest") == _request_digest(item, fields):
        return True
    # A value-only rule receipt with one optional field could mean title or description.
    if item.kind == "rule" and ("title" in fields) != ("description" in fields):
        return False
    return record.get("digest") == _request_digest(item, fields, legacy=True)


def _context_for(conn: sqlite3.Connection, ctx: OpContext, repo_id: str) -> OpContext:
    if repo_id == ctx.repo_id:
        return ctx
    row = db.repo_get(conn, repo_id)
    return dataclasses.replace(ctx, repo_id=repo_id, tags=list(row.tags) if row else [],
                               in_scope={i.id: i for i in items.in_scope(conn, repo_id)})


def _scan_problem(text: str, home: str) -> Optional[Verdict]:
    """A verdict when the text holds a secret or a home path, as written or folded."""
    folded = "".join(c for c in unicodedata.normalize("NFKC", text)
                     if unicodedata.category(c) != "Cf")
    for view in (text, folded):
        if find_secret(view) is not None:
            return Verdict(False, "secret")
        if has_home_path(view, home):
            return Verdict(False, "home-path")
    return None


def _why_problem(why: str, home: str) -> Optional[Verdict]:
    """The checks a rule's reason passes: no secret or home path, not empty, not long."""
    found = _scan_problem(why, home)
    if found is not None:
        return found
    if not why.strip():
        return Verdict(False, "empty")
    if len(why) > WHY_MAX_CHARS:
        return Verdict(False, "too-long", form=True)
    return None


def _check_rule(conn: sqlite3.Connection, item: items.Item, fields: Mapping[str, Any],
                ctx: OpContext) -> Verdict:
    changed = fields["title"] != item.title or fields["description"] != item.description
    if has_line_break(fields["title"]):
        return Verdict(False, "bad-text")
    if fields["description"] != item.description and (
            has_line_break(fields["description"]) or len(fields["description"]) > DESCRIPTION_MAX):
        return Verdict(False, "bad-description")
    if fields["text"] != item.text:
        changed = True
        op = PatchRule(candidate=0, id=item.id, old=item.text, new=fields["text"],
                       effect="confirms")
        repos = [ctx.repo_id] + [r for r in scope_repos(conn, item) if r != ctx.repo_id]
        for repo_id in repos:
            verdict = check_operation(op, _context_for(conn, ctx, repo_id))
            if not verdict.ok:
                return verdict
    if fields["why"] != item.why:
        changed = True
        problem = _why_problem(fields["why"], ctx.home)
        if problem is not None:
            return problem
    return Verdict(True) if changed else Verdict(False, "no-change")


def _check_skill(item: items.Item, fields: Mapping[str, Any], ctx: OpContext) -> Verdict:
    """The checks a changed skill passes: Claudalyst's own live skill, no secret or home path
    in a changed field, and the content checks on the new description and body, once."""
    if not item.created_by_claudalyst:
        return Verdict(False, "no-target")
    changed = [n for n in ("description", "body") if fields[n] != getattr(item, n)]
    if not changed and fields["title"] == item.title:
        return Verdict(False, "no-change")
    for name in changed:
        found = _scan_problem(fields[name], ctx.home)
        if found is not None:
            return found
    if changed:
        problem = check_skill_content(fields["description"], fields["body"], sorted(item.files))
        if problem is not None:
            return problem
    return Verdict(True)


def save(conn: sqlite3.Connection, paths: StorePaths, item_id: str,
         fields: Mapping[str, Any], ctx: OpContext) -> Verdict:
    """Replace an item's editable fields after the checks every write passes.

    On success the item has a new version and status `confirmed`, and one more confirmation; a
    `user` rule held in its origin repository becomes live everywhere.
    A rule's new text is checked in every repository of the item's scope, and checked again
    against the tombstones of that whole scope inside the write transaction
    (`validate.rule_text_problem`), so a removal landing in between is refused; the complete
    resulting item is scanned for secrets and home paths (`validate.item_scan_problem`), as
    every other write path scans it. `fields` carries the `revision` `edit_fields` printed; a
    different stored revision is `stale`, except a retry of the item's last committed save: the
    same requested contents from the same revision, with nothing changed since, succeeds again
    without writing and only replays the queued store files. `ctx` must describe a repository
    that holds the item and have been built from the stored item; if the item changed since,
    `items.Conflict` is raised and nothing is written. Once the change is committed the save has
    succeeded: when writing the store's files then fails, the work stays queued for the next sync and the
    verdict carries `files-pending` (`FILES_PENDING`).
    """
    item = items.get(conn, item_id) if valid_id(item_id) else None
    if item is None:
        return Verdict(False, "unknown-id")
    if item.status not in items.LIVE:
        return Verdict(False, "no-target")
    request = fields
    optional_metadata = ("title", "description") if item.kind == "rule" else ("title",)
    fields = {**{name: getattr(item, name) for name in optional_metadata}, **fields}
    problem = _field_problem(item, fields)
    if problem is not None and problem.reason == "stale" and _already_saved(conn, item, request):
        # A retry is still a request: it must be in scope, a target and shaped as a fresh one.
        if item_id not in ctx.in_scope:
            return Verdict(False, "not-in-scope")
        if item.kind == "skill" and not item.created_by_claudalyst:
            return Verdict(False, "no-target")
        if item.kind == "skill" and "files" in fields and fields["files"] != sorted(item.files):
            return Verdict(False, "files-fixed")
        return _saved_result(conn, paths, item)
    if problem is not None:
        return problem
    seen = ctx.in_scope.get(item_id)
    if seen is None:
        return Verdict(False, "not-in-scope")
    if seen.revision != item.revision:
        raise items.Conflict("item changed since it was read: %s" % item_id)
    verdict = (_check_skill(item, fields, ctx) if item.kind == "skill"
               else _check_rule(conn, item, fields, ctx))
    if not verdict.ok:
        return verdict
    names = _SKILL_FIELDS[1:] if item.kind == "skill" else _RULE_FIELDS
    found = item_scan_problem(dataclasses.replace(item, **{n: fields[n] for n in names}),
                              ctx.home)
    if found is not None:
        return Verdict(False, found)
    before = dataclasses.replace(item, files=dict(item.files))
    for name in names:
        setattr(item, name, fields[name])
    item.status = "confirmed"
    now = time.time()
    with db.transaction(conn):
        if item.kind == "rule" and item.text != before.text:
            # A removal that landed after the checks: the whole scope is checked again here.
            problem = rule_text_problem(conn, item.text,
                                        [ctx.repo_id] + scope_repos(conn, before),
                                        item.user_scope)
            if problem is not None:
                return problem
        before_marks = _own_mark(conn, item_id)
        items.put(conn, item)
        items.bump(conn, item_id, confirmations=1)
        if before.status != "confirmed":
            items.record_change(conn, item_id, None, "status:confirmed", now)
        items.record_change(conn, item_id, None, "confirmed", now)
        items.promote_pending(conn, item_id)
        items.queue_files(conn, item, before if item.version != before.version else None)
        _mark_own(conn, item_id, before_marks)
        _record_save(conn, item_id, before.revision, _request_digest(item, request))
    log(paths, "item-saved", item=item_id)
    return _saved_result(conn, paths, item)


def _saved_result(conn: sqlite3.Connection, paths: StorePaths, item: items.Item) -> Verdict:
    result = _write_files(conn, paths, item.id)
    if item.kind == "rule":
        result.warnings = format_warnings(item.title, item.text, item.why)
    return result


def _write_files(conn: sqlite3.Connection, paths: StorePaths, item_id: str) -> Verdict:
    """After a committed save: write the store files it queued, or report them pending."""
    try:
        items.do_files(conn, paths, [item_id])
    except (OSError, ValueError, sqlite3.Error) as exc:
        # The save is committed; its store files stay queued for the next sync (a busy store
        # included: the piece's own transaction rolled back, so its work is still recorded).
        log(paths, "save-files-failed", item=item_id, error=type(exc).__name__)
        return Verdict(True, FILES_PENDING)
    return Verdict(True)
