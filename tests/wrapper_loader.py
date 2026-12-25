"""Load the safe wrapper by path under a given environment, with fresh guard modules each time.

The guard_*.py modules read AUTONOMY_* at import (guard_api binds ROOT, PROJECT_NAME, REAL and DB_PATH), so a
second load in the same process must not reuse a guard module bound to an earlier environment or to a deleted
temporary directory. load_wrapper() removes every guard_* module from sys.modules before the load and again
after it. No other module is touched: managed_runtime and the rest keep their module objects, so exception
classes and patches that other test modules hold still match. The loaded guard modules are returned on the
wrapper as ``wrapper.guards`` (a dict by module name), so a test patches the module that owns a name.
"""
import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / 'opencode-project-safe.py'


def _drop_guard_modules():
    for name in [m for m in sys.modules if m.startswith('guard_')]:
        del sys.modules[name]


def load_wrapper(name='opencode_project_safe', **env):
    """Return the wrapper module loaded by path with ``env`` applied at import time."""
    sys.path.insert(0, str(ROOT))  # the wrapper imports its guard_*.py parts by name
    _drop_guard_modules()
    try:
        with patch.dict(os.environ, env):
            spec = importlib.util.spec_from_file_location(name, str(WRAPPER))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.guards = {m: sys.modules[m] for m in sys.modules if m.startswith('guard_')}
            return module
    finally:
        _drop_guard_modules()
        sys.path.remove(str(ROOT))
