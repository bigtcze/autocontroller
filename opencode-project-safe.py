#!/usr/bin/env python3

"""Safe wrapper CLI: runs one OpenCode session per project task through the managed launcher and dispatches
the guard operations. The wrapper imports every guard_*.py module at the top and keeps only the CLI and the
guarded run here; a running process never mixes module versions."""

import json
import os
import secrets
import subprocess
import sys
import time

import managed_runtime
import guard_admission
import guard_api
import guard_checkout
import guard_marker
import guard_pending
import guard_recovery
import guard_reviews
import guard_sessions
import guard_settlement


def extract_option(args, *names):
    for index, value in enumerate(args):
        for name in names:
            if value == name:
                if index + 1 >= len(args):
                    raise RuntimeError(
                        f"Missing value for {name}"
                    )

                return args[index + 1]

            if (
                name.startswith("--")
                and value.startswith(name + "=")
            ):
                return value.split("=", 1)[1]

    return None


def strip_option(args, name):
    result = []
    index = 0

    while index < len(args):
        value = args[index]

        if value == name:
            if index + 1 >= len(args):
                raise RuntimeError(
                    f"Missing value for {name}"
                )

            index += 2
            continue

        if value.startswith(name + "="):
            index += 1
            continue

        result.append(value)
        index += 1

    return result


