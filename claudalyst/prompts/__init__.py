"""Prompt builders for the screening, writing, trigger-test and merge model calls.

The instruction text lives in `screen.md`, `write.md`, `trigger.md` and `merge.md` next to this module. All
data (the condensed segment, tags, stored items, repository text, hints) goes into the prompt only
through `data_block`, after the instructions, and can neither open nor close a block. Placeholders
are filled in one pass by `fill`, so data is never expanded a second time.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from claudalyst.condense import Condensed
from claudalyst.items import Item, Tombstone
from claudalyst.operations import Candidate
from claudalyst.schemas import MAX_CANDIDATES

_FOLDER = Path(__file__).resolve().parent

BLOCK_NAMES = ("segment", "profile", "readme", "skills", "rules", "candidate_skills", "tombstones",
               "hint", "candidates", "evidence", "targets", "rules_in_scope", "claude_md",
               "memory_index", "feedback", "description", "requests", "items")

EXCERPT_LIMITS = {"correction": 6000, "skill_feedback": 6000, "shared_skill": 6000, "procedure": 12000}
EXCERPT_RADIUS = {"procedure": 24}
DEFAULT_RADIUS = 6
_GAP = "(lines skipped)"
MAX_REQUESTS = 6

_PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_LOOSE = re.compile(r"\{\{\s*[A-Za-z_][A-Za-z0-9_]*\s*\}\}")
_NAME = re.compile(r"\A[a-z_]+\Z")
_WHITESPACE = re.compile(r"\s+")
_USER_LINE = re.compile(r"\A\[USER[A-Z ]* #([0-9]+)(?: continued)?\]")


@dataclass
class ScreenInput:
    segment: str
    chunk_index: int
    chunk_count: int
    cap_left: int
    repo_id: str  # the repository the segment belongs to
    tags: List[str] = field(default_factory=list)
    purpose: Optional[str] = None
    readme: Optional[str] = None
    skills: List[Item] = field(default_factory=list)
    rules: List[Item] = field(default_factory=list)
    elsewhere: List[Item] = field(default_factory=list)
    tombstones: List[Tombstone] = field(default_factory=list)
    hint: Optional[str] = None
    removed_items: Dict[str, Item] = field(default_factory=dict)  # tombstoned item id -> item


@dataclass
class WriteInput:
    candidates: List[Candidate]
    evidence: List[str]
    repo_id: str  # the repository the segment belongs to
    targets: List[Item] = field(default_factory=list)
    rules_in_scope: List[Item] = field(default_factory=list)
    claude_md: str = "(none)"
    memory_index: str = "(none)"
    tags: List[str] = field(default_factory=list)
    feedback: Optional[str] = None
    purpose: Optional[str] = None  # the repository's stored one-line purpose


def load_template(name: str) -> str:
    """The text of a prompt file, read relative to this module."""
    return (_FOLDER / name).read_text(encoding="utf-8")


def fill(template: str, values: Dict[str, str]) -> str:
    """Replace every `{{name}}` in one pass; an unfilled or unknown placeholder raises ValueError."""
    if len(_LOOSE.findall(template)) != len(_PLACEHOLDER.findall(template)):
        raise ValueError("malformed placeholder")
    found = set(_PLACEHOLDER.findall(template))
    missing = found - set(values)
    if missing:
        raise ValueError("unfilled placeholder: %s" % ", ".join(sorted(missing)))
    unknown = set(values) - found
    if unknown:
        raise ValueError("unknown placeholder: %s" % ", ".join(sorted(unknown)))
    return _PLACEHOLDER.sub(lambda m: values[m.group(1)], template)


_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
    (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x2800, 0x2800),
    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)
_SLASHES = {"\u2215": "/", "\u2044": "/"}


def _ignorable(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _IGNORABLE_RANGES)


_DROPPED = ("Mn", "Me", "Cf")
_FOLD_CACHE = {}  # type: Dict[str, str]


def _fold_char(c: str) -> str:
    known = _FOLD_CACHE.get(c)
    if known is None:
        out = []
        for part in unicodedata.normalize("NFKD", c):
            for ch in unicodedata.normalize("NFKD", part.casefold()):
                if unicodedata.category(ch) not in _DROPPED and not _ignorable(ch):
                    out.append(_SLASHES.get(ch, ch))
        known = _FOLD_CACHE[c] = "".join(out)
    return known


def _fold(text: str) -> str:
    """Decomposed, casefolded, with marks and invisible characters removed."""
    return _folded_view(text)[0]


def _folded_view(text: str) -> Tuple[str, Optional[List[int]]]:
    """The folded text and, for each folded character, the index of its source character.

    The map is None when the text is ASCII (folded index equals source index).
    """
    if text.isascii():
        return text.lower(), None
    parts = []  # type: List[str]
    origin = []  # type: List[int]
    for i, c in enumerate(text):
        folded = _fold_char(c)
        if folded:
            parts.append(folded)
            origin.extend([i] * len(folded))
    return "".join(parts), origin


def _defuse(name: str, text: str) -> str:
    """Rewrite every `<` that begins a tag-like span naming a block, found in one pass over the folded view."""
    pattern = re.compile(r"<\s*/?\s*(?:%s)" % "|".join(
        re.escape(n) for n in sorted(set(BLOCK_NAMES) | {name}, key=len, reverse=True)))
    folded, origin = _folded_view(text)
    hits = [m.start() for m in pattern.finditer(folded)]
    if not hits:
        return text
    chars = list(text)
    for position in hits:
        chars[position if origin is None else origin[position]] = "&lt;"
    return "".join(chars)


def data_block(name: str, text: str) -> str:
    """Wrap `text` in `<name>...</name>`; a tag-like `<` before any block name inside it is rewritten."""
    if not _NAME.match(name):
        raise ValueError("bad block name: %r" % (name,))
    body = _defuse(name, text) if text.strip() else "(none)"
    return "<%s>\n%s\n</%s>" % (name, body, name)


def _optional(name: str, text: Optional[str]) -> str:
    return data_block(name, text) if text is not None and text.strip() else ""


def _one_line(text: object) -> str:
    return _WHITESPACE.sub(" ", str(text)).strip()


SHARED_MARK = "(also in other repositories)"  # this repository is the item's origin
SHARED_IN_MARK = "(shared from another repository)"  # another repository is its origin


def _mark(item: Item, repo_id: Optional[str]) -> str:
    """The mark of an item that other repositories hold too, seen from `repo_id`; "" for an
    item only this repository holds, a `user` item learned here, or when `repo_id` is None (no
    mark). A `user` item learned in another repository is marked as shared in: only its
    origin's sessions change it."""
    if repo_id is None:
        return ""
    if item.user_scope:
        return SHARED_IN_MARK if item.origin_repo != repo_id else ""
    if len(item.repos) <= 1:
        return ""
    return SHARED_MARK if item.origin_repo == repo_id else SHARED_IN_MARK


