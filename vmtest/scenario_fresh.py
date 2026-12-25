"""Scenario steps a–f of the packaged fresh-install lifecycle: unit independence, no personal setup,
the release fixture, web sign-in from inside the guest, and the web API update and rollback to the
fixture releases. Runs after step i (repeated install) and before step j (log collection).

Secrets: the admin password is generated here at run time. It is sent to the guest client on stdin only.
The setup token is read by the client from its 0600 state file. The password, token, cookie and CSRF token
never appear in argv, a step detail, an artifact or a log. Waits are bounded and scaled by wait_factor.
"""
from __future__ import annotations

import json
import secrets
import time

from . import gh_releases, scenario_persist
from .runner import ScenarioAbort
from .scenario import (CANDIDATE_TAG, GUEST_HOME, INSTALL, RUNTIME_SERVICE, SERVICE, require, ssh_out,
                       sudo_out, user_unit_state)

WEB_SERVICE = 'autocontroller-web.service'
UPDATE_UNIT = 'autocontroller-update.service'
CLIENT = f'{GUEST_HOME}/.local/state/vmtest/web_client.py'
FIXTURE_TAGS = (CANDIDATE_TAG, 'v2.0.1')
NEXT_TAG = 'v2.0.1'
CONFIG_KEY = 'update_repository'
TOKEN_FILE = f'{INSTALL}/state/web/setup-token'
ACTION_RECORD = f'{INSTALL}/updates/action.json'   # lifecycle_transition.ACTION_RECORD
READY_FILE = f'{INSTALL}/state/ready.json'         # lifecycle_service.CONTROLLER_READY
LOADED = ('activating', 'active', 'deactivating', 'reloading')


def _unit_active(ctx, unit: str) -> bool:
    return user_unit_state(ctx, unit, timeout=60) == 'active'


def _main_pid(ctx, unit: str) -> int:
    """MainPID of an expected-active unit. Must be a positive integer: '' (failed read) and '0' (no main process)
    are refused, so a missing PID can never compare equal to another missing PID."""
    proc = ctx.ssh.run('tester', ['systemctl', '--user', 'show', unit, '-p', 'MainPID', '--value'],
                       timeout=60, check=False)
    text = proc.stdout.decode('utf-8', 'replace').strip()
    require(proc.returncode == 0 and text.isdigit() and int(text) > 0,
            f'{unit} has no positive MainPID (systemctl rc {proc.returncode}, value {text[:20]!r})')
    return int(text)


def _budget(ctx, seconds: float) -> float:
    return seconds * ctx.data.get('wait_factor', 1)


def _wait(ctx, predicate, seconds: float, what: str) -> None:
    deadline = time.monotonic() + _budget(ctx, seconds)
    while not predicate():
        require(time.monotonic() < deadline, f'{what} not reached within {_budget(ctx, seconds):.0f}s')
        time.sleep(5)


def _start(ctx, unit: str) -> None:
    ctx.ssh.run('tester', ['systemctl', '--user', 'start', unit], timeout=180, check=False)


def _stop(ctx, unit: str) -> None:
    ctx.ssh.run('tester', ['systemctl', '--user', 'stop', unit], timeout=180, check=False)


def _client(ctx, *args: str, password: str | None = None, timeout: float = 300) -> dict:
    """Run the guest client as tester. argv carries only fixed flags and public values (tags, paths, deadline).
    The password, when needed, goes on stdin and is never echoed back."""
    stdin = (password + '\n').encode() if password is not None else None
    proc = ctx.ssh.run('tester', ['python3', CLIENT, *args], timeout=timeout, check=False, stdin=stdin)
    if proc.returncode != 0:
        tail = proc.stderr.decode('utf-8', 'replace').strip()[-300:]
        raise ScenarioAbort(f'web client {args[0]} exited {proc.returncode}: {tail}')
    try:
        return json.loads(proc.stdout.decode('utf-8', 'replace'))
    except ValueError as exc:
        raise ScenarioAbort(f'web client {args[0]} printed a non-JSON answer') from exc


