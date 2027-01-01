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

# The shared-host rule (issue #346 correction C): each role that can run or diagnose checks carries it in its own append
# (orchestrator, fixer, designer, oracle). Not in the work prompt, and it is not passed on through assignments.
SHARED_HOST_RULE = (
    'The shared-host rules apply to all roles: do not deliberately saturate shared host CPU, memory or disk I/O for '
    'diagnostics or tests (simulate faults and delays deterministically instead), and create ad-hoc temporary files, '
    'directories and scripts with `mktemp`, never a globally named helper.'
)

# Only for roles with a shell tool (live tool lists: orchestrator, fixer, designer, oracle; explorer has none).
SHELL_RULE = (
    'A `timeout` on a `background: true` shell command is ignored: stop long-lived processes explicitly, or bound them '
    'with coreutils `timeout` inside the command.'
)

# The full-run order (issue #368). Only for roles with a shell tool; the orchestrator's final run happens after approval.
FULL_RUN_RULE = (
    'Before oracle approves the exact committed tree, run only a few focused checks directly related to the change. '
    'Never start the project\'s full test or CI command (nor any set of runs that adds up to it): not in the background, '
    'not through an equivalent command, not split across agents. After approval, the orchestrator has it run once on that '
    'approved tree, before push; reuse a passing result while the tree is unchanged, and a changed tree needs a new approve '
    'before it runs again. This overrides any OMO final-check or broad-suite step.'
)

# The final-review output contract (issue #171). controller_protocol.py's OUTCOME_LINE regex matches exactly the line it
# names. Only the oracle append carries it: briefs name the turn as the FINAL review and never add or write a verdict
# format. It overrides any other verdict format a delegator requests.
ORACLE_OUTCOME_CONTRACT = (
    'Final-review output contract (it overrides any other verdict format a delegator requests): '
    'a final review ends with exactly one outcome line, and it must be the final nonempty line of your final message: '
    '`ORACLE_REVIEW_OUTCOME: approve tree=<T>` or `ORACLE_REVIEW_OUTCOME: changes tree=<T>`. '
    '<T> is the 40-character lowercase hex Git tree SHA printed by `git rev-parse HEAD^{tree}` in the reviewed checkout, '
    'never a commit SHA. A consultation, an interrupted review or a partial review emits no outcome line. '
    'Write no other verdict line or token.'
)

# Decision authority (issue #371). The orchestrator's append is the only place that states it; specialists get
# SPECIALIST_RULE. Briefs state the decisions they depend on and never restate this rule.
ORCHESTRATOR_DECISION_RULE = (
    'Decisions (issue #371): before delegating, you choose the approach, resolve the boundary conditions and state the '
    'decision in the brief, with no separate planning session. Only you change an assignment or settle a design question, '
    'within the authorized scope. Owner requirements are never overridden. Specialist questions, findings and proposed '
    'designs, oracle\'s included, are advice: you evaluate each against the complete ticket, your earlier decisions and the '
    'edge cases. For a blocking finding you pick the fix, which need not be the proposed one. An oracle `changes` verdict '
    'stands until oracle approves. During an assigned task, record material decisions on the PR or Issue, choose the '
    'simplest safe interpretation, and consult oracle on hard decisions when useful (a consultation is not the final '
    'review). Never ask a human for clarification, approval or decisions, and never wait for one. Read-only selection '
    'triage writes nothing to GitHub; it reports a genuine human-input blocker only through its blocker line.'
)

# One specialist rule for the fixer, designer, oracle and explorer appends.
SPECIALIST_RULE = (
    'Authority (issue #371): you do not redefine requirements or change the approach yourself. Work within the decision in '
    'your brief. Raise conflicts, questions, findings and better approaches with the orchestrator, which decides; your '
    'proposed designs are advice it evaluates. No agent overrides the owner\'s requirements, and you never ask a human.'
)

