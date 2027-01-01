# Disposable VM lifecycle suite

`vmtest/` boots a fresh, pinned, official cloud image of Debian or Ubuntu inside a
QEMU guest and runs the controller's install and systemd lifecycle against it. The
`fresh` scenario covers clean install, Engram failure and recovery, logout and reboot
persistence, an Engram upgrade rollback, a crash, and a repeated install. The `upgrade`
scenario takes an installed v1.1.1 controller to v2.0.0 and back to v1.1.1, with a reboot
in between (see "Upgrade scenario"). They exist to cover what the offline suite and
container matrix cannot: real systemd user managers, lingering, APT installation and
reboot survival.

**Disposable VM only.** The guest runs with passwordless `sudo` for the harness users.
Never run `vmtest` on a production host, on a host with an installed controller, or
against real GitHub credentials. The harness never reads or writes `~/scripts/autocontroller`.

## Status

The workflow (`.github/workflows/vm-lifecycle.yml`) runs on GitHub on every push to main, on a
weekly schedule and by manual dispatch. It is not a required PR check. A feature release uses only a successful run on
the exact candidate commit as evidence (see [RELEASE_QUALITY.md](../.agents/RELEASE_QUALITY.md)); an
older or partial run is not evidence for a later candidate.

## Prerequisites

- Linux x86_64 host with `qemu-system-x86` and `qemu-utils` (`qemu-img`), `ovmf`
  (UEFI firmware), `openssh-client`, `python3` ≥ 3.11 and `git`.
- Network access on the first run, to download the pinned images (cached by digest afterwards).
  Downloads start at `https://cloud.debian.org` or `https://cloud-images.ubuntu.com`. Those hosts may
  redirect to vendor mirrors; integrity comes from the pinned digest, not from the host name.
  Any image that fails the digest is discarded.
- About 12 GB of free disk space and 2 GB of guest RAM plus host overhead.
- `/dev/kvm` is required in CI. Locally, `--accel tcg` (software emulation) runs without it; it is much slower and not measured (see below).

## Run locally

```sh
python3 -m vmtest.harness validate-manifest     # offline: validate vmtest/images.json
mise run web                                    # builds web/dist, which prepare-packages needs
python3 -m vmtest.harness prepare-packages --commit "$(git rev-parse HEAD)" --web-dist web/dist --out /tmp/vmtest/packages
python3 -m vmtest.harness run --distro debian-13 \
  --artifacts /tmp/vmtest/art-debian-13 --packages /tmp/vmtest/packages --cache ~/.cache/vmtest --accel auto
```

`run` needs `--packages`, the directory that `prepare-packages` writes. `prepare-packages` builds the two candidate
releases from the checked-out commit and fetches the pinned baseline, so it needs a clean checkout at that commit
(no modified or staged tracked files) and network access. `--scenario` is optional and accepts `fresh` (the default)
or `upgrade`. The upgrade scenario is described below.

`--distro` is one of `debian-12`, `debian-13`, `ubuntu-24.04`, `ubuntu-26.04`.
`--accel` is `auto` (KVM if `/dev/kvm` is readable and writable, else TCG), `kvm` or `tcg`.
The exit code is 0 only if every step passed; `report.json` has the per-step detail.

### Docker recipe (used for the recorded local runs)

When the host has no QEMU, no `kvm` group membership and no `sudo`, run the suite in a
disposable container. Only the checkout is mounted read-only:

```sh
docker run --rm --device /dev/kvm \
  -v "$PWD":/src:ro -v /tmp/vmtest:/work debian:13 bash -c '
    set -euo pipefail; export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q --no-install-recommends qemu-system-x86 qemu-utils \
      openssh-client python3 git ca-certificates ovmf
    cd /src && python3 -m vmtest.harness run --distro debian-13 \
      --artifacts /work/art-debian-13 --packages /work/packages --cache /work/cache --accel kvm'
```

Drop `--device /dev/kvm` and use `--accel tcg` to run locally without KVM. CI always runs `--accel kvm`. The harness does not copy the checkout into the guest:
it installs the packaged `v2.0.0` candidate archive built by `prepare-packages`, so editing the
checkout while a run is in progress is safe.

