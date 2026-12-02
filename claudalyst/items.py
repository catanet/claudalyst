"""Learned skills and rules in the store.

This module is the only reader and writer of the `items` family of tables. Every
write is one transaction. Items, versions, evidence and change records are never
deleted. Two kinds of row are: a repository membership row when the repository
leaves an item's scope (the earlier membership survives in `versions` or a change
record), and a tombstone row when `restore` lifts it. An item is `removed` exactly
when it has a global tombstone. Updates are optimistic: stored rows start at revision 1 and `put` raises `Conflict`
when the object is not at the stored revision. Rows are the source of truth: skill folders
on disk are mirrors written after the transaction commits. Every statement is
parameterized.

File work (the store's mirror of a skill under `skills/<id>/` and the copy of a replaced version
under `archive/<id>/<version>/`) is recorded in `file_work` by `queue_files` inside the
transaction that changes the skill (`set_status` and `restore` record it themselves), and done by
`do_files` after it commits; work a failure left undone stays recorded and is done by the next
`do_files` (every sync replays it). Each piece is done while holding the write lock, so no change
of the skill can commit between the read of what is published and the piece being forgotten.
"""

import dataclasses
import difflib
import errno
import json
import os
import secrets
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from . import db
from .paths import StorePaths
from .skillfile import render_skill_md, write_skill_folder

STATUSES = ("unconfirmed", "confirmed", "archived", "removed")
LIVE = ("unconfirmed", "confirmed")
SIMILARITY = 0.85
KEY_LIMIT = 300
KINDS = ("rule", "skill")

_MEMBER = "member"  # tombstone marker: the repository was in the item's repos
_SCOPE = "scope"    # tombstone marker: the item reached the repository by user scope


class Conflict(Exception):
    """The stored item changed, or may not be changed this way; re-read and retry."""


@dataclass
class Item:
    id: str
    kind: str
    status: str
    user_scope: bool
    repos: List[str]
    requirements: List[str]
    origin_repo: str
    text: str = ""
    why: str = ""
    tied_to: Optional[str] = None
    name: str = ""
    description: str = ""
    body: str = ""
    files: Dict[str, str] = field(default_factory=dict)
    created_by_claudalyst: bool = True
    version: int = 1
    created: float = 0.0
    updated: float = 0.0
    last_evidence: float = 0.0
    evidence_count: int = 0
    confirmations: int = 0
    contradictions: int = 0
    usage_count: int = 0
    last_loaded: Optional[float] = None
    replaced_by: Optional[str] = None
    not_shown: bool = False
    stale_flag: bool = False
    revision: int = 0
    forked_from: Optional[str] = None  # the shared item a repository-local copy was made from
    title: str = ""
    user_pending: bool = False  # a `user` rule held in its origin repository until it is earned


@dataclass
class Evidence:
    session_id: str
    segment_ref: str
    quote: Optional[str]
    at: float


@dataclass
class Tombstone:
    item_id: str
    kind: str
    key: str
    repo_id: Optional[str]


@dataclass
class Change:
    at: float
    item_id: str
    repo_id: Optional[str]
    action: str


def _now() -> float:
    return time.time()


def new_id(kind: str) -> str:
    if kind not in KINDS:
        raise ValueError("unknown kind: %r" % (kind,))
    return ("r-" if kind == "rule" else "s-") + secrets.token_hex(6)


def key_of(item: Item) -> str:
    """The lesson a tombstone records for the item: a skill's name, a rule's text."""
    return item.name if item.kind == "skill" else item.text


def norm_key(key: str) -> str:
    """NFKC, casefolded, punctuation and symbols as spaces (combining marks kept), whitespace collapsed, cut to KEY_LIMIT."""
    folded = unicodedata.normalize("NFKC", key).casefold()
    spaced = "".join(ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
                     for ch in folded)
    return " ".join(spaced.split())[:KEY_LIMIT]


_RULE_END = ".!;:, "  # sentence punctuation a rule key drops at the end


def rule_key(text: str) -> str:
    """A rule's text as compared for equality: NFKC, format characters dropped, casefolded,
    whitespace collapsed, sentence punctuation at the end dropped, cut to KEY_LIMIT. Every other
    symbol counts, so `x < 5` and `x > 5` stay different lessons."""
    folded = "".join(c for c in unicodedata.normalize("NFKC", text)
                     if unicodedata.category(c) != "Cf").casefold()
    return " ".join(folded.split()).rstrip(_RULE_END)[:KEY_LIMIT]


def _require(conn: sqlite3.Connection, item_id: str) -> None:
    if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
        raise KeyError(item_id)