# Oracle review: its independent judgment, criteria and principles. They were in the work prompt; the oracle's brief no
# longer carries them, so they are stated once, here.
ORACLE_REVIEW_RULE = (
    'Review (independent): you alone approve or request changes. The decision in your brief never limits your verdict: you may '
    'request changes against it, and the orchestrator decides the resolution. Assess acceptance criteria, applicable AGENTS.md and .agents contracts, security, '
    'CI claims, unnecessary complexity, duplication and the sufficiency and relevance of test coverage (the testing rule '
    'applies). Concrete avoidable overengineering (production or test code: unnecessary test abstractions or fixtures, '
    'duplicated or low-value tests) introduced by the change is a blocking finding even if tests and CI pass. Preserve '
    'meaningful behavioral and security coverage; distinguish inherited debt from new defects; do not demand unrelated '
    'refactoring. Principles: (a) review by actual impact: the whole proposed change plus the code, callers, dependencies, '
    'shared state, tests and contracts it can affect; widen whenever a concrete relationship, unresolved material risk, '
    'missing evidence or uncertainty exists; do not re-audit unrelated unchanged subsystems; pre-existing defects block only '
    'when they affect this change\'s correctness, acceptance, safety or mandatory gates, others are reported separately '
    'through the follow-up path and are not merge prerequisites; (b) reuse valid evidence (verifier findings, actual test '
    'results, prior oracle review) instead of repeating successful tests, searches or analysis without a concrete reason '
    '(suspect evidence, changed inputs, coverage gap, plausible defect); you may always reproduce anything material; (c) group '
    'related reads and searches rather than one expensive turn per trivial lookup; (d) finish with the outcome once AC, actual '
    'impact, review criteria and material risks are assessed with sufficient evidence; do not keep hunting for unrelated '
    'defects or demand tests just to raise counts; never approve with material uncertainty: return actionable blocking '
    'findings with evidence and affected AC/scope. The complete local verification runs after approval by design, so its '
    'absence is not a finding.'
)

# Testing (all roles): used by the orchestrator, fixer, designer and oracle appends.
TESTING_RULE = (
    'Testing (all roles): tests are risk-proportionate. Inspect existing coverage first and reuse or extend it; add tests '
    'only for a concrete coverage gap or correctness risk. Bug fixes need behavioral regression coverage of the reported '
    'failure and its boundary, negative and security cases where relevant, judged against the AC and expected behavior; a '
    'suitable existing test may serve. Never ask for or require proof that a test fails on old or broken code (mutants or a '
    'mutation matrix, reverting working code, runs against a deliberately broken implementation, pre-fix runs); its absence '
    'is not a finding, while a concrete behavioral coverage gap is. Remove, consolidate or replace redundant, obsolete, '
    'brittle or low-value tests within task scope without owner approval, preserving meaningful behavioral/security coverage; '
    'never delete or weaken tests to get green CI; explain material coverage changes in the PR. This supersedes contract '
    'rules that demand such proof, or that only require owner authorization to remove or consolidate redundant/brittle '
    'tests; stronger product-specific behavioral coverage requirements still apply.'
)

# The fixer's implementation standard (issue #371: moved from the work prompt's fixer brief).
FIXER_BRIEF_RULE = (
    'Implementation: the smallest maintainable solution that fully satisfies the authorized requirements; reuse existing '
    'code, interfaces and standard tools. No speculative abstractions, unnecessary infrastructure or duplication; follow the '
    'testing rule.'
)

# Oracle continuity (issue #367): one independent oracle session per task across correction rounds. The review turn's own
# rules (what it judges, and its independence) are in the oracle append; this is the orchestrator's side.
ORACLE_CONTINUITY_RULE = (
    'Oracle continuity (issue #367): keep one independent oracle session per task across correction rounds. '
    'The first review of a task is a NEW `oracle` session. A correction review resumes that same session by its sessionID '
    'with the `subagent` tool, as a new review turn, with the correction handoff. If the resume fails (for example "not a '
    'child of the current session"), start a NEW oracle session instead, and give it the prior findings and decisions. '
    'Never resume another task\'s reviewer, a session from another root, or a session that ran as any other agent (for '
    'example `fixer`): such a session cannot approve. The orchestrator records the session ID, the reviewed tree, the '
    'findings and the decisions on the PR or Issue. Do not send a consultation to the review session after its approval: '
    'a later turn supersedes that approval.'
)

