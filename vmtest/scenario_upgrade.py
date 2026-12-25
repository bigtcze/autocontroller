"""Upgrade scenario (#127): a v1.1.1 install with seeded state, updated in place to V2.0.0, rebooted, rolled back.

Steps (names as registered in harness.SCENARIOS['upgrade']):
  boot, a preconditions, stage v2.0.0, b1 baseline, b2 stand-ins and config, b3 pre-seed Engram, b4 v1.1.1 install,
  c seed memory record and personal-config manifest, d update to v2.0.0, e post-update checks, f reboot,
  g rollback to v1.1.1 with --restore-state, j collect logs.

Shared helpers are imported from the existing modules, never copied: _ready, _main_pid, _unit_state_strict and _wait
(scenario_fresh), the reboot step (scenario_persist) and log collection (scenario_engram). _no_personal_setup is not
used here: this scenario has a personal OpenCode config on purpose and proves it stays byte-identical.

Secrets: no password or key is passed in argv, printed in a step detail or saved as an artifact. The seed scripts
receive their input on stdin. One documented guest-only exception: seed_memory.py passes the short-lived memory grant
token to v1.1.1's own `memory.py --token ... record` CLI in argv. That CLI has no other input path. The token never
reaches the host, a log or an artifact, is cleared in a finally, and lives only in the disposable guest.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from . import baseline, gh_releases, scenario_engram, scenario_fresh, scenario_persist
from .runner import ScenarioAbort
from .scenario import (CANDIDATE_RELEASE_DIR, CANDIDATE_TAG, GUEST_HOME, INSTALL, RUNTIME_SERVICE, SERVICE, require,
                       root_run, save, ssh_out, step_preconditions, step_stage_candidate_release, sudo_out,
                       user_unit_state)
from .scenario_fresh import WEB_SERVICE, _budget, _main_pid, _ready, _unit_state_strict, _wait

BASELINE_TAG = 'v1.1.1'
BASELINE_DIR = f'{GUEST_HOME}/release/autocontroller-{BASELINE_TAG}'     # extracted v1.1.1 release (install.sh here)
PERSONAL_OPENCODE_DIRS = (f'{GUEST_HOME}/.opencode', f'{GUEST_HOME}/.config/opencode')
PERSONAL_ABSENT = f'{GUEST_HOME}/.local/share/opencode'
OMO_CONFIG = f'{GUEST_HOME}/.config/opencode/oh-my-opencode-slim.json'
OPENCODE_STAND_IN = f'{GUEST_HOME}/.opencode/bin/opencode'
GH_STAND_IN = f'{GUEST_HOME}/.local/bin/gh'
CONFIG_JSON = f'{INSTALL}/config.json'
MEMORY_PROJECT = 'example-repo'
MEMORY_REPO = 'example-owner/example-repo'
MEMORY_QUERY = 'vmtest upgrade seed'
SEED_ENGRAM = f'{GUEST_HOME}/.local/state/vmtest/seed_engram.py'
SEED_MEMORY = f'{GUEST_HOME}/.local/state/vmtest/seed_memory.py'
ENGRAM_SOCKET_DIR = '/run/user/{uid}/autocontroller-memory'
ACTIVE_JSON = f'{INSTALL}/state/memory/active.json'
TRANSITION = f'{INSTALL}/updates/transition.json'
INCOMING = f'{INSTALL}/rollback/incoming'
RUNTIME_LOCK = f'{INSTALL}/runtime.lock.json'
ROLE_SEED = {                                 # two roles with distinct models; one with a variant
    'orchestrator': ('openai/gpt-example-1', 'high'),
    'fixer': ('anthropic/claude-example-2', None),
}
ROLE_UNSEEDED = 'explorer'
# Waits, in seconds at KVM scale (scaled by wait_factor through scenario_fresh._wait). Counted in the budget test.
UPDATE_SETTLE_SECONDS = 900          # roles present AND runtime and controller active AND _ready, after the update
PID_STABLE_SECONDS = 15              # two MainPID samples this far apart must match (inside the settled wait)
# PATH for the update and the rollback. release_artifacts runs a bare `gh`, and the only gh in this guest is the stand-in
# in ~/.local/bin: v1.1.1's install.sh finds it there (it prepends that directory itself) and so installs no real gh. A
# non-interactive ssh command does not get ~/.local/bin; an operator's login shell does (~/.profile).
LOGIN_PATH = f'PATH={GUEST_HOME}/.local/bin:$PATH'
ROLLBACK_SETTLE_SECONDS = 900        # rollback command to settled controller readiness
BASELINE_READY_SECONDS = 900         # v1.1.1 controller ready after install.sh (b4)
REBOOT_WEB_SECONDS = 300             # web unit active after the reboot (f)
REBOOT_READY_SECONDS = 900           # controller ready after the reboot (f)
INSTALL_TIMEOUT_SECONDS = 1500       # the full v1.1.1 install.sh (APT, runtime fetch)
STAGE_TIMEOUT_SECONDS = 300


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest_diff(before: dict, after: dict) -> list[str]:
    """Compare two personal-config manifests: {path: {'type', 'mode', 'sha256' or 'target'}}.

    Returns one human-readable line per difference (added, removed, changed type, mode or content). An empty list
    means byte-identical trees: same paths, same types, same modes and same digests or link targets."""
    problems: list[str] = []
    for path in sorted(set(before) | set(after)):
        if path not in after:
            problems.append(f'removed: {path}')
        elif path not in before:
            problems.append(f'added: {path}')
        else:
            old, new = before[path], after[path]
            for key in ('type', 'mode', 'sha256', 'target'):
                if old.get(key) != new.get(key):
                    problems.append(f'changed {key}: {path} ({old.get(key)!r} -> {new.get(key)!r})')
    return problems


def parse_manifest(text: str) -> dict:
    """Parse the guest manifest printed by MANIFEST_SCRIPT: one line per entry, tab-separated.

    Format: `F<TAB>path<TAB>mode<TAB>sha256` for regular files, `L<TAB>path<TAB>mode<TAB>target` for links and
    `D<TAB>path<TAB>mode<TAB>-` for directories. Any other line is refused, so a malformed read fails closed."""
    result: dict = {}
    for line in text.splitlines():
        parts = line.split('\t')
        if len(parts) != 4 or parts[0] not in ('F', 'L', 'D', 'A') \
                or not (re.fullmatch(r'[0-7]{3,4}', parts[2]) or (parts[0] == 'A' and parts[2] == '-')):
            raise ScenarioAbort(f'malformed manifest line: {line[:120]!r}')
        kind, path, mode, value = parts
        if kind == 'A':
            result[path] = {'type': 'absent'}
        elif kind == 'F':
            if not re.fullmatch(r'[0-9a-f]{64}', value):
                raise ScenarioAbort(f'manifest file digest malformed for {path}')
            result[path] = {'type': 'file', 'mode': mode, 'sha256': value}
        elif kind == 'L':
            result[path] = {'type': 'link', 'mode': mode, 'target': value}
        else:
            result[path] = {'type': 'dir', 'mode': mode}
    return result


# Runs as tester. Walks the personal OpenCode trees (not following links), prints one line per entry. The absent
# data dir is checked as a path, so its appearance is also a difference. Run with `python3 -c MANIFEST_SCRIPT ROOTS`.
MANIFEST_SCRIPT = (
    'import hashlib, os, stat, sys\n'
    'out = []\n'
    'def entry(p, st):\n'
    '    mode = oct(stat.S_IMODE(st.st_mode))[2:]\n'
    '    if stat.S_ISLNK(st.st_mode):\n'
    '        out.append("L\\t%s\\t%s\\t%s" % (p, mode, os.readlink(p)))\n'
    '    elif stat.S_ISDIR(st.st_mode):\n'
    '        out.append("D\\t%s\\t%s\\t-" % (p, mode))\n'
    '    elif stat.S_ISREG(st.st_mode):\n'
    '        with open(p, "rb") as h: digest = hashlib.sha256(h.read()).hexdigest()\n'
    '        out.append("F\\t%s\\t%s\\t%s" % (p, mode, digest))\n'
    '    else:\n'
    '        out.append("X\\t%s\\t%s\\t-" % (p, mode))\n'
    'for root in sys.argv[1:]:\n'
    '    if not os.path.lexists(root):\n'
    '        out.append("A\\t" + root + "\\t-\\t-"); continue\n'
    '    entry(root, os.lstat(root))\n'
    '    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):\n'
    '        for name in sorted(dirnames + filenames):\n'
    '            p = os.path.join(dirpath, name)\n'
    '            entry(p, os.lstat(p))\n'
    'print("\\n".join(out))\n'
)


def personal_manifest(ctx) -> dict:
    """Manifest of the personal OpenCode trees and the absent data dir, read as tester (the trees are tester-owned)."""
    roots = [*PERSONAL_OPENCODE_DIRS, PERSONAL_ABSENT]
    out = ssh_out(ctx, 'tester', ['python3', '-c', MANIFEST_SCRIPT, *roots], timeout=120)
    return parse_manifest(out)


def require_personal_identical(ctx, before: dict, what: str) -> None:
    """The personal OpenCode trees are byte-identical to the manifest taken before the update (the stand-in binary
    included). The stand-in's own call log lives under ~/.local/state and is outside these roots."""
    problems = manifest_diff(before, personal_manifest(ctx))
    require(not problems, f'personal OpenCode trees changed {what}: {problems[:5]}')


