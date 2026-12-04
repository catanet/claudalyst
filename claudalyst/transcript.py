"""Transcript parser: which text a person typed and which is a machine's.

A transcript is a JSON-lines file. `parse` reads complete lines in a byte
range and returns flat events. Only these events carry the user's words:
user events whose source is in HUMAN_SOURCES. Everything else a transcript
holds (tool results, task notifications, SDK prompts, skill bodies, reminders,
compaction summaries, local command output) never becomes a user event.
"""

import bisect
import hashlib
import json
import ntpath
import os
import posixpath
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import (BinaryIO, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple,
                    Union)

HUMAN_SOURCES = ("typed", "queued", "suggestion", "answer", "denial")

# Slash commands that load no skill.
BUILTIN_COMMANDS: FrozenSet[str] = frozenset({
    "usage", "copy", "model", "clear", "remote-control", "color", "effort", "name", "mcp",
    "reload-plugins", "compact", "plugins", "plugin", "agents", "login", "logout", "goal",
    "reload-skills", "resume", "config", "context", "cost", "exit", "help", "memory", "status",
    "fast", "rename", "rewind", "export", "tasks", "permissions", "hooks", "ide", "init",
    "doctor", "skills", "workflows", "loop", "bg", "fork", "theme", "statusline",
    "terminal-setup", "vim", "add-dir", "bashes", "todos", "release-notes", "feedback", "bug",
    "upgrade", "insights", "voice", "sandbox", "output-style", "privacy-settings", "stats",
    "btw", "schedule",
})

# Joins the typed fragments that a paste separated. It survives `condense.quote_form`, so a
# quote can never span a removed paste.
PASTE_GAP = "\x00"
# A record line longer than this many bytes is skipped whole.
MAX_RECORD_BYTES = 16 << 20
# The most bytes a scan for a line end reads (`complete_size` back from the end, and the
# hook's forward scan through a record a resume cut), but for a shrink check of a transcript
# cut back below the offset it compares (`complete_size`'s `below`). Records are seldom past a
# few hundred KiB, and the cap matters only while the last one is still being written, so it is
# set well above them while keeping a hook's read to a few milliseconds.
TAIL_SCAN_BYTES = 4 << 20
_SCAN_STEP = 65536  # the bytes read per step of such a scan
# Seconds a transcript must go unmodified before `complete_size` measures it without the cap.
# A writer finishes a record moments after it begins it, so a last record still unfinished
# after five minutes without a write was left by a writer that stopped mid-record, and waiting
# for its end would wait forever. The uncapped scan is never wrong, only longer: a record counts
# once its line ends, so an unfinished one stays out whether its writer is gone or not. Five
# minutes is shorter than the worker's first backoff step (`worker.BACKOFF_S`), so a job that
# waited for such a record runs at its next try.
TAIL_IDLE_S = 300.0
# Of a transcript read to learn which folder it runs in (`latest_cwd`, `first_cwd`): at most
# this many bytes and records, and a longer line is skipped.
HEAD_BYTES = 128 * 1024
HEAD_RECORDS = 40
LINE_MAX = 64 * 1024
_SKIP_STEP = 1 << 20
_PASTE_OPEN = '<pasted_content id="'
_PASTE_TAG = re.compile(r'</?pasted_content id="')
_PASTE_OPENER = re.compile(r'<pasted_content id="([^"]*)">\n?')
_CMD_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_BASH_IN = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
_DENIAL_SAID = "the user said:"
_MACHINE_PREFIXES = ("<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
                     "<bash-stdout>", "<bash-stderr>", "<task-notification>", "<system-reminder>")
# A prompt that starts this way is machine output, a command or an interrupt, never typed words.
_NOT_TYPED_HEADS = _MACHINE_PREFIXES + ("<command-name>", "<command-message>", "<bash-input>",
                                        "[Request interrupted")
# The only record ids kept: a transcript's own identifiers, never free text.
_RECORD_ID = re.compile(r"[0-9A-Za-z-]{1,64}\Z")
_PROMPT_SOURCES = {"typed": "typed", "queued": "queued", "suggestion_accepted": "suggestion", None: "typed"}
_MALFORMED = "malformed_records"
# What a record that does not have the expected shape may raise while it is read.
_SHAPE_ERRORS = (TypeError, ValueError, AttributeError, KeyError, IndexError, RecursionError)
_EDIT_TOOLS = ("Edit", "Write", "NotebookEdit", "MultiEdit")
_AGENT_TOOLS = ("Agent", "Workflow", "Task")
_LOOKBACK = 1 << 20
_PAIR_WINDOW = 2
# A separator between the parts of an answer: a comma, a semicolon, a line
# break or a removed paste, with the whitespace and further separators around it.
_ANSWER_SEP = re.compile(r"\s*[,;\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\x00][\s,;\x00]*")


