"""Applying checked rule and skill operations to the store.

`apply_operations` must not be called inside an open transaction (RuntimeError): a
failure has to roll back everything this function wrote. It runs every operation of
one answer inside a single database transaction through `items` functions only, so
either all of them are stored or none is. File work is recorded in the same transaction
(`items.queue_files`) and done after the commit (`items.do_files`): the previous version of each
patched skill is archived, then every created or patched skill is mirrored into the store. The
rows are the source of truth. A failure of that file work (an `OSError`) propagates after the
data is stored, and the work left undone stays recorded: the next sync does it. Delivery to
repository folders renders from the rows; every version's content stays in the `versions`
table.

Every operation re-reads the item it changes inside the transaction. An
`items.Conflict` raised by `items` rolls everything back and propagates, so the
caller can retry the job. `Stale`, a subclass of `items.Conflict`, is raised when the
stored state no longer fits an operation.

A `Share` re-reads the item inside the transaction and raises `Stale` when
`validate.share_problem` refuses it (no longer live, user-scoped, the item or its lesson
tombstoned for the repository, its skill name taken there, no room under `max_skills`); it adds
the repository and records the candidate's evidence with the segment reference. An
`Unshare` raises `Stale` unless the live item is `user`-scoped, or in scope through this repository
and also lives in another; it adds a contradiction and evidence, removes the repository and
tombstones the item for it, so it is not offered or delivered here again.

A retire, or a patch with `effect` `contradicts`, of an item that is not user-scoped and also
lives in another repository raises `Stale`: only an `Unshare` may take it out of this one. So
does any patch of such an item, and any patch or retire of a `user`-scoped item, from a
repository other than its origin: the operations come from a session's writer
(`validate.may_change`).

A new `user` rule (`about` "user", not tied) follows the `personal_rules` setting
(`ctx.personal_rules`, else the store's configuration). With `hold` (the default) it is held in
its origin repository (`user_pending`, scoped to this repository) until it is earned: confirmed
by the person (`review`), or learned again in another repository's session (an equal new `user`
rule there, or a share), which promotes it to `user` scope (`items.promote_pending`). With
`immediate` it is `user`-scoped at once: live everywhere, unconfirmed. A new rule that states a
live rule again (`_equal_rule`: its text equal after `items.rule_key`, which keeps symbols such as
`<` and `=`, the same `tied_to`, and for a `user` rule a `user`-scoped or held rule) is not
created again: the candidate's evidence (and, for a quote-checked candidate, a confirmation)
goes to the existing rule instead.

Evidence keeps the candidate's quote only when it lies in a typed user line the candidate
cites (`ctx.user_lines`, `validate.quote_found`) and holds no secret or home path; otherwise
the quote is stored as None. A skip with `covered_by` counts a confirmation (and evidence) only
for a quote-checked candidate (`validate.QUOTED_TYPES`); any other covered skip changes
nothing. A retire, and a covered skip, act only on the candidate's `target` when it names one
(by id, or a skill by its name with or without the prefix): otherwise the retire is `ignored` and
the skip is a plain skip. Every created or patched item is scanned whole for secrets and home paths
(`validate.item_scan_problem`) before it is stored, or `Stale` is raised. A new rule raises
`Stale` when its text is tombstoned where it would live (any repository for a user-wide rule). A
patched rule's complete text is checked again inside the transaction (`validate.rule_text_problem`:
one line, the word and character limits, and the tombstones of this repository and of every
repository it lives in, any repository for a user-wide rule), or `Stale` is raised.

A retire whose `replaced_by` names an existing rule raises `Stale` unless that rule is still live
and in scope, read inside the transaction. A retire whose replacement (the named rule, or the rule
a `candidate:<n>` resolves to, which is an existing rule when the create states it again) is a
rule this call retires, itself included, is `ignored` whatever order the retires run in: no rule
is archived under a replacement archived in the same call.

A `PatchRule.old` is a span that must start at exactly one position of the stored text at
apply time (overlapping matches count, `validate.occurs_once`); the new text is the stored text
with that occurrence replaced by `new`. Patch and retire targets are resolved through
`items.in_scope` inside the transaction: a patch needs a live rule in scope, a retire a live or
archived one; anything else raises `Stale`. A patch whose `new` equals `old` raises `ValueError` before any write.

A `CreateSkill` is scoped to the repository whatever its `about` says, starts unconfirmed and
carries its supporting files; it raises `Stale` when a live skill of the same normalized name
is in scope, the name is tombstoned, or the repository holds `max_skills` live Claudalyst
skills. A `PatchSkill` needs a live skill created by Claudalyst in
scope. Without `file` its `old` must start at exactly one position of the description and body
together (the occurrence is replaced); with `file` and a non-empty `old` at exactly one position
of that file; with `file` and an empty `old` the file is added and must not exist. A patch sets
the status back to unconfirmed and advances the version. The merged result must still pass
`validate.check_skill_content` (description, sections, sizes, file names), or `Stale` is
raised, so a job retries against fresh state rather than storing an over-limit skill. Only the
version a patch call found live is archived: when one call patches a skill twice, the state in
between is never archived. Every file name must pass
`skillfile.safe_relative_path`, or `ValueError` is raised before any write.

The transaction first calls `ctx.check`, when given, under the write lock it holds: an exception
it raises rolls the transaction back and propagates before anything is written. What the check
reads, such as the pause history the pipeline's gate reads, cannot change until the operations
are stored or refused. The transaction then records the segment as applied
(`items.claim_segment`, a unique row per segment reference). When it already was, by another run
of the same segment, nothing is applied and the result is empty.

Operations are applied in a fixed order whatever order the answer lists them in:
creates (rules, then skills), patches (rules, then skills), retires, shares, unshares, then
skips, each in a total order. A `replaced_by` of the
form `candidate:<n>` resolves to the first rule created from candidate n in this call
(creates of one candidate are ordered by text, `about`, `tied_to`, `why`, requirements).

`Applied.action` is one of:
  created    a rule or skill was created (status unconfirmed)
  patched    a rule's text or a skill's content changed (new version, status unconfirmed)
  retired    a rule was archived
  shared     this repository was added to an item of other repositories
  unshared   this repository was removed from an item that also lives elsewhere, and the item
             was tombstoned for it
  confirmed  a skip, or a new rule equal to an existing one, counted as a confirmation of it
  evidence   a new rule equal to an existing one added only evidence to it
  ignored    nothing changed: the rule was already archived, the repository already holds
             the shared item, the skip's `covered_by` is not a live item in scope for the
             repository, or the retire is not of the candidate's target or its replacement
             is a rule this call retires
A skip without `covered_by` changes nothing and is not listed.

Besides the records `items.put` and `items.set_status` write, each confirmation,
contradiction and evidence row gets a `confirmed`, `contradicted` or `evidence`
change record, and a patch that changes the status records `status:unconfirmed`.
"""

