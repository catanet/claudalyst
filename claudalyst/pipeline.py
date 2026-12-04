"""The segment pipeline: one job from a transcript range to stored rules and skills.

`process_job` resolves the repository, refreshes its profile, reads the job's part of the
transcript, splits it at compactions and runs each segment through `run_segment`. The ledger is
committed once, after every segment succeeded. A runner error, a bad model answer, an
`items.Conflict` or an `apply.Stale` propagates to the worker, which retries the job; nothing
here touches the ledger in that case.

`run_segment` steps: gate; condense; screen each chunk (at most the candidate cap across all
chunks); provenance check; write once when candidates remain; code checks on every operation;
one rewrite for form failures; trigger test of each new skill; apply; materialize (write to
apply once per repository the lessons are filed under, `_groups`); count the
loads of learned skills. At most three model calls per single-chunk segment before the trigger
tests (the screen, the write and one rewrite; a write and one rewrite more for each other
repository its lessons are filed under), plus one trigger call per surviving `CreateSkill`.

Three candidate gates decide what reaches the writer. `QUOTED_TYPES` is the rule-path gate: a
candidate of these types carries a quote the provenance check verified, and only such a candidate
may yield a rule operation (any other is dropped as `no-quote`). `SKILL_ONLY_TYPES` is the skill
path: a `procedure` candidate has no quote, so it reaches the writer only when it cites at least
one user line with typed text (otherwise `no-typed-evidence`), and then may yield only a
`CreateSkill` or `PatchSkill`; its quote, if any, is kept only when it lies in a typed line it
cites. `SHARE_TYPES` is the share gate: a `shared_skill` candidate reaches
the writer only when it cites a user line with typed text (otherwise `no-typed-evidence`) and its
target is one of the ids offered to the screener (otherwise `not-offered`); it may yield only a
`share` of that target, and an `unshare` comes only from a quote-checked `correction` or
`skill_feedback` candidate whose target is the unshared item. A stack match alone never shares:
it only decides what is offered. Every other candidate type is dropped as `unsupported`.

Each chunk's candidates are checked against the user lines that chunk shows, never a line of
another chunk. A patch or retirement must target its candidate's `target` when the candidate names one
(`wrong-target`). A skip with `covered_by` confirms the covering item only for a
`QUOTED_TYPES` candidate; any other covered skip is kept as a plain skip.

Residual risk of the skill path: a procedure candidate that cites a genuine typed line reaches the
writer, and no code check verifies that the skill's content came from the person; that rests on
the writer's judgment. The result is unconfirmed, scoped to the repository and marked in its
file as not yet confirmed. At most one `CreateSkill` per candidate is kept, so a segment spends
at most one trigger call per candidate (the candidate cap bounds it).

Residual risk of the share gate: a shared-skill candidate that cites a genuine typed line that
has nothing to do with the offered item still reaches the writer, and only the writer's judgment
stops the share. No text from this repository enters the store through a share (the quote, if
any, was found in a typed line), and `unshare` or the review command undoes it. Shared skills
count against the per-repository cap. A repository cannot retire or contradict an item other
repositories hold, and changes its content only when it is the item's origin
(`shared-elsewhere`): the rewrite steers the writer to a covered skip, a rule for this
repository, or `unshare` when the item does not apply here.

The repository's paused flag is read again inside the apply's write transaction; a paused
repository gets nothing
from the segment, and the job ends there without committing the ledger. A pause stops only jobs
created at or after its recorded time (`paused_for`): the work `pause` queued runs. Those are
the offsets' defenses; the guarantee is the pause gate: before a segment is read for anything,
every record timed inside a pause, open or closed, of the job's repository, of any repository
its session was recorded under, or that its session took part in (`pause_windows`) is dropped,
and so is every record timed inside any pause on record before the store first saw its session
start (at any time, for a session whose start it never recorded). A record is judged by every
time that bears on it (a queued prompt's own time and those
of the records it pairs with; for a queued record whose attachment lies past the end of its
range, the attachment's time cannot be read there), and is dropped when a pause lies between
them. While there is
any such pause on record, every record with a time that does not name one moment (no seconds,
or no offset from UTC) or cannot be read is dropped too (`unpaused`). A store upgraded from
before the pause history was kept counts all of its past as paused. The gate is read again
before each model call, and under the write lock of each store write the segment leads to (its
skill loads, its purpose and its apply), so no pause commits between that read and the write: a
pause recorded meanwhile that covers a record it let through ends the segment as a pause found
by the apply does. The README
opening is scrubbed before it enters the screen prompt, a purpose is taken only from a screen
that was shown it and only when at least 80% of its content words (four or more letters) are
words of that opening, and the stored purpose is cleared once the README is gone, by any segment
that is not already applied, before the gate (no model call).

Loads of learned skills are counted once per segment, from the segment's events, before any
model step: whether the gate screens the segment or not, when a model step fails and when the
segment is skipped as already applied. A skill's last-loaded time is its newest load event's
time (the clock when none is usable) and never moves back. The counts and a
`loads:<segment_ref>` marker in the store's `meta` table are written in one transaction, and a
segment whose marker exists counts nothing (a segment that loaded no learned skill leaves no
marker). Upkeep may prune old markers. A load counts when its recorded name equals
`<prefix><name>` of a live Claudalyst skill in scope; the same rule feeds the writer's targets and
`OpContext.loaded_learned`.

Everything that is logged is a fixed reason code, a number or an id. Quotes, lessons, rule text,
transcript text, paths and model output never reach the log.
"""

import copy
import dataclasses
import datetime
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import db, items, jobs, materialized, sharing
from .accounts import config_root_for
from .apply import Applied, ApplyContext, apply_operations
from .condense import Condensed, condense
from .config import Config, _required_config
from .gate import gate, path_excluded, runs_excluded, segment_stats, skip_reason
from .identity import Repo, resolve_repo
from .jobs import Job
from .knowledge import existing_knowledge
from .log import log
from .operations import (Candidate, CreateRule, CreateSkill, Operation, PatchRule, PatchSkill,
                         RetireRule, Share, Skip, Unshare, parse_candidates, parse_write_answer)
from .paths import StorePaths
from .profile import readme_absent, readme_state, scan
from .prompts import (ScreenInput, WriteInput, build_screen_prompt, build_write_prompt,
                      evidence_excerpt, user_line_numbers)
from .runner import ModelRunner
from .schemas import SCREEN_SCHEMA, WRITE_SCHEMA
from .scrub import find_secret, has_home_path, scrub
from .target import Owners, route
from .trigger import trigger_test
from .transcript import Event, complete_size, parse, split_at_compactions, valid_record_id
from .validate import (QUOTED_TYPES, OpContext, Verdict, check_candidates, check_operation,
                       name_key)

REPLACEMENT_PREFIX = "candidate:"
PAUSED_AT = "paused-at:"  # meta key prefix `cli pause` writes: when the repository was paused


def paused_for(conn: Any, repo_id: str, paused: bool, job: Job) -> bool:
    """Whether a pause stops this job: the repository is paused and the job was created at or
    after the recorded pause time. A job created before it holds work written before the pause
    (`pause` queues it) and runs. Without a recorded pause time every job is stopped."""
    if not paused:
        return False
    try:
        at = float(db.meta_get(conn, PAUSED_AT + repo_id) or "")
    except ValueError:
        return True
    return job.created >= at


# A record timed this close to a pause's start or end counts as inside it. Transcript times
# and pause times come from the same machine clock, but a transcript keeps milliseconds, a
# writer may stamp a record a moment before it reaches the file, and a clock correction may
# slew the clock a little. A few seconds of text at each edge is at most a missed lesson. The
# gate assumes the wall clock is not stepped back during a pause; `db.pause_end` widens a
# closed pause for some such steps.
PAUSE_SLACK_S = 5.0


