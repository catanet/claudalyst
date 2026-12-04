"""Human-readable descriptions of stored run and queue states."""
from datetime import datetime
from typing import Optional, Tuple

REASONS = {
    "no-claude": "Install Claude Code and make its claude command available on PATH.",
    "not-installed": "Claude Code lists no Claudalyst installation for this account.",
    "claude-plugin-failed": "Check the plugin installation with claude plugin list.",
    "needs-yes": "This operation requires confirmation. See the command's --help before using --yes.",
    "unknown-id": "Check the ID against claudalyst list or claudalyst review.",
    "bad-page-or-filter": "Run claudalyst list --help for available filters, sort orders, and page numbers.",
    "unknown-key": "Run claudalyst config --help to see the available setting names.",
    "bad-value": "Run claudalyst config --help to check the allowed values for this setting.",
    "store-busy": "The store is in use. Try again after the active operation finishes.",
    "store-newer": "Update Claudalyst to a version that supports this store.",
    "error_max_turns": "The model ran out of turns",
    "other": "The model reported an unspecified error",
    "RunnerError": "The model run failed", "PendingAnswer": "The model has not returned an answer",
    "UsageLimitError": "The account reached its usage limit",
    "AccountWaiting": "The account was waiting for its usage limit to reset",
    "CreditsHeld": "Extra usage is paused until the billed window resets",
    "TryUnreserved": "The hourly try at the usage limit could not be taken",
    "TransientError": "The model service was temporarily unavailable",
    "NoOutputTimeout": "No model output arrived before the timeout",
    "RunnerTimeout": "The model ran past its time limit", "MalformedOutput": "The answer was unreadable",
    "SchemaError": "The answer did not match the requested format",
    "UnfinishedRecord": "The session is still writing its last record",
    "CheckoutMissing": "The checkout is missing", "RepoMismatch": "The checkout changed repositories",
    "FileNotFoundError": "A required file is missing", "LockLost": "The worker lost its claim",
    "no-human-turn": "No typed turns", "too-small": "Too little session activity",
    "empty": "The segment was empty", "no-candidates": "No lessons were identified",
    "no-operations": "No learning changes were proposed", "paused": "Learning is paused",
    "excluded": "The repository is excluded", "already-applied": "The segment was already processed",
    "stale-generation": "The session range was replaced", "transcript-shrank": "The session file shrank",
    "no-new-data": "The session has no new content", "no-events": "The segment had no events",
    "no-change": "The proposed content was already stored", "worker": "A background worker session",
    "subagent": "A delegated session", "disabled": "Learning is disabled",
    "not-in-readme": "The repository purpose was not found in its README",
    "session-unknown": "The session is not recorded for this repository",
    "paused-period": "Written while learning was paused", "transcript-unreadable": "The session file is unreadable",
    "repo-busy": "The repository was busy", "repo-uncertain": "The repository could not be identified",
    "shrink-pending": "The session file is being rewritten", "cap-reached": "The skill limit is reached",
    "retries-exhausted": "It failed on every attempt", "bad-payload": "The job file is damaged",
    "not-in-scope": "The learning is no longer in this repository",
    "no-session": "No session of this repository is recorded on this account yet",
    "nothing-queued": "The session wrote nothing new since its last checkpoint",
    "removed-there": "You removed this learning in that repository",
    "target-paused": "Learning is paused in the repository the lesson is about",
    "target-excluded": "The repository the lesson is about is excluded",
    "ConfigUnreadable": "The settings could not be read",
    "config-unreadable": "The settings could not be read",
    "config-dir-missing": "No Claude Code folder by that name. --dir claude-work names ~/.claude-work.",
    "launcher-exists": "An existing command at ~/.local/bin/claudalyst was left in place.",
    "worker-spawn-failed": "The worker could not start. Queued work is saved.",
    "os-lock-failed": ("Learning stopped: file locks fail where the store is kept. Keep the store "
                       "on a local filesystem with working file locks."),
    "lock-denied": ("Learning stopped for this account: its lock file in the store's locks "
                    "folder cannot be opened. Once no worker runs, make the file yours and "
                    "readable and writable (chmod 600), or remove it."),
    "queue-unreadable": ("A queue file could not be read, so this part of the session waits "
                         "for the next capture"),
    "earlier-elsewhere": ("An earlier part of this session is queued under another account, "
                          "so this part waits for it. Run that account's queue first with "
                          "claudalyst --dir NAME run, or claudalyst run for the default one."),
    "earlier-unreadable": ("A queue file Claudalyst cannot read may hold an earlier part of "
                           "this session, so this part waits. Check the permissions of the "
                           "store's jobs folder."),
}
WAIT_REASONS = {"checkout": "CheckoutMissing", "unfinished": "UnfinishedRecord", "config": "ConfigUnreadable"}
KINDS = {"segment": "Learn", "polish": "Details", "merge": "Merge"}
EVENTS = {
    "candidates-routed": "Filed under a workspace repository", "job-enqueued": "Queued", "job-finished": "Finished", "job-requeued": "Requeued",
    "requeued-checkout": "Waiting for the checkout", "job-skipped": "Skipped",
    "job-stopped": "Stopped", "job-error": "Failed", "job-lost": "Lost its queue file",
    "job_dropped": "Dropped", "segment-skipped": "Skipped", "segment-finished": "Session part finished",
    "purpose-rejected": "Purpose check failed", "merge-finished": "Merge finished",
    "merge-skipped": "Merge skipped", "merge-dropped": "Merge dropped", "job-waiting": "Waiting",
}


