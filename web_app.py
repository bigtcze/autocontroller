#!/usr/bin/env python3
"""FastAPI adapter for the web service (issue #119). Imported only by the private venv python.

Thin over management.py: routes, pydantic models and middleware only. Business rules stay in management.py.
Started by `python3 management.py serve`, which execs this file with the venv interpreter.
"""
import argparse
import asyncio
import concurrent.futures
import contextlib
import threading
import hmac
import ipaddress
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi import Path as ApiPath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

import management as mgmt

# The OpenAPI document is the frontend's contract (web/tools/openapi generates types from it). The title and version
# are fixed on purpose: the product version would change the committed schema on every release.
API_TITLE = 'AutoController management API'
API_VERSION = '1'

SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})
API_PREFIX = '/api/v1'
SSE_POLL_SECONDS = 2
SSE_KEEPALIVE_SECONDS = 15
SSE_MAX_SECONDS = 60 * 60
class _SessionSlot:
    """One open session stream's slot in the per-app counter. release() is idempotent. A slot can be deferred: while a
    worker thread is still inside the stream, the release waits for that thread (the response's own end does not free it)."""

    def __init__(self, streams: dict):
        self._streams = streams
        self._held = True
        self._deferred = False

    def defer_release(self):
        """The stream's worker is still running: the response's end must not release the slot. The worker's done
        callback releases it (see _session_event_stream)."""
        self._deferred = True

    @property
    def deferred(self) -> bool:
        return self._deferred

    def release(self):
        if self._held:
            self._held = False
            self._streams['open'] = max(0, self._streams.get('open', 0) - 1)


class _SessionStreamResponse(StreamingResponse):
    """A session stream whose slot is released when the response call ends, unless a worker is still in flight (then
    the worker's completion releases it). Covers a body that finishes, a client that disconnects, and a send that raises
    before the body starts (the generator never runs, so nothing is deferred)."""

    def __init__(self, content, slot: _SessionSlot, **kwargs):
        super().__init__(content, **kwargs)
        self._slot = slot

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            if not self._slot.deferred:
                self._slot.release()


SESSION_STREAMS_MAX = 4  # concurrent session streams; each holds one executor thread (the status SSE shares it)
# One cap for every request body (the largest legitimate body is a settings document).
BODY_MAX_BYTES = 1024 * 1024


class _HttpError(Exception):
    """A management refusal mapped to one HTTP status and a stable error code."""

    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
GUI_NOT_INSTALLED = (
    '<!doctype html><meta charset="utf-8"><title>AutoController</title>'
    '<p>The AutoController web GUI is not installed. The API is available under /api/v1.</p>'
)


class SetupIn(BaseModel):
    # The generated token is 32 URL-safe characters; a shorter submission cannot be the real token.
    token: str = Field(min_length=16, max_length=256)
    password: str = Field(max_length=mgmt.PASSWORD_MAX + 1)


class LoginIn(BaseModel):
    password: str = Field(max_length=mgmt.PASSWORD_MAX + 1)


class PasswordIn(BaseModel):
    current_password: str = Field(max_length=mgmt.PASSWORD_MAX + 1)
    new_password: str = Field(max_length=mgmt.PASSWORD_MAX + 1)


