"""Detection of a stalled model request: the OpenCode event monitor and the per-project check (issue #162)."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

import controller_base
import controller_github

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


class StallWatch:
    """Watches the owned model request of one project and reports a stall that is safe to recover."""

    def __init__(self,state):
        self.state=state
        # Issue #162: model-stall monitor (started lazily while a marker exists), its throttle and per-connection
        # provider cache.
        self.stall=None
        self.stall_next=0.0
        self.stall_generation=None
        self.stall_providers={}
        self.stall_foreign=set()  # stale sessions a snapshot judged not owned: not re-snapshotted per connection (N1)
        self.stall_generation_seen=None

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
            record = json.loads(controller_github.command([self.state.openc, "api", "GET", f"/api/provider/{quoted}"],
                                        cwd=self.state.directory, env=self.state.env(), timeout=15))
            self.stall_providers[provider_id] = stall_threshold(record.get("data", record) if isinstance(record, dict) else None)
        return self.stall_providers[provider_id]

    def stall_snapshot(self) -> dict:
        """Owned sessions and background jobs from the wrapper's read-only --stall-snapshot. Raises when malformed."""
        snapshot = json.loads(controller_github.command([sys.executable, self.state.wrapper, "--stall-snapshot"],
                                      cwd=self.state.directory, env=self.state.env(), timeout=45))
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
            if not self.state.has_marker():
                self.stall_close()
                return None
            if self.stall is None:
                self.stall = ModelStallMonitor([self.state.openc, "api", "GET", "/api/event"], cwd=self.state.directory,
                                               env=self.state.env())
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
            controller_base.LOG.warning("%s: model stall check failed open to the deadline: %s", self.state.name, str(exc)[:200])
            return None
