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
# The controller's structural search. Its `ast_grep_*` permission is written for every role (ROLE_PERMISSIONS), so it
# stays available whatever `mcps` the operator sets, and the orchestrator too.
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
#   every role: `ast_grep_*` is allowed, the controller's structural search (ast_grep_tools.py). It is written as a
#                 permission key, so OMO does not add its own `<server>_*` rule for `ast_grep` (fillMcpPermissionKeys):
#                 the search stays allowed whatever `mcps` an operator sets for the role, the orchestrator's included.
_SUBAGENT_DENY = {'subagent': 'deny', 'task_status': 'deny', 'task_cancel': 'deny'}
# Read-only roles also get no edit and no host effect (worktree, session, automation, image/video generation). The
# host tools they could reach are the live `opencode_*`, `automation_*`, `generate_*` names (see the E2E check).
# Explorer has no shell. Oracle keeps `shell` as v2.0.1 gave it (its READ_ONLY allowed `*`; issue #346): its prompt asks
# for non-mutating diagnostics and reproducing checks, and the snapshot-tree check detects a changed checkout. Not a sandbox.
_READ_ONLY = {'edit': 'deny', 'write': 'deny', 'patch': 'deny', 'apply_patch': 'deny', 'multiedit': 'deny',
              'automation_create': 'deny', 'automation_delete': 'deny', 'automation_pause': 'deny',
              'automation_resume': 'deny', 'opencode_worktree_create': 'deny', 'opencode_worktree_remove': 'deny',
              'opencode_session_move': 'deny', 'opencode_session_rename': 'deny', 'opencode_session_interrupt': 'deny',
              'generate_image': 'deny', 'generate_video': 'deny'}
ROLE_PERMISSIONS = {
    'orchestrator': {'subagent': {'*': 'deny', 'fixer': 'allow', 'oracle': 'allow', 'designer': 'allow',
                                  'explorer': 'allow'},
                     'task_status': 'allow', 'task_cancel': 'allow', 'ast_grep_*': 'allow'},
    'fixer': {**_SUBAGENT_DENY, 'ast_grep_*': 'allow'},
    'oracle': {**_SUBAGENT_DENY, **_READ_ONLY, 'shell': 'allow', 'ast_grep_*': 'allow'},
    'designer': {**_SUBAGENT_DENY, 'ast_grep_*': 'allow'},
    'explorer': {**_SUBAGENT_DENY, **_READ_ONLY, 'shell': 'deny', 'ast_grep_*': 'allow'},
}

# OMO 3.0.9 hooks, copied from its schema (dist/config/schema.d.ts, DISABLED_HOOKS_VALUES).
OMO_HOOKS = ('phase-reminder', 'foreground-fallback', 'deepwork-goal', 'chat-headers', 'cache-monitor',
             'tool-loop-guard', 'search-path-guard', 'absolute-path-rescue', 'apply-patch', 'council-inject')


class OperatorSettingsError(ValueError):
    """An operator settings file that is unreadable, not an object, or has a key the controller does not allow.

    `message` is for the runtime's own log and may name the path. `detail` is the authored text the web layer shows:
    it never carries an absolute path or a foreign exception's text.
    """

    def __init__(self, message: str, *, detail: str | None = None):
        super().__init__(message)
        self.detail = message if detail is None else detail


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _valid_temperature(value: Any) -> bool:
    # OMO's schema: a number from 0 to 2 (not a bool).
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 2


def _valid_skills(value: Any) -> bool:
    # An empty list is refused (EMPTY_REFUSED): OMO's getSkillPermissionsForAgent takes `[]` as a list of no skills and
    # denies every skill, while the view would show "OMO default" for it.
    return _is_string_list(value) and len(value) > 0


