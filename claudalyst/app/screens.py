"""Repository learning, queue and setup screens."""
import difflib
import io
import sqlite3
import time
from contextlib import closing, suppress
from typing import Dict, NamedTuple

from .. import cli, config, db, explain, hook, items, polish, review, settings as preferences, worker
from . import data, display
from .ui import Back, Canceled, Find, Selection, Ui


def options(*pairs):
    return [(key, label, "") for key, label in pairs]


BACK = ("back", "Back")
QUEUE_COLUMNS = (display.Column("Kind", "scope", 8), display.Column("Status", "title"),
                 display.Column("When", "muted", 9, 40), display.Column("Took", "muted", 8, 58))
PROPOSAL_COLUMNS = (display.Column("Skill", "title"), display.Column("Changes", "accent", 24, 45),
                    display.Column("Repository", "scope", 26, 82))
SETTING_COLUMNS = (display.Column("Group", "heading", 8, 84), display.Column("Setting", "title"),
                   display.Column("Value", "accent", 17, 24), display.Column("Purpose", "muted", 42, 74))
SETTING_GROUPS = (
    ("Models", ("screen_model", "screen_effort", "write_model", "write_effort", "model_timeout_s")),
    ("Pace", ("hourly_job_budget", "credits", "max_workers", "reclaim_minutes")),
    ("Learning", ("min_user_turns", "candidate_cap", "candidates_elsewhere_max", "readme_chars", "exclude_globs")),
    ("Rules", ("personal_rules", "user_rule_budget", "repo_rule_budget", "rule_stale_days")),
    ("Skills", ("prefix", "max_skills_per_repo", "trigger_test", "shared_edits", "edits_confirm", "git_exclude",
                "unconfirmed_skill_stale_days", "confirmed_skill_stale_days", "upkeep_interval_days")),
)
SETTING_LABELS = {
    "screen_model": "Screening model", "screen_effort": "Screening effort",
    "write_model": "Writing model", "write_effort": "Writing effort",
    "model_timeout_s": "Model timeout", "hourly_job_budget": "Jobs per hour",
    "max_workers": "Workers at once", "reclaim_minutes": "Stale job after",
    "min_user_turns": "Typed turns needed", "candidate_cap": "Lessons per session part",
    "candidates_elsewhere_max": "Related learnings shown", "readme_chars": "README context",
    "exclude_globs": "Excluded repositories", "personal_rules": "Everywhere rules start",
    "user_rule_budget": "Everywhere rule space", "repo_rule_budget": "Repository rule space",
    "rule_stale_days": "Rule goes stale", "prefix": "Skill folder prefix",
    "max_skills_per_repo": "Skills per repository", "trigger_test": "Check skill triggers",
    "shared_edits": "Edits to shared skills", "edits_confirm": "Review skill edits",
    "git_exclude": "Hide skill folders from Git", "credits": "At a plan limit",
    "unconfirmed_skill_stale_days": "Unconfirmed skill stale",
    "confirmed_skill_stale_days": "Confirmed skill stale", "upkeep_interval_days": "Upkeep interval",
}
MODEL_CHOICES = ("sonnet", "opus", "haiku")
EFFORT_CHOICES = ("low", "medium", "high", "xhigh", "max")

SETTING_PURPOSES = {
    "screen_model": "Model that identifies lessons",
    "screen_effort": "Reasoning effort for screening",
    "write_model": "Model that writes learnings",
    "write_effort": "Reasoning effort for writing",
    "hourly_job_budget": "Jobs this account can start per hour",
    "min_user_turns": "Typed turns needed to learn",
    "candidate_cap": "Lessons considered per session part",
    "prefix": "Prefix for learned skill folders",
    "user_rule_budget": "Characters for everywhere rules",
    "repo_rule_budget": "Characters for repository rules",
    "trigger_test": "Check when learned skills should run",
    "exclude_globs": "Skip matching repository names or paths",
    "max_skills_per_repo": "Learned skills per repository",
    "reclaim_minutes": "Minutes before reclaiming stale jobs",
    "max_workers": "Concurrent workers across accounts",
    "unconfirmed_skill_stale_days": "Days until unconfirmed skills go stale",
    "confirmed_skill_stale_days": "Days until confirmed skills go stale",
    "rule_stale_days": "Days until rules go stale",
    "upkeep_interval_days": "Days between upkeep passes",
    "candidates_elsewhere_max": "Relevant learnings from other repositories",
    "readme_chars": "README characters used as context",
    "model_timeout_s": "Seconds allowed per model call",
    "shared_edits": "Apply edits locally or everywhere",
    "edits_confirm": "Decide how skill edits are reviewed",
    "personal_rules": "When everywhere rules take effect",
    "git_exclude": "Hide learned skill folders from Git",
    "credits": "Pause or use credits at a plan limit",
    "limits.reply": "Characters retained from a reply",
    "limits.command": "Characters retained from a command",
    "limits.command_run": "Command records retained together",
    "limits.error": "Characters retained from an error",
    "limits.paste": "Characters retained from pasted text",
    "limits.chunk": "Maximum characters per model chunk",
}


def unseen_counts(home, lead):
    """The unseen counts after `lead`, as in "2 new, 5 changed", leaving out a zero count; empty
    when both are zero."""
    parts = ["%d %s" % (home[key], key) for key in ("new", "changed") if home[key]]
    return lead + ", ".join(parts) if parts else ""


