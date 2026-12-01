---
id: prompts-and-validation
name: Prompts agree with validation
paths:
  - 'claudalyst/prompts/**'
  - 'claudalyst/validate.py'
  - 'claudalyst/schemas.py'
  - 'claudalyst/operations.py'
---

The prompts tell the models what to produce. `validate.py` and `schemas.py` decide what is
accepted. A change to one side must keep the other side saying the same thing (CODING_GUIDELINES.md
section 9).

Report a prompt rule that the code does not enforce, or a code rule the prompt does not state.
Never accept a prompt as the only place a rule is enforced.

The person's typed words reach a prompt only in their fenced, scrubbed form.
