"""GitHub access of the controller: gh calls, the Project board, and issue, pull request, CI, tag and release reads."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
from datetime import datetime
from typing import Any

import release_policy as releases
import dco
import github_api
import controller_base

ISSUE_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/issues/(\d+)(?:$|[?#])")
PR_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:$|[?#])")


class _FilterRejected(Exception):
    """The host rejected the Project item status filter; only then is the unfiltered listing used."""


class _UnknownIssue(Exception):
    """GitHub answered NOT_FOUND for `repository.issue`: the Issue was deleted or transferred away."""


def _is_unknown_issue(payload: object) -> bool:
    """True only for GitHub's answer to a missing Issue: every error is NOT_FOUND on `repository.issue` and that
    Issue is null. Any other error, or a missing repository, is not this answer and fails closed."""
    if not isinstance(payload, dict) or not isinstance(payload.get("errors"), list) or not payload["errors"]:
        return False
    if not all(isinstance(e, dict) and e.get("type") == "NOT_FOUND" and e.get("path") == ["repository", "issue"]
               for e in payload["errors"]):
        return False
    repository = _dig(payload, "data", "repository")
    return isinstance(repository, dict) and "issue" in repository and repository["issue"] is None


def command(argv: list[str], *, cwd: Path | None = None, timeout=120, env: dict | None = None,
            input: str | None = None) -> str:
    if argv[:1] != ["gh"]:
        try:
            p = subprocess.run(argv, cwd=cwd, env=env, text=True, input=input, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise controller_base.ControllerError(f"Command failed: {shlex.join(argv)}: {exc}") from exc
        if p.returncode:
            raise controller_base.ControllerError(f"Command rc={p.returncode}: {shlex.join(argv)}: {p.stderr.strip()[:1600]}")
        return p.stdout
    rc, out, error = gh_call(argv, cwd=cwd, timeout=timeout, env=env, input=input)
    if rc:
        raise controller_base.GhCommandFailed(f"Command rc={rc}: {shlex.join(argv)}: {error[:1600]}", out)
    return out


def gh_call(argv: list[str], *, cwd: Path | None = None, timeout=120, env: dict | None = None,
            input: str | None = None) -> tuple[int, str, str]:
    """(rc, stdout, error text) of one gh call through the shared GitHub budget (see github_api.py).

    Raises GitHubRateLimited when GitHub throttled it, ControllerError when it could not run at all.
    """
    try:
        return github_api.API.run(argv, cwd=cwd, timeout=timeout, env=env, input=input)
    except github_api.RateLimited as exc:
        raise controller_base.GitHubRateLimited(exc.scope, exc.until, exc.reason, dispatched=exc.dispatched) from exc
    except github_api.CommandError as exc:
        raise controller_base.ControllerError(str(exc)) from exc


_GONE = re.compile(r"HTTP (404|410)\b|\b(404|410) Not Found\b|Not Found \(HTTP 404\)", re.I)


def _is_gone(exc: BaseException) -> bool:
    """True only when GitHub answered 404/410 for the resource (deleted or never existed)."""
    return bool(_GONE.search(str(exc)))


def gh_json(*args: str, timeout=180) -> Any:
    raw = command(["gh", *args], timeout=timeout)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise controller_base.ControllerError(f"GitHub CLI produced invalid JSON for {args[:3]}") from exc


def gh_api_pages(path: str, max_items=1000) -> list[dict]:
    data = gh_json("api", "--method", "GET", path, "--paginate", "--slurp", timeout=240)
    if not isinstance(data, list):
        raise controller_base.ControllerError("gh api pagination output is not an array")
    result = []
    for page in data:
        if not isinstance(page, list):
            raise controller_base.ControllerError("gh api returned a non-array page")
        result.extend(page)
        if len(result) > max_items:
            raise controller_base.ControllerError(f"GitHub collection exceeds safety limit {max_items}, refusing truncated selection")
    return result


def normalize_project_item(obj: dict, repo: str) -> dict | None:
    content = obj.get("content") or {}
    if not isinstance(content, dict) or (content.get("type") or "").lower() != "issue":
        return None
    url = content.get("url") or ""
    match = ISSUE_URL.match(url)
    if not match or f"{match.group(1)}/{match.group(2)}".lower() != repo.lower():
        return None
    status = str(obj.get("status") or "").strip() or "Backlog"
    return {"item_id":obj.get("id"), "number":int(match.group(3)),
            "title":str(content.get("title") or obj.get("title") or ""),
            "url":url, "status":status,
            "priority":str(obj.get("priority") or obj.get("Priority") or ""),
            # Digest only: lets the selector detect body edits without carrying text.
            "body_sha256":hashlib.sha256(str(content.get("body") or "").encode("utf-8")).hexdigest()}


def is_renovate(pr: dict, repo: str) -> bool:
    """Verified Renovate PR of this repository: genuine bot identity AND same-repository head.

    Branch names, logins and labels are untrusted text; they never establish identity.
    """
    return (releases.is_renovate_identity(pr.get("user"))
            and releases.same_repository_pr(pr, repo))


# Only objective project membership and terminal state are scheduler concerns.
# Backlog priority, ticket dependencies and work order belong to the orchestrator agent.
TERMINAL_PROJECT_STATUSES = {"done", "completed", "closed", "cancelled", "canceled", "archived"}
# Done-like Project statuses, in the order ProjectBoard.set_status("Done") prefers them.
DONE_PROJECT_STATUSES = ("done", "completed", "closed")
# GitHub's merge states that permit a merge. `unknown`, a missing or a new state is not permission: wait for a real one.
# `unstable` only says that some check is not green, and pr_ci_state already requires every reported check to pass.
MERGE_PERMITTED_STATES = ("clean", "unstable", "has_hooks")
# Server-side filter for the scheduler: exactly the controller's terminal statuses (no-status items stay).
ACTIVE_PROJECT_FILTER = "-status:" + ",".join(sorted(TERMINAL_PROJECT_STATUSES))


def _rejects_query_argument(error: dict) -> bool:
    """Only a schema validation error for this field and argument permits fallback."""
    declared_type = error.get("type")
    if declared_type is not None and declared_type != "argumentNotAccepted":
        return False
    code = _dig(error, "extensions", "code")
    if code not in (None, "argumentNotAccepted"):
        return False
    if (code == "argumentNotAccepted" and _dig(error, "extensions", "name") == "items"
            and _dig(error, "extensions", "argumentName") == "query"):
        return True
    return error.get("message") in ("Field 'items' doesn't accept argument 'query'",
                                    'Unknown argument "query" on field "ProjectV2.items".')


PROJECT_ITEM_FIELDS = """
  id
  type
  status: fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
  priority: fieldValueByName(name:"Priority"){... on ProjectV2ItemFieldSingleSelectValue{name} ... on ProjectV2ItemFieldTextValue{text} ... on ProjectV2ItemFieldNumberValue{number}}
  content{__typename ... on Issue{title url body}}"""
_PROJECT_ITEMS_QUERY = """query($owner:String!,$number:Int!,$after:String%s){
  repositoryOwner(login:$owner){... on ProjectV2Owner{projectV2(number:$number){
    items(first:100,after:$after%s){totalCount pageInfo{hasNextPage endCursor} nodes{%s}}}}}
  rateLimit{cost}}"""
PROJECT_ITEMS_QUERY = _PROJECT_ITEMS_QUERY % ("", "", PROJECT_ITEM_FIELDS)
FILTERED_PROJECT_ITEMS_QUERY = _PROJECT_ITEMS_QUERY % (",$q:String", ",query:$q", PROJECT_ITEM_FIELDS)
ISSUE_PROJECT_ITEMS_QUERY = """query($owner:String!,$name:String!,$number:Int!,$after:String){
  repository(owner:$owner,name:$name){issue(number:$number){
    projectItems(first:100,includeArchived:false,after:$after){totalCount pageInfo{hasNextPage endCursor}
      nodes{project{number owner{__typename ... on User{login} ... on Organization{login}}} %s}}}}
  rateLimit{cost}}""" % PROJECT_ITEM_FIELDS


def _dig(value, *keys):
    """Nested dict lookup that yields None for any missing or non-dict level."""
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def project_item_record(node: dict) -> dict:
    """The record shape `normalize_project_item` reads, built from one GraphQL ProjectV2Item node."""
    if not all(key in node for key in ("status", "priority", "content")):
        raise controller_base.ControllerError("malformed GitHub Project item")
    status, priority, content = node["status"], node["priority"], node["content"]
    item_type = node.get("type")
    if (item_type not in ("ISSUE", "PULL_REQUEST", "DRAFT_ISSUE", "REDACTED")
            or any(value is not None and not isinstance(value, dict) for value in (status, priority, content))):
        raise controller_base.ControllerError("malformed GitHub Project item")
    if content is not None:
        typename = content.get("__typename")
        if not isinstance(typename, str) or not typename:
            raise controller_base.ControllerError("malformed GitHub Project item content type")
        expected_type = {"Issue": "ISSUE", "PullRequest": "PULL_REQUEST", "DraftIssue": "DRAFT_ISSUE"}.get(typename)
        if expected_type is None or expected_type != item_type:
            raise controller_base.ControllerError("GitHub Project item type does not match its content")
    else:
        raise controller_base.ControllerError("GitHub Project item content is unavailable")
    status, priority = status or {}, priority or {}
    if typename == "Issue":
        url, title, body = content.get("url"), content.get("title"), content.get("body")
        match = ISSUE_URL.fullmatch(url) if isinstance(url, str) else None
        if (match is None or int(match.group(3)) <= 0
                or not isinstance(title, str) or not title.strip()
                or body is not None and not isinstance(body, str)):
            raise controller_base.ControllerError("malformed GitHub Project Issue content")
    if (status.get("name") is not None and not isinstance(status["name"], str)):
        raise controller_base.ControllerError("malformed GitHub Project item status")
    if any(value is not None and not isinstance(value, str) for value in (priority.get("name"), priority.get("text"))):
        raise controller_base.ControllerError("malformed GitHub Project item priority")
    if priority.get("number") is not None and (isinstance(priority["number"], bool)
                                                or not isinstance(priority["number"], (int, float))):
        raise controller_base.ControllerError("malformed GitHub Project item priority")
    return {"id": node["id"], "type": item_type, "status": status.get("name") or "",
            "priority": str(priority.get("name") or priority.get("text") or priority.get("number") or ""),
            "content": {"type": content["__typename"], "title": content.get("title"),
                        "url": content.get("url"), "body": content.get("body")}}


class GitHubProject:
    # Set False once this process found the host rejects the status filter (then unfiltered pages, per process).
    filter_supported: bool | None = None

    def __init__(self, repo: str, owner: str, number: int):
        self.repo, self.owner, self.number = repo, owner, number
        self.project_id = None
        self.status_field_id = None
        self.options = {}

    def ensure_metadata(self):
        view = gh_json("project", "view", str(self.number), "--owner", self.owner, "--format", "json")
        fields = gh_json("project", "field-list", str(self.number), "--owner", self.owner, "--format", "json")
        self.project_id = view.get("id")
        entry = next((f for f in fields.get("fields",[]) if f.get("name") == "Status"),None)
        if not self.project_id or not entry or not entry.get("id"):
            raise controller_base.ControllerError(f"Project {self.owner}/{self.number}: missing ID or Status field")
        self.status_field_id = entry["id"]
        self.options = {str(o["name"]).lower():o["id"] for o in entry.get("options",[]) if o.get("name") and o.get("id")}
        # Project workflows differ. Only field identity is essential; do not
        # require exact status vocabulary merely to schedule engineering work.

    def active_items(self) -> list[dict]:
        """Non-terminal items for scheduling. The server filters terminal statuses when the host supports it."""
        if self.filter_supported is not False:
            try:
                items = self._items(self._connection(FILTERED_PROJECT_ITEMS_QUERY,
                                                     {"owner": self.owner, "number": self.number,
                                                      "q": ACTIVE_PROJECT_FILTER},
                                                     ("repositoryOwner", "projectV2", "items")))
                GitHubProject.filter_supported = True
                return items
            except _FilterRejected:
                GitHubProject.filter_supported = False
                controller_base.LOG.info("GitHub Project %s/%s schema does not accept the items query argument; reading all items locally",
                         self.owner, self.number)
        nodes = self._connection(PROJECT_ITEMS_QUERY, {"owner": self.owner, "number": self.number},
                                 ("repositoryOwner", "projectV2", "items"))
        return [i for i in self._items(nodes) if i["status"].lower() not in TERMINAL_PROJECT_STATUSES]

    def all_items(self) -> list[dict]:
        """Every raw record of this project (terminal and foreign included), with no total ceiling.

        Records keep the shape `normalize_project_item` reads, so callers can still judge repository identity.
        """
        return self._records(self._connection(PROJECT_ITEMS_QUERY, {"owner": self.owner, "number": self.number},
                                              ("repositoryOwner", "projectV2", "items")))

    def item(self, number: int) -> dict | None:
        """This project's item for one Issue, including terminal items.

        Returns None when a complete read finds no item on this board or when GitHub reports the Issue as
        NOT_FOUND (deleted or transferred away). Ambiguous or malformed membership raises ControllerError.
        """
        owner, name = self.repo.split("/", 1)
        try:
            nodes = self._connection(ISSUE_PROJECT_ITEMS_QUERY, {"owner": owner, "name": name, "number": number},
                                     ("repository", "issue", "projectItems"))
        except _UnknownIssue:
            return None
        matches = []
        for node in nodes:
            project = node.get("project")
            project_number = _dig(project, "number")
            login = _dig(project, "owner", "login")
            if (type(project_number) is not int or project_number <= 0
                    or _dig(project, "owner", "__typename") not in ("User", "Organization")
                    or not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", login)):
                raise controller_base.ControllerError("GitHub Issue Project item has malformed project identity")
            if project_number == self.number and login.lower() == self.owner.lower():
                matches.append(node)
        if not matches:
            return None
        if len(matches) > 1:
            raise controller_base.ControllerError(f"Issue #{number} has several items in GitHub Project {self.owner}/{self.number}")
        record = project_item_record(matches[0])
        content = record["content"]
        if content["type"] != "Issue":
            raise controller_base.ControllerError("GitHub Project item has malformed Issue content")
        item = normalize_project_item(record, self.repo)
        if item is None or item["number"] != number:
            raise controller_base.ControllerError("GitHub Project item does not identify the requested Issue")
        return item

    def _records(self, nodes: list) -> list[dict]:
        records = []
        for node in nodes:
            if not isinstance(_dig(node, "id"), str):
                raise controller_base.ControllerError("malformed GitHub Project item")
            records.append(project_item_record(node))
        return records

    def _items(self, nodes: list) -> list[dict]:
        items = (normalize_project_item(record, self.repo) for record in self._records(nodes))
        return [item for item in items if item]

    def _connection(self, query: str, variables: dict, path: tuple) -> list:
        """Every distinct node of one GraphQL connection, or an error instead of partial data."""
        nodes: list[dict] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        expected_total = None
        after = None
        while True:
            try:
                data = self._graphql(query, {**variables, "after": after})
            except _UnknownIssue:
                if nodes or after is not None:
                    raise controller_base.ControllerError("GitHub Issue became unavailable during Project item pagination") from None
                raise
            conn = _dig(data, *path)
            if not isinstance(conn, dict):
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} or its Issue is missing")
            page, info, total = conn.get("nodes"), conn.get("pageInfo"), conn.get("totalCount")
            if (not isinstance(page, list) or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool)
                    or not isinstance(total, int) or isinstance(total, bool)):
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} returned malformed items")
            if expected_total is None:
                expected_total = total
            elif total != expected_total:
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} item count changed during pagination")
            if not page and info["hasNextPage"]:
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} returned an empty page with a next page")
            for node in page:
                if not isinstance(node, dict):
                    raise controller_base.ControllerError("GitHub Project returned a malformed item")
                node_id = _dig(node, "id")
                if not isinstance(node_id, str) or not node_id.strip():
                    raise controller_base.ControllerError("GitHub Project returned a malformed item ID")
                if node_id in seen_ids:
                    raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} repeated a Project item ID")
                seen_ids.add(node_id)
                nodes.append(node)
            if len(nodes) > total or (info["hasNextPage"] and len(nodes) == total):
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} item count disagrees with pagination")
            if not info["hasNextPage"]:
                if len(nodes) != total:
                    raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} item count {len(nodes)} != {total}")
                return nodes
            cursor = info.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} has a next page without a cursor")
            if cursor in seen_cursors:
                raise controller_base.ControllerError(f"GitHub Project {self.owner}/{self.number} repeated a pagination cursor")
            seen_cursors.add(cursor)
            after = cursor

    def _graphql(self, query: str, variables: dict) -> dict:
        """The `data` object of one GraphQL call. GitHub rate limits raise GitHubRateLimited, never ControllerError."""
        argv = ["gh", "api", "graphql", "-f", f"query={query}"]
        for key, value in variables.items():
            if value is not None:
                # Only integers use -F (typed JSON). Strings use -f: -F would turn a numeric or boolean-looking
                # owner or repo name (e.g. "2024", "true", "null") into a non-string.
                argv += ["-F" if isinstance(value, int) and not isinstance(value, bool) else "-f", f"{key}={value}"]
        failure: controller_base.ControllerError | None = None
        try:
            # `command` (not gh_call) so GraphQL reads take the same route as every other gh call. Throttling
            # arrives as GitHubRateLimited from the shared budget, which is a ControllerError: re-raise it first.
            out = command(argv, timeout=240)
        except controller_base.GitHubRateLimited:
            raise
        except controller_base.GhCommandFailed as exc:
            failure, out = exc, exc.stdout  # gh exits 1 on a GraphQL error but still prints GitHub's JSON answer
        except controller_base.ControllerError as exc:
            failure, out = exc, ""
        try:
            payload = json.loads(out)
        except ValueError:
            if failure is not None:
                raise controller_base.ControllerError("GitHub GraphQL command failed without a valid response") from None
            raise controller_base.ControllerError("GitHub GraphQL returned invalid JSON") from None
        if _is_unknown_issue(payload):
            raise _UnknownIssue()
        errors = payload.get("errors") if isinstance(payload, dict) else None
        error_list = errors if isinstance(errors, list) else []
        if (query == FILTERED_PROJECT_ITEMS_QUERY and error_list
                and all(isinstance(e, dict) and _rejects_query_argument(e) for e in error_list)):
            raise _FilterRejected() from None
        if failure is not None:
            raise controller_base.ControllerError("GitHub GraphQL command failed") from None
        if errors or not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise controller_base.ControllerError("GitHub GraphQL returned errors or missing data") from None
        cost = _dig(payload, "data", "rateLimit", "cost")
        if isinstance(cost, int) and not isinstance(cost, bool):
            github_api.API.add_points(cost)
        return payload["data"]

    def set_status(self, item:dict, status:str):
        if not item.get("item_id"):
            raise controller_base.ControllerError(f"Project item #{item['number']} has no item ID")
        if not self.project_id:
            self.ensure_metadata()
        option = self.options.get(status.lower())
        if not option and status.lower() == "in progress":
            option = next((self.options[x] for x in ("in progress", "doing", "active", "started") if x in self.options), None)
        if not option and status.lower() == "done":
            option = next((self.options[x] for x in DONE_PROJECT_STATUSES if x in self.options), None)
        if not option and status.lower()=="backlog":
            option = self.options.get("todo") or self.options.get("to do")
        if not option and status.lower()=="blocked":
            # Default GitHub Projects often have only Todo/In Progress/Done.
            controller_base.LOG.debug("%s #%s blocked; no optional Blocked column", self.repo,item["number"])
            return
        if not option:
            controller_base.LOG.info("%s #%s: no matching Project Status for %s; leaving custom column unchanged",
                     self.repo,item["number"],status)
            return
        command(["gh","project","item-edit","--id",item["item_id"],"--project-id",self.project_id,
                 "--field-id",self.status_field_id,"--single-select-option-id",option],timeout=120)
        controller_base.LOG.info("%s #%s status: %s -> %s",self.repo,item["number"],item["status"],status)


def issue_state(repo:str,number:int)->str:
    result = gh_json("api",f"repos/{repo}/issues/{number}")
    if result.get("pull_request"):
        raise controller_base.ControllerError(f"{repo}#{number} is a PR, not Issue")
    return str(result.get("state") or "").lower()


def renovate_prs(repo:str)->list[dict]:
    return sorted((p for p in gh_api_pages(f"repos/{repo}/pulls?state=open&per_page=100") if is_renovate(p, repo)),
                  key=lambda p:(p.get("created_at") or "",p["number"]))


MERGE_COMMITS_LIMIT = 250  # the pulls/{n}/commits endpoint returns at most 250 commits


def merge_message_body(repo: str, pr: dict, method: str, checkout: Path, operator: str | None) -> str | None:
    """Merge body with DCO sign-offs for `method`, or None when the method lets GitHub's default message stand.

    squash: the PR commits' sign-offs (in order) plus the operator, on GitHub's default body. merge: GitHub's default
    body plus the operator (the original commits keep their own). rebase: no body is sent and the operator is not
    needed, because GitHub replays the commits with their messages, sign-offs included, and an operator sign-off cannot
    be added without rewriting external commits.
    """
    if method == "rebase":
        return None
    if not operator:
        raise controller_base.ControllerError("DCO sign-off for the merge needs the operator's identity")
    number = pr["number"]
    default_body = _viewer_merge_body(repo, number, method)
    if method == "merge":
        return dco.operator_body(checkout, default_body=default_body, operator=operator)
    commits = gh_api_pages(f"repos/{repo}/pulls/{number}/commits?per_page=100")
    head = str((pr.get("head") or {}).get("sha") or "")
    if len(commits) >= MERGE_COMMITS_LIMIT:
        raise controller_base.ControllerError(f"PR #{number} has {len(commits)} or more commits; the commit list may be truncated, "
                              "refusing to squash without losing sign-offs")
    if not any(str(c.get("sha") or "") == head for c in commits):
        raise controller_base.ControllerError(f"PR #{number} commit list does not contain its head {head[:12]}; refusing to merge")
    messages = []
    for commit in commits:
        message = (commit.get("commit") or {}).get("message")
        if not isinstance(message, str):
            raise controller_base.ControllerError(f"PR #{number} commit list has no message for {str(commit.get('sha'))[:12]}")
        messages.append(message)
    return dco.merge_body(checkout, default_body=default_body, commit_messages=messages, operator=operator)


def _viewer_merge_body(repo: str, number: int, method: str) -> str:
    """GitHub's own default merge body for the viewer and method (honours the repository's message setting)."""
    owner, name = repo.split("/", 1)
    query = ("query($owner:String!,$repo:String!,$number:Int!,$method:PullRequestMergeMethod!){"
             "repository(owner:$owner,name:$repo){pullRequest(number:$number){"
             "viewerMergeBodyText(mergeType:$method)}}}")
    payload = gh_json("api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"repo={name}",
                      "-F", f"number={number}", "-f", f"method={method.upper()}")
    text = ((((payload.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("viewerMergeBodyText")
            if isinstance(payload, dict) and not payload.get("errors") else None)
    if not isinstance(text, str):
        raise controller_base.ControllerError(f"GitHub did not return the default merge body for PR #{number}")
    return text


def pr_data(repo: str, number: int, *, merged_fork_ok: bool = False) -> dict:
    """One PR. A fork head is refused, except for a merged PR when `merged_fork_ok` (release facts only): such a PR
    is simply not a verified Renovate PR, since releases.renovate_pr is False for any fork head."""
    data = gh_json("api", f"repos/{repo}/pulls/{number}")
    if not isinstance(data, dict) or data.get("number") != number:
        raise controller_base.ControllerError(f"Invalid PR response for {repo}#{number}")
    head_repo=((data.get("head") or {}).get("repo") or {}).get("full_name")
    fork = bool(head_repo) and head_repo.lower()!=repo.lower()
    if (fork and not (merged_fork_ok and data.get("merged_at"))) or (data.get("state")=="open" and not head_repo):
        raise controller_base.ControllerError(f"PR #{number} head must originate from existing repository {repo}")
    return data


def mergeable_state(pr: dict) -> str:
    return str(pr.get("mergeable_state") or "").lower()


def branch_divergence(pr: dict) -> str | None:
    """Only GitHub's explicit 'behind' or 'dirty' states prove base divergence.

    'unknown' (not computed yet) and every other state are NOT divergence.
    """
    state = mergeable_state(pr)
    return state if state in ("behind", "dirty") else None


def _gh_timestamp(value) -> datetime | None:
    """Parse GitHub's ISO-8601 UTC ('Z') timestamps; None when absent or unparsable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _latest_reopen(issue: dict, number: int) -> datetime | None:
    """Time of the Issue's latest reopen, or None if it was never reopened.

    Missing or malformed timeline metadata fails closed.
    """
    timeline = issue.get("timelineItems")
    total = timeline.get("totalCount") if isinstance(timeline, dict) else None
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        raise controller_base.ControllerError(f"Issue #{number} reopen history unavailable; reconcile its PR linkage manually")
    if total == 0:
        return None
    nodes = timeline.get("nodes")
    latest = nodes[-1] if isinstance(nodes, list) and nodes else None  # last:1 query
    stamp = _gh_timestamp(latest.get("createdAt") if isinstance(latest, dict) else None)
    if stamp is None:
        raise controller_base.ControllerError(f"Issue #{number} latest reopen has no parseable timestamp; reconcile its PR linkage manually")
    return stamp


