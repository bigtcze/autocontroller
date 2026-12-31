"""Scenario step for issue #362: managed command scopes on real systemd (disposable VM only).

Runs after the fresh scenario's controller checks, with the runtime active. Most commands go through the pinned server's
model-free session shell route (`POST /api/session/:id/shell`, the route OpenCode's shell tool uses), so they start from
the managed server environment, through managed-runtime-shell. The stdin and aggregate checks call the wrapper directly,
with the owner variable as the unit sets it, because the route cannot pipe stdin or run three jobs at once. No model
request is made. Checks, in order:

- membership: a command's cgroup is a command scope under autocontroller-commands.slice, outside the runtime cgroup;
- the command scope's own Description is the neutral text while a held command runs, and the sentinel in the command
  text appears in neither the scope's name nor its Description, nor in the user journal;
- a per-command OOM (200 MiB against a 64 MiB scope limit): the wrapper reports it on stderr, exits nonzero, and the
  runtime stays active;
- an aggregate limit (three 50 MiB commands against a 128 MiB slice limit, each under its own limit): at least one fails;
- cancellation: a group SIGTERM to a held command stops it, as OpenCode sends it;
- a runtime restart stops a background descendant of a command, and the unit returns with a new PID.

The scope limits are the operator drop-ins documented in docs/RUNTIME.md. They are written for this step only and removed
afterwards. The step creates one session per run and leaves it; no later step lists sessions.
"""
from __future__ import annotations

import json
import re

from .scenario import GUEST_HOME, INSTALL, RUNTIME_SERVICE, require, save, ssh_out, user_unit_state

SHELL = f'{INSTALL}/managed-runtime-shell'
LAUNCHER = f'{INSTALL}/managed_runtime.py'
SENTINEL = 'vmtest-sentinel-362-7f3a9c'
SLICE = 'autocontroller-commands.slice'
COMMAND_LIMIT = '64M'      # test values for the operator drop-ins in docs/RUNTIME.md, not product defaults
AGGREGATE_LIMIT = '128M'
DROPIN_DIR = f'{GUEST_HOME}/.config/systemd/user'
COMMAND_DROPIN = f'{DROPIN_DIR}/autocontroller-command-.scope.d/limits.conf'
SLICE_DROPIN = f'{DROPIN_DIR}/{SLICE}.d/limits.conf'
DESCRIPTION = 'AutoController managed command'
# Distinct sleep durations; the held process is found by its PID and its process group, never by a pattern match.
HOLD_SECONDS = 6
# Bounded waits of this step, for the job budget in tests/test_vm_harness.py (seconds at scale 1). SSH calls carry their
# own timeouts; those are counted as the step's worst case.
SETTLE_SECONDS = 2 + 3 + 2       # start a held command, settle after the group TERM, settle after the restart
SSH_TIMEOUT_SECONDS = 120 + 120 + 90 + 60 + 60   # session, aggregate, restart, journal and background calls
WAIT_SECONDS = HOLD_SECONDS + SETTLE_SECONDS + SSH_TIMEOUT_SECONDS


def _sh(ctx, script: str, timeout: float = 60) -> str:
    return ctx.ssh.run('tester', ['sh', '-c', script], timeout=timeout, check=False).stdout.decode('utf-8', 'replace')


def _session_shell(ctx, session_id: str, command: str, message_id: str, timeout: float = 120) -> None:
    """POST one command to the session shell route. The server returns 204 once the command is started."""
    body = json.dumps({'id': message_id, 'command': command})
    ssh_out(ctx, 'tester', ['sh', '-c', f"{LAUNCHER} api POST '/api/session/{session_id}/shell' --data '{body}'"],
            timeout=timeout)


def _new_session(ctx) -> str:
    raw = ssh_out(ctx, 'tester', ['sh', '-c', f"{LAUNCHER} api POST /api/session --data '{{\"title\":\"vmtest-362\"}}'"],
                  timeout=120)
    doc = json.loads(raw)
    session_id = (doc.get('data') or doc).get('id', '')
    require(re.fullmatch(r'ses_[A-Za-z0-9]+', session_id), f'no session id from the runtime: {raw[:200]!r}')
    return session_id


def _run_in_scope(ctx, session_id: str, command: str, message_id: str, out_name: str) -> str:
    """Run `command` through the route, writing its evidence to a file under the tester home; return that file's text."""
    path = f'{GUEST_HOME}/{out_name}'
    _sh(ctx, f'rm -f {path}')
    _session_shell(ctx, session_id, f'{command} > {path} 2>&1; echo done-{message_id} >> {path}', message_id)
    for _ in range(60):
        text = _sh(ctx, f'cat {path} 2>/dev/null')
        if f'done-{message_id}' in text:
            return text
        _sh(ctx, 'sleep 0.5')
    raise AssertionError(f'{message_id}: the command wrote no completion marker to {path}')


