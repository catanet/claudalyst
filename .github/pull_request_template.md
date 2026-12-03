<!--
Thank you for contributing. CONTRIBUTING.md explains how a change is reviewed.
Replace each comment with your answer, and link the issue it fixes (Fixes #123).
-->

<!-- What was wrong or missing, and how this change fixes it. -->

## Trust boundaries

<!--
Name each one the change touches: transcript parsing, a model prompt or answer check,
a write into a repository, git, the store's files, logging, or a hook.
Write "None" when it touches none. Reviewers read these changes line by line.
-->

## Testing

<!-- The new tests, and anything you checked by hand in a scratch profile (DEV.md, "Trying a change in Claude Code"). -->

## Platforms

<!-- Linux or WSL is the baseline. Say if you also ran it on macOS or Windows. -->

## Checklist

- [ ] The suite passes on Python 3.9 and on a current Python.
- [ ] `npx --yes pyright@1.1.414` reports 0 errors.
- [ ] New behavior has tests that pin its invariants, and a fix has a test that failed before it.
- [ ] Hook and worker imports stay within the standard library; vendored UI updates include wheel hashes and license files.
- [ ] No file holds a personal name, a machine path, a real transcript line or a token-shaped literal.
- [ ] User-visible changes are reflected in the README, DEV.md and the learn skill.
