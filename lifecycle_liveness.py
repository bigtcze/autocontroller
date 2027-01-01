"""Guard and child process liveness evidence (pid, boot id, /proc start ticks and command line)
for the legacy retirement and for diagnostics. Read-only: it takes no lock and writes nothing."""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote


GUARD_PROCESS_MARK = b'opencode-project-safe'


BOOT_ID_FILE = Path('/proc/sys/kernel/random/boot_id')

# The activity probe is bounded: at most ACTIVITY_REQUESTS loopback requests, each ACTIVITY_TIMEOUT seconds, walking at
# most ACTIVITY_DEPTH parents per active session. Exceeding any bound is "not confirmed", never a guess.
ACTIVITY_REQUESTS = 16
ACTIVITY_TIMEOUT = 2
ACTIVITY_DEPTH = 8
# ACTIVITY_TIMEOUT and the runtime probe timeouts bound each socket read, not the whole request: a server that trickles
# bytes can exceed them, and the shared deadline below too: it only shortens or skips reads that have not started yet.
# One time budget for all activity probes of one status read, shared by every project (not per project). The web
# client aborts a status request after 15 s (web/src/api/client.ts TIMEOUT_MS), and the rest of the read also takes time.
STATUS_PROBE_SECONDS = 8


class _ActivityUnknown(Exception):
    """The runtime could not answer within the probe's bounds."""


def _runtime_get(url: str, password: str, path: str, budget: list, deadline: float | None = None) -> dict:
    """One read-only GET whose `data` is an object (a single session or the active map). Raises _ActivityUnknown
    otherwise. List reads use _runtime_list, which shares the same bounded core."""
    data = _runtime_core(url, password, path, budget, deadline)
    if not isinstance(data, dict):
        raise _ActivityUnknown('unexpected answer')
    return data


def _runtime_list(url: str, password: str, path: str, budget: list, deadline: float | None = None) -> list:
    """One read-only GET whose `data` is a list (child rows, message pages). Raises _ActivityUnknown otherwise."""
    data = _runtime_core(url, password, path, budget, deadline)
    if not isinstance(data, list):
        raise _ActivityUnknown('unexpected list')
    return data


def _runtime_core(url: str, password: str, path: str, budget: list, deadline: float | None = None):
    """The bounded loopback GET both reads share: request budget, per-request and shared deadline, no proxy, a 1 MiB
    read cap, and no retry. Returns the reply's `data` of any JSON type. Any failure raises _ActivityUnknown."""
    if budget[0] <= 0:
        raise _ActivityUnknown('request budget exhausted')
    timeout = ACTIVITY_TIMEOUT
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _ActivityUnknown('status read deadline reached')
        timeout = min(timeout, remaining)
    budget[0] -= 1
    request = urllib.request.Request(url + path, method='GET', headers={
        'Authorization': 'Basic ' + base64.b64encode(f'opencode:{password}'.encode('utf-8')).decode('ascii')})
    # An empty ProxyHandler: loopback must never be routed through an HTTP proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            doc = json.loads(response.read(1024 * 1024).decode('utf-8'))
    # HTTPException (IncompleteRead, BadStatusLine) is not an OSError: a runtime killed mid-answer raises it.
    except (urllib.error.URLError, OSError, TimeoutError, ValueError, UnicodeDecodeError, RecursionError,
            http.client.HTTPException) as exc:
        raise _ActivityUnknown(exc.__class__.__name__) from None
    if not isinstance(doc, dict) or 'data' not in doc:
        raise _ActivityUnknown('unexpected answer')
    return doc['data']


