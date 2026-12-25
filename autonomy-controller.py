#!/usr/bin/env python3
"""Standalone multi-repository OpenCode autonomous development controller.

No source code, scheduler state or controller instructions are stored in repos.
Only native GitHub Issues in a separate GitHub Project per repository are scheduled.
Python 3.11+ and the GitHub/OpenCode CLIs are the only runtime dependencies.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone

# Lives alongside the controller, never inside a repository checkout.
import ai_quota
import lifecycle
import managed_runtime
import native_agents
import release_policy as releases
import memory as learning
import bootstrap_policy as bootstrap
import dco
import github_api
import storage
import controller_base
import controller_github
import controller_protocol
import controller_config
import controller_quota
import controller_activation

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
# Returned by the release-decision evidence reader for a present but malformed native variant.
_MALFORMED_RELEASE_VARIANT = object()
CONTROLLER_LOCK_ATTEMPTS = 10  # issue #202: a momentary shared probe of controller.lock must not stop startup
CONTROLLER_LOCK_RETRY_SECONDS = 0.1
# Checkpoint phases that never start an agent session. While the shared quota is blocked an existing
# checkpoint in these phases still reconciles (respecting its retry gate). code, repair and selection never do.
QUOTA_RECONCILED_PHASES = ("ci", "merge", "postmerge")
# Release coordinator phases in order; a pass that moves to a higher rank advanced the release (issue #166).
RELEASE_PHASE_RANK = {"create": 0, "prepare": 1, "qualify": 2, "approval": 3, "publish": 4, "verify": 5}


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
                has=w.has_marker()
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
            except Exception: controller_base.LOG.exception("%s: close failed at failed boot",w.name)


def _interrupt_at_failed_boot(worker) -> None:
    """Interrupt one project's marker-proven session at a failed boot; a failure stays with that project."""
    try:
        worker.interrupt_memory_session()
    except Exception:
        controller_base.LOG.critical("%s: interruption at failed boot raised; checkpoint retained", worker.name, exc_info=True)


# A PR check wait longer than this is diagnosed by one code pass; it is a diagnostic interval, never a deadline.
CI_WAIT_ASSESS_SECONDS = 3600
CI_WAIT_FINDINGS_CAP = 1500
# --retire-timed-out-root exit code (issue #260): the wrapper verified the recovery root stopped but kept its marker
# because the checkout is detached or mid-operation. Must match RETIRE_CHECKOUT_REFUSED in guard_pending.py.
RETIRE_CHECKOUT_REFUSED = 3
# Outcome of an AI-free Renovate merge task given back to selection before any agent ran on it (issue #230).
RENOVATE_REQUEUED = "renovate-requeued"
# Renovate's own configuration PRs (onboarding, config migration) are not dependency updates.
RENOVATE_CONFIG_BRANCHES = ("configure", "migrate-config")
CI_WAIT_KEYS = ("ci_wait_sha", "ci_wait_since", "ci_assess_after", "ci_assessing", "ci_wait_findings")
# The decision prompt carries at most this many unreleased rows; counts and the gate use every row.
RELEASE_FACTS_ROW_LIMIT = 100
# Without a coordinator, the baseline release, its tag target and the merged-PR search are reused for at most this long.
# The search result is rechecked then, so delayed search indexing is still caught.
RELEASE_RECHECK_SECONDS = 1800
# A stored attribution refusal keeps at most this many unattributed SHAs. More than this is stored as none, and the
# refusal is then dropped at the next main move (nothing to re-check), so it never outlives its evidence.
ATTRIBUTION_REFUSAL_SHA_LIMIT = 20
# `opencode debug agents --standalone` starts a private server; bounded, and killed with its whole process group.
PREFLIGHT_TIMEOUT_SECONDS = 120


def remember_agent_completion(checkpoint: dict, phase: str):
    """Persist that a phase's agent pass completed, so a throttled GitHub read resumes without relaunching it."""
    checkpoint["agent_completed_phase"] = phase


def clear_agent_completion(checkpoint: dict):
    """Drop the throttle-retry marker when normal phase evidence requires same-root reconciliation."""
    checkpoint.pop("agent_completed_phase", None)


