"""Session discovery for the safe wrapper: active sessions, the project's root sessions and the owned tree of
one root (children, background jobs and inbox). Read-only. A root is found by its exact title among the project
root's own sessions and must sit in the project directory, and more than one match is an error. An owned tree
is checked link by link: each child's parent must be the session that listed it, and each must sit in the
project directory."""

import json
import os
import subprocess
import urllib.parse
from pathlib import Path

import guard_api


def project_paths():
    # Never adopt foreign worktrees or ephemeral clone directories.
    return [str(guard_api.ROOT)]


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
    active = guard_api.opencode_api("GET", "/api/session/active")

    if not isinstance(active, dict):
        raise RuntimeError("Invalid /api/session/active response")

    found = set()

    for sid in active:
        if not isinstance(sid, str) or not sid:
            raise RuntimeError("Invalid active session ID")

        quoted = urllib.parse.quote(sid, safe="")
        session = guard_api.opencode_api("GET", f"/api/session/{quoted}")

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


def session_directory(session):
    location = session.get("location")

    if isinstance(location, dict) and location.get("directory"):
        return location["directory"]

    return session.get("directory")


def get_session(session_id):
    quoted = urllib.parse.quote(session_id, safe="")
    session = guard_api.opencode_api("GET", f"/api/session/{quoted}")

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
        [guard_api.REAL, "api", "GET", path], text=True, stdout=subprocess.PIPE,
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


def find_root_session_by_title(title):
    matches = []
    sessions = paged_sessions(f"parentID=null&directory={urllib.parse.quote(str(guard_api.ROOT), safe='')}&limit=100")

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
            [str(guard_api.ROOT.resolve())],
        ):
            matches.append(session_id)

    matches = sorted(set(matches))

    if len(matches) > 1:
        raise RuntimeError(
            "Pending cycle title is ambiguous: "
            + ", ".join(matches)
        )

    return matches[0] if matches else None


ORACLE_PAGE_CAP = 20


def paged_sessions(query):
    """All session rows for one list query; fails closed on malformed pages or the page cap."""
    rows = []
    cursor = None
    for _ in range(ORACLE_PAGE_CAP):
        path = "/api/session?" + query + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
        envelope = guard_api.opencode_api("GET", path, envelope=True)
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


def owned_tree(root_id):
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
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(guard_api.ROOT):
            raise RuntimeError("Owned session is outside the managed checkout")
        result.append((session_id, session))
        for child in paged_sessions(f"parentID={urllib.parse.quote(session_id, safe='')}&limit=100"):
            child_id = child.get("id")
            if not isinstance(child_id, str) or not child_id:
                raise RuntimeError("Invalid owned descendant ID")
            queue.append((child_id, session_id))
    return result


def owned_jobs(tree):
    """Background jobs listed for the owned tree, deduplicated by ID; any job outside the tree fails closed."""
    owned_ids = {session_id for session_id, _ in tree}
    jobs = {}
    for session_id, _ in tree:
        result = guard_api.opencode_api("GET", f"/api/experimental/job?sessionID={urllib.parse.quote(session_id, safe='')}&descendants=true", envelope=True)
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise RuntimeError("Invalid OpenCode background job response")
        for job in result["data"]:
            if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"]:
                raise RuntimeError("Invalid OpenCode background job")
            if job.get("sessionID") not in owned_ids:
                raise RuntimeError("OpenCode background job is outside the owned tree")
            jobs.setdefault(job["id"], job)
    return list(jobs.values())


def owned_inbox(tree):
    """Pending inbox items of the owned tree as (session_id, item_id) pairs; a malformed item fails closed."""
    items = []
    for session_id, _ in tree:
        result = guard_api.opencode_api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/inbox", envelope=True)
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            raise RuntimeError("Invalid OpenCode inbox response")
        for item in result["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise RuntimeError("Invalid OpenCode inbox item")
            items.append((session_id, item["id"]))
    return items


def session_log(session_id):
    return guard_api.opencode_api("GET", f"/api/experimental/session/{urllib.parse.quote(session_id, safe='')}/log?follow=false")
