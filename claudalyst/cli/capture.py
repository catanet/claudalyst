"""`capture`: queue the recent part of the current session."""

from contextlib import closing
from typing import Sequence, TextIO

from .. import db, hook, review
from ..gate import runs_excluded, skip_reason
from .common import (GIT_TIMEOUT_S, _Context, _SESSION_ID, _Usage, _clean_hint, _hook_context,
                     _parse, _recorded_account, _say, _session, _target)


def _capture(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--hint", "--session"))
    wanted = options.get("--session")
    if words or (wanted is not None and not _SESSION_ID.match(wanted)):
        raise _Usage()
    hint = _clean_hint(options.get("--hint"), ctx.home)
    target = _target(ctx)
    hctx = _hook_context(ctx)
    with closing(ctx.connect()) as conn:
        session = _session(conn, target, wanted)
        if session is None:
            raise review.Refused("no-session" if wanted is None else "session-unknown")
        account = (target.account if target.account is not None
                   else _recorded_account(ctx, session))
        row = db.repo_get(conn, target.repo.id)
        path = db.session_path(session["transcript_path"])
        reason = skip_reason(ctx.env, path, target.repo, False, ctx.cfg.exclude_globs)
        if reason in (None, "excluded"):
            # The session is picked by repository, so it may run in another checkout of it
            # than this shell's: exclusion is judged by the folder the session runs in.
            if runs_excluded(path, session["session_id"], ctx.cfg.exclude_globs, GIT_TIMEOUT_S,
                             resolved={target.cwd: target.repo}):
                reason = "excluded"
            elif reason == "excluded":
                raise review.Refused(reason)
        if reason is None and row is not None and row.paused:
            reason = "paused"
        # A capture of a session that runs in an excluded folder, paused or not, skips what
        # the session wrote so far, as a hook's does (`hook.enqueue_segment`), so that text is
        # never learned once the exclusion ends; it is refused all the same. One from an
        # excluded folder of a session that runs elsewhere, or whose folder cannot be told, is
        # refused with nothing changed, as is a paused one: the pause queued what the session
        # wrote before it and the resume skips what it wrote during it, while the session named
        # here may have written nothing since.
        if reason is not None and reason != "excluded":
            raise review.Refused(reason)
        job, why = hook.enqueue_segment(
            hctx, conn, "capture", account, target.repo, target.cwd,
            session["session_id"], path, reason, hint)
    if job is None:
        raise review.Refused(why or "nothing-queued")
    hook.spawn_worker(hctx, account)
    _say(stdout, "queued " + job.id)
    return 0