def reason(code: Optional[str]) -> str:
    if not code:
        return "No reason recorded"
    return REASONS.get(code, "Reported reason: " + code)


def failure(classification, code):
    if not code:
        return reason(classification)
    primary = reason(code) if code == "error_max_turns" or not classification else reason(classification)
    return "%s (%s)" % (primary, code)


def kind(name: Optional[str]) -> str:
    return KINDS.get(name or "", (name or "Job").capitalize())


def event(record: dict) -> str:
    """One log record of a job in words: what happened, then its count, outcome and reason."""
    name = str(record.get("event") or "event")
    details = []
    if isinstance(record.get("count"), int):
        details.append("%d learnings" % record["count"])
    if record.get("outcome") not in (None, "done"):
        details.append(str(record["outcome"]))
    if record.get("reason") or record.get("code"):
        details.append(failure(record.get("reason"), record.get("code")))
    label = EVENTS.get(name, name.replace("_", " ").replace("-", " ").capitalize())
    return label + (": " + ", ".join(details) if details else "")


def run_result(run: dict) -> Tuple[str, str]:
    """A finished or running run in words, with the display style that marks its result."""
    from . import worker
    outcome = run["outcome"]
    if outcome == "running":
        return "Running", "accent"
    if outcome != "done":
        text = outcome.capitalize()
        if run.get("reason") or run.get("code"):
            text += ": " + failure(run.get("reason"), run.get("code"))
        return text, "bad"
    if run.get("reason") == worker.PARTIAL_REASON:
        return "Partially applied. The remaining work was dropped.", "bad"
    summary = run.get("summary") or {}
    if not summary or summary.keys() == {"kind"}:
        return "Done", "good"
    applied = summary.get("applied", 0)
    if run.get("kind") == "polish":
        return ("%d learnings updated" % applied if applied else "No learnings needed details"), "good"
    parts = []
    if applied:
        parts.append("Learned from %d %s" % (applied, "part" if applied == 1 else "parts"))
    if summary.get("nothing"):
        parts.append("Nothing to learn")
    skipped = summary.get("skipped") or {}
    if skipped:
        parts.append("Skipped: " + ", ".join(reason(code) for code in skipped))
    return (", ".join(parts) or "Done"), "good" if applied else "muted"


def clock(at) -> str:
    try:
        return datetime.fromtimestamp(at).strftime("%b %d %H:%M")
    except (TypeError, OverflowError, OSError, ValueError):
        return "unknown time"


WINDOWS = {"five_hour": "5-hour", "seven_day": "Weekly", "seven_day_opus": "Weekly Opus",
           "seven_day_sonnet": "Weekly Sonnet"}


def plan_usage(usage, now, *, resets=True) -> Optional[str]:
    """The plan usage calls last reported (`worker.plan_usage`), in words: each window that
    has not reset since, with its share used and, with resets, when it resets; then whether
    calls run on credits. None when there is nothing to show."""
    if not usage:
        return None
    windows = usage.get("windows") or {}
    known = list(WINDOWS)
    parts = []
    for name in sorted(windows, key=lambda n: (known.index(n) if n in known else len(known), n)):
        used, reset = windows[name]
        if used is None or (reset is not None and reset <= now):
            continue
        text = "%s %d%%" % (WINDOWS.get(name) or name.replace("_", " ").capitalize(), round(used * 100))
        if resets and reset is not None:
            text += " (resets %s)" % clock(reset)
        parts.append(text)
    billed = usage.get("billed_until")
    if isinstance(billed, (int, float)) and not isinstance(billed, bool) and billed > now:
        parts.append("on credits")
    return "  ·  ".join(parts) or None


def job_state(job, run, now, *, budget_left, budget_frees_at, earlier, cooldown_until,
              held_until=None, unreadable=False):
    """A queued job's state in words. With unreadable, a queue file that cannot be read may
    hold an earlier part of its session, which it waits for (`earlier-unreadable`): that cause
    comes before an earlier part in view, as the worker and Retry name it first too."""
    from . import worker
    if held_until and held_until > now and held_until >= (cooldown_until or 0):
        return "Paused on credits until " + clock(held_until)
    if cooldown_until and cooldown_until > now:
        return "Account usage limit until " + clock(cooldown_until)
    if unreadable:
        return reason("earlier-unreadable")
    if earlier:
        return "Waiting for an earlier part of this session"
    if budget_left <= 0 and budget_frees_at:
        return "Waiting for the hourly limit until " + clock(budget_frees_at)
    if job.not_before > now:
        wait = job.payload.get("wait")
        if isinstance(wait, str) and wait in WAIT_REASONS:
            return reason(WAIT_REASONS[wait]) + ". Eligible again at " + clock(job.not_before)
        if run and (run["code"] or run["reason"]):
            return "%s. Attempt %d of %d at %s" % (
                failure(run["reason"], run["code"]), job.attempts + 1, worker.MAX_RETRIES + 1, clock(job.not_before))
        return "Waiting until " + clock(job.not_before)
    return "Ready to run"

