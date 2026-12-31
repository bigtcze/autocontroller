"""Offline tests for update, rollback, health-driven auto-rollback, history and refusals.

Everything runs in-process against a disposable install. GitHub is a stand-in that
serves real archives built by release_artifacts.build from a throwaway git repo, the
service is a fake whose start succeeds or fails based on the installed VERSION, and
clock/sleep are virtual. No gh, systemctl, network or real HOME is touched.
"""
from __future__ import annotations

import atexit
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import isolation  # noqa: E402, F401  (test isolation, issue #303)
import lifecycle as lc  # noqa: E402
import lifecycle_base  # noqa: E402
import lifecycle_legacy  # noqa: E402
import lifecycle_liveness  # noqa: E402
import lifecycle_program  # noqa: E402
import lifecycle_service  # noqa: E402
import lifecycle_snapshot  # noqa: E402
import lifecycle_transition  # noqa: E402
import lifecycle_units  # noqa: E402
import release_artifacts as ra  # noqa: E402
import storage  # noqa: E402
import release_fixture as rf  # noqa: E402

REPO = 'example-owner/autocontroller'
GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
           'PATH': os.environ.get('PATH', '/usr/bin:/bin')}


def git(cwd, *args) -> str:
    return subprocess.run(['git', *args], cwd=str(cwd), env=GIT_ENV, capture_output=True, text=True,
                          check=True, timeout=120).stdout.strip()


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def fake_start_ticks(pid: int) -> int:
    """Deterministic stand-in for /proc/<pid>/stat starttime; Base patches lc.process_start_ticks to it."""
    return 100000 + pid


def good_marker(pid: int) -> dict:
    return {'schema': 1, 'pid': pid, 'started': fake_start_ticks(pid), 'at': 1}


def program_state(install: Path, names) -> dict:
    """The bytes of each named entry under install, so a test can compare the exact on-disk program state.

    A file maps to its bytes, a directory to {relative path: bytes} for every file under it, and a missing
    entry to None.
    """
    state = {}
    for name in names:
        path = install / name
        if path.is_dir() and not path.is_symlink():
            state[name] = {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob('*')) if p.is_file()}
        elif path.is_file() and not path.is_symlink():
            state[name] = path.read_bytes()
        else:
            state[name] = None
    return state


class FakeService:
    """Stands in for systemctl --user. Start fails when the installed VERSION is in fail_start_for.

    Startup readiness: a successful start publishes state/ready.json for its new pid, as the controller
    does after Engram and workers initialize. Per installed tag, `silent_tags` publishes nothing and
    `marker_for[tag]` returns the marker to write (a dict, a raw string, or None for no file).
    """

    def __init__(self, install: Path):
        self.install = install
        self.active = True
        self.verbs: list[str] = []
        self.fail_start_for: set[str] = set()
        self.pid = 1000  # N1: each start gets a new PID, as systemd does
        self.restarts = 0
        self.show_override = None
        self.silent_tags: set[str] = set()
        self.marker_for: dict[str, object] = {}

    def publish_readiness(self):
        tag = self.installed_tag()
        if tag in self.silent_tags:
            return
        make = self.marker_for.get(tag, good_marker)
        doc = make(self.pid) if callable(make) else make
        if doc is None:
            return
        state = self.install / 'state'
        state.mkdir(mode=0o700, exist_ok=True)
        (state / lifecycle_service.CONTROLLER_READY).write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding='utf-8')

    def installed_tag(self):
        try:
            return json.loads((self.install / 'VERSION').read_text())['tag']
        except (OSError, ValueError, KeyError):
            return None

    def is_active(self) -> bool:
        return lc.needs_stop(self.unit_state())

    def unit_state(self) -> dict:
        # N1: the `show` shape. A test can override the reported state (auto-restart, PID change,
        # garbage) through self.show_override; otherwise it follows `active`, with a PID only while running.
        self.show_reads = getattr(self, 'show_reads', 0) + 1
        if self.show_override is not None:
            return self.show_override(self)
        if self.active:
            return {'ActiveState': 'active', 'SubState': 'running', 'MainPID': self.pid, 'NRestarts': self.restarts}
        return {'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': 0, 'NRestarts': self.restarts}

    def stop(self, units=None, before_runtime_stop=None):
        # `units` is the unit set of the tree being stopped (#127 2b). The fake models only the controller's state.
        # The hook (#328) runs after the controller stop, as in lifecycle_service.stop_service.
        self.verbs.append('stop')
        self.active = False
        if before_runtime_stop is not None:
            before_runtime_stop()

    def start(self, units=None) -> bool:
        self.verbs.append('start')
        if self.installed_tag() in self.fail_start_for:
            return False
        self.active = True
        self.pid += 1
        self.publish_readiness()
        return True


RESTART_HELPER = lifecycle_units._try_restart_web  # the real helper, kept so one test can exercise it past setUp's stub
ENABLE_HELPER = lifecycle_units._enable_new_web_unit  # likewise for the daemon-reload and enable helper (item 3)


def no_web_venv(target, stage):
    """Default web-venv provisioning for offline tests: a no-op (see World.update_kw)."""
    return None


def no_network_download(url, limit):
    """The default pinned-URL download for every offline test: any call is a bug in the test, so it fails loudly."""
    raise AssertionError(f'network download attempted in an offline test: {url}')


class FakeGitHub:
    def __init__(self, repo_dir: Path, dist: Path, archives_by_sha: dict | None = None):
        self.repo_dir = repo_dir
        self.dist = dist
        self.releases: dict[str, dict] = {}
        self.tags: dict[str, str] = {}
        self.calls: list[tuple] = []
        self.tamper: str | None = None
        # sha256 of a fake runtime archive -> its bytes: the World's fakes, from which a commit's lock is served.
        self.archives_by_sha: dict[str, bytes] = {} if archives_by_sha is None else archives_by_sha

    def publish(self, tag: str, commit: str, *, draft=False, prerelease=False, runtime: dict | None = None):
        """Publish a release. `runtime` maps each pinned runtime asset name to its bytes (uploaded as assets).

        By default the runtime archives registered for this commit by World._commit are uploaded.
        """
        if runtime is None:
            runtime = self._runtime_for(commit)
        out = self.dist / tag
        out.mkdir(parents=True, exist_ok=True)
        ra.build(self.repo_dir, tag, commit, out, rf.web_dist(self.dist / f'web-dist-{tag}'))
        assets = []
        for name in (ra.ARCHIVE_NAME.format(tag=tag), 'SHA256SUMS'):
            digest = hashlib.sha256((out / name).read_bytes()).hexdigest()
            assets.append({'name': name, 'digest': f'sha256:{digest}'})
        for name, data in (runtime or {}).items():
            (out / name).write_bytes(data)
            assets.append({'name': name, 'digest': f'sha256:{hashlib.sha256(data).hexdigest()}'})
        self.releases[tag] = {'tag_name': tag, 'draft': draft, 'prerelease': prerelease,
                              'published_at': None if draft else '2026-01-01T00:00:00Z', 'assets': assets}
        self.tags[tag] = commit

    def _runtime_for(self, commit: str) -> dict:
        """The runtime assets a release of `commit` carries, derived from the commit's own tree.

        A commit whose tree has no runtime.lock.json (a v1-style release) publishes none. A commit that has one
        publishes the fake archives its lock pins; a lock whose archives the World never built is a fixture error.
        """
        try:
            lock_text = subprocess.run(['git', 'show', f'{commit}:runtime.lock.json'], cwd=str(self.repo_dir),
                                       env=GIT_ENV, capture_output=True, text=True, check=True,
                                       timeout=120).stdout
        except subprocess.CalledProcessError:
            return {}
        lock = json.loads(lock_text)
        assets = {}
        for comp in lock['components'].values():
            data = self.archives_by_sha.get(comp['archive_sha256'])
            if data is None:
                raise AssertionError(f'fixture error: no fake archive matches the lock of {commit}')
            assets[comp['asset']] = data
        return assets

    def release(self, repo, tag=None):
        self.calls.append(('release', tag))
        if tag is None:
            published = [r for r in self.releases.values() if not r['draft'] and not r['prerelease']]
            return max(published, key=lambda r: ra.releases.version(r['tag_name']))
        release = self.releases.get(tag)
        if release is None:
            raise lc.LifecycleError(f'release {tag} not found')
        if release['draft'] or release['prerelease']:
            raise lc.LifecycleError('update source is not a published stable release')
        return release

    def download(self, repo, tag, name, dest: Path):
        self.calls.append(('download', tag, name))
        data = (self.dist / tag / name).read_bytes()
        if self.tamper == name:
            data += b'x'
        (dest / name).write_bytes(data)

    def drop_asset(self, tag: str, name: str):
        """Remove one asset from the published release (a runtime archive the release does not carry)."""
        self.releases[tag]['assets'] = [a for a in self.releases[tag]['assets'] if a['name'] != name]

    def tag_target(self, repo, tag):
        self.calls.append(('tag_target', tag))
        return self.tags.get(tag)


_TEMPLATE: dict = {}  # process-wide pristine state, stored only after a successful build (see World._template)


