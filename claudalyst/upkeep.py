"""Weekly upkeep: staleness, budgets and merge candidates in code, merges by a model call.

`run_upkeep` runs under the machine-wide `locks/upkeep.lock`. It archives or flags stale items,
queues a `merge` job on the given account for each group of similar items, each scope whose rules
exceed their budget and each repository over the skill limit, and records the run. Nothing is
deleted: an archived skill is restored with `items.restore`, a flagged item stays in scope, and
an item absorbed by a merge is archived with `replaced_by` naming the item that kept its lesson.

`process_merge` is the worker's handler for a `merge` job. The model answer is untrusted: it is
checked against `MERGE_SCHEMA`, every id must be one the prompt showed, and each merge is dropped,
with a logged reason code, unless its result passes the checks any change to an item passes
(`validate.check_operation`: secrets, home paths, word and character limits, tombstones, skill
content). A merge never changes another repository's knowledge beyond unioning scopes the items
already had: the kept text is patched only when every audience of the kept item also held an
absorbed item, and the merge is dropped when it would reach a repository the kept item was removed
from. A text patch is refused (`shared-keep`) when the kept item lives in a repository none of the
absorbed items reached (G3): that repository's own knowledge would change although none of its
items took part. A result that reaches a repository (every known repository, for a `user`-scoped
result) is dropped (`tombstoned`) when its text or name is tombstoned there; a skill is dropped
when another live skill of its name is in scope there (`name-taken`), or when the repository
gains a skill it has no room for (`skill-cap`). The same checks run again on the stored state
inside the transaction that applies the merge, which raises `apply.Stale` when one fails. A skill
or rule is promoted to `user` scope only when the answer says `about: "user"`, the items were
learned in at least two distinct repositories (their `origin_repo`, not where they are shared),
none is tied to a skill, and none requires a tag other than an `os:` one (a stack or a repository
is not how the user works). A kept item that is not `user`-scoped never takes that scope from an
absorbed `user` item without such a promotion: the merge is dropped (`scope-widened`). A
repository's local copy of a shared skill (`forked_from`) is never grouped with the skill it was
copied from, not even through a third similar item. The exclusion passes to every item that
absorbs either one, through any number of recorded merges, and to a copy of any of those
(`_Lineage`); a merge of an answer that still names two items kept apart is dropped
(`copy-pair`). A local copy's wording also stays in the repositories the copy lives in: items
are not grouped, and a merge is dropped (`fork-scope`), when the result would reach a repository
outside those of a local copy the kept or absorbed items hold (the copy itself, or one absorbed
into them through any recorded merge); a `user`-scoped result reaches every repository. An
answer that patches the kept text is dropped (`fork-scope`) when the prompt also showed an item
holding a local copy that the merge neither keeps nor absorbs: the new text is free-form and may
copy that wording, and nothing would record where it came from, so a later merge could carry it
to another repository. A local copy's wording thus enters another item only when that item
absorbs the copy, which the merge records, so the copy's repositories bound it from then on. A
patch is dropped (`fork-scope`) as well when the prompt showed an item that the merge neither
keeps nor absorbs and that is kept apart from one it does: the new text could put an original's
wording over its local copy. A `user`-scoped result is dropped when the prompt showed any item
holding a local copy. A `group:` job whose items spread beyond such a copy's repositories after
it was queued is grouped again before the prompt is built, and so is one with an item changed
since it was queued (a rule the person corrected to another subject is then asked about only
if it is still similar). These checks run again inside the transaction that applies the
merge, since a merge recorded in between need not change any revision. The cost is a missed
merge, never a merge that delivers a local copy's wording to another repository. A skill's
supporting files are never merged: the merge is dropped (`files-differ`) unless the kept skill
already has every file of the absorbed ones with the same content. All merges of one answer are
applied in one transaction, each item re-read and compared with the revision the prompt was
built from; a changed item raises `apply.Stale` (an `items.Conflict`) and the worker retries the
job.

A merge is one recorded, reversible operation. Its row in `merges` holds the kept item's full state
before the merge, a snapshot of what the merge left (content, repositories, `user_scope`,
requirements and status) and the prior state of each absorbed item. Evidence and counters stay
with the item that earned them; the kept item only takes over the latest load and evidence times of
the group, so a merged lesson is not archived for disuse. `undo_merge` puts the kept item's merged
fields back (its merged content stays recoverable from `versions`) and the absorbed items too. It
refuses with `MergeChanged` (an `items.Conflict`) only when one of those fields changed again since
the merge; status, the stale flag and the counters never block it. Merges of one kept item are
undone newest first; an edit between two merges blocks the undo of the older one for good, so the
edit is never discarded, even when the later merge set the fields back to what the older one left. Undoing a merge gives the merges made after it the restored fields as
their own start. `restore_absorbed` revives one absorbed item alone when the merge itself cannot
be undone, and closes the merge record once none of its absorbed items is archived under it.
A group the model judged is not asked about again until one of its items changes
(`merge-judged:<group key>` in `meta`).

Job keys are `rules:<scope>`, `skills:<repo>` and `group:<id>`; the reason is in the payload.
Everything logged is a reason code, a job id or a count.
"""

import dataclasses
import hashlib
import json
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from . import db, items
from .apply import Stale
from .config import Config
from .jobs import Job, enqueue, has_pending_any, new_job_id
from .locks import Lock
from .log import log
from .operations import PatchRule, PatchSkill
from .paths import StorePaths
from .prompts import build_merge_prompt
from .rules import REPO_HEAD, USER_HEAD, fit, section_budget
from .schemas import MAX_MERGE_ITEMS, MERGE_SCHEMA, check, wire
from .upkeep_due import (DAY_S, LAST_KEY, LOCK_NAME, LOCK_STALE_S, TRIED_KEY, due,
                         interval_elapsed)
from .validate import OpContext, check_operation, name_taken