def _first_seen(conn: Any, session_id: Optional[str]) -> float:
    """When the store first recorded the session's start (`db.session_seen`); infinity for a
    session it has no start for."""
    row = conn.execute("SELECT first_seen FROM sessions WHERE session_id = ?",
                       (session_id,)).fetchone() if session_id else None
    seen = row["first_seen"] if row is not None else None
    return float(seen) if isinstance(seen, (int, float)) and math.isfinite(seen) else math.inf


def _history_since(conn: Any) -> Optional[float]:
    """When a store older than the pause history was upgraded (`db.PAUSE_HISTORY_SINCE`), or
    None for a store that kept it from the start. A value that cannot be read is infinity."""
    value = db.meta_get(conn, db.PAUSE_HISTORY_SINCE)
    if value is None:
        return None
    try:
        since = float(value)
    except ValueError:
        return math.inf
    return math.inf if math.isnan(since) else since


def pause_windows(conn: Any, job: Job) -> List[Tuple[float, float]]:
    """The times during which the job's records count as paused: every pause
    (`db.pause_intervals`) of the job's repository, of every repository its session was ever
    recorded under (another identity of the same folder, or a folder it started or went on
    in), and every pause the session took part in (`db.pause_note`), each widened by
    `PAUSE_SLACK_S` at both ends. A pause still open has no end. What the session is recorded
    under when the job runs never narrows it: a later session start elsewhere only adds.

    Every other pause on record counts as well, up to when the store first saw the session
    start (`_first_seen`; for a session it has no start for, all of it). A record timed before
    then was written before that start was recorded, or is a copy that a resumed, forked or
    background session carries with the time of the session it came from, whose pauses this
    session's do not show. A store upgraded from before the pause history was kept counts
    everything before its upgrade as paused (`_history_since`): which pauses ended before then
    is not known."""
    recorded = db.session_repo(conn, job.session_id) if job.session_id else None
    repos = sorted({r for r in (job.repo_id, recorded) if r})
    windows = [(start - PAUSE_SLACK_S, math.inf if end is None else end + PAUSE_SLACK_S)
               for start, end in db.pause_intervals(conn, repos, job.session_id)]
    seen = _first_seen(conn, job.session_id)
    for row in conn.execute("SELECT paused_at, resumed_at FROM pauses ORDER BY id").fetchall():
        end = row["resumed_at"]
        start = row["paused_at"] - PAUSE_SLACK_S
        stop = min(seen, math.inf if end is None else end + PAUSE_SLACK_S)
        if start < stop:
            windows.append((start, stop))
    since = _history_since(conn)
    if since is not None:
        windows.append((-math.inf, since + PAUSE_SLACK_S))
    return windows


def unpaused(events: Sequence[Event], windows: Sequence[Tuple[float, float]]) -> List[Event]:
    """The events outside every window (`pause_windows`). An event is judged by every time
    that bears on it (`Event.ts` and `Event.stamps`, read by `_epoch`): it is withheld when a
    window meets the stretch from the earliest of them to the latest, so times that disagree
    across a pause count as inside it. While there is any window, an event with a time that
    cannot be read is withheld too: it may have been written at any time before the job ran,
    so during any pause."""
    if not windows:
        return list(events)
    out = []  # type: List[Event]
    for e in events:
        read = [_epoch(ts) for ts in [e.ts, *e.stamps]]
        times = [when for when in read if when is not None]
        if len(times) < len(read):
            continue
        low, high = min(times), max(times)
        if not any(start <= high and low <= end for start, end in windows):
            out.append(e)
    return out


def stale_generation(conn: Any, job: Job) -> bool:
    """True for a job not of its session's current ledger generation: the generation it
    carries (`jobs.job_generation`) is any other than the ledger's, whatever its id (below it,
    queued before a reset; above it, from a ledger that is no longer there), or for a job that
    carries none (queued by 0.2.0), its first id (`jobs.first_id`) is the one a capture gave
    its range in an earlier generation (`jobs.segment_job_id`). Its range was measured on a
    transcript the ledger no longer counts, so it says nothing about the ledger now."""
    session_id = job.session_id or ""
    current = db.ledger_generation(conn, session_id)
    carried = jobs.job_generation(job)
    if carried is not None:
        return carried != current
    first = jobs.first_id(job)
    return any(first == jobs.segment_job_id(session_id, job.start_offset, generation)
               for generation in range(current))


# `QUOTED_TYPES` (from `validate`): the candidate types whose quote the provenance check
# verifies. Only these may yield a rule operation or confirm an item through a covered skip.

# The candidate types that reach the writer without a quote, only to yield skill operations.
SKILL_ONLY_TYPES = ("procedure",)

# The candidate type that reaches the writer to yield a `share`, only when it cites typed text
# and names an item that was offered.
SHARE_TYPES = (sharing.SHARE_TYPE,)
# A recorded load time may run this far ahead of the trusted clock; later times are clamped.
CLOCK_SKEW_S = 300.0

_RULE_OPS = (CreateRule, PatchRule, RetireRule)
_OP_NAMES = {CreateRule: "create_rule", PatchRule: "patch_rule", RetireRule: "retire_rule",
             CreateSkill: "create_skill", PatchSkill: "patch_skill", Share: "share",
             Unshare: "unshare"}


@dataclass
class Deps:
    paths: StorePaths
    conn: Any
    cfg: Config
    runner: ModelRunner
    clock: Callable[[], float]
    home: str
    materialize: Callable[[Repo], None] = lambda repo: None


class RepoMismatch(Exception):
    """The repository resolved from the job's folder is not the job's repository.

    The worker handles it as a missing checkout (`CheckoutMissing`); the ledger is left as it
    was.
    """


class CheckoutMissing(FileNotFoundError):
    """The job's folder is gone and no other recorded checkout of its repository is usable.

    The worker requeues the job without counting an attempt until the job is
    `worker.CHECKOUT_WAIT_S` old, then counts it as any other failure; the ledger is left as
    it was.
    """


@dataclass
class SegmentResult:
    status: str  # skipped | nothing | applied
    reason: Optional[str] = None
    applied: List[Applied] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)


# What the writer can answer instead, added to a reason code in the rewrite feedback; the
# second form is for an item this repository originated.
_FEEDBACK_HELP = {
    "shared-elsewhere": (" (the item came from another repository and is never changed from this "
                         "one: a skip with covered_by when the candidate agrees with it, a "
                         "create_rule for this repository (tied_to the skill's name for a skill) "
                         "when it refines it, unshare only when it does not apply here at all)"),
}
_FEEDBACK_HELP_ORIGIN = {
    "shared-elsewhere": (" (the item started in this repository and other repositories hold it "
                         "too: unshare it when it misfired or is reversed here; a patch that "
                         "confirms it is allowed; never retire it or patch it as contradicting)"),
}


def _op_name(op: Operation) -> str:
    return _OP_NAMES.get(type(op), type(op).__name__.lower())


# Asking git which repository a lesson's evidence worked in, in the worker (`_Segment._groups`).
ROUTE_GIT_TIMEOUT_S = 2.0
ROUTE_BUDGET_S = 15.0


def _repo_row(conn: Any, repo: Repo) -> db.RepoRow:
    row = db.repo_get(conn, repo.id)
    if row is not None:
        return row
    return db.RepoRow(id=repo.id, kind=repo.kind, identity=repo.stored_identity,
                      root=repo.stored_root, common_dir=repo.stored_common_dir)


def refresh_profile(conn: Any, repo: Repo) -> db.RepoRow:
    """The stored repository row, rebuilt from the manifests when their fingerprint changed.

    A partial scan never replaces a stored complete profile (its tags, purpose and fingerprint
    stay and the next job scans again; the location fields still follow the current resolution);
    with none stored, it stores its tags with an empty fingerprint.
    """
    row = db.repo_get(conn, repo.id)
    profile = scan(Path(repo.root))
    if profile.partial and row is not None and row.fingerprint:
        located = dataclasses.replace(row, kind=repo.kind, identity=repo.stored_identity,
                                      root=repo.stored_root, common_dir=repo.stored_common_dir)
        if located != row:
            db.repo_put(conn, located)
        return located
    fingerprint = "" if profile.partial else profile.fingerprint
    if row is not None and row.fingerprint == fingerprint and fingerprint:
        return row
    row = dataclasses.replace(
        _repo_row(conn, repo), kind=repo.kind, identity=repo.stored_identity,
        root=repo.stored_root, common_dir=repo.stored_common_dir, tags=list(profile.tags),
        fingerprint=fingerprint)
    db.repo_put(conn, row)
    return row


