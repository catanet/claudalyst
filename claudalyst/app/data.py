"""Store reads shared by screens and plain commands."""
import io
import json
import math
import os
import shlex
import time
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, TypedDict

from .. import (cli, config, db, explain, hook, items, jobs, lifecycle, polish, review, settings,
               worker, workspace)
from ..accounts import DEFAULT, config_root_for
from ..identity import Repo
from ..rules import tilde
from ..log import LOG_NAME


def account(ctx):
    acct = cli.shell_account(ctx.env, ctx.home)
    if acct is None or acct.skip_reason:
        raise review.Refused("account-unknown")
    return acct


@dataclass
class ItemRow:
    id: str
    state: str
    title: str
    scope: str
    kind: str
    age_days: int
    revision: int
    seen: str = ""  # "new" (never shown), "changed" (changed since it was seen) or "" (`unseen`)
    through: int = 0  # the newest change id when tagged: what showing the row marks as seen
    owner: str = ""  # the repository whose scope holds it, where a removal here applies


@dataclass
class ItemsPage:
    rows: List[ItemRow]
    page: int
    pages: int


# Browse filters on three facets at once; "all" leaves a facet open. Any state but Removed
# shows the learnings in scope; Removed shows the ones removed here.
FACETS = {
    "state": {"all": "All", "unconfirmed": "Unconfirmed", "confirmed": "Confirmed", "removed": "Removed"},
    "kind": {"all": "All", "rule": "Rules", "skill": "Skills"},
    "scope": {"all": "All", "repository": "This repository", "everywhere": "Everywhere"},
}
FACET_NAMES = {"state": "State", "kind": "Kind", "scope": "Scope"}
NO_FILTERS = {facet: "all" for facet in FACETS}
# The one-word filters of `list --filter`, as facet choices.
FILTER_FACETS = {"all": {}, "unconfirmed": {"state": "unconfirmed"}, "confirmed": {"state": "confirmed"},
                 "skills": {"kind": "skill"}, "rules": {"kind": "rule"}, "removed": {"state": "removed"}}
FILTERS = tuple(FILTER_FACETS)
ITEMS_PER_PAGE = 10
SORTS = {"updated": "Recently updated", "scope": "Scope (repo first)",
         "newest": "Newest first", "oldest": "Oldest first"}


SCOPE_TTL_S = 30.0  # how long a workspace's repositories, once found, are reused


@dataclass(frozen=True)
class Scope:
    """What Browse covers: the current folder's repository and, for a workspace (a folder
    outside Git, `workspace.discover`), the Git repositories inside it."""

    repo: Repo
    members: Tuple[workspace.Member, ...] = ()

    @property
    def ids(self) -> List[str]:
        return [self.repo.id] + [m.repo.id for m in self.members]

    def label(self, repo_id: str) -> str:
        """How a learning of the repository reads in Browse: "this repository", or a
        workspace repository's folder."""
        return next((m.label for m in self.members if m.repo.id == repo_id), "this repository")

    @property
    def name(self) -> str:
        """The header's name for the place: the repository, a workspace, or a plain folder."""
        if self.repo.git_top:
            return self.repo.identity
        if self.members:
            return "Multiple repositories (%d)" % len(self.members)
        return "Outside a repository"


def scope(ctx) -> Scope:
    """The current folder's scope. A workspace's repositories are found again only after
    `SCOPE_TTL_S`, as Browse reads its scope on every refresh."""
    repo = cli._target(ctx).repo
    cached = getattr(ctx, "_scope", None)
    now = time.monotonic()
    if cached is not None and cached[0] == repo.id and now - cached[1] < SCOPE_TTL_S:
        return Scope(repo, cached[2])
    members = tuple(workspace.discover(repo, ctx.home, cli.GIT_TIMEOUT_S))
    ctx._scope = (repo.id, now, members)
    return Scope(repo, members)


def _visible(conn, where: Scope, removed: bool) -> List[Tuple[items.Item, str]]:
    """Each learning in scope, or each one removed here, with the repository it belongs to
    here: the folder's own repository for its learnings and the `user` ones, else the
    workspace repository that holds it."""
    found = {}  # type: Dict[str, Tuple[items.Item, str]]
    for n, key in enumerate(where.ids):
        if not removed:
            for item in items.in_scope(conn, key):
                if n == 0 or not item.user_scope:
                    found.setdefault(item.id, (item, key))
            continue
        for tomb in items.tombstones_for(conn, key):
            item = items.get(conn, tomb.item_id)
            if item and ((n == 0 and item.user_scope) or tomb.repo_id == key or key in item.repos
                         or key == item.origin_repo):
                found.setdefault(item.id, (item, key))
    return list(found.values())