if TYPE_CHECKING:
    from .pipeline import Deps

__all__ = ["LAST_KEY", "TRIED_KEY", "LOCK_NAME", "due", "stale_actions", "merge_groups",
           "run_upkeep", "prepare_merge", "process_merge", "undo_merge", "restore_absorbed",
           "open_merge_of", "MergeChanged"]

JUDGED_PREFIX = "merge-judged:"  # meta key prefix: the group a model already judged
MIN_SIMILARITY = 0.5
RELATED_SIMILARITY = 0.6  # names or descriptions of skills with no requirement at all
MAX_GROUP = MAX_MERGE_ITEMS
_SIGNATURE_LIMIT = 400
_KEY_SCOPE_LIMIT = 300
_MERGED = "merged"  # key of the post-merge snapshot added to the kept item's saved state
_FIELDS = ("text", "why", "name", "description", "body", "files", "repos", "user_scope",
           "requirements")  # what a merge changes on the kept item; undo checks and restores it
_ID_SHAPE = re.compile(r"\A[rs]-[0-9a-f]{12}\Z")
_REASONS = ("similar", "rules-over-budget", "skills-over-limit")
_FORK_LINE_MAX = 32  # the `forked_from` steps followed from one item, as `edits` follows them


# ---------------------------------------------------------------- staleness

def stale_actions(pool: List[items.Item], now: float, cfg: Config) -> List[Tuple[str, str]]:
    """`(id, action)` for each live Claudalyst item that has gone stale; never a deletion.

    An unconfirmed skill not loaded for `unconfirmed_skill_stale_days` is archived; a confirmed
    skill not loaded for `confirmed_skill_stale_days`, and an unconfirmed rule without new
    evidence for `rule_stale_days`, is flagged. A skill's load time falls back to its creation
    time, a rule's evidence time likewise.
    """
    found = []  # type: List[Tuple[str, str]]
    for item in pool:
        if item.status not in items.LIVE or not item.created_by_claudalyst:
            continue
        if item.kind == "skill":
            since = item.last_loaded if item.last_loaded is not None else item.created
            if item.status == "unconfirmed":
                if now - since >= cfg.unconfirmed_skill_stale_days * DAY_S:
                    found.append((item.id, "archive"))
            elif now - since >= cfg.confirmed_skill_stale_days * DAY_S:
                found.append((item.id, "flag"))
        elif item.status == "unconfirmed":
            since = item.last_evidence or item.created
            if now - since >= cfg.rule_stale_days * DAY_S:
                found.append((item.id, "flag"))
    return found


def _apply_stale(conn: sqlite3.Connection, paths: StorePaths, pool: List[items.Item],
                 now: float, cfg: Config) -> Tuple[int, int]:
    """Archive and flag what `stale_actions` names, and clear the flag of a live item that is no
    longer stale. For each item the read, the check and the change are one write transaction, so
    a load or a confirmation cannot land in between and an item that is no longer stale is left
    alone. Returns (archived, flagged)."""
    actions = stale_actions(pool, now, cfg)
    flagged_ids = {i for i, a in actions if a == "flag"}
    archived = flagged = 0
    for item_id, action in actions:
        try:
            with db.transaction(conn):
                fresh = items.get(conn, item_id)
                if fresh is None or (item_id, action) not in stale_actions([fresh], now, cfg):
                    continue
                if action == "archive":
                    items.set_status(conn, item_id, "archived")
                    archived += 1
                elif not fresh.stale_flag:
                    fresh.stale_flag = True
                    items.put(conn, fresh)
                    flagged += 1
        except items.Conflict:
            log(paths, "upkeep-skipped", item=item_id, reason="conflict")
    for item in pool:
        if item.stale_flag and item.id not in flagged_ids and item.status in items.LIVE:
            try:
                with db.transaction(conn):
                    fresh = items.get(conn, item.id)
                    if fresh is not None and fresh.stale_flag and fresh.status in items.LIVE \
                            and not stale_actions([fresh], now, cfg):
                        fresh.stale_flag = False
                        items.put(conn, fresh)
            except items.Conflict:
                log(paths, "upkeep-skipped", item=item.id, reason="conflict")
    return archived, flagged


# ---------------------------------------------------------------- merge candidates

def _signature(item: items.Item) -> str:
    text = item.name + " " + item.description if item.kind == "skill" else item.text
    return " ".join(text.lower().split())[:_SIGNATURE_LIMIT]


def _alike(a: str, b: str) -> bool:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio() >= RELATED_SIMILARITY


