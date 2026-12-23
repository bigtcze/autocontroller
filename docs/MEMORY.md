# Memory

AutoController keeps repository-scoped memory in an Engram backend that the controller owns. This page describes what the memory does, how it is scoped and how it fails. For the trust limits, see [SECURITY.md](SECURITY.md).

## What it is

- **Engram** is a local memory backend. The controller installs and runs it as a child process of the service.
- **Memory is mandatory.** If it becomes unusable, development stops, and the recovery mechanism preserves checkpoints.
- The controller owns the backend. No global OpenCode configuration is changed, no independent backup job is installed, and no LLM calls are made by the memory adapter.
- Engram is the binary pinned in `runtime.lock.json` (see [RUNTIME.md](RUNTIME.md)). It is staged on the first service start from the verified runtime package. There is no latest-release lookup and no independent upgrade.

## Installation and updates

- Each generation is a copy of the pinned binary. Its SHA256 is checked against the lock after the copy, and a functional probe must report the pinned version before the generation becomes active.
- If the runtime package is missing or corrupt, startup installs the pinned Engram package once (pinned URL, checked against the lock's SHA256). If that fails, an already staged generation with the exact pinned version and SHA256 still starts; otherwise memory is unavailable.
- An active generation with an older version is upgraded to the pinned version when the controller release changes the pin. A failed candidate keeps the previous generation.
- An active generation with a different binary SHA256 is restaged, never run. Data recorded by a newer Engram than the pinned one is refused: an older Engram is never pointed at newer data.
- Only Linux amd64 is pinned. AutoController supports and tests amd64 only (see [INSTALLATION.md](INSTALLATION.md)).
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

- `autocontroller memory` prints the Engram diagnostics first (read-only, see below), then runs the explicit functional check (`memory.py --health`) and keeps its exit status.
- `autocontroller memory inspect OWNER/REPO [--query TEXT] [--shared]` is a read-only view of one repository's memory. Use `--shared` to search the shared scope instead. The output includes the Engram version.
- `autocontroller status` and `autocontroller doctor` show a short Engram section (state, cause, last functional probe, last failure). Both are read-only. They never run the functional probe and never start, repair or write to Engram; they make only a bounded socket connect and `GET /health`.

### Web memory browser

The web console has a **Memory** page (issue #137, see [WEB.md](WEB.md#memory-page)) that lists the records of every
repository and the shared scope, with server-side paging and filters, and lets an operator view, edit or delete one
record. Edits and deletes use the revision the record was loaded at; a changed record is refused, never overwritten. The
page's text search matches the title, trigger, lesson and proof only.
Deleting is a soft delete: the record is hidden from the browser and no longer returned to agents by `search`. Writes
are refused while the memory failure marker exists, and the page never creates records. The page reads the store through
a read-only adapter, because the Engram 3.9.0 observation list and search routes take no offset or cursor (search takes only `q`, `type`, `scope`, `org`, `limit`, `match_mode` and `response_format`; `offset` appears only on the conflict list routes).
An edit keeps the record's key, which was derived from the trigger and lesson when the record was made. A later agent `record` of the edited lesson therefore does not match it by key and may create a new candidate. Shared-scope edits use the same field rules (cleaning and length limits) but not the record-time check that shared text must not name its source repository: the operator is responsible for that wording.

### Diagnostics record

The controller writes a sanitized record to `state/memory/health.json` (atomic, private) when Engram starts, when a functional probe passes or fails, during a transient retry, when recovery succeeds or fails, and at clean shutdown. It holds only process ids and start times, the phase (`starting`, `running`, `retrying`, `stopped`, `failed`), the active version, the last probe result and the last failure: its time, a kind (`startup`, `transient`, `non-transient`) and a bounded message. It never holds secrets, observations, queries or request bodies. A later start keeps the previous failure as history. A write failure is logged and never changes controller or recovery behaviour.

`lifecycle.engram_diagnostics` derives one state from this record, the failure marker, `active.json` against the pinned lock, the controller and Engram process identity (pid plus start ticks), a bounded socket connect and `GET /health`:

- `healthy`: the controller runs, Engram is running, its socket and HTTP health answer, and the last functional probe passed.
- `starting`, `retrying`: startup or bounded transient recovery is in progress.
- `stopped`: intentional stop. The controller exited cleanly and Engram is controller-managed; this is not a failure. It counts only while the controller unit is `inactive` (or the recording controller is still shutting down).
- `failed`: the controller or Engram failed (startup, exhausted recovery or another controller failure; see the cause), and the controller is not running. This is a failure, not an intentional stop.
- `unhealthy`: the controller runs, but the Engram process, socket, HTTP health or probe is bad, or the probe is stale.
- `unknown`: no or unreadable record. Evidence from a stopped or failed controller is reported as historical. A clean-stop record from an earlier run while the unit is not `inactive` also reads as `unknown` (or as `failed` when the unit is `failed`).

The diagnostics dict is the reusable contract that a future management view can consume. It is not an existing API.

## Failure and recovery

- If memory fails, the controller marks it and stops work that depends on it. A memory failure marker shows in `autocontroller status`.
- Every availability check (the periodic health and functional probes, and the gate before new work) goes through one bounded verification. Engram requests time out after 10 s.
- Only communication failures get bounded recovery: no answer, a reset or timeout, or a 5xx HTTP status, from the controller's own checks or recorded by the learning adapter. A 4xx answer is a deliberate refusal of the request (for example an ownership or isolation conflict) and fails closed at once. The adapter tags its `state/memory/failure` marker `transient` for these. Such a failure gets three availability checks in total, 5 s apart. Each check can itself take up to the 10 s request timeout per Engram request, so total recovery can exceed 3 × 5 s. Stop is honoured between attempts. Each retry is the safe probe (`Backend.probe()` with `initialize=False`). No learning write is replayed.
- Ownership and integrity failures fail closed at once, with no wait and no probe: an observation outside the permitted scope, a session identity mismatch, an unacknowledged write, an invalid or oversized response, an unhealthy status, a missing capability, or a probe mismatch. The marker stays untagged. A dead Engram process also fails at once.
- If a retry answers with an integrity failure instead of a communication failure, recovery ends at once and fails closed.
- While verification runs, admission of new work is paused. Already-running OpenCode sessions are not interrupted. When a check succeeds, the controller clears `state/memory/failure` and continues without restarting the controller or Engram.
- If all three checks fail, the controller records the failure marker and fails closed through the existing shutdown (`MEMORY/CONTROLLER BLOCKED`, exit 70). It logs the exception type and a sanitized cause, with no request bodies or query strings. The unit's `Restart=on-failure` applies as before.
- Recovery preserves checkpoints. It does not discard in-flight work.
- Memory is never deleted by `autocontroller remove`. See [OPERATIONS.md](OPERATIONS.md).

## Engram paths

- Engram data: `state/memory/` inside the installed controller directory.
- Socket: `/run/user/<uid>/autocontroller-memory/engram.sock`, set by a systemd user runtime directory. It does not depend on the checkout or on the environment that OpenCode workers inherit.

## What is not verified

- The pinned Engram archive is fetched and checksum-verified in Required CI, and its install is covered by the VM suite on disposable VMs. Real Engram behaviour beyond the opt-in real-binary run in [E2E_TESTING.md](E2E_TESTING.md) is not verified.
- Evidence quality, causal correctness of recorded lessons, and whether agents follow the grant rules are not checked by automated tests.
- The adapter uses logical scopes. Do not treat repository scoping as isolation against an agent that can run shell commands as your user.