def move_item(ctx, item_id: str, revision: int, to: str) -> str:
    """Move a learning of this workspace folder to one of the repositories inside it, for a
    lesson filed under the folder that is about that repository: it leaves the folder and
    belongs to the repository, which becomes its origin when the folder was. Refused when the
    learning changed since it was shown (`stale`), is not the folder's own (`not-in-scope`),
    was removed in that repository (`removed-there`), or is a skill that the repository has no
    room for (`cap-reached`). Returns the repository's label."""
    where = scope(ctx)
    member = next((m for m in where.members if m.repo.id == to), None)
    if member is None:
        raise review.Refused("not-in-scope")
    with closing(ctx.connect()) as conn, db.transaction(conn):
        item = items.get(conn, item_id)
        if item is None or item.revision != revision:
            raise review.Refused("stale")
        if item.user_scope or where.repo.id not in item.repos or item.status == "removed":
            raise review.Refused("not-in-scope")
        if any(t.item_id == item_id and t.repo_id == to for t in items.tombstones_for(conn, to)):
            raise review.Refused("removed-there")
        if item.kind == "skill" and item.created_by_claudalyst and sum(
                1 for i in items.in_scope(conn, to, "skill")
                if i.created_by_claudalyst and i.id != item_id) >= ctx.cfg.max_skills_per_repo:
            raise review.Refused("cap-reached")
        db.repo_insert_if_absent(conn, db.RepoRow(
            id=member.repo.id, kind=member.repo.kind, identity=member.repo.stored_identity,
            root=member.repo.stored_root, common_dir=member.repo.stored_common_dir))
        item.repos = [r for r in item.repos if r != where.repo.id] + [to]
        if item.origin_repo == where.repo.id:
            item.origin_repo = to
        items.put(conn, item)
    return member.label


def move_targets(ctx) -> List[Tuple[str, str]]:
    """`(repository id, label)` of each repository a folder learning can move to."""
    return [(m.repo.id, m.label) for m in scope(ctx).members]


def _title(item: items.Item) -> str:
    return item.title or (item.name if item.kind == "skill" else db.derive_title(item.text) or "Untitled rule")


def _pairs(conn, where: Scope) -> List[Tuple[items.Item, bool, str]]:
    return ([(i, False, owner) for i, owner in _visible(conn, where, False)]
            + [(i, True, owner) for i, owner in _visible(conn, where, True)])


def _pool(ctx):
    """Every learning Browse can show, each with whether it was removed here and the
    repository it belongs to here."""
    where = scope(ctx)
    with closing(ctx.connect()) as conn:
        return _pairs(conn, where)


def unseen(conn, where: Scope) -> Dict[str, Tuple[str, int]]:
    """Each learning with a change the person has not seen, by id: "new" when it was never
    marked seen, else "changed", with its newest change id. The same review marks and the same
    repositories as the session-start count (`db.review_pending_in`), so the two agree."""
    return {item_id: ("changed" if db.review_mark(conn, item_id) else "new", newest)
            for item_id, newest in db.review_pending_in(conn, where.ids)}


def mark_shown(ctx, shown: Dict[str, int]) -> None:
    """Mark each learning seen through the change id it was shown at. A mark never moves back,
    and a change made after the learning was shown keeps its tag for next time."""
    if not shown:
        return
    with closing(ctx.connect()) as conn, db.transaction(conn):
        for item_id, through in shown.items():
            db.review_mark_set(conn, item_id, through)


def _fits(item, removed: bool, filters: Dict[str, str]) -> bool:
    state, kind, scope = (filters.get(facet, "all") for facet in ("state", "kind", "scope"))
    return ((state == "removed") == removed and state in ("all", "removed", item.status)
            and kind in ("all", item.kind) and scope in ("all", "everywhere" if item.user_scope else "repository"))