class _Lineage:
    """What the store's merges and local copies allow a merge, read once: which items it must
    keep apart, and how far its result may reach.

    An item holds its own content and what each item it absorbed held, through every recorded
    merge (undone ones included: a merge closed by restoring its items leaves the merged
    content in place). Its originals are the items those held ones were copied from, up each
    `forked_from` line, together with the originals of each of those items in turn, so a copy
    of an item keeps every exclusion of what that item holds. Two items are apart when either
    holds an original of the other: a local copy never merges with what it was copied from,
    nor with anything that took either one's content in, and no merge puts the original's
    wording over the local copy.

    A local copy's wording stays in the repositories the copy lives in: a merge result may
    reach only repositories every local copy its items hold lives in (`confined`). The walks
    are bounded: a cycle is followed once, and an original more than `_FORK_LINE_MAX`
    `forked_from` steps away is not taken in."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._absorbed = {}  # type: Dict[str, Set[str]]
        for row in conn.execute("SELECT keep_id, absorbed FROM merges"):
            self._absorbed.setdefault(row["keep_id"], set()).update(
                entry["id"] for entry in json.loads(row["absorbed"]))
        self._items = {}  # type: Dict[str, Optional[items.Item]]
        self._holds = {}  # type: Dict[str, Set[str]]
        self._known = {}  # type: Dict[str, Tuple[Set[str], Set[str]]]
        self._limits = {}  # type: Dict[str, Optional[Set[str]]]

    def _get(self, item_id: str) -> Optional[items.Item]:
        if item_id not in self._items:
            self._items[item_id] = items.get(self._conn, item_id)
        return self._items[item_id]

    def _held(self, item_id: str) -> Set[str]:
        """The item's id and, through every recorded merge, the ids of what it absorbed."""
        if item_id not in self._holds:
            held = set()  # type: Set[str]
            todo = [item_id]
            while todo:
                found = todo.pop()
                if found not in held:
                    held.add(found)
                    todo.extend(self._absorbed.get(found, ()))
            self._holds[item_id] = held
        return self._holds[item_id]

    def _of(self, item: items.Item) -> Tuple[Set[str], Set[str]]:
        """(ids the item holds, ids of their originals)."""
        if item.id not in self._known:
            held = self._held(item.id)
            originals = set()  # type: Set[str]
            todo = deque((i, 0) for i in held)  # (an id whose original is taken in, steps)
            queued = set(held)
            while todo:  # breadth first, so each original is reached in the fewest steps
                item_id, steps = todo.popleft()
                found = item if item_id == item.id else self._get(item_id)
                parent = None if found is None else found.forked_from
                if parent is None or parent in originals or steps >= _FORK_LINE_MAX:
                    continue
                originals.add(parent)
                for next_id in self._held(parent):  # the original's own originals too
                    if next_id not in queued:
                        queued.add(next_id)
                        todo.append((next_id, steps + 1))
            self._known[item.id] = (held, originals)
        return self._known[item.id]

    def apart(self, a: items.Item, b: items.Item) -> bool:
        held_a, originals_a = self._of(a)
        held_b, originals_b = self._of(b)
        return bool(originals_a & held_b or originals_b & held_a)

    def _limit(self, item: items.Item) -> Optional[Set[str]]:
        """The repositories every local copy the item holds lives in; None when it holds none
        (a `user`-scoped copy lives everywhere)."""
        if item.id not in self._limits:
            allowed = None  # type: Optional[Set[str]]
            for item_id in self._of(item)[0]:
                found = item if item_id == item.id else self._get(item_id)
                if found is not None and found.forked_from is not None and not found.user_scope:
                    allowed = set(found.repos) if allowed is None else allowed & set(found.repos)
            self._limits[item.id] = allowed
        return self._limits[item.id]

    def confined(self, group: List[items.Item], repos: Iterable[str], user_scope: bool) -> bool:
        """True when a merge result of the group that reaches `repos`, or every repository
        when `user_scope`, stays within the repositories of each local copy they hold."""
        reach = set(repos)
        for item in group:
            allowed = self._limit(item)
            if allowed is not None and (user_scope or not reach <= allowed):
                return False
        return True

    def kept_apart(self, group: List[items.Item]) -> bool:
        """True when two items of the group are apart."""
        return any(self.apart(a, b) for n, a in enumerate(group) for b in group[n + 1:])

    def limited(self, group: List[items.Item]) -> bool:
        """True when an item of the group holds a local copy whose repositories bound a merge
        result (a `user`-scoped copy bounds nothing)."""
        return any(self._limit(item) is not None for item in group)


def _spread(group: List[items.Item]) -> Tuple[Set[str], bool]:
    """The repositories a merge of the group lists, and whether one of its items is
    `user`-scoped (the result then reaches every repository); a promotion, which only the
    answer can ask for, is checked by `_plan`."""
    return {r for i in group for r in i.repos}, any(i.user_scope for i in group)


def _related(a: items.Item, b: items.Item) -> bool:
    """Same kind and subject, and both user-scoped or sharing a requirement tag; two skills
    that name no requirement at all are related when their names or descriptions are alike."""
    if a.kind != b.kind or a.tied_to != b.tied_to:
        return False
    if (a.user_scope and b.user_scope) or set(a.requirements) & set(b.requirements):
        return True
    return (a.kind == "skill" and not a.requirements and not b.requirements
            and (_alike(a.name, b.name) or _alike(a.description, b.description)))


def _cluster(pool: List[items.Item], related: Callable[[items.Item, items.Item], bool],
             lineage: _Lineage) -> List[List[str]]:
    """Groups of at most MAX_GROUP similar items: pairs ranked by the difflib ratio of their
    signatures (at least MIN_SIMILARITY) are added best first. A pair is never formed of two
    items the lineage keeps apart, or of two whose merge would reach beyond a local copy's
    repositories; it joins an existing group only while it has room, holds no item the
    newcomer is kept apart from, and the grown group would stay within those repositories too,
    and two groups are never joined. Best group first, ids sorted."""

    def confined(members: List[items.Item]) -> bool:
        return lineage.confined(members, *_spread(members))

    by_id = {i.id: i for i in pool}
    signatures = [_signature(i) for i in pool]
    matcher = SequenceMatcher(None)
    pairs = []  # type: List[Tuple[float, str, str]]
    for j, second in enumerate(pool):
        matcher.set_seq2(signatures[j])
        for i in range(j):
            first = pool[i]
            if not related(first, second):
                continue
            matcher.set_seq1(signatures[i])
            if (matcher.real_quick_ratio() < MIN_SIMILARITY
                    or matcher.quick_ratio() < MIN_SIMILARITY):
                continue
            ratio = matcher.ratio()
            if (ratio >= MIN_SIMILARITY and not lineage.apart(first, second)
                    and confined([first, second])):
                pairs.append((ratio, min(first.id, second.id), max(first.id, second.id)))
    pairs.sort(key=lambda p: (-p[0], p[1], p[2]))
    groups = []  # type: List[Set[str]]
    member = {}  # type: Dict[str, int]
    for _ratio, a, b in pairs:
        if a not in member and b not in member:
            member[a] = member[b] = len(groups)
            groups.append({a, b})
        elif (a in member) != (b in member):
            new, old = (b, a) if a in member else (a, b)
            group = groups[member[old]]
            members = [by_id[m] for m in sorted(group)]
            if (len(group) < MAX_GROUP
                    and not any(lineage.apart(by_id[new], m) for m in members)
                    and confined(members + [by_id[new]])):
                group.add(new)
                member[new] = member[old]
    return [sorted(g) for g in groups]


