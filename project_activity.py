"""The one activity view of a project: what it works on now and what holds it (issue #357).

Read-only. Inputs: the project's ephemeral activity record (controller_activity, trusted only while its pid and start
ticks are the live controller process), controller.db facts (checkpoint, retries, backoff, quota, cooldowns, blockers)
and the drain request. It never writes, migrates or calls GitHub, and it never raises on an older readable schema: a
missing or unreadable source is simply absent, and a view with no trustworthy source is `unknown`.

Evidence: 'session' when the runtime confirms the owned task's session (passed in by the caller, read only by GET
projects), 'worker' when the live activity record names the work, 'state' when only the checkpoint or controller.db
facts do.

Precedence: an owned checkpoint decides the work; a live record item only describes the work when its kind and number
match that checkpoint. Background waits never replace active work; with no active work the primary code is the most
specific wait, and only a pass that noted idle (or a record with no active item and no wait) is idle.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import controller_activation
import controller_activity

# Most specific first: the primary code with no active work is the first wait that applies.
WAIT_ORDER = (
    "draining",
    "bootstrap_blocked",
    "competing_service",
    "legacy_checkpoint",
    "github_rate_limit",
    "worker_backoff",
    "ai_unavailable",
    "renovate_ci_hold",
    "release_qualify_failed",
    "release_approval",
    "release_tag_collision",
    "release_policy_rejected",
    "release_main_ci",
    "release_qualify_pending",
    "release_workflow_failed",
    "release_waiting",
    "release_retry",
    "backlog_unchanged",
    "release_held",
    "standard_held",
    "deferred_external",
    "task_retry",
    "awaiting_input",
)

# Checkpoint phase -> code, for an Issue task and for a Renovate PR. A Renovate PR never gets a task_* code.
_TASK_PHASE_CODES = {
    "code": "task_implementation",
    "ci": "task_pr_checks",
    "merge": "task_merge",
    "postmerge": "task_postmerge",
    "repair": "task_repair",
}
_RENOVATE_PHASE_CODES = {
    "code": "renovate_agent",
    "ci": "renovate_pr_checks",
    "merge": "renovate_merge",
    "postmerge": "renovate_main_ci",
    "repair": "renovate_agent",
}
# Phases whose AI work an unavailable AI call holds: the owned task's agent work and the selection (which has no
# Issue yet, so its checkpoint is selecting until an AI pause names the wait).
_AGENT_PHASES = ("code", "repair", "selection")


def _iso(value) -> str | None:
    """A Unix time as ISO-8601 UTC, or None when absent or not a finite number."""
    try:
        seconds = float(value)
        if seconds <= 0 or seconds != seconds or seconds == float("inf"):
            return None
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


_FALLBACK_SECRET = re.compile(r"(?i)(://[^/\s:@]*:)[^@\s]+(@)|((?:token|key|secret|password|auth)[=:]\s*)\S+")


def _fallback_scrub(text: str) -> str:
    """Redaction used when the caller passes no scrub: URL userinfo and credential-shaped key=value pairs are removed.

    The real caller (management.projects) always passes the runtime's scrub; this only fails closed when it does not.
    """
    return _FALLBACK_SECRET.sub(
        lambda m: (m.group(1) + "********" + m.group(2)) if m.group(1) else (m.group(3) + "********"), text
    )


def _text(value, scrub=None, limit: int = 200) -> str | None:
    """Free text as shown: scrubbed first (recorded failure text can carry credentials), then cut."""
    if not isinstance(value, str) or not value:
        return None
    clean = (scrub or _fallback_scrub)(value)
    return clean[:limit] if isinstance(clean, str) and clean else None


def _work(kind, number, title, url, scrub=None) -> dict | None:
    """A work target. A Renovate PR is never an Issue, and a selection or Renovate title is never an Issue number."""
    if kind not in ("issue", "renovate"):
        return None
    if kind == "issue" and not number:
        number = None  # Issue #0 never shown
    return {
        "kind": kind,
        "number": int(number) if number else None,
        "title": _text(title, scrub),
        "url": _text(url, scrub, 500),
    }


def live_record(state_dir: Path, name: str) -> dict | None:
    """The project's activity record when its pid and start ticks are the live controller process; else None.

    A record from a stopped or restarted worker is stale and ignored. Unreadable or malformed records are ignored too.
    """
    path = state_dir / "projects" / name / controller_activity.FILE
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != controller_activity.SCHEMA:
        return None
    pid, started = doc.get("pid"), doc.get("started")
    if not isinstance(pid, int) or not isinstance(started, int):
        return None
    if controller_activation.process_start_ticks(pid) != started:
        return None  # the pid is gone, or reused by another process: the record belongs to a dead worker
    items = doc.get("items")
    if not isinstance(items, list):
        return None
    return {
        "items": [
            item
            for item in items
            if isinstance(item, dict)
            and isinstance(item.get("code"), str)
            and item["code"] in controller_activity.CODES
        ]
    }


def _expired(until, now: float) -> bool:
    """True when a recorded deadline exists and has passed. An item with no deadline never expires here."""
    try:
        return until is not None and float(until) <= now
    except (TypeError, ValueError, OverflowError):
        return False


def _blocker(
    code, kind=None, number=None, title=None, url=None, since=None, until=None, reason=None, source="state"
) -> dict:
    """One wait as shown. since/until are kept as Unix seconds internally (None when unknown) and formatted once, in
    _shown, so a primary result never re-parses an ISO string. Link and title survive even for a release wait (no kind).

    ``source`` is 'worker' when the live activity record names the wait, 'state' when only controller.db facts do. It
    is internal: _shown removes it from the output."""
    work = _work(kind, number, title, url)
    return {
        "code": code,
        "kind": work["kind"] if work else None,
        "number": work["number"] if work else None,
        "title": work["title"] if work else _text(title),
        "url": work["url"] if work else _text(url, None, 500),
        "since": since,
        "until": until,
        "reason": reason,
        "source": source,
    }


def _shown(blocker: dict) -> dict:
    """A blocker with ISO-8601 times and no internal fields, for the output."""
    shown = {k: v for k, v in blocker.items() if k != "source"}
    return {**shown, "since": _iso(blocker["since"]), "until": _iso(blocker["until"])}


def _record_blockers(record: dict, now: float, scrub) -> list[dict]:
    """Background items the live record names that have not expired. Title, URL and reason text are scrubbed."""
    out = []
    for item in record["items"]:
        if not item.get("background") or _expired(item.get("until"), now):
            continue
        out.append(
            _blocker(
                item["code"],
                item.get("kind"),
                item.get("number"),
                _text(item.get("title"), scrub),
                _text(item.get("url"), scrub, 500),
                item.get("since"),
                item.get("until"),
                _text(item.get("detail"), scrub, 1000),
                source="worker",
            )
        )
    return out


def _fact_blockers(views: dict, now: float, scrub) -> list[dict]:
    """Background waits from controller.db facts and the drain request. No start time is invented: unknown is None."""
    out: list[dict] = []
    backoff = views.get("backoff") or {}
    if float(backoff.get("until") or 0) > now:
        out.append(_blocker("worker_backoff", until=backoff.get("until"), reason=_text(backoff.get("reason"), scrub)))
    if views.get("quota_blocked"):
        out.append(_blocker("ai_unavailable", reason="AI availability block"))
    live = [
        (resource, entry)
        for resource, entry in sorted((views.get("cooldowns") or {}).items())
        if isinstance(entry, dict) and float(entry.get("until") or 0) > now
    ]
    if live:
        # Several cooldowns show the latest end, so the wait is not reported as over before the last one lifts.
        latest = max(live, key=lambda pair: float(pair[1]["until"]))
        reasons = "; ".join(
            f"{_text(resource, scrub) or 'github'}: {_text(entry.get('reason'), scrub) or 'rate limit'}"
            for resource, entry in live
        )
        out.append(_blocker("github_rate_limit", until=latest[1]["until"], reason=reasons))
    for key, entry in sorted((views.get("retries") or {}).items()):
        if not isinstance(entry, dict) or float(entry.get("until") or 0) <= now:
            continue
        kind, _, number = key.partition(":")
        reason = _text(entry.get("reason"), scrub)
        if key == "release:0":
            out.append(_blocker("release_retry", until=entry["until"], reason=reason))
        elif key == "selection:0":
            # A future selection retry: the selection is waiting, and no Issue is named (never Issue #0).
            out.append(_blocker("task_retry", until=entry["until"], reason=reason))
        elif entry.get("deferred"):
            out.append(
                _blocker(
                    "deferred_external",
                    kind=kind if kind in ("issue", "renovate") else None,
                    number=int(number) if number.isdigit() else None,
                    until=entry["until"],
                    reason=reason,
                )
            )
        elif kind in ("issue", "renovate") and number.isdigit():
            # A future retry of a task or PR (selection:0 has no number and is not a task wait).
            out.append(_blocker("task_retry", kind=kind, number=int(number), until=entry["until"], reason=reason))
    for number, row in sorted((views.get("blockers") or {}).items()):
        if isinstance(row, dict) and row.get("awaiting"):
            out.append(
                _blocker(
                    "awaiting_input",
                    kind="issue",
                    number=int(number) if str(number).isdigit() else None,
                    reason=_text(row.get("blocker"), scrub),
                )
            )
    held = _release_held(views)
    if held is not None:
        out.append(held)
    if views.get("drain"):
        out.append(_blocker("draining", reason="drain requested; no new work"))
    return out


def _release_held(views: dict) -> dict | None:
    """An open release is held while a task is owned: the worker's pass ends in that task and never reaches release
    coordination. The post-tag verify phase goes on regardless, so it is not held."""
    release, checkpoint = views.get("release") or {}, views.get("checkpoint") or {}
    if not release or not checkpoint or release.get("phase") == "verify":
        return None
    kind, number = checkpoint.get("kind"), _int(checkpoint.get("number"))
    what = {"issue": f"issue #{number}", "renovate": f"renovate PR #{number}"}.get(kind, "work selection")
    return _blocker("release_held", reason=f"unfinished {what}")


def _unique(items: list[dict]) -> list[dict]:
    """One entry per (code, kind, number). A controller.db fact and a record item for the same wait are merged: the
    record's own fields win, and any field it lacks (reason, until, title, url) is filled from the fact."""
    merged: dict[tuple, dict] = {}
    for item in items:
        key = (item["code"], item["kind"], item["number"])
        if key not in merged:
            merged[key] = dict(item)
            continue
        for field, value in item.items():
            if merged[key].get(field) is None and value is not None:
                merged[key][field] = value
    return list(merged.values())


