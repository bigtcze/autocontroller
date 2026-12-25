"""The controller as one unit for tests: autonomy-controller.py and every controller_*.py part (#157)."""
from __future__ import annotations

import importlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def source_paths() -> list[Path]:
    """The entry point first, then the parts by name."""
    parts = sorted(ROOT.glob('controller_*.py'))
    if not parts:
        raise AssertionError('no controller_*.py part found')
    return [ROOT / 'autonomy-controller.py', *parts]


def defines(entry, name: str) -> bool:
    """Whether the loaded entry point or any part has `name`; a removed name must be absent from all of them."""
    return any(hasattr(module, name) for module in
               (entry, *(importlib.import_module(path.stem) for path in source_paths()[1:])))