def linked_issue_pr(repo: str, number: int) -> dict | None:
    """Use GitHub's actual closing references, not textual PR search results.

    A merged closing PR that predates the Issue's latest reopen is historical
    (the Issue was reopened after it, for example after a revert) and is ignored.
    A merged closing PR from the current attempt is still returned, so the code
    phase refuses it instead of retrofitting an externally merged change.
    """
    owner, name = repo.split("/", 1)
    query = """query($owner:String!,$repo:String!,$number:Int!){
      repository(owner:$owner,name:$repo){issue(number:$number){
        timelineItems(last:1,itemTypes:[REOPENED_EVENT]){totalCount nodes{... on ReopenedEvent{createdAt}}}
        closedByPullRequestsReferences(first:100,includeClosedPrs:true){
          nodes{number url state mergedAt headRefOid baseRefName isCrossRepository headRepository{nameWithOwner} mergeCommit{oid}}
          pageInfo{hasNextPage}}}}}"""
    payload = gh_json("api", "graphql", "-f", f"query={query}",
                      "-f", f"owner={owner}", "-f", f"repo={name}",
                      "-F", f"number={number}")
    if not isinstance(payload, dict) or payload.get("errors"):
        raise controller_base.ControllerError(f"GitHub could not verify closing PR links for Issue #{number}")
    issue = ((payload.get("data") or {}).get("repository") or {}).get("issue")
    if not isinstance(issue, dict):
        raise controller_base.ControllerError(f"Issue #{number} has no verifiable GitHub PR linkage")
    refs = issue.get("closedByPullRequestsReferences") or {}
    if (refs.get("pageInfo") or {}).get("hasNextPage"):
        raise controller_base.ControllerError(f"Too many PR links for Issue #{number}; cannot select safely")
    candidates = refs.get("nodes") or []
    if not isinstance(candidates, list):
        raise controller_base.ControllerError("Malformed GitHub issue PR linkage")
    candidates = [p for p in candidates if p and p.get("baseRefName")]
    # An outsider's fork PR may carry a closing reference too. Ignore it BEFORE
    # the ambiguity/selection logic so it can neither block nor impersonate.
    own = []
    for p in candidates:
        head = (p.get("headRepository") or {}).get("nameWithOwner") or ""
        if p.get("isCrossRepository") is not False or head.lower() != repo.lower():
            controller_base.LOG.debug("Ignoring closing PR #%s from another repository (head %r) for %s#%s",
                        p.get("number"), head or "unknown", repo, number)
            continue
        own.append(p)
    candidates = own
    active = [p for p in candidates if p.get("state") == "OPEN"]
    if len(active) > 1:
        raise controller_base.ControllerError(f"Issue #{number} has multiple open closing PRs; refusing ambiguous merge")
    merged = [p for p in candidates if p.get("state") == "MERGED"]
    if not merged:
        return active[0] if active else None
    reopened_at = _latest_reopen(issue, number)
    current = list(active)
    for p in merged:
        merged_at = _gh_timestamp(p.get("mergedAt"))
        if merged_at is None:
            raise controller_base.ControllerError(f"Merged PR #{p.get('number')} for Issue #{number} has no parseable mergedAt; reconcile PR linkage manually")
        if reopened_at is None or merged_at > reopened_at:
            current.append(p)
        elif merged_at == reopened_at:
            raise controller_base.ControllerError(f"Merged PR #{p.get('number')} and Issue #{number} reopen share one timestamp; chronology is ambiguous, reconcile PR linkage manually")
        else:
            controller_base.LOG.info("Ignoring PR #%s merged before Issue #%s was reopened (historical)", p.get("number"), number)
    if len(current) > 1:
        numbers = ", ".join(f"#{p.get('number')}" for p in current)
        raise controller_base.ControllerError(f"Issue #{number} has multiple current closing PRs ({numbers}); reconcile PR linkage manually")
    return current[0] if current else None