def _rule_line(item: Item, repo_id: Optional[str] = None) -> str:
    parts = ["[%s]" % item.id]
    mark = _mark(item, repo_id)
    if mark:
        parts.append(mark)
    if item.tied_to:
        parts.append("(tied to skill %s)" % _one_line(item.tied_to))
    parts.append(_one_line(item.text))
    if item.why:
        parts.append("Why: %s" % _one_line(item.why))
    return " ".join(parts)


def _skill_line(item: Item, repo_id: Optional[str] = None) -> str:
    mark = _mark(item, repo_id)
    tag = mark + " " if mark else ""
    return "[%s] %s%s: %s" % (item.id, tag, _one_line(item.name), _one_line(item.description))


def _marked(repo_id: str) -> Callable[[Item], str]:
    """A renderer of skills and rules with the shared marks as seen from `repo_id`."""
    return lambda item: (_rule_line(item, repo_id) if item.kind == "rule"
                         else _skill_line(item, repo_id))


OFFERED_RULE_CHARS = 120  # of an offered rule's text in the screen prompt, well below a rule's


def _offered_line(item: Item) -> str:
    """An item of another repository as the screener sees it before any evidence: a skill's
    name and description, a rule's text alone (no reason), clipped."""
    if item.kind == "skill":
        return _skill_line(item)
    text = _one_line(item.text)
    if len(text) > OFFERED_RULE_CHARS:
        text = text[:OFFERED_RULE_CHARS - 3].rstrip() + "..."
    return "[%s] %s" % (item.id, text)