def _claudalyst_live(pool: List[items.Item]) -> List[items.Item]:
    return [i for i in pool if i.status in items.LIVE and i.created_by_claudalyst]


def merge_groups(conn: sqlite3.Connection, cfg: Config) -> List[List[str]]:
    """Groups of live Claudalyst items that may state one lesson.

    Within one kind, items sharing a requirement tag or both `user`-scoped are paired when the
    difflib ratio of their name and description (a rule's text) is at least 0.5; a group holds
    at most MAX_GROUP items, never two the lineage keeps apart, and never items whose merge
    would reach beyond the repositories of a local copy they hold (`_Lineage`). `cfg` is the
    configuration the run uses; no setting changes this check."""
    return _cluster(_claudalyst_live(items.live(conn)), _related, _Lineage(conn))


# ---------------------------------------------------------------- the run

def _queue(paths: StorePaths, lock: Lock, account: str, repo_id: str, key: str, reason: str,
           now: float, **payload: Any) -> bool:
    """Queue a merge job unless one with this key is already waiting or running. The caller
    holds the upkeep lock, so the look-up and the publish are one critical section; a lost lock
    queues nothing."""
    if not lock.held() or has_pending_any(paths, "merge", key):
        return False
    job = Job(id=new_job_id(now), kind="merge", account=account, cwd="", repo_id=repo_id,
              env_tag="", created=now, payload=dict(payload, key=key, reason=reason))
    enqueue(paths, job)
    log(paths, "job-enqueued", job=job.id, kind="merge", account=account, key=key)
    return True


def _group_key(ids: List[str]) -> str:
    return "group:" + hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()[:12]


def _queue_merges(conn: sqlite3.Connection, paths: StorePaths, cfg: Config, account: str,
                  now: float, pool: List[items.Item], lock: Lock) -> int:
    live = _claudalyst_live(pool)
    queued = 0
    by_id = {i.id: i for i in live}
    for ids in _cluster(live, _related, _Lineage(conn)):
        if not _judged(conn, [by_id[i] for i in ids]):
            queued += _queue(paths, lock, account, "", _group_key(ids), "similar", now, ids=ids,
                             revisions={i: by_id[i].revision for i in ids})
    rules = [i for i in live if i.kind == "rule"]
    scopes = {"user": (cfg.user_rule_budget, [r for r in rules if r.user_scope])}
    for repo_id in sorted({r for i in rules for r in i.repos}):
        scopes[repo_id] = (cfg.repo_rule_budget,
                           [i for i in rules if not i.user_scope and repo_id in i.repos])
    for scope, (budget, scoped) in sorted(scopes.items()):
        head = USER_HEAD if scope == "user" else REPO_HEAD
        if fit(scoped, section_budget(head, budget))[1]:
            queued += _queue(paths, lock, account, "" if scope == "user" else scope,
                             "rules:" + scope, "rules-over-budget", now, scope=scope)
    skills = [i for i in live if i.kind == "skill"]
    for repo_id in sorted({r for i in skills for r in i.repos}):
        count = sum(1 for i in skills if i.user_scope or repo_id in i.repos)
        if count > cfg.max_skills_per_repo:
            queued += _queue(paths, lock, account, repo_id, "skills:" + repo_id,
                             "skills-over-limit", now, scope=repo_id)
    return queued


def run_upkeep(conn: sqlite3.Connection, paths: StorePaths, cfg: Config, account: str,
               now: float, force: bool = False) -> None:
    """One upkeep pass under `locks/upkeep.lock`; does nothing when another pass holds it.

    Once it holds the lock it checks again that the interval has passed since the last finished
    pass (`force` skips that), because two session starts can both have found upkeep due. Then it
    applies `stale_actions`, queues the merge jobs on `account` and records the time in the
    `upkeep-last` meta key. Each merge job is looked up and published while the lock is held, so
    one key never has two waiting jobs from two passes; a pass that lost the lock stops."""
    paths.locks.mkdir(parents=True, exist_ok=True)
    lock = Lock(paths.locks / LOCK_NAME, LOCK_STALE_S)
    if not lock.acquire():
        log(paths, "upkeep-busy")
        return
    try:
        if not force and not interval_elapsed(conn, now, cfg.upkeep_interval_days):
            log(paths, "upkeep-recent")
            return
        db.meta_set(conn, TRIED_KEY, repr(now))
        archived, flagged = _apply_stale(conn, paths, items.live(conn), now, cfg)
        try:
            items.do_files(conn, paths)  # what the archives queued, and earlier leftovers
        except (OSError, ValueError) as exc:
            log(paths, "upkeep-files-failed", error=type(exc).__name__)
        queued = _queue_merges(conn, paths, cfg, account, now, items.live(conn), lock)
        if not lock.held():
            log(paths, "upkeep-lock-lost")
            return
        db.meta_set(conn, LAST_KEY, repr(now))
        log(paths, "upkeep-finished", archived=archived, flagged=flagged, queued=queued)
    finally:
        lock.release()


# ---------------------------------------------------------------- the merge job

@dataclass
class _Plan:
    keep: items.Item
    absorb: List[items.Item]
    patch: Optional[Tuple[str, str]]
    user_scope: bool
    repos: List[str]
    requirements: List[str]
    shown: List[str]  # every id the prompt showed: see `_leaks`