_WORD = re.compile(r"[^\W\d_]{4,}")
# The share of a purpose's content words the README opening must hold.
_PURPOSE_GROUNDED = 0.8


def _grounded(text: str, readme: str) -> bool:
    """Whether at least 80% of the content words of `text` (lowercased, four or more letters)
    are words of `readme` (whole words: "port" is not found in "report"). A text with no content
    word is not grounded."""
    words = _WORD.findall(text.lower())
    page = set(_WORD.findall(readme.lower()))
    return bool(words) and sum(1 for w in words if w in page) >= _PURPOSE_GROUNDED * len(words)


def _clean_purpose(value: Any, home: str, readme: str) -> Tuple[Optional[str], Optional[str]]:
    """`(purpose, None)` for an acceptable one-line purpose built from the README opening it was
    produced from, else `(None, reason code)`."""
    if not isinstance(value, str):
        return None, "empty"
    text = " ".join(value.split())
    if not text:
        return None, "empty"
    for view in (text, unicodedata.normalize("NFKC", text)):
        if find_secret(view) is not None:
            return None, "secret"
        if has_home_path(view, home):
            return None, "home-path"
    if not _grounded(text, readme):
        return None, "not-in-readme"
    return text, None


def _ref(value: str) -> Optional[int]:
    """The candidate number in a `candidate:<n>` reference, else None."""
    if value.startswith(REPLACEMENT_PREFIX) and value[len(REPLACEMENT_PREFIX):].isdigit():
        return int(value[len(REPLACEMENT_PREFIX):])
    return None


# A time that names one moment: a date and a time to the second, with any fraction of it, and
# the offset from UTC, as a transcript writes it (`2023-11-14T22:13:20.000Z`).
_MOMENT = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})[Tt]([0-9]{2}):([0-9]{2}):([0-9]{2})"
                     r"(?:\.([0-9]{1,9}))?([Zz]|[+-][0-9]{2}:[0-9]{2})\Z")


def _epoch(ts: Optional[str]) -> Optional[float]:
    """Seconds since the epoch for a time that names one moment (`_MOMENT`), else None. A time
    cut short (a date alone, or no seconds) or without its offset from UTC stands for a span
    of time or for a moment in an unknown zone, so it cannot be read either."""
    match = _MOMENT.match(ts) if isinstance(ts, str) else None
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(match.group(n)) for n in range(1, 7))
    zone, fraction = match.group(8), match.group(7)
    try:
        offset = datetime.timedelta(0)
        if zone not in ("Z", "z"):
            hours, minutes = int(zone[1:3]), int(zone[4:6])
            if minutes > 59:
                return None
            offset = (-1 if zone[0] == "-" else 1) * datetime.timedelta(hours=hours,
                                                                         minutes=minutes)
        when = datetime.datetime(year, month, day, hour, minute, second,
                                 tzinfo=datetime.timezone(offset)).timestamp()
    except (ValueError, OverflowError):
        return None
    return when + (int(fraction) / 10 ** len(fraction) if fraction else 0.0)


class _Paused(Exception):
    """The segment ends here as `paused`: the repository is paused for its job (`paused_for`),
    or a pause recorded since the segment passed the gate covers one of its records."""


class _Excluded(Exception):
    """The exclusion settings changed and withhold the rest of the job."""


class _TargetClosed(_Paused):
    """The other repository a group is filed under closed while the group ran: only that
    group ends. A pause of the segment's own repository stays a plain `_Paused`."""


class _TargetPaused(_TargetClosed):
    """That repository is paused for the job, or a pause of it covers a record."""


class _TargetExcluded(_TargetClosed):
    """The exclusion settings now withhold that repository."""


@dataclass
class _GatedRunner:
    """A runner that calls `check` right before each model call."""
    check: Callable[[], None]
    runner: ModelRunner

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        self.check()
        return self.runner.run(prompt, model=model, effort=effort, schema=schema,
                               timeout=timeout)


