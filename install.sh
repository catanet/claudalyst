#!/bin/sh
# Installs Claudalyst on Linux or WSL: the Claude Code plugin, then the `claudalyst` terminal
# command. Running it again brings an existing install to the latest version.
#
#   curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
#   curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh -s -- --version v0.3.0
#
# Claude Code does the install (`claude plugin`), so nothing here edits its files. Every command
# reads its input from /dev/null: under `curl | sh` standard input is this script itself.
# Everything runs inside main, so a download cut short runs nothing.

set -eu

SOURCE=${CLAUDALYST_SOURCE:-catanet/claudalyst}
PLUGIN=claudalyst@claudalyst
CLAUDE_CODE_URL=https://docs.anthropic.com/en/docs/claude-code

# An absent user install prints nothing. An unusable inventory fails the check.
FIND_ROOT='
import json, os, sys
rows = json.load(sys.stdin)
if isinstance(rows, dict):
    rows = rows.get("installed")
if not isinstance(rows, list):
    sys.exit(1)
for row in rows:
    if isinstance(row, dict) and row.get("id") == "claudalyst@claudalyst" and row.get("scope") == "user":
        path = row.get("installPath")
        if not isinstance(path, str) or not os.path.isabs(path) or "\n" in path or "\0" in path:
            sys.exit(1)
        print(path)
        break
'

plugin_root() {
    rows=$(claude plugin list --json </dev/null 2>/dev/null) || return 1
    printf '%s\n' "$rows" | "$py" -I -c "$FIND_ROOT" 2>/dev/null
}

plugin_change() {
    # Claude Code and git can include the private fetch URL in their output.
    claude plugin "$@" </dev/null >/dev/null 2>&1
}

section() {
    if [ "$shown_title" = no ]; then
        printf 'Claudalyst installer\n'
        shown_title=yes
    fi
    printf '\n%s\n' "$1"
    shift
    if [ "$#" -gt 0 ]; then
        printf '  %s\n' "$@"
    fi
}

fail() {
    {
        section "$stopped" "$1"
        shift
        section "Next step" "$@"
    } >&2
    exit 1
}

usage() {
    section "Usage" 'sh install.sh [--version TAG]'
    section "Options" \
        '--version TAG   Pin a new marketplace to a release tag, such as v0.3.0.' \
        '-h, --help      Show this help.'
    section "Installation" \
        'Installs the plugin for your Claude Code user and the command in ~/.local/bin.' \
        'Run the installer again to update. An existing marketplace keeps its pin.'
}

