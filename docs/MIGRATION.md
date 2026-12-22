# Migrating to V2

This page is for the operator who upgrades an installed AutoController from a v1.x release to V2. It covers what
changes, what you must do yourself, and how to check the result. The steps to go back are in
[OPERATIONS.md](OPERATIONS.md#rollback-with-rollback); this page does not repeat them.

## Before you start

- **Your installed release must be v1.1.x.** A v1.0.x install must first be updated to v1.1.x. An update from v1.0.x
  straight to V2 is refused before anything is stopped, and the refusal names the release to go through first.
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

```sh
autocontroller update --install-root DIR
```

`DIR` is your installed controller directory. If a v1.1.x task is still pending, the update refuses, changes nothing,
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
  imports nothing, and the start continues.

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
