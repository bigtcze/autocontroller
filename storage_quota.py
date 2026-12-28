"""Quota persistence: the AI quota gate state and the GitHub API budget, each saved and read as one whole snapshot.

The shapes belong to their owners: ``ai_quota`` (``_validate_state``) and ``github_api`` (``Budget._flush``).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from storage_connection import Reads, Writes, _snapshot_read

# Quota tables in child-first order for replace-all writes.
_QUOTA_CHILD_FIRST = ("quota_seen", "quota_unresolved", "quota_malformed", "quota_identities", "quota_reports",
                      "quota_sources",
                      "quota_pending_sources", "quota_models", "quota_probe", "quota_legacy")


def _triple(model: Any) -> tuple[str, str, str]:
    """(provider_id, model_id, variant) as non-empty strings, matching ai_quota's model validation."""
    if (not isinstance(model, (list, tuple)) or len(model) != 3 or
            not all(isinstance(part, str) and part.strip() for part in model)):
        raise ValueError("model must be an explicit (provider_id, model_id, variant) triple")
    return model[0], model[1], model[2]


def _model_key(model: Any) -> str:
    """Same key text ai_quota uses for a model triple (compact JSON list)."""
    return json.dumps(list(model), ensure_ascii=False, separators=(",", ":"))


def _load_quota(conn: sqlite3.Connection) -> dict:
    q = conn.execute
    models = {}
    # Schema 1-7 read-only opens have no retirement columns: those rows read as never retired.
    has_retirement = any(column[1] == "retired_generation" for column in q("PRAGMA table_info(quota_models)"))
    retirement_sql = "retired_generation, retired_reason, retired_at" if has_retirement else "NULL, NULL, NULL"
    for (provider, model, variant, generation, cleared,
         retired_generation, retired_reason, retired_at) in q(
            f"SELECT provider, model, variant, generation, cleared, {retirement_sql} FROM quota_models ORDER BY rowid"):
        record = {
            "generation": generation, "cleared": cleared,
            "pending_sources": [r[0] for r in q("SELECT source FROM quota_pending_sources WHERE provider=? AND "
                                                "model=? AND variant=? ORDER BY source", (provider, model, variant))]}
        if retired_generation is not None:
            record["retired"] = {"generation": retired_generation, "reason": retired_reason, "at": retired_at}
        models[_model_key((provider, model, variant))] = record
    sources = {}
    for source_id, attempt in q("SELECT source_id, attempt FROM quota_sources ORDER BY source_id"):
        if attempt is not None:
            identities = {identity: None if p is None else [p, m, v] for identity, p, m, v in q(
                "SELECT identity, provider, model, variant FROM quota_identities WHERE source_id=? ORDER BY identity",
                (source_id,))}
            malformed = [identity for (identity,) in q(
                "SELECT identity FROM quota_malformed WHERE source_id=? ORDER BY identity", (source_id,))]
            sources[source_id] = {"attempt": attempt, "identities": identities, "malformed": malformed}
        else:
            reports = [{"model": list((p, m, v)), "terminal_id": t} for p, m, v, t in q(
                "SELECT provider, model, variant, terminal_id FROM quota_reports WHERE source_id=? ORDER BY rowid",
                (source_id,))]
            seen = [f for (f,) in q("SELECT fingerprint FROM quota_seen WHERE source_id=? ORDER BY seq", (source_id,))]
            sources[source_id] = {"reports": reports, "seen": seen}
    unresolved: dict[str, list[str]] = {}
    for source_id, identity in q("SELECT source_id, identity FROM quota_unresolved ORDER BY source_id, identity"):
        unresolved.setdefault(source_id, []).append(identity)
    probe = None
    # Schema 1-4 read-only opens have no ``failures`` column: those rows read as 0 consecutive failures.
    has_failures = any(column[1] == "failures" for column in q("PRAGMA table_info(quota_probe)"))
    failures_sql = "failures" if has_failures else "0"
    row = q("SELECT provider, model, variant, generation, session_id, turn_id, due_at, phase, submit_intent, "
            f"{failures_sql} FROM quota_probe WHERE id = 1").fetchone()
    if row is not None:
        p, m, v, gen, session, turn, due, phase, intent, failures = row
        probe = {"model": [p, m, v], "generation": gen, "session_id": session, "turn_id": turn,
                 "due_at": due, "phase": phase, "submit_intent": intent, "failures": failures}
    state = {"schema": 1, "models": models, "sources": sources, "unresolved": unresolved,
             "probe": probe, "legacy_blocked": False}
    legacy = q("SELECT until, failures, recorded_at FROM quota_legacy WHERE id = 1").fetchone()
    if legacy is not None:
        state["legacy_blocked"] = True
        state["legacy"] = {"until": legacy[0], "failures": legacy[1], "recorded_at": legacy[2]}
    return state


