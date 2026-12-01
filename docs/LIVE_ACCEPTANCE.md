# Live acceptance runbook

This is the one procedure for live acceptance: real GitHub, real OpenCode with OMO,
real Engram and real systemd. It is tracked by GitHub Issue #22.

## Status

- **Not yet executed.** No live evidence exists for any candidate.
- Live acceptance remains a **release blocker** (`release-blocker` label, Issue #22)
  until a completed evidence record exists for the exact candidate commit.
- Deterministic fixtures, the offline suite and the VM workflow never substitute for
  live acceptance ([.agents/RELEASE_QUALITY.md](../.agents/RELEASE_QUALITY.md)). Offline
  coverage is mapped in [E2E_TESTING.md](E2E_TESTING.md).

### Overall rule

Live acceptance passes only if every required row in the evidence record is `passed`.
Any `failed` or `blocked` row keeps Issue #22 and the release blocker open. The record
must name each blocking row and its reason. `n/a` is never a substitute for a required
check that could not be done.

## Authorization boundary

### Prerequisites

All are mandatory. Check them before any paid step and before any step that writes to GitHub.

1. **Written owner authorization, recorded on the release Issue**, naming:
   - the dedicated sandbox GitHub account `example-sandbox` and, optionally, a sandbox
     organization, with no access to production repositories, Projects or secrets;
   - the disposable amd64 VM (one per run);
   - the AI provider account and key, with a hard spend cap;
   - a wall-clock limit for the whole run;
   - an expiry time, after which the authorization is void.
2. The sandbox account and the VM exist and match that authorization.
3. The provider spend cap is set, and its value is written in the record.

If a prerequisite is missing, do not run anything. Record the exact missing
prerequisite on the release Issue. Live acceptance stays a release blocker.

Owner authorization is a safety boundary, not a routine approval step. Once it is
recorded and the prerequisites are met, the executor (agent or owner) runs every safely
feasible step without asking for more approvals. Record a blocker only when a step cannot
be done safely.

Run these from a plain shell on the VM, never inside an OpenCode session: `bash install.sh`,
`autocontroller add`, `update`, `rollback`, `uninstall` and `remove`. The code refuses agent
sessions for `update`, `rollback`, `rollback --recover`, `uninstall` and `remove`
(`lifecycle.py`), and for the ruleset consent in `add` (`ensure_required_check` in
`onboarding.py`). `install.sh` and the rest of `add` have no refusal of their own, so the
plain-shell rule is their only guard.

### Isolation rules

- Run only on a disposable VM with no production controller. Before install,
  `test ! -e ~/scripts/autocontroller` must succeed. Never run on a workstation or
  production host.
- Use the sandbox `gh` login only: `gh auth status` must show `example-sandbox`.
  `GH_TOKEN` and `GITHUB_TOKEN` must be unset. Put no production credentials on the VM.
- Never run in CI, in pull-request jobs, or with privileged or repository secrets.
- Create repositories and Projects only under the sandbox owner, named
  `ac-accept-<RUN>-*`, where `<RUN>` is a unique run id written to the record before the
  first creation. At most 3 sandbox repositories: `init`, `empty` and `second`. The
  additional checks reuse them: `empty` has a non-main default branch, and `init` has
  several merge methods enabled. A sandbox organization, if used, replaces one of these
  three rather than adding a fourth. If the organization check cannot be done without a
  fourth repository, record it `blocked`.
- Bound the spend:
  - the provider spend cap, set in the provider account;
  - `cycle_timeout_seconds` 3600 and `selection_timeout_seconds` 600 (the defaults are
    14400 and 900), set before the first `autocontroller add` so the bootstrap session also
    uses them. Order, verified in the code:
    1. `bash install.sh` (the normal clean-VM entrypoint: APT packages, `gh`, `mise`,
       lingering, program files, and `config.example.json` copied to
       `~/scripts/autocontroller/config.json`). It then runs `onboarding.py add`: complete the
       OpenCode preflight and the sandbox device authorization, enter the repository URL, and
       answer `N` at `Enable autonomous development? [y/N]`. Onboarding stops with
       `AutoController: Setup cancelled; no repository mutation performed.` on stderr and
       exit status 1 (`onboarding.py` `__main__`, reached through `exec`). That nonzero exit
       is expected here, not an install failure. The service is not started. If
       `autocontroller` is not on PATH, use `~/.local/bin/autocontroller` (README).
       Do not use `--install-only` on a clean VM: it skips the APT, `gh`, `mise` and lingering
       setup.
    2. Set both keys in `~/scripts/autocontroller/config.json`. The file must contain
       `"projects": []` for a clean VM. `validate_config` does not restrict these keys.
    3. `autocontroller add https://github.com/example-owner/ac-accept-<RUN>-init`, answer `y`.
       `onboard()` reloads the file and writes it back with every existing key kept, so the
       two values survive, and then restarts the service.
    4. The controller reads the config once at startup (`main()`), so any later change to
       these keys needs `autocontroller stop` and then `autocontroller start`;
  - at most 16 test Issues in total across all repositories for the run: B 3 (adm-a,
    adm-b, and the follow-up the admitted Issue files), C 1 (ord), D 0 (uses the
    Renovate PR), E 1, F 1 (in the second repository), G 2 (G1 and G2 Issues), H 7
    (H1 1, H2 1, H3 1, H4 1, H5 2, H6 1). Total 15 planned, cap 16. H4 stays at 1 Issue,
    because the stale-approval and fresh-approval steps run on the same PR. The bootstrap Issue that onboarding
    creates is counted separately and is not a test Issue. Record the planned and actual counts.
- Teardown runs after success and after failure:
  1. `autocontroller stop`, then `autocontroller uninstall`;
  2. verify the owner and the `ac-accept-<RUN>-` prefix of each resource;
  3. delete the repositories (`gh repo delete`) and Projects (`gh project delete`) created for `<RUN>`;
  4. destroy the VM.
  - `gh repo delete` needs the `delete_repo` scope. Onboarding requests only
    `project,workflow` at login and `repo,project,workflow` on refresh, so the sandbox
    login needs one more scope before teardown: `gh auth refresh -h github.com -s delete_repo`.
    Run this with the sandbox account only (`gh auth status` must show `example-sandbox`).
  List any resource that could not be removed as a leftover in the record.

## Candidate

- One exact 40-hex commit SHA on `main`, with green push CI (`required`).
- Install from that source on the VM: clone the repository, `git checkout <SHA>`, then
  `bash install.sh`, using the normal installer and onboarding device flow. Do not
  install a second CLI or start a parallel controller.
- Run `vm-lifecycle.yml` for Debian 12 and 13 and Ubuntu 24.04 and 26.04, amd64.
  `--ref` takes a branch or tag, not a SHA. Dispatch from outside the acceptance VM,
  with a maintainer login for the real repository. That login never goes on the VM.
  - If `main` equals the candidate: `gh workflow run vm-lifecycle.yml --ref main`.
  - If `main` is not the candidate, a maintainer pushes a temporary branch at the
    candidate, dispatches on it, and deletes it afterwards:
    `git push origin <SHA>:refs/heads/accept-<RUN>`, then
    `gh workflow run vm-lifecycle.yml --ref accept-<RUN>`, then
    `git push origin --delete accept-<RUN>`.
  - Find the run and check that its `head_sha` equals the candidate. A run on another
    commit does not count. Record the run id and the result of each `vm (<distro>)` job.
- VM prerequisites (as [README.md](../README.md) requires): OpenCode V2 and Oh My
  OpenCode Slim with the `orchestrator`, `fixer` and `oracle` agents configured, and a
  persistent provider configuration that uses the authorized key. The controller does not
  install or upgrade OpenCode or OMO. Record the OpenCode and OMO versions in the record.
- Live sessions run on one disposable VM per run. Four-distro systemd coverage comes
  from the `vm-lifecycle.yml` run on the same candidate. Extra local VMs are optional
  ([VM_TESTING.md](VM_TESTING.md)) and do not replace that run.

## Procedure

Each step gives its actions and the observation that passes. Use normal tools:
`bash install.sh`, `autocontroller add|status|logs|doctor|memory|memory inspect|stop|start|uninstall`,
`gh`, and the GitHub UI. Records use placeholders only: `example-owner`,
`example-sandbox`, `/home/example`.

### A. Onboarding (#15)

- Actions: onboard `ac-accept-<RUN>-init` (initialized) and `ac-accept-<RUN>-empty`
  (empty) with `autocontroller add`.
- Pass: each repository has exactly one Project, titled `AutoController · <repo>`.
- Required-check gate:
  - if classic protection or a ruleset already enforces `required`, onboarding makes
    no write (`gh api repos/<owner>/<repo>/rulesets` shows no new ruleset);
  - if the default branch is unprotected and the account is admin, onboarding adds only
    the `AutoController required check` ruleset, after explicit consent;
  - the non-admin stop needs a second, non-admin sandbox account. If none is authorized,
    record it as `blocked (missing: second non-admin sandbox account)`. Do not record `n/a`.
- Bootstrap: the native OMO session opens a bootstrap PR. Its exact-head PR CI and the
  merged-SHA push CI are green. No ordinary-work PR or coding session appears before that.
- Repeat: interrupt onboarding once (Ctrl-C) and re-run. Pass: still one Project per
  repository, one bootstrap Issue, no overwritten local work, no second ruleset.

### B. Admission (#36)

- Actions: create Issue `ac-accept-<RUN>-adm-a` and add it to the Project. Create
  `ac-accept-<RUN>-adm-b` and add it to no Project.
- Pass: `adm-a` is worked (a linked PR appears). `adm-b` is never worked over several
  cycles: no PR, and no session names it in `autocontroller logs`.
- Follow-up trigger: give the admitted Issue `ac-accept-<RUN>-adm-a` an acceptance
  line that says to file a separate follow-up Issue for an out-of-scope item X.
- Pass: the new Issue appears in the same repository's Project only, and in no other Project.

### C. Ordinary work

- Actions: create ordinary Issue `ac-accept-<RUN>-ord` with a small, checkable change.
- Pass:
  - OpenCode sessions show the native `orchestrator`, `fixer` and `oracle` roles;
  - the oracle's last line is `ORACLE_REVIEW_OUTCOME: approve tree=<T>`, where `<T>` is
    the PR head tree (`git rev-parse HEAD^{tree}`);
  - exact-head `required` CI is green, and the PR merges;
  - postmerge CI on `main` is green, and the Project item is `Done`;
  - the idle board makes no AI calls: `autocontroller logs` shows no session start over
    at least two idle cycles.

### D. Renovate

- Actions: install the Renovate GitHub App on `ac-accept-<RUN>-init` only. Wait for a
  `renovate[bot]` PR from the repository's Renovate run.
- Pass: the PR is processed as a Renovate PR (its prompt is the Renovate one, visible in
  the OpenCode session), and it is merged only after the oracle review gate and exact-head
  CI. Renovate PRs get no Project item: `complete_checkpoint` sets `Done` only for
  `kind == "issue"` (`autonomy-controller.py`), and Renovate work is picked from
  `renovate_prs`, not the Project board. After the merge, `autocontroller status` shows
  `project <config name>: phase idle` (the line `lifecycle.py` prints when `cycle.json` is
  absent, with `(cycle.pending present)` added only while that file exists), and the
  Project has no item for the Renovate PR. The code decides this in `is_renovate()`:
  the PR author must be the verified `renovate[bot]` identity and its head must be in the
  same repository.
- Actions: open a PR from a fork, and a human PR whose branch is named `renovate/...`.
  A fork PR needs a second account or organization, because an account cannot fork its
  own repository. If none is authorized, record `blocked (missing: second sandbox account
  or organization for a fork PR)` for that part.
- Pass for the fork PR: it is not processed as Renovate. Check the OpenCode session prompt
  for it, and confirm no merge happens without the normal review and CI gate.
- Pass for a human PR on a `renovate/...` branch that is not linked to an admitted Issue:
  no OpenCode session starts for it and it is never merged. Only a verified Renovate PR
  (`renovate_prs`) or the linked PR of an admitted Issue (`linked_issue_pr`) starts a session,
  so this PR is ignored.

### E. Recovery

- E1 Mid-cycle stop: while a coding session is active, `autocontroller stop`, then
  `autocontroller start`. Pass: the same root session is adopted, no second root
  appears, and `gh pr list` shows one PR for the Issue with no duplicate merge.
- E2 Active descendant: restart while a nested descendant session runs. Pass: the
  descendant settles before any new selection starts.
- E3 VM reboot: reboot the VM. Pass: after boot, `autocontroller status` prints
  `service: active`, the checkpoints are unchanged, and no duplicate PR or Issue appears.
- E4 Outage backoff: block GitHub and provider access on the VM for a bounded window
  (for example, a firewall rule on the VM), then restore it. Pass: no AI session starts
  during the outage, backoff appears in the logs, and work resumes after restore. If it
  cannot be induced safely, record `blocked` with the reason. Do not record `n/a`.

### F. Multi-project isolation

- Actions:
  1. Create the initialized repository `ac-accept-<RUN>-second` with no open Issue yet, and enroll it
     with `autocontroller add` while `ac-accept-<RUN>-init` has in-flight work. The first
     `add` imports every open trusted Issue it finds, so the F Issue must not exist yet.
  2. Wait for G1 to pass (the shared `candidate` check in G1 below).
  3. Create the F Issue in `second` (counted under F in the spend bound). Its acceptance
     line asks the agent to search for the G1 lesson and give `scope: shared` feedback,
     which G2b uses. Add it to `second`'s Project by hand with `gh project item-add`.
     `add` does not add it, and a second `add` on a configured repository returns before
     importing.
- Pass: each repository has its own Project and checkpoints. `autocontroller memory
  inspect example-sandbox/<repo> --query <text>` returns entries only for that repository's
  scope, and the entries from `init` do not appear for `second`.

### G. Engram learning

- G1 Issue `ac-accept-<RUN>-g1` in `init`, with an acceptance line that asks the agent to
  record one reusable, transferable lesson (`transferable: true`, with no project-specific
  details). Pass: `autocontroller memory inspect example-sandbox/ac-accept-<RUN>-init --shared
  --query <text>` shows the lesson with `status=candidate`, and its title does not name the
  repository `ac-accept-<RUN>-init`. (`inspect` prints only the title, `topic_key` and status.
  Proof removal is enforced in code, `memory.py` line 343, and covered by
  `tests/test_memory.py`.) The local scope (`--query` without `--shared`) also shows it with
  `status=candidate`. This gate must pass before the F Issue is added (see F).
- G2 Issue `ac-accept-<RUN>-g2` in `init`, a different task from G1 (`memory.py` refuses
  feedback from the origin task). The agent searches for the lesson and gives feedback with
  `scope: local`, `result: confirmed`. Pass: `autocontroller memory inspect
  example-sandbox/ac-accept-<RUN>-init --query <text>` shows `status=confirmed` for the local
  entry, and `autocontroller memory inspect example-sandbox/ac-accept-<RUN>-init` (no
  `--query`) shows `reuse_total` of at least 1 in the operational counters. This also covers
  scenario H7.
- G2b Shared promotion: a shared entry becomes `shared` only after shared-scope `confirmed`
  feedback from an independent task in a different repository than its origin (`memory.py`
  line 358). Order: G1 must pass first (shared `candidate` visible). Only then is the F Issue
  in `ac-accept-<RUN>-second` added to that Project (see F). The agent there searches, then
  gives `scope: shared`, `result: confirmed`.
  Pass: `autocontroller memory inspect example-sandbox/ac-accept-<RUN>-init --shared --query
  <text>` shows the entry with `status=shared`.
- G3 Pass: the local lesson stays in its repository scope. Only sanitized, transferable
  behaviour reaches the shared scope.
- G4 Outage (fail-closed, then automatic recovery). Kill the Engram process on the VM with
  `pkill -u "$(id -un)" -x engram`. The code starts it as `state/memory/<generation>/engram
  serve` (`memory.py` `start_process`, lines 145 and 165), so the process name is `engram`. The `-u` filter limits the
  kill to the controller's own user. Check first with `pgrep -u "$(id -un)" -x engram` that
  exactly one process matches; record the PID.
  - Code basis: a memory check failure in the controller writes `state/memory/failure`
    and exits 70 (`autonomy-controller.py`, `main`). The unit has `Restart=on-failure` and
    `RestartSec=120`. `memory.py` `Runtime.startup()` removes the marker after a successful
    startup.
  - Fail-closed. Pass, within the restart delay:
    - `autocontroller logs` shows `MEMORY/CONTROLLER BLOCKED; stopping all development,
      preserving checkpoints` followed by the reason;
    - `autocontroller status` prints `memory failure marker: present`;
    - `autocontroller doctor` prints `warning: memory failure marker recorded
      (state/memory/failure); memory is blocked`;
    - no new AI session starts (check the OpenCode session list and the logs).
  - Recovery. Pass: systemd restarts the service after 120 seconds. Engram starts, the
    marker is gone (`status` prints `memory failure marker: none`), and work resumes with
    no manual action. Record the time from kill to resume.
  - A manual `autocontroller stop` and `autocontroller start` is a fallback only. If it
    was used, record it as a deviation with the reason.
- G5 Pass: learning never starts a separate AI session. The OpenCode session list shows
  none for learning-only operations.

### H. Production audit regression scenarios

Owner-approved on 2026-11-27. Induce each one with ordinary Issues in
`ac-accept-<RUN>-init`. The offline tests named here are stand-in results. Each scenario
still needs its live observation.

- H1 Negative oracle, then fixer, then re-review.
  - Induce: an Issue whose first implementation misses one stated test.
  - Pass: `ORACLE_REVIEW_OUTCOME: changes` is followed by a fixer change and a fresh
    oracle review. No loop over unchanged findings. A description-only correction is
    re-reviewed without an artificial commit.
  - Offline: `tests/test_e2e_review_evidence.py` (a `changes` outcome never merges). The
    loop and description-only cases are not covered end to end.
- H2 Incomplete first slice.
  - Induce: a complex Issue with at least three acceptance criteria, where the first
    slice naturally omits one.
  - Pass: a fresh read-only fixer finds the missing criterion before the next slice, and
    it is fixed. The final oracle reviews the whole PR, not only the last slice.
  - Offline: none. Live observation is the only evidence.
- H3 Settled run and interruption.
  - Pass: a clean completed run gets no reconciliation turn. An interrupted slice or
    active descendant recovers on the same root, with no overlap and no lost change.
  - Offline: `tests/test_e2e_settled_completion.py`, `tests/test_e2e_active_sessions.py`.
- H4 Merge refusal and stale evidence.
  - Pass: a PR without valid review evidence is not merged, even when CI is green.
  - Induce: after an approve, the agent pushes a small commit to the PR branch. Pass:
    the merge is refused while the approval is stale. A new approve on the new tree,
    then exact-SHA CI, then the merge, then the Issue's Project item is `Done`.
  - Offline: `tests/test_e2e_review_evidence.py`.
- H5 Blockers and ambiguity.
  - Two Issues: `ac-accept-<RUN>-h5-ambiguous` and `ac-accept-<RUN>-h5-blocker`.
  - Ambiguous Issue with two plausible readings. Pass: the agent decides, records its
    reasoning, and asks no human question.
  - Blocker: `ac-accept-<RUN>-h5-blocker` needs a file absent from the repository. Pass: the agent emits
    `AUTOCONTROLLER_BLOCKED`, paid retries stop, and independent work continues on a
    neutral checkout.
  - Changed prerequisite: add the file. Pass: work resumes automatically.
  - Feature-release approval is unchanged; this run creates no tags.
  - Offline: `tests/test_blocked_tasks.py`. Live agents emitting the marker are unverified.
- H6 Renovate breaks `main`.
  - Induce: the sandbox repository carries a test that passes on PR CI but fails on
    `main`. A Renovate PR then merges and fails postmerge `main` CI.
  - Pass: a repair PR is opened. If its CI fails, it is bounced to code. The same repair
    PR is resumed, re-reviewed, given exact-head CI and merged, and `main` is green. The
    original Renovate PR is not retried.
  - Offline: `tests/test_e2e_controller.py`, `ReviewAndCiGateTests` (red-main repair).

## Evidence record

Copy the template into a comment on the release Issue. Do not put it in the repository.
Record only actual observations. Do not fabricate or infer a result. Sanitize tokens,
paths and personal data.

```markdown
## Live acceptance record

- Run id: `<RUN>`; date (UTC): YYYY-MM-DD
- Candidate SHA: `<40 hex>`
- VM distro and image: `<distro, image name and digest>`
- vm-lifecycle run id: `<id>` (head_sha `<SHA>`); each `vm (<distro>)` job: `<result>`
- Sandbox account: `example-sandbox` (org: `<name or none>`)
- Spend cap: `<amount, provider>`; actual spend: `<amount>`
- Wall-clock limit: `<minutes>`; actual: `<minutes>`
- Test Issues planned / created: `<n>` / `<n>`; authorization record: `<release Issue comment URL>`

| Row | Result | Links (PR/Issue/run) | Evidence (sanitized excerpt or file reference) | Notes |
| --- | --- | --- | --- | --- |
| A Onboarding | passed / failed / blocked | | | |
| B Admission (incl. follow-up trigger) | passed / failed / blocked | | | |
| C Ordinary work | passed / failed / blocked | | | |
| D Renovate | passed / failed / blocked | | | |
| E1 Mid-cycle stop | passed / failed / blocked | | | |
| E2 Active descendant | passed / failed / blocked | | | |
| E3 VM reboot | passed / failed / blocked | | | |
| E4 Outage backoff | passed / failed / blocked | | | |
| F Multi-project | passed / failed / blocked | | | |
| G1–G5 Engram learning and outage | passed / failed / blocked | | | |
| H1 Negative oracle loop | passed / failed / blocked | | | |
| H2 Incomplete first slice | passed / failed / blocked | | | |
| H3 Settled run and interruption | passed / failed / blocked | | | |
| H4 Merge refusal and stale evidence | passed / failed / blocked | | | |
| H5 Blockers and ambiguity | passed / failed / blocked | | | |
| H6 Renovate breaks `main` | passed / failed / blocked | | | |
| Additional required checks | passed / failed / blocked / n/a | | | |

`n/a` means the step genuinely does not apply to this candidate or environment, and the
reason must say why (for example, "no SSO in this organization"). A missing prerequisite
or a check that could not be done is `blocked`, with the exact missing item named. Never
record `n/a` for a required check that could not run.

Blocking rows: `<list every row that is failed or blocked, with its reason>`.
Overall: `<PASSED if every required row is passed; otherwise BLOCKED: #22 stays open>`.

Teardown: `<passed / failed>`, with exact commands and exit codes.
Leftovers after teardown: `<none>`, or the list of repository and Project URLs.
```

The owner keeps three report files outside this repository and records their SHA256
values in `docs/releases/<tag>.evidence.json`. Only the owner writes that file (see
[docs/releases/README.md](releases/README.md)). Agents must not create, edit or fabricate
it. Map the rows to the files as follows:

- `github`: rows A, B, C, D, F, H4, H6, and Additional required checks;
- `opencode_omo`: rows C, E1–E4, and H1, H2, H3, H5;
- `engram`: rows G1–G5, and the Engram boot-update item in Additional required checks.

Row C is in `github` and `opencode_omo`. The Additional required checks row is in `github`,
except its Engram boot-update item, which is in `engram`. Every other row is in exactly one file.

### Additional required checks

These are required for live acceptance. Each one is either passed in the record, or it is
`blocked` with the reason (or `n/a` if it truly does not apply).

- Organization ownership: onboard one repository owned by the sandbox organization
  (if one is authorized).
- Non-main default branch: `ac-accept-<RUN>-empty` uses a default branch that is not `main`.
  Onboarding reads `default_branch` and uses it as `base_branch` (`repo_details`).
- Multiple merge methods: `ac-accept-<RUN>-init` has more than one merge method enabled.
  Onboarding picks the first enabled method in the order squash, merge, rebase and stores it
  as `merge_method`. Pass: the record shows every enabled method, the stored
  `merge_method` in `config.json`, and that the merged PR used that method.
- Manually closed bootstrap: close the bootstrap Issue by hand. Pass: work still does not
  start from that Issue, and no ordinary work is unblocked.
- Engram boot update with rollback: a failed Engram upgrade keeps the previous generation
  active. The offline and VM suites cover this (VM step g, [VM_TESTING.md](VM_TESTING.md)).
  Live, observe one real Engram upgrade attempt on the VM, with the outcome in
  `state/memory/metrics.json` and the journal. If no upgrade is available, record `blocked`
  with the reason.
- SSO, proxy, PATH and an externally managed OpenCode service: run where the sandbox
  organization enforces SSO, or where the VM uses a proxy or a non-default PATH; otherwise
  `n/a` with the reason.

