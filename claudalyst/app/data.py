"""Store reads shared by screens and plain commands."""
import json
import math
import time
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, TypedDict

from .. import cli, db, explain, hook, items, jobs, polish, review, settings, worker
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


def _visible(conn, repo, removed):
    key = repo.id
    if not removed:
        return [item for item in items.in_scope(conn, key) if repo.git_top or item.user_scope]
    found = {}
    for tomb in items.tombstones_for(conn, key):
        item = items.get(conn, tomb.item_id)
        if item and (item.user_scope or repo.git_top and
                     (tomb.repo_id == key or key in item.repos or key == item.origin_repo)):
            found[item.id] = item
    return list(found.values())


def _title(item: items.Item) -> str:
    return item.title or (item.name if item.kind == "skill" else db.derive_title(item.text) or "Untitled rule")


def _pool(ctx):
    """Every learning Browse can show, each with whether it was removed here."""
    repo = cli._target(ctx).repo
    with closing(ctx.connect()) as conn:
        return ([(i, False) for i in _visible(conn, repo, False)] +
                [(i, True) for i in _visible(conn, repo, True)])


def _fits(item, removed: bool, filters: Dict[str, str]) -> bool:
    state, kind, scope = (filters.get(facet, "all") for facet in ("state", "kind", "scope"))
    return ((state == "removed") == removed and state in ("all", "removed", item.status)
            and kind in ("all", item.kind) and scope in ("all", "everywhere" if item.user_scope else "repository"))


def browse_rows(ctx, filters: Dict[str, str], sort: str) -> Tuple[List[ItemRow], bool]:
    """The learnings the filters match, sorted, and whether any of them need display details."""
    if sort not in SORTS or any(value not in FACETS.get(facet, {}) for facet, value in filters.items()):
        raise review.Refused("bad-page-or-filter")
    keys = {"updated": lambda i: (-i.updated, i.id), "scope": lambda i: (i.user_scope, -i.updated, i.id),
            "newest": lambda i: (-i.created, i.id), "oldest": lambda i: (i.created, i.id)}
    now = time.time()
    matching = sorted(((i, removed) for i, removed in _pool(ctx) if _fits(i, removed, filters)),
                      key=lambda pair: keys[sort](pair[0]))
    rows = [ItemRow(i.id, "removed" if removed else "held" if i.user_pending else i.status,
                    _title(i),
                    "everywhere" if i.user_scope else "this repository", i.kind,
                    max(0, int((now - i.created) / cli.DAY_S)), i.revision)
            for i, removed in matching]
    return rows, any(polish.eligible(i) for i, removed in matching if not removed)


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
    return FilterCounts({(facet, value): sum(_fits(i, removed, {**filters, facet: value}) for i, removed in pool)
                         for facet, values in FACETS.items() for value in values},
                        sum(removed == removed_view for _, removed in pool))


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
    revision: int
    versions: List[int]
    evidence_count: int
    dates: List[str]
    evidence: List[str]


def item_detail(ctx, item_id, *, opened=False) -> ItemDetail:
    repo = cli._target(ctx).repo
    with closing(ctx.connect()) as conn, (db.transaction(conn) if opened else nullcontext()):
        live = _visible(conn, repo, False)
        removed = _visible(conn, repo, True)
        item = next((i for i in live + removed if i.id == item_id), None)
        if item is None:
            raise review.Refused("not-in-scope")
        removed_now = item in removed
        detail = ItemDetail(evidence=[], id=item.id, created=item.created, updated=item.updated,
                      status="removed" if removed_now else "held" if item.user_pending else item.status,
                      title=_title(item), kind=item.kind, text=item.body if item.kind == "skill" else item.text,
                      files=item.files, description=item.description, why=item.why,
                      scope="everywhere" if item.user_scope else "this repository",
                      shared=item.user_scope or len(item.repos) > 1, removed=removed_now,
                      removal_scope=repo.id if removed_now and item.status != "removed" else None,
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


def queue(ctx, now) -> QueueView:
    key = account(ctx).key
    all_jobs = jobs.queued_jobs(ctx.paths, None)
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
        try:
            cooldown = float(db.meta_get(conn, worker._cooldown_key(key)) or 0)
        except ValueError:
            cooldown = 0
        rows = []
        for state, job in all_jobs:
            if job.account != key:
                continue
            row = None
            if state == "pending" and job.not_before > now:
                row = conn.execute("SELECT code, reason FROM runs WHERE job_id=? AND account=? AND finished IS NOT NULL",
                                   (job.id, db.account_value(key))).fetchone()
            earlier = bool(job.session_id and earliest[job.session_id] < job.start_offset)
            # The worker reuses a retry's own place, even when the limit was lowered.
            slot = frees
            if slot is not None and job.id in counted:
                slot = frees_at([r for r in starts if r["job_id"] != job.id])
            sentence = "Running" if state == "running" else explain.job_state(
                job, row, now, budget_left=1 if slot is None else 0, budget_frees_at=slot,
                earlier=earlier, cooldown_until=cooldown)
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
    return QueueView(rows, recent, len(all_jobs)-len(rows), len(counted), left, cooldown, frees)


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
    learnings: dict
    proposals: int
    unconfirmed: int
    waiting: int
    running: int
    used: int
    left: int
    last_run: Optional[dict]
    paused: bool
    initialized: bool


def home(ctx, *, queue_view=None) -> Home:
    repo = cli._target(ctx).repo
    with closing(ctx.connect()) as conn:
        counts = Counter((i.kind, i.status) for i in _visible(conn, repo, False))
        row = db.repo_get(conn, repo.id)
        pending = sum(p.repo_id == repo.id for p in db.proposals(conn))
        paused = cli.effectively_paused(conn, repo.id, row)
    view = queue_view if queue_view is not None else queue(ctx, time.time())
    return Home(repository=repo.identity if repo.git_top else "Outside a repository",
                learnings={" ".join(k): n for k, n in counts.items()}, proposals=pending,
                unconfirmed=sum(n for (_, status), n in counts.items() if status != "confirmed"),
                waiting=sum(r["state"] == "pending" for r in view.rows), running=sum(r["state"] == "running" for r in view.rows),
                used=view.used, left=view.left, last_run=view.recent[0] if view.recent else None,
                paused=paused, initialized=settings.initialized(ctx.paths.config))


def retry(ctx, job_id):
    view = queue(ctx, time.time())
    if view.cooldown and view.cooldown > time.time():
        raise review.Refused("usage-limit")
    if not any(r["id"] == job_id and r["state"] == "pending" for r in view.rows):
        raise review.Refused("not-pending")
    if not jobs.retry_now(ctx.paths, job_id, time.time()):
        raise review.Refused("not-pending")


def run_now(ctx) -> int:
    """Make every waiting job of this account due now, as `retry` does for one; a usage-limit
    wait is left alone, since the account cannot run until it resets. Returns how many."""
    view = queue(ctx, time.time())
    if view.cooldown and view.cooldown > time.time():
        return 0
    return sum(jobs.retry_now(ctx.paths, r["id"], time.time()) for r in view.rows if r["state"] == "pending")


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
    repo = cli._target(ctx).repo
    with closing(ctx.connect()) as conn:
        return review.proposal_lines(conn, page, repo.id)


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
