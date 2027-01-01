#!/usr/bin/env bash
# Fully offline regression suite with an isolated HOME, no credentials and
# blocking shims for every tool that could reach GitHub, OpenCode, systemd,
# privilege escalation, the network or the Engram runtime.
#
# No argument: every group of scripts/test-groups.txt plus `rest`, each run as its own hermetic child
# (`scripts/offline-tests.sh GROUP`, with its own temporary HOME, git config and shims), at most TEST_JOBS at a time
# (default: min(nproc, groups); TEST_JOBS=1 runs them one after another). Each group's output is printed whole, as
# each group finishes (completion order), followed by a summary. Exits non-zero if any group fails, crashes or runs
# no tests.
# With one argument, a group name from scripts/test-groups.txt: only that group's modules, verbose, one process.
# An OpenCode agent session (OPENCODE_SESSION_ID set; its children inherit it) runs it only on a clean checkout whose
# HEAD tree is ORACLE_APPROVED_TREE, the tree of the oracle's approve line (issue #368). Elsewhere there is no gate.
# Usage: scripts/offline-tests.sh [GROUP]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $# -gt 1 ]]; then
  echo "usage: scripts/offline-tests.sh [GROUP]" >&2
  exit 2
fi

# The product targets the distribution python3 (>= 3.11). Fail before doing anything else.
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "offline tests require python3 >= 3.11; found: $(python3 --version 2>&1)" >&2
  exit 2
fi

# ----- agent-session gate (issue #368) ----------------------------------------------------------------------------------
# Before the independent oracle approves the exact committed tree, an agent runs only focused tests. After approval the
# full suite runs once, on that tree, with ORACLE_APPROVED_TREE set to the tree of the approve line. This checks that the
# agent names HEAD's tree on a clean checkout; it does not check that an approve exists (docs/ARCHITECTURE.md). Git
# errors fail closed. The refusal does not print the tree: the safeguard is the agent's explicit statement of which tree
# was approved, not secrecy (AGENTS.md shows the command that prints it). Runs before the OPENCODE_*
# variables are removed below, so the suite's own children still see the session and pass the same gate.
if [[ -n "${OPENCODE_SESSION_ID:-}" ]]; then
  agent_refuse() {
    echo "offline tests refused in an agent session: $1" >&2
    echo "Before oracle approves the committed tree, run only focused tests, for example: python3 -m unittest tests.test_x.Class" >&2
    echo "After approval, on a clean checkout, run this once with ORACLE_APPROVED_TREE set to the tree in the approve line." >&2
    exit 2
  }
  if ! status="$(git -C "$ROOT" status --porcelain 2>/dev/null)"; then
    agent_refuse "cannot read the git checkout"
  fi
  if [[ -n "$status" ]]; then
    agent_refuse "the checkout is not clean"
  fi
  if ! tree="$(git -C "$ROOT" rev-parse 'HEAD^{tree}' 2>/dev/null)"; then
    agent_refuse "cannot read the HEAD tree"
  fi
  if [[ "${ORACLE_APPROVED_TREE:-}" != "$tree" ]]; then
    agent_refuse "ORACLE_APPROVED_TREE does not name the HEAD tree"
  fi
fi

