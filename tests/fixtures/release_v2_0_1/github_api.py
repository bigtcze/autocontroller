"""Process-wide GitHub CLI budget: bounded in-flight calls, throttling cooldowns and per-project counters.

Every controller-owned `gh` call goes through `API.run`. Quota facts come from authoritative response headers
(GH_DEBUG=api on stderr), never from counting subprocesses. Only status, rate-limit headers and recognized
throttle signals are kept; raw debug output (request headers, bodies) is never logged or persisted. Stdlib only.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import re
import shlex
import sqlite3
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import storage

LOG = logging.getLogger("autonomous-dev")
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
THROTTLE_TEXT = re.compile(r"RATE_LIMITED|rate limit (?:already )?exceeded|secondary rate limit|abuse detection", re.I)
DEBUG_PREFIXES = ("* ", "> ", "< ")


class CommandError(Exception):
    """A gh invocation could not run (spawn failure, timeout or controller stop)."""


class Stopped(BaseException):
    """The controller is stopping while a call waits for a slot. A control exit, not a failure: it is not an
    Exception, so no `except Exception` turns it into backoff, a retry or a notice."""


class RateLimited(CommandError):
    def __init__(self, scope: str, until: float, reason: str = "", *, dispatched: bool = True):
        super().__init__(f"GitHub {scope} rate limited until {_iso(until)}" + (f" ({reason})" if reason else ""))
        self.scope, self.until, self.reason, self.dispatched = scope, until, reason, dispatched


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


def _graphql_throttle(body: str) -> bool:
    """Inspect only the top-level GraphQL errors array, never arbitrary returned data."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return False
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list):
        return False
    return any(isinstance(error, dict) and (error.get("type") == "RATE_LIMITED" or
               (isinstance(error.get("message"), str) and THROTTLE_TEXT.search(error["message"])) or
               _graphql_rate_limit_extension(error.get("extensions")))
               for error in errors)


def _graphql_rate_limit_extension(extensions: object) -> bool:
    """Only recognize the structured GraphQL error code, not arbitrary response fields."""
    return isinstance(extensions, dict) and extensions.get("code") == "RATE_LIMITED"


def _debug_graphql_throttle(stderr: str) -> bool:
    """Inspect JSON response bodies from traced GraphQL requests; discard the body immediately."""
    graphql = False
    response = False
    body: list[str] = []
    for line in stderr.splitlines():
        if line.startswith("* Request to "):
            if response and _graphql_throttle("\n".join(body)):
                return True
            url = line[len("* Request to "):].split("?", 1)[0].rstrip("/")
            graphql = url.endswith("/graphql")
            response, body = False, []
        elif line.startswith("< HTTP/"):
            response, body = graphql, []
        elif line.startswith("* Request took"):
            if response and _graphql_throttle("\n".join(body)):
                return True
            response, body = False, []
        elif response and not line.startswith(DEBUG_PREFIXES):
            body.append(line)
    return response and _graphql_throttle("\n".join(body))


def parse_debug(stderr: str) -> tuple[list[dict], str]:
    """Extract response headers and CLI error text, excluding HTTP request and response bodies."""
    lines = stderr.splitlines()
    blocks: list[dict] = []
    cur: dict | None = None
    in_trace = False
    in_headers = False
    errors: list[str] = []
    for line in lines:
        if line.startswith("* Request to "):
            cur = {}
            blocks.append(cur)
            in_trace, in_headers = True, False
        elif line.startswith("* Request took"):
            in_trace, in_headers = False, False
        elif in_trace:
            if line.startswith("< HTTP/"):
                in_headers = True
                match = re.match(r"< HTTP/\S+ (\d{3})", line)
                if cur is not None and match:
                    cur["status"] = int(match[1])
            elif in_headers and cur is not None and line.startswith("< ") and line != "<":
                name, _, value = line[2:].partition(":")
                name, value = name.strip().lower(), value.strip()
                if name == "x-ratelimit-resource":
                    cur["resource"] = value.lower()
                elif name in ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "retry-after"):
                    if value.isdigit():
                        key = {"x-ratelimit-limit": "limit", "x-ratelimit-remaining": "remaining",
                               "x-ratelimit-reset": "reset", "retry-after": "retry_after"}[name]
                        cur[key] = int(value)
            elif in_headers and line == "<":
                in_headers = False
            else:
                in_headers = False
        elif line.startswith(DEBUG_PREFIXES):
            continue
        elif line.strip():
            errors.append(line)
    return blocks, "\n".join(errors).strip()


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds")