def _valid_mcps(value: Any) -> bool:
    # OMO list syntax: server names and `*`, with `!name` to remove one. A name may be OMO's `context7` or `gh_grep`:
    # `disabled_mcps` keeps OMO's remote servers off, and an operator's own server with that name is assignable.
    # A deny of the controller's own server is refused (see _removes_controller_mcp). The search itself does not depend
    # on `mcps` (the `ast_grep_*` permission is allowed for every role), but a deny of `ast_grep` or `*` in `mcps` takes
    # the server away from the role's OMO list, which the controller does not allow an operator to do silently.
    # An empty list is refused (EMPTY_REFUSED): the one value that says "no MCP server beyond the controller's search" is
    # `["ast_grep"]`, and an empty field in the editor reads as OMO's default (inherit) instead.
    return _is_string_list(value) and len(value) > 0 and not _removes_controller_mcp(value)


def _removes_controller_mcp(items: list[str]) -> bool:
    """True when an OMO `mcps` list would deny a controller server (CONTROLLER_MCPS): `!<name>` or `!*` for it.

    OMO's parseList (dist/server/chunks/plugin-rxtdfewa.js, `matchesListFilter`) drops a denied name, and every name
    when `*` is denied. That removes the server from the role's OMO `mcps` list. It does not remove the controller's
    search: the `ast_grep_*` permission is in every role's map, and OMO writes its `<server>_*` rule only for a key that
    is absent (fillMcpPermissionKeys). The refusal stays because an operator's deny of the controller's own server is
    never silent.
    """
    denied = {item[1:] for item in items if item.startswith('!')}
    return '*' in denied or any(name in denied for name in CONTROLLER_MCPS)


# The allow-list of OMO keys an operator may set (slice 3 edits these). Each entry validates one value; the rest of the
# OMO schema is refused by name. Why these keys (each has a server-side consumer in OMO 3.0.9's headless plugin):
#   disabled_hooks    switches off OMO's own runtime hooks by name (the enum is OMO's schema).
#   disabled_skills   OMO skill names to hide from every agent.
#   agents            per-role OMO options that do not conflict with controller ownership (OMO 3.0.9 AgentOverrideConfig):
#                     `temperature` (0-2), `skills` (names), `mcps` (server names, OMO list syntax). Roles, model,
#                     variant, prompt and permission stay controller-owned, so they are refused here by name.
# Not allowed: anything that sets models or variants (role rows own them), per-agent prompts or permissions (the
# controller owns roles), companion, autoUpdate, presets, multiplexer, tmux, webfetch and fallback (retries spend model
# quota without the controller's accounting).
AGENT_OPTIONS = {'temperature': _valid_temperature, 'skills': _valid_skills, 'mcps': _valid_mcps}
# Per-role keys whose empty list is refused, with what the operator should write instead. The refusal names the key.
EMPTY_REFUSED = {
    'skills': 'omit skills to keep the OMO default, or name at least one skill',
    'mcps': 'omit mcps to keep the OMO default, or write ["ast_grep"] for no server beyond the controller search',
}
# `agents` is checked by _agents_problem in validate_operator (it names the bad role and option), so its entry is None.
ALLOWED: dict[str, Any] = {
    'disabled_hooks': lambda v: isinstance(v, list) and all(item in OMO_HOOKS for item in v),
    'disabled_skills': _is_string_list,
    'agents': None,
}


def validate_operator(doc: Any) -> dict:
    """The operator settings, checked: a JSON object whose keys are all in ALLOWED with valid values.

    Refuses with OperatorSettingsError naming the first bad key. An unknown key is refused, never ignored, so a typo
    cannot silently change nothing.
    """
    if not isinstance(doc, dict):
        raise OperatorSettingsError('operator settings must be a JSON object')
    for key in sorted(doc):
        if key not in ALLOWED:
            raise OperatorSettingsError(f'operator settings key {key!r} is not an allowed OMO setting '
                                        f'(allowed: {", ".join(sorted(ALLOWED))})')
        if key == 'agents':
            problem = _agents_problem(doc[key])
            if problem is not None:
                raise OperatorSettingsError(problem)
        elif not ALLOWED[key](doc[key]):
            raise OperatorSettingsError(f'operator settings value for {key!r} is not valid')
    return dict(doc)