def pr_ci_state(repo: str, number: int, required_check: str = "required", *, missing_is_failed=False,
                gated_check: str | None = None) -> str:
    """Inspect real GitHub check results. gh exits 8 while checks are pending.

    `gated_check` names a check that waits on a time gate rather than on CI (Renovate's stability days). When it is
    the only check still pending and the required check passed, the result is "gated". A failure still wins.
    """
    rc, out, error = gh_call(["gh", "pr", "checks", str(number), "--repo", repo,
                              "--json", "name,bucket,workflow"], timeout=120)
    if rc not in (0, 1, 8):
        raise controller_base.ControllerError(f"Cannot inspect PR #{number} CI: {error[:400]}")
    if not out.strip():
        if "no checks" in error.lower():
            return "failed" if missing_is_failed else "pending"
        raise controller_base.ControllerError(f"PR #{number} checks unavailable: {error[:400]}")
    try:
        rows = json.loads(out)
    except json.JSONDecodeError as exc:
        raise controller_base.ControllerError(f"Invalid PR #{number} check results") from exc
    if not isinstance(rows, list):
        raise controller_base.ControllerError(f"Invalid PR #{number} check list")
    # 'required' is the aggregate project CI gate. A
    # green optional check must not substitute for this gate.
    essential = [r for r in rows if str(r.get("name", "")).lower() == required_check.lower()]
    if not essential:
        return "failed" if missing_is_failed else "pending"  # Missing CI never counts as green.
    buckets = [str(r.get("bucket") or "").lower() for r in rows]
    if "fail" in buckets or "cancel" in buckets:
        return "failed"
    if all(b in ("pass", "skipping") for b in buckets) and all(
            str(r.get("bucket") or "").lower() == "pass" for r in essential):
        return "passed"
    still_running = [r for r in rows if str(r.get("bucket") or "").lower() not in ("pass", "skipping")]
    if gated_check and all(str(r.get("bucket") or "").lower() == "pass" for r in essential) and still_running and all(
            str(r.get("name", "")).lower() == gated_check.lower() for r in still_running):
        return "gated"
    return "pending"


