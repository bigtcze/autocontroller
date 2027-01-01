#!/usr/bin/env python3
"""Scripted OMO agent for the offline E2E suite (two entry modes, one step engine).

Mode 1, scripted wrapper (default World): the real `ProjectWorker.run_wrapper` starts this file
in place of opencode-project-safe.py: `python3 <this file> run --auto [--agent X] --title T PROMPT`.

Mode 2, real wrapper (World(real_wrapper=True)): the real `opencode-project-safe.py` runs and
calls the fake OpenCode V2 CLI (tests/e2e_opencode.py), which calls `perform_step` below.

In both modes behaviour per session is scripted by the test in `<state>/e2e/script.json`
(keyed by project name). `perform_step` does the same thing for each step:

- applies the step's GitHub actions to the shared FakeGitHub as actor `agent`;
- runs the step's learning operations through the REAL `memory.cli()` (tests/e2e_memory_cli.py);
- optionally leaves a `starting` pending marker (scripted mode only);
- prints the step's output and returns the step's rc.

Every session appends one record to `<state>/e2e/invocations.jsonl`. It never talks to a real
model, network, gh or OpenCode server.
"""
import fcntl
import itertools
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))  # autonomy-controller imports release_policy/memory from the repo root

MEMORY_LAUNCHER = HERE / 'e2e_memory_cli.py'
MEMORY_TIMEOUT = 60
# Created by the real wrapper (tests/e2e_real_wrapper.py) when it enters wait() on its child; in the e2e folder.
CHILD_WAIT_SENTINEL = 'child-wait-entered'
ENV_KEYS = ('AUTONOMY_PHASE', 'AUTONOMY_PROJECT_NAME', 'AUTONOMY_PROJECT_ROOT')
QUOTA_RC = 78
UNMODELLED_RC = 97


def e2e_dir(controller_db: str) -> Path:
    # <state_home>/controller.db  ->  <state_home>/e2e  (the state home holds controller.db and e2e/)
    return Path(controller_db).resolve().parent / 'e2e'


def marker_project_dir(project: str) -> Path:
    """The harness folder for ``project``'s marker: <state_home>/projects/<project> (state home from AUTONOMY_CONTROLLER_DB)."""
    return Path(os.environ['AUTONOMY_CONTROLLER_DB']).resolve().parent / 'projects' / project


def read_marker_row(project: str) -> dict | None:
    """The pending marker of ``project`` from controller.db, read-only, closed before returning (None when absent)."""
    import storage  # test-only import: the e2e harness reads the same DB the wrapper writes
    store = storage.Store(Path(os.environ['AUTONOMY_CONTROLLER_DB']), readonly=True)
    try:
        return store.load_marker(project)
    finally:
        store.close()


