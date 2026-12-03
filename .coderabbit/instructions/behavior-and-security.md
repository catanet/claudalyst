---
id: behavior-and-security
name: Behavior and trust boundaries
paths:
  - 'claudalyst/**'
  - 'hooks/**'
---

Name the changed behavior, the reachable input and the wrong result. Cite the rule in
CODING_GUIDELINES.md, SECURITY.md or ARCHITECTURE.md, or the test, that defines the expected result.

Check each change against the trust boundaries in CODING_GUIDELINES.md section 1:

- Only text the person typed may become evidence.
- Model output is validated in code.
- Repository writes go through `safedir.Dir`.
- Git runs only through `git.run_git`.
- Concurrent writers are serialized by transactions, revision checks and locks.

A hook must never call a model, block, or print anything but the session-start context.
Logs hold reason codes, never content.

Accept documented behavior and the decisions listed in the accepted-design and accepted-pause
instructions.
Report a contradiction, or an exception whose preconditions no longer hold.
