"""Import of the v1.0.0 / main JSON state files into one open transaction, and their retirement.

Authoritative files are strict: malformed input raises ImportRefused naming the path. Cache files are dropped with a
note. Nothing here opens or publishes a database: ``storage.activate`` and ``storage.dry_run_import`` do that.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Literal, cast

from storage_connection import DB_NAME, ImportRefused
from storage_executions import MARKER_FIELDS
from storage_releases import ReleaseCoordinator
from storage_schema import EXECUTION_STATUS, PHASES_RELEASE, PHASES_TASK
from storage_tasks import CHECKPOINT_COLUMNS, REVIEW_EVIDENCE_KEY, REVIEW_NEGATIVE_KEYS, Checkpoint, Recovery
from storage_transaction import Tx

LOG = logging.getLogger("autocontroller.storage")

REVIEW_MIGRATION_NOTE = ("Migrated from the former standalone review stage. Reconcile the "
                         "current PR and any previous reviewer findings in its history/"
                         "session logs. Perform a fresh independent `oracle` review "
                         "inside the main orchestrator workflow, resolving real blockers "
                         "through `fixer` before returning.")
LEGACY_CHECKPOINT_DROP = ("settled_blocker", "agent_blocked_reason", "reviewed_sha", "reviewed_at")
RESTORE_DROP = ("ready_sha", "review_evidence", "retry_same_task", "agent_completed_phase")
TASK_KINDS = ("selection", "issue", "renovate", "maintenance")
RETRY_KINDS = TASK_KINDS + ("release",)
LEGACY_PHASES = ("review", "release-approval", "release-publish", "release-verify")
RECOVERY_BUDGET_TEXT = "recovery attempts without progress\n"  # ControllerState.BUDGET_FLAG_TEXT in v1.0.0 and main
RELEASE_TYPES = ("FEATURE", "HOTFIX", "MAINTENANCE")
DECISION_OUTCOMES = ("NO_RELEASE", "FEATURE", "HOTFIX", "MAINTENANCE")
COORDINATOR_KEYS = frozenset({"type", "phase", "number", "nonce", "request_nonce", "baseline", "candidate", "tag",
                              "notes", "notes_reconciled", "version_scope", "request", "qualification",
                              "attribution_refused"})
PROJECT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")  # same rule as validate_config in v1.0.0
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")  # same rule as validate_config (OWNER/REPOSITORY)
CONFIG_FILE = "config.json"
# Legacy per-project files (v1.0.0 / main). Retirement deletes only these names; anything else is logged and kept.
LEGACY_PROJECT_FILES = frozenset({
    "cycle.json", "cycle.pending", "retries.json", "recovery.json", "github-cache.json", "worker-backoff.json",
    "notices.json", "unsafe-group.json", "release.json", "release-facts.json", "release-pr-cache.json",
    "selector-idle.json", "bootstrap-complete.json", "memory-grant.json", "memory-interrupt-pending",
    "legacy-workflow-issues-reconciled", "fresh-root-due",
})
LEGACY_GLOBAL_FILES = frozenset({"ai-cooldown.json", "github-api.json", "memory/metrics.json"})


def _read_json_auth(path: Path, expected: type = dict) -> Any:
    """An authoritative legacy JSON file: None when absent; ImportRefused on a symlink, bad JSON or wrong type."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ImportRefused(path, "not a regular file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ImportRefused(path, f"unreadable or invalid JSON ({type(exc).__name__})") from exc
    if not isinstance(data, expected):
        raise ImportRefused(path, f"expected a JSON {expected.__name__}")
    return data


