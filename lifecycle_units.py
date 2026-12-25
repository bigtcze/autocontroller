"""Unit names and sets, the systemd unit links of an install (plan, create, remove, enable and
retire), the web unit and daemon reload. Does not take a lock: update, rollback, recover and remove change links under
`operation`."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import lifecycle_base
import lifecycle_program
import lifecycle_service


MANAGED_UNITS = (lifecycle_service.UNIT, lifecycle_service.RUNTIME_UNIT, lifecycle_service.WEB_UNIT)  # the units a V2 release may declare; UNIT is always declared


# Transient user units the web service launches (management.py). A loaded one is a running apply or onboarding, which
# writes state under the install root, so a transition must refuse before it stops anything.
APPLY_UNIT = 'autocontroller-apply'


ONBOARDING_UNIT = 'autocontroller-onboarding'


# #127 slice 3: the web-started update or rollback (`onboarding.py update|rollback --yes`). It is deliberately NOT in
# TRANSIENT_UNITS: the transition's own gate (ensure_no_transient_unit) runs inside this unit and must not refuse itself.
# Launches of apply and onboarding refuse while it is loaded (management._transient_launch).
UPDATE_UNIT = 'autocontroller-update'


TRANSIENT_UNITS = (APPLY_UNIT, ONBOARDING_UNIT)


LOADED_UNIT_STATES = ('activating', 'active', 'deactivating', 'reloading')


def tree_units(program: dict) -> tuple[str, ...]:
    """The unit files a program set declares, in start order. A v1.1.x program set declares only the controller unit.

    The controller unit is always part of a program set. The runtime and web units are optional: they belong to the
    set only when it lists them (V2 releases) and are never assumed for an older tree.
    """
    declared = set(lifecycle_program.program_names(program))
    return tuple(unit for unit in MANAGED_UNITS if unit in declared)


class UnitLinkConflict(lifecycle_base.LifecycleError):
    """A unit path in the user unit dir is held by a file or link this install does not own (item 3, never replaced)."""


def plan_unit_links(unit_dir: Path, target: Path, units) -> list[str]:
    """Read-only pre-stop check: for each unit the new tree declares, the link path must be free or already ours.

    A foreign file or link at a declared unit's path refuses here, before anything is stopped (item 3). Returns the
    unit names that still need a link. Never creates or changes anything.
    """
    missing = []
    for unit in units:
        link = unit_dir / unit
        if link.is_symlink() or link.exists():
            if not _owned_link(link, target):
                raise UnitLinkConflict(f'{link} exists and is not this install; refusing to replace it '
                                       '(move it aside, then update again)')
        else:
            missing.append(unit)
    return missing


def refuse_foreign_controller_unit(unit_dir: Path | None, target: Path):
    """#127 R8: `update --install-root DIR` (and rollback and recover) read the user unit dir of the running install. The
    controller unit (autocontroller.service) at unit_dir must be absent or a link into `target`. A file or a link owned
    by another install refuses before anything is stopped. Reads only; an absent link is allowed."""
    if unit_dir is None:
        return
    link = unit_dir / lifecycle_service.UNIT
    if link.is_symlink() or link.exists():
        if not _owned_link(link, target):
            raise UnitLinkConflict(f'{link} exists and is not this install ({target}); refusing before any stop; move it '
                                   'aside or run the update from the install that owns it')


def create_unit_links(unit_dir: Path, target: Path, units) -> list[str]:
    """Create the missing user unit links for `units` (plan_unit_links first). Returns the links this call created.

    Only links that did not exist are created; an existing owned link is left as it is. A failure part way removes
    what this call created and raises, so the caller never has to undo a half-built set.
    """
    created: list[str] = []
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        for unit in plan_unit_links(unit_dir, target, units):
            os.symlink(target / unit, unit_dir / unit)
            created.append(unit)
    except OSError as exc:
        remove_unit_links(unit_dir, target, created)
        raise lifecycle_base.LifecycleError(f'could not create the unit link under {unit_dir}: {exc}') from exc
    return created


def remove_unit_links(unit_dir: Path, target: Path, names) -> None:
    """Remove the named links, but only where they are still a link into this install (never a foreign entry)."""
    for unit in names:
        link = unit_dir / unit
        if _owned_link(link, target):
            link.unlink()


WANTS_DIR = 'default.target.wants'  # where `systemctl --user enable` links a unit for the user's default target


def _owned_wants_link(wants: Path, unit_dir: Path, unit: str, target: Path) -> bool:
    """An enablement link is ours when it resolves into this install. Once its unit link is gone it dangles, and it is
    still ours when it names this install's own unit path (the path `enable` was given), exactly."""
    if _owned_link(wants, target):
        return True
    if os.path.lexists(unit_dir / unit) or not wants.is_symlink():
        return False  # a unit link that is present decides for the enablement link through it, never this fallback
    return os.readlink(wants) in (str(unit_dir / unit), str(target / unit))


