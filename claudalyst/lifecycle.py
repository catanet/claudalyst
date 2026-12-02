"""Update and uninstall Claudalyst through Claude Code's `claude plugin` commands.

Claude Code owns the plugin: these commands only ask it to update or uninstall each install it
lists, in that install's own scope, then keep the terminal launcher in step. The plugin list is
read from `claude plugin list --json`, the documented interface for scripts.
"""
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence

from .accounts import DEFAULT, shell_account
from .app import launcher
from .review import Refused

ROOT = Path(__file__).resolve().parent.parent
NAME = "claudalyst"
OWN_MARKETPLACE = "claudalyst"  # this repository's marketplace, the one install.sh adds
TIMEOUT_S = 300
KEPT_SCOPES = ("project",)  # declared in a repository's shared settings, so left to its team

Say = Callable[[str], None]


def _name(value: str) -> str:
    """Keep inventory names and version numbers on one printable line."""
    return value if re.fullmatch(r"[A-Za-z0-9._+-]+", value) else "(unknown)"


def _path_text(path: Path) -> str:
    value = str(path)
    return value if value.isprintable() else "(unprintable path)"


@dataclass(frozen=True)
class Install:
    id: str
    scope: str
    version: str
    path: str
    project: Optional[str]

    @property
    def marketplace(self) -> str:
        return self.id.partition("@")[2]

    def label(self) -> str:
        scope = _name(self.scope)
        if self.project and Path(self.project).is_absolute():
            scope += ", " + _path_text(Path(self.project))
        return "%s@%s (%s)" % (NAME, _name(self.marketplace), scope)