def pop_step(folder: Path, project: str) -> dict | None:
    script = folder / 'script.json'
    with (folder / 'script.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = json.loads(script.read_text(encoding='utf-8'))
        steps = doc.get(project, [])
        if not steps:
            return None
        step = steps.pop(0)
        doc[project] = steps
        tmp = script.with_name('script.json.tmp')
        tmp.write_text(json.dumps(doc, sort_keys=True), encoding='utf-8')
        tmp.replace(script)
    return step


def log_invocation(folder: Path, record: dict):
    with (folder / 'invocations.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with (folder / 'invocations.jsonl').open('a', encoding='utf-8') as out:
            out.write(json.dumps(record, sort_keys=True) + '\n')


def clear_unstarted_quota(project: str) -> int:
    data = read_marker_row(project)
    if data is None:
        return 0
    if data.get('status') != 'starting' or data.get('session_id'):
        return 2
    import storage  # test-only: release the same row the wrapper would unlink
    store = storage.Store(Path(os.environ['AUTONOMY_CONTROLLER_DB']))
    try:
        with store.write() as tx:
            tx.release_marker(project)
    finally:
        store.close()
    return 0


def learning_grant_from_instructions(instructions: str) -> tuple[Path, str] | None:
    """Return (memory.py path, grant path, token) parsed from the controller's instruction text, or None.

    The controller writes `python3 <ROOT>/memory.py --grant <G> --token <T>` (memory.instruction), with each
    path shlex-quoted only when needed. Only the five shell words after the first `python3 ` are read, lazily,
    so later prose is never tokenised. Malformed text, including an unclosed quotation mark, returns None.
    """
    start = instructions.find('python3 ')
    if start < 0:
        return None
    lexer = shlex.shlex(instructions[start + len('python3 '):], posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ''  # a '#' in a path is not a comment
    try:
        words = list(itertools.islice(lexer, 5))
    except ValueError:  # an unclosed quotation mark
        return None
    if len(words) != 5 or words[1] != '--grant' or words[3] != '--token':
        return None
    script, _, grant, _, token = words
    return Path(script), grant, token


def memory_cli(script: Path, grant: str, token: str, action: str, arg, engram_socket: str) -> dict:
    """Run the REAL memory.cli() through the launcher; return the records shape the tests read."""
    argv = [sys.executable, str(MEMORY_LAUNCHER), '--grant', grant, '--token', token, action]
    if action == 'search':
        argv.append(str(arg))
        stdio = {'stdin': subprocess.DEVNULL}
    else:
        stdio = {'input': json.dumps(arg, ensure_ascii=False)}  # record/feedback: JSON on stdin
    # Build the launcher env explicitly: no ambient E2E_* leaks through, only the two values this
    # session's world sets. E2E_ENGRAM_BINARY is an E2E_ name too, so it is stripped here as well.
    env = {k: v for k, v in os.environ.items() if not k.startswith('E2E_')}
    env['E2E_ENGRAM_SOCKET'] = engram_socket
    env['E2E_MEMORY_ROOT'] = os.environ.get('E2E_MEMORY_ROOT', '')
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=MEMORY_TIMEOUT, env=env,
                          check=False, **stdio)
    if proc.returncode:
        return {'ok': False, 'error': (proc.stderr or proc.stdout).strip()}
    return {'ok': True, 'result': json.loads(proc.stdout)}


def run_memory_ops(pdir: Path, ops: list[dict]) -> list[dict]:
    """Execute learning operations for one session through the real memory.cli().

    The token and grant path come from the instruction text the controller injected into this
    session's environment. The memory.py path must be this repository's memory.py. Only
    E2E_ENGRAM_SOCKET (the private stand-in socket) and E2E_MEMORY_ROOT (read by the launcher)
    are test variables. A session with no grant gets a refusal record for each op.
    """
    instructions = os.environ.get('AUTOCONTROLLER_LEARNING_INSTRUCTIONS', '')
    parsed = learning_grant_from_instructions(instructions)
    if parsed is None:
        return [{'ok': False, 'error': 'no learning grant in this session'} for _ in ops]
    script, grant, token = parsed
    if script.resolve() != (HERE.parent / 'memory.py').resolve():
        raise RuntimeError(f'learning instruction names a foreign memory.py: {script}')
    engram_socket = os.environ.get('E2E_ENGRAM_SOCKET', '')
    if not engram_socket or engram_socket.startswith('/run/user/'):
        # Test-only variable: refuse rather than reach any production or unset socket.
        raise RuntimeError('E2E_ENGRAM_SOCKET must name the private stand-in socket')
    results = []
    first_returned = None
    for op in ops:
        arg = op['arg']
        if isinstance(arg, dict) and arg.get('id') == '$first_returned':
            arg = dict(arg, id=first_returned)  # resolved from this session's last search
        outcome = memory_cli(script, grant, token, op['action'], arg, engram_socket)
        if op['action'] == 'search' and outcome['ok'] and outcome['result']:
            first_returned = outcome['result'][0]['id']
        results.append(outcome)
    return results


def oracle_reviews_listing(folder: Path, project: str, kind: str, number: str) -> dict:
    """The `--oracle-reviews` answer for one project's task, from recorded review candidates only."""
    def read(doc):
        return list(doc.get('oracle_reviews', {}).get(project, {}).get(f'{kind}:{number}', []))
    candidates = _locked_store(folder, read)
    log_invocation(folder, {'kind': 'oracle_listing', 'project': project, 'task': f'{kind}:{number}',
                            'candidates': len(candidates)})
    return {'kind': kind, 'number': int(number), 'candidates': candidates}


def _locked_store(folder: Path, change):
    """Read/modify the scripted-GitHub-independent oracle record under the shared script lock."""
    with (folder / 'script.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = folder / 'script.json'
        doc = json.loads(path.read_text(encoding='utf-8'))
        result = change(doc)
        tmp = path.with_name('script.json.tmp')
        tmp.write_text(json.dumps(doc, sort_keys=True), encoding='utf-8')
        tmp.replace(path)
    return result


def record_oracle_review(folder: Path, project: str, kind: str, number: str, *, tree: str, session: str,
                        outcome: str) -> None:
    """Record a completed, succeeded, idle, inactive oracle candidate for the task (scripted only).

    `outcome` is explicit and required: 'approve' or 'changes' (the oracle's own ORACLE_REVIEW_OUTCOME line).
    There is no default-positive outcome.
    """
    if outcome not in ('approve', 'changes'):
        raise AssertionError(f"oracle_review outcome must be 'approve' or 'changes', got {outcome!r}")
    line = f'ORACLE_REVIEW_OUTCOME: {outcome} tree={tree}'

    def change(doc):
        bucket = doc.setdefault('oracle_reviews', {}).setdefault(project, {}).setdefault(f'{kind}:{number}', [])
        bucket.append({'root': f'ses_root_{session}', 'session': session, 'created': len(bucket) + 1,
                       'idle': len(bucket) + 2, 'outcome': 'succeeded', 'active': False,
                       'trees': [tree], 'snapshot_complete': True, 'final_finish': 'stop', 'oracle_only': True,
                       'outcome_lines': [line], 'last_line': line})
    _locked_store(folder, change)


def perform_step(folder: Path, pdir: Path, project: str, step: dict, title: str,
                 marker: str | None) -> int:
    """The single step engine shared by both modes. Returns the session rc."""
    from e2e_github import FakeGitHub, tree_of  # imported lazily: only needed when a step touches GitHub
    if step.get('actions') or step.get('outage_after') or step.get('oracle_review'):
        store = FakeGitHub(folder / 'github.json')
        for action in step.get('actions', []):
            store.run_gh(action['gh'], actor='agent')
        if step.get('oracle_review'):
            # Explicit per step: the oracle reviewed the PR head this step's actions left in place.
            # The task and PR are read from the store; no default-positive evidence is ever recorded.
            target = step['oracle_review']  # {'kind','number','repo','session','outcome'[, 'pr']}
            if target.get('outcome') not in ('approve', 'changes'):
                raise AssertionError("oracle_review needs an explicit outcome: 'approve' or 'changes'")
            if target.get('pr') is not None:
                head_sha = store.pr(target['repo'], int(target['pr']))['head']['sha']
            else:
                # Without a PR number: the head the step's own actions pushed or opened. It must be
                # named exactly once among the step's `--head-sha` arguments; anything else is a test bug.
                pushed = [a['gh'][a['gh'].index('--head-sha') + 1] for a in step.get('actions', [])
                          if '--head-sha' in a['gh']]
                if len(pushed) != 1:
                    raise AssertionError(f'oracle_review without pr needs exactly one --head-sha, got {len(pushed)}')
                head_sha = pushed[0]
            record_oracle_review(folder, project, target['kind'], str(target['number']),
                                 tree=tree_of(head_sha), session=target['session'],
                                 outcome=target['outcome'])
        if step.get('outage_after'):
            store.set_outage(True)  # GitHub goes down right after this session
    if step.get('memory'):
        results = run_memory_ops(pdir, step['memory'])
        log_invocation(folder, {'kind': 'memory', 'project': project, 'results': results})
    if step.get('dirty_file'):
        # Test-only (issue #49): leave an untracked file in the session's checkout.
        (Path.cwd() / str(step['dirty_file'])).write_text('left behind\n', encoding='utf-8')
    for argv in step.get('git', []):
        # Test-only (issue #256): the session changes the state of its own checkout (branch, HEAD, Git operation).
        subprocess.run(['git', *argv], cwd=Path.cwd(), check=True, timeout=60)
    if step.get('local_commit'):
        # Test-only (issue #49, B1): a commit made in the session's checkout after its actions, not pushed.
        subprocess.run(['git', '-c', 'user.email=e2e@example.invalid', '-c', 'user.name=e2e',
                        'commit', '-q', '--allow-empty', '-m', str(step['local_commit'])],
                       cwd=Path.cwd(), check=True, timeout=60)
    if step.get('marker') == 'starting':
        if marker is None:
            print('scripted marker is not available in real-wrapper mode', file=sys.stderr)
            return UNMODELLED_RC
        import storage  # test-only: the scripted wrapper's marker is the same controller.db row
        store = storage.Store(Path(os.environ['AUTONOMY_CONTROLLER_DB']))
        try:
            with store.write() as tx:
                tx.create_marker(marker, {'status': 'starting', 'title': title})
        finally:
            store.close()
    if step.get('decision_split') and step.get('output'):
        split_write_after_checkpoint(str(step['output']))
    elif step.get('decision_unterminated') and step.get('output'):
        # Test-only (issue #334, part c): the child's last output has no trailing newline before the wrapper's status line.
        sys.stdout.write(str(step['output']))
        sys.stdout.flush()
    elif step.get('output'):
        print(step['output'])
    return int(step.get('rc', 0))


def clear_api_fault(folder: Path, *, only_until_child_exit: bool = False) -> None:
    """Test-only (issue #334): clear the fake OpenCode API fault under the fake's own store lock. With
    ``only_until_child_exit``, clear it only when it was armed with until_child_exit. Imported lazily: the fake imports
    this module."""
    import e2e_opencode

    def change(doc):
        fault = doc.get('faults', {}).get('api')
        if fault and (fault.get('until_child_exit') or not only_until_child_exit):
            doc['faults'].pop('api', None)
    e2e_opencode._locked(folder, change)


def split_write_after_checkpoint(text: str) -> None:
    """Test-only (issue #334): write ``text`` and its newline as two writes, as an unbuffered `print` does
    (PYTHONUNBUFFERED=1). While the root lookup is failing (the test's gate fault), the wrapper cannot checkpoint, so the
    text is written before any checkpoint. This child then clears that gate and waits for the sentinel the wrapper
    creates on entering wait() on it: the wrapper reaches wait() only after its live lookup has succeeded and saved the
    checkpoint (and, on the unfixed wrapper, logged its line). The newline is written after that, so the order text ->
    checkpoint save -> live line -> newline is fixed, whatever the child's start delay. Bounded: a missing sentinel
    fails loudly."""
    controller_db = os.environ['AUTONOMY_CONTROLLER_DB']
    sys.stdout.write(text)
    sys.stdout.flush()
    clear_api_fault(e2e_dir(controller_db))
    sentinel = e2e_dir(controller_db) / CHILD_WAIT_SENTINEL
    deadline = time.monotonic() + 60.0
    while not sentinel.exists():
        if time.monotonic() > deadline:
            raise AssertionError('the wrapper never entered wait() on this child; decision_split cannot complete')
        time.sleep(0.01)
    sys.stdout.write('\n')
    sys.stdout.flush()


def run_session(argv: list[str]) -> int:
    """Scripted-wrapper mode: the controller started this file where the wrapper would run."""
    project = os.environ['AUTONOMY_PROJECT_NAME']
    folder = e2e_dir(os.environ['AUTONOMY_CONTROLLER_DB'])
    if argv[:1] == ['--observe-pending']:
        state = read_marker_row(project) or {}
        result = state.get('observe_pending', {
            'state': 'unstarted' if not state.get('session_id') else 'unresolved',
            'evidence': [], 'text': '', 'head_before': state.get('head_before'),
        })
        print(json.dumps(result, sort_keys=True))
        return 0
    if argv[:1] == ['--clear-unstarted']:
        rc = clear_unstarted_quota(project)
        log_invocation(folder, {'kind': 'clear_unstarted', 'project': os.environ.get('AUTONOMY_PROJECT_NAME'), 'rc': rc})
        return rc
    if argv[:1] == ['--interrupt-owned']:
        log_invocation(folder, {'kind': 'interrupt', 'project': os.environ.get('AUTONOMY_PROJECT_NAME')})
        return 0
    if argv[:1] == ['--oracle-reviews'] and len(argv) == 4:
        listing = oracle_reviews_listing(folder, os.environ['AUTONOMY_PROJECT_NAME'], argv[1], argv[2])
        print(json.dumps(listing, sort_keys=True))
        return 0
    if argv[:1] == ['--checkout-problem']:
        # Read-only (issue #258): the scripted checkout is never reported unsafe; the controller's ci check passes.
        print(json.dumps({'problem': None}, sort_keys=True))
        return 0
    if argv[:2] != ['run', '--auto']:
        print(f'unscripted wrapper form: {argv[:3]}', file=sys.stderr)
        return 4

    rest = argv[2:]
    agent_name = rest[rest.index('--agent') + 1] if '--agent' in rest else None
    title = rest[rest.index('--title') + 1] if '--title' in rest else ''
    prompt = rest[-1]
    project = os.environ['AUTONOMY_PROJECT_NAME']
    phase = os.environ.get('AUTONOMY_PHASE', 'code')
    log_invocation(folder, {
        'kind': 'session', 'project': project, 'phase': phase, 'agent': agent_name, 'title': title,
        'prompt': prompt, 'argv': argv,
        'env': {k: os.environ.get(k) for k in ENV_KEYS},
        'learning_instructions': bool(os.environ.get('AUTOCONTROLLER_LEARNING_INSTRUCTIONS')),
        'pid': os.getpid(), 'pgid': os.getpgid(0), 'at': time.time(),
    })
    step = pop_step(folder, project)
    if step is None:
        print(f'UNSCRIPTED AI SESSION for project {project} phase {phase}', file=sys.stderr)
        return 97
    return perform_step(folder, marker_project_dir(project), project, step, title, project)


if __name__ == '__main__':
    sys.exit(run_session(sys.argv[1:]))
