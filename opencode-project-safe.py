#!/usr/bin/env python3

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager, nullcontext
from pathlib import Path, PurePosixPath

import managed_runtime
import storage
from ai_quota import QUOTA_ERROR_TYPES, paid_admission, project_attribution, ref_identity, variant_of

ROOT = Path(os.environ["AUTONOMY_PROJECT_ROOT"]).expanduser().resolve()
PROJECT_NAME = os.environ["AUTONOMY_PROJECT_NAME"]
# The managed launcher, which runs the pinned OpenCode from runtime.lock.json, never a personal binary.
REAL = os.environ.get("AUTONOMY_OPENCODE", str(Path(__file__).resolve().parent / "managed_runtime.py"))
# controller.db for the pending marker (the project's unreleased execution row). Opened per operation, never cached.
# Separate from AUTONOMY_QUOTA_STATE, which only opts into quota-managed mode.
DB_PATH = os.environ.get("AUTONOMY_CONTROLLER_DB")

QUIET_SECONDS = 60
# How long --interrupt-owned waits for the owned sessions to drain before failing closed.
INTERRUPT_DRAIN_SECONDS = 30


def log(message):
    print("[autonomy-guard]", message, flush=True)


def opencode_api(method, path, *, envelope=False, payload=None, no_content=False):
    """
    Use OpenCode V2's own CLI for service discovery/authentication.
    Returns the unwrapped `data` payload when present, or the whole
    envelope (needed for `cursor` pagination) when envelope=True.
    no_content=True is for `204 No Content` responses: success is a zero exit with an empty body.
    """
    command = [REAL, "api", method, path]
    if payload is not None:
        command += ["--data", json.dumps(payload, separators=(",", ":"))]
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(
            f"OpenCode API failed: {method} {path}: {detail}"
        )

    if no_content:
        if result.stdout.strip():
            raise RuntimeError(f"Unexpected body from OpenCode API: {method} {path}")
        return None

    if method == "GET" and path.startswith("/api/experimental/session/") and path.endswith("/log?follow=false"):
        return _parse_sse(result.stdout)
    try:
        response_payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid JSON from OpenCode API: {method} {path}"
        ) from exc

    if envelope:
        return response_payload

    if isinstance(response_payload, dict) and "data" in response_payload:
        return response_payload["data"]

    return response_payload


def _parse_sse(text):
    events = []
    current = {}
    for line in text.splitlines():
        if not line:
            if current.get("data"):
                try:
                    events.append(json.loads(current["data"]))
                except json.JSONDecodeError as exc:
                    raise RuntimeError("Invalid JSON in OpenCode session log") from exc
            current = {}
        elif line.startswith("data:"):
            current["data"] = line[5:].lstrip()
    if current.get("data"):
        try:
            events.append(json.loads(current["data"]))
        except json.JSONDecodeError as exc:
            raise RuntimeError("Invalid JSON in OpenCode session log") from exc
    return events


def verify_v2_service():
    info = opencode_api("GET", "/api/info")

    if not isinstance(info, dict):
        raise RuntimeError("Invalid /api/info response")

    version = str(info.get("version", ""))

    if not version.startswith("2."):
        raise RuntimeError(
            f"Expected OpenCode V2 service, got version {version!r}"
        )
    pinned = _pinned_opencode_version()
    if version != pinned:
        raise RuntimeError(f"Expected the pinned OpenCode {pinned!r}, got {version!r}")


def _pinned_opencode_version():
    """The OpenCode version in runtime.lock.json next to this wrapper (the managed runtime's pin)."""
    lock = json.loads((Path(__file__).resolve().parent / "runtime.lock.json").read_text(encoding="utf-8"))
    return lock["components"]["opencode"]["version"]


def project_paths():
    # Never adopt foreign worktrees or ephemeral clone directories.
    return [str(ROOT)]


def inside_project(directory, roots):
    directory = str(Path(directory).resolve())

    return any(
        directory == root or directory.startswith(root + os.sep)
        for root in roots
    )


def active_sessions():
    """
    V2 /api/session/active is already an ACTIVE-only snapshot.
    Therefore every returned session is considered busy regardless
    of its exact state name. Unknown states cannot accidentally be
    interpreted as idle.
    """
    roots = project_paths()
    active = opencode_api("GET", "/api/session/active")

    if not isinstance(active, dict):
        raise RuntimeError("Invalid /api/session/active response")

    found = set()

    for sid in active:
        if not isinstance(sid, str) or not sid:
            raise RuntimeError("Invalid active session ID")

        quoted = urllib.parse.quote(sid, safe="")
        session = opencode_api("GET", f"/api/session/{quoted}")

        if not isinstance(session, dict):
            raise RuntimeError(f"Invalid session response for {sid}")

        location = session.get("location")

        if isinstance(location, dict):
            directory = location.get("directory")
        else:
            # Defensive compatibility path.
            directory = session.get("directory")

        if not directory:
            raise RuntimeError(
                f"Cannot determine directory for active session {sid}"
            )

        if inside_project(directory, roots):
            found.add(sid)

    return sorted(found)


# Unfinished Git operations, by the state file or folder Git keeps while one is in progress.
GIT_OPERATIONS = {
    "MERGE_HEAD": "merge",
    "CHERRY_PICK_HEAD": "cherry-pick",
    "REVERT_HEAD": "revert",
    "rebase-merge": "rebase",
    "rebase-apply": "rebase",
    "sequencer": "cherry-pick or revert sequence",
}
GIT_UNREADABLE = "the Git state of the checkout could not be read"
NOT_TOP_LEVEL = "the project directory is not the top level of its Git checkout"
# --retire-timed-out-root exit code: the root is stopped and kept, but the checkout is detached or mid-operation.
# autonomy-controller.py keeps the same value (RETIRE_CHECKOUT_REFUSED); it imports nothing from this file.
RETIRE_CHECKOUT_REFUSED = 3
# Prepended to a controller-allowed run's prompt (AUTONOMY_REPAIR_CHECKOUT=1) that starts on a repairable checkout.
REPAIR_FIRST = ("Before the task: the checkout has a problem: {problem}. Repair it first without losing any commit "
                "or work, then continue the task.\n\n")


def repo_problem():
    """Why the checkout is not a safe autonomous working state (one line for the agent), or None when it is."""
    try:
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(ROOT), *args],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()

        if git("rev-parse", "--show-toplevel") != str(ROOT.resolve()):
            return NOT_TOP_LEVEL

        # Before the branch check: a rebase also detaches HEAD, and the operation is the cause to resolve.
        for name, operation in GIT_OPERATIONS.items():
            path = Path(git("rev-parse", "--git-path", name))

            if not path.is_absolute():
                path = ROOT / path

            if path.exists():
                return f"an unfinished Git {operation} is in progress ({name} exists); finish or abort it without losing work"

        # Detached HEAD is not a safe autonomous working state.
        if not git("branch", "--show-current"):
            return "HEAD is detached; switch to the task branch without losing commits"

        return None

    except (OSError, subprocess.CalledProcessError):
        return GIT_UNREADABLE


def repo_ready():
    return repo_problem() is None


def repairable_problem():
    """repo_problem() for the agent. An unreadable checkout is an infrastructure failure, not the agent's to resolve."""
    problem = repo_problem()
    return None if problem == GIT_UNREADABLE else problem


def start_repair_problem():
    """The live problem a controller-allowed new run may repair first, or None. Only a detached HEAD or an unfinished
    Git operation qualifies; unreadable Git state and a project that is not a checkout top level stay refused."""
    if os.environ.get("AUTONOMY_REPAIR_CHECKOUT") != "1":
        return None
    problem = repo_problem()
    return None if problem in (None, GIT_UNREADABLE, NOT_TOP_LEVEL) else problem


def repo_startable():
    """Admission rule for a pending root's start: a ready checkout, or one the controller allowed to be repaired first."""
    return repo_ready() or start_repair_problem() is not None


def session_directory(session):
    location = session.get("location")

    if isinstance(location, dict) and location.get("directory"):
        return location["directory"]

    return session.get("directory")


def get_session(session_id):
    quoted = urllib.parse.quote(session_id, safe="")
    session = opencode_api("GET", f"/api/session/{quoted}")

    if not isinstance(session, dict):
        raise RuntimeError(
            f"Invalid session response for {session_id}"
        )

    return session


