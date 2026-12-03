"""`backfill`: queue a repository's older sessions."""

import itertools
import os
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, TextIO, Tuple

from .. import db, hook, review
from ..accounts import Account, config_root_for
from ..gate import runs_excluded, skip_reason
from ..identity import Repo, inside, resolve_repo
from ..transcript import first_cwd
from .common import (BACKFILL_DAYS, BACKFILL_DAYS_MAX, DAY_S, GIT_TIMEOUT_S, _Context, _SESSION_ID,
                     _Target, _Usage, _ensure_repo, _hook_context, _parse, _recorded_account, _say,
                     _session, _target)


def _days(value: Optional[str]) -> int:
    if value is None:
        return BACKFILL_DAYS
    if not value.isdecimal() or not 1 <= int(value) <= BACKFILL_DAYS_MAX:
        raise _Usage()
    return int(value)


def _transcripts(root: Path, since: float) -> List[Tuple[float, str, Path]]:
    """`(mtime, name, path)` of the transcripts under `root/*/` changed since `since`, oldest
    first. Links are not followed."""
    found = []  # type: List[Tuple[float, str, Path]]
    try:
        with os.scandir(str(root)) as folders:
            names = [f.path for f in folders if f.is_dir(follow_symlinks=False)]
    except OSError:
        return found
    for folder in names:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                        if mtime >= since:
                            found.append((mtime, entry.name, Path(entry.path)))
        except OSError:
            continue
    found.sort()
    return found


def _belongs(cwd: str, repo_id: str, resolved: Optional[Dict[str, Repo]] = None) -> bool:
    """True when the folder resolves to the repository and lies inside its top folder.
    `resolved` keeps, per folder, what git resolved it to, read before git runs."""
    repo = resolved.get(cwd) if resolved is not None else None
    if repo is None:
        repo = resolve_repo(cwd, timeout=GIT_TIMEOUT_S)
        if resolved is not None:
            resolved[cwd] = repo
    return repo.id == repo_id and inside(repo.root, cwd)


def effectively_paused(conn, repo_id, row):
    return bool(row and row.paused) or any(end is None for _, end in db.pause_intervals(conn, [repo_id], None))


def discover_sessions(ctx: _Context, target: _Target, account: Account, since: float):
    projects = config_root_for(account.key, ctx.home) / "projects"
    here = {}  # type: Dict[str, bool]  # recorded folder -> resolves to this repository
    # Folder -> resolves to an excluded repository; this shell's resolves to one that is not.
    known = {target.cwd: False}
    resolved = {target.cwd: target.repo}  # folder -> what git resolved it to
    for _mtime, name, path in _transcripts(projects, since):
        session_id = name[:-len(".jsonl")]
        cwd = first_cwd(path, session_id) if _SESSION_ID.match(session_id) else None
        if cwd is None:
            continue
        if cwd not in here:
            here[cwd] = os.path.isdir(cwd) and _belongs(cwd, target.repo.id, resolved)
        if here[cwd]:
            # Judged as `_capture` judges it: a session that runs in an excluded folder has
            # what it wrote skipped, never queued.
            excluded = runs_excluded(str(path), session_id, ctx.cfg.exclude_globs,
                                     GIT_TIMEOUT_S, known, resolved)
            yield session_id, cwd, path, excluded


def _backfill(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    _queue_backfill(args, ctx, stdout)
    return 0


def _queue_backfill(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """Queue uncovered sessions and return the number of jobs created."""
    words, options = _parse(args, valued=("--days", "--session"), switches=("--no-worker",))
    wanted = options.get("--session")
    if words or (wanted is not None and not _SESSION_ID.match(wanted)):
        raise _Usage()
    days = _days(options.get("--days"))
    target = _target(ctx)
    base = time.time()
    ticks = itertools.count()
    # Each job is created a moment after the one before, so the queue runs oldest first.
    hctx = replace(_hook_context(ctx), clock=lambda: base + next(ticks) * 0.001)
    queued = covered = 0
    with closing(ctx.connect()) as conn:
        row = _ensure_repo(conn, target.repo)
        reason = skip_reason(ctx.env, None, target.repo, effectively_paused(conn, target.repo.id, row),
                             ctx.cfg.exclude_globs)
        if reason is not None:
            raise review.Refused(reason)
        session = None
        if wanted is not None:
            session = _session(conn, target, wanted)
            if session is None:
                raise review.Refused("session-unknown")
        account = target.account
        if account is None:
            if session is None:
                raise review.Refused("account-unknown")
            account = _recorded_account(ctx, session)
        for session_id, cwd, path, excluded in discover_sessions(ctx, target, account, base - days * DAY_S):
            job, _why = hook.enqueue_segment(hctx, conn, "backfill", account,
                                                 target.repo, cwd, session_id, str(path),
                                                 "excluded" if excluded else None)
            queued += job is not None
            covered += _why == "no-new-data"
        used = db.runs_since(conn, account.key, base - 3600)
    _say(stdout, "queued %d; %d already covered" % (queued, covered))
    if queued:
        waiting = max(0, used + queued - 1) // ctx.cfg.hourly_job_budget
        _say(stdout, "Estimated final batch: %s. Run claudalyst queue to follow it." %
             datetime.fromtimestamp(base + waiting * 3600).strftime("%b %d %H:%M"))
        if "--no-worker" in options:
            _say(stdout, "Use claudalyst run or wait for the next session to start learning.")
        else:
            _say(stdout, "Starting a worker uses your Claude plan.")
            hook.spawn_worker(hctx, account)
    return queued
