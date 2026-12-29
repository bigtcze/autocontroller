"""The services of an install: the drain handshake (state/drain.request and drain.ready), systemd
unit state, stop and start of the controller and runtime units, controller readiness and health. Does not decide when to
stop: update, rollback, recover, uninstall, remove and the onboarding apply call it under `operation`."""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import lifecycle_base
import lifecycle_program


# ---- graceful drain and service control ---------------------------------------
# Same file names as controller_activation.py (DRAIN_REQUEST/DRAIN_READY/CONTROLLER_READY); tests pin them.
DRAIN_REQUEST = 'drain.request'


DRAIN_READY = 'drain.ready'


CONTROLLER_READY = 'ready.json'


# The controller holds LOCK_EX on this file for its whole process life, from start to the end of shutdown.
CONTROLLER_LOCK = 'controller.lock'


DRAIN_POLL_SECONDS = 1.0


DEFAULT_DRAIN_TIMEOUT = 3600


DEFAULT_READY_TIMEOUT = 180


UNIT = 'autocontroller.service'


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but owned by someone else: still alive
    return True


def drain_ready(state_dir: Path, nonce: str, *, alive=pid_alive) -> bool:
    """True only when drain.ready echoes OUR nonce and names a live positive integer pid.

    A ready file from an earlier drain carries another nonce; a dead pid is a leftover
    from a crashed controller. Neither proves the current controller has parked.
    """
    doc = lifecycle_base._read_json(state_dir / DRAIN_READY)
    if not isinstance(doc, dict) or doc.get('nonce') != nonce:
        return False
    pid = doc.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return alive(pid)


def process_start_ticks(pid: int) -> int | None:
    """Field 22 (starttime, clock ticks since boot) of /proc/<pid>/stat. None when unreadable.

    comm (field 2) is wrapped in parentheses and may contain spaces or parentheses, so fields are
    counted from after the LAST ')'.
    """
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
        fields = stat[stat.rindex(')') + 2:].split()
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def controller_ready(state_dir: Path, pid: int) -> bool:
    """True only when ready.json names THIS pid and the start ticks of its current process.

    A marker from an earlier process (other pid, or same pid reused after a restart, which changes
    starttime) is stale. Missing, unreadable or unknown-schema markers are not ready. Fail closed: any
    exception while reading the marker (for example RecursionError on a deeply nested document) is not ready.
    """
    try:
        return _marker_matches(state_dir, pid)
    except Exception:
        return False


def _marker_matches(state_dir: Path, pid: int) -> bool:
    doc = lifecycle_base._read_json(state_dir / CONTROLLER_READY)
    if not isinstance(doc, dict) or doc.get('schema') != 1:
        return False
    marker_pid = doc.get('pid')
    started = doc.get('started')
    if not isinstance(marker_pid, int) or isinstance(marker_pid, bool) or marker_pid <= 0 or marker_pid != pid:
        return False
    if not isinstance(started, int) or isinstance(started, bool):
        return False
    current = process_start_ticks(pid)
    return current is not None and started == current


def wait_drained(state_dir: Path, nonce: str, *, timeout: float, alive=pid_alive,
                 sleep=time.sleep, clock=time.monotonic, poll: float = DRAIN_POLL_SECONDS):
    deadline = clock() + timeout
    while not drain_ready(state_dir, nonce, alive=alive):
        if clock() >= deadline:
            raise lifecycle_base.LifecycleError(f'controller did not drain within {timeout:g}s; service left running, nothing replaced')
        sleep(poll)


@contextmanager
def drain(state_dir: Path, *, timeout: float = DEFAULT_DRAIN_TIMEOUT, **kwargs):
    """Request a graceful drain and yield once every worker has parked.

    The request is withdrawn on every exit path (success, timeout, error in the body),
    so a failed update can never leave workers parked by a stale request.
    """
    nonce = secrets.token_hex(16)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    request = state_dir / DRAIN_REQUEST
    try:
        lifecycle_base._write_json(request, {'nonce': nonce, 'requested_at': time.time()})
        wait_drained(state_dir, nonce, timeout=timeout, **kwargs)
        yield nonce
    finally:
        request.unlink(missing_ok=True)
        (state_dir / DRAIN_READY).unlink(missing_ok=True)


