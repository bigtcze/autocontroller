"""Shared AI availability: the quota tick, the production gate and the effective release model identity."""
from __future__ import annotations

from pathlib import Path
import hashlib
import re
import sqlite3
import threading

import agent_roles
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
                      legacy_model_resolver=None, release_model_resolver=None,
                      required_models_resolver=None) -> ai_quota.QuotaCoordinator:
    return ai_quota.QuotaCoordinator(state_home/storage.DB_NAME,lock,
                                     legacy_model_resolver=legacy_model_resolver,
                                     release_model_resolver=release_model_resolver,
                                     required_models_resolver=required_models_resolver)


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
    default = agent_roles.normalise_default_model(managed.get("model"))
    return default if _split_model_ref(default) else None


def _release_model_identity(state_home: Path, config: dict) -> tuple[str,str,str] | None:
    """The effective release model as the quota identity (provider, model, variant), or None to stay blocked.

    The ref is parsed by _exact_ref, as OpenCode splits `run --model`: a managed default `provider/model#variant` runs
    that variant, so its identity carries the variant. Without `#` the variant is the default. release_decision_model
    forbids a variant, and an orchestrator row's variant is not passed by the call, so both stay default.
    """
    return _exact_ref(release_decision_ref(state_home, config))


def _release_model_resolver(state_home: Path, config: dict):
    """A release-only resolver read at resolution time (not captured at startup). Never resolves a paid agent."""
    def resolve():
        return _release_model_identity(state_home, config)
    return resolve


def _exact_ref(value) -> ai_quota.Model | None:
    """A "provider/model[#variant]" ref as its exact quota identity (absent variant means default), or None."""
    if not isinstance(value, str):
        return None
    base, sep, variant = value.partition("#")
    parts = _split_model_ref(base)
    if parts is None or (sep and not variant.strip()):
        return None
    return (parts[0], parts[1], variant if sep else ai_quota.DEFAULT_VARIANT)


def _config_identities(ref, variant=None) -> set[ai_quota.Model] | None:
    """Identities one managed config model names: its exact triple and the default variant of the same model.

    Including the default variant is deliberate: retiring less is the safe direction. A separate `variant` key adds its
    own identity. None when the ref or the variant is malformed.
    """
    exact = _exact_ref(ref)
    if exact is None:
        return None
    models = {exact, (exact[0], exact[1], ai_quota.DEFAULT_VARIANT)}
    if variant is not None:
        if not isinstance(variant, str) or not variant.strip():
            return None
        models.add((exact[0], exact[1], variant))
    return models


def _role_identities(rows: dict) -> tuple[set[ai_quota.Model], set[str]] | None:
    """(identities, roles with a model) of the role rows; None when a row names a malformed model or variant."""
    models: set[ai_quota.Model] = set()
    configured: set[str] = set()
    for role, row in rows.items():
        model = row.get("model") if isinstance(row, dict) else None
        if model is None:
            continue
        parts = _split_model_ref(model)
        variant = row.get("variant")
        if parts is None or (variant is not None and (not isinstance(variant, str) or not variant.strip())):
            return None
        models.add((parts[0], parts[1], variant or ai_quota.DEFAULT_VARIANT))
        configured.add(role)
    return models, configured


def _managed_identities(managed: dict) -> tuple[set[ai_quota.Model], set[str]] | None:
    """(identities, agents with a model) of the managed config: its default model and every agent entry.

    Both the `agent` and `agents` tables are read. A non-object table or entry, or a malformed model, is None.
    """
    models: set[ai_quota.Model] = set()
    agents: set[str] = set()
    default = agent_roles.normalise_default_model(managed.get("model"))
    if default is not None:
        identities = _config_identities(default)
        if identities is None:
            return None
        models |= identities
    for key in ("agent", "agents"):
        table = managed.get(key)
        if table is None:
            continue
        if not isinstance(table, dict):
            return None
        for name, entry in table.items():
            if not isinstance(entry, dict):
                return None
            if entry.get("model") is None:
                continue
            identities = _config_identities(entry["model"], entry.get("variant"))
            if identities is None:
                return None
            models |= identities
            agents.add(name)
    return models, agents