def _leaks(lineage: _Lineage, group: List[items.Item], others: List[items.Item],
           patch: Optional[Tuple[str, str]], repos: Iterable[str], user_scope: bool) -> bool:
    """True when a merge of `group` (the kept and absorbed items), answered from a prompt that
    also showed `others`, could carry a local copy's wording beyond the repositories the copy
    lives in. The result must stay within those of each copy the group holds (`confined`). A
    patch is refused when one of `others` holds a local copy: the new text is free-form and may
    copy it, and nothing would record where it came from, so a later merge could carry it
    anywhere; a copy's wording enters another item only when that item absorbs it, which the
    merge records. A patch is refused too when one of `others` is apart from an item of the
    group (`_Lineage.apart`): it may hold the original of a local copy the group holds, and no
    merge puts an original's wording over its local copy. A `user`-scoped result, which reaches
    every repository, is refused when any item shown holds one, so a prompt that showed a local
    copy never leads to a promotion."""
    if patch is not None and (lineage.limited(others) or any(
            lineage.apart(other, item) for other in others for item in group)):
        return True
    return not lineage.confined(group + others if user_scope else group, repos, user_scope)


def _revisions(group: List[items.Item]) -> str:
    return json.dumps({i.id: i.revision for i in group}, sort_keys=True)


def _judged(conn: sqlite3.Connection, group: List[items.Item]) -> bool:
    """True when the model already judged exactly this group and none of its items changed."""
    key = JUDGED_PREFIX + _group_key([i.id for i in group])
    return db.meta_get(conn, key) == _revisions(group)


def _clustered(pool: List[items.Item], related: Callable[[items.Item, items.Item], bool],
               lineage: _Lineage) -> List[List[items.Item]]:
    by_id = {i.id: i for i in pool}
    return [[by_id[i] for i in ids] for ids in _cluster(pool, related, lineage)]


def _unchanged(group: List[items.Item], queued: Any) -> bool:
    """True when every item is at the revision a `group:` job recorded for it when queued."""
    return isinstance(queued, dict) and all(
        type(queued.get(i.id)) is int and queued[i.id] == i.revision for i in group)


def _candidates(conn: sqlite3.Connection, key: str, payload: Dict[str, Any]
                ) -> Optional[List[List[items.Item]]]:
    """The groups a merge job may ask about, best first, each of at most MAX_GROUP live
    Claudalyst items; None when the key names no merge job.

    A `group:` job asks about the items it names, unless one of them changed since the job was
    queued (its revision is not the one the job recorded, or the job recorded none), or they
    have since spread beyond the repositories of a local copy one of them holds (a share, or a
    merge, recorded after the job was queued): they are then grouped again (`_cluster`), so a
    prompt never shows an item the person has since corrected to another subject, nor a local
    copy's wording next to an item that reaches outside the copy's repositories."""
    prefix, _, rest = key.partition(":")
    if prefix == "group":
        ids = payload.get("ids")
        wanted = [i for i in dict.fromkeys(ids) if isinstance(i, str) and _ID_SHAPE.match(i)] \
            if isinstance(ids, list) else []
        found = [items.get(conn, i) for i in wanted[:MAX_GROUP]]
        group = _claudalyst_live([i for i in found if i is not None])
        lineage = _Lineage(conn)
        if _unchanged(group, payload.get("revisions")) \
                and lineage.confined(group, *_spread(group)):
            return [group]
        return _clustered(group, _related, lineage)
    scope = payload.get("scope", rest)
    if prefix not in ("rules", "skills") or not isinstance(scope, str) \
            or not scope or len(scope) > _KEY_SCOPE_LIMIT:
        return None
    kind = "rule" if prefix == "rules" else "skill"
    pool = _claudalyst_live(items.in_scope(conn, "" if scope == "user" else scope, kind))
    if prefix == "rules" and scope != "user":
        pool = [i for i in pool if not i.user_scope]
    return _clustered(pool, lambda a, b: a.tied_to == b.tied_to, _Lineage(conn))


def prepare_merge(conn: sqlite3.Connection, job: Job) -> Tuple[List[items.Item], str]:
    """The group a merge job asks the model about and "", or an empty group and the reason
    no model call is needed (`unknown-key`, `too-few-items`, `already-judged`)."""
    key = job.payload.get("key")
    found = _candidates(conn, key, job.payload) if isinstance(key, str) else None
    if found is None:
        return [], "unknown-key"
    usable = [g for g in found if len(g) >= 2]
    if not usable:
        return [], "too-few-items"
    for group in usable:
        if not _judged(conn, group):
            return group, ""
    return [], "already-judged"


def _audience(item: items.Item) -> Optional[Set[str]]:
    """The repositories that see an item; None means every repository."""
    return None if item.user_scope else set(item.repos)


def _covers(keep: items.Item, absorbed: List[items.Item]) -> bool:
    """True when every repository that sees `keep` also saw one of the absorbed items."""
    seen = set()  # type: Set[str]
    for item in absorbed:
        audience = _audience(item)
        if audience is None:
            return True
        seen |= audience
    wide = _audience(keep)
    return wide is not None and wide <= seen


def _tombstoned_in(conn: sqlite3.Connection, item_id: str, repo_ids: Set[str]) -> Set[str]:
    """The repositories among `repo_ids` the item was removed from."""
    return {r for r in repo_ids
            if any(t.item_id == item_id and t.repo_id == r
                   for t in items.tombstones_for(conn, r))}


def _context(conn: sqlite3.Connection, deps: "Deps", keep: items.Item, repo_id: str) -> OpContext:
    return OpContext(conn=conn, repo_id=repo_id, tags=[], env_tag="", in_scope={keep.id: keep},
                     offered=set(), loaded_learned=set(), home=deps.home, prefix=deps.cfg.prefix,
                     max_skills=deps.cfg.max_skills_per_repo)


