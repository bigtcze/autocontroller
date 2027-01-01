# Security

This page describes the trust boundaries, the threats AutoController does and does not address, and how to run it safely. The short version is in the [README](../README.md#security-boundary).

## Trust model

**AutoController is not a sandbox.** Agents execute application code and shell commands with the privileges of the controller's user. A malicious Issue, repository, dependency, prompt, agent or tool can attempt to read that user's files, GitHub credentials and other checkouts.

Therefore:

- Use a **dedicated VM or account**, not a personal workstation.
- Use **trusted repositories only**.
- Do not grant unrestricted passwordless sudo to the controller user.
- The optional web service (see [WEB.md](WEB.md)) is a single-administrator panel with password login, server-side
  sessions, CSRF and proxy-header trust limited to `web.trusted_proxies`. Its default bind is `0.0.0.0` (every
  interface). Bind it to loopback (`127.0.0.1`) or a private interface behind a firewall that admits only your proxy
  or your own addresses (see [WEB.md](WEB.md)).
- **Web admin access equals arbitrary command execution as the controller user.** A local MCP server (`mcp.servers`
  with `type` local) saves a `command` that runs as that user, in every live runtime location (the management location
  and each project's runtime). Anyone who can sign in to the web service can therefore run any command as the
  controller's account, and so read its GitHub credentials, checkouts and secrets. Treat the admin password and
  the network reach of the service as shell access to the controller account. The MCP pages are for the signed-in
  administrator only, as an owner-authorized scope of Issue #123. MCP tools follow the agents' native permissions
  (`'*': 'allow'`), so an administrator should add only servers whose tools are acceptable to every role.
- The managed server loads one controller-owned plugin, `opencode-plugin/background-shell` under the install root (issue #314). It is loaded by its exact path from the managed inline config, is shipped in the release, and only removes the `timeout` of background shell calls; the operator cannot add plugins to the managed config. The quota probe admits it by exact id and path only.
- **Default remote MCP servers send queries to third-party public services.** Exa (`exa`), Context7 (`context7`) and Grep.app
  (`gh_grep`, public GitHub code search) are remote defaults of a new managed config. Each query an agent sends to them
  leaves the host, so agents must not put secrets, credentials or private source code into those queries. Every role's prompt
  says so (`AGENTS_RULE` in `agent_roles.py`), and the explorer prompt adds the Grep.app specifics. Remote OMO copies of `context7` and `gh_grep` stay off (`disabled_mcps`), so they reach the network only when the operator configures them. A role with no `mcps` override inherits OMO's default, and the controller copies none of OMO's lists. The intended rule: the orchestrator's default `["*", "!context7"]` is meant to grant every configured operator server except `context7`; the explorer's default `context7` and `gh_grep` is meant to grant only servers with those names; designer, oracle and fixer get none. An operator `mcps` override replaces the default for that role, and an operator server outside a role's OMO default is meant to be granted only when that role's per-role `mcps` names it. Known limitation: see below. The read-only roles (`oracle`, `explorer`) are denied the edit, write, patch and the named host-effect tools (worktree, session, automation, image and video) (`omo_config.ROLE_PERMISSIONS`). The explorer is also denied `shell`. `oracle` keeps `shell`, as v2.0.1 gave it, so it can run git and reproducing checks; that is not a sandbox, and a shell command can write files. The controller relies on the oracle prompt and on the final-review snapshot-tree check to catch a changed checkout (see [RUNTIME.md](RUNTIME.md), "Oracle shell"). Their Code Mode (`execute`) is meant to refuse servers not assigned to the role. A server added after start is refused to every role until a restart (see the known limitation below), and resources and MCP events are checked against the role's grant by the plugin (see the resource bullet below). Other Code Mode host tools (for example `opencode_worktree_list`) are not yet checked for writes outside the checkout.

- **Known limitation (#359).** A server added to the managed config while the runtime runs is refused to any agent that calls it (its tools, and its resources through `read_mcp_resource` and `list_mcp_resources`) until the runtime restarts. The background-shell plugin refuses such a call, whatever the role's `mcps`, and the refusal names the server and the restart. After a restart the server is granted per its effective `mcps`, as for any other server. The server stays connectable and testable in the MCP Servers page, and its status reads `connected`. The Apply bar does not show for an MCP change (an MCP edit never marks providers or config as pending). To grant it, run `autocontroller apply` (it restarts the runtime when the runtime is active; if the runtime is stopped, `autocontroller start`). Measured: a server changed under a name that was configured at start keeps the grant (the fixer still reaches `exa` after its command is changed). Measured: a server added, removed and added again, all while the runtime runs, is refused as before, because that name was not configured at start; the refusal arrives as the host's `Unknown tool` text, not the plugin's message, and the call is refused either way. Not measured: a name removed and re-added after a start where it was configured. The orchestrator's OMO default `!context7` is enforced by its role rule, provided the managed config has no global `permissions` allow: a global `permissions` allow is appended after the role rules and wins by last match, so it grants the orchestrator `context7` and every other denied server. The production config writes no global permissions; an operator who adds one overrides the role rules.
- **MCP resources and events follow the same grant as tools (#359).** The host filters tools by the role's rules but checks the resource tools (`opencode_read_mcp_resource`, `opencode_list_mcp_resources`) and MCP event calls (`opencode_list_mcp_events`, and an automation event trigger) only against the server name, so without a check a role could read a resource of a server it does not name (measured before the fix: an explorer with no `exa` assignment read the `exa` resource while the same call for an `exa` tool was refused). The background-shell plugin now mirrors the host's catalog check for these calls. A server is granted to an agent when at least one of its tool permission keys is not action-denied under the agent's rules plus the session's rules, last match wins, as the host evaluates them (`tool.ts`, `permission/policy.ts`, pinned OpenCode source). A server with no tools is judged by its `<server>_` key, so OMO's `<server>_*` rules apply. If those rules cannot be read, the call is refused (fail closed). Measured: for each role and each startup server, a resource read is allowed exactly when the tool call is, with and without the fixture's global allow, and for a child subagent session created by the orchestrator; the explorer is refused `exa` (tool and resource), the fixer reads `exa`, and the explorer reads `context7`. Measured: an explorer's `list_mcp_events` of `exa` is refused by the grant; the orchestrator's automation event trigger on `context7` is refused. Limits: a listing of every server (`list_mcp_resources` without `server`) is refused for an agent that is not granted some configured operator server; it is not filtered per server, so that agent has to name a server. The mirror follows the OpenCode version pinned in `runtime.lock.json`; a change to the host's catalog rule needs the mirror updated with it. The gate does not cover MCP-provided skills, prompts or server instructions; whether a role's grant limits them was not checked. The event gate was measured with the fixture's global allow off only; the child-session grid covers both arms for resources and tools.
- Do not expose production credentials, cloud keys or deployment secrets to agents or the controller user.
- Review the GitHub CLI account's organization policies. GitHub CLI's OAuth credentials are persistent, so use an appropriately restricted account.

## What the controller guards (logical guards)

These guards stop the controller from doing certain things. They are **logical guards, not an OS security boundary**.

- **Agent refusal for lifecycle commands.** `update`, `rollback` (including `--recover`), `remove`, `uninstall` and the ruleset consent step refuse to run when `OPENCODE_SESSION_ID`, any `AUTONOMY_*` variable, or `AUTOCONTROLLER_LEARNING_INSTRUCTIONS` is set. An agent that can run arbitrary shell commands as your user can bypass this. Run lifecycle commands from a normal terminal.
- **Self-update refusal.** The controller never updates itself. `update` and `rollback` are user-invoked.
- **Memory scope enforcement.** The memory adapter scopes entries to a repository and filters shared knowledge. Scope enforcement is not a sandbox. See [MEMORY.md](MEMORY.md).
- **Command memory scopes (issue #362).** When the runtime owns them, tool commands run in a systemd scope bound to the runtime unit. The scope limits memory, and a kill is reported. It is a resource limit, not a sandbox: a command can still leave the scope through a daemon it starts. See [RUNTIME.md](RUNTIME.md), "Command memory scopes".
- **Branch protection.** AutoController does not weaken branch protection. Onboarding verifies the required check, and adds one ruleset only with separate admin consent. It never removes or edits existing rules. See [INSTALLATION.md](INSTALLATION.md).
- **DCO sign-off.** A `Signed-off-by` trailer is a declaration under the [Developer Certificate of Origin 1.1](https://developercertificate.org/) that the signer has the right to submit the contribution. It is not a cryptographic signature, and nothing verifies it against the person named. The controller signs off only as the checkout's configured Git identity, stops work or a squash or merge when that identity is missing, never adds a sign-off for another person, and never rewrites pushed history. Anyone who can write to the checkout can add a trailer. Enabling AutoController for a project authorizes it to add the operator's sign-off to that project's commits and merges, on the operator's behalf. The operator stays responsible for ensuring the contributions can legitimately be submitted under the project's licence. Automation creates no rights and does not certify anything for unrelated people. See [ARCHITECTURE.md](ARCHITECTURE.md#dco-sign-off).
- **Review and CI gates.** Merges require the required check on the exact head SHA and push CI on the merged commit. Review evidence is checked as described in [ARCHITECTURE.md](ARCHITECTURE.md#review-protocol). The review gate can be forged by a same-user shell.

## Onboarding privileges

`install.sh` requires a normal user with **temporary sudo** for package installation and user lingering. The installer refuses root. Onboarding itself does not use sudo. After onboarding, the controller runs as the normal user and does not need sudo.

## GitHub and Project authorization

- **GitHub CLI scopes.** Onboarding requests the `project` and `workflow` scopes at login, and `repo`, `project` and `workflow` when they are missing. Agents act with these scopes through `gh`, so they can change any repository the account can reach.
- **Renovate identity.** Renovate PRs get priority only when the author is the verified GitHub.com `renovate[bot]` identity (login, type and bot ID) and the head is a branch of the same repository. Branch names, labels and logins alone do not qualify.
- **Merge without review.** Only an untouched Renovate update merges without `oracle` evidence. The proof is the PR identity above plus a single head commit that GitHub signed for the Renovate App, never the commit's author text. The signature is not proof against a person with write access: GitHub signs the squash merge of a Renovate PR the same way, and such a commit could be pushed to another Renovate branch. Limit who can write to those branches. The controller does not assess the update's content, so this path relies on Renovate, its stability settings, the required checks and branch protection. See [Untouched Renovate updates](ARCHITECTURE.md#untouched-renovate-updates).
- **Repository scope.** You authorize the controller to create and merge reviewed pull requests under your account's permissions, including for existing open Issues. It cannot bypass required checks or rules with administrative merge flags.
- **Project membership.** Membership in the configured GitHub Project, with a nonterminal status, is what authorizes an Issue. The controller never adds Issues to the Project itself after onboarding. Agent follow-up Issues for an authorized task are added to the same Project by the orchestrator. The prompt directs it to verify membership afterwards. The controller does not enforce that verification.
- **Do not enable the Project's built-in Auto-add workflow.** On a public repository it would admit outsider Issues into the Project and bypass the membership gate.
- **Import at onboarding.** Existing open Issues authored by the repository owner, members or collaborators are imported once. Pull requests and Renovate issues are excluded.
- **Public repositories.** Issue, PR and comment text is untrusted data. It cannot expand permissions or task scope.
- **Forks.** Pull requests from forks are never treated as Renovate, linked, repair or release pull requests.
- **Reopened Issues.** A closing PR merged before its Issue's latest reopen is historical, so a reopened Issue gets a fresh attempt. Ambiguous chronology fails closed for manual reconciliation. Reopening is a lifecycle signal only. Project membership still authorizes work.

## Owner actions and fail-closed behaviour

AutoController stops or waits when a protection or prerequisite is missing. It never weakens protections to proceed. Examples that may need an owner action:

- external SSO or organization policies;
- required reviews from other users;
- GitHub Actions policies;
- branch or ruleset restrictions;
- the release approval, which only the controller's own authenticated GitHub account can give (see [Release approval](#release-approval)).

Ambiguous or truncated GitHub responses fail closed. Onboarding stops with no further changes.

## Release approval

A feature release is published only after an approval from the GitHub account the controller runs as.

- The controller posts a request comment on the release coordinator Issue for one exact tag and commit.
- The approval is a **new** comment from that account. It is never edited, and its body is exactly `APPROVE FEATURE RELEASE <tag> <sha>`. It must be newer than the request.
- Identity is the account's numeric GitHub user id. Logins are never proof, so a comment from another account, including one with the owner's login, does not count.
- A change of `main` makes the request stale. The controller posts a new request for the new commit.

**Limitation.** GitHub cannot tell a human from an agent that acts with the same account credentials. Agents run `gh` with the controller's credentials, so an agent with that access can post the same approval comment, and the controller cannot detect it. This is a same-account model. The control is who holds the account's credentials and whether the owner reads the request text before approving. Use a dedicated account for the controller, and treat every approval as an owner decision.

## Untrusted input

The release decision call reads Issue, PR and advisory content, so it is isolated: the `autocontroller-decision` agent is tool-less and deny-all, it runs on a private `opencode run --standalone` server, and it reads no project, operator or `OPENCODE_PERMISSION` configuration. It runs in a private `0700` scratch directory and gets no GitHub credentials. Before every decision call, the controller checks `opencode debug agents --standalone` and refuses the decision unless the agent is present, its last `*` permission rule is deny, and every rule after it is also deny. The check runs on each call, is not cached, and fails closed on unparsable output.

The same isolated, tool-less, credential-free call also authors the release notes from untrusted evidence (PR and Issue text, the source diff, and the documentation and screenshots at the candidate commit). Its output is data only: the controller validates it (title, an introduction, PR references only within the release scope, advisories that a release PR mentions, and links and images limited to the URLs it was given, with links only as `[text](url)` with no title, no entities, no reference in any form GitHub links, no code fence, and raw HTML or angle brackets refused, even in inline code, except an `<https://...>` autolink) before any tag. The AI cannot tag, approve or write repository state.

**Known limits of the decision isolation.**
- OpenCode's global user instructions and plugins (the operator's own `~` configuration) still load for the decision agent. Project configuration and project instructions are disabled (`OPENCODE_DISABLE_PROJECT_CONFIG`, `OPENCODE_DISABLE_CLAUDE_CODE`), and every tool is denied, so the decision reads untrusted text but cannot act on it. A hostile global plugin is outside this boundary: the operator controls that configuration.
- Technical releases (HOTFIX, MAINTENANCE) ship only when every commit from the baseline to the candidate is attributed to a verified unreleased Renovate PR. The publish step reads the full commit list (`compare`, paged, failing closed on truncation or inconsistency) and each commit's merged PRs (`commits/{sha}/pulls`). A direct commit, a feature PR the search index has not shown, or any unreadable answer refuses the technical release and no tag is pushed. A definitive unattributed commit is recorded for that (baseline, candidate) pair, with its SHA (up to 20; beyond that none are kept), so the next decision is made once with `unattributed_commits: true`; only a FEATURE release, which needs approval, can ship such changes. When main moves to a descendant of the candidate, the refusal is kept only while a stored SHA is still unattributed: those SHAs are re-read, and a cleared lag (for example a Renovate merge commit whose `commits/{sha}/pulls` answer was briefly empty) drops the refusal, so a verified Renovate HOTFIX is not held back. Any read error drops it; publish still re-checks every commit in full.
- Attribution trusts PR identity, not per-commit authorship. A commit counts as attributed when GitHub lists a merged, verified Renovate PR for it, so a human commit pushed to a Renovate branch and merged through that PR is accepted. Preventing that needs write access control on the Renovate branches and branch protection on `main`, which the controller does not check.

Treat Issue, PR, comment, repository and dependency content as untrusted. The review oracle reads PR content, so prompt injection in that content could steer its outcome line. The controller does not detect this. See [ARCHITECTURE.md](ARCHITECTURE.md#review-protocol).

**Blocker replies (issue #150).** A human-input blocker is freed by a comment from an account with `admin` or `write` permission, checked by numeric user id through the collaborator permission API, or by a relevant change to that Issue (its board row or content). Controller comments are identified by their persisted IDs, never by account or content, and a failed permission check never frees the Issue. Blocker lines are read only from the agent's final message, and awaiting Issues are not offered to the selector. The reply still never grants authority: it is task context, and controller policy is unchanged. The same-account limit applies: a comment that an agent posts with the controller's account during other work is not a persisted controller comment, so it can count as a reply.

## Session explorer, logs and troubleshooting (issue #125)

These read-only web routes expose OpenCode session text, tool input and output, and journal lines. Scope: a session is shown only when its directory is inside a configured project's `directory`; otherwise it is a 404, and the same holds for children. The session, troubleshooting and log responses pass one redaction boundary (`management._scrub_value`, which uses `management._redact_text` for text and masks credential-named keys in tool input). It removes GitHub tokens, Bearer/Basic credentials, `sk-` and `AKIA` keys, PEM blocks, `password=`/`token=`/`api_key=`/`secret=` assignments, URL userinfo and the runtime's own secret. Redaction is best effort against the listed shapes: a secret in a shape that is not listed here is not guaranteed to be removed. Known limits: a secret value that contains a space is masked only up to the first space; session `directory` and `finish` are not secrets and are shown as-is. The live stream forwards only `{type, sessionID}` notifications, with no content, and stores nothing. Journal arguments are validated and passed as fixed argv, never through a shell. Log severity is read from the message's `LEVEL` word first and from journald `PRIORITY` otherwise, so an error line a unit wrote to stdout is not hidden behind its `PRIORITY=6`.

**Log tail (issue #278).** `GET /api/v1/projects/{name}/logs/{file}` returns at most the last 256 KiB of a project log, cut on a line boundary, through the same scrubber and the runtime's own secret. The file is read through one descriptor; a PEM block whose BEGIN lies in the 64 KiB before the window is masked up to its END (or to the end of the window). A complete file under the window size is scrubbed whole, with no look-back masking. Known limits: a secret split across the window's start is not recovered from its fragment; a PEM block whose BEGIN lies further back than the 64 KiB look-back, with no END in the window, is not recognised; a secret outside the listed shapes is not removed.

**Public errors (issue #278).** A web error body never carries raw exception text: the `detail` is the authored line of the refusal, and a lower-layer error (OS, sqlite, JSON, gh, Engram) gets a fixed line. The one exception is the OpenCode runtime's own 4xx message, which is passed through scrubbed. When the public line hides a cause, or a failure is unhandled, the service journal (stderr) gets one line with the class names and the scrubbed cause chain, so an operator still sees the cause (the exact rule is in `docs/WEB.md`, "Error contract"). Recorded failure text is status data, not an error body: the last onboarding, apply, update and recovery results, and a project's retry and backoff reasons and newest notice. It is redacted when it is read, but it can still name internal paths. The journal is not sent to the browser by the public error path, but the signed-in Logs page (`GET logs`) shows redacted web-service journal entries, and those can still include internal paths. Treat the journal as operator-only.

## What is not verified

- The lifecycle guards and memory scope checks have only been exercised by the offline suite.
- A same-user process can forge OpenCode sessions or controller state. The controller does not protect against the owner's own account.
- Live GitHub, OpenCode and provider behaviour is not verified by automated checks. See [VALIDATION.md](VALIDATION.md).

## Reporting a security issue

Private vulnerability reporting is **not currently enabled** for `bigtcze/autocontroller`, so there is no private reporting form yet.

- Do not post exploit details, proof-of-concept code, credentials or tokens in a public Issue, PR or comment.
- Open a public Issue that says only that you have a security concern and asks the maintainer for a private contact channel. Leave out all technical details.