def summary(ui, ctx):
    home = data.home(ctx)
    counts = ", ".join("%d %s" % (n, label) for label, n in home["learnings"].items())
    last = home["last_run"]
    ui.note(home["repository"], [
        "Learnings  %s%s | %d proposed edits" % (counts or "None yet", unseen_counts(home, " | "),
                                                 home["proposals"]),
        "Queue      %d waiting, %d running" % (home["waiting"], home["running"]),
        "Last run   " + (last["started"] + "  " + last["outcome"] if last else "None yet"),
        "Limits     %d of %d jobs left this hour" % (home["left"], home["limit"]) +
        ("  ·  Plan " + home["plan"] if home["plan"] else ""),
        "Learning   " + ("Paused" if home["paused"] else "On") +
        (" | Settings chosen" if home["initialized"] else " | Setup available")]
        + unseen_folder_lines(home))
    return home


def unseen_folder_lines(home):
    """The note shown while no session from this shell's Claude Code folder has run Claudalyst:
    a folder that shares another's plugin list can still not load the plugin."""
    folder = home.get("unseen_folder")
    if not folder:
        return []
    return ["Sessions   None from %s has run Claudalyst yet. If /claudalyst:learn is missing "
            "in its sessions, install it there:" % folder,
            "           " + home["install_command"]]


HOME_KEYS = (("b", "browse", "Browse"), ("r", "queue", "Runs"), ("s", "settings", "Settings"),
             ("p", "pause", "Pause"), ("l", "backfill", "Past sessions"), ("q", "quit", "Quit"))


def home_options(home):
    """The home menu, each entry saying where things stand rather than what the screen is."""
    total = sum(home["learnings"].values())
    learned = ("%d learnings" % total + unseen_counts(home, ", ")
               + (", %d to review" % home["unconfirmed"] if home["unconfirmed"] else "")
               if total or unseen_counts(home, "") else "Nothing learned yet")
    if home["proposals"]:
        learned += ", %d proposed edits" % home["proposals"]
    if home["waiting"] or home["running"]:
        work = "%d queued, %d running" % (home["waiting"], home["running"])
    else:
        work = "Idle, last run " + display.last_run(home["last_run"]) if home["last_run"] else "Nothing has run yet"
    if home["plan"]:
        work += ", plan " + home["plan"].replace("  ·  ", ", ")
    return [
        ("browse", "Browse learnings", learned),
        ("queue", "Queue and runs", work),
        ("settings", "Settings", "Models, pace and behavior"),
        ("pause", "Resume learning" if home["paused"] else "Pause learning",
         "Paused in this repository" if home["paused"] else "On in this repository"),
        ("backfill", "Learn from past sessions", "Queue earlier sessions of this repository"),
        ("quit", "Exit", "")]


class LaunchResult(NamedTuple):
    started: bool
    message: str


def launch(ctx, job_id=None) -> LaunchResult:
    """Start a worker for queued work and explain any wait for its next attempt."""
    now = time.time()
    view = data.queue(ctx, now)
    wake = "Start a Claude session or use claudalyst run to try again."
    if not hook.spawn_worker(cli._hook_context(ctx), data.account(ctx)):
        return LaunchResult(False, explain.reason("worker-spawn-failed") + " " + wake)
    slot = min((r["budget_frees_at"] or 0 for r in view.rows
                if r["state"] == "pending" and (job_id is None or r["id"] == job_id)),
               default=view.frees_at or 0)
    held = view.held or 0
    eligible = max(view.cooldown or 0, held, slot)
    if eligible > now and eligible == held:
        return LaunchResult(True, "Paused after a call billed to credits until %s. Set credits to "
                                  "use to keep learning on credits now." % explain.clock(held))
    if eligible > now:
        limit = "usage limit" if eligible == view.cooldown else "hourly limit"
        message = "Earliest eligible time under the %s is %s. %s" % (limit, explain.clock(eligible), wake)
        return LaunchResult(True, message)
    return LaunchResult(True, "Worker started.")


def run(ui: Ui, ctx) -> int:
    with ui.workspace(ctx):
        return _home_loop(ui, ctx)


def _home_loop(ui: Ui, ctx) -> int:
    try:
        if ui.interactive and not preferences.initialized(ctx.paths.config):
            with suppress(Back):
                init_flow(ui, ctx)
        initial = None
        while True:
            if ui.in_workspace:
                home = data.home(ctx)
            else:
                with ui.frame("Claudalyst"):
                    home = summary(ui, ctx)
            if not ui.interactive:
                ui.line("Commands: " + ", ".join(sorted(cli.COMMANDS)))
                return 0
            try:
                choice = ui.select("Home", home_options(home), initial, shortcuts=HOME_KEYS)
            except Back:  # Escape never leaves the app; q and Exit do
                continue
            if choice == "quit":
                return 0
            initial = choice
            try:
                {"browse": browse, "queue": queue_screen, "settings": settings,
                 "pause": pause_resume, "backfill": backfill}[choice](ui, ctx)
            except Canceled:
                continue
            except (review.Refused, items.Conflict) as exc:
                ui.line(explain.reason(exc.code) if isinstance(exc, review.Refused) else "Item changed. Open it again.")
            except sqlite3.OperationalError as exc:
                if not db.is_busy(exc):
                    raise
                ui.line("The store is busy. Try again.")
    except (Canceled, KeyboardInterrupt):
        return 0


MIN_PAGE_ROWS = 3


