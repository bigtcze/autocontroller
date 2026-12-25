"""Recovery budget of one owned task: progress evidence, attempt count and fresh-root requests."""
from __future__ import annotations

import hashlib

import controller_base
import controller_github


class RecoveryBudget:
    """The recovery record of the owned task: attempts without progress, and when a fresh root is due."""
    # Same-root recovery budget (issue #92). The record lives in controller.db, so it survives restarts.
    RECOVERY_FRESH_AFTER = 2

    def __init__(self,state,checkout):
        self.state=state
        self.checkout=checkout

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
            checkpoint = self.state.load_checkpoint()
            if not checkpoint:
                # Every wrapper execution is owned by the project's unfinished task (the marker needs one), so this is
                # reached only when that task finished concurrently. Nothing to retire: skip, as the flag-file path did.
                controller_base.LOG.warning("%s: fresh-root request (%s) skipped: no owned task", self.state.name, reason)
                return False
            record = {"task": f"{checkpoint.get('kind')}:{checkpoint.get('number')}",
                      "phase": checkpoint.get("phase"), "evidence": {"head": None, "status": None}, "count": 0}
        with self.state.db.write() as tx:
            tx.set_recovery(self.state.name, {**record, "fresh_root_due": reason})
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
        head = self.checkout.checkout_head()
        try:
            status = controller_github.command(["git", "-C", str(self.state.directory), "status", "--porcelain=v1"])
        except controller_base.ControllerError:
            return None
        if head is None:
            return None
        return {"head": head, "status": hashlib.sha256(status.encode("utf-8")).hexdigest()}

    def recovery_record(self) -> dict | None:
        return self.state.db.load_recovery(self.state.name)

    def set_recovery_record(self, record: dict | None):
        with self.state.db.write() as tx:
            tx.set_recovery(self.state.name, record)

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
        reason = str(self.state.retry_map().get(f"{kind}:{number}", {}).get("reason") or "").strip()[:250]
        return ("Recovery context: the previous OpenCode root for this task made no verified progress after "
                f"{count} recovery attempts" + (f"; last retry reason: {reason}" if reason else "")
                + ". Pursue an alternative authorized approach and verify the phase evidence before finishing.\n\n")
