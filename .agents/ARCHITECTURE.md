# Architecture

## Components

| File | Role |
| --- | --- |
| `install.sh` | OS/systemd preflight, APT prerequisites, copies program files to the install root, links the user unit and CLI |
| `autocontroller.service` | systemd user unit (`NoNewPrivileges`, `UMask=0077`, private `RuntimeDirectory`) |
| `onboarding.py` | Interactive/resumable enrollment; CLI entry point |
| `autonomy-controller.py`, `controller_*.py` | Main loop, `ProjectWorker` per repository, GitHub/CI/merge/release orchestration, checkpoint recovery. `autonomy-controller.py` is the entry point (CLI, controller lock, startup and shutdown); the parts hold one concern each (see docs/ARCHITECTURE.md "Controller modules") |
| `opencode-project-safe.py`, `guard_*.py` | Wrapper around the pinned OpenCode CLI/API owning exactly one root session per task. The CLI and guarded run are in the wrapper; the guard logic is split into `guard_*.py` modules beside it (see docs/ARCHITECTURE.md "Guard modules") |
| `release_policy.py` | Pure release decisions (SemVer, release-type gates, approval identity, maintenance eligibility, Renovate identity, qualification validation and repair-label provisioning); release-notes prompt, output normalisation and validation |
| `release_artifacts.py` | Reproducible `autocontroller-<tag>.tar.gz` and `SHA256SUMS` from a git commit; validated extraction and verification; `qualify` CLI for the release workflow |
| `lifecycle.py`, `lifecycle_*.py` | Installed-controller lifecycle: agent guard, locks, drain handshake (rollback, recover, remove, uninstall), verified update (no drain) and rollback, remove, uninstall, status, doctor and memory inspect helpers. `lifecycle.py` is the only module callers import; the parts hold one concern each (see docs/ARCHITECTURE.md "Lifecycle modules") |
| `storage.py`, `storage_*.py` | SQLite controller state. `storage.py` is the only module callers import; the parts hold schema and migrations, one domain each, and the legacy import (see docs/ARCHITECTURE.md "Storage modules") |
| `state_copy.py` | Update-safety copy of controller state (plan, space check, SQLite backup, restore of exactly the copied files; refuses links and special files); called only by the lifecycle parts (`lifecycle_*.py`) |
| `bootstrap_policy.py` | Golden Standard version, bootstrap and upgrade prompts, and exact-commit contract verification |
| `dco.py` | DCO 1.1 sign-off: operator identity from the checkout's Git config, merge-message sign-offs, and the managed `prepare-commit-msg` hook |
| `management.py` | Web service management (stdlib only): `web-env install|verify` for the private hash-pinned venv, `serve` (replaces the process with the venv's `web_app.py`); config validation for `web`; the stdlib services (status, projects, logs, settings, roles, apply launch) and auth/session/CSRF logic |
| `web_app.py` | FastAPI/uvicorn adapter (venv only, `web-requirements.txt`): routes, sessions, security headers and SSE. Holds no business logic; errors map to HTTP in one place |
| `web-requirements.txt` | Hash-pinned FastAPI, uvicorn and their closure; installed only into `runtime/web-<sha12>/` |
| `autocontroller-web.service` | systemd user unit for the web service. Enabled and started by `install.sh` (outside `--install-only`), restarted by `update` (see `docs/WEB.md`) |
| `memory.py` | Engram runtime manager and agent-facing learning adapter |
| `managed_runtime.py` | Pinned OpenCode/Engram/ast-grep packages from `runtime.lock.json`: fetch, install, verify, isolated `serve`, and the client passthrough (`api`, `run`) |
| `managed-runtime-shell` | Shell for OpenCode tool commands run by the managed runtime; restores the caller's non-credential environment from `tool-env`; when the runtime owns it (`AUTOCONTROLLER_COMMAND_OWNER`), runs each command in a transient scope bound to the runtime unit (issue #362) |
| `autocontroller-runtime.service` | systemd user unit for the managed OpenCode server. `install.sh` and `autocontroller add` enable and start it before `autocontroller.service`, which `Requires=` it. After an activation imports OMO roles, the controller asks systemd to restart it once (`--no-block`) so it serves them |
| `runtime.lock.json` | Single source of truth for the pinned OpenCode, Engram and ast-grep versions, asset URLs, SHA256 and sizes |
| `standards/`, `skills/` | Packaged trusted prompts/contracts |
| `tests/` | Offline unittest suite with simulated GitHub/OpenCode/Engram |

## Data flow

1. systemd starts `autonomy-controller.py --config <install>/config.json`.
2. The controller validates config, takes a global lock, starts Engram via
   `memory.Runtime` and one thread per enabled project.
3. Each worker: reconcile checkpoint → bootstrap gate → Golden Standard version check (once per process, when
   authorized) → verified Renovate PRs →
   maintenance release check → orchestrator selection among Project Issues → task cycle.
4. A task cycle invokes the safe wrapper (`opencode run` as `orchestrator`),
   (an untouched green Renovate PR skips this step, issue #230)
   then polls GitHub for the linked PR, `required` checks on the exact head,
   merges without admin override, verifies push CI on the merge commit, closes
   the Issue and updates the Project.
5. Releases: one coordinator Issue per release → decision (Python gates, one AI call when due) → version and product qualification → approval from the controller's account for a feature → annotated tag at the exact SHA → native `release.yml` publishes → controller verifies.

## Storage

All outside repositories under the install root: `config.json` (the only desired configuration),
`state/controller.db` (all controller state: checkpoints, retries, executions, memory grants, quota, GitHub budget and counters; see docs/ARCHITECTURE.md "State storage"), `state/projects/<name>/` (per-project cycle logs), `state/memory/` (Engram generations, active pointer, failure marker),
`state/ready.json` (startup readiness of the running controller process: pid and start ticks; written after Engram and worker initialization, removed on startup and shutdown), `state/drain.request` and `state/drain.ready` (drain handshake between the lifecycle
commands and the running workers), `updates/` (`history.json` and the transition record `transition.json`),
`rollback/previous/` (the one kept earlier release), `rollback/incoming` (the snapshot during a transition), and `lifecycle.lock` /
`onboarding.lock` (operation locks).
The Engram socket lives in `/run/user/<uid>/autocontroller-memory/`.

## Deployment

User-level systemd service on a dedicated VM account. Program files are copied
by `install.sh`. The controller never updates itself. A user runs
`autocontroller update` or `rollback` from their own shell; agent sessions are
refused by an environment-marker guard (a logical guard, not a sandbox). Update
stops the controller at once (no drain, #338), verifies the release, swaps the
program files, and health-checks the service; a failed check rolls back automatically.
Rollback drains the workers first. Source
checkouts (including this repository) are never executed as the production
instance.

## Trust boundaries

- **GitHub content** (Issues, PRs, comments, branch names, fork PRs): untrusted.
  Renovate work requires the verified `renovate[bot]` Bot identity and a
  same-repository head; linked/repair/release PRs from forks are ignored.
  Project membership plus a nonterminal status authorizes scheduling.
- **Agents**: run with the controller user's privileges; not sandboxed. The
  controller independently verifies GitHub state rather than trusting agent
  claims.
- **Memory adapter**: logical scoping per repository, token-bound grant; not an
  OS security boundary.
- **Managed runtime** (used for all agent sessions, #118): `runtime serve`
  starts the pinned OpenCode server on loopback with a per-runtime password and
  an allow-listed environment, under the controller user. Named credentials
  (by the name rule) reach neither the server nor tool commands, but a secret
  with no credential-like name can reach `tool-env`. The secret file and
  `tool-env` are readable by the same uid, so the boundary is the uid, not the
  shell. The decision and details are in `docs/RUNTIME.md` ("Trust
  boundary").
  Data flow: `runtime.lock.json` → `runtime fetch`/`install` (SHA256 and size
  checked) → `<install>/runtime/` → `runtime serve` → `state/runtime/`.
- **Web service** (#119): listens on `web.bind` (default `0.0.0.0`) and trusts `X-Forwarded-*` only from peers in
  `web.trusted_proxies`. Web admin access is command execution as the controller user (see `.agents/SECURITY.md`). Every
  API route except health, setup,
  login and schema pages needs a session; mutations need JSON, a matching Origin and CSRF. Sessions are in memory
  and dropped on web restart. Writes go through the same lifecycle gates as the CLI (`lifecycle.lock`,
  `onboarding.lock`). `apply` runs as the transient unit `autocontroller-apply` via `systemd-run`, using `/usr/bin/python3`. See `docs/WEB.md`.
- **CI**: `required.yml` runs untrusted PR code only under `pull_request` with
  read-only `contents` permission and no secrets. Its CodeQL job can also write code-scanning results
  (`security-events`); GitHub withholds that from fork pull requests.

## Constraints

Stdlib only; atomic JSON writes with 0600/0700 permissions; bounded timeouts on
every subprocess; GitHub collections paginate with safety limits and fail
closed on truncation.