def _row_to_item(conn: sqlite3.Connection, row: sqlite3.Row) -> Item:
    repos = [r["repo_id"] for r in conn.execute(
        "SELECT repo_id FROM item_repos WHERE item_id = ? ORDER BY repo_id", (row["id"],))]
    return Item(
        id=row["id"], kind=row["kind"], status=row["status"],
        user_scope=bool(row["user_scope"]), repos=repos,
        requirements=list(json.loads(row["requirements"])),
        origin_repo=row["origin_repo"], title=row["title"], text=row["text"], why=row["why"],
        tied_to=row["tied_to"], name=row["name"], description=row["description"],
        body=row["body"], files=dict(json.loads(row["files"])),
        created_by_claudalyst=bool(row["created_by_claudalyst"]),
        version=row["version"], created=row["created"], updated=row["updated"],
        last_evidence=row["last_evidence"], evidence_count=row["evidence_count"],
        confirmations=row["confirmations"], contradictions=row["contradictions"],
        usage_count=row["usage_count"], last_loaded=row["last_loaded"],
        replaced_by=row["replaced_by"], not_shown=bool(row["not_shown"]),
        stale_flag=bool(row["stale_flag"]), revision=row["revision"],
        forked_from=row["forked_from"], user_pending=bool(row["user_pending"]))


def get(conn: sqlite3.Connection, item_id: str) -> Optional[Item]:
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    return None if row is None else _row_to_item(conn, row)


def _content(item: Item) -> dict:
    return {
        "status": item.status, "user_scope": item.user_scope, "repos": sorted(item.repos),
        "requirements": list(item.requirements), "origin_repo": item.origin_repo,
        "title": item.title, "text": item.text, "why": item.why, "tied_to": item.tied_to, "name": item.name,
        "description": item.description, "body": item.body, "files": dict(item.files),
        "version": item.version,
    }


def _set_repos(conn: sqlite3.Connection, item_id: str, repos: List[str]) -> None:
    conn.execute("DELETE FROM item_repos WHERE item_id = ?", (item_id,))
    for repo_id in sorted(set(repos)):
        conn.execute("INSERT INTO item_repos (item_id, repo_id) VALUES (?, ?)",
                     (item_id, repo_id))


_CONTENT_FIELDS = ("title", "text", "why", "name", "description", "body", "files", "requirements")
_ROW_FIELDS = _CONTENT_FIELDS + (
    "status", "user_scope", "origin_repo", "tied_to", "created_by_claudalyst",
    "replaced_by", "stale_flag", "forked_from", "user_pending")


def _written_at(conn: sqlite3.Connection, old: "Item") -> float:
    """When the item's current content was written: the previous version's supersession time."""
    row = conn.execute("SELECT content FROM versions WHERE item_id = ? AND version = ?",
                       (old.id, old.version - 1)).fetchone()
    if row is not None:
        stamp = json.loads(row["content"]).get("superseded_at")
        if isinstance(stamp, (int, float)):
            return float(stamp)
    return old.created


def _bump_revision(conn: sqlite3.Connection, item_id: str, now: float) -> None:
    """Mark a change of the row or its membership; the version is not touched."""
    conn.execute("UPDATE items SET revision = revision + 1, updated = ? WHERE id = ?",
                 (now, item_id))


def _tombstoned_repos(conn: sqlite3.Connection, item_id: str) -> set:
    return {r["repo_id"] for r in conn.execute(
        "SELECT repo_id FROM tombstones WHERE item_id = ? AND repo_id IS NOT NULL",
        (item_id,))}


def _refresh(item: Item, stored: Item) -> None:
    for spec in fields(Item):
        setattr(item, spec.name, getattr(stored, spec.name))


