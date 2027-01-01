"""Fail-closed adapter for the controller-owned OpenCode quota probe.

This module deliberately uses OpenCode's authenticated ``opencode api`` CLI
rather than connecting to a provider or to an inferred service URL.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any

from ai_quota import DEFAULT_VARIANT, QUOTA_ERROR_TYPES, UNKNOWN_PENDING_SOURCE, ref_identity
from agent_roles import READY_DEADLINE_SECONDS, READY_POLL_SECONDS

# A failed-execution error type is echoed into the diagnostic only when it is a plain token; anything else
# (including message text) is replaced by a fixed reason.
_ERROR_TYPE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_UNRECOGNIZED_DIAGNOSTIC = "probe failed: unrecognized error"
# Bounds of the session-tree walk for the availability retirement (issue #306). A bound hit is an unknown answer.
TREE_DEADLINE_SECONDS = 15.0
TREE_PAGE_CAP = 20
TREE_NODE_CAP = 500
_CHILD_PAGE = 100
_MESSAGE_PAGE = 100
_FINISHED_OUTCOMES = frozenset({"succeeded", "failed"})


def _finished(session: dict[str, Any]) -> bool:
    """A session that has finished: an outcome that is final, or idle time that is positive and not older than busy.

    Idle time alone is enough (OMO's task_status and guard_settlement both treat an idle session without an outcome as
    completed), because a finished child often has no outcome. Any other outcome is not finished, whatever its idle
    time: an interrupted session can still be continued on its persisted model, and an unknown outcome fails closed.
    A session that never ran has no idle time, and it stays in flight. An unknown or malformed time block is not
    finished.
    """
    outcome = session.get("outcome")
    if isinstance(outcome, str) and outcome in _FINISHED_OUTCOMES:
        return True
    if outcome is not None:
        return False
    times = session.get("time")
    if not isinstance(times, dict):
        return False
    idle, busy = times.get("idle"), times.get("busy")
    if not _timestamp(idle):
        return False
    return busy is None or (_timestamp(busy) and busy <= idle)

PROBE_AGENT = "autocontroller-probe"
PROBE_TITLE = "AutoController availability probe"
PROBE_SYSTEM = "You are an isolated availability probe. Follow only the user's exact request."
PROBE_TEXT = "Reply OK."
PROBE_METADATA_KEY = "autocontroller_probe"
DENY_ALL = [{"action": "*", "resource": "*", "effect": "deny"}]
# Single source for the probe agent. It is delivered by the managed inline config (managed_runtime.managed_env):
# OpenCode 2.5.1 does not load a location opencode.json while project config is disabled.
# ``steps`` must be above 1: OpenCode appends an assistant "maximum steps" message to the request once the step count
# reaches it, so ``steps: 1`` makes the first request end with that prefill (HTTP 400 on providers without prefill).
# Two keeps the bound; no tool is available to the probe, so one model request is sent (issue #304).
PROBE_AGENT_CONFIG = {PROBE_AGENT: {"mode": "primary", "hidden": True,
                                    "description": "Isolated quota availability probe", "system": PROBE_SYSTEM,
                                    "steps": 2, "permissions": DENY_ALL}}
# Built-in plugins that must be active for the probe; provider plugins are added per model.
REQUIRED_PLUGINS = frozenset({"opencode.config.agent", "opencode.models.dev", "opencode.config.provider",
                              "opencode.provider.dynamic", "opencode.config.compaction", "opencode.config.policy"})
# The one external plugin the runtime admits: the controller-owned background shell plugin (issue #314). It ships in the
# release as a directory under the install root, and managed_runtime.managed_env loads it by that absolute path. The
# quota probe requires it present and admits no other external plugin. Only the probe checks it: ordinary agent runs do
# not, and without the plugin a background shell timeout would kill long-running commands again and the MCP server grant
# (issue #359) would not be enforced.
CONTROLLER_PLUGIN_ID = "autocontroller.background-shell"
CONTROLLER_PLUGIN_RELPATH = ("opencode-plugin", "background-shell")
# The agent roles plugin (issue #346): oh-my-opencode-slim, loaded from its exact installed tree. It is the only other
# external plugin the probe admits, by this id AND this exact path (a lookalike at another path is refused).
OMO_PLUGIN_ID = "oh-my-opencode-slim"
OMO_COMPONENT = "oh-my-opencode-slim"


def controller_plugin_path(root: Path) -> str:
    """The exact configured path of the controller plugin directory under an install root."""
    return str(Path(root).joinpath(*CONTROLLER_PLUGIN_RELPATH))


def omo_plugin_path(root: Path) -> str:
    """The exact configured path of the installed oh-my-opencode-slim tree under an install root.

    Built the way managed_runtime.package_dir builds it (`runtime/<component>-<version>-<sha12>` from the lock), so a
    pin bump moves the expected path with it. Read here, not imported: managed_runtime imports this module lazily.
    """
    lock = json.loads((Path(root) / "runtime.lock.json").read_text(encoding="utf-8"))
    comp = lock["components"][OMO_COMPONENT]
    return str(Path(root) / "runtime" / f'{OMO_COMPONENT}-{comp["version"]}-{comp["binary_sha256"][:12]}')


class _ColdRead(RuntimeError):
    """A native NotFound answer: the location has not loaded this entry yet (retried by ProbeAdapter._ready)."""


def _native_not_found(stdout: str) -> bool:
    """True only for OpenCode's own AgentNotFound envelope (the cold-load answer observed on the pinned binary)."""
    try:
        doc = json.loads(stdout)
    except ValueError:
        return False
    return isinstance(doc, dict) and doc.get("_tag") == "AgentNotFoundError"


def _timestamp(value: Any) -> bool:
    return type(value) in (int, float) and value > 0


