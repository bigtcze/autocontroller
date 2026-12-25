"""Settlement and observation for the safe wrapper: waiting until owned sessions are quiet, reading each
session's native execution state, quota evidence and terminal result, and reporting the pending root as active,
unresolved, unstarted, settled or stopped. Unknown or unreadable state is reported as unresolved, never as settled."""

import os
import time
import urllib.parse
from pathlib import Path

import ai_quota
import guard_api
import guard_checkout
import guard_marker
import guard_sessions

QUIET_SECONDS = 60


def wait_for_sessions_to_settle(root_id=None):
    quiet_since = None
    saw_descendant = False

    while True:
        active = guard_sessions.active_sessions()

        if active:
            if root_id:
                roots = guard_sessions.active_root_sessions(
                    active
                )

                foreign = [
                    root
                    for root in roots
                    if root != root_id
                ]

                if foreign:
                    raise RuntimeError(
                        "Unexpected concurrent project "
                        "root session(s): "
                        + ", ".join(foreign)
                    )

                if any(
                    session_id != root_id
                    for session_id in active
                ):
                    saw_descendant = True

            quiet_since = None

            guard_api.log(
                "Still active: "
                + ", ".join(active)
            )

        elif quiet_since is None:
            quiet_since = time.monotonic()

            guard_api.log(
                "No active project sessions; "
                "starting settle period"
            )

        elif (
            time.monotonic() - quiet_since
            >= QUIET_SECONDS
        ):
            return saw_descendant

        time.sleep(5)


def stall_snapshot():
    """Read-only owned-tree snapshot for the controller's model-stall check. Never interrupts or writes the marker."""
    guard_api.verify_v2_service()
    if not guard_marker.marker_exists():
        raise RuntimeError("No pending marker; nothing owned to inspect")
    root = guard_marker.load_marker().get("session_id")
    if not isinstance(root, str) or not root:
        raise RuntimeError("Pending marker has no session_id")
    tree = guard_sessions.owned_tree(root)
    jobs = guard_sessions.owned_jobs(tree)
    return {"root": root,
            "sessions": [session_id for session_id, _ in tree],
            "jobs": [{"id": job["id"], "kind": job.get("kind"), "status": job.get("status"),
                      "sessionID": job.get("sessionID")} for job in jobs],
            "busy": {session_id: _session_busy(session_id) for session_id, _ in tree}}


def _session_busy(session_id):
    """True while the durable log shows a foreground tool, shell or compaction still open.

    Foreground shells, MCP tools and compactions are not background jobs, so the job list cannot see them. The
    synced watermark is required, as in _native_execution_state: an unsynchronized or malformed log fails closed.
    """
    events = guard_sessions.session_log(session_id)
    if not isinstance(events, list):
        raise RuntimeError("Invalid durable session log")
    watermark = None
    durable_rows = []
    for event in events:
        if not isinstance(event, dict):
            raise RuntimeError("Malformed durable session event")
        if event.get("type") == "log.synced":
            if event.get("aggregateID") != session_id:
                raise RuntimeError("Session log watermark aggregate mismatch")
            watermark = event.get("seq")
            continue
        durable = event.get("durable")
        if not isinstance(durable, dict) or durable.get("aggregateID") != session_id:
            continue
        seq = durable.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise RuntimeError("Invalid durable session sequence")
        durable_rows.append((seq, event))
    if not isinstance(watermark, int) or isinstance(watermark, bool):
        raise RuntimeError("Session log lacks a valid synchronized watermark")
    if any(seq > watermark for seq, _ in durable_rows):
        raise RuntimeError("Session log has events beyond its synchronized watermark")
    tools, shells, compactions = set(), 0, 0
    for _, event in durable_rows:
        typ = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if typ == "session.tool.called":
            tools.add(data.get("id"))
        elif typ in ("session.tool.success", "session.tool.failed"):
            tools.discard(data.get("id"))
        elif typ == "session.shell.started":
            shells += 1
        elif typ == "session.shell.ended":
            shells = max(0, shells - 1)
        elif typ == "session.compaction.started":
            compactions += 1
        elif typ in ("session.compaction.ended", "session.compaction.failed"):
            compactions = max(0, compactions - 1)
    return bool(tools or shells or compactions)


def _structured_quota_error(error):
    return isinstance(error, dict) and isinstance(error.get("type"), str) and error["type"] in ai_quota.QUOTA_ERROR_TYPES


def _terminal_error_type(error):
    """The native error type of a terminal failure; "unknown" when absent or without a non-empty string type."""
    error_type = error.get("type") if isinstance(error, dict) else None
    return error_type if isinstance(error_type, str) and error_type else "unknown"


