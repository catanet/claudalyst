import io
import threading
import unittest
from typing import List

from claudalyst.app.ui import Ui, NotInteractive
from tests.helpers import patch_shared


class AppTest(unittest.TestCase):
    def test_screens_open_on_an_empty_store(self):
        from unittest.mock import patch
        from claudalyst import cli
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        from tests.helpers import temp_env
        with temp_env() as env, patch.object(cli, "_cwd", return_value=str(env.home)):
            ctx = cli._Context(env.env)
            ui = ScriptedUi(["back"])
            screens.browse(ui, ctx)
            self.assertTrue(ui.buffer.getvalue())


class ActionsTest(unittest.TestCase):
    def setUp(self):
        from claudalyst import cli
        from claudalyst.identity import Repo
        from tests.helpers import temp_env
        from unittest.mock import patch
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.ctx = cli._Context(self.env.env)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.repo = Repo("repo", "remote", "example.test/project", str(self.env.home), None)
        mock = patch_shared(cli, "resolve_repo", return_value=self.repo)
        mock.start()
        self.addCleanup(mock.stop)
        cwd = patch.object(cli, "_cwd", return_value=self.repo.root)
        cwd.start()
        self.addCleanup(cwd.stop)

    def rule(self, title, personal=False):
        from claudalyst import items
        from tests.test_items import make
        item = make(title=title, text=title, repos=["repo"], origin_repo="repo", user_scope=personal)
        items.put(self.conn, item)
        return item

    def browse(self, answers):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        ui = ScriptedUi(answers)
        screens.browse(ui, self.ctx)
        return ui.buffer.getvalue()

    def selection(self, *items):
        from claudalyst.app import data
        from claudalyst.app.ui import Selection
        rows = {r.id: r for r in data.items_page(self.ctx, "all", 1).rows}
        return Selection(tuple(rows[item.id] for item in items), items[0].id)

    def test_paging_marks_every_row_shown(self):
        from claudalyst import db
        from claudalyst.app import data
        [self.rule("Rule %d" % i) for i in range(11)]
        self.assertEqual(len(data.items_page(self.ctx, "rules", 2).rows), 1)
        self.browse(["next", "back"])
        self.assertEqual(db.review_pending(self.conn), [])  # both pages were shown, none opened

    def test_filters_combine_and_each_count_is_what_its_choice_shows(self):
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        here, everywhere, gone = self.rule("Here"), self.rule("Everywhere", True), self.rule("Gone")
        self.browse([self.selection(gone), "remove", True, "back"])
        # a filter change made in the panel recounts the caption's "of N" for its state choice
        removed = len(data.browse_rows(self.ctx, {**data.NO_FILTERS, "state": "removed"}, "updated")[0])
        self.assertIn("(%d of %d)" % (removed, removed), self.browse([("filter", "state", "removed"), "back"]))
        for filters in (data.NO_FILTERS, {**data.NO_FILTERS, "scope": "everywhere"},
                        {**data.NO_FILTERS, "state": "removed", "kind": "rule"}):
            counts = data.filter_counts(self.ctx, filters)
            # the caption's "of N" counts the population its state choice is drawn from
            population, _ = data.browse_rows(self.ctx, {**data.NO_FILTERS, "state": (
                "removed" if filters["state"] == "removed" else "all")}, "updated")
            self.assertEqual(counts.total, len(population))
            for facet, values in data.FACETS.items():
                for value in values:
                    rows, _ = data.browse_rows(self.ctx, {**filters, facet: value}, "updated")
                    self.assertEqual(counts.choices[(facet, value)], len(rows))
        rows, _ = data.browse_rows(self.ctx, {**data.NO_FILTERS, "scope": "repository"}, "updated")
        self.assertEqual([r.id for r in rows], [here.id])
        shown = []

        class Recording(ScriptedUi):
            def select(self, message, options, initial=None, **kwargs):
                shown.append({key for key, _, _ in options if key.startswith("r-")})
                return super().select(message, options, initial, **kwargs)
        # each choice keeps the other filters; clearing opens them all again
        screens.browse(Recording([("filter", "scope", "everywhere"), ("filter", "state", "unconfirmed"),
                                  ("filter", None, None), "back"]), self.ctx)
        self.assertEqual(shown, [{here.id, everywhere.id}, {everywhere.id}, {everywhere.id}, {here.id, everywhere.id}])

    def test_remove_follows_scope_and_restore_undoes_it(self):
        from claudalyst import items
        from claudalyst.app import data
        a, b, kept = self.rule("First"), self.rule("Second", True), self.rule("Keep")
        self.browse([self.selection(a, b), "remove", False, "back"])
        self.assertFalse(items.tombstones_for(self.conn, "repo"))
        self.browse([self.selection(a, b), "remove", True, "back"])
        self.assertEqual({(t.item_id,t.repo_id) for t in items.tombstones_for(self.conn,"repo")},
                         {(a.id,"repo"), (b.id,None)})
        self.browse([("filter", "state", "removed"), a.id, "restore", "back"])
        self.assertEqual({i.id for i in items.in_scope(self.conn, "repo")}, {a.id, kept.id})

    def test_restore_refuses_a_global_removal_made_while_viewing_a_local_one(self):
        from unittest.mock import patch
        from claudalyst import items, review
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        rule = self.rule("Lint", personal=True)
        review.remove(self.conn, self.env.paths, rule.id, self.repo.id)

        def remove_globally(*args, **kwargs):
            review.remove(self.conn, self.env.paths, rule.id, None)
            return "restore"

        ui = ScriptedUi([])
        with patch.object(ui, "select", side_effect=remove_globally), self.assertRaises(review.Refused) as refused:
            screens.item(ui, self.ctx, rule.id)
        self.assertEqual(refused.exception.code, "stale")
        self.assertEqual({t.repo_id for t in items.tombstones_for(self.conn, self.repo.id)},
                         {self.repo.id, None})

    def test_an_edit_saves_the_title_and_cancel_does_not_remove(self):
        from claudalyst.app.ui import CANCEL, Canceled
        from tests.test_items import stored
        a = self.rule("Before")
        with self.assertRaises(Canceled):
            self.browse([self.selection(a), "remove", CANCEL])
        self.browse([a.id, "edit", "After", a.text, a.why, "A searchable description.", True, "back"])
        self.assertEqual(stored(self.conn,a.id).title, "After")
        self.assertEqual(stored(self.conn,a.id).description, "A searchable description.")

    def test_sorts_all_items_before_paginating(self):
        from claudalyst import items
        from claudalyst.app import data
        from tests.test_items import make
        older = make(title="Older", user_scope=True, created=10, updated=40)
        newer = make(title="Newer", repos=["repo"], created=20, updated=30)
        for item in (older, newer):
            items.put(self.conn, item)
        for order, expected in (("oldest", older), ("newest", newer), ("scope", newer)):
            self.assertEqual(data.items_page(self.ctx, "all", 1, 1, sort=order).rows[0].id, expected.id)

    def test_browse_cycles_sort_without_a_second_prompt(self):
        from unittest.mock import patch
        from claudalyst.app import data

        with patch.object(data, "browse_rows", wraps=data.browse_rows) as load:
            self.browse(["sort"] * len(data.SORTS) + ["back"])
        self.assertEqual([call.args[2] for call in load.call_args_list],
                         list(data.SORTS) + [next(iter(data.SORTS))])

    def test_browse_pages_hold_what_the_measured_screen_shows(self):
        from claudalyst.app import data
        from claudalyst.app.ui import InteractiveUi
        self.rule("Lint")
        rows = data.items_page(self.ctx, "all", 1).rows
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput  # a 40-row screen
        measured = []

        def navigate(action, *, lines=None, focus=None):
            measured.append((action, lines, focus))
            return rows, [], "", True
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("?\r")  # opening help leaves the pages as they are
            ui.learning_menu(rows, [], navigate=navigate, markable=True)
        [(action, lines, focus)] = measured
        self.assertEqual((action, focus), ("fit", rows[0].id))
        self.assertGreater(lines, data.ITEMS_PER_PAGE)
        self.assertLess(lines, 40)

    def test_a_row_the_cursor_scrolls_into_view_is_reported_drawn(self):
        from claudalyst.app import data
        from claudalyst.app.ui import InteractiveUi
        for n in range(3):
            self.rule("Rule %d" % n)
        rows = data.items_page(self.ctx, "all", 1).rows
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        class Short(DummyOutput):  # a list area shorter than the page
            def get_size(self):
                return Size(rows=8, columns=80)

        drawn = []  # type: List[List[str]]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=Short()):
            keyboard.send_text("jj")

            def leave(keys):  # once the moves were drawn: Enter, after a frame shows the last row
                if rows[-1].id in keys:
                    keyboard.send_text("\r")
                drawn.append(keys)
            fallback = threading.Timer(5.0, keyboard.send_text, ["\r"])  # fail, never hang
            fallback.start()
            try:
                ui.learning_menu(rows, [], navigate=lambda action, **kw: (rows, [], "", True),
                                 drawn=leave)
            finally:
                fallback.cancel()
        self.assertNotIn(rows[-1].id, drawn[0])
        self.assertIn(rows[-1].id, drawn[-1])

    def test_rows_reloaded_with_the_same_ids_are_reported_again(self):
        from claudalyst.app import data
        from claudalyst.app.ui import InteractiveUi
        self.rule("Rule")
        rows = data.items_page(self.ctx, "all", 1).rows
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        drawn = []  # type: List[List[str]]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            def report(keys):  # sort once the first frame is reported, leave after the next
                drawn.append(keys)
                keyboard.send_text("s" if len(drawn) == 1 else "\r")
            fallback = threading.Timer(5.0, keyboard.send_text, ["\r"])  # fail, never hang
            fallback.start()
            try:  # each navigation reloads the rows, as a sort does, with the same ids
                ui.learning_menu(rows, [], navigate=lambda action, **kw: (list(rows), [], "", True),
                                 drawn=report)
            finally:
                fallback.cancel()
        self.assertEqual(drawn[:2], [[rows[0].id], [rows[0].id]])

    def test_interactive_filter_sort_and_selection_keep_the_renderer(self):
        from claudalyst.app import data
        from claudalyst.app.ui import InteractiveUi, Selection

        chosen = self.rule("Keep selected")
        self.rule("Another rule")
        rows = data.items_page(self.ctx, "all", 1).rows
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        navigation = []

        class Output(DummyOutput):
            def __init__(self):
                self.cleared_after_sort = False

            def erase_down(self):
                if navigation:
                    self.cleared_after_sort = True

        output = Output()

        shown = [(rows, [], "", True)]

        def navigate(action, **_):
            if action != "fit":  # fit re-pages the current view to the measured screen
                navigation.append(action)
                shown[0] = (shown[0][0][::-1], [], "Updated", True)
            return shown[0]

        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=output):
            keyboard.send_text("ss \r")  # sorting keeps the focused row, so the mark lands on it
            picked = ui.learning_menu(rows, [], initial=chosen.id, navigate=navigate, markable=True)
        self.assertIsInstance(picked, Selection)
        self.assertEqual([row.id for row in picked.rows], [chosen.id])
        self.assertEqual(navigation, ["sort", "sort"])
        self.assertFalse(output.cleared_after_sort)
        applied = []

        def filtering(action, *, facet=None, value=None, **_):
            if action == "filter":
                applied.append((facet, value))
            return rows, [], "", True

        def facets():
            return [("state", "State", [("all", "All", 2, True), ("confirmed", "Confirmed", 2, False)]),
                    ("kind", "Kind", [("all", "All", 2, True), ("rule", "Rules", 2, False)])]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=output):
            # F opens the panel, Space applies and keeps it open, x clears, Esc closes it, Enter opens a row
            keyboard.send_text("Fj \x1b[C\x1b[B x\x1b")
            keyboard.send_text("\r")
            picked = ui.learning_menu(rows, [], navigate=filtering, facets=facets)
        self.assertEqual(applied, [("state", "confirmed"), ("kind", "rule"), (None, None)])
        self.assertIn(picked, {row.id for row in rows})

    def test_polish_queues_only_after_confirmation_and_starts_the_worker(self):
        from unittest.mock import Mock, patch
        from claudalyst import hook, items, jobs, polish, worker
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_items import make

        text = "Run the suite before publishing packages."
        original = make(title="", text=text, repos=["repo"], status="unconfirmed")
        items.put(self.conn, original)
        with patch.object(hook, "spawn_worker") as spawn:
            screens.polish_learnings(ScriptedUi([False]), self.ctx)
            self.assertFalse(jobs.queued_jobs(self.ctx.paths, "default"))
            screens.polish_learnings(ScriptedUi([True]), self.ctx)
            screens.polish_learnings(ScriptedUi([True]), self.ctx)
        spawn.assert_called_once()  # queuing starts the worker; the repeat queues nothing
        [(state, job)] = jobs.queued_jobs(self.ctx.paths, "default")
        self.assertEqual((state, job.kind), ("pending", polish.KIND))
        self.assertNotIn(text, repr(job.payload))

        runner = Mock()
        runner.run.return_value = {"learnings": [{"index": 0, "title": "Package release validation",
                                                   "description": "Verify packages with the suite before release."}]}
        with patch.object(polish, "resolve_repo", return_value=self.repo):
            worker.run_worker(self.ctx.paths, self.ctx.env, "default", runner=runner)
        runner.run.assert_called_once()
        updated = items.get(self.conn, original.id)
        assert updated is not None
        self.assertEqual(updated.title, "Package release validation")
        self.assertTrue(updated.description)
        self.assertEqual((updated.text, updated.status, updated.repos),
                         (original.text, original.status, original.repos))
        self.assertFalse(jobs.queued_jobs(self.ctx.paths, "default"))

    def test_polish_refuses_unreadable_config_at_confirmation(self):
        from unittest.mock import patch
        from claudalyst import hook, jobs, review
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        self.rule("Check the package")
        config_path = self.ctx.paths.config

        class ChangingConfig(ScriptedUi):
            def confirm(self, message, default=False):
                config_path.write_text("{", encoding="utf-8")
                return True

        with patch.object(hook, "spawn_worker") as spawn, self.assertRaises(review.Refused) as refused:
            screens.polish_learnings(ChangingConfig([]), self.ctx)
        self.assertEqual(refused.exception.code, "config-unreadable")
        with self.assertRaises(review.Refused) as refused:
            screens.polish_learnings(ScriptedUi([]), self.ctx)
        self.assertEqual(refused.exception.code, "config-unreadable")
        self.assertFalse(jobs.queued_jobs(self.ctx.paths, "default"))
        spawn.assert_not_called()

    def test_browse_offers_polish_only_for_incomplete_learnings_in_the_filter(self):
        from claudalyst import db, items
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_items import make

        class CaptureMenu(ScriptedUi):
            offered = False

            def select(self, message, options, initial=None, **kwargs):
                self.offered = any(key == "polish" for key, _, _ in options)
                return super().select(message, options, initial, **kwargs)

        def offered(*filters):
            ui = CaptureMenu([("filter",) + tuple(choice.split(":")) for choice in filters] + ["back"])
            screens.browse(ui, self.ctx)
            return ui.offered

        self.assertFalse(offered())
        complete = make(title="Release checks", description="Verify release readiness.", repos=["repo"])
        items.put(self.conn, complete)
        items.put(self.conn, make(title="", description="", repos=["other"]))
        self.assertFalse(offered())
        title, description = complete.title, complete.description
        for fields in (("", description), (title, " ")):
            complete.title, complete.description = fields
            items.put(self.conn, complete)
            self.assertTrue(offered())
        self.assertFalse(offered("kind:skill"))
        complete.title, complete.description = db.derive_title(complete.text), description
        items.put(self.conn, complete)
        self.assertFalse(offered())

    def test_browse_fits_a_narrow_terminal(self):
        import unicodedata
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        self.rule("界" * 70)
        ui = ScriptedUi(["back"], width=60)
        screens.browse(ui, self.ctx)
        widths = [sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line)
                  for line in ui.buffer.getvalue().splitlines()]
        self.assertLessEqual(max(widths), 60)

    def test_browse_columns_fit_and_align_for_wide_titles(self):
        from claudalyst.app import data, display
        self.rule("界" * 70)
        row = data.items_page(self.ctx, "all", 1).rows[0]
        for size in (30, 48, 65, 100):
            headings = display.learning_cells(None, size)
            cells = display.learning_cells(row, size)
            self.assertEqual([display.width(text) for _, text in headings],
                             [display.width(text) for _, text in cells])
            self.assertLessEqual(sum(display.width(text) for _, text in cells), size)

    def test_long_menu_labels_keep_descriptions_in_their_column(self):
        from claudalyst.app.ui import InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        ui.in_workspace = True
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        choices = [("one", "Short", "@first"), ("two", "界" * 50, "@second")]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("\r")
            ui.select("Menu", choices)
        assert ui.last_frame is not None
        screen = ui.last_frame[0]
        columns = [x for row in screen.data_buffer.values() for x, char in row.items() if char.char == "@"]
        self.assertEqual(len(columns), len(choices))
        self.assertEqual(len(set(columns)), 1)

    def test_help_closes_before_discarding_marked_rows(self):
        from claudalyst.app import data
        from claudalyst.app.ui import InteractiveUi, Selection
        self.rule("Lint")
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        rows = data.items_page(self.ctx, "all", 1).rows
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text(" ?\x1b\r")
            result = ui.learning_menu(rows, [], navigate=lambda _, **__: (rows, [], "", True), markable=True)
        self.assertIsInstance(result, Selection)
        self.assertFalse(ui.show_keys)

    def test_edit_back_revisits_the_draft_before_writing(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import Back, ScriptedUi
        from tests.test_items import stored
        class DraftUi(ScriptedUi):
            def text(self, message, initial="", validate=None):
                supplied = next(self.answers)
                if supplied is Back:
                    raise Back()
                return initial if supplied is None else str(supplied)
        rule = self.rule("Before")
        ui = DraftUi(["Draft", Back, None, rule.text, rule.why, rule.description, True])
        screens.edit_item(ui, self.ctx, rule.id)
        self.assertEqual(stored(self.conn, rule.id).title, "Draft")

    def test_find_treats_shortcuts_as_text_and_searches_hidden_columns(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import Find, InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        rows = [("one", ("First", "Local", "General setting")),
                ("two", ("Second", "Saved", "Ask? 日本"))]
        find = Find()
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("/sk? 日\r\r")
            result = ui.table_menu("Settings", screens.SETTING_COLUMNS, rows, [], find=find)
        self.assertEqual((result, find.query), ("two", "sk? 日"))

    def test_workspace_replaces_a_menu_with_a_form_without_erasing_the_screen(self):
        from claudalyst.app.ui import InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        ui.in_workspace = True
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        class Output(DummyOutput):
            erases = 0
            def erase_down(self):
                self.erases += 1
        output = Output()
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=output):
            keyboard.send_text("\r")
            ui.select("Settings", [("limit", "Hourly limit", "")])
            before = output.erases
            keyboard.send_text("7\r")
            self.assertEqual(ui.text("Hourly limit"), "7")
        self.assertEqual(output.erases, before)

    def test_find_in_browse_includes_later_pages_without_store_reads_per_character(self):
        from unittest.mock import patch
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        for i in range(data.ITEMS_PER_PAGE + 1):
            self.rule("Unique learning %d" % i)
        later = data.items_page(self.ctx, "all", 2).rows[0]
        class SearchingUi(ScriptedUi):
            def learning_menu(self, rows, actions, *, find=None, search=None, **kwargs):
                assert find is not None and search is not None
                self.before = [r.id for r in rows]
                find.query = later.id.upper()
                self.matches = [r.id for r in search()[0]]
                return "back"
        ui = SearchingUi([])
        with patch.object(data, "browse_rows", wraps=data.browse_rows) as read:
            screens.browse(ui, self.ctx)
        self.assertNotIn(later.id, ui.before)
        self.assertEqual(ui.matches, [later.id])
        read.assert_called_once()

    def test_settings_table_covers_all_settings_and_saves_typed_values(self):
        from claudalyst import settings
        from claudalyst.app import display, screens
        from claudalyst.app.ui import ScriptedUi

        self.assertEqual(set(screens.SETTING_PURPOSES), set(settings.SETTABLE))
        for size in (30, 48, 96):
            headings = display.table_cells(screens.SETTING_COLUMNS, None, size)
            row = display.table_cells(screens.SETTING_COLUMNS, ("Group", "A long " * 20, "7", "A purpose"), size)
            self.assertEqual([display.width(text) for _, text in headings],
                             [display.width(text) for _, text in row])
            self.assertLessEqual(sum(display.width(text) for _, text in row), size)
        new_budget = self.ctx.cfg.hourly_job_budget + 1
        new_test = not self.ctx.cfg.trigger_test
        ui = ScriptedUi(["hourly_job_budget", str(new_budget), "trigger_test", str(new_test).lower(), "back"])
        screens.settings(ui, self.ctx)
        self.assertEqual(self.ctx.cfg.hourly_job_budget, new_budget)
        self.assertEqual(self.ctx.cfg.trigger_test, new_test)

    def test_escape_from_item_keeps_the_browse_page_open(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import Back, ScriptedUi

        class EscapingUi(ScriptedUi):
            def select(self, message, options, initial=None, **kwargs):
                pick = super().select(message, options, initial, **kwargs)
                if pick is Back:
                    raise Back()
                return pick

        rule = self.rule("Review current branch")
        ui = EscapingUi([rule.id, Back, "back"])
        screens.browse(ui, self.ctx)
        self.assertIs(next(ui.answers, None), None)

    def test_proposal_decisions_from_browse(self):
        from claudalyst import db, items
        from tests.test_items import make, stored
        from tests.test_review import BODY
        skill = make(kind="skill", repos=["repo"], origin_repo="repo", body=BODY)
        items.put(self.conn, skill)
        for action in ("reject", "accept"):
            proposal = db.Proposal("p-0123456789ab", skill.id, "repo", "checkout", None,
                                   "learned-sample", skill.version, "Use when publishing a package.",
                                   BODY, {}, {}, False)
            db.proposal_put(self.conn, proposal)
            self.browse(["proposals", proposal.id, action, "back", "back"])
            self.assertIsNone(db.proposal_get(self.conn, proposal.id))
            self.assertEqual(stored(self.conn,skill.id).description,
                             proposal.description if action == "accept" else skill.description)

    def test_return_from_a_proposal_preserves_its_page_and_focus(self):
        from unittest.mock import patch
        from claudalyst import db, items, review
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_items import make
        from tests.test_review import BODY
        for i in range(3):
            skill = make(kind="skill", repos=["repo"], origin_repo="repo", body=BODY)
            items.put(self.conn, skill)
            db.proposal_put(self.conn, db.Proposal("p-%012x" % i, skill.id, "repo", "checkout", None,
                            "learned-sample", skill.version, "A description.", BODY, {}, {}, False))
        observed = []
        class ReadingUi(ScriptedUi):
            def table_menu(self, message, columns, rows, actions, initial=None, shortcuts=(), **kwargs):
                observed.append((rows[0][0], initial))
                choice = next(self.answers)
                return rows[0][0] if choice == "open" else str(choice)
        with patch.object(review, "MAX_PROPOSALS", 1):
            screens.proposed_edits(ReadingUi(["next", "open", "back", "back"]), self.ctx)
        self.assertNotEqual(observed[0][0], observed[1][0])
        self.assertEqual(observed[2], (observed[1][0], observed[1][0]))

    def test_compact_status_keeps_job_activity_and_run_history_in_view(self):
        from claudalyst import config
        from claudalyst.app import data, display
        home = data.home(self.ctx)
        home["last_run"] = {"started": "Mar 01 12:34", "outcome": "done"}
        home["waiting"], home["running"] = 3, 2
        for limit in (self.ctx.cfg.hourly_job_budget, config.RANGES["hourly_job_budget"][1]):
            home["left"] = limit - 1
            lines = "".join(s for _, s in display.footer(home, limit, 40, compact=True)).splitlines()
            self.assertTrue(all(display.width(line) <= 40 for line in lines))
            text = " ".join(lines)
            for shown in ("3 wait", "2 run", "%d" % home["left"], home["last_run"]["outcome"]):
                self.assertIn(shown, text.lower())

    def test_list_show_queue_and_retry_through_cli(self):
        import json
        from unittest.mock import patch
        from claudalyst import cli, hook, jobs
        from tests.test_jobs import make_job
        a = self.rule("Test first")
        for argv in (["list", "--json"], ["show", a.id, "--json"]):
            out = io.StringIO()
            self.assertEqual(cli.main(argv,self.env.env,out,io.StringIO()),0)
            self.assertIn(a.title,out.getvalue())
        for option in (["--page", "0"], ["--page", "x"], ["--page", "\u00b2"], ["--filter", "nope"], ["--sort", "nope"]):
            with self.subTest(option=option):  # a malformed option is a usage error, with the help
                self.assertEqual(cli.main(["list", *option], self.env.env, io.StringIO(), io.StringIO()),
                                 cli.main(["list", "stray"], self.env.env, io.StringIO(), io.StringIO()))
        jobs.enqueue(self.env.paths, make_job("job",account="default",not_before=1e12))
        with patch.object(hook, "spawn_worker") as spawn:
            self.assertEqual(cli.main(["retry","job"],self.env.env,io.StringIO()),0)
        spawn.assert_called_once()
        out = io.StringIO()
        self.assertEqual(cli.main(["queue","--json"],self.env.env,out),0)
        self.assertEqual(json.loads(out.getvalue())["rows"][0]["id"],"job")

    def test_bulk_confirmation_flushes_after_commit(self):
        from unittest.mock import patch
        from claudalyst import items, skillfile
        from tests.test_items import make, stored
        rule = self.rule("Lint")
        skill = make(kind="skill", repos=[self.repo.id])
        items.put(self.conn, skill)
        flush = items.do_files

        def after_commit(conn, paths, item_ids):
            self.assertFalse(conn.in_transaction)
            self.assertEqual(stored(self.conn, skill.id).status, "confirmed")
            return flush(conn, paths, item_ids)

        with patch.object(items, "do_files", side_effect=after_commit):
            self.browse([self.selection(rule, skill), "confirm", "back"])
        self.assertEqual(stored(self.conn, rule.id).status, "confirmed")
        mirror = (self.env.paths.skills / skill.id / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(skill.body, mirror)
        self.assertNotIn(skillfile.UNCONFIRMED_LINE, mirror)

    def test_launch_explains_eligibility_and_how_work_restarts(self):
        import time
        from unittest.mock import patch
        from claudalyst import explain, hook
        from claudalyst.app import data, screens
        eligible = time.time() + 1200
        for cooldown, left, frees in ((eligible, 1, None), (None, 0, eligible)):
            view = data.QueueView([], [], 0, 0, left, cooldown, frees)
            with patch.object(data, "queue", return_value=view), patch.object(hook, "spawn_worker"):
                message = screens.launch(self.ctx).message
            self.assertIn(explain.clock(eligible), message)
            self.assertIn("eligible", message.lower())
            self.assertIn("claudalyst run", message)

    def test_retry_uses_its_own_hourly_place(self):
        import time
        from unittest.mock import patch
        from claudalyst import cli, db, explain, hook, jobs, worker
        from tests.test_jobs import make_job

        cli._write_settings(self.ctx, {"hourly_job_budget": "1"})
        for key in ("paid", "fresh"):
            jobs.enqueue(self.env.paths, make_job(key, account="default"))
        start = time.time() - 300
        db.run_started(self.conn, "paid", "default", self.repo.id, start)
        db.run_finished(self.conn, "paid", "retry", "RunnerTimeout", start + 1)
        with patch.object(hook, "spawn_worker", return_value=True):
            for argv, must_wait in ((["retry", "paid"], False), (["retry", "fresh"], True), (["run"], False)):
                with self.subTest(argv=argv):
                    out = io.StringIO()
                    self.assertEqual(cli.main(argv, self.env.env, out), 0)
                    self.assertEqual(explain.clock(start + worker.HOUR_S) in out.getvalue(), must_wait)
            # Reducing the limit below current usage makes even a paid retry wait for others.
            other_start = start - 180
            db.run_started(self.conn, "other", "default", self.repo.id, other_start)
            out = io.StringIO()
            self.assertEqual(cli.main(["retry", "paid"], self.env.env, out), 0)
            self.assertIn(explain.clock(other_start + worker.HOUR_S), out.getvalue())

    def test_run_and_retry_report_failed_spawn(self):
        from unittest.mock import patch
        from claudalyst import cli, explain, hook, jobs
        from tests.test_jobs import make_job
        jobs.enqueue(self.ctx.paths, make_job("job", account="default"))
        with patch.object(hook, "spawn_worker", return_value=False):
            for argv in (["run"], ["retry", "job"]):
                with self.subTest(argv=argv):
                    out = io.StringIO()
                    self.assertNotEqual(cli.main(argv, self.env.env, out), 0)
                    self.assertIn("claudalyst: worker-spawn-failed", out.getvalue())
                    self.assertIn(explain.reason("worker-spawn-failed"), out.getvalue())
                    self.assertTrue(jobs.find_queued(self.ctx.paths, "job"))

    def test_backfill_reports_actual_jobs_and_only_starts_a_worker_for_new_work(self):
        from unittest.mock import patch
        from claudalyst import cli, hook, jobs
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        from tests.fixtures.sessions import SessionBuilder
        session = SessionBuilder(self.repo.root)
        session.user("Run the tests.")
        path = session.write(self.env.home / (session.session_id + ".jsonl"))
        found = [(session.session_id, self.repo.root, path, False)]
        preview = data.BackfillPreview(3, 1, path.stat().st_size, 1)
        with patch.object(data, "backfill_preview", return_value=preview), \
                patch.object(cli, "discover_sessions", return_value=found), patch.object(hook, "spawn_worker") as spawn:
            for expected in (1, 0):
                ui = ScriptedUi(["queue", "back"])
                screens.backfill(ui, self.ctx)
                self.assertIn("Queued %d session" % expected, ui.buffer.getvalue())
                self.assertEqual(len(jobs.queued_jobs(self.env.paths, "default")), 1)
                self.assertEqual(spawn.call_count, 1)

    def test_backfill_preview_includes_skipped_ranges_without_claiming_work(self):
        from unittest.mock import patch
        from claudalyst import cli, db, jobs
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        from tests.fixtures.sessions import SessionBuilder
        session = SessionBuilder(self.repo.root)
        session.user("Run the tests.")
        path = session.write(self.env.home / (session.session_id + ".jsonl"))
        db.ledger_skip(self.conn, session.session_id, path.stat().st_size)
        found = [(session.session_id, self.repo.root, path, False)]
        ui = ScriptedUi(["back"])
        with patch.object(cli, "discover_sessions", return_value=found):
            preview = data.backfill_preview(self.ctx, 1)
            screens.backfill(ui, self.ctx, days=1)
        self.assertEqual(preview.covered, len(found))
        self.assertFalse(jobs.queued_jobs(self.ctx.paths, "default"))
        self.assertNotRegex(ui.buffer.getvalue().lower(), r"\b(?:queued|learned)\b")
        self.assertIn("Change range (1 day)", ui.buffer.getvalue())

    def test_live_queue_offers_run_when_a_pending_job_appears(self):
        from unittest.mock import patch
        from claudalyst import jobs
        from claudalyst.app import screens
        from claudalyst.app.ui import InteractiveUi
        from tests.test_jobs import make_job

        ui = InteractiveUi(stdout=io.StringIO())

        def refresh_menu(*args, **kwargs):
            self.assertFalse(ui._available(kwargs["menu"], "run"))
            jobs.enqueue(self.env.paths, make_job("job", account="default"))
            refreshed = kwargs["refresh"]()
            self.assertIn("job", refreshed.rows)
            self.assertTrue(ui._available(refreshed, "run"))
            return "back"

        with patch.object(ui, "_ask", side_effect=refresh_menu):
            screens.queue_screen(ui, self.ctx)

    def test_refreshing_the_queue_keeps_the_focused_action(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())
        ui.ctx = self.ctx
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        rows = [("job", ("Segment", ("Waiting", "warm"), "now", ""))]
        actions = [("limit", "Change hourly limit", ""), ("back", "Back", "")]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("j\x12\r")  # down to the first action, Ctrl+R, Enter
            picked = ui.table_menu("Queue and runs", screens.QUEUE_COLUMNS, rows, actions,
                                   refresh=lambda: (rows, actions, ""))
        self.assertEqual(picked, "limit")

    def test_run_and_retry_end_a_usage_limit_wait(self):
        import time
        from unittest.mock import patch
        from claudalyst import cli, db, hook, jobs, worker
        from tests.test_jobs import make_job
        for key, argv in (("ran", ["run"]), ("retried", ["retry", "retried"])):
            with self.subTest(argv=argv):
                until = time.time() + 3 * 86400
                jobs.enqueue(self.env.paths, make_job(key, account="default", not_before=until))
                db.meta_set(self.conn, worker._cooldown_key("default"), repr(until))
                with patch.object(hook, "spawn_worker", return_value=True):
                    self.assertEqual(cli.main(argv, self.env.env, io.StringIO()), 0)
                self.assertEqual(worker.cooldown_until(self.conn, "default"), 0.0)
                # A credits pause is not lifted by a run: each would buy a call on credits.
                db.meta_set(self.conn, worker._hold_key("default"), repr(until))
                out = io.StringIO()
                with patch.object(hook, "spawn_worker", return_value=True):
                    self.assertEqual(cli.main(argv, self.env.env, out), 0)
                self.assertEqual(worker.credits_hold_until(self.conn, "default"), until)
                self.assertIn("credits", out.getvalue())
                db.meta_set(self.conn, worker._hold_key("default"), "0")
                due = {job.id: job.not_before <= time.time() for _, job in jobs.queued_jobs(self.env.paths, "default")}
                self.assertTrue(due[key])

    def test_retry_frees_the_earlier_parts_of_its_session(self):
        import time
        from unittest.mock import patch
        from claudalyst import cli, hook, jobs
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        with patch.object(hook, "spawn_worker", return_value=True), \
                patch.object(jobs, "retry_now", wraps=jobs.retry_now) as freed:
            self.assertEqual(cli.main(["retry", "second"], self.env.env, io.StringIO()), 0)
        self.assertTrue(all(job.not_before <= time.time() for _, job in jobs.queued_jobs(self.env.paths, "default")))
        # The earlier part first: a worker that claims the retried one finds nothing ahead waiting.
        self.assertEqual([c.args[1] for c in freed.call_args_list], ["first", "second"])

    def test_retry_refuses_a_job_that_left_the_pending_list_since_the_view(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100, not_before=later))
        real = jobs.queue_scan
        scans = []

        def scan(paths, account, **kw):
            scans.append(account)  # the view's scan first; "second" has started by the next one
            found, whole = real(paths, account, **kw)
            return (found if len(scans) == 1 else [(state, job) for state, job in found if job.id != "second"]), whole

        with patch.object(jobs, "queue_scan", side_effect=scan), \
                patch.object(jobs, "retry_now", wraps=jobs.retry_now) as freed:
            with self.assertRaises(review.Refused) as caught:
                data.retry(self.ctx, "second")
        self.assertEqual((caught.exception.code, freed.call_count), ("not-pending", 0))
        self.assertTrue(all(job.not_before == later for _, job in jobs.queued_jobs(self.env.paths, "default")))

    def test_retry_refuses_while_an_earlier_part_cannot_be_read_or_made_due(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100, not_before=later))
        load, retry_now = jobs._load, jobs.retry_now

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("first"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        def stuck(paths, job_id, now):
            return job_id != "first" and retry_now(paths, job_id, now)

        for name, fake, code in (("_load", unreadable, "earlier-unreadable"),
                                 ("retry_now", stuck, "not-pending")):
            with self.subTest(earlier=name), patch.object(jobs, name, side_effect=fake):
                with self.assertRaises(review.Refused) as caught:
                    data.retry(self.ctx, "second")
                self.assertEqual(caught.exception.code, code)
            self.assertTrue(all(job.not_before == later for _, job in jobs.queued_jobs(self.env.paths, "default")))

    def test_the_queue_names_an_unreadable_file_that_may_hold_an_earlier_part(self):
        import time
        from unittest.mock import patch
        from claudalyst import db, explain, jobs
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        load = jobs._load

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("first"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        cause = explain.reason("earlier-unreadable")
        for reach, shown in ((0, True), (100, False)):  # the ledger covers the start, or not
            if reach:
                db.ledger_skip(self.conn, "s1", reach)
            with self.subTest(reach=reach), patch.object(jobs, "_load", side_effect=unreadable):
                rows = {r["id"]: r["description"] for r in data.queue(self.ctx, time.time()).rows}
                self.assertEqual(rows["second"] == cause, shown)

    def test_queue_and_retry_name_an_unreadable_file_before_an_earlier_part_in_view(self):
        import time
        from unittest.mock import patch
        from claudalyst import explain, jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100), ("third", 200)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        load = jobs._load

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("first"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        with patch.object(jobs, "_load", side_effect=unreadable):
            rows = {r["id"]: r["description"] for r in data.queue(self.ctx, time.time()).rows}
            with self.assertRaises(review.Refused) as caught:
                data.retry(self.ctx, "third")  # "second" is in view before it
        self.assertEqual(rows["third"], explain.reason(caught.exception.code))
        self.assertEqual(caught.exception.code, "earlier-unreadable")

    def test_retry_refuses_while_an_earlier_part_waits_under_another_account(self):
        import time
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset, owner in (("first", 0, "other"), ("second", 100, "default")):
            jobs.enqueue(self.env.paths, make_job(key, account=owner, session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        with self.assertRaises(review.Refused) as caught:
            data.retry(self.ctx, "second")
        self.assertEqual(caught.exception.code, "earlier-elsewhere")
        self.assertTrue(all(job.not_before == later  # neither account's job was made due
                            for _, job in jobs.queued_jobs(self.env.paths, None)))

    def test_retry_never_makes_a_job_due_ahead_of_an_earlier_part_its_scan_missed(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        real = jobs.queue_scan
        scans = []  # type: list

        def scan(paths, account, **kw):
            scans.append(account)  # a reschedule of "first" hides it from Retry's first scan
            found, whole = real(paths, account, **kw)
            return [e for e in found if len(scans) != 2 or e[1].id != "first"], whole

        with patch.object(jobs, "queue_scan", side_effect=scan):
            with self.assertRaises(review.Refused):
                data.retry(self.ctx, "second")
        second = jobs.find_queued(self.env.paths, "second")
        assert second is not None
        self.assertEqual(second.not_before, later)

    def test_retry_past_what_the_ledger_covers_ignores_an_unrelated_unreadable_file(self):
        import time
        from unittest.mock import patch
        from claudalyst import db, jobs
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        db.ledger_skip(self.conn, "s1", 100)
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        jobs.enqueue(self.env.paths, make_job("other", account="default", session_id="s2",
                                              not_before=later))
        load = jobs._load

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("other"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        with patch.object(jobs, "_load", side_effect=unreadable):
            data.retry(self.ctx, "second")
        due = {job.id: job.not_before <= time.time()
               for _, job in jobs.queued_jobs(self.env.paths, "default")}
        self.assertEqual(due, {"first": True, "second": True, "other": False})

    def test_retry_refuses_while_an_earlier_part_is_held_by_an_interrupted_reschedule(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100, not_before=later))
        with patch.object(jobs, "atomic_write_text", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.retry_now(self.env.paths, "first", time.time())  # leaves "first" moving
        with self.assertRaises(review.Refused) as caught:
            data.retry(self.ctx, "second")
        self.assertEqual(caught.exception.code, "not-pending")
        self.assertTrue(all(job.not_before == later for _, job in jobs.queued_jobs(self.env.paths, "default")))

    def test_retry_refuses_while_an_earlier_part_is_due_only_in_an_unpublished_reschedule(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, review
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        for key, offset in (("first", 0), ("second", 100)):
            jobs.enqueue(self.env.paths, make_job(key, account="default", session_id="s1",
                                                  start_offset=offset, end_offset=offset + 100,
                                                  not_before=later))
        with patch.object(jobs, "_publish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                jobs.retry_now(self.env.paths, "first", time.time())  # due, never published
        with self.assertRaises(review.Refused) as caught:
            data.retry(self.ctx, "second")
        self.assertEqual(caught.exception.code, "not-pending")
        second = jobs.find_queued(self.env.paths, "second")
        assert second is not None
        self.assertEqual(second.not_before, later)

    def test_retry_of_a_first_part_ignores_an_unreadable_file_of_another_account(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        jobs.enqueue(self.env.paths, make_job("first", account="default", session_id="s1",
                                              start_offset=0, end_offset=100, not_before=later))
        jobs.enqueue(self.env.paths, make_job("other", account="/elsewhere/.claude",
                                              not_before=later))
        load = jobs._load

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("other"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        with patch.object(jobs, "_load", side_effect=unreadable):
            data.retry(self.ctx, "first")
        first = jobs.find_queued(self.env.paths, "first")
        assert first is not None
        self.assertLessEqual(first.not_before, time.time())

    def test_retry_of_a_merge_job_ignores_an_unreadable_file_of_another_account(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs
        from claudalyst.app import data
        from tests.test_jobs import make_job
        later = time.time() + 3 * 86400
        jobs.enqueue(self.env.paths, make_job("merge", kind="merge", account="default", not_before=later))
        jobs.enqueue(self.env.paths, make_job("other", account="/elsewhere/.claude", not_before=later))
        load = jobs._load

        def unreadable(path, *args, **kwargs):
            if path.name.startswith("other"):
                raise PermissionError("denied")
            return load(path, *args, **kwargs)

        with patch.object(jobs, "_load", side_effect=unreadable):
            data.retry(self.ctx, "merge")
        merge = jobs.find_queued(self.env.paths, "merge")
        assert merge is not None
        self.assertLessEqual(merge.not_before, time.time())

    def test_the_queue_and_home_count_the_budget_of_the_settings_just_read(self):
        import time
        from claudalyst import config
        from claudalyst.app import data
        write = lambda value: self.env.paths.config.write_text('{"hourly_job_budget": %d}' % value, encoding="utf-8")
        low, high = config.RANGES["hourly_job_budget"]
        write(low)
        data.queue(self.ctx, time.time())  # what the open screen read
        write(high)  # another shell raises it
        view = data.queue(self.ctx, time.time())
        self.assertEqual((view.limit, view.left + view.used), (high, high))
        write(low)
        home = data.home(self.ctx)
        self.assertEqual((home["limit"], home["left"] + home["used"]), (low, low))

    def test_the_queue_view_reads_settings_again_only_when_they_change(self):
        import time
        from claudalyst.app import data
        self.env.paths.config.write_text('{"credits": "maybe"}', encoding="utf-8")
        data.queue(self.ctx, time.time())  # the changed file, read once
        log = self.env.paths.logs / "claudalyst.log"
        before = log.read_text(encoding="utf-8") if log.exists() else ""
        for _ in range(2):
            data.queue(self.ctx, time.time())
        after = log.read_text(encoding="utf-8") if log.exists() else ""
        self.assertNotIn("config-invalid", after[len(before):])
        self.env.paths.config.write_text('{"credits": "use"}', encoding="utf-8")  # another shell
        data.queue(self.ctx, time.time())
        self.assertEqual(self.ctx.cfg.credits, "use")

    def test_a_choice_matching_only_the_app_s_old_copy_is_still_saved(self):
        from claudalyst import config
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        self.assertEqual(self.ctx.cfg.credits, "pause")
        self.env.paths.config.write_text('{"credits": "use"}', encoding="utf-8")  # another shell
        screens.set_value(ScriptedUi(["pause"]), self.ctx, "credits")
        self.assertEqual(config.load_config(self.env.paths.config).credits, "pause")

    def test_a_retry_that_fails_keeps_the_account_wait(self):
        import time
        from unittest.mock import patch
        from claudalyst import db, jobs, review, worker
        from claudalyst.app import data
        from tests.test_jobs import make_job
        until = time.time() + 7200
        jobs.enqueue(self.env.paths, make_job("job", account="default", not_before=time.time() + 1800))
        db.meta_set(self.conn, worker._cooldown_key("default"), repr(until))
        with patch.object(jobs, "retry_now", return_value=False):
            with self.assertRaises(review.Refused):
                data.retry(self.ctx, "job")
            self.assertEqual(data.run_now(self.ctx), 0)
        self.assertEqual(worker.cooldown_until(self.conn, "default"), until)

    def test_the_queue_shows_the_very_wait_its_run_would_end(self):
        import time
        from unittest.mock import patch
        from claudalyst import worker
        from claudalyst.app import data
        now = time.time()
        shown = worker._Wait(now + 7200, 0.0, "rejected", now - 60)
        newer = worker._Wait(now + 9000, 0.0, "rejected", now - 10)
        reads = iter([shown])
        with patch.object(worker, "_wait", side_effect=lambda *args: next(reads, newer)):
            view = data.queue(self.ctx, now)
        self.assertEqual((view.cooldown, view.usage_until, view.usage_since),
                         (now + 7200, now + 7200, now - 60))

    def test_a_refusal_committed_while_the_queue_reads_its_wait_never_mixes_with_it(self):
        import time
        from unittest.mock import patch
        from claudalyst import jobs, worker
        from claudalyst.app import data
        from tests.test_jobs import make_job
        now, probe = time.time(), worker._probe
        jobs.enqueue(self.env.paths, make_job("job", account="default", not_before=now + 1800))
        worker._set_usage_wait(self.conn, "default", now + 7200, 0.0, "rejected", now - 60)
        committed = []  # type: list

        def refused_meanwhile(conn, account):
            if not committed:  # refusal B commits between the reads behind the view
                committed.append(True)
                worker._set_usage_wait(self.conn, "default", now + 9000, 0.0, "rejected", now)
            return probe(conn, account)

        with patch.object(worker, "_probe", side_effect=refused_meanwhile):
            view = data.queue(self.ctx, now)
        self.assertEqual(committed, [True])
        self.assertEqual((view.usage_until, view.usage_since), (now + 7200, now - 60))
        data.run_now(self.ctx, view)  # ends only the wait it showed, which B replaced
        self.assertEqual(worker.wait_seen(self.env.paths, self.conn, "default"),
                         (now + 9000, now))

    def test_run_and_retry_never_end_a_wait_recorded_after_the_view_shown(self):
        import time
        from unittest.mock import patch
        from claudalyst import hook, jobs, worker
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_jobs import make_job
        now, real = time.time(), data.queue
        views = []  # type: list

        def view_then_refused(ctx, at):
            views.append(real(ctx, at))
            if len(views) == 1:  # refused again once the first view is shown
                worker._set_usage_wait(self.conn, "default", now + 7200, 0.0, "rejected", now)
            return views[-1]

        for picks in (["run", "back"], ["job", "retry", "back"]):
            with self.subTest(picks=picks):
                views.clear()
                jobs.enqueue(self.env.paths, make_job("job", account="default",
                                                      not_before=now + 1800))
                worker._set_usage_wait(self.conn, "default", now + 7200, 0.0, "rejected", now - 60)
                with patch.object(data, "queue", side_effect=view_then_refused), \
                        patch.object(hook, "spawn_worker", return_value=True):
                    screens.queue_screen(ScriptedUi(picks), self.ctx)
                self.assertEqual(worker.wait_seen(self.env.paths, self.conn, "default"),
                                 (now + 7200, now))
                for path in self.env.paths.jobs_pending.glob("*.json"):
                    path.unlink()

    def test_plan_usage_shows_what_has_not_reset(self):
        from claudalyst import explain
        now = 1_000_000.0
        usage = {"billed_until": now + 60,
                 "windows": {"seven_day": [0.23, now + 9000], "five_hour": [0.9, now - 1]}}
        self.assertEqual(explain.plan_usage(usage, now, resets=False), "Weekly 23%  ·  on credits")
        self.assertIn(explain.clock(now + 9000), explain.plan_usage(usage, now) or "")
        self.assertIsNone(explain.plan_usage({"windows": {}}, now))

    def test_retry_and_run_start_the_worker_without_asking(self):
        import time
        from unittest.mock import patch
        from claudalyst import hook, jobs
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_jobs import make_job
        jobs.enqueue(self.env.paths, make_job("job", account="default", not_before=time.time()+1800))
        with patch.object(hook, "spawn_worker") as spawn:
            screens.queue_screen(ScriptedUi(["job", "retry", "run", "back"]), self.ctx)
        self.assertEqual(spawn.call_count, 2)
        self.assertLessEqual(jobs.queued_jobs(self.env.paths, "default")[0][1].not_before,time.time())
        from claudalyst import cli
        jobs.enqueue(self.env.paths, make_job("later", account="default", not_before=time.time() + 1800))
        with patch.object(hook, "spawn_worker", return_value=True):
            self.assertEqual(cli.main(["run"], self.env.env, io.StringIO()), 0)  # as the Run action does
        self.assertTrue(all(job.not_before <= time.time() for _, job in jobs.queued_jobs(self.env.paths, "default")))

    def test_an_action_on_a_busy_store_reports_and_changes_nothing(self):
        from unittest.mock import patch
        from claudalyst import cli
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        from tests.test_items import stored
        a = self.rule("Keep")
        selection = self.selection(a)
        cli._write_settings(self.ctx, {})
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            ui = ScriptedUi(["browse", selection, "remove", True, "quit"])
            with patch.object(cli, "BUSY_TIMEOUT_S", 0.001):
                self.assertEqual(screens.run(ui, self.ctx), 0)
            self.assertIn("busy", ui.buffer.getvalue())
            self.assertEqual(stored(self.conn,a.id).revision, a.revision)
        finally:
            self.conn.rollback()

    def test_open_pause_is_resumable_and_preview_never_scans_while_paused(self):
        from unittest.mock import patch
        from claudalyst import cli, db, review
        from claudalyst.app import data
        db.repo_put(self.conn, db.RepoRow(self.repo.id,"remote","test",self.repo.root,None))
        db.pause_begin(self.conn,self.repo.id)
        self.assertTrue(data.home(self.ctx)["paused"])
        with patch.object(cli, "discover_sessions", side_effect=AssertionError("scanned")), self.assertRaises(review.Refused):
            data.backfill_preview(self.ctx, 1)

    def test_setup_succeeds_when_optional_backfill_is_unavailable(self):
        import json
        from unittest.mock import patch
        from claudalyst import cli, config, db, settings
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi, Ui
        fields = (*config.CHOICES, "hourly_job_budget")
        answers = [screens.value_text(self.ctx.cfg, key) for key in fields] + [False]
        for reason in ("excluded", "paused"):
            with self.subTest(reason=reason):
                settings_file = self.ctx.paths.config
                settings_file.write_text(json.dumps({"exclude_globs": [self.repo.root] if reason == "excluded" else []}),
                                         encoding="utf-8")
                self.assertFalse(settings.initialized(settings_file))
                if reason == "paused":
                    db.pause_begin(self.conn, self.repo.id)
                ui = ScriptedUi(answers)
                with patch.object(Ui, "for_streams", return_value=ui):
                    self.assertEqual(cli.main(["init"], self.env.env, io.StringIO()), 0)
                self.assertTrue(settings.initialized(self.ctx.paths.config))
                self.assertIn("skipped", ui.buffer.getvalue().lower())
                self.assertIn(reason, ui.buffer.getvalue().lower())

    def test_setup_retains_foreign_launcher_and_continues_to_past_sessions(self):
        from claudalyst import config, explain, settings
        from claudalyst.app import launcher, screens
        from claudalyst.app.ui import ScriptedUi
        target = launcher.path(self.env.home)
        target.parent.mkdir(parents=True)
        target.write_text("personal command", encoding="utf-8")
        fields = (*config.CHOICES, "hourly_job_budget")
        ui = ScriptedUi([screens.value_text(self.ctx.cfg, key) for key in fields] + [True, "back"])
        screens.init_flow(ui, self.ctx)
        self.assertTrue(settings.initialized(self.ctx.paths.config))
        self.assertEqual(target.read_text(encoding="utf-8"), "personal command")
        self.assertIn(explain.reason("launcher-exists"), ui.buffer.getvalue())
        self.assertIn("Learn from past sessions", ui.buffer.getvalue())

    def test_job_log_explains_the_selected_job_only(self):
        from claudalyst.app import data
        from claudalyst.log import log
        log(self.env.paths, "job-finished", job="one", code="error_max_turns")
        log(self.env.paths, "job-finished", job="two", code="other")
        self.assertEqual(len(data.job_log(self.ctx,"one")), 1)
        self.assertFalse(data.job_log(self.ctx,"absent"))

    def test_home_outside_a_repository(self):
        from dataclasses import replace
        from unittest.mock import patch
        from claudalyst import cli
        from claudalyst.app import data
        self.rule("Local")
        self.rule("Personal", True)
        with patch_shared(cli, "resolve_repo", return_value=replace(self.repo, git_top=False)):
            # The folder's own rules load at session start, so Browse shows them too.
            self.assertEqual(sorted(r.title for r in data.items_page(self.ctx,"all",1).rows),
                             ["Local", "Personal"])
            self.assertEqual(data.home(self.ctx)["repository"], "Outside a repository")

    def test_home_reports_the_installed_version(self):
        from claudalyst import lifecycle
        from claudalyst.app import data
        self.assertEqual(data.home(self.ctx)["version"], lifecycle.version())

    def tagged_rules(self):
        """A rule never shown, one changed since it was seen, and one seen since its last change."""
        from claudalyst import items, review
        fresh, seen, quiet = self.rule("Fresh"), self.rule("Seen"), self.rule("Quiet")
        review.mark_seen(self.conn, [seen.id, quiet.id])
        items.record_change(self.conn, seen.id, None, "updated", 50)
        return fresh, seen, quiet

    def test_browse_rows_tag_new_and_changed_learnings(self):
        from claudalyst import db
        from claudalyst.app import data
        fresh, seen, quiet = self.tagged_rules()
        rows = {r.id: r for r in data.browse_rows(self.ctx, data.NO_FILTERS, "updated")[0]}
        self.assertEqual((rows[fresh.id].seen, rows[seen.id].seen, rows[quiet.id].seen),
                         ("new", "changed", ""))
        self.assertEqual(rows[seen.id].through, db.newest_change(self.conn, seen.id))

    def test_learning_cells_show_the_tag_or_a_dot(self):
        from claudalyst.app import data, display
        row = data.ItemRow("r-000000000001", "unconfirmed", "Fresh", "this repository", "rule",
                           0, 1, "new", 5)
        self.assertIn(("class:accent", display.cell("New", 7, pad=True)),
                      display.learning_cells(row, 80))
        changed = data.ItemRow(*row.__dict__.values())
        changed.seen = "changed"
        self.assertIn(("class:scope", display.cell("Changed", 7, pad=True)),
                      display.learning_cells(changed, 80))
        narrow = display.learning_cells(row, 40)
        self.assertTrue(narrow[0][1].startswith("• Fresh"))
        self.assertIn(("class:columns", display.cell("", 7, pad=True)),
                      display.learning_cells(None, 80))

    def test_plain_browse_labels_show_the_tag(self):
        self.tagged_rules()
        out = self.browse(["back"])
        self.assertIn("New  unconfirmed  Fresh", out)
        self.assertIn("Changed  unconfirmed  Seen", out)
        self.assertIn("unconfirmed  Quiet", out)
        self.assertNotIn("New  unconfirmed  Quiet", out)

    def pending(self):
        from claudalyst import db
        return [row["item_id"] for row in db.review_pending(self.conn, "repo")]

    def test_leaving_browse_marks_only_the_rows_it_showed(self):
        from claudalyst import items
        from claudalyst.app import data
        from tests.test_items import make
        rules = [make(title="Rule %d" % n, text="Rule %d" % n, repos=["repo"], origin_repo="repo",
                      created=n, updated=n) for n in range(1, data.ITEMS_PER_PAGE + 2)]
        for rule in rules:
            items.put(self.conn, rule)
        self.browse(["back"])
        self.assertEqual(self.pending(), [rules[0].id])  # the oldest was on page 2, never shown

    def test_marks_go_through_the_recorded_change_only(self):
        from claudalyst import db, items
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        rule = self.rule("Shown")
        through = db.newest_change(self.conn, rule.id)
        conn = self.conn

        class ChangedMeanwhile(ScriptedUi):
            def learning_menu(self, rows, actions, **kwargs):
                items.record_change(conn, rule.id, None, "updated", 60)  # arrives while it is open
                return "back"

        screens.browse(ChangedMeanwhile([]), self.ctx)
        self.assertEqual(db.review_mark(self.conn, rule.id), through)
        self.assertEqual(self.pending(), [rule.id])

    def test_quitting_from_browse_still_marks_what_it_showed(self):
        from claudalyst.app.ui import Canceled
        self.rule("Shown")
        with self.assertRaises(Canceled):
            self.browse([])
        self.assertEqual(self.pending(), [])

    def test_acting_on_selected_rows_marks_them_seen(self):
        rule = self.rule("Confirm me")
        self.browse([("filter", "state", "unconfirmed"), self.selection(rule), "confirm", "back"])
        self.assertEqual(self.pending(), [])  # its own confirmation does not come back as Changed

    def test_an_unmeasured_first_page_is_not_recorded(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi

        class Measuring(ScriptedUi):
            measures = True  # its pages count once measured; this one never is

        rule = self.rule("Never drawn")
        screens.browse(Measuring(["back"]), self.ctx)
        self.assertEqual(self.pending(), [rule.id])

    def browse_hint(self):
        from claudalyst.app import data, screens
        return {key: hint for key, _, hint in screens.home_options(data.home(self.ctx))}["browse"]

    def test_home_counts_new_and_changed_learnings(self):
        from claudalyst.app import data, screens
        from claudalyst.app.ui import ScriptedUi
        self.tagged_rules()
        self.assertIn("3 learnings, 1 new, 1 changed", self.browse_hint())
        home = data.home(self.ctx)
        self.assertEqual(home["new"] + home["changed"], len(self.pending()))
        ui = ScriptedUi([])
        screens.summary(ui, self.ctx)
        self.assertIn("1 new, 1 changed", ui.buffer.getvalue())

    def test_home_hides_zero_counts(self):
        from claudalyst import review
        review.mark_seen(self.conn, [self.rule("Seen").id])
        hint = self.browse_hint()
        self.assertNotIn(" new", hint)
        self.assertNotIn("changed", hint)

    def test_removing_from_the_detail_screen_does_not_come_back_changed(self):
        rule = self.rule("Gone")
        self.browse([rule.id, "remove", True, "back"])
        self.assertEqual(self.pending(), [])

    def test_a_persons_own_removal_and_restore_are_seen(self):
        from claudalyst import review
        rule = self.rule("Back again")
        review.mark_seen(self.conn, [rule.id])
        review.remove(self.conn, self.env.paths, rule.id, "repo")
        self.assertEqual(self.pending(), [])
        review.restore(self.conn, self.env.paths, rule.id, "repo")
        self.assertEqual(self.pending(), [])

    def test_an_archived_learning_is_not_counted_where_browse_cannot_show_it(self):
        from claudalyst import db, hook, items, review
        from claudalyst.app import data
        kept, archived = self.rule("Kept"), self.rule("Archived")
        review.mark_seen(self.conn, [kept.id, archived.id])
        items.set_status(self.conn, archived.id, "archived")
        home = data.home(self.ctx)
        self.assertEqual((home["new"], home["changed"]), (0, 0))
        self.assertIsNone(hook._notice(self.conn, ["repo"], True))  # the session line agrees
        self.assertEqual([r["item_id"] for r in db.review_pending(self.conn)], [archived.id])

    def test_a_measured_page_is_marked_when_browse_is_left(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi

        class Measuring(ScriptedUi):
            measures = True

            def learning_menu(self, rows, actions, *, navigate=None, drawn=None, **kwargs):
                assert navigate is not None and drawn is not None
                rows, *_ = navigate("fit", lines=20, focus=None)  # as before a frame
                drawn([r.id for r in rows])  # and after it
                return "back"

        self.rule("Drawn")
        screens.browse(Measuring([]), self.ctx)
        self.assertEqual(self.pending(), [])

    def test_a_row_below_a_tiny_list_area_keeps_its_tag(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi

        class Tiny(ScriptedUi):
            measures = True

            def learning_menu(self, rows, actions, *, navigate=None, drawn=None, **kwargs):
                assert navigate is not None and drawn is not None
                rows, *_ = navigate("fit", lines=2, focus=None)  # room for two rows of the three
                drawn([r.id for r in rows[:2]])
                return "back"

        [self.rule("Rule %d" % n) for n in range(3)]
        screens.browse(Tiny([]), self.ctx)
        self.assertEqual(len(self.pending()), 1)

    def test_a_row_the_cursor_scrolls_into_view_loses_its_tag(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi

        class Scrolled(ScriptedUi):
            measures = True

            def learning_menu(self, rows, actions, *, navigate=None, drawn=None, **kwargs):
                assert navigate is not None and drawn is not None
                rows, *_ = navigate("fit", lines=2, focus=None)
                drawn([r.id for r in rows[:2]])
                drawn([r.id for r in rows[1:3]])  # the cursor moved down past the list area
                return "back"

        [self.rule("Rule %d" % n) for n in range(3)]
        screens.browse(Scrolled([]), self.ctx)
        self.assertEqual(self.pending(), [])

    def test_a_change_landing_after_a_browse_action_keeps_its_tag(self):
        from unittest.mock import patch
        from claudalyst import items, review
        rule = self.rule("Confirm me")
        files, conn = review._files, self.conn

        def files_then_evidence(*args):
            files(*args)
            items.record_change(conn, rule.id, None, "evidence", 70)  # a worker, right after

        with patch.object(review, "_files", files_then_evidence):
            self.browse([("filter", "state", "unconfirmed"), self.selection(rule), "confirm",
                         "back"])
        self.assertEqual(self.pending(), [rule.id])

    def test_leaving_browse_while_the_store_is_busy_returns_quietly(self):
        import sqlite3
        from unittest.mock import patch
        from claudalyst.app import data
        from claudalyst.app.ui import Canceled
        rule = self.rule("Shown")
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorname = "SQLITE_BUSY"  # type: ignore[attr-defined]
        with patch.object(data, "mark_shown", side_effect=busy):
            self.browse(["back"])
            with self.assertRaises(Canceled):  # what ended Browse reaches the caller
                self.browse([])
        self.assertEqual(self.pending(), [rule.id])  # the tag stays for next time

    def test_home_counts_changes_when_no_live_learning_remains(self):
        from claudalyst import items, review
        rule = self.rule("Gone")
        review.mark_seen(self.conn, [rule.id])
        items.tombstone(self.conn, rule, "repo")  # removed from another session
        self.assertIn("1 changed", self.browse_hint())

    def test_list_json_carries_no_tags(self):
        import json
        from claudalyst import cli
        self.rule("Listed")
        out = io.StringIO()
        self.assertEqual(cli.main(["list", "--json"], self.env.env, out, io.StringIO()), 0)
        [row] = json.loads(out.getvalue())["rows"]
        self.assertFalse({"seen", "through"} & set(row))

    def test_browse_reads_its_rows_and_their_tags_from_one_state(self):
        from unittest.mock import patch
        from claudalyst import db, items
        from claudalyst.app import data
        rule = self.rule("Before")
        shown = db.newest_change(self.conn, rule.id)
        unseen, conn = data.unseen, self.conn

        def changed_meanwhile(*args):
            items.record_change(conn, rule.id, None, "updated", 80)  # a worker, between reads
            return unseen(*args)

        with patch.object(data, "unseen", side_effect=changed_meanwhile):
            rows, _ = data.browse_rows(self.ctx, dict(data.NO_FILTERS), "updated")
        self.assertEqual({r.id: r.through for r in rows}[rule.id], shown)

    def test_actions_offered_fit_the_learning_state(self):
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        offered = []

        class RecordingUi(ScriptedUi):
            def select(self, message, options, initial=None, **kwargs):
                if message in ("Selected learnings", "Learning details"):
                    offered.append({key for key, _, _ in options})
                return super().select(message, options, initial, **kwargs)

        a, b = self.rule("Lint"), self.rule("Test")
        self.browse([self.selection(a, b), "confirm", "back"])
        offered.clear()
        screens.browse(RecordingUi([self.selection(a, b), "back", a.id, "back", "back"]), self.ctx)
        self.assertEqual([("confirm" in keys, "remove" in keys) for keys in offered], [(False, True)] * 2)

    def test_pause_and_resume_ask_once_first(self):
        from unittest.mock import patch
        from claudalyst import cli
        from claudalyst.app import screens
        from claudalyst.app.ui import ScriptedUi
        with patch.object(cli, "_pause") as pause:
            screens.pause_resume(ScriptedUi([False]), self.ctx)
            pause.assert_not_called()
            screens.pause_resume(ScriptedUi([True]), self.ctx)
        self.assertIs(pause.call_args.args[3], True)

    def test_queue_columns_align_for_jobs_and_runs(self):
        from claudalyst.app import display, screens
        job = dict(kind="segment", state="pending", description="Ready to run", created_at=0)
        run = dict(kind="polish", outcome="done", summary={"applied": 3}, started_at=0, duration=4.2,
                   reason=None, code=None)
        for size in (30, 48, 96):
            headings = [display.width(t) for _, t in display.table_cells(screens.QUEUE_COLUMNS, None, size)]
            for row in (screens.job_row(job), screens.run_row(run)):
                cells = display.table_cells(screens.QUEUE_COLUMNS, row, size)
                self.assertEqual([display.width(t) for _, t in cells], headings)
                self.assertLessEqual(sum(headings), size)

    def test_run_kind_is_recorded_or_told_from_the_job(self):
        from claudalyst import polish
        from claudalyst.app import data
        self.assertEqual(data.run_kind("x", {"kind": "merge", "applied": 1}), "merge")
        self.assertEqual(data.run_kind("seg-0123", {"applied": 1}), "segment")
        self.assertEqual(data.run_kind("1796-ab", {"applied": 1}), polish.KIND)
        self.assertEqual(data.run_kind("1796-ab", {}), "merge")

    def test_plain_queue_heads_each_table_and_aligns_it(self):
        import time
        from claudalyst import jobs
        from claudalyst.app import data, screens
        from claudalyst.app.ui import Ui
        from tests.test_jobs import make_job
        jobs.enqueue(self.env.paths, make_job("job", account="default", not_before=time.time() + 600))
        out = io.StringIO()
        screens.queue_rows(Ui(io.StringIO(), out), data.queue(self.ctx, time.time()))
        lines = out.getvalue().splitlines()
        queued, runs = lines.index("Queued"), lines.index("Recent runs")
        header, row = lines[queued + 1], lines[queued + 2]
        self.assertEqual(row.index("Learn"), header.index("Kind"))
        self.assertEqual(row.index("job"), header.index("Job"))
        self.assertLess(queued, runs)


class UiTest(unittest.TestCase):
    def setUp(self):
        from tests.helpers import temp_env
        cm = temp_env()
        cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

    def test_escape_never_leaves_the_home_screen(self):
        from claudalyst.app.ui import InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())  # puts the pinned UI libraries on the path first
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("\x1bq")
            picked = ui.select("Home", [("browse", "Browse", ""), ("quit", "Exit", "")],
                               shortcuts=(("q", "quit", "Quit"),))
        self.assertEqual(picked, "quit")

    def test_right_opens_the_focused_entry_and_left_goes_back(self):
        from claudalyst.app.ui import Back, InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())  # puts the pinned UI libraries on the path first
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        menu = [("browse", "Browse", ""), ("runs", "Runs", "")]
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("j\x1b[C")
            self.assertEqual(ui.select("Menu", menu), "runs")
            keyboard.send_text("\x1b[D")
            with self.assertRaises(Back):
                ui.select("Menu", menu)
            keyboard.send_text("\x1b[Dq")  # Left never leaves the home screen either
            self.assertEqual(ui.select("Home", menu + [("quit", "Exit", "")],
                                       shortcuts=(("q", "quit", "Quit"),)), "quit")

    def test_letter_shortcuts_ignore_caps_lock(self):
        from claudalyst.app.ui import InteractiveUi
        ui = InteractiveUi(stdout=io.StringIO())  # puts the pinned UI libraries on the path first
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()):
            keyboard.send_text("B")
            picked = ui.select("Home", [("browse", "Browse", ""), ("quit", "Exit", "")],
                               shortcuts=(("b", "browse", "Browse"), ("q", "quit", "Quit")))
        self.assertEqual(picked, "browse")

    def test_pages_fit_the_room_they_get(self):
        import math
        from claudalyst.app import data, screens
        for room in range(8, 50):
            for total in (0, 1, 11, 47, 300):
                for fixed in (0, 1, 2):
                    per_page = screens.rows_per_page(room, total, fixed)
                    pages = max(1, math.ceil(total / per_page))
                    actions = fixed + (2 if pages > 1 else 0)
                    used = min(per_page, total) + (actions + 1 if actions else 0)
                    self.assertLessEqual(used, room)
                    if pages > 1:  # a full page leaves no line unused
                        self.assertEqual(used, room)
        self.assertEqual(screens.rows_per_page(None, 300, 1), data.ITEMS_PER_PAGE)

    def test_plain_tables_align_every_column(self):
        from claudalyst.app import display
        lines = display.plain_table(("Kind", "Title", "Scope"),
                                    [("Learn", "界界 wide", "x"), ("Details", "short", "everywhere")])
        column = display.width(lines[0][:lines[0].index("Scope")])
        for line, value in zip(lines, ("Scope", "x", "everywhere")):
            self.assertEqual(display.width(line[:line.rindex(value)]), column)

    def test_pipe_is_plain_and_never_prompts(self):
        out = io.StringIO()
        ui = Ui.for_streams(io.StringIO(), out, {})
        ui.note("Example", ["[bold]x[/]\x1b"])
        self.assertIn("[bold]x[/]", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())
        with self.assertRaises(NotInteractive):
            ui.confirm("Continue?")



class HeaderTest(unittest.TestCase):
    HOME = {"running": 0, "paused": False, "repository": "example.test/project", "version": "0.3.1"}

    def render(self, columns, rows=30, **changes):
        from claudalyst.app import display
        tokens = display.header({**self.HOME, **changes}, columns, rows)
        return tokens, "".join(text for _, text in tokens)

    def test_the_version_sits_under_the_name(self):
        tokens, text = self.render(100)
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertIn("Claudalyst", lines[0])
        self.assertIn("Learning on", lines[0])
        self.assertTrue(lines[1].rstrip().endswith("0.3.1"))
        self.assertIn("example.test/project", lines[2])
        self.assertIn(("class:muted", "  0.3.1"), tokens)

    def test_an_unknown_version_is_not_shown(self):
        _, text = self.render(100, version="unknown")
        self.assertNotIn("unknown", text)
        self.assertEqual(len(text.split("\n")), 3)

    def test_a_narrow_header_puts_the_version_after_the_name(self):
        _, text = self.render(44)
        self.assertIn("Claudalyst 0.3.1", text.split("\n")[0])

    def test_a_narrow_header_drops_a_version_that_does_not_fit(self):
        _, text = self.render(30)
        self.assertNotIn("0.3.1", text)
        self.assertTrue(text.split("\n")[0].startswith("  Ͼ  Claudalyst"))

    def test_a_narrow_header_keeps_its_status_and_shows_the_version_only_where_both_fit(self):
        from claudalyst.app import display
        fits = display.width("  Ͼ  Claudalyst 0.3.1  Learning on")
        for columns, shown in ((fits, True), (fits - 1, False)):
            with self.subTest(columns=columns):
                line = self.render(columns)[1].split("\n")[0]
                self.assertIn("Learning on", line)
                self.assertEqual("0.3.1" in line, shown)
