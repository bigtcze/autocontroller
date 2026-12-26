# Code quality

- Formatting is incremental. The adopted files are listed in the `format` and `format-check` tasks in `mise.toml`, and
  **new Python files join the adopted list** when they are added (the same as `mypy.ini`). Repository-wide reformatting
  is not allowed. See `docs/DEVELOPMENT.md` ("Formatting").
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
  correctness rule set), ShellCheck (shell scripts and entry points) and
  actionlint (workflows, with ShellCheck on `run:` steps) run via `mise run lint`
  and in `mise run ci` (issue #155). Do not add other linters, or widen Ruff
  rules into style churn, without an Issue; do not reformat unrelated code.
- Type checking: mypy (pinned in `mise.toml`, config in `mypy.ini`) runs via
  `mise run typecheck` and in `mise run ci`. It is incremental: the core typed
  modules must stay fully annotated. Inside those modules, storage shapes (TypedDicts in
  the `storage_*.py` domain modules) are checked for signatures, consumers and four loaders; the Checkpoint and
  Marker loaders and the legacy imports are not key-checked, and the controller's use
  is not checked yet (see `docs/DEVELOPMENT.md`). Use `cast` or `Any` only for truly dynamic
  data (sqlite rows, parsed JSON), and every `# type: ignore` needs a specific error code and
  a reason. Route handlers in `web_app.py` stay unannotated (FastAPI return annotations change
  `web/openapi.json`). Unchecked modules are listed in `docs/DEVELOPMENT.md`.
- Comments explain safety reasons and invariants, not history.

## Module size and cohesion

- Size thresholds apply to production modules, not tests. They are review
  triggers, not a universal hard maximum: prefer up to 500 lines; 500 to 800
  lines is acceptable; 800 to 1000 lines prompts a review of cohesion; above
  1000 lines requires a concrete justification; above 2000 lines is a strong
  refactoring candidate.
- Prefer cohesive responsibilities, explicit interfaces, a readable dependency
  direction and minimal abstractions. Justified exceptions include generated
  code and cohesive schema or migration data. Do not split a module only to
  meet a number; avoid needless fragmentation.
- This applies to new and materially changed production modules. Existing
  large modules are addressed by dedicated refactoring Issues, not by an
  unrelated repository-wide rewrite. A change that takes a module above 1000
  lines, or meaningfully grows one already above it, states its justification
  in the PR description. Reviewers assess meaningful growth and ownership
  boundaries. There is no metrics framework and no CI line-count check.
- This section is specific to AutoController and is not part of the Golden
  Standard for managed repositories; a Golden Standard upgrade must preserve
  it unless an owner-authorized Issue changes it.
