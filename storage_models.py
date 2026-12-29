"""Native agent models: the per-role model rows and the persisted model catalog.

The ``read_*`` functions open the database read-only by path, because the managed runtime and the web service read these
rows before the controller has ever activated the database.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from storage_connection import BUSY_TIMEOUT_MS, StorageError, Writes

ROLES = ("orchestrator", "fixer", "oracle", "designer", "explorer")
ROLE_MODEL_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+")
ROLE_VARIANT_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
# meta.import_summary key: the roles the one-time Oh My OpenCode Slim import still owes (issue #333). Absent when no import
# is owed. Set in the transaction that makes the import owed; removed by the import's own transaction.
ROLE_IMPORT_KEY = "role_import_pending"


def _load_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT import_summary FROM meta WHERE id = 1").fetchone()
    return {} if row is None else json.loads(row[0])


def _store_summary(conn: sqlite3.Connection, summary: dict[str, Any]) -> None:
    updated = conn.execute("UPDATE meta SET import_summary = ? WHERE id = 1",
                           (json.dumps(summary, sort_keys=True, default=str),)).rowcount
    if updated != 1:  # a marker that cannot be recorded must not let the import be silently lost
        raise StorageError("controller.db has no meta row; the role import cannot be recorded")


def mark_role_import_owed(conn: sqlite3.Connection) -> None:
    """Mark the one-time role import as owed, in the caller's open transaction. An existing marker is kept as it is."""
    summary = _load_summary(conn)
    if ROLE_IMPORT_KEY not in summary:
        summary[ROLE_IMPORT_KEY] = list(ROLES)
        _store_summary(conn, summary)


class ModelWrites(Writes):
    """Operations of ``storage.Tx`` on role models, the owed role import and the model catalog."""

    def set_role_model(self, role: str, model: str | None, variant: str | None = None) -> None:
        """Set (or, with ``model`` None, clear) the model and reasoning variant of one native agent role.

        Any write settles the role's owed import, so an operator's choice (or clear) is never overwritten or restored later.
        """
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        if model is None:
            self.conn.execute("DELETE FROM role_models WHERE role = ?", (role,))
        else:
            if not ROLE_MODEL_RE.fullmatch(model):
                raise ValueError(f"model must be provider/model: {model!r}")
            if variant is not None and not ROLE_VARIANT_RE.fullmatch(variant):
                raise ValueError(f"invalid variant {variant!r}")
            self.conn.execute("INSERT INTO role_models(role, model, variant, updated_at) VALUES (?, ?, ?, ?) "
                              "ON CONFLICT(role) DO UPDATE SET model = excluded.model, variant = excluded.variant, "
                              "updated_at = excluded.updated_at", (role, model, variant, time.time()))
        self._settle_owed_role(role)

    def role_import_owed(self) -> list[str] | None:
        """The roles the one-time import still owes, or None when no import is owed."""
        owed = _load_summary(self.conn).get(ROLE_IMPORT_KEY)
        return None if owed is None else list(owed)

    def finish_role_import(self) -> None:
        """Drop the marker: the import has run (or had nothing to read), so it is never owed again."""
        summary = _load_summary(self.conn)
        if summary.pop(ROLE_IMPORT_KEY, None) is not None:
            _store_summary(self.conn, summary)

    def _settle_owed_role(self, role: str) -> None:
        """Take one role out of the owed list: an operator's write of it wins over the import."""
        summary = _load_summary(self.conn)
        owed = summary.get(ROLE_IMPORT_KEY)
        if owed is None or role not in owed:
            return
        remaining = [name for name in owed if name != role]
        if remaining:
            summary[ROLE_IMPORT_KEY] = remaining
        else:
            del summary[ROLE_IMPORT_KEY]
        _store_summary(self.conn, summary)

    def model_entry(self, provider: str, model: str) -> dict | None:
        """The persisted normalized metadata of one catalog model (None when the catalog has no such row)."""
        row = self.conn.execute("SELECT data FROM model_catalog WHERE provider = ? AND model = ?",
                                (provider, model)).fetchone()
        return None if row is None else json.loads(row[0])

    def replace_model_catalog(self, rows: dict) -> None:
        """Replace the whole catalog with the rows of one refresh (the managed custom models and the runtime listing,
        built by the caller). model_aliases is never touched here: an alias record is dropped only by its own model's
        delete or replacement, or its provider's removal.

        rows: {(provider, model): normalized metadata}."""
        self.conn.execute("DELETE FROM model_catalog")
        now = time.time()
        for (provider, model), data in rows.items():
            self.conn.execute("INSERT INTO model_catalog(provider, model, data, refreshed_at) VALUES (?, ?, ?, ?)",
                              (provider, model, json.dumps(data, sort_keys=True), now))

    def put_model(self, provider: str, model: str, data: dict[str, Any],
                  alias_of: tuple[str, str] | None = None) -> None:
        """Store one custom model's normalized metadata. alias_of=(source_provider, source_model) records the copy."""
        self.conn.execute("INSERT INTO model_catalog(provider, model, data, refreshed_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(provider, model) DO UPDATE SET data = excluded.data, "
                          "refreshed_at = excluded.refreshed_at",
                          (provider, model, json.dumps(data, sort_keys=True), time.time()))
        if alias_of is None:
            self.conn.execute("DELETE FROM model_aliases WHERE provider = ? AND model = ?", (provider, model))
            return
        self.conn.execute("INSERT INTO model_aliases(provider, model, source_provider, source_model, updated_at) "
                          "VALUES (?, ?, ?, ?, ?) ON CONFLICT(provider, model) DO UPDATE SET "
                          "source_provider = excluded.source_provider, source_model = excluded.source_model, "
                          "updated_at = excluded.updated_at",
                          (provider, model, alias_of[0], alias_of[1], time.time()))

    def delete_model(self, provider: str, model: str) -> None:
        """Forget one model's catalog row and its alias record (the managed config entry is removed by the caller)."""
        self.conn.execute("DELETE FROM model_catalog WHERE provider = ? AND model = ?", (provider, model))
        self.conn.execute("DELETE FROM model_aliases WHERE provider = ? AND model = ?", (provider, model))

    def delete_provider_models(self, provider: str) -> None:
        """Forget every catalog row and alias record of one removed provider."""
        self.conn.execute("DELETE FROM model_catalog WHERE provider = ?", (provider,))
        self.conn.execute("DELETE FROM model_aliases WHERE provider = ?", (provider,))


