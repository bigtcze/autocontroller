"""State of the release workflow and the repair Issues for a broken one."""
from __future__ import annotations

import base64
import re
import urllib.parse

import release_policy as releases
import controller_base
import controller_github


class ReleaseWorkflow:
    """Checks the release workflow of the repository and files repair Issues for it."""
    QUALIFICATION_MARKER = "<!-- autocontroller-release-qualification sha="
    RELEASE_RUN_MARKER = "<!-- autocontroller-release-run"
    RELEASE_WORKFLOW_MARKER = "<!-- autocontroller-release-workflow workflow={wf} -->"
    LEGACY_DISABLED_LINE = "AUTOCONTROLLER_BLOCKED: release workflow disabled in repository settings"

    def __init__(self,state):
        self.state=state

    def blocker_label(self) -> str:
        """The configured `release.blocker_label`; the canonical `release-blocker` when unset."""
        return str(self.state.release_cfg.get("blocker_label", releases.RELEASE_BLOCKER_LABEL))

    def ensure_repair_label(self):
        """Create the configured blocker label before a repair Issue carries it (existing projects never got it from onboarding).

        A look-alike label or an unreadable listing raises ControllerError, so the repair path fails closed like its other errors.
        """
        try:
            releases.ensure_release_blocker_label(self.state.repo, controller_github.gh_api_pages, controller_github.command, self.blocker_label())
        except ValueError as exc:
            raise controller_base.ControllerError(str(exc)) from exc

    def ensure_repair_issue(self, viewer: dict, sha: str, run_id: int, workflow: str, tag: str | None = None) -> dict:
        """Exactly one admitted repair Issue per failed run: product qualification, or the native release workflow for `tag`.

        Intent (marker) is persisted before POST; discovery is by marker plus the viewer's numeric id,
        so a crash between POST and persistence cannot create a duplicate.
        """
        run_url = f"https://github.com/{self.state.repo}/actions/runs/{run_id}"
        if tag is None:
            marker = f"{self.QUALIFICATION_MARKER}{sha} run={run_id} -->"
            title = "Release qualification failed"
            body = (f"{marker}\nThe required product qualification ({workflow}) failed for candidate "
                    f"`{sha}` (run {run_id}, {run_url}). Release is paused until main changes and the candidate is requalified.")
        else:
            marker = f"{self.RELEASE_RUN_MARKER} tag={tag} sha={sha} run={run_id} -->"
            title = f"Release workflow failed for {tag}"
            body = (f"{marker}\nThe native release workflow ({workflow}) failed for tag `{tag}` at `{sha}` "
                    f"(run {run_id}, {run_url}). The failed tag stays unchanged. Release resumes with the next free "
                    f"patch version once this repair is merged and main moves.")
        rows = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues?state=all&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        matches = [r for r in rows if isinstance(r, dict) and not r.get("pull_request")
                   and isinstance(r.get("user"), dict) and r["user"].get("id") == viewer["id"]
                   and marker in str(r.get("body") or "")]
        if len(matches) > 1:
            raise controller_base.ControllerError(f"{len(matches)} repair Issues for {sha[:12]} run {run_id}; refusing to choose")
        if matches:
            number = int(matches[0]["number"])
        else:
            self.ensure_repair_label()
            created = controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues",
                              "-f", f"title={title}", "-f", f"body={body}",
                              "-f", f"labels[]={self.blocker_label()}")
            number = created.get("number") if isinstance(created, dict) else None
            if not isinstance(number, int) or isinstance(number, bool):
                raise controller_base.ControllerError("GitHub did not return the repair Issue number")
        return self.admit_repair_issue(number)

    def admit_repair_issue(self, number: int) -> dict:
        """Repair Issues are normal engineering work: admit to the Project as Backlog if not present.

        Returns the item, re-read after an add, and fails closed if it is still not visible.
        """
        url = f"https://github.com/{self.state.repo}/issues/{number}"
        item = self.state.project.item(number)
        if item is None:
            controller_github.gh_json("project", "item-add", str(self.state.project.number), "--owner", self.state.project.owner,
                    "--url", url, "--format", "json")
            item = self.state.project.item(number)
        if item is None:
            raise controller_base.ControllerError(f"repair Issue #{number} is not visible in the Project after admission")
        return item

    def release_workflow_state(self, main: str) -> tuple[str, str]:
        """Native release workflow readiness: ("ready"|"broken"|"disabled"|"unknown", reason).

        "broken" is definitive and PR-fixable (missing, deleted or not tag-triggered). "disabled" is an owner setting:
        the caller waits without a repair Issue. "unknown" is any transient or malformed read: the caller waits and
        never creates a repair Issue from it.
        """
        wf=str(self.state.release_cfg.get("workflow","release.yml"))
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",wf):
            # Config error, caught by validate_config too: never a repository problem, so no repair Issue.
            raise controller_base.ControllerError("Invalid release.workflow filename")
        try:
            data=controller_github.gh_json("api",f"repos/{self.state.repo}/actions/workflows/{wf}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            if controller_github._is_gone(exc) and controller_github.repo_readable(self.state.repo):
                return "broken", f"workflow {wf} is missing on the default branch"
            return "unknown", f"workflow {wf} unreadable"
        if not isinstance(data,dict):
            return "unknown", f"workflow {wf} answer malformed"
        state=data.get("state")
        if not isinstance(state,str):
            return "unknown", f"workflow {wf} answer malformed"
        if state=="active":
            pass
        elif state.startswith("disabled"):
            # disabled_manually / disabled_inactivity / disabled_fork: no PR fixes this. The gate waits and is
            # re-evaluated on every pass, so release proceeds once the workflow is active again.
            return "disabled", "disabled"
        else:
            # `deleted`: the record remains but the file is gone from the default branch, so a PR restores it.
            return "broken", f"workflow {wf} is missing on the default branch"
        try:
            content=controller_github.gh_json("api",f"repos/{self.state.repo}/contents/.github/workflows/{wf}?ref={main}")
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            if controller_github._is_gone(exc) and controller_github.repo_readable(self.state.repo):
                return "broken", f"workflow file {wf} is missing at {main[:12]}"
            return "unknown", f"workflow {wf} unreadable"
        text=None
        if isinstance(content,dict) and content.get("encoding")=="base64" and isinstance(content.get("content"),str):
            try:
                text=base64.b64decode(content["content"]).decode("utf-8")
            except (ValueError,UnicodeDecodeError):
                text=None
        if text is None:
            return "unknown", f"workflow {wf} answer malformed"
        if not re.search(r"\bpush\b",text):
            return "broken", f"workflow {wf} is incompatible: not triggered by tag push"
        return "ready", ""

    def ensure_workflow_repair_issue(self, viewer: dict, reason: str):
        """Exactly one admitted `release-blocker` repair Issue per release workflow file.

        Same discipline as `ensure_repair_issue`: the marker is keyed by the workflow file, discovery is by
        marker plus the viewer's numeric id, and a lost POST reply is adopted, not duplicated.
        """
        wf=str(self.state.release_cfg.get("workflow","release.yml"))
        marker=self.RELEASE_WORKFLOW_MARKER.format(wf=wf)
        rows=controller_github.gh_api_pages(f"repos/{self.state.repo}/issues?state=open&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        matches=[r for r in rows if isinstance(r,dict) and not r.get("pull_request")
                 and isinstance(r.get("user"),dict) and r["user"].get("id")==viewer["id"]
                 and marker in str(r.get("body") or "")]
        if len(matches)>1:
            raise controller_base.ControllerError(f"{len(matches)} release workflow repair Issues for {wf}; refusing to choose")
        if matches:
            number=int(matches[0]["number"])
        else:
            detail=(f"The configured native release workflow `.github/workflows/{wf}` is not ready ({reason}).\n\n"
                    f"Required: create or reconcile a native stable SemVer tag-triggered release workflow per the "
                    f"Golden Standard. Preserve every existing release contract.")
            body=f"{marker}\nRelease is paused. {detail}\n\nThis Issue does not authorise publication or tags."
            self.ensure_repair_label()
            created=controller_github.gh_json("api","--method","POST",f"repos/{self.state.repo}/issues",
                            "-f","title=Release workflow needs repair",
                            "-f",f"body={body}",
                            "-f",f"labels[]={self.blocker_label()}")
            number=created.get("number") if isinstance(created,dict) else None
            if not isinstance(number,int) or isinstance(number,bool):
                raise controller_base.ControllerError("GitHub did not return the repair Issue number")
        self.admit_repair_issue(number)
        self.state.notice(f"release-workflow-repair:{wf}",
                    f"release workflow {wf} is not ready ({reason}); repair Issue #{number} admitted",
                    period=86400)

    def reconcile_legacy_workflow_issues(self):
        """One-time migration: close pre-#92 "release workflow disabled" repair Issues, before any task runs.

        Runs from one_iteration, not from the release gate: open work never reaches the gate, and a Backlog Issue
        held the release open forever. The legacy disabled-reason Issue is obsolete in every workflow state (disabled
        needs no Issue; a broken workflow gets a fresh repair Issue from the gate), so the step does not depend on it.

        Matches only open, non-PR `release-blocker` Issues with the exact marker for the configured workflow, the
        controller viewer's numeric id, and the exact legacy disabled line. Per Issue: set the Project item to Done,
        then close with reason completed, then post one fixed comment. Done goes first because a Backlog item holds
        release until it is terminal, and an Issue that is already closed is no longer listed, so a failed Done
        after a close would never be retried. A failed close leaves the Issue listed and Done already set, so the
        next pass closes it. A failed comment raises once, like a failed close: the Issue is already closed, so the
        next pass does not list it and writes the flag. A read, close or comment failure raises before any selection
        or agent run; the flag is written only after a complete pass, so later passes skip the step.

        Runs whether or not release is enabled: the Issue is a selectable Backlog item in either case.
        """
        if self.state.db.load_runtime(self.state.name).get("legacy_workflow_reconciled"):
            return
        viewer = controller_github.viewer()
        wf = str(self.state.release_cfg.get("workflow", "release.yml"))
        marker = self.RELEASE_WORKFLOW_MARKER.format(wf=wf)
        rows = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues?state=open&creator={viewer['login']}&labels={urllib.parse.quote(self.blocker_label(), safe='')}&per_page=100")
        for row in rows:
            if not (isinstance(row, dict) and not row.get("pull_request")
                    and isinstance(row.get("user"), dict) and row["user"].get("id") == viewer["id"]):
                continue
            lines = str(row.get("body") or "").splitlines()
            if not lines or lines[0].strip() != marker or self.LEGACY_DISABLED_LINE not in lines:
                continue
            number = int(row["number"])
            item = self.state.project.item(number)
            if item is not None and item["status"].lower() != "done":
                self.state.project.set_status(item, "Done")
            controller_github.command(["gh", "issue", "close", str(number), "--repo", self.state.repo, "--reason", "completed"], timeout=90)
            controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues/{number}/comments",
                    "-f", "body=This legacy hold is no longer used: a disabled release workflow now pauses releases "
                           "without an Issue, and release resumes automatically once the workflow is active. "
                           "No action is needed.")
            self.state.notice(f"legacy-workflow-issue-closed:{number}",
                        f"legacy release workflow hold #{number} closed; release no longer needs it", warning=False)
        with self.state.db.write() as tx:
            tx.set_runtime(self.state.name, {"legacy_workflow_reconciled": 1})

    def release_workflow_gate(self, viewer: dict, main: str) -> bool:
        """True only when the native release workflow is ready. Definitive breakage admits one repair Issue."""
        state,reason=self.release_workflow_state(main)
        if state=="ready":
            return True
        if state=="broken":
            self.ensure_workflow_repair_issue(viewer,reason)
            self.state.activity.note("release_waiting", detail=f"release workflow is broken ({reason}); waits for its repair")
            return False
        if state=="disabled":
            # Owner setting, not a repository defect: no Issue is needed. Re-evaluated on every pass.
            self.state.notice("release-workflow-disabled","release workflow is disabled in repository settings; release waits until it is active again",period=86400)
            self.state.activity.note("release_waiting", detail="release workflow is disabled in repository settings")
            return False
        # Stable message (dedupe works): the reason is a fixed class, never raw GitHub error text.
        self.state.notice("release-workflow-read",f"release workflow readiness unknown ({reason}); release waits")
        self.state.activity.note("release_waiting", detail=f"release workflow readiness unknown ({reason})")
        return False