def _agents_problem(agents: Any) -> str | None:
    """The first bad role, option or value in an `agents` value, named as `agents.<role>.<key>`; None if valid."""
    if not isinstance(agents, dict):
        return "operator settings value for 'agents' must be an object of roles"
    for role in sorted(agents):
        if role not in agent_roles.ROLES:
            return (f'operator settings key agents.{role} is not a role '
                    f'(roles: {", ".join(agent_roles.ROLES)})')
        opts = agents[role]
        if not isinstance(opts, dict):
            return f'operator settings value for agents.{role} must be an object'
        for key in sorted(opts):
            if key not in AGENT_OPTIONS:
                return (f'operator settings key agents.{role}.{key} is not an allowed option '
                        f'(allowed: {", ".join(sorted(AGENT_OPTIONS))})')
            if key in EMPTY_REFUSED and opts[key] == []:
                return f'operator settings value for agents.{role}.{key} is an empty list; {EMPTY_REFUSED[key]}'
            if not AGENT_OPTIONS[key](opts[key]):
                return f'operator settings value for agents.{role}.{key} is not valid'
    return None


def read_operator(state: Path) -> dict:
    """The validated operator settings in the runtime state dir. A missing file is no settings (an empty object)."""
    path = Path(state) / OPERATOR_FILE
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise OperatorSettingsError(f'operator settings are not a regular file: {path}',
                                    detail='operator settings are not a regular file; reset them to remove it')
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise OperatorSettingsError(f'operator settings cannot be read: {exc.__class__.__name__}',
                                    detail='operator settings cannot be read; reset them to replace the file') from exc
    return validate_operator(doc)


def mcp_warnings(operator: dict, configured: set[str]) -> dict[str, list[str]]:
    """Warnings for names typed in the operator's `mcps` that OMO would silently drop: {role: [messages]}.

    `operator` is the validated operator settings; `configured` is the managed `mcp.servers` names. OMO keeps a name only
    when it is a server OMO knows, and `ast_grep` is the controller's own, so both count as known. A configured server
    that no subagent names is not a warning: a role with no `mcps` inherits OMO's default, which may already include it
    (for example `exa` for the orchestrator), and OMO's own roles decide what they receive.
    """
    warnings: dict[str, list[str]] = {}
    known = set(configured) | set(CONTROLLER_MCPS)
    for role in agent_roles.ROLES:
        typed = operator.get('agents', {}).get(role, {}).get('mcps') or []
        unknown = [name for name in typed if not name.startswith('!') and name != '*' and name not in known]
        if unknown:
            warnings[role] = [
                f'{", ".join(unknown)} is not a configured MCP server, so OMO ignores it; add the server or remove the name']
    return warnings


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
        # `mcps` is written only when the operator set it, exactly as typed: OMO then uses that list in place of its own
        # default for the role. With none set the key is omitted, so OMO resolves the role's defaults itself (the
        # orchestrator's `["*", "!context7"]`, a subagent's own list). The controller's search needs no `mcps` entry:
        # its `ast_grep_*` permission is in ROLE_PERMISSIONS for every role. An operator `mcps` name is the operator's
        # server, so `context7` here is assignable: DISABLED_MCPS only keeps OMO's remote copies off.
        if 'mcps' in options:
            entry['mcps'] = list(options['mcps'])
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


class ConfigDirError(ValueError):
    """A directory `write` would delete from or write into is not a real directory inside the runtime base.

    Raised before anything is removed or written, so a symlinked ancestor (for example `home/.config` pointing outside
    the runtime state) cannot redirect the deletion or the write to a file the controller does not own. Not an
    OperatorSettingsError: the operator's settings are fine, the directory is not.
    """