def _may_promote(group: List[items.Item]) -> bool:
    """Promotion to `user` scope needs independent origins: at least two distinct repositories
    the items were learned in (not the repositories that merely share them). A rule tied to a
    skill is about that skill, and an item that requires a stack or repository tag (any tag but
    an `os:` one) is about it, so neither is promoted."""
    if len({i.origin_repo for i in group}) < 2 or any(i.tied_to for i in group):
        return False
    return not any(items.stack_bound(i.requirements) for i in group)


def _destinations(conn: sqlite3.Connection, repos: List[str], user_scope: bool) -> Set[str]:
    """The repositories a merge result reaches: its own, or every known one when user-scoped."""
    return set(repos) | (set(db.repo_ids(conn)) if user_scope else set())


def _destination_problem(conn: sqlite3.Connection, keep: items.Item, group: Set[str],
                         destinations: Set[str], max_skills: int) -> str:
    """Why a merged skill cannot live in each destination, or "": another live skill of its
    name is in scope there, or the destination gains a skill it has no room for."""
    if keep.kind != "skill":
        return ""
    for repo_id in sorted(destinations):
        scope = items.in_scope(conn, repo_id, "skill")
        others = [i for i in scope if i.id not in group]
        if name_taken(keep.name, others):
            return "name-taken"
        held = any(i.id in group for i in scope)
        if not held and sum(1 for i in others if i.created_by_claudalyst) >= max_skills:
            return "skill-cap"
    return ""


def _final_key(keep: items.Item, patch: Optional[Tuple[str, str]]) -> str:
    """The lesson the merge result records: a skill's name, a rule's (patched) text."""
    if keep.kind == "skill":
        return keep.name
    return _patched(keep, patch)["text"] if patch else keep.text


def _plan(entry: Dict[str, Any], shown: Dict[str, items.Item], used: Set[str],
          deps: "Deps", lineage: _Lineage) -> Tuple[Optional[_Plan], str]:
    """The checked plan for one merge of the answer, or (None, reason code)."""
    keep_id, absorb_ids = entry["keep"], entry["absorb"]
    ids = [keep_id] + absorb_ids
    if any(i not in shown for i in ids):
        return None, "unknown-id"
    if keep_id in absorb_ids:
        return None, "keep-absorbed"
    if len(set(absorb_ids)) != len(absorb_ids):
        return None, "duplicate-id"
    if used & set(ids):
        return None, "reused-id"
    keep, absorb = shown[keep_id], [shown[i] for i in absorb_ids]
    group = [keep] + absorb
    if len({i.kind for i in group}) != 1:
        return None, "mixed-kinds"
    if lineage.kept_apart(group):
        return None, "copy-pair"  # a job queued before groups kept copies apart
    if keep.kind == "skill" and any(keep.files.get(name) != content
                                    for i in absorb for name, content in i.files.items()):
        return None, "files-differ"
    old, new = entry["old"], entry["new"]
    if (old is None) != (new is None) or (old is not None and not old):
        return None, "bad-patch"
    patch = (old, new) if old is not None and new is not None else None
    repos = sorted({r for i in group for r in i.repos})
    promote = entry["about"] == "user" and _may_promote(group)
    user_scope = promote or any(i.user_scope for i in group)
    if user_scope and not keep.user_scope and not promote:
        return None, "scope-widened"  # user scope only through a promotion that passes
    others = [i for i in shown.values() if i.id not in ids]
    if _leaks(lineage, group, others, patch, repos, user_scope):
        return None, "fork-scope"  # a local copy's wording stays where the copy lives
    conn = deps.conn
    everywhere = _destinations(conn, repos, user_scope)
    hidden = _tombstoned_in(conn, keep.id, everywhere)
    if hidden & set(repos) or any(_tombstoned_in(conn, i.id, everywhere) - hidden
                                  for i in absorb if user_scope):
        return None, "tombstoned-scope"
    if patch is not None:
        if not _covers(keep, absorb):
            return None, "shared-keep"
        if keep.kind == "rule":
            op = PatchRule(candidate=0, id=keep.id, old=patch[0], new=patch[1],
                           effect="confirms")  # type: Any
        else:
            op = PatchSkill(candidate=0, id=keep.id, old=patch[0], new=patch[1],
                            effect="confirms")
        for repo_id in repos or [keep.origin_repo]:
            verdict = check_operation(op, _context(conn, deps, keep, repo_id))
            if not verdict.ok:
                return None, verdict.reason or "refused"
    key = _final_key(keep, patch)
    if any(items.is_tombstoned(conn, keep.kind, key, r) for r in sorted(everywhere)):
        return None, "tombstoned"
    problem = _destination_problem(conn, keep, set(ids), everywhere,
                                   deps.cfg.max_skills_per_repo)
    if problem:
        return None, problem
    requirements = [r for r in keep.requirements if all(r in i.requirements for i in absorb)]
    return _Plan(keep, absorb, patch, user_scope, repos, requirements, list(shown)), ""


def _patched(keep: items.Item, patch: Tuple[str, str]) -> Dict[str, Any]:
    """The kept item's changed fields; the span occurs exactly once (the plan checked it)."""
    old, new = patch
    if keep.kind == "rule":
        return {"text": keep.text.replace(old, new, 1)}
    return {"description": keep.description.replace(old, new, 1),
            "body": keep.body.replace(old, new, 1)}


def _snapshot(item: items.Item) -> Dict[str, Any]:
    """What a merge leaves on the kept item and an undo compares: the merged fields and status."""
    state = {name: getattr(item, name) for name in _FIELDS}  # type: Dict[str, Any]
    state["repos"] = sorted(item.repos)
    state["requirements"] = list(item.requirements)
    state["files"] = dict(item.files)
    state["status"] = item.status
    return state


class MergeChanged(items.Conflict):
    """The kept item changed after the merge in a field the merge set."""


