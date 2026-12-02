"""Run a model step: the `claude` executable in print mode, a file exchange, or a test double."""

import hashlib
import json
import os
import re
import shutil
import signal
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Mapping, Optional, Sequence

from typing import Protocol

from claudalyst.schemas import (MAX_ANSWER_CHARS, SchemaError, cap_numbers, parse_json_answer,
                                strict_loads, wire)

# The envelope carries the answer twice (result and structured_output), plus its own numbers.
ENVELOPE_MAX_CHARS = 2 * MAX_ANSWER_CHARS + 100000
ENVELOPE_NUMBER_CHARS = 40

# Bytes read from the child while it runs; past either limit the child is killed. A character
# of the envelope is at most four bytes of UTF-8.
MAX_STDOUT_BYTES = 4 * ENVELOPE_MAX_CHARS
MAX_STDERR_BYTES = 1 << 20
_CHUNK = 1 << 16

# Wording that names a usage limit; matched case-insensitively against failure text.
USAGE_LIMIT_PATTERNS = (
    r"usage limit",
    r"limit reached",
    r"limit will reset",
    r"rate limit",
    r"too many requests",
)

# Bounds for a reset time reported by the CLI, in seconds from now.
MIN_RETRY_AFTER = 1.0
MAX_RETRY_AFTER = 7 * 24 * 3600.0

# Wording of a connection or network failure, matched like the usage-limit wording.
TRANSIENT_PATTERNS = (
    r"\bECONN(?:REFUSED|RESET|ABORTED)\b",
    r"\bENOTFOUND\b",
    r"\bEAI_AGAIN\b",
    r"\bETIMEDOUT\b",
    r"\bENETUNREACH\b",
    r"connection (?:error|refused|reset|failed)",
    r"network (?:error|is unreachable)",
    r"unable to connect",
    r"could not resolve",
    r"fetch failed",
    r"socket hang up",
    r"overloaded",
)

_RESET_EPOCH = re.compile(r"\|\s*(\d{9,13})\b")

# Turns one model call may take. An answer that does not match `--json-schema` is sent back
# for the model to correct, which takes another turn; with one turn only, such a call ends as
# `error_max_turns` instead. No tool is available, so a turn can do nothing else.
MAX_TURNS = 3


class RunnerError(Exception):
    """A model step failed. A failed `claude` run (`classify_failure`) carries the CLI's own
    codes for it, each None when absent: `code`, the envelope's `subtype` (`failure_code`),
    `exit`, the exit code, and `status`, the API error status."""

    code = None  # type: Optional[str]
    exit = None  # type: Optional[int]
    status = None  # type: Optional[int]


# A result with the success subtype can still carry an API error.
_CODE = frozenset({"success", "error_during_execution", "error_max_turns",
                   "error_max_budget_usd", "error_max_structured_output_retries"})


