"""Install the optional launcher, which resolves the installation at each invocation.

An installation counts only when Claude Code loads it: it is managed, or its plugin key is
turned on by the settings that decide it here, local over project over user. When none counts,
the launcher names the folder and the `claude plugin` commands that fix it (installing, or
turning on the installation in the scope whose setting turned it off); on a terminal it shows
them, with the marketplace source, offers to run them with argument lists and quiet output, and
runs the app once the folder resolves. An installation turned off by a setting of another scope
than its own gets no command: the message names that settings file.
"""
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path

from ..explain import REASONS
from ..paths import home_from_env
from ..review import Refused

NOT_RESTORED = ("The update may have put back an older terminal command, which does not know "
                "--dir. First make ~/.local/bin/claudalyst readable and its folder writable "
                "again, or move the file aside if you cannot tell it is yours. Then write the "
                "current one again from a Claude Code folder on 0.3.0 or later: "
                "sh <its plugin folder>/hooks/launch.sh launcher, or, once the command runs, "
                "CLAUDE_CONFIG_DIR=<its absolute path> claudalyst launcher.")
_RESOLVE = """
import json, os, stat, sys
from pathlib import Path


def read_own(target):
    # The launcher's text, read only from a regular file: a link is not followed and a FIFO is
    # never waited on (both read as empty, as does a missing file), and a file past the bound
    # is not read at all. None when a regular file is there but cannot be read now.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            data = handle.read(65537)
    except OSError:
        try:
            return None if stat.S_ISREG(os.lstat(target).st_mode) else ""
        except FileNotFoundError:
            return ""
        except OSError:
            return None
    return "" if len(data) > 65536 else data.decode("utf-8", "replace")


def find_home():
    # As paths.home_from_env: an absolute HOME, else the one the system records; never a
    # relative one, which would read an install record from the working folder.
    for key in ("HOME", "USERPROFILE"):
        value = os.environ.get(key)
        if value and os.path.isabs(value):
            return value
    try:
        import pwd
        found = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return ""
    return found if found and os.path.isabs(found) else ""


def read_json(target):
    # A JSON value, read only from a regular file of at most 4 MiB. A link is followed, since a
    # Claude Code folder may share its settings or plugins with another through one, but a FIFO
    # is never waited on. None when missing, unreadable, oversized or malformed.
    try:
        fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(4194305)
        return None if len(data) > 4194304 else json.loads(data.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def setting_files(base, root):
    # The settings that decide a plugin here, as Claude Code ranks them: local, project, user.
    return [("local", base / ".claude/settings.local.json"),
            ("project", base / ".claude/settings.json"), ("user", root / "settings.json")]


def decide(key, scope, base, root):
    # Whether Claude Code loads an installation, and the scope of the setting that decides it:
    # the first of `setting_files` that names its key, else its own scope. A managed
    # installation is always loaded; unreadable settings turn nothing on.
    if scope == "managed":
        return True, None
    for where, target in setting_files(base, root):
        settings = read_json(target)
        chosen = settings.get("enabledPlugins") if isinstance(settings, dict) else None
        if isinstance(chosen, dict) and key in chosen:
            return chosen[key] is True, where
    return False, scope


def resolve(root):
    # The entry script of the loaded installation that applies here, and the installation
    # that is turned off, as (key, its scope, the deciding scope, its project folder), the
    # most specific first (each None when there is none).
    record = read_json(root / "plugins/installed_plugins.json")
    plugins = record.get("plugins") if isinstance(record, dict) else None
    if not isinstance(plugins, dict):
        return None, None
    cwd = Path.cwd().resolve()
    choices = []
    off = None
    # From any marketplace: this repository's own, or a directory that lists Claudalyst.
    for key, found in plugins.items():
        if key.split("@")[0] != "claudalyst" or not isinstance(found, list):
            continue
        for entry in found:
            if not isinstance(entry, dict):
                continue
            scope = entry.get("scope")
            depth = -1
            p = None
            location = entry.get("installPath")
            if not isinstance(location, str) or not os.path.isabs(location):
                continue
            script = Path(location) / "hooks/launch.sh"
            try:
                if scope in ("project", "local"):
                    project = entry.get("projectPath")
                    if not isinstance(project, str) or not os.path.isabs(project):
                        continue
                    p = Path(project).resolve()
                    if p != cwd and p not in cwd.parents:
                        continue
                    depth = len(p.parts)
                elif scope not in ("user", "managed"):
                    continue
                if not script.is_file():
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            base = p or cwd
            on, where = decide(key, scope, base, root)
            updated = entry.get("lastUpdated")
            rank = (depth, updated if isinstance(updated, str) else "")
            if not on:
                if off is None or rank > off[0]:
                    off = (rank, (key, scope, where, str(base)))
                continue
            choices.append((rank, str(script)))
    return (max(choices)[1] if choices else None), (off[1] if off else None)


def of_key(root, key, script):
    # True when `script` is the entry script of an installation of `key`.
    record = read_json(root / "plugins/installed_plugins.json")
    plugins = record.get("plugins") if isinstance(record, dict) else None
    found = plugins.get(key) if isinstance(plugins, dict) else None
    return any(isinstance(e, dict) and isinstance(e.get("installPath"), str)
               and str(Path(e["installPath"]) / "hooks/launch.sh") == script
               for e in (found if isinstance(found, list) else ()))


def settle(root):
    try:
        return resolve(root)
    except (OSError, RuntimeError, AttributeError, KeyError, TypeError, ValueError):
        return None, None


def tilde(path):
    # A path under the home folder as ~/..., the way a person names it.
    base = home.rstrip("/")
    if base and path.startswith(base + "/"):
        return "~/" + path[len(base) + 1:]
    return path


def source_value(entry):
    # A marketplace record's source as a person types it, or None. A value that could read as
    # an option is never used.
    source = entry.get("source") if isinstance(entry, dict) else None
    if not isinstance(source, dict):
        return None
    field = {"github": "repo", "git": "url", "directory": "path"}.get(source.get("source"))
    value = source.get(field) if field else None
    if (isinstance(value, str) and value and value == value.strip() and value.isprintable()
            and not value.startswith("-") and (field != "path" or os.path.isabs(value))):
        return value
    return None


def source_of(root, market):
    # The source another Claude Code folder added this marketplace from, ~/.claude first, and
    # that folder; this repository and None when none did.
    folders = []
    if home:
        folders.append(os.path.join(home, ".claude"))
        try:
            with os.scandir(home) as found:
                names = sorted(e.name for e in found if e.name.startswith(".claude-") and e.is_dir())
        except OSError:
            names = []
        folders += [os.path.join(home, name) for name in names[:64]]
    for folder in folders:
        if os.path.normpath(folder) == os.path.normpath(str(root)):
            continue
        known = read_json(Path(folder) / "plugins/known_marketplaces.json")
        value = source_value(known.get(market) if isinstance(known, dict) else None)
        if value:
            return value, folder
    return "catanet/claudalyst", None


def registered(root, market):
    # The source `root` itself has this marketplace from: None when it has none, "" when it
    # has one whose source cannot be shown.
    known = read_json(root / "plugins/known_marketplaces.json")
    if not (isinstance(known, dict) and market in known):
        return None
    return source_value(known.get(market)) or ""


def plan(root, key, off):
    # The `claude plugin` argument lists that install `key` for `root`, or turn on the
    # installation `off` in its own scope.
    if off:
        return [["enable", key, "--scope", off[1]]]
    market = key.partition("@")[2] or "claudalyst"
    steps = []
    if registered(root, market) is None:
        steps.append(["marketplace", "add", source_of(root, market)[0]])
    steps.append(["install", key, "--scope", "user"])
    return steps


def redact(value):
    # A marketplace source as it may be printed: whole when it has no "?" or "#" (a query or
    # fragment can carry a token) and at most one "@", with only a user name before it (as
    # "git@host:org/repo"). Credentials can sit anywhere in any other form, so it is not shown.
    import re
    return value if re.match(r"(?:[\\w.-]+@)?[^@?#]*\\Z", value) else "<source not shown>"


def shown(step):
    # A step as a person types it, with its marketplace source as `redact` prints it.
    import shlex
    if step[:2] == ["marketplace", "add"]:
        step = step[:2] + [redact(step[2])] + step[3:]
    return " ".join(shlex.quote(part) for part in step)


def offer(root, off):
    # Nothing here is loaded: name the folder and the commands that install or turn on
    # Claudalyst for it, and on a terminal offer to run them. Returns the entry script once
    # the folder resolves to one; otherwise exits.
    import shlex, shutil, subprocess
    key = off[0] if off else "claudalyst@claudalyst"
    folder = tilde(str(root))
    if off and off[2] != off[1]:
        # Turned off by a setting of another scope than the installation's own: no command
        # turns it on without changing what that setting says, so name the file.
        name = dict(setting_files(Path(off[3]), root))[off[2]]
        print("Claudalyst is turned off for %s by %s. Set enabledPlugins %s to true there, "
              "or remove that entry." % (folder, tilde(str(name)), key), file=sys.stderr)
        sys.exit(1)
    inventory = root / "plugins/installed_plugins.json"
    record = read_json(inventory)
    if os.path.lexists(str(inventory)) and not (
            isinstance(record, dict) and isinstance(record.get("plugins"), dict)):
        # An inventory that cannot be read says nothing about what is installed: offer nothing.
        print("Claudalyst cannot tell whether it is installed for %s, since %s cannot be read. "
              "Check that file, or install it with /plugin install in Claude Code."
              % (folder, tilde(str(inventory))), file=sys.stderr)
        sys.exit(1)
    run_in = off[3] if off else None
    custom = bool(os.environ.get("CLAUDE_CONFIG_DIR"))
    prefix = ""
    if custom:
        typed = "~/" + shlex.quote(folder[2:]) if folder.startswith("~/") else shlex.quote(folder)
        prefix = "CLAUDE_CONFIG_DIR=" + typed + " "
    steps = plan(root, key, off)
    commands = "\\n".join("  " + prefix + "claude plugin " + shown(step) for step in steps)
    state = "turned off" if off else "not installed"
    verb = "Turn on" if off else "Install"
    how = "Turn it on" if off else "Install it"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Claudalyst is %s for %s. %s with:\\n%s" % (state, folder, how, commands),
              file=sys.stderr)
        sys.exit(1)
    claude = shutil.which("claude")
    if not claude:
        print("Claudalyst is %s for %s, and the claude command is not on PATH. Once it is, run:\\n%s"
              % (state, folder, commands), file=sys.stderr)
        sys.exit(1)
    if not off:
        market = key.partition("@")[2] or "claudalyst"
        source, seen = registered(root, market), None
        if source is None:
            source, seen = source_of(root, market)
        where = " (as %s has it)" % tilde(seen) if seen else ""
        hides = "<source not shown>" in commands  # what runs, read once with the steps
        if not source or redact(source) != source or hides:
            # A source that cannot be shown, or may hold credentials, is never installed from unseen.
            # Listed in the Claude folder that holds it, named even when it is ~/.claude, since
            # the shell may set CLAUDE_CONFIG_DIR to another; this one's own prefix otherwise.
            check = prefix
            if seen:
                held = tilde(seen)
                held = "~/" + shlex.quote(held[2:]) if held.startswith("~/") else shlex.quote(held)
                check = "CLAUDE_CONFIG_DIR=" + held + " "
            fill = " with that source in place of <source not shown>" if hides else ""
            print("Claudalyst is not installed for %s, and the source of its %s marketplace%s "
                  "cannot be shown. Check it with %sclaude plugin marketplace list, then run "
                  "these%s:\\n%s" % (folder, market, where, check, fill, commands), file=sys.stderr)
            sys.exit(1)
    print("Claudalyst is %s for %s, so Claude Code sessions there do not load it." % (state, folder))
    if not off:
        print("It comes from the %s marketplace (%s%s)." % (
            market, source, ", as %s has it" % tilde(seen) if seen else ""))
    print("This runs:\\n%s" % commands)
    try:
        if input("%s Claudalyst for %s? [Y/n] " % (verb, folder)).strip().lower() not in ("", "y", "yes"):
            sys.exit(1)
        env = dict(os.environ)
        if custom:
            env["CLAUDE_CONFIG_DIR"] = str(root)
        code = 0
        for step in steps:
            # Quiet, as install.sh runs it: Claude Code can print a private fetch URL.
            try:
                code = subprocess.call([claude, "plugin", *step], env=env, cwd=run_in,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            except OSError:
                code = 1
            if code != 0:
                break
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)
    script = settle(root)[0] if code == 0 else None
    if script is not None and not of_key(root, key, script):
        script = None  # another installation became eligible, not the one approved
    if script is None:
        print("Claude Code could not %s Claudalyst for %s. Run these to see why:\\n%s"
              % (verb.lower(), folder, commands), file=sys.stderr)
        sys.exit(1)
    print("Claudalyst is on for %s. Run /reload-plugins in sessions already open there." % folder,
          flush=True)
    return script


def launch(script, args):
    if args[:1] == ["update"] and home:
        # An older install's update rewrites this shared launcher with its own copy, which
        # knows no --dir: put this one back afterward.
        own = os.path.join(home, ".local/bin/claudalyst")
        mine = read_own(own) or ""
        import subprocess, tempfile
        code = subprocess.call(["sh", script, *args])
        after = read_own(own)
        if "--dir" in mine and after is None:
            # A regular launcher that cannot be read now: whether it still knows --dir
            # cannot be checked, so the update is not reported as a plain success.
            print("claudalyst: launcher-not-restored", file=sys.stderr)
            print("  " + NOT_RESTORED, file=sys.stderr)
            code = code or 1
        elif ("--dir" in mine and "--dir" not in after and not os.path.islink(own)
                and after.splitlines()[:2] == mine.splitlines()[:2]):
            try:
                # Created new under a name no one can plant, and given its mode only
                # through its own descriptor.
                fd, temp = tempfile.mkstemp(prefix=".claudalyst-", suffix=".tmp",
                                            dir=os.path.dirname(own))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(mine)
                        handle.flush()
                        if hasattr(os, "fchmod"):
                            os.fchmod(fd, 0o755)
                        else:
                            os.chmod(temp, 0o755)
                    os.replace(temp, own)
                except BaseException:
                    try:
                        os.unlink(temp)
                    except OSError:
                        pass
                    raise
            except OSError:
                print("claudalyst: launcher-not-restored", file=sys.stderr)
                print("  " + NOT_RESTORED, file=sys.stderr)
                code = code or 1
        sys.exit(code)
    os.execvp("sh", ["sh", script, *args])


home = find_home()
args = sys.argv[1:]
named = None
if args[:1] == ["--dir"]:
    if len(args) < 2:
        print("Name a Claude Code folder after --dir, for example --dir claude-work.", file=sys.stderr)
        sys.exit(2)
    named, args = args[1], args[2:]
elif args and args[0].startswith("--dir="):
    named, args = args[0][len("--dir="):], args[1:]
if named is not None and args and (args[0] == "--dir" or args[0].startswith("--dir=")):
    print("Choose one Claude Code folder with --dir.", file=sys.stderr)
    sys.exit(2)
if named is not None:
    # The folder --dir names, by the command line's rule (accounts.named_config_dir). It is
    # applied here and not passed on, so an account still on an older version runs as well.
    folder = named
    if named == "~" or named.startswith("~/"):
        folder = home + named[1:] if home else ""
    elif named and "/" not in named and named not in (".", ".."):
        folder = os.path.join(home, named if named.startswith(".") else "." + named) if home else ""
    if not folder or ".." in named.split("/") or not os.path.isdir(folder):
        print("claudalyst: config-dir-missing")
        if sys.stdout.isatty():
            print("  " + MISSING)
        sys.exit(1)
    os.environ["CLAUDE_CONFIG_DIR"] = os.path.normpath(os.path.abspath(folder))
raw = os.environ.get("CLAUDE_CONFIG_DIR", "")
root = None
if (raw or home) and not (raw and (raw != raw.strip() or not os.path.isabs(raw))):
    root = Path(raw) if raw else Path(home) / ".claude"
if root is not None:
    script, off = settle(root)
    try:
        launch(script or offer(root, off), args)
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        pass
print("Claudalyst is not installed. Install it with /plugin install in Claude Code, or with install.sh.",
      file=sys.stderr)
sys.exit(1)
""".replace("NOT_RESTORED", repr(NOT_RESTORED)).replace("MISSING", repr(REASONS["config-dir-missing"]))


