# Configuration reference

This page is the authoritative reference for AutoController configuration keys. Onboarding writes `config.json`, so edit it only for the keys below.

- `config.json` lives in the installed controller directory (`~/scripts/autocontroller`). Onboarding writes it.
- `config.example.json` in this repository is the template. It lists every global key with its default, and a repository test checks it against the controller's defaults.
- The controller validates the keys it checks at startup (for example `update_repository`, project identifiers and release settings) and refuses invalid values.
- Durations are in seconds.
- The controller reads `config.json` once at startup. For the restart steps, see [USAGE.md](USAGE.md#configuration-changes).

## Global keys

These apply to the whole installation. A key that is absent uses the default shown.

| Key | Default | Meaning |
| --- | --- | --- |
| `agent` | `orchestrator` | OpenCode agent name used for work sessions. |
| `poll_seconds` | `300` | Idle interval between checks when there is nothing to do. |
| `post_cycle_seconds` | `15` | Delay before the next cycle after a normal cycle, and after a release coordinator pass that advances its phase. |
| `ci_poll_seconds` | `90` | Delay between CI status checks while waiting on CI or a merge, and while a release coordinator waits on required or qualification CI, publish rechecks or the native release. Minimum 30 is enforced. |
| `log_keep_days` | `30` | Per-project cycle logs older than this are deleted. |
| `log_keep_count` | `200` | Maximum number of per-project cycle logs kept (the newest is always kept). |
| `log_max_bytes` | `2147483648` | Total size cap (2 GiB) for per-project cycle logs. |
| `cycle_timeout_seconds` | `14400` | Time limit for one agent session. On expiry the process group gets SIGTERM, then SIGKILL after 30 seconds. The same limit applies to an owned pending attempt the controller observes after its guard is gone (a restart or a killed wrapper): it is counted in wall-clock time from the attempt's start (its recovery turn, else its first start), and on expiry the controller interrupts and retires that root, then retries the same task after backoff. Polling, restarts and adoption do not extend it. |
| `selection_timeout_seconds` | `900` | Time limit for the backlog selection session, and for an owned selection attempt observed after its guard is gone (same rule as `cycle_timeout_seconds`). |
| `drain_timeout_seconds` | `600` | After an agent session exits, how long the worker waits for remaining processes in its process group before sending SIGTERM, then SIGKILL. This is unrelated to the `--drain-timeout` CLI option (default 3600) of `rollback`, `remove` and `uninstall`; plain `update` and `apply` do not drain and ignore it. |
| `retry_max_seconds` | `14400` | Upper bound on the backoff between retries after a failure. |
| `update_repository` | `bigtcze/autocontroller` | Release source for `autocontroller update`. Use `OWNER/REPOSITORY` only, never a URL. |
| `release_decision_model` | unset | Optional `provider/model`, passed as `--model` to the controller-owned tool-less agent `autocontroller-decision` for release decision, version and release-notes calls. When unset, the controller passes the orchestrator role's model (`roles set orchestrator`), otherwise the managed config's default model (a `provider/model#variant` default runs that variant), so OpenCode's own default is never used. With no usable model, release AI calls pause: no call, no retry or failure, and a notice at most once per hour. Deterministic release work (verify) continues. |
| `release_decision_timeout_seconds` | `300` | Time limit for one release decision, version or release-notes call (30–3600). |
| `standard_upgrades` | `false` | Authorizes automatic Golden Standard upgrades for all enabled projects. When `true`, the controller compares the installed standard with `.agents/STANDARD_VERSION` on each project's base branch once per start, and creates one upgrade Issue in each outdated project. Must be a JSON boolean. See [USAGE.md](USAGE.md#golden-standard-upgrades). |
| `projects` | `[]` | List of per-repository objects (below). At least one enabled project is needed to run. |
| `web` | `{"bind": "0.0.0.0", "port": 8790, "trusted_proxies": []}` | Optional web service (see the `web` keys below and [WEB.md](WEB.md)). Read by the web service only, not by the controller. |

Numeric keys are read with Python `int()`: integers, whole-number strings such as `"300"` and floats (truncated) are
accepted; JSON booleans, null, non-numeric strings and non-finite numbers are refused. The controller
refuses to start, and the web service refuses the settings write with `422 invalid_settings` (and leaves
`config.json` unchanged), when a value is below its minimum:

- `poll_seconds`, `retry_max_seconds`, `drain_timeout_seconds`, `cycle_timeout_seconds`, `selection_timeout_seconds`: at least 1.
- `post_cycle_seconds`, `ci_poll_seconds`, `log_keep_count`, `log_keep_days`, `log_max_bytes`: at least 0. A `post_cycle_seconds`
  of 0 means no wait; `ci_poll_seconds` is still raised to 30 where it is used; a retention limit of 0 keeps only the newest log.
- `release.maintenance_days` and `release.maintenance_min_renovate_prs`: 1–1000; `release_decision_timeout_seconds`: 30–3600.

No new keys were added for GitHub API budgeting. The idle poll spreads each project by a fixed offset of under a tenth of `poll_seconds`, derived from its name; it is not configurable.

## Models and roles (not `config.json`)

Role models and the model catalog live in `state/controller.db` (schema 4), not in `config.json`. Custom models are
written to the managed `state/runtime/config/opencode.json` through the web API. See [RUNTIME.md](RUNTIME.md) and
[WEB.md](WEB.md) for the refresh, custom model and alias rules.

## Web service keys (`web`)

Read only by the optional web service. Unknown keys are refused. An absent key uses its default. Changes take effect
after `systemctl --user restart autocontroller-web.service`. See [WEB.md](WEB.md).

| Key | Default | Meaning |
| --- | --- | --- |
| `bind` | `0.0.0.0` | IP address literal to listen on. |
| `port` | `8790` | TCP port, 1–65535. |
| `trusted_proxies` | `[]` | IP or CIDR list whose `X-Forwarded-*` headers are trusted. |

## Per-project keys

Each entry in `projects[]` describes one repository. Onboarding writes every key except `conflicting_services` and `legacy_pending_markers`. The default column shows what applies when a key is absent.

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | required | Simple identifier (letters, digits, `_`, `-`). Unique per configuration. |
| `enabled` | `true` | Disabled projects are ignored entirely. |
| `repo` | required | GitHub repository, `OWNER/REPOSITORY`. |
| `directory` | required | Local checkout path. |
| `base_branch` | `main` | Branch the controller merges into. |
| `project_owner` | required | Owner of the dedicated GitHub Project. |
| `project_number` | required | Number of the dedicated GitHub Project. |
| `required_check` | `required` | Status check that must pass before a PR merges. |
| `required_workflow` | `required.yml` | Workflow whose run on the merged `main` commit must pass before a task completes (and before a release). |
| `merge_method` | `squash` | `squash`, `merge` or `rebase`. Any other value stops the merge. `squash` and `merge` add the operator's `Signed-off-by` to the message; `rebase` cannot, because GitHub replays the commits as they are. See [DCO sign-off](ARCHITECTURE.md#dco-sign-off). |
| `bootstrap_issue` | `0` | Issue that establishes the repository contract. The controller runs it first until its completion is verified. Absent or `0` means no bootstrap gate. Onboarding always writes it. |
| `standard_version` | written by onboarding | Golden Standard version the bootstrap targeted. Any earlier version stays valid after a controller update; upgrades do not change it. |
| `conflicting_services` | `[]` (optional) | systemd user units that must not be active while this project runs. |
| `legacy_pending_markers` | `[]` (optional) | Paths of legacy checkpoints. Work is deferred while any exists. |
| `release` | enabled if absent | Release settings, below. Onboarding writes `enabled: true`. |

## Release keys

These live under `projects[].release`.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` (if absent) | Release automation for this project. Only an explicit `false` opts out, and a non-boolean value is refused at startup. Onboarding writes `true`. |
| `workflow` | `release.yml` | Tag-triggered release workflow file under `.github/workflows/`. When a release is due, before any coordinator, approval request or tag, the controller checks that the workflow is active, present at the candidate commit and has a `push` trigger. This is a conservative text heuristic: it does not parse YAML or verify the tag filter. A definitive failure opens one `release-blocker` repair Issue and holds the release; an unreadable GitHub answer only waits. A `disabled_*` workflow state must be re-enabled by the owner in the repository's Actions settings; then the owner closes the repair Issue and sets its Project item to Done, which releases the hold. A missing file, or a `deleted` workflow whose file was removed, is fixed by a pull request that restores it. |
| `strategy` | `tag_workflow` | The only supported value. |
| `target_version` | unset | Optional `vX.Y.Z`. A feature release uses it when it is the next minor or major of the baseline. Otherwise the controller proposes the version. Invalid values stop startup. |
| `maintenance_days` | `14` | Days since the baseline release after which a maintenance release may be due (1–1000). Onboarding writes `14`. |
| `maintenance_min_renovate_prs` | `3` | Unreleased verified Renovate PRs needed for a maintenance release (1–1000). Onboarding writes `3`. |
| `required_assets` | `[]` | Asset names the published release must contain. `{tag}` is replaced by the tag. Onboarding writes an empty list. |
| `blocker_label` | `release-blocker` | Label the controller puts on the repair Issues it opens, and creates when absent. It does not gate release: admitted Project work does. Must be `release-blocker` for AutoController's own repository. |
| `qualification_workflow` | unset | Workflow file whose successful run on the exact candidate qualifies a feature release. Unset in AutoController's own repository means `vm-lifecycle.yml`. Elsewhere, unset means no product qualification. |
| `qualification_jobs` | unset | Non-empty list of job names that must all succeed in that run. Used with `qualification_workflow`. |

Onboarding writes `release` with `enabled`, `workflow`, `strategy`, `maintenance_days` 14, `maintenance_min_renovate_prs` 3, an empty `required_assets` list and `blocker_label` `release-blocker`. Product-specific qualification must be set during bootstrap review. See [ARCHITECTURE.md](ARCHITECTURE.md#release-automation).

## Internal runtime fields

The installer or the controller writes these. Do not set them by hand.

- `state_dir` and `wrapper` are fixed to the install root. The controller refuses any other value.
- Onboarding does not write `opencode`. The controller runs the managed launcher beside it. An installed release (a `VERSION` file beside the controller) always runs the launcher: any `opencode` value is ignored and logged, including a personal binary elsewhere on `PATH`. In a source checkout (no `VERSION` file) an `opencode` key is honored as a test or development override, except the legacy `~/.opencode/bin/opencode`, which is ignored and logged everywhere. An empty or non-string value is a configuration error in both cases. Providers and models are not set here (see [RUNTIME.md](RUNTIME.md)).
- Keys starting with `_` (for example `_memory_runtime`) exist only in memory while the controller runs. They are never stored.
