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

Claudalyst reads private session transcripts, sends condensed parts of them to a model through your own `claude` login, and writes files into your repositories. A flaw in any of those steps can leak private text, plant instructions in future sessions, or damage files. Reports are taken seriously and handled privately.

## Reporting a vulnerability

Report it privately, by either of these routes:

- a GitHub private vulnerability report ("Report a vulnerability" under the repository's Security tab), when it is enabled;
- email to **catanet@pm.me**, with `Claudalyst security` in the subject.

Never open a public issue, pull request or discussion for a security problem.

Include:

- what an attacker controls: a transcript line, a pasted block, a file in a repository, a cloned repository's configuration, model output, or another local process;
- what they gain: text that leaks, an item or skill they planted, a write outside the learned skill folders, or a removal that does not hold;
- the smallest synthetic reproduction you can make, and the Claudalyst, Claude Code, Python and OS versions.

Do not include real transcript content or real secrets. If a real secret was exposed, rotate it first.

You can expect:

- an acknowledgment within 5 working days;
- an assessment, with a plan or a reasoned answer, within 14 days;
- a fix and an advisory that credits you, unless you ask not to be named.

Please give the fix a reasonable time before you disclose; we will agree on a date with you.

## Supported versions

Only the latest release receives security fixes.

## Threat model

### In scope

| Threat | What should hold |
| --- | --- |
| Text in a transcript that is not the person's typed words (a paste, a file, tool output, a web page, Claude's reply) tries to become a lesson. | It never counts as evidence: a lesson must cite, and a correction must quote, the person's typed words, checked in code. The lesson's wording remains the model's (see Out of scope). |
| Model output tries to write an oversized, malformed or secret-bearing item, or to touch an item it should not. | It is refused by schema and validation checks in code. |
| A repository's files, symbolic links, hard links or git configuration try to redirect a write. | Writes stay inside the learned skill folders, through directory descriptors, and never follow a link. Git commands are read-only; the one write to git metadata is a fixed line appended to `info/exclude`, refused when that file is a link. |
| A secret or home path in a session reaches a prompt, a stored item or a log. | It is scrubbed before a prompt, scanned for before storage, and never logged. |
| A removal, pause or edit by the person is undone by a later job. | It holds until the person reverses it. |
| Concurrent sessions, accounts and workers corrupt the store or each other's work. | Transactions, revision checks, atomic job claims and lock files prevent it. |

### Out of scope

- **A process already running as your user.** It can read and change the store and your repositories directly, so Claudalyst cannot protect against it. The remaining check-then-act windows against such a process are documented in `claudalyst/safedir.py`.
- **The model provider and Claude Code themselves.** Claudalyst trusts your `claude` login to run the calls it makes.
- **A procedure that is wrong but plausible, or a rule that says more than its quote.** Code verifies that a correction quotes your words, but not that the rule's wording says only that, nor that a procedure works. Review new items before you rely on them. Unconfirmed items say so in every session.
- **What the screen and write steps carry across repositories.** The learned items of every repository you use live in one store, so the screen prompt of one repository can include, from the other repositories' eligible items (live, not user-scoped, not removed here, every requirement met by this repository, and, for a rule, not tied to a skill and with at least one requirement; at most `candidates_elsewhere_max`), each skill's name and description and each rule's text on one line and at most 120 characters (a longer text is cut and ends in `...`), never a skill's body or files. When a share candidate that cites text you typed names one of those items, the write prompt receives that item whole, before any share is stored: a skill's name, description, body and every supporting file, or a rule's full text and reason. Both calls run under the account of the job, so a store shared by accounts with different policies on what may leave a repository applies the job's account, not that of the repository where the item began.
- **Bugs that need you to run a command with hostile arguments yourself.**

## Hardening already in place

The [safety guarantees](ARCHITECTURE.md#safety-guarantees) in ARCHITECTURE.md list them, and the [coding guidelines](CODING_GUIDELINES.md#1-know-which-inputs-you-cannot-trust) describe how each one is kept. A report that shows one of them failing is in scope.

The interactive terminal app loads pinned UI libraries from `claudalyst/vendor/`. The refresh script verifies the SHA-256 digest of each wheel before installing it. Hook and worker processes use only the standard library. Browse shows verified evidence quotes to the person at the terminal. The plain item view and its JSON output expose evidence counts and dates.

<p><sub><a href="#top">Back to top</a></sub></p>
