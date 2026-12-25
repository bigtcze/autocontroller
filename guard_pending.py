"""Pending execution lifecycle for the safe wrapper: checkpointing the marker, the guard check, clearing an
unstarted root, interrupting only owned sessions (with their jobs and inbox), retiring a timed-out root and
releasing a settled marker. Every step fails closed when ownership or state is ambiguous."""

import os
import time
import urllib.parse

import guard_api
import guard_checkout
import guard_marker
import guard_sessions
import guard_settlement

# How long --interrupt-owned waits for the owned sessions to drain before failing closed.
INTERRUPT_DRAIN_SECONDS = 30
# --retire-timed-out-root exit code: the root is stopped and kept, but the checkout is detached or mid-operation.
# controller_execution.py keeps the same value (RETIRE_CHECKOUT_REFUSED); it imports nothing from this file.
RETIRE_CHECKOUT_REFUSED = 3


def checkpoint_pending_marker():
    guard_api.verify_v2_service()

    if not guard_marker.marker_exists():
        print("No pending marker.")
        return 0

    marker = guard_marker.load_marker()

    recorded = marker.get(
        "session_id"
    )

    if recorded:
        if guard_sessions.get_session_optional(
            recorded
        ) is None:
            print(
                "Recorded pending session "
                "no longer exists:",
                recorded,
            )
            return 2

        guard_marker.enrich_marker(
            marker,
            recorded,
        )

        marker["boot_id"] = (
            marker.get("boot_id")
            or guard_marker.current_boot_id()
        )

        guard_marker.save_marker(marker)

        print(
            "Pending marker already has "
            "root session:",
            recorded,
        )

        return 0

    active = guard_sessions.active_sessions()

    if not active:
        title = marker.get(
            "title"
        )

        if title:
            session_id = (
                guard_sessions.find_root_session_by_title(
                    title
                )
            )

            if session_id:
                guard_marker.enrich_marker(
                    marker,
                    session_id,
                )
                guard_marker.save_marker(marker)

                print(
                    "Checkpointed pending root "
                    "session:",
                    session_id,
                )

                return 0

        print(
            "Pending marker exists, but no "
            "active project session can be "
            "checkpointed."
        )

        return 2

    roots = guard_sessions.active_root_sessions(
        active
    )

    if len(roots) != 1:
        print(
            "Cannot checkpoint; active roots "
            "are ambiguous:"
        )

        for root in roots:
            print("  ", root)

        return 2

    session_id = roots[0]

    guard_marker.enrich_marker(
        marker,
        session_id,
    )

    marker["boot_id"] = (
        marker.get("boot_id")
        or guard_marker.current_boot_id()
    )
    marker["checkpointed_at"] = (
        time.time()
    )

    guard_marker.save_marker(marker)

    print(
        "Checkpointed pending root session:",
        session_id,
    )

    return 0


def guard_check():
    guard_api.verify_v2_service()

    sessions = guard_sessions.active_sessions()
    ready = guard_checkout.repo_ready()
    pending = guard_marker.marker_exists()

    print("Repository ready:", ready)
    print("Pending marker:", pending)
    print("Active project sessions:", len(sessions))

    for sid in sessions:
        print("  ", sid)

    if sessions or pending or not ready:
        return 2

    print("GUARD CHECK PASSED")
    return 0


def clear_unstarted():
    """Remove only a pre-session marker after the controller observed quota.

    Two cases. A marker without session_id is removed only when no session exists under its title.
    A marker with session_id (quota-state mode only) is removed only when observe_pending proves the
    owned root never executed (or was never created), the title is non-empty and unique, and the
    exact root is either absent or carries this project's ownership metadata.

    A missing API response or an ambiguous session ALWAYS preserves the marker.
    The controller will retry the same task (never pick unrelated work).
    """
    guard_api.verify_v2_service()
    if not guard_marker.marker_exists():
        raise RuntimeError("No quota marker to clear")
    marker=guard_marker.load_marker()
    if marker.get("session_id") and os.environ.get("AUTONOMY_QUOTA_STATE"):
        # observe_pending proves no execution ever started in the owned root (or that it was never created).
        # Its status is not required: a run whose `opencode run` failed before execution leaves `running`.
        sid=marker["session_id"]
        title=marker.get("title")
        if not isinstance(title,str) or not title:
            raise RuntimeError("Marker lacks its unique title; refusing removal")
        if guard_marker.previous_guard_alive(marker):
            raise RuntimeError("Marker may belong to a live guard; refusing removal")
        if guard_settlement.observe_pending()["state"]!="unstarted":
            raise RuntimeError("Pending root is not proven unstarted; refusing removal")
        existing=guard_sessions.get_session_optional(sid)
        if existing is not None:
            guard_marker.verify_preallocated_session(existing,sid,title)
        if guard_sessions.find_root_session_by_title(title) not in (None,sid):
            raise RuntimeError("Pending root title is not unique; refusing removal")
        if guard_sessions.active_sessions() or not guard_checkout.repo_ready():
            raise RuntimeError("Session active or checkout not safe to retry; refusing removal")
        guard_marker.release_marker()
        guard_api.log("Cleared verified unstarted session marker; same task may retry")
        return 0
    if marker.get("status")!="starting" or guard_marker.previous_guard_alive(marker):
        raise RuntimeError("Marker may belong to a live/committed session; refusing removal")
    session_id=marker.get("session_id")
    title=marker.get("title")
    if not isinstance(title,str) or not title:
        raise RuntimeError("Marker lacks its unique title")
    if guard_sessions.active_sessions() or guard_sessions.find_root_session_by_title(title):
        raise RuntimeError("Session may exist; refusing marker removal")
    if session_id:
        existing=guard_sessions.get_session_optional(session_id)
        if existing is not None:
            guard_marker.verify_preallocated_session(existing,session_id,title)
            if not guard_checkout.repo_ready():
                raise RuntimeError("Checkout not safe to retry")
            guard_marker.release_marker()
            guard_api.log("Cleared exact owned but unstarted session marker; same task may retry")
            return 0
    if not guard_checkout.repo_ready():
        raise RuntimeError("Checkout not safe to retry")
    guard_marker.release_marker()
    guard_api.log("Cleared verified pre-session marker; same task may retry")
    return 0


