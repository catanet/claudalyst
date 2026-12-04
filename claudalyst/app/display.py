"""Terminal cell layout for menu rows and the status bar."""
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence

BRAND_INK = "#f5f5f5"  # the mark and the name in the header, the README's white
BAR_PAPER = "#2a1519"  # the header's and status bar's background
STATE_STYLES = {"Confirmed": "good", "Removed": "muted", "Done": "good", "Running": "accent",
                "Failed": "bad", "Dropped": "bad", "Lost": "bad"}


def clean(text: str) -> str:
    return "".join(ch for ch in text.expandtabs() if ch == "\n" or unicodedata.category(ch)[0] != "C")


def ago(at: Optional[float], now: Optional[float] = None) -> str:
    """A short relative time: "just now", "5m ago", "3h ago", "2d ago", then the date."""
    if at is None:
        return ""
    seconds = (time.time() if now is None else now) - at
    if seconds < 45:
        return "just now"
    if seconds < 3600:
        return "%dm ago" % max(1, round(seconds / 60))
    if seconds < 86400:
        return "%dh ago" % (seconds // 3600)
    if seconds < 7 * 86400:
        return "%dd ago" % (seconds // 86400)
    try:
        return datetime.fromtimestamp(at).strftime("%b %d")
    except (OverflowError, OSError, ValueError):
        return ""


def age(days: int) -> str:
    if days <= 0:
        return "today"
    if days < 14:
        return "%dd" % days
    if days < 60:
        return "%dw" % (days // 7)
    return "%dmo" % (days // 30)


def took(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    if seconds < 0.1:
        return "<0.1s"
    if seconds < 60:
        return "%.1fs" % seconds
    return "%dm %02ds" % (seconds // 60, seconds % 60)


def size_text(count: int) -> str:
    for unit, step in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if count >= step:
            return "%.1f %s" % (count / step, unit)
    return "%d bytes" % count


def plain_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    """Aligned columns for piped output; the last column is never padded."""
    data = [[clean(str(v)).replace("\n", " ") for v in row] for row in [headers, *rows]]
    sizes = [max(width(row[i]) for row in data) for i in range(len(headers))]
    return ["  ".join(v + " " * (sizes[i] - width(v)) if i < len(row) - 1 else v
                      for i, v in enumerate(row)).rstrip() for row in data]


def width(text: str) -> int:
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF"
               else 1 for ch in text)


def cell(value, size, pad=False):
    value = clean(str(value)).replace("\n", " ")
    if size <= 0:
        return ""
    if width(value) > size:
        used = 0
        for i, ch in enumerate(value):
            used += width(ch)
            if used > size - 1:
                value = value[:i] + "…"
                break
    return value + (" " * (size - width(value)) if pad else "")


TAGS = {"new": ("New", "accent"), "changed": ("Changed", "scope")}  # `data.ItemRow.seen`
TAG_COLUMNS = 7
TAG_AT = 50  # narrower rows mark a tagged learning with a dot before its title instead


def learning_cells(row, available):
    """Keep title space as columns disappear on smaller terminals. A learning new or changed since
    the person last saw it shows its tag after the title, or a dot before it when narrow."""
    header = row is None
    state = "State" if header else row.state.capitalize()
    scope = "Scope" if header else {"everywhere": "Everywhere", "this repository": "This repo"}.get(
        row.scope, row.scope)  # a workspace repository shows its folder
    when = "Age" if header else age(row.age_days)
    tag, tag_style = ("", "muted") if header else TAGS.get(row.seen, ("", "muted"))
    columns = []
    if available >= TAG_AT:
        columns.append((tag, TAG_COLUMNS, tag_style))
    if available >= 34:
        columns.append((state, 11, STATE_STYLES.get(state, "warm")))
    if available >= 54:
        columns.append((scope, 10, "scope"))
    if available >= 43:
        columns.append((when, 5, "muted"))
    title_size = max(1, available - sum(size + 2 for _, size, _ in columns))
    title = "Title" if header else ("• " if tag and available < TAG_AT else "") + row.title
    columns.insert(0, (title, title_size, "title"))
    tokens = []
    for i, (value, size, style) in enumerate(columns):
        if i:
            tokens.append(("", "  "))
        tokens.append(("class:" + ("columns" if header else style), cell(value, size, pad=True)))
    return tokens


@dataclass(frozen=True)
class Column:
    title: str
    style: str
    size: int = 0
    show_at: int = 0


def table_cells(columns, values, available):
    """Lay out the flexible column (the first with no size) and the fixed columns that fit.
    A value may be a (text, style) pair to override its column's style for that row."""
    header = values is None
    if header:
        values = [column.title for column in columns]
    flex = next(i for i, column in enumerate(columns) if not column.size)
    visible = [(i, column, value) for i, (column, value) in enumerate(zip(columns, values))
               if i == flex or available >= column.show_at]
    sizes = {i: min(column.size, max(6, available * 2 // 5)) for i, column, _ in visible if i != flex}
    sizes[flex] = max(1, available - sum(size + 2 for size in sizes.values()))
    tokens = []
    for i, column, value in visible:
        style = column.style
        if isinstance(value, tuple):
            value, style = value
        if tokens:
            tokens.append(("", "  "))
        tokens.append(("class:" + ("columns" if header else style), cell(value, sizes[i], pad=True)))
    return tokens


# The README mark (assets/hero-dark.svg): an open loop around a red point, its gap on the right.
# Braille gives each cell 2x4 dots, enough for a round loop at three rows; these cells are the
# SVG's loop (radius 92, stroke 32) sampled on that grid. The point takes the middle cell.
MARK = ("⢀⡴⠛⠛⠛⢦ ", "⣿⡁     ", "⠈⠳⣤⣤⣤⠞ ")
MARK_COLUMNS = 7


def mark_row(row: int):
    line = MARK[row]
    if row != 1:
        return [("class:mark", line)]
    middle = MARK_COLUMNS // 2
    return [("class:mark", line[:middle]), ("class:brand-point", "●"), ("class:mark", line[middle + 1:])]


def header(home, columns, rows):
    """Render the open loop and center point from the README in terminal cells: the name and the
    status beside the top row, the installed version (muted) beside the middle one and the
    repository beside the bottom one. A narrow header puts the version after the name, only
    when the status still fits; an unknown version is never shown."""
    running = home["running"]
    phase = "Paused" if home["paused"] else "%d running" % running if running else "Learning on"
    status_style = "class:warm" if home["paused"] or running else "class:good"
    version = home.get("version", "")
    version = "" if version == "unknown" else version  # an unreadable manifest shows nothing
    compact = columns < 48 or rows < 20
    if compact:
        mark = cell("  Ͼ", columns)
        name = cell("  Claudalyst", columns - width(mark))
        tokens = [("class:brand-point", mark), ("class:brand", name)]
        if version and width(mark + name + " " + version + "  " + phase) <= columns:
            tokens.append(("class:muted", " " + version))  # only when the status still fits
        room = columns - sum(width(text) for _, text in tokens)
        tokens.append((status_style, cell("  " + phase, room)))
        if rows >= 12:
            tokens.extend([("", "\n"), ("class:bar", cell("     " + home["repository"], columns))])
        return tokens
    lead = 2 + MARK_COLUMNS
    name = "  Claudalyst"
    status = "  " + phase + "  "
    space = max(0, columns - lead - width(name + status))
    shown = [("class:muted", "  " + cell(version, columns - lead - 4))] if version else []
    return [("", "  "), *mark_row(0), ("class:brand", name), ("", " " * space),
            (status_style, status), ("", "\n"),
            ("", "  "), *mark_row(1), *shown, ("", "\n"),
            ("", "  "), *mark_row(2), ("class:bar", "  " + cell(home["repository"], columns - lead - 4))]


def band_label(label, columns):
    title = "  " + label + "  "
    return [("class:heading", cell(title, columns)), ("class:rule", "─" * max(0, columns - width(title) - 2))]


def section(title, caption, columns):
    title = cell(title, columns - 4)
    tokens = [("class:heading", "  " + title)]
    if caption:
        remaining = columns - width(title) - 4
        if width(caption) + 3 <= remaining:
            tokens.extend([("", " " * (remaining - width(caption))), ("class:accent", caption)])
        else:
            fields = caption.split("  ·  ")
            if columns < 45:
                fields = [s.removeprefix("Filter: ").removeprefix("Sort: ") for s in fields]
            if len(fields) >= 3 and fields[2].startswith("Page ") and width(fields[2]) + 3 <= remaining:
                page = fields.pop(2)
                tokens.extend([("", " " * (remaining - width(page))), ("class:accent", page)])
            text = ""
            for value in fields:
                candidate = text + "  ·  " + value if text else value
                if text and width(candidate) > columns - 4:
                    tokens.append(("class:accent", "\n  " + text))
                    text = cell(value, columns - 4)
                else:
                    text = cell(candidate, columns - 4)
            tokens.append(("class:accent", "\n  " + text))
    return tokens


def filter_panel(groups, cursor, columns):
    """The Browse filters: one column per facet, or the facets stacked when the terminal is
    narrow. Each choice shows its radio mark, its label and how many learnings it would show;
    `cursor` is the focused (group, choice)."""
    tokens = band_label("Filters", columns)
    digits = max([3] + [len(str(count)) for _, _, choices in groups for _, _, count, _ in choices])
    sizes = [(max(width(label) for _, label, _, _ in choices), digits) for _, _, choices in groups]  # steady columns
    spans = [2 + label + 2 + count for label, count in sizes]

    def choice(g, r):
        value, label, count, current = groups[g][2][r]
        focused = (g, r) == cursor
        lead = "class:cursor-line " if focused else ""
        label_style = "class:title" if count or current else "class:muted"
        return [(lead + ("class:accent" if current else "class:muted"), "● " if current else "○ "),
                (lead + label_style + (" bold" if current else ""), cell(label, sizes[g][0], pad=True) + "  "),
                (lead + "class:muted", str(count).rjust(sizes[g][1]))]

    if 2 + sum(spans) + 4 * (len(groups) - 1) <= columns:
        tokens.append(("", "\n  "))
        for g, (_, name, _) in enumerate(groups):
            tokens.append(("class:heading", cell(name, spans[g], pad=True) + ("    " if g < len(groups) - 1 else "")))
        for r in range(max(len(choices) for _, _, choices in groups)):
            tokens.append(("", "\n  "))
            for g, (_, _, choices) in enumerate(groups):
                tokens.extend(choice(g, r) if r < len(choices) else [("", " " * spans[g])])
                if g < len(groups) - 1:
                    tokens.append(("", "    "))
        return tokens
    for g, (_, name, choices) in enumerate(groups):
        tokens.append(("", "\n  "))
        tokens.append(("class:heading", cell(name, columns - 2)))
        for r in range(len(choices)):
            tokens.append(("", "\n    "))
            tokens.extend(choice(g, r))
    return tokens


def shortcuts(keys, columns, roomy=False):
    """Align the same screen's keys in columns above the status bar."""
    tokens = band_label("Keybindings", columns)
    count = max(1, min(3, (columns - 4) // 24))
    stride = max(1, (len(keys) + count - 1) // count)
    available = max(1, (columns - 4) // count)
    key_widths = [max(0, min(available - 4, max(width(key) + 2 for key, _ in keys[start:start + stride])))
                  for start in range(0, len(keys), stride)]
    if roomy:
        tokens.append(("", "\n"))
    for row in range(stride):
        tokens.append(("", "\n  "))
        for col in range(count):
            index = col * stride + row
            if index >= len(keys):
                break
            key, label = keys[index]
            key_width = key_widths[col]
            cap = cell(" " + key + " ", key_width)
            tokens.extend([("class:keycap", cap), ("", " " * max(0, key_width - width(cap))),
                           ("class:muted", " " + cell(label, available - key_width - 2, pad=True)),
                           ("", " ")])
    return tokens


def last_run(run) -> str:
    if not run:
        return "None yet"
    return "%s · %s" % (ago(run.get("started_at")) or run["started"], run["outcome"].capitalize())


def footer(home, limit, columns, roomy=False, compact=False):
    last = home["last_run"]
    if compact:
        counts = "%d learned  %d edits  %d wait  %d run" % (
            sum(home["learnings"].values()), home["proposals"], home["waiting"], home["running"])
        latest = last_run(last)
        budget = "  %d/%d left · Last " % (home["left"], limit)
        if width(budget) + width(latest) > columns:  # the last run's result stays in view
            budget = "  %d left · Last " % home["left"]
        return [("class:scope", "  " + cell(counts, columns - 2)), ("", "\n"),
                ("class:muted", cell(budget, columns)), ("class:title", cell(latest, columns - width(budget)))]
    fields = [
        ("Learnings", str(sum(home["learnings"].values())), "good"),
        ("Proposals", str(home["proposals"]), "scope"),
        ("Queue", "%d waiting / %d running" % (home["waiting"], home["running"]), "scope"),
        ("Hourly", "%d/%d left" % (home["left"], limit), "title"),
        ("Last run", last_run(last), "title"),
    ]
    tokens = band_label("Status", columns) + [("", "\n")] if roomy else []
    used = 0
    for label, value, style in fields:
        value = cell(value, columns - len(label) - 3)
        length = len(label) + 1 + width(value)
        if used and used + 5 + length > columns:
            tokens.append(("", "\n"))
            used = 0
        separator = "  │  " if used else "  "
        tokens.extend([("class:rule", separator), ("class:muted", label + " "), ("class:" + style, value)])
        used += len(separator) + length
    return tokens
