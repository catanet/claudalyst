# S3: print-mode model call

Owner-run. Confirms that the argument list in `claudalyst/runner.py` (`print_mode_argv`) is accepted by the installed `claude`, and records what a real failure looks like. Nothing in the test suite starts the real executable.

## Steps

1. Run `claude --help` and compare it with `print_mode_argv` flag by flag: `-p`, `--model`, `--effort`, `--max-turns`, `--tools`, `--disallowedTools`, `--output-format`, `--verbose`, `--json-schema`, `--no-session-persistence`. Note any flag that is missing, renamed or takes a different value form.
2. From an empty scratch folder, run one call with exactly that argument list, a tiny schema (for example an object with one string property) and a short prompt on stdin. Make sure `CLAUDE_CODE_EFFORT_LEVEL` is unset in that shell.
3. Record the `result` message's top-level keys, and whether `structured_output` is present. Record the `rate_limit_event` line: the keys of its `rate_limit_info`, whether `resetsAt` is in seconds, and which windows `unifiedWindows` holds.
4. Check that no session file was created for the call.
5. Control: run the same prompt style without `--tools` and `--disallowedTools`, asking for something that needs a harmless built-in tool (for example, reading a named scratch file) and, if an MCP server is configured, a harmless MCP tool. Confirm both are used. Then run the same prompts with the exact `print_mode_argv` and confirm neither tool is available. Without an MCP tool confirmed working in the control there is no positive control: record the MCP check as not tested, and keep it apart from the built-in tool result.
6. When a usage-limit failure next occurs, record the exact text, the exit code, whether `is_error` and `api_error_status` are set, and the `rate_limit_event` it printed. Note whether a reset time follows a `|`. When a call is next billed to extra usage, record its `rate_limit_event` and whether `isUsingOverage` is `true`.

## Expected

- Every flag is accepted.
- `structured_output` is present and matches the schema.
- A `rate_limit_event` line carries `status`, `resetsAt` in epoch seconds, `isUsingOverage`, `overageStatus` and `unifiedWindows`, each window with `utilization` and `resetsAt`. Seen on Claude Code 2.1.335 for a call within the plan.
- No session file is created for the call.
- No built-in tool use is possible.
- No MCP tool use is possible, recorded only when the control used a working MCP tool; otherwise "not tested".
- The usage-limit text matches `USAGE_LIMIT_PATTERNS`, or `classify_failure` is corrected.
- A call billed to extra usage reports `isUsingOverage: true`, or `rate_limits` and the `credits` pause are corrected before a release relies on them.

## If something differs

Edit `print_mode_argv`, `USAGE_LIMIT_PATTERNS`, `classify_failure` and `rate_limits` in `claudalyst/runner.py`, and the fixture text in `tests/fixtures/bin/claude`, then re-run `python3 -m unittest tests.test_runner -v`.