class World:
    def __init__(self):
        template = self._template()
        self._tmp = tempfile.TemporaryDirectory(prefix='lifecycle-world-')  # after the template: no leak if it fails
        base = Path(self._tmp.name)
        # Private copies: shutil.copytree copies bytes and modes (copy2), keeps symlinks as links and never hardlinks.
        self.install = base / 'install'
        self.src_repo = base / 'source'
        self.dist = base / 'dist'
        shutil.copytree(template['install'], self.install, symlinks=True)
        shutil.copytree(template['source'], self.src_repo, symlinks=True)
        shutil.copytree(template['dist'], self.dist, symlinks=True)
        self.state_dir = self.install / 'state'
        self.clock = FakeClock()
        self.service = FakeService(self.install)
        self.transient_states: dict[str, str] = {}  # per-transient-unit ActiveState (default inactive)
        self.on_sleep = None  # optional test hook, called on every virtual sleep
        self.commits = copy.deepcopy(template['commits'])
        self.archives_by_sha: dict[str, bytes] = dict(template['archives_by_sha'])  # bytes are immutable
        self.gh = FakeGitHub(self.src_repo, self.dist, self.archives_by_sha)
        self.gh.releases = copy.deepcopy(template['releases'])
        self.gh.tags = dict(template['tags'])

    @staticmethod
    def _template() -> dict:
        """Build the pristine v1.0.0 (installed) and v1.1.0 state once per process; every World copies it.

        The template is built the first time any World is created, through the same code the tests use, so a
        World's state is the same as a fresh build. A failed build leaves nothing in _TEMPLATE, so the next World
        tries again in a new directory. Each attempt's directory is removed at exit.
        """
        if 'install' in _TEMPLATE:
            return _TEMPLATE
        tmp = tempfile.TemporaryDirectory(prefix='lifecycle-template-')
        atexit.register(tmp.cleanup)
        base = Path(tmp.name)
        install, src_repo, dist = base / 'install', base / 'source', base / 'dist'
        for path in (install, src_repo):
            path.mkdir(mode=0o700)
        (install / 'state').mkdir(mode=0o700)
        builder = World.__new__(World)  # the build helpers are methods; this instance is never handed to a test
        builder.install, builder.src_repo, builder.dist = install, src_repo, dist
        builder.state_dir = install / 'state'
        builder.service = FakeService(install)
        git(src_repo, 'init', '-q', '-b', 'main')
        builder.commits = {}
        builder.archives_by_sha = {}
        for tag, text in (('v1.0.0', 'one'), ('v1.1.0', 'two')):
            builder.commits[tag] = builder._commit(text)
        builder.gh = FakeGitHub(src_repo, dist, builder.archives_by_sha)
        for tag, commit in builder.commits.items():
            builder.gh.publish(tag, commit)
        builder.install_version('v1.0.0', builder.commits['v1.0.0'])
        _TEMPLATE.update(install=install, source=src_repo, dist=dist, commits=builder.commits,
                         archives_by_sha=builder.archives_by_sha, releases=builder.gh.releases, tags=builder.gh.tags)
        return _TEMPLATE

    def cleanup(self):
        self._tmp.cleanup()

    def transient_aware_unit_state(self, unit: str = lifecycle_service.UNIT, timeout: float = 120) -> dict:
        """lc.unit_state stand-in: the controller unit follows FakeService; a transient unit reads as inactive unless a
        test sets self.transient_states[unit] (an apply or onboarding unit that is loaded refuses)."""
        if unit == lifecycle_service.UNIT:
            return self.service.unit_state()
        state = self.transient_states.get(unit, 'inactive')
        return {'ActiveState': state, 'SubState': 'dead', 'MainPID': 0, 'NRestarts': 0}

    def _commit(self, text: str, *, storage_text: str | None = None, drop_storage: bool = False,
                runtime_lock: dict | None = None, v1_runtime: bool = False,
                controller_only_units: bool = False) -> str:
        """Commit the program set. storage_text replaces storage.py; drop_storage removes it (a JSON-only tree).

        By default a release ships a runtime lock of fake archives (runtime_packages(text)). Every archive the World
        builds is registered by SHA256 so FakeGitHub can serve the lock of any commit. runtime_lock, when given,
        is committed instead; its archives must be registered by the test. v1_runtime=True models a release from before
        the runtime lock: its committed program list has no runtime.lock.json, so its PROGRAM.json does not declare one.
        """
        label = text  # `text` is replaced below; every program file carries the release's own label
        for name in ra.EXECUTABLE_PROGRAM_FILES:
            if name == 'release_artifacts.py':
                # A release must declare real lists, so the staged set can be read and validated.
                text = (ROOT / 'release_artifacts.py').read_text(encoding='utf-8')
                if drop_storage:  # a JSON-only release does not declare storage.py in its own program list
                    before_storage = text
                    # The list wraps: storage.py and state_copy.py end one line, install.sh starts the next.
                    text = text.replace("'lifecycle.py', 'storage.py', 'state_copy.py',\n",
                                        "'lifecycle.py', 'state_copy.py',\n", 1)
                    if text == before_storage:
                        raise AssertionError('drop_storage did not find storage.py in the committed lists')
                if v1_runtime:  # the pre-lock program list: its PROGRAM.json declares no runtime.lock.json
                    before_lock = text
                    text = text.replace("'runtime.lock.json', 'LICENSE'", "'LICENSE'")
                    if text == before_lock:
                        raise AssertionError('v1_runtime did not find runtime.lock.json in the committed lists')
                if controller_only_units:  # the v1.1.x shape (#127 2b): no runtime or web unit in the program set
                    before_units = text
                    # The list wraps across lines, so each unit name is removed with its separator wherever it sits.
                    for unit in ('autocontroller-runtime.service', 'autocontroller-web.service'):
                        text = re.sub(rf"'{re.escape(unit)}',\s*", '', text)
                    if text == before_units or "'autocontroller-runtime.service'" in text \
                            or "'autocontroller-web.service'" in text:
                        raise AssertionError('controller_only_units did not find the runtime and web units')
                (self.src_repo / name).write_text(text)
                continue
            if name == 'storage.py' and drop_storage:
                (self.src_repo / name).unlink(missing_ok=True)
                continue
            if name == 'storage.py' and storage_text is not None:
                (self.src_repo / name).write_text(storage_text, encoding='utf-8')
                continue
            body = 'SCHEMA_READ_WRITE = (1, 2, 3, 4, 5, 6, 7, 8, 9)\n' if name == 'storage.py' else ''
            (self.src_repo / name).write_text(f'# {name} {label}\n{body}')
        for name in ra.DATA_PROGRAM_FILES:
            if name == 'runtime.lock.json':
                continue  # a lock is JSON and only present when runtime_lock is given (below)
            if controller_only_units and name in ('autocontroller-runtime.service', 'autocontroller-web.service'):
                continue  # the v1.1.x shape ships no runtime or web unit file (#127 2b)
            (self.src_repo / name).write_text(f'{name} {text}\n')
        for name in ra.DATA_PROGRAM_DIRS:
            if name == ra.WEB_PROGRAM_DIR:
                continue  # the compiled GUI is supplied to the build (rf.web_dist), never the source tree's web/
            (self.src_repo / name).mkdir(exist_ok=True)
            (self.src_repo / name / 'marker.txt').write_text(f'{name} {text}\n')
        # Git keeps files from earlier commits, so every release removes or writes its own lock explicitly.
        archives = None
        if v1_runtime:
            (self.src_repo / 'runtime.lock.json').unlink(missing_ok=True)
        else:
            if runtime_lock is None:
                archives, runtime_lock = rf.runtime_packages(text)
            # A release that ships managed runtime packages: its own lock, the launcher that installs them, licenses.
            (self.src_repo / 'runtime.lock.json').write_text(json.dumps(runtime_lock, sort_keys=True) + '\n')
            (self.src_repo / 'managed_runtime.py').write_text((ROOT / 'managed_runtime.py').read_text(encoding='utf-8'))
            (self.src_repo / 'licenses').mkdir(exist_ok=True)
            for name in runtime_lock['components']:
                # The npm trees' pins cover their LICENSE bytes, so every license is the one the fixture pins.
                (self.src_repo / 'licenses' / f'{name}.txt').write_bytes(rf.license_bytes(name))
        git(self.src_repo, 'add', '-A')
        git(self.src_repo, 'commit', '-q', '-m', text)
        if archives is not None:
            for data in archives.values():
                self.archives_by_sha[hashlib.sha256(data).hexdigest()] = data
        return git(self.src_repo, 'rev-parse', 'HEAD')

    def register_runtime(self, archives: dict[str, bytes]):
        """Make a test-built lock's archives available to FakeGitHub (for a commit passed a custom runtime_lock)."""
        for data in archives.values():
            self.archives_by_sha[hashlib.sha256(data).hexdigest()] = data

    def install_version(self, tag: str, commit: str):
        """Install a REAL release archive, as install.sh does: build, verify, extract, then install the set.

        Generated files (VERSION, MANIFEST.sha256, PROGRAM.json) come from the archive, so the installed
        tree is what a real install holds and doctor's manifest check applies to it.
        """
        dist = self.dist / tag
        dist.mkdir(parents=True, exist_ok=True)
        ra.build(self.src_repo, tag, commit, dist, rf.web_dist(self.dist / f'web-dist-{tag}'))
        ra.verify(dist, tag, commit)
        seed = self.install / '.seed'
        shutil.rmtree(seed, ignore_errors=True)
        ra.safe_extract(dist / ra.ARCHIVE_NAME.format(tag=tag), seed)
        # A release without a runtime lock is a v1-style tree: its own program set has no runtime.lock.json.
        absent = () if (seed / 'runtime.lock.json').exists() else ('runtime.lock.json',)
        lifecycle_program.install_program_files(seed, self.install, absent=absent)
        shutil.rmtree(seed)
        (self.install / 'config.json').write_text('{"projects": []}\n')

    def text(self, name: str) -> str:
        return (self.install / name).read_text()

    def tag(self) -> str:
        return json.loads(self.text('VERSION'))['tag']

    def answering_sleep(self, seconds):
        """Virtual sleep that plays the controller: once a drain request exists it writes a matching drain.ready."""
        self.clock.sleep(seconds)
        request = self.state_dir / lifecycle_service.DRAIN_REQUEST
        if request.exists() and not (self.state_dir / lifecycle_service.DRAIN_READY).exists():
            nonce = json.loads(request.read_text())['nonce']
            (self.state_dir / lifecycle_service.DRAIN_READY).write_text(json.dumps({'nonce': nonce, 'pid': os.getpid(), 'at': 1}))
        if self.on_sleep:
            self.on_sleep(seconds)

    def update_kw(self, **extra):
        base = {'gh': self.gh, 'environ': {}, 'yes': True, 'ask': lambda prompt: 'y',
                'health_seconds': 2, 'check': lambda: True,
                'sleep': self.answering_sleep, 'clock': self.clock,
                # Fail closed: an offline test never reaches the pinned URL. Fallback tests pass their own stub.
                'runtime_download': no_network_download,
                # The fixture's management.py is a marker stub with no web-env command, and a real venv build is a
                # network install: the web provisioning is a no-op here. Its behaviour is tested by passing its own.
                'web_venv': no_web_venv}
        base.update(extra)
        return base

    def rollback_kw(self, **extra):
        # rollback() installs no runtime packages, so it takes neither the gh client nor the download stub.
        base = self.update_kw(**extra)
        base.pop('gh')
        base.pop('runtime_download')
        base.pop('web_venv')
        return base


class Base(unittest.TestCase):
    world_class = World  # a subclass with its own World (test_lifecycle_runtime) overrides this, nothing else

    def setUp(self):
        self.world = self.world_class()
        self.addCleanup(self.world.cleanup)
        self.service = self.world.service
        # Each name is patched on the part whose functions read it (lifecycle_service / lifecycle_units).
        saved = {(lifecycle_service, n): getattr(lifecycle_service, n)
                 for n in ('service_active', 'unit_state', 'stop_service', 'start_service', 'process_start_ticks')}
        saved.update({(lifecycle_units, n): getattr(lifecycle_units, n)
                      for n in ('_try_restart_web', '_enable_new_web_unit', '_daemon_reload')})
        self.addCleanup(lambda: [setattr(owner, n, v) for (owner, n), v in saved.items()])
        lifecycle_service.service_active = self.service.is_active
        lifecycle_service.unit_state = self.world.transient_aware_unit_state  # N1: no fixture may reach the real systemctl show
        lifecycle_service.stop_service = self.service.stop
        lifecycle_service.start_service = self.service.start
        lifecycle_service.process_start_ticks = fake_start_ticks  # startup readiness: no fixture reads the real /proc
        lifecycle_units._try_restart_web = lambda: None  # NB2: no fixture reaches the real systemctl try-restart
        lifecycle_units._enable_new_web_unit = lambda: []  # item 3: no fixture reaches the real daemon-reload or enable
        lifecycle_units._daemon_reload = lambda: None  # 2b: no fixture reaches the real `systemctl --user daemon-reload`
        self.enabled_units: list[str] = []  # 2b: runtime enables are recorded, never run; web keeps its own stub
        self.enable_verbs: list[tuple[str, str]] = []  # #127 R7: (verb, unit) for each runtime enable
        real_enable_units = lifecycle_units._enable_new_units

        def record_enable(names, *, service_active=True):
            # #127 R7: the verb the real code would run is recorded (enable --now only for an active service).
            warnings = []
            for name in names:
                if name == lc.WEB_UNIT:
                    warnings.extend(lifecycle_units._enable_new_web_unit())
                else:
                    self.enabled_units.append(name)
                    self.enable_verbs.append(('enable --now' if service_active else 'enable', name))
            return warnings
        lifecycle_units._enable_new_units = record_enable
        self.addCleanup(setattr, lifecycle_units, '_enable_new_units', real_enable_units)

    def update(self, **kw):
        return lc.update(self.world.install, REPO, **self.world.update_kw(**kw))

    def rollback(self, **kw):
        return lc.rollback(self.world.install, **self.world.rollback_kw(**kw))

    def history(self):
        return json.loads((self.world.install / 'updates' / 'history.json').read_text())


