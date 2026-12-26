"""Golden Standard upgrades of one project: version comparison and the single upgrade Issue (issue #129)."""

from __future__ import annotations

import re
import time
import urllib.parse

import bootstrap_policy as bootstrap
import controller_base
import controller_github

UPGRADE_MARKER = re.compile(r"<!-- autocontroller-standard-upgrade:v([1-9][0-9]*) -->")
RETRY_SECONDS = 900  # after a failed check


def repository_version(repo: str, ref: str) -> int | None:
    """The standard version a commit or branch follows: 0 when the marker file is absent, None when it is malformed."""
    try:
        contents = controller_github.gh_json(
            "api", f"repos/{repo}/contents/{bootstrap.MARKER}?ref={urllib.parse.quote(ref, safe='')}"
        )
    except controller_base.GitHubRateLimited:
        raise
    except controller_base.ControllerError as exc:
        # GitHub also answers 404 for a repository this account cannot read; that is not an absent marker.
        if controller_github._is_gone(exc) and controller_github.repo_readable(repo):
            return 0
        raise
    return bootstrap.marker_version(contents)


def issue_text(version: int) -> tuple[str, str]:
    """Title and body of the upgrade Issue. The first body line is the marker that discovery matches."""
    return f"Upgrade to Golden Standard v{version}", (
        f"<!-- autocontroller-standard-upgrade:v{version} -->\n"
        f"The installed AutoController ships Golden Standard v{version}, and this repository follows an earlier version. "
        "Reconcile the requirements that apply to this repository, including those of any skipped version. Keep "
        "equivalent or stronger existing controls and project-specific contracts.\n\n"
        f"Done when one independently reviewed PR sets `{bootstrap.MARKER}` to `{version}` with the applicable "
        "requirements in place and required CI green on the PR and on the merged default branch. The controller "
        "supplies the authoritative standard in its work prompt. This Issue does not authorise releases, tags or "
        "remote settings changes.\n\n"
        "To decline this version, close this Issue as not planned."
    )


class StandardUpgrades:
    """Schedules at most one upgrade Issue per project. Deterministic: no AI, no audit of the repository."""

    def __init__(self, state, workflow):
        self.state = state
        self.workflow = workflow
        self.packaged = int(bootstrap.VERSION)
        self._checked = False
        self._retry_at = 0.0  # time.monotonic() before which a failed check is not repeated
        self._applied: int | None = None  # the base branch's version as this process read it

    def held_keys(self) -> set[str]:
        """The recorded upgrade Issue while it has nothing to deliver: the project already has the target version, or
        the target is newer than the packaged standard (after a controller rollback). It is never selected then."""
        runtime = self.state.db.load_runtime(self.state.name)
        number, target = runtime.get("standard_issue"), runtime.get("standard_target")
        if not number or not (target > self.packaged or (self._applied is not None and self._applied >= target)):
            return set()
        return {f"issue:{number}"}

    def reconcile(self) -> None:
        """Once per process, and only while no task is owned: compare versions and schedule an upgrade when outdated.

        A failed attempt never stops other work; a later pass tries again and adopts whatever already exists.
        """
        if self._checked or not self.state.global_cfg.get("standard_upgrades", False):
            return
        if time.monotonic() < self._retry_at:
            return
        try:
            self._schedule()
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self._retry_at = time.monotonic() + RETRY_SECONDS
            self.state.notice("standard-upgrade", f"Golden Standard check failed; retrying: {str(exc)[:200]}")
            return
        self._checked = True

    def _schedule(self) -> None:
        # The branch the controller merges into; onboarding sets it to the default branch.
        head = controller_github.base_head(self.state.repo, self.state.base_branch)
        applied = repository_version(self.state.repo, head)
        if applied is None:
            self.state.notice(
                "standard-upgrade",
                f"{bootstrap.MARKER} is not a version number; no Golden Standard upgrade is scheduled",
                period=86400,
            )
            return
        self._applied = applied
        if applied >= self.packaged:
            return
        number = self._issue()
        if number is None:
            return
        # Recorded before admission, so the Issue can never be worked on without its target.
        with self.state.db.write() as tx:
            tx.set_runtime(self.state.name, {"standard_issue": number, "standard_target": self.packaged})
        item = self.workflow.admit_repair_issue(number)
        if item["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES:
            # The Issue is open (reopened by the owner), but its card still says Done and would never be selected.
            self.state.project.set_status(item, "Backlog")
        self.state.notice(
            "standard-upgrade",
            f"Golden Standard v{applied or 'none'} -> v{self.packaged}: upgrade Issue #{number} admitted",
            warning=False,
        )

    def _issue(self) -> int | None:
        """The one upgrade Issue for the packaged version: reused, retargeted or created. None when it was closed.

        Discovery is by marker plus the viewer's numeric id, so a lost POST reply is adopted, not duplicated.
        """
        viewer = controller_github.viewer()
        rows = controller_github.gh_api_pages(
            f"repos/{self.state.repo}/issues?state=all&creator={viewer['login']}&per_page=100", max_items=10000
        )
        found = []
        for row in rows:
            if row.get("pull_request") or (row.get("user") or {}).get("id") != viewer["id"]:
                continue
            marker = UPGRADE_MARKER.match(str(row.get("body") or ""))
            if marker:
                found.append((int(row["number"]), row.get("state"), int(marker[1])))
        opened = [(number, target) for number, state, target in found if state == "open"]
        if len(opened) > 1:
            raise controller_base.ControllerError(
                f"{len(opened)} open Golden Standard upgrade Issues; refusing to choose"
            )
        title, body = issue_text(self.packaged)
        if opened:
            number, target = opened[0]
            if target != self.packaged:
                self._write("PATCH", f"repos/{self.state.repo}/issues/{number}", title, body)
            return number
        closed = [number for number, _, target in found if target == self.packaged]
        if closed:
            self.state.notice(
                "standard-upgrade",
                f"Golden Standard v{self.packaged} upgrade Issue #{closed[0]} is closed; reopen it to upgrade",
                period=86400,
            )
            return None
        return self._write("POST", f"repos/{self.state.repo}/issues", title, body)

    @staticmethod
    def _write(method: str, path: str, title: str, body: str) -> int:
        row = controller_github.gh_json("api", "--method", method, path, "-f", f"title={title}", "-f", f"body={body}")
        number = row.get("number") if isinstance(row, dict) else None
        if not isinstance(number, int) or isinstance(number, bool):
            raise controller_base.ControllerError("GitHub did not return the upgrade Issue number")
        return number
