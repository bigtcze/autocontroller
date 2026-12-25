#!/usr/bin/env python3
"""Standalone multi-repository OpenCode autonomous development controller.

No source code, scheduler state or controller instructions are stored in repos.
Only native GitHub Issues in a separate GitHub Project per repository are scheduled.
Python 3.11+ and the GitHub/OpenCode CLIs are the only runtime dependencies.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

# Lives alongside the controller, never inside a repository checkout.
import ai_quota
import lifecycle
import managed_runtime
import release_policy as releases
import memory as learning
import bootstrap_policy as bootstrap
import github_api
import storage
import controller_base
import controller_github
import controller_protocol
import controller_config
import controller_quota
import controller_activation
import controller_state
import controller_checkout
import controller_stall
import controller_recovery
import controller_recovery_request
import controller_execution
import controller_gates
import controller_tasks
import controller_selection
import controller_release_decision
import controller_release_facts
import controller_release_workflow
import controller_release_ticket
import controller_release_publication
import controller_release

# The interface other programs load from this file by path (onboarding.py, lifecycle_release.py, management.py).
# The controller itself calls the owning module, so patching one of these names does not change the controller.
ControllerError = controller_base.ControllerError
GitHubRateLimited = controller_base.GitHubRateLimited
json_atomic = controller_base.json_atomic
json_read = controller_base.json_read
validate_config = controller_config.validate_config
GitHubProject = controller_github.GitHubProject
command = controller_github.command
gh_api_pages = controller_github.gh_api_pages
gh_call = controller_github.gh_call
gh_json = controller_github.gh_json
normalize_project_item = controller_github.normalize_project_item
tag_target = controller_github.tag_target

INSTALL_ROOT = controller_base.DEFAULT_HOME / "scripts/autocontroller"
DEFAULT_STATE = INSTALL_ROOT / "state"
CONTROLLER_LOCK_ATTEMPTS = 10  # issue #202: a momentary shared probe of controller.lock must not stop startup
CONTROLLER_LOCK_RETRY_SECONDS = 0.1
# Checkpoint phases that never start an agent session. While the shared quota is blocked an existing
# checkpoint in these phases still reconciles (respecting its retry gate). code, repair and selection never do.
QUOTA_RECONCILED_PHASES = ("ci", "merge", "postmerge")
def _interrupt_owned_at_failed_boot(workers, config, stop, quota_lock) -> None:
    """At a failed boot, interrupt only marker-proven roots of ``workers``; each project is isolated."""
    # At a failed boot there can still be sessions owned by a previous
    # controller process. Interrupt only marker-proven roots, not the
    # shared OpenCode server or unrelated human sessions.
    interrupters=[]; opened=[]
    try:
        for project in workers:
            try:
                w=ProjectWorker(project,config,stop,quota_lock)
            except Exception as exc:
                controller_base.LOG.critical("%s: cannot open project at failed boot; no interruption attempted: %s",project,exc)
                continue
            opened.append(w)
            try:
                has=w.state.has_marker()
            except Exception as exc:
                controller_base.LOG.critical("%s: cannot read pending marker at failed boot; interruption decided by --interrupt-owned: %s",
                             project,exc)
                has=True
            if has:
                t=threading.Thread(target=_interrupt_at_failed_boot,args=(w,))
                t.start(); interrupters.append(t)
    finally:
        for t in interrupters: t.join()
        for w in opened:
            try: w.close()
            except Exception: controller_base.LOG.exception("%s: close failed at failed boot",w.state.name)


def _interrupt_at_failed_boot(worker) -> None:
    """Interrupt one project's marker-proven session at a failed boot; a failure stays with that project."""
    try:
        worker.execution.interrupt_memory_session()
    except Exception:
        controller_base.LOG.critical("%s: interruption at failed boot raised; checkpoint retained", worker.state.name, exc_info=True)