class _Segment:
    """The state of one segment while it runs."""

    def __init__(self, events: List[Event], repo: Repo, job: Job, ref: str, deps: Deps) -> None:
        # The pause gate: no record timed in a pause goes any further, to a prompt or a count.
        # It is read again right before each model call, and under the write lock of the
        # segment's store writes (`_hold_gate`).
        self.events = unpaused(events, pause_windows(deps.conn, job))
        self.withheld = len(events) - len(self.events)
        events = self.events
        self.repo = repo
        self.job = job
        self.ref = ref
        self.deps = deps
        self.runner = _GatedRunner(self._hold_gate, deps.runner)  # type: ModelRunner
        self.cfg = deps.cfg
        self.dropped = []  # type: List[str]
        self.condensed = Condensed(text="")
        self.row = _repo_row(deps.conn, repo)
        self.tags = list(self.row.tags)
        self.elsewhere = []  # type: List[items.Item]
        # Skill loads by recorded name, read from the events whatever the gate decides.
        self.loads = Counter(e.name for e in events if e.kind == "skill" and e.name)
        # The newest time each recorded name was loaded, when the events carry a usable one.
        self.load_times = {}  # type: Dict[str, float]
        for e in events:
            when = _epoch(e.ts) if e.kind == "skill" and e.name else None
            if when is not None and when > self.load_times.get(e.name, when - 1):
                self.load_times[e.name] = when

    # ---------------------------------------------------------------- logging

    def _log(self, event: str, **fields: Any) -> None:
        log(self.deps.paths, event, segment=self.ref, job=self.job.id, repo=self.repo.id, **fields)

    routed = False  # True for a copy that writes for another repository (`_for`)
    source = None  # type: Any  # the segment that copy came from

    def _hold_gate(self) -> None:
        """Raise `_Paused` when the pauses on record now (`pause_windows`) withhold a
        record that passed the gate: a pause recorded since then covers it, so no more of the
        segment goes to a model or the store."""
        if len(unpaused(self.events, pause_windows(self.deps.conn, self.job))) < len(self.events):
            raise _Paused()

    def _drop_candidate(self, chunk: int, index: int, reason: str) -> None:
        self._log("candidate-dropped", stage="provenance", chunk=chunk, candidate=index,
                  reason=reason)
        self.dropped.append("provenance:%d:%s" % (index, reason))

    def _drop_operation(self, stage: str, op: Operation, reason: str) -> None:
        self._log("operation-dropped", stage=stage, candidate=op.candidate, op=_op_name(op),
                  reason=reason)
        self.dropped.append("%s:%d:%s" % (stage, op.candidate, reason))

    # ----------------------------------------------------------------- inputs

    def _removed_skills(self, tombstones: Sequence[items.Tombstone]) -> Dict[str, items.Item]:
        removed = {}  # type: Dict[str, items.Item]
        for t in tombstones:
            if t.kind != "skill":
                continue
            item = items.get(self.deps.conn, t.item_id)
            if item is not None:
                removed[t.item_id] = item
        return removed

    # ----------------------------------------------------------------- screen

    @staticmethod
    def _typed(c: Candidate, lines: Dict[int, str]) -> bool:
        """True when the candidate cites one of `lines` that holds text the person typed."""
        return any(isinstance(n, int) and lines.get(n, "").strip() for n in c.evidence)

    def _readme(self, root: Path) -> Tuple[Optional[str], Optional[str]]:
        """(the README's hash, its scrubbed opening when it changed since the stored purpose)."""
        current_hash, raw = readme_state(root, self.cfg.readme_chars)
        if current_hash is None or current_hash == self.row.readme_hash:
            return current_hash, None
        opening = scrub(raw, self.deps.home).strip() if raw else ""
        return current_hash, opening or None

    def _screen(self) -> List[Candidate]:
        conn, cfg = self.deps.conn, self.cfg
        condensed = self.condensed
        scope = items.in_scope(conn, self.repo.id)
        self.elsewhere = sharing.candidates_elsewhere(
            conn, self.repo.id, self.tags, self.job.env_tag, cfg.candidates_elsewhere_max)
        offered = {i.id for i in self.elsewhere}
        tombstones = items.tombstones_for(conn, self.repo.id)
        removed = self._removed_skills(tombstones)
        current_hash, opening = self._readme(Path(self.repo.root))
        purpose = self.row.purpose if current_hash is not None else None
        new_purpose = None  # type: Optional[str]
        kept = []  # type: List[Candidate]
        chunks = condensed.chunks
        for position, text in enumerate(chunks):
            cap_left = cfg.candidate_cap - len(kept)
            if cap_left <= 0:
                self._log("screen-stopped", chunk=position, reason="cap-reached")
                break
            prompt = build_screen_prompt(ScreenInput(
                segment=text, chunk_index=position + 1, chunk_count=len(chunks),
                cap_left=cap_left, repo_id=self.repo.id, tags=self.tags, purpose=purpose,
                readme=opening,
                skills=[i for i in scope if i.kind == "skill"],
                rules=[i for i in scope if i.kind == "rule"], elsewhere=self.elsewhere,
                tombstones=tombstones, hint=self.job.hint, removed_items=removed))
            answer = self.runner.run(prompt, model=cfg.screen_model, effort=cfg.screen_effort,
                                     schema=SCREEN_SCHEMA, timeout=cfg.model_timeout_s)
            candidates = parse_candidates(answer, position)
            # Only the user lines this chunk shows count as evidence for its candidates.
            numbers = user_line_numbers(text)
            lines = {n: t for n, t in condensed.user_lines.items() if n in numbers}
            eligible = []  # type: List[Tuple[int, Candidate]]
            for n, c in enumerate(candidates):
                if c.type not in QUOTED_TYPES + SKILL_ONLY_TYPES + SHARE_TYPES:
                    self._drop_candidate(position, n, "unsupported")
                elif c.type in SKILL_ONLY_TYPES + SHARE_TYPES and not self._typed(c, lines):
                    self._drop_candidate(position, n, "no-typed-evidence")
                elif c.type in SHARE_TYPES and c.target not in offered:
                    self._drop_candidate(position, n, "not-offered")
                elif c.type in SHARE_TYPES + SKILL_ONLY_TYPES:
                    eligible.append((n, sharing.verified_quote(c, lines)))
                else:
                    eligible.append((n, c))
            passed, dropped = check_candidates([c for _, c in eligible], lines, cap_left)
            for d in dropped:
                self._drop_candidate(position, eligible[d.index][0], d.reason)
            kept.extend(passed)
            if opening is not None:
                proposed, problem = _clean_purpose(answer.get("purpose"), self.deps.home, opening)
                if proposed is not None:
                    new_purpose, opening = proposed, None
                elif answer.get("purpose") is not None:
                    self._log("purpose-rejected", reason=problem)
        if new_purpose is not None:
            with db.transaction(conn):
                self._hold_gate()  # under the write lock: no pause commits before this write
                db.repo_put(conn, dataclasses.replace(
                    _repo_row(conn, self.repo), purpose=new_purpose, readme_hash=current_hash))
        return kept

    def _forget_purpose(self) -> None:
        """Clear the stored purpose and README hash when the repository has no README now;
        a README that cannot be read right now leaves them as they are."""
        if self.row.purpose is None and not self.row.readme_hash:
            return
        if not readme_absent(Path(self.repo.root)):
            return
        conn = self.deps.conn
        self.row = dataclasses.replace(_repo_row(conn, self.repo), purpose=None, readme_hash=None)
        db.repo_put(conn, self.row)

    # ------------------------------------------------------------------ write

    def _names(self, target: Optional[str], item: items.Item) -> bool:
        """True when a candidate's `target` names the item: by id, or a skill by its name with
        or without the prefix."""
        return bool(target) and (target == item.id or (
            item.kind == "skill" and target in (item.name, self.cfg.prefix + item.name)))

    def _targets(self, kept: List[Candidate], scope: List[items.Item]) -> List[items.Item]:
        loaded = self._loaded_ids(scope)
        wanted = {c.target for c in kept if c.target}
        shared = {c.target for c in kept if c.target and c.type in SHARE_TYPES}
        return ([item for item in scope
                 if item.id in loaded or any(self._names(t, item) for t in wanted)]
                + [item for item in self.elsewhere if item.id in shared])

    def _loaded_ids(self, scope: List[items.Item]) -> Set[str]:
        """Ids of the live Claudalyst skills in scope that this segment loaded."""
        return {i.id for i in scope if i.kind == "skill" and i.created_by_claudalyst
                and self.cfg.prefix + i.name in self.loads}

    def _write(self, kept: List[Candidate], feedback: Optional[str]) -> Tuple[List[Operation], List[Skip]]:
        conn, cfg = self.deps.conn, self.cfg
        scope = items.in_scope(conn, self.repo.id)
        claude_md, memory = existing_knowledge(
            Path(self.repo.root), config_root_for(self.job.account, Path(self.deps.home)),
            self.job.transcript_path, self.deps.home, cwd=self.job.cwd)
        tags = self.tags + ([self.job.env_tag] if self.job.env_tag else [])
        prompt = build_write_prompt(WriteInput(
            candidates=kept, evidence=[evidence_excerpt(self.condensed, c) for c in kept],
            repo_id=self.repo.id,
            targets=self._targets(kept, scope),
            rules_in_scope=[i for i in scope if i.kind == "rule"], claude_md=claude_md,
            memory_index=memory, tags=tags, feedback=feedback,
            purpose=_repo_row(conn, self.repo).purpose))
        answer = self.runner.run(prompt, model=cfg.write_model, effort=cfg.write_effort,
                                 schema=WRITE_SCHEMA, timeout=cfg.model_timeout_s)
        return parse_write_answer(answer, len(kept))

    def _op_context(self) -> OpContext:
        scope = items.in_scope(self.deps.conn, self.repo.id)
        return OpContext(
            conn=self.deps.conn, repo_id=self.repo.id, tags=self.tags, env_tag=self.job.env_tag,
            in_scope={i.id: i for i in scope}, offered={i.id for i in self.elsewhere},
            loaded_learned=self._loaded_ids(scope),
            home=self.deps.home, prefix=self.cfg.prefix, max_skills=self.cfg.max_skills_per_repo,
            session_write=True)

    def _off_target(self, op: Operation, c: Candidate, ctx: OpContext) -> bool:
        """True for a patch or retirement of an item other than the candidate's `target`, when it
        names one (by id, or a skill by its name with or without the prefix)."""
        if not c.target or not isinstance(op, (PatchRule, PatchSkill, RetireRule)) \
                or op.id == c.target:
            return False
        item = ctx.in_scope.get(op.id)
        return not (item is not None and self._names(c.target, item))

    def _feedback_skill(self, c: Candidate, ctx: OpContext) -> Optional[items.Item]:
        """The skill a `skill_feedback` candidate's target names (by id, by name, or by name with
        the prefix) among the skills of this repository and the ones offered from others."""
        if c.type != "skill_feedback" or not c.target:
            return None
        for item in list(ctx.in_scope.values()) + self.elsewhere:
            if item.kind == "skill" and self._names(c.target, item):
                return item
        return None

    def _untied_feedback_rule(self, op: Operation, c: Candidate, ctx: OpContext) -> bool:
        """True for a new rule from feedback on a store skill that is not a repository rule tied
        to that skill's name."""
        skill = self._feedback_skill(c, ctx) if isinstance(op, CreateRule) else None
        return (isinstance(op, CreateRule) and skill is not None
                and not (op.about == "repo" and op.tied_to in (skill.name, self.cfg.prefix + skill.name)))

    def _check(self, ops: List[Operation],
               kept: List[Candidate]) -> List[Tuple[Operation, Verdict]]:
        """Each operation with its verdict. A rule operation on a candidate without a verified
        quote (a procedure) is refused as `no-quote`, whatever else is right with it, and a
        patch or retirement of an item other than its candidate's target as `wrong-target` (a form
        failure), and so is a new rule from feedback on a store skill unless it is a repository
        rule tied to that skill's name."""
        ctx = self._op_context()
        out = []  # type: List[Tuple[Operation, Verdict]]
        for op in ops:
            c = kept[op.candidate]
            problem = sharing.operation_problem(op, c)
            if problem is None and isinstance(op, _RULE_OPS) and c.type not in QUOTED_TYPES:
                problem = "no-quote"
            if problem is not None:
                verdict = Verdict(False, problem)
            elif self._off_target(op, c, ctx) or self._untied_feedback_rule(op, c, ctx):
                verdict = Verdict(False, "wrong-target", form=True)
            else:
                verdict = check_operation(op, ctx)
            out.append((op, verdict))
        return out

    def _feedback(self, failed: List[Tuple[Operation, Verdict]]) -> str:
        scope = {i.id: i for i in items.in_scope(self.deps.conn, self.repo.id)}
        lines = []
        for op, verdict in failed:
            target = scope.get(getattr(op, "id", ""))
            origin = target is not None and target.origin_repo == self.repo.id
            helps = _FEEDBACK_HELP_ORIGIN if origin else _FEEDBACK_HELP
            lines.append("candidate %d, %s: %s%s" % (op.candidate, _op_name(op), verdict.reason,
                                                    helps.get(verdict.reason or "", "")))
        return "\n".join(lines)

    def _write_and_validate(self, kept: List[Candidate]) -> Tuple[List[Operation], List[Skip]]:
        """The operations that pass the code checks, and the skips of the answer they came from."""
        ops, skips = self._write(kept, None)
        checked = self._check(ops, kept)
        form = [(op, v) for op, v in checked if not v.ok and v.form]
        for op, v in checked:
            if not v.ok and not v.form:
                self._drop_operation("write", op, v.reason or "invalid")
        if form:
            self._log("rewrite-requested", count=len(form))
            ops, skips = self._write(kept, self._feedback(form))
            checked = self._check(ops, kept)
            for op, v in checked:
                if not v.ok:
                    self._drop_operation("rewrite", op, v.reason or "invalid")
        return self._consistent([op for op, v in checked if v.ok]), skips

    def _consistent(self, ops: List[Operation]) -> List[Operation]:
        """Drop what no longer makes sense together: a retirement whose replacement is a rule
        that was not created or a rule this answer also retires (`replacement-dropped`), every
        operation on a rule or skill that more than one operation targets, every skill this
        answer adds (a new skill, or a share of an offered skill) whose normalized name another
        one it adds shares (apply ignores the order of an answer, so no one of them can be
        preferred), all but the first (by name) new skill of a candidate, and the new skills that
        do not fit under the cap of skills per repository."""
        created = {op.candidate for op in ops if isinstance(op, CreateRule)}
        retired = {op.id for op in ops if isinstance(op, RetireRule)}
        kept = []  # type: List[Operation]
        for op in ops:
            if isinstance(op, RetireRule) and op.replaced_by is not None:
                number = _ref(op.replaced_by)
                if (op.replaced_by in retired if number is None else number not in created):
                    self._drop_operation("consistency", op, "replacement-dropped")
                    continue
            kept.append(op)
        targets = Counter(self._target_key(op) for op in kept)
        names = Counter(self._added_name(op) for op in kept)
        out = []  # type: List[Operation]
        for op in kept:
            name = self._added_name(op)
            if (isinstance(op, (PatchRule, RetireRule, PatchSkill, Share, Unshare))
                    and targets[self._target_key(op)] > 1):
                self._drop_operation("consistency", op, "duplicate-target")
            elif name is not None and names[name] > 1:
                self._drop_operation("consistency", op, "duplicate-name")
            else:
                out.append(op)
        return self._within_cap(self._one_skill_per_candidate(out))

    def _added_name(self, op: Operation) -> Optional[str]:
        """The normalized name (`validate.name_key`) of the skill the operation adds to this
        repository: a new skill, or a share of an offered skill; None for anything else."""
        if isinstance(op, CreateSkill):
            return name_key(op.name)
        if isinstance(op, Share):
            for item in self.elsewhere:
                if item.id == op.id and item.kind == "skill":
                    return name_key(item.name)
        return None

    @staticmethod
    def _target_key(op: Operation) -> Any:
        return op.id if isinstance(op, (PatchRule, RetireRule, PatchSkill, Share, Unshare)) else None

    def _one_skill_per_candidate(self, ops: List[Operation]) -> List[Operation]:
        first = {}  # type: Dict[int, str]
        for op in ops:
            if isinstance(op, CreateSkill) and (
                    op.candidate not in first or op.name < first[op.candidate]):
                first[op.candidate] = op.name
        out = []  # type: List[Operation]
        for op in ops:
            if isinstance(op, CreateSkill) and first[op.candidate] != op.name:
                self._drop_operation("consistency", op, "one-skill-per-candidate")
            else:
                out.append(op)
        return out

    def _within_cap(self, ops: List[Operation]) -> List[Operation]:
        """The operations with the new skills and shared skills beyond the room left under the
        cap of skills per repository dropped."""
        ctx = self._op_context()
        live = sum(1 for i in ctx.in_scope.values() if i.kind == "skill" and i.created_by_claudalyst)
        room = max(ctx.max_skills - live, 0)
        skills = {i.id for i in self.elsewhere if i.kind == "skill" and i.created_by_claudalyst}
        adds = sorted((op for op in ops if isinstance(op, CreateSkill)
                       or (isinstance(op, Share) and op.id in skills)),
                      key=lambda op: (op.candidate, op.name if isinstance(op, CreateSkill) else op.id))
        over = {id(op) for op in adds[room:]}
        out = []  # type: List[Operation]
        for op in ops:
            if id(op) in over:
                self._drop_operation("consistency", op, "skill-cap")
            else:
                out.append(op)
        return out

    def _trigger_test(self, ops: List[Operation]) -> List[Operation]:
        """Run the trigger test for each new skill (one screen-model call each when the test is
        enabled); a skill that fails is dropped with the test's reason. Runner errors propagate."""
        out = []  # type: List[Operation]
        for op in ops:
            reason = trigger_test(op, self.runner, self.cfg) if isinstance(op, CreateSkill) else None
            if reason is None:
                out.append(op)
            else:
                self._drop_operation("trigger", op, reason)
        return out

    def _record_loads(self) -> None:
        """Count each load of a live Claudalyst skill of this repository, once per segment.

        A load counts when its recorded name is `<prefix><name>` of such a skill; any other name
        is ignored. A skill's last-loaded time becomes the time of its newest load event (the
        clock when no event carries one) and never moves back, and no time stays more than
        `CLOCK_SKEW_S` ahead of the clock, a stored one included. The counts and the segment's
        `loads:<segment_ref>` marker in `meta` are written in one transaction, and a segment
        whose marker exists counts nothing. Upkeep may prune old markers. A pause recorded since
        the gate that covers a record, found under that transaction's write lock
        (`_hold_gate`), raises `_Paused` and nothing is counted.
        """
        conn = self.deps.conn
        marker = "loads:" + self.ref
        now = self.deps.clock()
        with db.transaction(conn):
            counts = [(i, self.loads.get(self.cfg.prefix + i.name, 0))
                      for i in items.in_scope(conn, self.repo.id, kind="skill")
                      if i.created_by_claudalyst]
            counts = [(i, n) for i, n in counts if n]
            if not counts or db.meta_get(conn, marker) is not None:
                return
            self._hold_gate()  # under the write lock, as the apply's (`_hold_apply`)
            limit = now + CLOCK_SKEW_S
            for item, n in counts:
                at = min(self.load_times.get(self.cfg.prefix + item.name, now), limit)
                last = at if item.last_loaded is None else min(item.last_loaded, limit)
                for _ in range(n):
                    items.record_load(conn, item.id, max(at, last))
            db.meta_set(conn, marker, "1")

    # -------------------------------------------------------------------- run

    def run(self) -> SegmentResult:
        """The segment's result; its loads of learned skills are counted first, whatever the
        gate decides, whether the model steps fail and on a replay, but not while paused. A
        pause recorded since the gate that covers a record ends it there as `paused`."""
        if self.withheld:
            self._log("records-withheld", reason="paused", count=self.withheld)
        if not self._paused():
            try:
                self._record_loads()
            except _Paused:
                self._log("segment-skipped", reason="paused")
                return SegmentResult("skipped", "paused")
        return self._run()

    def _paused(self) -> bool:
        row = db.repo_get(self.deps.conn, self.repo.id)
        return row is not None and paused_for(self.deps.conn, self.repo.id, row.paused,
                                              self.job)

    def _hold_apply(self) -> None:
        """Raise `_Paused` when the repository is paused for the job (`paused_for`) or a pause
        recorded since the gate covers a record (`_hold_gate`). The apply calls it inside its
        write transaction, so no pause commits between this check and the stored result."""
        if self.routed:
            self.source._hold_apply()
            if self._paused():
                raise _TargetPaused()
            self._target_gate()
            return
        if self._paused():
            raise _Paused()
        self._hold_gate()

    def _run(self) -> SegmentResult:
        deps, cfg = self.deps, self.cfg
        if items.segment_applied(deps.conn, self.ref):
            self._log("segment-skipped", reason="already-applied")
            return SegmentResult("skipped", "already-applied")
        self._forget_purpose()
        reason = gate(segment_stats(self.events), cfg.min_user_turns)
        if reason is not None:
            self._log("segment-skipped", reason=reason)
            return SegmentResult("skipped", reason)
        self.condensed = condense(self.events, self.repo.root, deps.home, cfg.limits)
        if not self.condensed.chunks:
            self._log("segment-skipped", reason="empty")
            return SegmentResult("skipped", "empty")
        try:
            return self._learn()
        except _Paused:
            self._log("segment-skipped", reason="paused")
            return SegmentResult("skipped", "paused", dropped=self.dropped)

    # ------------------------------------------------------------ targets

    def _for(self, repo: Repo) -> "_Segment":
        """This segment as it writes for `repo`, another repository the session worked in:
        that repository's profile and items, its pause and exclusions, and nothing offered from
        elsewhere. Its job names `repo`, so the pause history that gates it (`pause_windows`,
        before each model call and under the apply's write lock) includes that repository's
        pauses. The events, the condensed text and the dropped list are shared."""
        child = copy.copy(self)
        child.repo = repo
        child.job = dataclasses.replace(self.job, repo_id=repo.id)
        child.runner = _GatedRunner(child._target_gate, self.deps.runner)
        child.routed = True
        child.source = self
        child.row = refresh_profile(self.deps.conn, repo)
        child.tags = list(child.row.tags)
        child.elsewhere = []
        return child

    def _target_gate(self) -> None:
        """Before each model call for another repository: the pauses of the segment's own
        repository (its `source`), which end the segment, then that repository's pauses
        (`_hold_gate`) and its exclusion (`_hold_target`), which end only its group."""
        self.source._hold_gate()
        try:
            self._hold_gate()
        except _Paused:
            raise _TargetPaused()
        self._hold_target()

    def _hold_target(self) -> None:
        """Raise `_TargetExcluded` when the exclusion settings as they read now withhold the
        other repository this segment writes for; they may have changed since `_closed`."""
        current = _required_config(self.deps.paths.config, called_model=True).exclude_globs
        if skip_reason({}, None, self.repo, False, current) == "excluded":
            raise _TargetExcluded()

    def _closed(self, repo: Repo) -> Optional[str]:
        """Why nothing may be learned for another repository now, else None: "excluded", or
        "paused" when it is paused for the job or a pause of it on record covers a record of
        the segment (`pause_windows`), so nothing written while it was paused reaches it."""
        conn = self.deps.conn
        row = db.repo_get(conn, repo.id)
        job = dataclasses.replace(self.job, repo_id=repo.id)
        paused = (row is not None and paused_for(conn, repo.id, row.paused, job)
                  or len(unpaused(self.events, pause_windows(conn, job))) < len(self.events))
        return skip_reason({}, None, repo, paused, self.cfg.exclude_globs)

    def _groups(self, kept: List[Candidate]) -> List[Tuple["_Segment", List[Candidate], str]]:
        """The candidates split by the repository they are filed under, each with the segment
        that writes for it and the reference its apply claims. A new lesson (no `target`, not
        a share) whose evidence worked in one other Git repository goes there
        (`target.route`); the rest stay with the segment's own repository, written last under
        the segment's own reference, so a replay after a partial run finishes it. A lesson for
        a paused or excluded repository is dropped, never filed elsewhere."""
        owners = Owners(ROUTE_GIT_TIMEOUT_S, ROUTE_BUDGET_S)
        own = []  # type: List[Candidate]
        routed = {}  # type: Dict[str, Tuple[Repo, List[Candidate]]]
        for c in kept:
            repo = None
            if not c.target and c.type not in SHARE_TYPES:
                repo = route(self.events, self.condensed.user_events, c.evidence, owners)
            if repo is None or repo.id == self.repo.id:
                own.append(c)
            else:
                routed.setdefault(repo.id, (repo, []))[1].append(c)
        out = []  # type: List[Tuple[_Segment, List[Candidate], str]]
        for repo, group in routed.values():
            reason = self._closed(repo)
            if reason is not None:
                for c in group:
                    self._log("candidate-dropped", stage="route", chunk=c.chunk, reason="target-" + reason)
                    self.dropped.append("route:%s" % ("target-" + reason))
                continue
            self._log("candidates-routed", target=repo.id, count=len(group))
            out.append((self._for(repo), group, "%s@%s" % (self.ref, repo.id)))
        if own:
            out.append((self, own, self.ref))
        return out

    def _apply_group(self, kept: List[Candidate], ref: str) -> Optional[List[Applied]]:
        """Write, check and apply the candidates for this segment's repository under `ref`;
        None when no operation and no covering skip came of them."""
        deps, cfg = self.deps, self.cfg
        ops, skips = self._write_and_validate(kept)
        # Only a quote-checked candidate confirms the item it says covers it.
        skips = [s if kept[s.candidate].type in QUOTED_TYPES
                 else dataclasses.replace(s, covered_by=None) for s in skips]
        ops = self._trigger_test(ops)
        if not ops and not any(s.covered_by for s in skips):
            return None
        applied = apply_operations(
            ApplyContext(conn=deps.conn, paths=deps.paths, repo_id=self.repo.id,
                         session_id=str(self.job.session_id), segment_ref=ref,
                         at=deps.clock(), candidates=kept,
                         user_lines=dict(self.condensed.user_lines), home=deps.home,
                         max_skills=cfg.max_skills_per_repo, prefix=cfg.prefix,
                         job_id=self.job.id, check=self._hold_apply), ops, skips)
        if any(a.action != "ignored" for a in applied):
            deps.materialize(self.repo)
        return applied

    def _learn(self) -> SegmentResult:
        """Screen, write, check and apply the condensed segment, each lesson for the repository
        it is filed under (`_groups`). A pause found by an apply under its write lock
        (`paused_for`), or one recorded since the gate that covers a record it let through
        (`_hold_gate`, right before each model call, and under the write lock of the purpose
        write and the apply), ends it as `paused`."""
        kept = self._screen()
        if not kept:
            self._log("segment-finished", status="nothing", reason="no-candidates")
            return SegmentResult("nothing", "no-candidates", dropped=self.dropped)
        applied = []  # type: List[Applied]
        wrote = False
        for segment, group, ref in self._groups(kept):
            try:
                done = segment._apply_group(group, ref)
            except _TargetClosed as closed:
                # Another repository closed while its group ran: only that group is dropped.
                reason = ("target-excluded" if isinstance(closed, _TargetExcluded)
                          else "target-paused")
                for c in group:
                    self._log("candidate-dropped", stage="route", chunk=c.chunk, reason=reason)
                    self.dropped.append("route:" + reason)
                continue
            if done is not None:
                wrote = True
                applied.extend(done)
        if not wrote:
            self._log("segment-finished", status="nothing", reason="no-operations")
            return SegmentResult("nothing", "no-operations", dropped=self.dropped)
        changed = [a for a in applied if a.action != "ignored"]
        status = "applied" if changed else "nothing"
        self._log("segment-finished", status=status, applied=len(changed),
                  dropped=len(self.dropped))
        return SegmentResult(status, None if changed else "no-change", applied=applied,
                             dropped=self.dropped)


