"""Operator recovery requests of one project: the request file and its processing."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3

import lifecycle
import storage
import controller_base
import controller_activation


class RecoveryMailbox:
    """The operator recovery request file of one project: read, match, answer and consume."""

    def __init__(self,state):
        self.state=state
        self.stuck_recovery_identity=None  # mailbox entry we could not remove: ignored until its identity changes

    @property
    def recovery_request_path(self) -> Path:
        return lifecycle.recovery_paths(self.state.state_home,self.state.name)[0]

    def recovery_entry_identity(self):
        """(st_ino, st_mtime_ns, st_size) of the mailbox entry, or None when absent or unreadable."""
        try:
            st=os.lstat(self.recovery_request_path)
        except OSError:
            return None
        return (st.st_ino,st.st_mtime_ns,st.st_size)

    def recovery_request_pending(self) -> bool:
        """True when a request entry (of any validity) exists and is not one this worker already failed to remove.

        An entry that could not be removed is remembered by identity (inode, mtime, size). It stays non-pending until
        its identity changes, so run() and _idle_wait never spin on it.
        """
        try:
            if not os.path.lexists(self.recovery_request_path):
                return False
        except OSError:
            return False
        identity=self.recovery_entry_identity()
        return identity is None or identity!=self.stuck_recovery_identity

    def write_recovery_result(self, nonce: str|None, status: str, message: str):
        """Shared result writer (lifecycle.write_recovery_result). A write failure is logged and never raised."""
        try:
            lifecycle.write_recovery_result(self.state.state_home,self.state.name,nonce,status,message)
        except (OSError,lifecycle.LifecycleError) as exc:
            controller_base.LOG.warning("%s: recovery result not written: %s",self.state.name,exc)

    def read_recovery_request(self) -> tuple[dict|None,str|None]:
        """Shared strict reader (lifecycle.read_recovery_request): (request, None) or (None, bounded reason)."""
        return lifecycle.read_recovery_request(self.state.state_home,self.state.name)

    def request_stops_wrapper(self) -> bool|None:
        """True only for a strictly valid request whose binding matches the live task now. Never raises.

        A malformed, stale or mismatched request never stops a running execution: it is rejected later, with
        nothing interrupted. None means the check itself failed (e.g. a busy database); the caller retries it.
        """
        try:
            request,_=self.read_recovery_request()
            return request is not None and self.recovery_binding_matches(request) is None
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError):
            return None

    def recovery_binding_matches(self, request: dict) -> str|None:
        """None when the request still binds to the live task (and marker); otherwise a bounded rejection reason."""
        checkpoint=self.state.load_checkpoint()
        if not checkpoint:
            return "no unfinished task"
        task=request["task"]
        if (checkpoint.get("kind"),checkpoint.get("number"))!=(task["kind"],task["number"]):
            return "task changed"
        if float(checkpoint.get("started") or 0)!=float(task["started"]):
            return "task was re-created"
        marker=self.state.marker()
        bound=request.get("execution")
        if bound is None:
            # Bound to "no execution": any marker now is a new run that started after the request.
            if marker is not None:
                return "execution changed (a new run started after the request)"
            return None
        if marker is None:
            return "execution finished"
        # Stable fields only: started is required; the guard fills in session_id/title after the marker exists, so
        # those are compared only when the request recorded a non-null value.
        if float(marker.get("started") or 0)!=float(bound["started"] or 0):
            return "execution changed"
        for field in ("session_id","title"):
            if bound.get(field) is not None and marker.get(field)!=bound[field]:
                return "execution changed"
        return None

    def consume_recovery_request(self, nonce: str|None):
        """Remove the request file after its outcome is recorded. Only the file with this nonce is removed."""
        identity=self.recovery_entry_identity()
        try:
            current,_=self.read_recovery_request()
            # Remove a malformed file, or the valid file with this nonce. A newer valid request stays for its own pass.
            if current is None or nonce is None or current.get("nonce")==nonce:
                self.recovery_request_path.unlink(missing_ok=True)
        except OSError as exc:
            # The entry stays: remember its identity so passes and waits do not spin on it. A changed entry is pending.
            self.stuck_recovery_identity=identity
            controller_base.LOG.warning("%s: recovery request not removed (ignored until it changes): %s",self.state.name,exc)


class RecoveryRequests:
    """Carries out one operator recovery request against the owned execution."""

    def __init__(self,state,mailbox,execution):
        self.state=state
        self.mailbox=mailbox
        self.execution=execution

    def process_recovery_request(self):
        """Process one pending operator request. Never raises: every outcome is recorded in recovery.result.

        Called only from run(), inside its try block after the one-time startup validate (directly, or on the pass after
        RecoveryInterrupted makes the loop continue). A request is never processed while the controller is stopping.

        Order: stop a live guard group (fail closed), --interrupt-owned (rc 0 required), then retire_root(). Any failure
        keeps the checkpoint and marker and leaves retry/backoff untouched. Shared quota, drain, GitHub cooldowns and
        review/CI evidence are never touched here.
        """
        if self.state.stop.is_set():
            return  # shutdown: leave the request pending for the next controller start
        request,reason=self.mailbox.read_recovery_request()
        if request is None:
            self.mailbox.write_recovery_result(None,"rejected",f"request rejected: {reason}")
            self.mailbox.consume_recovery_request(None)
            return
        nonce=request["nonce"]
        self.mailbox.write_recovery_result(nonce,"in-progress","recovery accepted; verifying the bound task")
        try:
            self._process_bound_request(request)
        except controller_base.RecoveryStateUpdateFailed as exc:
            controller_base.LOG.critical("%s: recovery stopped the old execution but the checkpoint update failed: %s",self.state.name,exc)
            self.mailbox.write_recovery_result(nonce,"failed",f"recovery failed: {str(exc)[:240]}")
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            controller_base.LOG.warning("%s: recovery failed, checkpoint and marker retained: %s",self.state.name,exc)
            self.mailbox.write_recovery_result(nonce,"failed",f"recovery failed; checkpoint and marker kept: {str(exc)[:200]}")
        finally:
            self.mailbox.consume_recovery_request(nonce)

    def _process_bound_request(self, request: dict):
        nonce=request["nonce"]
        rejection=self.mailbox.recovery_binding_matches(request)
        if rejection:
            self.mailbox.write_recovery_result(nonce,"rejected",f"request rejected: {rejection}; nothing was interrupted or changed")
            return
        if self.state.legacy_hold_reason():
            self.mailbox.write_recovery_result(nonce,"rejected","request rejected: the project's V1.1 session is named by the "
                                       "pending retirement request; nothing was interrupted or changed")
            return
        marker=self.state.marker()
        if marker is not None:
            observed=self.execution.observe_pending()
            if observed["state"]=="settled":
                # Nothing is interrupted or retired. Only the local retry and backoff are cleared, so reconciliation
                # is not delayed by them; the checkpoint, marker and recovery record are left to reconciliation.
                checkpoint=self.state.load_checkpoint()
                if checkpoint:
                    self.state.clear_retry(f"{checkpoint['kind']}:{checkpoint['number']}")
                self.state.worker_success()
                self.mailbox.write_recovery_result(nonce,"completed",self.honest_outcome_message(
                    "work already completed; reconciliation takes over, nothing interrupted"))
                return
            guard_problem=self.execution.terminate_guard_group(marker)
            if guard_problem:
                raise controller_base.ControllerError(guard_problem)
            if observed["state"]=="unstarted":
                # No turn was admitted (the session id may be preallocated). The wrapper's --clear-unstarted re-verifies
                # that nothing ran and only then removes the marker; a stopped guard may already have removed it.
                if self.state.has_marker():
                    self.execution.clear_unstarted_marker()
                self._resume_same_task(nonce,"no OpenCode turn had started; marker cleared and the same task resumes")
                return
            self.execution.interrupt_owned_execution()
            self.execution.retire_root()
            self._resume_same_task(nonce,"owned execution stopped and retired; same task resumes with a fresh root")
            return
        self._resume_same_task(nonce,"no execution was running; same task resumes")

    def _resume_same_task(self, nonce: str, detail: str):
        """Only after a verified stop: keep the checkpoint, resume the same task, clear local retry/backoff only."""
        try:
            checkpoint=self.state.load_checkpoint()
            checkpoint["retry_same_task"]=True
            # One transaction: the same-task resume, the cleared recovery record and the local retry/backoff agree.
            with self.state.db.write() as tx:
                tx.save_checkpoint(self.state.name,{k: v for k, v in checkpoint.items() if k != "revision"})
                tx.set_recovery(self.state.name,None)
                tx.clear_retry(self.state.name,checkpoint["kind"],int(checkpoint["number"]))
                # The operator asked for another attempt: a stall block (issue #349) must not swallow it.
                tx.save_progress(self.state.name,None,None,None)
                tx.set_backoff(self.state.name,failures=0,until=0.0,reason="")
        except (storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            # The old execution is already stopped (and its root retired when one existed): never claim it was kept.
            raise controller_base.RecoveryStateUpdateFailed(f"recovery step done (any old root is already retired); checkpoint update failed: {str(exc)[:160]}") from exc
        message=self.honest_outcome_message(detail)
        self.mailbox.write_recovery_result(nonce,"completed",message)

    def honest_outcome_message(self, detail: str) -> str:
        """Say what is still blocked. Recovery never claims development resumed while a shared gate holds."""
        blockers=[]
        try:
            if self.state.quota_blocked(): blockers.append("the shared AI availability check is pending")
            if controller_activation.drain_requested(self.state.state_home,self.state.lock_path): blockers.append("a live drain is requested")
            runtime=self.state.db.load_runtime(self.state.name)
            if runtime.get("unsafe_pgid"): blockers.append("an unsafe process group is pending")
            if runtime.get("memory_interrupt_pending"): blockers.append("a memory interrupt is pending")
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError):
            # Best effort only: the recovery already happened, so this read never turns the outcome into a failure.
            return f"{detail}; shared gates could not be read, so development may still be blocked"
        if blockers:
            return f"{detail}; development is still blocked: {', '.join(blockers)}"
        return f"{detail}; the task resumes on the next pass"
