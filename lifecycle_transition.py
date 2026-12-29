"""The one transition path: preconditions, `_transition` with its records (transition, action
and history), `recover` and the checks that refuse a pending update or rollback. `_transition` is called only by update
and rollback (lifecycle.py), under lifecycle.lock that they took through `operation`; it takes no lock itself. `recover`
takes `operation` itself and drives the swap and restore helpers directly."""
from __future__ import annotations

import secrets
import time
from pathlib import Path

import storage

import lifecycle_base
import lifecycle_database
import lifecycle_legacy
import lifecycle_program
import lifecycle_release
import lifecycle_service
import lifecycle_snapshot
import lifecycle_units


def ensure_no_incoming(target: Path):
    """Refuse before anything is stopped: a leftover incoming snapshot is not ours to restore."""
    incoming = target / 'rollback' / 'incoming'
    if incoming.exists() or incoming.is_symlink():
        raise lifecycle_base.LifecycleError('rollback/incoming exists: an earlier transition did not finish; ' + lifecycle_base.RECOVER_HINT)


def ensure_no_swap(target: Path):
    """A leftover v1.0.0 rollback/swap is the only copy of the release that rollback replaced. Refuse, never overwrite."""
    swap = target / 'rollback' / 'swap'
    if swap.exists() or swap.is_symlink():
        raise lifecycle_base.LifecycleError('rollback/swap exists: a v1.0.0 rollback did not finish; resolve it with the installed '
                             "release's `autocontroller rollback --recover` before updating or rolling back")


def ensure_no_record(target: Path):
    """An unfinished transition (updates/transition.json) is refused before anything is stopped."""
    if lifecycle_base._present(target / storage.TRANSITION_RECORD):
        raise lifecycle_base.LifecycleError('an earlier transition did not finish; ' + lifecycle_base.RECOVER_HINT)


def ensure_transition_allowed(target: Path, tree: Path, verb: str, *, state_replaced: bool = False):
    """Every refusal that can be decided before the service is stopped (D4, D6 items 9 and 14).

    `verb` is 'update' or 'rollback', used in the JSON-only refusal wording. Reads only; never writes.
    `state_replaced` is rollback --restore-state: the previous release's state copy replaces controller.db.
    """
    ensure_no_incoming(target)
    ensure_no_swap(target)
    ensure_no_record(target)
    lifecycle_units.ensure_no_transient_unit(verb)
    ensure_database_compatible(target, tree, verb, state_replaced=state_replaced)


def ensure_database_compatible(target: Path, tree: Path, verb: str, *, state_replaced: bool = False):
    """The controller.db part of the gate: a JSON-only target or an unreadable schema refuses (D6 items 9, 14).

    Run before the stop and again after it (a drain can take minutes, and activation can publish a database).
    With `state_replaced` (rollback --restore-state) the previous copy replaces controller.db, so the live schema is not
    read; the JSON-only refusal still applies.
    """
    if not (target / 'state' / storage.DB_NAME).exists():
        return  # no SQLite state yet: a JSON-only target is allowed (D6 item 14)
    allowed = lifecycle_database.target_schema_read_write(tree)
    if allowed is None:
        raise lifecycle_base.LifecycleError(f'{verb} to a JSON-only release is unsupported once SQLite state is authoritative')
    if state_replaced:
        return
    version = lifecycle_database.current_schema_version(target)
    if version not in allowed:
        hint = lifecycle_snapshot._restore_state_hint(tree) if verb == 'rollback' else ''
        raise lifecycle_base.LifecycleError(f'{verb} refused: controller.db schema {version} is not readable/writable by the target '
                             f'(supports {list(allowed)}); nothing was stopped{hint}')


TRANSITION_RESULTS = {'update': ('rolled_back', 'rollback_unhealthy'),
                      'rollback': ('failed_restored', 'failed_unhealthy')}


def _write_transition(target: Path, doc: dict):
    path = target / storage.TRANSITION_RECORD
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lifecycle_base._write_json(path, doc)


