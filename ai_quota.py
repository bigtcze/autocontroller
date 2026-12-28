"""Durable, single-coordinator state for serial OpenCode quota probes.

This module deliberately does not implement a scheduler, API client, or provider
policy. The controller's existing main loop calls :meth:`QuotaCoordinator.tick`
once per normal tick and supplies an idempotent, ownership-aware adapter.

Adapter contract (all methods are called without the quota lock held):

* ``ensure_session(model, session_id)`` looks up or idempotently creates only
  the explicitly owned native session with this deterministic ID.
* ``reconcile(model, session_id, turn_id)`` returns a mapping with ``state`` in
  ``absent``, ``active``, ``terminal``, ``uncertain``, or ``missing``. ``missing``
  means the adapter has conclusively verified that the owned session was
  deleted/lost; API errors and ambiguity are ``uncertain``. Terminal mappings
  include ``outcome`` (``succeeded``, ``quota``, ``other``, or ``interrupted``)
  and, for success, exact ``response_model``, ``response_provider``,
  ``response_variant`` and ``response_turn_id`` evidence for this turn.
* ``submit(model, session_id, turn_id)`` submits the fixed ``Reply OK.`` turn
  idempotently for the supplied identities. The caller must enforce drain/stop by passing
  ``allow_mutation=False``; observation remains allowed.

Legacy ``ai-cooldown.json`` records (``{until, failures, ...}``, no model) are
migrated to a ``legacy_blocked`` state. The block is never cleared by an elapsed
deadline. It is attributed to an explicit model in exactly two ways, and each
one makes that model's normal probe pending, so the block only ends after the
probe succeeds for that model:

* owned, structured quota evidence with a provider/model/variant is reported through
  ``report_failures(..., resolves_legacy=True)``;
* the injected ``legacy_model_resolver`` returns an explicit ``(provider_id,
  model_id, variant)`` triple. The controller passes the model its paid agent resolves to; a
  resolver that returns nothing, is malformed or raises leaves the block in place.

Quota and technical failures wait a capped, consecutive-failure backoff (see
:attr:`QuotaCoordinator.RETRY_DELAYS`). Each new attempt after a confirmed wait, after a
success that moves on, or on leaving idle uses a fresh native session ID and turn ID.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import weakref
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol

import storage

# Quota identity is OpenCode's model ref: (provider_id, model_id, variant). OpenCode maps an absent
# variant to "default", so the default variant is stored explicitly.
Model = tuple[str, str, str]
DEFAULT_VARIANT = "default"

QUOTA_ERROR_TYPES = frozenset({
    "provider.rate-limit", "provider.quota", "provider.free-limit",
    "provider.budget-limit", "provider.model-budget-limit", "provider.go-limit",
    "provider.chatgpt-limit", "provider.chatgpt-workspace-limit",
})


def variant_of(ref: Mapping) -> str | None:
    """The variant of an OpenCode model ref: absent means "default"; present but blank or non-string is None (malformed)."""
    if "variant" not in ref:
        return DEFAULT_VARIANT
    variant = ref["variant"]
    return variant if isinstance(variant, str) and variant.strip() else None


def ref_identity(ref: object) -> Model | None:
    """(provider_id, model_id, variant) of an OpenCode model ref, or None when absent or malformed."""
    if not isinstance(ref, Mapping):
        return None
    provider, model, variant = ref.get("providerID"), ref.get("id"), variant_of(ref)
    if not (isinstance(provider, str) and provider.strip() and isinstance(model, str) and model.strip()) or variant is None:
        return None
    return provider, model, variant


QUOTA_LOCK_NAME = "ai-quota.lock"
# Same logger as controller_base.LOG; this module does not import controller_base.
LOG = logging.getLogger("autonomous-dev")
# Fixed retirement reason; must match the schema 8 CHECK in storage_schema.py.
RETIRED_REASON = "required-models-excluded"
_LOG_TOKEN = re.compile(r"[A-Za-z0-9._/:-]{1,64}")


def _lock_path(db_path: Path) -> Path:
    """The cross-process admission flock, beside controller.db. Taken before any database transaction."""
    return Path(db_path).with_name(QUOTA_LOCK_NAME)


def _db_state(db_path: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Quota state read-only from controller.db, or None when the database is missing or unreadable.

    Callers fail closed on None. A database with empty quota tables is a valid open state.
    """
    try:
        with closing(storage.Store(db_path, readonly=True)) as store:
            return store.load_quota()
    except (storage.StorageError, sqlite3.Error, ValueError):
        return None


