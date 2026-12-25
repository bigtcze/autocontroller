"""Release persistence: the release coordinator with its evidence and scope, the release decision and the release caches."""
from __future__ import annotations

import json
import time
from typing import Any, Literal, Required, TypedDict

from storage_connection import Reads, StaleState, Writes, _rowid

ReleasePhase = Literal["create", "prepare", "qualify", "approval", "publish", "verify"]
ReleaseType = Literal["FEATURE", "HOTFIX", "MAINTENANCE"]


class Qualification(TypedDict):
    sha: str | None
    run_id: int | None
    dispatched_at: float | None


class Request(TypedDict, total=False):
    id: int | None
    created_at: str | None
    tag: str | None
    sha: str | None
    author_id: int | None  # the writer stores it; load_release does not read it back (no controller writes it)


class AttributionRefusal(TypedDict, total=False):
    baseline: str | None
    candidate: str | None
    unattributed: list[str]
    verified_main: str | None


class ReleaseCoordinator(TypedDict, total=False):
    """The controller's release coordinator. type, phase, number, nonce and tag are always written (tag/number None
    until set); every other key is optional, and an unset column is an absent key."""
    type: Required[ReleaseType]
    phase: Required[ReleasePhase]
    number: Required[int | None]
    nonce: Required[str]
    tag: Required[str | None]
    revision: int
    request_nonce: str | None
    baseline: str | None
    candidate: str | None
    notes: str
    notes_reconciled: str
    qualification: Qualification
    request: Request | None
    attribution_refused: AttributionRefusal
    version_scope: list[int]


class ReleaseReads(Reads):
    """Read operations of ``storage.Store`` on releases."""

    def load_release(self, project: str) -> ReleaseCoordinator | None:
        """The unfinished release for ``project`` in the controller's coordinator shape, or None."""
        conn = self._conn()
        row = conn.execute("SELECT r.id, r.type, r.phase, r.number, r.nonce, r.request_nonce, r.baseline, "
                           "r.candidate, r.tag, r.notes, r.notes_reconciled, r.revision FROM releases r "
                           "JOIN projects p ON p.id = r.project_id WHERE p.name = ? AND p.removed_at IS NULL AND r.finished_at IS NULL",
                           (project,)).fetchone()
        if row is None:
            return None
        rid = row[0]
        # Only keys the controller set come back: an unset column is an absent key, never None (code tests "x" in coord).
        # The controller always writes number and tag (None until set); its other keys are optional.
        coord: ReleaseCoordinator = {"type": row[1], "phase": row[2], "number": row[3], "nonce": row[4],
                                    "tag": row[8], "revision": row[11]}
        if row[5] is not None:
            coord["request_nonce"] = row[5]
        if row[6] is not None:
            coord["baseline"] = row[6]
        if row[7] is not None:
            coord["candidate"] = row[7]
        if row[9] is not None:
            coord["notes"] = row[9]
        if row[10] is not None:
            coord["notes_reconciled"] = row[10]
        # The controller creates every coordinator with qualification and request (f8d38da:2319), so both are always returned.
        coord["qualification"] = {"sha": None, "run_id": None, "dispatched_at": None}
        coord["request"] = None
        coord["version_scope"] = [int(n) for (n,) in conn.execute(
            "SELECT pr_number FROM release_scope WHERE release_id = ? ORDER BY pr_number", (rid,))]
        for kind, sha, run_id, dispatched, comment, _author, created, tag, base, cand, verified, unattr in conn.execute(
                "SELECT kind, sha, run_id, dispatched_at, comment_id, author_id, created_at, tag, baseline, candidate, "
                "verified_main, unattributed FROM release_evidence WHERE release_id = ?", (rid,)):
            if kind == "qualification":
                coord["qualification"] = {"sha": sha, "run_id": run_id, "dispatched_at": dispatched}
            elif kind == "request":
                coord["request"] = {"id": comment, "created_at": created, "tag": tag, "sha": sha}
            else:
                refusal: AttributionRefusal = {"baseline": base, "candidate": cand,
                                               "unattributed": json.loads(unattr) if unattr else []}
                if verified is not None:  # the controller sets verified_main only when it verified one
                    refusal["verified_main"] = verified
                coord["attribution_refused"] = refusal
        return coord

    def load_decision(self, project: str) -> dict | None:
        row = self._conn().execute("SELECT d.facts_key, d.outcome, d.facts FROM release_decisions d "
                                   "JOIN projects p ON p.id = d.project_id WHERE p.name = ? AND p.removed_at IS NULL", (project,)).fetchone()
        if row is None:
            return None
        return {"key": row[0], "outcome": row[1], "facts": json.loads(row[2])}

    def load_cache(self, project: str, name: str) -> Any:
        """A cached payload (``facts`` or ``pr``) as stored, or None."""
        row = self._conn().execute(
            "SELECT c.payload FROM release_cache c JOIN projects p ON p.id = c.project_id "
            "WHERE p.name = ? AND p.removed_at IS NULL AND c.name = ?", (project, name)).fetchone()
        return None if row is None else json.loads(row[0])