import dataclasses
import sqlite3
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set

from . import db, items
from .config import Config, load_config
from .operations import (_CANDIDATE_REF, Candidate, CreateRule, CreateSkill, Operation, PatchRule,
                         PatchSkill, RetireRule, Share, Skip, Unshare)
from .paths import StorePaths
from .skillfile import safe_relative_path
from .validate import (QUOTED_TYPES, check_skill_content, item_scan_problem, may_change, name_taken,
                       occurs_once, once_in_either, quote_found, rule_text_problem,
                       rule_tombstoned, scan_problem, share_problem)

_DEFAULT_MAX_SKILLS = Config().max_skills_per_repo
_DEFAULT_PREFIX = Config().prefix


class Stale(items.Conflict):
    """The stored item no longer matches what the operation was written against."""


@dataclass
class ApplyContext:
    conn: sqlite3.Connection
    paths: StorePaths
    repo_id: str
    session_id: str
    segment_ref: str
    at: float
    candidates: List[Candidate]
    user_lines: Dict[int, str] = field(default_factory=dict)  # the segment's typed user lines
    home: str = ""
    max_skills: int = _DEFAULT_MAX_SKILLS
    prefix: str = _DEFAULT_PREFIX
    personal_rules: Optional[str] = None  # `hold` or `immediate`; None reads the configuration
    job_id: Optional[str] = None  # marked as applied in part (`db.mark_job_applied`)
    check: Optional[Callable[[], None]] = None  # called first inside the write transaction


@dataclass
class _Files:
    """The skills whose file work this call recorded, and those whose previous version it
    queued for the archive."""

    archived: List[str] = field(default_factory=list)
    touched: List[str] = field(default_factory=list)


@dataclass
class Applied:
    op: str
    item_id: str
    action: str


