"""Scenario steps d–f: stand-in project, first-Engram-install failure, logout and
reboot persistence, with the managed runtime unit and a no-model-session check.
Companion of vmtest/scenario.py (a–c).
"""
from __future__ import annotations

import json
import time

from . import vm
from .scenario import (BOOT_ID_CMD, GUEST_HOME, INSTALL, PROJECT_DIR, REPO_SRC, RUNTIME_SERVICE, SERVICE,
                       require, root_run, save, ssh_out, sudo_out)

STATE = f'{INSTALL}/state'
MEMORY = f'{STATE}/memory'
GH_LOG = f'{GUEST_HOME}/.local/state/vmtest/gh-calls.log'


def _read_boot_id(ctx) -> str:
    return ssh_out(ctx, 'vmadmin', BOOT_ID_CMD, timeout=30).strip()


def _service_show(ctx, prop: str) -> str:
    out = ctx.ssh.run('tester', ['systemctl', '--user', 'show', SERVICE, '-p', prop, '--value'],
                      timeout=60, check=False).stdout.decode().strip()
    return out


def tester_login_sessions(ctx) -> list[str]:
    """logind *login* sessions of tester (Class=user), read as root, no tester SSH needed.

    Lingering creates a Class=manager session for user@UID; that is not a login and is
    excluded explicitly. Any session whose class cannot be read is counted as a login
    (fail closed)."""
    out = sudo_out(ctx, ['loginctl', 'list-sessions', '--no-legend', '--no-pager'])
    logins = []
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[2] != 'tester':
            continue
        cls = sudo_out(ctx, ['loginctl', 'show-session', fields[0], '-p', 'Class', '--value']).strip()
        if cls != 'manager':
            logins.append(f'{fields[0]} class={cls or "unknown"}')
    return logins


def _marker_exists(ctx) -> bool:
    """memory.py Runtime.failed: state/memory/failure, touched by main() on a startup failure."""
    rc = sudo_out(ctx, ['sh', '-c', f'test -e {MEMORY}/failure && echo yes || echo no'], timeout=30).strip()
    return rc == 'yes'


def _gh_svc_count(ctx) -> int:
    """Number of controller-originated (svc) gh calls, from the stand-in log.

    Log lines are `<seq> <time> <origin> <args>`. Installer probes are origin `cli`
    and do not count. Reads use sudo -n so a mode-700 tester home is readable."""
    out = sudo_out(ctx, ['sh', '-c', f'awk \'$3 == "svc"\' {GH_LOG} 2>/dev/null | wc -l'], timeout=30)
    return int(out.strip() or 0)


def step_stand_in_project(ctx) -> str:
    """Local bare origin + checkout under ~/repositories, a config entry like onboarding writes,
    and the fake gh installed only now (after the real gh package exists)."""
    script = ' && '.join([
        f'mkdir -p {GUEST_HOME}/.local/bin {GUEST_HOME}/repositories {GUEST_HOME}/vmtest-origin',
        f'rm -rf {GUEST_HOME}/vmtest-origin/example-repo.git {PROJECT_DIR}',
        f'git init -q --bare -b main {GUEST_HOME}/vmtest-origin/example-repo.git',
        f'git clone -q {GUEST_HOME}/vmtest-origin/example-repo.git {PROJECT_DIR}',
        f'cd {PROJECT_DIR} && printf "# example-repo\\n" > README.md && '
        f'git add README.md && git -c user.name=vmtest -c user.email=vmtest@example.invalid commit -q -m init '
        f'&& git push -q origin HEAD:main',
    ])
    ctx.ssh.run('tester', ['sh', '-c', script], timeout=120)
    gh = (ctx.repo_root / 'vmtest' / 'guest' / 'gh').read_bytes()
    ctx.ssh.run('tester', ['sh', '-c', f'cat > {GUEST_HOME}/.local/bin/gh && chmod 755 {GUEST_HOME}/.local/bin/gh'],
                timeout=60, stdin=gh)
    config = {
        'agent': 'orchestrator', 'poll_seconds': 30, 'post_cycle_seconds': 5, 'ci_poll_seconds': 30,
        'retry_max_seconds': 600, 'cycle_timeout_seconds': 600, 'projects': [{
            'name': 'example-repo', 'enabled': True, 'repo': 'example-owner/example-repo',
            'directory': PROJECT_DIR, 'base_branch': 'main', 'project_owner': 'example-owner',
            'project_number': 7, 'required_check': 'required', 'required_workflow': 'required.yml',
            'merge_method': 'squash', 'release': {'enabled': False},
        }],
    }
    cfg_text = json.dumps(config, indent=2) + '\n'
    ctx.ssh.run('tester', ['sh', '-c', f'umask 077 && cat > {INSTALL}/config.json && chmod 600 {INSTALL}/config.json'],
                timeout=60, stdin=cfg_text.encode())
    return 'stand-in project, fake gh and config.json (no bootstrap_issue) installed'