def browse_rows(ctx, filters: Dict[str, str], sort: str) -> Tuple[List[ItemRow], bool]:
    """The learnings the filters match, sorted, and whether any of them need display details. Each
    row carries its New or Changed tag (`unseen`)."""
    if sort not in SORTS or any(value not in FACETS.get(facet, {}) for facet, value in filters.items()):
        raise review.Refused("bad-page-or-filter")
    keys = {"updated": lambda i: (-i.updated, i.id), "scope": lambda i: (i.user_scope, -i.updated, i.id),
            "newest": lambda i: (-i.created, i.id), "oldest": lambda i: (i.created, i.id)}
    now = time.time()
    where = scope(ctx)
    with closing(ctx.connect()) as conn, worker.snapshot(conn):  # tags of the rows as shown
        pool, fresh = _pairs(conn, where), unseen(conn, where)
    matching = sorted(((i, removed, owner) for i, removed, owner in pool if _fits(i, removed, filters)),
                      key=lambda triple: keys[sort](triple[0]))
    rows = [ItemRow(i.id, "removed" if removed else "held" if i.user_pending else i.status,
                    _title(i),
                    "everywhere" if i.user_scope else where.label(owner), i.kind,
                    max(0, int((now - i.created) / cli.DAY_S)), i.revision,
                    *fresh.get(i.id, ("", 0)), owner=owner)
            for i, removed, owner in matching]
    return rows, any(polish.eligible(i) for i, removed, _ in matching if not removed)


def browse_items(ctx, filter: str, sort: str) -> Tuple[List[ItemRow], bool]:
    """`browse_rows` for one of the `list --filter` names."""
    if filter not in FILTER_FACETS:
        raise review.Refused("bad-page-or-filter")
    return browse_rows(ctx, FILTER_FACETS[filter], sort)


@dataclass
class FilterCounts:
    choices: Dict[Tuple[str, str], int]  # (facet, choice): learnings shown with the other filters kept
    total: int  # learnings in scope, or the ones removed here while the state filter is Removed


def filter_counts(ctx, filters: Dict[str, str]) -> FilterCounts:
    pool = _pool(ctx)
    removed_view = filters.get("state") == "removed"
    return FilterCounts({(facet, value): sum(_fits(i, removed, {**filters, facet: value}) for i, removed, _ in pool)
                         for facet, values in FACETS.items() for value in values},
                        sum(removed == removed_view for _, removed, _ in pool))


def item_rows(ctx, filter: str, sort: str) -> List[ItemRow]:
    rows, _ = browse_items(ctx, filter, sort)
    return rows


def page_rows(rows: List[ItemRow], page: int, per_page: int = ITEMS_PER_PAGE) -> ItemsPage:
    if page < 1:
        raise review.Refused("bad-page-or-filter")
    pages = max(1, math.ceil(len(rows) / per_page))
    start = (min(page, pages) - 1) * per_page
    return ItemsPage(rows[start:start + per_page], min(page, pages), pages)


def items_page(ctx, filter: str, page: int, per_page: int = ITEMS_PER_PAGE, *, sort: str = "updated") -> ItemsPage:
    return page_rows(item_rows(ctx, filter, sort), page, per_page)


class ItemDetail(TypedDict):
    id: str
    title: str
    kind: str
    status: str
    created: float
    updated: float
    text: str
    files: Dict[str, str]
    description: str
    why: str
    scope: str
    shared: bool
    removed: bool
    removal_scope: Optional[str]
    owner: str  # the repository whose scope holds it here (`ItemRow.owner`)
    revision: int
    versions: List[int]
    evidence_count: int
    dates: List[str]
    evidence: List[str]


def item_detail(ctx, item_id, *, opened=False, owner: Optional[str] = None) -> ItemDetail:
    """The learning as Browse shows it. In a workspace one learning can be live in one
    repository and removed in another: `owner` names the repository of the row that was
    opened, so its removal (and Restore) is the one shown; without it, a live one wins."""
    where = scope(ctx)
    with closing(ctx.connect()) as conn, (db.transaction(conn) if opened else nullcontext()):
        found = ([(i, o, False) for i, o in _visible(conn, where, False) if i.id == item_id]
                 + [(i, o, True) for i, o in _visible(conn, where, True) if i.id == item_id])
        if not found:
            raise review.Refused("not-in-scope")
        item, owner, removed_now = next((f for f in found if f[1] == owner), found[0])
        detail = ItemDetail(evidence=[], id=item.id, created=item.created, updated=item.updated,
                      status="removed" if removed_now else "held" if item.user_pending else item.status,
                      title=_title(item), kind=item.kind, text=item.body if item.kind == "skill" else item.text,
                      files=item.files, description=item.description, why=item.why,
                      scope="everywhere" if item.user_scope else where.label(owner),
                      shared=item.user_scope or len(item.repos) > 1, removed=removed_now,
                      removal_scope=owner if removed_now and item.status != "removed" else None,
                      owner=owner,
                      revision=item.revision, versions=[r[0] for r in conn.execute(
                          "SELECT version FROM versions WHERE item_id=? ORDER BY version", (item.id,))] + [item.version],
                      evidence_count=item.evidence_count, dates=[explain.clock(r[0]) for r in conn.execute(
                          "SELECT at FROM evidence WHERE item_id=? ORDER BY at", (item.id,))])
        if opened:
            detail["evidence"] = [explain.clock(e.at) + "  " + e.quote for e in items.evidence_for(conn, item_id) if e.quote]
            review.mark_seen(conn, [item.id])
        return detail