def _record(ctx: ApplyContext, item_id: str, action: str) -> None:
    items.record_change(ctx.conn, item_id, None, action, ctx.at)


def _count(ctx: ApplyContext, item_id: str, confirmations: int = 0, contradictions: int = 0) -> None:
    items.bump(ctx.conn, item_id, confirmations=confirmations, contradictions=contradictions)
    _record(ctx, item_id, "confirmed" if confirmations else "contradicted")


def _quote(ctx: ApplyContext, candidate: int) -> Optional[str]:
    """The candidate's quote when it lies in a typed line it cites and holds no secret or home
    path, else None."""
    c = ctx.candidates[candidate]
    if c.quote is None or not quote_found(c.quote, ctx.user_lines, c.evidence):
        return None
    return None if scan_problem(c.quote, ctx.home) is not None else c.quote


def _scanned(ctx: ApplyContext, item: items.Item) -> None:
    """Raise `Stale` when the complete item holds a secret or a home path."""
    problem = item_scan_problem(item, ctx.home)
    if problem is not None:
        raise Stale("the resulting item holds a %s: %s" % (problem, item.id))


def _evidence(ctx: ApplyContext, item_id: str, candidate: int) -> None:
    quote = _quote(ctx, candidate)
    items.add_evidence(ctx.conn, item_id, items.Evidence(ctx.session_id, ctx.segment_ref, quote, ctx.at))
    _record(ctx, item_id, "evidence")


def _target(ctx: ApplyContext, item_id: str, statuses, kind: str = "rule") -> Optional[items.Item]:
    """The item of the kind if it is in scope for this repository with one of the statuses, read now."""
    for item in items.in_scope(ctx.conn, ctx.repo_id, kind=kind, statuses=statuses):
        if item.id == item_id:
            return item
    return None


def _refuse_shared(ctx: ApplyContext, item: items.Item, effect: str) -> None:
    """An item other repositories hold is never contradicted from here, and changed only from
    its origin repository."""
    if not may_change(item, ctx.repo_id, effect, True):
        raise Stale("item is shared with other repositories: %s" % item.id)


def _off_target(ctx: ApplyContext, candidate: int, item: Optional[items.Item],
                item_id: str) -> bool:
    """True when the candidate names a `target` that is not this item."""
    target = ctx.candidates[candidate].target
    if not target or target == item_id:
        return False
    return not (item is not None and item.kind == "skill"
                and target in (item.name, ctx.prefix + item.name))


def _equal_rule(ctx: ApplyContext, op: CreateRule, user_scope: bool) -> Optional[items.Item]:
    """A live rule the create states again, else None: its text equal after `items.rule_key`,
    tied to the same skill, and of the same reach. A `user` rule matches only a `user`-scoped
    rule in scope or one held until earned (here or in another repository); any other rule
    matches a rule in scope."""
    key = items.rule_key(op.text)
    if not key:
        return None

    def same(item: items.Item) -> bool:
        return (item.kind == "rule" and item.tied_to == op.tied_to
                and items.rule_key(item.text) == key
                and (not user_scope or item.user_scope or item.user_pending))

    for item in items.in_scope(ctx.conn, ctx.repo_id, kind="rule"):
        if same(item):
            return item
    if user_scope:
        for item in items.live(ctx.conn):
            if item.user_pending and item.origin_repo != ctx.repo_id and same(item):
                return item
    return None


def _earned(ctx: ApplyContext, item: items.Item) -> None:
    """Promote a held `user` rule that gained evidence in a repository other than its origin."""
    if item.user_pending and item.origin_repo != ctx.repo_id:
        items.promote_pending(ctx.conn, item.id)


