---
id: behavior-tests
name: Behavior and invariant tests
paths:
  - 'claudalyst/**'
  - 'hooks/**'
  - 'tests/**'
---

Tests should check invariants and the code's behavior, never hard-coded values with nothing
behind them. That way a failing test means something is truly wrong, not that something drifted
as it always would, such as a test that pins yesterday's date. CODING_GUIDELINES.md section 8
gives the project's rules:

- Tests are lean and fast.
- Each test is sealed: a temporary home and store, with the stub `claude` first on `PATH`.
- Test data is synthetic.
- A test pins return codes, state transitions and security properties, never wording or
  incidental counts.

For a fix or a changed behavior, search the existing suites before judging coverage. Flag
missing coverage only when a meaningful reachable behavior, invariant or security path has none.
The test should fail if that behavior regresses.

Do not demand:

- tests of test helpers;
- tests for scenarios the schema, the types or the parsing already rule out;
- timing assertions.

Concrete expected values derived from the behavior, and boundary inputs, are valid. Do not mistake
them for meaningless implementation pins.
