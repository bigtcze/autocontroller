"""Scenario step for issue #362: managed command scopes on real systemd (disposable VM only).

Runs after the fresh scenario's controller checks, with the runtime active. Most commands go through the pinned server's
model-free session shell route (`POST /api/session/:id/shell`), so they start from the managed server environment,
through managed-runtime-shell. The route returns only when the command has finished, and it returns 204 even when the
wrapper refuses to run the command, so every check reads evidence the command wrote to a file, never the POST status.
The stdin, own-limit and shared-pressure checks call the wrapper directly, as the unit's environment would, because they
need its real stderr and exit status. No model request is made. Checks, in order:

- membership: a command's cgroup is a command scope under autocontroller-commands.slice, outside the runtime cgroup;
- the held command's scope has the neutral Description; the sentinel is in neither the scope name nor the Description,
  nor in the user journal (not the server's stored session data or logs, which the step does not read);
- exit status and stdin pass through the wrapper;
- own-limit OOM: a 200 MiB child against a 64 MiB scope limit. The wrapper's stderr carries the own-limit line and the
  wrapper exits 137. A plain `kill -KILL` (exit 137, no kill evidence) keeps its status and prints no OOM line;
- shared pressure: five 30 MiB commands run at the same time under a 128 MiB slice limit. Each is far under its own
  64 MiB limit, and the five together exceed the slice limit. At least one exits 137; each such exit prints the
  shared-pressure line and never the own-limit line;
- cancellation, two checks. First the server's own route: `DELETE /api/shell/:id` removes a running session-route command
  and its whole process group. Second, a command that traps TERM and writes a marker is sent SIGTERM to its own process group, the way OpenCode
  signals a shell command's group. The trap runs, and no member of the group survives. The group must differ from the
  runtime's process group, so the signal cannot reach the server;
- runtime restart, stop and failure (the server killed): a background descendant of a command is gone after each, the
  runtime returns active, and the restart changes the PID. The controller Requires= the runtime, so a stop also stops
  the controller: the step starts both units again. After a stop or a kill of the server's main process the controller
  must be active.

The scope limits are the operator drop-ins documented in docs/RUNTIME.md. They are written for this step only and removed
afterwards. The step creates one session per run and leaves it; no later step lists sessions.
"""

from __future__ import annotations

import json
import re
import shlex

from .scenario import GUEST_HOME, INSTALL, RUNTIME_SERVICE, SERVICE, require, save, ssh_out, user_unit_state

SHELL = f"{INSTALL}/managed-runtime-shell"
LAUNCHER = f"{INSTALL}/managed_runtime.py"
SENTINEL = "vmtest-sentinel-362-7f3a9c"
SLICE = "autocontroller-commands.slice"
COMMAND_LIMIT = "64M"  # test values for the operator drop-ins in docs/RUNTIME.md, not product defaults
AGGREGATE_LIMIT = "128M"
DROPIN_DIR = f"{GUEST_HOME}/.config/systemd/user"
COMMAND_DROPIN = f"{DROPIN_DIR}/autocontroller-command-.scope.d/limits.conf"
SLICE_DROPIN = f"{DROPIN_DIR}/{SLICE}.d/limits.conf"
DESCRIPTION = "AutoController managed command"
OWN_OOM_LINE = "killed by the kernel OOM killer at its own memory limit"
SHARED_OOM_LINE = "killed by the kernel OOM killer under memory pressure from a parent slice or the host"
HOLD_SECONDS = 6  # the held command's lifetime; the step waits for it to end
AGGREGATE_HOLD_SECONDS = 4
# Job-budget worst case for this step (seconds at scale 1), read by tests/test_vm_harness.py. As in the other scenario
# steps, it counts the bounded waits (route and wrapper calls, polls, restart, fixed sleeps, journal read), each once at
# its own timeout, and not the short SSH probes between them.
_CALL_TIMEOUT = 60  # each route and wrapper call runs for seconds
_RESTART_TIMEOUT = 120
_GROUP_TRIES = 60  # 0.5 s apart
_GROUP_TIMEOUT = 60
_JOURNAL_TIMEOUT = 90
# Blocking calls at _CALL_TIMEOUT: new session, cgroup route, stdin wrapper, own-limit wrapper, plain-137 wrapper,
# aggregate wrappers, DELETE lookup (GET /api/shell), DELETE call, restart route. Background launches do not block.
# The stop case adds its wrapper call, stop and start; the failure case its wrapper call and kill.
_BLOCKING_CALLS = 14
_ACTIVE_TRIES = 30  # 1 s apart: Restart=on-failure with RestartSec=10
_ACTIVE_TIMEOUT = 40
_HELD_TRIES = 20  # 0.5 s apart: the held scope must appear within the 6 s hold
_HELD_TIMEOUT = 20
_SLEEPS = 3 + 3 + 3 * 2  # the DELETE and cancel 3 s starts, 2 s after each of restart, stop and failure
_POLLS = (
    _HELD_TIMEOUT + (HOLD_SECONDS + 30) + 2 * _GROUP_TIMEOUT + _ACTIVE_TIMEOUT
)  # held scope, held-command poll, DELETE and cancel polls
WAIT_SECONDS = _BLOCKING_CALLS * _CALL_TIMEOUT + _RESTART_TIMEOUT + _SLEEPS + _POLLS + _JOURNAL_TIMEOUT


