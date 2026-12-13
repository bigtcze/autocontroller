# Web management service

The web service is an optional local HTTP API and panel for the installed controller: status, project diagnostics,
recovery requests, logs, Engram and runtime status, settings, native role models, and a session-boundary `apply`.
It is a separate unit (`autocontroller-web.service`) and is independent of the controller and runtime units. The
GUI assets are not part of this release; the API is the supported interface.

Scope limits: one administrator, password login, no OIDC, no multi-user or RBAC, and no second controller.

## Install

The web service runs from a private, hash-pinned virtualenv (`runtime/web-<sha12>/`) that holds FastAPI and uvicorn
only. The controller, runtime and onboarding stay standard-library only.

```sh
python3 management.py web-env install     # network, once; installs the pinned venv into the install root
python3 management.py web-env verify      # offline check that the venv imports the pinned fastapi and uvicorn
```

`install.sh` builds the same venv and links `autocontroller-web.service` into the user unit directory. It does **not**
enable or start the web unit. To run the service:

```sh
systemctl --user enable --now autocontroller-web.service
```

The unit runs `/usr/bin/python3 %h/scripts/autocontroller/management.py serve`, which replaces itself with the venv's
Python running `web_app.py`. The venv is never used by the controller.

## Configuration

The `web` object in `config.json` has three keys. An absent key uses its default; unknown keys are refused.

| Key | Default | Meaning |
| --- | --- | --- |
| `bind` | `0.0.0.0` | IP address literal to listen on. |
| `port` | `8790` | TCP port, 1-65535. |
| `trusted_proxies` | `[]` | IP or CIDR list. Only a peer in this list may supply `X-Forwarded-*` headers. |

The web service reads `config.json` once, at start. Changing `web` settings through the API or by hand takes effect
only after `systemctl --user restart autocontroller-web.service`.

## First run and the admin password

- On a fresh install with no admin, the service creates a one-time setup token in `state/web/setup-token` (0600).
  Setup (`POST /api/v1/setup`) needs that token and a password of at least 12 characters. A successful setup creates
  `state/web/auth.json` and deletes the token.
- Read the token from the file on the host; the service never prints it in responses.
- Password change (`POST /api/v1/password`) needs the current password and a valid CSRF token. It is covered by tests.
- **Password reset without the current password** is not an API operation. If `auth.json` is corrupt, login and setup
  are refused and the service says so. Restoring the file, or deleting `state/web/auth.json` and restarting the web
  service, returns the service to first-run setup. This manual path is not covered by an automated test.

## Reverse proxy

The service sees the TCP peer address. A reverse proxy that terminates TLS must be listed in `trusted_proxies`, so
the service accepts its `X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host` headers. Only the rightmost
untrusted hop is used. Example (the proxy runs on the same host, as loopback):

```json
"web": {"bind": "127.0.0.1", "port": 8790, "trusted_proxies": ["127.0.0.1/32"]}
```

With a trusted peer the cookie is `Secure` when the forwarded scheme is `https`. A direct request from an untrusted
peer ignores all forwarded headers. The stdlib streaming-proxy test covers this path locally; a real remote proxy
host is not tested.

## Security model

- Every `/api/v1` route except health, setup, login and the schema pages requires a session.
- Sessions are server-side, keyed by a hash of the token, with an 8-hour idle timeout and a 7-day absolute lifetime.
  A web restart drops all sessions; the next request returns 401 and the user signs in again.
- Login failures are throttled per resolved client and globally (five failures lock the key for 60 s, growing to
  15 min). The throttle is in memory and resets on restart.
- Mutating requests need `Content-Type: application/json`, a matching `Origin` when one is sent, and a CSRF token
  bound to the session.
- Responses carry security headers. API responses are `Cache-Control: no-store` unless the route sets its own policy
  (the event stream uses `no-cache`).
- Settings never return secrets: stored values are shown as `********` and a submitted placeholder keeps the stored
  value. Identity fields and project add/remove are refused through settings.
- Settings writes refuse while `lifecycle.lock` is held (409) and while onboarding runs, and check the revision
  (409 on conflict). Writes are atomic, 0600.
