"""Identity, configuration and durable state of one project worker: checkpoint, retries, notices and pauses."""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import threading
import time

import lifecycle
import managed_runtime
import agent_roles
import bootstrap_policy as bootstrap
import storage
import controller_base
import controller_github
import controller_config
import controller_quota
import controller_activation
import controller_activity


class WorkerState:
    """What every component of one project worker shares: identity, configuration and the one controller.db Store."""

    def __init__(self,cfg:dict,global_cfg:dict,stop:threading.Event,quota_lock:threading.Lock):
        self.name=str(cfg["name"])
        self.repo=str(cfg["repo"])
        self.directory=Path(cfg["directory"]).expanduser().resolve()
        self.cfg=cfg
        self.global_cfg=global_cfg  # shared, never copied: main adds `_memory_runtime` after the workers exist
        self.stop=stop
        self.state_home=Path(global_cfg["state_dir"]).expanduser().resolve()
        self.quota=controller_quota.quota_coordinator(self.state_home,quota_lock,
                                     release_model_resolver=controller_quota._release_model_resolver(self.state_home,global_cfg))
        # The install's lifecycle.lock; tests point it at a temp lock they hold.
        self.lock_path=controller_activation.INSTALL_ROOT_LOCK
        self.pdir=self.state_home/"projects"/self.name
        # One shared Store per worker, opened on first use: construction (--check) never opens or creates the DB.
        self._db=None
        self._db_lock=threading.Lock()  # the lazy open is shared by the worker thread and any caller
        self.project=controller_github.GitHubProject(self.repo,str(cfg["project_owner"]),int(cfg["project_number"]))
        self.wrapper=str(Path(global_cfg["wrapper"]).expanduser())
        self.openc=controller_config.resolve_opencode(global_cfg)
        self.base_branch=str(cfg.get("base_branch","main"))
        self.release_cfg=cfg.get("release",{}) or {}
        # Qualification default applies only to the controller's own repository (see validate_config).
        self.update_repository=str(global_cfg.get("update_repository","bigtcze/autocontroller"))
        self.bootstrap_issue=int(cfg.get("bootstrap_issue",0))
        self.standard_version=str(cfg.get("standard_version",bootstrap.VERSION))
        # Issue #357: the per-pass activity record. Release and task components note their waits through it.
        self.activity=controller_activity.Activity(self)

    def close(self):
        """Close this worker's controller.db handles: its Store and its quota coordinator's Store."""
        if self._db is not None:
            self._db.close()
            self._db = None
        self.quota.close()

    @property
    def db(self) -> storage.Store:
        """The shared controller.db Store, opened on first use. Fails closed when this project has no active row."""
        with self._db_lock:
            if self._db is None:
                store = storage.Store(self.state_home/storage.DB_NAME)
                try:
                    if not any(p["name"] == self.name and p["removed_at"] is None for p in store.load_projects()):
                        raise controller_base.ControllerError(f"{self.name}: no active project row in controller.db; "
                                              "refusing to run (state import or project registration is required)")
                except BaseException:
                    store.close()
                    raise
                self._db = store
            return self._db

    def notice(self, key: str, message: str, *, warning=True, period=3600):
        """Suppress repeated journal messages, including across service reboots."""
        now=time.time()
        previous=self.db.load_notices(self.name).get(key,{})
        if previous.get("message") == message and now-float(previous.get("at",0))<period:
            return
        (controller_base.LOG.warning if warning else controller_base.LOG.info)("%s: %s",self.name,message)
        with self.db.write() as tx:
            tx.set_notice(self.name,key,message,at=now)

    def worker_pause(self, exc: Exception) -> float:
        """Infrastructure failures must be retried, but never in a reboot loop."""
        failures=min(12,int(self.db.load_backoff(self.name)["failures"])+1)
        delay=min(int(self.global_cfg.get("retry_max_seconds",14400)),120*(2**(failures-1)))
        with self.db.write() as tx:
            tx.set_backoff(self.name,failures=failures,until=time.time()+delay,reason=str(exc)[:400])
        self.notice("worker-error",f"temporary error (retry in {delay}s): {str(exc)[:280]}")
        return delay

    def worker_ready(self) -> float:
        return max(0,float(self.db.load_backoff(self.name)["until"])-time.time())

    def worker_success(self):
        with self.db.write() as tx:
            tx.set_backoff(self.name,failures=0,until=0.0,reason="")

    def env(self)->dict:
        return {**os.environ,"AUTONOMY_PROJECT_ROOT":str(self.directory),
                "AUTONOMY_PROJECT_NAME":self.name,
                "AUTONOMY_OPENCODE":self.openc,"AUTONOMY_QUOTA_STATE":str(self.state_home/storage.DB_NAME),
                "AUTONOMY_CONTROLLER_DB":str(self.state_home/storage.DB_NAME)}

    def marker(self)->dict|None:
        """The wrapper's pending marker (the project's unreleased execution row), or None."""
        return self.db.load_marker(self.name)

    def has_marker(self)->bool:
        return self.marker() is not None

    def retry_map(self)->dict:
        return self.db.load_retries(self.name)

    def retry(self,key:str, reason:str, min_seconds:int=600, hold_settled:bool=False, *, finish_outcome:str|None=None,
              until:float|None=None, deferred:bool=False):
        """Record a retry backoff for ``key``. With ``finish_outcome``, the owned task is also finished in the same transaction.

        ``until`` (a known external deadline, deferral only) is used exactly, never capped by ``retry_max_seconds``.
        Without it the exponential backoff applies.
        """
        kind,_,number=key.partition(":")
        old=self.retry_map().get(key,{})
        failures=min(8,int(old.get("failures",0))+1)
        delay=min(int(self.global_cfg.get("retry_max_seconds",14400)), max(min_seconds,120*2**(failures-1)))
        when=until if until is not None else time.time()+delay
        with self.db.write() as tx:
            # A settled observation bypasses the retry gate unless its backoff asks it to wait.
            tx.set_retry(self.name,kind,int(number),failures=failures,until=when,
                         reason=reason[:500],hold_settled=hold_settled,deferred=deferred)
            if finish_outcome is not None and self.load_checkpoint():
                tx.clear_recovery(self.name)
                tx.finish_task(self.name,finish_outcome)
        if not deferred:  # a deferral has its own notice in defer_task (which names the resume time)
            self.notice("retry:"+key,f"{key} is incomplete; will retry automatically with exponential backoff ({reason[:120]})")

    def clear_retry(self,key):
        kind,_,number=key.partition(":")
        with self.db.write() as tx:
            tx.clear_retry(self.name,kind,int(number))

    def deferral_served(self, key: str) -> bool:
        """True when this key's deferral deadline has passed: its replayed agent text no longer defers."""
        entry = self.retry_map().get(key, {})
        return bool(entry.get("deferred")) and float(entry.get("until", 0)) <= time.time()

    @property
    def required_workflow(self) -> str:
        """The project's required workflow file: its push run on main gates release, publish and task completion."""
        return str(self.cfg.get("required_workflow", "required.yml"))

    def quota_blocked(self) -> bool:
        return self.quota.blocked()

    def load_checkpoint(self) -> dict:
        """The owned unfinished task's checkpoint dict (empty when none)."""
        return self.db.load_checkpoint(self.name)

    def save_checkpoint(self, value: dict, *, expected_revision: int | None = None):
        """Replace the owned task's checkpoint in one write transaction (the whole-dict contract)."""
        with self.db.write() as tx:
            tx.save_checkpoint(self.name, {k: v for k, v in value.items() if k != "revision"},
                               expected_revision=expected_revision)

    def finish_checkpoint(self, outcome: str, *, retry_key: str | None = None):
        """Retire the owned task like the old ``cycle.json`` unlink (no-op when none), in one transaction.

        Also drops the task's recovery record and, when given, the retry for ``retry_key``.
        """
        with self.db.write() as tx:
            if self.db.load_checkpoint(self.name):  # same connection: sees this transaction's view
                tx.clear_recovery(self.name)
                tx.finish_task(self.name, outcome)
            if retry_key is not None:
                kind, _, number = retry_key.partition(":")
                tx.clear_retry(self.name, kind, int(number))

    def resume_attempts(self) -> int:
        """The wrapper's count of admitted recovery turns on the pending marker (0 when absent or unreadable)."""
        marker = (self.marker() or {})
        try:
            return int(marker.get("resume_attempts", 0)) if isinstance(marker, dict) else 0
        except (TypeError, ValueError):
            return 0

    def parked_keys(self) -> set[str]:
        """``kind:number`` keys of the parked tasks (imported or stall-parked); excluded from selection and Renovate until restored."""
        return {f"{kind}:{number}" for kind, number in self.db.parked_subjects(self.name)}

    def project_retry_due(self, key: str) -> bool:
        return float(self.retry_map().get(key,{}).get("until",0))<=time.time()

    def roles_unassigned_reason(self) -> str | None:
        """#127 slice 2 B1: a native role has no model, so no paid run may start (a reason string), or None.

        Every native role counts, and a non-empty managed default model covers them all (the same rule the wrapper
        applies, agent_roles.unassigned_roles). Fails closed: an unreadable database or managed config is a reason
        too. Deterministic work is not paused by this: only paid dispatch checks it. Logs one notice per hour.
        """
        try:
            role_models = storage.read_role_models_checked(self.state_home / storage.DB_NAME)
            if role_models is None:
                reason = "controller.db has no role table yet (schema 1 or missing)"
            else:
                _raw, managed = managed_runtime.read_managed_config(self.state_home.parent)
                missing = agent_roles.unassigned_roles(role_models, managed)
                if not missing:
                    return None
                reason = "native roles without a model: " + ", ".join(missing)
        except (storage.StorageError, managed_runtime.ManagedRuntimeError, OSError, ValueError, TypeError) as exc:
            reason = f"native roles cannot be checked ({exc.__class__.__name__})"
        self.notice("roles-unassigned",
                    f"paid work paused until models are assigned: {reason}. "
                    "Assign each role with `autocontroller roles set ROLE MODEL` (or set a default model in the "
                    "managed config), then restart the runtime (`systemctl --user restart autocontroller-runtime.service`): "
                    "the served agents must match the assignment, or paid runs are refused as unverified.")
        return reason

    def legacy_hold_reason(self) -> str | None:
        """#127 V2 2d: a V1.1 marker named by the pending retirement request is never observed or interrupted here.

        The request is authoritative until the V2 controller releases the marker at its start. Logs the hold (once per
        hour, through notice) and returns its reason; None when nothing holds the project. Fails closed: if the
        request or the database cannot be read, the project waits too.
        """
        # No request means nothing to hold, so the database is not opened (a project with no state yet runs as before).
        # With a request, an unreadable database holds the project. It is logged directly, not through notice, which
        # opens controller.db for writing and would raise the same failure again from inside the hold.
        if not lifecycle.legacy_request_pending(self.state_home.parent):
            return None
        try:
            store = storage.Store(self.state_home / storage.DB_NAME, readonly=True)
        except (storage.StorageError, sqlite3.Error, OSError) as exc:
            controller_base.LOG.warning("%s: legacy retirement state unreadable; project waits: %s", self.name, str(exc)[:160])
            return "store unreadable"
        try:
            reason = lifecycle.legacy_hold(self.state_home.parent, store, self.name)
        except (storage.StorageError, sqlite3.Error, lifecycle.LifecycleError, KeyError, TypeError, ValueError) as exc:
            controller_base.LOG.warning("%s: legacy retirement state unreadable; project waits: %s", self.name, str(exc)[:160])
            return "state unreadable"
        finally:
            store.close()
        if reason:
            self.notice("legacy-hold:" + self.name, reason)
        return reason
