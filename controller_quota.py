"""Shared AI availability: the quota tick, the production gate and the effective release model identity."""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import threading

import ai_quota
import managed_runtime
import storage
from opencode_probe import ProbeAdapter
import controller_base
import controller_config

# Statuses after which a due submission waits for the normal cadence instead of ticking early. A submission that stays
# due while the native reconcile is active, uncertain, draining or unavailable would otherwise reconcile every loop pass.
QUOTA_NO_EARLY_TICK = frozenset({"active","uncertain","draining","terminal-uncertain","stale","state unavailable"})


def shared_quota_step(quota, probe_adapter, *, next_check: float, now: float, allow_mutation,
                      previous_status: str | None) -> tuple[float, str | None]:
    """One shared AI availability tick of the main loop. Returns (next check time, status), status None when no tick ran.

    The poll cadence always ticks. Between cadence times a tick runs early only when a probe submission is due and the
    previous tick's status is not in QUOTA_NO_EARLY_TICK, so the first probe is not delayed by the cadence. Any state
    error is reported as "state unavailable" and never escapes: the gate stays fail-closed in every admission path.
    """
    try:
        cadence_due = now >= next_check
        if not cadence_due and (previous_status in QUOTA_NO_EARLY_TICK or not quota.submission_due()):
            return next_check, None
        return now+controller_base.QUOTA_POLL_SECONDS, quota.tick(probe_adapter,allow_mutation=allow_mutation)
    except (OSError,ValueError,controller_base.ControllerError,storage.StorageError,sqlite3.Error):
        return now+controller_base.QUOTA_POLL_SECONDS, "state unavailable"


def quota_coordinator(state_home: Path, lock: threading.Lock,
                      legacy_model_resolver=None, release_model_resolver=None) -> ai_quota.QuotaCoordinator:
    return ai_quota.QuotaCoordinator(state_home/storage.DB_NAME,lock,
                                     legacy_model_resolver=legacy_model_resolver,
                                     release_model_resolver=release_model_resolver)


def _sanitized_error_type(error_type) -> str:
    """A native error type that is safe to print (bounded identifier characters), else "unrecognized"."""
    return error_type if isinstance(error_type,str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}",error_type) else "unrecognized"


def _split_model_ref(value) -> tuple[str,str] | None:
    """provider/model as (provider, model) split at the first slash, or None when either part is empty."""
    if not isinstance(value,str):
        return None
    provider_id,_,model_id=value.partition("/")
    return (provider_id,model_id) if provider_id and model_id else None


def release_decision_ref(state_home: Path, config: dict) -> str | None:
    """The provider/model every release AI call runs on, or None when no usable model exists (#127).

    release_decision_model when the operator set it; otherwise the orchestrator role's model in controller.db;
    otherwise the managed config's default model. Read at call time. Fails closed: an unreadable database or
    managed config gives None, never a guess. ReleaseDecision.decision_model_ref and the release quota resolvers
    both use this one rule, so the model a release call passes is the model its quota block clears through.
    """
    configured = config.get("release_decision_model")
    if configured:
        return str(configured) if _split_model_ref(str(configured)) else None
    try:
        # The checked reader: None when the database is missing, unreadable or still schema 1. Those stay blocked
        # even when a managed default exists, because the orchestrator row cannot be known.
        rows = storage.read_role_models_checked(Path(state_home) / storage.DB_NAME)
        if rows is None:
            return None
        role = rows.get("orchestrator") or {}
        if _split_model_ref(role.get("model")):
            return str(role["model"])
        _raw, managed = managed_runtime.read_managed_config(Path(state_home).parent)
    except (managed_runtime.ManagedRuntimeError, storage.StorageError, OSError, ValueError, TypeError):
        return None
    default = managed.get("model")
    return str(default) if _split_model_ref(default) else None


def _release_model_identity(state_home: Path, config: dict) -> tuple[str,str,str] | None:
    """The effective release model as the quota identity (provider, model, variant), or None to stay blocked.

    The variant is the default: a release call never names one (release_decision_model forbids variants).
    """
    ref = release_decision_ref(state_home, config)
    parts = _split_model_ref(ref)
    return (parts[0], parts[1], ai_quota.DEFAULT_VARIANT) if parts else None


def _release_model_resolver(state_home: Path, config: dict):
    """A release-only resolver read at resolution time (not captured at startup). Never resolves a paid agent."""
    def resolve():
        return _release_model_identity(state_home, config)
    return resolve


def quota_gate(state_home: Path, config: dict, workers: list, lock: threading.Lock):
    """Production shared quota gate and its native probe adapter.

    A legacy block without owned evidence is attributed only to the model the paid
    agent resolves to in OpenCode (read-only, see ProbeAdapter.paid_agent_model).
    Unreadable or ambiguous identity resolves to None, which keeps the block.
    """
    # Only enabled projects (``workers``) are route roots. An evidence slot whose project is not
    # enabled has no root, so the probe refuses to clear it until that project is enabled again.
    project_sources={f"project:{p['name']}":Path(p["directory"]).expanduser()
                     for p in workers if p.get("directory") and p.get("name")}
    probe_adapter=ProbeAdapter(controller_config.resolve_opencode(config),state_home,[Path(p["directory"]).expanduser()
                                for p in workers if p.get("directory")],
                               project_sources=project_sources)
    paid_agent=config.get("agent","orchestrator")
    paid_directories=[Path(p["directory"]).expanduser() for p in workers if p.get("directory")]
    # Release-decision identities resolve only from the effective release model (release_decision_ref), never the paid agent.
    quota=quota_coordinator(state_home,lock,
                            legacy_model_resolver=lambda: probe_adapter.paid_agent_model(
                                paid_agent,paid_directories),
                            release_model_resolver=_release_model_resolver(state_home,config))
    probe_adapter.route_scope=quota.evidence_sources
    return quota,probe_adapter
