"""Stall detection of the owned task (issue #349): a progress mark, window bookkeeping and the safe response.

A pass that succeeds without progress must not postpone assessment forever. The mark is a hash of what the task waits
on: the effective phase, the PR number, head SHA, draft/state/merged, and for code and repair the branch, HEAD and
dirty flag. A mark not seen before is progress and resets the window and the stalled-window count. A mark seen before
is not progress. When a window (``controller_gates.CI_WAIT_ASSESS_SECONDS``) expires with no new mark, one stalled
window is counted, unless the wait is legitimate: an unfinished run for the exact merged commit, or a CI-wait verdict of
``legitimate``. After ``MAX_STALLED_WINDOWS`` the task is blocked: it is parked when the checkout allows it, otherwise
its ownership is kept and the blocker is named in a warning.

Progress is stored with the owned task, so a restart keeps the window. A poll makes no GitHub call: the PR is the one the
pass already read. The postmerge run check happens only when a window expires.
"""

from __future__ import annotations

import hashlib
import json
import time

import controller_base
import controller_gates
import controller_github
import controller_tasks

WINDOW_SECONDS = controller_gates.CI_WAIT_ASSESS_SECONDS
MAX_STALLED_WINDOWS = 3
HISTORY_LIMIT = 32
LOCAL_PHASES = ("code", "repair")  # paid phases: a blocked one waits a long retry; the others keep polling if kept
AI_FREE_PHASES = (
    "merge",
    "postmerge",
)  # they go on under a quota block or unassigned roles, so those do not pause them


def _effective_phase(checkpoint: dict) -> str:
    """The phase the task waits in: a CI-wait assessment is the ci phase, though it is stored as code."""
    phase = checkpoint.get("phase", "code")
    if phase == "code" and checkpoint.get("ci_assessing"):
        return "ci"
    return phase


def progress_mark(checkpoint: dict, pr: dict | None, local: list | None) -> str:
    """Hash of the effective phase, the PR and (code and repair) the checkout state."""
    phase = _effective_phase(checkpoint)
    pr = pr or {}
    parts = [
        phase,
        pr.get("number"),
        (pr.get("head") or {}).get("sha"),
        bool(pr.get("draft")),
        pr.get("state"),
        bool(pr.get("merged_at")),
        local,
    ]
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