class SettingsPutIn(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    config: dict


class SettingsPatchIn(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    changes: dict


class RoleIn(BaseModel):
    model: str = Field(min_length=1, max_length=256)
    variant: str | None = Field(default=None, max_length=32)


class ProviderPutIn(BaseModel):
    name: str | None = Field(default=None, max_length=mgmt.LABEL_MAX)
    compatibility: Literal['openai', 'anthropic'] | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    clear_base_url: bool = False
    models: list[str] | None = Field(default=None, max_length=512)
    keep_credentials: bool = False


class ProviderKeyIn(BaseModel):
    key: str = Field(min_length=1, max_length=8192)
    label: str | None = Field(default=None, max_length=mgmt.LABEL_MAX)
    answer: dict[str, Any] | None = None


class ProviderMethodIn(BaseModel):
    method: str = Field(min_length=1, max_length=128)
    label: str | None = Field(default=None, max_length=mgmt.LABEL_MAX)
    answer: dict[str, Any] | None = None


class ProviderCompleteIn(BaseModel):
    code: str = Field(min_length=1, max_length=4096)


class ProviderConfigIn(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    providers: dict[str, Any]


class ModelCapabilitiesIn(BaseModel):
    tools: bool | None = None
    temperature: bool | None = None
    input: list[str] | None = Field(default=None, max_length=8)
    output: list[str] | None = Field(default=None, max_length=8)


class ModelLimitIn(BaseModel):
    context: int | None = None
    input: int | None = None
    output: int | None = None


class ModelCostIn(BaseModel):
    input: float | None = None
    output: float | None = None
    cache_read: float | None = None
    cache_write: float | None = None


class ProviderModelIn(BaseModel):
    """A custom model: either the full metadata (name, limit, capabilities, optional cost and reasoning_efforts), or
    alias_of 'provider/model' to copy a catalog model's limit, capabilities and cost under this id."""
    name: str | None = Field(default=None, max_length=128)
    limit: ModelLimitIn | None = None
    capabilities: ModelCapabilitiesIn | None = None
    cost: ModelCostIn | None = None
    reasoning_efforts: list[str] | None = Field(default=None, max_length=16)
    alias_of: str | None = Field(default=None, max_length=256)


# ---- response contracts. Each model mirrors what management.py returns; extra keys are allowed so a field the
# model does not name is still serialized (response_model must never strip data). Open documents use dict[str, Any].

class _Out(BaseModel):
    model_config = ConfigDict(extra='allow')


class ErrorOut(BaseModel):
    """Every refusal: a stable machine code in `error` and a human-readable `detail` (may be empty)."""
    error: str
    detail: str


class HealthOut(_Out):
    status: Literal['ok']


class SetupStatusOut(_Out):
    required: bool


class CsrfOut(_Out):
    csrf_token: str


class SessionOut(_Out):
    authenticated: Literal[True]
    csrf_token: str


class UnitSummaryOut(_Out):
    """A systemd unit as lifecycle reports it: state is 'unknown' when the unit cannot be read."""
    state: str
    sub: str | None = None
    restarts: int | None = None


class ControllerOut(_Out):
    running: bool
    health: Literal['healthy', 'unhealthy', 'unknown']
    unit: UnitSummaryOut


class RestartOut(_Out):
    """The runtime's automatic restart: when its current activation began and how many restarts systemd counted.

    No age is sent: it would change on every poll and make every snapshot differ. The UI shows the time, not an age.
    """
    at: str
    restarts: int


class RuntimeUnitOut(_Out):
    live: bool
    health: Literal['healthy', 'unhealthy', 'unknown']
    last_restart: RestartOut | None = None
    unit: UnitSummaryOut


class WebUnitOut(_Out):
    unit: UnitSummaryOut


class DatabaseOut(_Out):
    """controller.db as status reads it. pending_migration: an older schema the controller has not migrated yet (#301)."""
    state: Literal['normal', 'pending_migration', 'absent', 'unreadable']


class StatusOut(_Out):
    version: str
    controller: ControllerOut
    runtime: RuntimeUnitOut
    web: WebUnitOut
    drain: dict[str, bool]
    pending: dict[str, bool | Literal['unknown']]
    apply: dict[str, Any]
    database: DatabaseOut
    projects: dict[str, str]


class TaskSummaryOut(_Out):
    kind: str | None = None
    number: int | None = None
    url: str | None = None
    phase: str | None = None
    pr_number: int | None = None


class ReleaseSummaryOut(_Out):
    type: str | None = None
    phase: str | None = None
    tag: str | None = None
    number: int | None = None


class ActivityWorkOut(_Out):
    kind: str | None = None
    number: int | None = None
    title: str | None = None
    url: str | None = None


class ActivityBlockerOut(_Out):
    code: str
    kind: str | None = None
    number: int | None = None
    title: str | None = None
    url: str | None = None
    since: str | None = None
    until: str | None = None
    reason: str | None = None


class ActivityOut(_Out):
    """What the project is doing and what holds it (issue #357). Times are ISO-8601 UTC. session_id is set only when
    the runtime confirmed the owned task's session (evidence 'session'); otherwise it is null."""
    code: str
    evidence: Literal['session', 'worker', 'state']
    work: ActivityWorkOut | None = None
    since: str | None = None
    until: str | None = None
    reason: str | None = None
    session_id: str | None = None
    blockers: list[ActivityBlockerOut] = []


class ProjectOut(_Out):
    name: str
    repo: str | None
    enabled: bool
    state: str
    task: TaskSummaryOut | None = None
    release: ReleaseSummaryOut | None = None
    activity: ActivityOut | None = None


class ProjectsOut(_Out):
    projects: list[ProjectOut]


class LogFileOut(_Out):
    name: str
    size: int
    mtime: int


class LogsOut(_Out):
    logs: list[LogFileOut]


class EngramOut(_Out):
    state: str
    cause: str | None = None
    problems: list[str]
    notes: list[str]
    next_step: str | None = None
    evidence: str
    phase: str | None = None


class MemoryItemOut(_Out):
    """One knowledge record in the list. `title` comes from the stored entry; text is plain data, never interpreted."""
    id: int
    scope: str
    repo: str
    title: str | None = None
    status: str
    created_at: Any = None
    updated_at: Any = None
    revision: int


class MemoryScopeOut(_Out):
    id: str
    label: str
    repo: str | None = None
    removed: bool


class MemoryListOut(_Out):
    items: list[MemoryItemOut]
    total: int
    page: int
    page_size: int
    scopes: list[MemoryScopeOut]


class MemoryDetailOut(_Out):
    id: int
    scope: str
    key: str | None = None
    title: str | None = None
    status: str
    trigger: str | None = None
    lesson: str | None = None
    proof: str | None = None
    evidence: list[Any]
    origins: list[Any]
    confirmations: list[Any]
    created_at: Any = None
    updated_at: Any = None
    revision: int


class MemoryEditIn(BaseModel):
    """Editable fields only. `revision` is the revision the client loaded; a stale one is a 409. Unknown keys are refused."""
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)
    title: str
    trigger: str
    lesson: str
    proof: str | None = None


class MemoryDeleteIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)


class MemoryDeletedOut(_Out):
    id: int
    scope: str
    deleted: bool


class RuntimeOut(_Out):
    version: str
    live: bool


class RoleValueOut(_Out):
    model: str
    variant: str | None = None


class SessionOutView(_Out):
    id: str | None = None
    parent_id: str | None = None
    project: str
    directory: str | None = None
    title: str | None = None
    title_truncated: bool
    role: str | None = None
    model: dict[str, Any]
    outcome: str | None = None
    timing: dict[str, Any]
    tokens: dict[str, Any] | None = None
    cost: float | None = None
    ticket: int | None = None
    activity: dict[str, Any] | None = None


class SessionListOut(_Out):
    items: list[SessionOutView]
    cursor: str | None = None
    truncated: bool


class SessionDetailOut(_Out):
    session: SessionOutView
    children: list[SessionOutView]
    children_truncated: bool
    association: Literal['controller', 'other', 'unknown']
    pr_number: int | None = None
    ticket: int | None = None


class SessionMessagesOut(_Out):
    items: list[dict[str, Any]]
    cursor: str | None = None
    truncated: bool


class SessionDiffOut(_Out):
    files: list[dict[str, Any]]
    truncated: bool


class UnifiedLogsOut(_Out):
    """One log page, always newest first. `older` is the OLDEST row the walk examined and `newest` the NEWEST row it
    examined (examined, not only shown: a page of non-matching rows still moves both cursors). Pass `older` to page
    back and `newest` as `after` to follow live. `truncated` means a further page may exist within the bounds."""
    available: bool
    reason: str | None = None
    items: list[dict[str, Any]]  # always newest first
    older: str | None = None
    newest: str | None = None
    truncated: bool


class TroubleshootingOut(_Out):
    generated_at: int
    status: dict[str, Any]
    engram: dict[str, Any]
    components: dict[str, Any]
    runtime: dict[str, Any]
    controller: dict[str, Any]
    projects: list[dict[str, Any]] | dict[str, Any]
    logs: dict[str, Any]


class RolesOut(_Out):
    roles: dict[str, RoleValueOut | None]
    restart_hint: str


class OperatorSettingsIn(BaseModel):
    """The OMO operator settings document and the revision the client read. The document's keys and values are checked
    by omo_config.validate_operator (the one allow-list): this model only takes a JSON object, so no schema is repeated."""
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(min_length=1, max_length=128)
    settings: dict[str, Any]


class OperatorRevisionIn(BaseModel):
    """The revision the client read, for a reset (DELETE)."""
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(min_length=1, max_length=128)


class OperatorSettingsOut(_Out):
    settings: dict[str, Any] | None
    present: bool
    problem: str | None = None
    revision: str


class OmoRoleRowOut(_Out):
    """One role's effective OMO row (omo_effective). Model and variant are the stored row or the managed default; a
    None temperature, skills or mcps means OMO's default applies (the UI says so, not 'none')."""
    model: str | None
    variant: str | None
    source: str
    temperature: float | None
    skills: list[str] | None
    mcps: list[str] | None
    catalog_warning: str | None
    mcp_warning: str | None = None


class OmoEffectiveOut(_Out):
    """The effective OMO configuration (omo_effective): per role, the version pair and pending. The global settings are
    the saved document (GET omo-settings), not repeated here."""
    roles: dict[str, OmoRoleRowOut] | None
    versions: dict[str, str | None]
    problem: str | None = None
    pending: bool | str | None = None


class SettingsOut(_Out):
    revision: str
    config: dict[str, Any]


class ApplyLaunchOut(_Out):
    unit: str
    started: bool


class UpdateIn(BaseModel):
    # The exact stable tag the user confirmed in the GUI; the management layer validates it again (vX.Y.Z only).
    tag: str = Field(min_length=1, max_length=64)


class RollbackIn(BaseModel):
    # An explicit choice from the confirmed dialog; never inferred. True puts the previous release's state copy back.
    # StrictBool: only a JSON true/false is accepted. Lax mode would coerce "yes" or 1 to True and start a state restore.
    restore_state: StrictBool


class UpdateLaunchOut(_Out):
    unit: str
    started: bool


class UpdatesStatusOut(_Out):
    installed: dict[str, Any]
    rollback: dict[str, Any]
    update_unit: dict[str, Any]
    lock_held: bool
    transition_pending: bool
    record: dict[str, Any] | None
    recovery: str | None


class UpdatesAvailableOut(_Out):
    installed: str | None
    available: dict[str, Any] | None
    reason: str | None


class OnboardingIn(BaseModel):
    url: str = Field(min_length=1, max_length=300)
    add_ruleset: bool = False
    project_number: int | None = Field(default=None, ge=1, le=999999999)


class OnboardingLaunchOut(_Out):
    unit: str
    started: bool


class OnboardingOut(_Out):
    record: dict[str, Any] | None
    unit: dict[str, Any]


class GithubStatusOut(_Out):
    logged_in: bool
    token_env: bool
    scopes: list[str]
    required_scopes: list[str]
    missing_scopes: list[str]
    ok: bool


class GithubConnectOut(_Out):
    status: str
    attempt_id: str | None = None
    code: str | None = None
    url: str | None = None
    expires: int | None = None


class GithubAttemptOut(_Out):
    status: str
    message: str | None = None


class GithubRepositoriesOut(_Out):
    repositories: list[dict[str, Any]]


class GithubProjectsOut(_Out):
    owner: str
    projects: list[dict[str, Any]]


class BacklogOut(_Out):
    project: str
    items: list[dict[str, Any]]


class ReleasesOut(_Out):
    releases: list[dict[str, Any]]
    available: bool
    # Why release state is unavailable (or 'normal' when it is read): 'pending migration' for a stopped upgrade (#301),
    # 'not activated yet', or 'unreadable'. The page words each differently.
    database: Literal['normal', 'pending migration', 'not activated yet', 'unreadable']


class GithubReleasesOut(_Out):
    project: str
    releases: list[dict[str, Any]]


class RecoveryPendingOut(_Out):
    nonce: str | None = None
    requested_at: Any = None
    task: Any = None
    execution: Any = None


class RecoveryOut(_Out):
    project: str
    pending: RecoveryPendingOut | None
    pending_problem: str | None
    result: dict[str, Any] | None


class OkOut(_Out):
    status: Literal['ok']


class ProviderMethodOut(_Out):
    """A sign-in method of a provider: oauth/external carry `id`; key and env carry no id. Command methods are absent."""
    type: str
    id: str | None = None
    label: str | None = None
    form: Any = None
    names: list[str] | None = None


class ProviderConnectionOut(_Out):
    """A connection. Never a credential value: credential connections carry an id and label, env connections a name."""
    type: str
    id: str | None = None
    label: str | None = None
    method: str | None = None
    name: str | None = None
    status: Any = None


class ProviderOut(_Out):
    id: str
    name: str | None = None
    methods: list[ProviderMethodOut]
    connections: list[ProviderConnectionOut]
    configured: bool
    custom: bool
    compatibility: str | None = None
    base_url: str | None = None
    models: list[str]


class ProvidersOut(_Out):
    providers: list[ProviderOut]


class ProviderStatusOut(_Out):
    status: str


class ProviderOauthOut(_Out):
    attempt_id: str
    url: str | None = None
    instructions: str | None = None
    mode: str | None = None
    paste: bool
    expires: Any = None


class ProviderOauthStatusOut(_Out):
    status: str | None = None
    message: str | None = None


class ProviderWriteOut(_Out):
    configured: bool | None = None
    removed: bool | None = None
    credentials_removed: int | None = None
    reloaded: bool
    # True while the controller process runs: the change is saved and takes effect at the next apply (reloaded is false).
    pending_apply: bool


class ProviderModelsOut(_Out):
    models: list[str]


class CatalogModelOut(_Out):
    provider: str
    id: str
    model_id: str
    name: str
    family: str | None = None
    limit: dict[str, int | None]
    capabilities: dict[str, Any]
    variants: list[str]
    cost: dict[str, float | None] | None = None
    status: str | None = None
    alias_of: str | None = None
    refreshed_at: float | None = None


class ModelsOut(_Out):
    models: list[CatalogModelOut]
    source: Literal['cache']


class ModelsRefreshOut(_Out):
    refreshed: int
    source: Literal['runtime']


class ProviderConfigOut(_Out):
    revision: str
    providers: dict[str, Any]


class McpIn(BaseModel):
    """One native MCP server: the entry as OpenCode reads it (`type` local or remote, `disabled`, ...). Validated by
    management.py; extra keys are refused there, so no secret is accepted under an unknown name."""
    model_config = ConfigDict(extra='allow')


class McpConfigIn(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    mcp: dict[str, Any]


class McpServerOut(_Out):
    name: str
    source: str
    entry: dict[str, Any] | None = None
    status: dict[str, Any] | None = None
    integration_id: str | None = None


class McpListOut(_Out):
    revision: str
    servers: list[McpServerOut]
    runtime_error: str | None = None


class McpWriteOut(_Out):
    name: str
    entry: dict[str, Any]
    integration_id: str | None = None


class McpToolsOut(_Out):
    name: str
    status: dict[str, Any] | None = None
    tools: list[str]


class McpDeletedOut(_Out):
    deleted: bool


class McpServerTestOut(_Out):
    name: str
    status: dict[str, Any]


class McpConfigOut(_Out):
    revision: str
    mcp: dict[str, Any]


class ProviderConfigWriteOut(ProviderConfigOut):
    # A write always reports the apply outcome (see ProviderWriteOut); the read has no such fields.
    reloaded: bool
    pending_apply: bool


# Documented error responses. The codes match web_app's handlers. Every 422 is ErrorOut: body and path validation
# answer `invalid_request` with the field names only (see the RequestValidationError handler).
_E: dict[str, Any] = {'model': ErrorOut}
# Each ERR_* value is FastAPI's `responses=` mapping (status code to OpenAPI fragment). ResponseSpec types the shared
# definitions here, so every route's `responses={**ERR_...}` is checked; the route handlers stay unannotated.
ResponseSpec = dict[int | str, dict[str, Any]]
ERR_UNAUTH: ResponseSpec = {401: {**_E, 'description': 'No valid session cookie (`unauthenticated`).'}}
ERR_CSRF: ResponseSpec = {403: {**_E, 'description': '`csrf_failed` (missing or wrong X-CSRF-Token) or `bad_origin`.'}}
ERR_MUTATION: ResponseSpec = {415: {**_E, 'description': '`json_required`: mutations need application/json.'}, **ERR_CSRF}
ERR_BUSY: ResponseSpec = {409: {**_E, 'description': '`conflict`, `busy` or `refused`: the management layer refused the change.'}}
ERR_NOT_FOUND: ResponseSpec = {404: {**_E, 'description': '`not_found`: unknown project, role or log.'}}
ERR_RUNTIME: ResponseSpec = {503: {**_E, 'description': '`runtime_unavailable` (the runtime is not reachable), '
                                                       '`runtime_not_ready` (it answers but its catalog is still loading; '
                                                       'retry) or `auth_unavailable`.'}}
ERR_MEMORY: ResponseSpec = {503: {**_E, 'description': '`memory_unavailable`: the memory store is missing or unreadable, Engram is '
                                                       'unreachable, or a mutation is refused while the adapter failure marker exists.'}}
ERR_SETTINGS: ResponseSpec = {422: {**_E, 'description': '`invalid_settings` or `invalid_request`.'}}
# Routes with a body or path parameter: a validation failure or a management refusal is ErrorOut (`invalid_request`,
# or `invalid_settings` for settings). Declaring 422 here also stops FastAPI adding its own HTTPValidationError.
ERR_BODY: ResponseSpec = {422: {**_E, 'description': '`invalid_request` (a body or path field failed validation; `detail` names the '
                                                     'fields only) or `invalid_settings`.'}}
ERR_RATE: ResponseSpec = {429: {**_E, 'description': '`rate_limited`: too many failed attempts; see the Retry-After header.'}}
ERR_SETUP: ResponseSpec = {403: {**_E, 'description': '`invalid_setup_token`.'},
                           409: {**_E, 'description': '`already_configured`: an administrator already exists.'}}
ERR_LOGIN: ResponseSpec = {401: {**_E, 'description': '`invalid_credentials`.'}}
ERR_PASSWORD: ResponseSpec = {403: {**_E, 'description': '`invalid_current_password`.'}}
ERR_PROVIDER: ResponseSpec = {422: {**_E, 'description': '`provider_error`: the runtime or the endpoint refused; `detail` is its message.'}}
ERR_PROVIDER_CONFLICT: ResponseSpec = {409: {**_E, 'description': '`refused` (still referenced), `credentials_would_move` (a stored credential '
                                                                  'would be sent elsewhere: confirm with keep_credentials), '
                                                                  '`conflict` (config changed) or `busy`.'}}


def _error(status: int, code: str, detail: str = '', headers: dict | None = None) -> JSONResponse:
    return JSONResponse({'error': code, 'detail': detail}, status_code=status, headers=headers)


_DIAG_LIMIT = 600


def _chain_text(exc: BaseException) -> str:
    """The class names and messages of the exception and its causes, joined in order (diagnostics only)."""
    return ' <- '.join(f'{e.__class__.__name__}: {e}' for e in mgmt.error_chain(exc))


def _log_diagnostic(code: str, exc: BaseException, root: Path | None = None, *, always: bool = False,
                    detail: str = '', status: int = 500):
    """One bounded line on stderr (the service journal) for a refusal or an internal failure, when
    management.log_worthy says so. The text is the class names and messages of the cause chain, scrubbed with the
    runtime secrets and collapsed to one line. Never raises, never changes the response: a logging failure is
    swallowed."""
    try:
        if not mgmt.log_worthy(exc, detail, status, always):
            return
        secrets = mgmt._runtime_secrets(root) if root is not None else ()
        text = _chain_text(exc)
        if always:
            # Unhandled failures name the last frames as file:line function (no source lines, no locals). They come
            # first, so a long message cannot push them past the limit.
            frames = traceback.extract_tb(exc.__traceback__)[-4:]
            where = ' <- '.join(f'{Path(f.filename).name}:{f.lineno} {f.name}' for f in reversed(frames))
            text = f'[{where}] {text}'
        text = mgmt._redact_text(text, secrets, limit=_DIAG_LIMIT)
        text = re.sub(r'[\x00-\x1f\x7f]+', ' ', text).strip()  # control characters and newlines collapse to a space
        print(f'web error {code}: {text}', file=sys.stderr, flush=True)
    except Exception:
        pass


def _secure(request: Request) -> bool:
    return request.state.scheme == 'https'


def _throttle_check(request: Request):
    """Refuses (429 + Retry-After) while the client or the global key is locked."""
    throttle = request.app.state.throttle
    client = request.state.client
    wait = max(throttle.retry_after(client), throttle.retry_after(mgmt.GLOBAL_THROTTLE_KEY))
    if wait > 0:
        return _error(429, 'rate_limited', 'too many failed attempts', {'Retry-After': str(wait)})
    return None


def _current_session(request: Request):
    session = request.app.state.sessions.get(request.cookies.get(mgmt.SESSION_COOKIE))
    return session


def _require_session(request: Request) -> dict:
    session = _current_session(request)
    if session is None:
        raise _Unauthorized()
    return session


class _Unauthorized(Exception):
    pass


def _require_csrf(request: Request, session: Annotated[dict, Depends(_require_session)]) -> dict:
    token = request.headers.get('x-csrf-token', '')
    if not hmac.compare_digest(token.encode('utf-8'), session['csrf'].encode('utf-8')):
        raise _CsrfFailed()
    return session


class _CsrfFailed(Exception):
    pass


def _static_file(root: str, path: str) -> str | None:
    """The real file for a request path under the resolved root, or None. Containment is checked on the resolved
    path before any file access, so '..', absolute paths and symlinks cannot reach a file outside root."""
    try:
        target = os.path.realpath(os.path.join(root, path))
    except (ValueError, OSError):  # for example a NUL byte: not a file
        return None
    if target.startswith(root + os.sep) and os.path.isfile(target):
        return target
    return None


def create_app(install_root: Path, web: dict) -> FastAPI:
    state = mgmt.web_state_dir(install_root)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Corrupt auth.json raises here: the service refuses to start instead of offering login or setup.
    mgmt.read_auth(state)
    setup_path = mgmt.ensure_setup_token(state)
    dist = install_root / 'web' / 'dist'
    trusted = [ipaddress.ip_network(item, strict=False) for item in web['trusted_proxies']]

    # B3: every route, before its body is parsed. Pinned fastapi 0.170 (max_body_size); the response is a 413.
    app = FastAPI(title=API_TITLE, version=API_VERSION, docs_url=None, redoc_url=None, openapi_url=None,
                  max_body_size=BODY_MAX_BYTES)
    app.state.sessions = mgmt.SessionStore()
    app.state.throttle = mgmt.LoginThrottle()
    app.state.session_streams = {'open': 0}
    # Session-stream reads run here, not in the default pool the status stream also uses (N2). One worker per allowed
    # stream: a slot is held until its worker ends, so the cap bounds the threads.
    app.state.session_executor = concurrent.futures.ThreadPoolExecutor(max_workers=SESSION_STREAMS_MAX,
                                                                       thread_name_prefix='session-stream')
    app.state.setup_token_path = setup_path
    root = install_root

    @app.exception_handler(_Unauthorized)
    async def _unauthorized(request: Request, exc: _Unauthorized):
        return _error(401, 'unauthenticated', 'sign in first')

    @app.exception_handler(_CsrfFailed)
    async def _csrf(request: Request, exc: _CsrfFailed):
        return _error(403, 'csrf_failed', 'missing or invalid X-CSRF-Token')

    @app.exception_handler(mgmt.ManagementError)
    async def _management_error(request: Request, exc: mgmt.ManagementError):
        status, code, detail = mgmt.public_error(exc)
        _log_diagnostic(code, exc, root, detail=detail, status=status)
        return _error(status, code, detail)

    @app.exception_handler(_HttpError)
    async def _http_error(request: Request, exc: _HttpError):
        return _error(exc.status, exc.code, exc.detail)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # FastAPI's default body echoes each rejected `input`, which can be a submitted key: report the field only.
        fields = sorted({'.'.join(str(part) for part in err.get('loc', ())[1:]) for err in exc.errors()} - {''})
        message = ('invalid request field: ' + ', '.join(fields)) if fields else 'invalid request body'
        return _error(422, 'invalid_request', message)

    @app.middleware('http')
    async def _edge(request: Request, call_next):
        """Resolves client/scheme/host once, enforces JSON + Origin on API mutations, adds security headers."""
        try:
            client, scheme, host = mgmt.resolve_request(
                request.client.host if request.client else '', {k.lower(): v for k, v in request.headers.items()},
                trusted)
        except mgmt.ProxyHeaderError as exc:
            return _error(400, 'bad_forwarded_headers', exc.detail)
        request.state.client = client
        request.state.scheme = scheme
        request.state.host = host
        is_api = request.url.path.startswith(API_PREFIX + '/') or request.url.path == API_PREFIX
        if is_api and request.method not in SAFE_METHODS:
            media = request.headers.get('content-type', '').split(';')[0].strip().lower()
            if media != 'application/json':
                return _error(415, 'json_required', 'mutations require application/json')
            origin = request.headers.get('origin')
            if origin is not None and origin.lower() != f'{scheme}://{host}'.lower():
                return _error(403, 'bad_origin', 'Origin does not match the external origin')
        try:
            response = await call_next(request)
        except Exception as exc:
            # An unhandled failure: a fixed 500 with the security headers. Framework HTTP exceptions are handled by
            # FastAPI before they reach here; cancellation and disconnects are BaseException and are not caught.
            _log_diagnostic('internal_error', exc, root, always=True)
            response = _error(500, 'internal_error', 'internal error; see the service log')
        for name, value in mgmt.SECURITY_HEADERS.items():
            response.headers[name] = value
        if is_api and 'Cache-Control' not in response.headers:
            # Routes that set their own policy (the SSE stream: no-cache) keep it; everything else is no-store.
            response.headers['Cache-Control'] = 'no-store'
        return response

    def _session_response(token: str, csrf: str, request: Request, body: dict):
        response = JSONResponse(body)
        response.set_cookie(mgmt.SESSION_COOKIE, token, httponly=True, samesite='strict', secure=_secure(request),
                            path='/', max_age=mgmt.SESSION_ABSOLUTE_SECONDS)
        return response

    @app.get(f'{API_PREFIX}/health', response_model=HealthOut)
    async def health():
        return {'status': 'ok'}

    @app.get(f'{API_PREFIX}/setup', response_model=SetupStatusOut)
    def setup_status():
        return {'required': mgmt.read_auth(state) is None}

    @app.post(f'{API_PREFIX}/setup', response_model=CsrfOut,
              responses={**ERR_CSRF, **ERR_BUSY, **ERR_RUNTIME, **ERR_BODY, **ERR_RATE, **ERR_SETUP})
    def setup(body: SetupIn, request: Request):
        blocked = _throttle_check(request)
        if blocked:
            return blocked
        throttle = request.app.state.throttle
        if mgmt.read_auth(state) is not None:
            return _error(409, 'already_configured', 'an admin already exists')
        try:
            mgmt.create_admin(state, body.password, body.token)
        except mgmt.SetupTokenError as exc:
            throttle.failure(request.state.client)
            throttle.failure(mgmt.GLOBAL_THROTTLE_KEY)
            status, code, detail = mgmt.public_error(exc)
            return _error(status, code, detail)
        except mgmt.SetupError as exc:
            status, code, detail = mgmt.public_error(exc)
            return _error(status, code, detail)
        request.app.state.setup_token_path = None
        token, csrf = request.app.state.sessions.create()
        return _session_response(token, csrf, request, {'csrf_token': csrf})

    @app.post(f'{API_PREFIX}/login', response_model=CsrfOut,
              responses={**ERR_LOGIN, **ERR_RATE, **ERR_RUNTIME, **ERR_BODY})
    def login(body: LoginIn, request: Request):
        blocked = _throttle_check(request)
        if blocked:
            return blocked
        throttle = request.app.state.throttle
        if not mgmt.verify_login(state, body.password):
            throttle.failure(request.state.client)
            throttle.failure(mgmt.GLOBAL_THROTTLE_KEY)
            return _error(401, 'invalid_credentials', 'wrong password')
        throttle.success(request.state.client)
        token, csrf = request.app.state.sessions.create()
        return _session_response(token, csrf, request, {'csrf_token': csrf})

    @app.post(f'{API_PREFIX}/logout', response_model=OkOut, responses={**ERR_UNAUTH, **ERR_MUTATION})
    async def logout(request: Request, session: Annotated[dict, Depends(_require_csrf)]):
        request.app.state.sessions.delete(request.cookies.get(mgmt.SESSION_COOKIE, ''))
        response = JSONResponse({'status': 'ok'})
        response.delete_cookie(mgmt.SESSION_COOKIE, path='/', httponly=True, samesite='strict',
                               secure=_secure(request))
        return response

    @app.get(f'{API_PREFIX}/session', response_model=SessionOut, responses={**ERR_UNAUTH})
    async def session_status(session: Annotated[dict, Depends(_require_session)]):
        return {'authenticated': True, 'csrf_token': session['csrf']}

    @app.post(f'{API_PREFIX}/password', response_model=OkOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RATE, **ERR_PASSWORD, **ERR_RUNTIME, **ERR_BODY})
    def password(body: PasswordIn, request: Request, session: Annotated[dict, Depends(_require_csrf)]):
        blocked = _throttle_check(request)
        if blocked:
            return blocked
        throttle = request.app.state.throttle
        changed = mgmt.change_password(state, body.current_password, body.new_password)
        if not changed:
            throttle.failure(request.state.client)
            throttle.failure(mgmt.GLOBAL_THROTTLE_KEY)
            return _error(403, 'invalid_current_password', 'current password is wrong')
        throttle.success(request.state.client)
        current = request.cookies.get(mgmt.SESSION_COOKIE, '')
        request.app.state.sessions.revoke_others(current)
        return {'status': 'ok'}

    @app.get(f'{API_PREFIX}/openapi.json', responses={**ERR_UNAUTH})
    async def openapi(session: Annotated[dict, Depends(_require_session)]):
        return _public_openapi(app)

    # ---- slice B: read routes (session required). Business logic lives in management.py; these only adapt HTTP.
    root = install_root

    def _call(fn, *args, **kwargs):
        """Run one management call; map its refusals to HTTP. Used by every slice-B route."""
        try:
            return fn(*args, **kwargs)
        except mgmt.ManagementError as exc:
            # One mapping for every route (management.public_error); the detail is the authored text, never str(exc).
            status, code, detail = mgmt.public_error(exc)
            _log_diagnostic(code, exc, root, detail=detail, status=status)
            raise _HttpError(status, code, detail) from exc

    @app.get(f'{API_PREFIX}/status', dependencies=[Depends(_require_session)], response_model=StatusOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def status_route():
        return _call(mgmt.status, root)

    @app.get(f'{API_PREFIX}/projects', dependencies=[Depends(_require_session)], response_model=ProjectsOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def projects_route():
        # Only this route reads the runtime session evidence (status() and diagnostics do not).
        return {'projects': _call(mgmt.projects, root, sessions=True)}

    @app.get(f'{API_PREFIX}/projects/{{name}}/diagnostics', dependencies=[Depends(_require_session)],
             response_model=dict[str, Any], responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BUSY, **ERR_BODY})
    def diagnostics_route(name: str):
        return _call(mgmt.project_diagnostics, root, name)

    @app.get(f'{API_PREFIX}/projects/{{name}}/recovery', dependencies=[Depends(_require_session)],
             response_model=RecoveryOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BODY})
    def recovery_get(name: str):
        return _call(mgmt.recovery_status, root, name)

    @app.post(f'{API_PREFIX}/projects/{{name}}/recovery', response_model=dict[str, Any],
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_BUSY, **ERR_BODY})
    def recovery_post(name: str, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.recovery_submit, root, name)

    @app.get(f'{API_PREFIX}/projects/{{name}}/logs', dependencies=[Depends(_require_session)], response_model=LogsOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BODY})
    def logs_route(name: str):
        return {'logs': _call(mgmt.project_logs, root, name)}

    @app.get(f'{API_PREFIX}/projects/{{name}}/logs/{{file_name}}', dependencies=[Depends(_require_session)],
             response_class=Response, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BODY})
    def log_tail_route(name: str, file_name: str):
        data = _call(mgmt.project_log_tail, root, name, file_name)
        return Response(content=data, media_type='text/plain; charset=utf-8')

    @app.get(f'{API_PREFIX}/engram', dependencies=[Depends(_require_session)], response_model=EngramOut,
             responses={**ERR_UNAUTH, **ERR_BUSY})
    def engram_route():
        return _call(mgmt.engram, root)

    # Knowledge browser (issue #137). Reads never start Engram; mutations hold adapter.lock inside memory.py.
    @app.get(f'{API_PREFIX}/memory', dependencies=[Depends(_require_session)], response_model=MemoryListOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_MEMORY, **ERR_BODY})
    def memory_list_route(scope: str | None = None,
                          status: Literal['candidate', 'confirmed', 'shared', 'retired'] | None = None,
                          q: str | None = None, page: Annotated[int, Query(ge=1, le=10**6)] = 1,
                          page_size: Annotated[int, Query(ge=1, le=100)] = 25):
        return _call(mgmt.memory_browse, root, scope=scope, status=status, q=q, page=page, page_size=page_size)

    @app.get(f'{API_PREFIX}/memory/{{scope}}/{{ident}}', dependencies=[Depends(_require_session)],
             response_model=MemoryDetailOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_MEMORY, **ERR_BODY})
    def memory_detail_route(scope: str, ident: Annotated[int, ApiPath(ge=1, le=2**63 - 1)]):
        return _call(mgmt.memory_detail, root, scope, ident)

    @app.patch(f'{API_PREFIX}/memory/{{scope}}/{{ident}}', dependencies=[Depends(_require_csrf)],
               response_model=MemoryDetailOut,
               responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_BUSY, **ERR_MEMORY, **ERR_BODY})
    def memory_update_route(scope: str, ident: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], body: MemoryEditIn):
        return _call(mgmt.memory_update, root, scope, ident, body.model_dump(exclude_none=True))

    @app.delete(f'{API_PREFIX}/memory/{{scope}}/{{ident}}', dependencies=[Depends(_require_csrf)],
                response_model=MemoryDeletedOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_BUSY, **ERR_MEMORY, **ERR_BODY})
    def memory_delete_route(scope: str, ident: Annotated[int, ApiPath(ge=1, le=2**63 - 1)], body: MemoryDeleteIn):
        return _call(mgmt.memory_delete, root, scope, ident, body.revision)

    @app.get(f'{API_PREFIX}/runtime', dependencies=[Depends(_require_session)], response_model=RuntimeOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def runtime_route():
        return _call(mgmt.runtime_probe, root)

    @app.get(f'{API_PREFIX}/roles', dependencies=[Depends(_require_session)], response_model=RolesOut,
             responses={**ERR_UNAUTH})
    def roles_get():
        return _call(mgmt.roles_list, root)

    @app.get(f'{API_PREFIX}/settings', dependencies=[Depends(_require_session)], response_model=SettingsOut,
             responses={**ERR_UNAUTH, **ERR_SETTINGS})
    def settings_get():
        return _call(mgmt.read_settings, root)

    # ---- slice B: writes (session + CSRF + the middleware's JSON/Origin checks)

    @app.put(f'{API_PREFIX}/settings', response_model=SettingsOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_BODY})
    def settings_put(body: SettingsPutIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.put_settings, root, body.revision, body.config)

    @app.patch(f'{API_PREFIX}/settings', response_model=SettingsOut,
               responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_BODY})
    def settings_patch(body: SettingsPatchIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.patch_settings, root, body.revision, body.changes)

    @app.post(f'{API_PREFIX}/apply', status_code=202, response_model=ApplyLaunchOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME})
    def apply_post(session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.apply_launch, root)

    # #127 slice 3: AutoController's own update and rollback (the CLI runs in a transient unit). Reads are split: the
    # local status never waits on GitHub, and the live release read is its own route (the GUI polls only the status).
    @app.get(f'{API_PREFIX}/updates/status', dependencies=[Depends(_require_session)],
             response_model=UpdatesStatusOut, responses={**ERR_UNAUTH})
    def updates_status_get():
        return _call(mgmt.updates_status, root)

    @app.get(f'{API_PREFIX}/updates/available', dependencies=[Depends(_require_session)],
             response_model=UpdatesAvailableOut, responses={**ERR_UNAUTH})
    def updates_available_get():
        return _call(mgmt.updates_available, root)

    @app.post(f'{API_PREFIX}/updates/update', status_code=202, response_model=UpdateLaunchOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME, **ERR_SETTINGS})
    def updates_update_post(body: UpdateIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.update_launch, root, body.tag)

    @app.post(f'{API_PREFIX}/updates/rollback', status_code=202, response_model=UpdateLaunchOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME, **ERR_SETTINGS})
    def updates_rollback_post(body: RollbackIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.rollback_launch, root, body.restore_state)

    @app.post(f'{API_PREFIX}/onboarding', status_code=202, response_model=OnboardingLaunchOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME, **ERR_BODY})
    def onboarding_post(body: OnboardingIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.onboarding_launch, root, body.url, body.add_ruleset, body.project_number)

    @app.get(f'{API_PREFIX}/onboarding', dependencies=[Depends(_require_session)], response_model=OnboardingOut,
             responses={**ERR_UNAUTH})
    def onboarding_get():
        return _call(mgmt.onboarding_status, root)

    @app.get(f'{API_PREFIX}/github', dependencies=[Depends(_require_session)], response_model=GithubStatusOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def github_get():
        return _call(mgmt.github_status)

    @app.post(f'{API_PREFIX}/github/connect', status_code=202, response_model=GithubConnectOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME})
    def github_connect_post(session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.github_connect_start)

    @app.get(f'{API_PREFIX}/github/connect/{{attempt}}', dependencies=[Depends(_require_session)],
             response_model=GithubAttemptOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BODY})
    def github_connect_get(attempt: str):
        return _call(mgmt.github_connect_status, attempt)

    @app.delete(f'{API_PREFIX}/github/connect/{{attempt}}', dependencies=[Depends(_require_csrf)],
                response_model=GithubAttemptOut, responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_BODY})
    def github_connect_delete(attempt: str):
        return _call(mgmt.github_connect_cancel, attempt)

    @app.get(f'{API_PREFIX}/github/repositories', dependencies=[Depends(_require_session)],
             response_model=GithubRepositoriesOut, responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def github_repositories_get():
        return _call(mgmt.github_repositories, root)

    @app.get(f'{API_PREFIX}/github/projects', dependencies=[Depends(_require_session)],
             response_model=GithubProjectsOut, responses={**ERR_UNAUTH, **ERR_RUNTIME, **ERR_BODY})
    def github_projects_get(owner: str):
        return _call(mgmt.github_projects, owner)

    @app.get(f'{API_PREFIX}/releases', dependencies=[Depends(_require_session)], response_model=ReleasesOut,
             responses={**ERR_UNAUTH})
    def releases_get():
        return _call(mgmt.releases_list, root)

    @app.get(f'{API_PREFIX}/projects/{{name}}/backlog', dependencies=[Depends(_require_session)],
             response_model=BacklogOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def backlog_get(name: str):
        return _call(mgmt.project_backlog, root, name)

    @app.get(f'{API_PREFIX}/projects/{{name}}/github-releases', dependencies=[Depends(_require_session)],
             response_model=GithubReleasesOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def github_releases_get(name: str):
        return _call(mgmt.project_github_releases, root, name)

    @app.put(f'{API_PREFIX}/roles/{{role}}', response_model=RolesOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_BODY})
    def role_put(role: str, body: RoleIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.roles_set, root, role, body.model, body.variant)

    @app.delete(f'{API_PREFIX}/roles/{{role}}', response_model=RolesOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_BODY})
    def role_delete(role: str, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.roles_clear, root, role)

    # ---- OMO operator settings (issue #346): the allow-list is omo_config's; a save is pending until Apply.

    @app.get(f'{API_PREFIX}/omo-settings', dependencies=[Depends(_require_session)], response_model=OperatorSettingsOut,
             responses={**ERR_UNAUTH})
    def omo_settings_get():
        return _call(mgmt.operator_settings_read, root)

    @app.get(f'{API_PREFIX}/omo-effective', dependencies=[Depends(_require_session)], response_model=OmoEffectiveOut,
             responses={**ERR_UNAUTH})
    def omo_effective_get():
        return _call(mgmt.omo_effective, root)

    @app.put(f'{API_PREFIX}/omo-settings', response_model=OperatorSettingsOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_SETTINGS, **ERR_BODY})
    def omo_settings_put(body: OperatorSettingsIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.operator_settings_put, root, body.revision, body.settings)

    @app.delete(f'{API_PREFIX}/omo-settings', response_model=OperatorSettingsOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_SETTINGS, **ERR_BODY})
    def omo_settings_reset(body: OperatorRevisionIn, session: Annotated[dict, Depends(_require_csrf)]):
        return _call(mgmt.operator_settings_reset, root, body.revision)

    # ---- model catalog (issue #122): the persisted catalog is read without the runtime; refresh asks the live runtime.

    @app.get(f'{API_PREFIX}/models', dependencies=[Depends(_require_session)], response_model=ModelsOut,
             responses={**ERR_UNAUTH})
    def models_get():
        return _call(mgmt.models_list, root)

    @app.post(f'{API_PREFIX}/models/refresh', dependencies=[Depends(_require_csrf)], response_model=ModelsRefreshOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_RUNTIME, **ERR_SETTINGS})
    def models_refresh_route():
        return _call(mgmt.models_refresh, root)

    # model_id is a path parameter so ids with a slash (e.g. Qwen/Qwen2.5-7B, which _model_id allows) reach the handler.
    @app.put(f'{API_PREFIX}/providers/{{provider_id}}/models/{{model_id:path}}', dependencies=[Depends(_require_csrf)],
              response_model=ProviderWriteOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_PROVIDER_CONFLICT, **ERR_RUNTIME,
                         **ERR_PROVIDER, **ERR_BODY, **ERR_SETTINGS})
    def provider_model_put_route(provider_id: str, model_id: str, body: ProviderModelIn):
        return _call(mgmt.provider_model_put, root, provider_id, model_id, body.model_dump(exclude_none=True))

    @app.delete(f'{API_PREFIX}/providers/{{provider_id}}/models/{{model_id:path}}', dependencies=[Depends(_require_csrf)],
                response_model=ProviderWriteOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_PROVIDER_CONFLICT, **ERR_RUNTIME,
                           **ERR_BODY})
    def provider_model_delete_route(provider_id: str, model_id: str):
        return _call(mgmt.provider_model_delete, root, provider_id, model_id)

    # ---- providers (issue #121): thin over management.py. Credentials never leave the runtime or this process.

    @app.get(f'{API_PREFIX}/providers', dependencies=[Depends(_require_session)], response_model=ProvidersOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def providers_get():
        return _call(mgmt.providers_list, root)

    @app.get(f'{API_PREFIX}/providers/{{provider_id}}', dependencies=[Depends(_require_session)],
             response_model=ProviderOut, responses={**ERR_UNAUTH, **ERR_RUNTIME, **ERR_NOT_FOUND, **ERR_PROVIDER})
    def provider_get_route(provider_id: str):
        return _call(mgmt.provider_get, root, provider_id)

    @app.put(f'{API_PREFIX}/providers/{{provider_id}}', dependencies=[Depends(_require_csrf)],
              response_model=ProviderWriteOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_PROVIDER_CONFLICT, **ERR_RUNTIME,
                         **ERR_PROVIDER, **ERR_BODY})
    def provider_put_route(provider_id: str, body: ProviderPutIn):
        return _call(mgmt.provider_put, root, provider_id, body.model_dump())

    @app.delete(f'{API_PREFIX}/providers/{{provider_id}}', dependencies=[Depends(_require_csrf)],
                response_model=ProviderWriteOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_PROVIDER_CONFLICT, **ERR_RUNTIME,
                           **ERR_PROVIDER})
    def provider_delete_route(provider_id: str):
        return _call(mgmt.provider_delete, root, provider_id)

    @app.post(f'{API_PREFIX}/providers/{{provider_id}}/key', dependencies=[Depends(_require_csrf)],
              response_model=ProviderStatusOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RUNTIME, **ERR_PROVIDER, **ERR_BODY})
    def provider_key_route(provider_id: str, body: ProviderKeyIn):
        return _call(mgmt.provider_connect_key, root, provider_id, body.key, body.label, body.answer)

    @app.post(f'{API_PREFIX}/providers/{{provider_id}}/oauth', dependencies=[Depends(_require_csrf)],
              response_model=ProviderOauthOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RUNTIME, **ERR_PROVIDER, **ERR_BODY})
    def provider_oauth_route(provider_id: str, body: ProviderMethodIn):
        return _call(mgmt.provider_oauth_start, root, provider_id, body.method, body.label, body.answer)

    @app.get(f'{API_PREFIX}/providers/{{provider_id}}/oauth/{{attempt}}', dependencies=[Depends(_require_session)],
             response_model=ProviderOauthStatusOut, responses={**ERR_UNAUTH, **ERR_RUNTIME, **ERR_PROVIDER})
    def provider_oauth_status_route(provider_id: str, attempt: str):
        return _call(mgmt.provider_oauth_status, root, provider_id, attempt)

    @app.delete(f'{API_PREFIX}/providers/{{provider_id}}/oauth/{{attempt}}', dependencies=[Depends(_require_csrf)],
                response_model=ProviderStatusOut, responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RUNTIME, **ERR_PROVIDER})
    def provider_oauth_cancel_route(provider_id: str, attempt: str):
        return _call(mgmt.provider_oauth_cancel, root, provider_id, attempt)

    @app.post(f'{API_PREFIX}/providers/{{provider_id}}/oauth/{{attempt}}/complete',
               dependencies=[Depends(_require_csrf)], response_model=ProviderStatusOut,
               responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RUNTIME, **ERR_PROVIDER, **ERR_BODY})
    def provider_oauth_complete_route(provider_id: str, attempt: str, body: ProviderCompleteIn):
        return _call(mgmt.provider_oauth_complete, root, provider_id, attempt, body.code)

    @app.post(f'{API_PREFIX}/providers/{{provider_id}}/external', dependencies=[Depends(_require_csrf)],
              response_model=ProviderStatusOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_RUNTIME, **ERR_PROVIDER, **ERR_BODY})
    def provider_external_route(provider_id: str, body: ProviderMethodIn):
        return _call(mgmt.provider_connect_external, root, provider_id, body.method, body.label, body.answer)

    @app.delete(f'{API_PREFIX}/providers/{{provider_id}}/connections/{{credential}}',
                dependencies=[Depends(_require_csrf)], response_model=ProviderStatusOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_PROVIDER_CONFLICT, **ERR_RUNTIME,
                           **ERR_PROVIDER})
    def provider_disconnect_route(provider_id: str, credential: str):
        return _call(mgmt.provider_disconnect, root, provider_id, credential)

    @app.post(f'{API_PREFIX}/providers/{{provider_id}}/models/discover', dependencies=[Depends(_require_csrf)],
              response_model=ProviderModelsOut,
              responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_PROVIDER, **ERR_RUNTIME})
    def provider_models_route(provider_id: str):
        return _call(mgmt.provider_models_discover, root, provider_id)

    @app.get(f'{API_PREFIX}/provider-config', dependencies=[Depends(_require_session)],
             response_model=ProviderConfigOut, responses={**ERR_UNAUTH, **ERR_PROVIDER})
    def provider_config_get():
        return _call(mgmt.provider_config_read, root)

    @app.put(f'{API_PREFIX}/provider-config', dependencies=[Depends(_require_csrf)],
             response_model=ProviderConfigWriteOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_PROVIDER_CONFLICT, **ERR_BODY, **ERR_SETTINGS,
                        **ERR_RUNTIME})
    def provider_config_put(body: ProviderConfigIn):
        return _call(mgmt.provider_config_write, root, body.revision, body.providers)

    # ---- MCP servers (issue #123): thin over management.py. Stored secrets are never returned; the runtime's status
    # and errors are shown as the runtime reports them (scrubbed of stored values).

    @app.get(f'{API_PREFIX}/mcp', dependencies=[Depends(_require_session)], response_model=McpListOut,
             responses={**ERR_UNAUTH, **ERR_RUNTIME})
    def mcp_list_route():
        return _call(mgmt.mcp_list, root)

    @app.put(f'{API_PREFIX}/mcp/{{name}}', dependencies=[Depends(_require_csrf)], response_model=McpWriteOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_PROVIDER_CONFLICT, **ERR_BODY, **ERR_SETTINGS})
    def mcp_put_route(name: str, body: McpIn):
        return _call(mgmt.mcp_put, root, name, body.model_dump())

    @app.delete(f'{API_PREFIX}/mcp/{{name}}', dependencies=[Depends(_require_csrf)], response_model=McpDeletedOut,
                responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND, **ERR_BUSY, **ERR_BODY})
    def mcp_delete_route(name: str):
        return _call(mgmt.mcp_delete, root, name)

    @app.get(f'{API_PREFIX}/mcp/{{name}}/tools', dependencies=[Depends(_require_session)],
             response_model=McpToolsOut, responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def mcp_tools_route(name: str):
        return _call(mgmt.mcp_tools, root, name)

    @app.post(f'{API_PREFIX}/mcp/{{name}}/test', dependencies=[Depends(_require_csrf)],
              response_model=McpServerTestOut, responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_NOT_FOUND,
                                                          **ERR_SETTINGS, **ERR_RUNTIME, **ERR_BODY})
    def mcp_test_route(name: str):
        return _call(mgmt.mcp_test, root, name)

    @app.get(f'{API_PREFIX}/mcp-config', dependencies=[Depends(_require_session)], response_model=McpConfigOut,
             responses={**ERR_UNAUTH})
    def mcp_config_get():
        return _call(mgmt.mcp_config_read, root)

    @app.put(f'{API_PREFIX}/mcp-config', dependencies=[Depends(_require_csrf)], response_model=McpConfigOut,
             responses={**ERR_UNAUTH, **ERR_MUTATION, **ERR_BUSY, **ERR_PROVIDER_CONFLICT, **ERR_BODY, **ERR_SETTINGS})
    def mcp_config_put(body: McpConfigIn):
        return _call(mgmt.mcp_config_write, root, body.revision, body.mcp)

    # ---- issue #125 slice A: session explorer, troubleshooting, unified logs. Read-only; business rules in management.py.

    @app.get(f'{API_PREFIX}/sessions', dependencies=[Depends(_require_session)], response_model=SessionListOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def sessions_list(project: str | None = None, cursor: str | None = None,
                      limit: Annotated[int, Field(ge=1, le=200)] = 50):
        return _call(mgmt.session_list, root, project=project, cursor=cursor, limit=limit)

    @app.get(f'{API_PREFIX}/sessions/events', dependencies=[Depends(_require_session)],
             response_class=StreamingResponse,
             responses={200: {'content': {'text/event-stream': {}}, 'description':
                              'SSE `{type, sessionID}` notifications for in-scope sessions; `connected` and '
                              '`unavailable` events. No conversation content.'}, **ERR_UNAUTH})
    async def sessions_events(request: Request):
        token = request.cookies.get(mgmt.SESSION_COOKIE, '')
        # Check and take the slot with no await in between (one event-loop step). _SessionStreamResponse releases it
        # when the response call ends, unless a worker thread is still running (then the worker's completion releases it).
        streams = request.app.state.session_streams
        if streams.get('open', 0) >= SESSION_STREAMS_MAX:
            return _error(429, 'too_many_streams', 'too many open session streams; close one and retry',
                          headers={'Retry-After': '5'})
        streams['open'] = streams.get('open', 0) + 1
        slot = _SessionSlot(streams)
        return _SessionStreamResponse(_session_event_stream(request, token, slot), slot, media_type='text/event-stream',
                                      headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    async def _session_event_stream(request: Request, token: str, slot: _SessionSlot):
        """Forwards minimal notifications from one runtime connection. Ends on disconnect, logout/expiry (re-checked
        each loop), SSE_MAX_SECONDS, or runtime failure (an `unavailable` event first). Never closes the generator
        while a worker thread is inside it: the stop flag is read by the generator, and the close waits for the worker."""
        sessions = request.app.state.sessions
        loop = asyncio.get_running_loop()
        stop = threading.Event()
        gen = mgmt.session_events(root, lambda: sessions.alive(token) and not stop.is_set(), SSE_MAX_SECONDS)
        _done = object()

        def _next():
            return next(gen, _done)

        pending = None  # asyncio wrapper of the in-flight read (cancelled with the task, while the thread may still run)
        worker = None  # its concurrent future: done only when the thread has really returned
        try:
            while True:
                if await request.is_disconnected():
                    return
                # A dedicated pool: a worker blocked on a runtime read never starves the status stream's default pool.
                worker = request.app.state.session_executor.submit(_next)
                pending = asyncio.wrap_future(worker)
                item = await pending
                worker = pending = None
                if item is _done:
                    return
                if item is None:
                    yield ': keepalive\n\n'
                    continue
                yield f'event: session\ndata: {json.dumps(item, sort_keys=True)}\n\n'
        except Exception as exc:
            # The 200 has been sent, so _edge cannot answer this one: log it scrubbed and end the stream.
            _log_diagnostic('internal_error', exc, root, always=True)
        finally:
            stop.set()
            if worker is not None and not worker.done():
                # A worker is still inside the generator. Closing it from here raises ValueError in the worker, so the
                # close and the slot release wait for the thread to end. Cancelling the wrapper does not end the thread,
                # and the slot stays taken until it does: the cap bounds threads, not only open responses.
                def _close_and_release(_future):
                    with contextlib.suppress(Exception):
                        gen.close()
                    with contextlib.suppress(RuntimeError):  # the loop may already be closed at shutdown
                        loop.call_soon_threadsafe(slot.release)

                worker.add_done_callback(_close_and_release)
                slot.defer_release()
            else:
                with contextlib.suppress(Exception):
                    gen.close()

    @app.get(f'{API_PREFIX}/sessions/{{session_id}}', dependencies=[Depends(_require_session)],
             response_model=SessionDetailOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def session_detail(session_id: str):
        return _call(mgmt.session_detail, root, session_id)

    @app.get(f'{API_PREFIX}/sessions/{{session_id}}/messages', dependencies=[Depends(_require_session)],
             response_model=SessionMessagesOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def session_messages(session_id: str, cursor: str | None = None,
                         limit: Annotated[int, Field(ge=1, le=200)] = 50):
        return _call(mgmt.session_messages, root, session_id, cursor=cursor, limit=limit)

    @app.get(f'{API_PREFIX}/sessions/{{session_id}}/diff', dependencies=[Depends(_require_session)],
             response_model=SessionDiffOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_RUNTIME, **ERR_BODY})
    def session_diff(session_id: str):
        return _call(mgmt.session_diff, root, session_id)

    @app.get(f'{API_PREFIX}/troubleshooting', dependencies=[Depends(_require_session)],
             response_model=TroubleshootingOut, responses={**ERR_UNAUTH})
    def troubleshooting_route():
        return _call(mgmt.troubleshooting, root)

    @app.get(f'{API_PREFIX}/logs', dependencies=[Depends(_require_session)], response_model=UnifiedLogsOut,
             responses={**ERR_UNAUTH, **ERR_NOT_FOUND, **ERR_BODY})
    def unified_logs_route(sources: str | None = None, project: str | None = None, severity: str | None = None,
                   since: int | None = None, until: int | None = None, after: str | None = None,
                   older: str | None = None, limit: Annotated[int, Field(ge=1, le=500)] = 200):
        wanted = None if sources is None else [s for s in sources.split(',') if s]
        return _call(mgmt.logs_read, root, sources=wanted, project=project, severity=severity, since=since,
                     until=until, after=after, older=older, limit=limit)

    # ---- slice B: live events. Snapshot-based SSE: one `status` event now, then on change, plus keepalive comments.

    @app.get(f'{API_PREFIX}/events', dependencies=[Depends(_require_session)], response_class=StreamingResponse,
             responses={200: {'content': {'text/event-stream': {}}, 'description': 'SSE `status` events (the StatusOut document).'}, **ERR_UNAUTH})
    async def events(request: Request):
        token = request.cookies.get(mgmt.SESSION_COOKIE, '')
        return StreamingResponse(_event_stream(request, token), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    async def _event_stream(request: Request, token: str):
        """Status snapshots while the session stays valid. Ends on disconnect, logout/revocation/expiry, or SSE_MAX_SECONDS."""
        sessions = request.app.state.sessions
        last = None
        idle = 0.0
        started = time.monotonic()
        while True:
            if await request.is_disconnected():
                return
            # NB1: re-checked every loop, so a logout or password change ends an open stream.
            if not sessions.alive(token) or time.monotonic() - started >= SSE_MAX_SECONDS:
                return
            try:
                # B4: status reads systemctl and the database; keep it off the event loop.
                snapshot = await asyncio.to_thread(mgmt.status, root)
            except Exception:
                snapshot = {'error': 'status_unavailable'}
            text = json.dumps(snapshot, sort_keys=True, default=str)
            if text != last:
                last = text
                yield f'event: status\ndata: {text}\n\n'
                idle = 0.0
            else:
                idle += SSE_POLL_SECONDS
                if idle >= SSE_KEEPALIVE_SECONDS:
                    idle = 0.0
                    yield ': keepalive\n\n'
            await asyncio.sleep(SSE_POLL_SECONDS)

    @app.get('/{path:path}', include_in_schema=False)
    async def gui(path: str):
        if path == 'api' or path.startswith('api/'):
            return _error(404, 'not_found', 'no such API route')
        root = os.path.realpath(dist)
        index = _static_file(root, 'index.html')
        if index is None:
            return HTMLResponse(GUI_NOT_INSTALLED)
        return FileResponse(_static_file(root, path) or index)

    return app


def _public_openapi(app) -> dict:
    """app.openapi() without FastAPI's HTTPValidationError/ValidationError components. Every route declares its own 422
    (ErrorOut) through ERR_BODY or the provider/settings codes, so no operation references them; the check below fails
    loudly if one ever does."""
    document = app.openapi()
    schemas = document.get('components', {}).get('schemas', {})
    for name in ('HTTPValidationError', 'ValidationError'):
        schemas.pop(name, None)
    text = json.dumps(document)
    if '/components/schemas/HTTPValidationError' in text or '/components/schemas/ValidationError' in text:
        raise RuntimeError('a route still references FastAPI validation models; declare its 422 as ErrorOut')
    return document


def export_openapi(out: Path | None = None) -> str:
    """The deterministic OpenAPI document as text (sorted keys, 2-space indent, trailing newline).

    Built against a throwaway install root so no path, token or config value reaches the schema. Writes nothing
    unless `out` is given; the temp root is removed on return.
    """
    import tempfile
    with tempfile.TemporaryDirectory(prefix='ac-openapi-') as scratch:
        root = Path(scratch)
        app = create_app(root, mgmt.web_defaults())
        document = json.dumps(_public_openapi(app), indent=2, sort_keys=True, ensure_ascii=False) + '\n'
    if out is not None:
        out.write_text(document, encoding='utf-8')
    return document


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='AutoController web service (started by management.py serve).')
    parser.add_argument('--install-root', type=Path)
    parser.add_argument('--export-openapi', type=Path, metavar='PATH',
                        help='write the management API OpenAPI document to PATH and exit (no service started)')
    args = parser.parse_args(argv)
    if args.export_openapi is not None:
        export_openapi(args.export_openapi)
        return 0
    if args.install_root is None:
        parser.error('--install-root is required unless --export-openapi is given')
    install_root = args.install_root.resolve()
    try:
        web = mgmt.load_web_config(install_root)
        app = create_app(install_root, web)
    except mgmt.ManagementError as exc:
        print(f'web service refused to start: {exc}', file=sys.stderr)
        return 2
    setup_path = app.state.setup_token_path
    if setup_path is not None:
        # Only the path is logged, never the token value.
        print(f'first run: one-time setup token is in {setup_path}', file=sys.stderr)
    import uvicorn
    uvicorn.run(app, host=web['bind'], port=web['port'], proxy_headers=False, server_header=False,
                workers=1, log_level='info')
    return 0


if __name__ == '__main__':
    sys.exit(main())