def real_dir_under(base: Path, path: Path) -> None:
    """Require `path` to be a real directory, with no symlink from `base` (exclusive) down to it.

    A missing `path` is allowed (it is created): only the components that exist must be real. `base` is the runtime
    base the controller owns; `path` is under it. Raises ConfigDirError with the path relative to the base, not absolute.
    """
    base = Path(base)
    path = Path(path)
    try:
        rel = path.relative_to(base)
    except ValueError as exc:
        raise ConfigDirError('an OMO config directory is outside the runtime state') from exc
    current = base
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ConfigDirError(f'{current.relative_to(base)} is a symbolic link; replace it with a real directory '
                                 'inside the runtime state, then start again (nothing was removed)')
        if current.exists() and not current.is_dir():
            raise ConfigDirError(f'{current.relative_to(base)} is not a directory; nothing was removed')


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _check_search_dir(search_dir: Path, base: Path) -> None:
    """Refuse a search dir, or a symlinked prompts subdir, that is not inside the runtime base.

    A symlinked prompts subdir is refused because `is_dir()` follows it, so the cleanup would walk outside the base.
    """
    real_dir_under(base, search_dir)
    prompts = search_dir / PROMPTS_DIR
    if prompts.is_symlink():
        raise ConfigDirError(f'{prompts.relative_to(base)} is a symbolic link; replace it with a real directory, then '
                             'start again (nothing was removed)')


def _clean_search_dir(search_dir: Path) -> None:
    """Remove what OMO would read as an override from one of its config search dirs (issue #346 item 4).

    OMO reads `oh-my-opencode-slim.json[c]` and `oh-my-opencode-slim/<name>.md` (and `_append.md`) from every dir in
    getConfigSearchDirs: $OPENCODE_CONFIG_DIR and $XDG_CONFIG_HOME/opencode. The `.jsonc` form and the prompt files are
    removed here (a `.json` here is shadowed by the generated one in $OPENCODE_CONFIG_DIR, which OMO reads first); any
    other file in the dir is the operator's, and is left alone. The caller has checked the dirs (_check_search_dir).
    """
    for name in STALE_CONFIG_NAMES:
        _remove(search_dir / name)
    prompts = search_dir / PROMPTS_DIR
    if prompts.is_dir():
        for entry in prompts.iterdir():
            if entry.name.endswith('.md') or entry.is_symlink():
                _remove(entry)


def write(config_dir: Path, role_rows: dict, operator: dict, default_model: str | None = None, *,
          search_dirs: tuple[Path, ...] = (), base: Path) -> None:
    """Write the generated OMO config and append files into `config_dir`, removing anything else OMO would read.

    Removed: a `.jsonc` OMO config, every `<agent>.md` replacement prompt, and every `*_append.md` that is not one of
    the controller's five. The directory `oh-my-opencode-slim/` holds only the controller's append files afterwards.
    `search_dirs` are the other dirs OMO searches (the isolated XDG config dir): they are cleaned of OMO's override
    files and never written to, so a stale override there cannot replace a role's prompt.

    `base` is the runtime base (required: no caller may skip the check). Every directory this function deletes from or
    writes into must be a real directory with no symlink from `base` down to it, and the prompts subdirectories must not
    be symlinks or files. All of that is checked before anything is removed or written; otherwise ConfigDirError is
    raised and nothing changes.
    """
    config_dir = Path(config_dir)
    # Validate and build the document first: a refused operator setting writes nothing.
    text = json.dumps(generated_doc(role_rows, operator, default_model), indent=2, sort_keys=True) + '\n'
    other_dirs = [Path(other) for other in search_dirs if Path(other) != config_dir]
    _check_search_dir(config_dir, base)
    for other in other_dirs:
        _check_search_dir(other, base)
    prompts = config_dir / PROMPTS_DIR
    if prompts.exists() and not prompts.is_dir():
        raise ConfigDirError(f'{prompts.name} in the managed config is not a directory; nothing was removed')
    for other in other_dirs:
        _clean_search_dir(other)
    for name in STALE_CONFIG_NAMES:
        _remove(config_dir / name)
    prompts.mkdir(mode=0o700, exist_ok=True)
    wanted = {f'{role}_append.md' for role in agent_roles.ROLES}
    for entry in prompts.iterdir():
        if entry.name not in wanted:
            _remove(entry)
    for role in agent_roles.ROLES:
        _write_if_changed(prompts / f'{role}_append.md', agent_roles.APPEND_PROMPTS[role] + '\n')
    _write_if_changed(config_dir / GENERATED_NAME, text)