def _no_personal_setup(ctx) -> str:
    """No personal OpenCode binary, config or data dir for tester, and no opencode on PATH."""
    for path in (f'{GUEST_HOME}/.opencode', f'{GUEST_HOME}/.config/opencode', f'{GUEST_HOME}/.local/share/opencode'):
        rc = ctx.ssh.run('tester', ['test', '-e', path], timeout=30, check=False).returncode
        require(rc != 0, f'personal OpenCode path exists for tester: {path}')
    rc = ctx.ssh.run('tester', ['sh', '-c', 'command -v opencode >/dev/null 2>&1'], timeout=30, check=False).returncode
    require(rc != 0, 'opencode is on PATH for tester')
    return 'no personal OpenCode binary, config or data dir for tester; opencode not on PATH'


def _ready(ctx) -> bool:
    """The controller is active, no startup failure marker exists, state/ready.json names the current MainPID (the
    product's own readiness, lifecycle_service.controller_ready; the controller removes the file when it starts), and
    `autocontroller memory` reports status ok. An absent failure marker alone proves nothing right after a start."""
    if user_unit_state(ctx, SERVICE, timeout=60) != 'active':
        return False
    if scenario_persist._marker_exists(ctx):
        return False
    raw = ssh_out(ctx, 'tester', ['sh', '-c', f'cat {READY_FILE} 2>/dev/null || true'], timeout=60)
    try:
        doc = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(doc, dict) or doc.get('pid') != _main_pid(ctx, SERVICE):
        return False
    proc = ctx.ssh.run('tester', ['sh', '-c', f'{GUEST_HOME}/.local/bin/autocontroller memory'], timeout=120,
                       check=False)
    text = proc.stdout.decode('utf-8', 'replace')
    return proc.returncode == 0 and ('"status": "ok"' in text or '"status":"ok"' in text)


def step_independence(ctx) -> str:
    """Restarting the web unit keeps the controller and runtime PIDs and changes the web PID. Stopping the controller
    keeps the web and runtime units active with unchanged PIDs. The controller is then started and becomes ready."""
    controller, runtime, web = SERVICE, RUNTIME_SERVICE, WEB_SERVICE
    units = (controller, runtime, web)
    require(all(_unit_active(ctx, u) for u in units), 'controller, runtime and web must all be active first')
    before = {u: _main_pid(ctx, u) for u in units}
    ctx.ssh.run('tester', ['systemctl', '--user', 'restart', web], timeout=180, check=False)
    _wait(ctx, lambda: _unit_active(ctx, web), 120, 'web unit active after restart')
    after = {u: _main_pid(ctx, u) for u in units}
    require(after[controller] == before[controller], 'controller PID changed when the web unit restarted')
    require(after[runtime] == before[runtime], 'runtime PID changed when the web unit restarted')
    require(after[web] != before[web], 'web PID did not change on restart')
    _stop(ctx, controller)
    _wait(ctx, lambda: user_unit_state(ctx, controller, timeout=60) in ('inactive', 'failed'), 200,
          'controller stopped')
    require(_unit_active(ctx, web) and _main_pid(ctx, web) == after[web], 'web changed when the controller stopped')
    require(_unit_active(ctx, runtime) and _main_pid(ctx, runtime) == before[runtime],
            'runtime changed when the controller stopped')
    ctx.ssh.run('tester', ['systemctl', '--user', 'reset-failed', controller], timeout=60, check=False)
    _start(ctx, controller)
    _wait(ctx, lambda: _unit_active(ctx, controller), 300, 'controller active again')
    _wait(ctx, lambda: _ready(ctx), 900, 'controller ready (ready.json for this PID, no failure marker, memory ok)')
    return ('web restart kept controller and runtime PIDs and changed the web PID; controller stop kept web and runtime '
            'active with the same PIDs; controller started again and ready')


def step_no_personal_setup(ctx) -> str:
    return _no_personal_setup(ctx)


