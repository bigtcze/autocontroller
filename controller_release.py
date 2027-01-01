"""Release coordination of one project: when a release is due and which phase runs next."""
from __future__ import annotations

import os
import time

import release_policy as releases
import controller_base
import controller_github

# Release coordinator phases in order; a pass that moves to a higher rank advanced the release (issue #166).
RELEASE_PHASE_RANK = {"create": 0, "prepare": 1, "qualify": 2, "approval": 3, "publish": 4, "verify": 5}


class ReleaseCoordinator:
    """Decides when a release is due and runs its current phase."""

    def __init__(self,state,facts,decision,workflow,ticket,publication):
        self.state=state
        self.facts=facts
        self.decision=decision
        self.workflow=workflow
        self.ticket=ticket
        self.publication=publication

    def release_enabled(self) -> bool:
        # Enabled by default; only an explicit boolean false opts out.
        return self.state.release_cfg.get("enabled", True) is not False

    def release_verify_pass(self, items: list[dict]):
        """Verify-only release pass (no AI). Failures must not stop development: the coordinator stays in verify."""
        try:
            self.release_step(items, ai_allowed=False)
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.state.notice("release-verify", f"release verification failed; development continues ({exc})")

    def release_poll_delay(self, before: str | None) -> int | None:
        """Delay after a release pass that ran, or None for the idle interval (issue #166).

        A pass that advanced the coordinator (a new one counts from create) returns the post-cycle delay, so the
        next deterministic step runs soon. An unchanged phase polls at the CI interval only when the pass recorded a
        genuine CI or publication wait. Every other wait (approval, a blocked gate or decision, a backward move, a
        finished or absent coordinator) uses the idle interval: no fast loop.
        """
        after=self.ticket.release_phase()
        if after is None or after=="prepare":
            return None
        if after==before:
            if self.publication.release_ci_wait:
                return max(30,int(self.state.global_cfg.get("ci_poll_seconds",90)))
            return None
        if RELEASE_PHASE_RANK.get(after,-1)>RELEASE_PHASE_RANK.get(before or "create",-1):
            return int(self.state.global_cfg.get("post_cycle_seconds",15))
        return None

    def release_step(self, items: list[dict], ai_allowed: bool = True):
        """Release coordination. Never runs while a task checkpoint exists (caller guarantees).

        Without a coordinator this decides whether a release is due (design §3 B1-B7). AI runs only
        when the facts changed, the shared quota is clear and `release:0` is not backing off.
        """
        if not self.release_enabled():
            return
        state = self.ticket.load_release_state()
        if isinstance(state.get("coordinator"), dict):
            self.coordinate_release(state, items, ai_allowed)
            return
        baseline, baseline_sha = self.facts.idle_baseline()
        main = controller_github.base_head(self.state.repo,self.state.base_branch)
        if baseline_sha == main:
            return
        ci = controller_github.main_ci_state(self.state.repo, main, self.state.required_workflow)
        if ci != "passed":
            self.state.notice("release-main-ci", f"{self.state.required_workflow} on main {main[:12]} is {ci}; release waits for it to pass", warning=False)
            self.state.activity.note("release_main_ci", detail=f"{self.state.required_workflow} on main is {ci}")
            return
        facts = self.facts.release_facts(baseline, baseline_sha, main, idle=True)
        if facts is None:
            return
        if not facts["unreleased"] and facts["commits_ahead"] <= 0:
            return
        outcome = self.release_decision_for(state, facts, ai_allowed)
        if outcome is None:
            return
        error = releases.gate_decision(outcome, facts)
        if error:
            self.state.notice("release-gate", f"release decision {outcome} rejected by policy gate: {error}")
            self.state.activity.note("release_policy_rejected", detail=f"{outcome}: {error}")
            return
        if outcome == "NO_RELEASE":
            return
        # Cached idle facts may have been superseded by an external release or a changed main. Refresh every
        # decision input before persisting a coordinator; reusing the decision is safe only when its key matches.
        baseline, baseline_sha = self.facts.idle_baseline(fresh=True)
        main = controller_github.base_head(self.state.repo,self.state.base_branch)
        if baseline_sha == main:
            return
        if controller_github.main_ci_state(self.state.repo, main, self.state.required_workflow) != "passed":
            return
        facts = self.facts.release_facts(baseline, baseline_sha, main, fresh=True)
        if facts is None or (not facts["unreleased"] and facts["commits_ahead"] <= 0):
            return
        outcome = self.release_decision_for(state, facts, ai_allowed)
        if outcome is None:
            return
        error = releases.gate_decision(outcome, facts)
        if error:
            self.state.notice("release-gate", f"release decision {outcome} rejected by policy gate: {error}")
            self.state.activity.note("release_policy_rejected", detail=f"{outcome}: {error}")
            return
        if outcome == "NO_RELEASE":
            return
        # Before any coordinator, approval request or tag: the native workflow must be ready.
        if not self.workflow.release_workflow_gate(controller_github.viewer(), main):
            return
        state["coordinator"] = {"number": None, "nonce": os.urandom(16).hex(), "type": outcome,
                                "phase": "create", "baseline": facts["baseline"], "candidate": main,
                                "tag": None, "version_scope": [],
                                "qualification": {"sha": None, "run_id": None, "dispatched_at": None},
                                "request": None}
        self.ticket.save_release_state(state)
        # A coordinator now owns the release: its paths read the baseline, tag and search fresh from here on.
        self.facts.drop_baseline_cache()
        self.coordinate_release(state, items, ai_allowed)

    def release_decision_for(self, state: dict, facts: dict, ai_allowed: bool) -> str | None:
        """Cached decision keyed by facts; one AI call per facts change, persisted before any API write."""
        key = releases.facts_key(facts)
        cached = state.get("decision") or {}
        if isinstance(cached, dict) and cached.get("key") == key and cached.get("outcome") in releases.RELEASE_TYPES:
            return cached["outcome"]
        backoff = float(self.state.retry_map().get("release:0", {}).get("until", 0))
        if not ai_allowed or self.state.quota_blocked() or backoff > time.time() or self.decision.release_ai_pause():
            return None
        try:
            outcome = self.decision.release_decision(facts)
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            # ai_text already recorded any typed quota block; any failure backs off, no replay.
            self.state.retry("release:0", f"release decision call failed: {exc}")
            return None
        if outcome is None:
            self.state.retry("release:0", "release decision reply was malformed")
            return None
        state["decision"] = {"key": key, "outcome": outcome, "facts": facts}
        self.ticket.save_release_state(state)
        return outcome

    def coordinate_release(self, state: dict, items: list[dict], ai_allowed: bool):
        """Advance the single coordinator. Every pass re-reads main and the baseline first."""
        viewer = controller_github.viewer()
        coord = state["coordinator"]
        if coord.get("number") is None or coord.get("phase") == "create":
            self.ticket.ensure_coordinator(state, viewer)
            coord["phase"] = "prepare"
            self.ticket.save_release_state(state)
        main = controller_github.base_head(self.state.repo,self.state.base_branch)
        baseline = self.facts.release_latest()
        base_tag = baseline["tag_name"] if baseline else None
        # M4: a crash after the tag was pushed and the release published leaves a coordinator whose tag is
        # already the baseline. Finish it straight away: no reset, no refreshed decision, no second version.
        tag, candidate = coord.get("tag"), coord.get("candidate")
        if tag and candidate and base_tag == tag and controller_github.tag_target(self.state.repo, tag) == candidate:
            self.publication.release_verify(state, viewer, baseline, main, ai_allowed)
            return
        if base_tag != coord.get("baseline") and base_tag != coord.get("tag"):
            coord["baseline"] = base_tag
            self.ticket.reset_coordinator(coord, phase="prepare", candidate=main)
            coord["tag"], coord["version_scope"] = None, []
        if coord["phase"] in ("prepare", "qualify", "approval", "publish") and main != coord.get("candidate"):
            keep = self.publication.refusal_survives_move(coord, baseline, main)
            self.ticket.reset_coordinator(coord, phase="prepare", candidate=main, keep_refusal=keep)
        # A verifying coordinator is finalising: admitting it would reopen it and regress its Done status. Admission
        # happens here, after any reset out of verify, and before technical refresh so waiting still keeps it admitted.
        if coord["phase"] != "verify":
            self.ticket.admit_coordinator(int(coord["number"]))
        if coord["type"] != "FEATURE" and coord["phase"] != "verify":
            if not self.refresh_technical_type(state, baseline, main, ai_allowed):
                self.ticket.save_release_state(state)
                return
        self.ticket.save_release_state(state)
        handler = {"prepare": self.publication.release_prepare, "qualify": self.publication.release_qualify,
                   "approval": self.publication.release_approval, "publish": self.publication.release_publish,
                   "verify": self.publication.release_verify}.get(coord["phase"])
        if handler is None:
            raise controller_base.ControllerError(f"unknown release coordinator phase {coord['phase']!r}")
        # Publish is gated inside release_publish, after its crash-recovery check (tag already ours -> verify).
        if coord["phase"] in ("prepare", "qualify", "approval") and not self.workflow.release_workflow_gate(viewer, main):
            return
        handler(state, viewer, baseline, main, ai_allowed)

    def refresh_technical_type(self, state: dict, baseline: dict | None, main: str, ai_allowed: bool) -> bool:
        """Technical coordinators follow current facts. FEATURE replaces them; HOTFIX/MAINTENANCE may switch.

        NO_RELEASE keeps the coordinator open and waiting (no Issue writes); a later facts change is re-decided.
        Returns False when the coordinator must wait (notice already emitted).
        """
        coord = state["coordinator"]
        baseline_sha = controller_github.tag_target(self.state.repo, baseline["tag_name"]) if baseline else None
        facts = self.facts.release_facts(baseline, baseline_sha, main, state=state)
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
            self.ticket.reset_coordinator(coord, phase="prepare")
            return True
        if outcome == "NO_RELEASE":
            # Keyed on the decision, with a long period: each distinct decision is noticed once, not hourly.
            self.state.notice(f"release-technical-wait:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} waits: current decision is NO_RELEASE "
                        f"(facts {releases.facts_key(facts)[:12]})",
                        warning=False, period=7 * 24 * 3600)
            self.state.activity.note("release_waiting", detail=f"current decision is NO_RELEASE for {coord['type']}")
            return False
        error = releases.gate_decision(outcome, facts)
        if error:
            # The message is the dedupe key's value: an identical refusal is noticed once a week, not hourly.
            self.state.notice(f"release-technical-gate:{coord['number']}",
                        f"{coord['type']} coordinator waits: current decision {outcome}, gate {error}",
                        warning=False, period=7 * 24 * 3600)
            self.state.activity.note("release_policy_rejected", detail=f"{outcome}: {error}")
            return False
        if outcome != coord["type"]:
            # HOTFIX and MAINTENANCE share the next-patch tag: keep it, and re-run prepare so the Issue body
            # and the qualification/publish state describe the new type.
            coord["type"] = outcome
            self.ticket.reset_coordinator(coord, phase="prepare")
        return True