@dataclass
class Answer:
    """One answered question: the question, the answer as recorded, and the
    option labels offered for it (None when they cannot be read)."""
    question: str
    value: Union[str, List[str]]
    labels: Optional[List[str]]


@dataclass
class Event:
    """One event of a transcript. `ts` is the time its record carries; `stamps` holds every
    other time that bears on it, as recorded (None when not text, or not known in this range):
    the time nested in its record, and the times of the record that paired with it
    (`_State.human_prompt`, `_State.withhold_waiting`)."""
    kind: str
    ts: Optional[str]
    src: Optional[str] = None
    text: str = ""
    typed: str = ""
    pastes: List[str] = field(default_factory=list)
    name: str = ""
    how: str = ""
    tool: str = ""
    denial: Optional[str] = None
    path: str = ""
    record_id: Optional[str] = None
    questions: List[str] = field(default_factory=list)
    picked: List[str] = field(default_factory=list)
    answers: List[Answer] = field(default_factory=list)
    stamps: List[Optional[str]] = field(default_factory=list)
    # The working folder its record names (an absolute path), None when it names none: where
    # Claude was when it happened, which can change during a session (`target.route`).
    cwd: Optional[str] = field(default=None, compare=False)


@dataclass
class SessionMeta:
    cwd: Optional[str] = None
    versions: Set[str] = field(default_factory=set)
    entrypoints: Set[str] = field(default_factory=set)
    sidechain_records: int = 0


@dataclass
class Parsed:
    events: List[Event]
    end_offset: int
    last_record_id: Optional[str]
    meta: SessionMeta
    classes: Dict[str, int] = field(default_factory=dict)


def split_pastes(text: str) -> Tuple[str, str, List[str]]:
    """Return (text with each paste shown as a marker, typed text, pasted bodies).

    A paste runs from its opening tag to the last closing tag with the same id.
    The split is trusted only while it is unambiguous: from the first paste tag
    that is not the opening or closing tag of such a paste, and from the
    opening tag of a paste whose body holds a paste tag, the rest of the text
    is one paste and none of it is typed. So no text a paste carries, closing
    tags and forged ids included, can become typed text.

    The typed fragments on either side of a paste are joined by PASTE_GAP.
    """
    shown: List[str] = []
    typed: List[str] = []
    pastes: List[str] = []
    pos = 0
    cut = -1  # where the ambiguous rest starts, if anywhere
    while True:
        tag = _PASTE_TAG.search(text, pos)
        head = text[pos:tag.start() if tag else len(text)]
        shown.append(head)
        typed.append(head)
        if tag is None:
            break
        opener = _PASTE_OPENER.match(text, tag.start())
        close = '</pasted_content id="%s">' % opener.group(1) if opener else ""
        end = text.rfind(close, opener.end()) if opener else -1
        if not opener or end < 0 or _PASTE_TAG.search(text, opener.end(), end):
            cut = tag.start()
            break
        body = text[opener.end():end]
        if body.endswith("\n"):
            body = body[:-1]
        pastes.append(body)
        shown.append("[pasted: %s]" % body)
        pos = end + len(close)
        if text.startswith("\n", pos):
            pos += 1
    if cut >= 0:
        pastes.append(text[cut:])
        shown.append("[pasted: %s]" % text[cut:])
    parts = [t.strip() for t in typed]
    return "".join(shown).strip(), PASTE_GAP.join(t for t in parts if t), pastes


def valid_record_id(value: object) -> Optional[str]:
    """The value when it is a record identifier (letters, digits and hyphens, at most 64), else None."""
    return value if isinstance(value, str) and _RECORD_ID.match(value) else None


