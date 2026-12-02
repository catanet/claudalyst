"""Code checks on model output: candidate provenance, and rule and skill operations.

Verdict and drop reasons are short fixed codes. They are logged and sent back to the model as
feedback, so they never carry text taken from a candidate or an operation.
"""

import dataclasses
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import items
from .condense import quote_form
from .operations import (Candidate, CreateRule, CreateSkill, Operation, PatchRule, PatchSkill,
                         RetireRule, Share, Unshare)
from .scrub import find_secret, has_home_path
from .skillfile import UNCONFIRMED_LINE, safe_relative_path

TITLE_MAX = 160
TITLE_MAX_WORDS = 16
RULE_MAX = 200
WHY_MAX = 160


def one_sentence(text: str) -> bool:
    prose = re.sub(r"`[^`]*`", "", text)
    for match in re.finditer(r"([.!?])\s+(?=[A-Z])", prose):
        if match[1] == "." and re.search(r"(?:\b(?:e\.g|i\.e|etc|vs)|\b[A-Z])$", prose[:match.start()]):
            continue
        return False
    return True


def format_warnings(title: str, text: str, why: str) -> List[str]:
    return [reason for invalid, reason in (
        (title_too_long(title), "title-too-long"), (len(text) > RULE_MAX, "rule-too-long"),
        (len(why) > WHY_MAX, "why-too-long"), (not one_sentence(text), "not-one-sentence"))
            if invalid]


RULE_MAX_WORDS = 25
SKILL_MAX_WORDS = 500
DESCRIPTION_MAX = 300
NAME_MAX = 64
QUOTE_MIN = 20
QUOTE_MAX = 200
RULE_MAX_CHARS = 300
WHY_MAX_CHARS = 200
MAX_FILES = 10
# The write schema's limits for a created skill; a patched skill must stay within them too.
BODY_MAX_CHARS = 12000
FILE_MAX_CHARS = 12000
N_TESTS = 3
SKILL_SECTIONS = ("when to use", "steps", "pitfalls", "verification")
DESCRIPTION_START = "Use when"

# The candidate types whose quote the provenance check verifies.
QUOTED_TYPES = ("correction", "skill_feedback")
_TARGET_TYPES = ("skill_feedback", "shared_skill")
_CANDIDATE_REF = re.compile(r"\Acandidate:(0|[1-9][0-9]{0,5})\Z")
_NAME = re.compile(r"\A[a-z][a-z0-9]*(-[a-z0-9]+)*\Z")
_DIGIT_RUN = re.compile(r"[0-9]{2}")
_HEADING = re.compile(r"##[ \t]+(.+?)[ \t]*\Z")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")


@dataclass
class Dropped:
    index: int
    reason: str


@dataclass
class OpContext:
    """What the checks of one operation read.

    `session_write` is true for operations a session's writer proposed (the pipeline): a
    content change to an item that also lives in another repository is then accepted only
    from the item's origin repository. Merges and saves from the command line leave it false.
    """

    conn: Any
    repo_id: str
    tags: List[str]
    env_tag: str
    in_scope: Dict[str, items.Item]
    offered: Set[str]
    loaded_learned: Set[str]
    home: str
    prefix: str
    max_skills: int
    session_write: bool = False


@dataclass
class Verdict:
    ok: bool
    reason: Optional[str] = None
    form: bool = False
    warnings: List[str] = dataclasses.field(default_factory=list)


def quote_found(quote: str, user_lines: Mapping[int, str], cited: Sequence[int]) -> bool:
    """True when the quote lies inside the typed text of one cited user line.

    Both sides are compared in `quote_form`. The quote must hold a letter or digit, so a run of
    punctuation or whitespace never counts. The raw quote and its `quote_form` must each be at
    most QUOTE_MAX characters, and the `quote_form` at least QUOTE_MIN.
    """
    if not isinstance(quote, str) or len(quote) > QUOTE_MAX:
        return False
    wanted = quote_form(quote)
    if not QUOTE_MIN <= len(wanted) <= QUOTE_MAX or not any(c.isalnum() for c in wanted):
        return False
    for n in cited:
        line = user_lines.get(n)
        if line and wanted in quote_form(line):
            return True
    return False


