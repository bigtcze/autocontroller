#!/usr/bin/env python3
"""Standalone multi-repository OpenCode autonomous development controller.

No source code, scheduler state or controller instructions are stored in repos.
Only native GitHub Issues in a separate GitHub Project per repository are scheduled.
Python 3.11+ and the GitHub/OpenCode CLIs are the only runtime dependencies.
"""
from __future__ import annotations

import argparse
import fcntl
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

# Lives alongside the controller, never inside a repository checkout.
import lifecycle
import memory as learning
import github_api
import storage
import controller_base
import controller_github
import controller_config
import controller_quota
import controller_activation
import controller_worker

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


def _interrupt_owned_at_failed_boot(workers, config, stop, quota_lock) -> None:
    """At a failed boot, interrupt only marker-proven roots of ``workers``; each project is isolated."""
    # At a failed boot there can still be sessions owned by a previous
    # controller process. Interrupt only marker-proven roots, not the
    # shared OpenCode server or unrelated human sessions.
    interrupters=[]; opened=[]
    try:
        for project in workers:
            try:
                w=controller_worker.ProjectWorker(project,config,stop,quota_lock)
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
    The one-time OMO role import is owed by a database from the schema 1 -> 2 upgrade or from the build of controller.db
    here (never a fresh install built by lifecycle). The owed roles are recorded in the database itself (issue #333):
    ``migrate_existing`` records them before it migrates, the build records them in the publishing transaction. The import
    runs in the first write transaction after that, and does nothing once it has run or when no import is owed, so a failure
    in between leaves the import owed for the next activation. Later upgrades (2 -> 3 and on) never owe it.
    When that import writes at least one role, the managed runtime is asked to restart once, under the same lock,
    because it derives its agents from the database only when it starts.
    """
    with controller_activation.lifecycle_lock_exclusive(lock_path or controller_activation.INSTALL_ROOT_LOCK):
        built = storage.activate(state_dir, config, install_root=INSTALL_ROOT, lock_held_by_caller=True, owe_role_import=True)
        if built is not None:
            controller_base.LOG.info("controller.db built from legacy state: %s project(s) imported", built.get("projects", 0))
            # #127: an import drop is reported, not silent (e.g. a legacy release checkpoint dropped).
            for note in built.get("notes", []):
                controller_base.LOG.warning("controller.db import: %s", note)
        else:
            # An existing database from an earlier release: upgrade its schema in place, under the same lock.
            storage.migrate_existing(state_dir / storage.DB_NAME)
        store = storage.Store(state_dir / storage.DB_NAME)
        try:
            imported = 0
            with store.write() as tx:
                storage.sync_projects(tx, config)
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


def become_active(state_dir: Path, config: dict, stop, quota_lock, workers: list, admission,
                  config_path: Path | None = None, config_sha256: str | None = None):
    """The one active-path sequence, used at startup and by the main loop after a transition clears (D6 item 1).

    Returns (store, quota, probe_adapter). Any failure closes the store and propagates to the caller.
    """
    store = activate_in_process(state_dir, config)
    try:
        github_api.API.configure(store, stop=stop, admission=admission)
        quota, probe_adapter = controller_quota.quota_gate(state_dir, config, workers, quota_lock, config_path, config_sha256)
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
            worker=controller_worker.ProjectWorker(p,config,threading.Event(),threading.Lock())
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
            worker=controller_worker.ProjectWorker(project,config,stop,quota_lock)
            running.append(worker)
            thread=threading.Thread(target=worker.run,name=worker.state.name,daemon=False)
            threads.append(thread);thread.start()
    try:
        if not candidate:
            try:
                github_store,quota,probe_adapter=become_active(state_dir,config,stop,quota_lock,workers,admission,config_path,config_sha256)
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
                    github_store,quota,probe_adapter=become_active(state_dir,config,stop,quota_lock,workers,admission,config_path,config_sha256)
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
            if published:
                # Liveness heartbeat for status (issue #322): ready.json's mtime. Monitoring only; a failure never stops the loop.
                controller_activation.touch_ready(state_dir)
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
