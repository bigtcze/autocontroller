#!/usr/bin/env bash
# Fully offline regression suite with an isolated HOME, no credentials and
# blocking shims for every tool that could reach GitHub, OpenCode, systemd,
# privilege escalation, the network or the Engram runtime.
#
# No argument: the full suite (python3 -m unittest discover). With one argument, a group name from
# scripts/test-groups.txt: only that group's modules, in the same hermetic environment, verbose.
# Usage: scripts/offline-tests.sh [GROUP]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $# -gt 1 ]]; then
  echo "usage: scripts/offline-tests.sh [GROUP]" >&2
  exit 2
fi

# Group modules come from the one definition file. Unknown groups, extra arguments and a listed module that
# does not exist fail here, before anything runs.
GROUP_MODULES=()
if [[ $# -eq 1 ]]; then
  if ! GROUP_TEXT="$(python3 "$ROOT/scripts/test_groups.py" "$ROOT" "$1")"; then
    exit 2  # the helper has already printed the reason
  fi
  mapfile -t GROUP_MODULES <<< "$GROUP_TEXT"
fi

# The product targets the distribution python3 (>= 3.11). Fail before doing anything else.
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "offline tests require python3 >= 3.11; found: $(python3 --version 2>&1)" >&2
  exit 2
fi

TMP="$(mktemp -d)"
cleanup() { rm -rf -- "$TMP"; }
trap cleanup EXIT

mkdir -p -- "$TMP/home" "$TMP/shims"
chmod 700 -- "$TMP" "$TMP/home"
: > "$TMP/gitconfig"

# Hermetic environment: no inherited identity, credentials, user git config, or
# controller/OpenCode/Engram state. The suite is often run from a shell that is itself
# inside a controller-managed OpenCode session, so the ambient AUTOCONTROLLER_*,
# AUTONOMY_*, OPENCODE_*, OPENCODE and ENGRAM_* variables are removed too. Otherwise
# ProjectWorker.env() (which copies os.environ) would pass them into the fake agent
# (for example AUTOCONTROLLER_LEARNING_INSTRUCTIONS would give a selection session a
# learning grant). The E2E tests also remove these prefixes per test (see E2EBase).
export HOME="$TMP/home"
export GIT_CONFIG_GLOBAL="$TMP/gitconfig"
export GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME="offline-test" GIT_AUTHOR_EMAIL="offline-test@example.invalid"
export GIT_COMMITTER_NAME="offline-test" GIT_COMMITTER_EMAIL="offline-test@example.invalid"
unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN
while IFS= read -r name; do
  case "$name" in
    *_API_KEY) unset "$name" ;;
    AUTOCONTROLLER_*|AUTONOMY_*|OPENCODE_*|OPENCODE|ENGRAM_*) unset "$name" ;;
  esac
done < <(compgen -e)

# Blocking shims: any accidental call fails loudly with a distinct exit code.
for name in gh opencode systemctl systemd-run loginctl sudo curl engram journalctl; do
  cat > "$TMP/shims/$name" <<EOF
#!/usr/bin/env bash
echo "offline test guard: $name blocked" >&2
exit 97
EOF
  chmod 755 -- "$TMP/shims/$name"
done
export PATH="$TMP/shims:$PATH"

cd -- "$ROOT"
if [[ $# -eq 0 ]]; then
  python3 -m unittest discover -s tests -v
else
  # Same test ids and verbosity as discovery (`test_x.Class.test_y`). tests/ is put at the front of sys.path inside
  # this process only, as discovery does; PYTHONPATH is never exported, so child processes see the same environment
  # as in the full run. unittest.main exits non-zero on failures, import errors and zero tests.
  python3 -c 'import sys, unittest
sys.path.insert(0, sys.argv.pop(1))
unittest.main(module=None, argv=["unittest", "-v", *sys.argv[1:]])' "$ROOT/tests" "${GROUP_MODULES[@]}"
fi