class UpdateTest(Base):
    def test_update_installs_latest_and_records_history(self):
        result = self.update()
        self.assertIn('v1.0.0 -> v1.1.0', result)
        self.assertEqual(self.world.text('autonomy-controller.py'), '# autonomy-controller.py two\n')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual([(h['action'], h['from'], h['to'], h['result']) for h in self.history()],
                         [('update', 'v1.0.0', 'v1.1.0', 'ok')])

    def test_update_keeps_previous_release_in_rollback_store(self):
        self.update()
        previous = self.world.install / 'rollback' / 'previous'
        self.assertEqual((previous / 'autonomy-controller.py').read_text(), '# autonomy-controller.py one\n')
        self.assertEqual(json.loads((previous / 'VERSION').read_text())['tag'], 'v1.0.0')
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())

    def test_running_service_is_stopped_then_started_after_drain(self):
        self.update()
        self.assertEqual(self.service.verbs, ['stop', 'start'])
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_READY).exists())

    def test_busy_running_controller_is_stopped_at_once_without_a_drain_request(self):
        # #338 regression: the running controller has a session that never parks, so no drain.ready is ever written.
        # A plain update must still stop it at once: no drain.request, no wait for drain.ready, and the stop is issued
        # while the session is still busy.
        drain_requests_during_stop = []
        drain_waits = []
        original_stop = self.service.stop
        real_drain = lifecycle_service.drain

        def stop(units=None, before_runtime_stop=None):
            drain_requests_during_stop.append((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())
            return original_stop(units, before_runtime_stop)

        def busy_sleep(seconds):
            # A wait while a drain request is live is a wait for workers that never park (the bug this test guards).
            if (self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists():
                drain_waits.append(seconds)
            self.world.clock.sleep(seconds)

        def spy_drain(state_dir, **kw):
            drain_requests_during_stop.append('drain entered')
            return real_drain(state_dir, **kw)
        lifecycle_service.stop_service = stop
        lifecycle_service.drain = spy_drain
        self.addCleanup(setattr, lifecycle_service, 'drain', real_drain)
        self.world.service.verbs.clear()
        self.update(sleep=busy_sleep)
        self.assertEqual(self.service.verbs, ['stop', 'start'], 'stopped at once, then started')
        self.assertEqual(drain_requests_during_stop, [False],
                         'no drain is entered and no drain.request exists when the stop is issued')
        self.assertEqual(drain_waits, [], 'an update never waits for drain.ready')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())

    def test_drain_request_withdrawn_before_new_service_starts(self):
        seen = {}
        original = self.service.start

        def spy(units=None):
            seen['request'] = (self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists()
            return original(units)
        lifecycle_service.start_service = spy
        self.update()
        self.assertFalse(seen['request'], 'drain.request must be gone before start')

    def test_already_current_is_a_no_op(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.assertIn('nothing to do', self.update())
        self.assertEqual(self.service.verbs, [])
        self.assertFalse((self.world.install / 'updates' / 'history.json').exists())

    def test_inactive_service_is_stopped_idempotently_but_never_started(self):
        # S4: stop is always issued (idempotent), so a unit that reads inactive is still stopped.
        # An inactive service is never started by update.
        self.service.active = False
        self.update()
        self.assertEqual(self.service.verbs, ['stop'])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_explicit_tag_selects_that_release(self):
        self.update(tag='v1.0.0')
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_draft_or_prerelease_tag_refuses_without_change(self):
        self.world.gh.publish('v1.2.0', self.world.commits['v1.1.0'], draft=True)
        with self.assertRaisesRegex(lc.LifecycleError, 'not a published stable release'):
            self.update(tag='v1.2.0')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.service.verbs, [])

    def test_digest_mismatch_refuses_before_any_service_change(self):
        self.world.gh.releases['v1.1.0']['assets'][0]['digest'] = 'sha256:' + '0' * 64
        with self.assertRaisesRegex(lc.LifecycleError, 'does not match its release digest'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_missing_digest_refuses(self):
        self.world.gh.releases['v1.1.0']['assets'][0]['digest'] = None
        with self.assertRaisesRegex(lc.LifecycleError, 'no sha256 digest'):
            self.update()

    def test_bytes_tampered_after_digest_refuse(self):
        self.world.gh.tamper = ra.ARCHIVE_NAME.format(tag='v1.1.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'does not match its release digest'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_missing_asset_refuses(self):
        self.world.gh.releases['v1.1.0']['assets'] = self.world.gh.releases['v1.1.0']['assets'][:1]
        with self.assertRaisesRegex(lc.LifecycleError, 'has no SHA256SUMS asset'):
            self.update()

    def test_tag_commit_must_match_archive_version(self):
        self.world.gh.tags['v1.1.0'] = self.world.commits['v1.0.0']
        with self.assertRaisesRegex(lc.LifecycleError, 'VERSION commit does not match'):
            self.update()
        self.assertEqual(self.service.verbs, [])

    def test_unresolvable_tag_refuses(self):
        del self.world.gh.tags['v1.1.0']
        with self.assertRaisesRegex(lc.LifecycleError, 'does not exist'):
            self.update()

    def test_declined_confirmation_changes_nothing(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'cancelled'):
            self.update(yes=False, ask=lambda prompt: 'n')
        self.assertEqual(self.world.gh.calls, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_eof_on_confirmation_cancels(self):
        def closed(prompt):
            raise EOFError
        with self.assertRaisesRegex(lc.LifecycleError, 'cancelled'):
            self.update(yes=False, ask=closed)

    def test_web_venv_failure_refuses_before_any_stop_and_changes_nothing(self):
        # NB2: the web venv is provisioned from the staged release before any stop or swap, with runtime semantics.
        def failing_venv(target, stage):
            raise lc.LifecycleError('web venv build failed: pip exited 1; nothing changed')
        with self.assertRaisesRegex(lc.LifecycleError, 'web venv build failed'):
            self.update(web_venv=failing_venv)
        self.assertEqual(self.service.verbs, [], 'no stop before the venv is provisioned')
        self.assertTrue(self.service.active)
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_web_venv_is_provisioned_from_the_staged_release_before_the_stop(self):
        seen = {}

        def venv(target, stage):
            seen['verbs_before'] = list(self.service.verbs)
            seen['src'] = stage['src']
            seen['target'] = target
            seen['src_exists'] = (stage['src'] / 'autonomy-controller.py').exists()
        self.update(web_venv=venv)
        self.assertEqual(seen['verbs_before'], [], 'the venv is built before the service is stopped')
        self.assertEqual(seen['target'], self.world.install)
        self.assertTrue(seen['src_exists'], 'the provisioner is handed the staged release tree')

    def test_committed_update_try_restarts_the_web_unit_after_the_commit(self):
        order = []
        real_restart = lifecycle_units._try_restart_web
        self.addCleanup(setattr, lifecycle_units, '_try_restart_web', real_restart)
        lifecycle_units._try_restart_web = lambda: order.append(('restart', self.world.tag())) or None
        (self.world.install / 'autocontroller-web.service').write_text('[Unit]\n', encoding='utf-8')
        self.update(web_venv=lambda target, stage: None)
        self.assertEqual(order, [('restart', 'v1.1.0')], 'the restart runs once, after the new release is installed')

    def test_web_restart_failure_is_a_warning_and_never_undoes_the_update(self):
        # The helper alone: a non-zero try-restart is a warning string, never an exception.
        # setUp stubs the helper for every update; this test exercises the real one.
        lifecycle_units._try_restart_web = RESTART_HELPER
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 5, stdout='', stderr='boom')
        real = subprocess.run
        self.addCleanup(setattr, subprocess, 'run', real)
        subprocess.run = fake_run
        warning = lifecycle_units._try_restart_web()
        self.assertIn('web service restart failed', warning)
        self.assertEqual(calls, [['systemctl', '--user', 'try-restart', 'autocontroller-web.service']])
        subprocess.run = real
        # The update: a failing restart is reported in its result and the committed update stands.
        real_restart = lifecycle_units._try_restart_web
        self.addCleanup(setattr, lifecycle_units, '_try_restart_web', real_restart)
        lifecycle_units._try_restart_web = lambda: 'web service restart failed (exit 5); run systemctl --user restart x'
        result = self.update(web_venv=lambda target, stage: None)
        self.assertIn('updated v1.0.0 -> v1.1.0', result)
        self.assertIn('warning: web service restart failed (exit 5)', result)
        self.assertEqual(self.world.tag(), 'v1.1.0', 'a web restart failure does not undo the controller update')

    def test_update_links_a_missing_web_unit_into_the_unit_dir(self):
        unit_dir = self.world.install.parent / 'units'
        enabled = []
        real_enable = lifecycle_units._enable_new_web_unit
        self.addCleanup(setattr, lifecycle_units, '_enable_new_web_unit', real_enable)
        lifecycle_units._enable_new_web_unit = lambda: enabled.append(1) or []
        self.update(web_venv=lambda target, stage: None, unit_dir=unit_dir)
        link = unit_dir / 'autocontroller-web.service'
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.readlink(link)), self.world.install / 'autocontroller-web.service')
        self.assertEqual(enabled, [1], 'a newly created link is loaded and enabled')

    def test_an_existing_web_link_is_not_enabled_again_by_update(self):
        # Only a link this call created is enabled: an install that already has its link is left as it is.
        unit_dir = self.world.install.parent / 'units'
        unit_dir.mkdir()
        os.symlink(self.world.install / 'autocontroller-web.service', unit_dir / 'autocontroller-web.service')
        enabled = []
        real_enable = lifecycle_units._enable_new_web_unit
        self.addCleanup(setattr, lifecycle_units, '_enable_new_web_unit', real_enable)
        lifecycle_units._enable_new_web_unit = lambda: enabled.append(1) or []
        self.update(web_venv=lambda target, stage: None, unit_dir=unit_dir)
        self.assertEqual(enabled, [])

    def test_enable_failure_after_a_new_web_link_is_a_warning_not_an_error(self):
        # Item 3: daemon-reload or enable failing does not undo the committed update; it is reported as a warning.
        unit_dir = self.world.install.parent / 'units'
        real_enable = lifecycle_units._enable_new_web_unit
        self.addCleanup(setattr, lifecycle_units, '_enable_new_web_unit', real_enable)
        lifecycle_units._enable_new_web_unit = lambda: ['enable --now failed (exit 1); run: systemctl --user enable --now '
                                           'autocontroller-web.service']
        result = self.update(web_venv=lambda target, stage: None, unit_dir=unit_dir)
        self.assertIn('updated v1.0.0 -> v1.1.0', result)
        self.assertIn('warning: enable --now failed (exit 1)', result)
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_enable_new_web_unit_runs_daemon_reload_then_enable_and_stops_at_the_first_failure(self):
        # The fake systemctl is patched at subprocess.run, so no real systemctl runs. enable fails, and the warning
        # names the manual command.
        from unittest import mock
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 1 if 'enable' in argv else 0, stdout='', stderr='')
        with mock.patch.object(lifecycle_units, '_enable_new_web_unit', ENABLE_HELPER), \
             mock.patch.object(subprocess, 'run', side_effect=fake_run):
            warnings = lifecycle_units._enable_new_web_unit()
        self.assertEqual(calls, [['systemctl', '--user', 'daemon-reload'],
                                 ['systemctl', '--user', 'enable', '--now', 'autocontroller-web.service']])
        self.assertEqual(len(warnings), 1)
        self.assertIn('systemctl --user enable --now autocontroller-web.service failed (exit 1)', warnings[0])

    def test_a_foreign_web_unit_file_is_never_replaced(self):
        # NB2: the link step never overwrites a file or link that does not point into this install.
        unit_dir = self.world.install.parent / 'units'
        unit_dir.mkdir()
        link = unit_dir / 'autocontroller-web.service'
        link.write_text('someone else\n', encoding='utf-8')
        warning, created = lifecycle_units.ensure_web_unit_link(unit_dir, self.world.install)
        self.assertIsNotNone(warning)
        self.assertIn('exists and is not this install', warning)
        self.assertFalse(created)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), 'someone else\n')

    def test_drain_timeout_leaves_service_running_and_request_withdrawn(self):
        # The controller keeps running, so its ready.json must survive the refused drain (#328 review).
        # Rollback still drains (#338 keeps the drain outside plain update), so this runs through rollback.
        self.update()
        self.service.verbs.clear()
        self.world.state_dir.mkdir(parents=True, exist_ok=True)
        (self.world.state_dir / lifecycle_service.CONTROLLER_READY).write_text(json.dumps(good_marker(1000)))
        with self.assertRaisesRegex(lc.LifecycleError, 'did not drain'):
            self.rollback(drain_timeout=3, sleep=self.world.clock.sleep)
        self.assertTrue(self.service.active)
        self.assertNotIn('stop', self.service.verbs)
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())
        self.assertTrue((self.world.state_dir / lifecycle_service.CONTROLLER_READY).exists(),
                        'a running controller keeps its readiness marker when the drain times out')
        self.assertEqual(self.world.tag(), 'v1.1.0', 'the refused rollback leaves the updated release in place')