def _candidate_problem(c: Candidate, user_lines: Mapping[int, str]) -> Optional[str]:
    if c.type not in QUOTED_TYPES + _TARGET_TYPES + ("procedure",):
        return "unknown-type"
    if not c.evidence:
        return "no-evidence"
    ev = c.evidence
    if (any(type(n) is not int for n in ev) or len(set(ev)) != len(ev)
            or any(n not in user_lines for n in ev)):
        return "bad-evidence"
    if c.type in _TARGET_TYPES and not c.target:
        return "no-target"
    if c.type in QUOTED_TYPES:
        if not c.quote:
            return "no-quote"
        if not quote_found(c.quote, user_lines, c.evidence):
            return "quote-not-found"
    return None


def check_candidates(cands: List[Candidate], user_lines: Mapping[int, str],
                     cap: int) -> Tuple[List[Candidate], List[Dropped]]:
    """The candidates that pass provenance, at most `cap` in order, and every drop with a reason."""
    cap = max(cap, 0)
    kept = []  # type: List[Candidate]
    dropped = []  # type: List[Dropped]
    for index, c in enumerate(cands):
        problem = _candidate_problem(c, user_lines)
        if problem is None and len(kept) >= cap:
            problem = "over-cap"
        if problem is None:
            kept.append(c)
        else:
            dropped.append(Dropped(index, problem))
    return kept, dropped


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            yield from _strings(getattr(value, f.name))
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for v in value:
            yield from _strings(v)


def _folded(text: str) -> str:
    """NFKC with format characters removed."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if unicodedata.category(c) != "Cf")


def _words(text: str) -> int:
    """Words after NFKC, with every format character (such as a zero-width space) as a break."""
    spaced = "".join(" " if unicodedata.category(c) == "Cf" else c
                     for c in unicodedata.normalize("NFKC", text))
    return len(spaced.split())


def title_too_long(title: str) -> bool:
    return len(title) > TITLE_MAX or _words(title) > TITLE_MAX_WORDS


def title_is_prefix(title: str, source: str) -> bool:
    words = re.findall(r"\w+", title.casefold())
    return bool(words) and words == re.findall(r"\w+", source.casefold())[:len(words)]


def scan_problem(text: str, home: str) -> Optional[str]:
    """"secret" or "home-path" when the text holds one, as written or folded; else None."""
    for view in (text, _folded(text)):
        if find_secret(view) is not None:
            return "secret"
        if has_home_path(view, home):
            return "home-path"
    return None


def item_scan_problem(item: items.Item, home: str) -> Optional[str]:
    """"secret" or "home-path" when any text of the complete item holds one, else None.

    Every text field is scanned whole, as written and folded: a rule's text and why, a skill's
    name, description and body, and every supporting file's name and content. This is the one
    scan of a resulting item for automatic writes, merges and saves from the command line.
    """
    if has_line_break(item.title):
        return "bad-text"
    texts = [item.title, item.text, item.why, item.name, item.description, item.body]
    for name, content in sorted(item.files.items()):
        texts += [name, content]
    for text in texts:
        problem = scan_problem(text, home) if text else None
        if problem is not None:
            return problem
    return None


def _live_rule(ctx: OpContext, item_id: str) -> Optional[items.Item]:
    item = ctx.in_scope.get(item_id)
    if item is None or item.kind != "rule" or item.status not in items.LIVE:
        return None
    return item


def _live_skill(ctx: OpContext, item_id: str) -> Optional[items.Item]:
    """A live skill that Claudalyst created and that is in scope: the only kind it patches."""
    item = ctx.in_scope.get(item_id)
    if (item is None or item.kind != "skill" or item.status not in items.LIVE
            or not item.created_by_claudalyst):
        return None
    return item


def name_key(name: str) -> str:
    """A skill name as compared for collisions: its letters and digits as lower-case words."""
    folded = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(w for w in _NOT_ALNUM.split(folded) if w)


def name_taken(name: str, scope: Sequence[items.Item]) -> bool:
    """True when a live skill among `scope` has this name after normalization."""
    key = name_key(name)
    return any(i.kind == "skill" and i.status in items.LIVE and name_key(i.name) == key
               for i in scope)


def _name_problem(name: str, ctx: OpContext) -> Optional[str]:
    # The skill's own name is the prefix plus this name, and it must fit NAME_MAX.
    if (len(name) > NAME_MAX - len(ctx.prefix) or _NAME.match(name) is None
            or _DIGIT_RUN.search(name)
            or name.startswith(ctx.prefix)):
        return "bad-name"
    if name_taken(name, list(ctx.in_scope.values())):
        return "name-taken"
    if items.is_tombstoned(ctx.conn, "skill", name, ctx.repo_id):
        return "tombstoned"
    return None


def _files_problem(paths: Sequence[str]) -> Optional[Verdict]:
    """Why these names cannot be the supporting files of one skill folder, else None."""
    if len(paths) > MAX_FILES:
        return Verdict(False, "too-many-files", form=True)
    if not all(safe_relative_path(p) for p in paths):
        return Verdict(False, "bad-path")
    keys = [p.casefold() for p in paths]
    if len(set(keys)) != len(keys) or any(a != b and b.startswith(a + "/") for a in keys for b in keys):
        return Verdict(False, "bad-path")
    return None


def _says_when(description: str) -> bool:
    """True for one line that starts with "Use when" and goes on to say when, in more words."""
    rest = description[len(DESCRIPTION_START):]
    return (description.startswith(DESCRIPTION_START) and rest[:1].isspace()
            and len(description.splitlines()) == 1 and _words(description) > 2
            and any(c.isalnum() for c in rest))


def _headings(body: str) -> List[Tuple[str, int, int]]:
    """Each `## ` heading line outside a fenced code block: (its title, where the line starts,
    where it ends). A fence opens on a line of three or more backticks or tildes and closes on a
    line of at least as many of the same character and nothing else."""
    found = []  # type: List[Tuple[str, int, int]]
    fence = None  # type: Optional[str]
    start = 0
    for line in body.split("\n"):
        end = start + len(line)
        marker = _FENCE.match(line)
        if fence is None and marker is not None and not (
                marker.group(1)[0] == "`" and "`" in line[marker.end():]):
            fence = marker.group(1)
        elif fence is None:
            heading = _HEADING.match(line)
            if heading is not None:
                found.append((heading.group(1), start, end))
        elif (marker is not None and marker.group(1)[0] == fence[0]
              and len(marker.group(1)) >= len(fence) and not line[marker.end():].strip()):
            fence = None
        start = end + 1
    return found


def _sections_filled(body: str) -> bool:
    """True when the body's headings outside fenced code blocks are exactly the four sections,
    each with some content."""
    found = _headings(body)
    if tuple(title.strip().casefold() for title, _, _ in found) != SKILL_SECTIONS:
        return False
    ends = [line_start for _, line_start, _ in found[1:]] + [len(body)]
    return all(body[line_end:end].strip() for (_, _, line_end), end in zip(found, ends))


def occurs_once(text: str, old: str) -> bool:
    """True when `old` starts at exactly one position of `text`, overlapping matches counted."""
    first = text.find(old)
    return first >= 0 and text.find(old, first + 1) < 0


def once_in_either(first: str, second: str, old: str) -> bool:
    """True when `old` starts at exactly one position of the two texts together, overlapping
    matches counted."""
    return ((occurs_once(first, old) and old not in second)
            or (old not in first and occurs_once(second, old)))


def _starts_with_marker(body: str) -> bool:
    """True when the body opens with the line that marks an unconfirmed skill's file."""
    text = body.strip("\n")
    return text == UNCONFIRMED_LINE or text.startswith(UNCONFIRMED_LINE + "\n")


