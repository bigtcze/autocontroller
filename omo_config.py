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
# OMO's AST tools are disabled: the managed `ast_grep` MCP (ast_grep_tools.py) is the one structural search, and
# nothing may download or run a second ast-grep binary. OMO's native task_status/task_cancel duplicate the controller's
# task_tools.py (same names); the controller's are kept, so OMO's copies are disabled.
DISABLED_TOOLS = ('ast_grep_search', 'ast_grep_replace', 'task_status', 'task_cancel')

# OMO 3.0.9 hooks, copied from its schema (dist/config/schema.d.ts, DISABLED_HOOKS_VALUES).
OMO_HOOKS = ('phase-reminder', 'foreground-fallback', 'deepwork-goal', 'chat-headers', 'cache-monitor',
             'tool-loop-guard', 'search-path-guard', 'absolute-path-rescue', 'apply-patch', 'council-inject')
QUESTION_TIMEOUT_MIN_MS = 60000
QUESTION_TIMEOUT_MAX_MS = 2147483647


class OperatorSettingsError(ValueError):
    """An operator settings file that is unreadable, not an object, or has a key the controller does not allow."""


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


# The allow-list of OMO keys an operator may set (slice 3 edits these). Each entry validates one value; the rest of the
# OMO schema is refused by name. Why these keys:
#   disabled_hooks    switches off OMO's own runtime hooks by name (the enum is OMO's schema).
#   disabled_skills   OMO skill names to hide from every agent.
#   questionTimeoutMs bounded auto-answer for OMO's question tool, so an unattended run cannot block forever (0 is off).
# Not allowed: anything that sets models or variants (role rows own them), per-agent prompts or permissions (the
# controller owns roles), MCP and tool lists the controller enforces, marketplace, companion, autoUpdate, presets,
# multiplexer, tmux, webfetch and fallback (retries spend model quota without the controller's accounting).
ALLOWED: dict[str, Any] = {
    'disabled_hooks': lambda v: isinstance(v, list) and all(item in OMO_HOOKS for item in v),
    'disabled_skills': _is_string_list,
    'questionTimeoutMs': lambda v: (isinstance(v, int) and not isinstance(v, bool)
                                    and (v == 0 or QUESTION_TIMEOUT_MIN_MS <= v <= QUESTION_TIMEOUT_MAX_MS)),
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


def generated_doc(role_rows: dict, operator: dict) -> dict:
    """The effective OMO config: controller enforcement, role model/variant rows, then the validated operator settings."""
    doc: dict[str, Any] = {
        'autoUpdate': False,
        'marketplace': False,
        'companion': {'enabled': False},
        'disabled_agents': list(DISABLED_AGENTS),
        'disabled_mcps': list(DISABLED_MCPS),
        'disabled_tools': list(DISABLED_TOOLS),
    }
    agents: dict[str, dict[str, Any]] = {}
    for role in agent_roles.ROLES:
        row = role_rows.get(role) or {}
        if row.get('model') is None:
            continue
        entry: dict[str, Any] = {'model': row['model']}
        if row.get('variant') is not None:
            entry['variant'] = row['variant']
        agents[role] = entry
    if agents:
        doc['agents'] = agents
    doc.update(validate_operator(operator))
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


def write(config_dir: Path, role_rows: dict, operator: dict) -> None:
    """Write the generated OMO config and append files into `config_dir`, removing anything else OMO would read.

    Removed: a `.jsonc` OMO config, every `<agent>.md` replacement prompt, and every `*_append.md` that is not one of
    the controller's five. The directory `oh-my-opencode-slim/` holds only the controller's append files afterwards.
    """
    config_dir = Path(config_dir)
    # Validate and build the document first: a refused operator setting writes nothing.
    text = json.dumps(generated_doc(role_rows, operator), indent=2, sort_keys=True) + '\n'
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
