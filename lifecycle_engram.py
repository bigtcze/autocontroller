"""Engram diagnostics: the runtime probe, socket and failure-marker state, expectation and
doctor failure lines. Read-only probes; it starts and stops nothing."""
from __future__ import annotations

import os
import re
import socket
import time
from pathlib import Path

import lifecycle_base
import lifecycle_projects
import lifecycle_service


# ---- Engram backend diagnostics (read-only; issue #136) -----------------------------------
# One dict per install: the contract the CLI renders and the V2 management API will expose.
# Reads state/memory only (health.json, failure marker, active.json, the pinned lock, file sizes), /proc, a bounded
# socket connect and GET /health. Never starts Engram, calls probe/register/save/search, writes or unlinks a file,
# or opens controller.db. Unknown or unreadable evidence is reported as unknown, never inferred.
ENGRAM_SCHEMA = 1


ENGRAM_PROBE_PERIOD_SECONDS = 30


ENGRAM_STALE_SECONDS = 3 * ENGRAM_PROBE_PERIOD_SECONDS  # the controller runs a functional probe every 30 s


ENGRAM_IO_TIMEOUT_SECONDS = 1.0


ENGRAM_GENERATION = re.compile(r'gen-[a-f0-9]{16}')


ENGRAM_HEALTHY_STATES = ('healthy', 'starting', 'retrying')


def _process_is(identity) -> bool:
    """True only when the recorded pid still has the recorded start ticks (same pid after reuse is not the process)."""
    if not isinstance(identity, dict):
        return False
    pid, ticks = identity.get('pid'), identity.get('start_ticks')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not isinstance(ticks, int) or isinstance(ticks, bool):
        return False
    return lifecycle_service.process_start_ticks(pid) == ticks


def _engram_child_runs(identity, binary: Path) -> bool:
    """The recorded Engram child is alive and its command line names the active generation's binary. Read-only."""
    if not _process_is(identity):
        return False
    try:
        cmdline = Path(f'/proc/{identity["pid"]}/cmdline').read_bytes()
    except OSError:
        return False
    return str(binary).encode() in cmdline.replace(b'\0', b' ')


def _socket_state(sock: Path) -> str:
    """Bounded connect to the Engram socket. Connecting sends nothing and creates no file."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(ENGRAM_IO_TIMEOUT_SECONDS)
            s.connect(str(sock))
    except FileNotFoundError:
        return 'absent'
    except ConnectionRefusedError:
        return 'refused (no listener; a stale socket file or another owner)'
    except socket.timeout:
        return 'timeout'
    except OSError as exc:
        return f'unavailable ({type(exc).__name__})'
    return 'listening'


def _failure_marker(path: Path, transient_tag: str) -> str:
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return 'absent'
    except OSError:
        return 'unreadable'
    return 'transient' if text == transient_tag else 'untagged'


def _failure_view(failure, now: float) -> dict | None:
    """Bounded, ISO-timed view of a recorded Engram failure; None when absent or malformed."""
    if not isinstance(failure, dict):
        return None
    message = str(failure.get('message') or '')[:lifecycle_projects.STATUS_REASON_LIMIT]
    return {'kind': failure.get('kind'), 'message': message, **lifecycle_projects._age(failure.get('at'), now)}


ENGRAM_MAX_STAMP = 1e11  # epoch seconds; keeps time.gmtime/_iso_utc safe for any stamp that is accepted


def _stamp(value) -> float | None:
    """A recorded epoch stamp, or None when absent, non-numeric, non-finite or out of range (treated as unknown)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not (0 < value < ENGRAM_MAX_STAMP):  # also rejects NaN and infinities
        return None
    return float(value)