def check_skill_content(description: str, body: str,
                        files: Union[Sequence[str], Mapping[str, str]]) -> Optional[Verdict]:
    """The checks a skill passes whether it is created or patched; None when it passes.

    The description is one line that starts with "Use when" and says when in more than those
    two words; the body has exactly the four sections (headings inside a fenced code block do
    not count), each with content, and does not open with the line that marks an unconfirmed
    skill's file (`skillfile.UNCONFIRMED_LINE`, which rendering adds). `files` holds the
    supporting files' names, or maps names to contents, whose sizes are then checked too.
    Size failures (the description's characters, the body's words or characters, a file's
    characters, the number of files) are form failures, within the write schema's limits.
    """
    if not _says_when(description):
        return Verdict(False, "bad-description")
    if len(description) > DESCRIPTION_MAX:
        return Verdict(False, "too-long", form=True)
    if _starts_with_marker(body) or not _sections_filled(body):
        return Verdict(False, "bad-sections")
    if _words(body) > SKILL_MAX_WORDS or len(body) > BODY_MAX_CHARS:
        return Verdict(False, "too-long", form=True)
    if isinstance(files, Mapping) and any(len(c) > FILE_MAX_CHARS for c in files.values()):
        return Verdict(False, "too-long", form=True)
    return _files_problem(list(files))