def read_role_models(path: str | os.PathLike[str]) -> dict[str, dict[str, str | None]]:
    """{role: {"model": ..., "variant": ... or None}} from a read-only open. {} when the database is missing,
    still schema 1 (no table) or unreadable: the runtime works before the controller has ever activated it."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return {}
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'role_models'").fetchone()
        if present is None:
            return {}
        rows = conn.execute("SELECT role, model, variant FROM role_models").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return {role: {"model": model, "variant": variant} for role, model, variant in rows}


def read_role_models_checked(path: str | os.PathLike[str]) -> dict[str, dict[str, str | None]] | None:
    """Like read_role_models, but None when the rows cannot be known: the database is missing, unreadable, or still
    schema 1 (no role_models table, so the import has not run). An empty dict means the table exists and has no rows.
    Read-only; used by status, which must not report every role unassigned for a database it could not read."""
    path = Path(path)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return None
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'role_models'").fetchone()
        if present is None:
            return None
        rows = conn.execute("SELECT role, model, variant FROM role_models").fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return {role: {"model": model, "variant": variant} for role, model, variant in rows}


def read_model_catalog(path: str | os.PathLike[str]) -> dict[tuple[str, str], dict[str, Any]]:
    """{(provider, model): normalized metadata + "refreshed_at"} from a read-only open. {} when the database is missing,
    below schema 4 (no table) or unreadable: the catalog is empty until the runtime has been refreshed."""
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error:
        return {}
    try:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_catalog'").fetchone()
        if present is None:
            return {}
        rows = conn.execute(
            "SELECT c.provider, c.model, c.data, c.refreshed_at, a.source_provider, a.source_model "
            "FROM model_catalog c LEFT JOIN model_aliases a ON a.provider = c.provider AND a.model = c.model"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    out = {}
    for provider, model, data, refreshed_at, src_provider, src_model in rows:
        try:
            alias_of = f"{src_provider}/{src_model}" if src_provider is not None else None
            out[(provider, model)] = {**json.loads(data), "alias_of": alias_of, "refreshed_at": refreshed_at}
        except ValueError:
            continue
    return out