class ReleaseWrites(Writes):
    """Write operations of ``storage.Tx`` on releases."""

    def save_release(self, project: str, coord: ReleaseCoordinator, *, expected_revision: int | None = None,
                     scope: list[int] | None = None) -> int:
        """Write the unfinished release for ``project``. A candidate change resets dependent evidence in this txn.

        ``coord`` uses the controller's keys (type, phase, number, nonce, baseline, candidate, tag, notes,
        notes_reconciled, request_nonce, request, qualification, attribution_refused). Setting a different
        ``candidate`` clears qualification, request, request_nonce and any attribution refusal that did not name
        the new candidate, in the same transaction.
        """
        pid = self._project_id(project)
        now = time.time()
        row = self.conn.execute("SELECT id, revision, candidate FROM releases "
                                "WHERE project_id = ? AND finished_at IS NULL", (pid,)).fetchone()
        if scope is None and "version_scope" in coord:
            scope = list(coord["version_scope"])  # the controller's key; persisted with the coordinator
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO releases (project_id, type, phase, number, nonce, request_nonce, baseline, candidate, "
                "tag, notes, notes_reconciled, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, coord["type"], coord["phase"], coord.get("number"), coord["nonce"],
                 coord.get("request_nonce"), coord.get("baseline"), coord.get("candidate"), coord.get("tag"),
                 coord.get("notes"), coord.get("notes_reconciled"), now))
            release_id = _rowid(cur)
            self._write_release_evidence(release_id, coord)
            self._write_scope(release_id, scope)
            return 0
        release_id, revision, old_candidate = int(row[0]), int(row[1]), row[2]
        if expected_revision is not None and expected_revision != revision:
            raise StaleState(f"release revision {revision} != expected {expected_revision}")
        if old_candidate is not None and coord.get("candidate") != old_candidate:
            # Candidate moved: qualification/request evidence and refusals naming another candidate are stale.
            self.conn.execute("DELETE FROM release_evidence WHERE release_id = ? AND kind IN ('qualification', 'request')",
                              (release_id,))
            refusal = coord.get("attribution_refused")
            keep_refusal = isinstance(refusal, dict) and coord.get("candidate") in (
                refusal.get("candidate"), refusal.get("verified_main"))
            if not keep_refusal:
                self.conn.execute("DELETE FROM release_evidence WHERE release_id = ? AND kind = 'attribution_refusal'",
                                  (release_id,))
            coord = {**coord, "qualification": {"sha": None, "run_id": None, "dispatched_at": None},
                     "request": None, "request_nonce": None}
            if not keep_refusal:
                coord.pop("attribution_refused", None)
        self.conn.execute(
            "UPDATE releases SET type = ?, phase = ?, number = ?, nonce = ?, request_nonce = ?, baseline = ?, "
            "candidate = ?, tag = ?, notes = ?, notes_reconciled = ?, revision = revision + 1 WHERE id = ?",
            (coord["type"], coord["phase"], coord.get("number"), coord["nonce"], coord.get("request_nonce"),
             coord.get("baseline"), coord.get("candidate"), coord.get("tag"), coord.get("notes"),
             coord.get("notes_reconciled"), release_id))
        self._write_release_evidence(release_id, coord)
        if scope is not None:
            self._write_scope(release_id, scope)
        return revision + 1

    def _write_release_evidence(self, release_id: int, coord: ReleaseCoordinator) -> None:
        self.conn.execute("DELETE FROM release_evidence WHERE release_id = ?", (release_id,))
        qual: Qualification = coord.get("qualification") or {"sha": None, "run_id": None, "dispatched_at": None}
        if qual.get("sha") or qual.get("run_id") or qual.get("dispatched_at"):
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, sha, run_id, dispatched_at) "
                              "VALUES (?, 'qualification', ?, ?, ?)",
                              (release_id, qual.get("sha"), qual.get("run_id"), qual.get("dispatched_at")))
        req = coord.get("request")
        if isinstance(req, dict):
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, sha, comment_id, author_id, created_at, tag) "
                              "VALUES (?, 'request', ?, ?, ?, ?, ?)",
                              (release_id, req.get("sha"), req.get("id"), req.get("author_id"),
                               req.get("created_at"), req.get("tag")))
        refusal = coord.get("attribution_refused")
        if isinstance(refusal, dict):
            unattributed = refusal.get("unattributed")
            self.conn.execute("INSERT INTO release_evidence (release_id, kind, baseline, candidate, verified_main, "
                              "unattributed) VALUES (?, 'attribution_refusal', ?, ?, ?, ?)",
                              (release_id, refusal.get("baseline"), refusal.get("candidate"),
                               refusal.get("verified_main"),
                               json.dumps(unattributed) if unattributed is not None else None))

    def _write_scope(self, release_id: int, scope: list[int] | None) -> None:
        if scope is None:
            return
        self.conn.execute("DELETE FROM release_scope WHERE release_id = ?", (release_id,))
        self.conn.executemany("INSERT INTO release_scope (release_id, pr_number) VALUES (?, ?)",
                              [(release_id, int(n)) for n in scope])

    def finish_release(self, project: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("UPDATE releases SET finished_at = ?, revision = revision + 1 "
                          "WHERE project_id = ? AND finished_at IS NULL", (time.time(), pid))

    def set_decision(self, project: str, *, facts_key: str, outcome: str, facts: dict) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO release_decisions (project_id, facts_key, outcome, facts) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(project_id) DO UPDATE SET facts_key = excluded.facts_key, "
                          "outcome = excluded.outcome, facts = excluded.facts",
                          (pid, facts_key, outcome, json.dumps(facts, sort_keys=True)))

    def clear_decision(self, project: str) -> None:
        pid = self._project_id(project)
        self.conn.execute("DELETE FROM release_decisions WHERE project_id = ?", (pid,))

    def set_cache(self, project: str, name: str, payload: Any, *, at: float) -> None:
        pid = self._project_id(project)
        self.conn.execute("INSERT INTO release_cache (project_id, name, payload, updated_at) VALUES (?, ?, ?, ?) "
                          "ON CONFLICT(project_id, name) DO UPDATE SET payload = excluded.payload, "
                          "updated_at = excluded.updated_at",
                          (pid, name, json.dumps(payload, sort_keys=True), float(at)))