def _check_create_skill(op: CreateSkill, ctx: OpContext) -> Verdict:
    if op.about != "repo":
        return Verdict(False, "not-repo")
    known = (set(ctx.tags) | {ctx.env_tag}) - {""}
    if any(tag not in known for tag in op.requirements):
        return Verdict(False, "unknown-tag")
    problem = _name_problem(op.name, ctx)
    if problem is not None:
        return Verdict(False, problem)
    tests = op.trigger_tests
    if (len(tests.should) != N_TESTS or len(tests.should_not) != N_TESTS
            or any(not t.strip() for t in tests.should + tests.should_not)):
        return Verdict(False, "bad-tests")
    if _live_skills(ctx) >= ctx.max_skills:
        return Verdict(False, "skill-cap")
    return check_skill_content(op.description, op.body, dict(op.files)) or Verdict(True)


def _shared_problem(target: items.Item, effect: str, ctx: OpContext) -> Optional[Verdict]:
    if may_change(target, ctx.repo_id, effect, ctx.session_write):
        return None
    return Verdict(False, "shared-elsewhere", form=True)


def _check_patch_skill(op: PatchSkill, ctx: OpContext) -> Verdict:
    target = _live_skill(ctx, op.id)
    if target is None:
        return Verdict(False, "no-target")
    problem = _shared_problem(target, op.effect, ctx)
    if problem is not None:
        return problem
    description, body, files = target.description, target.body, dict(target.files)
    if op.file is not None:
        if not safe_relative_path(op.file):
            return Verdict(False, "bad-path")
        if op.old:
            current = files.get(op.file)
            if current is None or op.old not in current:
                return Verdict(False, "old-mismatch")
            if not occurs_once(current, op.old):
                return Verdict(False, "old-ambiguous")
            files[op.file] = current.replace(op.old, op.new, 1)
        elif op.file in files:
            return Verdict(False, "old-mismatch")
        else:
            files[op.file] = op.new
    else:
        if not op.old or (op.old not in description and op.old not in body):
            return Verdict(False, "old-mismatch")
        if not once_in_either(description, body, op.old):
            return Verdict(False, "old-ambiguous")
        description = description.replace(op.old, op.new, 1)
        body = body.replace(op.old, op.new, 1)
    if (description, body, files) == (target.description, target.body, target.files):
        return Verdict(False, "no-change")
    result = dataclasses.replace(target, description=description, body=body, files=files)
    found = item_scan_problem(result, ctx.home)
    if found is not None:
        return Verdict(False, found)
    return check_skill_content(description, body, files) or Verdict(True)


def has_line_break(text: str) -> bool:
    """True when the text holds a character Python splits lines at."""
    return "".join(text.splitlines()) != text


def rule_tombstoned(conn: Any, text: str, repo_id: str, user_scope: bool) -> bool:
    """True when a rule of this text was removed where it would live: in this repository for
    a repository rule, in any repository (or everywhere) for a user-wide one."""
    return rule_tombstoned_in(conn, text, [repo_id], user_scope)


def rule_tombstoned_in(conn: Any, text: str, repos: Sequence[str], user_scope: bool) -> bool:
    """True when a rule of this text was removed in one of `repos` (or everywhere), or in any
    repository for a user-wide rule."""
    if user_scope:
        return items.is_tombstoned_anywhere(conn, "rule", text)
    return any(items.is_tombstoned(conn, "rule", text, r) for r in dict.fromkeys(repos))


def rule_text_problem(conn: Any, text: str, repos: Sequence[str],
                      user_scope: bool) -> Optional[Verdict]:
    """The checks a rule's complete text passes wherever it is written, else None: not empty,
    one line, within the word and character limits, and not tombstoned where it lives
    (`rule_tombstoned_in`)."""
    if not quote_form(text):
        return Verdict(False, "empty")
    if has_line_break(text):
        return Verdict(False, "bad-text", form=True)
    if _words(text) > RULE_MAX_WORDS or len(text) > RULE_MAX_CHARS:
        return Verdict(False, "too-long", form=True)
    if rule_tombstoned_in(conn, text, repos, user_scope):
        return Verdict(False, "tombstoned")
    return None


def _check_text(text: str, ctx: OpContext, user_scope: bool = False,
                repos: Sequence[str] = ()) -> Optional[Verdict]:
    return rule_text_problem(ctx.conn, text, [ctx.repo_id] + list(repos), user_scope)