def idle_poll_offset(name: str, interval: int) -> int:
    """Deterministic per-project delay (seconds, under a tenth of the interval) for idle polls.

    Spreads workers that started together so they do not poll GitHub in lockstep. Stable across restarts.
    """
    return int(hashlib.sha256(name.encode("utf-8")).hexdigest(), 16) % max(1, int(interval) // 10)


class ProjectWorker:

    def __init__(self,cfg:dict,global_cfg:dict,stop:threading.Event,quota_lock:threading.Lock):
        self.state=controller_state.WorkerState(cfg,global_cfg,stop,quota_lock)
        self.checkout=controller_checkout.Checkout(self.state)
        self.stall=controller_stall.StallWatch(self.state)
        self.budget=controller_recovery.RecoveryBudget(self.state,self.checkout)
        self.mailbox=controller_recovery_request.RecoveryMailbox(self.state)
        self.execution=controller_execution.Execution(self.state,self.checkout,self.stall,self.budget,self.mailbox)
        self.requests=controller_recovery_request.RecoveryRequests(self.state,self.mailbox,self.execution)
        self.gates=controller_gates.Gates(self.state,self.checkout)
        self.tasks=controller_tasks.Tasks(self.state,self.checkout,self.execution,self.gates)
        self.selection=controller_selection.Selection(self.state,self.checkout,self.execution,self.tasks)
        self.decision=controller_release_decision.ReleaseDecision(self.state)
        self.facts=controller_release_facts.ReleaseFacts(self.state)
        self.workflow=controller_release_workflow.ReleaseWorkflow(self.state)
        self.ticket=controller_release_ticket.ReleaseTicket(self.state)
        self.publication=controller_release_publication.ReleasePublication(self.state,self.facts,self.decision,self.workflow,self.ticket)
        self.release=controller_release.ReleaseCoordinator(self.state,self.facts,self.decision,self.workflow,self.ticket,self.publication)
        self.park_poll=controller_activation.PARK_POLL_SECONDS
        self.interval=int(global_cfg.get("poll_seconds",300))
        self._renovate_scan_after=0.0  # monotonic; paces the AI-free Renovate scan during a quota block (issue #230)
        # Set only while this worker is idle because of a drain request (never inside an iteration).
        self.parked=threading.Event()
        # Set once validate() has succeeded in this process: the worker is initialized for readiness.
        self.initialized=threading.Event()
        self._init_attempted=False

    def close(self):
        """Close this worker's controller.db handles (its Store and its quota coordinator's Store) at shutdown."""
        self.state.close()
        self.stall.stall_close()

    def validate(self,ignore_conflicts=False):
        if not self.state.directory.is_dir() or not (self.state.directory/".git").exists():
            raise controller_base.ControllerError(f"{self.state.name}: directory is not a Git checkout: {self.state.directory}")
        if controller_base.DEFAULT_ROOT not in self.state.directory.parents:
            raise controller_base.ControllerError(f"{self.state.name}: checkout must be under {controller_base.DEFAULT_ROOT}")
        if controller_github.command(["git","-C",str(self.state.directory),"rev-parse","--show-toplevel"]).strip() != str(self.state.directory):
            raise controller_base.ControllerError(f"{self.state.name}: nested/different worktree, refusing")
        if not Path(self.state.wrapper).exists() or not Path(self.state.openc).exists():
            raise controller_base.ControllerError(f"{self.state.name}: OpenCode binary or safe wrapper missing")
        if not ignore_conflicts:
            for service in self.state.cfg.get("conflicting_services",[]):
                old=subprocess.run(["systemctl","--user","is-active","--quiet",service],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
                if old.returncode==0:
                    raise controller_base.ControllerError(f"{self.state.name}: competing service {service} is active")
            for path in self.state.cfg.get("legacy_pending_markers",[]):
                if Path(path).expanduser().exists():
                    raise controller_base.ControllerError(f"{self.state.name}: unresolved legacy checkpoint {path}; do not duplicate in-flight work")
        self.state.project.ensure_metadata()

    def stopped_root_complete(self, observed: dict | None, kind: str, number: int, pr: dict | None) -> bool:
        """A stopped (not settled) root whose phase evidence is already complete needs no paid turn.

        Only the deterministic evidence decides (an empty agent tail). The root is retired through the
        existing path; any failure keeps the marker and falls back to ordinary recovery.
        """
        if not observed or observed["state"] != "stopped":
            return False
        # Quota evidence needs the availability check first; a generic AI failure does not keep a complete phase paid.
        if any(row.get("error_type") in ai_quota.QUOTA_ERROR_TYPES for row in observed["evidence"]):
            return False
        if not self.gates.code_evidence_complete(kind, number, pr, observed):
            return False
        try:
            self.execution.retire_root()
        except controller_base.ControllerError as exc:
            self.state.notice(f"stopped-root:{kind}:{number}", f"stopped root not retired; recovery continues: {str(exc)[:200]}")
            return False
        return True

    def bootstrap_gate(self):
        """A dedicated first task, not a model-selected issue. No bypass on failure."""
        if self.tasks.bootstrap_is_complete(): return False
        number=self.state.bootstrap_issue
        item=self.state.project.item(number)
        if not item or controller_github.issue_state(self.state.repo,number)!="open" or item["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES:
            self.state.notice("bootstrap-blocked",f"Bootstrap #{number} missing/closed without verified completion; normal work blocked")
            return True
        if float(self.state.retry_map().get(f"issue:{number}",{}).get("until",0))<=time.time():
            self._cycle("issue",number,item["url"],item)
        return True

    def run_renovate(self, prs: list[dict], *, ai_allowed: bool = True) -> bool:
        """Cycle the first due Renovate PR that has work now. A waiting PR never takes task ownership.

        Without `ai_allowed` a PR that needs an agent is skipped, so it cannot hold the project during a quota block.
        """
        retries, parked = self.state.retry_map(), self.state.parked_keys()
        for row in prs:
            number = int(row["number"])
            key = f"renovate:{number}"
            if float(retries.get(key, {}).get("until", 0)) > time.time() or key in parked:
                continue
            pr = controller_github.pr_data(self.state.repo, number)
            route = self.gates.renovate_route(number, pr)
            if route == "wait" or (route == "agent" and not ai_allowed):
                continue
            if route == "merge":
                # The merge phase re-reads and re-checks everything; this checkpoint only makes the merge recoverable.
                with self.state.db.write() as tx:
                    tx.clear_recovery(self.state.name)
                    tx.save_checkpoint(self.state.name, {
                        "kind": "renovate", "number": number, "url": row["html_url"], "phase": "merge",
                        "started": time.time(), "pr_number": number, "ready_sha": pr["head"]["sha"]})
            self._cycle("renovate", number, row["html_url"], None)
            return True
        return False

    def _cycle(self, kind: str, number: int, url: str, item: dict | None, *, observed: dict | None = None):
        self.execution.memory_gate()
        self.gates.phase_rejection=""
        key=f"{kind}:{number}"
        checkpoint=self.tasks.migrate_legacy_review(self.state.load_checkpoint() or None)
        if checkpoint and (checkpoint.get("kind"),checkpoint.get("number")) != (kind,number):
            raise controller_base.ControllerError(f"{self.state.name}: cannot start unrelated task with checkpoint present")
        if not checkpoint:
            checkpoint=self.tasks.new_task_checkpoint(kind,number,url)
            # A new task never inherits another task's recovery count: the reset and the new task commit together.
            # A resumed deferral is consumed here too: its entry stays (failures and until keep the backoff growing) but
            # is no longer deferred, so a new root's own settled deferral is judged fresh, not as replayed text (B2).
            resumed=self.state.retry_map().get(key,{})
            with self.state.db.write() as tx:
                tx.clear_recovery(self.state.name)
                tx.save_checkpoint(self.state.name,checkpoint)
                if resumed.get("deferred"):
                    tx.set_retry(self.state.name,kind,number,failures=int(resumed.get("failures",0)),
                                 until=float(resumed.get("until",0)),reason=str(resumed.get("reason",""))[:500],
                                 hold_settled=bool(resumed.get("hold_settled")),deferred=False)
        if item is not None and item["status"].lower() not in ("in progress", "review"):
            self.state.project.set_status(item,"In Progress")
        phase=checkpoint.get("phase","code")
        if phase=="ci" and self.state.has_marker() and not self.execution.release_settled():
            return
        if (self.state.quota_blocked() and (not observed or observed["state"]!="settled")
                and phase not in QUOTA_RECONCILED_PHASES):
            return
        pr=self.gates.related_pr(kind,number,checkpoint)
        if pr and pr.get("base",{}).get("ref") != self.state.base_branch:
            raise controller_base.ControllerError(f"{self.state.name} PR #{pr['number']} targets wrong base branch")
        if pr and pr.get("state") == "closed" and not pr.get("merged_at"):
            # Superseded Renovate PR is not a successfully delivered update. A repairing
            # checkpoint's PR is the repair PR (main is still red), so it is never dismissed.
            if kind == "renovate" and not checkpoint.get("repairing"):
                self.state.notice(f"dismissed:{number}",f"Renovate PR #{number} closed WITHOUT merge; recorded as dismissed")
                self.state.finish_checkpoint("dismissed-unmerged",retry_key=key)
                return
            if checkpoint.get("phase") != "code":
                if checkpoint.get("repairing"):
                    # The checkpoint tracks this exact repair PR; a replacement is never picked up.
                    feedback=(f"Repair PR #{pr['number']} was closed without merge; reopen it. "
                              "Do not create a replacement, and do not mark the Issue done.")
                else:
                    feedback=(f"Previous linked PR #{pr['number']} closed without merge; reopen it "
                              "or create a replacement linked PR, but do not mark the Issue done.")
                checkpoint.update(phase="code",review_feedback=feedback)
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"Issue PR closed without merge; replace/reopen",min_seconds=900)
                return

        # Defense in depth: the selector filters too, but checkpoint recovery
        # reaches here directly. Only phases that invoke an agent are gated here
        # (after the closed-unmerged dismissal above, which runs no agent). In
        # code/repair, a plain Renovate checkpoint resolves the original Renovate
        # PR, which must be verified as a bot PR. A repairing checkpoint resolves
        # the agent-authored repair PR, so it is verified against the original PR.
        if kind=="renovate" and phase in ("code","repair"):
            if checkpoint.get("repairing"):
                verified=self.gates.verified_repair_pr(number,checkpoint,pr)
            else:
                verified=bool(pr and controller_github.is_renovate(pr,self.state.repo))
            if not verified:
                if checkpoint.get("repairing"):
                    message=(f"Renovate repair for PR #{number}: repair PR #{checkpoint.get('pr_number')} or the original "
                             "Renovate PR failed identity / same-repository verification; refusing to run an agent; repair checkpoint kept")
                    reason="Renovate repair failed identity / same-repository verification"
                else:
                    message=(f"Renovate PR #{number} is not a verified same-repository Renovate bot PR; refusing to run an agent on it; "
                             "if a checkpoint remains, manual checkpoint reconciliation is required")
                    reason="Renovate PR failed bot identity / same-repository verification"
                self.state.notice(f"unverified-renovate:{number}",message,warning=True)
                self.state.retry(key,reason,min_seconds=3600)
                # A repair checkpoint carries the main-is-red obligation: never discard it.
                # A code checkpoint is cleared only when no work is pending in the checkout.
                if phase=="code" and not checkpoint.get("repairing") and not self.state.has_marker() and self.checkout.checkout_neutral():
                    self.state.finish_checkpoint("unverified-renovate-cleared")
                return

        if checkpoint.get("legacy_restored"):
            # One-time check of a checkpoint restored from a parked record: drop it when GitHub shows its work is
            # finished (as the removed prune did), otherwise clear the tag and proceed. Reads fail closed (raise).
            if kind == "issue" and controller_github.issue_state(self.state.repo, number) == "closed":
                finished = True
            else:
                finished = bool(pr) and (pr.get("merged_at") is not None or pr.get("state") == "closed")
            if finished:
                self.state.notice(f"legacy-restored-dropped:{key}",
                            f"{key}: restored legacy checkpoint's work is already finished on GitHub; dropped",
                            warning=False)
                self.state.finish_checkpoint("legacy-restored-finished",retry_key=key)
                return
            checkpoint.pop("legacy_restored", None)
            self.state.save_checkpoint(checkpoint)

        if phase == "code":
            if pr and pr.get("merged_at"):
                # Never retrofit a merge that bypassed the controller's CI gate.
                raise controller_base.ControllerError(f"PR #{pr['number']} already merged before controller's CI/merge gate")
            if kind == "issue" and not pr and controller_github.issue_state(self.state.repo,number)=="closed":
                # A marker must not keep this checkpoint alive. A settled marker is released through the wrapper's own
                # checks; a stopped one is retired through the wrapper, which verifies the root is inactive; an unstarted
                # one is cleared through the wrapper, which verifies nothing ever ran. Any failure records a backoff and
                # keeps the marker. Active and unresolved markers never get here.
                if self.execution.settled_pending():
                    if not self.execution.release_settled(reconciling=False):
                        self.state.retry(key,"settled marker on closed Issue not released",min_seconds=900,hold_settled=True)
                        return
                elif observed and observed["state"]=="unstarted" and self.state.has_marker():
                    try:
                        self.execution.clear_unstarted_marker()
                    except controller_base.ControllerError as exc:
                        self.state.notice(f"closed-unstarted-root:{number}",
                                    f"unstarted marker on closed Issue not cleared; backing off: {str(exc)[:200]}")
                        self.state.retry(key,"unstarted marker on closed Issue not cleared",min_seconds=900)
                        return
                elif observed and observed["state"]=="stopped" and self.state.has_marker():
                    try:
                        self.execution.retire_root()
                    except controller_base.ControllerError as exc:
                        self.state.notice(f"closed-stopped-root:{number}",
                                    f"stopped marker on closed Issue not retired; backing off: {str(exc)[:200]}")
                        self.state.retry(key,"stopped marker on closed Issue not retired",min_seconds=900)
                        return
                self.state.notice(f"closed-unverified:{number}",
                            f"Issue #{number} is closed but has no linked reviewed PR; NOT Done")
                finish="closed-without-pr" if not checkpoint.get("repairing") and self.checkout.checkout_neutral() \
                    and not self.state.has_marker() else None
                self.state.retry(key,"Issue closed without linked PR evidence",min_seconds=900,finish_outcome=finish)
                return
            resuming_agent = checkpoint.get("agent_completed_phase") == "code"
            # A checkout the wrapper refuses to release needs the agent, not another release attempt (issue #256).
            if resuming_agent and observed and (observed["state"] in {"stopped", "unstarted"}
                                                or observed.get("repository_problem")):
                controller_tasks.clear_agent_completion(checkpoint)
                self.state.save_checkpoint(checkpoint)
                resuming_agent = False
            if resuming_agent:
                # Recover the accepted CI assessment verdict from the same settled root.
                tail=observed.get("text", "") if observed and observed["state"]=="settled" else ""
            else:
                tail=self.selection.observed_answer(observed,lambda _text: self.gates.code_evidence_complete(kind,number,pr,observed))
                if (tail is None and not checkpoint.get("ci_assessing") and observed and observed["state"]=="settled"
                        and not observed["evidence"] and not self.state.deferral_served(key)
                        and controller_protocol.task_deferral(observed.get("text",""))):
                    tail=observed["text"]  # a reported external deferral needs no paid reconciliation turn
                if tail is None and self.stopped_root_complete(observed,kind,number,pr):
                    tail=""  # evidence complete without a paid turn; the stopped root is already retired
            if tail is None and checkpoint.get("ci_assessing") and not self.state.has_marker() and pr and pr.get("state")=="open":
                # The wait may have resolved while the assessment was queued: re-read GitHub, never ask the AI.
                if controller_github.pr_ci_state(self.state.repo,pr["number"],self.state.cfg.get("required_check","required"))!="pending":
                    checkpoint.update(phase="ci")
                    checkpoint.pop("ci_assessing",None)
                    checkpoint.pop("review_feedback",None)
                    self.state.save_checkpoint(checkpoint)
                    return
            if tail is None:
                if self.state.quota_blocked() or (observed and not self.state.project_retry_due(key)):
                    return
                if self.gates.phase_rejection:
                    self.gates.record_rejection(checkpoint,self.gates.phase_rejection)
                prompt=controller_protocol.work_prompt(self.state.repo,kind,number,url,checkpoint.get("review_feedback",""),
                                   project_owner=self.state.project.owner,project_number=self.state.project.number,
                                   blocker_label=str(self.state.release_cfg.get("blocker_label",releases.RELEASE_BLOCKER_LABEL)),
                                   resume_repair=checkpoint.get("pr_number") if checkpoint.get("repairing") else None)
                if self.tasks.is_bootstrap(kind,number):
                    prompt+=bootstrap.prompt(self.state.base_branch,self.state.standard_version)
                # #127 F/D2: a paused dispatch changes nothing. The roles check runs before the evidence is popped, so a
                # refused run keeps the stored Oracle evidence; run_wrapper repeats the check as its backstop.
                if self.state.roles_unassigned_reason():
                    return
                # A new agent pass may invalidate the stored Oracle evidence (B1).
                if checkpoint.pop("review_evidence",None) is not None or self.gates.phase_rejection:
                    self.state.save_checkpoint(checkpoint)
                rc,tail=self.execution.run_wrapper(prompt,kind,number,phase_rejection=self.gates.phase_rejection)
                if self.state.stop.is_set(): return
                if rc==managed_runtime.PAUSE_EXIT:
                    return  # #127 F3: a role or model pause is never a failure, backoff, budget or handoff
                if rc:
                    defer=self.execution.wrapper_failed()
                    if not defer or (rc==124 and not self.state.quota_blocked()):
                        # Only an ordinary, marker-less failure on a neutral checkout can hand off.
                        handoff=(not checkpoint.get("retry_same_task") and not checkpoint.get("repairing")
                                 and not self.state.has_marker() and self.checkout.checkout_neutral())
                        self.state.retry(key,f"OpenCode exit {rc}",min_seconds=900,
                                   finish_outcome="agent-exit-handoff" if handoff else None)
                    return
            if checkpoint.pop("legacy_review_resume",False):
                # Wrapper resumed the former standalone reviewer, not a fresh
                # orchestrator capable of doing code+review. Never merge based
                # on that old session's output.
                self.state.save_checkpoint(checkpoint)
                self.state.notice("legacy-review-drained:"+key,
                            "previous reviewer session reconciled; starting fresh orchestrator task",
                            warning=False)
                return
            if not resuming_agent:
                controller_tasks.remember_agent_completion(checkpoint,"code")
                self.state.save_checkpoint(checkpoint)
            pr=self.gates.related_pr(kind,number,checkpoint)
            # A replayed settled text of an already-served deferral is stale: only a fresh pass's text is new evidence.
            replayed=resuming_agent and self.state.deferral_served(key)
            deferral=None if checkpoint.get("ci_assessing") or replayed else controller_protocol.task_deferral(tail)
            if deferral is not None:
                self.tasks.defer_task(key,checkpoint,deferral)
                return
            if self.state.has_marker():
                # Release the settled marker before the CI checkpoint is saved, so a crash in between cannot leave a
                # completed, verified pass that would be re-run.
                complete=self.execution.settled_pending() and self.gates.code_evidence_complete(kind,number,pr)
                if not complete:
                    if self.execution.settled_pending():
                        # Settled but unproven: drop the completion so the same root reconciles on the next pass.
                        controller_tasks.clear_agent_completion(checkpoint)
                        self.state.save_checkpoint(checkpoint)
                    return
                if not self.execution.release_settled():
                    return  # retry the deterministic release, not the completed agent pass
            if not pr or pr.get("state") != "open":
                controller_tasks.clear_agent_completion(checkpoint)
                checkpoint.pop("ci_assessing",None)
                # A repair checkpoint carries the main-is-red obligation: never discard it. Otherwise the generic
                # retry entry alone holds the Issue; selection re-picks it when the backoff ends, as on main.
                handoff=not checkpoint.get("repairing") and not self.state.has_marker() and self.checkout.checkout_neutral()
                if not handoff:
                    self.gates.record_rejection(checkpoint,"no open linked PR exists for this phase")
                self.state.retry(key,"No open linked PR ready for verification (closing an Issue alone is insufficient)",
                           min_seconds=600,finish_outcome="no-open-pr" if handoff else None)
                if not handoff:
                    self.state.save_checkpoint(checkpoint)
                return
            if pr.get("draft"):
                controller_tasks.clear_agent_completion(checkpoint)
                checkpoint.pop("ci_assessing",None)
                checkpoint["review_feedback"]=(
                    "The PR remains draft: continue the same task. Finish implementation and complete required local "
                    "verification, then independent `oracle` review before marking it ready for merge. If an approach failed or an "
                    "obstacle was reported, investigate an alternative authorized approach.")
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"PR is draft / review not complete",min_seconds=600)
                return
            controller_tasks.clear_agent_completion(checkpoint)
            assessed=bool(checkpoint.pop("ci_assessing",False))
            blocked=self.gates.record_ci_wait(checkpoint,key,pr,tail) if assessed else None
            checkpoint.update(phase="ci",pr_number=pr["number"],retry_same_task=True)
            checkpoint.pop("review_feedback",None)
            self.state.save_checkpoint(checkpoint)
            self.budget.clear_recovery_budget()
            if blocked is None:
                self.state.clear_retry(key)
                return
            # Objectively blocked: the verdict only schedules. Hand off independent work when it is safe, else keep ownership.
            handoff=not checkpoint.get("repairing") and not self.state.has_marker() and self.checkout.checkout_neutral()
            self.state.retry(key,f"CI wait blocked: {blocked}",min_seconds=controller_gates.CI_WAIT_ASSESS_SECONDS,
                       finish_outcome="ci-wait-blocked" if handoff else None)
            return

        if not pr or pr.get("number") != checkpoint.get("pr_number"):
            raise controller_base.ControllerError("Pending quality gate cannot locate its exact linked PR")
        if phase == "merge" and pr.get("merged_at"):
            # GitHub may have accepted a merge just before controller crash.
            # The exact ready SHA must match the PR that GitHub merged.
            ready=checkpoint.get("ready_sha")
            if ready != (pr.get("head") or {}).get("sha") or not pr.get("merge_commit_sha"):
                raise controller_base.ControllerError("Merged PR does not match ready-to-merge SHA")
            checkpoint.update(phase="postmerge",merge_commit=pr["merge_commit_sha"])
            self.state.save_checkpoint(checkpoint)
            return
        if phase == "ci" and pr.get("merged_at"):
            raise controller_base.ControllerError(f"PR #{pr['number']} merged before controller CI/merge gate")

        if phase == "ci":
            if pr.get("draft"):
                checkpoint.update(phase="code",review_feedback=(
                    "PR is draft. Finish blockers, complete required local verification and then the native `oracle` "
                    "review before marking it ready for merge."))
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"PR is draft / review not complete",min_seconds=600)
                return
            if self.gates.route_divergence(checkpoint,pr,key):
                return
            branch,dirty=self.checkout.checkout_state()
            # Issue #258: an unfinished Git operation on a clean attached branch is not visible to checkout_state.
            problems=self.checkout.checkout_problems(branch,dirty,self.checkout.checkout_problem())
            if problems:
                checkpoint.update(phase="code",review_feedback=(
                    "; ".join(problems)+". Restore a clean, pushed branch before finishing."))
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"Dirty checkout before CI verification",min_seconds=600)
                return
            if self.gates.review_gate(kind,number,checkpoint,key,pr):
                return
            if self.tasks.is_bootstrap(kind,number):
                candidate_sha=str((pr.get("head") or {}).get("sha") or "")
                if not re.fullmatch(r"[a-fA-F0-9]{40}",candidate_sha):
                    raise controller_base.ControllerError("Bootstrap candidate has no valid SHA")
                errors=bootstrap.remote_errors(controller_github.gh_json,self.state.repo,candidate_sha,self.state.standard_version)
                if errors:
                    checkpoint.update(phase="code",review_feedback="Bootstrap standard incomplete: "+", ".join(errors))
                    checkpoint.pop("ready_sha",None)
                    self.state.save_checkpoint(checkpoint)
                    self.state.retry(key,"Bootstrap standard incomplete",min_seconds=600)
                    return
            if self.tasks.is_bootstrap(kind,number):
                sha_wait=str((pr.get("head") or {}).get("sha") or "")
                if checkpoint.get("bootstrap_ci_sha")!=sha_wait:
                    checkpoint.update(bootstrap_ci_sha=sha_wait,bootstrap_ci_since=time.time())
                    self.state.save_checkpoint(checkpoint)
                ci=controller_github.pr_ci_state(self.state.repo,pr["number"],self.state.cfg.get("required_check","required"),
                               missing_is_failed=time.time()-float(checkpoint["bootstrap_ci_since"])>=1200)
            else:
                ci=controller_github.pr_ci_state(self.state.repo,pr["number"],self.state.cfg.get("required_check","required"))
            if ci == "pending":
                if self.gates.ci_wait_due(checkpoint,key,pr):
                    return
                self.state.notice(f"ci-pending:{key}",f"waiting for PR #{pr['number']} required CI",warning=False)
                return
            for wait_key in controller_tasks.CI_WAIT_KEYS:
                checkpoint.pop(wait_key,None)
            if ci == "failed":
                checkpoint.update(phase="code",review_feedback=(
                    "Required PR CI failed or the required check never appeared. " + controller_protocol.CI_FAILED_FEEDBACK))
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"Required PR CI failed",min_seconds=600)
                return
            sha=str((pr.get("head") or {}).get("sha") or "")
            if not re.fullmatch(r"[a-fA-F0-9]{40}",sha):
                raise controller_base.ControllerError("Cannot identify PR head SHA for merge")
            checkpoint.update(phase="merge",ready_sha=sha)
            self.state.save_checkpoint(checkpoint)
            return

        if phase == "merge":
            sha=(pr.get("head") or {}).get("sha")
            ready=checkpoint.get("ready_sha")
            ai_free=self.gates.ai_free_renovate(kind,number,checkpoint)
            if ai_free:
                # Issue #230: no Oracle evidence exists or is claimed. The untouched candidate is proven again here, on
                # the head about to merge. Any change gives the task back to selection, which decides from scratch.
                if sha != ready or self.gates.renovate_route(number,pr) != "merge":
                    self.state.finish_checkpoint(controller_gates.RENOVATE_REQUEUED)
                    return
            else:
                if pr.get("draft"):
                    checkpoint.update(phase="code",review_feedback="PR was set to draft; resolve blockers with the orchestrator and review again.")
                    checkpoint.pop("ready_sha",None)
                    self.state.save_checkpoint(checkpoint)
                    return
                if not re.fullmatch(r"[a-fA-F0-9]{40}",str(ready or "")):
                    raise controller_base.ControllerError("No verified ready-to-merge PR SHA")
                if sha != ready:
                    self.gates.route_new_head(checkpoint)
                    return
                # Cheap, no-AI assertion: the merge may only use evidence stored for this exact ready SHA.
                # Covers legacy checkpoints that reached merge before review evidence existed.
                stored_review = checkpoint.get("review_evidence") or {}
                if stored_review.get("sha") != ready or stored_review.get("outcome") != "approve":
                    self.gates.route_missing_review(checkpoint,key,ready,"no stored approve review evidence for the ready SHA")
                    return
                if self.tasks.is_bootstrap(kind,number):
                    candidate_sha=str((pr.get("head") or {}).get("sha") or "")
                    if not re.fullmatch(r"[a-fA-F0-9]{40}",candidate_sha):
                        raise controller_base.ControllerError("Bootstrap candidate has no valid SHA")
                    errors=bootstrap.remote_errors(controller_github.gh_json,self.state.repo,candidate_sha,self.state.standard_version)
                    if errors:
                        checkpoint.update(phase="code",review_feedback="Bootstrap standard incomplete: "+", ".join(errors))
                        checkpoint.pop("ready_sha",None)
                        self.state.save_checkpoint(checkpoint)
                        self.state.retry(key,"Bootstrap standard incomplete",min_seconds=600)
                        return
                if self.gates.route_divergence(checkpoint,pr,key):
                    return
                if self.tasks.is_bootstrap(kind,number):
                    sha_wait=str((pr.get("head") or {}).get("sha") or "")
                    if checkpoint.get("bootstrap_ci_sha")!=sha_wait:
                        checkpoint.update(bootstrap_ci_sha=sha_wait,bootstrap_ci_since=time.time())
                        self.state.save_checkpoint(checkpoint)
                    ci=controller_github.pr_ci_state(self.state.repo,pr["number"],self.state.cfg.get("required_check","required"),
                                   missing_is_failed=time.time()-float(checkpoint["bootstrap_ci_since"])>=1200)
                else:
                    ci=controller_github.pr_ci_state(self.state.repo,pr["number"],self.state.cfg.get("required_check","required"))
                if ci == "pending":
                    checkpoint["phase"]="ci"
                    self.state.save_checkpoint(checkpoint)
                    return
                if ci == "failed":
                    checkpoint.update(phase="code",review_feedback=(
                        "Required PR CI failed after initial verification. " + controller_protocol.CI_FAILED_FEEDBACK))
                    checkpoint.pop("ready_sha",None)
                    self.state.save_checkpoint(checkpoint)
                    self.state.retry(key,"Required PR CI failed",min_seconds=600)
                    return
            method=self.state.cfg.get("merge_method", "squash")
            if method not in ("squash","merge","rebase"):
                raise controller_base.ControllerError("Unsupported merge method")
            # GitHub enforces branch protection; no --admin or bypass flags.
            self.execution.memory_gate()
            body=self.checkout.merge_body(pr,method)
            merge_argv=["gh","pr","merge",str(pr["number"]),"--repo",self.state.repo,f"--{method}"]
            if body is not None:
                # The body travels on stdin (--body-file -), never on argv. The head pin stays last.
                merge_argv+=["--body-file","-"]
            merge_argv+=["--match-head-commit",sha]
            try:
                controller_github.command(merge_argv,timeout=180,input=body)
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                # The base or head may have moved after the pre-merge read.
                # Re-read before deciding; otherwise keep the ordinary backoff.
                # A merge that GitHub actually applied (lost response) is left
                # to the merged-PR recovery on the next cycle.
                try:
                    live=controller_github.pr_data(self.state.repo,pr["number"])
                except controller_base.GitHubRateLimited:
                    raise
                except controller_base.ControllerError as reread:
                    raise controller_base.ControllerError(
                        f"merge of PR #{pr['number']} failed ({exc}); re-read also failed ({reread})"
                    ) from exc
                if not live.get("merged_at"):
                    if ai_free and (str((live.get("head") or {}).get("sha") or "") != sha or controller_github.branch_divergence(live)
                                    or controller_github.mergeable_state(live)=="blocked"):
                        self.state.finish_checkpoint(controller_gates.RENOVATE_REQUEUED)
                        return
                    if str((live.get("head") or {}).get("sha") or "") != sha:
                        self.gates.route_new_head(checkpoint)
                        return
                    if self.gates.route_divergence(checkpoint,live,key):
                        return
                    if live.get("state")=="open" and controller_github.mergeable_state(live)=="blocked":
                        # GitHub, not the controller, decides when protection (reviews or rules) is satisfied.
                        # Keep the checkpoint and poll at the merge-phase cadence; no backoff, no AI call.
                        self.state.notice(f"merge-blocked:{key}",(
                            f"GitHub reports PR #{pr['number']} blocked by repository protection "
                            "(required review or rules); waiting for GitHub to permit the merge"),warning=False)
                        return
                raise
            merged=controller_github.pr_data(self.state.repo,pr["number"])
            if not merged.get("merged_at") or not merged.get("merge_commit_sha"):
                raise controller_base.ControllerError("Merge command returned without a verified merged PR")
            checkpoint.update(phase="postmerge",merge_commit=merged["merge_commit_sha"])
            self.state.save_checkpoint(checkpoint)
            return

        if phase == "postmerge":
            if not pr.get("merged_at") or not checkpoint.get("ready_sha"):
                raise controller_base.ControllerError("Missing premerge ready-SHA evidence or merged PR")
            sha=checkpoint.get("merge_commit") or pr.get("merge_commit_sha")
            if sha!=pr.get("merge_commit_sha"):
                raise controller_base.ControllerError("Merge commit changed unexpectedly")
            if self.tasks.is_bootstrap(kind,number):
                if checkpoint.get("bootstrap_main_sha")!=sha:
                    checkpoint.update(bootstrap_main_sha=sha,bootstrap_main_since=time.time())
                    self.state.save_checkpoint(checkpoint)
                ci=controller_github.main_ci_state(self.state.repo,sha,self.state.required_workflow,
                                 missing_is_failed=time.time()-float(checkpoint["bootstrap_main_since"])>=1200)
            else:
                ci=controller_github.main_ci_state(self.state.repo,sha,self.state.required_workflow)
            if ci=="pending":
                self.state.notice(f"main-ci:{key}",f"waiting for green {self.state.required_workflow} on merged main commit {sha[:12]}",warning=False)
                return
            if ci=="failed":
                # Keep task ownership; do not mark Done or choose another task.
                # Agent must repair main via another protected PR. The main
                # orchestrator handles fixer/oracle before the new CI gate.
                checkpoint.update(phase="repair",review_feedback=
                    f"CI on merged main commit {sha} failed. Create a protected repair PR; do not merge it.")
                self.state.save_checkpoint(checkpoint)
                self.state.retry(key,"Merged main CI failed; repair required",min_seconds=900)
                return
            self.checkout.cleanup_checkout()
            self.tasks.complete_checkpoint(kind,number,item)
            return

        if phase == "repair":
            # Re-run coding agent for root-cause repair. Never treat the
            # original failed-main merge as done. Track the repair PR explicitly.
            resuming_agent = checkpoint.get("agent_completed_phase") == "repair"
            # A checkout the wrapper refuses to release needs the agent, not another release attempt (issue #256).
            if resuming_agent and observed and (observed["state"] in {"stopped", "unstarted"}
                                                or observed.get("repository_problem")):
                controller_tasks.clear_agent_completion(checkpoint)
                self.state.save_checkpoint(checkpoint)
                resuming_agent = False
            repair_candidate=None
            if resuming_agent:
                # The completed repair pass is durable: resume from its stored state, never run the agent again.
                tail=""
                repair_candidate=self.open_repair_candidate(checkpoint)
            else:
                if observed and observed["state"] in ("settled","stopped"):
                    repair_candidate=self.open_repair_candidate(checkpoint)
                tail=self.selection.observed_answer(observed,lambda _text: self.gates.code_evidence_complete(kind,number,repair_candidate,observed))
                if tail is None and self.stopped_root_complete(observed,kind,number,repair_candidate):
                    tail=""  # evidence complete without a paid turn; the stopped root is already retired
            if tail is None:
                if self.state.quota_blocked() or (observed and not self.state.project_retry_due(key)):
                    return
                if self.gates.phase_rejection:
                    self.gates.record_rejection(checkpoint,self.gates.phase_rejection)
                prompt=controller_protocol.work_prompt(self.state.repo,kind,number,url,checkpoint.get("review_feedback",""),repair_for=checkpoint.get("pr_number"),
                                   project_owner=self.state.project.owner,project_number=self.state.project.number,
                                   blocker_label=str(self.state.release_cfg.get("blocker_label",releases.RELEASE_BLOCKER_LABEL)))
                if self.tasks.is_bootstrap(kind,number): prompt+=bootstrap.prompt(self.state.base_branch,self.state.standard_version)
                # Same rule as the code phase (B1): a new agent pass may create newer Oracle sessions. F/D2: a paused
                # dispatch changes nothing first, so the stored evidence survives a refusal (see the code phase).
                if self.state.roles_unassigned_reason():
                    return
                if checkpoint.pop("review_evidence",None) is not None or self.gates.phase_rejection:
                    self.state.save_checkpoint(checkpoint)
                rc,tail=self.execution.run_wrapper(prompt,kind,number,phase="repair",phase_rejection=self.gates.phase_rejection)
                if self.state.stop.is_set(): return
                if rc==managed_runtime.PAUSE_EXIT:
                    return  # #127 F3: a role or model pause is never a failure, backoff, budget or handoff
                if rc:
                    if not self.execution.wrapper_failed():
                        self.state.retry(key,f"Main CI repair exited {rc}",min_seconds=900)
                    return
                # Persist the completed pass before the GitHub reads below, so a throttle resumes without relaunching.
                controller_tasks.remember_agent_completion(checkpoint,"repair")
                self.state.save_checkpoint(checkpoint)
                repair_candidate=self.open_repair_candidate(checkpoint)
            elif not resuming_agent:
                controller_tasks.remember_agent_completion(checkpoint,"repair")
                self.state.save_checkpoint(checkpoint)
            if self.state.has_marker():
                complete=self.execution.settled_pending() and self.gates.code_evidence_complete(kind,number,repair_candidate)
                if not complete:
                    if self.execution.settled_pending():
                        controller_tasks.clear_agent_completion(checkpoint)
                        self.state.save_checkpoint(checkpoint)
                    return
                # Release before the CI checkpoint is saved (crash window), as in the code phase.
                if not self.execution.release_settled():
                    return  # retry the deterministic release, not the completed agent pass
            if not repair_candidate:
                controller_tasks.clear_agent_completion(checkpoint)
                # The repair checkpoint and its main-is-red obligation are kept for the next run.
                self.gates.record_rejection(checkpoint,"no new open linked repair PR exists for this phase")
                self.state.retry(key,"No new linked repair PR was found; continue the same repair and try an alternative authorized approach",min_seconds=900)
                self.state.save_checkpoint(checkpoint)
                return
            controller_tasks.clear_agent_completion(checkpoint)
            checkpoint.update(phase="ci",pr_number=repair_candidate["number"],repairing=True)
            checkpoint.pop("review_feedback",None)
            checkpoint.pop("ready_sha",None)
            checkpoint.pop("review_evidence",None)
            self.state.save_checkpoint(checkpoint)
            return
        raise controller_base.ControllerError(f"Unsupported checkpoint phase {phase!r}")

    def open_repair_candidate(self, checkpoint: dict) -> dict | None:
        candidate=controller_github.repair_pr(self.state.repo,int(checkpoint["pr_number"]))
        if candidate and candidate.get("state")=="open" and candidate.get("number")!=checkpoint.get("pr_number"):
            return candidate
        return None

    def next_cycle_delay(self):
        cp=self.state.load_checkpoint()
        if cp.get("phase") in ("ci","merge","postmerge"):
            return max(30,int(self.state.global_cfg.get("ci_poll_seconds",90)))
        # Release coordination polls GitHub; publish/verify advance quickly, approval waits at the normal interval.
        state=self.ticket.load_release_state()
        coord=state.get("coordinator") if isinstance(state.get("coordinator"),dict) else {}
        if not cp and coord.get("phase") in ("publish","verify"):
            return max(30,int(self.state.global_cfg.get("ci_poll_seconds",90)))
        return int(self.state.global_cfg.get("post_cycle_seconds",15))

    def one_iteration(self):
        if self.state.legacy_hold_reason():
            return controller_base.QUOTA_POLL_SECONDS  # a V1.1 marker the request names: no memory gate, no observe, no interrupt
        self.execution.memory_gate()
        if self.state.db.load_runtime(self.state.name).get("memory_interrupt_pending"):
            self.execution.interrupt_memory_session()
            if self.state.db.load_runtime(self.state.name).get("memory_interrupt_pending"):
                raise controller_base.ControllerError("Previous memory outage session interruption remains unverified")
        self.execution.ensure_unsafe_group_gone()
        # Do not race a pre-existing controller during staged migration.
        for service in self.state.cfg.get("conflicting_services",[]):
            legacy=subprocess.run(["systemctl","--user","is-active","--quiet",service],
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if legacy.returncode==0:
                self.state.notice("conflict:"+service,f"competing service {service} active; work deferred")
                return self.interval
        for path in self.state.cfg.get("legacy_pending_markers",[]):
            if Path(path).expanduser().exists():
                self.state.notice("legacy:"+path,f"legacy checkpoint {path} exists; work deferred")
                return self.interval
        self.tasks.restore_parked()
        checkpoint=self.tasks.migrate_legacy_review(self.state.load_checkpoint() or None)
        observed=None
        if not self.state.has_marker():
            self.stall.stall_close()  # no owned execution: the model-stall stream must not outlive its marker (issue #162)
        if self.state.has_marker():
            if not checkpoint:
                raise controller_base.ControllerError(f"{self.state.name}: pending wrapper marker but no task checkpoint; refusing new task")
            try:
                observed=self.execution.observe_pending()
            except controller_base.ControllerError:
                self.state.notice("pending-observation","OpenCode pending execution could not be verified; checkpoint retained")
                return controller_base.QUOTA_POLL_SECONDS
            if observed["state"] in {"active","unresolved"}:
                return self.execution.enforce_pending_deadline()
        blocked=self.state.quota_blocked()
        if blocked and (not observed or observed["state"]!="settled"):
            if checkpoint and checkpoint.get("phase") in QUOTA_RECONCILED_PHASES:
                # Reconciled below, through the same retry gate; no agent session can start there.
                pass
            else:
                # AI-free Renovate merges go on (issue #230), at the normal poll interval instead of the quota poll.
                if not checkpoint and time.monotonic()>=self._renovate_scan_after and self.tasks.bootstrap_is_complete():
                    self._renovate_scan_after=time.monotonic()+self.interval
                    prs=controller_github.renovate_prs(self.state.repo)
                    if prs and self.checkout.checkout_neutral() and self.run_renovate(prs,ai_allowed=False):
                        return controller_base.QUOTA_POLL_SECONDS
                # Keep the pre-existing allowance for deterministic release coordination.
                if not checkpoint and self.release.release_enabled() and isinstance(self.ticket.load_release_state().get("coordinator"),dict):
                    items=self.state.project.active_items()
                    if not self.ticket.open_work(items,controller_github.renovate_prs(self.state.repo),self.state.retry_map()):
                        self.release.release_step(items,ai_allowed=False)
                    elif self.ticket.release_verifying():
                        self.release.release_verify_pass(items)
                return controller_base.QUOTA_POLL_SECONDS
        if not blocked:
            if (observed and observed["state"]=="unstarted" and
                    not (self.state.marker() or {}).get("session_id")):
                if not self.execution.clear_verified_unstarted_marker():
                    return controller_base.QUOTA_POLL_SECONDS
                observed=None
        # One-time legacy reconciliation, before any paid run or checkpoint cycle in this pass. Quota-blocked passes
        # (other than AI-free ci/merge/postmerge reconciliation) have already returned above and make no call here.
        self.workflow.reconcile_legacy_workflow_issues()
        if checkpoint and checkpoint.get("kind")=="selection":
            key="selection:0"
            until=float(self.state.retry_map().get(key,{}).get("until",0))
            if until>time.time() and not (observed and observed["state"]=="settled"):
                return max(5,min(self.interval,until-time.time()))
            parked=self.state.parked_keys()
            items=self.state.project.active_items()
            eligible=[i for i in items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES
                      and i["number"]!=self.ticket.coordinator_number()
                      and float(self.state.retry_map().get(f"issue:{i['number']}",{}).get("until",0))<=time.time()
                      and f"issue:{i['number']}" not in parked]
            self.selection.select_next_issue(eligible,checkpoint=checkpoint,observed=observed)
            return controller_base.QUOTA_POLL_SECONDS if blocked else self.next_cycle_delay()
        if observed:
            kind,number=checkpoint["kind"],int(checkpoint["number"])
            entry=self.state.retry_map().get(f"{kind}:{number}",{})
            until=float(entry.get("until",0))
            held=observed["state"]!="settled" or bool(entry.get("hold_settled"))
            if until>time.time() and held:
                return max(5,min(self.interval,until-time.time()))
            self._cycle(kind,number,checkpoint["url"],None,observed=observed)
            return controller_base.QUOTA_POLL_SECONDS if blocked else self.next_cycle_delay()
        # Any checkpoint must be reconciled before selecting unrelated work.
        # This covers a restart during quota cooldown and a crash between
        # persisting a new task and actually spawning OpenCode.
        if checkpoint and (checkpoint.get("retry_same_task") or self.checkout.checkout_neutral()):
            key=f"{checkpoint['kind']}:{checkpoint['number']}"
            until=float(self.state.retry_map().get(key,{}).get("until",0))
            if until>time.time():
                return max(5,min(self.interval,until-time.time()))
            self._cycle(checkpoint["kind"],int(checkpoint["number"]),checkpoint["url"],None)
            return self.next_cycle_delay()
        # A working tree with changes (or a feature branch) belongs to its
        # unfinished task. Never hand it to another issue or Renovate PR.
        if not self.checkout.checkout_neutral():
            if not checkpoint:
                raise controller_base.ControllerError(f"{self.state.name}: checkout not clean on base branch, and no task checkpoint")
            key=f"{checkpoint['kind']}:{checkpoint['number']}"
            until=float(self.state.retry_map().get(key,{}).get("until",0))
            if until>time.time():
                return max(5,min(self.interval,until-time.time()))
            self._cycle(checkpoint["kind"],int(checkpoint["number"]),checkpoint["url"],None)
            return self.next_cycle_delay()
        # Bootstrap is mandatory for newly onboarded repositories, including before Renovate.
        if self.bootstrap_gate(): return self.next_cycle_delay() if self.state.load_checkpoint() else self.interval
        # The Git checkout is neutral. Existing PRs have priority over new backlog Issues.
        retries=self.state.retry_map()
        parked=self.state.parked_keys()
        prs=controller_github.renovate_prs(self.state.repo)
        if self.run_renovate(prs):
            return self.next_cycle_delay()
        # Require a complete board for backlog selection and release, not to reconcile an existing task or PR.
        project_items=self.state.project.active_items()
        # The orchestrator agent owns backlog ordering and dependency reasoning. Python only
        # screens out objective terminal, coordinator and retrying items.
        eligible=[i for i in project_items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES
                  and i["number"]!=self.ticket.coordinator_number()
                  and float(retries.get(f"issue:{i['number']}",{}).get("until",0))<=time.time()
                  and f"issue:{i['number']}" not in parked]
        # Release coordination runs only when no other work is open. The exception is the verify phase: the tag is
        # already pushed and immutable, and verification is read-mostly with no AI, so it may finish even then.
        release_before,release_ran=None,False
        self.publication.release_ci_wait=False
        if not self.ticket.open_work(project_items,prs,retries):
            release_before,release_ran=self.ticket.release_phase(),True
            self.release.release_step(project_items)
        elif self.ticket.release_verifying():
            release_before,release_ran=self.ticket.release_phase(),True
            self.release.release_verify_pass(project_items)
        # Issues awaiting human input are polled without AI; only a relevant change or an authorised reply frees them (#150).
        self.selection.poll_blockers([i for i in project_items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES])
        actionable=self.selection.actionable_issues(eligible)
        if eligible and not actionable:
            self.state.notice("triage-awaiting-input","every listed Issue awaits human input; no orchestrator call",warning=False)
        if actionable:
            idle=self.selection.load_selector_idle()
            if idle and float(idle.get("review_after",0))>time.time():
                signature=self.selection.selector_signature(actionable)
                changed,merged=controller_protocol.selector_wake(idle.get("signature"),signature)
                if not changed:
                    if merged != idle.get("signature"):
                        self.selection.set_selector_idle(merged,float(idle["review_after"]))
                    self.state.notice("triage-idle","backlog unchanged after orchestrator no-action decision; polling GitHub only",warning=False)
                    return self.idle_poll_seconds()
            self.selection.select_next_issue(eligible)
            return self.next_cycle_delay()
        if release_ran:
            delay=self.release.release_poll_delay(release_before)
            if delay is not None:
                return delay
        seconds=self.idle_poll_seconds()
        self.state.notice("idle",f"idle, polling every {seconds}s",warning=False)
        return seconds

    def idle_poll_seconds(self) -> int:
        """The idle poll interval plus this project's deterministic offset (see idle_poll_offset)."""
        return self.interval+idle_poll_offset(self.state.name,self.interval)

    def _idle_wait(self, seconds: float):
        """Sleep up to `seconds`, waking every 5s so a drain request is noticed promptly.

        A pending recovery request also wakes the wait (one stat per tick), so an unresolved poll cannot delay it.
        """
        deadline=time.monotonic()+max(1,seconds)
        while not self.state.stop.is_set():
            left=deadline-time.monotonic()
            if left<=0 or controller_activation.drain_requested(self.state.state_home, self.state.lock_path) or self.mailbox.recovery_request_pending(): return
            self.state.stop.wait(min(5,left))

    def run(self):
        """Continuous worker; recover from temporary errors instead of exiting."""
        github_api.API.bind_project(self.state.name)
        while not self.state.stop.is_set():
            try:
                # Clear first, then check: a request that appears mid-check is caught on the next pass.
                was_parked=self.parked.is_set()
                self.parked.clear()
                if controller_activation.drain_requested(self.state.state_home, self.state.lock_path):
                    # Drain: start no iteration. The main loop publishes drain.ready once all workers park.
                    self.parked.set()
                    if not was_parked: self.state.notice("drain","drain requested; no new work",warning=False)
                    self.state.stop.wait(self.park_poll)
                    continue
                # Once per process, before the persisted backoff: a backoff written by a previous process
                # must not hold startup readiness for hours. A failure goes through the except path below.
                # Trade-off, accepted: each process start runs one validate() even when a previous process
                # saved a backoff, so a still-failing GitHub check increments the saved backoff once per start.
                # The backoff gates only later iterations. Bounded: one extra validate() per process start.
                if not self._init_attempted and not getattr(self,"_validated",False):
                    self._init_attempted=True
                    self.validate(ignore_conflicts=True)
                    self._validated=True
                    self.initialized.set()
                    self.state.notice("validated","GitHub Project and checkout validated",warning=False)
                # Operator recovery: after the one-time startup validate (so startup readiness is not held by it),
                # before the persisted backoff and the one_iteration gates.
                if self.mailbox.recovery_request_pending():
                    self.requests.process_recovery_request()
                    continue
                remaining=self.state.worker_ready()
                if remaining>0:
                    self._idle_wait(min(remaining,self.interval))
                    continue
                # At startup or after transient validation failure: retry the
                # metadata / auth check, never permanently disable the worker.
                if not getattr(self,"_validated",False):
                    self.validate(ignore_conflicts=True)
                    self._validated=True
                    self.initialized.set()
                    self.state.notice("validated","GitHub Project and checkout validated",warning=False)
                seconds=self.one_iteration()
                self.state.worker_success()
            except controller_base.RecoveryInterrupted:
                # The wrapper group was stopped for an operator request. No backoff, retry or handoff. The next pass
                # processes the request at the top of the loop, inside this try block.
                continue
            except controller_base.GitHubRateLimited as exc:
                # Not a task, AI or checkpoint failure: no backoff file, retry entry or quota change. Wait for the
                # shared GitHub cooldown (or one interval, whichever is sooner) and resume automatically.
                seconds=max(1.0,min(exc.until-time.time(),self.interval))
            except github_api.Stopped:
                # Drain is temporary: return to the park handshake; stop is terminal.
                if self.state.stop.is_set():
                    break
                seconds=0
            except controller_base.FatalWorkerError as exc:
                # Fail closed for unsafe OS process state. Keep retrying the
                # worker only after the tracked process group is actually gone.
                seconds=self.state.worker_pause(exc)
            except Exception as exc:
                seconds=self.state.worker_pause(exc)
            self._idle_wait(seconds)


RUNTIME_UNIT = "autocontroller-runtime.service"


def restart_managed_runtime() -> None:
    """Ask systemd to restart the managed runtime once, without waiting (issue #118, B1).

    The runtime derives its inline agent config from controller.db when it starts, and every start path starts it
    before the controller. Restarting it after a role import makes the server serve the imported models. Because the
    controller `Requires=` the runtime, systemd restarts the controller too; that new process finds the roles already
    imported and does not restart the runtime again. A failure is logged: the verifier then refuses guarded runs
    until the runtime is restarted by hand (fail closed). That controller restart also ends the `systemctl` child, which
    runs in this service's cgroup, so a child ended by SIGTERM is normally the restart at work and not a failure. A
    separate stop of this service looks the same, so the outcome is logged as unconfirmed.
    """
    try:
        proc = subprocess.run(["systemctl", "--user", "restart", "--no-block", RUNTIME_UNIT],
                              capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        proc = None
        controller_base.LOG.error("could not restart %s after the role import (%s); restart it by hand", RUNTIME_UNIT, exc)
    if proc is not None and proc.returncode == -signal.SIGTERM:
        controller_base.LOG.warning("this service is being stopped while it restarts %s after the role import; this is expected when the "
                    "restart has begun. If imported models are not used, restart that unit by hand", RUNTIME_UNIT)
    elif proc is not None and proc.returncode != 0:
        controller_base.LOG.error("could not restart %s after the role import; restart it by hand", RUNTIME_UNIT)
    elif proc is not None:
        controller_base.LOG.info("restarted %s so it serves the imported native role models", RUNTIME_UNIT)


def activate_in_process(state_dir: Path, config: dict, lock_path: Path | None = None) -> storage.Store:
    """Active path shared by startup and the main loop: build controller.db once, open it writable, retire legacy.

    Holds lifecycle.lock for the whole activation (raises ActivationBusy instead of racing a transition).
    Raises StorageError or ImportRefused; the caller treats that as the fatal path (readiness withdrawn, exit 70).
    The OMO role import runs once, in its own write transaction after the schema is current: the schema 1 -> 2
    upgrade (``migrate_existing`` commits by itself and reports the version it started from), or the build of
    controller.db from legacy JSON or a fresh install. Later upgrades (2 -> 3 and on) never re-import.
    When that import writes at least one role, the managed runtime is asked to restart once, under the same lock,
    because it derives its agents from the database only when it starts.
    """
    with controller_activation.lifecycle_lock_exclusive(lock_path or controller_activation.INSTALL_ROOT_LOCK):
        built = storage.activate(state_dir, config, install_root=INSTALL_ROOT, lock_held_by_caller=True)
        import_roles = built is not None
        if built is not None:
            controller_base.LOG.info("controller.db built from legacy state: %s project(s) imported", built.get("projects", 0))
            # #127: an import drop is reported, not silent (e.g. a legacy release checkpoint dropped).
            for note in built.get("notes", []):
                controller_base.LOG.warning("controller.db import: %s", note)
        else:
            # An existing database from an earlier release: upgrade its schema in place, under the same lock.
            # The one-time OMO import belongs to the schema 1 -> 2 upgrade only; later upgrades keep operator role choices.
            previous = storage.migrate_existing(state_dir / storage.DB_NAME)
            import_roles = previous < 2
        store = storage.Store(state_dir / storage.DB_NAME)
        try:
            imported = 0
            with store.write() as tx:
                storage.sync_projects(tx, config)
                if import_roles:
                    imported = controller_config.import_omo_roles(tx)
            # The import is committed. Queue the restart before anything else that can fail (retire_legacy), so a later
            # failure cannot leave the runtime serving without the roles while the next start skips the import.
            if imported:
                restart_managed_runtime()
            retired = storage.retire_legacy(state_dir)
            controller_base.LOG.info("retired %d legacy state file(s)", len(retired))
            # #127 V2 2d: release the V1.1 markers an update named, under the same lock, before any worker starts.
            for line in lifecycle.process_legacy_request(state_dir):
                controller_base.LOG.info("%s", line)
        except BaseException:
            store.close()
            raise
    return store


def become_active(state_dir: Path, config: dict, stop, quota_lock, workers: list, admission):
    """The one active-path sequence, used at startup and by the main loop after a transition clears (D6 item 1).

    Returns (store, quota, probe_adapter). Any failure closes the store and propagates to the caller.
    """
    store = activate_in_process(state_dir, config)
    try:
        github_api.API.configure(store, stop=stop, admission=admission)
        quota, probe_adapter = controller_quota.quota_gate(state_dir, config, workers, quota_lock)
    except BaseException:
        store.close()
        raise
    return store, quota, probe_adapter


def check_storage_readiness(state_dir: Path, config: dict) -> None:
    """Candidate and --check storage gate (D6 item 2): writes nothing.

    Without controller.db: dry-run the whole import in memory. With it: a read-only schema check (no migration).
    Raises StorageError (ImportRefused included) on any problem.
    """
    db = state_dir / storage.DB_NAME
    # A read-only open of a WAL database may create -wal/-shm: SQLite's shared-memory files, not state.
    if db.exists():
        storage.Store(db, readonly=True).close()
    else:
        storage.dry_run_import(state_dir, config)


def acquire_controller_lock(lockfile) -> None:
    """Take state/controller.lock exclusively, or fail closed after about one second (issue #202).

    lifecycle.controller_lock_held probes with a brief LOCK_SH; a single non-blocking attempt would mistake that
    probe for a second controller. A genuinely held lock still refuses startup once the retries are exhausted.
    """
    for _ in range(CONTROLLER_LOCK_ATTEMPTS):
        try:
            fcntl.flock(lockfile.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(CONTROLLER_LOCK_RETRY_SECONDS)
    raise controller_base.ControllerError("Another autonomous-dev controller is already running")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",default=str(INSTALL_ROOT/"config.json"))
    parser.add_argument("--check",action="store_true",help="validate config, paths and GitHub Project permissions; do not start work")
    args=parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s",datefmt="%Y-%m-%d %H:%M:%S")
    config_path=Path(args.config)
    config, config_sha256 = controller_config.load_config(config_path)
    controller_config.validate_config(config)
    state_dir=Path(config.get("state_dir",str(DEFAULT_STATE))).expanduser().resolve()
    if state_dir != DEFAULT_STATE:
        raise controller_base.ControllerError(f"Controller state_dir must be {DEFAULT_STATE}")
    configured_wrapper=Path(config.get("wrapper",str(INSTALL_ROOT/"opencode-project-safe.py"))).expanduser().resolve()
    if configured_wrapper != INSTALL_ROOT/"opencode-project-safe.py":
        raise controller_base.ControllerError(f"Controller wrapper must remain inside {INSTALL_ROOT}")
    state_dir.mkdir(mode=0o700,parents=True,exist_ok=True)
    config["state_dir"]=str(state_dir)
    config.setdefault("wrapper",str(INSTALL_ROOT/"opencode-project-safe.py"))
    config["opencode"]=controller_config.resolve_opencode(config)
    workers=[p for p in config["projects"] if p.get("enabled",True)]
    if args.check:
        for p in workers:
            worker=ProjectWorker(p,config,threading.Event(),threading.Lock())
            worker.validate(ignore_conflicts=True)
            controller_base.LOG.info("validated %s repo=%s project=%s/%s checkout=%s",p["name"],p["repo"],p["project_owner"],p["project_number"],p["directory"])
        try:
            check_storage_readiness(state_dir,config)
        except storage.StorageError as exc:
            controller_base.LOG.critical("storage check failed; nothing was activated or written: %s",exc)
            return 2
        return 0
    # Running workers validate independently with persistent backoff. A
    # temporary GitHub outage must not kill the whole process or other repos.
    lock=state_dir/"controller.lock"
    lockfile=lock.open("a+")
    try: acquire_controller_lock(lockfile)
    except controller_base.ControllerError: lockfile.close(); raise
    stop=threading.Event(); quota_lock=threading.Lock()
    # A marker from a previous process is never valid for this one: remove it before any startup work.
    (state_dir/controller_activation.CONTROLLER_READY).unlink(missing_ok=True)
    admission=lambda: controller_activation.drain_requested(state_dir, controller_activation.INSTALL_ROOT_LOCK)
    # Startup decision (D6), once per process. Active: activation runs inside the fatal-path try below.
    # Candidate: validate only; no activation, no writes, no workers, no quota coordinator, no quota tick.
    github_store=None; quota=probe_adapter=None
    candidate=storage.transition_pending(INSTALL_ROOT) is not None or controller_activation.lifecycle_lock_held(controller_activation.INSTALL_ROOT_LOCK)
    if candidate:
        try:
            check_storage_readiness(state_dir,config)
        except storage.StorageError as exc:
            controller_base.LOG.critical("candidate storage check failed; no readiness published: %s",exc)
            learning.Runtime(state_dir).record("failed",failure=exc)  # a failed exit is never a clean stop
            lockfile.close()
            return 2
        github_api.API.configure(None,stop=stop,admission=admission)  # GitHub budget in memory only
        controller_base.LOG.info("candidate mode: no workers until the version transition clears")

    def probe_mutation_allowed():
        return not stop.is_set() and not controller_activation.drain_requested(state_dir)

    def stop_signal(signum,frame):
        controller_base.LOG.warning("received signal %s; stopping workers and preserving checkpoints",signum)
        stop.set()
    signal.signal(signal.SIGINT,stop_signal);signal.signal(signal.SIGTERM,stop_signal)
    runtime=learning.Runtime(state_dir)
    threads=[]
    running=[]
    failed=False; failure=None; clean=False  # clean: set only when the loop ends normally on stop

    def start_workers():
        """The only worker-start path: startup (active) and the loop (after a transition clears) both call it."""
        for project in workers:
            worker=ProjectWorker(project,config,stop,quota_lock)
            running.append(worker)
            thread=threading.Thread(target=worker.run,name=worker.state.name,daemon=False)
            threads.append(thread);thread.start()
    try:
        if not candidate:
            try:
                github_store,quota,probe_adapter=become_active(state_dir,config,stop,quota_lock,workers,admission)
            except controller_activation.ActivationBusy:
                # Startup lost the race to an operation: stay a candidate and let the loop activate later.
                # The same candidate gate as startup (above): its storage check, exit 2 on failure, then the GitHub budget.
                controller_base.LOG.info("startup activation waits: lifecycle.lock is held; staying a candidate")
                try:
                    check_storage_readiness(state_dir,config)
                except storage.StorageError as exc:
                    controller_base.LOG.critical("candidate storage check failed; no readiness published: %s",exc)
                    runtime.record("failed",failure=exc)  # a failed exit is never a clean stop
                    lockfile.close()
                    return 2
                github_api.API.configure(None,stop=stop,admission=admission)  # GitHub budget in memory only
                candidate=True
        runtime.metric(False)
        runtime.startup()
        runtime.metric(True)
        config["_memory_runtime"]=runtime
        if not candidate:
            start_workers()
        next_memory_check=time.monotonic()+30
        next_quota_check=0.0
        previous_quota_status="clear"
        published=False
        while not stop.is_set():
            # Startup readiness, once per process: reaching this loop means Engram started. A candidate has no
            # workers to wait for; an active process waits for every enabled worker to initialize. Once published,
            # the marker stays for the process (never withdrawn or rewritten by the loop).
            if not published:
                published=controller_activation.sync_controller_ready(state_dir,running,config_sha256)
            stop.wait(5)
            if stop.is_set(): break
            if candidate and storage.transition_pending(INSTALL_ROOT) is None:
                # The transition cleared: activate in-process, then start workers. Failure is the fatal path.
                # A held lifecycle.lock (a rollback or update has begun) keeps the candidate and retries next loop.
                try:
                    github_store,quota,probe_adapter=become_active(state_dir,config,stop,quota_lock,workers,admission)
                except controller_activation.ActivationBusy:
                    controller_base.LOG.info("activation waits: lifecycle.lock is held; staying a candidate")
                else:
                    candidate=False
                    start_workers()
            # Publish drain.ready only after every worker has parked (see ProjectWorker.run). A candidate has no
            # workers and admits nothing, so an empty set is truthfully parked; a live request implies the lock is held.
            controller_activation.sync_drain_ready(state_dir,running)
            full=time.monotonic()>=next_memory_check
            if not runtime.verify(stop,full=full): break  # stop during bounded recovery; exhaustion raises below
            if stop.is_set(): break
            if full: next_memory_check=time.monotonic()+30
            # A candidate has no quota coordinator and runs no quota tick until activation.
            if quota is not None:
                next_quota_check,quota_status=controller_quota.shared_quota_step(quota,probe_adapter,next_check=next_quota_check,
                                                                now=time.monotonic(),allow_mutation=probe_mutation_allowed,
                                                                previous_status=previous_quota_status)
                if quota_status is not None:
                    if quota_status!=previous_quota_status:
                        # One line per transition; the adapter diagnostic is a fixed, sanitized reason.
                        reason=getattr(probe_adapter,"diagnostic",None)
                        controller_base.LOG.info("shared AI availability: %s%s",quota_status,f" ({reason})" if reason else "")
                    # Every tick updates the status, so the next early-tick decision and the log see the last tick.
                    previous_quota_status=quota_status
            if any(not t.is_alive() for t in threads):
                raise controller_base.ControllerError("A worker exited unexpectedly")
        clean=True
    except Exception as exc:
        failed=True; failure=exc
        learning.record_failure(runtime.failed)  # untagged: the shutdown path is fail-closed
        controller_base.LOG.critical("MEMORY/CONTROLLER BLOCKED; stopping all development, preserving checkpoints: %s",exc)
    finally:
        # Invalidate readiness first: a shutting-down or failed controller must never look ready.
        (state_dir/controller_activation.CONTROLLER_READY).unlink(missing_ok=True)
        stop.set()
        try: runtime.metric(False)
        except OSError: controller_base.LOG.exception("Cannot write memory health metric")
        for t in threads: t.join()
        # A candidate never interrupts at a failed boot: it has no workers and owns no sessions. Any live session
        # belongs to the previous (v1.0.0) process, which still owns it. Interruption is active-only.
        if failed and not candidate and (state_dir/storage.DB_NAME).exists():
            _interrupt_owned_at_failed_boot(workers, config, stop, quota_lock)
        for worker in running:
            try: worker.close()
            except Exception: controller_base.LOG.exception("%s: close failed at shutdown",worker.state.name)
        try: runtime.close()
        except Exception: controller_base.LOG.exception("memory runtime close failed at shutdown")
        # After close, so the record names no Engram child. A failure the runtime already recorded keeps its class.
        if failed: runtime.record("failed",failure=None if runtime.phase=="failed" else failure)
        elif clean: runtime.record("stopped")
        # Neither: an exit that never reached the loop was recorded as failed above (the candidate return 2 paths).
        if quota is not None: quota.close()
        if github_store is not None: github_store.close()
        lockfile.close()
    return 70 if failed else 0


if __name__=="__main__":
    try:sys.exit(main())
    except controller_base.GitHubRateLimited as exc:
        until=datetime.fromtimestamp(exc.until,timezone.utc).isoformat(timespec="seconds")
        print(f"[autonomous-dev] GitHub rate limited until {until}: {exc.reason or exc.scope}",file=sys.stderr)
        sys.exit(75)  # EX_TEMPFAIL: transient, not a configuration error
    except (controller_base.ControllerError,ValueError,KeyError,storage.StorageError) as exc:
        print(f"[autonomous-dev] CONFIGURATION ERROR: {exc}",file=sys.stderr)
        sys.exit(2)
