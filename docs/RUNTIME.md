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
- `install.sh` installs the packages after the program files. It uses `AUTOCONTROLLER_RUNTIME_ARCHIVES` when set, else the archives next to the extracted release when every locked asset is there, else the pinned upstream URLs.
- `autocontroller update` fetches each runtime asset from the release, or from the pinned URL if the release lacks it. It checks the GitHub digest and the lock's SHA256 and size, then installs with the new release's own launcher. All of this happens before the service is stopped, so a failure changes nothing.
- Packages live in `<install>/runtime/<component>-<version>-<sha12>/`, each with its binary (mode 0700) and its `LICENSE`. Only the locked member is extracted; links, devices, duplicates, oversized members and other archive members are refused or ignored. Package directories are versioned, so a rollback finds its own. Old package directories are not yet removed automatically.
- `python3 managed_runtime.py runtime verify` checks both installed binaries against the lock (size, mode and SHA256).

## Launch path and service

`managed_runtime.py` is the only supported way to start the pinned OpenCode:

- `runtime serve` (the `autocontroller-runtime.service` `ExecStart`) verifies both binaries, starts `opencode serve` on `127.0.0.1` with a random port and a per-runtime password, and requires `/api/info` to report the pinned version. It then writes `server.json` (URL, PID, version, binary SHA256; mode 0600) and removes it on shutdown. The API is loopback only and password-protected.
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
- Project instructions are preserved: the project's `AGENTS.md` is loaded from the working directory. Project-level OpenCode config is therefore not disabled, but the inline configuration takes precedence over it for the forced keys.
- Tool commands run through `managed-runtime-shell`, which restores the caller's real HOME and XDG variables (so `git`, `gh` and `mise` behave normally) and removes the server password and managed OpenCode variables.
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