def _sh(ctx, script: str, timeout: float = 60) -> str:
    return ctx.ssh.run("tester", ["sh", "-c", script], timeout=timeout, check=False).stdout.decode("utf-8", "replace")


def _launcher_argv(*args: str) -> str:
    """The launcher call as one shell string for the guest. Each argument is quoted once for the remote shell."""
    return shlex.join([LAUNCHER, *args])


def _route_post(ctx, session_id: str, message_id: str, command: str, timeout: float = _CALL_TIMEOUT) -> None:
    """POST one command to the session shell route. The route returns when the command has finished."""
    body = json.dumps({"id": message_id, "command": command})
    ssh_out(
        ctx,
        "tester",
        ["sh", "-c", _launcher_argv("api", "POST", f"/api/session/{session_id}/shell", "--data", body)],
        timeout=timeout,
    )


def _route_background(ctx, session_id: str, message_id: str, command: str, done_file: str) -> None:
    """Start the route POST on the guest without waiting for it, and touch `done_file` when it returns.

    Stdin and the output are detached, so the ssh session ends at once while the command runs.
    """
    body = json.dumps({"id": message_id, "command": command})
    inner = f"{_launcher_argv('api', 'POST', f'/api/session/{session_id}/shell', '--data', body)}; touch {done_file}"
    _sh(ctx, f"( {inner} ) </dev/null >/dev/null 2>&1 &")


def _new_session(ctx) -> str:
    body = json.dumps({"title": "vmtest-362"})
    raw = ssh_out(
        ctx,
        "tester",
        ["sh", "-c", _launcher_argv("api", "POST", "/api/session", "--data", body)],
        timeout=_CALL_TIMEOUT,
    )
    session_id = json.loads(raw).get("data", {}).get("id", "")
    require(re.fullmatch(r"ses_[A-Za-z0-9]+", session_id), f"no session id from the runtime: {raw[:200]!r}")
    return session_id


def _run_in_scope(ctx, session_id: str, command: str, message_id: str, out_name: str) -> str:
    """Run `command` through the route, with its output in a file under the tester home; return that file's text."""
    path = f"{GUEST_HOME}/{out_name}"
    _sh(ctx, f"rm -f {path}")
    _route_post(ctx, session_id, message_id, f"{{ {command}; }} > {path} 2>&1; echo done-{message_id} >> {path}")
    text = _sh(ctx, f"cat {path} 2>/dev/null")
    require(f"done-{message_id}" in text, f"{message_id}: the command wrote no completion marker to {path}")
    return text


def _journal_has(ctx, text: str) -> bool:
    out = ssh_out(
        ctx, "tester", ["journalctl", "--user", "--no-pager", "-n", "20000", "-o", "cat"], timeout=_JOURNAL_TIMEOUT
    )
    return text in out


def _write_limits(ctx) -> None:
    _sh(
        ctx,
        " && ".join(
            [
                f"mkdir -p {DROPIN_DIR}/autocontroller-command-.scope.d {DROPIN_DIR}/{SLICE}.d",
                f"printf '[Scope]\\nMemoryMax={COMMAND_LIMIT}\\nMemorySwapMax=0\\n' > {COMMAND_DROPIN}",
                f"printf '[Slice]\\nMemoryMax={AGGREGATE_LIMIT}\\nMemorySwapMax=0\\n' > {SLICE_DROPIN}",
                "systemctl --user daemon-reload",
            ]
        ),
    )