def failure_code(value: Any) -> Optional[str]:
    """Return a known CLI result subtype, `other` for an unknown value, or None if absent."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and value in _CODE else "other"


class UsageLimitError(RunnerError):
    """The account hit its usage limit; retry_after is seconds from now, when known."""

    def __init__(self, message: str = "usage limit reached",
                 retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class TransientError(RunnerError):
    """The model call did not reach an answer for a reason that is not the range's fault: a
    connection or network failure, a server-side error, or a timeout before any output."""


class RunnerTimeout(RunnerError):
    """The model step did not finish in time."""


class NoOutputTimeout(RunnerTimeout, TransientError):
    """The model step timed out before it printed anything."""


class MalformedOutput(RunnerError):
    """The model step produced output that is not a usable answer."""


class PendingAnswer(RunnerError):
    """No answer exists yet for this prompt."""


class ModelRunner(Protocol):
    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        ...


def print_mode_argv(command: Sequence[str], model: str, effort: str,
                    schema: dict) -> List[str]:
    """The argument list for one tool-less, sessionless print-mode call of at most `MAX_TURNS`
    turns."""
    return [*command, "-p", "--model", model, "--effort", effort,
            "--max-turns", str(MAX_TURNS), "--tools", "", "--disallowedTools", "mcp__*",
            "--output-format", "json",
            "--json-schema", json.dumps(wire(schema), separators=(",", ":")),
            "--no-session-persistence"]


def _retry_after(text: str) -> Optional[float]:
    match = _RESET_EPOCH.search(text)
    if not match:
        return None
    epoch = float(match.group(1))
    if epoch > 1e11:  # milliseconds
        epoch /= 1000.0
    return min(max(epoch - time.time(), MIN_RETRY_AFTER), MAX_RETRY_AFTER)


def _envelope(stdout: str) -> Optional[dict]:
    try:
        value = strict_loads(stdout, ENVELOPE_NUMBER_CHARS, ENVELOPE_MAX_CHARS)
    except SchemaError:
        return None
    if isinstance(value, list):  # a stream of messages: the result is the last one
        value = next((v for v in reversed(value)
                      if isinstance(v, dict) and v.get("type") == "result"), None)
    return value if isinstance(value, dict) else None


def classify_failure(returncode: int, stdout: str, stderr: str) -> RunnerError:
    """Map a failed run to an error; the one place that recognizes a usage limit."""
    envelope = _envelope(stdout) or {}
    # Only the CLI's own message and stderr; never the model's answer.
    text = "\n".join([str(envelope.get("result") or ""), stderr or ""])
    limited = bool(envelope.get("is_error")) and envelope.get("api_error_status") == 429
    if not limited and returncode != 0:
        limited = any(re.search(p, text, re.IGNORECASE) for p in USAGE_LIMIT_PATTERNS)
    status = envelope.get("api_error_status")
    server_side = (isinstance(status, int) and not isinstance(status, bool)
                   and 500 <= status <= 599)
    if limited:
        error: RunnerError = UsageLimitError("usage limit reached", _retry_after(text))
    elif server_side or any(re.search(p, text, re.IGNORECASE) for p in TRANSIENT_PATTERNS):
        error = TransientError("model call failed before an answer")
    else:
        detail = str(envelope.get("subtype") or envelope.get("result") or stderr or "").strip()
        error = RunnerError("model run failed (exit %s) %s" % (returncode, detail[:200]))
    error.code = failure_code(envelope.get("subtype"))
    error.exit = returncode if isinstance(returncode, int) else None
    error.status = (status if isinstance(status, int) and not isinstance(status, bool)
                    and 100 <= status <= 599 else None)
    return error


def parse_output(stdout: str) -> dict:
    """The answer from a print-mode envelope: structured_output, else JSON in result."""
    envelope = _envelope(stdout)
    if envelope is None:
        raise MalformedOutput("output is not a JSON envelope")
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        try:
            cap_numbers(structured)
        except SchemaError:
            raise MalformedOutput("answer holds an over-long number")
        return structured
    result = envelope.get("result")
    if isinstance(result, str):
        try:
            value = parse_json_answer(result)
        except SchemaError:
            raise MalformedOutput("answer text is not valid JSON")
        if isinstance(value, dict):
            return value
    raise MalformedOutput("envelope has no structured answer")


def _kill_tree(proc: "subprocess.Popen") -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _drain(pipe: IO[bytes], limit: int, sink: List[bytes], done: "queue.Queue[bool]") -> None:
    """Read `pipe` into `sink` until end of file (puts True) or past `limit` bytes (False)."""
    total = 0
    try:
        while True:
            chunk = os.read(pipe.fileno(), _CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                done.put(False)
                return
            sink.append(chunk)
    except (OSError, ValueError):
        pass
    done.put(True)


def _feed(pipe: IO[bytes], data: bytes) -> None:
    try:
        pipe.write(data)
        pipe.close()
    except (OSError, ValueError):
        pass


def _close_pipes(proc: "subprocess.Popen") -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass


def _stop(proc: "subprocess.Popen", threads: List[threading.Thread]) -> None:
    """Kill the child's process tree and let go of its pipes."""
    _kill_tree(proc)
    for thread in threads:
        thread.join(2)  # a survivor outside the process group may still hold the pipes
    _close_pipes(proc)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _timeout(seconds: float, printed: bool) -> RunnerTimeout:
    message = "model run exceeded %s seconds" % seconds
    return RunnerTimeout(message) if printed else NoOutputTimeout(message)