class Progress:
    """Records each owned pass and acts on an unchanged, expired window."""

    def __init__(self, state, checkout, tasks, execution):
        self.state = state
        self.checkout = checkout
        self.tasks = tasks
        self.execution = execution
        self.last_error = ""  # the error of the pass that just raised, named in the blocker

    def _local(self, checkpoint: dict, pr: dict | None) -> list | None:
        """Unpushed or dirty checkout state for code and repair; None when there is none or it is unreadable."""
        if checkpoint.get("phase") not in LOCAL_PHASES:
            return None
        try:
            branch, dirty = self.checkout.checkout_state()
            head = self.checkout.checkout_head()
        except controller_base.ControllerError:
            return None
        # A clean base checkout, or a clean checkout of the pushed PR head, adds nothing to the PR facts. So the mark
        # is the same before and after a hand-off returns the checkout to the base branch.
        if not dirty and (branch == self.state.base_branch or head == ((pr or {}).get("head") or {}).get("sha")):
            return None
        return [branch, dirty, head]

    def _legitimate(self, checkpoint: dict, pr: dict | None) -> bool:
        """A wait working as designed: an unfinished run for the exact merged commit, or a legitimate CI-wait verdict."""
        if self.last_error:
            return False  # a raising pass is no working wait, and the read below may be the one that raises
        phase = _effective_phase(checkpoint)
        if phase == "postmerge":
            sha = checkpoint.get("merge_commit") or (pr or {}).get("merge_commit_sha")
            return (
                bool(sha)
                and controller_github.main_ci_verdict(self.state.repo, str(sha), self.state.required_workflow)
                == "pending"
            )
        if phase == "ci":
            # ci_assess_after is one window after the last assessment; a verdict older than two windows is stale.
            if time.time() >= float(checkpoint.get("ci_assess_after") or 0) + WINDOW_SECONDS:
                return False
            last = str(checkpoint.get("ci_wait_findings") or "").rsplit(" | ", 1)[-1]
            parts = last.split(" ", 1)
            return len(parts) == 2 and parts[1].startswith("legitimate:")
        return False

    def _save(self, since: float, history: list[str], stalls: int) -> None:
        with self.state.db.write() as tx:
            tx.save_progress(self.state.name, since, json.dumps(history[-HISTORY_LIMIT:]), stalls)

    def restart_window(self) -> None:
        """Start a fresh window now, keeping the stalled count and the seen marks (an intentional pause or wait)."""
        _, history_json, stalls = self.state.db.load_progress(self.state.name)
        self._save(time.time(), json.loads(history_json) if history_json else [], int(stalls or 0))

    def observe(self, checkpoint: dict, pr: dict | None) -> str:
        """Record one pass and return its verdict: progress, waiting, legitimate, stalled or blocked. Never acts.

        The window runs from the last NEW mark only: a seen mark, even a different one, is not progress and never
        restarts the window. ``since`` is therefore the time of the most recent new mark (or restart).
        """
        now = time.time()
        mark = progress_mark(checkpoint, pr, self._local(checkpoint, pr))
        since, history_json, stalls = self.state.db.load_progress(self.state.name)
        history = json.loads(history_json) if history_json else []
        stalls = int(stalls or 0)
        if mark not in history:
            self._save(now, history + [mark], 0)
            return "progress"
        if since is None:
            self._save(now, history, stalls)
            return "waiting"
        if now - float(since) < WINDOW_SECONDS:
            return "waiting"
        if self._legitimate(checkpoint, pr):
            self._save(now, history, 0)
            return "legitimate"
        # One stalled window per evaluation; the window restarts with the count.
        stalls += 1
        self._save(now, history, stalls)
        return "blocked" if stalls >= MAX_STALLED_WINDOWS else "stalled"

    @staticmethod
    def _protected(checkpoint: dict, pr: dict | None) -> bool:
        """An external gate: GitHub branch protection (a review or rule) holds the merge."""
        return (
            checkpoint.get("phase") == "merge"
            and (pr or {}).get("state") == "open"
            and controller_github.mergeable_state(pr or {}) == "blocked"
        )

    def _blocker(self, checkpoint: dict, pr: dict | None) -> str:
        if checkpoint.get("phase") == "postmerge" and not self.last_error:
            sha = str(checkpoint.get("merge_commit") or (pr or {}).get("merge_commit_sha") or "")
            return (
                f"required workflow {self.state.required_workflow} has no push run for merged commit {sha[:12]} "
                "(missing, not unfinished)"
            )
        head = str(((pr or {}).get("head") or {}).get("sha") or "")
        if self._protected(checkpoint, pr):
            return (
                f"GitHub branch protection blocks the merge of PR #{(pr or {}).get('number')} at head {head[:12]} "
                "(a required review or rule is not satisfied)"
            )
        number = (pr or {}).get("number") or checkpoint.get("pr_number")
        text = f"phase {checkpoint.get('phase')} made no progress"
        if number:
            text += f" on PR #{number}" + (f" at head {head[:12]}" if head else "")
        if self.last_error:
            text += f"; last pass error {self.last_error}"
        return text

    def _park(self, kind: str, number: int, key: str, checkpoint: dict, reason: str, pr: dict | None) -> bool:
        """Hand the owned task off with retry backoff when the checkout allows it. False keeps ownership."""
        pr_head = str(((pr or {}).get("head") or {}).get("sha") or "")
        if not self.tasks.hand_off_checkout(key, checkpoint, label="stall-parked", pr_head=pr_head):
            return False
        # The parked checkpoint restores as a plain resume: no agent completion. A CI-wait assessment is parked as the
        # ci phase with its wait state and no assessment feedback, so restore never runs a paid code pass for it.
        protected = self._protected(checkpoint, pr)
        controller_tasks.clear_agent_completion(checkpoint)
        if _effective_phase(checkpoint) == "ci":
            checkpoint.update(phase="ci", retry_same_task=True)
            checkpoint.pop("review_feedback", None)
        checkpoint.pop("ci_assessing", None)
        self.state.save_checkpoint(checkpoint)
        failures = min(8, int(self.state.retry_map().get(key, {}).get("failures", 0)) + 1)
        delay = min(
            int(self.state.global_cfg.get("retry_max_seconds", 14400)),
            WINDOW_SECONDS if protected else max(WINDOW_SECONDS, 120 * 2 ** (failures - 1)),
        )
        with self.state.db.write() as tx:
            tx.park_task(self.state.name)
            tx.set_retry(
                self.state.name, kind, number, failures=failures, until=time.time() + delay, reason=reason[:500]
            )
        self.state.notice(
            f"stall-parked:{key}",
            f"{key} parked after a stall: {reason}; it resumes when its retry is due",
            warning=True,
        )
        return True

    def watch(self, kind: str, number: int, checkpoint: dict, pr: dict | None) -> bool:
        """Assess after a pass and act on a blocked task: park it, or keep ownership and name the blocker.

        True when the task was parked, so the owned slot is free for other work.

        A block is never terminal: each due retry runs one more pass before the task is assessed again.
        """
        if self.state.stop.is_set():
            return False
        key = f"{kind}:{number}"
        entry = self.state.retry_map().get(key, {})
        agent_paused = _effective_phase(checkpoint) not in AI_FREE_PHASES and (
            self.state.quota_blocked()
            or self.state.roles_unassigned_reason()
            or self.tasks.standard_unavailable(kind, number)
        )
        intentional = agent_paused or (entry.get("deferred") and float(entry.get("until", 0)) > time.time())
        if intentional:
            self.restart_window()  # an intentional wait is not a stall: the window restarts, the stalled count is kept
            return False
        verdict = self.observe(checkpoint, pr)
        if verdict in ("progress", "waiting", "legitimate"):
            return False
        reason = self._blocker(checkpoint, pr)
        if verdict == "stalled":
            self.state.notice(f"stalled:{key}", f"{key} stalled: {reason}; reassessing next window", warning=True)
            return False
        blocked = f"{reason}, {MAX_STALLED_WINDOWS} stalled windows"
        if not (checkpoint.get("repairing") or self.tasks.is_bootstrap(kind, number)) and self._park(
            kind, number, key, checkpoint, blocked, pr
        ):
            return True
        # A settled marker kept with ownership holds its completed pass: retries never re-run it.
        hold = self.state.has_marker() and self.execution.settled_pending()
        if _effective_phase(checkpoint) in LOCAL_PHASES:
            # Paid work (code, repair) waits a long retry before its next pass; ownership is kept.
            self.state.retry(key, f"stall blocked: {blocked}", min_seconds=WINDOW_SECONDS, hold_settled=hold)
            self.state.notice(
                f"blocked:{key}",
                f"{key} blocked after {MAX_STALLED_WINDOWS} stalled windows: {reason}; "
                "ownership kept, the next pass waits for the retry",
                warning=True,
            )
            return False
        # A deterministic wait (ci, merge, postmerge) keeps polling: no paid run, and the run may still appear.
        if hold:
            self.state.retry(key, f"stall blocked: {blocked}", min_seconds=WINDOW_SECONDS, hold_settled=True)
        self.state.notice(
            f"blocked:{key}",
            f"{key} blocked after {MAX_STALLED_WINDOWS} stalled windows: {reason}; ownership kept, polling continues",
            warning=True,
        )
        return False