## Accelerator: KVM versus TCG

| | KVM | TCG |
|---|---|---|
| Requires | `/dev/kvm` readable and writable | nothing extra |
| Observed boot to SSH | 28–35 s (local KVM runs) | not measured |
| Observed full run | about 6 minutes on debian-13 run 8 (local KVM) | not measured; expected much longer |
| Boot budget | 900 s | 1800 s |

**CI requires KVM.** The `vm` job runs `--accel kvm` and fails at the start of its KVM step when `/dev/kvm`
is absent. CI does not fall back to TCG. TCG is software emulation, available locally through `--accel tcg`
only. Its runtime has **not** been measured and is far slower; a TCG run is not evidence for CI.

The worst case is a sum of the bounded waits in the code, not a measured runtime. Each scenario has its own
boot budget (900 s on KVM) and its own waits. The `vm` job runs the two scenarios one after the other, so
its worst case is the sum of both.

On KVM (scale 1), counting each bounded wait once (`tests/test_vm_harness.py` computes it from the code):

- `fresh`: 900 s boot and 12020 s of waits, 12920 s in total.
- `upgrade`: 900 s boot and 6315 s of waits, 7215 s in total. The waits are the shared preconditions, the v1.1.1
  readiness, the settled wait after the update (900 s, plus the 15 s PID stability interval), the reboot helper
  with its web and readiness waits, and the rollback readiness wait. The numbers are named constants in
  `vmtest/scenario_upgrade.py`, which the budget test reads.

Together that is 21413 s, about 357 min, including the command-scope step (1278 s worst case, see the table). The `vm`
job limit is 360 min (the GitHub-hosted maximum), so the job has about 3 min to spare. Under TCG the scale is 3 and the boot budget 1800 s; TCG is not a CI option.

The budget test in `tests/test_vm_harness.py` reads the accelerator from the workflow and fails on `auto` or
`tcg`. It requires exactly one harness call per scenario, each `--accel kvm`, and fails if a scenario is
missing or repeated. It fails when the worst case exceeds the job's `timeout-minutes`.

## Scenario

Steps run in order. The first failure skips later steps. `j` always runs.