python_cmd() {
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 &&
            "$candidate" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' </dev/null >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

main() {
    shown_title=no
    stopped="Installation stopped"
    ref=
    while [ $# -gt 0 ]; do
        case $1 in
            --version)
                [ -n "${2-}" ] || fail "--version needs a release tag." "Rerun the installer with --version TAG, for example --version v0.3.0."
                ref=$2
                shift 2
                ;;
            --version=*)
                ref=${1#--version=}
                [ -n "$ref" ] || fail "--version needs a release tag." "Rerun the installer with --version TAG, for example --version v0.3.0."
                shift
                ;;
            -h | --help)
                usage
                return 0
                ;;
            *)
                fail "Unrecognized installer option." "Pass --help to see the supported options."
                ;;
        esac
    done

    [ "$(uname -s 2>/dev/null)" = Linux ] || fail "This installer requires Linux or WSL." "Run it in a Linux or WSL shell."
    py=$(python_cmd) || fail "Python 3.9 or newer was not found on PATH." \
        "Install Python 3.9 or newer, then rerun the installer. Python 3.11 or newer is recommended."
    "$py" -I -c 'import sqlite3, sys; sys.exit(tuple(map(int, sqlite3.sqlite_version.split(".")[:2])) < (3, 24))' \
        </dev/null >/dev/null 2>&1 || fail "Python's sqlite3 module requires SQLite 3.24 or newer." \
            "Install a Python build with a supported SQLite version, then rerun the installer."
    command -v claude >/dev/null 2>&1 ||
        fail "Claude Code was not found on PATH." "Install Claude Code, log in, then rerun the installer." "$CLAUDE_CODE_URL"

    command -v git >/dev/null 2>&1 ||
        fail "Claude Code needs Git to fetch the marketplace." "Install Git on PATH, then rerun the installer."

    root=$(plugin_root) || fail "Could not read the Claude Code plugin inventory." \
        "Check the installed plugins, then rerun the installer." "  claude plugin list"
    if [ -n "$root" ]; then
        stopped="Update stopped"
    fi
    markets=$(claude plugin marketplace list --json </dev/null 2>/dev/null) || fail "Could not list the Claude Code marketplaces." \
        "Check the registered marketplaces, then rerun the installer." "  claude plugin marketplace list"
    present=$(printf '%s\n' "$markets" | "$py" -I -c '
import json, os, re, sys
from urllib.parse import urlsplit

def repository(value, kind):
    value = value.partition("#")[0].rstrip("/")
    if kind in (None, "github") and re.fullmatch(r"[\w.-]+/[\w.-]+(?:@.+)?", value):
        host, path = "github.com", value.partition("@")[0]
    elif kind in (None, "git"):
        # Git also accepts user@host:path as an SSH address.
        value = re.sub(r"^([^/@:]+@)?(github\.com|gitlab\.com):(?=[\w.-]+/)",
                       r"ssh://\1\2/", value, flags=re.I)
        try:
            url = urlsplit(value)
            ports = {"https": 443, "http": 80, "ssh": 22, "git": 9418}
            if url.scheme not in ports or url.query or url.port not in (None, ports[url.scheme]):
                return None
            host, path = url.hostname, url.path.removeprefix("/")
        except ValueError:
            return None
    else:
        return None
    path = path.removesuffix(".git")
    parts = path.split("/")
    if len(parts) < 2 or any(p in (".", "..") or not re.fullmatch(r"[\w.-]+", p) for p in parts):
        return None
    if host == "github.com" and len(parts) == 2:
        return host, path.lower()
    if host == "gitlab.com":
        return host, path
    return None

def displayed(address):
    if not address.isprintable():
        return "(unrecognized address)"
    try:
        url = urlsplit(address)
    except ValueError:
        return "(unrecognized address)"
    if not url.netloc:
        return re.split(r"[?#]", address, maxsplit=1)[0].rsplit("@", 1)[-1]
    return url._replace(netloc=url.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()

rows = json.load(sys.stdin)
if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("name"), str) for r in rows):
    sys.exit(1)
own = [r for r in rows if r["name"] == "claudalyst"]
if len(own) > 1:
    sys.exit(1)
if own and not sys.argv[2]:
    row = own[0]
    kind = row.get("source")
    if not isinstance(kind, str):
        sys.exit(1)
    key = {"github": "repo", "git": "url", "url": "url", "directory": "path", "file": "path"}.get(kind)
    address = row.get(key) if key else None
    requested = sys.argv[1]
    if not isinstance(address, str) or not address or not address.isprintable():
        sys.exit(3)
    if requested in (".", "..") or requested.startswith(("./", "../", "/", "~")):
        matches = (kind in ("directory", "file") and os.path.isabs(address) and
                   os.path.realpath(os.path.expanduser(requested)) == os.path.realpath(address))
    else:
        expected = repository(requested, None)
        matches = expected is not None and expected == repository(address, kind)
        if not matches and kind in ("git", "url") and repository(requested, "github") is None:
            matches = requested.partition("#")[0] == address
    if not matches:
        print(displayed(address))
        print(displayed(requested))
        print("here" if kind == "directory" and os.path.isabs(address)
              and os.path.realpath(address) == os.getcwd() else "other")
        sys.exit(2)
print("yes" if own else "no")
' "$SOURCE" "$root" 2>/dev/null) || {
        case $? in
            2)
                {
                    IFS= read -r registered
                    IFS= read -r requested
                    IFS= read -r location
                } <<EOF
