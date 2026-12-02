# S3: print-mode model call

Owner-run. Confirms that the argument list in `claudalyst/runner.py` (`print_mode_argv`) is accepted by the installed `claude`, and records what a real failure looks like. Nothing in the test suite starts the real executable.

## Steps

1. Run `claude --help` and compare it with `print_mode_argv` flag by flag: `-p`, `--model`, `--effort`, `--max-turns`, `--tools`, `--disallowedTools`, `--output-format`, `--json-schema`, `--no-session-persistence`. Note any flag that is missing, renamed or takes a different value form.
2. From an empty scratch folder, run one call with exactly that argument list, a tiny schema (for example an object with one string property) and a short prompt on stdin. Make sure `CLAUDE_CODE_EFFORT_LEVEL` is unset in that shell.
3. Record the envelope's top-level keys, and whether `structured_output` is present.
4. Check that no session file was created for the call.
5. Control: run the same prompt style without `--tools` and `--disallowedTools`, asking for something that needs a harmless built-in tool (for example, reading a named scratch file) and, if an MCP server is configured, a harmless MCP tool. Confirm both are used. Then run the same prompts with the exact `print_mode_argv` and confirm neither tool is available. Without an MCP tool confirmed working in the control there is no positive control: record the MCP check as not tested, and keep it apart from the built-in tool result.
6. When a usage-limit failure next occurs, record the exact text, the exit code, and whether `is_error` and `api_error_status` are set. Note whether a reset time follows a `|`.

## Expected

- Every flag is accepted.
- `structured_output` is present and matches the schema.
- No session file is created for the call.
- No built-in tool use is possible.
- No MCP tool use is possible, recorded only when the control used a working MCP tool; otherwise "not tested".
- The usage-limit text matches `USAGE_LIMIT_PATTERNS`, or `classify_failure` is corrected.

## If something differs

Edit `print_mode_argv`, `USAGE_LIMIT_PATTERNS` and `classify_failure` in `claudalyst/runner.py`, and the fixture text in `tests/fixtures/bin/claude`, then re-run `python3 -m unittest tests.test_runner -v`.
