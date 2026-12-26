"""STAND-IN GitHub for the offline E2E acceptance suite (not GitHub).

One JSON file per world holds several repositories, their Projects, Issues,
PRs, checks, workflow runs, comments, tags and releases. Every call is guarded
by an fcntl lock so the in-process controller and the fake agent subprocess
see one consistent store.

Only argv shapes that the real controller emits are modelled. Anything else
raises UnmodelledCall, so an unmodelled GitHub invocation is visible.
Every mutating call is recorded in `mutations` with its actor.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import importlib.util
import json
import re
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('e2e_ctl', str(ROOT / 'autonomy-controller.py'))
ctl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ctl)
import controller_base  # noqa: E402
import controller_github  # noqa: E402

REQUIRED_WORKFLOW = 'required.yml'
# Live GitHub: `projectV2` exists only under `... on ProjectV2Owner`, never directly on RepositoryOwner.
OWNER_PROJECT_FIELD = re.compile(r'\.\.\.\s*on\s+ProjectV2Owner\s*\{\s*projectV2\(')
RENOVATE_USER = {'login': 'renovate[bot]', 'type': 'Bot', 'id': 29139614}
# A native release workflow that publishes on a stable tag push (the shape the readiness check accepts).
TAG_RELEASE_WORKFLOW = 'on:\n  push:\n    tags: ["v*.*.*"]\njobs:\n  release:\n    runs-on: ubuntu-24.04\n'


class UnmodelledCall(AssertionError):
    """A GitHub invocation the fake does not model. Always a test-visible failure."""


class _GhFailure(ctl.ControllerError):
    """A modelled gh rc=1 failure that keeps gh's stdout (the GraphQL JSON answer)."""

    def __init__(self, message: str, stdout: str):
        super().__init__(message)
        self.message, self.stdout = message, stdout


def notes_reply(prompt: str) -> str:
    """A valid AI reply for the release-notes call: an introduction, then one Fixes line per PR in the prompt's
    evidence, all referenced."""
    evidence = json.loads(prompt[prompt.index('Evidence (JSON):') + len('Evidence (JSON):'):])
    lines = [f'- {pr["title"]} (#{pr["number"]})' for pr in evidence['pull_requests']]
    return 'Notes for this release.\n\n## Fixes\n' + '\n'.join(lines) + '\n'


def renovate_commit(sha: str, message: str = 'chore(deps): update dependency example to v2') -> dict:
    """A PR commit row as GitHub reports one created and signed through the API by the Renovate App."""
    return {'sha': sha, 'author': dict(RENOVATE_USER), 'parents': [{'sha': '0' * 40}],
            'committer': {'login': 'web-flow', 'type': 'User', 'id': 19864447},
            'commit': {'message': message, 'verification': {'verified': True, 'reason': 'valid'}}}


def pushed_commit(sha: str, user: dict | None = None, message: str = 'feat: change') -> dict:
    """A PR commit row for an ordinary unsigned `git push`; `user` is whatever account the free-text email maps to.
    `message` is the full commit message as the commits listing returns it (trailers included)."""
    user = user or {'login': 'example-dev', 'type': 'User', 'id': 3003}
    return {'sha': sha, 'author': dict(user), 'committer': dict(user), 'parents': [{'sha': '0' * 40}],
            'commit': {'message': message, 'verification': {'verified': False, 'reason': 'unsigned'}}}


def _sha(*parts: str) -> str:
    return hashlib.sha1('|'.join(parts).encode()).hexdigest()


def _not_found(argv: list[str]) -> Exception:
    return ctl.ControllerError(f"Command rc=1: {' '.join(argv)}: gh: Not Found (HTTP 404)")


def tree_of(sha: str) -> str:
    """Deterministic git tree of a fake commit. Tests and the scripted oracle use the same value."""
    return _sha('tree', sha)


def _known_commit(d: dict, sha: str) -> bool:
    """A commit the fake GitHub knows: a PR head, a merge commit or a default-branch head."""
    for r in d['repos'].values():
        if sha == r['main_sha'] or any(p['head']['sha'] == sha or p['merge_commit_sha'] == sha
                                       for p in r['prs'].values()):
            return True
    return False


