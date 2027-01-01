"""What the running worker is doing and what holds it, published for status (issue #357).

The worker collects the items of its current pass in memory and replaces the project's ephemeral record
state/projects/<name>/activity.json at the end of every pass and before each long step. The record is not controller.db
state: the scheduler never reads it, nothing migrates it, and a failed write only logs. Readers (project_activity)
trust it only while the pid and process start ticks it names are the live controller process, so a stop or restart
makes it stale without any cleanup.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from typing import Callable

import controller_activation
import controller_base

FILE = "activity.json"
SCHEMA = 1
TEXT_LIMIT = 200

# The closed set of codes the web view maps. Every code is listed here even when only some workers emit it yet.
ACTIVE_CODES = frozenset(
    {
        "idle",
        "selecting",
        "renovate_agent",
        "renovate_pr_checks",
        "renovate_merge",
        "renovate_merge_blocked",
        "renovate_main_ci",
        "task_implementation",
        "task_delegated",
        "task_oracle_review",
        "task_local_tests",
        "task_ci_assessment",
        "task_repair",
        "task_pr_checks",
        "task_merge",
        "task_merge_blocked",
        "task_postmerge",
    }
)
BACKGROUND_CODES = frozenset(
    {
        "renovate_ci_hold",
        "awaiting_input",
        "backlog_unchanged",
        "deferred_external",
        "worker_backoff",
        "github_rate_limit",
        "ai_unavailable",
        "competing_service",
        "legacy_checkpoint",
        "bootstrap_blocked",
        "draining",
        "task_retry",
        # Release waits: what holds the coordinator. Background: the release phases themselves are unchanged.
        "release_held",
        "release_main_ci",
        "release_qualify_pending",
        "release_qualify_failed",
        "release_approval",
        "release_tag_collision",
        "release_policy_rejected",
        "release_retry",
        "release_workflow_failed",
        "release_waiting",
        "standard_held",
    }
)
CODES = ACTIVE_CODES | BACKGROUND_CODES


class Activity:
    """The activity record of one project worker. Owned by the worker thread; only the pass it runs writes it."""

    def __init__(self, state):
        self.state = state
        self.path = state.pdir / FILE
        self._items: list[dict] = []
        self._published: dict[
            tuple, float
        ] = {}  # (code, kind, number) -> since, from the last record this process wrote

    def begin(self) -> None:
        """Forget the items of the previous pass. Nothing is written until publish."""
        self._items = []

    def note(
        self,
        code: str,
        *,
        kind: str | None = None,
        number: int | None = None,
        title: str | None = None,
        url: str | None = None,
        until: float | None = None,
        detail: str | None = None,
    ) -> None:
        """Record one item of the current pass. The background flag follows from the code.

        ``detail`` carries the reasons of a wait (for example, which open work holds a release). It is raw text: readers
        scrub it before it is shown. Failure text is never recorded as an exception string; a caller passes the reason.
        """
        if code not in CODES:
            raise ValueError(f"unknown activity code {code!r}")
        self._items.append(
            {
                "code": code,
                "background": code in BACKGROUND_CODES,
                "kind": kind,
                "number": int(number) if number else None,
                "title": _text(title),
                "url": _text(url),
                "until": until,
                "detail": _text(detail, 1000),
            }
        )

    def publish(self) -> None:
        """Replace the record with the current items. ``since`` is kept while code, kind and number are unchanged."""
        now = time.time()
        items, published = [], {}
        for item in self._items:
            key = (item["code"], item["kind"], item["number"])
            since = self._published.get(key, now)
            published[key] = since
            items.append({**item, "since": since})
        self._published = published
        try:
            controller_base.json_atomic(
                self.path,
                {
                    "schema": SCHEMA,
                    "pid": os.getpid(),
                    "started": controller_activation.process_start_ticks(os.getpid()),
                    "items": items,
                },
            )
        except (OSError, controller_base.ControllerError) as exc:
            # The record is monitoring only: a failed write never changes scheduling or recovery.
            controller_base.LOG.warning("%s: activity record not written: %s", self.state.name, str(exc)[:200])

    @contextmanager
    def step(self, code: str, **fields):
        """A long step of the pass (agent run, selection): its item is noted, published before the step runs, and
        dropped again when the step returns or raises, so the record never describes a finished step as current.
        The step's own outcome is not changed: exceptions propagate after the item is dropped and the record published."""
        self.note(code, **fields)
        self.publish()
        try:
            yield
        finally:
            self._items = [
                item
                for item in self._items
                if item["code"] != code
                or item.get("kind") != fields.get("kind")
                or item.get("number") != (int(fields["number"]) if fields.get("number") else None)
            ]
            self.publish()

    def run_pass(self, work: Callable[[], float | None]):
        """Run one pass with its own items; publish the result when the pass returns or fails."""
        self.begin()
        try:
            return work()
        finally:
            self.publish()

    def has_item_starting(self, prefix: str) -> bool:
        """Whether this pass has noted an item whose code starts with ``prefix``."""
        return any(item["code"].startswith(prefix) for item in self._items)

    def show(self, code: str, **fields) -> None:
        """Replace the whole record with one item: for waits that happen outside a pass (drain, worker backoff)."""
        self.begin()
        self.note(code, **fields)
        self.publish()


def _text(value, limit: int = TEXT_LIMIT) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:limit] if text else None
