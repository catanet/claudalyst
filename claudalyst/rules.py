"""The text printed at session start: rules and the skill index within fixed budgets.

Stored text is untrusted on the way out. Every field is rendered on one line,
stripped of control and format characters, kept from forging a heading or the
unconfirmed marker, and clipped. Budgets are measured on the rendered text.
"""

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .config import Config
from .items import LIVE, Item
from .skillfile import UNCONFIRMED_LINE

OUTPUT_CAP = 10_000

USER_HEAD = "## Learned rules: apply everywhere"
REPO_HEAD = "## Learned rules: this repository"
SKILL_HEAD = "## Learned skills: available on demand"
# A workspace session's sections for each repository inside the workspace (`workspace`).
MEMBER_RULES_HEAD = "## Learned rules: repository"
MEMBER_SKILLS_HEAD = "## Learned skills: repository"

TEXT_LIMIT = 300
WHY_LIMIT = 200
NAME_LIMIT = 80
NOTICE_LIMIT = 300
_SEPARATOR = "\n\n"
_FORBIDDEN = tuple(re.compile(re.escape(p), re.IGNORECASE)
                   for p in (UNCONFIRMED_LINE, USER_HEAD, REPO_HEAD, SKILL_HEAD,
                             MEMBER_RULES_HEAD, MEMBER_SKILLS_HEAD))
NOTICE_PREFIX = "Claudalyst: "
_DROPPED = ("Cc", "Cf", "Cs", "Co", "Cn")


@dataclass
class MemberContext:
    """What a workspace session gets from one repository inside the workspace: its own rules
    (not the `user` ones) and its skills, read from the store's copies."""

    label: str  # the repository's folder, relative to the workspace
    repo_id: str
    rules: List[Item]
    skills: List[Item]


def member_heads(label: str) -> Tuple[str, str]:
    """The rules and skills headings of a repository inside a workspace, its folder shown on
    one line without backticks."""
    shown = "`%s/`" % one_line(label, NAME_LIMIT).replace("`", "")
    return ("%s %s" % (MEMBER_RULES_HEAD, shown),
            "%s %s, available on demand" % (MEMBER_SKILLS_HEAD, shown))


@dataclass
class ContextResult:
    text: str = ""
    not_shown: List[str] = field(default_factory=list)
    over_budget: Set[str] = field(default_factory=set)


def tilde(path: str, home: Path) -> str:
    """`path` with the home folder written as `~` and `/` between the parts below it."""
    base = str(home)
    if path == base:
        return "~"
    if base and path.startswith(base + os.sep):
        return "~" + path[len(base):].replace(os.sep, "/")
    return path


def one_line(value: object, limit: int) -> str:
    """One line: whitespace runs become one space, control and format characters go."""
    if not isinstance(value, str):
        return ""
    chars = []
    for ch in value:
        if ch.isspace():
            chars.append(" ")
        elif unicodedata.category(ch) not in _DROPPED:
            chars.append(ch)
    out = " ".join("".join(chars).split())
    for pattern in _FORBIDDEN:
        out = pattern.sub("[...]", out)
    if len(out) > limit:
        out = out[:max(limit - 1, 0)].rstrip() + "\u2026"
    return out


def order_rules(rules: List[Item]) -> List[Item]:
    """Confirmed first, then latest evidence, then evidence count, then id."""
    return sorted(rules, key=lambda r: (r.status != "confirmed", -r.last_evidence,
                                        -r.evidence_count, r.id))


_QUALIFIER = re.compile(r"when using\s+(?P<name>[^:]{1,120}):\s*", re.IGNORECASE)


def _folded(name: str) -> str:
    return name.replace("`", "").strip().casefold()


def render_rule(item: Item, skill_names: Optional[Dict[str, str]] = None) -> str:
    """One bullet. A rule tied to a skill starts with the skill's name once: a qualifier the
    stored text already opens with is not repeated when it names that same skill (as stored or
    as the session sees it); a qualifier naming anything else stays. `skill_names` maps a
    store skill's name to the name the session sees; a tied name found there is shown as
    mapped."""
    text = one_line(item.text, TEXT_LIMIT)
    if item.tied_to:
        names = {_folded(item.tied_to), _folded((skill_names or {}).get(item.tied_to, ""))}
        names.discard("")
        match = _QUALIFIER.match(text)
        if match and text[match.end():] and _folded(match.group("name")) in names:
            text = text[match.end():]
    why = one_line(item.why, WHY_LIMIT)
    line = "- " + text + (" (%s)" % why if why else "")
    if item.tied_to:
        tied = (skill_names or {}).get(item.tied_to, item.tied_to)
        skill = one_line(tied, NAME_LIMIT).replace("`", "")
        line = "- When using `%s`: %s" % (skill, line[2:])
    return line