def _blockers(views: dict, now: float, scrub) -> list[dict]:
    """Every background wait of the project: the live record first, then the controller.db facts."""
    record = views.get("record") or {"items": []}
    out = _record_blockers(record, now, scrub) + _fact_blockers(views, now, scrub)
    return _unique(out)


def _work_item(views: dict) -> dict | None:
    """The live record's first active item that describes the owned task (or any work when none is owned).

    With an owned checkpoint, an item for another kind or number does not describe this task and is ignored.
    A record `idle` never overrides an owned checkpoint.
    """
    checkpoint = views.get("checkpoint") or {}
    record = views.get("record") or {"items": []}
    for item in record["items"]:
        if item.get("background") or item.get("code") == "idle":
            continue
        if checkpoint and checkpoint.get("kind") != "selection":
            if (item.get("kind"), item.get("number")) != (checkpoint.get("kind"), _int(checkpoint.get("number"))):
                continue
        return item
    return None


def _int(value) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _checkpoint_code(checkpoint: dict) -> tuple[str, dict | None]:
    """The code and work for an owned checkpoint (evidence 'state'). A Renovate PR never gets a task_* code."""
    kind, phase = checkpoint.get("kind"), checkpoint.get("phase")
    if kind == "selection":
        return "selecting", None  # a selection has no Issue number yet: never Issue #0
    if kind == "renovate":
        return _RENOVATE_PHASE_CODES.get(phase, "renovate_agent"), _work(
            kind, checkpoint.get("number"), None, checkpoint.get("url")
        )
    work = _work(kind, checkpoint.get("number"), None, checkpoint.get("url"))
    if phase == "code" and checkpoint.get("ci_assessing"):
        return "task_ci_assessment", work  # the code phase after a CI wait is the CI assessment, not implementation
    return _TASK_PHASE_CODES.get(phase, "task_implementation"), work


