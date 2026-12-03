"""The command table and `main`: parse, refuse or dispatch each command, with the store held as
each needs."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from typing import List, Mapping, Optional, Sequence, TextIO, Tuple

from .. import cli_help, db, lifetime, review
from ..accounts import named_config_dir
from ..config import disabled
from ..log import log
from ..paths import current_platform, store_paths, store_root
from .backfill import _backfill
from .capture import _capture
from .common import (USAGE, _Context, _HELP_FLAGS, _Progress, _Usage, _home, _is_terminal, _parse,
                     _refuse, _say)
from .learned import _check_each, _confirm, _decide, _edit, _move, _proposal, _review, _save
from .pause import _pause
from .purge import _purge
from .removal import _left_beside, _shown_path
from .setup import _config, _init
from .status import _status


def _worker(args: Sequence[str], env: Mapping[str, str], stdout: TextIO) -> int:
    """The background worker (`worker.run_worker`). It holds the store itself, and only while
    it runs jobs: a worker that keeps its account through a pause it could not record never
    blocks a purge. It never makes a store a purge removed."""
    words, options = _parse(args, valued=("--account",))
    account = options.get("--account")
    if words or not account:
        raise _Usage()
    if disabled(env):
        return 0
    from .. import worker  # imported here: only a worker needs the runner and the pipeline
    paths = store_paths(store_root(env, current_platform(), _home(env)))
    return worker.run_worker(paths, env, account)


def _upkeep(args: Sequence[str], env: Mapping[str, str], stdout: TextIO) -> int:
    """One upkeep pass for the account: staleness, budgets and queued merge jobs. The account
    key must be one a worker would accept. `--force` runs it although one finished within the
    interval (a manual run); the pass the hook starts does not pass it."""
    words, options = _parse(args, valued=("--account",), switches=("--force",))
    account = options.get("--account")
    if words or not account:
        raise _Usage()
    if disabled(env):
        return 0
    from .. import upkeep, worker  # imported here: a hook or a review never needs them
    ctx = _Context(env)
    problem = worker._account_problem(env, account, str(ctx.home))
    if problem is not None:
        return _refuse(stdout, problem)
    with closing(ctx.connect()) as conn:
        db.meta_set(conn, upkeep.TRIED_KEY, repr(time.time()))
        upkeep.run_upkeep(conn, ctx.paths, ctx.cfg, account, time.time(),
                          force=bool(options.get("--force")))
    return 0


COMMANDS = frozenset((
    "worker", "upkeep", "review", "confirm", "remove", "forget", "restore", "accept", "reject",
    "proposal", "edit", "save", "list", "show", "queue", "retry", "run",
    "capture", "status", "pause", "resume", "backfill", "config", "init", "purge"))
# About the installation itself, not the store: they hold no store lock.
_LIFECYCLE = frozenset(("version", "--version", "launcher", "update", "uninstall"))


def _dispatch(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
              progress: _Progress, stdin: TextIO) -> int:
    """Run a command holding the store shared (`lifetime`), so a purge never removes the store
    under it; a purge in progress refuses it as `store-busy`. `purge` takes the exclusive hold
    itself; a command that only reads and finds no store takes none."""
    if command in _LIFECYCLE:
        return _lifecycle_command(command, args, env, stdout, progress, stdin)
    if command and command not in COMMANDS:
        raise _Usage()
    if command == "purge":
        return _dispatch_held(command, args, env, stdout, progress, stdin)
    if command == "worker":
        return _worker(args, env, stdout)
    paths = store_paths(store_root(env, current_platform(), _home(env)))
    if not paths.root.exists() and (command == "status" or (command == "config" and not args)):
        return _dispatch_held(command, args, env, stdout, progress, stdin)
    with lifetime.shared(paths) as held:
        if not held:
            raise review.Refused("store-busy")
        return _dispatch_held(command, args, env, stdout, progress, stdin)


def _lifecycle_command(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
                       progress: _Progress, stdin: TextIO) -> int:
    from .. import lifecycle
    from ..app import launcher
    words, options = _parse(args, switches=("--purge", "--yes") if command == "uninstall" else ())
    if words:
        raise _Usage("This command takes no positional arguments.")

    def say(text: str) -> None:
        _say(stdout, text)
    if command in ("version", "--version"):
        say("claudalyst " + lifecycle.version())
        return 0
    home = _home(env)
    if command == "launcher":
        target = launcher.install(home, env)
        say("Terminal command installed\n  " + _shown_path(target, home))
        if not launcher.on_path(env):
            say("\nShell PATH\n  " + launcher.PATH_ADVICE.replace("\n", "\n  "))
        return 0
    if command == "update":
        lifecycle.update(env, home, say)
        return 0
    lifecycle.claude_path(env)  # refused as `no-claude` before anything is asked or removed
    root = store_root(env, current_platform(), home)
    purge = bool(options.get("--purge"))
    if not options.get("--yes"):
        if not (_is_terminal(stdin) and _is_terminal(stdout)):
            raise review.Refused("needs-yes")
        say("Uninstall Claudalyst")
        say("  Delete Claudalyst's store and the learned files it can safely remove." if purge else
            "  Keep what Claudalyst learned in " + _shown_path(root, home))
        stdout.write("\nContinue? [y/N] ")
        stdout.flush()
        if stdin.readline().strip().lower() not in ("y", "yes"):
            say("Nothing was changed.")
            return 0
    if purge and (root.exists() or _left_beside(store_paths(root)) is not None):
        _dispatch("purge", ["--yes"], env, stdout, progress, stdin)
    lifecycle.uninstall(env, home, say)
    if not purge and root.exists():
        say("\nLearnings\n  Saved in %s. Reinstall to use them again." % _shown_path(root, home))
    return 0


def _app_command(command, args, ctx, stdout, stdin):
    from dataclasses import asdict
    from ..app import data, screens
    from ..app.ui import Ui
    ui = Ui.for_streams(stdin, stdout, ctx.env)
    if not command:
        return screens.run(ui, ctx)
    words, flags = _parse(args, valued=("--page", "--filter", "--sort") if command == "list" else (),
                          switches=("--yes",) if command == "run" else
                          ("--json",) if command in ("list", "show", "queue") else ())
    if len(words) != int(command in ("show", "retry")):
        raise _Usage()
    if command in ("retry", "run"):
        if command == "retry":
            data.retry(ctx, words[0])
            result = screens.launch(ctx, words[0])
            ui.line("The job is due now. " + result.message)
            started = result.started
        else:
            started = screens.start(ui, ctx)
        if not started:
            raise review.Refused("worker-spawn-failed")
        return 0
    if command == "list":
        chosen, sort, page = flags.get("--filter", "all"), flags.get("--sort", "updated"), flags.get("--page", "1")
        if chosen not in data.FILTERS or sort not in data.SORTS or not page.isdecimal() or int(page) < 1:
            raise _Usage()
        pg = data.items_page(ctx, chosen, int(page), sort=sort)
        payload = asdict(pg)
        for row in payload["rows"]:  # Browse's New and Changed tags stay out of `list`
            del row["seen"], row["through"]
        if "--json" not in flags:
            ui.table(("ID", "State", "Title", "Scope"),
                     [[r.id, r.state, r.title, r.scope] for r in pg.rows])
            return 0
    elif command == "queue":
        view = data.queue(ctx, time.time())
        payload = asdict(view)
        if "--json" not in flags:
            screens.queue_rows(ui, view)
            return 0
    else:
        payload = data.item_detail(ctx, words[0])
        if "--json" not in flags:
            screens.show_detail(ui, payload)
            return 0
    _say(stdout, json.dumps(payload, ensure_ascii=True))
    return 0


def _dispatch_held(command: str, args: Sequence[str], env: Mapping[str, str], stdout: TextIO,
                   progress: _Progress, stdin: TextIO) -> int:
    if command == "upkeep":
        return _upkeep(args, env, stdout)
    # `status`, `purge` and a bare `config` only read; they create no store.
    reads = command in ("status", "purge") or (command == "config" and not args)
    ctx = _Context(env, create=not reads)
    if command in ("", "list", "show", "queue", "retry", "run"):
        return _app_command(command, args, ctx, stdout, stdin)
    if command == "review":
        return _review(args, ctx, stdout)
    if command == "confirm":
        return _confirm(args, ctx, progress)
    if command in ("remove", "forget"):
        return _move(args, ctx, progress, "removed", review.remove, _check_each)
    if command == "restore":
        cap = ctx.cfg.max_skills_per_repo
        # The ids are tried in order and rolled back, each judged as `review.restore` judges it.
        return _move(args, ctx, progress, "restored",
                     lambda conn, paths, item_id, repo_id: review.restore(
                         conn, paths, item_id, repo_id, cap),
                     lambda conn, ids, repo_id: review.check_restores(conn, ids, repo_id, cap))
    if command in ("accept", "reject"):
        return _decide(args, ctx, progress, command == "accept")
    if command == "proposal":
        return _proposal(args, ctx, stdout)
    if command == "edit":
        return _edit(args, ctx, stdout)
    if command == "save":
        return _save(args, ctx, stdout)
    if command == "capture":
        return _capture(args, ctx, stdout)
    if command == "status":
        return _status(args, ctx, stdout)
    if command in ("pause", "resume"):
        return _pause(args, ctx, stdout, command == "pause")
    if command == "backfill":
        return _backfill(args, ctx, stdout)
    if command == "purge":
        return _purge(args, ctx, stdout)
    if command == "config":
        return _config(args, ctx, stdout)
    if command == "init":
        return _init(args, ctx, stdout, stdin)
    raise _Usage()


def _stop(stdout: TextIO, progress: _Progress, code: str) -> int:
    """End a command that failed: the lines for what it did change, then the reason line."""
    try:
        progress.report(stdout)
    except (OSError, ValueError):
        pass
    return _refuse(stdout, code)


def _with_config_dir(argv: Sequence[str], env: Mapping[str, str],
                     ) -> Tuple[List[str], Mapping[str, str]]:
    """Apply a leading `--dir NAME` or `--dir=NAME`: the rest of the command line runs with
    `CLAUDE_CONFIG_DIR` set to the folder it names (`accounts.named_config_dir`), so the app,
    the commands and the workers they start all use that account."""
    if not argv or not (argv[0] == "--dir" or argv[0].startswith("--dir=")):
        return list(argv), env
    if argv[0] == "--dir":
        if len(argv) < 2:
            raise _Usage("Name a Claude Code folder after --dir, for example --dir claude-work.")
        value, rest = argv[1], list(argv[2:])
    else:
        value, rest = argv[0][len("--dir="):], list(argv[1:])
    folder = named_config_dir(value, _home(env))
    if folder is None:
        raise review.Refused("config-dir-missing")
    return rest, {**env, "CLAUDE_CONFIG_DIR": folder}


def main(argv: List[str], env: Mapping[str, str] = os.environ,
         stdout: TextIO = sys.stdout, stdin: Optional[TextIO] = None,
         stderr: Optional[TextIO] = None) -> int:
    """Run one command. The executable sends usage errors to stderr. Embedded callers
    can provide a single output stream for both results and diagnostics."""
    command, args = "", []
    progress = _Progress()
    try:
        argv, env = _with_config_dir(argv, env)
        command, args = (argv[0], argv[1:]) if argv else ("", [])
        if command in ("help", *_HELP_FLAGS):
            if not args:
                _say(stdout, USAGE)
                return 0
            if len(args) > 1:
                raise _Usage("Choose one command to look up.")
            command, args = args[0], ["--help"]
        if len(args) == 1 and args[0] in _HELP_FLAGS:
            text = cli_help.command_help(command)
            if text is None:
                raise _Usage()
            _say(stdout, text)
            return 0
        rc = _dispatch(command, args, env, stdout, progress,
                       stdin if stdin is not None else sys.stdin)
        progress.report(stdout)
        return rc
    except _Usage as exc:
        message = cli_help.command_help(command, problem=str(exc) or "Check the arguments below.")
        if message is None:
            first = ("Invalid arguments for claudalyst\n  " + str(exc)) if not command and str(exc) \
                else "Unknown Claudalyst command"
            message = first + "\n\nList available commands\n  claudalyst --help"
        try:
            _say(stderr if stderr is not None else stdout, message)
        except (OSError, ValueError):
            pass
        return 2
    except review.Refused as exc:
        return _stop(stdout, progress, exc.code)
    except db.SchemaTooNew:
        return _stop(stdout, progress, "store-newer")
    except sqlite3.Error as exc:
        return _stop(stdout, progress, "store-busy" if db.is_busy(exc) else "store-error")
    except OSError:
        return _stop(stdout, progress, "io-error")
    except Exception as exc:
        try:
            log(_Context(env, create=False).paths, "cli-error", command=command,
                error=type(exc).__name__)
        except Exception:
            pass
        return _stop(stdout, progress, "error")