def put(conn: sqlite3.Connection, item: Item) -> None:
    """Insert the item, or update it.

    An update requires `item.revision` to equal the stored revision and the stored item
    not to be `removed`; otherwise `Conflict` is raised and nothing is written. It also
    raises `Conflict` when `item.repos` holds a repository the item is tombstoned for,
    and `ValueError` for a change of kind. Status `removed` is set only by `tombstone`.
    An update that changes nothing writes nothing. Otherwise it increments `revision`,
    and a repository added or removed gets a `repo-added` or `repo-removed` change
    record; `version` advances, and the previous content is
    kept in `versions`, only when the title, text, why, name, description, body, files or
    requirements changed, so a title-only change advances a skill's version too. The counters kept by `add_evidence`, `bump` and `record_load`,
    and the `not_shown` flag kept by `set_not_shown`, are left as stored. Checking a new item against tombstones is the caller's job
    through `is_tombstoned`.

    After the transaction commits the object is refreshed from the stored row; when
    `put` joined a caller's open transaction, the object reflects the uncommitted state.
    """
    if item.kind not in KINDS:
        raise ValueError("unknown kind: %r" % (item.kind,))
    if item.status not in STATUSES or item.status == "removed":
        raise ValueError("status cannot be set by put: %r" % (item.status,))
    now = _now()
    with db.transaction(conn):
        old = get(conn, item.id)
        blocked = set(item.repos) & _tombstoned_repos(conn, item.id)
        if blocked:
            raise Conflict("item %s is tombstoned for %s" % (item.id, sorted(blocked)))
        if old is None:
            conn.execute(
                "INSERT INTO items (id, kind, status, user_scope, requirements, "
                "origin_repo, text, why, tied_to, name, description, body, files, "
                "created_by_claudalyst, version, created, updated, last_evidence, "
                "evidence_count, confirmations, contradictions, usage_count, "
                "last_loaded, replaced_by, not_shown, stale_flag, forked_from, user_pending, title) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?)",
                (item.id, item.kind, item.status, int(item.user_scope),
                 json.dumps(list(item.requirements)), item.origin_repo, item.text,
                 item.why, item.tied_to, item.name, item.description, item.body,
                 json.dumps(dict(item.files)), int(item.created_by_claudalyst),
                 item.version, item.created or now, item.updated or now,
                 item.last_evidence, item.evidence_count, item.confirmations,
                 item.contradictions, item.usage_count, item.last_loaded,
                 item.replaced_by, int(item.not_shown), int(item.stale_flag),
                 item.forked_from, int(item.user_pending), item.title))
            conn.execute("UPDATE items SET revision = 1 WHERE id = ?", (item.id,))
            action = "created"
        else:
            if old.status == "removed":
                raise Conflict("item is removed: %s" % item.id)
            if item.revision != old.revision:
                raise Conflict("item %s is at revision %d, not %d"
                               % (item.id, old.revision, item.revision))
            if item.kind != old.kind:
                raise ValueError("kind cannot change: %s" % item.id)
            if (set(item.repos) == set(old.repos)
                    and all(getattr(item, n) == getattr(old, n) for n in _ROW_FIELDS)):
                _refresh(item, old)
                return
            version = old.version
            if any(getattr(item, name) != getattr(old, name) for name in _CONTENT_FIELDS):
                content = _content(old)
                content["superseded_at"] = now
                conn.execute(
                    "INSERT INTO versions (item_id, version, content, created) "
                    "VALUES (?, ?, ?, ?)",
                    (old.id, old.version, json.dumps(content), _written_at(conn, old)))
                version = old.version + 1
            conn.execute(
                "UPDATE items SET status = ?, user_scope = ?, requirements = ?, "
                "origin_repo = ?, text = ?, why = ?, tied_to = ?, name = ?, "
                "description = ?, body = ?, files = ?, created_by_claudalyst = ?, "
                "version = ?, replaced_by = ?, stale_flag = ?, "
                "forked_from = ?, user_pending = ?, title = ? WHERE id = ?",
                (item.status, int(item.user_scope),
                 json.dumps(list(item.requirements)), item.origin_repo, item.text,
                 item.why, item.tied_to, item.name, item.description, item.body,
                 json.dumps(dict(item.files)), int(item.created_by_claudalyst),
                 version, item.replaced_by,
                 int(item.stale_flag), item.forked_from, int(item.user_pending), item.title, item.id))
            _bump_revision(conn, item.id, now)
            action = "updated"
            for repo_id in sorted(set(item.repos) - set(old.repos)):
                record_change(conn, item.id, repo_id, "repo-added", now)
            for repo_id in sorted(set(old.repos) - set(item.repos)):
                record_change(conn, item.id, repo_id, "repo-removed", now)
        _set_repos(conn, item.id, item.repos)
        record_change(conn, item.id, None, action, now)
        fresh = get(conn, item.id)
    if fresh is None:
        raise RuntimeError("item vanished after put: %s" % item.id)
    _refresh(item, fresh)


def version_content(conn: sqlite3.Connection, item_id: str, version: int) -> Optional[dict]:
    row = conn.execute("SELECT content FROM versions WHERE item_id = ? AND version = ?",
                       (item_id, version)).fetchone()
    return None if row is None else json.loads(row["content"])


def in_scope(conn: sqlite3.Connection, repo_id: str, kind: Optional[str] = None,
             statuses=LIVE) -> List[Item]:
    """Items of the repository and `user`-scoped ones, minus those tombstoned there."""
    statuses = tuple(statuses)
    if not statuses:
        return []
    sql = ("SELECT * FROM items WHERE status IN (%s) "
           "AND (user_scope = 1 OR id IN (SELECT item_id FROM item_repos WHERE repo_id = ?)) "
           "AND id NOT IN (SELECT item_id FROM tombstones WHERE repo_id = ?)"
           % ",".join("?" * len(statuses)))
    args = list(statuses) + [repo_id, repo_id]  # type: list
    if kind is not None:
        sql += " AND kind = ?"
        args.append(kind)
    sql += " ORDER BY created, id"
    return [_row_to_item(conn, row) for row in conn.execute(sql, args).fetchall()]