def rows_per_page(room, total, fixed):
    """Learnings per page when the list gets `room` lines and `fixed` actions sit below it,
    under a rule: every row when they fit, else what fits beside the two page actions. With
    no measured room (piped output, tests) pages hold `data.ITEMS_PER_PAGE`."""
    if room is None:
        return data.ITEMS_PER_PAGE
    below = fixed + 1 if fixed else 0
    if total + below <= room:
        return max(1, total)
    return max(MIN_PAGE_ROWS, room - fixed - 3)


def filter_caption(filters, shown, total):
    active = [data.FACETS[facet][value] for facet, value in filters.items() if value != "all"]
    return "Filter: %s (%d of %d)" % (", ".join(active) or "All", shown, total)


def browse(ui, ctx):
    """Browse learnings. The tagged rows shown are marked seen when Browse is left, however it
    is left, through the change each was shown at: every row of each page, or on a screen that
    measures its pages, the rows it reports drawn, those the cursor scrolled into view included,
    so rows never drawn keep their tag."""
    shown = {}  # type: Dict[str, int]
    try:
        _browse(ui, ctx, shown)
    finally:
        try:
            data.mark_shown(ctx, shown)
        except sqlite3.OperationalError as exc:
            if not db.is_busy(exc):
                raise  # a busy store keeps the tags for next time, never ending Browse badly


def _browse(ui, ctx, shown):
    page, sort = 1, "updated"
    filters = dict(data.NO_FILTERS)
    room = None  # lines the list gets on screen, measured by the interactive app
    initial = None
    marked = {}
    find = Find()
    all_rows, needs_details = data.browse_rows(ctx, filters, sort)
    total = data.filter_counts(ctx, filters).total
    has_proposals = bool(data.proposals(ctx, 1)[0])

    def view(anchor=None):
        nonlocal page
        matching = [r for r in all_rows if find.matches((r.title, r.id, r.kind, r.state, r.scope))]
        polishing = needs_details and not find.query
        proposing = has_proposals and not find.query
        per_page = rows_per_page(room, len(matching), polishing + proposing)
        if anchor:
            index = next((i for i, row in enumerate(matching) if row.id == anchor), None)
            if index is not None:
                page = index // per_page + 1
        pg = data.page_rows(matching, page, per_page)
        page = pg.page
        actions = []
        if polishing:
            actions.append(("polish", "Fill missing titles and descriptions"))
        if pg.page < pg.pages:
            actions.append(("next", "Next page"))
        if pg.page > 1:
            actions.append(("previous", "Previous page"))
        if proposing:
            actions.append(("proposals", "Proposed edits"))
        if not ui.measures:  # every row is printed; a measuring screen reports its rows (`drawn`)
            shown.update({r.id: r.through for r in pg.rows if r.seen})
        caption = "%s  ·  Sort: %s" % (filter_caption(filters, len(all_rows), total), data.SORTS[sort])
        if pg.pages > 1:
            caption += "  ·  Page %d of %d" % (pg.page, pg.pages)
        return pg.rows, options(*actions), caption, filters["state"] != "removed"

    def search(anchor=None):
        nonlocal page
        page = 1
        return view(anchor)

    def drawn(ids):
        """The rows a measuring screen drew, by id: their tags count as seen."""
        by_id = {r.id: r for r in all_rows}
        shown.update({i: by_id[i].through for i in ids if i in by_id and by_id[i].seen})

    def facets():
        """The filter panel's groups: each choice with how many learnings it would show."""
        counts = data.filter_counts(ctx, filters)
        return [(facet, data.FACET_NAMES[facet],
                 [(value, label, counts.choices[(facet, value)], filters[facet] == value)
                  for value, label in choices.items()])
                for facet, choices in data.FACETS.items()]

    def navigate(action, *, lines=None, focus=None, facet=None, value=None):
        nonlocal sort, page, all_rows, needs_details, room, total
        if action == "fit":  # the screen was measured or resized: keep the focused row in view
            room = lines
            return view(focus)
        if action == "filter":  # one choice, or every filter cleared when no facet is named
            filters.update({facet: value} if facet else data.NO_FILTERS)
            page = 1
            all_rows, needs_details = data.browse_rows(ctx, filters, sort)
            total = data.filter_counts(ctx, filters).total  # the state choice decides the population
            marked.clear()
            return view()
        if action == "sort":
            orders = tuple(data.SORTS)
            sort = orders[(orders.index(sort) + 1) % len(orders)]
            page = 1
            all_rows, needs_details = data.browse_rows(ctx, filters, sort)
        else:
            page += 1 if action == "next" else -1
        return view()

    while True:
        rows, actions, caption, markable = view()
        pick = ui.learning_menu(rows, actions, initial=initial, caption=caption, markable=markable, marked=marked,
                                navigate=navigate, find=find, search=search, facets=facets, drawn=drawn)
        if pick == "back":
            return
        with suppress(Back):
            if isinstance(pick, Selection):
                initial = pick.focus
                ui.line("%d learnings selected." % len(pick.rows))
                unconfirmed = sum(r.state != "confirmed" for r in pick.rows)
                actions = [("confirm", "Confirm %d unconfirmed" % unconfirmed)] if unconfirmed else []
                action = ui.select("Selected learnings", options(*actions, ("remove", "Remove"), BACK),
                                   shortcuts=(("c", "confirm", "Confirm"), ("d", "remove", "Remove")))
                if action != "back" and change(ui, ctx, pick.rows, action):
                    marked.clear()
            elif pick == "polish":
                polish_learnings(ui, ctx)
            elif pick == "proposals":
                proposed_edits(ui, ctx)
            else:
                initial = pick
                item(ui, ctx, pick, next((r.owner for r in all_rows if r.id == pick), None))
        all_rows, needs_details = data.browse_rows(ctx, filters, sort)
        total = data.filter_counts(ctx, filters).total
        has_proposals = bool(data.proposals(ctx, 1)[0])


