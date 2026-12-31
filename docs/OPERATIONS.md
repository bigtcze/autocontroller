# Operations

This page covers the managed lifecycle of an installed controller: updating, rolling back, removing a repository, uninstalling, draining workers and recovering from interrupted operations. Command summaries are in [USAGE.md](USAGE.md). Symptoms and fixes for common errors are in [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

Run every command on this page from a normal terminal, not from inside an OpenCode session.

## Managed runtime service

`autocontroller-runtime.service` runs the pinned OpenCode server that every agent session uses. `install.sh` and `autocontroller add` enable and start it before the controller. `autocontroller.service` requires it, so a runtime stop also stops the controller. `autocontroller start` starts the runtime first; `autocontroller stop` stops the controller first. Updates and rollbacks stop and start the units the tree being acted on declares: a V2 tree declares the runtime unit, so both units stop and start; a v1.1.x tree (restored after a failed migration) declares only the controller unit, so only the controller starts. Role changes (`autocontroller roles set|clear`) and saved OMO operator settings (`state/runtime/omo-settings.json`, set in the AI Agents page) take effect after `systemctl --user restart autocontroller-runtime.service`, or with `autocontroller apply`, which stops the controller at once, without a drain (#338), when it is running.

**Web service unit (`autocontroller-web.service`, #119).** The installer links it and enables and starts it (outside `--install-only`; under `--install-only` it only restarts a running web unit). Updates provision its venv from the new release and restart it after a committed update; a failed restart is a warning. A rollback or `--recover` that commits also restarts it. It is independent of the controller and runtime units, and it is not required by them. A release without the web unit (v1.1.x) has none: a committed rollback to such a release stops the web interface and removes its unit link and enablement link (see below), and the web GUI is gone until you reinstall a release that has it. The GUI's rollback confirmation warns about this before you start it. See [WEB.md](WEB.md).

**Unit links during a transition (#127 V2).** The units a release declares (its program set) decide which user unit links a transition needs. Before anything is stopped, an update or rollback checks each runtime and web unit path in the user unit directory. A file or link that does not point into this install refuses the transition before the service stops; it is never replaced. After the program files are swapped, the missing links are created and `systemctl --user daemon-reload` runs before the verified start. A failed link, reload or health check restores the previous tree, removes the links this transition created, and reloads again. After a committed transition, each newly linked unit is enabled: with `systemctl --user enable --now <unit>` only if the service was active before the transition, and with `systemctl --user enable <unit>` otherwise, so it stays stopped. The web unit is always enabled with `enable --now`. A failure is a warning that names the command to run by hand. `--recover` removes the links that an interrupted transition recorded, and only those that still point into this install.

After a committed transition, a runtime or web unit that the installed tree no longer declares is retired: only a rollback can reach a v1.1.x tree, so only a committed rollback to one does this for both units. Each such unit is stopped (`systemctl --user stop <unit>`), its enablement link in `default.target.wants` is removed, then its unit link. Only links that point into this install are removed; a foreign file or link is left alone. One `systemctl --user daemon-reload` runs after any removal. A failed stop still removes the links, and a failed reload or removal is a warning that names the command to run by hand; the committed transition is not undone. Recovery finishes this retirement after a crash between the commit and the cleanup, and a rerun finishes a half-removed one.

**Upgrading from a release that used your own OpenCode (issue #118).** After the update, agent sessions run only on the managed runtime, which does not read your personal OpenCode configuration, credentials or Oh My OpenCode Slim plugin. The runtime loads only the pinned Oh My OpenCode Slim tree that ships with the release. Before you update, or before you start the service again, configure the managed runtime. Put providers and the default model in `~/scripts/autocontroller/state/runtime/config/opencode.json`. Log in to providers with the launcher, for example `~/scripts/autocontroller/managed_runtime.py auth login`. While a version transition is pending, `auth login`, `auth logout`, and the `mcp` and `plugin` subcommands that change configuration are refused; first [recover the interrupted update](#recovering-an-interrupted-update). Provider keys in environment variables are not passed to the managed runtime. The role models are imported once from your active Oh My OpenCode Slim preset; check them with `autocontroller roles`. A project whose repository contains OpenCode plugin files is refused (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

## Cutover from v1.0.0 JSON state

Releases after v1.0.0 keep state in `state/controller.db`. The first upgrade from v1.0.0 imports the JSON state once.

1. **Candidate mode.** The new release is installed with the existing transition record or `rollback/incoming` still present. While either exists, the controller starts no workers and creates no database. It runs a dry-run import into memory, publishes readiness and waits. A failed dry run exits 2 with no readiness, and the v1.0.0 updater restores the previous release.
2. **Activation.** Once no transition is pending and `lifecycle.lock` is free, the running controller builds `state/controller.db.tmp`, imports and writes its metadata in one transaction, runs integrity and foreign-key checks, and publishes the file with an atomic rename. A leftover `.tmp` file is deleted before each build, so a retry imports the JSON as it is then.
3. **Retirement.** Only after a successful publish are the known legacy files deleted. Unknown files are kept and logged. Project directories are kept.

A failed activation while the service is running is fatal: the controller exits 70 with no workers started. A database that already exists and is corrupt is refused, never rebuilt from JSON.

**Rollback boundary.** A rollback to a JSON-only release is allowed only while `state/controller.db` does not exist. Once it exists, `update` and `rollback` refuse to a JSON-only target before anything is stopped. They also refuse a target whose `SCHEMA_READ_WRITE` does not include the database's `user_version`. A rollback to a release that reads the current database is a program swap only: the state is kept. A rollback to a release that cannot read it is refused before anything is stopped, and the refusal names `--restore-state` (see [Rollback with `rollback`](#rollback-with-rollback)). Without the flag, no historical database or JSON is restored.

**Controller state copy (#127 V2).** An update or rollback takes a copy of the controller state before it installs anything, and keeps it with the previous release in `rollback/previous/STATE/`. The copy holds `state/` (the controller database, its memory and generation, the managed session history, and the per-project state), and `config.json`. It excludes what a restore must not bring back: `web/` (the web service's private state and login), `updates/`, `logs/`, the managed runtime cache, its OpenCode logs and its `.npm` cache under `runtime/home/`, and transient files (locks, pid files, logs, `-wal`/`-shm`/`-journal` side files, `ready.json`, drain markers). A database is copied through SQLite's backup API, never as raw files. Before any stop, the copy's size and the free space on the install-root filesystem are checked. If the space is not enough, the transition is refused and nothing is stopped; the message gives both numbers. The copy is taken after the drain and stop, so the databases are quiet. A symlink, a FIFO or a socket in the state, other than a known transient, refuses the transition before install; a symlinked memory pointer or generation refuses too, rather than being dropped. A `state/legacy-retire.request` that is not a regular file is skipped, because the remedy for it is a rollback. The exception is the third-party areas `runtime/home/` and `runtime/data/` (but not `runtime/data/opencode/`), where a symlink, FIFO or socket is skipped and not copied. The managed runtime's own `runtime/data/opencode/` still refuses.

**Restore on a failed update.** When a new release fails its health check, the controller stops it, restores the state from the copy, and then restores the previous program files. The state is put back before the restore is verified, so the restored release starts on the state it had. A restore removes every SQLite database the failed release created after the copy was taken (with its `-wal`, `-shm` and `-journal` files), including one in a new subdirectory, so the older program never runs beside a database it did not make. A file named `*.db` that is not SQLite is not a database and is left alone. The removal scope is fixed when the copy is taken: the directories the copy covered, and any directory created inside them since. Excluded paths and memory generations the copy did not take are never touched, even if `memory/active.json` was switched to them by the failed run. Symlinks are never followed. In the third-party areas `runtime/home/` and `runtime/data/` (not `runtime/data/opencode/`), a link, file or directory in the way of a copied path is removed and the copied item is put back. A link is removed itself, and its target is never touched. Elsewhere in the state, the same conflict refuses the restore before anything is written. If the copy cannot be restored, the service stays stopped and the transition record is kept for `--recover`.

**Schema 9 boundary (issue #349).** Schema 9 adds the nullable `tasks.progress_since`, `tasks.progress_history` and `tasks.progress_stalls` columns for the owned task's stall watch (no existing row changes). The upgrade is in place when the controller activates under the lifecycle lock and is not reversed. Once a database is at schema 9, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 9. Rolling back to a release that reads schema 8 needs `rollback --restore-state`, with the same data loss and limits as described for schema 4 below. The restored copy predates the progress columns, so a stall window restarts from the first observation after the restore. A stall-parked task resumes when its retry is due, and a task that stalls again is parked again with a longer retry; the earliest due retry is restored first, so one re-stalling task cannot starve another.

**Schema 8 boundary (issue #306).** Schema 8 adds the nullable `quota_models.retired_generation`, `quota_models.retired_reason` and `quota_models.retired_at` columns (no existing row changes). A model quota block that the effective configuration no longer requires is retired by recording its generation apart from the probe success record, so a retirement never marks the model as tested. The upgrade is in place when the controller activates under the lifecycle lock and is not reversed. Once a database is at schema 8, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 8. Rolling back to a release that reads schema 7 needs `rollback --restore-state`, with the same data loss and limits as described for schema 4 below. The restored copy predates the retirements, so any block they removed returns until the probe clears it or the block is retired again. The schema 5 rules below otherwise apply unchanged.

**Schema 7 boundary (issue #129).** Schema 7 adds the nullable `project_runtime.standard_issue` and `project_runtime.standard_target` columns (no existing row changes). Once a database is at schema 7, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 7. The schema 5 rules below otherwise apply unchanged.

**Schema 6 boundary (issue #150).** Schema 6 adds the `issue_blockers` table and the nullable `tasks.selection_snapshot` column (no existing row changes). Once a database is at schema 6, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 6. The schema 5 rules below otherwise apply unchanged.

**Schema 5 boundary (issue #152).** Schema 5 adds `quota_probe.failures` (an in-place `ALTER TABLE ... ADD COLUMN`; an existing probe row starts at 0, and a probe that was due but not yet sent starts again in a new session). The upgrade is in place when the controller activates under the lifecycle lock and is not reversed. Once a database is at schema 5, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 5. Rolling back to a release that reads schema 4 needs `rollback --restore-state`, with the same data loss and limits as described for schema 4 below.

**Schema 4 boundary (issue #122).** Schema 4 adds the `model_catalog` and `model_aliases` tables for the model catalog. The upgrade is in place when the controller activates under the lifecycle lock and is not reversed. Once a database is at schema 4, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 4. Rolling back to a release that reads schema 3 is refused unless you pass `rollback --restore-state`. For a previous release whose snapshot holds a complete state copy taken by this code, that flag puts the copy back: everything local since the update is lost (the controller database, memory, managed session history and config), GitHub-side effects are not undone, and the web login is never restored. A previous release whose snapshot holds no complete copy still needs the database restored from a backup taken before the upgrade. Until a refresh runs, the catalog is empty, so the web model selection reports nothing to choose from.

**Schema 3 boundary (issue #185).** Schema 3 adds `retries.deferred` (an in-place `ALTER TABLE ... ADD COLUMN` that existing `retries` rows read as not deferred). The upgrade is in place when the controller activates under the lifecycle lock and is not reversed. Once a database is at schema 3, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 3. Rolling back to a release that reads schema 2 is refused unless you pass `rollback --restore-state`. For a previous release whose snapshot holds a complete state copy taken by this code, that flag puts the copy back: everything local since the update is lost (the controller database, memory, managed session history and config), GitHub-side effects are not undone, and the web login is never restored. A previous release whose snapshot holds no complete copy still needs the database restored from a backup taken before the upgrade.

**Schema 2 boundary (issue #118).** Schema 2 adds the `role_models` table used by the agent roles. The controller upgrades an existing schema-1 database in place when it activates under the lifecycle lock, and the upgrade is not reversed. Once a database is at schema 2, `update` and `rollback` refuse any target whose `SCHEMA_READ_WRITE` does not include 2, which includes every schema-1 release. Rolling back past that point is refused unless you pass `rollback --restore-state`. For a previous release whose snapshot holds a complete state copy taken by this code, that flag puts the copy back: everything local since the update is lost (the controller database, memory, managed session history and config), GitHub-side effects are not undone, and the web login is never restored. A previous release whose snapshot holds no complete copy still needs the database restored from a backup taken before the upgrade. Rolling back to a release that reads schema 2 is allowed. The schema 1 -> 2 upgrade and the OMO role import are one transaction: the controller runs every pending migration and the import together, and commits once (issue #333). A failure before that commit, such as a later migration step, an import write error, or the process being stopped, rolls the whole upgrade back to schema 1 with nothing imported, so the next start, of any release, runs the upgrade and the import again. The build of a new `controller.db` imports inside its build transaction, so a failed build publishes no file and the next start builds it again. Once committed, the upgrade is not reversed. Later upgrades, such as 2 -> 3, never re-import and keep operator role choices. A failure after the commit (for example the project sync) does not repeat the import. Installs upgraded by an earlier release that skipped the import under the old code are not recovered; set their native role models with `autocontroller roles set ROLE MODEL`. If the process dies between the import commit and the restart request below, the restart is never requested; this is a known limitation, not changed by this fix. When the import writes at least one role, the controller asks systemd to restart `autocontroller-runtime.service` once (`--no-block`, under the lifecycle lock), because the runtime reads the roles only when it starts. The controller `Requires=` the runtime, so that restart also restarts the controller; the new controller finds the roles already imported and does not restart the runtime again. If that restart request fails, the controller logs it, and guarded runs refuse until you run `systemctl --user restart autocontroller-runtime.service`. `autocontroller roles set|clear` refuses a database that is not at the current schema rather than upgrading it, so start the service once first.

**Before you copy `state/`.** Stop the service first, then copy. No backup job or `.backup` command is installed or documented, so a copy taken while the service runs may not be consistent.

## Release updates with `update`

Upgrading from v1.x to V2 has its own checklist: [MIGRATION.md](MIGRATION.md).

`autocontroller update` installs the latest stable release from `update_repository` (see [CONFIGURATION.md](CONFIGURATION.md)), or the release given by `--tag vX.Y.Z`. `autocontroller update --install-root DIR [--tag vX.Y.Z] [--yes]` runs the same update against the install in `DIR` instead of the release this command belongs to. `DIR` is validated the same way as for `--recover` (it must contain `config.json` and `VERSION` or `rollback/`). The repository is read from `DIR/config.json`.

Every release's `PROGRAM.json` is schema 2 (the same three lists: executable, data and directories). Schema 1 releases (v1.0.0 to v1.1.1) are read as before. The v1.0.0 and v1.1.1 updaters refuse a schema-2 release before they stop anything. So **an installed v1.0.x must first be updated to v1.1.x (`autocontroller update --tag v1.1.1`), and the update from v1.1.x to V2 is started from the extracted V2 release**, not with the installed command:

```sh
python3 <extracted-release>/onboarding.py update --install-root ~/scripts/autocontroller
```

1. **Confirm.** It asks for confirmation unless `--yes` is given.
2. **Verify before stopping anything.** It downloads the archive and `SHA256SUMS`. It checks each against the digest GitHub reports for the asset, and checks the archive's `MANIFEST.sha256`. It then fetches the pinned runtime archives named by the new release's `runtime.lock.json`, checks them and installs them under `runtime/` (see [RUNTIME.md](RUNTIME.md)). A failure here stops the update with nothing changed.
3. **Refuse downgrades, old installs and Engram downgrades.** An older release is refused. `update --install-root` refuses an installed release older than v1.1.0 with `update to v1.1.x first`. Plain `update` on the release this command belongs to keeps its previous behaviour. It also refuses when `state/memory/active.json` names an Engram version newer than the `engram` pin in the new release's `runtime.lock.json`; the message names both versions. The check reads the file only and runs before anything is stopped. An unreadable `active.json`, or a pin the gate cannot read, refuses too. A missing `active.json` (no Engram generation yet) is not a conflict.
4. **Stop without a drain (#338).** It stops the controller at once. It does not ask the workers to park and does not wait for them. A running agent session is interrupted: the wrapper gets SIGTERM, then SIGKILL after 30 seconds if it is still alive, and, when the memory runtime is configured, the owned OpenCode session tree is interrupted through OpenCode's interrupt API. For that interrupted session, the task's checkpoint and pending marker are kept, and the stop itself records no failure, retry or backoff. After the restart, the new controller resumes the same root session from the checkpoint. Plain `update` never writes a drain request.

   Exceptions:
   - A stop while a fresh-root request is already pending: the stop does not clear it, so the next run retires the recovery root and starts a fresh root. The request comes from a recovery attempt that timed out, or from the recovery budget (two recovery attempts without progress).
   - A `git` or other non-`gh` command killed by the same SIGTERM (for example a wrapper observation), and a `gh` call that exits non-zero because it was killed, raise an ordinary error. That records a worker backoff: 120 s for the first failure, doubling with each earlier failure, up to `retry_max_seconds` (4 hours by default).
   - A release qualification dispatch killed mid-request keeps its dispatch time, so the next controller waits up to 6 hours before dispatching again.
5. **Stop and swap.** It stops the service and swaps in the new program files. The config, `state/` and checkouts are not touched.
6. **Start and check.** It starts the service, then runs the new code's `--check`, then checks health (below). Only an active service is started; an inactive one is only checked.
7. **Restore on failure.** If any check fails, the controller stops the new code, restores the previous release, and starts it again. The command exits with an error that names the failed check.

A successful update keeps exactly one previous release in `rollback/previous/`.

**Pending V1.1 work (#127 V2).** A V1.1.x controller keeps its running task in your personal OpenCode, under its own pending marker in `state/controller.db`. V2 cannot see or interrupt that session, and V2 never contacts it. So an update from a release older than V2 refuses when such a marker is pending, before anything is stopped. The refusal names each affected project and the flag, and says that nothing was changed.

- `--retire-legacy-sessions`, added to the command above (run from the extracted V2 release), retires those markers. The v1.1.x command does not have this option. Its confirmation states that the personal OpenCode session history is **not migrated**, and that each task restarts in a new managed session from its checkpoint.
- The update checks again after the stop. A V1.1 session that became pending in between was not confirmed, with or without the flag, so the update refuses (`became pending while the update was stopping the controller`), changes no program file and starts the service again if it was running. Rerun the update when that task has finished, or stop the session and rerun with the flag.
- The update writes `state/legacy-retire.request` (mode 0600, one per transition). It records each project's marker identity (the execution row, its session id and start time) and the transition id. It is written after the state copy and before the program files are installed. It is removed when the release left installed is older than V2: after this update fails (a failed health check included), and after a completed rollback to V1.1, so a later update can write a fresh one. While a V2 release stays installed the request stays too, whatever happens to a later update or rollback. It is part of the state copy, so `rollback --restore-state` to a V2 release brings it back with the markers it names.
- The V2 controller processes the request at its start, under `lifecycle.lock` and before any worker starts, for every named project, enabled or disabled. For each entry it releases the marker only when the row still has the recorded identity, and only when the marker's guard process is not running. It keeps the checkpoint, its branch, checkout and pull request references, and records the retry reason `legacy V1.1 session retired at V2 migration; task restarts in a new session`. The normal flow then starts the task in a new managed session, which resumes from the checkpoint and the live GitHub branch and pull request state. The controller removes the request when every entry is settled.
- **A mismatched entry is skipped.** If the marker changed after detection (for example, a rollback to V1.1 ran new sessions, or the project was removed), the entry is logged and not released. A stale request is therefore harmless.
- **The result of a legacy session is read from Git and GitHub, never from its history.** V2 does not read the old session, so a task that had already finished its work is detected from its pull request or issue state, and the new session does not repeat completed work.

**A guard that stays live.** If the leftover V1.1 guard process is still running, the entry is kept and the request waits. The controller logs `legacy retire kept for <project>: ` followed by the cause, matched in the list below, and retries at each later start. Nothing is released while the guard or a local child runs, and there is no timeout. `autocontroller status` and `autocontroller doctor` show the pending request (`legacy V1.1 retirement: pending for ...`), `doctor` as a warning, not a failure. To finish it, stop the leftover V1.1 guard process for that project yourself (confirm first that it is the guard of that project's V1.1 run), then restart the controller so it processes the request. The controller never signals a guard it has not verified, and this request does not cover a V1.1 root: [`recover`](#recovering-a-project-with-recover) cannot retire a V1.1 session, because it drives the managed runtime, and it is refused for disabled projects. An unknown verdict waits in the same way. Match the logged line to the cases below and confirm the state yourself before you restart the controller:

- `legacy retire kept for <project>: its guard pid N is running`: the V1.1 guard with pid N is alive. Confirm it is that project's guard (`ps -p N`), then stop it as above.
- `legacy retire kept for <project>: its guard pid N cannot be checked (boot id or /proc unreadable)`: the controller could not read the boot id or the `/proc` entry for pid N, so it does not know whether N is alive. Check with `ps -p N`; if it is gone, restart the controller. If it is still there, stop it as above.
- `legacy retire kept for <project>: a local process (pid P) names its session id and/or title; its guard pid N is not running`: the guard has exited, but a local process P still carries the session's id or title as an argument (typically the `opencode run` child that a killed guard leaves behind). Check `ps -p P`. If it is that project's V1.1 run, stop it, then restart. The words `session id`, `title`, or both say which identifier matched; the line says only `session` when the process exited before the controller could read it again.
- `legacy retire kept for <project>: the /proc entry of pid P cannot be read; its guard pid N is not running`: the controller could not read process P, and P runs as the controller's own user or its owner could not be read. Unreadable processes of other users are skipped. Check `ps -p P`. If it is the project's V1.1 run, stop it, then restart.
- `legacy retire kept for <project>: the local process scan could not run (/proc unreadable, or no session id or title recorded); its guard pid N is not running`: the controller could not look for a local child at all. Check `ps` for `opencode run` with that session, and that `/proc` is readable. If the child is gone, restart the controller.

`status` and `doctor` show the pending request and point to the controller log for the kept line; `status` does not repeat the cause.

**What the guard and `/proc` checks cover, and what they do not.** A V1.1 guard runs its task in a session of your personal OpenCode service (the shared V2 service), and it reads that service's active set to adopt or wait on the task. V2 never contacts that service. The V2 controller checks the guard's pid, and, read-only, any local process that has the marker's session id or its title as a complete command-line argument (a fresh start knows only the title). A guard killed with SIGKILL can leave its local `opencode run` child running, and that child keeps the entry, with the cause named in the kept line (see the cases above). Those checks do **not** prove that the session has stopped: a session in the personal service can keep working on the checkout with no local guard or child process at all. Nothing is signalled, and personal OpenCode is never contacted.

So the flag is the statement that matters. `--retire-legacy-sessions` confirms that the listed sessions are stopped. Stop each one in your personal OpenCode before you rerun the update with the flag. A session left running could work on the same checkout alongside the new one. The refusal without the flag lists each project with its session id (or its title when there is none) and says so.

**A held project waits.** While the request names a project's marker, the project's worker does not run the normal pending path. It never observes that session, never interrupts it, and never clears it as unstarted or adopts it by title. The worker logs `legacy V1.1 session of <project> is named by the pending retirement request; project waits` and returns until the request is settled. A held project does no work at all, release work included: it does not observe, run a cycle, interrupt, clear or release its marker until the request no longer names it. Only the controller's start processes the request, under `lifecycle.lock` and before any worker starts. The hold follows the recorded identity, so a renamed project is still held. A request that cannot be read also holds every project (fail closed), and `status` and `doctor` name it. If that happens while the controller runs, no project's session is interrupted by the controller either, its managed V2 sessions included, until the request is resolved.

**An unusable request.** A request that is not valid JSON, has an unexpected shape or schema, names an unsafe project, has a malformed identity, or is not a regular file is refused. The controller refuses to start with it present, and it does not guess at its contents. `doctor` and `status` name the problem. **The remedy for an unusable request (verified by a test).** Follow the ordered steps below. A plain `update` rerun does not work while V2 is installed. An update to the same release returns `already at ...; nothing to do`. An update to another release is refused before anything is stopped, because a committed update would replace the kept V1.1 release that the remedy rolls back to. Do not edit the request file. The rollback removes the unusable request and restores the V1.1 release with its own state copy, which still holds the pending markers.

*Ordered steps for either remedy (this section and the operator case below refer to it):*

1. `autocontroller stop`, then confirm the V2 unit is inactive. Stopping first matters: a V2 unit in its auto-restart wait (`activating`, after an unusable request) or running counts as needing a stop, so `rollback --restore-state` would otherwise start the restored V1.1 controller while its pending session still exists on the checkout.
2. Stop the personal OpenCode sessions the markers name, in your personal OpenCode (see above). The session ids are shown in two places: the refusal that `update` gives without `--retire-legacy-sessions` while a V1.1 release is installed with markers pending (it lists each project with its session id, or its title when there is none), and the request file `state/legacy-retire.request`, if it is still readable (read it; do not edit it). `status` and `doctor` do not show session ids. They show the project names and the transition id only.
3. `autocontroller rollback --restore-state`, to the V1.1 release.
4. `python3 <extracted-release>/onboarding.py update --install-root ~/scripts/autocontroller --retire-legacy-sessions`, run from the extracted V2 release, which writes a fresh, valid request. The installed command is v1.1.x again at this point and cannot do it.
5. `autocontroller start`. An update of a stopped service does not start it, so the V2 controller starts only on this step.

**This remedy loses work.** `--restore-state` puts back the state copy from the update, so everything the V2 controller recorded since that update is lost. A request that was unusable from the V2 controller's first start means the controller never started its workers. A valid request can also be kept (for a live or `unknown` guard) while V2 runs its other projects, and become unusable later. In that case V2 did run work after the update, and that work is lost. Check `status` and the controller log before you start.

**A legacy marker with no request entry (the operator case).** A marker can lose its request entry in two ways: the entry was skipped because the marker changed after detection, or you deleted the request. The controller then treats the marker as an ordinary pending execution and its normal path fails closed on a V1.1 root, because it cannot observe or interrupt that session. [`recover`](#recovering-a-project-with-recover) cannot finish it either, for the reason above. The remedy is the ordered steps above, from step 1, with the same work loss: everything the V2 controller recorded since the update is gone, and the skipped marker's work is not kept.

**Unified transition.** Update and rollback use one mechanism, recorded in `updates/transition.json` (phases `staged`, then `committing`). The record is written before the stop. The steps are: check preconditions (including the schema gate above) before stopping; stop (drained first for rollback; a plain update stops at once, without a drain, #338); snapshot the current release into `rollback/incoming`; install the target; verify; then commit by renaming `incoming` to `rollback/previous/` and removing the record. A failed verification restores `incoming`, verifies the restored tree and removes the record. `rollback/swap` and `rollback/previous.old` are no longer created. `update --recover` and `rollback --recover` run the same recovery function.

While a transition is pending, `autocontroller status` prints `transition: awaiting commit/recovery (<reason>)` and a `transition record:` line with the action, phase and versions. `doctor` reports the same condition as a warning.

## Health checks

After a change, the service must pass these checks:

- **Process health.** The service must stay `active` and `running`, with a nonzero `MainPID`. It is polled once per second for `--health-seconds` (default 30). Every poll must show the same `MainPID` and `NRestarts` as the first. An auto-restart, a PID change, an `activating` state, or unreadable output fails the check.
- **Startup readiness.** The controller process must publish `state/ready.json`. The marker is written only after Engram and every enabled project's worker have initialized, and it is bound to that process's PID and start time. Readiness must appear within `max(--health-seconds, 180)` seconds, counted from the first service-state read after `--check`. Otherwise the update fails with a readiness reason.
- **Marker persistence.** Once readiness has been seen, `state/ready.json` must stay present for the rest of the health window. A withdrawn marker fails the check and triggers the automatic restore.

Idle and CI-waiting workers count as ready without completing a task. Readiness is a **startup** check. It does not prove continuous task progress, and a controller that is running but stuck after startup still passes. If the restore itself is unhealthy, its reason is recorded as `restore_reason` in `updates/history.json`.

An update or rollback with zero enabled projects does not start a service that validation would refuse to run. In that case, the service stays inactive and no readiness is consulted.

## Rollback with `rollback`

`autocontroller rollback` swaps back to the release kept in `rollback/previous/`, under the same drain and health checks. That swap can itself be rolled back.

**Web interface and unit links.** A release without the web unit (any v1.1.x release) has no web service. When a rollback commits to such a release, the web unit is stopped and its unit link and enablement link are removed, so the web interface ends. The runtime unit is retired the same way when the release does not declare it. The GUI's rollback confirmation warns when the kept release is known to lack the web unit; the warning is not shown when that release cannot be read. After such a rollback, manage the controller from the command line on the server (`autocontroller status`, `autocontroller start`, `autocontroller stop`). See "Unit links during a transition" above.

**State on rollback.** A previous release that reads the current `controller.db` (its `SCHEMA_READ_WRITE` includes the database's `user_version`) is a program swap only. The state is kept, and a copy of the current state is taken first, as for an update. A previous release that cannot read it is refused before anything is stopped. The refusal says to rerun with `--restore-state`, or, when the previous release kept no state copy, that `--restore-state` cannot apply.

`autocontroller rollback --restore-state` also puts the previous release's own controller state back, from the copy it kept. It asks for confirmation first, because **everything local since the update is lost**: the controller database, the memory, the managed session history and the config. GitHub-side effects (issues, pull requests, comments and labels) are not undone, and the web login is never restored. The flag is refused before anything is stopped when the previous release kept no complete copy. If the restored release fails its health check, the state the rollback replaced is put back from the copy taken before it.

The web GUI's Releases page can start an update or a rollback too (AutoController panel). It runs the same command in the
same transient unit, names the exact tag it updates to, and offers the `restore_state` choice only when the previous release
has a complete state copy. The data-loss statement above applies to that choice as it does to the command line. The GUI
does not run `--recover`.

`--restore-state` applies to `rollback` only; it does not apply to `--recover`. It needs a state copy taken by this release's code: a previous release whose record has no copy is refused, as above.

**Compatibility.** A rollback to a release that predates `state/ready.json` cannot pass the readiness check. It times out, the current release is restored, and the reason is named. Reinstall that release instead. An update started from a pre-readiness install is verified by that install's older lifecycle, which does not require readiness.

## Interrupted operations and `--recover`

- **Interrupted transition (`updates/transition.json`).** Recover it with `recover` from the extracted release, as described under [Recovering an interrupted update](#recovering-an-interrupted-update). A record in phase `staged` restores `rollback/incoming`, verifies the tree against `MANIFEST.sha256` and the health checks, then removes the record. When `rollback/incoming` holds a complete state copy, that copy is put back with the program files, even when the copy's database schema differs from the live database's (recover reads the copy's own `controller.db` schema, read-only, and gates it against the incoming release, so a copy taken before a migration is restored rather than refused; it refuses before any stop when that schema disagrees with the snapshot record, or when the copy's database cannot be read). A flagged snapshot whose copy is missing or incomplete is refused before any stop: recover keeps `rollback/incoming` and the record, names the copy path, and says nothing was stopped or changed; after the copy is repaired or the snapshot is inspected, rerun recover. An unreadable `SNAPSHOT.json` is refused the same way. A bare `rollback/incoming` with no transition record is program files only: its state is never restored. `recover` refuses before any stop while an apply or onboarding run is loaded, as `update` and `rollback` do. A record in phase `committing` finishes the rename, verifies only if the service was active, then removes the record. It never restores state: the state that the committed transition produced is kept. Recovery is idempotent. If the check fails, the service stays stopped (or is stopped again) and the record is kept. `--install-root` applies only with `--recover`.
- **Leftover v1.0.0 `rollback/incoming` with no record.** This is the state an interrupted v1.0.0 updater leaves. Recover it with the same route, using the extracted release that the interrupted update was installing (see below).
- **Leftover v1.0.0 `rollback/swap`.** `update`, `rollback` and `doctor` refuse it. Resolve it with the installed v1.0.0 release's `rollback --recover` before updating or rolling back. This is the one case that uses the installed command.
- **Leftover v1.0.0 `rollback/previous.old`.** `rollback --recover` deletes it. `doctor` warns until then.
- **Pending legacy V1.1 retirement (`state/legacy-retire.request`).** An update from a release older than V2 with `--retire-legacy-sessions` leaves this file until the V2 controller has processed every named project. It is removed early only when a failed, interrupted or rolled-back transition leaves a release older than V2 installed. Otherwise it stays until the controller has processed it. `status` and `doctor` show it while it exists. See [Pending V1.1 work](#release-updates-with-update).
- **Stale drain request.** A `state/drain.request` file with no update holding `lifecycle.lock` is ignored by the controller. `doctor` reports it as a failure. Confirm that no update is running, then remove the file with the `rm` command that `doctor` prints.

### Recovering an interrupted update

Use the extracted, verified archive of the newer of the two releases named in `updates/transition.json`. For an update that is the release being installed. For a rollback it is the release being left. Then run its `onboarding.py` against the install:

```sh
python3 <extracted-release>/onboarding.py update --recover --install-root ~/scripts/autocontroller
```

Do not use an older release's tree, and do not use the installed command (`autocontroller`) for this. An older release's recovery knows nothing about state copies, unit links or the legacy-retirement request, and it removes `rollback/incoming`, which holds the state copy. The installed command also runs the installed `onboarding.py`, which may already be the file that the interrupted update replaced, so it can fail before the recovery starts.

The install may hold program files from both releases after an interrupted copy, and its `VERSION` may name either one. Do not infer the state from `VERSION`; `recover` reads the record and the snapshot. `--install-root` names the install to recover. `recover` changes only that install, not the directory the command runs from. Without `--yes` it asks for confirmation. No state file is edited by hand.

Running the route a second time finds nothing to recover and changes nothing. The web GUI's recovery hint names this route and never runs it.

## Draining

Several operations drain workers first: `rollback` (and `rollback --recover`), `update --recover`, `remove` and `uninstall`. Each takes `--drain-timeout SECONDS` (default 3600), which is how long it waits for workers to park. This is separate from the `drain_timeout_seconds` config key, which controls how long a worker waits for its own agent process group after the session exits. See [CONFIGURATION.md](CONFIGURATION.md).

Plain `update` and `apply` do not drain (#338). They stop the controller at once, so a running session is interrupted, its checkpoint and marker are kept, and the restarted controller resumes the same root session (see step 4 of the update procedure). `--drain-timeout` is still accepted by `update` and `apply`, but it has no effect there.

## Removing a repository with `remove`

`autocontroller remove <repo>`:

- deletes that project's entry from `config.json`;
- restarts the service, or disables it when no project remains;
- refuses while that project has an unfinished cycle or a parked task (issue #349), unless `--force` is given.
  With `--delete-local-data`, `--force` drops a parked task, but still refuses an owned task or an unreleased execution.

The checkout, GitHub state and memory are kept. Memory is never deleted by `remove`.

### `--force` and the owned session (#328)

`--force` removes a project even while it has an unfinished task or an unreleased execution. The removal is not allowed to leave that session to resume after the next runtime start. After the service has drained and the controller unit is stopped, and before the managed runtime is stopped, `remove` runs the wrapper's `--interrupt-owned` for the project. It runs only when the project's pending marker exists after the drain (a marker that appears during the drain counts). Without a marker nothing is called, and the runtime does not have to be running.

- If the interrupt is confirmed, the removal continues as described above.
- If it cannot be confirmed (a nonzero exit, the 90-second bound, or a `controller.db` that exists but cannot be read), nothing changes: `config.json`, the checkout, the state rows and the marker are kept, and the runtime is not stopped. A service that was active is started again. For an interrupt that was not confirmed, the error asks you to make sure the service is running (`autocontroller start`), then retry. An unreadable `controller.db` is reported as unreadable, with nothing changed.
- `remove` never starts the runtime and waits for it.

Without `--force`, a marker that appears during the drain refuses the removal and nothing is interrupted. With `--force --delete-local-data` nothing is interrupted either: the post-drain re-check refuses any in-flight marker (and an unreadable `controller.db`) with nothing changed, so the owned session is left for you to end first.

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
- stops and disables the managed runtime service (`autocontroller-runtime.service`), when its link points into the install;
- removes the unit and CLI links and the program files.

It keeps `config.json`, `state/` and the checkouts under `~/repositories`.

`--purge` also deletes `config.json` and `state/`. The command asks you to type `purge`, and `--yes` does not skip that prompt. Checkouts under `~/repositories` are never deleted.

To reinstall: run `bash install.sh` from a checkout, then `autocontroller add`.

## Self-update and agent refusal

The controller never updates itself, and lifecycle commands refuse to run inside an agent session. See [SECURITY.md](SECURITY.md#what-the-controller-guards-logical-guards).

## Source installs

For `--install-only` from a source checkout, see [INSTALLATION.md](INSTALLATION.md#install-updates-from-a-source-checkout).

## Logs and retention

- Service logs: `autocontroller logs`, which follows the user journal.
- Per-project cycle logs are kept under the installed controller's state. They are pruned by `log_keep_days`, `log_keep_count` and `log_max_bytes`. See [CONFIGURATION.md](CONFIGURATION.md).
- An agent session that exceeds `cycle_timeout_seconds` gets SIGTERM for its process group, then SIGKILL after 30 seconds. If the controller later finds the owned execution still pending with its guard gone (after a kill, a restart or a host reboot), the same budget applies from the attempt's start; on expiry it interrupts and retires that root, then retries the task with backoff. An unverified interrupt or retirement keeps the checkpoint and marker and is retried later, with no new work started. A model request that stays silent past OpenCode's native inactivity threshold (see `ARCHITECTURE.md` model stall recovery, issue #162) is recovered the same way and is recorded as `model request <id> in <session> idle <n>s over <transport> threshold <t>s; owned root stopped and retired` in the task's retry reason, with one `model-stall` journal notice. The 4 h budget still applies. The first timeout of a task is recovered in the same root; if that recovery also times out, the next retry verifies the old root inactive (interrupting it if needed; the checkout and checkpoint are kept) and starts a fresh root for the same task. Likewise, after two consecutive same-root recovery runs of one task and phase leave the HEAD and `git status` unchanged, the third admission replaces the root the same way; the count is kept in the `task_recovery` table of `state/controller.db` across restarts and resets on any change of those facts.

## Checking state

Use `autocontroller status` and `autocontroller doctor` as described in [USAGE.md](USAGE.md#commands). For one project, run `autocontroller status <project>` or `autocontroller doctor <project>`; these are read-only. The state reads the runtime's active-session list, and the guard process is checked through `/proc`; neither signals a process.

## Recovering a project with `recover`

`autocontroller recover <project>` submits one request for the project's unfinished work. It does not change sessions or the database itself. The running controller alone acts on it, on the project's worker, before any new work starts there. The command waits up to 60 seconds for the outcome and otherwise tells you to check `autocontroller status <project>`.

On a verified run the controller:

1. Stops the project's guard process group if it is still alive (SIGTERM, then SIGKILL). It signals the group only after checking that the process leads its own group and runs with this project's name and checkout directory; otherwise it fails closed.
2. Runs the wrapper's `--interrupt-owned` and requires success, then retires the old root with `--retire-timed-out-root`. A root that never started a turn is cleared with the wrapper's `--clear-unstarted` instead.
3. Keeps the checkpoint, checkout, PR and review and CI evidence, and resumes the same task with a fresh root. It clears only that task's retry entry and the local worker backoff.

Limits:

- It fails closed. If the stop, the interrupt or the retirement cannot be verified, it records `failed`, keeps the checkpoint and marker, and leaves backoff untouched.
- It is refused for disabled projects and for projects with no unfinished work. A request bound to a task that has since changed is rejected with no action.
- It covers every owned task kind: `selection` (a stuck selection run), `issue`, `renovate` and `maintenance`. An execution with no owned task, such as release coordination, is not covered: `recover` refuses it, and it is not stopped by this command.
- If the work already settled (the wrapper reports the execution complete), nothing is interrupted or retired. The local task retry and worker backoff are cleared so reconciliation runs without waiting for them; the checkpoint and marker are left to reconciliation.
- It is processed only by a running controller and not during a drain. A request made during a drain waits until the drain ends.
- It does not bypass the shared AI availability check, GitHub cooldowns, a live drain, an unsafe process group, a pending memory interrupt, CI or review evidence, or the release gates. The outcome message says when one of these still blocks development.
- Only one request can be pending per project. The mailbox is `state/projects/<name>/recovery.request` (written by `recover`, consumed by the controller) and `state/projects/<name>/recovery.result` (written by the controller with the nonce, status `in-progress`, `completed`, `failed` or `rejected`, a message and a time). Both are private (0600) files; a symlink is refused.

## Memory and the daily startup

Memory is mandatory. If Engram becomes unusable, development stops and checkpoints are preserved. No separate backup job is installed. An update or rollback keeps one copy of the controller state with the previous release, for `rollback --restore-state` (see [Rollback](#rollback-with-rollback)). It is not a backup: the next update replaces it. See [MEMORY.md](MEMORY.md).

## Startup config changes

After a config change, restart the service as described in [USAGE.md](USAGE.md#configuration-changes).