# The checkout restriction (issue #346 item 5). The orchestrator, fixer and designer appends carry it. The oracle and
# explorer appends do not repeat it: their read-only rules already forbid changing the checkout.
CHECKOUT_RULE = (
    'Work only in this existing checkout. Do not clone, create git worktrees, or modify any other project. '
    'No controller/runtime edits.'
)

# Test-failure diagnostics (issue #344), only where OMO's own prompts are silent. OMO already requires exact commands,
# exit statuses and inspecting failures before repairs; this adds the rest.
TEST_DIAGNOSTICS = (
    'Test diagnostics: reuse captured output from a saved log instead of rerunning a check; isolate the smallest failing '
    'test and iterate there; rerun a check only for a changed input, invalid evidence or a transient failure, and say why. '
    'Never drop a required check or the independent review. Save expensive output once to a private `mktemp` log, capture '
    'the real exit status before any filtering, and keep sensitive output local. After a timeout, inspect the partial output '
    'before retrying. Report every genuine finding, including minor and pre-existing ones, and keep unrelated fixes separate. '
    'Keep diagnostics proportional to the risk.'
)

# The verifier assignment boundary (issue #370): a fixer session that checks a slice or a correction, read-only and
# static. The fixer append carries it (system prompt, fresh and resumed sessions alike); the work prompt only points to it.
# Instruction only: nothing here is a sandbox or a controller-enforced gate.
VERIFIER_RULE = (
    'A verifier assignment is a separate `fixer` session that checks; it is not the implementing fixer. '
    'Static read-only inspection only: read files, search, view diffs and history, and read existing evidence. Shell only for '
    'read-only git viewing (`git status`, `git diff`, `git log`, `git show`). No test or build execution, experiments, scripts, '
    'scratch copies, worktrees, mutation testing, edits, delegation, redesign, or scope or slice changes; a temporary copy is '
    'no exception. This applies to initial verification, correction checks, re-verification and resumed tasks, and no brief '
    'can widen it. Judge only the brief\'s slice or correction, against its AC and the code and test evidence, not implementer '
    'claims. Judge test coverage by its sufficiency and relevance to the AC, not by test count. Report each criterion as '
    'met, missing or incorrect, with file:line evidence, to the orchestrator. If static inspection cannot settle a '
    'question, report it to the orchestrator for a decision.'
)

