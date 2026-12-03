"""Plain-text help for Claudalyst commands, independent of the store and terminal UI."""
from typing import Dict, List, NamedTuple, Optional, Tuple


class _Command(NamedTuple):
    description: str
    forms: Tuple[str, ...] = ("",)
    parameters: Tuple[Tuple[str, str], ...] = ()


_ITEM = ("ID", "Learning ID from claudalyst list or review.")
_ITEMS = ("ID...", "One or more learning IDs.")
_REPO = ("--repo REPO_ID", "Limit the change to this repository ID.")
_PROPOSALS = ("ID...", "One or more proposal IDs from claudalyst review.")
_JSON = ("--json", "Write JSON for scripts.")
_ACCOUNT = ("--account KEY", "Use default or the absolute Claude Code config directory.")
_HELP = ("--help, -h", "Show help for this command.")

_GROUPS: Dict[str, Dict[str, _Command]] = {
    "Browse and review": {
        "list": _Command("List rules and skills in scope.",
                         ("[--filter FILTER] [--sort ORDER] [--page N] [--json]",),
                         (("--filter FILTER", "all, unconfirmed, confirmed, skills, rules, or removed."),
                          ("--sort ORDER", "updated (default), scope, newest, or oldest."),
                          ("--page N", "Page to display, starting at 1."), _JSON)),
        "show": _Command("Show a learning and its evidence dates.", ("ID [--json]",), (_ITEM, _JSON)),
        "review": _Command("Review changed learnings and proposed edits.", ("[--page N]",),
                           (("--page N", "Show page N of proposed edits, starting at 1."),)),
        "confirm": _Command("Confirm selected learnings or the items shown in a review.",
                            ("ID...", "--all [--receipt R]"),
                            (_ITEMS, ("--all", "Confirm the items shown in the selected review."),
                             ("--receipt R", "Select a review by its receipt. Use with --all."))),
        "proposal": _Command("Show a proposed edit.", ("ID",),
                             (("ID", "Proposal ID from claudalyst review."),)),
        "accept": _Command("Apply proposed edits.", ("ID...",), (_PROPOSALS,)),
        "reject": _Command("Discard proposed edits.", ("ID...",), (_PROPOSALS,)),
    },
    "Edit learnings": {
        "edit": _Command("Print a learning's editable fields as JSON.", ("ID",), (_ITEM,)),
        "save": _Command("Save corrected fields for a learning.", ("ID --file PATH",),
                         (_ITEM, ("--file PATH", "Read the edited JSON from this file."))),
        "remove": _Command("Remove learnings and remember the removal.", ("ID... [--repo REPO_ID]",),
                           (_ITEMS, _REPO)),
        "forget": _Command("Remove learnings. This is an alias for remove.", ("ID... [--repo REPO_ID]",),
                           (_ITEMS, _REPO)),
        "restore": _Command("Restore removed learnings.", ("ID... [--repo REPO_ID]",), (_ITEMS, _REPO)),
    },
    "Sessions and jobs": {
        "capture": _Command("Queue new text from a session in this repository.",
                            ("[--session ID] [--hint TEXT]",),
                            (("--session ID", "Select the session. Defaults to the latest on this account."),
                             ("--hint TEXT", "Add a short note about what to look for."))),
        "backfill": _Command("Queue past sessions from this repository.",
                             ("[--days N] [--session ID] [--no-worker]",),
                             (("--days N", "Look back 1 to 365 days. Defaults to 30."),
                              ("--session ID", "Use the account recorded for this session."),
                              ("--no-worker", "Leave the work queued for a later run."))),
        "queue": _Command("Show queued jobs and recent runs for this account.", ("[--json]",), (_JSON,)),
        "run": _Command("Make queued jobs due now and start a worker on your Claude plan.", ("[--yes]",),
                        (("--yes", "Optional. Starting a worker requires no confirmation."),)),
        "retry": _Command("Make a pending job due now and start a worker.", ("JOB_ID",),
                          (("JOB_ID", "Pending job ID from claudalyst queue."),)),
        "pause": _Command("Pause learning in the current repository."),
        "resume": _Command("Resume learning in the current repository."),
    },
    "Settings and installation": {
        "status": _Command("Print store locations, learning counts, and recent runs as JSON."),
        "init": _Command("Choose learning settings for this installation."),
        "config": _Command("Show settings or change a value.", ("", "set KEY VALUE"),
                           (("KEY", "Name of a setting from the list below."),
                            ("VALUE", "New value for the setting."))),
        "launcher": _Command("Install the claudalyst terminal command in ~/.local/bin."),
        "version": _Command("Print the installed plugin version."),
        "update": _Command("Update the plugin in each installed scope through Claude Code."),
        "uninstall": _Command("Uninstall user and local copies of the plugin.", ("[--purge] [--yes]",),
                              (("--purge", "Also delete Claudalyst's stored learnings."),
                               ("--yes", "Skip the confirmation prompt. Required outside a terminal."))),
        "purge": _Command("Delete Claudalyst's store and the learned files it can safely remove.", ("--yes",),
                          (("--yes", "Required. Confirm deletion."),)),
        "help": _Command("Show help for all commands or one command.", ("[COMMAND]",),
                         (("COMMAND", "Command to look up, for example update."),)),
    },
    "Background commands": {
        "worker": _Command("Process queued jobs for a Claude Code account.", ("--account KEY",), (_ACCOUNT,)),
        "upkeep": _Command("Run scheduled maintenance for a Claude Code account.", ("--account KEY [--force]",),
                           (_ACCOUNT, ("--force", "Run even if the maintenance interval has not elapsed."))),
    },
}