@dataclass
class QueueView:
    rows: List[dict]
    recent: List[dict]
    others: int
    used: int
    left: int
    cooldown: Optional[float]
    frees_at: Optional[float] = None
    usage: Optional[dict] = None  # the plan usage calls last reported (`worker.shown_usage`)
    held: Optional[float] = None  # the end of the credits pause in force (`worker.held_until`)
    usage_until: Optional[float] = None  # the usage limit's own reset (`worker.cooldown_until`)
    limit: int = 0  # the hourly budget `left` was counted against
    usage_since: Optional[float] = None  # when that limit's refusal was recorded
    # When a worker first met the problem file locking gives its account lock, and that
    # problem's reason code (`worker.lock_problem`).
    lock_failed: Optional[float] = None
    lock_reason: Optional[str] = None


def _settings(ctx):
    """ctx.cfg, read again from the file when the file changed since the last look."""
    try:
        info = os.stat(str(ctx.paths.config))
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)  # type: Optional[tuple]
    except OSError:
        stamp = None
    if getattr(ctx, "_settings_stamp", "unread") != stamp:
        ctx.cfg = config.load_config(ctx.paths.config)
        ctx._settings_stamp = stamp
    return ctx.cfg


def queue(ctx, now) -> QueueView:
    key = account(ctx).key
    # Settings read again only when the file changed, and before the budget is counted: a
    # refresh every two seconds must not log a bad file each time, nor go on with a choice
    # another shell replaced.
    _settings(ctx)
    all_jobs, whole = jobs.queue_scan(ctx.paths, None)
    earliest = {}
    for _, job in all_jobs:
        if job.session_id:
            earliest[job.session_id] = min(job.start_offset, earliest.get(job.session_id, job.start_offset))
    since = now - worker.HOUR_S
    with closing(ctx.connect()) as conn:
        starts = conn.execute("SELECT job_id, started " + db._COUNTED_RUNS + " ORDER BY started",
                              (db.account_value(key), since)).fetchall()
        counted = {r["job_id"] for r in starts}
        limit = ctx.cfg.hourly_job_budget
        left = max(0, limit - len(counted))
        def frees_at(runs) -> Optional[float]:
            return runs[-limit]["started"] + worker.HOUR_S if len(runs) >= limit else None
        frees = frees_at(starts)
        # The wait shown, the one a run from this view may end and the credits pause come from
        # one read of the store.
        with worker.snapshot(conn):
            cooldown, usage_until, usage_since = worker.wait_shown(ctx.paths, conn, ctx.cfg,
                                                                   key, fresh=False)
            held = worker.held_until(ctx.paths, conn, ctx.cfg, key, fresh=False) or None
        usage_until = usage_until or None
        usage = worker.shown_usage(ctx.paths, conn, key, now)
        lock_reason, lock_failed = worker.lock_problem(conn, key) or (None, None)
        rows = []
        for state, job in all_jobs:
            if job.account != key:
                continue
            row = None
            if state == "pending" and job.not_before > now:
                row = conn.execute("SELECT code, reason FROM runs WHERE job_id=? AND account=? AND finished IS NOT NULL",
                                   (job.id, db.account_value(key))).fetchone()
            earlier = bool(job.session_id and earliest[job.session_id] < job.start_offset)
            # A file that cannot be read may hold an earlier part, which a worker waits for,
            # and names first, even with another earlier part in view.
            unreadable = state == "pending" and not whole and _uncovered_before(conn, job)
            # The worker reuses a retry's own place, even when the limit was lowered.
            slot = frees
            if slot is not None and job.id in counted:
                slot = frees_at([r for r in starts if r["job_id"] != job.id])
            sentence = "Running" if state == "running" else explain.job_state(
                job, row, now, budget_left=1 if slot is None else 0, budget_frees_at=slot,
                earlier=earlier, cooldown_until=cooldown, held_until=held, unreadable=unreadable)
            items_count = 0
            if job.kind == polish.KIND:
                targets = job.payload.get("items")
                if isinstance(targets, dict):
                    items_count = len(targets)
                else:
                    sentence = explain.reason("bad-payload")
            rows.append(dict(id=job.id, session=(job.session_id or job.kind)[:10], kind=job.kind,
                             date=explain.clock(job.created), created_at=job.created,
                             size=max(0, (job.end_offset or 0)-job.start_offset), items=items_count,
                             state=state, description=sentence, budget_frees_at=slot))
        recent = []
        for r in conn.execute("SELECT * FROM runs WHERE account=? ORDER BY started DESC LIMIT ?",
                              (db.account_value(key), cli.RECENT_RUNS)):
            summary = json.loads(r["summary"] or "{}")
            recent.append(dict(id=r["job_id"], kind=run_kind(r["job_id"], summary),
                               outcome=r["outcome"] or "running", started=explain.clock(r["started"]),
                               started_at=r["started"],
                               duration=None if r["finished"] is None else round(r["finished"]-r["started"], 1),
                               reason=r["reason"], code=r["code"], exit_code=r["exit_code"], api_status=r["api_status"],
                               summary=summary))
    return QueueView(rows, recent, len(all_jobs)-len(rows), len(counted), left, cooldown, frees, usage,
                     held, usage_until, limit, usage_since, lock_failed, lock_reason)


