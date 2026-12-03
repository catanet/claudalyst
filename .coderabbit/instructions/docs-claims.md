---
id: docs-claims
name: Documentation matches the code
paths:
  - 'README.md'
  - 'ARCHITECTURE.md'
  - 'DEV.md'
  - 'SECURITY.md'
  - 'CODING_GUIDELINES.md'
  - 'CONTRIBUTING.md'
  - 'skills/**'
  - 'spikes/**'
  - '.github/ISSUE_TEMPLATE/**'
  - '.github/pull_request_template.md'
---

Every claim about behavior must hold in the code:

- commands, settings and their defaults;
- what is written where;
- what is never learned;
- what purge removes.

Report a claim the code does not meet, naming the code that contradicts it. The learn skill's
body stays within 500 words, and its command list must match `cli/commands.py`.

Writing rules:

- US English.
- No personal names other than the author attribution, which is the owner's choice.
- No machine paths.
- No transcript content.
- Docs describe what the code does now, without version history.