def _sanitized_record(record, schema: int) -> dict | None:
    """The health record with every field the reader uses validated. A corrupt field reads as unknown, never a crash."""
    if not isinstance(record, dict) or record.get('schema') != schema:
        return None
    out = dict(record)
    for key in ('controller', 'engram', 'retry', 'probe', 'last_failure'):
        if not isinstance(out.get(key), dict):
            out[key] = None
    for key in ('controller', 'engram'):
        identity = out[key]
        if identity is not None and not isinstance(identity.get('pid'), int):
            out[key] = None
    if out['probe'] is not None:
        out['probe'] = {**out['probe'], 'at': _stamp(out['probe'].get('at'))}
    if out['last_failure'] is not None:
        at = _stamp(out['last_failure'].get('at'))
        out['last_failure'] = None if at is None else {**out['last_failure'], 'at': at}
    return out


def engram_diagnostics(target: Path, *, unit: dict | None = None, now: float | None = None) -> dict:
    """Engram backend diagnostics. `unit` is lifecycle.unit_state() or None when it could not be read (unknown).

    The derived `state` is one of healthy, starting, retrying, stopped, failed, unhealthy or unknown. Evidence from an
    earlier run is labelled historical; the controller's identity is checked by pid and start ticks, never pid alone.
    """
    import memory as learning  # lazy: diagnostics must not load Engram code it never runs
    now = time.time() if now is None else now
    root = target / 'state' / 'memory'
    record = _sanitized_record(lifecycle_base._read_json(root / learning.HEALTH_FILE), learning.HEALTH_SCHEMA)
    unit_state_name = unit.get('ActiveState') if isinstance(unit, dict) else None
    active = lifecycle_base._read_json(root / 'active.json')
    active = active if isinstance(active, dict) else {}
    generation = active.get('generation')
    folder = root / generation if isinstance(generation, str) and ENGRAM_GENERATION.fullmatch(generation) else None
    try:
        db_bytes = os.stat(folder / 'data' / 'engram.db').st_size if folder else None
    except OSError:
        db_bytes = None
    try:
        pinned_tag = learning.pinned_identity()[0]
    except learning.MemoryError:
        pinned_tag = None
    marker = _failure_marker(root / 'failure', learning.TRANSIENT)
    phase = record.get('phase') if record else None
    controller = record.get('controller') if record else None
    controller_alive = _process_is(controller)
    if record is None:
        evidence = 'unknown'
    else:
        evidence = 'current' if controller_alive else 'historical'
    probe = record.get('probe') if record else None
    probe = probe if isinstance(probe, dict) else {}
    probe_age = now - probe['at'] if isinstance(probe.get('at'), (int, float)) else None
    probe_stale = controller_alive and (probe_age is None or probe_age > ENGRAM_STALE_SECONDS)
    live = record is not None and controller_alive and phase == 'running'
    engram = record.get('engram') if record else None
    child = 'not checked' if not live else ('running' if folder and _engram_child_runs(engram, folder / 'engram') else 'not running')
    socket_path = learning.socket_path()
    socket_state = _socket_state(socket_path) if live else 'not checked'
    http = 'not checked'
    if live and socket_state == 'listening':
        try:
            learning.Backend(socket_path, timeout=ENGRAM_IO_TIMEOUT_SECONDS).health()
            http = 'ok'
        except (learning.MemoryError, OSError, ValueError) as exc:
            http = f'bad ({learning.describe(exc)})'
    last = _failure_view(record.get('last_failure') if record else None, now)
    # A failure is current while its phase says so; after a new start (phase starting/running/stopped) it is historical.
    current = last if phase in ('failed', 'retrying') else None
    historical = last if current is None else None
    problems: list[str] = []
    notes: list[str] = []
    stale_stop = False  # a clean record from an earlier run while the unit is not inactive (see the stopped branch)
    if record is None:
        state = 'unknown'
        problems.append('no readable Engram health record (state/memory/health.json)')
    elif phase == 'stopped' and marker in ('absent', 'transient') and (controller_alive or unit_state_name == 'inactive'):
        # A clean stop is clean only while the controller shuts down (still alive) or its unit is cleanly inactive.
        # A transient marker left by a stop during recovery is a note, not a failure: the next start clears it.
        state = 'stopped'
        if marker == 'transient':
            notes.append('a transient failure marker was left by a stop during recovery; the next start clears it')
    elif phase == 'stopped' and marker in ('absent', 'transient'):
        # A clean record from an earlier run while the unit is not inactive (or not known): the controller may be
        # failing or starting before it records Engram. Never reported as an intentional stop.
        stale_stop = True
        if unit_state_name == 'failed':
            state = 'failed'
            problems.append('last Engram record is a clean stop from an earlier run, but the controller unit is failed')
        else:
            state = 'unknown'
            problems.append(f'last Engram record is a clean stop from an earlier run, but the controller unit is '
                            f'{unit_state_name or "unknown"}; the controller may be failing or starting before Engram startup')
    elif phase == 'starting' and controller_alive:
        state = 'starting'
    elif phase == 'retrying' and controller_alive:
        state = 'retrying'
    elif controller_alive and phase == 'failed':
        state = 'failed'
    elif controller_alive and phase == 'running':
        if child != 'running':
            problems.append(f'Engram child process is {child}')
        if socket_state != 'listening':
            problems.append(f'Engram socket: {socket_state}')
        if http not in ('ok', 'not checked'):
            problems.append(f'Engram HTTP health: {http}')
        if probe.get('result') != 'ok':
            problems.append(f'last functional probe: {probe.get("result") or "unknown"}')
        if probe_stale:
            problems.append('functional probe is stale')
        if marker != 'absent':
            problems.append(f'failure marker: {marker}')
        state = 'unhealthy' if problems else 'healthy'
    elif controller_alive:
        state = 'unknown'
        problems.append(f'unrecognized Engram phase {phase!r}')
    else:
        state = 'failed'
        if phase in ('starting', 'retrying', 'running'):
            problems.append('controller exited without a clean stop record (crash or kill)')
        elif phase != 'failed':
            problems.append(f'Engram stopped in an unexpected state: phase {phase!r}, marker {marker}')
        if marker != 'absent':
            problems.append(f'failure marker: {marker}')
    if state == 'failed' and current is not None:
        cause = f'{current.get("kind")} failure: {current.get("message")}'
    elif state == 'stopped':
        cause = 'controller stopped cleanly; Engram is controller-managed'
    elif state == 'retrying':
        cause = 'transient Engram failure; bounded recovery in progress'
    elif state == 'starting':
        cause = 'controller is starting Engram'
    elif problems:
        cause = problems[0]
    elif state == 'healthy':
        cause = 'none'
    else:
        cause = 'unknown (no current failure is recorded)'
    if state in ('healthy', 'starting'):
        next_step = 'no action'
    elif state == 'retrying':
        next_step = 'no action: recovery is bounded; if it does not clear, run autocontroller logs'
    elif state == 'stopped':
        next_step = 'no action: start the controller with autocontroller start'
    elif state == 'failed':
        next_step = 'run autocontroller logs for the cause, fix it, then autocontroller start; never delete state/memory'
    elif state == 'unhealthy':
        next_step = 'run autocontroller logs; if Engram stays unhealthy: autocontroller stop, then autocontroller start; never delete state/memory'
    elif stale_stop:
        next_step = 'run autocontroller logs to see whether the controller is failing or starting'
    else:
        next_step = 'run autocontroller doctor and autocontroller logs; the controller has not recorded Engram health yet'
    return {
        'schema': ENGRAM_SCHEMA, 'generated_at': lifecycle_projects._iso_utc(now), 'state': state, 'cause': cause,
        'problems': problems, 'notes': notes, 'next_step': next_step, 'evidence': evidence, 'phase': phase,
        'controller': {'running': controller_alive, 'pid': controller.get('pid') if isinstance(controller, dict) else None},
        'unit': {'active_state': unit.get('ActiveState') if unit else None},
        'engram': {'process': child, 'pid': engram.get('pid') if isinstance(engram, dict) else None,
                   'socket': socket_state, 'http': http,
                   'generation': generation if folder else None, 'database_bytes': db_bytes},
        'version': {'active': active.get('version'), 'pinned': pinned_tag,
                    'match': None if pinned_tag is None or not isinstance(active.get('version'), str)
                    else active.get('version') == pinned_tag},
        'probe': {'result': probe.get('result'), 'at': lifecycle_projects._iso_utc(probe['at']) if probe_age is not None else None,
                  'age_seconds': int(probe_age) if probe_age is not None else None, 'stale': probe_stale},
        'failure_marker': marker,
        'current_failure': current,
        'historical_failure': historical,
        'retry': record.get('retry') if record and phase == 'retrying' else None,
    }


