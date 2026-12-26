#!/usr/bin/env bash
# Scan the tracked lockfiles at a pull request's head and base and fail on NEW serious known vulnerabilities.
#
# Usage: osv-pr-check.sh HEAD_DIR BASE_DIR OUT_DIR
#
# osv-scanner exit status (cmd/osv-scanner/internal/cmd/run.go at v2.8.1): 0 no findings, 1 vulnerabilities
# found, 127 generic error, 128 no packages found, 129 API failed. Only 0 and 1 are a usable scan; any other
# status fails closed. A lockfile missing from either checkout fails closed too, so removing a lockfile cannot
# hide its findings.
set -euo pipefail

if [[ $# -ne 3 ]]; then
  echo "usage: osv-pr-check.sh HEAD_DIR BASE_DIR OUT_DIR" >&2
  exit 2
fi
head_dir=$1
base_dir=$2
out=$3
mkdir -p "$out"

# Relative lockfile paths; both checkouts must carry each one.
lockfiles=(web/package-lock.json web-requirements.txt)

scan() {
  # $1 source checkout dir, $2 lockfile, $3 output JSON. Returns osv-scanner's status without aborting the script.
  local status=0
  osv-scanner scan -L "$1/$2" --format json --output-file "$3" >/dev/null 2>"$3.err" || status=$?
  case "$status" in
    0 | 1) return 0 ;;
    *)
      echo "osv-scanner failed on $2 in $1 with exit $status; refusing to pass" >&2
      cat "$3.err" >&2 || true
      return 1
      ;;
  esac
}

for lock in "${lockfiles[@]}"; do
  if [[ ! -f "$head_dir/$lock" || ! -f "$base_dir/$lock" ]]; then
    echo "lockfile $lock missing from head or base; refusing to pass" >&2
    exit 1
  fi
  name="${lock//\//_}"
  scan "$head_dir" "$lock" "$out/head-$name.json"
  scan "$base_dir" "$lock" "$out/base-$name.json"
  python3 "$head_dir/scripts/osv_new_findings.py" "$out/base-$name.json" "$out/head-$name.json"
done
echo "osv: no new serious known vulnerabilities in ${lockfiles[*]}"