def _recorded(method):
    """Keep a sanitized reason for the latest failed adapter operation.

    Messages are fixed strings from this module (never raw OpenCode output), so the
    controller can log one line per state transition without leaking config.
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        # Cleared before the call; a success keeps any reason the method itself recorded (for example a failed
        # execution's ``probe failed: <type>``) instead of erasing it.
        self.diagnostic = None
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            self.diagnostic = str(exc)[:200] if isinstance(exc, RuntimeError) else type(exc).__name__
            raise
    return wrapper


class ProbeAdapter:
    """Reconcile, create and submit to one neutral, controller-owned session."""

    def __init__(self, opencode: str, state_home: Path, project_roots: list[Path],
                 project_sources: dict[str, Path] | None = None, route_scope=None):
        self.opencode = str(opencode)
        self.state_home = Path(state_home)
        self.project_roots = [Path(p).resolve() for p in project_roots]
        # ``project:<name>`` evidence slots mapped to their roots, and the coordinator's
        # lookup of which slots hold evidence for a model (None means: compare every project).
        self.project_sources = {k: Path(v).resolve() for k, v in (project_sources or {}).items()}
        self.route_scope = route_scope
        self.location = self.state_home / "quota-probe"
        self.diagnostic: str | None = None

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None):
        remaining = getattr(self, "_deadline", time.monotonic() + 3) - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Probe API operation budget exceeded")
        argv = [self.opencode, "api", method, path]
        if body is not None:
            argv += ["--data", json.dumps(body, separators=(",", ":"))]
        try:
            return subprocess.run(argv, cwd=self._location(), text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=min(3.0, remaining), check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("OpenCode probe API unavailable") from exc

    def _api(self, method: str, path: str, body: dict[str, Any] | None = None,
             *, empty: bool = False) -> Any:
        result = self._request(method, path, body)
        if result.returncode and method == "GET" and _native_not_found(result.stdout):
            raise _ColdRead("OpenCode probe entry not loaded yet")
        if result.returncode:
            # Native API output can contain private config or credentials.
            raise RuntimeError("OpenCode probe API request failed")
        if empty and not result.stdout.strip():
            return None
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise RuntimeError("Malformed OpenCode probe API response") from exc

    def _ready(self, read, cold=lambda value: value is None):
        """Run ``read()`` until its answer is not cold, within READY_DEADLINE_SECONDS (agent_roles.poll_ready rules).

        Cold means a native NotFound (``_ColdRead``) or an answer ``cold`` accepts (None, or an empty or
        still-incomplete list). A present answer is returned at once, so a wrong value fails in the caller.
        The probe's request budget is extended to cover the wait.
        """
        deadline = time.monotonic() + READY_DEADLINE_SECONDS
        self._deadline = max(getattr(self, "_deadline", 0.0), deadline)
        while True:
            try:
                value = read()
            except _ColdRead:
                value = None
            if not cold(value):
                return value
            if time.monotonic() >= deadline:
                raise RuntimeError("OpenCode probe location did not load")
            time.sleep(READY_POLL_SECONDS)

    def _location(self) -> Path:
        # State storage must already exist and must be private; never repair or
        # follow a symlink into an arbitrary path.
        if self.state_home.is_symlink() or not self.state_home.is_dir():
            raise RuntimeError("Probe state location is unavailable")
        if stat.S_IMODE(self.state_home.stat().st_mode) & 0o077:
            raise RuntimeError("Probe state location is not private")
        if self.location.is_symlink():
            raise RuntimeError("Probe location must not be a symlink")
        resolved = self.location.resolve()
        if any(resolved == root or root in resolved.parents or resolved in root.parents
               for root in self.project_roots):
            raise RuntimeError("Probe location overlaps a managed checkout")
        self.location.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.location, 0o700)
        return resolved

    @staticmethod
    def _model_ref(model: tuple[str, str, str]) -> dict[str, str]:
        if (not isinstance(model, tuple) or len(model) != 3
                or not all(isinstance(part, str) and part for part in model)):
            raise RuntimeError("Invalid probe model")
        return {"providerID": model[0], "id": model[1], "variant": model[2]}

    @staticmethod
    def _model_matches(actual: Any, model: tuple[str, str, str]) -> bool:
        """Exact provider, model and variant of a session or assistant ref; absent variant means default."""
        return ref_identity(actual) == tuple(model)

    @staticmethod
    def _entry_matches(row: Any, model: tuple[str, str, str]) -> bool:
        """A ``/api/model`` entry is a model: match provider and model id. The variant is checked via ``_variant_entry``."""
        return (isinstance(row, dict) and row.get("providerID") == model[0] and row.get("id") == model[1])

    def _location_query(self) -> str:
        return urllib.parse.urlencode({"location[directory]": str(self._location())})

    def _active(self) -> dict:
        response = self._api("GET", "/api/session/active")
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            raise RuntimeError("Malformed active session snapshot")
        return data

    def _config_preflight(self, model: tuple[str, str, str]) -> None:
        target = self._location()
        # The probe agent and its plugin allowlist come from the managed inline config (managed_runtime.managed_env);
        # a location opencode.json does not load on the pinned binary, so none is written here.
        if (target / "opencode.json").exists() or (target / "opencode.json").is_symlink():
            raise RuntimeError("Unexpected configuration file inside probe location")
        entries = self._ready(lambda: self._api("GET", f"/api/config?{self._location_query()}"),
                              cold=lambda value: not isinstance(value, list) or not value)
        if not isinstance(entries, list):
            raise RuntimeError("Cannot verify probe configuration")
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("type") not in {"document", "directory"}:
                raise RuntimeError("Cannot verify probe configuration source")
            path = entry.get("path")
            # OpenCode v2.4.4 Config.Document.path is optional: the Console integration, the
            # well-known integration and OPENCODE_CONFIG_CONTENT documents have none. Such a
            # document is outside the probe location and every checkout, so it takes only the
            # outer-document checks below. A directory always has a path; any present path must be
            # an absolute string.
            if "path" not in entry and entry.get("type") == "document":
                located = False
            elif isinstance(path, str) and Path(path).is_absolute():
                located = True
            else:
                raise RuntimeError("Cannot verify probe configuration path")
            if located:
                resolved = Path(path).resolve()
                if resolved == target or target in resolved.parents:
                    # Nothing is loaded from inside the probe location: the managed inline config is the only source.
                    raise RuntimeError("Unexpected configuration inside probe location")
                # A source beneath a checkout can affect this session only if its
                # location is discovered; reject any checkout source rather than
                # infer how OpenCode discovers or merges it.
                if any(resolved == root or root in resolved.parents for root in self.project_roots):
                    raise RuntimeError("Managed checkout configuration cannot be excluded")
            if entry.get("type") == "document":
                info = entry.get("info")
                if not isinstance(info, dict):
                    raise RuntimeError("Malformed OpenCode configuration")
                # OpenCode merges outer files and applies the probe's own config last.
                # Keys the probe config overrides (plugins, agents, mcp, permissions,
                # policies, instructions, ...) are judged by the effective runtime
                # inventory in _verify_runtime_isolation, not per outer file. Only keys
                # the probe cannot override stay rejected here, each justified below.
                agents = info.get("agents", {})
                if agents is not None and not isinstance(agents, dict):
                    raise RuntimeError("Cannot verify OpenCode agents")
                plugins = info.get("plugins")
                if plugins is not None and not isinstance(plugins, list):
                    raise RuntimeError("Cannot verify OpenCode plugins")
    @staticmethod
    def _provider_plugins(model: tuple[str, str, str]) -> set[str]:
        if model[0] == "openai":
            # Both integrations may supply credentials under this provider ID.
            return {"opencode.provider.openai", "opencode.provider.chatgpt"}
        if model[0] == "claude-agent":
            raise RuntimeError("Claude local-agent provider cannot be isolated")
        return set()

    @staticmethod
    def _explicit_model(value: Any) -> tuple[str, str, str] | None:
        """Exact (provider, model, variant) of an agent or default model; None when absent or malformed."""
        if not isinstance(value, dict):
            return None
        # OpenCode's Model.Info.modelID is a separate field from id (the default constructor sets them equal),
        # and it can differ when a provider overrides the deployment. That difference is not refused as
        # invalid: it is refused here conservatively, so the paid-agent fallback stays blocked until native
        # evidence attributes the model instead of trusting an overridden deployment.
        if "modelID" in value and value.get("modelID") != value.get("id"):
            return None
        return ref_identity(value)

    def paid_agent_model(self, agent: Any, directories: list[Path]) -> tuple[str, str, str] | None:
        """Read-only identity of the model that paid controller work resolves to.

        The wrapper runs ``opencode run --agent <agent>`` without ``--model``, so
        OpenCode resolves the model per project location: the agent's explicit
        model, else the location's default model. Every enabled project must agree
        on one explicit identity; any unreadable, missing or differing answer
        returns None so the legacy block stays in place. No paid call is made.
        """
        if not isinstance(agent, str) or not agent or not directories:
            return None
        found = set()
        try:
            for directory in directories:
                target = str(Path(directory).expanduser().resolve())
                self._deadline = time.monotonic() + 10
                query = urllib.parse.urlencode({"location[directory]": target})
                # A cold location answers NotFound for a while: poll it (see _ready); a present wrong answer stays final.
                agent_data = self._ready(functools.partial(
                    self._location_read, f"/api/agent/{urllib.parse.quote(agent, safe='')}", query, target))
                if not isinstance(agent_data, dict):
                    return None
                # An agent's explicit model wins; OpenCode's default model applies only
                # when the agent has none. A present but malformed agent model is ambiguous.
                if agent_data.get("model") is not None:
                    model = self._explicit_model(agent_data["model"])
                else:
                    default = self._location_read("/api/model/default", query, target)
                    model = self._explicit_model(default) if default is not None else None
                if model is None:
                    return None
                found.add(model)
        except (OSError, RuntimeError, ValueError):
            # Unreadable, mismatched or malformed OpenCode state: no identity, stay blocked.
            return None
        return found.pop() if len(found) == 1 else None

    def _location_read(self, path: str, query: str, target: str) -> Any:
        response = self._api("GET", f"{path}?{query}")
        location = response.get("location") if isinstance(response, dict) else None
        directory = location.get("directory") if isinstance(location, dict) else None
        if (not isinstance(directory, str) or Path(directory).resolve() != Path(target)
                or "data" not in response):
            raise RuntimeError("Paid model location mismatch")
        return response["data"]

    def _location_data(self, path: str) -> Any:
        response = self._api("GET", f"{path}?{self._location_query()}")
        if (not isinstance(response, dict)
                or response.get("location") != {"directory": str(self._location())}
                or "data" not in response):
            raise RuntimeError("Probe API response location mismatch")
        return response["data"]

    @staticmethod
    def _overlay_digest(source: dict) -> str:
        """SHA-256 of the canonical ``settings``/``headers``/``body`` of one route source.

        Overlays can carry credentials, so only the digest is kept for comparison; nothing is persisted or logged.
        """
        overlays = {key: source.get(key) for key in ("settings", "headers", "body")}
        return hashlib.sha256(json.dumps(overlays, sort_keys=True, separators=(",", ":"),
                                         default=str).encode("utf-8")).hexdigest()

    @staticmethod
    def _route_fingerprint(provider: Any, provider_id: str) -> dict[str, Any]:
        """Non-secret identity of one provider route; overlay values are reduced to a digest."""
        if not isinstance(provider, dict) or provider.get("id") != provider_id:
            raise RuntimeError("Provider route identity cannot be verified")
        return {"package": provider.get("package"), "integrationID": provider.get("integrationID"),
                "overlays": ProbeAdapter._overlay_digest(provider)}

    @staticmethod
    def _variant_entry(row: dict, variant: str) -> dict | None:
        """The one ``Model.Variant`` of a model row whose overlays apply to the variant's requests.

        ``default`` (the absent variant) has no variant entry. Any other variant must match exactly one
        entry of ``variants[]`` by ``id``; zero or several is ambiguous and raises.
        """
        if variant == DEFAULT_VARIANT:
            return None
        entries = row.get("variants")
        matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("id") == variant] \
            if isinstance(entries, list) else []
        if len(matches) != 1:
            raise RuntimeError("Model route identity cannot be verified")
        return matches[0]

    @staticmethod
    def _model_route_fingerprint(rows: Any, model: tuple[str, str, str]) -> dict[str, Any]:
        """Effective route of one model entry and its variant from the merged ``GET /api/model`` list.

        OpenCode v2.4.4 applies provider-level and model-level overlays into each returned
        ``Model.Info``, so ``package``, ``settings``, ``headers`` and ``body`` are the effective
        values. A variant's own ``settings``/``headers``/``body`` are merged into its requests
        (``withVariant``), so they are digested too. Exactly one row must match ``providerID``/``id``.
        """
        if not isinstance(rows, list):
            raise RuntimeError("Model route identity cannot be verified")
        matches = [row for row in rows if ProbeAdapter._entry_matches(row, model)]
        if len(matches) != 1 or not isinstance(matches[0], dict):
            raise RuntimeError("Model route identity cannot be verified")
        row = matches[0]
        model_id = row.get("modelID")
        if not isinstance(model_id, str) or not model_id.strip():
            raise RuntimeError("Model route identity cannot be verified")
        variant_entry = ProbeAdapter._variant_entry(row, model[2])
        variant_digest = ProbeAdapter._overlay_digest(variant_entry) if variant_entry is not None else None
        return {"modelID": model_id, "package": row.get("package"),
                "overlays": ProbeAdapter._overlay_digest(row), "variant": variant_digest}

    def _integration_connection_fingerprint(self, integration_id: str, query: str, target: str) -> tuple:
        """Return only the selected connection's non-secret identity for a location."""
        data = self._location_read(
            f"/api/integration/{urllib.parse.quote(integration_id, safe='')}", query, target)
        connections = data.get("connections") if isinstance(data, dict) else None
        if (not isinstance(data, dict) or data.get("id") != integration_id
                or not isinstance(connections, list)):
            raise RuntimeError("Integration connection identity cannot be verified")
        if not connections:
            return ("none",)
        selected = connections[0]
        if not isinstance(selected, dict):
            raise RuntimeError("Integration connection identity cannot be verified")
        connection_type = selected.get("type")
        if connection_type == "credential":
            credential_id = selected.get("id")
            if not isinstance(credential_id, str) or not credential_id.strip():
                raise RuntimeError("Integration connection identity cannot be verified")
            return ("credential", credential_id)
        if connection_type == "env":
            name = selected.get("name")
            if not isinstance(name, str) or not name.strip():
                raise RuntimeError("Integration connection identity cannot be verified")
            return ("env", name)
        raise RuntimeError("Integration connection identity cannot be verified")

    def _verify_provider_route(self, model: tuple[str, str, str]) -> None:
        """The probe's effective route must equal the route of each project that produced evidence.

        The route has two layers: the provider (``GET /api/provider/<id>``: package, integrationID,
        provider overlays) and the exact model entry (``GET /api/model``: the effective package,
        settings, headers and body after provider and model overlays). Both are compared. Scope:
        the project slots holding evidence for this model; when the scope cannot be proven, every
        enabled project is compared. A difference, a missing or ambiguous model entry, or an
        unreadable answer refuses the probe with a fixed reason.

        Release-decision evidence has no project scope (an empty scope). It is probed in this
        probe's own context; that its route equals the standalone decision run's route is not
        verified.

        Credential rotation within the same saved connection is indistinguishable because secret
        values are never compared. The selected connection identity is checked separately through
        the location-scoped integration endpoint; release-decision standalone route equivalence
        remains intentionally out of scope.
        """
        provider_id = model[0]
        path = f"/api/provider/{urllib.parse.quote(provider_id, safe='')}"
        probe_provider_data = self._location_data(path)
        probe_provider = self._route_fingerprint(probe_provider_data, provider_id)
        probe_model = self._model_route_fingerprint(self._location_data("/api/model"), model)
        integration_id = (probe_provider_data.get("integrationID", provider_id)
                          if isinstance(probe_provider_data, dict) else None)
        if not isinstance(integration_id, str) or not integration_id.strip():
            raise RuntimeError("Integration connection identity cannot be verified")
        query = self._location_query()
        probe_connection = self._integration_connection_fingerprint(
            integration_id, query, str(self._location()))
        scope = self.route_scope(model) if self.route_scope else None
        if scope is None:
            roots = self.project_roots
        else:
            slots = [slot for slot in scope if slot != UNKNOWN_PENDING_SOURCE]
            roots = [self.project_sources[slot] for slot in slots if slot in self.project_sources]
            if len(roots) != len(slots):
                raise RuntimeError("Provider route scope is unavailable")
            if UNKNOWN_PENDING_SOURCE in scope:
                # Explicit slots have been verified; compare all enabled roots for the unknown portion.
                roots = list(dict.fromkeys([*roots, *self.project_roots]))
        for root in roots:
            target = str(root)
            query = urllib.parse.urlencode({"location[directory]": target})
            project_provider_data = self._location_read(path, query, target)
            project_provider = self._route_fingerprint(project_provider_data, provider_id)
            project_model = self._model_route_fingerprint(
                self._location_read("/api/model", query, target), model)
            project_integration_id = (project_provider_data.get("integrationID", provider_id)
                                      if isinstance(project_provider_data, dict) else None)
            if not isinstance(project_integration_id, str) or not project_integration_id.strip():
                raise RuntimeError("Integration connection identity cannot be verified")
            project_connection = self._integration_connection_fingerprint(
                project_integration_id, query, target)
            if (project_provider != probe_provider or project_model != probe_model
                    or project_connection != probe_connection):
                raise RuntimeError("Provider route differs from a project location")

    def _verify_runtime_isolation(self, model: tuple[str, str, str]) -> None:
        # Plugins, MCP and agents load lazily per location: an empty answer is cold and is polled (see _ready).
        plugins = self._rows(self._ready(lambda: self._location_data("/api/plugin"), cold=lambda v: not v))
        required = set(REQUIRED_PLUGINS) | self._provider_plugins(model)
        # The pinned server lists ~110 built-in `opencode.*` plugins and no external one (project config is
        # disabled), so the per-location list cannot be narrowed to the probe's own providers without changing every
        # managed role. The enforced allowlist is: builtin and active only, the required set present, and only
        # built-in `opencode.` ids. Any external or differently sourced plugin still refuses the probe.
        # The only external plugin admitted is the controller's background-shell plugin, matched by its exact id AND its
        # exact configured source path under this install root. Every other external plugin, and any lookalike (same
        # id at another path, another source type), refuses the probe.
        # This module's directory is the install root (managed_runtime.ROOT).
        install_root = Path(__file__).resolve().parent
        expected_source = {"type": "local", "path": controller_plugin_path(install_root)}
        controller = [plugin for plugin in plugins if plugin.get("id") == CONTROLLER_PLUGIN_ID]
        if len(controller) != 1 or controller[0].get("source") != expected_source \
                or controller[0].get("state") != {"status": "active"}:
            raise RuntimeError("Controller background-shell plugin is missing or not the exact install plugin")
        omo_source = {"type": "local", "path": omo_plugin_path(install_root)}
        omo = [plugin for plugin in plugins if plugin.get("id") == OMO_PLUGIN_ID]
        if len(omo) != 1 or omo[0].get("source") != omo_source or omo[0].get("state") != {"status": "active"}:
            raise RuntimeError("Agent roles plugin (oh-my-opencode-slim) is missing, inactive or not the exact install tree")
        others = [plugin for plugin in plugins if plugin.get("id") not in (CONTROLLER_PLUGIN_ID, OMO_PLUGIN_ID)]
        if any(plugin.get("source") != {"type": "builtin"} or plugin.get("state") != {"status": "active"}
               or not isinstance(plugin.get("id"), str) for plugin in others):
            raise RuntimeError("Unexpected or non-active probe plugin")
        ids = {plugin["id"] for plugin in others}
        if not required <= ids or any(not name.startswith("opencode.") for name in ids):
            raise RuntimeError("Probe plugin inventory does not match the allowlist")
        # The managed ast_grep server must be present (the controller's own MCP server, issue #346). Other MCP servers
        # are operator choices (issue #123: Exa and Context7, issue #141: Grep.app, and custom servers from the management
        # API). They may be connected, disabled or failed (an unreachable remote is a failed row) and cannot reach the
        # probe agent, whose permissions deny every tool; a missing managed server still refuses.
        mcp = self._rows(self._ready(lambda: self._location_data("/api/mcp"), cold=lambda v: not v))
        if "ast_grep" not in {row.get("name") for row in mcp}:
            raise RuntimeError("Probe MCP inventory lacks the managed ast_grep server")
        agents = self._rows(self._ready(
            lambda: self._location_data("/api/agent"),
            cold=lambda v: not isinstance(v, list) or not any(
                isinstance(row, dict) and row.get("id") == PROBE_AGENT for row in v)))
        matching = [agent for agent in agents if agent.get("id") == PROBE_AGENT]
        if len(matching) != 1:
            raise RuntimeError("Probe agent identity cannot be verified")
        agent = matching[0]
        permissions = agent.get("permissions")
        # OpenCode appends built-in rules after the configured ones, and the last matching rule wins: the last
        # `*`/`*` rule must be a deny, and every rule after it must be a deny too (as release_policy does).
        stars = [i for i, r in enumerate(permissions or []) if isinstance(r, dict)
                 and r.get("action") == "*" and r.get("resource") == "*"]
        deny_last = bool(stars) and all(isinstance(r, dict) and r.get("effect") == "deny"
                                        for r in permissions[stars[-1]:])
        if (agent.get("mode") != "primary" or agent.get("system") != PROBE_SYSTEM
                or agent.get("instructions") or agent.get("steps") != PROBE_AGENT_CONFIG[PROBE_AGENT]["steps"]
                or not isinstance(permissions, list) or not deny_last):
            raise RuntimeError("Probe agent configuration does not match expected system and permissions")
        if not any(self._entry_matches(row, model) for row in self._rows(self._location_data("/api/model"))):
            raise RuntimeError("Selected probe model is unavailable")
        provider = self._location_data(f"/api/provider/{urllib.parse.quote(model[0], safe='')}")
        if not isinstance(provider, dict) or provider.get("id") != model[0]:
            raise RuntimeError("Selected provider identity cannot be verified")

    @staticmethod
    def _rows(response: Any) -> list[dict[str, Any]]:
        value = response.get("data") if isinstance(response, dict) else response
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise RuntimeError("Malformed probe API list")
        return value

    def _session_optional(self, session_id: str) -> dict[str, Any] | None:
        path = f"/api/session/{urllib.parse.quote(session_id, safe='')}"
        result = self._request("GET", path)
        try:
            response = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Malformed OpenCode probe API response") from exc
        if result.returncode:
            # A native not-found response naming this exact session is required.
            if (isinstance(response, dict) and response.get("_tag") == "SessionNotFoundError"
                    and response.get("sessionID") == session_id):
                return None
            raise RuntimeError("OpenCode probe API request failed")
        session = response.get("data") if isinstance(response, dict) else None
        if not isinstance(session, dict):
            raise RuntimeError("Malformed probe session")
        return session

    def _session(self, session_id: str) -> dict[str, Any]:
        session = self._session_optional(session_id)
        if session is None:
            raise RuntimeError("Owned probe session is missing")
        return session

    def _verify_session(self, session: dict[str, Any], session_id: str) -> None:
        location = session.get("location")
        directory = location.get("directory") if isinstance(location, dict) else None
        if (session.get("id") != session_id or session.get("parentID")
                or session.get("title") != PROBE_TITLE
                or not isinstance(directory, str)
                or Path(directory).resolve() != self._location()):
            raise RuntimeError("Probe session ownership or location is ambiguous")
        if session.get("agent") != PROBE_AGENT:
            raise RuntimeError("Probe session agent is ambiguous")
        metadata = session.get("metadata")
        if not isinstance(metadata, dict) or metadata.get(PROBE_METADATA_KEY) is not True:
            raise RuntimeError("Probe session ownership metadata is missing")
        if session.get("permissions") != DENY_ALL:
            raise RuntimeError("Probe session permissions are not deny-all")

    def _messages(self, session_id: str) -> list[dict[str, Any]]:
        page = self._api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/message?order=desc&limit=100")
        return self._rows(page)  # API returns newest first.

    def _inbox(self, session_id: str) -> list[dict[str, Any]]:
        inbox = self._api("GET", f"/api/session/{urllib.parse.quote(session_id, safe='')}/inbox")
        return self._rows(inbox)

    @staticmethod
    def _synced_events(raw: str, session_id: str) -> list[dict[str, Any]]:
        """Decode the native finite replay and verify its aggregate and watermark."""
        events = []
        synced = False
        sequence = -1
        for block in raw.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if not data:
                continue
            item = json.loads(data)
            if not isinstance(item, dict) or synced or not isinstance(item.get("type"), str):
                raise RuntimeError("Malformed durable probe log")
            if item["type"] == "log.synced":
                watermark = item.get("seq", -1)
                if (item.get("aggregateID") != session_id or type(watermark) is not int
                        or watermark < sequence):
                    raise RuntimeError("Invalid probe replay watermark")
                synced = True
                continue
            durable, payload = item.get("durable"), item.get("data")
            if (not isinstance(durable, dict) or durable.get("aggregateID") != session_id
                    or type(durable.get("seq")) is not int or durable["seq"] <= sequence
                    or not isinstance(payload, dict) or payload.get("sessionID") != session_id):
                raise RuntimeError("Unscoped or unordered durable probe log event")
            sequence = durable["seq"]
            events.append(item)
        if not synced:
            raise RuntimeError("Probe durable log did not synchronize")
        return events

    def _log(self, session_id: str) -> list[dict[str, Any]]:
        path = f"/api/experimental/session/{urllib.parse.quote(session_id, safe='')}/log?follow=false"
        result = self._request("GET", path)
        if result.returncode:
            raise RuntimeError("Probe durable log request failed")
        return self._synced_events(result.stdout, session_id)

    def _children(self, parent_id: str) -> list[dict[str, Any]]:
        """Full child session rows of one session, from the parentID list (cursor-paged, bounded).

        The list rows are full Session.Info (time, outcome, model, agent), so no child needs its own GET. Any row not
        naming this parent, or without an id, is refused.
        """
        query = "parentID=" + urllib.parse.quote(parent_id, safe="") + f"&limit={_CHILD_PAGE}"
        rows: list[dict[str, Any]] = []
        cursor = None
        for _ in range(TREE_PAGE_CAP):
            path = "/api/session?" + query + (f"&cursor={urllib.parse.quote(cursor, safe='')}" if cursor else "")
            envelope = self._api("GET", path)
            if not isinstance(envelope, dict):
                raise RuntimeError("Malformed session list")
            page = self._rows(envelope)
            for row in page:
                if not isinstance(row.get("id"), str) or not row["id"] or row.get("parentID") != parent_id:
                    raise RuntimeError("Invalid child session")
                rows.append(row)
            info = envelope.get("cursor") or {}
            nxt = info.get("next") if isinstance(info, dict) else None
            # The pinned list always returns a next cursor, even after the last page: a short page is the last one.
            if not nxt or len(page) < _CHILD_PAGE:
                return rows
            if not isinstance(nxt, str) or nxt == cursor:
                raise RuntimeError("Invalid session cursor")
            cursor = nxt
        raise RuntimeError("Session list page cap reached")

    @staticmethod
    def _ref_model(value: Any) -> tuple[str, str, str]:
        identity = ref_identity(value)
        if identity is None:
            raise RuntimeError("Malformed session model")
        return identity

    def _in_flight(self, session: dict[str, Any], session_id: str, active: dict) -> bool:
        """A descendant still counts unless it is finished (see _finished).

        A child that is active, or has a pending inbox item, counts. A child with no idle time at all counts as well.
        """
        if session_id in active or not _finished(session):
            return True
        return bool(self._inbox(session_id))

    def _session_models(self, session: dict[str, Any], session_id: str, configured_agents: set[str],
                        default_configured: bool) -> set[tuple[str, str, str]]:
        """The model a counting session runs on: session.model, else its agent's model, else its newest assistant."""
        if session.get("model") is not None:
            return {self._ref_model(session["model"])}
        if session.get("agent") in configured_agents:
            # The agent's own configured model is the one OpenCode resolves (the role and managed rows cover it).
            return set()
        # No session model and no agent model: the newest assistant message names the model the session last ran.
        # Without a default model that answer is the only evidence, so a missing one is unknown.
        messages = self._messages(session_id)
        for message in messages:
            if message.get("type") == "assistant":
                return {self._ref_model(message.get("model"))}
        if len(messages) >= _MESSAGE_PAGE or not default_configured:
            raise RuntimeError("Session model cannot be determined")
        return set()

    def session_tree_models(self, roots: list[str], configured_agents: set[str],
                            default_configured: bool, known: frozenset = frozenset()) -> set[tuple[str, str, str]]:
        """Models of the work still under the root sessions, for the availability retirement (issue #306).

        Each root's tree is walked root first with a bounded deadline, one list call per expanded session. A root
        always counts. A descendant counts only while in flight (see _in_flight): a finished child is history, so
        its failure never keeps a block. ``known`` is the set the caller unions into its result: a child whose row
        model is already in it (or already found) adds nothing, so it needs no inbox read, but it is still expanded.
        Every other answer or bound (unreadable, malformed, cyclic, too large, deadline) raises, so the caller keeps
        every block.
        """
        end = time.monotonic() + TREE_DEADLINE_SECONDS
        self._deadline = end
        active = self._active()
        found: set[tuple[str, str, str]] = set()
        for root in roots:
            root_row = self._session_optional(root)
            # A root that the native API no longer knows contributes nothing (its stored model is still collected).
            if root_row is None:
                continue
            found |= self._session_models(root_row, root, configured_agents, default_configured)
            queue: list[dict[str, Any]] = [root_row]
            seen: set[str] = {root}
            while queue:
                # The walk's own deadline, checked before each expansion: a late bound is a refusal, never a partial set.
                if time.monotonic() >= end:
                    raise RuntimeError("Session tree walk deadline reached")
                parent = queue.pop(0)
                for child in self._children(parent["id"]):
                    child_id = child["id"]
                    if child_id in seen or len(seen) >= TREE_NODE_CAP:
                        raise RuntimeError("Session tree is cyclic or too large")
                    seen.add(child_id)
                    # Every child is expanded: a finished child can still have a running grandchild. Only counting
                    # children contribute their model. A row model already in ``known | found`` needs no inbox read; a
                    # malformed one takes the ordinary path, so it never raises here.
                    row = ref_identity(child.get("model"))
                    if (row is None or row not in (known | found)) and self._in_flight(child, child_id, active):
                        found |= self._session_models(child, child_id, configured_agents, default_configured)
                    queue.append(child)
        return found

    @_recorded
    def reconcile(self, model: tuple[str, str, str], session_id: str, turn_id: str) -> dict[str, Any]:
        self._deadline = time.monotonic() + 10
        self._model_ref(model)
        observation = self._observation
        active = self._active()
        session = self._session_optional(session_id)
        if session is None:
            return observation("uncertain" if session_id in active else "missing")
        self._verify_session(session, session_id)
        if session_id in active:
            return observation("active")
        messages = self._messages(session_id)
        inbox = self._inbox(session_id)
        events = self._log(session_id)
        if inbox:
            return observation("active" if any(row.get("id") == turn_id for row in inbox) else "uncertain")
        if not events:
            return self._empty_replay(model, session, messages, turn_id)
        terminal_types = {f"session.execution.{outcome}": outcome
                          for outcome in ("succeeded", "failed", "interrupted")}
        executions = [(i, event) for i, event in enumerate(events) if event["type"].startswith("session.execution.")]
        terminal_index, terminal = executions[-1] if executions else (-1, None)
        outcome = terminal_types.get(terminal["type"]) if terminal else None
        if terminal and (outcome is None or (outcome == "interrupted" and terminal["data"].get("reason") == "shutdown")):
            return observation("active")
        delivery = [(i, event) for i, event in enumerate(events) if event["type"] == "session.inbox.delivered"]
        matched = [i for i, event in delivery if event["data"].get("inboxID") == turn_id]
        if not matched:
            # A clean log with no accepted input allows initial admission, not replay of a persisted intent.
            if (any(event["data"].get("inboxID") == turn_id for event in events)
                    or any(row.get("id") == turn_id for row in messages)
                    or (executions and outcome != session.get("outcome"))):
                return observation("uncertain")
            return observation("absent")
        if (len(matched) != 1 or matched[0] != delivery[-1][0] or not terminal
                or outcome != session.get("outcome") or not self._model_matches(session.get("model"), model)):
            return observation("uncertain")
        # On restart there may be more starts for the same claim. A released execution before
        # the last terminal must nevertheless predate the delivered prompt.
        boundary = max((i for i, event in executions[:-1] if event["type"] in terminal_types
                        and event["data"].get("reason") != "shutdown"), default=-1)
        if not boundary < matched[0] < terminal_index or not any(
            boundary < i < matched[0] and event["type"] == "session.execution.started" for i, event in executions
        ):
            return observation("uncertain")
        if any(event["type"] == "session.inbox.enqueued" for event in events[matched[0] + 1:]):
            return observation("uncertain")
        return self._settled(messages, turn_id, model, outcome, terminal["data"].get("error"))

    def _settled(self, messages: list[dict[str, Any]], turn_id: str, model: tuple[str, str, str], outcome: str,
                 error: Any) -> dict[str, Any]:
        """The verdict for a turn whose terminal outcome is already confirmed: shared by both replay paths."""
        if outcome == "interrupted":
            return self._observation("terminal", "interrupted")
        user = self._settled_turn(messages, turn_id, outcome)
        if user is None:
            return self._observation("uncertain")
        if outcome == "failed":
            return self._failure(error)
        if not self._completed_answer(messages, user, model):
            return self._observation("uncertain")
        return self._observation("terminal", "succeeded", model[1], model[0], model[2], turn_id)

    def _empty_replay(self, model: tuple[str, str, str], session: dict[str, Any], messages: list[dict[str, Any]],
                      turn_id: str) -> dict[str, Any]:
        """A synchronized replay with no events at all (issue #305).

        OpenCode can leave a finished probe's experimental log empty, so the session's own terminal fields and
        its newest message rows are the evidence. The identity, ordering, outcome and answer checks are the ones a
        populated replay uses. Every partial or conflicting record stays uncertain, and a shutdown claim stays active.
        """
        times = session.get("time") if isinstance(session.get("time"), dict) else {}
        idle, busy, outcome = times.get("idle"), times.get("busy"), session.get("outcome")
        if outcome is None and idle is None and busy is None:
            # Nothing ran for this session. A turn or terminal row without any execution record is conflicting.
            conflict = any(row.get("id") == turn_id or row.get("type") == "idle" for row in messages)
            return self._observation("uncertain" if conflict else "absent")
        if not _timestamp(busy) or (idle is not None and not _timestamp(idle)):
            return self._observation("uncertain")
        if outcome is None:
            # A claim with no terminal row: a shutdown interrupt writes no idle row and keeps the claim.
            return self._observation("active" if idle is None else "uncertain")
        if (outcome not in {"succeeded", "failed", "interrupted"} or not _timestamp(idle) or busy > idle
                or not self._model_matches(session.get("model"), model)
                or sum(row.get("type") == "idle" for row in messages) != 1
                # Exact turn identity and text come before any terminal outcome, interrupted included.
                or self._settled_turn(messages, turn_id, outcome) is None):
            return self._observation("uncertain")
        # The newest idle row carries the failure's error (2.5.1 message-updater: idle("failed", error)).
        return self._settled(messages, turn_id, model, outcome, messages[0].get("error"))

    @staticmethod
    def _settled_turn(messages: list[dict[str, Any]], turn_id: str, outcome: str | None) -> int | None:
        """Index of this probe's user row when the newest row is its own terminal idle with ``outcome``."""
        user = next((i for i, row in enumerate(messages) if row.get("type") == "user"), None)
        if (user is None or messages[user].get("id") != turn_id or messages[user].get("text") != PROBE_TEXT
                or messages[0].get("type") != "idle" or messages[0].get("outcome") != outcome
                or any(row.get("type") == "idle" for row in messages[1:user])):
            return None
        return user

    def _completed_answer(self, messages: list[dict[str, Any]], user: int, model: tuple[str, str, str]) -> bool:
        assistant = next((row for row in messages[1:user] if row.get("type") == "assistant"), None)
        return bool(assistant and self._model_matches(assistant.get("model"), model)
                    and assistant.get("finish") == "stop" and isinstance(assistant.get("time"), dict)
                    and type(assistant["time"].get("completed")) in (int, float)
                    and isinstance(assistant.get("content"), list)
                    and any(isinstance(c, dict) and c.get("type") == "text"
                            and isinstance(c.get("text"), str) and c["text"].strip() for c in assistant["content"]))

    def _failure(self, error: Any) -> dict[str, Any]:
        """A confirmed failed execution: its typed error decides quota or other. Identity has already passed."""
        # A missing or non-string error type is still "other" (never ambiguous) and gets a generic reason.
        kind = error.get("type") if isinstance(error, dict) else None
        if not isinstance(kind, str):
            self.diagnostic = _UNRECOGNIZED_DIAGNOSTIC
            return self._observation("terminal", "other")
        self.diagnostic = (f"probe failed: {kind}" if _ERROR_TYPE_PATTERN.fullmatch(kind)
                           else _UNRECOGNIZED_DIAGNOSTIC)
        return self._observation("terminal", "quota" if kind in QUOTA_ERROR_TYPES else "other")

    @staticmethod
    def _observation(state: str, outcome: str | None = None, response_model: str | None = None,
                     response_provider: str | None = None, response_variant: str | None = None,
                     response_turn_id: str | None = None) -> dict[str, Any]:
        return {"state": state, "outcome": outcome, "response_model": response_model,
                "response_provider": response_provider, "response_variant": response_variant,
                "response_turn_id": response_turn_id}

    @_recorded
    def ensure_session(self, model: tuple[str, str, str], session_id: str) -> None:
        # Preflight makes roughly 11 + 3 per enabled project `opencode api` calls, each capped at 3 s.
        self._deadline = time.monotonic() + 11 * 3 + 3 * max(1, len(self.project_roots)) + 3
        self._config_preflight(model)
        self._verify_runtime_isolation(model)
        self._verify_provider_route(model)
        existing = self._session_optional(session_id)
        if existing is None:
            body = {"id": session_id, "title": PROBE_TITLE, "location": {"directory": str(self._location())},
                    "agent": PROBE_AGENT, "model": self._model_ref(model),
                    "metadata": {PROBE_METADATA_KEY: True}, "permissions": DENY_ALL}
            response = self._api("POST", "/api/session", body)
            existing = response.get("data") if isinstance(response, dict) else None
        if not isinstance(existing, dict):
            raise RuntimeError("Malformed probe session creation response")
        self._verify_session(existing, session_id)

    @_recorded
    def preflight(self, model: tuple[str, str, str], session_id: str, turn_id: str) -> None:
        """Every read and model switch that precedes the prompt POST.

        Runs before the controller persists a submit intent. Failure here means no
        prompt was sent, so the caller may safely retry the same turn later.
        """
        if self.reconcile(model, session_id, turn_id)["state"] != "absent":
            raise RuntimeError("Probe turn may already exist; refusing submission")
        path = f"/api/session/{urllib.parse.quote(session_id, safe='')}"
        if not self._model_matches(self._session(session_id).get("model"), model):
            self._api("POST", f"{path}/model", {"model": self._model_ref(model)}, empty=True)
        session = self._session(session_id)
        self._verify_session(session, session_id)
        if not self._model_matches(session.get("model"), model):
            raise RuntimeError("Probe model switch not verified")

    @_recorded
    def submit(self, model: tuple[str, str, str], session_id: str, turn_id: str) -> None:
        # Re-verify without a fresh model switch; the POST itself is idempotent by turn_id.
        if self.reconcile(model, session_id, turn_id)["state"] != "absent":
            raise RuntimeError("Probe turn may already exist; refusing submission")
        path = f"/api/session/{urllib.parse.quote(session_id, safe='')}"
        body = {"id": turn_id, "text": PROBE_TEXT, "delivery": "queue", "resume": True}
        response = self._api("POST", f"{path}/prompt", body)
        item = response.get("data") if isinstance(response, dict) else None
        if (not isinstance(item, dict) or item.get("id") != turn_id or item.get("type") != "user"
                or item.get("sessionID") != session_id):
            raise RuntimeError("Probe submission could not be verified")