def systemctl(*verb: str, timeout: int = 120, unit: str = UNIT) -> int:
    """Run `systemctl --user <verb> <unit>` (the controller unit by default); returns the exit code."""
    try:
        return subprocess.run(['systemctl', '--user', *verb, unit], capture_output=True,
                              timeout=timeout, check=False).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'systemctl {" ".join(verb)} failed: {exc}',
                                            public=f'systemctl {" ".join(verb)} failed; see the service log') from exc


# N1: the unit is read with `show`, not `is-active`. `activating` is also systemd's auto-restart wait
# after a crash (Restart=on-failure), so a state word alone cannot say the controller is up. Each
# decision uses the full property set, parsed once per call. Unreadable output raises; it never
# reads as healthy or as stopped.
SHOW_PROPERTIES = ('ActiveState', 'SubState', 'MainPID', 'NRestarts')


UNIT_ACTIVE_STATES = frozenset({'active', 'activating', 'reloading', 'deactivating', 'inactive', 'failed',
                                'maintenance', 'refreshing'})


def activation_time(unit: str, timeout: float = 10) -> float | None:
    """Epoch seconds when the unit's current activation began, or None when unknown.

    Locale-independent: systemd's monotonic activation stamp is compared with CLOCK_MONOTONIC and the wall clock now.
    A unit that is not active has no activation time (None). Raises LifecycleError when systemctl cannot be read.
    """
    argv = ['systemctl', '--user', 'show', unit, '-pActiveState', '-pActiveEnterTimestampMonotonic']
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'systemctl show failed: {exc}',
                                            public='systemctl show failed; see the service log') from exc
    if proc.returncode != 0:
        raise lifecycle_base.LifecycleError(f'systemctl show exited {proc.returncode}')
    values = dict(line.partition('=')[::2] for line in proc.stdout.splitlines() if '=' in line)
    if values.get('ActiveState') != 'active':
        return None
    try:
        entered_us = int(values['ActiveEnterTimestampMonotonic'])
    except (KeyError, ValueError):
        return None
    if entered_us <= 0:
        return None
    monotonic_now = time.clock_gettime(time.CLOCK_MONOTONIC)
    return time.time() - (monotonic_now - entered_us / 1_000_000)