def interrupt_owned():
    """Interrupt, cancel and clear only the root, descendants and their background jobs proven by this guard's marker.

    Each drain round, in this order: cancel the owned background jobs; delete the owned sessions' pending inbox
    items; interrupt the owned sessions that are active or own a cancelled job. The HTTP job cancel is not quiet:
    it queues a cancellation notice in the owner's inbox and wakes the owner. Deleting the inbox before the
    interrupt removes the notice before it can start a turn; interrupting after it also stops any turn that a
    cancel woke. Reversing the interrupt and the delete leaves the wrapper's client waiting on a reset stream.

    Returns 0 only when a fresh listing shows no owned active session, no owned background job and no owned
    inbox item. Foreign sessions, jobs and inbox items are never interrupted, cancelled or deleted.
    """
    guard_api.verify_v2_service()
    if not guard_marker.marker_exists(): return 0
    marker=guard_marker.load_marker()
    root=guard_marker.resolve_pending_root(marker)
    if root is None:
        if guard_sessions.active_sessions(): raise RuntimeError("Pending root unresolved; cannot safely interrupt")
        return 0
    deadline=time.monotonic()+INTERRUPT_DRAIN_SECONDS
    while True:
        tree=guard_sessions.owned_tree(root)
        owned_ids={sid for sid,_ in tree}
        active={sid for sid in guard_sessions.active_sessions() if sid in owned_ids}
        jobs=guard_sessions.owned_jobs(tree)
        inbox=guard_sessions.owned_inbox(tree)
        if not active and not jobs and not inbox: return 0
        for job in jobs:
            guard_api.opencode_api("POST", f"/api/experimental/job/{urllib.parse.quote(job['id'],safe='')}/cancel", no_content=True)
        # The cancels above queued cancellation notices; list again so the deletes cover them too.
        for sid,item_id in guard_sessions.owned_inbox(tree):
            guard_api.opencode_api("DELETE", f"/api/session/{urllib.parse.quote(sid,safe='')}/inbox/{urllib.parse.quote(item_id,safe='')}", no_content=True)
        for sid in sorted(active|{job["sessionID"] for job in jobs},key=lambda sid:sid!=root):
            guard_api.opencode_api("POST", f"/api/session/{urllib.parse.quote(sid,safe='')}/interrupt")
        if time.monotonic()>=deadline: raise RuntimeError("Owned OpenCode sessions, background jobs or inbox items did not drain after interrupt")
        time.sleep(1)


def retire_timed_out_root():
    """Retire a timed-out recovery root so the controller may start a fresh root for the same task.

    The old root session is interrupted and its background jobs are cancelled; both must be proven
    drained. The root session is never deleted and the checkout is never touched. The pending marker
    is removed only after the drain is verified and the checkout is in a safe state. Any ambiguity
    preserves the marker and fails closed.
    """
    guard_api.verify_v2_service()
    if not guard_marker.marker_exists(): return 0
    marker=guard_marker.load_marker()
    if guard_marker.previous_guard_alive(marker):
        raise RuntimeError("Previous guard process is still running: PID " + str(marker.get("pid")))
    retired=guard_marker.resolve_pending_root(marker)
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation=guard_settlement.observe_pending()
        if observation["state"] not in {"stopped", "settled"}:
            raise RuntimeError("Pending root is not positively stopped; refusing retirement")
    interrupt_owned()
    if guard_sessions.active_sessions(): raise RuntimeError("Project sessions still active after interrupt; marker preserved")
    problem = guard_checkout.repo_problem()
    if problem in (guard_checkout.GIT_UNREADABLE, guard_checkout.NOT_TOP_LEVEL): raise RuntimeError("Checkout not safe to replace the timed-out root")
    if problem:
        # The root is proven stopped, but a detached HEAD or unfinished Git operation needs the same root's agent turn.
        guard_api.log("Timed-out recovery root " + str(retired) + " kept; checkout needs repair first: " + problem)
        return RETIRE_CHECKOUT_REFUSED
    guard_marker.release_marker()
    guard_api.log("Retired timed-out recovery root " + str(retired) + "; fresh root may start for the same task")
    return 0


def release_settled():
    """Remove a settled marker only if the same root still ends with the settled message and nothing runs."""
    guard_api.verify_v2_service()
    marker = guard_marker.load_marker()
    if marker.get("status") != "settled":
        raise RuntimeError("Marker is not settled; refusing release")
    session_id = marker.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise RuntimeError("Settled marker lacks its root session")
    if guard_sessions.active_sessions():
        raise RuntimeError("Project sessions are active; refusing release")
    final = guard_settlement.final_assistant(session_id)
    if final is None or final[0] != marker.get("settled_message"):
        raise RuntimeError("Root session changed since settle; refusing release")
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation = guard_settlement.observe_pending()
        if observation.get("state") != "settled" or observation.get("settled_message", marker.get("settled_message")) != marker.get("settled_message"):
            raise RuntimeError("Durable settlement no longer matches accepted message")
    problem = guard_checkout.repo_problem()
    if problem:
        raise RuntimeError("Checkout not safe to release: " + problem)
    guard_marker.release_marker()
    guard_api.log("Settled cycle released; next cycle permitted")
    return 0