def overview() -> str:
    """The available commands and where to find their parameter descriptions."""
    lines = ["Claudalyst", "", "Usage",
             "  claudalyst                           Open the terminal app.",
             "  claudalyst COMMAND [ARGS] [OPTIONS]  Run a command.",
             "  claudalyst COMMAND --help            Show the command's parameters.",
             "", "Global options",
             "  --dir NAME   Use the Claude Code folder ~/.NAME, or a path. Put it first.",
             "  -h, --help   Show this command list.",
             "  --version    Print the installed plugin version."]
    for group, commands in _GROUPS.items():
        lines.extend(("", group))
        lines.extend("  %-11s %s" % (name, entry.description) for name, entry in commands.items())
    return "\n".join(lines)


def _config_keys() -> List[str]:
    """List the keys and value forms accepted by config set without opening the store."""
    from . import config, settings

    text_forms = {"prefix": "Lowercase slug ending in - (max %d characters)" % config.PREFIX_MAX,
                  "exclude_globs": "Comma-separated repository patterns",
                  "screen_model": "Claude Code model name", "write_model": "Claude Code model name",
                  "screen_effort": "Claude Code effort level", "write_effort": "Claude Code effort level"}
    width = max(map(len, settings.SETTABLE))
    lines = ["", "Settings and accepted values"]
    for key in sorted(settings.SETTABLE):
        if key in config.CHOICES:
            form = ", ".join(config.CHOICES[key])
        elif key.startswith("limits."):
            form = "Integer from %d to %d" % config.LIMIT_RANGE
        elif key in config.RANGES:
            form = "Integer from %d to %d" % config.RANGES[key]
        elif isinstance(getattr(config.Config, key), bool):
            form = "true or false"
        else:
            form = text_forms.get(key, "Text")
        lines.append("  %-*s  %s" % (width, key, form))
    return lines


def command_help(name: str, *, problem: Optional[str] = None) -> Optional[str]:
    """The command's help, with an optional argument error, or None for an unknown command."""
    name = {"--version": "version", "-h": "help", "--help": "help"}.get(name, name)
    for commands in _GROUPS.values():
        if name in commands:
            entry = commands[name]
            lines = (["Invalid arguments for claudalyst " + name, "  " + problem]
                     if problem is not None else [entry.description])
            lines.extend(("", "Usage"))
            lines.extend(("  claudalyst %s %s" % (name, form)).rstrip() for form in entry.forms)
            lines.extend(("", "Parameters"))
            parameters = (*entry.parameters, _HELP)
            width = max(len(label) for label, _ in parameters)
            lines.extend("  %-*s  %s" % (width, label, meaning) for label, meaning in parameters)
            if name == "config":
                lines.extend(_config_keys())
            return "\n".join(lines)
    return None