def _in_scope(conn, where):
    """Each learning in the scope, once, with the repository it is filled for: the folder's own
    for its learnings and the `user` ones, else the workspace repository that holds it."""
    found = {}
    for n, member in enumerate([where.repo] + [m.repo for m in where.members]):
        for i in items.in_scope(conn, member.id):
            if n == 0 or not i.user_scope:
                found.setdefault(i.id, (i, member))
    return list(found.values())


def polish_learnings(ui, ctx):
    where = data.scope(ctx)
    repo = where.repo
    acct = data.account(ctx)
    with closing(ctx.connect()) as conn:
        reason = polish.blocked(conn, repo, config.read_config(ctx.paths.config, strict=True))
        if reason:
            raise review.Refused(reason)
        selected = {i.id: i.revision for i, _ in _in_scope(conn, where) if polish.eligible(i)}
        if not selected:
            ui.line("All in-scope learnings have a title and description.")
            ui.acknowledge()
            return
        ui.note("Fill missing titles and descriptions", [
            "%d learnings in scope, including any everywhere learnings." % len(selected),
            "Claude writes the titles and descriptions from the saved learning text.",
            "It uses your Claude plan and one job of the hourly limit per 10 learnings.",
        ])
        if not ui.confirm("Fill them now?", default=True):
            return
        with db.transaction(conn):
            reason = polish.blocked(conn, repo, config.read_config(ctx.paths.config, strict=True))
            if reason:
                raise review.Refused(reason)
            by_repo = {}
            for i, owner in _in_scope(conn, where):
                if i.revision == selected.get(i.id) and polish.eligible(i):
                    by_repo.setdefault(owner.id, (owner, []))[1].append(i)
            count = sum(polish.enqueue(ctx.paths, acct.key, owner, current)
                        for owner, current in by_repo.values())
    if count:
        ui.line("Filling details for %d learnings. %s They update in Browse when it finishes."
                % (count, launch(ctx).message))
    else:
        ui.line("These learnings are already queued for details.")


def _scope_text(scope):
    """A learning's reach as Browse shows it: Everywhere, This repo, or a workspace
    repository's folder."""
    return {"everywhere": "Everywhere", "this repository": "This repo"}.get(scope, scope)


def change(ui, ctx, rows, action):
    repo = cli._target(ctx).repo
    if action == "remove":  # confirming is undone by an edit; a removal is asked about once
        ui.note("Remove", [r.title + "  ·  " + _scope_text(r.scope) for r in rows])
        if not ui.confirm("Remove %s? Restore brings %s back." % (
                "this learning" if len(rows) == 1 else "these %d learnings" % len(rows),
                "it" if len(rows) == 1 else "them")):
            return False
    with closing(ctx.connect()) as conn:
        changed = []
        with db.transaction(conn):
            for row in rows:
                current = items.get(conn, row.id)
                if current is None or current.revision != row.revision:
                    raise review.Refused("stale")
            if action == "confirm":
                changed = review.confirm(conn, [r.id for r in rows])
            else:
                for row in rows:
                    scope = None if row.scope == "everywhere" else row.owner or repo.id
                    review.remove(conn, ctx.paths, row.id, scope)
            review.mark_seen(conn, [r.id for r in rows])  # acted on: seen as they are now
        if changed:
            review._files(conn, ctx.paths, changed)
    if action == "remove":
        ui.line("Removed %d. The Removed filter (f) can restore %s." % (len(rows), "it" if len(rows) == 1 else "them"))
    else:
        ui.line("Confirmed %d." % len(changed))
    return True


def _learning_text(ui, detail: data.ItemDetail):
    ui.note(detail["title"], [detail["description"] or detail["text"]])
    if detail["description"]:
        ui.note("Rule" if detail["kind"] == "rule" else "Procedure", [detail["text"]])
    for name, contents in detail["files"].items():
        ui.note(name, [contents])
    if detail["why"]:
        ui.note("Why", [detail["why"]])


def _learning_scope(detail: data.ItemDetail) -> str:
    scope = (detail["scope"].capitalize() if detail["scope"] in ("everywhere", "this repository")
             else "Repository " + detail["scope"])  # a workspace repository's folder keeps its case
    if detail["shared"] and detail["scope"] != "everywhere":
        scope += " and others"
    return scope


def show_detail(ui, detail: data.ItemDetail) -> None:
    _learning_text(ui, detail)
    fields = [
        ("ID", detail["id"]), ("Kind", detail["kind"].capitalize()),
        ("Status", detail["status"].capitalize()), ("Scope", _learning_scope(detail)),
        ("Created", explain.clock(detail["created"])), ("Updated", explain.clock(detail["updated"])),
        ("Revision", str(detail["revision"])), ("Versions", ", ".join(map(str, detail["versions"]))),
        ("Evidence count", str(detail["evidence_count"])),
    ]
    if detail["removed"]:
        fields.append(("Removed from", detail["removal_scope"] or "Everywhere"))
    ui.line("")
    ui.table(("Detail", "Value"), fields)
    if detail["dates"]:
        ui.line("")
        ui.note("Evidence dates", detail["dates"])