def unit_links(ctx, unit: str) -> tuple[bool, bool]:
    """(unit link resolves into INSTALL, default.target.wants link resolves into INSTALL). Each link must exist as a
    link (`test -L`) and its target must exist (`test -e`: `readlink -f` alone still prints a path for a dangling
    link), then `readlink -f` is compared with INSTALL/<unit>. The raw readlink text is not compared: systemd may write
    the wants link as a relative target or point it at the unit link in ~/.config/systemd/user, and the product accepts
    those forms (lifecycle_units._owned_wants_link)."""
    unit_path = f'{GUEST_HOME}/.config/systemd/user/{unit}'
    wants_path = f'{GUEST_HOME}/.config/systemd/user/default.target.wants/{unit}'
    result = []
    for link in (unit_path, wants_path):
        proc = ctx.ssh.run('tester', ['sh', '-c', f'test -L {link} && test -e {link} && readlink -f {link} || echo none'],
                           timeout=60, check=False)
        target = proc.stdout.decode('utf-8', 'replace').strip()
        result.append(target == f'{INSTALL}/{unit}')
    return result[0], result[1]


def read_roles(ctx) -> dict[str, str]:
    """`autocontroller roles list` as {role: text after 'ROLE: '}. Read-only; fails if the output is not parseable."""
    out = ssh_out(ctx, 'tester', ['sh', '-c', f'{GUEST_HOME}/.local/bin/autocontroller roles list'], timeout=120)
    roles: dict[str, str] = {}
    for line in out.splitlines():
        match = re.fullmatch(r'([a-z]+): (.+)', line.strip())
        if match:
            roles[match.group(1)] = match.group(2)
    return roles


