"""Condenser: turns a segment's events into the text the screening model reads.

Every line of the output either starts with a marker the condenser wrote or is
a continuation line indented by four spaces. Text from anywhere else (tool
errors, commands, pastes, Claude's replies and the user's own words) is
handled one field at a time: scrubbed on its own, clipped, then fenced. The
assembled text is never scrubbed again, so one field cannot reach into the
lines after it.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from claudalyst.config import PREFIX_MAX, Limits
from claudalyst.scrub import scrub
from claudalyst.transcript import HUMAN_SOURCES, PASTE_GAP, Event, answer_text, split_answer

MARKERS: Tuple[str, ...] = (
    "USER", "USER SUGGESTION", "USER ANSWER", "USER REJECTED TOOL CALL", "USER COMMAND", "USER SHELL",
    "CLAUDE", "CLAUDE ASKED",
    "command", "files edited", "skill loaded", "tool error", "subagent started",
    "user interrupted", "pasted", "...",
)

_BREAKS = re.compile("\r\n|[\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_WHITESPACE = re.compile(r"\s+")


def _marker_pattern(marker: str) -> str:
    # A word marker ends at any character that cannot continue a word, so
    # `[USER-2]` and `[CLAUDE.]` are look-alikes and `users[userIndex]` is not.
    tail = r"(?![A-Za-z0-9_])" if marker[-1].isalnum() else ""
    return re.escape(marker) + tail


_LOOKALIKE = re.compile(
    r"\[(?=\s*(?:" + "|".join(_marker_pattern(m) for m in sorted(MARKERS, key=len, reverse=True)) + "))",
    re.IGNORECASE)
_OPENERS = {}  # character -> whether its compatibility form is `[`
_INDENT = "    "
_ASKED = "[CLAUDE ASKED]"
_MAX_EDITED = 20
_MAX_LINE = 2000
_NAME_LIMIT = 50
# A skill's full name: at most 64 characters, plus room for a prefix in front of it.
_SKILL_NAME_LIMIT = 64 + PREFIX_MAX
_MIN_CHUNK = 4000
_OUTSIDE = "(outside the repository)"
_USER_HEAD = re.compile(r"\[(USER[A-Z ]*) #([0-9]+)\]")

_USER_MARKERS = {
    "typed": "USER", "queued": "USER", "suggestion": "USER SUGGESTION", "answer": "USER ANSWER",
    "denial": "USER REJECTED TOOL CALL", "slash": "USER COMMAND", "bang": "USER SHELL",
}


@dataclass
class Condensed:
    text: str
    chunks: List[str] = field(default_factory=list)
    skill_loads: Dict[str, int] = field(default_factory=dict)
    user_lines: Dict[int, str] = field(default_factory=dict)
    # Each USER line's number mapped to the index of its event in the events condensed.
    user_events: Dict[int, int] = field(default_factory=dict)


def _strip_format(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def _fold(text: str) -> str:
    """Drop format characters and apply NFKC until the text no longer changes."""
    while True:
        folded = unicodedata.normalize("NFKC", _strip_format(text))
        if folded == text:
            return text
        text = folded


def _canonical(text: str) -> str:
    """The view in which look-alikes are recognized: folded, one kind of line break, defused."""
    return _LOOKALIKE.sub("(", _BREAKS.sub("\n", _fold(text)))


def _is_opener(c: str) -> bool:
    known = _OPENERS.get(c)
    if known is None:
        known = _OPENERS[c] = unicodedata.normalize("NFKC", c) == "["
    return known


def fence(text: str) -> str:
    """Normalize line breaks, defuse marker look-alikes and indent continuation lines.

    Look-alikes are recognized in the folded view (zero-width characters,
    full-width forms) but the text itself is kept as written, apart from the
    replaced bracket, the removed format characters and the unified breaks.
    """
    text = _BREAKS.sub("\n", _strip_format(text))
    out = []
    for i, c in enumerate(text):
        if _is_opener(c) and _LOOKALIKE.match(_BREAKS.sub("\n", _fold(text[i:i + 120]))):
            c = "("
        out.append(c)
    return ("\n" + _INDENT).join("".join(out).split("\n"))


def quote_form(text: str) -> str:
    """The form in which a quote and typed text are compared.

    Both sides are folded and defused as the fence does, then every run of
    whitespace (the continuation indent included) becomes one space. A
    PASTE_GAP, which `user_lines` keeps between typed fragments a paste
    separated, is not whitespace and stays, so no quote spans it. Callers
    must reject a quote whose `quote_form` is shorter than their minimum
    length, and must never treat an empty quote form as a match.
    """
    return _WHITESPACE.sub(" ", _canonical(text)).strip()


def _clip(text: str, limit: int) -> str:
    text = _BREAKS.sub("\n", text).strip()
    if len(text) <= limit:
        return text
    return text[:max(limit - 3, 0)].rstrip() + "..."


def _chosen(raw: str, home: str) -> str:
    """The scrubbed text of one field.

    Scrubbed as written (format characters removed) and again in the folded
    view; the folded text is used only when a secret or path shows up in
    either view, so text that holds none stays as typed.
    """
    plain = _strip_format(raw)
    s1 = scrub(plain, home)
    folded = _fold(s1)
    s2 = scrub(folded, home)
    if s1 != plain or s2 != folded:
        return s2.strip()
    return plain.strip()


def _field(raw: str, home: str, limit: Optional[int] = None) -> str:
    """Scrub, clip, then fence one field."""
    text = _chosen(raw, home)
    if limit is not None:
        text = _clip(text, limit)
    return fence(text).strip()


def _label(raw: str, home: str, limit: int) -> str:
    """A field inside a label: one line, folded, with the characters that could close the label replaced.

    Folding first turns every compatibility form of a bracket or bar into its
    ASCII form, so only those need replacing.
    """
    text = _BREAKS.sub(" ", _fold(_chosen(raw, home))).replace("\n", " ")
    for old, new in (("(", "{"), (")", "}"), ("[", "{"), ("]", "}"), ("|", "/")):
        text = text.replace(old, new)
    return fence(_clip(text, limit)).strip()


def _join(*parts: str) -> str:
    return " ".join(p for p in parts if p)


_ANCHOR = re.compile(r"(?:[A-Za-z]:)?[/\\]|[A-Za-z]:")
_PART = re.compile(r"[^/\\]+")


def _components(path: str) -> Optional[Tuple[str, List[re.Match]]]:
    """(the path's anchor, its components with positions); None for a path with no anchor.

    The anchor is a leading separator, a drive, or both, with separators read as one."""
    m = _ANCHOR.match(path)
    if not m:
        return None
    return m.group(0).replace("\\", "/"), list(_PART.finditer(path, m.end()))


def _relative(path: str, repo_root: Optional[str]) -> str:
    """The path relative to the repository root, or a fixed placeholder for any path outside it.

    The root and the path are compared component by component, so a root that is only a
    separator (or a drive) contains every absolute path on it."""
    root = _components(repo_root) if repo_root else None
    inside = _components(path) if root else None
    if root and inside and root[0] == inside[0]:
        names = [m.group(0) for m in root[1]]
        parts = inside[1]
        if len(parts) > len(names) and [m.group(0) for m in parts[:len(names)]] == names:
            rest = path[parts[len(names)].start():]
            if ".." not in [m.group(0) for m in parts[len(names):]]:
                return rest
    return _OUTSIDE


def _typed_field(typed: str, home: str) -> str:
    """The scrubbed typed text of a user line, each fragment a paste separated scrubbed on its own."""
    return PASTE_GAP.join(t for t in (_chosen(part, home) for part in typed.split(PASTE_GAP)) if t)


def _wrap(line: str) -> List[str]:
    """Wrap a long line into indented continuation lines, at a space when one is near."""
    if len(line) <= _MAX_LINE:
        return [line]
    pieces: List[str] = []
    rest = line
    while len(rest) > _MAX_LINE:
        cut = rest.rfind(" ", _MAX_LINE // 2, _MAX_LINE + 1)
        if cut > 0:
            pieces.append(rest[:cut])
            rest = rest[cut + 1:]
        else:
            pieces.append(rest[:_MAX_LINE])
            rest = rest[_MAX_LINE:]
    pieces.append(rest)
    return [pieces[0]] + [_INDENT + p for p in pieces[1:]]


def _answer_parts(e: Event, home: str, limits: Limits, parts: List[str]) -> str:
    """Append an answer event's picks and unread answers to `parts`; return its free text.

    Each answer is scrubbed whole, and each label on its own, before labels
    are matched, so a scrubber always sees a secret with its context word.
    """
    free: List[str] = []
    for a in e.answers:
        if a.labels is None:
            shown = _label(answer_text(a.value), home, limits.error)
            if shown:
                parts.append("(answer, options not recorded: %s)" % shown)
            continue
        text, picks = split_answer(a.value, a.labels, lambda t: _chosen(t, home))
        for pick in picks:
            label = _label(pick, home, limits.error)
            if label:
                parts.append("(picked: %s)" % label)
        if text:
            free.append(text)
    return "\n".join(free)


def condense(events: List[Event], repo_root: Optional[str], home: str, limits: Limits) -> Condensed:
    out: List[str] = []
    skill_loads: Dict[str, int] = {}
    user_lines: Dict[int, str] = {}
    user_events: Dict[int, int] = {}
    edited: List[str] = []
    run = 0  # commands in the current run of consecutive command events
    unit = 0

    def flush_edits() -> None:
        if edited:
            shown = edited[:_MAX_EDITED]
            more = len(edited) - len(shown)
            body = ", ".join(shown) + (" (+%d more)" % more if more else "")
            out.append(_join("[files edited]", body))
            del edited[:]

    def flush_commands() -> None:
        nonlocal run
        if run > limits.command_run:
            out.append("[...] %d more commands" % (run - limits.command_run))
        run = 0

    for index, e in enumerate(events):
        if e.kind != "edit":
            flush_edits()
        if e.kind != "command":
            flush_commands()
        if e.kind == "user":
            marker = _USER_MARKERS.get(e.src or "")
            if marker is None:
                continue
            unit += 1
            parts = ["[%s #%d]" % (marker, unit)]
            if e.src == "suggestion":
                typed, body = "", e.text
            elif e.src == "answer":
                asked = " | ".join(q for q in (_label(q, home, limits.error) for q in e.questions) if q)
                out.append(_ASKED + " " + (asked or "(question not recorded)"))
                typed = body = _answer_parts(e, home, limits, parts)
            elif e.src in HUMAN_SOURCES:
                typed, body = e.typed, e.typed
            else:
                typed, body = "", e.text  # a slash or shell line is an input, not the person's words
            parts.append(_field(body.replace(PASTE_GAP, "\n"), home))
            for p in e.pastes:
                excerpt = _field(p, home, limits.paste).replace("[", "(").replace("]", ")")
                parts.append("[pasted: %s]" % excerpt)
            line = _join(*parts)
            out.append(line)
            user_lines[unit] = _typed_field(typed, home)
            user_events[unit] = index
        elif e.kind == "assistant":
            body = _field(e.text, home, limits.reply)
            if body:
                out.append(_join("[CLAUDE]", body))
        elif e.kind == "command":
            run += 1
            if run <= limits.command_run:
                out.append(_join("[command]", _field(e.text, home, limits.command)))
        elif e.kind == "edit":
            path = _field(_relative(e.path, repo_root), home, _NAME_LIMIT)
            if path and path not in edited:
                edited.append(path)
        elif e.kind == "skill":
            name = _clip(_BREAKS.sub(" ", _chosen(e.name, home)), _SKILL_NAME_LIMIT)
            skill_loads[name] = skill_loads.get(name, 0) + 1
            by = "user" if e.how == "user" else "model"
            out.append(_join("[skill loaded]", fence(name), "(%s)" % by))
        elif e.kind == "error":
            who = _field(e.tool, home, _NAME_LIMIT)
            out.append(_join("[tool error]", who + ":" if who else "", _field(e.text, home, limits.error)))
        elif e.kind == "agent":
            out.append(_join("[subagent started]", _field(e.text, home, limits.command)))
        elif e.kind == "interrupt":
            out.append("[user interrupted]")
    flush_edits()
    flush_commands()
    lines: List[str] = []
    for entry in out:
        for line in entry.split("\n"):
            lines.extend(_wrap(line))
    text = "\n".join(lines)
    return Condensed(text=text, chunks=chunk(text, limits.chunk), skill_loads=skill_loads,
                     user_lines=user_lines, user_events=user_events)


def chunk(text: str, limit: int) -> List[str]:
    """Split at line boundaries into pieces of at most `limit` characters.

    A unit is a marker line with its indented continuation lines; a
    `[CLAUDE ASKED]` line and the answer line after it form one unit. Units are
    packed whole, so a chunk breaks just before a marker line; a unit is split
    between its lines only when it alone exceeds the limit. The piece of a
    person's line that continues in a later chunk starts with a line of its
    own, `[USER #n continued]` (with the kind of the line it continues), so
    the reader of that chunk can cite the line. The limit has a floor above the
    longest wrapped line, so joining the chunks with a newline restores the
    text exactly, apart from those continuation lines.
    """
    limit = max(limit, _MIN_CHUNK)
    if not text:
        return []
    units: List[List[str]] = []
    held = False  # the last unit is a question still waiting for its answer line
    for line in text.split("\n"):
        if units and (held or line.startswith(_INDENT)):
            units[-1].append(line)
            held = held and line.startswith(_INDENT)
        else:
            units.append([line])
            held = line.startswith(_ASKED)
    chunks: List[str] = []
    current: List[str] = []
    size = 0
    for unit in units:
        usize = sum(len(l) for l in unit) + len(unit) - 1
        if current and size + 1 + usize <= limit:
            current.extend(unit)
            size += 1 + usize
            continue
        if current:
            chunks.append("\n".join(current))
            current, size = [], 0
        owner = ""  # the marker text of the person's line the unit is in
        for line in unit:
            head = _USER_HEAD.match(line)
            if head:
                owner = "[%s #%s continued]" % head.groups()
            elif not line.startswith(_INDENT):
                owner = ""
            extra = len(line) + (1 if current else 0)
            if current and size + extra > limit:
                chunks.append("\n".join(current))
                current, size, extra = [], 0, len(line)
                if owner and line.startswith(_INDENT):
                    current, size, extra = [owner], len(owner), len(line) + 1
            current.append(line)
            size += extra
    if current:
        chunks.append("\n".join(current))
    return chunks