def item(ui, ctx, item_id, owner=None):
    detail = data.item_detail(ctx, item_id, opened=True, owner=owner)
    _learning_text(ui, detail)
    ui.note("", [learning_facts(detail)])
    if detail["evidence_count"]:
        ui.note("Evidence (%d)" % detail["evidence_count"], detail["evidence"])
    targets = []  # the repositories a workspace folder's own learning can move to
    if detail["removed"]:
        where = (None if detail["removal_scope"] is None
                 else data.scope(ctx).label(detail["removal_scope"]))
        ui.line("Removed everywhere." if where is None else "Removed in %s." % where)
        actions = [("restore", "Restore")]
    else:
        actions = [] if detail["status"] == "confirmed" else [("confirm", "Confirm")]
        actions += [("edit", "Edit"), ("remove", "Remove")]
        targets = data.move_targets(ctx) if detail["scope"] == "this repository" else []
        if targets:  # a workspace folder's own learning can go to the repository it is about
            actions.append(("move", "Move to a repository"))
    action = ui.select("Learning details", options(*actions, BACK),
                       shortcuts=(("c", "confirm", "Confirm"), ("e", "edit", "Edit"),
                                  ("d", "remove", "Remove"), ("r", "restore", "Restore"),
                                  ("m", "move", "Move")))
    if action == "back":
        return
    row = data.ItemRow(item_id, detail["status"], detail["title"], detail["scope"], detail["kind"], 0,
                       detail["revision"], owner=detail["owner"])
    if action in ("confirm", "remove"):
        change(ui, ctx, [row], action)
    elif action == "edit":
        edit_item(ui, ctx, item_id)
    elif action == "move":
        with suppress(Back):
            to = ui.select("Move to which repository?", options(*targets, BACK))
            if to != "back":
                label = data.move_item(ctx, item_id, detail["revision"], to)
                ui.line("Moved to %s. Sessions there load it from now on." % label)
    elif action == "restore":
        with closing(ctx.connect()) as conn:
            review.restore(conn, ctx.paths, item_id, detail["removal_scope"], ctx.cfg.max_skills_per_repo,
                           expected_revision=detail["revision"])
        ui.line("Learning restored.")


def learning_facts(detail) -> str:
    """One line of what a learning is: its state, kind, reach and history."""
    version = detail["versions"][-1] if detail["versions"] else 1
    return "  ·  ".join([detail["status"].capitalize(), detail["kind"].capitalize(), _learning_scope(detail),
                         "Version %d" % version, "Learned " + explain.clock(detail["created"]),
                         "Updated " + (display.ago(detail["updated"]) or explain.clock(detail["updated"]))])


def edit_item(ui, ctx, item_id):
    with closing(ctx.connect()) as conn:
        original = items.get(conn, item_id)
        if original is None:
            raise review.Refused("unknown-id")
        before = review.edit_fields(original)
        after = dict(before)
        names = ("title", "text", "why", "description") if original.kind == "rule" else ("title", "description", "body")
        step = 0
        while True:
            try:
                if step == len(names):
                    if after == before:
                        return
                    for key in names:
                        if before[key] != after[key]:
                            ui.diff(key.title(), list(difflib.unified_diff(before[key].splitlines(), after[key].splitlines(),
                                                                          "before", "after", lineterm="")))
                    if not ui.confirm("Save these changes?"):
                        return
                    break
                key = names[step]
                if key == "body":
                    after[key] = ui.editor(after[key])
                else:
                    ui.note("Edit learning  ·  %d of %d" % (step + 1, len(names)), [original.title or original.name])
                    after[key] = ui.text("Rule" if key == "text" else key.title(), after[key])
                step += 1
            except Back:
                if step == 0:
                    raise
                step -= 1
        verdict = review.save(conn, ctx.paths, item_id, after, ctx.op_context(conn, original))
        ui.note("Saved" if verdict.ok else "Not saved (%s). Open it to edit again." % verdict.reason,
                verdict.warnings + ([verdict.reason] if verdict.ok and verdict.reason else []))


def proposed_edits(ui, ctx):
    page = 1
    initial = None
    position = 0
    while True:
        lines, older = data.proposals(ctx, page)
        if not lines and page > 1 and not older:
            page -= 1
            continue
        rows = [(line.proposal_id, (line.name, ", ".join(line.changes), line.repo)) for line in lines]
        if rows and initial not in dict(rows):
            initial = rows[min(position, len(rows) - 1)][0]
        actions = []
        if older:
            actions.append(("next", "Older edits"))
        if page > 1:
            actions.append(("previous", "Newer edits"))
        if not rows:
            ui.line("No proposed edits on this page.")
        pick = ui.table_menu("Proposed edits", PROPOSAL_COLUMNS, rows, options(*actions, BACK), initial,
                             caption="Page %d" % page,
                             shortcuts=(("[", "previous", "Newer"), ("]", "next", "Older")))
        if pick == "back":
            return
        if pick == "next":
            page += 1
            initial, position = None, 0
            continue
        if pick == "previous":
            page -= 1
            initial, position = None, 0
            continue
        with suppress(Back), closing(ctx.connect()) as conn:
            initial = pick
            position = next(i for i, (key, _) in enumerate(rows) if key == pick)
            ui.diff("Proposed changes", review.proposal_text(conn, pick).splitlines())
            action = ui.select("Review proposed edit", options(("accept", "Accept"), ("reject", "Reject"), BACK), "back")
            if action == "accept":
                review.accept(conn, ctx.paths, pick, ctx.cfg, str(ctx.home))
                ui.line("Proposed edit accepted.")
            elif action == "reject":
                review.reject(conn, ctx.paths, pick)
                ui.line("Proposed edit rejected.")