def live(conn: sqlite3.Connection, statuses=LIVE) -> List[Item]:
    """Every item with one of the statuses, whatever its scope, oldest first."""
    statuses = tuple(statuses)
    if not statuses:
        return []
    rows = conn.execute("SELECT * FROM items WHERE status IN (%s) ORDER BY created, id"
                        % ",".join("?" * len(statuses)), statuses).fetchall()
    return [_row_to_item(conn, row) for row in rows]


def items_elsewhere(conn: sqlite3.Connection, repo_id: str, tags: Iterable[str],
                    limit: int) -> List[Item]:
    """Live skills and rules of other repositories that this repository's tags qualify for.

    An item is offered when it is not user-scoped, it lives in at least one repository, this
    repository is not among them, no tombstone applies to it here, every requirement of it is one
    of `tags`, and, if it is a rule, it is not tied to a skill and requires at least one tag (a
    rule that requires nothing is about its own repository, not a stack). At most `limit` are
    returned, ordered by usage count (descending), evidence count (descending) and then id.
    """
    have = set(tags)
    rows = conn.execute(
        "SELECT id FROM items WHERE (kind = 'skill' OR (kind = 'rule' AND tied_to IS NULL)) "
        "AND status IN (%s) AND user_scope = 0 "
        "AND id IN (SELECT item_id FROM item_repos) "
        "AND id NOT IN (SELECT item_id FROM item_repos WHERE repo_id = ?) "
        "AND id NOT IN (SELECT item_id FROM tombstones WHERE repo_id IS NULL OR repo_id = ?)"
        % ",".join("?" * len(LIVE)), list(LIVE) + [repo_id, repo_id]).fetchall()
    found = []  # type: List[Item]
    for row in rows:
        item = get(conn, row["id"])
        if item is None or not set(item.requirements) <= have:
            continue
        if item.kind == "rule" and not item.requirements:
            continue
        found.append(item)
    found.sort(key=lambda i: (-i.usage_count, -i.evidence_count, i.id))
    return found[:max(limit, 0)]


def add_repo(conn: sqlite3.Connection, item_id: str, repo_id: str) -> None:
    now = _now()
    with db.transaction(conn):
        old = get(conn, item_id)
        if old is None:
            raise KeyError(item_id)
        if repo_id in _tombstoned_repos(conn, item_id):
            raise Conflict("item %s is tombstoned for %s" % (item_id, repo_id))
        if repo_id in old.repos:
            return
        _bump_revision(conn, item_id, now)
        conn.execute("INSERT INTO item_repos (item_id, repo_id) VALUES (?, ?)",
                     (item_id, repo_id))
        record_change(conn, item_id, repo_id, "repo-added", now)


def remove_repo(conn: sqlite3.Connection, item_id: str, repo_id: str) -> None:
    now = _now()
    with db.transaction(conn):
        old = get(conn, item_id)
        if old is None:
            raise KeyError(item_id)
        if repo_id not in old.repos:
            return
        _bump_revision(conn, item_id, now)
        conn.execute("DELETE FROM item_repos WHERE item_id = ? AND repo_id = ?",
                     (item_id, repo_id))
        record_change(conn, item_id, repo_id, "repo-removed", now)


def segment_applied(conn: sqlite3.Connection, segment_ref: str) -> bool:
    """True when an answer for this segment reference was applied (`claim_segment`), or some
    item holds evidence written for it."""
    row = conn.execute("SELECT 1 FROM applied_segments WHERE segment_ref = ? UNION ALL "
                       "SELECT 1 FROM evidence WHERE segment_ref = ? LIMIT 1",
                       (segment_ref, segment_ref)).fetchone()
    return row is not None


def claim_segment(conn: sqlite3.Connection, segment_ref: str, at: float) -> bool:
    """Record that an answer for the segment is being applied, inside the caller's write
    transaction; False, with nothing written, when one already was (the record is unique)."""
    if segment_applied(conn, segment_ref):
        return False
    cur = conn.execute("INSERT OR IGNORE INTO applied_segments (segment_ref, at) VALUES (?, ?)",
                       (segment_ref, at))
    return cur.rowcount == 1


