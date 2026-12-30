"""Execution admission for the safe wrapper: native agent role verification, paid-quota admission through
ai_quota, and the exact-evidence check that quota state has not changed. Admission decides whether a paid
turn may start; it never starts one."""

import os
import urllib.parse
from contextlib import nullcontext
from pathlib import Path

import storage
import ai_quota
import guard_api


def quota_evidence_unchanged(observed, current_rows):
    """True when fresh native rows preserve exact model and route-variant classification.

    ``observed`` maps each identity to its expected native (provider, model, variant) triple or
    ``None`` for an unresolved model-less row. Native model/variant changes fail closed.
    """
    current = {f"{row['session_id']}/{row['turn_id']}": row for row in current_rows}
    if set(current) != set(observed):
        return False
    for identity, row in current.items():
        # A malformed variant (flagged by the row or invalid in its own value) is never considered unchanged.
        if row.get("malformed_variant"):
            return False
        native = ai_quota.ref_identity({"providerID": row.get("provider_id"), "id": row.get("model_id"),
                                        **({"variant": row["variant"]} if "variant" in row else {})})
        if native is None and row.get("variant") is not None:
            return False
        old_model = observed[identity]
        if native is not None and old_model is None:
            return False
        if native is not None and old_model is not None and native != tuple(old_model):
            return False
    return True


def verify_native_agents():
    """Fail closed before any guarded `run`: the live native agents at this project must match the database rows.

    One verifier pass (agent_roles.verify_agents, which already polls cold answers within its own deadline);
    there is no second retry layer here. A mismatch stops the run before any model call.

    #127 slice 2 B1: a role with no model is refused here, before any marker, session or model request. OpenCode
    would otherwise fall back to its built-in model, which the operator never chose. Every native role counts,
    because the orchestrator delegates to the others. An unreadable database or managed config also refuses.
    """
    import agent_roles
    import managed_runtime
    if not guard_api.DB_PATH:
        raise RuntimeError("AUTONOMY_CONTROLLER_DB is not set; native agents cannot be verified")
    try:
        role_models = storage.read_role_models_checked(Path(guard_api.DB_PATH))
        if role_models is None:
            raise RuntimeError("controller database has no role table yet (schema 1 or missing)")
        _raw, managed = managed_runtime.read_managed_config(Path(__file__).resolve().parent)
    except (storage.StorageError, managed_runtime.ManagedRuntimeError, OSError, ValueError) as exc:
        guard_api.log("NATIVE AGENTS NOT CHECKED; guarded run refused: " + str(exc))
        raise RuntimeError("Native agents cannot be checked: " + str(exc)) from exc
    unassigned = agent_roles.unassigned_roles(role_models, managed)
    if unassigned:
        guard_api.log("NATIVE ROLES WITHOUT A MODEL; guarded run refused before any model request: " + ", ".join(unassigned)
            + " (assign with `autocontroller roles set ROLE MODEL`, or set a default model)")
        raise RoleUnassigned(unassigned)
    default_model = managed.get("model") if isinstance(managed.get("model"), str) else None
    expected = agent_roles.expected_roles(role_models, default_model)
    query = "?" + urllib.parse.urlencode({"location[directory]": str(guard_api.ROOT)})

    def read(path):
        # A cold location answers HTTP 404 (AgentNotFoundError on stdout, `HTTP 404 Not Found` on stderr, which
        # opencode_api carries). That is a None answer for the verifier to poll within its deadline; any other failure raises.
        try:
            response = guard_api.opencode_api("GET", path, envelope=True)
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        return response.get("data") if isinstance(response, dict) else None

    problems = agent_roles.verify_agents(read, query, expected)
    if problems:
        guard_api.log("NATIVE AGENTS NOT VERIFIED; guarded run refused: " + "; ".join(problems))
        raise RuntimeError("Native agents do not match the controller database")


class RoleUnassigned(RuntimeError):
    """A native role has no model (#127 slice 2 B1). Refused before any model request; the marker stays as it is."""

    def __init__(self, roles):
        self.roles = list(roles)
        super().__init__("native roles without a model: " + ", ".join(self.roles))


def paid_admission(marker=None, evidence=None, attempt_id=None):
    path = os.environ.get("AUTONOMY_QUOTA_STATE")
    if not path:
        return nullcontext(True)
    # Only reported quota evidence needs exact attempt-scoped checks; a root with none keeps the
    # global gate check (which still fails closed on any open quota state).
    project_source = f"project:{guard_api.PROJECT_NAME}" if marker and evidence else None
    attempt_id = attempt_id if project_source else None
    return ai_quota.paid_admission(Path(path), project_source=project_source,
                                   attempt_id=attempt_id, evidence=evidence)
