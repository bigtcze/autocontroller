"""Review evidence listing for the safe wrapper: `--oracle-reviews` lists every oracle child of the exact project
root, with a per-snapshot-tree result (equivalent, different or unverifiable) against the head tree. It emits
structure and evidence only; the controller decides whether a candidate proves review. Read-only: the checkout
and its Git configuration are never changed."""

import os
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path, PurePosixPath

import guard_api
import guard_sessions


def _root_title_pattern(kind, number):
    return re.compile(
        r"^" + re.escape(guard_api.PROJECT_NAME) + " " + re.escape(kind) + " #" + str(int(number))
        + r" \[guard:\d+-\d+\]$"
    )


class Unverifiable(Exception):
    """A snapshot tree that cannot be proven equivalent to the head tree; reported, never passed."""


TREE_CHECK_TIMEOUT = 60


def _git(args, *, cwd=None, stdin=None, env=None):
    """Read-only git: argv list, explicit timeout. Returns (returncode, stdout bytes)."""
    proc = subprocess.run(["git", *args], cwd=cwd or str(guard_api.ROOT), env=env, input=stdin, stdout=subprocess.PIPE,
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
        if worktree.resolve() == guard_api.ROOT:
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


def _is_assistant(message):
    return isinstance(message, dict) and message.get("type") == "assistant"


def _turn_groups(messages):
    """Split one child session's messages (newest first, any type) into turns, oldest first.

    A turn is one `user` message and every later message before the next `user` message. Only `user` splits a turn:
    `synthetic`, `idle` and assistant messages never do. Messages before the first user message (none in a subagent
    session on the pinned OpenCode) form a turn with no user message, and a session without any user message is one
    turn with no user message. The last group is the latest turn.
    """
    groups = []
    for message in reversed(messages):
        if not isinstance(message, dict):
            continue
        if message.get("type") == "user":
            if not isinstance(message.get("id"), str) or not message["id"]:
                raise RuntimeError("Invalid user message id")
            groups.append({"user": message, "messages": []})
            continue
        if not groups:
            groups.append({"user": None, "messages": []})
        groups[-1]["messages"].append(message)
    return groups or [{"user": None, "messages": []}]


def _turn_candidate(root_id, child, group, *, latest_turn, oracle_only, session_active, head_tree, child_project_id, tree_cache):
    """The evidence of one turn. The latest turn keeps the session's own state. A superseded turn (a later user message
    exists, even one with no reply yet) is never active and has its own completion time; its finish `stop` is succeeded.
    `created` is the turn's user-message time. `oracle_only` describes the whole session, not this turn."""
    assistants = [m for m in group["messages"] if _is_assistant(m)]  # oldest first
    trees = set()
    complete = True
    for message in assistants:
        snapshot = message.get("snapshot")
        start = snapshot.get("start") if isinstance(snapshot, dict) else None
        end = snapshot.get("end") if isinstance(snapshot, dict) else None
        if not start or not end:
            complete = False
            continue
        trees.update({str(start), str(end)})
    # The turn's final assistant message. The oracle's own final text is read here, never interpreted.
    newest = assistants[-1] if assistants else None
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
    user = group["user"]
    if latest_turn:
        times = child.get("time") or {}
        # The turn's own start, not the session's: a resumed session's idle may still be the previous turn's.
        created = ((user or {}).get("time") or {}).get("created") or times.get("created")
        idle, outcome = times.get("idle"), child.get("outcome")
        active = session_active
    else:
        created = ((user or {}).get("time") or {}).get("created")
        # A superseded turn is done at its last assistant message's completion. An interrupted message (no `completed`,
        # then resumed) falls back to its creation time, so it is not ranked as still running; its outcome stays
        # incomplete unless the message finished with `stop`.
        last_times = (newest or {}).get("time") or {}
        idle = last_times.get("completed") if last_times.get("completed") is not None else last_times.get("created")
        outcome = "succeeded" if newest is not None and newest.get("finish") == "stop" else "incomplete"
        active = False
    return {
        "root": root_id,
        "session": child["id"],
        "turn": user.get("id") if user is not None else None,
        "superseded": not latest_turn,
        "oracle_only": oracle_only,
        "created": created,
        "idle": idle,
        "outcome": outcome,
        "active": active,
        "trees": sorted(trees),
        "tree_checks": tree_checks,
        "snapshot_complete": complete and bool(assistants),
        "final_finish": newest.get("finish") if newest is not None else None,
        "outcome_lines": outcome_lines,
        "last_line": last_line,
    }


def oracle_reviews(kind, number, head_tree):
    """Read-only evidence listing: candidate completed-or-running oracle children per exact root.

    Emits structure only; the controller decides whether a candidate proves review of a head tree.
    Snapshot trees other than head_tree get a read-only `tree_checks` verdict (equivalent/different/unverifiable).
    """
    if not re.fullmatch(r"[a-fA-F0-9]{40}", head_tree or ""):
        raise RuntimeError("Invalid head tree")
    guard_api.verify_v2_service()
    tree_cache = {}
    pattern = _root_title_pattern(kind, number)
    search = urllib.parse.quote(f"{guard_api.PROJECT_NAME} {kind} #{int(number)}", safe="")
    roots = []
    for item in guard_sessions.paged_sessions(f"parentID=null&directory={urllib.parse.quote(str(guard_api.ROOT), safe='')}&search={search}&limit=100"):
        if not isinstance(item.get("title"), str) or not pattern.fullmatch(item["title"]):
            continue
        if item.get("parentID"):
            continue
        root_id = item.get("id")
        if not isinstance(root_id, str) or not root_id:
            raise RuntimeError("Invalid root session id")
        directory = guard_sessions.session_directory(guard_sessions.get_session(root_id))
        if not isinstance(directory, str) or str(Path(directory).resolve()) != str(guard_api.ROOT):
            continue
        roots.append(root_id)

    active = guard_api.opencode_api("GET", "/api/session/active")
    if not isinstance(active, dict):
        raise RuntimeError("Invalid /api/session/active response")

    candidates = []
    for root_id in sorted(set(roots)):
        children = guard_sessions.paged_sessions(f"parentID={urllib.parse.quote(root_id, safe='')}&limit=100")
        for child in children:
            if child.get("agent") != "oracle" or not isinstance(child.get("id"), str):
                continue
            child_project_id = child.get("projectID")
            messages = []
            cursor = None
            for _ in range(guard_sessions.ORACLE_PAGE_CAP):
                # No type filter: the turn split needs user messages too. The same query must be sent on every cursor page.
                # limit=200: max observed live (HTTP 400 above 200); not stated in openapi.json.
                query = "limit=200"
                if cursor:
                    query += f"&cursor={urllib.parse.quote(cursor, safe='')}"
                path = f"/api/session/{urllib.parse.quote(child['id'], safe='')}/message?{query}"
                page = guard_api.opencode_api("GET", path, envelope=True)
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
            # One candidate per turn that has assistant messages, plus the latest turn even with no reply yet (a newer
            # tree-less candidate blocks an older approve). A turn is superseded when any later user message exists; only
            # the newest turn keeps the session's own state.
            # Independence: `agent` above is only the session's CURRENT agent. A session that ever ran as another agent
            # (for example a fixer resumed as oracle), or has a reply with no agent, is reported so it cannot approve.
            oracle_only = all(m.get("agent") == "oracle" for m in messages if _is_assistant(m))
            groups = _turn_groups(messages)  # oldest first; the last group is the latest turn
            last_index = len(groups) - 1
            # Candidates are emitted newest first, like the messages.
            for index, group in reversed(list(enumerate(groups))):
                unanswered_latest = index == last_index and group["user"] is not None
                if not unanswered_latest and not any(_is_assistant(m) for m in group["messages"]):
                    continue
                candidates.append(_turn_candidate(
                    root_id, child, group, latest_turn=index == last_index, oracle_only=oracle_only,
                    session_active=child["id"] in active, head_tree=head_tree,
                    child_project_id=child_project_id, tree_cache=tree_cache))
    return {"kind": kind, "number": int(number), "candidates": candidates}
