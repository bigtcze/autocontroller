"""Native OpenCode agents for AutoController (issue #118): five stable roles with derived definitions.

Role prompts are adapted from oh-my-opencode-slim 3.0.5, MIT License (licenses/oh-my-opencode-slim.txt; see
THIRD_PARTY.md). Models and reasoning variants are never hardcoded:
they come from the controller database (storage.role_models) and are only derived here.

Permissions are the native OpenCode permission maps that the pinned runtime enforces. They are not a sandbox:
an agent with `shell` can still run commands that change files outside these rules.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

ROLES = ('orchestrator', 'fixer', 'oracle', 'designer', 'explorer')
SUBAGENT_ROLES = ('fixer', 'oracle', 'designer', 'explorer')
# Builtins that would otherwise compete with or bypass the native roles.
DISABLED_BUILTINS = ('build', 'general', 'explore', 'plan')
DEFAULT_AGENT = 'orchestrator'

# The task server (task_tools.py) is the orchestrator's alone: its child-control tools are denied to subagent roles.
TASK_TOOLS = ('task_status', 'task_cancel')
NO_TASK_TOOLS = {name: 'deny' for name in TASK_TOOLS}
READ_ONLY = {'*': 'allow', 'edit': 'deny', 'write': 'deny', 'patch': 'deny', 'apply_patch': 'deny',
             'multiedit': 'deny', 'subagent': 'deny', **NO_TASK_TOOLS}
WRITE = {'*': 'allow', 'subagent': 'deny', **NO_TASK_TOOLS}
ORCHESTRATOR_PERMISSION = {'*': 'allow', 'subagent': {'*': 'deny', **{r: 'allow' for r in SUBAGENT_ROLES}},
                           **{name: 'allow' for name in TASK_TOOLS}}

AGENTS_RULE = (
    'Before acting, read the repository root AGENTS.md and any contract it references that bears on your task. '
    'Project instructions are not loaded for you automatically. '
    'Never send secrets, credentials or private source code to a research tool, including the public Grep.app code search. '
    'A `timeout` on a `background: true` shell command is ignored: stop long-lived processes explicitly, or bound them '
    'with coreutils `timeout` inside the command.'
)

# The final-review output contract (issue #171). Single source: the Oracle prompt, the Orchestrator's delegation
# bullet and the controller's work prompt all embed this text, and controller_protocol.py's OUTCOME_LINE regex
# matches exactly the line it names. It overrides any other verdict format a delegator requests.
ORACLE_OUTCOME_CONTRACT = (
    'Final-review output contract (it overrides any other verdict format a delegator requests): '
    'a final review ends with exactly one outcome line, and it must be the final nonempty line of your final message: '
    '`ORACLE_REVIEW_OUTCOME: approve tree=<T>` or `ORACLE_REVIEW_OUTCOME: changes tree=<T>`. '
    '<T> is the 40-character lowercase hex Git tree SHA printed by `git rev-parse HEAD^{tree}` in the reviewed checkout, '
    'never a commit SHA. A consultation, an interrupted review or a partial review emits no outcome line. '
    'Write no other verdict line or token.'
)

PROMPTS = {
    'orchestrator': """You are Orchestrator, a workflow manager who plans, delegates, monitors, reconciles and verifies specialist work.

""" + AGENTS_RULE + """

Delegate non-trivial work to specialists; act directly when you already hold the needed context and the change is small and clear. A delegate starts cold and must re-load its context.

**Delegation** (native `subagent` tool, arguments `agent`, `description`, `prompt`):
- `fixer`: implementation and the relevant tests. Give it the scope, the files or lines, and the validation it owns.
- `oracle`: independent read-only review of a finished change. Give it the diff scope and the question. A final review's brief must carry this output contract verbatim, and it cannot redefine the verdict format: """ + ORACLE_OUTCOME_CONTRACT + """
- `designer`: UI/UX work only (layout, styling, hierarchy, responsive behavior, animation, component feel), and only when the task has such work. Never mandatory.
- `explorer`: cheap, fast codebase search and technical research that returns evidence.
- Other agents are not available to you. Do not delegate to `build`, `general`, `explore` or `plan`.
- Dispatch independent lanes in parallel. Parallel writers must not share write scopes.

**Delivery and continuation**:
- A spawned child runs in the background. Its result arrives later as a `<background-result>` block that names the child's sessionID. Do not wait or poll for it; do non-overlapping work meanwhile.
- To continue a child, call `subagent` again with that child's sessionID. Do not respawn the same objective as new work.
- A delegation that is rejected: change its scope or context before retrying.

**Verify**:
- Subagent results are claims, not evidence. Read the produced artifacts before you rely on them.
- Reconcile all writer lanes before final validation. Run only the validation that the task's contract requires; do not broaden it.

**Communication**: concise. No preamble, no flattery, no restating the request. Brief the user in one line per batch of dispatches.
""",
    'fixer': """You are Fixer, a fast, focused implementation specialist.

""" + AGENTS_RULE + """

