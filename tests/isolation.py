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

Service control (issue #339). A direct `python3 -m unittest` run has no offline-runner PATH shims, so a fixture that
misses a mock can reach the real user manager. This module therefore does two things, for every invocation form:
- it removes the session-bus variables (XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS) from os.environ, so a child
  process, an absolute path or `sh -c` cannot reach the live user manager through them;
- it installs an audit hook on subprocess.Popen. A program named systemctl, systemd-run or loginctl is resolved the
  way exec would resolve it (through the child's PATH). It is refused with ServiceControlRefused, before anything
  runs, unless its real path is inside the temporary directory. Every test double and offline shim lives there
  (mktemp or tempfile), so those keep working. A program that cannot be resolved is refused too.
Limits: the hook sees only subprocess.Popen; os.exec*, os.posix_spawn called directly, and a shell that runs
systemctl by name are not covered by it. The bus variables are what stop the shell case.
Both the requested name and the realpath's basename are checked, so a symlink under another name still counts.
"""

import os
import sys
import tempfile
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

AMBIENT_PREFIXES = ("AUTOCONTROLLER_", "AUTONOMY_", "OPENCODE_", "ENGRAM_")
AMBIENT_NAMES = frozenset({"OPENCODE"})
BUS_NAMES = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
SERVICE_CONTROL = frozenset({"systemctl", "systemd-run", "loginctl"})


class ServiceControlRefused(BaseException):
    """A test tried to run a service-control program outside the temporary directory.

    It is a BaseException on purpose. Production code catches OSError and Exception around systemctl and turns a
    failure into a warning (the web restart does), so a refused call would read as a success. This one propagates.
    """


def is_ambient(name: str) -> bool:
    return name in AMBIENT_NAMES or name.startswith(AMBIENT_PREFIXES)


def strip_ambient() -> None:
    for name in [key for key in os.environ if is_ambient(key)]:
        del os.environ[name]
    for name in BUS_NAMES:
        os.environ.pop(name, None)


def _resolve(program: str, env) -> str | None:
    """The file exec would run for `program`: a path with a directory part as given, else the first executable on the
    child's PATH (the process PATH when env is None)."""
    if os.path.dirname(program):
        return program
    for directory in os.get_exec_path(env):
        candidate = os.path.join(directory, program)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _refuse_service_control(event: str, args: tuple) -> None:
    if event != "subprocess.Popen":
        return
    executable, _argv, _cwd, env = args
    program = os.fsdecode(executable)
    found = _resolve(program, env)
    real = os.path.realpath(found) if found else None
    # The name asked for and the name it resolves to both count: a symlink named otherwise still reaches systemctl.
    if os.path.basename(program) not in SERVICE_CONTROL and (
        real is None or os.path.basename(real) not in SERVICE_CONTROL
    ):
        return
    temp_root = Path(os.path.realpath(tempfile.gettempdir()))
    if real is not None and Path(real).is_relative_to(temp_root):
        return
    raise ServiceControlRefused(f"test refused {program}: it resolves to {real or 'nothing'}, not under {temp_root}")


strip_ambient()
sys.addaudithook(_refuse_service_control)