def start(ui, ctx) -> bool:
    """Run the queued jobs now, as the queue's Run action does (`data.run_now`): the command is
    the request, so nothing asks again."""
    data.run_now(ctx)
    view = data.queue(ctx, time.time())
    result = launch(ctx)
    if result.started:
        ui.line("%s It uses your Claude plan. %d of %d jobs left this hour." % (
            result.message, view.left, view.limit))
    else:
        ui.line(result.message)
    return result.started


def job_row(job):
    """A queued or running job: its kind, its wait in words, and when it was queued."""
    running = job["state"] == "running"
    return (explain.kind(job["kind"]), ("Running" if running else job["description"], "accent" if running else "warm"),
            display.ago(job["created_at"]), "")


def run_row(run):
    """A recent run, in the same columns as a job."""
    return (explain.kind(run["kind"]), explain.run_result(run), display.ago(run["started_at"]),
            display.took(run["duration"]))


def job_subject(job):
    if job["kind"] == polish.KIND:
        return "%d learnings" % job["items"]
    if job["kind"] == "segment":
        session = job["session"] if job["session"] != job["kind"] else "part"
        return "Session %s, %s" % (session, display.size_text(job["size"]))
    return ""


def queue_rows(ui, view):
    """The plain `queue` output: the plan's usage, what waits, then what ran, each table under its
    own header."""
    plan = explain.plan_usage(view.usage, time.time())
    if plan:
        ui.line("Plan usage  " + plan)
        ui.line("")
    ui.line("Queued")
    if view.rows:
        ui.table(("Kind", "Status", "Queued", "For", "Job"),
                 [(explain.kind(r["kind"]), "Running" if r["state"] == "running" else r["description"],
                   r["date"], job_subject(r), r["id"]) for r in view.rows])
    else:
        ui.line("Nothing queued for this account.")
    if view.others:
        ui.line("%d jobs belong to other accounts." % view.others)
    ui.line("")
    ui.line("Recent runs")
    if view.recent:
        ui.table(("Kind", "Result", "Started", "Took", "Job"),
                 [(explain.kind(r["kind"]), explain.run_result(r)[0], r["started"], display.took(r["duration"]),
                   r["id"]) for r in view.recent])
    else:
        ui.line("No runs yet.")


def queue_screen(ui, ctx):
    initial = None
    find = Find()
    active, recent = {}, {}
    shown = None  # the view last drawn: Run and Retry end only the usage-limit wait it showed

    def snapshot():
        nonlocal active, recent, shown
        view = shown = data.queue(ctx, time.time())
        active = {r["id"]: r for r in view.rows}
        recent = {r["id"]: r for r in view.recent if r["id"] not in active}
        pending = any(r["state"] == "pending" for r in view.rows)
        rows = [(key, job_row(r)) for key, r in active.items()]  # type: list
        rows.extend((key, run_row(r)) for key, r in recent.items())
        caption = "%d queued  ·  %d recent runs  ·  %d of %d jobs left this hour" % (
            len(active), len(recent), view.left, view.limit)
        if view.others:
            caption += "  ·  %d in other accounts" % view.others
        plan = explain.plan_usage(view.usage, time.time(), resets=False)
        if plan:
            caption += "  ·  Plan " + plan
        if view.lock_reason:
            caption += "  ·  " + explain.reason(view.lock_reason)
        actions = [("run", "Run queued jobs now")] if pending else []
        actions.append(("capture", "Capture the current session now"))
        return rows, options(*actions, ("limit", "Change hourly limit"), BACK), caption

    def preview(key, columns):
        if key in active:
            job = active[key]
            parts = [job["description"], job_subject(job), "Queued " + job["date"]]
        elif key in recent:
            run = recent[key]
            parts = [explain.run_result(run)[0], "Started " + run["started"]]
            if run["duration"] is not None:
                parts.append("took " + display.took(run["duration"]))
        else:
            return ""
        return "  ·  ".join(p for p in parts if p)

    while True:
        rows, actions, caption = snapshot()
        action = ui.table_menu("Queue and runs", QUEUE_COLUMNS, rows, actions, initial,
                               shortcuts=(("r", "run", "Run now"), ("c", "capture", "Capture"),
                                          ("l", "limit", "Hourly limit")),
                               caption=caption, find=find, preview=preview, refresh=snapshot, live=True)
        if action == "back":
            return
        with suppress(Back):
            if action == "run":
                data.run_now(ctx, shown)
                ui.line(launch(ctx).message)
            elif action == "capture":
                try:
                    data.capture_now(ctx)
                    ui.line("Queued what the current session wrote since its last checkpoint.")
                except review.Refused as exc:
                    ui.line(explain.reason(exc.code))
            elif action == "limit":
                set_value(ui, ctx, "hourly_job_budget")
            else:
                initial = action
                job_details(ui, ctx, action, active.get(action), recent.get(action), shown)