def get_session_optional(session_id):
    """Return None only for OpenCode's tagged not-found error for this exact ID."""
    quoted = urllib.parse.quote(session_id, safe="")
    path = f"/api/session/{quoted}"
    result = subprocess.run(
        [REAL, "api", "GET", path], text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=30,
    )
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from OpenCode API: GET {path}") from exc
    if result.returncode:
        if (isinstance(response, dict) and response.get("_tag") == "SessionNotFoundError"
                and response.get("sessionID") == session_id):
            return None
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"OpenCode API failed: GET {path}: {detail}")
    session = response.get("data") if isinstance(response, dict) and "data" in response else response
    if not isinstance(session, dict):
        raise RuntimeError(f"Invalid session response for {session_id}")
    return session


def list_sessions():
    sessions = opencode_api("GET", "/api/session")

    if not isinstance(sessions, list):
        raise RuntimeError("Invalid /api/session response")

    return sessions


def root_session_id(session_id):
    seen = set()
    current = session_id

    while True:
        if current in seen:
            raise RuntimeError(
                f"Session parent cycle detected at {current}"
            )

        seen.add(current)
        session = get_session(current)
        parent = session.get("parentID")

        if not parent:
            return current

        if not isinstance(parent, str):
            raise RuntimeError(
                f"Invalid parentID for session {current}"
            )

        current = parent


def active_root_sessions(session_ids):
    return sorted(
        {
            root_session_id(session_id)
            for session_id in session_ids
        }
    )


def current_boot_id():
    try:
        return Path(
            "/proc/sys/kernel/random/boot_id"
        ).read_text().strip()
    except OSError:
        return None


@contextmanager
def marker_store():
    """controller.db for one marker operation: opened and closed per call, never shared across calls."""
    if not DB_PATH:
        raise RuntimeError("Controller database path is not configured; pending cycle state is unavailable")
    store = storage.Store(DB_PATH)
    try:
        yield store
    finally:
        store.close()


def marker_exists():
    with marker_store() as store:
        return store.load_marker(PROJECT_NAME) is not None


def load_marker():
    with marker_store() as store:
        marker = store.load_marker(PROJECT_NAME)
    if marker is None:
        raise RuntimeError(
            "Cannot read pending cycle marker"
        )
    return marker


def release_marker():
    """Unlink: release the project's pending execution (one transaction)."""
    with marker_store() as store:
        with store.write() as tx:
            tx.release_marker(PROJECT_NAME)


def save_marker(marker, exclusive=False):
    """Exclusive create (one unreleased execution per project) or whole-marker replace, each one transaction.

    Lost exclusivity raises FileExistsError, the same error the O_EXCL create raised before.
    """
    with marker_store() as store:
        if exclusive:
            if not marker.get("title"):
                raise RuntimeError("a new pending marker needs a unique title")
            try:
                with store.write() as tx:
                    tx.create_marker(PROJECT_NAME, marker)
            except storage.MarkerExists as exc:
                raise FileExistsError(str(exc)) from exc
            return
        with store.write() as tx:
            exists, title = tx.marker_title(PROJECT_NAME)
            if not exists:
                raise RuntimeError("Cannot read pending cycle marker")
            try:
                tx.replace_marker(PROJECT_NAME, marker, expected_title=title)
            except storage.StorageError as exc:
                raise RuntimeError("Cannot read pending cycle marker") from exc


def previous_guard_alive(marker):
    pid = marker.get("pid")

    if not isinstance(pid, int) or pid <= 0:
        return False

    marker_boot = marker.get("boot_id")
    this_boot = current_boot_id()

    if (
        marker_boot
        and this_boot
        and marker_boot != this_boot
    ):
        return False

    cmdline = Path(
        f"/proc/{pid}/cmdline"
    )

    if not cmdline.exists():
        return False

    try:
        text = (
            cmdline.read_bytes()
            .replace(b"\0", b" ")
            .decode(errors="replace")
        )
    except OSError:
        return False

    return "opencode-project-safe" in text


def model_arg_from_session(session):
    model = session.get("model")

    if not isinstance(model, dict):
        return None

    provider = model.get("providerID")
    model_id = (
        model.get("id")
        or model.get("modelID")
    )
    variant = model.get("variant")

    if not provider or not model_id:
        return None

    value = f"{provider}/{model_id}"
    if variant:
        value += f"#{variant}"
    return value


def enrich_marker(marker, session_id):
    session = get_session(session_id)

    marker["session_id"] = session_id

    if session.get("title"):
        marker["title"] = session["title"]

    if (
        session.get("agent")
        and not marker.get("agent")
    ):
        marker["agent"] = session["agent"]

    if not marker.get("model"):
        model = model_arg_from_session(
            session
        )

        if model:
            marker["model"] = model

    return marker


def find_root_session_by_title(title):
    matches = []
    sessions = _paged_sessions(f"parentID=null&directory={urllib.parse.quote(str(ROOT), safe='')}&limit=100")

    for item in sessions:
        if not isinstance(item, dict):
            continue

        if item.get("title") != title:
            continue
        if item.get("parentID"):
            continue

        session_id = item.get("id")

        if (
            not isinstance(session_id, str)
            or not session_id
        ):
            continue

        session = get_session(session_id)
        directory = session_directory(
            session
        )

        if directory and inside_project(
            directory,
            [str(ROOT.resolve())],
        ):
            matches.append(session_id)

    matches = sorted(set(matches))

    if len(matches) > 1:
        raise RuntimeError(
            "Pending cycle title is ambiguous: "
            + ", ".join(matches)
        )

    return matches[0] if matches else None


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