def _dict(value: object) -> dict:
    """The value when it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text"
                         and isinstance(b.get("text"), str))
    return ""


def _human_text(content) -> Tuple[str, bool]:
    """(the text of the content without any block that starts like machine output, whether a
    task notification block was left out). Each text block is judged on its own."""
    if not isinstance(content, list):
        return _text_of(content), False
    kept: List[str] = []
    notified = False
    for b in content:
        if not (isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)):
            continue
        head = split_pastes(b["text"])[1].lstrip()
        if head.startswith(_MACHINE_PREFIXES):
            notified = notified or head.startswith("<task-notification>")
        else:
            kept.append(b["text"])
    return "\n".join(kept), notified


class UnfinishedRecord(OSError):
    """A transcript's last record runs unfinished at or past `TAIL_SCAN_BYTES` (its last
    `TAIL_SCAN_BYTES` bytes hold no line end) while it is still being written, so its complete
    size cannot be measured now, and it is not below the offset the caller compares it with
    (`complete_size`'s `below`). It is an `OSError`, so every caller treats the transcript as
    unreadable for now and measures it again once the record ends or the file sits idle
    (`TAIL_IDLE_S`)."""

    def __init__(self) -> None:
        super().__init__("the last record runs unfinished at or past the scan cap")


def _last_line_end(f: BinaryIO, top: int, floor: int) -> Optional[int]:
    """The offset just past the last newline among the bytes from `floor` to `top`, read
    backward in `_SCAN_STEP` steps, or None when they hold none."""
    pos = top
    while pos > floor:
        step = min(_SCAN_STEP, pos - floor)
        pos -= step
        f.seek(pos)
        idx = f.read(step).rfind(b"\n")
        if idx >= 0:
            return pos + idx + 1
    return None


def _holds_line_end(f: BinaryIO, pos: int, top: int) -> bool:
    """Whether the bytes from `pos` to `top` hold a newline, read forward: the byte at `pos`
    alone first, then in `_SCAN_STEP` steps."""
    step = 1
    f.seek(pos)
    while pos < top:
        chunk = f.read(min(step, top - pos))
        if not chunk:
            return False
        if b"\n" in chunk:
            return True
        pos += len(chunk)
        step = _SCAN_STEP
    return False


def complete_size(path: Path, clock: Optional[Callable[[], float]] = None,
                  capped: bool = True, below: Optional[int] = None) -> int:
    """Bytes up to and including the last newline; 0 when there is none.

    The backward scan reads at most the last `TAIL_SCAN_BYTES` of the file, whatever its
    size. When they hold no newline and the file is longer, the unfinished last record may
    begin anywhere before them. While the file was modified within `TAIL_IDLE_S` before
    `clock` (the wall clock by default), `UnfinishedRecord` is raised, so the transcript counts
    as unreadable until that record ends; once it has sat idle that long, its writer stopped
    mid-record and the scan goes on back without the cap. A modification time ahead of `clock`
    (a clock stepped back, or a file system keeping its own) says nothing about a recent
    write and never stops the scan, or it could wait until that time comes. With `capped`
    false, for a caller with no time budget (a pause), the scan always goes back to the last
    newline.

    `below` is an offset a shrink check compares the result with (a line end of the
    transcript as measured before). A complete size below it is measured all the same, past
    the cap: when no newline lies from the byte before `below` to where the capped scan began
    either, the unfinished record began before `below`, so the transcript was replaced by a
    shorter file or cut back, and the scan goes on back without the cap. The caller sees the
    shrink now, before that record can end past `below` and hide it. For a transcript that
    only grew since `below` was measured, the byte before it is a line end, so this check
    reads that one byte.
    """
    with open(str(path), "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        floor = max(0, size - TAIL_SCAN_BYTES) if capped else 0
        end = _last_line_end(f, size, floor)
        if end is None and floor > 0:
            # The file's time before the clock: a write between the two reads never makes
            # `idle` negative, which would read as a time ahead of the clock.
            mtime = os.fstat(f.fileno()).st_mtime
            idle = (clock or time.time)() - mtime
            if 0 <= idle < TAIL_IDLE_S:
                if below is None or below <= 0 or _holds_line_end(f, below - 1, floor):
                    raise UnfinishedRecord()
                floor = min(floor, below - 1)  # no newline from there on
            end = _last_line_end(f, floor, 0)
    return end or 0


def latest_cwd(path: Path, session_id: str) -> Optional[str]:
    """The absolute folder the newest complete records of a transcript name, or None, read
    from at most its last `HEAD_BYTES` and `HEAD_RECORDS` records: the newest record with a
    folder decides, and one that names another session, or a folder that is not absolute,
    gives None."""
    try:
        with open(str(path), "rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            window = max(0, size - HEAD_BYTES)
            # From the byte before a window that starts past the file's first byte: the first
            # piece is then the rest of a line the window cuts, or nothing when the window
            # starts at a line.
            start = max(0, window - 1)
            handle.seek(start)
            lines = handle.read(size - start).split(b"\n")[:-1]  # the last one is unfinished
    except OSError:
        return None
    for line in reversed(lines[1 if window else 0:][-HEAD_RECORDS:]):
        try:
            record = json.loads(line.decode("utf-8")) if len(line) < LINE_MAX else None
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        cwd = record.get("cwd")
        if isinstance(cwd, str) and cwd:
            if "\x00" in cwd or not os.path.isabs(cwd):
                return None
            return cwd if record.get("sessionId") in (None, session_id) else None
    return None


def first_cwd(path: Path, session_id: str) -> Optional[str]:
    """The absolute folder the first records of a transcript name, or None.

    Reads a capped head line by line; a line longer than `LINE_MAX` is skipped, not the
    transcript. The first record with a folder decides: a relative or malformed one is None.
    """
    seen = 0
    records = 0
    try:
        with open(str(path), "rb") as handle:
            while seen < HEAD_BYTES and records < HEAD_RECORDS:
                limit = min(LINE_MAX, HEAD_BYTES - seen)
                line = handle.readline(limit)
                seen += len(line)
                if not line:
                    break
                if not line.endswith(b"\n"):
                    if len(line) < limit:
                        break  # the last line of the file, not yet complete
                    while seen < HEAD_BYTES:  # an oversized line: skip the rest of it
                        rest = handle.readline(min(LINE_MAX, HEAD_BYTES - seen))
                        seen += len(rest)
                        if not rest or rest.endswith(b"\n"):
                            break
                    continue
                records += 1
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                cwd = record.get("cwd") if isinstance(record, dict) else None
                if isinstance(cwd, str) and cwd:
                    if "\x00" in cwd or not os.path.isabs(cwd):
                        return None
                    return cwd if record.get("sessionId") in (None, session_id) else None
    except OSError:
        return None
    return None


def session_cwd(path: Path, session_id: str) -> Optional[str]:
    """The folder a session runs in, as exclusion judges it: the one its newest records name
    (`latest_cwd`), or, when they give none (each of them longer than `LINE_MAX`, say), the one
    its first records name (`first_cwd`). None when neither gives a folder."""
    return latest_cwd(path, session_id) or first_cwd(path, session_id)


def _option_labels(opts) -> Optional[List[str]]:
    """The labels of one question's options, or None when there are none or any has no readable label."""
    if not isinstance(opts, list) or not opts:
        return None
    labels: List[str] = []
    for o in opts:
        label = o.get("label") if isinstance(o, dict) else None
        if not isinstance(label, str) or _PASTE_OPEN in label:
            return None
        labels.append(label)
    return labels


def _question_options(inp) -> Dict[str, Optional[List[str]]]:
    """Normalized question text -> option labels of an AskUserQuestion input.

    The labels are the union over every declaration of the question; when any
    declaration's options cannot be read, the question maps to None.
    """
    found: Dict[str, Optional[List[str]]] = {}
    qs = inp.get("questions") if isinstance(inp, dict) else None
    for q in qs if isinstance(qs, list) else []:
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            continue
        key = _norm(q["question"])
        labels = _option_labels(q.get("options"))
        if labels is None or (key in found and found[key] is None):
            found[key] = None
            continue
        have = found.get(key) or []
        have.extend(x for x in labels if x not in have)
        found[key] = have
    return found


def _norm(text: str) -> str:
    """The form in which labels, answers and question keys are compared.

    Format characters removed, NFKC, every separator run one comma, every
    whitespace run one space, casefolded, separators stripped from both ends.
    """
    text = unicodedata.normalize("NFKC", "".join(c for c in text if unicodedata.category(c) != "Cf"))
    return " ".join(_ANSWER_SEP.sub(",", text).split()).strip(" ,").casefold()


def answer_text(value: Union[str, List[str]]) -> str:
    """An answer as one string, pastes removed, for display."""
    return split_pastes(", ".join(value) if isinstance(value, list) else value)[1].replace(PASTE_GAP, "\n")


def _remove_labels(text: str, known: Dict[str, str]) -> Tuple[str, List[str]]:
    """Remove every label that fills the parts between separators, longest first.

    A label is removed only where it is delimited on both sides by the start
    or end of the text or by a separator, so a label word inside a sentence
    stays. The parts are compared in their normalized form, joined by commas
    as `_norm` joins them. Returns the rest with leftover separators
    collapsed, and the picks in the order they occur.
    """
    spans: List[Tuple[int, int]] = []
    pos = 0
    for m in _ANSWER_SEP.finditer(text):
        spans.append((pos, m.start()))
        pos = m.end()
    spans.append((pos, len(text)))
    norms = [_norm(text[a:b]) for a, b in spans]
    live = [k for k, n in enumerate(norms) if n]  # parts that are not empty once normalized
    words = [norms[k] for k in live]
    taken = [False] * len(live)
    ends = [0]  # ends[p]: length of the parts before live part p, each with its comma
    for w in words:
        ends.append(ends[-1] + len(w) + 1)
    picks: List[Tuple[int, str]] = []
    for key in sorted(known, key=len, reverse=True):
        for p in range(len(live)):
            if taken[p] or not key.startswith(words[p]):
                continue
            q = bisect.bisect_left(ends, ends[p] + len(key) + 1)
            if q >= len(ends) or ends[q] != ends[p] + len(key) + 1 or True in taken[p:q]:
                continue
            if ",".join(words[p:q]) == key:
                taken[p:q] = [True] * (q - p)
                picks.append((live[p], known[key]))
    kept = [k for p, k in enumerate(live) if not taken[p]]
    out: List[str] = []
    for n, k in enumerate(kept):
        if n:
            out.append(text[spans[kept[n - 1]][1]:spans[kept[n - 1] + 1][0]])
        out.append(text[spans[k][0]:spans[k][1]])
    return "".join(out).strip(), [label for _k, label in sorted(picks)]


def _same(text: str) -> str:
    return text


def split_answer(value: Union[str, List[str]], labels: Optional[List[str]],
                 clean: Callable[[str], str] = _same) -> Tuple[str, List[str]]:
    """(free text the person wrote, option labels picked) for one answer.

    `clean` is applied to the whole answer (pastes removed) and to each label
    before any matching, so a scrubber sees each as written. Without readable
    options nothing is free text or a pick, since the words may be the model's.
    """
    if labels is None:
        return "", []
    known: Dict[str, str] = {}
    for label in labels:
        shown = clean(label)
        key = _norm(shown)
        if key and key not in known:
            known[key] = shown
    items = value if isinstance(value, list) else [value]
    free: List[str] = []
    picked: List[str] = []
    for item in items:
        text, picks = _remove_labels(clean(split_pastes(str(item))[1]), known)
        picked.extend(picks)
        if text:
            free.append(text)
    return "\n".join(free), picked


def _decode(raw: bytes) -> Optional[dict]:
    """The JSON object a record line holds, or None for a line that is too long, is not JSON, nests
    too deeply or is not an object."""
    if len(raw) > MAX_RECORD_BYTES + 1:
        return None
    try:
        d = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return d if isinstance(d, dict) else None


class _State:
    def __init__(self, tool_names: Dict[str, str], asks: Optional[Dict[str, dict]] = None):
        self.asks: Dict[str, dict] = asks if asks is not None else {}
        self.events: List[Event] = []
        self.meta = SessionMeta()
        self.last_id: Optional[str] = None
        self.tool_names = tool_names
        self.seq = 0
        # Unpaired prompts per channel and text, oldest first: (sequence number, the event added for it).
        self.pending: Dict[Tuple[str, bytes], List[Tuple[int, Optional[Event]]]] = {}
        self.classes: Counter = Counter()
        self.cwd: Optional[str] = None  # the working folder of the record being read

    def restart_output(self) -> None:
        """Forget the events, counts and metadata so far; keep the tool calls and the pairing state."""
        self.events = []
        self.meta = SessionMeta()
        self.last_id = None
        self.classes = Counter()

    def add(self, kind: str, ts, rid, **kw) -> None:
        kw.setdefault("cwd", self.cwd)
        self.events.append(Event(kind=kind, ts=ts, record_id=rid, **kw))

    def human_prompt(self, channel: str, text: str, ts, rid, src: str,
                     stamps: Sequence[Optional[str]] = ()) -> None:
        """Add a human prompt unless the other channel already carried it.

        A queued attachment pairs only with a record whose prompt source is queued or an
        accepted suggestion; a typed record with the same text is a new turn. The two pair when
        their whole text is the same once whitespace runs are collapsed, within _PAIR_WINDOW
        typed turns. Repeated identical prompts pair one to one, oldest first. An attachment that
        turns out to be an accepted suggestion becomes a suggestion event. Queued prompts and
        their records never age each other out of the window. `stamps` are the other times that
        bear on this prompt (`Event.stamps`); a pair's event keeps the times of both records.
        """
        pairable = src in ("queued", "suggestion")  # an attachment is always queued
        if not pairable:
            self.seq += 1
            for k in list(self.pending):
                kept = [e for e in self.pending[k] if self.seq - e[0] <= _PAIR_WINDOW]
                if kept:
                    self.pending[k] = kept
                else:
                    del self.pending[k]
        key = hashlib.sha256(" ".join(text.split()).encode("utf-8", "surrogatepass")).digest()
        if pairable:
            other = "record" if channel == "attachment" else "attachment"
            waiting = self.pending.get((other, key))
            if waiting:
                _, earlier = waiting.pop(0)
                if not waiting:
                    del self.pending[(other, key)]
                if earlier is not None:
                    earlier.stamps.extend([ts, *stamps])
                if src == "suggestion" and earlier is not None and earlier.src == "queued":
                    self._demote(earlier)
                return
        shown, typed, pastes = split_pastes(text)
        if src == "suggestion":
            shown, typed = typed, ""  # the words are the model's; the person only accepted them
        # A queued prompt is counted once, through whichever channel carries it first.
        self.classes[{"queued": "queued_only", "suggestion": "suggestions"}.get(src, "typed")] += 1
        if pastes:
            self.classes["pastes"] += 1
        self.add("user", ts, rid, src=src, text=shown, typed=typed, pastes=pastes,
                 stamps=list(stamps))
        if pairable:
            self.pending.setdefault((channel, key), []).append((self.seq, self.events[-1]))

    def withhold_waiting(self) -> None:
        """Hold back what this range cannot know of each prompt of it that still waits for its pair.

        A queued attachment's record may be an accepted suggestion that arrives in a later range,
        so its words are not known to be typed: the event keeps its text and is not quotable. A
        record's attachment may hold the time the prompt was typed, which a later range would add
        only to an event already reported: the record's event gets a time that cannot be read
        (None in `Event.stamps`), so the pause gate withholds it while any pause is on record.
        """
        mine = {id(e) for e in self.events}
        for (channel, _key), entries in self.pending.items():
            for _seq, event in entries:
                if event is None or id(event) not in mine:
                    continue
                if channel == "record":
                    event.stamps.append(None)
                elif event.src == "queued":
                    event.typed = ""

    def _demote(self, event: Event) -> None:
        """Turn a queued prompt that proved to be an accepted suggestion into a suggestion."""
        if event.src != "queued" or not any(e is event for e in self.events):
            return  # an event of an earlier range was already reported as it was
        event.src, event.text, event.typed = "suggestion", event.typed or event.text, ""
        self.classes["queued_only"] -= 1
        self.classes["suggestions"] += 1


def _answer_value(a: object) -> Optional[Union[str, List[str]]]:
    """An answer as recorded when it is a string or a list of strings, else None."""
    if isinstance(a, str):
        return a
    if isinstance(a, list) and all(isinstance(x, str) for x in a):
        return list(a)
    return None


def _sdk_entry(d: dict) -> bool:
    entry = d.get("entrypoint")
    return isinstance(entry, str) and entry.startswith("sdk")


def _eligible(d: dict) -> bool:
    """Whether a record may carry the person's words: no origin or a human one, not a meta
    record, and neither an SDK prompt source nor an SDK entry point."""
    origin = d.get("origin")
    return (("origin" not in d or (isinstance(origin, dict) and origin.get("kind") == "human"))
            and not d.get("isMeta") and d.get("promptSource") != "sdk" and not _sdk_entry(d))


def _denial_reason(content) -> Optional[str]:
    """The words after the denial marker in a rejected tool's result, or None.

    Only a string, or a list made of text blocks alone, is read. In a list the reason is what
    follows the marker in the first block that holds it; blocks that start like machine output are
    passed over, later blocks are ignored, and a reason that itself starts like machine output is
    dropped. A list with any other kind of block is not read at all.
    """
    if isinstance(content, str):
        blocks = [content]
    elif isinstance(content, list):
        blocks = []
        for b in content:
            if not (isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)):
                return None
            blocks.append(b["text"])
    else:
        return None
    for text in blocks:
        if split_pastes(text)[1].lstrip().startswith(_MACHINE_PREFIXES) or _DENIAL_SAID not in text:
            continue
        reason = text.split(_DENIAL_SAID, 1)[1]
        return None if split_pastes(reason)[1].lstrip().startswith(_NOT_TYPED_HEADS) else reason
    return None


