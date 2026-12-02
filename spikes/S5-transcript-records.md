# S5: transcript record shapes

Owner-run on the installed Claude Code version. Confirms that the parser and `claudalyst/census.py` recognize every record shape a real session produces. Nothing in the test suite starts the real executable.

## Steps

1. In a scratch folder, start a new session and, in order:
   - type a prompt;
   - queue a second prompt while Claude is working;
   - while Claude is working again, queue three prompts in a row, and make one of them an accepted prompt suggestion (take the suggestion Claude Code offers in the prompt box) instead of a typed one;
   - answer a question Claude asks you (use a prompt that makes it ask);
   - reject a tool call and type a reason;
   - run a slash skill;
   - paste a block of text into a prompt;
   - cause a tool error (for example ask Claude to run a command that fails);
   - run `/compact`.
2. Find that session's transcript under the projects folder of your Claude configuration directory.
3. Run `python3 -m claudalyst.census <that transcript>`. It prints counts only.

## Expected

- `typed` is at least 1 (the steps produce several typed prompts). Each other class you produced exactly once is exactly 1: `answers`, `denials_with_reason`, `skill_loads_slash`, `pastes`, `tool_errors`, `compactions`, `compact_summaries`.
- The queued prompts: `suggestions` is exactly 1 (the accepted suggestion among the three), and none of the four queued prompts is counted twice. Note the order in which the transcript holds the three queued prompts' attachments and records (open it and look at the record types and order only, never the text), so the parser's pairing can be checked against it.
- Machine classes appear without your action: `tool_results_ok`, `meta` (skill bodies and reminders), and possibly `task_notifications`.
- `permission_denials` and `sdk_prompts` stay absent unless you triggered them.

## If something differs

A record that is counted under the wrong class, or not at all, is a new shape. Add a variant of it to `SessionBuilder` in `tests/fixtures/sessions.py` (with the same class key in `expected_classes`), see the test fail, then fix `claudalyst/transcript.py` and `claudalyst/census.py` and re-run `python3 -m unittest tests.test_census tests.test_transcript -v`.
