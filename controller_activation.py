"""lifecycle.lock, the drain handshake and the readiness marker of the running controller."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import time

import controller_base

# Graceful drain handshake, written by the user-invoked updater (request) and the main loop (ready).
DRAIN_REQUEST = "drain.request"
DRAIN_READY = "drain.ready"
# Startup readiness marker, bound to this process (pid + start ticks). Published only after Engram and
# every enabled worker initialized; removed on shutdown. Read by lifecycle_service.controller_ready.
CONTROLLER_READY = "ready.json"
LIFECYCLE_LOCK_NAME = "lifecycle.lock"
# The lock of the install this controller runs from: update/rollback/remove hold it for the drain.
INSTALL_ROOT_LOCK = Path(__file__).resolve().parent / LIFECYCLE_LOCK_NAME
# How often a parked worker re-checks for the drain request to clear. Tests shorten it per worker.
PARK_POLL_SECONDS = 5.0


def lifecycle_lock_held(lock_path: Path) -> bool:
    """True only while an updater/rollback/remove holds lifecycle.lock (its flock is live).

    The probe takes a shared lock on a separate fd without blocking and releases it at once.
    A missing lock file means nobody can be holding it, so the request is stale.
    """
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True  # an exclusive holder is live
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def read_drain_request(state_home: Path, lock_path: Path | None = None) -> dict | None:
    """None: no drain requested. {"nonce": None}: unreadable request, which still drains (fail closed).

    A request is honoured only while the updater that wrote it still holds lifecycle.lock. A request
    whose lock is not held is stale (left by a crashed or killed updater): it is reported as
    {"nonce": None, "stale": True} and never parks the workers.
    """
    path = state_home / DRAIN_REQUEST
    # lexists, not exists: a dangling symlink is a request we cannot read, never an absent one.
    if not os.path.lexists(path):
        return None
    if not lifecycle_lock_held(lock_path or INSTALL_ROOT_LOCK):
        return {"nonce": None, "requested_at": 0.0, "stale": True}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        nonce = doc.get("nonce") if isinstance(doc, dict) else None
        if not isinstance(nonce, str) or not nonce:
            raise ValueError("missing nonce")
        return {"nonce": nonce, "requested_at": float(doc.get("requested_at", 0))}
    except (OSError, ValueError, TypeError):
        return {"nonce": None, "requested_at": 0.0}


def drain_requested(state_home: Path, lock_path: Path | None = None) -> bool:
    """A live drain: a request whose updater still holds lifecycle.lock (unreadable still drains)."""
    request = read_drain_request(state_home, lock_path)
    return request is not None and not request.get("stale")


def process_start_ticks(pid: int) -> int | None:
    """Field 22 (starttime) of /proc/<pid>/stat; None when unreadable. Parsed after the LAST ')' (comm may contain them)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        return int(stat[stat.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def touch_ready(state_home: Path) -> None:
    """Refresh ready.json's mtime: the controller's heartbeat. Best effort; a missing or unwritable file is not an error."""
    try:
        os.utime(state_home / CONTROLLER_READY)
    except OSError:
        pass


def sync_controller_ready(state_home: Path, workers: list, config_sha256: str | None = None) -> bool:
    """Publish ready.json once every enabled worker is initialized. Returns True when it was written.

    Reaching the main loop means Engram startup succeeded. Startup readiness only: the marker is not
    unlinked on every tick; it is removed at startup and shutdown. The empty-list case is a helper edge
    case only: validate_config rejects zero enabled projects, so main() never passes an empty list.
    config_sha256 is the digest of the config.json bytes this process loaded (web pending detection).
    """
    if not all(w.initialized.is_set() for w in workers):
        return False
    pid = os.getpid()
    controller_base.json_atomic(state_home / CONTROLLER_READY, {"schema": 1, "pid": pid, "started": process_start_ticks(pid),
                                                "at": time.time(), "config_sha256": config_sha256})
    return True


def sync_drain_ready(state_home: Path, workers: list, lock_path: Path | None = None) -> None:
    """Main-loop side: publish drain.ready only for a valid request while every worker is parked."""
    ready = state_home / DRAIN_READY
    request = read_drain_request(state_home, lock_path)
    if request is None or request.get("stale") or request["nonce"] is None or not all(w.parked.is_set() for w in workers):
        ready.unlink(missing_ok=True)
        return
    controller_base.json_atomic(ready, {"nonce": request["nonce"], "pid": os.getpid(), "at": time.time()})


class ActivationBusy(Exception):
    """lifecycle.lock is held by an updater, rollback or remove: activation waits as a candidate, never races it."""


@contextlib.contextmanager
def lifecycle_lock_exclusive(lock_path: Path):
    """Hold lifecycle.lock exclusively for one activation (non-blocking). Raises ActivationBusy when another holds it.

    The same flock the lifecycle operations take, so a rollback that has begun cannot interleave with activation,
    and an activation in progress makes the operation wait (lifecycle `operation` blocks on lifecycle.lock).
    """
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ActivationBusy("lifecycle.lock is held by an updater, rollback or remove") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
