#!/usr/bin/env python3
"""Export the management API OpenAPI document to web/openapi.json, using the web venv (FastAPI lives there).

The venv interpreter is resolved by management.py (never hardcoded). Requires `python3 management.py web-env install`.
Used by `mise run api`; the committed file is what web/ generates its types from.
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'web' / 'openapi.json'


def main() -> int:
    sys.path.insert(0, str(ROOT))
    import management as mgmt
    python = mgmt.python_of(mgmt.web_venv_dir(ROOT))
    if not python.is_file():
        print(f'web venv missing; run: python3 {ROOT / "management.py"} web-env install', file=sys.stderr)
        return 2
    proc = subprocess.run([str(python), str(ROOT / 'web_app.py'), '--export-openapi', str(OUT)],
                          cwd=str(ROOT), timeout=120, check=False)
    return proc.returncode


if __name__ == '__main__':
    sys.exit(main())