def _tool_results(st: _State, d: dict, content: list, ts, rid) -> None:
    """Events for a record's tool results.

    The record-level answer (`toolUseResult`) and denial kind (`toolDenialKind`)
    are read only when the record holds exactly one tool result and comes from
    the person (`_eligible`); otherwise its results are plain results.
    """
    blocks = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
    single = len(blocks) == 1
    person = single and _eligible(d)
    for b in blocks:
        name = st.tool_names.get(str(b.get("tool_use_id")), "")
        res = d.get("toolUseResult")
        if person and name == "AskUserQuestion" and isinstance(res, dict) \
                and isinstance(res.get("answers"), dict) and res["answers"]:
            shown_pairs, typed_parts, pastes, picks, answers = [], [], [], [], []
            options = st.asks.get(str(b.get("tool_use_id")), {})
            for q, a in res["answers"].items():
                value = _answer_value(a)
                if value is None:  # not text: shown as unreadable, nothing typed or picked
                    shown_pairs.append("%s -> (answer not readable)" % q)
                    answers.append(Answer(str(q), "", None))
                    continue
                shown, _plain, found = split_pastes(", ".join(value) if isinstance(value, list) else value)
                labels = options.get(_norm(str(q)))
                typed, chosen = split_answer(value, labels)
                picks.extend(chosen)
                shown_pairs.append("%s -> %s" % (q, shown))
                answers.append(Answer(str(q), value, labels))
                if typed:
                    typed_parts.append(typed)
                pastes.extend(found)
            st.classes["answers"] += 1
            st.add("user", ts, rid, src="answer", text="; ".join(shown_pairs),
                   typed="\n".join(typed_parts), pastes=pastes,
                   questions=[x.question for x in answers], picked=picks, answers=answers)
            continue
        if not b.get("is_error"):
            st.classes["tool_results_ok"] += 1
            continue
        text = _text_of(b.get("content")) if not isinstance(b.get("content"), str) else b["content"]
        kind = d.get("toolDenialKind") if single else None
        reason = _denial_reason(b.get("content")) if person and kind == "user-rejected" else None
        if reason is not None:
            st.classes["denials_with_reason"] += 1
            shown, typed, pastes = split_pastes(reason)
            st.add("user", ts, rid, src="denial", text=shown, typed=typed, pastes=pastes, denial=kind)
        elif kind == "interrupted":
            st.add("interrupt", ts, rid)
        else:
            if kind == "permission-rule":
                st.classes["permission_denials"] += 1
            elif not kind:
                st.classes["tool_errors"] += 1
            st.add("error", ts, rid, tool=name, text=text, denial=kind if isinstance(kind, str) else None)