class V2FloorTest(Base):
    """#127 V2 item 2: `update --install-root` (enforce_v2_floor) refuses an installed release older than v1.1.0
    before any stop. The library default (enforce_v2_floor False) keeps the existing v1.0.0 -> v1.1.0 path."""

    def test_v1_0_0_install_is_refused_before_any_stop_and_changes_nothing(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'older than v1.1.0; update to v1.1.x first'):
            self.update(tag='v1.1.0', enforce_v2_floor=True)
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.install / 'updates' / 'history.json').exists())
        self.assertFalse((self.world.install / 'rollback' / 'previous').exists())
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())
        self.assertFalse((self.world.install / 'updates' / 'transition.json').exists())

    def test_library_default_still_updates_v1_0_0_to_v1_1_0(self):
        self.assertIn('v1.0.0 -> v1.1.0', self.update(tag='v1.1.0'))
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_v1_1_0_install_passes_the_floor_and_updates(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v1.2.0', self.world.commits['v1.1.0'])
        self.assertIn('v1.1.0 -> v1.2.0', self.update(tag='v1.2.0', enforce_v2_floor=True))
        self.assertEqual(self.world.tag(), 'v1.2.0')

    def test_unreadable_installed_version_refuses_before_any_stop(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        (self.world.install / 'VERSION').write_text('{not json')
        with self.assertRaisesRegex(lc.LifecycleError, 'installed VERSION is unreadable'):
            self.update(tag='v1.1.0', enforce_v2_floor=True)
        self.assertEqual(self.service.verbs, [])

    def test_a_v2_target_is_refused_from_v1_0_x_without_the_flag(self):
        # #127 V2 item 4: the floor follows the incoming release, so plain `update` to V2 cannot skip v1.1.x.
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        with self.assertRaisesRegex(lc.LifecycleError, 'older than v1.1.0; update to v1.1.x first'):
            self.update(tag='v2.0.0')
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_a_v1_1_to_v2_update_always_says_what_migrates_and_what_does_not(self):
        # #127 slice 2 step 3: the migration section is printed on every V1.1 -> V2 update, with or without
        # --retire-legacy-sessions. It never claims the OMO import succeeded.
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        result = self.update(tag='v2.0.0')
        self.assertIn('v1.1.0 -> v2.0.0', result)
        self.assertIn('migration to V2 (see docs/MIGRATION.md)', result)
        self.assertIn('kept: projects, settings, checkpoints and memory', result)
        self.assertIn('role models and variants are imported from the OMO Slim config at the first start', result)
        self.assertIn('NOT migrated: provider sign-in, personal MCP servers and OpenCode session history', result)
        self.assertIn('your personal OpenCode and OMO configuration was not changed', result)
        self.assertIn('state/web/setup-token', result)
        self.assertIn('autocontroller status', result)
        self.assertNotIn('imported successfully', result)
        self.assertNotIn('import succeeded', result)

    def test_the_migration_section_names_the_setup_token_path_only_not_its_value(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        token_path = self.world.install / 'state' / 'web' / 'setup-token'
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text('SECRET-TOKEN-VALUE\n', encoding='utf-8')
        result = self.update(tag='v2.0.0')
        self.assertIn('state/web/setup-token', result)
        self.assertNotIn('SECRET-TOKEN-VALUE', result)

    def test_a_v1_0_to_v1_1_update_shows_no_migration_section(self):
        # The section is for the V2 target only: a v1.x -> v1.x update keeps its existing result.
        result = self.update(yes=True)
        self.assertIn('v1.0.0 -> v1.1.0', result)
        self.assertNotIn('migration to V2', result)

    def test_a_v2_target_is_allowed_from_v1_1_x_without_the_flag(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        self.assertIn('v1.1.0 -> v2.0.0', self.update(tag='v2.0.0'))
        self.assertEqual(self.world.tag(), 'v2.0.0')

    def test_a_v2_target_refuses_when_the_installed_version_is_missing(self):
        # Fail closed: no VERSION means the installed release cannot be established, so it is treated as pre-V2.
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        (self.world.install / 'VERSION').unlink()
        with self.assertRaisesRegex(lc.LifecycleError, 'installed VERSION is unreadable'):
            self.update(tag='v2.0.0')
        self.assertEqual(self.service.verbs, [])


class EngramPinGateTest(Base):
    """#127 V2 item 4: refuse before any stop when state/memory/active.json names an Engram newer than the target
    release's runtime.lock.json pin. The World's releases pin Engram v3.9.0 (release_fixture.VERSIONS)."""

    def set_active(self, version):
        path = self.world.install / 'state' / 'memory' / 'active.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'generation': 'gen-0123456789abcdef', 'version': version}))

    def test_active_engram_newer_than_the_target_pin_refuses_before_any_stop(self):
        self.set_active('v3.10.0')
        with self.assertRaisesRegex(lc.LifecycleError, 'Engram v3.10.0 is active but v1.1.0 pins Engram v3.9.0'):
            self.update(tag='v1.1.0')
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.install / 'updates' / 'history.json').exists())
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())

    def test_the_comparison_is_numeric_not_textual(self):
        # Against the pin v3.9.0 these are textually smaller ('1' sorts before '9') and numerically newer. v3.9.10 is
        # not usable here: as a string it is larger than v3.9.0, so it would not test the textual-order mistake.
        for version in ('v3.10.0', 'v3.11.0'):
            with self.subTest(version=version):
                self.set_active(version)
                with self.assertRaisesRegex(lc.LifecycleError, f'Engram {version} is active'):
                    self.update(tag='v1.1.0')
                self.assertEqual(self.service.verbs, [])

    def test_active_engram_equal_to_or_older_than_the_pin_is_allowed(self):
        stage_dir = tempfile.TemporaryDirectory(prefix='engram-gate-')  # the gate reads only the staged lock
        self.addCleanup(stage_dir.cleanup)
        stage_src = Path(stage_dir.name)
        (stage_src / 'runtime.lock.json').write_text(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        for version in ('v3.7.2', 'v3.6.9'):
            with self.subTest(version=version):
                self.set_active(version)
                lc.engram_pin_gate(self.world.install, stage_src, 'v1.1.0')  # no raise: allowed
        self.assertIn('v1.0.0 -> v1.1.0', self.update(tag='v1.1.0'))  # and the real update path too

    def test_active_v3_8_0_and_v3_9_0_are_accepted_by_the_real_runtime_lock(self):
        # The reason for the v3.9.0 pin: V1.1.1 always installs the latest Engram, so real hosts run v3.8.0 or v3.9.0.
        # This reads the checkout's own runtime.lock.json (not a fixture), so it fails if the pin goes back to v3.7.2.
        # Not a tag equality check: it must keep passing on later pin bumps, as long as the pin is at least v3.9.0.
        for version in ('v3.8.0', 'v3.9.0'):
            with self.subTest(version=version):
                self.set_active(version)
                try:
                    lc.engram_pin_gate(self.world.install, ROOT, 'v2.0.0')
                except lc.LifecycleError as exc:
                    self.fail(f'the real runtime.lock.json refuses active {version}: {exc}')

    def test_unreadable_active_json_refuses_before_any_stop(self):
        path = self.world.install / 'state' / 'memory' / 'active.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{not json')
        with self.assertRaisesRegex(lc.LifecycleError, 'names no readable Engram version'):
            self.update(tag='v1.1.0')
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_no_active_json_is_not_a_conflict(self):
        self.assertIn('v1.0.0 -> v1.1.0', self.update(tag='v1.1.0'))


class RollbackEngramGateTest(Base):
    """#127 R9: rollback without --restore-state keeps the state, so the kept release's runtime.lock.json must pin an
    Engram at least the active one. Refused before any stop. With --restore-state the state copy decides instead."""

    def setUp(self):
        super().setUp()
        # A real update v1.0.0 -> v1.1.0 leaves the v1.0.0 tree in rollback/previous, the kept release a rollback reads.
        self.update(tag='v1.1.0')
        self.previous = self.world.install / 'rollback' / 'previous'
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.service.verbs.clear()  # only the refusals under test are asserted below

    def set_active(self, version):
        path = self.world.install / 'state' / 'memory' / 'active.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'generation': 'gen-0123456789abcdef', 'version': version}))

    def set_kept_lock(self, text):
        (self.previous / 'runtime.lock.json').write_text(text)

    def set_state_copy_flag(self, flag):
        # Keep the real SNAPSHOT.json (program and absent lists, which rollback reads) and change only its copy flag.
        path = self.previous / 'SNAPSHOT.json'
        doc = json.loads(path.read_text(encoding='utf-8'))
        doc['state_copy'] = flag
        path.write_text(json.dumps(doc))

    def test_active_engram_newer_than_the_kept_pin_refuses_rollback_before_any_stop(self):
        self.set_active('v3.8.0')
        self.set_kept_lock(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback refused: Engram v3.8.0 is active but the kept release'):
            self.rollback()
        self.assertEqual(self.service.verbs, [], 'refused before any stop')
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_refusal_suggests_restore_state_only_when_the_kept_release_has_a_copy(self):
        self.set_active('v3.8.0')
        self.set_kept_lock(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        self.set_state_copy_flag(False)
        with self.assertRaises(lc.LifecycleError) as no_copy:
            self.rollback()
        self.assertNotIn('--restore-state', str(no_copy.exception))
        self.assertIn('rollback refused', str(no_copy.exception))
        self.assertNotIn('update refused', str(no_copy.exception))
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_a_kept_release_with_a_copy_is_named_for_restore_state(self):
        self.set_active('v3.8.0')
        self.set_kept_lock(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        self.set_state_copy_flag(True)
        # The flag claims a copy that is not on disk, so the rollback refuses on the Engram gate first (a flagged copy
        # is named for --restore-state only when the gate itself refuses).
        with self.assertRaisesRegex(lc.LifecycleError, '--restore-state'):
            self.rollback()
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_equal_or_older_active_engram_allows_rollback(self):
        self.set_active('v3.7.2')
        self.set_kept_lock(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        self.assertIn('v1.1.0 -> v1.0.0', self.rollback())

    def test_kept_release_without_a_lock_is_not_a_conflict(self):
        # A kept release with no runtime.lock.json (a v1-style tree) is skipped by the gate, not refused. The gate reads
        # the kept tree only, so it is called on a directory with no lock; the real rollback path is covered above.
        self.set_active('v3.8.0')
        no_lock = Path(tempfile.mkdtemp(prefix='kept-nolock-'))
        self.addCleanup(shutil.rmtree, no_lock, True)
        lc._rollback_engram_gate(self.world.install, no_lock, 'v1.0.0')  # no raise: allowed

    def test_unreadable_kept_lock_refuses_before_any_stop(self):
        self.set_active('v3.7.2')
        self.set_kept_lock('{not json')
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback refused: the kept release.*unreadable runtime.lock.json'):
            self.rollback()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_restore_state_path_is_not_gated_by_the_engram_pin(self):
        # With --restore-state the kept release's state copy is what comes back, so this gate does not run: the rollback
        # with the copy proceeds even though the active Engram is newer than the kept pin.
        self.set_active('v3.8.0')
        self.set_kept_lock(json.dumps({'components': {'engram': {'tag': 'v3.7.2'}}}))
        self.assertIn('v1.1.0 -> v1.0.0', self.rollback(restore_state=True))
        self.assertEqual(self.world.tag(), 'v1.0.0')


class DowngradeTest(Base):
    def setUp(self):
        super().setUp()
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])

    def test_older_explicit_tag_refuses_before_any_change(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'downgrade refused.*autocontroller rollback'):
            self.update(tag='v1.0.0')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.service.verbs, [])
        self.assertFalse((self.world.install / 'updates' / 'history.json').exists())
        self.assertFalse((self.world.install / 'rollback' / 'previous').exists())

    def test_same_version_is_still_a_no_op_not_a_refusal(self):
        self.assertIn('nothing to do', self.update(tag='v1.1.0'))

    def test_newer_release_is_still_allowed(self):
        self.world.install_version('v1.0.0', self.world.commits['v1.0.0'])
        self.assertIn('v1.0.0 -> v1.1.0', self.update())

    def test_source_install_without_version_may_take_any_release(self):
        (self.world.install / 'VERSION').unlink()
        self.assertIn('updated', self.update(tag='v1.0.0'))
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_unreadable_installed_version_refuses(self):
        (self.world.install / 'VERSION').write_text('{not json')
        with self.assertRaisesRegex(lc.LifecycleError, 'installed VERSION is unreadable'):
            self.update(tag='v1.0.0')
        self.assertEqual(self.service.verbs, [])

    def test_downgrade_refusal_leaves_staging_removed(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'downgrade refused'):
            self.update(tag='v1.0.0')
        self.assertFalse((self.world.install / 'updates' / 'staging').exists())


class HealthAndRollbackTest(Base):
    def test_start_failure_rolls_back_automatically(self):
        self.service.fail_start_for = {'v1.1.0'}
        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.world.text('autonomy-controller.py'), '# autonomy-controller.py one\n')
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())
        self.assertTrue(self.service.active)
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')

    def test_failed_health_check_rolls_back_and_stops_new_code_first(self):
        seen = []

        def check():
            seen.append(self.world.tag())
            return len(seen) > 1  # new release fails, restored previous passes
        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update(check=check)
        self.assertEqual(seen, ['v1.1.0', 'v1.0.0'])
        self.assertEqual(self.service.verbs, ['stop', 'start', 'stop', 'start'])

    def test_restored_but_unhealthy_is_reported(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'NOT healthy'):
            self.update(check=lambda: False)
        self.assertEqual(self.history()[-1]['result'], 'rollback_unhealthy')

    def test_new_code_and_restore_both_fail_records_the_restore_reason(self):
        # The new release fails its check; the restored previous release never publishes readiness.
        # The history keeps the original 'reason' and adds 'restore_reason' for the restore failure.
        self.service.silent_tags.add('v1.0.0')
        with self.assertRaisesRegex(lc.LifecycleError,
                                    'restored but NOT healthy.*did not publish startup readiness'):
            self.update(check=lambda: self.world.tag() == 'v1.0.0', ready_timeout=5)
        entry = self.history()[-1]
        self.assertEqual(entry['result'], 'rollback_unhealthy')
        self.assertEqual(entry['reason'], '--check failed')
        self.assertIn('did not publish startup readiness', entry['restore_reason'])

    def test_unreadable_state_inside_health_window_rolls_back_and_restores_previous(self):
        # R1: a `show` read that fails inside the window must not escape update. It is a failed check:
        # the new code is stopped, the staged swap is aborted, the previous release is restored byte-identical,
        # no rollback/incoming is left, and the failure is reported in the update result.
        before = {n: (self.world.install / n).read_bytes() for n in ('autonomy-controller.py', 'PROGRAM.json')}
        reads = {'after_start': 0}

        def unreadable(_service):
            reads['after_start'] += 1
            raise lc.LifecycleError('systemctl show returned unreadable output')

        def garbage_after_start(seconds):
            if 'start' in self.service.verbs and self.service.show_override is None and not reads['after_start']:
                self.service.show_override = unreadable
        original_stop = lifecycle_service.stop_service

        def stop_and_clear(units=None):
            original_stop(units)
            self.service.show_override = None  # the rollback's stop ends the scripted failure
        lifecycle_service.stop_service = stop_and_clear
        self.addCleanup(setattr, lifecycle_service, 'stop_service', original_stop)
        self.world.on_sleep = garbage_after_start
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertGreaterEqual(reads['after_start'], 1, 'the unreadable read must happen inside the window')
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())
        for name, data in before.items():
            self.assertEqual((self.world.install / name).read_bytes(), data, name)
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')

    def test_unreadable_first_state_after_start_rolls_back(self):
        # R1: the first read after start (the window's baseline) is also a failed check, never a raise
        # that would leave the new code running with rollback/incoming behind.
        before = (self.world.install / 'autonomy-controller.py').read_bytes()
        original_start, original_stop = lifecycle_service.start_service, lifecycle_service.stop_service

        def unreadable(_service):
            raise lc.LifecycleError('systemctl show returned unreadable output')

        def start_then_garbage(units=None):
            started = original_start(units)
            if self.service.installed_tag() == 'v1.1.0':
                self.service.show_override = unreadable
            return started

        def stop_and_clear(units=None):
            original_stop(units)
            self.service.show_override = None
        lifecycle_service.start_service, lifecycle_service.stop_service = start_then_garbage, stop_and_clear
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.install / 'rollback' / 'incoming').exists())
        self.assertEqual((self.world.install / 'autonomy-controller.py').read_bytes(), before)
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')

    def test_service_dying_in_health_window_triggers_rollback(self):
        def crash_after_start(seconds):
            if 'start' in self.service.verbs:
                self.service.active = False
        self.world.on_sleep = crash_after_start
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_auto_restart_during_the_health_window_rolls_back(self):
        # N1: a crash-looping controller goes activating/auto-restart, then comes back with a new PID
        # and NRestarts+1. The first poll saw the old process, so the window is unhealthy and rolls back.
        # One crash, then the old tree is restarted healthy: the crash is a single scripted event.
        def crash_once(seconds):
            if 'start' in self.service.verbs and not getattr(self, 'crashed', False):
                self.crashed = True
                self.service.show_override = lambda s: {'ActiveState': 'activating',
                                                        'SubState': 'auto-restart', 'MainPID': 0,
                                                        'NRestarts': 1}

        self.world.on_sleep = crash_once
        original_stop = lifecycle_service.stop_service

        def stop_and_clear(units=None):
            original_stop(units)
            self.service.show_override = None  # the rollback's stop ends the scripted crash
        lifecycle_service.stop_service = stop_and_clear
        self.addCleanup(setattr, lifecycle_service, 'stop_service', original_stop)
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.history()[-1]['result'], 'rolled_back')

    def test_main_pid_change_during_the_window_rolls_back(self):
        def new_pid(seconds):
            if 'start' in self.service.verbs and self.service.pid == 1001 and not getattr(self, 'moved', False):
                self.moved = True
                self.service.show_override = lambda s: {'ActiveState': 'active', 'SubState': 'running',
                                                        'MainPID': 9999, 'NRestarts': 0}
        self.world.on_sleep = new_pid
        with self.assertRaisesRegex(lc.LifecycleError, 'failed its health check'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_update_with_unit_activating_skips_drain_and_stops(self):
        # N1 problem 2: an auto-restart wait has no workers to drain. It must stop at once, not wait the
        # drain timeout, and no drain request may be written for it.
        self.service.show_override = lambda s: {'ActiveState': 'activating', 'SubState': 'auto-restart',
                                                'MainPID': 0, 'NRestarts': 3}
        drain_requests = []
        real_drain = lifecycle_service.drain

        def spy(state_dir, **kw):
            drain_requests.append(state_dir)
            return real_drain(state_dir, **kw)
        lifecycle_service.drain = spy
        self.addCleanup(setattr, lifecycle_service, 'drain', real_drain)
        self.service.verbs.clear()
        with self.assertRaisesRegex(lc.LifecycleError, 'NOT healthy|restored|failed its health check|stop'):
            self.update()
        self.assertEqual(drain_requests, [], 'an activating unit must not enter the drain path')
        self.assertIn('stop', self.service.verbs)
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_unreadable_show_output_during_update_fails_closed(self):
        # Unreadable state raises, it is never read as healthy or as stopped. Nothing is left half-swapped.
        self.service.show_override = lambda s: (_ for _ in ()).throw(lc.LifecycleError('unit state is unknown'))
        with self.assertRaisesRegex(lc.LifecycleError, 'unit state is unknown'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_inactive_service_failed_check_reports_not_started(self):
        self.service.active = False
        with self.assertRaisesRegex(lc.LifecycleError, 'its check FAILS'):
            self.update(check=lambda: False)
        self.assertFalse(self.service.active)
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_rollback_restores_previous_release(self):
        self.update()
        self.assertIn('v1.1.0 -> v1.0.0', self.rollback())
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_committed_rollback_restarts_the_web_unit_and_warns_when_that_fails(self):
        # Item 2: rollback restarts the web unit after the commit; a failed restart is a warning, not an error.
        # The shipped release carries the web unit (a manifested data file), so the restart gate sees it.
        self.update()
        restarts = []
        real_restart = lifecycle_units._try_restart_web
        self.addCleanup(setattr, lifecycle_units, '_try_restart_web', real_restart)
        lifecycle_units._try_restart_web = lambda: restarts.append(1) or 'web service restart failed (exit 5)'
        result = self.rollback()
        self.assertEqual(restarts, [1])
        self.assertIn('rolled back v1.1.0 -> v1.0.0', result)
        self.assertIn('warning: web service restart failed (exit 5)', result)
        self.assertEqual(self.world.tag(), 'v1.0.0', 'a failed web restart does not undo the rollback')

    def test_rollback_is_reversible(self):
        self.update()
        self.rollback()
        self.assertEqual(json.loads((self.world.install / 'rollback' / 'previous' / 'VERSION').read_text())['tag'],
                         'v1.1.0')
        self.rollback()
        self.assertEqual(self.world.tag(), 'v1.1.0')

    def test_rollback_without_previous_refuses(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'no previous release'):
            self.rollback()

    def test_rollback_health_failure_restores_current(self):
        self.update()
        # Only the release being rolled TO is unhealthy; the restored current release passes.
        with self.assertRaisesRegex(lc.LifecycleError, 'current release was restored'):
            self.rollback(check=lambda: self.world.tag() == 'v1.1.0')
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.history()[-1]['result'], 'failed_restored')

    def test_rollback_drains_and_stops_then_starts(self):
        self.update()
        self.service.verbs.clear()
        self.rollback()
        self.assertEqual(self.service.verbs, ['stop', 'start'])

    def test_rollback_of_an_inactive_service_stops_idempotently_and_never_starts(self):
        # S4: stop is always issued; an inactive service is not started by rollback.
        self.update()
        self.service.verbs.clear()
        self.service.active = False
        self.rollback()
        self.assertEqual(self.service.verbs, ['stop'])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_rollback_leaves_config_and_state_alone(self):
        self.update()
        (self.world.state_dir / 'keep.txt').write_text('state')
        self.rollback()
        self.assertEqual(self.world.text('config.json'), '{"projects": []}\n')
        self.assertEqual((self.world.state_dir / 'keep.txt').read_text(), 'state')


class HistoryTest(Base):
    def test_unreadable_history_refuses_before_any_change(self):
        (self.world.install / 'updates').mkdir(mode=0o700)
        (self.world.install / 'updates' / 'history.json').write_text('{not a list')
        with self.assertRaisesRegex(lc.LifecycleError, 'unreadable'):
            self.update()
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual((self.world.install / 'updates' / 'history.json').read_text(), '{not a list')

    def test_history_appends_across_operations(self):
        self.update()
        self.rollback()
        self.assertEqual([h['action'] for h in self.history()], ['update', 'rollback'])


class ActionRecordTest(Base):
    """#127 slice 3: the progress record of a recorded update or rollback never changes the outcome it describes."""

    def record(self):
        return lc.read_action_record(self.world.install)

    def test_a_recorded_update_ends_completed_with_the_result_line(self):
        out = self.update(record=True)
        doc = self.record()
        self.assertEqual((doc['action'], doc['status'], doc['to']), ('update', 'completed', 'v1.1.0'))
        self.assertEqual(doc['message'], out)
        self.assertIsNotNone(doc['finished'])

    def test_a_failed_update_is_recorded_as_failed_and_its_error_is_raised_unchanged(self):
        self.service.fail_start_for = {'v1.1.0'}
        with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
            self.update(record=True)
        self.assertEqual(self.record()['status'], 'failed')

    def test_a_failing_completed_write_keeps_the_successful_update_and_adds_a_warning(self):
        real_write = lifecycle_transition.write_action_record

        def fail_completed(target, action, status, **kw):
            if status == 'completed':
                raise OSError('disk full')
            return real_write(target, action, status, **kw)

        with mock.patch.object(lifecycle_transition, 'write_action_record', side_effect=fail_completed):
            out = self.update(record=True)
        self.assertTrue(out.startswith('updated v1.0.0 -> v1.1.0'))
        self.assertIn('warning: the progress record could not be updated', out)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertEqual(self.record()['status'], 'running')  # the stale state is visible, never a fake completion

    def test_a_failing_failed_write_reraises_the_original_error_not_the_write_error(self):
        self.service.fail_start_for = {'v1.1.0'}
        real_write = lifecycle_transition.write_action_record

        def fail_failed(target, action, status, **kw):
            if status == 'failed':
                raise lc.LifecycleError('record write refused')
            return real_write(target, action, status, **kw)

        with mock.patch.object(lifecycle_transition, 'write_action_record', side_effect=fail_failed):
            with self.assertRaisesRegex(lc.LifecycleError, 'restored and running'):
                self.update(record=True)

    def test_an_unwritable_running_record_refuses_before_anything_is_stopped(self):
        with mock.patch.object(lifecycle_transition, 'write_action_record', side_effect=OSError('read-only')):
            with self.assertRaises(OSError):
                self.update(record=True)
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_a_lock_refusal_leaves_the_older_record_untouched(self):
        # An earlier finished run's record: a refused second run must not overwrite it (the operation lock is taken
        # before _recorded writes `running`).
        lifecycle_transition.write_action_record(self.world.install, 'update', 'completed', from_tag='v1.0.0', to_tag='v1.1.0',
                               message='older result', started=1.0, finished=2.0)
        with mock.patch.object(lifecycle_base, 'locked', side_effect=lc.LifecycleError('lifecycle.lock is held by another operation')):
            with self.assertRaisesRegex(lc.LifecycleError, 'held'):
                self.update(record=True)
        self.assertEqual(self.record()['message'], 'older result')


class RefusalTest(Base):
    def test_agent_markers_refuse_update_and_rollback_before_any_work(self):
        for marker in ('AUTONOMY_PROJECT_ROOT', 'AUTONOMY_OPENCODE', 'AUTOCONTROLLER_LEARNING_INSTRUCTIONS'):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(lc.LifecycleError, 'agent session'):
                    self.update(environ={marker: 'x'})
                with self.assertRaisesRegex(lc.LifecycleError, 'agent session'):
                    self.rollback(environ={marker: 'x'})
        self.assertEqual(self.world.gh.calls, [])
        self.assertEqual(self.service.verbs, [])

    def test_agent_refusal_wins_over_yes_flag(self):
        with self.assertRaisesRegex(lc.LifecycleError, 'agent session'):
            self.update(environ={'AUTONOMY_OPENCODE': '/x'}, yes=True)

    def test_lifecycle_lock_waits_and_onboarding_lock_fails_fast(self):
        # Pin the lock modes: a second update waits on lifecycle.lock (blocking), while onboarding.lock
        # is fail-fast. A real wait would hang an in-process test, so the modes are recorded instead.
        modes = []
        original = lifecycle_base.locked

        def spy(path, *, blocking):
            modes.append((path.name, blocking))
            return original(path, blocking=blocking)
        lifecycle_base.locked = spy
        try:
            self.update()
        finally:
            lifecycle_base.locked = original
        self.assertEqual(modes, [(lc.LIFECYCLE_LOCK, True), (lc.ONBOARDING_LOCK, False)])

    def test_onboarding_lock_blocks_update(self):
        with lc.locked(self.world.install / lc.ONBOARDING_LOCK, blocking=False):
            with self.assertRaisesRegex(lc.LifecycleError, 'held by another operation'):
                self.update()

    def test_leftover_incoming_snapshot_blocks_new_swap(self):
        (self.world.install / 'rollback' / 'incoming').mkdir(parents=True, mode=0o700)
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback/incoming exists'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')