def _transition(target: Path, action: str, source_tree: Path, source_program: dict, *, source_absent=(),
                from_tag: str | None, to_tag: str | None, drain_timeout: float | None, health_seconds: int, check,
                sleep, clock, ready_timeout: float, unit_dir: Path | None = None, state_source: Path | None = None,
                legacy_retire: list[dict] | None = None):
    """The one version transition used by update and rollback (D4 steps 1-8).

    #127 V2 2d: `legacy_retire` (candidates from _legacy_retirement_plan) is written as the legacy-retire request
    after the snapshot and before the install, under the transition id. Every abort removes it, so a failed or
    restored transition never leaves a request for the old release's controller state.

    Preconditions, then the record (staged), stop, snapshot into rollback/incoming, install and prune,
    verify. The stop drains the workers first when `drain_timeout` is a number (rollback); None stops at once with no
    drain (plain update, #338: a running session is interrupted and its checkpoint is kept).
    Success: record committing, commit_swap (incoming becomes previous), history, remove record.
    Failure: stop, abort_swap (restore incoming), verify the restore, history, remove record, raise.

    #127 V2 (item 3): `unit_dir` is the user unit directory of this install. With it, the units the NEW tree declares
    are linked there (a foreign file at a declared unit path refuses before any stop), `daemon-reload` runs after
    the program swap, and the verified start follows the new tree's unit set. The links this transition creates are
    recorded in the transition record, so a failure or an interrupted recover removes exactly those. None (the
    library default) links nothing, as before.
    """
    ensure_transition_allowed(target, source_tree, action, state_replaced=state_source is not None)
    current = lifecycle_program.installed_program(target)
    # The copy's size and the free space are checked before anything is stopped. Reads only.
    sc = lifecycle_snapshot._state_copy_module()
    try:
        state_plan = sc.plan(target)
        sc.ensure_space(target, state_plan)
    except sc.StateCopyError as exc:
        raise lifecycle_base.LifecycleError(f'{action} refused before any stop: {exc}') from exc
    new_units = lifecycle_units.tree_units(source_program)
    old_units = lifecycle_units.tree_units(current)
    # #127 R8: a controller unit that another install owns refuses before anything is stopped.
    lifecycle_units.refuse_foreign_controller_unit(unit_dir, target)
    # Pre-stop: a foreign file or link at a unit path this tree declares refuses before anything is stopped (item 3).
    # The controller unit is linked by install.sh and never by a transition, so only the other declared units are linked.
    link_units = tuple(unit for unit in new_units if unit != lifecycle_service.UNIT)
    pending_links = lifecycle_units.plan_unit_links(unit_dir, target, link_units) if unit_dir is not None else []
    # The planned links are recorded before anything is stopped or created, so a crash at any later point leaves
    # recover the names to remove. remove_unit_links only removes an entry that still points into this install.
    # The incoming program set is recorded too: an interrupted copy can leave PROGRAM.json naming the old set, and
    # recover prunes from the recorded set, not from the install (#127).
    doc = {'id': secrets.token_hex(8), 'action': action, 'from': from_tag, 'to': to_tag,
           'service_active': lifecycle_service.needs_stop(lifecycle_service.unit_state()), 'phase': 'staged', 'created_at': int(time.time()),
           'links': pending_links, 'programs': lifecycle_program._record_program(source_program)}
    record = target / storage.TRANSITION_RECORD
    _write_transition(target, doc)
    try:
        active = lifecycle_service._stop_after_drain(target, drain_timeout, sleep, clock, units=old_units)
    except BaseException as exc:
        # #127 E: the record goes whatever stopped the drain or the stop (KeyboardInterrupt included), so the controller
        # never sits in candidate mode. A stop that failed part way can leave the service stopped while the install is
        # unchanged: when the controller is no longer active, it is started again before the record is removed.
        was_active = bool(doc['service_active'])
        if was_active:
            try:
                still_active = lifecycle_service.unit_state()['ActiveState'] == 'active'
            except lifecycle_base.LifecycleError:
                still_active = False  # unreadable: the start is issued, as the service may be down
            if not still_active:
                started = lifecycle_service.start_service(old_units)
                lifecycle_base._remove(record)
                if not started:
                    reason = str(exc) or exc.__class__.__name__
                    raise lifecycle_base.LifecycleError(f'{reason}; service did not restart; run `autocontroller start`') from exc
                raise
        lifecycle_base._remove(record)
        raise
    try:
        # The stop can take minutes (a rollback drains first): a controller.db or a JSON-only/schema change that appeared meanwhile must
        # refuse now, after the stop, with the service restored as it was. Our own record is not a refusal here.
        ensure_database_compatible(target, source_tree, action, state_replaced=state_source is not None)
        if action == 'update':
            lifecycle_legacy._refuse_unconfirmed_legacy_markers(target, from_tag, legacy_retire)
    except Exception as exc:
        if active and not lifecycle_service.start_service(old_units):
            lifecycle_base._remove(record)
            raise lifecycle_base.LifecycleError(f'{exc}; service did not restart; run `autocontroller start`') from exc
        lifecycle_base._remove(record)
        raise
    created_links: list[str] = []
    state_touched = False  # set once a previous state copy starts to replace the live state (rollback --restore-state)
    try:
        # Taken after the stop, so the databases are quiescent. A plan that fails now (a
        # special file, an unknown link) refuses before install, and the service is restored by the except below.
        try:
            post_stop = sc.plan(target)
        except sc.StateCopyError as exc:
            raise lifecycle_base.LifecycleError(f'{action} refused after the stop: {exc}') from exc
        lifecycle_snapshot.snapshot(target, target / storage.ROLLBACK_INCOMING, current, state_entries=post_stop)
        if legacy_retire:
            # After the snapshot: the V1.1 copy never holds this request. Removed again by every abort below.
            lifecycle_legacy.write_legacy_request(target, doc['id'], legacy_retire)
        lifecycle_program.install_program_files(source_tree, target, source_program, source_absent)
        if state_source is not None:
            # The previous release's state comes back with its program files. The current state is already
            # in incoming, so a failure here is undone from that copy.
            state_touched = True
            lifecycle_snapshot.restore_state_copy(target, state_source, 'rollback --restore-state could not put the previous state back')
        lifecycle_program._prune(target, current, source_program)
        if unit_dir is not None:
            # The new tree's links, then daemon-reload so systemd sees them before the verified start.
            created_links = lifecycle_units.create_unit_links(unit_dir, target, link_units)
            lifecycle_units._daemon_reload()
    except Exception:
        # Restore the state first (only when it was replaced), then incoming (a no-op when the snapshot never
        # completed), then start a service that ran. A state restore that fails keeps incoming and the record for
        # recover and does not start the service. The record goes only after both, so a failed restore leaves it.
        # Links this transition planned go too (only where they still point into this install).
        if unit_dir is not None:
            lifecycle_units.remove_unit_links(unit_dir, target, pending_links)
        lifecycle_legacy._drop_legacy_request_below_v2(target, from_tag)
        if state_touched:
            lifecycle_snapshot.restore_state_from_incoming(target, 'the transition failed during install', action)
        lifecycle_snapshot.abort_swap(target, source_program)
        if unit_dir is not None:
            lifecycle_units._reload_quietly()
        if active:
            lifecycle_service.start_service(old_units)
        lifecycle_base._remove(record)
        raise
    reasons: list[str] = []
    ok = lifecycle_service.verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                  ready_timeout=ready_timeout, reasons=reasons, units=new_units)
    if ok:
        # #127 F: the phase is committing from here. Units are enabled before history and the record go, so a crash
        # while enabling leaves the record for recover, which enables them again (recover reads the record's links).
        _write_transition(target, {**doc, 'phase': 'committing', 'links': created_links})  # links actually created; programs kept
        lifecycle_snapshot.commit_swap(target)
        if action == 'rollback':
            lifecycle_legacy._drop_legacy_request_below_v2(target, to_tag)
        # #127: units the installed tree no longer declares are retired before the record goes, so a crash here is
        # finished by recover. Their warnings never fail the committed transition (see _retire_undeclared_units).
        retired = lifecycle_units._retire_undeclared_units(unit_dir, target) if unit_dir is not None else []
        enabled = lifecycle_units._enable_new_units(created_links, service_active=active) if unit_dir is not None else []
        append_history(target, {'action': action, 'from': from_tag, 'to': to_tag, 'result': 'ok'})
        lifecycle_base._remove(record)
        lifecycle_release.prune_runtime_packages(target)
        return (retired + enabled) if unit_dir is not None else []
    reason = '; '.join(reasons) or 'health check failed'
    lifecycle_service._stop_unhealthy(target, units=new_units)
    lifecycle_legacy._drop_legacy_request_below_v2(target, from_tag)
    try:
        has_copy = lifecycle_snapshot._incoming_has_state_copy(target)
    except lifecycle_base.LifecycleError as exc:
        raise lifecycle_base.LifecycleError(f'failed {action} ({reason}), and its snapshot could not be read ({exc}); the service '
                             'was left stopped and the transition record kept; after fixing the snapshot, '
                             + lifecycle_base.RECOVER_HINT) from exc
    if has_copy:
        # The controller state is put back from the copy before the program files are. The copy lives
        # in rollback/incoming, which abort_swap deletes, so this runs first. A failure keeps incoming and the record
        # for recover, and the service stays stopped: a migrated database must never run with the old program files.
        lifecycle_snapshot.restore_state_from_incoming(target, reason, action)
    lifecycle_snapshot.abort_swap(target, source_program)
    # The units of the restored tree: a v1.1.x tree restored after a failed migration has no runtime unit to start.
    restored_units = lifecycle_units.tree_units(lifecycle_program.installed_program(target))
    if unit_dir is not None:
        lifecycle_units.remove_unit_links(unit_dir, target, pending_links)  # links this transition created go with the new tree
        lifecycle_units._reload_quietly()
    restore_reasons: list[str] = []
    restored = lifecycle_service.verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep,
                        clock=clock, ready_timeout=ready_timeout, reasons=restore_reasons, units=restored_units)
    restore_reason = '; '.join(restore_reasons) or 'restore health check failed'
    entry = {'action': action, 'from': from_tag, 'to': to_tag,
             'result': TRANSITION_RESULTS[action][0 if restored else 1], 'reason': reason}
    if not restored:
        entry['restore_reason'] = restore_reason
    append_history(target, entry)
    lifecycle_base._remove(record)
    if action == 'update':
        if active:
            state = 'restored and running' if restored else 'restored but NOT healthy; inspect the service'
        else:
            state = ('restored (service was stopped and is not started; its check passes)' if restored
                     else 'restored but its check FAILS; inspect the install')
        if not restored:
            state += f' ({restore_reason})'
        raise lifecycle_base.LifecycleError(f'update to {to_tag} failed its health check ({reason}); '
                             f'previous {from_tag or "version"} {state}')
    outcome = ('the current release was restored' if restored else
               f'the current release was restored but NOT healthy ({restore_reason})')
    raise lifecycle_base.LifecycleError(f'rollback to {to_tag} failed its health check ({reason}); {outcome}')


