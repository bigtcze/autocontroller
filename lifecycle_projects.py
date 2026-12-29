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
import lifecycle_liveness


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
            'retries': store.load_retries(name), 'recovery': store.load_recovery(name),
            'backoff': store.load_backoff(name)}


# The oldest schema the status readers can read. Schema 3 added retries.deferred, which load_retries selects, so
# schemas 1 and 2 raise on every status read (#301). Newer schemas are additive and stay readable without an upgrade
# (tests/test_lifecycle_status: a schema-4 read never migrates). Status must never migrate; the controller does.
STATUS_MIN_SCHEMA = 3

# Only the schema 1 upgrade imports the roles (the Oh My OpenCode Slim config); every older schema just migrates.
PENDING_MIGRATION_LINE = ('controller.db pending migration: its schema is older than this release, so it is not yet '
                          'migrated; run `autocontroller start` to migrate it')


def database_state(db_path: Path) -> str:
    """One word for the controller.db state every status view shows: normal | pending_migration | absent | unreadable.

    pending_migration means the controller has not migrated the database to this release (`user_version` below
    storage.SCHEMA_VERSION). That includes a schema the readers can still read (STATUS_MIN_SCHEMA..current-1): writes are
    refused until the controller migrates it, so reporting it as normal would hide that (#301). The readers still read the
    data where the schema allows it; only the reported state differs.
    """
    if not db_path.is_file():
        return 'absent'
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return 'unreadable'
    try:
        if storage.user_version(store.read()) < storage.SCHEMA_VERSION:
            return 'pending_migration'
        return 'normal' if _store_view(store, 'load_projects') is not None else 'unreadable'
    except sqlite3.Error:
        return 'unreadable'
    finally:
        store.close()


