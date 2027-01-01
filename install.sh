#!/usr/bin/env bash
set -euo pipefail
umask 077
# Run as the ordinary user who owns the AutoController install and its managed OpenCode/Engram runtime.
# --install-only updates program files without changing projects or starting work.
if [[ $EUID == 0 ]]; then echo 'Run as your normal OpenCode user, not root.' >&2; exit 2; fi
if [[ $# -gt 1 || ( $# == 1 && $1 != --install-only ) ]]; then echo 'Usage: bash install.sh [--install-only]' >&2; exit 2; fi
MODE=${1:-}
# /etc/os-release is a host file that is not part of this repository, so it cannot be checked here.
# shellcheck source=/dev/null
. /etc/os-release
case "${ID:-}:${VERSION_ID:-}" in
 debian:12|debian:13|ubuntu:24.04|ubuntu:26.04) ;;
 *) echo "Unsupported OS: ${ID:-unknown} ${VERSION_ID:-unknown}. Use Debian 12/13 or Ubuntu 24.04/26.04." >&2; exit 2;;
esac
[[ $(ps -p 1 -o comm=) == systemd ]] || { echo 'A systemd VM is required.' >&2; exit 2; }
export PATH="$HOME/.local/bin:$PATH"
TARGET="$HOME/scripts/autocontroller"
SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
UNIT_DIR="$HOME/.config/systemd/user"
[[ $(realpath -m -- "$TARGET") == "$TARGET" ]] || { echo 'Unsafe symlink in installation path.' >&2; exit 2; }
if systemctl --user is-active --quiet autocontroller.service 2>/dev/null; then
 echo 'Stop the existing AutoController before upgrading: systemctl --user stop autocontroller.service' >&2; exit 2
fi
# APT uses official distro and vendor repositories; no arbitrary curl|bash.
if [[ "$MODE" != --install-only ]]; then
 sudo -v
 sudo apt-get update
 sudo apt-get install -y --no-install-recommends ca-certificates curl git python3 python3-venv tar gzip extrepo
 if ! command -v gh >/dev/null || ! gh project link --help >/dev/null 2>&1 || ! grep -q -- --json <<<"$(gh pr checks --help)"; then
   tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
   curl --fail --silent --show-error --location --proto '=https' --max-time 60 https://cli.github.com/packages/githubcli-archive-keyring.gpg -o "$tmp"
   sudo install -d -m 755 /etc/apt/keyrings /etc/apt/sources.list.d
   sudo install -m 644 "$tmp" /etc/apt/keyrings/githubcli-archive-keyring.gpg
   printf 'deb [arch=%s signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main\n' "$(dpkg --print-architecture)" | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
   sudo apt-get update; sudo apt-get install -y gh
 fi
 if ! command -v mise >/dev/null; then
   sudo extrepo enable mise
   sudo apt-get update; sudo apt-get install -y mise
 fi
 sudo loginctl enable-linger "$(id -un)"
fi
python3 -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ is required"'
mkdir -p "$TARGET" "$TARGET/state" "$UNIT_DIR" "$HOME/.local/bin"
chmod 700 "$TARGET" "$TARGET/state"
# Pinned OpenCode, Engram and ast-grep packages under $TARGET/runtime, installed BEFORE any program file is copied:
# a failed download leaves the running install unchanged (the old program files and their packages stay).
# Offline archives are used only when supplied explicitly or when every locked asset is present next to the
# checkout; otherwise the pinned URLs are downloaded and verified against runtime.lock.json.
if [[ -n "${AUTOCONTROLLER_RUNTIME_ARCHIVES:-}" ]]; then
 python3 "$SOURCE/managed_runtime.py" runtime install --archives "$AUTOCONTROLLER_RUNTIME_ARCHIVES" --target "$TARGET"
elif python3 -c 'import json,os,sys; lock=json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if all(os.path.isfile(os.path.join(sys.argv[2], c["asset"])) for c in lock["components"].values()) else 1)' "$SOURCE/runtime.lock.json" "$SOURCE/.."; then
 python3 "$SOURCE/managed_runtime.py" runtime install --archives "$SOURCE/.." --target "$TARGET"
else
 python3 "$SOURCE/managed_runtime.py" runtime install --target "$TARGET"
fi
# Web service venv (hash-pinned, private to runtime/web-<sha12>): built before any program file is copied, with the
# same failure semantics as the runtime. The web service is independent of the controller and runtime units.
python3 "$SOURCE/management.py" web-env install --target "$TARGET"
for file in guard_api.py guard_sessions.py guard_checkout.py guard_marker.py guard_admission.py guard_settlement.py guard_recovery.py guard_pending.py guard_reviews.py opencode-project-safe.py opencode_probe.py ai_quota.py release_policy.py release_artifacts.py memory.py bootstrap_policy.py storage_connection.py storage_schema.py storage_projects.py storage_tasks.py storage_executions.py storage_releases.py storage_quota.py storage_models.py storage_transaction.py storage_import.py github_api.py dco.py lifecycle_base.py lifecycle_liveness.py lifecycle_database.py lifecycle_program.py lifecycle_projects.py lifecycle_release.py lifecycle_service.py lifecycle_snapshot.py lifecycle_legacy.py lifecycle_project_recovery.py lifecycle_engram.py lifecycle_units.py lifecycle_diagnostics.py lifecycle_removal.py lifecycle_transition.py onboarding.py lifecycle.py storage.py state_copy.py install.sh managed_runtime.py managed-runtime-shell agent_roles.py omo_config.py managed_mcp.py ast_grep_tools.py management.py web_app.py project_activity.py controller_base.py controller_github.py controller_protocol.py controller_config.py controller_quota.py controller_activation.py controller_activity.py controller_state.py controller_checkout.py controller_stall.py controller_recovery.py controller_recovery_request.py controller_execution.py controller_gates.py controller_tasks.py controller_progress.py controller_standard.py controller_selection.py controller_release_decision.py controller_release_facts.py controller_release_workflow.py controller_release_ticket.py controller_release_publication.py controller_release.py controller_worker.py autonomy-controller.py; do
 [[ "$SOURCE/$file" == "$TARGET/$file" ]] || install -m 700 "$SOURCE/$file" "$TARGET/$file"