def session_active(marker: dict, root: Path, deadline: float | None = None) -> bool | None:
    """Whether the runtime confirms the marker's session is active: True, False, or None (not confirmed).

    Read-only. True when `/api/session/active` lists the marker's session or one of its descendants (followed through
    `parentID`). False only when every listed session's ancestry was read and none belongs to the marker's tree. None for
    everything else: no session id, no live managed server, or a lookup that failed or ran out of budget or time before
    the marker's session was confirmed. A failed lookup on an unrelated chain does not hide a confirmed match on another.
    `deadline` is an absolute `time.monotonic()` instant shared by every probe of one status read. Never signals a process.
    """
    import managed_runtime
    session_id = marker.get('session_id')
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        url, password = managed_runtime.live_endpoint(Path(root))
    except Exception:
        return None
    budget = [ACTIVITY_REQUESTS]
    try:
        active = _runtime_get(url, password, '/api/session/active', budget, deadline)
    except _ActivityUnknown:
        return None
    if session_id in active:
        return True
    # One visited set for the whole walk: sessions shared by several listed roots (or foreign children of one root)
    # are fetched once, so they do not spend the request budget again.
    visited: set[str] = set()
    failed = False
    for start in active:
        current = start
        for _ in range(ACTIVITY_DEPTH):
            if current == session_id:
                return True
            if current in visited:
                break
            visited.add(current)
            try:
                parent = _runtime_get(url, password, f'/api/session/{quote(current, safe="")}', budget, deadline).get('parentID')
            except _ActivityUnknown:
                failed = True  # this chain cannot be read further; other chains may still confirm the marker
                break
            if not isinstance(parent, str) or not parent:
                break
            current = parent
        else:
            failed = True  # deeper than the walk goes: unknown for this chain, not a proof of absence
    return None if failed else False


def guard_liveness(marker: dict) -> str:
    """Read-only mirror of the wrapper's previous_guard_alive: 'live', 'not running' or 'unknown'.

    Same checks in the same order: pid, then boot_id, then the guard's own command line in /proc. Never signals.
    """
    pid = marker.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return 'unknown'
    marker_boot = marker.get('boot_id')
    try:
        this_boot = BOOT_ID_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        this_boot = None
    if marker_boot and this_boot is None:
        return 'unknown'  # the boot cannot be compared, so the pid may belong to an earlier boot
    if marker_boot and marker_boot != this_boot:
        return 'not running'  # a guard from an earlier boot is not running now
    try:
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes()
    except FileNotFoundError:
        return 'not running'
    except OSError:
        return 'unknown'
    return 'live' if GUARD_PROCESS_MARK in cmdline.replace(b'\0', b' ') else 'not running'


def _legacy_child_evidence(marker: dict, proc: Path = Path('/proc')) -> tuple[str, int | None]:
    """(verdict, pid): 'live' when a local process has an argv element equal to the marker's session id or title.

    The pid is the process that decided a 'live' or 'unknown' verdict, or None when the scan itself could not run.

    A v1.1.x guard starts `opencode run --session <id> --title <title>` as an ordinary child (the session id is always
    its own argv element; `--session=` is refused). A guard killed with SIGKILL leaves that child running, and
    guard_liveness, which checks only the guard pid, says 'not running'. This read-only /proc scan catches the local
    child. It matches both the recorded session id and the recorded title, since a fresh start knows only the title.
    It never signals. It does NOT prove the session stopped: the v1.1.x sessions run in the shared personal OpenCode
    service (/api/session/active), which may keep working on the checkout with no local process at all, so only the
    operator's explicit --retire-legacy-sessions confirms that. A process that has exited is skipped. An entry that
    cannot be read is skipped only when /proc/<pid> belongs to another uid; otherwise it is 'unknown' (fail closed).
    Personal OpenCode is never contacted.
    """
    needles = {str(v) for v in (marker.get('session_id'), marker.get('title')) if v}
    if not needles:
        return 'unknown', None  # nothing to match: the child cannot be ruled out
    me = os.getpid()
    try:
        # os.listdir order is not guaranteed: scan in ascending pid order so the reported pid is the same on every filesystem.
        pids = sorted(int(entry) for entry in os.listdir(proc) if entry.isdigit())
    except OSError:
        return 'unknown', None
    for pid in pids:
        if pid == me:
            continue
        entry = str(pid)
        try:
            raw = (proc / entry / 'cmdline').read_bytes()
        except FileNotFoundError:
            continue  # exited between the listing and the read
        except ProcessLookupError:
            continue  # the process exited (ESRCH) between the listing and the read
        except PermissionError:
            owner = _proc_owner(proc / entry)
            if owner == 'gone':
                continue  # exited between the read and the owner check
            if owner is not None and owner != os.getuid():
                continue  # a process of another user (hidepid): not our child, so not ours to rule out
            return 'unknown', pid  # our own uid, or an owner that cannot be read: fail closed
        except OSError:
            return 'unknown', pid
        # A complete argv element: the NUL-separated fields of the command line, never a substring of one of them.
        argv = {field.decode('utf-8', 'surrogateescape') for field in raw.split(b'\0')}
        if needles & argv:
            return 'live', pid
    return 'not running', None