def _apply(deps: "Deps", plans: List[_Plan]) -> List[Tuple[items.Item, items.Item]]:
    """Apply every plan in one transaction, re-reading each item, and record each merge;
    returns (before, after) of each kept item. `Stale` is raised, and nothing written, when
    an item changed since the prompt."""
    conn = deps.conn
    done = []  # type: List[Tuple[items.Item, items.Item]]
    with db.transaction(conn):
        for plan in plans:
            keep = items.get(conn, plan.keep.id)
            if keep is None or keep.revision != plan.keep.revision:
                raise Stale("kept item changed: %s" % plan.keep.id)
            fresh = []  # type: List[items.Item]
            for was in plan.absorb:
                current = items.get(conn, was.id)
                if current is None or current.revision != was.revision:
                    raise Stale("absorbed item changed: %s" % was.id)
                fresh.append(current)
            # A merge recorded since the plan can leave every revision as it was (its kept
            # item already listed the repositories, and nothing was patched), so the lineage
            # is read again here, and so is each item the prompt showed: one that is neither
            # kept nor absorbed has no revision compared.
            lineage = _Lineage(conn)
            if lineage.kept_apart([keep] + fresh):
                raise Stale("a merge since the plan keeps these items apart: %s" % keep.id)
            others = []  # type: List[items.Item]
            if plan.patch is not None or plan.user_scope:
                ids = {keep.id} | {i.id for i in fresh}
                found = [items.get(conn, i) for i in plan.shown if i not in ids]
                others = [i for i in found if i is not None]
                if len(others) != len(found):
                    raise Stale("an item the prompt showed is gone: %s" % keep.id)
            if _leaks(lineage, [keep] + fresh, others, plan.patch, plan.repos, plan.user_scope):
                raise Stale("the merged item could take a local copy's wording out of its "
                            "repositories: %s" % keep.id)
            reach = _destinations(conn, plan.repos, plan.user_scope)
            key = _final_key(keep, plan.patch)
            if any(items.is_tombstoned(conn, keep.kind, key, r) for r in sorted(reach)):
                raise Stale("the merged lesson is tombstoned where it would live: %s" % keep.id)
            if _destination_problem(conn, keep, {keep.id} | {i.id for i in fresh}, reach,
                                    deps.cfg.max_skills_per_repo):
                raise Stale("the merged skill no longer fits where it would live: %s" % keep.id)
            changes = _patched(keep, plan.patch) if plan.patch else {}
            widened = plan.user_scope and not keep.user_scope
            merged = dataclasses.replace(
                keep, repos=list(plan.repos), requirements=list(plan.requirements),
                user_scope=plan.user_scope, files=dict(keep.files),
                user_pending=keep.user_pending and not plan.user_scope,
                status="unconfirmed" if changes or widened else keep.status, **changes)
            items.put(conn, merged)
            after = items.get(conn, keep.id)
            if after is None:
                raise RuntimeError("item vanished after merge: %s" % keep.id)
            items.queue_files(conn, after, keep if after.version != keep.version else None)
            latest_load = max([i.last_loaded for i in [keep] + fresh if i.last_loaded is not None],
                              default=None)
            items.carry_activity(conn, keep.id, latest_load,
                                 max(i.last_evidence for i in [keep] + fresh))
            before = dataclasses.asdict(keep)  # type: Dict[str, Any]
            before[_MERGED] = _snapshot(after)
            prior = []  # type: List[Dict[str, Any]]
            for gone in fresh:
                prior.append({"id": gone.id, "status": gone.status,
                              "replaced_by": gone.replaced_by})
                items.put(conn, dataclasses.replace(gone, status="archived", replaced_by=keep.id))
                items.record_change(conn, gone.id, None, "merged-into", deps.clock())
            items.record_change(conn, keep.id, None, "merged", deps.clock())
            db.merge_insert(conn, deps.clock(), keep.id, json.dumps(before), json.dumps(prior))
            done.append((keep, after))
    return done


def undo_merge(conn: sqlite3.Connection, merge_id: int) -> List[str]:
    """Reverse one recorded merge in one transaction; returns the ids of the absorbed items
    brought back (an absorbed item that is no longer archived under the kept item is left).
    The store files of the kept item (its merged version archived) and of each item brought
    back are queued (`items.queue_files`); the caller does them after the commit.

    The kept item gets its merged fields back (content as a new version, repositories,
    `user_scope`, requirements) and its status back unless the status changed since the merge;
    its stale flag, counters and times stay as they are. `MergeChanged` is raised, and nothing
    changed, when one of the merged fields changed again after the merge, so a later edit is never
    discarded. The merges of the kept item made after this one start from the restored fields; an
    earlier merge's snapshot is never changed. An already undone merge changes nothing."""
    row = db.merge_get(conn, merge_id)
    if row is None:
        raise KeyError(merge_id)
    if row["undone"] is not None:
        return []
    saved = json.loads(row["keep_before"])
    snapshot = saved.pop(_MERGED)
    before = items.Item(**saved)
    restored = []  # type: List[str]
    now = time.time()
    with db.transaction(conn):
        current = items.get(conn, before.id)
        if current is None or any(_snapshot(current)[n] != snapshot[n] for n in _FIELDS):
            raise MergeChanged("kept item changed since the merge: %s" % before.id)
        if _edited_before_a_later_merge(conn, merge_id, before.id, snapshot):
            raise MergeChanged("kept item changed between this merge and a later one: %s"
                               % before.id)
        status = before.status if current.status == snapshot["status"] else current.status
        back = dataclasses.replace(
            current, status=status, repos=list(before.repos), files=dict(before.files),
            requirements=list(before.requirements), user_scope=before.user_scope,
            user_pending=before.user_pending,
            text=before.text, why=before.why, name=before.name,
            description=before.description, body=before.body)
        items.put(conn, back)
        items.queue_files(conn, back, current if back.version != current.version else None)
        for entry in json.loads(row["absorbed"]):
            gone = items.get(conn, entry["id"])
            if gone is None or gone.status != "archived" or gone.replaced_by != before.id:
                continue
            revived = dataclasses.replace(gone, status=entry["status"],
                                          replaced_by=entry["replaced_by"])
            items.put(conn, revived)
            items.queue_files(conn, revived)
            items.record_change(conn, gone.id, None, "merge-undone", now)
            restored.append(gone.id)
        items.record_change(conn, before.id, None, "merge-undone", now)
        _refresh_later_merges(conn, merge_id, before)
        db.merge_set_undone(conn, merge_id, now)
    return restored