def version(root: Path = ROOT) -> str:
    """The version in the plugin manifest this code was installed with."""
    try:
        manifest = json.loads((root / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        return str(manifest["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def claude_path(env: Mapping[str, str]) -> str:
    """The `claude` executable on PATH; refused as `no-claude` without one."""
    found = shutil.which("claude", path=env.get("PATH", ""))
    if not found:
        raise Refused("no-claude")
    return found


def _run(env: Mapping[str, str], args: Sequence[str], cwd: Optional[str] = None,
         ) -> subprocess.CompletedProcess:
    """One `claude plugin` command, reading nothing from standard input."""
    try:
        return subprocess.run([claude_path(env), "plugin", *args], env=dict(env), cwd=cwd,
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE if "--json" in args else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, text=True, timeout=TIMEOUT_S)
    except (subprocess.TimeoutExpired, UnicodeDecodeError):
        raise Refused("claude-plugin-failed") from None


def _check(env: Mapping[str, str], args: Sequence[str], say: Say, action: str,
           cwd: Optional[str] = None) -> None:
    """Report the failed operation without displaying private subprocess output."""
    try:
        if _run(env, args, cwd=cwd).returncode:
            raise Refused("claude-plugin-failed")
    except Refused:
        say("  Failed       " + action)
        raise


def _inventory(env: Mapping[str, str], args: List[str], key: str) -> List[dict]:
    done = _run(env, args)
    try:
        rows = json.loads(done.stdout) if not done.returncode else None
    except ValueError:
        rows = None
    if key == "id" and isinstance(rows, dict):
        rows = rows.get("installed")
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get(key), str)
                                              and row[key] for row in rows):
        raise Refused("claude-plugin-failed")
    return rows


def installs(env: Mapping[str, str]) -> List[Install]:
    """Every install of Claudalyst, from any marketplace and in any scope."""
    rows = _inventory(env, ["list", "--json"], "id")
    return [Install(row["id"], str(row.get("scope") or "unknown"), str(row.get("version") or "unknown"),
                    str(row.get("installPath") or ""),
                    row.get("projectPath") if row.get("scope") in ("project", "local")
                    and isinstance(row.get("projectPath"), str) else None)
            for row in rows
            if row["id"].partition("@")[0] == NAME]


def _in_place(install: Install, say: Say) -> bool:
    """True when the scope can be updated and its project directory is known."""
    if install.scope not in ("user", "project", "local", "managed"):
        say("  Skipped      %s. This scope does not support updates." % install.label())
        return False
    if install.scope not in ("project", "local"):
        return True
    if not install.project or not Path(install.project).is_absolute():
        say("  Skipped      %s. Its project folder is unknown." % install.label())
        return False
    if not Path(install.project).is_dir():
        say("  Skipped      %s. Its project folder is gone." % install.label())
        return False
    return True


def _runs_here(install: Install) -> bool:
    """The launcher's own rule: a user or managed install anywhere, a project or local one only
    in its project, so the refresh runs no install's code where its hooks would not run."""
    if install.scope in ("user", "managed"):
        return True
    if install.project is None or not Path(install.project).is_absolute():
        return False
    try:
        project, here = Path(install.project).resolve(), Path.cwd().resolve()
    except (OSError, RuntimeError):
        return False
    return project == here or project in here.parents


def _refresh_launcher(env: Mapping[str, str], home: Path, found: List[Install], say: Say) -> None:
    """Have the installed version rewrite the launcher, if one is installed."""
    if not launcher.is_ours(launcher.path(home)):
        return
    chosen = sorted((i for i in found if _runs_here(i)), key=lambda install: install.scope != "user")
    scripts = (Path(i.path) / "hooks/launch.sh" for i in chosen if Path(i.path).is_absolute())
    script = next((path for path in scripts if path.is_file()), None)
    if script is None:
        if found and not chosen:
            say("\nTerminal command\n  Not refreshed here. To refresh it, run\n    claudalyst launcher\n"
                "  in the project of a project or local install.")
        return
    try:
        done = subprocess.run(["/bin/sh", str(script), "launcher"], env=dict(env), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        say("\nTerminal command\n  The refresh timed out. To retry, run\n    claudalyst launcher")
        raise Refused("claude-plugin-failed") from None
    if done.returncode:
        say("\nTerminal command\n  The refresh failed. To retry, run\n    claudalyst launcher")


def update(env: Mapping[str, str], home: Path, say: Say) -> None:
    before = installs(env)
    if not before:
        raise Refused("not-installed")
    say("Claudalyst update\n\nProgress")
    before = [install for install in before if _in_place(install, say)]
    if not before:
        return
    for market in sorted({install.marketplace for install in before}):
        label = "Marketplace " + _name(market)
        _check(env, ["marketplace", "update", market], say, label)
        say("  Refreshed    " + label)
    for install in before:
        _check(env, ["update", install.id, "-s", install.scope], say, install.label(), cwd=install.project)
        say("  Checked      " + install.label())
    say("\nInstalled versions")
    try:
        after = {(i.id, i.scope, i.project): i for i in installs(env)}
    except Refused:
        say("  Claude Code accepted the updates, but its installed versions could not be read.")
        raise
    changed = False
    refreshed = []
    for install in before:
        now = after.get((install.id, install.scope, install.project))
        if now is None:
            say("  Unlisted     " + install.label())
            continue
        refreshed.append(now)
        if now.version != install.version:
            changed = True
            say("  Updated      %s -> %s    %s" % (_name(install.version), _name(now.version), install.label()))
        else:
            say("  Up to date   %s    %s" % (_name(now.version), install.label()))
    _refresh_launcher(env, home, refreshed, say)
    if changed:
        say("\nNext step\n  Start a new Claude Code session. To reload an open session, run\n    /reload-plugins")


def _unused_own_marketplace(env: Mapping[str, str], rows: List[dict]) -> bool:
    """True only when both inventories identify this repository as unused."""
    try:
        for row in rows:
            name, _, market = row["id"].partition("@")
            if not name or not market or "@" in market or market == OWN_MARKETPLACE:
                return False
        markets = _inventory(env, ["marketplace", "list", "--json"], "name")
    except Refused:
        return False
    own = [row for row in markets if row["name"] == OWN_MARKETPLACE]
    return len(own) == 1 and own[0].get("source") == "github" and own[0].get("repo") == "catanet/claudalyst"


def uninstall(env: Mapping[str, str], home: Path, say: Say) -> None:
    """Uninstall the user and local installs, keep project installs (they belong to a
    repository's team), and remove this repository's marketplace if the inventory shows it
    is unused. A remaining install or a non-default account keeps the shared launcher."""
    found = installs(env)
    say("Claudalyst uninstall\n\nPlugin installations")
    if not found:
        say("  Claude Code listed no Claudalyst plugin to uninstall.")
    for install in found:
        if install.scope in KEPT_SCOPES:
            say("  Kept         " + install.label())
            say("               Shared with this repository. Use /plugin there to remove it.")
        elif install.scope not in ("user", "local"):
            say("  Kept         %s. This scope does not support uninstall." % install.label())
        elif _in_place(install, say):
            _check(env, ["uninstall", install.id, "-s", install.scope], say, install.label(), cwd=install.project)
            say("  Uninstalled  " + install.label())
    try:
        remaining = _inventory(env, ["list", "--json"], "id")
    except Refused:
        remaining = None
    if remaining is not None and _unused_own_marketplace(env, remaining):
        say("\nMarketplace")
        if not _run(env, ["marketplace", "remove", OWN_MARKETPLACE, "--scope", "user"]).returncode:
            say("  Removed      " + OWN_MARKETPLACE)
        else:
            say("  Kept         %s. Claude Code could not remove it." % OWN_MARKETPLACE)
    target = launcher.path(home)
    if launcher.is_ours(target):
        say("\nTerminal command")
        account = shell_account(env, home)
        if account is None or account.skip_reason or account.key != DEFAULT:
            say("  Kept         %s" % _path_text(target))
            say("               Other accounts share this command. To remove it, delete the file.")
        elif remaining is None:
            say("  Kept         %s" % _path_text(target))
            say("               Claude Code could not confirm which installs remain.")
        elif any(row["id"].partition("@")[0] == NAME for row in remaining):
            say("  Kept         %s for the remaining Claudalyst install." % _path_text(target))
        elif launcher.remove(home):
            say("  Removed      %s" % _path_text(target))
