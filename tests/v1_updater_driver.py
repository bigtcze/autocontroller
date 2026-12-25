"""Subprocess helper for tests/test_lifecycle_v1_updater.py (Issue #95 AC5, D6 item 12). Not a test module.

  update <json spec>             run the v1.0.0 lifecycle.update() with the fixture dir first on sys.path
  probe <release> <install> <out.json>  this release's candidate gate (transition_pending and
                                 check_storage_readiness) against an install; exit 0 passes, 2 refuses

Service control, drain and the clock are stubbed in-process. Nothing reaches systemctl, GitHub or the network.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HELPER = Path(__file__).resolve()


def installed_tag(install: Path) -> str | None:
    try:
        return json.loads((install / 'VERSION').read_text())['tag']
    except (OSError, ValueError, KeyError):
        return None


def probe_main(release: Path, install: Path, out: Path) -> int:
    """The candidate gate of THIS release (its own code from `release`), run against the install's state."""
    sys.path.insert(0, str(release))
    import storage
    spec = importlib.util.spec_from_file_location('autonomy_controller', release / 'autonomy-controller.py')
    ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ctl)
    config = json.loads((install / 'config.json').read_text())
    record = {'pending': storage.transition_pending(install),
              'db_exists': (install / 'state' / storage.DB_NAME).exists(), 'error': None}
    try:
        ctl.check_storage_readiness(install / 'state', config)
        code = 0
    except storage.StorageError as exc:
        record['error'] = str(exc)
        code = 2
    out.write_text(json.dumps(record))
    return code


def update_main(spec: dict) -> dict:
    sys.path.insert(0, spec['fixture'])
    import lifecycle as lc  # the v1.0.0 module: the fixture dir is first on sys.path
    install, dist = Path(spec['install']), Path(spec['dist'])
    state = install / 'state'
    svc = {'active': bool(spec['active']), 'pid': 1000}
    now = [0.0]

    def unit_state():
        if svc['active']:
            return {'ActiveState': 'active', 'SubState': 'running', 'MainPID': svc['pid'], 'NRestarts': 0}
        return {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}

    def start_service():
        svc['active'] = True
        svc['pid'] += 1
        state.mkdir(mode=0o700, exist_ok=True)
        marker = {'schema': 1, 'pid': svc['pid'], 'started': 100000 + svc['pid'], 'at': 1}
        (state / lc.CONTROLLER_READY).write_text(json.dumps(marker))
        return True

    def sleep(seconds):
        now[0] += seconds
        request = state / lc.DRAIN_REQUEST
        if request.exists() and not (state / lc.DRAIN_READY).exists():
            nonce = json.loads(request.read_text())['nonce']
            (state / lc.DRAIN_READY).write_text(json.dumps({'nonce': nonce, 'pid': os.getpid(), 'at': 1}))

    def check():
        if installed_tag(install) != spec['tag']:
            return True  # the restored v1.0.0 tree: its check passes
        if spec['health'] == 'fail':
            return False
        proc = subprocess.run([sys.executable, str(HELPER), 'probe', spec['release'], str(install),
                               str(Path(spec['probes']) / 'check.json')],
                              capture_output=True, text=True, timeout=300)
        return proc.returncode == 0

    class GitHub:
        def release(self, repo, tag=None):
            assets = [{'name': n, 'digest': 'sha256:' + hashlib.sha256((dist / n).read_bytes()).hexdigest()}
                      for n in (spec['archive'], 'SHA256SUMS')]
            return {'tag_name': spec['tag'], 'draft': False, 'prerelease': False,
                    'published_at': '2026-01-01T00:00:00Z', 'assets': assets}

        def download(self, repo, tag, name, dest):
            (Path(dest) / name).write_bytes((dist / name).read_bytes())

        def tag_target(self, repo, tag):
            return spec['commit']

    lc.unit_state = unit_state
    lc.stop_service = lambda: svc.update(active=False)
    lc.start_service = start_service
    lc.process_start_ticks = lambda pid: 100000 + pid
    kill = spec.get('kill')  # a hard exit (no cleanup) at one point, as a crash would leave the tree
    if kill == 'staged':
        def partial(source, target, program=None, absent=()):
            # Partly installed: the first executable is copied, then the process dies.
            lc._copy(source / program['executable'][0], target / program['executable'][0], 0o700)
            os._exit(7)
        lc.install_program_files = partial
    elif kill == 'health':
        def dies_in_window(state_dir, pid):
            os._exit(7)
        lc.controller_ready = dies_in_window
    elif kill == 'commit':
        lc.commit_swap = lambda target: os._exit(7)
    try:
        result = lc.update(install, 'example-owner/autocontroller', gh=GitHub(), environ={}, yes=True,
                           ask=lambda prompt: 'y', drain_timeout=60, health_seconds=2, check=check,
                           sleep=sleep, clock=lambda: now[0])
        out = {'ok': True, 'result': result}
    except Exception as exc:  # noqa: BLE001 - the calling test asserts the exact refusal
        out = {'ok': False, 'error': str(exc), 'type': type(exc).__name__}
    out['active'] = svc['active']
    return out