def pr_check_summary(repo: str, number: int) -> str:
    """Bounded, untrusted-data text of the PR's current check rows, for the wait assessment prompt."""
    rc, out, error = gh_call(["gh", "pr", "checks", str(number), "--repo", repo, "--json",
                              "name,bucket,state,workflow,startedAt,completedAt,link,description"], timeout=120)
    if rc not in (0, 1, 8):
        raise controller_base.ControllerError(f"Cannot inspect PR #{number} checks: {error[:400]}")
    try:
        rows = json.loads(out) if out.strip() else []
    except json.JSONDecodeError as exc:
        raise controller_base.ControllerError(f"Invalid PR #{number} check results") from exc
    if not isinstance(rows, list):
        raise controller_base.ControllerError(f"Invalid PR #{number} check list")
    lines = []
    for row in rows[:40]:
        if isinstance(row, dict):
            # External status text must not start a line: a newline could forge a line-start AUTOCONTROLLER_CI_WAIT verdict.
            fields = [" ".join(str(row.get(k) or "").split())[:160] for k in
                      ("name", "bucket", "state", "workflow", "startedAt", "completedAt", "link", "description")]
            lines.append(" | ".join(fields))
    text = "\n".join(lines) or "(no check rows reported)"
    return text[:2000] + (" ...(truncated)" if len(text) > 2000 else "")


