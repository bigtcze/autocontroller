"""Versioned repository onboarding contract, separate from runtime state."""
from __future__ import annotations
import base64
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Version of the packaged standards/GOLDEN_STANDARD.md, independent of the application version. Raise it only when the
# standard's requirements change, together with the title and marker rule in that file.
VERSION = '2'
MARKER = '.agents/STANDARD_VERSION'
ROOT = Path(__file__).resolve().parent
REQUIRED = ('AGENTS.md', '.agents/CHARTER.md', '.agents/PRODUCT_SCOPE.md',
            '.agents/ARCHITECTURE.md', '.agents/GUARDRAILS.md', '.agents/SECURITY.md',
            '.agents/CODE_QUALITY.md', '.agents/TEST_STRATEGY.md', '.agents/DOCUMENTATION.md',
            '.agents/DEFINITION_OF_DONE.md', '.agents/RELEASE_QUALITY.md', '.agents/STANDARD_VERSION',
            '.github/workflows/required.yml', '.github/workflows/release.yml')
MISE = ('mise.toml', '.mise.toml', '.mise/config.toml')
RENOVATE = ('renovate.json', 'renovate.json5', '.github/renovate.json', '.github/renovate.json5', '.renovaterc', '.renovaterc.json', '.renovaterc.json5')


def parse_version(text: str) -> int | None:
    """A standard version is a positive whole number; anything else is None."""
    value = text.strip()
    return int(value) if re.fullmatch(r'[1-9][0-9]{0,5}', value, re.ASCII) else None


def marker_version(contents: Any) -> int | None:
    """The version in one GitHub contents answer for the marker file; None when it is malformed."""
    if not isinstance(contents, dict) or contents.get('encoding') != 'base64':
        return None
    try:
        return parse_version(base64.b64decode(str(contents.get('content') or '')).decode())
    except ValueError:  # malformed base64 or UTF-8
        return None


def accepts(marker: int | None, target: str, *, upgrade: bool = False) -> bool:
    """Whether a candidate's marker satisfies a task that targets ``target``.

    The packaged version may have moved since the task was created: work finished for the task's own target stays
    valid, and work done from the packaged text is valid too. Outside that range a marker was never requested.
    An upgrade never finishes below its target, even when a controller rollback lowered the packaged version: its
    closed Issue would then read as a declined version.
    """
    low, high = sorted((int(target), int(VERSION)))
    return marker is not None and (int(target) if upgrade else low) <= marker <= high


def standard_text() -> str:
    # Read only trusted packaged standards, never derive this policy from an issue.
    return (ROOT/'standards'/'GOLDEN_STANDARD.md').read_text(encoding='utf-8')


def prompt(base: str) -> str:
    return ('\n\nCONTROLLER-OWNED REPOSITORY BOOTSTRAP (authorized during onboarding).\n'
            f'Target base branch: {base}. Golden standard version: {VERSION}.\n'
            'The first PR must adapt the repository to the following standard. '
            'The repository may be new and AGENTS.md may not exist yet. '
            'Do not implement unrelated features. Preserve existing contracts and protections.\n\n'
            + standard_text())


def upgrade_prompt(base: str) -> str:
    return ('\n\nCONTROLLER-OWNED GOLDEN STANDARD UPGRADE (authorized by the operator\'s global setting).\n'
            f'Target base branch: {base}. Golden standard version: {VERSION}.\n'
            'The standard below is cumulative: compare the repository with all of it, whatever version it had before. '
            'Reconcile only the requirements that apply to this repository and are not met yet. Keep equivalent or '
            'stronger existing controls and project-specific contracts; add no duplicate checks, mandatory paid '
            'services, unrelated refactoring or repository-wide reformatting. Do not change remote repository settings; '
            'list any that need the owner in the PR. Never lower an existing standard version. '
            f'Set {MARKER} to the version above in the same PR, and record in the PR which requirements were '
            'already met, changed or not applicable. Give this standard to the final oracle review.\n\n'
            + standard_text())


def missing(paths: set[str]) -> list[str]:
    result = [p for p in REQUIRED if p not in paths]
    if not paths.intersection(MISE): result.append('mise configuration')
    if not paths.intersection(RENOVATE): result.append('Renovate configuration')
    return result


def remote_errors(gh_json: Callable[..., Any], repo: str, sha: str, version: str, *, upgrade: bool = False) -> list[str]:
    # GitHub contents at the exact candidate commit; no mutable branch lookup.
    tree = gh_json('api', f'repos/{repo}/git/trees/{sha}?recursive=1')
    if tree.get('truncated') or not isinstance(tree.get('tree'), list):
        raise ValueError('Cannot verify complete bootstrap tree')
    paths = {x['path'] for x in tree['tree'] if x.get('type') == 'blob' and x.get('mode') in ('100644','100755') and x.get('size',0)>0}
    errors = missing(paths)
    if MARKER in paths:
        if not accepts(marker_version(gh_json('api', f'repos/{repo}/contents/{MARKER}?ref={sha}')), version, upgrade=upgrade):
            expected = max(int(version), int(VERSION)) if upgrade else VERSION
            errors.append(f'Incorrect {MARKER} (expected {expected})')
    return errors