def _literal(path: str) -> bool:
    """True when `path` can be shown inside backticks exactly as it is: no backtick, no
    whitespace but plain spaces, no control or format character, nothing that reads as a
    heading or the unconfirmed marker."""
    return ("`" not in path
            and all(ch == " " or (not ch.isspace() and unicodedata.category(ch) not in _DROPPED)
                    for ch in path)
            and not any(p.search(path) for p in _FORBIDDEN))


def render_skill(item: Item, skills_dir: str = "", limit: Optional[int] = None) -> str:
    """One bullet: the name and the description. With `skills_dir`, the folder of the store's
    copies, it also says how to read the skill when the description matches the task: the
    file's path, exactly as it is, or, when the path cannot be shown exactly or makes the
    line longer than `limit`, the item ID and the learn skill's `edit ID` command, which
    prints the skill."""
    name = one_line(item.name, NAME_LIMIT).replace("`", "")
    desc = one_line(item.description, TEXT_LIMIT)
    line = "- `%s`" % name + (": " + desc if desc else "")
    if not skills_dir:
        return line
    path = "%s/%s/SKILL.md" % (skills_dir, item.id)
    read = " (when this matches the task, read `%s`)" % path
    if _literal(path) and (limit is None or len(line) + len(read) <= limit):
        return line + read
    item_id = one_line(item.id, NAME_LIMIT).replace("`", "")
    return line + (" (when this matches the task, print it with `edit %s` from "
                   "/claudalyst:learn)" % item_id)


def applies_here(item: Item, env_tag: str) -> bool:
    return not any(r.startswith("os:") and r != env_tag for r in item.requirements)


def fit(rules: List[Item], budget: int, marker_pending: bool = True,
        render: Callable[[Item], str] = render_rule) -> Tuple[List[Item], List[Item]]:
    """The longest prefix of the ordered rules whose lines fit `budget` characters.

    Lines are joined by newlines; the unconfirmed marker line precedes the first
    unconfirmed item when `marker_pending`. Returns (shown, hidden).
    """
    ordered = order_rules(rules)
    size = 0
    used = False
    count = 0
    for item in ordered:
        add = len(render(item))
        if item.status == "unconfirmed" and marker_pending and not used:
            add += len(UNCONFIRMED_LINE) + 1
            marker = True
        else:
            marker = False
        if count:
            add += 1
        if size + add > budget:
            break
        size += add
        used = used or marker
        count += 1
    return ordered[:count], ordered[count:]


def _lines(items: List[Item], render: Callable[[Item], str], marker_pending: bool
           ) -> Tuple[List[str], bool]:
    lines = []  # type: List[str]
    for item in items:
        if item.status == "unconfirmed" and marker_pending:
            lines.append(UNCONFIRMED_LINE)
            marker_pending = False
        lines.append(render(item))
    return lines, marker_pending


def _live(items: List[Item], env_tag: str) -> List[Item]:
    """Live items that apply here and have something to show."""
    out = []
    for i in items:
        if i.status not in LIVE or not applies_here(i, env_tag):
            continue
        shown = i.name if i.kind == "skill" else i.text
        if one_line(shown, TEXT_LIMIT).replace("`", "").strip():
            out.append(i)
    return out


def section_budget(head: str, budget: int) -> int:
    """The characters left for a section's lines once `head` and its newline take their part
    of `budget`."""
    return budget - len(head) - 1


def _section(head: str, items: List[Item], budget: int, marker_pending: bool,
             render: Callable[[Item], str]
             ) -> Tuple[str, List[Item], List[Item], bool]:
    """(text, shown, hidden, marker_pending); empty text when nothing fits."""
    shown, hidden = fit(items, section_budget(head, budget), marker_pending, render)
    if not shown:
        return "", [], hidden, marker_pending
    lines, marker_pending = _lines(shown, render, marker_pending)
    return "\n".join([head] + lines), shown, hidden, marker_pending


def _skill_lines(skills: List[Item], skills_dir: str, budget: int, marker_pending: bool
                 ) -> Dict[str, str]:
    """Each skill's index line, keyed by ID, in the order `fit` takes them: a line gets the
    room the section has left once the lines before it, the newline before it and, for the
    first unconfirmed skill, the marker line are counted, so a skill shows the shorter form
    rather than being left out when only that fits."""
    lines = {}  # type: Dict[str, str]
    size = 0
    for n, item in enumerate(order_rules(skills)):
        extra = 1 if n else 0
        if item.status == "unconfirmed" and marker_pending:
            extra += len(UNCONFIRMED_LINE) + 1
            marker_pending = False
        lines[item.id] = render_skill(item, skills_dir, budget - size - extra)
        size += extra + len(lines[item.id])
    return lines


