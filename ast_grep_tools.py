#!/usr/bin/env python3
"""Read-only structural code search with the pinned ast-grep binary (issue #141, slice 1).

A stdio MCP server that the managed OpenCode loads as the `ast_grep` server (`mcp.ast_grep`, `codemode` false),
so the model sees `ast_grep_search`. Each call runs one `ast-grep run` search (never rewrite, update or an
interactive mode) in the caller's project directory, with stdin on /dev/null, no `--follow`, and bounds on
wall-clock time, matches and bytes. Paths must be project-relative and must resolve inside the project.
Protocol handling and the managed API client are shared through managed_mcp.py. Stdlib only.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

import managed_mcp as mm
import managed_runtime as mr

SERVER_NAME = 'autocontroller-ast-grep'
TOOL_NAME = 'search'
ARGUMENT_KEYS = frozenset({'pattern', 'lang', 'paths'})
TIMEOUT_SECONDS = 30
KILL_WAIT_SECONDS = 5
PATTERN_WARNING = 'Pattern contains an ERROR node'
THREADS = 2
MAX_MATCHES = 200
MAX_STDOUT_BYTES = 8 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_LINE_CHARS = 300
MAX_PATTERN_CHARS = 4000
MAX_PATHS = 50



def _caller(meta):
    caller_id = meta.get(mm.CALLER_META) if isinstance(meta, dict) else None
    if not isinstance(caller_id, str) or not mm.SESSION_ID_RE.fullmatch(caller_id):
        raise mm.Refused('the request carries no calling session identity')
    return caller_id


def _arguments(arguments):
    """(pattern, lang, paths) after strict shape checks; paths are not resolved here."""
    if not isinstance(arguments, dict) or not set(arguments) <= ARGUMENT_KEYS:
        raise mm.Refused('arguments must be an object with pattern, lang and optional paths')
    pattern, lang = arguments.get('pattern'), arguments.get('lang')
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > MAX_PATTERN_CHARS or '\x00' in pattern:
        raise mm.Refused('pattern must be a non-empty string')
    if not isinstance(lang, str) or not lang.strip() or '\x00' in lang:
        raise mm.Refused('lang must be a non-empty string, for example python or javascript')
    paths = arguments.get('paths', [])
    if not isinstance(paths, list) or len(paths) > MAX_PATHS \
            or not all(isinstance(p, str) and p and '\x00' not in p for p in paths):
        raise mm.Refused(f'paths must be a list of up to {MAX_PATHS} non-empty project-relative strings')
    return pattern, lang, paths


def _project_dir(caller_id):
    session = mm._session(caller_id)
    if session is None:
        raise mm.Refused('the calling session was not found')
    directory = mm._directory(session)
    if directory is None or not os.path.isdir(directory):
        raise mm.RuntimeFault('the calling session has no project directory')
    return directory


def _resolve_paths(project, paths):
    """Project-relative paths that exist and resolve inside the project (symlinks included)."""
    root = os.path.realpath(project)
    for raw in paths:
        if os.path.isabs(raw) or raw.startswith('\\') or '..' in re.split(r'[\\/]', raw):
            raise mm.Refused(f'path must be project-relative with no ".." or absolute prefix: {raw}')
        target = os.path.realpath(os.path.join(root, raw))
        if target != root and not target.startswith(root + os.sep):
            raise mm.Refused(f'path resolves outside the project: {raw}')
        if not os.path.exists(target):
            raise mm.Refused(f'path does not exist in the project: {raw}')
    return paths


def _binary():
    try:
        return mr.binary('ast-grep', mr.ROOT, verify=True)
    except mr.ManagedRuntimeError as exc:
        raise mm.RuntimeFault(f'{exc}; run `python3 managed_runtime.py runtime install`') from exc


def _argv(binary, pattern, lang, paths):
    argv = [str(binary), 'run', f'--pattern={pattern}', f'--lang={lang}', '--json=stream', '--color=never',
            f'--threads={THREADS}', '--custom-languages=ignore']
    if paths:
        argv += ['--', *paths]
    return argv


def _run(argv, cwd):
    """(matches, truncated) from one bounded ast-grep run; raises RuntimeFault for every failure."""
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
        except OSError as exc:
            raise mm.RuntimeFault(f'cannot start ast-grep: {exc}') from exc
        expired = threading.Event()

        def expire():
            expired.set()
            proc.kill()

        timer = threading.Timer(TIMEOUT_SECONDS, expire)
        timer.start()
        started = time.monotonic()
        records, stdout_bytes, capped, early = [], 0, False, False
        try:
            while True:
                raw = proc.stdout.readline(MAX_STDOUT_BYTES - stdout_bytes + 1)
                if not raw:
                    break  # EOF: the child may still be exiting normally; its matches are kept (see below)
                stdout_bytes += len(raw)
                if stdout_bytes > MAX_STDOUT_BYTES:
                    capped = early = True
                    break
                try:
                    records.append(json.loads(raw))
                except ValueError as exc:
                    if expired.is_set():
                        break
                    early = True
                    raise mm.RuntimeFault('ast-grep produced output that is not JSON') from exc
                if len(records) > MAX_MATCHES:
                    capped = early = True
                    break
        finally:
            # Deliberate early exits (cap, bad JSON) stop the child now. After EOF, wait for a normal exit within
            # the run's overall budget and kill only if that budget runs out (the timer also kills on expiry).
            if early and proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            remaining = max(0.0, TIMEOUT_SECONDS - (time.monotonic() - started))
            try:
                code = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    code = proc.wait(timeout=KILL_WAIT_SECONDS)
                except subprocess.TimeoutExpired as exc:
                    raise mm.RuntimeFault('ast-grep did not exit after it was killed') from exc
            finally:
                timer.cancel()
        if expired.is_set():
            raise mm.RuntimeFault(f'ast-grep timed out after {TIMEOUT_SECONDS} s; narrow the paths or the pattern')
        err.seek(0)
        stderr = err.read(MAX_STDERR_BYTES).decode('utf-8', 'replace')
    if capped:
        return records[:MAX_MATCHES], len(records) > MAX_MATCHES or stdout_bytes > MAX_STDOUT_BYTES, None
    # An invalid pattern parses with an ERROR node: ast-grep warns and matches nothing (exit 0 or 1).
    # Other warnings (for example a project sgconfig.yml custom-languages notice) are harmless and ignored.
    warning = next((line.strip() for line in stderr.splitlines() if PATTERN_WARNING in line), None)
    if warning is not None:
        if not records:
            raise mm.RuntimeFault(f'invalid pattern: {warning}')
        return records, False, warning
    if code == 0:
        return records, False, None
    # Exit 1 is "no matches" (any matches already printed are kept) unless ast-grep also reports an error,
    # for example an unreadable path.
    if code == 1 and not any(line.startswith('ERROR') for line in stderr.splitlines()):
        return records, False, None
    detail = stderr.strip()[:MAX_LINE_CHARS * 4] or 'no error output'
    raise mm.RuntimeFault(f'ast-grep failed (exit {code}): {detail}')


def _format(records, truncated, warning):
    lines, files = [], set()
    for record in records:
        try:
            file = record['file']
            line = record['range']['start']['line'] + 1
            text = record['lines'].split('\n', 1)[0].strip()
        except (KeyError, TypeError, IndexError) as exc:
            raise mm.RuntimeFault('ast-grep produced an unexpected match record') from exc
        files.add(file)
        lines.append(f'{file}:{line}: {text[:MAX_LINE_CHARS]}')
    count = len(records)
    if count == 0:
        summary = 'no matches'
    else:
        summary = f'{count} match{"" if count == 1 else "es"} in {len(files)} file{"" if len(files) == 1 else "s"}'
    if truncated:
        summary += f'; truncated at {MAX_MATCHES} matches or {MAX_STDOUT_BYTES} bytes of output'
    if warning:
        summary += f'\n{warning}'
    return '\n'.join([*lines, summary])


def _call(params):
    try:
        caller_id = _caller(params.get('_meta'))
        pattern, lang, paths = _arguments(params.get('arguments'))
        project = _project_dir(caller_id)
        resolved = _resolve_paths(project, paths)
        records, truncated, warning = _run(_argv(_binary(), pattern, lang, resolved), project)
        text = _format(records, truncated, warning)
    except mm.Refused as exc:
        return mm._text(f'refused: {exc}', error=True)
    except mm.RuntimeFault as exc:
        return mm._text(f'runtime error: {exc}', error=True)
    except Exception as exc:  # fail closed: a bug is a tool error, never a search result
        return mm._text(f'runtime error: internal {type(exc).__name__}', error=True)
    return mm._text(text, error=False)


TOOLS = [
    {'name': TOOL_NAME,
     'description': 'Structural code search with ast-grep. Finds code by syntax: the pattern is code with '
                    '$NAME for one node and $$$NAME for several. Read-only. Give the language (for example python, '
                    'javascript, rust) and optional project-relative paths. Returns file:line matches.',
     'inputSchema': {'type': 'object',
                     'properties': {'pattern': {'type': 'string'}, 'lang': {'type': 'string'},
                                    'paths': {'type': 'array', 'items': {'type': 'string'}}},
                     'required': ['pattern', 'lang'], 'additionalProperties': False}},
]


def respond(message):
    """The JSON-RPC response to one message for this server (managed_mcp's protocol layer, this tool list)."""
    return mm.handle(message, tools=TOOLS, call=_call, server_name=SERVER_NAME)


def main() -> int:
    mm.serve(sys.stdin, sys.stdout, respond=respond)
    return 0


if __name__ == '__main__':
    sys.exit(main())