@contextmanager
def _file_lock(db_path: str | os.PathLike[str]) -> Iterator[None]:
    lock_path = _lock_path(Path(db_path))
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a", encoding="utf-8") as stream:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def paid_admission(db_path: str | os.PathLike[str], *, project_source: str | None = None,
                  attempt_id: str | None = None,
                  evidence: Mapping[str, Iterable[str] | None] | None = None) -> Iterator[bool]:
    """Yield whether a new paid CLI turn is allowed, under the shared lock.

    Optional project evidence is checked under this same lock before recovery.
    Callers must hold this context only through the CLI process spawn. A missing or
    unreadable controller.db fails closed; an existing database with empty quota
    tables is open. The lock is the same one used by :class:`QuotaCoordinator`.
    """
    with _file_lock(db_path):
        raw = _db_state(db_path)
        allowed = raw is not None and _state_allows_admission(raw)
        if allowed and project_source is not None:
            record = raw.get("sources", {}).get(project_source, {}) if isinstance(raw, dict) else {}
            rows = record.get("identities", {}) if isinstance(record, dict) else {}
            allowed = record.get("attempt") == attempt_id
            for identity, model in (evidence or {}).items():
                reported = rows.get(identity, "missing")
                if model is None:
                    allowed = allowed and reported != "missing"
                else:
                    allowed = allowed and reported == list(model)
        yield allowed


