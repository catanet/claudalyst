"""Record the README's "See it run" animation from the real terminal app.

The script builds a throwaway home with a demo repository, a store of made-up learnings and
the `claudalyst` command, then opens a shell in a pseudo-terminal and uses the app the way a
person would: it types `claudalyst`, opens Browse learnings, moves down the list, opens one
learning and goes back. Every screen the terminal showed is kept with how long it stayed, and
the SVG replays them in order. Nothing outside the temporary folder is written, except the SVG.

    uv run --with pyte==0.8.2 python scripts/capture_app.py [OUTPUT]

The default output is assets/app-tour.svg. Linux and WSL only: it needs `pty`, `bash` and `git`.
"""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from html import escape
from pathlib import Path
from typing import Any, Dict, List

import pyte  # pyright: ignore[reportMissingImports]  # `uv run --with pyte==0.8.2`

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

COLS, ROWS = 120, 26
CELL_W, CELL_H, FONT = 7.9, 17, 13
PAD, BAR = 18, 34
BACKGROUND, FOREGROUND = "#0b0b0b", "#f5f5f5"
NAMED = {"black": "#0b0b0b", "red": "#e5484d", "green": "#b9dca2", "brown": "#fcd34d",
         "blue": "#93c5fd", "magenta": "#fda4af", "cyan": "#a5f3fc", "white": "#e7dcdd"}
PROMPT = "\\[\\e[38;2;229;72;77m\\]~/acme-api\\[\\e[0m\\] $ "
ALT_ON, ALT_OFF = b"\x1b[?1049h", b"\x1b[?1049l"
# The ends a read can have in the middle of either switch: they share all but the last byte.
SWITCH_HEADS = [ALT_ON[:n] for n in range(len(ALT_ON) - 1, 0, -1)]

RULES = [
    ("Add a new migration instead of editing a merged one",
     "Never edit a migration that has been merged; add a new migration instead.",
     "Merged migrations already ran in staging and production.",
     "never edit a merged migration, add a new one", "confirmed",
     "When changing the database schema."),
    ("Start the database before running the API tests",
     "Start the database with `docker compose up -d db` before running `pytest`.",
     "The integration tests connect to the local database.",
     "the tests need the db up first", "unconfirmed",
     "When running the test suite."),
    ("Call other services through the shared HTTP client",
     "Make outbound HTTP calls through `app.http.client`, not a new `requests` session.",
     "The shared client sets timeouts, retries and tracing headers.",
     "use our http client, it has the retries", "confirmed",
     "When code calls another service."),
    ("Keep API response fields in snake_case",
     "Name JSON response fields in snake_case, as the existing endpoints do.",
     "Clients parse the API with snake_case field names.",
     "fields are snake_case here", "unconfirmed",
     "When adding or changing an endpoint."),
]
SKILLS = [
    ("add-not-null-column", "Add a NOT NULL column without locking the table",
     "Use when a migration adds a required column to a large table.",
     "## When to use\nA migration adds a required column to a table with live traffic.\n\n"
     "## Steps\n1. Add the column as nullable, with a default.\n"
     "2. Backfill existing rows in batches of 10,000.\n"
     "3. Add the NOT NULL constraint in a separate migration.\n\n"
     "## Pitfalls\n- A single ALTER with NOT NULL rewrites and locks the table.\n\n"
     "## Verification\n- `SELECT count(*) ... WHERE col IS NULL` returns 0 before step 3.",
     "batch it, then add the constraint", "unconfirmed"),
    ("rotate-staging-keys", "Rotate the staging API keys",
     "Use when the staging API keys must be replaced.",
     "## Steps\n1. Create the new key in the secrets manager.\n2. Deploy staging.\n"
     "3. Revoke the old key once health checks pass.",
     "rotate staging keys like this", "confirmed"),
]