def repair_pr(repo: str, original_number: int) -> dict | None:
    """Find only a repair PR carrying the controller-requested reference."""
    candidates = gh_api_pages(f"repos/{repo}/pulls?state=open&per_page=100")
    marker = re.compile(rf"(?m)^Autocontroller-Repair-For:\s*#{original_number}\s*$")
    # Fork PR bodies are untrusted: only same-repository heads may be repair PRs.
    matching = [p for p in candidates if p.get("number") != original_number
                and releases.same_repository_pr(p, repo)
                and marker.search(p.get("body") or "")]
    if len(matching) > 1:
        raise controller_base.ControllerError("Multiple repair PRs match the same original PR")
    return matching[0] if matching else None


def tag_target(repo: str, tag: str) -> str | None:
    """Resolve remote lightweight/annotated Git tag; distinguish 404 from API failure."""
    if not releases.version(tag):
        raise controller_base.ControllerError(f"Not a valid stable SemVer tag: {tag}")
    try:
        ref=gh_json("api",f"repos/{repo}/git/ref/tags/{tag}")
    except controller_base.ControllerError as exc:
        if re.search(r"(?:HTTP 404|404 Not Found|Not Found \(HTTP 404\))",str(exc),re.I):
            return None
        raise
    obj=ref.get("object") or {}
    if obj.get("type")=="commit":
        return obj.get("sha")
    if obj.get("type")=="tag":
        data=gh_json("api",f"repos/{repo}/git/tags/{obj.get('sha')}")
        nested=data.get("object") or {}
        if nested.get("type")=="commit":
            return nested.get("sha")
    raise controller_base.ControllerError(f"Unexpected remote tag object for {tag}")