def project_attribution(db_path: str | os.PathLike[str], source_id: str, attempt_id: str,
                        identities: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Return the gate's explicit model attribution for this attempt's identities (read-only, locked)."""
    with _file_lock(db_path):
        raw = _db_state(db_path)
    if raw is None:
        return {}
    record = raw.get("sources", {}).get(source_id, {}) if isinstance(raw, dict) else {}
    if not isinstance(record, dict) or record.get("attempt") != attempt_id:
        return {}
    rows = record.get("identities", {})
    return {identity: tuple(rows[identity]) for identity in identities
            if isinstance(rows.get(identity), list) and len(rows[identity]) == 3
            and all(isinstance(part, str) and part for part in rows[identity])}


def _validate_state(raw: Any, *, legacy_ok: bool = True) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("quota state must be an object")
    if raw.get("schema") != 1:
        if legacy_ok:
            return {"schema": 1, "models": {}, "sources": {}, "unresolved": {},
                    "probe": None, "legacy_blocked": True, "legacy": raw}
        raise ValueError("unknown quota state schema")
    if (set(raw) - {"schema", "models", "sources", "unresolved", "probe",
                    "legacy_blocked", "legacy"}):
        raise ValueError("unknown quota state fields")
    models, sources = raw.get("models"), raw.get("sources")
    if not isinstance(models, dict) or not isinstance(sources, dict):
        raise ValueError("invalid quota state shape")
    unresolved = raw.get("unresolved", {})
    project_sources = {key: value for key, value in sources.items()
                       if isinstance(value, dict) and "attempt" in value}
    if (not isinstance(unresolved, dict) or
            any(not isinstance(identities, list) or
                any(not isinstance(identity, str) or not identity for identity in identities) or
                identities != sorted(set(identities))
                for identities in unresolved.values()) or
            any(not isinstance(value.get("identities"), dict) or
                any(not isinstance(identity, str) or not identity or
                    (model is not None and (not isinstance(model, list) or len(model) != 3 or
                     not all(isinstance(part, str) and part for part in model)))
                    for identity, model in value.get("identities", {}).items())
                for value in project_sources.values()) or
            any(not isinstance(value.get("malformed", []), list) or
                any(not isinstance(identity, str) or not identity for identity in value.get("malformed", []))
                for value in project_sources.values())):
        raise ValueError("invalid unresolved quota state")

    for key, record in models.items():
        _parse_model(key)
        if (not isinstance(record, dict) or set(record) - {"generation", "cleared", "pending_sources", "retired"} or
                type(record.get("generation")) is not int or
                type(record.get("cleared")) is not int):
            raise ValueError("invalid model quota record")
        if "retired" in record:
            retired = record["retired"]
            if (not isinstance(retired, dict) or set(retired) != {"generation", "reason", "at"} or
                    type(retired["generation"]) is not int or not 0 <= retired["generation"] <= record["generation"] or
                    retired["reason"] != RETIRED_REASON or type(retired["at"]) not in (int, float)):
                raise ValueError("invalid model retirement record")
        if "pending_sources" in record:
            pending_sources = record["pending_sources"]
            if (not isinstance(pending_sources, list) or
                    any(not isinstance(source, str) or not source for source in pending_sources) or
                    pending_sources != sorted(set(pending_sources))):
                raise ValueError("invalid pending quota source scope")
    probe = raw.get("probe")
    if probe is not None and (not isinstance(probe, dict) or
            not isinstance(probe.get("model"), list) or len(probe["model"]) != 3 or
            not isinstance(probe.get("session_id"), str) or not probe["session_id"] or
            not isinstance(probe.get("turn_id"), str) or not probe["turn_id"] or
            ("failures" in probe and (type(probe["failures"]) is not int or probe["failures"] < 0))):
        raise ValueError("invalid probe state shape")
    return raw


def _state_allows_admission(raw: Any) -> bool:
    try:
        state = _validate_state(raw, legacy_ok=False)
    except (TypeError, ValueError):
        return False
    return not _blocked_state(state)


def _pending(record: Any) -> bool:
    """The single pending rule: a generation newer than both the last probe success and any retirement."""
    if not isinstance(record, dict):
        return False
    retired = record.get("retired")
    retired_generation = int(retired.get("generation", 0)) if isinstance(retired, dict) else 0
    return int(record.get("generation", 0)) > max(int(record.get("cleared", 0)), retired_generation)


def validate_state(raw: Any, *, legacy_ok: bool = True) -> dict:
    """Public read-side validation of a shared quota record (raises ValueError when malformed)."""
    return _validate_state(raw, legacy_ok=legacy_ok)


def is_blocked(state: dict) -> bool:
    """Public form of the single gate rule for a validated quota record."""
    return _blocked_state(state)


def _blocked_state(state: dict) -> bool:
    """The single gate rule: any legacy block, unresolved or malformed identity, or pending generation.

    A malformed-variant identity is never attributed to a model and never cleared by a probe; it
    blocks until the source's current attempt is replaced by evidence that no longer contains it.
    """
    return bool(state.get("legacy_blocked") or state.get("unresolved") or any(
        source.get("malformed") or any(model is None for model in source.get("identities", {}).values())
        for source in state.get("sources", {}).values() if isinstance(source, dict)) or any(
        _pending(record) for record in state.get("models", {}).values()))


UNKNOWN_PENDING_SOURCE = "__unknown_scope__"


def _bump_generation(state: dict, model: Model, source_id: str | None = None,
                     *, unknown_scope: bool = False) -> dict:
    """Bump model quota and retain only the source scope responsible for pending evidence.

    The reserved unknown marker is kept alongside any known slots. A marker-only scope uses
    the all-enabled fallback; marker plus known slots is refused by the adapter if any known
    slot is unavailable, rather than losing that obligation during fallback.
    """
    if source_id is not None and not source_id.startswith(("project:", "release-decision:")):
        unknown_scope = True
        source_id = None
    key = _model_key(model)
    models = state.setdefault("models", {})
    record = models.setdefault(key, {"generation": 0, "cleared": 0, "pending_sources": []})
    pending = _pending(record)
    if pending and "pending_sources" not in record:
        # Pre-feature pending records have no trustworthy source scope; fail closed.
        record["pending_sources"] = [UNKNOWN_PENDING_SOURCE]
    elif not pending:
        record["pending_sources"] = []
    raw_sources = record["pending_sources"]
    sources = {UNKNOWN_PENDING_SOURCE} if raw_sources is None else set(raw_sources)
    if unknown_scope:
        sources.add(UNKNOWN_PENDING_SOURCE)
    elif source_id is not None:
        sources.add(source_id)
    record["pending_sources"] = sorted(sources)
    record["generation"] = int(record.get("generation", 0)) + 1
    return record


def _attribute_legacy(state: dict, snapshot: list[dict]) -> bool:
    """Clear a legacy block only when a row of this snapshot has a pending probe.

    The pending generation keeps admission closed until the normal single probe
    succeeds for that exact model. A row that was already probed does not qualify.
    """
    if not state.get("legacy_blocked"):
        return False
    models = state.get("models", {})
    if not any(_pending(models.get(_model_key(tuple(row["model"])))) for row in snapshot):
        return False
    state["legacy_blocked"] = False
    state.pop("legacy", None)
    return True


def _model_key(model: Model) -> str:
    if (not isinstance(model, (tuple, list)) or len(model) != 3 or
            not all(isinstance(part, str) and part.strip() for part in model)):
        raise ValueError("model must be an explicit (provider_id, model_id, variant) triple")
    return json.dumps(list(model), ensure_ascii=False, separators=(",", ":"))


def _log_model(model: Model) -> str:
    """A model identity safe to print: bounded identifier characters per part, else a fixed placeholder."""
    if all(_LOG_TOKEN.fullmatch(part) for part in model):
        return "/".join(model)
    return "unrecognized-model"


def _parse_model(key: str) -> Model:
    parsed = json.loads(key)
    if (not isinstance(parsed, list) or len(parsed) != 3 or
            not all(isinstance(part, str) and part.strip() for part in parsed)):
        raise ValueError("invalid serialized model identity")
    return parsed[0], parsed[1], parsed[2]


class QuotaAdapter(Protocol):
    """The per-tick adapter that ``QuotaCoordinator.tick`` drives (duck-typed; checked by mypy, not a base class)."""

    def reconcile(self, model: Model, session_id: str, turn_id: str) -> Any: ...
    def ensure_session(self, model: Model, session_id: str) -> Any: ...
    def preflight(self, model: Model, session_id: str, turn_id: str) -> Any: ...
    def submit(self, model: Model, session_id: str, turn_id: str) -> Any: ...


class QuotaCoordinator:
    """Persistent model quota reports plus one serialized native probe turn."""

    # Pacing after a submit/preflight exception (not a confirmed failure; never counted).
    RETRY_SECONDS = 60.0
    # Capped backoff for confirmed quota/technical failures, indexed by consecutive failures (the
    # last entry applies to every later failure). Counted once on entry to a wait phase; reset on success.
    RETRY_DELAYS = (60.0, 120.0, 240.0, 480.0, 600.0)

    def __init__(self, db_path: str | os.PathLike[str], lock: threading.Lock,
                 *, clock: Callable[[], float] = time.time,
                 session_id_factory: Callable[[], str] | None = None,
                 turn_id_factory: Callable[[], str] | None = None,
                 legacy_model_resolver: Callable[[], Model | None] | None = None,
                 release_model_resolver: Callable[[], Model | None] | None = None,
                 required_models_resolver: Callable[[], set[Model] | None] | None = None) -> None:
        self.path = Path(db_path)
        self.lock = lock
        # Opened on first use, so constructing a coordinator (for example in --check) never creates or opens the DB.
        self._store: storage.Store | None = None
        self._store_lock = threading.Lock()
        self.clock = clock
        self.session_id_factory = session_id_factory or (lambda: "ses_" + secrets.token_hex(16))
        self.turn_id_factory = turn_id_factory or (lambda: "msg_" + secrets.token_hex(16))
        self.legacy_model_resolver = legacy_model_resolver
        # Release-decision identities are attributed only from the decision agent's own model,
        # never from the paid orchestrator/project resolver above.
        self.release_model_resolver = release_model_resolver
        # The models the effective configuration still requires (issue #306). None retains every block.
        self.required_models_resolver = required_models_resolver

    @classmethod
    def _retry_delay(cls, failures: int) -> float:
        return cls.RETRY_DELAYS[min(max(int(failures), 1), len(cls.RETRY_DELAYS)) - 1]

    def _fresh_identities(self, current: dict) -> None:
        """Rotate both native identities for a brand-new probe attempt (never for uncertain or active turns)."""
        current["session_id"] = self.session_id_factory()
        current["turn_id"] = self.turn_id_factory()

    def _db(self) -> storage.Store:
        with self._store_lock:
            if self._store is None:
                self._store = storage.Store(self.path)
                # Close the connections when this coordinator is collected. The finalizer holds the store, not self.
                weakref.finalize(self, self._store.close)
            return self._store

    def close(self) -> None:
        """Close the controller.db connections now (shutdown and tests); a later use reopens them on demand."""
        with self._store_lock:
            store, self._store = self._store, None
        if store is not None:
            store.close()

    def _read(self) -> dict:
        # Callers hold the admission flock. A missing or incompatible database raises StorageError, never "open".
        # Empty quota tables are the valid open state (load_quota returns the schema-1 shape).
        return _validate_state(self._db().load_quota())

    @contextmanager
    def _rmw(self) -> Iterator[tuple[dict[str, Any], Callable[[], None]]]:
        """Yield ``(state, mark)`` for an in-place update; the state is saved only when ``mark()`` was called.

        The load and the save share one BEGIN IMMEDIATE transaction, so no other writer can interleave between
        them. A no-op path never calls ``mark()`` and writes nothing, as before. Callers hold the admission
        flock (taken before this transaction, the required lock order). The body must stay pure dict work:
        no subprocess, network, lifecycle wait or second store transaction.
        """
        with self._db().write() as tx:
            state = _validate_state(tx.load_quota())
            changed = []
            yield state, lambda: changed.append(True)
            if changed:
                tx.save_quota(state)

    @staticmethod
    def _normalize_reports(reports: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """Canonicalize latest terminal identities for one stable source slot."""
        normalized = {}
        for entry in reports:
            model = tuple(entry["model"])
            key = _model_key(model)
            terminal_id = str(entry["terminal_id"])
            if not terminal_id:
                raise ValueError("terminal_id must not be empty")
            identity = (key, terminal_id)
            normalized[identity] = {"model": list(model), "terminal_id": terminal_id}
        return [normalized[k] for k in sorted(normalized)]

    def report_failures(self, source_id: str, reports: Iterable[dict[str, Any]], *,
                        resolves_legacy: bool = False) -> bool:
        """Merge a latest source snapshot; return whether new evidence was added.

        ``source_id`` is a stable bounded slot (for example one project worker or
        the separate release-decision slot). Only that slot's latest batch is
        stored. Terminal identities are equality-deduplicated, never ordered.
        """
        if not isinstance(source_id, str) or not source_id:
            raise ValueError("source_id must be a non-empty stable slot")
        snapshot = self._normalize_reports(reports)
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            old_entry = state.setdefault("sources", {}).get(source_id, {})
            old = old_entry.get("reports", []) if isinstance(old_entry, dict) else old_entry
            seen = list(old_entry.get("seen", [])) if isinstance(old_entry, dict) else []
            fingerprint = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
            if fingerprint in seen or (not seen and old == snapshot):
                # Already-seen evidence creates no new probe, but a still-pending
                # model may attribute a legacy block that was left unresolved.
                if resolves_legacy and _attribute_legacy(state, snapshot):
                    mark()
                return False
            was_seen = {(_model_key(tuple(row["model"])), row["terminal_id"])
                        for previous in seen for row in json.loads(previous)}
            state["sources"][source_id] = {"reports": snapshot,
                                           "seen": (seen + [fingerprint])[-32:]}
            new_rows = [row for row in snapshot
                        if (_model_key(tuple(row["model"])), row["terminal_id"]) not in was_seen]
            if not new_rows and snapshot == old:
                return False
            for row in new_rows:
                _bump_generation(state, tuple(row["model"]), source_id)
            # New owned evidence made the model's probe pending; only then may it
            # attribute the legacy block. The normal probe still has to succeed.
            if resolves_legacy and new_rows:
                _attribute_legacy(state, new_rows)
            mark()
            return bool(new_rows)

    def report_unresolved(self, source_id: str, attempt_id: str, identities: str | Iterable[str]) -> bool:
        """Record a release caller's unresolved identities for one attempt, without eviction.

        Identities are retained per attempt exactly like project observations: a new
        attempt replaces the previous set, so state is bounded by the current attempt.
        """
        if not isinstance(source_id, str) or not source_id or not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("source and attempt identities are required")
        if isinstance(identities, str):
            identities = [identities]
        if not isinstance(identities, (list, tuple, set, frozenset)):
            raise ValueError("unresolved identities must be a collection")
        values = list(identities)
        if any(not isinstance(identity, str) or not identity for identity in values):
            raise ValueError("unresolved identities must be non-empty strings")
        snapshot = sorted(set(values))
        if not snapshot:
            return False
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            sources = state.setdefault("sources", {})
            unresolved = state.setdefault("unresolved", {})
            old = sources.get(source_id, {})
            same_attempt = isinstance(old, dict) and old.get("attempt") == attempt_id
            kept = dict(old.get("identities", {})) if same_attempt else {}
            additions = set(snapshot) - set(kept)
            if not additions:
                return False
            # Same-attempt identities keep any model already attributed; a new attempt replaces them.
            sources[source_id] = {"attempt": attempt_id,
                                  "identities": {**kept, **{identity: None for identity in additions}}}
            previous = set(unresolved.get(source_id, [])) if same_attempt else set()
            unresolved[source_id] = sorted(previous | additions)

            mark()
            return True

    def report_project_observation(self, source_id: str, attempt_id: str, reports: Iterable[dict[str, Any]],
                                   unresolved: Iterable[str], *, malformed: Iterable[str] = (),
                                   resolves_legacy: bool = False) -> bool:
        """Merge complete quota evidence for the wrapper-owned current attempt.

        ``malformed`` identities (a present but invalid variant) are kept as a fail-closed marker
        that no resolver or probe can attribute or clear; a new attempt replaces the marker.
        """
        if not isinstance(source_id, str) or not source_id or not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("source and attempt identities are required")
        known = self._normalize_reports(reports)
        unknown = sorted(set(unresolved))
        malformed_ids = sorted(set(malformed))
        if any(not isinstance(identity, str) or not identity for identity in unknown + malformed_ids):
            raise ValueError("invalid unresolved identities")
        rows = {row["terminal_id"]: tuple(row["model"]) for row in known}
        if set(rows) & set(unknown) or set(malformed_ids) & (set(rows) | set(unknown)):
            raise ValueError("one terminal identity cannot have multiple classifications")
        observed = {**rows, **{identity: None for identity in unknown}}
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            sources = state.setdefault("sources", {})
            old = sources.get(source_id, {})
            identities = (dict(old.get("identities", {}))
                          if old.get("attempt") == attempt_id else {})
            current_unresolved = set(state.setdefault("unresolved", {}).get(source_id, []))
            previous_unresolved = set(current_unresolved)
            if old.get("attempt") != attempt_id:
                current_unresolved.clear()
                state["unresolved"].pop(source_id, None)
            changed = old.get("attempt") != attempt_id
            for identity, model in observed.items():
                prior_model = identities.get(identity, "missing")
                if model is not None and prior_model not in ("missing", None, list(model)):
                    _bump_generation(state, model, source_id)
                    identities[identity] = list(model)
                    current_unresolved.discard(identity)
                    changed = True
                    continue
                if prior_model == "missing" or (prior_model is None and model is not None):
                    identities[identity] = None if model is None else list(model)
                    if model is None:
                        current_unresolved.add(identity)
                    else:
                        current_unresolved.discard(identity)
                        _bump_generation(state, model, source_id)
                    changed = True
            previous_malformed = set(old.get("malformed", [])) if old.get("attempt") == attempt_id else set()
            if set(malformed_ids) - previous_malformed:
                changed = True
            sources[source_id] = {"attempt": attempt_id, "identities": identities,
                                  "malformed": sorted(previous_malformed | set(malformed_ids))}
            if current_unresolved:
                state["unresolved"][source_id] = sorted(current_unresolved)
            else:
                state["unresolved"].pop(source_id, None)
            attributed = resolves_legacy and known and _attribute_legacy(state, known)
            if changed or attributed or current_unresolved != previous_unresolved:
                mark()
            return changed or bool(attributed)

    def blocked(self) -> bool:
        with self.lock, _file_lock(self.path):
            return _blocked_state(self._read())

    def submission_due(self) -> bool:
        """Read-only: whether the next tick would reach a fresh submit (no adapter call, no mutation).

        True only when a model is pending and the probe is idle/absent or waiting past its due time
        with no persisted submit intent. Pending-submit with intent, a live wait, or a clear gate is False.
        """
        with self.lock, _file_lock(self.path):
            state = self._read()
        pending = any(_pending(record) for record in state.get("models", {}).values())
        if not pending:
            return False
        probe = state.get("probe")
        if probe is None:
            return True
        due = float(probe.get("due_at", 0)) <= self.clock()
        if probe.get("phase") in ("retry-wait", "technical-wait"):
            # A confirmed failure keeps the persisted intent of the turn that failed; only the wait's due time counts.
            return due
        if probe.get("submit_intent"):
            return False
        return due

    def project_failures(self, source_id: str, attempt_id: str) -> frozenset[str]:
        """Identities (including malformed) recorded for this source's current attempt; empty otherwise."""
        if not isinstance(source_id, str) or not source_id or not isinstance(attempt_id, str) or not attempt_id:
            return frozenset()
        with self.lock, _file_lock(self.path):
            state = self._read()
        record = state.get("sources", {}).get(source_id)
        if not isinstance(record, dict) or record.get("attempt") != attempt_id:
            return frozenset()
        return frozenset(record.get("identities", {})) | frozenset(record.get("malformed", []))

    def models(self) -> list[Model]:
        with self.lock, _file_lock(self.path):
            state = self._read()
            return [_parse_model(key) for key, record in state.get("models", {}).items()
                    if _pending(record)]

    @staticmethod
    def _resolve_model(resolver: Callable[[], Model | None] | None) -> Model | None:
        """Ask an injected resolver; any failure or malformed identity means no model."""
        if not resolver:
            return None
        try:
            model = resolver()
            if model is None:
                return None
            _model_key(model)  # Validates an explicit, non-empty (provider, model, variant) triple.
            return (model[0], model[1], model[2])
        except Exception:
            return None

    def _resolver_model(self) -> Model | None:
        return self._resolve_model(self.legacy_model_resolver)

    def _release_resolver_model(self) -> Model | None:
        return self._resolve_model(self.release_model_resolver)

    def _resolve_legacy(self) -> dict:
        """Attribute unresolved blocks to explicit models; never clear them outright.

        Project and legacy sources use the paid resolver. ``release-decision:*`` sources
        use only the release resolver, so the paid model can never clear a release block.
        Each resolved model becomes a pending probe generation; admission stays closed
        until that model's single normal probe succeeds.
        """
        with self.lock, _file_lock(self.path):
            state = self._read()
            unresolved = dict(state.get("unresolved") or {})
            legacy_pending = bool(state.get("legacy_blocked"))
        project_sources = {s: ids for s, ids in unresolved.items() if not s.startswith("release-decision:")}
        release_sources = {s: ids for s, ids in unresolved.items() if s.startswith("release-decision:")}
        for sources, resolve in (
                (project_sources, self._resolver_model),
                (release_sources, self._release_resolver_model)):
            if not sources and not (legacy_pending and sources is project_sources):
                continue
            model = resolve()
            if model is None:
                continue
            _model_key(model)
            with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                current = dict(state.get("unresolved") or {})
                owned = {s: ids for s, ids in current.items() if s in sources}
                resolvable = {s: ids for s, ids in owned.items() if ids}
                if not resolvable and not (legacy_pending and sources is project_sources
                                           and state.get("legacy_blocked")):
                    continue
                for source_id, identities in resolvable.items():
                    source = state.get("sources", {}).get(source_id, {})
                    attempt = source.get("attempt") if isinstance(source, dict) else None
                    rows = source.get("identities", {}) if isinstance(source, dict) else {}
                    for identity in identities:
                        if rows.get(identity) is None:
                            rows[identity] = list(model)
                    if isinstance(source, dict) and attempt is not None:
                        source["identities"] = rows
                if resolvable:
                    for source_id in resolvable:
                        _bump_generation(state, model, source_id)
                elif state.get("legacy_blocked") and sources is project_sources:
                    # The true legacy obligation is independent of release unresolved slots.
                    # It gets its own unknown-scope generation before the legacy flag is lifted.
                    _bump_generation(state, model, unknown_scope=True)
                state["unresolved"] = {s: ids for s, ids in current.items() if s not in sources}
                if sources is project_sources and not any(
                        not s.startswith("release-decision:") for s in state["unresolved"]):
                    state["legacy_blocked"] = False
                    state.pop("legacy", None)
                mark()
        with self.lock, _file_lock(self.path):
            return self._read()

    def evidence_sources(self, model: Any) -> list[str] | None:  # untrusted caller input; malformed -> None below
        """Return source slots for this model's pending generation, not historical evidence.

        ``None`` means unknown scope and requires the caller's all-enabled-project fallback;
        an empty list means the pending generation is release-only and has no project route.
        Fail closed if model or pending state is malformed.
        """
        try:
            key = _model_key(model)
            with self.lock, _file_lock(self.path):
                state = self._read()
                record = state.get("models", {}).get(key)
                if not _pending(record) or state.get("legacy_blocked"):
                    return None
                sources = record.get("pending_sources")
                if not isinstance(sources, list):
                    return None
                projects: list[str] = []
                release_matched = False
                unknown = UNKNOWN_PENDING_SOURCE in sources
                for source_id in sources:
                    if source_id == UNKNOWN_PENDING_SOURCE:
                        continue
                    if source_id.startswith("release-decision:"):
                        release_matched = True
                    elif source_id.startswith("project:"):
                        projects.append(source_id)
                    else:
                        return None
                if not projects and not release_matched:
                    return None
                # The adapter verifies every explicit slot first, then adds every enabled
                # root for the unknown portion. Returning the marker with known slots preserves
                # disabled-project obligations without making mixed scope permanently uncleareable.
                if unknown:
                    return [*projects, UNKNOWN_PENDING_SOURCE]
                return projects
        except (TypeError, ValueError, KeyError):
            return None

    def _required_model_keys(self) -> set[str] | None:
        """Serialized keys of the models the configuration requires; None when unavailable, malformed or empty."""
        if self.required_models_resolver is None:
            return None
        try:
            required = self.required_models_resolver()
            # An empty set is indistinguishable from a configuration that is still being applied: keep protection.
            if not isinstance(required, (set, frozenset)) or not required:
                return None
            return {_model_key(model) for model in required}
        except Exception:
            return None

    def _move_probe_off_retired(self, state: dict, retired: set[str]) -> None:
        """Move a probe whose model was just retired to the next pending model, or to idle.

        Both native identities rotate, so late results of the obsolete turn compare unequal and return "stale".
        The failure run and its backoff do not carry over to the newly selected model.
        """
        probe = state.get("probe")
        if not probe or _model_key(tuple(probe["model"])) not in retired:
            return
        pending = [(key, record) for key, record in state.get("models", {}).items() if _pending(record)]
        probe["failures"] = 0
        probe["due_at"] = 0.0
        probe["submit_intent"] = False
        self._fresh_identities(probe)
        if pending:
            key, record = pending[0]
            probe["model"] = json.loads(key)
            probe["generation"] = int(record["generation"])
            probe["phase"] = "observe"
        else:
            probe["generation"] = 0
            probe["phase"] = "idle"

    def _retire_unrequired(self, allow_mutation: Callable[[], bool]) -> None:
        """Retire pending model blocks that the effective configuration no longer requires (issue #306).

        The resolver runs outside the lock. Only snapshot models still pending at the same generation are retired,
        so evidence that arrives during the resolver call is never retired. Legacy and unresolved blocks are not
        model-scoped: while either exists, nothing is retired (fail closed). Nothing is retired while a drain or
        stop is in progress (allow_mutation False), because an apply may be changing the configuration.
        """
        if self.required_models_resolver is None or not allow_mutation():
            return
        with self.lock, _file_lock(self.path):
            state = self._read()
        if state.get("legacy_blocked") or state.get("unresolved"):
            return
        snapshot = {key: int(record["generation"]) for key, record in state.get("models", {}).items()
                    if _pending(record)}
        if not snapshot:
            return
        required = self._required_model_keys()
        if required is None:
            return
        retired: list[str] = []
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            if not allow_mutation():
                return
            now = self.clock()
            for key, generation in snapshot.items():
                record = state.get("models", {}).get(key)
                if key in required or not _pending(record) or int(record["generation"]) != generation:
                    continue
                record["retired"] = {"generation": generation, "reason": RETIRED_REASON, "at": now}
                record["pending_sources"] = []
                retired.append(key)
            if not retired:
                return
            self._move_probe_off_retired(state, set(retired))
            mark()
        for key in retired:
            LOG.info("AI quota block retired for %s: %s", _log_model(_parse_model(key)), RETIRED_REASON)

    def tick(self, adapter: QuotaAdapter, *, allow_mutation: Callable[[], bool] = lambda: True) -> str:
        """Perform one bounded step; return fixed non-sensitive status tokens only."""
        self._retire_unrequired(allow_mutation)
        self._resolve_legacy()
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            probe = state.get("probe")
            pending = [(key, rec) for key, rec in state.get("models", {}).items() if _pending(rec)]
            if probe is None:
                if not pending:
                    return "blocked" if _blocked_state(state) else "clear"
                key, record = pending[0]
                probe = {"model": json.loads(key), "generation": int(record["generation"]),
                         "session_id": self.session_id_factory(),
                         "turn_id": self.turn_id_factory(), "due_at": 0.0,
                         "phase": "observe", "submit_intent": False, "failures": 0}
                state["probe"] = probe
                mark()
            elif probe.get("phase") == "idle":
                if not pending:
                    return "blocked" if _blocked_state(state) else "clear"
                key, record = pending[0]
                probe["model"] = json.loads(key)
                probe["generation"] = int(record["generation"])
                # Leaving idle is a new attempt: a persisted idle row from an earlier release rotates both IDs too.
                self._fresh_identities(probe)
                probe["phase"] = "observe"
                probe["submit_intent"] = False
                probe["due_at"] = 0.0
                mark()
            model = tuple(probe["model"])
            session_id, turn_id = probe["session_id"], probe["turn_id"]
            submit_intent = bool(probe.get("submit_intent", False))
            due_at = float(probe.get("due_at", 0))

        # Native session operations are deliberately outside the shared lock.
        try:
            observation = adapter.reconcile(model, session_id, turn_id)
        except Exception:
            return "uncertain"
        if not isinstance(observation, Mapping):
            return "uncertain"
        status = observation.get("state")
        if status == "active":
            return "active"
        if status == "uncertain" or status not in {"absent", "terminal", "missing"}:
            return "uncertain"

        if status == "missing" and submit_intent:
            if not allow_mutation():
                return "draining"
            # Only a positively verified loss after a persisted submission
            # intent warrants rotating identities. Persist before re-admission;
            # the next tick can create/ensure this exact new session ID.
            with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                current = state.get("probe")
                if current and current.get("session_id") == session_id and current.get("turn_id") == turn_id:
                    self._fresh_identities(current)
                    # A loss during a confirmed-failure wait keeps the wait: the schedule and the failure run
                    # survive the new identities, so the next submit still waits for the original due_at.
                    # A loss of a pending-submit turn (no confirmed failure) stays immediately retryable.
                    if current.get("phase") not in ("retry-wait", "technical-wait"):
                        current["due_at"] = 0.0
                    current["phase"] = "observe"
                    current["submit_intent"] = False
                    mark()
            return "recreated"

        if status == "terminal":
            outcome = observation.get("outcome")
            if outcome == "succeeded":
                valid = (observation.get("response_model") == model[1] and
                         observation.get("response_provider") == model[0] and
                         observation.get("response_variant") == model[2] and
                         observation.get("response_turn_id") == turn_id)
                if not valid:
                    return "uncertain"
                with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    record = state.get("models", {}).get(_model_key(model), {})
                    current_is_latest = (record.get("generation", 0) == current.get("generation", 0))
                    if current_is_latest:
                        record["cleared"] = int(current.get("generation", 0))
                        record["pending_sources"] = []
                    pending = [(key, item) for key, item in state.get("models", {}).items() if _pending(item)]
                    # A verified success ends the failure run for the backoff schedule.
                    current["failures"] = 0
                    if pending:
                        next_key, next_record = pending[0]
                        current["model"] = json.loads(next_key)
                        current["generation"] = int(next_record["generation"])
                        self._fresh_identities(current)
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                    else:
                        current["phase"] = "idle"
                        current["generation"] = 0
                        self._fresh_identities(current)
                        current["due_at"] = 0.0
                        current["submit_intent"] = False
                    mark()
                return "cleared"
            if outcome == "quota":
                with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    if current.get("phase") == "retry-wait":
                        # Repeated ticks in the wait neither count nor move due_at.
                        if self.clock() < float(current.get("due_at", 0)):
                            return "retry-wait"
                        # The wait is over: the next attempt is a new session and turn.
                        self._fresh_identities(current)
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                        mark()
                        return "retry-ready"
                    # Entry into the wait counts one consecutive confirmed failure.
                    current["failures"] = int(current.get("failures", 0)) + 1
                    current["due_at"] = self.clock() + self._retry_delay(current["failures"])
                    current["phase"] = "retry-wait"
                    mark()
                return "quota-wait"
            if outcome in {"other", "interrupted"}:
                # A known stopped turn is not an ambiguous live turn. Retry
                # observation/reconciliation after the same bounded technical delay.
                with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    if current.get("phase") == "technical-wait":
                        if self.clock() < float(current.get("due_at", 0)):
                            return "technical-wait"
                        self._fresh_identities(current)
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                        mark()
                        return "retry-ready"
                    current["failures"] = int(current.get("failures", 0)) + 1
                    current["due_at"] = self.clock() + self._retry_delay(current["failures"])
                    current["phase"] = "technical-wait"
                    mark()
                return "technical-wait"
            return "terminal-uncertain"

        # absent means reconcile found no inbox, message or execution evidence for
        # this exact turn. A persisted submit intent therefore does not block the
        # retry: the same turn_id is resent, because the prompt POST is idempotent
        # for an explicit message id. A new turn_id is never minted here.
        if due_at > self.clock():
            return "retry-wait"
        if not allow_mutation():
            return "draining"
        # Snapshot the generation immediately before any route/session preflight reads. A report
        # that arrives during those reads must not be adopted by this unchecked probe.
        with self.lock, _file_lock(self.path):
            state = self._read()
            record = state.get("models", {}).get(_model_key(model), {})
            preflight_generation = int(record.get("generation", 0))
        try:
            # Session lookup/creation (read-or-create) precedes any intent.
            adapter.ensure_session(model, session_id)
            if not allow_mutation():
                return "draining"
            # Every read and model switch before the POST happens before intent is
            # persisted. If one fails, no prompt was sent and no intent is saved.
            adapter.preflight(model, session_id, turn_id)
            if not allow_mutation():
                return "draining"
            # Persist the deterministic pending identity immediately before POST.
            with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
                current = state.get("probe")
                if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                    return "stale"
                if not current.get("submit_intent"):
                    record = state.get("models", {}).get(_model_key(model), {})
                    if int(record.get("generation", 0)) != preflight_generation:
                        # Evidence changed after the route snapshot. Do not POST against the
                        # stale checked scope; retry next tick with the same deterministic turn.
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        mark()
                        return "retry-ready"
                    current["generation"] = preflight_generation
                current["phase"] = "pending-submit"
                current["submit_intent"] = True
                mark()
            adapter.submit(model, session_id, turn_id)
        except Exception:
            # Keep the bounded 60 s pacing before the next attempt, with the same identities.
            self._pace_retry(session_id, turn_id)
            return "uncertain"
        return "submitted"

    def _pace_retry(self, session_id: str, turn_id: str) -> None:
        with self.lock, _file_lock(self.path), self._rmw() as (state, mark):
            current = state.get("probe")
            if current and current.get("session_id") == session_id and current.get("turn_id") == turn_id:
                current["due_at"] = self.clock() + self.RETRY_SECONDS
                mark()
