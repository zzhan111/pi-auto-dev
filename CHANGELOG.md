# Changelog

## 0.1.0

- First standalone release, extracted from a personal Claude Code config with fresh history.
- The pi extension finds the runner beside itself, or under `AUTODEV_DIR`, instead of a fixed `~/.claude/mods` path.
- Tests treat a zombie process as dead, so the process-kill tests pass in containers whose PID 1 does not reap orphans.
- The example brief names a placeholder repository.
