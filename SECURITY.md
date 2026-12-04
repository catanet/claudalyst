<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/security-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/security-light.svg">
    <img src="assets/security-light.svg" alt="Claudalyst security policy: lines of a transcript with secrets scrubbed in red as a scan passes" width="100%">
  </picture>
</p>

<p>
  <a href="README.md"><b>README</b></a> ·
  <a href="ARCHITECTURE.md"><b>Architecture</b></a> ·
  <a href="DEV.md"><b>Development</b></a> ·
  <a href="CONTRIBUTING.md"><b>Contributing</b></a> ·
  <a href="CODING_GUIDELINES.md"><b>Guidelines</b></a> ·
  <a href="SECURITY.md"><b>Security</b></a>
</p>

Claudalyst reads private session transcripts, sends condensed parts of them to a model through your own `claude` login, and writes files into your repositories. A flaw in any of those steps can leak private text, plant instructions in future sessions, or damage files.

## Reporting a vulnerability

Report it privately, never in a public issue, pull request or discussion:

- a GitHub private vulnerability report ("Report a vulnerability" under the Security tab), when enabled;
- or email **catanet@pm.me** with `Claudalyst security` in the subject.

Say what an attacker controls (a transcript line, a pasted block, a repository's files or git configuration, model output, another local process) and what they gain (leaked text, a planted item, a write outside the learned skill folders, a removal that does not hold). Include the smallest synthetic reproduction and the Claudalyst, Claude Code, Python and OS versions. Never include real transcript content or secrets; if a real secret was exposed, rotate it first.

You can expect an acknowledgment within 5 working days, an assessment within 14 days, and a fix with an advisory that credits you unless you ask not to be named. Please allow a reasonable time for the fix before disclosing; we will agree on a date.

Only the latest release receives security fixes.

## Threat model

### In scope

| Threat | What should hold |
| --- | --- |
| Text that is not the person's typed words (a paste, a file, tool output, a web page, Claude's reply) tries to become a lesson. | It never counts as evidence: a lesson must cite, and a correction must quote, typed words, checked in code. |
| Model output tries to write an oversized, malformed or secret-bearing item, or to touch an item it should not. | Schema and validation checks in code refuse it. |
| Session activity steers a lesson into another repository. | A lesson goes only to the session's own repository or the one its cited exchange worked in, and that repository's pause, exclusions and removals apply. |
| A repository's files, links or git configuration try to redirect a write. | Writes stay inside the learned skill folders, through directory descriptors, never following a link. Git runs read-only; the one write to git metadata is a fixed line in `info/exclude`, refused when that file is a link. |
| A secret or home path reaches a prompt, a stored item or a log. | It is scrubbed before a prompt, scanned for before storage, and never logged. |
| A later job undoes a removal, pause or edit. | It holds until the person reverses it. |
| Concurrent sessions, accounts and workers corrupt the store or each other's work. | Transactions, revision checks, atomic job claims and lock files prevent it. |

### Out of scope

- **A process already running as your user.** It can change the store and your repositories directly. The remaining check-then-act windows against it are documented in `claudalyst/safedir.py`.
- **The model provider and Claude Code.** Claudalyst trusts your `claude` login to run its calls.
- **A procedure that is wrong but plausible, or a rule that says more than its quote.** Review new items; unconfirmed items say so in every session.
- **What crosses repositories in prompts.** All repositories share one store. The screen prompt can list up to `candidates_elsewhere_max` of other repositories' eligible items, one line each with its id: a skill's name and description, or a rule's text cut to 120 characters. Never a skill's body or files. When a share candidate citing your words names one, the write prompt receives that item whole. A lesson filed under another repository of a workspace is written with that repository's CLAUDE.md files and rules beside the session's excerpts and memory index. Every call runs under the job's account.
- **Bugs that need you to run a command with hostile arguments yourself.**

## Hardening in place

The [safety guarantees](ARCHITECTURE.md#safety-guarantees) list every protection, and the [coding guidelines](CODING_GUIDELINES.md#1-know-which-inputs-you-cannot-trust) say how each is kept. A report showing one failing is in scope. Hooks and workers use only the standard library; the terminal app's vendored libraries are pinned by SHA-256 digest.

<p><sub><a href="#top">Back to top</a></sub></p>