def _create(ctx: ApplyContext, op: CreateRule) -> Applied:
    user_scope = op.about == "user" and op.tied_to is None
    same = _equal_rule(ctx, op, user_scope)
    if same is not None:
        quoted = ctx.candidates[op.candidate].type in QUOTED_TYPES
        if quoted:
            _count(ctx, same.id, confirmations=1)
        _evidence(ctx, same.id, op.candidate)
        _earned(ctx, same)
        return Applied("create_rule", same.id, "confirmed" if quoted else "evidence")
    if user_scope and items.stack_bound(op.requirements):
        raise Stale("a rule about the person requires a stack tag")
    at_once = user_scope and ctx.personal_rules == "immediate"
    item = items.Item(
        id=items.new_id("rule"), kind="rule", status="unconfirmed", user_scope=at_once,
        repos=[] if at_once else [ctx.repo_id], requirements=list(op.requirements),
        origin_repo=ctx.repo_id, title=op.title, description=op.description, text=op.text, why=op.why,
        tied_to=op.tied_to, created=ctx.at,
        updated=ctx.at, user_pending=user_scope and not at_once)
    if rule_tombstoned(ctx.conn, op.text, ctx.repo_id, user_scope):
        raise Stale("the rule's text is tombstoned where it would live")
    _scanned(ctx, item)
    items.put(ctx.conn, item)
    _evidence(ctx, item.id, op.candidate)
    return Applied("create_rule", item.id, "created")


def _patch(ctx: ApplyContext, op: PatchRule) -> Applied:
    item = _target(ctx, op.id, items.LIVE)
    if item is None:
        raise Stale("rule is not live and in scope: %s" % op.id)
    _refuse_shared(ctx, item, op.effect)
    if not op.old or not occurs_once(item.text, op.old):
        raise Stale("old text does not occur exactly once: %s" % op.id)
    changed_status = item.status != "unconfirmed"
    if op.title is not None:
        item.title = op.title
    item.text = item.text.replace(op.old, op.new, 1)
    item.status = "unconfirmed"
    problem = rule_text_problem(ctx.conn, item.text, [ctx.repo_id] + item.repos, item.user_scope)
    if problem is not None:
        raise Stale("the patched rule no longer passes the checks (%s): %s"
                    % (problem.reason, op.id))
    _scanned(ctx, item)
    items.put(ctx.conn, item)
    if changed_status:
        _record(ctx, op.id, "status:unconfirmed")
    if op.effect == "confirms":
        _count(ctx, op.id, confirmations=1)
    else:
        _count(ctx, op.id, contradictions=1)
    _evidence(ctx, op.id, op.candidate)
    return Applied("patch_rule", op.id, "patched")


def _create_skill(ctx: ApplyContext, op: CreateSkill, files: _Files) -> Applied:
    scope = items.in_scope(ctx.conn, ctx.repo_id, kind="skill")
    if name_taken(op.name, scope):
        raise Stale("a live skill of this name is already in scope")
    if items.is_tombstoned(ctx.conn, "skill", op.name, ctx.repo_id):
        raise Stale("the skill name is tombstoned")
    if sum(1 for i in scope if i.created_by_claudalyst) >= ctx.max_skills:
        raise Stale("the repository holds as many skills as it may")
    item = items.Item(
        id=items.new_id("skill"), kind="skill", status="unconfirmed", user_scope=False,
        repos=[ctx.repo_id], requirements=list(op.requirements), origin_repo=ctx.repo_id,
        name=op.name, title=op.title, description=op.description, body=op.body, files=dict(op.files),
        created=ctx.at, updated=ctx.at)
    _scanned(ctx, item)
    items.put(ctx.conn, item)
    _evidence(ctx, item.id, op.candidate)
    items.queue_files(ctx.conn, item)
    files.touched.append(item.id)
    return Applied("create_skill", item.id, "created")


def _patched_content(item: items.Item, op: PatchSkill) -> None:
    """Replace the single occurrence of `op.old` (or add the named file) in the item."""
    if op.file is not None and op.old:
        current = item.files.get(op.file)
        if current is None or not occurs_once(current, op.old):
            raise Stale("old text does not occur exactly once in the file: %s" % item.id)
        item.files[op.file] = current.replace(op.old, op.new, 1)
    elif op.file is not None:
        if op.file in item.files:
            raise Stale("file already exists: %s" % item.id)
        item.files[op.file] = op.new
    else:
        if not op.old or not once_in_either(item.description, item.body, op.old):
            raise Stale("old text does not occur exactly once: %s" % item.id)
        item.description = item.description.replace(op.old, op.new, 1)
        item.body = item.body.replace(op.old, op.new, 1)