def _native_time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _descendant_failure_recovers(root_state, child_idle):
    """Whether a non-quota descendant failure would really lead to recovery.

    ``root_state`` is (outcome, idle) of the settled root, or None while the root is still active or busy (no recovery
    is due). A failed or interrupted root recovers; a succeeded root recovers only when it finished before the child
    failed. A succeeded root whose idle time is at or after the child's terminal time handled the subagent itself.
    """
    if root_state is None:
        return False
    outcome, root_idle = root_state
    if outcome in {"failed", "interrupted"}:
        return True
    return outcome == "succeeded" and root_idle < child_idle


def _native_execution_state(session_id, session=None, *, allow_closed_worker=False):
    events = guard_sessions.session_log(session_id)
    if not isinstance(events, list):
        raise RuntimeError("Invalid durable session log")
    watermark = None
    executions = []
    pending_execution = None
    for event in events:
        if not isinstance(event, dict):
            raise RuntimeError("Malformed durable session event")
        if event.get("type") == "log.synced":
            if event.get("aggregateID") != session_id:
                raise RuntimeError("Session log watermark aggregate mismatch")
            watermark = event.get("seq")
            continue
        durable = event.get("durable")
        if not isinstance(durable, dict) or durable.get("aggregateID") != session_id:
            continue
        seq = durable.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            raise RuntimeError("Invalid durable session sequence")
        typ = event.get("type")
        if typ in {"session.execution.started", "session.execution.succeeded",
                   "session.execution.failed", "session.execution.interrupted"}:
            executions.append((seq, typ, event.get("data")))
            if typ == "session.execution.started":
                pending_execution = seq
            else:
                pending_execution = None
    if watermark is None or any(seq > watermark for seq, _, _ in executions):
        raise RuntimeError("Session log lacks a valid synchronized watermark")
    latest = max((row for row in executions if row[0] <= watermark), default=None)
    if latest is None:
        # A synchronized but empty experimental log is not proof of no execution.
        # OpenCode can omit historical events even for a completed session.
        session = session if isinstance(session, dict) else guard_sessions.get_session(session_id)
        times = session.get("time", {})
        if not isinstance(times, dict):
            return "unresolved", None
        idle, busy = times.get("idle"), times.get("busy")
        valid_time = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        if busy is not None and (not valid_time(busy) or not valid_time(idle) or busy > idle):
            return "unresolved", None
        if valid_time(idle) and session.get("outcome") in {"succeeded", "failed", "interrupted"}:
            return "stopped", None
        metadata = session.get("metadata")
        worker = metadata.get("codemodeAgent") if isinstance(metadata, dict) else None
        if (allow_closed_worker and valid_time(idle) and isinstance(worker, dict)
                and worker.get("childID") == session_id and worker.get("structured") is False
                and worker.get("closed") is True):
            return "stopped", None
        if watermark != 0 or busy is not None or idle is not None or session.get("outcome") is not None:
            return "unresolved", None
        page = guard_api.opencode_api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/message?limit=20", envelope=True)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise RuntimeError("Invalid message page for unstarted session probe")
        # Empty history plus an empty message page and no execution timestamps.
        # Root ownership and any previously accepted work are checked by observe_pending.
        return ("unstarted", None) if not page["data"] and not (page.get("cursor") or {}).get("next") else ("unresolved", None)
    _, typ, data = latest
    metadata = session.get("metadata") if isinstance(session, dict) else None
    marker = metadata.get("codemodeAgent") if isinstance(metadata, dict) else None
    closed_worker = (allow_closed_worker and isinstance(marker, dict)
                     and marker.get("childID") == session_id and marker.get("structured") is False
                     and marker.get("closed") is True)
    if pending_execution is not None:
        return ("stopped", typ) if closed_worker else ("active", None)
    if typ == "session.execution.started":
        return ("stopped", typ) if closed_worker else ("active", None)
    if typ == "session.execution.interrupted" and isinstance(data, dict) and data.get("reason") == "shutdown":
        return ("stopped", typ) if closed_worker else ("active", None)
    return ("stopped", typ)