def roles_settled(ctx) -> bool:
    """The V2 import has finished: every seeded role reads its imported model and variant, and the unseeded role is
    still the runtime default. A partial import (one seeded role, or a missing variant) is not settled."""
    roles = read_roles(ctx)
    for role, (model, variant) in ROLE_SEED.items():
        expected = f'{model} variant={variant}' if variant else model
        if roles.get(role) != expected:
            return False
    return roles.get(ROLE_UNSEEDED) == '(runtime default)'


def memory_readable(ctx, topic_key: str) -> bool:
    """True when `autocontroller memory inspect OWNER/REPO --query KEY` returns a line for this topic_key. The query is
    the topic key itself: v1.1.1 stores `title + ' ' + key` as the Engram content (memory.py record branch), so the key
    is what the search can match. Read-only, as tester."""
    text = ssh_out(ctx, 'tester', ['sh', '-c', f'{GUEST_HOME}/.local/bin/autocontroller memory inspect {MEMORY_REPO} '
                                                 f'--query {topic_key}'], timeout=120)
    return f'topic_key={topic_key}' in text


def main_pids(ctx) -> dict[str, int]:
    return {SERVICE: _main_pid(ctx, SERVICE), RUNTIME_SERVICE: _main_pid(ctx, RUNTIME_SERVICE)}


def _baseline_record(ctx) -> dict:
    """The pinned v1.1.1 record from ctx.data['packages'] (load_packages re-verified its digest on the host)."""
    base = ctx.data['packages']['baseline']
    require(base.get('tag') == BASELINE_TAG, f'baseline tag {base.get("tag")!r}, expected {BASELINE_TAG}')
    return base


def step_stage_baseline(ctx) -> str:
    """b1: put the v1.1.1 archive in the guest as tester, check its digest with the algorithm recorded in the pin,
    refuse a mismatch before extraction, then extract it to ~/release/autocontroller-v1.1.1."""
    base = _baseline_record(ctx)
    data = Path(base['archive']).read_bytes()
    algorithm = base['algorithm']
    require(algorithm == 'sha256', f'baseline digest algorithm {algorithm!r} is not sha256')
    expected = base['digest']
    require(_sha(data) == expected, 'host copy of the baseline archive does not match its recorded digest')
    archive = f'{GUEST_HOME}/release/autocontroller-{BASELINE_TAG}.tar.gz'
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 700 {GUEST_HOME}/release && rm -rf {archive} {BASELINE_DIR}'],
                timeout=60)
    ctx.ssh.run('tester', ['sh', '-c', f'umask 077 && cat > {archive}'], timeout=STAGE_TIMEOUT_SECONDS, stdin=data)
    guest = ssh_out(ctx, 'tester', ['sha256sum', archive], timeout=120).split()[0]
    if guest != expected:
        # Fail closed before any extraction: the archive is not touched further.
        ctx.ssh.run('tester', ['rm', '-f', archive], timeout=60, check=False)
        raise ScenarioAbort(f'guest baseline digest {guest} does not match the pinned digest')
    ctx.ssh.run('tester', ['sh', '-c', f'tar -xzf {archive} -C {GUEST_HOME}/release'], timeout=STAGE_TIMEOUT_SECONDS)
    require(ctx.ssh.run('tester', ['test', '-f', f'{BASELINE_DIR}/install.sh'], timeout=60,
                        check=False).returncode == 0, 'extracted v1.1.1 release has no install.sh')
    return f'{BASELINE_TAG} archive {len(data)} bytes; guest SHA-256 matches the pin; extracted to {BASELINE_DIR}'


def step_stand_ins_and_config(ctx) -> str:
    """b2: git, the project checkout and the gh stand-in come from scenario_persist.step_stand_in_project (HEAD's gh
    stand-in is a superset of v1.1.1's). The opencode stand-in is byte-identical to v1.1.1's and goes under the
    personal location, where the personal-config manifest will watch it. Then config.json gets update_repository
    (the gh fixture repository) and a distinctive release setting, before the v1.1.1 install reads it."""
    _install_prerequisites(ctx)
    _ensure_install_dir(ctx)
    scenario_persist.step_stand_in_project(ctx)
    _install_opencode_stand_in(ctx)
    _write_omo_roles(ctx)
    _stage_release_fixture(ctx)
    _amend_config(ctx)
    return ('git installed as root (preconditions proved it absent); project checkout, gh stand-in and config.json '
            f'written; opencode stand-in at {OPENCODE_STAND_IN}; OMO roles written; {CONFIG_JSON} sets '
            f'{scenario_fresh.CONFIG_KEY} and release.maintenance_days 21')


