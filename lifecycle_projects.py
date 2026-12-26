"""Read-only project and store views: the project state, budget lines, the GitHub API staleness
lines, canonical repository names and `resolve_project`. Writes nothing and does not take lifecycle.lock."""
from __future__ import annotations

import re
import time
from pathlib import Path
import sqlite3

import ai_quota
import storage

import lifecycle_base


GITHUB_API_STALE_SECONDS = 900


def _iso_utc(stamp: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stamp))


def _store_view(store: storage.Store, loader: str, *args):
    """One status view read through an open read-only Store; None when unreadable."""
    try:
        return getattr(store, loader)(*args)
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None


def _status_store_load(db_path: Path, loader: str):
    """Read one status view from controller.db with a read-only connection; None when missing or unreadable.

    Never creates, migrates or writes the database: status readers must not change state.
    """
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return None
    try:
        return _store_view(store, loader)
    finally:
        store.close()


def github_api_lines(db_path: Path, now: float | None = None) -> list[str]:
    """Read-only GitHub budget view from controller.db. No API call; stale or missing data is said so."""
    return budget_lines(_status_store_load(Path(db_path), 'load_budget'), now)


def budget_lines(data, now: float | None = None) -> list[str]:
    """Format a loaded GitHub budget snapshot (None when unreadable) for status."""
    if not isinstance(data, dict):
        return ['github api: unknown (no state recorded yet)']
    now = time.time() if now is None else now
    saved = data.get('saved_at')
    age = now - float(saved) if isinstance(saved, (int, float)) else None
    freshness = 'unknown' if age is None else ('stale' if age > GITHUB_API_STALE_SECONDS else 'fresh')
    lines = [f'github api state: {freshness}' + (f' (saved {int(age)}s ago)' if age is not None else '')]
    resources = data.get('resources') if isinstance(data.get('resources'), dict) else {}
    for name in ('core', 'graphql', 'search'):
        obs = resources.get(name) if isinstance(resources.get(name), dict) else {}
        reset = obs.get('reset')
        # controller.db stores epoch times as REAL; show whole seconds as before (1900, not 1900.0).
        if isinstance(reset, float) and reset.is_integer():
            reset = int(reset)
        observed = obs.get('observed_at')
        seen = _iso_utc(float(observed)) if isinstance(observed, (int, float)) else 'unknown'
        resource_age = now - float(observed) if isinstance(observed, (int, float)) else None
        note = ' (unknown freshness)' if resource_age is None else (
            ' (stale)' if resource_age > GITHUB_API_STALE_SECONDS else '')
        lines.append(f'github {name}{note}: remaining {obs.get("remaining", "unknown")}/{obs.get("limit", "unknown")}'
                     f', reset {reset if reset is not None else "unknown"}, observed {seen}')
    cooldowns = data.get('cooldowns') if isinstance(data.get('cooldowns'), dict) else {}
    for name, entry in sorted(cooldowns.items()):
        until = float(entry.get('until', 0)) if isinstance(entry, dict) else 0
        if until > now:
            lines.append(f'github cooldown {name}: until {time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))}')
    hour = int(now // 3600)
    counters = data.get('counters') if isinstance(data.get('counters'), dict) else {}
    for project, buckets in sorted(counters.items()):
        if not isinstance(buckets, dict):
            continue
        cur = [b for b in (buckets.get(str(h)) for h in (hour - 1, hour)) if isinstance(b, dict)]
        totals = {k: sum(int(b.get(k, 0)) for b in cur) for k in ('cli', 'http', 'no_headers')}
        # A zero point count is only meaningful once GraphQL points were recorded; before that it is unmeasured.
        points = ('not measured' if not any('points' in b for b in cur)
                  else str(sum(int(b.get('points', 0)) for b in cur)))
        note = '' if freshness == 'fresh' else ' (stale)'
        lines.append(f'project {project} current and previous UTC hour{note}: gh CLI invocations {totals["cli"]}; '
                     f'HTTP requests (measured) {totals["http"]} (partial); invocations without headers {totals["no_headers"]}; '
                     f'GraphQL points (reported by GitHub for controller queries) {points} (partial)')
    return lines


STATUS_REASON_LIMIT = 120


VERIFY_PHASES = ('ci', 'merge', 'postmerge')


RECOVERY_STATUS_PHASES = ('code', 'repair')


# Fixed, secret-free reason for a checkpoint held only by the shared AI availability gate (no detail is exposed).
QUOTA_WAIT_REASON = 'availability probe pending'


def _disabled_projects(target: Path) -> set[str]:
    """Names of projects whose config entry says `enabled: false`. Unreadable config disables nothing here."""
    doc = lifecycle_base._read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        return set()
    # Any falsy value disables, exactly as the controller's worker gate (`if not p.get("enabled", True)`) does.
    return {p['name'] for p in doc['projects']
            if isinstance(p, dict) and not p.get('enabled', True) and isinstance(p.get('name'), str)}


def _quota_blocked(store: storage.Store) -> bool:
    """Read-only mirror of the controller's shared AI availability gate: True when controller.db blocks paid work.

    Reuses ai_quota's own predicate, so the rule is not duplicated. Unreadable state is not a block
    here (status reads never fail the command); the controller itself stays the authority.
    """
    raw = _store_view(store, 'load_quota')
    if raw is None:
        return False
    try:
        return bool(ai_quota.is_blocked(ai_quota.validate_state(raw)))
    except Exception:
        return False


def _project_views(store: storage.Store, name: str) -> dict:
    """The per-project inputs of project_state, all read through the one status Store."""
    return {'checkpoint': store.load_checkpoint(name), 'marker': store.load_marker(name),
            'retries': store.load_retries(name), 'recovery': store.load_recovery(name)}


def _open_status_store(db_path: Path):
    """(Store, None) for a readable controller.db, else (None, 'not activated yet' | 'unreadable')."""
    if not db_path.is_file():
        return None, 'not activated yet'
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return None, 'unreadable'
    if _store_view(store, 'load_projects') is None:
        store.close()
        return None, 'unreadable'
    return store, None


def _db_status_lines(target: Path, disabled: set[str]) -> list[str]:
    """Project and GitHub budget lines from ONE read-only Store. Legacy JSON is never read here."""
    store, problem = _open_status_store(target / 'state' / storage.DB_NAME)
    if store is None:
        return [f'project state: controller.db {problem}', *budget_lines(None)]
    try:
        names = [p['name'] for p in _store_view(store, 'load_projects') if p['removed_at'] is None]
        quota_blocked = _quota_blocked(store)
        lines = []
        for name in names:
            views = _project_views(store, name)
            checkpoint = views['checkpoint']
            phase = checkpoint.get('phase', 'unknown') if checkpoint else 'idle'
            pending = ' (wrapper execution pending)' if views['marker'] is not None else ''
            lines.append(f'project {name}: phase {phase}{pending}')
            lines.append(f'project {name}: state '
                         f'{project_state(views, disabled=name in disabled, quota_blocked=quota_blocked)}')
        if not names:
            lines.append('projects: none with state')
        lines.extend(budget_lines(_store_view(store, 'load_budget')))
        return lines
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return ['project state: controller.db unreadable', *budget_lines(None)]
    finally:
        store.close()


def project_state(views: dict, *, disabled: bool = False, quota_blocked: bool = False, now: float | None = None,
                  scrub=str) -> str:
    """One derived execution state per project, computed from existing files only (no persisted state machine).

    Decision order: DISABLED, then RUNNING (a present wrapper marker: an admitted run whose settlement the controller
    has not yet reconciled; the marker is not proof that OpenCode is live), then WAITING (a retry in the future), then
    VERIFYING (ci/merge/postmerge), then WAITING for the shared AI availability check (code/repair only), then RECOVERING
    (code/repair with recovery evidence), then DUE (code/repair with no retry, block or marker: the next pass
    reconciles it), else IDLE. The retry reason is recorded failure text: `scrub` (the web's redaction) runs on it before
    it is cut, so no part of a credential survives at the cut. The quota reason is a fixed string.
    """
    if disabled:
        return 'DISABLED'
    now = time.time() if now is None else now
    checkpoint = views.get('checkpoint') if isinstance(views.get('checkpoint'), dict) else {}
    phase = checkpoint.get('phase')
    if views.get('marker') is not None:
        # The wrapper's unreleased execution: settlement is not reconciled yet.
        return 'RUNNING'
    retries = views.get('retries') if isinstance(views.get('retries'), dict) else {}
    key = f"{checkpoint.get('kind')}:{checkpoint.get('number')}" if checkpoint else 'selection:0'
    entry = retries.get(key) if isinstance(retries.get(key), dict) else None
    if entry is not None:
        try:
            until = float(entry.get('until', 0))
        except (TypeError, ValueError):
            until = 0.0
        if until > now:
            reason = scrub(str(entry.get('reason') or 'retry scheduled'))[:STATUS_REASON_LIMIT]
            when = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(until))
            return f'WAITING until {when} ({reason})'
    if phase in VERIFY_PHASES:
        # ci/merge/postmerge reconcile through a block: no agent session starts there.
        return 'VERIFYING'
    if quota_blocked and phase in RECOVERY_STATUS_PHASES:
        # code/repair never start a paid run while the shared quota is blocked.
        return f'WAITING for the shared AI availability check ({QUOTA_WAIT_REASON})'
    if phase in RECOVERY_STATUS_PHASES and (entry is not None or views.get('recovery')):
        return 'RECOVERING'
    if phase is None:
        return 'IDLE'
    if phase in RECOVERY_STATUS_PHASES and entry is None:
        # Due: no retry, no block and no marker. The next controller pass reconciles it; nothing is in flight.
        return 'DUE'
    return 'RUNNING'