def install_main(spec: dict) -> dict:
    """Install the v1.0.0 program set the way v1.0.0 does: its release archive, extracted, then its install step."""
    sys.path.insert(0, spec['fixture'])
    import release_artifacts as ra  # the v1.0.0 modules: the fixture dir is first on sys.path
    import lifecycle as lc
    work = Path(spec['work'])
    tag = 'v1.0.0'
    ra.build(spec['repo'], tag, spec['commit'], work / 'dist')
    ra.verify(work / 'dist', tag, spec['commit'])
    seed = work / 'seed'
    ra.safe_extract(work / 'dist' / ra.ARCHIVE_NAME.format(tag=tag), seed)
    lc.install_program_files(seed, Path(spec['install']))
    return {'ok': True, 'tag': tag}


def activate_main(release: Path, install: Path) -> dict:
    """This release's in-process activation: the active path of autonomy-controller.py, run after commit."""
    sys.path.insert(0, str(release))
    import storage
    spec = importlib.util.spec_from_file_location('autonomy_controller', release / 'autonomy-controller.py')
    ctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ctl)
    ctl.INSTALL_ROOT = install
    config = json.loads((install / 'config.json').read_text())
    state = install / 'state'
    # This driver is a subprocess with no runtime to restart; it never imports OMO roles, so the restart is mocked away.
    ctl.restart_managed_runtime = lambda: None
    store = ctl.activate_in_process(state, config)
    store.close()
    conn = storage.connect(state / storage.DB_NAME, readonly=True)
    try:
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        names = [r[0] for r in conn.execute('SELECT name FROM projects ORDER BY name')]
        checkpoint = conn.execute(
            'SELECT p.name, t.kind, t.number, t.phase, t.url FROM tasks t JOIN projects p ON p.id = t.project_id '
            'WHERE t.owned = 1 ORDER BY p.name, t.number').fetchall()
    finally:
        conn.close()
    return {'user_version': version, 'projects': names, 'tasks': [list(r) for r in checkpoint]}


def recover_main(install: Path, expect_error: str | None) -> dict:
    """`update --recover --install-root <install>` through onboarding.main (the operator's route, D6 item 15).

    The service and the --check are stubbed, as in update_main. A refusal is reported as data, not raised.
    """
    from unittest import mock
    sys.path.insert(0, str(HELPER.parent.parent))  # this release's own onboarding and lifecycle
    import onboarding
    import lifecycle as lc
    import lifecycle_service
    svc = {'active': False}
    unit_state = lambda: {'ActiveState': 'active' if svc['active'] else 'inactive', 'SubState': 'running' if svc['active'] else 'dead', 'MainPID': 1001 if svc['active'] else 0, 'NRestarts': 0}
    # unit_state is read both by onboarding (through the facade) and by lifecycle_service's own functions.
    lc.unit_state = unit_state
    lifecycle_service.unit_state = unit_state
    # The rest are read by lifecycle_service (the owner) only.
    lifecycle_service.stop_service = lambda: svc.update(active=False)
    lifecycle_service.start_service = lambda: svc.update(active=True) or True
    lifecycle_service.run_check = lambda target: True
    lifecycle_service.process_start_ticks = lambda pid: 100000 + pid
    argv = ['autocontroller', 'update', '--recover', '--yes', '--install-root', str(install)]
    env = {k: os.environ[k] for k in ('PATH', 'HOME') if k in os.environ}  # keep the shims and the temporary HOME
    with mock.patch.object(sys, 'argv', argv), mock.patch.dict(onboarding.os.environ, env, clear=True):
        try:
            onboarding.main()
            return {'ok': True}
        except (lc.LifecycleError, ValueError) as exc:
            return {'ok': False, 'error': str(exc), 'expected': expect_error is not None and expect_error in str(exc)}


if __name__ == '__main__':
    if sys.argv[1] == 'recover':
        print(json.dumps(recover_main(Path(sys.argv[2]), json.loads(sys.argv[3]).get('expect_error'))))
        sys.exit(0)
    if sys.argv[1] == 'activate':
        print(json.dumps(activate_main(Path(sys.argv[2]), Path(sys.argv[3]))))
        sys.exit(0)
    if sys.argv[1] == 'update':
        print(json.dumps(update_main(json.loads(sys.argv[2]))))
        sys.exit(0)
    if sys.argv[1] == 'install':
        print(json.dumps(install_main(json.loads(sys.argv[2]))))
        sys.exit(0)
    if sys.argv[1] == 'probe':
        sys.exit(probe_main(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])))
    sys.exit(f'unknown mode {sys.argv[1]!r}')
