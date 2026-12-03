"""Run a model step: the `claude` executable in print mode, a file exchange, or a test double."""

import hashlib
import json
import math
import os
import re
import shutil
import signal
import queue
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import IO, Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from typing import Protocol
from zoneinfo import ZoneInfo

from claudalyst.schemas import (MAX_ANSWER_CHARS, SchemaError, cap_numbers, parse_json_answer,
                                strict_loads, wire)

# The envelope carries the answer twice (result and structured_output), plus its own numbers.
ENVELOPE_MAX_CHARS = 2 * MAX_ANSWER_CHARS + 100000
ENVELOPE_NUMBER_CHARS = 40

# Bytes read from the child while it runs; past either limit the child is killed. A character
# is at most four bytes of UTF-8, and the message stream carries the answer once more than the
# envelope does (the assistant turn), plus a few small messages.
MAX_STDOUT_BYTES = 6 * ENVELOPE_MAX_CHARS
MAX_STDERR_BYTES = 1 << 20
_CHUNK = 1 << 16

# Wording that names a usage limit; matched case-insensitively against failure text.
USAGE_LIMIT_PATTERNS = (
    r"usage limit",
    r"limit reached",
    r"limit will reset",
    r"rate limit",
    r"too many requests",
    r"hit your (?:[\w-]+ )?limit",
)

# Bounds for a reset time reported by the CLI, in seconds from now: a weekly reset, plus the
# hour a clock change can add and the margin after a worded minute.
MIN_RETRY_AFTER = 1.0
MAX_RETRY_AFTER = 7 * 24 * 3600.0 + 2 * 3600.0

# Wording of a connection or network failure, matched like the usage-limit wording.
TRANSIENT_PATTERNS = (
    r"\bECONN(?:REFUSED|RESET|ABORTED)\b",
    r"\bENOTFOUND\b",
    r"\bEAI_AGAIN\b",
    r"\bETIMEDOUT\b",
    r"\bENETUNREACH\b",
    r"connection (?:error|refused|reset|failed)",
    r"network (?:error|is unreachable)",
    r"unable to connect",
    r"could not resolve",
    r"fetch failed",
    r"socket hang up",
    r"overloaded",
)

_RESET_EPOCH = re.compile(r"\|\s*(\d{9,13})\b")
# The reset time as the CLI words it: "resets 11am (UTC)", "resets Mon 9am (Europe/Athens)",
# "resets Oct 9, 3:30pm". A time without a zone is local time.
_RESET_WORDS = re.compile(
    r"\bresets\s+(?:on\s+)?"
    r"(?:(?P<tomorrow>tomorrow)|(?P<weekday>mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?"
    r"|(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2})"
    r"(?:st|nd|rd|th)?)?,?\s*(?:at\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<zone>[^()]{1,64})\))?",
    re.IGNORECASE)
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESET_MARGIN_S = 60.0  # a worded reset names a minute; wait one more so the limit has lifted

# Turns one model call may take. An answer that does not match `--json-schema` is sent back
# for the model to correct, which takes another turn; with one turn only, such a call ends as
# `error_max_turns` instead. No tool is available, so a turn can do nothing else.
MAX_TURNS = 3


class RunnerError(Exception):
    """A model step failed. A failed `claude` run (`classify_failure`) carries the CLI's own
    codes for it, each None when absent: `code`, the envelope's `subtype` (`failure_code`),
    `exit`, the exit code, and `status`, the API error status."""

    code = None  # type: Optional[str]
    exit = None  # type: Optional[int]
    status = None  # type: Optional[int]


# A result with the success subtype can still carry an API error.
_CODE = frozenset({"success", "error_during_execution", "error_max_turns",
                   "error_max_budget_usd", "error_max_structured_output_retries"})