def _recorded(target: Path, action: str, to_tag: str | None, run):
    """Run one update or rollback under lifecycle.lock with its progress record (#127 slice 3).

    The `running` write comes before `run` changes anything: if it cannot be written, the refusal is raised here and
    nothing is stopped. The final write cannot change the outcome. A successful `run` stays a success: if its
    `completed` write fails, the result is returned with a warning appended, because the install already changed. A
    failing run stays a failure: the original exception is re-raised unchanged even when its `failed` write fails.
    """
    from_tag = lifecycle_program.installed_version(target)
    started = time.time()
    write_action_record(target, action, 'running', from_tag=from_tag, to_tag=to_tag,
                        message=f'{action} is running', started=started)
    try:
        message = run()
    except BaseException as exc:
        try:
            write_action_record(target, action, 'failed', from_tag=from_tag, to_tag=to_tag,
                                message=str(exc) or exc.__class__.__name__, started=started, finished=time.time())
        except (OSError, lifecycle_base.LifecycleError):
            pass  # the original failure is what the caller must see; the 'running' record still shows the run
        raise
    try:
        # The tag on disk after the run is the outcome: a plain update names no tag up front (tag is None).
        installed = lifecycle_program.installed_version(target) or to_tag
        write_action_record(target, action, 'completed', from_tag=from_tag, to_tag=installed, message=message,
                            started=started, finished=time.time())
    except (OSError, lifecycle_base.LifecycleError) as exc:
        return f'{message}\nwarning: the progress record could not be updated ({exc.__class__.__name__}); the result above is the outcome'
    return message