def step_release_fixture(ctx) -> str:
    """Put the release fixture (v2.0.0 and v2.0.1, latest v2.0.1) in the gh stand-in's fixture directory, install the
    guest gh, copy the web client in, and point the installed config at the fixture repository with the product's own
    key `update_repository`. config.json stays 0600 and the controller is restarted."""
    fixture = gh_releases.build_fixture(ctx.data['packages'], latest=NEXT_TAG, tags=FIXTURE_TAGS)
    staged = f'{GUEST_HOME}/.local/state/vmtest/release-fixture.tar.gz'
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 700 {GUEST_HOME}/.local/state/vmtest && umask 077 && '
                                         f'cat > {staged}'], timeout=300, stdin=fixture)
    ctx.ssh.run('tester', ['sh', '-c', f'rm -rf {gh_releases.FIXTURE_DIR} && mkdir -p -m 700 {gh_releases.FIXTURE_DIR}'
                                         f' && tar -xzf {staged} -C {gh_releases.FIXTURE_DIR} && rm -f {staged}'],
                timeout=300)
    gh = (ctx.repo_root / 'vmtest' / 'guest' / 'gh').read_bytes()
    ctx.ssh.run('tester', ['sh', '-c', f'cat > {GUEST_HOME}/.local/bin/gh && chmod 755 {GUEST_HOME}/.local/bin/gh'],
                timeout=60, stdin=gh)
    client = (ctx.repo_root / 'vmtest' / 'guest' / 'web_client.py').read_bytes()
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p {GUEST_HOME}/.local/state/vmtest && umask 077 && cat > {CLIENT}'],
                timeout=60, stdin=client)
    cfg_path = f'{INSTALL}/config.json'
    cfg = json.loads(sudo_out(ctx, ['cat', cfg_path]))
    cfg[CONFIG_KEY] = gh_releases.REPO
    ctx.ssh.run('tester', ['sh', '-c', f'umask 077 && cat > {cfg_path}.new && chmod 600 {cfg_path}.new && '
                                         f'mv {cfg_path}.new {cfg_path}'],
                timeout=60, stdin=(json.dumps(cfg, indent=2) + '\n').encode())
    mode = sudo_out(ctx, ['stat', '-c', '%a', cfg_path]).strip()
    require(mode == '600', f'config.json mode {mode}, expected 600')
    _stop(ctx, SERVICE)
    _start(ctx, SERVICE)
    _wait(ctx, lambda: _unit_active(ctx, SERVICE), 300, 'controller active after the config change')
    _wait(ctx, lambda: _ready(ctx), 900, 'controller ready after the config change')
    return (f'fixture {", ".join(FIXTURE_TAGS)} (latest {NEXT_TAG}); guest gh installed; {CONFIG_KEY} set in '
            'config.json (0600); controller restarted')


def step_web_sign_in(ctx) -> str:
    """Create the admin from inside the guest. The password is generated here and sent on stdin; the token is read
    from its state file by the client. The token file is gone afterwards."""
    require(ssh_out(ctx, 'tester', ['sh', '-c', f'test -e {TOKEN_FILE} && echo yes || echo no']).strip() == 'yes',
            'setup token file is missing before web setup')
    password = secrets.token_urlsafe(24)
    proc = ctx.ssh.run('tester', ['python3', CLIENT, 'setup', '--token-file', TOKEN_FILE], timeout=180, check=False,
                       stdin=(password + '\n').encode())
    require(proc.returncode == 0, f'web setup exited {proc.returncode}')
    answer = json.loads(proc.stdout.decode('utf-8', 'replace'))
    require(answer.get('authenticated') is True, 'web setup did not return an authenticated session')
    ctx.data['web_password'] = password  # in memory only: reused for the later sign-ins of this run
    require(ssh_out(ctx, 'tester', ['sh', '-c', f'test -e {TOKEN_FILE} && echo yes || echo no']).strip() == 'no',
            'setup token file still present after admin setup')
    return 'web admin created from inside the guest (password generated at run time); setup token file removed'


def _unit_state_strict(ctx, unit: str) -> str:
    """ActiveState of a user unit. A failed or empty read is an error, never a state: scenario.user_unit_state
    returns '' for a failed call, and '' read as 'not loaded' would let a still-running unit pass."""
    proc = ctx.ssh.run('tester', ['systemctl', '--user', 'show', unit, '-p', 'ActiveState', '--value'],
                       timeout=60, check=False)
    state = proc.stdout.decode('utf-8', 'replace').strip()
    require(proc.returncode == 0 and state != '',
            f'could not read the ActiveState of {unit} (systemctl rc {proc.returncode}); the state is unknown')
    return state


def _transient_loaded(ctx) -> bool:
    return _unit_state_strict(ctx, UPDATE_UNIT) in LOADED