def _applied(state_home: Path, rows: dict) -> bool:
    """True only when the live managed runtime serves these role rows and its providers are not pending.

    The managed config's providers digest covers its default model and agent entries (everything but `mcp`), so a
    pending provider change also means the served model configuration is not yet the one on disk.
    """
    install = state_home.parent
    try:
        record = managed_runtime.live_server_record(install)
    except managed_runtime.ManagedRuntimeError:
        return False
    if managed_runtime.served_roles_digest(install, rows) != record.get("roles_sha256"):
        return False
    providers_loaded = managed_runtime.read_json_object(install / "state" / managed_runtime.PROVIDERS_LOADED)
    return managed_runtime.pending_providers(managed_runtime.providers_digest(install), record,
                                             providers_loaded) is False


def _unreleased_executions(state_home: Path) -> list[tuple[str | None, str | None]]:
    """(session_id, stored model) of every unreleased execution of every project not removed (disabled included)."""
    store = storage.Store(state_home / storage.DB_NAME, readonly=True)
    try:
        return store.unreleased_executions()
    finally:
        store.close()


def _config_file_is_loaded(config_path: Path, loaded_sha256: str | None) -> bool:
    """True only when config.json on disk is byte-identical to the file the controller loaded (its sha256).

    The loaded config (agent, projects, release model) is the one the controller runs with. A file edited since then
    is a configuration not yet applied, so nothing is retired until a restart loads it.
    """
    if loaded_sha256 is None or config_path.is_symlink() or not config_path.is_file():
        return False
    try:
        return hashlib.sha256(config_path.read_bytes()).hexdigest() == loaded_sha256
    except OSError:
        return False


def required_models(state_home: Path, config: dict, adapter: ProbeAdapter, paid_agent: str,
                    paid_directories: list[Path], config_path: Path,
                    loaded_sha256: str | None) -> set[ai_quota.Model] | None:
    """The (provider, model, variant) triples the configuration and outstanding work still require (issue #306).

    The union of: the applied role rows and managed models, the paid agent's effective model, the release decision
    model, the stored marker model of every unreleased execution, and the models of the session trees still in flight.
    None ("unknown, retain everything") whenever any input is unreadable, malformed, incomplete or not yet applied,
    and whenever config.json on disk is not the file the controller loaded. A walk that reaches a cap or deadline is
    never a partial answer.
    """
    try:
        if not _config_file_is_loaded(config_path, loaded_sha256):
            return None
        rows = storage.read_role_models_checked(state_home / storage.DB_NAME)
        if rows is None or not _applied(state_home, rows):
            return None
        roles = _role_identities(rows)
        _managed_raw, managed = managed_runtime.read_managed_config(state_home.parent)
        managed_ids = _managed_identities(managed)
        if roles is None or managed_ids is None:
            return None
        required = roles[0] | managed_ids[0]
        configured_agents = roles[1] | managed_ids[1]
        paid = adapter.paid_agent_model(paid_agent, paid_directories)
        if paid is None:
            return None
        required.add(paid)
        identity = _release_model_identity(state_home, config)
        if identity is None:
            return None
        required.add(identity)
        roots: list[str] = []
        for session_id, stored in _unreleased_executions(state_home):
            if session_id is None:
                # A session-less execution cannot be excluded from the outstanding work.
                return None
            if stored is not None:
                marker = _exact_ref(stored)
                if marker is None:
                    return None
                required.add(marker)
            roots.append(session_id)
        if roots:
            required |= adapter.session_tree_models(roots, configured_agents,
                                                    agent_roles.normalise_default_model(managed.get("model")) is not None,
                                                    frozenset(required))
        return required
    except (managed_runtime.ManagedRuntimeError, storage.StorageError, sqlite3.Error, OSError, ValueError,
            TypeError, KeyError, RuntimeError):
        return None


def quota_gate(state_home: Path, config: dict, workers: list, lock: threading.Lock,
               config_path: Path | None = None, config_sha256: str | None = None):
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
                            release_model_resolver=_release_model_resolver(state_home,config),
                            required_models_resolver=lambda: required_models(
                                state_home,config,probe_adapter,paid_agent,paid_directories,
                                config_path or state_home.parent/"config.json", config_sha256))
    probe_adapter.route_scope=quota.evidence_sources
    return quota,probe_adapter