def run_kind(job_id: str, summary: dict) -> str:
    """The job kind a run belongs to. Runs record it in their summary; older ones are told
    apart by their shape: segment ids carry a prefix, and only fill runs have a summary."""
    kind = summary.get("kind")
    if isinstance(kind, str) and kind:
        return kind
    if job_id.startswith("seg-"):  # jobs.segment_job_id
        return "segment"
    return polish.KIND if summary else "merge"


class Home(TypedDict):
    repository: str
    version: str  # the installed plugin version, or "unknown" (`lifecycle.version`)
    learnings: dict
    new: int  # learnings never shown, and changed since they were shown (`unseen`): together
    changed: int  # what the session-start line counts as new or changed
    proposals: int
    unconfirmed: int
    waiting: int
    running: int
    used: int
    left: int
    limit: int
    last_run: Optional[dict]
    plan: Optional[str]
    paused: bool
    initialized: bool
    # The Claude Code folder of this shell, shown with `~`, when no session from it was ever
    # recorded: its sessions may not load the plugin. None once one was.
    unseen_folder: Optional[str]
    install_command: str  # the command that installs the plugin for that folder


def home(ctx, *, queue_view=None) -> Home:
    where = scope(ctx)
    repo = where.repo
    with closing(ctx.connect()) as conn:
        counts = Counter((i.kind, i.status) for i, _ in _visible(conn, where, False))
        tags = Counter(tag for tag, _ in unseen(conn, where).values())
        row = db.repo_get(conn, repo.id)
        pending = sum(p.repo_id in where.ids for p in db.proposals(conn))
        paused = cli.effectively_paused(conn, repo.id, row)
        key = account(ctx).key
        recorded = conn.execute("SELECT 1 FROM sessions WHERE account = ? LIMIT 1",
                                (db.account_value(key),)).fetchone() is not None
    view = queue_view if queue_view is not None else queue(ctx, time.time())
    unseen_folder = None if recorded else tilde(str(config_root_for(key, ctx.home)), ctx.home)
    return Home(repository=where.name,
                version=lifecycle.version(),
                learnings={" ".join(k): n for k, n in counts.items()}, proposals=pending,
                new=tags["new"], changed=tags["changed"],
                unconfirmed=sum(n for (_, status), n in counts.items() if status != "confirmed"),
                waiting=sum(r["state"] == "pending" for r in view.rows), running=sum(r["state"] == "running" for r in view.rows),
                used=view.used, left=view.left, limit=view.limit, last_run=view.recent[0] if view.recent else None,
                plan=explain.plan_usage(view.usage, time.time(), resets=False), paused=paused, initialized=settings.initialized(ctx.paths.config),
                unseen_folder=unseen_folder,
                install_command=_install_command(key, ctx.home))


