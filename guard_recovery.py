"""Recovery and interruption continuation for the safe wrapper: the same-root recovery turn that finishes
an interrupted run, its completion nonce, and the cycle that decides whether a recovery may resume. A
recovery is admitted only through guard_admission and only into a root this guard owns."""

import os
import secrets
import subprocess
import time

import guard_admission
import guard_api
import guard_checkout
import guard_marker
import guard_sessions
import guard_settlement


def _capture_process(process):
    output = []
    output_length = 0

    if process.stdout is None:
        raise RuntimeError(
            "Cannot capture OpenCode recovery output"
        )

    for line in process.stdout:
        print(
            line,
            end="",
            flush=True,
        )
        output.append(line)
        output_length += len(line)
        while output_length > 256_000 and len(output) > 1:
            output_length -= len(output.pop(0))

    rc = process.wait()
    if output and not output[-1].endswith("\n"):
        # The child's last line has no newline (issue #334): end it before the wrapper's next status line, so that
        # line is not glued onto the child's text (controller_protocol.task_deferral reads whole lines).
        print(flush=True)
        output[-1] += "\n"
    return (
        rc,
        "".join(output),
    )


def recovery_prompt(nonce, rejection=""):
    rejected = (
        "\n- This phase is NOT accepted yet. Unsatisfied at the last check: " + rejection
        + "\n  Check the current state and resolve exactly this. Reporting the phase as complete again does not resolve it. "
          "Keep valid work, test and review evidence; do not repeat it."
    ) if rejection else ""
    return f"""You are Orchestrator, the native `orchestrator` agent. Resume and reconcile the interrupted autonomous task IN THIS EXISTING SESSION.

Repository: {guard_api.ROOT} (existing checkout only; no clone or git worktree).
Controller phase: {os.environ.get("AUTONOMY_PHASE", "code")}.{rejected}
- Read AGENTS.md and relevant .agents contracts; ignore legacy autonomous orchestration policies.
- Do not deliberately saturate shared host CPU, memory or disk I/O for diagnostics or tests. Normal builds and tests are unaffected; simulate faults and delays deterministically instead of creating artificial resource pressure.
- Create ad-hoc temporary files, directories and scripts with `mktemp`; never reuse globally named temporary helpers across projects.
- These two shared-host rules apply to all roles; include them explicitly in every subagent assignment, including retries and reviews.
- Before changing anything, inspect git status, branch, local changes, this session's GitHub Issue/PR and CI. Preserve uncommitted changes. Resume the SAME task; never choose new work or adopt unrelated Issues.
- Recover only the interrupted phase:
  - For phase 'code' or 'repair': finish the PR through the existing fixer/independent oracle workflow, then complete the required local verification, then push and open or update the PR (draft until ready); DO NOT merge. The controller verifies CI and merges. Determine what remains from the real session, PR/checkout, test and review evidence before repeating anything. Preserve valid evidence for its actual scope; reject stale or unknown evidence and never reconstruct it as success. Do not redo verified completed slices, tests or reviews without a material reason. If a completed oracle approve exists for the exact current committed tree (pushed or not) and nothing invalidated it, do not start another oracle review merely because the session restarted; a changed tree needs the normal review flow (fresh oracle session, NEW review, correction diff). Do not push a tree that has not been approved and verified (except a phase 'code' deferral push, see below). If this session was a PROLONGED CI WAIT ASSESSMENT, finish it and end with its AUTOCONTROLLER_CI_WAIT verdict line before the nonce.
  - For phase 'selection': this was READ-ONLY backlog triage, NOT an assigned coding Issue. Never modify code, git state, Issues, Project fields or PRs. Never start coding during selection. If AUTOCONTROLLER_SELECT_ISSUE or AUTOCONTROLLER_NO_ACTION was already emitted in this session, keep that decision and any AUTOCONTROLLER_ISSUE_BLOCKED lines unchanged; otherwise finish triage from the existing Project candidates and emit exactly one decision marker (plus any AUTOCONTROLLER_ISSUE_BLOCKED lines) before the recovery completion nonce. Repeat every AUTOCONTROLLER_ISSUE_BLOCKED line and the decision marker together in your final message, because only the final message is read for blockers.
- Never claim merge/completion without checking live GitHub state. If an approach failed, investigate an alternative authorized approach. When progress is genuinely blocked by a legitimate external dependency (not a failure you can resolve; for example a time-based waiting period or an external outage), push all work, leave the checkout clean with nothing unpushed (the one exception to the push order, for phase 'code' only: a deferral push parks incomplete work and is not a merge candidate; pushing lets the controller release the task safely and resume it later, and on resume the CI-wait rule in the work prompt applies before full local verification), record concise evidence on the PR or Issue, and emit exactly this one line immediately before the completion nonce: `AUTOCONTROLLER_TASK_DEFERRED: until=<UTC ISO-8601 with timezone, e.g. 2026-01-31T12:00:00Z, or unknown> reason=<one line>`. This deferral line applies to phase `code` only; a repair phase has no deferral. Never use that line for actionable work, failing tests or review findings. Never stop, suspend or abandon the task otherwise, and never request human approval; no blind retries, no branch-protection bypass, no controller changes.

{os.environ.get("AUTOCONTROLLER_LEARNING_INSTRUCTIONS", "")}

Only once reconciliation is complete, emit this as the final line:
{nonce}
"""