def failure_code(value: Any) -> Optional[str]:
    """Return a known CLI result subtype, `other` for an unknown value, or None if absent."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and value in _CODE else "other"


class UsageLimitError(RunnerError):
    """The account hit its usage limit; retry_after is seconds from now, when known."""

    def __init__(self, message: str = "usage limit reached",
                 retry_after: Optional[float] = None,
                 overage_status: Optional[str] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.overage_status = overage_status  # what the refusing call said about extra usage


class TransientError(RunnerError):
    """The model call did not reach an answer for a reason that is not the range's fault: a
    connection or network failure, a server-side error, or a timeout before any output."""


class RunnerTimeout(RunnerError):
    """The model step did not finish in time."""


class NoOutputTimeout(RunnerTimeout, TransientError):
    """The model step timed out before it printed anything."""


class MalformedOutput(RunnerError):
    """The model step produced output that is not a usable answer."""


class PendingAnswer(RunnerError):
    """No answer exists yet for this prompt."""


class ModelRunner(Protocol):
    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        ...


def print_mode_argv(command: Sequence[str], model: str, effort: str,
                    schema: dict) -> List[str]:
    """The argument list for one tool-less, sessionless print-mode call of at most `MAX_TURNS`
    turns. Its output is the message stream, one JSON object per line, so the account's rate
    limits (`rate_limit_event`) arrive with the result."""
    return [*command, "-p", "--model", model, "--effort", effort,
            "--max-turns", str(MAX_TURNS), "--tools", "", "--disallowedTools", "mcp__*",
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(wire(schema), separators=(",", ":")),
            "--no-session-persistence"]


def _retry_after(text: str, now: Optional[float] = None) -> Optional[float]:
    """Seconds until the reported reset, clamped to `MIN_RETRY_AFTER`..`MAX_RETRY_AFTER`: from the
    latest epoch after a `|` that is still to come, else from the reset time the CLI words; None
    when neither is readable."""
    now = time.time() if now is None else now
    epochs = [float(m.group(1)) for m in _RESET_EPOCH.finditer(text)]
    epochs = [e / 1000.0 if e > 1e11 else e for e in epochs]  # milliseconds
    upcoming = [e for e in epochs if e > now]  # one already past, on a call just refused, is stale
    if upcoming:
        return min(max(max(upcoming) - now, MIN_RETRY_AFTER), MAX_RETRY_AFTER)
    for worded in _RESET_WORDS.finditer(text):
        seconds = _worded_reset(worded, now)
        if seconds is not None:  # signed: the named minute may have begun already
            return min(max(seconds + RESET_MARGIN_S, MIN_RETRY_AFTER), MAX_RETRY_AFTER)
    return None


def _zone(name: Optional[str]) -> Optional[tzinfo]:
    """The named zone; None for local time (no name). Raises LookupError for a zone this
    machine does not know, such as on a system without a time zone database."""
    if not name:
        return None
    if name.upper() in ("UTC", "GMT", "Z"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception as exc:  # unknown key, malformed key, or no time zone database
        raise LookupError(name) from exc


def _worded_reset(match: "re.Match[str]", now: float) -> Optional[float]:
    """Seconds from now to the next moment the words name, negative while the named minute is
    under way (it counts as still to come until it ends); None when they name no time (an hour
    with neither minutes nor am/pm), an unknown zone, or a moment past the bound. An hour a
    clock change repeats is tried at both of its moments."""
    hour, minute = int(match.group("hour")), int(match.group("minute") or 0)
    half = (match.group("half") or "").replace(".", "").lower()
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    elif match.group("minute") is None:
        return None
    if hour > 23 or minute > 59:
        return None
    try:
        zone = _zone(match.group("zone"))
    except LookupError:
        return None
    today = datetime.fromtimestamp(now, zone).date()
    if match.group("month"):
        month, day = _MONTHS.index(match.group("month")[:3].lower()) + 1, int(match.group("day"))
        days = []  # type: List[date]
        for year in (today.year, today.year + 1):
            try:
                days.append(date(year, month, day))
            except ValueError:  # no such day that year
                pass
    elif match.group("weekday"):
        wanted = _WEEKDAYS.index(match.group("weekday")[:3].lower())
        days = [today + timedelta(days=k) for k in range(8)
                if (today + timedelta(days=k)).weekday() == wanted]
    elif match.group("tomorrow"):
        days = [today + timedelta(days=1)]
    else:
        days = [today, today + timedelta(days=1)]
    moments = []  # type: List[float]
    for d in days:
        # Only a moment the zone's clock really shows (a clock change skips some), and of an
        # hour it repeats, the later one still to come, so the wait never ends early.
        valid = set()
        for fold in (0, 1):
            stamp = datetime(d.year, d.month, d.day, hour, minute, tzinfo=zone, fold=fold).timestamp()
            shown = datetime.fromtimestamp(stamp, zone)
            if (shown.hour, shown.minute) == (hour, minute):
                valid.add(stamp)
        upcoming = sorted(m for m in valid if m + RESET_MARGIN_S > now)
        if upcoming:
            moments.append(upcoming[-1])
    if not moments:
        return None
    seconds = min(moments) - now
    return seconds if seconds <= MAX_RETRY_AFTER else None


# The structure of a message strict parsing refuses is read without building any value: a
# string token, and any structural character outside strings. A JSON string never holds a line
# feed, so a string token ends on its line.
_TOKEN = re.compile(r'[{}\[\]",:]')
_STRING = re.compile(r'"[^"\\\n]*(?:\\[^\n][^"\\\n]*)*"')
_SPACE = re.compile(r"[ \t\n\r]*")
_OPEN = {"}": ord("{"), "]": ord("[")}
_TYPE_CHARS = 64  # the longest `type` value read from a message strict parsing refuses
# The longest string token decoded for it: room for every character written as a `\uXXXX`
# escape, plus the quotes.
_TYPE_TOKEN_CHARS = 6 * _TYPE_CHARS + 2
Frame = Tuple[Optional[str], Optional[dict]]


def _skip(text: str, at: int) -> int:
    match = _SPACE.match(text, at)
    return match.end() if match else at


def _short(token: str) -> Optional[str]:
    """The value of a string token, when it is at most `_TYPE_CHARS` characters long once its
    escapes are read; else None. A longer token is never decoded."""
    if len(token) > _TYPE_TOKEN_CHARS:
        return None
    try:
        value = json.loads(token)
    except ValueError:
        return None
    return value if isinstance(value, str) and len(value) <= _TYPE_CHARS else None


def _scan(line: str) -> Tuple[List[str], bool]:
    """Walk the object that opens the line without building any value or recursing: the string
    values of its top-level `type` keys, and whether the object closed. The walk stays within
    the line: a stream-json message never spans lines, as a JSON string holds no line feed. It
    stops where the object closes, where a bracket closes what it did not open, or where a
    string or the line breaks off."""
    types = []  # type: List[str]
    stack = bytearray()  # the open brackets
    key = None  # type: Optional[str]  # the top-level key whose value comes next
    keyed = True  # at the top level, the next string is a key
    i = 0
    while True:
        match = _TOKEN.search(line, i)
        if match is None:
            return types, False
        at = match.start()
        char = line[at]
        if char == '"':
            token = _STRING.match(line, at)
            if token is None:
                return types, False
            i = token.end()
            if len(stack) == 1 and keyed:
                key, keyed = _short(token.group()), False
            continue
        i = at + 1
        if char in "{[":
            stack.append(ord(char))
        elif char in "}]":
            if not stack or stack[-1] != _OPEN[char]:
                return types, False
            stack.pop()
            if not stack:
                return types, True
        elif len(stack) == 1:
            if char == ",":
                key, keyed = None, True
            else:  # the colon after a top-level key: only a short string literal is a type
                value = _STRING.match(line, _skip(line, i)) if key == "type" else None
                name = _short(value.group()) if value is not None else None
                if name is not None:
                    types.append(name)
                key = None


def _frame(line: str) -> Tuple[Frame, ...]:
    """The messages on one line, as (type, message) pairs; none when the line opens no object
    or nothing in it tells what it is.

    A line strict parsing accepts gives its message. One it refuses (`_scan`) stays, with no
    message, under its top-level `type`; a billing event and a result win over any other type
    the same object names. An object that names both counts as both, the billing event first:
    a call that may have billed, whose last result cannot be read. When the object breaks off
    before it names a type, a mention of a rate-limit event counts as one."""
    if not line.startswith("{"):
        return ()
    try:
        value = strict_loads(line, ENVELOPE_NUMBER_CHARS, ENVELOPE_MAX_CHARS)
    except SchemaError:
        value = None
    if isinstance(value, dict):
        return ((_kind(value), value),)
    types, whole = _scan(line)
    names = sorted(set(types))
    kinds = [n for n in ("rate_limit_event", "result") if n in names]
    if not kinds and len(names) == 1:
        kinds = names
    if not kinds and not whole and '"rate_limit_event"' in line:
        kinds = ["rate_limit_event"]
    return tuple((kind, None) for kind in kinds)


def _frames(stdout: str) -> Iterator[Frame]:
    """The print-mode output as (type, message) pairs (`_frame`), from each line that opens an
    object at its first column, read one line at a time as the caller asks for them. Only a
    line feed ends a line: `splitlines` would also split at U+2028 and its kind, which a JSON
    string may hold as they are. Any other line, such as debug output, an array or an indented
    line, is skipped, and never hides the lines after it."""
    start = 0
    while start <= len(stdout):
        end = stdout.find("\n", start)
        end = len(stdout) if end < 0 else end
        if stdout.startswith("{", start):
            yield from _frame(stdout[start:end].rstrip(" \t\r"))
        start = end + 1


def _kind(message: dict) -> Optional[str]:
    kind = message.get("type")
    return kind if isinstance(kind, str) else None


def _envelope(stdout: str) -> Optional[dict]:
    """The result envelope: the last `result` message of the stream. When strict parsing
    refused that last result there is none: an earlier one never stands in for it."""
    envelope = None  # type: Optional[dict]
    for kind, message in _frames(stdout):
        if kind == "result":
            envelope = message
    return envelope


def _plain_answer(envelope: Optional[dict]) -> bool:
    """The result plainly says it is no error: its `is_error` is exactly false. Any other
    value, such as 1 or null, or none at all, leaves it unclear, which never proves success."""
    return envelope is not None and envelope.get("is_error") is False


def _maybe_answer(envelope: Optional[dict]) -> bool:
    """The result may hold an answer: its `is_error` is false, or absent. Any other value,
    such as 1 or null, leaves it unclear, which is no answer."""
    return envelope is not None and envelope.get("is_error", False) is False


class Window(NamedTuple):
    """One usage window of the account, such as `five_hour` or `seven_day`."""
    name: str
    utilization: Optional[float]  # 1.0 is the whole allowance
    resets_at: Optional[float]  # epoch seconds


class LimitEvent(NamedTuple):
    """One `rate_limit_event` as read; a field it leaves out or that does not fit is None."""
    status: Optional[str]
    kind: Optional[str]  # the window it is about
    resets_at: Optional[float]  # when that window resets, as this event alone reports it
    billed: bool  # it billed extra usage, or could not be read, or did not plainly say no
    overage_status: Optional[str]


class RateLimits(NamedTuple):
    """What Claude Code reported about the account's plan limits during one call."""
    # The last event that gave a status: that status, the window it names and that window's
    # reset as the same event reports it, each None when that event leaves it out.
    status: Optional[str]  # "allowed", "allowed_warning" or "rejected"
    kind: Optional[str]
    resets_at: Optional[float]  # epoch seconds
    overage_status: Optional[str]  # "allowed" when a call past the plan's limit bills credits
    # The resets of the windows of the events that billed extra usage (credits), or that could
    # not be read or did not plainly say no, each as that event reports it: the latest known
    # one, then None when any is unknown. Empty when no event billed.
    billed: Tuple[Optional[float], ...]
    refusals: Tuple[Optional[float], ...]  # the same, of the events that refused the plan
    # The stream's last result does not say it is an error (`_envelope`). A flag that is
    # neither true nor false counts as answered here, so a refusal on such a call counts as
    # billed: billing fails safe. It decides only whether the call may have billed; whether
    # the plan took it is `succeeded`.
    answered: bool
    windows: Tuple[Window, ...]
    # What the refusing events say about extra usage: "rejected" only when every one says so.
    refusal_overage: Optional[str] = None
    # The refusing events that were not billed themselves, as far as the wait for the limit
    # needs them (`_limit_error`): those with the earliest and the latest known reset, and one
    # whose reset is unknown.
    unpaid: Tuple[LimitEvent, ...] = ()
    # The call plainly succeeded: the CLI exited 0 and the last result plainly says it is no
    # error (`_plain_answer`, a flag that is exactly false). False when the exit code is
    # unknown.
    succeeded: bool = False
    # The resets of the readable events that did not say whether they billed (no
    # `isUsingOverage`), kept like `billed`. Under the `credits` setting at pause they count
    # as billed (`_billed_until`).
    unstated: Tuple[Optional[float], ...] = ()

    @property
    def overage(self) -> bool:
        return bool(self.billed)


