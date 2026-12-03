import json
import os
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
             "--tools", "", "--disallowedTools", "mcp__*",
             "--output-format", "stream-json", "--verbose",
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
            # What an earlier call reported is cleared, so a guard never observes it again.
            r.limits = runner.RateLimits(None, None, None, None, (None,), (), False, (), None, ())
            r.answered = True
            with self.assertRaises(ValueError):
                self.call(r, prompt)
            self.assertEqual((r.limits, r.answered), (None, False))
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

    def test_a_stream_that_stalls_before_its_answer_is_transient_and_keeps_its_billing(self):
        billed = {"status": "rejected", "resetsAt": int(time.time()) + 86400, "isUsingOverage": True}
        r, _log = self.runner("stall", extra={"CLAUDALYST_STUB_LIMITS": json.dumps(billed)})
        with self.assertRaises(TransientError):
            self.call(r, timeout=1.0)
        assert r.limits is not None
        self.assertTrue(r.limits.overage)

    def test_a_refusal_before_a_timeout_or_an_overflow_waits_for_the_limit(self):
        refusal = json.dumps({"status": "rejected", "resetsAt": int(time.time()) + 7200,
                              "isUsingOverage": False})
        # The last case's limit falls inside the event itself.
        for mode, timeout, cap in (("stall", 1.0, 4096), ("flood-stdout", 10.0, 4096),
                                   ("flood-stderr", 10.0, 4096), ("flood-stdout", 10.0, 40)):
            with self.subTest(mode=mode, cap=cap):
                r, _log = self.runner(mode, extra={"CLAUDALYST_STUB_LIMITS": refusal}, max_stdout=cap,
                                      max_stderr=4096)
                with self.assertRaises(UsageLimitError):
                    self.call(r, timeout=timeout)

    def test_a_limit_the_cli_reports_before_a_timeout_waits_for_it(self):
        reset = int(time.time()) + 3600
        result = {"type": "result", "is_error": True, "api_error_status": 429,
                  "result": "usage limit reached|%d" % reset}
        r, _log = self.runner("stall", extra={"CLAUDALYST_STUB_RESULT": json.dumps(result)})
        with self.assertRaises(UsageLimitError) as caught:
            self.call(r, timeout=0.5)
        assert caught.exception.retry_after is not None
        self.assertAlmostEqual(caught.exception.retry_after, 3600, delta=30)

    def test_a_refusal_event_without_a_result_is_a_usage_limit(self):
        r, _log = self.runner("refused-event")
        with self.assertRaises(UsageLimitError) as caught:
            self.call(r)
        assert caught.exception.retry_after is not None
        self.assertAlmostEqual(caught.exception.retry_after, 7200, delta=30)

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

    def test_answered_means_a_clean_exit_and_a_last_result_that_is_no_error(self):
        for mode, answers, answered in (("success", [[1]], True), ("usage-limit", None, False)):
            with self.subTest(mode=mode):
                r, _log = self.runner(mode, answers)
                with self.assertRaises(RunnerError):  # a list is no answer; a limit is no answer
                    self.call(r)
                self.assertIs(r.answered, answered)

    def test_an_unclear_error_flag_is_neither_an_answer_nor_a_success(self):
        for flag in ("1", "null"):
            with self.subTest(flag=flag):
                line = '{"type":"result","is_error":%s,"structured_output":{"a":1}}' % flag
                r = CliRunner(self.te.env, self.cwd, command=[sys.executable, "-c", "print(%r)" % line])
                with self.assertRaises(RunnerError):
                    self.call(r)
                self.assertIs(r.answered, False)

    def test_a_result_with_no_error_flag_is_never_answered(self):
        for line, error in (('{"type":"result"}', MalformedOutput),
                            ('{"type":"result","api_error_status":429,'
                             '"structured_output":{"a":1}}', UsageLimitError),
                            ('{"type":"result","structured_output":{"a":1}}', None)):
            with self.subTest(line=line):
                r = CliRunner(self.te.env, self.cwd,
                              command=[sys.executable, "-c", "print(%r)" % line])
                if error is None:
                    self.assertEqual(self.call(r), {"a": 1})  # its answer is still taken
                else:
                    with self.assertRaises(error):
                        self.call(r)
                self.assertIs(r.answered, False)

    def test_an_output_overflow_after_a_result_with_no_error_flag_is_never_answered(self):
        # The child exits 0 with a usable answer and no `is_error` flag; the stop lets it end
        # on its own, so the exit code is the clean one the rule is about.
        code = ("import sys; print('{\"type\":\"result\",\"structured_output\":{\"a\":1}}'); "
                "sys.stdout.flush(); sys.stderr.write('x' * 4096)")
        codes = []  # type: List[Optional[int]]

        def stop(proc: Any, threads: List[Any]) -> None:
            proc.wait(timeout=10)
            for thread in threads:  # the result is read in full before the pipes close
                thread.join(10)
            codes.append(proc.returncode)
            runner._close_pipes(proc)

        r = CliRunner(self.te.env, self.cwd, command=[sys.executable, "-c", code],
                      max_stderr=64)
        seen = []  # type: List[Any]
        envelope = runner._envelope

        def read(stdout: str) -> Any:  # the result line is read, not lost to the overflow
            seen.append(envelope(stdout))
            return seen[-1]

        with mock.patch.object(runner, "_stop", stop), \
                mock.patch.object(runner, "_envelope", read), \
                self.assertRaises(MalformedOutput):
            self.call(r)
        self.assertEqual(codes, [0])
        self.assertEqual(seen[:1], [{"type": "result", "structured_output": {"a": 1}}])
        self.assertIs(r.answered, False)

    def test_a_clean_exit_with_no_plain_answer_waits_for_a_limit_it_shows(self):
        allowed = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "isUsingOverage": False}})
        bare = json.dumps({"type": "result", "api_error_status": 429})  # no flag, no answer
        init = json.dumps({"type": "system", "subtype": "init"})
        for out, err in ((allowed + "\n" + bare + "\n", ""),
                         (init + "\n", "You've hit your usage limit\n")):
            with self.subTest(out=out):
                code = "import sys; sys.stdout.write(%r); sys.stderr.write(%r)" % (out, err)
                r = CliRunner(self.te.env, self.cwd, command=[sys.executable, "-c", code])
                with self.assertRaises(UsageLimitError):
                    self.call(r)
                self.assertFalse(r.limits is not None and r.limits.succeeded)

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
        cases = ((now + 600, 600.0), (now - 5000, None),  # one already past is stale
                 (now + 10 ** 8, runner.MAX_RETRY_AFTER), ((now + 90) * 1000, 90.0))
        with mock.patch("claudalyst.runner.time.time", return_value=float(now)):
            for epoch, expected in cases:
                err = typed(classify_failure(1, "", "usage limit reached|%d" % epoch),
                            UsageLimitError)
                self.assertEqual(err.retry_after, expected, epoch)

    def test_a_worded_reset_is_read_in_its_zone(self):
        from datetime import datetime, timedelta, timezone
        start = datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc)  # a Wednesday, at noon
        now = start.timestamp()
        cases = (("You've hit your weekly limit · resets 11am (UTC)", start.replace(hour=11) + timedelta(days=1)),
                 ("You've hit your session limit · resets 3:30pm (UTC)", start.replace(hour=15, minute=30)),
                 ("resets Mon 9am (UTC)", start.replace(hour=9) + timedelta(days=5)),
                 ("resets tomorrow at 9am (UTC)", start.replace(hour=9) + timedelta(days=1)),
                 ("resets Mar 6, 3pm (UTC)", start.replace(day=6, hour=15)))
        for text, reset in cases:
            with self.subTest(text=text):
                seconds = runner._retry_after(text, now)
                assert seconds is not None
                self.assertEqual(seconds, reset.timestamp() - now + runner.RESET_MARGIN_S)

    def test_a_reset_minute_counts_until_it_ends_and_an_unreadable_zone_gives_none(self):
        from datetime import datetime, timezone
        monday = datetime(2026, 3, 9, 9, 0, 20, tzinfo=timezone.utc).timestamp()
        seconds = runner._retry_after("resets Mon 9am (UTC)", monday)
        self.assertEqual(seconds, runner.RESET_MARGIN_S - 20)  # until 09:01, not a minute on
        self.assertIsNone(runner._retry_after("resets 11am (UTC+05:30)", monday))

    def test_clock_changes_are_read_at_the_right_moment(self):
        from datetime import datetime, timezone
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo("America/New_York")
        except Exception:
            self.skipTest("no time zone database")
        # 01:45 EDT on the night the clocks go back: the second 01:30 (EST) is 45 minutes away.
        first_pass = datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc).timestamp()
        seconds = runner._retry_after("resets 1:30am (America/New_York)", first_pass)
        self.assertEqual(seconds, 45 * 60 + runner.RESET_MARGIN_S)
        # With both 1:30s still to come, the later one, so the wait never ends early.
        before = datetime(2026, 11, 1, 4, 45, tzinfo=timezone.utc).timestamp()  # 00:45 EDT
        self.assertEqual(runner._retry_after("resets 1:30am (America/New_York)", before),
                         105 * 60 + runner.RESET_MARGIN_S)
        # A time the clock skips that night is the next day's.
        spring = datetime(2026, 3, 8, 6, 0, tzinfo=timezone.utc).timestamp()  # 01:00 EST
        self.assertEqual(runner._retry_after("resets 2:30am (America/New_York)", spring),
                         (24 * 60 + 30) * 60 + runner.RESET_MARGIN_S)
        # A weekly reset at the same local time across that change is a week and an hour away.
        saturday = datetime(2026, 10, 31, 16, 5, tzinfo=timezone.utc).timestamp()  # 12:05 EDT
        seconds = runner._retry_after("resets Sat 12pm (America/New_York)", saturday)
        assert seconds is not None
        self.assertGreater(seconds, 7 * 86400)

    def test_a_named_zone_moves_the_reset(self):
        from datetime import datetime, timezone
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo("Asia/Tokyo")
        except Exception:
            self.skipTest("no time zone database")
        now = datetime(2026, 3, 4, 0, 0, tzinfo=timezone.utc).timestamp()
        utc = runner._retry_after("resets 11am (UTC)", now)
        tokyo = runner._retry_after("resets 11am (Asia/Tokyo)", now)  # 02:00 UTC, nine hours sooner
        assert utc is not None and tokyo is not None
        self.assertEqual(utc - tokyo, 9 * 3600)

    def test_words_that_name_no_reset_fall_back_to_the_schedule(self):
        from datetime import datetime, timezone
        now = datetime(2026, 3, 4, 12, 0, tzinfo=timezone.utc).timestamp()
        for text in ("resets 5 times", "resets 13pm (UTC)", "resets 11am (Mars/Olympus)",
                     "resets Mar 1, 3pm (UTC)", "resets Feb 30, 3pm (UTC)", "limit reached"):
            with self.subTest(text=text):
                self.assertIsNone(runner._retry_after(text, now))

    def test_hit_your_limit_is_a_usage_limit_with_its_reset(self):
        for out, err in (("", "You've hit your session limit · resets 2am (UTC)"),
                         (json.dumps({"type": "result", "is_error": True, "api_error_status": 429,
                                      "result": "You've hit your weekly limit · resets 11am (UTC)"}), "")):
            with self.subTest(out=out, err=err):
                limited = typed(classify_failure(1, out, err), UsageLimitError)
                assert limited.retry_after is not None
                self.assertLessEqual(limited.retry_after, 86400 + runner.RESET_MARGIN_S)

    # A rate_limit_event as Claude Code 2.1 prints it, its identifiers left out.
    EVENT = {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "resetsAt": 1796698800, "rateLimitType": "seven_day",
        "overageStatus": "allowed", "overageResetsAt": 1798761600, "isUsingOverage": False,
        "unifiedWindows": {"seven_day": {"utilization": 0.23, "resetsAt": 1796698800,
                                         "status": "allowed"}}}}

    def stream(self, *messages: Any) -> str:
        return "\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages)

    def test_the_stream_gives_the_answer_and_the_plan_usage(self):
        out = self.stream({"type": "system", "subtype": "init"}, "debug: not json {", self.EVENT,
                          {"type": "result", "is_error": False, "structured_output": {"k": 1}})
        self.assertEqual(parse_output(out), {"k": 1})
        self.assertEqual(runner.rate_limits(out), runner.RateLimits(
            "allowed", "seven_day", 1796698800.0, "allowed", (), (), True,
            (runner.Window("seven_day", 0.23, 1796698800.0),), None, ()))

    def test_rate_limit_fields_that_do_not_fit_are_dropped_and_unclear_billing_counts(self):
        info = {"status": "maybe", "resetsAt": "soon", "rateLimitType": "Five Hour!",
                "isUsingOverage": "yes", "unifiedWindows": {
                    "five_hour": {"utilization": -1, "resetsAt": 1796698800000},
                    "bad name": {"utilization": 0.5}}}
        limits = runner.rate_limits(self.stream({"type": "rate_limit_event", "rate_limit_info": info}))
        # A billing flag that is not a plain no counts as billed; an event that names no window
        # of its own leaves the reset unknown.
        self.assertEqual(limits, runner.RateLimits(
            None, None, None, None, (None,), (), False,
            (runner.Window("five_hour", None, 1796698800.0),), None, ()))
        # An event that gives neither a known status nor `isUsingOverage` says nothing usable.
        for unclear in ({"isUsingOverage": None}, "unreadable", {"status": None, "usingOverage": True},
                        {"rateLimitType": "five_hour", "resetsAt": 1796698800, "utilization": 0.5}):
            with self.subTest(unclear=unclear):
                found = runner.rate_limits(self.stream({"type": "rate_limit_event", "rate_limit_info": unclear}))
                assert found is not None
                self.assertEqual(found.billed, (None,))
        self.assertIsNone(runner.rate_limits(self.stream({"type": "result"})))

    def test_a_rejected_call_waits_for_the_reset_its_event_reports(self):
        reset = time.time() + 3 * 86400
        rejected = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": reset, "rateLimitType": "seven_day",
            "isUsingOverage": False}}
        result = {"type": "result", "is_error": True, "result": "Request failed"}
        limited = typed(classify_failure(1, self.stream(rejected, result), ""), UsageLimitError)
        assert limited.retry_after is not None
        self.assertAlmostEqual(limited.retry_after, 3 * 86400, delta=5)
        rejected["rate_limit_info"]["isUsingOverage"] = True  # billed to credits, not refused
        self.assertNotIsInstance(classify_failure(1, self.stream(rejected, result), ""),
                                 UsageLimitError)

    def test_billing_keeps_the_reset_of_the_event_that_reported_it(self):
        week, hours = time.time() + 3 * 86400, time.time() + 3600
        billed = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": week, "rateLimitType": "seven_day", "isUsingOverage": True}}
        allowed = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": hours, "rateLimitType": "five_hour", "isUsingOverage": False}}
        limits = runner.rate_limits(self.stream(billed, allowed))
        assert limits is not None
        self.assertEqual(limits.billed, (week,))
        # Without a reset of its own, an event takes the window it names, never another one's.
        named = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "isUsingOverage": True,
            "unifiedWindows": {"seven_day": {"resetsAt": week}, "five_hour": {"resetsAt": hours}}}}
        limits = runner.rate_limits(self.stream(named))
        assert limits is not None
        self.assertEqual((limits.billed, limits.refusals), ((hours,), (hours,)))

    def test_an_event_strict_parsing_refuses_or_cannot_read_counts_as_billed(self):
        huge = "9" * 41
        cases = ('{"type":"rate_limit_event","rate_limit_info":{"isUsingOverage":true,"n":%s}}' % huge,
                 '{"uuid":"u","type":"rate_limit_event","rate_limit_info":{"isUsingOverage":false,"n":%s}}' % huge,
                 json.dumps({"type": "rate_limit_event", "rate_limit_info": {"data": {"isUsingOverage": True}}}),
                 '{"type":"rate_limit_event","rate_limit_info":{"isUsingOv')  # cut off at the limit
        for line in cases:
            with self.subTest(line=line[:40]):
                limits = runner.rate_limits(self.stream(line, {"type": "result", "is_error": False}))
                assert limits is not None
                self.assertEqual(limits.billed, (None,))
        # A message over the per-message limit is refused before any of it is built.
        long = json.dumps({"type": "rate_limit_event",
                           "rate_limit_info": {"isUsingOverage": False, "pad": [{}] * 1000}})
        with mock.patch.object(runner, "ENVELOPE_MAX_CHARS", 100):
            limits = runner.rate_limits(long)
        assert limits is not None
        self.assertEqual(limits.billed, (None,))

    def test_an_escaped_type_on_an_event_strict_parsing_refuses_still_counts_as_billed(self):
        escaped = "".join("\\u%04x" % ord(c) for c in "rate_limit_event")
        line = '{"type":"%s","rate_limit_info":{"isUsingOverage":false,"n":%s}}' % (escaped, "9" * 41)
        limits = runner.rate_limits(self.stream(line, {"type": "result", "is_error": False}))
        assert limits is not None
        self.assertEqual(limits.billed, (None,))

    def test_many_diagnostic_lines_leave_a_later_billing_event_and_answer_read(self):
        reset = time.time() + 3600
        paid = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": reset, "isUsingOverage": True}}
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        out = self.stream(*(['{"n":1}', '{"type":"system"}'] * 10000 + [paid, answer]))
        limits = runner.rate_limits(out)
        assert limits is not None
        self.assertEqual((limits.billed, limits.answered), ((reset,), True))
        self.assertEqual(parse_output(out), {"a": 1})

    def test_the_last_result_alone_decides_the_answer_and_whether_it_came(self):
        refusal = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "isUsingOverage": False}}
        answer = {"type": "result", "subtype": "completed", "is_error": False, "structured_output": {"a": 1}}
        error = {"type": "result", "is_error": True, "result": "failed"}
        for messages, answered in (((refusal, answer), True), ((refusal, answer, error), False)):
            limits = runner.rate_limits(self.stream(*messages))
            assert limits is not None
            self.assertEqual(limits.answered, answered)
        # A last result strict parsing refuses, or cut off, leaves no answer: an earlier one
        # never stands in.
        cases = ['{%s,"is_error":false,"structured_output":{"a":%s}}' % (first, "9" * 41)
                 for first in ('"type":"result"', '"session_id":"s","meta":{"type":"x"},"type":"result"')]
        cases.append('{"type":"result","is_error":false,"structured_output":{"a":')
        for bad in cases:
            with self.subTest(bad=bad[:40]), self.assertRaises(MalformedOutput):
                parse_output(self.stream(answer, bad))

    def test_a_nested_mention_never_names_a_message(self):
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        system = '{"subtype":"x","data":{"type":"rate_limit_event"},"type":"system","n":%s}' % ("9" * 41)
        out = self.stream(system, answer)
        self.assertIsNone(runner.rate_limits(out))
        self.assertEqual(parse_output(out), {"a": 1})

    def test_a_result_nested_past_the_recursion_limit_is_still_the_last_result(self):
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        depth = 100000  # past the interpreter's limit, and the C decoder's on newer versions
        meta = '[{"type":"rate_limit_event"},' + "[" * depth + "]" * depth + "]"
        last = '{"meta":%s,"type":"result","is_error":false,"structured_output":{"a":2}}' % meta
        out = self.stream(answer, last)
        self.assertIsNone(runner.rate_limits(out))
        with self.assertRaises(MalformedOutput):
            parse_output(out)

    def test_a_diagnostic_line_holding_an_array_leaves_the_stream_records_read(self):
        reset = time.time() + 3600
        paid = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": reset, "isUsingOverage": True}}
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        out = self.stream('["startup","ok"]', paid, answer)
        limits = runner.rate_limits(out)
        assert limits is not None
        self.assertEqual((limits.billed, limits.answered), ((reset,), True))
        self.assertEqual(parse_output(out), {"a": 1})

    def test_a_stray_line_that_opens_an_object_hides_none_of_the_lines_after_it(self):
        billed = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": True}})
        answer = json.dumps({"type": "result", "is_error": False, "structured_output": {"a": 2}})
        stdout = "{ starting\n%s\n%s" % (billed, answer)
        self.assertEqual(parse_output(stdout), {"a": 2})
        limits = runner.rate_limits(stdout)
        assert limits is not None
        self.assertEqual(limits.billed, (None,))

    def test_a_billed_event_without_its_own_reset_never_takes_an_earlier_one(self):
        elapsed = time.time() - 5
        earlier = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": elapsed}}}}
        billed = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.9, "isUsingOverage": True}}
        limits = runner.rate_limits(self.stream(earlier, billed))
        assert limits is not None
        self.assertEqual(limits.billed, (None,))
        self.assertEqual(limits.windows, (runner.Window("five_hour", 0.9, elapsed),))

    def test_the_summary_pairs_a_status_with_its_own_window_and_reset(self):
        week, hours = time.time() + 3 * 86400, time.time() + 3600
        weekly = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "seven_day", "resetsAt": week}}
        five = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed_warning", "rateLimitType": "five_hour",
            "unifiedWindows": {"five_hour": {"resetsAt": hours}}}}
        limits = runner.rate_limits(self.stream(weekly, five))
        assert limits is not None
        self.assertEqual(limits[:3], ("allowed_warning", "five_hour", hours))

    def test_an_unpaid_refusal_counts_on_a_failed_call_after_a_paid_turn(self):
        week = time.time() + 3 * 86400
        paid = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "isUsingOverage": True}}
        refusal = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "seven_day", "resetsAt": week,
            "isUsingOverage": False, "overageStatus": "rejected"}}
        error = {"type": "result", "is_error": True, "result": "Request failed"}
        limited = typed(classify_failure(1, self.stream(paid, refusal, error), ""), UsageLimitError)
        assert limited.retry_after is not None
        self.assertAlmostEqual(limited.retry_after, 3 * 86400, delta=5)
        self.assertEqual(limited.overage_status, "rejected")
        # An answered call that an event billed was not refused.
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        self.assertNotIsInstance(classify_failure(0, self.stream(paid, refusal, answer), ""),
                                 UsageLimitError)

    def test_an_unpaid_refusal_counts_on_every_call_that_did_not_plainly_succeed(self):
        paid = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "isUsingOverage": True}}
        refusal = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "seven_day", "resetsAt": time.time() + 86400,
            "isUsingOverage": False}}
        for flag, code in ((None, 1), (None, 0), (1, 0), (False, 1)):
            with self.subTest(flag=flag, code=code):
                last = {"type": "result", "is_error": flag, "structured_output": {"a": 1}}
                out = self.stream(paid, refusal, last)
                self.assertIsInstance(classify_failure(code, out, ""), UsageLimitError)
                limits = runner.rate_limits(out, code)
                assert limits is not None
                self.assertFalse(limits.succeeded)
                self.assertTrue(limits.billed)  # possibly answered: billing still counts

    def test_result_text_is_the_cli_s_own_words_only_when_its_flag_is_true(self):
        last = {"type": "result", "is_error": 1, "result": "You've hit your weekly limit"}
        self.assertNotIsInstance(classify_failure(1, self.stream(last), ""), UsageLimitError)

    def test_an_explicit_429_on_a_failed_call_is_a_usage_limit_whatever_its_flag(self):
        for flag in (None, 1, "yes"):
            with self.subTest(flag=flag):
                last = {"type": "result", "is_error": flag, "api_error_status": 429,
                        "result": "Request failed"}
                self.assertIsInstance(classify_failure(1, self.stream(last), ""), UsageLimitError)
        for status in (True, 429.5, "429"):
            with self.subTest(status=status):
                last = {"type": "result", "is_error": True, "api_error_status": status,
                        "result": "Request failed"}
                self.assertNotIsInstance(classify_failure(1, self.stream(last), ""),
                                         UsageLimitError)

    def test_an_unreadable_last_record_naming_a_result_and_an_event_counts_as_both(self):
        answer = {"type": "result", "is_error": False, "structured_output": {"a": 1}}
        both = ('{"type":"result","is_error":false,"type":"rate_limit_event",'
                '"rate_limit_info":{"isUsingOverage":false}}')  # a repeated key: refused
        out = self.stream(answer, both)
        with self.assertRaises(MalformedOutput):
            parse_output(out)
        limits = runner.rate_limits(out, 0)
        assert limits is not None
        self.assertEqual((limits.billed, limits.answered, limits.succeeded),
                         ((None,), False, False))

    def test_a_window_s_utilization_never_carries_into_its_next_window(self):
        first, second = time.time() + 600, time.time() + 600 + 5 * 3600
        old = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": 0.98, "resetsAt": first}}}}
        new = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"resetsAt": second}}}}
        limits = runner.rate_limits(self.stream(old, new))
        assert limits is not None
        self.assertEqual(limits.windows, (runner.Window("five_hour", None, second),))
        new["rate_limit_info"]["unifiedWindows"]["five_hour"]["resetsAt"] = first
        same = runner.rate_limits(self.stream(old, new))
        assert same is not None
        self.assertEqual(same.windows, (runner.Window("five_hour", 0.98, first),))

    def test_a_result_with_no_error_flag_never_proves_the_plan_took_the_call(self):
        allowed = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "isUsingOverage": False}}
        out = self.stream(allowed, {"type": "result", "api_error_status": 429})
        limits = runner.rate_limits(out, 0)
        assert limits is not None
        self.assertFalse(limits.succeeded)
        self.assertIsInstance(classify_failure(0, out, ""), UsageLimitError)

    def test_a_window_and_the_summary_agree_on_a_reset_reported_alone(self):
        first, second = time.time() + 600, time.time() + 600 + 5 * 3600
        old = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False, "rateLimitType": "five_hour",
            "utilization": 0.98, "resetsAt": first}}
        new = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False, "rateLimitType": "five_hour",
            "resetsAt": second}}
        limits = runner.rate_limits(self.stream(old, new))
        assert limits is not None
        self.assertEqual((limits.resets_at, limits.windows),
                         (second, (runner.Window("five_hour", None, second),)))

    def test_a_utilization_carries_only_to_a_report_naming_its_reset(self):
        first = time.time() + 600
        old = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": 0.98, "resetsAt": first}}}}
        # A report with neither its share nor its reset may be of the next window: it takes
        # neither from the earlier one.
        for own, kept, reset in ((None, None, None), ("five_hour", 0.98, first)):
            with self.subTest(own=own):
                info = {"status": "allowed", "isUsingOverage": False,
                        "unifiedWindows": {"five_hour": {}}}  # type: Dict[str, Any]
                if own:  # the event's own reset is the window's
                    info.update(rateLimitType=own, resetsAt=first)
                limits = runner.rate_limits(self.stream(
                    old, {"type": "rate_limit_event", "rate_limit_info": info}))
                assert limits is not None
                self.assertEqual(limits.windows, (runner.Window("five_hour", kept, reset),))

    def test_an_empty_reset_of_the_event_s_own_window_never_erases_its_nested_share(self):
        event = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False, "rateLimitType": "five_hour",
            "resetsAt": None, "unifiedWindows": {"five_hour": {"utilization": 0.23}}}}
        limits = runner.rate_limits(self.stream(event))
        assert limits is not None
        self.assertEqual(limits.windows, (runner.Window("five_hour", 0.23, None),))

    def test_a_limit_no_event_refused_never_allows_a_probe(self):
        allowed = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "isUsingOverage": False, "overageStatus": "rejected"}}
        error = {"type": "result", "is_error": True, "api_error_status": 429, "result": "slow down"}
        limited = typed(classify_failure(1, self.stream(allowed, error), ""), UsageLimitError)
        self.assertIsNone(limited.overage_status)

    def test_the_latest_epoch_still_to_come_wins(self):
        now = 1700000000
        for text, expected in (("failed|%d\nlimit reached|%d" % (now - 86400, now + 600), 600.0),
                               ("limit|%d\nlimit|%d" % (now + 900, now + 600), 900.0)):
            with self.subTest(text=text):
                self.assertEqual(runner._retry_after(text, float(now)), expected)

    def test_a_probe_needs_every_refusal_to_rule_out_extra_usage(self):
        def refusal(kind: str, word: str) -> dict:
            return {"type": "rate_limit_event", "rate_limit_info": {
                "status": "rejected", "rateLimitType": kind, "resetsAt": time.time() + 3600,
                "isUsingOverage": False, "overageStatus": word}}
        for words, said in ((("allowed", "rejected"), "allowed"), (("rejected", "allowed"), "allowed"),
                            (("rejected", "rejected"), "rejected")):
            with self.subTest(words=words):
                out = self.stream(refusal("seven_day", words[0]), refusal("five_hour", words[1]))
                self.assertEqual(typed(classify_failure(0, out, ""), UsageLimitError).overage_status, said)
        # A billed refusal that allows extra usage counts too, though only the unpaid one refused.
        paid = refusal("five_hour", "allowed")
        paid["rate_limit_info"]["isUsingOverage"] = True
        error = {"type": "result", "is_error": True, "result": "Request failed"}
        out = self.stream(paid, refusal("seven_day", "rejected"), error)
        self.assertEqual(typed(classify_failure(1, out, ""), UsageLimitError).overage_status, "allowed")

    def test_a_refusal_waits_for_a_reset_still_to_come(self):
        def refusal(reset: Optional[float]) -> dict:
            info = {"status": "rejected", "isUsingOverage": False}  # type: Dict[str, Any]
            if reset is not None:
                info["resetsAt"] = reset
            return {"type": "rate_limit_event", "rate_limit_info": info}
        now = time.time()
        # Yesterday's reset on a call refused now is stale: the backoff decides.
        self.assertIsNone(typed(classify_failure(0, self.stream(refusal(now - 86400)), ""),
                                UsageLimitError).retry_after)
        # One refusal without a reset: the CLI's own reset time counts beside the known one.
        out = self.stream(refusal(now + 600), refusal(None))
        err = typed(classify_failure(1, out, "limit reached|%d" % int(now + 86400)), UsageLimitError)
        assert err.retry_after is not None
        self.assertGreater(err.retry_after, 86000)

    def test_a_window_keeps_a_field_another_report_of_it_gives(self):
        reset = time.time() + 3600
        event = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "rateLimitType": "five_hour", "utilization": 0.3,
            "unifiedWindows": {"five_hour": {"utilization": 0.2, "resetsAt": reset}}}}
        limits = runner.rate_limits(self.stream(event))
        assert limits is not None
        self.assertEqual(limits.windows, (runner.Window("five_hour", 0.3, reset),))

    def test_a_refusal_counts_even_when_a_later_event_allows_the_call(self):
        reset = time.time() + 3600
        refusal = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": reset, "isUsingOverage": False}}
        allowed = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
        limits = runner.rate_limits(self.stream(refusal, allowed, {"type": "result", "is_error": False}))
        assert limits is not None
        self.assertEqual((limits.status, limits.refusals, limits.answered), ("allowed", (reset,), True))

    def test_limit_wording_counts_only_in_the_cli_s_own_error(self):
        words = "You've hit your 5-hour limit"
        answer = {"type": "result", "is_error": False, "result": words}
        failure = {"type": "result", "is_error": True, "result": words}
        self.assertNotIsInstance(classify_failure(1, self.stream(answer), ""), UsageLimitError)
        self.assertIsInstance(classify_failure(0, self.stream(failure), ""), UsageLimitError)

    def test_an_explicit_refusal_is_a_usage_limit_in_any_form(self):
        refusal = {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": time.time() + 7200, "isUsingOverage": False}}
        error_result = {"type": "result", "is_error": True, "result": "Request failed"}
        for code, out, err in ((0, self.stream(refusal, error_result), ""), (0, json.dumps(refusal), ""),
                               (1, "", "You've hit your 5-hour limit")):
            with self.subTest(code=code, err=err):
                self.assertIsInstance(classify_failure(code, out, err), UsageLimitError)

    def test_a_line_separator_inside_a_string_keeps_the_message_whole(self):
        result = {"type": "result", "is_error": False, "result": "a\u2028b\u2029c\x85d",
                  "structured_output": {"k": 1}}
        out = self.stream(self.EVENT, json.dumps(result, ensure_ascii=False))
        self.assertEqual(parse_output(out), {"k": 1})

    def test_an_untyped_object_or_an_array_is_never_the_answer(self):
        lone = json.dumps({"structured_output": {"k": 1}})
        listed = json.dumps([{"type": "result", "structured_output": {"k": 1}}])
        for out in (lone, listed, " " + json.dumps({"type": "result", "structured_output": {"k": 1}})):
            with self.subTest(out=out):
                with self.assertRaises(MalformedOutput):
                    parse_output(out)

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


class TestDrain(unittest.TestCase):
    PIPE = mock.Mock(**{"fileno.return_value": 0})

    def drain(self, read: Any, limit: int) -> Tuple[bytes, bool]:
        sink = []  # type: List[bytes]
        done = queue.Queue()  # type: queue.Queue[bool]
        with mock.patch.object(runner.os, "read", side_effect=read):
            runner._drain(self.PIPE, limit, sink, done)
        return b"".join(sink), done.get_nowait()

    def test_a_line_that_crosses_the_limit_is_read_to_its_end(self):
        reset = time.time() + 3600
        event = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "allowed", "resetsAt": reset, "isUsingOverage": True}}).encode()
        head = b'{"type":"system"}\n{'
        reads = [head, event[1:] + b"\nxx", b"never read"]
        out, within = self.drain(lambda fd, n: reads.pop(0), len(head) - 1)
        self.assertFalse(within)
        self.assertEqual(reads, [b"never read"])
        limits = runner.rate_limits(out.decode())
        assert limits is not None
        self.assertEqual(limits.billed, (reset,))

    def test_reading_past_the_limit_stops_at_a_line_feed_or_a_chunk_past_it(self):
        out, within = self.drain(lambda fd, n: b"x" * n, 10)
        self.assertFalse(within)
        self.assertEqual(len(out), 10 + runner._CHUNK)
        reads = [b"a\nbcd\nef", b"never read"]  # a line feed within the limit ends no line under way
        out, within = self.drain(lambda fd, n: reads.pop(0), 3)
        self.assertEqual((out, within, reads), (b"a\nbcd\n", False, [b"never read"]))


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