def user_line_numbers(text: str) -> Set[int]:
    """The numbers of the user lines that start a line of condensed text."""
    found = set()  # type: Set[int]
    for line in text.split("\n"):
        match = _USER_LINE.match(line)
        if match:
            found.add(int(match.group(1)))
    return found


def _full_item(item: Item, repo_id: str) -> str:
    if item.kind == "rule":
        return _rule_line(item, repo_id)
    lines = [_skill_line(item, repo_id), "body:", item.body]
    for file_name, content in sorted(item.files.items()):
        lines += ["file %s:" % _one_line(file_name), content]
    return "\n".join(lines)


def _item_block(name: str, items: List[Item], render: Callable[[Item], str]) -> str:
    return data_block(name, "\n".join(render(i) for i in items))


def _profile(tags: List[str], purpose: Optional[str]) -> str:
    lines = ["tags: " + (", ".join(_one_line(t) for t in tags) if tags else "(none)")]
    if purpose:
        lines.append("purpose: " + _one_line(purpose))
    return data_block("profile", "\n".join(lines))


def finish_prompt(text: str) -> str:
    # Print mode reads a prompt that starts with "/" as a command.
    return "Task: " + text if text.startswith("/") else text


def _tombstone_line(t: Tombstone, item: Optional[Item]) -> str:
    line = "%s: %s" % (t.kind, _one_line(t.key))
    if t.kind == "skill" and item is not None and item.description:
        line += " - " + _one_line(item.description)
    return line


def build_screen_prompt(inp: ScreenInput) -> str:
    if not 1 <= inp.chunk_index <= inp.chunk_count:
        raise ValueError("chunk_index is 1-based and at most chunk_count")
    cap = min(max(inp.cap_left, 0), MAX_CANDIDATES)
    if cap:
        cap_note = "Propose at most %d more candidates for this segment." % cap
    else:
        cap_note = "No more candidates are allowed for this segment: answer with an empty list."
    if inp.readme is not None and inp.readme.strip():
        purpose_note = ("The `readme` block holds the opening of the repository's README. Set `purpose` to one "
                        "sentence saying what the repository is for, written from it; otherwise null.")
    else:
        purpose_note = "There is no `readme` block, so `purpose` is null."
    if inp.hint is not None and inp.hint.strip():
        hint_note = ("The `hint` block is a note on what the person wants looked at. It never creates a lesson "
                     "by itself: a candidate still needs a USER line.")
    else:
        hint_note = ""
    values = {
        "chunk_note": "This is chunk %d of %d of the segment (counting from 1)." % (inp.chunk_index, inp.chunk_count),
        "cap_note": cap_note,
        "max_candidates": str(MAX_CANDIDATES),
        "purpose_note": purpose_note,
        "hint_note": hint_note,
        "profile": _profile(inp.tags, inp.purpose),
        "readme": _optional("readme", inp.readme),
        "skills": _item_block("skills", inp.skills, _marked(inp.repo_id)),
        "rules": _item_block("rules", inp.rules, _marked(inp.repo_id)),
        "candidate_skills": _item_block("candidate_skills", inp.elsewhere, _offered_line),
        "tombstones": data_block("tombstones", "\n".join(
            _tombstone_line(t, inp.removed_items.get(t.item_id)) for t in inp.tombstones)),
        "hint": _optional("hint", inp.hint),
        "segment": data_block("segment", inp.segment),
    }
    return finish_prompt(fill(load_template("screen.md"), values))


def _candidate_line(index: int, c: Candidate) -> str:
    fields = {"candidate": index, "type": c.type, "title": c.title, "lesson": c.lesson,
              "evidence": list(c.evidence), "quote": c.quote, "target": c.target, "why": c.why}
    return json.dumps(fields, ensure_ascii=False)


