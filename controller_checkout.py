"""Checkout checks of one project: neutrality, unpushed work, the commit hook and cleanup."""
from __future__ import annotations

import json
import sys

import dco
import controller_base
import controller_github


class Checkout:
    """The project checkout: neutrality, unpushed work, the commit hook and cleanup."""

    def __init__(self,state):
        self.state=state

    def checkout_state(self)->tuple[str,bool]:
        branch=controller_github.command(["git","-C",str(self.state.directory),"branch","--show-current"]).strip()
        dirty=bool(controller_github.command(["git","-C",str(self.state.directory),"status","--porcelain=v1"]).strip())
        return branch,dirty

    def checkout_problem(self)->str:
        """The wrapper's read-only checkout finding ("" when none). Unreadable state raises: the caller fails closed."""
        raw=controller_github.command([sys.executable,self.state.wrapper,"--checkout-problem"],cwd=self.state.directory,env=self.state.env(),timeout=60)
        try:
            problem=json.loads(raw)["problem"]
        except (ValueError, KeyError, TypeError) as exc:
            raise controller_base.ControllerError(f"{self.state.name}: invalid checkout problem report") from exc
        if problem is not None and not isinstance(problem,str):
            raise controller_base.ControllerError(f"{self.state.name}: invalid checkout problem report")
        return problem or ""

    def checkout_neutral(self)->bool:
        branch,dirty=self.checkout_state()
        return bool(branch) and branch==self.state.base_branch and not dirty

    def ensure_commit_hook(self):
        """Require the operator's identity, then install or refresh the managed DCO hook before an agent may commit."""
        try:
            dco.operator_identity(self.state.directory)
            status=dco.install_commit_hook(self.state.directory)
        except dco.DcoError as exc:
            raise controller_base.ControllerError(f"{self.state.name}: DCO sign-off: {exc}") from exc
        if status.startswith("skipped:"):
            self.state.notice("dco-hook-skipped",f"{status}; checkout {self.state.directory}",warning=False)

    def merge_body(self,pr:dict,method:str)->str|None:
        """The merge message body for `method`. Only squash and merge need the operator's identity; a missing one stops
        the merge before the merge call. Identity and body failures are ControllerErrors like the other merge gates."""
        try:
            operator=None if method=="rebase" else dco.operator_identity(self.state.directory)
            return controller_github.merge_message_body(self.state.repo,pr,method,self.state.directory,operator)
        except dco.DcoError as exc:
            raise controller_base.ControllerError(f"PR #{pr['number']}: DCO sign-off for the merge: {exc}") from exc

    def checkout_head(self) -> str | None:
        """HEAD of the checkout, or None when it cannot be read (the evidence gate then fails closed)."""
        try:
            return controller_github.command(["git","-C",str(self.state.directory),"rev-parse","HEAD"]).strip() or None
        except controller_base.ControllerError:
            return None

    def unpushed_work(self) -> bool:
        """True when the checkout has a commit ahead of its upstream (local, no network).

        The upstream ref moves only on push, so a local commit made after the approved head was pushed is
        detected. No upstream or any git error returns True (fail closed: treated as unpushed work).
        """
        try:
            count=controller_github.command(["git","-C",str(self.state.directory),"rev-list","--count","@{upstream}..HEAD"]).strip()
        except controller_base.ControllerError:
            return True
        return count!="0"

    @staticmethod
    def checkout_problems(branch: str, dirty: bool, repository_problem: str = "") -> list[str]:
        """What the agent must repair in the checkout. The wrapper's own finding, when given, is the more specific one."""
        problems=[]
        if repository_problem:
            problems.append(repository_problem)
        elif not branch:
            problems.append("HEAD is detached; switch to the task branch without losing commits")
        if dirty:
            problems.append("Checkout is dirty; preserve and commit legitimate changes; push only after the oracle approve "
                            "and complete local verification of that exact tree")
        return problems

    def push_problem(self, branch: str) -> str:
        """Name why unpushed_work() is true: no usable upstream, or commits ahead of it.

        unpushed_work() is also true when Git fails. That is not the agent's to repair, so anything else raises.
        """
        upstream,_,track=controller_github.command(["git","-C",str(self.state.directory),"for-each-ref",
                                  "--format=%(upstream)|%(upstream:track)",f"refs/heads/{branch}"]).strip().partition("|")
        if not upstream or track=="[gone]":
            return (f"branch {branch} has no usable upstream; push it with its upstream set only after the oracle approve "
                    "and complete local verification of that exact tree")
        if "ahead" in track:
            return (f"branch {branch} has commits that are not pushed to its upstream; push them only after the oracle "
                    "approve and complete local verification of that exact tree")
        raise controller_base.ControllerError(f"Cannot compare branch {branch} with its upstream")

    def cleanup_checkout(self):
        branch, dirty = self.checkout_state()
        if dirty or not branch:
            raise controller_base.ControllerError(f"{self.state.name}: checkout needs cleanup (dirty or detached); preserving task")
        if branch != self.state.base_branch:
            controller_github.command(["git", "-C", str(self.state.directory), "switch", self.state.base_branch], timeout=60)
        controller_github.command(["git", "-C", str(self.state.directory), "pull", "--ff-only", "origin", self.state.base_branch], timeout=180)
        if not self.checkout_neutral():
            raise controller_base.ControllerError(f"{self.state.name}: checkout not neutral after merge; preserving task")