def run_segment(events: List[Event], repo: Repo, job: Job, segment_ref: str,
                deps: Deps) -> SegmentResult:
    """One segment through gate, screen, write, validate and apply."""
    return _Segment(events, repo, job, segment_ref, deps).run()


def segment_ref(session_id: str, events: List[Event], start: int, end: int, index: int) -> str:
    """A reference for a segment that is the same on every run over the same records.

    It is built from the session id and the record ids of the segment's first and last events,
    so a retry, a duplicate job or a different `end_offset` give the same value. When either record
    id is missing it falls back to the session id, the parse range's `start` and `end` offsets and
    the segment's `index`, which is stable only for the same range.
    """
    first = valid_record_id(events[0].record_id) if events else None
    last = valid_record_id(events[-1].record_id) if events else None
    if first and last:
        return "%s:%s:%s" % (session_id, first, last)
    return "%s:%d-%d:%d" % (session_id, start, end, index)


def _recorded_checkouts(conn: Any, repo_id: str) -> List[str]:
    """Every checkout root recorded for the repository: its `repos` root first, then those
    with learned-folder rows or proposals. Unverified: a root may since name another one."""
    roots = []  # type: List[str]
    row = db.repo_get(conn, repo_id)
    if row is not None and row.root:
        roots.append(row.root)
    roots.extend(root for rid, root in materialized.checkouts(conn) if rid == repo_id)
    for r in conn.execute("SELECT DISTINCT checkout_root FROM proposals WHERE repo_id = ?",
                          (repo_id,)):
        root = materialized.root_from_value(r["checkout_root"])
        if root is not None:
            roots.append(root)
    return list(dict.fromkeys(roots))


