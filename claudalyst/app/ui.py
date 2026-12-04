"""Output and prompts for the terminal app. Only the interactive UI loads vendor code."""
import io
import os
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

from . import display
from .display import clean

Options = Sequence[Tuple[str, str, str]]
CANCEL = object()
BROWSE_KEYS = (("s", "sort", "Sort"), ("f", "filter", "Filter"),
               ("p", "polish", "Fill learning details"), ("[", "previous", "Previous page"), ("]", "next", "Next page"))
BROWSE_NAVIGATION = ("sort", "filter", "previous", "next")  # handled in place, without leaving Browse
PAGE_KEYS = (("pageup", "previous"), ("pagedown", "next"))  # aliases of [ and ]
KEY_NAMES: Dict[str, str] = {"[": "[ / PgUp", "]": "] / PgDn"}
REFRESH_KEY = ("c-r", "Ctrl+R")  # not R: letters ignore case, and r runs jobs on the queue screen


def cased(key: str) -> Tuple[str, ...]:
    """A letter shortcut with its capital, so Caps Lock never changes what a key does."""
    return (key, key.upper()) if len(key) == 1 and key.isalpha() and key.islower() else (key,)
# A lone Escape and the start of an arrow sequence share the same first byte. A sequence split
# across reads (slow terminals, SSH, WSL) must not read as Escape, so wait as long as vim does.
ESCAPE_DELAY = 0.1
# How often a live table (the queue) reloads its rows.
LIVE_REFRESH_S = 2.0


@dataclass
class Find:
    query: str = ""

    def matches(self, values):
        needle = self.query.strip().casefold()
        return not needle or any(needle in str(value).casefold() for value in values)


@dataclass
class Menu:
    options: Options
    rows: dict
    caption: str = ""
    markable: bool = False
    marked: dict = field(default_factory=dict)
    shortcut_actions: Tuple[str, ...] = ()
    find: Optional[Find] = None
    finding: bool = False
    filtering: bool = False  # the filter panel has focus
    drawn: Optional[Callable[[List[str]], None]] = None  # told the row keys on screen after a frame

    @property
    def inset(self):
        return 8 if self.marked else 4


@dataclass(frozen=True)
class Selection:
    rows: tuple
    focus: Optional[str]


class Canceled(Exception):
    pass


class Back(Canceled):
    pass


class NotInteractive(Canceled):
    pass


def color_depth(depth):
    """prompt_toolkit's own setting, else 24-bit color where the terminal says it has it;
    without this the theme and the mark are rounded to the 256-color palette."""
    chosen = depth.from_env()
    if chosen is None and (os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
                           or os.environ.get("WT_SESSION")):
        return depth.DEPTH_24_BIT
    return chosen


def choice_label(label: str, width: int) -> str:
    return display.cell(label, width)


class Ui:
    interactive = False
    measures = False  # whether Browse pages are measured to fit the screen before they are drawn
    in_workspace = False

    def __init__(self, stdin=sys.stdin, stdout=sys.stdout):
        self.stdin = stdin
        self.stdout = stdout

    @classmethod
    def for_streams(cls, stdin, stdout, env):
        if stdin.isatty() and stdout.isatty() and "CI" not in env:
            return InteractiveUi(stdin, stdout)
        return Ui(stdin, stdout)

    def line(self, text):
        print(clean(str(text)), file=self.stdout)

    @contextmanager
    def frame(self, title):
        self.line(title)
        yield

    def note(self, title, lines):
        if title:
            self.line(title)
        for line in lines:
            self.line(line)

    def diff(self, title, lines):
        self.note(title, lines)

    def table(self, headers, rows):
        for line in display.plain_table(headers, rows):
            self.line(line)

    def _ask(self, method, message, **kwargs) -> Any:
        raise NotInteractive()

    @contextmanager
    def workspace(self, ctx):
        yield

    def learning_menu(self, rows, actions, *, initial=None, caption="", markable=False, marked=None,
                      navigate=None, find=None, search=None, facets=None, drawn=None):
        while True:
            if caption:
                self.line(caption)
            tags = {"new": "New  ", "changed": "Changed  "}
            choices = [(r.id, "%s%s  %s  | %s, %dd" % (
                tags.get(r.seen, ""), r.state, r.title, r.scope, r.age_days), "") for r in rows]
            pick = self.select("Browse learnings", choices + actions, initial)
            if navigate is not None and isinstance(pick, tuple) and pick[0] == "filter":
                rows, actions, caption, markable = navigate("filter", facet=pick[1], value=pick[2])
                continue
            if navigate is None or pick not in BROWSE_NAVIGATION:
                return pick
            rows, actions, caption, markable = navigate(pick)

    def table_menu(self, message, columns, rows, actions, initial=None, shortcuts=(), *, find=None,
                   caption="", preview=None, refresh=None, live=False):
        choices = [(key, "  ".join(v[0] if isinstance(v, tuple) else v for v in values), "")
                   for key, values in rows]
        return self.select(message, choices + actions, initial)

    def acknowledge(self, title="Continue"):
        if self.in_workspace:
            self.select(title, [("back", "Back", "")])

    def select(self, message, options: Options, initial=None, *, shortcuts=()) -> str:
        return self._ask("select", message, options=options, default=initial, shortcuts=shortcuts)

    def confirm(self, message, default=False) -> bool:
        return self._ask("confirm", message, default=default)

    def text(self, message, initial="", validate: Optional[Callable] = None) -> str:
        return self._ask("text", message, default=clean(initial),
                         validate=lambda value: (validate(value) if validate else None) or True)

    def editor(self, text: str) -> str:
        if not self.interactive:
            raise NotInteractive()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "edit.txt"
            path.touch(mode=0o600)
            path.write_text(text, encoding="utf-8")
            cmd = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
            try:
                if subprocess.run([*cmd, str(path)]).returncode:
                    raise Canceled()
            except KeyboardInterrupt:
                raise Canceled() from None
            return path.read_text(encoding="utf-8")