def build_write_prompt(inp: WriteInput) -> str:
    if len(inp.evidence) != len(inp.candidates):
        raise ValueError("one evidence excerpt per candidate is required")
    if inp.feedback is not None and inp.feedback.strip():
        feedback_note = ("A first answer was rejected. The `feedback` block lists each rejected operation and "
                         "the reason. Fix every one and give the whole answer again, including the operations "
                         "that were accepted.")
    else:
        feedback_note = ""
    evidence = "\n\n".join("=== evidence for candidate %d ===\n%s" % (i, text)
                           for i, text in enumerate(inp.evidence))
    values = {
        "feedback_note": feedback_note,
        "profile": _profile(inp.tags, inp.purpose),
        "targets": _item_block("targets", inp.targets, lambda i: _full_item(i, inp.repo_id)),
        "rules_in_scope": _item_block("rules_in_scope", inp.rules_in_scope, _marked(inp.repo_id)),
        "claude_md": data_block("claude_md", inp.claude_md),
        "memory_index": data_block("memory_index", inp.memory_index),
        "candidates": data_block("candidates", "\n".join(
            _candidate_line(i, c) for i, c in enumerate(inp.candidates))),
        "evidence": data_block("evidence", evidence),
        "feedback": _optional("feedback", inp.feedback),
    }
    return finish_prompt(fill(load_template("write.md"), values))


def build_trigger_prompt(description: str, requests: List[str]) -> str:
    if len(requests) > MAX_REQUESTS:
        raise ValueError("at most %d requests" % MAX_REQUESTS)
    numbered = "\n".join("[%d] %s" % (i, _one_line(r)) for i, r in enumerate(requests))
    values = {"description": data_block("description", description),
              "requests": data_block("requests", numbered)}
    return finish_prompt(fill(load_template("trigger.md"), values))


_MERGE_REASONS = {
    "similar": "A text comparison found these items alike. Decide whether any of them state the "
               "same lesson.",
    "rules-over-budget": "The always-on rules of one scope do not all fit their character budget. "
                         "Merging rules that state the same lesson makes room.",
    "skills-over-limit": "One repository holds more learned skills than the limit. Merging skills "
                         "that state the same lesson brings it back under.",
}


def _scope_label(item: Item) -> str:
    if item.user_scope:
        return "applies everywhere"
    count = len(item.repos)
    return "%d repositor%s" % (count, "y" if count == 1 else "ies")


def _merge_item(item: Item) -> str:
    head = "[%s] %s | scope: %s | status: %s | requires: %s" % (
        item.id, item.kind, _scope_label(item), item.status,
        ", ".join(_one_line(r) for r in item.requirements) or "(none)")
    if item.kind == "rule":
        lines = [head, "text: " + _one_line(item.text), "why: " + _one_line(item.why)]
    else:
        lines = [head, "name: " + _one_line(item.name),
                 "description: " + _one_line(item.description), "body:", item.body]
        lines.extend(_merge_files(item))
    return "\n".join(lines)


MERGE_FILE_CHARS = 1500    # of one supporting file shown in the merge prompt
MERGE_FILES_CHARS = 6000   # of all the supporting files of one skill


def _merge_files(item: Item) -> List[str]:
    """The supporting files of a skill: every name, and content while the size cap lasts."""
    lines = []  # type: List[str]
    left = MERGE_FILES_CHARS
    for name, content in sorted(item.files.items()):
        lines.append("file %s (%d characters):" % (_one_line(name), len(content)))
        shown = content[:min(MERGE_FILE_CHARS, left)]
        left -= len(shown)
        lines.append(shown + (" ..." if len(shown) < len(content) else "")
                     if shown or not content else "(content not shown)")
    return lines


def build_merge_prompt(items: List[Item], reason: str) -> str:
    """The prompt asking which of `items` state the same lesson; `reason` is a code from
    `_MERGE_REASONS` (any other value reads as "similar")."""
    values = {"reason_note": _MERGE_REASONS.get(reason, _MERGE_REASONS["similar"]),
              "items": data_block("items", "\n\n".join(_merge_item(i) for i in items))}
    return finish_prompt(fill(load_template("merge.md"), values))