# #127 slice 3: the progress record of a web-started update or rollback. It lives under updates/, which no state copy,
# restore, program swap or prune touches, so it survives both. Written by the CLI action only (never by the web).
ACTION_RECORD = Path('updates') / 'action.json'


ACTION_RECORD_SCHEMA = 1


def write_action_record(target: Path, action: str, status: str, *, from_tag: str | None, to_tag: str | None,
                        message: str, started: float, finished: float | None = None):
    """updates/action.json, atomically, 0600: action, tags, status, times and one message line. The message is the
    result or failure text, which can name install paths and gh stderr, so the web reads it only through
    management.updates_status, which redacts it (no secret reaches the browser)."""
    path = target / ACTION_RECORD
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lifecycle_base._write_json(path, {'schema': ACTION_RECORD_SCHEMA, 'action': action, 'status': status, 'from': from_tag,
                       'to': to_tag, 'message': str(message)[:2000], 'started': started, 'finished': finished})


def read_action_record(target: Path) -> dict | None:
    """The progress record, or None when absent or unreadable (a status read never raises for it)."""
    doc = lifecycle_base._read_json(target / ACTION_RECORD)
    return doc if isinstance(doc, dict) and doc.get('schema') == ACTION_RECORD_SCHEMA else None


def _read_record(target: Path) -> dict | None:
    """The transition record, or None when absent. A present but unreadable record refuses (fail closed)."""
    path = target / storage.TRANSITION_RECORD
    if not lifecycle_base._present(path):
        return None
    doc = lifecycle_base._read_json(path)
    if (not isinstance(doc, dict) or doc.get('action') not in TRANSITION_RESULTS
            or doc.get('phase') not in ('staged', 'committing')):
        raise lifecycle_base.LifecycleError('updates/transition.json is unreadable or has an unknown action/phase; '
                             'inspect it before recovering')
    return doc


