# Web management service

The web service is an optional local HTTP API and panel for the installed controller: status, project diagnostics,
recovery requests, logs, Engram and runtime status, settings, agent role models, and a session-boundary `apply`.
It is a separate unit (`autocontroller-web.service`) and is independent of the controller and runtime units. The
service serves the built web GUI from `web/dist` under the install root, same-origin with the API, when
`web/dist/index.html` is present; otherwise `/` returns a not-installed page. The API is the supported interface; the GUI is a
thin client over it.

## The GUI

The GUI is a React + TypeScript single-page app in `web/` (Mantine, TanStack Query, React Router, i18next). It has a
login and first-run setup screen, a password change, and an authenticated shell with thirteen sections in a
collapsible, keyboard-accessible sidebar, grouped by task: Work (Overview, Projects, Sessions, Releases), Configuration
(AI Agents, AI Providers, Models, MCP Servers, Settings, Setup) and Diagnostics (Logs, Memory, Troubleshooting). Light,
dark and system colour schemes are available. **Overview** shows real controller, runtime, web and project state from
the management API, in this order: a notice when services are not healthy (it names each one with its state and links
to Troubleshooting and Logs; inside an Apply restart's server wait, a controller or runtime unit that is stopped, stopping or
not yet healthy, and Engram unless it failed, are expected downtime and not listed, while a failed unit, a unit in a crash
loop (auto-restart) and a failed Engram are always listed; an Apply restart that is still starting is a waiting line
instead; an unknown Engram with no health record and an inactive controller are not listed on a fresh install with no
projects, or while the project list is still loading; a cleanly stopped Engram is not listed; a unit starting with an
ordinary start is not listed); **Needs attention**, where the rows that need a person (a release waiting for approval,
with a link to Releases, and a project waiting for input) come first in project order, then failed or danger states,
then other attention, each with its Issue or PR link; an enabled project whose release awaits approval always has its
approval row, whatever its live activity, unless a release-approval wait already shows it; **Current work**, with the
projects that are working now, or a plain "No project is working right now" (or "No other project is working right now"
when an item in Needs attention is itself work, such as a blocked merge or a repair, and "Current work is not known for
every project." when an enabled project's work cannot be read); **Other projects**, one compact line each; and a system strip with
Controller, Runtime, Web service and Engram memory health, the versions, and a link to Troubleshooting. A background
wait that needs attention is its own row. Quiet background waits are listed by label on the project's row. Overview
rows show no repository line and no pause buttons, and a project's release phase and tag show once. A project's state
(Recovering, Recovery failed, Unverified, Disabled) is shown beside its activity whenever it adds to it. A project that
does not report its activity is never shown as idle. If the projects read fails, the project sections show its error,
not earlier rows. A failed status read does not hide the project rows, which still render from the projects read; only
the system strip and the services notice are affected. The system strip shows Controller and Runtime health badges
(`Healthy`, `Unhealthy` or `Unknown`; only Healthy has a green dot) once the unit is active, and the unit state
otherwise. Below the strip: a notice when the runtime restarted automatically in the last 24 hours (time in the
browser's locale), and read errors with Retry. Engram problems appear in the services notice at the top. On phones,
Escape closes the navigation menu. **AI Providers** lists the runtime's providers (connected first, searchable, with a
connected-only filter) and connects them with an API key or a sign-in, adds custom providers, and offers advanced JSON;
see "AI Providers" below. Controller, runtime, web and project states come from the status snapshot: they update from
the live event stream when it is delivering. Overview, Projects and Project detail also poll the status and project
list every 15 seconds, including while the stream is open but silent. Engram state polls every 15 seconds. The project
list (names and repositories) polls every 15 seconds on Overview, Projects and Project detail, and loads once per page
view elsewhere. The runtime version loads once per page view and does not poll; Overview's Refresh reloads it. A failed
status read shows an error with Retry, never a healthy badge, and a failed refresh shows the error rather than the last
good values.

**Pending database (#301).** `GET status` carries `database.state`: `normal`, `pending_migration` (controller.db's
`user_version` is below this release's schema, after an upgrade that has not been started yet), `absent` (not
activated), or `unreadable`. `pending_migration` is reported for every older schema, including one the readers can still
read; the views show the data that schema allows. While it is `pending_migration`, every signed-in page shows one notice
(`app.pendingMigration`) that names `autocontroller start`. The notice says which writes are refused: agent role and
model catalog changes, which need the migrated database. Provider and other settings writes still save, because they do
not use controller.db. On the AI Agents page, a pending database with no stored role shows the pending text in place of
the five roles, so the roles are not shown as unassigned and cannot be edited. The page never says to connect a provider
or refresh the catalog for that case. On the Models page, an empty catalog on a pending database shows the pending text
and never offers the refresh. A pending database that the readers can still read (schema 3 to 7) keeps its stored roles
and catalog visible. When the controller unit has failed to start (`controller.unit` is `failed`, or `activating` with
`sub` `auto-restart`), the page shows an error notice instead (`app.migrationFailed`). That notice says the controller
failed to start and the database has not been migrated. It does not claim the migration itself failed, because the unit
state alone does not show that. It names the Logs page and `journalctl --user -u autocontroller.service` as where to look.

When the database leaves `pending_migration` (the controller's activation migrated it), the console refetches every
loaded view once, so no page stays empty or unknown until a reload. The activation restarts the runtime, so the
runtime-backed reads that can answer 503 while it starts (the provider list and the Overview runtime version) poll every
15 seconds while they answer `runtime_unavailable` or `runtime_not_ready`, and stop on the first success. The project list lists the configured projects:
with their real states on a readable older schema, and with state `unknown` on a schema the readers cannot read. It is
never a 500 and never silently empty.
Project states use one shared badge with its detail, so Overview, Projects, Project detail and Troubleshooting read the same.
Routine states (healthy, idle, stopped) are a dot and text; current work, states that need attention and failures are a
tinted label with an icon. A value the GUI does not know is shown as the backend sent it. The current task's phase is
shown as readable text in the same way, and a UTC time in a project state's detail is shown as the browser's local time.
**Models**, **AI Agents**, **MCP Servers**, **Projects**, **Project detail**,
**Releases** and **Settings** are described below. **Sessions**, **Logs**, **Memory** and **Troubleshooting** are described in their own sections below; no data is invented. Ordinary users never see raw JSON, package names or CLI syntax. The reusable schema-validated
JSON editor is a component for later settings screens.

Build (developers and CI, not the controller at runtime):

```sh
mise run web          # npm ci from package-lock.json, npm ls --all (installed tree matches manifests), API type drift check, TypeScript check, Vitest, production build
cd web && npm run build   # after an npm ci, builds web/dist only
```

### API contract and generated types

The management API's OpenAPI document is committed at `web/openapi.json`, and the TypeScript types the web client
uses are generated from it into `web/src/api/schema.d.ts`. Both are generated files; do not edit them by hand.

- The FastAPI models in `web_app.py` (`*Out` classes, `ErrorOut`) define the contract. Every route declares its
  response model and the error statuses it can return through `responses=`.
- `mise run api` exports the document (`scripts/export-openapi.py`, run with the web venv, no service started) and
  regenerates `schema.d.ts`. Run it after any change to a route or response model, and commit both generated files.
- `mise run web` runs `npm run api:check` first. It fails when the committed schema is stale (the schema is compared
  with a fresh export in `tests/test_web_service.py`, and `openapi-typescript --check` fails when `schema.d.ts` does
  not match `web/openapi.json`).
- The generator lives in the npm workspace `web/tools/openapi`. It pins its own TypeScript 5.9.3, because
  openapi-typescript 7.x requires TypeScript 5 at runtime, while the app itself uses TypeScript 7; `renovate.json` keeps
  that workspace's TypeScript on 5.x. The generator is a dev-only dependency and is not used at runtime.
- The export is deterministic: sorted keys, fixed title and version (`AutoController management API`, `1`), and no
  temporary paths, tokens or configuration values. The schema stays behind the session like every other `/api/v1` route.
- The client (`web/src/api/client.ts`) wraps `openapi-fetch` (pinned 0.17.0). It keeps the same-origin credentials,
  `cache: 'no-store'`, the 15 s timeout merged with the caller's signal, the `X-CSRF-Token` header on non-safe methods,
  `ApiError` (status, code, detail, retryAfter) and `NetworkError`. The response types are aliases of the generated
  components, so no DTO is written by hand.
- The live `status` SSE stream (`/api/v1/events`) is not a request/response call. It keeps its own EventSource
  transport in `OverviewPage`, and its payload is typed with the generated `StatusOut`.
- Response models carry extra keys on purpose (`extra='allow'`): a field a model does not name is still returned.
  Open documents (diagnostics, the apply record, the recovery result, the settings `config`) are typed `dict[str, Any]`.
  Every 422 is the standard `ErrorOut`. A body or path field that fails validation answers `invalid_request` with the
  field names only (`detail` lists them, for example `invalid request field: key`); the submitted value is never echoed,
  so a mistyped secret cannot come back in a response. FastAPI's own `HTTPValidationError` is removed from the schema.
- Browser baseline: the client uses `AbortSignal.any` to merge the request timeout with the caller's signal. That needs
  Chrome 116, Firefox 124 or Safari 17.4 or later. Older browsers are not supported by the web GUI.

Node is pinned in `mise.toml` for this purpose only. The release output is static files in `web/dist`; Node and npm are
never a runtime dependency of the controller or the web service. Fonts (Inter, JetBrains Mono, both SIL OFL 1.1) are
self-hosted from `@fontsource` packages and bundled into `web/dist`.

Packaging: each release archive carries the compiled GUI as `web/dist/` (built once by `release.yml` with the
mise-pinned Node, see [RELEASE_QUALITY](../.agents/RELEASE_QUALITY.md)), and `install.sh` installs it from the archive.
An installed controller serves `web/dist` when it is present under the install root. A source checkout has no
`web/dist` until `npm run build` runs, so its installed controller shows the not-installed page.

Content Security Policy: `default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'`.
Scripts are limited to same-origin files (no inline scripts, no `eval`, which is why the colour scheme is applied by the
static `color-scheme.js` file). `style-src 'self' 'unsafe-inline'` is the one relaxation, needed because Mantine injects
`<style>` elements and `style` attributes at runtime. Nothing is loaded from a remote origin, so the GUI works offline.

### AI Providers page

The page lists the providers the pinned runtime reports (`GET /api/v1/providers`). Connected providers come first, then
those that need a sign-in again, then configured ones; a search box and a "Connected only" filter narrow the list. A
provider is shown as connected only when it has a usable connection: a connection the runtime reports as `needs_auth`
shows "Needs sign-in" with the runtime's message and a hint to sign in again with a method below (an http or https link
from the runtime is offered; any other link is not rendered). A runtime that is down or still loading shows a retryable
error, not an empty list.

- **Connect with an API key.** The key is sent once to the runtime's credential store and the field is cleared on every
  outcome. The page never shows a stored key. Form fields the provider asks for (text, select, yes/no) are shown; a
  field of another type blocks submission with a note.
- **Sign in (OAuth) and external sign-ins.** The page shows the sign-in link (opened in a new tab) and the runtime's
  instructions, and checks the attempt about every 2 seconds. The checks stop when the attempt finishes, when the
  expiry the runtime gives passes (or 15 minutes after the start when it gives none), or when a check fails; a failed
  check shows the error with Retry and Cancel. An expired attempt shows an expired message and starts again from the
  sign-in button. When the runtime asks for it, paste the code or the full redirect URL to finish; the code stays in the
  field until the runtime answers, so a rejected code can be corrected. A device flow's code is part of the
  instructions. Success is shown only once the runtime reports it.
- **Environment variables** are shown as information only ("set NAME in the runtime environment"); this console cannot
  change them, and command sign-ins are not offered.
- **Disconnect** asks for confirmation. Environment connections cannot be removed here.
- **Custom providers.** An OpenAI- or Anthropic-compatible endpoint with a name, an editable slug id, an endpoint URL,
  model ids and an optional API key. The configuration is saved first; the key is stored after it, and a failed key
  step is reported as a partial failure, and the typed key is not kept. Model discovery is offered only for saved
  OpenAI-compatible providers (not for a provider still being created, and not for Anthropic ones); Anthropic model ids
  are entered by hand. When the runtime reports that it did not reload, the page says the change takes effect on restart
  or reload. After a new provider is saved, the page selects it, so a further save edits it rather than creating another.
- **Known providers** accept only an endpoint override. A change that would send stored credentials to another endpoint
  is refused with `credentials_would_move` (409) until you confirm it explicitly. Only that code offers the
  confirmation; any other refusal (for example `refused`, still referenced by a role) is shown as an error with no
  confirmation. The confirmation resends without the typed key, and the page says the key was not stored so it can be
  entered again.
- **Advanced JSON** (under "Advanced JSON") edits the provider configuration directly. Stored secrets are hidden and
  kept on save. A save that conflicts with a newer configuration (409) reloads the document from the runtime and asks
  you to review it and save again; your unsaved text is replaced by the current one. The editor is for the signed-in
  administrator only (the console has one administrator, so any signed-in session). Its values can hold `{env:NAME}`
  and `{file:PATH}` references, which the runtime resolves on the host, so a reference can read a host environment
  variable or file. Every `baseURL`, at provider and model level, has its userinfo, query and fragment masked on every
  read (`********@`, `?********`, `#********`), and an entry whose endpoint holds one is read-only in advanced JSON.
  Secrets in a URL path or `;params`, and header values under a name that is not credential-like, cannot be detected:
  put a key in the key field or under a credential-named header instead. To change such an entry, re-point it with a new
  endpoint in the provider form and confirm `keep_credentials`, or edit the file directly.

### MCP Servers page

The page lists the MCP servers in the managed config (`GET /api/v1/mcp`) with the runtime's own status, and edits them.
A fresh install has three remote defaults, **Exa** (`exa`), **Context7** (`context7`) and **Grep.app** (`gh_grep`), marked **Default**.
An existing managed config is never rewritten, so a config from an earlier release does not gain `gh_grep` by itself: add it on this page with the name `gh_grep` and the URL `https://mcp.grep.app`.

- **List.** Each server shows its type (local or remote), its status (Connected, Pending, Disabled, Failed, Needs sign-in,
  or Unknown when the runtime reports none) and the runtime's error text for a failed server. A runtime that is down
  shows a warning and still lists the configuration. Legacy flat `mcp.<name>` entries are marked **Legacy**, are read
  only, and are edited in advanced JSON. Refresh reloads the list.
- **Enable switch.** Each native server has a switch. It writes the server's displayed entry with `disabled` flipped, so
  masked values come back as placeholders and the server restores the stored values.
- **Add and edit.** A new name is 1 to 63 characters of a-z, 0-9, hyphens and underscores, starting with a letter or digit; `task` and `ast_grep` are reserved. A local server takes
  its command one argument per line (no shell: a line is never split on spaces or quotes) and environment variables as
  key/value rows. A remote server takes its URL and header rows, a timeout in milliseconds (optional), and a "use OAuth
  sign-in" switch. OAuth is automatic unless turned off: a server with no `oauth` key keeps it absent, and the runtime
  then detects OAuth on its own. Only `oauth: false` turns it off, so the switch writes that value when it is off.
  Code mode is on by default. Keys the form does not show (for example `protocol`, `pool`, `cwd`, `identity`, or an
  OAuth object set in advanced JSON) are kept on save. Every header and environment value shows only as the
  placeholder, whatever its name (`X-Custom-Pat` and `GITHUB_PAT` included), never as the real value.
- **Exa and Context7 key (optional).** Both servers work without a key, with rate limits. Grep.app (`gh_grep`) has no key and
  no key field. For `exa` the key is sent in
  the `x-api-key` header; for `context7` it is sent as `Authorization: Bearer <key>`. The key is stored in the private
  managed config. The page never shows it again: it says a key is stored and leaves the field empty. Typing a new key
  replaces it; **Remove key** deletes the header when you save.
- **Delete** removes a native server after confirmation. Legacy entries cannot be deleted here.
- **Tools and test.** **Show tools** lists the tools one connected server exposes, with the `<server>_` prefix removed
  from each name (the full name is the tooltip). A server that is not connected lists none. **Test** connects an enabled
  server now and shows the resulting status and error; it is disabled for a disabled server.
- **Sign-in (remote servers that need one).** A server whose status is "Needs sign-in" and that has an integration
  opens the same sign-in panel as AI Providers. The provider detail route accepts the MCP integration id, which the
  provider list hides. Whether the runtime offers an OAuth method for each MCP integration is not verified offline; if it
  does not, the page says sign-in is not available here and points to the advanced JSON.
- **Advanced JSON** edits the whole `mcp` object, including legacy entries, through `GET`/`PUT mcp-config`. It uses the
  same revision check as AI Providers: a save from an outdated view (409) reloads the document and asks you to review it.
- **A server is connected on its own. An agent can use a server added while the runtime runs only after a restart.** The
  runtime watches the managed config and connects the server within a few seconds, so the status may show Pending first and
  the list refetches after every write. Until a restart, an agent that calls a newly added server is refused (issue #359; see [SECURITY.md](SECURITY.md)). A server changed or disabled under a name configured at start keeps the grant it had; one removed and added again counts as newly added (measured). An MCP
  edit does not show the Apply bar: the bar asks for Apply only when a pending flag is set, and an MCP change sets none
  (`providers_digest` leaves `mcp` out). To grant a newly added server, run `autocontroller apply` on the command line. It
  restarts the runtime when the runtime is active (a running controller is stopped and started with it). If the runtime is
  stopped, start it with `autocontroller start`. The web page does not offer this restart for an MCP-only change.
- **Opening the page connects servers.** The list and the status reads use the private management location
  (`state/web/mcp`), and the runtime connects every enabled server in that location. Each enabled local server
  therefore gets one extra process there, even if no project uses it. Disabled servers start nothing.
- **A local server runs a command as the controller's account.** The command runs on save, and again at every runtime
  start or reconnect, in every live runtime location (see [SECURITY.md](SECURITY.md) for the web admin access
  boundary). Add a local server only if you would run that command yourself.

### Setup wizard

**Setup** (`/setup`, also in the sidebar) takes a fresh install from the admin password to a running controller. It is a
Mantine stepper; each step renders the page or panel that owns it, so the wizard adds no logic of its own:

1. **GitHub**: the GitHub connection panel. Done when the account has every required scope.
2. **AI providers**: the AI Providers page. Done when at least one provider is offered (configured, or connected).
3. **Models**: the Models page. Done when the catalog has a model of an offered provider.
4. **AI agents**: the AI Agents page. Done when all five roles have a model.
5. **MCP servers** (optional, never blocks): the MCP Servers page. A new install comes with Exa, Context7 and Grep.app; an upgraded install keeps its own list (see "MCP Servers page" above).
6. **First project**: the onboarding form. Until steps 1 to 4 are done, the step shows a message that names the
   incomplete required steps in place of the form. The server still decides: a refusal (409) is shown with its own message.
7. **Finish**: the configured project count, the last onboarding outcome, whether the controller is running, and links
   to Overview and Projects.

The wizard stores nothing. The step it opens is the first incomplete required step, derived from server state on every
load, so an interrupted setup resumes where it stopped without losing settings or creating duplicates. Any step can be
reopened from the stepper. Optional services are not required. The wizard itself makes no AI call; adding the first
project starts the same onboarding as the Projects page, which then runs AI sessions and may incur costs.

A fresh install lands on the wizard after the admin account is created. An install that already has a configured project is
not forced through the earlier steps: the wizard opens on Finish, and the Overview does not show the "Finish setup" card.
This includes a migrated v1.x install that has projects but no web admin yet: it reaches `/setup` only after the admin is
created, and then opens on Finish.

**Fresh-install database (issue #126).** A fresh install has no `state/controller.db` until the controller starts. The first
catalog refresh or role write from the wizard, the GUI or `autocontroller roles set` creates it, through the same atomic
build the controller uses (origin `fresh`). That path refuses while legacy v1 JSON state is present, while an update or
rollback is pending, while `lifecycle.lock` is held (it never waits for the lock), or while WAL/SHM leftovers exist; the
controller then imports or recovers as before. The one-time import of OMO role settings is skipped in that case, because
the database already exists when the controller starts. This is acceptable on a fresh install, where the roles are set
explicitly.

**Runtime reload (issue #126).** The managed runtime reads the five roles only when it starts, and a role write does not
reload it. When onboarding starts while no controller runs and the live runtime serves older roles, it restarts the runtime
once and waits for it to answer, before any repository change. A controller that is running is never restarted by onboarding;
the apply step reloads roles for it.

The stepper is vertical on narrow screens. It works through the same reverse-proxy setup as the rest of the GUI, with the
one-time setup token; no SSH tunnel is needed.

### Models page

The page lists the persisted model catalog (`GET /api/v1/models`, stored in the database and served without the runtime)
for the providers that are offered (configured in the managed config, or connected with a usable connection such as an
API key). The offered-provider list (`GET /api/v1/providers`) needs the running runtime, so with the runtime stopped the
page shows the providers error and no table. Each row shows the context and input/output limits, tool and temperature
support, input and output modalities, reasoning variants, prices per 1M tokens and structured output. A value the runtime
did not report is shown as **Unknown**; no value is guessed or defaulted. A search box (over the model id and name) and a
provider filter narrow the list. The last refresh time is shown.

**Refresh catalog** asks the runtime for the current models. A refresh that finds the runtime stopped or not ready (no
answer, a 5xx, an oversized answer, or a malformed model list) returns `runtime_unavailable` (503). A reachable runtime whose
model list is not loaded yet (a 404 or an empty list) returns `runtime_not_ready` (503). The page says the cached catalog is
still in use for either code, and the stored catalog is left unchanged. An empty catalog explains that and offers the refresh. While the database is `pending_migration`, an empty catalog says the migration is pending instead and offers no refresh, because the refresh is refused until the migration.

**Custom models** of custom providers can be added, edited and removed. Catalog (known-provider) models are read-only;
they come from the runtime. Two modes:

- **Custom model**: an identifier, a name, the context and output limits (and an optional input limit), tool and
  temperature support, input and output modalities, optional prices, and reasoning efforts (OpenAI-compatible providers
  only). The browser checks values before saving as a convenience; the server validates every write again and is the
  authority, so a value the browser accepts can still be refused (422 or 409) with the server's message.
- **Alias of a catalog model**: an identifier and a catalog model to copy metadata from. The source is always chosen
  explicitly; it is never inferred from the identifier.

**Advanced JSON** edits the same model body directly, through the same endpoint and validation. Removing a model asks
for confirmation. A model that a role or the default still uses is refused (409) and the page names the refusal.
Discovery of the model ids an OpenAI-compatible endpoint offers stays on the AI Providers page; it is not repeated here.

### AI Agents page

The page sets the model and reasoning effort for each of the five agent roles: orchestrator, oracle, fixer, designer and
explorer. While the database is `pending_migration` and no role is stored, the page shows the pending text instead of the
roles (see "Pending database" above). Each role is chosen and saved on its own (`PUT /api/v1/roles/{role}`). The model list offers only the models
of offered providers (the same rule as the Models page), grouped by provider and searchable. Reasoning effort offers only the variants of the chosen model; "Default" stores no effort. A model
without variants offers only Default and says so. Like the Models page, it needs the offered-provider list, so with the
runtime stopped it shows the providers error instead of the roles.

A stored model that is no longer in the catalog is shown with a warning and kept as it is; nothing changes until you
choose another model. **Use runtime default** removes the role's setting (`DELETE /api/v1/roles/{role}`). Changes take
effect after Apply, the same as other pending changes. The page sets no default model.

**OMO agent settings (issue #346)** is a section below the roles. It shows the effective configuration of each role, as
the runtime generates it (`omo_config.generated_doc`, the same generator the runtime writes from): the role's model and
variant, whether the model is the role's own or the managed default, temperature, skills and MCP servers. A role with
no MCP override shows "OMO default" in its MCP cell, because the controller copies no list and the effective list is
OMO's to resolve. The controller's `ast_grep` search is offered to every role regardless of that cell. Below the table,
the installed version pair from `runtime.lock.json` (opencode and oh-my-opencode-slim) is shown. The section also has global settings (disabled hooks and disabled skills) and an editor for the allow-listed values:
per-role temperature, skills and MCP servers, and those globals. The editor never offers a model, variant, prompt or permission; those stay with the role rows.

- A saved change is pending until Apply restarts the runtime, the same as a role change. The page shows the pending
  notice while the saved file differs from what the live runtime started with.
- The server is the only validator (`omo_config.validate_operator`). A refused value is shown with its reason and
  nothing is written. A refusal is `invalid_settings` (422).
- A stored role model or variant that is no longer in the catalog is shown with a warning on its row. The stored row is
  never changed by the warning.
- An invalid or unreadable `state/runtime/omo-settings.json` stops the runtime from starting. The section shows the
  reason and hides the editor. **Reset settings file** removes the file (an explicit `DELETE`); then the editor returns
  and a save writes the new values. A symbolic link, directory or FIFO at that path is reported the same way: a save
  never replaces it, and a reset removes it (a symlink or FIFO is unlinked, an empty directory is removed, and a
  non-empty directory is refused, never deleted recursively).
- The editor is not offered until the stored document has loaded: the section shows a loading state, and on a load
  error a **Try again** button. A save or reset echoes the `revision` it read; if the file changed since, the save is a
  409 conflict, nothing is written and the section reloads the stored document.
- A temperature that is not a number in range is refused in the browser with the field named, before anything is sent.
  The server checks every value again.
- A name in `mcps` that is not a configured server is shown as a warning on its role. An empty MCP field inherits OMO's
  default for the role, and clearing a saved field restores that inheritance. A list of `!ast_grep` (or `!*`) is
  refused: the controller's search does not depend on `mcps`, but a deny of the controller's own server is never silent.

Writes take the same gates as a role write: a version transition pending (`409 busy`), a held `lifecycle.lock` or the
onboarding lock (`409 busy`), and an atomic private (0600) write, so concurrent saves never leave a partial file.

### Sessions and session detail

**Sessions** (`/sessions`) lists the agent sessions of the configured projects, read from the AI runtime. Each row shows
the project, the title, the role, the model and variant, the state, the start time, the ticket association, and tokens
and cost. The list shows the ticket only; the pull request is shown on the session detail page. A session the runtime has
not gone idle for is **Active**; a finished session shows its outcome. The busy time is shown as the time it started.
Tokens and cost show only when the runtime reported them; otherwise the row says "Not reported", never zero. A project filter narrows the list, and **Load more** fetches the next page by the runtime's
cursor. A runtime that is down shows "The AI runtime is not reachable"; that is not an empty list.

**Session detail** (`/sessions/{id}`) is a read-only chat view of the session, matching the OpenCode client. A compact
header shows a back link, the parent link when there is one, the title (the project and the activity: an issue or
renovate number, or "Selecting work · Issue #0" for a selection session), the status, the live state, and the role and
model when the runtime reported them (a missing role or model is left out of the header, never shown as "Not reported").
The issue is a link to GitHub when the repository is known; the PR is shown as text. The **Changes (n)** and **Session tree** controls are in the header too. The raw guard title, the
session id, the directory, the association, the model, the tokens and the cost are in a **Details** disclosure, where a
value the runtime did not report reads "Not reported". Each turn has its own **Details** disclosure with its assistant messages' finish codes. The conversation
sits below the header in a centred column whose text measure is 696 px (the column is 732 px with its 18 px sides; on a phone it is full width with 18 px sides). Each turn shows the
user prompt as a right-aligned bubble, then the assistant's steps in order: its text, its reasoning, and its tool calls.
A tool call is one row (for example "Shell" with its command, or "Edit" with its path) that shows "Running" while it
runs and "Failed" or the exit code on failure; the row opens to its input, output, error and diffs, collapsed by default. A shell
row opens to the full command (multi-line, wrapped, copyable, with its shortened marker when the runtime cut it) and then its
output; a shell command with no output is still openable for its command.
A subagent's tool row is titled with the agent's name and links to its child session ("Open subagent session"). A background result (a runtime message that
returns a subagent's output to the parent) is one labelled row, "Background result", whose body opens only when pressed.
Long blocks show their first 24 lines and a **Show all** control; a diff shows its first 48 lines before **Show all**.
A fenced code block in prose is shown in full. Text is shown as Markdown (headings,
lists, quotes, tables, inline and fenced code with a copy button); reasoning is shown as wrapped plain text, with the same
first-lines limit and **Show all**. The renderer uses the `marked` lexer only and builds React
elements from its tokens: it never injects HTML, so raw HTML in a message is shown as text; images are not loaded (their
alt text is shown); and a link keeps only `http`, `https` or `mailto` and opens in a new tab. Code is highlighted for
common languages by a single left-to-right scan per language, in linear time. A part the runtime shortened is marked
in orange: a prompt, reasoning, a message's text, a compaction summary, a shell command or its output, a tool's input,
output or error, a file's patch, and an error message. A tool call that lists more files than it shows says so too ("More
files exist than are shown.").
A reasoning part shows "Thinking…" only while the session is active and it is the last part of a message that is still
unfinished; once text follows it, or the message finishes, or the session is no longer active, it is a normal "Thought"
row (no row when it has no text). **Changes (n)** opens the changed
files in a drawer, and a patch opens when its file is selected; **Session tree** opens the child tree of every role,
nested by parent, in a drawer. The tree is read breadth-first, at most 50 descendants and 5 levels deep, within an
8-second budget; when a cap or the budget is hit, a child's listing fails, or a page of children may hide more, the page
says so: with child rows, the notice is in the tree drawer; with none, it shows on the page beside the tree button. A cycle or repeated id in the runtime's data is shown once. Nothing on these pages starts, stops, or changes a session.

The view opens at the latest activity and follows it while the reader is at the bottom. Scrolling up keeps the
position and shows **Jump to latest**. **Load earlier** reads the previous page of messages (the runtime's cursor), keeping
the reader's place. Messages merge by id, so a message is never shown twice.

Live updates: a Sessions page holds one event stream (`GET sessions/events`). A notice for a session refreshes its
rows, detail and diff, and a notice for a child session also refreshes the open parent's tree. Reads coalesce: a notice
never cancels a read in flight; a notice during a read causes one more read after it. The transcript is refreshed on
its own schedule; after a reconnect it reads the newest page and, when more than a page was missed, older pages until the
held messages are reached (up to 20 pages; past that, the view shows the newest page and **Load earlier** reaches the
rest). When the runtime is unreachable the page says "Live updates paused", reconnects with increasing delays up to 30
seconds, and resyncs all session data when the stream returns. A failed refresh keeps what is on screen and says so.
Closing the page closes the stream. Without a live stream the pages do not refresh by themselves, with two exceptions that
keep working without it: a failed transcript read is retried with a bounded backoff, and a failed detail read with data on
screen is re-read slowly (every 10 seconds), so the warning clears by itself once the runtime answers again.

### Troubleshooting

**Troubleshooting** (`/troubleshooting`) is a read-only status page built from `GET troubleshooting`: the controller
unit (state, substate, restarts), the AI runtime (live or unavailable, with its version or sanitized reason), the web
service unit, Engram, the pinned component versions, pending changes and the last apply, each project's state and
recovery status (the pending request, and the latest recovery result with its outcome and time; a link to the project's
detail page), and the latest error-level log entries (with a link to
Logs). It has no action buttons: it tests, starts, repairs and restarts nothing. Each section has its own error marker
when the server could not read it. Engram shows the current state and the functional probe with its age; a probe older
than its freshness window is marked stale. A failure that was recorded earlier is labelled as historical, with its
timestamp, and is never presented as current. The Engram retry shows "attempt N of M" while a recovery retries, and
"Not retrying" otherwise. The page refreshes every 15 seconds.

### Logs

**Logs** (`/logs`) shows controller, runtime, web and Engram entries, newest first. Filters: sources, project,
minimum severity, and since/until times typed as local `2026-12-19 08:00` (the page sends epoch seconds; relative times are refused). **Load older** fetches the
page before the oldest row the walk examined (the response's `older`). **Follow live** polls every 4 seconds from the response's `newest` (the newest row examined, so a stretch of non-matching rows still moves it) and prepends the matches; while a response is `truncated` it polls again after 250 ms. The cursor moves without restarting the poll, so the interval sets the pace. Stopping and restarting Follow resumes from where it stopped. Follow starts from the newest row shown or, with none, the newest row the first page examined; if the journal returned no rows at all, Follow waits until a filter change or a page reload loads a new first page. The follow poll also shows the logs endpoint's own access lines (the web service logs each request), so a followed `web` source includes them. The list keeps at most 2,000 entries; when that limit is reached the page says so, and Load older is disabled. Apply is disabled while no source is selected. A failed follow poll shows a notice and keeps polling. When the journal
cannot be read the page shows the reason; it does not show an error page. Messages are plain text in a monospace block
and are never rendered as HTML.

### Memory page

**Memory** (`/memory`) browses the knowledge records the agents can search (issue #137): the repository scopes and the
shared scope. Each row shows its title, project, status (candidate, confirmed, shared or retired), and updated and
created times. Opening a row shows the full record: trigger, lesson, proof (repository records only), evidence, origins,
confirmations, key, times and revision. Only https links on github.com are rendered as links (in a new tab, without an
opener); every other value, including the title and the record text, is plain text.

- **Filters** are project (every scope the list reports; a removed project is marked "(removed)", and a scope whose
  repository is unknown is shown as "Unknown repository"), status, and a search (literal, case-insensitive, at most 200 bytes) that matches the title, trigger, lesson and proof
  only; origins, evidence and confirmations are not searched. Changing any filter returns to page 1.
- **Paging is server-side.** Page size is 10, 25, 50 or 100. The total is the real count of the filtered records, and
  the page can move to any page of it. The order is the server's (newest first, then id).
- **Edit** changes the title, trigger and lesson, and the proof of a repository record. Shared records have no proof.
  The browser checks the length limits as a convenience (title 120, trigger 150, lesson 300, proof 250 bytes); the server
  checks them again and also refuses control characters and text that looks like a URL, a path or a credential. A
  server refusal (422) shows the server's message. The edit sends the revision the record was loaded at.
- **Revision conflicts.** A record changed elsewhere since it was loaded answers 409: the edit (or delete) is not
  applied, the page says the record changed, and **Reload** fetches the current version. The page never replays the
  change.
- **Delete** asks for confirmation first: the dialog shows the record title and its project. It is a soft delete. The
  record is hidden here and agents no longer receive it. Other records are not affected, and there is no bulk delete
  and no create.
- **Empty and unavailable.** No records shows an empty state. A `memory_unavailable` (503) answer shows a message with
  Retry, and the rest of the console keeps working.

The page reads through a read-only adapter over the Engram store that the controller owns. The pinned Engram 3.9.0
observation list and search have no offset or cursor, so the page cannot page through Engram's own API; the adapter reads the
active generation's database with a read-only connection, and never creates, migrates or repairs it. Writes go through
Engram's own `PATCH` and `DELETE` with an `expected_project` check, so a record of another project is refused. Each
write holds the adapter lock (`state/memory/adapter.lock`) and is refused while the memory failure marker
(`state/memory/failure`) exists. The controller clears that marker when its Engram recovery check succeeds; otherwise fix the named cause and run `autocontroller start`. The web service never starts Engram.
When the store is missing, unreadable, being migrated, or Engram is down, the page shows the unavailable state. Before
each write the adapter reads the record back from Engram and refuses it unless it belongs to the requested project,
scope and type, so a record outside the scope is never edited or deleted. The real-Engram tests
(`MemoryBrowserEngramTests` in `tests/test_real_runtime_e2e.py`) cover pagination, scope isolation, validation, locked
edit and delete, and the failure marker.

Endpoints (session required; mutations need the CSRF header):

| Route | Purpose |
| --- | --- |
| `GET memory` | One page: `scope`, `status`, `q`, `page` (≥1), `page_size` (1 to 100, default 25); returns `items`, `total`, `page`, `page_size`, `scopes` |
| `GET memory/{scope}/{ident}` | One record in full |
| `PATCH memory/{scope}/{ident}` | Edit title, trigger, lesson and (repository records) proof; body carries `revision` |
| `DELETE memory/{scope}/{ident}` | Soft delete; body carries `revision` |

Error answers: 503 `memory_unavailable` when the store is missing or unreadable, Engram is unreachable, or the failure
marker exists; 409 `conflict` when the record's revision is stale; 422 `invalid_request` for a validation refusal (the
message is the server's); 404 `not_found` for an unknown scope, or a record that does not exist in that scope. Scope ids are
`autocontroller-shared` or `autocontroller-repo-<32 hex>`.

### Projects and project detail

**Projects** lists each managed repository with its live state, the current ticket and pull request (links to GitHub), and
the release phase. **Pause** and **Resume** write the project's `enabled` flag with the settings revision; a 409 reloads
the settings. After a change the app shows the one Apply bar (see Apply); the page itself has no Apply control.
**Add project** opens the onboarding form (below). Diagnose and recovery are not on this page.

Each project in `GET projects` carries `activity` (issue #357): `code` (what it does now, or what holds it), `evidence`
(`worker` when the live activity record names the work, `state` when only controller.db facts do, `session` when the
runtime confirms the active session of the owned task), `work` (kind, number, title, URL: a Renovate PR is never shown as
an Issue), `since` and `until` as ISO-8601 UTC (null when unknown, never invented), `reason`, `session_id` (set only with
`session` evidence), and `blockers`, the background waits that hold the project alongside any active work. `unknown`
means no trustworthy source; it is never shown as idle.

Projects and project detail show this activity with the same block: the current step, the Issue or Renovate PR, the reason,
elapsed time, the next retry or deadline when known, and links to GitHub and the session. Background waits are listed apart
from active work (list rows show the first three; detail shows all). The release phase badge is kept. A failed read shows
the error, not the earlier activity.

Overview uses the same words, tones and links, arranged for a quick scan (see **Overview** above): an attention wait is its
own row with its reason, elapsed time, deadline and Issue or PR link; a waiting or idle project is one compact line with
its label, and its quiet background waits are listed by label only. Its elapsed time and full background detail are on the
project's page.

**Project detail** (`/projects/{name}`) has two actions. **Diagnose** reads `GET projects/{name}/diagnostics` and changes
nothing, so it asks for no confirmation. **Recover project** always opens a confirmation first: the running session is
interrupted, the unfinished task is recovered safely with its work preserved, and other projects are not affected. It is
disabled only when the project is disabled, there is no unfinished task, a recovery is already pending, or the controller
is not running. It stays enabled while the project is RUNNING. The outcome of the last recovery is shown from
`GET projects/{name}/recovery`, which is polled while a request is pending. The backlog lists the controller's admitted,
unfinished items from the GitHub Project, read-only, each with a link to GitHub; its status is GitHub's Project status, shown
as is. It is a live GitHub read; a GitHub outage shows a retry action, not an empty list. The admitted backlog is shown on
the project detail page, not the Projects list, because it is a live GitHub read that may be slow.

### GitHub connection and onboarding

**Settings → GitHub** shows whether the host's GitHub CLI sign-in is connected and which scopes are missing. **Connect GitHub**
starts the device flow: the code is shown with copy and an "Open GitHub" link, and the attempt is polled every two seconds
until GitHub finishes or the attempt expires or is cancelled. A token set in the runtime environment is reported, not changed.

Onboarding (`POST /api/v1/onboarding`) adds one repository. The repository list marks repositories that are already
managed. The Project is either a new dedicated Project or an existing one of the owner. **Add the required-check ruleset**
is optional and needs admin rights; it adds a ruleset and removes nothing. Setup needs an explicit confirmation that covers
the clone, the Project, the issue import, the bootstrap issue, autonomous AI sessions that open and may merge pull requests,
and the AI costs. The run is polled until it completes or fails. The connection panel and the onboarding form are
standalone components; the setup wizard (below) reuses them.

### Releases

**Releases** shows each project's pending release proposal: its type (Maintenance, Hotfix or Feature), phase, coordinator
issue, qualification run, the release PRs in scope and the AI-drafted notes as plain text. For a Feature release that waits for
approval, the page shows the exact approval phrase with a copy button and a link to the coordinator issue. **The owner
approves on GitHub** by posting that phrase; the console has no approve button and never posts it. Previous GitHub releases
of one project load on demand from GitHub, and the first one that is neither a draft nor a pre-release is shown as the
latest release.

**AutoController** (on the same page) shows the installed controller release, the latest published stable release and its
notes as plain text, and the rollback candidate. An update is offered only when GitHub reports the latest release as
newer; if the check cannot be made, the page says so with the reason and never shows "up to date". The update
confirmation names the exact tag it starts, and that same tag is sent. A rollback confirmation offers the explicit
`restore_state` choice only when the server reports it possible; it is off by default. When the kept release is known to have no web unit (a v1.1.x release), the confirmation warns that this rollback stops the web interface and removes it, and that the controller must afterwards be managed from the command line on the server. The status reports `web_unit` for the rollback candidate: `true` or `false` from that release's own program set, and `null` when it cannot be read, in which case the page claims neither. Both actions run on the server in a
transient unit, and the page reads their progress back from the server's record of this launch. An older record is never
shown as the result of a new launch. Both actions are disabled while another lifecycle action holds the lock or a
transition is pending. Progress polling survives a short web outage or restart, and a reload while an update is running
resumes it.

Release evidence is the qualification CI run plus the request and approval comments on the coordinator Issue. Oracle
review evidence belongs to pull requests, not releases, so the release page does not show it.

### Settings

**Settings** has friendly forms for the global keys, the web service and each project's keys and release settings. Each form
saves only the fields that changed (`PATCH /api/v1/settings` with the revision). In a PATCH, a `null` deletes its key only
when the stored value is a string, number or list, the key exists, and it is not under `web`; the controller's default
then applies. Any other `null` is refused (422, "<path> cannot be cleared"): a bool or object (it would flip `enabled` or
`release.enabled`), an absent key, anything under `web` (a cleared `web.bind` would widen the listen address), and
`projects.<name>: null`. A `null` inside a list is always refused, at any depth. Identity fields cannot be removed or
changed (422). In the GUI, `web.bind` and `web.port` cannot be emptied: the form reports it and sends nothing. An emptied
list field is sent as `null`, which removes a non-empty stored list; an emptied `web.trusted_proxies` is sent as `[]`, its
default. A PUT (Advanced JSON) stores a `null` only where the
stored document already holds `null` at that same path, so existing nulls round-trip and a new one is refused (422); a
`null` inside a list is always refused. A 409 reloads the settings,
a 422 shows the controller's message on the form, and changes take effect after Apply. Identity fields are read-only. The help text follows
[CONFIGURATION.md](CONFIGURATION.md). The advanced JSON edits the whole configuration (`PUT`, with the revision) and keeps
stored secrets hidden.

Not yet in the GUI: command sign-ins.

Scope limits: one administrator, password login, no OIDC, no multi-user or RBAC, and no second controller.

## Install

The web service runs from a private, hash-pinned virtualenv (`runtime/web-<sha12>/`) that holds FastAPI and uvicorn
only. The controller, runtime and onboarding stay standard-library only.

```sh
python3 management.py web-env install     # network, once; installs the pinned venv into the install root
python3 management.py web-env verify      # offline check that the venv imports the pinned fastapi and uvicorn
```

`install.sh` builds the same venv, links `autocontroller-web.service` into the user unit directory, and **enables and starts**
the web unit (outside `--install-only`). A failure to enable or start it prints a warning and never blocks the
controller. Under `--install-only` the installer only restarts a running web unit (`systemctl --user try-restart`) and
never enables it. When an update adds the web unit to an install that lacks it, the update links the unit, runs `systemctl --user daemon-reload`, and runs `systemctl --user enable --now autocontroller-web.service`. If either fails, the update still succeeds and prints a warning with the command to run by hand. A committed rollback to a release that lacks the web unit does the reverse: it stops the web unit, removes its unit link and enablement link, and reloads systemd, so the web interface ends (see [OPERATIONS.md](OPERATIONS.md#rollback-with-rollback)).
`python3-venv` is a prerequisite for the venv build, including for `--install-only`; on Debian and
Ubuntu install it with `apt-get install python3-venv`. The venv build downloads the hash-pinned wheels from PyPI. It runs
pip with `--isolated`, which ignores pip configuration (`pip.conf`) and pip environment variables such as
`PIP_INDEX_URL`, so a corporate mirror set that way is not used: the build always goes to the default index. `autocontroller update` provisions the venv of the new release
before it swaps the program, and restarts the web unit after a committed update (a failed restart is a warning).

To check or restart the service manually:

```sh
systemctl --user status autocontroller-web.service
systemctl --user restart autocontroller-web.service
```

The unit runs `/usr/bin/python3 %h/scripts/autocontroller/management.py serve`, which replaces itself with the venv's
Python running `web_app.py`. The venv is never used by the controller.

## Configuration

The `web` object in `config.json` has three keys. An absent key uses its default; unknown keys are refused.

The controller validates `web` at start, with the same rules the web service uses. An invalid `web` object stops the
controller from starting, so fix the value and restart the controller. The web service itself is not started by this check.

| Key | Default | Meaning |
| --- | --- | --- |
| `bind` | `0.0.0.0` | IP address literal to listen on. |
| `port` | `8790` | TCP port, 1-65535. |
| `trusted_proxies` | `[]` | IP or CIDR list. Only a peer in this list may supply `X-Forwarded-*` headers. |

The web service reads `config.json` once, at start. Changing `web` settings through the API or by hand takes effect
only after `systemctl --user restart autocontroller-web.service`.

## First run and the admin password

- On a fresh install with no admin, the service creates a one-time setup token in `state/web/setup-token` (0600).
  Setup (`POST /api/v1/setup`) needs that token and a password of at least 12 characters. A successful setup creates
  `state/web/auth.json` and deletes the token.
- Read the token from the file on the host; the service never prints it in responses.
- Password change (`POST /api/v1/password`) needs the current password and a valid CSRF token. It is covered by tests.
- **Password reset without the current password** is not an API operation. A corrupt `state/web/auth.json` is treated as
  unreadable, never as "no admin": at start the service refuses to run (it logs `web service refused to start` and
  exits 2); if it becomes corrupt while running, login and setup return `503 auth_unavailable`. To reset, restore the
  file, or delete `state/web/auth.json` and restart the web service, which returns the service to first-run setup.
  The corrupt-file behaviour is from the code, not an automated test; the manual reset path is not tested.

## Reverse proxy

The service sees the TCP peer address. A reverse proxy that terminates TLS must be listed in `trusted_proxies`, so
the service accepts its `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host` headers. Only the rightmost
untrusted hop is used. Example (the proxy runs on the same host, as loopback):

```json
"web": {"bind": "127.0.0.1", "port": 8790, "trusted_proxies": ["127.0.0.1/32"]}
```

With a trusted peer the cookie is `Secure` when the forwarded scheme is `https`. A direct request from an untrusted
peer ignores all forwarded headers. The stdlib streaming-proxy test covers this path locally; a real remote proxy
host is not tested.

The proxy **must send `X-Forwarded-Proto` and `X-Forwarded-Host`**, or at least preserve the original `Host` and send
`X-Forwarded-Proto`. The scheme comes only from `X-Forwarded-Proto`: behind a TLS proxy that omits it, the service sees
`http`, and a browser's `Origin: https://...` on a mutating request gets `403 bad_origin`. The origin check applies only
when the browser sends an `Origin` header; a request without one is not checked by that rule.

If `bind` is `::` (all IPv6 interfaces), an IPv4 peer shows up as an IPv4-mapped IPv6 address (`::ffff:a.b.c.d`). List
it as `::ffff:a.b.c.d/128` in `trusted_proxies`, not as `a.b.c.d`.

Remote access example (a reverse proxy on another host, reaching the service over a private address):

```json
"web": {"bind": "10.0.0.5", "port": 8790, "trusted_proxies": ["10.0.0.2/32"]}
```

Bind to the private interface, not `0.0.0.0`, and allow only the proxy's address in `trusted_proxies`. The proxy's
public TLS terminates there.

## Security model

- Every `/api/v1` route except health, setup status, setup, and login requires a session. There are no public API docs
  pages: the Swagger UI and ReDoc pages are disabled, and the schema (`/api/v1/openapi.json`) requires a session.
- Sessions are server-side, keyed by a hash of the token, with an 8-hour idle timeout and a 7-day absolute lifetime.
  Only real requests refresh the idle timer. An open event stream checks the session without refreshing it, so a
  stream left open cannot keep an idle session alive; the stream ends when the session expires. A web restart drops
  all sessions; the next request returns 401 and the user signs in again.
- Login failures are throttled per resolved client (five failures in 15 min lock that client for 60 s, growing to
  15 min) and globally (100 failures in 15 min lock the global key for 60 s; a successful login does not clear it).
  The throttle is in memory and resets on restart.
- **Trade-off of the global key.** The global limit protects the single admin account from guessing across many
  clients, but it is shared. Sustained failures from many IP addresses (a distributed attempt, or a misconfigured
  client) can lock the global key and delay admin login and password change for up to 60 s at a time, for as long as
  the failures continue. The global lock does not affect the per-client limit or any session that already exists.
- Every request body is capped at 1 MiB, checked before parsing. An oversized body gets `413 Content Too Large`
  (plain text from the framework), on every route including unauthenticated login.
- The event stream re-checks its session on every poll: logout, revocation or expiry ends an open stream. A stream
  also ends after one hour; the browser reconnects.
- Mutating requests need `Content-Type: application/json`, a matching `Origin` when one is sent, and a CSRF token
  bound to the session.
- Responses carry security headers. API responses are `Cache-Control: no-store` unless the route sets its own policy
  (the event stream uses `no-cache`).
- **Web admin access is command execution.** The MCP pages can save a local server whose `command` runs as the
  controller's account; see [SECURITY.md](SECURITY.md). The default `bind` is `0.0.0.0` (every
  interface), so the service is reachable from the network unless you change it. Bind it to `127.0.0.1` (loopback)
  behind a reverse proxy on the same host, or to a private interface with a firewall that allows only the proxy or
  your own addresses. Keep the admin password strong.
- Settings never return secrets: stored values are shown as `********` and a submitted placeholder keeps the stored
  value. A key is credential-named when the env-name rule matches, when its last word is a credential word
  (`key`, `token`, `secret`, `password`, `auth`, `cookie`, `passphrase`, `pwd` and similar), or when it ends in `apikey`.
  Within a credential-named object or list, every non-empty string leaf is the placeholder and other leaves stay visible.
  This includes `settings.tls.key`, a TLS private key, which is shown as `********` and restored on save.
  Names that match the env rule by substring, such as `max_tokens` and `secretary`, are hidden when their value is a
  string (fail closed); the placeholder restores the stored string on save. A numeric value of such a name stays visible. Identity fields and project add/remove are refused through settings. The top-level keys `opencode`,
  `wrapper`, `state_dir` and `update_repository` (the release source `update` fetches from) are operator-only and
  refused through settings.
- Numeric settings are checked against the controller's own rules before anything is written; an unusable value is
  refused with `422 invalid_settings` and `config.json` is left unchanged.
- Settings writes refuse while `lifecycle.lock` is held (409), while a version transition is pending (409 `busy`), and while onboarding runs, and check the revision
  (409 on conflict). Writes are atomic, 0600.
- Recovery and apply only submit requests or launch the apply unit. The running controller executes project recovery.

## API overview

Base path `/api/v1`. Responses are JSON; the event stream is `text/event-stream`. The live schema is at
`/api/v1/openapi.json` (session required).

| Area | Routes |
| --- | --- |
| Public | `GET health`, `GET setup`, `POST setup`, `POST login` |
| Session | `POST logout`, `GET session`, `POST password` |
| Status | `GET status` (includes `pending` and the apply record), `GET events` (SSE: `status` events, `: keepalive` every 15 s) |
| Projects | `GET projects`, `GET projects/{name}/diagnostics`, `GET`/`POST projects/{name}/recovery`, `GET projects/{name}/logs`, `GET projects/{name}/logs/{file}` |
| Services | `GET engram`, `GET runtime` |
| Sessions (issue #125, read-only) | `GET sessions` (`project`, `cursor`, `limit` ≤200), `GET sessions/{id}` (envelope with `activity` `{kind, number}` or null, parsed from the controller's guarded title for this project, bounded child tree, PR, ticket and `association`: `controller`, `other` or `unknown`), `GET sessions/{id}/messages` (no `cursor`: the newest `limit` messages, default 50, max 200; `items` are oldest first; `cursor` is the token for the next older page, or null when there is none, and `truncated` is `cursor != null`), `GET sessions/{id}/diff`, `GET sessions/events` (SSE `session` events `{type, sessionID}` only, plus `connected`/`unavailable`, and `: keepalive` on each runtime heartbeat; `429 too_many_streams` with `Retry-After: 5` when the stream cap is full) |
| Memory (issue #137) | `GET memory` (`scope`, `status`, `q`, `page`, `page_size` ≤100), `GET`/`PATCH`/`DELETE memory/{scope}/{ident}`; see "Memory page" |
| Troubleshooting (issue #125, read-only) | `GET troubleshooting` (200 even when the controller, runtime or Engram is down; each section is fault-isolated, with `unknown`/`unavailable` markers) |
| Logs (issue #125, read-only) | `GET logs` (`sources`, `project`, `severity`, `since`, `until` (epoch seconds, integers; `since` is a bound, sent to journalctl only on a batch with no cursor), `older`, `after`, `limit` ≤500; always newest first, with `older` (the oldest row the walk examined, page back) and `newest` (the newest row examined, the `after` cursor for a live tail); `severity` is applied in Python: the `LEVEL` word in the message (`CRITICAL`, `ERROR`, ...) wins, else journald `PRIORITY`, because units write plain stdout (an `ERROR` line is stored at `PRIORITY=6`); it filters over a bounded walk of up to 5 journalctl batches of at least 200 rows, within one 12 s deadline (each journalctl call at most 10 s); if the deadline passes after a good batch the rows read so far are returned with `truncated: true`; `GET troubleshooting` gives its logs section the time left of its 12 s budget (the budget bounds section starts and the journal/runtime calls, not each unit-state read); `available: false` when journalctl is missing, times out before any batch succeeds, or is unreadable) |
| Config | `GET`/`PUT`/`PATCH settings`, `GET roles`, `PUT`/`DELETE roles/{role}` |
| OMO agent settings (issue #346) | `GET omo-settings` (the saved operator file: `settings`, `present`, `problem`, and `revision`), `PUT omo-settings` (body `{revision, settings}`, validated by `omo_config`; a refusal is 422 `invalid_settings` and writes nothing; a stale `revision` is 409 `conflict`), `DELETE omo-settings` (body `{revision}`, explicit reset: removes the file, a symlink, FIFO or empty directory; a stale `revision` is 409 `conflict`), `GET omo-effective` (per role: model, variant and its source, temperature, skills, mcps, and the `mcp_warning` and `catalog_warning`; `versions`; `pending`; no secrets). Writes need CSRF and take the role write gates (409 `busy`). |
| Models | `GET models` (persisted catalog, no runtime needed), `POST models/refresh` (reads the live runtime), `PUT`/`DELETE providers/{id}/models/{model_id}` (custom providers) |
| Providers | `GET providers`, `GET`/`PUT`/`DELETE providers/{id}`, `POST providers/{id}/key`, `POST providers/{id}/oauth`, `GET`/`DELETE providers/{id}/oauth/{attempt}`, `POST providers/{id}/oauth/{attempt}/complete`, `POST providers/{id}/external`, `DELETE providers/{id}/connections/{credential}`, `POST providers/{id}/models/discover`, `GET`/`PUT provider-config` |
| MCP servers | `GET mcp`, `PUT`/`DELETE mcp/{name}`, `GET mcp/{name}/tools`, `POST mcp/{name}/test`, `GET`/`PUT mcp-config` |
| Apply | `POST apply` |
| GitHub onboarding | `GET github` (gh login and scopes, never a token), `POST github/connect` (202: a device sign-in `{status: 'pending', attempt_id, code, url, expires}`, which is `gh auth login` when signed out or `gh auth refresh` when signed in with some scopes; or `{status: 'connected'}` when every scope is present), `GET`/`DELETE github/connect/{attempt}` (`{status, message}`), `GET github/repositories` (`{repositories: [{repo, default_branch, private, admin, configured}]}`), `GET github/projects?owner=`, `POST onboarding` (`{url, add_ruleset, project_number}`, 202, 409 when GitHub is not connected, a lock is held, or an agent role has no model), `GET onboarding` (last `state/onboarding.json` record and unit state) |
| Work | `GET releases` (per project: `enabled`, `release_enabled`, `decision`, and the unfinished `release` with qualification, request, version scope, notes and display-only `approval`; `available` and `database`, where `database` is `normal`, `pending migration`, `not activated yet` or `unreadable`, so a pending database is not reported as unreadable), `GET projects/{name}/backlog` (active items with the owned `task`), `GET projects/{name}/github-releases` |

Session routes return 404 for any session whose directory is outside every configured project, the same as an
unknown id. Session reads return 503 `runtime_unavailable` while the runtime is down. Every text field is redacted and
capped by bytes with an explicit `truncated` flag. The SSE route ends on disconnect, logout or expiry, `SSE_MAX_SECONDS`,
or runtime failure.

GitHub routes call `gh` on the host. Each `gh` call is bounded to 4 s (`GH_CALL_TIMEOUT`). `POST github/connect` makes at
most two of those calls (one status read) and then waits at most 5 s for gh's code and URL (`GH_CODE_DEADLINE`), so its
worst case is 13 s, plus at most 1 s to reap a killed gh (`GH_REAP_SECONDS`): 14 s, under the 15 s client budget. The device flow is one sign-in at a
time: `gh auth login` (or `gh auth refresh` for an account already signed in with some scopes) runs through the same
attempt machinery, requests `repo,project,workflow`, and returns a pending attempt with the code and URL. An attempt
nobody polls is settled before the next one starts, so it cannot wedge reconnects. A temporary `GH_TOKEN`/`GITHUB_TOKEN`
refuses it (409). Only the code and the GitHub device URL are read from gh's output; any other verification URL fails
the attempt. Killed gh children are reaped.

`GET github/repositories` lists one page of 100 from `gh api user/repos` (owner, collaborator and organization
member affiliations). Accounts with more repositories than that see only the first page, and the response does not say
so. Only repositories the account can push to, and that are not archived, are listed.

`POST onboarding` refuses with 409 while lifecycle.lock is held, while onboarding.lock is held, while an agent role has
no model, or while GitHub is not connected with every scope. The agents check only asks whether each of the five
roles has a model stored (not whether the catalog is fresh); a default `model` in the managed config satisfies it for every
role. The CLI `autocontroller add` does not apply this check. The 409 for unassigned agents has `error` `refused` and names
the unassigned roles. It starts `onboarding.py add --yes URL` as a transient unit with the web process `PATH`;
the URL must be `https://github.com/OWNER/REPO` (one validator, shared with the CLI), and `add_ruleset`/`project_number`
are passed only as explicit consent. `--yes` skips the CLI's authorization text, so the GUI shows that text itself
before it posts. A killed `add` can leave the record `running`; the GUI combines it with the unit state to tell a
stuck run from a live one. When onboarding.lock is held, the web refuses with 409 before launching and writes nothing. A
second `add` that loses the lock race exits non-zero with "another onboarding is running" and leaves the existing record
untouched.
Apply does not get the PATH override. Both launches (apply and onboarding) share one 13 s deadline (`WEB_BUDGET_SECONDS`)
across their pre-checks, unit reads and `systemd-run`, including the second unit read after a failed launch, so each
launch request stays under the 15 s client budget.

`GET projects/{name}/backlog` is the one route with a longer bound. Its active items come from the controller's GraphQL
paging, which runs each `gh` call with the controller's own 240 s timeout (not the 8 s used elsewhere), so a large
board can exceed the 15 s client budget. This is documented, not bounded: the controller's `active_items` takes no
timeout argument. The client should expect this read to be slower than the others. Each item's `task` comes from one
store read and is attached only to the item whose number matches. Pause and resume use `PATCH settings` on each
project's `enabled` field; the last enabled project cannot be paused there (422).

`approval` is display only: it appears for a FEATURE release in the approval phase with a persisted request, and it
carries the phrase the owner would post (`APPROVE FEATURE RELEASE <tag> <sha>`). Nothing in the GUI posts it.
`notes` is the AI-authored text, bounded to 20000 characters.

### MCP servers (API and the MCP Servers page)

`mcp.servers` in the managed `opencode.json` holds the MCP servers the runtime connects. A fresh install has three remote
defaults, Exa (`exa`), Context7 (`context7`) and Grep.app (`gh_grep`); an operator can add a local command or a remote URL here, edit or delete
any native server, and see each server's real status from the runtime.

- `GET mcp` lists the managed servers. Native servers come first, then legacy flat `mcp.<name>` entries (read only: edit
  them in advanced JSON). `status` is the runtime's own status (`connected`, `failed`, `disabled`, ...) with its error
  text, scrubbed of stored values. A runtime that is down still lists the config, with `status` null and `runtime_error`.
  A cold runtime location is polled for up to 10 s; if it stays empty, `runtime_error` says the list is not ready yet
  and `status` is null, so the config still shows.
- `PUT mcp/{name}` validates one native entry and writes it. A name is 1 to 63 characters of a-z, 0-9, hyphens and
  underscores, starting with a letter or digit, and `task` and `ast_grep` are reserved. Only the server's own keys are
  accepted; `enabled` is refused (use `disabled`). Local servers need
  a non-empty `command` and may set `cwd` (text) and `environment`; remote servers need an absolute http(s) `url` with
  no userinfo and may set `identity` (the text id of an `identities` entry). An `oauth` object takes `client_id`,
  `client_secret`, `scope`, `redirect_uri`, `callback_port` (an integer from 1 to 65535) and
  `auth_server_metadata_url` (an http(s) URL); `oauth: false` turns automatic detection off, and an absent key keeps
  it on. An unknown per-server key is refused (`unsupported keys`); the top-level keys of the managed document, `mcp.timeout`
  and legacy entries are kept. Redacted placeholders restore the stored values by key. A
  `url` that still holds the placeholder `********` (other than the masked stored URL exactly as displayed) is
  refused with a message asking for the full URL, so asterisks are never stored.
- `timeout` is the runtime's setting, not a server: `mcp.timeout` is a positive number of milliseconds, or an object
  with `startup`, `catalog` and `execution` (each positive). The same rule applies to an entry's `timeout`. It is
  never listed as a server, and it passes through display unchanged.
- `DELETE mcp/{name}` removes one native server (`not_found` for a legacy or absent name).
- `GET mcp/{name}/tools` lists the tools one connected server exposes, from a throwaway session that the server deletes
  best-effort after the read (a failed delete is ignored; the session holds no state the operator uses). The session
  denies `execute`, so no tool runs. A server that is not connected returns no tools.
- `POST mcp/{name}/test` asks the runtime to connect one enabled server now and reports its status after a bounded wait.
  The wait is at most about 10 s; a server still connecting shows Pending.
  A disabled server is refused (`invalid_settings`).
- `GET`/`PUT mcp-config` edit the whole `mcp` object (advanced JSON). A stale `revision` is a conflict (409), and `task`
  and `ast_grep` are refused. Legacy flat entries are validated only as objects; a masked URL or placeholder in them restores the
  stored value, as for native entries. An unchanged read-then-write keeps the stored bytes semantically equal.
- With no managed file yet (a fresh install before its first start), the API shows and writes on the defaults, so
  `exa`, `context7` and `gh_grep` are kept.

A write never reloads the runtime: it watches the file and reconnects a changed server. MCP edits do not change the
providers digest, so they never mark providers as pending. Remote servers register integrations `mcp_<16 hex>`; they are
excluded from `GET providers`. Display masks every header and environment value, and the userinfo, query and fragment of `url` and
`oauth.auth_server_metadata_url`. A local server's `command` arguments are shown unmasked, so put secrets in
`environment`, not argv. MCP tools follow the agents' native permissions; see [SECURITY.md](SECURITY.md). A local server
runs its command as the operator's account, so the MCP API is for the signed-in administrator only.

### Providers

The provider list comes from the pinned OpenCode runtime (`GET /api/integration`), never from a hardcoded list. Each
provider shows its sign-in methods and its connections; the GUI never receives a credential value. Keys and OAuth
sign-ins go to OpenCode's own credential store through its API; this service stores no credentials of its own.
Environment connections are read-only here. While a version transition is pending, a key, a sign-in start or completion, an external connection and a disconnect are refused with 409 `busy` before the runtime is called; reading or cancelling an existing attempt still works.

- **Connect.** A key is sent once to the runtime and not echoed. OAuth starts an attempt; a pasted code or redirect
  URL completes it (remote hosts use the paste flow). Device flows need network access to the provider. The GUI polls
  an attempt only until it is terminal, its expiry passes (`time.expires` in epoch milliseconds; values below 1e12 are
  read as seconds; no expiry means 15 minutes from the start), or a poll fails.
- **Custom providers.** `PUT providers/{id}` saves an `openai` or `anthropic` compatible provider (base URL, optional
  model ids) into the managed `opencode.json`. While no controller process is running it then asks the running runtime to
  reload it. While a controller process runs, including while it starts or stops, the save is only persisted: the response is `reloaded: false` with
  `pending_apply: true`, and the change takes effect at the next apply, which restarts the runtime. The page drops a
  typed API key on any pending save, for a new provider or an edit, and asks for it again after apply. A known provider
  accepts only an endpoint override (`base_url`). Removing a provider or model id is refused while a role, the default
  model, or the controller's `release_decision_model` in `config.json` still uses it (409 `refused`). An unreadable or
  symlinked `config.json` also refuses the removal, because its references cannot be checked; a missing one names no
  reference. Changing a stored credential's endpoint or protocol, or clearing a known provider's endpoint override while
  it holds one, is refused with 409 `credentials_would_move`: the only refusal the page can confirm with
  `keep_credentials`.
- **Model catalog (issue #122, backend).** `POST models/refresh` reads the live runtime's `GET /api/model` and replaces
  the whole persisted catalog with that listing. The managed config is authoritative for a custom provider's declared
  models: each one gets its row from its managed entry (`status: custom`, its metadata and the undeclared-cache rule
  below) whether or not the runtime lists it, and only its `variants` (and the `reasoning` flag derived from them) come
  from the runtime when it lists the model, otherwise from the declared variants. A known provider that the runtime no
  longer lists is purged, even if it has an endpoint override. Any other runtime row of a managed custom provider (a
  model the config no longer declares) is dropped, so a stale listing cannot bring a removed model back. While provider
  changes are pending apply (`pending.providers` is true or unknown), a refresh is refused `409 refused` ("apply them
  first, then refresh the catalog") and writes nothing. Alias records are independent of refresh: a refresh never
  removes them. Each `GET models` row carries `alias_of` (`'provider/model'` or null). The catalog stores only
  metadata: name, family, limits, capability flags, reasoning variant ids and input/output prices, with unknown values
  `null`. It never stores settings, headers or secrets. A cold runtime (empty or 404 answer from a reachable runtime) is `503 runtime_not_ready`,
  not "not reachable" (#301), and leaves the catalog untouched. A runtime that does not answer, or a malformed list, is `503 runtime_unavailable`. `GET models` reads the cache. `PUT roles/{role}` accepts only a model in the catalog
  (else 409 `refused`) and a variant that the model lists (else 422 `invalid_settings` naming the supported ids).
  `PUT providers/{id}/models/{model_id}` adds or changes one model of a custom provider: either full metadata (`name`,
  `limit`, `capabilities`, optional `cost` and `reasoning_efforts`, openai-compatible only) or `alias_of: 'provider/model'`,
  which copies the catalog model's limit, capabilities and prices but not its variants. An alias is refused when its
  source lacks the modalities or the tools/temperature flags, and a cost is copied only when the source knows both
  base prices. A custom model's stored `variants` are only what was written; the runtime may add defaults, which appear
  after the next refresh. A save or delete refetches the catalog and the provider list in the UI. A custom-mode save
  replaces the whole model entry, so hand-written per-model keys added via advanced JSON (e.g. `options`) are dropped.
  Known providers take no model writes. `DELETE` of a model is refused (409 `refused`) while a role or the default
  model uses it. Removing a custom provider, or a model id from it (by this form, by `PUT providers/{id}` or by advanced
  JSON), also removes that model's catalog row and alias record. A single model PUT or DELETE, and a provider save or
  delete that removes models, writes the managed config first; if the catalog write then fails (a database error after
  the file write), the old row or alias link stays until the next refresh rebuilds the rows, and an alias link may need
  to be saved again. The provider write itself reports the error (a bare 500 for an unexpected database failure).
- **Model discovery.** `POST providers/{id}/models/discover` lists `<base_url>/models` for an `openai` provider. It never
  sends a chat request, and it refuses redirects so the key is never sent to another host. It reaches any host the
  administrator configured, including link-local and LAN addresses; no address range is blocked. The key is the bound
  runtime credential when there is one; otherwise it is the `settings.apiKey` in the managed config, which is stored
  in plaintext in `opencode.json`. `anthropic` providers take model ids manually.
- **Routing changes and removal.** A routing change is any change to a provider's entry other than its `name` and
  `models`. In the provider form it needs `keep_credentials` when the provider holds a secret (a set credential-named
  config value, or a stored runtime credential; environment connections never carry one). Entries holding credentials
  are read-only in advanced JSON: any change to them, including removal, is refused there, so use the provider form or
  disconnect first. `DELETE` of a known provider's endpoint override is refused while it holds a secret; clear it with
  `PUT` (`clear_base_url` and `keep_credentials`) or disconnect first. A stored key is sent over plain `http` when the
  endpoint is `http`.
- **Credential ownership and deletion.** The runtime's credential store (`GET /api/credential`) is the only source of
  stored credentials, so a cold integration catalog never hides one. `DELETE providers/{id}` on a custom provider
  removes its credentials after every precondition passes and before the config write. A write failure after that point
  leaves the entry without credentials; retry the delete.
- **Keys.** A pasted key is stripped of surrounding whitespace before it is bound. A stored key with characters that
  cannot be sent in an HTTP header is refused for model discovery, and the message never contains the key.
- **Advanced JSON.** `GET`/`PUT provider-config` edit the providers object directly. Secret fields are redacted on read
  and restored on write; a stale `revision` is a conflict (409). JSONC comments are not preserved: a write rewrites
  `opencode.json` as plain JSON. `opencode.jsonc` is never edited. Every `baseURL`, at provider and model level, has its
  userinfo, query and fragment masked on every read (`providers`, `providers/{id}` and `provider-config`), a non-string
  one is masked whole, and an entry whose endpoint holds one is read-only here. Secrets in a URL path or `;params`, and
  header values under a non-credential name, cannot be detected: keep keys in the key field or a credential-named header.
  A hand-written endpoint with a secret in it is re-pointed in the provider form with `keep_credentials`, or edited in
  the file. The advanced JSON can hold `{env:NAME}` and `{file:PATH}` references, which the runtime resolves on the host;
  the editor is for the signed-in administrator only. A `PUT` needs the running runtime, because only it can
  check stored credentials: offline it is 503 and the file is unchanged, while `GET` keeps working.
- **Errors.** `runtime_unavailable` (503) when the runtime is not running or does not answer; `runtime_not_ready` (503) when
  it answers but its provider catalog is still loading (retry; the UI says so, not "not reachable"); `provider_error` (422)
  when the runtime or the endpoint refuses, with its message in `detail`. That `detail` is the runtime's own message, passed through scrubbed.

Errors use `{"error": <code>, "detail": <text>}`. Common codes: `busy` (409, a lock is held or a version transition is pending), `conflict` (409,
revision changed), `refused` (409, a role or the default model still uses the provider), `credentials_would_move` (409,
a stored credential would be sent elsewhere; confirm with `keep_credentials`), `json_required` (415), `bad_origin` (403),
`runtime_unavailable` (503). The full list per route is
in `web/openapi.json` (the `responses` of each operation); see "API contract and generated types" above.

**Error contract (issue #278).** Every refusal maps to one status and code (`management.public_error`), most specific
class first: `auth_unavailable` 503, `invalid_setup_token` 403, `already_configured` 409, `bad_forwarded_headers` 400,
`not_found` 404, `memory_unavailable` 503, `conflict` 409 (memory or settings), `busy` 409, `runtime_not_ready` 503 (a reachable
runtime still loading its catalog; before `runtime_unavailable`), `runtime_unavailable` 503,
`provider_error` 422, `credentials_would_move` 409, `refused` 409, `invalid_settings` 422, `github_unavailable` 503,
`invalid_request` 422 for any other refusal. The `detail` is always authored, actionable text, never the raw text of an
internal exception (no OS, sqlite, JSON, gh or Engram output, no absolute install paths). A failure with no mapping answers `500
internal_error` with a fixed `detail`. The runtime's own 4xx `message` is still passed through, scrubbed.

A diagnostic line (one bounded line on the service's stderr, which the journal keeps, with the class names and the
scrubbed text of the cause chain) is written only when the refusal's own message differs from its public `detail` (a wrapper), or for
a 5xx with a cause, at any depth, whose text the `detail` does not already state, or for an unhandled failure. A session
event stream that fails after it started has already sent its 200: it ends, and the same line is written. An ordinary refusal
writes nothing: an unknown project, a memory validation message, a `X must be an integer` settings message, and a
stopped runtime polled repeatedly.

## Recovery

`POST projects/{name}/recovery` only writes a request file; the running controller alone executes it. It is refused
(409) when the project has no unfinished work, and a second request while one is pending is refused. The HTTP tests
cover the no-work refusal and the empty pending state. Submitting while the controller is stopped, and the
controller's execution of the request, are covered by the lifecycle recovery tests, not by an HTTP round-trip.

## Apply

Some changes only take effect after a restart. `apply` makes them take effect now, by restarting the controller without a drain. It applies **all**
pending changes (config, AI agent roles and providers) at once; it cannot apply one of them.

**In the web UI** there is one Apply bar, rendered by the app layout under the header on every page. It appears only
while a change needs Apply: after a settings, role, or provider save that reports pending, or when the status reports a
pending flag. It renders nothing when idle, so a page never has its own Apply control. On a phone, the open provider
drawer takes over the bar, so there is still one Apply control on screen. The bar's state comes from the status
snapshot, not from the click alone:

- **Running:** the apply unit is active, or the record says `applying`. Apply is disabled, so a second submit cannot
  start while one runs. The bar polls status every 2 s while an apply runs (15 s otherwise), so a reload shows it too.
- **Applied:** a new record with `applied` (its `at` differs from the one seen when Apply was accepted) and a readable
  unit. The bar shows the record's message, refreshes all queries, and shows the prompt again only if a pending flag is
  still true.
- **Failed:** a `failed` record shows its message and **Retry Apply**. A failure of an apply this tab launched or adopted
  stays visible until a new Apply. After a reload, a failure stays visible only until the controller is running, the
  runtime is live and no pending flag is true (the settled rule applies only after a reload).
- **No outcome:** Apply was accepted but the record did not change, so the apply may not have run; retry is offered.
- **Interrupted:** an `applying` record with an inactive unit (the apply was stopped, or the CLI ran it). Retry is offered.
- **Unknown:** the status read failed or the unit state is unreadable. The bar says the state cannot be confirmed and
  offers **Read status again**. It never reports success, and it does not launch without a status snapshot.

**Restart phases (#288).** While the services restart after Apply, the bar and the pages say what they wait for, from
the same snapshot, so a reload restores it. The server sends `apply.wait` with the status: `pending` while an `applying`
record is within 1,500 s or an `applied` record within 300 s (by the server clock, from the record's `at`), `expired` for
a recent record past that (up to 1 h), and nothing otherwise. The web never decides the bound itself.

- **Starting** (`applying` with the apply unit running or unknown and `pending`; or `applied` with `pending`, until every
  service is ready): the bar names the required services not yet positively ready (the controller, the runtime, Engram).
  A required unit or Engram reporting `failed` is shown instead of waiting (see **Failed** below). After `applied`, only
  the services that Apply restarted are required (`restarted` in the record): with a stopped controller it starts neither
  the controller nor Engram, so the bar shows the recorded outcome instead. A running apply unit that has not written
  `applying` yet (it waits for the lifecycle lock) has no time limit.
- **Not ready** (`expired`, or a past-bound record): `Not ready: {{services}}.` names only the services observed not
  ready. It does not say a later problem came from Apply, and it offers **Read status again**, which re-reads status and
  Engram. It yields to a line with its own action: a saved change, a failed or interrupted apply, or no outcome. An apply
  unit still running past the bound keeps showing **Applying all pending changes**.
- **Ready:** once every required service is ready, the record is latched as settled for this session. A settled record
  never shows starting, failed or not ready again, and it stops the Engram poll.
- **Recovery:** when a wait ends in ready, not ready or a failure, every query refreshes, so the views that waited load
  without a reload. A new Apply starting or a failed status read does not refresh by itself.
- **Failed:** a failed required service names the services that failed and offers **Retry Apply**. A failed apply record
  shows its message and **Retry Apply** in the Apply bar only; the views treat a `failed` record as idle. A running apply
  unit outranks this line, so a Retry in progress is not shown as ignored. While a service is up but unhealthy, a change
  saved within 300 s of Apply can show only the starting line until that bound passes.
- **Interrupted:** a recorded apply whose unit is stopped shows its interrupted line and **Apply all pending changes**.
- **Unknown Engram:** no answer, or an errored read, neither proves readiness nor reports a timeout.

The bar polls status every 2 s only while a restart is pending: a launch in this tab, a running apply unit, or an
unsettled `applying`/`applied` record whose wait is `pending`. Once the wait is `expired`, status uses the normal 15 s cadence.
Engram is read while a restart is relevant: the same cases, plus an `expired` `applied` record that is not yet settled.
A settled record does not read Engram.

A page whose read answers 503 `runtime_unavailable`, `runtime_not_ready` or `memory_unavailable` shows a waiting line
instead of the error only while a restart is in progress: a launch in this tab, a running apply unit with a `pending`
`applying` record (the lifecycle lock keeps Memory unavailable until `applied` is written), a starting view, or (after
every service is ready) `runtime_not_ready` while the `applied` wait is pending. After the apply unit has stopped, a
starting view covers `memory_unavailable` only while the controller or Engram is still awaited. Any other error shows the normal error with **Retry**.
The waiting line re-reads itself every 2 s, and a recheck never cancels a request still in flight.

The waiting line holds across each recheck in the query layer. A startup 503 keeps its error while the refetch runs,
including placeholder rows from keeping previous data, and `isPending` stays false. The hold belongs to one query key:
a changed filter, page or session id shows its own loader, never the previous key's error.

Expected downtime during a restart: Overview shows **Engram memory is starting after Apply** in place of Engram's
problems while Engram is starting. Its problems return as the red alert only for a real failure or past the wait. The
Sessions and session detail pages show "Live updates paused" while the AI runtime is unreachable, and they say so
rather than an empty list. That notice is accurate during a restart, so it stays. The check for whether a restart is
in progress reads the cached status only and never fetches, so it is safe before sign-in.

A refused launch (409, 503) shows the error and re-reads status. The error is cleared as soon as a status read shows the
apply is idle, done or running; on other views, such as an interrupted or failed one, it stays. A 409 `busy` is returned
while the apply unit is loaded, or while `lifecycle.lock` is held (a CLI apply, an update, a rollback or an uninstall),
so a second apply is never queued behind a running one. The lock is probed without waiting; if another operation takes
it between that probe and the apply unit's start, the apply waits for it. An interrupted apply leaves
the lock free, so Apply can be retried.

- **Via CLI:** `autocontroller apply` (confirmation, or `--yes`). It refuses inside an agent session and runs under the
  lifecycle lock.
- **Via API:** `POST /api/v1/apply` (CSRF) starts the same command as a transient unit,
  `autocontroller-apply.service`, with `systemd-run --user --unit=autocontroller-apply --collect --quiet`, using
  `/usr/bin/python3` (the same interpreter as the unit files) and a 30 s launch timeout. The unit runs past a web
  restart. A loaded apply unit returns 409; a missing or failing `systemd-run` returns 503.
- **Controller running:** a controller process holds `state/controller.lock`, including while it starts or stops. The
  controller is stopped at once, with no drain (#338: a running session is interrupted, its checkpoint is kept, and the restarted controller resumes the same root session), then the runtime and controller are started and verified
  with the same health check as `update`. A failed check stops the services and records `failed`. If the lock state
  cannot be decided, the controller counts as running.
- **Controller not running:** no process holds `state/controller.lock`. If the runtime is active it is restarted to
  reload roles; the controller is not started, and config applies at its next start.
- **Record:** `state/apply.json` (`schema`, `status` = `applying` | `applied` | `failed`, `message`, `at`; an `applied`
  record also has `restarted`, the services this Apply restarted), 0600, written atomically. `GET status` returns it.

Tests cover the operation with patched lifecycle calls (running, stopped, failed health, a refused stop) and the HTTP
launch with a fake `systemd-run` (argv, 409, 503). They do not run against systemd.

## Pending changes

`GET status` reports `pending.config`, `pending.roles` and `pending.providers`: `true` when the running controller or runtime
was started with a different config, role set or managed `opencode.json`, `false` when they match, and `"unknown"` when
the marker has no digest. A pending change means `apply` (or a restart) is needed. A provider save while a controller
process runs, including while it starts or stops, is pending until apply; a save while none runs reloads the live runtime
at once, and a successful reload clears `pending.providers`.

The flags can read false while a save still needs Apply (the controller is stopped, or the runtime is not live). So the
web UI also remembers, in memory for the signed-in session, that a settings, role or provider write said it takes effect
after Apply. A save that needs Apply is cleared only by an apply that is proven to cover it: a finished apply whose
record is newer than the one seen after the save, on a readable and inactive unit, with every pending flag exactly
false. An apply this tab launched clears its own save when no save came after its click. An `unknown` flag or unit never
clears it. When in doubt the prompt stays. After a reload only the status flags are used.

## Limitations

- Web sessions are in memory; a web restart signs everyone out.
- Old web venvs are never pruned. Each `web-env install` for a new `web-requirements.txt` adds a
  `runtime/web-<sha12>/` directory and leaves the previous ones in place. They are small but accumulate across
  releases; remove the ones no longer referenced by the installed `web-requirements.txt` by hand.
- Web settings are read at start, so changing `web` needs a web-service restart.
- The default `bind` is `0.0.0.0` (all interfaces). For a reverse proxy on the same host, bind loopback
  (`127.0.0.1`); for one on another host, bind the private interface and list only that proxy in `trusted_proxies`
  (see Reverse proxy). Otherwise firewall the port.
- The GUI covers Overview, Projects, Project detail, Sessions, Troubleshooting, Logs, Memory, AI Providers, Models, AI Agents, MCP Servers, Releases, Settings and the account screens in this release. `web/dist`
  is served same-origin only when present, and the not-installed page is shown otherwise (a release archive includes it; a source checkout does not).
  No OIDC, multi-user accounts, RBAC or second controller.
- Not verified against live systemd: the `systemd-run` launch of the apply unit, the `apply` restart path
  on a real unit, and `systemctl`-based status. These are covered only by fake-systemctl tests and the offline
  regression suite.
- Not verified against a remote reverse proxy host; the proxy behaviour is tested with a local stdlib proxy.
- Password reset without a valid session is a manual file operation, not tested.
- The real-runtime E2E (`WebRuntimeTests`) checks the API against the pinned OpenCode offline; it does not check a live
  provider.
