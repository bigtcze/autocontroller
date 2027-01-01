"""The release coordinator Issue: discovery, creation, Project admission, holds and stored state."""
from __future__ import annotations

import re

import release_policy as releases
import controller_base
import controller_github


class ReleaseTicket:
    """The coordinator Issue of one release and the release state stored with it."""
    COORDINATOR_MARKER = "<!-- autocontroller-release-coordinator nonce="
    COORDINATOR_TITLE_PREFIX = "Release coordination:"

    def __init__(self,state):
        self.state=state

    def load_release_state(self) -> dict:
        """The release state ``{"coordinator": ..., "decision": ...}`` read from controller.db (empty parts when absent)."""
        state: dict = {}
        coord = self.state.db.load_release(self.state.name)
        if coord is not None:
            state["coordinator"] = coord
        decision = self.state.db.load_decision(self.state.name)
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
        with self.state.db.write() as tx:
            if isinstance(coord, dict):
                tx.save_release(self.state.name, coord)
            else:
                # The file-era state had no coordinator after a finished release; the whole state is written, so this matches.
                tx.finish_release(self.state.name)
            if isinstance(decision, dict):
                tx.set_decision(self.state.name, facts_key=decision["key"], outcome=decision["outcome"],
                                facts=decision["facts"])
            else:
                tx.clear_decision(self.state.name)

    def release_verifying(self) -> bool:
        """True while the coordinator is in the post-tag verify phase (the tag is already pushed)."""
        coord=self.load_release_state().get("coordinator")
        return isinstance(coord,dict) and coord.get("phase")=="verify"

    def release_phase(self) -> str | None:
        """The coordinator's persisted phase, or None when no coordinator exists."""
        coord=self.load_release_state().get("coordinator")
        return coord.get("phase") if isinstance(coord,dict) else None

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
            self.state.notice("release-held", "release waits: " + "; ".join(reasons), warning=False, period=86400)
            # Issue #357: only a release that exists waits on this; without a coordinator nothing is held.
            if self.coordinator_number() is not None:
                self.state.activity.note("release_held", detail="; ".join(reasons))
        return bool(reasons)

    def release_hold_reasons(self, items: list[dict], prs: list[dict], retries: dict) -> list[str]:
        """Why release waits on engineering work, one phrase each. Empty when nothing holds it."""
        coord = self.coordinator_number()
        open_items = {item["number"] for item in items
                      if item["number"] != coord and item["status"].lower() not in controller_github.TERMINAL_PROJECT_STATUSES}
        reasons = [f"project item #{n} is not finished" for n in sorted(open_items)]
        open_renovate = {int(p["number"]) for p in prs if isinstance(p, dict) and releases.renovate_pr(p, self.state.repo)}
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

    def coordinator_body(self, coord: dict, notes: str = "") -> str:
        lines = [f"{self.COORDINATOR_MARKER}{coord['nonce']} -->",
                 f"Autonomous {coord['type']} release coordination. Controller-owned; do not edit.",
                 "", f"- Baseline: {coord.get('baseline') or 'none'}",
                 f"- Candidate commit: `{coord.get('candidate') or 'pending'}`",
                 f"- Tag: `{coord.get('tag') or 'pending'}`"]
        if notes:
            lines += ["", "Release notes preview:", "", notes]
        return "\n".join(lines)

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
        rows = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues?state=open&creator={viewer['login']}&per_page=100")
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
            created = controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues",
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
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.state.repo}/issues/{number}", "-f", f"body={remarked}")
        self.state.notice(f"release-coordinator-remark:{number}",
                    f"adopted release coordinator #{number} and rewrote its marker nonce", warning=False)

    def project_item(self, number: int) -> dict | None:
        return self.state.project.item(number)

    def admit_coordinator_item(self, number: int) -> dict:
        """The coordinator's Project item: added when absent, re-read, and fail closed if it still is not visible."""
        item = self.project_item(number)
        if item is None:
            controller_github.gh_json("project", "item-add", str(self.state.project.number), "--owner", self.state.project.owner,
                    "--url", f"https://github.com/{self.state.repo}/issues/{number}", "--format", "json")
            item = self.project_item(number)
        if item is None:
            raise controller_base.ControllerError(f"coordinator #{number} is not visible in the Project after admission")
        return item

    def admit_coordinator(self, number: int):
        """Reopen a closed coordinator, ensure Project membership, and set In Progress. Never blocker-labelled."""
        if controller_github.issue_state(self.state.repo, number) != "open":
            controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.state.repo}/issues/{number}", "-f", "state=open")
        item = self.admit_coordinator_item(number)
        if item["status"].lower() != "in progress":
            self.state.project.set_status(item, "In Progress")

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

    def close_coordinator_completed(self, number: int) -> bool:
        """Close the coordinator as completed unless it already is; True when GitHub reports it so.

        Only a closed Issue whose state_reason is `completed` is left alone, so a finished coordinator is never reopened
        or rewritten. The PATCH response is the Issue as GitHub stored it, so it is the confirmation.
        """
        def completed(issue: dict) -> bool:
            return str(issue.get("state") or "").lower() == "closed" and issue.get("state_reason") == "completed"
        issue = controller_github.gh_json("api", f"repos/{self.state.repo}/issues/{number}")
        if issue.get("pull_request"):
            raise controller_base.ControllerError(f"{self.state.repo}#{number} is a PR, not Issue")
        if completed(issue):
            return True
        issue = controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.state.repo}/issues/{number}",
                        "-f", "state=closed", "-f", "state_reason=completed")
        return completed(issue)

    def mark_coordinator_done(self, number: int) -> bool:
        """Set the coordinator's Project item to Done and re-read it; True only when the board shows a done status."""
        item = self.admit_coordinator_item(number)
        if item["status"].lower() in controller_github.DONE_PROJECT_STATUSES:
            return True
        self.state.project.set_status(item, "Done")
        confirmed = self.project_item(number)
        return confirmed is not None and confirmed["status"].lower() in controller_github.DONE_PROJECT_STATUSES