done
for file in README.md config.example.json autocontroller.service autocontroller-runtime.service autocontroller-web.service web-requirements.txt runtime.lock.json LICENSE THIRD_PARTY.md; do
 [[ "$SOURCE/$file" == "$TARGET/$file" ]] || install -m 600 "$SOURCE/$file" "$TARGET/$file"
done
# Release archives carry VERSION and MANIFEST.sha256; source checkouts do not. A source
# install must never keep a stale release version from an earlier archive install.
for file in VERSION MANIFEST.sha256 PROGRAM.json BUNDLE.json; do
 if [[ -f "$SOURCE/$file" ]]; then
  [[ "$SOURCE/$file" == "$TARGET/$file" ]] || install -m 600 "$SOURCE/$file" "$TARGET/$file"
 else
  rm -f "$TARGET/$file"
 fi
done
for dir in skills standards tests licenses opencode-plugin; do
 mkdir -p "$TARGET/$dir"
 if [[ "$SOURCE" != "$TARGET" ]]; then cp -R "$SOURCE/$dir/." "$TARGET/$dir/"; fi
done
# web: only the compiled frontend (web/dist) is installed, never the source checkout's web/ (sources, node_modules).
# A release archive carries web/dist; a source checkout gets it only after `npm run build`. Neither makes it a failure:
# without web/dist the GUI shows its not-installed page and the CLI setup still works.
if [[ "$SOURCE" != "$TARGET" ]]; then
 if [[ -f "$SOURCE/web/dist/index.html" ]]; then
  rm -rf "$TARGET/web/dist"
  mkdir -p "$TARGET/web"
  cp -R "$SOURCE/web/dist" "$TARGET/web/dist"
 else
  # No stale GUI from an earlier install: without a built web/dist the installed copy must not keep one.
  rm -rf "$TARGET/web/dist"
 fi
fi
if [[ ! -e "$TARGET/config.json" ]]; then
 install -m 600 "$SOURCE/config.example.json" "$TARGET/config.json"
else
 echo 'Existing controller configuration and state preserved.'
fi
ln -sfn "$TARGET/autocontroller.service" "$UNIT_DIR/autocontroller.service"
ln -sfn "$TARGET/autocontroller-runtime.service" "$UNIT_DIR/autocontroller-runtime.service"
ln -sfn "$TARGET/autocontroller-web.service" "$UNIT_DIR/autocontroller-web.service"
ln -sfn "$TARGET/onboarding.py" "$HOME/.local/bin/autocontroller"
systemctl --user daemon-reload
if [[ "$MODE" == --install-only ]]; then
 # Loads the new web code when the service already runs; it never enables or starts it.
 systemctl --user try-restart autocontroller-web.service || true
 echo "Installed (not started). Run $HOME/.local/bin/autocontroller add or restart an existing configured service."
 exit 0
fi
# The web service is independent of the controller: a failure here is a warning and never blocks the controller.
systemctl --user enable --now autocontroller-web.service || echo 'warning: autocontroller-web.service could not be enabled or started; see docs/WEB.md' >&2
# On clean VMs this is the one entrypoint. Existing configured controllers are
# not automatically re-onboarded; choose add explicitly to enroll another repo.
if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1]))["projects"] else 1)' "$TARGET/config.json"; then
 echo 'Existing configuration found; use autocontroller add to enroll another repo.'
 systemctl --user enable --now autocontroller-runtime.service
 systemctl --user enable --now autocontroller.service
else
 # A fresh install finishes in the web setup wizard (see docs/INSTALLATION.md). Only the runtime starts here: the
 # controller starts when onboarding completes, so no autonomous work runs before the agents are assigned.
 systemctl --user enable --now autocontroller-runtime.service
 echo 'Installed. The managed runtime is running; the controller is not started yet.'
 echo 'Finish setup in the web GUI on port 8790: http://<this host>:8790/ (or through your reverse proxy).'
 echo "Setup wizard: sign in with the one-time token in $TARGET/state/web/setup-token (the file is removed once an admin exists)."
 echo 'The wizard needs the built GUI (web/dist); a release install without it shows "GUI not installed". Then use the CLI instead.'
 echo "CLI alternative: $HOME/.local/bin/autocontroller add"
 exit 0
fi