def job_details(ui, ctx, key, job, run, shown=None):
    """What one job is, what happened to it, and its log on request. Run it now ends only the
    usage-limit wait the `shown` queue view showed (`data.retry`)."""
    while True:
        if job:
            ui.note(explain.kind(job["kind"]) + " job", [
                "Status    " + ("Running" if job["state"] == "running" else job["description"]),
                "For       " + (job_subject(job) or "Upkeep"),
                "Queued    %s (%s)" % (job["date"], display.ago(job["created_at"])),
                "Job       " + key])
        elif run:
            ui.note(explain.kind(run["kind"]) + " job", [
                "Result    " + explain.run_result(run)[0],
                "Started   %s (%s)%s" % (run["started"], display.ago(run["started_at"]),
                                         ", took " + display.took(run["duration"]) if run["duration"] is not None else ""),
                "Job       " + key])
        actions = [("log", "Show log")]
        if job and job["state"] == "pending":
            actions.append(("retry", "Run it now"))
        pick = ui.select("Job details", options(*actions, BACK),
                         shortcuts=(("l", "log", "Log"), ("r", "retry", "Run now")))
        if pick == "log":
            ui.note("", data.job_log(ctx, key) or ["No log entries for this job."])
            with suppress(Back):
                ui.acknowledge("Job log")
            if ui.in_workspace:
                continue
        elif pick == "retry":
            data.retry(ctx, key, shown)
            ui.line("The job is due now. " + launch(ctx, key).message)
        return


def pause_resume(ui, ctx):
    """Pause or resume learning for this repository after one question: a stray key must not
    stop learning, since what sessions do while paused is never learned."""
    home = data.home(ctx)
    paused = home["paused"]
    if paused:
        ui.note("Resume learning", [home["repository"],
                                    "New activity is learned again. What ran while paused stays skipped."])
        if not ui.confirm("Resume learning here?", default=True):
            return
    else:
        ui.note("Pause learning", [home["repository"],
                                   "Learnings stay available. What your sessions do while paused is never "
                                   "learned, even after you resume."])
        if not ui.confirm("Pause learning here?", default=False):
            return
    cli._pause([], ctx, io.StringIO(), not paused)
    ui.line("Learning resumed in %s." % home["repository"] if paused else
            "Learning paused in %s. Press p to resume." % home["repository"])


# Claude Code deletes transcripts older than its `cleanupPeriodDays` setting, 30 days unless
# changed, so a longer range finds nothing more. `backfill --days` still reaches further back.
BACKFILL_RANGES = (1, 3, 7, 14, 30)


def days_text(days):
    return "day" if days == 1 else "%d days" % days


def backfill(ui, ctx, days=None):
    """Preview the sessions of a range at once; queuing them starts the worker."""
    days = days or cli.BACKFILL_DAYS
    while True:
        preview = data.backfill_preview(ctx, days)
        ready = preview.sessions - preview.covered
        if not preview.sessions:
            ui.note("", ["No sessions of this repository in the last %s." % days_text(days)])
        else:
            ui.note("", ["%d %s in the last %s, %d already covered." % (
                preview.sessions, "session" if preview.sessions == 1 else "sessions",
                days_text(days), preview.covered)])
            if ready:
                ui.line("%s of new session text. At your hourly limit this takes about %d %s." % (
                    display.size_text(preview.size), preview.hours, "hour" if preview.hours == 1 else "hours"))
        actions = [("queue", "Learn from %d %s" % (ready, "session" if ready == 1 else "sessions"))] if ready else []
        pick = ui.select("Learn from past sessions",
                         options(*actions, ("range", "Change range (%d %s)" % (days, "day" if days == 1 else "days")), BACK),
                         shortcuts=(("c", "range", "Change range"),))
        if pick == "back":
            return
        if pick == "range":
            with suppress(Back):
                choices = [(str(n), "Last " + days_text(n)) for n in BACKFILL_RANGES]
                days = int(ui.select("Range", options(*choices), str(days if days in BACKFILL_RANGES else 30)))
            continue
        queued = cli._queue_backfill(["--days", str(days), "--no-worker"], ctx, io.StringIO())
        message = "Queued %d %s." % (queued, "session" if queued == 1 else "sessions")
        ui.line(message + (" " + launch(ctx).message if queued else ""))
        queue_screen(ui, ctx)
        return


def value_text(cfg, key):
    value = getattr(cfg.limits, key[7:]) if key.startswith("limits.") else getattr(cfg, key)
    if isinstance(value, tuple):
        return ",".join(value)
    return str(value).lower() if isinstance(value, bool) else str(value)


def set_value(ui, ctx, key):
    # The file as it is now: another shell may have changed it since the app read it, and a
    # choice that matches only the old copy must still be written.
    ctx.cfg = config.load_config(ctx.paths.config)
    value = value_text(ctx.cfg, key)
    label = setting_label(key)
    ui.note(label, [config.MEANINGS.get(key, SETTING_PURPOSES[key]), "Current value  " + setting_display(ctx.cfg, key)])
    if key in config.CHOICES:
        value = ui.select("Choose a value", options(*[(v, v.title()) for v in config.CHOICES[key]], BACK), value)
    elif key == "trigger_test":
        value = ui.select("Choose a value", options(("true", "On"), ("false", "Off"), BACK), value)
    elif key.endswith(("_model", "_effort")):
        known = MODEL_CHOICES if key.endswith("_model") else EFFORT_CHOICES
        listed = known if value in known else (value, *known)
        value = ui.select("Choose a value", options(*[(v, v) for v in listed], ("other", "Other…"), BACK), value)
        if value == "other":
            value = ui.text("Value", "", lambda v: setting_error(key, v, None))
    else:
        bounds = config.LIMIT_RANGE if key.startswith("limits.") else config.RANGES.get(key)
        if bounds:
            ui.line("Allowed range  %s to %s" % bounds)
        value = ui.text("New value", value, lambda v: setting_error(key, v, bounds))
    picked = key in config.CHOICES or key == "trigger_test" or key.endswith(("_model", "_effort"))
    if value == value_text(config.load_config(ctx.paths.config), key) or (picked and value == "back"):
        return
    cli._write_settings(ctx, {key: value})
    ctx.cfg = config.load_config(ctx.paths.config)
    ui.line("%s set to %s." % (label, setting_display(ctx.cfg, key)))