ENGRAM_BUNDLE = f'{INSTALL}/runtime'
ENGRAM_BUNDLE_ASIDE = f'{INSTALL}/runtime.vmtest-aside'
POINTER_ASIDE = f'{ENGRAM_BUNDLE_ASIDE}.active.json'


def _bundle_block(ctx) -> None:
    """Make the pinned Engram bundle unusable: runtime/ becomes a plain file, so binary() refuses it
    and the one-time repair (managed_runtime install) fails before any download. The real package is
    kept aside and restored by _bundle_restore."""
    proc = root_run(ctx, ['sh', '-c', f'set -e; rm -rf {ENGRAM_BUNDLE_ASIDE}; mv {ENGRAM_BUNDLE} {ENGRAM_BUNDLE_ASIDE}; '
                                      f'printf x > {ENGRAM_BUNDLE}'], timeout=60)
    require(proc.returncode == 0, f'blocking the Engram bundle failed (rc={proc.returncode})')


def _bundle_restore(ctx) -> None:
    proc = root_run(ctx, ['sh', '-c', f'set -e; rm -f {ENGRAM_BUNDLE}; mv {ENGRAM_BUNDLE_ASIDE} {ENGRAM_BUNDLE}'],
                    timeout=60)
    require(proc.returncode == 0, f'restoring the Engram bundle failed (rc={proc.returncode})')


def _pointer_aside(ctx, active_path: str) -> None:
    """Move active.json aside if it exists. `mv` keeps its owner and mode (cp would create a root-owned
    copy and the restored file would be unreadable to the controller). An absent file is valid: the
    first install has not written a pointer yet, so there is nothing to move."""
    script = f'set -e; if [ -e {active_path} ]; then mv {active_path} {POINTER_ASIDE}; fi'
    proc = root_run(ctx, ['sh', '-c', script], timeout=60)
    require(proc.returncode == 0, f'moving {active_path} aside failed (rc={proc.returncode})')


def _pointer_restore(ctx, active_path: str) -> None:
    """Move the aside copy back, only if _pointer_aside moved one. `mv` keeps the original owner and mode."""
    script = f'set -e; if [ -e {POINTER_ASIDE} ]; then mv {POINTER_ASIDE} {active_path}; fi'
    proc = root_run(ctx, ['sh', '-c', script], timeout=60)
    require(proc.returncode == 0, f'restoring {active_path} failed (rc={proc.returncode})')


