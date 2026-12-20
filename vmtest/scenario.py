"""Scenario steps a–c: preconditions, installer negatives, clean install (managed runtime and
controller units). Steps d–f live in scenario_persist.py; g–j in scenario_engram.py.

Guest commands run through vmtest.ssh.GuestSsh as `tester` (controller user) or
`vmadmin` (harness control). Assertions raise AssertionError-like ScenarioAbort.
"""
from __future__ import annotations

import re
import time

from .runner import ScenarioAbort

GUEST_USER = 'tester'                  # controller user inside the disposable guest
GUEST_HOME = '/home/' + GUEST_USER     # built from parts: keeps literal home paths out of the repo
REPO_SRC = f'{GUEST_HOME}/src'         # tar-extracted source tree
INSTALL = f'{GUEST_HOME}/scripts/autocontroller'
PROJECT_DIR = f'{GUEST_HOME}/repositories/example-repo'
BOOT_ID = '/proc/sys/kernel/random/boot_id'
BOOT_ID_CMD = ['cat', BOOT_ID]
SERVICE = 'autocontroller.service'
RUNTIME_SERVICE = 'autocontroller-runtime.service'  # managed OpenCode and Engram runtime (managed_runtime.py serve)
SUPPORTED_OS = {'debian-12': ('debian', '12'), 'debian-13': ('debian', '13'),
                'ubuntu-24.04': ('ubuntu', '24.04'), 'ubuntu-26.04': ('ubuntu', '26.04')}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ScenarioAbort(message)


def ssh_out(ctx, user: str, argv: list[str] | str, timeout: float = 120) -> str:
    return ctx.ssh.run(user, argv, timeout=timeout).stdout.decode('utf-8', 'replace')


def save(ctx, name: str, text: str) -> None:
    path = ctx.artifacts / 'guest' / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', errors='replace')


def root_run(ctx, argv: list[str], timeout: float = 120):
    """vmadmin with sudo. Used only for harness checks and injections, never for the controller."""
    return ctx.ssh.run('vmadmin', ['sudo', '-n', *argv], timeout=timeout, check=False)


def sudo_out(ctx, argv: list[str], timeout: float = 120) -> str:
    """Read output of a command that needs root, e.g. stat on the mode-700 tester home."""
    return ssh_out(ctx, 'vmadmin', ['sudo', '-n', *argv], timeout=timeout)


# Run as root in the guest. apt and dpkg take POSIX (fcntl) record locks; flock(1) uses BSD locks
# that they do not see, so the probe must use fcntl.lockf. Any error (including a missing lock
# file) counts as busy, so the wait fails closed.
DPKG_LOCK_PROBE = [
    'python3', '-c',
    'import fcntl, os\n'
    'busy = False\n'
    'for path in ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock"):\n'
    '    try:\n'
    '        fd = os.open(path, os.O_RDWR)\n'
    '    except OSError:\n'
    '        busy = True\n'
    '        continue\n'
    '    try:\n'
    '        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
    '        fcntl.lockf(fd, fcntl.LOCK_UN)\n'
    '    except OSError:\n'
    '        busy = True\n'
    '    finally:\n'
    '        os.close(fd)\n'
    'print("busy" if busy else "idle")\n',
]
APT_UNITS = ('apt-daily.service', 'apt-daily-upgrade.service', 'unattended-upgrades.service')


def wait_cloud_init(ctx, timeout: float = 900) -> str:
    """Bounded wait until the NoCloud runcmd marker exists, both dpkg locks are free and no apt
    timer or service is active. The bound is scaled by wait_factor (TCG), like other waits."""
    deadline = time.monotonic() + timeout * ctx.data.get('wait_factor', 1)
    last = 'no output yet'
    while time.monotonic() < deadline:
        marker = root_run(ctx, ['test', '-e', '/var/lib/vmtest-cloud-init-done'], timeout=30).returncode == 0
        locks = root_run(ctx, DPKG_LOCK_PROBE, timeout=30).stdout.decode('utf-8', 'replace').strip()
        units = ctx.ssh.run('vmadmin', ['systemctl', 'is-active', *APT_UNITS], timeout=30,
                            check=False).stdout.decode('utf-8', 'replace').split()
        # Only inactive or failed (not running) counts as idle; an empty or short answer does not.
        apt_idle = len(units) == len(APT_UNITS) and all(s in ('inactive', 'failed') for s in units)
        last = f'marker={marker} dpkg_locks={locks} apt_units={" ".join(units) or "none"}'
        if marker and locks == 'idle' and apt_idle:
            return last
        time.sleep(10)
    raise ScenarioAbort(f'cloud-init or apt not idle within {timeout * ctx.data.get("wait_factor", 1):.0f}s: {last}')


def step_preconditions(ctx) -> str:
    wait_cloud_init(ctx)
    osr = ssh_out(ctx, 'vmadmin', ['cat', '/etc/os-release'])
    fields = dict(re.findall(r'^([A-Z_]+)="?([^"\n]*)"?$', osr, re.M))
    expect = SUPPORTED_OS[ctx.distro]
    require((fields.get('ID'), fields.get('VERSION_ID')) == expect,
            f'os-release {fields.get("ID")} {fields.get("VERSION_ID")} != {expect}')
    require(ssh_out(ctx, 'vmadmin', ['ps', '-p', '1', '-o', 'comm=']).strip() == 'systemd', 'PID 1 is not systemd')
    for tool in ('git', 'gh', 'mise', 'engram', 'opencode'):
        # OpenCode is absent from PATH too: the managed runtime ships its own pinned copy under the install.
        rc = ctx.ssh.run('vmadmin', ['sh', '-c', f'command -v {tool} >/dev/null 2>&1'],
                         timeout=30, check=False).returncode
        require(rc != 0, f'{tool} must be absent before install')
    for pkg in ('git', 'gh', 'mise'):
        rc = ctx.ssh.run('vmadmin', ['dpkg', '-s', pkg], timeout=30, check=False).returncode
        require(rc != 0, f'package {pkg} must not be installed before install')
    uid = ssh_out(ctx, 'tester', ['id', '-u']).strip()
    require(uid != '0', 'tester must be non-root')
    ctx.data['tester_uid'] = int(uid)
    return f'{ctx.distro} os-release ok; git/gh/mise/engram/opencode absent; tester uid {uid}'