def _wait_from(blockers: list[dict]) -> dict | None:
    """The most specific background wait with no active work, by WAIT_ORDER."""
    for code in WAIT_ORDER:
        for blocker in blockers:
            if blocker["code"] == code:
                return blocker
    return None


def project_activity(views: dict, *, now: float | None = None) -> dict:
    """The activity view of one project. ``views``: record, checkpoint, retries, backoff, quota_blocked, cooldowns,
    blockers, drain, release, scrub (all optional; a missing key is an absent source).

    Returns {code, evidence, work, since, until, reason, session_id, blockers}. session_id is set only when the runtime
    confirmed the owned task's session (evidence 'session'); otherwise it is None.
    """
    now = time.time() if now is None else now
    scrub = views.get("scrub")
    blockers = _blockers(views, now, scrub)
    checkpoint = views.get("checkpoint") or {}
    owned = bool(checkpoint)

    def result(code, evidence, work, since=None, until=None, reason=None):
        """The primary view. since/until are Unix seconds (or None) and are formatted here, once."""
        return {
            "code": code,
            "evidence": evidence,
            "work": work,
            "since": _iso(since),
            "until": _iso(until),
            "reason": reason,
            "session_id": None,
            "blockers": [_shown(b) for b in blockers],
        }

    verdict = views.get("session")
    session_owned = owned and views.get("marker") and verdict is not None
    if session_owned and checkpoint.get("kind") == "issue":
        # A confirmed verdict refines the worker's agent item too (the worker records task_implementation for
        # the whole agent run). The verdict code wins when it has one; otherwise the phase or the worker item stands.
        record_item = _work_item(views)
        code = verdict.code or (record_item["code"] if record_item is not None else _checkpoint_code(checkpoint)[0])
        work = _checkpoint_code(checkpoint)[1]
        if record_item is not None and record_item.get("kind") == "issue" and not verdict.code:
            work = (
                _work(
                    record_item.get("kind"),
                    record_item.get("number"),
                    _text(record_item.get("title"), scrub),
                    _text(record_item.get("url"), scrub, 500),
                )
                or work
            )
        # The start is known only while the code is the one the worker noted; a refined code has no recorded start.
        since = record_item.get("since") if record_item is not None and record_item["code"] == code else None
        session_result = result(code, "session", work, since, reason=verdict.reason)
        session_result["session_id"] = verdict.session_id
        return session_result
    active = _work_item(views)
    if active is not None:
        work = _work(
            active.get("kind"),
            active.get("number"),
            _text(active.get("title"), scrub),
            _text(active.get("url"), scrub, 500),
        )
        if session_owned:
            # Renovate and selection keep their code and take session evidence: the runtime confirmed the session.
            session_result = result(
                active["code"], "session", work, active.get("since"), active.get("until"), verdict.reason
            )
            session_result["session_id"] = verdict.session_id
            return session_result
        return result(active["code"], "worker", work, active.get("since"), active.get("until"))
    if owned:
        code, work = _checkpoint_code(checkpoint)
        if session_owned:
            # A confirmed session is the runtime's own evidence that the task runs: it is checked before any wait.
            session_result = result(code, "session", work, reason=verdict.reason)
            session_result["session_id"] = verdict.session_id
            return session_result
        # A future retry or an AI block on an owned task is the primary code: the task is waiting, not implementing.
        task_wait = _owned_wait(blockers, checkpoint)
        if task_wait is not None:
            return result(
                task_wait["code"],
                task_wait["source"],
                work or _wait_work(task_wait),
                None,
                task_wait["until"],
                task_wait["reason"],
            )
        return result(code, "state", work)
    wait = _wait_from(blockers)
    if wait is not None:
        # A wait the live record names is worker evidence (a Renovate CI hold has no checkpoint); facts are state.
        return result(wait["code"], wait["source"], _wait_work(wait), wait["since"], wait["until"], wait["reason"])
    # Idle only when the worker itself noted it (its own pass observed an empty backlog). Anything else is unknown.
    if any(item.get("code") == "idle" for item in (views.get("record") or {"items": []})["items"]):
        return result("idle", "worker", None)
    return result("unknown", "state", None)


