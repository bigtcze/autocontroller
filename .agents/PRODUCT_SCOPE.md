# Product scope

Status: stable releases are published on GitHub (see the Releases page). Development continues on `main`.

## Implemented and authorized

- **MCP servers** (issue #123, API and web GUI): the managed config's native `mcp.servers` (Exa, Context7 and Grep.app, `gh_grep`, remote by
  default; issue #141) can be listed with runtime status, added, edited, deleted, tested and inspected for tools through
  `/api/v1/mcp`, and through the MCP Servers page in the web GUI. No marketplace, no proxy, no personal-config import.
- **Model catalog** (issue #122): the runtime's models are cached in `controller.db` (schema 4), the Models and AI Agents
  pages in the web GUI show them, and roles are validated against the catalog. Custom models are added to the managed
  provider config. No operator OMO configuration beyond the generated allow-list (per-role temperature, skills and MCP servers, plus a few plugin switches; see `docs/RUNTIME.md`), no OMO prompt or permission editing, no curated model database, no invented capabilities or prices.
- **Installer** (`install.sh`): Debian 12/13, Ubuntu 24.04/26.04 with systemd;
  installs Git, Python, GitHub CLI, mise from distribution/vendor APT sources;
  installs the user service; `--install-only` updates program files only.
- **Onboarding** (`onboarding.py`, CLI `autocontroller`): GitHub CLI device
  authorization, managed checkout, one dedicated GitHub Project per repository,
  one-time import of existing open Issues authored by the owner, members or
  collaborators, mandatory bootstrap Issue, config write, service enablement;
  `status`, `logs`, `doctor`, `memory`, `start`, `stop`, `add`.
- **Controller** (`autonomy-controller.py`, `controller_*.py`): one worker per repository, one
  active task per repository; checkpoint recovery; mandatory bootstrap gate;
  verified Renovate PRs first, with untouched green ones merged without an agent
  (issue #230); orchestrator-driven backlog selection from Project
  members only; persistent retry/quota backoff; agent obstacles retried as ordinary recovery (never terminal); a legitimate external dependency is deferred with a system comment and resumed when eligible (issue #185); a genuine human-input blocker gets one controller comment, other work continues, and an authorised reply (admin or write) or Issue change resumes it (issue #150); exact-SHA PR and merged-commit
  CI verification; repair PRs; Project status sync.
- **Safe wrapper** (`opencode-project-safe.py`): runs one OpenCode session per
  task, durable pending markers, crash/restart recovery of the owned session. An owned task whose passes succeed without
  progress for an hour counts a stalled window; after three it is parked with retry backoff whenever its checkout allows a
  hand-off (every phase except a red-main repair), otherwise it keeps ownership and names the blocker (issue #349). Paid work (code, repair) keeps
  ownership on a long retry; deterministic waits (ci, merge, postmerge) keep polling. Healthy long waits (an unfinished run
  for the exact merged commit, a legitimate CI wait) are never interrupted for elapsed time, and intentional pauses
  (quota, unassigned roles, unavailable standard for phases that need an agent; deferral for all) restart the window
  without counting a stall. A block is never terminal: each due retry runs one more pass before the next assessment. A
  merge held by branch protection is named as such and retried within an hour.
- **Release policy** (`release_policy.py`): stable SemVer, feature-release approval
  bound to tag+SHA from the controller's account, technical maintenance cadence after
  verified Renovate updates, native tag-triggered publication verification. One
  coordinator Issue per release.
- **Memory** (`memory.py`): controller-owned Engram runtime, pinned in
  `runtime.lock.json`, with no self-upgrade; a missing or corrupt bundle is
  repaired once from the pinned package with SHA256 checked; scoped, bounded
  learning adapter for agents.
- **Managed runtime** (`managed_runtime.py`, `managed-runtime-shell`,
  `autocontroller-runtime.service` (enabled and started by install and add), `runtime.lock.json`,
  real OpenCode E2E suite in `tests/test_real_runtime_e2e.py`): ships a pinned,
  unmodified OpenCode, Engram and ast-grep in the release, isolated from the operator's
  OpenCode. All agent sessions use it (#118). See `docs/RUNTIME.md`. The pinned
  ast-grep (0.51.4) backs a read-only `ast_grep_search` structural-search tool for
  every agent role (#141, slice 1; no rewrite).
- **Web management backend** (`management.py`, `web_app.py`, `autocontroller-web.service`; #119, see
  [docs/WEB.md](../docs/WEB.md)): a local HTTP API for status, project diagnostics, recovery requests, logs, settings,
  agent roles, and `apply` (restarts the controller without a drain, #338). One administrator with password login. The installer enables and
  starts the web unit (outside `--install-only`). The web GUI (`web/`, #120) has Overview, account, Projects, Releases,
  Settings, AI provider, agent, model and MCP pages, with Sessions, Logs, Troubleshooting and Memory (#137) as described in
  their own sections of docs/WEB.md. Each release archive carries the compiled GUI as `web/dist/` (see docs/WEB.md).
- **Memory browser** (issue #137, see [docs/WEB.md](../docs/WEB.md#memory-page)): a Memory page that lists the
  repository and shared knowledge records with server-side paging, scope and status filters and text search, shows one
  record in full, and edits its title, trigger, lesson and (repository records) proof, or soft-deletes it after a
  confirmation. Writes send the loaded revision (a changed record is refused, never overwritten) and go through Engram's
  own PATCH and DELETE under the adapter lock; reads use a read-only adapter because the Engram 3.9.0 observation list and
  search routes have no offset or cursor. No bulk actions and no manual create.
- **Setup wizard** (issue #126, see [docs/WEB.md](../docs/WEB.md)): a first-run `/setup` stepper (GitHub, AI providers,
  models, agents, optional MCP servers, first project, finish) that reuses the existing pages and onboarding, derives its
  step from server state only, and blocks the project step until the required steps are done. An install with a configured
  project is not forced through the earlier steps: the wizard opens on Finish.
- **GUI management** (issue #124, see [docs/WEB.md](../docs/WEB.md)): GitHub connection through the `gh` device flow,
  onboarding through `onboarding.py add` in a transient unit (`--yes`, `--add-ruleset`, `--project-number`), a Projects
  view with pause/resume through the settings `enabled` flag and apply, project-detail Diagnose and confirmed Recovery,
  settings forms plus advanced JSON, a Releases view (proposals, qualification run, the exact owner approval phrase for
  display only) and the admitted backlog as read-only GitHub links. No approval, admission or gate bypass, no second
  backlog or state machine.
- **Bootstrap policy** (`bootstrap_policy.py`, `standards/GOLDEN_STANDARD.md`):
  versioned repository contract verified at the exact merged commit.
- **Golden Standard upgrades** (issue #129, `controller_standard.py`): with the global `standard_upgrades`
  setting on, one controller-created upgrade Issue per outdated project, worked on as normal backlog. No
  periodic audit, no downgrade and no remote settings change.
- **Release artifacts** (`release_artifacts.py`, `.github/workflows/release.yml`;
  published on GitHub since v1.0.0): reproducible `autocontroller-<tag>.tar.gz`
  and `SHA256SUMS` built from a git commit; the tag commit is qualified (green push
  CI, product qualification for feature releases; the controller also holds the tag while admitted Project work is open), built in the
  four supported containers, and published only after asset digest verification.
- **Lifecycle CLI** (`lifecycle.py` and its `lifecycle_*.py` parts; offline-tested; `update`/`rollback` between
  published releases not yet exercised, see below): `update` and `rollback`
  (verified release, stop without a drain for update and a drain for rollback, one kept previous release, health check, automatic
  rollback), `remove`, `uninstall`, `status`, `doctor` (both also per project:
  `status <project>`, `doctor <project>`), `recover <project>` (submits one
  request; the running controller alone executes it, see
  [OPERATIONS.md](../docs/OPERATIONS.md#recovering-a-project-with-recover)),
  `memory inspect`, and the refusal inside agent sessions.

## Non-goals

A second controller, OIDC or other external identity, multi-user accounts and RBAC (the web service is one administrator
only), a database service, Docker runtime requirement, own model/provider,
sandboxing agents, managing non-GitHub forges, desktop OSes or other Linux
distributions, unrestricted automatic adding of Issues to the Project (admission
is explicit; see `.agents/SECURITY.md`), bypassing protections.

## Explicit unknowns

- Fresh-VM onboarding with real GitHub authentication and real OpenCode services is
  not verified by automated checks (`docs/VALIDATION.md`). The disposable-VM suite
  performs fresh-VM installs, but live GitHub and OpenCode behaviour is not a release gate.
- Managed `update` and `rollback` have not yet been run between two published
  releases. Their GitHub download and digest checks are otherwise simulated in tests.
- The controller never updates itself; this is by design, not a gap.
- The agent refusal in lifecycle commands is a logical guard, not a sandbox.

## Compatibility obligations

- Python ≥ 3.11 standard library only; distribution `python3` on the four
  supported OS versions.
- Config keys in `config.example.json`, the install layout
  (`~/scripts/autocontroller`), the `autocontroller.service` unit, the memory
  grant CLI used by agents, PR markers (`Autocontroller-Repair-For:`,
  `Autocontroller-Repair-For:` only), selector result lines and the aggregate check
  name `required` are interfaces of running installations; change them only
  with migration and an authorized Issue.
- Recovery mailbox: `state/projects/<name>/recovery.request` (written by `recover`,
  consumed by the controller) and `state/projects/<name>/recovery.result` (written
  by the controller). Both are private, bounded JSON files; they are not a state store
  and `controller.db` has no schema change for them.
- Lifecycle and release interfaces: the startup readiness marker `state/ready.json`
  (bound to the controller pid and start ticks; required by update/rollback health checks),
  and the drain state files `state/drain.request`
  and `state/drain.ready` (the same names in the lifecycle parts and
  `controller_activation.py`); the config keys `update_repository` and
  `release.blocker_label`; the archive layout `autocontroller-<tag>/` with its
  `VERSION` and `MANIFEST.sha256` files; and the `release-blocker` label (used for controller repair Issues, not as a release gate).
