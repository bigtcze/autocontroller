"""Checkout safety for the safe wrapper: whether the project directory is a ready Git checkout, which problem
blocks autonomous work, and which problem a controller-allowed run may repair first. Reads Git state only."""

import os
import subprocess
from pathlib import Path

import guard_api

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
# Prepended to a controller-allowed run's prompt (AUTONOMY_REPAIR_CHECKOUT=1) that starts on a repairable checkout.
REPAIR_FIRST = ("Before the task: the checkout has a problem: {problem}. Repair it first without losing any commit "
                "or work, then continue the task.\n\n")


def repo_problem():
    """Why the checkout is not a safe autonomous working state (one line for the agent), or None when it is."""
    try:
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(guard_api.ROOT), *args],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()

        if git("rev-parse", "--show-toplevel") != str(guard_api.ROOT.resolve()):
            return NOT_TOP_LEVEL

        # Before the branch check: a rebase also detaches HEAD, and the operation is the cause to resolve.
        for name, operation in GIT_OPERATIONS.items():
            path = Path(git("rev-parse", "--git-path", name))

            if not path.is_absolute():
                path = guard_api.ROOT / path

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
