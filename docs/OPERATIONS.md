# Operations

This page covers the managed lifecycle of an installed controller: updating, rolling back, removing a repository, uninstalling, draining workers and recovering from interrupted operations. Command summaries are in [USAGE.md](USAGE.md). Symptoms and fixes for common errors are in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

Run every command on this page from a normal terminal, not from inside an OpenCode session.

## Release updates with `update`

`autocontroller update` installs the latest stable release from `update_repository` (see [CONFIGURATION.md](CONFIGURATION.md)), or the release given by `--tag vX.Y.Z`.

1. **Confirm.** It asks for confirmation unless `--yes` is given.
2. **Verify before stopping anything.** It downloads the archive and `SHA256SUMS`. It checks each against the digest GitHub reports for the asset, and checks the archive's `MANIFEST.sha256`.
3. **Refuse downgrades.** An older release is refused.
4. **Drain workers.** It asks the workers to park at a safe point. The drain timeout is 3600 seconds by default (`--drain-timeout`). If they do not park in time, the service is left running and nothing is replaced.
5. **Stop and swap.** It stops the service and swaps in the new program files. The config, `state/` and checkouts are not touched.
6. **Start and check.** It runs the new code's `--check`, then starts the service and checks health (below).
7. **Restore on failure.** If any check fails, the controller stops the new code, restores the previous release, and starts it again. The command exits with an error that names the failed check.

A successful update keeps exactly one previous release in `rollback/previous/`.

## Health checks

After a change, the service must pass these checks:

- **Process health.** The service must stay `active` and `running`, with a nonzero `MainPID`. It is polled once per second for `--health-seconds` (default 30). Every poll must show the same `MainPID` and `NRestarts` as the first. An auto-restart, a PID change, an `activating` state, or unreadable output fails the check.
- **Startup readiness.** The controller process must publish `state/ready.json`. The marker is written only after Engram and every enabled project's worker have initialized, and it is bound to that process's PID and start time. Readiness must appear within `max(--health-seconds, 180)` seconds, counted from the first service-state read after `--check`. Otherwise the update fails with a readiness reason.
- **Marker persistence.** Once readiness has been seen, `state/ready.json` must stay present for the rest of the health window. A withdrawn marker fails the check and triggers the automatic restore.

Idle and CI-waiting workers count as ready without completing a task. Readiness is a **startup** check. It does not prove continuous task progress, and a controller that is running but stuck after startup still passes. If the restore itself is unhealthy, its reason is recorded as `restore_reason` in `updates/history.json`.

An update or rollback with zero enabled projects does not start a service that validation would refuse to run. In that case, the service stays inactive and no readiness is consulted.

## Rollback with `rollback`

`autocontroller rollback` swaps back to the release kept in `rollback/previous/`, under the same drain and health checks. That swap can itself be rolled back.

**Compatibility.** A rollback to a release that predates `state/ready.json` cannot pass the readiness check. It times out, the current release is restored, and the reason is named. Reinstall that release instead. An update started from a pre-readiness install is verified by that install's older lifecycle, which does not require readiness.

## Interrupted operations and `--recover`

- **Interrupted rollback (`rollback/swap`).** A leftover `rollback/swap` blocks `update` and `rollback`, and `doctor` fails until it is resolved. Run `autocontroller rollback --recover`. It restores the release that the rollback replaced and checks it against `MANIFEST.sha256`. If that check fails, the service stays stopped and the swap is kept.
- **Old store already replaced.** If the rollback had already replaced the old store, recovery finishes the commit. A leftover `rollback/previous.old` with no swap is deleted by the same command. `doctor` warns about it until then.
- **Interrupted update (`rollback/incoming`).** A leftover `rollback/incoming` blocks further updates and is reported by `doctor`. No command restores it yet. Inspect it before you retry.
- **Stale drain request.** A `state/drain.request` file with no update holding `lifecycle.lock` is ignored by the controller. `doctor` reports it as a failure. Confirm that no update is running, then remove the file with the `rm` command that `doctor` prints.

## Draining

Several operations drain workers first: `update`, `rollback`, `remove` and `uninstall`. Each takes `--drain-timeout SECONDS` (default 3600), which is how long it waits for workers to park. This is separate from the `drain_timeout_seconds` config key, which controls how long a worker waits for its own agent process group after the session exits. See [CONFIGURATION.md](CONFIGURATION.md).

## Removing a repository with `remove`

`autocontroller remove <repo>`:

- deletes that project's entry from `config.json`;
- restarts the service, or disables it when no project remains;
- refuses while that project has an unfinished cycle, unless `--force` is given.

The checkout, GitHub state and memory are kept. Memory is never deleted by `remove`.

### `--delete-local-data`

This also deletes the checkout, but only when all of these hold:

- it is a clean, fully pushed managed clone directly under `~/repositories`;
- every local branch has an upstream;
- no local branch holds commits that no remote has;
- the checkout has no linked worktrees.

The same checks run again after the service drains. A cycle or unpushed commit that appears during the drain refuses the removal, and the service is restarted.

## Uninstalling with `uninstall`

`autocontroller uninstall`:

- stops the service (after draining);
- disables the unit;
- removes the unit and CLI links and the program files.

It keeps `config.json`, `state/` and the checkouts under `~/repositories`.

`--purge` also deletes `config.json` and `state/`. The command asks you to type `purge`, and `--yes` does not skip that prompt. Checkouts under `~/repositories` are never deleted.

To reinstall: run `bash install.sh` from a checkout, then `autocontroller add`.

## Self-update and agent refusal

The controller never updates itself. `update`, `rollback`, `remove` and `uninstall` refuse to run inside an agent session. The guard checks for `OPENCODE_SESSION_ID`, any `AUTONOMY_*` variable, or `AUTOCONTROLLER_LEARNING_INSTRUCTIONS`. This is a logical guard, not a sandbox. See [SECURITY.md](SECURITY.md).

## Installs from source

`--install-only` is for source installs. It copies program files from a checkout without changing configuration or starting work. Stop the controller first, then start it again:

```sh
autocontroller stop
bash install.sh --install-only
autocontroller start
```

Release archives are never updated this way. Use `autocontroller update`. Existing in-flight projects are not re-bootstrapped automatically.

## Logs and retention

- Service logs: `autocontroller logs`, which follows the user journal.
- Per-project cycle logs are kept under the installed controller's state. They are pruned by `log_keep_days`, `log_keep_count` and `log_max_bytes`. See [CONFIGURATION.md](CONFIGURATION.md).
- An agent session that exceeds `cycle_timeout_seconds` gets SIGTERM for its process group, then SIGKILL after 30 seconds.

## Checking state

- `autocontroller status` shows the installed version, service state, the kept previous release, each project's cycle phase, drain and memory-failure markers, and the last update result.
- `autocontroller doctor` verifies the program files against `MANIFEST.sha256` (release installs), the unit and CLI links, and leftover interrupted operations. It reports problems and exits nonzero, but it repairs nothing.

## Memory and the daily startup

Engram installs on the first service start, and its stable release is checked again at each boot. Memory is mandatory. If it becomes unusable, development stops, and the recovery mechanism preserves checkpoints. No separate backup job is installed. The updater stages a transient copy of the database to test migrations before it activates a new binary. That copy is not a retained backup. See [MEMORY.md](MEMORY.md).

## Startup config changes

The controller reads `config.json` once at startup. After a config change, run `autocontroller stop`, then `autocontroller start`. `add` and `remove` restart the service on their own.