def _edited_before_a_later_merge(conn: sqlite3.Connection, merge_id: int, keep_id: str,
                                 snapshot: Dict[str, Any]) -> bool:
    """True when a later open merge of the kept item started from fields other than what this
    merge left: something changed them in between, and undoing this merge would discard it."""
    for other in db.merges_open(conn):
        if other["keep_id"] != keep_id or other["id"] <= merge_id:
            continue
        data = json.loads(other["keep_before"])
        data.pop(_MERGED, None)
        start = _snapshot(items.Item(**data))
        if any(start[n] != snapshot[n] for n in _FIELDS):
            return True
    return False


def _refresh_later_merges(conn: sqlite3.Connection, undone_id: int, back: items.Item) -> None:
    """After an undo, the merges of the kept item made after it start from the state it is in.

    A later merge cannot have changed the merged fields (the undo would have been refused), so
    its saved state and snapshot take the restored fields: undoing it must not bring this
    merge's content back. An earlier merge's snapshot is never touched: a person's edit between
    the two merges must keep blocking the earlier merge's undo, so it cannot be discarded."""
    fields = _snapshot(back)
    for other in db.merges_open(conn):
        if other["keep_id"] != back.id or other["id"] <= undone_id:
            continue
        data = json.loads(other["keep_before"])
        data[_MERGED].update({n: fields[n] for n in _FIELDS})
        data.update({n: fields[n] for n in _FIELDS})
        db.merge_set_before(conn, other["id"], json.dumps(data))


def _held(conn: sqlite3.Connection, item_id: str, keep_id: str) -> bool:
    """True when the item is still archived under the kept item."""
    item = items.get(conn, item_id)
    return item is not None and item.status == "archived" and item.replaced_by == keep_id


def restore_absorbed(conn: sqlite3.Connection, merge_id: int, item_id: str) -> None:
    """Bring one absorbed item back to its state before the merge and leave the merge in place.

    A merge whose absorbed items are all live again is closed (marked undone, with a `merge-closed`
    change on the kept item), so it is not kept open for good."""
    row = db.merge_get(conn, merge_id)
    if row is None:
        raise KeyError(merge_id)
    with db.transaction(conn):
        gone = items.get(conn, item_id)
        for entry in json.loads(row["absorbed"]):
            if (entry["id"] == item_id and gone is not None and gone.status == "archived"
                    and gone.replaced_by == row["keep_id"]):
                revived = dataclasses.replace(gone, status=entry["status"],
                                              replaced_by=entry["replaced_by"])
                items.put(conn, revived)
                items.queue_files(conn, revived)
                now = time.time()
                items.record_change(conn, item_id, None, "merge-item-restored", now)
                if not any(_held(conn, e["id"], row["keep_id"])
                           for e in json.loads(row["absorbed"])):
                    items.record_change(conn, row["keep_id"], None, "merge-closed", now)
                    db.merge_set_undone(conn, merge_id, now)
                return
    raise KeyError(item_id)


def open_merge_of(conn: sqlite3.Connection, item_id: str) -> Optional[Tuple[int, str]]:
    """(merge id, kept item id) of the newest merge not undone that left this item archived
    under the kept item; None when there is none."""
    item = items.get(conn, item_id)
    if item is None or item.status != "archived" or item.replaced_by is None:
        return None
    for row in db.merges_open(conn):
        if row["keep_id"] == item.replaced_by and any(
                entry["id"] == item_id for entry in json.loads(row["absorbed"])):
            return int(row["id"]), str(row["keep_id"])
    return None


def _reason(value: Any) -> str:
    return value if isinstance(value, str) and value in _REASONS else "similar"


def process_merge(job: Job, deps: "Deps") -> None:
    """Run one `merge` job: ask the write model which items of its group state one lesson, then
    apply the merges that pass every check. A runner or schema error, and an `items.Conflict`,
    propagate so the worker retries the job; a merge that fails a check is dropped and logged."""
    group, why = prepare_merge(deps.conn, job)
    if not group:
        log(deps.paths, "merge-skipped", job=job.id, reason=why)
        return
    cfg = deps.cfg
    answer = deps.runner.run(build_merge_prompt(group, _reason(job.payload.get("reason"))),
                             model=cfg.write_model, effort=cfg.write_effort,
                             schema=wire(MERGE_SCHEMA), timeout=cfg.model_timeout_s)
    check(answer, MERGE_SCHEMA)
    shown = {i.id: i for i in group}
    used = set()  # type: Set[str]
    plans = []  # type: List[_Plan]
    lineage = _Lineage(deps.conn)
    for index, entry in enumerate(answer["merges"]):
        plan, reason = _plan(entry, shown, used, deps, lineage)
        if plan is None:
            log(deps.paths, "merge-dropped", job=job.id, index=index, reason=reason)
            continue
        used.update([plan.keep.id] + [i.id for i in plan.absorb])
        plans.append(plan)
    # The merges, the judgment and this job's applied mark (`db.mark_job_applied`) commit as one.
    with db.transaction(deps.conn):
        applied = _apply(deps, plans) if plans else []
        db.meta_set(deps.conn, JUDGED_PREFIX + _group_key([i.id for i in group]),
                    _revisions(group))
        db.mark_job_applied(deps.conn, job.id)
    items.do_files(deps.conn, deps.paths, [after.id for _, after in applied])
    log(deps.paths, "merge-finished", job=job.id, merged=len(plans),
        absorbed=sum(len(p.absorb) for p in plans))