def resume_turn(session_id, marker, quota_context=None, rejection=""):
    if guard_sessions.get_session_optional(
        session_id
    ) is None:
        raise RuntimeError(
            "Recorded pending session no longer exists: "
            + session_id
        )
    guard_admission.verify_native_agents()

    nonce = (
        "PROJECT_RECOVERY_COMPLETE_"
        + secrets.token_hex(12)
    )

    previous_attempts = int(marker.get("resume_attempts", 0))

    command = [
        guard_api.REAL,
        "run",
        "--session",
        session_id,
    ]

    if marker.get("agent"):
        command += [
            "--agent",
            str(marker["agent"]),
        ]

    if marker.get("model"):
        command += [
            "--model",
            str(marker["model"]),
        ]

    command.append(
        recovery_prompt(nonce, rejection)
    )

    guard_api.log(
        "Resuming interrupted root session: "
        + session_id
    )

    evidence = quota_context.get("evidence") if quota_context else None
    attempt_id = quota_context.get("attempt_id") if quota_context else None
    if quota_context:
        evidence = {identity: model for identity, model in evidence.items()
                    if identity in quota_context.get("unresolved", set()) or model is not None}
        # Late native re-read, outside the flock: any structured quota identity or
        # active work that differs from the observed set fails closed before spawn.
        # Residual window: a client starting a turn after this read is still caught by
        # the post-spawn quota_evidence check in finish_recovery.
        if not guard_admission.quota_evidence_unchanged(evidence, guard_settlement.quota_evidence(session_id, marker)) or guard_sessions.active_sessions():
            raise RuntimeError("Native quota evidence changed before admission; no recovery spawned")
    admission = guard_admission.paid_admission(marker if quota_context else None, evidence, attempt_id)
    with admission as allowed:
        if not allowed:
            raise RuntimeError("Shared AI quota state blocks paid recovery admission")
        marker["pid"] = os.getpid()
        marker["boot_id"] = guard_marker.current_boot_id()
        marker["status"] = "resuming"
        marker["resume_attempts"] = previous_attempts + 1
        marker["last_resume"] = time.time()
        guard_marker.save_marker(marker)
        process = subprocess.Popen(command, cwd=guard_api.ROOT, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, bufsize=1)
    rc, output = _capture_process(process)

    if rc:
        raise RuntimeError(
            "OpenCode recovery continuation "
            f"exited with {rc}"
        )

    if nonce not in output:
        raise RuntimeError(
            "Recovery continuation returned "
            "without its completion token; "
            "pending cycle preserved"
        )

    if guard_settlement.quota_evidence(session_id, marker):
        raise RuntimeError("Structured AI execution failure in owned session tree; pending cycle preserved")
    guard_api.log(
        "Recovery turn returned; waiting "
        "for project sessions to settle"
    )

    return guard_settlement.wait_for_sessions_to_settle(
        session_id
    )


def finish_recovery(session_id, marker, quota_context=None):
    first_turn = True
    observed_ids = set(quota_context.get("evidence", {})) if quota_context else set()
    while True:
        # A controller-supplied open quota gate authorizes same-root continuation
        # past the already-reported failures; new terminal failures still stop it.
        current = guard_settlement.quota_evidence(session_id, marker)
        if any(f"{row['session_id']}/{row['turn_id']}" not in observed_ids for row in current):
            raise RuntimeError("New structured AI execution failure in owned session tree; pending cycle preserved")
        # The controller's rejection was read before this run, so only the first turn may repeat it. Otherwise the
        # wrapper reports its own live check. Selection is read-only: it is never asked to repair the checkout.
        rejection = ""
        if os.environ.get("AUTONOMY_PHASE", "code") != "selection":
            rejection = (os.environ.get("AUTOCONTROLLER_PHASE_REJECTION") if first_turn else None) or guard_checkout.repairable_problem() or ""
        saw_descendant = resume_turn(
            session_id,
            marker,
            quota_context if first_turn else None,
            rejection,
        )
        first_turn = False
        current = guard_settlement.quota_evidence(session_id, marker)
        if any(f"{row['session_id']}/{row['turn_id']}" not in observed_ids for row in current):
            raise RuntimeError("New structured AI execution failure in owned session tree; pending cycle preserved")

        if not saw_descendant:
            break

        guard_api.log(
            "Background subagent work settled; "
            "running another reconciliation turn"
        )

    problem = guard_checkout.repo_problem()
    if problem:
        raise RuntimeError(
            "Repository is not ready after recovery: " + problem
        )

    if os.environ.get("AUTONOMY_PHASE") == "selection" and os.environ.get("AUTONOMY_QUOTA_STATE"):
        # The controller reads blocker lines from the settled final message, so keep the marker it reads from.
        if guard_settlement.observe_pending()["state"] == "settled":
            guard_api.log(
                "Selection recovery settled; the controller reads its final message and releases the marker"
            )
            return

    guard_marker.release_marker()

    guard_api.log(
        "Recovered cycle completed; "
        "next cycle permitted"
    )


