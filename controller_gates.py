"""Evidence gates of one owned pull request: code, review, clarification, Renovate and CI waiting."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

import agent_roles
import release_policy as releases
import controller_base
import controller_github
import controller_protocol

# A PR check wait longer than this is diagnosed by one code pass; it is a diagnostic interval, never a deadline.
CI_WAIT_ASSESS_SECONDS = 3600

CI_WAIT_FINDINGS_CAP = 1500

# Outcome of an AI-free Renovate merge task given back to selection before any agent ran on it (issue #230).
RENOVATE_REQUEUED = "renovate-requeued"

# Renovate's own configuration PRs (onboarding, config migration) are not dependency updates.
RENOVATE_CONFIG_BRANCHES = ("configure", "migrate-config")
# Renovate's time gate (stability days): a pending check that waits for days, not for CI.
RENOVATE_STABILITY_CHECK = "renovate/stability-days"


class Gates:
    """Checks of code and review evidence on the owned pull request, and the route each result takes."""

    def __init__(self,state,checkout):
        self.state=state
        self.checkout=checkout
        # Why the current pass rejected the phase result; set by code_evidence_complete (issue #256).
        self.phase_rejection=""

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
        branch,dirty=self.checkout.checkout_state()
        problems=self.checkout.checkout_problems(branch,dirty,str((observed or {}).get("repository_problem") or ""))
        if branch and self.checkout.unpushed_work():
            problems.append(self.checkout.push_problem(branch))
        if not pr or pr.get("state")!="open":
            problems.append("no open linked PR exists for this phase")
        elif pr.get("draft"):
            problems.append(f"PR #{pr.get('number')} is still a draft; complete the independent `oracle` review, then the "
                            "required local verification, then mark it ready")
        if not problems:
            head=str((pr.get("head") or {}).get("sha") or "")
            evidence,reason,_clarify=self.review_evidence(kind,number,head)
            if evidence and evidence.get("outcome")=="approve":
                return True
            if evidence:
                reason=(f"oracle session {evidence.get('session')} requested changes for PR head {head[:12]}; "
                        "address its findings, then run a NEW review turn of the corrected tree")
            problems.append(f"independent `oracle` review evidence was not accepted: {reason}")
        # One bounded line. A reason may quote a file name that is not valid UTF-8 (a lone surrogate).
        self.phase_rejection=" ".join("; ".join(problems).split())[:1500].encode("utf-8","replace").decode()
        return False

    def related_pr(self, kind: str, number: int, checkpoint: dict) -> dict | None:
        # After discovery, lock the quality gate to the exact PR (including
        # additional post-merge repair PRs), not whichever PR appears newest.
        # "repair" pins the already-merged failing PR (pr_number) so a reopened
        # Issue's historical merge is not mistaken for a missing linkage.
        if checkpoint.get("phase") in ("repair", "ci", "merge", "postmerge") and checkpoint.get("pr_number"):
            return controller_github.pr_data(self.state.repo, int(checkpoint["pr_number"]))
        # A red-main repair must stay on its repair PR in every phase; the
        # original Issue linkage points at the already-merged, failing PR.
        if checkpoint.get("repairing") and checkpoint.get("pr_number"):
            return controller_github.pr_data(self.state.repo, int(checkpoint["pr_number"]))
        if kind == "renovate":
            return controller_github.pr_data(self.state.repo, number)
        # A repair PR may supersede an earlier one; always use live linkage.
        linked = controller_github.linked_issue_pr(self.state.repo, number)
        return controller_github.pr_data(self.state.repo, int(linked["number"])) if linked else None

    def verified_repair_pr(self, number: int, checkpoint: dict, pr: dict | None) -> bool:
        """Identity of a repairing Renovate checkpoint: `pr` is the agent-authored repair PR, not the bot PR.

        The original Renovate PR must be a verified bot PR that is merged; the pinned repair PR must be a
        distinct, same-repository PR with the checkpoint's number.
        """
        if not pr or not checkpoint.get("pr_number"):
            return False
        original = controller_github.pr_data(self.state.repo, number)
        if not (controller_github.is_renovate(original, self.state.repo) and original.get("merged_at")):
            return False
        return (int(pr.get("number") or 0) == int(checkpoint["pr_number"]) and int(checkpoint["pr_number"]) != number
                and releases.same_repository_pr(pr, self.state.repo))

    @staticmethod
    def prior_review_note(checkpoint: dict) -> str:
        """Reference to the stored approve (read before its evidence is popped) for incremental re-review."""
        ev = checkpoint.get("review_evidence") or {}
        if ev.get("outcome") == "approve" and re.fullmatch(r"[a-fA-F0-9]{40}", str(ev.get("sha") or "")):
            tree = str(ev.get("tree") or "")
            tree_note = f", tree {tree[:12]}" if tree else ""
            return (f"The previous independent oracle review approved reviewed head {ev['sha'][:12]} "
                    f"(session {ev.get('session')}{tree_note}). The next review is a NEW review turn in that session, resumed "
                    f"by its sessionID, and may be incremental over `git diff {ev['sha'][:12]}..HEAD` only where that review was "
                    "complete and relevant; otherwise review the full PR diff.")
        return ("The controller holds no stored approve for this PR. Determine any prior oracle review of an earlier head "
                "from native session evidence and use it for an incremental re-review only if it was complete and relevant; "
                "otherwise review the full PR diff.")

    def route_new_head(self, checkpoint: dict):
        # A new commit invalidates the orchestrator-led review and old CI
        # verification; ask the orchestrator to review it again.
        note = self.prior_review_note(checkpoint)
        checkpoint.update(phase="code",review_feedback=(
            "PR head changed after the last agent-led review and CI. "
            f"{note} Reconcile the new diff, obtain an independent `oracle` "
            "review turn of the new tree (same session by sessionID, or a NEW session if the resume fails) and return only after fixing blockers."))
        checkpoint.pop("ready_sha",None)
        checkpoint.pop("review_evidence",None)
        self.state.save_checkpoint(checkpoint)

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
        base=self.state.base_branch
        reason=("behind the base branch (strict branch protection)" if state=="behind"
                else "in a merge conflict with the base branch")
        note=self.prior_review_note(checkpoint)
        checkpoint.update(phase="code",review_feedback=(
            f"PR #{number} is {reason}; GitHub refuses to merge head {head[:12]} "
            f"into {base}. Reconcile the EXISTING PR branch with current origin/{base} "
            f"using ordinary Git and GitHub CLI: `git fetch origin`, then merge "
            f"origin/{base} into the PR branch locally, resolve conflicts preserving legitimate work, run the targeted "
            "tests, commit, get an independent `oracle` review turn of the merged tree, then run the complete required "
            "local verification and push normally. Never force-push, admin-merge, disable protection or create a "
            f"duplicate PR. {note} If a "
            "conflict cannot be resolved safely, keep or mark the PR draft and report the "
            "conflicting files as an explicit blocker."))
        checkpoint.pop("ready_sha",None)
        checkpoint.pop("review_evidence",None)
        repeated=bool(head) and checkpoint.get("diverged_head")==head
        checkpoint["diverged_head"]=head
        self.state.save_checkpoint(checkpoint)
        if repeated:
            self.state.notice(f"diverged-unresolved:{key}",
                        f"BLOCKER: PR #{number} is still {state} at {head[:12]} after an agent pass; "
                        f"divergence unresolved. Actionable: reconcile origin/{base} into the PR branch "
                        "without force-push or admin merge; retrying in one hour",warning=True)
            self.state.retry(key,f"PR #{number} still {state} at {head[:12]} after agent pass",min_seconds=3600)
        else:
            self.state.notice(f"diverged:{key}",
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
        newer candidate with an `unverifiable` snapshot tree or no snapshot tree blocks an approve, since it may be a
        review of this head; it never hides a `changes`.
        Review turns (issue #367): a session can hold several turns, and each turn is its own candidate. `changes` on the
        newest covering turn returns negative evidence, even when that turn is superseded; `approve` is accepted only from the latest turn of a
        session whose snapshots all count as the head tree, from a session that only ever ran as `oracle`. Anything else returns None with a reason.
        Infrastructure failures raise (backoff, checkpoint kept); only absence or mismatch returns None.
        """
        if not re.fullmatch(r"[a-fA-F0-9]{40}", head_sha or ""):
            raise controller_base.ControllerError("Cannot verify review evidence for an invalid PR head SHA")
        commit = controller_github.gh_json("api", f"repos/{self.state.repo}/git/commits/{head_sha}")
        tree = str((commit.get("tree") or {}).get("sha") or "") if isinstance(commit, dict) else ""
        if not re.fullmatch(r"[a-fA-F0-9]{40}", tree):
            raise controller_base.ControllerError(f"Cannot read git tree of PR head {head_sha[:12]}")
        try:
            proc = subprocess.run([sys.executable, self.state.wrapper, "--oracle-reviews", kind, str(number), tree],
                                  cwd=self.state.directory, env=self.state.env(), capture_output=True, text=True,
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
        # that does not qualify (failed, still active, superseded, saw other trees) must not lose to an older approve.
        # Active or not-idle sessions rank as newest; otherwise order by the later of idle and turn start.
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
            # Ordered by the later of idle and turn start: a resumed turn may still carry the previous turn's idle.
            # A missing idle is 'still running' only for a candidate with snapshot trees (today's rule). A tree-less inactive
            # candidate with no idle orders by its creation time, so it cannot block forever.
            idle_missing = number_of(c.get("idle")) <= 0
            still_running = c.get("active") is not False or (idle_missing and bool(c.get("trees")))
            return (1 if still_running else 0, max(number_of(c.get("idle")), number_of(c.get("created"))),
                    number_of(c.get("created")))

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
        session, root = latest["session"], latest["root"]
        turn = latest.get("turn") if isinstance(latest.get("turn"), str) else ""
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
            # A negative result stands even when the session also saw other trees, and even when a later turn of the
            # same session has since started (findings still route to fixer).
            return {"sha": head_sha, "tree": tree, "session": session, "root": root, "outcome": "changes",
                    "turn": turn, "oracle_only": latest.get("oracle_only") is True}, "", None
        # Fail closed: a newer session with an unverifiable snapshot may be a review of this head, so it must not be
        # silently outranked by an older approve. This runs after the `changes` return: it never hides a negative.
        for c in listed:
            if c is latest or rank(c) < rank(latest):
                continue
            if not c["trees"]:
                # A newer session with no snapshot at all (for example interrupted before any complete snapshot) may be a
                # review of this head that the listing could not attribute: fail closed, like an unverifiable tree.
                return None, (f"newer oracle session {c.get('session')} has no snapshot tree to judge; "
                              "not a qualifying review"), None
            for result, reason in non_head_checks(c):
                if result == "unverifiable":
                    return None, (f"newer oracle session {c.get('session')} has an unverifiable snapshot tree "
                                  f"({reason}); not a qualifying review"), None
        # Independence: a session that also ran as another agent (for example the implementer) never approves, whatever
        # its latest turn saw. Its `changes` above still stands.
        if latest.get("oracle_only") is not True:
            return None, (f"oracle session {session} also ran as another agent, so it is not an independent reviewer; "
                          "start a NEW oracle session and do not resume this one"), None
        # A superseded turn (a later user message exists in its session) never approves and never gets the format-only
        # clarification: its verdict was a review of an earlier briefing, not of the current request.
        if latest.get("superseded") is True:
            return None, (f"oracle session {session} has a later turn, so its approval (turn {turn[:12] or 'none'}) does "
                          f"not cover head tree {tree[:12]}; start a NEW review turn on the head tree"), None
        # An approve is accepted only from the latest turn of a session, and only when every snapshot in that turn is the
        # head tree. A turn that saw several trees (its own snapshots changed) is not a review of one tree.
        if normalized[id(latest)] != {tree}:
            others = len(normalized[id(latest)] - {tree})
            blocking = next((reason for result, reason in non_head_checks(latest) if result != "equivalent"), None)
            detail = f"; {blocking}" if blocking else ""
            return None, (f"oracle session {session} turn {turn[:12] or 'none'} saw {others} other tree(s) "
                          f"besides head tree {tree[:12]}{detail}; a review turn must see only the head tree, so "
                          "start a NEW review turn on the head tree"), None
        if problem is not None:
            return None, problem, format_only(latest)
        return {"sha": head_sha, "tree": tree, "session": session, "root": root, "outcome": "approve",
                "turn": turn}, "", None

    def route_missing_review(self, checkpoint: dict, key: str, head: str, reason: str, note: str = ""):
        """Return the task to the agent until a completed oracle review of this exact tree exists.

        A repeat at the same head is a BLOCKER with an hourly retry. A red-main repair returns to the agent
        on its exact repair PR (related_pr pins it), like any other task. `note` adds caller-specific guidance.
        """
        repeated = bool(head) and checkpoint.get("review_missing_head") == head
        contract = agent_roles.ORACLE_OUTCOME_CONTRACT
        feedback = (
            f"A completed native `oracle` review of this exact tree is required before merge. Independent "
            f"review evidence is missing for PR head {head[:12]} ({reason}). The controller accepts only a completed `oracle` "
            "subagent session whose OpenCode snapshot equals the git tree of the exact final PR head (extra files ignored by the committed .gitignore files do not count as a difference). "
            "The final review must be a review turn on the exact final tree: the first review of the task is a NEW `oracle` "
            "session, and a correction review resumes that session by its sessionID as a new turn, which counts only when "
            "its own snapshot is the final tree alone. Never resume a session reported as not independent; start a NEW one. "
            "The oracle's final message follows the "
            f"{contract} The controller never writes that line itself. Route findings to `fixer`. "
            + (note + " " if note else "")).rstrip()
        checkpoint.update(phase="code", review_missing_head=head, review_feedback=feedback)
        checkpoint.pop("ready_sha", None)
        checkpoint.pop("review_evidence", None)
        self.state.save_checkpoint(checkpoint)
        if repeated:
            self.state.notice(f"review-missing:{key}",
                        f"BLOCKER: {key} still has no independent oracle review evidence for head {head[:12]} "
                        f"after an agent pass ({reason}). Actionable: run a NEW oracle review turn on the exact "
                        "pushed head; retrying in one hour", warning=True)
            self.state.retry(key, f"No independent oracle review evidence for head {head[:12]} after agent pass",
                       min_seconds=3600)
        else:
            self.state.retry(key, f"Independent oracle review evidence missing for head {head[:12]} ({reason})", min_seconds=600)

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
                        "this head already had one, so a NEW review turn is required, not a clarification.")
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
                                                "PR description change before a new oracle review turn; a re-approval of the "
                                                "unchanged tree and description is not accepted.")
                return True
            checkpoint["review_evidence"] = evidence
            checkpoint.pop("review_missing_head", None)
            checkpoint.pop("review_negative_tree", None)
            checkpoint.pop("review_negative_session", None)
            checkpoint.pop("review_negative_body", None)
            checkpoint.pop("review_negative_seen_body", None)
            self.state.save_checkpoint(checkpoint)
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
            "review turn is required. Do not write or dictate the verdict yourself; PR comments are never approval.")

    def route_negative_review(self, checkpoint: dict, key: str, head: str, evidence: dict, body_hash: str):
        """The latest independent oracle review of this tree requested changes (a negative result, not missing).

        Returns to the agent (fixer) on the task's exact PR (a repair PR for a red-main repair). A repeat of the
        same negative over unchanged evidence is a BLOCKER with a one-hour retry.

        State (all four `review_negative_*` fields are per tree; the checkpoint is popped on approve):
          review_negative_tree         tree of the last negative observed.
          review_negative_session      oracle session and turn of the last negative observed, stored as "session@turn"
                                       (plain session when the evidence has no turn). Feedback still names the plain session.
          review_negative_body         PR body hash at the last REVIEW that was negative (B4 approve refusal;
                                       a new session's negative sets it to the body it reviewed).
          review_negative_seen_body    PR body hash at the last SIGHTING of any negative on this tree (B6/B7).

        A review is identified by session AND turn (`session@turn`). Classification, using the body the previous review
        or sighting covered:
          unchanged        same tree and the body equals the body of the previous review (when the review is new)
                           or of its last sighting (the same review again). Nothing changed, so the hourly BLOCKER.
          described_changed the same review re-sighted, body differs from its last sighting. Route with 600 s and ask for a
                           NEW review turn of the corrected description. No BLOCKER.
          new              a new tree, a new review (another session or a NEW turn of the same session), or a first
                           observation. Route with 600 s; the binding is set to the body this review covered.

        A B4 refusal reads only `review_negative_body`, so a new review's negative binds the body it reviewed.
        A legacy stored value (a plain session, from before this identity) never matches turn-bearing evidence: the first
        turn-bearing negative after an upgrade is a new review and rebinds the body it reviewed.
        """
        tree, session = str(evidence.get("tree") or ""), str(evidence.get("session") or "")
        # The review is identified by session AND turn: a later turn of the same session is a new review (a re-review
        # after a description or code change), while the feedback still names the plain session ID.
        turn = str(evidence.get("turn") or "")
        review_key = f"{session}@{turn}" if turn else session
        same_tree = checkpoint.get("review_negative_tree") == tree
        # Same review = same session AND turn. A NEW turn of the same session is a new review (it reviews what the
        # session was just asked, possibly after a description or code change), so it takes the new path. A legacy plain
        # stored value never matches turn-bearing evidence, so the first turn-bearing negative after an upgrade is a new
        # review: it rebinds the body it reviewed (fail closed for B4; an unchanged body is still the hourly BLOCKER).
        same = same_tree and checkpoint.get("review_negative_session") == review_key
        # B7: the body to compare against is the one the previous REVIEW covered when the review is new, and the last
        # SIGHTING of the same review. Computed before the fields below are overwritten.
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
            "After a code fix, run a NEW review turn in the SAME oracle session, resuming it by its sessionID "
            f"{session} with the `subagent` tool, and hand over the reviewed head {head[:12]} and tree {tree[:12]}, the "
            "findings' resolution evidence, the correction diff "
            f"(`git diff {head[:12]}..HEAD`) and the current candidate tree with its test and verifier evidence. If the "
            "resume fails, start a NEW oracle session instead, with the prior findings and decisions. If the findings "
            "concerned only the PR description, correct the description and run a NEW review turn of the same tree, with "
            "no artificial commit. Do not request another review of an unchanged tree whose findings were not addressed.")
        if described_changed:
            feedback = (
                f"The PR description changed after the oracle review of tree {tree[:12]} (session {session}) requested "
                "changes. A NEW review turn of the same tree is now needed: resume the same oracle session by its sessionID "
                f"{session} for it, or start a NEW session if the resume fails. The earlier turn does not cover the "
                "corrected description.")
        if evidence.get("oracle_only") is False:
            feedback += (f" Exception: session {session} also ran as another agent, so it cannot approve. Start a NEW oracle "
                         "session for the next review, with these findings and decisions; do not resume it.")
        checkpoint.update(review_negative_tree=tree, review_negative_session=review_key)
        checkpoint.pop("review_evidence", None)
        checkpoint.pop("ready_sha", None)
        checkpoint.update(phase="code", review_feedback=feedback)
        self.state.save_checkpoint(checkpoint)
        if unchanged:
            self.state.notice(f"review-negative:{key}",
                        f"BLOCKER: {key} oracle session {session} requested changes for tree {tree[:12]} and neither the "
                        "tree nor the description changed since the previous negative review; retrying in one hour. "
                        "Actionable: fixer addresses the findings, or the head or description changes before a new "
                        "oracle review.", warning=True)
            self.state.retry(key, f"Oracle session {session} requested changes for tree {tree[:12]}; unchanged", min_seconds=3600)
        else:
            self.state.retry(key, f"Oracle session {session} requested changes for tree {tree[:12]}", min_seconds=600)

    def renovate_route(self, number: int, pr: dict) -> str:
        """Where an open Renovate PR goes, decided from GitHub alone (issue #230).

        "merge", "agent", or a wait: "pending" (CI running, or GitHub has not computed the merge state yet) or "wait"
        (a stability period, or repository protection with green CI). Only the original dependency candidate, a ready PR
        with exactly the one commit the Renovate App created and no earlier agent task, may merge or wait without an
        agent. Everything else keeps the normal review workflow.
        """
        history = self.state.db.load_latest_finished_checkpoint(self.state.name, "renovate", number)
        head = pr.get("head") or {}
        # A retry entry also proves earlier agent work: tasks handed off by v1.0.0 were imported without a finished row.
        if (history and history.get("outcome") != RENOVATE_REQUEUED or f"renovate:{number}" in self.state.retry_map()
                or pr.get("state") != "open" or pr.get("draft") is not False or not controller_github.is_renovate(pr, self.state.repo)
                or (pr.get("base") or {}).get("ref") != self.state.base_branch
                or str(head.get("ref") or "").rpartition("/")[2] in RENOVATE_CONFIG_BRANCHES
                or controller_github.branch_divergence(pr) == "dirty"):  # CI does not start on a conflicting PR: never wait for it
            return "agent"
        sha = str(head.get("sha") or "")
        if not re.fullmatch(r"[a-f0-9]{40}", sha) or not releases.original_renovate_commit(
                controller_github.gh_api_pages(f"repos/{self.state.repo}/pulls/{number}/commits?per_page=100"), sha):
            return "agent"
        ci = controller_github.pr_ci_state(self.state.repo, number, self.state.cfg.get("required_check", "required"),
                                           gated_check=RENOVATE_STABILITY_CHECK)
        if ci == "failed" or (ci == "passed" and controller_github.branch_divergence(pr)):
            return "agent"
        state = controller_github.mergeable_state(pr)
        if ci == "passed" and state in controller_github.MERGE_PERMITTED_STATES:
            return "merge"
        # "pending" is CI still running (or not reported yet) or a merge state GitHub has not computed. "wait" is a
        # PR that is held by a time gate (stability days) or by repository protection with green CI: waiting for it
        # does not help the backlog, so the scheduler does not hold work for it.
        if (ci == "passed" and state == "blocked") or ci == "gated":
            route = "wait"
            reason = "a stability period" if ci == "gated" else "repository protection does not permit the merge yet"
        else:
            route = "pending"
            reason = ("checks are pending or the required check is missing" if ci != "passed"
                      else "GitHub has not confirmed that it can be merged")
        self.state.notice(f"renovate-wait:{number}", f"Renovate PR #{number} waits without AI: {reason}", warning=False)
        return route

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
            self.state.save_checkpoint(checkpoint)
        if now < float(checkpoint.get("ci_assess_after") or 0) or self.state.quota_blocked():
            return False
        since = float(checkpoint["ci_wait_since"])
        feedback = controller_protocol.ci_wait_feedback(pr, since, now, controller_github.pr_check_summary(self.state.repo, pr["number"]),
                                    str(checkpoint.get("ci_wait_findings") or ""))
        checkpoint.update(phase="code", ci_assessing=True, review_feedback=feedback)
        self.state.save_checkpoint(checkpoint)
        self.state.notice(f"ci-wait-assess:{key}", f"PR #{pr['number']} required CI pending since "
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
            self.state.notice(f"ci-wait-verdict:{key}", f"PR #{pr['number']} CI wait assessment gave no valid verdict; "
                        "it is not approval, so the next assessment is in one hour", warning=True)
            return None
        if verdict[0] == "blocked":
            self.state.notice(f"ci-wait-blocked:{key}", f"PR #{pr['number']} CI wait blocked: {verdict[1]}", warning=True)
            return verdict[1] or "blocked"
        return None
