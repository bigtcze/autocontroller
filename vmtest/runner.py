"""Generic scenario runner: named steps, recorded outcomes, report.json.

Semantics:
- Steps run in order. The first failing step stops all later steps except
  collection steps (they are recorded as `skipped`).
- Steps flagged `collect=True` always run, even after a failure.
- Every step's name, status, duration and detail is recorded.
"""
from __future__ import annotations

import json
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# What each scenario actually exercises. The report names the list of the scenario that ran (Report.scenario).
INTEGRATION_BY_SCENARIO = {}

INTEGRATION = {
    'real': [
        'APT distribution packages (git, python3, sudo, systemd user manager)',
        'GitHub CLI from the vendor APT repository (cli.github.com)',
        'mise from its vendor APT repository (mise.jdx.dev) enabled via extrepo',
        'systemd user manager with lingering, logout and reboot',
        'Engram from the pinned runtime bundle (runtime.lock.json, SHA256 verified; installed by managed_runtime)',
        'OpenCode from the pinned runtime bundle, run by autocontroller-runtime.service; no provider, no model session',
        'ast-grep from the pinned runtime bundle (runtime.lock.json, SHA256 verified; installed by managed_runtime)',
        'AutoController v2.0.0 installed from the packaged release archive built at the checked-out commit (SHA-256 checked in the guest)',
        'AutoController update to v2.0.1 and rollback to v2.0.0 driven through the web API inside the guest',
    ],
    'stand_in': [
        'GitHub CLI for controller runtime: deterministic fake, no GitHub API calls; it serves a read-only release fixture of the candidate archives (example-owner/autocontroller) and refuses everything else',
        'Update source: the fixture repository named by config.json update_repository; the real repository is not contacted',
        'GitHub authentication and onboarding against live GitHub: not exercised',
    ],
}

INTEGRATION_BY_SCENARIO['fresh'] = INTEGRATION

INTEGRATION_BY_SCENARIO['upgrade'] = {
    'real': [
        'APT distribution packages (git, python3, python3-venv, sudo, systemd user manager); python3-venv is the documented V1.1->V2 prerequisite (docs/MIGRATION.md)',
        'v1.1.1 release archive (the published baseline, SHA-256 checked in the guest) installed by its own install.sh, with the existing configuration kept',
        'v2.0.0 release archive built at the checked-out commit (SHA-256 checked in the guest), installed by onboarding.py update from the extracted candidate directory',
        'v1.1.1 memory.py grant and record CLI used to seed one observation into the real Engram socket of the v1.1.1 controller',
        'Engram v3.7.2 generation pre-seeded through the v1.1.1 memory.py install path; the generation is pinned by BASELINE_ENGRAM and SHA256 verified, and the first v1.1.1 start does not look up or install Engram',
        'OpenCode and ast-grep from the pinned V2 runtime bundle, run by autocontroller-runtime.service after the update; no provider, no model session',
        'systemd user manager with lingering, reboot, and rollback to v1.1.1 with --restore-state',
    ],
    'stand_in': [
        'GitHub CLI for the controller runtime and for the update: the same deterministic fake as fresh (vmtest/guest/gh), serving the candidate archives as a read-only release fixture (example-owner/autocontroller) and refusing everything else',
        'OpenCode stand-in at ~/.opencode/bin/opencode, byte-identical to the v1.1.1 stand-in: v1.1.1 install.sh requires opencode on PATH; the real binary is the pinned V2 runtime bundle',
        'Engram v3.7.2 generation pre-seeded (not a live lookup): v1.1.1 always looks up the latest Engram, so its result depends on the day; the pinned generation keeps the run deterministic',
        'Update source: the fixture repository named by config.json update_repository; the real repository is not contacted',
        'GitHub authentication and onboarding against live GitHub: not exercised',
        'Personal OMO config (one preset with two roles, one of them with a variant) written by the harness in the accepted format, so the V2 role import has something to read; no provider or model is called',
    ],
}


class ScenarioAbort(Exception):
    """Raised by a step that cannot continue; recorded as a failure."""


@dataclass
class Step:
    name: str
    func: Callable[['Context'], str | None]
    collect: bool = False  # runs even after an earlier failure


@dataclass
class StepResult:
    name: str
    status: str  # passed | failed | skipped
    duration: float = 0.0
    detail: str = ''


@dataclass
class Context:
    distro: str
    repo_root: Path
    artifacts: Path
    ssh: object = None       # vmtest.ssh.GuestSsh, set by harness.py
    guest: object = None     # vmtest.vm.Guest, set by harness.py
    data: dict = field(default_factory=dict)


@dataclass
class Report:
    distro: str
    scenario: str = 'fresh'           # scenario name from harness.SCENARIOS (fresh or upgrade)
    accel: str | None = None          # resolved accelerator: kvm or tcg
    qemu_version: str | None = None   # first line of `qemu-system-x86_64 --version`
    results: list[StepResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            'distro': self.distro,
            'scenario': self.scenario,
            'accel': self.accel,
            'qemu_version': self.qemu_version,
            'integration': INTEGRATION_BY_SCENARIO[self.scenario],
            'overall': 'passed' if self.results and all(r.status == 'passed' for r in self.results) else 'failed',
            'steps': [r.__dict__ for r in self.results],
        }

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + '\n', encoding='utf-8')
        tmp.replace(path)


def execute(steps: list[Step], ctx: Context, report: Report, report_path: Path) -> bool:
    """Run steps; return True only if every step passed. Writes report.json after each step."""
    failed = False
    for step in steps:
        if failed and not step.collect:
            report.results.append(StepResult(step.name, 'skipped', 0.0, 'earlier step failed'))
            report.write(report_path)
            continue
        started = time.monotonic()
        try:
            detail = step.func(ctx) or ''
            status = 'passed'
        except Exception as exc:  # a step failure never aborts collection
            status = 'failed'
            detail = f'{type(exc).__name__}: {exc}'
            (ctx.artifacts / 'failures').mkdir(parents=True, exist_ok=True)
            (ctx.artifacts / 'failures' / f'{len(report.results):02d}-{_slug(step.name)}.txt').write_text(
                detail + '\n\n' + traceback.format_exc(), encoding='utf-8')
        report.results.append(StepResult(step.name, status, round(time.monotonic() - started, 2), detail[:2000]))
        report.write(report_path)
        if status == 'failed':
            failed = True
    return not failed and all(r.status == 'passed' for r in report.results)


def _slug(name: str) -> str:
    return ''.join(c if c.isalnum() else '-' for c in name.lower()).strip('-')[:60]
