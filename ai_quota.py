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
  and, for success, exact ``response_model``, ``response_provider`` and
  ``response_turn_id`` evidence for this turn.
* ``submit(model, session_id, turn_id)`` submits the fixed ``Reply OK.`` turn
  idempotently for the supplied identities. The caller must enforce drain/stop by passing
  ``allow_mutation=False``; observation remains allowed.

Legacy ``ai-cooldown.json`` records (``{until, failures, ...}``, no model) are
migrated to a ``legacy_blocked`` state. The block is never cleared by an elapsed
deadline. It is attributed to an explicit model in exactly two ways, and each
one makes that model's normal probe pending, so the block only ends after the
probe succeeds for that model:

* owned, structured quota evidence with a provider/model is reported through
  ``report_failures(..., resolves_legacy=True)``;
* the injected ``legacy_model_resolver`` returns an explicit ``(provider_id,
  model_id)``. The controller passes the model its paid agent resolves to; a
  resolver that returns nothing, is malformed or raises leaves the block in place.

Quota errors reattempt the same native session after 60 seconds.
"""
from __future__ import annotations

import fcntl
import json
import secrets
import time
from contextlib import contextmanager
from typing import Any, Callable, Mapping

Model = tuple[str, str]

QUOTA_ERROR_TYPES = frozenset({
    "provider.rate-limit", "provider.quota", "provider.free-limit",
    "provider.budget-limit", "provider.model-budget-limit", "provider.go-limit",
    "provider.chatgpt-limit", "provider.chatgpt-workspace-limit",
})


def _lock_path(path):
    return path.with_name(path.name + ".lock")


@contextmanager
def _file_lock(path):
    lock_path = _lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with lock_path.open("a", encoding="utf-8") as stream:
        try:
            import os
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def paid_admission(path, *, project_source=None, attempt_id=None, evidence=None):
    """Yield whether a new paid CLI turn is allowed, under the shared lock.

    Optional project evidence is checked under this same lock before recovery.
    Callers must hold this context only through the CLI process spawn. Missing
    state means open; malformed/unknown state fails closed. The lock path is
    exactly the same one used by :class:`QuotaCoordinator`.
    """
    with _file_lock(path):
        missing = False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = None
            missing = True
        except (OSError, UnicodeError, json.JSONDecodeError):
            raw = None
        allowed = missing or _state_allows_admission(raw)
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


def project_attribution(path, source_id: str, attempt_id: str, identities) -> dict:
    """Return the gate's explicit model attribution for this attempt's identities (read-only, locked)."""
    with _file_lock(path):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}
    record = raw.get("sources", {}).get(source_id, {}) if isinstance(raw, dict) else {}
    if not isinstance(record, dict) or record.get("attempt") != attempt_id:
        return {}
    rows = record.get("identities", {})
    return {identity: (rows[identity][0], rows[identity][1]) for identity in identities
            if isinstance(rows.get(identity), list) and len(rows[identity]) == 2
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
    sources = raw.get("sources", {})
    project_sources = ({key: value for key, value in sources.items()
                        if isinstance(value, dict) and "attempt" in value}
                       if isinstance(sources, dict) else {})
    if (not isinstance(unresolved, dict) or not isinstance(sources, dict) or
            any(not isinstance(identities, list) or
                any(not isinstance(identity, str) or not identity for identity in identities) or
                identities != sorted(set(identities))
                for identities in unresolved.values()) or
            any(not isinstance(value.get("identities"), dict) or
                any(not isinstance(identity, str) or not identity or
                    (model is not None and (not isinstance(model, list) or len(model) != 2 or
                     not all(isinstance(part, str) and part for part in model)))
                    for identity, model in value.get("identities", {}).items())
                for value in project_sources.values())):
        raise ValueError("invalid unresolved quota state")

    for key, record in models.items():
        _parse_model(key)
        if (not isinstance(record, dict) or
                type(record.get("generation")) is not int or
                type(record.get("cleared")) is not int):
            raise ValueError("invalid model quota record")
    probe = raw.get("probe")
    if probe is not None and (not isinstance(probe, dict) or
            not isinstance(probe.get("model"), list) or len(probe["model"]) != 2 or
            not isinstance(probe.get("session_id"), str) or not probe["session_id"] or
            not isinstance(probe.get("turn_id"), str) or not probe["turn_id"]):
        raise ValueError("invalid probe state shape")
    return raw


def _state_allows_admission(raw: Any) -> bool:
    try:
        state = _validate_state(raw, legacy_ok=False)
    except (TypeError, ValueError):
        return False
    if state.get("legacy_blocked") or state.get("unresolved") or any(
            any(model is None for model in source.get("identities", {}).values())
            for source in state.get("sources", {}).values() if isinstance(source, dict)):
        return False
    return not any(record["generation"] > record["cleared"]
                   for record in state["models"].values())


def _pending(record: Any) -> bool:
    return (isinstance(record, dict) and
            int(record.get("generation", 0)) > int(record.get("cleared", 0)))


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
    if (not isinstance(model, (tuple, list)) or len(model) != 2 or
            not all(isinstance(part, str) and part for part in model)):
        raise ValueError("model must be an explicit (provider_id, model_id) pair")
    return json.dumps(list(model), ensure_ascii=False, separators=(",", ":"))


def _parse_model(key: str) -> Model:
    parsed = json.loads(key)
    if (not isinstance(parsed, list) or len(parsed) != 2 or
            not all(isinstance(part, str) and part for part in parsed)):
        raise ValueError("invalid serialized model identity")
    return parsed[0], parsed[1]


class QuotaCoordinator:
    """Persistent model quota reports plus one serialized native probe turn."""

    RETRY_SECONDS = 60.0

    def __init__(self, path, lock, json_read: Callable, json_atomic: Callable,
                 *, clock: Callable[[], float] = time.time,
                 session_id_factory: Callable[[], str] | None = None,
                 turn_id_factory: Callable[[], str] | None = None,
                 legacy_model_resolver: Callable[[], Model | None] | None = None,
                 release_model_resolver: Callable[[], Model | None] | None = None):
        self.path = path
        self.lock = lock
        self.json_read = json_read
        self.json_atomic = json_atomic
        self.clock = clock
        self.session_id_factory = session_id_factory or (lambda: "ses_" + secrets.token_hex(16))
        self.turn_id_factory = turn_id_factory or (lambda: "msg_" + secrets.token_hex(16))
        self.legacy_model_resolver = legacy_model_resolver
        # Release-decision identities are attributed only from the decision agent's own model,
        # never from the paid orchestrator/project resolver above.
        self.release_model_resolver = release_model_resolver

    def _read(self) -> dict:
        if not self.path.exists():
            return {"schema": 1, "models": {}, "sources": {}, "unresolved": {},
                    "probe": None, "legacy_blocked": False}
        raw = self.json_read(self.path)
        # Existing empty/malformed objects cannot silently disable the gate.
        return _validate_state(raw)

    def _write(self, state: dict) -> None:
        self.json_atomic(self.path, state)

    @staticmethod
    def _normalize_reports(reports) -> list[dict]:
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

    def report_failures(self, source_id: str, reports, *, resolves_legacy: bool = False) -> bool:
        """Merge a latest source snapshot; return whether new evidence was added.

        ``source_id`` is a stable bounded slot (for example one project worker or
        the separate release-decision slot). Only that slot's latest batch is
        stored. Terminal identities are equality-deduplicated, never ordered.
        """
        if not isinstance(source_id, str) or not source_id:
            raise ValueError("source_id must be a non-empty stable slot")
        snapshot = self._normalize_reports(reports)
        with self.lock, _file_lock(self.path):
            state = self._read()
            old_entry = state.setdefault("sources", {}).get(source_id, {})
            old = old_entry.get("reports", []) if isinstance(old_entry, dict) else old_entry
            seen = list(old_entry.get("seen", [])) if isinstance(old_entry, dict) else []
            fingerprint = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
            if fingerprint in seen or (not seen and old == snapshot):
                # Already-seen evidence creates no new probe, but a still-pending
                # model may attribute a legacy block that was left unresolved.
                if resolves_legacy and _attribute_legacy(state, snapshot):
                    self._write(state)
                return False
            was_seen = {(_model_key(tuple(row["model"])), row["terminal_id"])
                        for previous in seen for row in json.loads(previous)}
            state["sources"][source_id] = {"reports": snapshot,
                                           "seen": (seen + [fingerprint])[-32:]}
            new_rows = [row for row in snapshot
                        if (_model_key(tuple(row["model"])), row["terminal_id"]) not in was_seen]
            if not new_rows and snapshot == old:
                return False
            models = state.setdefault("models", {})
            for row in new_rows:
                key = _model_key(tuple(row["model"]))
                record = models.setdefault(key, {"generation": 0, "cleared": 0})
                record["generation"] += 1
            # New owned evidence made the model's probe pending; only then may it
            # attribute the legacy block. The normal probe still has to succeed.
            if resolves_legacy and new_rows:
                _attribute_legacy(state, new_rows)
            self._write(state)
            return bool(new_rows)

    def report_unresolved(self, source_id: str, attempt_id: str, identities) -> bool:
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
        with self.lock, _file_lock(self.path):
            state = self._read()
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

            self._write(state)
            return True

    def report_project_observation(self, source_id: str, attempt_id: str, reports,
                                   unresolved, *, resolves_legacy=False) -> bool:
        """Merge complete quota evidence for the wrapper-owned current attempt."""
        if not isinstance(source_id, str) or not source_id or not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("source and attempt identities are required")
        known = self._normalize_reports(reports)
        unknown = sorted(set(unresolved))
        if any(not isinstance(identity, str) or not identity for identity in unknown):
            raise ValueError("unresolved identities must be non-empty strings")
        rows = {row["terminal_id"]: tuple(row["model"]) for row in known}
        if set(rows) & set(unknown):
            raise ValueError("one terminal identity cannot be both attributed and unresolved")
        observed = {**rows, **{identity: None for identity in unknown}}
        with self.lock, _file_lock(self.path):
            state = self._read()
            sources = state.setdefault("sources", {})
            old = sources.get(source_id, {})
            identities = (dict(old.get("identities", {}))
                          if old.get("attempt") == attempt_id else {})
            current_unresolved = set(state.setdefault("unresolved", {}).get(source_id, []))
            previous_unresolved = set(current_unresolved)
            models = state.setdefault("models", {})
            if old.get("attempt") != attempt_id:
                current_unresolved.clear()
                state["unresolved"].pop(source_id, None)
            changed = old.get("attempt") != attempt_id
            for identity, model in observed.items():
                prior_model = identities.get(identity, "missing")
                if model is not None and prior_model not in ("missing", None, list(model)):
                    key = _model_key(model)
                    models.setdefault(key, {"generation": 0, "cleared": 0})["generation"] += 1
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
                        key = _model_key(model)
                        models.setdefault(key, {"generation": 0, "cleared": 0})["generation"] += 1
                    changed = True
            sources[source_id] = {"attempt": attempt_id, "identities": identities}
            if current_unresolved:
                state["unresolved"][source_id] = sorted(current_unresolved)
            else:
                state["unresolved"].pop(source_id, None)
            attributed = resolves_legacy and known and _attribute_legacy(state, known)
            if changed or attributed or current_unresolved != previous_unresolved:
                self._write(state)
            return changed or bool(attributed)

    def blocked(self) -> bool:
        with self.lock, _file_lock(self.path):
            state = self._read()
            return bool(state.get("legacy_blocked") or state.get("unresolved") or any(
                int(record.get("generation", 0)) > int(record.get("cleared", 0))
                for record in state.get("models", {}).values()))

    def models(self) -> list[Model]:
        with self.lock, _file_lock(self.path):
            state = self._read()
            return [_parse_model(key) for key, record in state.get("models", {}).items()
                    if int(record.get("generation", 0)) > int(record.get("cleared", 0))]

    def _resolver_model(self) -> Model | None:
        """Ask the injected resolver; any failure or malformed identity means no model."""
        if not self.legacy_model_resolver:
            return None
        try:
            model = self.legacy_model_resolver()
            if model is None:
                return None
            _model_key(model)  # Validates an explicit, non-empty (provider, model) pair.
            return (model[0], model[1])
        except Exception:
            return None

    def _release_resolver_model(self) -> Model | None:
        """Ask the release-context resolver; any failure or malformed identity means no model."""
        if not self.release_model_resolver:
            return None
        try:
            model = self.release_model_resolver()
            if model is None:
                return None
            _model_key(model)
            return (model[0], model[1])
        except Exception:
            return None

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
            key = _model_key(model)
            with self.lock, _file_lock(self.path):
                state = self._read()
                current = dict(state.get("unresolved") or {})
                owned = {s: ids for s, ids in current.items() if s in sources}
                if not owned and not (legacy_pending and sources is project_sources
                                      and state.get("legacy_blocked")):
                    continue
                record = state.setdefault("models", {}).setdefault(key, {"generation": 0, "cleared": 0})
                for source_id, identities in owned.items():
                    source = state.get("sources", {}).get(source_id, {})
                    attempt = source.get("attempt") if isinstance(source, dict) else None
                    rows = source.get("identities", {}) if isinstance(source, dict) else {}
                    for identity in identities:
                        if rows.get(identity) is None:
                            rows[identity] = list(model)
                    if isinstance(source, dict) and attempt is not None:
                        source["identities"] = rows
                if owned or record["generation"] == record["cleared"]:
                    record["generation"] += 1
                state["unresolved"] = {s: ids for s, ids in current.items() if s not in sources}
                if sources is project_sources and not any(
                        not s.startswith("release-decision:") for s in state["unresolved"]):
                    state["legacy_blocked"] = False
                    state.pop("legacy", None)
                self._write(state)
        with self.lock, _file_lock(self.path):
            return self._read()

    def _persist_probe(self, state: dict, probe: dict | None) -> None:
        state["probe"] = probe
        self._write(state)

    def evidence_sources(self, model) -> list[str] | None:
        """Source slots whose evidence is attributed to ``model`` (for the route check).

        Returns the matching ``project:<name>`` slots; an empty list when only
        release-decision slots match (they use no project route). Returns ``None``
        when the scope cannot be proven (no matching slot, legacy evidence, or an
        unrecognised slot), and the caller must then compare every enabled project.
        """
        _model_key(model)  # Validates an explicit, non-empty (provider, model) pair.
        wanted = [model[0], model[1]]
        with self.lock, _file_lock(self.path):
            state = self._read()
        if state.get("legacy_blocked"):
            return None
        projects: list[str] = []
        release_matched = False
        for source_id, source in (state.get("sources") or {}).items():
            if not isinstance(source, dict):
                continue
            # Attributed terminal rows (report_failures) and per-identity rows (observations).
            models = [row.get("model") for row in source.get("reports", []) if isinstance(row, dict)]
            models += [row for row in source.get("identities", {}).values()]
            if not any(model == wanted for model in models):
                continue
            if source_id.startswith("release-decision:"):
                release_matched = True
            elif source_id.startswith("project:"):
                projects.append(source_id)
            else:
                return None
        if not projects and not release_matched:
            return None
        return projects

    def tick(self, adapter, *, allow_mutation: Callable[[], bool] = lambda: True) -> str:
        """Perform one bounded step; return fixed non-sensitive status tokens only."""
        state = self._resolve_legacy()
        with self.lock, _file_lock(self.path):
            state = self._read()
            probe = state.get("probe")
            pending = [(key, rec) for key, rec in state.get("models", {}).items()
                       if int(rec.get("generation", 0)) > int(rec.get("cleared", 0))]
            if probe is None:
                if not pending:
                    return "blocked" if state.get("legacy_blocked") or state.get("unresolved") else "clear"
                key, record = pending[0]
                probe = {"model": json.loads(key), "generation": int(record["generation"]),
                         "session_id": self.session_id_factory(),
                         "turn_id": self.turn_id_factory(), "due_at": 0.0,
                         "phase": "observe", "submit_intent": False}
                self._persist_probe(state, probe)
            elif probe.get("phase") == "idle":
                if not pending:
                    return "blocked" if state.get("legacy_blocked") or state.get("unresolved") else "clear"
                key, record = pending[0]
                probe["model"] = json.loads(key)
                probe["generation"] = int(record["generation"])
                probe["turn_id"] = self.turn_id_factory()
                probe["phase"] = "observe"
                probe["submit_intent"] = False
                probe["due_at"] = 0.0
                self._write(state)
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
            with self.lock, _file_lock(self.path):
                state = self._read()
                current = state.get("probe")
                if current and current.get("session_id") == session_id and current.get("turn_id") == turn_id:
                    current["session_id"] = self.session_id_factory()
                    current["turn_id"] = self.turn_id_factory()
                    current["due_at"] = 0.0
                    current["phase"] = "observe"
                    current["submit_intent"] = False
                    self._write(state)
            return "recreated"

        if status == "terminal":
            outcome = observation.get("outcome")
            if outcome == "succeeded":
                valid = (observation.get("response_model") == model[1] and
                         observation.get("response_provider") == model[0] and
                         observation.get("response_turn_id") == turn_id)
                if not valid:
                    return "uncertain"
                with self.lock, _file_lock(self.path):
                    state = self._read()
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    record = state.get("models", {}).get(_model_key(model), {})
                    current_is_latest = (record.get("generation", 0) == current.get("generation", 0))
                    if current_is_latest:
                        record["cleared"] = int(current.get("generation", 0))
                    pending = [(key, item) for key, item in state.get("models", {}).items()
                               if int(item.get("generation", 0)) > int(item.get("cleared", 0))]
                    if pending:
                        next_key, next_record = pending[0]
                        current["model"] = json.loads(next_key)
                        current["generation"] = int(next_record["generation"])
                        current["turn_id"] = self.turn_id_factory()
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                        self._write(state)
                    else:
                        current["phase"] = "idle"
                        current["generation"] = 0
                        current["turn_id"] = self.turn_id_factory()
                        current["due_at"] = 0.0
                        current["submit_intent"] = False
                        self._write(state)
                return "cleared"
            if outcome == "quota":
                with self.lock, _file_lock(self.path):
                    state = self._read()
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    if current.get("phase") == "retry-wait":
                        if self.clock() < float(current.get("due_at", 0)):
                            return "retry-wait"
                        # Same session, next deterministic message/turn identity.
                        current["turn_id"] = self.turn_id_factory()
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                        self._write(state)
                        return "retry-ready"
                    current["due_at"] = self.clock() + self.RETRY_SECONDS
                    current["phase"] = "retry-wait"
                    self._write(state)
                return "quota-wait"
            if outcome in {"other", "interrupted"}:
                # A known stopped turn is not an ambiguous live turn. Retry
                # observation/reconciliation after the same bounded technical delay.
                with self.lock, _file_lock(self.path):
                    state = self._read()
                    current = state.get("probe")
                    if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                        return "stale"
                    if current.get("phase") == "technical-wait":
                        if self.clock() < float(current.get("due_at", 0)):
                            return "technical-wait"
                        current["turn_id"] = self.turn_id_factory()
                        current["due_at"] = 0.0
                        current["phase"] = "observe"
                        current["submit_intent"] = False
                        self._write(state)
                        return "retry-ready"
                    current["due_at"] = self.clock() + self.RETRY_SECONDS
                    current["phase"] = "technical-wait"
                    self._write(state)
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
            with self.lock, _file_lock(self.path):
                state = self._read()
                current = state.get("probe")
                if not current or current.get("session_id") != session_id or current.get("turn_id") != turn_id:
                    return "stale"
                if not current.get("submit_intent"):
                    record = state.get("models", {}).get(_model_key(model), {})
                    current["generation"] = int(record.get("generation", current.get("generation", 0)))
                current["phase"] = "pending-submit"
                current["submit_intent"] = True
                self._write(state)
            adapter.submit(model, session_id, turn_id)
        except Exception:
            # Keep the bounded 60 s pacing before the next attempt, with the same identities.
            self._pace_retry(session_id, turn_id)
            return "uncertain"
        return "submitted"

    def _pace_retry(self, session_id: str, turn_id: str) -> None:
        with self.lock, _file_lock(self.path):
            state = self._read()
            current = state.get("probe")
            if current and current.get("session_id") == session_id and current.get("turn_id") == turn_id:
                current["due_at"] = self.clock() + self.RETRY_SECONDS
                self._write(state)