$present
EOF
                {
                    section "Marketplace source conflict" "Registered   $registered" "Requested    $requested"
                    section "Choose how to continue"
                    if [ "$location" = here ]; then
                        printf '%s\n' '  1. Keep this local checkout. Run this command in the current directory.' \
                            '       export CLAUDALYST_SOURCE="$PWD"'
                    else
                        printf '%s\n' '  1. Keep the registered marketplace.' \
                            '     Set CLAUDALYST_SOURCE to its original address in your shell.'
                    fi
                    printf '%s\n' '' '  2. Switch to the requested source. Remove the current registration.' \
                        '     This also uninstalls every plugin installed from it. Learned rules stay.' \
                        '       claude plugin marketplace remove claudalyst' '' 'Rerun the installer after either choice.'
                } >&2
                exit 1
                ;;
            3)
                fail "The registered claudalyst marketplace has an unrecognized source." \
                    "Remove the registration, then rerun the installer." \
                    "This also uninstalls every plugin installed from it. Learned rules stay." \
                    "  claude plugin marketplace remove claudalyst"
                ;;
            *)
                fail "Could not read the Claude Code marketplace inventory." \
                    "Check the registered marketplaces, then rerun the installer." "  claude plugin marketplace list"
                ;;
        esac
    }
    section "Progress"
    if [ "$present" = yes ]; then
        printf '  [1/3] Updating the marketplace\n'
        if [ -n "$ref" ]; then
            printf '        The existing marketplace keeps its current pin.\n'
        fi
        plugin_change marketplace update claudalyst || fail "Claude Code could not update the marketplace." \
            "Run the update in your shell for details." "  claude plugin marketplace update claudalyst"
    else
        source=$SOURCE${ref:+#$ref}
        printf '  [1/3] Adding the marketplace\n'
        plugin_change marketplace add "$source" || fail "Claude Code could not add the marketplace." \
            "Check the source address and your access to it, then rerun the installer."
    fi

    if [ -n "$root" ]; then
        complete="Update complete"
        printf '  [2/3] Updating the Claude Code plugin\n'
        plugin_change update "$PLUGIN" -s user || fail "Claude Code could not update the plugin." \
            "Run the update in your shell for details." "  claude plugin update $PLUGIN -s user"
    else
        complete="Installation complete"
        printf '  [2/3] Installing the Claude Code plugin\n'
        plugin_change install "$PLUGIN" -s user || fail "Claude Code could not install the plugin." \
            "Run the install in your shell for details." "  claude plugin install $PLUGIN -s user"
    fi

    printf '  [3/3] Setting up the terminal command\n'
    root=$(plugin_root) && [ -n "$root" ] || fail "Claude Code did not report the installed plugin folder." \
        "Check the user installation, then rerun the installer." "  claude plugin list"
    out=$(sh "$root/hooks/launch.sh" launcher </dev/null 2>/dev/null) || {
        if [ "$out" = "claudalyst: launcher-exists" ]; then
            section "$complete" "The Claude Code plugin is installed." "The installer kept the existing file at ~/.local/bin/claudalyst."
            section "Next steps" "Start Claude Code or run /reload-plugins in an open session." \
                "To install the terminal command, move the existing file aside and rerun the installer."
            return 0
        fi
        fail "The Claude Code plugin is installed. Setting up ~/.local/bin/claudalyst failed." \
            "Check that ~/.local/bin is writable, then rerun the installer."
    }

    section "$complete" "Plugin            $PLUGIN (user scope)" "Terminal command  ~/.local/bin/claudalyst"
    command=claudalyst
    if [ ! "$(command -v claudalyst || :)" -ef "$HOME/.local/bin/claudalyst" ]; then
        command='~/.local/bin/claudalyst'
    fi
    section "Next steps" "1. Start Claude Code or run /reload-plugins in an open session." \
        "2. Run this command in your repository." "     $command"
    if [ "$command" != claudalyst ]; then
        section "Shell PATH" 'To use the short command, add this line to ~/.bashrc, ~/.zshrc or ~/.profile.' \
            '  export PATH="$HOME/.local/bin:$PATH"' 'Open a new terminal or run the export line in this shell.'
    fi
    section "Manage the plugin" "Update      $command update" "Uninstall   $command uninstall"
}

{
    main "$@"
}