_LIMIT_NAME = re.compile(r"[a-z0-9_]{1,32}\Z")
_LIMIT_STATUS = ("allowed", "allowed_warning", "rejected")
MAX_WINDOWS = 8


def _epoch(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number / 1000.0 if number > 1e11 else number  # milliseconds


def _fraction(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and 0 <= number <= 10 else None


def _name(value: object) -> Optional[str]:
    return value if isinstance(value, str) and _LIMIT_NAME.match(value) else None


class _Resets:
    """The resets a run of events reports, kept as far as decisions need them: the latest
    known one, and whether any is unknown."""

    def __init__(self) -> None:
        self.latest = None  # type: Optional[float]
        self.unknown = False

    def add(self, reset: Optional[float]) -> None:
        if reset is None:
            self.unknown = True
        elif self.latest is None or reset > self.latest:
            self.latest = reset

    def value(self) -> Tuple[Optional[float], ...]:
        return ((self.latest,) if self.latest is not None else ()) + ((None,) if self.unknown else ())


class _Unpaid:
    """The refusing events that were not billed themselves, kept as far as the wait needs them
    (`RateLimits.unpaid`)."""

    def __init__(self) -> None:
        self.earliest = None  # type: Optional[LimitEvent]
        self.latest = None  # type: Optional[LimitEvent]
        self.unknown = None  # type: Optional[LimitEvent]

    def add(self, event: LimitEvent) -> None:
        reset = event.resets_at
        if reset is None:
            self.unknown = self.unknown or event
            return
        if self.earliest is None or reset < (self.earliest.resets_at or 0.0):
            self.earliest = event
        if self.latest is None or reset > (self.latest.resets_at or 0.0):
            self.latest = event

    def value(self) -> Tuple[LimitEvent, ...]:
        kept = []  # type: List[LimitEvent]
        for event in (self.earliest, self.latest, self.unknown):
            if event is not None and not any(e is event for e in kept):
                kept.append(event)
        return tuple(kept)


def rate_limits(stdout: str, returncode: Optional[int] = None) -> Optional[RateLimits]:
    """The rate limits the call's `rate_limit_event` messages report; None when there are none.
    Every field is checked, and one that does not fit is dropped. Billing fails safe: an event
    strict parsing refused, whose information cannot be read or gives neither a known status nor
    `isUsingOverage`, or whose `isUsingOverage` is anything but false or absent, counts as billed;
    one that gives a status but no `isUsingOverage` is kept apart (`RateLimits.unstated`). An
    event's reset is the one it reports itself, never one an earlier event gave; it is also the
    reset of the window the event names, which a nested entry without one takes. A window's
    utilization carries over to a later report of it only when both name the same known reset,
    and a later report that gives neither its share nor its reset leaves both unknown; the
    event's own window counts as a report of it only when it gives a valid share or reset.
    The call succeeded (`RateLimits.succeeded`) only with `returncode` 0 and a last result whose
    `is_error` is exactly false. The stream is read one line at a time, and each message is let
    go once it is folded in."""
    status = None  # type: Optional[str]
    kind = None  # type: Optional[str]
    overage_status = None  # type: Optional[str]
    resets_at = None  # type: Optional[float]
    billed, refusals, unpaid, unstated = _Resets(), _Resets(), _Unpaid(), _Resets()
    # What the refusing events say about extra usage: whether one did, and the first word
    # other than "rejected" (`RateLimits.refusal_overage`).
    refused_any, other_said = False, False
    other_word = None  # type: Optional[str]
    windows = {}  # type: Dict[str, Window]
    envelope = None  # type: Optional[dict]
    seen = False
    for frame, message in _frames(stdout):
        if frame == "result":
            envelope = message
            continue
        if frame != "rate_limit_event":
            continue
        seen = True
        info = message.get("rate_limit_info") if message is not None else None
        if not isinstance(info, dict):
            billed.add(None)
            continue
        said_status = info.get("status") if info.get("status") in _LIMIT_STATUS else None
        own = _name(info.get("rateLimitType"))
        reset = _epoch(info.get("resetsAt"))
        said = _name(info.get("overageStatus"))
        named = info.get("unifiedWindows")
        pairs = list(named.items()) if isinstance(named, dict) else []
        # The event's own window, only for a valid value: an empty one would erase another.
        valued = reset is not None or _fraction(info.get("utilization")) is not None
        if own is not None and valued:
            pairs.append((own, {"utilization": info.get("utilization"), "resetsAt": info.get("resetsAt")}))
        for name, window in pairs:
            name = _name(name)
            if name is None or not isinstance(window, dict):
                continue
            entry = Window(name, _fraction(window.get("utilization")), _epoch(window.get("resetsAt")))
            if name == own:  # the event's own window, never another one's
                if reset is None:
                    reset = entry.resets_at
                elif entry.resets_at is None:
                    entry = entry._replace(resets_at=reset)
            old = windows.get(name)
            if old is not None:  # a field one report leaves out keeps another's value
                # A utilization belongs to its window: it carries only to a report that names
                # the same reset, never to one of the next window or one whose reset is unknown.
                # A report with neither may be of the next window too: it takes no reset
                # either, so a share kept for the old reset is never restored to it.
                same = entry.resets_at is not None and entry.resets_at == old.resets_at
                used = old.utilization if same and entry.utilization is None else entry.utilization
                resets = entry.resets_at
                if resets is None and used is not None:
                    resets = old.resets_at
                entry = Window(name, used, resets)
            if name in windows or len(windows) < MAX_WINDOWS:
                windows[name] = entry
        if said_status is None and "isUsingOverage" not in info:
            billed.add(None)
            continue
        overage_status = said or overage_status
        if said_status is not None:
            status, kind, resets_at = said_status, own, reset
        event = LimitEvent(said_status, own, reset,
                           "isUsingOverage" in info and info["isUsingOverage"] is not False, said)
        if event.billed:
            billed.add(reset)
        elif "isUsingOverage" not in info:
            unstated.add(reset)
        if event.status == "rejected":
            refusals.add(reset)
            refused_any = True
            if not event.billed:
                unpaid.add(event)
            if said != "rejected" and not other_said:
                other_said, other_word = True, said
    if not seen:
        return None
    answered = envelope is not None and envelope.get("is_error") is not True
    succeeded = returncode == 0 and _plain_answer(envelope)
    word = "rejected" if refused_any and not other_said else other_word
    return RateLimits(status, kind, resets_at, overage_status, billed.value(), refusals.value(),
                      answered, tuple(windows.values()), word, unpaid.value(), succeeded,
                      unstated.value())


def refused(limits: Optional[RateLimits]) -> bool:
    """True when an event refused the call under the plan and none said it was billed."""
    return limits is not None and bool(limits.refusals) and not limits.billed


def _refusals(limits: Optional[RateLimits]) -> List[LimitEvent]:
    """The events that refused the call under the plan: on a call that plainly succeeded
    (`RateLimits.succeeded`) only when none billed it (`refused`), else those that were not
    billed themselves, as far as the wait needs them (`RateLimits.unpaid`)."""
    if limits is None or (limits.succeeded and not refused(limits)):
        return []
    return list(limits.unpaid)


def _cli_text(stdout: str, stderr: str) -> str:
    """The CLI's own words: the message of a result whose `is_error` is true, and stderr; never
    a model's answer, nor a result whose flag is anything else."""
    envelope = _envelope(stdout) or {}
    message = str(envelope.get("result") or "") if envelope.get("is_error") is True else ""
    return "\n".join([message, stderr or ""])


def _limit_error(limits: Optional[RateLimits], text: str) -> UsageLimitError:
    """The usage limit error. It waits for the latest reset a refusing event (`_refusals`)
    reported that is still to come; the reset time the text gives counts too when an event gave
    none. A reset already past on a call still refused is unusable: it would only retry at
    once. With what every refusing event, billed or not, said about extra usage
    (`RateLimits.refusal_overage`); None when no event refused the call."""
    now = time.time()
    refusing = _refusals(limits)
    waits = [e.resets_at - now for e in refusing if e.resets_at is not None and e.resets_at > now]
    if len(waits) < len(refusing) or not refusing:
        worded = _retry_after(text, now)
        if worded is not None:
            waits.append(worded)
    retry_after = min(max(max(waits), MIN_RETRY_AFTER), MAX_RETRY_AFTER) if waits else None
    word = limits.refusal_overage if limits is not None else None
    return UsageLimitError("usage limit reached", retry_after, word)


def answering(stdout: str) -> bool:
    """True once the stream holds the start of the model's answer: an assistant turn or the
    result. Start-up messages and hook output alone are not."""
    return any(kind in ("assistant", "result") and message is not None
               for kind, message in _frames(stdout))


def classify_failure(returncode: int, stdout: str, stderr: str) -> RunnerError:
    """Map a failed run to an error; the one place that recognizes a usage limit. A refusing
    event (`_refusals`) limits any run. On a run that did not plainly succeed (a nonzero exit,
    or a last result whose `is_error` is not plainly false), so do an `api_error_status` of
    exactly the integer 429, whatever the flag says, and limit wording in the CLI's own words
    (`_cli_text`)."""
    envelope = _envelope(stdout)
    limits = rate_limits(stdout, returncode)
    failed = returncode != 0 or not _plain_answer(envelope)
    envelope = envelope or {}
    text = _cli_text(stdout, stderr)
    status = envelope.get("api_error_status")
    code = status if isinstance(status, int) and not isinstance(status, bool) else None
    limited = failed and code == 429
    if not limited:
        limited = bool(_refusals(limits)) or (failed and any(
            re.search(p, text, re.IGNORECASE) for p in USAGE_LIMIT_PATTERNS))
    server_side = code is not None and 500 <= code <= 599
    if limited:
        error: RunnerError = _limit_error(limits, text)
    elif server_side or any(re.search(p, text, re.IGNORECASE) for p in TRANSIENT_PATTERNS):
        error = TransientError("model call failed before an answer")
    else:
        detail = str(envelope.get("subtype") or envelope.get("result") or stderr or "").strip()
        error = RunnerError("model run failed (exit %s) %s" % (returncode, detail[:200]))
    error.code = failure_code(envelope.get("subtype"))
    error.exit = returncode if isinstance(returncode, int) else None
    error.status = (status if isinstance(status, int) and not isinstance(status, bool)
                    and 100 <= status <= 599 else None)
    return error


def parse_output(stdout: str) -> dict:
    """The answer from a print-mode envelope: structured_output, else JSON in result."""
    envelope = _envelope(stdout)
    if envelope is None:
        raise MalformedOutput("output is not a JSON envelope")
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        try:
            cap_numbers(structured)
        except SchemaError:
            raise MalformedOutput("answer holds an over-long number")
        return structured
    result = envelope.get("result")
    if isinstance(result, str):
        try:
            value = parse_json_answer(result)
        except SchemaError:
            raise MalformedOutput("answer text is not valid JSON")
        if isinstance(value, dict):
            return value
    raise MalformedOutput("envelope has no structured answer")


def _kill_tree(proc: "subprocess.Popen") -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _drain(pipe: IO[bytes], limit: int, sink: List[bytes], done: "queue.Queue[bool]") -> None:
    """Read `pipe` into `sink` until end of file (puts True) or past `limit` bytes (False).
    Past the limit it keeps the line under way through its line feed, within `_CHUNK` more
    bytes, so a billing event that crosses the limit stays whole (`rate_limits`)."""
    total = 0  # bytes kept
    within = True
    end = limit + _CHUNK  # past the limit, no byte beyond this one is kept
    try:
        while True:
            chunk = os.read(pipe.fileno(), _CHUNK if within else min(_CHUNK, end - total))
            if not chunk:
                break
            if within and total + len(chunk) <= limit:
                sink.append(chunk)
                total += len(chunk)
                continue
            within = False
            cut = chunk.find(b"\n", max(limit - total, 0))
            keep = chunk[:min(len(chunk) if cut < 0 else cut + 1, end - total)]
            sink.append(keep)
            total += len(keep)
            if cut >= 0 or total >= end:
                break
    except (OSError, ValueError):
        pass
    done.put(within)


def _feed(pipe: IO[bytes], data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.close()
    except (OSError, ValueError):
        pass


def _close_pipes(proc: "subprocess.Popen") -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass


def _stop(proc: "subprocess.Popen", threads: List[threading.Thread]) -> None:
    """Kill the child's process tree and let go of its pipes."""
    _kill_tree(proc)
    for thread in threads:
        thread.join(2)  # a survivor outside the process group may still hold the pipes
    _close_pipes(proc)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _timeout(seconds: float, printed: bool) -> RunnerTimeout:
    message = "model run exceeded %s seconds" % seconds
    return RunnerTimeout(message) if printed else NoOutputTimeout(message)


class CliRunner(ModelRunner):
    """Runs the `claude` executable in print mode with the prompt on stdin.

    Standard output and standard error are read while the child runs, up to `max_stdout` and
    `max_stderr` bytes; past either the child is killed and the run is `MalformedOutput`. A
    clean exit with no plain success (`_plain_answer`) is a usage limit when its output shows
    one (`classify_failure`), even when it holds an answer; else its answer, or
    `MalformedOutput` when it holds none.
    """

    def __init__(self, env: Mapping[str, str], cwd: Path,
                 command: Optional[Sequence[str]] = None,
                 max_stdout: int = MAX_STDOUT_BYTES, max_stderr: int = MAX_STDERR_BYTES) -> None:
        # CLAUDE_CODE_EFFORT_LEVEL would override --effort.
        self.env = {k: v for k, v in env.items() if k != "CLAUDE_CODE_EFFORT_LEVEL"}
        self.cwd = Path(cwd)
        if command is None:
            found = shutil.which("claude", path=self.env.get("PATH", ""))
            command = [found] if found else None
        self.command = list(command) if command else None
        self.max_stdout = max_stdout
        self.max_stderr = max_stderr
        self.limits = None  # type: Optional[RateLimits]  # what the last call reported
        # The last call's CLI exited 0 and its stream's last result plainly says it is no error
        # (`_plain_answer`), whether or not the answer then passes local checks (`parse_output`).
        # A result without that flag may still give its answer, but is never answered.
        self.answered = False

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        # Cleared first: a call refused before its spawn must not leave the last call's report
        # for a guard to observe again (`worker.guard._GuardedRunner`).
        self.answered = False
        self.limits = None
        if prompt.lstrip().startswith("/"):
            raise ValueError("a prompt that starts with '/' would run a command")
        if not self.command:
            raise RunnerError("the claude executable was not found on PATH")
        # Encoded before the spawn: a lone surrogate (a JSON escape cut in half) is sent as
        # `?` rather than failing after the child started.
        data = prompt.encode("utf-8", "replace")
        argv = print_mode_argv(self.command, model, effort, schema)
        kwargs = {}  # type: Dict[str, Any]
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=self.env, cwd=str(self.cwd), **kwargs)
        except OSError as exc:
            raise RunnerError("could not start the claude executable: %s" % exc)
        out = []  # type: List[bytes]
        err = []  # type: List[bytes]
        threads = []  # type: List[threading.Thread]
        finished = False
        stopped = None  # type: Optional[RunnerError]
        try:  # every way out but a finished run stops the child and lets go of its pipes
            assert proc.stdin is not None and proc.stdout is not None
            assert proc.stderr is not None
            deadline = time.monotonic() + timeout
            done = queue.Queue()  # type: queue.Queue[bool]
            for target, args in (
                    (_drain, (proc.stdout, self.max_stdout, out, done)),
                    (_drain, (proc.stderr, self.max_stderr, err, done)),
                    (_feed, (proc.stdin, data))):
                thread = threading.Thread(target=target, args=args, daemon=True)
                thread.start()
                threads.append(thread)
            for _ in range(2):  # one result per reader
                try:
                    within = done.get(timeout=max(deadline - time.monotonic(), 0))
                except queue.Empty:
                    raise _timeout(timeout, answering(b"".join(out).decode("utf-8", "replace")))
                if not within:
                    raise MalformedOutput("model run output exceeded its limit")
            try:
                proc.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                raise _timeout(timeout, answering(b"".join(out).decode("utf-8", "replace")))
            finished = True
        except (RunnerTimeout, MalformedOutput) as exc:
            stopped = exc
        finally:
            if finished:
                _close_pipes(proc)
            else:
                _stop(proc, threads)
            # Read on every way out: a call billed before a timeout or an overflow was billed.
            stdout = b"".join(out).decode("utf-8", "replace")
            self.limits = rate_limits(stdout, proc.returncode)
            envelope = _envelope(stdout)
            self.answered = proc.returncode == 0 and _plain_answer(envelope)
        stderr = b"".join(err).decode("utf-8", "replace")
        if stopped is not None:
            # A call an event or the CLI's own error reports as refused before it timed out or
            # overflowed waits for the limit, not a retry (`classify_failure`).
            code = proc.returncode if proc.returncode is not None else -1
            limited = classify_failure(code, stdout, stderr)
            if isinstance(limited, UsageLimitError):
                raise limited
            raise stopped
        # A result that may hold an answer (`_maybe_answer`) decides whether the call failed;
        # with no result at all, a clean exit is malformed output unless an event refused it.
        if not (proc.returncode == 0 and _maybe_answer(envelope)) and (
                proc.returncode != 0 or envelope is not None or _refusals(self.limits)):
            raise classify_failure(proc.returncode, stdout, stderr)
        if self.answered:
            return parse_output(stdout)  # whether or not the answer passes its checks
        # A clean exit that did not plainly succeed waits for a limit its output shows
        # (`classify_failure`) before any answer it holds is taken.
        limited = classify_failure(proc.returncode, stdout, stderr)
        if isinstance(limited, UsageLimitError):
            raise limited
        return parse_output(stdout)


def _write_private(path: Path, text: str) -> None:
    """Write `path` atomically, readable and writable by its owner only."""
    tmp = path.with_name(".%s.%s.tmp" % (path.name, os.urandom(8).hex()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


class FileRunner(ModelRunner):
    """Exchanges prompts and answers through files, for a person or tool to answer.

    For synthetic diagnostics and benchmarks only, never for real transcripts: prompts stay in
    `in/` until the caller deletes the folder. Folders are created 0700 and files 0600, each
    written atomically.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        digest = hashlib.sha256()
        for part in (model, effort, prompt, json.dumps(wire(schema), sort_keys=True)):
            digest.update(part.encode("utf-8"))
            digest.update(b"\0")
        key = digest.hexdigest()[:16]
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in ("in", "out"):
            (self.folder / sub).mkdir(mode=0o700, exist_ok=True)
        _write_private(self.folder / "in" / (key + ".md"), prompt)
        _write_private(self.folder / "in" / (key + ".json"), json.dumps(
            {"model": model, "effort": effort, "schema": wire(schema)}))
        answer = self.folder / "out" / (key + ".json")
        if not answer.exists():
            raise PendingAnswer("no answer yet for " + key)
        try:
            value = strict_loads(answer.read_text(encoding="utf-8"))
        except (SchemaError, UnicodeDecodeError):
            raise MalformedOutput("answer file is not valid JSON: " + key)
        if not isinstance(value, dict):
            raise MalformedOutput("answer file is not a JSON object: " + key)
        return value