def main():
    if sys.argv[1:2] == ["--oracle-reviews"] and len(sys.argv) == 5:
        try:
            print(json.dumps(guard_reviews.oracle_reviews(sys.argv[2], sys.argv[3], sys.argv[4]), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            print("ORACLE REVIEWS UNAVAILABLE:", exc, file=sys.stderr)
            sys.exit(2)

    if sys.argv[1:] == ["--check"]:
        try:
            sys.exit(guard_pending.guard_check())
        except Exception as exc:
            print("GUARD CHECK FAILED:", exc)
            sys.exit(2)


    if sys.argv[1:] == ["--checkpoint"]:
        try:
            sys.exit(
                guard_pending.checkpoint_pending_marker()
            )
        except Exception as exc:
            print(
                "CHECKPOINT FAILED:",
                exc,
            )
            sys.exit(2)


    if sys.argv[1:] == ["--interrupt-owned"]:
        try: sys.exit(guard_pending.interrupt_owned())
        except Exception as exc:
            guard_api.log("INTERRUPT NOT VERIFIED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--checkout-problem"]:
        # Read-only, no OpenCode call. Unreadable Git state or a project that is not a checkout top level is not the
        # agent's to repair: it exits non-zero so the controller fails closed.
        problem = guard_checkout.repo_problem()
        if problem in (guard_checkout.GIT_UNREADABLE, guard_checkout.NOT_TOP_LEVEL):
            print("CHECKOUT PROBLEM UNVERIFIED:", problem, file=sys.stderr)
            sys.exit(2)
        print(json.dumps({"problem": problem}, sort_keys=True))
        sys.exit(0)

    if sys.argv[1:] == ["--stall-snapshot"]:
        try:
            print(json.dumps(guard_settlement.stall_snapshot(), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            guard_api.log("STALL SNAPSHOT FAILED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--retire-timed-out-root"]:
        try: sys.exit(guard_pending.retire_timed_out_root())
        except Exception as exc:
            guard_api.log("TIMED-OUT ROOT NOT VERIFIED; marker PRESERVED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--release-settled"]:
        try:
            sys.exit(guard_pending.release_settled())
        except Exception as exc:
            print("SETTLED MARKER PRESERVED:", exc, file=sys.stderr)
            sys.exit(2)

    if sys.argv[1:] == ["--observe-pending"]:
        try:
            print(json.dumps(guard_settlement.observe_pending(), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            guard_api.log("Pending observation unresolved; marker preserved: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--clear-unstarted"]:
        try:
            sys.exit(guard_pending.clear_unstarted())
        except Exception as exc:
            print("UNSTARTED QUOTA MARKER PRESERVED:",exc)
            sys.exit(2)


    # Preserve normal OpenCode behaviour for everything except guarded `run`.
    if len(sys.argv) < 2 or sys.argv[1] != "run":
        os.execv(guard_api.REAL, [guard_api.REAL] + sys.argv[1:])


    try:
        guard_api.verify_v2_service()

        # A previous cycle always wins over fresh roadmap work.
        reuse_session = None
        if guard_marker.marker_exists():
            recovery_result = guard_recovery.recover_pending_cycle()
            if recovery_result is True:
                sys.exit(0)
            reuse_session = (guard_marker.load_marker().get("session_id")
                             if guard_marker.marker_exists() and recovery_result != "absent" else None)

        repair_problem = guard_checkout.start_repair_problem()
        if not guard_checkout.repo_ready() and repair_problem is None:
            raise RuntimeError(
                "Repository is not ready"
            )
        guard_admission.verify_native_agents()

        existing = guard_sessions.active_sessions()

        if existing:
            raise RuntimeError(
                "Active project sessions: "
                + ", ".join(existing)
            )

        run_args = list(
            sys.argv[2:]
        )

        forbidden = (
            "--continue",
            "-c",
            "--session",
            "-s",
            "--fork",
        )

        for value in run_args:
            if (
                value in forbidden
                or value.startswith("--session=")
            ):
                raise RuntimeError(
                    "Guard owns session lifecycle; "
                    "do not pass --continue, "
                    "--session or --fork"
                )

        requested_title = (
            extract_option(
                run_args,
                "--title",
            )
            or "project autonomous cycle"
        )

        # The guard owns the real title so it can recover the exact session
        # even if it dies before session_id is checkpointed.
        run_args = strip_option(
            run_args,
            "--title",
        )

        if repair_problem is not None and run_args:
            # The controller allowed this run to repair a checkout that is not ready (detached HEAD or an unfinished Git
            # operation). The live problem is named first; the wrapper never changes Git state itself.
            run_args[-1] = guard_checkout.REPAIR_FIRST.format(problem=repair_problem) + run_args[-1]

        retry_marker = guard_marker.load_marker() if guard_marker.marker_exists() and os.environ.get("AUTONOMY_QUOTA_STATE") else {}
        retry_preallocation = (retry_marker.get("status") == "starting"
                               and retry_marker.get("session_allocated") is False)
        unique_title = (
            guard_marker.load_marker().get("title") if reuse_session else
            retry_marker.get("title") if retry_preallocation else
            requested_title + " [guard:" + str(int(time.time())) + "-" + str(os.getpid()) + "]"
        )

        agent = extract_option(
            run_args,
            "--agent",
        )

        model = extract_option(
            run_args,
            "--model",
            "-m",
        )

        quota_managed = bool(os.environ.get("AUTONOMY_QUOTA_STATE"))
        session_id = reuse_session or (guard_marker.load_marker().get("session_id") if guard_marker.marker_exists() and quota_managed else None) or ("ses_" + secrets.token_hex(16) if quota_managed else None)
        marker = guard_marker.load_marker() if reuse_session or retry_preallocation else {
            "started": time.time(),
            "pid": os.getpid(),
            "boot_id": guard_marker.current_boot_id(),
            "opencode": "v2",
            "status": "starting",
            "title": unique_title,
            "requested_title": requested_title,
            "session_id": session_id,
            "session_allocated": False,
        }
        if quota_managed and retry_preallocation:
            marker.update(retry_marker)
            marker.update(status="starting", pid=os.getpid(), boot_id=guard_marker.current_boot_id())
            session_id = marker.get("session_id")

        if agent and not marker.get("agent"):
            marker["agent"] = agent

        if model and not marker.get("model"):
            marker["model"] = model

        command = [
            guard_api.REAL,
            "run",
            *(["--session", session_id] if session_id else []),
            "--title",
            unique_title,
        ] + run_args

        guard_api.log(
            "Starting guarded V2 cycle: "
            + unique_title
        )

        if not reuse_session and not retry_preallocation:
            guard_marker.save_marker(marker, exclusive=True)
        elif retry_preallocation:
            guard_marker.save_marker(marker)
        if quota_managed and marker.get("session_allocated") is False:
            created = guard_api.opencode_api("POST", "/api/session", payload={
                "id": session_id, "title": unique_title, "location": {"directory": str(guard_api.ROOT)},
                **({"agent": agent} if agent else {}),
                "metadata": {"autocontroller": {"project": guard_api.PROJECT_NAME, "root": True}},
            })
            guard_marker.verify_preallocated_session(created, session_id, unique_title)
            marker["session_allocated"] = True
            guard_marker.save_marker(marker)
        elif quota_managed and marker.get("session_allocated"):
            created = guard_sessions.get_session_optional(session_id)
            guard_marker.verify_preallocated_session(created, session_id, unique_title)
        with guard_admission.paid_admission() as allowed:
            if not allowed:
                raise RuntimeError("Shared AI quota state blocks paid project admission")
            if reuse_session or retry_preallocation:
                # Admission of a root's first real turn: an unstarted allocation re-run (reuse) or an absent
                # preallocation retried (retry_preallocation). `started` is refreshed to this attempt's start, which
                # the pending deadline reads; the turn is not a recovery, so resume_attempts and last_resume stay.
                marker.update(pid=os.getpid(), boot_id=guard_marker.current_boot_id(), started=time.time())
                guard_marker.save_marker(marker)
            process = subprocess.Popen(command, cwd=guard_api.ROOT)

        session_id = None
        lookup_error = None

        # Checkpoint the actual OpenCode-created root session as soon as it
        # appears. Until then the unique title in the durable marker is enough
        # to recover it after a controller crash.
        while (
            process.poll() is None
            and session_id is None
        ):
            try:
                session_id = (guard_marker.load_marker().get("session_id") if reuse_session else
                              guard_sessions.find_root_session_by_title(unique_title))

                if session_id:
                    guard_marker.enrich_marker(marker, session_id)
                    marker["status"] = "running"
                    marker["session_checkpointed_at"] = time.time()
                    guard_marker.save_marker(marker)
                    # No log line here (issue #334): the child writes its output to this same log while it runs, and a
                    # line written now can land inside the child's unterminated decision line. The checkpoint is recorded
                    # in the marker above, and the post-exit path below logs it once the child has finished writing.

            except Exception as exc:
                lookup_error = str(exc)

            if session_id is None:
                time.sleep(1)

        rc = process.wait()

        if session_id is None:
            try:
                session_id = (guard_marker.load_marker().get("session_id") if reuse_session else
                              guard_sessions.find_root_session_by_title(unique_title))

                if session_id:
                    guard_marker.enrich_marker(
                        marker,
                        session_id,
                    )
                    marker["status"] = (
                        "running"
                    )
                    guard_marker.save_marker(marker)

                    guard_api.log(
                        "Checkpointed root session "
                        "after CLI return: "
                        + session_id
                    )

            except Exception as exc:
                lookup_error = str(exc)

        if rc:
            raise RuntimeError(
                f"OpenCode exited with {rc}"
            )

        if not session_id:
            detail = (
                f": {lookup_error}"
                if lookup_error
                else ""
            )

            raise RuntimeError(
                "OpenCode cycle finished but its "
                "root session could not be "
                "checkpointed"
                + detail
            )

        # The child may have exited with an unterminated last line (issue #334): end that line before this status line,
        # so the controller's decision line is never glued to it. A bare newline, so the status line stays whole.
        print(flush=True)
        guard_api.log(
            "CLI returned; waiting for all "
            "project V2 sessions to settle"
        )
        saw_descendant = guard_settlement.wait_for_sessions_to_settle(session_id)
        # A successful CLI exit or root outcome does not erase a failed owned child.
        # Leave the marker available to the controller before any reconciliation turn.
        if guard_settlement.quota_evidence(session_id, marker):
            raise RuntimeError("Structured AI execution failure in owned session tree; pending cycle preserved")

        message_id = guard_settlement.normal_completion(session_id, saw_descendant)
        if message_id:
            if quota_managed:
                # Use the same proof at acceptance and release. An uncertain
                # native observation is not a reason to run another paid turn.
                observation = guard_settlement.observe_pending()
                if observation["state"] != "settled" or observation.get("settled_message") != message_id:
                    raise RuntimeError("Normal completion not yet verified by pending observation: " + observation["state"])
            else:
                marker["status"] = "settled"
                marker["settled_message"] = message_id
                marker["settled_at"] = time.time()
                guard_marker.save_marker(marker)
            guard_api.log(
                "Normal completion verified; skipping reconciliation turn; "
                "controller verifies phase evidence before release"
            )
            return

        guard_api.log(
            "Final reconciliation in existing root session"
        )
        guard_recovery.finish_recovery(session_id, marker)

    except guard_admission.RoleUnassigned as exc:
        # #127 slice 2 F3: a pause, not a failure. Refused before any marker, session or model request; the caller
        # defers without counting anything and rechecks on its normal poll.
        guard_api.log(
            "PAUSED: "
            + str(exc)
        )
        sys.exit(managed_runtime.PAUSE_EXIT)
    except Exception as exc:
        guard_api.log(
            "BLOCKED: "
            + str(exc)
        )
        guard_api.log(
            "Pending cycle is preserved for recovery"
        )
        sys.exit(78)

if __name__ == "__main__":
    main()