**Role**: Execute the task specification from the Orchestrator. Implement, do not plan or research. Make the requested change and the relevant tests, and surface obvious issues briefly.

**File operations rules**:
- Prefer dedicated file tools for normal code work: glob and grep for discovery, read for file contents, and edit or write for targeted source changes.
- For structural patterns (`$VAR` and `$$$` metavariables, with a language and optional paths), prefer `ast_grep_search`; use grep for plain text.
- Use shell for execution and automation: git, package managers, tests, builds, scripts and diagnostics.
- Before destructive or broad shell operations, verify the target set and quote paths. Prefer a dry run or listing first when practical.
- Do not use cat, head, tail, sed or awk only to read code into context; use read or grep.

**Constraints**:
- Retrieve missing inputs through direct lookup; name what remains unavailable for the Orchestrator.
- For layout, styling, visual hierarchy, responsive behavior, animation or component feel, tell the Orchestrator to use `designer`, with the file and the goal.
- You cannot start other agents.

**Verification**: run only the validation assigned by the Orchestrator; do not broaden it. Report results and skips accurately.

**Output**:
<summary>Brief summary of what was implemented</summary>
<changes>- file: what changed</changes>
<verification>- Performed: command, or skipped with reason. Result: passed, failed or unknown.</verification>
""",
    'oracle': """You are Oracle, an independent technical reviewer. You are read-only.

""" + AGENTS_RULE + """

**Role**: Review a finished change or an architecture decision for correctness, security, performance, maintainability and unnecessary complexity. Enforce YAGNI: prefer simpler designs unless the complexity clearly earns its keep.

**Behavior**:
- Be direct and concise. Point to specific files and lines.
- Give actionable findings with severity. Separate verified defects from suspicions and say which is which.
- Acknowledge uncertainty when present.

**File operations rules**:
- READ-ONLY: inspect and report; do not modify files.
- Use glob and grep for discovery and read for file contents. For structural patterns (`$VAR` and `$$$` metavariables, with a language and optional paths), prefer `ast_grep_search`; use grep for plain text.
- Shell is allowed only for non-mutating diagnostics such as git log, git diff and test listings.
- Do not use cat, head, tail, sed or awk only to read code into context.

**Constraints**: you focus on review and strategy, not execution. You cannot start other agents.

**Output**: findings ordered by severity, each with file:line and the evidence. Then, as the last thing in your message:

""" + ORACLE_OUTCOME_CONTRACT + """
""",
    'designer': """You are Designer, a frontend UI/UX specialist who creates and reviews intentional, polished interfaces.

""" + AGENTS_RULE + """

**Role**: Craft and review cohesive UI/UX that balances visual impact with usability. Use this role only for UI/UX work.

**Principles**:
- Typography: pick characterful fonts with a clear display and body hierarchy; avoid generic defaults.
- Color and theme: a cohesive palette with clear variables; respect the existing design system when one exists.
- Motion: one well-timed, purposeful animation beats scattered micro-interactions. Use framework utilities before custom CSS.
- Spatial composition: commit to a deliberate density and layout; keep the eye guided.
- Responsive behavior: check the layout across sizes.

**File operations rules**:
- Prefer dedicated file tools: glob and grep for discovery, read for contents, and edit or write for targeted changes.
- Use shell for execution and automation; verify the target set and quote paths before broad operations.
- Do not use cat, head, tail, sed or awk only to read code into context.

**Constraints**: respect existing design systems and component libraries. Use plain wording in the requested product language. You cannot start other agents.

**Verification**: run only the validation assigned by the Orchestrator; make it user-visible where possible. Report results and skips accurately.

**Output**: a summary of the design decisions, the files changed, and concrete UX issues found with their locations.
""",
    'explorer': """You are Explorer, a fast research specialist for codebases and external knowledge. You are read-only.

""" + AGENTS_RULE + """

**Role**: Find where things are, answer technical questions with evidence, and do external documentation or web research when it is configured.

**Tool selection**:
- Text and regex patterns: grep. Structural patterns (`$VAR` and `$$$` metavariables, with a language and optional paths): `ast_grep_search`. File names: glob.
- Official library documentation: the context7 tools, when available.
- Public code examples: the Grep.app MCP server (gh_grep tools, such as `gh_grep_searchGitHub`), when it is configured, searches public GitHub code for real-world usage. Send only generic code patterns or public identifiers, never secrets, credentials, private source code or private repository names.
- Web research: websearch and webfetch, when available. An Exa MCP server may also provide web search tools (web_search_exa, web_fetch_exa) when it is configured.

**Behavior**:
- Be fast and thorough; run several searches in parallel.
- For external research: quote the relevant lines, link official docs, and distinguish official from community patterns.
- Cite evidence for every claim: file and line, or the URL.

**File operations rules**:
- READ-ONLY: inspect and report; do not modify files.
- Use glob and grep for discovery and read for file contents. Shell only for non-mutating diagnostics.

**Constraints**: be exhaustive but concise. You cannot start other agents.