def idle_poll_offset(name: str, interval: int) -> int:
    """Deterministic per-project delay (seconds, under a tenth of the interval) for idle polls.

    Spreads workers that started together so they do not poll GitHub in lockstep. Stable across restarts.
    """
    return int(hashlib.sha256(name.encode("utf-8")).hexdigest(), 16) % max(1, int(interval) // 10)


# Issue #162: OpenCode 2.5.1 native inactivity defaults for model streams, in seconds. Explicit numeric transport
# timeouts (milliseconds in provider settings) can only lengthen them.
STALL_HTTP_SECONDS = 900
STALL_WEBSOCKET_SECONDS = 1800
STALL_PROGRESS_EVENTS = frozenset({
    "session.step.started", "session.step.first-token", "session.step.streamed", "session.step.ended",
    "session.step.failed", "session.tool.called", "session.tool.progress", "session.tool.success",
    "session.tool.failed", "session.shell.started", "session.shell.ended", "session.compaction.started",
    "session.compaction.delta", "session.compaction.ended", "session.compaction.failed"})
STALL_PROGRESS_PREFIXES = ("session.text.", "session.reasoning.", "session.tool.input.")
STALL_END_EVENTS = frozenset({"session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"})
# One controller poll of grace, so OpenCode's own chunkTimeout or retry lands before the controller acts.
STALL_GRACE_SECONDS = controller_base.QUOTA_POLL_SECONDS
# A heartbeat arrives every 15 s: a stream silent for longer than this is no longer a complete observation.
STALL_SILENCE_SECONDS = 60


def stall_threshold(provider: object):
    """(transport, seconds) for one OpenCode provider record, or None when it cannot be classified safely.

    An absent settings object is the HTTP default. A tls object with non-empty cert and key, or tls=true, means HTTP.
    Unknown transports, other tls values, non-dict settings, and a false chunkTimeout/headerTimeout (disabled) fail
    closed. A false `timeout` only disables the whole-request limit. The result includes one poll of grace.
    """
    if not isinstance(provider, dict):
        return None
    settings = provider.get("settings", {})
    if not isinstance(settings, dict):
        return None
    tls = settings.get("tls", False)
    if tls is True:
        tls_http = True
    elif isinstance(tls, dict):
        cert, key = tls.get("cert"), tls.get("key")
        tls_http = isinstance(cert, str) and bool(cert) and isinstance(key, str) and bool(key)
        if not tls_http:
            return None
    elif tls is False:
        tls_http = False
    else:
        return None
    transport = "http" if tls_http or "transport" not in settings else settings["transport"]
    if transport not in ("http", "websocket"):
        return None
    base = STALL_HTTP_SECONDS if transport == "http" else STALL_WEBSOCKET_SECONDS
    explicit = []
    for key in ("chunkTimeout", "headerTimeout", "timeout"):
        if key not in settings:
            continue
        value = settings[key]
        if value is False and key == "timeout":
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
            return None
        explicit.append(value / 1000)
    return transport, max([base, *explicit]) + STALL_GRACE_SECONDS


def _stop_process_group(proc: subprocess.Popen):
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
    # Not closing stdout here: a reader thread may still be draining it, and EOF ends that reader once the process is
    # gone. The monitor closes it after the reader has finished (see ModelStallMonitor._read).


class ModelStallMonitor:
    """Inactivity observer over OpenCode's native event stream (issue #162). Keeps timestamps and IDs only.

    A reader thread feeds each SSE line to feed(). A disconnect, a malformed frame or a missing stream clears all
    state, so unobserved time is never counted as inactivity; a reconnect starts a new baseline.
    """

    def __init__(self, argv: list[str], *, cwd: Path, env: dict, clock=time.monotonic):
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.clock = clock
        self.lock = threading.Lock()
        self.proc = None
        self.broken = False
        self.closed = False
        self.generation = 0  # increments on every new stream: provider lookups are cached per connection
        self.connected = False
        self.last_line = clock()  # time of the last line of the current stream (heartbeats are every 15 s)
        self.sessions: dict[str, dict] = {}

    def _blank(self, now: float) -> dict:
        return {"progress": now, "request": None, "tools": set(), "shells": 0, "compactions": 0}

    def ensure(self):
        """Start the stream, or restart a dead or broken one with a new observation."""
        with self.lock:
            if self.closed:
                return
            silent = self.clock() - self.last_line > STALL_SILENCE_SECONDS
            if self.proc is not None and self.proc.poll() is None and not self.broken and not silent:
                return  # a live, non-silent stream is kept; a silent one may be wedged and is restarted (S-b)
            old, self.proc = self.proc, None
            self._break()  # before the spawn: if Popen raises, the observation is broken, never "connected"
        try:
            proc = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        finally:
            if old is not None:
                _stop_process_group(old)  # outside the lock, and also when the spawn above raised (no orphan)
        with self.lock:
            if self.closed:
                _stop_process_group(proc)
                return
            self.proc = proc
            self.broken = False
            self.connected = False
            self.sessions = {}
            self.generation += 1
            self.last_line = self.clock()
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()

    def _read(self, proc: subprocess.Popen):
        try:
            for line in proc.stdout:
                self.feed(line, proc)
        except Exception:  # any reader failure ends the observation; it must never leave a stale "connected" state
            pass
        finally:
            if proc.stdout is not None:
                proc.stdout.close()  # the reader owns the pipe: it ends at EOF (or here) and never under the lock
            with self.lock:
                if self.proc is proc:
                    self._break()

    def _break(self):
        """Lock held: the stream is no longer a complete observation."""
        self.broken = True
        self.connected = False
        self.sessions = {}

    def feed(self, line: str, proc=None):
        """Apply one SSE line. Blank lines and heartbeat comments are ignored; malformed frames break the stream.

        With proc, a line from a stream that is no longer the current one is ignored (a stale reader thread).
        """
        text = line.strip()
        if not text or text.startswith(":") or not text.startswith("data:"):
            with self.lock:
                if proc is None or self.proc is proc:
                    self.last_line = self.clock()
            return
        try:
            event = json.loads(text[5:].strip())
        except ValueError:
            with self.lock:
                if proc is None or self.proc is proc:
                    self._break()
            return
        with self.lock:
            if self.closed or (proc is not None and self.proc is not proc):
                return
            self.last_line = self.clock()
            if not isinstance(event, dict):
                self._break()
                return
            kind = event.get("type")
            data = event["data"] if isinstance(event.get("data"), dict) else {}
            if kind == "server.connected":
                self.connected = True
                self.sessions = {}
                return
            sid = data.get("sessionID")
            if not self.connected or not isinstance(sid, str) or not sid:
                return
            now = self.clock()
            if kind in STALL_END_EVENTS:
                # The session is idle: keep only its last progress, for its parent's silence check. A session with no
                # open request and nothing running is pruned to that timestamp alone, never accumulating more state.
                state = self.sessions.get(sid)
                if state is not None:
                    self.sessions[sid] = self._blank(state["progress"])
                return
            state = self.sessions.setdefault(sid, self._blank(now))
            if kind == "session.step.started":
                model = data.get("model") if isinstance(data.get("model"), dict) else {}
                request_id = data.get("assistantMessageID")
                provider = model.get("providerID")
                if not isinstance(request_id, str) or not request_id or not isinstance(provider, str) or not provider:
                    provider = None  # unclassifiable: the owned request never gets a shortened timeout
                state["request"] = {"id": request_id if isinstance(request_id, str) else None, "provider": provider}
            elif kind in ("session.step.ended", "session.step.failed"):
                state["request"] = None
            elif kind == "session.tool.called":
                state["tools"].add(data.get("id"))
            elif kind in ("session.tool.success", "session.tool.failed"):
                state["tools"].discard(data.get("id"))
            elif kind == "session.shell.started":
                state["shells"] += 1
            elif kind == "session.shell.ended":
                state["shells"] = max(0, state["shells"] - 1)
            elif kind == "session.compaction.started":
                state["compactions"] += 1
            elif kind in ("session.compaction.ended", "session.compaction.failed"):
                state["compactions"] = max(0, state["compactions"] - 1)
            elif kind == "session.retry.scheduled":
                # A native retry counts as progress at its scheduled time. data.at is epoch milliseconds: convert once,
                # against the wall clock, onto the monotonic timeline used for progress.
                at = data.get("at")
                if isinstance(at, (int, float)) and not isinstance(at, bool):
                    state["progress"] = max(now, now + (at / 1000 - time.time()))
                return
            if kind in STALL_PROGRESS_EVENTS or (isinstance(kind, str) and kind.startswith(STALL_PROGRESS_PREFIXES)):
                state["progress"] = now

    def candidate(self, owned_ids: set[str], threshold_for):
        """(sid, request_id, idle_seconds, transport) for one owned request past its inactivity threshold, else None.

        threshold_for(provider_id) -> (transport, seconds) or None. Any unclassifiable owned request, running tool,
        shell or compaction, disconnect or future scheduled retry means no candidate. Progress of any owned session
        (descendants included) resets the silence of the whole owned tree.
        """
        with self.lock:
            if self.closed or not self.connected or self.broken:
                return None
            now = self.clock()
            if now - self.last_line > STALL_SILENCE_SECONDS:
                return None  # no heartbeat or event recently: the stream may be wedged, not idle
            owned = {sid: self.sessions[sid] for sid in owned_ids if sid in self.sessions}
            if not owned:
                return None
            newest = max(state["progress"] for state in owned.values())
            requests = []
            for sid in sorted(owned):
                state = owned[sid]
                if state["tools"] or state["shells"] or state["compactions"]:
                    return None
                request = state["request"]
                if request is None:
                    continue
                if not request["id"] or not request["provider"]:
                    return None
                requests.append((sid, request))
        verdict = None
        for sid, request in requests:
            classified = threshold_for(request["provider"])
            if classified is None:
                return None  # every owned open request must be classifiable, not only the first stalled one
            transport, seconds = classified
            if verdict is None and now - newest >= seconds:
                verdict = (sid, request["id"], now - newest, transport, seconds)
        return verdict

    def prune(self, owned_ids: set[str], since: float):
        """Drop ended, non-owned sessions last seen before `since` (the snapshot's start): the dict stays bounded.

        A session that made progress after `since` is kept: the snapshot may not have listed it yet.
        """
        with self.lock:
            ended = [sid for sid, state in self.sessions.items()
                     if sid not in owned_ids and state["progress"] < since and state["request"] is None
                     and not state["tools"] and not state["shells"] and not state["compactions"]]
            for sid in ended:
                del self.sessions[sid]

    def stale_sessions(self) -> set[str]:
        """Sessions (any, not only owned) with an open request whose own progress is at least STALL_HTTP_SECONDS old.

        Empty unless the stream is a complete observation: connected, not broken and not silent. This is the cheap
        gate for the snapshot, so it must see subagent descendants that no earlier snapshot has listed (N1).
        """
        with self.lock:
            if self.closed or not self.connected or self.broken:
                return set()
            now = self.clock()
            if now - self.last_line > STALL_SILENCE_SECONDS:
                return set()
            # Foreground tools, shells and compactions are legitimate work: a session running one is not a candidate.
            return {sid for sid, state in self.sessions.items()
                    if state["request"] is not None and now - state["progress"] >= STALL_HTTP_SECONDS
                    and not state["tools"] and not state["shells"] and not state["compactions"]}

    def close(self):
        """Stop the stream process group. Later lines from the old stream are ignored."""
        with self.lock:
            self.closed = True
            proc = self.proc
            self.proc = None
            self.connected = False
            self.sessions = {}
        if proc is not None:
            _stop_process_group(proc)  # outside the lock, like ensure()


class ProjectWorker:

    def __init__(self,cfg:dict,global_cfg:dict,stop:threading.Event,quota_lock:threading.Lock):
        self.name=str(cfg["name"])
        self.repo=str(cfg["repo"])
        self.directory=Path(cfg["directory"]).expanduser().resolve()
        self.cfg=cfg
        self.global_cfg=global_cfg
        self.stop=stop
        self.state_home=Path(global_cfg["state_dir"]).expanduser().resolve()
        self.quota=controller_quota.quota_coordinator(self.state_home,quota_lock,
                                     release_model_resolver=controller_quota._release_model_resolver(self.state_home,global_cfg))
        # The install's lifecycle.lock; tests point it at a temp lock they hold.
        self.lock_path=controller_activation.INSTALL_ROOT_LOCK
        self.park_poll=controller_activation.PARK_POLL_SECONDS
        self.pdir=self.state_home/"projects"/self.name
        # One shared Store per worker, opened on first use: construction (--check) never opens or creates the DB.
        self._db=None
        self._db_lock=threading.Lock()  # the lazy open is shared by the worker thread and any caller
        self.project=controller_github.GitHubProject(self.repo,str(cfg["project_owner"]),int(cfg["project_number"]))
        self.wrapper=str(Path(global_cfg["wrapper"]).expanduser())
        self.openc=controller_config.resolve_opencode(global_cfg)
        self.interval=int(global_cfg.get("poll_seconds",300))
        self._renovate_scan_after=0.0  # monotonic; paces the AI-free Renovate scan during a quota block (issue #230)
        self.current=None
        # Set by run_wrapper when its run's AI failure repeats an already-reported failure of the same root (the
        # availability check had succeeded in between). Only such a repeat is a project-level failure.
        self.repeated_ai_failure=False
        # Set by run_wrapper when its run admitted a same-root recovery turn (issue #258): an unrepaired checkout after
        # that turn takes the retry backoff, not a deferral.
        self.recovery_turn_admitted=False
        # Why the current pass rejected the phase result; set by code_evidence_complete (issue #256).
        self.phase_rejection=""
        # Issue #162: model-stall monitor (started lazily while a marker exists), its throttle and per-connection
        # provider cache.
        self.stall=None
        self.stall_next=0.0
        self.stall_generation=None
        self.stall_providers={}
        self.stall_foreign=set()  # stale sessions a snapshot judged not owned: not re-snapshotted per connection (N1)
        self.stall_generation_seen=None
        self.stuck_recovery_identity=None  # mailbox entry we could not remove: ignored until its identity changes
        self.base_branch=str(cfg.get("base_branch","main"))
        self.release_cfg=cfg.get("release",{}) or {}
        self.release_ci_wait=False  # set by a pass that is waiting on CI or native publication (issue #166)
        # Qualification default applies only to the controller's own repository (see validate_config).
        self.update_repository=str(global_cfg.get("update_repository","bigtcze/autocontroller"))
        self.bootstrap_issue=int(cfg.get("bootstrap_issue",0))
        self.standard_version=str(cfg.get("standard_version",bootstrap.VERSION))
        # Set only while this worker is idle because of a drain request (never inside an iteration).
        self.parked=threading.Event()
        # Set once validate() has succeeded in this process: the worker is initialized for readiness.
        self.initialized=threading.Event()
        self._init_attempted=False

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

    def close(self):
        """Close this worker's controller.db handles (its Store and its quota coordinator's Store) at shutdown."""
        if self._db is not None:
            self._db.close()
            self._db = None
        self.quota.close()
        self.stall_close()

    def stall_close(self):
        """Stop the stall monitor's stream. Safe to call when it never started."""
        monitor, self.stall = self.stall, None
        if monitor is not None:
            monitor.close()
        self.stall_generation = None
        self.stall_providers = {}
        self.stall_foreign = set()
        self.stall_generation_seen = None

    def stall_provider(self, provider_id: str):
        """Cached per connection: the OpenCode provider record's stall threshold, or None when unclassifiable."""
        generation = self.stall.generation
        if self.stall_generation != generation:
            self.stall_providers = {}
            self.stall_generation = generation
        if provider_id not in self.stall_providers:
            quoted = urllib.parse.quote(provider_id, safe="")
            record = json.loads(controller_github.command([self.openc, "api", "GET", f"/api/provider/{quoted}"],
                                        cwd=self.directory, env=self.env(), timeout=15))
            self.stall_providers[provider_id] = stall_threshold(record.get("data", record) if isinstance(record, dict) else None)
        return self.stall_providers[provider_id]

    def stall_snapshot(self) -> dict:
        """Owned sessions and background jobs from the wrapper's read-only --stall-snapshot. Raises when malformed."""
        snapshot = json.loads(controller_github.command([sys.executable, self.wrapper, "--stall-snapshot"],
                                      cwd=self.directory, env=self.env(), timeout=45))
        sessions = snapshot.get("sessions") if isinstance(snapshot, dict) else None
        jobs = snapshot.get("jobs") if isinstance(snapshot, dict) else None
        busy = snapshot.get("busy") if isinstance(snapshot, dict) else None
        if (not isinstance(sessions, list) or not sessions or not all(isinstance(s, str) and s for s in sessions)
                or not isinstance(jobs, list) or not all(isinstance(j, dict) for j in jobs)
                or not isinstance(busy, dict) or set(busy) != set(sessions)
                or not all(isinstance(v, bool) for v in busy.values())):
            raise controller_base.ControllerError("Invalid stall snapshot from the wrapper")
        if any(busy.values()):
            # A foreground tool, shell or compaction is running in an owned session: legitimate work, never recovered.
            raise controller_base.StallBusy("owned session has foreground work in progress")
        return snapshot

    def stall_check(self) -> str | None:
        """A diagnostic reason when the owned model request is stalled and safe to recover, else None. Never raises.

        Throttled to QUOTA_POLL_SECONDS. Steps: SSE candidate, wrapper snapshot (owned sessions and jobs), provider
        transport, no owned non-subagent job running or missing, then the same candidate re-observed after the
        snapshot. Any failure fails open to the existing four-hour deadline.
        """
        now = time.monotonic()
        if now < self.stall_next:
            return None
        self.stall_next = now + controller_base.QUOTA_POLL_SECONDS
        try:
            if not self.has_marker():
                self.stall_close()
                return None
            if self.stall is None:
                self.stall = ModelStallMonitor([self.openc, "api", "GET", "/api/event"], cwd=self.directory,
                                               env=self.env())
            self.stall.ensure()
            if self.stall.generation != self.stall_generation_seen:
                self.stall_foreign = set()  # a new stream starts a new observation of foreign sessions
                self.stall_generation_seen = self.stall.generation
            # Cheap gate first (N1): any session with a stale open request. Sessions already judged foreign by an
            # earlier snapshot do not justify another snapshot, so a foreign session costs one snapshot per connection.
            stale = self.stall.stale_sessions()
            if not stale or stale <= self.stall_foreign:
                return None
            since = self.stall.clock()  # before the snapshot: sessions progressing after this may be unlisted yet
            snapshot = self.stall_snapshot()
            owned = set(snapshot["sessions"])
            self.stall_foreign |= stale - owned
            self.stall.prune(owned, since)
            candidate = self.stall.candidate(owned, self.stall_provider)
            if candidate is None:
                return None
            # Owned background jobs other than subagents must be finished: a running shell, sleep or tool is legitimate.
            # Fail closed: anything other than a finished status (running, missing or unknown) blocks recovery.
            for job in snapshot["jobs"]:
                if job.get("kind") != "subagent" and job.get("status") not in ("completed", "error", "cancelled"):
                    return None
            # Re-observe after the snapshot: the same session and request must still be stalled and connected.
            again = self.stall.candidate(owned, self.stall_provider)
            if again is None or again[:2] != candidate[:2]:
                return None
            sid, request_id, idle, transport, seconds = again
            return (f"model request {request_id} in {sid} idle {int(idle)}s over {transport} threshold "
                    f"{int(seconds)}s; owned root stopped and retired")
        except controller_base.StallBusy:
            return None  # expected while foreground work runs: quiet, no warning
        except Exception as exc:
            controller_base.LOG.warning("%s: model stall check failed open to the deadline: %s", self.name, str(exc)[:200])
            return None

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

    def checkout_state(self)->tuple[str,bool]:
        branch=controller_github.command(["git","-C",str(self.directory),"branch","--show-current"]).strip()
        dirty=bool(controller_github.command(["git","-C",str(self.directory),"status","--porcelain=v1"]).strip())
        return branch,dirty

    def checkout_problem(self)->str:
        """The wrapper's read-only checkout finding ("" when none). Unreadable state raises: the caller fails closed."""
        raw=controller_github.command([sys.executable,self.wrapper,"--checkout-problem"],cwd=self.directory,env=self.env(),timeout=60)
        try:
            problem=json.loads(raw)["problem"]
        except (ValueError, KeyError, TypeError) as exc:
            raise controller_base.ControllerError(f"{self.name}: invalid checkout problem report") from exc
        if problem is not None and not isinstance(problem,str):
            raise controller_base.ControllerError(f"{self.name}: invalid checkout problem report")
        return problem or ""

    def checkout_neutral(self)->bool:
        branch,dirty=self.checkout_state()
        return bool(branch) and branch==self.base_branch and not dirty

    def validate(self,ignore_conflicts=False):
        if not self.directory.is_dir() or not (self.directory/".git").exists():
            raise controller_base.ControllerError(f"{self.name}: directory is not a Git checkout: {self.directory}")
        if controller_base.DEFAULT_ROOT not in self.directory.parents:
            raise controller_base.ControllerError(f"{self.name}: checkout must be under {controller_base.DEFAULT_ROOT}")
        if controller_github.command(["git","-C",str(self.directory),"rev-parse","--show-toplevel"]).strip() != str(self.directory):
            raise controller_base.ControllerError(f"{self.name}: nested/different worktree, refusing")
        if not Path(self.wrapper).exists() or not Path(self.openc).exists():
            raise controller_base.ControllerError(f"{self.name}: OpenCode binary or safe wrapper missing")
        if not ignore_conflicts:
            for service in self.cfg.get("conflicting_services",[]):
                old=subprocess.run(["systemctl","--user","is-active","--quiet",service],
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
                if old.returncode==0:
                    raise controller_base.ControllerError(f"{self.name}: competing service {service} is active")
            for path in self.cfg.get("legacy_pending_markers",[]):
                if Path(path).expanduser().exists():
                    raise controller_base.ControllerError(f"{self.name}: unresolved legacy checkpoint {path}; do not duplicate in-flight work")
        self.project.ensure_metadata()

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

    def defer_task(self, key: str, checkpoint: dict, deferral: tuple[float | None, str]) -> None:
        """Park a task for a reported external dependency (issue #185).

        The system comment is posted first: a GitHub failure raises, keeps the checkpoint and retries the same
        deterministic step without a paid run. The task is handed off only when that is safe; otherwise its
        checkpoint stays owned and the retry entry alone blocks AI until the deadline.
        """
        until, reason = deferral
        old = self.retry_map().get(key, {})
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
        controller_github.gh_json("api","--method","POST",f"repos/{self.repo}/issues/{int(checkpoint['number'])}/comments","-f",f"body={body}")
        self.notice(f"task-deferred:{key}", f"{key} deferred for an external dependency; work resumes {when}", warning=False)
        retry_kwargs = dict(until=until, deferred=True, reason=f"deferred: {reason}")
        branch, dirty = self.checkout_state()
        safe = (not checkpoint.get("repairing") and not dirty and bool(branch) and not self.unpushed_work()
                and not (self.has_marker() and not self.settled_pending()))
        if safe and self.settled_pending():
            safe = self.release_settled()
        if safe:
            try:
                self.cleanup_checkout()
            except controller_base.ControllerError as exc:
                self.notice(f"task-deferred-keep:{key}", f"{key} deferred; checkout not handed off: {str(exc)[:200]}")
                safe = False
        if not safe:
            # Keep ownership (repair obligation, marker or dirty/unpushed work); the retry still blocks AI until due.
            clear_agent_completion(checkpoint)
            checkpoint.pop("ci_assessing", None)
            self.save_checkpoint(checkpoint)
            # hold_settled: a kept settled marker must not re-enter _cycle (and its GitHub reads) every interval.
            self.retry(key, **retry_kwargs, hold_settled=True)
            return
        self.retry(key, **retry_kwargs, finish_outcome="deferred")

    @property
    def required_workflow(self) -> str:
        """The project's required workflow file: its push run on main gates release, publish and task completion."""
        return str(self.cfg.get("required_workflow", "required.yml"))

    def base_head(self) -> str:
        branch=controller_github.gh_json("api",f"repos/{self.repo}/branches/{self.base_branch}")
        head=branch.get("commit",{}).get("sha") if isinstance(branch,dict) else None
        if not re.fullmatch(r"[a-fA-F0-9]{40}",str(head or "")):
            raise controller_base.ControllerError(f"Cannot read base branch head of {self.repo}")
        return head

    def quota_blocked(self) -> bool:
        return self.quota.blocked()

    def start_repair_env(self) -> dict:
        """Issue #258: the wrapper may start a run on a detached HEAD or an unfinished Git operation only when the owned
        checkpoint is in a recovery phase (code or repair) and owns a PR (`pr_number`, which includes Renovate's merge
        checkpoint once its PR is in repair). Any other checkpoint is refused, with no repair env."""
        owned = self.load_checkpoint()
        if owned.get("phase") in self.RECOVERY_PHASES and owned.get("pr_number"):
            return {"AUTONOMY_REPAIR_CHECKOUT": "1"}
        return {}

    def observe_pending(self) -> dict:
        """Reconcile only wrapper-owned native state, never ordinary agent output."""
        raw=controller_github.command([sys.executable,self.wrapper,"--observe-pending"],cwd=self.directory,
                    env={**self.env(),**self.start_repair_env()},timeout=90)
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
        source=f"project:{self.name}"
        changed=False
        if evidence or unresolved or malformed:
            changed=self.quota.report_project_observation(source,attempt_id,reports,unresolved,
                                                           malformed=malformed,resolves_legacy=True)
        if evidence:
            checkpoint=self.load_checkpoint()
            if checkpoint and not checkpoint.get("retry_same_task"):
                checkpoint["retry_same_task"]=True
                self.save_checkpoint(checkpoint)
        if changed:
            named=sorted({controller_quota._sanitized_error_type(row["error_type"]) for row in evidence})
            detail=f" ({', '.join(named)})" if named else ""
            controller_base.LOG.warning("%s: owned OpenCode AI execution failed%s; new AI work is paused until the availability check succeeds",
                        self.name,detail)
        return observation

    def enforce_pending_deadline(self) -> int:
        """Stop and retire an owned pending attempt whose wall-clock budget expired.

        Returns the poll cadence. The attempt start is the marker's last_resume (a recovery turn the wrapper admitted)
        else its started time; polling, restarts and adoption do not move it. The budget is the one run_wrapper applies.
        An unverified stop or retire raises ControllerError and keeps the checkpoint and marker. A verified retire whose
        same-task resume record fails raises RecoveryStateUpdateFailed (the retirement may already have released the
        marker, so nothing is claimed as retained). Either way no new work starts; the run loop backs off.
        """
        if self.stop.is_set() or controller_activation.drain_requested(self.state_home, self.lock_path):
            return controller_base.QUOTA_POLL_SECONDS
        checkpoint = self.load_checkpoint()
        marker = self.marker()
        if not checkpoint or marker is None:
            return controller_base.QUOTA_POLL_SECONDS
        key = f"{checkpoint['kind']}:{checkpoint['number']}"
        try:
            if checkpoint.get("kind") == "selection":
                budget = int(self.global_cfg.get("selection_timeout_seconds", 900))
            else:
                budget = int(self.global_cfg.get("cycle_timeout_seconds", 14400))
            start = marker.get("last_resume") if marker.get("last_resume") is not None else marker.get("started")
            if not isinstance(start, (int, float)) or isinstance(start, bool) or not 0 < start < float("inf"):
                self.notice("pending-deadline", "owned OpenCode execution has no valid start time; deadline not enforced, checkpoint retained")
                return controller_base.QUOTA_POLL_SECONDS
            if time.time() - start < budget:
                # Progress never extends the absolute budget: only a verified model stall may end the attempt early.
                stall = self.stall_check()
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
            self.notice("pending-deadline-failed", "owned execution could not be stopped or retired; "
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
            self.notice(notice_key, notice_text)
            guard_problem = self.terminate_guard_group(marker)
            if guard_problem:
                raise controller_base.ControllerError(guard_problem)
            self.interrupt_owned_execution()
            if self.observe_pending()["state"] == "settled":
                # Normal completion won the race: nothing is retired, reconciliation takes over.
                return
            self.retire_root()
        except (controller_base.ControllerError, storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            self.notice(f"{notice_key}-failed", "owned execution could not be stopped or retired; "
                                                "checkpoint and marker retained, no new work")
            raise controller_base.ControllerError(f"owned execution could not be stopped or retired: {str(exc)[:200]}") from exc
        try:
            # The root is verifiably retired: the next pass starts a fresh root for the same task after the backoff.
            self.save_checkpoint({**checkpoint, "retry_same_task": True})
            self.retry(key, reason, min_seconds=900)
        except (controller_base.ControllerError, storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            # Honest: the old root is already retired; only the same-task resume record failed (as the operator path).
            self.notice(f"{notice_key}-failed", "owned root retired but the same-task resume could not be recorded")
            raise controller_base.RecoveryStateUpdateFailed(f"owned root retired; same-task resume not recorded: {str(exc)[:160]}") from exc

    def wrapper_failed(self) -> bool:
        """Return whether failure handling must defer to the already-owned execution."""
        try:
            if self.legacy_hold_reason():
                return True  # defer to the held V1.1 session: never observed here, and not a clean failure
            if self.roles_unassigned_reason():
                # #127 F/D1: run_wrapper refuses with 76 (PAUSE_EXIT) before it starts anything, held marker or not. The refusal is a
                # pause, so it is deferred whatever a held marker would observe (a stopped root is not a failure here).
                return True
            if not self.has_marker():
                return bool(self.quota_blocked() or controller_activation.drain_requested(self.state_home,self.lock_path))
            observation=self.observe_pending()
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error):
            self.notice("pending-observation","OpenCode pending execution could not be verified; checkpoint retained")
            return True
        if self.repeated_ai_failure and observation["state"] not in {"active","settled"}:
            # A repeated project failure is a real retry: the caller records it once, and the checkpoint, marker and root stay.
            return False
        if (self.recovery_turn_admitted and not self.quota_blocked() and observation["state"]=="settled"
                and observation.get("repository_problem")):
            # Issue #258: a recovery turn settled but left the checkout unsafe. Nothing else will change it, so the caller
            # records the exponential retry backoff (the paid turn waits for it) instead of deferring the same turn again.
            return False
        return self.quota_blocked() or observation["state"] in {"active","settled","unresolved"}

    def prune_logs(self):
        """Bound persistent cycle logs by age, count and total bytes."""
        folder=self.pdir/"logs"
        if not folder.exists(): return
        keep_count=int(self.global_cfg.get("log_keep_count",200))
        max_age=int(self.global_cfg.get("log_keep_days",30))*86400
        max_bytes=int(self.global_cfg.get("log_max_bytes",2*1024*1024*1024))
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
        deadline=time.monotonic()+int(self.global_cfg.get("drain_timeout_seconds",600))
        while self.group_alive(pgid) and time.monotonic()<deadline and not self.stop.is_set():
            self.stop.wait(2)
        if not self.group_alive(pgid):
            return
        controller_base.LOG.warning("%s process group %s still active; stopping descendants",self.name,pgid)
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
            with self.db.write() as tx:
                tx.set_runtime(self.name,{"unsafe_pgid":pgid,"unsafe_boot_id":boot})
            raise controller_base.FatalWorkerError(f"{self.name}: live process group {pgid} survived SIGKILL; refusing new work")

    def ensure_unsafe_group_gone(self):
        runtime=self.db.load_runtime(self.name)
        if not runtime.get("unsafe_pgid"):
            return
        try:
            boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError as exc:
            raise controller_base.FatalWorkerError("Cannot determine boot ID for unsafe process group") from exc
        if runtime.get("unsafe_boot_id")==boot and self.group_alive(int(runtime["unsafe_pgid"])):
            raise controller_base.FatalWorkerError(f"Process group {runtime['unsafe_pgid']} still alive; no new task allowed")
        with self.db.write() as tx:
            tx.set_runtime(self.name,{"unsafe_pgid":None,"unsafe_boot_id":None})
        self.notice("unsafe-cleared","previous unsafe process group is gone; resuming",warning=False)

    def load_selector_idle(self) -> dict:
        """The orchestrator no-action idle state ``{signature, review_after}``, or {} when none."""
        runtime = self.db.load_runtime(self.name)
        if not runtime.get("selector_signature") and not runtime.get("selector_review_after"):
            return {}
        return {"signature": json.loads(runtime["selector_signature"]) if runtime.get("selector_signature") else None,
                "review_after": runtime.get("selector_review_after")}

    def set_selector_idle(self, signature, review_after):
        """Store (signature, review_after) for the idle selector; (None, None) clears it."""
        with self.db.write() as tx:
            tx.set_runtime(self.name, {
                "selector_signature": None if signature is None else json.dumps(signature, sort_keys=True),
                "selector_review_after": review_after})

    def set_memory_interrupt(self, pending: bool):
        with self.db.write() as tx:
            tx.set_runtime(self.name,{"memory_interrupt_pending":1 if pending else 0})

    def interrupt_memory_session(self):
        # #127 V2 2d (G1): a V1.1 marker the pending retirement request names is never interrupted here, on any path
        # (failed boot, a running cycle's stop, or one_iteration). The hold check runs before any flag or wrapper call.
        if self.legacy_hold_reason():
            return
        if not self.has_marker():
            self.set_memory_interrupt(False)
            return
        self.set_memory_interrupt(True)
        try:
            result=subprocess.run([sys.executable,self.wrapper,"--interrupt-owned"],cwd=self.directory,
                                  env=self.env(),capture_output=True,text=True,timeout=45)
            if result.returncode: raise controller_base.ControllerError("OpenCode interrupt not verified")
        except Exception as exc:
            controller_base.LOG.critical("%s: cannot verify interruption of owned OpenCode session; checkpoint retained: %s",self.name,exc)
            self.set_memory_interrupt(True)
            return
        self.set_memory_interrupt(False)

    def memory_gate(self):
        if self.stop.is_set():
            raise controller_base.ControllerError("Controller stopping; no new work")
        runtime=self.global_cfg.get("_memory_runtime")
        if runtime is not None:
            try:
                # Waits out bounded recovery (issue #134); admission is paused while it runs.
                if not runtime.verify(self.stop): raise controller_base.ControllerError("Controller stopping; no new work")
            except learning.MemoryError:
                learning.record_failure(runtime.failed)  # untagged: an integrity or exhausted failure is never transient
                raise

    @property
    def recovery_request_path(self) -> Path:
        return lifecycle.recovery_paths(self.state_home,self.name)[0]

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
            lifecycle.write_recovery_result(self.state_home,self.name,nonce,status,message)
        except (OSError,lifecycle.LifecycleError) as exc:
            controller_base.LOG.warning("%s: recovery result not written: %s",self.name,exc)

    def read_recovery_request(self) -> tuple[dict|None,str|None]:
        """Shared strict reader (lifecycle.read_recovery_request): (request, None) or (None, bounded reason)."""
        return lifecycle.read_recovery_request(self.state_home,self.name)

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
        checkpoint=self.load_checkpoint()
        if not checkpoint:
            return "no unfinished task"
        task=request["task"]
        if (checkpoint.get("kind"),checkpoint.get("number"))!=(task["kind"],task["number"]):
            return "task changed"
        if float(checkpoint.get("started") or 0)!=float(task["started"]):
            return "task was re-created"
        marker=self.marker()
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

    def guard_owned(self, pid: int) -> bool:
        """True only when pid leads its own group and belongs to this project (environ name and cwd). Never raises."""
        try:
            if os.getpgid(pid)!=pid:
                return False
            environ=Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            if f"AUTONOMY_PROJECT_NAME={self.name}".encode() not in environ:
                return False
            return Path(f"/proc/{pid}/cwd").resolve()==self.directory.resolve()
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

    def process_recovery_request(self):
        """Process one pending operator request. Never raises: every outcome is recorded in recovery.result.

        Called only from run(), inside its try block after the one-time startup validate (directly, or on the pass after
        RecoveryInterrupted makes the loop continue). A request is never processed while the controller is stopping.

        Order: stop a live guard group (fail closed), --interrupt-owned (rc 0 required), then retire_root(). Any failure
        keeps the checkpoint and marker and leaves retry/backoff untouched. Shared quota, drain, GitHub cooldowns and
        review/CI evidence are never touched here.
        """
        if self.stop.is_set():
            return  # shutdown: leave the request pending for the next controller start
        request,reason=self.read_recovery_request()
        if request is None:
            self.write_recovery_result(None,"rejected",f"request rejected: {reason}")
            self.consume_recovery_request(None)
            return
        nonce=request["nonce"]
        self.write_recovery_result(nonce,"in-progress","recovery accepted; verifying the bound task")
        try:
            self._process_bound_request(request)
        except controller_base.RecoveryStateUpdateFailed as exc:
            controller_base.LOG.critical("%s: recovery stopped the old execution but the checkpoint update failed: %s",self.name,exc)
            self.write_recovery_result(nonce,"failed",f"recovery failed: {str(exc)[:240]}")
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            controller_base.LOG.warning("%s: recovery failed, checkpoint and marker retained: %s",self.name,exc)
            self.write_recovery_result(nonce,"failed",f"recovery failed; checkpoint and marker kept: {str(exc)[:200]}")
        finally:
            self.consume_recovery_request(nonce)

    def _process_bound_request(self, request: dict):
        nonce=request["nonce"]
        rejection=self.recovery_binding_matches(request)
        if rejection:
            self.write_recovery_result(nonce,"rejected",f"request rejected: {rejection}; nothing was interrupted or changed")
            return
        if self.legacy_hold_reason():
            self.write_recovery_result(nonce,"rejected","request rejected: the project's V1.1 session is named by the "
                                       "pending retirement request; nothing was interrupted or changed")
            return
        marker=self.marker()
        if marker is not None:
            observed=self.observe_pending()
            if observed["state"]=="settled":
                # Nothing is interrupted or retired. Only the local retry and backoff are cleared, so reconciliation
                # is not delayed by them; the checkpoint, marker and recovery record are left to reconciliation.
                checkpoint=self.load_checkpoint()
                if checkpoint:
                    self.clear_retry(f"{checkpoint['kind']}:{checkpoint['number']}")
                self.worker_success()
                self.write_recovery_result(nonce,"completed",self.honest_outcome_message(
                    "work already completed; reconciliation takes over, nothing interrupted"))
                return
            guard_problem=self.terminate_guard_group(marker)
            if guard_problem:
                raise controller_base.ControllerError(guard_problem)
            if observed["state"]=="unstarted":
                # No turn was admitted (the session id may be preallocated). The wrapper's --clear-unstarted re-verifies
                # that nothing ran and only then removes the marker; a stopped guard may already have removed it.
                if self.has_marker():
                    self.clear_unstarted_marker()
                self._resume_same_task(nonce,"no OpenCode turn had started; marker cleared and the same task resumes")
                return
            self.interrupt_owned_execution()
            self.retire_root()
            self._resume_same_task(nonce,"owned execution stopped and retired; same task resumes with a fresh root")
            return
        self._resume_same_task(nonce,"no execution was running; same task resumes")

    def _resume_same_task(self, nonce: str, detail: str):
        """Only after a verified stop: keep the checkpoint, resume the same task, clear local retry/backoff only."""
        try:
            checkpoint=self.load_checkpoint()
            checkpoint["retry_same_task"]=True
            # One transaction: the same-task resume, the cleared recovery record and the local retry/backoff agree.
            with self.db.write() as tx:
                tx.save_checkpoint(self.name,{k: v for k, v in checkpoint.items() if k != "revision"})
                tx.set_recovery(self.name,None)
                tx.clear_retry(self.name,checkpoint["kind"],int(checkpoint["number"]))
                tx.set_backoff(self.name,failures=0,until=0.0,reason="")
        except (storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError) as exc:
            # The old execution is already stopped (and its root retired when one existed): never claim it was kept.
            raise controller_base.RecoveryStateUpdateFailed(f"recovery step done (any old root is already retired); checkpoint update failed: {str(exc)[:160]}") from exc
        message=self.honest_outcome_message(detail)
        self.write_recovery_result(nonce,"completed",message)

    def honest_outcome_message(self, detail: str) -> str:
        """Say what is still blocked. Recovery never claims development resumed while a shared gate holds."""
        blockers=[]
        try:
            if self.quota_blocked(): blockers.append("the shared AI availability check is pending")
            if controller_activation.drain_requested(self.state_home,self.lock_path): blockers.append("a live drain is requested")
            runtime=self.db.load_runtime(self.name)
            if runtime.get("unsafe_pgid"): blockers.append("an unsafe process group is pending")
            if runtime.get("memory_interrupt_pending"): blockers.append("a memory interrupt is pending")
        except (controller_base.ControllerError,storage.StorageError,sqlite3.Error,OSError,ValueError,TypeError,KeyError):
            # Best effort only: the recovery already happened, so this read never turns the outcome into a failure.
            return f"{detail}; shared gates could not be read, so development may still be blocked"
        if blockers:
            return f"{detail}; development is still blocked: {', '.join(blockers)}"
        return f"{detail}; the task resumes on the next pass"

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
            controller_base.LOG.warning("%s: recovery request not removed (ignored until it changes): %s",self.name,exc)

    def ensure_commit_hook(self):
        """Require the operator's identity, then install or refresh the managed DCO hook before an agent may commit."""
        try:
            dco.operator_identity(self.directory)
            status=dco.install_commit_hook(self.directory)
        except dco.DcoError as exc:
            raise controller_base.ControllerError(f"{self.name}: DCO sign-off: {exc}") from exc
        if status.startswith("skipped:"):
            self.notice("dco-hook-skipped",f"{status}; checkout {self.directory}",warning=False)

    def merge_body(self,pr:dict,method:str)->str|None:
        """The merge message body for `method`. Only squash and merge need the operator's identity; a missing one stops
        the merge before the merge call. Identity and body failures are ControllerErrors like the other merge gates."""
        try:
            operator=None if method=="rebase" else dco.operator_identity(self.directory)
            return controller_github.merge_message_body(self.repo,pr,method,self.directory,operator)
        except dco.DcoError as exc:
            raise controller_base.ControllerError(f"PR #{pr['number']}: DCO sign-off for the merge: {exc}") from exc

    def run_wrapper(self,prompt:str,kind:str,number:int,phase:str="code",timeout_seconds:int|None=None)->tuple[int,str]:
        """One process group per cycle. Preserve wrapper checkpoint on termination."""
        self.repeated_ai_failure=False
        self.recovery_turn_admitted=False
        if self.quota_blocked() or self.stop.is_set() or controller_activation.drain_requested(self.state_home,self.lock_path):
            return 75,"paid project dispatch deferred"
        if self.roles_unassigned_reason():
            # #127 slice 2 B1: no paid run while a native role has no model. Nothing is started, so nothing is retried.
            return managed_runtime.PAUSE_EXIT,"paid project dispatch deferred: native roles without a model"
        if self.recovery_request_pending():
            # No new run while an operator request waits: nothing was started, so no retry or handoff applies.
            raise controller_base.RecoveryInterrupted("operator recovery request pending; no new run started")
        self.ensure_commit_hook()
        logdir=self.pdir/"logs"
        logdir.mkdir(parents=True,exist_ok=True,mode=0o700)
        name=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")+f"-{kind}-{number}-{time.time_ns()}.log"
        logfile=logdir/name
        env=self.env()
        env["AUTONOMY_PHASE"]=phase
        env.update(self.start_repair_env())
        self.memory_gate()
        recovering=self.has_marker()
        budgeted=recovering and phase in self.RECOVERY_PHASES
        if budgeted:
            self.admit_recovery(kind,number,phase)
        if self.fresh_root_due():
            # A recovery root timed out or proved ineffective: retire it (interrupt + verify) before any fresh root.
            retired=None
            try:
                retired=subprocess.run([sys.executable,self.wrapper,"--retire-timed-out-root"],cwd=self.directory,
                                       env=self.env(),capture_output=True,text=True,timeout=90)
                if retired.returncode: raise controller_base.ControllerError("timed-out root not retired")
                controller_base.LOG.info("%s: timed-out project recovery marker retired before fresh admission",self.name)
            except Exception as exc:
                # Exit 3 (#260): the root is stopped but the checkout is unsafe. A recovery phase repairs it on the same root.
                checkout_refused=(retired is not None and retired.returncode==RETIRE_CHECKOUT_REFUSED
                                  and phase in self.RECOVERY_PHASES)
                if self.fresh_flag_is_budget() or checkout_refused:
                    # The request cannot be satisfied yet. Dropping the flag and the count lets the next admission
                    # continue the same root, which can repair the checkout.
                    self.set_recovery_record(None)
                    controller_base.LOG.warning("%s: fresh-root request refused; budget reset, same-root recovery continues: %s",self.name,exc)
                    return 75,"fresh-root request refused; budget reset, same-root recovery retried"
                controller_base.LOG.critical("%s: timed-out recovery root not verified inactive; fresh root deferred, checkpoint retained: %s",self.name,exc)
                return 75,"previous root not verified inactive; fresh root deferred, checkpoint retained"
            recovering=self.has_marker()
            budgeted=False  # the retired root is gone: this admission is a fresh root, not a recovery attempt
            # Only a replaced root carries the failure context; the record is consumed either way.
            prompt=self.consume_recovery_context(kind,number)+prompt
        elif not recovering:
            self.set_recovery_record(None)
        # Read after any retirement, so a replaced root's turns are compared with its own count (the fresh root starts at 0).
        attempts_before=self.resume_attempts()
        if budgeted and self.phase_rejection:
            # A same-root recovery prompt is the wrapper's own, so the work prompt's feedback never reaches it.
            # A fresh root is not budgeted: it has the reason in its work prompt, and the wrapper checks its own state.
            env["AUTOCONTROLLER_PHASE_REJECTION"]=self.phase_rejection
        if self.global_cfg.get("_memory_runtime") is not None and phase != "selection":
            token=learning.grant(self.state_home,self.pdir,self.repo,kind,number,self.has_marker())
            instructions=learning.instruction(self.pdir,token)
            env["AUTOCONTROLLER_LEARNING_INSTRUCTIONS"]=instructions
            prompt+=instructions
        # Failure identities already reported for this run's root before the spawn: the basis of the repeat test.
        marker_before=self.marker() or {}
        root_id=marker_before.get("session_id") if isinstance(marker_before.get("session_id"),str) else None
        before=self.quota.project_failures(f"project:{self.name}",root_id) if root_id else frozenset()
        with logfile.open("w",encoding="utf-8") as output:
            os.chmod(logfile,0o600)
            oc_args = [sys.executable,self.wrapper,"run","--auto"]
            if self.global_cfg.get("agent","orchestrator"):
                oc_args += ["--agent",str(self.global_cfg.get("agent","orchestrator"))]
            oc_args += ["--title",f"{self.name} {kind} #{number}",prompt]
            process=subprocess.Popen(oc_args,cwd=self.directory,env=env,stdout=output,stderr=subprocess.STDOUT,
                                     start_new_session=True)
            controller_base.LOG.info("%s starting %s #%s pid=%s log=%s",self.name,kind,number,process.pid,logfile)
            self.current=process
            deadline=time.monotonic()+int(timeout_seconds or self.global_cfg.get("cycle_timeout_seconds",14400))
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
                        if self.stop.is_set():
                            stop_cause="stop"
                        else:
                            identity=self.recovery_entry_identity() if self.recovery_request_pending() else None
                            if identity is not None and identity!=request_seen:
                                verdict=self.request_stops_wrapper()
                                if verdict is not None:  # a failed check is retried on the next tick, not cached
                                    request_seen=identity
                                    operator_verdict=verdict
                            if operator_verdict:
                                stop_cause="operator"
                        if stop_cause is None and time.monotonic()>deadline:
                            stop_cause="deadline"
                        if stop_cause is None:
                            stall=self.stall_check()
                            if stall is not None and not self.stop.is_set():  # a stop that arrived meanwhile wins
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
                    self.stop.wait(1)
                rc=process.wait()
                self.drain_group(process.pid)
            finally:
                self.current=None
            if stop_cause=="operator":
                # Operator interruption: the group is stopped, and no failure, retry, handoff or fresh-root path runs.
                # The request itself is processed by run() (see RecoveryInterrupted).
                self.prune_logs()
                raise controller_base.RecoveryInterrupted("operator recovery request")
            if not self.has_marker():
                self.stall_close()  # the owned execution ended: its event stream is no longer needed (issue #162)
            if self.global_cfg.get("_memory_runtime") is not None and not self.has_marker():
                self.clear_memory_grant()
            # A failed run reports its evidence before anything is counted. The first failure of a root closes the
            # gate for its own verification and costs nothing; only a repeat of an already-reported failure is a
            # project failure (flag). An observation that cannot be verified counts nothing.
            observation_failed=False
            if rc and stop_cause in (None,"deadline") and not self.stop.is_set() \
                    and not controller_activation.drain_requested(self.state_home,self.lock_path) and self.has_marker():
                try:
                    self.observe_pending()
                    new=(self.quota.project_failures(f"project:{self.name}",root_id)-before) if before else frozenset()
                    self.repeated_ai_failure=bool(before) and bool(new)
                except (controller_base.ControllerError,storage.StorageError,sqlite3.Error) as exc:
                    observation_failed=True
                    controller_base.LOG.warning("%s: AI failure observation not verified; nothing counted: %s",self.name,str(exc)[:200])
            # Only a turn the wrapper admitted is an attempt: it increments resume_attempts on the marker. A refusal
            # (quota evidence changed, root not stopped, API outage, live guard) changes nothing and counts nothing.
            self.recovery_turn_admitted=self.resume_attempts()>attempts_before
            if budgeted and self.recovery_turn_admitted and not self.stop.is_set() \
                    and not controller_activation.drain_requested(self.state_home,self.lock_path) and not observation_failed \
                    and (not self.quota_blocked() or self.repeated_ai_failure):
                self.count_recovery_attempt(kind,number,phase)
            if stop_cause=="stall" and (self.stop.is_set() or controller_activation.drain_requested(self.state_home,self.lock_path)):
                # A stop or drain arrived while the group was being killed: the stall is not recovered here. The
                # ordinary stopped path below returns rc 124 and keeps the marker for the next pass.
                stop_cause="stop"
            if stop_cause=="stall":
                # Model stall: the group is stopped; the shared tail retires the root and records one retry. Callers
                # then see StallRecovered (a RecoveryInterrupted), so no second retry, handoff or fresh root runs.
                self.prune_logs()
                checkpoint=self.load_checkpoint()
                marker=self.marker()
                if not checkpoint or marker is None:
                    raise controller_base.ControllerError("model stall recovery has no checkpoint or marker; nothing retired, no new work")
                self.stop_and_retire_pending(checkpoint,f"{checkpoint['kind']}:{checkpoint['number']}",marker,stall_reason,
                                             notice_key="model-stall",
                                             notice_text=f"owned OpenCode model request stalled; stopping it: {stall_reason}")
                raise controller_base.StallRecovered(stall_reason)
            if stopped:
                self.prune_logs()
                if recovering and not self.stop.is_set() and self.has_marker():
                    # A recovery execution timed out: the next run starts a fresh root instead of resuming it.
                    self.request_fresh_root("timeout")
                if self.stop.is_set() and self.global_cfg.get("_memory_runtime") is not None:
                    self.interrupt_memory_session()
                return 124,"terminated or timed out; checkpoint retained"
        self.memory_gate()
        # The log is read only for bounded error classification, not sent to journal.
        with logfile.open("rb") as stream:
            stream.seek(max(0,logfile.stat().st_size-128*1024))
            tail=stream.read().decode("utf-8",errors="replace")
        self.prune_logs()
        return rc,tail

    def selector_signature(self, board: list[dict]) -> dict:
        """Snapshot of the Project board and admitted Issues, using only GitHub, no AI.

        Comments (by anyone), updated_at and comment counts are never included, so
        an outsider comment cannot wake a new paid selection. Board rows carry body
        digests; Issue facts are comment-independent digests. Decide with selector_wake.

        Known limitation: only the 100 most recently updated issues are read. A board
        Issue outside that window when NO_ACTION was recorded is merged silently when
        it reappears. Its label, state, milestone or dependency changes then wake
        triage only at the daily review_after recheck. Board-row changes (title,
        status, priority, body) are still caught through the board digest.
        """
        rows = sorted((i["number"],i.get("title",""),i.get("status",""),
                       i.get("priority",""),i.get("item_id",""),i.get("body_sha256","")) for i in board)
        activity = controller_github.gh_json("api", f"repos/{self.repo}/issues?state=all&per_page=100&sort=updated&direction=desc")
        if not isinstance(activity,list):
            raise controller_base.ControllerError("GitHub issue activity response is not a list")
        ids={i["number"] for i in board}
        issues={str(int(i["number"])):controller_protocol.issue_content_digest(i) for i in activity
                if isinstance(i,dict) and i.get("number") in ids and "pull_request" not in i}
        return {"board":controller_protocol.sha256_json(rows),"issues":issues}

    def selection_snapshot(self, board: list[dict]) -> dict:
        """Snapshot taken before a selector run (issue #150): the newest repo comment ID and each board Issue's facts.

        The cursor is read first. Comment IDs increase repo-wide, so a reply made after this read has a larger ID; a reply
        made before it is already covered by the cursor. The open-Issue list is one page (100 most recent); a board Issue
        missing from it gets one exact read. Malformed answers raise and no AI call happens.
        """
        newest = controller_github.gh_json("api", f"repos/{self.repo}/issues/comments?sort=created&direction=desc&per_page=1")
        if not isinstance(newest, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), int)
                                               or isinstance(c.get("id"), bool) for c in newest):
            raise controller_base.ControllerError("GitHub issue comment response is not a list of comments with integer ids")
        cursor = newest[0]["id"] if newest else 0
        listed = controller_github.gh_json("api", f"repos/{self.repo}/issues?state=open&per_page=100")
        if not isinstance(listed, list) or any(not isinstance(i, dict) for i in listed):
            raise controller_base.ControllerError("GitHub open issue list response is not a list of objects")
        by_number = {int(i["number"]): i for i in listed if "number" in i}
        facts = {}
        for card in board:
            number = int(card["number"])
            issue = by_number.get(number)
            if issue is None:  # outside the first page or closed since the list: one exact read
                issue = controller_github.gh_json("api", f"repos/{self.repo}/issues/{number}")
            if not isinstance(issue, dict):
                raise controller_base.ControllerError("GitHub Issue response is not an object")
            facts[str(number)] = controller_protocol.blocker_facts(card, issue)
        return {"cursor": cursor, "facts": facts}

    def select_next_issue(self, board: list[dict], *, checkpoint: dict | None = None,
                          observed: dict | None = None):
        """One orchestrator triage session, with durable recovery before any model call.

        A selected Issue is validated against the LIVE Project and Issue state;
        Python never chooses between two eligible Issues.
        """
        if not checkpoint:
            checkpoint={"kind":"selection","number":0,
                        "url":f"https://github.com/{self.repo}",
                        "phase":"selection","started":time.time()}
            self.save_checkpoint(checkpoint)
        key="selection:0"
        retries=self.retry_map()
        retry_due=float(retries.get(key,{}).get("until",0))<=time.time()
        if not retry_due and not (observed and observed["state"]=="settled"):
            return
        # On resume use the current board (not a stale pre-reboot snapshot).
        if not self.has_marker() and not self.checkout_neutral():
            raise controller_base.ControllerError("Cannot select a new task with a dirty/non-main checkout")
        if "decision" not in checkpoint:
            tail=self.observed_answer(observed,lambda text: self.selection_evidence_complete(
                text,checkpoint.get("selection_head")))
            final_text=tail  # an observed answer is already the agent's final message
            if tail is None:
                if self.quota_blocked() or not retry_due:
                    return
                prompt=controller_protocol.selection_prompt(self.repo,self.actionable_issues(board))
                previous=str(retries.get(key,{}).get("reason") or "").strip()
                if previous:
                    prompt += ("\nPrevious selection attempt could not be applied: "
                               + previous[:250] + "\nRecheck live state and choose a valid alternative or NO_ACTION.\n")
                # F/D2: a paused selection stores no selection_head, so the stored checkpoint is unchanged on a pause.
                if self.roles_unassigned_reason():
                    return
                if not self.has_marker() and not self.actionable_issues(board):
                    # Only Issues awaiting human input and no owned session: no AI call. Finish the lingering selection
                    # so later passes reach Renovate, release and blocker polling normally (issue #150).
                    self.finish_checkpoint("selection-no-actionable", retry_key=key)
                    return
                if not self.has_marker():
                    # The snapshot must exist before the selector runs. A read failure raises here, so the worker's
                    # transient backoff applies and no AI call happens (issue #150).
                    checkpoint["selection_head"]=self.checkout_head()
                    checkpoint["selection_snapshot"]=json.dumps(self.selection_snapshot(self.actionable_issues(board)),sort_keys=True)
                    self.save_checkpoint(checkpoint)
                rc,tail=self.run_wrapper(prompt,"selection",0,phase="selection",
                                         timeout_seconds=int(self.global_cfg.get("selection_timeout_seconds",900)))
                if rc:
                    if rc==managed_runtime.PAUSE_EXIT:
                        return  # #127 F3: a role or model pause is never a failure, backoff or budget
                    if not self.stop.is_set() and not self.wrapper_failed():
                        self.retry(key,f"orchestrator selection exited {rc}",min_seconds=900)
                    return
            if self.has_marker() and (not self.settled_pending() or not self.selection_evidence_complete(
                    tail,checkpoint.get("selection_head"))):
                if not (self.settled_pending() and self.resume_attempts()):
                    return  # the next pass can reconcile the same root
                # A recovery turn already ran and settled. Go on to the decision check, so a missing decision takes the
                # retry backoff below instead of buying another recovery turn on every pass.
            # `tail` is the run log, which also carries tool output (outsider text can echo a blocker line there). A blocker
            # line in the log is never posted: it only decides whether a missing final message needs a retry (issue #249).
            log_blocker=any(controller_protocol.selection_blockers(tail))
            if final_text is None and log_blocker and self.has_marker():
                # Blocker lines count only in the agent's final message (issue #150).
                try:
                    final_text=self.observed_answer(self.observe_pending(),lambda _text: True)
                except controller_base.GitHubRateLimited:
                    raise
                except controller_base.ControllerError as exc:
                    self.notice("selection-final-message",f"selection final message not verified; rechecking on the next pass: {str(exc)[:200]}")
                if final_text is None:
                    return  # nothing saved: the next pass reconciles the same root
            if final_text is not None and log_blocker and not any(controller_protocol.selection_blockers(final_text)):
                self.notice("selection-blocker-unconfirmed","selection log has a blocker line that its settled final message does not repeat; blocker ignored")
            if final_text is None and log_blocker:
                # No marker, so there is no trusted final message to read blockers from.
                self.notice("selection-no-final-message","selection log has a blocker line but no settled final message; blocker ignored")
            try:
                if final_text is None and log_blocker and controller_protocol.selection_verdict(tail) is None:
                    # NO_ACTION after an unsettled run: retry with the normal backoff, never the 24-hour idle state (issue #249).
                    raise controller_base.ControllerError("the final message could not be verified, so its blocker line is unconfirmed; "
                                          "repeat any real blocker line in your final message")
                self.save_selection_decision(checkpoint,tail,board,final_text or "")
            except controller_base.ControllerError as exc:
                self.retry(key,str(exc),min_seconds=900)
                if self.has_marker():
                    # A settled session that gave no valid decision is not resumed again: the next attempt is a fresh selection.
                    self.release_settled(reconciling=False)
                return
        # Post or adopt the blocker comments once the decision is durable and before it is applied (issue #150).
        self.publish_pending_blockers(board)
        if self.has_marker() and not self.release_settled():
            return
        if checkpoint["decision"]=="none":
            signature=self.selector_signature(self.actionable_issues(board))
            with self.db.write() as tx:
                # Idle selection, its retry and the finished selection task commit together (Issue §3).
                tx.set_runtime(self.name,{"selector_signature":json.dumps(signature,sort_keys=True),
                                          "selector_review_after":time.time()+86400})
                kind,_,number=key.partition(":")
                tx.clear_retry(self.name,kind,int(number))
                if self.load_checkpoint():
                    tx.clear_recovery(self.name)
                    tx.finish_task(self.name,"selection-no-action")
            self.notice("triage-no-action","orchestrator reviewed backlog: no actionable Issue; monitoring GitHub changes",warning=False)
            return
        if checkpoint["decision"]!="issue" or not isinstance(checkpoint.get("chosen_issue"),int):
            raise controller_base.ControllerError("Invalid persisted agent selection decision")
        chosen=checkpoint["chosen_issue"]
        selected=self.project.item(chosen)
        if (selected is None or selected["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES or
            controller_github.issue_state(self.repo,chosen)!="open" or
            f"issue:{chosen}" in self.parked_keys() or
            self.db.load_blockers(self.name).get(chosen,{}).get("awaiting") or
            float(self.retry_map().get(f"issue:{chosen}",{}).get("until",0))>time.time()):
            checkpoint.pop("chosen_issue",None)
            checkpoint.pop("decision",None)
            self.save_checkpoint(checkpoint)
            self.retry(key,f"orchestrator selected unavailable/out-of-scope Issue #{chosen}",min_seconds=900)
            return
        self.set_selector_idle(None,None)
        self.clear_retry(key)
        # Persist the ownership transition BEFORE starting any new coding call.
        issue_checkpoint=self.new_task_checkpoint("issue",chosen,selected["url"])
        # Keep the model decision persisted until the GitHub status update
        # succeeds. A crash between Project update and checkpoint promotion
        # simply re-applies the same idempotent selected Issue (no AI replay).
        if selected["status"].lower() not in ("in progress","review"):
            self.project.set_status(selected,"In Progress")
        self.save_checkpoint(issue_checkpoint)
        self.notice("triage-selected",f"orchestrator selected Issue #{chosen}: {selected.get('title','')[:110]}",warning=False)

    def save_selection_decision(self, checkpoint: dict, tail: str, board: list[dict], final_text: str):
        """Persist the decision and its human-input blockers in ONE transaction (issue #150).

        The decision comes from the log `tail`; blocker lines come only from `final_text`, the agent's final message,
        because the log also carries tool output that an outsider could have printed. A blocker for an Issue already
        awaiting input leaves its row alone, also when that Issue is selected (select_next_issue rejects it). A blocker
        for an Issue that is not on the board, or for an Issue also selected, is ignored with a notice, never commented.
        """
        chosen=controller_protocol.selection_verdict(tail)
        checkpoint["decision"]=("none" if chosen is None else "issue")
        if chosen is not None:
            checkpoint["chosen_issue"]=chosen
        listed={int(i["number"]) for i in board}
        blockers=self.db.load_blockers(self.name)
        # The snapshot was taken before the selector ran: a reply or edit made during the run is after it and wakes the row.
        # Without one (a selection already running across the upgrade), facts are empty and the cursor is 0: the first
        # poll frees the row at most once, and nothing is lost.
        snapshot=json.loads(checkpoint["selection_snapshot"]) if checkpoint.get("selection_snapshot") else {}
        fresh={}
        reports,malformed=controller_protocol.selection_blockers(final_text)
        for line in malformed:
            self.notice("blocker-malformed",f"ignored a malformed orchestrator blocker line: {line}",warning=False)
        for number,report in reports.items():
            if number==chosen:
                self.notice(f"blocker-selected:{number}",f"orchestrator both selected and blocked Issue #{number}; the blocker is ignored",warning=False)
            elif number not in listed:
                self.notice(f"blocker-unlisted:{number}",f"orchestrator reported a blocker for Issue #{number}, which is not a listed candidate; ignored",warning=False)
            elif not blockers.get(number,{}).get("awaiting"):
                fresh[number]={**report,"awaiting":1,"nonce":os.urandom(12).hex(),"published":None,
                               "facts":snapshot.get("facts",{}).get(str(number),""),
                               "cursor":int(snapshot.get("cursor",0))}
        with self.db.write() as tx:
            for number,row in fresh.items():
                tx.save_blocker(self.name,number,row)
            if chosen is not None and not blockers.get(chosen,{}).get("awaiting"):
                tx.clear_blocker(self.name,chosen)
            # Make release of the wrapper marker and reapplication of this decision restart-safe.
            tx.save_checkpoint(self.name,{k:v for k,v in checkpoint.items() if k!="revision"})

    def actionable_issues(self, board: list[dict]) -> list[dict]:
        """Board Issues not awaiting human input (issue #150). Only these can start a selection."""
        blockers = self.db.load_blockers(self.name)
        return [i for i in board if not blockers.get(int(i["number"]), {}).get("awaiting")]

    def publish_pending_blockers(self, board: list[dict]) -> None:
        """Post, or adopt by nonce, the controller comment of every awaiting blocker not recorded yet (issue #150).

        Recording the comment only: replies are never processed here, so a crash cannot swallow a wake-up.
        A failure is a notice and is retried on a later pass; GitHubRateLimited propagates.
        """
        cards = {int(i["number"]): i for i in board}
        pending = [n for n, row in self.db.load_blockers(self.name).items()
                   if row["awaiting"] and row["published"] != row["nonce"] and n in cards]
        if not pending:
            return
        try:
            viewer = self.viewer()
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.notice("blocker-viewer", f"blocker comments not published yet; retrying: {str(exc)[:200]}")
            return
        for number in pending:
            try:
                self.publish_blocker(number, viewer)
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                self.notice(f"blocker-post:{number}", f"blocker comment for Issue #{number} not published; retrying: {str(exc)[:200]}")

    def publish_blocker(self, number: int, viewer: dict) -> None:
        row = self.db.load_blockers(self.name)[number]
        nonce = row["nonce"]
        first = f"{controller_protocol.BLOCKER_COMMENT_PREFIX}{nonce} -->"
        comments = controller_github.gh_api_pages(f"repos/{self.repo}/issues/{number}/comments?per_page=100")
        adopted = next((c for c in comments if controller_protocol.comment_author_id(c) == viewer["id"]
                        and str(c.get("body") or "").splitlines()[:1] == [first]), None)
        if adopted is None:  # the POST may have succeeded before a state save: adoption above prevents a duplicate
            body = "\n".join([
                first,
                "AutoController paused this Issue: the orchestrator found a blocker that autonomous work cannot resolve, "
                "so human input is needed. Other backlog work continues.",
                "",
                f"Blocker: {controller_protocol.blocker_code(row['blocker'])}",
                f"Needed: {controller_protocol.blocker_code(row['needed'])}",
                "",
                "To continue, reply with a new comment as a user with write access to this repository, or edit the Issue "
                "to resolve the blocker.",
            ])
            adopted = controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues/{number}/comments", "-f", f"body={body}")
        cid = adopted.get("id") if isinstance(adopted, dict) else None
        if not isinstance(cid, int) or isinstance(cid, bool):
            raise controller_base.ControllerError("blocker comment response has no comment id")
        with self.db.write() as tx:
            tx.save_blocker(self.name, number, {"published": nonce, "comment_ids": sorted({*row["comment_ids"], cid})})

    def reply_authorised(self, comment: dict, cache: dict) -> bool | None:
        """True for a user with write or higher; False when definitively not; None when verification is unavailable.

        One permission lookup per author per pass (``cache``). Only a 404 is definitive; any other failure is unavailable.
        """
        uid = controller_protocol.comment_author_id(comment)
        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        login = user.get("login")
        if uid is None or user.get("type") != "User" or not isinstance(login, str) or not login:
            return False
        if uid not in cache:
            try:
                data = controller_github.gh_json("api", f"repos/{self.repo}/collaborators/{login}/permission")
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                cache[uid] = False if controller_github._is_gone(exc) else None
            else:
                grant = data.get("permission") if isinstance(data, dict) else None
                subject = data.get("user") if isinstance(data, dict) else None
                if not isinstance(grant, str) or not isinstance(subject, dict) or subject.get("id") != uid:
                    cache[uid] = None  # malformed or about another account: unavailable, fail closed
                else:
                    cache[uid] = grant in ("admin", "write")
        return cache[uid]

    def poll_blockers(self, board: list[dict]) -> None:
        """AI-free pass over awaiting blockers (issue #150). Frees a row on a relevant Issue change or an authorised reply."""
        cards = {int(i["number"]): i for i in board}
        if self.db.load_blockers(self.name):
            with self.db.write() as tx:
                tx.prune_blockers(self.name, sorted(cards))
        self.publish_pending_blockers(board)
        rows = self.db.load_blockers(self.name)
        cache: dict = {}
        for number, row in rows.items():
            if not row["awaiting"] or number not in cards:
                continue
            try:
                self.check_blocker(number, cards[number], row, cache)
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                self.notice(f"blocker-check:{number}", f"blocker check for Issue #{number} deferred: {str(exc)[:200]}")

    def check_blocker(self, number: int, card: dict, row: dict, cache: dict) -> None:
        issue = controller_github.gh_json("api", f"repos/{self.repo}/issues/{number}")
        if not isinstance(issue, dict):
            raise controller_base.ControllerError("GitHub Issue response is not an object")
        facts = controller_protocol.blocker_facts(card, issue)
        freed = facts != row["facts"]
        cursor = last = int(row["cursor"])
        # Comments are read only for a published row. Before the controller's comment is recorded, a posted but unrecorded
        # comment from the controller's own account could count as a reply, so comments are never examined then.
        if not freed and row["published"] == row["nonce"]:
            known = set(row["comment_ids"])
            comments = controller_github.gh_api_pages(f"repos/{self.repo}/issues/{number}/comments?per_page=100")
            new = sorted((c for c in comments if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
                          and c["id"] > cursor and c["id"] not in known), key=lambda c: c["id"])
            unavailable = False
            for comment in new:
                verdict = self.reply_authorised(comment, cache)
                if verdict is None:
                    unavailable = True  # keep examining: a later authorised reply still frees the row
                    continue
                if verdict:
                    freed = True
                    break
                if not unavailable:
                    last = comment["id"]  # definitively unauthorised, and nothing unavailable before it
        if freed:
            # The cursor stays: a re-block gets its cursor from the selection snapshot that reported it (issue #150).
            with self.db.write() as tx:
                tx.save_blocker(self.name, number, {"awaiting": 0, "facts": facts})
                # A freed Issue is actionable again: drop the idle signature so the next pass selects (issue #150).
                tx.set_runtime(self.name, {"selector_signature": None, "selector_review_after": None})
            self.notice(f"blocker-freed:{number}", f"Issue #{number} changed or has a reply from an authorised user; re-evaluating", warning=False)
        elif last > cursor:
            with self.db.write() as tx:
                tx.save_blocker(self.name, number, {"cursor": last})

    @staticmethod
    def observed_answer(observed: dict | None, complete) -> str | None:
        if observed and observed["state"]=="settled" and not observed["evidence"]:
            text=observed.get("text","")
            if complete(text):
                return text
        return None

    def clear_unstarted_marker(self) -> None:
        """Ask the wrapper to remove an unstarted marker. Its verified checks decide; a refusal raises ControllerError."""
        controller_github.command([sys.executable,self.wrapper,"--clear-unstarted"],cwd=self.directory,env=self.env(),timeout=90)

    def clear_verified_unstarted_marker(self) -> bool:
        """Retry the same task only after the guard proves no turn was admitted."""
        if not self.has_marker():
            return False
        marker=self.marker() or {}
        if marker.get("status")!="starting" or marker.get("session_id"):
            return False
        try:
            self.clear_unstarted_marker()
        except controller_base.ControllerError as exc:
            self.notice("unstarted-marker",f"pre-session recovery probe deferred: {str(exc)[:200]}")
            return False
        self.notice("unstarted-cleared","verified no OpenCode session exists; retrying original task",warning=False)
        return True

    def settled_pending(self) -> bool:
        return self.has_marker() and (self.marker() or {}).get("status")=="settled"

    def release_settled(self, *, reconciling: bool = True) -> bool:
        """Remove a settled wrapper marker after the wrapper re-verified the same root. Failure keeps it.

        `reconciling=False` is for a closed Issue, where the checkpoint is dropped instead of reconciled.
        """
        try:
            controller_github.command([sys.executable,self.wrapper,"--release-settled"],cwd=self.directory,env=self.env(),timeout=120)
        except controller_base.ControllerError as exc:
            tail = "reconciling in the same root session" if reconciling else "backing off before the next attempt"
            self.notice("settled-release",f"settled cycle release refused; {tail}: {str(exc)[:1600]}")
            return False
        if self.global_cfg.get("_memory_runtime") is not None:
            self.clear_memory_grant()
        return True

    def clear_memory_grant(self):
        """Drop the project's memory grant row. A failure is logged, never raised: a stale row is rotated by the next grant."""
        try:
            with self.db.write() as tx: tx.set_memory_grant(self.name,None)
        except (storage.StorageError,sqlite3.Error):
            controller_base.LOG.exception("%s: cannot clear the memory grant; the next grant rotates it",self.name)

    def checkout_head(self) -> str | None:
        """HEAD of the checkout, or None when it cannot be read (the evidence gate then fails closed)."""
        try:
            return controller_github.command(["git","-C",str(self.directory),"rev-parse","HEAD"]).strip() or None
        except controller_base.ControllerError:
            return None

    def selection_evidence_complete(self, tail: str, head_before: str | None) -> bool:
        """Read-only selection: a valid decision, a neutral checkout and an unchanged HEAD."""
        try:
            controller_protocol.selection_verdict(tail)
        except controller_base.ControllerError:
            return False
        return head_before is not None and self.checkout_neutral() and self.checkout_head()==head_before

    def unpushed_work(self) -> bool:
        """True when the checkout has a commit ahead of its upstream (local, no network).

        The upstream ref moves only on push, so a local commit made after the approved head was pushed is
        detected. No upstream or any git error returns True (fail closed: treated as unpushed work).
        """
        try:
            count=controller_github.command(["git","-C",str(self.directory),"rev-list","--count","@{upstream}..HEAD"]).strip()
        except controller_base.ControllerError:
            return True
        return count!="0"

    @staticmethod
    def checkout_problems(branch: str, dirty: bool, repository_problem: str = "") -> list[str]:
        """What the agent must repair in the checkout. The wrapper's own finding, when given, is the more specific one."""
        problems=[]
        if repository_problem:
            problems.append(repository_problem)
        elif not branch:
            problems.append("HEAD is detached; switch to the task branch without losing commits")
        if dirty:
            problems.append("Checkout is dirty; preserve and commit legitimate changes, then push")
        return problems

    def push_problem(self, branch: str) -> str:
        """Name why unpushed_work() is true: no usable upstream, or commits ahead of it.

        unpushed_work() is also true when Git fails. That is not the agent's to repair, so anything else raises.
        """
        upstream,_,track=controller_github.command(["git","-C",str(self.directory),"for-each-ref",
                                  "--format=%(upstream)|%(upstream:track)",f"refs/heads/{branch}"]).strip().partition("|")
        if not upstream or track=="[gone]":
            return f"branch {branch} has no usable upstream; push it with its upstream set"
        if "ahead" in track:
            return f"branch {branch} has commits that are not pushed to its upstream"
        raise controller_base.ControllerError(f"Cannot compare branch {branch} with its upstream")

    @staticmethod
    def record_rejection(checkpoint: dict, reason: str):
        """Put the current rejection first in review_feedback. It replaces an earlier rejection and keeps other findings."""
        rest=str(checkpoint.get("review_feedback") or "")
        if rest.startswith(controller_protocol.REJECTION_PREFIX):
            rest=rest.partition("\n")[2]
        checkpoint["review_feedback"]=f"{controller_protocol.REJECTION_PREFIX}{reason}\n{rest}".strip()

    def code_evidence_complete(self, kind: str, number: int, pr: dict | None, observed: dict | None = None) -> bool:
        """Clean checkout with no unpushed work, plus an approve oracle review of a non-draft open PR.

        This only decides whether a paid same-root reconciliation turn is needed. The later `review_gate`
        lookup is deliberate, AI-free and remains authoritative (including B4); a False here only means
        "reconcile", never "merge". An agent's own wording is never evidence of completion.

        A False leaves the reason in `phase_rejection` for the next recovery prompt (issue #256). An unreadable
        check raises instead: an infrastructure failure is never handed to the agent. `observed` is this pass's
        wrapper observation, which carries the wrapper's own checkout finding.
        """
        self.phase_rejection=""
        branch,dirty=self.checkout_state()
        problems=self.checkout_problems(branch,dirty,str((observed or {}).get("repository_problem") or ""))
        if branch and self.unpushed_work():
            problems.append(self.push_problem(branch))
        if not pr or pr.get("state")!="open":
            problems.append("no open linked PR exists for this phase")
        elif pr.get("draft"):
            problems.append(f"PR #{pr.get('number')} is still a draft; complete the required local verification and the "
                            "independent `oracle` review, then mark it ready")
        if not problems:
            head=str((pr.get("head") or {}).get("sha") or "")
            evidence,reason,_clarify=self.review_evidence(kind,number,head)
            if evidence and evidence.get("outcome")=="approve":
                return True
            if evidence:
                reason=(f"oracle session {evidence.get('session')} requested changes for PR head {head[:12]}; "
                        "address its findings, then run a NEW `oracle` review")
            problems.append(f"independent `oracle` review evidence was not accepted: {reason}")
        # One bounded line. A reason may quote a file name that is not valid UTF-8 (a lone surrogate).
        self.phase_rejection=" ".join("; ".join(problems).split())[:1500].encode("utf-8","replace").decode()
        return False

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

    # Same-root recovery budget (issue #92). The record lives in controller.db, so it survives restarts.
    RECOVERY_PHASES = ("code", "repair")
    RECOVERY_FRESH_AFTER = 2

    def resume_attempts(self) -> int:
        """The wrapper's count of admitted recovery turns on the pending marker (0 when absent or unreadable)."""
        marker = (self.marker() or {})
        try:
            return int(marker.get("resume_attempts", 0)) if isinstance(marker, dict) else 0
        except (TypeError, ValueError):
            return 0

    def clear_recovery_budget(self):
        """Forget the budget: its count and a budget-made fresh-root request. A timeout request is kept (a
        separate obligation that the retire path consumes). Called when the phase advances or a budget is refused."""
        record=self.recovery_record()
        if record and record.get("fresh_root_due")=="timeout":
            self.set_recovery_record({**record,"count":0})
            return
        self.set_recovery_record(None)

    def fresh_flag_is_budget(self) -> bool:
        record = self.recovery_record()
        return bool(record) and record.get("fresh_root_due") == "budget"

    def fresh_root_due(self) -> str | None:
        """'timeout' or 'budget' when a fresh root was requested for the owned task, else None."""
        record = self.recovery_record()
        return record.get("fresh_root_due") if record else None

    def request_fresh_root(self, reason: str) -> bool:
        """Record a fresh-root request ('timeout' | 'budget') on the owned task's recovery row. False when no owned task.

        Without a record (a timed-out recovery that was never budgeted) a neutral record for the owned task is created.
        With no owned task the request is skipped and logged: a timeout path never raises.
        """
        record = self.recovery_record()
        if not record:
            checkpoint = self.load_checkpoint()
            if not checkpoint:
                # Every wrapper execution is owned by the project's unfinished task (the marker needs one), so this is
                # reached only when that task finished concurrently. Nothing to retire: skip, as the flag-file path did.
                controller_base.LOG.warning("%s: fresh-root request (%s) skipped: no owned task", self.name, reason)
                return False
            record = {"task": f"{checkpoint.get('kind')}:{checkpoint.get('number')}",
                      "phase": checkpoint.get("phase"), "evidence": {"head": None, "status": None}, "count": 0}
        with self.db.write() as tx:
            tx.set_recovery(self.name, {**record, "fresh_root_due": reason})
        return True

    @staticmethod
    def carry_timeout_request(record: dict | None, previous: dict | None) -> dict | None:
        """Keep a pending timeout fresh-root request across a count reset (the old fresh-root-due file survived resets).

        Only a 'timeout' request is carried. A 'budget' request is not: its count is what the reset clears.
        """
        if previous and previous.get("fresh_root_due") == "timeout":
            if record is None:
                # Unreadable evidence cannot be stored with the request: keep the request, with no evidence to match.
                return {"task": previous.get("task"), "phase": previous.get("phase"), "evidence": None, "count": 0,
                        "fresh_root_due": "timeout"}
            return {**record, "fresh_root_due": "timeout"}
        return record

    def recovery_evidence(self) -> dict | None:
        """Authoritative, deterministic failure evidence: checkout HEAD and a digest of the porcelain status.

        Agent wording, polls, elapsed time and restarts are deliberately not part of it. None means unreadable
        (the caller fails closed and counts nothing).
        """
        head = self.checkout_head()
        try:
            status = controller_github.command(["git", "-C", str(self.directory), "status", "--porcelain=v1"])
        except controller_base.ControllerError:
            return None
        if head is None:
            return None
        return {"head": head, "status": hashlib.sha256(status.encode("utf-8")).hexdigest()}

    def recovery_record(self) -> dict | None:
        return self.db.load_recovery(self.name)

    def set_recovery_record(self, record: dict | None):
        with self.db.write() as tx:
            tx.set_recovery(self.name, record)

    def admit_recovery(self, kind: str, number: int, phase: str):
        """Before a same-root recovery run: force fresh-root recovery after repeated ineffective attempts.

        The record counts attempts for one task, phase and evidence signature. Any change of phase or evidence
        restarts the count at zero. Only a repeat over unchanged evidence with the threshold reached requests
        the fresh root, which the existing retirement path then performs.
        """
        task = f"{kind}:{number}"
        evidence = self.recovery_evidence()
        record = self.recovery_record()
        if evidence is None:
            # Unreadable evidence resets the count, but a timeout request is an independent obligation: keep it.
            self.set_recovery_record(self.carry_timeout_request(None, record))
            return
        if (not record or record.get("task") != task or record.get("phase") != phase
                or record.get("evidence") != evidence):
            self.set_recovery_record(self.carry_timeout_request(
                {"task": task, "phase": phase, "evidence": evidence, "count": 0}, record))
            return
        if int(record.get("count", 0)) >= self.RECOVERY_FRESH_AFTER:
            self.request_fresh_root("budget")

    def count_recovery_attempt(self, kind: str, number: int, phase: str):
        """Called after an admitted same-root recovery run returned without a controller stop, drain or quota deferral.

        Unchanged evidence over the attempt is ineffective (count + 1). Changed evidence is material progress and
        starts a new count at zero for the new signature. Unreadable evidence resets the record (fail closed).
        """
        record = self.recovery_record()
        if not record or record.get("task") != f"{kind}:{number}" or record.get("phase") != phase:
            return
        evidence = self.recovery_evidence()
        if evidence is None or evidence != record.get("evidence"):
            fresh = {"task": f"{kind}:{number}", "phase": phase, "evidence": evidence, "count": 0}
            self.set_recovery_record(self.carry_timeout_request(fresh if evidence is not None else None, record))
            return
        record["count"] = int(record.get("count", 0)) + 1
        self.set_recovery_record(record)

    def consume_recovery_context(self, kind: str, number: int) -> str:
        """Called once a fresh root has replaced the timed-out one: resets the count and returns bounded context."""
        record = self.recovery_record()
        self.set_recovery_record(None)
        if not record or record.get("task") != f"{kind}:{number}":
            return ""
        count = int(record.get("count", 0))
        if count < self.RECOVERY_FRESH_AFTER:
            return ""
        reason = str(self.retry_map().get(f"{kind}:{number}", {}).get("reason") or "").strip()[:250]
        return ("Recovery context: the previous OpenCode root for this task made no verified progress after "
                f"{count} recovery attempts" + (f"; last retry reason: {reason}" if reason else "")
                + ". Pursue an alternative authorized approach and verify the phase evidence before finishing.\n\n")

    def interrupt_owned_execution(self):
        """Interrupt the owned execution through the wrapper (rc 0 required). Raises ControllerError when unverified."""
        # command() raises ControllerError on any nonzero rc or timeout: an unverified interrupt never reaches retire.
        controller_github.command([sys.executable,self.wrapper,"--interrupt-owned"],cwd=self.directory,env=self.env(),timeout=90)

    def retire_root(self):
        """Retire the timed-out or positively stopped recovery root through the wrapper. Raises when unverified."""
        controller_github.command([sys.executable, self.wrapper, "--retire-timed-out-root"],
                cwd=self.directory, env=self.env(), timeout=90)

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
        if not self.code_evidence_complete(kind, number, pr, observed):
            return False
        try:
            self.retire_root()
        except controller_base.ControllerError as exc:
            self.notice(f"stopped-root:{kind}:{number}", f"stopped root not retired; recovery continues: {str(exc)[:200]}")
            return False
        return True

    LEGACY_RELEASE_PHASES = ("release-approval", "release-publish", "release-verify")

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
                f"{self.name}: legacy release checkpoint in release-verify for {kind} "
                f"{checkpoint.get('number')}; a tag may already exist. Inspect the repository and "
                "release manually. The unfinished task is recorded in controller.db; `autocontroller status` shows "
                "its phase from the database.")
        self.notice(f"legacy-release:{kind}:{checkpoint.get('number')}",
                    f"dropping legacy release checkpoint {kind}:{checkpoint.get('number')} in phase {phase}; no tag was pushed")
        self.finish_checkpoint("legacy-release-dropped",retry_key=f"{kind}:{checkpoint.get('number')}")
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
        cp["legacy_review_resume"]=self.has_marker()
        old_feedback=str(cp.get("review_feedback") or "").strip()
        note=("Migrated from the former standalone review stage. Reconcile the "
              "current PR and any previous reviewer findings in its history/"
              "session logs. Complete required local verification, then perform a fresh independent `oracle` review "
              "inside the main orchestrator workflow, resolving real blockers "
              "through `fixer` before returning.")
        cp["review_feedback"]=(old_feedback+"\n"+note).strip()[-6000:]
        self.save_checkpoint(cp)
        key=f"{cp['kind']}:{cp['number']}"
        retry=self.retry_map().get(key) or {}
        if str(retry.get("reason","")).startswith("Independent review"):
            self.clear_retry(key)
        self.notice("migrated-review:"+key,
                    f"legacy review checkpoint {key} -> agent-led code/review",
                    warning=False)
        return cp

    def parked_keys(self) -> set[str]:
        """``kind:number`` keys of the imported parked tasks; excluded from selection and Renovate until restored."""
        return {f"{kind}:{number}" for kind, number in self.db.parked_subjects(self.name)}

    def restore_parked(self):
        """Promote one imported parked task to the owned slot, once the checkout is neutral and nothing else owns it.

        Mirrors the removed migrate_legacy_blockers gating: no owned checkpoint, no pending marker, neutral checkout.
        The promotion and its ``legacy_restored`` flag are one transaction; the restored task is checked against GitHub
        before any agent pass (see _cycle). Parked subjects stay excluded from selection until then.
        """
        if self.load_checkpoint() or self.has_marker() or not self.db.parked_subjects(self.name):
            return None
        if not self.checkout_neutral():
            return None
        with self.db.write() as tx:
            promoted = tx.promote_parked(self.name)
            if promoted is None:
                return None
            promoted.pop("revision", None)  # read-only in the checkpoint dict, rejected by tx.save_checkpoint
            tx.save_checkpoint(self.name, {**promoted, "legacy_restored": True})
        key = f"{promoted['kind']}:{promoted['number']}"
        self.notice(f"legacy-hold:{key}", f"{key}: legacy blocker hold reconciled into unified recovery", warning=False)
        return promoted

    def release_enabled(self) -> bool:
        # Enabled by default; only an explicit boolean false opts out.
        return self.release_cfg.get("enabled", True) is not False

    def viewer(self) -> dict:
        """Authenticated GitHub account. Identity is the numeric id; logins are never proof."""
        data=controller_github.gh_json("api","user")
        if not isinstance(data,dict) or isinstance(data.get("id"),bool) or not isinstance(data.get("id"),int) \
           or not isinstance(data.get("login"),str) or not data["login"]:
            raise controller_base.ControllerError("Cannot verify the authenticated GitHub account")
        return {"id":data["id"],"login":data["login"]}

    def load_release_state(self) -> dict:
        """The release state ``{"coordinator": ..., "decision": ...}`` read from controller.db (empty parts when absent)."""
        state: dict = {}
        coord = self.db.load_release(self.name)
        if coord is not None:
            state["coordinator"] = coord
        decision = self.db.load_decision(self.name)
        if decision is not None:
            state["decision"] = decision
        return state

    def save_release_state(self, state: dict):
        """Persist the coordinator and decision in one transaction.

        A coordinator with a different candidate resets its dependent evidence inside ``save_release``. A missing
        ``coordinator`` key finishes the unfinished release; a missing or None ``decision`` clears the decision.
        """
        coord = state.get("coordinator")
        decision = state.get("decision")
        with self.db.write() as tx:
            if isinstance(coord, dict):
                tx.save_release(self.name, coord)
            else:
                # The file-era state had no coordinator after a finished release; the whole state is written, so this matches.
                tx.finish_release(self.name)
            if isinstance(decision, dict):
                tx.set_decision(self.name, facts_key=decision["key"], outcome=decision["outcome"],
                                facts=decision["facts"])
            else:
                tx.clear_decision(self.name)

    def release_verify_pass(self, items: list[dict]):
        """Verify-only release pass (no AI). Failures must not stop development: the coordinator stays in verify."""
        try:
            self.release_step(items, ai_allowed=False)
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.notice("release-verify", f"release verification failed; development continues ({exc})")

    def release_verifying(self) -> bool:
        """True while the coordinator is in the post-tag verify phase (the tag is already pushed)."""
        coord=self.load_release_state().get("coordinator")
        return isinstance(coord,dict) and coord.get("phase")=="verify"

    def release_phase(self) -> str | None:
        """The coordinator's persisted phase, or None when no coordinator exists."""
        coord=self.load_release_state().get("coordinator")
        return coord.get("phase") if isinstance(coord,dict) else None

    def release_wait_on_ci(self) -> None:
        """Mark this pass as waiting on required CI or native publication: the CI poll interval applies (issue #166)."""
        self.release_ci_wait=True

    def release_poll_delay(self, before: str | None) -> int | None:
        """Delay after a release pass that ran, or None for the idle interval (issue #166).

        A pass that advanced the coordinator (a new one counts from create) returns the post-cycle delay, so the
        next deterministic step runs soon. An unchanged phase polls at the CI interval only when the pass recorded a
        genuine CI or publication wait. Every other wait (approval, a blocked gate or decision, a backward move, a
        finished or absent coordinator) uses the idle interval: no fast loop.
        """
        after=self.release_phase()
        if after is None or after=="prepare":
            return None
        if after==before:
            if self.release_ci_wait:
                return max(30,int(self.global_cfg.get("ci_poll_seconds",90)))
            return None
        if RELEASE_PHASE_RANK.get(after,-1)>RELEASE_PHASE_RANK.get(before or "create",-1):
            return int(self.global_cfg.get("post_cycle_seconds",15))
        return None

    def coordinator_number(self) -> int | None:
        coord=self.load_release_state().get("coordinator") or {}
        number=coord.get("number")
        return number if isinstance(number,int) and not isinstance(number,bool) else None

    def open_work(self, items: list[dict], prs: list[dict], retries: dict) -> bool:
        """Any unfinished engineering work blocks release decisions (pure, no GitHub calls).

        A retry entry blocks only while it still describes live work: an issue entry needs a non-terminal
        Project item; a renovate entry needs its open PR.
        Expired entries for vanished work never block (see `release_hold_reasons` for the notice).
        """
        reasons = self.release_hold_reasons(items, prs, retries)
        if reasons:
            self.notice("release-held", "release waits: " + "; ".join(reasons), warning=False, period=86400)
        return bool(reasons)

    def release_hold_reasons(self, items: list[dict], prs: list[dict], retries: dict) -> list[str]:
        """Why release waits on engineering work, one phrase each. Empty when nothing holds it."""
        coord = self.coordinator_number()
        open_items = {item["number"] for item in items
                      if item["number"] != coord and item["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES}
        reasons = [f"project item #{n} is not finished" for n in sorted(open_items)]
        open_renovate = {int(p["number"]) for p in prs if isinstance(p, dict) and releases.renovate_pr(p, self.repo)}
        if any(not isinstance(p, dict) for p in prs):
            reasons.append("an open pull request could not be read")
        reasons += [f"renovate PR #{n} is open" for n in sorted(open_renovate)]
        for key, entry in retries.items():
            kind, _, raw = str(key).partition(":")
            word = "is deferred" if isinstance(entry, dict) and entry.get("deferred") else "is retrying"
            if kind == "selection" and raw == "0":
                reasons.append("selection is retrying")
            elif kind == "issue" and self._issue_open(raw, items):
                reasons.append(f"{key} {word}")
            elif kind == "renovate" and raw.isdigit() and int(raw) in open_renovate:
                reasons.append(f"{key} {word}")
        return reasons

    def _issue_open(self, raw: str, items: list[dict]) -> bool:
        """An issue retry counts while its Project item is not terminal (a missing item is not work).

        Non-numeric keys cannot be matched to an item, so they stay blocking (fail closed).
        """
        if not raw.isdigit():
            return True
        item = next((i for i in items if i["number"] == int(raw)), None)
        return item is not None and item["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES

    def release_facts(self, baseline: dict | None, baseline_sha: str | None, main: str, *,
                      fresh: bool = False, state: dict | None = None, idle: bool = False) -> dict | None:
        """Compact, stable facts for the decision. None (plus a notice) when GitHub data is incomplete.

        Fails closed: a truncated PR search, an unreadable comparison, or more than 100 unreleased
        PRs (the gate needs every row to judge Renovate-only scope) yields no facts at all.

        Cache: one merged-PR search per pass. The stored facts are reused only when the baseline, its SHA, its
        publish time, main, the search total and the sorted PR numbers are all unchanged, so a PR that appears
        in the index later always changes the key. Only the per-PR data is cached (by number), and advisory
        verdicts are always looked up again from the advisory IDs named in Renovate PRs.

        `fresh=True` (before coordinator creation or publishing) bypasses both caches: every PR is read again
        and the snapshot is replaced.
        """
        tag = baseline.get("tag_name") if baseline else None
        published_at = baseline.get("published_at") if baseline else None
        try:
            total, numbers = self.merged_search(baseline, main, idle=idle and not fresh)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            self.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
            return None
        pre_key = {"baseline": tag, "baseline_sha": baseline_sha, "main": main, "published_at": published_at,
                   "search_total": total, "numbers": numbers}
        cached = self.load_facts_snapshot()
        cached_facts = cached.get("facts") if isinstance(cached.get("facts"), dict) else {}
        if cached and cached.get("pre_key") == pre_key and not fresh:
            ids = cached.get("advisory_ids") if isinstance(cached.get("advisory_ids"), list) else None
            try:
                advisories = releases.verified_high_severity(ids, controller_github.gh_json) if ids is not None else None
            except controller_base.GitHubRateLimited:
                raise
            except (ValueError, controller_base.ControllerError) as exc:
                self.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
                return None
            if advisories is not None:
                facts = dict(cached_facts, security=advisories)
                return self.with_attribution_flag(self.with_maintenance_flag(facts, baseline), baseline, main, state)
        try:
            prs = self.fetch_unreleased_prs(published_at, numbers, fresh=fresh)
            ahead = 0
            if tag:
                data = controller_github.gh_json("api", f"repos/{self.repo}/compare/{tag}...{main}")
                ahead = data.get("ahead_by") if isinstance(data, dict) else None
                if isinstance(ahead, bool) or not isinstance(ahead, int):
                    raise ValueError("commit comparison unavailable")
            # Advisory IDs come from Renovate PR bodies only; the verdict is looked up on every pass.
            ids = sorted({ident for p in prs if releases.renovate_pr(p, self.repo)
                          for ident in releases.security_advisory_ids(p.get("body") or "")})
            advisories = releases.verified_high_severity(ids, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            self.notice("release-facts", f"release facts unavailable; no release decision ({exc})")
            return None
        # Every row decides the Renovate-only scope and the counts; only the first 100 rows reach the AI.
        rows = [{"n": int(p["number"]), "title": str(p.get("title") or "")[:200],
                 "renovate": releases.renovate_pr(p, self.repo)} for p in prs]
        renovate_count = sum(1 for row in rows if row["renovate"])
        facts = {"baseline": tag, "baseline_sha": baseline_sha, "main": main,
                 "commits_ahead": ahead, "unreleased": rows[:RELEASE_FACTS_ROW_LIMIT],
                 "unreleased_total": len(rows), "non_renovate_total": len(rows) - renovate_count,
                 "renovate_count": renovate_count, "maintenance_eligible": False,
                 # Always False by design: one coordinator slot, and a pending FEATURE coordinator absorbs new scope by requalification, never by a second release.
                 "unfinished_work": 0, "pending_feature": False,
                 "security": advisories}
        self.save_facts_snapshot({"pre_key": pre_key, "facts": dict(facts), "advisory_ids": ids})
        return self.with_attribution_flag(self.with_maintenance_flag(facts, baseline), baseline, main, state)

    def merged_search(self, baseline: dict | None, main: str, *, idle: bool) -> tuple[int, list[int]]:
        """Merged-PR search since the baseline. An idle pass reuses a stored result for RELEASE_RECHECK_SECONDS.

        Only the idle path may reuse it, and only for the same baseline tag. The result is stored with the
        baseline cache, so a later search (after the window) sees any PR the index has added in the meantime.
        """
        tag = baseline.get("tag_name") if baseline else None
        cache = self.load_facts_snapshot().get("baseline_cache")
        # A moved main always searches again: the unreleased set is what a new commit can change.
        if idle and isinstance(cache, dict) and cache.get("tag") == tag and cache.get("search_main") == main \
                and time.time() - float(cache.get("search_at", 0) or 0) < RELEASE_RECHECK_SECONDS \
                and isinstance(cache.get("search_numbers"), list) and isinstance(cache.get("search_total"), int):
            return cache["search_total"], [int(n) for n in cache["search_numbers"]]
        total, numbers = releases.merged_pr_numbers(self.repo, self.base_branch,
                                                    baseline.get("published_at") if baseline else None, controller_github.gh_json)
        if isinstance(cache, dict) and cache.get("tag") == tag:
            cache.update(search_at=time.time(), search_main=main, search_total=total, search_numbers=numbers)
            self._write_facts({**self.load_facts_snapshot(), "baseline_cache": cache})
        return total, numbers

    def attribution_rows(self, baseline: dict) -> list[dict]:
        """Unreleased merged PRs since the baseline as the attribution check needs them: {"n", "renovate"}.

        Fresh reads only. Raises ValueError or ControllerError on any unreadable answer.
        """
        total, numbers = releases.merged_pr_numbers(self.repo, self.base_branch, baseline.get("published_at"), controller_github.gh_json)
        prs = self.fetch_unreleased_prs(baseline.get("published_at"), numbers, fresh=True)
        return [{"n": int(p["number"]), "renovate": releases.renovate_pr(p, self.repo)} for p in prs]

    def technical_commit_attribution(self, baseline: dict, sha: str) -> tuple[str | None, list[str]]:
        """(reason, unattributed). Reason is None when every commit from the baseline to `sha` is a verified
        unreleased Renovate PR. `unattributed` lists the SHAs with no verified Renovate PR, and is non-empty only
        for a definitive answer: a readable commit list in which some commit is not attributed. An unreadable or
        truncated answer is a refusal with `unattributed` empty, so it is never stored as a direct commit.

        Fresh reads only (no cache). Fails closed on every error.
        """
        try:
            rows = self.attribution_rows(baseline)
            shas = releases.compare_commit_shas(self.repo, baseline["tag_name"], sha, controller_github.gh_json)
            bad = releases.unattributed_commits(self.repo, self.base_branch, shas, rows, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError) as exc:
            return f"commit attribution unavailable ({exc})", []
        if bad:
            return f"{len(bad)} commit(s) not attributable to a verified Renovate PR (first {bad[0][:12]})", bad
        return None, []

    def fetch_unreleased_prs(self, published_at: str | None, numbers: list[int], *, fresh: bool = False) -> list[dict]:
        """Unreleased merged PRs for `numbers`, with per-PR data cached by number (a merged PR does not change).

        A cached PR is re-checked for merge time and base; anything that no longer qualifies is dropped.
        `fresh=True` reads every PR again and does not use the cache.
        """
        cache = {} if fresh else self.load_pr_cache()
        current = {}
        for number in numbers:
            pr = cache.get(str(number)) if isinstance(cache.get(str(number)), dict) else None
            if pr is None:
                # A merged fork PR is read (never raises): it is simply not a verified Renovate PR.
                pr = controller_github.pr_data(self.repo, number, merged_fork_ok=True)
            current[str(number)] = releases.slim_pr(pr)
        # Only a changed mapping is written: an unchanged pass does not rewrite the file.
        if current != self.load_pr_cache():
            self.save_pr_cache(current)
        return releases.unreleased_prs(self.repo, self.base_branch, published_at, controller_github.gh_json,
                                       lambda repo, n: current[str(n)], numbers=numbers)

    def load_pr_cache(self) -> dict:
        state = self.db.load_cache(self.name, "pr")
        return state if isinstance(state, dict) else {}

    def save_pr_cache(self, cache: dict):
        with self.db.write() as tx:
            tx.set_cache(self.name, "pr", cache, at=time.time())

    def with_attribution_flag(self, facts: dict, baseline: dict | None, main: str, state: dict | None) -> dict:
        """Set `unattributed_commits` from the coordinator's persisted refusal for this baseline and main.

        Not cached: applied to every read, so the facts cache key does not change with it. True only while the
        stored refusal names the same baseline tag and a candidate that is still an ancestor of main (the caller
        drops it otherwise). When True, one synthetic non-Renovate row (`n` None) is added to `unreleased` and
        counted in `non_renovate_total`, so the AI sees the unattributed work as data and the gate refuses
        technical types on the usual Renovate-only rule. The decision key changes with the flag, so the AI is
        asked once and the answer is cached under that key.
        """
        coord = (state or {}).get("coordinator") if isinstance(state, dict) else None
        refusal = coord.get("attribution_refused") if isinstance(coord, dict) else None
        base_tag = baseline.get("tag_name") if baseline else None
        # Matches the main it was verified against: the refused candidate itself, or a later main it was confirmed
        # to be an ancestor of when the candidate moved (refusal_survives_move stores that main).
        flagged = bool(isinstance(refusal, dict) and refusal.get("baseline") == base_tag
                       and main in (refusal.get("candidate"), refusal.get("verified_main")))
        facts["unattributed_commits"] = flagged
        if flagged:
            unreleased = [dict(row) for row in facts.get("unreleased", []) if isinstance(row, dict)]
            unreleased.append({"n": None, "title": "commit(s) on main without a pull request", "renovate": False})
            facts["unreleased"] = unreleased
            facts["unreleased_total"] = int(facts.get("unreleased_total", 0)) + 1
            facts["non_renovate_total"] = int(facts.get("non_renovate_total", 0)) + 1
        return facts

    def with_maintenance_flag(self, facts: dict, baseline: dict | None) -> dict:
        """Set `maintenance_eligible` from the stored Renovate count and the current date (not cached)."""
        days = int(self.release_cfg.get("maintenance_days", 14))
        minimum = int(self.release_cfg.get("maintenance_min_renovate_prs", 3))
        facts["maintenance_eligible"] = bool(baseline) \
            and releases.released_since(baseline, datetime.now(timezone.utc)) >= days \
            and int(facts.get("renovate_count", 0)) >= minimum
        return facts

    def _write_facts(self, snapshot: dict):
        with self.db.write() as tx:
            tx.set_cache(self.name, "facts", snapshot, at=time.time())

    def load_facts_snapshot(self) -> dict:
        state = self.db.load_cache(self.name, "facts")
        if not isinstance(state, dict):
            return {}
        cache = state.get("baseline_cache")
        if cache is not None:
            release = cache.get("release") if isinstance(cache, dict) else None
            valid = isinstance(cache, dict) and cache.get("version") == 1 and "release" in cache \
                and (release is None or (isinstance(release, dict)
                     and set(release) == {"tag_name", "published_at"}))
            if not valid:
                state.pop("baseline_cache", None)
                self._write_facts(state)
        return state

    def save_facts_snapshot(self, snapshot: dict):
        # The baseline cache lives in the same cache row under its own key and survives a facts write.
        kept = self.load_facts_snapshot().get("baseline_cache")
        self._write_facts({**snapshot, "baseline_cache": kept} if kept else snapshot)

    def idle_baseline(self, *, fresh: bool = False) -> tuple[dict | None, str | None]:
        """(scheduling fields of the latest release, its tag target), cached unless fresh is requested."""
        cache = self.load_facts_snapshot().get("baseline_cache")
        now = time.time()
        if not fresh and isinstance(cache, dict) and now - float(cache.get("at", 0) or 0) < RELEASE_RECHECK_SECONDS:
            return cache["release"], cache.get("tag_sha")
        release = self.release_latest()
        baseline = {key: release[key] for key in ("tag_name", "published_at")} if release else None
        baseline_sha = controller_github.tag_target(self.repo, baseline["tag_name"]) if baseline else None
        if baseline and not baseline_sha:
            raise controller_base.ControllerError(f"Release {baseline['tag_name']} has no resolvable tag")
        self.save_baseline_cache({"version": 1, "at": now, "tag": baseline["tag_name"] if baseline else None,
                                  "release": baseline, "tag_sha": baseline_sha})
        return baseline, baseline_sha

    def save_baseline_cache(self, cache: dict | None):
        snapshot = self.load_facts_snapshot()
        if cache is None:
            snapshot.pop("baseline_cache", None)
        else:
            snapshot["baseline_cache"] = cache
        self._write_facts(snapshot)

    def drop_baseline_cache(self):
        """Forget the cached baseline and its search. Called on every release mutation this controller makes."""
        self.save_baseline_cache(None)

    def release_step(self, items: list[dict], ai_allowed: bool = True):
        """Release coordination. Never runs while a task checkpoint exists (caller guarantees).

        Without a coordinator this decides whether a release is due (design §3 B1-B7). AI runs only
        when the facts changed, the shared quota is clear and `release:0` is not backing off.
        """
        if not self.release_enabled():
            return
        state = self.load_release_state()
        if isinstance(state.get("coordinator"), dict):
            self.coordinate_release(state, items, ai_allowed)
            return
        baseline, baseline_sha = self.idle_baseline()
        main = self.base_head()
        if baseline_sha == main:
            return
        ci = controller_github.main_ci_state(self.repo, main, self.required_workflow)
        if ci != "passed":
            self.notice("release-main-ci", f"{self.required_workflow} on main {main[:12]} is {ci}; release waits for it to pass", warning=False)
            return
        facts = self.release_facts(baseline, baseline_sha, main, idle=True)
        if facts is None:
            return
        if not facts["unreleased"] and facts["commits_ahead"] <= 0:
            return
        outcome = self.release_decision_for(state, facts, ai_allowed)
        if outcome is None:
            return
        error = releases.gate_decision(outcome, facts)
        if error:
            self.notice("release-gate", f"release decision {outcome} rejected by policy gate: {error}")
            return
        if outcome == "NO_RELEASE":
            return
        # Cached idle facts may have been superseded by an external release or a changed main. Refresh every
        # decision input before persisting a coordinator; reusing the decision is safe only when its key matches.
        baseline, baseline_sha = self.idle_baseline(fresh=True)
        main = self.base_head()
        if baseline_sha == main:
            return
        if controller_github.main_ci_state(self.repo, main, self.required_workflow) != "passed":
            return
        facts = self.release_facts(baseline, baseline_sha, main, fresh=True)
        if facts is None or (not facts["unreleased"] and facts["commits_ahead"] <= 0):
            return
        outcome = self.release_decision_for(state, facts, ai_allowed)
        if outcome is None:
            return
        error = releases.gate_decision(outcome, facts)
        if error:
            self.notice("release-gate", f"release decision {outcome} rejected by policy gate: {error}")
            return
        if outcome == "NO_RELEASE":
            return
        # Before any coordinator, approval request or tag: the native workflow must be ready.
        if not self.release_workflow_gate(self.viewer(), main):
            return
        state["coordinator"] = {"number": None, "nonce": os.urandom(16).hex(), "type": outcome,
                                "phase": "create", "baseline": facts["baseline"], "candidate": main,
                                "tag": None, "version_scope": [],
                                "qualification": {"sha": None, "run_id": None, "dispatched_at": None},
                                "request": None}
        self.save_release_state(state)
        # A coordinator now owns the release: its paths read the baseline, tag and search fresh from here on.
        self.drop_baseline_cache()
        self.coordinate_release(state, items, ai_allowed)

    def release_decision_for(self, state: dict, facts: dict, ai_allowed: bool) -> str | None:
        """Cached decision keyed by facts; one AI call per facts change, persisted before any API write."""
        key = releases.facts_key(facts)
        cached = state.get("decision") or {}
        if isinstance(cached, dict) and cached.get("key") == key and cached.get("outcome") in releases.RELEASE_TYPES:
            return cached["outcome"]
        backoff = float(self.retry_map().get("release:0", {}).get("until", 0))
        if not ai_allowed or self.quota_blocked() or backoff > time.time() or self.release_ai_pause():
            return None
        try:
            outcome = self.release_decision(facts)
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            # ai_text already recorded any typed quota block; any failure backs off, no replay.
            self.retry("release:0", f"release decision call failed: {exc}")
            return None
        if outcome is None:
            self.retry("release:0", "release decision reply was malformed")
            return None
        state["decision"] = {"key": key, "outcome": outcome, "facts": facts}
        self.save_release_state(state)
        return outcome

    COORDINATOR_MARKER = "<!-- autocontroller-release-coordinator nonce="

    def coordinator_body(self, coord: dict, notes: str = "") -> str:
        lines = [f"{self.COORDINATOR_MARKER}{coord['nonce']} -->",
                 f"Autonomous {coord['type']} release coordination. Controller-owned; do not edit.",
                 "", f"- Baseline: {coord.get('baseline') or 'none'}",
                 f"- Candidate commit: `{coord.get('candidate') or 'pending'}`",
                 f"- Tag: `{coord.get('tag') or 'pending'}`"]
        if notes:
            lines += ["", "Release notes preview:", "", notes]
        return "\n".join(lines)

    COORDINATOR_TITLE_PREFIX = "Release coordination:"

    def is_coordinator_ticket(self, row: dict) -> bool:
        """A coordinator is an open Issue whose FIRST body line is the marker and whose title starts with the prefix.

        A marker quoted anywhere else (or in an issue with another title) is someone else's work.
        """
        body = str(row.get("body") or "")
        first_line = body.split("\n", 1)[0].rstrip("\r")
        return (first_line.startswith(self.COORDINATOR_MARKER)
                and str(row.get("title") or "").startswith(self.COORDINATOR_TITLE_PREFIX))

    def discover_coordinators(self, viewer: dict) -> list[dict]:
        """Open Issues created by the verified viewer that are coordinator tickets (see is_coordinator_ticket)."""
        rows = controller_github.gh_api_pages(f"repos/{self.repo}/issues?state=open&creator={viewer['login']}&per_page=100")
        found = []
        for row in rows:
            if not isinstance(row, dict) or row.get("pull_request"):
                continue
            user = row.get("user") if isinstance(row.get("user"), dict) else {}
            if user.get("id") != viewer["id"] or isinstance(user.get("id"), bool):
                continue
            if self.is_coordinator_ticket(row):
                found.append(row)
        return found

    def ensure_coordinator(self, state: dict, viewer: dict):
        """Create phase: adopt or create the coordinator Issue, persist its number, admit to Project.

        A crash after POST is recovered by the persisted nonce in the marker. More than one
        legitimate coordinator is ambiguous and fails closed.
        """
        coord = state["coordinator"]
        found = self.discover_coordinators(viewer)
        if len(found) > 1:
            raise controller_base.ControllerError(f"{len(found)} legitimate release coordinator Issues exist; refusing to choose")
        if found:
            adopted = found[0]
            if self.COORDINATOR_MARKER + coord["nonce"] + " -->" not in str(adopted.get("body") or ""):
                # Local state was lost or differs: the one legitimate ticket is adopted and re-marked.
                self.remark_coordinator(adopted, coord)
            number = int(adopted["number"])
        else:
            title = f"Release coordination: {coord['type']} release"
            created = controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues",
                              "-f", f"title={title}", "-f", f"body={self.coordinator_body(coord)}")
            number = created.get("number") if isinstance(created, dict) else None
            if not isinstance(number, int) or isinstance(number, bool):
                raise controller_base.ControllerError("GitHub did not return the coordinator Issue number")
        coord["number"] = number
        self.save_release_state(state)
        self.admit_coordinator(number)

    def remark_coordinator(self, row: dict, coord: dict):
        """Rewrite the marker line of the adopted ticket to the persisted nonce (the body is otherwise kept)."""
        number = int(row["number"])
        body = str(row.get("body") or "")
        remarked = re.sub(r"<!-- autocontroller-release-coordinator nonce=[0-9a-fA-F]+ -->",
                          f"{self.COORDINATOR_MARKER}{coord['nonce']} -->", body, count=1)
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.repo}/issues/{number}", "-f", f"body={remarked}")
        self.notice(f"release-coordinator-remark:{number}",
                    f"adopted release coordinator #{number} and rewrote its marker nonce", warning=False)

    def project_item(self, number: int) -> dict | None:
        return self.project.item(number)

    def admit_coordinator_item(self, number: int) -> dict:
        """The coordinator's Project item: added when absent, re-read, and fail closed if it still is not visible."""
        item = self.project_item(number)
        if item is None:
            controller_github.gh_json("project", "item-add", str(self.project.number), "--owner", self.project.owner,
                    "--url", f"https://github.com/{self.repo}/issues/{number}", "--format", "json")
            item = self.project_item(number)
        if item is None:
            raise controller_base.ControllerError(f"coordinator #{number} is not visible in the Project after admission")
        return item

    def admit_coordinator(self, number: int):
        """Reopen a closed coordinator, ensure Project membership, and set In Progress. Never blocker-labelled."""
        if controller_github.issue_state(self.repo, number) != "open":
            controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.repo}/issues/{number}", "-f", "state=open")
        item = self.admit_coordinator_item(number)
        if item["status"].lower() != "in progress":
            self.project.set_status(item, "In Progress")

    def reset_coordinator(self, coord: dict, *, phase: str, candidate: str | None = None,
                          keep_refusal: bool = False):
        """Invalidate everything that depended on the previous candidate or baseline."""
        # The request nonce is dropped too: the next request gets a new one, so no earlier request is re-adopted.
        coord.update(phase=phase, request=None, request_nonce=None,
                     qualification={"sha": None, "run_id": None, "dispatched_at": None})
        # A stored attribution refusal names one (baseline, candidate). A reset that moves to a new candidate drops
        # it unless the caller checked that the refused candidate is still an ancestor (refusal_survives_move).
        # The publish refusal resets without a candidate and keeps it, so the next pass does not re-read.
        if candidate is not None and not keep_refusal:
            coord.pop("attribution_refused", None)
        # Notes are authored for one candidate: a different candidate regenerates them. The notes text does not name the
        # SHA, so validation alone cannot catch this.
        if candidate is not None and candidate != coord.get("candidate"):
            coord.pop("notes", None)
        if candidate is not None:
            coord["candidate"] = candidate

    def refusal_survives_move(self, coord: dict, baseline: dict | None, main: str) -> bool:
        """True when the stored attribution refusal still applies to the new main.

        It applies when the baseline is unchanged, the refused candidate is an ancestor of `main` (compare status
        ahead or identical), and at least one stored unattributed SHA is still unattributed: `commits/{sha}/pulls`
        has no merged, verified Renovate PR into the base for it. Those SHAs are re-read now, so a lagging
        `commits/{sha}/pulls` that has since cleared does not keep a verified Renovate PR blocked. When True the
        stored SHAs are narrowed to the still-unattributed subset and the refusal is stored as `verified_main`.

        Only reduces cost: the publish attribution still runs in full on whatever candidate is finally published.
        Any read error, a missing or over-limit SHA list, or a cleared list drops the refusal (fail closed).
        """
        refused = coord.get("attribution_refused")
        base_tag = baseline.get("tag_name") if baseline else None
        if not isinstance(refused, dict) or not base_tag or refused.get("baseline") != base_tag:
            return False
        stored = refused.get("unattributed")
        if not isinstance(stored, list) or not stored:
            return False        # nothing recorded to re-check (over the limit or an older state): must recheck all
        try:
            data = controller_github.gh_json("api", f"repos/{self.repo}/compare/{refused.get('candidate')}...{main}")
            if not (isinstance(data, dict) and data.get("status") in ("ahead", "identical")):
                return False
            rows = self.attribution_rows(baseline)
            still = releases.unattributed_commits(self.repo, self.base_branch, stored, rows, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError):
            return False
        if not still:
            return False        # every stored SHA is attributed now: the refusal is stale
        refused["unattributed"] = still
        refused["verified_main"] = main
        return True

    def coordinate_release(self, state: dict, items: list[dict], ai_allowed: bool):
        """Advance the single coordinator. Every pass re-reads main and the baseline first."""
        viewer = self.viewer()
        coord = state["coordinator"]
        if coord.get("number") is None or coord.get("phase") == "create":
            self.ensure_coordinator(state, viewer)
            coord["phase"] = "prepare"
            self.save_release_state(state)
        main = self.base_head()
        baseline = self.release_latest()
        base_tag = baseline["tag_name"] if baseline else None
        # M4: a crash after the tag was pushed and the release published leaves a coordinator whose tag is
        # already the baseline. Finish it straight away: no reset, no refreshed decision, no second version.
        tag, candidate = coord.get("tag"), coord.get("candidate")
        if tag and candidate and base_tag == tag and controller_github.tag_target(self.repo, tag) == candidate:
            self.release_verify(state, viewer, baseline, main, ai_allowed)
            return
        if base_tag != coord.get("baseline") and base_tag != coord.get("tag"):
            coord["baseline"] = base_tag
            self.reset_coordinator(coord, phase="prepare", candidate=main)
            coord["tag"], coord["version_scope"] = None, []
        if coord["phase"] in ("prepare", "qualify", "approval", "publish") and main != coord.get("candidate"):
            keep = self.refusal_survives_move(coord, baseline, main)
            self.reset_coordinator(coord, phase="prepare", candidate=main, keep_refusal=keep)
        # A verifying coordinator is finalising: admitting it would reopen it and regress its Done status. Admission
        # happens here, after any reset out of verify, and before technical refresh so waiting still keeps it admitted.
        if coord["phase"] != "verify":
            self.admit_coordinator(int(coord["number"]))
        if coord["type"] != "FEATURE" and coord["phase"] != "verify":
            if not self.refresh_technical_type(state, baseline, main, ai_allowed):
                self.save_release_state(state)
                return
        self.save_release_state(state)
        handler = {"prepare": self.release_prepare, "qualify": self.release_qualify,
                   "approval": self.release_approval, "publish": self.release_publish,
                   "verify": self.release_verify}.get(coord["phase"])
        if handler is None:
            raise controller_base.ControllerError(f"unknown release coordinator phase {coord['phase']!r}")
        # Publish is gated inside release_publish, after its crash-recovery check (tag already ours -> verify).
        if coord["phase"] in ("prepare", "qualify", "approval") and not self.release_workflow_gate(viewer, main):
            return
        handler(state, viewer, baseline, main, ai_allowed)

    def refresh_technical_type(self, state: dict, baseline: dict | None, main: str, ai_allowed: bool) -> bool:
        """Technical coordinators follow current facts. FEATURE replaces them; HOTFIX/MAINTENANCE may switch.

        NO_RELEASE keeps the coordinator open and waiting (no Issue writes); a later facts change is re-decided.
        Returns False when the coordinator must wait (notice already emitted).
        """
        coord = state["coordinator"]
        baseline_sha = controller_github.tag_target(self.repo, baseline["tag_name"]) if baseline else None
        facts = self.release_facts(baseline, baseline_sha, main, state=state)
        if facts is None:
            return False
        outcome = self.release_decision_for(state, facts, ai_allowed)
        if outcome is None:
            return False
        if outcome == "FEATURE":
            # A patch tag must never leak into a FEATURE release: choose a fresh version.
            coord.update(type="FEATURE", tag=None, version_scope=[])
            # The refusal was for a technical type; FEATURE goes through approval and never reads it.
            coord.pop("attribution_refused", None)
            self.reset_coordinator(coord, phase="prepare")
            return True
        if outcome == "NO_RELEASE":
            # Keyed on the decision, with a long period: each distinct decision is noticed once, not hourly.
            self.notice(f"release-technical-wait:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} waits: current decision is NO_RELEASE "
                        f"(facts {releases.facts_key(facts)[:12]})",
                        warning=False, period=7 * 24 * 3600)
            return False
        error = releases.gate_decision(outcome, facts)
        if error:
            # The message is the dedupe key's value: an identical refusal is noticed once a week, not hourly.
            self.notice(f"release-technical-gate:{coord['number']}",
                        f"{coord['type']} coordinator waits: current decision {outcome}, gate {error}",
                        warning=False, period=7 * 24 * 3600)
            return False
        if outcome != coord["type"]:
            # HOTFIX and MAINTENANCE share the next-patch tag: keep it, and re-run prepare so the Issue body
            # and the qualification/publish state describe the new type.
            coord["type"] = outcome
            self.reset_coordinator(coord, phase="prepare")
        return True

    RECOVERY_TAG_LIMIT = 10  # bounded walk over patch versions whose native release run failed (issue #193)

    def recovery_tag(self, tag: str, main: str) -> tuple[str, str | None]:
        """Next free patch tag above a tag whose native release workflow failed for its own commit (issue #193).

        Returns (tag, target): the tag to use and the commit it already points at (None when absent). The failed tag is
        never moved or deleted. A tag at `main` or an absent tag is used as chosen. Any other existing tag advances only
        while the release workflow shows a confirmed failure for that tag at its target; otherwise the caller's existing
        collision refusal applies. Stateless: derived from GitHub on every pass.
        """
        wf = str(self.release_cfg.get("workflow", "release.yml"))
        for _ in range(self.RECOVERY_TAG_LIMIT):
            target = controller_github.tag_target(self.repo, tag)
            if target is None or target == main:
                return tag, target
            run_id, errors = releases.release_workflow_failure(self.repo, wf, tag, target, controller_github.gh_json)
            if errors or run_id is None:
                return tag, target
            tag = releases.next_patch_tag(tag)
        # Bound reached while every tag so far had a failed run: the next tag is unread, so its target is read here.
        return tag, controller_github.tag_target(self.repo, tag)

    def release_version_scope(self, prs: list[dict]) -> list[int]:
        """Sorted numbers of every unreleased PR in the release scope, of any release type.

        This is what the notes were generated from: `coord["version_scope"]` stores it on every path that picks a tag,
        and a different list makes the notes stale (issue #194). A new FEATURE version is asked only when the
        non-Renovate part changes (`version_bump_scope`)."""
        return sorted(int(p["number"]) for p in prs)

    def version_bump_scope(self, prs: list[dict]) -> list[int]:
        """Sorted numbers of the unreleased non-Renovate PRs: the part of the scope a FEATURE version depends on."""
        return sorted(int(p["number"]) for p in prs if not releases.renovate_pr(p, self.repo))

    def version_reusable(self, coord: dict, prs: list[dict]) -> bool:
        """True when the persisted FEATURE tag still fits: the non-Renovate part of the stored scope, after dropping
        the PRs that are Renovate now, equals the current non-Renovate scope. A late Renovate PR does not change the
        version; the notes are regenerated separately (release_prepare/release_publish). Stored lists from earlier
        versions hold only non-Renovate numbers (or [] for technical types), so the same comparison applies to them."""
        renovate_now = {int(p["number"]) for p in prs if releases.renovate_pr(p, self.repo)}
        stored = {int(n) for n in coord.get("version_scope") or []}
        return sorted(stored - renovate_now) == self.version_bump_scope(prs)

    def release_prepare(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Choose the exact tag, check collisions, write the coordinator body, then qualify."""
        coord = state["coordinator"]
        base_tag = baseline["tag_name"] if baseline else None
        prs = self.release_prs_for_notes(baseline)
        if not prs:
            # No merged PR is attributed to this release (direct commits only, or no PRs yet): wait before any version
            # call or write. Placeholder notes are never generated, persisted or published.
            self.notice(f"release-notes:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} waits: no merged PR is attributed to "
                        "the release notes", warning=False, period=7 * 24 * 3600)
            self.save_release_state(state)
            return
        # A FEATURE kept on its failed tag (issue #193) recovers the next free patch directly: no version call, the same
        # scope rule as choose_tag. Otherwise choose_tag reuses a persisted tag for the same scope or proposes one.
        failed = coord.get("tag")
        # Notes name only the PRs of the scope they were generated from. Any change of the full scope (a PR the search
        # index had not shown yet, of any type or of Renovate) makes them stale: drop them and regenerate once.
        if coord.get("notes") and coord.get("version_scope") != self.release_version_scope(prs):
            coord.pop("notes", None)
        recovered = self.recovery_tag(failed, main) if failed and coord["type"] == "FEATURE" else None
        if recovered is not None and recovered[0] != failed:
            # The kept FEATURE tag has a confirmed failed run: take the next free patch without a version call.
            tag, target = recovered
        else:
            tag = self.choose_tag(state, baseline, ai_allowed, prs)
            if tag is None:
                return
            # Persist the choice and its scope before any further GitHub read (recovery_tag, the evidence reads), so a
            # rate limit there cannot lose a paid version call (issue #194).
            coord["version_scope"], coord["tag"] = self.release_version_scope(prs), tag
            self.save_release_state(state)
            tag, target = self.recovery_tag(tag, main)
        # Stored on every path that picks a tag (including a configured target_version and the recovery path), so the
        # notes of this scope and the scope itself are persisted together and publish can compare them.
        coord["version_scope"] = self.release_version_scope(prs)
        coord["tag"] = tag
        if target is not None and target != main:
            self.notice("release-tag-collision", f"tag {tag} already exists at {target[:12]}, not {main[:12]}; refusing")
            coord["tag"] = None
            self.save_release_state(state)
            return
        notes = coord.get("notes")
        if releases.release_notes_errors(notes, tag, base_tag, prs, self.repo):
            # Settle the tag, the scope and any dropped notes before the paid call: a rate limit or a failure during the
            # evidence reads then leaves the new scope saved with no notes, never old notes beside a new scope (issue #194).
            self.save_release_state(state)
            notes = self.generate_release_notes(state, tag, base_tag, prs, ai_allowed)
            if notes is None:
                return
        coord["notes"] = notes
        self.save_release_state(state)
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.repo}/issues/{coord['number']}",
                "-f", f"title=Release coordination: {coord['type']} release",
                "-f", f"body={self.coordinator_body(coord, notes)}")
        coord["phase"] = "qualify"
        self.save_release_state(state)

    def generate_release_notes(self, state: dict, tag: str, base_tag: str | None, prs: list[dict],
                               ai_allowed: bool) -> str | None:
        """AI-authored notes from the bundled skill and untrusted evidence. None (and a wait) when not generated.

        One isolated tool-less call through `ai_text`, like the decision. Failures and invalid output back off under
        `release:0`; nothing is persisted, so no placeholder or title list is ever published.
        """
        backoff = float(self.retry_map().get("release:0", {}).get("until", 0))
        if not ai_allowed or self.quota_blocked() or backoff > time.time() or self.release_ai_pause():
            self.save_release_state(state)
            return None
        try:
            skill = (Path(__file__).resolve().parent / "skills" / "github-release" / "SKILL.md").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self.retry("release:0", f"release notes skill unreadable: {exc}")
            self.save_release_state(state)
            return None
        try:
            evidence = self.release_notes_evidence(state, prs, base_tag, tag)
            prompt = releases.notes_prompt(skill, tag, base_tag, evidence)
        except controller_base.GitHubRateLimited:
            raise
        except (controller_base.ControllerError, ValueError) as exc:
            self.retry("release:0", f"release notes evidence failed: {exc}")
            self.save_release_state(state)
            return None
        try:
            reply = self.ai_text(prompt, "release notes")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.retry("release:0", f"release notes call failed: {exc}")
            self.save_release_state(state)
            return None
        notes = releases.compose_notes(tag, base_tag, self.repo, reply)
        errors = releases.release_notes_errors(notes, tag, base_tag, prs, self.repo)
        if not errors:
            # The link check runs only on notes the structural check accepted (an oversized reply is refused first).
            errors = releases.notes_link_errors(notes, self.repo, tag, base_tag, evidence["documentation"],
                                                evidence["screenshots"])
        if errors:
            self.retry("release:0", "release notes invalid: " + "; ".join(errors))
            self.save_release_state(state)
            return None
        return notes

    def release_notes_evidence(self, state: dict, prs: list[dict], base_tag: str | None, tag: str) -> dict:
        """Bounded, untrusted evidence for the notes: scope PRs, the Issues they close, the source diff, advisories."""
        pull_requests = [{"number": p["number"], "title": p.get("title"), "body": p.get("body"),
                          "renovate": releases.renovate_pr(p, self.repo)} for p in prs]
        closing = sorted({n for p in prs for n in releases.closing_issue_numbers(p.get("body"))})[:40]
        closed_issues = []
        for number in closing:
            if len(closed_issues) >= 20:
                break
            item = self.project.item(number)
            if item is None:
                continue
            try:
                issue = controller_github.gh_json("api", f"repos/{self.repo}/issues/{number}")
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError:
                continue
            if isinstance(issue, dict) and not issue.get("pull_request"):
                closed_issues.append({"number": number, "title": issue.get("title"), "body": issue.get("body")})
        changed, compare_files = [], []
        if base_tag:
            data = controller_github.gh_json("api", f"repos/{self.repo}/compare/{base_tag}...{state['coordinator']['candidate']}")
            compare_files = data.get("files") if isinstance(data, dict) else None
            changed = releases.changed_files(compare_files)
        candidate = state["coordinator"]["candidate"]
        documentation, screenshots = releases.notes_documents(self.repo, candidate, compare_files or [], controller_github.gh_json)
        main_state = controller_github.main_ci_state(self.repo, candidate, self.required_workflow)
        facts = (state.get("decision") or {}).get("facts", {})
        advisories = facts.get("security") if isinstance(facts.get("security"), list) else []
        return {"pull_requests": pull_requests, "closed_issues": closed_issues, "changed_files": changed,
                "documentation": documentation, "screenshots": screenshots,
                "checks": {"required_workflow": self.required_workflow, "main_ci": main_state},
                "release_assets": [a.replace("{tag}", tag) for a in self.release_cfg.get("required_assets", [])],
                "verified_advisories": [a for a in advisories if isinstance(a, dict)]}

    def blocker_label(self) -> str:
        """The configured `release.blocker_label`; the canonical `release-blocker` when unset."""
        return str(self.release_cfg.get("blocker_label", releases.RELEASE_BLOCKER_LABEL))

    def ensure_repair_label(self):
        """Create the configured blocker label before a repair Issue carries it (existing projects never got it from onboarding).

        A look-alike label or an unreadable listing raises ControllerError, so the repair path fails closed like its other errors.
        """
        try:
            releases.ensure_release_blocker_label(self.repo, controller_github.gh_api_pages, controller_github.command, self.blocker_label())
        except ValueError as exc:
            raise controller_base.ControllerError(str(exc)) from exc

    def qualification_config(self) -> tuple[str, tuple[str, ...]] | None:
        """Product qualification: explicit config, else the VM workflow only for the controller's own repo."""
        workflow = self.release_cfg.get("qualification_workflow")
        jobs = self.release_cfg.get("qualification_jobs")
        if workflow is None and self.repo == self.update_repository:
            return releases.VM_LIFECYCLE_WORKFLOW, tuple(releases.VM_JOBS)
        if workflow is None or not jobs:
            return None
        return str(workflow), tuple(str(j) for j in jobs)

    def release_qualify(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Required CI and product qualification. FEATURE only; technical types go straight to publish."""
        coord = state["coordinator"]
        ci = controller_github.main_ci_state(self.repo, coord["candidate"], self.required_workflow)
        if ci != "passed":
            self.notice("release-qualify-ci", f"{self.required_workflow} on candidate {coord['candidate'][:12]} is {ci}; waiting", warning=False)
            if ci == "pending":
                self.release_wait_on_ci()
            return
        qual = self.qualification_config() if coord["type"] == "FEATURE" else None
        if qual is None:
            coord["phase"] = "approval" if coord["type"] == "FEATURE" else "publish"
            self.save_release_state(state)
            return
        workflow, jobs = qual
        run_id, pending, errors = releases.qualification_run(self.repo, workflow, coord["candidate"], jobs, controller_github.gh_json)
        if errors:
            self.notice("release-qualify-read", "qualification state unreadable; waiting: " + "; ".join(errors))
            return
        q = coord["qualification"]
        if run_id is None:
            if pending:
                self.release_wait_on_ci()
                return
            self.report_missing_qualification_jobs(coord, viewer, workflow, jobs)
            failed_id, failed_errors = releases.failed_qualification_run(self.repo, workflow, coord["candidate"], controller_github.gh_json)
            if failed_errors:
                self.notice("release-qualify-read", "qualification failure state unreadable; waiting: " + "; ".join(failed_errors))
                return
            if failed_id is not None:
                # Never re-dispatch for a failed SHA: one repair Issue, then wait for main to change.
                self.ensure_repair_issue(viewer, coord["candidate"], failed_id, workflow)
                self.notice(f"release-qualify-failed:{coord['candidate']}",
                            f"qualification failed for {coord['candidate'][:12]} (run {failed_id}); repair Issue admitted", period=86400)
                return
            dispatched = q.get("dispatched_at") if q.get("sha") == coord["candidate"] else None
            if dispatched and time.time() - float(dispatched) < 6 * 3600:
                self.release_wait_on_ci()
                return
            previous = q.copy()
            q.update(sha=coord["candidate"], run_id=None, dispatched_at=time.time())
            self.save_release_state(state)  # persist before the API write
            try:
                # The dispatch endpoint answers success with an empty body: only the exit status counts, not stdout.
                controller_github.command(["gh", "api", "--method", "POST",
                         f"repos/{self.repo}/actions/workflows/{workflow}/dispatches", "-f", f"ref={self.base_branch}"],
                        timeout=180)
            except (controller_base.GitHubRateLimited, github_api.Stopped) as exc:
                if isinstance(exc, github_api.Stopped) or not exc.dispatched:
                    coord["qualification"] = previous
                    self.save_release_state(state)
                raise
            self.notice("release-qualify-dispatch", f"dispatched {workflow} for {coord['candidate'][:12]}", warning=False)
            self.release_wait_on_ci()
            return
        q.update(sha=coord["candidate"], run_id=run_id)
        coord["phase"] = "approval" if coord["type"] == "FEATURE" else "publish"
        self.save_release_state(state)

    QUALIFICATION_JOBS_MARKER = "<!-- autocontroller-qualification-jobs digest="

    def report_missing_qualification_jobs(self, coord: dict, viewer: dict, workflow: str, jobs: tuple[str, ...]) -> None:
        """Comment once on the coordinator Issue when a successful run lacks a configured job name (issue #248).

        Informational only: the qualification gate and the dispatch flow are unchanged. Dedupe is stateless: the hidden
        first line is a digest of the mismatch, not the run id, so polls, a re-dispatch with the same mismatch, a restart
        or a lost POST response never post a second comment. A failed read or POST is noticed and retried next pass.
        """
        found = releases.missing_qualification_jobs(self.repo, workflow, coord["candidate"], jobs, controller_github.gh_json)
        if found is None:
            return
        run_id, missing, observed = found
        number = int(coord["number"])
        first = f"{self.QUALIFICATION_JOBS_MARKER}{controller_protocol.sha256_json([workflow, coord['candidate'], missing, observed])} -->"
        try:
            comments = controller_github.gh_api_pages(f"repos/{self.repo}/issues/{number}/comments?per_page=100")
            if any(controller_protocol.comment_author_id(c) == viewer["id"] and str(c.get("body") or "").splitlines()[:1] == [first]
                   for c in comments):
                return
            plural = len(missing) > 1
            body = "\n".join([
                first,
                f"Release qualification passed, but the configured {'jobs' if plural else 'job'} "
                f"{', '.join(controller_protocol.blocker_code(n) for n in missing)} {'do' if plural else 'does'} not appear in the run.",
                f"Available jobs: {', '.join(controller_protocol.blocker_code(n) for n in observed)}.",
                f"Workflow: {controller_protocol.blocker_code(workflow)}. Run: https://github.com/{self.repo}/actions/runs/{run_id}",
                "",
                "To resume, either correct `release.qualification_jobs` in the controller configuration and run "
                "`autocontroller apply`, or correct the job name in the workflow. No reply is needed.",
            ])
            controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues/{number}/comments", "-f", f"body={body}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.notice(f"release-qualify-jobs:{number}",
                        f"qualification job mismatch comment not posted; retrying: {str(exc)[:200]}")

    def release_approval(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Owner approval for FEATURE. Zero AI: polls GitHub comments only; request posted at most once per candidate."""
        coord = state["coordinator"]
        number, tag, sha = int(coord["number"]), coord["tag"], coord["candidate"]
        comments = controller_github.gh_api_pages(f"repos/{self.repo}/issues/{number}/comments?per_page=100")
        request = coord.get("request")
        request_row = next((c for c in comments if isinstance(c, dict) and request
                            and c.get("id") == request.get("id")), None)
        if request is not None and not releases.request_valid(request_row, tag, sha, viewer["id"]):
            # Deleted, edited or foreign request: drop it and post a fresh one on the same Issue.
            self.notice(f"release-request-reset:{tag}", f"approval request for {tag} is missing or invalid; reposting", warning=False)
            coord["request"] = request = None
            self.save_release_state(state)
        if request is None:
            self.post_or_adopt_request(state, comments, number, viewer, tag, sha)
        if self.approval_granted(comments, coord["request"], tag, sha, viewer):
            coord["phase"] = "publish"
            self.save_release_state(state)
            return
        self.notice(f"release-approval:{tag}",
                    f"OWNER APPROVAL REQUIRED for {tag} at {sha[:12]}: see GitHub Issue #{number}", period=86400)

    def approval_granted(self, comments: list[dict], request: dict | None, tag: str, sha: str, viewer: dict) -> bool:
        """Approval is judged against the persisted request record (id, created_at, tag, sha).

        The live comment is only confirmed by `request_valid`, which checks the marker line and the
        viewer's numeric id; `approval_valid` then compares the approval to the persisted anchor.
        """
        if not isinstance(request, dict):
            return False
        live = next((c for c in comments if isinstance(c, dict) and c.get("id") == request.get("id")), None)
        if not releases.request_valid(live, tag, sha, viewer["id"]):
            return False
        # The live row must still be the request the controller persisted (same creation stamp, tag, sha).
        if live.get("created_at") != request.get("created_at") or request.get("tag") != tag or request.get("sha") != sha:
            return False
        # approval_valid reads the request's tag/sha beside the live body; both were just confirmed.
        return releases.approval_valid(comments, {**live, "tag": tag, "sha": sha}, tag, sha, viewer["id"])

    def post_or_adopt_request(self, state: dict, comments: list[dict], number: int, viewer: dict,
                              tag: str, sha: str) -> dict:
        """Adopt only the request carrying the persisted nonce, else POST one. Persisted before the POST.

        A nonce is minted with every new request, so an earlier request for the same SHA (approved or not)
        is never re-adopted after a reset.
        """
        coord = state["coordinator"]
        nonce = coord.get("request_nonce")
        if not isinstance(nonce, str) or not nonce:
            nonce = coord["request_nonce"] = os.urandom(12).hex()
            self.save_release_state(state)  # the nonce is persisted before any POST
        adopted = next((c for c in comments if releases.request_valid(c, tag, sha, viewer["id"])
                        and f"request nonce={nonce}" in str(c.get("body") or "")), None)
        if adopted is None:
            posted = controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues/{number}/comments",
                             "-f", f"body={releases.approve_request_body(tag, sha, nonce=nonce)}")
            adopted = posted if isinstance(posted, dict) else None
        if adopted is None or not releases.request_valid(adopted, tag, sha, viewer["id"]):
            raise controller_base.ControllerError("approval request response is not a valid viewer-authored request")
        request = {"id": adopted["id"], "created_at": adopted["created_at"], "tag": tag, "sha": sha}
        coord["request"] = request
        self.save_release_state(state)
        return request

    def release_publish(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Final re-check, then one annotated tag push. The tag is never moved."""
        coord = state["coordinator"]
        tag, sha = coord["tag"], coord["candidate"]
        if main != sha:
            keep = self.refusal_survives_move(coord, baseline, main)
            self.reset_coordinator(coord, phase="prepare", candidate=main, keep_refusal=keep)
            self.save_release_state(state)
            return
        if baseline and coord.get("baseline") != baseline["tag_name"]:
            self.reset_coordinator(coord, phase="prepare")
            self.save_release_state(state)
            return
        existing = controller_github.tag_target(self.repo, tag)
        if existing == sha:
            # Crash after a successful push but before persisting verify: the tag is already ours.
            coord["phase"] = "verify"
            self.save_release_state(state)
            return
        if existing is not None:
            raise controller_base.ControllerError(f"tag {tag} already points at {existing}, not candidate {sha}; refusing")
        if self.open_work(self.project.active_items(), controller_github.renovate_prs(self.repo), self.retry_map()):
            return
        if not self.publish_rechecks_pass(state, viewer, baseline, sha):
            return
        notes = coord.get("notes")
        prs = self.release_prs_for_notes(baseline)
        # The release scope (every type, Renovate PRs included) is re-read here: a PR merged or indexed since the notes
        # were generated makes them stale, so they are regenerated before any tag (issue #194).
        scope_moved = coord.get("version_scope") != self.release_version_scope(prs)
        if scope_moved or releases.release_notes_errors(notes, tag, baseline["tag_name"] if baseline else None,
                                                        prs, self.repo):
            # Missing or stale notes (legacy state, or a release scope that moved): regenerate in prepare; no tag is
            # pushed. The approval is bound to this tag and SHA and stays valid.
            self.notice(f"release-notes:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} has no meaningful release notes for the "
                        f"current release scope; regenerating them before any tag", warning=False,
                        period=7 * 24 * 3600)
            # Not reset_coordinator: the approval is bound to this tag and SHA and stays valid; prepare regenerates notes.
            coord["phase"] = "prepare"
            self.save_release_state(state)
            return
        if not self.release_workflow_gate(viewer, sha):
            return
        controller_github.push_annotated_tag(self.repo, tag, sha, message=notes)
        self.drop_baseline_cache()
        coord["phase"] = "verify"
        self.save_release_state(state)

    def publish_rechecks_pass(self, state: dict, viewer: dict, baseline: dict | None, sha: str) -> bool:
        """Final gate before the irreversible push. Any failed check waits or moves back; never posts."""
        coord = state["coordinator"]
        tag = coord["tag"]
        if self.base_head() != sha:
            return False
        ci = self.main_ci_state_or_wait(sha)
        if ci != "passed":
            if ci == "pending":
                self.release_wait_on_ci()
            return False
        if baseline and not releases.compare_tag_to_sha(self.repo, baseline["tag_name"], sha, controller_github.gh_json):
            # The candidate must still be ahead of the baseline it was prepared against.
            self.reset_coordinator(coord, phase="prepare")
            self.save_release_state(state)
            return False
        qual = self.qualification_config() if coord["type"] == "FEATURE" else None
        if qual is not None:
            workflow, jobs = qual
            run_id, pending, errors = releases.qualification_run(self.repo, workflow, sha, jobs, controller_github.gh_json)
            if errors or run_id is None or pending:
                coord["phase"] = "qualify"
                self.save_release_state(state)
                return False
        if coord["type"] == "FEATURE":
            comments = controller_github.gh_api_pages(f"repos/{self.repo}/issues/{coord['number']}/comments?per_page=100")
            if not self.approval_granted(comments, coord.get("request"), tag, sha, viewer):
                coord["phase"] = "approval"
                self.save_release_state(state)
                return False
            return True
        # Technical types skip approval, so the push is the only moment their scope is checked again. The facts
        # are read WITHOUT any cache and the gate is re-run on them: a stale cached decision never ships a
        # feature as HOTFIX/MAINTENANCE. A failure is a wait, never a push; the coordinator goes back to prepare.
        facts = self.release_facts(baseline, controller_github.tag_target(self.repo, baseline["tag_name"]) if baseline else None, sha,
                                   fresh=True)
        error = "facts unavailable" if facts is None else releases.gate_decision(coord["type"], facts)
        if error is None and baseline:
            # Every commit between the baseline and the candidate must belong to a verified unreleased Renovate PR.
            # This catches direct commits and feature PRs the search index has not shown yet.
            error, unattributed = self.technical_commit_attribution(baseline, sha)
            if unattributed:
                # A definitive unattributed commit is stored for this (baseline, candidate): the next decision is made
                # with `unattributed_commits: true`, so the AI can choose FEATURE. An unreadable answer is not stored.
                # The SHAs are kept so a later main move re-checks them (refusal_survives_move). Over the limit,
                # none are kept, and the refusal does not survive a move.
                kept = unattributed if len(unattributed) <= ATTRIBUTION_REFUSAL_SHA_LIMIT else []
                coord["attribution_refused"] = {"baseline": baseline["tag_name"], "candidate": sha, "unattributed": kept}
        if error:
            self.notice("release-publish-gate",
                        f"{coord['type']} release refused at publish for {sha[:12]}: {error}; no tag is pushed",
                        warning=False, period=7 * 24 * 3600)
            self.reset_coordinator(coord, phase="prepare")
            self.save_release_state(state)
            return False
        return True

    def main_ci_state_or_wait(self, sha: str) -> str:
        """Main CI for the candidate. Pending or failed is a wait, never a publish."""
        ci = controller_github.main_ci_state(self.repo, sha, self.required_workflow)
        if ci != "passed":
            self.notice("release-publish-ci", f"{self.required_workflow} on candidate {sha[:12]} is {ci}; publish waits", warning=False)
        return ci

    def release_verify(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Confirm the pushed tag and published release, then finish the coordinator and reset state."""
        coord = state["coordinator"]
        tag, sha = coord["tag"], coord["candidate"]
        if controller_github.tag_target(self.repo, tag) != sha:
            raise controller_base.ControllerError(f"tag {tag} does not point at {sha}; inspect manually")
        published = controller_github.published_release(self.repo, tag)
        if published is None:
            if self.release_workflow_failed_for_tag(state, viewer, tag, sha, main):
                return
            # The GitHub release may be created by the native workflow; wait for it, never create one here.
            self.notice("release-verify", f"tag {tag} pushed; waiting for the published release", warning=False)
            self.release_wait_on_ci()
            return
        # `{tag}` lets one configuration name per-version assets (for example the archive).
        expected = {a.replace("{tag}", tag) for a in self.release_cfg.get("required_assets", [])}
        found = {a.get("name") for a in (published.get("assets") or [])}
        if not expected.issubset(found):
            self.notice(f"release-assets:{tag}", f"waiting for required release assets {sorted(expected - found)}",
                        warning=False)
            self.release_wait_on_ci()
            return
        notes_ok = self.verify_published_notes(state, tag, published)
        if notes_ok is not True:
            return
        number = int(coord["number"])
        # Completion is persisted only after both the closed-as-completed Issue and its terminal Project status are
        # confirmed. A crash or failure before that leaves the state in verify, and the next pass repeats both steps.
        # Persistent until resolved: a daily warning, not an hourly one, while the coordinator stays in verify.
        if not self.close_coordinator_completed(number):
            self.notice(f"release-finalize:{number}", f"tag {tag} published; coordinator #{number} is not confirmed "
                        "closed as completed; retrying", period=86400)
            return
        if not self.mark_coordinator_done(number):
            self.notice(f"release-finalize:{number}", f"tag {tag} published; coordinator #{number} is not confirmed "
                        "Done on the Project board; retrying", period=86400)
            return
        # Finishing is allowed only from verify (controller.db rule): record the phase before the finish.
        if coord.get("phase") != "verify":
            coord["phase"] = "verify"
            self.save_release_state(state)
        self.save_release_state({"decision": None})
        self.drop_baseline_cache()
        self.notice("release-published", f"published {tag} at {sha[:12]}", warning=False)

    def release_workflow_failed_for_tag(self, state: dict, viewer: dict, tag: str, sha: str, main: str) -> bool:
        """True when the native release workflow confirmed a failure for the pushed tag (issue #193).

        Unreadable or pending CI is not a failure: it returns False and verify keeps waiting. A confirmed failure
        admits one repair Issue. The coordinator leaves verify only when main has moved AND that repair's Project item
        is terminal (settled, as `open_work` reads it). Until then it stays in verify, so unrelated main movement
        cannot drop verification. A later successful run of the same tag is then verified by `published_release`
        before this check runs. The tag stays the failed tag: release_prepare recovers the next free patch from it.
        Returns True when the pass is finished, so the caller must not wait again.
        """
        wf = str(self.release_cfg.get("workflow", "release.yml"))
        run_id, errors = releases.release_workflow_failure(self.repo, wf, tag, sha, controller_github.gh_json)
        if errors:
            self.notice("release-verify-read", "release workflow run state unreadable; verify waits: " + "; ".join(errors),
                        warning=False)
            return False
        if run_id is None:
            return False
        repair = self.ensure_repair_issue(viewer, sha, run_id, wf, tag=tag)
        settled = repair["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES
        if main == sha or not settled:
            self.notice(f"release-verify-failed:{tag}", f"release workflow failed for {tag} (run {run_id}); "
                        "waiting for the repair Issue to be merged and settled", period=86400)
            return True
        coord = state["coordinator"]
        self.reset_coordinator(coord, phase="prepare", candidate=main)
        coord["version_scope"] = []
        self.save_release_state(state)
        self.notice(f"release-verify-failed:{tag}", f"release workflow failed for {tag} (run {run_id}); "
                    "release resumes from prepare with the next free patch tag", period=86400)
        return True

    def close_coordinator_completed(self, number: int) -> bool:
        """Close the coordinator as completed unless it already is; True when GitHub reports it so.

        Only a closed Issue whose state_reason is `completed` is left alone, so a finished coordinator is never reopened
        or rewritten. The PATCH response is the Issue as GitHub stored it, so it is the confirmation.
        """
        def completed(issue: dict) -> bool:
            return str(issue.get("state") or "").lower() == "closed" and issue.get("state_reason") == "completed"
        issue = controller_github.gh_json("api", f"repos/{self.repo}/issues/{number}")
        if issue.get("pull_request"):
            raise controller_base.ControllerError(f"{self.repo}#{number} is a PR, not Issue")
        if completed(issue):
            return True
        issue = controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.repo}/issues/{number}",
                        "-f", "state=closed", "-f", "state_reason=completed")
        return completed(issue)

    def mark_coordinator_done(self, number: int) -> bool:
        """Set the coordinator's Project item to Done and re-read it; True only when the board shows a done status."""
        item = self.admit_coordinator_item(number)
        if item["status"].lower() in controller_github.DONE_PROJECT_STATUSES:
            return True
        self.project.set_status(item, "Done")
        confirmed = self.project_item(number)
        return confirmed is not None and confirmed["status"].lower() in controller_github.DONE_PROJECT_STATUSES

    def verify_published_notes(self, state: dict, tag: str, published: dict) -> bool | None:
        """True when the published body is complete; None when verify must wait.

        Expected PR numbers come from the persisted controller notes. Legacy (not meaningful) notes fail closed.
        A body with no meaningful content (empty or placeholder) is repaired once by PATCHing the release body with
        the notes. A meaningful body is never overwritten: it must reference every expected PR, otherwise verify waits.
        The PATCH is idempotent, so `notes_reconciled` is recorded only after it succeeds: a failed PATCH is retried.
        """
        coord = state["coordinator"]
        body = published.get("body") or ""
        body_ok = bool(releases.notes_content(body))
        expected = releases.pr_references(coord.get("notes"))
        if not releases.notes_content(coord.get("notes")):
            # Legacy notes cannot say what to repair. A meaningful body is accepted; otherwise wait for an owner.
            if body_ok:
                self.notice(f"release-notes-legacy:{tag}", f"tag {tag}: persisted notes are not meaningful, but the "
                            "published body is; completing with the published body", warning=False, period=86400)
                return True
            self.notice(f"release-notes-legacy:{tag}", f"tag {tag}: persisted notes and the published body are not "
                        "meaningful; waiting for manual inspection", warning=True, period=86400)
            return None
        missing = expected - releases.body_references_prs(body, expected) if body_ok else expected
        if body_ok and not missing:
            return True
        release_id = published.get("id")
        if not isinstance(release_id, int) or isinstance(release_id, bool) or coord.get("notes_reconciled") == tag:
            # One repair per tag, recorded only after it lands. A body that is still incomplete waits, never loops.
            self.notice(f"release-notes-mismatch:{tag}", f"published body of {tag} is still incomplete after the repair "
                        "(missing PRs or placeholder); waiting", warning=True, period=86400)
            return None
        if body_ok:
            # Append-once: the existing text is kept byte-for-byte as the prefix; only the missing note lines follow.
            new_body = body.rstrip() + "\n\n" + "\n".join(releases.missing_note_lines(coord["notes"], missing)) + "\n"
        else:
            new_body = coord["notes"]
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.repo}/releases/{release_id}", "-f", f"body={new_body}")
        self.drop_baseline_cache()
        coord["notes_reconciled"] = tag
        self.save_release_state(state)
        self.notice(f"release-notes-repair:{tag}", f"published body of {tag} was "
                    f"{'incomplete (appended the missing notes)' if body_ok else 'empty or a placeholder (replaced with the notes)'}"
                    "; repaired once", warning=False, period=86400)
        return None

    QUALIFICATION_MARKER = "<!-- autocontroller-release-qualification sha="
    RELEASE_RUN_MARKER = "<!-- autocontroller-release-run"

    def ensure_repair_issue(self, viewer: dict, sha: str, run_id: int, workflow: str, tag: str | None = None) -> dict:
        """Exactly one admitted repair Issue per failed run: product qualification, or the native release workflow for `tag`.

        Intent (marker) is persisted before POST; discovery is by marker plus the viewer's numeric id,
        so a crash between POST and persistence cannot create a duplicate.
        """
        run_url = f"https://github.com/{self.repo}/actions/runs/{run_id}"
        if tag is None:
            marker = f"{self.QUALIFICATION_MARKER}{sha} run={run_id} -->"
            title = "Release qualification failed"
            body = (f"{marker}\nThe required product qualification ({workflow}) failed for candidate "
                    f"`{sha}` (run {run_id}, {run_url}). Release is paused until main changes and the candidate is requalified.")
        else:
            marker = f"{self.RELEASE_RUN_MARKER} tag={tag} sha={sha} run={run_id} -->"
            title = f"Release workflow failed for {tag}"
            body = (f"{marker}\nThe native release workflow ({workflow}) failed for tag `{tag}` at `{sha}` "
                    f"(run {run_id}, {run_url}). The failed tag stays unchanged. Release resumes with the next free "
                    f"patch version once this repair is merged and main moves.")
        rows = controller_github.gh_api_pages(f"repos/{self.repo}/issues?state=all&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        matches = [r for r in rows if isinstance(r, dict) and not r.get("pull_request")
                   and isinstance(r.get("user"), dict) and r["user"].get("id") == viewer["id"]
                   and marker in str(r.get("body") or "")]
        if len(matches) > 1:
            raise controller_base.ControllerError(f"{len(matches)} repair Issues for {sha[:12]} run {run_id}; refusing to choose")
        if matches:
            number = int(matches[0]["number"])
        else:
            self.ensure_repair_label()
            created = controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues",
                              "-f", f"title={title}", "-f", f"body={body}",
                              "-f", f"labels[]={self.blocker_label()}")
            number = created.get("number") if isinstance(created, dict) else None
            if not isinstance(number, int) or isinstance(number, bool):
                raise controller_base.ControllerError("GitHub did not return the repair Issue number")
        return self.admit_repair_issue(number)

    def admit_repair_issue(self, number: int) -> dict:
        """Repair Issues are normal engineering work: admit to the Project as Backlog if not present.

        Returns the item, re-read after an add, and fails closed if it is still not visible.
        """
        url = f"https://github.com/{self.repo}/issues/{number}"
        item = self.project.item(number)
        if item is None:
            controller_github.gh_json("project", "item-add", str(self.project.number), "--owner", self.project.owner,
                    "--url", url, "--format", "json")
            item = self.project.item(number)
        if item is None:
            raise controller_base.ControllerError(f"repair Issue #{number} is not visible in the Project after admission")
        return item

    def release_prs_for_notes(self, baseline: dict | None) -> list[dict]:
        """Unreleased merged PRs for the notes and the release scope (every type).
        Same slim, fork-tolerant read as the facts: a merged fork PR is a non-Renovate row, never an exception
        (the strict reader raised here, a crash loop)."""
        published = baseline.get("published_at") if baseline else None
        _, numbers = releases.merged_pr_numbers(self.repo, self.base_branch, published, controller_github.gh_json)
        return self.fetch_unreleased_prs(published, numbers)

    def choose_tag(self, state: dict, baseline: dict | None, ai_allowed: bool, prs: list[dict] | None = None) -> str | None:
        """Technical: next patch. FEATURE: config target, the persisted tag while its non-Renovate scope is unchanged
        (`version_reusable`), or one AI proposal. A late Renovate PR does not change the version.

        `prs` is the caller's unreleased PR scope; it is read here only when the caller did not pass one.
        """
        coord = state["coordinator"]
        base_tag = baseline["tag_name"] if baseline else None
        if coord["type"] != "FEATURE":
            return releases.next_patch_tag(base_tag)
        target = self.release_cfg.get("target_version")
        if target and releases.next_feature_tag_valid(str(target), base_tag):
            return str(target)
        if prs is None:
            prs = self.release_prs_for_notes(baseline)
        if coord.get("tag") and self.version_reusable(coord, prs):
            return coord["tag"]
        if not ai_allowed or self.quota_blocked() \
           or float(self.retry_map().get("release:0", {}).get("until", 0)) > time.time() \
           or self.release_ai_pause():
            return None
        titles = [str(p.get("title") or "") for p in prs]
        try:
            reply = self.ai_text(releases.version_prompt(base_tag, titles), "version proposal")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.retry("release:0", f"version proposal call failed: {exc}")
            return None
        tag = releases.parse_version_reply(reply)
        if tag is None or not releases.next_feature_tag_valid(tag, base_tag):
            self.retry("release:0", "version proposal was malformed or invalid")
            return None
        return tag

    def release_latest(self) -> dict | None:
        return releases.latest_release(self.repo,controller_github.gh_api_pages)

    def decision_model_ref(self) -> str | None:
        """The provider/model every release AI call runs on, or None when no usable model exists.

        release_decision_model when the operator set it; otherwise the orchestrator role's model in controller.db;
        otherwise the managed config's default model. The call never falls back to OpenCode's own default, which
        the operator did not choose.
        """
        return controller_quota.release_decision_ref(self.state_home,self.global_cfg)

    def release_ai_pause(self) -> bool:
        """#127: release AI calls (decision, version, notes) wait while no paid run may start.

        An unassigned native role pauses them through roles_unassigned_reason (one notice per hour). So does a release
        model that is not usable. No call is made and no retry or failure is recorded. Deterministic release work
        (verify) is not affected, because the callers only ask this when AI is allowed.
        """
        if self.roles_unassigned_reason() is not None:
            return True
        if self.decision_model_ref() is None:
            self.notice("release-ai-model","release AI calls paused: no usable model (set release_decision_model, "
                        "assign the orchestrator role, or set a default model in the managed config); "
                        "work resumes on the next cycle.")
            return True
        return False

    def ai_text(self, prompt: str, title: str) -> str:
        """Run the tool-less release decision call and consume OpenCode's structured JSONL output.

        New paid calls take the same cross-process admission lock as coordinator writes, through Popen only.
        Quota classification requires a typed CLI error and current-session native evidence; prose and stderr
        are never interpreted as failures. Callers check release_ai_pause first, so a missing model here is a
        refusal (a failure counted by the caller), never a call without --model.
        """
        timeout=int(self.global_cfg.get("release_decision_timeout_seconds",300))
        argv=[self.openc,"run","--standalone","--archived","--format","json",
              "--agent",releases.DECISION_AGENT]
        configured_model=self.decision_model_ref()
        if configured_model is None:
            raise controller_base.ControllerError("release AI model is not usable")
        argv+=["--model",configured_model]
        argv+=["--title",f"{self.name} {title}",prompt]
        with self.decision_scratch() as scratch:
            gh_config=scratch/"gh-config"
            gh_config.mkdir()
            env=releases.decision_environment(dict(os.environ),str(gh_config))
            self.ensure_decision_agent_preflight(scratch)
            # Hold the shared lock only across admission and process creation. Never wait for the CLI under it.
            with ai_quota.paid_admission(self.state_home/storage.DB_NAME) as admitted:
                if not admitted or self.stop.is_set() or controller_activation.drain_requested(self.state_home,self.lock_path):
                    raise controller_base.ControllerError("release decision call refused by shared quota or shutdown drain")
                try:
                    proc=subprocess.Popen(argv,cwd=str(scratch),env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                          text=True,start_new_session=True)
                except OSError as exc:
                    raise controller_base.ControllerError(f"release decision call could not start: {exc}") from exc
            try:
                out,err=proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                self._kill_decision_group(proc)
                raise controller_base.ControllerError(f"release decision call timed out after {timeout}s") from None
            records=self._decision_jsonl(out or "")
            if proc.returncode!=0:
                quota_error=self._decision_quota_error(records)
                if quota_error:
                    session_id=quota_error["session_id"]
                    evidence=self._decision_native_quota(scratch,session_id,quota_error["error_type"],configured_model)
                    # configured_model is the effective pin (release_decision_model, else the orchestrator or managed model).
                    source_id=f"release-decision:{self.name}"
                    if evidence is _MALFORMED_RELEASE_VARIANT:
                        # A present but malformed native variant is never attributable: fail closed under
                        # the sticky marker so no release or paid resolver can clear it.
                        self.quota.report_project_observation(source_id,session_id,[],[],malformed=[session_id])
                    elif evidence is None:
                        # The CLI supplied typed quota evidence and a unique current session, but model
                        # attribution could not be verified. Preserve the gate rather than downgrade it.
                        self.quota.report_unresolved(source_id,session_id,[session_id])
                    else:
                        provider_id,model_id,variant,terminal_id=evidence
                        self.quota.report_failures(source_id,[{"model":(provider_id,model_id,variant),
                                                               "terminal_id":terminal_id}],
                                                   resolves_legacy=True)
                    raise controller_base.ControllerError("release decision call hit structured AI execution error "
                                          f"{controller_quota._sanitized_error_type(quota_error['error_type'])}")
                raise controller_base.ControllerError(f"release decision call failed rc={proc.returncode}")
            # stdout is JSONL; reconstruct only native text parts, preserving their exact text.
            text=self._decision_text(records)
            if text is None:
                raise controller_base.ControllerError("release decision call returned malformed structured output")
            return text

    @staticmethod
    def _decision_jsonl(output: str) -> list[dict]:
        """Parse complete OpenCode JSONL records; ignore blank lines, fail closed on malformed records."""
        records=[]
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                row=json.loads(line)
            except (TypeError,ValueError):
                return []
            if not isinstance(row,dict):
                return []
            records.append(row)
        return records

    @staticmethod
    def _decision_text(records: list[dict]) -> str | None:
        parts=[]
        for row in records:
            part=row.get("part")
            if row.get("type")=="text" and isinstance(part,dict) and part.get("type")=="text":
                text=part.get("text")
                if not isinstance(text,str):
                    return None
                parts.append(text)
        return "".join(parts) if parts else None

    @staticmethod
    def _decision_quota_error(records: list[dict]) -> dict | None:
        """Return the last typed AI execution error of a single native CLI session, never text/stderr matches.

        Any non-empty native error type counts. Mixed types inside one session are allowed; errors split across
        sessions are not attributable and return None.
        """
        errors=[]
        for row in records:
            error=row.get("error")
            session_id=row.get("sessionID")
            error_type=error.get("type") if isinstance(error,dict) else None
            if (row.get("type")=="error" and isinstance(session_id,str) and session_id
                    and isinstance(error_type,str) and error_type):
                errors.append({"session_id":session_id,"error_type":error_type})
        sessions={row["session_id"] for row in errors}
        return errors[-1] if len(sessions)==1 else None

    def _decision_native_quota(self, scratch: Path, session_id: str, error_type: str,
                               pinned_model: str | None) -> tuple[str,str,str] | None:
        """Verify exact standalone scratch/session and retrieve the failed turn's native model evidence.

        `pinned_model` is the provider/model ai_text passed with --model for this call (decision_model_ref).
        """
        try:
            quoted=urllib.parse.quote(session_id,safe="")
            response=self._decision_api(scratch,f"/api/session/{quoted}")
            session=response.get("data") if isinstance(response,dict) else None
            if not isinstance(session,dict) or session.get("id")!=session_id:
                return None
            location=session.get("location")
            directory=location.get("directory") if isinstance(location,dict) else None
            if not isinstance(directory,str) or Path(directory).resolve()!=scratch.resolve():
                return None
            page=self._decision_api(scratch,f"/api/session/{quoted}/message")
            messages=page.get("data") if isinstance(page,dict) else page
            if not isinstance(messages,list) or any(not isinstance(row,dict) for row in messages):
                return None
            # Messages are newest-first. The archived terminal idle record must itself carry this exact
            # CLI failure type, and its immediately preceding turn segment supplies the assistant identity.
            idle_index=next((i for i,row in enumerate(messages) if row.get("type")=="idle"),None)
            if idle_index is None:
                return None
            idle=messages[idle_index]
            native_error=idle.get("error")
            if not isinstance(native_error,dict) or native_error.get("type")!=error_type:
                return None
            older_idle=next((i for i in range(idle_index+1,len(messages))
                             if messages[i].get("type")=="idle"),len(messages))
            assistant=next((row for row in messages[idle_index+1:older_idle]
                            if row.get("type")=="assistant" and isinstance(row.get("model"),dict)),None)
            assistant_model=assistant.get("model") if assistant else None
            if isinstance(assistant_model,dict) and ai_quota.variant_of(assistant_model) is None:
                return _MALFORMED_RELEASE_VARIANT
            identity=ai_quota.ref_identity(assistant_model)
            if identity is None:
                # A non-default variant on the assistant ref is ambiguous; it is never resolved
                # from the configured model. Only a clean, variant-less ref may fall back to the session.
                session_model=session.get("model")
                if isinstance(session_model,dict) and ai_quota.variant_of(session_model) is None:
                    return _MALFORMED_RELEASE_VARIANT
                if ai_quota.ref_identity(session_model) is None:
                    return None
                if ai_quota.variant_of(session_model) != ai_quota.DEFAULT_VARIANT:
                    # A valid non-default session variant is never attributed to the configured default model.
                    return _MALFORMED_RELEASE_VARIANT
                # Explicit --model pins this run, but only accept it after native session ownership is proven.
                pinned=controller_quota._split_model_ref(pinned_model)
                if pinned is None:
                    return None
                provider_id,model_id=pinned
                if (session_model.get("providerID"),session_model.get("id")) != (provider_id,model_id):
                    return None
                identity=(provider_id,model_id,ai_quota.DEFAULT_VARIANT)
            provider_id,model_id,variant=identity
            turn_id=idle.get("id")
            if not isinstance(turn_id,str) or not turn_id:
                return None
            return provider_id,model_id,variant,f"{session_id}/{turn_id}/{error_type}"
        except (OSError,ValueError,TypeError,RuntimeError,subprocess.SubprocessError):
            return None

    def _decision_api(self, scratch: Path, path: str):
        """Read only the native archived session through OpenCode's CLI API, in its exact call cwd."""
        result=subprocess.run([self.openc,"api","GET",path],cwd=str(scratch),
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=30,check=False)
        if result.returncode:
            raise RuntimeError("OpenCode native session evidence unavailable")
        return json.loads(result.stdout)

    @contextlib.contextmanager
    def decision_scratch(self):
        """A private 0700 scratch directory under the controller's project state, removed after the call.

        Never a shared temporary directory: OpenCode reads project configuration from its working directory.
        """
        root=self.pdir/"decision-scratch"
        root.mkdir(parents=True,exist_ok=True)
        os.chmod(root,0o700)
        scratch=Path(tempfile.mkdtemp(prefix="autocontroller-ai-",dir=str(root)))
        os.chmod(scratch,0o700)
        try:
            yield scratch
        finally:
            shutil.rmtree(scratch,ignore_errors=True)

    def ensure_decision_agent_preflight(self, scratch: Path) -> None:
        """Before every decision call: the controller-owned agent must be present and deny-all (non-AI check).

        Not cached: the listing is cheap and the OpenCode install or config can change between calls.
        A refusal raises ControllerError, which backs off `release:0` like any other decision failure.
        """
        env=releases.decision_environment(dict(os.environ),str(scratch/"gh-config"))
        (scratch/"gh-config").mkdir(exist_ok=True)
        # Own process group, as for the decision call: a timeout kills the server child too, not only the leader.
        try:
            proc=subprocess.Popen([self.openc,"debug","agents","--standalone"],cwd=str(scratch),env=env,
                                  stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
        except OSError as exc:
            reason=f"agent listing failed: {exc}"
        else:
            try:
                out,_=proc.communicate(timeout=PREFLIGHT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                self._kill_decision_group(proc)
                reason=f"agent listing timed out after {PREFLIGHT_TIMEOUT_SECONDS}s"
            else:
                reason=None if proc.returncode==0 else f"agent listing rc={proc.returncode}"
                if reason is None:
                    reason=releases.decision_agent_preflight(out or "")
        if reason is not None:
            self.notice("release-decision-preflight",f"release decisions refused: {reason}")
            raise controller_base.ControllerError(f"release decision preflight refused: {reason}")

    @staticmethod
    def _kill_decision_group(proc: subprocess.Popen) -> None:
        """SIGKILL the decision call's process group, then reap the leader without blocking."""
        try:
            os.killpg(proc.pid,signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.communicate(timeout=10)
        except (subprocess.TimeoutExpired,OSError,ValueError):
            pass

    def release_decision(self, facts: dict) -> str | None:
        """Classify with one tiny call; malformed or failed replies return None (fail closed)."""
        days=int(self.release_cfg.get("maintenance_days",14))
        minimum=int(self.release_cfg.get("maintenance_min_renovate_prs",3))
        text=self.ai_text(releases.decision_prompt(facts,days,minimum),"release decision")
        return releases.parse_decision(text)

    RELEASE_WORKFLOW_MARKER = "<!-- autocontroller-release-workflow workflow={wf} -->"

    def release_workflow_state(self, main: str) -> tuple[str, str]:
        """Native release workflow readiness: ("ready"|"broken"|"disabled"|"unknown", reason).

        "broken" is definitive and PR-fixable (missing, deleted or not tag-triggered). "disabled" is an owner setting:
        the caller waits without a repair Issue. "unknown" is any transient or malformed read: the caller waits and
        never creates a repair Issue from it.
        """
        wf=str(self.release_cfg.get("workflow","release.yml"))
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",wf):
            # Config error, caught by validate_config too: never a repository problem, so no repair Issue.
            raise controller_base.ControllerError("Invalid release.workflow filename")
        try:
            data=controller_github.gh_json("api",f"repos/{self.repo}/actions/workflows/{wf}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            if controller_github._is_gone(exc) and self.repo_readable():
                return "broken", f"workflow {wf} is missing on the default branch"
            return "unknown", f"workflow {wf} unreadable"
        if not isinstance(data,dict):
            return "unknown", f"workflow {wf} answer malformed"
        state=data.get("state")
        if not isinstance(state,str):
            return "unknown", f"workflow {wf} answer malformed"
        if state=="active":
            pass
        elif state.startswith("disabled"):
            # disabled_manually / disabled_inactivity / disabled_fork: no PR fixes this. The gate waits and is
            # re-evaluated on every pass, so release proceeds once the workflow is active again.
            return "disabled", "disabled"
        else:
            # `deleted`: the record remains but the file is gone from the default branch, so a PR restores it.
            return "broken", f"workflow {wf} is missing on the default branch"
        try:
            content=controller_github.gh_json("api",f"repos/{self.repo}/contents/.github/workflows/{wf}?ref={main}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            if controller_github._is_gone(exc) and self.repo_readable():
                return "broken", f"workflow file {wf} is missing at {main[:12]}"
            return "unknown", f"workflow {wf} unreadable"
        text=None
        if isinstance(content,dict) and content.get("encoding")=="base64" and isinstance(content.get("content"),str):
            try:
                text=base64.b64decode(content["content"]).decode("utf-8")
            except (ValueError,UnicodeDecodeError):
                text=None
        if text is None:
            return "unknown", f"workflow {wf} answer malformed"
        if not re.search(r"\bpush\b",text):
            return "broken", f"workflow {wf} is incompatible: not triggered by tag push"
        return "ready", ""

    def ensure_workflow_repair_issue(self, viewer: dict, reason: str):
        """Exactly one admitted `release-blocker` repair Issue per release workflow file.

        Same discipline as `ensure_repair_issue`: the marker is keyed by the workflow file, discovery is by
        marker plus the viewer's numeric id, and a lost POST reply is adopted, not duplicated.
        """
        wf=str(self.release_cfg.get("workflow","release.yml"))
        marker=self.RELEASE_WORKFLOW_MARKER.format(wf=wf)
        rows=controller_github.gh_api_pages(f"repos/{self.repo}/issues?state=open&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        matches=[r for r in rows if isinstance(r,dict) and not r.get("pull_request")
                 and isinstance(r.get("user"),dict) and r["user"].get("id")==viewer["id"]
                 and marker in str(r.get("body") or "")]
        if len(matches)>1:
            raise controller_base.ControllerError(f"{len(matches)} release workflow repair Issues for {wf}; refusing to choose")
        if matches:
            number=int(matches[0]["number"])
        else:
            detail=(f"The configured native release workflow `.github/workflows/{wf}` is not ready ({reason}).\n\n"
                    f"Required: create or reconcile a native stable SemVer tag-triggered release workflow per the "
                    f"Golden Standard. Preserve every existing release contract.")
            body=f"{marker}\nRelease is paused. {detail}\n\nThis Issue does not authorise publication or tags."
            self.ensure_repair_label()
            created=controller_github.gh_json("api","--method","POST",f"repos/{self.repo}/issues",
                            "-f","title=Release workflow needs repair",
                            "-f",f"body={body}",
                            "-f",f"labels[]={self.blocker_label()}")
            number=created.get("number") if isinstance(created,dict) else None
            if not isinstance(number,int) or isinstance(number,bool):
                raise controller_base.ControllerError("GitHub did not return the repair Issue number")
        self.admit_repair_issue(number)
        self.notice(f"release-workflow-repair:{wf}",
                    f"release workflow {wf} is not ready ({reason}); repair Issue #{number} admitted",
                    period=86400)

    LEGACY_DISABLED_LINE = "AUTOCONTROLLER_BLOCKED: release workflow disabled in repository settings"

    def reconcile_legacy_workflow_issues(self):
        """One-time migration: close pre-#92 "release workflow disabled" repair Issues, before any task runs.

        Runs from one_iteration, not from the release gate: open work never reaches the gate, and a Backlog Issue
        held the release open forever. The legacy disabled-reason Issue is obsolete in every workflow state (disabled
        needs no Issue; a broken workflow gets a fresh repair Issue from the gate), so the step does not depend on it.

        Matches only open, non-PR `release-blocker` Issues with the exact marker for the configured workflow, the
        controller viewer's numeric id, and the exact legacy disabled line. Per Issue: set the Project item to Done,
        then close with reason completed, then post one fixed comment. Done goes first because a Backlog item holds
        release until it is terminal, and an Issue that is already closed is no longer listed, so a failed Done
        after a close would never be retried. A failed close leaves the Issue listed and Done already set, so the
        next pass closes it. A failed comment raises once, like a failed close: the Issue is already closed, so the
        next pass does not list it and writes the flag. A read, close or comment failure raises before any selection
        or agent run; the flag is written only after a complete pass, so later passes skip the step.

        Runs whether or not release is enabled: the Issue is a selectable Backlog item in either case.
        """
        if self.db.load_runtime(self.name).get("legacy_workflow_reconciled"):
            return
        viewer = self.viewer()
        wf = str(self.release_cfg.get("workflow", "release.yml"))
        marker = self.RELEASE_WORKFLOW_MARKER.format(wf=wf)
        rows = controller_github.gh_api_pages(f"repos/{self.repo}/issues?state=open&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        for row in rows:
            if not (isinstance(row, dict) and not row.get("pull_request")
                    and isinstance(row.get("user"), dict) and row["user"].get("id") == viewer["id"]):
                continue
            lines = str(row.get("body") or "").splitlines()
            if not lines or lines[0].strip() != marker or self.LEGACY_DISABLED_LINE not in lines:
                continue
            number = int(row["number"])
            item = self.project.item(number)
            if item is not None and item["status"].lower() != "done":
                self.project.set_status(item, "Done")
            controller_github.command(["gh", "issue", "close", str(number), "--repo", self.repo, "--reason", "completed"], timeout=90)
            controller_github.gh_json("api", "--method", "POST", f"repos/{self.repo}/issues/{number}/comments",
                    "-f", "body=This legacy hold is no longer used: a disabled release workflow now pauses releases "
                           "without an Issue, and release resumes automatically once the workflow is active. "
                           "No action is needed.")
            self.notice(f"legacy-workflow-issue-closed:{number}",
                        f"legacy release workflow hold #{number} closed; release no longer needs it", warning=False)
        with self.db.write() as tx:
            tx.set_runtime(self.name, {"legacy_workflow_reconciled": 1})

    def release_workflow_gate(self, viewer: dict, main: str) -> bool:
        """True only when the native release workflow is ready. Definitive breakage admits one repair Issue."""
        state,reason=self.release_workflow_state(main)
        if state=="ready":
            return True
        if state=="broken":
            self.ensure_workflow_repair_issue(viewer,reason)
            return False
        if state=="disabled":
            # Owner setting, not a repository defect: no Issue is needed. Re-evaluated on every pass.
            self.notice("release-workflow-disabled","release workflow is disabled in repository settings; release waits until it is active again",period=86400)
            return False
        # Stable message (dedupe works): the reason is a fixed class, never raw GitHub error text.
        self.notice("release-workflow-read",f"release workflow readiness unknown ({reason}); release waits")
        return False

    def related_pr(self, kind: str, number: int, checkpoint: dict) -> dict | None:
        # After discovery, lock the quality gate to the exact PR (including
        # additional post-merge repair PRs), not whichever PR appears newest.
        # "repair" pins the already-merged failing PR (pr_number) so a reopened
        # Issue's historical merge is not mistaken for a missing linkage.
        if checkpoint.get("phase") in ("repair", "ci", "merge", "postmerge") and checkpoint.get("pr_number"):
            return controller_github.pr_data(self.repo, int(checkpoint["pr_number"]))
        # A red-main repair must stay on its repair PR in every phase; the
        # original Issue linkage points at the already-merged, failing PR.
        if checkpoint.get("repairing") and checkpoint.get("pr_number"):
            return controller_github.pr_data(self.repo, int(checkpoint["pr_number"]))
        if kind == "renovate":
            return controller_github.pr_data(self.repo, number)
        # A repair PR may supersede an earlier one; always use live linkage.
        linked = controller_github.linked_issue_pr(self.repo, number)
        return controller_github.pr_data(self.repo, int(linked["number"])) if linked else None

    def verified_repair_pr(self, number: int, checkpoint: dict, pr: dict | None) -> bool:
        """Identity of a repairing Renovate checkpoint: `pr` is the agent-authored repair PR, not the bot PR.

        The original Renovate PR must be a verified bot PR that is merged; the pinned repair PR must be a
        distinct, same-repository PR with the checkpoint's number.
        """
        if not pr or not checkpoint.get("pr_number"):
            return False
        original = controller_github.pr_data(self.repo, number)
        if not (controller_github.is_renovate(original, self.repo) and original.get("merged_at")):
            return False
        return (int(pr.get("number") or 0) == int(checkpoint["pr_number"]) and int(checkpoint["pr_number"]) != number
                and releases.same_repository_pr(pr, self.repo))

    def cleanup_checkout(self):
        branch, dirty = self.checkout_state()
        if dirty or not branch:
            raise controller_base.ControllerError(f"{self.name}: checkout needs cleanup (dirty or detached); preserving task")
        if branch != self.base_branch:
            controller_github.command(["git", "-C", str(self.directory), "switch", self.base_branch], timeout=60)
        controller_github.command(["git", "-C", str(self.directory), "pull", "--ff-only", "origin", self.base_branch], timeout=180)
        if not self.checkout_neutral():
            raise controller_base.ControllerError(f"{self.name}: checkout not neutral after merge; preserving task")

    def is_bootstrap(self, kind, number):
        return bool(self.bootstrap_issue and kind == "issue" and number == self.bootstrap_issue
                    and not self.bootstrap_is_complete())

    def bootstrap_is_complete(self):
        if not self.bootstrap_issue: return True
        runtime=self.db.load_runtime(self.name)
        proof={"issue":runtime.get("bootstrap_issue"),"version":runtime.get("bootstrap_version"),
               "commit":runtime.get("bootstrap_commit")}
        return (proof["issue"] == self.bootstrap_issue and
                proof["version"] == self.standard_version and
                bool(re.fullmatch(r"[a-fA-F0-9]{40}",str(proof["commit"] or ""))))

    def bootstrap_gate(self):
        """A dedicated first task, not a model-selected issue. No bypass on failure."""
        if self.bootstrap_is_complete(): return False
        number=self.bootstrap_issue
        item=self.project.item(number)
        if not item or controller_github.issue_state(self.repo,number)!="open" or item["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES:
            self.notice("bootstrap-blocked",f"Bootstrap #{number} missing/closed without verified completion; normal work blocked")
            return True
        if float(self.retry_map().get(f"issue:{number}",{}).get("until",0))<=time.time():
            self._cycle("issue",number,item["url"],item)
        return True

    def complete_checkpoint(self, kind: str, number: int, item: dict | None):
        self.memory_gate()
        if self.is_bootstrap(kind,number):
            # This function is called only after green merged-base CI and checkout cleanup.
            checkpoint=self.load_checkpoint()
            sha=checkpoint.get("merge_commit")
            if not re.fullmatch(r"[a-fA-F0-9]{40}",str(sha or "")):
                raise controller_base.ControllerError("Bootstrap missing exact merged commit proof")
            errors=bootstrap.remote_errors(controller_github.gh_json,self.repo,sha,self.standard_version)
            if errors: raise controller_base.ControllerError("Merged bootstrap missing standards: "+", ".join(errors))
            with self.db.write() as tx:
                tx.set_runtime(self.name,{"bootstrap_issue":number,"bootstrap_version":self.standard_version,
                                          "bootstrap_commit":sha})
        if kind == "issue":
            if controller_github.issue_state(self.repo,number) != "closed":
                controller_github.command(["gh", "issue", "close", str(number), "--repo", self.repo,
                         "--reason", "completed"], timeout=90)
            if item is None:
                item = self.project.item(number)
            if item is not None and item["status"].lower() != "done":
                self.project.set_status(item,"Done")
        # Retry clear, recovery reset and task finish commit together (Issue §3 task-finish transition).
        self.finish_checkpoint("completed",retry_key=f"{kind}:{number}")
        self.notice(f"delivered:{kind}:{number}",
                    f"{kind} #{number} delivered: PR merged with required CI green on resulting main",
                    warning=False)

    @staticmethod
    def prior_review_note(checkpoint: dict) -> str:
        """Reference to the stored approve (read before its evidence is popped) for incremental re-review."""
        ev = checkpoint.get("review_evidence") or {}
        if ev.get("outcome") == "approve" and re.fullmatch(r"[a-fA-F0-9]{40}", str(ev.get("sha") or "")):
            tree = str(ev.get("tree") or "")
            tree_note = f", tree {tree[:12]}" if tree else ""
            return (f"The previous independent oracle review approved reviewed head {ev['sha'][:12]} "
                    f"(session {ev.get('session')}{tree_note}). A NEW `oracle` review may be "
                    f"incremental over `git diff {ev['sha'][:12]}..HEAD` only where that review was complete and relevant; "
                    "otherwise review the full PR diff.")
        return ("The controller holds no stored approve for this PR. Determine any prior oracle review of an earlier head "
                "from native session evidence and use it for an incremental re-review only if it was complete and relevant; "
                "otherwise review the full PR diff.")

    def route_new_head(self, checkpoint: dict):
        # A new commit invalidates the orchestrator-led review and old CI
        # verification; ask the orchestrator to review it again.
        note = self.prior_review_note(checkpoint)
        checkpoint.update(phase="code",review_feedback=(
            "PR head changed after the last agent-led review and CI. "
            f"{note} Reconcile the new diff, obtain a NEW independent `oracle` "
            "review of the new tree and return only after fixing blockers."))
        checkpoint.pop("ready_sha",None)
        checkpoint.pop("review_evidence",None)
        self.save_checkpoint(checkpoint)

    def route_divergence(self, checkpoint: dict, pr: dict, key: str) -> bool:
        """Return an outdated or conflicting PR to the agent to reconcile.

        GitHub refuses the merge of a branch that is behind a strict base or
        conflicts with it, and that refusal persists until the branch changes.
        Re-running the same merge, or waiting on CI that never starts, cannot
        succeed, so the existing PR branch must be reconciled by the agent.
        """
        state=controller_github.branch_divergence(pr)
        if not state:
            return False
        number=pr["number"]
        head=str((pr.get("head") or {}).get("sha") or "")
        base=self.base_branch
        reason=("behind the base branch (strict branch protection)" if state=="behind"
                else "in a merge conflict with the base branch")
        note=self.prior_review_note(checkpoint)
        checkpoint.update(phase="code",review_feedback=(
            f"PR #{number} is {reason}; GitHub refuses to merge head {head[:12]} "
            f"into {base}. Reconcile the EXISTING PR branch with current origin/{base} "
            f"using ordinary Git and GitHub CLI: `git fetch origin`, then merge "
            f"origin/{base} into the PR branch locally, resolve conflicts preserving legitimate work, run the tests "
            "and push normally. Never force-push, admin-merge, disable protection or create a "
            f"duplicate PR. {note} The new head needs a NEW independent `oracle` review. If a "
            "conflict cannot be resolved safely, keep or mark the PR draft and report the "
            "conflicting files as an explicit blocker."))
        checkpoint.pop("ready_sha",None)
        checkpoint.pop("review_evidence",None)
        repeated=bool(head) and checkpoint.get("diverged_head")==head
        checkpoint["diverged_head"]=head
        self.save_checkpoint(checkpoint)
        if repeated:
            self.notice(f"diverged-unresolved:{key}",
                        f"BLOCKER: PR #{number} is still {state} at {head[:12]} after an agent pass; "
                        f"divergence unresolved. Actionable: reconcile origin/{base} into the PR branch "
                        "without force-push or admin merge; retrying in one hour",warning=True)
            self.retry(key,f"PR #{number} still {state} at {head[:12]} after agent pass",min_seconds=3600)
        else:
            self.notice(f"diverged:{key}",
                        f"PR #{number} is {state} relative to {base}; returning to the agent to reconcile",
                        warning=True)
        return True

    def review_evidence(self, kind: str, number: int, head_sha: str) -> tuple[dict | None, str, dict | None]:
        """Return (evidence, reason, clarify). Evidence proves a completed native oracle reviewed the head TREE.

        `clarify` ({session, tree}) is set only for a format-only defect of the newest covering session (see
        format-only below). It is a routing hint for review_gate and is never evidence: evidence is None with it.

        A snapshot tree counts as the head tree when it equals it or the wrapper verified it `equivalent`
        (differs only by files the head tree's committed .gitignore files ignore). The newest oracle session covering the head tree decides,
        whatever its status (B3). It must be completed, idle, inactive, with a complete snapshot, and its
        single ORACLE_REVIEW_OUTCOME line (the last non-empty line, finish stop) must name the head tree. A
        newer candidate with an `unverifiable` snapshot tree blocks, since it may be a review of this head.
        `changes` returns negative evidence even from a continued session; `approve` is accepted only from a
        session whose snapshots all count as the head tree. Anything else returns None with a reason.
        Infrastructure failures raise (backoff, checkpoint kept); only absence or mismatch returns None.
        """
        if not re.fullmatch(r"[a-fA-F0-9]{40}", head_sha or ""):
            raise controller_base.ControllerError("Cannot verify review evidence for an invalid PR head SHA")
        commit = controller_github.gh_json("api", f"repos/{self.repo}/git/commits/{head_sha}")
        tree = str((commit.get("tree") or {}).get("sha") or "") if isinstance(commit, dict) else ""
        if not re.fullmatch(r"[a-fA-F0-9]{40}", tree):
            raise controller_base.ControllerError(f"Cannot read git tree of PR head {head_sha[:12]}")
        try:
            proc = subprocess.run([sys.executable, self.wrapper, "--oracle-reviews", kind, str(number), tree],
                                  cwd=self.directory, env=self.env(), capture_output=True, text=True,
                                  timeout=240, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise controller_base.ControllerError(f"OpenCode review listing failed: {exc}") from exc
        if proc.returncode:
            raise controller_base.ControllerError("OpenCode review listing unavailable: " + (proc.stderr or proc.stdout).strip()[:300])
        try:
            listing = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise controller_base.ControllerError("OpenCode review listing is not valid JSON") from exc
        candidates = listing.get("candidates") if isinstance(listing, dict) else None
        if not isinstance(candidates, list):
            raise controller_base.ControllerError("OpenCode review listing has no candidates list")

        def number_of(value) -> float:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

        # B3: the newest oracle session that covers the head tree decides, whatever its status. A newer session
        # that does not qualify (failed, still active, continued across trees) must not lose to an older approve.
        # Active or not-idle sessions rank as newest; otherwise order by idle, then created.
        def tree_check(c: dict, other) -> tuple[str, str]:
            """(result, reason) the wrapper gave a non-head snapshot tree. Missing or malformed is 'malformed': not equivalent."""
            checks = c.get("tree_checks")
            check = checks.get(other) if isinstance(checks, dict) and isinstance(other, str) else None
            if not isinstance(check, dict) or check.get("result") not in ("equivalent", "different", "unverifiable"):
                return "malformed", "tree check missing or malformed"
            return check["result"], str(check.get("reason") or check["result"])[:160]

        def normalized_trees(c: dict) -> set:
            """Snapshot trees with verified-equivalent ones counted as the head tree."""
            return {tree if other == tree or tree_check(c, other)[0] == "equivalent" else str(other)
                    for other in c["trees"]}

        def non_head_checks(c: dict):
            """(result, reason) for each snapshot tree of the candidate other than the head tree."""
            return [tree_check(c, other) for other in c["trees"] if other != tree]

        def rank(c: dict) -> tuple:
            still_running = c.get("active") is not False or number_of(c.get("idle")) <= 0
            return (1 if still_running else 0, number_of(c.get("idle")), number_of(c.get("created")))

        listed = [c for c in candidates if isinstance(c, dict) and isinstance(c.get("trees"), list)]
        normalized = {id(c): normalized_trees(c) for c in listed}
        covering = [c for c in listed if tree in normalized[id(c)]
                    and isinstance(c.get("session"), str) and isinstance(c.get("root"), str)]
        if not covering:
            problems = [f"session {c.get('session')}: {reason}" for c in listed
                        for result, reason in non_head_checks(c) if result != "equivalent"]
            detail = ("; " + "; ".join(problems[:2])) if problems else ""
            return None, (f"no oracle session covers head tree {tree[:12]} "
                          f"({len(candidates)} candidate(s) inspected){detail}"), None

        latest = max(covering, key=rank)
        # Fail closed: a newer session with an unverifiable snapshot may be a review of this head, so it must not be
        # silently outranked by an older approve. Its reason routes the task back for a fresh review.
        for c in listed:
            if c is latest or rank(c) < rank(latest):
                continue
            for result, reason in non_head_checks(c):
                if result == "unverifiable":
                    return None, (f"newer oracle session {c.get('session')} has an unverifiable snapshot tree "
                                  f"({reason}); not a qualifying review"), None
        session, root = latest["session"], latest["root"]
        if latest.get("active") is not False or number_of(latest.get("idle")) <= 0:
            return None, (f"newer oracle session {session} on head tree {tree[:12]} is still running; "
                          "not a final review"), None
        if latest.get("outcome") != "succeeded":
            return None, (f"newer oracle session {session} on head tree {tree[:12]} has outcome "
                          f"{latest.get('outcome') or 'none'}; not a qualifying review"), None
        if latest.get("snapshot_complete") is not True:
            return None, f"newer oracle session {session} has an incomplete snapshot; not a qualifying review", None
        def outcome_of(c: dict) -> tuple[str | None, str | None]:
            """(problem, verdict). verdict is 'approve' or 'changes' only when the final line is valid."""
            lines = c.get("outcome_lines")
            if not isinstance(lines, list):
                return f"oracle session {c['session']} has no readable outcome lines", None
            if len(lines) != 1:
                return (f"oracle session {c['session']} has {len(lines)} ORACLE_REVIEW_OUTCOME lines; "
                        "exactly one is required"), None
            match = controller_protocol.OUTCOME_LINE.fullmatch(lines[0]) if isinstance(lines[0], str) else None
            if not match:
                return f"oracle session {c['session']} has a malformed ORACLE_REVIEW_OUTCOME line", None
            if match.group(2) != tree:
                return (f"oracle session {c['session']} reviewed tree {match.group(2)[:12]}, "
                        f"not head tree {tree[:12]}"), None
            if c.get("final_finish") != "stop":
                return f"oracle session {c['session']} did not finish with stop; its outcome is not final", None
            # The outcome line must be the last non-empty line of the final message (the contract says "ends with").
            if c.get("last_line") != lines[0]:
                return (f"oracle session {c['session']} has an ORACLE_REVIEW_OUTCOME line that is not its "
                        "last line"), None
            return None, match.group(1)

        def format_only(c: dict) -> dict | None:
            """{session, tree} when the newest session's only defect is its outcome line's FORMAT (issue #171).

            Reached only for a completed, succeeded, snapshot-complete session whose snapshots all equal the head
            tree. Missing, malformed, other-tree-valued or not-last lines qualify (zero or one line). Duplicate
            lines, unreadable lines and a non-stop finish fail closed.
            """
            lines = c.get("outcome_lines")
            if c.get("final_finish") != "stop" or not isinstance(lines, list) or len(lines) > 1:
                return None
            return {"session": c["session"], "tree": tree}

        problem, verdict = outcome_of(latest)
        if problem is None and verdict == "changes":
            # A negative result stands even when the session also saw other trees (findings still route to fixer).
            return {"sha": head_sha, "tree": tree, "session": session, "root": root, "outcome": "changes"}, "", None
        # An approve is accepted only from a fresh session whose every snapshot is the head tree.
        if normalized[id(latest)] != {tree}:
            others = len(normalized[id(latest)] - {tree})
            blocking = next((reason for result, reason in non_head_checks(latest) if result != "equivalent"), None)
            detail = f"; {blocking}" if blocking else ""
            return None, (f"oracle session {session} was continued across trees (it also saw {others} "
                          f"other tree(s){detail}); start a new oracle session on head tree {tree[:12]}"), None
        if problem is not None:
            return None, problem, format_only(latest)
        return {"sha": head_sha, "tree": tree, "session": session, "root": root, "outcome": "approve"}, "", None

    def route_missing_review(self, checkpoint: dict, key: str, head: str, reason: str, note: str = ""):
        """Return the task to the agent until a completed oracle review of this exact tree exists.

        A repeat at the same head is a BLOCKER with an hourly retry. A red-main repair returns to the agent
        on its exact repair PR (related_pr pins it), like any other task. `note` adds caller-specific guidance.
        """
        repeated = bool(head) and checkpoint.get("review_missing_head") == head
        contract = native_agents.ORACLE_OUTCOME_CONTRACT
        feedback = (
            f"A completed native `oracle` review of this exact tree is required before merge. Independent "
            f"review evidence is missing for PR head {head[:12]} ({reason}). The controller accepts only a completed `oracle` "
            "subagent session whose OpenCode snapshot equals the git tree of the exact final PR head (extra files ignored by the committed .gitignore files do not count as a difference). "
            "The final review must be a NEW `oracle` session started after the last commit; a continued or "
            "resumed session that also saw an earlier tree does not count. The oracle's final message follows the "
            f"{contract} The controller never writes that line itself. Route findings to `fixer`. "
            + (note + " " if note else "")).rstrip()
        checkpoint.update(phase="code", review_missing_head=head, review_feedback=feedback)
        checkpoint.pop("ready_sha", None)
        checkpoint.pop("review_evidence", None)
        self.save_checkpoint(checkpoint)
        if repeated:
            self.notice(f"review-missing:{key}",
                        f"BLOCKER: {key} still has no independent oracle review evidence for head {head[:12]} "
                        f"after an agent pass ({reason}). Actionable: run a NEW oracle review session on the exact "
                        "pushed head; retrying in one hour", warning=True)
            self.retry(key, f"No independent oracle review evidence for head {head[:12]} after agent pass",
                       min_seconds=3600)
        else:
            self.retry(key, f"Independent oracle review evidence missing for head {head[:12]} ({reason})", min_seconds=600)

    def review_gate(self, kind: str, number: int, checkpoint: dict, key: str, pr: dict) -> bool:
        """Before CI and before ready_sha: stored evidence for this head is trusted; else look it up.

        Returns True when the task was routed back to the agent (caller must return).
        """
        head = str((pr.get("head") or {}).get("sha") or "")
        # B4: the description is bound to a negative review by its hash. Only the PR body text is hashed.
        body_hash = hashlib.sha256(str(pr.get("body") or "").encode("utf-8")).hexdigest()
        stored = checkpoint.get("review_evidence") or {}
        if head and stored.get("sha") == head and stored.get("outcome") == "approve":
            return False
        evidence, reason, clarify = self.review_evidence(kind, number, head)
        if clarify and not evidence:
            # Format-only defect of a completed review (issue #171). The first missing-evidence observation at this head
            # offers one targeted clarification of that same session; a repeat at this head is the normal hourly path.
            # review_missing_head is set by every missing-evidence route, so "first" means first at this head by any cause.
            if checkpoint.get("review_missing_head") != head:
                note = self.clarification_note(head, clarify)
            else:
                note = ("A format-only clarification is offered only on the first missing-evidence observation at a head; "
                        "this head already had one, so a NEW `oracle` session is required, not a clarification.")
            self.route_missing_review(checkpoint, key, head, reason, note=note)
            return True
        if evidence and evidence.get("outcome") == "approve":
            # B4: an approve on the same tree as a negative review is refused while the description is unchanged.
            # A changed tree or a changed body hash clears the binding. A checkpoint without a stored body hash is
            # treated as bound (fail closed); the next negative route stores the hash.
            if (checkpoint.get("review_negative_tree") == evidence.get("tree")
                    and checkpoint.get("review_negative_body", body_hash) == body_hash):
                self.route_missing_review(checkpoint, key, head,
                                          "approve after a negative review of the same tree with no code or "
                                          "description change",
                                          note="The earlier negative review's findings must be addressed by a code or "
                                                "PR description change before a new oracle review; a re-approval of the "
                                                "unchanged tree and description is not accepted.")
                return True
            checkpoint["review_evidence"] = evidence
            checkpoint.pop("review_missing_head", None)
            checkpoint.pop("review_negative_tree", None)
            checkpoint.pop("review_negative_session", None)
            checkpoint.pop("review_negative_body", None)
            checkpoint.pop("review_negative_seen_body", None)
            self.save_checkpoint(checkpoint)
            return False
        if evidence and evidence.get("outcome") == "changes":
            self.route_negative_review(checkpoint, key, head, evidence, body_hash)
            return True
        self.route_missing_review(checkpoint, key, head, reason)
        return True

    @staticmethod
    def clarification_note(head: str, clarify: dict) -> str:
        """Feedback for the first format-only defect at a head. Zero outcome lines may also be a consultation or a partial
        review, which must emit none, so the restatement is allowed only for a session briefed as the final review."""
        session, tree = clarify["session"], clarify["tree"]
        return (
            f"Format-only clarification (not a finding). Oracle session {session} on head {head[:12]} (tree {tree[:12]}) "
            f"has no valid final outcome line. Continue oracle session {session} with the `subagent` tool, passing its "
            "sessionID, on the unchanged tree, ONLY IF that session was briefed as the FINAL review of this exact tree and "
            "completed it: ask only for its own existing verdict restated as the final outcome line in the output contract. "
            "Do not ask it to re-review, implement, test, commit or run CI, and do not dispatch `fixer`. If it was a "
            "consultation or did not complete a full final review of this tree, do not ask it to restate anything: a NEW "
            "`oracle` session is required. Do not write or dictate the verdict yourself; PR comments are never approval.")

    def route_negative_review(self, checkpoint: dict, key: str, head: str, evidence: dict, body_hash: str):
        """The latest independent oracle review of this tree requested changes (a negative result, not missing).

        Returns to the agent (fixer) on the task's exact PR (a repair PR for a red-main repair). A repeat of the
        same negative over unchanged evidence is a BLOCKER with a one-hour retry.

        State (all four `review_negative_*` fields are per tree; the checkpoint is popped on approve):
          review_negative_tree         tree of the last negative observed.
          review_negative_session      oracle session of the last negative observed.
          review_negative_body         PR body hash at the last REVIEW that was negative (B4 approve refusal;
                                       a new session's negative sets it to the body it reviewed).
          review_negative_seen_body    PR body hash at the last SIGHTING of any negative on this tree (B6/B7).

        Classification, using the body the previous review or sighting covered:
          unchanged        same tree and the body equals the body of the previous review (for a different session)
                           or of its last sighting (for the same session). Nothing changed, so the hourly BLOCKER.
          described_changed same tree and session, body differs from the last sighting. Route with 600 s and ask for a
                           NEW oracle review of the corrected description. No BLOCKER.
          new              a new tree, or a first observation. Route with 600 s; the binding is set.

        A B4 refusal reads only `review_negative_body`, so a new session's negative binds the body it reviewed.
        """
        tree, session = str(evidence.get("tree") or ""), str(evidence.get("session") or "")
        same_tree = checkpoint.get("review_negative_tree") == tree
        same = same_tree and checkpoint.get("review_negative_session") == session
        # B7: the body to compare against is the one the previous REVIEW covered for a different session, and the
        # last SIGHTING for the same session. Computed before the fields below are overwritten.
        prior_reviewed = checkpoint.get("review_negative_seen_body") if same else checkpoint.get("review_negative_body")
        unchanged = same_tree and prior_reviewed == body_hash
        described_changed = same and not unchanged and checkpoint.get("review_negative_seen_body") not in (None, body_hash)
        if not same or "review_negative_body" not in checkpoint:
            # A new session (or first observation) reviewed the current body, so the binding is that body. A repeat
            # of the same session never moves it (B5), so a description edit after the negative stays a change.
            checkpoint["review_negative_body"] = body_hash
        checkpoint["review_negative_seen_body"] = body_hash
        feedback = (
            f"The latest independent oracle review of head {head[:12]} (tree {tree[:12]}, session {session}) requested changes. "
            "Route the findings to `fixer`: address all legitimate blocking findings together, then a fresh verifier checks the corrections. "
            "After a code fix, run a NEW `oracle` session on the new head, giving it session "
            f"{session}, reviewed head {head[:12]}, the findings' resolution evidence and the correction diff "
            f"(`git diff {head[:12]}..HEAD`). If the findings concerned only the PR description, correct the description "
            "and run a NEW oracle review of the same tree, with no artificial commit. Do not request another review of an "
            "unchanged tree whose findings were not addressed.")
        if described_changed:
            feedback = (
                f"The PR description changed after the oracle review of tree {tree[:12]} (session {session}) requested "
                "changes. A NEW `oracle` review of the same tree is now needed; the old session does not cover the "
                "corrected description. Start a new `oracle` session on the same head.")
        checkpoint.update(review_negative_tree=tree, review_negative_session=session)
        checkpoint.pop("review_evidence", None)
        checkpoint.pop("ready_sha", None)
        checkpoint.update(phase="code", review_feedback=feedback)
        self.save_checkpoint(checkpoint)
        if unchanged:
            self.notice(f"review-negative:{key}",
                        f"BLOCKER: {key} oracle session {session} requested changes for tree {tree[:12]} and neither the "
                        "tree nor the description changed since the previous negative review; retrying in one hour. "
                        "Actionable: fixer addresses the findings, or the head or description changes before a new "
                        "oracle review.", warning=True)
            self.retry(key, f"Oracle session {session} requested changes for tree {tree[:12]}; unchanged", min_seconds=3600)
        else:
            self.retry(key, f"Oracle session {session} requested changes for tree {tree[:12]}", min_seconds=600)

    def new_task_checkpoint(self, kind: str, number: int, url: str) -> dict:
        """A fresh task checkpoint. After a CI-wait hand-off, the same subject resumes in ci with its wait state.

        Only the newest finished row of the subject is considered, so a later task with another outcome never revives
        a stale wait. The ci phase's own gates (closed, draft, divergence, review, CI) decide everything else.
        """
        handed_off = self.db.load_latest_finished_checkpoint(self.name, kind, number)
        if handed_off.get("outcome") == "ci-wait-blocked" and handed_off.get("pr_number"):
            # Resolve the PR exactly as a fresh task would (live Issue linkage, raising on ambiguity): resume in ci only
            # when that is still the handed-off, open PR; a superseded or relinked PR starts a normal code task.
            live = self.related_pr(kind, number, {"phase": "code"})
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
                        "the tree is unchanged, a NEW `oracle` review of the same tree is valid; no artificial code or PR "
                        "description change is needed. If it is still unresolved, defer again with the controller's contract line.")}
        return {"kind": kind, "number": number, "url": url, "phase": "code", "started": time.time()}

    def renovate_route(self, number: int, pr: dict) -> str:
        """Where an open Renovate PR goes, decided from GitHub alone (issue #230): "merge", "wait" or "agent".

        Only the original dependency candidate, a ready PR with exactly the one commit the Renovate App created and no
        earlier agent task, may merge or wait without an agent. Everything else keeps the normal review workflow.
        """
        history = self.db.load_latest_finished_checkpoint(self.name, "renovate", number)
        head = pr.get("head") or {}
        # A retry entry also proves earlier agent work: tasks handed off by v1.0.0 were imported without a finished row.
        if (history and history.get("outcome") != RENOVATE_REQUEUED or f"renovate:{number}" in self.retry_map()
                or pr.get("state") != "open" or pr.get("draft") is not False or not controller_github.is_renovate(pr, self.repo)
                or (pr.get("base") or {}).get("ref") != self.base_branch
                or str(head.get("ref") or "").rpartition("/")[2] in RENOVATE_CONFIG_BRANCHES
                or controller_github.branch_divergence(pr) == "dirty"):  # CI does not start on a conflicting PR: never wait for it
            return "agent"
        sha = str(head.get("sha") or "")
        if not re.fullmatch(r"[a-f0-9]{40}", sha) or not releases.original_renovate_commit(
                controller_github.gh_api_pages(f"repos/{self.repo}/pulls/{number}/commits?per_page=100"), sha):
            return "agent"
        ci = controller_github.pr_ci_state(self.repo, number, self.cfg.get("required_check", "required"))
        if ci == "failed" or (ci == "passed" and controller_github.branch_divergence(pr)):
            return "agent"
        state = controller_github.mergeable_state(pr)
        if ci == "passed" and state in controller_github.MERGE_PERMITTED_STATES:
            return "merge"
        self.notice(f"renovate-wait:{number}", f"Renovate PR #{number} waits without AI: " + (
            "checks are pending or the required check is missing" if ci != "passed"
            else "repository protection does not permit the merge yet" if state == "blocked"
            else "GitHub has not confirmed that it can be merged"), warning=False)
        return "wait"

    def run_renovate(self, prs: list[dict], *, ai_allowed: bool = True) -> bool:
        """Cycle the first due Renovate PR that has work now. A waiting PR never takes task ownership.

        Without `ai_allowed` a PR that needs an agent is skipped, so it cannot hold the project during a quota block.
        """
        retries, parked = self.retry_map(), self.parked_keys()
        for row in prs:
            number = int(row["number"])
            key = f"renovate:{number}"
            if float(retries.get(key, {}).get("until", 0)) > time.time() or key in parked:
                continue
            pr = controller_github.pr_data(self.repo, number)
            route = self.renovate_route(number, pr)
            if route == "wait" or (route == "agent" and not ai_allowed):
                continue
            if route == "merge":
                # The merge phase re-reads and re-checks everything; this checkpoint only makes the merge recoverable.
                with self.db.write() as tx:
                    tx.clear_recovery(self.name)
                    tx.save_checkpoint(self.name, {
                        "kind": "renovate", "number": number, "url": row["html_url"], "phase": "merge",
                        "started": time.time(), "pr_number": number, "ready_sha": pr["head"]["sha"]})
            self._cycle("renovate", number, row["html_url"], None)
            return True
        return False

    @staticmethod
    def ai_free_renovate(kind: str, number: int, checkpoint: dict) -> bool:
        """A merge checkpoint written by `run_renovate`: no agent has worked on this task.

        Every agent pass sets `retry_same_task` (and a red-main repair sets `repairing`) before the task can reach merge.
        """
        return (kind == "renovate" and checkpoint.get("phase") == "merge" and checkpoint.get("pr_number") == number
                and not any(checkpoint.get(k) for k in ("retry_same_task", "repairing", "review_evidence")))

    def ci_wait_due(self, checkpoint: dict, key: str, pr: dict) -> bool:
        """Keep the pending-CI clock for this head; True when a wait assessment was routed to the code phase.

        The clock restarts only on a new head SHA. A quota block defers the routing and the hourly check continues
        to poll on the normal cadence. A routed task that is then quota-blocked in code, or a blocked hand-off waiting
        for its retry, defers the CI poll until that gate clears.
        """
        head = str((pr.get("head") or {}).get("sha") or "")
        now = time.time()
        if checkpoint.get("ci_wait_sha") != head:
            checkpoint.update(ci_wait_sha=head, ci_wait_since=now, ci_assess_after=now + CI_WAIT_ASSESS_SECONDS,
                              ci_wait_findings="")
            self.save_checkpoint(checkpoint)
        if now < float(checkpoint.get("ci_assess_after") or 0) or self.quota_blocked():
            return False
        since = float(checkpoint["ci_wait_since"])
        feedback = controller_protocol.ci_wait_feedback(pr, since, now, controller_github.pr_check_summary(self.repo, pr["number"]),
                                    str(checkpoint.get("ci_wait_findings") or ""))
        checkpoint.update(phase="code", ci_assessing=True, review_feedback=feedback)
        self.save_checkpoint(checkpoint)
        self.notice(f"ci-wait-assess:{key}", f"PR #{pr['number']} required CI pending since "
                    f"{datetime.fromtimestamp(since, timezone.utc):%Y-%m-%dT%H:%MZ}; assessing the wait",
                    warning=False)
        return True

    def record_ci_wait(self, checkpoint: dict, key: str, pr: dict, tail: str) -> str | None:
        """Store one assessment's verdict as a bounded finding and reschedule. Returns the evidence when blocked."""
        now = time.time()
        verdict = controller_protocol.ci_wait_verdict(tail)
        stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        note = "no valid AUTOCONTROLLER_CI_WAIT verdict (missing or ambiguous; not approval)" if verdict is None \
            else f"{verdict[0]}: {verdict[1]}"
        findings = " | ".join(part for part in (str(checkpoint.get("ci_wait_findings") or ""), f"{stamp} {note}") if part)
        checkpoint.update(ci_wait_findings=findings[-CI_WAIT_FINDINGS_CAP:], ci_assess_after=now + CI_WAIT_ASSESS_SECONDS)
        if verdict is None:
            self.notice(f"ci-wait-verdict:{key}", f"PR #{pr['number']} CI wait assessment gave no valid verdict; "
                        "it is not approval, so the next assessment is in one hour", warning=True)
            return None
        if verdict[0] == "blocked":
            self.notice(f"ci-wait-blocked:{key}", f"PR #{pr['number']} CI wait blocked: {verdict[1]}", warning=True)
            return verdict[1] or "blocked"
        return None

    def repo_readable(self) -> bool:
        """One read of the repository itself: True only when GitHub answers for it. Any error reads as unreadable."""
        try:
            return isinstance(controller_github.gh_json("api", f"repos/{self.repo}"), dict)
        except controller_base.GitHubRateLimited:
            raise
        except Exception:
            return False

    def project_retry_due(self, key: str) -> bool:
        return float(self.retry_map().get(key,{}).get("until",0))<=time.time()

    def _cycle(self, kind: str, number: int, url: str, item: dict | None, *, observed: dict | None = None):
        self.memory_gate()
        self.phase_rejection=""
        key=f"{kind}:{number}"
        checkpoint=self.migrate_legacy_review(self.load_checkpoint() or None)
        if checkpoint and (checkpoint.get("kind"),checkpoint.get("number")) != (kind,number):
            raise controller_base.ControllerError(f"{self.name}: cannot start unrelated task with checkpoint present")
        if not checkpoint:
            checkpoint=self.new_task_checkpoint(kind,number,url)
            # A new task never inherits another task's recovery count: the reset and the new task commit together.
            # A resumed deferral is consumed here too: its entry stays (failures and until keep the backoff growing) but
            # is no longer deferred, so a new root's own settled deferral is judged fresh, not as replayed text (B2).
            resumed=self.retry_map().get(key,{})
            with self.db.write() as tx:
                tx.clear_recovery(self.name)
                tx.save_checkpoint(self.name,checkpoint)
                if resumed.get("deferred"):
                    tx.set_retry(self.name,kind,number,failures=int(resumed.get("failures",0)),
                                 until=float(resumed.get("until",0)),reason=str(resumed.get("reason",""))[:500],
                                 hold_settled=bool(resumed.get("hold_settled")),deferred=False)
        if item is not None and item["status"].lower() not in ("in progress", "review"):
            self.project.set_status(item,"In Progress")
        phase=checkpoint.get("phase","code")
        if phase=="ci" and self.has_marker() and not self.release_settled():
            return
        if (self.quota_blocked() and (not observed or observed["state"]!="settled")
                and phase not in QUOTA_RECONCILED_PHASES):
            return
        pr=self.related_pr(kind,number,checkpoint)
        if pr and pr.get("base",{}).get("ref") != self.base_branch:
            raise controller_base.ControllerError(f"{self.name} PR #{pr['number']} targets wrong base branch")
        if pr and pr.get("state") == "closed" and not pr.get("merged_at"):
            # Superseded Renovate PR is not a successfully delivered update. A repairing
            # checkpoint's PR is the repair PR (main is still red), so it is never dismissed.
            if kind == "renovate" and not checkpoint.get("repairing"):
                self.notice(f"dismissed:{number}",f"Renovate PR #{number} closed WITHOUT merge; recorded as dismissed")
                self.finish_checkpoint("dismissed-unmerged",retry_key=key)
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
                self.save_checkpoint(checkpoint)
                self.retry(key,"Issue PR closed without merge; replace/reopen",min_seconds=900)
                return

        # Defense in depth: the selector filters too, but checkpoint recovery
        # reaches here directly. Only phases that invoke an agent are gated here
        # (after the closed-unmerged dismissal above, which runs no agent). In
        # code/repair, a plain Renovate checkpoint resolves the original Renovate
        # PR, which must be verified as a bot PR. A repairing checkpoint resolves
        # the agent-authored repair PR, so it is verified against the original PR.
        if kind=="renovate" and phase in ("code","repair"):
            if checkpoint.get("repairing"):
                verified=self.verified_repair_pr(number,checkpoint,pr)
            else:
                verified=bool(pr and controller_github.is_renovate(pr,self.repo))
            if not verified:
                if checkpoint.get("repairing"):
                    message=(f"Renovate repair for PR #{number}: repair PR #{checkpoint.get('pr_number')} or the original "
                             "Renovate PR failed identity / same-repository verification; refusing to run an agent; repair checkpoint kept")
                    reason="Renovate repair failed identity / same-repository verification"
                else:
                    message=(f"Renovate PR #{number} is not a verified same-repository Renovate bot PR; refusing to run an agent on it; "
                             "if a checkpoint remains, manual checkpoint reconciliation is required")
                    reason="Renovate PR failed bot identity / same-repository verification"
                self.notice(f"unverified-renovate:{number}",message,warning=True)
                self.retry(key,reason,min_seconds=3600)
                # A repair checkpoint carries the main-is-red obligation: never discard it.
                # A code checkpoint is cleared only when no work is pending in the checkout.
                if phase=="code" and not checkpoint.get("repairing") and not self.has_marker() and self.checkout_neutral():
                    self.finish_checkpoint("unverified-renovate-cleared")
                return

        if checkpoint.get("legacy_restored"):
            # One-time check of a checkpoint restored from a parked record: drop it when GitHub shows its work is
            # finished (as the removed prune did), otherwise clear the tag and proceed. Reads fail closed (raise).
            if kind == "issue" and controller_github.issue_state(self.repo, number) == "closed":
                finished = True
            else:
                finished = bool(pr) and (pr.get("merged_at") is not None or pr.get("state") == "closed")
            if finished:
                self.notice(f"legacy-restored-dropped:{key}",
                            f"{key}: restored legacy checkpoint's work is already finished on GitHub; dropped",
                            warning=False)
                self.finish_checkpoint("legacy-restored-finished",retry_key=key)
                return
            checkpoint.pop("legacy_restored", None)
            self.save_checkpoint(checkpoint)

        if phase == "code":
            if pr and pr.get("merged_at"):
                # Never retrofit a merge that bypassed the controller's CI gate.
                raise controller_base.ControllerError(f"PR #{pr['number']} already merged before controller's CI/merge gate")
            if kind == "issue" and not pr and controller_github.issue_state(self.repo,number)=="closed":
                # A marker must not keep this checkpoint alive. A settled marker is released through the wrapper's own
                # checks; a stopped one is retired through the wrapper, which verifies the root is inactive; an unstarted
                # one is cleared through the wrapper, which verifies nothing ever ran. Any failure records a backoff and
                # keeps the marker. Active and unresolved markers never get here.
                if self.settled_pending():
                    if not self.release_settled(reconciling=False):
                        self.retry(key,"settled marker on closed Issue not released",min_seconds=900,hold_settled=True)
                        return
                elif observed and observed["state"]=="unstarted" and self.has_marker():
                    try:
                        self.clear_unstarted_marker()
                    except controller_base.ControllerError as exc:
                        self.notice(f"closed-unstarted-root:{number}",
                                    f"unstarted marker on closed Issue not cleared; backing off: {str(exc)[:200]}")
                        self.retry(key,"unstarted marker on closed Issue not cleared",min_seconds=900)
                        return
                elif observed and observed["state"]=="stopped" and self.has_marker():
                    try:
                        self.retire_root()
                    except controller_base.ControllerError as exc:
                        self.notice(f"closed-stopped-root:{number}",
                                    f"stopped marker on closed Issue not retired; backing off: {str(exc)[:200]}")
                        self.retry(key,"stopped marker on closed Issue not retired",min_seconds=900)
                        return
                self.notice(f"closed-unverified:{number}",
                            f"Issue #{number} is closed but has no linked reviewed PR; NOT Done")
                finish="closed-without-pr" if not checkpoint.get("repairing") and self.checkout_neutral() \
                    and not self.has_marker() else None
                self.retry(key,"Issue closed without linked PR evidence",min_seconds=900,finish_outcome=finish)
                return
            resuming_agent = checkpoint.get("agent_completed_phase") == "code"
            # A checkout the wrapper refuses to release needs the agent, not another release attempt (issue #256).
            if resuming_agent and observed and (observed["state"] in {"stopped", "unstarted"}
                                                or observed.get("repository_problem")):
                clear_agent_completion(checkpoint)
                self.save_checkpoint(checkpoint)
                resuming_agent = False
            if resuming_agent:
                # Recover the accepted CI assessment verdict from the same settled root.
                tail=observed.get("text", "") if observed and observed["state"]=="settled" else ""
            else:
                tail=self.observed_answer(observed,lambda _text: self.code_evidence_complete(kind,number,pr,observed))
                if (tail is None and not checkpoint.get("ci_assessing") and observed and observed["state"]=="settled"
                        and not observed["evidence"] and not self.deferral_served(key)
                        and controller_protocol.task_deferral(observed.get("text",""))):
                    tail=observed["text"]  # a reported external deferral needs no paid reconciliation turn
                if tail is None and self.stopped_root_complete(observed,kind,number,pr):
                    tail=""  # evidence complete without a paid turn; the stopped root is already retired
            if tail is None and checkpoint.get("ci_assessing") and not self.has_marker() and pr and pr.get("state")=="open":
                # The wait may have resolved while the assessment was queued: re-read GitHub, never ask the AI.
                if controller_github.pr_ci_state(self.repo,pr["number"],self.cfg.get("required_check","required"))!="pending":
                    checkpoint.update(phase="ci")
                    checkpoint.pop("ci_assessing",None)
                    checkpoint.pop("review_feedback",None)
                    self.save_checkpoint(checkpoint)
                    return
            if tail is None:
                if self.quota_blocked() or (observed and not self.project_retry_due(key)):
                    return
                if self.phase_rejection:
                    self.record_rejection(checkpoint,self.phase_rejection)
                prompt=controller_protocol.work_prompt(self.repo,kind,number,url,checkpoint.get("review_feedback",""),
                                   project_owner=self.project.owner,project_number=self.project.number,
                                   blocker_label=str(self.release_cfg.get("blocker_label",releases.RELEASE_BLOCKER_LABEL)),
                                   resume_repair=checkpoint.get("pr_number") if checkpoint.get("repairing") else None)
                if self.is_bootstrap(kind,number):
                    prompt+=bootstrap.prompt(self.base_branch,self.standard_version)
                # #127 F/D2: a paused dispatch changes nothing. The roles check runs before the evidence is popped, so a
                # refused run keeps the stored Oracle evidence; run_wrapper repeats the check as its backstop.
                if self.roles_unassigned_reason():
                    return
                # A new agent pass may invalidate the stored Oracle evidence (B1).
                if checkpoint.pop("review_evidence",None) is not None or self.phase_rejection:
                    self.save_checkpoint(checkpoint)
                rc,tail=self.run_wrapper(prompt,kind,number)
                if self.stop.is_set(): return
                if rc==managed_runtime.PAUSE_EXIT:
                    return  # #127 F3: a role or model pause is never a failure, backoff, budget or handoff
                if rc:
                    defer=self.wrapper_failed()
                    if not defer or (rc==124 and not self.quota_blocked()):
                        # Only an ordinary, marker-less failure on a neutral checkout can hand off.
                        handoff=(not checkpoint.get("retry_same_task") and not checkpoint.get("repairing")
                                 and not self.has_marker() and self.checkout_neutral())
                        self.retry(key,f"OpenCode exit {rc}",min_seconds=900,
                                   finish_outcome="agent-exit-handoff" if handoff else None)
                    return
            if checkpoint.pop("legacy_review_resume",False):
                # Wrapper resumed the former standalone reviewer, not a fresh
                # orchestrator capable of doing code+review. Never merge based
                # on that old session's output.
                self.save_checkpoint(checkpoint)
                self.notice("legacy-review-drained:"+key,
                            "previous reviewer session reconciled; starting fresh orchestrator task",
                            warning=False)
                return
            if not resuming_agent:
                remember_agent_completion(checkpoint,"code")
                self.save_checkpoint(checkpoint)
            pr=self.related_pr(kind,number,checkpoint)
            # A replayed settled text of an already-served deferral is stale: only a fresh pass's text is new evidence.
            replayed=resuming_agent and self.deferral_served(key)
            deferral=None if checkpoint.get("ci_assessing") or replayed else controller_protocol.task_deferral(tail)
            if deferral is not None:
                self.defer_task(key,checkpoint,deferral)
                return
            if self.has_marker():
                # Release the settled marker before the CI checkpoint is saved, so a crash in between cannot leave a
                # completed, verified pass that would be re-run.
                complete=self.settled_pending() and self.code_evidence_complete(kind,number,pr)
                if not complete:
                    if self.settled_pending():
                        # Settled but unproven: drop the completion so the same root reconciles on the next pass.
                        clear_agent_completion(checkpoint)
                        self.save_checkpoint(checkpoint)
                    return
                if not self.release_settled():
                    return  # retry the deterministic release, not the completed agent pass
            if not pr or pr.get("state") != "open":
                clear_agent_completion(checkpoint)
                checkpoint.pop("ci_assessing",None)
                # A repair checkpoint carries the main-is-red obligation: never discard it. Otherwise the generic
                # retry entry alone holds the Issue; selection re-picks it when the backoff ends, as on main.
                handoff=not checkpoint.get("repairing") and not self.has_marker() and self.checkout_neutral()
                if not handoff:
                    self.record_rejection(checkpoint,"no open linked PR exists for this phase")
                self.retry(key,"No open linked PR ready for verification (closing an Issue alone is insufficient)",
                           min_seconds=600,finish_outcome="no-open-pr" if handoff else None)
                if not handoff:
                    self.save_checkpoint(checkpoint)
                return
            if pr.get("draft"):
                clear_agent_completion(checkpoint)
                checkpoint.pop("ci_assessing",None)
                checkpoint["review_feedback"]=(
                    "The PR remains draft: continue the same task. Finish implementation and complete required local "
                    "verification, then independent `oracle` review before marking it ready for merge. If an approach failed or an "
                    "obstacle was reported, investigate an alternative authorized approach.")
                self.save_checkpoint(checkpoint)
                self.retry(key,"PR is draft / review not complete",min_seconds=600)
                return
            clear_agent_completion(checkpoint)
            assessed=bool(checkpoint.pop("ci_assessing",False))
            blocked=self.record_ci_wait(checkpoint,key,pr,tail) if assessed else None
            checkpoint.update(phase="ci",pr_number=pr["number"],retry_same_task=True)
            checkpoint.pop("review_feedback",None)
            self.save_checkpoint(checkpoint)
            self.clear_recovery_budget()
            if blocked is None:
                self.clear_retry(key)
                return
            # Objectively blocked: the verdict only schedules. Hand off independent work when it is safe, else keep ownership.
            handoff=not checkpoint.get("repairing") and not self.has_marker() and self.checkout_neutral()
            self.retry(key,f"CI wait blocked: {blocked}",min_seconds=CI_WAIT_ASSESS_SECONDS,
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
            self.save_checkpoint(checkpoint)
            return
        if phase == "ci" and pr.get("merged_at"):
            raise controller_base.ControllerError(f"PR #{pr['number']} merged before controller CI/merge gate")

        if phase == "ci":
            if pr.get("draft"):
                checkpoint.update(phase="code",review_feedback=(
                    "PR is draft. Finish blockers, complete required local verification and then the native `oracle` "
                    "review before marking it ready for merge."))
                self.save_checkpoint(checkpoint)
                self.retry(key,"PR is draft / review not complete",min_seconds=600)
                return
            if self.route_divergence(checkpoint,pr,key):
                return
            branch,dirty=self.checkout_state()
            # Issue #258: an unfinished Git operation on a clean attached branch is not visible to checkout_state.
            problems=self.checkout_problems(branch,dirty,self.checkout_problem())
            if problems:
                checkpoint.update(phase="code",review_feedback=(
                    "; ".join(problems)+". Restore a clean, pushed branch before finishing."))
                self.save_checkpoint(checkpoint)
                self.retry(key,"Dirty checkout before CI verification",min_seconds=600)
                return
            if self.review_gate(kind,number,checkpoint,key,pr):
                return
            if self.is_bootstrap(kind,number):
                candidate_sha=str((pr.get("head") or {}).get("sha") or "")
                if not re.fullmatch(r"[a-fA-F0-9]{40}",candidate_sha):
                    raise controller_base.ControllerError("Bootstrap candidate has no valid SHA")
                errors=bootstrap.remote_errors(controller_github.gh_json,self.repo,candidate_sha,self.standard_version)
                if errors:
                    checkpoint.update(phase="code",review_feedback="Bootstrap standard incomplete: "+", ".join(errors))
                    checkpoint.pop("ready_sha",None)
                    self.save_checkpoint(checkpoint)
                    self.retry(key,"Bootstrap standard incomplete",min_seconds=600)
                    return
            if self.is_bootstrap(kind,number):
                sha_wait=str((pr.get("head") or {}).get("sha") or "")
                if checkpoint.get("bootstrap_ci_sha")!=sha_wait:
                    checkpoint.update(bootstrap_ci_sha=sha_wait,bootstrap_ci_since=time.time())
                    self.save_checkpoint(checkpoint)
                ci=controller_github.pr_ci_state(self.repo,pr["number"],self.cfg.get("required_check","required"),
                               missing_is_failed=time.time()-float(checkpoint["bootstrap_ci_since"])>=1200)
            else:
                ci=controller_github.pr_ci_state(self.repo,pr["number"],self.cfg.get("required_check","required"))
            if ci == "pending":
                if self.ci_wait_due(checkpoint,key,pr):
                    return
                self.notice(f"ci-pending:{key}",f"waiting for PR #{pr['number']} required CI",warning=False)
                return
            for wait_key in CI_WAIT_KEYS:
                checkpoint.pop(wait_key,None)
            if ci == "failed":
                checkpoint.update(phase="code",review_feedback=(
                    "Required PR CI failed or the required check never appeared. " + controller_protocol.CI_FAILED_FEEDBACK))
                self.save_checkpoint(checkpoint)
                self.retry(key,"Required PR CI failed",min_seconds=600)
                return
            sha=str((pr.get("head") or {}).get("sha") or "")
            if not re.fullmatch(r"[a-fA-F0-9]{40}",sha):
                raise controller_base.ControllerError("Cannot identify PR head SHA for merge")
            checkpoint.update(phase="merge",ready_sha=sha)
            self.save_checkpoint(checkpoint)
            return

        if phase == "merge":
            sha=(pr.get("head") or {}).get("sha")
            ready=checkpoint.get("ready_sha")
            ai_free=self.ai_free_renovate(kind,number,checkpoint)
            if ai_free:
                # Issue #230: no Oracle evidence exists or is claimed. The untouched candidate is proven again here, on
                # the head about to merge. Any change gives the task back to selection, which decides from scratch.
                if sha != ready or self.renovate_route(number,pr) != "merge":
                    self.finish_checkpoint(RENOVATE_REQUEUED)
                    return
            else:
                if pr.get("draft"):
                    checkpoint.update(phase="code",review_feedback="PR was set to draft; resolve blockers with the orchestrator and review again.")
                    checkpoint.pop("ready_sha",None)
                    self.save_checkpoint(checkpoint)
                    return
                if not re.fullmatch(r"[a-fA-F0-9]{40}",str(ready or "")):
                    raise controller_base.ControllerError("No verified ready-to-merge PR SHA")
                if sha != ready:
                    self.route_new_head(checkpoint)
                    return
                # Cheap, no-AI assertion: the merge may only use evidence stored for this exact ready SHA.
                # Covers legacy checkpoints that reached merge before review evidence existed.
                stored_review = checkpoint.get("review_evidence") or {}
                if stored_review.get("sha") != ready or stored_review.get("outcome") != "approve":
                    self.route_missing_review(checkpoint,key,ready,"no stored approve review evidence for the ready SHA")
                    return
                if self.is_bootstrap(kind,number):
                    candidate_sha=str((pr.get("head") or {}).get("sha") or "")
                    if not re.fullmatch(r"[a-fA-F0-9]{40}",candidate_sha):
                        raise controller_base.ControllerError("Bootstrap candidate has no valid SHA")
                    errors=bootstrap.remote_errors(controller_github.gh_json,self.repo,candidate_sha,self.standard_version)
                    if errors:
                        checkpoint.update(phase="code",review_feedback="Bootstrap standard incomplete: "+", ".join(errors))
                        checkpoint.pop("ready_sha",None)
                        self.save_checkpoint(checkpoint)
                        self.retry(key,"Bootstrap standard incomplete",min_seconds=600)
                        return
                if self.route_divergence(checkpoint,pr,key):
                    return
                if self.is_bootstrap(kind,number):
                    sha_wait=str((pr.get("head") or {}).get("sha") or "")
                    if checkpoint.get("bootstrap_ci_sha")!=sha_wait:
                        checkpoint.update(bootstrap_ci_sha=sha_wait,bootstrap_ci_since=time.time())
                        self.save_checkpoint(checkpoint)
                    ci=controller_github.pr_ci_state(self.repo,pr["number"],self.cfg.get("required_check","required"),
                                   missing_is_failed=time.time()-float(checkpoint["bootstrap_ci_since"])>=1200)
                else:
                    ci=controller_github.pr_ci_state(self.repo,pr["number"],self.cfg.get("required_check","required"))
                if ci == "pending":
                    checkpoint["phase"]="ci"
                    self.save_checkpoint(checkpoint)
                    return
                if ci == "failed":
                    checkpoint.update(phase="code",review_feedback=(
                        "Required PR CI failed after initial verification. " + controller_protocol.CI_FAILED_FEEDBACK))
                    checkpoint.pop("ready_sha",None)
                    self.save_checkpoint(checkpoint)
                    self.retry(key,"Required PR CI failed",min_seconds=600)
                    return
            method=self.cfg.get("merge_method", "squash")
            if method not in ("squash","merge","rebase"):
                raise controller_base.ControllerError("Unsupported merge method")
            # GitHub enforces branch protection; no --admin or bypass flags.
            self.memory_gate()
            body=self.merge_body(pr,method)
            merge_argv=["gh","pr","merge",str(pr["number"]),"--repo",self.repo,f"--{method}"]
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
                    live=controller_github.pr_data(self.repo,pr["number"])
                except controller_base.GitHubRateLimited:
                    raise
                except controller_base.ControllerError as reread:
                    raise controller_base.ControllerError(
                        f"merge of PR #{pr['number']} failed ({exc}); re-read also failed ({reread})"
                    ) from exc
                if not live.get("merged_at"):
                    if ai_free and (str((live.get("head") or {}).get("sha") or "") != sha or controller_github.branch_divergence(live)
                                    or controller_github.mergeable_state(live)=="blocked"):
                        self.finish_checkpoint(RENOVATE_REQUEUED)
                        return
                    if str((live.get("head") or {}).get("sha") or "") != sha:
                        self.route_new_head(checkpoint)
                        return
                    if self.route_divergence(checkpoint,live,key):
                        return
                    if live.get("state")=="open" and controller_github.mergeable_state(live)=="blocked":
                        # GitHub, not the controller, decides when protection (reviews or rules) is satisfied.
                        # Keep the checkpoint and poll at the merge-phase cadence; no backoff, no AI call.
                        self.notice(f"merge-blocked:{key}",(
                            f"GitHub reports PR #{pr['number']} blocked by repository protection "
                            "(required review or rules); waiting for GitHub to permit the merge"),warning=False)
                        return
                raise
            merged=controller_github.pr_data(self.repo,pr["number"])
            if not merged.get("merged_at") or not merged.get("merge_commit_sha"):
                raise controller_base.ControllerError("Merge command returned without a verified merged PR")
            checkpoint.update(phase="postmerge",merge_commit=merged["merge_commit_sha"])
            self.save_checkpoint(checkpoint)
            return

        if phase == "postmerge":
            if not pr.get("merged_at") or not checkpoint.get("ready_sha"):
                raise controller_base.ControllerError("Missing premerge ready-SHA evidence or merged PR")
            sha=checkpoint.get("merge_commit") or pr.get("merge_commit_sha")
            if sha!=pr.get("merge_commit_sha"):
                raise controller_base.ControllerError("Merge commit changed unexpectedly")
            if self.is_bootstrap(kind,number):
                if checkpoint.get("bootstrap_main_sha")!=sha:
                    checkpoint.update(bootstrap_main_sha=sha,bootstrap_main_since=time.time())
                    self.save_checkpoint(checkpoint)
                ci=controller_github.main_ci_state(self.repo,sha,self.required_workflow,
                                 missing_is_failed=time.time()-float(checkpoint["bootstrap_main_since"])>=1200)
            else:
                ci=controller_github.main_ci_state(self.repo,sha,self.required_workflow)
            if ci=="pending":
                self.notice(f"main-ci:{key}",f"waiting for green {self.required_workflow} on merged main commit {sha[:12]}",warning=False)
                return
            if ci=="failed":
                # Keep task ownership; do not mark Done or choose another task.
                # Agent must repair main via another protected PR. The main
                # orchestrator handles fixer/oracle before the new CI gate.
                checkpoint.update(phase="repair",review_feedback=
                    f"CI on merged main commit {sha} failed. Create a protected repair PR; do not merge it.")
                self.save_checkpoint(checkpoint)
                self.retry(key,"Merged main CI failed; repair required",min_seconds=900)
                return
            self.cleanup_checkout()
            self.complete_checkpoint(kind,number,item)
            return

        if phase == "repair":
            # Re-run coding agent for root-cause repair. Never treat the
            # original failed-main merge as done. Track the repair PR explicitly.
            resuming_agent = checkpoint.get("agent_completed_phase") == "repair"
            # A checkout the wrapper refuses to release needs the agent, not another release attempt (issue #256).
            if resuming_agent and observed and (observed["state"] in {"stopped", "unstarted"}
                                                or observed.get("repository_problem")):
                clear_agent_completion(checkpoint)
                self.save_checkpoint(checkpoint)
                resuming_agent = False
            repair_candidate=None
            if resuming_agent:
                # The completed repair pass is durable: resume from its stored state, never run the agent again.
                tail=""
                repair_candidate=self.open_repair_candidate(checkpoint)
            else:
                if observed and observed["state"] in ("settled","stopped"):
                    repair_candidate=self.open_repair_candidate(checkpoint)
                tail=self.observed_answer(observed,lambda _text: self.code_evidence_complete(kind,number,repair_candidate,observed))
                if tail is None and self.stopped_root_complete(observed,kind,number,repair_candidate):
                    tail=""  # evidence complete without a paid turn; the stopped root is already retired
            if tail is None:
                if self.quota_blocked() or (observed and not self.project_retry_due(key)):
                    return
                if self.phase_rejection:
                    self.record_rejection(checkpoint,self.phase_rejection)
                prompt=controller_protocol.work_prompt(self.repo,kind,number,url,checkpoint.get("review_feedback",""),repair_for=checkpoint.get("pr_number"),
                                   project_owner=self.project.owner,project_number=self.project.number,
                                   blocker_label=str(self.release_cfg.get("blocker_label",releases.RELEASE_BLOCKER_LABEL)))
                if self.is_bootstrap(kind,number): prompt+=bootstrap.prompt(self.base_branch,self.standard_version)
                # Same rule as the code phase (B1): a new agent pass may create newer Oracle sessions. F/D2: a paused
                # dispatch changes nothing first, so the stored evidence survives a refusal (see the code phase).
                if self.roles_unassigned_reason():
                    return
                if checkpoint.pop("review_evidence",None) is not None or self.phase_rejection:
                    self.save_checkpoint(checkpoint)
                rc,tail=self.run_wrapper(prompt,kind,number,phase="repair")
                if self.stop.is_set(): return
                if rc==managed_runtime.PAUSE_EXIT:
                    return  # #127 F3: a role or model pause is never a failure, backoff, budget or handoff
                if rc:
                    if not self.wrapper_failed():
                        self.retry(key,f"Main CI repair exited {rc}",min_seconds=900)
                    return
                # Persist the completed pass before the GitHub reads below, so a throttle resumes without relaunching.
                remember_agent_completion(checkpoint,"repair")
                self.save_checkpoint(checkpoint)
                repair_candidate=self.open_repair_candidate(checkpoint)
            elif not resuming_agent:
                remember_agent_completion(checkpoint,"repair")
                self.save_checkpoint(checkpoint)
            if self.has_marker():
                complete=self.settled_pending() and self.code_evidence_complete(kind,number,repair_candidate)
                if not complete:
                    if self.settled_pending():
                        clear_agent_completion(checkpoint)
                        self.save_checkpoint(checkpoint)
                    return
                # Release before the CI checkpoint is saved (crash window), as in the code phase.
                if not self.release_settled():
                    return  # retry the deterministic release, not the completed agent pass
            if not repair_candidate:
                clear_agent_completion(checkpoint)
                # The repair checkpoint and its main-is-red obligation are kept for the next run.
                self.record_rejection(checkpoint,"no new open linked repair PR exists for this phase")
                self.retry(key,"No new linked repair PR was found; continue the same repair and try an alternative authorized approach",min_seconds=900)
                self.save_checkpoint(checkpoint)
                return
            clear_agent_completion(checkpoint)
            checkpoint.update(phase="ci",pr_number=repair_candidate["number"],repairing=True)
            checkpoint.pop("review_feedback",None)
            checkpoint.pop("ready_sha",None)
            checkpoint.pop("review_evidence",None)
            self.save_checkpoint(checkpoint)
            return
        raise controller_base.ControllerError(f"Unsupported checkpoint phase {phase!r}")

    def open_repair_candidate(self, checkpoint: dict) -> dict | None:
        candidate=controller_github.repair_pr(self.repo,int(checkpoint["pr_number"]))
        if candidate and candidate.get("state")=="open" and candidate.get("number")!=checkpoint.get("pr_number"):
            return candidate
        return None

    def next_cycle_delay(self):
        cp=self.load_checkpoint()
        if cp.get("phase") in ("ci","merge","postmerge"):
            return max(30,int(self.global_cfg.get("ci_poll_seconds",90)))
        # Release coordination polls GitHub; publish/verify advance quickly, approval waits at the normal interval.
        state=self.load_release_state()
        coord=state.get("coordinator") if isinstance(state.get("coordinator"),dict) else {}
        if not cp and coord.get("phase") in ("publish","verify"):
            return max(30,int(self.global_cfg.get("ci_poll_seconds",90)))
        return int(self.global_cfg.get("post_cycle_seconds",15))

    def roles_unassigned_reason(self) -> str | None:
        """#127 slice 2 B1: a native role has no model, so no paid run may start (a reason string), or None.

        Every native role counts, and a non-empty managed default model covers them all (the same rule the wrapper
        applies, native_agents.unassigned_roles). Fails closed: an unreadable database or managed config is a reason
        too. Deterministic work is not paused by this: only paid dispatch checks it. Logs one notice per hour.
        """
        try:
            role_models = storage.read_role_models_checked(self.state_home / storage.DB_NAME)
            if role_models is None:
                reason = "controller.db has no role table yet (schema 1 or missing)"
            else:
                _raw, managed = managed_runtime.read_managed_config(self.state_home.parent)
                missing = native_agents.unassigned_roles(role_models, managed)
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

    def one_iteration(self):
        if self.legacy_hold_reason():
            return controller_base.QUOTA_POLL_SECONDS  # a V1.1 marker the request names: no memory gate, no observe, no interrupt
        self.memory_gate()
        if self.db.load_runtime(self.name).get("memory_interrupt_pending"):
            self.interrupt_memory_session()
            if self.db.load_runtime(self.name).get("memory_interrupt_pending"):
                raise controller_base.ControllerError("Previous memory outage session interruption remains unverified")
        self.ensure_unsafe_group_gone()
        # Do not race a pre-existing controller during staged migration.
        for service in self.cfg.get("conflicting_services",[]):
            legacy=subprocess.run(["systemctl","--user","is-active","--quiet",service],
                                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
            if legacy.returncode==0:
                self.notice("conflict:"+service,f"competing service {service} active; work deferred")
                return self.interval
        for path in self.cfg.get("legacy_pending_markers",[]):
            if Path(path).expanduser().exists():
                self.notice("legacy:"+path,f"legacy checkpoint {path} exists; work deferred")
                return self.interval
        self.restore_parked()
        checkpoint=self.migrate_legacy_review(self.load_checkpoint() or None)
        observed=None
        if not self.has_marker():
            self.stall_close()  # no owned execution: the model-stall stream must not outlive its marker (issue #162)
        if self.has_marker():
            if not checkpoint:
                raise controller_base.ControllerError(f"{self.name}: pending wrapper marker but no task checkpoint; refusing new task")
            try:
                observed=self.observe_pending()
            except controller_base.ControllerError:
                self.notice("pending-observation","OpenCode pending execution could not be verified; checkpoint retained")
                return controller_base.QUOTA_POLL_SECONDS
            if observed["state"] in {"active","unresolved"}:
                return self.enforce_pending_deadline()
        blocked=self.quota_blocked()
        if blocked and (not observed or observed["state"]!="settled"):
            if checkpoint and checkpoint.get("phase") in QUOTA_RECONCILED_PHASES:
                # Reconciled below, through the same retry gate; no agent session can start there.
                pass
            else:
                # AI-free Renovate merges go on (issue #230), at the normal poll interval instead of the quota poll.
                if not checkpoint and time.monotonic()>=self._renovate_scan_after and self.bootstrap_is_complete():
                    self._renovate_scan_after=time.monotonic()+self.interval
                    prs=controller_github.renovate_prs(self.repo)
                    if prs and self.checkout_neutral() and self.run_renovate(prs,ai_allowed=False):
                        return controller_base.QUOTA_POLL_SECONDS
                # Keep the pre-existing allowance for deterministic release coordination.
                if not checkpoint and self.release_enabled() and isinstance(self.load_release_state().get("coordinator"),dict):
                    items=self.project.active_items()
                    if not self.open_work(items,controller_github.renovate_prs(self.repo),self.retry_map()):
                        self.release_step(items,ai_allowed=False)
                    elif self.release_verifying():
                        self.release_verify_pass(items)
                return controller_base.QUOTA_POLL_SECONDS
        if not blocked:
            if (observed and observed["state"]=="unstarted" and
                    not (self.marker() or {}).get("session_id")):
                if not self.clear_verified_unstarted_marker():
                    return controller_base.QUOTA_POLL_SECONDS
                observed=None
        # One-time legacy reconciliation, before any paid run or checkpoint cycle in this pass. Quota-blocked passes
        # (other than AI-free ci/merge/postmerge reconciliation) have already returned above and make no call here.
        self.reconcile_legacy_workflow_issues()
        if checkpoint and checkpoint.get("kind")=="selection":
            key="selection:0"
            until=float(self.retry_map().get(key,{}).get("until",0))
            if until>time.time() and not (observed and observed["state"]=="settled"):
                return max(5,min(self.interval,until-time.time()))
            parked=self.parked_keys()
            items=self.project.active_items()
            eligible=[i for i in items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES
                      and i["number"]!=self.coordinator_number()
                      and float(self.retry_map().get(f"issue:{i['number']}",{}).get("until",0))<=time.time()
                      and f"issue:{i['number']}" not in parked]
            self.select_next_issue(eligible,checkpoint=checkpoint,observed=observed)
            return controller_base.QUOTA_POLL_SECONDS if blocked else self.next_cycle_delay()
        if observed:
            kind,number=checkpoint["kind"],int(checkpoint["number"])
            entry=self.retry_map().get(f"{kind}:{number}",{})
            until=float(entry.get("until",0))
            held=observed["state"]!="settled" or bool(entry.get("hold_settled"))
            if until>time.time() and held:
                return max(5,min(self.interval,until-time.time()))
            self._cycle(kind,number,checkpoint["url"],None,observed=observed)
            return controller_base.QUOTA_POLL_SECONDS if blocked else self.next_cycle_delay()
        # Any checkpoint must be reconciled before selecting unrelated work.
        # This covers a restart during quota cooldown and a crash between
        # persisting a new task and actually spawning OpenCode.
        if checkpoint and (checkpoint.get("retry_same_task") or self.checkout_neutral()):
            key=f"{checkpoint['kind']}:{checkpoint['number']}"
            until=float(self.retry_map().get(key,{}).get("until",0))
            if until>time.time():
                return max(5,min(self.interval,until-time.time()))
            self._cycle(checkpoint["kind"],int(checkpoint["number"]),checkpoint["url"],None)
            return self.next_cycle_delay()
        # A working tree with changes (or a feature branch) belongs to its
        # unfinished task. Never hand it to another issue or Renovate PR.
        if not self.checkout_neutral():
            if not checkpoint:
                raise controller_base.ControllerError(f"{self.name}: checkout not clean on base branch, and no task checkpoint")
            key=f"{checkpoint['kind']}:{checkpoint['number']}"
            until=float(self.retry_map().get(key,{}).get("until",0))
            if until>time.time():
                return max(5,min(self.interval,until-time.time()))
            self._cycle(checkpoint["kind"],int(checkpoint["number"]),checkpoint["url"],None)
            return self.next_cycle_delay()
        # Bootstrap is mandatory for newly onboarded repositories, including before Renovate.
        if self.bootstrap_gate(): return self.next_cycle_delay() if self.load_checkpoint() else self.interval
        # The Git checkout is neutral. Existing PRs have priority over new backlog Issues.
        retries=self.retry_map()
        parked=self.parked_keys()
        prs=controller_github.renovate_prs(self.repo)
        if self.run_renovate(prs):
            return self.next_cycle_delay()
        # Require a complete board for backlog selection and release, not to reconcile an existing task or PR.
        project_items=self.project.active_items()
        # The orchestrator agent owns backlog ordering and dependency reasoning. Python only
        # screens out objective terminal, coordinator and retrying items.
        eligible=[i for i in project_items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES
                  and i["number"]!=self.coordinator_number()
                  and float(retries.get(f"issue:{i['number']}",{}).get("until",0))<=time.time()
                  and f"issue:{i['number']}" not in parked]
        # Release coordination runs only when no other work is open. The exception is the verify phase: the tag is
        # already pushed and immutable, and verification is read-mostly with no AI, so it may finish even then.
        release_before,release_ran=None,False
        self.release_ci_wait=False
        if not self.open_work(project_items,prs,retries):
            release_before,release_ran=self.release_phase(),True
            self.release_step(project_items)
        elif self.release_verifying():
            release_before,release_ran=self.release_phase(),True
            self.release_verify_pass(project_items)
        # Issues awaiting human input are polled without AI; only a relevant change or an authorised reply frees them (#150).
        self.poll_blockers([i for i in project_items if i["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES])
        actionable=self.actionable_issues(eligible)
        if eligible and not actionable:
            self.notice("triage-awaiting-input","every listed Issue awaits human input; no orchestrator call",warning=False)
        if actionable:
            idle=self.load_selector_idle()
            if idle and float(idle.get("review_after",0))>time.time():
                signature=self.selector_signature(actionable)
                changed,merged=controller_protocol.selector_wake(idle.get("signature"),signature)
                if not changed:
                    if merged != idle.get("signature"):
                        self.set_selector_idle(merged,float(idle["review_after"]))
                    self.notice("triage-idle","backlog unchanged after orchestrator no-action decision; polling GitHub only",warning=False)
                    return self.idle_poll_seconds()
            self.select_next_issue(eligible)
            return self.next_cycle_delay()
        if release_ran:
            delay=self.release_poll_delay(release_before)
            if delay is not None:
                return delay
        seconds=self.idle_poll_seconds()
        self.notice("idle",f"idle, polling every {seconds}s",warning=False)
        return seconds

    def idle_poll_seconds(self) -> int:
        """The idle poll interval plus this project's deterministic offset (see idle_poll_offset)."""
        return self.interval+idle_poll_offset(self.name,self.interval)

    def _idle_wait(self, seconds: float):
        """Sleep up to `seconds`, waking every 5s so a drain request is noticed promptly.

        A pending recovery request also wakes the wait (one stat per tick), so an unresolved poll cannot delay it.
        """
        deadline=time.monotonic()+max(1,seconds)
        while not self.stop.is_set():
            left=deadline-time.monotonic()
            if left<=0 or controller_activation.drain_requested(self.state_home, self.lock_path) or self.recovery_request_pending(): return
            self.stop.wait(min(5,left))

    def run(self):
        """Continuous worker; recover from temporary errors instead of exiting."""
        github_api.API.bind_project(self.name)
        while not self.stop.is_set():
            try:
                # Clear first, then check: a request that appears mid-check is caught on the next pass.
                was_parked=self.parked.is_set()
                self.parked.clear()
                if controller_activation.drain_requested(self.state_home, self.lock_path):
                    # Drain: start no iteration. The main loop publishes drain.ready once all workers park.
                    self.parked.set()
                    if not was_parked: self.notice("drain","drain requested; no new work",warning=False)
                    self.stop.wait(self.park_poll)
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
                    self.notice("validated","GitHub Project and checkout validated",warning=False)
                # Operator recovery: after the one-time startup validate (so startup readiness is not held by it),
                # before the persisted backoff and the one_iteration gates.
                if self.recovery_request_pending():
                    self.process_recovery_request()
                    continue
                remaining=self.worker_ready()
                if remaining>0:
                    self._idle_wait(min(remaining,self.interval))
                    continue
                # At startup or after transient validation failure: retry the
                # metadata / auth check, never permanently disable the worker.
                if not getattr(self,"_validated",False):
                    self.validate(ignore_conflicts=True)
                    self._validated=True
                    self.initialized.set()
                    self.notice("validated","GitHub Project and checkout validated",warning=False)
                seconds=self.one_iteration()
                self.worker_success()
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
                if self.stop.is_set():
                    break
                seconds=0
            except controller_base.FatalWorkerError as exc:
                # Fail closed for unsafe OS process state. Keep retrying the
                # worker only after the tracked process group is actually gone.
                seconds=self.worker_pause(exc)
            except Exception as exc:
                seconds=self.worker_pause(exc)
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
            thread=threading.Thread(target=worker.run,name=worker.name,daemon=False)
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
            except Exception: controller_base.LOG.exception("%s: close failed at shutdown",worker.name)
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
