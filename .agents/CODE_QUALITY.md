# Code quality

- Python ≥ 3.11, standard library only. The one exception, authorized by owner
  Issue #119, is the web service's FastAPI/uvicorn: they are hash-pinned in
  `web-requirements.txt` and installed only into the private venv
  `runtime/web-<sha12>/` (`python3 management.py web-env install`). Local
  verification of the web tests needs that venv. `management.py`, the lifecycle
  modules and the controller never import them. Scripts in Bash with
  `set -euo pipefail`; must pass `bash -n`.
- Web GUI (`web/`): Node and npm are dev/build-only, pinned in `mise.toml` and `web/package-lock.json`; never a runtime
  dependency. Exact dependency pins, no linters beyond `tsc`.
- Prefer the smallest maintainable solution that meets actual requirements.
  Reuse established tools and interfaces before adding custom mechanisms;
  avoid speculative abstractions, parallel implementations and infrastructure
  without a concrete need.
- Reuse existing helpers (`command`, `gh_json`, `gh_api_pages`, `json_atomic`,
  `json_read`) instead of ad-hoc subprocess/JSON handling. Keep identity and
  policy predicates in one place (e.g. Renovate identity in
  `release_policy.py`) rather than duplicating them.
- Every subprocess and network call has an explicit timeout; never `shell=True`
  with untrusted values; pass argv lists.
- Fail closed with `ControllerError`/`MemoryError`; never swallow errors that
  decide merge, release or scheduling. Log a concise reason.
- Persist state atomically with restrictive permissions; never store state in
  checkouts.
- Pure decision logic stays side-effect free and unit-testable (see
  `release_policy.py`, `bootstrap_policy.py`).
- Preserve external interfaces listed in `.agents/PRODUCT_SCOPE.md`.
- Static analysis: `scripts/check-syntax.sh` (byte-compile, `bash -n`, JSON
  validation). Ruff (version pinned in `mise.toml`, config in `ruff.toml`,
  correctness rule set) runs via `mise run lint` and in `mise run ci`. Do not
  add other linters, or widen Ruff rules into style churn, without an Issue;
  do not reformat unrelated code.
- Comments explain safety reasons and invariants, not history.