def _remove_limits(ctx) -> None:
    _sh(ctx, f"rm -f {COMMAND_DROPIN} {SLICE_DROPIN}; systemctl --user daemon-reload")


def _command_scope_units(ctx) -> list[str]:
    out = _sh(
        ctx,
        "systemctl --user list-units --type=scope --no-legend --plain \"autocontroller-command-*\" | awk '{print $1}'",
    )
    return [u for u in out.split() if u.startswith("autocontroller-command-")]


def _pgid_of(ctx, pid: str) -> str:
    """The process group of `pid`, read from /proc/PID/stat (field 5; no ps or pgrep, which the guest may lack)."""
    return _sh(ctx, f"awk '{{print $5}}' /proc/{pid}/stat 2>/dev/null").strip()


def _group_members(ctx, pgid: str) -> int:
    """Processes in process group `pgid`, counted from /proc (one SSH call)."""
    out = _sh(ctx, f"for d in /proc/[0-9]*; do awk -v g={pgid} '$5 == g' \"$d/stat\" 2>/dev/null; done | wc -l")
    return int(out.strip() or 0)


def _wait_group_empty(ctx, pgid: str, tries: int = _GROUP_TRIES) -> None:
    """Wait, in one remote loop, until process group `pgid` has no members, at 0.5 s per try."""
    _sh(
        ctx,
        f"i=0; while [ $i -lt {tries} ]; do "
        f"n=$(for d in /proc/[0-9]*; do awk -v g={pgid} '$5 == g' \"$d/stat\" 2>/dev/null; done | wc -l); "
        '[ "$n" -eq 0 ] && break; sleep 0.5; i=$((i + 1)); done',
        timeout=_GROUP_TIMEOUT,
    )


_DELETE_MARK = "vmtest-362-delete-marker"


def _delete_command(pgid_file: str) -> str:
    """A command for the DELETE check: it records its group and a background child, then waits. `_DELETE_MARK` is in its
    text so GET /api/shell can find it."""
    return f"awk '{{print $5}}' /proc/$$/stat > {pgid_file}; : {_DELETE_MARK}; sleep 600 & wait"


def _shell_id_for(ctx, marker: str) -> str:
    """The id of the running shell command whose text contains `marker` (GET /api/shell, one SSH call)."""
    raw = _sh(ctx, _launcher_argv("api", "GET", "/api/shell"))
    try:
        rows = json.loads(raw).get("data", [])
    except (ValueError, AttributeError):
        return ""
    matches = [r.get("id", "") for r in rows if marker in r.get("command", "")]
    return matches[0] if len(matches) == 1 else ""


def _cancel_command(pgid_file: str, mark_file: str) -> str:
    """The cancellable command: records its own process group, traps TERM to write a marker and exit, then waits."""
    return (
        f"awk '{{print $5}}' /proc/$$/stat > {pgid_file}; "
        f"trap 'echo term-received > {mark_file}; exit 0' TERM; "
        "sleep 600 & wait"
    )


def _pid_alive(ctx, pid: str) -> bool:
    """True while `pid` exists and is not a zombie."""
    state = _sh(ctx, f"awk '{{print $3}}' /proc/{pid}/stat 2>/dev/null").strip()
    return state not in ("", "Z")