class CliRunner(ModelRunner):
    """Runs the `claude` executable in print mode with the prompt on stdin.

    Standard output and standard error are read while the child runs, up to `max_stdout` and
    `max_stderr` bytes; past either the child is killed and the run is `MalformedOutput`.
    """

    def __init__(self, env: Mapping[str, str], cwd: Path,
                 command: Optional[Sequence[str]] = None,
                 max_stdout: int = MAX_STDOUT_BYTES, max_stderr: int = MAX_STDERR_BYTES) -> None:
        # CLAUDE_CODE_EFFORT_LEVEL would override --effort.
        self.env = {k: v for k, v in env.items() if k != "CLAUDE_CODE_EFFORT_LEVEL"}
        self.cwd = Path(cwd)
        if command is None:
            found = shutil.which("claude", path=self.env.get("PATH", ""))
            command = [found] if found else None
        self.command = list(command) if command else None
        self.max_stdout = max_stdout
        self.max_stderr = max_stderr

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        if prompt.lstrip().startswith("/"):
            raise ValueError("a prompt that starts with '/' would run a command")
        if not self.command:
            raise RunnerError("the claude executable was not found on PATH")
        # Encoded before the spawn: a lone surrogate (a JSON escape cut in half) is sent as
        # `?` rather than failing after the child started.
        data = prompt.encode("utf-8", "replace")
        argv = print_mode_argv(self.command, model, effort, schema)
        kwargs = {}  # type: Dict[str, Any]
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=self.env, cwd=str(self.cwd), **kwargs)
        except OSError as exc:
            raise RunnerError("could not start the claude executable: %s" % exc)
        out = []  # type: List[bytes]
        err = []  # type: List[bytes]
        threads = []  # type: List[threading.Thread]
        finished = False
        try:  # every way out but a finished run stops the child and lets go of its pipes
            assert proc.stdin is not None and proc.stdout is not None
            assert proc.stderr is not None
            deadline = time.monotonic() + timeout
            done = queue.Queue()  # type: queue.Queue[bool]
            for target, args in (
                    (_drain, (proc.stdout, self.max_stdout, out, done)),
                    (_drain, (proc.stderr, self.max_stderr, err, done)),
                    (_feed, (proc.stdin, data))):
                thread = threading.Thread(target=target, args=args, daemon=True)
                thread.start()
                threads.append(thread)
            for _ in range(2):  # one result per reader
                try:
                    within = done.get(timeout=max(deadline - time.monotonic(), 0))
                except queue.Empty:
                    raise _timeout(timeout, any(out))
                if not within:
                    raise MalformedOutput("model run output exceeded its limit")
            try:
                proc.wait(timeout=max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                raise _timeout(timeout, any(out))
            finished = True
        finally:
            if finished:
                _close_pipes(proc)
            else:
                _stop(proc, threads)
        stdout = b"".join(out).decode("utf-8", "replace")
        stderr = b"".join(err).decode("utf-8", "replace")
        envelope = _envelope(stdout) or {}
        if proc.returncode != 0 or envelope.get("is_error"):
            raise classify_failure(proc.returncode, stdout, stderr)
        return parse_output(stdout)


def _write_private(path: Path, text: str) -> None:
    """Write `path` atomically, readable and writable by its owner only."""
    tmp = path.with_name(".%s.%s.tmp" % (path.name, os.urandom(8).hex()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


class FileRunner(ModelRunner):
    """Exchanges prompts and answers through files, for a person or tool to answer.

    For synthetic diagnostics and benchmarks only, never for real transcripts: prompts stay in
    `in/` until the caller deletes the folder. Folders are created 0700 and files 0600, each
    written atomically.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        digest = hashlib.sha256()
        for part in (model, effort, prompt, json.dumps(wire(schema), sort_keys=True)):
            digest.update(part.encode("utf-8"))
            digest.update(b"\0")
        key = digest.hexdigest()[:16]
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in ("in", "out"):
            (self.folder / sub).mkdir(mode=0o700, exist_ok=True)
        _write_private(self.folder / "in" / (key + ".md"), prompt)
        _write_private(self.folder / "in" / (key + ".json"), json.dumps(
            {"model": model, "effort": effort, "schema": wire(schema)}))
        answer = self.folder / "out" / (key + ".json")
        if not answer.exists():
            raise PendingAnswer("no answer yet for " + key)
        try:
            value = strict_loads(answer.read_text(encoding="utf-8"))
        except (SchemaError, UnicodeDecodeError):
            raise MalformedOutput("answer file is not valid JSON: " + key)
        if not isinstance(value, dict):
            raise MalformedOutput("answer file is not a JSON object: " + key)
        return value