def recover_pending_cycle():
    marker = guard_marker.load_marker()

    if guard_marker.previous_guard_alive(
        marker
    ):
        raise RuntimeError(
            "Previous guard process is still running: "
            "PID "
            + str(marker.get("pid"))
        )

    session_id = marker.get("session_id")
    if (marker.get("status") == "starting" and marker.get("session_allocated") is False
            and isinstance(session_id, str) and session_id and os.environ.get("AUTONOMY_QUOTA_STATE")):
        # A committed allocation is retained for exact-ID recovery; a conclusive
        # not-found result lets normal scheduling retry without a duplicate root.
        if guard_marker.previous_guard_alive(marker):
            raise RuntimeError("Previous guard process is still running; marker preserved")
        title = marker.get("title")
        if not isinstance(title, str) or not title:
            raise RuntimeError("Unallocated marker lacks unique title; marker preserved")
        exact = guard_sessions.get_session_optional(session_id)
        if exact is None:
            if guard_marker.previous_guard_alive(marker) or guard_sessions.active_sessions() or not guard_checkout.repo_startable():
                raise RuntimeError("Unallocated pending root is not safely retryable; marker preserved")
            if guard_sessions.find_root_session_by_title(title) is not None:
                raise RuntimeError("Unallocated root title is ambiguous; marker preserved")
            return "absent"
        guard_marker.verify_preallocated_session(exact, session_id, title)
        if guard_marker.previous_guard_alive(marker) or guard_sessions.active_sessions() or not guard_checkout.repo_startable():
            raise RuntimeError("Exact allocated root is not safely unstarted; marker preserved")
        if guard_sessions.find_root_session_by_title(title) != session_id:
            raise RuntimeError("Exact allocated root title is ambiguous; marker preserved")
        return "allocated"
    session_id = guard_marker.resolve_pending_root(marker)

    observation = None
    quota_context = None
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation = guard_settlement.observe_pending()
        # The controller asks for a paid continuation only when deterministic
        # evidence did not release this settled root. Exact evidence is rechecked
        # under the admission flock immediately around the recovery spawn.
        if observation["state"] not in {"settled", "stopped", "unstarted"}:
            raise RuntimeError("Pending root is not positively stopped; no recovery prompt admitted")
        if not observation.get("complete"):
            raise RuntimeError("Incomplete observation cannot authorize a recovery turn")
        quota_context = {
            "attempt_id": observation.get("attempt_id"),
            "evidence": {
                f"{row['session_id']}/{row['turn_id']}":
                ((row["provider_id"], row["model_id"], row["variant"])
                 if row.get("provider_id") and row.get("model_id") and row.get("variant") else None)
                for row in observation["evidence"]
            },
            "unresolved": set(observation.get("unresolved_identities", []))
        }
        quota_context["evidence"].update({identity: None
                                          for identity in observation.get("unresolved_identities", [])})

    active = guard_sessions.active_sessions()

    if active:
        roots = guard_sessions.active_root_sessions(
            active
        )

        if not session_id:
            raise RuntimeError(
                "Pending marker cannot be associated "
                "with active project work"
            )

        if session_id not in roots:
            raise RuntimeError(
                "Active project work belongs to "
                "different root session(s): "
                + ", ".join(roots)
            )

        marker["pid"] = os.getpid()
        marker["boot_id"] = (
            guard_marker.current_boot_id()
        )
        marker["status"] = (
            "adopted-active"
        )
        marker["adopted_at"] = (
            time.time()
        )

        guard_marker.save_marker(marker)

        guard_api.log(
            "Adopted interrupted active cycle: root "
            + session_id
        )

        if os.environ.get("AUTONOMY_QUOTA_STATE"):
            return True

        guard_api.log(
            "Waiting for surviving execution "
            "before reconciliation"
        )

        guard_settlement.wait_for_sessions_to_settle(
            session_id
        )

    if not session_id:
        raise RuntimeError(
            "Pending cycle exists but its root "
            "session cannot be resolved; "
            "marker preserved"
        )

    if observation and observation["state"] == "unstarted":
        # The allocated native root is proven untouched; run's exact --session
        # target admits the original task prompt without creating another root.
        return False

    finish_recovery(
        session_id,
        marker,
        quota_context,
    )

    return True