def wait_for_sessions_to_settle(root_id=None):
    quiet_since = None
    saw_descendant = False

    while True:
        active = active_sessions()

        if active:
            if root_id:
                roots = active_root_sessions(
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

            log(
                "Still active: "
                + ", ".join(active)
            )

        elif quiet_since is None:
            quiet_since = time.monotonic()

            log(
                "No active project sessions; "
                "starting settle period"
            )

        elif (
            time.monotonic() - quiet_since
            >= QUIET_SECONDS
        ):
            return saw_descendant

        time.sleep(5)


def run_capture(command):
    with _paid_admission() as allowed:
        if not allowed:
            raise RuntimeError("Shared AI quota state blocks paid recovery admission")
        process = subprocess.Popen(command, cwd=ROOT, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, bufsize=1)
    return _capture_process(process)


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

    return (
        process.wait(),
        "".join(output),
    )


def recovery_prompt(nonce, rejection=""):
    rejected = (
        "\n- This phase is NOT accepted yet. Unsatisfied at the last check: " + rejection
        + "\n  Check the current state and resolve exactly this. Reporting the phase as complete again does not resolve it. "
          "Keep valid work, test and review evidence; do not repeat it."
    ) if rejection else ""
    return f"""You are Orchestrator, the native `orchestrator` agent. Resume and reconcile the interrupted autonomous task IN THIS EXISTING SESSION.

Repository: {ROOT} (existing checkout only; no clone or git worktree).
Controller phase: {os.environ.get("AUTONOMY_PHASE", "code")}.{rejected}
- Read AGENTS.md and relevant .agents contracts; ignore legacy autonomous orchestration policies.
- Do not deliberately saturate shared host CPU, memory or disk I/O for diagnostics or tests. Normal builds and tests are unaffected; simulate faults and delays deterministically instead of creating artificial resource pressure.
- Create ad-hoc temporary files, directories and scripts with `mktemp`; never reuse globally named temporary helpers across projects.
- These two shared-host rules apply to all roles; include them explicitly in every subagent assignment, including retries and reviews.
- Before changing anything, inspect git status, branch, local changes, this session's GitHub Issue/PR and CI. Preserve uncommitted changes. Resume the SAME task; never choose new work or adopt unrelated Issues.
- Recover only the interrupted phase:
  - For phase 'code' or 'repair': finish and push the PR through the existing fixer/independent oracle workflow; DO NOT merge. The controller verifies CI and merges. Determine what remains from the real session, PR/checkout, test and review evidence before repeating anything. Preserve valid evidence for its actual scope; reject stale or unknown evidence and never reconstruct it as success. Do not redo verified completed slices, tests or reviews without a material reason. If a completed oracle approve exists for the exact current pushed tree and nothing invalidated it, do not start another oracle review merely because the session restarted; a changed tree needs the normal review flow (fresh oracle session, NEW review, correction diff). If this session was a PROLONGED CI WAIT ASSESSMENT, finish it and end with its AUTOCONTROLLER_CI_WAIT verdict line before the nonce.
  - For phase 'selection': this was READ-ONLY backlog triage, NOT an assigned coding Issue. Never modify code, git state, Issues, Project fields or PRs. Never start coding during selection. If AUTOCONTROLLER_SELECT_ISSUE or AUTOCONTROLLER_NO_ACTION was already emitted in this session, keep that decision and any AUTOCONTROLLER_ISSUE_BLOCKED lines unchanged; otherwise finish triage from the existing Project candidates and emit exactly one decision marker (plus any AUTOCONTROLLER_ISSUE_BLOCKED lines) before the recovery completion nonce. Repeat every AUTOCONTROLLER_ISSUE_BLOCKED line and the decision marker together in your final message, because only the final message is read for blockers.
- Never claim merge/completion without checking live GitHub state. If an approach failed, investigate an alternative authorized approach. When progress is genuinely blocked by a legitimate external dependency (not a failure you can resolve; for example a time-based waiting period or an external outage), push all work, leave the checkout clean with nothing unpushed, record concise evidence on the PR or Issue, and emit exactly this one line immediately before the completion nonce: `AUTOCONTROLLER_TASK_DEFERRED: until=<UTC ISO-8601 with timezone, e.g. 2026-01-31T12:00:00Z, or unknown> reason=<one line>`. This deferral line applies to phase `code` only; a repair phase has no deferral. Never use that line for actionable work, failing tests or review findings. Never stop, suspend or abandon the task otherwise, and never request human approval; no blind retries, no branch-protection bypass, no controller changes.

{os.environ.get("AUTOCONTROLLER_LEARNING_INSTRUCTIONS", "")}

Only once reconciliation is complete, emit this as the final line:
{nonce}
"""


def _quota_evidence_unchanged(observed, current_rows):
    """True when fresh native rows preserve exact model and route-variant classification.

    ``observed`` maps each identity to its expected native (provider, model, variant) triple or
    ``None`` for an unresolved model-less row. Native model/variant changes fail closed.
    """
    current = {f"{row['session_id']}/{row['turn_id']}": row for row in current_rows}
    if set(current) != set(observed):
        return False
    for identity, row in current.items():
        # A malformed variant (flagged by the row or invalid in its own value) is never considered unchanged.
        if row.get("malformed_variant"):
            return False
        native = ref_identity({"providerID": row.get("provider_id"), "id": row.get("model_id"),
                               **({"variant": row["variant"]} if "variant" in row else {})})
        if native is None and row.get("variant") is not None:
            return False
        old_model = observed[identity]
        if native is not None and old_model is None:
            return False
        if native is not None and old_model is not None and native != tuple(old_model):
            return False
    return True


def verify_native_agents():
    """Fail closed before any guarded `run`: the live native agents at this project must match the database rows.

    One verifier pass (native_agents.verify_agents, which already polls cold answers within its own deadline);
    there is no second retry layer here. A mismatch stops the run before any model call.

    #127 slice 2 B1: a role with no model is refused here, before any marker, session or model request. OpenCode
    would otherwise fall back to its built-in model, which the operator never chose. Every native role counts,
    because the orchestrator delegates to the others. An unreadable database or managed config also refuses.
    """
    import native_agents
    import managed_runtime
    if not DB_PATH:
        raise RuntimeError("AUTONOMY_CONTROLLER_DB is not set; native agents cannot be verified")
    try:
        role_models = storage.read_role_models_checked(Path(DB_PATH))
        if role_models is None:
            raise RuntimeError("controller database has no role table yet (schema 1 or missing)")
        _raw, managed = managed_runtime.read_managed_config(Path(__file__).resolve().parent)
    except (storage.StorageError, managed_runtime.ManagedRuntimeError, OSError, ValueError) as exc:
        log("NATIVE AGENTS NOT CHECKED; guarded run refused: " + str(exc))
        raise RuntimeError("Native agents cannot be checked: " + str(exc)) from exc
    unassigned = native_agents.unassigned_roles(role_models, managed)
    if unassigned:
        log("NATIVE ROLES WITHOUT A MODEL; guarded run refused before any model request: " + ", ".join(unassigned)
            + " (assign with `autocontroller roles set ROLE MODEL`, or set a default model)")
        raise RoleUnassigned(unassigned)
    expected = native_agents.derived_agents(role_models)
    query = "?" + urllib.parse.urlencode({"location[directory]": str(ROOT)})

    def read(path):
        # A cold location answers HTTP 404 (AgentNotFoundError on stdout, `HTTP 404 Not Found` on stderr, which
        # opencode_api carries). That is a None answer for the verifier to poll within its deadline; any other failure raises.
        try:
            response = opencode_api("GET", path, envelope=True)
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        return response.get("data") if isinstance(response, dict) else None

    problems = native_agents.verify_agents(read, query, expected)
    if problems:
        log("NATIVE AGENTS NOT VERIFIED; guarded run refused: " + "; ".join(problems))
        raise RuntimeError("Native agents do not match the controller database")


def resume_turn(session_id, marker, quota_context=None, rejection=""):
    if get_session_optional(
        session_id
    ) is None:
        raise RuntimeError(
            "Recorded pending session no longer exists: "
            + session_id
        )
    verify_native_agents()

    nonce = (
        "PROJECT_RECOVERY_COMPLETE_"
        + secrets.token_hex(12)
    )

    previous_attempts = int(marker.get("resume_attempts", 0))

    command = [
        REAL,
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

    log(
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
        if not _quota_evidence_unchanged(evidence, quota_evidence(session_id, marker)) or active_sessions():
            raise RuntimeError("Native quota evidence changed before admission; no recovery spawned")
    admission = _paid_admission(marker if quota_context else None, evidence, attempt_id)
    with admission as allowed:
        if not allowed:
            raise RuntimeError("Shared AI quota state blocks paid recovery admission")
        marker["pid"] = os.getpid()
        marker["boot_id"] = current_boot_id()
        marker["status"] = "resuming"
        marker["resume_attempts"] = previous_attempts + 1
        marker["last_resume"] = time.time()
        save_marker(marker)
        process = subprocess.Popen(command, cwd=ROOT, text=True, stdout=subprocess.PIPE,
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

    if quota_evidence(session_id, marker):
        raise RuntimeError("Structured AI execution failure in owned session tree; pending cycle preserved")
    log(
        "Recovery turn returned; waiting "
        "for project sessions to settle"
    )

    return wait_for_sessions_to_settle(
        session_id
    )


def finish_recovery(session_id, marker, quota_context=None):
    first_turn = True
    observed_ids = set(quota_context.get("evidence", {})) if quota_context else set()
    while True:
        # A controller-supplied open quota gate authorizes same-root continuation
        # past the already-reported failures; new terminal failures still stop it.
        current = quota_evidence(session_id, marker)
        if any(f"{row['session_id']}/{row['turn_id']}" not in observed_ids for row in current):
            raise RuntimeError("New structured AI execution failure in owned session tree; pending cycle preserved")
        # The controller's rejection was read before this run, so only the first turn may repeat it. Otherwise the
        # wrapper reports its own live check. Selection is read-only: it is never asked to repair the checkout.
        rejection = ""
        if os.environ.get("AUTONOMY_PHASE", "code") != "selection":
            rejection = (os.environ.get("AUTOCONTROLLER_PHASE_REJECTION") if first_turn else None) or repairable_problem() or ""
        saw_descendant = resume_turn(
            session_id,
            marker,
            quota_context if first_turn else None,
            rejection,
        )
        first_turn = False
        current = quota_evidence(session_id, marker)
        if any(f"{row['session_id']}/{row['turn_id']}" not in observed_ids for row in current):
            raise RuntimeError("New structured AI execution failure in owned session tree; pending cycle preserved")

        if not saw_descendant:
            break

        log(
            "Background subagent work settled; "
            "running another reconciliation turn"
        )

    problem = repo_problem()
    if problem:
        raise RuntimeError(
            "Repository is not ready after recovery: " + problem
        )

    if os.environ.get("AUTONOMY_PHASE") == "selection" and os.environ.get("AUTONOMY_QUOTA_STATE"):
        # The controller reads blocker lines from the settled final message, so keep the marker it reads from.
        if observe_pending()["state"] == "settled":
            log(
                "Selection recovery settled; the controller reads its final message and releases the marker"
            )
            return

    release_marker()

    log(
        "Recovered cycle completed; "
        "next cycle permitted"
    )


def resolve_pending_root(marker):
    recorded = marker.get(
        "session_id"
    )

    if recorded:
        if get_session_optional(
            recorded
        ) is None:
            raise RuntimeError(
                "Recorded pending root session "
                "no longer exists: "
                + str(recorded)
            )

        return recorded

    title = marker.get("title")

    if title:
        session_id = (
            find_root_session_by_title(
                title
            )
        )

        if session_id:
            enrich_marker(
                marker,
                session_id,
            )
            save_marker(marker)

            log(
                "Resolved pending root session "
                "by title: "
                + session_id
            )

            return session_id

    active = active_sessions()

    # Compatibility path for the old marker format that did not yet
    # contain a session ID or unique title.
    if active and not title:
        roots = active_root_sessions(
            active
        )

        if len(roots) != 1:
            raise RuntimeError(
                "Legacy pending marker is ambiguous; "
                "active roots: "
                + ", ".join(roots)
            )

        session_id = roots[0]

        enrich_marker(
            marker,
            session_id,
        )

        marker["checkpointed_legacy"] = (
            time.time()
        )

        save_marker(marker)

        log(
            "Adopted legacy pending root session: "
            + session_id
        )

        return session_id

    return None


def _verify_preallocated_session(session, session_id, title):
    metadata = session.get("metadata") if isinstance(session, dict) else None
    owner = metadata.get("autocontroller") if isinstance(metadata, dict) else None
    directory = session_directory(session) if isinstance(session, dict) else None
    if (not isinstance(session, dict) or session.get("id") != session_id
            or session.get("parentID") or session.get("title") != title
            or not isinstance(directory, str) or not directory
            or str(Path(directory).resolve()) != str(ROOT)
            or not isinstance(owner, dict) or owner.get("project") != PROJECT_NAME or owner.get("root") is not True):
        raise RuntimeError("Native OpenCode session allocation could not be verified; marker preserved")


def recover_pending_cycle():
    marker = load_marker()

    if previous_guard_alive(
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
        if previous_guard_alive(marker):
            raise RuntimeError("Previous guard process is still running; marker preserved")
        title = marker.get("title")
        if not isinstance(title, str) or not title:
            raise RuntimeError("Unallocated marker lacks unique title; marker preserved")
        exact = get_session_optional(session_id)
        if exact is None:
            if previous_guard_alive(marker) or active_sessions() or not repo_startable():
                raise RuntimeError("Unallocated pending root is not safely retryable; marker preserved")
            if find_root_session_by_title(title) is not None:
                raise RuntimeError("Unallocated root title is ambiguous; marker preserved")
            return "absent"
        _verify_preallocated_session(exact, session_id, title)
        if previous_guard_alive(marker) or active_sessions() or not repo_startable():
            raise RuntimeError("Exact allocated root is not safely unstarted; marker preserved")
        if find_root_session_by_title(title) != session_id:
            raise RuntimeError("Exact allocated root title is ambiguous; marker preserved")
        return "allocated"
    session_id = resolve_pending_root(marker)

    observation = None
    quota_context = None
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation = observe_pending()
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

    active = active_sessions()

    if active:
        roots = active_root_sessions(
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
            current_boot_id()
        )
        marker["status"] = (
            "adopted-active"
        )
        marker["adopted_at"] = (
            time.time()
        )

        save_marker(marker)

        log(
            "Adopted interrupted active cycle: root "
            + session_id
        )

        if os.environ.get("AUTONOMY_QUOTA_STATE"):
            return True

        log(
            "Waiting for surviving execution "
            "before reconciliation"
        )

        wait_for_sessions_to_settle(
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


def checkpoint_pending_marker():
    verify_v2_service()

    if not marker_exists():
        print("No pending marker.")
        return 0

    marker = load_marker()

    recorded = marker.get(
        "session_id"
    )

    if recorded:
        if get_session_optional(
            recorded
        ) is None:
            print(
                "Recorded pending session "
                "no longer exists:",
                recorded,
            )
            return 2

        enrich_marker(
            marker,
            recorded,
        )

        marker["boot_id"] = (
            marker.get("boot_id")
            or current_boot_id()
        )

        save_marker(marker)

        print(
            "Pending marker already has "
            "root session:",
            recorded,
        )

        return 0

    active = active_sessions()

    if not active:
        title = marker.get(
            "title"
        )

        if title:
            session_id = (
                find_root_session_by_title(
                    title
                )
            )

            if session_id:
                enrich_marker(
                    marker,
                    session_id,
                )
                save_marker(marker)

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

    roots = active_root_sessions(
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

    enrich_marker(
        marker,
        session_id,
    )

    marker["boot_id"] = (
        marker.get("boot_id")
        or current_boot_id()
    )
    marker["checkpointed_at"] = (
        time.time()
    )

    save_marker(marker)

    print(
        "Checkpointed pending root session:",
        session_id,
    )

    return 0

def guard_check():
    verify_v2_service()

    sessions = active_sessions()
    ready = repo_ready()
    pending = marker_exists()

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
    verify_v2_service()
    if not marker_exists():
        raise RuntimeError("No quota marker to clear")
    marker=load_marker()
    if marker.get("session_id") and os.environ.get("AUTONOMY_QUOTA_STATE"):
        # observe_pending proves no execution ever started in the owned root (or that it was never created).
        # Its status is not required: a run whose `opencode run` failed before execution leaves `running`.
        sid=marker["session_id"]
        title=marker.get("title")
        if not isinstance(title,str) or not title:
            raise RuntimeError("Marker lacks its unique title; refusing removal")
        if previous_guard_alive(marker):
            raise RuntimeError("Marker may belong to a live guard; refusing removal")
        if observe_pending()["state"]!="unstarted":
            raise RuntimeError("Pending root is not proven unstarted; refusing removal")
        existing=get_session_optional(sid)
        if existing is not None:
            _verify_preallocated_session(existing,sid,title)
        if find_root_session_by_title(title) not in (None,sid):
            raise RuntimeError("Pending root title is not unique; refusing removal")
        if active_sessions() or not repo_ready():
            raise RuntimeError("Session active or checkout not safe to retry; refusing removal")
        release_marker()
        log("Cleared verified unstarted session marker; same task may retry")
        return 0
    if marker.get("status")!="starting" or previous_guard_alive(marker):
        raise RuntimeError("Marker may belong to a live/committed session; refusing removal")
    session_id=marker.get("session_id")
    title=marker.get("title")
    if not isinstance(title,str) or not title:
        raise RuntimeError("Marker lacks its unique title")
    if active_sessions() or find_root_session_by_title(title):
        raise RuntimeError("Session may exist; refusing marker removal")
    if session_id:
        existing=get_session_optional(session_id)
        if existing is not None:
            _verify_preallocated_session(existing,session_id,title)
            if not repo_ready():
                raise RuntimeError("Checkout not safe to retry")
            release_marker()
            log("Cleared exact owned but unstarted session marker; same task may retry")
            return 0
    if not repo_ready():
        raise RuntimeError("Checkout not safe to retry")
    release_marker()
    log("Cleared verified pre-session marker; same task may retry")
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
    verify_v2_service()
    if not marker_exists(): return 0
    marker=load_marker()
    root=resolve_pending_root(marker)
    if root is None:
        if active_sessions(): raise RuntimeError("Pending root unresolved; cannot safely interrupt")
        return 0
    deadline=time.monotonic()+INTERRUPT_DRAIN_SECONDS
    while True:
        tree=_owned_tree(root)
        owned_ids={sid for sid,_ in tree}
        active={sid for sid in active_sessions() if sid in owned_ids}
        jobs=_owned_jobs(tree)
        inbox=_owned_inbox(tree)
        if not active and not jobs and not inbox: return 0
        for job in jobs:
            opencode_api("POST", f"/api/experimental/job/{urllib.parse.quote(job['id'],safe='')}/cancel", no_content=True)
        # The cancels above queued cancellation notices; list again so the deletes cover them too.
        for sid,item_id in _owned_inbox(tree):
            opencode_api("DELETE", f"/api/session/{urllib.parse.quote(sid,safe='')}/inbox/{urllib.parse.quote(item_id,safe='')}", no_content=True)
        for sid in sorted(active|{job["sessionID"] for job in jobs},key=lambda sid:sid!=root):
            opencode_api("POST", f"/api/session/{urllib.parse.quote(sid,safe='')}/interrupt")
        if time.monotonic()>=deadline: raise RuntimeError("Owned OpenCode sessions, background jobs or inbox items did not drain after interrupt")
        time.sleep(1)


def retire_timed_out_root():
    """Retire a timed-out recovery root so the controller may start a fresh root for the same task.

    The old root session is interrupted and its background jobs are cancelled; both must be proven
    drained. The root session is never deleted and the checkout is never touched. The pending marker
    is removed only after the drain is verified and the checkout is in a safe state. Any ambiguity
    preserves the marker and fails closed.
    """
    verify_v2_service()
    if not marker_exists(): return 0
    marker=load_marker()
    if previous_guard_alive(marker):
        raise RuntimeError("Previous guard process is still running: PID " + str(marker.get("pid")))
    retired=resolve_pending_root(marker)
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation=observe_pending()
        if observation["state"] not in {"stopped", "settled"}:
            raise RuntimeError("Pending root is not positively stopped; refusing retirement")
    interrupt_owned()
    if active_sessions(): raise RuntimeError("Project sessions still active after interrupt; marker preserved")
    problem = repo_problem()
    if problem in (GIT_UNREADABLE, NOT_TOP_LEVEL): raise RuntimeError("Checkout not safe to replace the timed-out root")
    if problem:
        # The root is proven stopped, but a detached HEAD or unfinished Git operation needs the same root's agent turn.
        log("Timed-out recovery root " + str(retired) + " kept; checkout needs repair first: " + problem)
        return RETIRE_CHECKOUT_REFUSED
    release_marker()
    log("Retired timed-out recovery root " + str(retired) + "; fresh root may start for the same task")
    return 0


def stall_snapshot():
    """Read-only owned-tree snapshot for the controller's model-stall check. Never interrupts or writes the marker."""
    verify_v2_service()
    if not marker_exists():
        raise RuntimeError("No pending marker; nothing owned to inspect")
    root = load_marker().get("session_id")
    if not isinstance(root, str) or not root:
        raise RuntimeError("Pending marker has no session_id")
    tree = _owned_tree(root)
    jobs = _owned_jobs(tree)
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
    events = _session_log(session_id)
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


ORACLE_PAGE_CAP = 20


def _paged_sessions(query):
    """All session rows for one list query; fails closed on malformed pages or the page cap."""
    rows = []
    cursor = None
    for _ in range(ORACLE_PAGE_CAP):
        path = "/api/session?" + query + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
        envelope = opencode_api("GET", path, envelope=True)
        if not isinstance(envelope, dict) or not isinstance(envelope.get("data"), list):
            raise RuntimeError("Invalid /api/session page")
        for item in envelope["data"]:
            if not isinstance(item, dict):
                raise RuntimeError("Invalid session row")
            rows.append(item)
        cursor_info = envelope.get("cursor") or {}
        nxt = cursor_info.get("next") if isinstance(cursor_info, dict) else None
        if not nxt:
            return rows
        if not isinstance(nxt, str) or nxt == cursor:
            raise RuntimeError("Invalid session cursor")
        cursor = nxt
    raise RuntimeError("Session list page cap reached; refusing truncated review evidence")


def _root_title_pattern(kind, number):
    return re.compile(
        r"^" + re.escape(PROJECT_NAME) + " " + re.escape(kind) + " #" + str(int(number))
        + r" \[guard:\d+-\d+\]$"
    )


class RoleUnassigned(RuntimeError):
    """A native role has no model (#127 slice 2 B1). Refused before any model request; the marker stays as it is."""

    def __init__(self, roles):
        self.roles = list(roles)
        super().__init__("native roles without a model: " + ", ".join(self.roles))


class Unverifiable(Exception):
    """A snapshot tree that cannot be proven equivalent to the head tree; reported, never passed."""


TREE_CHECK_TIMEOUT = 60


def _git(args, *, cwd=None, stdin=None, env=None):
    """Read-only git: argv list, explicit timeout. Returns (returncode, stdout bytes)."""
    proc = subprocess.run(["git", *args], cwd=cwd or str(ROOT), env=env, input=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=TREE_CHECK_TIMEOUT, check=False)
    return proc.returncode, proc.stdout


def _snapshot_store(project_id):
    """The single OpenCode snapshot git dir for this project whose core.worktree is ROOT. Never written."""
    if not isinstance(project_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", project_id) or project_id in (".", ".."):
        raise Unverifiable("session has no usable projectID for its snapshot store")
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    base = Path(data_home) / "opencode" / "snapshot" / project_id
    stores = sorted(p for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
    matches = []
    for store in stores:
        rc, out = _git(["--git-dir", str(store), "config", "--local", "--get", "core.worktree"])
        if rc:
            continue
        worktree = Path(out.decode(errors="replace").strip())
        if not worktree.is_absolute():
            worktree = store / worktree
        if worktree.resolve() == ROOT:
            matches.append(store)
    if len(matches) != 1:
        raise Unverifiable(f"{len(matches)} snapshot store(s) for this checkout under project {project_id}; need exactly one")
    return matches[0]


def _tree_entries(args, tree):
    """Recursive listing {path bytes: (mode, oid)}. Any non-blob entry (e.g. a submodule) is unverifiable."""
    rc, out = _git([*args, "ls-tree", "-r", "-z", "--full-tree", tree])
    if rc:
        raise Unverifiable(f"tree {tree[:12]} is not readable")
    entries = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, sep, path = record.partition(b"\t")
        fields = meta.split(b" ")
        if not sep or len(fields) != 3:
            raise Unverifiable(f"tree {tree[:12]} has an unreadable listing")
        mode, kind, oid = fields
        if kind != b"blob":
            raise Unverifiable(f"unsupported tree entry {kind.decode(errors='replace')} at {os.fsdecode(path)}")
        entries[path] = (mode, oid)
    return entries


def _git_ignored(extra, head):
    """The subset of `extra` that the head tree's committed .gitignore files ignore. Nothing else is consulted:
    the checkout's info/exclude, core.excludesFile and global or system config are not part of the policy.

    Runs in a throwaway repository inside a temp dir. Paths are prefixed with `./` so check-ignore treats them
    as literal paths, not pathspec magic such as `:(top)`.
    """
    with tempfile.TemporaryDirectory() as work:
        work_root = Path(work).resolve()
        for path, (mode, oid) in head.items():
            if PurePosixPath(os.fsdecode(path)).name != ".gitignore" or mode not in (b"100644", b"100755"):
                continue
            rc, content = _git(["cat-file", "blob", oid.decode()])
            if rc:
                raise Unverifiable(f"cannot read head {os.fsdecode(path)}")
            target = (work_root / os.fsdecode(path)).resolve()
            if work_root not in target.parents:
                raise Unverifiable(f"head path {os.fsdecode(path)} escapes the policy directory")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        env = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "HOME": work, "PATH": os.environ.get("PATH", "")}
        rc, _ = _git(["init", "-q", "--template="], cwd=str(work_root), env=env)
        if rc:
            raise Unverifiable("cannot create the policy repository")
        rc, out = _git(["-c", "core.excludesFile=" + os.devnull, "check-ignore", "--no-index", "-z", "--stdin"],
                       cwd=str(work_root), env=env, stdin=b"".join(b"./" + path + b"\0" for path in extra))
        if rc not in (0, 1):
            raise Unverifiable("git check-ignore failed")
        return {path[2:] if path.startswith(b"./") else path for path in out.split(b"\0") if path}


def _compare_tree(project_id, tree, head_tree):
    """(result, reason) for one snapshot tree against the head tree. 'equivalent' only when Git proves it."""
    try:
        store = _snapshot_store(project_id)
        head = _tree_entries([], head_tree)
        snap = _tree_entries(["--git-dir", str(store)], tree)
        for path, entry in head.items():
            if snap.get(path) != entry:
                return "different", f"tracked path {os.fsdecode(path)} is missing or differs from the head tree"
        extra = sorted(path for path in snap if path not in head)
        if extra:
            ignored = _git_ignored(extra, head)
            for path in extra:
                if path not in ignored:
                    return "different", f"snapshot adds {os.fsdecode(path)}, which Git does not ignore"
        return "equivalent", "only files ignored by the committed .gitignore files differ" if extra else "same tracked content"
    except Unverifiable as exc:
        # Evidence problems only. Timeouts and OSError are infrastructure failures: they propagate and fail the listing.
        return "unverifiable", str(exc)


def oracle_reviews(kind, number, head_tree):
    """Read-only evidence listing: candidate completed-or-running oracle children per exact root.

    Emits structure only; the controller decides whether a candidate proves review of a head tree.
    Snapshot trees other than head_tree get a read-only `tree_checks` verdict (equivalent/different/unverifiable).
    """
    if not re.fullmatch(r"[a-fA-F0-9]{40}", head_tree or ""):
        raise RuntimeError("Invalid head tree")
    verify_v2_service()
    tree_cache = {}
    pattern = _root_title_pattern(kind, number)
    search = urllib.parse.quote(f"{PROJECT_NAME} {kind} #{int(number)}", safe="")
    roots = []
    for item in _paged_sessions(f"parentID=null&directory={urllib.parse.quote(str(ROOT), safe='')}&search={search}&limit=100"):
        if not isinstance(item.get("title"), str) or not pattern.fullmatch(item["title"]):
            continue
        if item.get("parentID"):
            continue
        root_id = item.get("id")
        if not isinstance(root_id, str) or not root_id:
            raise RuntimeError("Invalid root session id")
        directory = session_directory(get_session(root_id))
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(ROOT):
            continue
        roots.append(root_id)

    active = opencode_api("GET", "/api/session/active")
    if not isinstance(active, dict):
        raise RuntimeError("Invalid /api/session/active response")

    candidates = []
    for root_id in sorted(set(roots)):
        children = _paged_sessions(f"parentID={urllib.parse.quote(root_id, safe='')}&limit=100")
        for child in children:
            if child.get("agent") != "oracle" or not isinstance(child.get("id"), str):
                continue
            child_project_id = child.get("projectID")
            trees = set()
            complete = True
            messages = []
            cursor = None
            for _ in range(ORACLE_PAGE_CAP):
                # type=assistant filters before pagination; the spec requires the same type on every cursor page.
                # limit=200: max observed live (HTTP 400 above 200); not stated in openapi.json.
                query = "type=assistant&limit=200"
                if cursor:
                    query += f"&cursor={urllib.parse.quote(cursor, safe='')}"
                path = f"/api/session/{urllib.parse.quote(child['id'], safe='')}/message?{query}"
                page = opencode_api("GET", path, envelope=True)
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise RuntimeError("Invalid message page")
                messages.extend(page["data"])
                cursor_info = page.get("cursor")
                nxt = cursor_info.get("next") if isinstance(cursor_info, dict) else None
                if not nxt:
                    break
                if not isinstance(nxt, str) or nxt == cursor:
                    raise RuntimeError("Invalid message cursor")
                cursor = nxt
            else:
                raise RuntimeError("Message page cap reached; refusing truncated review evidence")
            for message in messages:
                if not isinstance(message, dict) or message.get("type") != "assistant":
                    continue
                snapshot = message.get("snapshot")
                start = snapshot.get("start") if isinstance(snapshot, dict) else None
                end = snapshot.get("end") if isinstance(snapshot, dict) else None
                if not start or not end:
                    complete = False
                    continue
                trees.update({str(start), str(end)})
            # Messages arrive newest first. The oracle's own final text is read here, never interpreted.
            newest = next((m for m in messages if isinstance(m, dict) and m.get("type") == "assistant"), None)
            outcome_lines = []
            last_line = None
            if newest is not None:
                text_lines = []
                for part in newest.get("content") or []:
                    if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                        continue
                    text_lines.extend(line.strip() for line in part["text"].splitlines() if line.strip())
                outcome_lines = [line for line in text_lines if line.startswith("ORACLE_REVIEW_OUTCOME:")]
                # The last non-empty line of the message text, reported verbatim; the controller decides what it means.
                last_line = text_lines[-1] if text_lines else None
            tree_checks = {}
            for tree in sorted(trees - {head_tree}):
                key = (child_project_id, tree)
                if key not in tree_cache:
                    result, reason = _compare_tree(child_project_id, tree, head_tree)
                    tree_cache[key] = {"result": result, "reason": reason}
                tree_checks[tree] = tree_cache[key]
            candidates.append({
                "root": root_id,
                "session": child["id"],
                "created": (child.get("time") or {}).get("created"),
                "idle": (child.get("time") or {}).get("idle"),
                "outcome": child.get("outcome"),
                "active": child["id"] in active,
                "trees": sorted(trees),
                "tree_checks": tree_checks,
                "snapshot_complete": complete and bool(messages),
                "final_finish": newest.get("finish") if newest is not None else None,
                "outcome_lines": outcome_lines,
                "last_line": last_line,
            })
    return {"kind": kind, "number": int(number), "candidates": candidates}


def _structured_quota_error(error):
    return isinstance(error, dict) and isinstance(error.get("type"), str) and error["type"] in QUOTA_ERROR_TYPES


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


def _paid_admission(marker=None, evidence=None, attempt_id=None):
    path = os.environ.get("AUTONOMY_QUOTA_STATE")
    if not path:
        return nullcontext(True)
    # Only reported quota evidence needs exact attempt-scoped checks; a root with none keeps the
    # global gate check (which still fails closed on any open quota state).
    project_source = f"project:{PROJECT_NAME}" if marker and evidence else None
    attempt_id = attempt_id if project_source else None
    return paid_admission(Path(path), project_source=project_source,
                          attempt_id=attempt_id, evidence=evidence)


def _owned_tree(root_id):
    """Return a validated root-first tree; every listed child must match its actual parent and checkout."""
    result = []
    queue = [(root_id, None)]
    seen = set()
    while queue:
        session_id, parent_id = queue.pop(0)
        if session_id in seen:
            raise RuntimeError("Session parent cycle in owned tree")
        seen.add(session_id)
        session = get_session(session_id)
        if session.get("parentID") != parent_id:
            raise RuntimeError("Owned session parent chain mismatch")
        directory = session_directory(session)
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(ROOT):
            raise RuntimeError("Owned session is outside the managed checkout")
        result.append((session_id, session))
        for child in _paged_sessions(f"parentID={urllib.parse.quote(session_id, safe='')}&limit=100"):
            child_id = child.get("id")
            if not isinstance(child_id, str) or not child_id:
                raise RuntimeError("Invalid owned descendant ID")
            queue.append((child_id, session_id))
    return result


def _owned_jobs(tree):
    """Background jobs listed for the owned tree, deduplicated by ID; any job outside the tree fails closed."""
    owned_ids = {session_id for session_id, _ in tree}
    jobs = {}
    for session_id, _ in tree:
        result = opencode_api("GET", f"/api/experimental/job?sessionID={urllib.parse.quote(session_id, safe='')}&descendants=true", envelope=True)
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise RuntimeError("Invalid OpenCode background job response")
        for job in result["data"]:
            if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"]:
                raise RuntimeError("Invalid OpenCode background job")
            if job.get("sessionID") not in owned_ids:
                raise RuntimeError("OpenCode background job is outside the owned tree")
            jobs.setdefault(job["id"], job)
    return list(jobs.values())


def _owned_inbox(tree):
    """Pending inbox items of the owned tree as (session_id, item_id) pairs; a malformed item fails closed."""
    items = []
    for session_id, _ in tree:
        result = opencode_api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/inbox", envelope=True)
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise RuntimeError("Invalid OpenCode inbox response")
        for item in result["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise RuntimeError("Invalid OpenCode inbox item")
            items.append((session_id, item["id"]))
    return items


def _session_log(session_id):
    return opencode_api("GET", f"/api/experimental/session/{urllib.parse.quote(session_id, safe='')}/log?follow=false")


def _native_execution_state(session_id, session=None, *, allow_closed_worker=False):
    events = _session_log(session_id)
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
        session = session if isinstance(session, dict) else get_session(session_id)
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
        page = opencode_api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/message?limit=20", envelope=True)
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
    verify_v2_service()
    if not marker_exists():
        return {"state": "unstarted", "evidence": [], "text": "", "head_before": None}
    marker = load_marker()
    root_id = marker.get("session_id")
    if (root_id and marker.get("status") == "starting" and marker.get("session_allocated") is False
            and os.environ.get("AUTONOMY_QUOTA_STATE")):
        # Exact preallocated ID never created: conclusively unstarted only when nothing owns it.
        title = marker.get("title")
        if (get_session_optional(root_id) is None and isinstance(title, str) and title
                and not previous_guard_alive(marker) and not active_sessions() and repo_startable()
                and find_root_session_by_title(title) is None):
            return {"state": "unstarted", "evidence": [], "text": "", "head_before": marker.get("head_before"),
                    "attempt_id": root_id, "complete": True, "unresolved_identities": []}
    if not root_id:
        title = marker.get("title")
        matches = find_root_session_by_title(title) if isinstance(title, str) and title else None
        if matches is None:
            if (isinstance(title, str) and title and marker.get("status") == "starting"
                    and not previous_guard_alive(marker) and not active_sessions()):
                return {"state": "unstarted", "evidence": [], "text": "", "head_before": marker.get("head_before")}
            return {"state": "unresolved", "evidence": [], "text": "", "head_before": marker.get("head_before")}
        root_id = matches
        marker = enrich_marker(marker, root_id)
        save_marker(marker)
    root_info = get_session(root_id)
    if root_info.get("parentID") or session_directory(root_info) is None or str(Path(session_directory(root_info)).resolve()) != str(ROOT):
        raise RuntimeError("Pending root ownership/path validation failed")
    if marker.get("title") and root_info.get("title") != marker.get("title"):
        raise RuntimeError("Pending root title does not match marker")
    tree = _owned_tree(root_id)
    # Required observation order: jobs, inboxes, then active snapshot.
    jobs = _owned_jobs(tree)
    inboxes = _owned_inbox(tree)
    active = active_sessions()
    active_owned = {sid for sid, _ in tree} & set(active)
    if active and not set(active).issubset({sid for sid, _ in tree}):
        raise RuntimeError("Foreign active project session prevents pending observation")
    evidence = quota_evidence(root_id, marker)
    native_unresolved = [f"{row['session_id']}/{row['turn_id']}" for row in evidence if row.get("unresolved")]
    malformed_ids = [f"{row['session_id']}/{row['turn_id']}" for row in evidence if row.get("malformed_variant")]
    state_path = os.environ.get("AUTONOMY_QUOTA_STATE")
    # An explicit gate attribution for this exact attempt resolves a model-less native terminal.
    attributed = (project_attribution(Path(state_path), f"project:{PROJECT_NAME}", root_id, native_unresolved)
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
            "repository_problem": repairable_problem()}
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
            page = opencode_api("GET", f"/api/session/{urllib.parse.quote(root_id, safe='')}/message?limit=20", envelope=True)
            rows = page.get("data") if isinstance(page, dict) else None
            assistant = next((row for row in rows or [] if isinstance(row, dict) and row.get("id") == final[0]), None)
            text = "".join(part.get("text", "") for part in (assistant or {}).get("content", [])
                           if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))
            if assistant is None:
                raise RuntimeError("Final assistant message not present in bounded page")
            marker.update(status="settled", settled_message=final[0], settled_at=time.time())
            save_marker(marker)
            return {"state": "settled", **base, "text": text, "settled_message": final[0]}
    return {"state": "stopped", **base}


def quota_evidence(session_id, marker=None):
    """Return current-attempt structured quota evidence from an owned root/descendant, including terminal native time."""
    queue = [session_id]
    seen = set()
    active = active_sessions()
    evidence = []
    root_state = None  # (outcome, idle) of the root once it is settled; the root is visited before any descendant
    threshold = marker.get("last_resume", marker.get("started")) if isinstance(marker, dict) else None
    threshold_ms = threshold * 1000 if isinstance(threshold, (int, float)) and not isinstance(threshold, bool) else None
    while queue:
        current = queue.pop(0)
        if current in seen:
            raise RuntimeError("Session parent cycle in quota evidence")
        seen.add(current)
        session = get_session(current)
        directory = session_directory(session)
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(ROOT):
            raise RuntimeError("Quota evidence session is outside the managed project")
        if current != session_id and session.get("parentID") not in seen:
            raise RuntimeError("Quota evidence descendant has an unexpected parent")
        if current == session_id:
            root_times = session.get("time") if isinstance(session.get("time"), dict) else {}
            root_idle, root_busy = root_times.get("idle"), root_times.get("busy")
            root_settled = (current not in active and _native_time(root_idle) and root_idle > 0
                            and (root_busy is None or (_native_time(root_busy) and root_busy <= root_idle)))
            root_state = (session.get("outcome"), root_idle) if root_settled else None
        children = _paged_sessions(f"parentID={urllib.parse.quote(current, safe='')}&limit=100")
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
        page = opencode_api("GET", f"/api/session/{urllib.parse.quote(current, safe='')}/message?limit=20", envelope=True)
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
            older_page = opencode_api("GET", f"/api/session/{urllib.parse.quote(current, safe='')}/message?limit=100&cursor={urllib.parse.quote(older, safe='')}", envelope=True)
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
        identity = ref_identity(model)
        # A present but malformed variant cannot be attributed to any model: it fails closed as
        # its own class, never as a model-less row that a legacy resolver could clear.
        malformed_variant = isinstance(model, dict) and bool(model) and variant_of(model) is None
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
    session = get_session(session_id)
    directory = session_directory(session)
    if session.get("parentID") or not isinstance(directory, str) or str(Path(directory).resolve()) != str(ROOT):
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
    page = opencode_api("GET", f"/api/session/{quoted}/message?limit=20", envelope=True)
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
    if saw_descendant or active_sessions():
        return None
    final = final_assistant(session_id)
    if final is None:
        return None
    message_id, completed = final
    seen = {session_id}
    pending = [session_id]
    while pending:
        parent = pending.pop()
        for child in _paged_sessions(f"parentID={urllib.parse.quote(parent, safe='')}&limit=100"):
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


def release_settled():
    """Remove a settled marker only if the same root still ends with the settled message and nothing runs."""
    verify_v2_service()
    marker = load_marker()
    if marker.get("status") != "settled":
        raise RuntimeError("Marker is not settled; refusing release")
    session_id = marker.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise RuntimeError("Settled marker lacks its root session")
    if active_sessions():
        raise RuntimeError("Project sessions are active; refusing release")
    final = final_assistant(session_id)
    if final is None or final[0] != marker.get("settled_message"):
        raise RuntimeError("Root session changed since settle; refusing release")
    if os.environ.get("AUTONOMY_QUOTA_STATE"):
        observation = observe_pending()
        if observation.get("state") != "settled" or observation.get("settled_message", marker.get("settled_message")) != marker.get("settled_message"):
            raise RuntimeError("Durable settlement no longer matches accepted message")
    problem = repo_problem()
    if problem:
        raise RuntimeError("Checkout not safe to release: " + problem)
    release_marker()
    log("Settled cycle released; next cycle permitted")
    return 0


def main():
    if sys.argv[1:2] == ["--oracle-reviews"] and len(sys.argv) == 5:
        try:
            print(json.dumps(oracle_reviews(sys.argv[2], sys.argv[3], sys.argv[4]), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            print("ORACLE REVIEWS UNAVAILABLE:", exc, file=sys.stderr)
            sys.exit(2)

    if sys.argv[1:] == ["--check"]:
        try:
            sys.exit(guard_check())
        except Exception as exc:
            print("GUARD CHECK FAILED:", exc)
            sys.exit(2)



    if sys.argv[1:] == ["--checkpoint"]:
        try:
            sys.exit(
                checkpoint_pending_marker()
            )
        except Exception as exc:
            print(
                "CHECKPOINT FAILED:",
                exc,
            )
            sys.exit(2)


    if sys.argv[1:] == ["--interrupt-owned"]:
        try: sys.exit(interrupt_owned())
        except Exception as exc:
            log("INTERRUPT NOT VERIFIED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--checkout-problem"]:
        # Read-only, no OpenCode call. Unreadable Git state or a project that is not a checkout top level is not the
        # agent's to repair: it exits non-zero so the controller fails closed.
        problem = repo_problem()
        if problem in (GIT_UNREADABLE, NOT_TOP_LEVEL):
            print("CHECKOUT PROBLEM UNVERIFIED:", problem, file=sys.stderr)
            sys.exit(2)
        print(json.dumps({"problem": problem}, sort_keys=True))
        sys.exit(0)

    if sys.argv[1:] == ["--stall-snapshot"]:
        try:
            print(json.dumps(stall_snapshot(), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            log("STALL SNAPSHOT FAILED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--retire-timed-out-root"]:
        try: sys.exit(retire_timed_out_root())
        except Exception as exc:
            log("TIMED-OUT ROOT NOT VERIFIED; marker PRESERVED: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--release-settled"]:
        try:
            sys.exit(release_settled())
        except Exception as exc:
            print("SETTLED MARKER PRESERVED:", exc, file=sys.stderr)
            sys.exit(2)

    if sys.argv[1:] == ["--observe-pending"]:
        try:
            print(json.dumps(observe_pending(), sort_keys=True))
            sys.exit(0)
        except Exception as exc:
            log("Pending observation unresolved; marker preserved: " + str(exc))
            sys.exit(2)

    if sys.argv[1:] == ["--clear-unstarted"]:
        try:
            sys.exit(clear_unstarted())
        except Exception as exc:
            print("UNSTARTED QUOTA MARKER PRESERVED:",exc)
            sys.exit(2)


    # Preserve normal OpenCode behaviour for everything except guarded `run`.
    if len(sys.argv) < 2 or sys.argv[1] != "run":
        os.execv(REAL, [REAL] + sys.argv[1:])


    try:
        verify_v2_service()

        # A previous cycle always wins over fresh roadmap work.
        reuse_session = None
        if marker_exists():
            recovery_result = recover_pending_cycle()
            if recovery_result is True:
                sys.exit(0)
            reuse_session = (load_marker().get("session_id")
                             if marker_exists() and recovery_result != "absent" else None)

        repair_problem = start_repair_problem()
        if not repo_ready() and repair_problem is None:
            raise RuntimeError(
                "Repository is not ready"
            )
        verify_native_agents()

        existing = active_sessions()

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
            run_args[-1] = REPAIR_FIRST.format(problem=repair_problem) + run_args[-1]

        retry_marker = load_marker() if marker_exists() and os.environ.get("AUTONOMY_QUOTA_STATE") else {}
        retry_preallocation = (retry_marker.get("status") == "starting"
                               and retry_marker.get("session_allocated") is False)
        unique_title = (
            load_marker().get("title") if reuse_session else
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
        session_id = reuse_session or (load_marker().get("session_id") if marker_exists() and quota_managed else None) or ("ses_" + secrets.token_hex(16) if quota_managed else None)
        marker = load_marker() if reuse_session or retry_preallocation else {
            "started": time.time(),
            "pid": os.getpid(),
            "boot_id": current_boot_id(),
            "opencode": "v2",
            "status": "starting",
            "title": unique_title,
            "requested_title": requested_title,
            "session_id": session_id,
            "session_allocated": False,
        }
        if quota_managed and retry_preallocation:
            marker.update(retry_marker)
            marker.update(status="starting", pid=os.getpid(), boot_id=current_boot_id())
            session_id = marker.get("session_id")

        if agent and not marker.get("agent"):
            marker["agent"] = agent

        if model and not marker.get("model"):
            marker["model"] = model

        command = [
            REAL,
            "run",
            *(["--session", session_id] if session_id else []),
            "--title",
            unique_title,
        ] + run_args

        log(
            "Starting guarded V2 cycle: "
            + unique_title
        )

        if not reuse_session and not retry_preallocation:
            save_marker(marker, exclusive=True)
        elif retry_preallocation:
            save_marker(marker)
        if quota_managed and marker.get("session_allocated") is False:
            created = opencode_api("POST", "/api/session", payload={
                "id": session_id, "title": unique_title, "location": {"directory": str(ROOT)},
                **({"agent": agent} if agent else {}),
                "metadata": {"autocontroller": {"project": PROJECT_NAME, "root": True}},
            })
            _verify_preallocated_session(created, session_id, unique_title)
            marker["session_allocated"] = True
            save_marker(marker)
        elif quota_managed and marker.get("session_allocated"):
            created = get_session_optional(session_id)
            _verify_preallocated_session(created, session_id, unique_title)
        with _paid_admission() as allowed:
            if not allowed:
                raise RuntimeError("Shared AI quota state blocks paid project admission")
            if reuse_session or retry_preallocation:
                # Admission of a root's first real turn: an unstarted allocation re-run (reuse) or an absent
                # preallocation retried (retry_preallocation). `started` is refreshed to this attempt's start, which
                # the pending deadline reads; the turn is not a recovery, so resume_attempts and last_resume stay.
                marker.update(pid=os.getpid(), boot_id=current_boot_id(), started=time.time())
                save_marker(marker)
            process = subprocess.Popen(command, cwd=ROOT)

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
                session_id = (load_marker().get("session_id") if reuse_session else
                              find_root_session_by_title(unique_title))

                if session_id:
                    enrich_marker(marker, session_id)
                    marker["status"] = "running"
                    marker["session_checkpointed_at"] = time.time()
                    save_marker(marker)

                    log(
                        "Checkpointed root session: "
                        + session_id
                    )

            except Exception as exc:
                lookup_error = str(exc)

            if session_id is None:
                time.sleep(1)

        rc = process.wait()

        if session_id is None:
            try:
                session_id = (load_marker().get("session_id") if reuse_session else
                              find_root_session_by_title(unique_title))

                if session_id:
                    enrich_marker(
                        marker,
                        session_id,
                    )
                    marker["status"] = (
                        "running"
                    )
                    save_marker(marker)

                    log(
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

        log(
            "CLI returned; waiting for all "
            "project V2 sessions to settle"
        )
        saw_descendant = wait_for_sessions_to_settle(session_id)
        # A successful CLI exit or root outcome does not erase a failed owned child.
        # Leave the marker available to the controller before any reconciliation turn.
        if quota_evidence(session_id, marker):
            raise RuntimeError("Structured AI execution failure in owned session tree; pending cycle preserved")

        message_id = normal_completion(session_id, saw_descendant)
        if message_id:
            if quota_managed:
                # Use the same proof at acceptance and release. An uncertain
                # native observation is not a reason to run another paid turn.
                observation = observe_pending()
                if observation["state"] != "settled" or observation.get("settled_message") != message_id:
                    raise RuntimeError("Normal completion not yet verified by pending observation: " + observation["state"])
            else:
                marker["status"] = "settled"
                marker["settled_message"] = message_id
                marker["settled_at"] = time.time()
                save_marker(marker)
            log(
                "Normal completion verified; skipping reconciliation turn; "
                "controller verifies phase evidence before release"
            )
            return

        log(
            "Final reconciliation in existing root session"
        )
        finish_recovery(session_id, marker)

    except RoleUnassigned as exc:
        # #127 slice 2 F3: a pause, not a failure. Refused before any marker, session or model request; the caller
        # defers without counting anything and rechecks on its normal poll.
        log(
            "PAUSED: "
            + str(exc)
        )
        sys.exit(managed_runtime.PAUSE_EXIT)
    except Exception as exc:
        log(
            "BLOCKED: "
            + str(exc)
        )
        log(
            "Pending cycle is preserved for recovery"
        )
        sys.exit(78)

if __name__ == "__main__":
    main()
