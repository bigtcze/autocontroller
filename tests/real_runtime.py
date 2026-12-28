"""Shared helpers for the real OpenCode E2E suite (tests/test_real_runtime_e2e.py).

Runs the REAL pinned OpenCode through the production launcher (`managed_runtime.py`) against the
deterministic local fixture (tests/llm_fixture.py). Only the model is simulated. Every subprocess has
a timeout, and the runtime processes get proxies that point at a closed port so any external fetch fails.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(ROOT))

import managed_runtime as mr  # noqa: E402
from llm_fixture import LLMFixture, provider_config  # noqa: E402

LAUNCHER = ROOT / 'managed_runtime.py'
STORAGE_MODULES = tuple(sorted(p.name for p in ROOT.glob('storage*.py')))  # storage.py and the parts it imports
WRAPPER = TESTS / 'e2e_real_wrapper.py'
FIX_COMMAND = ('python3 managed_runtime.py runtime fetch --out DIR && '
               'python3 managed_runtime.py runtime install --archives DIR')
TIMEOUT = 60
SERVE_READY_TIMEOUT = 60
POISON_MARKERS = ('POISON-PLUGIN', 'POISON-CLAUDE', 'POISON-SKILL')
EXPECTED_FIXTURE_PATHS = frozenset({'/v1/chat/completions', '/v1/models'})
PROXY_URL = 'http://127.0.0.1:9'


def real_runtime_status():
    """(available, reason). Available means the pinned OpenCode, Engram and ast-grep packages verify."""
    try:
        mr.binary('opencode', ROOT, verify=True)
        mr.binary('engram', ROOT, verify=True)
        mr.binary('ast-grep', ROOT, verify=True)
    except mr.ManagedRuntimeError as exc:
        return False, str(exc)
    return True, ''


def require_real_runtime(test):
    """Fail, never skip, when the pinned packages are missing or do not match runtime.lock.json."""
    ok, reason = real_runtime_status()
    if not ok:
        test.fail(f'pinned OpenCode/Engram/ast-grep runtime is not installed or does not verify ({reason}). '
                  f'Fix with: {FIX_COMMAND}')


def offline_env(base: dict) -> dict:
    """Environment for the runtime and client processes: no ambient controller state, no network path."""
    env = {k: v for k, v in base.items() if not k.startswith(('OPENCODE', 'AUTOCONTROLLER', 'AUTONOMY'))}
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'ALL_PROXY'):
        env[name] = PROXY_URL
    env['NO_PROXY'] = env['no_proxy'] = '127.0.0.1,localhost'
    # Shell tool commands commit in the repo: give them a fixed identity and no user/global git config.
    env.update({'GIT_AUTHOR_NAME': 'e2e', 'GIT_AUTHOR_EMAIL': 'e2e@example.invalid',
                'GIT_COMMITTER_NAME': 'e2e', 'GIT_COMMITTER_EMAIL': 'e2e@example.invalid',
                'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})
    return env


def git(args, cwd, *, check=True):
    env = {**os.environ, 'GIT_AUTHOR_NAME': 'e2e', 'GIT_AUTHOR_EMAIL': 'e2e@example.invalid',
           'GIT_COMMITTER_NAME': 'e2e', 'GIT_COMMITTER_EMAIL': 'e2e@example.invalid',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True, timeout=TIMEOUT,
                          check=check, env=env)


def base_dir() -> Path:
    """/tmp/opencode when writable (pre-approved), else the platform temporary directory."""
    preferred = Path('/tmp/opencode')
    if preferred.is_dir() and os.access(preferred, os.W_OK | os.X_OK):
        return Path(tempfile.mkdtemp(prefix='real-e2e-', dir=preferred))
    return Path(tempfile.mkdtemp(prefix='real-e2e-'))


class RealRuntime:
    """One isolated run: temp repo, poisoned personal HOME, managed state, fixture and a live `runtime serve`."""

    def __init__(self, test, *, default_state=False):
        """default_state=True runs `runtime serve` from a temporary install root WITHOUT AUTOCONTROLLER_RUNTIME_STATE,
        so the state lands at the default <root>/state/runtime. The install root holds symlinks to the
        checkout's launcher, shell, lock and pinned packages; the checkout's own state dir is never used."""
        self.test = test
        self.base = base_dir()
        test.addCleanup(shutil.rmtree, self.base, True)
        self.repo = self.base / 'repo'
        self.home = self.base / 'personal-home'
        self.env = offline_env(os.environ)
        self.env['HOME'] = str(self.home)
        self.env['XDG_CONFIG_HOME'] = str(self.home / '.config')
        self.install_root = ROOT
        if default_state:
            self.install_root = self.base / 'install'
            self.install_root.mkdir(mode=0o700)
            # The launcher and shell are COPIED: managed_runtime resolves ROOT from its own real path, so a symlink
            # would send the state dir back into the checkout. The lock and pinned packages are symlinked (read-only).
            for name in ('managed_runtime.py', 'managed-runtime-shell'):
                shutil.copy2(ROOT / name, self.install_root / name)
            # managed_env imports these lazily (native_agents, storage for the roles; opencode_probe and release_policy
            # for the controller agents, and their imports); a serve from the temp install root needs the closure, copied.
            for name in ('native_agents.py', *STORAGE_MODULES, 'task_tools.py', 'ast_grep_tools.py', 'opencode_probe.py',
                         'release_policy.py', 'ai_quota.py', 'github_api.py'):
                shutil.copy2(ROOT / name, self.install_root / name)
            for name in ('runtime.lock.json', 'runtime', 'licenses'):
                (self.install_root / name).symlink_to(ROOT / name)
            # The controller plugin (issue #314) is loaded by its exact path under the install root: copied, as it is
            # a directory the server must read as a plain local plugin.
            shutil.copytree(ROOT / 'opencode-plugin', self.install_root / 'opencode-plugin')
            self.state = self.install_root / 'state' / 'runtime'
        else:
            self.env['AUTOCONTROLLER_RUNTIME_STATE'] = str(self.base / 'state')
            self.state = self.base / 'state'
        self.launcher_path = self.install_root / 'managed_runtime.py'
        self._make_repo()
        self._poison_home()
        self.fixture = LLMFixture()
        self.fixture.__enter__()
        test.addCleanup(self.fixture.__exit__, None, None, None)
        self.state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state.mkdir(mode=0o700)
        (self.state / 'config').mkdir(mode=0o700)
        (self.state / 'config' / 'opencode.json').write_text(
            json.dumps(provider_config(self.fixture.base_url)), encoding='utf-8')
        self.server = None
        self.serve_log = None
        self.server_info = None

    def _make_repo(self):
        self.repo.mkdir(mode=0o700)
        git(['init', '-q', '-b', 'main'], self.repo)
        (self.repo / 'AGENTS.md').write_text('PROJECT-MARKER-AGENTS\n', encoding='utf-8')
        (self.repo / 'README.md').write_text('seed\n', encoding='utf-8')
        git(['add', '.'], self.repo)
        git(['commit', '-qm', 'seed'], self.repo)

    def _poison_home(self):
        files = {
            '.config/opencode/opencode.json': '{"plugin": ["POISON-PLUGIN"], "instructions": ["POISON-PLUGIN.md"]}\n',
            '.claude/CLAUDE.md': 'POISON-CLAUDE\n',
            '.agents/skills/poison/SKILL.md': '---\nname: poison\n---\nPOISON-SKILL\n',
        }
        for rel, text in files.items():
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')

    def personal_home_snapshot(self) -> dict:
        """Relative path -> bytes for every file in the personal HOME (detects any write into it)."""
        return {str(p.relative_to(self.home)): p.read_bytes()
                for p in sorted(self.home.rglob('*')) if p.is_file()}

    def set_roles(self, rows):
        """Create the controller DB (temp, under this run's base) with role rows {role: (model, variant)}.

        AUTOCONTROLLER_DB points the managed runtime at it; `runtime serve` reads it once at start.
        """
        import storage
        db = self.base / 'controller.db'
        storage.create_database(db, origin='fresh')
        store = storage.Store(db)
        try:
            with store.write() as tx:
                for role, (model, variant) in rows.items():
                    tx.set_role_model(role, model, variant)
        finally:
            store.close()
        self.env['AUTOCONTROLLER_DB'] = str(db)

    def start(self):
        # The launcher's output goes to a file, never an unread pipe: a full pipe would block the server.
        self.serve_log = open(self.base / 'serve.log', 'wb')
        self.server = subprocess.Popen([sys.executable, str(self.launcher_path), 'runtime', 'serve'],
                                       cwd=str(self.install_root),
                                       env=self.env, stdin=subprocess.DEVNULL,
                                       stdout=self.serve_log, stderr=subprocess.STDOUT)
        self.test.addCleanup(self._assert_clean_stop)
        deadline = time.monotonic() + SERVE_READY_TIMEOUT
        record = self.state / 'server.json'
        while time.monotonic() < deadline and not record.exists():
            if self.server.poll() is not None:
                raise AssertionError('runtime serve exited early: '
                                     + (self.base / 'serve.log').read_text(errors='replace'))
            time.sleep(0.1)
        if not record.exists():
            raise AssertionError('runtime serve did not write server.json')
        self.server_info = json.loads(record.read_text(encoding='utf-8'))
        return self.server_info

    def stop(self):
        """SIGTERM the launcher and return its exit code (None when it never started). Closes the log."""
        try:
            if self.server is None:
                return None
            if self.server.poll() is None:
                self.server.send_signal(signal.SIGTERM)
                try:
                    self.server.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    self.server.kill()
                    self.server.wait()
            return self.server.returncode
        finally:
            if self.serve_log is not None:
                self.serve_log.close()

    def _assert_clean_stop(self):
        if self.server is None:
            return
        code = self.stop()
        self.test.assertEqual(code, 0, 'runtime serve must exit 0 after SIGTERM')

    def secret(self) -> str:
        return (self.state / 'secret').read_text(encoding='utf-8').strip()

    def launcher(self, *args, cwd=None, timeout=TIMEOUT, extra_env=None):
        env = {**self.env, **(extra_env or {})}
        return subprocess.run([sys.executable, str(self.launcher_path), *args], cwd=str(cwd or self.repo), env=env,
                              capture_output=True, text=True, timeout=timeout)

    def run_json(self, prompt, *, title='e2e', session=None):
        args = ['run', '--format', 'json', '--title', title]
        if session:
            args += ['--session', session]
        result = self.launcher(*args, prompt)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
        return result, events

    def api(self, method, path, *, timeout=TIMEOUT):
        return self.launcher('api', method, path, timeout=timeout)

    def api_json(self, method, path):
        result = self.api(method, path)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    def wrapper_env(self):
        """The environment of a guarded run: this run's project, controller DB and quota state."""
        return {**self.env,
                'AUTONOMY_PROJECT_ROOT': str(self.repo), 'AUTONOMY_PROJECT_NAME': 'alpha',
                'AUTONOMY_OPENCODE': str(LAUNCHER),
                'AUTONOMY_CONTROLLER_DB': str(self.base / 'controller.db'),
                'AUTONOMY_QUOTA_STATE': str(self.base / 'controller.db')}

    def wrapper(self, title='e2e', prompt='do it', timeout=TIMEOUT * 2):
        """The REAL safe wrapper through the launcher-shaped entry point (tests/e2e_real_wrapper.py)."""
        argv = [sys.executable, str(WRAPPER), 'run', '--auto', '--title', title, prompt]
        return subprocess.run(argv, cwd=str(self.repo), env=self.wrapper_env(), capture_output=True, text=True,
                              timeout=timeout)

    def assert_fixture_paths_only(self, test):
        paths = {r['path'] for r in self.fixture.requests}
        test.assertTrue(paths <= EXPECTED_FIXTURE_PATHS, f'unexpected fixture paths: {sorted(paths - EXPECTED_FIXTURE_PATHS)}')