def _journal_has(ctx, text: str) -> bool:
    out = ssh_out(ctx, 'tester', ['journalctl', '--user', '--no-pager', '-n', '20000', '-o', 'cat'], timeout=90)
    return text in out


def _write_limits(ctx) -> None:
    _sh(ctx, ' && '.join([
        f'mkdir -p {DROPIN_DIR}/autocontroller-command-.scope.d {DROPIN_DIR}/{SLICE}.d',
        f"printf '[Scope]\\nMemoryMax={COMMAND_LIMIT}\\nMemorySwapMax=0\\n' > {COMMAND_DROPIN}",
        f"printf '[Slice]\\nMemoryMax={AGGREGATE_LIMIT}\\nMemorySwapMax=0\\n' > {SLICE_DROPIN}",
        'systemctl --user daemon-reload',
    ]))


def _remove_limits(ctx) -> None:
    _sh(ctx, f'rm -f {COMMAND_DROPIN} {SLICE_DROPIN}; systemctl --user daemon-reload')


def _command_scope_units(ctx) -> list[str]:
    out = _sh(ctx, 'systemctl --user list-units --type=scope --no-legend --plain "autocontroller-command-*" '
                   "| awk '{print $1}'")
    return [u for u in out.split() if u.startswith('autocontroller-command-')]


