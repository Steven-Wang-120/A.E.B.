# Pre-existing worktree review, 2026-12-08

This commit archives the existing fix/task-expiry worktree. It preserves unfinished work and does not replace the completed implementation on main.

## Runtime changes

The coordinator patch, last modified 2026-12-06, adds 84 lines and removes 5. It introduces a default 120-second execution deadline, failure details, and replanning after verified stop feedback. The execution deadline is recorded but never checked for expiry; the pruning helper is not called. No matching timeout tests were added. The patch is preserved as found, without inferring extra behavior.

The completed replacement is fd530d3804ed06011b008d98f363f9870da7f569 on fix/task-expiry-complete (2026-12-07), merged into main by 57ad7d2923771df870086afea3fba7ab13bc8fbd (2026-12-08). It has a persisted, bounded attempt deadline and actual timers. Do not apply this partial patch over the completed version.

## Previously untracked files

- [Root task_models.py](../task_models.py) is a prototype last modified 2026-09-25. Production modules import the separate package-local .task_models. This file is historical source, not wired into production.
- [task-evidence](../task-evidence/README.md) holds four October test runs and their source preimages, including one failed run. These do not validate the December patch.

## Verification

Syntax parsing passed for the coordinator and prototype. All four ZIP archives passed integrity checks. Scanning 165 loose files and archive members found no private-key, GitHub-token or sk-token patterns; this is a limited pattern check.

The coordinator, lease lifecycle and turn synchronization suites ran 48 tests on local Python 3.12: 42 passed, 4 failed, 2 errored. Repeating the same suites with only the committed coordinator loaded into memory from HEAD produced the same four failures and two errors. No checkout files were restored or rewritten for that comparison. These failures are not newly introduced by the uncommitted coordinator in that comparison.

Command:

```text
python -B -m unittest astrbot_plugin_astrbotex_interaction.tests.test_task_coordinator astrbot_plugin_astrbotex_interaction.tests.test_lease_lifecycle astrbot_plugin_astrbotex_interaction.tests.test_task_turn_sync -q
```

This archival WIP is not represented as green or deployment-ready. No hardware, robot or live AstrBot service was tested.

## Integration into main

The archive was integrated into main on 2026-12-08. The coordinator conflict was resolved by preserving main's complete implementation byte-for-byte. The partial 120-second patch remains in source commit 6305f6c for history; it does not replace the active timer implementation. Historical source, evidence and their byte-preservation attributes are included in main.