def demo_home(base: Path) -> tuple:
    """A home with a demo repository, Claude Code's folders, a seeded store and the launcher."""
    from claudalyst.app import launcher

    home = base / "home"
    repo = home / "acme-api"
    repo.mkdir(parents=True)
    (home / ".claude/plugins").mkdir(parents=True)
    # Only these variables: an inherited GIT_DIR, GIT_WORK_TREE, index, config or hook setting
    # would point the demo's commits at a real repository.
    git_env = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8",
               "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "-q", "-b", "main"], ["remote", "add", "origin", "https://github.com/acme/api.git"],
                 ["-c", "user.name=Demo", "-c", "user.email=demo@example.com", "commit", "-q",
                  "--allow-empty", "-m", "init"]):
        subprocess.run(["git", *args], cwd=repo, env=git_env, check=True)
    record = {"version": 2, "plugins": {"claudalyst@claudalyst": [
        {"scope": "user", "installPath": str(ROOT), "lastUpdated": "2026-01-01T00:00:00Z"}]}}
    (home / ".claude/plugins/installed_plugins.json").write_text(json.dumps(record), encoding="utf-8")
    env = {"HOME": str(home), "USER": "demo", "LANG": "C.UTF-8", "TERM": "xterm-256color",
           "COLORTERM": "truecolor", "GIT_CONFIG_NOSYSTEM": "1", "PS1": PROMPT,
           "PATH": os.pathsep.join((str(home / ".local/bin"), os.environ.get("PATH", ""))),
           "CLAUDALYST_HOME": str(home / ".local/share/claudalyst")}
    launcher.install(home, env)
    seed(env, repo)
    return home, repo, env


def seed(env: dict, repo: Path) -> None:
    from claudalyst import cli, db, items, jobs
    from claudalyst.identity import resolve_repo

    with open(os.devnull, "w") as quiet:
        if cli.main(["config", "set", "shared_edits", "local"], env, quiet) != 0:
            raise SystemExit("could not set up the demo's settings")
    ctx = cli._Context(env)
    conn = ctx.connect()
    # The demo's own environment, as the recorded app has it: the maintainer's git settings
    # (a URL rewrite, say) would give the seed another repository id than the app finds.
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        target = resolve_repo(str(repo))
    finally:
        os.environ.clear()
        os.environ.update(saved)
    cli._ensure_repo(conn, target)
    now = time.time()
    entries: List[Dict[str, Any]] = [dict(kind="rule", title=t, text=x, why=w, quote=q, status=s, description=d)
               for t, x, w, q, s, d in RULES]
    entries += [dict(kind="skill", name=n, title=t, description=d, body=b, quote=q, status=s)
                for n, t, d, b, q, s in SKILLS]
    entries.append(dict(kind="rule", title="Write commit subjects in the imperative mood",
                        text="Write commit subjects in the imperative mood, under 72 characters.",
                        why="It matches how git itself phrases its messages.",
                        quote="imperative subjects please", status="confirmed", user_scope=True,
                        description="When writing a commit message."))
    for age, entry in enumerate(entries):
        quote = entry.pop("quote")
        user_scope = bool(entry.pop("user_scope", False))
        item = items.Item(id=items.new_id(entry["kind"]), user_scope=user_scope,
                          repos=[] if user_scope else [target.id], requirements=[],
                          origin_repo=target.id, created=now - 86400 * (age + 2),
                          updated=now - 3600 * (age + 1), **entry)
        items.put(conn, item)
        items.add_evidence(conn, item.id, items.Evidence("session-%d" % age, "segment", quote,
                                                         now - 86400 * (age + 1)))
    projects = Path(env["HOME"]) / ".claude/projects" / "acme-api"
    projects.mkdir(parents=True)
    for index, minutes in enumerate((3, 1)):
        transcript = projects / ("demo-%d.jsonl" % index)
        transcript.write_text("{}\n" * (4000 * (index + 2)), encoding="utf-8")
        jobs.enqueue(ctx.paths, jobs.Job(
            id="job-demo-%d" % index, kind="segment", account="default", cwd=str(repo),
            repo_id=target.id, env_tag="linux", created=now - 60 * minutes,
            session_id="5f2c9a%02d" % index, transcript_path=str(transcript),
            end_offset=transcript.stat().st_size, not_before=now + 600 * index))
    for index, (minutes, took, summary) in enumerate((
            (18, 74, {"kind": "segment", "applied": 2}),
            (52, 41, {"kind": "segment", "nothing": 1}),
            (95, 88, {"kind": "segment", "applied": 1}))):
        job_id = "run-demo-%d" % index
        db.run_started(conn, job_id, "default", target.id, now - 60 * minutes, json.dumps(summary))
        db.run_finished(conn, job_id, "done", None, now - 60 * minutes + took)
    conn.close()