def _resolve(path: str, cwd: object) -> str:
    """A relative path joined onto the record's working folder and normalized; any other path as is."""
    if not path or not isinstance(cwd, str) or not cwd:
        return path
    mod = ntpath if "\\" in cwd or ntpath.splitdrive(cwd)[0] else posixpath
    if mod.isabs(path) or not mod.isabs(cwd) or mod.splitdrive(path)[0]:
        return path
    return mod.normpath(mod.join(cwd, path))


def _assistant(st: _State, d: dict, ts, rid) -> None:
    msg = _dict(d.get("message"))
    if d.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
        return
    content = msg.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            if isinstance(b.get("text"), str) and b["text"].strip():
                st.add("assistant", ts, rid, text=b["text"])
        elif b.get("type") == "tool_use":
            name = str(b.get("name"))
            inp = _dict(b.get("input"))
            st.tool_names[str(b.get("id"))] = name
            if name == "AskUserQuestion":
                st.asks[str(b.get("id"))] = _question_options(inp)
            if name == "Bash":
                st.add("command", ts, rid, text=str(inp.get("command", "")))
            elif name in _EDIT_TOOLS:
                path = str(inp.get("file_path") or inp.get("notebook_path") or "")
                st.add("edit", ts, rid, path=_resolve(path, d.get("cwd")))
            elif name == "Skill":
                st.classes["skill_loads_model"] += 1
                st.add("skill", ts, rid, name=str(inp.get("skill", "")), how="model")
            elif name in _AGENT_TOOLS:
                st.add("agent", ts, rid, text=str(inp.get("description") or inp.get("name") or name))