def _other_checkout(conn: Any, job: Job, exclude_globs: Sequence[str]) -> Optional[str]:
    """Another recorded checkout of the job's repository (`_recorded_checkouts`) that exists
    now, resolved again, is that repository and is not excluded by its root, judged as
    `skip_reason` judges a checkout. An exclusion by the repository's identity covers every
    checkout of it alike, so it is left to the caller's judgment of the checkout returned."""
    for root in _recorded_checkouts(conn, job.repo_id):
        if root == job.cwd or not Path(root).is_dir():
            continue
        repo = resolve_repo(root)
        by_root = dataclasses.replace(repo, identity=repo.root)  # its root alone
        if (repo.id == job.repo_id
                and skip_reason({}, None, by_root, False, exclude_globs) is None):
            return root
    return None


def process_job(job: Job, deps: Deps) -> List[SegmentResult]:
    """Run a segment job: every segment of `[start_offset, end_offset)`, then commit the ledger.

    A segment whose evidence already exists under its reference is skipped as `already-applied`
    without a model call, which makes a retry or a duplicate job safe. A segment whose candidates
    were all dropped leaves no evidence, so a retry screens it again (more model calls, nothing
    stored twice).

    Parsing starts at the committed offset when that lies inside the range, so a range that
    overlaps one already processed (two jobs for one stretch of the transcript) never screens
    the same records again. A range wholly behind the committed offset is parsed from its own
    start, and its segments are skipped as `already-applied` where they left evidence.

    A transcript that is missing when the job runs, or vanishes while it is read, raises
    `FileNotFoundError`: the worker counts it as a failure, retries, and holds the later jobs of
    the session until this one is done or dropped, so the ledger never moves past a range that
    was not read. A job without a transcript path is skipped.

    A commit moves the ledger only when it already reaches the job's start (`db.ledger_reach`:
    committed work and the skips it reaches). Otherwise an earlier range is still outstanding,
    such as one a reschedule hid from the worker's scan of the queue, and the job's range is
    recorded as a skip (`db.ledger_skip_range`) that the ledger crosses once the work before it
    commits, so no interleaving moves the ledger past a range that was not read.

    A job queued before its session's last ledger reset (`stale_generation`) is skipped as
    `stale-generation` and never moves the ledger, which now counts the bytes of the
    transcript that replaced its range: neither at its start nor at its commit, checked again
    under the write lock that commit or a reset is written in.

    Every segment's records pass the pause gate before anything else reads them (`_Segment`):
    a record timed inside a pause that counts for the job (`pause_windows`, `unpaused`) never
    reaches a prompt, a count or the store, whatever the offsets queued. The gate is read
    again before each model call, and under the write lock of each store write a segment
    leads to: a pause recorded meanwhile that covers a record it let through ends the job
    there, as a pause found by the apply does.

    A job whose working folder is gone runs against another recorded checkout of the same
    repository (its `repos` root, or one with learned-folder rows or proposals) that exists now,
    still resolves to it and is not excluded by its root, so an excluded checkout never skips
    the range of an included one. With none, it raises `CheckoutMissing` with the ledger
    untouched, and the worker requeues it without counting an attempt or taking a place in the
    hourly budget: the range of a removed worktree or of a checkout moved away for a while
    waits up to `worker.CHECKOUT_WAIT_S` from the job's creation for a checkout to come back,
    then the job counts as a failure. A working folder that now resolves to another repository
    (its path was reused) runs the same way against such a checkout; with none, it raises
    `RepoMismatch` (below), which the worker handles as a missing checkout. A gone working
    folder that is itself excluded by its path or a folder above it (`gate.path_excluded`), or
    a reused one excluded by the root of the top folder git tells for it (by its path and the
    folders above it when git tells none), is skipped as excluded without looking for another.

    A transcript whose complete size, measured when the job runs, is below the range's start,
    below the end of a range that does not end before its start, or below the ledger's
    enqueued offset (read before that measurement, so a capture that measures a grown file
    meanwhile never counts) shrank (a transcript only grows): the range's bytes may now be
    others, typed while paused, as for a job queued before a pause during which a shorter file
    replaced the transcript. The ledger is reset to 0, or past the bytes skipped while paused or
    excluded that the shorter file still holds (`db.ledger_skipped_within`), and the job is
    skipped. The offset and the size are read and measured again under the write lock the reset
    is written in, so a stretch a resume or a capture skipped meanwhile is never reset below; a
    file that grew past the range by then still shrank, and is reset all the same. A
    range that ends before its start over a file that did not shrink holds nothing new and is
    skipped, the ledger untouched. A transcript that cannot be measured now, its last record
    unfinished at or past `transcript.TAIL_SCAN_BYTES` while it is still being written, raises
    `transcript.UnfinishedRecord` from either measurement with the ledger untouched (a reset's
    transaction rolls back), and the worker requeues the job without counting an attempt or
    taking a place in the hourly budget, so its range waits for that record to end or for the
    file to sit idle (`transcript.TAIL_IDLE_S`, judged by `deps.clock`). One that shrank is
    measured all the same, past the cap (`complete_size`'s `below`), so the shrink is seen
    before that record can end past the offset and hide it.

    The exclusion settings are read before choosing the checkout and before each model call.
    Unreadable settings defer the job. A newly excluded range is skipped and committed.
    A job that is skipped because of the repository (it is paused since before the job was
    created, or excluded: its folder's repository, the one the folder the session runs in
    resolves to, `gate.runs_excluded`, or a gone or reused folder it was queued from, judged as
    above before any other checkout is sought) commits the ledger to the end of its range, so a
    later resume does not learn from that period. A pause found by a segment's apply ends the job
    there: that segment applies nothing, later segments are not run, and the ledger is not
    committed; the job's range, never run again, is recorded as a skip, in the transaction that
    marks the job as having applied all its work. `RepoMismatch` is
    raised, with the ledger untouched, when the folder now resolves to another repository and no
    other recorded checkout of the job's repository that is not excluded by its root does.

    A segment's apply records in the same transaction that this job applied part of its work,
    and a commit that ends the job (of its range, of a skip because of the repository, or of
    its range recorded as a skip behind outstanding work or after a pause stopped it) that it
    applied all of it (`db.mark_job_applied`). So the worker can tell a job that stopped
    after all its work, which it never runs again, from one that stopped partway, and both
    from one whose range other work covered.
    """
    if job.kind != "segment":
        raise ValueError("not a segment job")
    conn = deps.conn

    def skipped(reason: str) -> List[SegmentResult]:
        log(deps.paths, "job-skipped", job=job.id, reason=reason)
        return [SegmentResult("skipped", reason)]

    session_id = job.session_id
    if not session_id:
        return skipped("session-unknown")
    if not job.transcript_path:
        return skipped("transcript-missing")
    if stale_generation(conn, job):
        return skipped("stale-generation")
    path = Path(job.transcript_path)
    if not path.is_file():
        raise FileNotFoundError("transcript missing")
    # Read before the measurement: a capture marks only a size it measured, so for a file
    # that only grew since, this offset is never above the size measured next.
    enqueued = db.ledger_get(conn, session_id).enqueued_offset
    # Below the range's end (its start, for a range that ends before it) or below what was
    # queued, the file shrank.
    bound = job.start_offset if job.end_offset is None else max(job.start_offset, job.end_offset)
    # Measured now: the ledger is reset only for a file that shrank. A last record unfinished
    # at or past the scan cap raises here and below, before anything changes
    # (`UnfinishedRecord`), unless the file is below what it is compared with (`below`).
    size = complete_size(path, deps.clock, below=max(bound, enqueued))
    if size < max(bound, enqueued):
        with db.transaction(conn):
            # Read and measured again under the write lock the reset is written in: a stretch
            # a resume or a capture skipped meanwhile is kept, never reset below. A file that
            # grew past the range since is the shorter one written on: it shrank all the same.
            enqueued = db.ledger_get(conn, session_id).enqueued_offset
            size = complete_size(path, deps.clock, below=max(bound, enqueued))
            stale = stale_generation(conn, job)
            if not stale:
                # The next capture queues the replacement from its start, never a skipped
                # stretch.
                db.ledger_reset(conn, session_id,
                                db.ledger_skipped_within(conn, session_id, size))
        if stale:
            return skipped("stale-generation")
        return skipped("transcript-shrank")
    if job.end_offset is not None and job.end_offset < job.start_offset:
        return skipped("no-new-data")  # an inverted range over a file that did not shrink
    end = size if job.end_offset is None else min(job.end_offset, size)
    committed = db.ledger_get(conn, session_id).offset
    start = max(job.start_offset, committed) if committed < end else job.start_offset

    def advance(offset: int, record_id: Optional[str]) -> None:
        """Commit the ledger to `offset` when it reaches the job's start (`db.ledger_reach`);
        otherwise an earlier range is still outstanding, and the job's range is recorded as a
        skip the ledger crosses once that work commits. Inside the caller's transaction."""
        if db.ledger_reach(conn, session_id) >= job.start_offset:
            db.ledger_commit(conn, session_id, offset, record_id)
        else:
            db.ledger_skip_range(conn, session_id, job.start_offset, offset)

    def commit(offset: int, record_id: Optional[str], *, excluded: bool = False) -> None:
        with db.transaction(conn):
            if not stale_generation(conn, job):  # a reset since leaves the new ledger alone
                if excluded:
                    db.ledger_keep_skipped(conn, session_id, start, offset)
                advance(offset, record_id)
            db.mark_job_applied(conn, job.id)

    def skipped_and_committed(reason: str) -> List[SegmentResult]:
        commit(end, db.ledger_get(conn, session_id).record_id, excluded=reason == "excluded")
        return skipped(reason)

    queued = job.cwd  # the checkout the job carries, judged by its path before another runs it
    globs = _required_config(deps.paths.config, called_model=False).exclude_globs
    queued_root = None  # a reused checkout with a known Git root is judged by that root alone

    def queued_excluded(exclude_globs: Sequence[str]) -> bool:
        if queued_root is None:
            return path_excluded(queued, exclude_globs)
        return skip_reason({}, None, queued_root, False, exclude_globs) == "excluded"

    if not Path(job.cwd).is_dir():
        if queued_excluded(globs):
            return skipped_and_committed("excluded")  # a removed excluded checkout
        other = _other_checkout(conn, job, globs)
        if other is None:
            raise CheckoutMissing("checkout missing")
        job = dataclasses.replace(job, cwd=other)
    repo = resolve_repo(job.cwd)
    if repo.id != job.repo_id:
        # A reused path is judged by the top folder git tells for it, its root alone as
        # `_other_checkout` judges one, so a failed identity lookup in an included repository
        # below an excluded folder waits (`RepoMismatch`); by its path only without one.
        if repo.git_top and job.cwd == queued:
            queued_root = dataclasses.replace(repo, identity=repo.root)
        if job.cwd == queued and queued_excluded(globs):
            return skipped_and_committed("excluded")  # a reused excluded checkout path
        other = _other_checkout(conn, job, globs)
        if other is not None:
            job = dataclasses.replace(job, cwd=other)
            repo = resolve_repo(other)
    if repo.id != job.repo_id:
        raise RepoMismatch("the folder no longer resolves to the job's repository")
    row = refresh_profile(conn, repo)
    reason = skip_reason({}, job.transcript_path, repo, paused_for(conn, repo.id, row.paused, job), globs)
    # The job's folder may be another checkout of the repository than the one the session runs
    # in (a session start's catch-up, `_other_checkout`): exclusion is judged by the session's.
    resolved = {job.cwd: repo}
    if reason is None and runs_excluded(str(path), session_id, globs, resolved=resolved):
        reason = "excluded"
    if reason is not None:
        return skipped_and_committed(reason)

    called_model = False

    def check_exclusions() -> None:
        nonlocal called_model
        current = _required_config(deps.paths.config, called_model=called_model).exclude_globs
        if current != globs and ((job.cwd != queued and queued_excluded(current))
                                 or skip_reason({}, None, repo, False, current)
                                 or runs_excluded(str(path), session_id, current, resolved=resolved)):
            raise _Excluded()
        called_model = True

    deps = dataclasses.replace(deps, runner=_GatedRunner(check_exclusions, deps.runner))
    parsed = parse(path, start, job.end_offset)
    results = []  # type: List[SegmentResult]
    for index, events in enumerate(split_at_compactions(parsed.events)):
        ref = segment_ref(session_id, events, start, parsed.end_offset, index)
        try:
            results.append(run_segment(events, repo, job, ref, deps))
        except _Excluded:
            return results + skipped_and_committed("excluded")
        if results[-1].reason == "paused":
            # The job ends and its range is not run again: a skip the ledger crosses once the
            # work before it commits, never a commit. The job's work is done, so the worker's
            # recovery never runs it again (`db.mark_job_applied`).
            with db.transaction(conn):
                if not stale_generation(conn, job):
                    db.ledger_skip_range(conn, session_id, job.start_offset, parsed.end_offset)
                db.mark_job_applied(conn, job.id)
            log(deps.paths, "job-stopped", job=job.id, reason="paused")
            return results
    if not results:
        results.append(SegmentResult("skipped", "no-events"))
    if any(r.reason == "already-applied" for r in results):
        deps.materialize(repo)  # an earlier attempt may have stopped before materializing
    record_id = parsed.last_record_id or db.ledger_get(conn, session_id).record_id
    commit(parsed.end_offset, record_id)
    return results