def resolve_project(target: Path, value) -> dict:
    """The configured entry named by project NAME or by its repository (OWNER/REPO or GitHub URL). Unknown refuses."""
    doc = lifecycle_base._read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        raise lifecycle_base.LifecycleError('config.json is unreadable; no project can be resolved')
    text = str(value).strip()
    try:
        repo = canonical_repo(text).lower()
    except lifecycle_base.LifecycleError:
        repo = None
    found = [p for p in doc['projects'] if isinstance(p, dict) and (
        p.get('name') == text or (repo is not None and str(p.get('repo', '')).lower() == repo))]
    if len(found) != 1:
        # `text` is the caller's own input, echoed back (the same as the authored message); shown as written.
        message = f'{text} is not a configured project; use its name or OWNER/REPO'
        raise lifecycle_base.LifecycleError(message, public=message)
    if not isinstance(found[0].get('name'), str) or not PROJECT_NAME.fullmatch(found[0]['name']):
        raise lifecycle_base.LifecycleError('configured project name is unsafe')
    return found[0]


def _age(stamp, now: float) -> dict:
    """{at, age_seconds} for an epoch stamp that has passed; both None when absent or non-positive."""
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool) or stamp <= 0:
        return {'at': None, 'age_seconds': None}
    return {'at': _iso_utc(float(stamp)), 'age_seconds': max(0, int(now - float(stamp)))}


# ---- canonical repository names ------------------------------------------------------
REMOVE_REPO = re.compile(r'(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+?)(?:\.git)?/?', re.I)


PROJECT_NAME = storage.PROJECT_NAME_RE  # #127 V2 2d item 9: one rule, the controller's validate_config rule


def canonical_repo(value) -> str:
    """OWNER/REPOSITORY from a GitHub URL or the short form. Anything else refuses."""
    match = REMOVE_REPO.fullmatch(str(value).strip())
    if not match or match.group(1).split('/')[1] in ('.', '..'):
        raise lifecycle_base.LifecycleError('expected a GitHub repository URL or OWNER/REPOSITORY')
    return match.group(1)