def recover(target: Path, *, yes: bool = False, environ, ask=input, drain_timeout: float = lifecycle_service.DEFAULT_DRAIN_TIMEOUT,
            health_seconds: int = 30, check=None, sleep=time.sleep, clock=time.monotonic,
            ready_timeout: float = lifecycle_service.DEFAULT_READY_TIMEOUT, unit_dir: Path | None = None) -> str:
    """Finish or undo an interrupted version transition (`rollback --recover` or `update --recover`).

    staged (a record in phase staged, or a bare v1.0.0 rollback/incoming): restore incoming, verify, clear the record.
    committing: the install already is the target. Finish the store move (incoming -> previous) if it is still
    pending, verify only when the service was active, then clear the record.
    A leftover v1.0.0 previous.old is deleted. A leftover rollback/swap is refused (v1.0.0 shape).
    Each step is idempotent: a crash at any point is finished by the next call.
    """
    lifecycle_base.refuse_agent(environ, 'recover')
    lifecycle_base.refuse_checkout(target, 'recover')
    lifecycle_base.confirm('Recover the interrupted version transition', yes=yes, ask=ask)
    record_path = target / storage.TRANSITION_RECORD
    incoming = target / storage.ROLLBACK_INCOMING
    aside = target / 'rollback' / 'previous.old'
    with lifecycle_base.operation(target):
        done_note = lifecycle_snapshot._discard_done(target)
        ensure_no_swap(target)
        doc = _read_record(target)
        if doc is None and not lifecycle_base._present(incoming):
            if not lifecycle_base._present(aside):
                raise lifecycle_base.LifecycleError('nothing to recover: no transition record, rollback/incoming or previous.old')
            version = lifecycle_program.installed_version(target)
            lifecycle_base._remove(aside)
            append_history(target, {'action': 'rollback', 'from': version, 'to': version, 'result': 'recovered'})
            return 'removed the leftover previous.old; the transition had already completed' + done_note
        # #127 R8: a controller unit that another install owns refuses before anything is changed or stopped, in both the
        # committing and the staged branch.
        lifecycle_units.refuse_foreign_controller_unit(unit_dir, target)
        if doc is not None and doc['phase'] == 'committing':
            # Changes no program file. Verification and any start happen only for a service that was active.
            active = bool(doc.get('service_active'))
            if lifecycle_base._present(incoming):
                lifecycle_snapshot.commit_swap(target)
            if doc['action'] == 'rollback':
                lifecycle_legacy._drop_legacy_request_below_v2(target, lifecycle_program.installed_version(target))
            if active:
                reasons: list[str] = []
                if not lifecycle_service.verified(target, active=True, units=lifecycle_units.tree_units(lifecycle_program.installed_program(target)),
                                health_seconds=health_seconds, check=check, sleep=sleep,
                                clock=clock, ready_timeout=ready_timeout, reasons=reasons):
                    lifecycle_service._stop_unhealthy(target, units=lifecycle_units.tree_units(lifecycle_program.installed_program(target)))
                    raise lifecycle_base.LifecycleError('the committed transition is NOT healthy and the service is NOT running '
                                         f'({"; ".join(reasons) or "health check failed"}); '
                                         'transition record kept; inspect before retrying')
            # A crash after commit may have skipped the enable of the units this transition linked (item 3).
            # #127: a crash after commit_swap skipped the retirement of the units the installed tree does not declare.
            enable_notes = ''
            if unit_dir is not None:
                enable_notes += ''.join(f'\nwarning: {w}' for w in lifecycle_units._retire_undeclared_units(unit_dir, target))
            if unit_dir is not None and doc.get('links'):
                enable_notes += ''.join(f'\nwarning: {w}' for w in lifecycle_units._enable_new_units(doc['links'],
                                                                                   service_active=active))
            record_path.unlink(missing_ok=True)
            lifecycle_base._remove(aside)
            append_history(target, {'action': doc['action'], 'from': doc.get('from'),
                                    'to': lifecycle_program.installed_version(target), 'result': 'recovered'})
            return ('finished the committed transition; service left ' + ('running' if active else 'stopped')
                    + enable_notes + lifecycle_units._web_restart_note(target) + done_note)
        # staged: the install may hold a partial set; incoming is the only copy of what it replaced.
        from_tag = doc.get('from') if doc else lifecycle_program.installed_version(incoming)
        state_copy = None
        # #127: the set this transition installed comes from its record. A record without it, or a bare v1.0.0 incoming
        # with no record, falls back to the install's own set and this release's (validated before anything stops).
        recorded = lifecycle_program._program_from_record(doc) if doc is not None else None
        attempted = recorded if recorded is not None else lifecycle_program._union_program(lifecycle_program.installed_program(target), lifecycle_program.current_program())
        if lifecycle_base._present(incoming):
            lifecycle_snapshot.snapshot_program(incoming)  # every read that can refuse happens before the service is stopped
            lifecycle_program.installed_program(target)
            # Only a transition record makes a state restore possible. A bare incoming (a
            # v1.0.0 leftover) is program files only. Its state is never restored, so the live DB is gated as before.
            if doc is not None:
                # H2: a complete copy is restored with the program files, so the gate is the copy's database (its
                # schema, read from the snapshot record), not the live one. Without a copy the live database is gated.
                state_copy = lifecycle_snapshot._complete_state_copy(target, incoming)
            if state_copy is not None:
                # N2: the gate reads the copy's own controller.db, not the schema the snapshot recorded (which is
                # only what the live database said when the copy was taken). A disagreement, or a copy database that
                # cannot be read, refuses before anything is stopped.
                recorded = lifecycle_snapshot.snapshot_state(incoming)['state_db_schema']
                copy_db = state_copy / storage.DB_NAME
                actual = None  # no controller.db in the copy (a fresh install copied before any database existed)
                if copy_db.exists():
                    try:
                        actual = lifecycle_database._db_user_version(copy_db)
                    except lifecycle_base.LifecycleError as exc:
                        raise lifecycle_base.LifecycleError(f'recover refused: cannot read the state copy\'s controller.db ({exc}); '
                                             'nothing was stopped') from exc
                if actual != recorded:
                    raise lifecycle_base.LifecycleError(f'recover refused: the state copy\'s controller.db is '
                                         f'{"absent" if actual is None else f"schema {actual}"} but its snapshot records '
                                         f'{recorded}; nothing was stopped')
                if actual is not None:
                    allowed = lifecycle_database.target_schema_read_write(incoming)
                    if allowed is None or actual not in allowed:
                        raise lifecycle_base.LifecycleError(f'recover refused: the incoming release cannot read the state copy\'s '
                                             f'controller.db schema {actual}; nothing was stopped')
            else:
                ensure_database_compatible(target, incoming, 'recover')
        # Recover stops the controller, so a loaded apply or onboarding run refuses first.
        lifecycle_units.ensure_no_transient_unit('recover')
        # The units to stop are the install's own and the recorded set's: a copy may have started either. A unit the
        # copy has not yet linked reads as inactive, and stop_service tolerates that (see stop_service).
        held_units = lifecycle_units.tree_units(lifecycle_program._union_program(lifecycle_program.installed_program(target), attempted))
        was_active = lifecycle_service._stop_after_drain(target, drain_timeout, sleep, clock, units=held_units)
        # The record says whether the service ran before the transition; a crash may have stopped it since.
        active = bool(doc['service_active']) if doc else was_active
        lifecycle_legacy._drop_legacy_request_below_v2(target, from_tag)  # from_tag is the release this restores
        if state_copy is not None:
            # Before abort_swap: the copy lives in incoming, which abort_swap removes. A failure keeps incoming and the
            # record and leaves the service stopped, as for a failed update restore.
            lifecycle_snapshot.restore_state_copy(target, state_copy, 'recover could not restore the controller state from the copy; the '
                                                   'service was left stopped and the transition record kept')
        lifecycle_snapshot.abort_swap(target, attempted)
        problems = lifecycle_program.manifest_problems(target)
        if problems:
            raise lifecycle_base.LifecycleError('tree fails MANIFEST verification (service left stopped); transition record kept: '
                                 + '; '.join(problems[:3]))
        # Links the interrupted transition created (named in its record) belong to the tree being removed (item 3).
        # Only links still pointing into this install are removed. The restored tree's own units start below.
        restored_units = lifecycle_units.tree_units(lifecycle_program.installed_program(target))
        if unit_dir is not None and doc is not None and doc.get('links'):
            lifecycle_units.remove_unit_links(unit_dir, target, [n for n in doc['links'] if n not in restored_units])
            lifecycle_units._reload_quietly()
        reasons = []
        ok = lifecycle_service.verified(target, active=active, health_seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                      ready_timeout=ready_timeout, reasons=reasons, units=restored_units)
        if not ok:
            reason = '; '.join(reasons) or 'health check failed'
            lifecycle_service._stop_unhealthy(target, units=restored_units)
            raise lifecycle_base.LifecycleError('recovered files were restored (transition record kept) but the service is NOT '
                                 f'running: the tree failed its health check ({reason}); inspect before retrying')
        record_path.unlink(missing_ok=True)
        lifecycle_base._remove(aside)
        # The record names the interrupted transition (from -> to); a bare incoming has only its snapshot's version.
        append_history(target, {'action': doc['action'] if doc else 'update', 'from': from_tag,
                                'to': doc.get('to') if doc else lifecycle_program.installed_version(target), 'result': 'recovered'})
    return ('recovered the interrupted transition; service left ' + ('running' if active else 'stopped')
            + lifecycle_units._web_restart_note(target) + done_note)


def check_history(target: Path):
    """Refuse before any change when history is unreadable: a record must never be lost after a swap."""
    path = target / 'updates' / 'history.json'
    if path.exists() and not isinstance(lifecycle_base._read_json(path), list):
        raise lifecycle_base.LifecycleError('updates/history.json is unreadable; refusing to overwrite it')


def append_history(target: Path, entry: dict):
    """Append one record to updates/history.json."""
    path = target / 'updates' / 'history.json'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_history(target)
    history = lifecycle_base._read_json(path) if path.exists() else []
    history.append({**entry, 'at': int(time.time())})
    lifecycle_base._write_json(path, history)