class Terminal:
    """A shell in a pseudo-terminal, with a pyte screen fed from what it prints. The shell's
    lines come back when a program leaves the alternate screen, as in a terminal. A switch
    split across two reads is held until its rest arrives and then handled whole."""

    def __init__(self, repo: Path, env: dict):
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.saved = None
        self.held = b""  # the start of a switch that the last read ended in
        self.frames = []
        pid, self.fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
            os.chdir(repo)
            os.execve("/bin/bash", ["bash", "--noprofile", "--norc", "-i"], env)
        self.pid = pid

    def feed(self, data: bytes) -> None:
        data = self.held + data
        cut = next((len(head) for head in SWITCH_HEADS if data.endswith(head)), 0)
        data, self.held = data[:len(data) - cut], data[len(data) - cut:]
        for part in re.split(b"(" + re.escape(ALT_ON) + b"|" + re.escape(ALT_OFF) + b")", data):
            if part == ALT_ON:
                self.saved = ([dict(self.screen.buffer[y]) for y in range(ROWS)],
                              self.screen.cursor.x, self.screen.cursor.y)
                self.screen.reset()
            elif part == ALT_OFF and self.saved is not None:
                rows, x, y = self.saved
                self.screen.reset()
                for index, row in enumerate(rows):
                    self.screen.buffer[index].update(row)
                self.screen.cursor_position(y + 1, x + 1)
                self.saved = None
            elif part:
                self.stream.feed(part)

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.03)
            if not ready:
                continue
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if b"\x1b[6n" in data:  # answer cursor position requests as a terminal would
                os.write(self.fd, b"\x1b[%d;%dR" % (self.screen.cursor.y + 1, self.screen.cursor.x + 1))
            self.feed(data)

    def text(self) -> str:
        return "\n".join(self.screen.display)

    def wait_for(self, needle: str, timeout: float = 15.0) -> None:
        end = time.monotonic() + timeout
        while needle not in self.text():
            if time.monotonic() > end:
                raise SystemExit("never saw %r on screen:\n%s" % (needle, self.text()))
            self.pump(0.1)
        self.pump(0.6)  # let the frame settle

    def keep(self, seconds: float) -> None:
        """Record the screen as it is now, shown for `seconds`."""
        cells = [[self.screen.buffer[y][x] for x in range(COLS)] for y in range(ROWS)]
        shell = self.saved is None and not self.screen.cursor.hidden  # the app draws its own focus
        cursor = (self.screen.cursor.x, self.screen.cursor.y) if shell else None
        self.frames.append((cells, cursor, seconds))

    def press(self, key: str, needle: str = "", hold: float = 0.6) -> None:
        os.write(self.fd, key.encode())
        if needle:
            self.wait_for(needle)
        else:
            self.pump(0.35)
        self.keep(hold)

    def type(self, text: str, then: float = 1.0) -> None:
        """Type `text` key by key, then hold the typed line for `then` seconds."""
        for index, char in enumerate(text):
            os.write(self.fd, char.encode())
            self.pump(0.08)
            last = index == len(text) - 1
            self.keep(then if last else (0.09, 0.13, 0.07, 0.11)[index % 4])

    def close(self) -> None:
        try:
            os.kill(self.pid, 9)
            os.waitpid(self.pid, 0)
        except OSError:
            pass


def color(value: str, default: str) -> str:
    if value == "default":
        return default
    if re.fullmatch(r"[0-9a-fA-F]{6}", value):
        return "#" + value.lower()
    return NAMED.get(value.replace("bright", ""), default)


def styled(char) -> tuple:
    fg, bg = color(char.fg, FOREGROUND), color(char.bg, BACKGROUND)
    return (bg, fg, char.bold) if char.reverse else (fg, bg, char.bold)


def render_frame(cells: list, cursor, index: int) -> str:
    out = ['<g class="frame f%d">' % index]
    for y, row in enumerate(cells):
        top = BAR + PAD + y * CELL_H
        x = 0
        while x < COLS:
            style = styled(row[x])
            end = x + 1
            while end < COLS and styled(row[end]) == style:
                end += 1
            fg, bg, bold = style
            text = "".join(c.data or "" for c in row[x:end])
            left = PAD + x * CELL_W
            if bg != BACKGROUND:
                out.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="%s"/>'
                           % (left, top, (end - x) * CELL_W + 0.4, CELL_H, bg))
            if text.strip():
                weight = ' font-weight="700"' if bold else ""
                out.append('<text x="%.1f" y="%.1f" fill="%s"%s textLength="%.1f" '
                           'lengthAdjust="spacingAndGlyphs">%s</text>'
                           % (left, top + CELL_H * 0.75, fg, weight, (end - x) * CELL_W, escape(text)))
            x = end
    if cursor is not None:
        out.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="#e5484d" opacity="0.85"/>'
                   % (PAD + cursor[0] * CELL_W, BAR + PAD + cursor[1] * CELL_H, CELL_W, CELL_H))
    out.append("</g>")
    return "\n".join(out)


