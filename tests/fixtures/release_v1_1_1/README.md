# v1.1.1 updater fixture

These six modules are the v1.1.1 release's `lifecycle.py`, `release_artifacts.py`, `release_policy.py`,
`storage.py`, `ai_quota.py` and `github_api.py`, copied byte for byte from the tag `v1.1.1`
(tag commit `772dce666ecf839002f86d4384387e71eeb4aae8`). They are the code an installed v1.1.1 runs when it
updates itself. `lifecycle.py` imports `ai_quota`, `release_artifacts`, `release_policy` and `storage`;
`release_artifacts` and `release_policy` import `github_api`; `ai_quota` and `github_api` import `storage`.

Tests load them in a subprocess with this directory first on `sys.path`
(`tests/test_lifecycle_v1_1_1_compat.py`). Do not edit them; each file must equal
`git show v1.1.1:<file>`. `tests/test_repository_contracts.py` (`ReleaseFixtureContractTests`) checks this
byte for byte when the tag is present in the clone, and skips with a message when it is not.
These copies are the evidence for how an installed v1.1.1 updater treats a newly published archive; the
v1.1.1 upgrade semantics themselves are owned by slice 2 (lifecycle/migration).