MARK = "# Claudalyst terminal launcher"
PATH_ADVICE = ('Add the following line to your shell startup file (~/.bashrc, ~/.zshrc or ~/.profile).\n'
               'export PATH="$HOME/.local/bin:$PATH"\n'
               'Open a new terminal or run the export line in this one.')


def path(home: Path) -> Path:
    return home / ".local/bin/claudalyst"


def is_ours(target: Path) -> bool:
    """Check that the current regular file has the launcher marker."""
    try:
        before = target.lstat()
        if not stat.S_ISREG(before.st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(target, flags), encoding="utf-8", errors="replace") as handle:
            if not os.path.samestat(before, os.fstat(handle.fileno())):
                return False
            first = handle.readline(256)
            return first.startswith("#!") and first.endswith("\n") and handle.readline(256).strip() == MARK
    except OSError:
        return False


def remove(home: Path) -> bool:
    target = path(home)
    if not is_ours(target):
        return False
    target.unlink()
    return True


def _write_first(target: Path, script: str) -> None:
    """Install on a filesystem without hard links. Only write a newly created file."""
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused("launcher-exists") from None
    created = os.fstat(fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(script)
            handle.flush()
            if os.name != "nt":
                os.fchmod(fd, 0o755)
    except BaseException:
        try:
            if os.path.samestat(created, target.lstat()):
                target.unlink()
        except FileNotFoundError:
            pass
        raise


def install(home: Path, env) -> Path:
    target = path(home)
    folder = target.parent
    folder.mkdir(mode=0o755, exist_ok=True, parents=True)
    script = """#!/bin/sh
""" + MARK + """
check='import sys; sys.exit(sys.version_info < (3, 9))'
for interpreter in python3 python py; do
    flag=
    [ "$interpreter" != py ] || flag=-3
    if "$interpreter" $flag -I -c "$check" >/dev/null 2>&1; then
        exec "$interpreter" $flag -I -c """ + shlex.quote(_RESOLVE) + """ "$@"
    fi
done
echo 'Claudalyst requires Python 3.9 or newer.' >&2
exit 1
"""
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(script)
        os.chmod(temp, 0o755)
        if is_ours(target):
            # Refresh checks ownership before replacing the path.
            os.replace(temp, target)
        else:
            try:
                os.link(temp, target)
            except FileExistsError:
                raise Refused("launcher-exists") from None
            except OSError:
                _write_first(target, script)
    finally:
        temp.unlink(missing_ok=True)
    return target


def on_path(env) -> bool:
    home = home_from_env(env)
    found = shutil.which("claudalyst", path=env.get("PATH", ""))
    try:
        return home is not None and found is not None and path(home).samefile(found)
    except OSError:
        return False

