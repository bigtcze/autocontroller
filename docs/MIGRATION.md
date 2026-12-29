# Migrating to V2

This page is for the operator who upgrades an installed AutoController from a v1.x release to V2. It covers what
changes, what you must do yourself, and how to check the result. The steps to go back are in
[OPERATIONS.md](OPERATIONS.md#rollback-with-rollback); this page does not repeat them.

## Before you start

- **Your installed release must be v1.1.x.** Update a v1.0.x install first with `autocontroller update --tag v1.1.1`.
  Name the tag: without it the command picks the latest release. An update from v1.0.x straight to V2 is refused before
  anything is stopped.
- **Your Engram must not be newer than the one V2 pins.** v1.1.x installs the latest Engram by itself, so it can be ahead
  of the V2 release. The update then refuses before anything is stopped and names both versions. Use a V2 release that
  pins that Engram version or a newer one. The pin is in the release's `runtime.lock.json`.
- **Stop your personal OpenCode sessions.** A v1.1.x controller runs each task in your personal OpenCode. V2 cannot
  see or stop those sessions. The update refuses while a pending task exists, and the refusal says a session may still
  be running after its controller stops, so stop it in your personal OpenCode first. See [OPERATIONS.md](OPERATIONS.md#release-updates-with-update) for the pending-work rules.

## Install python3-venv first

V2 builds its web service venv with `python3 -m venv`. On Debian and Ubuntu that module is a separate package, and
v1.1.x's installer does not install it. Before you run the update, install it:

```sh
sudo apt-get install python3-venv
```

Without it the update refuses before anything is stopped, with `web venv build failed: ...; nothing changed`. Your
install is unchanged in that case; install the package and run the update again.

## The update command

Start the update from the V2 release, not with the installed `autocontroller` command. The v1.1.x command refuses every
V2 release, and it does not know the options below. Download, check and extract the V2 archive as described in
[INSTALLATION.md](INSTALLATION.md#install-from-a-published-release-recommended), but do not run `install.sh`. Then run:

```sh
python3 <extracted-release>/onboarding.py update --install-root ~/scripts/autocontroller
```

`--install-root` names your installed controller directory. The command downloads and checks the release again before it
changes anything. It installs the latest stable release; add `--tag vX.Y.Z` to choose the one you extracted. If a v1.1.x task is still pending, the update refuses, changes nothing,
and names the project. Add `--retire-legacy-sessions` to confirm that those personal sessions are stopped; the update
then goes ahead. Its result states that the personal OpenCode session history of those projects is not migrated.

When an update moves a v1.x install to V2, its result includes a short migration section. Read it: it lists what is
kept and what is not migrated.

## What is kept

- Your projects and their settings.
- The checkpoint of each project's task.
- Project memory.

## What is converted

- **Role models and variants.** At the first start of V2, the controller reads the Oh My OpenCode Slim config
  `oh-my-opencode-slim.json` from `$XDG_CONFIG_HOME/opencode/` (or `~/.config/opencode/` when that variable is unset)
  and imports the model and variant of each native role into `state/controller.db`. This happens once, and only when
  that file is readable. A role whose model is not a valid `provider/model` is skipped. A missing or unreadable file
  imports nothing, and the start continues. The import is part of the schema upgrade from 1: if the start fails before
  the upgrade commits, nothing is imported and the database stays at schema 1, so the next start imports the roles.

**Startup order (#301).** The upgrade installs the V2 files and leaves `controller.db` at its old schema until the
controller first starts. Until then the database is a **pending migration**, not a corrupt one:

- `autocontroller status`, `autocontroller doctor` and the web console read it without migrating it. They report the
  state as `pending_migration` for every schema older than this release, and print `autocontroller start` as the next
  step. A schema the readers can still read shows its data, so your projects list with their real states; a schema
  too old to read shows them as `unknown`. They never report "unreadable" or "corrupt" for this, and they never return
  an error for it.
- `autocontroller start` starts the runtime, then the controller. The controller's locked activation performs the
  schema migration, and then the views read normal state. Only an upgrade from schema 1 also imports the roles, once,
  in the same transaction as that upgrade.
  The update takes the rollback snapshot before it installs, not at activation. No other command migrates the database.
- If the locked activation raises an error during the migration, the controller exits 70 (its fatal path, with no
  readiness and no workers), systemd retries it, and the database stays pending. An upgrade from schema 1 is one
  transaction, so a failure rolls it back to schema 1. An upgrade from schema 2 or later commits each migration step on
  its own, so a failure leaves the last committed schema, still pending and not fully migrated. A failure before activation starts
  (for example the storage check) exits 2 instead; the web console shows the same failed-start error for either exit,
  because it reflects the unit state, not the exit code. The error says the controller failed to start and the database
  has not been migrated, with the Logs page and `journalctl --user -u autocontroller.service` as the places to look.
  Fix the cause, then run `autocontroller start` again.
- While the database is pending, agent role and model catalog changes are refused. Provider and other settings still
  save.
- The migration does not fill the model catalog. After `autocontroller start` migrates the database, refresh the catalog
  once on the Models page (or with the models refresh route), because only a refresh reads the runtime's models. From
  schema 1 to 3 there is no stored catalog, so the Models and AI Agents pages show it as empty until that refresh. From
  schema 4 to 7 the stored catalog stays readable, and a refresh updates it.
- A stopped upgraded install stays stopped after the upgrade, and it runs no workers for the web console. Only the
  start migrates it.

## What you must do by hand

1. **Assign a model to every native role that has none.** The five roles are `orchestrator`, `fixer`, `oracle`,
   `designer` and `explorer`. A role with no model and no default model cannot run. Assign each one from a normal
   terminal:

   ```sh
   autocontroller roles set orchestrator provider/model
   ```

   Use `autocontroller roles list` to see the roles. You can instead set one default `model` in the managed
   OpenCode configuration (`state/runtime/config/opencode.json`), which covers every role without its own model.

   Until every role has a model, paid work pauses. Nothing is started: the controller refuses the run with exit
   status 76 before any marker, session or model request. The pause is not a failure: no retry is counted and no
   failure is recorded. The controller logs one notice per hour, naming the roles without a model. Release AI calls
   (the decision, version and release notes) pause the same way. Deterministic release work continues.

   Assign the models, then restart the runtime straight away:

   ```sh
   systemctl --user restart autocontroller-runtime.service
   ```

   The OpenCode server serves the agent definitions it was started with, and each paid run checks that those served
   models match the role rows. Restarting the runtime makes the served definitions match the assignment, and paid work
   then resumes on a later controller cycle.

   If you skip the restart, the first paid run after the assignment is refused by that check, not paused. The
   wrapper exits with status 78 (not 76), which the controller counts as a failed attempt. Each further attempt waits
   longer, up to `retry_max_seconds` in `config.json` (default 14400 seconds). Restarting the runtime then lets the
   next attempt pass. The release AI calls (the decision, version and release notes) run their own `opencode run
   --standalone` with an inline configuration, and pass the model on each call, so they do not need the restart.
2. **Sign in to your AI providers again.** Provider sign-in is not migrated. Configure each provider in the web setup
   or the management interface.
3. **Add your personal MCP servers again** if you use any. They are not migrated.
4. **Finish the web setup** if this install has no admin yet. The one-time setup token is in
   `state/web/setup-token`. Read that file on the host; the update never prints its value.

Your personal OpenCode and Oh My OpenCode configuration was not changed. You can keep it or remove it when you no
longer need it.

## What is not migrated

- **Provider sign-in.**
- **Personal MCP servers.**
- **OpenCode session history.** The sessions you ran in your personal OpenCode stay there and are not imported.

## How to check the result

- Run `autocontroller status`. It shows each project's phase and state. If any native role still has no model, one
  line names those roles and the `roles set` command to fix them. A line that says `native agents: unknown` means
  the controller could not read its configuration or database; check the install directory and the log.
- Run `autocontroller roles list` and confirm that every role you use has a model.

## If the update is interrupted

If the update stops partway (a crash, a power loss, or a killed process), `status` shows `transition: awaiting
commit/recovery`. Do not start another update. Recover it from the extracted, verified archive of the release that
the update was installing (the newer release named in `updates/transition.json`), as described in
[OPERATIONS.md](OPERATIONS.md#recovering-an-interrupted-update):

```sh
python3 <extracted-release>/onboarding.py update --recover --install-root ~/scripts/autocontroller
```

Do not use the installed `autocontroller` command for this recovery. The install may hold files from both releases.

## How to go back

To return to the v1.1.x release, follow
[OPERATIONS.md, Rollback with `rollback`](OPERATIONS.md#rollback-with-rollback). Read that section before you roll
back: `rollback --restore-state` discards everything local since the update.
