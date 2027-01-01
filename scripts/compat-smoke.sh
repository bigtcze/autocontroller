#!/usr/bin/env bash
# Lightweight compatibility smoke for each distribution image (PR and main). Not the full suite:
# the full hermetic run happens on the runners (one `tests` job per group in scripts/test-groups.txt) and in release qualification.
# Checks that the distribution python3 is >= 3.11, that the runtime modules import without side
# effects, that the safe CLI entry points answer --help, and that config.example.json validates.
# Isolated like offline-tests.sh: temporary HOME, no credentials, blocking shims. Fails nonzero on any problem.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

TMP="$(mktemp -d)"
cleanup() { rm -rf -- "$TMP"; }
trap cleanup EXIT

mkdir -p -- "$TMP/home" "$TMP/shims"
chmod 700 -- "$TMP" "$TMP/home"
: > "$TMP/gitconfig"

export HOME="$TMP/home"
export GIT_CONFIG_GLOBAL="$TMP/gitconfig"
export GIT_CONFIG_NOSYSTEM=1
unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN
while IFS= read -r name; do
  case "$name" in
    *_API_KEY) unset "$name" ;;
    AUTOCONTROLLER_*|AUTONOMY_*|OPENCODE_*|OPENCODE|ENGRAM_*) unset "$name" ;;
  esac
done < <(compgen -e)

# Blocking shims: any accidental call fails loudly with a distinct exit code (same list as offline-tests.sh).
for name in gh opencode systemctl systemd-run loginctl sudo curl engram; do
  cat > "$TMP/shims/$name" <<EOF
#!/usr/bin/env bash
echo "compat smoke guard: $name blocked" >&2
exit 97
EOF
  chmod 755 -- "$TMP/shims/$name"
done
export PATH="$TMP/shims:$PATH"

cd -- "$ROOT"

echo "== python"
python3 --version
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "compat smoke requires python3 >= 3.11" >&2; exit 2; }

echo "== imports (side-effect-free runtime modules)"
# Each module is loaded from its file, so a missing file or a top-level error fails here.
# opencode-project-safe.py and the guard_*.py modules are not imported: guard_api reads AUTONOMY_* variables at import time.
python3 -B - <<'PY'
import importlib.util
import sys
from pathlib import Path

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))  # onboarding.py imports its sibling modules by name
for name in ('bootstrap_policy', 'release_policy', 'github_api', 'project_activity', 'lifecycle_base', 'lifecycle_liveness',
             'lifecycle_database', 'lifecycle_program', 'lifecycle_projects', 'lifecycle_release', 'lifecycle_service',
             'lifecycle_snapshot', 'lifecycle_legacy', 'lifecycle_project_recovery', 'lifecycle_engram', 'lifecycle_units',
             'lifecycle_diagnostics', 'lifecycle_removal', 'lifecycle_transition', 'lifecycle', 'release_artifacts', 'memory',
             'controller_base', 'controller_github', 'controller_protocol', 'controller_config', 'controller_quota',
             'controller_activation', 'controller_activity', 'controller_state', 'controller_checkout', 'controller_stall',
             'controller_recovery', 'controller_recovery_request', 'controller_execution',
             'controller_gates', 'controller_tasks', 'controller_progress', 'controller_standard', 'controller_selection',
             'controller_release_decision', 'controller_release_facts', 'controller_release_workflow',
             'controller_release_ticket', 'controller_release_publication', 'controller_release', 'controller_worker'):
    __import__(name)
    print('import ok:', name)
for file, name in (('autonomy-controller.py', 'autonomy_controller_smoke'), ('onboarding.py', 'onboarding_smoke')):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    print('import ok:', file)
PY

echo "== safe CLI --help (exits before any config, state or network access)"
python3 -B autonomy-controller.py --help > /dev/null
echo "help ok: autonomy-controller.py"
python3 -B onboarding.py --help > /dev/null
echo "help ok: onboarding.py"

echo "== config.example.json through the controller's validate_config (pure function)"
# The shipped example has no projects, and validate_config fails closed on that by design, so it is
# validated here as a template: one placeholder project (example-owner fixtures) is added to a copy in
# the temporary HOME. The shipped file is not modified.
python3 -B - <<'PY'
import importlib.util
import json
from pathlib import Path

ROOT = Path.cwd()
spec = importlib.util.spec_from_file_location('autonomy_controller_smoke', ROOT / 'autonomy-controller.py')
controller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(controller)
config = json.loads((ROOT / 'config.example.json').read_text(encoding='utf-8'))
config['projects'] = [{
    'name': 'example-project', 'repo': 'example-owner/example-project', 'directory': '/home/example/repositories/example-project',
    'project_owner': 'example-owner', 'project_number': 1,
}]
try:
    controller.validate_config(config)
except controller.ControllerError as exc:
    raise SystemExit(f'config.example.json rejected as a template: {exc}')
print('config ok: config.example.json (with one placeholder project)')
PY

echo "== compile every top-level runtime module in memory (no __pycache__, no import)"
# opencode-project-safe.py and the guard_*.py modules read AUTONOMY_* variables at import time, so they are compiled, not imported.
python3 -B - <<'PY'
from pathlib import Path

ROOT = Path.cwd()
for path in sorted(ROOT.glob('*.py')):
    if path.name.startswith('test'):
        continue
    compile(path.read_text(encoding='utf-8'), str(path), 'exec')
    print('compile ok:', path.name)
PY

echo "compat smoke passed"
