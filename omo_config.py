"""The effective oh-my-opencode-slim (OMO) configuration the launcher generates (issue #346). Stdlib only.

OMO reads its agent settings from `$OPENCODE_CONFIG_DIR/oh-my-opencode-slim.json[c]` and its role prompts from
`$OPENCODE_CONFIG_DIR/oh-my-opencode-slim/<agent>.md` (replacement) and `<agent>_append.md` (appended after OMO's own
prompt). This module writes those files from three sources, and nothing else is authoritative:

- the operator settings file (`OPERATOR_FILE` in the runtime state): a small allow-list of OMO keys (see ALLOWED);
- the controller database role rows: the model and variant of each role (never stored in the operator file);
- the controller's own enforcement and append texts (agent_roles.py).

A hand-edited `oh-my-opencode-slim.json[c]` or prompt file in the managed config dir is overwritten or removed on each
start, so it cannot change agents silently. OMO prefers a `.jsonc` file over `.json`, so a `.jsonc` is removed too.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import agent_roles

OPERATOR_FILE = 'omo-settings.json'
GENERATED_NAME = 'oh-my-opencode-slim.json'
PROMPTS_DIR = 'oh-my-opencode-slim'
# OMO's own jsonc form would take precedence over the generated json: never leave one behind.
STALE_CONFIG_NAMES = ('oh-my-opencode-slim.jsonc',)
# The OMO builtins the controller does not use. `observer` (an OMO reviewer), `council` and `councillor` (OMO's
# multi-model council) are outside the five roles and are disabled here.
DISABLED_AGENTS = ('observer', 'council', 'councillor')
# OMO's remote MCPs. The managed opencode.json `mcp` list is the operator's, so OMO's copies are disabled.
DISABLED_MCPS = ('context7', 'gh_grep')
# OMO 3.0.9 default `mcps` per role (chunks/plugin-rxtdfewa.js DEFAULT_AGENT_MCPS). OMO writes one `<server>_*`
# permission per configured MCP server from an agent's `mcps` list, so a subagent with no list has no MCP tools. A
# role's `mcps` value replaces OMO's default, so the default is written here with the controller's `ast_grep` added.
# The orchestrator keeps OMO's default (no `mcps` key is written for it).
OMO_DEFAULT_MCPS = {'designer': [], 'oracle': [], 'explorer': ['context7', 'gh_grep'], 'fixer': []}
# The controller's structural search, offered to every subagent (issue #346: the regression against 932f99a).
CONTROLLER_MCPS = ('ast_grep',)
# OMO tools removed from registration (issue #346). `disabled_tools` removes a tool entirely, so no role can see it:
#   ast_grep_search/ast_grep_replace  the managed `ast_grep` MCP (ast_grep_tools.py) is the one structural search, and
#                                     nothing may run a second ast-grep binary.
#   task_reply, task_report           answer a child's permission request, or report a child to its parent: no role
#                                     gets either (the orchestrator's own delegation is `subagent`).
#   acp_run                           runs an external ACP agent: a network and out-of-checkout surface.
#   marketplace_inspect/_manage       installs and inspects marketplace packages: outside the controller's contract.
# task_status and task_cancel stay registered (OMO's native lifecycle, same parent and directory boundary); the
# orchestrator alone is allowed them (see ROLE_PERMISSIONS).
DISABLED_TOOLS = ('ast_grep_search', 'ast_grep_replace', 'task_reply', 'task_report', 'acp_run',
                  'marketplace_inspect', 'marketplace_manage')

# The controller's enforcement, per role, as OMO `permission` rules (issue #346). OMO merges these over its own role
# defaults (applyOverrides -> mergeTaskStance); its `task` stance and `question`/`skill` values are kept.
#   orchestrator: delegates with `subagent` only to the four specialists (no other agent name, no nesting), and alone
#                 may read and interrupt its own children (task_status, task_cancel).
#   oracle, explorer: read-only. OMO leaves the edit tools open for them, so they are denied by name here.
#   fixer, designer: no child control and no delegation. Subagents may not nest.
#   every subagent: the controller's structural search (ast_grep_search) is allowed back, since OMO's subagent rules
#                 deny ast_grep_* by default.
_SUBAGENT_DENY = {'subagent': 'deny', 'task_status': 'deny', 'task_cancel': 'deny'}
# Read-only roles also get no shell and no host effect (worktree, session, automation, image/video generation). The
# host tools they could reach are the live `opencode_*`, `automation_*`, `generate_*` names (see the E2E check).
_READ_ONLY = {'edit': 'deny', 'write': 'deny', 'patch': 'deny', 'apply_patch': 'deny', 'multiedit': 'deny',
              'shell': 'deny', 'automation_create': 'deny', 'automation_delete': 'deny', 'automation_pause': 'deny',
              'automation_resume': 'deny', 'opencode_worktree_create': 'deny', 'opencode_worktree_remove': 'deny',
              'opencode_session_move': 'deny', 'opencode_session_rename': 'deny', 'opencode_session_interrupt': 'deny',
              'generate_image': 'deny', 'generate_video': 'deny'}
# Oracle's shell (issue #346): on the pinned OpenCode 2.5.1, the last matching `shell` rule wins, and a rule with a
# trailing `*` matches across shell operators (`git diff *` allowed `git diff --output=F` and `git diff && echo x > F`).
# So only exact command lines are allowed, after `'*': 'deny'`. These are the read-only git commands oracle needs (the
# review diff and the tree SHA). Not a sandbox: see docs/RUNTIME.md "Oracle shell".
_ORACLE_SHELL = {'*': 'deny', 'git diff': 'allow', 'git status': 'allow', 'git rev-parse HEAD^{tree}': 'allow'}
ROLE_PERMISSIONS = {
    'orchestrator': {'subagent': {'*': 'deny', 'fixer': 'allow', 'oracle': 'allow', 'designer': 'allow',
                                  'explorer': 'allow'},
                     'task_status': 'allow', 'task_cancel': 'allow'},
    'fixer': {**_SUBAGENT_DENY, 'ast_grep_search': 'allow'},
    'oracle': {**_SUBAGENT_DENY, **_READ_ONLY, 'shell': _ORACLE_SHELL, 'ast_grep_search': 'allow'},
    'designer': {**_SUBAGENT_DENY, 'ast_grep_search': 'allow'},
    'explorer': {**_SUBAGENT_DENY, **_READ_ONLY, 'ast_grep_search': 'allow'},
}

# OMO 3.0.9 hooks, copied from its schema (dist/config/schema.d.ts, DISABLED_HOOKS_VALUES).
OMO_HOOKS = ('phase-reminder', 'foreground-fallback', 'deepwork-goal', 'chat-headers', 'cache-monitor',
             'tool-loop-guard', 'search-path-guard', 'absolute-path-rescue', 'apply-patch', 'council-inject')
QUESTION_TIMEOUT_MIN_MS = 60000
QUESTION_TIMEOUT_MAX_MS = 2147483647


class OperatorSettingsError(ValueError):
    """An operator settings file that is unreadable, not an object, or has a key the controller does not allow."""


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _valid_temperature(value: Any) -> bool:
    # OMO's schema: a number from 0 to 2 (not a bool).
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 2


def _valid_skills(value: Any) -> bool:
    return _is_string_list(value)


def _valid_mcps(value: Any) -> bool:
    # OMO list syntax: server names and `*`, with `!name` to remove one. A name may be OMO's `context7` or `gh_grep`:
    # `disabled_mcps` keeps OMO's remote servers off, and an operator's own server with that name is assignable.
    return _is_string_list(value)


# The allow-list of OMO keys an operator may set (slice 3 edits these). Each entry validates one value; the rest of the
# OMO schema is refused by name. Why these keys:
#   disabled_hooks    switches off OMO's own runtime hooks by name (the enum is OMO's schema).
#   disabled_skills   OMO skill names to hide from every agent.
#   questionTimeoutMs bounded auto-answer for OMO's question tool, so an unattended run cannot block forever (0 is off).
#   agents            per-role OMO options that do not conflict with controller ownership (OMO 3.0.9 AgentOverrideConfig):
#                     `temperature` (0-2), `skills` (names), `mcps` (server names, OMO list syntax). Roles, model,
#                     variant, prompt and permission stay controller-owned, so they are refused here by name.
# Not allowed: anything that sets models or variants (role rows own them), per-agent prompts or permissions (the
# controller owns roles), companion, autoUpdate, presets, multiplexer, tmux, webfetch and fallback (retries spend model
# quota without the controller's accounting).
AGENT_OPTIONS = {'temperature': _valid_temperature, 'skills': _valid_skills, 'mcps': _valid_mcps}
ALLOWED: dict[str, Any] = {
    'disabled_hooks': lambda v: isinstance(v, list) and all(item in OMO_HOOKS for item in v),
    'disabled_skills': _is_string_list,
    'questionTimeoutMs': lambda v: (isinstance(v, int) and not isinstance(v, bool)
                                    and (v == 0 or QUESTION_TIMEOUT_MIN_MS <= v <= QUESTION_TIMEOUT_MAX_MS)),
    'agents': lambda v: isinstance(v, dict) and set(v) <= set(agent_roles.ROLES) and all(
        isinstance(opts, dict) and set(opts) <= set(AGENT_OPTIONS)
        and all(AGENT_OPTIONS[key](value) for key, value in opts.items())
        for opts in v.values()),
}


def validate_operator(doc: Any) -> dict:
    """The operator settings, checked: a JSON object whose keys are all in ALLOWED with valid values.

    Refuses with OperatorSettingsError naming the first bad key. An unknown key is refused, never ignored, so a typo
    cannot silently change nothing.
    """
    if not isinstance(doc, dict):
        raise OperatorSettingsError('operator settings must be a JSON object')
    for key in sorted(doc):
        check = ALLOWED.get(key)
        if check is None:
            raise OperatorSettingsError(f'operator settings key {key!r} is not an allowed OMO setting '
                                        f'(allowed: {", ".join(sorted(ALLOWED))})')
        if not check(doc[key]):
            raise OperatorSettingsError(f'operator settings value for {key!r} is not valid')
    return dict(doc)


def read_operator(state: Path) -> dict:
    """The validated operator settings in the runtime state dir. A missing file is no settings (an empty object)."""
    path = Path(state) / OPERATOR_FILE
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise OperatorSettingsError(f'operator settings are not a regular file: {path}')
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise OperatorSettingsError(f'operator settings cannot be read: {exc.__class__.__name__}') from exc
    return validate_operator(doc)


def generated_doc(role_rows: dict, operator: dict, default_model: str | None = None) -> dict:
    """The effective OMO config: controller enforcement, role model/variant rows, then the validated operator settings.

    A role with no model row gets the managed default model (the managed config's top-level `model`) written as its
    own `model`, with no variant. OMO would otherwise give an unset fixer the explorer's model (getModelForAgent), so
    an upgraded install's fixer would silently change model (issue #346).
    """
    doc: dict[str, Any] = {
        'autoUpdate': False,
        'marketplace': False,
        'companion': {'enabled': False},
        'disabled_agents': list(DISABLED_AGENTS),
        'disabled_mcps': list(DISABLED_MCPS),
        'disabled_tools': list(DISABLED_TOOLS),
    }
    operator = validate_operator(operator)
    operator_agents = operator.pop('agents', {})
    agents: dict[str, dict[str, Any]] = {}
    for role in agent_roles.ROLES:
        row = role_rows.get(role) or {}
        # The enforcement is written for every role, with or without a model row: it is the controller's contract.
        entry: dict[str, Any] = {'permission': ROLE_PERMISSIONS[role]}
        if row.get('model') is not None:
            entry['model'] = row['model']
            if row.get('variant') is not None:
                entry['variant'] = row['variant']
        elif default_model is not None:
            # `provider/model#variant` is split as OpenCode splits it, so the generated role and the verifier agree.
            entry['model'], variant = agent_roles.split_default_model(default_model)
            if variant is not None:
                entry['variant'] = variant
        options = operator_agents.get(role, {})
        for key in ('temperature', 'skills'):
            if key in options:
                entry[key] = options[key]
        # A set `mcps` replaces OMO's default for the role, so the controller's search is added to it. An operator `mcps`
        # applies to any role, the orchestrator included; with none set, a subagent gets its OMO default plus the search,
        # and the orchestrator keeps OMO's default (no key). An operator `mcps` name is the operator's server, so
        # `context7` here is assignable: DISABLED_MCPS only keeps OMO's remote copies off (see test_real_runtime_e2e).
        if 'mcps' in options or role != 'orchestrator':
            base = options['mcps'] if 'mcps' in options else OMO_DEFAULT_MCPS[role]
            entry['mcps'] = [*base, *(name for name in CONTROLLER_MCPS if name not in base)]
        agents[role] = entry
    doc['agents'] = agents
    doc.update(operator)
    return doc


def _write_if_changed(path: Path, text: str) -> None:
    """Replace `path` atomically with `text`, and leave it alone when it already holds exactly that text."""
    try:
        if path.is_file() and not path.is_symlink() and path.read_text(encoding='utf-8') == text:
            return
    except (OSError, UnicodeDecodeError):
        pass
    tmp = path.with_name(path.name + '.tmp')
    if tmp.is_symlink() or tmp.is_dir():
        _remove(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.replace(tmp, path)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def write(config_dir: Path, role_rows: dict, operator: dict, default_model: str | None = None) -> None:
    """Write the generated OMO config and append files into `config_dir`, removing anything else OMO would read.

    Removed: a `.jsonc` OMO config, every `<agent>.md` replacement prompt, and every `*_append.md` that is not one of
    the controller's five. The directory `oh-my-opencode-slim/` holds only the controller's append files afterwards.
    """
    config_dir = Path(config_dir)
    # Validate and build the document first: a refused operator setting writes nothing.
    text = json.dumps(generated_doc(role_rows, operator, default_model), indent=2, sort_keys=True) + '\n'
    for name in STALE_CONFIG_NAMES:
        _remove(config_dir / name)
    prompts = config_dir / PROMPTS_DIR
    if prompts.is_symlink() or (prompts.exists() and not prompts.is_dir()):
        _remove(prompts)
    prompts.mkdir(mode=0o700, exist_ok=True)
    wanted = {f'{role}_append.md' for role in agent_roles.ROLES}
    for entry in prompts.iterdir():
        if entry.name not in wanted:
            _remove(entry)
    for role in agent_roles.ROLES:
        _write_if_changed(prompts / f'{role}_append.md', agent_roles.APPEND_PROMPTS[role] + '\n')
    _write_if_changed(config_dir / GENERATED_NAME, text)
