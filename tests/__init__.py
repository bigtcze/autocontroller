"""Test package: removes ambient AutoController, OpenCode and Engram variables from os.environ (issue #303).

A test run from a managed shell inherits AUTOCONTROLLER_RUNTIME_STATE and the controller database paths; the
runtime and web code would then read or write the installed runtime. Every tests/test_*.py imports this package
before any project import, so direct `python3 -m unittest` runs get the same hermetic environment as
scripts/offline-tests.sh (which removes the same names in bash). `discover -s tests` does not import the package
by itself, which is why each test module imports it explicitly.
"""
import os

AMBIENT_PREFIXES = ('AUTOCONTROLLER_', 'AUTONOMY_', 'OPENCODE_', 'ENGRAM_')
AMBIENT_NAMES = frozenset({'OPENCODE'})


def is_ambient(name: str) -> bool:
    return name in AMBIENT_NAMES or name.startswith(AMBIENT_PREFIXES)


for _name in [key for key in os.environ if is_ambient(key)]:
    del os.environ[_name]