def _open_status_store(db_path: Path, *, allow_pending: bool = False):
    """(Store, None) for a readable controller.db the readers can query, else (None, problem).

    problem is 'not activated yet', 'pending migration' (a schema below STATUS_MIN_SCHEMA: readers must not query the
    old shape, so the controller's locked activation migrates it first; a schema 3..7 is read, not refused) or
    'unreadable'. `allow_pending` is for the one reader that must see the old schema: the v1.x update's legacy
    marker check, which runs before anything is stopped.
    """
    if not db_path.is_file():
        return None, 'not activated yet'
    try:
        store = storage.Store(db_path, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return None, 'unreadable'
    # The reader gate (STATUS_MIN_SCHEMA), not the reported state (database_state reports any schema below
    # storage.SCHEMA_VERSION as pending). A schema the readers cannot read yet is refused here, before any query.
    try:
        schema_too_old_to_read = not allow_pending and storage.user_version(store.read()) < STATUS_MIN_SCHEMA
    except sqlite3.Error:
        schema_too_old_to_read = False  # not decidable here: the reads below report unreadable, as before
    if schema_too_old_to_read:
        store.close()
        return None, 'pending migration'
    if _store_view(store, 'load_projects') is None:
        store.close()
        return None, 'unreadable'
    return store, None


def status_state(views: dict, target: Path, *, disabled: bool = False, quota_blocked: bool = False,
                 now: float | None = None, scrub=str, deadline: float | None = None) -> str:
    """project_state with the runtime's activity answer for the marker. The one entry point every status view uses.

    `deadline` (a time.monotonic() instant) bounds the activity probe; a status read passes one shared instant for all projects.
    """
    active = None if disabled or views.get('marker') is None \
        else lifecycle_liveness.session_active(views['marker'], target, deadline)
    return project_state(views, disabled=disabled, quota_blocked=quota_blocked, now=now, scrub=scrub, active=active)


def _db_status_lines(target: Path, disabled: set[str]) -> list[str]:
    """Project and GitHub budget lines from ONE read-only Store. Legacy JSON is never read here.

    A database below this release's schema is reported as a pending migration (the first line), and its readable views
    are still shown below it, so an older schema's data stays visible without claiming the database is current (#301).
    """
    db_path = target / 'state' / storage.DB_NAME
    store, problem = _open_status_store(db_path)
    if store is None and problem == 'pending migration':
        return [PENDING_MIGRATION_LINE, *budget_lines(None)]
    if store is None:
        return [f'project state: controller.db {problem}', *budget_lines(None)]
    prefix = [PENDING_MIGRATION_LINE] if database_state(db_path) == 'pending_migration' else []
    try:
        names = [p['name'] for p in _store_view(store, 'load_projects') if p['removed_at'] is None]
        quota_blocked = _quota_blocked(store)
        lines = []
        # One activity budget for every project in this read, as management.status uses (not multiplied per project).
        deadline = time.monotonic() + lifecycle_liveness.STATUS_PROBE_SECONDS
        for name in names:
            views = _project_views(store, name)
            checkpoint = views['checkpoint']
            phase = checkpoint.get('phase', 'unknown') if checkpoint else 'idle'
            pending = ' (wrapper execution pending)' if views['marker'] is not None else ''
            lines.append(f'project {name}: phase {phase}{pending}')
            lines.append(f'project {name}: state '
                         f'{status_state(views, target, disabled=name in disabled, quota_blocked=quota_blocked, deadline=deadline)}')
        if not names:
            lines.append('projects: none with state')
        lines.extend(budget_lines(_store_view(store, 'load_budget')))
        return [*prefix, *lines]
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return ['project state: controller.db unreadable', *budget_lines(None)]
    finally:
        store.close()


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _stamp(value) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _state(code: str, until: float, reason, now: float, scrub, default: str = '') -> str:
    """`CODE until <ISO> (<reason>)`: the future `until` and the bounded, scrubbed reason; each part only when present."""
    text = scrub(str(reason or default))[:STATUS_REASON_LIMIT]
    parts = [code]
    if until > now:
        parts.append(f'until {_iso_utc(until)}')
    if text:
        parts.append(f'({text})')
    return ' '.join(parts)


def project_state(views: dict, *, disabled: bool = False, quota_blocked: bool = False, now: float | None = None,
                  scrub=str, active: bool | None = None) -> str:
    """One derived execution state per project, computed from existing files and one optional activity probe.

    `active` is the runtime's answer for the marker's session (status_state): True only when OpenCode confirms it.
    Decision order:
    - DISABLED.
    - RECOVERY_FAILED: two or more failures of a non-deferred checkpoint retry, or of the worker backoff, while that
      retry or backoff is still in the future. It shows the reason and the next retry.
    - A marker: RUNNING only with confirmed activity, including after an expired backoff. Otherwise RECOVERING when a
      recorded backoff failure, a recovery row, or a non-deferred code/repair retry exists; else UNVERIFIED. A marker is
      never proof on its own that OpenCode is live.
    The checkpoint-retry form of RECOVERY_FAILED needs a marker; the backoff form also applies to code/repair without one.
    - WAITING (a future retry, deferred or not), VERIFYING (ci/merge/postmerge), WAITING for the shared AI availability
      check (code/repair), RECOVERING (code/repair with recovery evidence), IDLE (no checkpoint), else DUE (the next pass reconciles it).
    A deferred retry is an external dependency, not recovery evidence: it never makes a state RECOVERING.
    The retry and backoff reasons are recorded failure text: `scrub` (the web's redaction) runs on them before they are cut,
    so no part of a credential survives at the cut. The quota reason is a fixed string.
    """
    if disabled:
        return 'DISABLED'
    now = time.time() if now is None else now
    checkpoint = views.get('checkpoint') if isinstance(views.get('checkpoint'), dict) else {}
    phase = checkpoint.get('phase')
    marker = views.get('marker')
    recovery_phase = phase in RECOVERY_STATUS_PHASES
    retries = views.get('retries') if isinstance(views.get('retries'), dict) else {}
    key = f"{checkpoint.get('kind')}:{checkpoint.get('number')}" if checkpoint else 'selection:0'
    entry = retries.get(key) if isinstance(retries.get(key), dict) else None
    entry_until = _stamp(entry.get('until')) if entry is not None else 0.0
    backoff = views.get('backoff') if isinstance(views.get('backoff'), dict) else {}
    backoff_failures = _count(backoff.get('failures'))
    backoff_until = _stamp(backoff.get('until'))
    # The retry or backoff that the recovery states report: the checkpoint's own retry while its `until` is still in the
    # future, otherwise the live backoff. An expired retry must not hide a live backoff's reason and next retry.
    # A deferred retry is an external dependency, not recovery evidence, so it never supplies the reason either.
    if entry is not None and entry_until > now and not entry.get('deferred'):
        pending = (entry_until, entry.get('reason'))
    else:
        pending = (backoff_until, backoff.get('reason'))
    if marker is not None and entry is not None and not entry.get('deferred') and _count(entry.get('failures')) >= 2 \
            and entry_until > now:
        return _state('RECOVERY_FAILED', entry_until, entry.get('reason'), now, scrub)
    if (marker is not None or recovery_phase) and backoff_failures >= 2 and backoff_until > now:
        return _state('RECOVERY_FAILED', backoff_until, backoff.get('reason'), now, scrub)
    if marker is not None:
        # Once the backoff has expired, confirmed activity is RUNNING; without confirmation the marker is RECOVERING
        # (a recorded failure) or UNVERIFIED (none recorded).
        if active is True:
            return 'RUNNING'
        if backoff_failures >= 1 or views.get('recovery') or (recovery_phase and entry is not None and not entry.get('deferred')):
            return _state('RECOVERING', *pending, now, scrub)
        return _state('UNVERIFIED', 0.0, 'no active OpenCode session' if active is False else
                      'OpenCode activity not confirmed', now, scrub)
    if entry is not None and entry_until > now:
        return _state('WAITING', entry_until, entry.get('reason'), now, scrub, default='retry scheduled')
    if phase in VERIFY_PHASES:
        # ci/merge/postmerge reconcile through a block: no agent session starts there.
        return 'VERIFYING'
    if quota_blocked and recovery_phase:
        # code/repair never start a paid run while the shared quota is blocked.
        return f'WAITING for the shared AI availability check ({QUOTA_WAIT_REASON})'
    if recovery_phase and ((entry is not None and not entry.get('deferred')) or views.get('recovery') or backoff_failures > 0):
        return _state('RECOVERING', *pending, now, scrub)
    if phase is None:
        return 'IDLE'
    # Due: no retry, no block and no marker. The next controller pass reconciles it; nothing is in flight.
    return 'DUE'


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