def _patch_skill(ctx: ApplyContext, op: PatchSkill, files: _Files) -> Applied:
    item = _target(ctx, op.id, items.LIVE, kind="skill")
    if item is None or not item.created_by_claudalyst:
        raise Stale("skill is not a live Claudalyst skill in scope: %s" % op.id)
    _refuse_shared(ctx, item, op.effect)
    before = dataclasses.replace(item, files=dict(item.files))
    item.files = dict(item.files)
    _patched_content(item, op)
    problem = check_skill_content(item.description, item.body, item.files)
    if problem is not None:
        raise Stale("the patched skill no longer passes the checks (%s): %s" % (problem.reason, op.id))
    _scanned(ctx, item)
    changed_status = item.status != "unconfirmed"
    item.status = "unconfirmed"
    items.put(ctx.conn, item)
    replaced = None
    if item.version != before.version and before.id not in files.archived:
        files.archived.append(before.id)
        replaced = before
    items.queue_files(ctx.conn, item, replaced)
    files.touched.append(item.id)
    if changed_status:
        _record(ctx, op.id, "status:unconfirmed")
    if op.effect == "confirms":
        _count(ctx, op.id, confirmations=1)
    else:
        _count(ctx, op.id, contradictions=1)
    _evidence(ctx, op.id, op.candidate)
    return Applied("patch_skill", op.id, "patched")


def _retire(ctx: ApplyContext, op: RetireRule, created: Dict[int, str],
            retiring: Set[str]) -> Applied:
    """Archive the rule, unless its replacement is a rule this call retires (`retiring`, the
    rule itself included): then nothing is replaced and the retire is ignored."""
    if (_off_target(ctx, op.candidate, None, op.id)
            or _target(ctx, op.id, ("archived",)) is not None):
        return Applied("retire_rule", op.id, "ignored")
    item = _target(ctx, op.id, items.LIVE)
    if item is None:
        raise Stale("rule is not in scope: %s" % op.id)
    _refuse_shared(ctx, item, "contradicts")
    replacement = op.replaced_by
    if replacement is not None:
        match = _CANDIDATE_REF.match(replacement)
        if match:
            replacement = created.get(int(match.group(1)))
            if replacement is None:
                raise ValueError("replacement candidate created no rule: %s" % op.replaced_by)
        if replacement in retiring:
            return Applied("retire_rule", op.id, "ignored")
        if not match and _target(ctx, replacement, items.LIVE) is None:
            raise Stale("replacement is not a live rule in scope: %s" % replacement)
        item.replaced_by = replacement
        items.put(ctx.conn, item)
    items.set_status(ctx.conn, op.id, "archived")
    _count(ctx, op.id, contradictions=1)
    _evidence(ctx, op.id, op.candidate)
    return Applied("retire_rule", op.id, "retired")


def _share(ctx: ApplyContext, op: Share) -> Applied:
    """Add this repository to a live item of other repositories, with the candidate's evidence."""
    item = items.get(ctx.conn, op.id)
    if item is None:
        raise Stale("item is not live and shareable: %s" % op.id)
    if ctx.repo_id in item.repos and item.status in items.LIVE and not item.user_scope:
        return Applied("share", op.id, "ignored")
    problem = share_problem(ctx.conn, item, ctx.repo_id, items.in_scope(ctx.conn, ctx.repo_id),
                            ctx.max_skills)
    if problem is not None:
        raise Stale("item cannot be shared here (%s): %s" % (problem, op.id))
    _evidence(ctx, op.id, op.candidate)
    if not (item.user_pending and items.promote_pending(ctx.conn, op.id)):
        items.add_repo(ctx.conn, op.id, ctx.repo_id)
    return Applied("share", op.id, "shared")


def _unshare(ctx: ApplyContext, op: Unshare) -> Applied:
    """Remove this repository from a live item that also lives elsewhere (a `user` item lives
    everywhere), and tombstone it here."""
    item = _target(ctx, op.id, items.LIVE, kind="rule") or _target(ctx, op.id, items.LIVE, kind="skill")
    if item is None or (not item.user_scope and (
            ctx.repo_id not in item.repos or not set(item.repos) - {ctx.repo_id})):
        raise Stale("item is not shared into this repository: %s" % op.id)
    _count(ctx, op.id, contradictions=1)
    _evidence(ctx, op.id, op.candidate)
    items.tombstone(ctx.conn, item, ctx.repo_id)
    return Applied("unshare", op.id, "unshared")