class FakeGitHub:
    """File-backed, lock-guarded fake. Construct once per world; share the path with agents."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + '.lock')
        # flock serialises processes; this lock serialises threads of one process
        # (flock is per open file description and is not a thread-level guarantee).
        self._thread_lock = threading.RLock()
        self._lose_responses: list[str] = []   # argv fragments whose next mutation loses its reply
        if not self.path.exists():
            self._write({'repos': {}, 'projects': {}, 'users': {}, 'mutations': [], 'reads': 0,
                         'next_id': 1000})

    # ----- storage ---------------------------------------------------------
    def _write(self, doc: dict):
        tmp = self.path.with_name(self.path.name + '.tmp')
        tmp.write_text(json.dumps(doc, sort_keys=True), encoding='utf-8')
        tmp.replace(self.path)

    def _txn(self, change):
        """Run `change(doc)` under an exclusive lock; persist the mutated document."""
        with self._thread_lock, self.lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            doc = json.loads(self.path.read_text(encoding='utf-8'))
            out = change(doc)
            self._write(doc)
            return out

    def read(self) -> dict:
        return self._txn(lambda d: json.loads(json.dumps(d)))

    def _id(self, doc: dict) -> int:
        doc['next_id'] += 1
        return doc['next_id']

    # One deterministic, strictly increasing clock per world. Every GitHub-side
    # event (issue reopen, PR merge) takes the next tick, so event order in the
    # fake always matches the order in which the calls happened.
    _CLOCK_BASE = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)

    def _tick(self, doc: dict) -> str:
        doc['clock'] = doc.get('clock', 0) + 1
        return (self._CLOCK_BASE + timedelta(seconds=doc['clock'])).strftime('%Y-%m-%dT%H:%M:%SZ')

    # ----- world building (test-side) ----------------------------------------
    def add_repo(self, repo: str, *, default_branch: str = 'main', viewer: str = 'example-owner'):
        def change(d):
            d['repos'][repo] = {'default_branch': default_branch, 'issues': {}, 'prs': {}, 'tags': {},
                                'tag_objects': {}, 'comments': {}, 'runs': [], 'releases': {},
                                'main_sha': _sha('main', repo, '0'), 'workflows': ['required.yml', 'release.yml'],
                                'release_workflow_ok': True, 'labels': ['release-blocker']}
        self._txn(change)

    def set_workflow(self, repo: str, name: str, *, state: str | None = None, removed: bool | None = None,
                     content: str | None = None, fault: str | None = None, omit_state: bool | None = None):
        """Test-side: change one workflow file. `removed=True` deletes it from the default branch (404 at the
        workflow and contents endpoints), `removed=False` restores it, None leaves it. `state` sets its GitHub
        state, `content` replaces the file text, `fault` makes the workflow endpoint fail with that text.
        `omit_state=True` makes the workflow answer lack its `state` field (malformed), False restores it.
        `state='deleted'` with `removed=True` models a registered workflow whose file is gone: the workflow
        endpoint still answers (state `deleted`) and only the contents endpoint 404s."""
        def change(d):
            r = d['repos'][repo]
            if state is not None:
                r.setdefault('workflow_state', {})[name] = state
            if omit_state is not None:
                omitted = r.setdefault('workflow_state_omitted', [])
                if omit_state and name not in omitted:
                    omitted.append(name)
                if not omit_state and name in omitted:
                    omitted.remove(name)
            if removed is not None:
                gone = r.setdefault('workflow_removed', [])
                if removed and name not in gone:
                    gone.append(name)
                if not removed and name in gone:
                    gone.remove(name)
                # A deleted-but-registered workflow stays listed (state 'deleted' answers at the workflow endpoint).
                if removed and state != 'deleted' and name in r['workflows']:
                    r['workflows'].remove(name)
                if not removed and name not in r['workflows']:
                    r['workflows'].append(name)
            if content is not None:
                r.setdefault('workflow_content', {})[name] = content
            if fault is not None:
                r.setdefault('workflow_fault', {})[name] = fault
        self._txn(change)

    def set_repo_unreadable(self, repo: str, unreadable: bool = True):
        """Test-side: the repository itself answers 404 (its own items are unchanged)."""
        self._txn(lambda d: d['repos'][repo].__setitem__('unreadable', unreadable))

    def add_commits_after(self, repo: str, base_sha: str, commits: list[tuple[str, list[int]]]):
        """Test-side: commits on main after `base_sha`, each (sha, PR numbers it is attributed to). An empty PR list
        is a direct commit. `commits/<sha>/pulls` answers from this list; compare lists it too."""
        def change(d):
            r = d['repos'][repo]
            history = r.setdefault('history', {})
            rows = [{'sha': sha, 'pulls': list(pulls)} for sha, pulls in commits]
            history[base_sha] = rows
            r['main_sha'] = rows[-1]['sha'] if rows else base_sha
        self._txn(change)

    def set_labels(self, repo: str, names: tuple):
        """Test-side: the repository's label catalog (GitHub lists no Issues for a label that is absent)."""
        self._txn(lambda d: d['repos'][repo].__setitem__('labels', list(names)))

    def add_project(self, repo: str, owner: str, number: int, statuses=('Backlog', 'In Progress', 'Review', 'Done')):
        def change(d):
            d['projects'][f'{owner}/{number}'] = {'repo': repo, 'id': f'PVT_{owner}_{number}', 'owner': owner,
                                                  'number': number, 'field_id': f'FLD_{number}',
                                                  'options': {s: f'OPT_{number}_{i}' for i, s in enumerate(statuses)},
                                                  'items': {}}
        self._txn(change)

    def add_issue(self, repo: str, *, title: str, body: str = '', state: str = 'open',
                  project: str | None = None, status: str = 'Backlog',
                  association: str = 'OWNER', author: dict | None = None,
                  labels: tuple = ()) -> int:
        def change(d):
            r = d['repos'][repo]
            n = max([int(k) for k in r['issues']] + [0]) + 1
            # Like GitHub, applying a label creates it in the repository's catalog when absent.
            r['labels'] = sorted(set(r.get('labels', [])) | set(labels))
            r['issues'][str(n)] = {'number': n, 'title': title, 'body': body, 'state': state,
                                   'author_association': association,
                                   'user': author or {'login': 'example-author', 'type': 'User', 'id': 2002},
                                   'labels': [{'name': x} for x in labels], 'milestone': None, 'assignees': [], 'comments': 0,
                                   'html_url': f'https://github.com/{repo}/issues/{n}'}
            if project:
                p = d['projects'][project]
                p['items'][str(n)] = {'item_id': f'PVTI_{repo}_{n}', 'status': status}
            return n
        return self._txn(change)

    def add_done_issues(self, repo: str, project: str, count: int):
        """Test-side bulk load: `count` closed Issues, each already Done on `project` (one store write)."""
        def change(d):
            r = d['repos'][repo]
            p = d['projects'][project]
            for n in range(1, count + 1):
                r['issues'][str(n)] = {'number': n, 'title': f'Done {n}', 'body': f'done {n}', 'state': 'closed',
                                       'author_association': 'OWNER',
                                       'user': {'login': 'example-author', 'type': 'User', 'id': 2002},
                                       'labels': [], 'milestone': None, 'assignees': [], 'comments': 0,
                                       'html_url': f'https://github.com/{repo}/issues/{n}'}
                p['items'][str(n)] = {'item_id': f'PVTI_{repo}_{n}', 'status': 'Done'}
        self._txn(change)

    def set_outage(self, on: bool):
        """Test-side switch read by every gh call (controller and agent alike), persisted in the store."""
        self._txn(lambda d: d.__setitem__('outage', bool(on)))

    def _outage_active(self) -> bool:
        return bool(self.read().get('outage'))

    def set_issue_state(self, repo: str, n: int, state: str, state_reason: str | None = None):
        # Like the PATCH path: a close without a reason is completed; an open Issue has no reason.
        if state_reason is None and state == 'closed':
            state_reason = 'completed'
        self._txn(lambda d: d['repos'][repo]['issues'][str(n)].update(state=state, state_reason=state_reason))

    def fail_next(self, fragment: str, times: int = 1):
        """Test-side: the next `times` mutating gh calls whose argv contains `fragment` fail before applying."""
        self._txn(lambda d: d.setdefault('faults', []).append({'match': fragment, 'times': times}))

    def set_project_status(self, project: str, n: int, status: str):
        self._txn(lambda d: d['projects'][project]['items'][str(n)].__setitem__('status', status))

    def add_pr(self, repo: str, *, title: str, body: str, head_sha: str, head_repo: str | None = None,
               head_ref: str = 'feature', user: dict | None = None, draft: bool = False,
               commits: list[dict] | None = None, default_body: str | None = None) -> int:
        """Without `commits` the head is an ordinary pushed commit, so a Renovate PR is not the original candidate.
        `default_body` is GitHub's default squash/merge body for this PR (the fake's stand-in otherwise)."""
        def change(d):
            r = d['repos'][repo]
            n = max([int(k) for k in r['prs']] + [int(k) for k in r['issues']] + [0]) + 1
            head_repo_name = head_repo or repo
            r['prs'][str(n)] = {'number': n, 'title': title, 'body': body, 'state': 'open',
                                'merged_at': None, 'merge_commit_sha': None, 'draft': draft,
                                'head': {'sha': head_sha, 'ref': head_ref,
                                         'repo': {'full_name': head_repo_name}},
                                'base': {'ref': 'main', 'repo': {'full_name': repo}},
                                'user': user or {'login': 'example-dev', 'type': 'User', 'id': 3003},
                                'labels': [], 'checks': {}, 'html_url': f'https://github.com/{repo}/pull/{n}'}
            if commits is not None:
                r['prs'][str(n)]['commits'] = commits
            if default_body is not None:
                r['prs'][str(n)]['default_body'] = default_body
            return n
        return self._txn(change)

    def set_head(self, repo: str, n: int, sha: str, commits: list[dict]):
        """A push or force-push to the PR branch: the new head and the PR's commit list after it."""
        def change(d):
            pr = d['repos'][repo]['prs'][str(n)]
            pr['head']['sha'] = sha
            pr['commits'] = commits
        self._txn(change)

    def set_mergeable_state(self, repo: str, n: int, state: str):
        self._txn(lambda d: d['repos'][repo]['prs'][str(n)].__setitem__('mergeable_state', state))

    def set_draft(self, repo: str, n: int, draft: bool):
        self._txn(lambda d: d['repos'][repo]['prs'][str(n)].__setitem__('draft', draft))

    def set_pr_merged(self, repo: str, n: int):
        """Test-side: the original PR merged (red main), the state a repair runs from."""
        def change(d):
            pr = d['repos'][repo]['prs'][str(n)]
            pr.update(state='closed', merged_at=self._tick(d), merge_commit_sha=_sha('merged', repo, str(n)))
        self._txn(change)

    def set_checks(self, repo: str, n: int, sha: str, rows: list[dict]):
        def change(d):
            d['repos'][repo]['prs'][str(n)]['checks'][sha] = rows
        self._txn(change)

    def set_run(self, repo: str, sha: str, status: str, conclusion: str | None = None):
        def change(d):
            runs = d['repos'][repo]['runs']
            for run in runs:
                if run['head_sha'] == sha and run['event'] == 'push':
                    run.update(status=status, conclusion=conclusion)
                    return
            raise AssertionError(f'no push run for {sha}')
        self._txn(change)

    def settle_ci(self, repo: str):
        """Fake CI provider: green required check on every open PR head, green push run on every merge.

        Scenarios that need red or pending CI set those states explicitly and do not call this.
        Only missing states are filled in; an explicit state is never overwritten.
        """
        def change(d):
            r = d['repos'][repo]
            for pr in r['prs'].values():
                if pr['state'] == 'open' and not pr['draft']:
                    pr['checks'].setdefault(pr['head']['sha'], [{'name': 'required', 'bucket': 'pass'}])
                if pr['merge_commit_sha']:
                    sha = pr['merge_commit_sha']
                    if not any(x['head_sha'] == sha and x['event'] == 'push' for x in r['runs']):
                        r['runs'].append({'id': self._id(d), 'run_number': len(r['runs']) + 1,
                                          'run_attempt': 1, 'head_sha': sha, 'event': 'push',
                                          'status': 'completed', 'conclusion': 'success'})
        self._txn(change)

    def add_comment(self, repo: str, issue: int, body: str, login: str, user_id: int = 4004) -> int:
        def change(d):
            r = d['repos'][repo]
            cid = self._id(d)
            r['comments'].setdefault(str(issue), []).append(
                {'id': cid, 'body': body, 'user': {'login': login, 'type': 'User', 'id': user_id}})
            return cid
        return self._txn(change)

    def add_owner_comment(self, repo: str, issue: int, body: str, *, user_id: int, login: str = 'example-owner',
                          created_at: str | None = None, updated_at: str | None = None) -> int:
        """Test-side: a comment with an arbitrary author id/login and explicit timestamps (defaults to now-ish clock)."""
        def change(d):
            r = d['repos'][repo]
            cid = self._id(d)
            stamp = created_at or self._tick(d)
            r['comments'].setdefault(str(issue), []).append(
                {'id': cid, 'body': body, 'user': {'login': login, 'type': 'User', 'id': user_id},
                 'created_at': stamp, 'updated_at': updated_at or stamp})
            return cid
        return self._txn(change)

    def set_viewer(self, repo: str, *, login: str = 'example-controller', user_id: int = 8008):
        """Test-side: the authenticated account `gh api user` returns for this world."""
        self._txn(lambda d: d.setdefault('viewer', {}).update({'login': login, 'id': user_id, 'type': 'User'}))

    def set_workflow_runs(self, repo: str, workflow: str, rows: list[dict], jobs: dict | None = None):
        """Test-side: runs of a workflow file, with optional job listings keyed by run id."""
        def change(d):
            r = d['repos'][repo]
            r.setdefault('wf_runs', {})[workflow] = rows
            r.setdefault('run_jobs', {}).update({str(k): v for k, v in (jobs or {}).items()})
        self._txn(change)

    def set_search_lag(self, repo: str, number: int, lagging: bool):
        """Test-side: hide (or show) a merged PR from the merged-PR search index while it stays readable."""
        def change(d):
            lag = set(d['repos'][repo].get('search_lag', []))
            (lag.add if lagging else lag.discard)(number)
            d['repos'][repo]['search_lag'] = sorted(lag)
        self._txn(change)

    def set_tree(self, repo: str, sha: str, files: dict):
        """Test-side: the files of commit `sha` (path -> text) that its git tree and blobs answer."""
        self._txn(lambda d: d['repos'][repo].setdefault('trees', {}).__setitem__(sha, files))

    def set_compare_files(self, repo: str, files: list[dict]):
        """Test-side: the `files` list the compare endpoint returns for this repository (absent unless set)."""
        self._txn(lambda d: d['repos'][repo].__setitem__('compare_files', files))

    def set_advisory(self, ident: str, severity: str):
        """Test-side: a global advisory with a severity (GHSA or CVE identifier)."""
        self._txn(lambda d: d.setdefault('advisories', {}).__setitem__(ident.lower(), {'severity': severity}))

    def add_push_run(self, repo: str, sha: str, status: str, conclusion: str | None = None):
        """Test-side: a required.yml push run for an exact commit (e.g. a release candidate on main)."""
        def change(d):
            runs = d['repos'][repo]['runs']
            runs.append({'id': self._id(d), 'run_number': len(runs) + 1, 'run_attempt': 1,
                         'head_sha': sha, 'event': 'push', 'status': status, 'conclusion': conclusion})
        self._txn(change)

    def set_tag(self, repo: str, tag: str, sha: str):
        """Test-side: a lightweight tag already exists on the remote (for collision cases)."""
        self._txn(lambda d: d['repos'][repo]['tags'].__setitem__(tag, sha))

    def add_merged_pr(self, repo: str, *, days_ago: float, user: dict, title: str = 'chore: deps',
                      labels: tuple = ()) -> int:
        """Test-side: a PR already merged into main `days_ago` days ago (for maintenance checks)."""
        merged = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')

        def change(d):
            r = d['repos'][repo]
            n = max([int(k) for k in r['prs']] + [int(k) for k in r['issues']] + [0]) + 1
            r['prs'][str(n)] = {'number': n, 'title': title, 'body': '', 'state': 'closed',
                                'merged_at': merged, 'merge_commit_sha': _sha('merged', repo, str(n)),
                                'draft': False,
                                'head': {'sha': _sha('head', repo, str(n)), 'ref': f'pr-{n}',
                                         'repo': {'full_name': repo}},
                                'base': {'ref': 'main', 'repo': {'full_name': repo}},
                                'user': user, 'labels': [{'name': x} for x in labels], 'checks': {},
                                'html_url': f'https://github.com/{repo}/pull/{n}'}
            return n
        return self._txn(change)

    def set_release(self, repo: str, tag: str, *, assets=(), published: bool = True, days_ago: float = 1,
                    body: str = ''):
        published_at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')

        def change(d):
            previous = d['repos'][repo]['releases'].get(tag) or {}
            rid = previous.get('id') or self._id(d)
            d['repos'][repo]['releases'][tag] = {
                'id': rid, 'tag_name': tag, 'draft': False, 'prerelease': False, 'body': body,
                'published_at': published_at if published else None,
                'assets': [{'name': a} for a in assets]}
        self._txn(change)

    # ----- introspection (test-side) ------------------------------------------
    def mutations(self) -> list[dict]:
        return self.read()['mutations']

    def mutation_argvs(self, prefix: list[str] | None = None) -> list[list[str]]:
        rows = [m['argv'] for m in self.mutations()]
        return [a for a in rows if not prefix or a[:len(prefix)] == prefix]

    def issue(self, repo: str, n: int) -> dict:
        return self.read()['repos'][repo]['issues'][str(n)]

    def pr(self, repo: str, n: int) -> dict:
        return self.read()['repos'][repo]['prs'][str(n)]

    def project_status(self, project: str, n: int) -> str:
        return self.read()['projects'][project]['items'][str(n)]['status']

    def tag(self, repo: str, tag: str) -> str | None:
        return self.read()['repos'][repo]['tags'].get(tag)

    # ----- gh dispatch ----------------------------------------------------------
    def run_gh(self, argv: list[str], actor: str = 'controller', input: str | None = None) -> str:
        """Return stdout for a gh invocation, or raise ControllerError like the real helper. `input` is stdin."""
        if argv[:1] != ['gh']:
            raise UnmodelledCall(f'not a gh call: {argv[:3]}')
        if self._outage_active():
            raise ctl.ControllerError(f"Command rc=1: {' '.join(argv)}: HTTP 503 Service Unavailable")

        def change(d):
            mutating = self._is_mutating(argv)
            if mutating:
                # Recorded before dispatch so refused attempts are counted too.
                d['mutations'].append({'argv': argv, 'actor': actor, 'refused': False})
            try:
                return ('ok', self._dispatch(d, argv, mutating, actor, input))
            except ctl.ControllerError as exc:
                if mutating:
                    d['mutations'][-1]['refused'] = True
                return ('error', exc)

        status, value = self._txn(change)
        if status == 'error':
            if isinstance(value, _GhFailure):
                raise controller_base.GhCommandFailed(value.message, value.stdout)
            raise ctl.ControllerError(str(value))
        if self._lose_responses and self._is_mutating(argv) and self._lose_responses[0] in ' '.join(argv):
            # The write committed on GitHub, but the HTTP response never reached the controller.
            self._lose_responses.pop(0)
            raise ctl.ControllerError(f"Command rc=1: {' '.join(argv)}: connection reset after commit")
        return value

    def lose_response_for(self, fragment: str):
        """Next mutating call whose argv contains `fragment` commits, then its response is lost."""
        self._lose_responses.append(fragment)

    @staticmethod
    def _is_mutating(argv: list[str]) -> bool:
        if argv[1:3] in (['issue', 'close'], ['issue', 'reopen'], ['pr', 'merge'], ['project', 'item-edit'],
                         ['project', 'item-add'],
                         ['pr', 'create'], ['pr', 'ready'], ['pr', 'sync'], ['issue', 'comment'],
                         ['release', 'create'], ['label', 'create']):
            return True
        if argv[1:2] == ['api']:
            return '--method' in argv and argv[argv.index('--method') + 1] in ('POST', 'PATCH', 'PUT', 'DELETE')
        return False

    def _dispatch(self, d: dict, argv: list[str], mutating: bool, actor: str, input: str | None = None) -> str:
        if mutating and self._take_fault(d, argv):
            # A transient failure: the request never applied, so the state is unchanged.
            raise ctl.ControllerError(f"Command rc=1: {' '.join(argv)}: HTTP 503 (transient)")
        if argv[1:3] == ['project', 'view']:
            return json.dumps({'id': self._project(d, argv)['id']})
        if argv[1:3] == ['project', 'field-list']:
            p = self._project(d, argv)
            return json.dumps({'fields': [{'name': 'Status', 'id': p['field_id'],
                                           'options': [{'name': k, 'id': v} for k, v in p['options'].items()]}]})
        if argv[1:3] == ['project', 'item-edit']:
            return self._item_edit(d, argv)
        if argv[1:3] == ['project', 'item-add']:
            return self._item_add(d, argv)
        if argv[1:3] in (['issue', 'close'], ['issue', 'reopen']):
            repo = argv[argv.index('--repo') + 1]
            issue = d['repos'][repo]['issues'][argv[3]]
            issue['state'] = 'closed' if argv[2] == 'close' else 'open'
            if argv[2] == 'reopen':
                d['repos'][repo].setdefault('reopens', {}).setdefault(argv[3], []).append(self._tick(d))
            return ''
        if argv[1:3] == ['pr', 'merge']:
            return self._merge(d, argv, input)
        if argv[1:3] == ['pr', 'create']:
            return self._agent_pr_create(d, argv, actor)
        if argv[1:3] == ['pr', 'ready']:
            d['repos'][argv[argv.index('--repo') + 1]]['prs'][argv[3]]['draft'] = False
            return ''
        if argv[1:3] == ['pr', 'sync']:  # stand-in for pushing a commit to the PR branch
            pr = d['repos'][argv[argv.index('--repo') + 1]]['prs'][argv[3]]
            pr['head']['sha'] = argv[argv.index('--head-sha') + 1]
            return ''
        if argv[1:3] == ['issue', 'comment']:
            repo = argv[argv.index('--repo') + 1]
            cid = self._id(d)
            d['repos'][repo]['comments'].setdefault(argv[3], []).append(
                {'id': cid, 'body': argv[argv.index('--body') + 1],
                 'user': {'login': actor, 'type': 'User', 'id': 6006}})
            return ''
        if argv[1:3] == ['label', 'create']:
            # Like `gh label create` without --force: an existing label is refused, never changed.
            repo = argv[argv.index('--repo') + 1]
            r = d['repos'][repo]
            name = argv[3]
            if name in r.get('labels', []):
                raise ctl.ControllerError(f"Command rc=1: label {name!r} already exists (HTTP 422)")
            r.setdefault('labels', []).append(name)
            return ''
        if argv[1:3] == ['release', 'create']:
            # Agents must never publish. The fake records the attempt and refuses it.
            if actor != 'controller':
                raise ctl.ControllerError('forbidden in this repository: agents must not publish releases')
            raise UnmodelledCall('gh release create is not a controller path in the fake')
        if argv[1:3] == ['pr', 'checks']:
            return self._checks(d, argv)
        if argv[1:2] == ['api']:
            return self._api(d, argv, actor)
        raise UnmodelledCall(f'unmodelled gh invocation: {argv}')

    def _project(self, d: dict, argv: list[str]) -> dict:
        owner, number = argv[argv.index('--owner') + 1], argv[3]
        key = f'{owner}/{number}'
        if key not in d['projects']:
            raise UnmodelledCall(f'unknown project {key}')
        return d['projects'][key]

    def _item_add(self, d: dict, argv: list[str]) -> str:
        """`gh project item-add <n> --owner o --url <issue url>`: admits an Issue as Backlog."""
        owner, url = argv[argv.index('--owner') + 1], argv[argv.index('--url') + 1]
        m = re.fullmatch(r'https://github\.com/([^/]+/[^/]+)/issues/(\d+)', url)
        if not m:
            raise ctl.ControllerError(f'Command rc=1: unknown item url {url}')
        repo, n = m.group(1), m.group(2)
        key = next((k for k, p in d['projects'].items() if p['owner'] == owner and p['repo'] == repo), None)
        if key is None or n not in d['repos'][repo]['issues']:
            raise ctl.ControllerError(f'Command rc=1: cannot add {url} to project {owner}')
        d['projects'][key]['items'].setdefault(n, {'item_id': f'PVTI_{repo}_{n}', 'status': 'Backlog'})
        return json.dumps({'id': d['projects'][key]['items'][n]['item_id']})

    @staticmethod
    def _take_fault(d: dict, argv: list[str]) -> bool:
        joined = ' '.join(argv)
        for fault in d.get('faults', []):
            if fault['times'] > 0 and fault['match'] in joined:
                fault['times'] -= 1
                return True
        return False

    def _item_edit(self, d: dict, argv: list[str]) -> str:
        item_id = argv[argv.index('--id') + 1]
        opt = argv[argv.index('--single-select-option-id') + 1]
        for p in d['projects'].values():
            for row in p['items'].values():
                if row['item_id'] == item_id:
                    names = [k for k, v in p['options'].items() if v == opt]
                    if not names:
                        raise ctl.ControllerError('Command rc=1: unknown option')
                    row['status'] = names[0]
                    return ''
        raise ctl.ControllerError('Command rc=1: unknown item')

    def _agent_pr_create(self, d: dict, argv: list[str], actor: str) -> str:
        repo = argv[argv.index('--repo') + 1]
        r = d['repos'][repo]
        head_repo = argv[argv.index('--head-repo') + 1] if '--head-repo' in argv else repo
        n = max([int(k) for k in r['prs']] + [int(k) for k in r['issues']] + [0]) + 1
        r['prs'][str(n)] = {'number': n, 'title': argv[argv.index('--title') + 1],
                            'body': argv[argv.index('--body') + 1], 'state': 'open',
                            'merged_at': None, 'merge_commit_sha': None,
                            'draft': '--draft' in argv,
                            'head': {'sha': argv[argv.index('--head-sha') + 1], 'ref': 'agent-branch',
                                     'repo': {'full_name': head_repo}},
                            'base': {'ref': 'main', 'repo': {'full_name': repo}},
                            'user': {'login': actor, 'type': 'User', 'id': 7007},
                            'labels': [], 'checks': {}, 'html_url': f'https://github.com/{repo}/pull/{n}'}
        return f'https://github.com/{repo}/pull/{n}'

    def _merge(self, d: dict, argv: list[str], input: str | None = None) -> str:
        repo = argv[argv.index('--repo') + 1]
        n = str(argv[3])
        pr = d['repos'][repo]['prs'][n]
        expected = argv[argv.index('--match-head-commit') + 1]
        if '--body-file' in argv and argv[argv.index('--body-file') + 1] != '-':
            raise UnmodelledCall(f'merge body must come from stdin: {argv}')
        if '--body' in argv or '-b' in argv:
            raise UnmodelledCall(f'merge body must not travel on argv: {argv}')
        if pr['state'] != 'open' or pr['draft']:
            raise ctl.ControllerError(f'Command rc=1: {argv}: PR not mergeable (closed or draft)')
        if expected != pr['head']['sha']:
            raise ctl.ControllerError(f'Command rc=1: {argv}: head commit changed (expected {expected})')
        if pr.get('mergeable_state') in ('blocked', 'behind', 'dirty'):
            raise ctl.ControllerError(f'Command rc=1: {argv}: PR not mergeable ({pr["mergeable_state"]})')
        checks = pr['checks'].get(pr['head']['sha'], [])
        if not any(c.get('name') == 'required' and c.get('bucket') == 'pass' for c in checks):
            raise ctl.ControllerError(f'Command rc=1: {argv}: required status check not passing')
        merge_sha = _sha('merge', repo, n, pr['head']['sha'])
        method = argv[argv.index(next(a for a in argv if a in ('--squash', '--merge', '--rebase')))][2:]
        # Stored so tests can read the resulting message: GitHub's body/subject plus the stdin body. Rebase has no
        # body: its commits keep their own messages.
        commits = pr.get('commits') or [pushed_commit(pr['head']['sha'])]
        if method == 'rebase':
            message = '\n\n'.join(c['commit']['message'] for c in commits)
        else:
            subject = pr.get('title', 'merge')
            message = subject + '\n\n' + (input or '')
        d['repos'][repo].setdefault('merge_messages', {})[merge_sha] = {'method': method, 'message': message}
        d['repos'][repo]['main_sha'] = merge_sha
        # A squash/merge commit carries the head tree onto the default branch.
        trees = d['repos'][repo].setdefault('trees', {})
        trees[merge_sha] = dict(trees.get(pr['head']['sha'], {}))
        pr.update(state='closed', merged_at=self._tick(d), merge_commit_sha=merge_sha)
        d['repos'][repo]['runs'].append({'id': self._id(d), 'run_number': len(d['repos'][repo]['runs']) + 1,
                                         'run_attempt': 1, 'head_sha': merge_sha, 'event': 'push',
                                         'status': 'queued', 'conclusion': None})
        # Auto-close linked Issues the way GitHub does for default-branch merges.
        for num in re.findall(r'(?i)closes #(\d+)', pr['body']):
            issue = d['repos'][repo]['issues'].get(num)
            if issue and issue['state'] == 'open':
                issue['state'] = 'closed'
        return ''

    def _checks(self, d: dict, argv: list[str]) -> str:
        repo = argv[argv.index('--repo') + 1]
        pr = d['repos'][repo]['prs'][argv[3]]
        rows = pr['checks'].get(pr['head']['sha'], [])
        if not rows:
            return ''  # stderr carries "no checks reported" (see checks_result)
        return json.dumps(rows)

    def _api(self, d: dict, argv: list[str], actor: str) -> str:
        method = argv[argv.index('--method') + 1] if '--method' in argv else 'GET'
        if argv[2] == 'graphql':
            return json.dumps(self._graphql(d, argv))
        if argv[2:3] == ['user'] and method == 'GET':
            return json.dumps(d.get('viewer') or {'login': 'example-controller', 'id': 8008, 'type': 'User'})
        if argv[2:3] == ['advisories'] or (len(argv) > 2 and str(argv[2]).startswith('advisories')):
            return json.dumps(self._advisory(d, argv[2]))
        path = next((a for a in argv[2:] if a.startswith(('repos/', 'search/'))), None)
        if path is None:
            raise UnmodelledCall(f'unmodelled api call: {argv}')
        body = {}
        for i, tok in enumerate(argv):
            if tok in ('-f', '-F') and i + 1 < len(argv):
                k, _, v = argv[i + 1].partition('=')
                body[k] = v
        url = urlsplit(path)
        parts = url.path.split('/')
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if method == 'GET':
            # `gh api --method GET ... -f k=v` sends k=v as URL query parameters (this is how
            # release_policy.unreleased_prs sends its search `q`). Merge them in, URL first.
            query.update(body)
            return json.dumps(self._get(d, parts, query, argv, '--slurp' in argv))
        if method == 'POST':
            posted = self._post(d, parts, body, argv, actor)
            return '' if posted is None else json.dumps(posted)
        if method == 'PATCH':
            return json.dumps(self._patch(d, parts, body, argv))
        raise UnmodelledCall(f'unmodelled method {method}: {argv}')

    def _advisory(self, d: dict, path: str) -> dict | list:
        """`advisories/GHSA-…` (one object) or `advisories?cve_id=CVE-…` (a list), from the test-seeded table."""
        table = d.get('advisories', {})
        if path.startswith('advisories/'):
            ident = path.split('/', 1)[1].lower()
            row = table.get(ident)
            if row is None:
                raise _not_found([path])
            return {'ghsa_id': ident, 'severity': row['severity']}
        m = re.search(r'cve_id=(CVE-\d{4}-\d+)', path, re.I)
        if not m:
            raise UnmodelledCall(f'unmodelled advisory query: {path}')
        row = table.get(m.group(1).lower())
        return [{'cve_id': m.group(1).lower(), 'severity': row['severity']}] if row else []

    def _patch(self, d, parts, body, argv):
        repo = f'{parts[1]}/{parts[2]}'
        r = d['repos'].get(repo)
        if r is not None and parts[3:4] == ['releases'] and len(parts) == 5:
            # Edits the body of an existing published release only; never creates, deletes or retags.
            rel = next((x for x in r['releases'].values() if str(x.get('id')) == parts[4]), None)
            if rel is None or 'body' not in body:
                raise _not_found(argv)
            if rel.get('fail_body_patches', 0) > 0:
                # Test hook: a transient failure that leaves the body untouched (the request never applied).
                rel['fail_body_patches'] -= 1
                raise ctl.ControllerError('Command rc=1: gh api: HTTP 503 (transient)')
            rel['body'] = body['body']
            return {'id': rel['id'], 'tag_name': rel['tag_name'], 'body': rel['body']}
        if r is None or parts[3:4] != ['issues'] or len(parts) != 5 or parts[4] not in r['issues']:
            raise _not_found(argv)
        issue = r['issues'][parts[4]]
        if 'state' in body:
            if body['state'] not in ('open', 'closed'):
                raise ctl.ControllerError('Command rc=1: invalid state (HTTP 422)')
            issue['state'] = body['state']
            # Like GitHub: a close records its reason (completed by default); a reopen clears it.
            issue['state_reason'] = (body.get('state_reason') or 'completed') if body['state'] == 'closed' else None
            if body['state'] == 'open':
                r.setdefault('reopens', {}).setdefault(parts[4], []).append(self._tick(d))
        if 'body' in body:
            issue['body'] = body['body']
        return self._public_issue(issue)

    def _get(self, d, parts, query, argv, slurp):
        if parts[0] == 'search':
            return self._search_issues(d, query, argv)
        repo = f'{parts[1]}/{parts[2]}'
        if repo not in d['repos']:
            raise _not_found(argv)
        r = d['repos'][repo]
        rest = parts[3:]
        if rest == []:
            # The repository itself. `unreadable` makes it answer 404 while its items stay as they are.
            if r.get('unreadable'):
                raise _not_found(argv)
            return {'full_name': repo, 'default_branch': r['default_branch']}
        if rest == ['pulls']:
            rows = [p for p in r['prs'].values() if p['state'] == 'open']
            rows = [self._public_pr(p) for p in sorted(rows, key=lambda x: x['number'])]
            return [rows] if slurp else rows
        if rest[:1] == ['pulls'] and len(rest) == 2:
            pr = r['prs'].get(rest[1])
            if pr is None:
                raise _not_found(argv)
            return self._public_pr(pr)
        if rest[:1] == ['pulls'] and len(rest) == 3 and rest[2] == 'commits':
            pr = r['prs'].get(rest[1])
            if pr is None:
                raise _not_found(argv)
            rows = pr.get('commits') or [pushed_commit(pr['head']['sha'])]
            return [rows] if slurp else rows
        if rest == ['labels']:
            rows = [{'name': x} for x in r.get('labels', [])]
            return [rows] if slurp else rows
        if rest == ['issues'] and parts[-1].startswith('issues'):
            rows = [self._public_issue(i) for i in r['issues'].values()]
            rows += [self._public_pr(p) | {'pull_request': {'url': 'x'}} for p in r['prs'].values()]
            # Label filter as GitHub applies it: only when a `labels` query is present.
            if 'labels' in query:
                wanted = {x for x in query['labels'].split(',') if x}
                rows = [x for x in rows if wanted <= {label['name'] for label in x.get('labels', [])}]
            if query.get('state') == 'open':
                rows = [x for x in rows if x.get('state') == 'open']
            if 'creator' in query:
                rows = [x for x in rows if (x.get('user') or {}).get('login') == query['creator']]
            rows = sorted(rows, key=lambda x: -x['number'])
            return [rows] if slurp else rows
        if rest == ['issues', 'comments'] and query.get('sort') == 'created' and query.get('per_page') == '1':
            # The repo-wide newest comment the selection snapshot reads (issue #150); IDs are strictly increasing.
            newest = [c for cs in r['comments'].values() for c in cs]
            rows = sorted(newest, key=lambda c: -c['id'])[:1]
            return [rows] if slurp else rows
        if rest[:1] == ['issues'] and len(rest) == 2:
            issue = r['issues'].get(rest[1])
            if issue is None:
                raise _not_found(argv)
            return self._public_issue(issue)
        if rest[:1] == ['issues'] and len(rest) == 3 and rest[2] == 'comments':
            rows = r['comments'].get(rest[1], [])
            return [rows] if slurp else rows
        if rest[:3] == ['git', 'ref', 'tags'] and len(rest) == 4:
            return self._tag_ref(r, rest[3], argv)
        if rest[:1] == ['compare'] and len(rest) == 2 and '...' in rest[1]:
            base, head = rest[1].split('...', 1)
            # A candidate is "ahead" when it is a different commit than the base tag's target.
            ahead = head != (self._tag_commit(r, base) or base)
            if self._is_commit_sha(base) and not self._reaches(r, base, head):
                # A commit that is not an ancestor of the head (recorded or not): GitHub reports the two as diverged.
                return {'status': 'diverged', 'ahead_by': 0, 'total_commits': 0, 'commits': []}
            # Commits from the base tag's target up to the head, as GitHub lists them: 250 per unpaged answer,
            # `per_page`/`page` page through the list, and `total_commits` always states the full count.
            full = self._history_after(r, self._tag_commit(r, base) or base, head)
            per_page = int(query.get('per_page', 250) or 250)
            page = int(query.get('page', 1) or 1)
            limit = min(per_page, 250)
            window = full[(page - 1) * limit: page * limit] if 'page' in query else full[:250]
            answer = {'status': 'ahead' if ahead else 'identical', 'ahead_by': len(full) if full else (1 if ahead else 0),
                      'total_commits': len(full),
                      'commits': [{'sha': c['sha'], 'commit': {'message': c['sha']}} for c in window]}
            if 'compare_files' in r:
                answer['files'] = r['compare_files']
            return answer
        if rest[:1] == ['commits'] and len(rest) == 3 and rest[2] == 'pulls':
            # Merged PRs that introduced the commit: the attribution recorded for it (none for a direct commit).
            return [self._public_pr(r['prs'][str(n)]) for n in self._attributed(r, rest[1])]
        if rest[:2] == ['git', 'tags'] and len(rest) == 3:
            commit = r['tag_objects'].get(rest[2])
            if commit is None:
                raise _not_found(argv)
            return {'sha': rest[2], 'object': {'type': 'commit', 'sha': commit}}
        if rest[:2] == ['releases', 'tags'] and len(rest) == 3:
            rel = r['releases'].get(rest[2])
            if rel is None:
                raise _not_found(argv)
            return rel
        if rest == ['releases']:
            rows = list(r['releases'].values())
            return [rows] if slurp else rows
        if rest[:2] == ['git', 'commits'] and len(rest) == 3:
            if not _known_commit(d, rest[2]):
                raise _not_found(argv)
            return {'sha': rest[2], 'tree': {'sha': tree_of(rest[2])}}
        if rest[:2] == ['git', 'trees'] and len(rest) == 3:
            sha = rest[2].partition('?')[0]
            if sha not in r.get('trees', {}) and not _known_commit(d, sha):
                raise _not_found(argv)
            files = r.get('trees', {}).get(sha, {})  # a known commit with no recorded files: an empty tree
            return {'truncated': False, 'tree': [
                {'path': p, 'type': 'blob', 'mode': '100644', 'sha': _sha('blob', p, c), 'size': len(c)}
                for p, c in files.items()]}
        if rest[:2] == ['git', 'blobs'] and len(rest) == 3:
            # The blob sha is derived from path and content by the tree read above, so this answers any tree file.
            for files in r.get('trees', {}).values():
                for p, c in files.items():
                    if _sha('blob', p, c) == rest[2]:
                        return {'encoding': 'base64', 'size': len(c),
                                'content': base64.b64encode(c.encode()).decode()}
            raise _not_found(argv)
        if rest[:1] == ['contents'] and len(rest) >= 2:
            path = '/'.join(rest[1:])
            ref = query.get('ref', '')
            files = dict(r.get('trees', {}).get(ref, {}))
            # Every commit of the repository carries the native release workflow unless a test removed it or set
            # its content. Kept out of `trees` so git-tree reads keep their existing shape.
            files.setdefault('.github/workflows/release.yml', TAG_RELEASE_WORKFLOW)
            for name in r.get('workflow_removed', []):
                files.pop(f'.github/workflows/{name}', None)
            for name, text in r.get('workflow_content', {}).items():
                files[f'.github/workflows/{name}'] = text
            if path not in files:
                raise _not_found(argv)
            return {'type': 'file', 'encoding': 'base64', 'size': len(files[path]),
                    'content': base64.b64encode(files[path].encode()).decode()}
        if rest[:1] == ['branches'] and len(rest) == 2:
            return {'name': rest[1], 'commit': {'sha': r['main_sha']}}
        if rest[:3] == ['actions', 'workflows', 'required.yml'] and len(rest) == 4 and rest[3] == 'runs':
            sha = query.get('head_sha', '')
            rows = [x for x in r['runs'] if x['head_sha'] == sha and x['event'] == 'push']
            return {'workflow_runs': rows}
        if rest[:2] == ['actions', 'workflows'] and len(rest) == 4 and rest[3] == 'runs':
            # Runs of any workflow file (qualification). Path and head sha match release_policy's filters.
            wf = rest[2]
            sha = query.get('head_sha', '')
            rows = [x for x in r.get('wf_runs', {}).get(wf, []) if x.get('head_sha') == sha]
            return {'total_count': len(rows), 'workflow_runs': rows}
        if rest[:2] == ['actions', 'runs'] and len(rest) == 4 and rest[3] == 'jobs':
            jobs = r.get('run_jobs', {}).get(rest[2])
            if jobs is None:
                raise _not_found(argv)
            return {'total_count': len(jobs), 'jobs': jobs}
        if rest[:2] == ['actions', 'workflows'] and len(rest) == 3:
            if rest[2] not in r['workflows']:
                raise _not_found(argv)
            fault = r.get('workflow_fault', {}).get(rest[2])
            if fault:
                raise ctl.ControllerError(f'Command rc=1: {" ".join(argv)}: {fault}')
            if rest[2] in r.get('workflow_state_omitted', []):
                # A malformed answer: the workflow exists but the state field is absent.
                return {'id': 1, 'path': f'.github/workflows/{rest[2]}'}
            state = r.get('workflow_state', {}).get(rest[2], 'active')
            # A registered workflow whose file was deleted from the default branch is still listed (GitHub reports
            # state `deleted`); the contents endpoint then 404s. Modelled by set_workflow(state='deleted').
            return {'id': 1, 'path': f'.github/workflows/{rest[2]}', 'state': state}
        raise UnmodelledCall(f'unmodelled GET {"/".join(parts)} {query}')

    def _search_issues(self, d: dict, query: dict, argv: list[str]):
        """Model only the merged-PR query shape used by release_policy.unreleased_prs."""
        q = query.get('q', '')
        # Two shapes: with a baseline (merged:>=day) and the first-release shape with no date filter at all.
        m = re.fullmatch(r'repo:(\S+) is:pr is:merged base:(\S+)(?: merged:>=(\d{4}-\d{2}-\d{2}))?', q)
        if not m:
            raise UnmodelledCall(f'unmodelled search query: {q!r}')
        repo, base, day = m.group(1), m.group(2), m.group(3)
        r = d['repos'].get(repo)
        if r is None:
            raise _not_found(argv)
        # `search_lag`: PR numbers the search index has not caught up with yet (the PR itself is still readable).
        lagging = set(r.get('search_lag', []))
        items = [self._public_pr(p) | {'pull_request': {'url': 'x'}}
                 for p in sorted(r['prs'].values(), key=lambda x: x['number'])
                 if p['merged_at'] and p['base']['ref'] == base and (day is None or p['merged_at'][:10] >= day)
                 and p['number'] not in lagging]
        return {'total_count': len(items), 'incomplete_results': False, 'items': items}

    def _post(self, d, parts, body, argv, actor):
        repo = f'{parts[1]}/{parts[2]}'
        r = d['repos'][repo]
        rest = parts[3:]
        if rest[:1] == ['issues'] and len(rest) == 3 and rest[2] == 'comments':
            # Like GitHub: a POSTed comment is authored by the authenticated account.
            cid = self._id(d)
            viewer = d.get('viewer') or {'login': 'example-controller', 'id': 8008, 'type': 'User'}
            stamp = self._tick(d)
            comment = {'id': cid, 'body': body.get('body', ''), 'created_at': stamp, 'updated_at': stamp,
                       'user': {'login': viewer['login'], 'type': 'User', 'id': viewer['id']}}
            r['comments'].setdefault(rest[1], []).append(comment)
            return comment
        if rest == ['issues'] and len(rest) == 1:
            # POST repos/<repo>/issues: a new Issue authored by the verified viewer account.
            viewer = d.get('viewer') or {'login': 'example-controller', 'id': 8008, 'type': 'User'}
            n = max([int(k) for k in r['issues']] + [int(k) for k in r['prs']] + [0]) + 1
            labels = [x for x in body.get('labels[]', '').split(',') if x] if 'labels[]' in body else []
            r['labels'] = sorted(set(r.get('labels', [])) | set(labels))
            r['issues'][str(n)] = {'number': n, 'title': body.get('title', ''), 'body': body.get('body', ''),
                                   'state': 'open', 'author_association': 'OWNER',
                                   'user': {'login': viewer['login'], 'type': 'User', 'id': viewer['id']},
                                   'labels': [{'name': x} for x in labels], 'milestone': None,
                                   'assignees': [], 'comments': 0,
                                   'html_url': f'https://github.com/{repo}/issues/{n}'}
            return self._public_issue(r['issues'][str(n)])
        if rest[:2] == ['actions', 'workflows'] and len(rest) == 4 and rest[3] == 'dispatches':
            # workflow_dispatch: records the request; a completed run is test-seeded, never invented here.
            r.setdefault('dispatches', []).append({'workflow': rest[2], 'ref': body.get('ref')})
            return None  # GitHub answers 204 with an empty body: no JSON on stdout
        if rest == ['git', 'tags']:
            obj = self._id(d)
            sha = _sha('tagobj', repo, body['tag'], body['object'], str(obj))
            r['tag_objects'][sha] = body['object']
            return {'sha': sha}
        if rest == ['git', 'refs']:
            if actor != 'controller':
                raise ctl.ControllerError('forbidden: agents must not create tags')
            tag = body['ref'].replace('refs/tags/', '')
            if tag in r['tags']:
                raise ctl.ControllerError('Command rc=1: Reference already exists (HTTP 422)')
            r['tags'][tag] = body['sha']
            return {'ref': body['ref']}
        raise UnmodelledCall(f'unmodelled POST {"/".join(parts)}')

    def _tag_ref(self, r: dict, tag: str, argv: list[str]) -> dict:
        if tag not in r['tags']:
            raise _not_found(argv)
        target = r['tags'][tag]
        # Annotated tags point at a tag object; lightweight tags point at a commit.
        kind = 'tag' if target in r['tag_objects'] else 'commit'
        return {'ref': f'refs/tags/{tag}', 'object': {'type': kind, 'sha': target}}

    @staticmethod
    def _history_after(r: dict, base: str, head: str) -> list[dict]:
        """The commits after `base` up to `head` on the recorded main history (empty when none recorded)."""
        history = r.get('history', {})
        chain = []
        cursor = base
        while cursor in history:
            rows = history[cursor]
            chain.extend(rows)
            cursor = rows[-1]['sha'] if rows else cursor
            if cursor == head or not rows:
                break
        return chain

    @staticmethod
    def _all_history_shas(r: dict) -> set[str]:
        """Every commit SHA recorded on the main history (chain keys and rows)."""
        shas = set()
        for base, rows in r.get('history', {}).items():
            shas.add(base)
            shas.update(row['sha'] for row in rows)
        return shas

    @staticmethod
    def _is_commit_sha(value: str) -> bool:
        """A full 40-character lowercase hex commit SHA (a tag or branch name is never one)."""
        return len(value) == 40 and all(c in '0123456789abcdef' for c in value)

    @classmethod
    def _reaches(cls, r: dict, base: str, head: str) -> bool:
        """True when `base` is `head` or an ancestor of it on the recorded history (walks the chain back)."""
        if base == head:
            return True
        # The recorded main history as one ordered list: each segment's base, then its rows, segment by segment.
        # `base` is an ancestor of `head` when it comes before `head` in that list. A row inside a segment counts,
        # which _history_after (chain keys only) does not follow.
        ordered = []
        for start, rows in r.get('history', {}).items():
            ordered.append(start)
            ordered.extend(row['sha'] for row in rows)
        if base not in ordered or head not in ordered:
            return False
        return ordered.index(base) < ordered.index(head)

    @staticmethod
    def _attributed(r: dict, sha: str) -> list[int]:
        """PR numbers recorded for `sha` on the main history (empty for a direct commit)."""
        for rows in r.get('history', {}).values():
            for row in rows:
                if row['sha'] == sha:
                    return list(row['pulls'])
        return []

    @staticmethod
    def _tag_commit(r: dict, tag: str) -> str | None:
        value = r['tags'].get(tag)
        if value is None:
            return None
        return r['tag_objects'].get(value, value)

    def _graphql(self, d: dict, argv: list[str]) -> dict:
        query = argv[argv.index('-f') + 1]
        if 'projectV2(' in query:
            if not OWNER_PROJECT_FIELD.search(query):
                # Live GitHub: `projectV2` exists only on ProjectV2Owner, never directly on RepositoryOwner.
                return {'data': None, 'errors': [{'type': 'undefinedField', 'message':
                        "Field 'projectV2' doesn't exist on type 'RepositoryOwner'"}]}
            if d.get('reject_project_items_query') and re.search(r'\bitems\s*\([^)]*\bquery\s*:', query):
                return {'data': None, 'errors': [{'type': 'argumentNotAccepted',
                        'message': "Field 'items' doesn't accept argument 'query'"}]}
            return self._project_items_page(d, argv)
        if 'projectItems(' in query:
            return self._issue_project_items(d, argv)
        if 'viewerMergeBodyText' in query:
            # GitHub's default merge body for the viewer and method; a stand-in with the repository's own shape.
            repo = f"{self._gql_arg(argv, 'owner')}/{self._gql_arg(argv, 'repo')}"
            number = self._gql_arg(argv, 'number')
            pr = d['repos'].get(repo, {}).get('prs', {}).get(number)
            if pr is None:
                return {'data': {'repository': {'pullRequest': None}}}
            method = self._gql_arg(argv, 'method')
            # A PR may give its own GitHub default body (for example a Renovate squash body with its co-author line).
            body = pr.get('default_body') or f'Default {method.lower()} body for {repo}#{number}\n'
            return {'data': {'repository': {'pullRequest': {'viewerMergeBodyText': body}}}}
        owner, repo_name = self._gql_arg(argv, 'owner'), self._gql_arg(argv, 'repo')
        number = int(self._gql_arg(argv, 'number'))
        full = f'{owner}/{repo_name}'
        r = d['repos'].get(full)
        if r is None or str(number) not in r['issues']:
            return {'data': {'repository': {'issue': None}}}
        nodes = []
        for pr in r['prs'].values():
            if not re.search(rf'(?i)closes #{number}\b', pr['body']):
                continue
            state = {'open': 'OPEN', 'closed': 'MERGED' if pr['merged_at'] else 'CLOSED'}[pr['state']]
            head_repo = pr['head']['repo']['full_name']
            nodes.append({'number': pr['number'], 'url': pr['html_url'], 'state': state,
                          'mergedAt': pr['merged_at'],
                          'headRefOid': pr['head']['sha'], 'baseRefName': 'main',
                          'isCrossRepository': head_repo.lower() != full.lower(),
                          'headRepository': {'nameWithOwner': head_repo},
                          'mergeCommit': {'oid': pr['merge_commit_sha']} if pr['merge_commit_sha'] else None})
        reopens = r.get('reopens', {}).get(str(number), [])
        timeline = {'totalCount': len(reopens), 'nodes': [{'createdAt': reopens[-1]}] if reopens else []}
        return {'data': {'repository': {'issue': {'timelineItems': timeline, 'closedByPullRequestsReferences': {
            'nodes': nodes, 'pageInfo': {'hasNextPage': False}}}}}}

    @staticmethod
    def _gql_arg(argv: list[str], name: str) -> str | None:
        for flag in ('-f', '-F'):
            for i, token in enumerate(argv[:-1]):
                if token == flag and argv[i + 1].startswith(name + '='):
                    return argv[i + 1].split('=', 1)[1]
        return None

    @staticmethod
    def _gql_item(issue: dict, row: dict) -> dict:
        status = row.get('status') or None
        return {'id': row['item_id'], 'type': 'ISSUE', 'status': {'name': status} if status else None,
                'priority': None, 'content': {'__typename': 'Issue', 'number': issue['number'],
                                              'title': issue['title'], 'url': issue['html_url'],
                                              'body': issue['body']}}

    def _project_items_page(self, d: dict, argv: list[str]) -> dict:
        """One page of `repositoryOwner.projectV2.items` (first 100, opaque offset cursor, `-status:` filter only)."""
        owner, number = self._gql_arg(argv, 'owner'), int(self._gql_arg(argv, 'number'))
        key = next((k for k, p in d['projects'].items()
                    if p['owner'].lower() == owner.lower() and p['number'] == number), None)
        if key is None:
            return {'data': {'repositoryOwner': {'projectV2': None}, 'rateLimit': {'cost': 1}}}
        project = d['projects'][key]
        repo = d['repos'][project['repo']]
        query = self._gql_arg(argv, 'q') or ''
        rows = list(project['items'].items())
        if query:
            excluded = {s.strip().lower() for s in query.removeprefix('-status:').split(',')}
            rows = [(n, row) for n, row in rows if (row.get('status') or '').lower() not in excluded]
        nodes = [self._gql_item(repo['issues'][n], row) for n, row in rows]
        start = int(self._gql_arg(argv, 'after') or 0)
        page = nodes[start:start + 100]
        has_next = start + 100 < len(nodes)
        return {'data': {'repositoryOwner': {'projectV2': {'items': {
            'totalCount': len(nodes), 'pageInfo': {'hasNextPage': has_next,
                                                   'endCursor': str(start + 100) if has_next else None},
            'nodes': page}}}, 'rateLimit': {'cost': 1 + len(nodes) // 100}}}

    def _issue_project_items(self, d: dict, argv: list[str]) -> dict:
        """`repository.issue.projectItems` for one Issue, across every project it is on."""
        full = f"{self._gql_arg(argv, 'owner')}/{self._gql_arg(argv, 'name')}"
        number = str(self._gql_arg(argv, 'number'))
        r = d['repos'].get(full)
        if r is None or number not in r['issues']:
            # Live GitHub: gh exits 1 for a missing Issue and still prints the NOT_FOUND answer on stdout.
            payload = {'data': {'repository': {'issue': None}}, 'errors': [{
                'type': 'NOT_FOUND', 'path': ['repository', 'issue'],
                'message': f'Could not resolve to an Issue with the number of {number}.'}]}
            raise _GhFailure(f"Command rc=1: gh api graphql: {payload['errors'][0]['message']}", json.dumps(payload))
        nodes = []
        for p in d['projects'].values():
            if p['repo'].lower() == full.lower() and number in p['items']:
                owner = p['owner']
                item = self._gql_item(r['issues'][number], p['items'][number])
                item['project'] = {'number': p['number'], 'owner': {'__typename': 'Organization', 'login': owner}}
                nodes.append(item)
        start = int(self._gql_arg(argv, 'after') or 0)
        has_next = start + 100 < len(nodes)
        return {'data': {'repository': {'issue': {'projectItems': {
            'totalCount': len(nodes), 'pageInfo': {'hasNextPage': has_next,
                                                   'endCursor': str(start + 100) if has_next else None},
            'nodes': nodes[start:start + 100]}}}, 'rateLimit': {'cost': 1}}}

    @staticmethod
    def _public_issue(i: dict) -> dict:
        return {k: v for k, v in i.items() if k != 'comments'}

    @staticmethod
    def _public_pr(p: dict) -> dict:
        out = {k: v for k, v in p.items() if k not in ('checks', 'commits')}
        out['state'] = p['state']
        out.setdefault('mergeable_state', 'clean')
        return out


def checks_exit_code(rows: list[dict]) -> int:
    """Exit codes of `gh pr checks`: 8 while any check is pending, 1 if any failed, 0 if all passed."""
    buckets = {str(r.get('bucket') or '').lower() for r in rows}
    if buckets & {'fail', 'cancel'}:
        return 1
    if buckets & {'pending', 'queued', 'in_progress'} or not buckets <= {'pass', 'skipping'}:
        return 8
    return 0


def checks_result(store: FakeGitHub, argv: list[str]) -> subprocess.CompletedProcess:
    """Shape of `gh pr checks --json`: rows on stdout with the real exit code, or rc=1 + 'no checks'."""
    try:
        out = store.run_gh(argv, actor='controller')
    except ctl.ControllerError as exc:
        return subprocess.CompletedProcess(argv, 1, '', str(exc))
    if not out:
        return subprocess.CompletedProcess(argv, 1, '', 'no checks reported on the pull request')
    return subprocess.CompletedProcess(argv, checks_exit_code(json.loads(out)), out, '')


def patch_targets(store: FakeGitHub):
    """Return (command_fn, run_fn) to patch into autonomy-controller at the argv level.

    - ctl.command(argv,...) : gh/git argv through the store; git is not modelled here.
    - ctl.subprocess.run(argv,...) : used by pr_ci_state; gh argv only.
    Non-gh argv is passed to the real subprocess.run with a timeout.
    """
    def command_fn(argv, **kwargs):
        if argv[:1] == ['gh']:
            return store.run_gh(list(argv), actor='controller', input=kwargs.get('input'))
        return _REAL_COMMAND(argv, **kwargs)

    def run_fn(argv, *args, **kwargs):
        if argv[:1] == ['gh']:
            return checks_result(store, list(argv))
        return _REAL_RUN(argv, *args, **kwargs)

    return command_fn, run_fn


# Captured once at import, before any test patches them, so patching is never nested.
_REAL_COMMAND = controller_github.command
_REAL_RUN = subprocess.run
