"""Remove ambient AutoController, OpenCode and Engram variables from the test process (issue #303).

A test run from a managed shell inherits AUTOCONTROLLER_RUNTIME_STATE and the controller database paths. Runtime
and web code would then read or write an installed runtime. Importing this module, before any project import,
removes the same names that scripts/offline-tests.sh unsets, so every way of running a test module gets the
hermetic environment: `python3 -m unittest`, `discover -s tests`, plain discover, script mode and the offline groups.

It lives in tests/ itself so that script mode (tests/ at sys.path[0]) can import it as `isolation`.
tests/__init__.py puts tests/ on sys.path and imports this module for the dotted form.

Script mode also has no repository root on sys.path (modules such as dco.py sit there), so this module adds it too.
That is the only sys.path rule: every test module already relied on the repository root, and it now gets it in
every invocation form.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

AMBIENT_PREFIXES = ("AUTOCONTROLLER_", "AUTONOMY_", "OPENCODE_", "ENGRAM_")
AMBIENT_NAMES = frozenset({"OPENCODE"})


def is_ambient(name: str) -> bool:
    return name in AMBIENT_NAMES or name.startswith(AMBIENT_PREFIXES)


def strip_ambient() -> None:
    for name in [key for key in os.environ if is_ambient(key)]:
        del os.environ[name]


strip_ambient()