def engram_expected(unit: dict | None) -> bool:
    """The controller is expected to run Engram unless its unit is cleanly inactive. Unknown unit state fails closed."""
    return unit is None or unit.get('ActiveState') != 'inactive'


def engram_doctor_failures(d: dict, *, expected: bool) -> list[str]:
    """Doctor failures for Engram. A clean controller stop is never a failure; a recorded failure is never an intentional stop."""
    if d['state'] in ENGRAM_HEALTHY_STATES:
        return []
    if expected or d['state'] == 'failed':
        return [f'Engram backend is not running healthily (state {d["state"]}): {d["cause"]}']
    return []


def _engram_failure_text(d: dict) -> str:
    current, historical = d['current_failure'], d['historical_failure']
    if current is not None:
        return f'{current["kind"]} at {current["at"]}: {current["message"]}'
    if historical is not None:
        return f'none current; historical {historical["kind"]} at {historical["at"]}: {historical["message"]}'
    return 'none recorded'


def _or_unknown(value) -> str:
    return 'unknown' if value is None else str(value)


def engram_lines(d: dict, *, detail: bool = False) -> list[str]:
    """Human-readable Engram lines rendered from engram_diagnostics; no state is inferred here.

    `detail` adds the operator evidence (process and ownership, socket, HTTP, database, versions, failure marker,
    retry) that `doctor` and `memory` need. `status` keeps the concise form. Unknown or unchecked values are explicit.
    """
    lines = [f'engram: {d["state"]} ({d["cause"]})']
    if d['evidence'] == 'historical':
        lines.append('engram evidence: historical (the controller is not running)')
    elif d['evidence'] == 'unknown':
        lines.append('engram evidence: unknown (no readable health record)')
    probe = d['probe']
    if probe['at'] is None:
        lines.append('engram last functional probe: none recorded')
    else:
        stale = ' (stale)' if probe['stale'] else ''
        lines.append(f'engram last functional probe: {probe["result"] or "unknown"} at {probe["at"]} ({probe["age_seconds"]}s ago){stale}')
    lines.append(f'engram last failure: {_engram_failure_text(d)}')
    if detail:
        eng = d['engram']
        ver = d['version']
        match = 'unknown' if ver['match'] is None else ('yes' if ver['match'] else 'no')
        pid = _or_unknown(eng['pid'])
        lines.append(f'engram process: {eng["process"]} (pid {pid}; ownership checked by pid, start ticks and generation binary)')
        lines.append(f'engram socket: {eng["socket"]}; HTTP health: {eng["http"]}')
        lines.append(f'engram database: '
                     f'{"unknown" if eng["database_bytes"] is None else str(eng["database_bytes"]) + " bytes"}'
                     f' (generation {_or_unknown(eng["generation"])})')
        lines.append(f'engram version: active {_or_unknown(ver["active"])}, pinned {_or_unknown(ver["pinned"])}, match {match}')
        lines.append(f'engram failure marker: {d["failure_marker"]}')
        if d['retry'] is not None:
            lines.append(f'engram retry: attempt {d["retry"].get("attempt")} of {d["retry"].get("attempts")}')
    lines.extend(f'engram note: {n}' for n in d['notes'])
    lines.extend(f'engram problem: {p}' for p in d['problems'])
    lines.append(f'engram next step: {d["next_step"]}')
    return lines
