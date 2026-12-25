"""Guard and child process liveness evidence (pid, boot id, /proc start ticks and command line)
for the legacy retirement and for diagnostics. Read-only: it takes no lock and writes nothing."""
from __future__ import annotations

import os
from pathlib import Path


GUARD_PROCESS_MARK = b'opencode-project-safe'


BOOT_ID_FILE = Path('/proc/sys/kernel/random/boot_id')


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