def _user_record(st: _State, d: dict, ts, rid) -> None:
    content = _dict(d.get("message")).get("content")
    if d.get("isCompactSummary"):
        st.classes["compact_summaries"] += 1
        return
    if d.get("isMeta"):
        st.classes["meta"] += 1
        return
    source = d.get("promptSource")
    if source is not None and not isinstance(source, str):
        st.classes[_MALFORMED] += 1
        return
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result"
                                         for b in content):
        _tool_results(st, d, content, ts, rid)
        return
    if _sdk_entry(d):
        st.classes["sdk_prompts"] += 1
        return
    text, notified = _human_text(content)
    if not text.strip():
        if notified:
            st.classes["task_notifications"] += 1
        return
    origin = _dict(d.get("origin"))
    okind = origin.get("kind")
    # An origin that is present is the user's only when its kind says so.
    head = split_pastes(text)[1].lstrip()
    if okind == "task-notification" or head.startswith("<task-notification>"):
        st.classes["task_notifications"] += 1
        return
    if source == "sdk":
        st.classes["sdk_prompts"] += 1
        return
    if "origin" in d and okind != "human":
        return
    if head.startswith(_MACHINE_PREFIXES):
        return
    if head.startswith("[Request interrupted"):
        st.add("interrupt", ts, rid)
        return
    if head.startswith(("<command-name>", "<command-message>")):
        m = _CMD_NAME.search(head)
        if m:
            args = _CMD_ARGS.search(head)
            cmd = m.group(1).strip()
            line = (cmd + " " + (args.group(1).strip() if args else "")).strip()
            st.add("user", ts, rid, src="slash", text=line)
            bare = cmd.lstrip("/")
            if bare and bare.split(":")[0] not in BUILTIN_COMMANDS:
                st.classes["skill_loads_slash"] += 1
                st.add("skill", ts, rid, name=bare, how="user")
        return
    if head.startswith("<bash-input>"):
        m = _BASH_IN.search(head)
        if m:
            st.add("user", ts, rid, src="bang", text="!" + m.group(1).strip())
        return
    if okind != "human" or source not in _PROMPT_SOURCES:
        return
    st.human_prompt("record", text, ts, rid, _PROMPT_SOURCES[source])


