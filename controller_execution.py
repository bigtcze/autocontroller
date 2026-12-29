"""The owned agent execution of one project: start, observation, interruption and retirement."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

import ai_quota
import lifecycle
import managed_runtime
import memory as learning
import storage
import controller_base
import controller_github
import controller_quota
import controller_activation

# --retire-timed-out-root exit code (issue #260): the wrapper verified the recovery root stopped but kept its marker
# because the checkout is detached or mid-operation. Must match RETIRE_CHECKOUT_REFUSED in guard_pending.py.
RETIRE_CHECKOUT_REFUSED = 3
# #338: how long a wrapper exit by SIGTERM waits for the controller's own stop (signal delivery ordering under systemd's
# control-group stop). A real stop sets the event at once and the wait returns early, so this bounds only a failure.
STOP_SIGNAL_GRACE_SECONDS = 2


class Execution:
    """Runs, observes, interrupts and retires the one owned agent execution of a project."""
    RECOVERY_PHASES = ("code", "repair")

    def __init__(self,state,checkout,stall,budget,mailbox):
        self.state=state
        self.checkout=checkout
        self.stall=stall
        self.budget=budget
        self.mailbox=mailbox
        self.current=None
        # Set by run_wrapper when its run's AI failure repeats an already-reported failure of the same root (the
        # availability check had succeeded in between). Only such a repeat is a project-level failure.
        self.repeated_ai_failure=False
        # Set by run_wrapper when its run admitted a same-root recovery turn (issue #258): an unrepaired checkout after
        # that turn takes the retry backoff, not a deferral.
        self.recovery_turn_admitted=False

    def start_repair_env(self) -> dict:
        """Issue #258: the wrapper may start a run on a detached HEAD or an unfinished Git operation only when the owned
        checkpoint is in a recovery phase (code or repair) and owns a PR (`pr_number`, which includes Renovate's merge
        checkpoint once its PR is in repair). Any other checkpoint is refused, with no repair env."""
        owned = self.state.load_checkpoint()
        if owned.get("phase") in self.RECOVERY_PHASES and owned.get("pr_number"):
            return {"AUTONOMY_REPAIR_CHECKOUT": "1"}
        return {}

    def observe_pending(self) -> dict:
        """Reconcile only wrapper-owned native state, never ordinary agent output."""
        raw=controller_github.command([sys.executable,self.state.wrapper,"--observe-pending"],cwd=self.state.directory,
                    env={**self.state.env(),**self.start_repair_env()},timeout=90)
        try:
            observation=json.loads(raw)
            if not isinstance(observation,dict) or observation.get("state") not in {
                    "active","unresolved","stopped","settled","unstarted"}:
                raise ValueError("bad state")
            evidence=observation["evidence"]
            if not isinstance(evidence,list) or not isinstance(observation.get("text",""),str):
                raise ValueError("bad payload")
            attempt_id=observation.get("attempt_id")
            reports,unresolved,malformed=[],[],[]
            unresolved_ids=observation.get("unresolved_identities", [])
            malformed_ids=observation.get("malformed_identities", [])
            if (not isinstance(unresolved_ids,list) or
                    any(not isinstance(identity,str) or not identity for identity in unresolved_ids) or
                    not isinstance(malformed_ids,list) or
                    any(not isinstance(identity,str) or not identity for identity in malformed_ids)):
                raise ValueError("bad quota identity classifications")
            unresolved.extend(unresolved_ids)
            malformed.extend(malformed_ids)
            if (evidence or unresolved or malformed) and (not isinstance(attempt_id,str) or not attempt_id):
                raise ValueError("quota observation is not attempt-scoped")
            for row in evidence:
                session,turn=row["session_id"],row["turn_id"]
                identity=f"{session}/{turn}"
                if (not all(isinstance(part,str) and part for part in (session,turn)) or
                        not isinstance(row.get("error_type"),str) or not row["error_type"] or
                        type(row.get("malformed_variant", False)) is not bool):
                    raise ValueError("bad native quota evidence")
                if row.get("malformed_variant"):
                    # A malformed variant is fail-closed and never attributable to any model.
                    malformed.append(identity)
                    continue
                model=ai_quota.ref_identity({"providerID":row.get("provider_id"),"id":row.get("model_id"),
                                             "variant":row.get("variant")})
                if model is None:
                    unresolved.append(identity)
                else:
                    reports.append({"model":model,"terminal_id":identity})
        except (ValueError,TypeError,KeyError) as exc:
            raise controller_base.ControllerError("Invalid OpenCode pending observation; checkpoint retained") from exc
        source=f"project:{self.state.name}"
        changed=False
        if evidence or unresolved or malformed:
            changed=self.state.quota.report_project_observation(source,attempt_id,reports,unresolved,
                                                           malformed=malformed,resolves_legacy=True)
        if evidence:
            checkpoint=self.state.load_checkpoint()
            if checkpoint and not checkpoint.get("retry_same_task"):
                checkpoint["retry_same_task"]=True
                self.state.save_checkpoint(checkpoint)
        if changed:
            named=sorted({controller_quota._sanitized_error_type(row["error_type"]) for row in evidence})
            detail=f" ({', '.join(named)})" if named else ""
            controller_base.LOG.warning("%s: owned OpenCode AI execution failed%s; new AI work is paused until the availability check succeeds",
                        self.state.name,detail)
        return observation

    def enforce_pending_deadline(self) -> int:
        """Stop and retire an owned pending attempt whose wall-clock budget expired.

        Returns the poll cadence. The attempt start is the marker's last_resume (a recovery turn the wrapper admitted)
        else its started time; polling, restarts and adoption do not move it. The budget is the one run_wrapper applies.
        An unverified stop or retire raises ControllerError and keeps the checkpoint and marker. A verified retire whose
        same-task resume record fails raises RecoveryStateUpdateFailed (the retirement may already have released the
        marker, so nothing is claimed as retained). Either way no new work starts; the run loop backs off.
        """
        if self.state.stop.is_set() or controller_activation.drain_requested(self.state.state_home, self.state.lock_path):
            return controller_base.QUOTA_POLL_SECONDS
        checkpoint = self.state.load_checkpoint()
        marker = self.state.marker()
        if not checkpoint or marker is None:
            return controller_base.QUOTA_POLL_SECONDS
        key = f"{checkpoint['kind']}:{checkpoint['number']}"
        try:
            if checkpoint.get("kind") == "selection":
                budget = int(self.state.global_cfg.get("selection_timeout_seconds", 900))
            else:
                budget = int(self.state.global_cfg.get("cycle_timeout_seconds", 14400))
            start = marker.get("last_resume") if marker.get("last_resume") is not None else marker.get("started")
            if not isinstance(start, (int, float)) or isinstance(start, bool) or not 0 < start < float("inf"):
                self.state.notice("pending-deadline", "owned OpenCode execution has no valid start time; deadline not enforced, checkpoint retained")
                return controller_base.QUOTA_POLL_SECONDS
            if time.time() - start < budget:
                # Progress never extends the absolute budget: only a verified model stall may end the attempt early.
                stall = self.stall.stall_check()
                if stall is None:
                    return controller_base.QUOTA_POLL_SECONDS
                notice_key = "model-stall"
                notice_text = f"owned OpenCode model request stalled; stopping it: {stall}"
                reason = stall
            else:
                notice_key = "pending-deadline"
                notice_text = f"owned OpenCode execution exceeded its {budget}s deadline; stopping it"
                reason = f"OpenCode deadline of {budget}s exceeded; owned root stopped and retired"
        except (controller_base.ControllerError, storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self.state.notice("pending-deadline-failed", "owned execution could not be stopped or retired; "
                                                   "checkpoint and marker retained, no new work")
            raise controller_base.ControllerError(f"owned execution could not be stopped or retired: {str(exc)[:200]}") from exc
        self.stop_and_retire_pending(checkpoint, key, marker, reason, notice_key=notice_key, notice_text=notice_text)
        return controller_base.QUOTA_POLL_SECONDS

    def stop_and_retire_pending(self, checkpoint: dict, key: str, marker: dict, reason: str, *,
                                notice_key: str, notice_text: str) -> None:
        """Shared tail of the deadline and the model-stall recovery: stop the group, interrupt, re-observe, retire.

        A settled re-observation wins: nothing is retired and reconciliation takes over. Otherwise the same-task resume
        is recorded and the retry backoff is set with the given reason. Raises as enforce_pending_deadline documents.
        """
        try:
            self.state.notice(notice_key, notice_text)
            guard_problem = self.terminate_guard_group(marker)
            if guard_problem:
                raise controller_base.ControllerError(guard_problem)
            self.interrupt_owned_execution()
            if self.observe_pending()["state"] == "settled":
                # Normal completion won the race: nothing is retired, reconciliation takes over.
                return
            self.retire_root()
        except (controller_base.ControllerError, storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self.state.notice(f"{notice_key}-failed", "owned execution could not be stopped or retired; "
                                                "checkpoint and marker retained, no new work")
            raise controller_base.ControllerError(f"owned execution could not be stopped or retired: {str(exc)[:200]}") from exc
        try:
            # The root is verifiably retired: the next pass starts a fresh root for the same task after the backoff.
            self.state.save_checkpoint({**checkpoint, "retry_same_task": True})
            self.state.retry(key, reason, min_seconds=900)
        except (controller_base.ControllerError, storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            # Honest: the old root is already retired; only the same-task resume record failed (as the operator path).
            self.state.notice(f"{notice_key}-failed", "owned root retired but the same-task resume could not be recorded")
            raise controller_base.RecoveryStateUpdateFailed(f"owned root retired; same-task resume not recorded: {str(exc)[:160]}") from exc

    def wrapper_failed(self) -> bool:
        """Return whether failure handling must defer to the already-owned execution."""
        try:
            if self.state.legacy_hold_reason():
                return True  # defer to the held V1.1 session: never observed here, and not a clean failure
            if self.state.roles_unassigned_reason():
                # #127 F/D1: run_wrapper refuses with 76 (PAUSE_EXIT) before it starts anything, held marker or not. The refusal is a
                # pause, so it is deferred whatever a held marker would observe (a stopped root is not a failure here).
                return True
            if not self.state.has_marker():
                return bool(self.state.quota_blocked() or controller_activation.drain_requested(self.state.state_home,self.state.lock_path))
            observation=self.observe_pending()
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error):
            self.state.notice("pending-observation","OpenCode pending execution could not be verified; checkpoint retained")
            return True
        if self.repeated_ai_failure and observation["state"] not in {"active","settled"}:
            # A repeated project failure is a real retry: the caller records it once, and the checkpoint, marker and root stay.
            return False
        if (self.recovery_turn_admitted and not self.state.quota_blocked() and observation["state"]=="settled"
                and observation.get("repository_problem")):
            # Issue #258: a recovery turn settled but left the checkout unsafe. Nothing else will change it, so the caller
            # records the exponential retry backoff (the paid turn waits for it) instead of deferring the same turn again.
            return False
        return self.state.quota_blocked() or observation["state"] in {"active","settled","unresolved"}

    def prune_logs(self):
        """Bound persistent cycle logs by age, count and total bytes."""
        folder=self.state.pdir/"logs"
        if not folder.exists(): return
        keep_count=int(self.state.global_cfg.get("log_keep_count",200))
        max_age=int(self.state.global_cfg.get("log_keep_days",30))*86400
        max_bytes=int(self.state.global_cfg.get("log_max_bytes",2*1024*1024*1024))
        now=time.time();total=0
        logs=sorted((p for p in folder.glob("*.log") if p.is_file() and not p.is_symlink()),
                    key=lambda p:p.stat().st_mtime,reverse=True)
        for index,path in enumerate(logs):
            size=path.stat().st_size
            if index>0 and (index>=keep_count or now-path.stat().st_mtime>max_age or total+size>max_bytes):
                path.unlink(missing_ok=True)
            else:
                total+=size

    @staticmethod
    def group_alive(pgid:int)->bool:
        """Linux /proc check: ignore zombies, but never overlap live children."""
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                raw=(proc/"stat").read_text()
                fields=raw.rsplit(") ",1)[1].split()
                if int(fields[2])==pgid and fields[0] not in ("Z","X"):
                    return True
            except (FileNotFoundError,ProcessLookupError):
                continue
            except (PermissionError,IndexError,ValueError) as exc:
                raise controller_base.FatalWorkerError(f"Cannot safely inspect process group {pgid}: {exc}") from exc
        return False

    def drain_group(self,pgid:int,grace:int=30):
        deadline=time.monotonic()+int(self.state.global_cfg.get("drain_timeout_seconds",600))
        while self.group_alive(pgid) and time.monotonic()<deadline and not self.state.stop.is_set():
            self.state.stop.wait(2)
        if not self.group_alive(pgid):
            return
        controller_base.LOG.warning("%s process group %s still active; stopping descendants",self.state.name,pgid)
        try: os.killpg(pgid,signal.SIGTERM)
        except ProcessLookupError: pass
        end=time.monotonic()+grace
        while self.group_alive(pgid) and time.monotonic()<end:
            time.sleep(0.5)
        if self.group_alive(pgid):
            try: os.killpg(pgid,signal.SIGKILL)
            except ProcessLookupError: pass
            time.sleep(1)
        if self.group_alive(pgid):
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            with self.state.db.write() as tx:
                tx.set_runtime(self.state.name,{"unsafe_pgid":pgid,"unsafe_boot_id":boot})
            raise controller_base.FatalWorkerError(f"{self.state.name}: live process group {pgid} survived SIGKILL; refusing new work")

    def ensure_unsafe_group_gone(self):
        runtime=self.state.db.load_runtime(self.state.name)
        if not runtime.get("unsafe_pgid"):
            return
        try:
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError as exc:
            raise controller_base.FatalWorkerError("Cannot determine boot ID for unsafe process group") from exc
        if runtime.get("unsafe_boot_id")==boot and self.group_alive(int(runtime["unsafe_pgid"])):
            raise controller_base.FatalWorkerError(f"Process group {runtime['unsafe_pgid']} still alive; no new task allowed")
        with self.state.db.write() as tx:
            tx.set_runtime(self.state.name,{"unsafe_pgid":None,"unsafe_boot_id":None})
        self.state.notice("unsafe-cleared","previous unsafe process group is gone; resuming",warning=False)

    def set_memory_interrupt(self, pending: bool):
        with self.state.db.write() as tx:
            tx.set_runtime(self.state.name,{"memory_interrupt_pending":1 if pending else 0})

    def interrupt_memory_session(self):
        # #127 V2 2d (G1): a V1.1 marker the pending retirement request names is never interrupted here, on any path
        # (failed boot, a running cycle's stop, or one_iteration). The hold check runs before any flag or wrapper call.
        if self.state.legacy_hold_reason():
            return
        if not self.state.has_marker():
            self.set_memory_interrupt(False)
            return
        self.set_memory_interrupt(True)
        try:
            result=subprocess.run([sys.executable,self.state.wrapper,"--interrupt-owned"],cwd=self.state.directory,
                                  env=self.state.env(),capture_output=True,text=True,timeout=45)
            if result.returncode: raise controller_base.ControllerError("OpenCode interrupt not verified")
        except Exception as exc:
            controller_base.LOG.critical("%s: cannot verify interruption of owned OpenCode session; checkpoint retained: %s",self.state.name,exc)
            self.set_memory_interrupt(True)
            return
        self.set_memory_interrupt(False)

    def memory_gate(self):
        if self.state.stop.is_set():
            raise controller_base.ControllerError("Controller stopping; no new work")
        runtime=self.state.global_cfg.get("_memory_runtime")
        if runtime is not None:
            try:
                # Waits out bounded recovery (issue #134); admission is paused while it runs.
                if not runtime.verify(self.state.stop): raise controller_base.ControllerError("Controller stopping; no new work")
            except learning.MemoryError:
                learning.record_failure(runtime.failed)  # untagged: an integrity or exhausted failure is never transient
                raise

    def guard_owned(self, pid: int) -> bool:
        """True only when pid leads its own group and belongs to this project (environ name and cwd). Never raises."""
        try:
            if os.getpgid(pid)!=pid:
                return False
            environ=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            if f"AUTONOMY_PROJECT_NAME={self.state.name}".encode() not in environ:
                return False
            return Path(f"/proc/{pid}/cwd").resolve()==self.state.directory.resolve()
        except OSError:
            return False

    def terminate_guard_group(self, marker: dict) -> str|None:
        """Stop a live guard process group (pgid == pid) without the drain wait. None when gone; a reason when not verified.

        Liveness is lifecycle.guard_liveness (the shared rule: pid, boot_id, then the guard's cmdline). 'unknown' fails
        closed; only a 'live' verdict is signalled. Never signals our own running wrapper (self.current).
        """
        pid=marker.get("pid")
        if not isinstance(pid,int) or isinstance(pid,bool) or pid<=0:
            return "guard pid unknown; execution not verified" if marker.get("status")!="settled" else None
        if self.current is not None and self.current.pid==pid:
            return "guard is the current wrapper process"
        verdict=lifecycle.guard_liveness(marker)
        if verdict=="unknown":
            return "guard liveness not verified"
        if verdict!="live":
            return None
        # Pid reuse must not reach another project's guard: the group leader, the project name in its environment, and
        # its working directory must all match before any signal. An unreadable value fails closed, never as "gone".
        if not self.guard_owned(pid):
            return "guard ownership not verified"
        for sig,wait in ((signal.SIGTERM,10),(signal.SIGKILL,5)):
            try: os.killpg(pid,sig)
            except ProcessLookupError: pass
            except PermissionError: return "guard group not signalable; not verified stopped"
            deadline=time.monotonic()+wait
            while self.group_alive(pid) and time.monotonic()<deadline:
                time.sleep(0.5)
            if not self.group_alive(pid):
                return None
        return "guard process group survived SIGKILL; not verified stopped"

    def run_wrapper(self,prompt:str,kind:str,number:int,phase:str="code",timeout_seconds:int|None=None,
                    phase_rejection:str="")->tuple[int,str]:
        """One process group per cycle. Preserve wrapper checkpoint on termination."""
        self.repeated_ai_failure=False
        self.recovery_turn_admitted=False
        if self.state.quota_blocked() or self.state.stop.is_set() or controller_activation.drain_requested(self.state.state_home,self.state.lock_path):
            return 75,"paid project dispatch deferred"
        if self.state.roles_unassigned_reason():
            # #127 slice 2 B1: no paid run while a native role has no model. Nothing is started, so nothing is retried.
            return managed_runtime.PAUSE_EXIT,"paid project dispatch deferred: native roles without a model"
        if self.mailbox.recovery_request_pending():
            # No new run while an operator request waits: nothing was started, so no retry or handoff applies.
            raise controller_base.RecoveryInterrupted("operator recovery request pending; no new run started")
        self.checkout.ensure_commit_hook()
        logdir=self.state.pdir/"logs"
        logdir.mkdir(parents=True,exist_ok=True,mode=0o700)
        name=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+f"-{kind}-{number}-{time.time_ns()}.log"
        logfile=logdir/name
        env=self.state.env()
        env["AUTONOMY_PHASE"]=phase
        env.update(self.start_repair_env())
        self.memory_gate()
        recovering=self.state.has_marker()
        budgeted=recovering and phase in self.RECOVERY_PHASES
        if budgeted:
            self.budget.admit_recovery(kind,number,phase)
        if self.budget.fresh_root_due():
            # A recovery root timed out or proved ineffective: retire it (interrupt + verify) before any fresh root.
            retired=None
            try:
                retired=subprocess.run([sys.executable,self.state.wrapper,"--retire-timed-out-root"],cwd=self.state.directory,
                                       env=self.state.env(),capture_output=True,text=True,timeout=90)
                if retired.returncode: raise controller_base.ControllerError("timed-out root not retired")
                controller_base.LOG.info("%s: timed-out project recovery marker retired before fresh admission",self.state.name)
            except Exception as exc:
                # Exit 3 (#260): the root is stopped but the checkout is unsafe. A recovery phase repairs it on the same root.
                checkout_refused=(retired is not None and retired.returncode==RETIRE_CHECKOUT_REFUSED
                                  and phase in self.RECOVERY_PHASES)
                if self.budget.fresh_flag_is_budget() or checkout_refused:
                    # The request cannot be satisfied yet. Dropping the flag and the count lets the next admission
                    # continue the same root, which can repair the checkout.
                    self.budget.set_recovery_record(None)
                    controller_base.LOG.warning("%s: fresh-root request refused; budget reset, same-root recovery continues: %s",self.state.name,exc)
                    return 75,"fresh-root request refused; budget reset, same-root recovery retried"
                controller_base.LOG.critical("%s: timed-out recovery root not verified inactive; fresh root deferred, checkpoint retained: %s",self.state.name,exc)
                return 75,"previous root not verified inactive; fresh root deferred, checkpoint retained"
            recovering=self.state.has_marker()
            budgeted=False  # the retired root is gone: this admission is a fresh root, not a recovery attempt
            # Only a replaced root carries the failure context; the record is consumed either way.
            prompt=self.budget.consume_recovery_context(kind,number)+prompt
        elif not recovering:
            self.budget.set_recovery_record(None)
        # Read after any retirement, so a replaced root's turns are compared with its own count (the fresh root starts at 0).
        attempts_before=self.state.resume_attempts()
        if budgeted and phase_rejection:
            # A same-root recovery prompt is the wrapper's own, so the work prompt's feedback never reaches it.
            # A fresh root is not budgeted: it has the reason in its work prompt, and the wrapper checks its own state.
            env["AUTOCONTROLLER_PHASE_REJECTION"]=phase_rejection
        if self.state.global_cfg.get("_memory_runtime") is not None and phase != "selection":
            token=learning.grant(self.state.state_home,self.state.pdir,self.state.repo,kind,number,self.state.has_marker())
            instructions=learning.instruction(self.state.pdir,token)
            env["AUTOCONTROLLER_LEARNING_INSTRUCTIONS"]=instructions
            prompt+=instructions
        # Failure identities already reported for this run's root before the spawn: the basis of the repeat test.
        marker_before=self.state.marker() or {}
        root_id=marker_before.get("session_id") if isinstance(marker_before.get("session_id"),str) else None
        before=self.state.quota.project_failures(f"project:{self.state.name}",root_id) if root_id else frozenset()
        with logfile.open("w",encoding="utf-8") as output:
            os.chmod(logfile,0o600)
            oc_args = [sys.executable,self.state.wrapper,"run","--auto"]
            if self.state.global_cfg.get("agent","orchestrator"):
                oc_args += ["--agent",str(self.state.global_cfg.get("agent","orchestrator"))]
            oc_args += ["--title",f"{self.state.name} {kind} #{number}",prompt]
            process=subprocess.Popen(oc_args,cwd=self.state.directory,env=env,stdout=output,stderr=subprocess.STDOUT,
                                     start_new_session=True)
            controller_base.LOG.info("%s starting %s #%s pid=%s log=%s",self.state.name,kind,number,process.pid,logfile)
            self.current=process
            deadline=time.monotonic()+int(timeout_seconds or self.state.global_cfg.get("cycle_timeout_seconds",14400))
            stopped=False
            # The cause is decided once, when the loop stops the group, and branched on afterwards. Re-reading the clock
            # after the kill wait could misread an operator request as a timeout (or the reverse).
            stop_cause=None
            stall_reason=None
            try:
                request_seen=None  # identity of the last request entry evaluated; re-evaluated only when it changes
                operator_verdict=False
                while process.poll() is None:
                    if stop_cause is None:
                        if self.state.stop.is_set():
                            stop_cause="stop"
                        else:
                            identity=self.mailbox.recovery_entry_identity() if self.mailbox.recovery_request_pending() else None
                            if identity is not None and identity!=request_seen:
                                verdict=self.mailbox.request_stops_wrapper()
                                if verdict is not None:  # a failed check is retried on the next tick, not cached
                                    request_seen=identity
                                    operator_verdict=verdict
                            if operator_verdict:
                                stop_cause="operator"
                        if stop_cause is None and time.monotonic()>deadline:
                            stop_cause="deadline"
                        if stop_cause is None:
                            stall=self.stall.stall_check()
                            if stall is not None and not self.state.stop.is_set():  # a stop that arrived meanwhile wins
                                stall_reason=stall
                                stop_cause="stall"
                    if stop_cause is not None:
                        stopped=True
                        try: os.killpg(process.pid,signal.SIGTERM)
                        except ProcessLookupError: pass
                        try: process.wait(timeout=30)
                        except subprocess.TimeoutExpired:
                            try: os.killpg(process.pid,signal.SIGKILL)
                            except ProcessLookupError: pass
                            process.wait()
                        break
                    self.state.stop.wait(1)
                rc=process.wait()
                if stop_cause is None and rc==-signal.SIGTERM and not self.state.stop.is_set():
                    # #338: `systemctl stop` signals the wrapper and the controller together (KillMode=control-group). The
                    # wrapper has no handler, so it can exit -SIGTERM a moment before the controller's handler sets stop.
                    # Wait briefly for that stop; a SIGTERM exit with no stop after the wait is still a run failure.
                    self.state.stop.wait(STOP_SIGNAL_GRACE_SECONDS)
                self.drain_group(process.pid)
            finally:
                self.current=None
            if stop_cause is None and self.state.stop.is_set():
                # #338: the wrapper exited (its SIGTERM, or the group's) and the controller is stopping. That is the
                # operator stop, not a run failure: the stopped path below keeps the marker, interrupts the owned session
                # and returns 124, with no failure, retry, backoff or memory_gate refusal.
                stop_cause="stop"
                stopped=True
            if stop_cause=="operator":
                # Operator interruption: the group is stopped, and no failure, retry, handoff or fresh-root path runs.
                # The request itself is processed by run() (see RecoveryInterrupted).
                self.prune_logs()
                raise controller_base.RecoveryInterrupted("operator recovery request")
            if not self.state.has_marker():
                self.stall.stall_close()  # the owned execution ended: its event stream is no longer needed (issue #162)
            if self.state.global_cfg.get("_memory_runtime") is not None and not self.state.has_marker():
                self.clear_memory_grant()
            # A failed run reports its evidence before anything is counted. The first failure of a root closes the
            # gate for its own verification and costs nothing; only a repeat of an already-reported failure is a
            # project failure (flag). An observation that cannot be verified counts nothing.
            observation_failed=False
            if rc and stop_cause in (None,"deadline") and not self.state.stop.is_set() \
                    and not controller_activation.drain_requested(self.state.state_home,self.state.lock_path) and self.state.has_marker():
                try:
                    self.observe_pending()
                    new=(self.state.quota.project_failures(f"project:{self.state.name}",root_id)-before) if before else frozenset()
                    self.repeated_ai_failure=bool(before) and bool(new)
                except (controller_base.ControllerError,storage.StorageError,sqlite3.Error) as exc:
                    observation_failed=True
                    controller_base.LOG.warning("%s: AI failure observation not verified; nothing counted: %s",self.state.name,str(exc)[:200])
            # Only a turn the wrapper admitted is an attempt: it increments resume_attempts on the marker. A refusal
            # (quota evidence changed, root not stopped, API outage, live guard) changes nothing and counts nothing.
            self.recovery_turn_admitted=self.state.resume_attempts()>attempts_before
            if budgeted and self.recovery_turn_admitted and not self.state.stop.is_set() \
                    and not controller_activation.drain_requested(self.state.state_home,self.state.lock_path) and not observation_failed \
                    and (not self.state.quota_blocked() or self.repeated_ai_failure):
                self.budget.count_recovery_attempt(kind,number,phase)
            if stop_cause=="stall" and (self.state.stop.is_set() or controller_activation.drain_requested(self.state.state_home,self.state.lock_path)):
                # A stop or drain arrived while the group was being killed: the stall is not recovered here. The
                # ordinary stopped path below returns rc 124 and keeps the marker for the next pass.
                stop_cause="stop"
            if stop_cause=="stall":
                # Model stall: the group is stopped; the shared tail retires the root and records one retry. Callers
                # then see StallRecovered (a RecoveryInterrupted), so no second retry, handoff or fresh root runs.
                self.prune_logs()
                checkpoint=self.state.load_checkpoint()
                marker=self.state.marker()
                if not checkpoint or marker is None:
                    raise controller_base.ControllerError("model stall recovery has no checkpoint or marker; nothing retired, no new work")
                self.stop_and_retire_pending(checkpoint,f"{checkpoint['kind']}:{checkpoint['number']}",marker,stall_reason,
                                             notice_key="model-stall",
                                             notice_text=f"owned OpenCode model request stalled; stopping it: {stall_reason}")
                raise controller_base.StallRecovered(stall_reason)
            if stopped:
                self.prune_logs()
                if recovering and not self.state.stop.is_set() and self.state.has_marker():
                    # A recovery execution timed out: the next run starts a fresh root instead of resuming it.
                    self.budget.request_fresh_root("timeout")
                if self.state.stop.is_set() and self.state.global_cfg.get("_memory_runtime") is not None:
                    self.interrupt_memory_session()
                return 124,"terminated or timed out; checkpoint retained"
        self.memory_gate()
        # The log is read only for bounded error classification, not sent to journal.
        with logfile.open("rb") as stream:
            stream.seek(max(0,logfile.stat().st_size-128*1024))
            tail=stream.read().decode("utf-8",errors="replace")
        self.prune_logs()
        return rc,tail

    def clear_unstarted_marker(self) -> None:
        """Ask the wrapper to remove an unstarted marker. Its verified checks decide; a refusal raises ControllerError."""
        controller_github.command([sys.executable,self.state.wrapper,"--clear-unstarted"],cwd=self.state.directory,env=self.state.env(),timeout=90)

    def clear_verified_unstarted_marker(self) -> bool:
        """Retry the same task only after the guard proves no turn was admitted."""
        if not self.state.has_marker():
            return False
        marker=self.state.marker() or {}
        if marker.get("status")!="starting" or marker.get("session_id"):
            return False
        try:
            self.clear_unstarted_marker()
        except controller_base.ControllerError as exc:
            self.state.notice("unstarted-marker",f"pre-session recovery probe deferred: {str(exc)[:200]}")
            return False
        self.state.notice("unstarted-cleared","verified no OpenCode session exists; retrying original task",warning=False)
        return True

    def settled_pending(self) -> bool:
        return self.state.has_marker() and (self.state.marker() or {}).get("status")=="settled"

    def release_settled(self, *, reconciling: bool = True) -> bool:
        """Remove a settled wrapper marker after the wrapper re-verified the same root. Failure keeps it.

        `reconciling=False` is for a closed Issue, where the checkpoint is dropped instead of reconciled.
        """
        try:
            controller_github.command([sys.executable,self.state.wrapper,"--release-settled"],cwd=self.state.directory,env=self.state.env(),timeout=120)
        except controller_base.ControllerError as exc:
            tail = "reconciling in the same root session" if reconciling else "backing off before the next attempt"
            self.state.notice("settled-release",f"settled cycle release refused; {tail}: {str(exc)[:1600]}")
            return False
        if self.state.global_cfg.get("_memory_runtime") is not None:
            self.clear_memory_grant()
        return True

    def clear_memory_grant(self):
        """Drop the project's memory grant row. A failure is logged, never raised: a stale row is rotated by the next grant."""
        try:
            with self.state.db.write() as tx: tx.set_memory_grant(self.state.name,None)
        except (storage.StorageError,sqlite3.Error):
            controller_base.LOG.exception("%s: cannot clear the memory grant; the next grant rotates it",self.state.name)

    def interrupt_owned_execution(self):
        """Interrupt the owned execution through the wrapper (rc 0 required). Raises ControllerError when unverified."""
        # command() raises ControllerError on any nonzero rc or timeout: an unverified interrupt never reaches retire.
        controller_github.command([sys.executable,self.state.wrapper,"--interrupt-owned"],cwd=self.state.directory,env=self.state.env(),timeout=90)

    def retire_root(self):
        """Retire the timed-out or positively stopped recovery root through the wrapper. Raises when unverified."""
        controller_github.command([sys.executable, self.state.wrapper, "--retire-timed-out-root"],
                cwd=self.state.directory, env=self.state.env(), timeout=90)
