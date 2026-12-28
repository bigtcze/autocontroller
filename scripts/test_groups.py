"""Resolve offline test groups from scripts/test-groups.txt (see that file for the format).

Usage: python3 scripts/test_groups.py ROOT GROUP | python3 scripts/test_groups.py --names ROOT
Prints the module names of GROUP, one per line. `rest` is every tests/test_*.py that no listed group names.
Exits non-zero, printing the reason to stderr, for an unknown group, a listed module that does not exist, or a
module listed twice. Shared by scripts/offline-tests.sh and tests/test_repository_contracts.py.
"""
import sys
from pathlib import Path

GROUP_FILE = Path('scripts') / 'test-groups.txt'


def parse(root: Path) -> dict[str, list[str]]:
    """Group name -> module names, as listed in scripts/test-groups.txt."""
    groups: dict[str, list[str]] = {}
    for line in (root / GROUP_FILE).read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        name, _, modules = line.partition(':')
        name = name.strip()
        if name in groups or name == 'rest':
            raise ValueError(f'test group defined twice or reserved: {name}')
        groups[name] = [m.strip() for m in modules.split(',') if m.strip()]
    return groups


def resolve(root: Path, wanted: str) -> list[str]:
    """Module names of `wanted`; `rest` is every test module that no listed group names."""
    groups = parse(root)
    listed: list[str] = [m for modules in groups.values() for m in modules]
    for module in listed:
        if listed.count(module) > 1:
            raise ValueError(f'test module listed in more than one group: {module}')
        if not (root / 'tests' / f'{module}.py').is_file():
            raise ValueError(f'test group names a module that does not exist: {module}')
    if wanted == 'rest':
        every = sorted(p.stem for p in (root / 'tests').glob('test_*.py'))
        return [m for m in every if m not in set(listed)]
    if wanted not in groups:
        names = ', '.join([*sorted(groups), 'rest'])
        raise ValueError(f'unknown test group: {wanted} (groups: {names})')
    return groups[wanted]


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == '--names':
        # Every group name, the listed ones in file order and `rest` last: what the no-argument runner executes.
        try:
            names = [*parse(Path(argv[2])), 'rest']
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print('\n'.join(names))
        return 0
    if len(argv) != 3:
        print('usage: test_groups.py ROOT GROUP | test_groups.py --names ROOT', file=sys.stderr)
        return 2
    try:
        modules = resolve(Path(argv[1]), argv[2])
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    print('\n'.join(modules))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
