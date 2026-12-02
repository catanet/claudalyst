#!/bin/sh
# Finds a Python 3.9+ interpreter (3.11+ recommended) and runs hooks/run.py with the given arguments.
# Shell builtins only, so it works with an empty PATH. A hook event never fails (exit 0);
# a command-line command that cannot be run prints one `claudalyst: <code>` line and exits 1.

case "$0" in
    */*) HERE=${0%/*} ;;
    *) HERE=. ;;
esac
ROOT=$(unset CDPATH; cd "$HERE/.." && pwd)
CHECK='import sys; sys.exit(sys.version_info < (3, 9))'

# Fails a command, never a hook event.
fail() {
    if [ "$1" = "hook" ]; then
        exit 0
    fi
    echo "claudalyst: $2"
    exit 1
}

PY=
if command -v python3 >/dev/null 2>&1 && python3 -I -c "$CHECK" >/dev/null 2>&1; then
    PY=python3
elif command -v python >/dev/null 2>&1 && python -I -c "$CHECK" >/dev/null 2>&1; then
    PY=python
elif command -v py >/dev/null 2>&1 && py -3 -I -c "$CHECK" >/dev/null 2>&1; then
    PY=py
fi

if [ -z "$PY" ]; then
    # The notice is for a person at a session start; the switch-off and background-run guards
    # (the same values the hook honors) silence it.
    if [ "$1" = "hook" ] && [ "$2" = "session-start" ] && [ "${CLAUDALYST_WORKER-}" != "1" ]; then
        case "${CLAUDALYST_DISABLE-}" in
            ""|0|[Ff][Aa][Ll][Ss][Ee])
                echo "Claudalyst is inactive: no Python 3.9 or newer was found on PATH (3.11 or newer is recommended)."
                ;;
        esac
    fi
    fail "$1" no-python
fi

[ -f "$ROOT/hooks/run.py" ] || fail "$1" no-entry-script

if [ "$PY" = "py" ]; then
    exec py -3 -I "$ROOT/hooks/run.py" "$@"
fi
exec "$PY" -I "$ROOT/hooks/run.py" "$@"
