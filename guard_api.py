"""Native OpenCode API access for the safe wrapper: environment-bound paths, the managed launcher call, the
V2 service check and the pinned version. Every OpenCode call in the guard modules goes through its
opencode_api(), and it reads AUTONOMY_* once at import, so the modules are loaded only beside the wrapper."""

import json
import os
import subprocess
from pathlib import Path


ROOT = Path(os.environ["AUTONOMY_PROJECT_ROOT"]).expanduser().resolve()
PROJECT_NAME = os.environ["AUTONOMY_PROJECT_NAME"]
# The managed launcher, which runs the pinned OpenCode from runtime.lock.json, never a personal binary.
REAL = os.environ.get("AUTONOMY_OPENCODE", str(Path(__file__).resolve().parent / "managed_runtime.py"))
# controller.db for the pending marker (the project's unreleased execution row). Opened per operation, never cached.
# Separate from AUTONOMY_QUOTA_STATE, which only opts into quota-managed mode.
DB_PATH = os.environ.get("AUTONOMY_CONTROLLER_DB")


def log(message):
    print("[autonomy-guard]", message, flush=True)


def opencode_api(method, path, *, envelope=False, payload=None, no_content=False):
    """
    Use OpenCode V2's own CLI for service discovery/authentication.
    Returns the unwrapped `data` payload when present, or the whole
    envelope (needed for `cursor` pagination) when envelope=True.
    no_content=True is for `204 No Content` responses: success is a zero exit with an empty body.
    """
    command = [REAL, "api", method, path]
    if payload is not None:
        command += ["--data", json.dumps(payload, separators=(",", ":"))]
    result = subprocess.run(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(
            f"OpenCode API failed: {method} {path}: {detail}"
        )

    if no_content:
        if result.stdout.strip():
            raise RuntimeError(f"Unexpected body from OpenCode API: {method} {path}")
        return None

    if method == "GET" and path.startswith("/api/experimental/session/") and path.endswith("/log?follow=false"):
        return _parse_sse(result.stdout)
    try:
        response_payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Invalid JSON from OpenCode API: {method} {path}"
        ) from exc

    if envelope:
        return response_payload

    if isinstance(response_payload, dict) and "data" in response_payload:
        return response_payload["data"]

    return response_payload


def _parse_sse(text):
    events = []
    current = {}
    for line in text.splitlines():
        if not line:
            if current.get("data"):
                try:
                    events.append(json.loads(current["data"]))
                except json.JSONDecodeError as exc:
                    raise RuntimeError("Invalid JSON in OpenCode session log") from exc
            current = {}
        elif line.startswith("data:"):
            current["data"] = line[5:].lstrip()
    if current.get("data"):
        try:
            events.append(json.loads(current["data"]))
        except json.JSONDecodeError as exc:
            raise RuntimeError("Invalid JSON in OpenCode session log") from exc
    return events


def verify_v2_service():
    info = opencode_api("GET", "/api/info")

    if not isinstance(info, dict):
        raise RuntimeError("Invalid /api/info response")

    version = str(info.get("version", ""))

    if not version.startswith("2."):
        raise RuntimeError(
            f"Expected OpenCode V2 service, got version {version!r}"
        )
    pinned = _pinned_opencode_version()
    if version != pinned:
        raise RuntimeError(f"Expected the pinned OpenCode {pinned!r}, got {version!r}")


def _pinned_opencode_version():
    """The OpenCode version in runtime.lock.json next to this wrapper (the managed runtime's pin)."""
    lock = json.loads((Path(__file__).resolve().parent / "runtime.lock.json").read_text(encoding="utf-8"))
    return lock["components"]["opencode"]["version"]