def _install_prerequisites(ctx) -> None:
    """Root APT step: git (the stand-in project runs it; preconditions prove it absent for the fresh scenario) and
    python3-venv. python3-venv is the documented operator prerequisite for migrating to V2 (docs/MIGRATION.md): V2's
    update builds the web venv with `python3 -m venv`, and v1.1.1's install.sh does not install python3-venv. Without
    it the update refuses before anything is stopped ('web venv build failed'). Bounded, non-interactive APT as vmadmin."""
    env = 'DEBIAN_FRONTEND=noninteractive'
    proc = root_run(ctx, ['env', env, 'apt-get', 'update'], timeout=STAGE_TIMEOUT_SECONDS)
    require(proc.returncode == 0, f'apt-get update exited {proc.returncode}')
    proc = root_run(ctx, ['env', env, 'apt-get', 'install', '-y', 'git', 'python3-venv'], timeout=STAGE_TIMEOUT_SECONDS)
    require(proc.returncode == 0, f'apt-get install git python3-venv exited {proc.returncode}')
    for package in ('git', 'python3-venv'):
        require(ctx.ssh.run('vmadmin', ['dpkg', '-s', package], timeout=30, check=False).returncode == 0,
                f'{package} not installed after apt-get')


def _ensure_install_dir(ctx) -> None:
    """INSTALL as a tester-owned mode 0700 directory before the v1.1.1 install (install.sh creates it the same way)."""
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 700 {INSTALL}'], timeout=60)
    mode = ssh_out(ctx, 'tester', ['stat', '-c', '%a', INSTALL]).strip()
    require(mode == '700', f'{INSTALL} mode {mode}, expected 700')


def _install_opencode_stand_in(ctx) -> None:
    """The opencode stand-in (byte-identical to v1.1.1's and HEAD's) under the personal location. It is installed only in
    this scenario; its call log is written under ~/.local/state and is excluded from the personal-config manifest."""
    stand_in = (ctx.repo_root / 'vmtest' / 'guest' / 'opencode').read_bytes()
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 755 {GUEST_HOME}/.opencode/bin && umask 022 && '
                                         f'cat > {OPENCODE_STAND_IN} && chmod 755 {OPENCODE_STAND_IN}'],
                timeout=60, stdin=stand_in)
    require(ctx.ssh.run('tester', ['test', '-x', OPENCODE_STAND_IN], timeout=30, check=False).returncode == 0,
            'opencode stand-in is not executable')


def _write_omo_roles(ctx) -> None:
    """The personal Oh My OpenCode Slim config, in the accepted format (top-level preset naming a preset, each role an
    object with model `provider/model` and an optional variant). The V2 import reads it once; it is never written by the
    product. Written 0600 under the personal config dir."""
    roles = {}
    for role, (model, variant) in ROLE_SEED.items():
        entry = {'model': model}
        if variant:
            entry['variant'] = variant
        roles[role] = entry
    doc = {'preset': 'vmtest', 'presets': {'vmtest': roles}}
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 700 {GUEST_HOME}/.config/opencode && umask 077 && '
                                         f'cat > {OMO_CONFIG}'],
                timeout=60, stdin=(json.dumps(doc, indent=2, sort_keys=True) + '\n').encode())


def _stage_release_fixture(ctx) -> None:
    """The gh fixture: v2.0.0 as the latest release, in the fixture repository the stand-in serves. update_repository is
    set to that repository in _amend_config. Only the candidate tag is needed, so the tags tuple is (v2.0.0,)."""
    fixture = gh_releases.build_fixture(ctx.data['packages'], latest=CANDIDATE_TAG, tags=(CANDIDATE_TAG,))
    staged = f'{GUEST_HOME}/.local/state/vmtest/release-fixture.tar.gz'
    ctx.ssh.run('tester', ['sh', '-c', f'mkdir -p -m 700 {GUEST_HOME}/.local/state/vmtest && umask 077 && '
                                         f'cat > {staged}'], timeout=STAGE_TIMEOUT_SECONDS, stdin=fixture)
    ctx.ssh.run('tester', ['sh', '-c', f'rm -rf {gh_releases.FIXTURE_DIR} && mkdir -p -m 700 {gh_releases.FIXTURE_DIR}'
                                         f' && tar -xzf {staged} -C {gh_releases.FIXTURE_DIR} && rm -f {staged}'],
                timeout=STAGE_TIMEOUT_SECONDS)
    # The gh stand-in at GH_STAND_IN is written once, by step_stand_in_project (same bytes); it is not rewritten here.


def _amend_config(ctx) -> None:
    """config.json (0600) gets update_repository = the fixture repository and release.maintenance_days = 21 with
    enabled false. Set before the v1.1.1 install so the file can be compared byte-for-byte later without any edit."""
    cfg = json.loads(sudo_out(ctx, ['cat', CONFIG_JSON]))
    cfg[scenario_fresh.CONFIG_KEY] = gh_releases.REPO
    project = cfg['projects'][0]
    release = project.get('release') if isinstance(project.get('release'), dict) else {}
    release.update({'enabled': False, 'maintenance_days': 21})
    project['release'] = release
    ctx.ssh.run('tester', ['sh', '-c', f'umask 077 && cat > {CONFIG_JSON}.new && chmod 600 {CONFIG_JSON}.new && '
                                         f'mv {CONFIG_JSON}.new {CONFIG_JSON}'],
                timeout=60, stdin=(json.dumps(cfg, indent=2) + '\n').encode())
    require(sudo_out(ctx, ['stat', '-c', '%a', CONFIG_JSON]).strip() == '600', 'config.json mode is not 600')


def _socket_dir(ctx) -> str:
    return ENGRAM_SOCKET_DIR.format(uid=ctx.data['tester_uid'])