def _stamp(value: object) -> Optional[str]:
    """A recorded time as it is when it is text, else None (a time that cannot be read)."""
    return value if isinstance(value, str) else None


def _record(st: _State, d: dict) -> None:
    rid = valid_record_id(d.get("uuid"))
    ts = _stamp(d.get("timestamp"))
    if rid:
        st.last_id = rid
    meta = st.meta
    if meta.cwd is None and isinstance(d.get("cwd"), str) and d["cwd"]:
        meta.cwd = d["cwd"]
    cwd = d.get("cwd")
    st.cwd = (cwd if isinstance(cwd, str) and cwd and "\x00" not in cwd and os.path.isabs(cwd)
              else None)
    if isinstance(d.get("version"), str) and d["version"]:
        meta.versions.add(d["version"])
    if isinstance(d.get("entrypoint"), str) and d["entrypoint"]:
        meta.entrypoints.add(d["entrypoint"])
    if d.get("isSidechain"):
        meta.sidechain_records += 1
        return
    kind = d.get("type")
    if kind == "system":
        if d.get("subtype") == "compact_boundary":
            st.classes["compactions"] += 1
            st.add("compact", ts, rid, how=str(_dict(d.get("compactMetadata")).get("trigger") or ""))
    elif kind == "attachment":
        a = _dict(d.get("attachment"))
        origin = _dict(a.get("origin"))
        if a.get("type") == "queued_command" and origin.get("kind") == "human" and _eligible(d):
            prompt = a.get("prompt")
            text = prompt if isinstance(prompt, str) else _human_text(prompt)[0]
            if text.strip() and not split_pastes(text)[1].lstrip().startswith(_NOT_TYPED_HEADS):
                # Its own time and the record's both bear on it: neither replaces the other.
                nested = [_stamp(a["timestamp"])] if "timestamp" in a else []
                st.human_prompt("attachment", text, ts, rid, "queued", nested)
    elif kind == "assistant":
        _assistant(st, d, ts, rid)
    elif kind == "user":
        _user_record(st, d, ts, rid)