def render(frames: list, still: int) -> str:
    """Every frame in order, each shown for its own time, with hard cuts like a terminal."""
    width = PAD * 2 + COLS * CELL_W
    height = BAR + PAD * 2 + ROWS * CELL_H
    total = sum(seconds for _, _, seconds in frames)
    styles = [".frame{opacity:0;animation-duration:%.2fs;animation-iteration-count:infinite;"
              "animation-timing-function:step-end}" % total]
    start = 0.0
    for index, (_, _, seconds) in enumerate(frames):
        begin, finish = 100 * start / total, 100 * (start + seconds) / total
        steps = ["0%{opacity:0}"] if begin > 0 else []
        steps.append("%.3f%%{opacity:1}" % begin)
        steps.append("%.3f%%{opacity:0}" % finish)
        styles.append("@keyframes k%d{%s}.f%d{animation-name:k%d}" % (index, "".join(steps), index, index))
        start += seconds
    styles.append("@media (prefers-reduced-motion:reduce){.frame{animation:none}.f%d{opacity:1}}" % still)
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %.0f %.0f" width="%.0f" height="%.0f" '
             'role="img" aria-labelledby="tour-title">' % (width, height, width, height),
             '<title id="tour-title">The claudalyst terminal app: opening Browse learnings and one '
             'learned rule in a demo repository</title>',
             "<style>%s text{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',"
             "monospace;font-size:%dpx;white-space:pre}</style>" % ("".join(styles), FONT),
             '<rect width="100%%" height="100%%" rx="12" fill="%s" stroke="#3a1a1f"/>' % BACKGROUND,
             '<path d="M0 12a12 12 0 0 1 12-12h%.0fa12 12 0 0 1 12 12v%dH0z" fill="#161012"/>'
             % (width - 24, BAR - 12)]
    for i, fill in enumerate(("#e5484d", "#7d434b", "#4a2a30")):
        parts.append('<circle cx="%d" cy="%d" r="6" fill="%s"/>' % (20 + i * 20, BAR // 2, fill))
    parts.append('<text x="%.0f" y="%d" fill="#b3a6a8" text-anchor="middle" font-size="13">'
                 '~/acme-api</text>' % (width / 2, BAR // 2 + 5))
    parts.extend(render_frame(cells, cursor, i) for i, (cells, cursor, _) in enumerate(frames))
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def record(term: Terminal) -> int:
    """Use the app as a person would; returns the frame to show when motion is reduced."""
    term.wait_for("$")
    term.keep(1.0)
    term.type("claudalyst")
    term.press("\r", "Browse learnings", 2.2)
    term.press("\r", RULES[0][0][:16], 1.4)  # the demo repository's own rules are listed
    still = len(term.frames) - 1
    for key, hold in (("B", 0.7), ("B", 0.7), ("B", 1.0), ("A", 0.4), ("A", 0.4), ("A", 0.9)):
        term.press("\x1b[" + key, hold=hold)  # down the list, then back up to the first rule
    term.press("\r", "Evidence", 3.6)
    term.press("\x1b", "Filter:", 1.2)
    term.press("\x1b", "Queue and runs", 1.0)
    term.press("q", "$ ", 1.6)
    return still


def main() -> None:
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "assets/app-tour.svg"
    for tool in ("git", "bash"):
        if not shutil.which(tool):
            raise SystemExit(tool + " is required")
    base = Path(tempfile.mkdtemp(prefix="claudalyst-demo-"))
    term = None
    try:
        _home, repo, env = demo_home(base)
        term = Terminal(repo, env)
        still = record(term)
        output.write_text(render(term.frames, still), encoding="utf-8")
        print("wrote %s (%d frames, %.1fs)" % (output, len(term.frames), sum(f[2] for f in term.frames)))
    finally:
        if term is not None:
            term.close()
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
