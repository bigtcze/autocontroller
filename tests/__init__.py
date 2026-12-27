"""Test package marker. The isolation rule lives in tests/isolation.py (issue #303).

Dotted runs (`python3 -m unittest tests.test_x`) import this package first; it makes tests/ importable by its
plain module names, as discovery and script mode already do, and imports isolation for the environment rule.
"""

import os
import sys

_TESTS = os.path.dirname(os.path.abspath(__file__))
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

import isolation  # noqa: E402,F401