def session_context(user_rules: List[Item], repo_rules: List[Item], cfg: Config,
                    notice: Optional[str], skill_index: Optional[List[Item]] = None,
                    *, env_tag: str, repo_id: str, skills_dir: str = "",
                    skill_names: Optional[Dict[str, str]] = None,
                    members: Optional[List[MemberContext]] = None) -> ContextResult:
    """The text printed at session start. `skill_index` lists the skills that could not be
    written into the repository; `skills_dir` is the folder, as shown to the session, that
    holds each one's copy as `<id>/SKILL.md`. `skill_names` maps the name of each skill written
    into the repository to its folder name, which a rule tied to that skill shows.

    `members`, for a workspace session, adds a section for each repository inside the workspace
    after the session's own, within the repository budget each and the overall cap. An item
    already shown, or listed for an earlier repository, is not repeated. A repository whose
    own budget, not the cap, left items out is reported in `over_budget`."""
    result = ContextResult()
    parts = []  # type: List[str]
    total = 0

    def room() -> int:
        return OUTPUT_CAP - total - (len(_SEPARATOR) if parts else 0)

    def add(text: str) -> None:
        nonlocal total
        total += len(text) + (len(_SEPARATOR) if parts else 0)
        parts.append(text)

    line = one_line(notice, NOTICE_LIMIT)
    if line:
        add(NOTICE_PREFIX + line)

    user = _live(user_rules, env_tag)
    user_ids = {i.id for i in user}
    repo = [i for i in _live(repo_rules, env_tag) if i.id not in user_ids]
    skills = _live(skill_index or [], env_tag)
    marker_pending = True

    def render(item: Item) -> str:
        return render_rule(item, skill_names)

    text, _shown, hidden, marker_pending = _section(
        USER_HEAD, user, min(cfg.user_rule_budget, room()), marker_pending, render)
    if text:
        add(text)
    if hidden:
        result.over_budget.add("user")
        result.not_shown.extend(i.id for i in hidden)

    budget = min(cfg.repo_rule_budget, room())
    text, _shown, hidden, marker_pending = _section(
        REPO_HEAD, repo, budget, marker_pending, render)
    repo_hidden = list(hidden)
    used = len(text)
    left = budget - used - (len(_SEPARATOR) if used else 0)
    skill_lines = _skill_lines(skills, skills_dir, left - len(SKILL_HEAD) - 1, marker_pending)
    skill_text, _shown, skill_hidden, marker_pending = _section(
        SKILL_HEAD, skills, left, marker_pending, lambda item: skill_lines[item.id])
    repo_hidden.extend(skill_hidden)
    if text and skill_text:
        text += _SEPARATOR + skill_text
    elif skill_text:
        text = skill_text
    if text:
        add(text)
    if repo_hidden:
        result.over_budget.add(repo_id)
        result.not_shown.extend(i.id for i in repo_hidden)

    listed = user_ids | {i.id for i in repo} | {i.id for i in skills}
    for member in members or ():
        rules_head, skills_head = member_heads(member.label)
        own_rules = [i for i in _live(member.rules, env_tag) if i.id not in listed]
        own_skills = [i for i in _live(member.skills, env_tag) if i.id not in listed]
        listed |= {i.id for i in own_rules} | {i.id for i in own_skills}
        if not own_rules and not own_skills:
            continue
        budget = min(cfg.repo_rule_budget, room())
        text, _shown, hidden, marker_pending = _section(
            rules_head, own_rules, budget, marker_pending, render_rule)
        member_hidden = list(hidden)
        used = len(text)
        left = budget - used - (len(_SEPARATOR) if used else 0)
        skill_lines = _skill_lines(own_skills, skills_dir, left - len(skills_head) - 1,
                                   marker_pending)
        skill_text, _shown, skill_hidden, marker_pending = _section(
            skills_head, own_skills, left, marker_pending, lambda item: skill_lines[item.id])
        member_hidden.extend(skill_hidden)
        text = _SEPARATOR.join(t for t in (text, skill_text) if t)
        if text:
            add(text)
        if member_hidden:
            if budget == cfg.repo_rule_budget:
                result.over_budget.add(member.repo_id)
            result.not_shown.extend(i.id for i in member_hidden)

    result.text = _SEPARATOR.join(parts)
    return result