| Step | What it proves |
|---|---|
| boot | SSH as `vmadmin` answers using the pinned host key injected through NoCloud |
| stage release | The packaged `v2.0.0` candidate archive (built from the checked-out commit by `prepare-packages`) is written to `tester`, its SHA-256 is checked against the digest `load_packages` re-verified, and it is extracted. Every `install.sh` in the run executes from that extracted release directory |
| a preconditions | Bounded wait (scaled under TCG) until cloud-init's runcmd marker exists, both dpkg locks are free (probed with POSIX `fcntl.lockf`), and `apt-daily`, `apt-daily-upgrade` and `unattended-upgrades` are not active. Then: expected OS release, PID 1 is systemd, git/gh/mise/Engram/OpenCode absent before install |
| b installer negatives | `install.sh` refuses root and bad arguments with exit 2. The former "OpenCode missing on `PATH`" refusal no longer exists: the installer provisions the pinned OpenCode itself, so that negative was dropped, not replaced |
| b no opencode stand-in | No stand-in is installed at `~/.opencode/bin/opencode` (the personal-OpenCode location, which the controller never reads). The step asserts that path is absent |
| c clean install | Full APT install of git/gh/mise, linger enabled, unit linked; `install.sh` exits 0 with the web setup message and starts only the runtime (the controller is not active). Then `autocontroller add` with a placeholder `GH_TOKEN` is refused with exit 1 before any GitHub contact |
| d stand-in project | Harness-written `config.json` (no `bootstrap_issue`) and stand-in project, gh installed |
| d first-install failure | After a normal repeated install, the pinned Engram bundle is made unusable (`runtime/` replaced by a plain file) and `active.json` is moved aside if present; the service exits 70 and fails closed, the failure marker exists, and no controller-origin gh calls happen during the window |
| d recovery | After the bundle and `active.json` are restored, the step waits until the restarted controller has completed startup (failure marker removed) before running the checks. Engram is healthy, the controller runs as `tester` with `NoNewPrivileges`, and controller-origin gh calls (including `project view`) appear. `autocontroller-runtime.service` is active. No model session ran: the controller journal has no `starting … #` line (a paid run logs one) and the managed runtime's `GET /api/session` list is empty |
| d marker cleared | `startup()` removes the failure marker after successful startup |
| e logout | Terminates every `Class=user` login session of `tester` (a harness-held login is used); linger is kept, the controller PID is unchanged, and `autocontroller-runtime.service` is still active |
| f reboot | After a real reboot the boot ID changed, no tester login session is open, and both `autocontroller-runtime.service` and `autocontroller.service` are active through lingering |
| g upgrade rollback | With the pinned bundle unusable and an older active version forced (`v0.0.1`), the upgrade is refused fail-closed: the controller exits 70, the active generation and its data stay unchanged, no candidate is committed, and the upgrade-failure metric and journal record it. The bundle and the original pin are restored, and the service returns on the pinned runtime |
| h crash recovery | Killing the Engram process makes the controller exit; systemd restarts it, the startup finishes, and `memory --health` is healthy again |
| i repeated install | `install.sh` while active is refused; `--install-only` leaves `config.json` and `active.json` byte-identical |
| k independence | Restarting the web unit keeps the controller and runtime PIDs and changes the web PID; stopping the controller keeps the web and runtime units active with unchanged PIDs; the controller is started again and becomes ready: `state/ready.json` names the current MainPID, no failure marker exists and `autocontroller memory` reports ok |
| k no personal setup | No OpenCode binary, config or data directory for `tester` and no `opencode` on `PATH`. Checked again after the update and after the rollback |
| k fixture and gh | The release fixture (`v2.0.0`, `v2.0.1`, latest `v2.0.1`) is served by the guest `gh` stand-in. `update_repository` in `config.json` (mode `0600`) points at the fixture repository, and the controller restarts |
| k web sign-in | An admin is created from inside the guest with a password generated at run time, sent on stdin to the stdlib client `vmtest/guest/web_client.py`. The setup token file is removed afterwards |
| k web update | `GET updates/available` reports `v2.0.1`; `POST updates/update` with that tag returns 202; the transient `autocontroller-update` unit outlives the web restart; the bounded poll ends `completed`; installed VERSION is `v2.0.1`; all three units are active; the transient unit is gone; no `updates/transition.json` or `rollback/incoming` remains |
| k web rollback | `POST updates/rollback` with `restore_state` false returns to `v2.0.0` with the same checks |
| l command scopes (issue #362) | Commands go through the pinned server's model-free session shell route (`POST /api/session/:id/shell`), so they start from the managed server environment. The route returns only when the command has ended, and it returns 204 even if the wrapper refuses to run, so every check reads the command's own output file. The held scope is found by a bounded poll (20 tries, 0.5 s apart, 20 s timeout) rather than a fixed wait. Checks: a command's cgroup is a command scope under `autocontroller-commands.slice`, outside the runtime cgroup; a held command's scope has the neutral `Description`; the sentinel is in neither the scope name nor the Description, and not in the user journal (`journalctl --user`). The journal check does not cover the OpenCode server's own stored session data or logs, which the step does not read. Exit status and stdin pass through the wrapper, called directly as the unit's environment would call it. A 200 MiB child against a 64 MiB scope limit gives the wrapper's own-limit line on stderr and exit 137, and the runtime stays active; a plain `kill -KILL` gives 137 with no OOM line. Five 30 MiB commands run at once under a 128 MiB slice limit: at least one exits 137, and each such exit prints the shared-pressure line and never the own-limit line. Cancellation, two checks: `DELETE /api/shell/:id` on a running session command leaves its whole process group empty (the shell id is found in `GET /api/shell` by the command text); and a command that traps TERM is sent SIGTERM to its own process group, the trap runs, and the group is empty afterwards. A background descendant dies with a runtime restart (the PID changes), a plain stop, and a `SIGKILL` of the server's main process (`systemctl kill --kill-whom=main`). The controller `Requires=` the runtime, so the plain stop also stops the controller; the step starts both units again. After the stop, and after the kill (once the runtime's own restart has come back), the controller must be active. Operator drop-ins are written for the step and removed after it. The step creates one session and makes no model request |
| j collect | Gathers the journal, unit status, memory state, stand-in logs and cloud-init. Any failed or empty mandatory file fails the step |

## Upgrade scenario (`--scenario upgrade`)

The upgrade scenario takes an installed v1.1.1 controller to v2.0.0 and back, with a reboot in between. It runs
after the fresh scenario in the same CI job. Steps run in order, as in the fresh scenario.

| Step | What it proves |
|---|---|
| boot, stage | As in the fresh scenario; the v2.0.0 candidate archive is staged for `tester` |
| a preconditions | As in the fresh scenario |
| b1 stage baseline | The v1.1.1 release archive is written to `tester`, its SHA-256 is checked against the pinned digest, and it is extracted |
| b2 prerequisites, stand-ins and config | APT installs `git` and `python3-venv` as root (`python3-venv` is the documented V1.1→V2 prerequisite, `docs/MIGRATION.md`). The project checkout, the gh stand-in, the opencode stand-in and `config.json` are written. The personal OMO config is written for the V2 role import |
| b3 pre-seed Engram | A pinned Engram v3.7.2 generation is created through the v1.1.1 `memory.py` install path, and `active.json` names it. See the stand-in note below |
| b4 v1.1.1 install | The full v1.1.1 `install.sh` runs with the existing config kept. Its exit is 0, linger is on, and `state/ready.json` names the current MainPID. The first start does not install or upgrade Engram |
| c seed memory | One observation is recorded through the installed v1.1.1 `memory.py` grant and `record` CLI, while the v1.1.1 controller runs. The grant row is removed, no failure marker exists, and `memory inspect` finds the entry |
| d update to v2.0.0 | `onboarding.py update --install-root` from the extracted candidate runs with `~/.local/bin` first on PATH (the login-shell equivalent). Then one bounded settled wait: roles imported, runtime and controller active, `ready.json` for the current MainPID, and the same MainPIDs seen again 15 s later |
| e post-update checks | VERSION is v2.0.0 at the candidate commit. `active.json` names the Engram version of the installed V2 `runtime.lock.json` (read at run time). The record is readable, `config.json` is byte-identical, and no transition or rollback record is left. The units are active, enabled and linked. The roles are as seeded, the personal trees are identical and no model session ran |
| f reboot | The reboot helper, then the web unit, `ready.json`, roles, the record and the personal trees again |
| g rollback | `autocontroller rollback --yes --restore-state` to v1.1.1. VERSION is v1.1.1, `config.json` is byte-identical to the pre-update digest, the record is readable, the runtime and web units are `not-found`, inactive and unlinked, and the personal trees are identical |
| j collect | As in the fresh scenario |

**Two runs per CI job.** The `vm` job runs `--scenario fresh`, then `--scenario upgrade`, each with `--accel kvm`. The
upgrade step runs when the fresh step failed, so both results exist for a failed distro. It is skipped when an earlier
setup step failed. The job fails if either scenario fails.

**Artifacts.** Each scenario writes its own directory, so the upload has two subtrees per distro:
`vm-lifecycle-<distro>/fresh/` and `vm-lifecycle-<distro>/upgrade/`, each with its own `report.json`, `run.json`,
logs and `guest/`.

**Stand-ins in the upgrade scenario.** Besides the gh and update-source stand-ins used by fresh:

- The opencode stand-in at `~/.opencode/bin/opencode` is byte-identical to the one v1.1.1 uses. `install.sh` requires
  `opencode` on PATH, and the personal location is watched by the personal-config manifest.
- The Engram v3.7.2 generation is **pre-seeded, not looked up live**. v1.1.1 always looks up the latest Engram release
  when it starts, so a live run would install whatever is newest that day. A V2 `engram_pin_gate` would then refuse,
  and the result would depend on the day. The pinned generation (`BASELINE_ENGRAM` in `vmtest/baseline.py`, archive and
  binary SHA-256 checked) keeps the run deterministic. The seed writes `active.json` and the `checked-boot` marker for
  the current boot, so `Runtime.startup` skips the lookup. v1.1.1's own live lookup and Engram install are therefore
  not exercised.

**Guest-only exception: the memory grant token.** The seed step `c` passes the short-lived memory grant token to
`memory.py --token … record` in argv. This is v1.1.1's published CLI, which has no other input path. The exception is
limited to the disposable guest: the token never reaches the host, a log, a step detail or an artifact. The seed
script clears its grant in a `finally`. The module docstring of `vmtest/scenario_upgrade.py` states the exception.

**Not claimed.** No upgrade VM run has passed yet. This section describes the scenario's design and the checks in
its code. A passing run of the upgrade scenario on a CI runner is required before any claim about it.

## Real versus stand-in

| Component | Status in the VM |
|---|---|
| APT packages (git, python3, sudo, systemd user manager) | Real |
| GitHub CLI | Real from the vendor APT repository (`cli.github.com`) for the installer; a deterministic **stand-in** replaces the controller's `gh` on PATH after install |
| mise | Real, from the vendor APT repository (`mise.jdx.dev`) enabled via extrepo |
| systemd user manager, lingering, logout, reboot | Real |
| Engram release binary | Real, the pinned `engram` v3.9.0 from `runtime.lock.json`, installed by `install.sh` through `managed_runtime.py runtime install` (pinned download, SHA256 verified). `memory.py` only runs the verified bundle copy and never downloads Engram itself. In the upgrade scenario the v3.7.2 generation is pre-seeded instead of installed by the first start (see "Upgrade scenario") |
| OpenCode | **Real, pinned** OpenCode 2.5.1 from `runtime.lock.json`, run by `autocontroller-runtime.service` (`managed_runtime.py runtime serve`). The suite configures no provider and starts no model session: the managed config holds no provider, provider credentials are dropped from the environment, and the controller's idle cycle on an empty board makes no call (see below). No stand-in is installed |
| AutoController release (`v2.0.0` install, `v2.0.1` update) | **Real** packaged archives from `release_artifacts.py build` at the checked-out commit, installed by `install.sh` from the extracted archive |
| AutoController update source | **Stand-in** `gh` serves a read-only fixture (`example-owner/autocontroller`, `gh_releases.py`) of those archives; the installed `config.json` points at it with `update_repository`. No GitHub request is made |
| GitHub API used by the controller | **Stand-in** `gh`: answers the Project, pull-request and release reads it uses, refuses everything else with exit 4 |
| GitHub authentication, onboarding against live GitHub | **Not exercised** |

The installer's capability probe runs `gh project link --help` and
`gh pr checks --help | grep -- --json`. The stand-in answers both, so the installer
keeps the stand-in and does not replace it with real gh from APT. The guest log
`gh-calls.log` separates installer probes (`cli` origin) from controller calls
(`svc` origin, set when `INVOCATION_ID` is present). Only `svc` lines count as
controller activity.

## Injected failures

- `runtime/` under the installed controller replaced by a plain file, with the real package
  moved aside and restored afterwards, to make the pinned Engram bundle unusable (steps d and g).
  No `/etc/hosts` entry is changed; the guest's network is not blocked.
- `active.json` moved aside with `mv` for the first-install failure (step d) if it exists (it is
  absent when the first install has not written it yet, and nothing is moved then). It is moved
  back afterwards with its original owner and mode preserved; no copy is made.
- Killing the Engram process with `SIGKILL` (step h).
- A real `systemctl reboot` (step f).
- `loginctl terminate-session` on `tester` login sessions (step e).
- Rewriting only the `version` field of `memory/active.json` through the guest helper
  `set_active_version.py` to force a refused upgrade (step g). The generation pointer is never touched.

A `systemctl --user stop` that interrupts a startup in progress can leave the unit `failed` (exit 70) instead of `inactive`. The harness accepts `failed` as stopped and clears it with `reset-failed` (`_stop_service` in `vmtest/scenario_persist.py`).

## Artifact layout

`--artifacts DIR` receives (in CI, `<distro>/fresh` and `<distro>/upgrade`, one set per scenario):

- `report.json`: `distro`, `scenario` (`fresh` or `upgrade`), `accel` (resolved `kvm` or `tcg`), `qemu_version`, the
  `integration` real/stand-in lists of the scenario that ran, `overall`, and per step `name`, `status`
  (`passed`/`failed`/`skipped`), `duration` and `detail`.
- `run.json`: the resolved image entry, base image file name, accelerator and qemu version.
- `serial.log`: guest serial console (one `Linux version` line per boot).
- `qemu-stderr.log`: qemu's stderr, copied on exit.
- `failures/NN-<step>.txt`: exception and traceback for each failed step.
- `guest/`: collected guest state (journals for the controller and runtime units, unit status,
  memory state, gh stand-in log, install output, cloud-init log, `boot.txt`).

The harness does not scan artifacts automatically. Before sharing them, check them for
keys and tokens yourself (the recorded local runs were scanned by hand for common key and
token patterns with no hits).

## Image pin refresh

1. Pick a new official build from `cloud.debian.org` or `cloud-images.ubuntu.com`. Do not
   use other mirrors.
2. Download it and compute its digest, using the algorithm listed in `images.json`
   (SHA-512 for Debian, SHA-256 for Ubuntu). Compare it with the vendor's published checksums.
3. Update `url`, `algorithm`, `digest`, `format` and `os_release` in `vmtest/images.json`.
4. Run `python3 -m vmtest.harness validate-manifest` and `bash scripts/offline-tests.sh` (an agent runs the full suite only after oracle approval of the committed tree, see `.agents/TEST_STRATEGY.md`, "Commands").
5. Run the affected distro end to end and record the result in `docs/VALIDATION.md`.

The cache is keyed by digest, so a changed pin never reuses an old file.

## Safety

- Disposable VM only. Passwordless `sudo` exists only inside the guest, for `tester` and
  `vmadmin`; it is never configured on the host.
- Host commands are limited to `qemu-system-x86_64`, `qemu-img`, `ssh-keygen`, `ssh`, `git`
  (`prepare-packages` builds from the checked-out commit) and one `urllib` HTTPS download of the
  pinned image, all as argv lists with timeouts.
- The guest SSH forward is bound to `127.0.0.1` only. QEMU has no display and no
  remote graphics. The seed server listens on `127.0.0.1` and serves one fixed
  NoCloud payload. The guest learns the seed URL from the SMBIOS serial
  `ds=nocloud-net;s=http://10.0.2.2:<port>/`. The `nocloud-net` name is required by
  cloud-init 22.4.x (debian-12); newer releases accept it as an alias.
- **Network exposure:** the user-mode network runs with `restrict=off`, so the guest can reach
  host loopback services through `10.0.2.2`. While it runs, the guest executes internet-sourced
  code with passwordless sudo. Run the suite only on a disposable host or container with no
  sensitive local services. A stricter `restrict=on` with a guestfwd for the seed server
  was not adopted, because apt and Engram downloads need general outbound access.
- Ephemeral keys are generated per run in a temporary directory. No passwords are set.
- The guest never receives a checkout. It receives only the release archives `release_artifacts.py build` writes
  from git commit objects, plus the fixture the host builds from them, and the fixture is served by a read-only stand-in.

## Limits

- amd64 only. arm64 is not covered.
- Live GitHub authentication, Project provisioning, branch protection, real CI, and
  the Renovate App are not covered.
- Live OpenCode sessions, provider quotas and model behaviour are not covered.
- Onboarding against live GitHub is not covered. The harness writes `config.json`
  directly instead of running onboarding.
- The stand-ins are deterministic and only answer the calls the scenario needs.
- CI runs KVM only. TCG timings are unmeasured and not a CI option (see above).
- A GitHub run is evidence only for the commit it ran on.