class Budget:
    def __init__(self, *, clock: Callable[[], float] = time.time,
                 runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> None:
        self.clock = clock
        self._runner = runner  # test seam; None means subprocess.run, looked up at call time
        self._cv = threading.Condition(threading.Lock())
        self._queue: deque[object] = deque()
        self._in_flight = 0
        self._stop: threading.Event | None = None
        self._admission: Callable[[], bool] | None = None
        self._store: storage.Store | None = None
        self._saved_at: float | None = None
        self._dirty = False  # set under _cv by _save; _flush writes outside _cv
        self._io = threading.Lock()  # serialises state-file writes; always taken before _cv, never inside it
        self._last_probe = float("-inf")
        self._tls = threading.local()
        self.obs: dict[str, dict] = {}
        self.cooldowns: dict[str, dict] = {}
        self.failures: dict[str, int] = {}
        self.counters: dict[str, dict] = {}

    def configure(self, store: storage.Store | None, *, stop: threading.Event,
                  admission: Callable[[], bool] | None = None) -> None:
        """Persist budget state in ``store`` (controller.db) and install stop/drain admission checks.

        ``store=None`` keeps the budget in memory only (no persistence, no reads).
        """
        self._stop, self._admission, self._store = stop, admission, store
        if store is None:
            return
        try:
            data = store.load_budget()
            now = self.clock()
            with self._cv:
                self.obs = {k: v for k, v in (data.get("resources") or {}).items() if isinstance(v, dict)}
                self.cooldowns = {k: v for k, v in (data.get("cooldowns") or {}).items()
                                  if isinstance(v, dict) and float(v.get("until", 0)) > now}
                self.failures = {k: int(v) for k, v in (data.get("failures") or {}).items()}
                self.counters = {p: {h: b for h, b in v.items() if str(h).isdigit() and isinstance(b, dict)}
                                 for p, v in (data.get("counters") or {}).items() if isinstance(v, dict)}
        except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
            # Malformed or unreadable budget state is ignored (never trusted); it is a cache, not evidence.
            LOG.warning("Ignoring unreadable GitHub API state in controller.db: %s", exc)

    def bind_project(self, name: str | None) -> None:
        """Attribute this thread's gh invocations to a project (counters only, never a budget partition)."""
        self._tls.project = name

    def add_points(self, points: int) -> None:
        """GraphQL points reported by GitHub (rateLimit.cost) for a controller query."""
        with self._cv:
            self._count("points", int(points))

    def run(self, argv: list[str], *, cwd: Path | None = None, timeout: float = 120,
            env: dict[str, str] | None = None, input: str | None = None) -> tuple[int, str, str]:
        """(rc, stdout, gh error text). Raises RateLimited before a call or on a throttled response."""
        scope = scope_for(argv)
        try:
            self._check_admission()
            self._gate(scope)
            with self._slot():
                self._check_admission()
                self._gate(scope)
                rc, out, raw = self._exec(argv, cwd, timeout, env, input)
                try:
                    blocks, error = parse_debug(raw)
                    graphql_error = ((argv[1:2] == ["api"] and "graphql" in argv[2:] and _graphql_throttle(out))
                                     or _debug_graphql_throttle(raw))
                finally:
                    # Even parse errors must not leave captured debug/request bodies in a traceback.
                    del raw
                throttle, probe = self._observe(scope, rc, error, blocks, graphql_error,
                                                allow_probe=self._reconcilable(argv))
            if throttle:
                # No captured command output should be retained by the raised exception's traceback.
                del out, error
                # Probe only after publishing the conservative cooldown and releasing the original slot.
                if probe:
                    self._flush()  # a slow probe must not delay restart-safe persistence
                if probe and self._probe(force=True):
                    with self._cv:
                        obs = self.obs.get(scope) or {}
                        reset = obs.get("reset")
                        if obs.get("remaining") == 0 and isinstance(reset, (int, float)) and reset > self.clock():
                            primary = self._cooldown_locked(scope, float(reset) + 1, "primary (probe)")
                            if primary.until > throttle.until:
                                throttle = primary
                        for name in (scope, "secondary"):
                            active = self.cooldowns.get(name)
                            if active and float(active.get("until", 0)) > throttle.until:
                                throttle = RateLimited(name, float(active["until"]), str(active.get("reason", "probe")))
                raise throttle
            if probe:
                self._probe()  # telemetry failure never replaces a successful original command
            return rc, out, error
        finally:
            self._flush()

    @contextmanager
    def _slot(self) -> Iterator[None]:
        """A bounded in-flight slot, granted in FIFO order; gives up promptly when the controller stops."""
        ticket = object()
        with self._cv:
            self._queue.append(ticket)
            try:
                while True:
                    self._check_admission()
                    if self._queue[0] is ticket and self._in_flight < MAX_IN_FLIGHT:
                        break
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

    def _exec(self, argv: list[str], cwd: Path | None, timeout: float, env: dict[str, str] | None,
              input: str | None = None) -> tuple[int, str, str]:
        if len(argv) > 1 and argv[1] in DEBUG_SUBCOMMANDS:
            env = {**(os.environ if env is None else env), "GH_DEBUG": "api"}
        run = self._runner or subprocess.run
        try:
            proc = run(argv, cwd=cwd, env=env, text=True, input=input, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CommandError(f"Command failed: {shlex.join(argv)}: {exc}") from exc
        result = proc.returncode, proc.stdout or "", proc.stderr or ""
        del proc
        return result

    def _draining(self) -> bool:
        return self._admission is not None and self._admission()

    def _check_admission(self) -> None:
        if self._stop is not None and self._stop.is_set():
            raise Stopped("controller stopping; GitHub call not started")
        if self._draining():
            raise Stopped("controller draining; GitHub call not started")

    def _gate(self, scope: str) -> None:
        now = self.clock()
        with self._cv:
            active = []
            for name in (scope, "secondary"):
                entry = self.cooldowns.get(name)
                if entry is None:
                    continue
                until = float(entry.get("until", 0))
                if until > now:
                    active.append((until, name, str(entry.get("reason", ""))))
                    continue
                del self.cooldowns[name]
                self._save(force=True)
                LOG.info("GitHub %s rate limit cooldown ended; resuming GitHub calls", name)
            obs = self.obs.get(scope) or {}
            reset = float(obs.get("reset") or 0)
            if obs.get("remaining") == 0 and reset > now:
                active.append((reset + 1, scope, "remaining 0"))
            if active:
                until, name, reason = max(active, key=lambda item: item[0])
                raise RateLimited(name, until, reason, dispatched=False)

    @staticmethod
    def _reconcilable(argv: list[str]) -> bool:
        """Only probe successful API operations, never interactive/auth commands."""
        if len(argv) < 3 or argv[0] != "gh":
            return False
        if argv[1] == "api":
            endpoints = [arg.lstrip("/") for arg in argv[2:] if not arg.startswith("-")]
            return bool(endpoints) and endpoints[0] not in {"user", "app", "installation"}
        if argv[1] == "release":
            return len(argv) > 2 and argv[2] in {"create", "delete", "edit", "upload", "view"}
        return argv[1] in {"project", "pr", "issue", "label"}

    def _observe(self, scope: str, rc: int, error: str, blocks: list[dict[str, Any]], graphql_error: bool,
                 *, count_cli: bool = True, allow_probe: bool = False,
                 count_no_headers: bool = True) -> tuple[RateLimited | None, bool]:
        """Publish observations and any cooldown under the slot; return (throttle, probe needed)."""
        now = self.clock()
        headered = [b for b in blocks if "remaining" in b]
        retry = [b["retry_after"] for b in blocks if "retry_after" in b]
        statuses = [b["status"] for b in blocks if "status" in b]
        status_evidence = any(b.get("status") == 429 or (b.get("status") == 403 and "retry_after" in b)
                              for b in blocks)
        # Some gh subcommands have no debug trace, e.g. release downloads with binary responses.
        canonical_http = rc != 0 and not statuses and bool(re.search(r"\(HTTP 429\)\s*$", error))
        empty_quota = any(b["remaining"] == 0 for b in headered)
        worded = bool(THROTTLE_TEXT.search(error)) and (
            (not statuses and rc != 0) or any(status in (403, 429) for status in statuses)
            or (200 in statuses and empty_quota))
        evidence = graphql_error or worded or status_evidence or canonical_http
        with self._cv:
            if count_cli:
                self._count("cli")
            self._count("http", sum(1 for b in blocks if "status" in b))
            if not headered and count_no_headers:
                self._count("no_headers")
            for b in headered:
                self._record_observation(b.get("resource") or scope, b, now)
            if not evidence:
                if rc == 0 and count_cli:
                    if not any(float(self.cooldowns.get(name, {}).get("until", 0)) > now
                               for name in (scope, "secondary")):
                        self.failures.pop(scope, None)
                        self.failures.pop("secondary", None)
                self._save()
                if (allow_probe and self._store is not None and rc == 0 and self._should_probe() and
                        (not headered or not any("remaining" in block for block in blocks[-1:]))):
                    return None, True
                return None, False
            throttle_blocks = [b for b in blocks if b.get("status") in (403, 429)]
            relevant = throttle_blocks[-1] if throttle_blocks else (blocks[-1] if blocks else {})
            deadlines = []
            for b in headered:
                if b["remaining"] == 0 and b.get("reset", 0) > now and \
                        (b.get("status") == 429 or THROTTLE_TEXT.search(error) or graphql_error):
                    deadlines.append(self._cooldown_locked(b.get("resource") or scope, float(b["reset"]) + 1,
                                                           "primary"))
            if retry and evidence:
                deadlines.append(self._cooldown_locked("secondary", now + max(1, max(retry)), "Retry-After"))
            if not deadlines:
                deadlines.append(self._secondary_locked(now))
            probe = allow_probe and not retry and "remaining" not in relevant
            return max(deadlines, key=lambda exc: exc.until), probe

    def _should_probe(self, *, force: bool = False) -> bool:
        now = self.clock()
        if now - self._last_probe < PROBE_INTERVAL:
            return False
        return force or not any(float(entry.get("until", 0)) > now
                                for entry in self.cooldowns.values())

    def _probe(self, *, force: bool = False) -> bool:
        """`gh api rate_limit` under a GitHub slot; true when quota facts were reconciled."""
        now = self.clock()
        with self._cv:
            if not self._should_probe(force=force):
                return False
            self._last_probe = now
        try:
            with self._slot():
                self._check_admission()
                self._count_probe_cli()
                rc, out, raw = self._exec(["gh", "api", "rate_limit"], None, 60, None)
                blocks, error = parse_debug(raw)
                del raw
                throttle, _ = self._observe("core", rc, error, blocks, False, count_cli=False,
                                            count_no_headers=False)
                data = json.loads(out) if rc == 0 else {}
                del out
                resources = data.get("resources") if isinstance(data, dict) else None
                with self._cv:
                    if isinstance(resources, dict):
                        for name in SCOPES:
                            entry = resources.get(name)
                            if isinstance(entry, dict) and isinstance(entry.get("remaining"), int):
                                self._record_observation(name, entry, self.clock())
                    self._save(force=True)
            return isinstance(resources, dict) or throttle is not None
        except (CommandError, ValueError, Stopped):
            return False

    def _record_observation(self, name: str, entry: dict[str, Any], observed_at: float) -> None:
        """Keep the newest window, never erasing known exhaustion within an active window."""
        reset = entry.get("reset")
        previous = self.obs.get(name)
        prev_reset = previous.get("reset") if isinstance(previous, dict) else None
        prev_zero_active = (isinstance(previous, dict) and previous.get("remaining") == 0
                            and isinstance(prev_reset, (int, float)) and prev_reset > observed_at)
        if isinstance(prev_reset, (int, float)):
            if isinstance(reset, (int, float)) and reset < prev_reset:
                return
            if prev_zero_active and (not isinstance(reset, (int, float))
                                     or reset == prev_reset and entry["remaining"] > 0):
                return
        self.obs[name] = {"limit": entry.get("limit"), "remaining": entry["remaining"],
                          "reset": reset, "observed_at": observed_at}
        if entry["remaining"] == 0:
            self._save(force=True)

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

    def _count_probe_cli(self) -> None:
        with self._cv:
            self._count("cli")

    def _count(self, field: str, n: int = 1) -> None:  # caller holds _cv
        hour = int(self.clock() // HOUR)
        project = getattr(self._tls, "project", None) or "(unbound)"
        bucket = self.counters.setdefault(project, {}).setdefault(
            str(hour), {"cli": 0, "http": 0, "no_headers": 0})
        bucket[field] = bucket.get(field, 0) + n  # "points" appears only once GitHub reported a cost

    def _save(self, force: bool = False) -> None:  # caller holds _cv; the write happens later in _flush
        now = self.clock()
        hour = int(now // HOUR)
        # Only the current and previous hour are kept, in memory as well as on disk.
        pruned = {}
        for project, buckets in self.counters.items():
            kept = {h: b for h, b in buckets.items() if int(h) >= hour - 1}
            if kept:
                pruned[project] = kept
        self.counters = pruned
        if self._store is None:
            return
        if not force and self._saved_at is not None and now - self._saved_at < PERSIST_INTERVAL:
            return
        self._saved_at = now
        self._dirty = True

    def _flush(self) -> None:
        """Write the newest snapshot outside _cv, so no lock is held during fsync/IO."""
        with self._io:
            with self._cv:
                # _dirty is set only by _save, which runs only with a store (see _save). A store is never cleared
                # back to None after configure(store), so the store read here is the one _save saw.
                store = self._store
                if not self._dirty or store is None:
                    return
                self._dirty = False
                snapshot = copy.deepcopy({"saved_at": self.clock(), "resources": self.obs,
                                          "cooldowns": self.cooldowns, "failures": self.failures,
                                          "counters": self.counters})
            try:
                with store.write() as tx:
                    tx.save_budget(snapshot)
            except (storage.StorageError, sqlite3.Error, ValueError, OSError) as exc:
                # The budget is advisory: a failed write is warned about and never raised. The next _save marks it dirty again.
                LOG.warning("Cannot persist GitHub API state: %s", exc)


API = Budget()