def _load_budget(conn: sqlite3.Connection) -> dict:
    q = conn.execute
    resources = {n: {"limit": lim, "remaining": rem, "reset": reset, "observed_at": obs}
                 for n, lim, rem, reset, obs in q("SELECT name, limit_value, remaining, reset_at, observed_at "
                                                   "FROM github_resources ORDER BY name")}
    cooldowns = {n: {"until": u, "reason": r} for n, u, r in q("SELECT name, until, reason FROM github_cooldowns")}
    failures = {n: c for n, c in q("SELECT name, count FROM github_failures")}
    counters: dict = {}
    for project, hour, field, count in q("SELECT project, hour, field, count FROM github_usage"):
        counters.setdefault(project, {}).setdefault(str(hour), {})[field] = count
    saved = q("SELECT saved_at FROM github_budget WHERE id = 1").fetchone()
    snapshot = {"resources": resources, "cooldowns": cooldowns, "failures": failures, "counters": counters}
    if saved is not None:
        snapshot["saved_at"] = saved[0]
    return snapshot


class QuotaReads(Reads):
    """Read operations of ``storage.Store`` on the AI quota and the GitHub budget."""

    def load_quota(self) -> dict:
        """The quota state in the ``ai_quota._validate_state`` shape, read as one consistent snapshot."""
        return _snapshot_read(self._conn(), _load_quota)

    def load_budget(self) -> dict:
        """The GitHub budget snapshot in the ``Budget._flush`` shape, read as one consistent snapshot.

        ``saved_at`` is absent until the first flush.
        """
        return _snapshot_read(self._conn(), _load_budget)