def _skip_line(f, length: int) -> int:
    """Read on to the end of a line already `length` bytes long; its full length, or -1 at end of file."""
    while True:
        more = f.readline(_SKIP_STEP)
        if not more:
            return -1
        length += len(more)
        if more.endswith(b"\n"):
            return length


def _guarded(st: _State, d: dict) -> None:
    """Read one record; a record of an unexpected shape leaves nothing behind and is counted."""
    events, classes = len(st.events), st.classes.copy()
    try:
        _record(st, d)
    except _SHAPE_ERRORS:
        del st.events[events:]
        st.classes = classes
        st.classes[_MALFORMED] += 1


def _replay(f, st: _State, start: int) -> None:
    """Read the records just before `start` to restore what a record at `start` may refer back to:
    the tool calls made and the prompts a queued one may pair with. The records are read as the
    forward parse reads them; what they yield is discarded."""
    lo = max(0, start - _LOOKBACK)
    f.seek(lo)
    lines = f.read(start - lo).split(b"\n")
    if lo > 0:
        lines = lines[1:]
    for raw in lines:
        d = _decode(raw)
        if d is not None:
            _guarded(st, d)
    st.restart_output()


def parse(path: Path, start: int = 0, end: Optional[int] = None) -> Parsed:
    """Parse complete lines in bytes [start, end); end defaults to the file size.

    A last line without a newline is left for the next run: `end_offset` is
    the byte after the last line consumed. Bad JSON and unknown record types
    are skipped, and so are sidechain records (counted in the meta). A line
    over MAX_RECORD_BYTES is skipped whole without being held in memory, and a
    record of an unexpected shape is skipped; each is counted in `classes`, which
    holds only the classes with a positive count.
    """
    with open(str(path), "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        limit = size if end is None else min(end, size)
        st = _State({})
        if start > 0:
            _replay(f, st, start)
        pos = start
        f.seek(start)
        while pos < limit:
            raw = f.readline(MAX_RECORD_BYTES + 1)
            if not raw.endswith(b"\n"):
                if len(raw) <= MAX_RECORD_BYTES:
                    break
                length = _skip_line(f, len(raw))
                if length < 0 or pos + length > limit:
                    break
                pos += length
                st.classes["oversized_records"] += 1
                continue
            if pos + len(raw) > limit:
                break
            pos += len(raw)
            d = _decode(raw)
            if d is not None:
                _guarded(st, d)
    st.withhold_waiting()
    return Parsed(events=st.events, end_offset=pos, last_record_id=st.last_id, meta=st.meta,
                  classes={k: n for k, n in st.classes.items() if n})


def split_at_compactions(events: List[Event]) -> List[List[Event]]:
    """Split at compaction boundaries; the boundary events are dropped and empty segments omitted."""
    segments: List[List[Event]] = []
    current: List[Event] = []
    for e in events:
        if e.kind == "compact":
            if current:
                segments.append(current)
            current = []
        else:
            current.append(e)
    if current:
        segments.append(current)
    return segments


def typed_text(events: List[Event]) -> str:
    """The text a person typed: `typed` of human-source user events, pastes removed."""
    return "\n".join(e.typed for e in events
                     if e.kind == "user" and e.src in HUMAN_SOURCES and e.typed)
