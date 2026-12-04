<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/dev-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/dev-light.svg">
    <img src="assets/dev-light.svg" alt="Claudalyst development: a terminal running the test suite and the type check" width="100%">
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

<p>
  <a href="#development-setup"><b>Setup</b></a> ·
  <a href="#trying-a-change-in-claude-code"><b>Try a change</b></a> ·
  <a href="#vendored-libraries"><b>Vendored libraries</b></a> ·
  <a href="#readme-images"><b>README images</b></a> ·
  <a href="#releasing"><b>Releasing</b></a>
</p>

How to work on Claudalyst. [ARCHITECTURE.md](ARCHITECTURE.md) explains how it works, [CODING_GUIDELINES.md](CODING_GUIDELINES.md) gives the rules the code follows, and [CONTRIBUTING.md](CONTRIBUTING.md) says how a change gets in. Commands and settings are in the [README](README.md).

## Development setup

Nothing needs installing or building: hooks and workers use the standard library, and the terminal app ships its pinned libraries in `claudalyst/vendor/`.

```bash
git clone <your fork>
cd claudalyst
python3 -m unittest discover -s tests                   # the whole suite
python3 -m unittest tests.test_sync.<Class>.<test> -v   # one test
npx --yes pyright@1.1.414                               # the type check (needs Node.js)
```

- **Python versions.** Run the suite on 3.9, the oldest supported (for example `uv run --python 3.9 python -m unittest discover -s tests`), and on a current Python. CI runs both.
- **Pyright** runs in standard mode from `pyrightconfig.json`, pinned so the editor's Pylance agrees. It must report 0 errors.
- **The suite is sealed.** It never touches your real store, home folder, Claude Code configuration or this repository's `.git/`, and never starts the real `claude`. A test that does is a bug.

## Trying a change in Claude Code

A development build learns in every repository you open. Keep it away from your real work:

1. **Use a separate store, first.** Before starting Claude Code or any `claudalyst` command, run `unset CLAUDALYST_HOME; dir="$(mktemp -d)" && case "$dir" in /*) export CLAUDALYST_HOME="$dir/store" ;; esac`, then `printf '%s\n' "${CLAUDALYST_HOME:?}"`. If that fails, stop: any `claudalyst` command, even `status`, would open your everyday store. A separate profile alone does not keep learnings apart, since every profile shares the store.
2. **Use a separate Claude Code profile**, such as `CLAUDE_CONFIG_DIR=~/.claude-dev claude`.
3. **Install from your clone:** `/plugin marketplace add /path/to/your/clone`, then `/plugin install claudalyst@claudalyst`. Its hooks run from the clone.
4. **Work in a scratch repository**, and watch with `claudalyst --dir claude-dev`, `status` and the store's `logs/claudalyst.log`. Run `sh hooks/launch.sh` to try an app change without reinstalling.

Clean up from the same shell: `sh hooks/launch.sh purge --yes`, then `/plugin uninstall claudalyst@claudalyst`.

## Vendored libraries

`claudalyst/vendor/` holds the terminal app's pinned libraries (rich, questionary, prompt-toolkit and their dependencies) with their licenses, pinned by digest in `VENDORED.json`. `python3 scripts/vendor.py` refreshes them from hash-checked wheels. Only the interactive app may import them.

## README images

The hero images in `assets/` are drawn by hand. `assets/app-tour.svg` is recorded from the real app: `scripts/capture_app.py` builds a throwaway home with a demo repository and made-up learnings, drives `claudalyst` in a pseudo-terminal, and writes every screen with its timing into the SVG. Rerun it after a visible change to the app:

```sh
uv run --with pyte==0.8.2 python scripts/capture_app.py
```

## Releasing

Claude Code installs and updates by the `plugin.json` version, so a change users must receive needs a version bump.

1. Set the new version in `.claude-plugin/plugin.json` and in the README's version badge, in the change that ships it.
2. After it merges, create a draft GitHub release (not a prerelease) tagged `v` plus the version, targeting that commit's full SHA. The notes name the major changes only.
3. Run `.github/workflows/release.yml` from the Actions tab on the default branch, with the draft's tag. It checks the tag against `plugin.json` and the draft's target, checks `install.sh`, attaches it with its SHA-256 and publishes the draft. Never publish the draft from the Releases page: nothing would attach the installer, and releases are immutable once published.

<p><sub><a href="#top">Back to top</a></sub></p>