def _live_skills(ctx: OpContext) -> int:
    """The live Claudalyst skills in scope: what the per-repository cap counts."""
    return sum(1 for i in ctx.in_scope.values()
               if i.kind == "skill" and i.status in items.LIVE and i.created_by_claudalyst)


def lives_elsewhere(item: items.Item, repo_id: str) -> bool:
    """True for an item that is not user-scoped and also lives in a repository other than this one.

    This repository may not retire or contradict such an item: its lesson is shared.
    """
    return not item.user_scope and any(r != repo_id for r in item.repos)


def may_change(item: items.Item, repo_id: str, effect: str, session_write: bool) -> bool:
    """Whether this repository may change the item's content with a patch of this effect.

    An item that also lives elsewhere is never contradicted from here, and a session's writer
    (`session_write`) changes it only from the item's origin repository. A session's writer
    changes a `user`-scoped item, or retires it (effect `contradicts`), only from its origin.
    """
    foreign = session_write and item.origin_repo != repo_id
    if item.user_scope:
        return not foreign
    if not lives_elsewhere(item, repo_id):
        return True
    return effect != "contradicts" and not foreign


def share_problem(conn: Any, item: items.Item, repo_id: str, scope: Sequence[items.Item],
                  max_skills: int) -> Optional[str]:
    """Why the item cannot be shared into the repository whose live items are `scope`, else None.

    It must be live and not user-scoped; neither it nor its lesson (a rule's text, a skill's
    name, as `items.is_tombstoned` compares them) may have been removed from the repository; a
    skill's name must be free there; and a Claudalyst skill needs room under `max_skills`.
    """
    if item.status not in items.LIVE or item.user_scope:
        return "no-target"
    if (any(t.item_id == item.id for t in items.tombstones_for(conn, repo_id))
            or items.is_tombstoned(conn, item.kind, items.key_of(item), repo_id)):
        return "tombstoned"
    if item.kind == "skill" and name_taken(item.name, scope):
        return "name-taken"
    live = sum(1 for i in scope
               if i.kind == "skill" and i.status in items.LIVE and i.created_by_claudalyst)
    if item.kind == "skill" and item.created_by_claudalyst and live >= max_skills:
        return "skill-cap"
    return None


def _check_share(op: Share, ctx: OpContext) -> Verdict:
    if op.id not in ctx.offered or op.id in ctx.in_scope:
        return Verdict(False, "not-offered")
    item = items.get(ctx.conn, op.id)
    if item is None:
        return Verdict(False, "no-target")
    problem = share_problem(ctx.conn, item, ctx.repo_id, list(ctx.in_scope.values()),
                            ctx.max_skills)
    return Verdict(False, problem) if problem is not None else Verdict(True)


def _check_unshare(op: Unshare, ctx: OpContext) -> Verdict:
    item = ctx.in_scope.get(op.id)
    if item is None or item.status not in items.LIVE:
        return Verdict(False, "no-target")
    if item.user_scope:
        return Verdict(True)
    if ctx.repo_id not in item.repos:
        return Verdict(False, "no-target")
    if len(set(item.repos) - {ctx.repo_id}) == 0:
        return Verdict(False, "last-repo")
    return Verdict(True)


