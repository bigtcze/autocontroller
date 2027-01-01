"""Release phases: tag and notes, qualification, approval, publication and verification."""
from __future__ import annotations

import os
from pathlib import Path
import time

import release_policy as releases
import github_api
import controller_base
import controller_github
import controller_protocol

# A stored attribution refusal keeps at most this many unattributed SHAs. More than this is stored as none, and the
# refusal is then dropped at the next main move (nothing to re-check), so it never outlives its evidence.
ATTRIBUTION_REFUSAL_SHA_LIMIT = 20


class ReleasePublication:
    """Carries one release through its phases: prepare, qualify, approve, publish and verify."""
    RECOVERY_TAG_LIMIT = 10  # bounded walk over patch versions whose native release run failed (issue #193)
    QUALIFICATION_JOBS_MARKER = "<!-- autocontroller-qualification-jobs digest="

    def __init__(self,state,facts,decision,workflow,ticket):
        self.state=state
        self.facts=facts
        self.decision=decision
        self.workflow=workflow
        self.ticket=ticket
        self.release_ci_wait=False  # set by a pass that is waiting on CI or native publication (issue #166)

    def release_wait_on_ci(self) -> None:
        """Mark this pass as waiting on required CI or native publication: the CI poll interval applies (issue #166)."""
        self.release_ci_wait=True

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
            data = controller_github.gh_json("api", f"repos/{self.state.repo}/compare/{refused.get('candidate')}...{main}")
            if not (isinstance(data, dict) and data.get("status") in ("ahead", "identical")):
                return False
            rows = self.facts.attribution_rows(baseline)
            still = releases.unattributed_commits(self.state.repo, self.state.base_branch, stored, rows, controller_github.gh_json)
        except controller_base.GitHubRateLimited:
            raise
        except (ValueError, controller_base.ControllerError):
            return False
        if not still:
            return False        # every stored SHA is attributed now: the refusal is stale
        refused["unattributed"] = still
        refused["verified_main"] = main
        return True

    def recovery_tag(self, tag: str, main: str) -> tuple[str, str | None]:
        """Next free patch tag above a tag whose native release workflow failed for its own commit (issue #193).

        Returns (tag, target): the tag to use and the commit it already points at (None when absent). The failed tag is
        never moved or deleted. A tag at `main` or an absent tag is used as chosen. Any other existing tag advances only
        while the release workflow shows a confirmed failure for that tag at its target; otherwise the caller's existing
        collision refusal applies. Stateless: derived from GitHub on every pass.
        """
        wf = str(self.state.release_cfg.get("workflow", "release.yml"))
        for _ in range(self.RECOVERY_TAG_LIMIT):
            target = controller_github.tag_target(self.state.repo, tag)
            if target is None or target == main:
                return tag, target
            run_id, errors = releases.release_workflow_failure(self.state.repo, wf, tag, target, controller_github.gh_json)
            if errors or run_id is None:
                return tag, target
            tag = releases.next_patch_tag(tag)
        # Bound reached while every tag so far had a failed run: the next tag is unread, so its target is read here.
        return tag, controller_github.tag_target(self.state.repo, tag)

    def release_version_scope(self, prs: list[dict]) -> list[int]:
        """Sorted numbers of every unreleased PR in the release scope, of any release type.

        This is what the notes were generated from: `coord["version_scope"]` stores it on every path that picks a tag,
        and a different list makes the notes stale (issue #194). A new FEATURE version is asked only when the
        non-Renovate part changes (`version_bump_scope`)."""
        return sorted(int(p["number"]) for p in prs)

    def version_bump_scope(self, prs: list[dict]) -> list[int]:
        """Sorted numbers of the unreleased non-Renovate PRs: the part of the scope a FEATURE version depends on."""
        return sorted(int(p["number"]) for p in prs if not releases.renovate_pr(p, self.state.repo))

    def version_reusable(self, coord: dict, prs: list[dict]) -> bool:
        """True when the persisted FEATURE tag still fits: the non-Renovate part of the stored scope, after dropping
        the PRs that are Renovate now, equals the current non-Renovate scope. A late Renovate PR does not change the
        version; the notes are regenerated separately (release_prepare/release_publish). Stored lists from earlier
        versions hold only non-Renovate numbers (or [] for technical types), so the same comparison applies to them."""
        renovate_now = {int(p["number"]) for p in prs if releases.renovate_pr(p, self.state.repo)}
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
            self.state.notice(f"release-notes:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} waits: no merged PR is attributed to "
                        "the release notes", warning=False, period=7 * 24 * 3600)
            self.ticket.save_release_state(state)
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
            self.ticket.save_release_state(state)
            tag, target = self.recovery_tag(tag, main)
        # Stored on every path that picks a tag (including a configured target_version and the recovery path), so the
        # notes of this scope and the scope itself are persisted together and publish can compare them.
        coord["version_scope"] = self.release_version_scope(prs)
        coord["tag"] = tag
        if target is not None and target != main:
            self.state.notice("release-tag-collision", f"tag {tag} already exists at {target[:12]}, not {main[:12]}; refusing")
            self.state.activity.note("release_tag_collision", detail=f"tag {tag} exists at {target[:12]}, main is {main[:12]}")
            coord["tag"] = None
            self.ticket.save_release_state(state)
            return
        notes = coord.get("notes")
        if releases.release_notes_errors(notes, tag, base_tag, prs, self.state.repo):
            # Settle the tag, the scope and any dropped notes before the paid call: a rate limit or a failure during the
            # evidence reads then leaves the new scope saved with no notes, never old notes beside a new scope (issue #194).
            self.ticket.save_release_state(state)
            notes = self.generate_release_notes(state, tag, base_tag, prs, ai_allowed)
            if notes is None:
                return
        coord["notes"] = notes
        self.ticket.save_release_state(state)
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.state.repo}/issues/{coord['number']}",
                "-f", f"title=Release coordination: {coord['type']} release",
                "-f", f"body={self.ticket.coordinator_body(coord, notes)}")
        coord["phase"] = "qualify"
        self.ticket.save_release_state(state)

    def generate_release_notes(self, state: dict, tag: str, base_tag: str | None, prs: list[dict],
                               ai_allowed: bool) -> str | None:
        """AI-authored notes from the bundled skill and untrusted evidence. None (and a wait) when not generated.

        One isolated tool-less call through `ai_text`, like the decision. Failures and invalid output back off under
        `release:0`; nothing is persisted, so no placeholder or title list is ever published.
        """
        backoff = float(self.state.retry_map().get("release:0", {}).get("until", 0))
        if not ai_allowed or self.state.quota_blocked() or backoff > time.time() or self.decision.release_ai_pause():
            self.ticket.save_release_state(state)
            return None
        try:
            skill = (Path(__file__).resolve().parent / "skills" / "github-release" / "SKILL.md").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self.state.retry("release:0", f"release notes skill unreadable: {exc}")
            self.ticket.save_release_state(state)
            return None
        try:
            evidence = self.release_notes_evidence(state, prs, base_tag, tag)
            prompt = releases.notes_prompt(skill, tag, base_tag, evidence)
        except controller_base.GitHubRateLimited:
            raise
        except (controller_base.ControllerError, ValueError) as exc:
            self.state.retry("release:0", f"release notes evidence failed: {exc}")
            self.ticket.save_release_state(state)
            return None
        try:
            reply = self.decision.ai_text(prompt, "release notes")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.state.retry("release:0", f"release notes call failed: {exc}")
            self.ticket.save_release_state(state)
            return None
        notes = releases.compose_notes(tag, base_tag, self.state.repo, reply)
        errors = releases.release_notes_errors(notes, tag, base_tag, prs, self.state.repo)
        if not errors:
            # The link check runs only on notes the structural check accepted (an oversized reply is refused first).
            errors = releases.notes_link_errors(notes, self.state.repo, tag, base_tag, evidence["documentation"],
                                                evidence["screenshots"])
        if errors:
            self.state.retry("release:0", "release notes invalid: " + "; ".join(errors))
            self.ticket.save_release_state(state)
            return None
        return notes

    def release_notes_evidence(self, state: dict, prs: list[dict], base_tag: str | None, tag: str) -> dict:
        """Bounded, untrusted evidence for the notes: scope PRs, the Issues they close, the source diff, advisories."""
        pull_requests = [{"number": p["number"], "title": p.get("title"), "body": p.get("body"),
                          "renovate": releases.renovate_pr(p, self.state.repo)} for p in prs]
        closing = sorted({n for p in prs for n in releases.closing_issue_numbers(p.get("body"))})[:40]
        closed_issues = []
        for number in closing:
            if len(closed_issues) >= 20:
                break
            item = self.state.project.item(number)
            if item is None:
                continue
            try:
                issue = controller_github.gh_json("api", f"repos/{self.state.repo}/issues/{number}")
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError:
                continue
            if isinstance(issue, dict) and not issue.get("pull_request"):
                closed_issues.append({"number": number, "title": issue.get("title"), "body": issue.get("body")})
        changed, compare_files = [], []
        if base_tag:
            data = controller_github.gh_json("api", f"repos/{self.state.repo}/compare/{base_tag}...{state['coordinator']['candidate']}")
            compare_files = data.get("files") if isinstance(data, dict) else None
            changed = releases.changed_files(compare_files)
        candidate = state["coordinator"]["candidate"]
        documentation, screenshots = releases.notes_documents(self.state.repo, candidate, compare_files or [], controller_github.gh_json)
        main_state = controller_github.main_ci_state(self.state.repo, candidate, self.state.required_workflow)
        facts = (state.get("decision") or {}).get("facts", {})
        advisories = facts.get("security") if isinstance(facts.get("security"), list) else []
        return {"pull_requests": pull_requests, "closed_issues": closed_issues, "changed_files": changed,
                "documentation": documentation, "screenshots": screenshots,
                "checks": {"required_workflow": self.state.required_workflow, "main_ci": main_state},
                "release_assets": [a.replace("{tag}", tag) for a in self.state.release_cfg.get("required_assets", [])],
                "verified_advisories": [a for a in advisories if isinstance(a, dict)]}

    def qualification_config(self) -> tuple[str, tuple[str, ...]] | None:
        """Product qualification: explicit config, else the VM workflow only for the controller's own repo."""
        workflow = self.state.release_cfg.get("qualification_workflow")
        jobs = self.state.release_cfg.get("qualification_jobs")
        if workflow is None and self.state.repo == self.state.update_repository:
            return releases.VM_LIFECYCLE_WORKFLOW, tuple(releases.VM_JOBS)
        if workflow is None or not jobs:
            return None
        return str(workflow), tuple(str(j) for j in jobs)

    def release_qualify(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Required CI and product qualification. FEATURE only; technical types go straight to publish."""
        coord = state["coordinator"]
        ci = controller_github.main_ci_state(self.state.repo, coord["candidate"], self.state.required_workflow)
        if ci != "passed":
            self.state.notice("release-qualify-ci", f"{self.state.required_workflow} on candidate {coord['candidate'][:12]} is {ci}; waiting", warning=False)
            self.state.activity.note("release_qualify_pending", detail=f"{self.state.required_workflow} on candidate is {ci}")
            if ci == "pending":
                self.release_wait_on_ci()
            return
        qual = self.qualification_config() if coord["type"] == "FEATURE" else None
        if qual is None:
            coord["phase"] = "approval" if coord["type"] == "FEATURE" else "publish"
            self.ticket.save_release_state(state)
            return
        workflow, jobs = qual
        run_id, pending, errors = releases.qualification_run(self.state.repo, workflow, coord["candidate"], jobs, controller_github.gh_json)
        if errors:
            self.state.notice("release-qualify-read", "qualification state unreadable; waiting: " + "; ".join(errors))
            self.state.activity.note("release_qualify_pending", detail="qualification state unreadable: " + "; ".join(errors))
            return
        q = coord["qualification"]
        if run_id is None:
            if pending:
                self.state.activity.note("release_qualify_pending", detail=f"{workflow} queued or running for {coord['candidate'][:12]}")
                self.release_wait_on_ci()
                return
            self.report_missing_qualification_jobs(coord, viewer, workflow, jobs)
            failed_id, failed_errors = releases.failed_qualification_run(self.state.repo, workflow, coord["candidate"], controller_github.gh_json)
            if failed_errors:
                self.state.notice("release-qualify-read", "qualification failure state unreadable; waiting: " + "; ".join(failed_errors))
                self.state.activity.note("release_qualify_pending", detail="qualification failure state unreadable: " + "; ".join(failed_errors))
                return
            if failed_id is not None:
                # Never re-dispatch for a failed SHA: one repair Issue, then wait for main to change.
                self.workflow.ensure_repair_issue(viewer, coord["candidate"], failed_id, workflow)
                self.state.notice(f"release-qualify-failed:{coord['candidate']}",
                            f"qualification failed for {coord['candidate'][:12]} (run {failed_id}); repair Issue admitted", period=86400)
                self.state.activity.note("release_qualify_failed", url=f"https://github.com/{self.state.repo}/actions/runs/{failed_id}",
                                         detail=f"qualification failed for {coord['candidate'][:12]}")
                return
            dispatched = q.get("dispatched_at") if q.get("sha") == coord["candidate"] else None
            if dispatched and time.time() - float(dispatched) < 6 * 3600:
                self.state.activity.note("release_qualify_pending", detail=f"{workflow} dispatched; waiting for its run on {coord['candidate'][:12]}")
                self.release_wait_on_ci()
                return
            previous = q.copy()
            q.update(sha=coord["candidate"], run_id=None, dispatched_at=time.time())
            self.ticket.save_release_state(state)  # persist before the API write
            try:
                # The dispatch endpoint answers success with an empty body: only the exit status counts, not stdout.
                controller_github.command(["gh", "api", "--method", "POST",
                         f"repos/{self.state.repo}/actions/workflows/{workflow}/dispatches", "-f", f"ref={self.state.base_branch}"],
                        timeout=180)
            except (controller_base.GitHubRateLimited, github_api.Stopped) as exc:
                if isinstance(exc, github_api.Stopped) or not exc.dispatched:
                    coord["qualification"] = previous
                    self.ticket.save_release_state(state)
                raise
            self.state.notice("release-qualify-dispatch", f"dispatched {workflow} for {coord['candidate'][:12]}", warning=False)
            self.state.activity.note("release_qualify_pending", detail=f"dispatched {workflow} for {coord['candidate'][:12]}")
            self.release_wait_on_ci()
            return
        q.update(sha=coord["candidate"], run_id=run_id)
        coord["phase"] = "approval" if coord["type"] == "FEATURE" else "publish"
        self.ticket.save_release_state(state)

    def report_missing_qualification_jobs(self, coord: dict, viewer: dict, workflow: str, jobs: tuple[str, ...]) -> None:
        """Comment once on the coordinator Issue when a successful run lacks a configured job name (issue #248).

        Informational only: the qualification gate and the dispatch flow are unchanged. Dedupe is stateless: the hidden
        first line is a digest of the mismatch, not the run id, so polls, a re-dispatch with the same mismatch, a restart
        or a lost POST response never post a second comment. A failed read or POST is noticed and retried next pass.
        """
        found = releases.missing_qualification_jobs(self.state.repo, workflow, coord["candidate"], jobs, controller_github.gh_json)
        if found is None:
            return
        run_id, missing, observed = found
        number = int(coord["number"])
        first = f"{self.QUALIFICATION_JOBS_MARKER}{controller_protocol.sha256_json([workflow, coord['candidate'], missing, observed])} -->"
        try:
            comments = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues/{number}/comments?per_page=100")
            if any(controller_protocol.comment_author_id(c) == viewer["id"] and str(c.get("body") or "").splitlines()[:1] == [first]
                   for c in comments):
                return
            plural = len(missing) > 1
            body = "\n".join([
                first,
                f"Release qualification passed, but the configured {'jobs' if plural else 'job'} "
                f"{', '.join(controller_protocol.blocker_code(n) for n in missing)} {'do' if plural else 'does'} not appear in the run.",
                f"Available jobs: {', '.join(controller_protocol.blocker_code(n) for n in observed)}.",
                f"Workflow: {controller_protocol.blocker_code(workflow)}. Run: https://github.com/{self.state.repo}/actions/runs/{run_id}",
                "",
                "To resume, either correct `release.qualification_jobs` in the controller configuration and run "
                "`autocontroller apply`, or correct the job name in the workflow. No reply is needed.",
            ])
            controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues/{number}/comments", "-f", f"body={body}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.state.notice(f"release-qualify-jobs:{number}",
                        f"qualification job mismatch comment not posted; retrying: {str(exc)[:200]}")

    def release_approval(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Owner approval for FEATURE. Zero AI: polls GitHub comments only; request posted at most once per candidate."""
        coord = state["coordinator"]
        number, tag, sha = int(coord["number"]), coord["tag"], coord["candidate"]
        comments = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues/{number}/comments?per_page=100")
        request = coord.get("request")
        request_row = next((c for c in comments if isinstance(c, dict) and request
                            and c.get("id") == request.get("id")), None)
        if request is not None and not releases.request_valid(request_row, tag, sha, viewer["id"]):
            # Deleted, edited or foreign request: drop it and post a fresh one on the same Issue.
            self.state.notice(f"release-request-reset:{tag}", f"approval request for {tag} is missing or invalid; reposting", warning=False)
            coord["request"] = request = None
            self.ticket.save_release_state(state)
        if request is None:
            self.post_or_adopt_request(state, comments, number, viewer, tag, sha)
        if self.approval_granted(comments, coord["request"], tag, sha, viewer):
            coord["phase"] = "publish"
            self.ticket.save_release_state(state)
            return
        self.state.notice(f"release-approval:{tag}",
                    f"OWNER APPROVAL REQUIRED for {tag} at {sha[:12]}: see GitHub Issue #{number}", period=86400)
        self.state.activity.note("release_approval", kind="issue", number=number, detail=f"approval for {tag} at {sha[:12]}",
                                 url=f"https://github.com/{self.state.repo}/issues/{number}")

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
            self.ticket.save_release_state(state)  # the nonce is persisted before any POST
        adopted = next((c for c in comments if releases.request_valid(c, tag, sha, viewer["id"])
                        and f"request nonce={nonce}" in str(c.get("body") or "")), None)
        if adopted is None:
            posted = controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues/{number}/comments",
                             "-f", f"body={releases.approve_request_body(tag, sha, nonce=nonce)}")
            adopted = posted if isinstance(posted, dict) else None
        if adopted is None or not releases.request_valid(adopted, tag, sha, viewer["id"]):
            raise controller_base.ControllerError("approval request response is not a valid viewer-authored request")
        request = {"id": adopted["id"], "created_at": adopted["created_at"], "tag": tag, "sha": sha}
        coord["request"] = request
        self.ticket.save_release_state(state)
        return request

    def release_publish(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Final re-check, then one annotated tag push. The tag is never moved."""
        coord = state["coordinator"]
        tag, sha = coord["tag"], coord["candidate"]
        if main != sha:
            keep = self.refusal_survives_move(coord, baseline, main)
            self.ticket.reset_coordinator(coord, phase="prepare", candidate=main, keep_refusal=keep)
            self.ticket.save_release_state(state)
            return
        if baseline and coord.get("baseline") != baseline["tag_name"]:
            self.ticket.reset_coordinator(coord, phase="prepare")
            self.ticket.save_release_state(state)
            return
        existing = controller_github.tag_target(self.state.repo, tag)
        if existing == sha:
            # Crash after a successful push but before persisting verify: the tag is already ours.
            coord["phase"] = "verify"
            self.ticket.save_release_state(state)
            return
        if existing is not None:
            raise controller_base.ControllerError(f"tag {tag} already points at {existing}, not candidate {sha}; refusing")
        if self.ticket.open_work(self.state.project.active_items(), controller_github.renovate_prs(self.state.repo), self.state.retry_map()):
            return
        if not self.publish_rechecks_pass(state, viewer, baseline, sha):
            return
        notes = coord.get("notes")
        prs = self.release_prs_for_notes(baseline)
        # The release scope (every type, Renovate PRs included) is re-read here: a PR merged or indexed since the notes
        # were generated makes them stale, so they are regenerated before any tag (issue #194).
        scope_moved = coord.get("version_scope") != self.release_version_scope(prs)
        if scope_moved or releases.release_notes_errors(notes, tag, baseline["tag_name"] if baseline else None,
                                                        prs, self.state.repo):
            # Missing or stale notes (legacy state, or a release scope that moved): regenerate in prepare; no tag is
            # pushed. The approval is bound to this tag and SHA and stays valid.
            self.state.notice(f"release-notes:{coord['number']}",
                        f"{coord['type']} coordinator #{coord['number']} has no meaningful release notes for the "
                        f"current release scope; regenerating them before any tag", warning=False,
                        period=7 * 24 * 3600)
            # Not reset_coordinator: the approval is bound to this tag and SHA and stays valid; prepare regenerates notes.
            coord["phase"] = "prepare"
            self.ticket.save_release_state(state)
            return
        if not self.workflow.release_workflow_gate(viewer, sha):
            return
        controller_github.push_annotated_tag(self.state.repo, tag, sha, message=notes)
        self.facts.drop_baseline_cache()
        coord["phase"] = "verify"
        self.ticket.save_release_state(state)

    def publish_rechecks_pass(self, state: dict, viewer: dict, baseline: dict | None, sha: str) -> bool:
        """Final gate before the irreversible push. Any failed check waits or moves back; never posts."""
        coord = state["coordinator"]
        tag = coord["tag"]
        if controller_github.base_head(self.state.repo,self.state.base_branch) != sha:
            return False
        ci = self.main_ci_state_or_wait(sha)
        if ci != "passed":
            if ci == "pending":
                self.release_wait_on_ci()
            return False
        if baseline and not releases.compare_tag_to_sha(self.state.repo, baseline["tag_name"], sha, controller_github.gh_json):
            # The candidate must still be ahead of the baseline it was prepared against.
            self.ticket.reset_coordinator(coord, phase="prepare")
            self.ticket.save_release_state(state)
            return False
        qual = self.qualification_config() if coord["type"] == "FEATURE" else None
        if qual is not None:
            workflow, jobs = qual
            run_id, pending, errors = releases.qualification_run(self.state.repo, workflow, sha, jobs, controller_github.gh_json)
            if errors or run_id is None or pending:
                coord["phase"] = "qualify"
                self.ticket.save_release_state(state)
                return False
        if coord["type"] == "FEATURE":
            comments = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues/{coord['number']}/comments?per_page=100")
            if not self.approval_granted(comments, coord.get("request"), tag, sha, viewer):
                coord["phase"] = "approval"
                self.ticket.save_release_state(state)
                return False
            return True
        # Technical types skip approval, so the push is the only moment their scope is checked again. The facts
        # are read WITHOUT any cache and the gate is re-run on them: a stale cached decision never ships a
        # feature as HOTFIX/MAINTENANCE. A failure is a wait, never a push; the coordinator goes back to prepare.
        facts = self.facts.release_facts(baseline, controller_github.tag_target(self.state.repo, baseline["tag_name"]) if baseline else None, sha,
                                   fresh=True)
        error = "facts unavailable" if facts is None else releases.gate_decision(coord["type"], facts)
        if error is None and baseline:
            # Every commit between the baseline and the candidate must belong to a verified unreleased Renovate PR.
            # This catches direct commits and feature PRs the search index has not shown yet.
            error, unattributed = self.facts.technical_commit_attribution(baseline, sha)
            if unattributed:
                # A definitive unattributed commit is stored for this (baseline, candidate): the next decision is made
                # with `unattributed_commits: true`, so the AI can choose FEATURE. An unreadable answer is not stored.
                # The SHAs are kept so a later main move re-checks them (refusal_survives_move). Over the limit,
                # none are kept, and the refusal does not survive a move.
                kept = unattributed if len(unattributed) <= ATTRIBUTION_REFUSAL_SHA_LIMIT else []
                coord["attribution_refused"] = {"baseline": baseline["tag_name"], "candidate": sha, "unattributed": kept}
        if error:
            self.state.notice("release-publish-gate",
                        f"{coord['type']} release refused at publish for {sha[:12]}: {error}; no tag is pushed",
                        warning=False, period=7 * 24 * 3600)
            self.state.activity.note("release_policy_rejected", detail=f"{coord['type']} refused at publish: {error}")
            self.ticket.reset_coordinator(coord, phase="prepare")
            self.ticket.save_release_state(state)
            return False
        return True

    def main_ci_state_or_wait(self, sha: str) -> str:
        """Main CI for the candidate. Pending or failed is a wait, never a publish."""
        ci = controller_github.main_ci_state(self.state.repo, sha, self.state.required_workflow)
        if ci != "passed":
            self.state.notice("release-publish-ci", f"{self.state.required_workflow} on candidate {sha[:12]} is {ci}; publish waits", warning=False)
            self.state.activity.note("release_main_ci", detail=f"{self.state.required_workflow} on candidate is {ci}")
        return ci

    def release_verify(self, state: dict, viewer: dict, baseline: dict | None, main: str, ai_allowed: bool):
        """Confirm the pushed tag and published release, then finish the coordinator and reset state."""
        coord = state["coordinator"]
        tag, sha = coord["tag"], coord["candidate"]
        if controller_github.tag_target(self.state.repo, tag) != sha:
            raise controller_base.ControllerError(f"tag {tag} does not point at {sha}; inspect manually")
        published = controller_github.published_release(self.state.repo, tag)
        if published is None:
            if self.release_workflow_failed_for_tag(state, viewer, tag, sha, main):
                return
            # The GitHub release may be created by the native workflow; wait for it, never create one here.
            self.state.notice("release-verify", f"tag {tag} pushed; waiting for the published release", warning=False)
            self.state.activity.note("release_waiting", detail=f"tag {tag} pushed; waiting for the published release")
            self.release_wait_on_ci()
            return
        # `{tag}` lets one configuration name per-version assets (for example the archive).
        expected = {a.replace("{tag}", tag) for a in self.state.release_cfg.get("required_assets", [])}
        found = {a.get("name") for a in (published.get("assets") or [])}
        if not expected.issubset(found):
            self.state.notice(f"release-assets:{tag}", f"waiting for required release assets {sorted(expected - found)}",
                        warning=False)
            self.state.activity.note("release_waiting", detail=f"waiting for required release assets {sorted(expected - found)}")
            self.release_wait_on_ci()
            return
        notes_ok = self.verify_published_notes(state, tag, published)
        if notes_ok is not True:
            self.state.activity.note("release_waiting", detail=f"published notes of {tag} are not complete; waiting")
            return
        number = int(coord["number"])
        # Completion is persisted only after both the closed-as-completed Issue and its terminal Project status are
        # confirmed. A crash or failure before that leaves the state in verify, and the next pass repeats both steps.
        # Persistent until resolved: a daily warning, not an hourly one, while the coordinator stays in verify.
        if not self.ticket.close_coordinator_completed(number):
            self.state.notice(f"release-finalize:{number}", f"tag {tag} published; coordinator #{number} is not confirmed "
                        "closed as completed; retrying", period=86400)
            self.state.activity.note("release_waiting", detail=f"tag {tag} published; coordinator #{number} is not closed yet")
            return
        if not self.ticket.mark_coordinator_done(number):
            self.state.notice(f"release-finalize:{number}", f"tag {tag} published; coordinator #{number} is not confirmed "
                        "Done on the Project board; retrying", period=86400)
            self.state.activity.note("release_waiting", detail=f"tag {tag} published; coordinator #{number} is not Done yet")
            return
        # Finishing is allowed only from verify (controller.db rule): record the phase before the finish.
        if coord.get("phase") != "verify":
            coord["phase"] = "verify"
            self.ticket.save_release_state(state)
        self.ticket.save_release_state({"decision": None})
        self.facts.drop_baseline_cache()
        self.state.notice("release-published", f"published {tag} at {sha[:12]}", warning=False)

    def release_workflow_failed_for_tag(self, state: dict, viewer: dict, tag: str, sha: str, main: str) -> bool:
        """True when the native release workflow confirmed a failure for the pushed tag (issue #193).

        Unreadable or pending CI is not a failure: it returns False and verify keeps waiting. A confirmed failure
        admits one repair Issue. The coordinator leaves verify only when main has moved AND that repair's Project item
        is terminal (settled, as `open_work` reads it). Until then it stays in verify, so unrelated main movement
        cannot drop verification. A later successful run of the same tag is then verified by `published_release`
        before this check runs. The tag stays the failed tag: release_prepare recovers the next free patch from it.
        Returns True when the pass is finished, so the caller must not wait again.
        """
        wf = str(self.state.release_cfg.get("workflow", "release.yml"))
        run_id, errors = releases.release_workflow_failure(self.state.repo, wf, tag, sha, controller_github.gh_json)
        if errors:
            self.state.notice("release-verify-read", "release workflow run state unreadable; verify waits: " + "; ".join(errors),
                        warning=False)
            return False
        if run_id is None:
            return False
        repair = self.workflow.ensure_repair_issue(viewer, sha, run_id, wf, tag=tag)
        settled = repair["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES
        if main == sha or not settled:
            self.state.notice(f"release-verify-failed:{tag}", f"release workflow failed for {tag} (run {run_id}); "
                        "waiting for the repair Issue to be merged and settled", period=86400)
            self.state.activity.note("release_workflow_failed", detail=f"release workflow failed for {tag}",
                                     url=f"https://github.com/{self.state.repo}/actions/runs/{run_id}")
            return True
        coord = state["coordinator"]
        self.ticket.reset_coordinator(coord, phase="prepare", candidate=main)
        coord["version_scope"] = []
        self.ticket.save_release_state(state)
        self.state.notice(f"release-verify-failed:{tag}", f"release workflow failed for {tag} (run {run_id}); "
                    "release resumes from prepare with the next free patch tag", period=86400)
        return True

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
                self.state.notice(f"release-notes-legacy:{tag}", f"tag {tag}: persisted notes are not meaningful, but the "
                            "published body is; completing with the published body", warning=False, period=86400)
                return True
            self.state.notice(f"release-notes-legacy:{tag}", f"tag {tag}: persisted notes and the published body are not "
                        "meaningful; waiting for manual inspection", warning=True, period=86400)
            return None
        missing = expected - releases.body_references_prs(body, expected) if body_ok else expected
        if body_ok and not missing:
            return True
        release_id = published.get("id")
        if not isinstance(release_id, int) or isinstance(release_id, bool) or coord.get("notes_reconciled") == tag:
            # One repair per tag, recorded only after it lands. A body that is still incomplete waits, never loops.
            self.state.notice(f"release-notes-mismatch:{tag}", f"published body of {tag} is still incomplete after the repair "
                        "(missing PRs or placeholder); waiting", warning=True, period=86400)
            return None
        if body_ok:
            # Append-once: the existing text is kept byte-for-byte as the prefix; only the missing note lines follow.
            new_body = body.rstrip() + "\n\n" + "\n".join(releases.missing_note_lines(coord["notes"], missing)) + "\n"
        else:
            new_body = coord["notes"]
        controller_github.gh_json("api", "--method", "PATCH", f"repos/{self.state.repo}/releases/{release_id}", "-f", f"body={new_body}")
        self.facts.drop_baseline_cache()
        coord["notes_reconciled"] = tag
        self.ticket.save_release_state(state)
        self.state.notice(f"release-notes-repair:{tag}", f"published body of {tag} was "
                    f"{'incomplete (appended the missing notes)' if body_ok else 'empty or a placeholder (replaced with the notes)'}"
                    "; repaired once", warning=False, period=86400)
        return None

    def release_prs_for_notes(self, baseline: dict | None) -> list[dict]:
        """Unreleased merged PRs for the notes and the release scope (every type).
        Same slim, fork-tolerant read as the facts: a merged fork PR is a non-Renovate row, never an exception
        (the strict reader raised here, a crash loop)."""
        published = baseline.get("published_at") if baseline else None
        _, numbers = releases.merged_pr_numbers(self.state.repo, self.state.base_branch, published, controller_github.gh_json)
        return self.facts.fetch_unreleased_prs(published, numbers)

    def choose_tag(self, state: dict, baseline: dict | None, ai_allowed: bool, prs: list[dict] | None = None) -> str | None:
        """Technical: next patch. FEATURE: config target, the persisted tag while its non-Renovate scope is unchanged
        (`version_reusable`), or one AI proposal. A late Renovate PR does not change the version.

        `prs` is the caller's unreleased PR scope; it is read here only when the caller did not pass one.
        """
        coord = state["coordinator"]
        base_tag = baseline["tag_name"] if baseline else None
        if coord["type"] != "FEATURE":
            return releases.next_patch_tag(base_tag)
        target = self.state.release_cfg.get("target_version")
        if target and releases.next_feature_tag_valid(str(target), base_tag):
            return str(target)
        if prs is None:
            prs = self.release_prs_for_notes(baseline)
        if coord.get("tag") and self.version_reusable(coord, prs):
            return coord["tag"]
        if not ai_allowed or self.state.quota_blocked() \
           or float(self.state.retry_map().get("release:0", {}).get("until", 0)) > time.time() \
           or self.decision.release_ai_pause():
            return None
        titles = [str(p.get("title") or "") for p in prs]
        try:
            reply = self.decision.ai_text(releases.version_prompt(base_tag, titles), "version proposal")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.state.retry("release:0", f"version proposal call failed: {exc}")
            return None
        tag = releases.parse_version_reply(reply)
        if tag is None or not releases.next_feature_tag_valid(tag, base_tag):
            self.state.retry("release:0", "version proposal was malformed or invalid")
            return None
        return tag