def _guard_cause(marker: dict, verdict: str) -> str:
    """G3: the reason a guard verdict is not 'not running', for the operator's log line."""
    if verdict == 'not running':
        return ''
    pid = marker.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        # N4: the marker records no guard pid, so guard_liveness cannot check one. Say that, not 'pid None'.
        return 'its marker records no guard pid, so the guard cannot be checked'
    if verdict == 'live':
        return f'its guard pid {pid} is running'
    return f'its guard pid {pid} cannot be checked (boot id or /proc unreadable)'


def _child_cause(marker: dict, verdict: str, pid: int | None, proc: Path = Path('/proc')) -> str:
    """G3: the reason a local child scan is not 'not running', naming the pid and what matched it. Read-only."""
    if verdict == 'live':
        argv = _argv_of(pid, proc) if pid is not None else set()
        kinds = [k for k, v in (('session id', marker.get('session_id')), ('title', marker.get('title')))
                 if v and str(v) in argv]
        return (f'a local process (pid {pid}) names its {" and ".join(kinds) or "session"}; '
                f'its guard pid {marker.get("pid")} is not running')
    if pid is None:  # the scan itself could not run: /proc unreadable, or no session id or title recorded
        return (f'the local process scan could not run (/proc unreadable, or no session id or title recorded); '
                f'its guard pid {marker.get("pid")} is not running')
    return f'the /proc entry of pid {pid} cannot be read; its guard pid {marker.get("pid")} is not running'


def _argv_of(pid: int, proc: Path = Path('/proc')) -> set[str]:
    """The argv elements of one process, or an empty set when unreadable. Read-only."""
    try:
        return {f.decode('utf-8', 'surrogateescape') for f in (proc / str(pid) / 'cmdline').read_bytes().split(b'\0')}
    except OSError:
        return set()


def _proc_owner(entry: Path):
    """The uid owning /proc/<pid>; 'gone' when the process has exited; None when the owner cannot be read."""
    try:
        return entry.stat().st_uid
    except FileNotFoundError:
        return 'gone'
    except ProcessLookupError:
        return 'gone'
    except OSError:
        return None


# Runtime session evidence of a pending marker. It lives here, with session_active and the bounded
# _runtime_get it shares: only lifecycle modules may import a lifecycle part, and the read-only runtime probes belong
# together. It never writes, never signals a process and never raises. Until the root is confirmed active a
# failed or over-budget read is None; after that it keeps the root session with no finer work.
# Runtime shapes: GET /api/session/active -> {data: {id: {status}}}; GET /api/session?parentID=<id>&limit=N -> child rows
# with parentID and agent; GET /api/session/<id>/message?order=desc&limit=N -> newest-first messages whose `content`
# tool parts carry name and state {status, input}. A shell tool is a name containing "bash" or "shell".
MESSAGE_PAGE = 5  # small: 20 messages with tool output can exceed the 1 MiB read cap of _runtime_core
CHILD_PAGE = 50
_SHELL_TOOL_WORDS = ("bash", "shell")
# A test runner is the command's own program: the first words of a command, optionally behind `cd <dir> &&` or an
# environment assignment. A word such as "pytest" inside `echo pytest` or `grep unittest` is not a test run.
_PREFIX = r"^(?:cd\s+\S+\s*(?:&&|;)\s*)?(?:[A-Z_][A-Z0-9_]*=\S*\s+)*(?:timeout\s+\S+\s+)?"
# A program may be given by a path (for example .venv/bin/pytest); `\b` keeps pytest-config from matching pytest.
_PROGRAM = r"(?:\S*/)?"
_TEST_RUNNER = re.compile(
    _PREFIX + r"(?:"
    + _PROGRAM + r"pytest(?![\w-])|"
    r"python3?\s+-m\s+(?:unittest|pytest)\b|"
    r"npm\s+(?:test|run\s+test)\b|(?:npx\s+)?vitest\b|"
    r"mise\s+run\s+(?:test|ci)\b|"
    r"bash\s+(?:\S*/)?offline-tests\.sh\b|"
    r"go\s+test\b|cargo\s+test\b|make\s+test\b"
    r")"
)