def _units(text: str) -> List[List[str]]:
    """Split condensed text into units: a marker line with its indented continuation lines."""
    units = []  # type: List[List[str]]
    for line in text.split("\n"):
        if units and (line[:1].isspace() or not line):
            units[-1].append(line)
        else:
            units.append([line])
    return units


def evidence_excerpt(c: Condensed, cand: Candidate) -> str:
    """Whole units around the cited USER lines, within 6,000 characters (12,000 for a procedure).

    Cited units come first and are never cut apart unless one alone exceeds the limit (then the
    part around the candidate's quote is kept, or the unit's start); the window then grows outward
    a unit at a time. Gaps are marked. Without a cited unit the result is "(none)".
    """
    limit = EXCERPT_LIMITS.get(cand.type, 6000)
    radius = EXCERPT_RADIUS.get(cand.type, DEFAULT_RADIUS)
    units = _units(c.text) if c.text else []
    wanted = set(cand.evidence)
    cited = []
    for position, unit in enumerate(units):
        match = _USER_LINE.match(unit[0])
        if match and int(match.group(1)) in wanted:
            cited.append(position)
    if not cited:
        return "(none)"
    sizes = [sum(len(line) + 1 for line in unit) for unit in units]
    budget = limit - (len(_GAP) + 1) * len(cited)
    while True:
        shown = {}  # type: Dict[int, str]
        remaining = budget
        for left, position in enumerate(sorted(cited, key=lambda p: sizes[p])):
            share = remaining // (len(cited) - left)
            text = "\n".join(units[position])
            if sizes[position] <= share:
                shown[position] = text
            else:
                shown[position] = _clip_unit(text, share, cand.quote)
            remaining -= min(sizes[position], share)
        used = budget - remaining
        chosen_set = set(cited)
        for distance in range(1, radius + 1):
            for position in cited:
                for neighbor in (position - distance, position + distance):
                    if 0 <= neighbor < len(units) and neighbor not in chosen_set \
                            and used + sizes[neighbor] <= budget:
                        chosen_set.add(neighbor)
                        used += sizes[neighbor]
        result = _assemble(units, shown, chosen_set)
        while len(result) > limit and len(chosen_set) > len(cited):
            outer = max((p for p in chosen_set if p not in shown),
                        key=lambda p: (min(abs(p - c) for c in cited), p))
            chosen_set.discard(outer)
            result = _assemble(units, shown, chosen_set)
        if len(result) <= limit or budget <= 0:
            return result[:limit]
        budget -= len(result) - limit


def _quote_at(text: str, quote: Optional[str]) -> Optional[Tuple[int, int]]:
    """(start, end) of the quote in the text, its words matched across any whitespace and
    case; None when absent."""
    words = (quote or "").split()
    if not words:
        return None
    found = re.search(r"\s+".join(re.escape(w) for w in words), text, re.IGNORECASE)
    return None if found is None else (found.start(), found.end())


def _clip_unit(text: str, share: int, quote: Optional[str]) -> str:
    """A cited unit cut to `share` characters, ending with "...": its start, or, when the
    candidate's quote lies beyond that, its marker and a window centered on the quote."""
    head = text[:max(share - 4, 0)].rstrip() + "..."
    span = _quote_at(text, quote)
    if span is None or span[1] <= share - 4:
        return head
    marker = text[:text.find("] ") + 2] if text.startswith("[") and "] " in text[:40] else ""
    room = share - len(marker) - len("... ...")
    if room <= 0:
        return head
    start = max(span[0] - max(room - (span[1] - span[0]), 0) // 2, 0)
    return marker + "... " + text[start:start + room].strip() + "..."


def _assemble(units: List[List[str]], shown: Dict[int, str], chosen_set: set) -> str:
    out = []  # type: List[str]
    previous = None  # type: Optional[int]
    for position in sorted(chosen_set):
        if previous is not None and position != previous + 1:
            out.append(_GAP)
        out.append(shown[position] if position in shown else "\n".join(units[position]))
        previous = position
    return "\n".join(out)
