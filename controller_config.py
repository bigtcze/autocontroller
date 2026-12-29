"""Controller configuration: config.json validation, the OpenCode executable and the one-time OMO role import."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

import management
import release_policy as releases
import bootstrap_policy as bootstrap
import storage
import controller_base

# Global numeric keys the controller reads with int(), with the smallest value it runs with. Intervals and timeouts
# must be positive. post_cycle_seconds and ci_poll_seconds may be 0 (tests/e2e_world.py uses 0; the CI poll is
# floored at 30 at its read site). Retention limits may be 0 (keep only the newest log).
GLOBAL_INT_MINIMUMS = {
    "poll_seconds": 1, "post_cycle_seconds": 0, "ci_poll_seconds": 0, "retry_max_seconds": 1,
    "log_keep_count": 0, "log_keep_days": 0, "log_max_bytes": 0, "drain_timeout_seconds": 1,
    "cycle_timeout_seconds": 1, "selection_timeout_seconds": 1,
}


def checked_int(value, key: str, minimum: int, maximum: int | None = None) -> int:
    """The controller's own int() coercion for one numeric setting, plus its range. Bool, None and non-numeric
    values are refused; ControllerError is the one validation error type."""
    try:
        if isinstance(value, bool):
            raise ValueError("bool")
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:  # OverflowError: int(float("inf"))
        # The key name is the operator's own config key, authored here: it is the public text as well.
        raise controller_base.ControllerError(f"{key} must be an integer",
                                              public=f"{key} must be an integer") from exc
    if number < minimum or (maximum is not None and number > maximum):
        bound = f"{minimum}-{maximum}" if maximum is not None else f"at least {minimum}"
        raise controller_base.ControllerError(f"{key} must be {bound}", public=f"{key} must be {bound}")
    return number


def validate_config(config:dict, require_projects:bool=True):
    if not isinstance(config,dict) or not isinstance(config.get("projects"),list):
        raise controller_base.ControllerError("config.json must contain 'projects' array")
    for key,minimum in GLOBAL_INT_MINIMUMS.items():
        if key in config: checked_int(config[key],key,minimum)
    # Optional web section: one rule, owned by management.py (the web service reads the same section).
    if "web" in config:
        try:
            management.validate_web_config(config["web"])
        except management.ManagementError as exc:
            # The web section's own rule is authored (management.validate_web_config): its detail is the public text.
            raise controller_base.ControllerError(str(exc), public=exc.detail) from exc
    # Release source for `autocontroller update`; owner/repo only, never a URL or a flag.
    update_repo=config.get("update_repository","bigtcze/autocontroller")
    if not isinstance(update_repo,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*",update_repo):
        raise controller_base.ControllerError("update_repository must be OWNER/REPOSITORY")
    # Legacy key: release_decision_agent is ignored. The decision call always runs the controller-owned,
    # tool-less agent, so an old config that still sets it loads without effect.
    model=config.get("release_decision_model")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.:-]+",str(model)):
        raise controller_base.ControllerError("release_decision_model must be provider/model without a variant")
    # An authorization: only a real boolean grants it.
    if not isinstance(config.get("standard_upgrades",False),bool):
        raise controller_base.ControllerError("standard_upgrades must be true or false")
    checked_int(config.get("release_decision_timeout_seconds",300),"release_decision_timeout_seconds",30,3600)
    names=set(); repos=set(); dirs=set(); projects=set()
    for p in config["projects"]:
        if not p.get("enabled",True): continue
        for field in ("name","repo","project_owner","project_number","directory"):
            if not p.get(field): raise controller_base.ControllerError(f"Enabled project requires {field}")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}",str(p["name"])):
            raise controller_base.ControllerError("Project name must be a simple identifier (no paths or slashes)")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",str(p["repo"])):
            raise controller_base.ControllerError("Invalid OWNER/REPOSITORY format")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+",str(p.get("required_check","required"))):
            raise controller_base.ControllerError("Invalid required_check name")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",str(p.get("required_workflow","required.yml"))):
            raise controller_base.ControllerError("Invalid required_workflow filename")
        rc=p.get("release")
        if rc is None: rc={}
        if not isinstance(rc,dict): raise controller_base.ControllerError("release must be an object")
        if not isinstance(rc.get("enabled",True),bool): raise controller_base.ControllerError("release.enabled must be true or false")
        if rc.get("enabled",True):
            for f,default in (("maintenance_days",14),("maintenance_min_renovate_prs",3)):
                checked_int(rc.get(f,default),f"release.{f}",1,1000)
            target=rc.get("target_version")
            if target is not None and not releases.version(str(target)):
                raise controller_base.ControllerError("Invalid release.target_version (expected vX.Y.Z)")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",str(rc.get("workflow","release.yml"))):
                raise controller_base.ControllerError("Invalid release.workflow filename")
            qual_wf=rc.get("qualification_workflow")
            if qual_wf is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml",str(qual_wf)):
                raise controller_base.ControllerError("Invalid release.qualification_workflow filename")
            qual_jobs=rc.get("qualification_jobs")
            if qual_jobs is not None and (not isinstance(qual_jobs,list) or not qual_jobs
                                          or not all(isinstance(j,str) and j for j in qual_jobs)):
                raise controller_base.ControllerError("release.qualification_jobs must be a non-empty list of job names")
            if rc.get("strategy","tag_workflow")!="tag_workflow":
                raise controller_base.ControllerError("Only GitHub native tag-triggered release workflow is supported")
            if not isinstance(rc.get("required_assets",[]),list) or not all(isinstance(a,str) for a in rc.get("required_assets",[])):
                raise controller_base.ControllerError("Release required_assets must be a list of strings")
            if not re.fullmatch(r"[A-Za-z0-9 _.:-]{1,50}",str(rc.get("blocker_label",releases.RELEASE_BLOCKER_LABEL))):
                raise controller_base.ControllerError("Invalid release.blocker_label")
            # AutoController's own release workflow and release_artifacts.py always check the canonical label.
            if p["repo"].lower()==update_repo.lower() and str(rc.get("blocker_label",releases.RELEASE_BLOCKER_LABEL))!=releases.RELEASE_BLOCKER_LABEL:
                raise controller_base.ControllerError(f"Release of {update_repo} must use release.blocker_label {releases.RELEASE_BLOCKER_LABEL!r}")
        if p.get("bootstrap_issue") and (int(p["bootstrap_issue"])<1 or bootstrap.parse_version(str(p.get("standard_version"))) is None):
            raise controller_base.ControllerError("Invalid bootstrap issue or standard version")
        project_id=(str(p["project_owner"]).lower(),int(p["project_number"]))
        if p["name"] in names or p["repo"].lower() in repos or p["directory"] in dirs or project_id in projects:
            raise controller_base.ControllerError("Each enabled project must have its OWN GitHub Project, name, repo and checkout")
        names.add(p["name"]);repos.add(p["repo"].lower());dirs.add(p["directory"]);projects.add(project_id)
    if require_projects and not names: raise controller_base.ControllerError("No enabled projects; configure per-project GitHub Projects before activation")


LEGACY_OPENCODE = controller_base.DEFAULT_HOME / ".opencode" / "bin" / "opencode"
OPENCODE_LAUNCHER = "managed_runtime.py"


def is_installed_release() -> bool:
    """True when this controller runs from an installed release: a VERSION file sits beside the code.

    A source checkout has no VERSION file (the same distinction lifecycle.refuse_downgrade uses).
    """
    version = Path(__file__).resolve().parent / "VERSION"
    return version.exists() or version.is_symlink()


def resolve_opencode(config: dict) -> str:
    """The OpenCode executable every controller path runs: the managed launcher beside this file (#118).

    An installed release always runs the launcher. A configured `opencode` is honored only in a source checkout,
    as an explicit test/dev override. In an install any other value is ignored and logged, and the legacy personal
    default (`~/.opencode/bin/opencode`, the operator's own OpenCode) is ignored the same way. Either way an upgraded
    install switches to the launcher without editing config.json. An invalid value fails closed in both cases.
    """
    launcher = str(Path(__file__).resolve().parent / OPENCODE_LAUNCHER)
    configured = config.get("opencode")
    if configured is None:
        return launcher
    if not isinstance(configured, str) or not configured.strip():
        raise controller_base.ControllerError("opencode must be a non-empty path when set")
    resolved = Path(configured).expanduser()
    if resolved == LEGACY_OPENCODE:
        controller_base.LOG.warning("ignoring legacy opencode=%s; using the managed runtime launcher %s", configured, launcher)
        return launcher
    if is_installed_release():
        if resolved == Path(launcher):
            return launcher  # main() stores the launcher back into config; re-resolving it is not a foreign value
        controller_base.LOG.warning("ignoring opencode=%s in an installed release; using the managed runtime launcher %s",
                    configured, launcher)
        return launcher
    return str(resolved)


OMO_CONFIG_NAME = "oh-my-opencode-slim.json"
OMO_PRESET_ENV = "OH_MY_OPENCODE_SLIM_PRESET"


def omo_config_path() -> Path:
    """The operator's Oh My OpenCode Slim config: read-only input for the one-time native role import (#118)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else controller_base.DEFAULT_HOME / ".config"
    return base / "opencode" / OMO_CONFIG_NAME


def omo_role_models(path: Path) -> dict:
    """{role: {"model", "variant"}} for the five native roles, from the active OMO Slim preset.

    Follows OMO's resolution: the preset named by OH_MY_OPENCODE_SLIM_PRESET or `preset` supplies each role's
    fields, and top-level `agents.<role>` fields override them one by one. Only a string `model` in
    provider/model form is imported; an array or invalid model, or an invalid variant, skips that role with a
    log line. A missing file imports nothing. Never writes the file.
    """
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        controller_base.LOG.warning("OMO Slim config not imported: %s is unreadable (%s)", path, exc)
        return {}
    if not isinstance(doc, dict):
        controller_base.LOG.warning("OMO Slim config not imported: %s is not a JSON object", path)
        return {}
    presets = doc.get("presets") if isinstance(doc.get("presets"), dict) else {}
    preset_name = os.environ.get(OMO_PRESET_ENV, "").strip() or doc.get("preset")
    preset = presets.get(preset_name) if isinstance(preset_name, str) else None
    if not isinstance(preset, dict):
        # No preset resolves (none named, or the named one is missing): only top-level agents apply.
        if preset_name:
            controller_base.LOG.warning("OMO Slim preset %r not found in %s; only top-level agents are imported", preset_name, path)
        preset = {}
    if preset.get("extends") is not None:
        controller_base.LOG.warning("OMO Slim preset %r extends another preset; only its own roles are imported", preset_name)
    if isinstance(preset.get("agents"), dict):
        preset = preset["agents"]
    top = doc.get("agents") if isinstance(doc.get("agents"), dict) else {}
    rows = {}
    for role in storage.ROLES:
        sources = [source[role] for source in (preset, top) if role in source]
        if not sources:
            continue
        if not all(isinstance(source, dict) for source in sources):
            controller_base.LOG.warning("OMO Slim role %s not imported: its entry is not an object", role)
            continue
        fields = {}
        for source in sources:
            fields.update(source)
        model, variant = fields.get("model"), fields.get("variant")
        if not isinstance(model, str) or not storage.ROLE_MODEL_RE.fullmatch(model):
            controller_base.LOG.warning("OMO Slim role %s not imported: model must be a provider/model string", role)
            continue
        if variant is not None and (not isinstance(variant, str) or not storage.ROLE_VARIANT_RE.fullmatch(variant)):
            controller_base.LOG.warning("OMO Slim role %s not imported: invalid variant", role)
            continue
        rows[role] = {"model": model, "variant": variant}
    return rows


def import_omo_roles(tx) -> int:
    """Write the owed OMO roles into the caller's transaction. Returns how many roles were imported.

    Does nothing unless the database still owes the import (``role_import_pending`` in meta, set by the schema 1 -> 2
    upgrade or the build of controller.db). Only roles still owed are written: a role the operator set or cleared since
    then is settled by that write and is kept. The owed marker is removed in the same transaction, so the import is
    attempted once (issue #333).

    An unreadable or unexpected OMO config is logged with its file and imports nothing; the marker is still removed.
    Write errors are not OMO defects and propagate, so the caller's transaction rolls back and the import stays owed.
    """
    owed = tx.role_import_owed()
    if owed is None:
        return 0
    path = omo_config_path()
    try:
        rows = omo_role_models(path)
    except Exception as exc:
        controller_base.LOG.warning("OMO Slim config %s not imported: %s", path, exc)
        rows = {}
    written = [role for role in rows if role in owed]
    for role in written:
        tx.set_role_model(role, rows[role]["model"], rows[role]["variant"])
    tx.finish_role_import()
    if written:
        controller_base.LOG.info("imported %d native role model(s) from Oh My OpenCode Slim: %s", len(written), ", ".join(sorted(written)))
    return len(written)


def load_config(config_path: Path):
    """(config, sha256) from one read of config.json, so the digest always describes the parsed config (NB8).

    Same errors as json_read: a missing file gives (None, None); an unreadable file raises OSError as before; invalid
    JSON raises ControllerError with json_read's message.
    """
    if not config_path.exists():
        return None, None
    config_bytes = config_path.read_bytes()
    try:
        config = json.loads(config_bytes.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise controller_base.ControllerError(f"Invalid persistent state {config_path}: {exc}") from exc
    return config, hashlib.sha256(config_bytes).hexdigest()