class QuotaWrites(Writes):
    """Write operations of ``storage.Tx`` on the AI quota and the GitHub budget."""

    def save_quota(self, state: dict) -> None:
        """Replace the quota state. Refuses shapes the typed tables cannot hold exactly (ValueError)."""
        if not isinstance(state, dict) or state.get("schema") != 1:
            raise ValueError("quota state must have schema 1")
        allowed = {"schema", "models", "sources", "unresolved", "probe", "legacy_blocked", "legacy"}
        if set(state) - allowed:
            raise ValueError(f"unknown quota fields: {sorted(set(state) - allowed)}")
        models, sources = state.get("models", {}), state.get("sources", {})
        unresolved = state.get("unresolved", {})
        for table in _QUOTA_CHILD_FIRST:
            self.conn.execute(f"DELETE FROM {table}")
        for key, record in models.items():
            provider, model, variant = _triple(json.loads(key))
            if set(record) - {"generation", "cleared", "pending_sources", "retired"}:
                raise ValueError("unknown quota model fields")
            retired = record.get("retired")
            if retired is not None and (not isinstance(retired, dict) or
                                        set(retired) != {"generation", "reason", "at"}):
                raise ValueError("quota model retirement must be {generation, reason, at}")
            retired_parts = (None, None, None) if retired is None else (
                retired["generation"], retired["reason"], retired["at"])
            self.conn.execute("INSERT INTO quota_models (provider, model, variant, generation, cleared, "
                              "retired_generation, retired_reason, retired_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (provider, model, variant, record["generation"], record["cleared"], *retired_parts))
            for source in record.get("pending_sources", []):
                self.conn.execute("INSERT INTO quota_pending_sources VALUES (?, ?, ?, ?)",
                                  (provider, model, variant, source))
        for source_id, value in sources.items():
            if "attempt" in value:
                if set(value) - {"attempt", "identities", "malformed"} or not value["attempt"]:
                    raise ValueError("project quota source must carry only attempt, identities, malformed")
                self.conn.execute("INSERT INTO quota_sources VALUES (?, ?)", (source_id, value["attempt"]))
                # ``identities`` and ``malformed`` are independent sets, stored exactly as ai_quota writes them.
                for identity, model in value["identities"].items():
                    parts = (None, None, None) if model is None else tuple(model)
                    self.conn.execute("INSERT INTO quota_identities VALUES (?, ?, ?, ?, ?)",
                                      (source_id, identity, *parts))
                for identity in value.get("malformed", []):
                    self.conn.execute("INSERT INTO quota_malformed VALUES (?, ?)", (source_id, identity))
            else:
                if set(value) != {"reports", "seen"}:
                    raise ValueError("report quota source must carry only reports and seen")
                self.conn.execute("INSERT INTO quota_sources VALUES (?, NULL)", (source_id,))
                for row in value["reports"]:
                    provider, model, variant = _triple(row["model"])
                    self.conn.execute("INSERT INTO quota_reports VALUES (?, ?, ?, ?, ?)",
                                      (source_id, provider, model, variant, row["terminal_id"]))
                for seq, fingerprint in enumerate(value["seen"]):
                    self.conn.execute("INSERT INTO quota_seen VALUES (?, ?, ?)", (source_id, seq, fingerprint))
        for source_id, identities in unresolved.items():
            if source_id not in sources:
                raise ValueError(f"unresolved quota source {source_id!r} has no source record")
            for identity in identities:
                self.conn.execute("INSERT INTO quota_unresolved VALUES (?, ?)", (source_id, identity))
        probe = state.get("probe")
        if probe is not None:
            if set(probe) - {"model", "generation", "session_id", "turn_id", "due_at", "phase", "submit_intent",
                             "failures"}:
                raise ValueError("unknown quota probe fields")
            provider, model, variant = _triple(probe["model"])
            self.conn.execute("INSERT INTO quota_probe (id, provider, model, variant, generation, session_id, turn_id, "
                              "due_at, phase, submit_intent, failures) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (provider, model, variant, probe["generation"], probe["session_id"],
                               probe["turn_id"], probe["due_at"], probe["phase"],
                               int(probe.get("submit_intent", 0)), int(probe.get("failures", 0))))
        blocked = bool(state.get("legacy_blocked"))
        if blocked != ("legacy" in state):
            raise ValueError("legacy_blocked must match the presence of the legacy record")
        if blocked:
            legacy = state["legacy"]
            if not isinstance(legacy, dict) or set(legacy) != {"until", "failures", "recorded_at"}:
                raise ValueError("legacy quota record must be {until, failures, recorded_at}")
            self.conn.execute("INSERT INTO quota_legacy VALUES (1, ?, ?, ?)",
                              (legacy["until"], legacy["failures"], legacy["recorded_at"]))

    def load_quota(self) -> dict:
        """Quota state inside this transaction: used by read-modify-write (``save_quota`` after it)."""
        return _load_quota(self.conn)

    def load_budget(self) -> dict:
        """GitHub budget snapshot inside this transaction (read-modify-write counterpart of ``Store.load_budget``)."""
        return _load_budget(self.conn)

    def save_budget(self, snapshot: dict) -> None:
        """Replace the GitHub budget tables, including the ``saved_at`` singleton when the snapshot carries one.

        The whole snapshot is validated and converted before the first DELETE, so a bad snapshot raises
        ValueError and leaves the previous rows untouched (no partial rows).
        """
        if not isinstance(snapshot, dict):
            raise ValueError("github budget snapshot must be an object")
        try:
            saved = None if "saved_at" not in snapshot else float(snapshot["saved_at"])
            resources = [(name, res.get("limit"), res["remaining"], res.get("reset"), res["observed_at"])
                         for name, res in snapshot.get("resources", {}).items()]
            cooldowns = [(name, cooldown["until"], cooldown["reason"])
                         for name, cooldown in snapshot.get("cooldowns", {}).items()]
            failures = [(name, int(count)) for name, count in snapshot.get("failures", {}).items()]
            usage = [(project, int(hour), field, int(count))
                     for project, hours in snapshot.get("counters", {}).items()
                     for hour, buckets in hours.items()
                     for field, count in buckets.items()]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"malformed github budget snapshot: {exc}") from exc
        for table in ("github_budget", "github_usage", "github_failures", "github_cooldowns", "github_resources"):
            self.conn.execute(f"DELETE FROM {table}")
        if saved is not None:
            self.conn.execute("INSERT INTO github_budget VALUES (1, ?)", (saved,))
        self.conn.executemany("INSERT INTO github_resources VALUES (?, ?, ?, ?, ?)", resources)
        self.conn.executemany("INSERT INTO github_cooldowns VALUES (?, ?, ?)", cooldowns)
        self.conn.executemany("INSERT INTO github_failures VALUES (?, ?)", failures)
        self.conn.executemany("INSERT INTO github_usage VALUES (?, ?, ?, ?)", usage)