def step_engram_first_install_failure(ctx) -> str:
    """No usable pinned Engram and no generation, after a normal repeated install.

    install.sh runs to completion first (existing-config path, unit links, runtime install with the
    pinned download the guest's user-mode network allows). Then the service is stopped, the pinned
    bundle is made unusable (runtime/ becomes a plain file, so binary() and the repair fail without
    any network use), and active.json is moved aside with `mv` if it exists (a first install may not
    have written it yet, in which case nothing is moved). Starting the service must fail closed: exit 70,
    failure marker present, no controller-origin gh call. Afterwards the bundle is restored, the aside
    copy is moved back only if one was moved (keeping its original owner and mode), and the service
    recovers.
    """
    active_path = f'{MEMORY}/active.json'
    proc = ctx.ssh.run('tester', ['sh', '-c', f'cd {REPO_SRC} && bash install.sh </dev/null'],
                       timeout=900, check=False)
    save(ctx, 'install-repeat-no-engram.stdout.txt', proc.stdout.decode('utf-8', 'replace'))
    save(ctx, 'install-repeat-no-engram.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'repeated install exited {proc.returncode}, expected 0')
    require(b'Existing configuration found' in proc.stdout, 'repeated install did not take the existing-config path')
    # install.sh ends with `enable --now`, which starts the controller. Stop it, then take the
    # gh-call baseline, so only calls made inside the injected window are counted.
    _stop_service(ctx)
    svc_before = _gh_svc_count(ctx)
    _bundle_block(ctx)
    try:
        _pointer_aside(ctx, active_path)
        ctx.ssh.run('tester', ['systemctl', '--user', 'reset-failed', SERVICE], timeout=60, check=False)
        ctx.ssh.run('tester', ['systemctl', '--user', 'start', SERVICE], timeout=120, check=False)
        # memory.startup() raises with no usable Engram; main() returns 70.
        deadline = time.monotonic() + 120
        status = ''
        while time.monotonic() < deadline:
            status = _service_show(ctx, 'ExecMainStatus')
            if status == '70':
                break
            time.sleep(5)
        require(status == '70', f'controller did not exit 70 without Engram (ExecMainStatus={status!r})')
        active = _service_show(ctx, 'ActiveState')
        require(active != 'active', 'service active without usable Engram')
        # autonomy-controller.main() catches the startup() exception and touches
        # state/memory/failure (memory.py Runtime.failed), then exits 70.
        require(_marker_exists(ctx), 'failure marker missing during the missing-runtime window')
        health = ctx.ssh.run('tester', ['sh', '-c', f'{GUEST_HOME}/.local/bin/autocontroller memory'],
                             timeout=120, check=False)
        require(health.returncode != 0, 'memory health reports usable while Engram is unavailable')
        # "No worker started" proof: zero controller-originated (svc) gh calls in the window.
        svc_after = _gh_svc_count(ctx)
        require(svc_after == svc_before,
                f'controller made {svc_after - svc_before} svc gh call(s) while Engram was unavailable')
        ctx.data['svc_gh_before_recovery'] = svc_after
        ctx.data['failed_first_install_state'] = active
        ctx.data['marker_seen_in_blackhole'] = True
    finally:
        try:
            _bundle_restore(ctx)
        finally:
            _pointer_restore(ctx, active_path)
    ctx.ssh.run('tester', ['systemctl', '--user', 'reset-failed', SERVICE], timeout=60, check=False)
    ctx.ssh.run('tester', ['systemctl', '--user', 'restart', SERVICE], timeout=120, check=False)
    return (f'service fail-closed without the pinned Engram bundle (state={ctx.data["failed_first_install_state"]}); '
            'failure marker present in that window; bundle and pointer restored')


def step_engram_marker_cleared(ctx) -> str:
    """After a successful startup() the failure marker must be gone (memory.py unlinks it)."""
    _wait_for(lambda: _service_show(ctx, 'ActiveState') == 'active', 900, 'service active after recovery')
    require(not _marker_exists(ctx), 'failure marker still present after successful startup')
    return 'failure marker removed after successful startup()'


def _wait_for(predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        require(time.monotonic() < deadline, f'{what} not reached within {timeout:.0f}s')
        time.sleep(15)


def _stop_service(ctx) -> None:
    """Stop the controller. A stop that interrupts startup leaves the unit 'failed' (exit 70): count it as stopped and reset it."""
    ctx.ssh.run('tester', ['systemctl', '--user', 'stop', SERVICE], timeout=180, check=False)
    _wait_for(lambda: _service_show(ctx, 'ActiveState') in ('inactive', 'failed'), 200, 'service stopped')
    ctx.ssh.run('tester', ['systemctl', '--user', 'reset-failed', SERVICE], timeout=60, check=False)
    require(_service_show(ctx, 'ActiveState') == 'inactive', 'service not inactive after reset-failed')


def step_engram_recovered_and_healthy(ctx) -> str:
    deadline = time.monotonic() + 900
    while True:
        state = _service_show(ctx, 'ActiveState')
        # 'active' can precede the end of startup(); the failure marker is removed only after it succeeds.
        marker = _marker_exists(ctx)
        if state == 'active' and not marker and ctx.ssh.run('tester', ['test', '-f', f'{MEMORY}/active.json'],
                                                            timeout=30, check=False).returncode == 0:
            break
        require(time.monotonic() < deadline,
                f'service not active with Engram and failure marker cleared within 900s '
                f'(state={state}, failure marker present={marker})')
        time.sleep(15)
    health = ssh_out(ctx, 'tester', ['sh', '-c', f'{GUEST_HOME}/.local/bin/autocontroller memory'], timeout=120)
    require('"status": "ok"' in health or '"status":"ok"' in health, f'memory health not ok: {health[:200]}')
    pid = _service_show(ctx, 'MainPID')
    user = ssh_out(ctx, 'vmadmin', ['ps', '-o', 'user=', '-p', pid]).strip()
    require(user == 'tester', f'controller MainPID {pid} runs as {user!r}, expected tester')
    require(_service_show(ctx, 'NoNewPrivileges') == 'yes', 'NoNewPrivileges not yes')
    ctx.data['main_pid'] = pid
    # Positive attribution proof: the worker issued controller (svc) gh calls, including
    # project validation, so the zero-svc assertion in step d is meaningful.
    svc_lines = sudo_out(ctx, ['sh', '-c', f'awk \'$3 == "svc"\' {GH_LOG} 2>/dev/null || true'])
    require(_gh_svc_count(ctx) > 0, 'no svc gh calls after recovery; attribution or worker validation failed')
    require('project view' in svc_lines, 'controller did not validate the project (no svc project view)')
    gh_log = sudo_out(ctx, ['sh', '-c', f'cat {GH_LOG} 2>/dev/null || true'])
    save(ctx, 'gh-calls.log', gh_log)
    require(_user_active(ctx, RUNTIME_SERVICE), f'{RUNTIME_SERVICE} not active while the controller runs')
    _no_model_session(ctx)
    return f'Engram healthy; controller MainPID {pid} runs as tester; NoNewPrivileges=yes; {RUNTIME_SERVICE} active'


def _no_model_session(ctx) -> None:
    """No OpenCode model session may exist in the managed runtime, and no paid run may be logged.

    Two independent checks, both fail-closed:
    - the controller journal has no 'starting ... #' line (a paid run is logged at that point,
      autonomy-controller.py `ProjectWorker.run_wrapper`);
    - the managed runtime's session list (GET /api/session through the pinned launcher, the same read-only
      call the wrapper uses) is empty. An unreadable or malformed answer counts as a failure.
    """
    # No `|| true`: an unreadable journal must fail the step, not look like "no paid run".
    journal = sudo_out(ctx, ['journalctl', f'_SYSTEMD_USER_UNIT={SERVICE}', '--no-pager', '-n', '2000'])
    require(journal.strip(), 'controller journal empty or unreadable; cannot prove no paid run')
    require(' starting ' not in journal, 'controller started a paid run in the VM (model session path reached)')
    raw = ssh_out(ctx, 'tester', ['sh', '-c',
                                  f'{INSTALL}/managed_runtime.py api GET /api/session'], timeout=120)
    try:
        sessions = json.loads(raw)
    except ValueError as exc:
        raise AssertionError(f'runtime session list is not JSON: {exc}') from exc
    data = sessions.get('data', sessions) if isinstance(sessions, dict) else sessions
    require(isinstance(data, list), 'runtime session list has an unexpected shape')
    require(not data, f'runtime has {len(data)} session(s); no model session may run in the VM')


def _user_active(ctx, unit: str) -> bool:
    """ActiveState of a user unit read as tester via systemctl --user (no login session needed)."""
    out = ctx.ssh.run('tester', ['systemctl', '--user', 'show', unit, '-p', 'ActiveState', '--value'],
                      timeout=60, check=False).stdout.decode().strip()
    return out == 'active'


def step_logout_persistence(ctx) -> str:
    """Terminate every logind session of tester (not terminate-user)."""
    # Open a real login session for tester that stays up (harness SSH calls are short-lived
    # and leave no session behind), then prove it is a Class=user login before ending it.
    held = ctx.ssh.hold('tester', seconds=600)
    try:
        deadline = time.monotonic() + 60
        tester_sessions: list[str] = []
        while time.monotonic() < deadline and not tester_sessions:
            tester_sessions = [s.split()[0] for s in tester_login_sessions(ctx)]
            time.sleep(2)
        require(tester_sessions, 'held tester login session never appeared in logind')
        # Only Class=user login sessions are terminated; the lingering manager is left alone.
        for session in tester_sessions:
            root_run(ctx, ['loginctl', 'terminate-session', session], timeout=30)
    finally:
        held.kill()
        held.wait(timeout=30)
    time.sleep(10)
    require(ssh_out(ctx, 'vmadmin', ['loginctl', 'show-user', 'tester', '-p', 'Linger']).strip() == 'Linger=yes',
            'linger lost after logout')
    require(_service_show(ctx, 'MainPID') == ctx.data['main_pid'], 'controller PID changed across logout')
    require(_service_show(ctx, 'ActiveState') == 'active', 'service not active after logout')
    require(_user_active(ctx, RUNTIME_SERVICE), f'{RUNTIME_SERVICE} not active after logout')
    return f'{len(tester_sessions)} tester session(s) terminated; linger yes; same MainPID active; runtime active'


def step_reboot_persistence(ctx) -> str:
    old_boot = _read_boot_id(ctx)
    root_run(ctx, ['systemctl', 'reboot'], timeout=30)
    scale = ctx.data.get('wait_factor', 1)
    new_boot = vm.wait_for_reboot(lambda: _read_boot_id(ctx), old_boot_id=old_boot, timeout=600 * scale)
    ctx.data['boot_id'] = new_boot
    ctx.ssh.wait('vmadmin', timeout=300 * scale)
    require(new_boot != old_boot, 'boot_id did not change')
    # Lingering must start the user manager and the service with no tester login.
    # Checked via vmadmin only, so no tester SSH session is opened before the proof.
    deadline = time.monotonic() + 600 * scale
    uid = ctx.data['tester_uid']
    # The runtime unit is a Requires= of the controller and must be active too (both via lingering).
    for unit in (RUNTIME_SERVICE, SERVICE):
        while True:
            # Root has no user bus; run systemctl --user as tester with its runtime dir, via sudo.
            # This opens no login session (sudo -u does not create a logind session).
            state = sudo_out(ctx, ['runuser', '-u', 'tester', '--', 'env', f'XDG_RUNTIME_DIR=/run/user/{uid}',
                                   'systemctl', '--user', 'show', unit,
                                   '-p', 'ActiveState', '--value']).strip()
            if state == 'active':
                break
            require(time.monotonic() < deadline, f'{unit} not active after reboot (state={state})')
            time.sleep(15)
    tester_logins = tester_login_sessions(ctx)
    require(not tester_logins, f'tester login session present at reboot check: {tester_logins}')
    return 'boot_id changed; runtime and controller active via lingering with no tester login'