class InteractiveUi(Ui):
    interactive = True
    measures = True

    def __init__(self, stdin=sys.stdin, stdout=sys.stdout):
        super().__init__(stdin, stdout)
        vendor = str(Path(__file__).resolve().parents[1] / "vendor")
        if vendor not in sys.path:
            sys.path.insert(0, vendor)
        self.transient = ()  # the help panel: pages are measured without it
        self.content = []
        self.ctx = None
        self.show_keys = False
        self.screen_output = None
        self.drawing_text = False
        self.last_frame: Optional[tuple] = None

    @contextmanager
    def workspace(self, ctx):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_input
        from prompt_toolkit.output.color_depth import ColorDepth
        from prompt_toolkit.output.vt100 import Vt100_Output

        class ScreenOutput(Vt100_Output):
            # The workspace owns the alternate buffer. Individual prompts only
            # reposition within it and may show a caret when drawing text input.
            def enter_alternate_screen(self):
                self.cursor_goto(1, 1)

            def quit_alternate_screen(self):
                pass

            def show_cursor(self):
                if self_ui.drawing_text:
                    super().show_cursor()

            def open_workspace(self):
                self.hide_cursor()
                super().enter_alternate_screen()
                self.flush()

            def close_workspace(self):
                self.enable_autowrap()
                self.reset_attributes()
                super().quit_alternate_screen()
                super().show_cursor()
                self.flush()

        self_ui = self
        output = cast(ScreenOutput, ScreenOutput.from_pty(self.stdout, term=os.environ.get("TERM"),
                                                          default_color_depth=color_depth(ColorDepth)))
        with create_app_session(input=create_input(stdin=self.stdin), output=output):
            output.open_workspace()
            self.screen_output = output
            self.ctx = ctx
            self.in_workspace = True
            try:
                yield
            finally:
                output.close_workspace()
                self.screen_output = None
                self.ctx = None
                self.in_workspace = False
                self.content.clear()
                self.show_keys = False
                self.last_frame = None

    @cached_property
    def questions(self):
        import questionary
        return questionary

    @cached_property
    def console(self):
        from rich.console import Console
        return Console(file=self.stdout, highlight=False)

    def line(self, text):
        if self.in_workspace:
            self.content.append(("title", clean(str(text))))
        else:
            self.console.print(clean(str(text)), markup=False, emoji=False)

    def note(self, title, lines):
        if self.in_workspace and title:
            if self.content:
                self.content.append(("muted", ""))
            self.content.append(("accent", clean(title)))
            title = ""
        super().note(title, lines)

    def diff(self, title, lines):
        if not self.in_workspace:
            return super().diff(title, lines)
        self.note(title, [])
        for line in lines:
            if line.startswith(("--- ", "+++ ", "@@")):
                role = "diff-meta"
            elif line.startswith("+"):
                role = "diff-add"
            elif line.startswith("-"):
                role = "diff-remove"
            else:
                role = "title"
            self.content.append((role, clean(line)))

    @contextmanager
    def frame(self, title):
        from rich.text import Text
        if not self.in_workspace:
            self.console.rule(Text(clean(title)), align="left", style="bright_red")
        yield

    def table(self, headers, rows):
        from rich.table import Table
        from rich.text import Text
        table = Table(header_style="bold bright_red", expand=False, box=None, padding=(0, 1))
        for header in headers:
            table.add_column(Text(clean(header)))
        for row in rows:
            table.add_row(*(Text(clean(cell)) for cell in row))
        if self.in_workspace:
            self.content.append(("title", table))
        else:
            self.console.print(table)

    @cached_property
    def theme(self):
        from prompt_toolkit.styles import Style
        # The README's palette: crimson and white on dark, with wine-tinted panels. Green and
        # yellow keep their meaning (done, waiting); everything else stays on the red spectrum.
        return Style.from_dict({
            "brand": display.BRAND_INK + " bold", "bar": "bg:%s #e7dcdd" % display.BAR_PAPER,
            "brand-point": "#e5484d bold", "mark": display.BRAND_INK,
            "help": "bg:#211014", "command-bar": "bg:#1b0c0f",
            "keycap": "bg:#5c1a24 #ffe4e6 bold", "rule": "#7d434b",
            "table-head": "bg:#2a1418",
            "accent": "#e5484d bold", "heading": "#fca5a5 bold",
            "title": "#f5f5f5", "muted": "#b3a6a8", "columns": "#fca5a5 bold",
            "good": "#b9dca2", "warm": "#fcd34d", "scope": "#fda4af", "bad": "#ff6b6b bold",
            "action": "#f87171", "cursor-line": "bg:#4a1820 bold nounderline",
            "key": "#fecdd3 bold", "footer": "bg:%s" % display.BAR_PAPER,
            "question": "#fca5a5 bold", "answer": "#fda4af bold", "qmark": "#e5484d",
            "diff-add": "#b9dca2", "diff-remove": "#fca5a5", "diff-meta": "#fda4af bold",
            "find": "bg:#311419 #f5f5f5", "preview": "#d9d0d1",
        })

    def learning_menu(self, rows, actions, *, initial=None, caption="", markable=False, marked=None,
                      navigate=None, find=None, search=None, facets=None, drawn=None):
        menu = self._learning_rows(rows, actions, caption, markable)
        menu.find, menu.drawn = find, drawn
        if marked is not None:
            menu.marked = marked
        return self._ask("select", "Browse learnings", menu=menu, cells=display.learning_cells,
                         shortcuts=BROWSE_KEYS, navigate=navigate, facets=facets,
                         search=(lambda anchor=None: self._learning_rows(*search(anchor))) if search else None,
                         default=initial if initial in menu.rows else None)

    @staticmethod
    def _learning_rows(rows, actions, caption, markable):
        return Menu([(r.id, r.title, "") for r in rows] + actions, {r.id: r for r in rows},
                    caption, markable, shortcut_actions=("sort", "filter"))

    def _choices(self, options):
        width = max(1, self.console.width - 6)
        # Questionary needs a cursor target even when Browse has an empty page.
        # The menu renderer uses options, so this placeholder stays invisible.
        if not options:
            return [self.questions.Choice("", value="")]
        return [self.questions.Choice(choice_label(label, width), value=key, description=clean(hint))
                for key, label, hint in options]

    def table_menu(self, message, columns, rows, actions, initial=None, shortcuts=(), *, find=None,
                   caption="", preview=None, refresh=None, live=False):
        def text(value):
            return value[0] if isinstance(value, tuple) else value

        def result(anchor=None):
            filtered = [(key, values) for key, values in rows
                        if find is None or find.matches((key, *map(text, values)))]
            searching = find is not None and bool(find.query)
            choices = [(key, text(values[0]), "") for key, values in filtered]
            if not searching:
                choices.extend(actions)
            label = "%d matches" % len(filtered) if searching else caption
            return Menu(choices, dict(filtered), label, find=find)

        menu = result()
        def reload_rows():
            nonlocal rows, actions, caption
            assert refresh is not None
            rows, actions, caption = refresh()
            return result()
        return self._ask("select", message, menu=menu,
                         cells=lambda values, width: display.table_cells(columns, values, width),
                         default=initial if initial in menu.rows else None, shortcuts=shortcuts,
                         search=result if find is not None else None, preview=preview,
                         refresh=reload_rows if refresh is not None else None, live=live)

    def _menu(self, app, menu, cells, bindings, navigate, shortcuts=()):
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout import Dimension, FormattedTextControl, Window
        from questionary.prompts.common import InquirerControl
        control = next(c for c in app.layout.find_all_controls() if isinstance(c, InquirerControl))

        @bindings.add("home", eager=True)
        def first(event):
            control.pointed_at = 0

        @bindings.add("end", eager=True)
        def last(event):
            control.pointed_at = max(0, len(menu.options) - 1)

        @bindings.add("enter", filter=Condition(lambda: not menu.options), eager=True)
        def ignore_empty(event):
            pass

        # Questionary moves on j and k; their capitals move too.
        for name, move in (("J", control.select_next), ("K", control.select_previous)):
            bindings.add(name, filter=Condition(lambda: bool(menu.options)), eager=True)(
                lambda event, move=move: move())

        def replace(replacement, selected, any_option=False):
            menu.options, menu.rows, menu.caption = replacement.options, replacement.rows, replacement.caption
            menu.markable = replacement.markable
            control.choices[:] = self._choices(menu.options)
            control.pointed_at = next(
                (i for i, choice in enumerate(control.choices)
                 if choice.value == selected and (any_option or selected in menu.rows)), 0)

        if navigate is not None:
            def refresh(event, action):
                selected = control.get_pointed_at().value
                try:
                    replacement = self._learning_rows(*navigate(action))
                except Exception as exc:
                    event.app.exit(exception=exc)
                    return
                replace(replacement, selected)
                event.app.invalidate()

            for key, action, _ in BROWSE_KEYS:
                if action not in BROWSE_NAVIGATION or action == "filter":  # f opens the filter panel
                    continue
                for name in cased(key):
                    bindings.add(name, filter=Condition(lambda value=action: self._available(menu, value)),
                                 eager=True)(lambda event, value=action: refresh(event, value))

            for key, action in PAGE_KEYS:
                @bindings.add(key, filter=Condition(lambda value=action: self._available(menu, value)), eager=True)
                def page_key(event, value=action):
                    refresh(event, value)

            @bindings.add("enter", filter=Condition(
                lambda: control.get_pointed_at().value in BROWSE_NAVIGATION), eager=True)
            def navigate_action(event):
                refresh(event, control.get_pointed_at().value)

            # A page holds what the screen shows: measured before each frame, so the first
            # frame and every resize page around the focused row.
            fitted: List[Optional[int]] = [None]

            def fit(current_app):
                for _ in range(3):  # the page count in the caption can change the lines around the list
                    lines = None if current_app.is_done else self._room(current_app, window)
                    if lines is None or lines == fitted[0]:
                        return
                    fitted[0] = lines
                    focus = control.get_pointed_at().value if control.choices else None
                    try:
                        replacement = self._learning_rows(*navigate("fit", lines=lines, focus=focus))
                    except Exception as exc:
                        current_app.exit(exception=exc)
                        return
                    replace(replacement, focus, any_option=True)
            app.before_render += fit

            row_focused = Condition(lambda: menu.markable and control.get_pointed_at().value in menu.rows)
            marked = Condition(lambda: bool(menu.marked))

            @bindings.add(" ", filter=row_focused, eager=True)
            def toggle_row(event):
                key = control.get_pointed_at().value
                if key in menu.marked:
                    del menu.marked[key]
                else:
                    menu.marked[key] = menu.rows[key]

            def toggle_page(event):
                if all(key in menu.marked for key in menu.rows):
                    for key in menu.rows:
                        menu.marked.pop(key)
                else:
                    for key, row in menu.rows.items():
                        menu.marked.setdefault(key, row)
            for name in cased("a"):
                bindings.add(name, filter=marked, eager=True)(toggle_page)

            @bindings.add("enter", filter=row_focused & marked, eager=True)
            def use_selection(event):
                focus = control.get_pointed_at().value
                event.app.exit(result=Selection(tuple(menu.marked.values()), focus))

        def lines():
            inset = menu.inset
            available = max(1, app.output.get_size().columns - inset - 1)
            options, rows = menu.options, menu.rows
            tokens = []
            # An action with a shortcut shows its key in a column before the label.
            keymap = {action: key for key, action, _ in shortcuts}
            slot = 3 if any(key in keymap for key, _, _ in options if key not in rows) else 0
            room = available - slot
            label_width = min(room // 2, max((display.width(label) for _, label, hint in options if hint), default=0))
            if not rows and cells is not None:
                empty = ("No matches. Esc clears the find." if menu.find and menu.find.query
                         else "No learnings match. Press f to change the filter." if "filter" in menu.shortcut_actions
                         else "Nothing here yet.")
                tokens.append(("class:muted", " " * inset + display.cell(empty, available)))
                if options:
                    tokens.append(("", "\n"))
            for index, (key, label, hint) in enumerate(options):
                if index:
                    tokens.append(("", "\n"))
                    if key not in rows and options[index - 1][0] in rows:
                        tokens.append(("class:muted", " " * inset + "─" * available + "\n"))
                active = index == control.pointed_at
                if active:
                    tokens.append(("[SetCursorPosition]", ""))
                tokens.append(("class:accent", "  › " if active else "    "))
                if inset == 8:
                    selected = key in menu.marked
                    mark = "[x] " if selected else "[ ] " if menu.marked and key in rows else "    "
                    tokens.append(("class:good" if selected else "class:muted", mark))
                if key in rows and cells is not None:
                    tokens.extend(cells(rows[key], available))
                else:
                    style = "class:muted" if key in ("back", "quit") else "class:action"
                    if slot:
                        tokens.append(("class:key", display.cell(keymap.get(key, ""), slot, pad=True)))
                    if hint and room >= 56:
                        gutter = "     "
                        tokens.extend([(style, display.cell(label, label_width, pad=True)), ("", gutter),
                                       ("class:muted", display.cell(hint, room - label_width - len(gutter)))])
                    else:
                        tokens.append((style, display.cell(label, room)))
            return tokens

        window = Window(FormattedTextControl(lines, focusable=True, show_cursor=False), cursorline=True,
                        height=Dimension(min=1))
        if menu.drawn is not None:
            # The rows on screen after each frame, those the cursor scrolled into view included,
            # told again whenever the rows are reloaded, as a reloaded row may carry a newer
            # change. Rows come first, one line each, so a visible line number is a row's index.
            reported: List[Optional[Tuple[dict, List[str]]]] = [None]

            def report(current_app):
                info = window.render_info
                if info is None or current_app.is_done:
                    return
                visible = menu.options[info.first_visible_line():info.last_visible_line() + 1]
                keys = [key for key, _, _ in visible if key in menu.rows]
                last = reported[0]
                if (last is None or last[0] is not menu.rows or last[1] != keys) and menu.drawn is not None:
                    reported[0] = (menu.rows, keys)
                    menu.drawn(keys)
            app.after_render += report
        return window, lambda: control.get_pointed_at().value, replace

    def _find_field(self, menu, bindings, search, focus, selected, replace):
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import BufferControl, ConditionalContainer, Window
        from prompt_toolkit.layout.processors import BeforeInput

        find = menu.find
        original_query = original_row = ""
        editing = KeyBindings()
        def changed(buffer):
            query = clean(buffer.text).replace("\n", " ")
            if query != find.query:
                find.query = query
                replace(search(), selected())

        buffer = Buffer(multiline=False, on_text_changed=changed)
        field = Window(BufferControl(buffer=buffer, key_bindings=editing,
                                     input_processors=[BeforeInput("  / Find   ", "class:accent")]),
                       height=1, style="class:find")

        @bindings.add("/", eager=True)
        def begin(event):
            nonlocal original_query, original_row
            original_query, original_row = find.query, selected()
            buffer.reset(Document(find.query, len(find.query)))
            menu.finding = True
            event.app.layout.focus(field)

        @bindings.add("escape", filter=Condition(lambda: bool(find.query) and not self.show_keys
                                                 and not menu.marked), eager=True)
        def clear(event):
            find.query = ""
            replace(search(selected()), selected())

        @editing.add("enter", eager=True)
        def apply(event):
            menu.finding = False
            event.app.layout.focus(focus)

        @editing.add("escape", eager=True)
        def cancel(event):
            if self.show_keys:
                self.show_keys = False
                return
            find.query = original_query
            replace(search(original_row), original_row)
            apply(event)

        @editing.add("f1", eager=True)
        def help_key(event):
            self.show_keys = not self.show_keys

        @editing.add("c-c", eager=True)
        def interrupt(event):
            event.app.exit(exception=Canceled())

        return ConditionalContainer(field, filter=Condition(lambda: menu.finding))

    def _filter_panel(self, app, menu, bindings, facets, navigate, focus, selected, replace):
        """The filter panel under the list: f opens it, arrows move, Space applies a choice
        while the panel stays open, Enter applies and closes, x clears, Esc or f closes."""
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, Window

        state = {"groups": [], "group": 0, "row": 0}
        keys = KeyBindings()

        def tokens():
            return display.filter_panel(state["groups"], (state["group"], state["row"]),
                                        app.output.get_size().columns)

        panel = Window(FormattedTextControl(tokens, focusable=True, show_cursor=False, key_bindings=keys),
                       style="class:help", height=lambda: 1 + sum(text.count("\n") for _, text in tokens()))

        def choices():
            return state["groups"][state["group"]][2]

        def apply(event, facet, value):
            row = selected()
            try:
                replacement = self._learning_rows(*navigate("filter", facet=facet, value=value))
                state["groups"] = facets()
            except Exception as exc:
                event.app.exit(exception=exc)
                return
            menu.marked.clear()  # marks belong to the list they were made in
            replace(replacement, row)

        def open_panel(event):
            state["groups"] = facets()
            state["group"] = 0
            state["row"] = next((i for i, (_, _, _, current) in enumerate(choices()) if current), 0)
            menu.filtering = True
            event.app.layout.focus(panel)

        def close(event):
            menu.filtering = False
            event.app.layout.focus(focus)

        def move(rows=0, groups=0):
            def step(event):
                state["group"] = max(0, min(len(state["groups"]) - 1, state["group"] + groups))
                state["row"] = max(0, min(len(choices()) - 1, state["row"] + rows))
            return step

        def use(event):
            value = choices()[state["row"]][0]
            apply(event, state["groups"][state["group"]][0], value)

        for name in cased("f"):
            bindings.add(name, eager=True)(open_panel)
            keys.add(name, eager=True)(close)
        for names, handler in ((("up", "k", "K"), move(rows=-1)), (("down", "j", "J"), move(rows=1)),
                               (("left", "h", "H", "s-tab"), move(groups=-1)),
                               (("right", "l", "L", "tab"), move(groups=1)),
                               ((" ",), use), (("escape",), close),
                               (("x", "X"), lambda event: apply(event, None, None))):
            for name in names:
                keys.add(name, eager=True)(handler)

        @keys.add("enter", eager=True)
        def use_and_close(event):
            use(event)
            close(event)

        @keys.add("c-c", eager=True)
        def interrupt(event):
            event.app.exit(exception=Canceled())

        return ConditionalContainer(panel, filter=Condition(lambda: menu.filtering))

    def _layout(self, app, method, message, menu, cells, home, bindings, live, shortcuts,
                navigate, search, preview, refresh, facets=None):
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout import ConditionalContainer, Dimension, FormattedTextControl, HSplit, Window
        from prompt_toolkit.layout.containers import Container
        from prompt_toolkit.renderer import Renderer
        from prompt_toolkit.styles import DummyStyleTransformation
        from rich.text import Text

        def width():
            return app.output.get_size().columns

        def band(tokens, style="", **kwargs):
            return Window(FormattedTextControl(tokens), style=style, dont_extend_height=True, **kwargs)

        def banner():
            size = app.output.get_size()
            return display.header(home, size.columns, size.rows)

        parts: List[Container] = [band(banner, "class:bar"),
                                  Window(height=lambda: int(app.output.get_size().rows >= 24))]
        if menu is not None:
            def heading():
                title = "%s  ·  %d selected" % (message, len(menu.marked)) if menu.marked else message
                return display.section(title, menu.caption, width())
            parts.append(band(heading, height=lambda: 1 + sum(s.count("\n") for _, s in heading())))
        page_hint = lambda: ""

        if self.content:
            # Render with the current width on resize. Keep long logs and evidence
            # scrollable without displacing either the actions or the status bar.
            cache = {}
            def body_lines():
                size = max(1, width() - 4)
                if size not in cache:
                    lines = []
                    for style, value in self.content:
                        obj = Text(value) if isinstance(value, str) else value
                        for segments in self.console.render_lines(obj, self.console.options.update(width=size), pad=False):
                            lines.append(("class:" + style, "  " + "".join(s.text for s in segments)))
                    cache.clear()
                    cache[size] = lines
                return cache[size]

            offset = 0
            def body_text():
                tokens = []
                for line in body_lines():
                    if tokens:
                        tokens.append(("", "\n"))
                    tokens.append(line)
                return tokens

            body = Window(FormattedTextControl(
                              body_text, get_cursor_position=lambda: Point(0, min(offset, max(0, len(body_lines()) - 1)))),
                          dont_extend_height=True,
                          get_vertical_scroll=lambda _: offset,
                          height=lambda: Dimension(max=max(1, app.output.get_size().rows // 2)))
            def scroll(direction):
                def move(event):
                    nonlocal offset
                    step = body.render_info.window_height if body.render_info else 1
                    offset = max(0, min(len(body_lines()) - 1, offset + direction * max(1, step - 1)))
                return move
            bindings.add("pageup", eager=True)(scroll(-1))
            bindings.add("pagedown", eager=True)(scroll(1))
            parts.append(body)

            def visible_range():
                info = body.render_info
                if info and info.window_height < len(body_lines()):
                    return "Lines %d-%d of %d" % (body.vertical_scroll + 1,
                                                  body.vertical_scroll + info.window_height, len(body_lines()))
                return ""
            page_hint = visible_range

        focus = app.layout.current_window
        if menu is not None:
            window, selected, replace = self._menu(app, menu, cells, bindings, navigate, shortcuts)
            if refresh is not None:
                @bindings.add(REFRESH_KEY[0], eager=True)
                def refresh_table(event):
                    from . import data
                    try:  # Home first: refresh() publishes the rows' details as it reads them
                        summary = data.home(self.ctx)
                        replacement = refresh()
                    except Exception as exc:
                        event.app.exit(exception=exc)
                        return
                    home.update(summary)
                    replace(replacement, selected(), any_option=True)
                if live:
                    last = [time.monotonic()]

                    def tick(current_app):
                        from . import data
                        if current_app.is_done or time.monotonic() - last[0] < LIVE_REFRESH_S:
                            return
                        last[0] = time.monotonic()
                        try:  # a busy store or a vanished job: keep the last view
                            summary = data.home(self.ctx)
                            replacement = refresh()
                        except Exception:
                            return
                        home.update(summary)
                        replace(replacement, selected(), any_option=True)
                    app.before_render += tick
                    app.refresh_interval = LIVE_REFRESH_S / 2
            if search is not None:
                parts.append(self._find_field(menu, bindings, search, window, selected, replace))
                parts.append(ConditionalContainer(band(lambda: [("class:muted", "  Find   "),
                    ("class:accent", display.cell(menu.find.query, width() - 10))], height=1),
                    filter=Condition(lambda: bool(menu.find.query) and not menu.finding)))
            if cells is not None:
                header = band(lambda: [("", " " * menu.inset)] + cells(
                    None, max(1, width() - menu.inset - 1)), "class:table-head", height=1)
                parts.append(ConditionalContainer(header, filter=Condition(lambda: bool(menu.rows))))
            parts.append(window)
            focus = window
            filter_panel = (self._filter_panel(app, menu, bindings, facets, navigate, window, selected, replace)
                            if facets is not None and navigate is not None else None)
            if preview is not None:
                def preview_text():
                    return clean(preview(selected(), width() - menu.inset - 1))
                parts.append(ConditionalContainer(band(lambda: [("class:preview", "  " + preview_text())],
                    wrap_lines=True, height=Dimension(max=2)), filter=Condition(lambda: bool(preview_text()))))
            elif any(hint for _, _, hint in menu.options):
                descriptions = {key: hint for key, _, hint in menu.options}
                parts.append(ConditionalContainer(band(lambda: [
                    ("class:preview", "  " + display.cell(descriptions.get(selected(), ""), width() - 4))], height=1),
                    filter=Condition(lambda: width() - menu.inset - 1 < 56)))
            if filter_panel is not None:
                parts.append(filter_panel)
        else:
            parts.append(HSplit([app.layout.container], height=Dimension(min=1, max=3)))
            parts.append(Window())

        keys = [("F1" if method == "text" else "?", "Toggle help")]
        if menu is None and method == "confirm":
            keys.extend([("Y / N", "Confirm or decline"), ("Enter", "Accept the default")])
        elif menu is None:
            keys.append(("Enter", "Submit input"))
        def active_keys():
            if menu is not None and menu.finding:
                return [("F1", "Toggle help"), ("Enter", "Use results"), ("Esc", "Cancel find")]
            current = keys.copy()
            marked = menu is not None and bool(menu.marked)
            current.insert(1, ("Esc", "Clear marks" if marked else "Close help" if self._root(shortcuts)
                                else "Close help / back"))
            if search is not None:
                current.append(("/", "Find"))
            if refresh is not None:
                current.append((REFRESH_KEY[1], "Refresh"))
            if page_hint():
                current.append(("PgUp/Dn", "Scroll details"))
            if menu is not None and menu.options:
                current.append(("↑↓ / jk", "Move cursor"))
                if cells is not None:
                    current.append(("Home/End", "Jump to ends"))
                current.append(("Enter / →" if method == "select" else "Enter",
                                "Marked actions" if marked else "Open" if menu.rows else "Select"))
                if method == "select" and not self._root(shortcuts):
                    current.append(("←", "Back"))
                if menu.markable and menu.rows:
                    current.append(("Space", "Toggle mark"))
                if marked and menu.rows:
                    current.append(("a", "Toggle page marks"))
            current.extend((KEY_NAMES[key] if key in KEY_NAMES else key, "Filter (clears marks)" if marked and action == "filter" else label)
                           for key, action, label in shortcuts if self._available(menu, action))
            return current

        self._help_layout(app, parts, focus, bindings, active_keys, method, home, menu, page_hint, shortcuts)

        class WorkspaceRenderer(Renderer):
            def render(self, app, layout, is_done=False):
                self_ui.drawing_text = (method == "text" or (menu is not None and menu.finding)) and not is_done
                try:
                    if self_ui.last_frame is not None:
                        (self._last_screen, self._last_size, self._last_style_hash,
                         self._last_transformation_hash, self._last_color_depth) = self_ui.last_frame
                        self_ui.last_frame = None
                    super().render(app, layout, is_done)
                finally:
                    self_ui.drawing_text = False

            def erase(self, leave_alternate_screen=True):
                # The next prompt draws the cell diff against this frame.
                # Renderer invalidates it on size, style or color-depth changes.
                if self_ui.in_workspace:
                    self_ui.last_frame = (self._last_screen, self._last_size, self._last_style_hash,
                                          self._last_transformation_hash, self._last_color_depth)
                self.output.hide_cursor()
                self.output.cursor_goto(1, 1)
                self.output.reset_attributes()
                self.reset(leave_alternate_screen=leave_alternate_screen)

        self_ui = self
        app.full_screen = True
        # All prompts use the workspace palette. PromptSession normally creates
        # a distinct transformation for each field, invalidating the cell diff.
        app.style_transformation = DummyStyleTransformation()
        app.renderer = WorkspaceRenderer(app.renderer.style, app.output, full_screen=True)
        app.erase_when_done = True

    def _help_layout(self, app, parts, focus, bindings, keys, method, home, menu, page_hint, shortcuts):
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout import ConditionalContainer, Dimension, FormattedTextControl, HSplit, Layout, Window

        help_key = "F1" if method == "text" else "?"
        showing_help = Condition(lambda: self.show_keys)

        def roomy():
            return app.output.get_size().rows >= 24

        def help_content():
            return display.shortcuts(keys(), app.output.get_size().columns, roomy())

        def help_lines():
            return 1 + sum(text.count("\n") for _, text in help_content())

        def help_rows():
            height = app.output.get_size().rows
            return min(help_lines(), max(2, height // 2 if height >= 18 else height // 3))

        help_offset = 0
        help_window = Window(FormattedTextControl(help_content,
            get_cursor_position=lambda: Point(0, min(help_offset, help_lines() - 1))),
            style="class:help", height=lambda: Dimension.exact(help_rows()),
            get_vertical_scroll=lambda _: help_offset)
        panel = ConditionalContainer(help_window, filter=showing_help)
        below_help = ConditionalContainer(Window(height=lambda: int(roomy())), filter=showing_help)
        self.transient = (panel, below_help)

        def scroll_help(direction):
            def scroll(event):
                nonlocal help_offset
                help_offset = max(0, min(help_lines() - help_rows(), help_offset + direction * (help_rows() - 1)))
            return scroll

        bindings.add("pageup", filter=showing_help, eager=True)(scroll_help(-1))
        bindings.add("pagedown", filter=showing_help, eager=True)(scroll_help(1))
        def footer_text():
            size = app.output.get_size()
            return display.footer(home, home["limit"], size.columns, roomy(), compact=size.rows < 17)

        footer = Window(FormattedTextControl(footer_text), style="class:footer",
                        height=lambda: 1 + sum(s.count("\n") for _, s in footer_text()))

        def hints():
            browse = [(key, label) for key, action, label in BROWSE_KEYS
                      if action in ("sort", "filter") and self._available(menu, action)]
            if self.show_keys:
                controls = [(("F1" if menu is not None and menu.finding else help_key) + " / Esc", "Close keys"), *browse]
                if help_rows() < help_lines():
                    controls = [("Esc", "Close"), ("PgUp/Dn", "More keys")]
            elif menu is not None and menu.finding:
                controls = [("Enter", "Use results"), ("Esc", "Cancel"), ("F1", "Help")]
            elif menu is not None and menu.filtering:
                controls = [("↑↓←→", "Move"), ("Space", "Apply"), ("Enter", "Apply and close"),
                            ("x", "Clear all"), ("Esc", "Close")]
            elif menu is not None and menu.marked:
                controls = [("Enter", "Actions"), ("Space", "Toggle"), ("Esc", "Clear"), *browse, ("a", "Page")]
                controls.append((help_key, "Hide keys" if self.show_keys else "Help"))
            else:
                # The keys every screen shares come first, so a narrow bar cuts the extras.
                esc = "Clear find" if menu is not None and menu.find and menu.find.query else "Back"
                controls = []
                if method == "select" and menu is not None and menu.options:
                    controls.extend([("↑↓", "Move"), ("Enter", "Open" if menu.rows else "Select")])
                elif method == "confirm":
                    controls.append(("Y/N", "Choose"))
                elif method == "text":
                    controls.append(("Enter", "Continue"))
                if not self._root(shortcuts):
                    controls.append(("Esc", esc))
                controls.extend(browse)
                if menu is not None and menu.markable and menu.rows:
                    controls.append(("Space", "Mark"))
                if menu is not None and menu.find is not None:
                    controls.append(("/", "Find"))
                controls.extend((key, label) for key, label in keys() if key == REFRESH_KEY[1])
                if page_hint():
                    controls.append(("PgUp/Dn", page_hint()))
                inline = {k for k, _, _ in menu.options} if menu is not None else set()
                controls.extend((key, label) for key, action, label in shortcuts
                                if (key, action, label) not in BROWSE_KEYS and self._available(menu, action)
                                and (action not in inline or action == "quit"))
                controls.append((help_key, "Help"))
            columns = app.output.get_size().columns
            tokens = [("", "  ")]
            used = 2
            for key, label in controls:
                cap = " " + key + " "
                gap = ("   " if columns >= 70 else " ") if len(tokens) > 1 else ""
                body = " " + label
                used += display.width(gap + cap + body)
                if used > columns:
                    break
                tokens.extend([("", gap), ("class:keycap", cap), ("class:muted", body)])
            return tokens

        def toggle(event):
            nonlocal help_offset
            self.show_keys = not self.show_keys
            help_offset = 0

        bindings.add("f1", eager=True)(toggle)
        if method != "text":
            bindings.add("?", eager=True)(toggle)
        bindings.add("escape", filter=showing_help, eager=True)(toggle)
        bar = Window(FormattedTextControl(hints), style="class:command-bar", height=1)
        top_gap = Window(height=lambda: int(roomy()))
        command_gap = Window(height=lambda: int(roomy()))
        app.layout = Layout(HSplit([*parts, top_gap, panel, below_help, footer, command_gap, bar]),
                            focused_element=focus)

    def _room(self, app, window):
        """The lines `window` gets: the screen's height less what everything else asks for,
        leaving out the help panel, which only covers the list while it is open. None when
        the window is not part of the workspace layout."""
        children = getattr(app.layout.container, "children", ())
        if not any(child is window for child in children):
            return None
        size = app.output.get_size()
        return max(1, size.rows - sum(child.preferred_height(size.columns, size.rows).preferred
                                      for child in children
                                      if child is not window and not any(child is t for t in self.transient)))

    @staticmethod
    def _root(shortcuts):
        """The home screen: the only one with a quit shortcut, and the one Escape never leaves."""
        return any(action == "quit" for _, action, _ in shortcuts)

    def _arrow_keys(self, bindings, shortcuts):
        """In a menu, Left goes back as Escape does (never off the home screen) and Right opens
        the focused entry as Enter does. Text fields and yes-or-no questions keep the arrows."""
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding.key_processor import KeyPress
        from prompt_toolkit.keys import Keys
        free = Condition(lambda: not self.show_keys)
        if not self._root(shortcuts):
            bindings.add("left", filter=free, eager=True)(lambda event: event.app.exit(exception=Back()))

        @bindings.add("right", filter=free, eager=True)
        def forward(event):
            event.app.key_processor.feed(KeyPress(Keys.ControlM, "\r"), first=True)

    @staticmethod
    def _available(menu, action):
        return menu is not None and (action in menu.shortcut_actions or any(key == action for key, _, _ in menu.options))

    def _ask(self, method, message, **kwargs):
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings, merge_key_bindings
        cells = kwargs.pop("cells", None)
        menu = kwargs.pop("menu", None)
        options = kwargs.pop("options", None)
        if options is not None:
            menu = Menu(options, {})
        shortcuts = kwargs.pop("shortcuts", ())
        live = kwargs.pop("live", False)
        navigate = kwargs.pop("navigate", None)
        search = kwargs.pop("search", None)
        preview = kwargs.pop("preview", None)
        refresh = kwargs.pop("refresh", None)
        facets = kwargs.pop("facets", None)
        if menu is not None:
            kwargs["choices"] = self._choices(menu.options)
        question = getattr(self.questions, method)(clean(message), style=self.theme, **kwargs)
        question.application.ttimeoutlen = ESCAPE_DELAY
        bindings = KeyBindings()
        if not self._root(shortcuts):
            bindings.add("escape", eager=True)(lambda event: event.app.exit(exception=Back()))
        if method == "select":
            self._arrow_keys(bindings, shortcuts)
        if self.ctx is not None:
            from . import data
            self._layout(question.application, method, message, menu, cells, data.home(self.ctx),
                         bindings, live, shortcuts, navigate, search, preview, refresh,
                         facets)
        if menu is not None and navigate is not None:
            @bindings.add("escape", filter=Condition(lambda: bool(menu.marked) and not self.show_keys), eager=True)
            def clear_marks(event):
                menu.marked.clear()
        for key, action, _ in shortcuts:
            if action in BROWSE_NAVIGATION and navigate is not None and self.ctx is not None:
                continue
            def activate(event, value=action):
                event.app.exit(result=value)
            for name in cased(key):
                bindings.add(name, filter=Condition(lambda value=action: self._available(menu, value)),
                             eager=True)(activate)
        previous = question.application.key_bindings
        merged = merge_key_bindings([previous, bindings] if previous else [bindings])
        question.application.key_bindings = ConditionalKeyBindings(merged, Condition(
            lambda: menu is None or not (menu.finding or menu.filtering)))
        try:
            return question.unsafe_ask()
        except (KeyboardInterrupt, EOFError):
            raise Canceled() from None
        finally:
            self.content.clear()

    def editor(self, text):
        output = self.screen_output
        if output is None:
            return super().editor(text)
        # A full-screen editor controls its own alternate buffer. Give it the
        # terminal, then re-enter our buffer before the next prompt draws.
        output.close_workspace()
        self.last_frame = None
        try:
            return super().editor(text)
        finally:
            output.open_workspace()


class ScriptedUi(Ui):
    interactive = True

    def __init__(self, answers: Sequence[object], width=80):
        self.width = width
        self.buffer = io.StringIO()
        super().__init__(io.StringIO(), self.buffer)
        self.answers = iter(answers)

    def _ask(self, method, message, **kwargs):
        self.note(message, [choice_label(label, self.width - 6) for _, label, _ in kwargs.get("options", ())])
        answer = next(self.answers, CANCEL)
        if answer is CANCEL:
            raise Canceled()
        return answer

    def editor(self, text):
        return str(self._ask("edit", text))