def unit_state(unit: str = UNIT, timeout: float = 120) -> dict:
    """Parse `systemctl --user show` for the unit (the controller by default). Raises LifecycleError on any unreadable
    or unknown value, or when systemctl does not answer within `timeout` seconds."""
    argv = ['systemctl', '--user', 'show', unit, *(f'-p{p}' for p in SHOW_PROPERTIES)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise lifecycle_base.LifecycleError(f'systemctl show failed: {exc}',
                                            public='systemctl show failed; see the service log') from exc
    if proc.returncode != 0:
        raise lifecycle_base.LifecycleError(f'systemctl show exited {proc.returncode}; the unit state is unknown')
    values: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition('=')
        if not sep or key not in SHOW_PROPERTIES or key in values:
            raise lifecycle_base.LifecycleError('systemctl show returned an unexpected line; the unit state is unknown')
        values[key] = value
    if set(values) != set(SHOW_PROPERTIES):
        raise lifecycle_base.LifecycleError('systemctl show did not return every expected property; the unit state is unknown')
    if values['ActiveState'] not in UNIT_ACTIVE_STATES or not values['SubState']:
        raise lifecycle_base.LifecycleError(f'unknown unit ActiveState {values["ActiveState"]!r}; the unit state is unknown')
    try:
        pid, restarts = int(values['MainPID']), int(values['NRestarts'])
    except ValueError as exc:
        raise lifecycle_base.LifecycleError('systemctl show returned a non-numeric MainPID or NRestarts') from exc
    if pid < 0 or restarts < 0:
        raise lifecycle_base.LifecycleError('systemctl show returned a negative MainPID or NRestarts')
    return {'ActiveState': values['ActiveState'], 'SubState': values['SubState'], 'MainPID': pid,
            'NRestarts': restarts}


def needs_stop(state: dict) -> bool:
    """Anything but a clean inactive/failed unit must be stopped, including activating (auto-restart wait)."""
    return state['ActiveState'] not in ('inactive', 'failed')


def can_drain(state: dict) -> bool:
    """Drain only a unit that is really running a controller process. Otherwise stop it without waiting."""
    return state['ActiveState'] == 'active' and state['SubState'] == 'running' and state['MainPID'] > 0


def service_active() -> bool:
    """Whether the unit must be stopped. Unreadable state raises, so callers never guess."""
    return needs_stop(unit_state())


def stop_service(units=None, before_runtime_stop=None):
    """Stop the controller, then the managed runtime (issue #118). Both are stopped on every transition.

    The controller stop is strict: any failure raises. The runtime stop is always issued too, but a failure there is
    tolerated when the runtime unit reads as inactive, because `systemctl stop` on a unit that does not exist (an
    interrupted copy stopped before its link was created) fails with nothing running. A runtime unit that is still
    active or activating, or whose state cannot be read, raises. `units` (see tree_units) limits the runtime stop to
    a tree that declares that unit; None keeps the V2 default.

    `before_runtime_stop` (#328) runs after the controller is stopped and before the runtime is stopped: the managed
    runtime still serves the owned sessions and no controller can start a turn. Its exception stops the sequence.
    """
    if systemctl('stop') != 0:
        raise lifecycle_base.LifecycleError('systemctl stop failed; the service state is unknown, nothing replaced')
    if before_runtime_stop is not None:
        before_runtime_stop()
    if units is not None and RUNTIME_UNIT not in units:
        return  # a v1.1.x tree has no runtime unit, so there is no runtime service to stop
    if systemctl('stop', unit=RUNTIME_UNIT) == 0:
        return
    try:
        still_running = needs_stop(unit_state(RUNTIME_UNIT))
    except lifecycle_base.LifecycleError as exc:
        raise lifecycle_base.LifecycleError('systemctl stop of the runtime service failed and its state is unreadable '
                             f'({exc}); the service state is unknown, nothing replaced') from exc
    if still_running:
        raise lifecycle_base.LifecycleError('systemctl stop of the runtime service failed; the service state is unknown, nothing replaced')


def start_service(units=None) -> bool:
    """Start the managed runtime first, then the controller. False when either start fails.

    #127 V2 (2b): `units` is the unit set of the tree being started (see tree_units). None keeps the V2 default
    (runtime, then controller) for callers that have no tree, such as the controller's own remove/start paths.
    A systemctl that cannot run or times out is a failed start too, never an exception: a caller that is undoing a
    transition must still finish its cleanup.
    """
    try:
        if units is not None and RUNTIME_UNIT not in units:
            return systemctl('start') == 0  # a tree without the runtime unit (v1.1.x) starts only the controller
        return systemctl('start', unit=RUNTIME_UNIT) == 0 and systemctl('start') == 0
    except lifecycle_base.LifecycleError:
        return False


RUNTIME_UNIT = 'autocontroller-runtime.service'


WEB_UNIT = 'autocontroller-web.service'


def healthy(*, check, seconds: int, sleep=time.sleep, clock=time.monotonic, ready=None,
            ready_timeout: float = DEFAULT_READY_TIMEOUT, reasons: list | None = None) -> bool:
    """Run `--check`, then require the SAME controller process to stay up for `seconds`.

    N1: every poll must read active/running with the same nonzero MainPID and the same NRestarts as
    the first poll after start. An auto-restart (a new PID, a higher counter, or a state flip to
    activating) fails the window. Polling is 1s so a crash is seen quickly.
    R1: any unreadable state, including the first read, is a failed check, not an exception. The caller
    then stops the new code and restores the previous release; a raise would skip abort_swap.
    Readiness: the controller process must also publish state/ready.json for its own pid and start
    ticks (see controller_ready). That is startup readiness only, not proof of continuous task progress.
    It passes once readiness was observed AND `seconds` elapsed; it fails when readiness is not observed
    within max(seconds, ready_timeout). Readiness must persist: once observed, every later poll (including
    the final one before returning True) must still see it, so a marker withdrawn during the window fails
    it. A probe that raises counts as not ready. The reason for a failure is appended to `reasons`.
    """
    def fail(reason: str) -> bool:
        if reasons is not None:
            reasons.append(reason)
        return False

    if not check():
        return fail('--check failed')
    ready = ready or (lambda pid: False)
    try:
        first = unit_state()
        if not can_drain(first):
            return fail('service not running after start')
        pid = first['MainPID']

        def ready_now() -> bool:
            try:
                return bool(ready(pid))
            except Exception:
                return False
        start = clock()
        window_end = start + seconds
        bound = start + max(seconds, ready_timeout)
        is_ready = False
        while True:
            now_t = clock()
            if is_ready:
                if not ready_now():
                    return fail(f'controller pid {pid} withdrew startup readiness during the health window')
            elif ready_now():
                is_ready = True
            if is_ready and now_t >= window_end:
                return True
            if not is_ready and now_t >= bound:
                return fail(f'controller pid {pid} did not publish startup readiness (state/ready.json) '
                            f'within {max(seconds, ready_timeout):g}s')
            sleep(1.0)
            now = unit_state()
            if not can_drain(now) or now['MainPID'] != first['MainPID'] or now['NRestarts'] != first['NRestarts']:
                return fail('controller process changed during the health window (MainPID/NRestarts)')
    except lifecycle_base.LifecycleError:
        return fail('systemctl state unreadable')


def enabled_project_count(target: Path) -> int | None:
    """Projects the controller would run (enabled defaults to true, as in the controller). None: unreadable."""
    doc = lifecycle_base._read_json(target / 'config.json')
    if not isinstance(doc, dict) or not isinstance(doc.get('projects'), list):
        return None
    return sum(1 for p in doc['projects'] if isinstance(p, dict) and p.get('enabled', True))


def _py_compile_installed(target: Path) -> bool:
    """Compile every installed executable .py file (the installed set). Any failure, or an unreadable set, is False."""
    try:
        program = lifecycle_program.installed_program(target)
    except lifecycle_base.LifecycleError:
        return False
    for name in program['executable']:
        if not name.endswith('.py'):
            continue
        path = target / name
        if path.is_symlink() or not path.is_file():
            return False
        try:
            proc = subprocess.run([sys.executable, '-m', 'py_compile', str(path)],
                                  capture_output=True, timeout=120, check=False, cwd=str(target))
        except (OSError, subprocess.TimeoutExpired):
            return False
        if proc.returncode != 0:
            return False
    return True


def run_check(target: Path) -> bool:
    """`autonomy-controller.py --check` of the installed copy, against that install's own config.

    S7: with zero enabled projects the controller's --check refuses by design (there is nothing to
    check). The minimal check then is `py_compile` of each installed executable .py file, run with
    the installed set. An unreadable config still runs the full check, which fails closed.
    """
    if enabled_project_count(target) == 0:
        return _py_compile_installed(target)
    try:
        proc = subprocess.run([sys.executable, str(target / 'autonomy-controller.py'), '--check',
                               '--config', str(target / 'config.json')],
                              capture_output=True, timeout=300, check=False, cwd=str(target))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def start_and_verify(target: Path, *, seconds: int, check=None, sleep=time.sleep, clock=time.monotonic,
                     ready_timeout: float = DEFAULT_READY_TIMEOUT, reasons: list | None = None,
                     units=None) -> bool:
    if not start_service(units):
        if reasons is not None:
            reasons.append('service did not start')
        return False
    return healthy(check=check or (lambda: run_check(target)), seconds=seconds, sleep=sleep, clock=clock,
                   ready=lambda pid: controller_ready(target / 'state', pid), ready_timeout=ready_timeout,
                   reasons=reasons)


def verified(target: Path, *, active: bool, health_seconds: int, check=None, sleep=time.sleep,
             clock=time.monotonic, ready_timeout: float = DEFAULT_READY_TIMEOUT,
             reasons: list | None = None, units=None) -> bool:
    """Active services must start and stay up; inactive ones are only checked, never started.

    `units` is the unit set of the tree being verified (see tree_units): the start follows that set."""
    if active:
        return start_and_verify(target, seconds=health_seconds, check=check, sleep=sleep, clock=clock,
                                ready_timeout=ready_timeout, reasons=reasons, units=units)
    ok = (check or (lambda: run_check(target)))()
    if not ok and reasons is not None:
        reasons.append('--check failed')
    return ok


class StopRefused(lifecycle_base.LifecycleError):
    """A `before_runtime_stop` hook refused the stop after the controller was already stopped (#328)."""


# Drain covers only the stop: the request is withdrawn before the new service starts,
# otherwise the new workers would see the request and park at boot.
def _stop_after_drain(target: Path, timeout: float | None, sleep=time.sleep, clock=time.monotonic, units=None,
                      before_runtime_stop=None):
    """Drain running workers, then stop the unit. Returns whether it was running (so it is restarted).

    `timeout` None means no drain: the unit is stopped at once, with running sessions interrupted, and no drain request
    is written. Plain update and apply use this (#338). rollback, recover, remove and uninstall pass a timeout.

    S4: `stop` is always issued, even when the unit reads as inactive. A unit that is starting or
    reloading can read as not running yet still hold files open, so the stop is never skipped.
    `units` is the unit set of the tree that is running now (see tree_units); None keeps the V2 default.
    `before_runtime_stop` (#328) runs between the controller stop and the runtime stop. Only its refusal (StopRefused)
    restarts an active unit, because the controller is already stopped then; any other failure, such as a drain timeout,
    leaves the service and its readiness marker as they were.
    """
    state = unit_state()
    active = needs_stop(state)
    kwargs = {} if before_runtime_stop is None else {'before_runtime_stop': _refusing(before_runtime_stop)}
    try:
        if timeout is not None and can_drain(state):
            # N1: only a really running controller is drained. activating (auto-restart wait) or a unit
            # with no MainPID has no workers to park, so waiting for them would only stall for the timeout.
            with drain(target / 'state', timeout=timeout, sleep=sleep, clock=clock):
                stop_service(units, **kwargs)
        else:
            stop_service(units, **kwargs)
    except StopRefused as exc:
        # The drain request is withdrawn (the with block exited) and the controller is stopped: readiness is stale and a
        # unit that was active is started again, or the caller is told to start it.
        _forget_readiness(target)
        if active and not start_service(units):
            raise lifecycle_base.LifecycleError(f'{exc}; the service did not restart, run autocontroller start') from exc
        raise
    _forget_readiness(target)
    return active


def _refusing(hook):
    """Wrap a before_runtime_stop hook so that its failure is a StopRefused (the controller has already stopped)."""
    def run():
        try:
            hook()
        except Exception as exc:
            raise StopRefused(str(exc) or type(exc).__name__) from exc
    return run


def _stop_unhealthy(target: Path, units=None):
    """A failed start may leave the NEW code running. Stop it before old files are restored.

    N1: stop is always issued (idempotent), never gated on a state read, so an auto-restarting or
    activating unit is stopped too. No drain: an unhealthy tree has already failed its checks.
    `units` is the unit set of the tree that was started (see tree_units).
    """
    stop_service(units)
    _forget_readiness(target)


def _forget_readiness(target: Path):
    """Stale invalidation: a stopped controller can never be ready. Harmless if the marker is absent."""
    (target / 'state' / CONTROLLER_READY).unlink(missing_ok=True)


def controller_lock_held(target: Path) -> bool:
    """True while a controller process holds state/controller.lock, or when that cannot be decided.

    The lock covers the whole process life, including startup before ready.json exists and shutdown after it is
    removed, so it answers where the ready marker cannot. A missing file means no controller has run in this state
    dir. Any other probe failure is treated as held (fail closed).
    """
    lock = target / 'state' / CONTROLLER_LOCK
    try:
        if not os.path.lexists(lock):
            return False
        if lock.is_symlink() or not lock.is_file() or not os.access(lock, os.R_OK):
            return True
        return lifecycle_base._lifecycle_lock_held(lock)
    except Exception:
        return True


def controller_running(target: Path) -> bool:
    """True only when ready.json names a live controller process (the existing pid + start-ticks rule). Never raises."""
    doc = lifecycle_base._read_json(target / 'state' / CONTROLLER_READY)
    if not isinstance(doc, dict):
        return False
    pid = doc.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return controller_ready(target / 'state', pid)