# ----- no argument: run every group as a concurrent child --------------------------------------------------------
if [[ $# -eq 0 ]]; then
  # Group names come from the one definition file, `rest` last.
  mapfile -t ALL_GROUPS < <(python3 "$ROOT/scripts/test_groups.py" --names "$ROOT")
  total=${#ALL_GROUPS[@]}
  if (( total == 0 )); then
    echo "no test groups defined in scripts/test-groups.txt" >&2
    exit 2
  fi
  JOBS="${TEST_JOBS:-}"
  if [[ -z "$JOBS" ]]; then
    JOBS="$(nproc 2>/dev/null || echo 1)"
  fi
  if ! [[ "$JOBS" =~ ^[1-9][0-9]*$ ]]; then
    echo "TEST_JOBS must be a positive integer; found: $JOBS" >&2
    exit 2
  fi
  if (( JOBS > total )); then
    JOBS=$total
  fi

  # Each group runs in its own session (setsid, util-linux), so a stop reaches all of its test processes. This is
  # needed by every no-argument run, including TEST_JOBS=1. A single group (`offline-tests.sh GROUP`) does not use it.
  if ! command -v setsid >/dev/null 2>&1; then
    echo "the no-argument offline run needs setsid (util-linux); run one group with: scripts/offline-tests.sh GROUP" >&2
    exit 2
  fi

  WORK="$(mktemp -d)"
  declare -A PID_OF=()   # group -> pid of its child (a session and process-group leader, see setsid below)
  declare -A RC_OF=()    # group -> exit status, once it has finished

  # shellcheck disable=SC2329  # invoked by the EXIT trap below
  stop_children() {
    # Signal every child that is still running, as a process group (setsid made each one its own), then wait for it.
    local group
    for group in "${!PID_OF[@]}"; do
      if [[ -z "${RC_OF[$group]+x}" ]]; then
        kill -TERM -- "-${PID_OF[$group]}" 2>/dev/null || true
      fi
    done
    for group in "${!PID_OF[@]}"; do
      if [[ -z "${RC_OF[$group]+x}" ]]; then
        wait "${PID_OF[$group]}" 2>/dev/null || true
      fi
    done
  }
  # shellcheck disable=SC2329  # invoked by the EXIT trap below
  cleanup_all() {
    stop_children
    rm -rf -- "$WORK"
  }
  trap cleanup_all EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  start_group() {
    local group="$1"
    # setsid: the child is its own session and process-group leader, so one signal to -PID reaches all of its tests.
    setsid bash "$ROOT/scripts/offline-tests.sh" "$group" > "$WORK/$group.log" 2>&1 &
    PID_OF["$group"]=$!
  }

  # Start up to JOBS groups in declared order (largest first is set in test-groups.txt). Whenever one finishes,
  # print its whole output and start the next. TEST_JOBS=1 gives one group at a time.
  next=0
  running=0
  while (( next < total || running > 0 )); do
    while (( running < JOBS && next < total )); do
      start_group "${ALL_GROUPS[$next]}"
      next=$((next + 1))
      running=$((running + 1))
    done
    sleep 0.2
    for group in "${ALL_GROUPS[@]}"; do
      pid="${PID_OF[$group]:-}"
      if [[ -n "$pid" && -z "${RC_OF[$group]+x}" ]] && ! kill -0 "$pid" 2>/dev/null; then
        set +e
        wait "$pid"
        RC_OF["$group"]=$?
        set -e
        running=$((running - 1))
        echo "===== group $group: exit ${RC_OF[$group]} ====="
        cat -- "$WORK/$group.log"
        echo
      fi
    done
  done

  # Summary: the child's own `Ran N tests` line and exit status, one line per group.
  failed=0
  echo "===== offline suite summary: $total groups, $JOBS at a time ====="
  for group in "${ALL_GROUPS[@]}"; do
    rc="${RC_OF[$group]:-125}"
    # `|| true`: a child that crashed before its `Ran N tests` line must still get a summary row (set -o pipefail).
    ran="$(grep -E '^Ran [0-9]+ tests?' "$WORK/$group.log" | tail -n 1 | awk '{print $2}' || true)"
    ran="${ran:-0}"
    status="ok"
    if (( rc != 0 )); then
      status="FAILED (exit $rc)"
      failed=$((failed + 1))
    elif [[ "$ran" == "0" ]]; then
      status="FAILED (no tests ran)"
      failed=$((failed + 1))
    fi
    printf '  %-16s %6s tests  %s\n' "$group" "$ran" "$status"
  done
  if (( failed > 0 )); then
    echo "offline suite: $failed of $total group(s) failed" >&2
    exit 1
  fi
  echo "offline suite: all $total groups passed"
  exit 0
fi

# ----- one group: the hermetic single process ---------------------------------------------------------------------
# Reached only with exactly one argument (the no-argument case returned above, and extra arguments were refused).
# Group modules come from the one definition file. Unknown groups and a listed module that does not exist fail here,
# before anything runs.
if ! GROUP_TEXT="$(python3 "$ROOT/scripts/test_groups.py" "$ROOT" "$1")"; then
  exit 2  # the helper has already printed the reason
fi
mapfile -t GROUP_MODULES <<< "$GROUP_TEXT"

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
# WorkerState.env() (which copies os.environ) would pass them into the fake agent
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
# Test ids and verbosity are those of discovery (`test_x.Class.test_y`). tests/ is put at the front of sys.path inside
# this process only; PYTHONPATH is never exported, so child processes see the same environment. unittest.main exits
# non-zero on failures, import errors and zero tests.
python3 -c 'import sys, unittest
sys.path.insert(0, sys.argv.pop(1))
unittest.main(module=None, argv=["unittest", "-v", *sys.argv[1:]])' "$ROOT/tests" "${GROUP_MODULES[@]}"