def _retire_undeclared_units(unit_dir: Path, target: Path) -> list[str]:
    """#127: after a committed transition, retire the runtime and web units the INSTALLED tree does not declare.

    A rollback to a v1.1.x tree leaves no program file for those units, so their links would dangle and their
    processes would run deleted code. For each such unit with a link of ours (its unit link, or its enablement link in
    default.target.wants): stop it, remove the enablement link, then the unit link. The enablement link goes first
    because it may resolve through the unit link. One daemon-reload runs after any removal. Foreign files and links are
    never touched. Failures are warnings that name the command to run by hand; they never fail the committed transition.
    A rerun finishes a half-done retirement, since a unit whose unit link is gone but whose enablement link is ours is
    still handled.
    """
    try:
        declared = tree_units(lifecycle_program.installed_program(target))
    except lifecycle_base.LifecycleError as exc:
        return [f'the runtime and web unit links were not checked ({exc}); check them by hand: '
                f'ls -l {unit_dir} {unit_dir / WANTS_DIR}']
    warnings: list[str] = []
    removed = False
    for unit in (lifecycle_service.RUNTIME_UNIT, lifecycle_service.WEB_UNIT):
        if unit in declared:
            continue
        link = unit_dir / unit
        wants = unit_dir / WANTS_DIR / unit
        unit_ours = _owned_link(link, target)
        wants_ours = _owned_wants_link(wants, unit_dir, unit, target)
        if not unit_ours and not wants_ours:
            continue
        try:
            # The transition already stopped the runtime, and a stopped unit whose file is gone is no longer loaded, so
            # `stop` fails with nothing running. As in stop_service, only a unit that may still run is reported.
            stopped = lifecycle_service.systemctl('stop', unit=unit) == 0 or not lifecycle_service.needs_stop(lifecycle_service.unit_state(unit))
        except lifecycle_base.LifecycleError:
            stopped = False
        if not stopped:
            warnings.append(f'systemctl --user stop {unit} failed; the unit may still be running the old code; '
                            f'run it by hand: systemctl --user stop {unit}')
        for path, ours in ((wants, wants_ours), (link, unit_ours)):
            if not ours:
                continue
            try:
                path.unlink()
                removed = True
            except OSError as exc:
                warnings.append(f'could not remove {path} ({exc}); remove it by hand: rm {path}')
    if removed:
        try:
            _daemon_reload()
        except lifecycle_base.LifecycleError:
            warnings.append('systemctl --user daemon-reload failed; run it by hand: systemctl --user daemon-reload')
    return warnings


def ensure_web_unit_link(unit_dir: Path, target: Path) -> tuple[str | None, bool]:
    """Link the web unit into the user unit directory when the install lacks it (install.sh's link). Never replaces
    a file or link that is not ours. Returns (warning, created): a warning for the caller or None, and whether this
    call created the link (so the caller can load and enable a unit that was not installed before)."""
    link = unit_dir / lifecycle_service.WEB_UNIT
    if link.is_symlink() or link.exists():
        if _owned_link(link, target):
            return None, False
        return f'{link} exists and is not this install; left unchanged', False
    if not lifecycle_base._present(target / lifecycle_service.WEB_UNIT):
        return None, False
    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(target / lifecycle_service.WEB_UNIT, link)
    except OSError as exc:
        return f'web unit link could not be created: {exc}', False
    return None, True


