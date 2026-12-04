"""Process-wide GitHub CLI budget: bounded in-flight calls, throttling cooldowns and per-project counters.

Every controller-owned `gh` call goes through `API.run`. Quota facts come from authoritative response headers
(GH_DEBUG=api on stderr), never from counting subprocesses. Only status and rate-limit headers are kept; raw
debug output (request headers, bodies) is never logged or persisted. Stdlib only.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger("autonomous-dev")
STATE_FILE = "github-api.json"
MAX_IN_FLIGHT = 4
PROBE_INTERVAL = 60
PERSIST_INTERVAL = 60
SECONDARY_MIN = 60
SECONDARY_MAX = 900
SECONDARY_FAILURE_CAP = 10
HOUR = 3600
SCOPES = ("core", "graphql", "search")
# Subcommands whose requests are logged by GH_DEBUG=api (not `release download`: binary bodies).
DEBUG_SUBCOMMANDS = ("api", "project", "pr", "issue", "label")
THROTTLE_TEXT = re.compile(r"RATE_LIMITED|rate limit exceeded|secondary rate limit|abuse detection", re.I)
DEBUG_PREFIXES = ("* ", "> ", "< ")


class CommandError(Exception):
    """A gh invocation could not run (spawn failure, timeout or controller stop)."""


class Stopped(BaseException):
    """The controller is stopping while a call waits for a slot. A control exit, not a failure: it is not an
    Exception, so no `except Exception` turns it into backoff, a retry or a notice."""


class RateLimited(CommandError):
    def __init__(self, scope: str, until: float, reason: str = ""):
        super().__init__(f"GitHub {scope} rate limited until {_iso(until)}" + (f" ({reason})" if reason else ""))
        self.scope, self.until, self.reason = scope, until, reason


def scope_for(argv: list[str]) -> str:
    sub = argv[1] if len(argv) > 1 else ""
    if sub in ("project", "pr", "issue"):
        return "graphql"
    if sub == "api":
        if "graphql" in argv[2:]:
            return "graphql"
        if any(a.lstrip("/").startswith("search/") for a in argv[2:]):
            return "search"
    return "core"


def parse_debug(stderr: str) -> tuple[list[dict], str]:
    """(responses, gh error text) from GH_DEBUG=api stderr. The error text is what follows the last request."""
    lines = stderr.splitlines()
    took = [i for i, line in enumerate(lines) if line.startswith("* Request took")]
    start = took[-1] + 1 if took else 0
    error = "\n".join(line for line in lines[start:] if not line.startswith(DEBUG_PREFIXES)).strip()
    blocks: list[dict] = []
    cur = None
    for line in lines:
        if line.startswith("* Request to "):
            cur = {}
            blocks.append(cur)
        elif cur is not None and line.startswith("< HTTP/"):
            match = re.match(r"< HTTP/\S+ (\d{3})", line)
            if match:
                cur["status"] = int(match[1])
        elif cur is not None and line.startswith("< "):
            name, _, value = line[2:].partition(":")
            name, value = name.strip().lower(), value.strip()
            if name == "x-ratelimit-resource":
                cur["resource"] = value.lower()
            elif name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "retry-after"):
                if value.isdigit():
                    key = {"x-ratelimit-limit": "limit", "x-ratelimit-remaining": "remaining",
                           "x-ratelimit-reset": "reset", "retry-after": "retry_after"}[name]
                    cur[key] = int(value)
    return blocks, error


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


class Budget:
    def __init__(self, *, clock=time.time, runner=None):
        self.clock = clock
        self._runner = runner  # test seam; None means subprocess.run, looked up at call time
        self._cv = threading.Condition(threading.Lock())
        self._queue: deque[object] = deque()
        self._in_flight = 0
        self._stop: threading.Event | None = None
        self._path: Path | None = None
        self._write = None
        self._saved_at: float | None = None
        self._dirty = False  # set under _cv by _save; _flush writes outside _cv
        self._io = threading.Lock()  # serialises state-file writes; always taken before _cv, never inside it
        self._last_probe = float("-inf")
        self._tls = threading.local()
        self.obs: dict[str, dict] = {}
        self.cooldowns: dict[str, dict] = {}
        self.failures: dict[str, int] = {}
        self.counters: dict[str, dict] = {}

    def configure(self, path: Path, *, stop: threading.Event, write, read):
        """Persist to `path` and restore it. `write`/`read` are the controller's json_atomic/json_read."""
        self._stop, self._path, self._write = stop, Path(path), write
        try:
            data = read(self._path, None)
            if not isinstance(data, dict):
                return
            now = self.clock()
            with self._cv:
                self.obs = {k: v for k, v in (data.get("resources") or {}).items() if isinstance(v, dict)}
                self.cooldowns = {k: v for k, v in (data.get("cooldowns") or {}).items()
                                  if isinstance(v, dict) and float(v.get("until", 0)) > now}
                self.failures = {k: int(v) for k, v in (data.get("failures") or {}).items()}
                self.counters = {p: {h: b for h, b in v.items() if str(h).isdigit() and isinstance(b, dict)}
                                 for p, v in (data.get("counters") or {}).items() if isinstance(v, dict)}
        except Exception as exc:  # malformed state is ignored, never trusted
            LOG.warning("Ignoring malformed GitHub API state %s: %s", self._path, exc)

    def bind_project(self, name: str | None):
        """Attribute this thread's gh invocations to a project (counters only, never a budget partition)."""
        self._tls.project = name

    def add_points(self, points: int):
        """GraphQL points reported by GitHub (rateLimit.cost) for a controller query."""
        with self._cv:
            self._count("points", int(points))

    def throttled(self, scope: str, reason: str) -> RateLimited:
        """A throttle that arrived inside a successful (rc 0) response, e.g. a GraphQL RATE_LIMITED error.

        Same decision as the in-flight path: primary until the observed reset when that scope's remaining is 0,
        otherwise secondary bounded backoff. The cooldown is persisted and logged once; the caller raises the result.
        """
        now = self.clock()
        with self._cv:
            obs = self.obs.get(scope) or {}
            reset = obs.get("reset")
            if obs.get("remaining") == 0 and isinstance(reset, (int, float)) and float(reset) > now:
                exc = self._cooldown_locked(scope, float(reset) + 1, f"primary: {reason}")
            else:
                exc = self._secondary_locked(now)
        self._flush()
        return exc

    def run(self, argv: list[str], *, cwd: Path | None = None, timeout=120,
            env: dict | None = None, input: str | None = None) -> tuple[int, str, str]:
        """(rc, stdout, gh error text). Raises RateLimited before a call or on a throttled response."""
        scope = scope_for(argv)
        try:
            self._gate(scope)
            with self._slot():
                self._gate(scope)
                rc, out, raw = self._exec(argv, cwd, timeout, env, input)
            blocks, error = parse_debug(raw)
            self._observe(scope, rc, error, blocks)
            return rc, out, error
        finally:
            self._flush()

    @contextmanager
    def _slot(self):
        """A bounded in-flight slot, granted in FIFO order; gives up promptly when the controller stops."""
        ticket = object()
        with self._cv:
            self._queue.append(ticket)
            try:
                while not (self._queue[0] is ticket and self._in_flight < MAX_IN_FLIGHT):
                    if self._stop is not None and self._stop.is_set():
                        raise Stopped("controller stopping; GitHub call not started")
                    self._cv.wait(1)
                self._queue.popleft()
                self._in_flight += 1
            except BaseException:
                self._queue.remove(ticket)
                self._cv.notify_all()
                raise
        try:
            yield
        finally:
            with self._cv:
                self._in_flight -= 1
                self._cv.notify_all()

    def _exec(self, argv, cwd, timeout, env, input=None) -> tuple[int, str, str]:
        if len(argv) > 1 and argv[1] in DEBUG_SUBCOMMANDS:
            env = {**(os.environ if env is None else env), "GH_DEBUG": "api"}
        run = self._runner or subprocess.run
        try:
            proc = run(argv, cwd=cwd, env=env, text=True, input=input, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandError(f"Command failed: {shlex.join(argv)}: {exc}") from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def _gate(self, scope: str):
        now = self.clock()
        with self._cv:
            for name in (scope, "secondary"):
                entry = self.cooldowns.get(name)
                if entry is None:
                    continue
                until = float(entry.get("until", 0))
                if until > now:
                    raise RateLimited(name, until, str(entry.get("reason", "")))
                del self.cooldowns[name]
                self._save(force=True)
                LOG.info("GitHub %s rate limit cooldown ended; resuming GitHub calls", name)
            obs = self.obs.get(scope) or {}
            reset = float(obs.get("reset") or 0)
            if obs.get("remaining") == 0 and reset > now:
                raise RateLimited(scope, reset + 1, "remaining 0")

    def _observe(self, scope: str, rc: int, error: str, blocks: list[dict]):
        """Update counters and observations from every response; raise RateLimited only on real throttling."""
        now = self.clock()
        throttle_text = bool(THROTTLE_TEXT.search(error))
        headered = [b for b in blocks if "remaining" in b]
        with self._cv:
            self._count("cli")
            self._count("http", sum(1 for b in blocks if "status" in b))
            if not headered:
                self._count("no_headers")
            for b in headered:
                self.obs[b.get("resource") or scope] = {"limit": b.get("limit"), "remaining": b["remaining"],
                                                        "reset": b.get("reset"), "observed_at": now}
            retry = [b["retry_after"] for b in blocks if "retry_after" in b]
            # Only a 403/429 with an empty quota is a primary limit; any other status with remaining 0 is not.
            exhausted = [b for b in headered if b["remaining"] == 0 and b.get("reset")
                         and b.get("status") in (403, 429)]
            # Ordinary 403/404/422 with quota left and no rate-limit text is a normal error, never a limit.
            too_many = any(b.get("status") == 429 for b in blocks)
            candidate = throttle_text or bool(retry) or bool(exhausted) or too_many
            if rc == 0:
                self.failures.pop(scope, None)
                self.failures.pop("secondary", None)
            if rc == 0 or not candidate:
                self._save()
                return
            if exhausted:
                b = exhausted[-1]
                raise self._cooldown_locked(b.get("resource") or scope, float(b["reset"]) + 1, "primary")
            if retry:
                raise self._cooldown_locked("secondary", now + max(1, retry[-1]), "Retry-After")
            if headered:
                raise self._secondary_locked(now)
        # Throttling without headers: one central probe (bounded), then decide from its answer.
        if self._probe():
            with self._cv:
                obs = self.obs.get(scope) or {}
                if obs.get("remaining") == 0 and obs.get("reset"):
                    raise self._cooldown_locked(scope, float(obs["reset"]) + 1, "primary (probe)")
                if isinstance(obs.get("remaining"), int) and obs["remaining"] > 0 and not throttle_text:
                    return
        with self._cv:
            raise self._secondary_locked(now)

    def _probe(self) -> bool:
        """`gh api rate_limit`: at most one per PROBE_INTERVAL for the whole process. True when it answered."""
        now = self.clock()
        with self._cv:
            if now - self._last_probe < PROBE_INTERVAL:
                return False
            self._last_probe = now
            self._count("cli")
        try:
            with self._slot():
                rc, out, _ = self._exec(["gh", "api", "rate_limit"], None, 60, None)
            data = json.loads(out) if rc == 0 else {}
        except (CommandError, ValueError):
            return False
        resources = data.get("resources") if isinstance(data, dict) else None
        if not isinstance(resources, dict):
            return False
        with self._cv:
            for name in SCOPES:
                entry = resources.get(name)
                if isinstance(entry, dict) and isinstance(entry.get("remaining"), int):
                    self.obs[name] = {"limit": entry.get("limit"), "remaining": entry["remaining"],
                                      "reset": entry.get("reset"), "observed_at": now}
            self._save(force=True)
        return True

    def _secondary_locked(self, now: float) -> RateLimited:
        n = min(SECONDARY_FAILURE_CAP, self.failures.get("secondary", 0) + 1)
        self.failures["secondary"] = n
        delay = min(SECONDARY_MAX, SECONDARY_MIN * 2 ** (n - 1) * (1 + random.random() / 4))
        return self._cooldown_locked("secondary", now + delay, "secondary limit, backoff")

    def _cooldown_locked(self, name: str, until: float, reason: str) -> RateLimited:
        active = self.cooldowns.get(name)
        if active is None or float(active.get("until", 0)) <= self.clock():
            LOG.warning("GitHub %s rate limited (%s); GitHub calls paused until %s", name, reason, _iso(until))
        until = max(until, float(active.get("until", 0)) if active else 0)
        self.cooldowns[name] = {"until": until, "reason": reason}
        self._save(force=True)
        return RateLimited(name, until, reason)

    def _count(self, field: str, n: int = 1):  # caller holds _cv
        hour = int(self.clock() // HOUR)
        project = getattr(self._tls, "project", None) or "(unbound)"
        bucket = self.counters.setdefault(project, {}).setdefault(
            str(hour), {"cli": 0, "http": 0, "no_headers": 0})
        bucket[field] = bucket.get(field, 0) + n  # "points" appears only once GitHub reported a cost

    def _save(self, force: bool = False):  # caller holds _cv; the write happens later in _flush
        now = self.clock()
        hour = int(now // HOUR)
        # Only the current and previous hour are kept, in memory as well as on disk.
        pruned = {}
        for project, buckets in self.counters.items():
            kept = {h: b for h, b in buckets.items() if int(h) >= hour - 1}
            if kept:
                pruned[project] = kept
        self.counters = pruned
        if self._path is None:
            return
        if not force and self._saved_at is not None and now - self._saved_at < PERSIST_INTERVAL:
            return
        self._saved_at = now
        self._dirty = True

    def _flush(self):
        """Write the newest snapshot outside _cv, so no lock is held during fsync/IO."""
        with self._io:
            with self._cv:
                if not self._dirty:
                    return
                self._dirty = False
                snapshot = copy.deepcopy({"saved_at": self.clock(), "resources": self.obs,
                                          "cooldowns": self.cooldowns, "failures": self.failures,
                                          "counters": self.counters})
            try:
                self._write(self._path, snapshot)
            except OSError as exc:
                LOG.warning("Cannot persist GitHub API state: %s", exc)


API = Budget()
