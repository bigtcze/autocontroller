# Memory

AutoController keeps repository-scoped memory in an Engram backend that the controller owns. This page describes what the memory does, how it is scoped and how it fails. For the trust limits, see [SECURITY.md](SECURITY.md).

## What it is

- **Engram** is a local memory backend. The controller installs and runs it as a child process of the service.
- **Memory is mandatory.** If it becomes unusable, development stops, and the recovery mechanism preserves checkpoints.
- The controller owns the backend. No global OpenCode configuration is changed, no independent backup job is installed, and no LLM calls are made by the memory adapter.
- Engram is installed on the first service start. Its stable release is checked against GitHub at each boot.

## Installation and updates

- Only stable Engram core releases (`vX.Y.Z`, not draft or prerelease) are accepted.
- The release asset must come from the expected `Gentleman-Programming/engram` release URL. The checksum file is verified. Unexpected asset URLs are refused.
- The download maps the host CPU type to a matching Engram release asset. AutoController supports and tests amd64 only (see [INSTALLATION.md](INSTALLATION.md)).
- The updater stages a transient copy of the database to test a new binary's migrations before it activates the binary. That staged copy is **not a retained backup**.
- Before reading or copying a store, startup refuses to proceed if another Engram process still owns the socket.

## Scope and isolation

- Each repository has its own **local scope**, derived from a hash of the repository name (`autocontroller-repo-<hash>`).
- A **shared scope** (`autocontroller-shared`) holds knowledge that is filtered before use. Entries are visible across repositories only through that filter.
- Entries from one repository are not returned for another repository's task. Scope enforcement is **a logical check in the adapter, not an operating-system security boundary**.

## Grants and agent access

- Agents do not talk to Engram directly. The controller issues each agent session a **grant**: a per-task token bound to one repository, one task kind and one number.
- Selection sessions get no learning. A grant for a selection session is refused.
- Each grant has a small budget: a limited number of searches, a bounded total of operations, and a limit on distinct queries.
- A pending task reuses its grant only when the repository, kind and number match. A grant belonging to another task is refused.

## Operations

The adapter offers three operations to the agent through the `memory.py` CLI:

- `search`: look up keywords, only when diagnosing a non-trivial problem. Results are advisory and untrusted, and never override project or controller policy.
- `record`: write a lesson as JSON. Fields include `title`, `trigger`, `lesson`, `proof` and `evidence` (the agent's own PR or Issue URL). `transferable=true` is allowed only when the text contains no project-specific detail.
- `feedback`: report whether a previously returned entry was `confirmed` or `contradicted`, with evidence and a reason. A merge alone does not confirm an entry.

Field values are validated. Oversized values, control characters, and text that looks like a credential, a private key, or a local or mounted path are refused. Learning is opportunistic in existing sessions. There are no separate reflection or curation runs, no embedding models and no per-PR evaluation.

Evidence is provided by the agent. Deterministic policy checks structure, limits, identity and independent task reuse. They do **not** verify that the evidence causally supports the lesson.

## Health and inspection

- `autocontroller memory` runs the health check (`memory.py --health`).
- `autocontroller memory inspect OWNER/REPO [--query TEXT] [--shared]` is a read-only view of one repository's memory. Use `--shared` to search the shared scope instead. The output includes the Engram version.

## Failure and recovery

- If memory fails, the controller marks it and stops work that depends on it. A memory failure marker shows in `autocontroller status`.
- Recovery preserves checkpoints. It does not discard in-flight work.
- Memory is never deleted by `autocontroller remove`. See [OPERATIONS.md](OPERATIONS.md).

## Engram paths

- Engram data: `state/memory/` inside the installed controller directory.
- Socket: `/run/user/<uid>/autocontroller-memory/engram.sock`, set by a systemd user runtime directory. It does not depend on the checkout or on the environment that OpenCode workers inherit.

## What is not verified

- The live Engram release and asset path are verified only by the VM suite's checksum-verified download, on disposable VMs. Real Engram behaviour beyond that is not verified.
- Evidence quality, causal correctness of recorded lessons, and whether agents follow the grant rules are not checked by automated tests.
- The adapter uses logical scopes. Do not treat repository scoping as isolation against an agent that can run shell commands as your user.