def check_operation(op: Operation, ctx: OpContext) -> Verdict:
    """The code checks for one operation: secrets, home paths, tags, targets and form.

    A `CreateSkill` needs a repository scope, known tags, a kebab-case name (at most 64
    characters together with the prefix, no run of two digits, not starting with the prefix,
    not equal after normalization to a live skill in scope, not tombstoned), a description of
    at most 300 characters on one line that starts with "Use when", a body with exactly the
    four sections
    (a body over the word limit is a form failure), three requests each for `should` and
    `should_not`, supporting files whose names pass `skillfile.safe_relative_path` and do not
    collide, and room under `max_skills`. A `PatchSkill` needs a live Claudalyst skill in scope;
    its `old` text starts at exactly one position of the description and body together, or of
    the named file (overlapping matches count, `occurs_once`) (an empty `old` adds a named file that does not exist), and the patched skill passes
    the same content checks.

    An item that is not user-scoped and also lives in another repository cannot be retired, nor
    patched with `effect` `contradicts`, from this one; with `ctx.session_write` no patch of it
    is accepted from a repository other than its origin, whatever its effect, and neither a
    patch nor a retirement of a `user`-scoped item is (`shared-elsewhere`, a form failure, so the
    rewrite can answer with an `unshare`, a covered skip or, for an item from another
    repository, a local rule).

    A `Share` needs an id that was offered (`ctx.offered`), is not already in scope, and passes
    `share_problem`. An `Unshare` needs a live item in scope that is `user`-scoped, or that lives
    in this repository and in at least one other.

    Secret and home-path scans run on each text field as written and folded, and on the whole
    item a patch results in (`item_scan_problem`). A rule's text is one line. A user-wide rule
    (a new one, or a patch of one) is checked against the rule tombstones of every repository,
    a new repository rule against those of this repository, and a patched one against those of
    this repository and of every repository it lives in. A `PatchRule` whose `old` text starts
    at exactly one position of the stored rule passes (absent: `old-mismatch`; repeated:
    `old-ambiguous`); the apply step replaces that single occurrence, and a patch that leaves
    the text unchanged is `no-change`. Words are counted after NFKC with each format character
    (such as a zero-width space) as a word break. Reasons are fixed codes.
    """
    for text in _strings(op):
        problem = scan_problem(text, ctx.home)
        if problem is not None:
            return Verdict(False, problem)
    if isinstance(op, CreateSkill):
        if has_line_break(op.title) or not op.title.strip() or title_too_long(op.title):
            return Verdict(False, "bad-title", form=True)
        if any(title_is_prefix(op.title, text) for text in (op.description, op.body)):
            return Verdict(False, "copied-title", form=True)
        return _check_create_skill(op, ctx)
    if isinstance(op, PatchSkill):
        return _check_patch_skill(op, ctx)
    if isinstance(op, Share):
        return _check_share(op, ctx)
    if isinstance(op, Unshare):
        return _check_unshare(op, ctx)
    known = (set(ctx.tags) | {ctx.env_tag}) - {""}
    if isinstance(op, (CreateRule, PatchRule)) and op.title is not None:
        if not op.title.strip() or has_line_break(op.title):
            return Verdict(False, "bad-title", form=True)
    if isinstance(op, CreateRule):
        if not op.description.strip() or has_line_break(op.description) or len(op.description) > DESCRIPTION_MAX:
            return Verdict(False, "bad-description", form=True)
        if any(title_is_prefix(op.title, text) for text in (op.text, op.description)):
            return Verdict(False, "copied-title", form=True)
        if any(tag not in known for tag in op.requirements):
            return Verdict(False, "unknown-tag")
        if not op.why.strip():
            return Verdict(False, "empty")
        if len(op.why) > WHY_MAX_CHARS:
            return Verdict(False, "too-long", form=True)
        if op.tied_to is not None and op.about != "repo":
            return Verdict(False, "tied-not-repo")
        user_scope = op.about == "user" and op.tied_to is None
        if user_scope and items.stack_bound(op.requirements):
            return Verdict(False, "user-stack", form=True)  # a rule about a stack is `repo`
        hard = _check_text(op.text, ctx, user_scope)
        warnings = format_warnings(op.title, op.text, op.why)
        return hard or (Verdict(False, warnings[0], form=True) if warnings else Verdict(True))
    if isinstance(op, PatchRule):
        if op.title is not None and title_too_long(op.title):
            return Verdict(False, "title-too-long", form=True)
        target = _live_rule(ctx, op.id)
        if target is None:
            return Verdict(False, "no-target")
        problem = _shared_problem(target, op.effect, ctx)
        if problem is not None:
            return problem
        if not op.old or op.old not in target.text:
            return Verdict(False, "old-mismatch")
        if not occurs_once(target.text, op.old):
            return Verdict(False, "old-ambiguous")
        result = target.text.replace(op.old, op.new, 1)
        if result == target.text:
            return Verdict(False, "no-change")
        found = item_scan_problem(dataclasses.replace(target, text=result), ctx.home)
        if found is not None:
            return Verdict(False, found)
        return _check_text(result, ctx, target.user_scope, target.repos) or Verdict(True)
    if isinstance(op, RetireRule):
        retired = _live_rule(ctx, op.id)
        if retired is None:
            return Verdict(False, "no-target")
        if not may_change(retired, ctx.repo_id, "contradicts", ctx.session_write):
            return Verdict(False, "shared-elsewhere", form=True)
        ref = op.replaced_by
        if ref is not None and not _CANDIDATE_REF.match(ref):
            if ref == op.id or _live_rule(ctx, ref) is None:
                return Verdict(False, "bad-replacement")
        return Verdict(True)
    return Verdict(False, "unsupported")