def step_command_scopes(ctx) -> str:
    require(user_unit_state(ctx, RUNTIME_SERVICE) == 'active', f'{RUNTIME_SERVICE} is not active before the checks')
    runtime_cgroup = _sh(ctx, f'systemctl --user show {RUNTIME_SERVICE} -p ControlGroup --value').strip()
    pid_before = _sh(ctx, f'systemctl --user show {RUNTIME_SERVICE} -p MainPID --value').strip()
    require(runtime_cgroup.startswith('/') and pid_before not in ('', '0'), 'runtime cgroup or PID unavailable')
    evidence: dict = {'runtime_pid_before': pid_before}
    session_id = _new_session(ctx)

    # 1. Membership: the command's cgroup is a command scope under the commands slice, outside the runtime cgroup.
    text = _run_in_scope(ctx, session_id, 'cat /proc/self/cgroup', 'msg_362cg', 'vmtest-362-cgroup.txt')
    command_cgroup = text.split('::', 1)[-1].splitlines()[0].strip()
    require(f'/{SLICE}/autocontroller-command-' in command_cgroup and command_cgroup.endswith('.scope'),
            f'command cgroup {command_cgroup!r} is not a command scope under {SLICE}')
    require(not command_cgroup.startswith(runtime_cgroup + '/'),
            f'the command cgroup {command_cgroup!r} is inside the runtime cgroup {runtime_cgroup!r}')
    evidence['command_cgroup'] = command_cgroup

    # 2. Exit status and stdin pass through the wrapper (run directly as the unit's shell is, with the owner set).
    proc = ctx.ssh.run('tester', ['env', f'AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}', SHELL, '-c',
                                  'read x; echo "$x|$PWD"; exit 42'], timeout=120, check=False, stdin=b'piped\n')
    require(proc.returncode == 42, f'exit status {proc.returncode}, expected 42')
    require(b'piped|' in proc.stdout, f'stdin did not reach the command: {proc.stdout[-120:]!r}')

    # 3. The held command's scope carries the neutral Description and no sentinel. The sentinel is only in the command.
    _session_shell(ctx, session_id, f'echo {SENTINEL} >/dev/null; sleep {HOLD_SECONDS}', 'msg_362held')
    _sh(ctx, 'sleep 1')
    scopes = _command_scope_units(ctx)
    require(scopes, 'no command scope is running while the held command runs')
    for unit in scopes:
        description = _sh(ctx, f'systemctl --user show {unit} -p Description --value').strip()
        require(description == DESCRIPTION, f'command scope {unit} Description is {description!r}, not {DESCRIPTION!r}')
        require(SENTINEL not in unit, f'command scope name carries the sentinel: {unit}')
    _sh(ctx, f'sleep {HOLD_SECONDS}')
    require(not _journal_has(ctx, SENTINEL), 'the user journal carries the sentinel')

    _write_limits(ctx)
    try:
        # 4. Per-command limit: a 200 MiB child is killed by its scope's limit. The wrapper reports it on stderr,
        # forces a nonzero status, and the runtime stays active.
        text = _run_in_scope(ctx, session_id, 'python3 -c "x=bytearray(200*1024*1024)"; echo after-oom',
                             'msg_362oom', 'vmtest-362-oom.txt')
        require('killed by the kernel OOM killer at its own memory limit' in text,
                f'no own-limit OOM report from the shell: {text[-200:]!r}')
        require('after-oom' in text, 'the command did not run to its own end after the kill')
        require(user_unit_state(ctx, RUNTIME_SERVICE) == 'active', 'the runtime stopped after a per-command OOM')

        # 5. Aggregate: three 50 MiB commands at once exceed the 128 MiB slice limit; each is under its own 64 MiB limit,
        # so a failure can only come from the shared slice. The three run as one bash job list, through the wrapper.
        hold = 'import time; x=bytearray(50*1024*1024); time.sleep(3)'
        _sh(ctx, f'rm -f {GUEST_HOME}/vmtest-362-agg-*.rc')
        ctx.ssh.run('tester', ['env', f'AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}', 'bash', '-c',
                               f'for i in 1 2 3; do ( {SHELL} -c \'python3 -c "{hold}"\'; '
                               f'echo $? > {GUEST_HOME}/vmtest-362-agg-$i.rc ) & done; wait'],
                    timeout=120, check=False)
        rcs = _sh(ctx, f'cat {GUEST_HOME}/vmtest-362-agg-*.rc 2>/dev/null').split()
        require(len(rcs) == 3, f'expected three aggregate results, got {rcs}')
        require(any(r != '0' for r in rcs), f'no command failed under the aggregate limit: {rcs}')
        evidence['aggregate_exit_codes'] = rcs
    finally:
        _remove_limits(ctx)

    # 6. Cancellation as OpenCode sends it: SIGTERM to the process group of a held command. The command's own leader is
    # the PID the route started (setsid makes it a group leader), so the group is addressed by that PID and nothing
    # else is matched.
    _sh(ctx, f'rm -f {GUEST_HOME}/vmtest-362-cancel.pid')
    _session_shell(ctx, session_id, f'setsid sh -c "echo \\$\\$ > {GUEST_HOME}/vmtest-362-cancel.pid; sleep 600"',
                   'msg_362cancel')
    _sh(ctx, 'sleep 2')
    leader = _sh(ctx, f'cat {GUEST_HOME}/vmtest-362-cancel.pid 2>/dev/null').strip()
    require(leader.isdigit(), f'the cancellable command did not record its group leader: {leader!r}')
    require(_sh(ctx, f'kill -0 -- -{leader} 2>/dev/null && echo alive').strip() == 'alive',
            'the cancellable command is not running before the cancel')
    _sh(ctx, f'kill -TERM -- -{leader} 2>/dev/null; true')
    _sh(ctx, 'sleep 3')
    require(_sh(ctx, f'kill -0 -- -{leader} 2>/dev/null && echo alive').strip() != 'alive',
            'the cancellable command survived the group TERM')

    # 7. Runtime restart: a background descendant of a command dies with the unit; the unit returns with a new PID.
    _session_shell(ctx, session_id, f'sleep 600 & echo $! > {GUEST_HOME}/vmtest-362-restart.pid', 'msg_362restart')
    _sh(ctx, 'sleep 2')
    descendant = _sh(ctx, f'cat {GUEST_HOME}/vmtest-362-restart.pid 2>/dev/null').strip()
    require(descendant.isdigit(), f'the background descendant did not record its PID: {descendant!r}')
    restart = ctx.ssh.run('tester', ['systemctl', '--user', 'restart', RUNTIME_SERVICE], timeout=120, check=False)
    require(restart.returncode == 0, f'restart of {RUNTIME_SERVICE} failed: {restart.stderr[-200:]!r}')
    _sh(ctx, 'sleep 2')
    require(_sh(ctx, f'kill -0 {descendant} 2>/dev/null && echo alive').strip() != 'alive',
            'the background descendant survived the runtime restart')
    require(user_unit_state(ctx, RUNTIME_SERVICE) == 'active', 'the runtime did not return active after restart')
    pid_after = _sh(ctx, f'systemctl --user show {RUNTIME_SERVICE} -p MainPID --value').strip()
    require(pid_after not in ('', '0', pid_before), 'the restart did not change the runtime PID')
    evidence['runtime_pid_after'] = pid_after

    save(ctx, 'command-scope.json', json.dumps(evidence, indent=2, sort_keys=True) + '\n')
    return ('command scopes: membership, status and stdin, scope description, per-command OOM, aggregate slice, '
            'group cancellation, restart cleanup')