- Recovery and apply only submit requests or launch the apply unit. The running controller executes project recovery.

## API overview

Base path `/api/v1`. Responses are JSON; the event stream is `text/event-stream`. The live schema is at
`/api/v1/openapi.json` (session required).

| Area | Routes |
| --- | --- |
| Public | `GET health`, `GET setup`, `POST setup`, `POST login` |
| Session | `POST logout`, `GET session`, `POST password` |
| Status | `GET status` (includes `pending` and the apply record), `GET events` (SSE: `status` events, `: keepalive` every 15 s) |
| Projects | `GET projects`, `GET projects/{name}/diagnostics`, `GET`/`POST projects/{name}/recovery`, `GET projects/{name}/logs`, `GET projects/{name}/logs/{file}` |
| Services | `GET engram`, `GET runtime` |
| Config | `GET`/`PUT`/`PATCH settings`, `GET roles`, `PUT`/`DELETE roles/{role}` |
| Apply | `POST apply` |

Errors use `{"error": <code>, "detail": <text>}`. Common codes: `busy` (409, a lock is held), `conflict` (409,
revision changed), `json_required` (415), `bad_origin` (403), `runtime_unavailable` (503).

## Recovery

`POST projects/{name}/recovery` only writes a request file; the running controller alone executes it. It is refused
(409) when the project has no unfinished work, and a second request while one is pending is refused. The HTTP tests
cover the no-work refusal and the empty pending state. Submitting while the controller is stopped, and the
controller's execution of the request, are covered by the lifecycle recovery tests, not by an HTTP round-trip.

## Apply

Some changes only take effect after a restart. `apply` makes them take effect at a session boundary.

- **Via CLI:** `autocontroller apply` (confirmation, or `--yes`). It refuses inside an agent session and runs under the
  lifecycle lock.
- **Via API:** `POST /api/v1/apply` (CSRF) starts the same command as a transient unit,
  `autocontroller-apply.service`, with `systemd-run --user --unit=autocontroller-apply --collect --quiet`, using
  `/usr/bin/python3` (the same interpreter as the unit files) and a 30 s launch timeout. The unit runs past a web
  restart. A loaded apply unit returns 409; a missing or failing `systemd-run` returns 503.
- **Controller running:** the controller is drained at a session boundary and stopped, then the runtime and controller
  are started and verified with the same health check as `update`. A failed check stops the services and records `failed`.
- **Controller not running:** if the runtime is active it is restarted to reload roles; the controller is not started,
  and config applies at its next start.
- **Record:** `state/apply.json` (`schema`, `status` = `applying` | `applied` | `failed`, `message`, `at`), 0600, written
  atomically. `GET status` returns it.

Tests cover the operation with patched lifecycle calls (running, stopped, failed health, drain timeout) and the HTTP
launch with a fake `systemd-run` (argv, 409, 503). They do not run against systemd.

## Pending changes

`GET status` reports `pending.config` and `pending.roles`: `true` when the running controller or runtime was started
with a different config or role set, `false` when they match, and `"unknown"` when the marker has no digest. A
pending change means `apply` (or a restart) is needed.

## Limitations

- Web sessions are in memory; a web restart signs everyone out.
- Web settings are read at start, so changing `web` needs a web-service restart.
- The default `bind` is `0.0.0.0` (all interfaces). For remote access, set `bind` to loopback and put a reverse proxy
  in front, or firewall the port.
- No GUI assets, OIDC, multi-user accounts, RBAC or second controller.
- Not verified against live systemd: the web unit, `systemd-run` launch of the apply unit, the `apply` restart path
  on a real unit, and `systemctl`-based status. These are covered only by fake-systemctl tests and the offline
  regression suite.
- Not verified against a remote reverse proxy host; the proxy behaviour is tested with a local stdlib proxy.
- Password reset without a valid session is a manual file operation, not tested.
- The real-runtime E2E (`WebRuntimeTests`) checks the API against the pinned OpenCode offline; it does not check a live
  provider.