class Evidence:
    """One verdict from the runtime. ``code`` is None when the root is confirmed but shows no finer work: the phase
    decides. ``reason`` names the agent or the test run. ``session_id`` is the confirmed session the verdict came from."""

    def __init__(self, code: str | None, reason: str | None, session_id: str):
        self.code = code
        self.reason = reason
        self.session_id = session_id


def is_test_run(command: str) -> bool:
    """True when a shell command is, by its own program, a test run. Anything else is not claimed as one."""
    return bool(_TEST_RUNNER.match((command or "").strip()))


def _rows(data: list) -> list[dict]:
    return [row for row in data if isinstance(row, dict)]


def _children(url: str, password: str, root: str, budget: list, deadline: float | None) -> list[dict]:
    """The direct children of ``root``, from the parentID list, one bounded page. A row that does not name ``root``
    as its parent is refused, as the probe does."""
    path = f"/api/session?parentID={quote(root, safe='')}&limit={CHILD_PAGE}"
    rows = _rows(_runtime_list(url, password, path, budget, deadline))
    children = []
    for row in rows:
        if not isinstance(row.get("id"), str) or not row["id"] or row.get("parentID") != root:
            raise _ActivityUnknown("invalid child session")
        children.append(row)
    return children


def _messages(url: str, password: str, session_id: str, budget: list, deadline: float | None) -> list[dict]:
    path = f"/api/session/{quote(session_id, safe='')}/message?order=desc&limit={MESSAGE_PAGE}"
    return _rows(_runtime_list(url, password, path, budget, deadline))


def _running_shell_command(messages: list[dict]) -> str | None:
    """The command of the newest running shell tool part, or None. Only a running part counts; a finished one is not
    work in progress."""
    for message in messages:
        parts = message.get("content") if isinstance(message.get("content"), list) else []
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "tool":
                continue
            name = part.get("name") if isinstance(part.get("name"), str) else ""
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            if state.get("status") != "running":
                continue
            if not any(word in name.lower() for word in _SHELL_TOOL_WORDS):
                continue
            tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
            command = tool_input.get("command")
            return command if isinstance(command, str) else ""
    return None


def task_session(marker: dict, root: Path, *, deadline: float | None = None) -> Evidence | None:
    """The runtime-confirmed session evidence of a pending marker, or None.

    None means: no marker session, no live endpoint, or the root is not confirmed active (including a failed or
    over-budget read of that). The caller then keeps the checkpoint phase, with evidence 'state' or 'worker', never a guess.
    """
    import managed_runtime
    session_id = marker.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        url, password = managed_runtime.live_endpoint(Path(root))
    except Exception:
        return None
    budget = [ACTIVITY_REQUESTS]
    try:
        active = _runtime_get(url, password, "/api/session/active", budget, deadline)
    except _ActivityUnknown:
        return None  # a failed or over-budget read confirms nothing
    if session_id not in active:
        return None  # not confirmed active: never inferred from the marker alone
    try:
        children = _children(url, password, session_id, budget, deadline)
        # Only an active child is work in progress. A finished child session is not shown as running.
        running = [child for child in children if child["id"] in active]
        oracle = next((c["id"] for c in running if c.get("agent") == "oracle"), None)
        if oracle is not None:
            return Evidence("task_oracle_review", "an oracle review session is running", oracle)
        agents = [c for c in running if isinstance(c.get("agent"), str) and c.get("agent")]
        if agents:
            return Evidence("task_delegated", f"a {agents[0]['agent']} subagent is running", agents[0]["id"])
    except _ActivityUnknown:
        # The root is confirmed active; only its child read failed, so no finer work is claimed.
        return Evidence(None, None, session_id)
    try:
        messages = _messages(url, password, session_id, budget, deadline)
    except _ActivityUnknown:
        # The root is confirmed active; only its message read failed, so no finer work is claimed.
        return Evidence(None, None, session_id)
    command = _running_shell_command(messages)
    if command is not None and is_test_run(command):
        return Evidence("task_local_tests", "a running shell command is a test run", session_id)
    # The confirmed root shows no finer work: the phase decides, and the session is confirmed active.
    return Evidence(None, None, session_id)
