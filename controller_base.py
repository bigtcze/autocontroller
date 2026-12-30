"""Shared base of the controller parts: the logger, common paths, the error types and private JSON files."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
from typing import Any

import github_api

LOG = logging.getLogger("autonomous-dev")
DEFAULT_HOME = Path.home()
DEFAULT_ROOT = DEFAULT_HOME / "repositories"
QUOTA_POLL_SECONDS = 60
# #338: how long a child's -SIGTERM exit waits for the controller's own stop (signal delivery ordering under systemd's
# control-group stop). A real stop sets the event at once and the wait returns early, so this bounds only a failure.
STOP_SIGNAL_GRACE_SECONDS = 2


class StallBusy(Exception):
    """Owned foreground work (issue #162): an expected, quiet reason not to recover a stall. Not a failure."""


class ControllerError(Exception):
    """A controller refusal. `public`, when given, is the authored text the web layer may show for a message that
    wraps a foreign or internal error (see management.public_text); without it the message is not shown."""

    def __init__(self, *args, public=None):
        super().__init__(*args)
        self.public = public


class GhCommandFailed(ControllerError):
    """A gh call exited non-zero. `stdout` keeps what gh printed: a GraphQL answer arrives as JSON on stdout."""

    def __init__(self, message: str, stdout: str):
        super().__init__(message)
        self.stdout = stdout


class FatalWorkerError(ControllerError):
    """Unsafe leftover execution: disable this project's worker, never re-dispatch."""


class GitHubRateLimited(github_api.RateLimited, ControllerError):
    """GitHub throttled a call. Not an AI, task or checkpoint failure: the worker waits until `until`."""


class RecoveryInterrupted(Exception):
    """Unwinds run_wrapper after an operator recovery request terminated the wrapper group.

    Not a task, AI or checkpoint failure: the caller processes the request and never applies retry, handoff or
    fresh-root handling to it.
    """


class StallRecovered(RecoveryInterrupted):
    """run_wrapper stopped a stalled model request and retired its root; the retry is already recorded by the tail."""


class RecoveryStateUpdateFailed(ControllerError):
    """The old execution was verifiably stopped, but recording the same-task resume failed. The outcome must say so."""


def json_atomic(path: Path, value: Any):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        os.chmod(tmp, 0o600)
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def json_read(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ControllerError(f"Invalid persistent state {path}: {exc}") from exc