def step_preseed_engram(ctx) -> str:
    """b3: a pre-existing Engram generation at the baseline pin (v3.7.2, literals in vmtest/baseline.py), created by the
    extracted v1.1.1 memory.py before the v1.1.1 install runs. The socket directory is created first at mode 0700
    under the user runtime dir (no lingering yet, so the directory lives only while this session holds it; the seed
    runs in this same ssh call). The seed script is sent on stdin; the pinned values are argv literals."""
    pin = baseline.BASELINE_ENGRAM
    sock = _socket_dir(ctx)
    script = (f'set -e; mkdir -p -m 700 {sock}; chmod 700 {sock}; '
              f'XDG_RUNTIME_DIR=/run/user/{ctx.data["tester_uid"]} python3 - {BASELINE_DIR} {INSTALL}/state '
              f'{pin["tag"]} {pin["url"]} {pin["archive_sha256"]} {pin["archive_size"]} {pin["member"]} '
              f'{pin["binary_sha256"]} {pin["binary_size"]}')
    seed = (ctx.repo_root / 'vmtest' / 'guest' / 'seed_engram.py').read_bytes()
    proc = ctx.ssh.run('tester', ['sh', '-c', script], timeout=STAGE_TIMEOUT_SECONDS, check=False, stdin=seed)
    save(ctx, 'seed-engram.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'Engram pre-seed exited {proc.returncode}: '
                                  f'{proc.stderr.decode("utf-8", "replace")[-300:]}')
    seeded = json.loads(proc.stdout.decode('utf-8', 'replace').strip().splitlines()[-1])
    require(seeded.get('version') == pin['tag'], f'seeded Engram version {seeded.get("version")!r}, expected {pin["tag"]}')
    ctx.data['seeded_generation'] = seeded['generation']
    active = json.loads(sudo_out(ctx, ['cat', ACTIVE_JSON]))
    require(active == {'generation': seeded['generation'], 'version': pin['tag']},
            f'active.json {active} does not name the seeded generation at {pin["tag"]}')
    require(re.fullmatch(r'gen-[0-9a-f]{16}', seeded['generation']) is not None, 'generation name is not gen-<16 hex>')
    return (f'Engram {pin["tag"]} generation {seeded["generation"]} created through the v1.1.1 memory.py; '
            'active.json names it; checked-boot written')


