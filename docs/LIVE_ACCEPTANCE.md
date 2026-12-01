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

### Isolation rules

- Run only on a disposable VM with no production controller. Before install,
  `test ! -e ~/scripts/autocontroller` must succeed. Never run on a workstation or
  production host.
- Use the sandbox `gh` login only: `gh auth status` must show `example-sandbox`.
  `GH_TOKEN` and `GITHUB_TOKEN` must be unset. Put no production credentials on the VM.
- Never run in CI, in pull-request jobs, or with privileged or repository secrets.
- Create repositories and Projects only under the sandbox owner, named
  `ac-accept-<RUN>-*`, where `<RUN>` is a unique run id written to the record before the
  first creation.
- Bound the spend: the provider cap; small `cycle_timeout_seconds` and
  `selection_timeout_seconds` in the controller config; and a fixed, small number of
  test Issues. Record the planned and actual counts.
- Teardown runs after success and after failure:
  1. `autocontroller stop`, then `autocontroller uninstall`;
  2. verify the owner and the `ac-accept-<RUN>-` prefix of each resource;
  3. delete the repositories (`gh repo delete`) and Projects (`gh project delete`) created for `<RUN>`;
  4. destroy the VM.
  List any resource that could not be removed as a leftover in the record.

## Candidate

- One exact 40-hex commit SHA on `main`, with green push CI (`required`).
- Install from that source on the VM: clone the repository, `git checkout <SHA>`, then
  `bash install.sh`, using the normal installer and onboarding device flow. Do not
  install a second CLI or start a parallel controller.
- Run `vm-lifecycle.yml` for Debian 12 and 13 and Ubuntu 24.04 and 26.04, amd64.
  - If `main` equals the candidate: `gh workflow run vm-lifecycle.yml --ref main`.
  - Otherwise the run must still be on the candidate. The release check requires the
    run's `head_sha` to equal `candidate_sha`; a run on another commit does not count.
  - Record the run id and the result of each `vm (<distro>)` job.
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
  - a non-admin stop needs a second, non-admin sandbox account. If none is authorized,
    mark it `n/a` with the reason.
- Bootstrap: the native OMO session opens a bootstrap PR. Its exact-head PR CI and the
  merged-SHA push CI are green. No ordinary-work PR or coding session appears before that.
- Repeat: interrupt onboarding once (Ctrl-C) and re-run. Pass: still one Project per
  repository, one bootstrap Issue, no overwritten local work, no second ruleset.

### B. Admission (#36)

- Actions: create Issue `ac-accept-<RUN>-adm-a` and add it to the Project. Create
  `ac-accept-<RUN>-adm-b` and add it to no Project.
- Pass: `adm-a` is worked (a linked PR appears). `adm-b` is never worked over several
  cycles: no PR, and no session names it in `autocontroller logs`.
- Actions: have the agent file an out-of-scope item as a follow-up Issue.
- Pass: the follow-up is added to the same repository's Project only.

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

- Actions: install the Renovate GitHub App on `ac-accept-<RUN>-init` only.
- Pass: a `renovate[bot]` PR is processed, merged after CI, and logged as a Renovate PR.
- Actions: open a PR from a fork, and a human PR whose branch is named `renovate/...`.
- Pass: neither is treated as Renovate in `autocontroller logs`.

### E. Recovery

- E1 Mid-cycle stop: while a coding session is active, `autocontroller stop`, then
  `autocontroller start`. Pass: the same root session is adopted, no second root
  appears, and `gh pr list` shows one PR for the Issue with no duplicate merge.
- E2 Active descendant: restart while a nested descendant session runs. Pass: the
  descendant settles before any new selection starts.
- E3 VM reboot: reboot the VM. Pass: the service is active again, checkpoint state is
  unchanged, `autocontroller status` is healthy, and no duplicate PR or Issue appears.
- E4 Outage backoff: if it can be done safely, block GitHub and provider access on the
  VM for a bounded window, then restore it. Pass: no AI session starts during the
  outage, backoff appears in the logs, and work resumes. If not safe, mark `n/a` with the reason.

### F. Multi-project isolation

- Actions: enroll `ac-accept-<RUN>-second` while `ac-accept-<RUN>-init` has in-flight work.
- Pass: each repository has its own Project and checkpoints. `autocontroller memory
  inspect` shows separate scopes, and no lesson from one repository appears in the other.

### G. Engram learning

- G1 Actions: in an ordinary session, the agent records a real learning entry. Pass:
  `autocontroller memory inspect` shows it in the repository's local scope.
- G2 Actions: in a later, independent session, the agent reuses that lesson and gives
  feedback on it. Pass: both the reuse and the feedback are visible in `autocontroller
  memory inspect`. This also covers scenario H7.
- G3 Pass: the local lesson stays in its repository scope. Only sanitized, transferable
  behaviour reaches the shared scope.
- G4 Outage: kill the Engram process on the VM. Pass: no new AI session starts, a failure
  marker is created, and `autocontroller doctor` and `autocontroller status` report it.
  Recovery: `autocontroller stop`, then `autocontroller start`. A successful startup
  removes the marker, and work resumes.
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
    then exact-SHA CI, then the merge, then `Done`.
  - Offline: `tests/test_e2e_review_evidence.py`.
- H5 Blockers and ambiguity.
  - Ambiguous Issue with two plausible readings. Pass: the agent decides, records its
    reasoning, and asks no human question.
  - Blocker: an Issue that needs a file absent from the repository. Pass: the agent emits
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

| Section | Result | Links (PR/Issue/run) | Evidence (sanitized excerpt or file reference) | Notes |
| --- | --- | --- | --- | --- |
| A Onboarding | passed / failed / blocked / n/a | | | |
| B Admission | passed / failed / blocked / n/a | | | |
| C Ordinary work | passed / failed / blocked / n/a | | | |
| D Renovate | passed / failed / blocked / n/a | | | |
| E Recovery | passed / failed / blocked / n/a | | | |
| F Multi-project | passed / failed / blocked / n/a | | | |
| G Engram | passed / failed / blocked / n/a | | | |
| H Audit scenarios (H1–H6) | passed / failed / blocked / n/a | | | |

Teardown: `<passed / failed>`, with exact commands and exit codes.
Leftovers after teardown: `<none>`, or the list of repository and Project URLs.
```

The owner keeps three report files (`github`, `opencode_omo`, `engram`) outside this
repository and records their SHA256 values in `docs/releases/<tag>.evidence.json`. Only
the owner writes that file (see [docs/releases/README.md](releases/README.md)). Agents
must not create, edit or fabricate it.

## Limits

- This runbook defines the procedure. It does not show that the procedure has run, or
  that its outcome is correct.
- Live OpenCode and OMO behaviour, real GitHub responses and provider behaviour are
  unverified until a record exists for the exact candidate.
- The VM workflow proves systemd, lingering and reboot on the candidate only. It does
  not prove live GitHub or OpenCode behaviour.
