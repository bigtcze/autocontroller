"""The lifecycle of an owned task: start, defer, restore, migrate and complete."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone

import bootstrap_policy as bootstrap
import controller_base
import controller_github

CI_WAIT_KEYS = ("ci_wait_sha", "ci_wait_since", "ci_assess_after", "ci_assessing", "ci_wait_findings")


def remember_agent_completion(checkpoint: dict, phase: str):
    """Persist that a phase's agent pass completed, so a throttled GitHub read resumes without relaunching it."""
    checkpoint["agent_completed_phase"] = phase


def clear_agent_completion(checkpoint: dict):
    """Drop the throttle-retry marker when normal phase evidence requires same-root reconciliation."""
    checkpoint.pop("agent_completed_phase", None)


def holds_red_main(checkpoint: dict) -> bool:
    """Main CI failed and this task owns its repair: before the repair PR (phase repair) and after it (repairing)."""
    return bool(checkpoint.get("repairing")) or checkpoint.get("phase") == "repair"


class Tasks:
    """Changes of the owned task: start, defer, restore, migrate and complete."""
    LEGACY_RELEASE_PHASES = ("release-approval", "release-publish", "release-verify")

    def __init__(self,state,checkout,execution,gates):
        self.state=state
        self.checkout=checkout
        self.execution=execution
        self.gates=gates

    def hand_off_checkout(self, key: str, checkpoint: dict, *, label: str = "deferred", pr_head: str = "") -> bool:
        """True when the owned task's checkout may be released for a parked hand-off (issue #185, issue #349).

        Never while the task holds a red-main repair, for a dirty, detached or unpushed checkout, or a marker that is not settled. A settled
        marker must release first. The checkout is cleaned up only when every check passes. ``label`` names the
        hand-off in the notice when the cleanup fails. ``pr_head`` is the task's PR head SHA when one exists: after a
        squash merge the remote branch is deleted, so the upstream is gone; a checkout whose HEAD is exactly that
        pushed head has no unpushed work (issue #349, #103).
        """
        branch, dirty = self.checkout.checkout_state()
        head = self.checkout.checkout_head() if pr_head else None
        pushed = bool(pr_head) and head == pr_head
        safe = (not holds_red_main(checkpoint) and not dirty and bool(branch)
                and (pushed or not self.checkout.unpushed_work())
                and not (self.state.has_marker() and not self.execution.settled_pending()))
        if safe and self.execution.settled_pending():
            safe = self.execution.release_settled()
        if safe:
            try:
                self.checkout.cleanup_checkout()
            except controller_base.ControllerError as exc:
                self.state.notice(f"task-deferred-keep:{key}", f"{key} {label}; checkout not handed off: {str(exc)[:200]}")
                safe = False
        return safe

    def defer_task(self, key: str, checkpoint: dict, deferral: tuple[float | None, str]) -> None:
        """Park a task for a reported external dependency (issue #185).

        The system comment is posted first: a GitHub failure raises, keeps the checkpoint and retries the same
        deterministic step without a paid run. The task is handed off only when that is safe; otherwise its
        checkpoint stays owned and the retry entry alone blocks AI until the deadline.
        """
        until, reason = deferral
        old = self.state.retry_map().get(key, {})
        if old.get("deferred") and float(old.get("until", 0)) > time.time():
            return  # already deferred and not yet due: the settled text is the same, so no second comment or hand-off
        when = (f"at {datetime.fromtimestamp(until, timezone.utc):%Y-%m-%dT%H:%MZ}" if until is not None
                else "time is unknown: the controller re-checks with periodic backoff")
        body = "\n".join([
            "<!-- autocontroller:task-deferred -->",
            "AutoController deferred this task: an external dependency is blocking progress, so the agent run ended "
            "and the task is parked until it can resume.",
            "",
            f"Reason: `{reason.replace('`', '')}`",
            f"Work resumes {when}.",
        ])
        # The Issue, or the Renovate PR itself: both are addressed by ``number``.
        controller_github.gh_json("api","--method","POST",f"repos/{self.state.repo}/issues/{int(checkpoint['number'])}/comments","-f",f"body={body}")
        self.state.notice(f"task-deferred:{key}", f"{key} deferred for an external dependency; work resumes {when}", warning=False)
        retry_kwargs = dict(until=until, deferred=True, reason=f"deferred: {reason}")
        safe = self.hand_off_checkout(key, checkpoint)
        if not safe:
            # Keep ownership (repair obligation, marker or dirty/unpushed work); the retry still blocks AI until due.
            clear_agent_completion(checkpoint)
            checkpoint.pop("ci_assessing", None)
            self.state.save_checkpoint(checkpoint)
            # hold_settled: a kept settled marker must not re-enter _cycle (and its GitHub reads) every interval.
            self.state.retry(key, **retry_kwargs, hold_settled=True)
            return
        self.state.retry(key, **retry_kwargs, finish_outcome="deferred")

    def migrate_legacy_release(self, checkpoint: dict | None) -> dict | None:
        """Drop pre-upgrade release checkpoints that never pushed a tag; refuse one that may have.

        A `maintenance` checkpoint, or a manual issue checkpoint in `release-approval` or `release-publish`, never
        pushed a tag. The activation import (storage.import_legacy) already drops these before the worker sees them,
        and reports each drop in the import summary's notes. This method is the worker's backstop for a checkpoint
        that reaches it anyway: it drops it with a worker notice and clears its retry key. A `release-verify`
        checkpoint may have pushed a tag, so the import holds it (legacy_hold_reason) and this method refuses it:
        the worker stops until someone inspects GitHub manually.
        """
        if not checkpoint:
            return checkpoint
        kind = checkpoint.get("kind")
        phase = checkpoint.get("phase")
        # The importer holds a legacy release-verify checkpoint (a tag may exist) with legacy_hold_reason.
        held = bool(checkpoint.get("legacy_hold_reason"))
        if not held and kind != "maintenance" and phase not in self.LEGACY_RELEASE_PHASES:
            return checkpoint
        if held or phase == "release-verify":
            raise controller_base.ControllerError(
                f"{self.state.name}: legacy release checkpoint in release-verify for {kind} "
                f"{checkpoint.get('number')}; a tag may already exist. Inspect the repository and "
                "release manually. The unfinished task is recorded in controller.db; `autocontroller status` shows "
                "its phase from the database.")
        self.state.notice(f"legacy-release:{kind}:{checkpoint.get('number')}",
                    f"dropping legacy release checkpoint {kind}:{checkpoint.get('number')} in phase {phase}; no tag was pushed")
        self.state.finish_checkpoint("legacy-release-dropped",retry_key=f"{kind}:{checkpoint.get('number')}")
        return None

    def migrate_legacy_review(self, checkpoint: dict | None) -> dict | None:
        """Resume pre-upgrade review checkpoints with agent-led review.

        Never trust a former standalone review as equivalent to the new
        orchestrator's internal review. A pending wrapper session may still be
        the *old reviewer*: drain it first, then run a fresh coding session.
        Preserve all other task/release state and unrelated retry entries.
        """
        checkpoint=self.migrate_legacy_release(checkpoint)
        if not checkpoint or checkpoint.get("phase") != "review":
            return checkpoint
        cp=dict(checkpoint)
        cp["phase"]="code"
        cp["retry_same_task"]=True
        cp["legacy_review_resume"]=self.state.has_marker()
        old_feedback=str(cp.get("review_feedback") or "").strip()
        note=("Migrated from the former standalone review stage. Reconcile the "
              "current PR and any previous reviewer findings in its history/"
              "session logs. Perform a fresh independent `oracle` review first, then complete required local "
              "verification, inside the main orchestrator workflow, resolving real blockers "
              "through `fixer` before returning.")
        cp["review_feedback"]=(old_feedback+"\n"+note).strip()[-6000:]
        self.state.save_checkpoint(cp)
        key=f"{cp['kind']}:{cp['number']}"
        retry=self.state.retry_map().get(key) or {}
        if str(retry.get("reason","")).startswith("Independent review"):
            self.state.clear_retry(key)
        self.state.notice("migrated-review:"+key,
                    f"legacy review checkpoint {key} -> agent-led code/review",
                    warning=False)
        return cp

    def restore_parked(self):
        """Promote one parked task (imported, or stall-parked and due) once the checkout is neutral and nothing owns it.

        Mirrors the removed migrate_legacy_blockers gating: no owned checkpoint, no pending marker, neutral checkout.
        The promotion and its ``legacy_restored`` flag are one transaction; the restored task is checked against GitHub
        before any agent pass (see _cycle). Parked subjects stay excluded from selection until then.
        """
        if self.state.load_checkpoint() or self.state.has_marker() or not self.state.db.parked_subjects(self.state.name):
            return None
        if not self.checkout.checkout_neutral():
            return None
        head = self.state.db.parked_head(self.state.name)
        if head is None:
            return None  # no legacy row, and no stall row whose retry is due
        with self.state.db.write() as tx:
            promoted = tx.promote_parked(self.state.name, head[0], head[1])
            if promoted is None:
                return None
            promoted.pop("revision", None)  # read-only in the checkpoint dict, rejected by tx.save_checkpoint
            stall = head[2] is not None
            if not stall:
                tx.save_checkpoint(self.state.name, {**promoted, "legacy_restored": True})
            else:
                tx.save_checkpoint(self.state.name, promoted)
        key = f"{promoted['kind']}:{promoted['number']}"
        if stall:
            self.state.notice(f"stall-restored:{key}", f"{key}: parked after a stall; its retry is due, resuming",
                              warning=False)
            return promoted
        self.state.notice(f"legacy-hold:{key}", f"{key}: legacy blocker hold reconciled into unified recovery", warning=False)
        return promoted

    def is_bootstrap(self, kind, number):
        return bool(self.state.bootstrap_issue and kind == "issue" and number == self.state.bootstrap_issue
                    and not self.bootstrap_is_complete())

    def bootstrap_is_complete(self):
        if not self.state.bootstrap_issue: return True
        runtime=self.state.db.load_runtime(self.state.name)
        # A completed bootstrap stays complete whatever standard version applies now (issue #129): the recorded version
        # is history, and later versions arrive as upgrade Issues.
        return (runtime.get("bootstrap_issue") == self.state.bootstrap_issue and
                bool(re.fullmatch(r"[a-fA-F0-9]{40}",str(runtime.get("bootstrap_commit") or ""))))

    def standard_target(self, kind, number) -> str | None:
        """The standard version this task must deliver: the bootstrap, or the recorded upgrade Issue. Otherwise None."""
        if self.is_bootstrap(kind,number):
            return self.state.standard_version
        if kind != "issue":
            return None
        runtime=self.state.db.load_runtime(self.state.name)
        return str(runtime["standard_target"]) if runtime.get("standard_issue") == number else None

    def standard_prompt(self, kind, number) -> str:
        """The trusted packaged standard for a bootstrap or upgrade task; empty for any other task."""
        if self.is_bootstrap(kind,number):
            return bootstrap.prompt(self.state.base_branch)
        return bootstrap.upgrade_prompt(self.state.base_branch) if self.standard_target(kind,number) else ""

    def standard_errors(self, kind, number, sha: str) -> list[str]:
        """What the exact commit lacks of the standard this task must deliver; empty for any other task."""
        target=self.standard_target(kind,number)
        if target is None:
            return []
        if not re.fullmatch(r"[a-fA-F0-9]{40}",sha):
            raise controller_base.ControllerError("Golden Standard candidate has no valid SHA")
        return bootstrap.remote_errors(controller_github.gh_json,self.state.repo,sha,target,
                                       upgrade=not self.is_bootstrap(kind,number))

    def standard_unavailable(self, kind, number) -> bool:
        """An owned upgrade whose target is newer than the packaged standard (after a controller rollback).

        No agent may work on it: this controller cannot supply the text its gate demands. Finished work still goes
        through CI and merge. The task waits for a controller update.
        """
        target=self.standard_target(kind,number)
        if target is None or self.is_bootstrap(kind,number) or int(target) <= int(bootstrap.VERSION):
            return False
        self.state.notice("standard-upgrade",f"Issue #{number} upgrades to Golden Standard v{target}, but this controller "
                          f"ships v{bootstrap.VERSION}; the task waits for a controller update")
        return True

    def complete_checkpoint(self, kind: str, number: int, item: dict | None):
        self.execution.memory_gate()
        if self.standard_target(kind,number) is not None:
            # This function is called only after green merged-base CI and checkout cleanup.
            sha=str(self.state.load_checkpoint().get("merge_commit") or "")
            errors=self.standard_errors(kind,number,sha)
            if errors: raise controller_base.ControllerError("Merged commit misses the Golden Standard: "+", ".join(errors))
        if self.is_bootstrap(kind,number):
            with self.state.db.write() as tx:
                tx.set_runtime(self.state.name,{"bootstrap_issue":number,"bootstrap_version":self.state.standard_version,
                                          "bootstrap_commit":sha})
        if kind == "issue":
            if controller_github.issue_state(self.state.repo,number) != "closed":
                controller_github.command(["gh", "issue", "close", str(number), "--repo", self.state.repo,
                         "--reason", "completed"], timeout=90)
            if item is None:
                item = self.state.project.item(number)
            if item is not None and item["status"].lower() != "done":
                self.state.project.set_status(item,"Done")
        # Retry clear, recovery reset and task finish commit together (Issue §3 task-finish transition).
        self.state.finish_checkpoint("completed",retry_key=f"{kind}:{number}")
        self.state.notice(f"delivered:{kind}:{number}",
                    f"{kind} #{number} delivered: PR merged with required CI green on resulting main",
                    warning=False)

    def new_task_checkpoint(self, kind: str, number: int, url: str) -> dict:
        """A fresh task checkpoint. After a CI-wait hand-off, the same subject resumes in ci with its wait state.

        Only the newest finished row of the subject is considered, so a later task with another outcome never revives
        a stale wait. The ci phase's own gates (closed, draft, divergence, review, CI) decide everything else.
        """
        handed_off = self.state.db.load_latest_finished_checkpoint(self.state.name, kind, number)
        if handed_off.get("outcome") == "ci-wait-blocked" and handed_off.get("pr_number"):
            # Resolve the PR exactly as a fresh task would (live Issue linkage, raising on ambiguity): resume in ci only
            # when that is still the handed-off, open PR; a superseded or relinked PR starts a normal code task.
            live = self.gates.related_pr(kind, number, {"phase": "code"})
            if (not live or live.get("number") != int(handed_off["pr_number"]) or live.get("state") != "open"
                    or live.get("merged_at")):
                return {"kind": kind, "number": number, "url": url, "phase": "code", "started": time.time()}
            checkpoint = {"kind": kind, "number": number, "url": url, "phase": "ci", "started": time.time(),
                          "pr_number": int(handed_off["pr_number"]), "retry_same_task": True}
            checkpoint.update({k: handed_off[k] for k in CI_WAIT_KEYS if k in handed_off and k != "ci_assessing"})
            return checkpoint
        if handed_off.get("outcome") == "deferred":
            # The dependency's deadline has passed (the retry was due). Resume the standard workflow on the same PR/branch.
            return {"kind": kind, "number": number, "url": url, "phase": "code", "started": time.time(),
                    "review_feedback": (
                        "This task was deferred for an external dependency and is eligible again. Re-check that dependency, "
                        "then continue the standard workflow on the existing PR and branch. If the dependency is resolved and "
                        "the tree is unchanged, a new `oracle` review turn of the same tree is valid; no artificial code or PR "
                        "description change is needed. If it is still unresolved, defer again with the controller's contract line.")}
        return {"kind": kind, "number": number, "url": url, "phase": "code", "started": time.time()}