def observe_pending():
    guard_api.verify_v2_service()
    if not guard_marker.marker_exists():
        return {"state": "unstarted", "evidence": [], "text": "", "head_before": None}
    marker = guard_marker.load_marker()
    root_id = marker.get("session_id")
    if (root_id and marker.get("status") == "starting" and marker.get("session_allocated") is False
            and os.environ.get("AUTONOMY_QUOTA_STATE")):
        # Exact preallocated ID never created: conclusively unstarted only when nothing owns it.
        title = marker.get("title")
        if (guard_sessions.get_session_optional(root_id) is None and isinstance(title, str) and title
                and not guard_marker.previous_guard_alive(marker) and not guard_sessions.active_sessions() and guard_checkout.repo_startable()
                and guard_sessions.find_root_session_by_title(title) is None):
            return {"state": "unstarted", "evidence": [], "text": "", "head_before": marker.get("head_before"),
                    "attempt_id": root_id, "complete": True, "unresolved_identities": []}
    if not root_id:
        title = marker.get("title")
        matches = guard_sessions.find_root_session_by_title(title) if isinstance(title, str) and title else None
        if matches is None:
            if (isinstance(title, str) and title and marker.get("status") == "starting"
                    and not guard_marker.previous_guard_alive(marker) and not guard_sessions.active_sessions()):
                return {"state": "unstarted", "evidence": [], "text": "", "head_before": marker.get("head_before")}
            return {"state": "unresolved", "evidence": [], "text": "", "head_before": marker.get("head_before")}
        root_id = matches
        marker = guard_marker.enrich_marker(marker, root_id)
        guard_marker.save_marker(marker)
    root_info = guard_sessions.get_session(root_id)
    if root_info.get("parentID") or guard_sessions.session_directory(root_info) is None or str(Path(guard_sessions.session_directory(root_info)).resolve()) != str(guard_api.ROOT):
        raise RuntimeError("Pending root ownership/path validation failed")
    if marker.get("title") and root_info.get("title") != marker.get("title"):
        raise RuntimeError("Pending root title does not match marker")
    tree = guard_sessions.owned_tree(root_id)
    # Required observation order: jobs, inboxes, then active snapshot.
    jobs = guard_sessions.owned_jobs(tree)
    inboxes = guard_sessions.owned_inbox(tree)
    active = guard_sessions.active_sessions()
    active_owned = {sid for sid, _ in tree} & set(active)
    if active and not set(active).issubset({sid for sid, _ in tree}):
        raise RuntimeError("Foreign active project session prevents pending observation")
    evidence = quota_evidence(root_id, marker)
    native_unresolved = [f"{row['session_id']}/{row['turn_id']}" for row in evidence if row.get("unresolved")]
    malformed_ids = [f"{row['session_id']}/{row['turn_id']}" for row in evidence if row.get("malformed_variant")]
    state_path = os.environ.get("AUTONOMY_QUOTA_STATE")
    # An explicit gate attribution for this exact attempt resolves a model-less native terminal.
    attributed = (ai_quota.project_attribution(Path(state_path), f"project:{guard_api.PROJECT_NAME}", root_id, native_unresolved)
                  if state_path and native_unresolved else {})
    for row in evidence:
        identity = f"{row['session_id']}/{row['turn_id']}"
        if identity in attributed:
            row["provider_id"], row["model_id"], row["variant"] = attributed[identity]
            row["unresolved"] = False
    unresolved_ids = [identity for identity in native_unresolved if identity not in attributed]
    base = {"evidence": evidence, "text": "", "head_before": marker.get("head_before"),
            "attempt_id": root_id, "complete": True,
            "unresolved_identities": unresolved_ids,
            "malformed_identities": malformed_ids,
            "repository_problem": guard_checkout.repairable_problem()}
    if jobs or inboxes:
        return {"state": "unresolved", **base}
    if active_owned:
        return {"state": "active", **base}
    states = [_native_execution_state(sid, session, allow_closed_worker=index > 0)
              for index, (sid, session) in enumerate(tree)]
    if any(state == "active" for state, _ in states):
        return {"state": "active", **base}
    if any(state == "unresolved" for state, _ in states):
        return {"state": "unresolved", **base}
    if states[0][0] == "unstarted":
        if (len(tree) != 1 or evidence or marker.get("settled_message") or marker.get("last_resume")
                or marker.get("resume_attempts")):
            return {"state": "unresolved", **base}
        return {"state": "unstarted", **base}
    if unresolved_ids:
        return {"state": "unresolved", **base}
    if any(state == "unstarted" for state, _ in states[1:]):
        return {"state": "unresolved", **base}
    root_session = tree[0][1]
    if root_session.get("outcome") == "succeeded":
        final = final_assistant(root_id)
        accepted_message = marker.get("settled_message") if marker.get("status") == "settled" else None
        if accepted_message and final is not None and final[0] != accepted_message:
            return {"state": "stopped", **base}
        if final is not None and not evidence and normal_completion(root_id, False) is not None:
            page = guard_api.opencode_api("GET", f"/api/session/{urllib.parse.quote(root_id, safe='')}/message?limit=20", envelope=True)
            rows = page.get("data") if isinstance(page, dict) else None
            assistant = next((row for row in rows or [] if isinstance(row, dict) and row.get("id") == final[0]), None)
            text = "".join(part.get("text", "") for part in (assistant or {}).get("content", [])
                           if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
            if assistant is None:
                raise RuntimeError("Final assistant message not present in bounded page")
            marker.update(status="settled", settled_message=final[0], settled_at=time.time())
            guard_marker.save_marker(marker)
            return {"state": "settled", **base, "text": text, "settled_message": final[0]}
    return {"state": "stopped", **base}


def quota_evidence(session_id, marker=None):
    """Return current-attempt structured quota evidence from an owned root/descendant, including terminal native time."""
    queue = [session_id]
    seen = set()
    active = guard_sessions.active_sessions()
    evidence = []
    root_state = None  # (outcome, idle) of the root once it is settled; the root is visited before any descendant
    threshold = marker.get("last_resume", marker.get("started")) if isinstance(marker, dict) else None
    threshold_ms = threshold * 1000 if isinstance(threshold, (int, float)) and not isinstance(threshold, bool) else None
    while queue:
        current = queue.pop(0)
        if current in seen:
            raise RuntimeError("Session parent cycle in quota evidence")
        seen.add(current)
        session = guard_sessions.get_session(current)
        directory = guard_sessions.session_directory(session)
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(guard_api.ROOT):
            raise RuntimeError("Quota evidence session is outside the managed project")
        if current != session_id and session.get("parentID") not in seen:
            raise RuntimeError("Quota evidence descendant has an unexpected parent")
        if current == session_id:
            root_times = session.get("time") if isinstance(session.get("time"), dict) else {}
            root_idle, root_busy = root_times.get("idle"), root_times.get("busy")
            root_settled = (current not in active and _native_time(root_idle) and root_idle > 0
                            and (root_busy is None or (_native_time(root_busy) and root_busy <= root_idle)))
            root_state = (session.get("outcome"), root_idle) if root_settled else None
        children = guard_sessions.paged_sessions(f"parentID={urllib.parse.quote(current, safe='')}&limit=100")
        for child in children:
            child_id = child.get("id")
            if not isinstance(child_id, str) or not child_id:
                raise RuntimeError("Invalid quota evidence descendant")
            queue.append(child_id)

        if current in active or session.get("outcome") != "failed":
            continue
        times = session.get("time")
        idle = times.get("idle") if isinstance(times, dict) else None
        busy = times.get("busy") if isinstance(times, dict) else None
        if (not isinstance(idle, (int, float)) or isinstance(idle, bool) or idle <= 0
                or (busy is not None and (not isinstance(busy, (int, float)) or isinstance(busy, bool) or busy > idle))):
            continue
        page = guard_api.opencode_api("GET", f"/api/session/{urllib.parse.quote(current, safe='')}/message?limit=20", envelope=True)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise RuntimeError("Invalid message page for quota evidence")
        rows = page["data"]
        if any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("Invalid message row for quota evidence")
        cursor = page.get("cursor")
        older = cursor.get("next") if isinstance(cursor, dict) else None
        pages = [rows]
        for _ in range(20):
            if not older:
                break
            if not isinstance(older, str):
                raise RuntimeError("Invalid quota message cursor")
            older_page = guard_api.opencode_api("GET", f"/api/session/{urllib.parse.quote(current, safe='')}/message?limit=100&cursor={urllib.parse.quote(older, safe='')}", envelope=True)
            if not isinstance(older_page, dict) or not isinstance(older_page.get("data"), list):
                raise RuntimeError("Invalid paged quota message response")
            rows = older_page["data"]
            if any(not isinstance(row, dict) for row in rows):
                raise RuntimeError("Invalid paged quota message row")
            pages.append(rows)
            info = older_page.get("cursor")
            nxt = info.get("next") if isinstance(info, dict) else None
            if nxt == older:
                raise RuntimeError("Repeated quota message cursor")
            older = nxt
        flattened = [row for group in pages for row in group]
        idles = [index for index, row in enumerate(flattened) if row.get("type") == "idle"]
        if not idles:
            continue
        idle_index = idles[0]
        terminal = flattened[idle_index]
        turn_id = terminal.get("id")
        if terminal.get("outcome") != "failed" or not isinstance(turn_id, str) or not turn_id:
            continue
        terminal_time = (terminal.get("time") or {}).get("created") if isinstance(terminal.get("time"), dict) else None
        if threshold_ms is not None and (not isinstance(terminal_time, (int, float)) or terminal_time < threshold_ms):
            continue
        prior_idle = idles[1] if len(idles) > 1 else len(flattened)
        turn_rows = flattened[idle_index + 1:prior_idle]
        assistant = next((row for row in turn_rows if row.get("type") == "assistant"), None)
        error = terminal.get("error") or (assistant.get("error") if assistant else None)
        error_type = _terminal_error_type(error)
        # Every positively terminal failure is evidence. A non-quota failure of a descendant counts only when the
        # settled root did not already handle it (quota types keep the descendant behaviour unchanged).
        if not _structured_quota_error(error) and current != session_id and not _descendant_failure_recovers(root_state, idle):
            continue
        model = assistant.get("model") if assistant else None
        # An empty/malformed assistant ref must not mask a session-level explicit model.
        if not isinstance(model, dict) or not model:
            model = session.get("model")
        identity = ai_quota.ref_identity(model)
        # A present but malformed variant cannot be attributed to any model: it fails closed as
        # its own class, never as a model-less row that a legacy resolver could clear.
        malformed_variant = isinstance(model, dict) and bool(model) and ai_quota.variant_of(model) is None
        provider_id, model_id, variant = identity if identity else (None, None, None)
        evidence.append({"session_id": current, "provider_id": provider_id,
                         "model_id": model_id, "variant": variant, "error_type": error_type,
                         "turn_id": turn_id, "terminal_at": terminal_time,
                         "unresolved": identity is None and not malformed_variant,
                         "malformed_variant": malformed_variant})
    return evidence


def final_assistant(session_id):
    """(message_id, completed) when the root finished cleanly and its last answer stopped, else None.

    Malformed API responses raise, so the caller fails closed into same-root reconciliation.
    """
    session = guard_sessions.get_session(session_id)
    directory = guard_sessions.session_directory(session)
    if session.get("parentID") or not isinstance(directory, str) or str(Path(directory).resolve()) != str(guard_api.ROOT):
        return None
    if session.get("outcome") != "succeeded":
        return None
    times = session.get("time")
    if not isinstance(times, dict):
        return None
    idle = times.get("idle")
    if not isinstance(idle, (int, float)) or isinstance(idle, bool) or idle <= 0:
        return None
    busy = times.get("busy")
    if busy is not None:
        if not isinstance(busy, (int, float)) or isinstance(busy, bool) or idle < busy:
            return None
    quoted = urllib.parse.quote(session_id, safe="")
    page = guard_api.opencode_api("GET", f"/api/session/{quoted}/message?limit=20", envelope=True)
    if not isinstance(page, dict) or not isinstance(page.get("data"), list):
        raise RuntimeError("Invalid message page for completion probe")
    rows = page["data"]
    if any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Invalid message row for completion probe")
    index = 0
    while index < len(rows) and rows[index].get("type") == "idle":
        index += 1
    if index >= len(rows):
        return None
    last = rows[index]
    message_id = last.get("id")
    completed = (last.get("time") or {}).get("completed") if isinstance(last.get("time"), dict) else None
    if last.get("type") != "assistant" or last.get("finish") != "stop":
        return None
    if not isinstance(message_id, str) or not message_id:
        return None
    if not isinstance(completed, (int, float)) or isinstance(completed, bool):
        return None
    return message_id, completed


def normal_completion(session_id, saw_descendant):
    """Final message id when completion is verified without a reconciliation turn, else None."""
    if saw_descendant or guard_sessions.active_sessions():
        return None
    final = final_assistant(session_id)
    if final is None:
        return None
    message_id, completed = final
    seen = {session_id}
    pending = [session_id]
    while pending:
        parent = pending.pop()
        for child in guard_sessions.paged_sessions(f"parentID={urllib.parse.quote(parent, safe='')}&limit=100"):
            child_id = child.get("id")
            if not isinstance(child_id, str) or not child_id:
                raise RuntimeError("Invalid descendant session id")
            if child_id in seen:
                raise RuntimeError(f"Session parent cycle detected at {child_id}")
            seen.add(child_id)
            times = child.get("time")
            idle = times.get("idle") if isinstance(times, dict) else None
            if not isinstance(idle, (int, float)) or isinstance(idle, bool):
                return None
            # A subagent that finished after the root's final answer is unresolved work.
            if idle > completed:
                return None
            pending.append(child_id)
    return message_id