def _read_json_cache(path: Path, notes: list[str], expected: type = dict) -> Any:
    """A cache JSON file: None when absent; malformed or wrong-typed content is dropped with a note."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, expected) or path.is_symlink():
        notes.append(f"dropped malformed cache {path.name}")
        return None
    return data


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_float_like(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _import_checkpoint(project: str, pdir: Path, tx: Tx, summary: dict, *, pending: bool,
                       retries: dict, orphan: bool = False) -> tuple[Checkpoint | None, str | None]:
    """Import cycle.json (authoritative). Returns (checkpoint, retry key to clear from retries.json or None).

    ``retries`` is the already-read retries.json (authoritative); the caller applies the clear key to it.
    """
    path = pdir / "cycle.json"
    cp = _read_json_auth(path)  # parsed legacy JSON: dynamic until the checks below validate its keys
    if cp is None:
        return None, None
    if not isinstance(cp.get("kind"), str) or not isinstance(cp.get("phase"), str):
        raise ImportRefused(path, "checkpoint needs string kind and phase")
    if isinstance(cp.get("number"), bool) or not isinstance(cp.get("number"), int):
        raise ImportRefused(path, "checkpoint number must be an integer")
    if not isinstance(cp.get("url"), str):
        raise ImportRefused(path, "checkpoint url must be a string")
    cp = {k: v for k, v in cp.items() if k not in LEGACY_CHECKPOINT_DROP}
    unknown = set(cp) - set(CHECKPOINT_COLUMNS) - {REVIEW_EVIDENCE_KEY} - set(REVIEW_NEGATIVE_KEYS)
    if unknown:
        raise ImportRefused(path, f"unknown checkpoint keys {sorted(unknown)}")
    clear_key = f"{cp['kind']}:{cp['number']}"
    if cp["phase"] == "release-verify":
        # A tag may already exist: kept as 'code' with a hold the worker refuses, whatever the kind.
        cp["phase"] = "code"
        cp["legacy_hold_reason"] = "release-verify"
        summary["release_verify_holds"] = summary.get("release_verify_holds", 0) + 1
    elif cp["kind"] == "maintenance" or cp["phase"] in ("release-approval", "release-publish"):
        # #127: no tag was pushed before release-verify, so the checkpoint and its retry are dropped
        # without resuming. The drop is reported once per activation through the import summary's notes (the channel
        # every other import drop uses, read back from meta.import_summary), naming the project and what was dropped.
        # The legacy file is left in place; the import never mutates the source state directory.
        summary["dropped_legacy_release"] = summary.get("dropped_legacy_release", 0) + 1
        summary["notes"].append(f"{project}: dropped legacy {cp['kind']} checkpoint in phase {cp['phase']} "
                                f"({cp['kind']}:{cp['number']}) and its retry; no tag was pushed, nothing resumes")
        return None, clear_key
    if cp["phase"] == "review":
        # migrate_legacy_review: fresh independent review in code phase; keep bounded feedback.
        old = str(cp.get("review_feedback") or "").strip()
        cp["phase"] = "code"
        cp["retry_same_task"] = True
        cp["legacy_review_resume"] = pending
        cp["review_feedback"] = (old + "\n" + REVIEW_MIGRATION_NOTE).strip()[-6000:]
        summary["migrated_review"] = summary.get("migrated_review", 0) + 1
        entry = retries.get(clear_key)
        reason = str(entry.get("reason", "")) if isinstance(entry, dict) else ""
        review_clear = clear_key if reason.startswith("Independent review") else None
    else:
        review_clear = None
    # cp is parsed legacy JSON. Above: unknown keys are refused and kind, phase, number and url are type-checked. Other
    # values are not validated here; save_checkpoint's column and CHECK constraints are the remaining guard.
    tx.save_checkpoint(project, cast(Checkpoint, cp), owned=not orphan)
    return cast(Checkpoint, cp), review_clear


def _import_retries(project: str, pdir: Path, checkpoint: Checkpoint | None, tx: Tx, summary: dict,
                    clear_keys: list[str]) -> None:
    """Import retries.json (authoritative). Parked/blocked reconciliation follows migrate_legacy_blockers."""
    path = pdir / "retries.json"
    retries = _read_json_auth(path)
    if retries is None:
        return
    for key in clear_keys:
        retries.pop(key, None)
    cp_key = (checkpoint.get("kind"), checkpoint.get("number")) if checkpoint else None
    for key, entry in retries.items():
        kind, sep, raw = str(key).partition(":")
        if not sep or kind not in RETRY_KINDS or not raw.isdigit() or not isinstance(entry, dict):
            raise ImportRefused(path, f"retry key {key!r} is not kind:number")
        number = int(raw)
        if kind == "release" and number != 0:
            raise ImportRefused(path, f"retry key {key!r}: release entries use release:0")
        failures = entry.get("failures", 0)
        until = entry.get("until", 0)
        if isinstance(failures, bool) or not isinstance(failures, int) or failures < 0:
            raise ImportRefused(path, f"retry {key!r}: failures must be a non-negative integer")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise ImportRefused(path, f"retry {key!r}: until must be a number")
        reason = str(entry.get("reason", ""))[:500]
        hold = bool(entry.get("hold_settled", False))
        held = "parked" in entry or "blocked" in entry
        if "parked" in entry:
            parked = entry["parked"]
            if not isinstance(parked, dict) or (parked.get("kind"), parked.get("number")) != (kind, number):
                # Unusable copy: drop it and make the work due again (migrate_legacy_blockers).
                summary["dropped_parked"] = summary.get("dropped_parked", 0) + 1
                summary.setdefault("notes", []).append(f"{key}: unusable legacy parked copy dropped")
            elif cp_key == (kind, number):
                # Same task as the current checkpoint: the copy is redundant and dropped.
                summary["dropped_parked"] = summary.get("dropped_parked", 0) + 1
            else:
                # parked is parsed legacy JSON (dynamic). The key check below is the guard; the cast is its result.
                restored: dict[str, Any] = {k: v for k, v in parked.items() if k not in RESTORE_DROP and k not in
                                            ("settled_blocker", "agent_blocked_reason")}
                restored["phase"] = "code"
                restored["legacy_restored"] = True
                raw_blocked = entry.get("blocked")
                blocked = raw_blocked if isinstance(raw_blocked, dict) else {}
                reason_text = str(blocked.get("reason") or "")[:300]
                restored["review_feedback"] = (
                    "The previous run reported an obstacle" + (f": {reason_text}" if reason_text else "") + ". "
                    "Continue the same task on the same PR and investigate an alternative authorized "
                    "approach if the obstacle still applies.")
                unknown = set(restored) - set(CHECKPOINT_COLUMNS) - {REVIEW_EVIDENCE_KEY} - set(REVIEW_NEGATIVE_KEYS)
                if unknown:
                    raise ImportRefused(path, f"parked {key!r}: unknown keys {sorted(unknown)}")
                # Only the keys are checked just above; the values are parsed legacy JSON and are not type-checked here.
                tx.save_checkpoint(project, cast(Checkpoint, restored), owned=False)
                summary["parked_imported"] = summary.get("parked_imported", 0) + 1
        if held:
            # Parked/blocked entries are dropped to a plain retry with until=0 (migrate_legacy_blockers).
            until = 0
            summary["held_until_zero"] = summary.get("held_until_zero", 0) + 1
        tx.set_retry(project, kind, number, failures=failures, until=float(until), reason=reason,
                     hold_settled=hold)


def _import_marker(project: str, pdir: Path, checkpoint: Checkpoint | None, tx: Tx, summary: dict,
                   *, orphan: bool = False) -> None:
    """Import cycle.pending (authoritative wrapper marker) as one unreleased execution row."""
    path = pdir / "cycle.pending"
    marker = _read_json_auth(path)
    if marker is None:
        return
    row: dict = {}
    for source, column in MARKER_FIELDS.items():
        if source in marker and marker[source] is not None:
            row[column] = marker[source]
    if row.get("status") not in EXECUTION_STATUS:
        raise ImportRefused(path, f"marker status {row.get('status')!r} is not a known execution status")
    for column in ("session_allocated", "checkpointed_legacy"):
        if column in row:
            row[column] = 1 if row[column] else 0
    for column in ("pid", "resume_attempts"):
        if column in row and (isinstance(row[column], bool) or not isinstance(row[column], int)):
            raise ImportRefused(path, f"marker {column} must be an integer")
    # A v1.0.0 cycle.pending may lack a title: it stays NULL (absent), and the wrapper's title-less branch handles it.
    if not row.get("title"):
        row.pop("title", None)
    row["started_at"] = row.get("started_at") or 0.0
    task = None
    if checkpoint is not None and not orphan:
        task = tx.conn.execute("SELECT t.id FROM tasks t JOIN projects p ON p.id = t.project_id "
                               "WHERE p.name = ? AND p.removed_at IS NULL AND t.owned = 1 "
                               "AND t.finished_at IS NULL", (project,)).fetchone()
    if task is not None:
        row.update(purpose="task", task_id=int(task[0]))
    else:
        row["purpose"] = "legacy"
    tx.insert_execution(project, row)
    summary["markers"] = summary.get("markers", 0) + 1


def _import_recovery(project: str, pdir: Path, tx: Tx, summary: dict) -> None:
    """Import recovery.json (authoritative) onto the owned task it names. fresh-root-due maps to budget/timeout."""
    path = pdir / "recovery.json"
    flag = pdir / "fresh-root-due"
    due: Literal["budget", "timeout"] | None = None
    if flag.is_file() and not flag.is_symlink():
        due = "budget" if flag.read_text(encoding="utf-8") == RECOVERY_BUDGET_TEXT else "timeout"
    record = _read_json_auth(path)
    if record is None:
        if due is not None:
            summary["notes"].append(f"{project}: fresh-root-due without recovery.json dropped")
        return
    task, phase = record.get("task"), record.get("phase")
    evidence, count = record.get("evidence"), record.get("count", 0)
    if not isinstance(task, str) or ":" not in task:
        raise ImportRefused(path, "recovery task must be 'kind:number'")
    if phase not in PHASES_TASK:
        raise ImportRefused(path, "recovery phase is not a task phase")
    if evidence is not None and not (isinstance(evidence, dict) and set(evidence) <= {"head", "status"}
                                     and all(v is None or isinstance(v, str) for v in evidence.values())):
        raise ImportRefused(path, "recovery evidence must be {head, status} or null")
    if not _is_int(count) or count < 0:
        raise ImportRefused(path, "recovery count must be a non-negative integer")
    owned = tx.conn.execute("SELECT t.kind, t.number FROM tasks t JOIN projects p ON p.id = t.project_id "
                            "WHERE p.name = ? AND t.owned = 1 AND t.finished_at IS NULL", (project,)).fetchone()
    if owned is None or f"{owned[0]}:{owned[1]}" != task:
        summary["notes"].append(f"{project}: recovery for {task} has no matching task; dropped")
        return
    # phase, evidence and count were validated above; the payload is built from that validated set.
    tx.set_recovery(project, cast(Recovery, {"phase": phase, "evidence": evidence, "count": count,
                                              "fresh_root_due": due}))
    summary["recovery"] = summary.get("recovery", 0) + 1


def _import_release(project: str, pdir: Path, tx: Tx, summary: dict) -> None:
    """Import release.json (authoritative): the coordinator via save_release and the decision via set_decision."""
    path = pdir / "release.json"
    state = _read_json_auth(path)
    if state is None:
        return
    if set(state) - {"coordinator", "decision"}:
        raise ImportRefused(path, f"unknown release.json keys {sorted(set(state) - {'coordinator', 'decision'})}")
    decision = state.get("decision")
    if decision is not None:
        if (not isinstance(decision, dict) or set(decision) != {"key", "outcome", "facts"}
                or not isinstance(decision["key"], str) or decision["outcome"] not in DECISION_OUTCOMES
                or not isinstance(decision["facts"], dict)):
            raise ImportRefused(path, "decision must be {key, outcome, facts}")
        tx.set_decision(project, facts_key=decision["key"], outcome=decision["outcome"], facts=decision["facts"])
        summary["decisions"] = summary.get("decisions", 0) + 1
    coord = state.get("coordinator")
    if coord is None:
        return
    if not isinstance(coord, dict) or set(coord) - COORDINATOR_KEYS:
        raise ImportRefused(path, "coordinator must be an object with known keys")
    if (coord.get("type") not in RELEASE_TYPES or coord.get("phase") not in PHASES_RELEASE
            or not isinstance(coord.get("nonce"), str) or not coord["nonce"]):
        raise ImportRefused(path, "coordinator needs type, phase and nonce")
    number = coord.get("number")
    if number is not None and (not _is_int(number) or number <= 0):
        raise ImportRefused(path, "coordinator number must be a positive integer or null")
    scope = coord.get("version_scope", [])
    if not isinstance(scope, list) or any(not _is_int(n) or n <= 0 for n in scope):
        raise ImportRefused(path, "version_scope must be a list of positive integers")
    request = coord.get("request")
    if request is not None and (not isinstance(request, dict) or not isinstance(request.get("created_at"), str)):
        raise ImportRefused(path, "request needs created_at as ISO text")
    body = {k: v for k, v in coord.items() if k != "version_scope"}
    # Checked above: known keys only; type, phase and a non-empty nonce; number null or a positive integer; version_scope;
    # request (when present) with created_at text. Not checked: tag and the other optional keys. An absent tag or number
    # is stored as NULL, although ReleaseCoordinator declares tag and number Required.
    tx.save_release(project, cast(ReleaseCoordinator, body), scope=scope)
    summary["releases"] = summary.get("releases", 0) + 1


def _import_runtime(project: str, pdir: Path, tx: Tx, summary: dict) -> None:
    """Import runtime files: bootstrap/unsafe/grant (authoritative), flags, and caches (malformed dropped)."""
    fields: dict = {}
    bootstrap = _read_json_auth(pdir / "bootstrap-complete.json")
    if bootstrap is not None:
        commit = bootstrap.get("commit")
        if (not _is_int(bootstrap.get("issue")) or not isinstance(bootstrap.get("version"), str)
                or not isinstance(commit, str) or len(commit) != 40
                or any(c not in "0123456789abcdef" for c in commit)):
            raise ImportRefused(pdir / "bootstrap-complete.json", "needs issue int, version str, 40-hex commit")
        fields.update(bootstrap_issue=bootstrap["issue"], bootstrap_version=bootstrap["version"],
                      bootstrap_commit=commit)
    unsafe = _read_json_auth(pdir / "unsafe-group.json")
    if unsafe is not None:
        if not _is_int(unsafe.get("pgid")) or not isinstance(unsafe.get("boot_id"), str):
            raise ImportRefused(pdir / "unsafe-group.json", "needs pgid int and boot_id str")
        fields.update(unsafe_pgid=unsafe["pgid"], unsafe_boot_id=unsafe["boot_id"])
    if (pdir / "memory-interrupt-pending").exists():
        fields["memory_interrupt_pending"] = 1
    if (pdir / "legacy-workflow-issues-reconciled").exists():
        fields["legacy_workflow_reconciled"] = 1
    grant = _read_json_auth(pdir / "memory-grant.json")
    if grant is not None:
        tx.set_memory_grant(project, _grant_from_legacy(pdir / "memory-grant.json", grant, project))
        summary["grants"] = summary.get("grants", 0) + 1
    notes = summary["notes"]
    idle = _read_json_cache(pdir / "selector-idle.json", notes)
    if isinstance(idle, dict) and isinstance(idle.get("signature"), dict) and _is_float_like(idle.get("review_after")):
        fields.update(selector_signature=json.dumps(idle["signature"], sort_keys=True),
                      selector_review_after=float(idle["review_after"]))
    if fields:
        tx.set_runtime(project, fields)
    backoff = _read_json_cache(pdir / "worker-backoff.json", notes)
    if isinstance(backoff, dict) and _is_int(backoff.get("failures")) and _is_float_like(backoff.get("until")):
        tx.set_backoff(project, failures=backoff["failures"], until=float(backoff["until"]),
                       reason=str(backoff.get("reason", ""))[:400])
    notices = _read_json_cache(pdir / "notices.json", notes)
    if isinstance(notices, dict):
        for key, record in notices.items():
            if (isinstance(record, dict) and isinstance(record.get("message"), str)
                    and _is_float_like(record.get("at"))):
                tx.set_notice(project, str(key), record["message"], at=float(record["at"]))
    for cache, name in (("release-facts.json", "facts"), ("release-pr-cache.json", "pr")):
        payload = _read_json_cache(pdir / cache, notes)
        if payload is not None:
            tx.set_cache(project, name, payload, at=(pdir / cache).stat().st_mtime)


def _grant_from_legacy(path: Path, grant: dict, project: str) -> dict:
    """Validate memory-grant.json (authoritative); the token is kept verbatim."""
    required = {"token": str, "repo": str, "kind": str, "number": int}
    for key, kind in required.items():
        if not isinstance(grant.get(key), kind) or isinstance(grant.get(key), bool):
            raise ImportRefused(path, f"memory grant {key} is missing or malformed")
    if grant["kind"] not in RETRY_KINDS or not grant["token"]:
        raise ImportRefused(path, "memory grant kind or token is invalid")
    return {"token": grant["token"], "repo": grant["repo"], "kind": grant["kind"], "number": grant["number"],
            "used": grant.get("used", 0), "queries": grant.get("queries", []),
            "returned": grant.get("returned", []), "records": grant.get("records", 0),
            "feedback": grant.get("feedback", 0)}


def _config_projects(config: dict) -> tuple[dict, list[str]]:
    """Config entries to register, plus notes for disabled entries that were not registered.

    Returns (name -> (entry, checkout) for every registered entry, notes). Enabled entries are strict: malformed or
    duplicate input refuses with ImportRefused. A disabled entry that is well-formed (name, repo, directory) and
    clashes with nothing registered before it (name, repo case-insensitive, resolved checkout) is registered as an
    active row, so its legacy state resumes when it is re-enabled. Any other disabled entry is skipped with a note;
    its state directory then follows the orphan path. Never a bare KeyError or IntegrityError.
    """
    found: dict = {}
    repos: dict = {}
    checkouts: dict = {}
    notes: list[str] = []
    projects = config.get("projects", [])
    if not isinstance(projects, list):
        raise ImportRefused(CONFIG_FILE, "projects is not a list")
    # Enabled entries are registered first, so a disabled entry can never clash with one by being seen first.
    def is_enabled(item: tuple[int, Any]) -> bool:
        return not isinstance(item[1], dict) or bool(item[1].get("enabled", True))
    ordered = sorted(enumerate(projects), key=lambda item: not is_enabled(item))
    for index, entry in ordered:
        if not isinstance(entry, dict):
            raise ImportRefused(CONFIG_FILE, f"projects[{index}] is not an object")
        enabled = entry.get("enabled", True)
        missing = [key for key in ("name", "repo", "directory") if not entry.get(key)]
        if enabled:
            if missing:
                raise ImportRefused(CONFIG_FILE, f"projects[{index}] is enabled but lacks {', '.join(missing)}")
            name, repo = str(entry["name"]), str(entry["repo"])
            checkout = str(Path(str(entry["directory"])).expanduser().resolve())
            if name in found:
                raise ImportRefused(CONFIG_FILE, f"project name {name!r} is enabled more than once")
            if repo.lower() in repos:
                raise ImportRefused(CONFIG_FILE, f"repository {repo!r} is enabled for more than one project")
            if checkout in checkouts:
                raise ImportRefused(CONFIG_FILE, f"checkout {checkout!r} is enabled for more than one project")
        else:
            if missing:
                notes.append(f"config.json projects[{index}]: disabled and lacks {', '.join(missing)}; not registered")
                continue
            if not isinstance(entry["name"], str) or not PROJECT_NAME_RE.fullmatch(entry["name"]):
                notes.append(f"config.json projects[{index}]: disabled and its name is not a valid project name; "
                             "not registered")
                continue
            if not isinstance(entry["repo"], str) or not REPO_RE.fullmatch(entry["repo"]):
                notes.append(f"config.json projects[{index}] ({entry['name']}): disabled and its repo is not "
                             "OWNER/REPOSITORY; not registered")
                continue
            name, repo = entry["name"], entry["repo"]
            try:
                checkout = str(Path(str(entry["directory"])).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                notes.append(f"config.json projects[{index}] ({name}): disabled with an unusable directory; not registered")
                continue
            if name in found:
                notes.append(f"config.json projects[{index}] ({name}): disabled; name already registered; not registered")
                continue
            if repo.lower() in repos:
                notes.append(f"config.json projects[{index}] ({name}): disabled; repository {repo!r} already registered "
                             f"for {repos[repo.lower()]!r}; not registered")
                continue
            if checkout in checkouts:
                notes.append(f"config.json projects[{index}] ({name}): disabled; checkout {checkout!r} already registered "
                             f"for {checkouts[checkout]!r}; not registered")
                continue
        found[name] = (entry, checkout)
        repos[repo.lower()] = name
        checkouts[checkout] = name
    return found, notes


def import_projects(state_dir: Path, config: dict, tx: Tx) -> dict:
    """Import every ``state_dir/projects/<name>`` directory into ``tx``. Returns a summary (counts, notes; no tokens).

    Authoritative malformed files raise ImportRefused naming the path. Enabled config projects are imported active;
    disabled entries are not imported (their state directories are orphans). A directory whose name is not in
    config is imported with a placeholder repo and retired.
    """
    state_dir = Path(state_dir)
    summary: dict = {"projects": 0, "orphans": 0, "notes": []}
    registered, skip_notes = _config_projects(config)
    summary["notes"].extend(skip_notes)
    entries = {name: entry for name, (entry, _checkout) in registered.items()}
    root = state_dir / "projects"
    names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()) if root.is_dir() else []
    for name, (entry, checkout) in registered.items():
        try:
            tx.upsert_project({"name": name, "repo": str(entry["repo"]), "checkout": checkout,
                               "board_owner": entry.get("project_owner"), "board_number": entry.get("project_number")})
        except sqlite3.IntegrityError as exc:  # backstop: a schema CHECK or UNIQUE the validation above did not cover
            raise ImportRefused(CONFIG_FILE, f"project {name!r} cannot be registered: {exc}") from exc
        summary["projects"] += 1
    for name in names:
        pdir = root / name
        orphan = name not in entries
        if orphan and not PROJECT_NAME_RE.fullmatch(name):
            summary["notes"].append(f"{name[:80]}: state directory name is not a valid project name; skipped")
            continue
        if orphan:
            tx.upsert_project({"name": name, "repo": f"unknown/{name}", "checkout": str(pdir)})
            summary["orphans"] += 1
            summary["notes"].append(f"{name}: state directory not in config; imported and retired")
        pending = (pdir / "cycle.pending").exists()
        retries_before = _read_json_auth(pdir / "retries.json") or {}
        checkpoint, review_clear = _import_checkpoint(name, pdir, tx, summary, pending=pending,
                                                      retries=retries_before, orphan=orphan)
        clear_keys = [review_clear] if review_clear else []
        _import_retries(name, pdir, checkpoint, tx, summary, clear_keys)
        _import_marker(name, pdir, checkpoint, tx, summary, orphan=orphan)
        _import_release(name, pdir, tx, summary)
        _import_recovery(name, pdir, tx, summary)
        _import_runtime(name, pdir, tx, summary)
        if orphan:
            tx.retire_project(name)
    return summary


def import_globals(state_dir: Path, tx: Tx, summary: dict) -> None:
    """Import state-wide files: AI quota (authoritative), GitHub budget and memory counters (cache, dropped if bad)."""
    state_dir = Path(state_dir)
    quota_path = state_dir / "ai-cooldown.json"
    raw = _read_json_auth(quota_path, expected=object)
    if raw is not None:
        import ai_quota  # lazy: ai_quota imports storage, so a module-level import here would be a cycle
        if isinstance(raw, dict) and raw.get("schema") != 1 and "reason" in raw:
            # v1.0.0 quota_pause writes a human-readable reason; quota_legacy has no column for it.
            raw = {k: v for k, v in raw.items() if k != "reason"}
            summary["notes"].append("ai-cooldown.json: legacy 'reason' dropped (no storage column)")
        try:
            state = ai_quota.validate_state(raw, legacy_ok=True)
            # A pending record from before pending_sources existed has no trustworthy scope. The JSON gate kept
            # that obligation as the unknown scope (ai_quota._bump_generation); a relational row cannot tell
            # "absent" from "empty", so import it as the explicit unknown scope to keep the fail-closed rule.
            for record in state.get("models", {}).values():
                if "pending_sources" not in record and ai_quota._pending(record):
                    record["pending_sources"] = [ai_quota.UNKNOWN_PENDING_SOURCE]
            probe = state.get("probe")
            if probe is not None and probe.get("phase") == "observe" and not probe.get("submit_intent"):
                # Same rule as the schema 5 migration: nothing was sent, so the next attempt gets new identities.
                probe.update(phase="idle", due_at=0.0)
            tx.save_quota(state)
        except ValueError as exc:
            raise ImportRefused(quota_path, f"quota state refused: {exc}") from exc
        summary["quota"] = "legacy" if state.get("legacy_blocked") and "legacy" in state else "current"
    notes = summary["notes"]
    budget = _read_json_cache(state_dir / "github-api.json", notes)
    if isinstance(budget, dict):
        try:
            tx.save_budget(budget)
            summary["budget"] = True
        except (KeyError, TypeError, ValueError, AttributeError):
            notes.append("dropped malformed cache github-api.json")
    counters = _read_json_cache(state_dir / "memory" / "metrics.json", notes)
    if isinstance(counters, dict):
        if all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in counters.values()):
            tx.add_memory_counters({str(k): v for k, v in counters.items()})
            summary["memory_counters"] = len(counters)
        else:
            notes.append("dropped malformed cache memory/metrics.json")


def import_legacy(state_dir: Path, config: dict, tx: Tx) -> dict:
    """Import all v1.0.0 / main JSON state (projects, then globals). Returns counts and notes; never tokens."""
    summary = import_projects(state_dir, config, tx)
    import_globals(state_dir, tx, summary)
    return summary


def _legacy_present(state_dir: Path) -> bool:
    """True when any v1.0.0 / main authoritative or cache file exists under the state directory."""
    names = ("ai-cooldown.json", "github-api.json", "memory/metrics.json")
    if any((state_dir / name).exists() for name in names):
        return True
    root = state_dir / "projects"
    return root.is_dir() and any(p.is_dir() for p in root.iterdir())


def retire_legacy(state_dir: str | os.PathLike[str]) -> list[str]:
    """Delete the known legacy JSON files and nothing else. Unknown files are logged and kept. Returns deleted paths.

    Called by the controller only after a successful activation (or on startup of an already-active database), never
    before the database is published. Project directories are never removed.
    """
    state_dir = Path(state_dir)
    deleted: list[str] = []
    logged: list[str] = []
    for name in sorted(LEGACY_GLOBAL_FILES):
        path = state_dir / name
        if path.is_file() and not path.is_symlink():
            path.unlink()
            deleted.append(str(path))
    root = state_dir / "projects"
    for pdir in sorted(root.iterdir()) if root.is_dir() else []:
        if not pdir.is_dir() or pdir.is_symlink():
            continue
        for path in sorted(pdir.iterdir()):
            if path.name in LEGACY_PROJECT_FILES and path.is_file() and not path.is_symlink():
                path.unlink()
                deleted.append(str(path))
            elif path.name not in LEGACY_PROJECT_FILES and not path.name.startswith(DB_NAME):
                logged.append(str(path))
    for kept in logged:
        LOG.warning("retire_legacy: keeping unknown file %s", kept)
    return deleted
