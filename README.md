<div align="center">

# pi-auto-dev

**Talk a change through in [pi](https://pi.dev), then let Claude Code build it unattended, one reviewable PR per round.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

English · [中文](README.zh-CN.md)

</div>

<!-- TODO: GIF of /autodev writing a brief, the footer following rounds, and pi's closing summary -->

> [!WARNING]
> **By default every round runs Claude Code with permission prompts skipped** (`--dangerously-skip-permissions`), because nobody is there to answer them. Claude can run any command in the round's worktree. Use it on repositories and machines where that is acceptable, or set `permission_mode` in the brief (see below).

## What it does

1. **`/autodev` in pi:** pi's model writes a brief for what you just discussed: goal, how to check it, background, limits, and a machine-readable block with a budget.
2. **The runner starts detached**, so closing pi does not stop it. pi's footer follows the rounds.
3. **Each round** gets its own git worktree and branch. Claude changes code, pushes and opens a pull request, then ends with a JSON report. The runner, not the model, does the bookkeeping: it checks the PR and its CI, tags the round (`auto-<name>-r<n>`), comments on the brief's issue and records everything in `result.json`.
4. **When the run ends**, pi is handed the result and writes the closing summary. If pi was closed, it does this when the session reopens.

Before the first round the base gets a tag `pre-auto-<name>-r<first>` to roll back to. After the last round, the lessons the rounds reported go into the brief's learnings file in one closing PR of its own.

## Requirements

- Linux (`/proc`) and Python 3.9+ (pidfd)
- [Claude Code](https://claude.com/claude-code) CLI, signed in
- `git` and the GitHub CLI `gh`, signed in with push access to the target repository
- pi
- Optional: [herdr](https://herdr.dev) for visual mode

## Install

```bash
pi install git:github.com/zzhan111/pi-auto-dev
```

Or try it from a clone: `pi -e <clone>/pi/autodev.ts`. Then `/reload`.

## Use it

| Command | Action |
|---|---|
| `/autodev [notes]` | Write a brief for this discussion and start the loop |
| `/autodev visual [notes]` | Same, with each round's interactive Claude in a herdr pane to the right |
| `/autodev-follow <run-dir>` | Follow an existing run |
| `/autodev-stop` | End the running loop; pi still gets its result |

The runner also works on its own:

```bash
python3 scripts/autodev.py validate brief.md
python3 scripts/autodev.py run brief.md [--visual]
python3 scripts/autodev.py status <run-dir>
python3 scripts/autodev.py retry <old-run-dir>
python3 scripts/autodev.py accept <run-dir> --verdict pass|reject|defer --said TEXT --version REF --scope TEXT
```

Runs live under `~/.cache/autodev` (`AUTODEV_HOME` to change it). A run directory belongs to one run and is never overwritten.

## The brief

See [`brief.example.md`](brief.example.md). The runner reads only the first JSON block:

| Field | Meaning |
|---|---|
| `name`, `goal`, `acceptance` | What to build and how each item is checked |
| `issue`, `github`, `repo`, `base` | The issue rounds report to, the GitHub repository, its local checkout and the base branch |
| `budget` | `rounds`, `minutes`, `usd`, `ci_minutes`. One deadline bounds all external work; no command starts after it |
| `scope` | `allow` / `deny` globs for what rounds may change |
| `learnings` | The file the closing round writes lessons into |
| `permission_mode` | `bypassPermissions` (default), `auto`, `acceptEdits` or `dontAsk`. `manual` and `plan` are refused, since they would wait for a human |
| `executor` | `claude` (default) or `cursor` (rounds and minutes only, no dollar budget) |
| `loop` | `runner` (default) or `native`: Claude Code's own `/loop`, visual mode only |

Claude never gets AskUserQuestion. Anything that needs a human goes in the round report's `needs_human`. A round whose Claude reports another permission mode than the one asked for stops the run.

## What it does on GitHub

Each round pushes a branch and opens a PR, pushes a tag, and posts a comment on the brief's issue. It never merges, never pushes to the base branch and never closes the issue. Merging stays with you.

## Develop

```bash
npm test   # pi extension tests + the runner's test suite (about 3 minutes)
```

## License

MIT
