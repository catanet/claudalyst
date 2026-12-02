import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from claudalyst import runner

from claudalyst.runner import (CliRunner, FileRunner, MalformedOutput, PendingAnswer,
                               RunnerError, RunnerTimeout, TransientError, UsageLimitError,
                               classify_failure, parse_output, print_mode_argv)
from tests.helpers import STUB, TempDir, stub_env, temp_env, typed

SCHEMA = {"type": "object"}


def read_log(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class TestArgv(unittest.TestCase):
    def test_argv_is_exact(self):
        self.assertEqual(
            print_mode_argv(["claude"], "sonnet", "low", {"type": "object"}),
            ["claude", "-p", "--model", "sonnet", "--effort", "low",
             "--max-turns", str(runner.MAX_TURNS),
             "--tools", "", "--disallowedTools", "mcp__*", "--output-format", "json",
             "--json-schema", '{"type":"object"}', "--no-session-persistence"])

    def test_no_tools_and_no_bypass(self):
        a = print_mode_argv(["claude"], "m", "e", {})
        self.assertEqual(a[a.index("--tools") + 1], "")
        self.assertEqual(a[a.index("--disallowedTools") + 1], "mcp__*")
        for bad in ("--dangerously-skip-permissions", "bypassPermissions",
                    "--allowedTools", "--add-dir", "--bare", "--permission-mode"):
            self.assertFalse(any(bad in x for x in a))


class TestCliRunner(unittest.TestCase):
    def setUp(self):
        self._ctx = temp_env()
        self.te = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.cwd = self.te.paths.root / "worker-cwd"
        self.cwd.mkdir(parents=True, exist_ok=True)

    def runner(self, mode, answers=None, extra=None, lookup=False, **limits):
        """A CliRunner on the stub; started through the interpreter unless lookup."""
        base = dict(self.te.env)
        base.update(extra or {})
        env, log = stub_env(base, mode, answers)
        command = None if lookup else [sys.executable, str(STUB / "claude")]
        return CliRunner(env, self.cwd, command=command, **limits), log

    def call(self, r, prompt="hello", timeout: float = 20):
        return r.run(prompt, model="m", effort="low", schema=SCHEMA, timeout=timeout)

    def test_prompt_goes_through_stdin(self):
        r, log = self.runner("success", [{"a": 1}])
        prompt = "summarize this transcript"
        self.call(r, prompt)
        entry = read_log(log)[0]
        self.assertEqual(entry["stdin"], prompt)
        self.assertFalse(any(prompt in x for x in entry["argv"]))

    def test_a_prompt_with_a_lone_surrogate_is_sent_with_it_replaced(self):
        r, log = self.runner("success", [{"a": 1}])
        self.assertEqual(self.call(r, "cut \ud83d here"), {"a": 1})
        self.assertIn("cut ? here", read_log(log)[0]["stdin"])

    def test_a_failure_after_the_spawn_stops_the_child(self):
        r, _log = self.runner("success", [{"a": 1}])
        started = []  # type: List[Any]
        real = runner.subprocess.Popen

        def spawn(*args: Any, **kwargs: Any) -> Any:
            started.append(real(*args, **kwargs))
            return started[-1]

        with mock.patch.object(runner.subprocess, "Popen", side_effect=spawn), \
                mock.patch.object(runner.threading.Thread, "start",
                                  side_effect=RuntimeError("no thread")):
            with self.assertRaises(RuntimeError):
                self.call(r)
        [proc] = started
        self.assertIsNotNone(proc.poll())
        self.assertTrue(proc.stdin.closed and proc.stdout.closed)

    def test_slash_prompt_is_refused(self):
        r, log = self.runner("success", [{"a": 1}])
        for prompt in ("/compact", "  /clear"):
            with self.assertRaises(ValueError):
                self.call(r, prompt)
        self.assertEqual(read_log(log), [])

    def test_runs_in_given_cwd_with_given_env(self):
        r, log = self.runner("success", [{}], extra={"CLAUDALYST_WORKER": "1"})
        self.call(r)
        entry = read_log(log)[0]
        self.assertEqual(Path(entry["cwd"]).resolve(), self.cwd.resolve())
        self.assertEqual(entry["CLAUDALYST_WORKER"], "1")

    def test_effort_override_is_removed_from_child_env(self):
        r, log = self.runner("success", [{}], extra={"CLAUDE_CODE_EFFORT_LEVEL": "max"})
        self.call(r)
        self.assertIsNone(read_log(log)[0]["env"]["CLAUDE_CODE_EFFORT_LEVEL"])

    def test_argv_reaches_the_executable(self):
        r, log = self.runner("success", [{}])
        self.call(r)
        self.assertEqual(read_log(log)[0]["argv"],
                         print_mode_argv([], "m", "low", SCHEMA))

    @unittest.skipIf(os.name == "nt", "extensionless stub is not found on Windows")
    def test_resolves_claude_on_path(self):
        self.assertTrue(os.access(str(STUB / "claude"), os.X_OK),
                        "the stub must be executable")
        r, log = self.runner("success", [{"x": 1}], lookup=True)
        assert r.command is not None
        self.assertEqual(Path(r.command[0]).resolve().parent, STUB.resolve())
        self.call(r)
        self.assertEqual(len(read_log(log)), 1)

    def test_success_returns_structured_output(self):
        r, _ = self.runner("success", [{"rules": ["a"]}, {"rules": ["b"]}])
        self.assertEqual(self.call(r), {"rules": ["a"]})
        self.assertEqual(self.call(r), {"rules": ["b"]})

    def test_malformed_raises(self):
        r, _ = self.runner("malformed")
        with self.assertRaises(MalformedOutput):
            self.call(r)

    def test_usage_limit_raises_with_retry_after(self):
        r, _ = self.runner("usage-limit")
        with self.assertRaises(UsageLimitError) as cm:
            self.call(r)
        retry_after = cm.exception.retry_after
        assert retry_after is not None
        self.assertGreater(retry_after, 0)
        self.assertLessEqual(retry_after, 3600 + 60)

    @unittest.skipIf(os.name == "nt", "pid liveness check is POSIX-only")
    def test_slow_run_times_out_and_is_killed(self):
        r, _log = self.runner("slow")
        started = []  # type: List[Any]
        real = runner.subprocess.Popen

        def spawn(*args: Any, **kwargs: Any) -> Any:
            started.append(real(*args, **kwargs))
            return started[-1]

        with mock.patch.object(runner.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(RunnerTimeout) as caught:
                self.call(r, timeout=0.3)
        # nothing was printed before the deadline: no answer was reached
        self.assertIsInstance(caught.exception, TransientError)
        [proc] = started
        self.assertIsNotNone(proc.poll())  # stopped whether or not it got to log anything

    @unittest.skipIf(os.name == "nt", "pid liveness check is POSIX-only")
    def test_output_over_the_limit_is_malformed_and_the_child_is_killed(self):
        for mode in ("flood-stdout", "flood-stderr"):
            with self.subTest(mode=mode):
                r, log = self.runner(mode, max_stdout=4096, max_stderr=4096)
                with self.assertRaises(MalformedOutput):
                    self.call(r, timeout=10)
                self.assertFalse(alive(read_log(log)[-1]["pid"]))

    def test_output_within_the_limit_is_read(self):
        r, _ = self.runner("success", [{"a": "b" * 1000}], max_stdout=4096)
        self.assertEqual(self.call(r), {"a": "b" * 1000})

    def test_missing_executable_is_a_runner_error(self):
        r = CliRunner({"PATH": os.path.join(tempfile.gettempdir(), "nowhere")}, self.cwd)
        self.assertIsNone(r.command)
        with self.assertRaises(RunnerError):
            self.call(r)


class TestClassifyAndParse(unittest.TestCase):
    def test_429_error_envelope_is_usage_limit(self):
        out = json.dumps({"type": "result", "is_error": True, "api_error_status": 429,
                          "result": "slow down"})
        self.assertIsInstance(classify_failure(1, out, ""), UsageLimitError)
        self.assertEqual(classify_failure(1, out, "").status, 429)

    def test_limit_wording_with_failure_exit_is_usage_limit(self):
        err = classify_failure(1, "", "Usage limit reached")
        self.assertIsInstance(err, UsageLimitError)
        self.assertIsNone(typed(err, UsageLimitError).retry_after)

    def test_model_answer_mentioning_a_limit_is_not_a_usage_limit(self):
        out = json.dumps({"type": "result", "is_error": True, "subtype": "error_x",
                          "result": "ordinary failure",
                          "structured_output": {"note": "hit a rate limit and usage limit"}})
        err = classify_failure(1, out, "")
        self.assertIs(type(err), RunnerError)

    def test_a_failed_run_carries_the_cli_codes_but_never_free_text(self):
        cases = [({"subtype": "error_max_turns", "api_error_status": 400}, 1,
                  ("error_max_turns", 1, 400)),
                 ({"subtype": "Prompt is too long, PLANTED", "result": "PLANTED"}, 1,
                  ("other", 1, None)),
                 ({"subtype": "private_identifier"}, 1, ("other", 1, None)),
                 ({"subtype": ["error_max_turns"]}, 1, ("other", 1, None)),
                 ({"subtype": "success"}, 1, ("success", 1, None)),
                 ({"result": "PLANTED"}, 2, (None, 2, None))]
        for envelope, returncode, codes in cases:
            with self.subTest(envelope=envelope):
                out = json.dumps(dict({"type": "result", "is_error": True}, **envelope))
                err = classify_failure(returncode, out, "PLANTED on stderr")
                self.assertIs(type(err), RunnerError)
                self.assertEqual((err.code, err.exit, err.status), codes)

    def test_limit_wording_with_success_exit_is_not(self):
        self.assertNotIsInstance(classify_failure(0, "usage limit", ""), UsageLimitError)

    def test_server_errors_are_transient(self):
        for status in (500, 502, 529):
            out = json.dumps({"type": "result", "is_error": True, "api_error_status": status,
                              "result": "something went wrong"})
            self.assertIsInstance(classify_failure(1, out, ""), TransientError, status)
            self.assertEqual(classify_failure(1, out, "").status, status)

    def test_connection_failures_are_transient(self):
        for text in ("connect ECONNREFUSED 127.0.0.1:443", "getaddrinfo ENOTFOUND host",
                     "Connection error.", "fetch failed", "Unable to connect to the API"):
            self.assertIsInstance(classify_failure(1, "", text), TransientError, text)

    def test_client_errors_and_a_limit_are_not_transient(self):
        out = json.dumps({"type": "result", "is_error": True, "api_error_status": 400,
                          "result": "invalid request"})
        self.assertIs(type(classify_failure(1, out, "")), RunnerError)
        limited = classify_failure(1, "", "Usage limit reached")
        self.assertIsInstance(limited, UsageLimitError)
        self.assertNotIsInstance(limited, TransientError)

    def test_other_failure_is_plain_runner_error(self):
        err = classify_failure(2, "", "boom")
        self.assertIs(type(err), RunnerError)

    def test_retry_after_is_seconds_from_now_and_clamped(self):
        now = 1700000000
        cases = ((now + 600, 600.0), (now - 5000, runner.MIN_RETRY_AFTER),
                 (now + 10 ** 8, runner.MAX_RETRY_AFTER), ((now + 90) * 1000, 90.0))
        with mock.patch("claudalyst.runner.time.time", return_value=float(now)):
            for epoch, expected in cases:
                err = typed(classify_failure(1, "", "usage limit reached|%d" % epoch),
                            UsageLimitError)
                self.assertEqual(err.retry_after, expected, epoch)

    def test_result_text_is_the_fallback_answer(self):
        out = json.dumps({"type": "result", "is_error": False, "result": '{"k": 2}'})
        self.assertEqual(parse_output(out), {"k": 2})

    def test_structured_output_wins_over_result(self):
        out = json.dumps({"type": "result", "result": '{"k": 2}',
                          "structured_output": {"k": 1}})
        self.assertEqual(parse_output(out), {"k": 1})

    def test_duplicate_key_in_the_answer_is_malformed(self):
        out = json.dumps({"type": "result", "result": '{"k": 1, "k": 2}'})
        with self.assertRaises(MalformedOutput):
            parse_output(out)

    def test_over_long_integer_in_the_answer_is_malformed(self):
        out = json.dumps({"type": "result", "result": '{"k": ' + "9" * 5000 + "}"})
        with self.assertRaises(MalformedOutput):
            parse_output(out)

    def test_long_envelope_numbers_do_not_break_a_good_answer(self):
        out = json.dumps({"type": "result", "total_cost_usd": 0.0012345678901234567,
                          "structured_output": {"k": 1}}).replace(
            "0.0012345678901234567", "0.00123456789012345678901")
        self.assertEqual(parse_output(out), {"k": 1})

    def test_long_envelope_numbers_do_not_hide_a_usage_limit(self):
        body = ('{"type": "result", "is_error": true, "api_error_status": 429, '
                '"total_cost_usd": 0.00123456789012345678901, "result": "limit"}')
        self.assertIsInstance(classify_failure(1, body, ""), UsageLimitError)

    def test_long_integer_in_structured_output_is_malformed(self):
        out = '{"type": "result", "structured_output": {"k": %s}}' % ("9" * 21)
        with self.assertRaises(MalformedOutput):
            parse_output(out)

    def test_own_keywords_never_reach_the_executable_or_the_request_file(self):
        from claudalyst.schemas import WRITE_SCHEMA, check, SchemaError
        argv = print_mode_argv(["claude"], "m", "e", WRITE_SCHEMA)
        self.assertNotIn("singleLine", argv[argv.index("--json-schema") + 1])
        with TempDir() as d:
            with self.assertRaises(PendingAnswer):
                FileRunner(Path(d)).run("p", model="m", effort="e", schema=WRITE_SCHEMA, timeout=1)
            meta = next((Path(d) / "in").glob("*.json")).read_text(encoding="utf-8")
            self.assertNotIn("singleLine", meta)
        answer = {"operations": [{"op": "share", "candidate": 0, "id": "s-" + "0" * 12}],
                  "skipped": [{"candidate": 1, "reason": "a\nb"}]}
        with self.assertRaises(SchemaError):
            check(answer, WRITE_SCHEMA)

    def test_no_answer_is_malformed(self):
        for out in ("", "[]", json.dumps({"result": "plain text"})):
            with self.assertRaises(MalformedOutput):
                parse_output(out)


class TestFileRunner(unittest.TestCase):
    def test_file_runner_round_trip(self):
        with TempDir() as d:
            folder = Path(d)
            r = FileRunner(folder)
            kw = dict(model="m", effort="low", schema=SCHEMA, timeout=1)  # type: Dict[str, Any]
            with self.assertRaises(PendingAnswer):
                r.run("the prompt", **kw)
            prompts = list((folder / "in").glob("*.md"))
            self.assertEqual(len(prompts), 1)
            self.assertEqual(prompts[0].read_text(encoding="utf-8"), "the prompt")
            key = prompts[0].stem
            self.assertEqual(len(key), 16)
            meta = json.loads((folder / "in" / (key + ".json")).read_text(encoding="utf-8"))
            self.assertEqual((meta["model"], meta["effort"], meta["schema"]),
                             ("m", "low", SCHEMA))
            out = folder / "out" / (key + ".json")
            out.write_text('{"ok": true}', encoding="utf-8")
            self.assertEqual(r.run("the prompt", **kw), {"ok": True})
            for bad in (b"{nope", b"\xff\xfe{"):  # not JSON, not UTF-8
                out.write_bytes(bad)
                with self.assertRaises(MalformedOutput):
                    r.run("the prompt", **kw)

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_folders_are_private_and_no_temporary_file_remains(self):
        with TempDir() as d:
            folder = Path(d) / "exchange"
            with self.assertRaises(PendingAnswer):
                FileRunner(folder).run("p", model="m", effort="e", schema={}, timeout=1)
            for sub in (folder, folder / "in", folder / "out"):
                self.assertEqual(sub.stat().st_mode & 0o777, 0o700)
            written = list((folder / "in").iterdir())
            self.assertEqual(sorted(p.suffix for p in written), [".json", ".md"])
            for path in written:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_key_depends_on_model_effort_and_prompt(self):
        with TempDir() as d:
            r = FileRunner(Path(d))
            for model, effort, prompt in (("a", "low", "p"), ("b", "low", "p"),
                                          ("a", "high", "p"), ("a", "low", "q")):
                with self.assertRaises(PendingAnswer):
                    r.run(prompt, model=model, effort=effort, schema={}, timeout=1)
            self.assertEqual(len(list((Path(d) / "in").glob("*.md"))), 4)

    def test_key_depends_on_the_schema(self):
        with TempDir() as d:
            r = FileRunner(Path(d))
            for schema in ({"type": "object"}, {"type": "object", "required": ["a"]}):
                with self.assertRaises(PendingAnswer):
                    r.run("p", model="m", effort="low", schema=schema, timeout=1)
            self.assertEqual(len(list((Path(d) / "in").glob("*.md"))), 2)


if __name__ == "__main__":
    unittest.main()
