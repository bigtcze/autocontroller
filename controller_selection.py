"""Issue selection of one project: snapshot, choice, blockers and authorized replies."""
from __future__ import annotations

import json
import os
import time

import managed_runtime
import controller_base
import controller_github
import controller_protocol


class Selection:
    """Chooses the next Issue of one project and handles the blockers a selection found."""

    def __init__(self,state,checkout,execution,tasks):
        self.state=state
        self.checkout=checkout
        self.execution=execution
        self.tasks=tasks

    def load_selector_idle(self) -> dict:
        """The orchestrator no-action idle state ``{signature, review_after}``, or {} when none."""
        runtime = self.state.db.load_runtime(self.state.name)
        if not runtime.get("selector_signature") and not runtime.get("selector_review_after"):
            return {}
        return {"signature": json.loads(runtime["selector_signature"]) if runtime.get("selector_signature") else None,
                "review_after": runtime.get("selector_review_after")}

    def set_selector_idle(self, signature, review_after):
        """Store (signature, review_after) for the idle selector; (None, None) clears it."""
        with self.state.db.write() as tx:
            tx.set_runtime(self.state.name, {
                "selector_signature": None if signature is None else json.dumps(signature, sort_keys=True),
                "selector_review_after": review_after})

    def selector_signature(self, board: list[dict]) -> dict:
        """Snapshot of the Project board and admitted Issues, using only GitHub, no AI.

        Comments (by anyone), updated_at and comment counts are never included, so
        an outsider comment cannot wake a new paid selection. Board rows carry body
        digests; Issue facts are comment-independent digests. Decide with selector_wake.

        Known limitation: only the 100 most recently updated issues are read. A board
        Issue outside that window when NO_ACTION was recorded is merged silently when
        it reappears. Its label, state, milestone or dependency changes then wake
        triage only at the daily review_after recheck. Board-row changes (title,
        status, priority, body) are still caught through the board digest.
        """
        rows = sorted((i["number"],i.get("title",""),i.get("status",""),
                       i.get("priority",""),i.get("item_id",""),i.get("body_sha256","")) for i in board)
        activity = controller_github.gh_json("api", f"repos/{self.state.repo}/issues?state=all&per_page=100&sort=updated&direction=desc")
        if not isinstance(activity,list):
            raise controller_base.ControllerError("GitHub issue activity response is not a list")
        ids={i["number"] for i in board}
        issues={str(int(i["number"])):controller_protocol.issue_content_digest(i) for i in activity
                if isinstance(i,dict) and i.get("number") in ids and "pull_request" not in i}
        return {"board":controller_protocol.sha256_json(rows),"issues":issues}

    def selection_snapshot(self, board: list[dict]) -> dict:
        """Snapshot taken before a selector run (issue #150): the newest repo comment ID and each board Issue's facts.

        The cursor is read first. Comment IDs increase repo-wide, so a reply made after this read has a larger ID; a reply
        made before it is already covered by the cursor. The open-Issue list is one page (100 most recent); a board Issue
        missing from it gets one exact read. Malformed answers raise and no AI call happens.
        """
        newest = controller_github.gh_json("api", f"repos/{self.state.repo}/issues/comments?sort=created&direction=desc&per_page=1")
        if not isinstance(newest, list) or any(not isinstance(c, dict) or not isinstance(c.get("id"), int)
                                               or isinstance(c.get("id"), bool) for c in newest):
            raise controller_base.ControllerError("GitHub issue comment response is not a list of comments with integer ids")
        cursor = newest[0]["id"] if newest else 0
        listed = controller_github.gh_json("api", f"repos/{self.state.repo}/issues?state=open&per_page=100")
        if not isinstance(listed, list) or any(not isinstance(i, dict) for i in listed):
            raise controller_base.ControllerError("GitHub open issue list response is not a list of objects")
        by_number = {int(i["number"]): i for i in listed if "number" in i}
        facts = {}
        for card in board:
            number = int(card["number"])
            issue = by_number.get(number)
            if issue is None:  # outside the first page or closed since the list: one exact read
                issue = controller_github.gh_json("api", f"repos/{self.state.repo}/issues/{number}")
            if not isinstance(issue, dict):
                raise controller_base.ControllerError("GitHub Issue response is not an object")
            facts[str(number)] = controller_protocol.blocker_facts(card, issue)
        return {"cursor": cursor, "facts": facts}

    def select_next_issue(self, board: list[dict], *, checkpoint: dict | None = None,
                          observed: dict | None = None):
        """One orchestrator triage session, with durable recovery before any model call.

        A selected Issue is validated against the LIVE Project and Issue state;
        Python never chooses between two eligible Issues.
        """
        if not checkpoint:
            checkpoint={"kind":"selection","number":0,
                        "url":f"https://github.com/{self.state.repo}",
                        "phase":"selection","started":time.time()}
            self.state.save_checkpoint(checkpoint)
        key="selection:0"
        retries=self.state.retry_map()
        retry_due=float(retries.get(key,{}).get("until",0))<=time.time()
        if not retry_due and not (observed and observed["state"]=="settled"):
            return
        # On resume use the current board (not a stale pre-reboot snapshot).
        if not self.state.has_marker() and not self.checkout.checkout_neutral():
            raise controller_base.ControllerError("Cannot select a new task with a dirty/non-main checkout")
        if "decision" not in checkpoint:
            tail=self.observed_answer(observed,lambda text: self.selection_evidence_complete(
                text,checkpoint.get("selection_head")))
            final_text=tail  # an observed answer is already the agent's final message
            if tail is None:
                if self.state.quota_blocked() or not retry_due:
                    return
                prompt=controller_protocol.selection_prompt(self.state.repo,self.actionable_issues(board))
                previous=str(retries.get(key,{}).get("reason") or "").strip()
                if previous:
                    prompt += ("\nPrevious selection attempt could not be applied: "
                               + previous[:250] + "\nRecheck live state and choose a valid alternative or NO_ACTION.\n")
                # F/D2: a paused selection stores no selection_head, so the stored checkpoint is unchanged on a pause.
                if self.state.roles_unassigned_reason():
                    self.state.activity.note("ai_unavailable", detail=self.state.roles_unassigned_reason())
                    return
                if not self.state.has_marker() and not self.actionable_issues(board):
                    # Only Issues awaiting human input and no owned session: no AI call. Finish the lingering selection
                    # so later passes reach Renovate, release and blocker polling normally (issue #150).
                    self.state.finish_checkpoint("selection-no-actionable", retry_key=key)
                    return
                if not self.state.has_marker():
                    # The snapshot must exist before the selector runs. A read failure raises here, so the worker's
                    # transient backoff applies and no AI call happens (issue #150).
                    checkpoint["selection_head"]=self.checkout.checkout_head()
                    checkpoint["selection_snapshot"]=json.dumps(self.selection_snapshot(self.actionable_issues(board)),sort_keys=True)
                    self.state.save_checkpoint(checkpoint)
                rc,tail=self.execution.run_wrapper(prompt,"selection",0,phase="selection",
                                         timeout_seconds=int(self.state.global_cfg.get("selection_timeout_seconds",900)))
                if rc:
                    if rc==managed_runtime.PAUSE_EXIT:
                        self.state.activity.note("ai_unavailable", detail=self.state.roles_unassigned_reason() or "paid dispatch paused")
                        return  # #127 F3: a role or model pause is never a failure, backoff or budget
                    if not self.state.stop.is_set() and not self.execution.wrapper_failed():
                        self.state.retry(key,f"orchestrator selection exited {rc}",min_seconds=900)
                    return
            if self.state.has_marker() and (not self.execution.settled_pending() or not self.selection_evidence_complete(
                    tail,checkpoint.get("selection_head"))):
                if not (self.execution.settled_pending() and self.state.resume_attempts()):
                    return  # the next pass can reconcile the same root
                # A recovery turn already ran and settled. Go on to the decision check, so a missing decision takes the
                # retry backoff below instead of buying another recovery turn on every pass.
            # `tail` is the run log, which also carries tool output (outsider text can echo a blocker line there). A blocker
            # line in the log is never posted: it only decides whether a missing final message needs a retry (issue #249).
            log_blocker=any(controller_protocol.selection_blockers(tail))
            if final_text is None and log_blocker and self.state.has_marker():
                # Blocker lines count only in the agent's final message (issue #150).
                try:
                    final_text=self.observed_answer(self.execution.observe_pending(),lambda _text: True)
                except controller_base.GitHubRateLimited:
                    raise
                except controller_base.ControllerError as exc:
                    self.state.notice("selection-final-message",f"selection final message not verified; rechecking on the next pass: {str(exc)[:200]}")
                if final_text is None:
                    return  # nothing saved: the next pass reconciles the same root
            if final_text is not None and log_blocker and not any(controller_protocol.selection_blockers(final_text)):
                self.state.notice("selection-blocker-unconfirmed","selection log has a blocker line that its settled final message does not repeat; blocker ignored")
            if final_text is None and log_blocker:
                # No marker, so there is no trusted final message to read blockers from.
                self.state.notice("selection-no-final-message","selection log has a blocker line but no settled final message; blocker ignored")
            try:
                if final_text is None and log_blocker and controller_protocol.selection_verdict(tail) is None:
                    # NO_ACTION after an unsettled run: retry with the normal backoff, never the 24-hour idle state (issue #249).
                    raise controller_base.ControllerError("the final message could not be verified, so its blocker line is unconfirmed; "
                                          "repeat any real blocker line in your final message")
                self.save_selection_decision(checkpoint,tail,board,final_text or "")
            except controller_base.ControllerError as exc:
                self.state.retry(key,str(exc),min_seconds=900)
                if self.state.has_marker():
                    # A settled session that gave no valid decision is not resumed again: the next attempt is a fresh selection.
                    self.execution.release_settled(reconciling=False)
                return
        # Post or adopt the blocker comments once the decision is durable and before it is applied (issue #150).
        self.publish_pending_blockers(board)
        if self.state.has_marker() and not self.execution.release_settled():
            return
        if checkpoint["decision"]=="none":
            signature=self.selector_signature(self.actionable_issues(board))
            with self.state.db.write() as tx:
                # Idle selection, its retry and the finished selection task commit together (Issue §3).
                tx.set_runtime(self.state.name,{"selector_signature":json.dumps(signature,sort_keys=True),
                                          "selector_review_after":time.time()+86400})
                kind,_,number=key.partition(":")
                tx.clear_retry(self.state.name,kind,int(number))
                if self.state.load_checkpoint():
                    tx.clear_recovery(self.state.name)
                    tx.finish_task(self.state.name,"selection-no-action")
            self.state.notice("triage-no-action","orchestrator reviewed backlog: no actionable Issue; monitoring GitHub changes",warning=False)
            return
        if checkpoint["decision"]!="issue" or not isinstance(checkpoint.get("chosen_issue"),int):
            raise controller_base.ControllerError("Invalid persisted agent selection decision")
        chosen=checkpoint["chosen_issue"]
        selected=self.state.project.item(chosen)
        if (selected is None or selected["status"].lower() in controller_github.TERMINAL_PROJECT_STATUSES or
            controller_github.issue_state(self.state.repo,chosen)!="open" or
            f"issue:{chosen}" in self.state.parked_keys() or
            self.tasks.standard_unavailable("issue",chosen) or  # chosen before a controller rollback (issue #129)
            self.state.db.load_blockers(self.state.name).get(chosen,{}).get("awaiting") or
            float(self.state.retry_map().get(f"issue:{chosen}",{}).get("until",0))>time.time()):
            checkpoint.pop("chosen_issue",None)
            checkpoint.pop("decision",None)
            self.state.save_checkpoint(checkpoint)
            self.state.retry(key,f"orchestrator selected unavailable/out-of-scope Issue #{chosen}",min_seconds=900)
            return
        self.set_selector_idle(None,None)
        self.state.clear_retry(key)
        # Persist the ownership transition BEFORE starting any new coding call.
        issue_checkpoint=self.tasks.new_task_checkpoint("issue",chosen,selected["url"])
        # Keep the model decision persisted until the GitHub status update
        # succeeds. A crash between Project update and checkpoint promotion
        # simply re-applies the same idempotent selected Issue (no AI replay).
        if selected["status"].lower() not in ("in progress","review"):
            self.state.project.set_status(selected,"In Progress")
        self.state.save_checkpoint(issue_checkpoint)
        self.state.notice("triage-selected",f"orchestrator selected Issue #{chosen}: {selected.get('title','')[:110]}",warning=False)

    def save_selection_decision(self, checkpoint: dict, tail: str, board: list[dict], final_text: str):
        """Persist the decision and its human-input blockers in ONE transaction (issue #150).

        The decision comes from the log `tail`; blocker lines come only from `final_text`, the agent's final message,
        because the log also carries tool output that an outsider could have printed. A blocker for an Issue already
        awaiting input leaves its row alone, also when that Issue is selected (select_next_issue rejects it). A blocker
        for an Issue that is not on the board, or for an Issue also selected, is ignored with a notice, never commented.
        """
        chosen=controller_protocol.selection_verdict(tail)
        checkpoint["decision"]=("none" if chosen is None else "issue")
        if chosen is not None:
            checkpoint["chosen_issue"]=chosen
        listed={int(i["number"]) for i in board}
        blockers=self.state.db.load_blockers(self.state.name)
        # The snapshot was taken before the selector ran: a reply or edit made during the run is after it and wakes the row.
        # Without one (a selection already running across the upgrade), facts are empty and the cursor is 0: the first
        # poll frees the row at most once, and nothing is lost.
        snapshot=json.loads(checkpoint["selection_snapshot"]) if checkpoint.get("selection_snapshot") else {}
        fresh={}
        reports,malformed=controller_protocol.selection_blockers(final_text)
        for line in malformed:
            self.state.notice("blocker-malformed",f"ignored a malformed orchestrator blocker line: {line}",warning=False)
        for number,report in reports.items():
            if number==chosen:
                self.state.notice(f"blocker-selected:{number}",f"orchestrator both selected and blocked Issue #{number}; the blocker is ignored",warning=False)
            elif number not in listed:
                self.state.notice(f"blocker-unlisted:{number}",f"orchestrator reported a blocker for Issue #{number}, which is not a listed candidate; ignored",warning=False)
            elif not blockers.get(number,{}).get("awaiting"):
                fresh[number]={**report,"awaiting":1,"nonce":os.urandom(12).hex(),"published":None,
                               "facts":snapshot.get("facts",{}).get(str(number),""),
                               "cursor":int(snapshot.get("cursor",0))}
        with self.state.db.write() as tx:
            for number,row in fresh.items():
                tx.save_blocker(self.state.name,number,row)
            if chosen is not None and not blockers.get(chosen,{}).get("awaiting"):
                tx.clear_blocker(self.state.name,chosen)
            # Make release of the wrapper marker and reapplication of this decision restart-safe.
            tx.save_checkpoint(self.state.name,{k:v for k,v in checkpoint.items() if k!="revision"})

    def actionable_issues(self, board: list[dict]) -> list[dict]:
        """Board Issues not awaiting human input (issue #150). Only these can start a selection."""
        blockers = self.state.db.load_blockers(self.state.name)
        return [i for i in board if not blockers.get(int(i["number"]), {}).get("awaiting")]

    def publish_pending_blockers(self, board: list[dict]) -> None:
        """Post, or adopt by nonce, the controller comment of every awaiting blocker not recorded yet (issue #150).

        Recording the comment only: replies are never processed here, so a crash cannot swallow a wake-up.
        A failure is a notice and is retried on a later pass; GitHubRateLimited propagates.
        """
        cards = {int(i["number"]): i for i in board}
        pending = [n for n, row in self.state.db.load_blockers(self.state.name).items()
                   if row["awaiting"] and row["published"] != row["nonce"] and n in cards]
        if not pending:
            return
        try:
            viewer = controller_github.viewer()
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.ControllerError as exc:
            self.state.notice("blocker-viewer", f"blocker comments not published yet; retrying: {str(exc)[:200]}")
            return
        for number in pending:
            try:
                self.publish_blocker(number, viewer)
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                self.state.notice(f"blocker-post:{number}", f"blocker comment for Issue #{number} not published; retrying: {str(exc)[:200]}")

    def publish_blocker(self, number: int, viewer: dict) -> None:
        row = self.state.db.load_blockers(self.state.name)[number]
        nonce = row["nonce"]
        first = f"{controller_protocol.BLOCKER_COMMENT_PREFIX}{nonce} -->"
        comments = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues/{number}/comments?per_page=100")
        adopted = next((c for c in comments if controller_protocol.comment_author_id(c) == viewer["id"]
                        and str(c.get("body") or "").splitlines()[:1] == [first]), None)
        if adopted is None:  # the POST may have succeeded before a state save: adoption above prevents a duplicate
            body = "\n".join([
                first,
                "AutoController paused this Issue: the orchestrator found a blocker that autonomous work cannot resolve, "
                "so human input is needed. Other backlog work continues.",
                "",
                f"Blocker: {controller_protocol.blocker_code(row['blocker'])}",
                f"Needed: {controller_protocol.blocker_code(row['needed'])}",
                "",
                "To continue, reply with a new comment as a user with write access to this repository, or edit the Issue "
                "to resolve the blocker.",
            ])
            adopted = controller_github.gh_json("api", "--method", "POST", f"repos/{self.state.repo}/issues/{number}/comments", "-f", f"body={body}")
        cid = adopted.get("id") if isinstance(adopted, dict) else None
        if not isinstance(cid, int) or isinstance(cid, bool):
            raise controller_base.ControllerError("blocker comment response has no comment id")
        with self.state.db.write() as tx:
            tx.save_blocker(self.state.name, number, {"published": nonce, "comment_ids": sorted({*row["comment_ids"], cid})})

    def reply_authorised(self, comment: dict, cache: dict) -> bool | None:
        """True for a user with write or higher; False when definitively not; None when verification is unavailable.

        One permission lookup per author per pass (``cache``). Only a 404 is definitive; any other failure is unavailable.
        """
        uid = controller_protocol.comment_author_id(comment)
        user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
        login = user.get("login")
        if uid is None or user.get("type") != "User" or not isinstance(login, str) or not login:
            return False
        if uid not in cache:
            try:
                data = controller_github.gh_json("api", f"repos/{self.state.repo}/collaborators/{login}/permission")
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                cache[uid] = False if controller_github._is_gone(exc) else None
            else:
                grant = data.get("permission") if isinstance(data, dict) else None
                subject = data.get("user") if isinstance(data, dict) else None
                if not isinstance(grant, str) or not isinstance(subject, dict) or subject.get("id") != uid:
                    cache[uid] = None  # malformed or about another account: unavailable, fail closed
                else:
                    cache[uid] = grant in ("admin", "write")
        return cache[uid]

    def poll_blockers(self, board: list[dict]) -> None:
        """AI-free pass over awaiting blockers (issue #150). Frees a row on a relevant Issue change or an authorised reply."""
        cards = {int(i["number"]): i for i in board}
        if self.state.db.load_blockers(self.state.name):
            with self.state.db.write() as tx:
                tx.prune_blockers(self.state.name, sorted(cards))
        self.publish_pending_blockers(board)
        rows = self.state.db.load_blockers(self.state.name)
        cache: dict = {}
        for number, row in rows.items():
            if not row["awaiting"] or number not in cards:
                continue
            try:
                self.check_blocker(number, cards[number], row, cache)
            except controller_base.GitHubRateLimited:
                raise
            except controller_base.ControllerError as exc:
                self.state.notice(f"blocker-check:{number}", f"blocker check for Issue #{number} deferred: {str(exc)[:200]}")

    def check_blocker(self, number: int, card: dict, row: dict, cache: dict) -> None:
        issue = controller_github.gh_json("api", f"repos/{self.state.repo}/issues/{number}")
        if not isinstance(issue, dict):
            raise controller_base.ControllerError("GitHub Issue response is not an object")
        facts = controller_protocol.blocker_facts(card, issue)
        freed = facts != row["facts"]
        cursor = last = int(row["cursor"])
        # Comments are read only for a published row. Before the controller's comment is recorded, a posted but unrecorded
        # comment from the controller's own account could count as a reply, so comments are never examined then.
        if not freed and row["published"] == row["nonce"]:
            known = set(row["comment_ids"])
            comments = controller_github.gh_api_pages(f"repos/{self.state.repo}/issues/{number}/comments?per_page=100")
            new = sorted((c for c in comments if isinstance(c.get("id"), int) and not isinstance(c.get("id"), bool)
                          and c["id"] > cursor and c["id"] not in known), key=lambda c: c["id"])
            unavailable = False
            for comment in new:
                verdict = self.reply_authorised(comment, cache)
                if verdict is None:
                    unavailable = True  # keep examining: a later authorised reply still frees the row
                    continue
                if verdict:
                    freed = True
                    break
                if not unavailable:
                    last = comment["id"]  # definitively unauthorised, and nothing unavailable before it
        if freed:
            # The cursor stays: a re-block gets its cursor from the selection snapshot that reported it (issue #150).
            with self.state.db.write() as tx:
                tx.save_blocker(self.state.name, number, {"awaiting": 0, "facts": facts})
                # A freed Issue is actionable again: drop the idle signature so the next pass selects (issue #150).
                tx.set_runtime(self.state.name, {"selector_signature": None, "selector_review_after": None})
            self.state.notice(f"blocker-freed:{number}", f"Issue #{number} changed or has a reply from an authorised user; re-evaluating", warning=False)
        elif last > cursor:
            with self.state.db.write() as tx:
                tx.save_blocker(self.state.name, number, {"cursor": last})

    @staticmethod
    def observed_answer(observed: dict | None, complete) -> str | None:
        if observed and observed["state"]=="settled" and not observed["evidence"]:
            text=observed.get("text","")
            if complete(text):
                return text
        return None

    def selection_evidence_complete(self, tail: str, head_before: str | None) -> bool:
        """Read-only selection: a valid decision, a neutral checkout and an unchanged HEAD."""
        try:
            controller_protocol.selection_verdict(tail)
        except controller_base.ControllerError:
            return False
        return head_before is not None and self.checkout.checkout_neutral() and self.checkout.checkout_head()==head_before