def step_install_baseline(ctx) -> str:
    """b4: the full v1.1.1 install.sh with the example project in config.json. It keeps the existing config and state/
    (install.sh l.44-68), enables and starts the controller because projects is non-empty (l.79-81), and so the
    controller creates controller.db and syncs projects before the memory seed. Then _ready for its PID."""
    proc = ctx.ssh.run('tester', ['sh', '-c', f'cd {BASELINE_DIR} && bash install.sh </dev/null'],
                       timeout=INSTALL_TIMEOUT_SECONDS, check=False)
    save(ctx, 'install-baseline.stdout.txt', proc.stdout.decode('utf-8', 'replace'))
    save(ctx, 'install-baseline.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'v1.1.1 install.sh exited {proc.returncode}, expected 0')
    require(b'Existing configuration found' in proc.stdout, 'v1.1.1 install did not keep the existing configuration')
    version = installed_version(ctx)
    require(version == {'tag': BASELINE_TAG, 'commit': ctx.data['packages']['baseline']['commit']},
            f'installed VERSION {version} is not the v1.1.1 baseline')
    require(ssh_out(ctx, 'vmadmin', ['loginctl', 'show-user', 'tester', '-p', 'Linger']).strip() == 'Linger=yes',
            'lingering not enabled after the v1.1.1 install')
    require(user_unit_state(ctx, SERVICE) in ('active', 'activating'), f'{SERVICE} not started by the v1.1.1 install')
    scenario_fresh._wait(ctx, lambda: _ready(ctx), BASELINE_READY_SECONDS,
                         'v1.1.1 controller ready (ready.json for the current PID)')
    active = json.loads(sudo_out(ctx, ['cat', ACTIVE_JSON]))
    require(active.get('generation') == ctx.data['seeded_generation'] and active.get('version') == baseline.BASELINE_ENGRAM['tag'],
            'active.json changed during the v1.1.1 install: the seeded generation was replaced')
    journal = sudo_out(ctx, ['journalctl', f'_SYSTEMD_USER_UNIT={SERVICE}', '--no-pager', '-n', '2000'])
    require(journal.strip(), 'controller journal unreadable after the v1.1.1 start')
    require('Engram installed/upgraded' not in journal and 'Engram upgrade failed' not in journal,
            'the first v1.1.1 start logged an Engram install or upgrade: the pre-seeded generation was not used')
    return (f'install.sh exit 0, existing configuration kept; VERSION {BASELINE_TAG} at the baseline commit; linger yes; '
            f'controller ready; active.json still names {ctx.data["seeded_generation"]} at {baseline.BASELINE_ENGRAM["tag"]}; '
            'no Engram install or upgrade in the first v1.1.1 start')


def installed_version(ctx) -> dict:
    """VERSION of the installed tree (tag and commit), read as root (tester-private tree)."""
    raw = sudo_out(ctx, ['cat', f'{INSTALL}/VERSION'])
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ScenarioAbort(f'installed VERSION is not JSON: {exc}') from exc


def _config_digest(ctx) -> str:
    """sha256 of config.json as root-read bytes (the file is tester-owned 0600 and must be byte-identical later)."""
    return _sha(sudo_out(ctx, ['cat', CONFIG_JSON]).encode('utf-8'))


def _grant_rows(ctx) -> int:
    """Rows in memory_grants of the live controller database, read-only as tester (sqlite URI mode=ro)."""
    script = ('import sqlite3, sys; c = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True, timeout=10); '
              'print(c.execute("SELECT count(*) FROM memory_grants").fetchone()[0])')
    out = ssh_out(ctx, 'tester', ['python3', '-c', script, f'{INSTALL}/state/controller.db'], timeout=60)
    require(out.strip().isdigit(), f'memory_grants row count unreadable: {out[:80]!r}')
    return int(out.strip())


def step_seed_memory(ctx) -> str:
    """c: one observation through the INSTALLED v1.1.1 memory.py grant and `record` CLI, while the v1.1.1 controller
    runs (it owns the Engram socket). seed_memory.py clears its grant in a finally. Then: the id and status, the
    grant row gone, no failure marker, the entry found by `memory inspect`. The personal-config manifest and the
    config.json digest are recorded here for the later byte-identity checks."""
    seed = (ctx.repo_root / 'vmtest' / 'guest' / 'seed_memory.py').read_bytes()
    proc = ctx.ssh.run('tester', ['sh', '-c', f'python3 - {INSTALL} {MEMORY_PROJECT} {MEMORY_REPO} 1'],
                       timeout=300, check=False, stdin=seed)
    save(ctx, 'seed-memory.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'memory seed exited {proc.returncode}: {proc.stderr.decode("utf-8", "replace")[-300:]}')
    answer = json.loads(proc.stdout.decode('utf-8', 'replace').strip().splitlines()[-1])
    require(answer.get('status') == 'candidate' and isinstance(answer.get('id'), int),
            f'record answer {answer.get("status")!r}, expected candidate with an integer id')
    topic_key = answer.get('topic_key')
    require(isinstance(topic_key, str) and re.fullmatch(r'[0-9a-f]{64}', topic_key) is not None,
            'record did not return a sha256 topic_key')
    require(_grant_rows(ctx) == 0, 'memory grant row still present after the seed')
    require(not _marker_exists_guest(ctx), 'memory failure marker present after the seed')
    require(memory_readable(ctx, topic_key), 'seeded record not found by memory inspect')
    ctx.data['memory_topic_key'] = topic_key
    ctx.data['memory_id'] = answer['id']
    ctx.data['config_digest_before'] = _config_digest(ctx)
    ctx.data['personal_before'] = personal_manifest(ctx)
    require(ctx.data['personal_before'].get(PERSONAL_ABSENT, {}).get('type') == 'absent',
            f'{PERSONAL_ABSENT} exists before the update')
    return (f'record id {answer["id"]} status candidate topic_key {topic_key[:12]}...; grant row removed; no failure '
            'marker; memory inspect finds it; personal manifest recorded')


def _marker_exists_guest(ctx) -> bool:
    return scenario_persist._marker_exists(ctx)


def step_update_to_v2(ctx) -> str:
    """d: the V2 update from the extracted candidate, with update_repository at the gh fixture (latest v2.0.0), no
    record, no updates/action.json expected. Then one bounded wait (_wait_settled_and_stable): roles imported, runtime
    and controller active, _ready for the current MainPID, and the same MainPIDs seen settled again PID_STABLE_SECONDS
    later. The role import can queue a restart after roles are written, so the PID check is part of the wait."""
    proc = ctx.ssh.run('tester', ['sh', '-c', f'{LOGIN_PATH} && cd {CANDIDATE_RELEASE_DIR} && python3 onboarding.py '
                                               f'update --install-root {INSTALL} --yes'],
                       timeout=INSTALL_TIMEOUT_SECONDS, check=False)
    save(ctx, 'update-v2.stdout.txt', proc.stdout.decode('utf-8', 'replace'))
    save(ctx, 'update-v2.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'update to v2.0.0 exited {proc.returncode}, expected 0')

    second = _wait_settled_and_stable(ctx, UPDATE_SETTLE_SECONDS)
    ctx.data['settled_pids'] = second
    return (f'update exit 0; roles imported; settled with runtime and controller active and ready; MainPIDs '
            f'{second} unchanged over {PID_STABLE_SECONDS}s')


def _settled_once(ctx) -> dict[str, int] | None:
    """One sample of the settled state. Returns the MainPIDs when roles, both unit states and readiness all hold, or
    None when any of them does not hold yet. A ScenarioAbort from a read (for example _main_pid while a unit is
    between processes during the role-import restart) means 'not yet', not a failure: only the bounded wait decides."""
    try:
        if not (roles_settled(ctx) and _unit_state_strict(ctx, RUNTIME_SERVICE) == 'active'
                and _unit_state_strict(ctx, SERVICE) == 'active' and _ready(ctx)):
            return None
        return main_pids(ctx)
    except ScenarioAbort:
        return None


def _wait_settled_and_stable(ctx, seconds: float) -> dict[str, int]:
    """One bounded wait for the post-update state: settled, then the same MainPIDs after PID_STABLE_SECONDS, settled
    again. The role import commits the roles and then queues a runtime restart with --no-block, which also restarts the
    controller, so a settled sample can be followed by a restart. A PID change after a settled sample therefore keeps
    the wait going (the new PIDs must settle and then hold). The wait ends in a pass only when the same PIDs are seen
    settled twice, PID_STABLE_SECONDS apart. Otherwise it fails at the deadline."""
    deadline = time.monotonic() + _budget(ctx, seconds)
    while True:
        first = _settled_once(ctx)
        if first is not None:
            time.sleep(PID_STABLE_SECONDS)
            second = _settled_once(ctx)
            if second is not None and second == first:
                return second
        require(time.monotonic() < deadline,
                f'settled state with stable MainPIDs not reached within {_budget(ctx, seconds):.0f}s '
                f'(roles imported, runtime and controller active, controller ready, PIDs unchanged over '
                f'{PID_STABLE_SECONDS}s)')
        time.sleep(5)


def _installed_engram_tag(ctx) -> str:
    """The pin of the INSTALLED V2 runtime.lock.json (read as root). Never a literal: the product pin may move."""
    lock = json.loads(sudo_out(ctx, ['cat', RUNTIME_LOCK]))
    tag = (((lock.get('components') or {}).get('engram') or {}).get('tag'))
    require(isinstance(tag, str) and re.fullmatch(r'v\d+\.\d+\.\d+', tag) is not None,
            'installed runtime.lock.json has no Engram tag')
    return tag


def _assert_units_v2(ctx) -> None:
    """The unit states docs/OPERATIONS.md documents for a V2 tree: the controller, runtime and web units are active,
    and each unit link and default.target.wants link resolves into INSTALL (the links `systemctl --user enable`
    creates). A failed or empty systemctl read raises through _unit_state_strict."""
    for unit in (SERVICE, RUNTIME_SERVICE, WEB_SERVICE):
        state = _unit_state_strict(ctx, unit)
        require(state == 'active', f'{unit} ActiveState {state!r} after the update, expected active')
        enabled = ssh_out(ctx, 'tester', ['systemctl', '--user', 'is-enabled', unit], timeout=60).strip()
        require(enabled == 'enabled', f'{unit} is-enabled {enabled!r}, expected enabled')
        unit_link, wants_link = unit_links(ctx, unit)
        require(unit_link, f'{unit} unit link does not resolve into {INSTALL}')
        require(wants_link, f'{unit} default.target.wants link does not resolve into {INSTALL}')


def _assert_engram_pin(ctx) -> dict:
    """The active generation's Engram version equals the pin of the INSTALLED V2 runtime.lock.json. Both values are
    read at run time; the baseline literal (v3.7.2) is never compared here, so a later pin bump cannot pass by
    accident or fail because of the baseline. Returns the active.json document for the report."""
    pin = _installed_engram_tag(ctx)
    active = json.loads(sudo_out(ctx, ['cat', ACTIVE_JSON]))
    require(active.get('version') == pin,
            f'active Engram version {active.get("version")!r} != installed lock pin {pin!r}')
    return active


def _assert_no_transition_left(ctx) -> None:
    for path in (TRANSITION, INCOMING):
        present = ssh_out(ctx, 'tester', ['sh', '-c', f'test -e {path} && echo yes || echo no']).strip()
        require(present == 'no', f'{path} present after the update')


def step_post_update_checks(ctx) -> str:
    """e: the V2 tree at the candidate commit; active.json names the Engram version of the INSTALLED V2 lock; the seeded
    entry is readable; config.json and the personal trees are byte-identical; no transition or rollback record is
    left; unit states and links are as documented; no model session."""
    version = installed_version(ctx)
    require(version == {'tag': CANDIDATE_TAG, 'commit': ctx.data['packages']['commit']},
            f'installed VERSION {version} is not {CANDIDATE_TAG} at the candidate commit')
    active = _assert_engram_pin(ctx)
    require(_sha(sudo_out(ctx, ['cat', CONFIG_JSON]).encode('utf-8')) == ctx.data['config_digest_before'],
            'config.json changed by the update')
    require(memory_readable(ctx, ctx.data['memory_topic_key']), 'seeded record not readable after the update')
    _assert_no_transition_left(ctx)
    _assert_units_v2(ctx)
    require(roles_settled(ctx), 'roles not as seeded after the update')
    require_personal_identical(ctx, ctx.data['personal_before'], 'by the update')
    scenario_persist._no_model_session(ctx)
    return (f'VERSION {CANDIDATE_TAG} at the candidate commit; active Engram {active["version"]} equals the installed lock; '
            'record readable; config.json identical; no transition or rollback record; units active, enabled and linked; '
            'roles as seeded; personal trees identical; no model session')


def step_reboot_upgraded(ctx) -> str:
    """f: the existing reboot helper, then the web unit, _ready, roles and the personal trees again."""
    detail = scenario_persist.step_reboot_persistence(ctx)
    _wait(ctx, lambda: _unit_state_strict(ctx, WEB_SERVICE) == 'active', REBOOT_WEB_SECONDS,
          'web unit active after the reboot')
    _wait(ctx, lambda: _ready(ctx), REBOOT_READY_SECONDS, 'controller ready after the reboot')
    require(roles_settled(ctx), 'roles not as seeded after the reboot')
    require(memory_readable(ctx, ctx.data['memory_topic_key']), 'seeded record not readable after the reboot')
    require_personal_identical(ctx, ctx.data['personal_before'], 'by the reboot')
    return f'{detail}; web unit active; controller ready; roles as seeded; personal trees identical'


def _assert_retired_units_gone(ctx) -> None:
    """Runtime and web units after the rollback to v1.1.1: v1.1.1 declares only the controller unit, so the other two are
    retired. Each must have LoadState `not-found` (read strictly: a failed or empty read raises), be inactive, and have
    neither a unit link nor a default.target.wants link (`test -L`, so a dangling link is caught too)."""
    for unit in (RUNTIME_SERVICE, WEB_SERVICE):
        proc = ctx.ssh.run('tester', ['systemctl', '--user', 'show', unit, '-p', 'LoadState', '--value'],
                           timeout=60, check=False)
        load = proc.stdout.decode('utf-8', 'replace').strip()
        require(proc.returncode == 0 and load != '', f'could not read LoadState of {unit} (rc {proc.returncode})')
        require(load == 'not-found', f'{unit} LoadState {load!r} after the rollback, expected not-found')
        state = _unit_state_strict(ctx, unit)
        require(state == 'inactive', f'{unit} ActiveState {state!r} after the rollback, expected inactive')
        for link in (f'{GUEST_HOME}/.config/systemd/user/{unit}',
                     f'{GUEST_HOME}/.config/systemd/user/default.target.wants/{unit}'):
            present = ssh_out(ctx, 'tester', ['sh', '-c', f'test -L {link} && echo yes || echo no']).strip()
            require(present == 'no', f'{link} still present after the rollback')


def step_rollback_v1_1_1(ctx) -> str:
    """g: `autocontroller rollback --yes --restore-state` to v1.1.1. The restored state is the pre-update state, so
    config.json, the project, the release settings and the seeded record must be as before the update. The
    controller is healthy at v1.1.1. Asserts no Engram version (v1.1.1 may do a live lookup after a reboot)."""
    proc = ctx.ssh.run('tester', ['sh', '-c', f'{LOGIN_PATH} && {GUEST_HOME}/.local/bin/autocontroller rollback --yes '
                                               '--restore-state'],
                       timeout=INSTALL_TIMEOUT_SECONDS, check=False)
    save(ctx, 'rollback-v1.1.1.stdout.txt', proc.stdout.decode('utf-8', 'replace'))
    save(ctx, 'rollback-v1.1.1.stderr.txt', proc.stderr.decode('utf-8', 'replace'))
    require(proc.returncode == 0, f'rollback exited {proc.returncode}, expected 0')
    require(b'warning:' not in proc.stdout + proc.stderr, 'the rollback printed a warning (see rollback-v1.1.1.*.txt)')
    version = installed_version(ctx)
    require(version == {'tag': BASELINE_TAG, 'commit': ctx.data['packages']['baseline']['commit']},
            f'installed VERSION {version} is not the v1.1.1 baseline after the rollback')
    _wait(ctx, lambda: _ready(ctx), ROLLBACK_SETTLE_SECONDS, 'v1.1.1 controller ready after the rollback')
    require(_sha(sudo_out(ctx, ['cat', CONFIG_JSON]).encode('utf-8')) == ctx.data['config_digest_before'],
            'config.json after the rollback is not byte-identical to the pre-update digest')
    require(memory_readable(ctx, ctx.data['memory_topic_key']), 'seeded record not readable after the rollback')
    _assert_retired_units_gone(ctx)
    ctx.data['runtime_unit_retired'] = True
    require(_unit_state_strict(ctx, SERVICE) == 'active', f'{SERVICE} not active after the rollback')
    enabled = ssh_out(ctx, 'tester', ['systemctl', '--user', 'is-enabled', SERVICE], timeout=60).strip()
    require(enabled == 'enabled', f'{SERVICE} is-enabled {enabled!r} after the rollback')
    require_personal_identical(ctx, ctx.data['personal_before'], 'by the rollback')
    return (f'rollback exit 0; VERSION {BASELINE_TAG} at the baseline commit; controller ready; config.json identical; '
            'seeded record readable; runtime and web units not-found, inactive and unlinked; personal trees identical')


def step_collect_upgrade_logs(ctx) -> str:
    """j: the existing log collection, plus the upgrade artifacts (the V2 update output is saved above)."""
    return scenario_engram.step_collect_logs(ctx)


def upgrade_steps():
    from .runner import Step
    S = Step
    return [
        S('boot: SSH as vmadmin with pinned host key', _boot_step),
        S('stage packaged v2.0.0 release archive for tester', step_stage_candidate_release),
        S('a preconditions', step_preconditions),
        S('b1 stage and verify the v1.1.1 baseline archive', step_stage_baseline),
        S('b2 git and python3-venv, project, gh and opencode stand-ins, release fixture, config and personal OMO roles',
          step_stand_ins_and_config),
        S('b3 pre-seed Engram v3.7.2 generation through v1.1.1 memory.py', step_preseed_engram),
        S('b4 full v1.1.1 install.sh and controller ready', step_install_baseline),
        S('c seed memory record through the installed v1.1.1 grant and record', step_seed_memory),
        S('d update to v2.0.0 with onboarding.py update, settled wait', step_update_to_v2),
        S('e post-update: V2 tree, Engram pin, record, config, units, personal trees', step_post_update_checks),
        S('f reboot, web unit, controller ready, roles, personal trees', step_reboot_upgraded),
        S('g rollback to v1.1.1 with --restore-state', step_rollback_v1_1_1),
        S('j collect logs', step_collect_upgrade_logs, collect=True),
    ]


def _boot_step(ctx) -> str:
    """Boot: SSH answers as vmadmin with the pinned host key. The same bounded wait as harness.wait_ssh (which imports
    this module, so it cannot be imported back here)."""
    ctx.ssh.wait('vmadmin', timeout=ctx.data['boot_timeout'])
    return f'SSH answered on 127.0.0.1:{ctx.ssh.port} with the pinned host key'


