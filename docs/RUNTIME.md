# Managed OpenCode runtime

AutoController ships a pinned, unmodified upstream OpenCode and Engram with each versioned release, and a managed launch path that runs them isolated from any personal OpenCode installation. This page covers the pinned versions, how they are installed and verified, the runtime configuration boundaries, how to update a pin, and what the tests cover.

**Status:** the managed runtime is installed and verified with the controller, and Engram already runs only the pinned binary. OpenCode agent sessions still use the operator's existing OpenCode V2 + Oh My OpenCode Slim service (see [INSTALLATION.md](INSTALLATION.md)). `autocontroller-runtime.service` is linked but not enabled or started. Production sessions switch to the managed runtime together with the native agents (issue #118). Until then the managed runtime provides no `orchestrator`, `fixer` or `oracle` agent, because it refuses plugins such as Oh My OpenCode Slim.

## Pinned components

`runtime.lock.json` is the single source of truth. For each component it records the upstream version, tag and commit, the release asset name and URL, the archive SHA256 and size, the single archive member that is installed, the binary SHA256 and size, and the license file.

| Component | Version | Upstream | Asset | License |
| --- | --- | --- | --- | --- |
| OpenCode | 2.5.1 | [anomalyco/opencode](https://github.com/anomalyco/opencode) | `opencode-linux-x64.tar.gz` | MIT, `licenses/opencode.txt` |
| Engram | 3.7.2 | [Gentleman-Programming/engram](https://github.com/Gentleman-Programming/engram) | `engram_3.7.2_linux_amd64.tar.gz` | MIT, `licenses/engram.txt` |

Only Linux amd64 is pinned, which matches the supported platforms. No fork and no patches are used. The binaries are never upgraded independently: OpenCode's auto-update is disabled, and Engram has no latest-release lookup. A different version arrives only with a different AutoController release.

## Packaging and installation

- The source archive `autocontroller-<tag>.tar.gz` contains the lock, the license texts and the launcher, but not the binaries. It stays byte-reproducible and within its size limit.
- The release job downloads each archive named by the lock in the built release, requires its SHA256 and size to match, and attaches it to the GitHub release as a separate asset. `SHA256SUMS` keeps listing only the source archive, so v1.x updaters keep working. The runtime assets are authenticated by the checksummed lock inside the source archive and by GitHub's asset digests.
- `install.sh` installs the packages before it copies any program file (`managed_runtime.py runtime install --target <install>`), so a failed download leaves the running install unchanged. It uses `AUTOCONTROLLER_RUNTIME_ARCHIVES` when set, else the archives next to the extracted release when every locked asset is there, else the pinned upstream URLs.
- `autocontroller update` fetches each runtime asset from the release, or from the pinned URL if the release lacks it, and checks the GitHub digest and the lock's SHA256 and size before the service is stopped. A v1.x updater installs the program files only: OpenCode stays absent until the next new-style update or `install.sh`. Engram repairs itself from the pinned URL at the health check (`memory.py` `pinned_binary`, at most 300 s). A failed update leaves the running install unchanged; it may leave an unused, already-installed versioned package directory under `runtime/`. Such leftovers are removed by the next committed update or rollback.
- The pin must be rechecked at every release. An Engram newer than 3.7.2 already in production makes startup refuse, because the pinned Engram refuses newer data.
- Packages live in `<install>/runtime/<component>-<version>-<sha12>/`, each with its binary (mode 0700) and its `LICENSE`. Only the locked member is extracted; links, devices, duplicates, oversized members and other archive members are refused or ignored. Package directories are versioned, so a rollback finds its own.
- Garbage collection: after a committed update or rollback, `runtime/` directories named `opencode-*` or `engram-*` are removed unless the active `runtime.lock.json` or the rollback snapshot's `runtime.lock.json` names them. Other entries (for example `.stage-*`) are left alone. If the active lock is missing or invalid, or the rollback lock is present but unreadable or invalid, nothing is removed.
- `python3 managed_runtime.py runtime verify` checks both installed binaries against the lock (size, mode and SHA256). `autocontroller doctor` runs it too.

## Launch path and service

`managed_runtime.py` is the only supported way to start the pinned OpenCode:

- `runtime serve` (the `autocontroller-runtime.service` `ExecStart`) verifies both binaries, starts `opencode serve` on `127.0.0.1` with a random port and a per-runtime password, and requires `/api/info` to report the pinned version. It then writes `server.json` (URL, PID, process start time, version, binary SHA256; mode 0600) and removes it on shutdown. Clients treat the server as live only while the PID's current start time matches the recorded one, so a reused PID never counts. The API is loopback only and password-protected.
- `api ...` and `run ...` pass through to the running server with the URL and password from the state directory. If no server is running they exit 69 and never start one.
- `serve`, `web`, `service`, `upgrade` and `uninstall` are refused. `runtime install|fetch|verify|status` are the launcher's own commands.

## Runtime configuration boundaries

| What | Where | Owner |
| --- | --- | --- |
| Packages (binaries, licenses) | `<install>/runtime/` | Release; replaced only by update |
| Runtime state root | `<install>/state/runtime/` (or `AUTOCONTROLLER_RUNTIME_STATE`) | Managed runtime |
| OpenCode config: providers, models, permissions | `state/runtime/config/opencode.json` | Operator |
| OpenCode data, state, cache | `state/runtime/{data,state,cache}/` | Managed runtime |
| Isolated HOME for OpenCode | `state/runtime/home/` | Managed runtime |
| Server password, `server.json` | `state/runtime/secret`, `state/runtime/server.json` | Managed runtime |

Rules:

- Every managed OpenCode process gets the isolated HOME and XDG directories and its own config directory, so a personal `~/.config/opencode`, `~/.local/share/opencode`, personal skills, `~/.claude` and personal credentials are not read, and are not written.
- An inline configuration forces `update: disable`, `share: disabled` and the shell used by the shell tool. The managed `opencode.json` must not declare plugins and must not set `update` to anything but `disable`; the launcher refuses to start otherwise. Model metadata comes from the pinned binary only (`OPENCODE_DISABLE_MODELS_FETCH`).
- **Plugins.** The managed config refuses plugins, but OpenCode still loads a project's own plugins: `plugin`/`plugins` in the project's `opencode.json(c)` or `.opencode/opencode.json(c)`, and any file under `.opencode/plugin(s)`. Only the launcher's `run` passthrough refuses to start when a directory on the path from the working directory to the outermost `.git`/`.hg` root has them (see "Project plugin preflight" below; no `--dir` exists in OpenCode 2.5.1). Refusal happens before any OpenCode process starts, and before any config is written.
  - **Not enforced:** the server API itself still honours project plugins. A raw client (`opencode run --server <url>`) in such a repository loads the local plugin into the managed server, and `tests/test_real_runtime_e2e.py` pins that behaviour. Production activation (issue #118) must close this server-side before any switch.
  - Checked against the pinned binary and not usable: `OPENCODE_PURE` does not stop the plugin; `OPENCODE_DISABLE_PROJECT_CONFIG=1` stops it but also drops the project's `AGENTS.md`; relative (`AGENTS.md`, `./AGENTS.md`) and glob (`**/AGENTS.md`) `instructions` entries do not restore it. Only an absolute path to the exact project file does, and the server's config is fixed when it starts, so it cannot follow each project.
- **Project instructions.** The project's `AGENTS.md` is loaded from the working directory. Project-level OpenCode config is not disabled; the inline configuration takes precedence for the forced keys.
- **Server environment.** The server environment is an allow-list (`SERVER_ENV_ALLOW` in `managed_runtime.py`): locale, `TZ`, `TERM`, identity, temp dir, CA bundle, proxy variables, `PATH`, and the managed state path. Every other caller variable is dropped from the server.
- **Named credentials (one rule).** `is_credential_env` in `managed_runtime.py` matches credentials by name: names containing `API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `ACCESS_KEY`, `PRIVATE_KEY` or `CREDENTIAL`; the prefixes `AWS_`, `AZURE_`, `ANTHROPIC_`, `OPENAI_`, `OPENROUTER_`, `VERTEX` and `GOOGLE_APPLICATION_CREDENTIALS`; and the exact names `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` and `GITHUB_ENTERPRISE_TOKEN`. Named credentials in the caller's environment are visible to neither the server nor tool commands, and are never written to disk. Tools rely on HOME-based logins: `gh` and `git` use the operator's persistent login under the real HOME, which onboarding already requires (it refuses `GH_TOKEN`/`GITHUB_TOKEN`).
- **Unmatched secrets.** The rule is by name, so a secret with an unmatched name (for example `DATABASE_URL` with a password in it) is not dropped from tool commands. It can reach `tool-env`, which is mode 0600 and is read only by the shell. It never reaches the server. Do not rely on the name rule for secrets that carry no credential-like name.
- **Tool environment.** Other dropped caller variables (`SSH_AUTH_SOCK`, `GIT_*`, `MISE_*`, `XDG_RUNTIME_DIR`, `EDITOR`, `DBUS_*`, and so on) are written to the private `state/runtime/tool-env` (mode 0600) by `runtime serve` only. The writer skips any name that is not a plain shell identifier, any `BASH_FUNC_*` export, bash read-only names (`SHELLOPTS`, `BASHOPTS`, `BASH_VERSINFO`, `EUID`, `PPID`, `UID`), and any value with a newline or NUL, so a bad caller variable cannot break tools or run code. `managed_env` always sets `AUTOCONTROLLER_RUNTIME_STATE` to the resolved state dir, so the default `<root>/state/runtime` path works the same as an explicit one. Client passthroughs (`api`, `run` against the managed server) never rewrite tool-env, so a later client cannot change the environment of tools the running server executes.
- **`run --standalone`.** A standalone run sets `AUTOCONTROLLER_RUNTIME_STATE` to empty, so its tool commands never source a tool-env left by `serve`. They get the managed HOME and XDG (under `state/runtime/home`, not the operator's HOME) and none of the caller's other variables (no `SSH_AUTH_SOCK`, `GIT_*`, `MISE_*`). Use the managed server for tools that need those.
- **Tool commands** run through `managed-runtime-shell`. It restores the real HOME and XDG variables and the non-credential caller variables from `tool-env` (XDG_RUNTIME_DIR and other XDG names are restored; only the five managed names are handled by the HOME/XDG step). It refuses a `tool-env` that is a symlink, not a regular file, or outside the state dir (exit 70), refuses a relative `AUTOCONTROLLER_RUNTIME_STATE` (exit 70), refuses any restored credential name, and removes the managed markers and both OpenCode passwords.
- **Project plugin preflight.** The launcher's `run` refuses when any directory from the cwd up to the outermost `.git` or `.hg` ancestor (or up to `/` with no repository) has a `.opencode/plugin(s)` file or a `plugin`/`plugins` key in `opencode.json(c)` or `.opencode/opencode.json(c)`. Nested repositories do not hide an outer-root plugin, because OpenCode uses the outermost root.
- **Trust boundary (S1, input to #118).** The env vars are removed from the server and from tool commands, but the secret file (`state/runtime/secret`) and `tool-env` are readable by the same user, and a tool command runs as that user and can drive the managed API. The boundary is the uid, not the shell. Production activation (#118) must decide how tools reach the managed API before the switch.
- Persistent state is never inside a package directory, and packages are never inside `state/`.

## Updating a pinned version

1. Pick a stable upstream release. Download the Linux amd64 asset and confirm its SHA256 against the digest GitHub reports for it.
2. Extract the binary. Record the asset URL, archive SHA256 and size, binary SHA256 and size, the tag and the tag's commit in `runtime.lock.json`. Check the upstream license and update `licenses/<component>.txt` and [THIRD_PARTY.md](../THIRD_PARTY.md) if it changed.
3. Run `python3 managed_runtime.py runtime fetch --out DIR`, then `runtime install --archives DIR` and `runtime verify`.
4. Run the full suite (`mise run ci`). The real-runtime E2E suite runs the new binary and will expose changed CLI, API, event or tool contracts.
5. Ship it as a normal reviewed PR. Engram data is migrated forward on the first start of the new version, and an older pinned Engram refuses to open newer data.

## Test coverage

- `tests/test_managed_runtime.py`: offline unit tests of lock validation, package installation (only the locked member, checksum and link refusals, idempotence), binary verification, environment isolation, config refusals, client passthrough and the shell wrapper.
- `tests/test_real_runtime_e2e.py`: the real pinned OpenCode, started through `managed_runtime.py runtime serve`, against a local deterministic OpenAI-compatible fixture (`tests/llm_fixture.py`). Only the model is simulated. Real Git, filesystem and shell are used in temporary repositories, with a temporary poisoned personal HOME. External network is blocked through unreachable proxies, and no API key or AI quota is used. Cases: startup, shutdown and the exact pinned artifact; isolation and `AGENTS.md`; a guarded cycle through the real `opencode-project-safe.py`; session resume; the shell, grep, read, write and edit tools; SSE event order; interruption of a running session; provider quota (429) and invalid-request (400) errors.
- Required CI (`regression.yml`, `mise` job) fetches, verifies and installs the exact pinned archives before `mise run ci`. Release qualification does the same in all four distribution containers. The suite fails, rather than skips, when the packages are missing.
- `tests/test_memory.py`: Engram is staged only from the pinned binary; upgrade, refusal of newer data, tampered binaries and bundle repair.

Not covered: real provider behaviour and real model output, Oh My OpenCode Slim or native agents on the managed runtime (issue #118), the wrapper's `--interrupt-owned` path against the real server, and `autocontroller-runtime.service` under real systemd.