def push_annotated_tag(repo: str, tag: str, sha: str, message: str):
    # Defense in depth: the tag message is the release notes, so an empty or placeholder message never ships.
    # Checked before any API read or write.
    if not releases.notes_content(message):
        raise controller_base.ControllerError(f"release notes for {tag} have no meaningful content; refusing to push the tag")
    existing=tag_target(repo,tag)
    if existing:
        if existing!=sha:
            raise controller_base.ControllerError(f"Existing tag {tag} points at {existing}, expected {sha}")
        return  # Retrying after crash; never rewrite or move a tag.
    tag_obj=gh_json("api","--method","POST",f"repos/{repo}/git/tags",
                    "-f",f"tag={tag}","-f",f"message={message}",
                    "-f",f"object={sha}","-f","type=commit")
    object_sha=tag_obj.get("sha")
    if not re.fullmatch(r"[a-fA-F0-9]{40}",str(object_sha or "")):
        raise controller_base.ControllerError("GitHub did not return annotated tag object SHA")
    try:
        gh_json("api","--method","POST",f"repos/{repo}/git/refs",
                "-f",f"ref=refs/tags/{tag}","-f",f"sha={object_sha}")
    except controller_base.ControllerError:
        if tag_target(repo,tag)!=sha:
            raise
    if tag_target(repo,tag)!=sha:
        raise controller_base.ControllerError("Tag push not verified at requested commit")