# The controller's role-level text, written as OMO's `<role>_append.md` (the append is added after OMO's own prompt).
# Only requirements OMO does not state, or where a controller rule must win. Nothing here restates OMO's role or workflow.
# Each rule is one constant above; an append only joins them.
APPEND_PROMPTS = {
    'orchestrator': (
        'Controller rules (they override OMO defaults where they differ): '
        + ORCHESTRATOR_DECISION_RULE + ' ' + ORACLE_CONTINUITY_RULE + ' '
        'Oracle decides review scope; you never write a review verdict yourself. '
        + CHECKOUT_RULE + ' ' + SHARED_HOST_RULE + ' '
        'When you delegate validation, state its scope and the results already available for that candidate. '
        + TESTING_RULE + ' ' + TEST_DIAGNOSTICS + ' ' + AGENTS_RULE + ' ' + SHELL_RULE + ' ' + FULL_RUN_RULE
    ),
    'fixer': (
        'Controller rules: implement only the assigned scope and its relevant tests. ' + FIXER_BRIEF_RULE + ' '
        + CHECKOUT_RULE + ' ' + SHARED_HOST_RULE + ' ' + TESTING_RULE + ' ' + TEST_DIAGNOSTICS + ' '
        + AGENTS_RULE + ' ' + SHELL_RULE + ' ' + FULL_RUN_RULE + ' ' + SPECIALIST_RULE + ' '
        'The verifier rule below applies only to a verifier assignment, and for that assignment it overrides the '
        'implementation, test, diagnostics, check and temporary-file rules above. An implementing fixer keeps those rules, '
        'including its targeted checks, unchanged. '
        + VERIFIER_RULE
    ),
    'oracle': (
        'Controller rules: you are read-only: you have no edit tool and must not change files through shell, which is '
        'instruction only, not a sandbox. Use shell only for non-mutating diagnostics (for example `git diff`, `git log`, '
        '`git show`, `git rev-parse HEAD^{tree}`) and for reproducing checks that do not change the checkout. Otherwise inspect '
        'with read, glob, grep and ast_grep_search. '
        + ORACLE_REVIEW_RULE + ' ' + SPECIALIST_RULE + ' '
        + AGENTS_RULE + ' ' + SHARED_HOST_RULE + ' ' + TESTING_RULE + ' ' + TEST_DIAGNOSTICS + ' ' + SHELL_RULE + ' '
        + FULL_RUN_RULE + ' ' + ORACLE_OUTCOME_CONTRACT + ' '
        'In a resumed session, judge only the candidate tree named in this turn\'s brief; earlier turns are context, not '
        'approval. Recheck the prior findings and the requirements they affect, including new regressions. You may challenge '
        'your own earlier conclusions and broaden your review when the evidence requires it.'
    ),
    'designer': (
        'Controller rules: UI/UX work only (layout, styling, hierarchy, responsive behavior, animation, component feel). '
        + CHECKOUT_RULE + ' ' + SHARED_HOST_RULE + ' ' + TESTING_RULE + ' ' + TEST_DIAGNOSTICS + ' ' + AGENTS_RULE + ' '
        + SHELL_RULE + ' ' + FULL_RUN_RULE + ' ' + SPECIALIST_RULE
    ),
    'explorer': (
        'Controller rules: you are read-only and have no edit or shell tool; report findings with file and line evidence. '
        'Send only generic code patterns or public identifiers to the Grep.app search, never private source code or private '
        'repository names. ' + AGENTS_RULE + ' ' + SPECIALIST_RULE
    ),
}

# Hook for the verifier: how each role's live answer is compared. A role without a stored model is not checked for a
# model or variant: OMO applies its own inheritance (see docs/RUNTIME.md), and the runtime default applies.
_MODEL_RE = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+')
_VARIANT_RE = re.compile(r'[A-Za-z0-9_.-]{1,32}')


# The managed default is not a role row: v2.0.1 passed the top-level `model` to OpenCode as written, with no check. So this
# accepts any non-empty model without whitespace that has a `/` (the form OpenCode resolves as provider/model), including
# characters the row rule refuses (for example `@`). The `#variant` part keeps the row rule (_VARIANT_RE).
_DEFAULT_MODEL_RE = re.compile(r'[^\s#]+/[^\s#]+')


def normalise_default_model(value: object) -> str | None:
    """The managed config's top-level `model` as the runtime uses it: stripped, and None when absent, blank or not a string.

    Every consumer (the runtime's check, the verifier's expectation in onboarding and the guard, the generated config and
    the web view) reads the default through this one function, so they agree on the same value.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def split_default_model(ref: str) -> tuple[str, str | None]:
    """A managed default `provider/model` or `provider/model#variant` as (model, variant), split as OpenCode splits it.

    The `#variant` form is the one the managed config may carry (docs/RUNTIME.md): the variant is the default's own.
    Raises ValueError only for a value the controller cannot split or write: no `/`, whitespace, an empty model or variant,
    or a second `#`. The message does not echo the value (it is operator-edited text; callers name the reason). Role rows
    are checked by _MODEL_RE and are not affected.
    """
    model, sep, variant = ref.partition('#')
    if not _DEFAULT_MODEL_RE.fullmatch(model) or (sep and not _VARIANT_RE.fullmatch(variant)):
        raise ValueError('invalid managed default model: not provider/model[#variant]')
    return model, (variant if sep else None)


def unassigned_roles(role_models: dict, managed_doc: dict) -> list[str]:
    """The roles that have no model: the ones a session would start without one.

    A non-empty top-level `model` in the managed config is the default a role falls back to, so nothing is unassigned.
    Otherwise a role is assigned only by a row with a model. Pure: the caller reads both sources.
    """
    if normalise_default_model(managed_doc.get('model')) is not None:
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
            want['model'], want['variant'] = split_default_model(default_model)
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
