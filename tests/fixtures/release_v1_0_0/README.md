# v1.0.0 updater fixture

These three modules are the v1.0.0 release's `lifecycle.py`, `release_artifacts.py` and
`release_policy.py`, copied byte for byte from the tag `v1.0.0`
(source commit `a4a44aaf728123e38f6d2c3a2585a6ddee5e9491`).

They are the code an installed v1.0.0 runs when it updates itself. Tests run them in a
subprocess with this directory first on `sys.path` (Issue #95, AC5, design D6 item 12).
Do not edit them. `tests/test_repository_contracts.py` checks that each file equals
`git show v1.0.0:<file>`; the check is skipped when the tag is not present in the clone.

`lifecycle.py` imports only `release_artifacts` and `release_policy`, and
`release_artifacts` imports only `release_policy`, so these three files are the complete
v1.0.0 updater.