def published_release(repo: str, tag: str) -> dict | None:
    try:
        result=gh_json("api",f"repos/{repo}/releases/tags/{tag}")
    except controller_base.ControllerError as exc:
        if re.search(r"(?:HTTP 404|404 Not Found|Not Found \(HTTP 404\))",str(exc),re.I):
            return None
        raise
    if result.get("draft") or result.get("prerelease") or not result.get("published_at"):
        return None
    return result


def main_ci_verdict(repo: str, sha: str, workflow_file: str = "required.yml") -> str:
    """The push run state for the exact commit: "missing" (no run), "pending" (unfinished), "passed" or "failed"."""
    if not re.fullmatch(r"[a-fA-F0-9]{40}", sha or ""):
        raise controller_base.ControllerError("Merged PR has no valid merge commit SHA")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",workflow_file):
        raise controller_base.ControllerError("Invalid required workflow filename")
    runs = gh_json("api", f"repos/{repo}/actions/workflows/{workflow_file}/runs"
                   f"?head_sha={sha}&event=push&per_page=50")
    rows = runs.get("workflow_runs")
    if not isinstance(rows, list):
        raise controller_base.ControllerError(f"Cannot verify {workflow_file} on main")
    rows = [r for r in rows if r.get("head_sha") == sha and r.get("event") == "push"]
    if not rows:
        return "missing"
    latest = max(rows, key=lambda r: (r.get("run_number", 0),r.get("run_attempt", 0),r.get("id",0)))
    if latest.get("status") != "completed":
        return "pending"
    return "passed" if latest.get("conclusion") == "success" else "failed"