def step_command_scopes(ctx) -> str:
    require(user_unit_state(ctx, RUNTIME_SERVICE) == "active", f"{RUNTIME_SERVICE} is not active before the checks")
    runtime_cgroup = _sh(ctx, f"systemctl --user show {RUNTIME_SERVICE} -p ControlGroup --value").strip()
    runtime_pid = _sh(ctx, f"systemctl --user show {RUNTIME_SERVICE} -p MainPID --value").strip()
    require(runtime_cgroup.startswith("/") and runtime_pid not in ("", "0"), "runtime cgroup or PID unavailable")
    runtime_pgid = _pgid_of(ctx, runtime_pid)
    evidence: dict = {"runtime_pid_before": runtime_pid, "runtime_pgid": runtime_pgid}
    session_id = _new_session(ctx)

    # 1. Membership: the command's cgroup is a command scope under the commands slice, outside the runtime cgroup.
    text = _run_in_scope(ctx, session_id, "cat /proc/self/cgroup", "msg_362cg", "vmtest-362-cgroup.txt")
    command_cgroup = text.split("::", 1)[-1].splitlines()[0].strip()
    require(
        f"/{SLICE}/autocontroller-command-" in command_cgroup and command_cgroup.endswith(".scope"),
        f"command cgroup {command_cgroup!r} is not a command scope under {SLICE}",
    )
    require(
        not command_cgroup.startswith(runtime_cgroup + "/"),
        f"the command cgroup {command_cgroup!r} is inside the runtime cgroup {runtime_cgroup!r}",
    )
    evidence["command_cgroup"] = command_cgroup

    # 2. Held command: its scope has the neutral Description, and the sentinel is in neither the name nor the Description.
    done = f"{GUEST_HOME}/vmtest-362-held.done"
    _sh(ctx, f"rm -f {done}")
    _route_background(ctx, session_id, "msg_362held", f"echo {SENTINEL} >/dev/null; sleep {HOLD_SECONDS}", done)
    # Poll for the held scope (at most _HELD_TRIES x 0.5 s) instead of a fixed wait; it must appear inside the hold.
    _sh(
        ctx,
        f"i=0; while [ $i -lt {_HELD_TRIES} ]; do "
        'n=$(systemctl --user list-units --type=scope --no-legend --plain "autocontroller-command-*" | wc -l); '
        '[ "$n" -gt 0 ] && break; sleep 0.5; i=$((i + 1)); done',
        timeout=_HELD_TIMEOUT,
    )
    scopes = _command_scope_units(ctx)
    require(scopes, "no command scope is running while the held command runs")
    for unit in scopes:
        description = _sh(ctx, f"systemctl --user show {unit} -p Description --value").strip()
        require(description == DESCRIPTION, f"command scope {unit} Description is {description!r}, not {DESCRIPTION!r}")
        require(SENTINEL not in unit, f"command scope name carries the sentinel: {unit}")
    _sh(ctx, f"while [ ! -e {done} ]; do sleep 0.5; done", timeout=HOLD_SECONDS + 30)
    require(not _journal_has(ctx, SENTINEL), "the user journal carries the sentinel")

    # 3. Exit status and stdin pass through the wrapper, called as the unit's environment calls it.
    proc = ctx.ssh.run(
        "tester",
        ["env", f"AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}", SHELL, "-c", 'read x; echo "$x|$PWD"; exit 42'],
        timeout=_CALL_TIMEOUT,
        check=False,
        stdin=b"piped\n",
    )
    require(proc.returncode == 42, f"exit status {proc.returncode}, expected 42")
    require(b"piped|" in proc.stdout, f"stdin did not reach the command: {proc.stdout[-120:]!r}")

    _write_limits(ctx)
    try:
        # 4. Own-limit OOM: a 200 MiB child against a 64 MiB scope limit. Real stderr and exit status of the wrapper.
        oom = ctx.ssh.run(
            "tester",
            [
                "env",
                f"AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}",
                SHELL,
                "-c",
                'python3 -c "x=bytearray(200*1024*1024)"; echo after-oom',
            ],
            timeout=_CALL_TIMEOUT,
            check=False,
        )
        require(oom.returncode == 137, f"own-limit OOM: wrapper exit {oom.returncode}, expected 137")
        require(b"after-oom" in oom.stdout, "the command did not run to its own end after the kill")
        require(OWN_OOM_LINE.encode() in oom.stderr, f"no own-limit OOM line on stderr: {oom.stderr[-200:]!r}")
        require(SHARED_OOM_LINE.encode() not in oom.stderr, "own-limit kill was reported as shared pressure")
        require(user_unit_state(ctx, RUNTIME_SERVICE) == "active", "the runtime stopped after a per-command OOM")

        # 4b. A plain exit 137 with no kill evidence keeps its status and prints no OOM line.
        plain = ctx.ssh.run(
            "tester",
            ["env", f"AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}", SHELL, "-c", "kill -KILL $$"],
            timeout=_CALL_TIMEOUT,
            check=False,
        )
        require(plain.returncode == 137, f"plain 137: wrapper exit {plain.returncode}, expected 137")
        require(b"OOM killer" not in plain.stderr, f"plain 137 printed an OOM line: {plain.stderr[-200:]!r}")

        # 5. Shared pressure: five 30 MiB commands run at once. Each is far under its own 64 MiB limit; together they
        # are 150 MiB, above the 128 MiB slice limit. Their own output is read back; each exit 137 must carry the
        # shared-pressure line and never the own-limit line.
        hold = f"import time; x=bytearray(30*1024*1024); time.sleep({AGGREGATE_HOLD_SECONDS})"
        inner = f"{SHELL} -c {shlex.quote('python3 -c ' + shlex.quote(hold))}"
        _sh(ctx, f"rm -f {GUEST_HOME}/vmtest-362-agg-*.out")
        ctx.ssh.run(
            "tester",
            [
                "env",
                f"AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}",
                "sh",
                "-c",
                f"for i in 1 2 3 4 5; do ( {inner} > {GUEST_HOME}/vmtest-362-agg-$i.out 2>&1; "
                f'echo "rc=$?" >> {GUEST_HOME}/vmtest-362-agg-$i.out ) & done; wait',
            ],
            timeout=_CALL_TIMEOUT,
            check=False,
        )
        outs = [_sh(ctx, f"cat {GUEST_HOME}/vmtest-362-agg-{i}.out 2>/dev/null") for i in range(1, 6)]
        require(all("rc=" in o for o in outs), f"an aggregate command did not finish: {[o[-120:] for o in outs]}")
        rcs = [re.search(r"rc=(\d+)", o).group(1) for o in outs]
        require(any(rc == "137" for rc in rcs), f"no command failed under the shared limit: {rcs}")
        for rc, o in zip(rcs, outs, strict=True):
            if rc == "137":
                require(SHARED_OOM_LINE in o, f"a shared-pressure kill printed no shared-pressure line: {o[-200:]!r}")
                require(OWN_OOM_LINE not in o, f"a shared-pressure kill was reported as its own limit: {o[-200:]!r}")
        evidence["aggregate_exit_codes"] = rcs
    finally:
        _remove_limits(ctx)

    # 6a. Cancellation through the server's own route: DELETE /api/shell/:id removes a session-route command and its whole
    # process group (probed on the pinned server, scoped and unscoped alike). It sends no catchable TERM, so the trap
    # check (6b) is a separate check. The shell id is found in GET /api/shell by the command text.
    _route_background(ctx, session_id, "msg_362delete", _delete_command(f"{GUEST_HOME}/vmtest-362-delete.pgid"), done)
    _sh(ctx, "sleep 3")
    del_pgid = _sh(ctx, f"cat {GUEST_HOME}/vmtest-362-delete.pgid 2>/dev/null").strip()
    require(
        del_pgid.isdigit() and del_pgid != runtime_pgid, f"the delete-cancel command group is not usable: {del_pgid!r}"
    )
    shell_id = _shell_id_for(ctx, _DELETE_MARK)
    require(shell_id.startswith("sh_"), f"the running command is not in GET /api/shell: {shell_id!r}")
    _sh(ctx, f"{_launcher_argv('api', 'DELETE', f'/api/shell/{shell_id}')} >/dev/null 2>&1")
    _wait_group_empty(ctx, del_pgid)
    require(_group_members(ctx, del_pgid) == 0, f"DELETE left process group {del_pgid} running")
    evidence["delete_cancel_group"] = del_pgid

    # 6b. Signal the group, the way a process-group cancel reaches a TERM-trapping command: the trap runs and writes the
    # marker. The command records its own group, traps TERM, and then exits. The group must not be the runtime's.
    done = f"{GUEST_HOME}/vmtest-362-cancel.end"
    pgid_file = f"{GUEST_HOME}/vmtest-362-cancel.pgid"
    mark_file = f"{GUEST_HOME}/vmtest-362-cancel.mark"
    _sh(ctx, f"rm -f {pgid_file} {mark_file} {done}")
    _route_background(ctx, session_id, "msg_362cancel", _cancel_command(pgid_file, mark_file), done)
    _sh(ctx, "sleep 3")
    pgid = _sh(ctx, f"cat {pgid_file} 2>/dev/null").strip()
    require(pgid.isdigit(), f"the cancellable command did not record its process group: {pgid!r}")
    require(
        pgid != runtime_pgid,
        f"the cancellable command shares the runtime process group {pgid}; the group signal would hit the server",
    )
    require(_group_members(ctx, pgid) > 0, "the cancellable command is not running before the cancel")
    _sh(ctx, f"kill -s TERM -- -{pgid}")
    # The trap exits the command with `exit 0`, so the route's trailing `touch` is not reached on this path. The group
    # emptying is the end condition.
    _wait_group_empty(ctx, pgid)
    mark = _sh(ctx, f"cat {mark_file} 2>/dev/null").strip()
    require(mark == "term-received", f"the command did not receive and handle TERM: {mark!r}")
    require(_group_members(ctx, pgid) == 0, f"process group {pgid} still has members after the cancel")
    evidence["cancel_group"] = pgid

    # 7. Runtime restart: a background descendant of a command dies with the unit; the unit returns with a new PID.
    _route_post(
        ctx,
        session_id,
        "msg_362restart",
        f"sleep 600 </dev/null >/dev/null 2>&1 & echo $! > {GUEST_HOME}/vmtest-362-restart.pid",
    )
    descendant = _sh(ctx, f"cat {GUEST_HOME}/vmtest-362-restart.pid 2>/dev/null").strip()
    require(descendant.isdigit(), f"the background descendant did not record its PID: {descendant!r}")
    require(_pid_alive(ctx, descendant), "the background descendant is not running before the restart")
    restart = ctx.ssh.run(
        "tester", ["systemctl", "--user", "restart", RUNTIME_SERVICE], timeout=_RESTART_TIMEOUT, check=False
    )
    require(restart.returncode == 0, f"restart of {RUNTIME_SERVICE} failed: {restart.stderr[-200:]!r}")
    _sh(ctx, "sleep 2")
    require(not _pid_alive(ctx, descendant), "the background descendant survived the runtime restart")
    require(user_unit_state(ctx, RUNTIME_SERVICE) == "active", "the runtime did not return active after restart")
    pid_after = _sh(ctx, f"systemctl --user show {RUNTIME_SERVICE} -p MainPID --value").strip()
    require(pid_after not in ("", "0", runtime_pid), "the restart did not change the runtime PID")
    evidence["runtime_pid_after"] = pid_after

    # 8. A plain stop and a killed server end a background descendant too.
    for action in ("stop", "failure"):
        pid_file = f"{GUEST_HOME}/vmtest-362-{action}.pid"
        ssh_out(
            ctx,
            "tester",
            [
                "env",
                f"AUTOCONTROLLER_COMMAND_OWNER={RUNTIME_SERVICE}",
                SHELL,
                "-c",
                f"sleep 600 </dev/null >/dev/null 2>&1 & echo $! > {pid_file}",
            ],
            timeout=_CALL_TIMEOUT,
        )
        descendant = _sh(ctx, f"cat {pid_file} 2>/dev/null").strip()
        require(descendant.isdigit() and _pid_alive(ctx, descendant), f"{action}: no running background descendant")
        # --kill-whom=main: the default (all) also signals the auxiliary processes, which systemd 255
        # (ubuntu-24.04) rejects.
        verb = ["stop"] if action == "stop" else ["kill", "--kill-whom=main", "--signal=KILL"]
        ssh_out(ctx, "tester", ["systemctl", "--user", *verb, RUNTIME_SERVICE], timeout=_CALL_TIMEOUT)
        _sh(ctx, "sleep 2")
        require(not _pid_alive(ctx, descendant), f"{action}: the background descendant survived")
        if action == "stop":
            # The stop also stopped the controller (Requires=); starting the runtime alone does not bring it back.
            ssh_out(ctx, "tester", ["systemctl", "--user", "start", RUNTIME_SERVICE, SERVICE], timeout=_CALL_TIMEOUT)
        else:
            # Wait for the runtime's own restart (Restart=on-failure, RestartSec=10) and for the controller that
            # Requires= it to be active again. Two separate is-active calls: one call with two units passes if either is.
            _sh(
                ctx,
                f"i=0; while [ $i -lt {_ACTIVE_TRIES} ]; do "
                f"systemctl --user is-active --quiet {RUNTIME_SERVICE} && "
                f"systemctl --user is-active --quiet {SERVICE} && break; sleep 1; i=$((i + 1)); done",
                timeout=_ACTIVE_TIMEOUT,
            )
        require(user_unit_state(ctx, RUNTIME_SERVICE) == "active", f"{action}: the runtime did not return active")
        require(user_unit_state(ctx, SERVICE) == "active", f"{action}: the controller did not return active")

    save(ctx, "command-scope.json", json.dumps(evidence, indent=2, sort_keys=True) + "\n")
    return (
        "command scopes: membership, status and stdin, scope description, own-limit and plain 137, shared-pressure "
        "line, group cancellation, stop, restart and failure cleanup"
    )