def _record(ctx) -> dict | None:
    """updates/action.json as the CLI wrote it (lifecycle_transition.write_action_record). Read as tester; only used to detect
    that the launched run has started, never to decide success (that comes from the web poll)."""
    raw = ssh_out(ctx, 'tester', ['sh', '-c', f'cat {ACTION_RECORD} 2>/dev/null || true'], timeout=60)
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) and doc.get('schema') == 1 else None


def _launch_and_wait(ctx, post: tuple[str, ...], expect_tag: str, action: str) -> None:
    """Send the POST (`post` is the client argv) and wait for its result. The transient unit outlives the web restart;
    a bounded poll then reads this launch's terminal record through the API. The guest clock is read here, before
    the POST is sent, and that time is the lower bound for this launch's record:
    an earlier `completed` record (or a loaded unit from it) is never evidence of this run.

    The wait for the unit to start is satisfied only by a record for `action` whose start time is at or after the
    pre-POST guest time. A loaded unit alone is not enough."""
    what, password = action, ctx.data['web_password']
    launched_at = float(ssh_out(ctx, 'tester', ['date', '+%s'], timeout=60).strip())
    launch = _client(ctx, *post, password=password)
    require(launch.get('http') == 202, f'{what} POST HTTP {launch.get("http")}, expected 202')

    def started() -> bool:
        doc = _record(ctx)
        return bool(doc and doc.get('action') == action and isinstance(doc.get('started'), (int, float))
                    and doc.get('started') >= launched_at)

    _wait(ctx, started, 120, f'{what} record started')
    result = _client(ctx, 'poll', '--deadline', str(_budget(ctx, 900)), '--action', action,
                     '--since', str(launched_at), password=password, timeout=_budget(ctx, 900) + 120)
    require(result.get('terminal') is True,
            f'{what} did not reach a terminal record: {result.get("observations", [])[-5:]}')
    require(result.get('record') == 'completed', f'{what} record {result.get("record")!r}, expected completed')
    installed = (result.get('installed') or {}).get('tag')
    require(installed == expect_tag, f'{what}: installed tag {installed!r}, expected {expect_tag}')
    version = json.loads(sudo_out(ctx, ['cat', f'{INSTALL}/VERSION']))
    require(version.get('tag') == expect_tag, f'{what}: installed VERSION is not {expect_tag}')
    for unit in (SERVICE, RUNTIME_SERVICE, WEB_SERVICE):
        require(_unit_active(ctx, unit), f'{unit} is not active after the {what}')
    # The transient unit may still be winding down after the record turned terminal: a bounded wait, not a snapshot.
    _wait(ctx, lambda: not _transient_loaded(ctx), 60, f'{UPDATE_UNIT} unloaded after the {what}')
    for path in ('updates/transition.json', 'rollback/incoming'):
        require(ssh_out(ctx, 'tester', ['sh', '-c', f'test -e {INSTALL}/{path} && echo yes || echo no']).strip() == 'no',
                f'{path} present after the {what}')


def step_update_to_next(ctx) -> str:
    """updates/available reports v2.0.1; POST updates/update with that tag returns 202; the transition completes and
    all three units end active with no transient unit, transition record, rollback/incoming left behind."""
    password = ctx.data['web_password']
    available = _client(ctx, 'get', '--path', '/api/v1/updates/available', password=password)
    require(available.get('http') == 200, f'updates/available HTTP {available.get("http")}')
    tag = ((available.get('body') or {}).get('available') or {}).get('tag')
    require(tag == NEXT_TAG, f'updates/available reports {tag!r}, expected {NEXT_TAG}')
    _launch_and_wait(ctx, ('update', '--tag', NEXT_TAG), NEXT_TAG, action='update')
    _no_personal_setup(ctx)
    return f'updates/available reports {NEXT_TAG}; update POST 202; completed; installed {NEXT_TAG}; units active'


def step_rollback_to_previous(ctx) -> str:
    """POST updates/rollback with restore_state false returns the install to v2.0.0 through the same bounded path."""
    _launch_and_wait(ctx, ('rollback',), CANDIDATE_TAG, action='rollback')
    _no_personal_setup(ctx)
    return f'rollback POST 202 with restore_state false; completed; installed {CANDIDATE_TAG}; units active'