def add_evidence(conn: sqlite3.Connection, item_id: str, ev: Evidence) -> None:
    with db.transaction(conn):
        _require(conn, item_id)
        conn.execute(
            "INSERT INTO evidence (item_id, session_id, segment_ref, quote, at) "
            "VALUES (?, ?, ?, ?, ?)",
            (item_id, ev.session_id, ev.segment_ref, ev.quote, ev.at))
        conn.execute(
            "UPDATE items SET evidence_count = evidence_count + 1, "
            "last_evidence = MAX(last_evidence, ?) WHERE id = ?", (ev.at, item_id))


def evidence_for(conn: sqlite3.Connection, item_id: str) -> List[Evidence]:
    return [Evidence(r["session_id"], r["segment_ref"], r["quote"], r["at"])
            for r in conn.execute(
                "SELECT * FROM evidence WHERE item_id = ? ORDER BY at, id", (item_id,))]


def bump(conn: sqlite3.Connection, item_id: str, confirmations: int = 0,
         contradictions: int = 0) -> None:
    with db.transaction(conn):
        _require(conn, item_id)
        conn.execute(
            "UPDATE items SET confirmations = confirmations + ?, "
            "contradictions = contradictions + ? WHERE id = ?",
            (confirmations, contradictions, item_id))


def set_status(conn: sqlite3.Connection, item_id: str, status: str) -> None:
    """Change an item's status: not to `removed` (use `tombstone`) and not out of it (use `restore`)."""
    if status not in STATUSES:
        raise ValueError("unknown status: %r" % (status,))
    if status == "removed":
        raise ValueError("use tombstone to remove an item")
    now = _now()
    with db.transaction(conn):
        current = get(conn, item_id)
        if current is None:
            raise KeyError(item_id)
        if current.status == "removed":
            raise Conflict("item is removed: use restore: %s" % item_id)
        if status == current.status:
            return
        _bump_revision(conn, item_id, now)
        conn.execute("UPDATE items SET status = ? WHERE id = ?", (status, item_id))
        record_change(conn, item_id, None, "status:" + status, now)
        queue_files(conn, current)  # the store's copy shows the status


def stack_bound(requirements: Iterable[str]) -> bool:
    """True when the requirements name a stack or repository tag (any tag but an `os:` one):
    an item that requires one is about that stack, never about the person everywhere."""
    return any(not tag.startswith("os:") for tag in requirements)


def promote_pending(conn: sqlite3.Connection, item_id: str) -> bool:
    """Make a `user` rule held in its origin repository (`user_pending`) live everywhere.

    It stays held, and False is returned, when it is not held or not live, when it requires a
    stack or repository tag (`stack_bound`), or when its text was removed in any repository or
    everywhere (`is_tombstoned_anywhere`). True when promoted; the change is recorded as
    `promoted`.
    """
    with db.transaction(conn):
        item = get(conn, item_id)
        if (item is None or not item.user_pending or item.status not in LIVE
                or stack_bound(item.requirements)
                or is_tombstoned_anywhere(conn, item.kind, key_of(item))):
            return False
        item.user_pending, item.user_scope, item.repos = False, True, []
        put(conn, item)
        record_change(conn, item_id, None, "promoted", _now())
    return True


def set_not_shown(conn: sqlite3.Connection, hidden_ids: Iterable[str],
                  shown_ids: Iterable[str], repo_id: Optional[str] = None) -> None:
    """Record which rules the last session start left out for lack of budget.

    Bookkeeping like the load counters: only the `not_shown` column of rows whose value
    changes is written, with no change record and no `revision` or `version` bump. That
    column holds the last start anywhere; with `repo_id`, the start is also recorded for that
    repository alone (`not_shown_in`).
    """
    hidden, shown = list(hidden_ids), list(shown_ids)
    with db.transaction(conn):
        for value, ids in ((1, hidden), (0, shown)):
            for start in range(0, len(ids), 400):
                chunk = ids[start:start + 400]
                conn.execute(
                    "UPDATE items SET not_shown = ? WHERE not_shown != ? AND id IN (%s)"
                    % ",".join("?" * len(chunk)), [value, value] + chunk)
        if repo_id is None:
            return
        for item_id in hidden:
            conn.execute("INSERT OR IGNORE INTO not_shown (item_id, repo_id) VALUES (?, ?)",
                         (item_id, repo_id))
        for item_id in shown:
            conn.execute("DELETE FROM not_shown WHERE item_id = ? AND repo_id = ?",
                         (item_id, repo_id))


def not_shown_in(conn: sqlite3.Connection, item_id: str) -> List[str]:
    """The repositories whose last session start left the item out for lack of budget."""
    return [r["repo_id"] for r in conn.execute(
        "SELECT repo_id FROM not_shown WHERE item_id = ? ORDER BY repo_id", (item_id,))]


