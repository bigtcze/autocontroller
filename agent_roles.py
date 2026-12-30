"""The controller's contract for the five agent roles (issue #346).

The agents themselves (prompts, permissions, tools) come from the pinned oh-my-opencode-slim (OMO) plugin, not from
this module. This module keeps only what the controller still needs:

- the role names and the unassigned-role rule (a role with no model and no managed default cannot start work);
- the controller's role-level texts, written by the launcher as OMO append prompts (APPEND_PROMPTS);
- the oracle outcome contract that controller_protocol.py and controller_gates.py parse;
- the bounded live verifier that checks each role resolves with the stored model and variant.

Models and reasoning variants are never hardcoded: they come from the controller database (storage.role_models).
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

ROLES = ('orchestrator', 'fixer', 'oracle', 'designer', 'explorer')
# OMO's primary agent is the orchestrator; the four specialists are subagents.
MODES = {'orchestrator': 'primary', 'fixer': 'subagent', 'oracle': 'subagent', 'designer': 'subagent',
         'explorer': 'subagent'}

# Live check (issue #346 correction C): OpenCode does not load the repository AGENTS.md into the orchestrator or any
# subagent session, so every role must read it itself.
AGENTS_RULE = (
    'Before acting, read the repository root AGENTS.md and any contract it references that bears on your task. '
    'Project instructions are not loaded for you automatically. '
    'Never send secrets, credentials or private source code to a research tool, including the public Grep.app code search.'
)

# The shared-host rule (issue #346 correction C): the orchestrator passes it on to every subagent, and the fixer, which
# runs the checks, follows it itself. Not in the work prompt: the orchestrator's append carries it once.
SHARED_HOST_RULE = (
    'The shared-host rules apply to all roles: do not deliberately saturate shared host CPU, memory or disk I/O for '
    'diagnostics or tests (simulate faults and delays deterministically instead), and create ad-hoc temporary files, '
    'directories and scripts with `mktemp`, never a globally named helper.'
)

# Only for roles with a shell tool (live tool lists: orchestrator, fixer, designer).
SHELL_RULE = (
    'A `timeout` on a `background: true` shell command is ignored: stop long-lived processes explicitly, or bound them '
    'with coreutils `timeout` inside the command.'
)

# The final-review output contract (issue #171). controller_protocol.py's OUTCOME_LINE regex matches exactly the line it
# names. It is appended to the oracle, and every final-review brief carries it verbatim. It overrides any other verdict
# format a delegator requests.
ORACLE_OUTCOME_CONTRACT = (
    'Final-review output contract (it overrides any other verdict format a delegator requests): '
    'a final review ends with exactly one outcome line, and it must be the final nonempty line of your final message: '
    '`ORACLE_REVIEW_OUTCOME: approve tree=<T>` or `ORACLE_REVIEW_OUTCOME: changes tree=<T>`. '
    '<T> is the 40-character lowercase hex Git tree SHA printed by `git rev-parse HEAD^{tree}` in the reviewed checkout, '
    'never a commit SHA. A consultation, an interrupted review or a partial review emits no outcome line. '
    'Write no other verdict line or token.'
)

# Test-failure diagnostics (issue #344), only where OMO's own prompts are silent. OMO already requires exact commands,
# exit statuses and inspecting failures before repairs; this adds the rest.
TEST_DIAGNOSTICS = (
    'Test diagnostics: reuse captured output from a saved log instead of rerunning a check; isolate the smallest failing '
    'test and iterate there; rerun a check only for a changed input, invalid evidence or a transient failure, and say why. '
    'Never drop a required check or the independent review.'
)

# The controller's role-level text, written as OMO's `<role>_append.md` (the append is added after OMO's own prompt).
# Only requirements OMO does not state, or where a controller rule must win. Nothing here restates OMO's role or workflow.
APPEND_PROMPTS = {
    'orchestrator': (
        'Controller rules (they override OMO defaults where they differ): '
        'final independent review is an `oracle` session started fresh after the last commit; its brief carries the '
        'outcome contract verbatim: ' + ORACLE_OUTCOME_CONTRACT + ' '
        'Oracle decides review scope; you never write a review verdict yourself. ' + SHARED_HOST_RULE + ' '
        'Include the shared-host rule explicitly in every subagent assignment, including retries and reviews. '
        + TEST_DIAGNOSTICS + ' ' + AGENTS_RULE + ' ' + SHELL_RULE
    ),
    'fixer': (
        'Controller rules: implement only the assigned scope and its relevant tests. ' + SHARED_HOST_RULE + ' '
        + TEST_DIAGNOSTICS + ' '
        + AGENTS_RULE + ' ' + SHELL_RULE
    ),
    'oracle': (
        'Controller rules: you are read-only; you have no edit or shell tool, so inspect with read, glob, grep and '
        'ast_grep_search only. ' + AGENTS_RULE + ' ' + ORACLE_OUTCOME_CONTRACT
    ),
    'designer': (
        'Controller rules: UI/UX work only (layout, styling, hierarchy, responsive behavior, animation, component feel). '
        + SHARED_HOST_RULE + ' ' + AGENTS_RULE + ' ' + SHELL_RULE
    ),
    'explorer': (
        'Controller rules: you are read-only and have no edit or shell tool; report findings with file and line evidence. '
        'Send only generic code patterns or public identifiers to the Grep.app search, never secrets, credentials, private '
        'source code or private repository names. ' + AGENTS_RULE
    ),
}

# Hook for the verifier: how each role's live answer is compared. A role without a stored model is not checked for a
# model or variant: OMO applies its own inheritance (see docs/RUNTIME.md), and the runtime default applies.
_MODEL_RE = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+')
_VARIANT_RE = re.compile(r'[A-Za-z0-9_.-]{1,32}')


def unassigned_roles(role_models: dict, managed_doc: dict) -> list[str]:
    """The roles that have no model: the ones a session would start without one.

    A non-empty top-level `model` in the managed config is the default a role falls back to, so nothing is unassigned.
    Otherwise a role is assigned only by a row with a model. Pure: the caller reads both sources.
    """
    default = managed_doc.get('model')
    if isinstance(default, str) and default.strip():
        return []
    return [role for role in ROLES if not (role_models.get(role) or {}).get('model')]


def expected_roles(role_models: dict, default_model: str | None = None) -> dict:
    """What each role must resolve to: mode, the append text, and its model and variant.

    A row with a model expects that model and its stored variant (none when the row has no variant, so an inherited
    variant is a mismatch). A role with no model row expects the managed default model (`default_model`, the managed
    config's top-level `model`) and no variant, which is what the generated config writes for it (omo_config.py).
    With no default and no row the role expects no model: it is unassigned, and unassigned_roles reports it.
    Invalid stored values raise ValueError (storage refuses them first).
    """
    expected: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        want: dict[str, Any] = {'mode': MODES[role], 'append': APPEND_PROMPTS[role]}
        row = role_models.get(role) or {}
        model = row.get('model')
        if model is not None:
            if not _MODEL_RE.fullmatch(model):
                raise ValueError(f'invalid model for {role}: {model!r}')
            variant = row.get('variant')
            if variant is not None and not _VARIANT_RE.fullmatch(variant):
                raise ValueError(f'invalid variant for {role}: {variant!r}')
            want['model'] = model
            want['variant'] = variant
        elif default_model is not None:
            if not _MODEL_RE.fullmatch(default_model):
                raise ValueError(f'invalid managed default model: {default_model!r}')
            want['model'] = default_model
            want['variant'] = None
        expected[role] = want
    return expected


def role_mismatches(role: str, got: Any, want: dict) -> list[str]:
    """Differences between one `/api/agent/<role>` payload (`got`, None when absent) and what the role must be."""
    if not isinstance(got, dict):
        return [f'{role}: not resolved on the server']
    problems = []
    if got.get('mode') != want['mode']:
        problems.append(f'{role}: mode {got.get("mode")!r} != {want["mode"]!r}')
    if 'model' in want:
        model = got.get('model') or {}
        provider, _, model_id = want['model'].partition('/')
        if (model.get('providerID'), model.get('id')) != (provider, model_id):
            problems.append(f'{role}: model {model.get("providerID")}/{model.get("id")} != {want["model"]}')
        if model.get('variant') != want.get('variant'):
            problems.append(f'{role}: variant {model.get("variant")!r} != {want.get("variant")!r}')
    system = got.get('system')
    if not isinstance(system, str) or want['append'] not in system:
        problems.append(f'{role}: the controller append text is not in the effective system prompt')
    return problems


# OpenCode 2.5.1 loads a location's agents lazily: a read can return AgentNotFound (404, `read` gives None)
# or an empty list until the location is ready. Such a cold answer is retried every READY_POLL_SECONDS until
# READY_DEADLINE_SECONDS after the verifier starts, then reported as a mismatch (fail closed). A present but
# wrong value is NOT cold and fails at once. Measured on the pinned binary: see docs/RUNTIME.md.
READY_POLL_SECONDS = 0.5
READY_DEADLINE_SECONDS = 10.0


def poll_ready(read: Callable[[str], Any], path: str, check: Callable[[Any], list[str]], *,
               sleep: Callable[[float], object] = time.sleep, clock: Callable[[], float] = time.monotonic,
               deadline: float | None = None) -> list[str]:
    """`check(got)` mismatches for one `read(path)`, polling only while the answer is cold (None, i.e. 404/empty).

    `check` is called on every present answer, so a wrong value returns its mismatches immediately.
    `deadline` is an absolute `clock()` value; once it passes, the last cold answer's mismatches are returned.
    """
    while True:
        got = read(path)
        found = check(got)
        if got is not None or not found or deadline is None or clock() >= deadline:
            return found
        sleep(READY_POLL_SECONDS)


def verify_agents(read: Callable[[str], Any], location_query: str, expected: dict, *,
                  sleep: Callable[[float], object] = time.sleep, clock: Callable[[], float] = time.monotonic) -> list[str]:
    """Mismatches between the live server's five roles at one location and `expected` (from expected_roles).

    `read(path)` returns the parsed `data` of an OpenCode API GET, or None when the server answers 404 or empty.
    `location_query` is `?location[directory]=<url-encoded project dir>`, so every read targets the location
    the wrapper's sessions use. Each role is polled until it matches or the shared deadline passes (see above).
    Returns [] when every role matches.
    """
    deadline = clock() + READY_DEADLINE_SECONDS
    problems: list[str] = []
    for role in ROLES:
        path = f'/api/agent/{role}{location_query}'
        want = expected[role]
        check = (lambda got, role=role, want=want: role_mismatches(role, got, want))
        problems.extend(poll_ready(read, path, check, sleep=sleep, clock=clock, deadline=deadline))
    return problems
