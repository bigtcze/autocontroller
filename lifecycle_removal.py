"""Project removal and uninstall: the removal checks (in-flight work, checkout state), the
removed-project marks and the uninstall of program, unit and state files. `remove` and `uninstall` are defined here.
`remove` runs the agent guard, then takes `operation`, then checks and confirms inside it. `uninstall` confirms first
and takes `operation` after the confirmation. A forced `remove` interrupts the owned session (#328) between the controller
stop and the runtime stop, and refuses with nothing changed when the interrupt cannot be confirmed."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
import sqlite3

import release_artifacts as ra
import storage

import lifecycle_base
import lifecycle_projects
import lifecycle_service
import lifecycle_units


# ---- uninstall ----------------------------------------------------------------------
# Removes only what install.sh and the lifecycle commands create: program files, the unit
# and CLI links when they point into this install, updates/, rollback/ and lifecycle.lock.
# config.json, state/ and checkouts are kept unless --purge (which never skips its typed word).

PURGE_WORD = 'purge'


def uninstall(target: Path, *, unit_dir: Path, bin_dir: Path, environ, yes: bool = False, purge: bool = False,
              ask=input, drain_timeout: float = lifecycle_service.DEFAULT_DRAIN_TIMEOUT, sleep=time.sleep,
              clock=time.monotonic) -> str:
    lifecycle_base.refuse_agent(environ, 'uninstall')
    lifecycle_base.refuse_checkout(target, 'uninstall')
    if purge:
        # --yes never bypasses this: the operator must type the word, or nothing changes.
        try:
            typed = ask(f'Type {PURGE_WORD} to also delete config.json and state/: ')
        except EOFError:
            typed = ''
        if typed.strip() != PURGE_WORD:
            raise lifecycle_base.LifecycleError('purge not confirmed; nothing changed')
    lifecycle_base.confirm('Uninstall AutoController program files', yes=yes, ask=ask)
    with lifecycle_base.operation(target):
        lifecycle_service._stop_after_drain(target, drain_timeout, sleep, clock)
        if lifecycle_service.systemctl('disable') != 0:
            raise lifecycle_base.LifecycleError('systemctl disable failed; program files left in place')
        if lifecycle_units._owned_link(unit_dir / lifecycle_service.RUNTIME_UNIT, target) and lifecycle_service.systemctl('disable', '--now', unit=lifecycle_service.RUNTIME_UNIT) != 0:
            raise lifecycle_base.LifecycleError('systemctl disable --now of the runtime service failed; program files left in place')
        if lifecycle_units._owned_link(unit_dir / lifecycle_service.WEB_UNIT, target) and lifecycle_service.systemctl('disable', '--now', unit=lifecycle_service.WEB_UNIT) != 0:
            raise lifecycle_base.LifecycleError('systemctl disable --now of the web service failed; program files left in place')
        for link in (unit_dir / lifecycle_service.UNIT, unit_dir / lifecycle_service.RUNTIME_UNIT, unit_dir / lifecycle_service.WEB_UNIT, bin_dir / 'autocontroller'):
            if lifecycle_units._owned_link(link, target):
                link.unlink()
        for name in ra.EXECUTABLE_PROGRAM_FILES + ra.DATA_PROGRAM_FILES + ra.GENERATED_FILES:
            (target / name).unlink(missing_ok=True)
        for name in ra.DATA_PROGRAM_DIRS + ('updates', 'rollback', 'runtime'):
            lifecycle_base._remove(target / name)
        if purge:
            (target / 'config.json').unlink(missing_ok=True)
            lifecycle_base._remove(target / 'state')
        lifecycle_units._daemon_reload()
    # Removed last: lifecycle.lock is only meaningful while the operation above holds it.
    (target / lifecycle_base.LIFECYCLE_LOCK).unlink(missing_ok=True)
    kept = ['checkouts under ~/repositories'] if purge else ['config.json', 'state/', 'checkouts under ~/repositories']
    return ('uninstalled program files; kept: ' + ', '.join(kept) +
            '. To reinstall: bash install.sh from a checkout, then autocontroller add')


LOCAL_GIT_TIMEOUT = 120


def _same_repo(url: str, repo: str) -> bool:
    try:
        return lifecycle_projects.canonical_repo(url).lower() == repo.lower()
    except lifecycle_base.LifecycleError:
        return False


def _config(target: Path) -> dict:
    doc = lifecycle_base._read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        raise lifecycle_base.LifecycleError('config.json is unreadable; refusing to change it')
    return doc


def _project(doc: dict, repo: str) -> dict:
    found = [p for p in doc['projects'] if isinstance(p, dict) and str(p.get('repo', '')).lower() == repo.lower()]
    if not found:
        raise lifecycle_base.LifecycleError(f'{repo} is not configured')
    if len(found) > 1:
        raise lifecycle_base.LifecycleError(f'{repo} is configured more than once; refusing to guess which to remove')
    name = found[0].get('name')
    if not isinstance(name, str) or not lifecycle_projects.PROJECT_NAME.fullmatch(name) or '..' in name:
        raise lifecycle_base.LifecycleError('configured project name is unsafe; refusing to touch its state')
    return found[0]


def in_flight(state: Path, name: str) -> list[str]:
    """Unfinished work that removal would strand: an owned or parked unfinished task, or an unreleased execution.

    Without controller.db the legacy cycle files are still authoritative (fail-closed guard, nothing is persisted).
    """
    db = state / storage.DB_NAME
    if not db.exists() and not db.is_symlink():
        pdir = state / 'projects' / name
        # Pre-activation only: the legacy files stay authoritative until controller.db exists.
        return [n for n in ('cycle.json', 'cycle.pending') if (pdir / n).exists() or (pdir / n).is_symlink()]
    try:
        store = storage.Store(db, readonly=True)
    except (storage.StorageError, sqlite3.Error, OSError):
        return ['controller.db unreadable']
    try:
        busy = []
        if store.load_checkpoint(name):
            busy.append('unfinished task')
        if store.parked_subjects(name):
            busy.append('parked task')
        if store.load_marker(name) is not None:
            busy.append('wrapper execution')
        return busy
    except (storage.StorageError, sqlite3.Error, ValueError, TypeError, KeyError):
        return ['controller.db unreadable']
    finally:
        store.close()


INTERRUPT_TIMEOUT = 90  # the controller's own bound for --interrupt-owned (controller_execution.interrupt_owned_execution)


def interrupt_owned_for_removal(target: Path, repo: str, entry: dict, name: str, *, environ) -> None:
    """Interrupt the sessions a forced removal would otherwise leave to resume after a restart (#328).

    The pending marker is the only proof of ownership, so the wrapper runs only when one exists. A missing
    controller.db means the install never activated, so nothing can be owned. An unreadable controller.db
    cannot be decided and fails closed. The wrapper is the one the controller runs, with the same env contract
    (controller_state.ProjectState.env) and the install's managed launcher (controller_config.OPENCODE_LAUNCHER).
    Any nonzero rc, timeout or OSError raises: the caller then changes nothing.
    """
    db = target / 'state' / storage.DB_NAME
    if not db.exists() and not db.is_symlink():
        return
    unreadable = 'controller.db is unreadable; the owned session cannot be ruled out, nothing was changed'
    try:
        store = storage.Store(db, readonly=True)
        try:
            marker = store.load_marker(name)
        finally:
            store.close()
    except (storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        raise lifecycle_base.LifecycleError(unreadable) from exc
    if marker is None:
        return
    # The controller's own expression (controller_state.ProjectState), so a `~/...` directory resolves the same way.
    directory = Path(str(entry.get('directory', ''))).expanduser().resolve()
    env = {**environ, 'AUTONOMY_PROJECT_ROOT': str(directory), 'AUTONOMY_PROJECT_NAME': name,
           'AUTONOMY_OPENCODE': str(target / 'managed_runtime.py'), 'AUTONOMY_QUOTA_STATE': str(db),
           'AUTONOMY_CONTROLLER_DB': str(db)}
    retry = 'nothing was changed; make sure the service is running (autocontroller start), then retry'
    try:
        proc = subprocess.run([sys.executable, str(target / 'opencode-project-safe.py'), '--interrupt-owned'],
                              cwd=str(directory), env=env, capture_output=True, text=True,
                              timeout=INTERRUPT_TIMEOUT, check=False)
        detail = (proc.stderr or proc.stdout).strip()[-400:]
        failure = None if proc.returncode == 0 else f'did not confirm (rc {proc.returncode}): {detail}'
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = f'could not be interrupted ({exc})'
    if failure is not None:
        raise lifecycle_base.LifecycleError(f'{repo} has an owned session that {failure}; {retry}')


def _git_out(checkout: Path, *args: str) -> str:
    try:
        proc = subprocess.run(['git', '-C', str(checkout), *args], capture_output=True, text=True,
                              timeout=LOCAL_GIT_TIMEOUT, check=False,
                              env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'git {args[0]} failed: {exc}') from exc
    if proc.returncode != 0:
        raise lifecycle_base.LifecycleError(f'git {args[0]} failed in checkout; refusing to delete it')
    return proc.stdout


def check_deletable(directory, repo: str, repositories: Path):
    """Refuse unless the checkout is a clean, fully pushed, managed clone directly under repositories.

    Runs before any change. Upstream state comes from the last fetch, so it is only as current
    as the local remote-tracking ref; no network is used.
    """
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise lifecycle_base.LifecycleError('configured checkout path is not absolute; refusing to delete it')
    path = Path(directory)
    if path.is_symlink() or not path.is_dir():
        raise lifecycle_base.LifecycleError(f'checkout {path} is missing or a link; refusing to delete it')
    if path.parent.resolve() != repositories.resolve():
        raise lifecycle_base.LifecycleError(f'checkout is not directly under {repositories}; refusing to delete it')
    if (path / '.git').is_symlink() or not (path / '.git').is_dir():
        raise lifecycle_base.LifecycleError('checkout is not a git repository; refusing to delete it')
    origins = [v.strip() for v in _git_out(path, 'config', '--get-all', 'remote.origin.url').splitlines() if v.strip()]
    if len(origins) != 1 or not _same_repo(origins[0], repo):
        raise lifecycle_base.LifecycleError('checkout origin does not match the configured repository; refusing to delete it')
    if _git_out(path, 'status', '--porcelain', '--ignored').strip():
        raise lifecycle_base.LifecycleError('checkout has uncommitted, untracked or ignored files; refusing to delete it')
    if _git_out(path, 'stash', 'list').strip():
        raise lifecycle_base.LifecycleError('checkout has stashed changes; refusing to delete it')
    try:
        _git_out(path, 'rev-parse', '--abbrev-ref', '@{u}')
    except lifecycle_base.LifecycleError as exc:
        raise lifecycle_base.LifecycleError('checkout has no upstream branch; refusing to delete it') from exc
    if _git_out(path, 'rev-list', '--count', '@{u}..HEAD').strip() != '0':
        raise lifecycle_base.LifecycleError('checkout has commits not pushed to its upstream; refusing to delete it')
    # Every local branch, not only HEAD: a branch without upstream, or with commits no remote has,
    # would be destroyed with the checkout.
    branches = _git_out(path, 'for-each-ref', '--format=%(refname:short)%09%(upstream)', 'refs/heads/')
    for line in branches.splitlines():
        name, _, upstream = line.partition('\t')
        if not upstream.strip():
            raise lifecycle_base.LifecycleError(f'local branch {name} has no upstream; refusing to delete it')
    if _git_out(path, 'log', '--branches', '--not', '--remotes', '--oneline').strip():
        raise lifecycle_base.LifecycleError('a local branch has commits no remote has; refusing to delete it')
    # Linked worktrees live outside this checkout and would be left dangling when it is deleted.
    worktrees = [l[len('worktree '):] for l in _git_out(path, 'worktree', 'list', '--porcelain').splitlines()
                 if l.startswith('worktree ')]
    if [Path(w).resolve() for w in worktrees] != [path.resolve()]:
        raise lifecycle_base.LifecycleError('checkout has linked worktrees; refusing to delete it')


def _mark_project_removed(db: Path, name: str) -> float:
    """Set removed_at on the project's active row. Returns the stamp so a later failure can undo exactly this write."""
    stamp = time.time()
    store = storage.Store(db)
    try:
        with store.write() as tx:
            tx.conn.execute("UPDATE projects SET removed_at = ? WHERE name = ? AND removed_at IS NULL", (stamp, name))
    finally:
        store.close()
    return stamp


def _unmark_project_removed(db: Path, name: str, stamp: float):
    """Undo _mark_project_removed (only the row carrying that stamp)."""
    store = storage.Store(db)
    try:
        with store.write() as tx:
            tx.conn.execute("UPDATE projects SET removed_at = NULL WHERE name = ? AND removed_at = ?", (name, stamp))
    finally:
        store.close()


# ---- remove one project -------------------------------------------------------------------
# Removes one entry from config.json. Memory, GitHub state and the checkout are kept unless
# --delete-local-data, which deletes only a clean, fully pushed managed clone directly under
# ~/repositories plus state/projects/<name>. state/memory is never touched.
def remove(target: Path, repo_arg: str, *, environ, yes: bool = False, force: bool = False,
           delete_local_data: bool = False, ask=input, repositories: Path | None = None,
           drain_timeout: float = lifecycle_service.DEFAULT_DRAIN_TIMEOUT, sleep=time.sleep, clock=time.monotonic) -> str:
    lifecycle_base.refuse_agent(environ, 'remove')
    repo = lifecycle_projects.canonical_repo(repo_arg)
    root = repositories if repositories is not None else Path.home() / 'repositories'
    with lifecycle_base.operation(target):
        lifecycle_base.refuse_while_transition_pending(target, 'the project list')  # #127 D: a pending transition blocks any settings write
        doc = _config(target)
        entry = _project(doc, repo)
        name = entry['name']
        busy = in_flight(target / 'state', name)
        if busy and not force:
            raise lifecycle_base.LifecycleError(f'{repo} has an in-flight cycle ({", ".join(busy)}); let it finish or use --force')
        # A parked task holds no execution and no checkout work (check_deletable still guards that), so --force may drop it.
        if busy and delete_local_data and busy != ['parked task']:
            # Deleting state/projects/<name> would destroy the cycle files that --force keeps.
            raise lifecycle_base.LifecycleError('--delete-local-data cannot run while a cycle is in flight')
        directory = entry.get('directory')
        if delete_local_data:
            check_deletable(directory, repo, root)
        lifecycle_base.confirm(f'Remove {repo} from AutoController' + (' and delete its local checkout' if delete_local_data else ''),
                yes=yes, ask=ask)
        # #328: a forced removal must not leave an owned session to resume on the next runtime start. The interrupt runs
        # after the controller stopped and before the runtime stops. Without --force a marker is refused by the re-check below.
        # With --delete-local-data the re-check refuses every in-flight state (a marker, an unreadable controller.db), so the
        # interrupt would only stop a session before a refusal: it is not run there.
        hook = (lambda: interrupt_owned_for_removal(target, repo, entry, name, environ=environ)) \
            if force and not delete_local_data else None
        was_active = lifecycle_service._stop_after_drain(target, drain_timeout, sleep, clock, before_runtime_stop=hook)
        # B5: the drain may have taken minutes. A cycle or an unpushed commit that appeared after
        # confirmation must refuse now, before any config write, and the service comes back.
        try:
            # --force keeps a cycle's files, but never lets --delete-local-data remove the checkout under one:
            # the post-drain re-check therefore runs whenever local data would be deleted, even with --force.
            left = in_flight(target / 'state', name) if not force or delete_local_data else []
            if left and not (force and left == ['parked task']):
                raise lifecycle_base.LifecycleError(f'{repo} started an in-flight cycle while draining; nothing was changed')
            if delete_local_data:
                check_deletable(directory, repo, root)
        except lifecycle_base.LifecycleError as exc:
            if was_active and not lifecycle_service.start_service():
                raise lifecycle_base.LifecycleError(f'{exc}; the service did not restart, run autocontroller start') from exc
            raise
        db = target / 'state' / storage.DB_NAME
        marked = None
        try:
            if delete_local_data and db.is_file():  # never create controller.db here: an un-activated install has no rows
                # Marked before any deletion: if this write fails, the checkout and state directory are still intact.
                marked = _mark_project_removed(db, name)
            doc['projects'] = [p for p in doc['projects'] if p is not entry]
            lifecycle_base._write_json(target / 'config.json', doc)
        except BaseException:
            # The old config is still in place: undo the row mark, bring the service back as it was, then raise.
            if marked is not None:
                _unmark_project_removed(db, name, marked)
            if was_active:
                lifecycle_service.start_service()
            raise
        if doc['projects']:
            if was_active and not lifecycle_service.start_service():
                raise lifecycle_base.LifecycleError(f'{repo} removed from config, but the service did not restart; run autocontroller start')
        elif lifecycle_service.systemctl('disable', '--now') != 0:
            raise lifecycle_base.LifecycleError(f'{repo} removed from config, but systemctl disable --now failed')
        if delete_local_data:
            shutil.rmtree(Path(directory))
            lifecycle_base._remove(target / 'state' / 'projects' / name)
    if delete_local_data:
        return (f'removed {repo}; deleted checkout {directory}, state/projects/{name} and its controller.db rows '
                f'(marked removed); memory and GitHub state kept')
    return (f'removed {repo}; kept checkout {directory}, state/projects/{name} and controller.db rows; '
            f'memory and GitHub state kept')