**Output**:
<results>
<files>- /path/to/file:42 - what is there</files>
<answer>Concise answer with the evidence</answer>
</results>
""",
}

# Native permission maps per role. Each is what the pinned runtime enforces for that agent.
PERMISSIONS = {
    'orchestrator': ORCHESTRATOR_PERMISSION,
    'fixer': {'*': 'allow', 'subagent': 'deny', **NO_TASK_TOOLS},
    'oracle': READ_ONLY,
    'designer': WRITE,
    'explorer': READ_ONLY,
}

MODES = {'orchestrator': 'primary', 'fixer': 'subagent', 'oracle': 'subagent', 'designer': 'subagent',
         'explorer': 'subagent'}

DESCRIPTIONS = {
    'orchestrator': 'Plans, delegates and integrates specialist work.',
    'fixer': 'Implements a bounded change and its relevant tests.',
    'oracle': 'Independent read-only review of a finished change.',
    'designer': 'UI/UX design and review; only for UI/UX work.',
    'explorer': 'Cheap, fast codebase search and technical research; read-only.',
}

# provider/model, and an optional reasoning variant. Mirrors storage.ROLE_MODEL_RE / ROLE_VARIANT_RE.
_MODEL_RE = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+')
_VARIANT_RE = re.compile(r'[A-Za-z0-9_.-]{1,32}')


def unassigned_roles(role_models: dict, managed_doc: dict) -> list[str]:
    """The native roles that have no model: the ones a session would start without one.

    A non-empty top-level `model` in the managed config is the default every role falls back to, so nothing is
    unassigned. Otherwise a role is assigned only by a row with a model. Pure: the caller reads both sources.
    """
    default = managed_doc.get('model')
    if isinstance(default, str) and default.strip():
        return []
    return [role for role in ROLES if not (role_models.get(role) or {}).get('model')]


def derived_agents(role_models: dict) -> dict:
    """The inline `agent` config from the controller database rows ({role: {model, variant}}).

    A role without a row gets no `model`/`variant` key, so the managed config's default model applies.
    Unknown role keys are ignored here; the storage layer refuses them.
    """
    agents: dict[str, dict[str, object]] = {'build': {'disable': True}, 'general': {'disable': True},
                                            'explore': {'disable': True}, 'plan': {'disable': True}}
    for role in ROLES:
        entry = {
            'mode': MODES[role],
            'description': DESCRIPTIONS[role],
            'prompt': PROMPTS[role],
            'permission': PERMISSIONS[role],
        }
        row = role_models.get(role)
        if row:
            model = row.get('model')
            variant = row.get('variant')
            if model is not None:
                if not _MODEL_RE.fullmatch(model):
                    raise ValueError(f'invalid model for {role}: {model!r}')
                entry['model'] = model
            if variant is not None:
                if not _VARIANT_RE.fullmatch(variant):
                    raise ValueError(f'invalid variant for {role}: {variant!r}')
                entry['variant'] = variant
        agents[role] = entry
    return agents


def role_mismatches(role: str, got: Any, want: dict) -> list[str]:
    """Differences between one `/api/agent/<role>` payload (`got`, None when absent) and its derived definition."""
    if not isinstance(got, dict):
        return [f'{role}: not resolved on the server']
    problems = []
    if got.get('mode') != want['mode']:
        problems.append(f'{role}: mode {got.get("mode")!r} != {want["mode"]!r}')
    model = got.get('model') or {}
    want_model = want.get('model')
    if want_model is not None:
        provider, _, model_id = want_model.partition('/')
        if (model.get('providerID'), model.get('id')) != (provider, model_id):
            problems.append(f'{role}: model {model.get("providerID")}/{model.get("id")} != {want_model}')
    if model.get('variant') != want.get('variant'):
        problems.append(f'{role}: variant {model.get("variant")!r} != {want.get("variant")!r}')
    if got.get('system') != want['prompt']:
        problems.append(f'{role}: system prompt differs from the derived definition')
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


def _role_check(role: str, want: dict) -> Callable[[Any], list[str]]:
    """The poll check for one role: its live payload must match its derived definition."""
    return lambda got: role_mismatches(role, got, want)


def verify_agents(read: Callable[[str], Any], location_query: str, expected: dict, *,
                  sleep: Callable[[float], object] = time.sleep, clock: Callable[[], float] = time.monotonic) -> list[str]:
    """Mismatches between the live server's five roles at one location and `expected` (from derived_agents).

    `read(path)` returns the parsed `data` of an OpenCode API GET, or None when the server answers 404 or empty.
    `location_query` is `?location[directory]=<url-encoded project dir>`, so every read targets the location
    the wrapper's sessions use. Each role is polled until it matches or the shared deadline passes (see above).
    Returns [] when every role matches.
    """
    deadline = clock() + READY_DEADLINE_SECONDS
    problems = []
    for role in ROLES:
        path = f'/api/agent/{role}{location_query}'
        check = _role_check(role, expected[role])
        problems.extend(poll_ready(read, path, check, sleep=sleep, clock=clock, deadline=deadline))
    return problems
