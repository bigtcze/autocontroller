# Configuration reference

This page is the authoritative reference for AutoController configuration keys. Onboarding writes `config.json`, so edit it only for the keys below.

- `config.json` lives in the installed controller directory (`~/scripts/autocontroller`). Onboarding writes it.
- `config.example.json` in this repository is the template. It lists every global key with its default, and a repository test checks it against the controller's defaults.
- The controller validates the keys it checks at startup (for example `update_repository`, project identifiers and release settings) and refuses invalid values.
- Durations are in seconds.
- The controller reads `config.json` once at startup. After a change, restart with `autocontroller stop` and `autocontroller start`.

## Global keys

These apply to the whole installation. A key that is absent uses the default shown.

| Key | Default | Meaning |
| --- | --- | --- |
| `agent` | `orchestrator` | OpenCode agent name used for work sessions. |
| `poll_seconds` | `300` | Idle interval between checks when there is nothing to do. |
| `post_cycle_seconds` | `15` | Delay before the next cycle after a normal cycle. |
| `ci_poll_seconds` | `90` | Delay between CI status checks while waiting on CI or a merge. Minimum 30 is enforced. |
| `log_keep_days` | `30` | Per-project cycle logs older than this are deleted. |
| `log_keep_count` | `200` | Maximum number of per-project cycle logs kept (the newest is always kept). |
| `log_max_bytes` | `2147483648` | Total size cap (2 GiB) for per-project cycle logs. |
| `cycle_timeout_seconds` | `14400` | Time limit for one agent session. On expiry the process group gets SIGTERM, then SIGKILL after 30 seconds. |
| `selection_timeout_seconds` | `900` | Time limit for the backlog selection session. |
| `drain_timeout_seconds` | `600` | After an agent session exits, how long the worker waits for remaining processes in its process group before sending SIGTERM, then SIGKILL. This is unrelated to the `--drain-timeout` CLI option (default 3600) of `update`, `rollback`, `remove` and `uninstall`. |
| `retry_max_seconds` | `14400` | Upper bound on the backoff between retries after a failure. |
| `update_repository` | `bigtcze/autocontroller` | Release source for `autocontroller update`. Use `OWNER/REPOSITORY` only, never a URL. |
| `projects` | `[]` | List of per-repository objects (below). At least one enabled project is needed to run. |

## Per-project keys

Each entry in `projects[]` describes one repository. Onboarding writes every key except `conflicting_services`, `legacy_pending_markers` and `release.notes_path`. The default column shows what applies when a key is absent.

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
| `merge_method` | `squash` | `squash`, `merge` or `rebase`. Any other value stops the merge. |
| `bootstrap_issue` | `0` | Issue that establishes the repository contract. The controller runs it first until its completion is verified. Absent or `0` means no bootstrap gate. Onboarding always writes it. |
| `standard_version` | written by onboarding | Golden Standard version the bootstrap targets. |
| `conflicting_services` | `[]` (optional) | systemd user units that must not be active while this project runs. |
| `legacy_pending_markers` | `[]` (optional) | Paths of legacy checkpoints. Work is deferred while any exists. |
| `release` | disabled if absent | Release settings, below. Onboarding writes `enabled: true`. |

## Release keys

These live under `projects[].release`.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` (if absent) | Enables the release workflow for this project. Onboarding writes `true`. |
| `approver` | required when enabled | GitHub login that must approve a feature release. Onboarding writes the authenticated login. |
| `workflow` | `release.yml` | Tag-triggered release workflow file. |
| `strategy` | `tag_workflow` | The only supported value. |
| `maintenance_days` | `14` | Days since the last release after which a technical release may be due (1–1000). Onboarding writes `14`. |
| `maintenance_min_renovate_prs` | `3` | Merged Renovate PRs needed for a technical release (1–1000). Onboarding writes `3`. |
| `required_assets` | `[]` | Asset names the published release must contain. `{tag}` is replaced by the tag. Onboarding writes an empty list. |
| `blocker_label` | `release-blocker` | Label whose open Issues block a release. Must be `release-blocker` for this repository's own release. |
| `notes_path` | unset | Repository-relative release notes file at the candidate commit. `{tag}` is replaced. No leading `/` or `..`. |

Onboarding writes `release` with `maintenance_days` 14, `maintenance_min_renovate_prs` 3, an empty `required_assets` list, `blocker_label` `release-blocker`, and `approver` set to the authenticated login. Product-specific publication behaviour must be reviewed during bootstrap. See [ARCHITECTURE.md](ARCHITECTURE.md#release-automation).

## Internal runtime fields

The installer or the controller writes these. Do not set them by hand.

- `state_dir` and `wrapper` are fixed to the install root. The controller refuses any other value.
- `opencode` is written by onboarding from the detected OpenCode binary. It defaults to `~/.opencode/bin/opencode`.
- Keys starting with `_` (for example `_memory_runtime`) exist only in memory while the controller runs. They are never stored.
