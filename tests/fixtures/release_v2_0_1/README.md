# v2.0.1 updater fixture

These 17 modules are the v2.0.1 release's code for the old-updater operations that `tests/test_lifecycle_v2_0_1_compat.py`
runs: verify and stage a release (`release_artifacts`, `release_policy`, `lifecycle_release`, `lifecycle_program`,
`lifecycle_base`), install the runtime packages it pins (`lifecycle_release.install_runtime_packages`), and prune after a
transition (`lifecycle_release.prune_runtime_packages`). Each file is copied byte for byte from the tag `v2.0.1`
(tag commit `e8023284457a410c2f0d05c5ecf74bddbf9cec9e`) and must equal `git show v2.0.1:<file>`.

The set is the import closure the traced ops load, not the whole updater. The trace was measured in-process: `verify`
loads the `release_*` and `storage*` modules, and `stage`, `runtime-install` and `prune` load `lifecycle_base`,
`lifecycle_release` and `lifecycle_program` as well. The package root `lifecycle.py` is not loaded by these ops, so it
and the other `lifecycle_*` modules are not copied. `ai_quota.py` is reached only from a lazy import in `storage_import`,
which these ops never run, so it is not copied either. A new op that needs another module must add its bytes here and
to `V2_0_1FixtureContractTests.FILES`.

The installer is not in this fixture. A staged release installs with its own `managed_runtime.py`, and the compat test
places this checkout's `managed_runtime.py` and `licenses/` into the release, so the v2.0.1 code runs the real installer
of the release it verifies.

v2.0.1 prunes only `opencode-*`, `engram-*` and `ast-grep-*` under `runtime/` (its `prune_runtime_packages`). It does not
know the `jsonc-parser-*` and `oh-my-opencode-slim-*` prefixes, so a rollback to it leaves those tree directories. That
is recorded by the compat test; it is a fact of v2.0.1, not a defect of this release.

`tests/test_repository_contracts.py` (`V2_0_1FixtureContractTests`) checks the bytes when the tag is present in the clone,
and skips with a message when it is not.