def step_installer_negatives(ctx) -> str:
    # Root refused: installer must exit 2 before any mutation.
    rc = root_run(ctx, ['bash', f'{REPO_SRC}/install.sh'], timeout=60).returncode
    require(rc == 2, f'install.sh as root exited {rc}, expected 2')
    rc = ctx.ssh.run('tester', ['bash', f'{REPO_SRC}/install.sh', '--bogus'], timeout=60, check=False).returncode
    require(rc == 2, f'bad argument exited {rc}, expected 2')
    # Missing OpenCode no longer refuses: install.sh installs the pinned runtime itself. The OpenCode
    # refusal this step used to expect is gone, so there is no negative for it any more.
    return 'root and bad-argument refusals exit 2; no OpenCode-on-PATH refusal (runtime is managed)'


def step_no_opencode_stand_in(ctx) -> str:
    """No OpenCode stand-in is installed. The managed runtime's OpenCode is the pinned package from
    runtime.lock.json, not a stand-in. The personal-location path must stay absent so the run cannot
    pass by accident, and the controller does not read it."""
    rc = ctx.ssh.run('tester', ['test', '-e', f'{GUEST_HOME}/.opencode/bin/opencode'],
                     timeout=30, check=False).returncode
    require(rc != 0, 'a personal-location OpenCode exists in the guest; the VM must not depend on it')
    return 'no OpenCode stand-in installed; controller uses the managed runtime only'


def step_clean_install(ctx) -> str:
    # A fresh install starts only the runtime and points at the web setup wizard (exit 0). The CLI `add` is the
    # alternative path; with a GH_TOKEN it must still refuse before any GitHub contact (exit 1).
    proc = ctx.ssh.run('tester', ['sh', '-c', f'cd {REPO_SRC} && bash install.sh </dev/null'],
                       timeout=1500, check=False)
    save(ctx, 'install-clean.stdout.txt', proc.stdout.decode('utf-8', 'replace'))
    save(ctx, 'install-clean.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'clean install exited {proc.returncode}, expected 0 (setup continues in the web GUI)')
    require(b'Finish setup in the web GUI' in proc.stdout, 'missing web setup message')
    env = 'GH_TOKEN=vmtest-placeholder-not-a-credential'
    add = ctx.ssh.run('tester', ['sh', '-c', f'{env} {GUEST_HOME}/.local/bin/autocontroller add </dev/null'],
                      timeout=120, check=False)
    save(ctx, 'add-clean.stdout.txt', add.stdout.decode('utf-8', 'replace'))
    save(ctx, 'add-clean.stderr.txt', add.stderr.decode('utf-8', 'replace'))
    require(add.returncode == 1, f'autocontroller add exited {add.returncode}, expected 1 (fail-closed GH_TOKEN refusal)')
    require(b'Unset temporary GH_TOKEN' in add.stderr, 'missing GH_TOKEN refusal message')
    for pkg in ('git', 'gh', 'mise'):
        require(ctx.ssh.run('vmadmin', ['dpkg', '-s', pkg], timeout=30, check=False).returncode == 0,
                f'{pkg} not installed from packages')
    linger = ssh_out(ctx, 'vmadmin', ['loginctl', 'show-user', 'tester', '-p', 'Linger']).strip()
    require(linger == 'Linger=yes', f'lingering not enabled: {linger}')
    for unit in (SERVICE, RUNTIME_SERVICE):
        require(ctx.ssh.run('tester', ['test', '-L', f'{GUEST_HOME}/.config/systemd/user/{unit}'],
                            timeout=30, check=False).returncode == 0, f'unit symlink missing: {unit}')
    cfg_mode = sudo_out(ctx, ['stat', '-c', '%a', f'{INSTALL}/config.json']).strip()
    require(cfg_mode == '600', f'config.json mode {cfg_mode}, expected 600')
    dir_modes = sudo_out(ctx, ['stat', '-c', '%a', f'{INSTALL}', f'{INSTALL}/state']).split()
    require(dir_modes == ['700', '700'], f'runtime dirs modes {dir_modes}, expected 700')
    require(user_unit_state(ctx, RUNTIME_SERVICE) == 'active', f'{RUNTIME_SERVICE} not active after install')
    require(user_unit_state(ctx, SERVICE) != 'active', f'{SERVICE} started before onboarding')
    return ('APT git/gh/mise installed; linger yes; unit linked; runtime active, controller not started; '
            'setup message exit 0; add GH_TOKEN refusal exit 1 before GitHub contact')


def user_unit_state(ctx, unit: str, timeout: float = 30) -> str:
    """ActiveState of a user unit read as tester via systemctl --user (no login session needed)."""
    return ctx.ssh.run('tester', ['systemctl', '--user', 'show', unit, '-p', 'ActiveState', '--value'],
                       timeout=timeout, check=False).stdout.decode('utf-8', 'replace').strip()