def setting_label(key):
    if key.startswith("limits."):
        return "Kept from a " + key.split(".")[1].replace("_", " ")
    return SETTING_LABELS.get(key, key.replace("_", " ").capitalize())


def setting_groups():
    """Every setting, in its group; settings no group names fall under Capture or Other."""
    placed = {key for _, keys in SETTING_GROUPS for key in keys}
    rest = [key for key in preferences.SETTABLE if key not in placed]
    groups = [(name, [k for k in keys if k in preferences.SETTABLE]) for name, keys in SETTING_GROUPS]
    groups.append(("Capture", [k for k in rest if k.startswith("limits.")]))
    groups.append(("Other", [k for k in rest if not k.startswith("limits.")]))
    return [(name, keys) for name, keys in groups if keys]


SETTING_UNITS = {"model_timeout_s": "s", "reclaim_minutes": "min", "readme_chars": "chars",
                 "user_rule_budget": "chars", "repo_rule_budget": "chars"}


def setting_display(cfg, key):
    value = value_text(cfg, key)
    if key == "trigger_test":
        return "On" if value == "true" else "Off"
    unit = SETTING_UNITS.get(key) or ("days" if key.endswith("_days") else
                                      "chars" if key.startswith("limits.") and key != "limits.command_run" else "")
    return (value + " " + unit if unit else value) if value else "None"


def setting_error(key, value, bounds):
    if preferences.check(key, value) is None:
        return None
    if bounds:
        return "Enter a whole number from %s to %s." % bounds
    if key == "prefix":
        return "Use lowercase letters, digits and hyphens, ending with a hyphen."
    return "Enter a valid value."


def settings(ui, ctx):
    initial = None
    find = Find()
    while True:
        rows = [(key, (name if i == 0 else "", setting_label(key), setting_display(ctx.cfg, key),
                       SETTING_PURPOSES[key]))
                for name, keys in setting_groups() for i, key in enumerate(keys)]
        def preview(key, columns):
            if key not in SETTING_PURPOSES:
                return ""
            value = setting_display(ctx.cfg, key)
            group = next(name for name, keys in setting_groups() if key in keys)
            if columns < SETTING_COLUMNS[3].show_at or display.width(value) > SETTING_COLUMNS[2].size:
                return "%s  ·  %s  ·  %s" % (group, value, SETTING_PURPOSES[key])
            return ""
        key = ui.table_menu("Settings", SETTING_COLUMNS, rows, options(("init", "Run setup"), BACK), initial,
                            shortcuts=(("u", "init", "Run setup"),), find=find, preview=preview)
        if key == "back":
            return
        with suppress(Back):
            if key == "init":
                init_flow(ui, ctx)
            else:
                initial = key
                set_value(ui, ctx, key)


def init_flow(ui, ctx):
    from . import launcher
    fields = (*config.CHOICES, "hourly_job_budget")
    changes = {key: value_text(ctx.cfg, key) for key in fields}
    total = len(fields) + 1
    step = 0
    while True:
        try:
            if step == len(fields):
                ui.note("Setup %d of %d  /  Review settings" % (total, total), [])
                ui.table(("Setting", "Chosen value"), [(setting_label(key), changes[key]) for key in fields])
                if launcher.is_ours(launcher.path(ctx.home)):  # the installer or an earlier setup wrote it
                    install = True  # rewritten as this version writes it, never asked about again
                    if ui.select("Finish setup", options(("save", "Save settings"), BACK)) == "back":
                        raise Back()
                else:
                    ui.line("Finish setup with or without a terminal launcher.")
                    install = ui.confirm("Install the claudalyst terminal command?")
                break
            key = fields[step]
            ui.note("Setup %d of %d  /  %s" % (step + 1, total, setting_label(key)),
                    [config.MEANINGS.get(key, SETTING_PURPOSES[key])])
            if key in config.CHOICES:
                changes[key] = ui.select("Choose a value", options(*[(v, v.title()) for v in config.CHOICES[key]]),
                                         changes[key])
            else:
                ui.line("Allowed range  %s to %s" % config.RANGES[key])
                changes[key] = ui.text(setting_label(key), changes[key], lambda v: setting_error(key, v, config.RANGES[key]))
            step += 1
        except Back:
            if step == 0:
                raise
            step -= 1
    cli._write_settings(ctx, changes)
    ctx.cfg = config.load_config(ctx.paths.config)
    if install:
        try:
            launcher.install(ctx.home, ctx.env)
        except review.Refused as exc:
            if exc.code != "launcher-exists":
                raise
            ui.line(explain.reason(exc.code))
        else:
            if not launcher.on_path(ctx.env):
                ui.line(launcher.PATH_ADVICE)
    try:
        backfill(ui, ctx, cli.BACKFILL_DAYS)
    except review.Refused as exc:
        if exc.code not in ("paused", "excluded"):
            raise
        ui.line("Settings saved. Past sessions skipped. " + explain.reason(exc.code))