def main_ci_state(repo: str, sha: str, workflow_file: str = "required.yml", *, missing_is_failed=False) -> str:
    """Validate a successful push run for the exact merged commit, never old main."""
    state = main_ci_verdict(repo, sha, workflow_file)
    if state == "missing":
        return "failed" if missing_is_failed else "pending"
    return state


def viewer() -> dict:
    """Authenticated GitHub account. Identity is the numeric id; logins are never proof."""
    data=gh_json("api","user")
    if not isinstance(data,dict) or isinstance(data.get("id"),bool) or not isinstance(data.get("id"),int) \
       or not isinstance(data.get("login"),str) or not data["login"]:
        raise controller_base.ControllerError("Cannot verify the authenticated GitHub account")
    return {"id":data["id"],"login":data["login"]}


def base_head(repo: str, branch_name: str) -> str:
    branch=gh_json("api",f"repos/{repo}/branches/{branch_name}")
    head=branch.get("commit",{}).get("sha") if isinstance(branch,dict) else None
    if not re.fullmatch(r"[a-fA-F0-9]{40}",str(head or "")):
        raise controller_base.ControllerError(f"Cannot read base branch head of {repo}")
    return head


def repo_readable(repo: str) -> bool:
    """One read of the repository itself: True only when GitHub answers for it. Any error reads as unreadable."""
    try:
        return isinstance(gh_json("api", f"repos/{repo}"), dict)
    except controller_base.GitHubRateLimited:
        raise
    except Exception:
        return False