def record_load(conn: sqlite3.Connection, item_id: str, at: float) -> None:
    with db.transaction(conn):
        _require(conn, item_id)
        conn.execute(
            "UPDATE items SET usage_count = usage_count + 1, last_loaded = ? WHERE id = ?",
            (at, item_id))


def carry_activity(conn: sqlite3.Connection, item_id: str, last_loaded: Optional[float],
                   last_evidence: float) -> None:
    """Move the item's load and evidence times forward to the given ones, never back.

    Bookkeeping like the counters: `usage_count`, `evidence_count` and `revision` are untouched.
    A merge uses it so the kept item is not judged unused for what an absorbed item did."""
    with db.transaction(conn):
        _require(conn, item_id)
        conn.execute(
            "UPDATE items SET last_loaded = CASE WHEN ? IS NULL THEN last_loaded "
            "WHEN last_loaded IS NULL OR ? > last_loaded THEN ? ELSE last_loaded END, "
            "last_evidence = MAX(last_evidence, ?) WHERE id = ?",
            (last_loaded, last_loaded, last_loaded, last_evidence, item_id))


def tombstone(conn: sqlite3.Connection, item: Item, repo_id: Optional[str]) -> None:
    """Remove the item everywhere (repo_id None) or in one repository, and remember it.

    Does nothing when that scope already has a tombstone for the item. The caller's
    object is not modified; re-read it.
    """
    now = _now()
    with db.transaction(conn):
        current = get(conn, item.id)
        if current is None:
            raise KeyError(item.id)
        if conn.execute("SELECT 1 FROM tombstones WHERE item_id = ? AND repo_id IS ?",
                        (item.id, repo_id)).fetchone() is not None:
            return
        _bump_revision(conn, item.id, now)
        if repo_id is None:
            prior = current.status
            conn.execute("UPDATE items SET status = 'removed' WHERE id = ?", (item.id,))
        else:
            prior = _MEMBER if repo_id in current.repos else _SCOPE
            conn.execute("DELETE FROM item_repos WHERE item_id = ? AND repo_id = ?",
                         (item.id, repo_id))
        conn.execute(
            "INSERT INTO tombstones (item_id, kind, key, repo_id, prior_status, created) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item.id, current.kind, key_of(current), repo_id, prior, now))
        record_change(conn, item.id, repo_id, "removed", now)


def restore(conn: sqlite3.Connection, item_id: str, repo_id: Optional[str]) -> None:
    """Undo `tombstone` to the state it recorded, or return an archived item to a live status."""
    now = _now()
    with db.transaction(conn):
        current = get(conn, item_id)
        if current is None:
            raise KeyError(item_id)
        row = conn.execute(
            "SELECT prior_status FROM tombstones WHERE item_id = ? AND repo_id IS ? "
            "ORDER BY id LIMIT 1", (item_id, repo_id)).fetchone()
        if row is None and not (repo_id is None and current.status == "archived"):
            return
        conn.execute("DELETE FROM tombstones WHERE item_id = ? AND repo_id IS ?",
                     (item_id, repo_id))
        _bump_revision(conn, item_id, now)
        if repo_id is None:
            if current.status in ("removed", "archived"):
                prior = row["prior_status"] if row is not None else None
                if prior not in STATUSES or prior == "removed":
                    prior = "confirmed" if current.confirmations > 0 else "unconfirmed"
                if current.status == "archived" and row is None:
                    prior = "confirmed" if current.confirmations > 0 else "unconfirmed"
                conn.execute("UPDATE items SET status = ? WHERE id = ?", (prior, item_id))
        elif row is not None and row["prior_status"] == _MEMBER:
            conn.execute("INSERT OR IGNORE INTO item_repos (item_id, repo_id) VALUES (?, ?)",
                         (item_id, repo_id))
        record_change(conn, item_id, repo_id, "restored", now)
        queue_files(conn, current)


def tombstones_for(conn: sqlite3.Connection, repo_id: Optional[str]) -> List[Tombstone]:
    """Tombstones that apply to the repository: its own and the global ones."""
    rows = conn.execute(
        "SELECT item_id, kind, key, repo_id FROM tombstones "
        "WHERE repo_id IS NULL OR repo_id = ? ORDER BY id", (repo_id,)).fetchall()
    return [Tombstone(r["item_id"], r["kind"], r["key"], r["repo_id"]) for r in rows]


def is_tombstoned(conn: sqlite3.Connection, kind: str, key: str,
                  repo_id: Optional[str]) -> bool:
    """True when a lesson of this kind and key is tombstoned in the repository.

    A key that is empty after normalization matches nothing. A rule matches only an equal
    text after `rule_key`, which keeps symbols, so the opposite lesson is never blocked. A skill
    name is compared after `norm_key` (NFKC, casefolded, punctuation as spaces, whitespace
    collapsed, cut to 300 characters) and also matches a similar one (difflib ratio at least
    0.85).
    """
    rows = conn.execute(
        "SELECT key FROM tombstones WHERE kind = ? AND (repo_id IS NULL OR repo_id = ?)",
        (kind, repo_id)).fetchall()
    return _matches(kind, key, [row["key"] for row in rows])


def is_tombstoned_anywhere(conn: sqlite3.Connection, kind: str, key: str) -> bool:
    """True when a lesson of this kind and key is tombstoned everywhere or in any repository.

    Keys are compared as `is_tombstoned` compares them.
    """
    rows = conn.execute("SELECT key FROM tombstones WHERE kind = ?", (kind,)).fetchall()
    return _matches(kind, key, [row["key"] for row in rows])


def tombstoned_by_another(conn: sqlite3.Connection, item: Item, repo_id: str) -> bool:
    """True when a tombstone that applies in the repository (its own or a global one) records
    the item's lesson exactly: an equal rule text after `rule_key`, or an equal skill name after
    `norm_key`. Tombstones of the item itself, and of the item it was copied from, do not
    count."""
    norm = norm_key if item.kind == "skill" else rule_key
    wanted = norm(key_of(item))
    own = {item.id, item.forked_from}
    return bool(wanted) and any(
        t.kind == item.kind and t.item_id not in own and norm(t.key) == wanted
        for t in tombstones_for(conn, repo_id))


def _matches(kind: str, key: str, keys: List[str]) -> bool:
    norm = norm_key if kind == "skill" else rule_key
    wanted = norm(key)
    if not wanted:
        return False
    matcher = difflib.SequenceMatcher(None)
    matcher.set_seq2(wanted)
    for stored in keys:
        have = norm(stored)
        if not have:
            continue
        if have == wanted:
            return True
        if kind != "skill" or not have or not wanted:
            continue
        matcher.set_seq1(have)
        if (matcher.real_quick_ratio() >= SIMILARITY and matcher.quick_ratio() >= SIMILARITY
                and matcher.ratio() >= SIMILARITY):
            return True
    return False


def record_change(conn: sqlite3.Connection, item_id: str, repo_id: Optional[str],
                  action: str, at: float) -> None:
    with db.transaction(conn):
        conn.execute("INSERT INTO changes (at, item_id, repo_id, action) VALUES (?, ?, ?, ?)",
                     (at, item_id, repo_id, action))


def changes_since(conn: sqlite3.Connection, since: float) -> List[Change]:
    rows = conn.execute(
        "SELECT at, item_id, repo_id, action FROM changes WHERE at >= ? "
        "ORDER BY at DESC, id DESC", (since,)).fetchall()
    return [Change(r["at"], r["item_id"], r["repo_id"], r["action"]) for r in rows]


def _render(item: Item) -> str:
    return render_skill_md(item.name, item.description, item.body, item.id,
                           item.version, item.status == "unconfirmed")


def mirror_files(paths: StorePaths, item: Item) -> None:
    """Make skills/<id>/ hold exactly what the skill renders to; rules have no files.

    The copy is the store's own private folder, so nothing in it belongs to anyone else: what
    the item does not list is removed first (an earlier version's file, residue of a write that
    did not finish, a file standing where a listed file needs a folder), then SKILL.md and the
    files are written."""
    if item.kind != "skill":
        return
    folder = paths.skills / item.id
    _prune_mirror(folder, item)
    write_skill_folder(folder, _render(item), item.files)


def _raise(error: OSError) -> None:
    raise error


def _mirror_listing(folder: Path) -> Set[str]:
    """Every entry under the folder that is not a folder (links included, never followed), as
    a path relative to it with `/` separators. A folder that cannot be listed raises
    `OSError`, so an unreadable part is never taken for an empty one."""
    found = set()  # type: Set[str]
    for current, dirs, names in os.walk(str(folder), onerror=_raise):
        base = Path(current).relative_to(folder)
        for name in names + [d for d in dirs if os.path.islink(os.path.join(current, d))]:
            found.add((base / name).as_posix())
    return found


def _prune_mirror(folder: Path, item: Item) -> None:
    """Remove what the store's copy holds beyond the item's files, then the folders emptied."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for rel in sorted(_mirror_listing(folder) - ({"SKILL.md"} | set(item.files))):
        os.unlink(str(folder / rel))
    for current, _, _ in sorted(os.walk(str(folder), onerror=_raise),
                                key=lambda w: -len(w[0])):
        if Path(current) != folder and not os.path.islink(current):
            try:
                os.rmdir(current)
            except OSError:
                pass  # not empty: it holds a listed file


def _read_text(path: Path) -> Optional[str]:
    """The file's text exactly as written (no newline translation), or None."""
    try:
        with open(str(path), encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, ValueError):
        return None


def mirror_current(paths: StorePaths, item: Item) -> bool:
    """True when the store's copy of the skill holds exactly what the item renders to, and
    nothing else."""
    folder = paths.skills / item.id
    if folder.is_symlink():
        return False
    return _read_text(folder / "SKILL.md") == _render(item) and all(
        _read_text(folder / name) == content for name, content in item.files.items()) and (
        _mirror_listing(folder) == {"SKILL.md"} | set(item.files))


def archive_files(paths: StorePaths, item: Item) -> None:
    """Copy the skill as it is now to archive/<id>/<version>/; rules have no files."""
    if item.kind != "skill":
        return
    write_skill_folder(paths.archive / item.id / str(item.version), _render(item),
                       item.files)


def queue_files(conn: sqlite3.Connection, item: Item, replaced: Optional[Item] = None) -> None:
    """Record the file work a change of the skill leaves: its mirror, and the archive copy of
    `replaced`, the version the change replaced. Joins the caller's transaction; rules have no
    files."""
    if item.kind != "skill":
        return
    with db.transaction(conn):
        conn.execute("INSERT OR IGNORE INTO file_work (item_id, kind, version) "
                     "VALUES (?, 'mirror', 0)", (item.id,))
        if replaced is not None:
            conn.execute("INSERT OR IGNORE INTO file_work (item_id, kind, version) "
                         "VALUES (?, 'archive', ?)", (item.id, replaced.version))


def _at_version(conn: sqlite3.Connection, item: Item, version: int) -> Optional[Item]:
    """The skill as it was at `version`, from `versions`; None when that version is unknown."""
    if version == item.version:
        return item
    content = version_content(conn, item.id, version)
    if content is None:
        return None
    files = content.get("files")
    return dataclasses.replace(
        item, name=str(content.get("name", item.name)),
        description=str(content.get("description", "")), body=str(content.get("body", "")),
        files=dict(files) if isinstance(files, dict) else {},
        status=str(content.get("status", item.status)), version=version)


def do_files(conn: sqlite3.Connection, paths: StorePaths,
             item_ids: Optional[Iterable[str]] = None) -> None:
    """Do the recorded file work of these items (of every item when None), archive copies
    first. Each piece is one write transaction: the item is read, its files written and the
    piece forgotten while the write lock is held, so publications are serialized and a change
    that commits meanwhile queues a piece of its own, published after. A mirror piece is
    forgotten only when the store's copy then matches the item (`mirror_current`).

    A piece that fails with `OSError` or `ValueError` stays recorded, as do the item's later
    pieces (an archive copy comes before its mirror); the other items' work goes on, and the
    first failure is raised at the end. RuntimeError inside an open transaction, whose rows
    are not committed yet."""
    if conn.in_transaction:
        raise RuntimeError("do_files must not run inside an open transaction")
    sql = "SELECT item_id, kind, version FROM file_work"
    args = []  # type: List[str]
    if item_ids is not None:
        args = sorted(set(item_ids))
        if not args:
            return
        sql += " WHERE item_id IN (%s)" % ",".join("?" * len(args))
    rows = conn.execute(sql + " ORDER BY item_id, kind, version", args).fetchall()
    failed = set()  # type: Set[str]
    first = None  # type: Optional[Exception]
    for row in rows:
        if row["item_id"] in failed:
            continue
        try:
            _do_piece(conn, paths, row["item_id"], row["kind"], row["version"])
        except (OSError, ValueError) as exc:
            failed.add(row["item_id"])
            first = first or exc
    if first is not None:
        raise first


def _do_piece(conn: sqlite3.Connection, paths: StorePaths, item_id: str, kind: str,
              version: int) -> None:
    """One recorded piece of file work, in its own write transaction (`do_files`)."""
    key = (item_id, kind, version)
    with db.transaction(conn):
        if conn.execute("SELECT 1 FROM file_work WHERE item_id = ? AND kind = ? "
                        "AND version = ?", key).fetchone() is None:
            return  # another process did it meanwhile
        item = get(conn, item_id)
        if item is not None and kind == "archive":
            old = _at_version(conn, item, version)
            if old is not None:
                archive_files(paths, old)
        elif item is not None and item.kind == "skill":
            mirror_files(paths, item)
            if not mirror_current(paths, item):
                raise OSError(errno.EIO, "the store's copy does not match: %s" % item_id)
        conn.execute("DELETE FROM file_work WHERE item_id = ? AND kind = ? AND version = ?", key)