def _install_command(key: str, home) -> str:
    """The command that installs Claudalyst for the account's folder, as a person types it:
    `~/...` when that needs no quoting, else the quoted absolute path."""
    command = "claude plugin install claudalyst@claudalyst"
    if key == DEFAULT:
        return command
    folder = str(config_root_for(key, home))
    shown = tilde(folder, home)
    plain = shown.startswith("~/") and shlex.quote(shown[2:]) == shown[2:]
    typed = shown if plain else shlex.quote(folder)
    return "CLAUDE_CONFIG_DIR=%s %s" % (typed, command)


def _end_cooldown(ctx, view) -> None:
    """The person asked for the run: the usage-limit wait the view showed ends, and the worker
    tries once (`worker.end_wait`); a wait recorded since is kept, even one with the same
    reset. A credits pause stays until the setting changes."""
    if view.usage_until and view.usage_until > time.time():
        with closing(ctx.connect()) as conn:
            worker.end_wait(ctx.paths, conn, account(ctx).key, view.usage_until,
                            view.usage_since)


def _uncovered_before(conn, job: jobs.Job) -> bool:
    """True when an earlier part of the job's session may still be outstanding: a segment job
    that starts past where the session's ledger reaches (`db.ledger_reach`, committed work and
    recorded skips). Nothing can precede offset 0."""
    if job.kind != "segment" or not job.session_id or job.start_offset <= 0:
        return False
    return job.start_offset > db.ledger_reach(conn, job.session_id)


def _refuse_unread(ctx, job: jobs.Job, whole: bool) -> None:
    """Refuse a retry with `earlier-unreadable` when the scan was not whole and an earlier part
    of the job's session may be outstanding (`_uncovered_before`): a queue file that cannot
    be read may hold it, and a worker would make the job wait for it."""
    if not whole:
        with closing(ctx.connect()) as conn:
            if _uncovered_before(conn, job):
                raise review.Refused("earlier-unreadable")


def retry(ctx, job_id, shown=None):
    """Make one waiting job due now, with the earlier parts of its session it waits for, ending
    the account's usage-limit wait too: the one the `shown` view showed the person, else the
    one read here (`_end_cooldown`). Whether the job may be retried is always read afresh. It
    is refused (`not-pending`) when the job started or finished since the view, or when an
    earlier part could not be made due, or is held only by a reschedule (a `.moving` file, due
    or not, with no pending or running copy): a worker would make the job wait for that part
    again. The queue is scanned again before the job is made due, so an earlier part a
    reschedule hid from the first scan is still found. Both scans read every account's jobs,
    as a worker does, and refuse (`earlier-elsewhere`) while an earlier part waits under
    another account, whose jobs are left as they are; the first refuses before any job is made
    due. A job that cannot be moved now is not made due (`jobs.retry_now`). A queue file that
    cannot be read refuses it (`earlier-unreadable`) on either scan only where an earlier part
    may be outstanding (`_uncovered_before`)."""
    view = queue(ctx, time.time())
    if not any(r["id"] == job_id and r["state"] == "pending" for r in view.rows):
        raise review.Refused("not-pending")
    key = account(ctx).key
    queued, whole = jobs.queue_scan(ctx.paths, None, moving=True)
    target = next((job for state, job in queued if state == "pending" and job.id == job_id
                   and job.account == key), None)
    if target is None:
        raise review.Refused("not-pending")
    _refuse_unread(ctx, target, whole)  # only a segment job has earlier parts
    now = time.time()
    before = [(state, job) for state, job in queued if target.session_id and job.id != job_id
              and job.session_id == target.session_id and job.start_offset < target.start_offset]
    if any(state != "running" and job.account != key for state, job in before):
        raise review.Refused("earlier-elsewhere")  # before any job is made due
    earlier = {job.id for _, job in before if job.account == key}
    # The earlier parts first: a worker that claims the job the moment it is due then finds
    # nothing ahead of it still waiting. Each must be due, running or finished before the job
    # is made due. The account's wait ends last, and only for a job that was made due: until
    # then no worker takes any of them.
    for state, job in queued:
        if state == "pending" and job.id in earlier:
            jobs.retry_now(ctx.paths, job.id, now)
    if target.session_id:
        # Every earlier part, even one the first scan missed while a reschedule moved it, under
        # any account. A part seen only in a `.moving` file is claimable by no worker until it
        # is published, whatever time it carries.
        after, whole = jobs.queue_scan(ctx.paths, None, moving=True)
        _refuse_unread(ctx, target, whole)
        before = [(state, job) for state, job in after
                  if job.id != job_id and job.session_id == target.session_id
                  and job.start_offset < target.start_offset]
        if any(state != "running" and job.account != key for state, job in before):
            raise review.Refused("earlier-elsewhere")
        if any(state == "moving" or state == "pending" and job.not_before > now
               for state, job in before):
            raise review.Refused("not-pending")
    if not jobs.retry_now(ctx.paths, job_id, now):
        raise review.Refused("not-pending")
    _end_cooldown(ctx, view if shown is None else shown)