class DrainCleanupTest(Base):
    def test_exception_in_body_withdraws_request_and_ready(self):
        with self.assertRaises(RuntimeError):
            with lifecycle_service.drain(self.world.state_dir, timeout=60, sleep=self.world.answering_sleep,
                          clock=self.world.clock):
                raise RuntimeError('boom')
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_REQUEST).exists())
        self.assertFalse((self.world.state_dir / lifecycle_service.DRAIN_READY).exists())


class LegacyRequestStepTest(unittest.TestCase):
    """#127 V2 2d step 1: the legacy-retire request (identity per project) and its read-only detection."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='legacy-request-')
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name) / 'install'
        (self.target / 'state').mkdir(mode=0o700, parents=True)
        self.db = self.target / 'state' / 'controller.db'

    def seed(self, name, *, session='ses_legacy1', started=1000.0):
        import controller_db as cdb
        cdb.register_project(self.target / 'state', name, f'example-owner/{name}', Path(temp_checkout(self, name)))
        cdb.seed_marker(self.target / 'state', name, {'title': f'{name} cycle', 'session_id': session, 'status': 'running',
                                                       'started': started, 'pid': 99999999})

    def test_no_database_or_no_pending_marker_means_no_candidates(self):
        self.assertEqual(lifecycle_legacy.legacy_marker_candidates(self.target), [])
        import controller_db as cdb
        cdb.register_project(self.target / 'state', 'alpha', 'example-owner/alpha', Path(temp_checkout(self, 'alpha')))
        self.assertEqual(lifecycle_legacy.legacy_marker_candidates(self.target), [])

    def test_detection_names_each_pending_marker_with_its_identity_enabled_or_not(self):
        self.seed('alpha', session='ses_a', started=1000.0)
        self.seed('beta', session='ses_b', started=2000.0)
        found = {c['name']: c for c in lifecycle_legacy.legacy_marker_candidates(self.target)}
        self.assertEqual(set(found), {'alpha', 'beta'})
        self.assertEqual(found['alpha']['session_id'], 'ses_a')
        self.assertEqual(found['beta']['started_at'], 2000.0)
        self.assertIsInstance(found['alpha']['execution_id'], int)

    def test_unreadable_database_refuses_instead_of_guessing(self):
        self.db.write_bytes(b'not a sqlite database at all')
        with self.assertRaisesRegex(lc.LifecycleError, 'cannot tell whether a V1.1 session is pending'):
            lifecycle_legacy.legacy_marker_candidates(self.target)

    def test_request_round_trips_and_is_private(self):
        candidates = [{'name': 'alpha', 'execution_id': 7, 'session_id': 'ses_a', 'started_at': 1000.0}]
        lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', candidates)
        path = lifecycle_legacy.legacy_request_path(self.target)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        request, reason = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(reason)
        self.assertEqual(request['transition_id'], 'a1b2c3d4e5f60718')
        self.assertEqual(request['projects'], candidates)

    def test_request_is_never_overwritten_and_a_symlink_is_refused(self):
        candidates = [{'name': 'alpha', 'execution_id': 7, 'session_id': 'ses_a', 'started_at': 1000.0}]
        lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', candidates)
        with self.assertRaises(FileExistsError):
            lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', candidates)
        path = lifecycle_legacy.legacy_request_path(self.target)
        path.unlink()
        path.symlink_to(Path(temp_checkout(self, 'elsewhere')) / 'x')
        with self.assertRaisesRegex(lc.LifecycleError, 'not a regular file'):
            lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', candidates)
        request, reason = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(request)
        self.assertEqual(reason, 'request is not a regular file')

    def test_status_and_doctor_show_a_pending_request_and_nothing_without_one(self):
        self.assertEqual(lifecycle_legacy.legacy_request_lines(self.target), [])
        (self.target / 'state' / lifecycle_legacy.LEGACY_RETIRE_REQUEST).write_text('{not a request')
        unusable = lifecycle_legacy.legacy_request_lines(self.target)
        self.assertEqual(len(unusable), 1)
        self.assertIn('request unusable', unusable[0])
        self.assertIn('rollback --restore-state', unusable[0])  # E2: status names the working remedy
        (self.target / 'state' / lifecycle_legacy.LEGACY_RETIRE_REQUEST).unlink()
        identity = {'name': 'alpha', 'execution_id': 7, 'session_id': 'ses_a', 'started_at': 1000.0}
        lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', [identity])
        lines = lifecycle_legacy.legacy_request_lines(self.target)
        self.assertEqual(len(lines), 1)
        self.assertIn('pending for alpha', lines[0])
        self.assertIn('a1b2c3d4e5f60718', lines[0])
        # G3: the pending line points to where the kept reason is logged, and to the operator steps.
        self.assertIn('legacy retire kept for <project>', lines[0])
        self.assertIn('"Ordered steps"', lines[0])
        status = lc.status_lines(self.target, active=False)
        self.assertTrue(any('pending for alpha' in line for line in status))
        failures, warnings = lc.diagnose(self.target, unit_dir=self.target / 'units', bin_dir=self.target / 'bin')
        self.assertTrue(any('pending for alpha' in w for w in warnings))
        self.assertFalse(any('pending for alpha' in f for f in failures))  # pending is normal state, never a failure

    def test_malformed_request_is_reported_not_trusted(self):
        lifecycle_legacy.legacy_request_path(self.target).write_text('{"schema": 1, "transition_id": "x", "projects": []}')
        request, reason = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(request)
        self.assertIsNotNone(reason)

    def test_a_request_names_only_projects_the_controller_accepts(self):
        # #127 V2 2d item 9: the lifecycle uses the controller's project-name rule, so a dotted name is refused.
        identity = {'execution_id': 1, 'session_id': 'ses_a', 'started_at': 1000.0}
        doc = {'schema': 1, 'transition_id': 'a1b2c3d4e5f60718', 'projects': [{'name': 'alpha.beta', **identity}]}
        with self.assertRaisesRegex(lc.LifecycleError, r'^legacy retire request project name is unsafe$'):
            lifecycle_legacy.validate_legacy_request(json.dumps(doc).encode('utf-8'))  # the controller's name rule, by its message
        doc['projects'][0]['name'] = 'alpha-beta'
        self.assertEqual(lifecycle_legacy.validate_legacy_request(json.dumps(doc).encode('utf-8'))['projects'][0]['name'], 'alpha-beta')


class LegacyUpdateTest(Base):
    """#127 V2 2d step 2: a V1.1 install's pending marker refuses the update before any stop, unless the flag is set.

    The World installs v1.0.0 (below V2), so every test here is a real pre-V2 migration. The marker is a pending
    execution row in the install's controller.db, as a v1.1.x controller leaves it.
    """

    def seed_marker(self, name='alpha'):
        import controller_db as cdb
        state = self.world.state_dir
        cdb.register_project(state, name, f'example-owner/{name}', Path(temp_checkout(self, name)))
        cdb.seed_marker(state, name, {'title': f'{name} cycle', 'session_id': f'ses_{name}', 'status': 'running',
                                      'started': 1000.0, 'pid': 99999999})
        store = storage.Store(state / storage.DB_NAME)
        try:
            row = store.load_execution(name)
        finally:
            store.close()
        return {'name': name, 'execution_id': row['id'], 'session_id': row['session_id'], 'started_at': row['started_at']}

    def test_pending_v1_1_marker_refuses_before_any_stop_and_names_the_flag(self):
        self.seed_marker('alpha')
        self.seed_marker('beta')
        with self.assertRaisesRegex(lc.LifecycleError, r'alpha \(session ses_alpha\), beta \(session ses_beta\)') as ctx:
            self.update()
        message = str(ctx.exception)
        self.assertIn('stop it there before you rerun with --retire-legacy-sessions', message)  # E1: stop, then flag
        self.assertIn('which confirms that those sessions are stopped', message)  # E1: the flag is the statement
        self.assertIn('may still be running in the personal OpenCode service', message)
        self.assertIn('Nothing was changed.', message)
        self.assertEqual(self.service.verbs, [])
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())
        self.assertFalse((self.world.install / 'updates' / 'transition.json').exists())

    def test_flag_writes_the_request_inside_the_transition_and_a_failed_install_removes_it(self):
        self.seed_marker('alpha')
        real_install = lifecycle_program.install_program_files
        seen = {}

        def failing_install(*args, **kwargs):
            # The request exists after the snapshot and before the first install, and names the identity seen at detection.
            # The restore after a failed install calls install again: only the first call is the transition's own.
            if 'request' not in seen:
                seen['request'], seen['reason'] = lifecycle_legacy.read_legacy_request(self.world.install)
            raise lc.LifecycleError('simulated install failure')
        lifecycle_program.install_program_files = failing_install
        self.addCleanup(setattr, lifecycle_program, 'install_program_files', real_install)
        with self.assertRaisesRegex(lc.LifecycleError, 'simulated install failure'):
            self.update(retire_legacy_sessions=True)
        self.assertIsNone(seen['reason'])
        self.assertEqual([p['name'] for p in seen['request']['projects']], ['alpha'])
        self.assertEqual(seen['request']['projects'][0]['session_id'], 'ses_alpha')
        self.assertIsInstance(seen['request']['transition_id'], str)
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())  # the abort removed it
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_failed_qualification_removes_the_request_and_leaves_the_marker_untouched(self):
        identity = self.seed_marker('alpha')
        # The candidate never activates on a failed qualification: the health check fails after the install, so the
        # transition restores the previous release, its state copy (controller.db with the row), and removes the request.
        with self.assertRaisesRegex(lc.LifecycleError, 'failed update|health'):
            self.update(retire_legacy_sessions=True, check=lambda: False)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())
        store = storage.Store(self.world.state_dir / storage.DB_NAME)
        try:
            row = store.load_execution('alpha')
        finally:
            store.close()
        self.assertIsNotNone(row)  # still unreleased
        self.assertEqual((row['id'], row['session_id'], row['started_at']),
                         (identity['execution_id'], identity['session_id'], identity['started_at']))

    def test_rollback_removes_a_leftover_request_so_a_later_update_can_write_one(self):
        self.update()  # v1.0.0 -> v1.1.0, no marker
        identity = self.seed_marker('alpha')
        lifecycle_legacy.write_legacy_request(self.world.install, 'a1b2c3d4e5f60718', [identity])  # a request left behind
        self.rollback()
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())
        self.assertEqual(self.world.tag(), 'v1.0.0')
        lifecycle_legacy.write_legacy_request(self.world.install, 'b2c3d4e5f6071829', [identity])  # a fresh request is not blocked

    def test_a_disabled_projects_marker_is_detected_before_any_stop(self):
        # #127 V2 2d (fix B): a disabled config project is not synced, but its unreleased V1.1 row is still a pending
        # legacy session. Detection reads the row, so the refusal names the project even though it is disabled.
        import controller_db as cdb
        state = self.world.state_dir
        cdb.register_project(state, 'omega', 'example-owner/omega', Path(temp_checkout(self, 'omega')))
        cdb.seed_marker(state, 'omega', {'title': 'omega cycle', 'session_id': 'ses_omega', 'status': 'running',
                                         'started': 1000.0, 'pid': 99999999})
        disabled_config = {'projects': [{'name': 'omega', 'repo': 'example-owner/omega', 'enabled': False}]}
        store = storage.Store(state / storage.DB_NAME)
        try:
            with store.write() as tx:
                storage.sync_projects(tx, disabled_config)  # a disabled entry is skipped; the row is not touched
        finally:
            store.close()
        candidates = lifecycle_legacy.legacy_marker_candidates(self.world.install)
        self.assertEqual([c['name'] for c in candidates], ['omega'])
        with self.assertRaisesRegex(lc.LifecycleError, 'omega'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def test_a_session_less_marker_is_named_by_its_title_and_the_request_keeps_only_identity(self):
        # E1: the refusal names the title when no session id is recorded. The request schema is strict, so the title
        # is a label for the refusal only and is never written into the request.
        import controller_db as cdb
        state = self.world.state_dir
        cdb.register_project(state, 'gamma', 'example-owner/gamma', Path(temp_checkout(self, 'gamma')))
        cdb.seed_marker(state, 'gamma', {'title': 'gamma cycle', 'status': 'running', 'started': 1000.0, 'pid': 99999999})
        with self.assertRaisesRegex(lc.LifecycleError, r'gamma \(session title gamma cycle\)'):
            self.update()
        self.assertEqual(self.world.tag(), 'v1.0.0')
        candidate = lifecycle_legacy.legacy_marker_candidates(self.world.install)[0]
        self.assertEqual(candidate['title'], 'gamma cycle')
        lifecycle_legacy.write_legacy_request(self.world.install, 'c3d4e5f607182930', [candidate])
        request, problem = lifecycle_legacy.read_legacy_request(self.world.install)
        self.assertIsNone(problem)
        self.assertEqual(set(request['projects'][0]), set(lifecycle_legacy.LEGACY_RETIRE_PROJECT_KEYS))

    def test_a_committed_update_keeps_the_request_for_the_v2_controller(self):
        # #127 V2 2d: the request is removed only on failure or rollback. A committed update leaves it for the V2
        # controller's first start, which retires the named markers under lifecycle.lock.
        self.seed_marker('alpha')
        self.update(retire_legacy_sessions=True, yes=True)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        request, problem = lifecycle_legacy.read_legacy_request(self.world.install)
        self.assertIsNone(problem, 'a committed update leaves a readable request')
        self.assertIsNotNone(request, 'a committed update keeps the request for the V2 controller')
        self.assertEqual([p['name'] for p in request['projects']], ['alpha'])

    def test_the_documented_remedy_restores_the_marker_past_an_unusable_request_and_rewrites_it(self):
        # #127 V2 2d (E2): the remedy for an unusable request is `rollback --restore-state` to the V1.1 release, then a
        # flagged update again. A plain rerun while V2 is installed returns `already at`, so it cannot be the remedy.
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        identity = self.seed_marker('alpha')
        self.update(tag='v2.0.0', retire_legacy_sessions=True, yes=True)
        self.assertEqual(self.world.tag(), 'v2.0.0')
        # PRECONDITION: the operator has run `autocontroller stop` first, so the V2 unit is inactive. Without that step
        # the rollback starts the restored V1.1 controller (see the next test). This test checks the documented order.
        self.service.stop()
        (self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).write_text('{not a request')
        request, problem = lifecycle_legacy.read_legacy_request(self.world.install)
        self.assertIsNone(request)
        self.assertIsNotNone(problem)
        verbs_before = len(self.service.verbs)
        self.rollback(restore_state=True)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertNotIn('start', self.service.verbs[verbs_before:], 'stopped first: the restored V1.1 controller stays down')
        self.assertFalse(self.service.is_active())
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())  # rollback removed the bad file
        store = storage.Store(self.world.state_dir / storage.DB_NAME)
        try:
            row = store.load_execution('alpha')
        finally:
            store.close()
        self.assertIsNotNone(row, 'the restored state holds the unreleased marker again')
        self.assertEqual((row['id'], row['session_id'], row['started_at']),
                         (identity['execution_id'], identity['session_id'], identity['started_at']))
        self.update(tag='v2.0.0', retire_legacy_sessions=True, yes=True)
        self.assertEqual(self.world.tag(), 'v2.0.0')
        request, problem = lifecycle_legacy.read_legacy_request(self.world.install)
        self.assertIsNone(problem, 'a second flagged update writes a valid request')
        self.assertEqual([p['name'] for p in request['projects']], ['alpha'])

    def test_a_rollback_without_stopping_first_starts_the_restored_v1_1_controller(self):
        # #127 V2 2d (F1): a V2 unit in its auto-restart wait (`activating`) after an unusable request is not a stopped
        # unit, so the rollback starts the restored V1.1 controller. Hence the documented first step: `stop`.
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        self.seed_marker('alpha')
        self.update(tag='v2.0.0', retire_legacy_sessions=True, yes=True)
        (self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).write_text('{not a request')
        # Only the first read (the pre-stop state) reports activating; later reads follow the fake, so the start is
        # verified as a normal start.
        reads = {'n': 0}

        def activating_once(svc):
            reads['n'] += 1
            if reads['n'] == 1:
                return {'ActiveState': 'activating', 'SubState': 'auto-restart', 'MainPID': 0, 'NRestarts': svc.restarts}
            svc.show_override = None
            return svc.unit_state()
        self.service.show_override = activating_once
        verbs_before = len(self.service.verbs)  # the update above already recorded a start: assert only on the rollback
        self.rollback(restore_state=True)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertIn('start', self.service.verbs[verbs_before:],
                      'an activating V2 unit is stopped and the restored V1.1 controller is started by the rollback')
        self.assertTrue(self.service.is_active(), 'the restored V1.1 controller is running after the rollback')

    def test_the_migration_section_shows_with_the_retire_flag_and_does_not_repeat_its_note(self):
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        self.world.gh.publish('v2.0.0', self.world.commits['v1.1.0'])
        self.seed_marker('alpha')
        result = self.update(tag='v2.0.0', retire_legacy_sessions=True, yes=True)
        self.assertIn('migration to V2 (see docs/MIGRATION.md)', result)
        self.assertEqual(result.count('NOT migrated'), 2, 'the retired-sessions note and the migration section, once each')

    def test_a_successful_flagged_update_result_states_that_history_is_not_migrated(self):
        # #127 V2 2d item 3: with --yes there is no confirmation to read, so the result itself must say it.
        self.seed_marker('alpha')
        result = self.update(retire_legacy_sessions=True, yes=True)
        self.assertIn('updated v1.0.0', result)
        self.assertIn('alpha', result)
        self.assertIn('NOT migrated', result)
        self.assertIn('restarts', result)
        self.assertIn('confirmed those sessions are stopped', result)  # E1: --yes skips the prompt, so the result says it

    def test_an_update_that_retires_nothing_does_not_claim_a_retirement(self):
        result = self.update(yes=True)
        self.assertIn('updated v1.0.0', result)
        self.assertNotIn('NOT migrated', result)

    def test_flag_confirmation_states_that_personal_history_is_not_migrated(self):
        self.seed_marker('alpha')
        prompts = []

        def answer(prompt):
            prompts.append(prompt)
            return 'n'  # cancel at the prompt: nothing else is needed to see the text
        with self.assertRaisesRegex(lc.LifecycleError, 'cancelled'):
            self.update(retire_legacy_sessions=True, yes=False, ask=answer)
        self.assertIn('NOT migrated', prompts[0])
        self.assertIn('confirms that those sessions are stopped', prompts[0])  # E1
        self.assertEqual(self.world.tag(), 'v1.0.0')

    def held_request_on_v2(self) -> bytes:
        """v1.1.0 -> v2.0.0 with a pending marker. V2 has not settled the request yet; v2.0.1 is published."""
        self.world.install_version('v1.1.0', self.world.commits['v1.1.0'])
        for tag in ('v2.0.0', 'v2.0.1'):
            self.world.gh.publish(tag, self.world.commits['v1.1.0'])
        self.seed_marker('alpha')
        self.update(tag='v2.0.0', retire_legacy_sessions=True)
        return lifecycle_legacy.legacy_request_path(self.world.install).read_bytes()

    def assert_held(self, tag, request):
        self.assertEqual(self.world.tag(), tag)
        self.assertEqual([c['name'] for c in lifecycle_legacy.legacy_marker_candidates(self.world.install)], ['alpha'])
        path = lifecycle_legacy.legacy_request_path(self.world.install)
        self.assertTrue(path.is_file(), 'the pending marker lost its retirement request')
        self.assertEqual(path.read_bytes(), request)
        self.assertFalse((self.world.install / storage.TRANSITION_RECORD).exists())

    def crash_in(self, owner, name, run):
        # owner: the part whose function is replaced; the caller names it, because a name's owner is not its prefix.
        class Crash(BaseException):
            pass
        with mock.patch.object(owner, name, side_effect=Crash), self.assertRaises(Crash):
            run()

    def recover(self):
        lc.recover(self.world.install, environ={}, yes=True, drain_timeout=60, sleep=self.world.answering_sleep,
                   clock=self.world.clock, check=lambda: True)

    def test_a_failed_rollback_from_v2_keeps_the_request_with_its_marker(self):
        request = self.held_request_on_v2()
        for restore_state in (False, True):
            with self.subTest(restore_state=restore_state):
                health = iter([False])
                with self.assertRaisesRegex(lc.LifecycleError, 'health'):
                    self.rollback(restore_state=restore_state, check=lambda h=health: next(h, True))
                self.assert_held('v2.0.0', request)

    def test_a_failed_or_interrupted_update_between_v2_releases_keeps_the_request(self):
        request = self.held_request_on_v2()
        health = iter([False])
        with self.assertRaisesRegex(lc.LifecycleError, 'health'):
            self.update(tag='v2.0.1', check=lambda: next(health, True))
        self.assert_held('v2.0.0', request)
        with mock.patch.object(lifecycle_program, '_prune', side_effect=[lc.LifecycleError('simulated'), None]):
            with self.assertRaisesRegex(lc.LifecycleError, 'simulated'):
                self.update(tag='v2.0.1')
        self.assert_held('v2.0.0', request)
        self.crash_in(lifecycle_service, 'verified', lambda: self.update(tag='v2.0.1'))
        self.recover()
        self.assert_held('v2.0.0', request)

    def test_a_rollback_between_v2_releases_keeps_the_request(self):
        request = self.held_request_on_v2()
        self.update(tag='v2.0.1')
        self.assert_held('v2.0.1', request)
        self.rollback()
        self.assert_held('v2.0.0', request)

    def test_a_state_restore_brings_a_settled_request_back_with_its_marker(self):
        request = self.held_request_on_v2()
        self.update(tag='v2.0.1')
        with mock.patch.object(lifecycle_liveness, 'guard_liveness', return_value='not running'), \
             mock.patch.object(lifecycle_liveness, '_legacy_child_evidence', return_value=('not running', None)):
            lc.process_legacy_request(self.world.state_dir)
        self.assertEqual(lifecycle_legacy.legacy_marker_candidates(self.world.install), [])
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.world.install).exists())
        self.rollback(restore_state=True)
        self.assert_held('v2.0.0', request)

    def test_a_rollback_to_v1_1_interrupted_while_committing_still_removes_the_request(self):
        self.held_request_on_v2()
        self.crash_in(lifecycle_snapshot, 'commit_swap', lambda: self.rollback(restore_state=True))
        self.assertTrue(lifecycle_legacy.legacy_request_path(self.world.install).exists())
        self.recover()
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.world.install).exists())

    def test_a_request_that_is_not_a_regular_file_does_not_block_its_documented_remedy(self):
        self.held_request_on_v2()
        path = lifecycle_legacy.legacy_request_path(self.world.install)
        path.unlink()
        path.symlink_to(self.world.install / 'config.json')
        self.rollback(restore_state=True)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(path.is_symlink())
        self.assertTrue((self.world.install / 'config.json').is_file())

    def test_an_update_refuses_an_unusable_request_before_any_stop_and_the_remedy_still_works(self):
        self.held_request_on_v2()
        self.service.stop()
        path = lifecycle_legacy.legacy_request_path(self.world.install)
        path.write_text('{not a request', encoding='utf-8')
        verbs = len(self.service.verbs)
        with self.assertRaisesRegex(lc.LifecycleError, 'rollback --restore-state'):
            self.update(tag='v2.0.1')
        self.assertEqual(len(self.service.verbs), verbs, 'nothing is stopped or started')
        self.assertEqual(self.world.tag(), 'v2.0.0')
        self.assertEqual(path.read_bytes(), b'{not a request')
        self.assertFalse((self.world.install / storage.TRANSITION_RECORD).exists())
        self.rollback(restore_state=True)
        self.assertEqual(self.world.tag(), 'v1.1.0')
        self.assertFalse(path.exists())

    def update_with_a_marker_during_the_drain(self, name, **kw):
        """Run an update in which `name` gets a pending V1.1 marker after the pre-stop check and before the stop."""
        real_stop = lifecycle_service.stop_service
        seeded = []

        def stop(*args, **kwargs):
            if not seeded:
                seeded.append(self.seed_marker(name))
            return real_stop(*args, **kwargs)
        self.world.service.verbs.clear()
        with mock.patch.object(lifecycle_service, 'stop_service', stop):
            with self.assertRaisesRegex(lc.LifecycleError, 'became pending while the update was stopping the controller') as ctx:
                self.update(**kw)
        self.assertEqual(len(seeded), 1)
        self.assertEqual(self.world.tag(), 'v1.0.0')
        self.assertEqual(self.world.service.verbs, ['stop', 'start'], 'the old release runs again')
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())
        self.assertFalse((self.world.install / 'updates' / 'transition.json').exists())
        self.assertIn(name, [c['name'] for c in lifecycle_legacy.legacy_marker_candidates(self.world.install)])
        return str(ctx.exception)

    def test_a_marker_that_appears_during_the_drain_refuses_after_the_stop(self):
        message = self.update_with_a_marker_during_the_drain('alpha')
        self.assertIn('alpha (session ses_alpha)', message)
        self.assertIn('--retire-legacy-sessions', message)

    def test_the_flag_never_covers_a_session_that_appeared_after_the_confirmation(self):
        self.seed_marker('alpha')
        message = self.update_with_a_marker_during_the_drain('beta', retire_legacy_sessions=True)
        self.assertIn('beta (session ses_beta)', message)
        self.assertNotIn('ses_alpha', message)  # confirmed before the stop

    def test_no_pending_marker_needs_no_flag_and_writes_no_request(self):
        self.assertIn('v1.0.0 -> v1.1.0', self.update())
        self.assertFalse((self.world.state_dir / lifecycle_legacy.LEGACY_RETIRE_REQUEST).exists())


class LegacyProcessTest(unittest.TestCase):
    """#127 V2 2d step 3: the V2 controller retires the markers a request names, under lifecycle.lock, before workers.

    No OpenCode is involved: the marker's guard is the only process that could be live, and it is a fake pid here.
    """

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='legacy-process-')
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name) / 'install'
        self.state = self.target / 'state'
        self.state.mkdir(mode=0o700, parents=True)
        self.db = self.state / 'controller.db'
        self.proc = self.fake_proc({})  # the child scan reads this fake tree, never the host /proc

    def seed(self, name='alpha', *, pid=99999999, status='running'):
        import controller_db as cdb
        cdb.register_project(self.state, name, f'example-owner/{name}', Path(temp_checkout(self, name)))
        cdb.seed_marker(self.state, name, {'title': f'{name} cycle', 'session_id': f'ses_{name}', 'status': status,
                                           'started': 1000.0, 'pid': pid})
        return self.identity(name)

    def identity(self, name):
        store = storage.Store(self.db)
        try:
            row = store.load_execution(name)
            return {'name': name, 'execution_id': row['id'], 'session_id': row['session_id'],
                    'started_at': row['started_at']}
        finally:
            store.close()

    def request(self, *entries):
        lifecycle_legacy.write_legacy_request(self.target, 'a1b2c3d4e5f60718', list(entries))

    def marker(self, name):
        store = storage.Store(self.db)
        try:
            return store.load_execution(name)
        finally:
            store.close()

    def test_request_retires_the_identity_matched_marker_and_keeps_the_checkpoint(self):
        identity = self.seed('alpha')
        store = storage.Store(self.db)
        with store.write() as tx:
            tx.save_checkpoint('alpha', {'kind': 'issue', 'number': 7, 'url': '', 'phase': 'code'})
        store.close()
        self.request(identity)
        lines = lc.process_legacy_request(self.state, self.proc)
        self.assertEqual(self.marker('alpha'), None)  # released: no unreleased execution remains
        store = storage.Store(self.db)
        self.assertEqual(store.load_checkpoint('alpha')['number'], 7)  # the checkpoint is kept
        retry = store.load_retries('alpha')['issue:7']
        store.close()
        self.assertEqual(retry['reason'], lifecycle_legacy.LEGACY_RETIRE_REASON)
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.target).exists())
        self.assertTrue(any('retired for alpha' in line for line in lines))

    def test_a_project_renamed_after_detection_is_still_released(self):
        # Activation syncs projects before it processes the request, and sync_projects renames a row by its repo.
        identity = self.seed('alpha')
        self.request(identity)
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.conn.execute("UPDATE projects SET name = 'alpha-renamed' WHERE name = 'alpha'")
        finally:
            store.close()
        lines = lc.process_legacy_request(self.state, self.proc)
        self.assertIsNone(self.marker('alpha-renamed'))  # released under the new name
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.target).exists())
        self.assertTrue(any('retired for alpha' in line for line in lines))

    def test_a_new_execution_on_the_same_project_is_never_matched_by_an_old_request(self):
        import controller_db as cdb
        old = self.seed('alpha')
        self.request(old)
        store = storage.Store(self.db)
        try:
            with store.write() as tx:
                tx.release_marker('alpha')  # the named execution ends; a new one starts on the same project
        finally:
            store.close()
        cdb.seed_marker(self.state, 'alpha', {'title': 'alpha next', 'session_id': 'ses_next', 'status': 'running',
                                              'started': 2000.0, 'pid': 99999999})
        lines = lc.process_legacy_request(self.state, self.proc)
        self.assertEqual(self.marker('alpha')['session_id'], 'ses_next')  # the new marker is untouched
        self.assertTrue(any('no longer matches' in line for line in lines))

    def test_identity_mismatch_skips_and_never_releases(self):
        identity = self.seed('alpha')
        self.request(dict(identity, session_id='ses_someone_else'))
        lines = lc.process_legacy_request(self.state, self.proc)
        self.assertIsNotNone(self.marker('alpha'))  # still unreleased, same identity
        self.assertEqual(self.identity('alpha'), identity)
        self.assertTrue(any('no longer matches' in line for line in lines))
        self.assertFalse(lifecycle_legacy.legacy_request_path(self.target).exists())  # a stale request is consumed, harmlessly

    def test_the_rewrite_never_writes_through_a_symlink_at_the_tmp_path(self):
        # #127 V2 2d item 10: a kept entry rewrites the request through a tmp file; a link planted there must not be
        # followed, so the file it names keeps its content.
        identity = self.seed('alpha')
        self.request(identity)
        victim = self.target / 'victim.txt'
        victim.write_text('untouched')
        tmp = lifecycle_legacy.legacy_request_path(self.target).with_name(f'.{lifecycle_legacy.LEGACY_RETIRE_REQUEST}.tmp')
        tmp.symlink_to(victim)
        with mock.patch.object(lifecycle_liveness, 'guard_liveness', return_value='unknown'):
            lc.process_legacy_request(self.state, self.proc)
        self.assertEqual(victim.read_text(), 'untouched')  # the link was never followed
        request, problem = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(problem)
        self.assertEqual(request['projects'][0]['name'], 'alpha')  # the rewrite itself landed on the real request
        self.assertFalse(tmp.is_symlink())  # the stale link was replaced, not kept

    def fake_proc(self, entries):
        """A fake /proc: {pid: {'cmdline': [argv...], 'uid': N}}. Returns its Path. Host processes are never read."""
        proc = Path(tempfile.mkdtemp(prefix='fake-proc-'))
        self.addCleanup(shutil.rmtree, proc, True)
        for pid, spec in entries.items():
            d = proc / str(pid)
            d.mkdir()
            (d / 'cmdline').write_bytes(b''.join(a.encode() + b'\0' for a in spec['cmdline']))
        return proc

    def test_a_sigkilled_guard_whose_opencode_child_still_runs_is_kept(self):
        # #127 V2 2d item 5: the v1.1.x guard is SIGKILLed but its OpenCode child survives. guard_liveness alone says
        # 'not running'; the child scan must keep the entry. The /proc here is a fake, so no host process matters.
        identity = self.seed('alpha')  # the session id is ses_alpha
        self.request(identity)
        proc = self.fake_proc({4242: {'cmdline': ['/usr/bin/opencode', 'run', '--session', 'ses_alpha',
                                                  '--title', 'alpha cycle [guard:1-9]']}})
        lines = lc.process_legacy_request(self.state, proc)
        self.assertIsNotNone(self.marker('alpha'), 'a live OpenCode child keeps the marker')
        request, problem = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(problem)
        self.assertEqual([p['name'] for p in request['projects']], ['alpha'])
        # G3: the line names the cause: the local child's pid and the session id it carries.
        self.assertTrue(any('legacy retire kept for alpha: a local process (pid 4242) names its session id' in line
                            for line in lines), lines)

    def test_a_guard_and_child_that_are_both_gone_release_the_marker(self):
        # The counterpart: with no process naming the session, the same not-running guard releases the marker.
        identity = self.seed('alpha')
        self.request(identity)
        # The caller scans the real /proc unless told otherwise: the scan is pointed at a fake tree, so no host process
        # (and no host pid that happens to carry these ids) can keep the marker.
        proc = self.fake_proc({4242: {'cmdline': ['/usr/bin/unrelated', 'ses_other']}})
        lc.process_legacy_request(self.state, proc)
        self.assertIsNone(self.marker('alpha'))

    def test_an_id_inside_a_longer_argument_is_not_a_live_child(self):
        # G2: a substring of one argv element is not the session. A `bash -c` script that mentions the id is not it.
        proc = self.fake_proc({4242: {'cmdline': ['bash', '-c', 'echo ses_alpha; sleep 60']}})
        self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha', 'title': 'alpha cycle'}, proc),
                         ('not running', None))

    def test_an_exact_argv_element_is_live_and_so_is_the_title_of_a_fresh_start(self):
        proc = self.fake_proc({4242: {'cmdline': ['opencode', 'run', '--session', 'ses_alpha']},
                               4243: {'cmdline': ['opencode', 'run', '--title', 'alpha cycle [guard:1-9]']}})
        marker = {'session_id': 'ses_alpha', 'title': 'alpha cycle [guard:1-9]'}
        self.assertEqual(lifecycle_liveness._legacy_child_evidence(marker, proc), ('live', 4242))
        only_title = {'session_id': None, 'title': 'alpha cycle [guard:1-9]'}
        self.assertEqual(lifecycle_liveness._legacy_child_evidence(only_title, proc), ('live', 4243))

    def test_the_lowest_matching_pid_is_reported_whatever_the_listing_order(self):
        # os.listdir order is not guaranteed. The scan reads /proc in ascending pid order, so with the listing forced to
        # descending, the reported pid is still the lowest matching one, on every filesystem.
        match = {'cmdline': ['opencode', 'run', '--session', 'ses_alpha']}
        proc = self.fake_proc({4242: match, 4243: match, 4244: match})
        real_listdir = os.listdir

        def descending(path):
            return ['4244', '4243', '4242'] if Path(path) == proc else real_listdir(path)
        with mock.patch.object(os, 'listdir', descending):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('live', 4242))

    def test_the_lowest_pid_decides_between_live_and_unknown_whatever_the_listing_order(self):
        # Pid 4242 is ours and unreadable (unknown); pid 4243 is a live match. Ascending order decides on 4242.
        proc = self.fake_proc({4242: {'cmdline': []}, 4243: {'cmdline': ['opencode', 'run', '--session', 'ses_alpha']}})
        real_read = Path.read_bytes
        real_listdir = os.listdir

        def read(path):
            if path.parent.name == '4242':
                raise PermissionError(13, 'Permission denied')
            return real_read(path)

        def descending(path):
            return ['4243', '4242'] if Path(path) == proc else real_listdir(path)
        with mock.patch.object(Path, 'read_bytes', read), \
             mock.patch.object(lifecycle_liveness, '_proc_owner', lambda entry: os.getuid()), \
             mock.patch.object(os, 'listdir', descending):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('unknown', 4242))

    def test_a_scan_that_cannot_run_names_that_in_the_kept_line(self):
        # G3: with no pid to name (the /proc root is missing), the kept line says the scan could not run, not 'pid None'.
        marker = {'pid': 4242, 'session_id': 'ses_alpha', 'title': 'alpha cycle'}
        missing = self.proc / 'absent'
        self.assertEqual(lifecycle_liveness._legacy_child_evidence(marker, missing), ('unknown', None))
        cause = lifecycle_liveness._child_cause(marker, 'unknown', None, missing)
        self.assertIn('the local process scan could not run', cause)
        self.assertNotIn('None', cause)
        self.assertIn('its guard pid 4242 is not running', cause)

    def test_a_process_that_exited_during_the_scan_is_skipped(self):
        # ESRCH: the entry is listed, then the process exits before its cmdline is read.
        proc = self.fake_proc({4242: {'cmdline': ['sleep', '1']}})
        real_read = Path.read_bytes

        def read(path):
            if path.parent.name == '4242':
                raise ProcessLookupError(3, 'No such process')
            return real_read(path)
        with mock.patch.object(Path, 'read_bytes', read):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('not running', None))

    def test_an_unreadable_process_of_another_uid_is_skipped(self):
        # hidepid=1: /proc/<pid>/cmdline is unreadable, and the entry belongs to another uid. It is not our child.
        proc = self.fake_proc({4242: {'cmdline': []}})
        real_read = Path.read_bytes
        other = os.getuid() + 1

        def read(path):
            if path.parent.name == '4242':
                raise PermissionError(13, 'Permission denied')
            return real_read(path)
        with mock.patch.object(Path, 'read_bytes', read), \
             mock.patch.object(lifecycle_liveness, '_proc_owner', lambda entry: other):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('not running', None))

    def test_an_unreadable_process_of_our_own_uid_stays_unknown(self):
        proc = self.fake_proc({4242: {'cmdline': []}})
        real_read = Path.read_bytes

        def read(path):
            if path.parent.name == '4242':
                raise PermissionError(13, 'Permission denied')
            return real_read(path)
        with mock.patch.object(Path, 'read_bytes', read), \
             mock.patch.object(lifecycle_liveness, '_proc_owner', lambda entry: os.getuid()):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('unknown', 4242))

    def test_a_marker_with_no_guard_pid_says_so_in_the_kept_line(self):
        # N4: a marker with no recorded guard pid is 'unknown' (kept), but the line must name the cause, not 'pid None'.
        for marker in ({'session_id': 'ses_alpha', 'title': 'alpha cycle'},
                       {'session_id': 'ses_alpha', 'title': 'alpha cycle', 'pid': None},
                       {'session_id': 'ses_alpha', 'title': 'alpha cycle', 'pid': True}):
            with self.subTest(marker=marker):
                verdict = lc.guard_liveness(marker)
                self.assertEqual(verdict, 'unknown')  # the verdict is unchanged: the entry is kept
                cause = lifecycle_liveness._guard_cause(marker, verdict)
                self.assertIn('records no guard pid', cause)
                self.assertNotIn('None', cause)
                self.assertNotIn('True', cause)

    def test_an_owner_that_cannot_be_read_stays_unknown(self):
        proc = self.fake_proc({4242: {'cmdline': []}})
        real_read = Path.read_bytes

        def read(path):
            if path.parent.name == '4242':
                raise PermissionError(13, 'Permission denied')
            return real_read(path)
        with mock.patch.object(Path, 'read_bytes', read), \
             mock.patch.object(lifecycle_liveness, '_proc_owner', lambda entry: None):
            self.assertEqual(lifecycle_liveness._legacy_child_evidence({'session_id': 'ses_alpha'}, proc), ('unknown', 4242))

    def test_live_or_unknown_guard_keeps_the_marker_and_the_entry(self):
        identity = self.seed('alpha')
        self.request(identity)
        with mock.patch.object(lifecycle_liveness, 'guard_liveness', return_value='unknown'):
            lines = lc.process_legacy_request(self.state, self.proc)
        self.assertIsNotNone(self.marker('alpha'))
        request, problem = lifecycle_legacy.read_legacy_request(self.target)
        self.assertIsNone(problem)
        self.assertEqual([p['name'] for p in request['projects']], ['alpha'])  # kept for a later start
        # G3: an unknown guard names its guard pid (the marker's pid), so the operator can find it.
        self.assertTrue(any('legacy retire kept for alpha: its guard pid 99999999 cannot be checked' in line
                            for line in lines), lines)

    def test_processing_is_idempotent(self):
        identity = self.seed('alpha')
        self.request(identity)
        lc.process_legacy_request(self.state, self.proc)
        self.assertEqual(lc.process_legacy_request(self.state, self.proc), [])  # no request left: nothing happens again
        self.assertIsNone(self.marker('alpha'))

    def test_no_request_is_a_no_op(self):
        self.seed('alpha')
        self.assertEqual(lc.process_legacy_request(self.state, self.proc), [])
        self.assertIsNotNone(self.marker('alpha'))


def temp_checkout(test, name):
    path = Path(tempfile.mkdtemp(prefix=f'checkout-{name}-'))
    test.addCleanup(shutil.rmtree, path, True)
    return path


if __name__ == '__main__':
    unittest.main()