def _enable_new_web_unit() -> list[str]:
    """After a new web unit link: daemon-reload, then enable --now. Each failure is a warning, never an error (item 3).

    Without this a release that adds the web service to an existing install leaves the unit linked but not loaded,
    so it would not start until the operator runs the commands by hand."""
    warnings = []
    for argv in (['systemctl', '--user', 'daemon-reload'],
                 ['systemctl', '--user', 'enable', '--now', lifecycle_service.WEB_UNIT]):
        try:
            code = subprocess.run(argv, capture_output=True, timeout=120, check=False).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f'{" ".join(argv)} failed: {exc}; run: systemctl --user enable --now {lifecycle_service.WEB_UNIT}')
            break
        if code != 0:
            warnings.append(f'{" ".join(argv)} failed (exit {code}); run: systemctl --user enable --now {lifecycle_service.WEB_UNIT}')
            break
    return warnings


def _web_restart_note(target: Path) -> str:
    """After a committed transition, restart the web unit when this install has one. Returns the warning lines
    (each prefixed by a newline) for the caller's result, or '' when there is nothing to say. Never raises."""
    if not lifecycle_base._present(target / lifecycle_service.WEB_UNIT):  # an install without the web unit has nothing to restart
        return ''
    warning = _try_restart_web()
    return f'\nwarning: {warning}' if warning else ''


def _try_restart_web():
    """systemctl --user try-restart of the web unit: a warning when it fails, never an error (NB2)."""
    try:
        code = subprocess.run(['systemctl', '--user', 'try-restart', lifecycle_service.WEB_UNIT], capture_output=True,
                              timeout=120, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f'web service restart failed: {exc}; run systemctl --user restart {lifecycle_service.WEB_UNIT}'
    if code != 0:
        return f'web service restart failed (exit {code}); run systemctl --user restart {lifecycle_service.WEB_UNIT}'
    return None


def ensure_no_transient_unit(verb: str):
    """Refuse before any stop while an apply or onboarding run is loaded.

    Both write under the install root, so stopping the controller under them would leave a half-written state and a
    copy taken mid-write. An unreadable unit state refuses too (fail closed): it cannot be shown idle.
    """
    for unit in TRANSIENT_UNITS:
        state = lifecycle_service.unit_state(f'{unit}.service')
        if state['ActiveState'] in LOADED_UNIT_STATES:
            raise lifecycle_base.LifecycleError(f'{verb} refused: {unit}.service is {state["ActiveState"]} (a web-started apply or '
                                 'onboarding is writing state); wait for it to finish, then retry; nothing was stopped')


def _owned_link(link: Path, target: Path) -> bool:
    """True only for a symlink whose destination lies inside the install root."""
    if not link.is_symlink():
        return False
    try:
        dest = Path(os.readlink(link))
    except OSError:
        return False
    if not dest.is_absolute():
        dest = link.parent / dest
    return dest.resolve().is_relative_to(target.resolve())


def _daemon_reload():
    try:
        code = subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True,
                              timeout=120, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'systemctl daemon-reload failed: {exc}') from exc
    if code != 0:
        raise lifecycle_base.LifecycleError('systemctl daemon-reload failed; run it manually')


def _reload_quietly():
    """daemon-reload on the restore path: a failure is reported but never hides the error that caused the restore.

    The unit files were restored with the program files, so a reload that fails here leaves systemd with stale
    unit definitions; the caller's error names the cause and the operator runs `systemctl --user daemon-reload`."""
    try:
        _daemon_reload()
    except lifecycle_base.LifecycleError:
        pass


def _enable_new_units(names, *, service_active: bool = True) -> list[str]:
    """After a committed transition: enable each unit this transition linked, so it persists across reboot (item 3).

    #127 R7: `--now` starts the unit, so it is used only when the service was active before the transition. A service
    the record says was not active is enabled without `--now` (it stays stopped). The warning names the command used.
    Each failure is a warning naming the manual command, never an error: the controller update is complete. The web
    unit keeps its own enable step (_enable_new_web_unit, always `enable --now`) and is not enabled twice."""
    warnings: list[str] = []
    verb = ['enable', '--now'] if service_active else ['enable']
    for unit in names:
        if unit == lifecycle_service.WEB_UNIT:
            warnings.extend(_enable_new_web_unit())
            continue
        command = ' '.join(['systemctl', '--user', *verb, unit])
        try:
            code = subprocess.run(['systemctl', '--user', *verb, unit], capture_output=True,
                                  timeout=120, check=False).returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f'{command} failed: {exc}; run it by hand')
            continue
        if code != 0:
            warnings.append(f'{command} failed (exit {code}); run it by hand')
    return warnings