def capture_now(ctx) -> str:
    """Queue the recent part of this repository's latest session, as `claudalyst capture`
    does, and start a worker; the queued job's id. Refused as the command is."""
    from ..cli.capture import _capture
    out = io.StringIO()
    _capture([], ctx, out)
    return out.getvalue().strip().rpartition(" ")[2]


def run_now(ctx, shown=None) -> int:
    """Make every waiting job of this account due now, as `retry` does for one, ending the
    account's usage-limit wait too: the one the `shown` view showed the person, else the one
    read here. The jobs are read afresh, and one that cannot be moved now is skipped
    (`jobs.retry_now`). Returns how many were made due."""
    view = queue(ctx, time.time())
    due = [r["id"] for r in view.rows if r["state"] == "pending"]
    made = sum(jobs.retry_now(ctx.paths, job_id, time.time()) for job_id in due)
    if made:  # the wait ends only for work that was made due
        _end_cooldown(ctx, view if shown is None else shown)
    return made


def job_log(ctx, job_id):
    lines = []
    for name in (LOG_NAME + ".1", LOG_NAME):
        path = ctx.paths.logs / name
        if not path.is_file() or path.is_symlink():
            continue
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("job") == job_id:
                    lines.append("%s  %s" % (explain.clock(record.get("ts")), explain.event(record)))
    return lines


def proposals(ctx, page):
    ids = scope(ctx).ids
    with closing(ctx.connect()) as conn:
        return review.proposal_lines(conn, page, ids)


@dataclass
class BackfillPreview:
    sessions: int
    covered: int
    size: int
    hours: int


def backfill_preview(ctx, days: int) -> BackfillPreview:
    target = cli._target(ctx)
    acct = account(ctx)
    sessions = covered = size = 0
    now = time.time()
    with closing(ctx.connect()) as conn:
        row = db.repo_get(conn, target.repo.id)
        reason = cli.skip_reason(ctx.env, None, target.repo, cli.effectively_paused(conn, target.repo.id, row),
                                 ctx.cfg.exclude_globs)
        if reason:
            raise review.Refused(reason)
        queued = {j.id: j for _, j in jobs.queued_jobs(ctx.paths, None)}
        shrink = {j.payload.get("key") for j in queued.values() if j.account == acct.key and j.kind == "segment"}
        for sid, _, path, excluded in cli.discover_sessions(ctx, target, acct, now-days*cli.DAY_S):
            if excluded or hook._weaker_than_recorded(conn, sid, target.repo):
                continue
            start = db.ledger_get(conn, sid).enqueued_offset
            try:
                end = cli.complete_size(path, time.time, below=start)
                mark = db.meta_get(conn, hook.UNMEASURED + sid)
                if mark is not None:
                    cut, left = hook._paused_end(str(path), mark, end, min(start, end) if end >= start else 0,
                                                path.stat().st_size)
                    if left is not None and cut < end:
                        continue
                    if end >= start:
                        start = max(start, cut)
                generation = db.ledger_generation(conn, sid)
                while start < end:
                    prior = queued.get(jobs.segment_job_id(sid, start, generation))
                    if prior is None or prior.end_offset is None or prior.end_offset <= start:
                        break
                    start = min(end, prior.end_offset)
                if end < start and "shrunk:" + sid in shrink:
                    continue
            except OSError:
                continue
            sessions += 1
            covered += end == start
            size += max(0, end-start)
        used = db.runs_since(conn, acct.key, now-worker.HOUR_S)
    return BackfillPreview(sessions, covered, size,
                           math.ceil((sessions-covered+used)/ctx.cfg.hourly_job_budget) if sessions > covered else 0)