def _skip(ctx: ApplyContext, skip: Skip) -> List[Applied]:
    if not skip.covered_by or ctx.candidates[skip.candidate].type not in QUOTED_TYPES:
        return []
    live = {i.id: i for i in items.in_scope(ctx.conn, ctx.repo_id)}
    if skip.covered_by not in live:
        return [Applied("skip", skip.covered_by, "ignored")]
    if _off_target(ctx, skip.candidate, live[skip.covered_by], skip.covered_by):
        return []  # a covering item other than the candidate's target: a plain skip
    _count(ctx, skip.covered_by, confirmations=1)
    _evidence(ctx, skip.covered_by, skip.candidate)
    return [Applied("skip", skip.covered_by, "confirmed")]


def _check_skill_paths(op: Operation) -> None:
    if isinstance(op, CreateSkill):
        names = list(op.files)
    elif isinstance(op, PatchSkill) and op.file is not None:
        names = [op.file]
    else:
        return
    if not all(safe_relative_path(name) for name in names):
        raise ValueError("unsafe supporting file name: %s" % type(op).__name__)


def _write_files(ctx: ApplyContext, files: _Files) -> None:
    if files.touched:
        items.do_files(ctx.conn, ctx.paths, files.touched)


def apply_operations(ctx: ApplyContext, ops: List[Operation], skips: List[Skip]) -> List[Applied]:
    """Apply the operations and skips of one answer all together or not at all. The job in
    `ctx.job_id` is marked as having applied part of its work (`db.mark_job_applied`, not
    complete: the job's own commit that ends it says that) in the same transaction."""
    if ctx.conn.in_transaction:
        raise RuntimeError("apply_operations must not run inside an open transaction")
    if ctx.personal_rules is None:
        ctx = dataclasses.replace(ctx, personal_rules=load_config(ctx.paths.config).personal_rules)
    for op in ops:
        if not isinstance(op, (CreateRule, PatchRule, RetireRule, CreateSkill, PatchSkill, Share,
                               Unshare)):
            raise ValueError("not an applicable operation: %s" % type(op).__name__)
        if isinstance(op, (PatchRule, PatchSkill)) and op.old and op.new == op.old:
            raise ValueError("patch changes nothing: %s" % op.id)
        _check_skill_paths(op)
    creates = sorted((o for o in ops if isinstance(o, CreateRule)),
                     key=lambda o: (o.candidate, o.text, o.about, o.tied_to or "", o.why,
                                    tuple(o.requirements)))
    skill_creates = sorted((o for o in ops if isinstance(o, CreateSkill)),
                           key=lambda o: (o.candidate, o.name, o.description))
    patches = sorted((o for o in ops if isinstance(o, PatchRule)),
                     key=lambda o: (o.candidate, o.id, o.old, o.new))
    skill_patches = sorted((o for o in ops if isinstance(o, PatchSkill)),
                           key=lambda o: (o.candidate, o.id, o.file or "", o.old, o.new))
    retires = sorted((o for o in ops if isinstance(o, RetireRule)),
                     key=lambda o: (o.candidate, o.id, o.replaced_by or ""))
    shares = sorted((o for o in ops if isinstance(o, Share)), key=lambda o: (o.candidate, o.id))
    unshares = sorted((o for o in ops if isinstance(o, Unshare)), key=lambda o: (o.candidate, o.id))
    result = []  # type: List[Applied]
    created = {}  # type: Dict[int, str]
    files = _Files()
    with db.transaction(ctx.conn):
        if ctx.check is not None:
            ctx.check()  # under the write lock: what it reads stays so until the commit
        if not items.claim_segment(ctx.conn, ctx.segment_ref, ctx.at):
            return []  # another run applied this segment: nothing is applied twice
        if ctx.job_id:
            db.mark_job_applied(ctx.conn, ctx.job_id, complete=False)
        for create in creates:
            applied = _create(ctx, create)
            created.setdefault(create.candidate, applied.item_id)
            result.append(applied)
        result.extend(_create_skill(ctx, op, files) for op in skill_creates)
        result.extend(_patch(ctx, op) for op in patches)
        result.extend(_patch_skill(ctx, op, files) for op in skill_patches)
        retiring = {op.id for op in retires}
        result.extend(_retire(ctx, op, created, retiring) for op in retires)
        result.extend(_share(ctx, op) for op in shares)
        result.extend(_unshare(ctx, op) for op in unshares)
        for skip in sorted(skips, key=lambda s: (s.candidate, s.covered_by or "")):
            result.extend(_skip(ctx, skip))
    _write_files(ctx, files)
    return result