# Waits that hold an owned task whatever its identity, while nothing runs it (no active item, no confirmed session).
_OWNED_WAITS = frozenset({"draining", "competing_service", "legacy_checkpoint", "worker_backoff"})
# Waits about one task or PR: they hold the owned checkpoint only when kind and number match it.
_IDENTIFIED_WAITS = frozenset({"task_retry", "deferred_external", "standard_held", "bootstrap_blocked"})


def _holds_owned(blocker: dict, checkpoint: dict) -> bool:
    """Whether one wait holds the owned checkpoint's task. A task-identified wait holds only its own task: a selection
    retry has no kind and holds only a selection checkpoint. A rate limit holds the task only when the worker recorded
    it."""
    code = blocker["code"]
    if code in _OWNED_WAITS:
        return True
    if code == "github_rate_limit":
        return blocker["source"] == "worker"
    if code in _IDENTIFIED_WAITS:
        if checkpoint.get("kind") == "selection":
            return code == "task_retry" and blocker["kind"] is None
        return (blocker["kind"], blocker["number"]) == (checkpoint.get("kind"), _int(checkpoint.get("number")))
    if code == "ai_unavailable":
        return checkpoint.get("phase") in _AGENT_PHASES
    return False


def _owned_wait(blockers: list[dict], checkpoint: dict) -> dict | None:
    """The most specific wait (WAIT_ORDER) that holds the owned task, or None. A pending marker alone never suppresses
    a wait: only a live active record item or a confirmed session verdict does (checked by the caller)."""
    for code in WAIT_ORDER:
        for blocker in blockers:
            if blocker["code"] == code and _holds_owned(blocker, checkpoint):
                return blocker
    return None


def _wait_work(blocker: dict) -> dict | None:
    """The work a wait names (a task retry or an awaiting Issue); None when the wait is not about a task."""
    if blocker.get("kind") is None:
        return None
    return {"kind": blocker["kind"], "number": blocker["number"], "title": blocker["title"], "url": blocker["url"]}
